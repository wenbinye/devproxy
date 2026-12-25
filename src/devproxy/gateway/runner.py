"""Subprocess lifecycle for up: port allocation, start, readiness wait,
signal forwarding, group cleanup.

Following devp's proven approach: the child starts with
start_new_session=True (its own process group), signals are forwarded to the
group, and on exit the group gets SIGTERM -> SIGKILL so no grandchildren are
left behind.

pid-reuse protection: the leader is kept as a zombie (waitid + WNOWAIT)
until the group cleanup finishes -- while the zombie exists the kernel will
not reuse its pid, so killpg necessarily hits the original process group.
Only when the leader has already been reaped elsewhere and the recorded
identity no longer matches do we give up group cleanup.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from types import FrameType
from typing import Any

from devproxy.core.config import Config
from devproxy.core.logs import RotatingLogWriter
from devproxy.gateway.caddy import CaddyAdmin
from devproxy.gateway.health import health_url
from devproxy.gateway.health import probe as probe_health
from devproxy.gateway.names import domain_for
from devproxy.gateway.names import port_env_name
from devproxy.gateway.names import validate_name
from devproxy.gateway.portowner import port_owner
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import RouteTable
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.store import RouteStore
from devproxy.gateway.store import RouteStoreError

HEARTBEAT_INTERVAL = 30.0

# os.waitid's WNOWAIT is only available on some Unixes. When absent we fall
# back to Popen.wait(), which reaps the leader early -- stop_process_group
# then gives up on group cleanup (better to leave a stray process than to
# signal a pgid that may have been reused).
_HAS_WAITID = hasattr(os, "waitid") and hasattr(os, "WNOWAIT")

# macOS has no WNOWAIT, so the exit status cannot be read without reaping.
# This marker says "it exited, but the code only becomes readable after the
# cleanup phase reaps the leader". Outside the real range: a signal death is
# -1..-64.
_EXIT_CODE_PENDING = -999


class _RouteGone(Exception):
    """The route is gone from the route table (the user ran down, or a new up
    took it over)."""


class UpError(RuntimeError):
    """up failed."""


class PreconditionError(UpError):
    """A precondition is not met (e.g. Caddy is not running) -- the CLI should
    map this to exit code 3."""


@dataclass
class UpRequest:
    """Input for one up. Parameters are consolidated here so the orchestration
    function does not keep growing."""

    name: str
    cmd: list[str]
    port: int | None = None
    ready_timeout: int | None = None
    on_ready: Callable[[str, int], None] | None = None
    # Working directory for the child. None = inherit devproxy's current
    # directory (old behavior). The project-level config (devproxy.toml)
    # lives in the project root and commands usually must run **there** --
    # when the user runs sync from a subdirectory, the app's cwd must still
    # be the project root.
    cwd: Path | None = None
    # Declaration source (absolute path of devproxy.toml). Stored in the
    # route table; `devproxy up --prune` uses it to decide "was this route
    # declared by this file?".
    source: str | None = None
    # Log file for app output. When set, the child's output is captured in a
    # pipe and written to this file by devproxy itself -- only holding the
    # handle ourselves allows rotation at runtime (see core.logs). None =
    # output inherits the current terminal (old behavior of foreground
    # `devproxy up`).
    log_path: Path | None = None
    # Extra environment variables for the child. This is how a sibling
    # route's port reaches an app that needs it (a frontend proxying to
    # its API): devproxy exports DEVPROXY_<NAME>_PORT for every other
    # route of the same project.
    extra_env: dict[str, str] = field(default_factory=dict)
    # Optional HTTP health check (a path like "/health", or a full URL).
    # When set, the route only becomes ready once the app actually answers
    # with a 2xx -- "the port accepts connections" is not enough. None =
    # the TCP check alone (the default, and the old behavior).
    health_check: str | None = None
    # Pid of the process that supervises this up (the daemon supervisor
    # declares itself before running). Copied into the route table so
    # down / prune / a later up can stop the **supervisor** -- which owns
    # the app's lifecycle (child group, log pump, deregistration) -- instead
    # of only the app group. None = the caller supervises in-process
    # (foreground up, sync worker): there is no separate process to signal.
    supervisor_pid: int | None = None
    # Process start time of supervisor_pid, captured when the supervisor declares
    # itself; recorded for the same pid-reuse guard as Route.proc_start.
    supervisor_process_start: str | None = None


# How many lines of the app's own output a failure message quotes.
_APP_LOG_TAIL_LINES = 10

# How much of the log file is read to get those lines (a route log can grow
# to megabytes; the tail is all the user needs).
_APP_LOG_TAIL_BYTES = 8192


def _app_log_context(req: UpRequest) -> tuple[Path, list[str]] | None:
    """The app's log file and its last lines; None when the output was not
    captured into a file.

    The exit code alone says nothing about *why* the app failed -- "Address
    already in use" lives in the app's own output. In the background modes
    that output is captured into the route log, so the failure message has
    to quote it: otherwise the user is left with "child exited first
    (code=98)" and no way to find the reason.

    In the foreground single-route mode the output goes to the terminal
    (the user is looking right at it), so there is nothing to quote.
    """
    if req.log_path is None:
        return None
    try:
        with req.log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _APP_LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return req.log_path, []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return req.log_path, [line.rstrip() for line in lines if line.strip()][-_APP_LOG_TAIL_LINES:]


def _app_log_suffix(req: UpRequest) -> str:
    """The block a failure message gets about the app's output. Empty when
    the output was not captured into a file.

    How much is quoted depends on where this message will land:

    - No supervisor (the sync worker): the message is written to the route
      log -- the very file the app's output is in -- and the sync summary
      quotes that file's tail. Quoting the output here too would show every
      line twice, so a pointer to the file is enough.
    - Daemon supervisor: the message goes to the *supervisor* log, a
      different file. The quote of the app's output there is the only place
      the reader sees the real reason, so it is quoted in full.
    """
    if req.log_path is None:
        return ""
    if req.supervisor_pid is None:
        return f"\n   app log: {req.log_path}"
    context = _app_log_context(req)
    if context is None:
        return ""
    path, lines = context
    block = f"\n   app log: {path}\n   last output:"
    for line in lines:
        block += f"\n     {line}"
    return block


def _start_log_pump(stream, path: Path) -> None:
    """Move the child's output into the log file (background thread).

    This thread **must keep draining the pipe** -- once the pipe buffer is
    full, the child's next write blocks and the app mysteriously hangs. So:
    on write failure (disk full and the like) discard the content but keep
    reading; only stop on a real EOF.
    """

    def pump() -> None:
        writer = RotatingLogWriter(path)
        try:
            while True:
                try:
                    chunk = stream.readline()
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                writer.write(chunk)
        finally:
            writer.close()
            try:
                stream.close()
            except OSError:
                pass

    thread = threading.Thread(target=pump, name="devproxy-log-pump", daemon=True)
    thread.start()


class _ChildHandle:
    """A started child process and its process group identity, shared by
    signal handling and cleanup."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.pgid: int | None = None
        self.start: str | None = None


def alloc_port() -> int:
    """Bind :0 to get a random free port, then release it immediately. There
    is a tiny race window."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def reachable(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _port_in_use_message(port: int) -> str:
    """Why the port could not be used -- and who is using it.

    "port 18180 is already in use" sends the reader off to hunt with `ss`.
    The holder's pid and command line are one lookup away, so name them
    here: the usual cause is another project (or another worktree of the
    same project) already running on that port.
    """
    message = f"port {port} is already in use"
    owner = port_owner(port)
    if owner is None:
        return message
    detail = owner.command or "?"
    return f"{message} (held by pid {owner.pid}: {detail})"


def _config_hosts_contains(config: object, domain: str) -> bool:
    """Find a host match in the structured JSON from /config/.

    Do not substring-match the whole JSON: the user's sites.caddy may contain
    `header X-Dev "foo.test"` or a TLS SAN with that domain, and a substring
    match would treat it as a live route, so a genuinely lost route would
    never be rewritten.
    """
    apps = config.get("apps") if isinstance(config, dict) else None
    http = apps.get("http") if isinstance(apps, dict) else None
    servers = http.get("servers") if isinstance(http, dict) else None
    if not isinstance(servers, dict):
        return False
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        routes = server.get("routes")
        if not isinstance(routes, list):
            continue
        for route in routes:
            matches = route.get("match") if isinstance(route, dict) else None
            if not isinstance(matches, list):
                continue
            for match in matches:
                hosts = match.get("host") if isinstance(match, dict) else None
                if isinstance(hosts, list) and domain in hosts:
                    return True
    return False


def _route_live(admin: CaddyAdmin, domain: str) -> bool:
    """Whether the route is really in Caddy's current config (judged
    structurally from host lists)."""
    code, body = admin.api("GET", "/config/")
    if code != 200 or body is None:
        return False
    return _config_hosts_contains(body, domain)


def _process_state(pid: int) -> str:
    """The first character of the process state ("R"/"S"/"Z"/...); "" when unknown.

    `ps` does **not** reap, so asking it keeps an exited child a zombie --
    exactly what the process-group cleanup needs: the pgid must stay pinned
    until after the group has been signaled, otherwise the pid could be reused
    and a blind killpg would hit an unrelated group.
    """
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip()[:1]


def pid_is_running(pid: int) -> bool:
    """Whether the process exists and is not a zombie (a zombie counts as
    exited).

    On platforms without /proc (macOS) fall back to `ps -o stat=`; when
    neither works, treat it as "exited" -- the cleanup flow waits for "no
    longer running", not "the pid still exists".
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        state = _process_state(pid)
        return bool(state) and state != "Z"
    fields = stat.rsplit(")", 1)[1].split()
    return bool(fields) and fields[0] != "Z"


def _leader_status(proc: subprocess.Popen) -> int | None:
    """Non-blocking read of the leader's exit status without reaping
    (WNOWAIT); None = still running.

    On platforms without WNOWAIT (macOS) the status cannot be read without
    reaping, and **reaping here would be wrong**: the leader must stay a
    zombie until the process group has been cleaned up, otherwise the pgid
    loses its protection and a blind killpg could hit an unrelated group.
    So we ask `ps` instead (it does not reap) and report
    _EXIT_CODE_PENDING -- the real code becomes readable once the cleanup
    phase reaps the leader.
    """
    if proc.returncode is not None:
        return proc.returncode
    if _HAS_WAITID:
        try:
            info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except (ChildProcessError, OSError):
            return proc.poll()
        if info is None:
            return None
        if info.si_code == getattr(os, "CLD_EXITED", None):
            return info.si_status
        return -info.si_status
    if _process_state(proc.pid) == "Z":
        return _EXIT_CODE_PENDING
    return None


def _wait_leader(proc: subprocess.Popen) -> int:
    """Wait for the leader to exit, leaving reaping to the cleanup phase (the
    pid is not reused while it is a zombie)."""
    # On macOS every poll spawns `ps` (the leader's state cannot be read
    # without reaping it), so poll less often there.
    interval = 0.1 if _HAS_WAITID else 0.3
    while True:
        status = _leader_status(proc)
        if status is not None:
            return status
        time.sleep(interval)


def _wait_exit_unreaped(proc: subprocess.Popen, timeout: float) -> bool:
    """Wait for the leader to exit but keep it as a zombie; returns whether
    the pgid is still "pinned" (not reaped).

    A False return means the platform lacks WNOWAIT or the leader was already
    reaped elsewhere -- in that case the caller must give up the subsequent
    group cleanup.
    """
    if not _HAS_WAITID:
        # No WNOWAIT: wait for the zombie state with ps (which does not reap),
        # so the leader stays unreaped and the pgid stays pinned until the
        # caller has signaled the group.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _process_state(proc.pid) == "Z":
                return True
            time.sleep(0.05)
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except (ChildProcessError, OSError):
            return False
        if info is not None:
            return True
        time.sleep(0.05)
    # Timed out without exiting: the leader is still alive, so the pid will
    # not be reused either
    return True


def stop_process_group(
    proc: subprocess.Popen | None,
    pgid: int | None = None,
    sig: int = signal.SIGTERM,
    expected_start: str | None = None,
) -> None:
    """Signal the child process group -> bounded wait -> SIGKILL the group,
    so no grandchildren are left either.

    pgid is captured at startup: when the leader exits first (the launcher
    case) grandchildren remain in the process group.

    Safety precondition: when signaling, the leader must still be unreaped (a
    zombie counts), or the recorded start time must match the pgid's current
    identity. Once the leader is reaped, the pid/pgid may be reused by the
    kernel, and a blind killpg would kill an unrelated process group.
    """
    if proc is None:
        return
    if pgid is None:
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            pgid = proc.pid

    if proc.returncode is not None:
        # Leader already reaped elsewhere: only signal the group when the
        # identity still matches.
        if expected_start is None or proc_start_time(pgid) != expected_start:
            print(
                f"⚠️  devproxy: leader of process group {pgid} was reaped and "
                "its identity cannot be verified; skipping group cleanup "
                "(grandchildren may remain)",
                file=sys.stderr,
            )
            return
        try:
            os.killpg(pgid, sig)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        return

    # Leader not reaped (alive or zombie) -> the pid cannot be reused, so
    # signaling the group is safe.
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass

    if _wait_exit_unreaped(proc, 5):
        # Leader has exited but is still a zombie and the pgid is still
        # pinned: send one more signal to clear grandchildren in the group.
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _wait_group_gone(pid: int, expected_start: str, timeout: float) -> bool:
    """Poll until the pid is no longer a "running process" (zombies included)
    or its identity changed."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_is_running(pid):
            return True
        if proc_start_time(pid) != expected_start:
            return True
        time.sleep(0.05)
    return False


def kill_pid_group(pid: int, proc_start: str | None = None, timeout: float = 5.0) -> bool:
    """Kill a leftover child from the previous up by process group
    (pid == pgid).

    routes.json survives restarts and pids are recycled by the OS -- signal
    only when the current process start time matches what was recorded at
    registration; if the identity does not match or cannot be verified,
    prefer leaving a stray process over killing an innocent process group
    (up's own finally still cleans up its children through the direct
    handle).

    SIGTERM first, then SIGKILL if it still has not exited after a bounded
    wait -- consistent with stop_process_group's policy, and it guarantees
    the listening port is released on return. Returns whether a signal was
    actually sent to a verified process group.
    """
    current = proc_start_time(pid)
    if current is None:
        return False  # process gone, or its identity cannot be read -- nothing to signal
    if proc_start is None:
        print(
            f"⚠️  cannot verify the identity of process {pid} "
            "(route table is missing proc_start); skipping cleanup",
            file=sys.stderr,
        )
        return False
    if proc_start != current:
        print(
            f"⚠️  pid {pid} was reused "
            "(recorded start time does not match the current one); skipping cleanup",
            file=sys.stderr,
        )
        return False
    if not pid_is_running(pid):
        return False  # only a zombie remains; the port is already released
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    if _wait_group_gone(pid, proc_start, timeout):
        return True
    # SIGTERM timed out and the identity still matches -> escalate to SIGKILL
    if proc_start_time(pid) != proc_start or not pid_is_running(pid):
        return True
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    _wait_group_gone(pid, proc_start, 2.0)
    return True


def proc_start_time(pid: int) -> str | None:
    """Read the process "identity": /proc/<pid>/stat field 22 (start time,
    clock ticks).

    Pids are recycled by the OS, and the pid alone cannot tell whether it is
    still the original process -- the start time is the standard way to
    detect pid reuse. On platforms without /proc (macOS) fall back to
    `ps -o lstart=`. Return None when neither works (= cannot verify).
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        try:
            proc = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout.strip() or None
    # Field 2, comm, is parenthesized and may contain spaces -- split only
    # after the last ')'. After the split the first field is field 3 state,
    # and field 22 starttime is at index 19.
    fields = stat.rsplit(")", 1)[1].split()
    if len(fields) <= 19:
        return None
    return fields[19]


def _same_owner(current: Route, expected: Route) -> bool:
    """Ownership check for same-named routes: matching name is not enough;
    pid/port must match too."""
    return (
        current.name == expected.name
        and current.pid == expected.pid
        and current.port == expected.port
    )


class UpRunner:
    heartbeat_interval = HEARTBEAT_INTERVAL

    def __init__(self, store: RouteStore, config: Config, admin: CaddyAdmin):
        self.store = store
        self.config = config
        self.admin = admin

    def run(
        self,
        name: str,
        cmd: list[str],
        port: int | None = None,
        ready_timeout: int | None = None,
        on_ready: Callable[[str, int], None] | None = None,
        extra_env: dict[str, str] | None = None,
        health_check: str | None = None,
    ) -> int:
        """CLI-compatible entry point; the real orchestration lives in
        `_execute`.

        The parameter signature is kept for now (cli/up.py calls it
        positionally/by keyword); internally everything is consolidated into
        UpRequest so new options need not spread into the orchestration
        logic.
        """
        return self.run_request(
            UpRequest(
                name=name,
                cmd=list(cmd),
                port=port,
                ready_timeout=ready_timeout,
                on_ready=on_ready,
                extra_env=dict(extra_env or {}),
                health_check=health_check,
            )
        )

    def run_request(self, req: UpRequest) -> int:
        """Execute one up from an UpRequest -- the single orchestration entry
        point.

        `run()` is only a thin wrapper that consolidates positional
        parameters into an UpRequest; callers that need extra information
        such as cwd / source (the background worker of `devproxy up`)
        construct an UpRequest directly and call this.
        """
        return self._execute(req)

    def _execute(self, req: UpRequest) -> int:
        self._validate_request(req)
        if not self.admin.is_alive():
            raise PreconditionError(
                "Caddy is not running (Admin API unreachable); run devproxy setup first or start Caddy"
            )

        # Clean up any same-named route first (taking down the old child too)
        self._reclaim_existing(req.name)
        port = self._choose_port(req.port)

        stop = threading.Event()
        child = _ChildHandle()
        old_handlers = self._install_handlers(stop, child)
        route: Route | None = None
        registered = False
        watcher: threading.Thread | None = None
        try:
            proc = self._spawn(req, port, child)
            self._wait_ready(req, proc, port, self._timeout(req), health_check=req.health_check)

            route = self._make_route(req, port, child)
            # Set the flag before registering: a signal may arrive inside
            # mutate (validate+reload, a window of seconds) and raise
            # SystemExit, in which case finally must still try to deregister
            # so no route points at a dead port; conditional removal ensures
            # a new same-named route is not deleted by mistake.
            registered = True
            self.store.mutate(lambda t: t.upsert(route))
            watcher = threading.Thread(target=self._watch, args=(route, stop), daemon=True)
            watcher.start()
            if req.on_ready is not None:
                req.on_ready(route.domain, port)
            rc = _wait_leader(proc)
        finally:
            stop.set()
            # Kill the process group before join/deregister: this shortens
            # the cleanup window and prevents the watcher from writing the
            # route back after the child dies.
            stop_process_group(child.proc, child.pgid, expected_start=child.start)
            if watcher is not None:
                watcher.join(timeout=10)
            if registered and route is not None:
                self._deregister(route)
            for s, handler in old_handlers.items():
                signal.signal(s, handler)
        if rc == _EXIT_CODE_PENDING:
            # The exit code only becomes readable once the leader is reaped; on
            # macOS the reaping had to wait for the group cleanup.
            reaped = child.proc.returncode if child.proc is not None else None
            rc = reaped if reaped is not None else 0
        # When killed by a signal wait() returns -n; map it to the shell
        # convention 128+n
        return 128 - rc if rc < 0 else rc

    def _validate_request(self, req: UpRequest) -> None:
        try:
            validate_name(req.name)
        except ValueError as e:
            raise UpError(str(e)) from e
        if req.port is not None and not (1 <= req.port <= 65535):
            raise UpError(f"invalid port {req.port}: must be between 1 and 65535")

    def _timeout(self, req: UpRequest) -> int:
        return req.ready_timeout if req.ready_timeout is not None else self.config.ready_timeout

    def _reclaim_existing(self, name: str) -> None:
        """Unregister the old same-named route and kill the old child.

        "Read old route + remove" must happen in the same mutate callback
        (holding flock), otherwise a concurrent up/down can slip in between
        the check and the write and delete the other's live route. The old
        route is carried out of the lock through a closure container, and
        killing the process happens outside the lock (it may take several
        seconds).
        """
        if self.store.get(name) is None:
            return
        removed: list[Route] = []

        def apply(t: RouteTable) -> None:
            old = t.get(name)
            if old is not None:
                removed.append(old)
                t.remove(name)

        self.store.mutate(apply)
        if not removed:
            return
        old = removed[0]
        if old.supervisor_pid:
            # Daemon route: the supervisor owns the app's lifecycle -- its own
            # signal handler stops the app group and deregisters the route.
            # Stopping the supervisor first is the graceful path; when it is
            # already gone (kill -9 orphan) this is a no-op and the app-group
            # kill below does the work.
            kill_pid_group(old.supervisor_pid, old.supervisor_process_start)
        if old.pid:
            kill_pid_group(old.pid, old.proc_start)

    def _choose_port(self, explicit: int | None) -> int:
        if explicit is None:
            return alloc_port()
        # The old process has already been waited out in _reclaim_existing
        # (kill_pid_group returns only after the port is released); probing
        # here is what reliably answers "is another service really holding
        # it".
        if reachable(explicit, timeout=0.2):
            raise UpError(_port_in_use_message(explicit))
        return explicit

    def _spawn(self, req: UpRequest, port: int, child: _ChildHandle) -> subprocess.Popen:
        env = dict(os.environ, PORT=str(port))
        # The app's own port under the same naming scheme the siblings
        # use, so a command can refer to itself the same way it refers
        # to the others.
        env[port_env_name(req.name)] = str(port)
        # Sibling route ports (DEVPROXY_<NAME>_PORT) and any other
        # project-level variables. They are set **after** PORT, so a
        # project cannot accidentally shadow the port devproxy assigned.
        env.update(req.extra_env)
        try:
            # cwd=None behaves exactly as before (inherit the current working
            # directory); when cwd is set, place the child in that directory
            # (the project root).
            extra: dict[str, Any] = {}
            if req.log_path is not None:
                # Capture into a pipe: devproxy writes the log file itself so
                # it can rotate at runtime. The cost is an extra pump thread
                # -- it **must keep draining the pipe** or the child will
                # hang once the pipe buffer fills.
                extra = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
            proc = subprocess.Popen(req.cmd, env=env, cwd=req.cwd, start_new_session=True, **extra)
        except OSError as e:
            # Covers FileNotFoundError / PermissionError / Exec format error:
            # all map to UpError so the CLI prints a formatted error instead
            # of a raw traceback.
            raise UpError(f"cannot start command {req.cmd[0]!r}: {e}") from e
        child.proc = proc
        child.pgid = proc.pid  # start_new_session=True -> child is process group leader
        child.start = proc_start_time(proc.pid)
        if req.log_path is not None and proc.stdout is not None:
            _start_log_pump(proc.stdout, req.log_path)
        return proc

    def _wait_ready(
        self,
        req: UpRequest,
        proc: subprocess.Popen,
        port: int,
        timeout: int,
        health_check: str | None = None,
    ) -> None:
        """Wait until the app is ready: the port accepts connections, and (when
        a health check is declared) the app answers it with a 2xx.

        Both stages share one deadline: ready_timeout is the time the app has
        to become ready, not the time per stage.
        """
        # time.monotonic(), not time.time(): the rest of the timeouts in this
        # repository use the monotonic clock, and a wall-clock jump (NTP sync,
        # manual date change) would otherwise shorten or extend the deadline
        # arbitrarily.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = _leader_status(proc)
            if status is not None:
                if status == _EXIT_CODE_PENDING:
                    raise UpError(
                        "child exited before it became ready; not registered" + _app_log_suffix(req)
                    )
                raise UpError(
                    f"child exited first (code={status}); not registered" + _app_log_suffix(req)
                )
            if reachable(port, timeout=1):
                if health_check is not None:
                    self._wait_health(req, proc, health_check, port, deadline)
                return
            time.sleep(0.3)
        raise UpError(
            f"ready timeout ({timeout}s) -- the app may not be using $PORT; "
            "specify one explicitly with --port" + _app_log_suffix(req)
        )

    def _wait_health(
        self,
        req: UpRequest,
        proc: subprocess.Popen,
        health_check: str,
        port: int,
        deadline: float,
    ) -> None:
        """The port is open; now the app must actually answer the check.

        A listening socket only proves that *something* bound the port. The
        health check is what separates "the app is serving" from "the app
        started but its dependencies are broken" -- so it is retried until the
        deadline, and a failing check fails the up.
        """
        last = "no response"
        while True:
            status = _leader_status(proc)
            if status is not None:
                if status == _EXIT_CODE_PENDING:
                    raise UpError(
                        "child exited before the health check passed; not registered"
                        + _app_log_suffix(req)
                    )
                raise UpError(
                    f"child exited first (code={status}); not registered" + _app_log_suffix(req)
                )
            ok, last = probe_health(health_check, port)
            if ok:
                return
            if time.monotonic() >= deadline:
                raise UpError(
                    "health check did not pass within the ready timeout: "
                    f"{health_url(health_check, port)} ({last})" + _app_log_suffix(req)
                )
            time.sleep(0.5)

    def _make_route(self, req: UpRequest, port: int, child: _ChildHandle) -> Route:
        proc = child.proc
        if proc is None:  # pragma: no cover - only called after _spawn succeeds
            raise UpError("internal error: child process has not started")
        return Route(
            name=req.name,
            domain=domain_for(req.name, self.config.domain_suffix),
            port=port,
            mode="up",
            upstream=f"127.0.0.1:{port}",
            command=list(req.cmd),
            pid=proc.pid,
            proc_start=child.start,
            supervisor_pid=req.supervisor_pid,
            supervisor_process_start=req.supervisor_process_start,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            source=req.source,
            # What the app was actually started with -- the sibling ports it
            # was told about. A later sync compares this with the current
            # ports to spot a stale pointer.
            env={port_env_name(req.name): str(port), **req.extra_env},
        )

    def _deregister(self, route: Route) -> None:
        """Deregister the route this process registered -- a new same-named
        route must not be deleted by mistake."""

        def apply(t: RouteTable) -> None:
            current = t.get(route.name)
            if current is not None and _same_owner(current, route):
                t.remove(route.name)

        try:
            self.store.mutate(apply)
        except Exception:
            # Swallowing it silently would leave a stale route pointing at a
            # killed child -- the user must be told
            print(
                f"⚠️  devproxy: deregistration failed; to remove the stale route "
                f"run devproxy down {route.name}",
                file=sys.stderr,
            )

    def _install_handlers(
        self, stop: threading.Event, child: _ChildHandle
    ) -> dict[int, signal.Handlers | Callable[[int, FrameType | None], Any] | int | None]:
        def on_signal(signum, frame):
            # Ignore a second signal during cleanup so finally is not
            # interrupted and leaves stragglers
            if stop.is_set():
                return
            stop.set()
            if child.pgid is not None:
                child_sig = signal.SIGINT if signum == signal.SIGINT else signal.SIGTERM
                try:
                    os.killpg(child.pgid, child_sig)
                except (ProcessLookupError, PermissionError):
                    pass
            raise SystemExit(128 + signum)

        return {
            s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }

    def _watch(self, route: Route, stop: threading.Event) -> None:
        """Every heartbeat_interval seconds, confirm the route is still in
        Caddy.

        Routes are file-based, and normally a Caddy restart loads them
        automatically; this self-check covers "Caddy was started with a
        different config" and "someone edited the rendered output by hand".
        The check for "is it still in the route table" must live inside the
        mutate callback, under the same flock as the write-back -- if the
        check were outside the lock, down could slip in exactly between the
        check and the write-back and resurrect a just-unregistered route as
        an entry pointing at a dead port.

        Failures must not be swallowed silently: when Caddy reload keeps
        failing the user has to know, otherwise routes return 404/502 while
        `devproxy list` still shows everything is fine. The same error is
        reported only once (deduplicated by error text); an unknown exception
        is logged and then ends the thread.
        """
        last_error: str | None = None
        while not stop.wait(self.heartbeat_interval):
            try:
                if _route_live(self.admin, route.domain):
                    continue

                def apply(t: RouteTable) -> None:
                    current = t.get(route.name)
                    if current is None:
                        raise _RouteGone  # user already unregistered -- do not resurrect
                    if not _same_owner(current, route):
                        raise _RouteGone  # new same-named up took over -- old heartbeat must not overwrite

                    t.upsert(route)

                # An exception raised from the callback escapes mutate before
                # render/write/reload, so the transaction ends without writing
                # anything -- it neither resurrects the route nor wastes a
                # reload
                try:
                    self.store.mutate(apply)
                except _RouteGone:
                    return  # route no longer exists; end the thread
            except (RouteStoreError, RouteTableError, OSError) as e:
                message = f"{type(e).__name__}: {e}"
                if message != last_error:
                    print(
                        f"⚠️  devproxy: heartbeat failed for route {route.name} "
                        f"(will keep retrying): {message}",
                        file=sys.stderr,
                    )
                    last_error = message
            except Exception as e:  # an unknown exception must not kill the daemon thread silently
                print(
                    f"⚠️  devproxy: heartbeat for route {route.name} hit an "
                    f"unexpected exception; stopping: {e}",
                    file=sys.stderr,
                )
                return
