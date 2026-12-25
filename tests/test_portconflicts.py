"""portconflicts: which wanted ports are already taken, and by whom."""

from pathlib import Path

from devproxy.gateway.portconflicts import find_port_conflicts
from devproxy.gateway.portconflicts import wanted_ports
from devproxy.gateway.portowner import PortOwner
from devproxy.gateway.project import ProjectFile
from devproxy.gateway.project import ProjectRoute
from devproxy.gateway.routes import Route


def _project(routes: list[ProjectRoute]) -> ProjectFile:
    return ProjectFile(path=Path("/projects/p/devproxy.toml"), routes=routes)


def _route(name: str, port: int, source: str | None = None, mode: str = "up") -> Route:
    return Route(
        name=name,
        domain=f"{name}.test",
        port=port,
        mode=mode,
        upstream=f"127.0.0.1:{port}",
        source=source,
    )


def test_wanted_ports_prefers_the_declaration(monkeypatch):
    """A route that failed to start is not in the table -- its declared port
    must still be checked."""
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    assert wanted_ports([], project) == {18180: "api"}


def test_wanted_ports_ignores_expose_declarations(monkeypatch):
    """An expose route points at a process devproxy does not manage -- its
    upstream is never a conflict."""
    project = _project(
        [
            ProjectRoute(name="web", mode="expose", port=18150),
            ProjectRoute(name="api", command=["x"], port=18180),
        ]
    )
    assert wanted_ports([], project) == {18180: "api"}


def test_wanted_ports_skips_declarations_without_a_port(monkeypatch):
    """A dynamically allocated port is not known in advance."""
    project = _project([ProjectRoute(name="api", command=["x"])])
    assert wanted_ports([], project) == {}


def test_wanted_ports_only_covers_this_project_inside_a_project(monkeypatch):
    """Another project's registered route must not become this project's want."""
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    routes = [_route("other", 42100, source="/projects/other/devproxy.toml")]
    assert wanted_ports(routes, project) == {18180: "api"}


def test_wanted_ports_covers_every_up_route_outside_a_project(monkeypatch):
    routes = [_route("web", 42100), _route("legacy", 42101, mode="expose")]
    assert wanted_ports(routes, None) == {42100: "web"}


def test_find_port_conflicts_reports_an_unregistered_holder(monkeypatch):
    """A hand-started uvicorn holds the port: nobody registered it."""
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {18180: PortOwner(pid=4242, command="uvicorn wcode.main:app")},
    )
    monkeypatch.setattr("devproxy.gateway.portconflicts.process_parents", lambda: {})
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    conflicts = find_port_conflicts([], project, str(project.path))
    assert len(conflicts) == 1
    assert conflicts[0].port == 18180
    assert conflicts[0].wanted_by == "api"
    assert conflicts[0].owner.pid == 4242
    assert conflicts[0].holder_source is None


def test_find_port_conflicts_names_the_other_project_that_holds_the_port(monkeypatch):
    """The holder belongs to another project's route -- say whose."""
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {18180: PortOwner(pid=4242, command="uvicorn wcode.main:app")},
    )
    # pid 4242 is a child of the route's pid 4200 -> it is that app's socket
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.process_parents",
        lambda: {4200: 1, 4242: 4200},
    )
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    other = _route("web", 18180, source="/projects/greenfield-core/devproxy.toml")
    other.pid = 4200
    conflicts = find_port_conflicts([other], project, str(project.path))
    assert len(conflicts) == 1
    assert conflicts[0].holder_source == "/projects/greenfield-core/devproxy.toml"


def test_find_port_conflicts_ignores_this_projects_own_app(monkeypatch):
    """The project's own app listening on its own port is the normal case."""
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {18180: PortOwner(pid=4242, command="uvicorn wcode.main:app")},
    )
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.process_parents",
        lambda: {4200: 1, 4242: 4200},
    )
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    mine = _route("api", 18180, source="/projects/p/devproxy.toml")
    mine.pid = 4200
    conflicts = find_port_conflicts([mine], project, str(project.path))
    assert conflicts == []


def test_find_port_conflicts_ignores_a_free_port(monkeypatch):
    """Nobody listening -> nothing to report."""
    monkeypatch.setattr("devproxy.gateway.portconflicts.port_owners", lambda ports: {})
    monkeypatch.setattr("devproxy.gateway.portconflicts.process_parents", lambda: {})
    project = _project([ProjectRoute(name="api", command=["x"], port=18180)])
    assert find_port_conflicts([], project, str(project.path)) == []


def test_find_port_conflicts_without_wants_is_empty(monkeypatch):
    monkeypatch.setattr(
        "devproxy.gateway.portconflicts.port_owners",
        lambda ports: {18180: PortOwner(pid=4242, command="x")},
    )
    monkeypatch.setattr("devproxy.gateway.portconflicts.process_parents", lambda: {})
    assert find_port_conflicts([], None, None) == []
