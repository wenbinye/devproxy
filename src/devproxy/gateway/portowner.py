"""Find which processes hold TCP ports (best effort; never raises).

"Port N is already in use" used to send the user hunting with `ss`: the
holder's pid and command line are one lookup away, but devproxy never made
it. This module answers that question for `ls` and the up-time port check.

The answer lives in OS-specific places: Linux answers from /proc alone
(socket tables + fd links + cmdline, no external tools); macOS has no /proc,
so it falls back to `lsof`, which macOS ships by default. Every lookup
degrades to "unknown" instead of failing -- the holder detail is
diagnostics, not a precondition, and a root-owned or unreadable process must
not break `ls` or `up`.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

# argv can be long (and carry tokens); everything printed goes through the
# same cap so a table cell or an error message stays one line.
_CMDLINE_LIMIT = 80

# /proc/net/tcp state column: 0A == TCP_LISTEN
_LISTEN_STATE = "0A"

# The kernel's socket tables, v4 and v6 (overridable for tests)
_SOCKET_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")


@dataclass(frozen=True)
class PortOwner:
    """A process found listening on a TCP port."""

    pid: int
    # Full command line, truncated for display. Empty when unreadable -- the
    # pid alone is still worth showing.
    command: str


def port_owner(port: int) -> PortOwner | None:
    """The process listening on the TCP port; None when it cannot be told."""
    return port_owners([port]).get(port)


def port_owners(ports: Iterable[int]) -> dict[int, PortOwner]:
    """Map every port that has a discoverable holder to that holder.

    One /proc pass covers all the ports asked for: the socket tables give
    the listening inodes, and a single walk over /proc/*/fd matches the
    inodes to pids. Ports with no holder (nobody listening, or a process
    whose fds are unreadable) are simply absent from the result.
    """
    wanted = {int(p) for p in ports}
    if not wanted:
        return {}
    owners = _owners_from_proc(wanted)
    missing = wanted - set(owners)
    if missing:
        owners.update(_owners_from_lsof(missing))
    return owners


def process_parents() -> dict[int, int]:
    """pid -> ppid for every visible process (best effort; missing entries
    are simply processes the table could not read)."""
    parents: dict[int, int] = {}
    proc = Path("/proc")
    if (proc / "sys").exists():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            ppid = _ppid_from_stat(entry)
            if ppid is not None:
                parents[int(entry.name)] = ppid
        if parents:
            return parents
    # No /proc (macOS): one `ps` covers the whole table
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=", "ppid="],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return parents
    for line in out.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parents[int(fields[0])] = int(fields[1])
    return parents


def descendants(roots: set[int], parents: dict[int, int]) -> set[int]:
    """The given pids plus every process below them in the tree.

    An app started as `sh -c "... uvicorn ..."` listens from a grandchild, so
    "is this port held by devproxy's app?" is a subtree question, not a pid
    equality. A process that exits between the scan and the lookup just
    drops out of the tree -- the answer degrades to "not a descendant".
    """
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    found: set[int] = set()
    stack = list(roots)
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        found.add(pid)
        stack.extend(children.get(pid, ()))
    return found


def truncate_command(argv: str) -> str:
    """One display line for an argv: capped, with the cut marked."""
    argv = " ".join(argv.split())
    if len(argv) <= _CMDLINE_LIMIT:
        return argv
    return argv[: _CMDLINE_LIMIT - 1] + "…"


def _owners_from_proc(wanted: set[int]) -> dict[int, PortOwner]:
    """Match listening sockets to pids using /proc only.

    The socket tables give the inode of every LISTEN socket; a walk over
    /proc/<pid>/fd finds the process holding that socket. A process whose
    fds are unreadable (another user's) simply does not show up.
    """
    inode_ports = _listening_inodes(wanted)
    if not inode_ports:
        return {}
    owners: dict[int, PortOwner] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        fd_dir = entry / "fd"
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        for name in names:
            try:
                target = os.readlink(fd_dir / name)
            except OSError:
                continue
            # readlink yields "socket:[12345]" for a socket fd
            if not (target.startswith("socket:[") and target.endswith("]")):
                continue
            port = inode_ports.get(target[8:-1])
            if port is None or port in owners:
                continue
            owners[port] = PortOwner(pid=pid, command=_cmdline(pid))
            break
    return owners


def _listening_inodes(wanted: set[int]) -> dict[str, int]:
    """socket inode -> local port, for LISTEN sockets on the wanted ports.

    The hex port in local_address is plain big-endian hex, so int(x, 16)
    compares directly against the port number.
    """
    inodes: dict[str, int] = {}
    for table in _SOCKET_TABLES:
        try:
            lines = Path(table).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines[1:]:  # first line is the header
            fields = line.split()
            if len(fields) < 10 or fields[3] != _LISTEN_STATE:
                continue
            _, _, port_hex = fields[1].rpartition(":")
            try:
                port = int(port_hex, 16)
            except ValueError:
                continue
            if port in wanted:
                inodes[fields[9]] = port
    return inodes


def _cmdline(pid: int) -> str:
    """The process's argv, NUL-separated in /proc, joined and capped."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    return truncate_command(" ".join(argv))


def _ppid_from_stat(proc_dir: Path) -> int | None:
    """The parent pid from /proc/<pid>/stat. Field 2 (comm) is parenthesized
    and may contain spaces -- split only after the last ')'; after that the
    first field is state (3) and the second is ppid (4)."""
    try:
        stat = (proc_dir / "stat").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = stat.rsplit(")", 1)[1].split()
    if len(fields) < 2 or not fields[1].isdigit():
        return None
    return int(fields[1])


def _owners_from_lsof(wanted: set[int]) -> dict[int, PortOwner]:
    """macOS path: lsof is preinstalled there and answers in one call."""
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    owners: dict[int, PortOwner] = {}
    for line in proc.stdout.splitlines()[1:]:  # first line is the header
        fields = line.split()
        if len(fields) < 2 or not fields[1].isdigit():
            continue
        port = _port_from_lsof_name(fields[-1])
        if port is None or port not in wanted or port in owners:
            continue
        pid = int(fields[1])
        owners[port] = PortOwner(pid=pid, command=_ps_command(pid))
    return owners


def _port_from_lsof_name(name: str) -> int | None:
    """The port out of lsof's NAME column ("127.0.0.1:18180", "*:443")."""
    _, _, port = name.rpartition(":")
    try:
        return int(port)
    except ValueError:
        return None


def _ps_command(pid: int) -> str:
    """The full command line from ps (lsof truncates COMMAND to ~9 chars)."""
    try:
        proc = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return truncate_command(proc.stdout.strip())
