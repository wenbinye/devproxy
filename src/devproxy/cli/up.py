from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from typing import NoReturn

import typer

from devproxy.cli import _shared as s
from devproxy.cli import app
from devproxy.cli._shared import EXIT_FAIL
from devproxy.cli._shared import EXIT_OK
from devproxy.cli._shared import EXIT_PRECONDITION
from devproxy.cli._shared import EXIT_USAGE
from devproxy.core.config import READY_TIMEOUT_MAX
from devproxy.core.config import READY_TIMEOUT_MIN
from devproxy.daemon.supervisor import READY_MARGIN
from devproxy.daemon.supervisor import spawn_supervisor
from devproxy.daemon.supervisor import supervisor_log_path
from devproxy.daemon.supervisor import wait_supervisor_ready
from devproxy.gateway.health import is_valid_check
from devproxy.gateway.names import InvalidNameError
from devproxy.gateway.names import port_env_name
from devproxy.gateway.names import validate_name
from devproxy.gateway.project import referenced_port_vars
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.runner import PreconditionError
from devproxy.gateway.runner import UpError
from devproxy.gateway.runner import UpRequest
from devproxy.gateway.store import RouteStoreError
from devproxy.gateway.sync import route_log_path


def _validate_cli_args(
    name: str, port: int | None, ready_timeout: int | None, health_check: str | None
) -> None:
    """Usage errors exit with 2, not the runtime-failure 1.

    UpRunner validates name/port too, but that is the gateway layer's last gate; the
    CLI validates first so that "you typed the command wrong" and "the environment
    broke" stay distinguishable (CI and scripts branch on the exit code).
    """
    try:
        validate_name(name)
    except InvalidNameError as e:
        s.fail(str(e), EXIT_USAGE)
    if port is not None and not (1 <= port <= 65535):
        s.fail(f"invalid port {port}: must be between 1 and 65535", EXIT_USAGE)
    if ready_timeout is not None and not (READY_TIMEOUT_MIN <= ready_timeout <= READY_TIMEOUT_MAX):
        s.fail(
            f"invalid ready timeout {ready_timeout}: must be between "
            f"{READY_TIMEOUT_MIN} and {READY_TIMEOUT_MAX} seconds",
            EXIT_USAGE,
        )
    if health_check is not None and not is_valid_check(health_check):
        s.fail(
            f"invalid health check {health_check!r}: must be a path (e.g. /health) "
            "or an http(s) URL",
            EXIT_USAGE,
        )


@app.command(context_settings={"ignore_unknown_options": True})
def up(
    ctx: typer.Context,
    name: str = typer.Argument(
        None,
        help="Route name (\\[a-z0-9-], single label). "
        "Omit it to apply every declaration in this project's devproxy.toml "
        "(compose's up -d)",
    ),
    port: int = typer.Option(
        None, "--port", help="Explicit port (allocated automatically by default)"
    ),
    ready_timeout: int = typer.Option(None, "--ready-timeout", help="Ready timeout in seconds"),
    health_check: str = typer.Option(
        None,
        "--health-check",
        help='HTTP health check path (e.g. "/health") or URL: the route becomes '
        "ready only after the app answers with 2xx",
    ),
    file: Path = typer.Option(
        None, "--file", help="[project mode] Explicit devproxy.toml (searched upwards by default)"
    ),
    prune: bool = typer.Option(
        False,
        "--prune",
        help="[project mode] Remove routes deleted from this file (needs --yes when non-interactive)",
    ),
    yes: bool = typer.Option(
        False, "--yes", help="[project mode] Non-interactive mode; do not ask"
    ),
    daemon: bool = typer.Option(
        False,
        "--daemon",
        help="Start the app under a detached supervisor and return once the route is "
        "registered and the port answers (single-route mode only; the app's output "
        "goes to its route log, see devproxy logs <name>)",
    ),
) -> None:
    """Allocate a port, start the command, and register https://<name>.test."""
    data = ctx.ensure_object(dict)
    if name is None:
        # Project mode (compose's up -d): apply every declaration in devproxy.toml
        if daemon:
            s.fail(
                "project mode (plain devproxy up) does not support --daemon yet: "
                "start each route with devproxy up <name> --daemon -- CMD...",
                EXIT_USAGE,
            )
        if not data.get("has_sep"):
            from devproxy.cli.sync import run_project_sync

            run_project_sync(file=file, prune=prune, yes=yes)
            raise typer.Exit(EXIT_OK)
        s.fail(
            "Missing route name: start a single app with devproxy up <name> -- CMD...; "
            "start everything this project declares with plain devproxy up",
            EXIT_USAGE,
        )
    if not data.get("has_sep"):
        s.fail("Missing '--': devproxy up <name> [options] -- CMD...", EXIT_USAGE)
    cmd = list(data.get("trailing") or [])
    if not cmd:
        s.fail("Missing start command: CMD... is required after --", EXIT_USAGE)
    _validate_cli_args(name, port, ready_timeout, health_check)

    paths, config, store, admin = s.build_context()
    s._require_caddyfile(paths)
    runner = s.UpRunner(store, config, admin)

    def on_ready(domain: str, allocated: int) -> None:
        s.console.print(f"✅ https://{domain}  (port {allocated})")
        s._print_trust_hint_if_needed(paths, config)

    # Sibling routes that are already registered: their ports are known, so
    # the app can be pointed at them (a frontend at its API) even in
    # foreground mode. The route table is global here -- with no project file
    # to consult, every registered route is a candidate.
    sibling_env = {
        port_env_name(r.name): str(r.port) for r in store.list() if r.port and r.name != name
    }
    # A variable the command uses but no registered route provides would
    # expand to an empty string -- the app then points nowhere, and the
    # failure shows up far away from the cause. Foreground mode does not read
    # a project file, so this is a warning, not an error.
    unresolved = [
        var
        for var in referenced_port_vars(cmd)
        if var not in sibling_env and var != port_env_name(name)
    ]
    if unresolved:
        s.err_console.print(
            "warning: "
            + ", ".join(f"${var}" for var in unresolved)
            + " will be empty -- no registered route provides it "
            "(start that route first, or use a devproxy.toml)"
        )

    if daemon:
        _up_daemon(
            name,
            cmd,
            paths=paths,
            config=config,
            store=store,
            port=port,
            ready_timeout=ready_timeout,
            health_check=health_check,
            sibling_env=sibling_env,
        )
        raise typer.Exit(EXIT_OK)

    try:
        rc = runner.run(
            name,
            cmd,
            port=port,
            ready_timeout=ready_timeout,
            on_ready=on_ready,
            extra_env=sibling_env,
            health_check=health_check,
        )
    except PreconditionError as e:
        # Caddy not running is an unmet precondition, not a runtime failure -- exit 3
        s.fail(str(e), EXIT_PRECONDITION)
    except (UpError, RouteStoreError, RouteTableError) as e:
        # The arguments were validated above; UpError here means the child process or the
        # readiness wait failed
        s.fail(str(e))
    raise typer.Exit(rc)


# How many lines of the supervisor's own report a failed daemon start
# quotes. The report is several lines (the reason, the app log path, the
# app's last output) -- quoting one of them would drop the reason.
_SUPERVISOR_TAIL_LINES = 10


def _up_daemon(
    name: str,
    cmd: list[str],
    *,
    paths,
    config,
    store,
    port: int | None,
    ready_timeout: int | None,
    health_check: str | None,
    sibling_env: dict[str, str],
) -> None:
    """Dispatch the detached supervisor and wait for it to become ready.

    The supervisor owns everything the foreground up would do -- starting the
    app, the log pump, route registration, signal handling. This side only
    dispatches it and waits for the two events that make "daemon started"
    true: the route is in the table under this supervisor, and the port
    answers.
    """
    app_log = route_log_path(paths, name)
    supervisor_log = supervisor_log_path(paths, name)
    request = UpRequest(
        name=name,
        cmd=cmd,
        port=port,
        ready_timeout=ready_timeout,
        # The app detaches from the terminal, so its output must go to the
        # usual route log -- devproxy logs <name> keeps working unchanged.
        log_path=app_log,
        extra_env=sibling_env,
        health_check=health_check,
    )
    proc: subprocess.Popen | None = None
    try:
        try:
            proc = spawn_supervisor(request, supervisor_log)
        except OSError as e:
            s.fail(f"cannot start the supervisor process: {e}")
        # The supervisor enforces the ready timeout itself; the margin covers its
        # own startup, reclaiming a same-named route, and store lock contention.
        timeout = (
            ready_timeout if ready_timeout is not None else config.ready_timeout
        ) + READY_MARGIN
        route, reason = wait_supervisor_ready(store, name, proc, timeout, health_check)
    except KeyboardInterrupt:
        # Ctrl-C while waiting: cancel the start the way the foreground up
        # does -- SIGTERM stops the supervisor, whose own signal path tears
        # down whatever it already started. Without this, a bare traceback
        # would leave the daemon coming up after the user said stop.
        #
        # The spawn sits inside this try on purpose: a Ctrl-C in the window
        # between "the supervisor exists" and "the wait started" would
        # otherwise leave the supervisor running with nobody watching it.
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        raise typer.Exit(130) from None
    if route is None:
        _fail_daemon_start(reason, proc, supervisor_log, app_log)
    s.console.print(f"✅ https://{route.domain}  (port {route.port})")
    s._print_trust_hint_if_needed(paths, config)
    s.console.print(f"Logs: devproxy logs {name}")


def _fail_daemon_start(reason: str, proc, supervisor_log: Path, app_log: Path) -> NoReturn:
    """Report a failed daemon start and exit.

    The exit code follows the supervisor's own: it exits 3 for an unmet
    precondition (Caddy not running, Caddyfile missing) -- the same code the
    foreground up would produce, so scripts can branch identically.

    The supervisor's own report is quoted as a block: it is several lines
    (the reason, the app log path, the app's last output), and quoting only
    its last line would drop the reason itself.
    """
    try:
        lines = supervisor_log.read_text(encoding="utf-8", errors="replace").splitlines()
        lines = [line.strip() for line in lines if line.strip()]
    except OSError:
        lines = []
    code = EXIT_PRECONDITION if proc.poll() == 3 else EXIT_FAIL
    detail = ""
    if lines:
        quoted = "\n     ".join(lines[-_SUPERVISOR_TAIL_LINES:])
        detail = f"\n   supervisor said:\n     {quoted}"
    s.fail(
        f"{reason}\n   supervisor log: {supervisor_log}\n   app log: {app_log}{detail}",
        code,
    )
