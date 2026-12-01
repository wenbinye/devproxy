"""The prune command: remove stale route records (dead process, unreachable port).

`devproxy ls` shows "⛔ unreachable" for records whose port no longer answers,
but there was no way to act on them. How they arise: a machine reboot (the
route table is persistent, the pids are not), a worker killed with SIGKILL (the
watcher that would have unregistered the route died with it), a deleted
worktree. Prune removes exactly those records -- and nothing else:

- a port that is down while its process is still alive is an app starting up
  or stuck -- not garbage, and pruning right after `up` would kill a launch;
- an expose route's upstream is an external service; paused is not garbage.

Only records that fail **both** probes (`reachable(port)` and
`app_process_alive`) count as stale, so pid reuse is handled the same way
everywhere else is: a reused pid with a different proc_start is not "alive".
"""

from __future__ import annotations

import typer
from rich.markup import escape

from devproxy.cli import _shared as s
from devproxy.cli import app
from devproxy.cli._shared import EXIT_DECLINED
from devproxy.cli._shared import EXIT_OK
from devproxy.gateway.project import MODE_EXPOSE
from devproxy.gateway.routes import Route
from devproxy.gateway.routes import RouteTable
from devproxy.gateway.routes import RouteTableError
from devproxy.gateway.runner import reachable
from devproxy.gateway.store import RouteStoreError
from devproxy.gateway.sync import app_process_alive


def _classify(
    routes: list[Route], include_expose: bool
) -> tuple[list[Route], list[Route], int, int]:
    """Split the table into (stale up routes, stale expose routes,
    alive-but-unreachable, skipped expose routes).

    An expose route's upstream is an external service: "not answering right
    now" is not the same as "gone", so it is only collected when the user
    asks for it explicitly (--expose).
    """
    stale: list[Route] = []
    stale_expose: list[Route] = []
    alive_unreachable = 0
    expose_skipped = 0
    for route in routes:
        if reachable(route.port):
            continue
        if route.mode == MODE_EXPOSE:
            if include_expose:
                stale_expose.append(route)
            else:
                expose_skipped += 1
        elif app_process_alive(route):
            alive_unreachable += 1
        else:
            stale.append(route)
    return stale, stale_expose, alive_unreachable, expose_skipped


@app.command()
def prune(
    yes: bool = typer.Option(False, "--yes", help="Non-interactive mode; do not ask"),
    expose: bool = typer.Option(
        False,
        "--expose",
        help="Also remove expose routes whose upstream stopped answering "
        "(by default they are only reported)",
    ),
) -> None:
    """Remove stale route records (process dead, port unreachable)."""
    _, _, store, _ = s.build_context()
    try:
        routes = store.list()
    except RouteTableError as e:
        s.fail(str(e))
    stale, stale_expose, alive_unreachable, expose_skipped = _classify(routes, expose)
    if expose_skipped:
        s.console.print(
            f"{expose_skipped} expose route(s) unreachable "
            "(skipped -- the upstream is an external service, not garbage; "
            "add --expose to remove them)"
        )
    if alive_unreachable:
        s.console.print(
            f"{alive_unreachable} route(s) unreachable but their process is still alive (skipped)"
        )
    doomed = stale + stale_expose
    if not doomed:
        s.console.print("(no stale routes)")
        raise typer.Exit(EXIT_OK)

    for route in stale:
        pid = route.pid if route.pid is not None else "-"
        s.console.print(
            f"  ⛔ {escape(route.name)} → https://{escape(route.domain)} "
            f"port {route.port} (pid {pid} dead)"
        )
    for route in stale_expose:
        s.console.print(
            f"  ⛔ {escape(route.name)} → https://{escape(route.domain)} "
            f"port {route.port} (expose route, upstream unreachable)"
        )
    # Confirm first, act second -- same order as sync's --prune: nothing has
    # changed while the question is on screen.
    interactive = s._interactive() and not yes
    if not interactive and not yes:
        names = ", ".join(r.name for r in doomed)
        s.err_console.print(
            f"Non-interactive environment without --yes; refusing to prune (would remove: {names})."
        )
        raise typer.Exit(EXIT_DECLINED)
    if interactive and not s.typer.confirm(
        f"Prune {len(doomed)} route(s)? (this unregisters their domains)",
        default=False,
    ):
        s.console.print("Cancelled: nothing was changed.")
        raise typer.Exit(EXIT_DECLINED)

    stale_names = {route.name for route in doomed}

    def _remove(table: RouteTable) -> None:
        for name in stale_names:
            table.remove(name)

    try:
        store.mutate(_remove)
    except (RouteStoreError, RouteTableError) as e:
        s.fail(str(e))
    # No process is killed here -- a stale record's process is already gone
    # (or its pid was reused by something else); there is nothing to signal.
    for route in doomed:
        s.console.print(f"✔ pruned {escape(route.name)}")
