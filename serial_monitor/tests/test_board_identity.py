"""board_identity: the PKOB4 serial next to a UART, and nothing when unsure."""

from __future__ import annotations

from .. import board_identity as bi


class _Port:
    def __init__(self, device, vid, pid, serial_number):
        self.device, self.vid, self.pid, self.serial_number = device, vid, pid, serial_number


def test_debugger_cdc_names_itself(monkeypatch):
    monkeypatch.setattr(
        "serial.tools.list_ports.comports",
        lambda: [_Port("COM22", 0x04D8, 0x810B, "020085204RYN000318")])
    got = bi.debugger_next_to("com22")
    assert got["serial"] == "020085204RYN000318" and got["via"] == "self"


def test_nano_nedbg_cdc_names_itself(monkeypatch):
    # A Curiosity Nano's UART is the CDC of its nEDBG: no hub walk, the kit serial is the answer.
    monkeypatch.setattr(
        "serial.tools.list_ports.comports",
        lambda: [_Port("COM10", 0x03EB, 0x2175, "MC020129402AUR000835")])
    monkeypatch.setattr(bi, "_cfgmgr", lambda: None)  # must not be needed
    got = bi.debugger_next_to("COM10")
    assert got == {"tool": "nedbg", "serial": "MC020129402AUR000835",
                   "usb_id": "USB\\VID_03EB&PID_2175\\MC020129402AUR000835", "via": "self"}


def test_other_atmel_usb_device_is_not_a_debugger(monkeypatch):
    # Same vendor, another product (a Curiosity drag-and-drop boot device): not named.
    monkeypatch.setattr(
        "serial.tools.list_ports.comports", lambda: [_Port("COM11", 0x03EB, 0x2FC0, "6&2CD9E431&0&2")])
    monkeypatch.setattr(bi, "_cfgmgr", lambda: None)
    assert bi.debugger_next_to("COM11") is None


def test_unknown_port_and_no_port_are_none(monkeypatch):
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: [])
    assert bi.debugger_next_to("COM99") is None
    assert bi.debugger_next_to(None) is None


def test_non_usb_port_is_none(monkeypatch):
    monkeypatch.setattr(
        "serial.tools.list_ports.comports", lambda: [_Port("COM230", None, None, None)])
    assert bi.debugger_next_to("COM230") is None


def test_hub_lookup_unavailable_is_none(monkeypatch):
    # The UART bridge is not a debugger; without cfgmgr32 there is no hub to walk.
    monkeypatch.setattr(
        "serial.tools.list_ports.comports",
        lambda: [_Port("COM17", 0x04D8, 0x00DD, "6&2082AB8B&0&2")])
    monkeypatch.setattr(bi, "_cfgmgr", lambda: None)
    assert bi.debugger_next_to("COM17") is None


# --- same-hub walk (2026-12-08 review P1-1): only a PKOB4 may name a *neighbouring* UART.
# A nano's nEDBG is its own UART, so finding one on the same hub as some other bridge says
# nothing about that bridge's board. The fake cfgmgr32 below drives the real hub-walk path.

_BRIDGE = "USB\\VID_04D8&PID_00DD\\6&2082AB8B&0&2"
_PKOB4_A = "USB\\VID_04D8&PID_810B\\020085204RYN000318"
_PKOB4_B = "USB\\VID_04D8&PID_810B\\020085205AUR000184"
_NEDBG = "USB\\VID_03EB&PID_2175\\MC020129402AUR000835"


class _FakeCm:
    """Locate -> node 1, parent of node 1 -> hub 100; the hub's children are 1..n."""

    def CM_Locate_DevNodeW(self, ref, inst, flags):
        ref._obj.value = 1
        return 0

    def CM_Get_Parent(self, ref, node, flags):
        ref._obj.value = 100
        return 0


def _hub(monkeypatch, siblings):
    ids = [_BRIDGE] + list(siblings)
    monkeypatch.setattr(
        "serial.tools.list_ports.comports",
        lambda: [_Port("COM17", 0x04D8, 0x00DD, "6&2082AB8B&0&2")])
    monkeypatch.setattr(bi, "_cfgmgr", lambda: _FakeCm())
    monkeypatch.setattr(bi, "_children", lambda cm, parent: iter(range(1, len(ids) + 1)))
    monkeypatch.setattr(bi, "_device_id", lambda cm, child: ids[child - 1])
    return bi.debugger_next_to("COM17")


def test_bridge_next_to_only_an_nedbg_is_none(monkeypatch):
    assert _hub(monkeypatch, [_NEDBG]) is None


def test_bridge_next_to_one_pkob4_is_that_pkob4(monkeypatch):
    assert _hub(monkeypatch, [_PKOB4_A]) == {
        "tool": "pkob4", "serial": "020085204RYN000318", "usb_id": _PKOB4_A, "via": "same-hub"}


def test_nedbg_on_the_hub_does_not_hide_the_pkob4(monkeypatch):
    got = _hub(monkeypatch, [_NEDBG, _PKOB4_A])
    assert got == {"tool": "pkob4", "serial": "020085204RYN000318", "usb_id": _PKOB4_A, "via": "same-hub"}


def test_two_pkob4_on_one_hub_is_none(monkeypatch):
    assert _hub(monkeypatch, [_PKOB4_A, _PKOB4_B]) is None
