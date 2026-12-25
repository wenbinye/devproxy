"""portowner: who is holding a TCP port (best effort, never raises)."""

import os
import socket

import pytest

from devproxy.gateway.portowner import _listening_inodes
from devproxy.gateway.portowner import descendants
from devproxy.gateway.portowner import port_owner
from devproxy.gateway.portowner import port_owners
from devproxy.gateway.portowner import process_parents
from devproxy.gateway.portowner import truncate_command


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_descendants_includes_the_roots_and_everything_below():
    """An app started as `sh -c "... uvicorn ..."` listens from a grandchild,
    so "is this port mine?" is a subtree question."""
    parents = {10: 1, 11: 1, 20: 10, 30: 2}
    assert descendants({10}, parents) == {10, 20}
    assert descendants({1}, parents) == {1, 10, 11, 20}


def test_descendants_of_an_unknown_pid_is_just_itself():
    assert descendants({999}, {10: 1}) == {999}


def test_descendants_handles_a_cycle_without_looping():
    """A pid whose parent is itself (or a cycle in the table) must not hang."""
    assert descendants({1}, {1: 1}) == {1}
    assert descendants({1}, {1: 2, 2: 1}) == {1, 2}


def test_truncate_command_caps_the_length_and_marks_the_cut():
    assert truncate_command("short") == "short"
    long = "x" * 500
    out = truncate_command(long)
    assert len(out) == 80
    assert out.endswith("…")


def test_truncate_command_collapses_whitespace():
    """argv read from /proc can contain newlines -- the result must stay one line."""
    assert truncate_command("a\nb  c") == "a b c"


def test_listening_inodes_reads_the_socket_table(tmp_path, monkeypatch):
    """The hex port in local_address is big-endian hex, so it compares
    directly against the port number."""
    table = tmp_path / "tcp"
    table.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:A457 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 25751055 1 0000\n"
        "   1: 0100007F:B1F4 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 25751056 1 0000\n"
        "   2: 0100007F:B1F4 0100007F:B1F4 01 00000000:00000000 00:00000000 00000000  1000        0 25751057 1 0000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "devproxy.gateway.portowner._SOCKET_TABLES", (str(table), str(tmp_path / "absent"))
    )
    inodes = _listening_inodes({0xA457})
    assert inodes == {"25751055": 0xA457}


def test_listening_inodes_ignores_non_listen_sockets(tmp_path, monkeypatch):
    """State 01 is ESTABLISHED -- a connection, not a listener."""
    table = tmp_path / "tcp"
    table.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   2: 0100007F:B1F4 0100007F:B1F4 01 00000000:00000000 00:00000000 00000000  1000        0 25751057 1 0000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "devproxy.gateway.portowner._SOCKET_TABLES", (str(table), str(tmp_path / "absent"))
    )
    assert _listening_inodes({0xB1F4}) == {}


def test_port_owner_returns_none_for_a_free_port():
    """A port nobody listens on has no holder -- and the probe must not
    raise (a closed port is the normal case, not an error)."""
    assert port_owner(_free_port()) is None


def test_port_owners_of_nothing_is_empty():
    assert port_owners([]) == {}


def test_port_owner_finds_this_process():
    """The test process itself listens on the socket it opened -- the
    /proc walk must find its own pid."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        owner = port_owner(port)
    finally:
        sock.close()
    if owner is None:
        pytest.skip("this platform cannot map a socket to a pid")
    assert owner.pid == os.getpid()
    assert "pytest" in owner.command or "python" in owner.command


def test_process_parents_reads_the_current_process():
    """The table must contain this process and its parent."""
    parents = process_parents()
    me = os.getpid()
    if not parents:
        pytest.skip("this platform cannot list the process tree")
    assert me in parents
    assert parents[me] == os.getppid()
