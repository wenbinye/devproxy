from __future__ import annotations

from pathlib import Path

import typer
from rich.markup import escape
from rich.table import Table

from devproxy.cli import _shared as s
from devproxy.cli import app
from devproxy.cli._shared import EXIT_OK
from devproxy.gateway.portconflicts import PortConflict
from devproxy.gateway.portconflicts import find_port_conflicts
from devproxy.gateway.project import MODE_UP
from devproxy.gateway.project import ProjectFile
from devproxy.gateway.project import ProjectFileError
from devproxy.gateway.project import find_project_file
from devproxy.gateway.project import load_project_file
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.runner import reachable
from devproxy.gateway.sync import app_process_alive


def _pid_cell(route: Route) -> str:
    """The pid of the process devproxy started, or a dash when there is none.

    A pid that no longer belongs to the app (the process exited, or the system
    reused the number) is marked as dead -- showing it bare would invite the
    reader to kill an unrelated process. This is the same identity check
    (`proc_start`) that decides whether a route is still alive.
    """
    if route.mode != MODE_UP or route.pid is None:
        return "-"
    if not app_process_alive(route):
        return f"{route.pid} (dead)"
    return str(route.pid)


def _mode_cell(route: Route) -> str:
    """The mode, with a [daemon] badge on routes that have a detached
    supervisor: "who do I signal?" has a different answer for those."""
    if route.supervisor_pid is None:
        return escape(route.mode)
    return escape(f"{route.mode} [daemon]")


def _load_project(found: Path | None) -> ProjectFile | None:
    """The current project's declarations, when readable -- a malformed file
    must not break `ls` (the routes still list fine without it)."""
    if found is None:
        return None
    try:
        return load_project_file(found)
    except ProjectFileError:
        return None


def _print_port_conflicts(conflicts: list[PortConflict]) -> None:
    """Ports this project wants that somebody else already holds."""
    if not conflicts:
        return
    s.console.print("")
    s.console.print(
        "[yellow]Ports wanted by this project but held by another process "
        "(starting the route will fail):[/yellow]"
    )
    table = Table(show_header=True, header_style="bold")
    table.add_column("PORT")
    table.add_column("WANTED BY")
    table.add_column("PID")
    table.add_column("HOLDER")
    table.add_column("OWNER")
    for conflict in conflicts:
        table.add_row(
            str(conflict.port),
            escape(conflict.wanted_by),
            str(conflict.owner.pid),
            escape(conflict.owner.command or "?"),
            escape(_owner_cell(conflict)),
        )
    s.console.print(table)


def _owner_cell(conflict: PortConflict) -> str:
    """Where the holder came from: another project's route, or nobody's."""
    if conflict.holder_source is None:
        return "(not started by devproxy)"
    return f"project: {conflict.holder_source}"


def _project_cell(route: Route) -> str:
    """Which project's devproxy.toml registered this route.

    Only shown with --all (where routes of several projects sit in one
    table), and shortened: the home directory becomes `~`, because the full
    path would make the table unreadable.
    """
    if route.source is None:
        return "(manual)"
    home = str(Path.home())
    if route.source.startswith(home + "/"):
        return "~/" + route.source[len(home) + 1 :]
    return route.source


def _list_routes(show_all: bool = False) -> None:
    """List every registered route (scoped to devproxy.toml when one is found)."""
    _, _, store, _ = s.build_context()
    try:
        all_routes = store.list()
    except RouteTableError as e:
        s.fail(str(e))
    # Inside a project: only the routes registered FROM this devproxy.toml --
    # the same rule `down` and `prune` apply. A matching NAME is not enough:
    # two projects may both declare `web`, and filtering by name would show the
    # other project's route while hiding this project's manual `up` routes.
    # --all lifts the filter: the user asked to see the whole machine.
    found = find_project_file()
    project = _load_project(found)
    project_source: str | None = None
    routes = all_routes
    if found is not None:
        source = str(found)
        project_source = source
        if not show_all:
            mine = [r for r in all_routes if r.source == source]
            hidden = len(all_routes) - len(mine)
            routes = mine
            if hidden:
                s.console.print(
                    f"[dim]({hidden} other route(s) on this machine do not belong to "
                    "this project; hidden)[/dim]"
                )
    # The conflicts are computed from the whole table (not the filtered
    # view): the port someone else holds is exactly the thing the filtered
    # table cannot show.
    conflicts = find_port_conflicts(all_routes, project, project_source)
    if not routes:
        s.console.print("(no routes)")
        _print_port_conflicts(conflicts)
        raise typer.Exit(EXIT_OK)
    table = Table(show_header=True, header_style="bold")
    table.add_column("NAME")
    table.add_column("DOMAIN")
    table.add_column("PORT")
    table.add_column("MODE")
    table.add_column("PID")
    table.add_column("STATUS")
    # With --all the table mixes projects, so it must say which project
    # each route belongs to -- otherwise the list cannot be read.
    if show_all:
        table.add_column("PROJECT")
    for r in routes:
        ok = reachable(r.port)
        row = [
            escape(r.name),
            escape(r.domain),
            str(r.port),
            _mode_cell(r),
            _pid_cell(r),
            "● reachable" if ok else "⛔ unreachable",
        ]
        if show_all:
            row.append(escape(_project_cell(r)))
        table.add_row(*row)
    s.console.print(table)
    _print_port_conflicts(conflicts)


@app.command(name="ls", help="List every registered route (= ps)")
def ls(
    show_all: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="List every route on this machine, not only this project's "
        "(inside a project, the other projects' routes are listed too)",
    ),
) -> None:
    _list_routes(show_all)


@app.command(name="ps", help="List every registered route (= ls, named after docker compose)")
def ps(
    show_all: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="List every route on this machine, not only this project's "
        "(inside a project, the other projects' routes are listed too)",
    ),
) -> None:
    _list_routes(show_all)
