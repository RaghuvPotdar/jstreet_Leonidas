# SPDX-License-Identifier: Apache-2.0
"""Self-test of chtb.HostLink without the chip RTL (pytest, not cocotb).

A small chip-side generator puts out the pin waveform of docs/channels.md section 5:
transfer i (1..L) on uo[3:0] at P_i = M + 1 + (i-1)R, uio[7] toggles at P_i + R/2.
Expected values come from sections 5, 6 and 10, not from the model.
"""

import pytest

from chtb import HostLink

W = 256  # section 10 default


class Chip:
    def __init__(self):
        self.nib_at, self.tog_at = {}, set()

    def send(self, m, nibs, r, miss=()):
        """Returns T, the last toggle edge (section 5)."""
        for i, v in enumerate(nibs):
            p = m + 1 + i * r
            self.nib_at[p] = v
            if i not in miss:
                self.tog_at.add(p + r // 2)
        return p + r // 2

    def run(self, host, n, cmds=None, base=0):
        """Rows 0..n-1. cmds: {edge: f(host)} applied before row e. Returns the uio[6] levels.
        The host sees row e as base + e (a cocotb start at mon.e > 0)."""
        nib = tog = 0
        pin = []
        for e in range(n):
            if cmds and e in cmds:
                cmds[e](host)
            nib = self.nib_at.get(e, nib)
            tog ^= e in self.tog_at
            pin.append(host.step(base + e, tog, nib))
        return pin


def enc(ch, loss, seq, data):
    c = len(data)
    return [loss << 3 | ch, seq << 3 | c >> 4, c & 15] + [x for b in data for x in (b & 15, b >> 4)]


def rises(pin):
    return [e for e in range(1, len(pin)) if pin[e] and not pin[e - 1]]


def high_rows(pin, e0):
    n = 0
    while pin[e0 + n]:
        n += 1
    return n


@pytest.mark.parametrize("r", [4, 8, 32])
@pytest.mark.parametrize("late", [0, 1])
def test_framing_check1(r, late):
    k = late * (r // 2 - 1)  # same clock, or the last clock of the hold time
    m, d = 10, max(6, k)
    host = HostLink(r, k=k, ack_delay=d)
    chip = Chip()
    t = chip.send(m, [0b0001, 0b0000, 0b0001, 0b0001, 0b0100], r)  # check 1: 0x41 on ch1, seq 0
    pin = chip.run(host, t + 40)
    p = [m + 1 + i * r for i in range(5)]
    assert t == m + 1 + 4 * r + r // 2
    if r == 4:
        assert p == [m + 1, m + 5, m + 9, m + 13, m + 17] and t == m + 19
    assert host.xfers == [(pi + r // 2, pi + r // 2 + k, v) for pi, v in zip(p, [1, 0, 1, 1, 4])]
    assert host.nib_changes == [p[0], p[1], p[2], p[4]]  # P4 repeats 0001: no visible change
    [msg] = host.msgs
    assert (msg["status"], msg["ch"], msg["loss"], msg["seq"], msg["bytes"]) == ("taken", 1, 0, 0, b"\x41")
    assert rises(pin) == [t + d] and high_rows(pin, t + d) == 4
    if r == 4 and k == 0:
        assert t + d == m + 25  # check 2: rise at e0 = M+25, so K = e0 + 3 = M+28


@pytest.mark.parametrize("r", [4, 8, 32])
def test_units_n12_n16(r):
    host = HostLink(r)
    chip = Chip()
    t1 = chip.send(5, [0b1011, 0b0000, 0b0010, 0xC, 0xB, 0xA, 0x0], r)  # check 15: N=12, 0xABC, ch3 loss 1
    u16 = [(0x5A3C + i * 0x0102) & 0xFFFF for i in range(17)]
    b16 = b"".join(x.to_bytes(2, "little") for x in u16)
    t2 = chip.send(t1 + 20, enc(5, 0, 1, b16[:32]), r)  # 16 units of 2 bytes
    t3 = chip.send(t2 + 20, enc(6, 1, 0, b16[32:]), r)
    chip.run(host, t3 + 20)
    m1, m2, m3 = host.taken()
    assert (m1["ch"], m1["loss"], m1["seq"], m1["count"]) == (3, 1, 0, 2)
    assert HostLink.units(m1, 12) == [0xABC]
    assert (m2["ch"], m2["loss"], m2["seq"], m2["count"]) == (5, 0, 1, 32)
    assert (m3["ch"], m3["loss"], m3["seq"], m3["count"]) == (6, 1, 0, 2)
    assert HostLink.units(m2, 16) + HostLink.units(m3, 16) == u16
    with pytest.raises(AssertionError):
        HostLink.units(m3, 17)  # units are 1..16 bits
    with pytest.raises(AssertionError):
        HostLink.units(dict(bytes=b"\xbc\x1a"), 12)  # upper bits of the last byte must be 0


def test_count_32_and_header_checks():
    host, chip = HostLink(4), Chip()
    data = bytes(range(0x81, 0xA1))
    chip.run(host, chip.send(3, enc(7, 0, 0, data), 4) + 10)
    [m] = host.taken()
    assert m["count"] == 32 and m["bytes"] == data and m["ch"] == 7
    for bad in ([0, 0b0100, 0], [0, 0b0010, 1]):  # bit 2 of transfer 2 set; count 33
        chip = Chip()
        with pytest.raises(AssertionError):
            chip.run(HostLink(4), chip.send(3, bad, 4) + 5)


def test_seq_drop_still_acks():
    host, chip = HostLink(4, ack_delay=2), Chip()
    ts, m = [], 4
    for seq, b in ((0, 0x11), (0, 0x22), (1, 0x33), (1, 0x44), (0, 0x55)):
        ts.append(chip.send(m, enc(2, 0, seq, [b]), 4))
        m = ts[-1] + 2 + 4 + 3  # earliest start: row M - 3 is the first low row after the ACK (5, Start)
    pin = chip.run(host, m + 20)
    assert [x["status"] for x in host.msgs] == ["taken", "dup", "taken", "dup", "taken"]
    assert [x["bytes"] for x in host.taken()] == [b"\x11", b"\x33", b"\x55"]
    assert rises(pin) == [t + 2 for t in ts]


def test_silence_drop():
    host, chip = HostLink(4), Chip()
    nibs = enc(1, 0, 0, [0x9C, 0x3E])
    t = chip.send(10, nibs[:5], 4)  # partial: the chip-side stub stops after 5 transfers
    t2 = chip.send(t + 64 + 2, nibs, 4)
    pin = chip.run(host, t2 + 20)
    assert [(x["status"], x["at"], len(x["xfers"])) for x in host.msgs[:1]] == [("silence", t + 64, 5)]
    assert host.msgs[1]["status"] == "taken" and host.msgs[1]["bytes"] == b"\x9c\x3e"
    assert rises(pin) == [t2]


def test_silence_limit_configurable():
    host, chip = HostLink(8, s_h=20), Chip()
    t = chip.send(10, [1, 0], 8)
    chip.run(host, t + 30)
    assert [(x["status"], x["at"]) for x in host.msgs] == [("silence", t + 20)]


def test_busy_raw_check4():
    """Check 4: pin high from M+10 to M+40 (forced), R = 4. Message not taken, no ACK."""
    m, host, chip = 10, HostLink(4), Chip()
    nibs = [1, 0, 1, 1, 4]
    t = chip.send(m, nibs, 4)
    # s1 = 0 first at e0 + 2 = M+42 (lowered at e0 = M+40); resend at the edge after: M+43
    t2 = chip.send(m + 43, nibs, 4)
    pin = chip.run(host, t2 + 20, {m + 10: HostLink.busy, m + 40: lambda h: h.release(rule=False)})
    assert pin[m + 9] == 0 and all(pin[m + 10:m + 40]) and pin[m + 40] == 0
    assert [x["status"] for x in host.msgs] == ["busy", "taken"] and host.msgs[0]["at"] == t
    assert rises(pin) == [m + 10, t2]


@pytest.mark.parametrize("r", [4, 32])
def test_busy_rule_r32(r):
    """6.4 host rule: busy in the middle, release asked before T. Stay high to T + S_h, then low."""
    m, host, chip = 10, HostLink(r), Chip()
    nibs = enc(4, 0, 0, [0xD7])
    t = chip.send(m, nibs, r)
    lower = t + 64
    t2 = chip.send(lower + 3, nibs, r)  # first s1 = 0 sample at lower + 2, resend at the edge after
    pin = chip.run(host, t2 + 20, {m + 2 * r: HostLink.busy, m + 3 * r: HostLink.release})
    assert all(pin[m + 2 * r:lower]) and pin[lower] == 0 and pin[m + 2 * r - 1] == 0
    assert [x["status"] for x in host.msgs] == ["busy", "taken"]
    assert host.msgs[1]["xfers"][0][0] == lower + 3 + 1 + r // 2  # framed from transfer 1
    assert rises(pin) == [m + 2 * r, t2]


def test_busy_rule_resets_partial():
    """Busy then rule release while the chip stub stops mid message: the partial is dropped at
    the lowering edge, and the next header is not taken as data."""
    host, chip = HostLink(8, s_h=40), Chip()
    t = chip.send(10, enc(1, 0, 0, [0xAA, 0xBB])[:4], 8)
    t2 = chip.send(t + 40 + 3, enc(1, 0, 0, [0xAA, 0xBB]), 8)
    pin = chip.run(host, t2 + 20, {12: HostLink.busy, 14: HostLink.release})
    assert [(x["status"], x["at"]) for x in host.msgs] == [("busy", t + 40), ("taken", t2)]
    assert pin[t + 39] == 1 and pin[t + 40] == 0


def test_ack_pulse_timing():
    host, chip = HostLink(4, ack_delay=3, ack_high=6, ack_low=5), Chip()
    t1 = chip.send(2, enc(0, 0, 0, [0x12]), 4)
    t2 = chip.send(t1 + 3 + 6 + 3, enc(1, 0, 1, [0x34]), 4)  # earliest start after the pulse
    pin = chip.run(host, t2 + 20)
    assert rises(pin) == [t1 + 3, t2 + 3]
    assert [high_rows(pin, e) for e in rises(pin)] == [6, 6]
    for r, bad in ((4, dict(ack_high=3)), (4, dict(ack_low=3)), (4, dict(k=1, ack_delay=0)),
                   (4, dict(k=2, ack_delay=2)), (32, dict(k=16, ack_delay=16)), (5, {}), (0, {})):
        with pytest.raises(AssertionError):
            HostLink(r, **bad)


def test_resend_after_missed_toggle():
    """Toggle 4 of 5 missing: partial, silence drop, no ACK. Chip timeout: resend at O + W + 1."""
    r, host, chip = 8, HostLink(8), Chip()
    nibs = enc(6, 0, 1, [0xE5])
    t = chip.send(10, nibs, r, miss={3})
    t2 = chip.send(t + 1 + W + 1, nibs, r)
    pin = chip.run(host, t2 + 20)
    assert [x["status"] for x in host.msgs] == ["silence", "taken"]
    assert host.msgs[0]["at"] == t + 64 and len(host.msgs[0]["xfers"]) == 4
    assert host.msgs[1]["bytes"] == b"\xe5" and rises(pin) == [t2]


@pytest.mark.parametrize("k", [0, 1])
def test_busy_edge_at_t(k):
    """F1: busy driven at row T is an ACK (K = T + 3), the message is taken. At row T - 1: busy."""
    for at, want in ((0, "taken"), (-1, "busy")):
        host, chip = HostLink(4, k=k, ack_delay=k), Chip()
        t = chip.send(10, enc(3, 0, 0, [0x6B]), 4)
        pin = chip.run(host, t + 20, {t + at: HostLink.busy})
        assert host.msgs[0]["status"] == want and rises(pin) == [t + at]
        assert host.acks == ([t] if want == "taken" else [])


def test_busy_edge_at_m_minus_2():
    """Row M - 2 is the first row the chip sees in its busy window (s1 after edge M)."""
    m, host, chip = 10, HostLink(4), Chip()
    t = chip.send(m, enc(3, 0, 0, [0x6B]), 4)
    chip.run(host, t + 20, {m - 2: HostLink.busy, m - 1: lambda h: h.release(rule=False)})
    assert host.msgs[0]["status"] == "busy" and host.acks == []


def test_raw_release_before_t():
    """F2: forced busy lowered after M and before T: not taken, no ACK into the resend window."""
    m, host, chip = 10, HostLink(4), Chip()
    nibs = enc(2, 0, 0, [0xC3])
    t = chip.send(m, nibs, 4)
    t2 = chip.send(t + 3, nibs, 4)
    pin = chip.run(host, t2 + 20, {m + 2: HostLink.busy, m + 10: lambda h: h.release(rule=False)})
    assert [x["status"] for x in host.msgs] == ["busy", "taken"]
    assert rises(pin) == [m + 2, t2] and host.acks == [t2]


@pytest.mark.parametrize("low", [4, 20])
def test_ack_low_gap(low):
    """F3: back to back at the earliest legal start, ack_delay 0. Low gap between pulses >= ack_low."""
    host, chip = HostLink(4, ack_low=low), Chip()
    t1 = chip.send(10, enc(1, 0, 0, [0x5D]), 4)
    t2 = chip.send(t1 + 4 + 3, enc(2, 1, 1, []), 4)  # count 0, loss 1
    pin = chip.run(host, t2 + 40)
    r1, r2 = rises(pin)
    assert r1 == t1 and r2 == max(t2, t1 + 4 + low) and r2 - (r1 + 4) >= low


@pytest.mark.parametrize("base", [0, 100])
def test_first_row_not_zero(base):
    """F6: the host model starts at any row. Busy at M+2: busy. Then a taken resend."""
    m, host, chip = 10, HostLink(4), Chip()
    nibs = enc(1, 0, 0, [0x7E])
    t = chip.send(m, nibs, 4)
    t2 = chip.send(t + 3, nibs, 4)
    pin = chip.run(host, t2 + 20, {m + 2: HostLink.busy, m + 6: lambda h: h.release(rule=False)}, base)
    assert [x["status"] for x in host.msgs] == ["busy", "taken"]
    assert rises(pin) == [m + 2, t2] and host.acks == [base + t2]


def test_busy_at_t_with_ack_delay():
    """F7: k = 0, ack_delay 3, busy raised at row T: the ACK rise is row T, not T + 3."""
    host, chip = HostLink(4, ack_delay=3), Chip()
    t = chip.send(10, enc(5, 0, 0, [0x2F]), 4)
    pin = chip.run(host, t + 20, {t: HostLink.busy})
    assert host.msgs[0]["status"] == "taken" and host.msgs[0]["ack"] == t and host.acks == [t]
    assert rises(pin) == [t]
