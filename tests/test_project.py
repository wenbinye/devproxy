"""devproxy.toml: file discovery, parsing, and validation."""

from pathlib import Path

import pytest

from devproxy.gateway.project import MODE_EXPOSE
from devproxy.gateway.project import MODE_UP
from devproxy.gateway.project import PROJECT_FILE_NAME
from devproxy.gateway.project import ProjectFileError
from devproxy.gateway.project import find_project_file
from devproxy.gateway.project import load_project_file
from devproxy.gateway.project import referenced_port_vars
from devproxy.gateway.project import resolve_project_file

VALID = """
[[routes]]
name = "web"
command = ["npm", "run", "dev"]

[[routes]]
name = "legacy"
mode = "expose"
port = 3000
"""


def _write(path: Path, text: str = VALID) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _has_ancestor_file(start: Path) -> bool:
    for directory in (start, *start.parents):
        if (directory / PROJECT_FILE_NAME).is_file():
            return True
    return False


# ------------------------------- File discovery


def test_find_project_file_in_current_directory(tmp_path):
    target = _write(tmp_path / PROJECT_FILE_NAME)
    assert find_project_file(tmp_path) == target


def test_find_project_file_walks_up_to_project_root(tmp_path):
    """Even when the user runs sync in a subdirectory, it must find the one at the project root."""
    target = _write(tmp_path / PROJECT_FILE_NAME)
    nested = tmp_path / "src" / "deep"
    nested.mkdir(parents=True)
    assert find_project_file(nested) == target


def test_find_project_file_returns_none_when_missing(tmp_path):
    if _has_ancestor_file(tmp_path):
        pytest.skip('a devproxy.toml exists in an ancestor directory; cannot assert "not found"')
    assert find_project_file(tmp_path) is None


def test_find_project_file_prefers_the_closest_one(tmp_path):
    outer = _write(tmp_path / PROJECT_FILE_NAME)
    inner_dir = tmp_path / "inner"
    inner_dir.mkdir()
    inner = _write(inner_dir / PROJECT_FILE_NAME)
    assert find_project_file(inner_dir) == inner
    assert outer != inner


def test_resolve_project_file_finds_file_upwards(tmp_path, monkeypatch):
    target = _write(tmp_path / PROJECT_FILE_NAME)
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert resolve_project_file(None) == target


def test_resolve_project_file_uses_explicit_file(tmp_path, monkeypatch):
    """With an explicit --file, do not search upwards."""
    _write(tmp_path / PROJECT_FILE_NAME)
    other = _write(tmp_path / "other.toml", VALID)
    monkeypatch.chdir(tmp_path)
    assert resolve_project_file(other) == other


def test_resolve_project_file_accepts_relative_explicit_path(tmp_path, monkeypatch):
    other = _write(tmp_path / "other.toml", VALID)
    monkeypatch.chdir(tmp_path)
    assert resolve_project_file(Path("other.toml")) == other


def test_resolve_project_file_reports_missing_explicit_file(tmp_path):
    with pytest.raises(ProjectFileError) as cm:
        resolve_project_file(tmp_path / "absent.toml")
    assert "does not exist" in str(cm.value)


def test_resolve_project_file_reports_not_found(tmp_path, monkeypatch):
    if _has_ancestor_file(tmp_path):
        pytest.skip('a devproxy.toml exists in an ancestor directory; cannot assert "not found"')
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ProjectFileError) as cm:
        resolve_project_file(None)
    assert PROJECT_FILE_NAME in str(cm.value)


# --------------------------------- Parsing


def test_load_project_file_parses_up_and_expose(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME)
    project = load_project_file(path)
    assert [r.name for r in project.routes] == ["web", "legacy"]
    web = project.get("web")
    assert web.mode == MODE_UP
    assert web.command == ["npm", "run", "dev"]
    assert web.port is None
    legacy = project.get("legacy")
    assert legacy.mode == MODE_EXPOSE
    assert legacy.port == 3000
    assert legacy.command is None


def test_load_project_file_exposes_project_dir(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME)
    project = load_project_file(path)
    assert project.project_dir == tmp_path


def test_load_project_file_accepts_empty_file(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, "")
    project = load_project_file(path)
    assert project.routes == []


def test_load_project_file_reads_ready_timeout(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nready_timeout = 5\n',
    )
    assert load_project_file(path).get("web").ready_timeout == 5


def test_load_project_file_reads_health_check(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nhealth_check = "/api/v1/health"\n',
    )
    assert load_project_file(path).get("web").health_check == "/api/v1/health"


def test_load_project_file_reads_health_check_url(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nhealth_check = "https://example.test/health"\n',
    )
    assert load_project_file(path).get("web").health_check == "https://example.test/health"


def test_health_check_must_be_a_string(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nhealth_check = 5\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "health_check must be a string" in str(cm.value)


def test_health_check_must_be_a_path_or_a_url(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nhealth_check = "ftp://example.test/health"\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "must be a path" in str(cm.value)


def test_health_check_rejects_a_malformed_url(tmp_path):
    """`http://127.0.0.1:abc/x`、`http://[::1` 这类畸形 URL 必须在声明处就报
    ProjectFileError，而不是等 probe() 在运行时抛裸 ValueError。"""
    for raw in ("http://127.0.0.1:abc/x", "http://[::1"):
        path = _write(
            tmp_path / PROJECT_FILE_NAME,
            f'[[routes]]\nname = "web"\ncommand = ["x"]\nhealth_check = "{raw}"\n',
        )
        with pytest.raises(ProjectFileError) as cm:
            load_project_file(path)
        assert "must be a path" in str(cm.value)


def test_expose_mode_rejects_health_check(tmp_path):
    """Expose mode starts no process, so there is no readiness to check."""
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "legacy"\nmode = "expose"\nport = 3000\nhealth_check = "/health"\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "expose mode" in str(cm.value)


# --------------------------------- Errors


def test_toml_syntax_error_reports_file_and_position(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, "[[routes]\nname = 'web'\n")
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    message = str(cm.value)
    assert str(path) in message
    assert "TOML" in message
    assert "line" in message  # tomllib includes line/column numbers


def test_unknown_top_level_key_is_rejected(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, "routesx = []\n")
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "routesx" in str(cm.value)


def test_unknown_route_key_is_rejected(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nprot = 3000\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "prot" in str(cm.value)
    assert "routes[0]" in str(cm.value)


def test_missing_name_is_rejected(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, '[[routes]]\ncommand = ["x"]\n')
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "name" in str(cm.value)


def test_invalid_name_is_rejected(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, '[[routes]]\nname = "Bad_Name"\ncommand = ["x"]\n')
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "Bad_Name" in str(cm.value)


def test_up_mode_requires_command(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, '[[routes]]\nname = "web"\n')
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "command" in str(cm.value)


def test_expose_mode_requires_port(tmp_path):
    path = _write(tmp_path / PROJECT_FILE_NAME, '[[routes]]\nname = "web"\nmode = "expose"\n')
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "port" in str(cm.value)


def test_expose_mode_rejects_command(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\nmode = "expose"\nport = 3000\ncommand = ["x"]\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "command" in str(cm.value)


def test_command_must_be_a_list(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = "npm run dev"\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "command" in str(cm.value)


def test_command_items_must_be_strings(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["npm", 3]\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "command" in str(cm.value)


def test_invalid_mode_is_rejected(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\nmode = "start"\ncommand = ["x"]\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "mode" in str(cm.value)


def test_port_out_of_range_is_rejected(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\nmode = "expose"\nport = 70000\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "port" in str(cm.value)


def test_port_must_be_integer(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\nmode = "expose"\nport = "3000"\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "port" in str(cm.value)


def test_ready_timeout_out_of_range_is_rejected(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\nready_timeout = 99999\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "ready_timeout" in str(cm.value)


def test_duplicate_names_are_rejected(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["x"]\n\n[[routes]]\nname = "web"\ncommand = ["y"]\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "more than once" in str(cm.value)


def test_missing_file_is_reported(tmp_path):
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(tmp_path / "absent.toml")
    assert "does not exist" in str(cm.value)


def test_sibling_port_reference_to_undeclared_route_is_rejected(tmp_path):
    """A command asking for a port no route of this file provides would get
    an empty value -- say so while the file is read."""
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "web"\ncommand = ["sh", "-c", "BACKEND_PORT=$DEVPROXY_API_PORT npm run dev"]\n',
    )
    with pytest.raises(ProjectFileError) as cm:
        load_project_file(path)
    assert "DEVPROXY_API_PORT" in str(cm.value)
    assert "api" in str(cm.value)


def test_sibling_port_reference_to_declared_route_is_accepted(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "api"\ncommand = ["npm", "run", "api"]\n\n'
        '[[routes]]\nname = "web"\ncommand = ["sh", "-c", "BACKEND_PORT=$DEVPROXY_API_PORT npm run dev"]\n',
    )
    project = load_project_file(path)
    assert [r.name for r in project.routes] == ["api", "web"]


def test_referenced_port_vars_reads_both_shell_forms(tmp_path):
    path = _write(
        tmp_path / PROJECT_FILE_NAME,
        '[[routes]]\nname = "api"\ncommand = ["npm", "run", "api"]\n\n'
        '[[routes]]\nname = "web"\n'
        'command = ["sh", "-c", "A=$DEVPROXY_API_PORT B=${DEVPROXY_WEB_PORT}"]\n',
    )
    project = load_project_file(path)
    web = project.get("web")
    assert referenced_port_vars(web.command) == ["DEVPROXY_API_PORT", "DEVPROXY_WEB_PORT"]
