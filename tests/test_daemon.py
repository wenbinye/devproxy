"""`devproxy up --daemon` 的行为测试。

两层：

- **端到端（真进程）**：一个假的 caddy 二进制（validate/reload 一律成功）
  加一个假的 Admin API server（is_alive 为真）撑起**真实的** build_context，
  于是 `up --daemon` 会拉起真实的监督进程、真实的子进程，走真实的路由表
  事务。断言落在进程、路由表与日志文件本身。
- **单元**：wait_supervisor_ready 的各个分支、supervisor_pid 的序列化兼容、
  down / prune / reclaim 的信号顺序。

"真进程"是这里的关键：daemon 语义的一半（监督进程活着、子进程活着、
进程组、信号、注销路由）在单进程里 mock 不出来。
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from devproxy.cli import app
from devproxy.core.config import Config
from devproxy.core.paths import Paths
from devproxy.daemon import supervisor
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import load_table
from devproxy.gateway.runner import UpRunner
from devproxy.gateway.runner import pid_is_running
from devproxy.gateway.runner import reachable
from devproxy.gateway.runner import stop_process_group
from devproxy.gateway.store import RouteStore

from .support import wait_until

# The app under the daemon: bind $PORT and hold it. The readiness probes
# (the supervisor's and up's) connect through the listen backlog -- the app
# never has to accept anything.
APP_HOLD_PORT = """
import os, socket, time
print('daemon app ready on', os.environ['PORT'], flush=True)
sock = socket.socket()
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(('127.0.0.1', int(os.environ['PORT'])))
sock.listen(8)
time.sleep(300)
"""

# The same, but it leaves on its own ~3s after binding: long enough for
# `up --daemon` to see the route and the port (even on a loaded machine),
# short enough that the test watches the supervisor deregister and exit.
APP_EXIT_AFTER_3S = """
import os, socket, time
sock = socket.socket()
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(('127.0.0.1', int(os.environ['PORT'])))
sock.listen(8)
time.sleep(3)
"""

# An app that speaks HTTP: /health answers with HEALTH_STATUS.
#
# A plain TCPServer, not http.server.HTTPServer: HTTPServer.server_bind()
# runs socket.getfqdn("127.0.0.1") (a reverse-DNS lookup) which on macOS can
# block for tens of seconds -- the app then never starts listening and the
# ready wait times out (measured on the GitHub macOS runners).
APP_HTTP = """
import os, socketserver
from http.server import BaseHTTPRequestHandler

STATUS = int(os.environ.get('HEALTH_STATUS', '200'))

class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def do_GET(self):
        body = b'ok' if STATUS == 200 else b'no'
        self.send_response(STATUS)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, format, *args):
        pass

class Server(socketserver.TCPServer):
    allow_reuse_address = True

Server(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()
"""

# Foreground regression: bind, take one probe, print, exit 0. The output must
# stay on the terminal -- no log capture, no supervisor.
APP_LISTEN_AND_EXIT = """
import os, socket
sock = socket.socket()
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(('127.0.0.1', int(os.environ['PORT'])))
sock.listen(8)
sock.settimeout(5)
try:
    conn, _ = sock.accept()
    conn.close()
except OSError:
    pass
print('hello from foreground app', flush=True)
"""


class FakeCaddy:
    """Fake Caddy: validate/reload always succeed."""

    def validate(self, caddyfile=None):
        return True, "ok"

    def reload(self, caddyfile=None):
        return True, "ok"


class FakeAdmin:
    """Fake Admin API client."""

    def is_alive(self):
        return True

    def api(self, method, path, body=None):
        return 200, {}


class _AdminHandler(BaseHTTPRequestHandler):
    """Minimal stand-in for Caddy's Admin API: /config/ answers 200.

    That is all the real CaddyAdmin needs -- is_alive() and the heartbeat's
    structural host check. The heartbeat re-registering a route is harmless in
    a short test.
    """

    def do_GET(self):
        body = b'{"apps": {}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


@dataclass
class DaemonEnv:
    """The temporary environment the daemon chain runs in."""

    tmp: Path
    config_dir: Path
    state_dir: Path
    server: ThreadingHTTPServer

    @property
    def routes_json(self) -> Path:
        return self.state_dir / "routes.json"

    def routes(self) -> list[dict]:
        if not self.routes_json.exists():
            return []
        table = json.loads(self.routes_json.read_text(encoding="utf-8"))
        return list(table.get("routes", []))

    def route(self, name: str) -> dict | None:
        return next((r for r in self.routes() if r["name"] == name), None)

    def supervisor_log(self, name: str) -> Path:
        return self.state_dir / "supervisors" / f"{name}.log"

    def app_log(self, name: str) -> Path:
        return self.state_dir / "logs" / "routes" / f"{name}.log"

    def stop_admin(self) -> None:
        """Make the Admin API unreachable (as if Caddy were not running)."""
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def daemon_env(tmp_path, monkeypatch):
    """A working environment for the whole daemon chain.

    The fake caddy binary and the fake Admin API server make the **real**
    build_context work inside the real supervisor subprocess -- no stubbing
    of the process boundary, which is where the daemon semantics live.
    """
    config_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    caddy_bin = tmp_path / "caddy"
    caddy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    caddy_bin.chmod(0o755)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AdminHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    admin_port = server.server_address[1]
    (config_dir / "config.toml").write_text(
        f'caddy_bin = "{caddy_bin}"\n'
        f'admin_addr = "127.0.0.1:{admin_port}"\n'
        f'storage = "{data_dir}"\n'
        "ready_timeout = 10\n",
        encoding="utf-8",
    )
    # up/expose require the main Caddyfile to exist
    (config_dir / "Caddyfile").write_text("# test Caddyfile\n", encoding="utf-8")
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("DEVPROXY_STATE_DIR", str(state_dir))
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(data_dir))
    env = DaemonEnv(tmp=tmp_path, config_dir=config_dir, state_dir=state_dir, server=server)
    try:
        yield env
    finally:
        server.shutdown()
        server.server_close()


def _up_daemon(name: str, script: str, *extra: str):
    """`devproxy up <name> --daemon -- python -c <script>`."""
    return CliRunner().invoke(
        app, ["up", name, "--daemon", *extra, "--", sys.executable, "-c", script]
    )


def _down(name: str):
    return CliRunner().invoke(app, ["down", name])


def _cleanup(env: DaemonEnv) -> None:
    """Stop whatever a test left behind (best effort)."""
    for route in env.routes():
        _down(route["name"])


def _pgrep(pattern: str) -> bool:
    """Whether a process matching the pattern exists."""
    result = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=10)
    return bool(result.stdout.strip())


# --------------------------------------------------------------- end to end


def test_up_daemon_returns_after_route_and_port_are_ready(daemon_env):
    """`up --daemon` returns as soon as the route is registered and the port
    answers -- and the supervisor keeps running afterwards."""
    try:
        res = _up_daemon("web", APP_HOLD_PORT)
        assert res.exit_code == 0, res.output

        route = daemon_env.route("web")
        assert route is not None, "the route must be registered"
        # The domain comes from the route table, not from a literal: it is
        # the stronger assertion (the output must name the domain that was
        # actually registered) and it keeps a URL literal out of a substring
        # check (CodeQL reads such a check as an incomplete URL
        # sanitization -- a false positive in a test).
        assert route["domain"] in res.output
        assert route["supervisor_pid"], "the supervisor pid must be in the route table"
        assert route["supervisor_process_start"], "the supervisor's identity must be recorded too"
        assert route["pid"], "the app's pid must be in the route table"
        assert route["mode"] == "up"

        # The supervisor and the app are two separate processes, both alive.
        assert pid_is_running(route["supervisor_pid"])
        assert pid_is_running(route["pid"])
        assert route["supervisor_pid"] != route["pid"]
        assert reachable(route["port"])

        # The supervisor's own log exists; the app's output went to the route log.
        assert daemon_env.supervisor_log("web").exists()
        app_log = daemon_env.app_log("web")
        assert wait_until(
            lambda: app_log.exists() and "daemon app ready" in app_log.read_text(encoding="utf-8")
        ), "the app's output must be captured in its route log"
    finally:
        _cleanup(daemon_env)


def test_down_stops_the_supervisor_and_the_app(daemon_env):
    """down takes down the supervisor first; the supervisor's own cleanup
    stops the app and the route disappears."""
    try:
        assert _up_daemon("web", APP_HOLD_PORT).exit_code == 0
        route = daemon_env.route("web")
        assert route is not None
        supervisor_pid, app_pid = route["supervisor_pid"], route["pid"]

        res = _down("web")
        assert res.exit_code == 0, res.output

        assert wait_until(lambda: not pid_is_running(supervisor_pid)), "the supervisor must exit"
        assert wait_until(lambda: not pid_is_running(app_pid)), "the app must exit"
        assert wait_until(lambda: daemon_env.route("web") is None), "the route must be gone"
    finally:
        _cleanup(daemon_env)


def test_app_exit_deregisters_the_route_and_ends_the_supervisor(daemon_env):
    """The app leaves on its own -> the supervisor unregisters the route and
    exits (the foreground semantics, now in a detached process)."""
    try:
        res = _up_daemon("web", APP_EXIT_AFTER_3S)
        assert res.exit_code == 0, res.output
        route = daemon_env.route("web")
        assert route is not None, "the route was registered while the app was alive"
        supervisor_pid = route["supervisor_pid"]

        assert wait_until(lambda: daemon_env.route("web") is None, timeout=30), (
            "the supervisor must unregister the route when the app exits"
        )
        assert wait_until(lambda: not pid_is_running(supervisor_pid)), (
            "the supervisor must exit too"
        )
    finally:
        _cleanup(daemon_env)


def test_killed_supervisor_leaves_the_app_running_and_the_route_orphaned(daemon_env):
    """kill -9 the supervisor: the app survives (daemon semantics), the route
    stays registered -- and a later up reclaims the orphan."""
    try:
        assert _up_daemon("web", APP_HOLD_PORT).exit_code == 0
        route = daemon_env.route("web")
        assert route is not None
        old_sup, old_app, old_port = route["supervisor_pid"], route["pid"], route["port"]

        os.kill(old_sup, signal.SIGKILL)
        assert wait_until(lambda: not pid_is_running(old_sup)), "the supervisor must be gone"

        # The app is in its own session: killing the supervisor does not touch it.
        assert pid_is_running(old_app), "the app must survive its supervisor"
        assert reachable(old_port)
        assert daemon_env.route("web") is not None, "the route stays registered (orphan)"

        # A same-named up reclaims the orphan: the old app is stopped, a new
        # supervisor takes over.
        res = _up_daemon("web", APP_HOLD_PORT)
        assert res.exit_code == 0, res.output
        assert wait_until(lambda: not pid_is_running(old_app)), "the orphan must be reclaimed"
        new_route = daemon_env.route("web")
        assert new_route is not None
        assert new_route["supervisor_pid"] != old_sup
        assert pid_is_running(new_route["supervisor_pid"])
    finally:
        _cleanup(daemon_env)


def test_down_clears_an_orphaned_daemon(daemon_env):
    """down on an orphan: the app group is stopped and the route is gone."""
    try:
        assert _up_daemon("web", APP_HOLD_PORT).exit_code == 0
        route = daemon_env.route("web")
        assert route is not None
        supervisor_pid, app_pid = route["supervisor_pid"], route["pid"]

        os.kill(supervisor_pid, signal.SIGKILL)
        assert wait_until(lambda: not pid_is_running(supervisor_pid))

        res = _down("web")
        assert res.exit_code == 0, res.output
        assert wait_until(lambda: not pid_is_running(app_pid)), (
            "down must stop the app of an orphaned daemon"
        )
        assert daemon_env.route("web") is None
    finally:
        _cleanup(daemon_env)


def test_daemon_start_without_caddy_exits_3_like_the_foreground(daemon_env):
    """Caddy not running is an unmet precondition -- the daemon reports the
    same exit code the foreground up would, and points at the supervisor log."""
    daemon_env.stop_admin()
    try:
        res = _up_daemon("web", APP_HOLD_PORT)
        assert res.exit_code == 3, res.output
        assert "supervisor log:" in res.output, "the failure must say where to look"
        log = daemon_env.supervisor_log("web")
        assert wait_until(lambda: log.exists() and log.read_text(encoding="utf-8").strip())
        assert "Caddy is not running" in log.read_text(encoding="utf-8")
    finally:
        _cleanup(daemon_env)


def test_daemon_start_with_a_broken_command_reports_the_cause(daemon_env):
    """A command that cannot be started: the supervisor's message reaches the
    terminal and the exit code is a runtime failure."""
    try:
        res = CliRunner().invoke(
            app, ["up", "web", "--daemon", "--", str(daemon_env.tmp / "does-not-exist")]
        )
        assert res.exit_code == 1, res.output
        assert "cannot start command" in res.output
        assert "supervisor log:" in res.output
    finally:
        _cleanup(daemon_env)


def test_foreground_up_is_unchanged(daemon_env, capfd):
    """Without --daemon nothing moves: the output stays on the terminal (the
    app writes to the process's own stdout fd -- CliRunner's buffer never sees
    it), no supervisor, no log capture, and the route is gone when the app
    exits."""
    try:
        res = CliRunner().invoke(
            app, ["up", "web", "--", sys.executable, "-c", APP_LISTEN_AND_EXIT]
        )
        assert res.exit_code == 0, res.output
        assert "hello from foreground app" in capfd.readouterr().out
        assert daemon_env.route("web") is None, "the foreground up deregisters on exit"
        assert not daemon_env.app_log("web").exists(), (
            "the foreground output must not be captured in a log file"
        )
        assert not daemon_env.supervisor_log("web").exists()
    finally:
        _cleanup(daemon_env)


def test_up_daemon_with_a_health_check(daemon_env):
    """The health check travels with the request: the supervisor waits for the
    2xx answer, and up confirms it before returning."""
    try:
        res = _up_daemon("web", APP_HTTP, "--health-check", "/health")
        assert res.exit_code == 0, res.output
        route = daemon_env.route("web")
        assert route is not None
        assert pid_is_running(route["supervisor_pid"])
    finally:
        _cleanup(daemon_env)


def test_up_daemon_fails_when_the_health_check_never_passes(daemon_env, monkeypatch):
    """The app listens but answers 503: the supervisor gives up on its own
    ready timeout, and up reports the cause."""
    monkeypatch.setenv("HEALTH_STATUS", "503")
    try:
        res = _up_daemon(
            "web",
            APP_HTTP,
            "--health-check",
            "/health",
            "--ready-timeout",
            "2",
        )
        assert res.exit_code == 1, res.output
        assert "health check" in res.output, res.output
        assert daemon_env.route("web") is None, "a failed health check must not register a route"
    finally:
        _cleanup(daemon_env)


def test_project_mode_rejects_daemon(daemon_env):
    """Project mode (no route name) has no daemon yet -- a usage error, not a
    silent fallback to the foreground path."""
    res = CliRunner().invoke(app, ["up", "--daemon", "--", sys.executable, "-c", "pass"])
    assert res.exit_code == 2, res.output
    assert "--daemon" in res.output


def test_ctrl_c_while_waiting_cancels_the_daemon_start(daemon_env):
    """Ctrl-C during the wait cancels the start like the foreground up does:
    the supervisor and the app are gone, and nothing is left registered."""
    marker = "devproxy-daemon-cancel-marker"
    app_file = daemon_env.tmp / "cancel_app.py"
    app_file.write_text(f"import time\ntime.sleep(300)  # {marker}\n", encoding="utf-8")
    cli_file = daemon_env.tmp / "cancel_cli.py"
    cli_file.write_text(
        "import sys\n"
        "sys.argv = ['devproxy', 'up', 'web', '--daemon', '--', "
        f"{sys.executable!r}, {str(app_file)!r}]\n"
        "from devproxy.cli import main\n"
        "main()\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(cli_file)],
        env=dict(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # The app sleeps for 5 minutes, so the CLI is still waiting here.
        # Wait for the supervisor to actually exist before the signal: a
        # fixed sleep races the supervisor's startup under load, and the
        # signal could then land before the CLI even reached its wait loop.
        assert wait_until(lambda: _pgrep("devproxy.daemon.supervisor"), timeout=30), (
            "the supervisor was never started"
        )
        assert proc.poll() is None, "the CLI must still be waiting for the daemon"
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=30)
        assert rc == 130, f"Ctrl-C must exit 130 (128+SIGINT), got {rc}"
        assert wait_until(lambda: not _pgrep("devproxy.daemon.supervisor")), (
            "the supervisor must not survive the cancelled start"
        )
        assert wait_until(lambda: not _pgrep(marker)), "the app must not survive either"
        assert daemon_env.route("web") is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        _cleanup(daemon_env)


# --------------------------------------------- project-mode failure diagnostics
# Owner feedback: a route that failed to start produced "child exited first
# (code=98)" with no pointer to the app's output -- where the real reason
# ("Address already in use") was sitting in the route log.

APP_STARTS_AND_LISTENS_NOTHING = """
import os, time
print('starting up...', flush=True)
time.sleep(60)
"""

APP_HTTP_503 = """
import os, socketserver
from http.server import BaseHTTPRequestHandler

print('web server starting on port', os.environ['PORT'], flush=True)

class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def do_GET(self):
        self.send_response(503)
        self.send_header('Content-Length', '0')
        self.end_headers()
    def log_message(self, format, *args):
        pass

class Server(socketserver.TCPServer):
    allow_reuse_address = True

Server(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()
"""


def _project_dir(tmp: Path, toml_text: str) -> Path:
    project_dir = tmp / "project"
    project_dir.mkdir()
    (project_dir / "devproxy.toml").write_text(toml_text, encoding="utf-8")
    return project_dir


def test_project_failure_quotes_the_apps_own_output(daemon_env, monkeypatch):
    """The app prints the real reason to stderr and dies: the summary must
    quote it and say where the route log is."""
    app_script = daemon_env.tmp / "failing_app.sh"
    # The sleep gives the log pump time to flush the line before the worker
    # exits -- without it the parent could read the log before the reason
    # landed in it (a race, not a property of the code).
    app_script.write_text(
        "#!/bin/sh\necho failed to bind: Address already in use >&2\nsleep 0.3\nexit 98\n",
        encoding="utf-8",
    )
    app_script.chmod(0o755)
    project_dir = _project_dir(
        daemon_env.tmp, f'[[routes]]\nname = "web"\ncommand = ["{app_script}"]\n'
    )
    monkeypatch.chdir(project_dir)
    try:
        res = CliRunner().invoke(app, ["up"])
        assert res.exit_code == 1, res.output
        assert "failed to bind: Address already in use" in res.output, res.output
        assert "route log:" in res.output, res.output
        assert daemon_env.route("web") is None, "a failed start must not register a route"
    finally:
        _cleanup(daemon_env)


def test_project_failure_shows_the_reason_exactly_once(daemon_env, monkeypatch):
    """The reason must appear once. The worker's own report lands in the same
    route log as the app's output; if the report quotes the output again, the
    reader sees every line twice (sync's block + the worker's embedded
    quote)."""
    app_script = daemon_env.tmp / "failing_app.sh"
    app_script.write_text(
        "#!/bin/sh\necho failed to bind: Address already in use >&2\nsleep 0.3\nexit 98\n",
        encoding="utf-8",
    )
    app_script.chmod(0o755)
    project_dir = _project_dir(
        daemon_env.tmp, f'[[routes]]\nname = "web"\ncommand = ["{app_script}"]\n'
    )
    monkeypatch.chdir(project_dir)
    try:
        res = CliRunner().invoke(app, ["up"])
        assert res.exit_code == 1, res.output
        assert res.output.count("failed to bind: Address already in use") == 1, res.output
        assert "route log:" in res.output, res.output
    finally:
        _cleanup(daemon_env)


def test_project_ready_timeout_names_the_route_log(daemon_env, monkeypatch):
    """The app never binds the port: the ready-timeout failure points at the
    route log and quotes the app's own output."""
    app_script = daemon_env.tmp / "never_listens.py"
    app_script.write_text(APP_STARTS_AND_LISTENS_NOTHING, encoding="utf-8")
    project_dir = _project_dir(
        daemon_env.tmp,
        f'[[routes]]\nname = "web"\ncommand = ["{sys.executable}", "{app_script}"]\n'
        "ready_timeout = 2\n",
    )
    monkeypatch.chdir(project_dir)
    try:
        res = CliRunner().invoke(app, ["up"])
        assert res.exit_code == 1, res.output
        assert "ready timeout (2s)" in res.output, res.output
        assert "starting up..." in res.output, res.output
        assert "route log:" in res.output, res.output
    finally:
        _cleanup(daemon_env)


def test_project_health_check_failure_names_the_route_log(daemon_env, monkeypatch):
    """The app listens but answers 503: the health-check failure quotes the
    app's output too."""
    app_script = daemon_env.tmp / "http_503.py"
    app_script.write_text(APP_HTTP_503, encoding="utf-8")
    project_dir = _project_dir(
        daemon_env.tmp,
        f'[[routes]]\nname = "web"\ncommand = ["{sys.executable}", "{app_script}"]\n'
        'health_check = "/health"\nready_timeout = 2\n',
    )
    monkeypatch.chdir(project_dir)
    try:
        res = CliRunner().invoke(app, ["up"])
        assert res.exit_code == 1, res.output
        assert "health check did not pass" in res.output, res.output
        assert "web server starting on port" in res.output, res.output
        assert "route log:" in res.output, res.output
    finally:
        _cleanup(daemon_env)


# ------------------------------------------------------------------- units


def _store(tmp_path) -> tuple[RouteStore, Config]:
    paths = Paths(tmp_path / "config", tmp_path / "state", tmp_path / "data")
    cfg = Config(storage=str(paths.data_dir))
    return RouteStore(paths, cfg, FakeCaddy()), cfg


def _sleeper() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )


def test_wait_supervisor_ready_times_out_when_no_route_appears(tmp_path):
    store, _ = _store(tmp_path)
    proc = _sleeper()
    try:
        route, reason = supervisor.wait_supervisor_ready(store, "web", proc, timeout=0.5)
        assert route is None
        assert "timed out" in reason
    finally:
        stop_process_group(proc, proc.pid)


def test_wait_supervisor_ready_ignores_a_route_of_another_supervisor(tmp_path):
    """A same-named route left over from an earlier run must not satisfy the
    wait -- only the route of THIS supervisor counts."""
    store, _ = _store(tmp_path)
    store.mutate(
        lambda t: t.upsert(
            Route(
                name="web",
                domain="web.test",
                port=42133,
                mode="up",
                upstream="127.0.0.1:42133",
                supervisor_pid=999_999,
            )
        )
    )
    proc = _sleeper()
    try:
        route, reason = supervisor.wait_supervisor_ready(store, "web", proc, timeout=0.5)
        assert route is None
        assert "timed out" in reason
    finally:
        stop_process_group(proc, proc.pid)


def test_wait_supervisor_ready_reports_a_supervisor_that_exited(tmp_path):
    store, _ = _store(tmp_path)
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(7)"])
    proc.wait()
    route, reason = supervisor.wait_supervisor_ready(store, "web", proc, timeout=5)
    assert route is None
    assert "exited" in reason and "7" in reason


def test_wait_supervisor_ready_succeeds_when_route_and_port_are_ready(tmp_path):
    store, _ = _store(tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    proc = _sleeper()
    try:
        store.mutate(
            lambda t: t.upsert(
                Route(
                    name="web",
                    domain="web.test",
                    port=port,
                    mode="up",
                    upstream=f"127.0.0.1:{port}",
                    supervisor_pid=proc.pid,
                )
            )
        )
        route, reason = supervisor.wait_supervisor_ready(store, "web", proc, timeout=5)
        assert route is not None and reason == ""
        assert route.port == port
    finally:
        sock.close()
        stop_process_group(proc, proc.pid)


def test_wait_supervisor_ready_fails_when_the_port_stays_silent(tmp_path, monkeypatch):
    """The route is registered but the port does not answer: the app died
    right after becoming ready -- report it instead of waiting out the
    timeout."""
    monkeypatch.setattr(supervisor, "PORT_GRACE", 0.4)
    store, _ = _store(tmp_path)
    proc = _sleeper()
    try:
        store.mutate(
            lambda t: t.upsert(
                Route(
                    name="web",
                    domain="web.test",
                    port=42133,
                    mode="up",
                    upstream="127.0.0.1:42133",
                    supervisor_pid=proc.pid,
                )
            )
        )
        route, reason = supervisor.wait_supervisor_ready(store, "web", proc, timeout=30)
        assert route is None
        assert "does not answer" in reason
    finally:
        stop_process_group(proc, proc.pid)


def test_port_answers_uses_the_health_check_when_one_is_declared():
    """The readiness definition is the runner's: the port answers, and (when a
    check is declared) the app answers it 2xx."""
    status = {"code": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(status["code"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        assert supervisor._port_answers(port, "/health") == (True, "")
        status["code"] = 503
        ok, reason = supervisor._port_answers(port, "/health")
        assert ok is False
        assert "503" in reason
        # Without a check the TCP answer is enough.
        assert supervisor._port_answers(port, None) == (True, "")
    finally:
        server.shutdown()
        server.server_close()


def test_route_serializes_the_supervisor_pid():
    route = Route(
        name="web",
        domain="web.test",
        port=8080,
        mode="up",
        upstream="127.0.0.1:8080",
        pid=100,
        proc_start="11",
        supervisor_pid=200,
        supervisor_process_start="22",
    )
    restored = Route.from_dict(json.loads(json.dumps(route.to_dict())))
    assert restored.supervisor_pid == 200
    assert restored.supervisor_process_start == "22"


def test_a_route_without_a_supervisor_has_no_supervisor_keys():
    route = Route(name="web", domain="web.test", port=8080, mode="up", upstream="127.0.0.1:8080")
    data = route.to_dict()
    assert "supervisor_pid" not in data
    assert "supervisor_process_start" not in data


def test_an_old_routes_file_without_supervisor_keys_is_readable(tmp_path):
    """Route tables written before the daemon mode have no supervisor_pid key."""
    path = tmp_path / "routes.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": "web",
                        "domain": "web.test",
                        "port": 8080,
                        "mode": "up",
                        "upstream": "127.0.0.1:8080",
                        "pid": 100,
                        "proc_start": "11",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    table = load_table(path)
    assert table.routes[0].supervisor_pid is None
    assert table.routes[0].supervisor_process_start is None


def test_a_route_table_with_the_old_supervisor_keys_still_loads(tmp_path):
    """A route table written before the rename carries "sup_pid" /
    "sup_proc_start". Both spellings must load: dropping the old keys would
    orphan the route's supervisor -- down would stop only the app group and
    leave the supervisor running with nothing pointing at it."""
    path = tmp_path / "routes.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": "web",
                        "domain": "web.test",
                        "port": 8080,
                        "mode": "up",
                        "upstream": "127.0.0.1:8080",
                        "pid": 100,
                        "proc_start": "11",
                        "sup_pid": 200,
                        "sup_proc_start": "22",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    table = load_table(path)
    assert table.routes[0].supervisor_pid == 200
    assert table.routes[0].supervisor_process_start == "22"


def test_only_the_spelled_out_supervisor_keys_are_written():
    """The old keys are read, never written again."""
    route = Route(
        name="web",
        domain="web.test",
        port=8080,
        mode="up",
        upstream="127.0.0.1:8080",
        supervisor_pid=200,
        supervisor_process_start="22",
    )
    data = route.to_dict()
    assert data["supervisor_pid"] == 200
    assert data["supervisor_process_start"] == "22"
    assert "sup_pid" not in data
    assert "sup_proc_start" not in data


@pytest.fixture
def cli_store(tmp_path, monkeypatch):
    """A store with a fake Caddy, wired into the CLI's context seam."""
    paths = Paths(tmp_path / "config", tmp_path / "state", tmp_path / "data")
    paths.ensure_files()
    paths.caddyfile.write_text("# test Caddyfile\n", encoding="utf-8")
    cfg = Config(storage=str(paths.data_dir))
    store = RouteStore(paths, cfg, FakeCaddy())
    monkeypatch.setattr(
        "devproxy.cli._shared.build_context",
        lambda *a, **k: (paths, cfg, store, FakeAdmin()),
    )
    return paths, store


def test_down_signals_the_supervisor_before_the_app_group(cli_store, monkeypatch):
    """The supervisor owns the app's lifecycle: it is signalled first, the app
    group is the fallback."""
    _, store = cli_store
    calls: list[tuple[int, str | None]] = []
    monkeypatch.setattr(
        "devproxy.cli._shared.kill_pid_group",
        lambda pid, proc_start=None: calls.append((pid, proc_start)),
    )
    store.mutate(
        lambda t: t.upsert(
            Route(
                name="web",
                domain="web.test",
                port=42133,
                mode="up",
                upstream="127.0.0.1:42133",
                pid=4242,
                proc_start="111",
                supervisor_pid=4243,
                supervisor_process_start="222",
            )
        )
    )
    res = CliRunner().invoke(app, ["down", "web"])
    assert res.exit_code == 0, res.output
    assert calls == [(4243, "222"), (4242, "111")]


def test_ls_marks_daemon_routes(cli_store):
    _, store = cli_store
    store.mutate(
        lambda t: t.upsert(
            Route(
                name="web",
                domain="web.test",
                port=42133,
                mode="up",
                upstream="127.0.0.1:42133",
                supervisor_pid=4243,
            )
        )
    )
    store.mutate(
        lambda t: t.upsert(
            Route(
                name="plain", domain="plain.test", port=42134, mode="up", upstream="127.0.0.1:42134"
            )
        )
    )
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "up [daemon]" in res.output
    assert res.output.count("[daemon]") == 1, "only the daemon route carries the badge"


def test_reclaim_stops_the_supervisor_before_the_app_group(tmp_path, monkeypatch):
    """A same-named up takes over a daemon route: the old supervisor is
    stopped first (it stops the app group itself), the app group is the
    fallback."""
    store, cfg = _store(tmp_path)
    calls: list[tuple[int, str | None]] = []
    monkeypatch.setattr(
        "devproxy.gateway.runner.kill_pid_group",
        lambda pid, proc_start=None: calls.append((pid, proc_start)),
    )
    store.mutate(
        lambda t: t.upsert(
            Route(
                name="web",
                domain="web.test",
                port=42133,
                mode="up",
                upstream="127.0.0.1:42133",
                pid=4242,
                proc_start="111",
                supervisor_pid=4243,
                supervisor_process_start="222",
            )
        )
    )
    runner = UpRunner(store, cfg, FakeAdmin())
    runner._reclaim_existing("web")
    assert calls == [(4243, "222"), (4242, "111")]
    assert store.get("web") is None


def test_prune_routes_stops_the_supervisor_before_the_app_group(tmp_path, monkeypatch):
    from devproxy.gateway import sync

    store, cfg = _store(tmp_path)
    calls: list[tuple[int, str | None]] = []
    monkeypatch.setattr(
        "devproxy.gateway.sync.kill_pid_group",
        lambda pid, proc_start=None: calls.append((pid, proc_start)),
    )
    route = Route(
        name="web",
        domain="web.test",
        port=42133,
        mode="up",
        upstream="127.0.0.1:42133",
        pid=4242,
        proc_start="111",
        supervisor_pid=4243,
        supervisor_process_start="222",
    )
    store.mutate(lambda t: t.upsert(route))
    sync.prune_routes(store, [route])
    assert calls == [(4243, "222"), (4242, "111")]
