"""`/command_wait_guarded`: a command reaches only the board the caller names.

The URL names a COM port, not a board.  The same COM number can come back
attached to another board (re-enumeration, a swapped base), and two boards of one
family share a profile name, so a client-side ``/status`` check followed by a
write always leaves a window.  These tests run the real SerialManager over a fake
pyserial port and pin the three things the endpoint promises:

* the board is looked up again at every (re)open, so ``/status`` and the guard
  follow a different board on the same port;
* the board check and the write are one step: mismatch / unidentified -> 409 and
  nothing written, UART down -> 503;
* a reply only counts if it arrived on the connection the command went out on.
"""

from __future__ import annotations

import queue
import threading
import time

from fastapi.testclient import TestClient

from .. import serial_bridge
from ..api import create_app
from ..serial_bridge import SerialManager

S184 = "020085205AUR000184"
S181 = "020085205AUR000181"


class MemoryLog:
    current_path = "memory.log"

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_line(self, line: str) -> None:
        self.lines.append(line)

    def close(self) -> None:
        pass


class Bench:
    """What is plugged into the fake COM port, and what each open returns."""

    def __init__(self) -> None:
        self.board_serial: str | None = S184   # what debugger_next_to reports now
        self.open_ok = True
        self.ports: list["FakeSerial"] = []
        self.written: list[tuple[int, bytes]] = []   # (index of the open, bytes)
        self.reply = b"\r\nOK\r\n"
        self.reply_on_next_open: bytes | None = None
        self.drop_after_write = False

    def current(self) -> "FakeSerial":
        return self.ports[-1]


class FakeSerial:
    def __init__(self, bench: Bench, **_kw) -> None:
        if not bench.open_ok:
            raise OSError("could not open port")
        self.bench = bench
        self.index = len(bench.ports)
        self.rx: queue.Queue = queue.Queue()
        self.dead = False
        self.dtr = True
        self.rts = True
        bench.ports.append(self)
        if bench.reply_on_next_open is not None:
            # The first thing the reopened port delivers: a reply that is NOT the
            # answer to anything written on this connection.
            self.rx.put(bench.reply_on_next_open)
            bench.reply_on_next_open = None

    @property
    def in_waiting(self) -> int:
        return 0

    def read(self, n: int) -> bytes:
        if self.dead:
            raise OSError("device disconnected")
        try:
            data = self.rx.get(timeout=0.05)
        except queue.Empty:
            return b""
        if data is None:
            self.dead = True
            raise OSError("device disconnected")
        return data

    def write(self, data: bytes) -> None:
        self.bench.written.append((self.index, bytes(data)))
        if self.bench.drop_after_write:
            self.rx.put(None)              # this connection dies before answering
        else:
            self.rx.put(self.bench.reply)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.dead = True


def make(monkeypatch, bench: Bench) -> SerialManager:
    monkeypatch.setattr(serial_bridge.serial, "Serial", lambda **kw: FakeSerial(bench, **kw))
    monkeypatch.setattr(
        serial_bridge, "debugger_next_to",
        lambda port: ({"tool": "PKOB4", "serial": bench.board_serial} if bench.board_serial else None))
    return SerialManager(port="COM249", baud=230400, log_writer=MemoryLog(), reconnect_interval=0.05)


def wait_for(pred, timeout: float = 3.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def guarded(client, serial: str, timeout: float = 1.0):
    return client.post("/command_wait_guarded",
                       json={"cmd": "?v", "contains": "OK", "timeout": timeout, "expected_board_serial": serial})


def test_right_board_is_sent_and_matched(monkeypatch):
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        res = guarded(client, S184)
    assert res.status_code == 200, res.text
    assert res.json()["matched"] is True
    assert [w for _, w in bench.written] == [b"?v\r\n"]


def test_other_or_unidentified_board_is_409_and_nothing_written(monkeypatch):
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        other = guarded(client, S181)
        bench.board_serial = None
        bench.current().rx.put(None)       # reconnect: the new connection has no board
        assert wait_for(lambda: len(bench.ports) == 2 and mgr.connected)
        unknown = guarded(client, S184)
    assert other.status_code == 409 and "NOT sent" in other.text
    assert unknown.status_code == 409 and "could not be identified" in unknown.text
    assert bench.written == []


def test_uart_down_is_503_and_nothing_written(monkeypatch):
    bench = Bench()
    bench.open_ok = False
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        res = guarded(client, S184)
    assert res.status_code == 503
    assert bench.written == []


def test_same_port_reconnected_to_another_board_follows_it(monkeypatch):
    """Review 2026-11-30: /status kept naming the old board after a reconnect."""
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        assert client.get("/status").json()["board"]["serial"] == S184
        bench.board_serial = S181
        bench.current().rx.put(None)       # unplug; the same COM number comes back on 181
        assert wait_for(lambda: len(bench.ports) == 2 and mgr.connected)
        st = client.get("/status").json()
        old = guarded(client, S184)
        new = guarded(client, S181)
    assert st["board"]["serial"] == S181
    assert old.status_code == 409
    assert new.status_code == 200, new.text
    assert [i for i, _ in bench.written] == [1]   # only the 181 command, on the 2nd connection


def test_reply_from_a_reopened_connection_is_not_the_answer(monkeypatch):
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        bench.drop_after_write = True              # written on conn 1, which dies unanswered
        bench.board_serial = S181
        bench.reply_on_next_open = b"\r\nOK\r\n"   # ... and conn 2 (another board) says OK
        res = guarded(client, S184, timeout=2.0)
    assert len(bench.written) == 1
    assert res.status_code == 408, res.text
    assert "reconnected" in res.text


def test_expected_board_serial_is_required(monkeypatch):
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        res = client.post("/command_wait_guarded", json={"cmd": "?v", "contains": "OK", "timeout": 1})
    assert res.status_code == 422
    assert bench.written == []


def test_a_partial_match_never_spans_two_connections(monkeypatch):
    """Review 2026-11-30 (8-3): "RA" from the old connection + "TE" from the new one matched "RATE"."""
    bench = Bench()
    mgr = make(monkeypatch, bench)
    mgr.start()
    try:
        assert wait_for(lambda: mgr.connected)
        handle = mgr.arm_wait("RATE")
        bench.current().rx.put(b"RA")          # the old connection's last bytes ...
        time.sleep(0.2)
        bench.current().rx.put(None)           # ... then it is unplugged
        assert wait_for(lambda: len(bench.ports) == 2 and mgr.connected)
        bench.reply = b"TE\r\n"                # the new connection's reply completes the needle
        conn = mgr.send_expecting_board("?v", S184)
        assert mgr.wait_armed(handle, 1.0) is None
        assert conn == 2

        # the same split inside ONE connection still matches, and is attributed to it
        handle = mgr.arm_wait("RATE")
        bench.reply = b"RA"
        conn = mgr.send_expecting_board("?v", S184)
        bench.current().rx.put(b"TE\r\n")
        assert mgr.wait_armed(handle, 1.0) is not None
        assert mgr.matched_on_connection(handle, conn)
    finally:
        mgr.stop()


def test_connection_id_ties_a_reply_to_later_log_lines(monkeypatch):
    """Review 2026-11-30 (9-1): a rate set on 184, then 181 plugged in during the settle window,
    and 181's telemetry was read from /log as 184's.  The id lets the client see the change."""
    bench = Bench()
    mgr = make(monkeypatch, bench)
    with TestClient(create_app(mgr)) as client:
        assert wait_for(lambda: mgr.connected)
        res = guarded(client, S184)
        assert res.status_code == 200, res.text
        conn = res.json()["connection"]
        assert client.get("/status").json()["connection"] == conn == 1
        bench.board_serial = S181
        bench.current().rx.put(None)       # 181 comes back on the same COM number
        assert wait_for(lambda: len(bench.ports) == 2 and mgr.connected)
        st = client.get("/status").json()
    assert st["connection"] == conn + 1
    assert st["board"]["serial"] == S181


def test_a_restarted_monitor_reports_a_new_instance(monkeypatch):
    """Review 2026-11-30 (10-1): two monitor processes on one board both report connection=1;
    run_sweep switched to the new one mid-cell and kept the cell.  The instance tells them apart."""
    seen = []
    for _ in range(2):
        bench = Bench()
        mgr = make(monkeypatch, bench)
        with TestClient(create_app(mgr)) as client:
            assert wait_for(lambda: mgr.connected)
            res = guarded(client, S184)
            st = client.get("/status").json()
        assert res.status_code == 200, res.text
        assert res.json()["instance"] == st["instance"] and res.json()["connection"] == st["connection"] == 1
        seen.append(st["instance"])
    assert seen[0] and seen[1] and seen[0] != seen[1]
