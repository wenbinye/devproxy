from pathlib import Path

from devproxy.core.paths import Paths
from devproxy.core.paths import default_paths
from devproxy.core.paths import default_state_dir


def test_derived_paths(tmp_path):
    p = Paths(tmp_path / "c", tmp_path / "s", tmp_path / "d")
    assert p.config_toml == tmp_path / "c" / "config.toml"
    assert p.caddyfile == tmp_path / "c" / "Caddyfile"
    assert p.sites_caddy == tmp_path / "c" / "sites.caddy"
    assert p.routes_json == tmp_path / "s" / "routes.json"
    assert p.routes_caddy == tmp_path / "s" / "routes.caddy"
    assert p.lock_path == tmp_path / "s" / "routes.lock"
    assert p.backup_dir == tmp_path / "s" / "backups"
    assert p.log_dir == tmp_path / "s" / "logs"


def test_ensure_creates_config_and_state_only(tmp_path):
    p = Paths(tmp_path / "c", tmp_path / "s", tmp_path / "d")
    p.ensure()
    assert p.config_dir.is_dir()
    assert p.state_dir.is_dir()
    assert not p.data_dir.exists(), (
        "data_dir is created by Caddy itself; the tool never pre-creates it"
    )


def test_ensure_files_creates_import_targets(tmp_path):
    p = Paths(tmp_path / "c", tmp_path / "s", tmp_path / "d")
    p.ensure_files()
    assert p.sites_caddy.is_file()
    assert p.routes_caddy.is_file()
    assert p.sites_caddy.read_text() == ""


def test_default_paths_honours_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DEVPROXY_STATE_DIR", str(tmp_path / "st"))
    monkeypatch.setenv("DEVPROXY_DATA_DIR", str(tmp_path / "data"))
    p = default_paths()
    assert p.config_dir == tmp_path / "cfg"
    assert p.state_dir == tmp_path / "st"
    assert p.data_dir == tmp_path / "data"


def test_default_paths_stay_inside_isolated_home():
    """With HOME pointed at a temp dir by the fixture, no default path may land in the real HOME.

    Otherwise one ensure_files() would conjure files inside the user's real
    ~/.config/devproxy and ~/.local/state/devproxy.
    """
    home = Path.home()
    p = default_paths()
    for path in (p.config_dir, p.state_dir, p.data_dir):
        assert str(path).startswith(str(home)), f"{path} escaped HOME"


def test_default_state_dir_is_the_single_source_of_truth(tmp_path, monkeypatch):
    """The state directory has exactly one source -- the platform layer must not build its own path."""
    monkeypatch.setenv("DEVPROXY_STATE_DIR", str(tmp_path / "st"))
    assert default_state_dir() == tmp_path / "st"
    assert default_paths().state_dir == tmp_path / "st"


def test_default_state_dir_defaults_under_home(tmp_path, monkeypatch):
    monkeypatch.delenv("DEVPROXY_STATE_DIR", raising=False)
    assert default_state_dir(tmp_path) == tmp_path / ".local" / "state" / "devproxy"
    assert default_state_dir() == Path.home() / ".local" / "state" / "devproxy"


def test_default_paths_can_ignore_the_environment(monkeypatch):
    """ignore_env=True must yield the machine's hard defaults, whatever the
    DEVPROXY_*_DIR env vars say -- ephemeral-environment detection compares the
    redirect against exactly those defaults, and comparing against a default that
    was itself read from the env would make the check a no-op."""
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", "/tmp/sandbox/config")
    monkeypatch.setenv("DEVPROXY_STATE_DIR", "/tmp/sandbox/state")
    monkeypatch.setenv("DEVPROXY_DATA_DIR", "/tmp/sandbox/data")

    p = default_paths(ignore_env=True)
    home = Path.home()
    assert p.config_dir == home / ".config" / "devproxy"
    assert p.state_dir == home / ".local" / "state" / "devproxy"
    assert p.data_dir == home / ".local" / "share" / "caddy"

    redirected = default_paths()
    assert redirected.config_dir == Path("/tmp/sandbox/config"), (
        "the env-reading default must keep working"
    )


def test_empty_env_values_count_as_unset(monkeypatch):
    """DEVPROXY_*_DIR="" is "not set": paths fall back to the defaults everywhere.

    os.environ.get(var, default) used to turn "" into Path("") == "." (the cwd);
    default_state_dir() and ephemeral_environment() already treated "" as unset --
    now all of them agree.
    """
    monkeypatch.setenv("DEVPROXY_CONFIG_DIR", "")
    monkeypatch.setenv("DEVPROXY_STATE_DIR", "")
    monkeypatch.setenv("DEVPROXY_DATA_DIR", "")

    p = default_paths()
    hard = default_paths(ignore_env=True)
    assert p.config_dir == hard.config_dir
    assert p.state_dir == hard.state_dir
    assert p.data_dir == hard.data_dir
