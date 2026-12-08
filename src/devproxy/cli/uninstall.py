"""The uninstall command: only output and exit codes; planning and execution live in
lifecycle.uninstall."""

from __future__ import annotations

import typer

from devproxy.cli import _shared as s
from devproxy.cli import app
from devproxy.cli._shared import EXIT_DECLINED
from devproxy.cli._shared import EXIT_FAIL
from devproxy.cli._shared import EXIT_OK


def _machine_level_targets(platform, plan) -> list[str]:
    """The REAL machine paths this plan would touch -- units, DNS files, system CA.

    Listed for the ephemeral-environment refusal so the user sees exactly what is
    outside the redirected tree (the CA trust store, systemd units and files under
    /etc are never redirected by DEVPROXY_*_DIR).
    """
    targets: list[str] = []
    for action in plan.actions:
        if action.privileged and action.path is not None:
            targets.append(str(action.path))
        if action.kind == "run" and action.command[:1] == ["remove-service"]:
            targets.append(str(platform.service_unit_path(action.command[1])))
    return targets


def _refuse_ephemeral_environment(platform, plan, config, allow: bool) -> None:
    """Refuse to uninstall a redirected environment's machine-wide targets.

    Uninstall stops services, deletes DNS drop-ins, and removes the CA from the
    system trust store; none of those follow `DEVPROXY_*_DIR`. Running it from a
    sandbox tree would tear down the **real** machine's setup, so it is refused
    unless `--allow-ephemeral-trust` says otherwise. `--dry-run` is read-only and
    exits before this check.
    """
    if allow or not s.ephemeral_environment(config):
        return
    targets = _machine_level_targets(platform, plan)
    if not targets:
        # Only redirected, tool-owned paths are involved -- a pure sandbox cleanup
        # is safe and must keep working.
        return
    listed = "; ".join(targets)
    s.err_console.print(
        "This is an ephemeral devproxy environment (the DEVPROXY_*_DIR env vars "
        "redirect the storage into a temporary tree), but uninstall would touch "
        f"machine-wide targets that are NOT redirected: {listed}. Refusing. "
        "Pass --allow-ephemeral-trust if you really mean it."
    )
    raise typer.Exit(EXIT_DECLINED)


@app.command()
def uninstall(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Only print the steps; change nothing and need no sudo"
    ),
    yes: bool = typer.Option(False, "--yes", help="Non-interactive mode; do not ask"),
    purge: bool = typer.Option(
        False,
        "--purge",
        help="Also delete the Caddy storage, backups, and the downloaded caddy binary "
        "(asked interactively when omitted)",
    ),
    remove_ca: bool = typer.Option(
        False,
        "--remove-ca",
        help="Also remove the CA (asked interactively when omitted; migrated CAs are kept by default)",
    ),
    allow_ephemeral_trust: bool = typer.Option(
        False,
        "--allow-ephemeral-trust",
        help="Allow machine-wide steps even in a redirected (DEVPROXY_*_DIR) environment",
    ),
) -> None:
    """Uninstall devproxy: stop services, remove units, the DNS route, and (optionally) the CA.

    Your config, personal sites, Caddy storage, and backups are kept by default.
    """
    paths, config, _, _ = s.build_context()
    platform = s._platform()

    def _plan(purge_: bool, remove_ca_: bool):
        return s.build_uninstall_plan(
            platform,
            paths,
            config,
            purge=purge_,
            remove_ca=remove_ca_,
            dry_run=dry_run,
        )

    try:
        plan = _plan(purge, remove_ca)
    except Exception as e:  # noqa: BLE001 -- a failed plan must become a readable message + exit 1
        s.fail(str(e))

    s.render_uninstall_plan(plan, dry_run=dry_run)

    if plan.is_noop:
        s.console.print("Nothing to uninstall.")
        s.print_uninstall_kept(plan, dry_run=dry_run)
        raise typer.Exit(EXIT_OK)

    if dry_run:
        s.print_uninstall_kept(plan, dry_run=True)
        s.console.print("Preview finished: no changes were applied.")
        raise typer.Exit(EXIT_OK)

    # Dry-run exits above; nothing else was going to change, but refuse before any
    # machine-wide step in a redirected environment.
    _refuse_ephemeral_environment(platform, plan, config, allow_ephemeral_trust)

    interactive = s._interactive() and not yes
    if not interactive and not yes:
        s.err_console.print("Non-interactive environment without --yes; refusing to uninstall.")
        raise typer.Exit(EXIT_DECLINED)

    if interactive:
        # Ask about the two optional destructive parts one by one: skip when given on the
        # command line, ask when not -- so users need not memorize two rarely used flags
        # just to uninstall.
        chosen_purge = purge
        chosen_remove_ca = remove_ca
        if not purge:
            chosen_purge = s.typer.confirm(
                "Also delete the Caddy storage (CA and certificates), the migration backups, "
                "and the downloaded caddy binary? (irreversible)",
                default=False,
            )
        if not remove_ca and plan.ca_kept:
            chosen_remove_ca = s.typer.confirm(
                "Remove the CA from the system trust store? "
                "(it existed before this tool took over, so your sites may still rely on it)",
                default=False,
            )
        if chosen_purge != purge or chosen_remove_ca != remove_ca:
            plan = _plan(chosen_purge, chosen_remove_ca)
            s.console.print("")
            s.render_uninstall_plan(plan, dry_run=False)
        if not s.typer.confirm("About to run the uninstall steps above. Continue?", default=False):
            s.console.print("Cancelled: nothing was changed (no changes were applied).")
            raise typer.Exit(EXIT_DECLINED)

    results = s.apply_uninstall_plan(plan)
    ok = s.print_uninstall_results(results)
    s.print_uninstall_kept(plan)
    if not ok:
        raise typer.Exit(EXIT_FAIL)
    s.console.print("Uninstall complete.")
    raise typer.Exit(EXIT_OK)
