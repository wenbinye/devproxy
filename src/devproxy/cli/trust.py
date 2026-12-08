from __future__ import annotations

from pathlib import Path

import typer
from rich.markup import escape

from devproxy.cli import _shared as s
from devproxy.cli import app
from devproxy.cli._shared import EXIT_DECLINED
from devproxy.cli._shared import EXIT_OK
from devproxy.cli._shared import EXIT_SUDO
from devproxy.components.certs import ORCA_LAUNCHER
from devproxy.components.certs import ORCA_SYSTEM_TRUST_FLAG
from devproxy.components.certs import OrcaLauncherState


def _print_firefox_note(comp) -> None:
    """Remind the user that Firefox needs the CA trusted separately."""
    note = s.component_note(comp, "firefox_note")
    if note:
        s.console.print(f"[yellow]⚠ {escape(note)}[/yellow]")


def _print_orca_unreadable(launcher) -> None:
    """The launcher is there but cannot be read -- same advice for both probes."""
    s.err_console.print(
        f"The Orca desktop launcher ({launcher}) exists but cannot be read; "
        "nothing was patched. Check its permissions, or add "
        f"{ORCA_SYSTEM_TRUST_FLAG} to its exec line by hand and restart it."
    )


def _print_orca_write_failure(launcher, cause: str) -> None:
    """Read or write failed mid-patch: report it readably; the original is intact."""
    s.err_console.print(
        f"The Orca desktop launcher ({launcher}) could not be patched: {escape(cause)}. "
        "The launcher was left unchanged. Check its permissions, or add "
        f"{ORCA_SYSTEM_TRUST_FLAG} to its exec line by hand and restart it."
    )


def _patch_orca(comp) -> None:
    """Patch the Orca launcher, printing a distinct message per inspected state.

    The state is probed *before* patching so "the script is missing" and "the
    script changed shape (a new desktop release)" get their own explanations --
    a shared "nothing to do" would leave the user unable to tell which happened,
    and the second case needs a manual fix the hint names explicitly.
    """
    state = comp.orca_launcher_state()
    launcher = ORCA_LAUNCHER.expanduser()
    if state is OrcaLauncherState.MISSING:
        s.console.print(
            f"The Orca desktop launcher was not found ({launcher}); nothing to patch. "
            "If Orca is installed elsewhere, add "
            f"{ORCA_SYSTEM_TRUST_FLAG} to its exec line by hand and restart it."
        )
        return
    if state is OrcaLauncherState.UNRECOGNIZED:
        s.err_console.print(
            f"The Orca desktop launcher exists ({launcher}) but its exec line does not "
            "match the expected shape -- the desktop release probably changed the "
            "script. Nothing was patched. Add "
            f"{ORCA_SYSTEM_TRUST_FLAG} to the exec line by hand (it belongs before "
            'the "$@" argument pass-through), then restart the Orca desktop.'
        )
        return
    if state is OrcaLauncherState.UNREADABLE:
        _print_orca_unreadable(launcher)
        return
    try:
        changed, backup = comp.patch_orca_launcher()
    except OSError as e:
        # Read or write failed (permissions, disk full, the file vanished after
        # the probe). The launcher is only replaced after the backup is written
        # in full, so in every one of these cases the original is intact -- say
        # that plainly instead of letting a traceback escape.
        _print_orca_write_failure(launcher, str(e))
        return
    if changed:
        s.console.print(
            f"Patched the Orca desktop launcher (backup: {backup}). "
            f"To revert: cp {backup} {launcher}. "
            "Restart the Orca desktop to apply -- its embedded browser reads "
            "the system trust store after this."
        )
    else:
        s.console.print(
            f"The Orca desktop launcher already passes {ORCA_SYSTEM_TRUST_FLAG}; nothing to do."
        )


def _writes_real_nss(comp, paths) -> bool:
    """Whether this run's NSS DB sits outside the redirected DEVPROXY_*_DIR tree.

    NSS writes are not privileged, so the plan-based "needs sudo" signal never sees
    them -- but `~/.pki/nssdb` is a real machine location all the same. Only an NSS
    DB injected inside the redirected tree (tests, custom setups) is safe to write
    from a sandbox run.
    """
    nss = getattr(comp, "nss_dir", None)
    if nss is None:
        return False
    nss = Path(nss).expanduser().resolve()
    redirected = [Path(p).resolve() for p in (paths.config_dir, paths.state_dir, paths.data_dir)]
    return not any(nss.is_relative_to(tree) for tree in redirected)


@app.command()
def trust(
    yes: bool = typer.Option(False, "--yes", help="Non-interactive mode; do not ask"),
    allow_ephemeral_trust: bool = typer.Option(
        False,
        "--allow-ephemeral-trust",
        help="Allow installing the CA even in a redirected (DEVPROXY_*_DIR) environment",
    ),
    orca: bool = typer.Option(
        False,
        "--orca",
        help="Also patch the Orca desktop launcher (its Electron browser ignores system and NSS CAs)",
    ),
) -> None:
    """Install the CA root certificate into the system trust store and the NSS DB."""
    paths, config, _, _ = s.build_context()
    comp = s.CertComponent(s._platform(), paths, config)
    actions = comp.plan()
    if s.ephemeral_environment(config) and not allow_ephemeral_trust:
        # A redirected storage means a one-off CA: a fresh Caddy storage mints a new
        # root serial, and installing it into the machine-wide trust stores leaves
        # one garbage CA behind per sandbox. NSS writes are not privileged, so the
        # plan alone does not reveal them -- the DB's location decides. The Orca
        # launcher is equally outside the redirection. All of it is refused before
        # anything is written; the flag is the explicit escape hatch.
        writes_real_nss = _writes_real_nss(comp, paths)
        machine_wide = bool(actions) and (any(a.privileged for a in actions) or writes_real_nss)
        orca_would_write = orca and (comp.orca_launcher_state() is OrcaLauncherState.PATCHABLE)
        if machine_wide:
            nss_note = (
                f" (including the NSS DB at {comp.nss_dir}, which is outside the redirected tree)"
                if writes_real_nss
                else ""
            )
            s.err_console.print(
                "This is an ephemeral devproxy environment (the DEVPROXY_*_DIR env vars "
                "redirect the storage into a temporary tree); its CA is one-off, and "
                "installing it would leave a garbage CA in the machine's trust store"
                + nss_note
                + ". Refusing. Pass --allow-ephemeral-trust if you really mean it."
            )
            raise typer.Exit(EXIT_DECLINED)
        if orca_would_write:
            s.err_console.print(
                "This is an ephemeral devproxy environment (the DEVPROXY_*_DIR env vars "
                "redirect the storage into a temporary tree), but the Orca desktop "
                f"launcher ({ORCA_LAUNCHER.expanduser()}) is NOT redirected -- patching "
                "it would permanently rewrite the real launcher. Refusing. Pass "
                "--allow-ephemeral-trust if you really mean it."
            )
            raise typer.Exit(EXIT_DECLINED)
    if orca:
        # Only reached when the environment is not ephemeral (or the flag opted in):
        # the patch writes the real launcher, so it must not run before the guard.
        _patch_orca(comp)
    if not actions:
        if not comp.ca_path.exists():
            s.console.print(
                "No CA root certificate yet (Caddy creates it when the first route is "
                "registered); nothing to do."
            )
        else:
            s.console.print("The CA root certificate is already trusted; nothing to do.")
        # Even when it is already trusted, Firefox alone may still reject it -- remind anyway
        _print_firefox_note(comp)
        raise typer.Exit(EXIT_OK)
    # Always go through _shared._interactive() so patching it in tests covers every command
    if any(a.privileged for a in actions) and not yes and not s._interactive():
        s.err_console.print(
            "Non-interactive environment without --yes; refusing to run steps that need elevation."
        )
        raise typer.Exit(EXIT_SUDO)
    try:
        comp.apply(actions)
    except PermissionError as e:
        s.err_console.print(f"devproxy: {escape(str(e))}")
        raise typer.Exit(EXIT_SUDO) from e
    except RuntimeError as e:
        # The component's documented contract is PermissionError / RuntimeError only;
        # anything else is a bug in this program and must not be dressed up as an ops error
        s.fail(str(e))
    # Cleanup-only runs must not say "installed" -- that is a different thing, and the
    # user would think the CA had been reinstalled
    commands = {a.command[0] for a in actions if a.command}
    if commands <= {"remove-stale-nss-ca"}:
        s.console.print(
            "Removed the stale CA root certificate from the NSS DB "
            "(Chrome picks it up only after a full restart)"
        )
    else:
        s.console.print(
            "Installed the CA root certificate (Chrome picks it up only after a full restart)"
        )
    # Firefox keeps its own certificate store -- trusting it in the system store and the
    # NSS DB has **no effect** on it. Only mention this on machines that have Firefox, so
    # people without it get no noise.
    _print_firefox_note(comp)
