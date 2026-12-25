"""Which wanted ports are already taken, and by whom.

`devproxy ls` used to answer "is this route up?" and nothing else. The
question users actually have when a route fails to start is "**who** took my
port?" -- and the answer was never available: `ls` read the route table (not
the OS), and the port check was a bare TCP connect that knew nothing about
the holder.

This module joins the two views:

- the **wants**: the ports *this* project wants -- the up-mode declarations
  in its devproxy.toml (a route that failed to start is not in the route
  table at all, and that is exactly the case the user asks about) plus the
  ports of its own registered up routes. Expose routes are left out on
  purpose: their upstream is a process devproxy does not manage, so their
  port is never "taken" in the sense that matters here.
- the **reality**: who listens on those ports right now (see
  `gateway.portowner`).

A port is a conflict when the listener is not part of *this* project's app
tree. A process devproxy started for another project is a conflict too --
that app owns the port, so this project's app cannot bind it -- and the
holder is reported together with the project it belongs to. A process nobody
registered at all (a hand-started uvicorn, an editor's helper) is reported
as an unregistered holder.
"""

from __future__ import annotations

from dataclasses import dataclass

from devproxy.gateway.portowner import PortOwner
from devproxy.gateway.portowner import descendants
from devproxy.gateway.portowner import port_owners
from devproxy.gateway.portowner import process_parents
from devproxy.gateway.project import MODE_UP
from devproxy.gateway.project import ProjectFile
from devproxy.gateway.routes import Route


@dataclass(frozen=True)
class PortConflict:
    """A wanted port that somebody else is already listening on."""

    port: int
    # The route that wanted the port (this project's declaration).
    wanted_by: str
    owner: PortOwner
    # The devproxy.toml that registered the holder, when the holder is an
    # app devproxy started for some project. None = nobody registered it.
    holder_source: str | None = None


def wanted_ports(routes: list[Route], project: ProjectFile | None) -> dict[int, str]:
    """port -> the route name that wants it (this project's ports only).

    Two sources feed in: the project's own registered up routes, and the
    up-mode declarations in the project's devproxy.toml. The latter matters
    because a route that failed to start is not in the table at all -- the
    case where the user wonders who took the port.
    """
    wanted: dict[int, str] = {}
    if project is not None:
        for declared in project.routes:
            if declared.mode == MODE_UP and declared.port:
                wanted.setdefault(int(declared.port), declared.name)
        for route in routes:
            if route.mode == MODE_UP and route.source == str(project.path):
                wanted.setdefault(route.port, route.name)
        return wanted
    # Outside a project there are no declarations to consult: every
    # registered up route's port is a port "someone" wants.
    for route in routes:
        if route.mode == MODE_UP:
            wanted.setdefault(route.port, route.name)
    return wanted


def find_port_conflicts(
    routes: list[Route],
    project: ProjectFile | None,
    project_source: str | None,
) -> list[PortConflict]:
    """Ports this project wants that are already taken.

    `routes` is the whole route table (every project), `project_source` the
    devproxy.toml of the project the caller stands in (None outside a
    project). A listener that belongs to another project's route is a
    conflict too -- it holds the port, so this project's app cannot bind it.
    """
    wants = wanted_ports(routes, project)
    if not wants:
        return []

    parents = process_parents()
    mine: set[int] = set()
    holder_of: dict[int, Route] = {}
    for route in routes:
        if route.mode != MODE_UP or route.pid is None:
            continue
        tree = descendants({route.pid}, parents)
        # Outside a project every registered app counts as "ours" (there is
        # no other scope to compare against); inside one, only this
        # project's.
        if project_source is None or route.source == project_source:
            mine |= tree
        for pid in tree:
            holder_of.setdefault(pid, route)

    conflicts: list[PortConflict] = []
    owners = port_owners(wants.keys())
    for port, name in sorted(wants.items()):
        owner = owners.get(port)
        if owner is None:
            # Nobody is listening -- the port is free (or unreadable).
            continue
        if owner.pid in mine:
            # This project's own app: expected, not a conflict.
            continue
        holder = holder_of.get(owner.pid)
        conflicts.append(
            PortConflict(
                port=port,
                wanted_by=name,
                owner=owner,
                holder_source=holder.source if holder is not None else None,
            )
        )
    return conflicts
