import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from devproxy.cli import app
from devproxy.cli._shared import DevProxyGroup
from devproxy.components.certs import OrcaLauncherState
from devproxy.core.caddy_env import CaddyEnvArchiveError
from devproxy.core.config import Config
from devproxy.core.config import ConfigError
from devproxy.core.paths import Paths
from devproxy.gateway.portowner import PortOwner
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.store import RouteStore
from devproxy.gateway.store import RouteStoreError


class FakeCaddy:
    """Fake Caddy: validate/reload always succeeds, so tests never call the real caddy binary."""

    def validate(self, caddyfile=None):
        return True, "ok"

    def reload(self, caddyfile=None):
        return True, "ok"


class FakeAdmin:
    """Fake Admin API client: alive is scriptable, for precondition tests."""

    def __init__(self, alive=True):
        self.alive = alive
        self.config_payload = {}

    def is_alive(self):
        return self.alive

    def api(self, method, path, body=None):
        return 200, self.config_payload


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Point devproxy's three directory trees at tmp_path."""
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("DEVPROXY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def _patch_ctx(monkeypatch, tmp_path, admin_alive=True):
    """Replace build_context to inject a fake Caddy and fake Admin API."""
    paths = Paths(tmp_path / "config", tmp_path / "state", tmp_path / "data")
    paths.ensure_files()
    # up/expose require the main Caddyfile to exist (when missing, run devproxy setup first)
    paths.caddyfile.write_text("# test Caddyfile\n", encoding="utf-8")
    cfg = Config(storage=str(paths.data_dir))
    store = RouteStore(paths, cfg, FakeCaddy())
    admin = FakeAdmin(alive=admin_alive)
    monkeypatch.setattr(
        "devproxy.cli._shared.build_context", lambda *a, **k: (paths, cfg, store, admin)
    )
    return paths, cfg, store


def _seed_route(state_dir: Path, name="codeup", port=42133, mode="up"):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "routes.json").write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": name,
                        "domain": f"{name}.test",
                        "port": port,
                        "mode": mode,
                        "upstream": f"127.0.0.1:{port}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_separator_is_split_and_passed_through(env, monkeypatch):
    """Arguments after -- go to the subcommand untouched, not swallowed by devproxy's option parser."""
    _patch_ctx(monkeypatch, env)
    captured = {}

    def fake_run(
        self,
        name,
        cmd,
        port=None,
        ready_timeout=None,
        on_ready=None,
        extra_env=None,
        health_check=None,
    ):
        captured["name"] = name
        captured["cmd"] = cmd
        captured["port"] = port
        captured["health_check"] = health_check
        return 0

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", fake_run)
    res = CliRunner().invoke(
        app, ["up", "codeup", "--port", "8080", "--", "npx", "vite", "--port", "3000"]
    )
    assert res.exit_code == 0, res.output
    assert captured["name"] == "codeup"
    assert captured["port"] == 8080
    assert captured["cmd"] == ["npx", "vite", "--port", "3000"]


def test_up_without_separator_is_rejected(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "codeup", "npx", "vite"])
    # Wrong command syntax -> usage error (2), not a runtime failure
    assert res.exit_code == 2, res.output
    assert "--" in res.output, (
        f"env COLUMNS={os.environ.get('COLUMNS')!r} NO_COLOR={os.environ.get('NO_COLOR')!r} "
        f"FORCE_COLOR={os.environ.get('FORCE_COLOR')!r}; output lines: {res.output.splitlines()!r}"
    )


def test_up_without_command_is_rejected(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "codeup", "--"])
    assert res.exit_code == 2, res.output


def test_expose_registers_route(env, monkeypatch):
    """expose is one-shot: it returns right after registering, and the route persists."""
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 0, res.output
    table = json.loads((env / "state" / "routes.json").read_text())
    assert table["routes"][0]["name"] == "legacy"
    assert table["routes"][0]["mode"] == "expose"
    assert table["routes"][0]["domain"] == "legacy.test"


def test_down_removes_route(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    _seed_route(env / "state")
    res = CliRunner().invoke(app, ["down", "codeup"])
    assert res.exit_code == 0, res.output
    table = json.loads((env / "state" / "routes.json").read_text())
    assert table["routes"] == []


def test_down_unknown_name_is_ok(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["down", "nope"])
    assert res.exit_code == 0


def test_down_kills_leftover_process_group(env, monkeypatch):
    """down must also kill leftover process groups of mode=up routes (using the identity recorded at registration)."""
    _patch_ctx(monkeypatch, env)
    killed = []

    def fake_kill(pid, proc_start=None):
        killed.append((pid, proc_start))

    monkeypatch.setattr("devproxy.cli._shared.kill_pid_group", fake_kill)
    _seed_route(env / "state", "codeup", 42133, mode="up")
    p = env / "state" / "routes.json"
    data = json.loads(p.read_text())
    data["routes"][0]["pid"] = 4242
    data["routes"][0]["proc_start"] = "12345"
    p.write_text(json.dumps(data))
    res = CliRunner().invoke(app, ["down", "codeup"])
    assert res.exit_code == 0, res.output
    assert killed == [(4242, "12345")]


def test_ls_lists_routes(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    _seed_route(env / "state", "codeup", 42133)
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "codeup.test" in res.output


def test_ls_shows_the_pid_of_an_up_route(env, monkeypatch):
    """The route table remembers the process it started -- ls should show it."""
    _patch_ctx(monkeypatch, env)
    _seed_many_routes(env / "state", [{"name": "web", "port": _free_port(), "pid": os.getpid()}])
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert str(os.getpid()) in res.output
    assert "PID" in res.output


def test_ls_marks_a_dead_pid_as_dead(env, monkeypatch):
    """A pid that no longer belongs to the app (exited, or reused by the
    system) must not be presented as if it were running."""
    _patch_ctx(monkeypatch, env)
    _seed_many_routes(env / "state", [{"name": "web", "port": _free_port(), "pid": _dead_pid()}])
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "dead" in res.output


def test_ls_shows_a_dash_for_expose_routes(env, monkeypatch):
    """Expose routes have no managed process -- the cell is empty, not a pid."""
    _patch_ctx(monkeypatch, env)
    _seed_many_routes(env / "state", [{"name": "legacy", "port": _free_port(), "mode": "expose"}])
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "legacy.test" in res.output
    assert "PID" in res.output


def test_ls_sorts_routes_by_name(env, monkeypatch):
    """ls sorts by app name ascending -- independent of registration order, stable and predictable."""
    _patch_ctx(monkeypatch, env)
    state = env / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "routes.json").write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": name,
                        "domain": f"{name}.test",
                        "port": 42100 + i,
                        "mode": "up",
                        "upstream": f"127.0.0.1:{42100 + i}",
                    }
                    for i, name in enumerate(["zebra", "alpha", "mike"])
                ],
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    positions = [res.output.index(f"{name}.test") for name in ("alpha", "mike", "zebra")]
    assert positions == sorted(positions), f"should be sorted by name:\n{res.output}"


def _seed_routes_with_source(state_dir: Path, routes: list[dict]) -> None:
    """Seed routes.json with optional `source` and `pid` fields (the project
    that registered each route, and the process it started)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "routes.json").write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": r["name"],
                        "domain": f"{r['name']}.test",
                        "port": r["port"],
                        "mode": r.get("mode", "up"),
                        "upstream": f"127.0.0.1:{r['port']}",
                        **({"source": r["source"]} if r.get("source") else {}),
                        **({"pid": r["pid"]} if r.get("pid") else {}),
                    }
                    for r in routes
                ],
            }
        ),
        encoding="utf-8",
    )


def test_ls_inside_a_project_filters_by_source_and_reports_the_rest(env, monkeypatch, tmp_path):
    """项目内 ls 按 route.source 过滤（与 down/prune 同规则）。

    跨项目同名路由不串显；不属于本项目的路由（含手动 up 的）被隐藏时，
    表格下方给出计数提示，避免用户以为路由丢了。
    """
    project = tmp_path / "proj-b"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "web"\ncommand = ["true"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    my_source = str(project / "devproxy.toml")
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": my_source},
            {"name": "web", "port": 42102, "source": "/projects/a/devproxy.toml"},
            {"name": "db", "port": 42103},  # manual `up`, no source
        ],
    )
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output, "this project's web must be listed"
    assert "42102" not in res.output, "another project's same-name route must not show"
    assert "42103" not in res.output, "a manual route must not be misattributed to us"
    assert "2 other route(s)" in res.output, "hidden routes must be counted, not silent"


def test_ls_outside_a_project_still_lists_every_route(env, monkeypatch):
    """项目目录之外（找不到 devproxy.toml）：全部路由照常列出，不做过滤。"""
    _patch_ctx(monkeypatch, env)
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": "/projects/a/devproxy.toml"},
            {"name": "db", "port": 42102},
        ],
    )
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output and "42102" in res.output
    assert "other route(s)" not in res.output


def test_ls_reports_a_port_held_by_a_foreign_process(env, monkeypatch, tmp_path):
    """端口被别的进程占着时，ls 必须点名占用者（pid + 命令行）。

    这是 "port N is already in use" 之外最需要的信息：谁占的。
    """
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "api"\ncommand = ["true"]\nport = 42180\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {42180: PortOwner(pid=4242, command="uvicorn wcode.main:app")},
    )
    monkeypatch.setattr("devproxy.gateway.portconflicts.process_parents", lambda: {})
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "42180" in res.output, "the wanted port must be named"
    assert "4242" in res.output, "the holder's pid must be shown"
    assert "uvicorn wcode.main:app" in res.output, "the holder's command must be shown"
    assert "not started by devproxy" in res.output, "an unregistered holder must be labeled"


def test_ls_reports_which_project_holds_the_port(env, monkeypatch, tmp_path):
    """占用者是另一个项目的 app 时，要说清是哪个项目占的。"""
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "api"\ncommand = ["true"]\nport = 42180\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    _seed_routes_with_source(
        env / "state",
        [
            {
                "name": "web",
                "port": 42180,
                "pid": 4200,
                "source": "/projects/other/devproxy.toml",
            }
        ],
    )
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {42180: PortOwner(pid=4242, command="uvicorn wcode.main:app")},
    )
    # 4242 is a child of the other project's app pid -> it belongs to it
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.process_parents",
        lambda: {4200: 1, 4242: 4200},
    )
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "/projects/other/devproxy.toml" in res.output, "the owning project must be named"
    assert "project:" in res.output, "the owner column must be labeled"


def test_ls_says_nothing_about_ports_nobody_holds(env, monkeypatch, tmp_path):
    """没有冲突时不要多嘴（表格下方的提示段不该出现）。"""
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "api"\ncommand = ["true"]\nport = 42180\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr("devproxy.gateway.portconflicts.port_owners", lambda ports: {})
    monkeypatch.setattr("devproxy.gateway.portconflicts.process_parents", lambda: {})
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 0, res.output
    assert "held by another process" not in res.output


def test_ls_all_lists_every_route_and_names_the_project(env, monkeypatch, tmp_path):
    """项目内 ls --all 解除 source 过滤：全机路由都列出，并标注归属项目。

    默认视图按项目过滤（与 down/prune 同规则）；--all 是用户显式要看全机，
    此时表格里必须说清每条路由是谁的，否则这张表没法读。
    """
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "web"\ncommand = ["true"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    my_source = str(project / "devproxy.toml")
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": my_source},
            {"name": "web", "port": 42102, "source": "/projects/a/devproxy.toml"},
            {"name": "db", "port": 42103},  # manual `up`, no source
        ],
    )
    res = CliRunner().invoke(app, ["ls", "--all"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output and "42102" in res.output and "42103" in res.output
    assert "PROJECT" in res.output, "--all must say which project each route belongs to"
    assert "/projects/a/devproxy.toml" in res.output
    assert "(manual)" in res.output, "a manual route must be labeled as such"
    assert "other route(s)" not in res.output, "nothing is hidden with --all"


def test_ls_short_a_flag_equals_all(env, monkeypatch, tmp_path):
    """-a 与 --all 等价（短选项）。"""
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "web"\ncommand = ["true"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": str(project / "devproxy.toml")},
            {"name": "db", "port": 42102, "source": "/projects/a/devproxy.toml"},
        ],
    )
    res = CliRunner().invoke(app, ["ls", "-a"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output and "42102" in res.output


def test_ls_all_works_outside_a_project_too(env, monkeypatch):
    """项目外 --all 同样可用（行为与默认相同，但多 PROJECT 列）。"""
    _patch_ctx(monkeypatch, env)
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": "/projects/a/devproxy.toml"},
            {"name": "db", "port": 42102},
        ],
    )
    res = CliRunner().invoke(app, ["ls", "--all"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output and "42102" in res.output
    assert "PROJECT" in res.output
    assert "(manual)" in res.output


def test_ps_all_is_the_same_flag(env, monkeypatch, tmp_path):
    """ps 是 ls 的别名，--all 同样有效。"""
    project = tmp_path / "proj"
    project.mkdir(parents=True)
    (project / "devproxy.toml").write_text(
        '[[routes]]\nname = "web"\ncommand = ["true"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(project)
    _patch_ctx(monkeypatch, env)
    _seed_routes_with_source(
        env / "state",
        [
            {"name": "web", "port": 42101, "source": str(project / "devproxy.toml")},
            {"name": "db", "port": 42102, "source": "/projects/a/devproxy.toml"},
        ],
    )
    res = CliRunner().invoke(app, ["ps", "--all"])
    assert res.exit_code == 0, res.output
    assert "42101" in res.output and "42102" in res.output


def test_config_shows_effective_config(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 0, res.output
    assert "domain_suffix" in res.output


# ---------------------------------------------------------------- prune
# "unreachable" has three flavors and prune must treat them differently:
# dead process + dead port -> the only real garbage (reboot leftovers, a
# SIGKILLed worker that could no longer unregister); living process + dead
# port -> an app starting up or stuck, not garbage; expose + dead port -> an
# external upstream that is merely paused. Only the first kind is removed.


def _free_port() -> int:
    """A port nothing listens on (bind-then-close, the alloc-port test pattern)."""
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _listening_port() -> tuple[int, object]:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s.getsockname()[1], s


def _dead_pid() -> int:
    from devproxy.gateway.runner import pid_is_running

    pid = 999000
    while pid_is_running(pid):
        pid += 1
    return pid


def _seed_many_routes(state_dir: Path, routes: list[dict]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "routes.json").write_text(
        json.dumps(
            {
                "version": 1,
                "domain_suffix": "test",
                "routes": [
                    {
                        "name": r["name"],
                        "domain": f"{r['name']}.test",
                        "port": r["port"],
                        "mode": r.get("mode", "up"),
                        "upstream": f"127.0.0.1:{r['port']}",
                        **({"pid": r["pid"]} if r.get("pid") is not None else {}),
                    }
                    for r in routes
                ],
            }
        ),
        encoding="utf-8",
    )


def test_prune_removes_only_stale_records(env, monkeypatch):
    """Dead process + dead port is garbage; a listening route survives."""
    _patch_ctx(monkeypatch, env)
    dead = _dead_pid()
    live_port, sock = _listening_port()
    free = _free_port()
    _seed_many_routes(
        env / "state",
        [
            {"name": "stale", "port": free, "pid": dead},
            {"name": "healthy", "port": live_port, "pid": os.getpid()},
        ],
    )
    try:
        res = CliRunner().invoke(app, ["prune", "--yes"])
    finally:
        sock.close()
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["healthy"], "only the stale record must be removed"
    assert "pruned stale" in res.output


def test_prune_skips_route_whose_process_is_alive(env, monkeypatch):
    """Port down but the process lives (starting up or stuck): not garbage."""
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "starting", "port": free, "pid": os.getpid()}])
    res = CliRunner().invoke(app, ["prune", "--yes"])
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["starting"]
    assert "still alive" in res.output


def test_prune_reports_unreachable_expose_and_keeps_it(env, monkeypatch):
    """An expose route's upstream is an external service; paused is not garbage."""
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "legacy", "port": free, "mode": "expose"}])
    res = CliRunner().invoke(app, ["prune", "--yes"])
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["legacy"]
    assert "expose" in res.output
    assert "skipped" in res.output
    # The report must point at the switch that would remove them.
    assert "--expose" in res.output


def test_prune_with_expose_flag_removes_unreachable_expose(env, monkeypatch):
    """--expose is the explicit opt-in for cleaning up zombie expose domains."""
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "legacy", "port": free, "mode": "expose"}])
    res = CliRunner().invoke(app, ["prune", "--expose", "--yes"])
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert remaining == []
    assert "pruned legacy" in res.output


def test_prune_with_expose_flag_keeps_a_reachable_expose(env, monkeypatch):
    """--expose only touches expose routes whose upstream stopped answering."""
    _patch_ctx(monkeypatch, env)
    live_port, sock = _listening_port()
    _seed_many_routes(env / "state", [{"name": "legacy", "port": live_port, "mode": "expose"}])
    try:
        res = CliRunner().invoke(app, ["prune", "--expose", "--yes"])
    finally:
        sock.close()
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["legacy"]


def test_prune_expose_flag_does_not_touch_up_routes_with_a_live_process(env, monkeypatch):
    """--expose is about expose routes; an up route with a live process stays."""
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "starting", "port": free, "pid": os.getpid()}])
    res = CliRunner().invoke(app, ["prune", "--expose", "--yes"])
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["starting"]


def test_prune_without_stale_routes_prints_nothing_to_prune(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    live_port, sock = _listening_port()
    _seed_many_routes(env / "state", [{"name": "healthy", "port": live_port, "pid": os.getpid()}])
    try:
        res = CliRunner().invoke(app, ["prune", "--yes"])
    finally:
        sock.close()
    assert res.exit_code == 0, res.output
    assert "no stale routes" in res.output


def test_prune_respects_a_declined_confirmation(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "stale", "port": free, "pid": _dead_pid()}])
    monkeypatch.setattr("devproxy.cli._shared._interactive", lambda: True)
    monkeypatch.setattr("devproxy.cli._shared.typer.confirm", lambda *a, **k: False)
    res = CliRunner().invoke(app, ["prune"])
    assert res.exit_code == 4, res.output
    assert "Cancelled" in res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["stale"], "declining must not touch anything"


def test_prune_confirm_yes_prunes(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "stale", "port": free, "pid": _dead_pid()}])
    monkeypatch.setattr("devproxy.cli._shared._interactive", lambda: True)
    monkeypatch.setattr("devproxy.cli._shared.typer.confirm", lambda *a, **k: True)
    res = CliRunner().invoke(app, ["prune"])
    assert res.exit_code == 0, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert remaining == []


def test_prune_non_interactive_without_yes_exits_4(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "stale", "port": free, "pid": _dead_pid()}])
    monkeypatch.setattr("devproxy.cli._shared._interactive", lambda: False)
    res = CliRunner().invoke(app, ["prune"])
    assert res.exit_code == 4, res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["stale"]


def test_config_marks_effective_storage_and_labels_default_dir(env, monkeypatch):
    """config should only make clear "which storage is actually in effect".

    Paths.data_dir (affected only by DEVPROXY_DATA_DIR) and the storage in config.toml
    may not be the same -- calling both "storage" makes users think Caddy's data lives
    in the wrong place.
    """
    paths, cfg, _ = _patch_ctx(monkeypatch, env)
    # Make the two genuinely disagree: config.toml points elsewhere
    other = env / "other-storage"
    cfg = replace(cfg, storage=str(other))
    store = RouteStore(paths, cfg, FakeCaddy())
    monkeypatch.setattr(
        "devproxy.cli._shared.build_context", lambda *a, **k: (paths, cfg, store, FakeAdmin())
    )
    res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 0, res.output
    assert str(other) in res.output, "the storage in effect must be printed"
    assert "data_dir_default" in res.output, "the default directory must get a non-misleading name"
    assert "is the Caddy storage path in effect" in res.output


# ---------------------------------------------- Trust hint after registering a route


def _write_ca(storage: Path) -> Path:
    """Put a CA root certificate under Caddy storage (simulating "the first route generated a CA")."""
    ca = storage / "pki" / "authorities" / "local" / "root.crt"
    ca.parent.mkdir(parents=True, exist_ok=True)
    ca.write_text(
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", encoding="utf-8"
    )
    return ca


def test_expose_prints_trust_hint_when_ca_not_trusted(env, monkeypatch):
    """The CA is generated when the first route is registered -- at that moment the user must be told to trust it.

    Without that, the user only sees "the browser says the certificate is insecure" and
    has no idea there is still one step left.
    """
    paths, cfg, _ = _patch_ctx(monkeypatch, env)
    _write_ca(Path(cfg.storage))
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 0, res.output
    assert "devproxy trust" in res.output


def test_expose_does_not_print_trust_hint_when_ca_trusted(env, monkeypatch):
    """When the CA is already trusted, do not repeat the hint -- popping up every time is noise."""
    paths, cfg, _ = _patch_ctx(monkeypatch, env)
    ca = _write_ca(Path(cfg.storage))
    platform = monkeypatch.undo  # noqa: F841 -- only to make the following read clearly
    from devproxy.platform.fake import FakePlatform

    fake = FakePlatform()
    fake.trusted.add(ca)
    fake.nss.add(ca)
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: fake)
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 0, res.output
    assert "devproxy trust" not in res.output


def test_expose_does_not_print_trust_hint_without_ca(env, monkeypatch):
    """With no CA yet (not generated), there is nothing to trust -- do not hint."""
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 0, res.output
    assert "devproxy trust" not in res.output


def test_up_prints_trust_hint_when_ca_not_trusted(env, monkeypatch):
    paths, cfg, _ = _patch_ctx(monkeypatch, env)
    _write_ca(Path(cfg.storage))

    def fake_run(
        self,
        name,
        cmd,
        port=None,
        ready_timeout=None,
        on_ready=None,
        extra_env=None,
        health_check=None,
    ):
        if on_ready is not None:
            on_ready("codeup.test", 8080)
        return 0

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", fake_run)
    res = CliRunner().invoke(app, ["up", "codeup", "--", "sleep", "1"])
    assert res.exit_code == 0, res.output
    assert "devproxy trust" in res.output


# ---------------------------------------------------------------- I-1: exit code 3


def test_up_when_caddy_not_running_exits_3(env, monkeypatch):
    """Caddy not running is an unmet precondition -> exit code 3 (not 1)."""
    _patch_ctx(monkeypatch, env, admin_alive=False)
    res = CliRunner().invoke(app, ["up", "codeup", "--", "sleep", "5"])
    assert res.exit_code == 3, res.output
    assert "Caddy" in res.output


def test_expose_when_caddy_not_running_exits_3(env, monkeypatch):
    """expose registers a live route, so it also requires Caddy to be running -> exit code 3."""
    _patch_ctx(monkeypatch, env, admin_alive=False)
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 3, res.output
    assert "Caddy" in res.output
    assert not (env / "state" / "routes.json").exists(), (
        "must not write the route table when a precondition is unmet"
    )


def test_up_without_main_caddyfile_exits_3_and_points_at_setup(env, monkeypatch):
    """Not set up yet (main Caddyfile missing) is a precondition problem, not a reload runtime failure."""
    paths, _, _ = _patch_ctx(monkeypatch, env)
    paths.caddyfile.unlink()
    res = CliRunner().invoke(app, ["up", "codeup", "--", "sleep", "5"])
    assert res.exit_code == 3, res.output
    assert "devproxy setup" in res.output


def test_expose_without_main_caddyfile_exits_3(env, monkeypatch):
    paths, _, _ = _patch_ctx(monkeypatch, env)
    paths.caddyfile.unlink()
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "3000"])
    assert res.exit_code == 3, res.output
    assert "devproxy setup" in res.output
    assert not (env / "state" / "routes.json").exists()


# ---------------------------------------------------- I-2: corrupt route table must fail cleanly


def _write_routes_file(state_dir: Path, text: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "routes.json").write_text(text, encoding="utf-8")


def test_ls_with_invalid_json_routes_file_is_clean_error(env, monkeypatch):
    """routes.json is not valid JSON -> one-line error + exit code 1, not a Rich traceback."""
    _patch_ctx(monkeypatch, env)
    _write_routes_file(env / "state", "{ not json")
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 1, res.output
    assert "devproxy" in res.output and "route table" in res.output
    assert "Traceback" not in res.output


def test_ls_with_routes_missing_required_key_is_clean_error(env, monkeypatch):
    """routes.json is missing a required key -> likewise a clean one-line error."""
    _patch_ctx(monkeypatch, env)
    _write_routes_file(env / "state", '{"version": 1, "routes": [{"name": "x"}]}')
    res = CliRunner().invoke(app, ["ls"])
    assert res.exit_code == 1, res.output
    assert "route table" in res.output
    assert "Traceback" not in res.output


def test_down_with_corrupt_routes_file_is_clean_error(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    _write_routes_file(env / "state", "[]")  # top level is a list rather than an object
    res = CliRunner().invoke(app, ["down", "codeup"])
    assert res.exit_code == 1, res.output
    assert "route table" in res.output
    assert "Traceback" not in res.output


def test_config_with_corrupt_routes_file_is_clean_error(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    _write_routes_file(env / "state", "{ oops")
    res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 1, res.output
    assert "route table" in res.output
    assert "Traceback" not in res.output


@pytest.mark.parametrize(
    "exc",
    [
        RouteStoreError("boom"),
        RouteTableError("corrupt"),
        ConfigError("bad"),
        pytest.param(
            CaddyEnvArchiveError("caddy env archive corrupt"),
            id="caddy-env-archive",
        ),
    ],
)
def test_main_backstop_turns_domain_errors_into_exit_1(monkeypatch, exc):
    """main() backstop: domain exceptions must never leak to the terminal as a traceback."""
    from devproxy import cli

    def fake_app():
        raise exc

    monkeypatch.setattr(cli, "app", fake_app)
    with pytest.raises(SystemExit) as cm:
        cli.main()
    assert cm.value.code == 1


# ------------------------------------- Migration and rollback (setup)


def test_cli_never_builds_the_real_platform(env, monkeypatch, tmp_path):
    """Regression guard: the CLI path must never construct the real platform.

    The real platform looks at the real units under ~/.config/systemd/user/, and once
    migration runs it rewrites the user's caddy.service (this really overwrote one
    once). conftest's autouse fixture provides the safety net; this turns "the real
    platform must not be constructed" into an explicit assertion so the net cannot be
    removed unnoticed.
    """
    import devproxy.platform.linux as linux_mod

    def boom(*args, **kwargs):
        raise AssertionError("constructing the real platform is not allowed in tests")

    monkeypatch.setattr(linux_mod, "LinuxPlatform", boom)
    monkeypatch.setattr("devproxy.cli._shared._components", lambda *a, **k: [])
    res = CliRunner().invoke(app, ["setup", "--yes"])
    assert res.exit_code == 0, res.output


def _fake_setup_platform(monkeypatch, tmp_path, patch_dns_route=True):
    """Replace everything setup depends on with fakes under tmp_path -- never touch the real system."""
    from devproxy.platform.fake import FakePlatform

    platform = FakePlatform()
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: platform)
    # Do not assemble any components: migration itself is unrelated to the component
    # flow, and these tests only watch migration and rollback
    monkeypatch.setattr("devproxy.cli._shared._components", lambda *a, **k: [])
    monkeypatch.setattr("devproxy.cli._shared.DNSMASQ_CONF", tmp_path / "dnsmasq.conf")
    if patch_dns_route:
        monkeypatch.setattr(
            "devproxy.cli._shared.default_dns_route", lambda *a, **k: tmp_path / "resolved.conf"
        )
    return platform


def _seed_legacy_unit(platform, tmp_path, caddyfile_text=None):
    """Build a legacy environment: unit + old Caddyfile."""
    old_cfg = tmp_path / "old" / "Caddyfile"
    old_cfg.parent.mkdir(parents=True, exist_ok=True)
    old_cfg.write_text(
        caddyfile_text or "localhost {\n\ttls internal\n}\n\n*.test {\n\trespond 404\n}\n",
        encoding="utf-8",
    )
    unit = platform.service_unit_path("caddy")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(
        "[Service]\n"
        "Environment=MINIKUBE_IP=1.2.3.4\n"
        f"ExecStart=/bin/caddy run --config {old_cfg}\n",
        encoding="utf-8",
    )
    return unit, old_cfg


class _CountingPath(Path):
    """A path that counts read_text calls: proves setup did not pre-read before the migration."""

    if hasattr(type(Path()), "_flavour"):  # Python 3.11's path subclass needs it
        _flavour = type(Path())._flavour

    reads: list[str] = []

    def read_text(self, *args, **kwargs):
        type(self).reads.append(str(self))
        return super().read_text(*args, **kwargs)


def test_setup_does_not_pre_read_legacy_caddyfile(env, monkeypatch, tmp_path):
    """The legacy Caddyfile is read only inside the migration; setup no longer pre-reads it for storage."""
    from devproxy.cli import setup as setup_mod
    from devproxy.lifecycle.migrate import LegacyState
    from devproxy.platform.fake import FakePlatform

    _CountingPath.reads = []
    platform = FakePlatform()
    monkeypatch.setattr("devproxy.cli._shared.DNSMASQ_CONF", tmp_path / "dnsmasq.conf")
    monkeypatch.setattr(
        "devproxy.cli._shared.default_dns_route",
        lambda *a, **k: tmp_path / "resolved.conf",
    )
    paths = Paths(tmp_path / "config", tmp_path / "state", tmp_path / "data")
    paths.ensure_files()
    old_cfg = tmp_path / "old" / "Caddyfile"
    old_cfg.parent.mkdir(parents=True)
    legacy_storage = tmp_path / "legacy-data"
    old_cfg.write_text(
        f"{{\n\tstorage file_system {legacy_storage}\n}}\n\nlocalhost {{\n\ttls internal\n}}\n",
        encoding="utf-8",
    )
    unit = platform.service_unit_path("caddy")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("ExecStart=/bin/caddy run --config /old/Caddyfile\n", encoding="utf-8")
    state = LegacyState(
        unit_path=unit,
        config_path=_CountingPath(str(old_cfg)),
        env={"MINIKUBE_IP": "1.2.3.4"},
    )
    monkeypatch.setattr(setup_mod, "detect_legacy", lambda *a, **k: state)

    real_migrate = setup_mod._migrate_legacy
    reads_before_migration: list[str] = []

    def wrapped(req):
        reads_before_migration.extend(_CountingPath.reads)
        return real_migrate(req)

    monkeypatch.setattr(setup_mod, "_migrate_legacy", wrapped)
    config = setup_mod._maybe_migrate(
        platform, paths, Config(storage=str(tmp_path / "config-data")), "auto", True
    )

    assert reads_before_migration == [], (
        "setup must not read the legacy Caddyfile before the migration"
    )
    assert _CountingPath.reads, (
        "the migration itself must still read it (once for storage, once for the site split)"
    )
    # The effective config must be carried back from MigrationOutcome, so the component flow does not write back the old storage
    assert config.storage_path == legacy_storage


def test_setup_migrates_legacy_caddy(env, monkeypatch, tmp_path):
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)

    res = CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    assert "legacy" in res.output
    sites = (env / "config" / "sites.caddy").read_text(encoding="utf-8")
    assert "localhost" in sites
    assert "*.test" not in sites
    assert "MINIKUBE_IP=1.2.3.4" in platform.services["caddy"]
    # The backup directory must really have been created
    backups = list((env / "state" / "backups").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "MANIFEST.txt").exists()


def test_setup_refuses_migration_without_yes_in_non_interactive(env, monkeypatch, tmp_path):
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)
    # The escape hatch opts the migration into this redirected run; the refusal
    # under test is the missing --yes, not the ephemeral guard
    res = CliRunner().invoke(app, ["setup", "--allow-ephemeral-trust"])
    assert res.exit_code != 0
    assert "--yes" in res.output
    assert "MINIKUBE_IP" not in platform.services.get("caddy", "")


def test_setup_refuses_privileged_steps_in_an_ephemeral_environment(env, monkeypatch, tmp_path):
    """Same rule as trust, at the setup level: a sandboxed DEVPROXY_*_DIR tree gets a
    one-off CA, and the machine-wide steps (systemd unit, DNS, CA trust) belong to the
    permanent environment -- never to a sandbox."""
    _fake_setup_platform(monkeypatch, tmp_path)
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(env / "sandbox-data"))

    applied.clear()
    monkeypatch.setattr(
        "devproxy.cli._shared._components",
        lambda *a, **k: [_FakePrivCert()],
    )
    res = CliRunner().invoke(app, ["setup", "--yes"])
    assert res.exit_code == 4, res.output
    assert applied == [], "a sandbox run must never run machine-wide setup steps"
    assert "--allow-ephemeral-trust" in res.output


def test_setup_allow_ephemeral_flag_opts_in(env, monkeypatch, tmp_path):
    _fake_setup_platform(monkeypatch, tmp_path)
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(env / "sandbox-data"))

    applied.clear()
    monkeypatch.setattr(
        "devproxy.cli._shared._components",
        lambda *a, **k: [_FakePrivCert()],
    )
    res = CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    assert len(applied) == 1


def test_setup_rollback_restores_files(env, monkeypatch, tmp_path):
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    unit.write_text("CLOBBERED\n", encoding="utf-8")
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 0, res.output
    assert "Rolled back" in res.output
    assert "MINIKUBE_IP=1.2.3.4" in unit.read_text(encoding="utf-8")


def test_setup_rollback_reports_partial_failure(env, monkeypatch, tmp_path):
    """When some entries fail to restore, the list of restored entries must be reported honestly (not lost with the exception)."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    # Delete the unit's backup copy -> restoring that entry must fail (independent of uid)
    (backup_dir / "caddy.service.bak").unlink()
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 1, res.output
    assert "restored" in res.output
    assert "Traceback" not in res.output


def test_setup_rollback_with_bad_directory_is_clean_error(env, monkeypatch, tmp_path):
    _fake_setup_platform(monkeypatch, tmp_path)
    res = CliRunner().invoke(app, ["setup", "--rollback", str(tmp_path / "nope")])
    assert res.exit_code == 1, res.output
    assert "Traceback" not in res.output


# ------------------------------------- Rich markup must not swallow the charset in error messages


def test_invalid_name_error_keeps_charset_in_output(env, monkeypatch):
    """[a-z0-9-] would be swallowed by Rich as markup -- error output must keep the literal charset."""
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["expose", "Bad_Name", "--port", "3000"])
    # An illegal route name is a usage error (convention 2), not a runtime failure
    assert res.exit_code == 2
    assert "[a-z0-9-]" in res.output


def test_up_help_text_keeps_charset(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "--help"])
    assert res.exit_code == 0
    assert "[a-z0-9-]" in res.output


def test_setup_backup_targets_follow_dns_backend(env, monkeypatch, tmp_path):
    """With --dns-backend system, the file backed up must be the one under /etc/dnsmasq.d.

    The component writes dnsmasq.d, but the backup would take resolved -- the file that
    was actually changed would not be in the backup, and rollback could not delete it.
    """
    platform = _fake_setup_platform(monkeypatch, tmp_path, patch_dns_route=False)
    _seed_legacy_unit(platform, tmp_path)
    res = CliRunner().invoke(
        app, ["setup", "--yes", "--allow-ephemeral-trust", "--dns-backend", "system"]
    )
    assert res.exit_code == 0, res.output
    manifest = json.loads(
        (next((env / "state" / "backups").iterdir()) / "manifest.json").read_text(encoding="utf-8")
    )
    originals = [e["original"] for e in manifest["entries"]]
    assert "/etc/dnsmasq.d/devproxy.conf" in originals
    assert "/etc/systemd/resolved.conf.d/devproxy.conf" not in originals


def test_setup_migration_failure_still_prints_notes(env, monkeypatch, tmp_path):
    """When migration fails, the hints already collected (which blocks were lost, etc.) must still be printed."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    _seed_legacy_unit(platform, tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("failed to write the unit")

    monkeypatch.setattr(platform, "install_service", boom)
    res = CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 1, res.output
    assert "discarded" in res.output
    assert "devproxy: " in res.output
    assert "Traceback" not in res.output


def test_setup_persists_legacy_storage_for_later_setups(env, monkeypatch, tmp_path):
    """After adopting the legacy storage it must be archived -- otherwise the next setup moves the CA.

    Migration changes the storage location, and Caddy regenerates its CA: every browser
    trust entry and every tls internal certificate already used by personal sites
    becomes void. Once archived, every setup must use the same location.
    """
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    legacy_storage = tmp_path / "legacy-caddy-data"
    _seed_legacy_unit(
        platform,
        tmp_path,
        caddyfile_text=(
            f"{{\n\tstorage file_system {legacy_storage}\n}}\n\nlocalhost {{\n\ttls internal\n}}\n"
        ),
    )
    # The test deliberately migrates inside a redirected tree; the escape hatch says so
    res = CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    saved = env / "state" / "caddy-storage.json"
    assert saved.exists(), "the adopted storage must be archived, otherwise the next setup moves it"
    assert str(legacy_storage) in saved.read_text(encoding="utf-8")
    # Rich wraps to the terminal width (long paths may even be split) -- strip all whitespace before comparing
    squashed = "".join(res.output.split())
    assert "".join(str(legacy_storage).split()) in squashed, (
        "the storage difference must be told to the user"
    )


# ------------------------------------- Archived storage overriding config.toml must be reported


def _write_storage_pair(env, config_storage: str, stored_storage: str):
    from devproxy.core.paths import default_paths

    paths = default_paths()
    paths.config_toml.parent.mkdir(parents=True, exist_ok=True)
    paths.config_toml.write_text(f'storage = "{config_storage}"\n', encoding="utf-8")
    paths.caddy_storage.parent.mkdir(parents=True, exist_ok=True)
    paths.caddy_storage.write_text(json.dumps({"storage": stored_storage}), encoding="utf-8")
    return paths


def test_build_context_says_so_when_stored_storage_overrides_config(env, capsys):
    """Archived storage overrides config.toml -- must be reported, with a way out.

    A user edits config.toml and is silently ignored: that is the hardest class of
    problem to diagnose.
    """
    from devproxy.cli._shared import build_context

    paths = _write_storage_pair(env, "/tmp/from-config-toml", "/tmp/from-legacy")
    _paths, config, _store, _admin = build_context()
    assert config.storage == "/tmp/from-legacy", (
        "the archive must keep taking effect (the CA must not move)"
    )
    err = capsys.readouterr().err
    assert "/tmp/from-legacy" in err, "must state the path actually in effect"
    assert "/tmp/from-config-toml" in err, "must state the ignored config value"
    # Rich wraps to the terminal width (long paths may even be split) -- strip all whitespace before comparing
    squashed = "".join(err.split())
    assert "".join(str(paths.caddy_storage).split()) in squashed, (
        "must give the way out (the archive file)"
    )


def test_build_context_quiet_when_storage_agrees(env, capsys):
    """When both agree, say nothing extra."""
    from devproxy.cli._shared import build_context

    _write_storage_pair(env, "/tmp/same", "/tmp/same")
    _paths, config, _store, _admin = build_context()
    assert config.storage == "/tmp/same"
    assert "storage" not in capsys.readouterr().err


def test_cli_setup_reports_the_storage_override(env, monkeypatch, tmp_path):
    """It must also be reported on the CLI path -- users see terminal output, not source code."""
    from devproxy.cli._shared import build_context

    _write_storage_pair(env, "/tmp/from-config-toml", "/tmp/from-legacy")
    res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 0, res.output
    assert "/tmp/from-legacy" in res.output
    assert "/tmp/from-config-toml" in res.output


# ------------------------------------- Example command in the setup completion hint


def test_setup_example_command_actually_uses_port():
    """The example command at the end of setup must really use $PORT.

    `python3 -m http.server` does not read PORT (it always binds 8000): a user copying
    the example waits the full 60 seconds and then sees "ready timeout". The example
    must be a form that actually works.
    """
    from devproxy.cli._shared import UP_EXAMPLE

    assert "sh -c" in UP_EXAMPLE, "the example must use sh -c to defer $PORT expansion"
    assert "$PORT" in UP_EXAMPLE, "the example must actually pass PORT to the app"


def test_setup_prints_the_working_example(env, monkeypatch):
    """The example printed on the terminal must be that same working form."""
    from devproxy.cli._shared import UP_EXAMPLE
    from devproxy.lifecycle.setup import ComponentReport
    from devproxy.lifecycle.setup import SetupPlan
    from devproxy.platform.base import Action
    from devproxy.platform.base import Status

    report = ComponentReport(
        name="caddy",
        status=Status(ok=True, detail="ready"),
        actions=[Action(description="noop", kind="run", command=["noop"])],
    )
    monkeypatch.setattr("devproxy.cli._shared._components", lambda *a, **k: [])
    monkeypatch.setattr(
        "devproxy.cli._shared.build_plan", lambda comps: SetupPlan(reports=[report])
    )
    monkeypatch.setattr(
        "devproxy.cli._shared.apply_plan",
        lambda plan: [("caddy", Status(ok=True, detail="ready"))],
    )
    res = CliRunner().invoke(app, ["setup", "--yes"])
    assert res.exit_code == 0, res.output
    assert UP_EXAMPLE in res.output
    assert "$PORT" in res.output


# ------------------------------------- I7: usage errors always exit 2


def test_up_invalid_name_exits_2(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "Bad_Name", "--", "sleep", "1"])
    assert res.exit_code == 2, res.output
    assert "[a-z0-9-]" in res.output


def test_up_invalid_port_exits_2(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "codeup", "--port", "0", "--", "sleep", "1"])
    assert res.exit_code == 2, res.output
    assert "must be between 1 and 65535" in res.output


def test_up_invalid_ready_timeout_exits_2(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "codeup", "--ready-timeout", "0", "--", "sleep", "1"])
    assert res.exit_code == 2, res.output
    assert "invalid ready timeout" in res.output


def test_up_passes_health_check_to_the_runner(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    captured = {}

    def fake_run(
        self,
        name,
        cmd,
        port=None,
        ready_timeout=None,
        on_ready=None,
        extra_env=None,
        health_check=None,
    ):
        captured["health_check"] = health_check
        return 0

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", fake_run)
    res = CliRunner().invoke(
        app, ["up", "codeup", "--health-check", "/api/v1/health", "--", "sleep", "1"]
    )
    assert res.exit_code == 0, res.output
    assert captured["health_check"] == "/api/v1/health"


def test_up_invalid_health_check_exits_2(env, monkeypatch):
    """Not a path and not an http(s) URL -- a usage error, not a runtime one."""
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["up", "codeup", "--health-check", "ftp://x", "--", "sleep", "1"])
    assert res.exit_code == 2, res.output
    assert "health check" in res.output


def test_up_malformed_health_check_url_exits_2(env, monkeypatch):
    """前缀合法但解析不出端口/主机的 URL（评审复现样例）同样是 usage 错误。"""
    _patch_ctx(monkeypatch, env)
    for raw in ("http://127.0.0.1:abc/x", "http://[::1"):
        res = CliRunner().invoke(app, ["up", "codeup", "--health-check", raw, "--", "sleep", "1"])
        assert res.exit_code == 2, res.output
        assert "health check" in res.output


def test_expose_invalid_port_exits_2(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["expose", "legacy", "--port", "65536"])
    assert res.exit_code == 2, res.output


def test_down_invalid_name_exits_2(env, monkeypatch):
    _patch_ctx(monkeypatch, env)
    res = CliRunner().invoke(app, ["down", "Bad_Name"])
    assert res.exit_code == 2, res.output


# ------------------------------------- I1: read-only commands produce no write side effects


@pytest.mark.parametrize("command", ["ls", "config", "doctor"])
def test_readonly_commands_do_not_create_config_dir(env, monkeypatch, command):
    """Query commands must not mkdir/touch -- and must not explode when the config dir's parent is a regular file."""
    blocker = env / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    config_dir = blocker / "devproxy"
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", str(config_dir))
    if command == "doctor":
        # doctor does real component probing (reads the host's /etc, etc.) -- here we only care about build_context
        monkeypatch.setattr("devproxy.cli._shared._components", lambda *a, **k: [])
    res = CliRunner().invoke(app, [command])
    assert "Traceback" not in res.output, res.output
    assert res.exit_code in (0, 3), res.output
    assert not config_dir.exists(), "read-only commands must not create the config directory"


# ------------------------------------- I2: a corrupt storage archive must not fall back silently


def test_corrupt_storage_archive_is_precondition_error(env):
    """The archive exists but cannot be read -> exit 3, tell the user to delete it, never switch storage silently."""
    from devproxy.core.paths import default_paths

    paths = default_paths()
    paths.caddy_storage.parent.mkdir(parents=True, exist_ok=True)
    paths.caddy_storage.write_text("{ truncated", encoding="utf-8")
    with pytest.warns(UserWarning, match="storage archive is unreadable"):
        res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 3, res.output
    assert "migration archive is corrupt" in res.output
    assert "Traceback" not in res.output


def test_missing_storage_archive_is_not_an_error(env):
    res = CliRunner().invoke(app, ["config"])
    assert res.exit_code == 0, res.output


def test_resolve_storage_reports_warnings_without_side_effects(env, capsys):
    """M2: the query function only returns warnings; it does not write to stderr directly."""
    from devproxy.cli._shared import _resolve_storage

    paths = _write_storage_pair(env, "/tmp/from-config-toml", "/tmp/from-legacy")
    config, warnings = _resolve_storage(Config(), paths)
    assert config.storage == "/tmp/from-legacy"
    assert warnings and "/tmp/from-legacy" in warnings[0]
    assert capsys.readouterr().err == "", (
        "the resolution function should have no stderr side effects"
    )


# ------------------------------------- C1: a failed restart after rollback must not be silent


def test_setup_rollback_restart_failure_is_reported(env, monkeypatch, tmp_path):
    """Files are restored but the caddy restart fails: must be reported, and must not be described as a failed rollback."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    def boom(name):
        raise RuntimeError("systemctl restart caddy failed: unit is broken")

    monkeypatch.setattr(platform, "restart_service", boom)
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 1, res.output
    assert "Rolled back" in res.output, (
        "the files really were restored; that must be stated honestly"
    )
    assert "Caddy may still be running the post-migration config" in res.output
    assert "Traceback" not in res.output


def test_setup_rollback_restart_permission_error_exits_4(env, monkeypatch, tmp_path):
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    def boom(name):
        raise PermissionError("elevation failed: sudo is unavailable")

    monkeypatch.setattr(platform, "restart_service", boom)
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 4, res.output
    assert "restored" in res.output
    assert "Traceback" not in res.output


def test_setup_rollback_skips_restart_when_service_was_absent(env, monkeypatch, tmp_path):
    """No service unit before the migration -> rollback needs no restart, and must not error."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    monkeypatch.setattr(
        platform, "service_unit_path", lambda name: tmp_path / "no-such-unit.service"
    )
    monkeypatch.setattr(
        platform, "restart_service", lambda name: pytest.fail("must not attempt a restart")
    )
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 0, res.output
    assert "skipping the restart" in res.output


# ------------------------------------- I5 / I6: rollback argument boundaries and the recovery path


def test_setup_rejects_empty_rollback_dir(env, monkeypatch, tmp_path):
    """--rollback "" is a usage error and must never fall into the full deploy branch."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    res = CliRunner().invoke(app, ["setup", "--rollback", ""])
    assert res.exit_code == 2, res.output
    assert "empty string" in res.output
    # No migration and no deploy started
    assert platform.services == {}


def test_setup_rejects_empty_domain_suffix(env, monkeypatch, tmp_path):
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    res = CliRunner().invoke(app, ["setup", "--domain-suffix", ""])
    assert res.exit_code == 2, res.output
    assert platform.services == {}


def test_setup_rollback_works_with_corrupt_config_toml(env, monkeypatch, tmp_path):
    """A corrupt config is exactly when a rollback is most needed -- the recovery path must not load the config first."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    unit, _old = _seed_legacy_unit(platform, tmp_path)
    assert CliRunner().invoke(app, ["setup", "--yes", "--allow-ephemeral-trust"]).exit_code == 0
    backup_dir = next((env / "state" / "backups").iterdir())

    (env / "config" / "config.toml").write_text("storage = [", encoding="utf-8")
    unit.write_text("CLOBBERED\n", encoding="utf-8")
    res = CliRunner().invoke(app, ["setup", "--rollback", str(backup_dir)])
    assert res.exit_code == 0, res.output
    assert "MINIKUBE_IP=1.2.3.4" in unit.read_text(encoding="utf-8")


# ------------------------------------- M7: interaction decisions all go through the _shared seam


def test_setup_migration_uses_interactive_seam(env, monkeypatch, tmp_path):
    """Stubbing `_shared._interactive` must be able to drive migration's interactive confirmation branch."""
    platform = _fake_setup_platform(monkeypatch, tmp_path)
    _seed_legacy_unit(platform, tmp_path)
    monkeypatch.setattr("devproxy.cli._shared._interactive", lambda: True)
    monkeypatch.setattr("devproxy.cli._shared.typer.confirm", lambda *a, **k: True)
    res = CliRunner().invoke(app, ["setup", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    assert "MINIKUBE_IP=1.2.3.4" in platform.services["caddy"]


# ------------------------------------- Platform construction failures (e.g. sudo/root)


def test_up_does_not_mask_programming_errors(env, monkeypatch):
    """M1: UpRunner should only turn known runtime errors into exit codes; bugs must not be disguised as runtime failures."""
    _patch_ctx(monkeypatch, env)

    def boom(self, *a, **k):
        raise AttributeError("bug inside runner")

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", boom)
    res = CliRunner().invoke(app, ["up", "codeup", "--", "sleep", "1"])
    assert isinstance(res.exception, AttributeError), res.output


def test_trust_lets_programming_errors_escape(env, monkeypatch):
    """M6: trust should only catch PermissionError / RuntimeError from its contract."""
    from devproxy.platform.base import Action
    from devproxy.platform.fake import FakePlatform

    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: FakePlatform())

    class BoomCert:
        def __init__(self, *a, **k):
            pass

        def plan(self):
            return [Action(description="install CA")]

        def apply(self, actions):
            raise AttributeError("bug inside component")

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", BoomCert)
    with pytest.raises(AttributeError):
        CliRunner().invoke(app, ["trust"], catch_exceptions=False)


# ------------------------------- ephemeral environments must not touch machine trust
# The DEVPROXY_*_DIR env vars redirect config/state/data into a temporary tree (tests,
# one-off agent runs). A fresh Caddy storage mints a **new root CA** -- installing it
# into the machine trust store leaves one garbage CA per sandbox behind, and the
# machine's real CA never needed re-trusting in the first place. On Dec 1 an agent
# session did exactly this twice (09:26 and 10:02), leaving two dead roots in
# /usr/local/share/ca-certificates.


class _FakePrivCert:
    """CertComponent double whose plan demands elevation; records apply calls."""

    def __init__(self, *a, **k):
        pass

    def plan(self):
        from devproxy.platform.base import Action

        return [
            Action(
                description="install the CA root certificate into the system trust store",
                kind="run",
                command=["sudo", "tee", "/usr/local/share/ca-certificates/x.crt"],
                privileged=True,
            )
        ]

    def apply(self, actions):
        applied.append(actions)

    def check(self):
        from devproxy.platform.base import Status

        return Status(ok=True, detail="trusted")


applied: list = []


def test_trust_orca_is_refused_before_the_guard_in_an_ephemeral_environment(env, monkeypatch):
    """隔离环境下 --orca 会永久改写真实 launcher：写入发生**之前**被拒，escape hatch 才放行。"""

    class OrcaPatchable(_FakeTrustCert):
        def plan(self):
            return []  # CA 已信任，只剩 launcher 补丁这一个动作

        def orca_launcher_state(self):
            return OrcaLauncherState.PATCHABLE

        def patch_orca_launcher(self):
            raise AssertionError("must not patch inside a redirected environment")

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", OrcaPatchable)
    res = CliRunner().invoke(app, ["trust", "--orca", "--yes"])
    assert res.exit_code == 4, res.output
    # The console wraps the message at the terminal width, so a phrase can
    # be cut in half by a newline ("was left \nunchanged") -- and the runner
    # widths differ between ubuntu and macos. Flatten the whitespace before
    # matching phrases.
    shown = " ".join(((res.stdout or "") + (res.stderr or "")).split())
    assert "permanently rewrite the real launcher" in shown
    assert "--allow-ephemeral-trust" in shown


def test_trust_orca_refusal_names_the_real_launcher(env, monkeypatch):
    class OrcaPatchable(_FakeTrustCert):
        def plan(self):
            return []

        def orca_launcher_state(self):
            return OrcaLauncherState.PATCHABLE

        def patch_orca_launcher(self):
            return False, None

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", OrcaPatchable)
    res = CliRunner().invoke(app, ["trust", "--orca", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    assert "already passes --use-system-trust-store" in res.output


def test_trust_refuses_real_nss_writes_without_privileged_actions(env, monkeypatch):
    """重定向环境下只剩非特权 NSS 动作、且 NSS DB 在重定向树之外：同样拒绝。"""

    class NssOnlyCert(_FakeTrustCert):
        # 真实 NSS DB 位置：不在任何 DEVPROXY_*_DIR 重定向树内
        nss_dir = Path.home() / ".pki" / "nssdb"

        def plan(self):
            from devproxy.platform.base import Action

            return [
                Action(
                    description="repair the NSS trust flags",
                    command=["certutil", "-M", "-t", "C,,", "x"],
                )
            ]

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", NssOnlyCert)
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 4, res.output
    # The console wraps the message at the terminal width, so a phrase can
    # be cut in half by a newline ("was left \nunchanged") -- and the runner
    # widths differ between ubuntu and macos. Flatten the whitespace before
    # matching phrases.
    shown = " ".join(((res.stdout or "") + (res.stderr or "")).split())
    assert "NSS DB" in shown
    assert "--allow-ephemeral-trust" in shown


def test_trust_allows_an_nss_db_inside_the_redirected_tree(env, monkeypatch, tmp_path):
    """NSS DB 注入在重定向树内（测试/自定义场景）：不触发守卫，动作照常执行。"""

    class SandboxNssCert(_FakeTrustCert):
        nss_dir = None  # set below, per-instance

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.nss_dir = Path(os.environ["DEVPROXY_DATA_DIR"]) / "nssdb"

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", SandboxNssCert)
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 0, res.output
    assert "Installed the CA root certificate" in res.output


def test_trust_refuses_privileged_actions_in_an_ephemeral_environment(env, monkeypatch):
    from devproxy.platform.fake import FakePlatform

    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: FakePlatform())
    monkeypatch.setattr("devproxy.cli._shared.CertComponent", _FakePrivCert)
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(env / "sandbox-data"))

    applied.clear()
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 4, res.output
    assert applied == [], "a sandbox run must never touch the machine trust store"
    assert "--allow-ephemeral-trust" in res.output, "the escape hatch must be named"


def test_trust_allow_ephemeral_flag_opts_in(env, monkeypatch):
    from devproxy.platform.fake import FakePlatform

    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: FakePlatform())
    monkeypatch.setattr("devproxy.cli._shared.CertComponent", _FakePrivCert)
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(env / "sandbox-data"))

    applied.clear()
    res = CliRunner().invoke(app, ["trust", "--yes", "--allow-ephemeral-trust"])
    assert res.exit_code == 0, res.output
    assert len(applied) == 1


def test_trust_without_ephemeral_env_still_applies(env, monkeypatch):
    from devproxy.platform.fake import FakePlatform

    paths, cfg, store = _patch_ctx(monkeypatch, env)
    # The `env` fixture itself redirects all three dirs into tmp_path -- clear them to
    # simulate the machine's permanent environment. The injected config also points at
    # a tmp storage; point it back at the machine default, or the temporary-storage
    # dimension of ephemeral_environment() would still call this a sandbox.
    for var in ("DEVPROXY_CONFIG_DIR", "DEVPROXY_STATE_DIR", "DEVPROXY_DATA_DIR"):
        monkeypatch.delenv(var, raising=False)
    from devproxy.core.config import Config as RealConfig

    cfg = RealConfig(storage=str(Path.home() / ".local" / "share" / "caddy"))
    monkeypatch.setattr(
        "devproxy.cli._shared.build_context", lambda *a, **k: (paths, cfg, store, None)
    )
    monkeypatch.setattr("devproxy.cli._shared._platform", lambda: FakePlatform())
    monkeypatch.setattr("devproxy.cli._shared.CertComponent", _FakePrivCert)

    applied.clear()
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 0, res.output
    assert len(applied) == 1, "the permanent environment must behave exactly as before"


def test_platform_construction_failure_is_clean_precondition(env, monkeypatch):
    """sudo devproxy ... is rejected while constructing the platform -> one readable line + exit 3."""
    from devproxy.cli import _context

    _patch_ctx(monkeypatch, env)
    monkeypatch.setattr("devproxy.cli._shared._platform", _context._platform)

    def refuse():
        raise RuntimeError(
            "run devproxy as a normal user: running as root would install into the wrong home directory"
        )

    monkeypatch.setattr("devproxy.platform.get_platform", refuse)
    res = CliRunner().invoke(app, ["trust"])
    assert res.exit_code == 3, res.output
    assert "normal user" in res.output
    assert "Traceback" not in res.output


# ------------------------------------- Exit-code semantics of the top-level domain allowlist


def test_setup_rejects_public_tld_from_cli_with_exit_2(env, monkeypatch):
    """--domain-suffix given a public TLD -> usage error (2).

    Unlike the same value written in config.toml: that is a configuration error (1).
    """
    platform = _fake_setup_platform(monkeypatch, env)
    res = CliRunner().invoke(app, ["setup", "--domain-suffix", "com"])
    assert res.exit_code == 2, res.output
    assert "com" in res.output
    assert "test" in res.output, "the error must make clear what to use instead"
    assert platform.services == {}, "an invalid argument must have no side effects"


def test_setup_accepts_tld_explicitly_allowed_in_config(env, monkeypatch):
    """Once explicitly allowed in config.toml, the same suffix on the command line must be accepted."""
    config_dir = env / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text('allowed_domain_suffixes = ["dev"]\n', encoding="utf-8")
    platform = _fake_setup_platform(monkeypatch, env)
    res = CliRunner().invoke(app, ["setup", "--domain-suffix", "dev"])
    assert res.exit_code == 0, res.output
    assert platform.services == {}  # the fake platform installed nothing, but the flow completed


def test_config_toml_with_public_tld_exits_1(env, monkeypatch):
    """Written in config.toml it is a **configuration error** (1) -- goes through main()'s backstop."""
    import sys

    from devproxy import cli

    config_dir = env / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text('domain_suffix = "com"\n', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["devproxy", "setup"])
    with pytest.raises(SystemExit) as cm:
        cli.main()
    assert cm.value.code == 1


# ------------------------------------- Firefox certificate trust reminder


class _FakeTrustCert:
    """Fake certificate component: both the CA install action and the Firefox note are scriptable."""

    name = "cert"

    def __init__(self, *a, **k):
        self.ca_path = Path("/tmp/fake-root.crt")

    def plan(self):
        from devproxy.platform.base import Action

        return [Action(description="install CA", command=["certutil", "-A", "-n", "x"])]

    def apply(self, actions):
        return None

    def firefox_note(self):
        return "Firefox has its own certificate store (cert9.db); the CA must be imported into it separately"


def test_trust_reminds_about_firefox(env, monkeypatch):
    """Firefox reads neither the NSS store nor the system trust store -- after installing, the user must be reminded to trust it separately."""
    monkeypatch.setattr("devproxy.cli._shared.CertComponent", _FakeTrustCert)
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 0, res.output
    assert "Firefox" in res.output
    assert "cert9.db" in res.output


def test_trust_stays_silent_without_firefox(env, monkeypatch):
    """Do not mention Firefox when it is not installed on this machine -- do not create noise."""

    class NoFirefoxCert(_FakeTrustCert):
        def firefox_note(self):
            return None

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", NoFirefoxCert)
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 0, res.output
    assert "Firefox" not in res.output


def test_trust_tolerates_component_without_firefox_note(env, monkeypatch):
    """When the component lacks the firefox_note capability, trust still completes normally."""

    class PlainCert(_FakeTrustCert):
        firefox_note = None

    monkeypatch.setattr("devproxy.cli._shared.CertComponent", PlainCert)
    res = CliRunner().invoke(app, ["trust", "--yes"])
    assert res.exit_code == 0, res.output


# ------------------------------------- Orca desktop launcher (Electron)


class _FakeOrcaCert(_FakeTrustCert):
    """Fake certificate component whose Orca launcher state is scriptable."""

    state = OrcaLauncherState.PATCHABLE
    patched = (True, Path("/tmp/orca-ide-app.bak"))

    def orca_launcher_state(self):
        return self.state

    def patch_orca_launcher(self):
        return self.patched


def _trust_orca(monkeypatch, cls=_FakeOrcaCert):
    monkeypatch.setattr("devproxy.cli._shared.CertComponent", cls)
    # 这些用例刻意在重定向环境里执行机器级动作，统一带逃生门
    return CliRunner().invoke(app, ["trust", "--orca", "--yes", "--allow-ephemeral-trust"])


def test_trust_orca_patches_the_launcher_and_names_the_backup(env, monkeypatch):
    res = _trust_orca(monkeypatch)
    assert res.exit_code == 0, res.output
    assert "Patched the Orca desktop launcher" in res.output
    assert "orca-ide-app.bak" in res.output
    # 提示里带上可直接照抄的恢复命令
    assert "To revert: cp /tmp/orca-ide-app.bak" in res.output


def test_trust_orca_says_when_the_launcher_is_already_patched(env, monkeypatch):
    class AlreadyPatched(_FakeOrcaCert):
        state = OrcaLauncherState.ALREADY_PATCHED
        patched = (False, None)

    res = _trust_orca(monkeypatch, AlreadyPatched)
    assert res.exit_code == 0, res.output
    assert "already passes --use-system-trust-store" in res.output


def test_trust_orca_explains_a_missing_launcher(env, monkeypatch):
    """脚本不存在：说清去哪找、怎么手动加，而不是笼统的 nothing to do。"""

    class Missing(_FakeOrcaCert):
        state = OrcaLauncherState.MISSING

    res = _trust_orca(monkeypatch, Missing)
    assert res.exit_code == 0, res.output
    assert "was not found" in res.output
    assert "orca-ide-app" in res.output
    assert "--use-system-trust-store" in res.output


def test_trust_orca_explains_a_changed_script(env, monkeypatch):
    """脚本内容变了、找不到目标行：说明情况并给手动处理办法，不抛栈也不装作成功。"""

    class Changed(_FakeOrcaCert):
        state = OrcaLauncherState.UNRECOGNIZED

    res = _trust_orca(monkeypatch, Changed)
    assert res.exit_code == 0, res.output
    # The console wraps the message at the terminal width, so a phrase can
    # be cut in half by a newline ("was left \nunchanged") -- and the runner
    # widths differ between ubuntu and macos. Flatten the whitespace before
    # matching phrases.
    shown = " ".join(((res.stdout or "") + (res.stderr or "")).split())
    assert "does not match the expected shape" in shown
    assert "--use-system-trust-store" in shown
    assert "Traceback" not in shown


def test_trust_orca_explains_an_unreadable_launcher(env, monkeypatch):
    """launcher 不可读：给出与探测状态一致的可读提示，而不是抛栈。"""

    class Unreadable(_FakeOrcaCert):
        state = OrcaLauncherState.UNREADABLE

    res = _trust_orca(monkeypatch, Unreadable)
    assert res.exit_code == 0, res.output
    # The console wraps the message at the terminal width, so a phrase can
    # be cut in half by a newline ("was left \nunchanged") -- and the runner
    # widths differ between ubuntu and macos. Flatten the whitespace before
    # matching phrases.
    shown = " ".join(((res.stdout or "") + (res.stderr or "")).split())
    assert "cannot be read" in shown
    assert "--use-system-trust-store" in shown
    assert "Traceback" not in shown


def test_trust_orca_reports_a_write_failure_readably(env, monkeypatch):
    """patch 过程中读写失败（磁盘满等）：可读提示 + 原文未动，不抛裸 traceback。"""

    class Failing(_FakeOrcaCert):
        def patch_orca_launcher(self):
            raise OSError("disk full")

    res = _trust_orca(monkeypatch, Failing)
    assert res.exit_code == 0, res.output
    # The console wraps the message at the terminal width, so a phrase can
    # be cut in half by a newline ("was left \nunchanged") -- and the runner
    # widths differ between ubuntu and macos. Flatten the whitespace before
    # matching phrases.
    shown = " ".join(((res.stdout or "") + (res.stderr or "")).split())
    assert "could not be patched" in shown
    assert "disk full" in shown
    assert "was left unchanged" in shown
    assert "Traceback" not in shown


def test_up_injects_sibling_route_ports(env, monkeypatch):
    """Foreground `devproxy up` also hands the app the ports of the routes that
    are already registered -- that is how a frontend finds its API when the
    two are started separately."""
    _patch_ctx(monkeypatch, env)
    _seed_route(env / "state", name="api", port=41001)
    captured = {}

    def fake_run(
        self,
        name,
        cmd,
        port=None,
        ready_timeout=None,
        on_ready=None,
        extra_env=None,
        health_check=None,
    ):
        captured["extra_env"] = extra_env
        return 0

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", fake_run)
    res = CliRunner().invoke(app, ["up", "web", "--", "npm", "run", "dev"])
    assert res.exit_code == 0, res.output
    assert captured["extra_env"]["DEVPROXY_API_PORT"] == "41001"
    assert "DEVPROXY_WEB_PORT" not in captured["extra_env"], (
        "the route being started does not get its own name in the table"
    )


def test_up_warns_when_a_referenced_port_variable_is_empty(env, monkeypatch):
    """A command that uses $DEVPROXY_API_PORT while no such route is
    registered would get an empty value -- say so, the failure is far away
    from the cause otherwise."""
    _patch_ctx(monkeypatch, env)
    captured = {}

    def fake_run(
        self,
        name,
        cmd,
        port=None,
        ready_timeout=None,
        on_ready=None,
        extra_env=None,
        health_check=None,
    ):
        captured["extra_env"] = extra_env
        return 0

    monkeypatch.setattr("devproxy.cli._shared.UpRunner.run", fake_run)
    res = CliRunner().invoke(
        app, ["up", "web", "--", "sh", "-c", "BACKEND_PORT=$DEVPROXY_API_PORT npm run dev"]
    )
    assert res.exit_code == 0, res.output
    assert "DEVPROXY_API_PORT" in res.output
    assert "will be empty" in res.output


def test_prune_skips_a_route_that_came_back_during_confirmation(env, monkeypatch):
    """确认窗口内同名路由被重新 up（新 pid、进程活）：不删，并如实说明。

    分类发生在提问之前；删除必须在事务里对最新记录重跑失效判定，
    否则确认期间复活的记录会被误删。
    """
    _patch_ctx(monkeypatch, env)
    free = _free_port()
    _seed_many_routes(env / "state", [{"name": "stale", "port": free, "pid": _dead_pid()}])
    from devproxy.gateway.runner import proc_start_time

    def confirm_and_revive(message, **kw):
        # 模拟确认期间应用被重新 up：同名记录被覆盖为新 pid + 真实 proc_start
        p = env / "state" / "routes.json"
        data = json.loads(p.read_text())
        data["routes"][0]["pid"] = os.getpid()
        data["routes"][0]["proc_start"] = proc_start_time(os.getpid())
        p.write_text(json.dumps(data))
        return True

    monkeypatch.setattr("devproxy.cli._shared._interactive", lambda: True)
    monkeypatch.setattr("devproxy.cli._shared.typer.confirm", confirm_and_revive)

    res = CliRunner().invoke(app, ["prune"])
    assert res.exit_code == 0, res.output
    assert "not pruned" in res.output
    remaining = json.loads((env / "state" / "routes.json").read_text())["routes"]
    assert [r["name"] for r in remaining] == ["stale"], "the revived route must survive"
