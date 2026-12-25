"""The daemon supervisor: the detached process behind `devproxy up --daemon`.

The chain:

    devproxy up <name> --daemon -- CMD
      -> spawn_supervisor():   python -m devproxy.daemon.supervisor  (own session)
           -> UpRunner.run_request():  the app process  (own session)
                -> route table, log pump, signal forwarding

The supervisor is **devproxy's own code re-invoked in a fresh interpreter**,
not a forked copy of the up logic: "start the app and stay with it" has one
implementation (UpRunner), used by the foreground up, the sync background
worker and the daemon alike. What the daemon adds is that this implementation
runs in a process that outlives the shell.

Why a supervisor process instead of a detached app process: the whole
foreground experience is carried by the up process -- the log pump that
rotates the app's output, the heartbeat that re-registers a lost route, and
the signal forwarding that tears the app's process group down. All of that
moves into the supervisor wholesale; a bare detached child would lose it.

The supervisor's own output goes to <state_dir>/supervisors/<name>.log
(`supervisor_log_path`); the app's output goes to the usual route log. A
SIGTERM to the supervisor (from down, prune, or a same-named up) is
forwarded to the app group, the group is cleaned up, the route is
deregistered, and only then does the supervisor exit.

Payload transport: the UpRequest travels in the environment variable
DEVPROXY_UP_PAYLOAD (JSON), not in argv. argv would put the app's command
line -- which can carry tokens and passwords -- into the world-readable
/proc/<pid>/cmdline where every user on the machine can read it; a process
environment is readable only by its owner. The sync background worker
(cli/_worker.py) uses the same variable for the same reason.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import typer

from devproxy.core.logs import rotate_at_start
from devproxy.core.paths import Paths
from devproxy.gateway.health import probe as probe_health
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.runner import PreconditionError
from devproxy.gateway.runner import UpError
from devproxy.gateway.runner import UpRequest
from devproxy.gateway.runner import UpRunner
from devproxy.gateway.runner import proc_start_time
from devproxy.gateway.runner import reachable
from devproxy.gateway.store import RouteStoreError
from devproxy.gateway.sync import pythonpath_for_subprocess

SUPERVISOR_MODULE = "devproxy.daemon.supervisor"

# Same transport as the sync background worker (cli/_worker.py); see the
# module docstring for why the payload goes through the environment.
PAYLOAD_ENV = "DEVPROXY_UP_PAYLOAD"

# How often the route table is polled while waiting for the supervisor to
# register the route.
POLL_INTERVAL = 0.2

# Extra time the waiting side allows on top of the ready timeout. The
# supervisor enforces the ready timeout itself -- this margin only covers the
# overhead around it: interpreter startup, reclaiming a same-named route
# (stopping a stubborn old app can take seconds), store lock contention.
# Mirrors sync's _WAIT_MARGIN.
READY_MARGIN = 30.0

# How long the port may stay silent after the route was registered. The
# supervisor registers the route only once the app is ready, so a port that
# does not answer right away means the app died in between -- fail fast, do
# not stretch into the ready timeout.
PORT_GRACE = 5.0


def supervisor_log_path(paths: Paths, name: str) -> Path:
    """Where the supervisor's own output goes: <state_dir>/supervisors/<name>.log.

    The app's output has its own file (<state_dir>/logs/routes/<name>.log);
    this one holds what the **supervisor** says (startup failures, heartbeat
    warnings) -- the messages a foreground up would have printed to its
    terminal.
    """
    return paths.state_dir / "supervisors" / f"{name}.log"


def _request_to_payload(req: UpRequest) -> dict:
    """UpRequest -> JSON dict. Only the serializable fields cross the
    process boundary; `on_ready` stays behind (it belongs to the CLI)."""
    return {
        "name": req.name,
        "cmd": list(req.cmd),
        "port": req.port,
        "ready_timeout": req.ready_timeout,
        "cwd": str(req.cwd) if req.cwd is not None else None,
        "source": req.source,
        "log_path": str(req.log_path) if req.log_path is not None else None,
        "extra_env": dict(req.extra_env),
        "health_check": req.health_check,
    }


def _request_from_payload(payload: object) -> UpRequest:
    """JSON dict -> UpRequest. A malformed payload is a supervisor usage
    error (exit 2), not a traceback in a log nobody reads."""
    if not isinstance(payload, dict):
        raise ValueError("the payload must be a JSON object")
    name = payload.get("name")
    cmd = payload.get("cmd")
    if not isinstance(name, str) or not name:
        raise ValueError("the payload has no route name")
    if not isinstance(cmd, list) or not all(isinstance(part, str) for part in cmd) or not cmd:
        raise ValueError("the payload has no start command")
    cwd = payload.get("cwd")
    log_path = payload.get("log_path")
    return UpRequest(
        name=name,
        cmd=list(cmd),
        port=payload.get("port"),
        ready_timeout=payload.get("ready_timeout"),
        cwd=Path(cwd) if cwd else None,
        source=payload.get("source"),
        log_path=Path(log_path) if log_path else None,
        extra_env={str(k): str(v) for k, v in (payload.get("extra_env") or {}).items()},
        health_check=payload.get("health_check"),
    )


def spawn_supervisor(req: UpRequest, sup_log: Path) -> subprocess.Popen:
    """Start the detached supervisor for this request. Returns its process.

    Own session (start_new_session=True): the terminal's Ctrl-C and hangup
    stay with the `up` command; the supervisor keeps running after it
    returns. Its stdio goes into sup_log -- the app's output is piped into
    the route log by the supervisor itself.
    """
    payload = _request_to_payload(req)
    env = dict(os.environ)
    env[PAYLOAD_ENV] = json.dumps(payload)
    # Same reason as the sync worker: when running straight from the source
    # tree the fresh interpreter must find the package.
    env["PYTHONPATH"] = pythonpath_for_subprocess()
    sup_log.parent.mkdir(parents=True, exist_ok=True)
    # Both logs are rotated before start (not truncated): a restart keeps the
    # previous run's tail, and an oversized one moves to .1 -- same rule as
    # the sync worker's app log.
    rotate_at_start(sup_log)
    if req.log_path is not None:
        req.log_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_at_start(req.log_path)
    with open(sup_log, "ab") as handle:
        # The handle is dup2'd into the child at spawn time; closing the
        # parent's copy right after is the point of the with-block.
        return subprocess.Popen(
            [sys.executable, "-m", SUPERVISOR_MODULE],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def _route_of_supervisor(store, name: str, sup_pid: int) -> Route | None:
    """The route if it belongs to THIS supervisor. A same-named route left
    over from an earlier run (not yet reclaimed) must not satisfy the wait."""
    try:
        route = store.get(name)
    except RouteTableError:
        return None
    if route is None or route.sup_pid != sup_pid:
        return None
    return route


def _port_answers(port: int, health_check: str | None) -> tuple[bool, str]:
    """The same readiness definition the runner uses: the port accepts
    connections, and (when a check is declared) the app answers it 2xx."""
    if not reachable(port, timeout=0.5):
        return False, "the port does not accept connections"
    if health_check is not None:
        ok, reason = probe_health(health_check, port)
        if not ok:
            return False, reason
    return True, ""


def wait_supervisor_ready(
    store,
    name: str,
    proc: subprocess.Popen,
    timeout: float,
    health_check: str | None = None,
) -> tuple[Route | None, str]:
    """Wait for the two events `up --daemon` promises: the route is
    registered **by this supervisor** and the port answers.

    Returns (route, "") on success and (None, reason) on failure. The
    supervisor exiting first is reported as a failure with its exit code --
    the reason for the exit is in the supervisor log (the caller shows it).
    """
    deadline = time.monotonic() + timeout
    registered_at: float | None = None
    while True:
        route = _route_of_supervisor(store, name, proc.pid)
        now = time.monotonic()
        if route is not None:
            if registered_at is None:
                registered_at = now
            ok, reason = _port_answers(route.port, health_check)
            if ok:
                return route, ""
            # The app was ready when the route was registered; a silent port
            # now means it died right after. A short grace window absorbs the
            # race where registration and exit land together.
            if now - registered_at >= PORT_GRACE:
                return None, (
                    f"the route was registered but the app does not answer on "
                    f"port {route.port} ({reason})"
                )
        rc = proc.poll()
        if rc is not None:
            return None, (f"the supervisor exited (code {rc}) before the route was ready")
        if now >= deadline:
            return None, (
                f"timed out after {timeout:.0f}s waiting for the route to be "
                "registered (the supervisor may still be working)"
            )
        time.sleep(POLL_INTERVAL)


def main() -> int:
    """Run one supervised up and stay with the app. Process entry point."""
    try:
        raw = os.environ.get(PAYLOAD_ENV)
        if not raw:
            raise ValueError(f"missing environment variable {PAYLOAD_ENV}")
        req = _request_from_payload(json.loads(raw))
    except (ValueError, json.JSONDecodeError) as e:
        print(f"devproxy: {e}", file=sys.stderr)
        return 2

    # This process IS the supervisor: record its identity in the request so
    # the route table carries it, and down / prune / a later up can stop
    # this process first instead of only the app group.
    req.sup_pid = os.getpid()
    req.sup_proc_start = proc_start_time(os.getpid())

    try:
        # cli._context is imported here, not at module top: the CLI package
        # imports this module (up.py dispatches through it), and the CLI
        # package's own init is still mid-flight at that point.
        from devproxy.cli._context import _require_caddyfile
        from devproxy.cli._context import build_context

        paths, config, store, admin = build_context()
        _require_caddyfile(paths)
        return UpRunner(store, config, admin).run_request(req)
    except typer.Exit as e:
        # Unmet precondition raised as a CLI exit (missing Caddyfile,
        # storage-archive conflict) -- surface it as the exit code
        return int(e.exit_code)
    except PreconditionError as e:
        # Caddy not running / Caddyfile missing -- readable in the supervisor log
        print(f"devproxy: {e}", file=sys.stderr)
        return 3
    except (UpError, RouteStoreError, RouteTableError) as e:
        print(f"devproxy: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
