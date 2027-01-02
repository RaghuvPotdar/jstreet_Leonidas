# SPDX-License-Identifier: Apache-2.0
"""Channel tests (docs/channels.md section 9: Channel, Store, Ops, Pads).

Each check names the spec edge it tests. Expected edges and values come from
docs/channels.md section 5, derived from the input drive edges, not from the RTL.
"""

import os
from pathlib import Path

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import Timer

from chtb import (CLR, FLUSH, START, STOP, HostLink, boot, cfg_src, chan, ctl_src, is_ch, rtl, set_ui, set_uio, sig,
                  tick, until_commit)

CS, SCK, MOSI, MISO = 10, 11, 12, 13  # uio2..uio5

GL = os.environ.get("GATES") == "yes"  # same convention as test_rx.py


def store_data(dut, c, ptr):
    """Data of queue entry {c, ptr} from the SRAM models (RTL only). U4: no meta macro."""
    st = dut.DUT.chstore
    a = (c << 5) | ptr
    return int(st.lo.mem[a].value)


def unit_value(bits, msb):
    """Right-justified unit of the bits in receive order (section 2, Unit layout)."""
    n = len(bits)
    return sum(b << (n - 1 - j if msb else j) for j, b in enumerate(bits))


def pattern(n, seed):
    """Non-reset bits: not all equal, differs per seed."""
    x = (0xB5C3_9A6E * (seed + 3)) & 0xFFFF_FFFF
    bits = [(x >> (j % 32)) & 1 for j in range(n)]
    if n > 1 and len(set(bits)) == 1:
        bits[0] ^= 1
    return bits


async def clock_bits(dut, pads, mon, bits, mode, high, low, data_lead=1):
    """Drive SCK/MOSI. Data changes data_lead clocks before each counted edge.

    Returns the input-change edges e0 of the counted edges (S = e0 + 2)."""
    counted = []
    level = (pads.host_val >> (SCK - 8)) & 1
    for b in bits:
        # MODE 01 counts rises, 10 falls, 11 both. Reach the level before the counted edge.
        want_after = {1: 1, 2: 0}.get(mode, 1 - level)
        if level == want_after:  # need an uncounted edge first
            set_uio(pads, SCK, 1 - level)
            level = 1 - level
            await tick(dut, high if level else low)
        set_uio(pads, MOSI, b)
        await tick(dut, data_lead)
        set_uio(pads, SCK, want_after)
        counted.append(mon.e)
        level = want_after
        await tick(dut, high if level else low)
    return counted


def rx_probes(dut, c):
    h = chan(dut, c)
    return {"pv": lambda: sig(h, "pv"), "uv": lambda: sig(h, "uv"), "k": lambda: sig(h, "k"),
            "slot0": lambda: int(h.f.value) & 0xFFFF, "lflag": lambda: sig(h, "lflag")}


def loss_probes(dut, c):
    h = chan(dut, c)
    return {**rx_probes(dut, c), **{n: (lambda n: lambda: sig(h, n))(n) for n in ("lp", "ls", "rq", "run")},
            "sh": lambda: int(h.sh.value)}


async def lp_ack(dut, mon, c, at=None):
    """Stand-in for the U6 link (ACK of a message with loss = 1, 3.3): chans.c_lpclr[c] = 1
    for one clock from row `at` (default now), so lp clears at edge at + 1. Returns that edge."""
    while at is not None and mon.e < at:
        await tick(dut)
    e = mon.e + 1
    async with forced(dut, c_lpclr=1 << c):  # c_lpclr is a net (U4)
        await tick(dut)
    return e


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rx_clock_units(dut):
    """Every MODE, N = 1, 7, 8, 9, 15, 16, MSB and LSB first.

    Section 5: an edge seen at S is counted in (S, S+1); the unit is done at X = S + 1
    (slot 0, uv, pv). Section 3: no contention, so the queue write is at X + 1."""
    c = 3
    for mode in (1, 2, 3):
        for n in (1, 7, 8, 9, 15, 16):
            for msb in (0, 1):
                src = cfg_src(c, MOSI, cpin=SCK, nm1=n - 1, msb=msb, mode=mode) + ctl_src(1 << c, START) + "    HALT\n"
                pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
                await until_commit(dut, mon, is_ch(3))
                bits = pattern(n, mode * 100 + n * 2 + msb)
                e0 = await clock_bits(dut, pads, mon, bits, mode, 2, 2)
                await tick(dut, 6)
                x = e0[-1] + 3
                want = unit_value(bits, msb)
                tag = f"mode={mode} N={n} msb={msb}"
                assert mon.rises("pv") == [x], f"{tag}: pv rise {mon.rises('pv')}, want X = S + 1 = {x}"
                assert mon.rises("uv") == [x], f"{tag}: uv rise {mon.rises('uv')}, want {x}"
                assert mon.rows[x]["slot0"] == want, f"{tag}: slot 0 {mon.rows[x]['slot0']:#x} want {want:#x}"
                assert mon.rows[x]["pv"] and not mon.rows[x + 1]["pv"], f"{tag}: queue write not at X + 1"
                data = store_data(dut, c, 0)
                assert data == want, f"{tag}: entry {data:#x} want {want:#x}"
                mon.stop()
                pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_cfgb_nm1_bit4_reserved(dut):
    """Section 4: CFGB Rp[3:0] = N - 1, Rp[4] (CK) is ignored for RX. Rp = N - 1 + 16 gives the
    same unit as Rp = N - 1: done at X = S + 1 of the N-th edge, same value, LSB and MSB first."""
    for c, n, msb in ((2, 8, 0), (2, 16, 1), (0, 8, 0), (0, 16, 1)):
        src = cfg_src(c, MOSI, cpin=SCK, nm1=0x10 | (n - 1), msb=msb, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        bits = pattern(n, 70 + n)
        e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
        await tick(dut, 6)
        x, want = e0[-1] + 3, unit_value(bits, msb)
        tag = f"ch{c} Rp[4] = 1, N = {n}, msb = {msb}"
        assert mon.rises("pv") == [x], f"{tag}: pv rise {mon.rises('pv')}, want X = {x}"
        assert mon.rows[x]["slot0"] == want, f"{tag}: slot 0 {mon.rows[x]['slot0']:#x} want {want:#x}"
        mon.stop()
        pads.stop()


def tx_probes(dut, c):
    h = chan(dut, c)
    return {"fc": lambda: sig(h, "fc"), "ur": lambda: sig(h, "ur"), "lflag": lambda: sig(h, "lflag"),
            "q": lambda: sig(h, "q")}


def push_src(c, word, nbytes=4, reg="R4"):
    """PUSH the bytes of word into channel c through the staging register."""
    out = ""
    for b in range(nbytes):
        out += f"    LDI  {reg}, {(word >> (8 * b)) & 0xFF}\n    PUSH {c}, {reg}, {b}, {1 if b == nbytes - 1 else 0}\n"
    return out


def send_order(word, n, msb):
    """Bits of a unit in send order (section 2, TX)."""
    return [(word >> (n - 1 - j if msb else j)) & 1 for j in range(n)]


def expect_wave(segments):
    """[(from_edge, level)] -> function edge -> level (None before the first)."""
    def f(e):
        lv = None
        for t, v in segments:
            if e >= t:
                lv = v
        return lv
    return f


def check_wave(mon, pin, want, lo, hi, tag):
    for e in range(lo, hi):
        w = want(e)
        if w is None:
            continue
        got = mon.pad(e, pin), mon.oe(e, pin)
        if got != (w, 1):
            win = range(max(lo, e - 8), min(hi, e + 6))
            raise AssertionError(f"{tag}: edge {e}: pad/oe {got}, want ({w}, 1); edges {list(win)} "
                                 f"got {[mon.pad(x, pin) for x in win]} want {[want(x) for x in win]} "
                                 f"uio_in {[hex(mon.rows[x]['uin']) for x in win]}")


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_clock_launch(dut):
    """TX clock mode (section 5): gate A = S of the CS edge, bit 0 pad at A + 2; each MODE
    edge seen at S puts the next bit on the pad at S + 2; the N-th MODE edge is the load
    point of the next unit (no FB): it peeks the head (bit 0 on the pad, no pop). The first
    MODE edge after it commits the unit: an empty peek sends an idle unit and sets UR at
    that edge (S + 1), not at the load point (D1). CS high releases DPIN at S + 1.
    FB: the load point of each later unit is the opposite edge."""
    c, il = 1, 1
    for fb in (0, 1):
        words = [0xA5, 0x3C]
        src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=il, fb=fb)
               + push_src(c, words[0], 1) + push_src(c, words[1], 1) + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, is_ch(3))
        assert mon.rows[-1]["fc"] == 2, "two entries not in the FIFO"
        assert mon.oe(mon.e, MISO) == 0, "MISO driven while CS is high (no PD)"
        set_uio(pads, CS, 0)
        e_cs = mon.e
        a = e_cs + 2
        await tick(dut, 3)
        seg = [(a + 1, il)]
        bits = send_order(words[0], 8, 1) + send_order(words[1], 8, 1) + [il] * 16
        seg.append((a + 2, bits[0]))
        nxt = 1
        for unit in range(3):
            for j in range(8):
                # rise: MODE edge. Bits 1..7 launch on rises 1..7 of the unit.
                set_uio(pads, SCK, 1)
                e_r = mon.e
                if j < 7:
                    seg.append((e_r + 4, bits[nxt]))
                    nxt += 1
                elif not fb:
                    seg.append((e_r + 4, bits[nxt]))  # rise 8 peeks the next unit
                    nxt += 1
                if unit == 2 and j == 0:
                    load_ur = e_r + 3  # rise 1 of the idle unit commits it: UR at S + 1
                await tick(dut, 3)
                set_uio(pads, SCK, 0)
                e_f = mon.e
                if j == 7 and fb:
                    seg.append((e_f + 4, bits[nxt]))  # FB: fall 8 peeks the next unit
                    nxt += 1
                await tick(dut, 3)
        await tick(dut, 4)
        set_uio(pads, CS, 1)
        e_up = mon.e
        await tick(dut, 6)
        tag = f"fb={fb}"
        check_wave(mon, MISO, expect_wave(seg), a + 1, e_up + 3, tag)
        assert mon.oe(a, MISO) == 0 and mon.oe(a + 1, MISO) == 1, f"{tag}: MISO oe not at A + 1"
        assert mon.oe(e_up + 2, MISO) == 1 and mon.oe(e_up + 3, MISO) == 0, f"{tag}: MISO not released at S + 1"
        assert mon.rises("ur") == [load_ur], f"{tag}: UR at {mon.rises('ur')}, want the commit of the empty peek {load_ur}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_pd(dut):
    """PD (section 5): while the gate is inactive the pad follows the FIFO head bit 0.
    A PUSH with channel edge Q (commit + 1) shows at Q + 2. Empty FIFO: IL. Activation keeps bit 0
    (0x5D: bit 0 = 1, bit 1 = 0): pad 1 at A + 1 and A + 2; the first MODE edge at S puts
    bit 1 on the pad at S + 2."""
    c, il = 2, 0
    src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=0, mode=2, dir=1, il=il, pd=1)
           + ctl_src(1 << c, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + push_src(c, 0x5D, 1)
           + "    LDI  R5, 40\nd2:\n    DJNZ R5, d2\n" + push_src(c, 0x22, 1) + "    HALT\n")
    pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
    await tick(dut, 300)
    p = mon.chq(is_ch(2))
    assert len(p) == 2, f"PUSH commits {p}"
    start = mon.chq(is_ch(3))[0]
    # Owned from start + 1 (PD, gate inactive); value IL until the first push.
    assert mon.oe(start, MISO) == 0 and mon.oe(start + 1, MISO) == 1, "PD ownership not at Q + 1"
    for e in range(start + 1, p[0] + 2):
        assert mon.pad(e, MISO) == il, f"edge {e}: empty FIFO under PD must show IL"
    for e in range(p[0] + 2, mon.e):
        assert mon.pad(e, MISO) == (0x5D & 1), f"edge {e}: head bit 0 not on the pad from P + 2 = {p[0] + 2}"
    # The second push does not change the head. Activation A = S of the CS fall.
    set_uio(pads, CS, 0)
    a = mon.e + 2
    await tick(dut, 6)
    assert [(mon.pad(e, MISO), mon.oe(e, MISO)) for e in (a, a + 1, a + 2)] == [(1, 1)] * 3, \
        f"activation changed bit 0: pad/oe at A..A+2 {[(mon.pad(e, MISO), mon.oe(e, MISO)) for e in (a, a + 1, a + 2)]}"
    set_uio(pads, SCK, 1)                     # MODE 10: the rise is not counted
    await tick(dut, 3)
    set_uio(pads, SCK, 0)
    s_ = mon.e + 2
    await tick(dut, 5)
    assert (mon.pad(s_ + 1, MISO), mon.pad(s_ + 2, MISO)) == (1, 0), \
        f"bit 1 of 0x5D not on the pad at S + 2 = {s_ + 2}: {mon.pad(s_ + 1, MISO)}, {mon.pad(s_ + 2, MISO)}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_tx(dut):
    """Period TX (section 5). SE = 0: bit j on the pad from A+2+B*j; an empty FIFO at the
    load point A+1+B*N sends an idle unit and sets UR. SE = 1: start, N bits, stop, each B;
    a PUSH into idle with channel edge Q (commit + 1) puts the start bit on the pad at Q + 2.
    One CTL starts three channels on one lattice."""
    # SE = 0, three channels, one CTL. uo0 B=3 LSB, uo1 B=4 MSB, uo2 B=5 N=9.
    chs = [(0, 0, 3, 8, 0, 0x96), (5, 1, 4, 8, 1, 0x4D), (7, 2, 5, 9, 0, 0x1A3)]
    src = ""
    for c, pin, b, n, msb, w in chs:
        src += cfg_src(c, pin, b=b, nm1=n - 1, msb=msb, mode=0, dir=1, il=1) + push_src(c, w, 2)
    src += ctl_src(sum(1 << c for c, *_ in chs), START) + "    HALT\n"
    probes = {f"ur{c}": (lambda h: lambda: sig(h, "ur"))(chan(dut, c)) for c, *_ in chs}
    pads, mon = await boot(dut, src, probes)
    await tick(dut, 200)
    a = mon.chq(is_ch(3))[0]
    for c, pin, b, n, msb, w in chs:
        bits = send_order(w, n, msb)
        for e in range(a + 1, a + 2 + b * 2 * n):
            j = (e - (a + 2)) // b
            want = 1 if e < a + 2 else (bits[j] if j < n else 1)
            assert mon.pad(e, pin) == want, f"ch{c} B={b}: edge {e} (A={a}) pad {mon.pad(e, pin)} want {want}"
        assert mon.rises(f"ur{c}") == [a + 1 + b * n], f"ch{c}: UR {mon.rises(f'ur{c}')} want {a + 1 + b * n}"
    mon.stop()
    pads.stop()

    # SE = 1 (UART-like): two frames back to back, idle, then a push into idle.
    c, pin, b, n = 4, 3, 6, 8
    w = [0xC5, 0x3A, 0x81]
    src = (cfg_src(c, pin, b=b, nm1=n - 1, msb=0, mode=0, dir=1, il=1, se=1) + push_src(c, w[0], 1)
           + push_src(c, w[1], 1) + ctl_src(1 << c, START) + "    LDI  R5, 120\nd:\n    DJNZ R5, d\n"
           + push_src(c, w[2], 1) + "    HALT\n")
    pads, mon = await boot(dut, src, {"ur": lambda: sig(chan(dut, c), "ur")})
    await tick(dut, 600)
    a = mon.chq(is_ch(3))[0]
    p = mon.chq(is_ch(2))[-1]
    frame = 10 * b

    def frame_wave(t0, byte):
        bits = [0] + send_order(byte, n, 0) + [1]
        return lambda e: bits[(e - t0) // b] if t0 <= e < t0 + frame else 1
    assert p > a + 2 + 2 * frame, f"fixture: third push at {p} is not after the idle start {a + 2 + 2 * frame}"
    for e in range(a + 1, p + 2 + frame + 10):
        if e < a + 2 + 2 * frame:
            want = frame_wave(a + 2 + frame * (e >= a + 2 + frame), w[int(e >= a + 2 + frame)])(e) if e >= a + 2 else 1
        else:
            want = frame_wave(p + 2, w[2])(e)
        assert mon.pad(e, pin) == want, f"SE=1: edge {e} (A={a}, P={p}) pad {mon.pad(e, pin)} want {want}"
    assert not mon.rises("ur"), "SE=1 must not set UR"
    mon.stop()
    pads.stop()


async def uart_send(dut, pads, pin, bits, period, start_at=None):
    """Drive bits on uio pin at cumulative period (float clocks). Returns e0 of the first change."""
    from chtb import set_uio as su
    e0 = None
    t = 0.0
    for j, v in enumerate(bits):
        su(pads, pin, v)
        if e0 is None:
            e0 = dut._mon.e
        t += period
        await tick(dut, round(t) - round(t - period))
    return e0


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx(dut):
    """Period RX with SE (section 2, 5). With no relocks the done edge of a
    unit is X = E + half + B*(N+1) (stop sample), E = S of the start edge. B = 2, 3, 8, 255, 0 (256)."""
    c, pin = 4, 12
    for b in (2, 3, 8, 255, 0):
        bb = b or 256
        half = bb >> 1
        src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        byte = 0x5D if b != 3 else 0xA2
        e0 = await uart_send(dut, pads, pin, [0] + send_order(byte, 8, 0) + [1, 1], bb)
        await tick(dut, 4)
        x = e0 + 2 + half + bb * 9  # U2: X is the stop sample, B after the last data sample
        assert mon.rises("pv") == [x], f"B={bb}: done at {mon.rises('pv')}, want E + half + B*(N+1) = {x}"
        assert mon.rows[x]["slot0"] == byte, f"B={bb}: unit {mon.rows[x]['slot0']:#x} want {byte:#x}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_relock(dut):
    """Relock (section 2): N = 16 (the maximum), B = 16, sender 2% and 4% fast and slow. With an
    edge at least every 4 bits the rule |df/f|*M*B + 1 < B/2 holds, so every bit is right. At 4%
    the same frame without relock (no edges after the start) would drift 0.04*17*16 = 10.9 > 8 clocks."""
    c, pin, b = 6, 12, 16
    word = 0x95A3  # an edge within every 4 bits
    for err in (0.02, -0.02, 0.04, -0.04):
        src = cfg_src(c, pin, b=b, nm1=15, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        await uart_send(dut, pads, pin, [0] + send_order(word, 16, 0) + [1, 1], b * (1 - err))
        await tick(dut, 10)
        got = [mon.rows[x]["slot0"] for x in mon.rises("pv")]
        assert got == [word], f"err={err}: units {[hex(g) for g in got]} want {word:#x}"
        mon.stop()
        pads.stop()


def cfg_e(c, dpin, e, **k):
    """cfg_src with CFGB Rd[7:5] = E, the B exponent (section 4)."""
    s = cfg_src(c, dpin, **k)
    i = s.rindex("    LDI  R3, ")
    j = s.index("\n", i)
    return s[:i] + f"    LDI  R3, {int(s[i + 13:j]) | (e << 5)}" + s[j:]


async def uart_rx_run(dut, rd, e, period, data, c=4, pin=12):
    """Period RX, SE = 1, N = 8, LSB first, B = rd << e. The sender sends data back to back
    at `period` clocks per bit. Returns (units, done edges, e0 of the first start edge)."""
    src = cfg_e(c, pin, e, b=rd, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3))
    bits = sum(([0] + send_order(x, 8, 0) + [1] for x in data), []) + [1]
    e0 = await uart_send(dut, pads, pin, bits, period)
    await tick(dut, 4)
    xs = mon.rises("pv")
    got = [mon.rows[x]["slot0"] for x in xs]
    mon.stop()
    pads.stop()
    return got, xs, e0


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_9600(dut):
    """B row (section 2): B = 195 << 5 = 6240 = 9600 baud at 60 MHz (true bit 6250 clocks).
    Exact sender at B: done at X = E + half + B*(N+1) with half = 3120 (15-bit counter).
    Sender 2% fast and 2% slow against 9600: three bytes back to back, all correct."""
    # U2: X is the stop sample, B after the last data sample.
    got, xs, e0 = await uart_rx_run(dut, 195, 5, 6240, [0x5D])
    assert got == [0x5D] and xs == [e0 + 2 + 3120 + 6240 * 9], f"exact B: {got} at {xs}, want X = {e0 + 2 + 3120 + 6240 * 9}"
    data = [0xA7, 0x3C, 0xD2]
    for err in (0.02, -0.02):
        got, xs, _ = await uart_rx_run(dut, 195, 5, 6250 / (1 + err), data)
        assert got == data, f"9600 err={err}: units {[hex(g) for g in got]} want {[hex(d) for d in data]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_115200(dut):
    """B row: B = 130 << 2 = 520 against a true 115200 sender (520.83 clocks per bit)."""
    data = [0x96, 0x4B]
    got, _, _ = await uart_rx_run(dut, 130, 2, 60e6 / 115200, data)
    assert got == data, f"115200: units {[hex(g) for g in got]} want {[hex(d) for d in data]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_tx_max_b(dut):
    """B row: Rd = 0, E = 7 gives B = 256 << 7 = 32768. SE = 0, N = 4, bits 0,1,0,1:
    bit j on the pad from A+2+B*j, so the pad edges are exactly B apart; idle unit and UR
    at the load point A+1+B*N."""
    c, pin, b, n, w = 2, 5, 32768, 4, 0xA
    src = (cfg_e(c, pin, 7, b=0, nm1=n - 1, msb=0, mode=0, dir=1, il=1) + push_src(c, w, 1)
           + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, {"ur": lambda: sig(chan(dut, c), "ur")})
    await tick(dut, b * (n + 1) + 60)
    a = mon.chq(is_ch(3))[0]
    bits = send_order(w, n, 0)
    want = expect_wave([(a + 1, 1)] + [(a + 2 + b * j, bits[j]) for j in range(n)] + [(a + 2 + b * n, 1)])
    check_wave(mon, pin, want, a + 1, a + 2 + b * (n + 1), "B=32768")
    edges = mon.changes(lambda e: mon.pad(e, pin), after=a + 1)
    assert edges == [a + 2 + b * j for j in range(n)], f"pad edges {edges}, want {b} apart from {a + 2}"
    assert mon.rises("ur") == [a + 1 + b * n], f"UR {mon.rises('ur')} want {a + 1 + b * n}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_e_change(dut):
    """CFGB row: CFGB changes E from 7 to 0 with the mantissa Rd = 5 from CFGA kept.
    First unit at B = 5 << 7 = 640, the unit after the second START at B = 5."""
    c, pin, n = 1, 6, 4
    w1, w2 = 0xA, 0x5
    kw = dict(b=5, nm1=n - 1, msb=0, mode=0, dir=1, il=1)
    src = (cfg_e(c, pin, 7, **kw) + push_src(c, w1, 1) + ctl_src(1 << c, START)
           + "    LDI  R5, 20\no:\n    LDI  R6, 255\ni:\n    DJNZ R6, i\n    DJNZ R5, o\n"
           + "".join(cfg_e(c, pin, 0, **kw).splitlines(True)[5:]) + push_src(c, w2, 1)
           + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src)
    await until_commit(dut, mon, is_ch(3), n=2, timeout=20000, settle=5 * (n + 2))
    a1, a2 = mon.chq(is_ch(3))
    g = mon.chq(is_ch(1))[-1]
    assert g > a1 + 2 + 640 * n, f"fixture: CFGB at {g} is before the first unit ends at {a1 + 2 + 640 * n}"
    b1, b2 = send_order(w1, n, 0), send_order(w2, n, 0)
    want = expect_wave([(a1 + 1, 1)] + [(a1 + 2 + 640 * j, b1[j]) for j in range(n)] + [(a1 + 2 + 640 * n, 1)]
                       + [(a2 + 2 + 5 * j, b2[j]) for j in range(n)] + [(a2 + 2 + 5 * n, 1)])
    check_wave(mon, pin, want, a1 + 1, a2 + 2 + 5 * (n + 1), "E 7 -> 0")
    mon.stop()
    pads.stop()


# Smallest B that works (R20 said 4), measured by test_period_min_b: RX with a sender 3% fast
# and 3% slow, TX against its own lattice. Below the minimum is a program error (section 1).
# B = 4 passed this sweep but 5 did not: small B depends on how the sender rounds its edges.
# Each B as (mantissa, E); 2, 4, 6, 8, 10, 12, 16 use E > 0.
MIN_B = [(1, (1, 0)), (2, (1, 1)), (3, (3, 0)), (4, (1, 2)), (5, (5, 0)), (6, (3, 1)), (7, (7, 0)), (8, (1, 3)),
         (9, (9, 0)), (10, (5, 1)), (12, (3, 2)), (16, (1, 4))]
MIN_B_RX, MIN_B_TX = 6, 1


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_min_b(dut):
    """Smallest B for period RX and TX (R20). RX: sender 3% fast and 3% slow, four bytes back
    to back, all correct; exact sender: done at X = E + half + B*(N+1). TX SE = 1: two frames
    back to back from A+2. Every B >= the minimum works, and B = minimum - 1 does not, so the
    number in the B row is the real minimum."""
    # U2: X is the stop sample, B after the last data sample.
    bad = []
    data = [0x5D, 0xA2, 0x3C, 0xE7]
    for bb, (rd, e) in MIN_B:
        for err in (0.03, -0.03):
            got, _, _ = await uart_rx_run(dut, rd, e, bb * (1 - err), data)
            if got != data:
                bad.append(("RX", bb, err, [hex(g) for g in got]))
        got, xs, e0 = await uart_rx_run(dut, rd, e, bb, data[:2])
        if got != data[:2] or xs[:1] != [e0 + 2 + (bb >> 1) + bb * 9]:
            bad.append(("RX", bb, 0, [hex(g) for g in got], xs[:1], e0 + 2 + (bb >> 1) + bb * 9))
        c, pin = 3, 4
        src = (cfg_e(c, pin, e, b=rd, nm1=7, msb=0, mode=0, dir=1, il=1, se=1) + push_src(c, data[0], 1)
               + push_src(c, data[1], 1) + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src)
        await until_commit(dut, mon, is_ch(3), settle=20 * bb + 10)
        a = mon.chq(is_ch(3))[0]
        bits = sum(([0] + send_order(x, 8, 0) + [1] for x in data[:2]), [])
        wrong = [ed for ed in range(a + 1, a + 2 + 20 * bb + 5)
                 if mon.pad(ed, pin) != (bits[(ed - a - 2) // bb] if a + 2 <= ed < a + 2 + 20 * bb else 1)]
        if wrong:
            bad.append(("TX", bb, wrong[:4]))
        mon.stop()
        pads.stop()
    dut._log.info(f"min B sweep failures: {bad}")
    lo = {"RX": MIN_B_RX, "TX": MIN_B_TX}
    assert not [x for x in bad if x[1] >= lo[x[0]]], f"failures at or above the minimum: {bad}"
    for k in ("RX", "TX"):
        assert lo[k] == 1 or any(x[0] == k and x[1] == lo[k] - 1 for x in bad), \
            f"{k}: B = {lo[k] - 1} also works, the minimum is lower than {lo[k]}: {bad}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_cfga_keeps_e(dut):
    """CFGA row: CFGA writes the mantissa only. CFGB with E = 3, then CFGA with Rd = 5:
    B = 5 << 3 = 40. SE = 0, bits 0,1,0,1: pad edges at A+2+40*j."""
    c, pin, n, w, b = 0, 3, 4, 0xA, 40
    kw = dict(b=5, nm1=n - 1, msb=0, mode=0, dir=1, il=1)
    src = ("".join(cfg_e(c, pin, 3, **kw).splitlines(True)[5:]) + cfga_only(c, pin, **kw)
           + push_src(c, w, 1) + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src)
    await until_commit(dut, mon, is_ch(3), settle=b * (n + 1) + 1)
    a = mon.chq(is_ch(3))[0]
    edges = mon.changes(lambda e: mon.pad(e, pin), after=a + 1)
    assert edges == [a + 2 + b * j for j in range(n)], f"pad edges {edges}, want {b} apart from {a + 2}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_edge_at_sample(dut):
    """Relock (section 2): a data edge seen in the clock of a sample. The sample takes the
    bit and reloads t to B - 1; the relock does not reload t in that clock. The next edge
    relocks as usual. B = 8, half = 4, byte 0x55 (an edge every bit). Bit 1 lasts 11 clocks
    (B + half - 1: edge 2 is seen in the sample clock), bit 2 lasts 7 (edge 3 relocks).
    Each bit is sampled once; done at X = e3 + 2 + half + B*6 (stop sample), e3 = drive edge of bit 3."""
    c, pin, b, half = 4, 12, 8, 4
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    h = chan(dut, c)
    probes = dict(rx_probes(dut, c), both=lambda: sig(h, "take") & sig(h, "relock"))
    pads, mon = await boot(dut, src, probes, host_oe=0x10, host_val=0x10)
    await until_commit(dut, mon, is_ch(3))
    bits = [0] + send_order(0x55, 8, 0) + [1, 1]
    durs = [b, b + half - 1, b - 1] + [b] * 8
    at = []
    for v, d in zip(bits, durs):
        set_uio(pads, pin, v)
        at.append(mon.e)
        await tick(dut, d)
    xs = mon.rises("pv")
    got = [mon.rows[x]["slot0"] for x in xs]
    assert mon.rises("both"), "fixture: no clock with a sample and a relock together"
    want_x = at[3] + 2 + half + b * 6  # U2: X is the stop sample, B after the last data sample
    assert got == [0x55] and xs == [want_x], f"units {[hex(g) for g in got]} at {xs}, want 0x55 at {want_x}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_bad_stop(dut):
    """Check 10 (first half), UART frame steps 4-6 (section 2), cause 3 (3.1, 3.2): a stop
    sample at ~IL throws the unit away and sets L at X = S + 1 of the stop sample,
    E + half + B*(N+1). NB = 1 (uv): L only, the next good frame is received at its own stop
    sample. NB = 0: lp, ls <- 1 at X too and the channel stops: the next frame (3 idle bits
    before it, less than (N+2) x B) is not shifted in (changed in U3: was received). B = 16."""
    c, pin, b, half = 4, 12, 16, 8
    d1, d2 = 0xC5, 0x3A
    for nb in (0, 1):
        src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1, nb=nb) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        bits = [0] + send_order(d1, 8, 0) + [0] + [1] * 3 + [0] + send_order(d2, 8, 0) + [1, 1]
        e0 = await uart_send(dut, pads, pin, bits, b)
        await tick(dut, 4)
        e = e0 + 2
        x1, x2 = e + half + b * 9, e + 13 * b + half + b * 9
        assert mon.rises("lflag") == [x1], f"NB={nb}: L rises {mon.rises('lflag')}, want [{x1}]"
        assert mon.rises("lp") == mon.rises("ls") == ([] if nb else [x1]), \
            f"NB={nb}: lp {mon.rises('lp')} ls {mon.rises('ls')}, want {[] if nb else [x1]}"
        xs = mon.rises("uv" if nb else "pv")
        if nb:
            assert xs == [x2], f"NB={nb}: units done at {xs}, want only the good frame at {x2}"
            assert mon.rows[x2]["slot0"] == d2, f"NB={nb}: unit {mon.rows[x2]['slot0']:#x} want {d2:#x}"
        else:
            assert xs == [] and all(mon.rows[e]["sh"] == 0 for e in range(x1, mon.e)), \
                f"NB=0: shifted after the loss, units at {xs}"
        assert not mon.rises("pv") or not nb, f"NB=1: pv set at {mon.rises('pv')}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_false_start(dut):
    """Check 11, UART frame step 2 (section 2): a ~IL glitch of B/4 on an idle line. The
    start sample reads IL: no unit, no loss (L stays 0), k stays 0. The channel waits for the
    next change to ~IL: a good frame after it is received at E + half + B*(N+1). B = 16."""
    c, pin, b, half = 4, 12, 16, 8
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3))
    g = mon.e
    set_uio(pads, pin, 0)
    await tick(dut, b // 4)
    set_uio(pads, pin, 1)
    await tick(dut, 12 * b)
    assert not mon.rises("pv") and not mon.rises("uv"), f"glitch: unit at {mon.rises('pv')}"
    assert not mon.rises("lflag"), f"glitch: L rises {mon.rises('lflag')}"
    assert all(mon.rows[i]["k"] == 0 for i in range(g, mon.e)), "glitch: data bits shifted"
    e0 = await uart_send(dut, pads, pin, [0] + send_order(0x96, 8, 0) + [1, 1], b)
    await tick(dut, 4)
    x = e0 + 2 + half + b * 9
    assert mon.rises("pv") == [x] and mon.rows[x]["slot0"] == 0x96, \
        f"after glitch: units at {mon.rises('pv')}, want 0x96 at {x}"
    assert not mon.rises("lflag"), f"L rises {mon.rises('lflag')}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_back_to_back_b16(dut):
    """UART frame (section 2), timing (section 5): B = 16, six bytes with a 1-bit stop and no
    idle gap. Exact sender: unit i done at X = E + half + B*(N+1) + 10*B*i. Sender 3% fast
    and 3% slow: every byte received."""
    data = [0x5D, 0xA2, 0x00, 0xFF, 0x3C, 0xE7]
    got, xs, e0 = await uart_rx_run(dut, 1, 4, 16, data)
    want = [e0 + 2 + 8 + 16 * 9 + 160 * i for i in range(len(data))]
    assert got == data and xs == want, f"exact: {[hex(g) for g in got]} at {xs}, want {want}"
    for err in (0.03, -0.03):
        got, _, _ = await uart_rx_run(dut, 1, 4, 16 * (1 - err), data)
        assert got == data, f"err={err}: units {[hex(g) for g in got]} want {[hex(d) for d in data]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_gate_off_stop_bit(dut):
    """Cause 2 (section 3.1): the gate goes inactive while a unit waits for its stop sample
    (k = N). The unit is cut off: never stored (no pv, no uv), L <- 1 at S + 1 of the gate
    change (NB = 0 and NB = 1)."""
    c, pin, gp, b = 4, 12, 10, 16
    for nb in (0, 1):
        src = cfg_src(c, pin, gpin=gp, ge=1, gpol=0, b=b, nm1=7, msb=0, mode=0, se=1, il=1, nb=nb) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x14, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        await uart_send(dut, pads, pin, [0] + send_order(0xC5, 8, 0), b)
        set_uio(pads, pin, 1)            # stop bit starts
        await tick(dut, 3)
        assert mon.rows[mon.e]["k"] == 8, f"fixture: k={mon.rows[mon.e]['k']}"
        g = mon.e
        set_uio(pads, gp, 1)             # gate inactive before the stop sample
        await tick(dut, 3 * b)
        assert not mon.rises("pv") and not mon.rises("uv"), \
            f"NB={nb}: cut unit stored: pv {mon.rises('pv')} uv {mon.rises('uv')} slot0 {mon.rows[mon.e]['slot0']:#x}"
        assert mon.rises("lflag") == [g + 3], f"NB={nb}: L rises {mon.rises('lflag')}, want [{g + 3}]"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_glitch_lengths(dut):
    """False start (section 2), glitch of length g = 1 .. half-1 (one ends in the start-sample
    clock). No unit, no L; the next frame 2B after the glitch is received at its exact X."""
    c, pin, b, half = 4, 12, 16, 8
    h = chan(dut, c)
    hit = False
    for g in range(1, half):
        src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
        probes = dict(rx_probes(dut, c), both=lambda: sig(h, "take") & sig(h, "relock"))
        pads, mon = await boot(dut, src, probes, host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, pin, 0)
        await tick(dut, g)
        set_uio(pads, pin, 1)
        await tick(dut, 2 * b)
        hit |= bool(mon.rises("both"))
        assert not mon.rises("pv") and not mon.rises("lflag"), f"g={g}: pv {mon.rises('pv')} L {mon.rises('lflag')}"
        e0 = await uart_send(dut, pads, pin, [0] + send_order(0x96, 8, 0) + [1, 1], b)
        await tick(dut, 4)
        x = e0 + 2 + half + b * 9
        assert mon.rises("pv") == [x] and mon.rows[x]["slot0"] == 0x96, f"g={g}: {mon.rises('pv')} want {x}"
        mon.stop()
        pads.stop()
    assert hit, "fixture: no glitch ended in the start-sample clock"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_glitch_then_start(dut):
    """Period RX relock (section 2): a 2-clock glitch, then the real start edge at every gap
    0 .. half+1, one of them in the clock of the false start sample. That edge is a new start
    edge (relock, no sample). Sender 3% slow: 0x96 received each time, no L."""
    c, pin, b, half = 4, 12, 16, 8
    bad = []
    for gap in range(0, half + 2):
        src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, pin, 0)
        await tick(dut, 2)
        set_uio(pads, pin, 1)
        await tick(dut, gap + 1)
        await uart_send(dut, pads, pin, [0] + send_order(0x96, 8, 0) + [1, 1], b * 1.03)
        await tick(dut, 4)
        got = [hex(mon.rows[x]["slot0"]) for x in mon.rises("pv")]
        if got != ["0x96"] or mon.rises("lflag"):
            bad.append((gap, got, mon.rises("lflag")))
        mon.stop()
        pads.stop()
    assert not bad, f"glitch + start: lost/garbled at gaps {bad}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_msb_n5_bad_stop_nb1(dut):
    """UART frame (section 2), MSB first, N = 5, NB = 1: good, bad stop, good. Unit
    right-justified, X at the stop sample; the bad stop sets L and leaves slot 0."""
    c, pin, b, half = 4, 12, 16, 8
    src = cfg_src(c, pin, b=b, nm1=4, msb=1, mode=0, se=1, il=1, nb=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3))
    u1, u2, u3 = 0x16, 0x09, 0x1B
    bits = ([0] + send_order(u1, 5, 1) + [1] + [0] + send_order(u2, 5, 1) + [0] + [1] * 3
            + [0] + send_order(u3, 5, 1) + [1, 1])
    e0 = await uart_send(dut, pads, pin, bits, b)
    await tick(dut, 4)
    e = e0 + 2
    x1, xb, x3 = e + half + 6 * b, e + 7 * b + half + 6 * b, e + 17 * b + half + 6 * b
    assert mon.rises("uv") == [x1] and mon.rows[x1]["slot0"] == u1, f"u1: uv {mon.rises('uv')} slot0 {mon.rows[x1]['slot0']:#x}"
    assert mon.rises("lflag") == [xb], f"L {mon.rises('lflag')} want [{xb}]"
    assert mon.rows[xb + 2]["slot0"] == u1, "bad stop overwrote slot 0"
    assert mon.rows[x3]["slot0"] == u3 and mon.rows[x3 - 1]["slot0"] == u1, f"u3 at {x3}: {mon.rows[x3]['slot0']:#x}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rx_seen_width(dut):
    """Seen width 1 and 2 (section 5): every s1 change of CPIN with act = 1 is one edge.
    N = 3 under MODE 11 makes units start on rises and on falls."""
    c = 0
    for mode in (1, 2, 3):
        for w in (1, 2):
            src = cfg_src(c, MOSI, cpin=SCK, nm1=2, msb=1, mode=mode, nb=1) + ctl_src(1, START) + "    HALT\n"
            pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
            await until_commit(dut, mon, is_ch(3))
            bits = pattern(12, w * 10 + mode)
            e0 = await clock_bits(dut, pads, mon, bits, mode, w, w, data_lead=w)
            await tick(dut, 4)
            # NB = 1: uv rises once, then each unit overwrites slot 0 at its X.
            for u in range(4):
                x = e0[3 * u + 2] + 3
                want = unit_value(bits[3 * u:3 * u + 3], 1)
                assert mon.rows[x]["slot0"] == want and mon.rows[x - 1]["k"] == 2, \
                    f"mode={mode} w={w} unit {u}: slot 0 {mon.rows[x]['slot0']:#x} at X={x}, want {want:#x}"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rx_gate_loss(dut):
    """Cause 2 (3.1, 3.2), check 9, GE = 1 restart (3.4). Replaces the partial-unit test:
    partial units are removed (section 2). A good unit, then CS rise with 0 < k < N: at
    X_L = S + 1 of the CS rise lp, ls, L <- 1, k <- 0, no unit; the good unit is still written.
    A SCK rise in the CS-rise clock is not counted (k = 7 + that edge: loss). While stopped a
    CS frame is ignored; ch6 (no gate, N = 1, NB = 1, same pins) carries on.
    Restart, lp cleared with CS high: the next CS fall restarts (ls falls at its S + 1).
    lp cleared with CS low: that frame is ignored; CS high then low restarts.
    NB = 1: L only, the channel does not stop. CTL stop mid-unit drops the bits, no loss."""
    c = 5
    h6 = chan(dut, 6)
    probes = {**loss_probes(dut, c), "s6": lambda: int(h6.f.value) & 1}
    for msb, k, same_clock, nb, gate_on_at_ack in ((1, 5, False, 0, False), (0, 3, False, 0, True),
                                                    (1, 7, True, 0, False), (1, 5, False, 1, False)):
        src = (cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=msb, mode=1, nb=nb)
               + cfg_src(6, MOSI, cpin=SCK, nm1=0, mode=1, nb=1) + ctl_src(0x60, START) + "    HALT\n")
        pads, mon = await boot(dut, src, probes, host_oe=0x1C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, is_ch(3))
        tag = f"msb={msb} k={k} same_clock={same_clock} NB={nb}"
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        u0 = pattern(8, 70 + k)
        e0 = await clock_bits(dut, pads, mon, u0, 1, 2, 2)
        x0 = e0[-1] + 3
        bits = pattern(k, msb + k)
        await clock_bits(dut, pads, mon, bits, 1, 2, 2)
        if same_clock:
            # SCK low first, then SCK 0 -> 1 and CS 0 -> 1 in one drive: the rise is in the
            # gate-change clock, so it is not counted (k stays 7 < N).
            set_uio(pads, SCK, 0)
            await tick(dut, 2)
            set_uio(pads, MOSI, 1)
            await tick(dut, 1)
            assert (pads.host_val >> (SCK - 8)) & 1 == 0, "fixture: SCK not low before the same-clock drive"
            pads.drive(host_val=pads.host_val | (1 << (CS - 8)) | (1 << (SCK - 8)))
        else:
            set_uio(pads, CS, 1)
        e_cs = mon.e
        await tick(dut, 6)
        x = e_cs + 3
        assert mon.rows[x - 1]["k"] == k, f"{tag}: fixture: k = {mon.rows[x - 1]['k']} before the CS rise"
        assert mon.rises("lflag") == [x], f"{tag}: L rises {mon.rises('lflag')}, want X_L = S + 1 = {x}"
        assert mon.rows[x]["k"] == 0, f"{tag}: k = {mon.rows[x]['k']} at X_L"
        assert mon.rises("uv") == [x0] and mon.rows[x]["slot0"] == unit_value(u0, msb), f"{tag}: slot 0 changed"
        want_ls = [] if nb else [x]
        assert mon.rises("lp") == want_ls and mon.rises("ls") == want_ls, \
            f"{tag}: lp {mon.rises('lp')} ls {mon.rises('ls')}, want {want_ls}"
        if not nb:
            assert mon.rises("pv") == [x0], f"{tag}: pv rises {mon.rises('pv')}, want only the good unit at {x0}"
            assert store_data(dut, c, 0) == unit_value(u0, msb), f"{tag}: unit before the loss not kept"
            # Stopped: a whole CS frame is ignored (lp still 1, or lp cleared while CS is low).
            set_uio(pads, CS, 0)
            await tick(dut, 3)
            ack = await lp_ack(dut, mon, c) if gate_on_at_ack else None  # the gate reads active at this edge
            u1 = pattern(8, 80 + k)
            e1 = await clock_bits(dut, pads, mon, u1, 1, 2, 2)
            await tick(dut, 4)
            assert all(mon.rows[e]["k"] == 0 for e in range(x, mon.e)), f"{tag}: shifted while stopped"
            assert mon.rises("pv") == [x0], f"{tag}: unit while stopped at {mon.rises('pv')}"
            assert [mon.rows[e + 3]["s6"] for e in e1] == u1, f"{tag}: ch6 did not carry on"
            set_uio(pads, CS, 1)
            await tick(dut, 3)
            if ack is None:
                ack = await lp_ack(dut, mon, c)
                await tick(dut, 2)
            assert mon.rows[ack - 1]["lp"] == 1 and mon.rows[ack]["lp"] == 0, f"{tag}: lp did not clear at {ack}"
            assert mon.rows[mon.e]["ls"] == 1, f"{tag}: ls cleared without an activation"
        set_uio(pads, CS, 0)
        e_f = mon.e
        await tick(dut, 3)
        u2 = pattern(8, 77)
        e2 = await clock_bits(dut, pads, mon, u2, 1, 2, 2)
        await tick(dut, 4)
        if not nb:
            assert mon.rows[e_f + 2]["ls"] == 1 and mon.rows[e_f + 3]["ls"] == 0, \
                f"{tag}: ls falls at {[e for e in range(e_f, mon.e) if not mon.rows[e]['ls']][:1]}, want S + 1 = {e_f + 3}"
        assert mon.rows[e2[-1] + 3]["slot0"] == unit_value(u2, msb) and mon.rows[e2[-1] + 2]["k"] == 7, \
            f"{tag}: unit after the restart is wrong"
        mon.stop()
        pads.stop()

    # CTL stop mid-unit: no write.
    src = (cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START)
           + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, STOP) + "    HALT\n")
    pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    await clock_bits(dut, pads, mon, pattern(4, 9), 1, 2, 2)
    await tick(dut, 2)
    assert mon.rows[mon.e]["k"] == 4, "fixture: 4 bits not in before the stop"
    await until_commit(dut, mon, is_ch(3), n=2)
    stop = mon.chq(is_ch(3))[1]
    assert mon.rows[stop]["k"] == 0 and not mon.rises("pv"), "CTL stop wrote the partial unit"
    assert not mon.rises("lp") and not mon.rises("lflag"), "CTL stop mid-unit is a loss"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_fifo_full_flush(dut):
    """TX queue (2.1 Storage, U7; was FIFO 4): 34 entries, 2 in the flops and 32 in txstore at {c, 0..31},
    in push order. stall_c[c] = 1 while count = 34. 2.1 No drop: "A PUSH never sets L": L stays 0.
    2.1 Flush: "count = 0 from C": CTL flush of the full queue (34 pushes) empties it at its channel edge.
    (A 35th PUSH waits, 2.1 PUSH stall: test_push_full_waits. CTL clear of L: test_ctl_restart_and_clear.)"""
    c = 6
    vals = [(37 * i + 5) & 0xFF for i in range(34)]
    src = cfg_src(c, 2, mode=0, dir=1, il=1)
    for v in vals:
        src += push_src(c, v, 1)
    src += ctl_src(1 << c, FLUSH) + ctl_src(1 << c, CLR) + "    HALT\n"
    cs = rtl(dut).chans
    pads, mon = await boot(dut, src, {**tx_probes(dut, c), "stall": lambda: (int(cs.stall_c.value) >> c) & 1})
    await until_commit(dut, mon, is_ch(3), n=2)
    p = mon.chq(is_ch(2))
    ctl = mon.chq(is_ch(3))
    assert [mon.rows[e]["fc"] for e in p] == list(range(1, 35)), f"counts at the PUSH edges {[mon.rows[e]['fc'] for e in p]}"
    assert mon.rises("lflag") == [], f"L at {mon.rises('lflag')}: a PUSH never sets L (2.1 No drop)"
    assert mon.rises("stall") == [p[33]], f"stall_c at {mon.rises('stall')}, want from count 34 at {p[33]}"
    f = int(chan(dut, c).f.value)
    mem = cs.txstore.mem
    got = [(f >> (16 * i)) & 0xFF for i in range(2)] + [int(mem[(c << 5) | i].value) for i in range(32)]
    assert got == vals[:34], f"queue entries {got}"
    assert mon.rows[ctl[0] - 1]["fc"] == 34 and mon.rows[ctl[0]]["fc"] == 0, "flush not at the CTL edge"
    assert mon.rows[ctl[0]]["stall"] == 0, "stall_c after the flush"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rcv_push_bytes(dut):
    """RCV every byte index of slot 0 (and uv <- 0); PUSH every byte index of the staging
    register; l = 1 pushes and clears the staging register. Units are 16 bits (section 4):
    RCV b = 2, 3 reads 0; PUSH b = 2, 3 does not change the data, but l = 1 still pushes."""
    c_rx, c_tx = 2, 7
    word = 0x5A3C
    src = (cfg_src(c_rx, MOSI, cpin=SCK, nm1=15, msb=1, mode=1) + cfg_src(c_tx, 3, mode=0, dir=1)
           + ctl_src(1 << c_rx, START) + """
    LDI  R6, 0x77
    LDI  R7, 0x77
    LDI  R1, 4
    LDI  R2, 0
    LDI  R3, 0
    WAIT R1, R2, R3
    RCV  R4, 2, 0
    RCV  R5, 2, 1
    RCV  R6, 2, 2
    RCV  R7, 2, 3
    LDI  R1, 0x9E
    PUSH 7, R1, 3, 0
    LDI  R1, 0x17
    PUSH 7, R1, 1, 0
    LDI  R1, 0xD2
    PUSH 7, R1, 0, 0
    LDI  R1, 0x6C
    PUSH 7, R1, 2, 1
    LDI  R1, 0x81
    PUSH 7, R1, 0, 1
    HALT
""")
    pads, mon = await boot(dut, src, {**rx_probes(dut, c_rx), "fc": lambda: sig(chan(dut, c_tx), "fc")},
                           host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    await clock_bits(dut, pads, mon, [(word >> (15 - j)) & 1 for j in range(16)], 1, 2, 2)
    await until_commit(dut, mon, is_ch(2), n=5)
    dp = dut.DUT.datapath
    regs = [int(dp.regs.mem[i].value) for i in (4, 5, 6, 7)]
    assert regs == [0x3C, 0x5A, 0x00, 0x00], f"RCV bytes {[hex(r) for r in regs]}"
    rcv = mon.chq(is_ch(5))
    assert mon.rows[rcv[0]]["uv"] == 0 and mon.rows[rcv[0] - 1]["uv"] == 1, "RCV did not clear uv at its edge"
    f = int(chan(dut, c_tx).f.value)
    assert mon.rows[-1]["fc"] == 2, f"PUSH b = 2, l = 1 did not push: count {mon.rows[-1]['fc']}"
    assert f & 0xFFFF == 0x17D2, f"PUSH entry {f & 0xFFFF:#x}, want 0x17d2 (b = 2, 3 ignored)"
    assert (f >> 16) & 0xFFFF == 0x81, f"staging not cleared after l=1: {(f >> 16) & 0xFFFF:#x}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ WAIT

def wait_src(pre, mp, ms, rd, after="    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n"):
    return pre + f"""
    LDI  R1, {mp}
    LDI  R2, {ms}
    LDI  R3, {rd}
    WAIT R1, R2, R3
""" + after + "    HALT\n"


L1 = 0x075A  # LDI R7, 0x5A
L2 = 0x06A5  # LDI R6, 0xA5


def wake_edges(mon):
    return mon.commits(lambda w: w == L1), mon.commits(lambda w: w == L2), mon.commits(is_ch(4))


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_types(dut):
    """WAIT (section 4, 5): condition true from edge X -> the buffered non-timed op commits at
    X + 2. The stream stops: the op after it commits at X + 5. WTO <- 0. Both masks."""
    rx = cfg_src(1, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1)
    dp = dut.DUT.datapath

    async def run(pre, mp, ms, rd, drive, tag, host_val=1 << (CS - 8)):
        pads, mon = await boot(dut, wait_src(pre, mp, ms, rd), rx_probes(dut, 1), host_oe=0x1C, host_val=host_val)
        await until_commit(dut, mon, is_ch(4))
        x = await drive(pads, mon)
        await until_commit(dut, mon, lambda w: w == L2)
        l1, l2, w = wake_edges(mon)
        assert l1 == [x + 2], f"{tag}: next op at {l1}, want X + 2 = {x + 2} (WAIT at {w})"
        # The woken op commits at hold == 1 with no hold == 2 prefetch, so it does not
        # issue its successor (INW wake path): the second op commits at X + 5.
        assert l2 == [x + 5], f"{tag}: second op at {l2}, want X + 5 = {x + 5} (stream stopped)"
        assert int(dp.wto.value) == 0, f"{tag}: WTO set by a condition"
        mon.stop()
        pads.stop()

    async def unit(pads, mon):
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        e0 = await clock_bits(dut, pads, mon, pattern(8, 4), 1, 2, 2)
        return e0[-1] + 3                         # done at X = S + 1

    async def unit_written(pads, mon):
        return await unit(pads, mon) + 1          # E and F: true from the write edge X + 1

    async def cs_low(pads, mon):
        set_uio(pads, CS, 0)
        return mon.e + 2                          # act from S

    async def cs_high(pads, mon):
        set_uio(pads, CS, 0)
        await tick(dut, 6)
        set_uio(pads, CS, 1)
        return mon.e + 2

    pre = rx + ctl_src(2, START)
    await run(pre, 0x02, 0x00, 0o0, unit, "D on Rp")
    await run(pre, 0x00, 0x02, 0o00, unit, "D on Rs")  # Rs type 000 is D too
    await run(pre, 0x80, 0x02, 0o42, unit_written, "F on Rs, never on Rp")  # ch7 never starts: A never
    await run(pre, 0x02, 0x00, 0o04, unit_written, "F on Rp")
    await run(pre, 0x00, 0x02, 0o20, cs_low, "A on Rs")
    await run(pre, 0x02, 0x00, 0o02, cs_low, "A on Rp")

    # I: needs act = 1 at the commit (CS low before the WAIT commits). Drive CS low early.
    pads, mon = await boot(dut, wait_src(pre + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n", 0x02, 0x00, 0o03),
                           rx_probes(dut, 1), host_oe=0x1C, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    set_uio(pads, CS, 1)
    x = mon.e + 2
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, _ = wake_edges(mon)
    assert l1 == [x + 2] and l2 == [x + 5], f"I: ops at {l1} {l2}, want {x + 2} {x + 5}"
    mon.stop()
    pads.stop()

    # E: false at the commit (k > 0), true when the unit is written (X + 1).
    pre_e = pre + "    LDI  R5, 80\nd:\n    DJNZ R5, d\n"
    pads, mon = await boot(dut, wait_src(pre_e, 0x02, 0x00, 0o01), rx_probes(dut, 1), host_oe=0x1C,
                           host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3))
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    bits = pattern(8, 5)
    await clock_bits(dut, pads, mon, bits[:3], 1, 2, 2)
    await until_commit(dut, mon, is_ch(4))
    wc = mon.commits(is_ch(4))[0]
    assert mon.rows[wc - 1]["k"] == 3 and mon.rows[wc]["k"] == 3, "fixture: E was true at the WAIT commit or first check"
    e0 = await clock_bits(dut, pads, mon, bits[3:], 1, 2, 2)
    x = e0[-1] + 3 + 1
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, _ = wake_edges(mon)
    assert l1 == [x + 2] and l2 == [x + 5], f"E: ops at {l1} {l2}, want {x + 2} {x + 5}"
    mon.stop()
    pads.stop()

    # TX D (count < 34): full at the commit. Activation only peeks (D1), so CS low does
    # not make room; the first SCK rise commits (pops) the head at S + 1 = X.
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1, dir=1, il=1)
    pre_t = tx + "".join(push_src(2, 0x30 + i, 1) for i in range(34)) + ctl_src(4, START)  # U7: was 4 (FIFO 4)
    pads, mon = await boot(dut, wait_src(pre_t, 0x04, 0x00, 0o00), tx_probes(dut, 2), host_oe=0x1C,
                           host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(4))
    set_uio(pads, CS, 0)
    await tick(dut, 8)
    assert not mon.commits(lambda w: w == L1), "TX D: activation made room (peek must not pop)"
    set_uio(pads, SCK, 1)
    x = mon.e + 3
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, _ = wake_edges(mon)
    assert l1 == [x + 2], f"TX D: op at {l1}, want X + 2 = {x + 2} (X = S + 1 of the first rise)"
    mon.stop()
    pads.stop()

    # True at the first check (the clock after the commit, D4; TX D with an empty FIFO), WTO <- 0:
    # in a stream the next op commits at C + 2 and the op after it at C + 4 (section 4).
    pads, mon = await boot(dut, wait_src(tx + ctl_src(4, START), 0x04, 0x00, 0o00), tx_probes(dut, 2))
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, w = wake_edges(mon)
    assert l1 == [w[0] + 2], f"first-check WAIT: next op at {l1}, want C + 2 = {w[0] + 2}"
    assert l2 == [w[0] + 4], f"first-check WAIT: op after at {l2}, want C + 4 = {w[0] + 4}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_wait_timeout(dut):
    """Timeouts 256, 4096, 65536 count from the WAIT commit C: the next op commits at
    C + T + 2 and WTO = 1. Types RB (no response slot yet), 110 and 111 are never true."""
    dp = dut.DUT.datapath
    rx = cfg_src(1, MOSI, cpin=SCK, nm1=7, mode=1) + ctl_src(2, START)
    for to, t, ty in ((1, 256, 0o05), (2, 4096, 0o66), (3, 65536, 0o77)):
        pads, mon = await boot(dut, wait_src(rx, 0x02, 0x02, (to << 6) | ty), {})
        await until_commit(dut, mon, is_ch(4))
        assert int(dp.wto.value) == 0, "fixture: WTO set before the timeout"
        await until_commit(dut, mon, lambda w: w == L2, timeout=t + 200)
        l1, l2, w = wake_edges(mon)
        assert l1 == [w[0] + t + 2], f"timeout {t}: next op at {l1}, want C + T + 2 = {w[0] + t + 2}"
        assert l2 == [w[0] + t + 5], f"timeout {t}: second op at {l2}, want C + T + 5"
        assert int(dp.wto.value) == 1, f"timeout {t}: WTO not set"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_timed_op_wake(dut):
    """A buffered timed op after WAIT moves its pad at X + 3 (section 5)."""
    rx = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(2, START) + "    LDI  R5, 0x55\n    LDI  R4, 2\n"
    src = wait_src(rx, 0x02, 0x00, 0o00, after="    PSET R5, 0, R4\n")
    pads, mon = await boot(dut, src, rx_probes(dut, 1), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    e0 = await clock_bits(dut, pads, mon, pattern(8, 6), 1, 2, 2)
    x = e0[-1] + 3
    await tick(dut, 10)
    falls = [e for e in range(x - 5, mon.e) if mon.pad(e, 5) == 0 and mon.pad(e - 1, 5) == 1]
    assert falls == [x + 3], f"PSET pad at {falls}, want X + 3 = {x + 3}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ JC

def addr_probe(dut):
    dp = dut.DUT.datapath
    return {"addr": lambda: int(dp.op_addr.value), "jcp": lambda: int(dp.jc_pend.value)}


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_jc_indices(dut):
    """JC (section 4): all 32 indices. Jumps if the bit is 0. 0..15 slot-0 bits, 16..22 read 0,
    23 D, 24 E, 25 A, 26 F, 27 RB, 28 L, 29 UR, 30 WTO, 31 constant 0. The states make each swap
    of neighbour indices visible: ch3 RX NB = 1, gate active, k = 3 after two 16-bit units
    (D = 1, E = 0, A = 1, F = 0, L = 1, UR = 0); ch4 TX never started with one entry 0xFFFF,
    pushed with byte 2 = 0xFF too (16..22 still 0; D = 1, E = 0, A = 0, F = 1, RB = 0);
    ch5 TX period running empty (E = 1, UR = 1); WTO = 1 after a timeout (so 30 differs from A of ch4)."""
    v1, v2, w4 = 0x5A5A, 0x9B5C, 0xFFFFFF
    sweep = ([(3, i) for i in range(32)] + [(4, i) for i in range(32)]
             + [(5, i) for i in (23, 24, 25, 26, 27, 28, 29)])
    src = (cfg_src(3, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=15, msb=1, mode=1, nb=1)
           + cfg_src(4, MISO, cpin=SCK, mode=1, dir=1, il=1) + push_src(4, w4, 3)
           + cfg_src(5, 2, b=2, mode=0, dir=1)
           + ctl_src(0x28, START) + "    LDI  R1, 0\n    LDI  R3, 0x86\n    WAIT R1, R1, R3\n")
    for c, i in sweep:
        src += f"    LDI  R5, {(c << 5) | i}\n    JC   R5, t{c}_{i}\n    LDI  R6, {i}\nt{c}_{i}:\n"
    src += "    HALT\n"
    pads, mon = await boot(dut, src, addr_probe(dut), host_oe=0x1C, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    for v in (v1, v2):
        await clock_bits(dut, pads, mon, [(v >> (15 - j)) & 1 for j in range(16)], 1, 2, 2)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)      # k = 3, gate still active
    await until_commit(dut, mon, lambda w: w == 0x4000, timeout=8000)
    wto = 1
    bits = {3: {**{i: (v2 >> i) & 1 if i < 16 else 0 for i in range(23)},
                23: 1, 24: 0, 25: 1, 26: 0, 27: 0, 28: 1, 29: 0, 30: wto, 31: 0},
            4: {**{i: 1 if i < 16 else 0 for i in range(23)},
                23: 1, 24: 0, 25: 0, 26: 1, 27: 0, 28: 0, 29: 0, 30: wto, 31: 0},
            5: {23: 1, 24: 1, 25: 1, 26: 0, 27: 0, 28: 0, 29: 1}}
    # Each swap the spec names must change the result.
    for c, x, y in ((3, 23, 24), (3, 24, 25), (4, 26, 27), (4, 30, 25), (3, 28, 29)):
        assert bits[c][x] != bits[c][y], f"fixture: swap {x}<->{y} not visible on ch{c}"
    jcs = [r["cmt"] for r in mon.rows if r["cmt"] is not None and r["cmt"] >> 12 == 9]
    assert len(jcs) == len(sweep), f"{len(jcs)} JC commits, want {len(sweep)}"
    # The fall-through LDI R6, i commits iff the bit is 1.
    seq = [w & 0xFF for w in (r["cmt"] for r in mon.rows) if w is not None and w >> 8 == 0x06]
    want_seq = [i for c, i in sweep if bits[c][i]]
    assert seq == want_seq, f"fall-throughs {seq}, want {want_seq}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_jc_visibility(dut):
    """Plan B rule (docs/channels.md section 4): a JC that commits at edge Y tests the status
    flops after edge Y, in its pend clock (CH stage). A channel event at edge X is visible iff
    X <= Y. A CH op that commits just before the JC is visible."""
    seen_eq = seen_miss = False
    for off in range(6):
        src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(8, START)
               + "    LDI  R5, 0x77\np:\n    JC   R5, p\n    LDI  R6, 1\n    HALT\n")
        pads, mon = await boot(dut, src, {**addr_probe(dut), **rx_probes(dut, 3)}, host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3), settle=4 + off)
        e0 = await clock_bits(dut, pads, mon, pattern(8, 11), 1, 2, 2)
        await until_commit(dut, mon, lambda w: w == 0x0601)
        x = e0[-1] + 3
        assert mon.rises("uv") == [x], "fixture: uv edge"
        ys = mon.commits(lambda w: w >> 8 == 0x9A)        # JC R5, p
        y_last = ys[-1]
        assert y_last >= x, f"off={off}: JC at {y_last} fell through but X = {x} > Y"
        assert all(y < x for y in ys[:-1]), f"off={off}: a JC at Y with Y >= X = {x} jumped: {ys}"
        seen_eq |= y_last == x
        seen_miss |= len(ys) > 1 and ys[-2] == x - 1
        mon.stop()
        pads.stop()
    assert seen_eq and seen_miss, f"boundary not hit: X = Y {seen_eq}, X = Y + 1 {seen_miss}"

    # An op just before the JC is visible: RCV clears uv, JC D jumps. CTL start, JC A falls through.
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(8, START) + """
    LDI  R5, 0x77
    LDI  R1, 8
    LDI  R2, 0
    LDI  R3, 0
    WAIT R1, R2, R3
    RCV  R4, 3, 0
    JC   R5, a
    LDI  R6, 1
a:
    LDI  R5, 0xB9
    LDI  R1, 0x20
    LDI  R2, 1
    CTL  R1, R2
    JC   R5, b
    LDI  R6, 2
b:
    HALT
""")
    pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    await clock_bits(dut, pads, mon, pattern(8, 12), 1, 2, 2)
    await until_commit(dut, mon, lambda w: w == 0x4000)
    r6 = [w & 0xFF for w in (r["cmt"] for r in mon.rows) if w is not None and w >> 8 == 0x06]
    assert r6 == [2], f"fall-throughs {r6}: want only the JC after CTL start (A = 1); RCV must hide D"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_jc_cost(dut):
    """JC costs 1 clock more than JL and keeps a running stream; not streaming it also costs +1."""
    async def gap(src):
        pads, mon = await boot(dut, src, addr_probe(dut), host_oe=0x00, host_val=0)
        await until_commit(dut, mon, lambda w: w == 0x4000)
        rows = [(e, r["addr"], r["cmt"]) for e, r in enumerate(mon.rows) if r["cmt"] is not None]
        mon.stop()
        pads.stop()
        j = [k for k, (_, _, w) in enumerate(rows) if w >> 12 in (6, 9)][0]
        return rows[j + 1][0] - rows[j][0], rows[j + 2][0] - rows[j + 1][0]
    body = "    LDI  R7, 0x88\n    LDI  R5, 0x1F\n    LDI  R3, 2\n    LDI  R6, 0\n"
    stream = "    IN   R6, R6, R3\n"
    for name, pre in (("stream", stream), ("no stream", "")):
        jl = await gap(body + pre + "    JL   R7, t\n    LDI  R1, 1\nt:\n    LDI  R2, 2\n    LDI  R2, 3\n    HALT\n")
        jc = await gap(body + pre + "    JC   R5, t\n    LDI  R1, 1\nt:\n    LDI  R2, 2\n    LDI  R2, 3\n    HALT\n")
        assert jc[0] == jl[0] + 1, f"{name}: JL to target {jl[0]}, JC {jc[0]}: want +1"
        assert jc[1] == jl[1], f"{name}: after the target JL {jl[1]}, JC {jc[1]}: stream changed"


# ------------------------------------------------------------------ store

def store_probe(dut):
    dp = dut.DUT.datapath
    return {"wr": lambda: int(dp.st_addr.value) if int(dp.st_wen.value) else None,
            "rd": lambda: int(dp.st_addr.value) if int(dp.st_ren.value) else None}


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_store_eight_and_read(dut):
    """Section 3/5: 8 channels done at X and a link read in the same clock: the read at X + 1,
    then ch0..ch7 at X + 2 .. X + 9 (priority link read > ch0 > ... > ch7). The link read is
    forced (lk_rd, U4 style) on a message of ch0 started before X; it reads entry 0 of ch0."""
    src = "".join(cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) for c in range(8))
    src += ctl_src(0xFF, START) + "    HALT\n"
    dp = dut.DUT.datapath
    probes = {**store_probe(dut), "pv0": lambda: sig(chan(dut, 0), "pv"),
              **safe({"dout": lambda: int(dp.st_dout.value)})}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    port = []  # (edge, read addr, write addr) sampled mid-clock: a forced lk_rd is still on at the next row

    async def mid():
        from cocotb.triggers import FallingEdge
        while True:
            await FallingEdge(dut.clk)
            a = int(dp.st_addr.value)
            port.append((mon.e + 1, a if int(dp.st_ren.value) else None, a if int(dp.st_wen.value) else None))
    mt = cocotb.start_soon(mid())
    await until_commit(dut, mon, is_ch(3))
    u1, u2 = pattern(8, 21), pattern(8, 22)
    await clock_bits(dut, pads, mon, u1, 1, 2, 2)
    await tick(dut, 20)
    await lk(dut, mon, lk_st=1, lk_stc=0)
    await clock_bits(dut, pads, mon, u2[:7], 1, 2, 2)
    set_uio(pads, SCK, 0)
    await tick(dut, 2)
    set_uio(pads, MOSI, u2[7])
    await tick(dut, 1)
    set_uio(pads, SCK, 1)
    x = mon.e + 3
    await lk(dut, mon, at=x, lk_rd=1, lk_ri=0)
    await tick(dut, 16)
    assert mon.rises("pv0")[-1] == x, "fixture: X"
    mt.cancel()
    rd = [(e, r) for e, r, _ in port if x - 1 <= e <= x + 12 and r is not None]
    wr = [(e, w) for e, _, w in port if x - 1 <= e <= x + 12 and w is not None]
    assert rd == [(x + 1, 0)], f"link read at {rd}, want X + 1 = {x + 1}, entry 0 of ch0"
    assert wr == [(x + 2 + c, (c << 5) | 1) for c in range(8)], f"writes {wr}, want ch0..ch7 at X+2..X+9"
    assert mon.rows[x + 1]["dout"] == unit_value(u1, 1), \
        f"read data {mon.rows[x + 1]['dout']:#x} after X + 1, want the first unit {unit_value(u1, 1):#x}"
    mon.stop()
    pads.stop()


def arb_model(done_edges, nch, t_end):
    """Section 3 rules, independent of the RTL: grant the lowest pv each clock; a unit done
    while pv is still set (and not written at that edge) is dropped: cause 4, L, lp, ls; the
    channel stops (3.2), the unit in pv is still written. (U3: was L + meta L, no stop.)"""
    pv, lf = [0] * nch, [0] * nch
    writes, ptr = [], [0] * nch
    for t in range(min(done_edges), t_end):
        g = next((c for c in range(nch) if pv[c]), None)
        if g is not None:
            writes.append((t, (g << 5) | ptr[g]))
            ptr[g] += 1
            pv[g] = 0
        if t in done_edges:
            for c in range(nch):
                if lf[c]:
                    continue
                if pv[c]:
                    lf[c] = 1
                else:
                    pv[c] = 1
    return writes, lf


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_store_short_units(dut):
    """Units shorter than NCH + 1 = 9 clocks on all channels: cause 4 loss (L, lp, ls) and the
    channel stops; other channels carry on. N = 1 on every SCK rise, period 4 clocks. Write
    edges, addresses and loss flags match an independent model of the section 3 rules."""
    src = ""
    for c in range(8):
        src += cfg_src(c, MOSI, cpin=SCK, nm1=0, mode=1)
    src += ctl_src(0xFF, START) + "    HALT\n"
    probes = {**store_probe(dut), **{f"l{c}": (lambda h: lambda: (sig(h, "lflag"), sig(h, "lp"), sig(h, "ls")))(chan(dut, c))
                                     for c in range(8)}}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    bits = pattern(10, 31)
    e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
    await tick(dut, 40)
    done = {e + 3 for e in e0}
    writes, lf = arb_model(done, 8, mon.e - 2)
    got = [(e + 1, mon.rows[e]["wr"]) for e in range(len(mon.rows)) if mon.rows[e]["wr"] is not None]
    assert got == writes, f"write edges/addresses {got[:12]}..., model {writes[:12]}..."
    # U4: chstore.meta is removed (section 3); the loss is in lp/ls.
    assert [mon.rows[-1][f"l{c}"] for c in range(8)] == [(f, f, f) for f in lf], \
        f"L, lp, ls {[mon.rows[-1][f'l{c}'] for c in range(8)]}, model {lf}"
    assert lf[0] == 0 and lf[7] == 1, "fixture: no loss on ch7 or loss on ch0"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_store_queue_full(dut):
    """32 entries per channel (256 / 8). The 33rd unit is dropped at X + 1: cause 1, L, lp, ls.
    U3: the channel stops: a 34th unit is not shifted in or written. The channel L stays for
    JC 28. The host is busy until then; when it is ready, one message: loss 1 after the 32 units
    in order (3.3)."""
    c = 2
    src = (cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x08) + ctl_src(1 << c, START)
           + "    HALT\n")
    pads, mon = await boot(dut, src, {**store_probe(dut), **loss_probes(dut, c)}, host_oe=0x58, host_val=0x40)
    hl = HostLink(4)
    hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    await until_commit(dut, mon, is_ch(3), n=2)
    units = [pattern(8, 100 + u) for u in range(33)]
    for u in units:
        await clock_bits(dut, pads, mon, u, 1, 2, 2)
    await tick(dut, 6)
    wr = [mon.rows[e]["wr"] for e in range(len(mon.rows)) if mon.rows[e]["wr"] is not None]
    assert wr == [(c << 5) | i for i in range(32)], f"{len(wr)} writes; want 32"
    x33 = mon.rises("pv")[-1]
    assert mon.rises("lflag") == [x33 + 1], "33rd unit not dropped at X + 1"
    assert mon.rises("lp") == mon.rises("ls") == [x33 + 1] and not mon.rows[x33 + 1]["pv"], "cause 1: lp, ls at X + 1"
    n_wr = len([r for r in mon.rows if r["wr"] is not None])
    await clock_bits(dut, pads, mon, pattern(8, 200), 1, 2, 2)
    await tick(dut, 6)
    assert len([r for r in mon.rows if r["wr"] is not None]) == n_wr and not mon.rises("pv", x33 + 1), \
        "a unit after the loss was taken (the channel must stop, 3.2)"
    assert all(mon.rows[e]["k"] == 0 for e in range(x33 + 1, mon.e)), "shifted after the loss"
    assert mon.rows[-1]["lflag"] == 1, "channel L not kept for JC 28"
    hl.release()
    await until_msgs(dut, hl, 1, timeout=3000)
    m = hl.taken()
    assert [(x["ch"], x["loss"], x["count"]) for x in m] == [(c, 1, 32)], f"messages {[(x['ch'], x['loss'], x['count']) for x in m]}"
    assert list(m[0]["bytes"]) == [unit_value(u, 1) for u in units[:32]], "message bytes are not the 32 units in order"
    task.cancel()
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ pads

DELAY = "    LDI  R6, 12\n{l}:\n    DJNZ R6, {l}\n"


def ctl_marks(mon):
    return mon.chq(is_ch(3))


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_priority_channels(dut):
    """Section 7: ch0 > ... > ch7 > core, on a uo pin and on a uio pin. A pad changes at Q + 1
    after the CTL channel edge Q. Core writes to an owned pad show again on release."""
    for pin in (2, 12):
        desc = pin | (pin << 4)
        src = (f"    LDI  R5, {desc}\n    LDI  R4, 1\n    PSET R5, 0, R4\n"
               + cfg_src(7, pin, b=2, mode=0, dir=1, il=1) + cfg_src(0, pin, b=2, mode=0, dir=1, il=0)
               + ctl_src(0x80, START) + DELAY.format(l="d1") + ctl_src(0x01, START) + DELAY.format(l="d2")
               + ctl_src(0x01, STOP) + DELAY.format(l="d3") + ctl_src(0x80, STOP) + DELAY.format(l="d4") + "    HALT\n")
        pads, mon = await boot(dut, src)
        await until_commit(dut, mon, is_ch(3), n=4, settle=6)
        cs = ctl_marks(mon)
        for c, (old, new) in zip(cs, ((0, 1), (1, 0), (0, 1), (1, 0))):
            assert (mon.pad(c, pin), mon.pad(c + 1, pin)) == (old, new), \
                f"pin {pin}: CTL at {c}: pad {mon.pad(c, pin)}->{mon.pad(c + 1, pin)}, want {old}->{new}"
            assert mon.oe(c + 1, pin) == 1, f"pin {pin}: not driven after CTL at {c}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_priority_link(dut):
    """Section 7: link > ch0 > core on the link toggle pin uio7 (pin 15; level 0 at enable, 6.1).
    Link loads change the pad at Q + 1 (Q = channel edge)."""
    pin = 15
    src = (f"    LDI  R5, {pin | (pin << 4)}\n    LDI  R4, 1\n    PSET R5, 0, R4\n"
           + cfg_src(0, pin, b=2, mode=0, dir=1, il=1) + ctl_src(0x01, START) + DELAY.format(l="a")
           + link_ld(0x08) + DELAY.format(l="b")        # link toggle level 0 wins over ch0 (1)
           + link_ld(0x00) + DELAY.format(l="c")        # link off: ch0 again
           + ctl_src(0x01, STOP) + DELAY.format(l="d") + "    HALT\n")  # ch0 stop: core 0 again
    pads, mon = await boot(dut, src)
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=2)
    ctl = mon.chq(is_ch(3))
    steps = [(ctl[0], 0, 1, "ch0 over core"), (ctl[1], 1, 0, "link over ch0"), (ctl[2], 0, 1, "link off: ch0 again"),
             (ctl[3], 1, 0, "ch0 stop: core again")]
    for c, old, new, tag in steps:
        assert (mon.pad(c, pin), mon.pad(c + 1, pin)) == (old, new), \
            f"{tag}: C={c}: pad {mon.pad(c, pin)}->{mon.pad(c + 1, pin)}, want {old}->{new}"
        assert mon.oe(c + 1, pin) == 1, f"{tag}: not driven"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_od_and_before_start(dut):
    """OD on uio: pad 0, oe = !q. OD on uo acts as push-pull. Before start (during the
    load) nothing is driven: uio_oe = 0, uo_out = 0xFF."""
    from chtb import Mon
    from test_rx import Pads, asm, load, reset
    words = [0xA5, 0x5A]
    src = (cfg_src(1, 13, b=3, mode=0, dir=1, il=1, od=1) + cfg_src(2, 3, b=3, mode=0, dir=1, il=1, od=1)
           + push_src(1, words[0], 1) + push_src(2, words[1], 1) + ctl_src(0x06, START) + "    HALT\n")
    await reset(dut)
    pads = Pads(dut, od=1 << 5)
    early = Mon(dut)
    await load(dut, pads, asm(src))
    early.stop()
    assert all(r["oe"] == 0 and r["uo"] == 0xFF for r in early.rows), "a pad was driven during the load"
    mon = Mon(dut)
    await until_commit(dut, mon, is_ch(3), settle=40)
    a = mon.chq(is_ch(3))[0]
    for k in range(8):
        e = a + 2 + 3 * k
        b1, b2 = (words[0] >> k) & 1, (words[1] >> k) & 1
        assert (mon.pad(e, 13), mon.oe(e, 13)) == (0, 1 - b1), f"OD uio bit {k}: pad/oe {(mon.pad(e, 13), mon.oe(e, 13))}"
        assert mon.pad(e, 3) == b2, f"OD on uo bit {k}: pad {mon.pad(e, 3)}, want push-pull {b2}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ round 2 checks

def fwd_probes(dut, c):
    """br: the Rs path of a CH op that commits at e + 1 (Rs forwarding, docs/channels.md section 4)."""
    dp = dut.DUT.datapath

    def br():
        if not int(dp.ch_cmt.value):
            return None
        rs = (int(dp.op_word.value) >> 6) & 7
        if int(dp.in_fire.value) and int(dp.in_fire_rs.value) == rs:
            return "fire"
        if int(dp.in_wr_v.value) and int(dp.in_rs.value) == rs:
            return "wr"
        if int(dp.refill_pend.value) and int(dp.stream_rs.value) == rs:
            return "refill"
        return "rf"
    return {"br": br, "run": lambda: sig(chan(dut, c), "run")}


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_ch_rs_forwarding(dut):
    """Section 4: CH ops read Rs with forwarding (same-clock IN sample, deferred IN
    write, OUTM refill). Old Rs differs from the new value in each case.
    WAIT: Rs mask 0x80 = TX ch7 (type D true: FIFO not full) -> true at the first check: the
    next op commits at C + 2 (D4, section 4; a CH op with no effect (CTL with mask 0) in the
    same place: C + 1 in a stream, C + 2 outside), and WTO = 0 (old Rs 0 would wait for the 256
    timeout). PUSH: the entry is 0x80 (old 0).
    CTL Rs 0x01 starts ch7 (old 0x03 or 0x00: stop wins or no start)."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    from chtb import Mon
    dp = dut.DUT.datapath
    tx7 = cfg_src(7, 2, b=2, mode=0, dir=1, il=1)
    ops = {"BASE": ("LDI  R1, 0\n    LDI  R4, 0x40\n", "CTL  R1, R0, R4", 0x80),
           "WAIT": ("LDI  R1, 0\n    LDI  R4, 0x40\n", "WAIT R1, R0, R4", 0x80),
           "PUSH": ("", "PUSH 7, R0, 0, 1", 0x80),
           "CTL": ("LDI  R1, 0x80\n", "CTL  R1, R0, R4", 0x01)}  # Rd = R4: CTL reads Rd (section 4), R0 is in flight
    seen = {k: set() for k in ops}
    base = {}
    for name, (setup, op, val) in ops.items():
        variants = [(rd, mid) for rd in (2, 3) for mid in ("", "    LDI  R5, 0x11\n")] + [("stream", "")]
        for rd, mid in variants:
            tail = f"    {op}\n    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n    HALT\n"
            if rd == "stream":
                src = (tx7 + f"    {setup}    LDI  R2, 0x55\n    LDI  R3, 3\n    LDI  R5, 0\n    LD   R0, [R5]\n"
                       + "    OUTM R2, R0, R3\n" * 8 + tail)
                await reset(dut)
                pads = Pads(dut)
                await load_dmem_pads(dut, pads, [0x11, val])
                await load(dut, pads, asm(src))
                mon = Mon(dut, fwd_probes(dut, 7))
            else:
                # IN shifts {pin, Rs[7:1]}: pin uio7 high gives 0x00 -> 0x80, low gives 0x03 -> 0x01.
                r0, lvl = (0x03, 0) if name == "CTL" else (0x00, 1)
                src = (tx7 + f"    {setup}    LDI  R0, {r0}\n    LDI  R2, 0xFF\n    LDI  R3, {rd}\n"
                       f"    IN   R2, R0, R3\n{mid}" + tail)
                pads, mon = await boot(dut, src, fwd_probes(dut, 7), host_oe=0x80, host_val=lvl << 7)
            await until_commit(dut, mon, lambda w: w == L2, timeout=600)
            tag = f"{name} {rd} mid={bool(mid)}"
            c = mon.commits(lambda w: w >> 12 == 0xF and w & 7 == {"WAIT": 4, "PUSH": 2, "CTL": 3, "BASE": 3}[name])[-1]
            seen[name].add(mon.rows[c - 1]["br"])
            l1, _, _ = wake_edges(mon)
            if name == "BASE":
                assert len(l1) == 1 and l1[0] - c in (1, 2), f"{tag}: fixture gap {l1} after C = {c}"
                base[(rd, mid)] = l1[0] - c
            elif name == "WAIT":
                assert l1 == [c + 2], f"{tag}: next op at {l1}, want C + 2 = {c + 2} (true at the first check)"
                assert int(dp.wto.value) == 0, f"{tag}: WTO = 1 (the WAIT timed out on the old Rs)"
            elif name == "PUSH":
                f = int(chan(dut, 7).f.value) & 0xFFFF
                assert f == 0x80, f"{tag}: entry {f:#x}, want 0x80"
            elif name == "CTL":
                assert mon.rows[c + 1]["run"] == 1, f"{tag}: ch7 not started by Rs = 0x01 (channel edge C + 1)"
            mon.stop()
            pads.stop()
    for name in ("WAIT", "PUSH", "CTL"):
        assert {"fire", "wr", "refill"} <= seen[name], f"{name}: forwarding paths hit {seen[name]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_nb_rcv_same_clock(dut):
    """D3 (section 2): NB = 1 sets L only on a real loss. Unit 2 done at X while unit 1 is
    still unread (uv = 1). RCV with channel edge Q (commit + 1) at X reads unit 1, unit 2 lands
    with uv = 1 and L = 0. Q at X + 1 is too late: L = 1 and RCV reads unit 2. Q before X: no loss."""
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(8, START)
           + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n    RCV  R4, 3, 0\n    HALT\n")
    u1, u2 = pattern(8, 41), pattern(8, 42)
    v1, v2 = unit_value(u1, 1), unit_value(u2, 1)
    assert v1 != v2, "fixture: units equal"
    pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(5), timeout=1000)
    ctl, rcv = mon.commits(is_ch(3))[0], mon.commits(is_ch(5))[0]
    mon.stop()
    pads.stop()
    for delta in (-1, 0, 1, 2):
        pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3), settle=0)
        assert mon.commits(is_ch(3)) == [ctl], "fixture: CTL commit moved"
        await clock_bits(dut, pads, mon, u1, 1, 2, 2)
        await clock_bits(dut, pads, mon, u2[:7], 1, 2, 2)
        set_uio(pads, SCK, 0)
        await tick(dut, 2)
        set_uio(pads, MOSI, u2[7])
        x = rcv + 1 - delta                    # RCV channel edge Q = commit + 1 = X + delta
        assert mon.e < x - 3, f"fixture: too late for X = {x}"
        while mon.e < x - 3:
            await tick(dut)
        set_uio(pads, SCK, 1)                  # S = e0 + 2, X = S + 1
        await until_commit(dut, mon, is_ch(5), settle=4)
        assert mon.commits(is_ch(5)) == [rcv] and (mon.rows[x - 1]["slot0"], mon.rows[x]["slot0"]) == (v1, v2), \
            "fixture: unit 2 not done at X"
        r4 = int(dut.DUT.datapath.regs.mem[4].value)
        last = mon.rows[-1]
        tag = f"RCV at X {delta:+d}"
        assert last["slot0"] == v2, f"{tag}: slot 0 {last['slot0']:#x}"
        assert r4 == (v1 if delta <= 0 else v2), f"{tag}: RCV read {r4:#x}"
        assert last["lflag"] == (1 if delta >= 1 else 0), f"{tag}: L = {last['lflag']}"
        assert last["uv"] == (1 if delta <= 0 else 0), f"{tag}: uv = {last['uv']}"
        mon.stop()
        pads.stop()


def cfga_only(*a, **k):
    return "".join(cfg_src(*a, **k).splitlines(True)[:5])


def cfgb_only(*a, **k):
    return "".join(cfg_src(*a, **k).splitlines(True)[5:])


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_cfg_clear_running(dut):
    """Section 4: CFGA / CFGB on a running channel: it stops, and the FIFO, the queue
    pointers, pv, uv, k and the flags clear at the commit edge C. The next unit is written at
    queue pointer 0 (RX) and FIFO slot 0 (TX). Gate GPOL = 1 (CS high = active)."""
    # RX: 8 channels on the same pins, N = 4, MODE 11, seen width 1: ch7 loses units (L = 1).
    rx = dict(cpin=SCK, gpin=CS, ge=1, gpol=1, nm1=3, msb=1, mode=3)
    src = "".join(cfg_src(c, MOSI, **rx) for c in range(8)) + ctl_src(0xFF, START)
    src += "    LDI  R5, 90\nd:\n    DJNZ R5, d\n" + cfga_only(7, MOSI, **rx)
    src += "    LDI  R5, 30\nd2:\n    DJNZ R5, d2\n" + ctl_src(0x80, START) + "    HALT\n"
    dp = dut.DUT.datapath
    probes = {**loss_probes(dut, 7), **store_probe(dut),
              "ch6": lambda: tuple(sig(chan(dut, 6), n) for n in ("k", "lp", "ls", "run", "pv", "uv")),
              "q7": lambda: (int(dp.chans.qc.value) >> (6 * 7)) & 0x3F,
              "qw7": lambda: (int(dp.chans.qw.value) >> (5 * 7)) & 0x1F}
    pads, mon = await boot(dut, src, probes, host_oe=0x1C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), settle=2)
    await clock_bits(dut, pads, mon, pattern(8, 60), 3, 3, 3)                # two slow units: no loss
    await tick(dut, 10)
    await clock_bits(dut, pads, mon, pattern(15, 61), 3, 1, 1, data_lead=0)  # units 4 clocks apart + k = 3
    await until_commit(dut, mon, is_ch(0), n=9, settle=2)
    c = mon.chq(is_ch(0))[8]
    b, a = mon.rows[c - 1], mon.rows[c]
    # U3: the cause 4 loss stops ch7 (3.2), so k = 0 before C (was k = 3); RX k at C: test_cfg_lp.
    assert b["k"] == 0 and b["lflag"] == 1 and b["q7"] == 3 and b["run"] == 1 and b["uv"] == 1 and b["ls"] == 1, \
        f"fixture: before CFGA k={b['k']} L={b['lflag']} queue={b['q7']} run={b['run']} uv={b['uv']} ls={b['ls']}"
    got = {k: a[k] for k in ("k", "uv", "pv", "lflag", "run", "q7", "qw7", "lp", "ls")}
    assert got == dict(k=0, uv=0, pv=0, lflag=0, run=0, q7=0, qw7=0, lp=1, ls=1), f"after CFGA at C = {c}: {got}"
    assert a["ch6"] == b["ch6"], f"CFGA of ch7 changed ch6 {b['ch6']} -> {a['ch6']}"  # U3: ch6 is stopped too (was k6 == 3)
    await lp_ack(dut, mon, 7)    # 3.5: units dropped, lp = 1; the restart needs the ACK (U6, forced here)
    await until_commit(dut, mon, is_ch(3), n=2, settle=2)
    set_uio(pads, CS, 0)         # GE = 1 restart point (3.4): gate inactive, then active
    await tick(dut, 3)
    set_uio(pads, CS, 1)
    await tick(dut, 3)
    await clock_bits(dut, pads, mon, pattern(4, 62), 3, 1, 1)
    await tick(dut, 12)
    after = mon.chq(is_ch(3))[1]
    w7 = [mon.rows[e]["wr"] for e in range(after, mon.e) if mon.rows[e]["wr"] is not None
          and mon.rows[e]["wr"] >> 5 == 7]
    assert w7[:1] == [7 << 5], f"ch7 writes after the restart {w7}, want pointer 0 first"
    mon.stop()
    pads.stop()

    # TX: N = 2, 34 pushes (queue 34). Rise 1 commits unit 0; the gate goes inactive inside it: L = 1 (section 2, Gate goes
    # inactive: "a sent unit was cut"). Gate active again, rise 2 commits unit 1: count 32, k = 1. Then CFGB.
    tx = dict(cpin=SCK, gpin=CS, ge=1, gpol=1, nm1=1, mode=1, dir=1, il=1)
    src = cfg_src(2, MISO, **tx) + "".join(push_src(2, (0x31 + 0x22 * i) & 0xFF, 1) for i in range(34)) + ctl_src(4, START)
    src += "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + cfgb_only(2, MISO, **tx) + push_src(2, 0xC6, 1) + "    HALT\n"
    h2 = chan(dut, 2)
    probes = {**tx_probes(dut, 2), "k": lambda: sig(h2, "k"), "run": lambda: sig(h2, "run")}
    pads, mon = await boot(dut, src, probes, host_oe=0x0C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), settle=4)
    for i in range(2):
        set_uio(pads, SCK, 1)
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        await tick(dut, 3)
        if i == 0:
            set_uio(pads, CS, 0)     # gate inactive after 1 of 2 bits: the unit is cut
            await tick(dut, 3)
            set_uio(pads, CS, 1)
            await tick(dut, 3)
    await until_commit(dut, mon, is_ch(1), n=2, settle=3)
    c = mon.chq(is_ch(1))[1]
    b, a = mon.rows[c - 1], mon.rows[c]
    assert (b["fc"], b["lflag"], b["run"]) == (32, 1, 1), f"fixture: before CFGB {b}"  # L from the cut unit; TX k is not in the spec
    assert (a["fc"], a["lflag"], a["k"], a["run"], a["ur"]) == (0, 0, 0, 0, 0), f"after CFGB at C = {c}: {a}"
    assert mon.oe(c, MISO) == 1 and mon.oe(c + 1, MISO) == 0, "MISO not released at C + 1"
    await until_commit(dut, mon, is_ch(2), n=6, settle=3)
    f = int(h2.f.value)
    assert (f & 0xFF, mon.rows[-1]["fc"]) == (0xC6, 1), f"push after CFGB: slot 0 {f & 0xFF:#x}, count {mon.rows[-1]['fc']}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_gate_off_mid_unit(dut):
    """Section 2: TX gate inactive drops the unit in the shifter. CS rises after bits 0..2 of
    0xB4 (MSB first): bit 3 (1) never goes out. The next CS fall: A = S, bit 0 of the next
    entry 0x6D (0) on the pad at A + 2, then its bits on each rise (S + 2)."""
    c, il = 1, 1
    src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=il)
           + push_src(c, 0xB4, 1) + push_src(c, 0x6D, 1) + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3))
    w0, w1 = send_order(0xB4, 8, 1), send_order(0x6D, 8, 1)
    set_uio(pads, CS, 0)
    a1 = mon.e + 2
    await tick(dut, 4)
    seg = [(a1 + 2, w0[0])]
    for j in (1, 2):
        set_uio(pads, SCK, 1)
        seg.append((mon.e + 4, w0[j]))
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        await tick(dut, 3)
    set_uio(pads, CS, 1)
    up = mon.e
    await tick(dut, 10)
    check_wave(mon, MISO, expect_wave(seg), a1 + 2, up + 3, "frame 1")
    assert all(mon.oe(e, MISO) == 0 for e in range(up + 3, mon.e)), "MISO driven after CS high"
    set_uio(pads, CS, 0)
    a2 = mon.e + 2
    await tick(dut, 4)
    seg = [(a2 + 1, il), (a2 + 2, w1[0])]
    for j in range(1, 8):
        set_uio(pads, SCK, 1)
        seg.append((mon.e + 4, w1[j]))
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        await tick(dut, 3)
    check_wave(mon, MISO, expect_wave(seg), a2 + 1, mon.e, "frame 2")
    assert mon.rows[-1]["fc"] == 0, "0x6D not popped by the first rise"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_modes_widths(dut):
    """TX clock modes (section 5) for MODE 10, 11 and N = 1, 15, 16: after CTL start at A
    bit 0 is on the pad at A + 2; MODE edge i seen at S puts bit i of the stream (units back
    to back, then IL) on the pad at S + 2. The idle unit is committed by edge 2N + 1: UR at
    its S + 1 (D1)."""
    c, il = 6, 0
    for mode, n in ((2, 8), (3, 8), (1, 1), (1, 15), (1, 16)):
        nb = (n + 7) // 8
        mask = (1 << n) - 1
        w = [(0x9C3E_71A5 >> (32 - n)) & mask if n < 32 else 0x9C3E_71A5, 0x5A17_C3E9 & mask]
        if n == 1:
            w = [1, 0]
        src = (cfg_src(c, MISO, cpin=SCK, nm1=n - 1, msb=0, mode=mode, dir=1, il=il)
               + push_src(c, w[0], nb) + push_src(c, w[1], nb) + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x08, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        a = mon.chq(is_ch(3))[0]
        bits = send_order(w[0], n, 0) + send_order(w[1], n, 0) + [il] * 4
        seg, e0s, level = [(a + 2, bits[0])], [], 0
        while len(e0s) < 2 * n + 2:
            level ^= 1
            set_uio(pads, SCK, level)
            if mode == 3 or (mode == 1) == (level == 1):
                e0s.append(mon.e)
                seg.append((mon.e + 4, bits[len(e0s)]))
            await tick(dut, 3)
        await tick(dut, 4)
        tag = f"MODE {mode} N = {n}"
        check_wave(mon, MISO, expect_wave(seg), a + 2, mon.e, tag)
        assert mon.rises("ur") == [e0s[2 * n] + 3], f"{tag}: UR at {mon.rises('ur')}, want {e0s[2 * n] + 3}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_ctl_restart_and_clear(dut):
    """CTL start on a running channel (restart) at C drops a partial unit (section 2): TX q =
    IL at C (pad C + 1), then bit 0 of the next entry on the pad at C + 2; RX k = 0 and the
    partial is not written. CTL clear at C clears uv, L (RX NB = 1) and UR, L (TX) (section 4, CTL: "[2] clear uv, L, UR").
    RX L: a unit overwritten in slot 0 (section 2, RX unit done, NB = 1). TX L: a queued unit cut by the gate (section 2,
    Gate goes inactive: "L <- 1 (a sent unit was cut)")."""
    src = (cfg_src(1, MISO, cpin=SCK, nm1=7, msb=1, mode=1, dir=1, il=1) + push_src(1, 0xB4, 1)
           + push_src(1, 0x6D, 1) + cfg_src(2, MOSI, cpin=SCK, nm1=7, msb=1, mode=1)
           + ctl_src(0x06, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + ctl_src(0x06, START) + "    HALT\n")
    probes = {**tx_probes(dut, 1), **rx_probes(dut, 2)}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=2)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)
    set_uio(pads, SCK, 0)
    await until_commit(dut, mon, is_ch(3), n=2, settle=4)
    c = mon.chq(is_ch(3))[1]
    assert mon.rows[c - 1]["k"] == 3 and mon.rows[c]["k"] == 0, "RX partial not dropped at C"
    w1 = send_order(0x6D, 8, 1)
    assert (mon.pad(c + 1, MISO), mon.pad(c + 2, MISO)) == (1, w1[0]), \
        f"TX restart: pad at C+1, C+2 = {mon.pad(c + 1, MISO)}, {mon.pad(c + 2, MISO)}, want IL 1, {w1[0]}"
    bits = pattern(8, 71)
    e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
    await tick(dut, 6)
    assert mon.rises("pv") == [e0[-1] + 3] and mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits, 1), \
        "RX after restart: the unit is not the 8 new bits"
    seg = [(c + 2, w1[0])] + [(e0[j - 1] + 4, w1[j]) for j in range(1, 8)]
    check_wave(mon, MISO, expect_wave(seg), c + 2, e0[-1] + 4, "TX after restart")
    mon.stop()
    pads.stop()

    # CTL clear: ch3 RX NB = 1 (uv = 1, L = 1), ch5 TX period empty (UR = 1), ch6 TX clock mode with the gate CS (active
    # low, active from the start): CS rises after 3 of the 8 bits of its queued unit (L = 1).
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=3, msb=1, mode=1, nb=1) + cfg_src(5, 2, b=2, mode=0, dir=1)
           + cfg_src(6, 3, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=1) + push_src(6, 0x5C, 1)
           + ctl_src(0x68, START) + "    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(0x68, CLR) + "    HALT\n")
    h3, h5, h6 = chan(dut, 3), chan(dut, 5), chan(dut, 6)
    probes = {"uv": lambda: sig(h3, "uv"), "l3": lambda: sig(h3, "lflag"), "ur5": lambda: sig(h5, "ur"),
              "l6": lambda: sig(h6, "lflag")}
    pads, mon = await boot(dut, src, probes, host_oe=0x1C, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=4)
    await clock_bits(dut, pads, mon, pattern(8, 72)[:3], 1, 2, 2)
    set_uio(pads, CS, 1)             # ch6: gate inactive after 3 of 8 bits
    await tick(dut, 2)
    await clock_bits(dut, pads, mon, pattern(8, 72)[3:], 1, 2, 2)
    await until_commit(dut, mon, is_ch(3), n=2, settle=2)
    c = mon.chq(is_ch(3))[1]
    keys = ("uv", "l3", "ur5", "l6")
    assert [mon.rows[c - 1][k] for k in keys] == [1] * 4, f"fixture: before CTL clear {mon.rows[c - 1]}"
    assert [mon.rows[c][k] for k in keys] == [0] * 4, f"CTL clear at C = {c}: {mon.rows[c]}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_push_to_rx_ignored(dut):
    """Section 4: PUSH to an RX channel is ignored: slot 0, uv and L do not change, and RCV
    reads the received unit."""
    bits = pattern(8, 81)
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(8, START) + """
    LDI  R1, 8
    LDI  R2, 0
    LDI  R3, 0
    WAIT R1, R2, R3
    LDI  R4, 0xE7
    PUSH 3, R4, 0, 1
    RCV  R5, 3, 0
    HALT
""")
    pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    await clock_bits(dut, pads, mon, bits, 1, 2, 2)
    await until_commit(dut, mon, is_ch(5))
    p = mon.chq(is_ch(2))[0]
    assert (mon.rows[p]["slot0"], mon.rows[p]["uv"], mon.rows[p]["lflag"]) == (unit_value(bits, 1), 1, 0), \
        f"PUSH to RX changed the channel: {mon.rows[p]}"
    assert int(dut.DUT.datapath.regs.mem[5].value) == unit_value(bits, 1), "RCV after PUSH"
    mon.stop()
    pads.stop()


async def wait_tx_case(dut, pre, mp, ms, rd, drive, tag, host_val):
    pads, mon = await boot(dut, wait_src(pre, mp, ms, rd), tx_probes(dut, 2), host_oe=0x1C, host_val=host_val)
    await until_commit(dut, mon, is_ch(4))
    x = await drive(pads, mon)
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, w = wake_edges(mon)
    assert l1 == [x + 2] and l2 == [x + 5], f"{tag}: ops at {l1} {l2}, want X + 2 = {x + 2}, X + 5 (WAIT {w})"
    assert int(dut.DUT.datapath.wto.value) == 0, f"{tag}: WTO"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_tx_types(dut):
    """WAIT on TX types (section 4): E = FIFO empty and no data unit shifting (true at the
    peek of the next unit with an empty FIFO, S + 1 of the 8th rise), A (gate on at S), I (gate
    off at S). Next op at X + 2. TX F (count > 0) cannot become true while the core waits: only
    the core PUSHes (the host WRITE is removed, U9)."""
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=1)
    hi = 1 << (CS - 8)

    async def eight_rises(pads, mon):
        set_uio(pads, CS, 0)
        await tick(dut, 4)
        for _ in range(8):
            set_uio(pads, SCK, 1)
            e = mon.e
            await tick(dut, 3)
            set_uio(pads, SCK, 0)
            await tick(dut, 3)
        return e + 3

    async def cs(level):
        async def f(pads, mon):
            set_uio(pads, CS, level)
            return mon.e + 2
        return f

    await wait_tx_case(dut, tx + push_src(2, 0xC3, 1) + ctl_src(4, START), 0x04, 0, 0o01, eight_rises, "TX E", hi)
    await wait_tx_case(dut, tx + ctl_src(4, START), 0, 0x04, 0o20, await cs(0), "TX A", hi)
    await wait_tx_case(dut, tx + ctl_src(4, START), 0, 0x04, 0o30, await cs(1), "TX I", 0)


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_se0_and_frames(dut):
    """Period RX (section 2). SE = 0 starts at A as if a data edge came at A: sample j at
    A + half + B*j, done at X = A + half + B*(N-1). A data edge in the clock of a due sample:
    the sample reads the new level and the schedule does not relock (next sample at S + B).
    SE = 1 frames back to back (stop bit, then the next start edge at once)."""
    c, pin, b = 4, 12, 8
    half = b >> 1
    # SE = 0, N = 8, lattice data: bit j in s1 from A + B*j.
    byte = 0xB6
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=0) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=(byte & 1) << 4)
    await until_commit(dut, mon, is_ch(3), settle=0)
    a = mon.chq(is_ch(3))[0]
    for j in range(1, 8):
        while mon.e < a + b * j - 2:
            await tick(dut)
        set_uio(pads, pin, (byte >> j) & 1)
    await tick(dut, 3 * b)
    x = a + half + b * 7
    assert mon.rises("pv") == [x], f"SE=0: done at {mon.rises('pv')}, want A + half + B*(N-1) = {x}"
    assert mon.rows[x]["slot0"] == byte, f"SE=0: unit {mon.rows[x]['slot0']:#x}"
    mon.stop()
    pads.stop()

    # Edge in a due-sample clock: N = 4, bits 1, 0, 1, 1. Sample 2 is due at A + half + 2B;
    # the change to bit 2 is in s1 from A + half + 2B - 1. No relock: sample 3 at A + half + 3B.
    # The old expectation (relock, sample 3 at S + half) read bit 2 twice (0x55 -> 0xA9 in test_period_rx_edge_at_sample).
    bits = [1, 0, 1, 1]
    src = cfg_src(c, pin, b=b, nm1=3, msb=0, mode=0, se=0) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=1 << 4)
    await until_commit(dut, mon, is_ch(3), settle=0)
    a = mon.chq(is_ch(3))[0]
    for j, s_ in ((1, a + b), (2, a + half + 2 * b - 1)):
        while mon.e < s_ - 2:
            await tick(dut)
        set_uio(pads, pin, bits[j])
    await tick(dut, 3 * b)
    x = a + half + 3 * b
    assert mon.rises("pv") == [x], f"due-sample edge: done at {mon.rises('pv')}, want A + half + 3B = {x} (not relocked {a + half + 2 * b - 1 + half})"
    assert mon.rows[x]["slot0"] == unit_value(bits, 0), f"due-sample edge: unit {mon.rows[x]['slot0']:#x}, sample 2 must read the new level"
    mon.stop()
    pads.stop()

    # SE = 1 back to back.
    d1, d2 = 0x4D, 0xB2
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3))
    e0 = await uart_send(dut, pads, pin, [0] + send_order(d1, 8, 0) + [1] + [0] + send_order(d2, 8, 0) + [1, 1], b)
    await tick(dut, 4)
    e = e0 + 2
    want = [e + half + b * 9, e + 10 * b + half + b * 9]  # U2: X is the stop sample
    assert mon.rises("pv") == want, f"SE=1 back to back: done at {mon.rises('pv')}, want {want}"
    assert [mon.rows[x]["slot0"] for x in want] == [d1, d2], "SE=1 back to back: units"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rx_drive_phases(dut):
    """Section 5: CPIN edges at other phases of the clock (0.1, 0.35, 0.6, 0.85 T after a clock
    edge) and half periods of 1.25, 2 and 2.5 T. MODE 11, N = 4: each edge driven between
    clock edges e0 and e0 + 1 is counted once (S = e0 + 2); unit done at X = e0 + 3."""
    from cocotb.triggers import Timer
    c, t_clk = 0, 10_000  # ns
    for half in (1.25, 2.0, 2.5):
        for phase in (0.1, 0.35, 0.6, 0.85):
            src = cfg_src(c, MOSI, cpin=SCK, nm1=3, msb=1, mode=3, nb=1) + ctl_src(1, START) + "    HALT\n"
            pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
            await until_commit(dut, mon, is_ch(3))
            bits, e0s, level = [1, 0, 1, 1, 0, 1, 1, 0], [], 0
            await Timer(round(phase * t_clk) - 1, unit="ns")   # now at e + phase
            for b in bits:
                # RX samples MOSI at the first clock edge after the SCK edge: hold 1.1 T.
                await Timer(round(1.1 * t_clk), unit="ns")
                set_uio(pads, MOSI, b)
                await Timer(round((half - 1.1) * t_clk), unit="ns")
                level ^= 1
                set_uio(pads, SCK, level)
                e0s.append(mon.e)
            await tick(dut, 6)
            tag = f"half {half} phase {phase}"
            for u in range(2):
                x, want = e0s[4 * u + 3] + 3, unit_value(bits[4 * u:4 * u + 4], 1)
                assert (mon.rows[x - 1]["k"], mon.rows[x]["k"], mon.rows[x]["slot0"]) == (3, 0, want), \
                    f"{tag} unit {u}: k {mon.rows[x - 1]['k']}->{mon.rows[x]['k']}, slot 0 {mon.rows[x]['slot0']:#x} at X = {x}, want {want:#x}"
            mon.stop()
            pads.stop()


# ------------------------------------------------------------------ round 3 checks

async def flush_case(dut, tag, words, push, after=0, n=8, il=1, gated=False, fb=False, offset=None, c_known=None):
    """TX MODE rise, MSB first. `words` queued, CTL start, `after` rises, CTL flush at C,
    then (push) one PUSH. Then rises to the end. The stream (one bit per rise) comes from the
    flush rule of section 2, not from the RTL. offset: the first rise has its MODE-edge clock
    end at C - offset (S + 1 = C - offset), C = c_known from a run without the alignment."""
    c = 1
    src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=int(gated), gpol=0, nm1=n - 1, msb=1, mode=1, dir=1, il=il, fb=int(fb))
           + "".join(push_src(c, w, 1) for w in words) + ctl_src(1 << c, START)
           + "    LDI  R5, 100\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, FLUSH)
           + (push_src(c, push, 1) if push is not None else "") + "    HALT\n")
    pads, mon = await boot(dut, src, {**tx_probes(dut, c), "pk": lambda: sig(chan(dut, c), "pk")},
                           host_oe=0x0C, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    a = mon.chq(is_ch(3))[0]
    rises, seg = [], []
    idle, new = [il] * n, (send_order(push, n, 1) if push is not None else [])
    # Units that the flush must leave whole: committed at or before C.
    if offset is None:
        whole = after // n + (1 if after % n else 0)
    else:
        whole = 1 if offset >= 0 else 0
    stream = [b for w in words[:whole] for b in send_order(w, n, 1)] + idle + new + [il] * (2 * n + 4)
    if offset is not None and offset >= 0 and n > 1:
        # The unit of the commit edge is whole and nothing is peeked: no forced idle unit.
        stream = send_order(words[0], n, 1) + new + [il] * (2 * n + 4)

    async def rise():
        set_uio(pads, SCK, 1)
        rises.append(mon.e)
        i = len(rises)
        if not (fb and i % n == 0):
            seg.append((mon.e + 4, i))
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        if fb and i % n == 0:
            seg.append((mon.e + 4, i))
        await tick(dut, 5)

    if offset is not None:
        while mon.e < c_known - offset - 3:
            await tick(dut)
        await rise()
    for _ in range(after):
        await rise()
    cf = (await until_commit(dut, mon, is_ch(3), n=2))[1] + 1    # channel edge Q of the flush
    if offset is not None:
        assert cf == c_known, f"{tag}: fixture: flush moved"
    await until_commit(dut, mon, lambda w: w == 0x4000)
    total = whole * n + n + len(new) + 2
    while len(rises) < total:
        await rise()
    first = send_order(words[0], n, 1)[0]
    levels = [(a + 2, first)] + [(e, stream[i]) for e, i in seg]
    if offset is None or offset < 0:
        assert mon.rows[cf - 1]["pk"] == 1, f"{tag}: fixture: no peeked unit at the flush"
        # Before the flush the pad shows bit 0 of the peeked unit; from C + 1 it shows IL.
        pre = send_order(words[whole], n, 1)[0]
        levels = [(e, pre if i == whole * n and e <= cf else v) for (e, v), (_, i) in
                  zip(levels, [(0, 0)] + seg)] + [(cf + 1, il)]
        levels.sort(key=lambda x: x[0])
    check_wave(mon, MISO, expect_wave(levels), a + 2, mon.e, tag)
    # UR rises once, at the commit edge (S + 1) of the first idle unit.
    i_ur = next(i for i in range(0, len(stream), n) if i >= whole * n and stream[i:i + n] == idle)
    assert mon.rises("ur") == [rises[i_ur] + 3], f"{tag}: UR at {mon.rises('ur')}, want {rises[i_ur] + 3}"
    mon.stop()
    pads.stop()
    return cf


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_flush_peeked(dut):
    """CTL flush with a peeked TX unit (section 2, Flush): the peeked unit becomes an idle
    unit (IL on the pad at C + 1, UR at its commit edge); a PUSH after the flush goes out
    whole as the next unit. In the commit clock the committed unit stays whole. N = 1 on a
    MODE edge: the old unit is whole, the unit peeked in that clock becomes idle."""
    errs = []

    async def run(*a, **k):
        try:
            return await flush_case(dut, *a, **k)
        except AssertionError as e:
            errs.append(str(e).split("; edges")[0])
    for gated in (False, True):
        for push in (None, 0xCA):
            await run(f"gated={gated} push={push}", [0x35], push, gated=gated)
    await run("A=0x80 B=0x01, IL=0", [0x80], 0x01, il=0)
    for fb in (False, True):
        await run(f"peek after a whole unit fb={fb}", [0xD2, 0x35], 0xCA, after=8, fb=fb)
    await run("FB first unit", [0x35], 0xCA, fb=True)
    cf = await run("N=1", [0, 0], 0, n=1)
    cf8 = await run("N=8 align", [0x35], 0xCA)
    for off in (-1, 0, 1):
        await run(f"N=8 flush {off:+d} from the commit edge", [0x35], 0xCA, offset=off, c_known=cf8 or 0)
    await run("N=1 flush on a MODE edge", [0, 0], 0, n=1, offset=0, c_known=cf or 0)
    for e in errs:
        dut._log.error(f"FLUSH {e}")
    assert not errs, f"{len(errs)} flush cases fail, first: {errs[0]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_tx_flush_gate_off_pd(dut):
    """Flush at C with the gate inactive (section 2): nothing is peeked, so a later PUSH is
    the first unit, whole, no UR. PD = 1: the pad shows the old head to C + 1, IL from C + 2,
    and bit 0 of a new entry from P + 2."""
    c, il = 1, 1
    for pd in (0, 1):
        src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=il, pd=pd)
               + push_src(c, 0x35, 1) + ctl_src(1 << c, START) + ctl_src(1 << c, FLUSH)
               + "    LDI  R4, 0x4A\n" * 4 + f"    PUSH {c}, R4, 0, 1\n    HALT\n")
        pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, lambda w: w == 0x4000, settle=6)
        st, cf = mon.chq(is_ch(3))
        p = mon.chq(is_ch(2))[-1]
        if pd:
            want = expect_wave([(st + 2, 0), (cf + 2, il), (p + 2, 0)])  # 0x35 and 0x4A start with 0
            check_wave(mon, MISO, want, st + 2, mon.e, "PD flush")
        else:
            assert all(mon.oe(e, MISO) == 0 for e in range(st, mon.e)), "MISO driven with the gate off"
        set_uio(pads, CS, 0)
        a = mon.e + 2
        await tick(dut, 6)
        bits, seg = send_order(0x4A, 8, 1), [(a + 2, 0)]
        for j in range(1, 8):
            set_uio(pads, SCK, 1)
            seg.append((mon.e + 4, bits[j]))
            await tick(dut, 3)
            set_uio(pads, SCK, 0)
            await tick(dut, 3)
        check_wave(mon, MISO, expect_wave(seg), a + 2, mon.e, f"pd={pd} unit after the flush")
        assert not mon.rises("ur"), f"pd={pd}: UR"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wto_set_and_clear(dut):
    """Section 4: WTO <- 1 when the timeout ends a WAIT, WTO <- 0 when a condition ends it,
    also when it is true at the commit. JC 30 after each WAIT: timeout (fall through), true
    at the commit (jump), timeout (fall through), stall ended by a condition (jump)."""
    src = cfg_src(7, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1) + ctl_src(0x80, START)
    src += "    LDI  R1, 0\n    LDI  R2, 0x80\n    LDI  R7, 30\n"
    # Rd: [7:6] timeout 256 / 4096; Rs type I (3) is true with CS high, A (2) is not; 6 = never.
    for k, rd in enumerate((0x76, 0x5E, 0x76, 0x96), 1):
        src += f"    LDI  R3, {rd}\n    WAIT R1, R2, R3\n    JC   R7, j{k}\n    LDI  R6, {k}\nj{k}:\n"
    pads, mon = await boot(dut, src + "    HALT\n", host_oe=0x1C, host_val=1 << (CS - 8))
    w = await until_commit(dut, mon, is_ch(4), n=4, timeout=3000, settle=30)
    assert not mon.commits(lambda x: x == 0x4000), "fixture: the fourth WAIT did not stall"
    set_uio(pads, CS, 0)
    x = mon.e + 2
    await until_commit(dut, mon, lambda v: v == 0x4000)
    jc = mon.commits(lambda v: v >> 8 == 0x9E)                # JC R7
    assert len(jc) == 4 and jc[0] == w[0] + 256 + 2 and jc[2] == w[2] + 256 + 2 and jc[3] == x + 2, \
        f"fixture: JC edges {jc}, WAIT {w}, X {x}"
    assert jc[1] - w[1] <= 2, f"fixture: the second WAIT stalled: {w[1]} -> {jc[1]}"
    r6 = [v & 0xFF for v in (r["cmt"] for r in mon.rows) if v is not None and v >> 8 == 0x06]
    assert r6 == [1, 3], f"fall-throughs {r6}, want [1, 3] (WTO 1, 0, 1, 0)"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_latched_rs_forwarding(dut):
    """A WAIT that stalls keeps the forwarded Rs mask (section 4). Old Rs = 0, new Rs = 0x80,
    Rp = 0, type A on ch7 (gate CS), timeout 4096. CS falls about 20 clocks after the commit:
    A is true from X = S, next ops at X + 2 and X + 5, WTO = 0."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    from chtb import Mon
    pre = (cfg_src(7, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1) + ctl_src(0x80, START)
           + "    LDI  R1, 0\n    LDI  R4, 0x90\n")
    tail = "    WAIT R1, R0, R4\n    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n    HALT\n"
    seen = set()
    for rd in (2, 3, "stream"):
        for mid in ("", "    LDI  R5, 0x11\n") if rd != "stream" else ("",):
            await reset(dut)
            pads = Pads(dut)
            pads.drive(host_oe=0x84, host_val=0x84)           # uio7 high for IN, CS high
            if rd == "stream":
                await load_dmem_pads(dut, pads, [0x11, 0x80])
                pads.drive(host_oe=0x84, host_val=0x84)
                src = pre + "    LDI  R2, 0x55\n    LDI  R3, 3\n    LDI  R5, 0\n    LD   R0, [R5]\n" + "    OUTM R2, R0, R3\n" * 8
            else:
                src = pre + f"    LDI  R0, 0\n    LDI  R2, 0xFF\n    LDI  R3, {rd}\n    IN   R2, R0, R3\n" + mid
            await load(dut, pads, asm(src + tail))
            mon = Mon(dut, fwd_probes(dut, 7))
            w = (await until_commit(dut, mon, is_ch(4), settle=20))[0]
            seen.add(mon.rows[w - 1]["br"])
            tag = f"{rd} mid={bool(mid)} path={mon.rows[w - 1]['br']}"
            assert not wake_edges(mon)[0], f"{tag}: fixture: the WAIT did not stall"
            set_uio(pads, CS, 0)
            x = mon.e + 2
            await until_commit(dut, mon, lambda v: v == L2, timeout=4400)
            l1, l2, _ = wake_edges(mon)
            assert (l1, l2) == ([x + 2], [x + 5]), f"{tag}: ops at {l1} {l2}, want {x + 2}, {x + 5}"
            assert int(dut.DUT.datapath.wto.value) == 0, f"{tag}: WTO = 1"
            mon.stop()
            pads.stop()
    assert {"fire", "wr", "refill"} <= seen, f"forwarding paths hit {seen}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_cfg_clears_rest(dut):
    """Section 4: CFGA and CFGB also clear pv and UR. U4 (3.5): the read pointer is kept,
    qw <- qr + f (f = 0, no message in flight). ch7 (lowest
    priority of 8) has one entry read (qr = 1), then two units 4 clocks apart on all
    channels: unit 1 waits in pv, unit 2 is dropped (cause 4, lp). The CFG commits then.
    U3 (3.5): units were dropped, so lp stays 1 and ls = 1 after C (was: Lnext cleared); the
    restart needs lp cleared (U6 ACK, forced here) and the CTL start (rq). After it: the old
    unit is never written, and the next entry is at pointer qr = 1. The entry read of ch7 is a
    forced link message of 1 unit and its ACK (U4 style)."""
    rx = dict(cpin=SCK, nm1=3, msb=1, mode=3)
    h7, dp = chan(dut, 7), dut.DUT.datapath
    for fn, only in ((0, cfga_only), (1, cfgb_only)):
        src = "".join(cfg_src(c, MOSI, **rx) for c in range(8)) + ctl_src(0xFF, START)
        src += "    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + only(7, MOSI, **rx)
        src += "    LDI  R5, 40\nd2:\n    DJNZ R5, d2\n" + ctl_src(0x80, START) + "    HALT\n"
        probes = {**loss_probes(dut, 7), **store_probe(dut),
                  "qr7": lambda: (int(dp.chans.qr.value) >> 35) & 0x1F}
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        cf = (await until_commit(dut, mon, is_ch(fn), n=9))[8] + 1    # channel edge Q
        mon.stop()
        pads.stop()
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        u = pattern(8, 91)  # two 4-bit units; a message takes every stored unit, so send it after unit 1
        await clock_bits(dut, pads, mon, u[:4], 3, 3, 3)
        await tick(dut, 14)
        await lk(dut, mon, lk_st=1, lk_stc=7)
        await tick(dut, 4)
        await lk(dut, mon, lk_ack=1)
        await clock_bits(dut, pads, mon, u[4:], 3, 3, 3)
        await tick(dut, 14)
        assert mon.e < cf - 12, "fixture: too late"
        while mon.e < cf - 12:
            await tick(dut)
        await clock_bits(dut, pads, mon, [1, 0, 1, 1, 0, 1, 1, 0], 3, 1, 1, data_lead=0)  # X = C - 6, C - 2
        await tick(dut, 20)
        b, a = mon.rows[cf - 1], mon.rows[cf]
        tag = "CFGA" if fn == 0 else "CFGB"
        assert mon.chq(is_ch(fn))[8] == cf, "fixture: CFG moved"
        keys = ("pv", "lp", "ls", "qr7")
        assert [b[k] for k in keys] == [1, 1, 1, 1], f"{tag}: fixture: before C {[b[k] for k in keys]}"
        assert [a[k] for k in keys] == [0, 1, 1, 1], f"{tag}: after C: pv, lp, ls, qr = {[a[k] for k in keys]}"
        await lp_ack(dut, mon, 7)
        await until_commit(dut, mon, is_ch(3), n=2)
        new = pattern(4, 93)
        await clock_bits(dut, pads, mon, new, 3, 3, 3)
        await tick(dut, 16)
        w7 = [mon.rows[e]["wr"] for e in range(cf, mon.e) if mon.rows[e]["wr"] is not None and mon.rows[e]["wr"] >> 5 == 7]
        assert w7 == [(7 << 5) | 1], f"{tag}: ch7 writes after C {w7}, want only pointer qr = 1"
        assert store_data(dut, 7, 1) == unit_value(new, 1), f"{tag}: entry {store_data(dut, 7, 1):#x}"
        mon.stop()
        pads.stop()

        # UR: ch2 TX with an empty FIFO; the first rise commits an idle unit.
        tx = dict(cpin=SCK, nm1=7, mode=1, dir=1, il=1)
        src = cfg_src(2, MISO, **tx) + ctl_src(4, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + only(2, MISO, **tx) + "    HALT\n"
        pads, mon = await boot(dut, src, tx_probes(dut, 2), host_oe=0x08, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, SCK, 1)
        c = (await until_commit(dut, mon, is_ch(fn), n=2))[1] + 1    # channel edge Q
        assert (mon.rows[c - 1]["ur"], mon.rows[c]["ur"]) == (1, 0), f"{tag}: UR {mon.rows[c - 1]['ur']}->{mon.rows[c]['ur']} at C"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_core_write_while_owned(dut):
    """Section 7: a core write to a pad that a channel or the link owns does not change the
    pad, and shows on release (C + 1). Core 0, owner 0, PSET 1 while owned, release: 1."""
    for pin in (2, 12, 15):  # pin 15: the link owns uio7 (6.1), level 0 at enable
        pset = f"    LDI  R5, {pin | (pin << 4)}\n    LDI  R4, 1\n"
        if pin == 15:
            who, on, off = "link", link_ld(0x08), link_ld(0x00)
        else:
            who, on, off = "ch0", cfg_src(0, pin, b=2, mode=0, dir=1, il=0) + ctl_src(1, START), ctl_src(1, STOP)
        src = (pset + "    PSET R5, 0, R4\n" + on + DELAY.format(l="a") + pset + "    PSET R5, 1, R4\n"
               + DELAY.format(l="b") + off + DELAY.format(l="c") + "    HALT\n")
        pads, mon = await boot(dut, src, {"core": lambda p=pin: (int(dut.DUT.datapath.uo_q.value) | int(dut.DUT.datapath.uio_q.value) << 8) >> p & 1})
        await until_commit(dut, mon, lambda w: w == 0x4000)
        c1, c2 = mon.chq(is_ch(3))
        up = [e for e in mon.rises("core") if c1 < e < c2]
        assert len(up) == 1, f"{who} pin {pin}: core state written at {up} while owned, want one edge"
        got = [mon.pad(e, pin) for e in range(c1, c2 + 1)]
        assert not any(got), f"{who} pin {pin}: pad changed while owned: edge {c1 + got.index(1)}"
        assert all(mon.pad(e, pin) == 1 for e in range(c2 + 1, mon.e)), f"{who} pin {pin}: core 1 not shown from C + 1 = {c2 + 1}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_se0_no_edges(dut):
    """Section 2: SE = 0 starts at A as if a data edge came at A, so the first sample ends at
    A + half and sample N-1 at A + half + B*(N-1) = A + 4 + 56 = A + 60. Pin at 1 from before
    A: no data edge at all, unit 0xFF. The next unit follows 8 * 8 clocks later."""
    src = cfg_src(4, 12, b=8, nm1=7, msb=0, mode=0, se=0) + ctl_src(1 << 4, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, 4), host_oe=0x10, host_val=0x10)
    a = (await until_commit(dut, mon, is_ch(3)))[0] + 1    # A = channel edge Q
    await tick(dut, 140)
    assert mon.rises("pv") == [a + 60, a + 124], f"units at {[e - a for e in mon.rises('pv')]} after A, want 60, 124"
    assert mon.rows[a + 60]["slot0"] == 0xFF, f"unit {mon.rows[a + 60]['slot0']:#x}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ interlock (docs/isa.md, Register file)

ARCH = "uo_q uio_q oe_q halted wto wt_on wt_mp wt_ms wt_tp wt_ts".split()  # RX/host-read state removed (U9)
CH_ARCH = "run dir dpin cpin gpin ge gpol b nm1 msb mode se il od nb pd wl ld fb fc".split()


def raw(word):
    """A word the assembler has no mnemonic for, as a placeholder LDI R7 that run_il patches."""
    return f"RAW {word:#x}"


async def run_il(dut, src, clocks, dmem=(0x11, 0xC6, 0x37, 0x58, 0x99, 0x6A, 0x2D, 0xE1), settle=0, ev=()):
    """Load and run src (one op per line, or RAW words). ev = [(monitor edge, uio pin, level)]. Returns (commits, state, rows):
    commits = [(clock, address, word)] of every op that executes (do_one or do_start)."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    from chtb import Mon
    words, plain = [], []
    for line in src.splitlines():
        t = line.strip()
        if t.startswith("HRDY"):                # no mnemonic in the assembler
            t = raw(0xB001 | int(t[-1]) << 9)
        if t.startswith("RAW"):
            words.append(int(t.split()[1], 16))
            plain.append("    LDI  R7, 0")
        else:
            words.append(None)
            plain.append(line)
    ws = asm("\n".join(plain) + "\n")
    k = 0
    for w, line in zip(words, plain):
        t = line.split("#")[0].strip()
        if not t or t.endswith(":"):
            continue
        if w is not None:
            ws[k] = w
        k += 1
    assert k == len(ws), "fixture: one word per line"
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=0x81, host_val=0x81)
    await load_dmem_pads(dut, pads, list(dmem))
    pads.drive(host_oe=0x81, host_val=0x81)
    await load(dut, pads, ws)
    dp = dut.DUT.datapath
    mon = Mon(dut, {"go": lambda: (int(dp.op_addr.value), int(dp.op_word.value))
                    if int(dp.do_one.value) or int(dp.do_start.value) else None})
    for _ in range(clocks):
        await tick(dut)
        for e, pin, lvl in ev:
            if e == mon.e:
                set_uio(pads, pin, lvl)
        if settle and mon.rows and mon.rows[-1]["cmt"] == 0x4000:
            await tick(dut, settle)
            break
    st = {k: int(getattr(dp, k).value) for k in ARCH}
    for c in range(8):
        h = chan(dut, c)
        st.update({f"ch{c}.{k}": sig(h, k) for k in CH_ARCH})
        if st[f"ch{c}.fc"]:
            st[f"ch{c}.head"] = (int(h.f.value) >> (16 * sig(h, "fr"))) & 0xFFFF
    st["pstg"] = int(dp.chans.pstg.value)
    for k in ("rl", "wl", "en"):
        st[f"hlink.{k}"] = int(getattr(dp.chans.hlink, k).value)
    st["dmem"] = [int(dut.DUT.dmem.sram.mem[a].value) for a in range(len(dmem))]
    st["rf"] = [int(dp.regs.mem[r].value) for r in range(8)]
    com = [(e, *r["go"]) for e, r in enumerate(mon.rows) if r["go"]]
    pins = [(r["uo"], r["uio"] & r["oe"], r["oe"]) for r in mon.rows]
    mon.stop()
    pads.stop()
    return com, st, pins


# (name, op with {x} = the register under test, new value, old value, forwarded Rs). An IN gives
# new = {pin, old[7:1]}. R1 = 0x33, R3 = 2, R5 = 6 are constants of the fixture.
IL_OPS = [
    ("PSET P", "PSET {x}, 0, R3", 0x22, 0x44, 0), ("PSET D", "PSET R1, 0, {x}", 5, 10, 0),
    ("OUT P", "OUT  {x}, R5, R3", 0x22, 0x44, 0), ("OUT S", "OUT  R1, {x}, R3", 0x01, 0x02, 0),
    ("OUT D", "OUT  R1, R5, {x}", 5, 10, 0), ("OUTM S", "OUTM R1, {x}, R5", 0x02, 0x05, 0),
    ("REL P", "REL  {x}, R3", 0x22, 0x44, 0), ("REL D", "REL  R1, {x}", 5, 10, 0),
    ("IN P", "IN   {x}, R5, R3", 0x0F, 0x1E, 0), ("IN S", "IN   R1, {x}, R3", 0x41, 0x82, 0),
    ("IN D", "IN   R1, R5, {x}", 5, 10, 0),
    ("DJNZ fall", "DJNZ {x}, t", 1, 2, 0), ("DJNZ jump", "DJNZ {x}, t", 0x80, 1, 0),
    ("JL jump", "JL   {x}, t", 0x0C, 0x18, 0), ("JL fall", "JL   {x}, t", 0x0F, 0x1E, 0),
    ("SNEQ number", "SNEQ {x}, 0x4C", 0x4C, 0x98, 0), ("SEQ Rn", "SEQ  {x}, R5", 6, 12, 0),
    ("SEQ Rm", "SEQ  R5, {x}", 6, 12, 0),
    ("JC fall", "JC   {x}, t", 0x17, 0x2E, 0), ("LD S", "LD   R5, [{x}]", 2, 4, 0),
    ("ST S", "ST   [{x}], R5", 2, 4, 0), ("ST P", "ST   [R5], {x}", 0x4C, 0x98, 0),
    ("CFGA P", "CFGA {x}, R3, R5", 0x4C, 0x98, 0), ("CFGA S", "CFGA R1, {x}, R5", 0x4C, 0x98, 1),
    ("CFGA D", "CFGA R1, R3, {x}", 0x4C, 0x98, 0), ("CFGB P", "CFGB {x}, R3, R5", 0x4C, 0x98, 0),
    ("CFGB S", "CFGB R1, {x}, R5", 0x4C, 0x98, 1), ("CFGB D", "CFGB R1, R3, {x}", 0x02, 0x05, 0),
    ("PUSH S", "PUSH 0, {x}, 0, 1", 0x4C, 0x98, 1), ("CTL P", "CTL  {x}, {x}, R5", 0x01, 0x02, 0),
    ("CTL S", "CTL  R3, {x}, R5", 0x01, 0x02, 1),
    # CTL reads Rd (section 4, read set 1111). Rs = Rd = x: Rs[6] = 1 in both values; Rd differs in R and W.
    ("CTL D", "CTL  R3, {x}, {x}", 0x62, 0xC4, 0), ("WAIT P", "WAIT {x}, R5, R1", 0x01, 0x02, 0),
    ("WAIT S", "WAIT R5, {x}, R5", 0x01, 0x02, 1), ("WAIT D", "WAIT R5, R5, {x}", 0x43, 0x86, 0),
]
# Register fields that the op does not read (X = R0 in them): never a wait.
IL_UNUSED = [("PUSH channel 0", "PUSH 0, R5, 0, 1"), ("RCV channel 0", "RCV  R5, 0, 0"), ("JL bits 8:0", "JL   R1, t"),
             ("SNEQ number bits 7:5", "SNEQ R5, 0x10"),
             ("IN 1x", raw(0x8002)), ("CH 111", raw(0xF007)),
             ("LDI", "LDI  R5, 0"), ("LD Rn", "LD   R5, [R3]"), ("DJNZ", "DJNZ R5, t")]
# Reserved opcodes 1011..1101 and CH fn 110 (was HLNK): no-ops that read no
# register, so even with R0 (the register in flight) in every field they never wait.
IL_UNUSED += [(f"{op:04b}", raw(op << 12)) for op in range(0xB, 0xE)] + [("CH 110", raw(0xF006))]


def il_src(op, path, rd, stream, mid, old, y):
    """Constants, the write path into R0 (or the pointer R6), then the op, a tail that shows the target."""
    s = cfg_src(0, 1, dir=1, mode=1) + f"    LDI  R1, 0x33\n    LDI  R3, 2\n    LDI  R5, 6\n    LDI  R4, {rd}\n"
    s += f"    LDI  R7, {y}\n    LDI  R2, 0x55\n"
    if path in ("refill", "ptr"):
        s += "    LDI  R6, 0\n    LD   R0, [R6]\n" + "    OUTM R2, R0, R4\n" * 8
    else:
        s += f"    LDI  R0, {old}\n    LDI  R2, {0xFF if stream >= 2 else 0xCC}\n"
        if stream & 1:
            s += "    IN   R1, R1, R3\n    LDI  R1, 0x33\n" + f"    LDI  R4, {rd}\n" * 2
        s += "    IN   R2, R0, R4\n" + mid
    return s + "op:\n    " + op + "\n    LDI  R4, 0x3C\nt:\n    LDI  R2, 0x66\n    PSET R2, 0, R3\n    HALT\n"


async def il_pair(dut, name, op, new, old, fwd, path, rd, stream=0, mid=""):
    """Hazard run (the op reads the register in flight) against the control run (the op reads
    R7, which has held the new value for a long time). Same ops in the same order, same state
    and pins; the op commits later by exactly the clocks until the write lands."""
    x = "R6" if path == "ptr" else "R0"
    dmem = (0x11, new if path == "refill" else 0xC6, 0x37, 0x58, 0x99, 0x6A, 0x2D, 0xE1)
    st = stream | (2 if new & 0x80 else 0)
    b, sb, pb = await run_il(dut, il_src(op.format(x="R7"), path, rd, st, mid, old, new), 500, dmem, 30)
    tag = f"{name} path={path} Rd={rd} stream={stream} mid={mid.split()[:1]}"
    starts = [k for k, (_, _, w) in enumerate(b) if w >> 12 == (2 if path in ("refill", "ptr") else 8)]
    iw = starts[7] if path in ("refill", "ptr") else starts[stream & 1]
    k = iw + 1 + (1 if mid else 0)
    s, c = b[iw][0], b[k][0]
    a, sa, pa = await run_il(dut, il_src(op.format(x=x), path, rd, st, mid, old, 0x5B), 500, dmem, 30)
    # The clock in which the register is written (docs/isa.md): sample = issue + ceil(Rd/2) (Rd = 1:
    # at issue), one later if a hidden op writes a register then; refill issue + 2, pointer + 3.
    if path == "refill":
        land = s + 2
    elif path == "ptr":
        land = s + 3
    else:
        land = s + ((rd + 1) // 2 if rd > 1 else 0)
        if mid and b[k - 1][0] == land:
            land += 1
    if fwd and path == "in":
        want = 0
    elif fwd and path == "refill":
        want = max(0, land - c)          # forwarded from the refill clock on
    else:
        want = max(0, land + 1 - c)
    assert [v[1] for v in a] == [v[1] for v in b], f"{tag}: op order {[v[1] for v in a][k:]}, want {[v[1] for v in b][k:]}"
    assert [v[0] for v in a[:k]] == [v[0] for v in b[:k]], f"{tag}: the ops before moved"
    assert a[k][0] - c == want, f"{tag}: commit {a[k][0] - c} later than the control, want {want}"
    short = path in ("refill", "ptr") and rd < 4
    if short:
        # OUTM Rd < 4 is outside the stream rule (isa.md, OUT): the refill can take the write port
        # from an op of the control. State reference: the control with Rd = 4. Pin 5 and R4 differ.
        _, sb, pb = await run_il(dut, il_src(op.format(x="R7"), path, 4, st, mid, old, new), 500, dmem, 30)
        sa["uo_q"], sb["uo_q"] = sa["uo_q"] | 0x20, sb["uo_q"] | 0x20
    ra, rb, xi = sa.pop("rf"), sb.pop("rf"), int(x[1])
    diff = {q: (sa[q], sb[q]) for q in sb if sa[q] != sb[q]}
    assert not diff, f"{tag}: state (got, want) {diff}"
    assert ra[xi] == rb[7] and all(ra[r] == rb[r] for r in range(7) if r != xi and not (short and r == 4)), f"{tag}: RF {ra}, control {rb}"
    seq = [[p for q, p in enumerate(v) if q == 0 or v[q - 1] != p] for v in (pa, pb)]
    assert short or seq[0] == seq[1], f"{tag}: pin sequence {seq[0]}, want {seq[1]}"
    after = [p[0] - q[0] for p, q in zip(a[k + 1:], b[k + 1:])]
    # A DJNZ or JL that was buffered at hold == 2 issues its target twice: the stream can go on
    # after it, so the ops after the next one can start earlier, never later.
    early = name[:2] in ("DJ", "JL") and want == 0
    assert after[0] == want and all(v == want or (early and v < 0) for v in after), f"{tag}: ops after it later by {after}, want {want}"
    return want, after, tag


IL_PATHS = ([("in", rd, st, "") for rd in (1, 2, 3, 4, 5, 8) for st in (0, 1)]
            + [("in", rd, st, "    LDI  R4, 0x40\n") for rd in (2, 3, 4) for st in (0, 1)]
            + [("refill", rd, 0, "") for rd in (1, 2, 3, 4, 5, 6)])


# The stream pointer R6: 1 after the LD, 2 after the refill write-back.
IL_PTR = [("PSET P", "PSET {x}, 0, R3", 0), ("PSET D", "PSET R1, 0, {x}", 0), ("OUT S", "OUT  R1, {x}, R3", 0),
          ("DJNZ", "DJNZ {x}, t", 0), ("SEQ Rn", "SEQ  {x}, R3", 0), ("SEQ Rm", "SEQ  R3, {x}", 0), ("LD S", "LD   R5, [{x}]", 0),
          ("ST S", "ST   [{x}], R5", 0), ("ST P", "ST   [R5], {x}", 0),
          ("CTL P", "CTL  {x}, {x}", 0), ("CTL S", "CTL  R1, {x}", 0)]


@cocotb.test(skip=GL, timeout_time=20000, timeout_unit="sec")
async def test_interlock_matrix(dut):
    """docs/isa.md, Register file: no op uses a stale register. Each op class and each register
    field x each write path (IN sample, deferred IN write, OUTM refill): the op uses the new
    value and commits in the clock after the write lands; forwarded Rs reads do not wait."""
    errs, costs = [], {}
    for name, op, new, old, fwd in IL_OPS:
        # The check can see a stale value: the control with the old value ends differently.
        x, y = [await run_il(dut, il_src(op.format(x="R7"), "in", 3, 2 * (new >> 7), "", old, v), 500, settle=30) for v in (new, old)]
        x[1]["rf"][7] = y[1]["rf"][7] = 0
        # IN S: the value shows only in the register itself (checked below as RF).
        if name != "IN S" and x[1] == y[1] and [c[:2] for c in x[0]] == [c[:2] for c in y[0]] and x[2] == y[2]:
            errs.append(f"{name}: fixture: old and new value give the same run")
        for path, rd, stream, mid in IL_PATHS:
            if mid and "R4" in op:
                mid = "    LDI  R2, 0x55\n"
            try:
                want, after, _ = await il_pair(dut, name, op, new, old, fwd, path, rd, stream, mid)
                costs.setdefault((path, rd, stream, bool(mid), want), set()).add(tuple(after[:2]))
            except AssertionError as e:
                errs.append(str(e))
    for name, op, fwd in IL_PTR:
        for rd in (1, 2, 3, 4, 5, 6):
            try:
                want, after, _ = await il_pair(dut, name, op, 2, 1, fwd, "ptr", rd)
                costs.setdefault(("ptr", rd, 0, False, want), set()).add(tuple(after[:2]))
            except AssertionError as e:
                errs.append(str(e))
    for k, v in sorted(costs.items()):
        dut._log.info(f"ILCOST {k}: next ops later by {sorted(v)}")
    for e in errs[:40]:
        dut._log.error(f"IL {e[:300]}")
    assert not errs, f"{len(errs)} interlock cases fail, first: {errs[0]}"


@cocotb.test(skip=GL, timeout_time=20000, timeout_unit="sec")
async def test_interlock_no_false_wait(dut):
    """Interlock control: an op whose registers are not in flight never waits, also when an
    unused field (or the PUSH / RCV channel number) equals the register in flight. A non-timed
    op commits in the same clock as the reserved opcode 1011 in its place; a timed op after an
    IN of Rd >= 3 starts at S + Rd (gapless)."""
    paths = [("in", rd, st) for rd in (2, 3, 4, 5) for st in (0, 1)] + [("refill", rd, 0) for rd in (1, 2, 3, 4)]
    errs = []
    for path, rd, stream in paths:
        async def commit(op, new=0x22, old=0x44):
            com, _, _ = await run_il(dut, il_src(op, path, rd, stream, "", old, new), 120, settle=4)
            st = [k for k, (_, _, w) in enumerate(com) if w >> 12 == (2 if path == "refill" else 8)]
            iw = st[7] if path == "refill" else st[stream]
            return com[iw + 1][0] - com[iw][0], com[iw + 1][2]
        base, _ = await commit(raw(0xB000))
        for name, op, *v in IL_UNUSED + IL_OPS:
            got, w = await commit(op.format(x="R7"), *v[:2])
            timed = w >> 12 in (1, 2, 5) or (w >> 12 == 8 and not w & 2)
            if timed and rd < 3:
                continue
            want = rd if timed else base
            if got != want:
                errs.append(f"{name} path={path} Rd={rd} stream={stream}: commit S + {got}, want S + {want}")
    for e in errs[:20]:
        dut._log.error(f"IL {e}")
    assert not errs, f"{len(errs)} false waits, first: {errs[0]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_interlock_jl_pin_sample(dut):
    """A JL that waits samples the pin in its real commit clock C: pin 12 low -> high in the
    synced copy from C on: fall through; from C + 1 on: jump. IN Rd = 3: JL waits 1 clock.
    Rd = 5 in a stream: the hold == 2 prefetch used the old register, so the JL decides at its commit."""
    for rd, stream in ((2, 1), (3, 0), (3, 1), (4, 0), (4, 1), (5, 1)):
        src = il_src("JL   R0, t", "in", rd, stream, "", 0x18, 0x5B)
        com, _, _ = await run_il(dut, src, 120, settle=4)
        k = next(i for i, v in enumerate(com) if v[2] >> 12 == 6)
        c, jl = com[k][0], com[k][1]
        for late in (0, 1):
            com, _, _ = await run_il(dut, src, 120, settle=4, ev=[(c + late - 2, 12, 1)])
            assert com[k][0] == c, f"Rd={rd}: fixture: JL moved"
            want = jl + 2 if late else jl + 1
            assert com[k + 1][1] == want, f"Rd={rd} stream={stream} pin high from C + {late}: next op {com[k + 1][1]}, want {want}"


def il_random(rng, st=False):
    """Random program, as a list of one-word ops. st: with ST to addresses 8 to 14. It keeps the two write-order rules of isa.md:
    no op writes the register of an IN or of a stream (R0, R6) while that write is in flight,
    and the 8th OUTM of a stream has Rd >= 4."""
    ops, busy = [], {}                       # busy: register -> ops for which a blind write is illegal
    free = [0, 1, 2, 3, 4, 5]
    def put(t, rd=(), w=None):
        for q in list(busy):
            busy[q] = 0 if q in rd else busy[q] - 1
            if busy[q] <= 0:
                del busy[q]
        ops.append("    " + t)
        if w is not None:
            busy[w] = 5
    def dur():
        return rng.choice((1, 2, 3, 4, 5))
    def jump(op, x, b):                      # taken: skip one LDI, so a wrong target shows
        lab = f"n{len(ops)}"
        put(f"{op}, {lab}", (x,))
        if b is not None:
            put(f"LDI  R{b}, {rng.randrange(256)}")
        ops.append(lab + ":")
    def blind():
        c = [q for q in free if q not in busy]
        return rng.choice(c) if c else None
    while len(ops) < 34:
        x, y = rng.choice(free), rng.choice(free)
        kind = rng.choice("ldi in in in djnz djnz jl jl jc out pset push ctl ld rel stream cfgb".split() + ["st"] * (6 * st))
        b = blind()
        if kind in ("in", "out", "pset", "rel"):
            q = blind()
            if q is None:
                continue
            put(f"LDI  R{q}, {dur()}")
            other = rng.choice([v for v in free if v != q])
            if kind == "in":
                put(f"IN   R{rng.choice((1, 7))}, R{other}, R{q}", (other, q, 1), other)
            elif kind == "out":
                put(f"OUT  R7, R{other}, R{q}", (other, q))
            elif kind == "pset":
                put(f"PSET R7, {rng.randint(0, 1)}, R{q}", (q,))
            else:
                put(f"REL  R7, R{q}", (q,))
        elif kind == "ldi" and b is not None:
            put(f"LDI  R{b}, {rng.randrange(256)}")
        elif kind == "djnz":
            jump(f"DJNZ R{x}", x, b)
        elif kind in ("jl", "jc"):
            jump(f"{kind.upper()}   R{x}", x, b)
        elif kind == "push":
            put(f"PUSH 0, R{x}, {rng.randrange(4)}, {rng.randint(0, 1)}", (x,))
        elif kind == "ctl":
            # Rd = R7 (0x33, never written): Rd[3] = 0, so an Rs[6] = 1 link load never drives uio[7] (host pin here)
            put(f"CTL  R{x}, R{y}, R7", (x, y))
        elif kind == "cfgb":
            put(f"CFGB R{x}, R{y}, R{x}", (x, y))
        elif kind == "st" and b is not None:
            put(f"LDI  R{b}, {rng.randint(8, 14)}")
            q = rng.choice((x, y, 6, 7, b))
            c = [v for v in free if v != b and v not in busy]
            if len(c) > 1 and rng.random() < 0.6:            # ST directly after an IN
                d, o = rng.sample(c, 2)
                put(f"LDI  R{d}, {rng.choice((2, 3))}")
                put(f"IN   R{rng.choice((1, 7))}, R{o}, R{d}", (o, d, 1), o)
            put(f"ST   [R{b}], R{q}", (b, q))
        elif kind == "ld" and b is not None and 6 not in busy:
            put(f"LD   R{b}, [R6]", (6,))
        elif kind == "stream" and 0 not in busy and 6 not in busy:
            q = blind()
            if q in (None, 0):
                continue
            put(f"LDI  R{q}, {rng.choice((4, 5, 6))}")
            put("LD   R0, [R6]", (6,))
            for _ in range(8):
                put(f"OUTM R7, R0, R{q}", (0, q))
            busy[0] = busy[6] = 5
    return ops


@cocotb.test(skip=GL, timeout_time=20000, timeout_unit="sec")
async def test_interlock_random(dut):
    """Random programs: the final registers, pins and channel state are equal to those of the same
    program with four reserved opcodes (1011, no-ops) after each op, where no write is ever in flight.
    Same ops in the same order: no op lost, doubled, or fetched from a wrong target. The pin that only the core drives (uo[3]) goes
    through the same levels. Seeds from 120 on also have ST: the data memory is the same too."""
    import random
    # Pins that IN, JL read are static. ch0 is TX so PUSH and JC have state to act on.
    head = cfg_src(0, 1, dir=1, mode=1) + "".join(
        f"    LDI  R{q}, {v}\n" for q, v in ((0, 0x1B), (1, 0x8C), (2, 0x07), (3, 0xF1), (4, 0x3C), (5, 2), (6, 0), (7, 0x33)))
    dmem = [(0x3B * a + 0x11) & 0xFF for a in range(24)]
    for seed in range(200):
        ops = il_random(random.Random(seed), st=seed >= 120)
        tail = [raw(0xB000)] * 6 + ["    HALT"]
        mix = [w for o in ops for w in ([o] if o.endswith(":") else [o] + [raw(0xB000)] * 4)]
        (a, sa, pa), (b, sb, pb) = [await run_il(dut, head + "\n".join(v + tail) + "\n", 6000, dmem, 60) for v in (ops, mix)]
        wa, wb = [[v[2] & 0xF000 if v[2] >> 12 in (3, 6, 9) else v[2] for v in c if v[2] != 0xB000] for c in (a, b)]
        assert wa and wa[-1] == wb[-1] == 0x4000, f"seed {seed}: no HALT: last {a[-1]} {b[-1]} (deadlock)"
        assert wa == wb, f"seed {seed}: op order differs at {next(i for i, (p, q) in enumerate(zip(wa, wb)) if p != q)}"
        diff = {q: (sa[q], sb[q]) for q in sb if sa[q] != sb[q]}
        assert not diff, f"seed {seed}: state (got, want) {diff}\n" + "\n".join(ops)
        la, lb = [[v[0] >> 3 & 1 for q, v in enumerate(p) if q == 0 or (v[0] ^ p[q - 1][0]) & 8] for p in (pa, pb)]
        assert la == lb, f"seed {seed}: levels of uo[3] {la}, want {lb}\n" + "\n".join(ops)
    dut._log.info(f"RULE 200 random programs equal to the spaced program")


# ------------------------------------------------------------------ RX loss and restart (section 3, U3)

@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_restart(dut):
    """3.4, check 10 (second half). UART B = 16, N = 8: threshold (N+2) x B = 160 clocks. A bad
    stop (cause 3) stops the channel. The line is set to IL at row a, so IL samples start at
    S = a + 2. A start edge driven at row a + g is a restart when g >= 160 and lp = 0 at its
    sample: the frame is received at E + half + B*(N+1) and ls falls at its S + 1.
    g = 159: no restart. lp still 1 (no ACK): no restart. ACK late (idle before it counts):
    restart. A 2-clock ~IL glitch at a + 100, then 100 clocks of IL: the counter cleared,
    no restart. Frames with no idle gap after the loss: never restarts."""
    c, pin, b, half = 4, 12, 16, 8
    d0, d2 = 0xC5, 0x5A
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    frame = [0] + send_order(d2, 8, 0) + [1, 1]
    for g, ack, glitch, gapless, restart in ((160, 5, False, False, True), (159, 5, False, False, False),
                                             (200, None, False, False, False), (400, 300, False, False, True),
                                             (300, 5, True, False, False), (0, 5, False, True, False)):
        tag = f"g={g} ack={ack} glitch={glitch} gapless={gapless}"
        pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        await uart_send(dut, pads, pin, [0] + send_order(d0, 8, 0) + [0], b)   # bad stop bit
        a = mon.e
        if gapless:
            task = cocotb.start_soon(lp_ack(dut, mon, c, at=a + ack))
            await uart_send(dut, pads, pin, sum(([0] + send_order(0x30 + i, 8, 0) + [1] for i in range(6)), []), b)
            await task
        else:
            set_uio(pads, pin, 1)
            if ack is not None:
                await lp_ack(dut, mon, c, at=a + ack)
            if glitch:
                while mon.e < a + 100:
                    await tick(dut)
                set_uio(pads, pin, 0)
                await tick(dut, 2)
                set_uio(pads, pin, 1)
                a = mon.e
                g = 100
            while mon.e < a + g:
                await tick(dut)
            e0 = await uart_send(dut, pads, pin, frame, b)
            assert e0 == a + g, f"{tag}: fixture: start edge at {e0}, want {a + g}"
        await tick(dut, 4)
        xl = mon.rises("lp")[0]
        assert mon.rises("ls") == [xl] and mon.rows[xl]["lflag"] == 1, f"{tag}: loss not at {xl}"
        assert all(mon.rows[e]["lp"] == (ack is None) for e in range(mon.e - 4, mon.e)), f"{tag}: lp at the end"
        xs = mon.rises("pv")
        if restart:
            x = e0 + 2 + half + b * 9
            assert xs == [x] and mon.rows[x]["slot0"] == d2, f"{tag}: units at {xs}, want {d2:#x} at {x}"
            assert mon.rows[e0 + 2]["ls"] == 1 and mon.rows[e0 + 3]["ls"] == 0, f"{tag}: ls not cleared at S + 1"
        else:
            assert xs == [] and mon.rows[mon.e]["ls"] == 1, f"{tag}: restarted, units at {xs}"
            assert all(mon.rows[e]["sh"] == 0 for e in range(xl, mon.e)), f"{tag}: shifted while stopped"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rq_restart(dut):
    """3.4 rq path, check 27. 8 ungated clock-mode channels, N = 1, units 4 clocks apart: ch7
    has a cause 4 loss (lp, ls). A second CTL start of ch7 commits at C2.
    lp cleared first: units before C2 are ignored (lp = 0 alone is no restart); C2 sets rq
    and ls falls at C2 + 1. CTL start first: rq <- 1 at C2, lp and ls stay 1 (CTL start
    never clears lp); units before the ACK are ignored; ls falls at E + 1, E = the lp clear
    edge. After the restart ch7 writes its units again (slow units, no new loss)."""
    rx = dict(cpin=SCK, nm1=0, mode=1)
    src = "".join(cfg_src(c, MOSI, **rx) for c in range(8)) + ctl_src(0xFF, START)
    src += "    LDI  R5, 200\nd:\n    DJNZ R5, d\n" + ctl_src(0x80, START) + "    HALT\n"
    for ack_first in (True, False):
        tag = f"ack_first={ack_first}"
        pads, mon = await boot(dut, src, {**loss_probes(dut, 7), **store_probe(dut)}, host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        await clock_bits(dut, pads, mon, pattern(10, 31), 1, 2, 2)
        await tick(dut, 20)
        xl = mon.rises("lp")
        assert len(xl) == 1 and mon.rises("ls") == xl, f"{tag}: fixture: no cause 4 loss on ch7 ({xl})"
        if ack_first:
            e = await lp_ack(dut, mon, 7)
        await clock_bits(dut, pads, mon, pattern(4, 32), 1, 6, 6)
        c2 = (await until_commit(dut, mon, is_ch(3), n=2, settle=3))[1] + 1    # channel edge Q
        assert mon.rows[c2 - 1]["rq"] == 0 and mon.rows[c2]["rq"] == 1, f"{tag}: rq not set at C2 = {c2}"
        if not ack_first:
            assert mon.rows[c2]["lp"] == 1 and mon.rows[c2]["ls"] == 1, f"{tag}: CTL start cleared lp or ls"
            await clock_bits(dut, pads, mon, pattern(4, 33), 1, 6, 6)
            e = await lp_ack(dut, mon, 7)
            await tick(dut, 2)
        r = c2 if ack_first else e
        assert all(mon.rows[i]["ls"] == 1 for i in range(xl[0], r + 1)) and mon.rows[r + 1]["ls"] == 0, \
            f"{tag}: ls must fall at {r + 1}"
        assert mon.rows[r + 1]["rq"] == 0 and mon.rows[r + 1]["lp"] == 0, f"{tag}: rq/lp after the restart"
        # The unit in pv at the loss is kept and written (3.2); no new unit while stopped.
        assert all(mon.rows[i]["k"] == 0 for i in range(xl[0], r + 1)) and \
            not [p for p in mon.rises("pv", xl[0]) if p <= r], f"{tag}: ch7 shifted or took a unit while stopped"
        bits = pattern(4, 34)
        e0 = await clock_bits(dut, pads, mon, bits, 1, 6, 6)
        await tick(dut, 12)
        got = [mon.rows[x + 3]["slot0"] for x in e0]
        assert got == bits and len(mon.rises("pv", r + 1)) == 4, f"{tag}: after the restart slot 0 {got}, want {bits}"
        assert mon.rises("lp") == xl, f"{tag}: new loss after the restart"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_cfg_lp(dut):
    """3.5 (lp, ls, rq parts), check 39 without the link. ch5 SPI gated. A cause 2 loss (lp, ls),
    then CFGB of ch5 at C: to TX or to NB = 1: lp, ls <- 0. To RX NB = 0: lp stays 1, ls = 1,
    and rq (set by a CTL start during ls) <- 0. No loss but one stored unit: CFGB to RX NB = 0
    drops it: lp, ls <- 1. Nothing to drop: lp = ls = 0, and after a CTL start a unit is received.
    3 bits in the shifter at C (mid): k <- 0, not a loss."""
    c = 5
    rx = dict(cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1)
    wait = "    LDI  R5, 120\n{l}:\n    DJNZ R5, {l}\n"
    for case, (loss, unit, to, want) in {
            "to TX": (1, 0, dict(dir=1, il=1), 0), "to NB=1": (1, 0, dict(nb=1), 0),
            "to RX": (1, 0, {}, 1), "drop": (0, 1, {}, 1), "nothing": (0, 0, {}, 0), "mid": (0, 0, {}, 0)}.items():
        src = cfg_src(c, MOSI, **rx) + ctl_src(1 << c, START) + wait.format(l="w1") + ctl_src(1 << c, START)
        src += wait.format(l="w2") + cfgb_only(c, MOSI, **{**rx, **to}) + wait.format(l="w3") + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
        mid = case == "mid"
        await until_commit(dut, mon, is_ch(3), n=2 if mid else 1)  # mid: after the restart CTL, which drops bits
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        await clock_bits(dut, pads, mon, pattern(8 * unit + 3 * (loss or mid), 90), 1, 2, 2)
        if not mid:
            set_uio(pads, CS, 1)
        cc = (await until_commit(dut, mon, is_ch(1), n=2, settle=2))[1] + 1    # channel edge Q
        b, a = mon.rows[cc - 1], mon.rows[cc]
        assert (b["k"], a["k"]) == (3 if mid else 0, 0), f"{case}: k before/after C {b['k'], a['k']}"
        assert (b["lp"], b["ls"], b["rq"]) == (loss, loss, loss), f"{case}: fixture: before C lp/ls/rq {b['lp'], b['ls'], b['rq']}"
        assert (a["lp"], a["ls"], a["rq"], a["run"]) == (want, want, 0, 0), \
            f"{case}: after CFGB at C = {cc}: lp/ls/rq/run {a['lp'], a['ls'], a['rq'], a['run']}, want {want, want, 0, 0}"
        if case == "nothing":
            await until_commit(dut, mon, is_ch(3), n=3, settle=2)
            set_uio(pads, CS, 0)
            await tick(dut, 3)
            bits = pattern(8, 91)
            e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
            await tick(dut, 4)
            assert mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits, 1), f"{case}: no unit after the restart"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_loss_ctl_same_edge(dut):
    """3.1: CTL stop or restart (start on a running channel) mid-unit is not a loss. A cause 2
    loss whose X_L is the CTL commit edge C: CTL wins, no lp, ls, L; a restart listens at once
    (the next CS frame is received). One edge earlier (X_L = C - 1): a loss; then the CTL start
    is during ls: rq <- 1, ls stays 1 (GE = 1 has a restart point)."""
    c = 5
    for v in (STOP, START):
        src = (cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START)
               + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, v) + "    HALT\n")
        pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
        cc = (await until_commit(dut, mon, is_ch(3), n=2, settle=0))[1] + 1    # channel edge Q
        mon.stop()
        pads.stop()
        for off in (0, -1):
            tag = f"CTL {'stop' if v == STOP else 'start'} X_L = C {off:+d}"
            pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
            await until_commit(dut, mon, is_ch(3), settle=0)
            set_uio(pads, CS, 0)
            await tick(dut, 3)
            await clock_bits(dut, pads, mon, pattern(3, 95), 1, 2, 2)
            assert mon.e < cc - 3 + off, f"{tag}: fixture: too late"
            while mon.e < cc - 3 + off:
                await tick(dut)
            set_uio(pads, CS, 1)                       # X_L = S + 1 = row + 3
            await until_commit(dut, mon, is_ch(3), n=2, settle=4)
            assert mon.chq(is_ch(3))[1] == cc, f"{tag}: fixture: CTL moved"
            assert mon.rows[cc - 1 + off]["k"] == 3, f"{tag}: fixture: k = {mon.rows[cc - 1 + off]['k']}"
            want = [] if off == 0 else [cc + off]
            assert mon.rises("lp") == want and mon.rises("ls") == want and mon.rises("lflag") == want, \
                f"{tag}: lp {mon.rises('lp')} ls {mon.rises('ls')} L {mon.rises('lflag')}, want {want}"
            assert mon.rows[cc]["k"] == 0 and mon.rows[cc]["run"] == (v == START), f"{tag}: k/run at C"
            assert mon.rows[cc]["rq"] == (v == START and off != 0), f"{tag}: rq at C {mon.rows[cc]['rq']}"
            if v == START:
                set_uio(pads, CS, 0)
                await tick(dut, 3)
                bits = pattern(8, 96)
                e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
                await tick(dut, 4)
                got = mon.rises("pv", cc)
                assert got == ([e0[-1] + 3] if off == 0 else []), f"{tag}: units after C at {got}"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_set_wins(dut):
    """Section 2, RX unit done, NB = 0: pv clears (store write) and a new unit is done at the
    same edge: the set wins, no loss. N = 1, MODE 11, an edge every clock: units done at
    X, X + 1, ...; each written at its X + 1. pv stays 1, every unit is in the store."""
    c = 0
    src = cfg_src(c, MOSI, cpin=SCK, nm1=0, mode=3) + ctl_src(1, START) + "    HALT\n"
    pads, mon = await boot(dut, src, {**loss_probes(dut, c), **store_probe(dut)}, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    bits = pattern(10, 97)
    e0 = await clock_bits(dut, pads, mon, bits, 3, 1, 1, data_lead=0)
    await tick(dut, 6)
    xs = [e + 3 for e in e0]
    assert xs == list(range(xs[0], xs[0] + 10)), f"fixture: units not 1 clock apart {xs}"
    got = [(e + 1, mon.rows[e]["wr"]) for e in range(len(mon.rows)) if mon.rows[e]["wr"] is not None]
    assert got == [(x + 1, i) for i, x in enumerate(xs)], f"writes {got}"
    assert all(mon.rows[x]["pv"] for x in xs) and not mon.rises("lp") and not mon.rises("lflag"), "loss on set-wins"
    assert [store_data(dut, c, i) for i in range(10)] == bits, "store entries"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_e_stopped_uart(dut):
    """WAIT E (ty[1], 4): a UART RX channel stopped by a bad stop (ls = 1) with pv = 0 reads E = 1,
    while the idle counter reuses k (3.4)."""
    c, pin, b = 4, 12, 16
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
    h = chan(dut, c)
    pads, mon = await boot(dut, src, {**loss_probes(dut, c), "ty": lambda: sig(h, "ty")}, host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3))
    await uart_send(dut, pads, pin, [0] + send_order(0xC5, 8, 0) + [0], b)  # bad stop
    set_uio(pads, pin, 1)
    await tick(dut, 300)
    r = mon.rows[mon.e]
    rows = range(mon.rises("ls")[0], mon.e)
    bad = [e for e in rows if not (mon.rows[e]["ty"] >> 1) & 1]
    assert r["ls"] == 1 and r["pv"] == 0 and any(mon.rows[e]["k"] for e in rows), "fixture: ls, pv = 0, idle count in k"
    assert not bad, f"E = 0 on a stopped channel at {len(bad)} rows, first {bad[:3]}, k at end {r['k']}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_gate_at_lp_clear(dut):
    """3.4 GE = 1: the gate active sample A (row of the CS fall + 2) must be after the edge K where
    lp cleared. K = A - 1: the frame is received. K = A: that activation is ignored; the next
    activation (inactive, then active) restarts the channel."""
    c = 5
    for dk, want_restart in ((0, True), (1, False)):
        tag = f"K = A{dk - 1:+d}"
        src = (cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1)
               + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        await clock_bits(dut, pads, mon, pattern(3, 5), 1, 2, 2)
        set_uio(pads, CS, 1)                     # cause 2
        await tick(dut, 10)
        assert mon.rows[mon.e]["ls"] == 1 and mon.rows[mon.e]["lp"] == 1, f"{tag}: fixture: no loss"
        set_uio(pads, CS, 0)
        a = mon.e + 2
        if dk:
            await tick(dut, dk)
        k = await lp_ack(dut, mon, c)
        assert k == a - 1 + dk, f"{tag}: fixture K={k} A={a}"
        await tick(dut, 3)
        bits = pattern(8, 77)
        e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
        await tick(dut, 4)
        got = mon.rises("pv")
        if want_restart:
            assert got == [e0[-1] + 3] and mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits, 1), \
                f"{tag}: want restart, units at {got}"
        else:
            assert got == [] and mon.rows[mon.e]["ls"] == 1, f"{tag}: gate active at K must be ignored, units {got}"
            set_uio(pads, CS, 1)
            await tick(dut, 4)
            set_uio(pads, CS, 0)
            await tick(dut, 3)
            bits = pattern(8, 78)
            e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
            await tick(dut, 4)
            got = mon.rises("pv")
            assert got == [e0[-1] + 3] and mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits, 1), \
                f"{tag}: next activation must restart, units at {got}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_restart_at_ctl_start(dut):
    """3.4, 3.1: GE = 1, a cause 2 loss, lp cleared, ls = 1, the gate inactive. The gate active sample
    is in the clock of a CTL start (commit edge C) on the running channel: a CTL start does not
    suppress the restart point. ls falls at C, rq stays 0, and the next frame is received."""
    c = 5
    src = (cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START)
           + "    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
    cc = (await until_commit(dut, mon, is_ch(3), n=2, settle=0))[1] + 1    # channel edge Q
    mon.stop()
    pads.stop()
    pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), settle=0)
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    await clock_bits(dut, pads, mon, pattern(3, 98), 1, 2, 2)
    set_uio(pads, CS, 1)                         # cause 2
    await tick(dut, 10)
    assert len(mon.rises("lp")) == 1 and mon.rows[mon.e]["ls"] == 1, "fixture: no loss"
    await lp_ack(dut, mon, c)
    assert mon.e < cc - 3, "fixture: too late"
    while mon.e < cc - 3:
        await tick(dut)
    set_uio(pads, CS, 0)                         # gate active sample in clock (C - 1, C)
    await until_commit(dut, mon, is_ch(3), n=2, settle=4)
    assert mon.chq(is_ch(3))[1] == cc, "fixture: CTL moved"
    assert mon.rows[cc - 1]["ls"] == 1 and mon.rows[cc - 1]["lp"] == 0, "fixture: ls/lp before C"
    assert mon.rows[cc]["ls"] == 0 and mon.rows[cc]["rq"] == 0 and mon.rows[cc]["run"] == 1, \
        f"ls/rq/run at C {mon.rows[cc]['ls'], mon.rows[cc]['rq'], mon.rows[cc]['run']}, want 0, 0, 1"
    bits = pattern(8, 99)
    e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
    await tick(dut, 4)
    got = mon.rises("pv", cc)
    assert got == [e0[-1] + 3] and mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits, 1), f"units after C at {got}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_uart_restart_at_ctl_start(dut):
    """3.4 GE = 0: a UART channel in ls with lp = 0 and a saturated idle count. Its start edge is
    sampled in the clock of a CTL start (commit edge C): the restart point is suppressed, k <- 0
    at C, ls stays 1, and no unit comes from that frame (a mid-frame ~IL change is no restart).
    After (N+2) x B clocks at IL, the next frame is received."""
    c, pin, b, half = 4, 12, 16, 8
    src = (cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START)
           + "    LDI  R5, 250\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x10, host_val=0x10)
    cc = (await until_commit(dut, mon, is_ch(3), n=2, settle=0))[1] + 1    # channel edge Q
    mon.stop()
    pads.stop()
    pads, mon = await boot(dut, src, loss_probes(dut, c), host_oe=0x10, host_val=0x10)
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3), settle=0)
    await uart_send(dut, pads, pin, [0] + send_order(0x3C, 8, 0) + [0], b)   # bad stop
    set_uio(pads, pin, 1)
    await lp_ack(dut, mon, c, at=mon.e + 5)
    assert mon.e < cc - 3, f"fixture: too late ({mon.e}, C = {cc})"
    while mon.e < cc - 3:
        await tick(dut)
    e0 = await uart_send(dut, pads, pin, [0] + send_order(0xC5, 8, 0) + [1], b)  # start edge sampled in (C - 1, C)
    await until_commit(dut, mon, is_ch(3), n=2, settle=1)
    assert mon.chq(is_ch(3))[1] == cc and e0 == cc - 3, f"fixture: CTL at {mon.chq(is_ch(3))[1]}, start edge {e0}"
    r0, r1 = mon.rows[cc - 1], mon.rows[cc]
    assert (r0["ls"], r0["lp"], r0["k"]) == (1, 0, 10), f"fixture: before C ls/lp/k {r0['ls'], r0['lp'], r0['k']}"
    assert (r1["ls"], r1["k"], r1["run"]) == (1, 0, 1), f"at C ls/k/run {r1['ls'], r1['k'], r1['run']}, want 1, 0, 1"
    await tick(dut, 170)
    assert mon.rises("pv", cc) == [] and mon.rows[mon.e]["ls"] == 1, f"unit from the suppressed frame at {mon.rises('pv', cc)}"
    e1 = await uart_send(dut, pads, pin, [0] + send_order(0x5A, 8, 0) + [1, 1], b)
    await tick(dut, 4)
    x = e1 + 2 + half + b * 9
    assert mon.rises("pv", cc) == [x] and mon.rows[x]["slot0"] == 0x5A, f"after idle: units at {mon.rises('pv', cc)}, want 0x5a at {x}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ U4: store pointers, push link side
# The link (U5/U6) is not built. These tests force the chans link inputs (lk_*) for one clock:
# forced in row r = applied at edge r + 1 (lk_st: M = r + 1, lk_ack: K = r + 1, lk_rd: read at r + 1).
# Mon samples row r before the force, so a forced port access is not in the wr/rd probes of row r.

async def lk(dut, mon, at=None, **v):
    """Force chans.<name> = value for one clock from row `at` (default now). Returns the edge."""
    while at is not None and mon.e < at:
        await tick(dut)
    assert at is None or mon.e == at, f"fixture: row {mon.e} is after {at}"
    e = mon.e + 1
    async with forced(dut, **v):
        await tick(dut)
    return e


class forced:
    """Force chans.<name> = value inside `async with`; always released (a leaked Force breaks
    later tests in the same simulation). Nets only (lk_*): a released variable keeps its value."""

    def __init__(self, dut, **v):
        self.ch, self.v = rtl(dut).chans, v

    async def __aenter__(self):
        for k, x in self.v.items():
            getattr(self.ch, k).value = Force(x)

    async def __aexit__(self, *exc):
        try:
            self.release()
        except RuntimeError:  # the test ended in the ReadOnly phase (a monitor error): release later
            cocotb.start_soon(self.later())

    def release(self):
        for k in self.v:
            getattr(self.ch, k).value = Release()

    async def later(self):
        from cocotb.triggers import Timer
        await Timer(1, unit="ns")
        self.release()


def safe(probes):
    """X reads as None: a probe error ends the test in the ReadOnly phase, where a Force cannot be released."""
    def wrap(f):
        def g():
            try:
                return f()
            except ValueError:
                return None
        return g
    return {k: wrap(f) for k, f in probes.items()}


def u4_probes(dut, c):
    ch = rtl(dut).chans
    f = lambda n, w: lambda: (int(getattr(ch, n).value) >> (w * c)) & ((1 << w) - 1)
    return safe({**loss_probes(dut, c), **store_probe(dut),
            "qw": f("qw", 5), "qr": f("qr", 5), "qc": f("qc", 6), "mu": f("c_mu", 6), "ml": f("c_ml", 1),
            "rdy": f("c_rdy", 1), "mf": lambda: (sig(ch, "mf_v"), sig(ch, "mf_c"), sig(ch, "mf_u"), sig(ch, "mf_l"))
            if sig(ch, "mf_v") else None, "dout": lambda: int(ch.st_dout.value) & 0xFFFF})


def qstate(mon, e):
    r = mon.rows[e]
    return r["qw"], r["qr"], r["qc"]


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_ack_frees(dut):
    """6.4: link reads do not free the store; the ACK at K does (qr += units, qc -= units).
    3 Same edge: ACK and store write of the channel at one edge: qc <- qc - units + 1.
    3 Store full + ACK at X + 1 (check 14): the unit is kept, written at X + 2 (j = 0), no loss."""
    c = 2
    src = cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    units = [unit_value(pattern(8, 300 + u), 1) for u in range(5)]
    for u in range(5):
        await clock_bits(dut, pads, mon, pattern(8, 300 + u), 1, 2, 2)
    await tick(dut, 6)
    r = mon.rows[mon.e]
    assert qstate(mon, mon.e) == (5, 0, 5) and r["rdy"] == 1 and r["mu"] == 5 and r["ml"] == 0, f"A: before {r}"
    m = await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[m]["mf"] == (1, c, 5, 0) and mon.rows[m - 1]["mf"] is None, f"A: message latch {mon.rows[m]['mf']}"
    for i in (3, 0, 4, 1, 2):
        e = await lk(dut, mon, lk_rd=1, lk_ri=i)
        await tick(dut)
        assert mon.rows[e]["dout"] == units[i], f"A: read {i}: {mon.rows[e]['dout']:#x} want {units[i]:#x}"
        assert qstate(mon, e) == (5, 0, 5), f"A: read {i} changed the pointers {qstate(mon, e)}"
    await tick(dut, 3)
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert qstate(mon, k - 1) == (5, 0, 5) and qstate(mon, k) == (5, 5, 0), f"A: ACK at K {qstate(mon, k)}"
    assert mon.rows[k]["mf"] is None and mon.rows[k]["rdy"] == 0, "A: message still in flight after K"

    # B: 3 units, message of 3, a 4th unit written at the ACK edge.
    for u in range(3):
        await clock_bits(dut, pads, mon, pattern(8, 310 + u), 1, 2, 2)
    await tick(dut, 6)
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert qstate(mon, mon.e) == (8, 5, 3) and mon.rows[mon.e]["mf"] == (1, c, 3, 0), f"B: before {qstate(mon, mon.e)}"
    e0 = await clock_bits(dut, pads, mon, pattern(8, 313), 1, 2, 2)
    x = e0[-1] + 3
    k = await lk(dut, mon, at=x, lk_ack=1)
    await tick(dut, 2)
    assert mon.rows[x]["pv"] == 1 and mon.rows[x]["wr"] == (c << 5) | 8 and k == x + 1, "B: fixture: write not at K"
    assert qstate(mon, k) == (9, 8, 1), f"B: ACK + write at K: (qw, qr, qc) {qstate(mon, k)}, want (9, 8, 3 - 3 + 1)"

    # C: fill to 32, message of 32, the 33rd unit done at X, ACK at X + 1.
    for u in range(31):
        await clock_bits(dut, pads, mon, pattern(8, 320 + u), 1, 2, 2)
    await tick(dut, 6)
    assert qstate(mon, mon.e) == (8, 8, 32), f"C: fixture: not full {qstate(mon, mon.e)}"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 32, 0), f"C: message {mon.rows[mon.e]['mf']}"
    # Reads wrap: unit ri of the message is entry (qr + ri) mod 32, qr = 8.
    for ri in (0, 23, 24, 31):
        e = await lk(dut, mon, lk_rd=1, lk_ri=ri)
        await tick(dut)
        want = unit_value(pattern(8, 313 if ri == 0 else 320 + ri - 1), 1)
        assert mon.rows[e]["dout"] == want, f"C: read ri {ri} (entry {(8 + ri) % 32}) {mon.rows[e]['dout']:#x} want {want:#x}"
    b33 = pattern(8, 360)
    e0 = await clock_bits(dut, pads, mon, b33, 1, 2, 2)
    x = e0[-1] + 3
    k = await lk(dut, mon, at=x, lk_ack=1)
    await tick(dut, 4)
    assert mon.rises("pv")[-1] == x, "C: fixture: X"
    assert not mon.rises("lflag") and not mon.rises("lp"), "C: store full with an ACK at X + 1 is a loss"
    assert mon.rows[k]["pv"] == 1 and mon.rows[k]["wr"] == (c << 5) | 8 and mon.rows[k + 1]["pv"] == 0, \
        f"C: unit not written at X + 2 (rows {[mon.rows[e]['wr'] for e in range(x, x + 3)]})"
    assert qstate(mon, k) == (8, 8, 0) and qstate(mon, k + 1) == (9, 8, 1), f"C: {qstate(mon, k)}, {qstate(mon, k + 1)}"
    assert store_data(dut, c, 8) == unit_value(b33, 1), "C: entry 8"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_cfg_keeps_message(dut):
    """3.5: CFGB at C drops the unsent units: qw <- qr + f, qc <- f, the in-flight message is kept
    (check 20, storage part), then lp = 1. Same edge: ACK first (f = 0); a start latched at C = M
    is counted (check 35). N = 9: bpu = 2, unit limit 16. Then the ACK frees the message and a
    count-0 loss-1 message follows; its ACK clears lp."""
    c = 1
    rx = dict(cpin=SCK, nm1=8, msb=0, mode=1)
    wait = "".join(f"    LDI  R5, 255\nd{i}:\n    DJNZ R5, d{i}\n" for i in range(4))
    src = cfg_src(c, MOSI, **rx) + ctl_src(1 << c, START) + wait + cfgb_only(c, MOSI, **rx) + "    HALT\n"
    probes = u4_probes(dut, c)
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    cf = (await until_commit(dut, mon, is_ch(1), n=2, timeout=8000))[1] + 1    # channel edge Q
    mon.stop()
    pads.stop()

    async def run(tag, n_msg, n_more, ack_at_c=False, start_at_c=False, stc=c, pv_at_c=False):
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        for u in range(n_msg):
            await clock_bits(dut, pads, mon, pattern(9, 400 + u), 1, 2, 2)
        await tick(dut, 6)
        if not start_at_c:
            await lk(dut, mon, lk_st=1, lk_stc=c)
        for u in range(n_more):
            await clock_bits(dut, pads, mon, pattern(9, 450 + u), 1, 2, 2)
        await tick(dut, 6)
        assert mon.e < cf - 12, f"{tag}: fixture: units too late ({mon.e}, C = {cf})"
        if pv_at_c:  # the 9th edge at e0 = C - 4: X = C - 1, store write at C
            bits = pattern(9, 470)
            await clock_bits(dut, pads, mon, bits[:8], 1, 2, 2)
            set_uio(pads, SCK, 0)
            await tick(dut, 2)
            set_uio(pads, MOSI, bits[8])
            while mon.e < cf - 4:
                await tick(dut)
            set_uio(pads, SCK, 1)
        if ack_at_c:
            await lk(dut, mon, at=cf - 1, lk_ack=1)
        if start_at_c:
            await lk(dut, mon, at=cf - 1, lk_st=1, lk_stc=stc)
        while mon.e < cf + 2:
            await tick(dut)
        assert mon.chq(is_ch(1))[1] == cf, f"{tag}: fixture: CFG moved"
        return pads, mon

    # D: message of 10 in flight, 5 unsent units.
    pads, mon = await run("D", 10, 5)
    assert qstate(mon, cf - 1) == (15, 0, 15) and mon.rows[cf - 1]["lp"] == 0, f"D: before C {qstate(mon, cf - 1)}"
    assert qstate(mon, cf) == (10, 0, 10), f"D: after C (qw, qr, qc) {qstate(mon, cf)}, want (qr + f, 0, f = 10)"
    assert mon.rows[cf]["mf"] == (1, c, 10, 0) and mon.rows[cf]["lp"] == 1 and mon.rows[cf]["ls"] == 1, \
        f"D: message {mon.rows[cf]['mf']}, lp {mon.rows[cf]['lp']}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert qstate(mon, k) == (10, 10, 0) and mon.rows[k]["lp"] == 1, f"D: ACK {qstate(mon, k)}, lp {mon.rows[k]['lp']}"
    assert mon.rows[k]["rdy"] == 1 and mon.rows[k]["mu"] == 0 and mon.rows[k]["ml"] == 1, "D: count-0 loss-1 not ready"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 0, 1), f"D: loss message {mon.rows[mon.e]['mf']}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert mon.rows[k - 1]["lp"] == 1 and mon.rows[k]["lp"] == 0, "D: the ACK of the loss message does not clear lp at K"
    assert qstate(mon, k) == (10, 10, 0) and mon.rows[k]["rdy"] == 0, f"D: after the loss ACK {qstate(mon, k)}"
    mon.stop()
    pads.stop()

    # F: the same with the ACK at C: the ACK applies first, f = 0, the 5 units are dropped.
    pads, mon = await run("F", 10, 5, ack_at_c=True)
    assert qstate(mon, cf) == (10, 10, 0) and mon.rows[cf]["mf"] is None and mon.rows[cf]["lp"] == 1, \
        f"F: ACK + CFG at C: {qstate(mon, cf)}, lp {mon.rows[cf]['lp']}, want (10, 10, 0), lp 1"
    mon.stop()
    pads.stop()
    # F2: ACK at C with no unsent unit: nothing is dropped, lp stays 0.
    pads, mon = await run("F2", 10, 0, ack_at_c=True)
    assert qstate(mon, cf) == (10, 10, 0) and mon.rows[cf]["lp"] == 0, f"F2: {qstate(mon, cf)}, lp {mon.rows[cf]['lp']}"
    mon.stop()
    pads.stop()

    # G: a message of ch0 (empty) starts at C = M of a CFG on ch1: f(ch1) = 0, all 15 units dropped.
    pads, mon = await run("G", 10, 5, start_at_c=True, stc=0)
    assert mon.rows[cf]["mf"] == (1, 0, 0, 0) and qstate(mon, cf) == (0, 0, 0) and mon.rows[cf]["lp"] == 1, \
        f"G: {mon.rows[cf]['mf']}, {qstate(mon, cf)}, lp {mon.rows[cf]['lp']}"
    mon.stop()
    pads.stop()
    # H: the CFG at the store write edge of ch1: the unit in pv is dropped (qc <- f), lp = 1.
    pads, mon = await run("H", 10, 0, pv_at_c=True)
    assert mon.rises("pv")[-1] == cf - 1 and mon.rows[cf - 1]["wr"] == (c << 5) | 10, "H: fixture: write not at C"
    assert qstate(mon, cf) == (10, 0, 10) and mon.rows[cf]["lp"] == 1 and mon.rows[cf]["pv"] == 0, \
        f"H: {qstate(mon, cf)}, lp {mon.rows[cf]['lp']}, want (10, 0, 10), lp 1"
    mon.stop()
    pads.stop()

    # E: 20 units, message start latched at C = M: f = min(20, 16) = 16, 4 dropped.
    pads, mon = await run("E", 20, 0, start_at_c=True)
    assert mon.rows[cf - 1]["mf"] is None and mon.rows[cf]["mf"] == (1, c, 16, 0), f"E: message {mon.rows[cf]['mf']}"
    assert qstate(mon, cf) == (16, 0, 16) and mon.rows[cf]["lp"] == 1, f"E: C = M: {qstate(mon, cf)}, want (16, 0, 16)"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_loss_msg_bpu2(dut):
    """3.3 / check 29 storage part: bpu = 2 (N = 16, limit 16), 18 units, then a cause 2 loss.
    Messages of 16 units with loss = 0, then 2 units with loss = 1; that ACK clears lp."""
    c = 5
    src = cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=15, msb=1, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3))
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    for u in range(18):
        await clock_bits(dut, pads, mon, pattern(16, 500 + u), 1, 2, 2)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)
    set_uio(pads, CS, 1)
    await tick(dut, 8)
    r = mon.rows[mon.e]
    assert (r["lp"], r["pv"], r["qc"]) == (1, 0, 18), f"fixture: lp, pv, qc {r['lp'], r['pv'], r['qc']}"
    assert r["rdy"] == 1 and r["mu"] == 16 and r["ml"] == 0, f"qc 18 > limit 16: units {r['mu']}, loss {r['ml']}"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 16, 0), f"first message {mon.rows[mon.e]['mf']}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    r = mon.rows[k]
    assert qstate(mon, k) == (18, 16, 2) and r["lp"] == 1 and r["mu"] == 2 and r["ml"] == 1, f"after ACK 1 {qstate(mon, k)} {r['lp']}"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 2, 1), f"second message {mon.rows[mon.e]['mf']}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert qstate(mon, k) == (18, 18, 0) and mon.rows[k - 1]["lp"] == 1 and mon.rows[k]["lp"] == 0, "loss ACK: lp not cleared at K"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_ready_lp_pv(dut):
    """6.3 (check 31): lp = 1 with pv = 1 is not ready. 3 port priority: a link read held on the
    port blocks the store write; the 2nd unit is a cause 4 loss with unit 1 still in pv."""
    c = 3
    src = cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    async with forced(dut, lk_rd=1):
        e0 = (await clock_bits(dut, pads, mon, pattern(8, 600), 1, 2, 2))[-1]
        x2 = (await clock_bits(dut, pads, mon, pattern(8, 601), 1, 2, 2))[-1] + 3
        await tick(dut, 6)
        rel = mon.e
    await tick(dut, 3)
    assert not [e for e in range(e0, rel + 1) if mon.rows[e]["wr"] is not None], "a write while the link read holds the port"
    assert mon.rises("lp") == [x2], f"cause 4 at {mon.rises('lp')}, want {x2}"
    for e in range(x2, rel + 1):
        r = mon.rows[e]
        assert (r["lp"], r["pv"], r["qc"], r["rdy"], r["ml"]) == (1, 1, 0, 0, 0), f"row {e}: lp = 1, pv = 1 is ready {r}"
    # Released in row rel (after its sample): the write is at rel + 1.
    r = mon.rows[rel + 1]
    assert (r["pv"], r["qc"], r["rdy"], r["ml"]) == (0, 1, 1, 1), f"after the write at {rel + 1}: {r}"
    assert store_data(dut, c, 0) == unit_value(pattern(8, 600), 1), "entry 0 is not unit 1"
    mon.stop()
    pads.stop()


async def cause4(dut, pads, mon, seed):
    """Cause 4 loss: a link read holds the store port over two units. Returns (X of unit 2, release row)."""
    async with forced(dut, lk_rd=1):
        await clock_bits(dut, pads, mon, pattern(8, seed), 1, 2, 2)
        x2 = (await clock_bits(dut, pads, mon, pattern(8, seed + 1), 1, 2, 2))[-1] + 3
        await tick(dut, 6)
        rel = mon.e
    await tick(dut, 3)
    return x2, rel


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_stale_loss_ack(dut):
    """3.3, 6.4: the ACK of a loss message clears lp only if lp has stayed 1 since M. ch3: loss,
    message (1 unit, loss 1), CFGB NB = 1 clears lp (6.3: NB = 1 is not ready), CFGB NB = 0 and
    CTL start, a new cause 4 loss, then the ACK of the old message: lp stays 1 and the next
    message has loss = 1."""
    c = 3
    rx = dict(cpin=SCK, nm1=7, msb=1, mode=1)
    wait = "".join(f"    LDI  R5, 255\nd{i}:\n    DJNZ R5, d{i}\n" for i in range(2))
    src = (cfg_src(c, MOSI, **rx) + ctl_src(1 << c, START) + wait + cfgb_only(c, MOSI, nb=1, **rx)
           + "    LDI  R5, 40\nd8:\n    DJNZ R5, d8\n" + cfgb_only(c, MOSI, **rx) + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x18, host_val=0)
    c1, c2 = (e + 1 for e in (await until_commit(dut, mon, is_ch(1), n=3, timeout=8000))[1:3])    # channel edges Q
    c3 = (await until_commit(dut, mon, is_ch(3), n=2, timeout=8000))[1] + 1
    mon.stop()
    pads.stop()
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    x2, rel = await cause4(dut, pads, mon, 700)
    r = mon.rows[mon.e]
    assert (r["lp"], r["pv"], r["qc"], r["ml"]) == (1, 0, 1, 1), f"fixture: first loss {r}"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 1, 1), f"old message {mon.rows[mon.e]['mf']}"
    assert mon.e < c1 - 2, "fixture: too late for the CFGB"
    while mon.e < c1 + 1:
        await tick(dut)
    r = mon.rows[c1]
    assert (r["lp"], r["qc"], r["rdy"]) == (0, 1, 0), f"CFGB NB = 1 at C1: lp, qc, rdy {r['lp'], r['qc'], r['rdy']}, want 0, 1, 0"
    while mon.e < c3 + 2:
        await tick(dut)
    x2, rel = await cause4(dut, pads, mon, 710)
    r = mon.rows[mon.e]
    assert (r["lp"], r["pv"], r["qc"]) == (1, 0, 2), f"fixture: second loss {r}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert qstate(mon, k)[1:] == (1, 1) and mon.rows[k]["lp"] == 1, \
        f"stale ACK: qr, qc {qstate(mon, k)[1:]}, lp {mon.rows[k]['lp']}, want (1, 1), lp 1 (the new loss is not reported yet)"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 1, 1), f"next message {mon.rows[mon.e]['mf']}: want loss 1"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert mon.rows[k]["lp"] == 0, "the ACK of the new loss message does not clear lp"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / forced link inputs
async def test_u4_bpu2_latch_at_write(dut):
    """6.2: bpu = 2 (N = 13), unit limit 16. 3.3/6.2: units are latched from the flops after M - 1,
    so a store write at edge M is not in the message (it is in qc after M)."""
    c = 4
    src = cfg_src(c, MOSI, cpin=SCK, nm1=12, msb=0, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, u4_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    for u in range(18):
        await clock_bits(dut, pads, mon, pattern(13, 800 + u), 1, 2, 2)
    await tick(dut, 6)
    r = mon.rows[mon.e]
    assert (r["qc"], r["mu"], r["ml"]) == (18, 16, 0), f"qc 18, bpu 2: units {r['mu']}, want 16"
    await lk(dut, mon, lk_st=1, lk_stc=c)
    assert mon.rows[mon.e]["mf"] == (1, c, 16, 0), f"message {mon.rows[mon.e]['mf']}"
    k = await lk(dut, mon, lk_ack=1)
    await tick(dut)
    assert qstate(mon, k) == (18, 16, 2), f"ACK {qstate(mon, k)}"
    x = (await clock_bits(dut, pads, mon, pattern(13, 820), 1, 2, 2))[-1] + 3
    m = await lk(dut, mon, at=x, lk_st=1, lk_stc=c)
    await tick(dut)
    assert mon.rows[x]["wr"] == (c << 5) | 18, "fixture: write not at M"
    assert mon.rows[m]["mf"] == (1, c, 2, 0) and qstate(mon, m) == (19, 16, 3), \
        f"start at the write edge: {mon.rows[m]['mf']}, {qstate(mon, m)}, want 2 units, qc 3"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ U5: push host link sender
# Pins (6.1): uo[3:0] data, uio[7] = pin 15 toggle, uio[6] = pin 14 from the host. Host = chtb.HostLink
# (U10) through its cocotb `run` adapter. Expected edges from section 5: the host drives uio[6] at
# row r (r + 1 ns), s1 has it after edge r + 2, so a low drive at row r gives M = r + 3 (start rule),
# an ACK rise at row a gives K = a + 3. Transfer i: P_i = M + 1 + (i-1)R, toggle at P_i + R/2.
HPIN, TPIN = 14, 15


class PinHost(HostLink):
    """HostLink with extra rows: {row: level} replaces the uio[6] level the model drives at that row."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.extra = {}

    def step(self, e, tog, nib):
        v = super().step(e, tog, nib)
        if e in self.extra:
            v = self.pin[e] = self.extra[e]
        return v


def link_ld(rd, mask=0, rs=0):
    """CTL Rp, Rs, Rd with Rs[6] = 1: link load from Rd (section 4). Uses R1..R3."""
    return f"""
    LDI  R1, {mask}
    LDI  R2, {0x40 | rs}
    LDI  R3, {rd}
    CTL  R1, R2, R3
"""


def lk_probes(dut):
    ch = rtl(dut).chans
    return safe({"seq": lambda: sig(ch.hlink, "seq"), "qc": lambda: int(ch.qc.value),
                 "lp": lambda: sum(sig(chan(dut, i), "lp") << i for i in range(8))})


def qcof(mon, e, c):
    return (mon.rows[e]["qc"] >> (6 * c)) & 63


async def clock_pins(dut, pads, dpin, cpin, bits):
    """Rise-counted unit on any pin pair (as clock_bits, high 2, low 2, data 1 clock ahead)."""
    for b in bits:
        set_uio(pads, dpin, b)
        await tick(dut)
        set_uio(pads, cpin, 1)
        await tick(dut, 2)
        set_uio(pads, cpin, 0)
        await tick(dut, 2)


def nibbles(ch, loss, seq, data):
    """6.2: header, then low nibble first of each byte."""
    n = len(data)
    return [(loss << 3) | ch, (seq << 3) | (n >> 4), n & 15] + [x for b in data for x in (b & 15, b >> 4)]


def check_frame(mon, m, r, nibs, tag):
    """Section 5: uo[3:0] = transfer i on rows [P_i, P_i + R), uio[7] changes exactly at P_i + R/2."""
    p = [m + 1 + i * r for i in range(len(nibs))]
    t = p[-1] + r // 2
    end = p[-1] + min(r, r // 2 + 5)  # the next message can start at K + 1 >= T + 4 (P_1 >= T + 5)
    got = [mon.rows[e]["uo"] & 15 for e in range(p[0], end)]
    want = [n for n in nibs for _ in range(r)][:end - p[0]]
    assert got == want, f"{tag}: uo[3:0] per transfer from M + 1 = {p[0]}: {got[::r]}, want {nibs}, first bad row {p[0] + next(i for i in range(len(want)) if got[i] != want[i])}"
    tog = mon.changes(lambda e: mon.pad(e, TPIN), after=m)
    tog = [e for e in tog if e <= t + 4]
    assert tog == [x + r // 2 for x in p], f"{tag}: toggles {tog}, want {[x + r // 2 for x in p]} (M = {m})"
    return t


async def release_at(dut, hl):
    """Lower uio[6] (no host rule). Returns the first low row r: M = r + 3 if a channel is ready."""
    n = len(hl.pin)
    hl.release(rule=False)
    while True:
        await tick(dut)
        low = [e for e in sorted(hl.pin)[n - 1:] if hl.pin[e] == 0]
        if low:
            return low[0]


async def until_msgs(dut, hl, n, timeout=20000, status="taken"):
    for _ in range(timeout):
        if len([m for m in hl.msgs if m["status"] == status]) >= n:
            await tick(dut, 8)
            return
        await tick(dut)
    raise AssertionError(f"fixture: {n} {status} messages not seen, got {[(m['status'], m.get('ch')) for m in hl.msgs]}")


@cocotb.test(skip=GL)  # RTL probes
async def test_link_frame_ack_scan(dut):
    """Checks 1, 2, 6, 32, 40 and 6.3 scan order. One CTL starts ch0, ch1, ch5 and enables the link
    (R = 4, W = 256). uio[7]: oe = 0 and 0 before C, oe = 1 and level 0 from C + 1. 0x41 on ch1 with the
    pin high: no start for 10,000 clocks. Pin low at row r: M = r + 3, nibbles 1 0 1 1 4 at M + 1, 5,
    9, 13, 17, toggles 2 later. ACK rise at row M + 25: K = M + 28, qc(ch1) 1 -> 0, seq 0 -> 1. Then ch0
    and ch5 get one unit each with the pin high; after the ch1 ACK the scan starts at 2: ch5 then ch0."""
    pins = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1)
    pins += cfg_src(0, MISO, cpin=CS, nm1=7, msb=1, mode=1) + cfg_src(5, MISO, cpin=CS, nm1=7, msb=1, mode=1)
    src = pins + link_ld(0x08, mask=0x23, rs=START) + "    HALT\n"
    pads, mon = await boot(dut, src, {**lk_probes(dut), **safe(loss_probes(dut, 1))}, host_oe=0x7C, host_val=0x40)
    hl = PinHost(4, ack_delay=6)
    hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    c = (await until_commit(dut, mon, is_ch(3)))[0] + 1    # channel edge Q
    assert all((r["oe"] >> 7, r["uio"] >> 7) == (0, 0) for r in mon.rows[:c + 1]), "check 32: uio[7] driven before enable"
    assert (mon.rows[c + 1]["oe"] >> 6, mon.rows[c + 1]["uio"] >> 7) == (2, 0), \
        f"C + 1: oe[7:6] {mon.rows[c + 1]['oe'] >> 6:02b}, uio[7] {mon.rows[c + 1]['uio'] >> 7}, want 10, 0"
    assert mon.rows[c - 1]["run"] == 0 and mon.rows[c]["run"] == 1, "check 40: ch1 not started at C"
    await clock_bits(dut, pads, mon, [0, 1, 0, 0, 0, 0, 0, 1], 1, 2, 2)
    await tick(dut, 6)
    assert qcof(mon, mon.e, 1) == 1, "fixture: 0x41 not stored"
    while mon.e < c + 10_000:
        await tick(dut)
    assert not mon.changes(lambda e: mon.pad(e, TPIN), after=c + 2) and not mon.changes(lambda e: mon.rows[e]["uo"] & 15, after=c + 2), \
        "check 6: a message started with the pin high"
    r = await release_at(dut, hl)
    m = r + 3
    await until_msgs(dut, hl, 1)
    t = check_frame(mon, m, 4, [0b0001, 0b0000, 0b0001, 0b0001, 0b0100], "check 1")
    assert t == m + 19, f"T = {t}"
    assert hl.acks == [m + 25], f"fixture: ACK row {hl.acks}"
    k = m + 28
    assert (qcof(mon, k - 1, 1), qcof(mon, k, 1)) == (1, 0), f"check 2: qc(ch1) {qcof(mon, k - 1, 1)} -> {qcof(mon, k, 1)} at K = {k}"
    assert (mon.rows[k - 1]["seq"], mon.rows[k]["seq"]) == (0, 1), "check 2: seq not 0 -> 1 at K"
    m0 = hl.taken()[0]
    assert (m0["ch"], m0["loss"], m0["seq"], m0["bytes"]) == (1, 0, 0, b"\x41"), f"host got {m0}"
    # Scan order: ch0 and ch5 store a unit at the same time while the pin is high.
    hl.busy()
    await tick(dut, 4)
    u = pattern(8, 1000)
    await clock_pins(dut, pads, MISO, CS, u)
    await tick(dut, 6)
    assert qcof(mon, mon.e, 0) == 1 and qcof(mon, mon.e, 5) == 1, "fixture: ch0/ch5 units"
    r = await release_at(dut, hl)
    await until_msgs(dut, hl, 3)
    got = [(x["ch"], x["seq"], x["bytes"]) for x in hl.taken()[1:]]
    b = bytes([unit_value(u, 1)])
    assert got == [(5, 1, b), (0, 0, b)], f"6.3: after the ACK of ch1 the scan starts at 2: got {got}"
    m5 = r + 3
    check_frame(mon, m5, 4, nibbles(5, 0, 1, b), "ch5: M = next edge after the low sample")
    m0 = hl.acks[1] + 7  # ACK pulse high 4 rows, low from a + 4: M = a + 4 + 3
    check_frame(mon, m0, 4, nibbles(0, 0, 0, b), "ch0: after the ch5 ACK")
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_link_count32_r8_quiet(dut):
    """Check 34 / 21 quiet part / R = 8 / count 32: CTL link load Rd = 0xDD (R = 8, enable, W = 1,024,
    reserved bits 2 and 7:6 set: ignored). 32 units on ch2 are stored before C, the pin is low:
    M = C + W + 1 = C + 1,025. 67 transfers exact. A CTL with Rs[6] = 0 and Rd = 0 during the message
    does not change the link. ACK rise at row T: K = T + 3, qc 32 -> 0."""
    wait = "".join(f"    LDI  R5, 255\nd{i}:\n    DJNZ R5, d{i}\n" for i in range(16))
    src = (cfg_src(2, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << 2, START) + wait + link_ld(0xDD)
           + "".join(f"    LDI  R5, 255\ne{i}:\n    DJNZ R5, e{i}\n" for i in range(2))
           + "    LDI  R1, 0\n    LDI  R2, 0\n    LDI  R4, 0\n    CTL  R1, R2, R4\n    HALT\n")
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x58, host_val=0)
    hl = PinHost(8)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    c0 = (await until_commit(dut, mon, is_ch(3), settle=0))[0] + 1    # channel edge Q
    us = [pattern(8, 1100 + j) for j in range(32)]
    for x in us:
        await clock_bits(dut, pads, mon, x, 1, 2, 2)
    await tick(dut, 6)
    assert qcof(mon, mon.e, 2) == 32, "fixture: 32 units"
    eu = mon.e
    cs = [e + 1 for e in await until_commit(dut, mon, is_ch(3), n=3, timeout=12000, settle=0)]    # channel edges Q
    c = cs[1]
    assert eu < c, f"fixture: units after the link load ({eu}, C = {c}, first CTL {c0}, CTLs {cs})"
    await until_msgs(dut, hl, 1)
    m = c + 1025
    data = bytes(unit_value(x, 1) for x in us)
    t = check_frame(mon, m, 8, nibbles(2, 0, 0, data), "count 32, R = 8, M = C + 1025")
    assert m < cs[2] < t, f"fixture: the Rs[6] = 0 CTL at {cs[2]} is not in the message [{m}, {t}]"
    assert hl.taken()[0]["bytes"] == data and hl.acks == [t], f"host: {hl.taken()[0]['bytes'].hex()}, ACK {hl.acks}"
    k = t + 3
    assert (qcof(mon, k - 1, 2), qcof(mon, k, 2)) == (32, 0), f"ACK at K = T + 3: qc {qcof(mon, k - 1, 2)} -> {qcof(mon, k, 2)}"
    await tick(dut, 20)
    assert (mon.rows[mon.e]["oe"] >> 6) == 2, "the Rs[6] = 0 CTL changed the link pins"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_link_bpu_r32(dut):
    """Check 15 at R = 32: ch3 N = 12, unit 0xABC: count 2, nibbles C B A 0. ch4 N = 16, 17 units:
    messages of 16 units (32 bytes) and 1 unit (scan after the ch4 ACK wraps to ch4)."""
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=11, msb=1, mode=1) + cfg_src(4, MISO, cpin=CS, nm1=15, msb=1, mode=1)
           + link_ld(0x0B, mask=0x18, rs=START) + "    HALT\n")
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x7C, host_val=0x40)
    hl = PinHost(32)
    hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    await until_commit(dut, mon, is_ch(3))
    await clock_bits(dut, pads, mon, [(0xABC >> (11 - j)) & 1 for j in range(12)], 1, 2, 2)
    us = [pattern(16, 1200 + j) for j in range(17)]
    for x in us:
        await clock_pins(dut, pads, MISO, CS, x)
    await tick(dut, 6)
    assert (qcof(mon, mon.e, 3), qcof(mon, mon.e, 4)) == (1, 17), "fixture: units"
    r = await release_at(dut, hl)
    await until_msgs(dut, hl, 3, timeout=12000)
    check_frame(mon, r + 3, 32, [3, 0, 2, 0xC, 0xB, 0xA, 0x0], "N = 12, R = 32")
    v = [unit_value(x, 1) for x in us]
    got = [(x["ch"], x["count"], HostLink.units(x, 12 if x["ch"] == 3 else 16)) for x in hl.taken()]
    assert got == [(3, 2, [0xABC]), (4, 32, v[:16]), (4, 2, v[16:])], f"messages {got}"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_link_loss_ch2_ch5(dut):
    """Check 12: cause 2 loss on ch2 and ch5 in the same clock, qc = 0, scan at 0 after the link load:
    two count-0 loss-1 messages, ch2 (M = C + 257, nibbles 1010 0000 0000) then ch5. Each ACK clears lp."""
    one = dict(cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1)
    src = cfg_src(2, MOSI, **one) + cfg_src(5, MOSI, **one) + link_ld(0x08, mask=0x24, rs=START) + "    HALT\n"
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x5C, host_val=1 << (CS - 8))
    hl = PinHost(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    c = (await until_commit(dut, mon, is_ch(3), settle=0))[0] + 1    # channel edge Q
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)
    set_uio(pads, CS, 1)
    await tick(dut, 8)
    lp = mon.rises("lp")
    assert len(lp) == 1 and mon.rows[lp[0]]["lp"] == 0x24 and lp[0] < c + 250, f"fixture: loss rows {lp}"
    await until_msgs(dut, hl, 2)
    check_frame(mon, c + 257, 4, [0b1010, 0, 0], "check 12 ch2")
    got = [(x["ch"], x["loss"], x["count"], x["seq"]) for x in hl.taken()]
    assert got == [(2, 1, 0, 0), (5, 1, 0, 1)], f"check 12: {got}"
    k2, k5 = hl.acks[0] + 3, hl.acks[1] + 3
    assert (mon.rows[k2 - 1]["lp"], mon.rows[k2]["lp"], mon.rows[k5]["lp"]) == (0x24, 0x20, 0), "the ACKs do not clear lp at K"
    await tick(dut, 300)
    assert len(hl.msgs) == 2, f"extra messages {hl.msgs[2:]}"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_link_busy_resend(dut):
    """Section 5 Busy (R = 4, no timeout in U5). A: pin high rows M + 10 .. M + 40: the message runs to
    T, is not taken, no ACK; the resend starts at the edge after the first s1 = 0 sample after T + 1:
    low drive at row M + 41 -> M' = M + 44, same seq 0. B: one high row at T - 1 (s1 high after T + 1,
    the last busy sample): not taken, M' = T + 3. Its resend is ACKed at row T' (s1 rise after T' + 2,
    the first ACK sample): K = T' + 3, taken, seq 1."""
    src = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x08, mask=0x02, rs=START) + "    HALT\n"
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x58, host_val=0x40)
    hl = PinHost(4)
    hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    c = (await until_commit(dut, mon, is_ch(3)))[0]
    ua, ub = pattern(8, 1300), pattern(8, 1301)
    await clock_bits(dut, pads, mon, ua, 1, 2, 2)
    while mon.e < c + 260:
        await tick(dut)
    n = len(hl.pin)
    hl.release(rule=False)
    await tick(dut)
    r = [e for e in sorted(hl.pin)[n - 1:] if hl.pin[e] == 0][0]
    m = r + 3
    hl.extra.update({e: 1 for e in range(m + 10, m + 41)})
    await until_msgs(dut, hl, 1)
    a = bytes([unit_value(ua, 1)])
    t = check_frame(mon, m, 4, nibbles(1, 0, 0, a), "A first send")
    m2 = m + 44
    check_frame(mon, m2, 4, nibbles(1, 0, 0, a), "A resend")
    st = [(x["status"], x.get("seq")) for x in hl.msgs]
    assert st == [("busy", 0), ("taken", 0)], f"A: host saw {st}"
    k = hl.acks[0] + 3
    assert (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k]["seq"]) == (1, 0, 1), "A: the resend ACK"
    assert mon.rows[t + 6]["seq"] == 0 and qcof(mon, m2, 1) == 1, "A: the busy send was taken"
    # B
    hl.busy()
    await tick(dut, 4)
    await clock_bits(dut, pads, mon, ub, 1, 2, 2)
    await tick(dut, 6)
    n = len(hl.pin)
    hl.release(rule=False)
    await tick(dut)
    r = [e for e in sorted(hl.pin)[n - 1:] if hl.pin[e] == 0][0]
    m = r + 3
    b = bytes([unit_value(ub, 1)])
    hl.extra[m + 18] = 1                   # row T - 1
    await until_msgs(dut, hl, 2)
    t = check_frame(mon, m, 4, nibbles(1, 0, 1, b), "B first send")
    t2 = check_frame(mon, t + 3, 4, nibbles(1, 0, 1, b), "B: resend at T + 3")
    st = [(x["status"], x.get("seq")) for x in hl.msgs[2:]]
    assert st == [("busy", 1), ("taken", 1)] and hl.acks[1] == t2, f"B: host saw {st}, ACK rows {hl.acks}"
    k = t2 + 3
    assert (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k - 1]["seq"], mon.rows[k]["seq"]) == (1, 0, 1, 0), "B: ACK at row T"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=4000, timeout_unit="sec")
async def test_link_spi_e2e(dut):
    """End to end: ch_spi_target.asm as listed (one CTL starts ch0, ch1 and enables the push link,
    R = 4; MISO bytes from dmem). Four SPI mode 0 frames of one byte: the host model gets the
    MOSI bytes in order, each taken once."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    from test_spi_ch import listing, spi_frame
    await reset(dut)
    pads = Pads(dut)
    await load_dmem_pads(dut, pads, [0xB1, 0x4E, 0x07, 0xD8])
    pads.drive(host_oe=0x5C, host_val=1 << (CS - 8))
    await load(dut, pads, asm(listing("ch_spi_target.asm")))
    mon = Mon(dut)
    hl = PinHost(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    await until_commit(dut, mon, is_ch(3), settle=6)
    data = [0x5A, 0xC3, 0x81, 0x3C]
    for x in data:
        await spi_frame(dut, pads, mon, 0, [x], 3, 3, 5)
        await tick(dut, 10)
    await until_msgs(dut, hl, 1, timeout=2000)
    for _ in range(3000):
        if b"".join(x["bytes"] for x in hl.taken()) == bytes(data):
            break
        await tick(dut)
    got = [(x["ch"], x["bytes"].hex()) for x in hl.msgs]
    assert b"".join(x["bytes"] for x in hl.taken()) == bytes(data) and all(x["ch"] == 0 for x in hl.taken()), f"host got {got}"
    assert [x["status"] for x in hl.msgs] == ["taken"] * len(hl.msgs), f"host statuses {got}"
    task.cancel()
    mon.stop()
    pads.stop()


# ------------------------------------------------ U6: timeout, give-up, link load in flight
class Pin:
    """uio[6] the host drives at row e + 1 ns: the last set(row, level) with row <= e. No host
    model: nothing is ACKed unless the test drives it. s1 after edge e + 2 = the level of row e."""

    def __init__(self, lvl):
        self.ch = {-1: lvl}

    def set(self, row, lvl):
        self.ch[row] = lvl

    def pulse(self, row, n=4):
        """High on rows row .. row + n - 1: s1 high after edges row + 2 .. row + n + 1, K = row + 3."""
        self.ch[row], self.ch[row + n] = 1, 0

    def at(self, e):
        return self.ch[max(r for r in self.ch if r <= e)]

    async def run(self, dut, pads, mon):
        set_uio(pads, HPIN, self.at(-1))
        while True:
            await tick(dut)
            set_uio(pads, HPIN, self.at(mon.e))


def link_moves(mon, a, b):
    """Rows in (a, b] where uo[3:0] or uio[7] changes."""
    f = lambda e: (mon.rows[e]["uo"] & 15, mon.pad(e, TPIN))
    return [e for e in range(a + 1, b + 1) if f(e) != f(e - 1)]


async def until_row(dut, mon, e):
    while mon.e < e:
        await tick(dut)


def dly(n, tag):
    return "".join(f"    LDI  R5, 255\n{tag}{i}:\n    DJNZ R5, {tag}{i}\n" for i in range(n))


async def link_start(dut, src, seed, rd_pin=1):
    """Boot with the pin high, wait for the first CTL (C0), store one ch1 unit. Returns
    (pads, mon, pin, task, c0, unit bytes)."""
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x58, host_val=0x40)
    pin = Pin(rd_pin)
    task = cocotb.start_soon(pin.run(dut, pads, mon))
    c0 = (await until_commit(dut, mon, is_ch(3), settle=0))[0] + 1    # channel edge Q of the first CTL
    u = pattern(8, seed)
    await clock_bits(dut, pads, mon, u, 1, 2, 2)
    await tick(dut, 6)
    assert qcof(mon, mon.e, 1) == 1, "fixture: unit not stored"
    return pads, mon, pin, task, c0, bytes([unit_value(u, 1)])


def link_end(task, mon, pads):
    task.cancel()
    mon.stop()
    pads.stop()


U6_SRC = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x08, mask=0x02, rs=START)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_timeout_giveup(dut):
    """Check 3 and 6.4 give-up (R = 4, W = 256, count 1, O = M + 20). No ACK: sends at M, M + 277,
    M + 554 with identical nibbles (seq 0), then nothing for 10,000 clocks, qc stays 1. Pin high
    4 rows from h, low from h + 4: the 4th send at h + 7 (the edge after the low sample), count 1:
    resends at + 277 and + 554. That 3rd send is busy (pin high rows +5 .. +8): the busy high is the
    give-up high, the next send is at its T + 3 = + 576, and an ACK at its row T frees it."""
    pads, mon, pin, task, c0, a = await link_start(dut, U6_SRC + "    HALT\n", 1400)
    await until_row(dut, mon, c0 + 260)
    r = mon.e + 2
    pin.set(r, 0)
    m = r + 3
    nb = nibbles(1, 0, 0, a)
    await until_row(dut, mon, m + 554 + 10_000)
    for j, x in enumerate((m, m + 277, m + 554)):
        check_frame(mon, x, 4, nb, f"check 3 send {j + 1} at M + {x - m}")
    assert link_moves(mon, m + 19, m + 276) == [] and link_moves(mon, m + 277 + 19, m + 553) == [], "check 3: early resend"
    mv = link_moves(mon, m + 554 + 19, mon.e)
    assert mv == [], f"check 3: link moves after the 3rd send (give-up): rows {mv[:4]}"
    assert all(qcof(mon, e, 1) == 1 and mon.rows[e]["seq"] == 0 for e in range(m, mon.e + 1)), "check 3: data or seq changed"
    h = mon.e + 2
    pin.pulse(h)
    m4 = h + 7
    pin.pulse(m4 + 554 + 5)                      # busy in the 3rd send of the new count
    m6 = m4 + 554 + 22
    t6 = m6 + 19
    pin.pulse(t6)
    await until_row(dut, mon, t6 + 40)
    for j, x in enumerate((m4, m4 + 277, m4 + 554)):
        check_frame(mon, x, 4, nb, f"give-up: send {j + 1} at h + 7 + {x - m4}")
    assert link_moves(mon, h, m4) == [], "give-up: a send before the edge after the low sample"
    check_frame(mon, m6, 4, nb, "busy 3rd send = give-up high: resend at T + 3")
    assert link_moves(mon, m4 + 554 + 19, m6) == [], "busy 3rd send: extra moves"
    k = t6 + 3
    assert (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k - 1]["seq"], mon.rows[k]["seq"]) == (1, 0, 0, 1), "ACK of the send after give-up"
    link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_ack_window_edges(dut):
    """Checks 5, 7 (R = 4, W = 256, O = M + 20). A: rise seen at S = O + W (row M + 274): ACK at
    K = M + 277, no resend. B: 1-row pulse at row M + 100: ACK at K = M + 103. C: 1-row pulse at row
    M + 275 (S = O + W + 1, late): no ACK, resend at O + W + 1 = M + 277; that send sees the pulse
    as busy, so it resends at its T + 3 = M + 299, ACKed at its row T."""
    pads, mon, pin, task, c0, a = await link_start(dut, U6_SRC + "    HALT\n", 1410)
    await until_row(dut, mon, c0 + 260)
    seq, q = 0, 1
    for tag, off in (("A", 274), ("B", 100), ("C", 275)):
        if tag != "A":
            pin.set(mon.e + 2, 1)
            await tick(dut, 4)
            u = pattern(8, 1411 + len(tag) + off)
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
            await tick(dut, 6)
            a = bytes([unit_value(u, 1)])
        r = mon.e + 2
        pin.set(r, 0)
        m = r + 3
        pin.pulse(m + off, 1 if tag != "A" else 4)
        if tag == "C":
            m2 = m + 299
            pin.pulse(m2 + 19)
            k = m2 + 22
        else:
            k = m + off + 3
        await until_row(dut, mon, k + 300)
        check_frame(mon, m, 4, nibbles(1, 0, seq, a), f"{tag} first send")
        if tag == "C":
            check_frame(mon, m + 277, 4, nibbles(1, 0, seq, a), "C: late pulse, resend at O + W + 1")
            check_frame(mon, m2, 4, nibbles(1, 0, seq, a), "C: busy resend at T + 3")
            assert qcof(mon, m + 290, 1) == 1, "C: the late pulse was an ACK"
        got = (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k - 1]["seq"], mon.rows[k]["seq"])
        assert got == (1, 0, seq, 1 - seq), f"{tag}: qc, seq at K = {k}: {got}"
        mv = link_moves(mon, k - 3 if tag == "C" else m + 19, mon.e)
        assert mv == [], f"{tag}: link moves after the ACK (resend?): rows {mv[:4]}"
        seq = 1 - seq
    link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_busy_probes(dut):
    """Section 5 Busy, U5 review probes. A: pin low at row r (M = r + 3), high only at row r + 1
    (s1 high only after edge M): busy, resend at T + 3. B: high rows M + 5 .. M + 8, low again long
    before T + 1: busy, resend at T + 3. Each resend is ACKed at its row T."""
    pads, mon, pin, task, c0, a = await link_start(dut, U6_SRC + "    HALT\n", 1420)
    await until_row(dut, mon, c0 + 260)
    seq = 0
    for tag in "AB":
        if tag == "B":
            pin.set(mon.e + 2, 1)
            await tick(dut, 4)
            u = pattern(8, 1421)
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
            await tick(dut, 6)
            a = bytes([unit_value(u, 1)])
        r = mon.e + 2
        pin.set(r, 0)
        m = r + 3
        if tag == "A":
            pin.pulse(r + 1, 1)
        else:
            pin.pulse(m + 5)
        m2 = m + 22
        pin.pulse(m2 + 19)
        k = m2 + 22
        await until_row(dut, mon, k + 40)
        check_frame(mon, m, 4, nibbles(1, 0, seq, a), f"{tag} busy send")
        check_frame(mon, m2, 4, nibbles(1, 0, seq, a), f"{tag} resend at T + 3")
        got = (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k]["seq"])
        assert got == (1, 0, 1 - seq), f"{tag}: ACK of the resend {got}"
        seq = 1 - seq
    link_end(task, mon, pads)


async def ctl_offsets(dut, src):
    """Run src with the pin high (no message). Returns the CTL commit edges minus the first."""
    pads, mon = await boot(dut, src, host_oe=0x58, host_val=0x40)
    cs = await until_commit(dut, mon, is_ch(3), n=3, timeout=20000, settle=0)
    mon.stop()
    pads.stop()
    return [x - cs[0] for x in cs]


def ctl_at(mon, c0, d):
    """The second boot commits its CTLs at the edges measured by ctl_offsets (as channel edges Q)."""
    want = [c0 + x for x in d if c0 + x <= mon.e]
    got = mon.chq(is_ch(3))[:len(want)]
    assert got == want, f"fixture: CTL commits {got}, measured {want}"


@cocotb.test(skip=GL)  # RTL probes
async def test_link_load_disable_in_flight(dut):
    """Check 21, 6.4, U5 probe: link load disable at C1 = M + 10 (in transfer 3): uio[7] oe = 1 at
    row C1, 0 from C1 + 1, no link move until the enable. A unit stored while disabled is not sent.
    Link load enable at C2 with R = 8: the unACKed message from transfer 1, same content and seq 0,
    at M' = C2 + 257. ACK at its row T: qc 2 -> 1, seq 1, then the new unit with seq 1 at T + 7."""
    src = U6_SRC + dly(1, "p") + link_ld(0x00) + dly(1, "q") + link_ld(0x09) + "    HALT\n"
    d = await ctl_offsets(dut, src)
    assert d[1] > 300 and d[2] - d[1] > 120, f"fixture: CTL offsets {d}"
    pads, mon, pin, task, c0, a = await link_start(dut, src, 1430)
    c1, c2 = c0 + d[1], c0 + d[2]
    m = c1 - 10
    pin.set(m - 3, 0)
    await until_row(dut, mon, c1 + 4)
    nb = nibbles(1, 0, 0, a)
    got = [mon.rows[e]["uo"] & 15 for e in range(m + 1, c1 + 1)]
    assert got == [n for n in nb for _ in range(4)][:10], f"transfers before C1: {got}"
    assert (mon.oe(c1, TPIN), mon.oe(c1 + 1, TPIN)) == (1, 0), "uio[7] oe not released at C1 + 1"
    pin.set(mon.e + 2, 1)
    await tick(dut, 4)
    u = pattern(8, 1431)
    await clock_bits(dut, pads, mon, u, 1, 2, 2)
    pin.set(mon.e + 2, 0)
    b = bytes([unit_value(u, 1)])
    m2 = c2 + 257
    t2 = m2 + 1 + 4 * 8 + 4
    pin.pulse(t2)
    k = t2 + 3
    await until_row(dut, mon, k + 120)
    assert qcof(mon, c2, 1) == 2, "fixture: second unit"
    tg = mon.changes(lambda e: mon.pad(e, TPIN), after=c1 + 2)
    assert [e for e in tg if e <= m2] == [], f"uio[7] moves while disabled or quiet: rows {tg[:4]}"
    mv = link_moves(mon, c2 + 1, m2)          # uo[3:0] is the link's from C2 + 1 (section 5)
    assert mv == [], f"uo[3:0] moves in the quiet time: rows {mv[:4]}"
    check_frame(mon, m2, 8, nb, "check 21: resend from transfer 1 at C2 + 257, R = 8")
    got = (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k - 1]["seq"], mon.rows[k]["seq"])
    assert got == (2, 1, 0, 1), f"ACK at K = {k}: {got}"
    check_frame(mon, t2 + 7, 8, nibbles(1, 0, 1, b), "the unit stored while disabled")
    ctl_at(mon, c0, d)
    link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_load_same_edges(dut):
    """Link load with the same settings (R = 4, W = 256) at C1, message placed against C1:
    K: ACK at K = C1 counts (qc 1 -> 0, seq 1, no resend). SEND: C1 = M + 10 (transfer 3): the send stops,
    resend from transfer 1 at C1 + 257, seq 0. WIN: C1 = M + 25 (ACK window): resend from
    transfer 1 at C1 + 257, seq 0. START: the start would be at M = C1: no start, M = C1 + 257.
    GIVEUP: M = C1 - 900 (give-up after M + 554): resend at C1 + 257 without a pin pulse, then the
    count is 1: resends at + 277, + 554, then none at + 831. Each resend is not ACKed unless stated."""
    src = U6_SRC + dly(3, "p") + link_ld(0x08) + dly(3, "q") + link_ld(0x08) + "    HALT\n"
    d = await ctl_offsets(dut, src)
    assert d[1] > 1300 and d[2] - d[1] > 1200, f"fixture: CTL offsets {d}"
    for tag, back in (("K", 30), ("SEND", 10), ("WIN", 25), ("START", 0), ("GIVEUP", 900)):
        pads, mon, pin, task, c0, a = await link_start(dut, src, 1440 + back)
        c1 = c0 + d[1]
        m = c1 - back
        pin.set(m - 3, 0)
        nb = nibbles(1, 0, 0, a)
        if tag == "K":
            pin.pulse(c1 - 3)
            await until_row(dut, mon, c1 + 600)
            check_frame(mon, m, 4, nb, "K: send")
            got = (qcof(mon, c1 - 1, 1), qcof(mon, c1, 1), mon.rows[c1 - 1]["seq"], mon.rows[c1]["seq"])
            assert got == (1, 0, 0, 1), f"K: the ACK at K = C1 does not count: {got}"
            # 5 toggles: uio[7] = 1; a load that keeps the link on keeps it (no false toggle at C1 + 1)
            assert (mon.pad(c1, TPIN), mon.pad(c1 + 1, TPIN)) == (1, 1), "K: uio[7] moved at C1 + 1"
            mv = link_moves(mon, m + 19, mon.e)
            assert mv == [], f"K: resend after an ACK at C1: rows {mv[:4]}"
        else:
            m2 = c1 + 257
            ends = [m2] if tag != "GIVEUP" else [m2, m2 + 277, m2 + 554]
            await until_row(dut, mon, ends[-1] + (300 if tag == "GIVEUP" else 250))  # + 277: own timeout
            if tag == "SEND":
                got = [mon.rows[e]["uo"] & 15 for e in range(m + 1, c1 + 1)]
                assert got == [n for n in nb for _ in range(4)][:10], f"SEND: transfers before C1: {got}"
            if tag == "WIN":
                check_frame(mon, m, 4, nb, "WIN: first send")
            mv = link_moves(mon, c1 + 1, m2)
            assert mv == [], f"{tag}: link moves after C1 + 1 before C1 + 257: rows {mv[:4]}"
            if tag == "GIVEUP":
                for j, x in enumerate((m, m + 277, m + 554)):
                    check_frame(mon, x, 4, nb, f"GIVEUP: send {j + 1}")
                assert link_moves(mon, m + 554 + 19, m2) == [], "GIVEUP: send before the quiet time end"
            if tag == "START":
                assert link_moves(mon, c1 - 4, m2) == [], "START: a start in the clock of a link load"
            for x in ends:
                check_frame(mon, x, 4, nb, f"{tag}: resend at C1 + 257 + {x - m2}")
            mv = link_moves(mon, ends[-1] + 19, mon.e)
            assert mv == [], f"{tag}: extra moves rows {mv[:4]}"
            assert all(qcof(mon, e, 1) == 1 and mon.rows[e]["seq"] == 0 for e in range(m, mon.e)), f"{tag}: data or seq"
        ctl_at(mon, c0, d)
        link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_bpu2_r16(dut):
    """6.2 bpu 2 byte order at R = 16, N = 9 .. 16: unit with bit N - 1 set, 2 bytes low byte first,
    low nibble first, upper bits 0. ACK at row T: qc 1 -> 0."""
    for n in range(9, 17):
        src = cfg_src(1, MOSI, cpin=SCK, nm1=n - 1, msb=1, mode=1) + link_ld(0x0A, mask=0x02, rs=START) + "    HALT\n"
        pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x58, host_val=0x40)
        pin = Pin(1)
        task = cocotb.start_soon(pin.run(dut, pads, mon))
        c0 = (await until_commit(dut, mon, is_ch(3), settle=0))[0]
        u = [1] + pattern(n - 1, 1450 + n)
        await clock_bits(dut, pads, mon, u, 1, 2, 2)
        await until_row(dut, mon, c0 + 260)
        assert qcof(mon, mon.e, 1) == 1, f"fixture N = {n}: unit"
        r = mon.e + 2
        pin.set(r, 0)
        m = r + 3
        v = unit_value(u, 1)
        nb = nibbles(1, 0, 0, v.to_bytes(2, "little"))
        t = m + 1 + 6 * 16 + 8                 # last transfer 3 + 2 x count = 7
        pin.pulse(t)
        await until_row(dut, mon, t + 20)
        assert t == check_frame(mon, m, 16, nb, f"N = {n}, unit {v:#x}")
        assert (qcof(mon, t + 2, 1), qcof(mon, t + 3, 1)) == (1, 0), f"N = {n}: ACK"
        link_end(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=4000, timeout_unit="sec")  # RTL probes
async def test_link_quiet_long_w(dut):
    """Section 5 quiet time and timeout with W = 4,096 and 16,384 (R = 4): the unit is ready soon
    after C with the pin low: M = C + W + 1. No ACK: resend at O + W + 1 = M + 20 + W + 1."""
    for rd, w in ((0x28, 4096), (0x38, 16384)):
        src = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(rd, mask=0x02, rs=START) + "    HALT\n"
        pads, mon, pin, task, c0, a = await link_start(dut, src, 1460, rd_pin=0)
        m = c0 + w + 1
        m2 = m + 20 + w + 1
        await until_row(dut, mon, m2 + 40)
        nb = nibbles(1, 0, 0, a)
        assert link_moves(mon, c0 + 2, m) == [], f"W = {w}: a move in the quiet time"
        check_frame(mon, m, 4, nb, f"W = {w}: M = C + W + 1")
        assert link_moves(mon, m + 19, m2) == [], f"W = {w}: early resend"
        check_frame(mon, m2, 4, nb, f"W = {w}: resend at O + W + 1")
        link_end(task, mon, pads)


# U6 review probes
@cocotb.test(skip=GL)  # RTL probes
async def test_link_ld_at_timeout(dut):
    """Link load (same settings) at C1 = M + 276 (O + W), M + 277 (resend edge), M + 278:
    no resend before C1 + 257 (uio[7] kept at C1 + 1), resend at C1 + 257 seq 0,
    count restarts: + 277, + 554, none at + 831."""
    src = U6_SRC + dly(3, "p") + link_ld(0x08) + dly(3, "q") + link_ld(0x08) + "    HALT\n"
    d = await ctl_offsets(dut, src)
    for back in (276, 277, 278):
        pads, mon, pin, task, c0, a = await link_start(dut, src, 1500 + back)
        c1 = c0 + d[1]
        m = c1 - back
        pin.set(m - 3, 0)
        nb = nibbles(1, 0, 0, a)
        m2 = c1 + 257
        await until_row(dut, mon, m2 + 554 + 300)
        check_frame(mon, m, 4, nb, f"{back}: first send")
        mv = link_moves(mon, m + 19, c1 - (1 if back == 278 else 0)) if back != 278 else link_moves(mon, m + 19, m + 276)
        assert mv == [], f"{back}: moves before C1: {mv[:4]}"
        mv = link_moves(mon, c1, m2)
        assert mv == [], f"{back}: moves in quiet time: {mv[:4]}"
        for x in (m2, m2 + 277, m2 + 554):
            check_frame(mon, x, 4, nb, f"{back}: resend C1 + 257 + {x - m2}")
        mv = link_moves(mon, m2 + 554 + 19, mon.e)
        assert mv == [], f"{back}: 4th send without give-up: {mv[:4]}"
        assert all(mon.rows[e]["seq"] == 0 and qcof(mon, e, 1) == 1 for e in range(m, mon.e)), f"{back}: seq/qc"
        ctl_at(mon, c0, d)
        link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_w1024(dut):
    """Quiet time and timeout with W = 1,024: M = C + 1,025, resend at O + W + 1."""
    src = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x18, mask=0x02, rs=START) + "    HALT\n"
    pads, mon, pin, task, c0, a = await link_start(dut, src, 1460, rd_pin=0)
    m = c0 + 1025
    m2 = m + 20 + 1025
    await until_row(dut, mon, m2 + 40)
    nb = nibbles(1, 0, 0, a)
    assert link_moves(mon, c0 + 2, m) == [], "W 1024: move in quiet time"
    check_frame(mon, m, 4, nb, "W 1024: M = C + 1025")
    assert link_moves(mon, m + 19, m2) == [], "W 1024: early resend"
    check_frame(mon, m2, 4, nb, "W 1024: resend at O + W + 1")
    link_end(task, mon, pads)


@cocotb.test(skip=GL)  # RTL probes
async def test_link_giveup_other_ready(dut):
    """Give-up on ch1, then ch0 gets a unit: no start. Pin pulse: 4th send is ch1, ACK at its row T,
    then ch0 at T + 7 with seq 1."""
    src = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + cfg_src(0, MISO, cpin=CS, nm1=7, msb=1, mode=1)
    src += link_ld(0x08, mask=0x03, rs=START) + "    HALT\n"
    pads, mon = await boot(dut, src, lk_probes(dut), host_oe=0x7C, host_val=0x40)
    pin = Pin(1)
    task = cocotb.start_soon(pin.run(dut, pads, mon))
    c0 = (await until_commit(dut, mon, is_ch(3), settle=0))[0]
    u = pattern(8, 1600)
    await clock_bits(dut, pads, mon, u, 1, 2, 2)
    await tick(dut, 6)
    a = bytes([unit_value(u, 1)])
    await until_row(dut, mon, c0 + 260)
    r = mon.e + 2
    pin.set(r, 0)
    m = r + 3
    await until_row(dut, mon, m + 900)
    u0 = pattern(8, 1601)
    await clock_pins(dut, pads, MISO, CS, u0)
    await tick(dut, 6)
    b = bytes([unit_value(u0, 1)])
    assert qcof(mon, mon.e, 0) == 1, "fixture ch0"
    await until_row(dut, mon, m + 3000)
    mv = link_moves(mon, m + 554 + 19, mon.e)
    assert mv == [], f"a start during give-up: rows {mv[:4]}"
    h = mon.e + 2
    pin.pulse(h)
    m4 = h + 7
    t4 = m4 + 19
    pin.pulse(t4)
    await until_row(dut, mon, t4 + 60)
    check_frame(mon, m4, 4, nibbles(1, 0, 0, a), "4th send ch1")
    k = t4 + 3
    assert (qcof(mon, k - 1, 1), qcof(mon, k, 1), mon.rows[k]["seq"]) == (1, 0, 1), "ACK of 4th send"
    check_frame(mon, t4 + 7, 4, nibbles(0, 0, 1, b), "ch0 after ACK")
    link_end(task, mon, pads)


# ------------------------------------------------------------------ TX queue (docs/channels.md 2.1, U7)

def txq_probes(dut, chs):
    """Count, shifter byte, UR, L of each channel in chs; the refill grant (channel or None) and
    the txstore port of the clock; stall_c; the WAIT types."""
    cs = rtl(dut).chans
    p = {"g": lambda: int(cs.tg.value) if int(cs.tg_v.value) else None,
         "wen": lambda: int(cs.txstore.A_MEN.value) & int(cs.txstore.A_WEN.value),
         "ren": lambda: int(cs.txstore.A_MEN.value) & int(cs.txstore.A_REN.value),
         "stall": lambda: int(cs.stall_c.value), "ty": lambda: int(cs.ty.value)}
    for c in chs:
        h = chan(dut, c)
        p.update({f"fc{c}": (lambda h: lambda: sig(h, "fc"))(h), f"sh{c}": (lambda h: lambda: sig(h, "sh") & 0xFF)(h),
                  f"ur{c}": (lambda h: lambda: sig(h, "ur"))(h), f"l{c}": (lambda h: lambda: sig(h, "lflag"))(h),
                  f"q{c}": (lambda h: lambda: sig(h, "q"))(h)})
    return p


def pops(mon, c, after=1):
    """(edge, unit byte) of each pop of channel c (count down by 1; no push in that clock)."""
    r = mon.rows
    return [(e, r[e][f"sh{c}"]) for e in range(max(after, 1), len(r)) if r[e][f"fc{c}"] == r[e - 1][f"fc{c}"] - 1]


async def rise_at(dut, pads, mon, e0, high=1):
    """SCK rise driven after edge e0 (S = e0 + 2, a TX commit at S + 1 = e0 + 3), low `high` clocks later."""
    while mon.e < e0:
        await tick(dut)
    assert mon.e == e0, f"fixture: edge {e0} passed ({mon.e})"
    set_uio(pads, SCK, 1)
    await tick(dut, high)
    set_uio(pads, SCK, 0)


async def refill_bound(dut, u):
    """8 period TX channels (B = 1, N = u: one unit every u clocks), 34 entries each (34..1),
    one CTL start: every channel loads at the same edges. Returns (mon, first load edge L0)."""
    src = "".join(cfg_src(c, c, b=1, nm1=u - 1, mode=0, dir=1, il=1) for c in range(8))
    src += "    LDI  R6, 34\nfill:\n" + "".join(f"    PUSH {c}, R6, 0, 1\n" for c in range(8)) + "    DJNZ R6, fill\n"
    src += ctl_src(0xFF, START) + "    HALT\n"
    pads, mon = await boot(dut, src, txq_probes(dut, range(8)))
    c0 = (await until_commit(dut, mon, is_ch(3), settle=0))[0]
    await tick(dut, 34 * u)
    for _ in range(2000):                   # until every queue is empty (a starved channel takes longer)
        if all(mon.rows[-1][f"fc{c}"] == 0 for c in range(8)):
            break
        await tick(dut)
    await tick(dut, 2 * u + 4)
    mon.stop()
    pads.stop()
    assert all(mon.rows[c0 - 1][f"fc{c}"] == 34 for c in range(8)), "fixture: queues not full at the start"
    for c in range(8):
        got = [v for _, v in pops(mon, c, c0)]
        assert got == list(range(34, 0, -1)), f"u={u} ch{c}: data units {got} (order or a wrong unit)"
        assert not any(r[f"l{c}"] for r in mon.rows), f"u={u} ch{c}: L set (a TX queue never drops)"
    # D, F from the count = 34 - data units popped (no push after the start).
    for e in range(c0, mon.e + 1):
        for c in range(8):
            n = 34 - sum(1 for x, _ in pops(mon, c, c0) if x <= e)
            ty = mon.rows[e]["ty"]
            assert mon.rows[e][f"fc{c}"] == n, f"u={u} ch{c} edge {e}: count {mon.rows[e][f'fc{c}']}, want {n}"
            assert ((ty >> c) & 1, (ty >> (32 + c)) & 1) == (n != 34, n > 0), f"u={u} ch{c} edge {e}: D/F wrong at count {n}"
    return mon, pops(mon, 0, c0)[0][0]


@cocotb.test(skip=GL, timeout_time=600, timeout_unit="sec")
async def test_txq_refill_bound(dut):
    """2.1 Refill bound (check 26): 8 TX channels, 10-clock units, pops on one edge: every
    channel pops at L0 + 10k (k = 0..33), all 34 units in order, UR = 0 until the load that sees
    an empty queue at L0 + 340 (then E). Refill arbitration: after the common pop at L0 the reads
    are granted ch0 > ... > ch7 at L0 + 1 .. L0 + 8 (rows L0 .. L0 + 7)."""
    u = 10
    mon, l0 = await refill_bound(dut, u)
    for c in range(8):
        assert [e for e, _ in pops(mon, c, l0)] == [l0 + u * k for k in range(34)], f"ch{c}: pop edges"
        assert mon.rises(f"ur{c}") == [l0 + 34 * u], f"ch{c}: UR at {mon.rises(f'ur{c}')}, want {l0 + 34 * u}"
        for e in range(l0, mon.e + 1):
            assert (mon.rows[e]["ty"] >> (8 + c)) & 1 == (e >= l0 + 34 * u), f"ch{c} edge {e}: E wrong"
    assert [mon.rows[e]["g"] for e in range(l0 - 1, l0 + 9)] == [None] + list(range(8)) + [None], \
        f"grants {[mon.rows[e]['g'] for e in range(l0 - 1, l0 + 9)]}, want ch0..ch7 from L0 + 1"


@cocotb.test(skip=GL, timeout_time=600, timeout_unit="sec")
async def test_txq_refill_overload(dut):
    """2.1, bound broken: 8 channels with 7-clock units need 8 reads per 7 clocks on one port.
    Some channel peeks an empty head before its last data unit: an idle unit and UR = 1.
    The data is not wrong: every channel still sends 34..1 in order, and L stays 0."""
    mon, l0 = await refill_bound(dut, 7)
    early = [c for c in range(8) if mon.rises(f"ur{c}") and mon.rises(f"ur{c}")[0] < pops(mon, c, l0)[-1][0]]
    assert early, "no underrun with 7-clock units: the port served more than 1 read per clock"


async def refill_clock_n1(dut, u, rises):
    """8 clock-mode TX channels (N = 1, one shared SCK), 34 entries each (34..1), one CTL start.
    `rises` SCK rises u clocks apart. Every channel sends 34..1 in order and L stays 0.
    Returns (mon, E = the first commit edge)."""
    src = "".join(cfg_src(c, c, cpin=SCK, nm1=0, mode=1, dir=1, il=1) for c in range(8))
    src += "    LDI  R6, 34\nfill:\n" + "".join(f"    PUSH {c}, R6, 0, 1\n" for c in range(8)) + "    DJNZ R6, fill\n"
    src += ctl_src(0xFF, START) + "    HALT\n"
    pads, mon = await boot(dut, src, txq_probes(dut, range(8)), host_oe=0x08, host_val=0)
    c0 = (await until_commit(dut, mon, is_ch(3), settle=2))[0]
    assert all(mon.rows[c0][f"fc{c}"] == 34 for c in range(8)), "fixture: queues not full at the start"
    e0 = mon.e
    for k in range(rises):
        await rise_at(dut, pads, mon, e0 + u * k)
    await tick(dut, 4)
    mon.stop()
    pads.stop()
    for c in range(8):
        got = [v for _, v in pops(mon, c, e0)]
        assert got == list(range(34, 0, -1)), f"u={u} ch{c}: data units {got} (order or a wrong unit)"
        assert not any(r[f"l{c}"] for r in mon.rows), f"u={u} ch{c}: L set (a TX queue never drops)"
    return mon, e0 + 3


@cocotb.test(skip=GL, timeout_time=600, timeout_unit="sec")
async def test_txq_refill_clock_n1(dut):
    """2.1 Refill bound, clock mode N = 1 (check 26): the commit edge is also the next load point.
    9-clock rises: after the common pop at E the reads are granted ch0..ch7 at E+1..E+8, so ch7's
    read lands at E+9, the next commit. Its peek sees an empty head: the commit at E+18 is an idle
    unit, UR = 1. No other channel underruns by then. 10-clock rises: no UR on any channel."""
    mon, e = await refill_clock_n1(dut, 9, 68)
    assert [mon.rows[x]["g"] for x in range(e, e + 9)] == list(range(8)) + [None], \
        f"grants {[mon.rows[x]['g'] for x in range(e, e + 9)]}, want ch0..ch7 at E+1..E+8"
    assert mon.rises("ur7", e) and mon.rises("ur7", e)[0] == e + 18, f"ch7 UR at {mon.rises('ur7', e)}, want E+18"
    for c in range(7):
        assert all(x > e + 18 for x in mon.rises(f"ur{c}", e)), f"9 clocks ch{c}: UR at {mon.rises(f'ur{c}', e)}"
    mon, e = await refill_clock_n1(dut, 10, 34)
    for c in range(8):
        assert [x for x, _ in pops(mon, c, e)] == [e + 10 * k for k in range(34)], f"10 clocks ch{c}: pop edges"
        assert mon.rises(f"ur{c}") == [], f"10 clocks ch{c}: UR at {mon.rises(f'ur{c}')}"


async def txq_flush_run(dut, off):
    """ch3 clock TX (N = 1, rise), entries 4 then CTL flush at C, then 3 pushes. off = 0: no SCK.
    off = 1, 2: an SCK rise pops at C - off, so its refill read is granted at C (off 1) or in
    flight at C (off 2)."""
    c = 3
    vals, post = [0x5A, 0xC3, 0x96, 0x3C], [0xA7, 0x6E, 0xD9]
    src = cfg_src(c, MISO, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + "".join(push_src(c, v, 1) for v in vals)
    src += ctl_src(1 << c, START) + "    LDI  R5, 20\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, FLUSH)
    src += "".join(push_src(c, v, 1) for v in post) + "    HALT\n"
    pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
    return c, vals, post, pads, mon


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_txq_flush_refill(dut):
    """2.1 Flush at C: count = 0 from C. A read granted at C (off 1) or in flight at C (off 2) is
    discarded: count stays 0 at C + 1. The read pointer resets: the 3rd push after the flush is
    written to txstore {c, 0}. The peeked unit becomes an idle unit (UR at its commit); the three
    new entries then go out whole and in order."""
    c, vals, post, pads, mon = await txq_flush_run(dut, 0)
    await until_commit(dut, mon, is_ch(2), n=7)
    C = mon.chq(is_ch(3))[1]
    mon.stop()
    pads.stop()
    for off in (1, 2):
        c, vals, post, pads, mon = await txq_flush_run(dut, off)
        await rise_at(dut, pads, mon, C - off - 3)
        await until_commit(dut, mon, is_ch(2), n=7, settle=2)
        assert mon.chq(is_ch(3))[1] == C, "fixture: the CTL moved"
        r = mon.rows
        tag = f"off {off}"
        assert pops(mon, c) == [(C - off, vals[0])], f"{tag}: fixture: pop {pops(mon, c)}"
        assert r[C - off]["g"] == c and r[C - 1 - (off == 2)]["g"] == c, f"{tag}: refill read not granted at C + 1 - off"
        assert (r[C - 1][f"fc{c}"], r[C][f"fc{c}"], r[C + 1][f"fc{c}"]) == (3, 0, 0), \
            f"{tag}: counts at C-1..C+1 {[r[e][f'fc{c}'] for e in (C - 1, C, C + 1)]}, want 3, 0, 0"
        p = mon.chq(is_ch(2))[4:]
        assert [r[e][f"fc{c}"] for e in p] == [1, 2, 3], f"{tag}: counts after the flush pushes"
        assert int(rtl(dut).chans.txstore.mem[c << 5].value) == post[2], f"{tag}: 3rd push not at {{c, 0}}"
        e0 = mon.e
        for k in range(4):
            await rise_at(dut, pads, mon, mon.e + 1)
            await tick(dut, 3)
        await tick(dut, 4)
        assert mon.rises(f"ur{c}", e0) == [e0 + 4], f"{tag}: UR at {mon.rises(f'ur{c}', e0)}: the peeked unit is idle"
        assert [v for _, v in pops(mon, c, e0)] == post, f"{tag}: units after the flush {pops(mon, c, e0)}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_txq_peek_refill_lands(dut):
    """2.1 head only (SPI target case): clock TX N = 1, IL = 1, entries with bit 0 = 0. Rises
    2 clocks apart pop at P1 and P2 = P1 + 2; the refill read for P1 is granted at P1 + 1 and lands
    at P2. The peek at P2 sees the empty flop head: q = IL, no mixed unit. The next rise commits an
    idle unit (UR, count unchanged); the landed entry goes out whole at the rise after it."""
    c = 4
    vals = [0x5A, 0x3C, 0x96, 0xA4]
    src = (cfg_src(c, MISO, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + "".join(push_src(c, v, 1) for v in vals)
           + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=6)
    e0 = mon.e
    await rise_at(dut, pads, mon, e0)
    await rise_at(dut, pads, mon, e0 + 2)
    await rise_at(dut, pads, mon, e0 + 10)
    await rise_at(dut, pads, mon, e0 + 16)
    await tick(dut, 6)
    p1, p2, p3, p4 = e0 + 3, e0 + 5, e0 + 13, e0 + 19
    r = mon.rows
    assert pops(mon, c, e0) == [(p1, vals[0]), (p2, vals[1]), (p4, vals[2])], f"pops {pops(mon, c, e0)}"
    assert r[p1]["g"] == c, "refill read not granted at P1 + 1"
    assert (r[p2 - 1][f"q{c}"], r[p2][f"q{c}"]) == (0, 1), "peek at P2 did not see the empty head (q = IL)"
    assert mon.rises(f"ur{c}", e0) == [p3] and r[p3][f"fc{c}"] == r[p3 - 1][f"fc{c}"] == 2, \
        f"UR at {mon.rises(f'ur{c}', e0)}: want an idle unit at {p3}, count 2"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_txq_port_rule(dut):
    """2.1 Port rule and stall_c: ch5 has 2 flop entries, so its next PUSH must go to txstore.
    That PUSH has its channel edge at P (commit + 1); an SCK rise pops ch1 at P - 1, so ch1's refill
    read takes the port in the clock before P. In that clock: a read of ch1, no write, stall_c[5] = 1. ch1 then sends
    its entries whole and in order."""
    a, b = 1, 5
    vals = [0x66, 0x1B, 0xE4, 0x72]

    async def run():
        src = (cfg_src(a, MISO, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + cfg_src(b, 2, mode=0, dir=1, il=1)
               + "".join(push_src(a, v, 1) for v in vals) + push_src(b, 0x81, 1) + push_src(b, 0x42, 1)
               + ctl_src(1 << a, START) + "    LDI  R5, 8\nd:\n    DJNZ R5, d\n" + push_src(b, 0xBD, 1) + "    HALT\n")
        return await boot(dut, src, txq_probes(dut, [a, b]), host_oe=0x08, host_val=0)

    pads, mon = await run()
    P = (await until_commit(dut, mon, is_ch(2), n=7))[6] + 1    # channel edge Q
    mon.stop()
    pads.stop()
    pads, mon = await run()
    await rise_at(dut, pads, mon, P - 4)
    await until_commit(dut, mon, is_ch(2), n=7, settle=2)
    assert mon.chq(is_ch(2))[6] == P, "fixture: the PUSH moved"
    r = mon.rows[P - 1]
    assert pops(mon, a)[0] == (P - 1, vals[0]), f"fixture: ch1 pop {pops(mon, a)[:1]}"
    assert (r["g"], r["ren"], r["wen"], (r["stall"] >> b) & 1) == (a, 1, 0, 1), \
        f"clock before P: grant {r['g']} ren {r['ren']} wen {r['wen']} stall_c {r['stall']:#x}"
    assert not any(x["ren"] and x["wen"] for x in mon.rows), "a read and a write in one clock"
    e0 = mon.e
    for k in range(3):
        await rise_at(dut, pads, mon, mon.e + 1)
        await tick(dut, 3)
    await tick(dut, 4)
    assert [v for _, v in pops(mon, a, e0)] == vals[1:], f"ch1 units {pops(mon, a, e0)}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_txq_port_wait(dut):
    """2.1 Port rule: "A PUSH write and a refill read never use the txstore port in the same clock". 2.1 PUSH stall: the
    PUSH "waits ... while the entry must go to txstore and a refill read takes the port in that clock"; "The op after a
    PUSH that waited starts at the edge its entry enters ...: a 1-clock op commits at that edge". 2.1 No drop: "A TX queue
    never drops an entry. A PUSH never
    sets L". A PUSH that must go to txstore in the clock of a refill read (channel edge P) enters one clock later, at
    P + 1, and the op after it (LDI R4, 0x9E) commits at P + 1. It and the next PUSH are stored in order, L stays 0 on both
    channels. Both ways round for ch0 and ch5, outside a stream and inside one (isa.md Streaming, IN with Rd = 2 starts it:
    one op per clock, so without the wait the next op would commit at P). (Was test_txq_port_drop.)"""
    vals = [0x66, 0x1B, 0xE4, 0x72]
    for a, b, stream in ((0, 5, 0), (5, 0, 0), (0, 5, 1), (5, 0, 1)):
        tag = f"ch{a} reads, ch{b} PUSH, stream {stream}"
        src = (STREAM_SRC * stream
               + cfg_src(a, MISO, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + cfg_src(b, 2, mode=0, dir=1, il=1)
               + "".join(push_src(a, v, 1) for v in vals) + push_src(b, 0x81, 1) + push_src(b, 0x42, 1)
               + ctl_src(1 << a, START) + "    LDI  R5, 8\nd:\n    DJNZ R5, d\n" + push_src(b, 0xBD, 1)
               + push_src(b, 0x9E, 1) + "    HALT\n")
        pads, mon = await boot(dut, src, txq_probes(dut, [a, b]), host_oe=0x08, host_val=0)
        ref = await until_commit(dut, mon, is_ch(2), n=8)           # no SCK rise: no refill read, no wait
        P = ref[6] + 1                                              # channel edge Q of the 0xBD PUSH
        assert ref[7] - ref[6] == (2 if stream else 4), f"{tag}: fixture: LDI + PUSH take {ref[7] - ref[6]} clocks"
        mon.stop()
        pads.stop()
        pads, mon = await boot(dut, src, txq_probes(dut, [a, b]), host_oe=0x08, host_val=0)
        await rise_at(dut, pads, mon, P - 4)
        got = await until_commit(dut, mon, is_ch(2), n=8, settle=4)
        r = mon.rows
        assert got[6] == ref[6], f"{tag}: fixture: the 0xBD PUSH moved"
        assert (r[P - 1]["g"], r[P - 1]["wen"]) == (a, 0), f"{tag}: fixture: no refill read in the PUSH clock"
        cnt = [r[e][f"fc{b}"] for e in (P - 1, P, P + 1)]
        assert cnt == [2, 2, 3], f"{tag}: ch{b} count at P - 1, P, P + 1 {cnt}, want 2, 2, 3 (the PUSH enters one clock later)"
        assert not mon.rises(f"l{b}") and not mon.rises(f"l{a}"), \
            f"{tag}: L rises ch{b} {mon.rises(f'l{b}')} ch{a} {mon.rises(f'l{a}')}: a PUSH never sets L"
        assert not any(x["ren"] and x["wen"] for x in r), f"{tag}: a read and a write of txstore in one clock"
        mem = rtl(dut).chans.txstore.mem
        ent = [int(mem[(b << 5) | i].value) for i in range(2)]
        assert r[-1][f"fc{b}"] == 4 and ent == [0xBD, 0x9E], f"{tag}: count {r[-1][f'fc{b}']}, txstore {ent}, want 4, 0xBD then 0x9E"
        nxt = mon.commits(lambda w: w == 0x049E)                    # LDI R4, 0x9E: the op after the waiting PUSH
        assert nxt == [P + 1], f"{tag}: the op after the PUSH commits at {nxt}, want the edge the entry enters, P + 1 = {P + 1}"
        mon.stop()
        pads.stop()


# ------------------------------------------------------------------ waiting PUSH (docs/channels.md 2.1 PUSH stall, U8)

MARK = 0x075A                         # LDI R7, 0x5A: the op after the PUSH under test
MARK_SRC = "    LDI  R7, 0x5A\n"
STREAM_SRC = "    LDI  R7, 2\n    LDI  R0, 0\n    IN   R0, R0, R7\n"   # isa.md Streaming: "Start: a timed op with Rd=2 (IN or PSET) followed by non-timed ops"
QVALS = [(37 * i + 5) & 0xFF for i in range(35)]


def push_l(c):
    """PUSH to channel c with l = 1 (section 4: [11:9] c, [3] l)."""
    return lambda w: is_ch(2)(w) and (w >> 9) & 7 == c and (w >> 3) & 1


def fill_src(c, vals, others=()):
    """Clock TX channels (N = 1, SCK rise, DPIN = uo[channel], one unit per rise). Each channel of `others` gets 3 entries
    (2 flops + 1 in txstore, so its pop asks for a refill read, 2.1 Refill), then c gets vals."""
    src = "".join(cfg_src(x, x, cpin=SCK, nm1=0, mode=1, dir=1, il=1) for x in (*others, c))
    src += "".join(push_src(x, 0x40 + 16 * x + i, 1) for x in others for i in range(3))
    return src + "".join(push_src(c, v, 1) for v in vals)


def mask_of(*chs):
    return sum(1 << x for x in chs)


async def drain(dut, pads, mon, n, gap=12):
    """n SCK rises, gap clocks apart (>= 10 clocks per unit, 2.1 Refill bound). Each rise pops one N = 1 unit."""
    for _ in range(n):
        await rise_at(dut, pads, mon, mon.e, high=3)
        await tick(dut, gap - 3)
    await tick(dut, 6)


def txq_clean(mon, chs, tag):
    assert not any(x["ren"] and x["wen"] for x in mon.rows), f"{tag}: a read and a write of txstore in one clock (2.1 Port rule)"
    for c in chs:
        assert not mon.rises(f"l{c}"), f"{tag}: ch{c} L at {mon.rises(f'l{c}')} (2.1 No drop: a PUSH never sets L)"


def uart_frames(mon, pin, bt, n, lo=1):
    """Units of the UART frames on a pad, from the pad rows only (section 5, Period TX, SE = 1: start, N bits, stop, each B;
    LSB first; IL = 1). A fall starts a frame; every bit is read in its middle."""
    out, e = [], lo
    while e + bt * (n + 2) <= mon.e:
        if mon.pad(e - 1, pin) == 1 and mon.pad(e, pin) == 0:
            f = [mon.pad(e + bt // 2 + bt * j, pin) for j in range(n + 2)]
            assert (f[0], f[-1]) == (0, 1), f"UART frame {len(out)} at row {e}: {f}"
            out.append(sum(f[1 + j] << j for j in range(n)))
            e += bt // 2 + bt * (n + 1)
        e += 1
    return out


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_txq_push_wait_pins(dut):
    """Gate-level safe, pads only. 2.1 PUSH stall: a PUSH "waits in hardware while count = 34"; 2.1 No drop: "A TX queue
    never drops an entry"; section 4 PUSH: "Full TX queue: the PUSH stalls (2.1). It never drops". ch0 UART (B = 5, N = 8,
    SE = 1: one pop per 50 clocks) is started empty; the program then does 60 PUSHes with no wait of its own, at most 4
    clocks apart (isa.md: one op per 2 clocks outside a stream, LDI + PUSH). After k PUSHes at most 1 + 4k / 50 units have
    left, so the count must reach 34 by the 39th PUSH: every later PUSH meets a full queue and waits for a pop.
    All 60 units come out on uo0, whole and in push order. RTL only (fixture): the count reached 34; L stays 0."""
    from chtb import Mon
    from test_rx import Pads, asm, load, reset
    c, n, bt = 0, 60, 5
    vals = [(53 * i + 0x2B) & 0xFF for i in range(n)]
    src = cfg_src(c, 0, b=bt, nm1=7, mode=0, dir=1, se=1, il=1) + ctl_src(1 << c, START)
    src += "".join(push_src(c, v, 1) for v in vals) + "    HALT\n"
    await reset(dut)
    pads = Pads(dut)
    await load(dut, pads, asm(src))
    mon = Mon(dut, None if GL else txq_probes(dut, [c]), pads_only=GL)
    await tick(dut, 10 * bt * (n + 4) + 300)    # 60 units of 50 clocks, plus the program; fixed wait (no internal handle)
    mon.stop()
    pads.stop()
    got = uart_frames(mon, 0, bt, 8)
    assert got == vals, f"units on uo0 {[hex(x) for x in got]}, want the {n} pushed in order"
    if not GL:
        assert any(x[f"fc{c}"] == 34 for x in mon.rows), f"fixture: the queue was never full, max {max(x[f'fc{c}'] for x in mon.rows)}"
        txq_clean(mon, [c], "pins")


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_txq_port_wait_pins(dut):
    """Gate-level safe, pads only. 2.1 Port rule and PUSH stall: a PUSH waits "while the entry must go to txstore and a
    refill read takes the port in that clock"; 2.1 No drop. ch1..ch7 (clock TX, N = 1, 10 entries each) pop together on
    every SCK rise, 12 clocks apart: 7 refill reads take the port in 7 clocks in a row (2.1 Refill, "Priority: ch0 > ... >
    ch7 > PUSH write"), 8 times. Right after their CTL start the program does 30 PUSHes to ch0 (a UART, not started: 28 of
    them go to txstore), at most 4 clocks apart (isa.md: one op per 2 clocks), over at least 60 clocks: a PUSH has its
    channel edge inside the 7 read clocks of each pop that falls in that time. Then ch0 is started: all 30 units come
    out on uo0 in order. RTL only (fixture): a PUSH to ch0 had its channel edge in a clock with a read granted; L stays 0."""
    from chtb import Mon
    from test_rx import Pads, asm, load, reset
    n, bt = 30, 2
    vals = [(29 * i + 0x13) & 0x7F for i in range(n)]
    src = cfg_src(0, 0, b=bt, nm1=6, mode=0, dir=1, se=1, il=1)
    src += "".join(cfg_src(x, x, cpin=SCK, nm1=0, mode=1, dir=1, il=1) for x in range(1, 8))
    src += "    LDI  R6, 10\nfill:\n" + "".join(f"    PUSH {x}, R6, 0, 1\n" for x in range(1, 8)) + "    DJNZ R6, fill\n"
    src += ctl_src(0xFE, START) + "".join(push_src(0, v, 1) for v in vals) + ctl_src(1, START) + "    HALT\n"
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=0x08, host_val=0)
    await load(dut, pads, asm(src))
    mon = Mon(dut, None if GL else txq_probes(dut, range(8)), pads_only=GL)
    for _ in range(150):                        # SCK rises from the start; a channel that is not started ignores them
        await rise_at(dut, pads, mon, mon.e, high=3)
        await tick(dut, 9)
    await tick(dut, 9 * bt * (n + 4))
    mon.stop()
    pads.stop()
    got = uart_frames(mon, 0, bt, 7)
    assert got == vals, f"units on uo0 {[hex(x) for x in got]}, want the {n} pushed in order"
    if not GL:
        r = mon.rows
        assert any(r[q - 1]["g"] is not None for q in mon.chq(push_l(0))), "fixture: no PUSH to ch0 in the clock of a refill read"
        txq_clean(mon, range(8), "port pins")


@cocotb.test(skip=GL)  # RTL probes
async def test_push_full_waits(dut):
    """2.1 PUSH stall: "A PUSH with l = 1 to a TX channel waits in hardware while count = 34"; "no op commits in a clock in
    which the stage holds a stalled PUSH"; "The staging register keeps its bytes while the PUSH waits: it changes only at
    the edge the entry enters". 2.1 No drop: "A PUSH never sets L". 34 entries, nothing leaves. The 35th PUSH is PUSH b = 0, l = 0 (staging = 0x00C9) then PUSH b = 2, l = 1 (b = 2
    does not change the staging register, section 4). For 500 clocks after its commit: count stays 34, the op after it and
    the HALT do not commit, the staging register still holds 0x00C9, L stays 0."""
    c = 3
    src = (fill_src(c, QVALS[:34]) + ctl_src(1 << c, START)
           + f"    LDI  R4, 0xC9\n    PUSH {c}, R4, 0, 0\n    PUSH {c}, R4, 2, 1\n" + MARK_SRC + "    HALT\n")
    cs = rtl(dut).chans
    pads, mon = await boot(dut, src, {**txq_probes(dut, [c]), "stg": lambda: int(cs.pstg.value) & 0xFFFF},
                           host_oe=0x08, host_val=0)
    p = (await until_commit(dut, mon, push_l(c), n=35, settle=0))[34]
    await tick(dut, 500)
    rows = mon.rows[p:p + 500]
    assert mon.rows[p - 1][f"fc{c}"] == 34, "fixture: the queue is not full at the commit of the 35th PUSH"
    assert all(x[f"fc{c}"] == 34 for x in rows), f"count after the 35th PUSH {sorted({x[f'fc{c}'] for x in rows})}, want 34 only"
    late = mon.commits(lambda w: w in (MARK, 0x4000))
    assert not late, f"the op after the waiting PUSH committed at {late} (PUSH at {p})"
    assert all(x["stg"] == 0xC9 for x in rows), f"staging register in the wait {sorted({hex(x['stg']) for x in rows})}, want 0xc9"
    txq_clean(mon, [c], "full")
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=1500, timeout_unit="sec")  # RTL probes
async def test_push_full_pop_commit(dut):
    """Check 16 and 2.1 PUSH stall: "A pop at edge E on a full queue lets the entry of the stalled PUSH enter at E + 2 +
    j, j = refill reads of other channels granted ahead of it"; "The op after a PUSH that waited starts at the edge its
    entry enters ...: a 1-clock op commits at that edge".
    ch3 (N = 1, one pop per SCK rise) holds 34 entries, the 35th PUSH waits. One SCK rise driven after e0 pops at
    E = e0 + 3 (section 5: S = e0 + 2, commit at S + 1). With j = 0, 1, 2, 7 other channels (3 entries each) popping at E
    too: their reads and the read of ch3 are granted in channel order at E + 1 .. E + 1 + j (2.1 Refill: "Priority: ch0 >
    ... > ch7 > PUSH write"), the entry enters at E + 2 + j (count 33 until then) and the op after the PUSH commits at that
    same edge. Outside a stream and inside one (isa.md Streaming: IN with Rd = 2 starts it, LDI and CH ops keep it).
    The waiting entry is the last unit sent; all 35 go out in order; L stays 0."""
    c = 3
    for stream in (0, 1):
        for others in ((), (0,), (0, 5), (0, 1, 2, 4, 5, 6, 7)):
            j, tag = len(others), f"stream {stream} j={len(others)}"
            chs = [c, *others]
            src = (STREAM_SRC * stream + fill_src(c, QVALS[:34], others) + ctl_src(mask_of(*chs), START)
                   + f"    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n" + MARK_SRC + "    HALT\n")
            pads, mon = await boot(dut, src, txq_probes(dut, chs), host_oe=0x08, host_val=0)
            pc = await until_commit(dut, mon, push_l(c), n=35, settle=20)
            assert pc[33] - pc[32] == (2 if stream else 4), f"{tag}: fixture: LDI + PUSH take {pc[33] - pc[32]} clocks"
            assert not mon.commits(lambda w: w == MARK), f"{tag}: the op after the PUSH committed with the queue full"
            e0 = mon.e
            await rise_at(dut, pads, mon, e0, high=3)
            E, r = e0 + 3, mon.rows
            m = (await until_commit(dut, mon, lambda w: w == MARK))[0]
            await drain(dut, pads, mon, 34)
            assert (r[E - 1][f"fc{c}"], r[E][f"fc{c}"]) == (34, 33), f"{tag}: fixture: no pop at E = {E}"
            for x in others:
                assert (r[E - 1][f"fc{x}"], r[E][f"fc{x}"]) == (3, 2), f"{tag}: fixture: ch{x} did not pop at E"
            n = E + 2 + j
            cnt = [r[e][f"fc{c}"] for e in range(E, n + 1)]
            assert cnt == [33] * (n - E) + [34], f"{tag}: count from E to E + 2 + j {cnt}: the PUSH must enter at E + {2 + j}"
            gr = [r[E + i]["g"] for i in range(j + 2)]
            assert gr == sorted(chs) + [None], f"{tag}: reads granted from E + 1 {gr}, want {sorted(chs)} then none"
            assert m == n, f"{tag}: the op after the PUSH commits at E + {m - E}, want the edge the entry enters, E + {2 + j}"
            sent = [v for _, v in pops(mon, c)]
            assert sent == QVALS, f"{tag}: units sent {sent}: want the 35 in order, the waiting one last"
            txq_clean(mon, chs, tag)
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_push_back_to_back_33(dut):
    """2.1 U8 rule with the CH stage, the example: "count = 33, PUSH A commits at C - 1 ... decode of PUSH B in clock C sees
    count = 33 and no stall. A lands at C (count = 34), B is in the stage in clock C + 1 and finds the queue full ... the
    stage holds the PUSH ... the entry enters at a later edge". Two PUSHes on two edges in a row at count 33: A enters at
    its channel edge, B waits (count 34, the next op does not commit) until a unit leaves at E, and enters at E + 2.
    Both are sent, A then B, after the 33; L stays 0. The program streams from an IN with Rd = 2 (isa.md Streaming: "Start:
    a timed op with Rd=2 (IN or PSET) followed by non-timed ops"; LDI and CH ops keep it): one op per clock."""
    c, va, vb = 3, 0xA7, 0x3E
    src = (fill_src(c, QVALS[:33]) + ctl_src(1 << c, START) + STREAM_SRC + f"    LDI  R4, {va}\n    LDI  R5, {vb}\n"
           + f"    PUSH {c}, R4, 0, 1\n    PUSH {c}, R5, 0, 1\n" + MARK_SRC + "    HALT\n")
    pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
    pa, pb = (await until_commit(dut, mon, push_l(c), n=35, settle=0))[33:]
    assert pb == pa + 1, f"fixture: the two PUSHes commit at {pa}, {pb}, not on two edges in a row"
    await tick(dut, 300)
    r = mon.rows
    assert (r[pa][f"fc{c}"], r[pa + 1][f"fc{c}"]) == (33, 34), "PUSH A did not enter at its channel edge"
    assert all(x[f"fc{c}"] == 34 for x in r[pa + 1:]), "count changed with PUSH B waiting and nothing sent"
    assert not mon.commits(lambda w: w in (MARK, 0x4000)), "the op after PUSH B committed with the queue full"
    e0 = mon.e
    await rise_at(dut, pads, mon, e0, high=3)
    E = e0 + 3
    await until_commit(dut, mon, lambda w: w == MARK)
    await drain(dut, pads, mon, 34)
    cnt = [r[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
    assert cnt == [34, 33, 33, 34], f"count at E - 1 .. E + 2 {cnt}: PUSH B must enter at E + 2"
    sent = [v for _, v in pops(mon, c)]
    assert sent == QVALS[:33] + [va, vb], f"units sent {sent}: want the 33, then A, then B"
    txq_clean(mon, [c], "back to back")
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=900, timeout_unit="sec")  # RTL probes
async def test_push_full_stopped_reset(dut):
    """Section 1, limits: "PUSH to a TX queue that never drains stalls the core forever ... The stall has no timeout".
    2.1 PUSH stall: "A chip reset clears a waiting PUSH with everything else: its entry is not stored". A plain PUSH to a
    full queue of a channel that was never started: for 5,000 clocks the count stays 34 and the op after it does not commit.
    After a chip reset the queue is empty. A new program then runs (the core is free) and pushes one entry: the queue
    holds that entry only, the waiting one never shows up."""
    from chtb import Mon
    from test_rx import asm, load
    c, h = 3, chan(dut, 3)
    src = fill_src(c, QVALS[:34]) + f"    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n" + MARK_SRC + "    HALT\n"
    pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
    p = (await until_commit(dut, mon, push_l(c), n=35, settle=0))[34]
    await tick(dut, 5000)
    assert all(x[f"fc{c}"] == 34 for x in mon.rows[p:]), "count changed in the wait"
    assert not mon.commits(lambda w: w in (MARK, 0x4000)), "the op after the PUSH committed: the PUSH did not wait for good"
    txq_clean(mon, [c], "stopped")
    mon.stop()
    dut.rst_n.value = 0
    await tick(dut)
    dut.rst_n.value = 1
    await tick(dut)
    assert (sig(h, "fc"), sig(h, "lflag")) == (0, 0), f"after the reset: count {sig(h, 'fc')}, L {sig(h, 'lflag')}, want 0, 0"
    src = cfg_src(c, c, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + push_src(c, 0x6B, 1) + MARK_SRC + "    HALT\n"
    await load(dut, pads, asm(src))
    mon = Mon(dut, txq_probes(dut, [c]))
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=60)
    assert mon.commits(lambda w: w == MARK), "the new program did not run after the reset"
    q = mon.chq(push_l(c))[0]
    assert all(x[f"fc{c}"] == 1 for x in mon.rows[q:]), f"count after the reset and one PUSH {sorted({x[f'fc{c}'] for x in mon.rows[q:]})}, want 1"
    assert int(h.f.value) & 0xFFFF == 0x6B, f"queue head {int(h.f.value) & 0xFFFF:#x}, want 0x6b (not the waiting {QVALS[34]:#x})"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_wait_d_then_push_port(dut):
    """Section 4, WAIT types, D: "A PUSH after a WAIT D that found room waits only for the port (2.1)". 2.1 PUSH stall:
    "j <= 7 when every TX unit takes >= 10 clocks". ch3 is full (34), ch0..ch7 without ch3 hold 3 entries each; the program
    does WAIT D on ch3, then the PUSH. One SCK rise pops all 8 at E: the reads take the port at E + 1 .. E + 8 (2.1 Refill
    bound: "the reads are granted ch0 .. ch7 at E + 1 .. E + 8"). The PUSH commits after E, waits for the port (2.1 Port
    rule) and its entry is in the queue at E + 9 (= E + 2 + j with j = 7); never a read and a write in one clock; L stays 0; all 35 units of ch3 go out in order."""
    c, others = 3, (0, 1, 2, 4, 5, 6, 7)
    src = (fill_src(c, QVALS[:34], others) + ctl_src(0xFF, START)
           + f"    LDI  R4, {QVALS[34]}\n    LDI  R1, {1 << c}\n    LDI  R2, 0\n    LDI  R3, 0\n    WAIT R1, R2, R3\n"
           + f"    PUSH {c}, R4, 0, 1\n" + MARK_SRC + "    HALT\n")
    pads, mon = await boot(dut, src, txq_probes(dut, range(8)), host_oe=0x08, host_val=0)
    await until_commit(dut, mon, is_ch(4), settle=20)
    assert not mon.commits(push_l(c), after=mon.commits(is_ch(4))[0]), "fixture: the PUSH committed before there was room"
    e0 = mon.e
    await rise_at(dut, pads, mon, e0, high=3)
    E, r = e0 + 3, mon.rows
    await until_commit(dut, mon, lambda w: w == MARK)
    await drain(dut, pads, mon, 34)
    p = mon.commits(push_l(c))[34]
    assert all((r[E - 1][f"fc{x}"], r[E][f"fc{x}"]) == ((34, 33) if x == c else (3, 2)) for x in range(8)), "fixture: not all 8 popped at E"
    assert E < p + 1 <= E + 8, f"fixture: PUSH channel edge {p + 1} is not in the clocks of the reads, E + 1 .. E + 8 (E = {E})"
    n = next(e for e in range(E + 1, len(r)) if r[e][f"fc{c}"] == 34)
    assert n == E + 9, f"the entry is in the queue at E + {n - E} (PUSH commit at E + {p - E}), want E + 9: the first clock with no read"
    sent = [v for _, v in pops(mon, c)]
    assert sent == QVALS, f"units sent {sent}, want the 35 in order"
    txq_clean(mon, range(8), "wait D")
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_push_no_stall_cases(dut):
    """2.1 No stall: "PUSH with l = 0, or PUSH to an RX channel, never stalls. A push to an RX channel is ignored".
    ch6 TX (never started) holds 34 entries. Then PUSH ch6 with l = 0, and PUSH with l = 1 to ch2 (RX). Each op after
    them commits exactly as many clocks after the first of them as in the same program with 33 entries (queue not full).
    The count of ch6 stays 34, L = 0; on ch2 slot 0, uv and L do not change."""
    tx, rx = 6, 2
    gaps = []
    for n in (33, 34):
        src = (cfg_src(rx, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + cfg_src(tx, 2, mode=0, dir=1, il=1)
               + "".join(push_src(tx, v, 1) for v in QVALS[:n])
               + f"    LDI  R4, 0xE7\n    PUSH {tx}, R4, 1, 0\n" + MARK_SRC + f"    PUSH {rx}, R4, 0, 1\n    LDI  R7, 0x5B\n    HALT\n")
        probes = {**tx_probes(dut, tx), **{"rx_" + k: f for k, f in rx_probes(dut, rx).items()}}
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        p0 = (await until_commit(dut, mon, lambda w: is_ch(2)(w) and (w >> 9) & 7 == tx and not (w >> 3) & 1, settle=0))[0]
        await tick(dut, 300)
        ops = [mon.commits(f) for f in (lambda w: w == MARK, push_l(rx), lambda w: w == 0x075B, lambda w: w == 0x4000)]
        assert all(len(x) == 1 for x in ops), f"{n} entries: commits after the l = 0 PUSH {ops}: an op did not commit (stall)"
        gaps.append([x[0] - p0 for x in ops])
        r = mon.rows
        assert all(x["fc"] == n and x["lflag"] == 0 for x in r[p0:]), f"{n} entries: ch{tx} count or L changed"
        q = ops[1][0] + 1                                       # channel edge of the PUSH to the RX channel
        rxs = {(x["rx_slot0"], x["rx_uv"], x["rx_lflag"]) for x in r[q - 2:]}
        assert rxs == {(r[q - 2]["rx_slot0"], 0, 0)}, f"{n} entries: PUSH to the RX channel changed (slot 0, uv, L): {rxs}"
        mon.stop()
        pads.stop()
    assert gaps[1] == gaps[0], f"full queue: ops at {gaps[1]} after the l = 0 PUSH, not full: {gaps[0]} (no stall: the same)"


@cocotb.test(skip=GL, timeout_time=900, timeout_unit="sec")  # RTL probes
async def test_push_entry_is_rs_at_commit(dut):
    """2.1 PUSH stall: "The entry is the value Rs has, with forwarding, at the commit of the PUSH in the core; it is held
    in the stage"; section 4, Rs forwarding: "The forwarded value is taken at the commit and held in the CH stage".
    ch1 UART (B = 16) is sending, its queue is full: the count is 34 in the clock after the commit of the PUSH, so it
    waits. IN R2, R0, Rd (uio7 high: R0 0x00 -> 0x80, isa.md IN) and then PUSH R0: R0 at the commit of the PUSH is the
    forwarded 0x80. The entry sent last on uo2 is 0x80 (the register held 0x00 before the IN). All 36 units in order."""
    c, bt = 1, 16
    vals = [0x5D] + QVALS[:34]       # the first is popped at once, 34 fill the queue
    seen = set()
    for rd in (2, 3):
        for mid in ("", "    LDI  R5, 0x11\n"):
            tag = f"Rd={rd} mid={bool(mid)}"
            src = (cfg_src(c, 2, b=bt, nm1=7, mode=0, dir=1, se=1, il=1) + ctl_src(1 << c, START)
                   + "".join(push_src(c, v, 1) for v in vals)
                   + f"    LDI  R0, 0\n    LDI  R2, 0xFF\n    LDI  R3, {rd}\n    IN   R2, R0, R3\n{mid}"
                   + f"    PUSH {c}, R0, 0, 1\n" + MARK_SRC + "    HALT\n")
            pads, mon = await boot(dut, src, {**tx_probes(dut, c), **fwd_probes(dut, c)}, host_oe=0x80, host_val=0x80)
            p = (await until_commit(dut, mon, push_l(c), n=36, settle=0))[35]
            await until_commit(dut, mon, lambda w: w == MARK, timeout=600)
            await tick(dut, 37 * 10 * bt)
            assert mon.rows[p]["fc"] == 34, f"{tag}: fixture: count {mon.rows[p]['fc']} in the clock after the PUSH commit, the PUSH did not wait"
            seen.add(mon.rows[p - 1]["br"])
            got = uart_frames(mon, 2, bt, 8)
            assert got == vals + [0x80], f"{tag}: units on uo2 {[hex(x) for x in got]}, want the 35, then 0x80"
            assert not mon.rises("lflag"), f"{tag}: L set"
            mon.stop()
            pads.stop()
    assert {"fire", "wr"} <= seen, f"fixture: Rs paths of the PUSH {seen}, want the IN sample and the deferred IN write"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_push_l0_full_staging_pins(dut):
    """Gate-level safe, pads only. 2.1 No stall: "PUSH with l = 0 ... never stalls"; "A PUSH with l = 0 to a full queue
    writes its byte to the staging register as always". ch0 UART, 16-bit units (B = 16: one pop per 288 clocks), started
    empty: 35 PUSHes of one byte (first popped at once, then count 34, done within 35 x 4 clocks, isa.md one op per 2
    clocks). Then PUSH b = 1, l = 0 of 0xC9 with the queue full, then PUSH b = 0, l = 1 of 0x35 (waits for a pop).
    The last unit on uo0 is 0xC935. RTL only: the op after the l = 0 PUSH commits with the count still 34 since that PUSH
    (no pop in between, so it did not wait: "Only a pop or a chip reset ends the wait", section 1)."""
    from chtb import Mon
    from test_rx import Pads, asm, load, reset
    c, bt = 0, 16
    vals = [0x5D] + QVALS[:34]
    src = (cfg_src(c, 0, b=bt, nm1=15, mode=0, dir=1, se=1, il=1) + ctl_src(1 << c, START)
           + "".join(push_src(c, v, 1) for v in vals)
           + f"    LDI  R4, 0xC9\n    PUSH {c}, R4, 1, 0\n" + MARK_SRC + f"    LDI  R4, 0x35\n    PUSH {c}, R4, 0, 1\n    HALT\n")
    await reset(dut)
    pads = Pads(dut)
    await load(dut, pads, asm(src))
    mon = Mon(dut, None if GL else txq_probes(dut, [c]), pads_only=GL)
    await tick(dut, 18 * bt * 38 + 300)
    mon.stop()
    pads.stop()
    got = uart_frames(mon, 0, bt, 16)
    assert got == vals + [0xC935], f"units on uo0 {[hex(x) for x in got]}, want the 35 bytes, then 0xc935"
    if not GL:
        p0 = mon.commits(lambda w: is_ch(2)(w) and (w >> 9) & 7 == c and not (w >> 3) & 1)[0]
        m = mon.commits(lambda w: w == MARK)[0]
        cnt = {x[f"fc{c}"] for x in mon.rows[p0 - 1:m + 1]}
        assert cnt == {34}, f"count from the l = 0 PUSH (commit {p0}) to the next op (commit {m}) {sorted(cnt)}, want 34 only"
        txq_clean(mon, [c], "l = 0")


@cocotb.test(skip=GL)  # RTL probes
async def test_push_at_pop_edges(dut):
    """2.1 PUSH stall, PUSH and Port rule: a PUSH with its channel edge Q at E - 1, E and E + 1 of the pop at E of a full
    queue. Q = E - 1 and Q = E: count = 34 in the clock before Q, so it waits, and "A pop at edge E on a full queue lets
    the entry of the stalled PUSH enter at E + 2 + j" (j = 0). Q = E + 1: count is 33, the entry must go to txstore, and the refill read
    of the pop is granted at E + 1 (2.1 Refill) and takes the port in that clock: E + 2. In all three the entry enters at
    E + 2, the op after the PUSH commits at that edge ("starts at the edge its entry enters ...: a 1-clock op commits at that edge"), nothing is lost, the
    order is kept, L stays 0."""
    c = 3
    src = (fill_src(c, QVALS[:34]) + ctl_src(1 << c, START) + "    LDI  R5, 30\nd:\n    DJNZ R5, d\n"
           + f"    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n" + MARK_SRC + "    HALT\n")
    pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
    q = (await until_commit(dut, mon, push_l(c), n=35, settle=0))[34] + 1
    mon.stop()
    pads.stop()
    for d in (-1, 0, 1):
        tag = f"Q = E {d:+d}"
        E = q - d
        pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
        await rise_at(dut, pads, mon, E - 3, high=3)
        m = (await until_commit(dut, mon, lambda w: w == MARK))[0]
        await drain(dut, pads, mon, 34)
        r = mon.rows
        assert mon.chq(push_l(c))[34] == q, f"{tag}: fixture: the PUSH moved"
        cnt = [r[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
        assert cnt == [34, 33, 33, 34], f"{tag}: count at E - 1 .. E + 2 {cnt}, want 34, 33, 33, 34 (entry at E + 2)"
        assert m == E + 2, f"{tag}: the op after the PUSH commits at E + {m - E}, want E + 2"
        sent = [v for _, v in pops(mon, c)]
        assert sent == QVALS, f"{tag}: units sent {sent}, want the 35 in order"
        txq_clean(mon, [c], tag)
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_push_wait_in_timed_hold(dut):
    """2.1 PUSH stall: "A PUSH that waits inside a timed hold: the next timed op starts at the edge the entry enters, or at
    its normal time if that is later"; "A pop at edge E on a full queue lets the entry of the stalled PUSH enter at
    E + 2 + j" (j = 0 here: one channel). PSET uo7 low with a hold of Rd, the PUSH hidden in the hold, PSET uo7 high.
    With 33 entries (no wait) uo7 rises at its normal time: Rd clocks plus the cost of one hidden non-timed op after the
    fall (isa.md Fetch: "Rd=4 +1 ... Rd>=6 0", not streaming). With 34 entries the PUSH waits; the pop at E comes later
    than that normal time (fixture) and lets the entry in at E + 2: uo7 rises at E + 2. The start of a timed op is the
    edge its pin changes (isa.md Duration: "The start clock is one of the duration clocks"). Rd = 4 and 20.
    A normal time later than the edge the entry enters: test_push_port_wait_in_timed_hold_normal_time."""
    c = 3
    for rd, cost in ((4, 1), (20, 0)):
        for n in (33, 34):
            tag = f"Rd={rd} {n} entries"
            src = (fill_src(c, QVALS[:n]) + ctl_src(1 << c, START)
                   + f"    LDI  R5, 0x77\n    LDI  R6, {rd}\n    LDI  R4, {QVALS[34]}\n"
                   + f"    PSET R5, 0, R6\n    PUSH {c}, R4, 0, 1\n    PSET R5, 1, R6\n    HALT\n")
            pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
            await until_commit(dut, mon, push_l(c), n=n + 1, settle=30)
            E = None
            if n == 34:
                assert mon.pad(mon.e, 7) == 0, f"{tag}: uo7 rose with the PUSH waiting"
                e0 = mon.e
                await rise_at(dut, pads, mon, e0, high=3)
                await tick(dut, 40)
                E = e0 + 3
                cnt = [mon.rows[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
                assert cnt == [34, 33, 33, 34], f"{tag}: fixture: count at E - 1 .. E + 2 {cnt}"
            fall = next(e for e in range(1, mon.e) if mon.pad(e, 7) == 0)
            rise = next((e for e in range(fall, mon.e + 1) if mon.pad(e, 7) == 1), None)
            assert rise is not None, f"{tag}: uo7 did not rise"
            if n == 33:
                assert rise - fall == rd + cost, f"Rd={rd}: no wait: uo7 low for {rise - fall} clocks, want Rd + {cost} (isa.md)"
            else:
                assert fall + rd + cost < E + 2, f"{tag}: fixture: the entry enters at {E + 2}, not after the normal time {fall + rd + cost}"
                assert rise == E + 2, f"{tag}: uo7 rises at E + {rise - E}, want E + 2, the edge the entry enters (E = {E})"
            txq_clean(mon, [c], tag)
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_push_port_wait_in_timed_hold_normal_time(dut):
    """2.1 PUSH stall: "A PUSH that waits inside a timed hold: the next timed op starts at the edge the entry enters, or at
    its normal time if that is later". The set-up of test_txq_port_wait: ch0 (clock TX, N = 1) pops at a SCK rise and
    its refill read takes the txstore port in the clock of a PUSH to ch5 that must go to txstore, so that entry enters
    one clock late, at P + 1 (P = the channel edge of the PUSH). Here the PUSH stands between PSET uo7 low, Rd and PSET
    uo7 high. Normal time of the second PSET (isa.md Fetch, not streaming, "Cost of one non-timed op between two timed
    ops, in clocks after Rd: ... Rd=5 +2"): Rd + cost = 7 clocks after the fall. Fixture: P + 1 is earlier than that
    (P is measured; isa.md does not give the commit edge of the hidden PUSH). So uo7 rises at the normal time, with the
    port wait and without it (no SCK rise).
    Rd = 5 only: with a hold of 1 the entry cannot enter before the normal time in this program (owner 2027-01-01)."""
    a, b = 0, 5
    for rd, cost in ((5, 2),):
        src = (cfg_src(a, MISO, cpin=SCK, nm1=0, mode=1, dir=1, il=1) + cfg_src(b, 2, mode=0, dir=1, il=1)
               + "".join(push_src(a, v, 1) for v in (0x66, 0x1B, 0xE4, 0x72)) + push_src(b, 0x81, 1) + push_src(b, 0x42, 1)
               + ctl_src(1 << a, START) + "    LDI  R5, 8\nd:\n    DJNZ R5, d\n"
               + f"    LDI  R5, 0x77\n    LDI  R6, {rd}\n    LDI  R4, 0xBD\n"
               + f"    PSET R5, 0, R6\n    PUSH {b}, R4, 0, 1\n    PSET R5, 1, R6\n    HALT\n")
        P = None
        for wait in (0, 1):
            tag = f"Rd={rd} port wait {wait}"
            pads, mon = await boot(dut, src, txq_probes(dut, [a, b]), host_oe=0x08, host_val=0)
            if wait:
                await rise_at(dut, pads, mon, P - 4)               # pop at P - 1, refill read in the clock before P
            await until_commit(dut, mon, lambda w: w == 0x4000, settle=12)
            r, q = mon.rows, mon.chq(is_ch(2))[6]
            P = q if P is None else P
            assert q == P, f"{tag}: fixture: the PUSH moved (channel edge {q}, was {P})"
            cnt = [r[e][f"fc{b}"] for e in (P - 1, P, P + 1)]
            assert cnt == ([2, 2, 3] if wait else [2, 3, 3]), f"{tag}: fixture: ch{b} count at P - 1, P, P + 1 {cnt}"
            assert not wait or (r[P - 1]["g"], r[P - 1]["wen"]) == (a, 0), f"{tag}: fixture: no refill read in the PUSH clock"
            fall = next(e for e in range(1, mon.e) if mon.pad(e, 7) == 0)
            rise = next((e for e in range(fall, mon.e + 1) if mon.pad(e, 7) == 1), None)
            assert rise is not None, f"{tag}: uo7 did not rise"
            assert P + 1 < fall + rd + cost, f"{tag}: fixture: the entry edge {P + 1} is not earlier than the normal time {fall + rd + cost}"
            assert rise - fall == rd + cost, f"{tag}: uo7 low for {rise - fall} clocks, want the normal time Rd + {cost} (isa.md)"
            txq_clean(mon, [a, b], tag)
            mon.stop()
            pads.stop()


B8_OPS = {"JC": "    JC   R5, t\nt:\n", "RCV": "    RCV  R2, 5, 0\n", "WAIT": "    WAIT R1, R2, R3\n"}


@cocotb.test(skip=GL, timeout_time=1500, timeout_unit="sec")  # RTL probes
async def test_push_wait_then_2clock_op(dut):
    """2.1 PUSH stall: "The op after a PUSH that waited starts at the edge its entry enters ...: a 1-clock op commits at
    that edge, and a 2-clock op (JC, RCV) or a WAIT takes that edge as the commit edge of its own timing"; "A pop at edge
    E on a full queue lets the entry of the stalled PUSH enter at E + 2 + j" (j = 0). ch3 (N = 1, one pop per SCK rise)
    holds 34 entries, the 35th PUSH waits, one SCK rise pops at E = e0 + 3 (section 5), the entry enters at Y = E + 2.
    The op after the PUSH, then LDI R7 and LDI R6:
    JC (index 31, "constant 0 (always jumps)", to the next word), section 4 JC visibility rule: "in a stream the next op
    commits at Y + 2 ... not streaming, at Y + 3".
    RCV (ch5, never used), section 4 Fetch: "in a stream the next op commits at C + 2, else at C + 3".
    WAIT (ch3, type F "TX: count > 0", true at the first check), section 4 WAIT types: "With no hold before the WAIT: the
    next op commits at C + 2, the op after it at C + 4".
    Not streaming, and in a stream (isa.md Streaming: IN with Rd = 2 starts it; LDI and CH ops keep it; 2.1: "A
    waiting PUSH does not stop a stream")."""
    c = 3
    for stream in (0, 1):
        for name, code in B8_OPS.items():
            tag = f"{name} stream {stream}"
            src = (STREAM_SRC * stream + fill_src(c, QVALS[:34]) + ctl_src(1 << c, START)
                   + f"    LDI  R5, 31\n    LDI  R1, {1 << c}\n    LDI  R2, 0\n    LDI  R3, 4\n"
                   + f"    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n" + code + MARK_SRC + "    LDI  R6, 0xA5\n    HALT\n")
            pads, mon = await boot(dut, src, txq_probes(dut, [c]), host_oe=0x08, host_val=0)
            pc = await until_commit(dut, mon, push_l(c), n=35, settle=20)
            assert pc[33] - pc[32] == (2 if stream else 4), f"{tag}: fixture: LDI + PUSH take {pc[33] - pc[32]} clocks"
            assert not mon.commits(lambda w: w in (MARK, L2)), f"{tag}: an op after the PUSH committed with the queue full"
            e0 = mon.e
            await rise_at(dut, pads, mon, e0, high=3)
            E, r = e0 + 3, mon.rows
            await until_commit(dut, mon, lambda w: w == 0x4000, settle=6)
            cnt = [r[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
            assert cnt == [34, 33, 33, 34], f"{tag}: fixture: count at E - 1 .. E + 2 {cnt}: the entry must enter at E + 2"
            y = E + 2
            m, l2 = mon.commits(lambda w: w == MARK), mon.commits(lambda w: w == L2)
            if name == "WAIT":
                assert (m, l2) == ([y + 2], [y + 4]), f"{tag}: ops after the WAIT commit at {m}, {l2}, want Y + 2, Y + 4 (Y = {y}, the edge the entry enters)"
            else:
                k = 2 if stream else 3
                assert m == [y + k], f"{tag}: the op after the {name} commits at {m}, want Y + {k} (Y = {y}, the edge the entry enters)"
            txq_clean(mon, [c], tag)
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_rx_data_steady_time(dut):
    """Section 5, Data-in steady time (clock modes): "The bit taken is the level of DPIN at the first system clock edge
    after the sampling CPIN edge at the pin ... A change at the edge or before it is taken as the new level"; "DPIN must
    be steady from the sampling edge until 1 clock after it". ch2 RX, SCK rise, 8 bits. In each bit MOSI changes from
    `old` to ~old at `off` clocks from the SCK rise (both driven at e0 + 1 ns). off = -2, -1, 0: the new level is taken;
    off = 1, 2, 3: the old level. The old levels are a mixed pattern, so rises and falls are both in each unit.
    Nothing is driven inside the 0 to 1 clock window."""
    c = 2
    src = cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=6)
    for off in (-2, -1, 0, 1, 2, 3):
        pat = pattern(8, 91 + off)
        for old in pat:
            set_uio(pads, MOSI, old)
            for i in range(8):
                if i == 4:
                    set_uio(pads, SCK, 1)
                if i == 4 + off:
                    set_uio(pads, MOSI, 1 - old)
                await tick(dut)
            set_uio(pads, SCK, 0)
            await tick(dut, 3)
        await tick(dut, 6)
        want = unit_value([1 - b if off <= 0 else b for b in pat], 1)
        got = mon.rows[mon.e]["slot0"]
        assert got == want, f"MOSI change {off:+d} clocks from the SCK rise: unit {got:#04x}, want {want:#04x} (old levels {pat})"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_cfg_clears_l(dut):
    """Section 4, CFGA: "Channel c stops. TX queue (2.1), pv, uv, k, L, UR clear"; CFGB: "Same clear as CFGA". L of an RX
    NB = 1 channel (ch3: a unit overwritten in slot 0, section 2 RX unit done) and L of a TX channel (ch6: a queued unit
    cut by the gate after 3 of 8 bits, section 2 Gate goes inactive) are 1 before the channel edge of the CFGA / CFGB of
    that channel and 0 from it. The CFG of ch3 does not clear L of ch6."""
    rx = dict(cpin=SCK, nm1=3, msb=1, mode=1, nb=1)
    tx = dict(cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=1)
    h3, h6 = chan(dut, 3), chan(dut, 6)
    for fn, only in ((0, cfga_only), (1, cfgb_only)):
        src = (cfg_src(3, MOSI, **rx) + cfg_src(6, 3, **tx) + push_src(6, 0x5C, 1) + ctl_src(0x48, START)
               + "    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + only(3, MOSI, **rx) + only(6, 3, **tx) + "    HALT\n")
        pads, mon = await boot(dut, src, {"l3": lambda: sig(h3, "lflag"), "l6": lambda: sig(h6, "lflag")},
                               host_oe=0x1C, host_val=0)
        await until_commit(dut, mon, is_ch(3), settle=4)
        await clock_bits(dut, pads, mon, pattern(8, 73)[:3], 1, 2, 2)
        set_uio(pads, CS, 1)             # ch6: gate inactive after 3 of 8 bits
        await tick(dut, 2)
        await clock_bits(dut, pads, mon, pattern(8, 73)[3:], 1, 2, 2)
        await until_commit(dut, mon, is_ch(fn), n=4, settle=3)
        q3, q6 = mon.chq(is_ch(fn))[2:4]
        r, tag = mon.rows, "CFGB" if fn else "CFGA"
        assert (r[q3 - 1]["l3"], r[q3 - 1]["l6"]) == (1, 1), f"{tag}: fixture: L before the CFG: ch3 {r[q3 - 1]['l3']}, ch6 {r[q3 - 1]['l6']}"
        assert (r[q3]["l3"], r[q3]["l6"]) == (0, 1), f"{tag} of ch3 at {q3}: L ch3 {r[q3]['l3']}, ch6 {r[q3]['l6']}, want 0, 1"
        assert (r[q6 - 1]["l6"], r[q6]["l6"]) == (1, 0), f"{tag} of ch6 at {q6}: L {r[q6 - 1]['l6']} -> {r[q6]['l6']}, want 1 -> 0"
        assert not any(x["l3"] or x["l6"] for x in r[q6:]), f"{tag}: L set again"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_reset_releases_pads(dut):
    """Reset while ch0 (open drain, uio2) and ch7 (push-pull, uio5) drive low: both pads are released at once,
    without a clock edge, and the channels are stopped."""
    src = (cfg_src(0, 10, mode=0, dir=1, od=1, il=0) + cfg_src(7, 13, mode=0, dir=1, il=0)
           + ctl_src(0x81, START) + "    HALT\n")
    pads, mon = await boot(dut, src)
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=6)
    mon.stop()
    assert (int(dut.uio_oe.value) & 0x24, int(dut.uio_out.value) & 0x24) == (0x24, 0), "fixture: pads not driven low"
    dut.rst_n.value = 0
    await Timer(2, unit="ns")
    assert int(dut.uio_oe.value) == 0, f"oe {int(dut.uio_oe.value):#x} in reset"
    await tick(dut)
    dut.rst_n.value = 1
    await tick(dut)
    assert [sig(chan(dut, c), "run") for c in (0, 7)] == [0, 0], "channel runs after reset"
    pads.stop()


@cocotb.test(skip=GL, timeout_time=900, timeout_unit="sec")
async def test_txq_uart_hello(dut):
    """Check 17: "HELLO!" + 30 bytes, UART 1 Mbaud (B = 60 at 60 MHz), SE = 1, IL = 1, LSB first.
    The program waits on TX D (count < 34) before each PUSH. All 36 bytes come out in order,
    each frame start, 8 data, stop; UR = 0, L = 0."""
    c, bt = 0, 60
    data = list(b"HELLO!") + [(73 * i + 17) & 0xFF for i in range(30)]
    src = cfg_src(c, 0, b=bt, nm1=7, mode=0, dir=1, se=1, il=1) + ctl_src(1 << c, START)
    src += "    LDI  R1, 1\n    LDI  R2, 0\n    LDI  R3, 0\n"
    src += "".join(f"    WAIT R1, R2, R3\n    LDI  R4, {v}\n    PUSH {c}, R4, 0, 1\n" for v in data) + "    HALT\n"
    pads, mon = await boot(dut, src, txq_probes(dut, [c]))
    await until_commit(dut, mon, is_ch(3), settle=0)
    await tick(dut, 36 * 10 * bt + 400)
    mon.stop()
    pads.stop()
    lv = [mon.pad(e, c) for e in range(mon.e + 1)]
    got, e = [], mon.commits(is_ch(3))[0]
    while e < mon.e and len(got) < 37:
        if lv[e - 1] == 1 and lv[e] == 0:
            mid = [e + bt // 2 + bt * j for j in range(10)]
            assert mid[-1] <= mon.e, "fixture: run too short"
            fr = [lv[m] for m in mid]
            assert fr[0] == 0 and fr[9] == 1, f"byte {len(got)}: bad frame {fr}"
            got.append(sum(fr[1 + j] << j for j in range(8)))
            e = mid[9]
        e += 1
    assert got == data, f"bytes {[hex(x) for x in got]}"
    assert not any(r[f"ur{c}"] or r[f"l{c}"] for r in mon.rows), "UR or L set"


# ------------------------------------------------------------- CFGB Rp[4] = CK
@cocotb.test(skip=GL)  # RTL probes
async def test_ck_ignored(dut):
    """CK = 1 (CFGB Rp[4]) changes nothing for RX, period TX, FB = 1, a CPIN on ui, and with a unit always
    queued: every pad and flag is the same as with CK = 0, and the CPIN pad is never driven."""
    cases = {"rx": dict(dir=0, mode=1, cpin=11), "rx fall": dict(dir=0, mode=2, cpin=11),
             "period": dict(dir=1, mode=0, cpin=11, b=9), "uart": dict(dir=1, mode=0, se=1, cpin=11, b=9),
             "wl": dict(dir=1, mode=0, wl=1, od=1, il=1, cpin=11, b=9), "fb": dict(dir=1, mode=2, fb=1, cpin=11),
             "fb rise": dict(dir=1, mode=1, fb=1, cpin=11),  # the only one with the clock low at a load
             "ui": dict(dir=1, mode=2, cpin=3), "queued": dict(dir=1, mode=2, cpin=11)}
    for c, (name, kw) in enumerate(cases.items()):
        c %= 8
        tr = []
        for ck in (0, 1):
            h = chan(dut, c)
            nw = 8 if name == "queued" else 1
            src = cfg_src(c, 10, **({"nm1": 4} | kw))
            k = src.rindex("LDI  R1, ") + 9
            e = src.index("\n", k)
            src = src[:k] + str(int(src[k:e]) | ck << 4) + src[e:]
            src += "".join(push_src(c, 0x15 ^ w, 1) for w in range(nw)) + ctl_src(1 << c, START) + "    HALT\n"
            pads, mon = await boot(dut, src, {"jst": lambda h=h: sig(h, "jst")}, host_oe=0x08 | (0x04 if "rx" in name else 0),
                                   od=0 if name != "wl" else 0x04)
            q = (await until_commit(dut, mon, is_ch(3)))[0]
            assert sig(h, "ck") == ck, "fixture: CK"
            for x in range(24):
                set_uio(pads, 11, x & 1)
                set_ui(dut, 3, x & 1)
                await tick(dut, 7)
            assert not any(mon.oe(e, 11) for e in range(mon.e)), f"{name}: CPIN pad driven"
            tr.append([(r["uo"], r["uio"], r["oe"], r["jst"]) for r in mon.rows[q:q + 170]])
            mon.stop()
            pads.stop()
        assert tr[0] == tr[1], f"{name}: CK = 1 differs"


# ------------------------------------------------------------------ CH stage (section 4, CH stage; section 5, channel edge)

@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_rcv_cost(dut):
    """CH stage (section 4, Fetch): RCV takes 2 clocks like JC. In a stream the next op commits at
    C + 2, not streaming at C + 3 (the same as JC). RCV of a channel that never ran: Rn <- 0."""
    async def gap(src):
        pads, mon = await boot(dut, src, addr_probe(dut), host_oe=0x00, host_val=0)
        await until_commit(dut, mon, lambda w: w == 0x4000)
        rows = [(e, r["cmt"]) for e, r in enumerate(mon.rows) if r["cmt"] is not None]
        r4 = int(dut.DUT.datapath.regs.mem[4].value)
        mon.stop()
        pads.stop()
        j = [k for k, (_, w) in enumerate(rows) if w >> 12 == 9 or w >> 12 == 0xF][0]
        return rows[j + 1][0] - rows[j][0], r4
    body = "    LDI  R7, 0x88\n    LDI  R5, 0x1F\n    LDI  R3, 2\n    LDI  R6, 0\n    LDI  R4, 0x6B\n"
    for name, pre, want in (("stream", "    IN   R6, R6, R3\n", 2), ("no stream", "", 3)):
        rcv, r4 = await gap(body + pre + "    RCV  R4, 3, 0\n    LDI  R2, 2\n    LDI  R2, 3\n    HALT\n")
        jc, _ = await gap(body + pre + "    JC   R5, t\n    LDI  R1, 1\nt:\n    LDI  R2, 2\n    LDI  R2, 3\n    HALT\n")
        assert rcv == want and jc == want, f"{name}: next op after RCV at C + {rcv}, after JC at C + {jc}, want C + {want}"
        assert r4 == 0, f"{name}: RCV wrote {r4:#x}, want slot 0 = 0"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_rcv_then_reader(dut):
    """CH stage: RCV writes Rn in the clock after its commit, so the op right after it reads the new
    Rn: RCV R4; LD R5, [R4] (R5 = dmem[u], R4 = u + 1) and RCV R4; PUSH 1, R4, 0, 1 (ch1 entry u),
    in a stream (reader at C + 2) and not (C + 3)."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    table = [(0x3D * i + 0x11) & 0xFF for i in range(256)]
    u = pattern(8, 51)
    v = unit_value(u, 1)
    assert v not in (0, 0x6B), "fixture: unit equals the old R4"
    rx = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + cfg_src(1, 2, mode=0, dir=1, il=1)
          + ctl_src(8, START) + "    LDI  R5, 80\nd:\n    DJNZ R5, d\n"
          + "    LDI  R7, 0x88\n    LDI  R3, 2\n    LDI  R6, 0\n    LDI  R4, 0x6B\n")
    for name, pre, want in (("stream", "    IN   R6, R6, R3\n", 2), ("no stream", "", 3)):
        for rd, reader in (("LD", "    LD   R5, [R4]\n"), ("PUSH", "    PUSH 1, R4, 0, 1\n")):
            tag = f"{name} {rd}"
            await reset(dut)
            pads = Pads(dut)
            pads.drive(host_oe=0x18, host_val=0)
            await load_dmem_pads(dut, pads, table)
            await load(dut, pads, asm(rx + pre + "    RCV  R4, 3, 0\n" + reader + "    HALT\n"))
            mon = Mon(dut, rx_probes(dut, 3))
            await until_commit(dut, mon, is_ch(3))
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
            await until_commit(dut, mon, lambda w: w == 0x4000)
            c = mon.commits(is_ch(5))
            assert len(c) == 1 and mon.rows[c[0] - 1]["uv"] == 1, f"{tag}: fixture: no unit before the RCV"
            nxt = [e for e in mon.commits(lambda w: True) if e > c[0]][0]
            assert nxt == c[0] + want, f"{tag}: reader at {nxt}, want C + {want} = {c[0] + want}"
            regs = dut.DUT.datapath.regs.mem
            if rd == "LD":
                got = (int(regs[5].value), int(regs[4].value))
                assert got == (table[v], (v + 1) & 0xFF), f"{tag}: R5, R4 = {got}, want dmem[{v:#x}], {v + 1:#x}"
            else:
                got = (int(chan(dut, 1).f.value) & 0xFFFF, sig(chan(dut, 1), "fc"))
                assert got == (v, 1), f"{tag}: ch1 entry, count {got}, want {v:#x}, 1"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_out_rcv_out(dut):
    """CH stage (section 4, Fetch): OUT Rd = 6, RCV, OUT Rd = 6: the second OUT moves its pad at
    S + 8, S = the pad edge of the first OUT (RCV is not prefetched at hold == 2 and takes 2
    clocks). The same with LDI in place of RCV: S + 6."""
    pin = 2
    body = f"    LDI  R5, {pin | pin << 4}\n    LDI  R2, 0xAA\n    LDI  R3, 6\n    LDI  R4, 0x6B\n"
    for mid, want in (("    RCV  R4, 3, 0\n", 8), ("    LDI  R4, 0x3C\n", 6)):
        pads, mon = await boot(dut, body + "    OUT  R5, R2, R3\n" + mid + "    OUT  R5, R2, R3\n    HALT\n")
        await until_commit(dut, mon, lambda w: w == 0x4000, settle=12)
        ed = mon.changes(lambda e: mon.pad(e, pin))
        assert len(ed) == 2 and (mon.pad(ed[0], pin), mon.pad(ed[1], pin)) == (0, 1) and ed[1] - ed[0] == want, \
            f"{mid.split()[0]}: pad edges {ed}, want S and S + {want}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_wait_first_check_hidden(dut):
    """D4 (section 4): a WAIT that is true at the first check (TX D, empty queue) and whose next op
    is buffered (the WAIT hidden in the hold of PSET Rd = 6): next op at C + 2, the op after it at
    C + 5 (the INW wake path, no successor issue). In a stream: C + 2, C + 4 (test_wait_types)."""
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1, dir=1, il=1) + ctl_src(4, START)
    pre = tx + "    LDI  R5, 0x55\n    LDI  R4, 6\n    LDI  R1, 4\n    LDI  R2, 0\n    LDI  R3, 0\n    PSET R5, 0, R4\n"
    src = pre + "    WAIT R1, R2, R3\n    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n    HALT\n"
    pads, mon = await boot(dut, src, addr_probe(dut))
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, w = wake_edges(mon)
    assert int(dut.DUT.datapath.wto.value) == 0, "WTO set"
    assert (l1, l2) == ([w[0] + 2], [w[0] + 5]), f"hidden WAIT at {w}: ops at {l1} {l2}, want C + 2, C + 5"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_ctl_clear_then_wait(dut):
    """D2 order (section 4, CH stage): CTL clear of ch3 (uv <- 0) directly followed by WAIT type D on
    ch3 in a stream. The WAIT checks after the clear: it stalls until the next unit (X), the next op
    commits at X + 2. Without the order it would see the old uv = 1 and go on at once."""
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(8, START)
           + "    LDI  R5, 80\nd:\n    DJNZ R5, d\n"
           + "    LDI  R1, 8\n    LDI  R2, 4\n    LDI  R3, 0\n    LDI  R0, 0\n    LDI  R7, 2\n    LDI  R6, 0\n"
           + "    IN   R6, R6, R7\n    CTL  R1, R2, R0\n"
           + "    WAIT R1, R0, R3\n    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n    HALT\n")
    pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    await clock_bits(dut, pads, mon, pattern(8, 52), 1, 2, 2)
    await until_commit(dut, mon, is_ch(4), settle=20)
    cl, w = mon.commits(is_ch(3))[1], mon.commits(is_ch(4))[0]
    assert w == cl + 1 and mon.rows[cl - 1]["uv"] == 1, f"fixture: CTL at {cl}, WAIT at {w}, uv {mon.rows[cl - 1]['uv']}"
    assert mon.rows[cl + 1]["uv"] == 0, "CTL clear did not clear uv at its channel edge"
    assert not wake_edges(mon)[0], "the WAIT went on with the old uv = 1"
    e0 = await clock_bits(dut, pads, mon, pattern(8, 53), 1, 2, 2)
    x = e0[-1] + 3
    await until_commit(dut, mon, lambda v: v == L2)
    l1, _, _ = wake_edges(mon)
    assert l1 == [x + 2], f"next op at {l1}, want X + 2 = {x + 2}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_push_push_cfga(dut):
    """CH stage order: PUSH 7, R1, 0, 0; PUSH 7, R2, 1, 1; CFGA 7 back to back in a stream (IN Rd = 2
    starts it). ch7 gets
    one entry {R2, R1} at the second PUSH's channel edge, and count 0 at the CFGA channel edge."""
    c, r1, r2 = 7, 0x3C, 0xA5
    src = (cfg_src(c, 2, mode=0, dir=1, il=1) + f"    LDI  R4, 2\n    LDI  R5, {c << 5}\n    LDI  R6, 8\n"
           + f"    LDI  R1, {r1}\n    LDI  R2, {r2}\n    LDI  R7, 2\n    LDI  R0, 0\n    IN   R0, R0, R7\n    PUSH {c}, R1, 0, 0\n    PUSH {c}, R2, 1, 1\n    CFGA R4, R5, R6\n    HALT\n")
    pads, mon = await boot(dut, src, {**tx_probes(dut, c), "f": lambda: int(chan(dut, c).f.value) & 0xFFFF})
    await until_commit(dut, mon, lambda w: w == 0x4000)
    p1, p2 = mon.chq(is_ch(2))
    a = mon.chq(is_ch(0))[-1]
    assert (p2, a) == (p1 + 1, p1 + 2), f"fixture: not back to back: PUSH {p1} {p2}, CFGA {a}"
    r = mon.rows
    assert (r[p2 - 1]["fc"], r[p2]["fc"], r[p2]["f"]) == (0, 1, (r2 << 8) | r1), \
        f"second PUSH at Q = {p2}: count {r[p2 - 1]['fc']} -> {r[p2]['fc']}, entry {r[p2]['f']:#x}"
    assert (r[a - 1]["fc"], r[a]["fc"]) == (1, 0), f"CFGA at Q = {a}: count {r[a - 1]['fc']} -> {r[a]['fc']}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / forced chans input
async def test_chs_running_low_drops(dut):
    """CH stage contract: running low in the clock Q of a CTL start (the clock that ends at the
    channel edge Q = C + 1) drops it: run = 0 at Q and Q + 1 (no replay). Without the force: run
    = 1 at Q."""
    src = cfg_src(2, MISO, cpin=SCK, mode=1, dir=1, il=1) + ctl_src(4, START) + DELAY.format(l="d") + "    HALT\n"
    probes = {"run": lambda: sig(chan(dut, 2), "run")}
    pads, mon = await boot(dut, src, probes)
    q = (await until_commit(dut, mon, is_ch(3)))[0] + 1
    assert (mon.rows[q - 1]["run"], mon.rows[q]["run"]) == (0, 1), "fixture: CTL start not at Q"
    mon.stop()
    pads.stop()
    pads, mon = await boot(dut, src, probes)
    await lk(dut, mon, at=q - 1, running=0)
    await tick(dut, 3)
    assert mon.chq(is_ch(3)) == [q], f"fixture: CTL moved to {mon.chq(is_ch(3))}"
    assert (mon.rows[q]["run"], mon.rows[q + 1]["run"]) == (0, 0), "CTL start not dropped with running low in Q"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_halt_after_ctl(dut):
    """CH stage contract: the stage runs in HALT. CTL start then HALT in a stream: the channel runs
    from C + 1 (its channel edge), period TX bit 0 on the pad at Q + 2."""
    c, pin = 3, 4
    src = (cfg_src(c, pin, b=4, nm1=7, mode=0, dir=1, il=1) + push_src(c, 0x5A, 1) + "    LDI  R7, 2\n    LDI  R0, 0\n    IN   R0, R0, R7\n"
           + ctl_src(1 << c, START) + "    HALT\n")
    pads, mon = await boot(dut, src, {"run": lambda: sig(chan(dut, c), "run")})
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=8)
    cc, h = mon.commits(is_ch(3))[0], mon.commits(lambda w: w == 0x4000)[0]
    assert h == cc + 1, f"fixture: HALT at {h}, CTL at {cc}"
    assert (mon.rows[cc]["run"], mon.rows[cc + 1]["run"]) == (0, 1), "channel not started at C + 1"
    assert (mon.pad(cc + 2, pin), mon.pad(cc + 3, pin)) == (1, 0), "bit 0 (0) of 0x5A not on the pad at Q + 2"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_wait_first_check_hidden_rd(dut):
    """D4 (section 4), owner accepted 2026-12-25: a WAIT true at the first check (TX D, empty queue),
    hidden in a PSET hold of Rd = 4..9. Rd 4: next op at C + 2, the op after it at C + 4. Rd 5: C + 4 and C + 6.
    Rd 6..9: next op at C + 2, the op after it at C + 5."""
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1, dir=1, il=1) + ctl_src(4, START)
    res = {}
    for rd in range(4, 10):
        pre = tx + f"    LDI  R5, 0x55\n    LDI  R4, {rd}\n    LDI  R1, 4\n    LDI  R2, 0\n    LDI  R3, 0\n    PSET R5, 0, R4\n"
        src = pre + "    WAIT R1, R2, R3\n    LDI  R7, 0x5A\n    LDI  R6, 0xA5\n    HALT\n"
        pads, mon = await boot(dut, src, addr_probe(dut))
        await until_commit(dut, mon, lambda w: w == L2)
        l1, l2, w = wake_edges(mon)
        assert int(dut.DUT.datapath.wto.value) == 0, f"Rd {rd}: WTO set"
        res[rd] = (l1[0] - w[0], l2[0] - w[0])
        mon.stop()
        pads.stop()
    assert res == {4: (2, 4), 5: (4, 6), 6: (2, 5), 7: (2, 5), 8: (2, 5), 9: (2, 5)}, f"(next, after) - C per Rd: {res}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_rcv_after_in_sample(dut):
    """isa.md IN: a hidden RCV into the IN register Rs writes the RF in the clock after its commit,
    after the IN sample write, so Rs = the RCV byte (IN Rd = 2 and 3, RCV hidden at hold == 1)."""
    dp = dut.DUT.datapath
    u = pattern(8, 54)
    v = unit_value(u, 1)
    for rd in (2, 3):
        src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(8, START)
               + "    LDI  R5, 80\nd:\n    DJNZ R5, d\n"
               + f"    LDI  R7, 0xFF\n    LDI  R4, 0x6B\n    LDI  R3, {rd}\n    IN   R7, R4, R3\n    RCV  R4, 3, 0\n    HALT\n")
        probes = {"fire": lambda: int(dp.in_fire.value) and int(dp.in_fire_rs.value) == 4 or
                  int(dp.in_wr_v.value) and int(dp.rf_we.value) and int(dp.rf_waddr.value) == 4 and not int(dp.rcv_wr.value),
                  "rcvw": lambda: int(dp.rcv_wr.value) and int(dp.rf_we.value) and int(dp.rf_waddr.value) == 4}
        pads, mon = await boot(dut, src, probes, host_oe=0x98, host_val=0x80)
        await until_commit(dut, mon, is_ch(3))
        await clock_bits(dut, pads, mon, u, 1, 2, 2)
        await until_commit(dut, mon, lambda w: w == 0x4000)
        tag = f"IN Rd = {rd}"
        insample = 0x80 | (0x6B >> 1)
        assert v != insample, "fixture: unit equals the IN value"
        c = mon.commits(is_ch(5))[0]
        fire = [e for e, r in enumerate(mon.rows) if r["fire"]]
        rcvw = [e for e, r in enumerate(mon.rows) if r["rcvw"]]
        assert fire and rcvw == [c] and fire[-1] < c, f"{tag}: fixture: IN write rows {fire}, RCV write rows {rcvw}, RCV commit {c}"
        r4 = int(dp.regs.mem[4].value)
        assert r4 == v, f"{tag}: R4 = {r4:#x}, want the RCV byte {v:#x} (IN value {insample:#x})"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_chs_rcv_reads_at_q(dut):
    """CH stage: RCV reads slot 0 in its channel clock, after its commit edge C. NB = 1, unit 1 read
    by a first RCV. Unit 2 done at X = C: the RCV reads unit 2 (uv 0 after, L 0). Unit 2 done at
    X = Q = C + 1 (same edge as the RCV): the RCV reads unit 1, unit 2 lands with uv = 1, L = 0."""
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + ctl_src(8, START)
           + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n    RCV  R5, 3, 0\n"
           + "    LDI  R6, 50\nd2:\n    DJNZ R6, d2\n    RCV  R4, 3, 0\n    HALT\n")
    u1, u2 = pattern(8, 55), pattern(8, 56)
    v1, v2 = unit_value(u1, 1), unit_value(u2, 1)
    assert v1 != v2 and 0 not in (v1, v2), "fixture: units"
    pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(5), n=2, timeout=1000)
    rcv = mon.commits(is_ch(5))
    mon.stop()
    pads.stop()
    for delta in (0, 1):
        pads, mon = await boot(dut, src, rx_probes(dut, 3), host_oe=0x18, host_val=0)
        await until_commit(dut, mon, is_ch(3), settle=0)
        await clock_bits(dut, pads, mon, u1, 1, 2, 2)
        await until_commit(dut, mon, is_ch(5), settle=0)
        await clock_bits(dut, pads, mon, u2[:7], 1, 2, 2)
        set_uio(pads, SCK, 0)
        await tick(dut, 2)
        set_uio(pads, MOSI, u2[7])
        x = rcv[1] + delta                     # X = C + delta
        assert mon.e < x - 3, f"fixture: too late for X = {x}"
        while mon.e < x - 3:
            await tick(dut)
        set_uio(pads, SCK, 1)                  # S = e0 + 2, X = S + 1
        await until_commit(dut, mon, is_ch(5), n=2, settle=4)
        tag = f"X = C + {delta}"
        assert mon.commits(is_ch(5)) == rcv and (mon.rows[x - 1]["slot0"], mon.rows[x]["slot0"]) == (v1, v2), \
            f"{tag}: fixture: unit 2 not done at X"
        regs = dut.DUT.datapath.regs.mem
        got = (int(regs[5].value), int(regs[4].value), mon.rows[-1]["uv"], mon.rows[-1]["lflag"])
        want = (v1, v2, 0, 0) if delta == 0 else (v1, v1, 1, 0)
        assert got == want, f"{tag}: R5, R4, uv, L = {got}, want {want}"
        mon.stop()
        pads.stop()


# ------------------------------------------------------------------ WL: wait for line (section 2)

WL_P = 10  # uio2, open drain with a pull-up


def wl_wave(a, il, bits, b, low, hi, wl=True, before=None):
    """Pad level (1 = released) per edge a + 1 .. hi from the WL rule, and the edge where the last bit
    ends (q). Bit j is in q from edge x, on the pad from x + 1. It ends after b clocks; with WL a clock
    (e, e+1) of a released bit counts only if s1 = 1, s1(e) = bus after edge e - 2 (section 5).
    low(e): the bench holds the line low after edge e. before: pad level up to edge a (default il)."""
    before = il if before is None else before
    pad, x = {a + 1: il}, a + 1
    for bit in bits:
        n, e = 0, x
        while n < b and e <= hi:
            pad[e + 1] = bit
            n += 1 if not wl or not bit else pad.get(e - 2, before) and not low(e - 2)
            e += 1
        x = e
    return lambda e: pad.get(e, il), x


def wl_frames(words, n, il):
    """Bits on the line for SE = 1 units, LSB first."""
    return sum(([1 - il] + send_order(w, n, 0) + [il] for w in words), [])


async def wl_hold(dut, pads, mon, a, holds, end):
    """Hold the line low from edge a + x to a + y for each (x, y) in holds; run to edge a + end."""
    while mon.e < a + end:
        off = mon.e - a
        lo = any(x <= off < y for x, y in holds)
        pads.drive(target=0xFF & ~(lo << (WL_P - 8)))
        await tick(dut)


async def wl_run(dut, holds, end, words, n=8, b=8, e=0, se=1, il=0, wl=1, c=2, tail=""):
    """Period TX, OD, on uio2: push words[0], start, tail, HALT, with the line held low in holds
    (IL = 0: the core holds the line low before the start, as the I2C listings do)
    (offsets from A, the activation). Compare every pad edge with wl_wave. Returns (falls, releases) - A."""
    src = (cfg_e(c, WL_P, e, b=b, nm1=n - 1, mode=0, dir=1, il=il, se=se, od=1, wl=wl) + push_src(c, words[0], 2)
           + ("" if il else "    LDI  R1, 0xAA\n    LDI  R2, 4\n    PSET R1, 0, R2\n") + ctl_src(1 << c, START) + tail + "    HALT\n")
    h = chan(dut, c)
    pads, mon = await boot(dut, src, {"E": lambda: sig(h, "ty") >> 1 & 1}, od=1 << (WL_P - 8))
    a = (await until_commit(dut, mon, is_ch(3), settle=0))[0] + 1
    await wl_hold(dut, pads, mon, a, holds, end)
    mon.stop()
    pads.stop()
    bits = wl_frames(words, n, il) if se else send_order(words[0], n, 0)
    want, last = wl_wave(a, il, bits, b << e, lambda x: any(p <= x - a < q for p, q in holds), a + end, wl)
    tag = f"ch{c} B={b << e} SE={se} IL={il} WL={wl} holds={holds}"
    assert last < a + end, f"fixture: {tag}: the run ends before the last bit"
    bad = [(x - a, 1 - mon.oe(x, WL_P), want(x)) for x in range(a + 1, a + end) if (1 - mon.oe(x, WL_P)) != want(x)]
    assert not bad, f"{tag}: (edge - A, released, want) {bad[:6]}"
    assert mon.rises("E", after=a + 1) == [last], f"{tag}: E at {mon.rises('E', after=a + 1)}, want the end of the last bit {last}"
    ch = mon.changes(lambda x: mon.oe(x, WL_P), after=a + 2)
    return [x - a for x in ch if mon.oe(x, WL_P)], [x - a for x in ch if not mon.oe(x, WL_P)]


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wl_bit_time(dut):
    """WL = 1: a released bit after a low bit is high at the pin for B + 3 clocks, a low bit is B clocks.
    WL = 0: B and B. All 8 channels, B = 4 to 316, SE 0 and 1. A second released bit in a row is B clocks."""
    for c, (b, e) in enumerate(((4, 0), (5, 0), (8, 0), (79, 0), (3, 1), (75, 2), (30, 0), (17, 0))):
        bb = b << e
        for wl in (0, 1):
            fa, re = await wl_run(dut, [], 11 * bb + 40, [0x55AA], n=8, b=b, e=e, wl=wl, c=c)
            # start 1, 0xAA LSB first 0 1 0 1 0 1 0 1, stop 0: five pulses.
            p = 2 * bb + 3 * wl
            assert re == [2 + j * p for j in range(5)], f"ch{c} B={bb} WL={wl}: releases {re}"
            assert fa == [2 + bb + 3 * wl + j * p for j in range(5)], f"ch{c} B={bb} WL={wl}: falls {fa}"
        fa, re = await wl_run(dut, [], 8 * bb + 60, [0xCC], b=b, e=e, se=0, il=1, c=c)
        # 0 0 1 1 0 0 1 1, then released.
        assert (fa, re) == ([2, 2 + 4 * bb + 3], [2 + 2 * bb, 2 + 6 * bb + 3]), f"ch{c} B={bb}: 0xCC falls {fa} releases {re}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wl_stretch(dut):
    """The line is held low: in the first pulse (also from before the start), mid unit, in the last pulse
    (the ACK bit of the I2C clock unit 0xAAAA), two holds in one unit. The bit ends B + 3 clocks after the
    line goes high at the pin; E stays 0 up to the end of the stop bit. A PUSH in the wait: the next unit
    follows as usual. WL = 0: the holds change nothing."""
    b, p = 12, 2 * 12 + 3
    r = [2 + j * p for j in range(9)]  # releases without a hold
    for wl in (1, 0):
        for holds, k, y in (([(0, 60)], 0, 60), ([(r[4] - 5, r[4] + 40)], 4, r[4] + 40),
                            ([(r[8] - 12, r[8] + 1)], 8, r[8] + 1), ([(r[3] - 1, r[3])], 3, r[3])):
            fa, re = await wl_run(dut, holds, 18 * p + 200, [0xAAAA], n=16, b=b, wl=wl)
            if wl:
                assert len(fa) == 9 and fa[k] == y + b + 3, f"{holds}: fall {k} at {fa[k]}, want {y} + B + 3"
        await wl_run(dut, [(1, 90), (300, 333), (420, 431)], 900, [0xAAAA, 0x6B35], n=16, b=b, wl=wl, tail=push_src(2, 0x6B35, 2))


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wl_low_again(dut):
    """The line is pulled low again in the same released bit for 5 clocks: the timer stops again, the fall
    is 5 clocks later. This holds up to the last clock of the bit (seen at the pin B - 1 clocks after
    the release). One clock later the bit has ended: no change."""
    b, r = 12, 2
    for x in range(r, r + b + 2):
        fa, _ = await wl_run(dut, [(x, x + 5)], 200, [0x0A], n=4, b=b)
        want = r + b + 3 + (5 if x <= r + b - 1 else 0)
        assert fa[0] == want, f"low again at release + {x - r}: fall {fa[0]}, want {want}"
    fa, _ = await wl_run(dut, [(4, 6), (8, 20), (21, 22)], 200, [0x0A], n=4, b=b)
    assert fa[0] == r + b + 3 + 2 + 12 + 1, f"three pulls in one bit: fall {fa[0]}"


@cocotb.test(skip=GL)  # RTL probes
async def test_wl_cut_in_stretched_bit(dut):
    """Section 2, Gate goes inactive, Borders: "A cut while the last bit is stretched by WL: L <- 1"; Wait for line: "While
    the channel has released the line (q = 1) and s1(DPIN) = 0, the bit timer does not count and the bit does not end".
    ch2 period TX (B = 12, N = 4, LSB first, SE = 0, IL = 1, OD on uio2, WL = 1), gate on uio3 (active low), one unit 0x8:
    three low bits, then the released last bit, on the pad from A + 2 + 3 B (section 5, Period TX; "A low bit is B clocks
    on the pad"). The gate is seen inactive at S = A + 6 B + 5: 2 B after the last bit ends with the line free (section 5:
    it "ends B + 3 clocks after the line goes high at the pin").
    a) the bench holds the line low from the gate fall on: the last bit has not ended: L = 1, set at S + 1.
    b) the line is free: the unit has ended and the cut is in the idle unit after it (UR = 1): L = 0 ("An idle unit sets
    nothing"). So the L of a) comes from the stretch."""
    c, b, gate = 2, 12, 11
    for hold, want in ((1, 1), (0, 0)):
        tag = "line held low" if hold else "line free"
        src = (cfg_src(c, WL_P, gpin=gate, ge=1, gpol=0, b=b, nm1=3, mode=0, dir=1, il=1, od=1, wl=1)
               + push_src(c, 0x8, 1) + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=1 << (gate - 8), host_val=1 << (gate - 8),
                               od=1 << (WL_P - 8))
        await until_commit(dut, mon, is_ch(3), settle=6)
        a = mon.e + 2
        set_uio(pads, gate, 0)
        if hold:
            pads.drive(target=0xFF & ~(1 << (WL_P - 8)))
        await tick(dut, 6 * b + 5)
        set_uio(pads, gate, 1)
        up = mon.e                           # gate seen inactive at S = up + 2 = A + 6 B + 5
        await tick(dut, 20)
        mon.stop()
        pads.stop()
        r, x = mon.rows, a + 2 + 3 * b
        assert (mon.oe(x - 1, WL_P), mon.oe(x, WL_P)) == (1, 0), f"{tag}: fixture: the last bit is not released at A + 2 + 3 B"
        assert not any(mon.oe(e, WL_P) for e in range(x, up + 1)), f"{tag}: fixture: the chip pulled the line low before the cut"
        assert all((r[e]["uin"] >> (WL_P - 8)) & 1 == 1 - hold for e in range(x, up + 1)), f"{tag}: fixture: line level in the last bit"
        assert hold or r[up]["ur"] == 1, f"{tag}: fixture: no idle unit after the unit (UR = 0)"
        assert r[-1]["lflag"] == want, f"{tag}: L = {r[-1]['lflag']}, want {want}"
        assert mon.rises("lflag") == ([up + 3] if want else []), f"{tag}: L rises at {mon.rises('lflag')}, want {[up + 3] if want else []} (S + 1)"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wl_end_wait(dut):
    """Events in the wait end it as today. CTL stop: DPIN free at Q + 1. CTL start: the unit is dropped, the
    next unit starts at once (first bit at Q + 2, B counts from the line high). CFGA, CFGB: stop and clear
    (E = 1). running low: the channel is cleared. Also with the line going high near Q."""
    c, b, w1, w2 = 2, 8, 0x5, 0xB
    kw = dict(b=b, nm1=3, mode=0, dir=1, il=0, se=1, od=1, wl=1)
    cfg = cfg_src(c, WL_P, **kw).splitlines(True)
    ops = {"stop": ctl_src(4, STOP), "start": ctl_src(4, START), "cfga": "".join(cfg[1:5]), "cfgb": "".join(cfg[5:])}
    h = chan(dut, c)
    probes = {n: (lambda n: lambda: sig(h, n))(n) for n in ("run", "q", "fc", "t", "wl")}
    probes["E"] = lambda: sig(h, "ty") >> 1 & 1
    for op, code in list(ops.items()) + [("running", "")]:
        fn = {"cfga": 0, "cfgb": 1}.get(op, 3)
        for rel in (None, -3, -2, -1, 0, 1) if op != "running" else (None,):
            src = (cfg_src(c, WL_P, **kw) + push_src(c, w1, 1) + push_src(c, w2, 1) + ctl_src(4, START)
                   + DELAY.format(l="d") + code + "    HALT\n")
            tag = f"{op}, line high at Q + {rel}"
            for q in (None, 0):  # first run: find Q
                pads, mon = await boot(dut, src, probes, od=1 << (WL_P - 8))
                a = (await until_commit(dut, mon, is_ch(3), settle=0))[0] + 1
                if q is None and op != "running":
                    await until_commit(dut, mon, lambda w: w == 0x4000)
                    q0 = mon.chq(is_ch(fn))[-1]
                    mon.stop()
                    pads.stop()
                    continue
                if op == "running":
                    q0 = a + 60
                    if q is None:
                        mon.stop()
                        pads.stop()
                        continue
                up = q0 - a + rel if rel is not None else 10 ** 6
                if op == "running":
                    pads.drive(target=0xFF & ~(1 << (WL_P - 8)))
                    await lk(dut, mon, at=q0 - 1, running=0)
                await wl_hold(dut, pads, mon, a, [(0, up)], q0 - a + (120 if rel is not None else 30))
                mon.stop()
                pads.stop()
            x = mon.rows[q0 - 1]
            assert (x["run"], x["q"], x["E"], x["fc"]) == (1, 1, 0, 1), f"fixture: {tag}: not in the wait at Q - 1: {x}"
            assert all(mon.oe(j, WL_P) == 0 for j in range(a + 2, q0 + 1)), f"{tag}: the pad changed in the wait"
            y = mon.rows[q0]
            if op == "start":
                want, _ = wl_wave(q0, 0, wl_frames([w2], 4, 0), b, lambda e: rel is None or e < q0 + rel, len(mon.rows),
                                  before=1)
                bad = [(j - q0, mon.oe(j, WL_P)) for j in range(q0 + 1, len(mon.rows)) if (1 - mon.oe(j, WL_P)) != want(j)]
                assert not bad, f"{tag}: (edge - Q, oe) {bad[:6]} differ from unit 2 started at Q"
            else:
                assert all(mon.oe(j, WL_P) == 0 for j in range(q0 + 1, len(mon.rows))), f"{tag}: the pad is driven after Q"
                assert (y["run"], y["E"], y["fc"]) == ((0, 0, 1) if op == "stop" else (0, 1, 0)), f"{tag}: state at Q {y}"
                assert op != "running" or y["wl"] == 0, "running low does not clear WL"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wl_ignored(dut):
    """WL = 1 changes nothing in every other mode: the pads and the RX state are the same at every edge as
    with WL = 0. Period TX with OD = 0 on uio (the pin reads 0 for 2 clocks after each rise), OD = 1 on
    uo with the ui pin of the same number low, clock mode TX with OD and the line held low, period RX
    (SE 0 and 1) and clock mode RX with OD = 1, IL = 1 and data."""
    c, up = 5, 1 << (WL_P - 8)
    tx = dict(b=6, nm1=7, mode=0, dir=1, il=1, se=1)
    cases = {"OD = 0": (cfg_src, dict(dpin=WL_P, **tx), 0), "uo": (cfg_src, dict(dpin=2, od=1, **tx), 0),
             "uo SE = 0": (cfg_src, dict(dpin=2, od=1, **{**tx, "se": 0}), 0),
             "clock TX": (cfg_src, dict(dpin=WL_P, cpin=SCK, mode=1, dir=1, il=1, nm1=7, od=1), up),
             "clock RX": (cfg_src, dict(dpin=WL_P, cpin=SCK, mode=2, il=1, nm1=4, od=1), 0),
             "period RX SE": (cfg_src, dict(dpin=WL_P, b=8, mode=0, se=1, il=1, nm1=4, od=1), 0),
             "period RX": (cfg_src, dict(dpin=WL_P, b=8, mode=0, il=1, nm1=4, od=1), 0)}
    for name, (f, kw, od) in cases.items():
        trace = []
        for wl in (0, 1):
            src = f(c, wl=wl, **kw) + push_src(c, 0x96, 1) + push_src(c, 0x35, 1) + ctl_src(1 << c, START) + "    HALT\n"
            rx = not kw.get("dir")
            host = 1 << (SCK - 8) | (up if rx else 0)
            pads, mon = await boot(dut, src, {**rx_probes(dut, c), "q": lambda: sig(chan(dut, c), "q")}, host_oe=host,
                                   host_val=up if rx else 0, od=od)
            a = (await until_commit(dut, mon, is_ch(3), settle=1))[0] + 1
            for j, v in enumerate(pattern(24, 11)):
                if rx:
                    set_uio(pads, WL_P, v)
                else:
                    pads.drive(target=0xFF & ~(up * v))
                await tick(dut, 3)
                set_uio(pads, SCK, j & 1)
                await tick(dut, 5)
            await tick(dut, 20)
            assert sig(chan(dut, c), "wl") == wl, f"fixture: {name}: WL is not {wl}"
            trace.append([(r["uo"], r["uio"], r["oe"], r["pv"], r["uv"], r["k"], r["slot0"], r["q"]) for r in mon.rows[a:]])
            mon.stop()
            pads.stop()
        assert len(set(trace[0])) > 3, f"fixture: {name}: no activity"
        d = [i for i, (x, y) in enumerate(zip(*trace)) if x != y]
        assert not d, f"{name}: WL = 1 differs from WL = 0 at A + {d[:5]}: {trace[0][d[0]]} {trace[1][d[0]]}"


# ------------------------------------------------------------------ launch delay (LD, docs/channels.md section 2)

def ld_probes(dut, c):
    h = chan(dut, c)
    return {**tx_probes(dut, c), **{n: (lambda n: lambda: sig(h, n))(n) for n in ("t", "ld", "rif")}}


def ld_src(c, words, n, b, ld=1, tail="", start=START, **kw):
    """TX clock mode on MISO, MSB first, IL = 1, the words in the queue, CTL start, tail."""
    kw = dict(cpin=SCK, gpin=CS, b=b, nm1=n - 1, msb=1, mode=1, dir=1, il=1, ld=ld) | kw
    return (cfg_src(c, MISO, **kw) + "".join(push_src(c, w, 2) for w in words) + ctl_src(1 << c, start) + tail
            + "    HALT\n")


async def ld_boot(dut, c, src, ctls=1):
    pads, mon = await boot(dut, src, ld_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), n=ctls)
    return pads, mon


def ld_units(n, count, seed):
    """count units of n bits: (words, all bits in send order, MSB first)."""
    bits = pattern(n * count, seed)
    return [unit_value(bits[i * n:i * n + n], 1) for i in range(count)], bits


async def ld_clock(dut, pads, mon, mode, count, half):
    """count MODE edges on SCK, a level change every `half` clocks. Returns their input-change edges e0."""
    e0, lv = [], 0
    while len(e0) < count:
        lv ^= 1
        set_uio(pads, SCK, lv)
        if mode >> (1 - lv) & 1:
            e0.append(mon.e)
        await tick(dut, half)
    return e0


def ld_check(mon, first, bits, e0, d, end, tag):
    """Section 2: bit 0 on the pad from `first`, bit k from MODE edge k (e0) + 4 + d, d = B - 1 (LD = 0: 0)."""
    check_wave(mon, MISO, expect_wave([(first, bits[0])] + [(e + 4 + d, bits[k + 1]) for k, e in enumerate(e0)]),
               first, end, tag)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")
async def test_ld_shift(dut):
    """LD = 1: pad, pop, peek of the next unit and UR are those of LD = 0, B - 1 clocks later (both runs are
    checked against the same edges, d = 0 and d = B - 1). MODE 01, 10, 11, N 1..16, gate and no gate,
    B = 2, 3, 4, P, P + 1. The first bit after the activation is not delayed; the gate end is not delayed."""
    c, half = 6, 4
    for gate in (0, 1):
        for mode in (1, 2, 3):
            p = half if mode == 3 else 2 * half
            for n in range(1, 17):
                count = 8 if n < 3 else 3
                words, bits = ld_units(n, count, n + mode)
                bits += [1] * 4
                for b in [0] + sorted({2, 3, 4, p, p + 1}):  # 0: the plain run
                    d = max(b - 1, 0)
                    tag = f"gate={gate} mode={mode} n={n} P={p} B={b}"
                    pads, mon = await ld_boot(dut, c, ld_src(c, words, n, b or 9, int(b > 0), ge=gate, mode=mode))
                    a = mon.chq(is_ch(3))[0]
                    if gate:
                        set_uio(pads, CS, 0)
                        a = mon.e + 2
                    await tick(dut, 5)
                    e0 = await ld_clock(dut, pads, mon, mode, n * count + 2, half)
                    await tick(dut, d + 6)
                    up = mon.e
                    set_uio(pads, CS, 1)
                    await tick(dut, 6)
                    ld_check(mon, a + 2, bits, e0, d, up + 3, tag)
                    assert not gate or [mon.oe(up + i, MISO) for i in (2, 3)] == [1, 0], f"{tag}: release at the gate end"
                    r = mon.rows
                    got = [e for e in range(a, mon.e) if r[e]["fc"] < r[e - 1]["fc"]]
                    assert got == [e0[u * n] + 3 + d for u in range(count)], f"{tag}: pops {got}"
                    assert mon.rises("ur") == [e0[n * count] + 3 + d], f"{tag}: UR {mon.rises('ur')}"
                    mon.stop()
                    pads.stop()


@cocotb.test(skip=GL)
async def test_ld_limits(dut):
    """Section 1: B = 1: no MODE edge ever acts, only the first bit is on the pad. B = P + 2: bits are lost."""
    c, n, half = 3, 5, 4
    words, bits = ld_units(n, 3, 4)
    for b in (1, 2 * half + 2):
        pads, mon = await ld_boot(dut, c, ld_src(c, words, n, b))
        a = mon.chq(is_ch(3))[0]
        e0 = await ld_clock(dut, pads, mon, 1, 3 * n, half)
        await tick(dut, 20)
        if b == 1:
            check_wave(mon, MISO, expect_wave([(a + 2, bits[0])]), a + 2, mon.e, "B = 1")
            assert (mon.rows[-1]["fc"], mon.rows[-1]["ur"]) == (3, 0), "B = 1: a unit was committed"
        else:
            got = [mon.pad(e + 3 + b, MISO) for e in e0]
            assert got != (bits + [1])[1:] and mon.rows[-1]["fc"] > 0, "B = P + 2: no bit was lost"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL, timeout_time=1000, timeout_unit="sec")
async def test_ld_pending_dropped(dut):
    """An edge that is pending when the channel goes inactive never acts. B = 100, so the edge acts at X = e0 +
    3 + 99. Events `off` clocks before X: CTL stop, CTL start, CFGA, CFGB with channel edge X - off, or the gate
    seen inactive in the clock that ends at X - off. The channel is active again before X (off = 60): the
    first bit comes at once, nothing happens at X, the next edge is delayed as usual. Pending edge = the commit
    of a unit (it stays in the queue) or an edge in a unit (that unit is dropped). off = 0: a CTL acts at
    the edge X itself, the commit counts (as LD = 0); the gate is inactive in the clock before X: dropped.
    The SCK edge in the first active clock after the gate pulse is not counted."""
    c, n, b = 2, 8, 100
    d = b - 1
    words, bits = ld_units(n, 3, 9)
    kw = dict(cpin=SCK, gpin=CS, b=b, nm1=n - 1, msb=1, mode=1, dir=1, il=1, ld=1)
    again = "".join(push_src(c, w, 2) for w in words) + ctl_src(1 << c, START)
    ops = {"gate": "", "stop": ctl_src(1 << c, STOP) + ctl_src(1 << c, START), "start": ctl_src(1 << c, START),
           "cfga": cfga_only(c, MISO, **kw) + again, "cfgb": cfgb_only(c, MISO, **kw) + again}
    wait = "".join(DELAY.format(l=f"d{i}").replace("12", "250") for i in range(2))
    for op, code in ops.items():
        fn = {"cfga": 0, "cfgb": 1}.get(op, 3)
        nct = {"gate": 1, "stop": 3}.get(op, 2)
        src = ld_src(c, words, n, b, tail=wait + code if code else "", ge=int(op == "gate"))
        if code:  # first run: the channel edge of the event
            pads, mon = await ld_boot(dut, c, src, nct)
            q0 = mon.chq(is_ch(fn))[1]
            mon.stop()
            pads.stop()
        for edges in (1, 3):
            for off in (60, 10, 1, 0):
                tag = f"{op}, edge {edges} pending, {off} clocks before X"
                pads, mon = await ld_boot(dut, c, src)
                if not code:
                    set_uio(pads, CS, 0)
                    q0 = mon.e + 500
                x = q0 + off
                last = x - 3 - d
                assert last - (edges - 1) * 110 > mon.e + 3, f"fixture: {tag}: too early {mon.e} {last}"
                for i in range(edges):
                    await rise_at(dut, pads, mon, last - (edges - 1 - i) * 110, high=3)
                if not code:
                    while mon.e < q0 - 3:
                        await tick(dut)
                    set_uio(pads, CS, 1)  # sampled at q0 - 1, inactive in the clock that ends at q0
                    await tick(dut, 6)
                    set_uio(pads, CS, 0)
                    set_uio(pads, SCK, 1)
                    a = mon.e + 2
                    await tick(dut, 3)
                    set_uio(pads, SCK, 0)
                else:
                    await until_commit(dut, mon, is_ch(3), n=nct)
                    a = mon.chq(is_ch(3))[nct - 1]
                    assert mon.chq(is_ch(fn))[1] == q0, f"fixture: {tag}: the event moved"
                e1 = max(x, a + d) + 12
                assert off < 60 or x > a + 4, f"fixture: {tag}: not active again before X"
                await rise_at(dut, pads, mon, e1, high=3)
                await tick(dut, d + 8)
                r = mon.rows
                assert (r[q0 - 1]["t"], r[q0]["t"]) == (off + 1, 0), f"{tag}: t {r[q0 - 1]['t']}, {r[q0]['t']}: not pending"
                popped = int(edges == 3 or (off == 0 and op in ("stop", "start")))
                left = 3 if fn != 3 else 3 - popped
                u = bits[(3 - left) * n:]
                ld_check(mon, a + 2, u, [e1], d, mon.e, tag)
                fc = [r[e]["fc"] for e in range(a, mon.e)]
                want = [left if e < e1 + 3 + d else left - 1 for e in range(a, mon.e)]
                assert fc == want, f"{tag}: count {sorted(set(fc))}, want {left} until the next edge acts"
                assert not any(y["ur"] for y in r[a:]), f"{tag}: UR"
                mon.stop()
                pads.stop()


@cocotb.test(skip=GL)
async def test_ld_ignored(dut):
    """LD = 1 changes nothing for RX (clock mode, period SE 0 and 1), period TX (SE 0 and 1) and FB = 1:
    pads and state are the same at every edge as with LD = 0."""
    c = 5
    tx, rx = dict(dpin=MISO, dir=1, il=1, nm1=7), dict(dpin=MOSI, nm1=4, il=1, nb=1)
    line = [1, 0, 1, 0, 0, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1, 1, 0, 1, 1, 0, 1, 0, 1, 1]  # frames of 5 bits, 8 clocks per bit
    cases = {"clock RX": dict(cpin=SCK, mode=3, **rx), "period RX": dict(mode=0, **rx),
             "period RX SE": dict(mode=0, se=1, **rx), "period TX": dict(mode=0, **tx),
             "period TX SE": dict(mode=0, se=1, **tx), "FB": dict(cpin=SCK, mode=1, fb=1, **tx),
             "FB both": dict(cpin=SCK, mode=3, fb=1, **tx)}
    for name, kw in cases.items():
        trace = []
        for ld in (0, 1):
            src = (cfg_src(c, b=8, ld=ld, **kw) + push_src(c, 0x96, 1) + push_src(c, 0x35, 1) + ctl_src(1 << c, START)
                   + "    HALT\n")
            pads, mon = await boot(dut, src, {**rx_probes(dut, c), **ld_probes(dut, c)}, host_oe=0x18, host_val=0x10)
            a = (await until_commit(dut, mon, is_ch(3), settle=1))[0] + 1
            for j, v in enumerate(line):
                set_uio(pads, MOSI, v)
                await tick(dut, 3)
                set_uio(pads, SCK, j & 1)
                await tick(dut, 5)
            assert mon.rows[-1]["ld"] == ld, f"fixture: {name}: LD is not {ld}"
            trace.append([{k: v for k, v in r.items() if k != "ld"} for r in mon.rows[a:]])
            mon.stop()
            pads.stop()
        keys = ("k", "slot0") if "RX" in name else ("q", "fc")
        assert all(len({r[k] for r in trace[0]}) > 1 for k in keys), f"fixture: {name}: no activity"
        diff = [i for i, (y, z) in enumerate(zip(*trace)) if y != z]
        assert not diff, f"{name}: LD = 1 differs from LD = 0 at A + {diff[:5]}: {trace[0][diff[0]]} {trace[1][diff[0]]}"


@cocotb.test(skip=GL)
async def test_ld_ctl_reserved(dut):
    """CTL Rs[4], Rs[5] are reserved: at the start, or alone on a running channel, they do not change LD."""
    c, n, b = 1, 5, 7
    words, bits = ld_units(n, 2, 6)
    for ld in (0, 1):
        for v in (0x10, 0x20, 0x30):
            for start, tail, ctls in ((START | v, "", 1), (START, ctl_src(1 << c, v), 2)):
                tag = f"LD={ld} CTL {start:#x}{' then ' + hex(v) if tail else ''}"
                pads, mon = await ld_boot(dut, c, ld_src(c, words, n, b, ld, tail=tail, start=start), ctls)
                a = mon.chq(is_ch(3))[0]
                e0 = await ld_clock(dut, pads, mon, 1, 2 * n, 5)
                await tick(dut, b + 6)
                ld_check(mon, a + 2, bits + [1], e0, ld * (b - 1), mon.e, tag)
                assert mon.rows[-1]["ld"] == ld, f"{tag}: LD changed"
                mon.stop()
                pads.stop()


@cocotb.test(skip=GL)
async def test_ld_refill(dut):
    """A refill lands while an edge is pending: N = 1, 6 units (4 in txstore). P = 10, B = 11: every unit goes
    out. P = 2, B = 2 and 3: a refill lands at the edge that peeks, the same idle unit and UR as with
    LD = 0. The LD run is the plain run B - 1 clocks later: pad, count, UR."""
    c = 4
    bits = [0, 1, 0, 0, 1, 0]
    for p, bs in ((10, (11,)), (2, (2, 3))):
        base = None
        for b in (0,) + bs:
            d = max(b - 1, 0)
            pads, mon = await ld_boot(dut, c, ld_src(c, bits, 1, b or 9, int(b > 0)))
            await tick(dut, 8)
            s = mon.e
            for i in range(8):
                await rise_at(dut, pads, mon, s + 2 + p * i)
            await tick(dut, d + 12)
            r = mon.rows
            assert not b or any(x["rif"] and x["t"] for x in r[s:]), f"fixture: P={p} B={b}: no refill while pending"
            got = [(mon.pad(e, MISO), r[e - 1]["fc"], r[e - 1]["ur"]) for e in range(s, s + 7 * p + d + 12)]
            if p == 10:
                ld_check(mon, s, bits + [1] * 3, [s + 2 + p * i for i in range(8)], d, mon.e, f"P={p} B={b}")
            if not b:
                base = got
                ur = mon.rises("ur")[0]
                assert p == 10 or r[ur]["fc"] > 0, "fixture: P = 2: no idle unit before the queue is empty"
            else:
                assert got[d:] == base[:len(got) - d], f"P={p} B={b}: not the plain run {d} clocks later"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)
async def test_ld_push_flush(dut):
    """PUSH while the edge that peeks the next unit is pending (B = 25, it acts at X4): channel edge Q < X4:
    the unit goes out next. Q >= X4: the peek saw an empty queue: an idle unit, UR at the next edge, then the unit.
    CTL flush while the commit edge of a peeked unit is pending (X1): pad IL from Q + 1, an idle unit, UR at X1."""
    c, n, b, per = 7, 4, 25, 40
    d = b - 1
    (w0, w1), bits = ld_units(n, 2, 2)
    assert 0 in bits[n:] and bits[n] == 0, "fixture: unit 2 must start with 0 (IL = 1)"
    wait = DELAY.format(l="d").replace("12", "200")
    for op, offs in (("push", (-20, -2, -1, 0, 1, 9)), ("flush", (-20, -1, 1))):
        fn = 2 if op == "push" else 3
        src = ld_src(c, [w0], n, b, tail=wait + (push_src(c, w1, 2) if op == "push" else ctl_src(1 << c, FLUSH)))
        nq = 3 if op == "push" else 1
        pads, mon = await ld_boot(dut, c, src)
        await until_commit(dut, mon, is_ch(fn), n=nq + 1)
        q = mon.chq(is_ch(fn))[nq]
        mon.stop()
        pads.stop()
        for off in offs:
            tag = f"{op} at X + {off}"
            pads, mon = await ld_boot(dut, c, src)
            a = mon.chq(is_ch(3))[0]
            x = q - off  # the edge that peeks (push) or commits (flush)
            e0 = [x - 3 - d + per * (i - (3 if op == "push" else 0)) for i in range(8)]
            for e in e0:
                await rise_at(dut, pads, mon, e, high=3)
            await tick(dut, d + 8)
            r = mon.rows
            assert mon.chq(is_ch(fn))[nq] == q, f"fixture: {tag}: the op moved"
            assert off >= 0 or r[q]["t"] == -off, f"fixture: {tag}: no edge pending"
            act = [e + 3 + d for e in e0]
            if op == "push":
                late = off >= 0
                want = bits[:n] + ([1] * n if late else []) + bits[n:] + [1]
                ur = [act[4]] if late else []
                ld_check(mon, a + 2, want, e0, d, mon.e, tag)
            elif off < 0:
                ur = [act[0]]
                check_wave(mon, MISO, expect_wave([(a + 2, bits[0]), (q + 1, 1)]), a + 2, mon.e, tag)
            else:  # committed at X: the unit goes out whole
                ur = [act[4]]
                ld_check(mon, a + 2, bits[:n] + [1] * 5, e0, d, mon.e, tag)
            assert mon.rises("ur") == ur, f"{tag}: UR {mon.rises('ur')}, want {ur}"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # cycle-exact RTL edges
async def test_ld_big_b(dut):
    """LD uses all of B = (Rd = 0 ? 256 : Rd) << E: 256, 5 << 3 = 40, and the largest, 32,768. 0x55 MSB first,
    IL = 1: bits 0, 1, 0, so each of the two edges changes the pad, at e0 + B + 3."""
    for e, rd, b in ((0, 0, 256), (3, 5, 40), (7, 0, 32768)):
        src = cfg_src(2, 4, cpin=SCK, b=rd, nm1=7, msb=1, mode=1, dir=1, il=1, ld=1)
        assert src.count("LDI  R3, 8\n") == 1, "fixture: CFGB Rd"
        src = src.replace("LDI  R3, 8\n", f"LDI  R3, {8 | e << 5}\n") + push_src(2, 0x55, 1) + ctl_src(4, START) + "    HALT\n"
        pads, mon = await boot(dut, src, {}, host_oe=0x0C, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        await tick(dut, 6)
        es = []
        for _ in range(2):
            set_uio(pads, SCK, 1)
            es.append(mon.e)
            await tick(dut, 3)
            set_uio(pads, SCK, 0)
            await tick(dut, b - 4)               # P = B - 1, the smallest P
        await tick(dut, b + 10)
        got = mon.changes(lambda x: mon.pad(x, 4), es[0])
        assert got == [x + b + 3 for x in es], f"B {b}: changes at {[x - es[0] for x in got]}, want {[x + b + 3 - es[0] for x in es]}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # cycle-exact RTL edges
async def test_ld_pd(dut):
    """LD with PD = 1: with the gate inactive the pad is driven and shows bit 0 of the queue head, IL if the
    queue is empty. Two units of 4 bits (heads 0 and 1), IL = 0 and 1."""
    for il in (0, 1):
        src = (cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, b=6, nm1=3, msb=1, mode=1, dir=1, il=il, pd=1, ld=1)
               + push_src(2, 0x5, 1) + push_src(2, 0xA, 1) + ctl_src(4, START) + "    HALT\n")
        pads, mon = await boot(dut, src, {}, host_oe=0x0C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, is_ch(3))
        await tick(dut, 6)
        for i, head in enumerate((0, 1, il)):
            got = mon.pad(mon.e, MISO), mon.oe(mon.e, MISO)
            assert got == (head, 1), f"IL {il}, gate off after {i} units: pad/oe {got}, want ({head}, 1)"
            if i == 2:
                break
            set_uio(pads, CS, 0)
            await tick(dut, 6)
            for _ in range(3):                   # bits 1..3: 3 edges, then the gate goes off with all of them done
                set_uio(pads, SCK, 1)
                await tick(dut, 6)
                set_uio(pads, SCK, 0)
                await tick(dut, 6)
            set_uio(pads, CS, 1)
            await tick(dut, 6)
        mon.stop()
        pads.stop()


# ------------------------------------------------------------------ clock hold (CK, docs/channels.md section 2)

CKD, CKC = 12, 13  # data uio4, clock uio5: not the pins of any listing


def ck_src(c, n, b, x=0, ld=1, ge=0, od=1, **kw):
    """TX on the clock fall, open drain, IL = 1, CK = 1, set-up time (b << kw e) << x."""
    kw = dict(cpin=CKC, gpin=CS, b=b, nm1=n - 1, msb=1, mode=2, dir=1, il=1, od=od, ld=ld, ge=ge, se=x >> 1, wl=x & 1) | kw
    s = cfg_src(c, CKD, **kw)
    i = s.rindex("LDI  R1, ") + 9
    j = s.index("\n", i)
    return s[:i] + str(int(s[i:j]) | 0x10) + s[j:]


def gap_src(n, tag):
    """About 2 * n (n < 256) or 512 * (n >> 8) clocks."""
    if n < 256:
        return f"    LDI  R6, {max(n, 1)}\ng{tag}:\n    DJNZ R6, g{tag}\n"
    return f"    LDI  R5, {n >> 8}\no{tag}:\n    LDI  R6, 0\ng{tag}:\n    DJNZ R6, g{tag}\n    DJNZ R5, o{tag}\n"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
@cocotb.parametrize(case=[(5, 2)] if GL else [(c, x) for c, x in zip(range(8), (0, 1, 2, 3, 3, 2, 1, 0))])
async def test_ck_made_up_protocol(dut, case):
    """A protocol the chip was not made for: 5-bit units, no ACK, no address, own pins and set-up time.
    The program pushes with random gaps. The controller waits for the clock line to go high. Pins only: it reads
    exactly the pushed bits, however late the program is, with the set-up time after each hold."""
    import random
    c, x = case
    g = random.Random(c)
    b, words = 7 + c, [g.randrange(32) for _ in range(14)]
    src = ck_src(c, 5, b, x) + push_src(c, words[0], 1) + ctl_src(1 << c, START)
    for i, w in enumerate(words[1:]):
        src += gap_src(g.choice([1, 1, 1024, 1536, 2048]), i) + push_src(c, w, 1)
    from test_rx import Pads, asm, load, reset
    await reset(dut)
    pads = Pads(dut, od=0x30)
    pads.drive(host_oe=0x01, host_val=0x01)
    await load(dut, pads, asm(src + "    HALT\n"))
    await tick(dut, 150)
    line = lambda p: int(dut.uio_in.value) >> (p - 8) & 1  # noqa: E731
    got, holds, since, last = [], 0, 0, line(CKD)
    low, high = b + 12, 30
    for _ in range(5 * len(words)):
        pads.drive(target=0xFF)
        n = 0
        while not line(CKC):
            await tick(dut)
            since = since + 1 if line(CKD) == last else 0
            last, n = line(CKD), n + 1
            assert n < 5000, f"the clock never goes high after {len(got)} bits"
        if n > 1:
            holds += 1
            assert since >= b << x, f"bit {len(got)}: data stable for {since} clocks, set-up {b << x}"
        got.append(line(CKD))
        await tick(dut, high)
        pads.drive(target=0xFF & ~(1 << (CKC - 8)))
        for _ in range(low):
            await tick(dut)
            since = since + 1 if line(CKD) == last else 0
            last = line(CKD)
    want = [w >> (4 - i) & 1 for w in words for i in range(5)]
    cocotb.log.info(f"MADE-UP ch{c} x{1 << x}: {len(got)} bits, {holds} holds")
    assert got == want, f"got {got}, want {want}"
    assert holds >= 3, "fixture: the program was never late"
    pads.stop()


def ck_probes(dut, c):
    h = chan(dut, c)
    return {n: (lambda n: lambda: sig(h, n))(n) for n in ("hold", "ur", "ty", "fc")}


async def ck_fall(dut, pads, mon):
    """The controller pulls the clock low. Returns the input-change edge."""
    pads.drive(target=0xFF & ~(1 << (CKC - 8)))
    return mon.e


async def ck_held(dut, c, src, n, b, ld):
    """Boot, start with the clock high and one unit queued: the n-th fall is the load point of the empty queue.
    Returns (pads, mon, expected first edge with the CPIN pad low)."""
    pads, mon = await boot(dut, src, ck_probes(dut, c), host_oe=0x08, od=0x30)
    await until_commit(dut, mon, is_ch(3))
    await tick(dut, 6)
    for i in range(n):
        e0 = await ck_fall(dut, pads, mon)
        if i < n - 1:
            await tick(dut, b + 10)
            pads.drive(target=0xFF)
            await tick(dut, 12)
    return pads, mon, e0 + 4 + (b - 1 if ld else 0)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_ck_edges(dut):
    """Section 2: the CPIN pad goes low at the load point (e0 + 4, + B - 1 with LD), not a clock earlier; DPIN stays
    released, E = 1, UR = 0. A PUSH with channel edge Q: bit 0 on the pad at Q + 2, CPIN released exactly
    B << x later. The unit is committed by the next fall. All 8 channels, N = 1, 5, 9, 16, all x, LD 0 and 1."""
    for c, (n, b, x, ld, e) in enumerate(((5, 9, 0, 1, 0), (9, 19, 2, 1, 0), (1, 6, 1, 1, 0), (16, 5, 3, 1, 1),
                                          (5, 3, 0, 0, 0), (9, 1, 0, 0, 0), (1, 1, 1, 0, 0), (7, 20, 2, 0, 1),
                                          (1, 255, 3, 0, 4))):  # set-up 32,640: the largest one below the limit of 32,767
        c, bb = c % 8, b << e
        tag = f"ch{c} N={n} B={bb} x{1 << x} LD={ld}"
        w1, w2 = (1 << n) - 1, pattern(n, c)
        w2 = unit_value([0] + w2[1:], 1)
        src = cfg_ck_e(c, n, b, x, ld, e)
        src += push_src(c, w1, 2) + ctl_src(1 << c, START) + gap_src(1024 + 512 * (n > 6), "a") + push_src(c, w2, 2) + "    HALT\n"
        pads, mon, lo = await ck_held(dut, c, src, n, bb, ld)
        while mon.e < lo + 20:
            await tick(dut)
        assert [mon.oe(lo - 1, CKC), mon.oe(lo, CKC), mon.pad(lo, CKC)] == [0, 1, 0], f"{tag}: CPIN pad around {lo}"
        assert not any(mon.oe(e, CKC) for e in range(lo)), f"{tag}: CPIN driven before the load point"
        pads.drive(target=0xFF)  # the controller lets go: the chip alone holds the line
        assert mon.rows[-1]["ty"] >> 1 & 1, f"{tag}: E in the hold"
        psh = lambda w: w >> 12 == 0xF and w & 7 == 2 and w >> 3 & 1  # noqa: E731
        await until_commit(dut, mon, psh, n=2, timeout=6000, settle=(bb << x) + 12)
        q = mon.chq(psh)[1]
        assert q > lo + 20, "fixture: the PUSH was not late"
        up = q + 2 + (bb << x)
        assert all(not mon.oe(e, CKD) for e in range(lo, q + 2)) and mon.oe(q + 2, CKD), f"{tag}: bit 0"
        assert all(mon.oe(e, CKC) and not mon.pad(e, CKC) for e in range(lo, up)), f"{tag}: CPIN released early"
        assert not any(mon.oe(e, CKC) for e in range(up, mon.e)), f"{tag}: CPIN low after Q + 2 + set-up"
        assert not mon.rows[-1]["ur"] and mon.rows[-1]["fc"] == 1, f"{tag}: UR or committed"
        e0 = await ck_fall(dut, pads, mon)
        await tick(dut, bb + 8)
        d = bb - 1 if ld else 0
        assert mon.rows[e0 + 3 + d]["fc"] == 0 and mon.rows[e0 + 2 + d]["fc"] == 1, f"{tag}: commit"
        mon.stop()
        pads.stop()


def cfg_ck_e(c, n, b, x, ld, e, **kw):
    """ck_src with the B exponent in the CFGB Rd field."""
    s = ck_src(c, n, b, x, ld, **kw)
    i = s.rindex("LDI  R3, ") + 9
    j = s.index("\n", i)
    return s[:i] + str(int(s[i:j]) | e << 5) + s[j:]


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_ck_release(dut):
    """What ends a hold, in the wait and in the set-up time: CTL stop, CFGA, CFGB, the gate, !running (reset). CTL
    start releases for 1 clock and holds again. A flush drops the unit and the hold goes on, a later PUSH
    then works with a full set-up time."""
    c, n, b, x = 3, 5, 10, 3  # set-up 80 clocks
    word, w3 = 0x0A, 0x05
    psh = lambda w: w >> 12 == 0xF and w & 7 == 2 and w >> 3 & 1  # noqa: E731
    kw = dict(cpin=CKC, gpin=CS, b=b, nm1=n - 1, msb=1, mode=2, dir=1, il=1, od=1, ld=1)
    ops = {"stop": (ctl_src(1 << c, STOP), 3), "start": (ctl_src(1 << c, START), 3), "flush": (ctl_src(1 << c, FLUSH), 3),
           "cfga": (cfga_only(c, CKD, **kw), 0), "cfgb": (cfgb_only(c, CKD, **kw), 1), "gate": ("", None), "reset": ("", None)}
    for setup in (0, 1):
        for op, (code, fn) in ops.items():
            tag = f"{op}, {'set-up' if setup else 'wait'}"
            src = ck_src(c, n, b, x, ge=int(op == "gate")) + push_src(c, 0x1F, 1) + ctl_src(1 << c, START) + gap_src(512, "a")
            src += (push_src(c, word, 1) if setup else "") + code
            if op == "flush":
                src += gap_src(100, "b") + push_src(c, w3, 1)
            pads, mon, lo = await ck_held(dut, c, src + "    HALT\n", n, b, 1)
            await tick(dut, b + 6)
            pads.drive(target=0xFF)
            if code:
                await until_commit(dut, mon, is_ch(fn), n=2, timeout=4000, settle=8)
                x0 = mon.chq(is_ch(fn))[1] + 1
            else:
                await until_commit(dut, mon, lambda w: w == 0x4000, timeout=4000, settle=8)
                assert mon.oe(mon.e, CKC), f"fixture: {tag}: no hold"
                if op == "gate":
                    set_uio(pads, CS, 1)
                    x0 = mon.e + 4
                else:
                    dut.rst_n.value = 0
                    x0 = mon.e + 1
                await tick(dut, 12)
            assert mon.oe(x0 - 1, CKC) and mon.oe(lo, CKC), f"{tag}: not held up to the event"
            got = [mon.oe(e, CKC) for e in range(x0, x0 + 6)]
            if op == "flush":
                assert all(got), f"{tag}: {got}"
                assert not mon.oe(x0, CKD), f"{tag}: DPIN not released"
                await until_commit(dut, mon, psh, n=2 + setup, timeout=2000, settle=(b << x) + 10)
                q = mon.chq(psh)[1 + setup]
                assert all(mon.oe(e, CKC) for e in range(lo, q + 2 + (b << x))) and not mon.oe(q + 2 + (b << x), CKC), tag
                bits = []
                for _ in range(n):
                    bits.append(1 - mon.oe(mon.e, CKD))
                    await ck_fall(dut, pads, mon)
                    await tick(dut, b + 8)
                    pads.drive(target=0xFF)
                    await tick(dut, 8)
                assert bits == [w3 >> (4 - i) & 1 for i in range(5)], f"{tag}: sent {bits}"
            elif op == "start":
                # setup: the unit is still queued, so the new load point has a unit: no new hold
                assert got == ([0] * 6 if setup else [0] + [1] * 5), f"{tag}: {got}"
            else:
                assert not any(got), f"{tag}: {got}"
            dut.rst_n.value = 1
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_ck_no_hold_and_long(dut):
    """The clock is high at the load point (LD longer than the low time): no hold, an idle unit and UR as today. A
    hold with no unit has no limit: still held after 70,000 clocks, then a PUSH from the program goes out."""
    c, n = 6, 5
    pads, mon = await boot(dut, ck_src(c, n, 30) + push_src(c, 0x0A, 1) + ctl_src(1 << c, START) + "    HALT\n",
                           ck_probes(dut, c), host_oe=0x08, od=0x30)
    await until_commit(dut, mon, is_ch(3))
    for _ in range(n + 2):
        await ck_fall(dut, pads, mon)
        await tick(dut, 15)
        pads.drive(target=0xFF)
        await tick(dut, 25)
    assert not any(mon.oe(e, CKC) for e in range(mon.e)) and mon.rows[-1]["ur"], "held a high clock, or no UR"
    mon.stop()
    pads.stop()
    src = ck_src(c, n, 9) + push_src(c, 0x1F, 1) + ctl_src(1 << c, START) + gap_src(140 << 8, "a") + push_src(c, 0x0F, 1)
    pads, mon, lo = await ck_held(dut, c, src + "    HALT\n", n, 9, 1)
    await tick(dut, 20)
    pads.drive(target=0xFF)
    await tick(dut, 70000)
    assert all(mon.oe(e, CKC) for e in range(lo, mon.e)) and not mon.rows[-1]["ur"], "the hold ended by itself"
    await until_commit(dut, mon, lambda w: w == 0x4000, timeout=8000, settle=20)
    assert not mon.oe(mon.e, CKC) and mon.oe(mon.e, CKD), "not released by the PUSH"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_ck_shared_clock(dut):
    """Two channels with one CPIN: the line stays low until the later one is ready. Pads: the hold wins over a
    lower-numbered channel and the core on the same pin. A start with an empty queue and a low clock holds."""
    b = 6
    src = ck_src(2, 4, b) + ck_src(5, 4, b).replace(f"LDI  R1, {CKC << 4 | CKD}", f"LDI  R1, {CKC << 4 | 14}")
    src += ctl_src(0x24, START) + gap_src(60, "a") + push_src(5, 5, 1) + gap_src(60, "b") + push_src(2, 5, 1) + "    HALT\n"
    pads, mon = await boot(dut, src, {f"h{c}": (lambda h: lambda: sig(h, "hold"))(chan(dut, c)) for c in (2, 5)}, od=0x70,
                           target=0xFF & ~(1 << (CKC - 8)))
    a = (await until_commit(dut, mon, is_ch(3)))[0] + 1
    pads.drive(target=0xFF)
    psh = lambda w: w >> 12 == 0xF and w & 7 == 2 and w >> 3 & 1  # noqa: E731
    await until_commit(dut, mon, psh, n=2, settle=20)
    q5, q2 = mon.chq(psh)
    assert mon.changes(lambda e: mon.oe(e, CKC), after=a) == [a + 2, q2 + 2 + b], "shared line"
    assert mon.changes(lambda e: mon.rows[e]["h5"], after=a) == [a + 1, q5 + 1 + b], "ch5"
    mon.stop()
    pads.stop()
    # ch0 owns the clock pin and drives it high, ch4 holds it: low wins.
    src = cfg_src(0, CKC, b=200, nm1=0, mode=0, dir=1, il=1) + ck_src(4, 4, b)
    src += ctl_src(0x10, START) + gap_src(20, "a") + ctl_src(0x01, START) + "    HALT\n"
    pads, mon = await boot(dut, src, ck_probes(dut, 4), od=0x10)
    await until_commit(dut, mon, is_ch(3), n=2, settle=20)
    a = mon.chq(is_ch(3))[1]
    assert sig(chan(dut, 0), "own") and mon.rows[-1]["hold"], "fixture: both on the pin"
    assert all(mon.oe(e, CKC) and not mon.pad(e, CKC) for e in range(a, mon.e)), "ch0 won over the hold"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_ck_flush_at_release(dut):
    """A flush swept over the last clock of the set-up time. Channel edge <= the end of the hold: the unit is lost and the
    hold goes on. One clock later: CPIN is released on time."""
    c, seen = 1, set()
    psh = lambda w: w >> 12 == 0xF and w & 7 == 2 and w >> 3 & 1  # noqa: E731
    for b in range(4, 16):
        src = ck_src(c, 5, b) + ctl_src(1 << c, START) + gap_src(40, "a") + push_src(c, 0x0A, 1) + ctl_src(1 << c, FLUSH)
        pads, mon = await boot(dut, src + "    HALT\n", ck_probes(dut, c), od=0x30, target=0xFF & ~(1 << (CKC - 8)))
        await until_commit(dut, mon, is_ch(3))
        pads.drive(target=0xFF)
        await until_commit(dut, mon, is_ch(3), n=2, settle=40)
        end, f = mon.chq(psh)[0] + 1 + b, mon.chq(is_ch(3))[1]
        seen.add(f - end)
        assert mon.oe(end, CKC), f"B={b}: released early"
        assert [mon.oe(e, CKC) for e in (end + 1, mon.e)] == [int(f <= end)] * 2, f"B={b}: flush at the end of the hold {f - end:+d}"
        assert not mon.oe(mon.e, CKD), f"B={b}: DPIN not released"
        mon.stop()
        pads.stop()
    assert {-1, 0, 1} <= seen, f"fixture: flush offsets {sorted(seen)}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_ck_flush_at_gate_off(dut):
    """A gate that goes off ends the hold (docs/channels.md section 2), also if a flush comes in the same clock: the gate is swept over a
    flush in the set-up time. CPIN is low until 3 clocks after the gate pin changes, and never again."""
    c, b, seen = 1, 25, set()  # set-up 200 clocks
    for d in range(-5, 6):
        src = ck_src(c, 5, b, 3, ge=1) + push_src(c, 0x1F, 1) + ctl_src(1 << c, START) + gap_src(600, "a")
        src += push_src(c, 0x0A, 1) + gap_src(20, "b") + ctl_src(1 << c, FLUSH)
        pads, mon, lo = await ck_held(dut, c, src + "    HALT\n", 5, b, 1)
        psh = lambda w: w >> 12 == 0xF and w & 7 == 2 and w >> 3 & 1  # noqa: E731
        await until_commit(dut, mon, psh, n=2, timeout=4000, settle=47 + d)
        g = mon.e
        set_uio(pads, CS, 1)
        await until_commit(dut, mon, is_ch(3), n=2, timeout=200, settle=20)
        f = mon.chq(is_ch(3))[1]
        seen.add(f - g)
        assert mon.oe(g + 3, CKC), f"{f - g:+d}: fixture: no hold"
        assert not any(mon.oe(e, CKC) for e in range(g + 4, mon.e + 1)), f"flush {f - g:+d} clocks after the gate: hold goes on"
        mon.stop()
        pads.stop()
    assert set(range(1, 7)) <= seen, f"fixture: flush offsets {sorted(seen)}"


@cocotb.test(skip=GL)  # RTL probes
async def test_ck_refill(dut):
    """Eight channels, N = 1, one shared clock, more units than the flops hold: the refills cannot keep up, so holds start
    with units still in txstore. Every line shows its units in order: no idle bit, no loss."""
    n = 14
    src = "".join(ck_src(c, 1, 1, ld=0).replace(f"LDI  R1, {CKC << 4 | CKD}", f"LDI  R1, {CKC << 4 | c}") for c in range(8))
    src += f"    LDI  R5, {n}\np:\n" + "".join(f"    PUSH {c}, R5, 0, 1\n" for c in range(8)) + "    DJNZ R5, p\n"
    hs = [chan(dut, c) for c in range(8)]
    pads, mon = await boot(dut, src + ctl_src(0xFF, START) + "    HALT\n",
                           {"w": lambda: sum((sig(h, "hold") and sig(h, "sc") + sig(h, "rif") > 0) << i for i, h in enumerate(hs))},
                           od=0x20)
    await until_commit(dut, mon, is_ch(3), timeout=5000, settle=12)
    got = []
    for _ in range(n):
        pads.drive(target=0xFF)
        await tick(dut)
        while not int(dut.uio_in.value) >> 5 & 1:
            await tick(dut)
        got.append(int(dut.uo_out.value))
        await tick(dut, 2)
        pads.drive(target=0xDF)
        await tick(dut, 6)
    want = [0xFF * ((n - i) & 1) for i in range(n)]
    assert any(x["w"] for x in mon.rows), "fixture: no hold with units in txstore"
    assert got == want, [hex(x) for x in got]
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_ck_pads_link_core(dut):
    """Pads: the host link wins over a hold on uio7 (the message arrives whole), a hold wins over the core."""
    c = 4
    src = ck_src(c, 4, 6).replace(f"LDI  R1, {CKC << 4 | CKD}", f"LDI  R1, {15 << 4 | CKD}") + ctl_src(1 << c, START)
    src += cfg_src(1, 0, cpin=1, nm1=7) + "    LDI  R1, 2\n    LDI  R2, 0x41\n    LDI  R3, 0x08\n    CTL  R1, R2, R3\n    HALT\n"
    pads, mon = await boot(dut, src, ck_probes(dut, c), host_oe=0x40, host_val=0x40, od=0x10)
    hl = HostLink(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=20)
    for b in (1, 0, 1, 1, 0, 0, 1, 0):
        set_ui(dut, 0, b)
        await tick(dut, 4)
        set_ui(dut, 1, 1)
        await tick(dut, 6)
        set_ui(dut, 1, 0)
        await tick(dut, 6)
    await tick(dut, 900)
    assert mon.rows[-1]["hold"], "fixture: no hold on uio7"
    assert [HostLink.units(m, 8) for m in hl.taken()] == [[0x4D]], hl.msgs
    task.cancel()
    mon.stop()
    pads.stop()
    d = (CKC << 4) | CKC
    src = ck_src(c, 4, 6) + ctl_src(1 << c, START) + gap_src(20, "a") + f"    LDI  R1, {d}\n    LDI  R2, 4\n    PSET R1, 1, R2\n    HALT\n"
    pads, mon = await boot(dut, src, ck_probes(dut, c), od=0x10)
    await until_commit(dut, mon, lambda w: w == 0x4000, settle=20)
    a = mon.chq(is_ch(3))[0]
    assert all(mon.oe(e, CKC) and not mon.pad(e, CKC) for e in range(a + 2, mon.e)), "the core won over the hold"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_ck_other_modes(dut):
    """MODE 01 and 11 and PD: a hold starts at an activation with a low clock (CTL start or the gate), the unit goes out bit
    by bit after it. MODE 01 at a later load point: the clock is high, so no hold: an idle unit and UR."""
    for c, (mode, ge) in enumerate(((1, 0), (3, 0), (1, 1), (3, 1), (2, 1))):
        n, b, word = 5, 6, 0x0D
        src = ck_src(c, n, b, ld=0, mode=mode, ge=ge, pd=ge) + ctl_src(1 << c, START) + gap_src(200, "a") + push_src(c, word, 1)
        pads, mon = await boot(dut, src + "    HALT\n", ck_probes(dut, c), host_oe=0x04, host_val=0x04 * ge, od=0x30,
                               target=0xFF & ~(1 << (CKC - 8)))
        await until_commit(dut, mon, is_ch(3), settle=20)
        tag = f"mode {mode} gate {ge}"
        if ge:
            assert not mon.oe(mon.e, CKC), f"{tag}: held with the gate off"
            set_uio(pads, CS, 0)
            await tick(dut, 6)
        assert mon.oe(mon.e, CKC), f"{tag}: no hold"
        await until_commit(dut, mon, lambda w: w == 0x4000, settle=30)
        assert not mon.oe(mon.e, CKC), f"{tag}: not released"
        got, lv = [1 - mon.oe(mon.e, CKD)], 0
        while len(got) < n:
            lv ^= 1
            pads.drive(target=0xFF if lv else 0xDF)
            await tick(dut, 10)
            if mode >> (1 - lv) & 1:
                got.append(1 - mon.oe(mon.e, CKD))
        assert got == [word >> (4 - i) & 1 for i in range(5)], f"{tag}: {got}"
        if mode == 1:
            for lv in (0, 1, 0, 1, 0):
                pads.drive(target=0xFF if lv else 0xDF)
                await tick(dut, 10)
            assert not mon.oe(mon.e, CKC) and mon.rows[-1]["ur"], f"{tag}: hold on a high clock"
        if mode == 3 and not ge:
            # Both edges count, N = 5: the next load point is a rise (clock high: no hold, an idle unit, UR), the one after it a fall: hold.
            for i, lv in enumerate((1, 0, 1, 0, 1, 0)):
                assert not mon.oe(mon.e, CKC), f"{tag}: hold before edge {i}"
                pads.drive(target=0xFF if lv else 0xDF)
                await tick(dut, 10)
            assert mon.oe(mon.e, CKC) and mon.rows[-1]["ur"], f"{tag}: no hold at a load point with a low clock"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_ck_low_time(dut):
    """Section 2 rule: with a clock low time of B + 5 clocks the hold comes in time: the line never goes high between the
    controller's release and the PUSH."""
    c, n = 2, 5
    for b in (2, 9, 40):
        src = ck_src(c, n, b) + push_src(c, 0x1F, 1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, ck_probes(dut, c), host_oe=0x08, od=0x30)
        await until_commit(dut, mon, is_ch(3))
        await tick(dut, 6)
        for i in range(n):
            e0 = await ck_fall(dut, pads, mon)
            await tick(dut, b + 5)
            pads.drive(target=0xFF)
            await tick(dut, 30)
            line = [mon.rows[e]["uin"] >> (CKC - 8) & 1 for e in range(e0 + 1, mon.e)]
            assert any(line) == (i < n - 1), f"B={b}, fall {i + 1}: clock line {line}"
        mon.stop()
        pads.stop()


# ------------------------------------------------------------------ section 10 checks on the pins, with the real host model


def with_e(s, e):
    """B exponent e (CFGB Rd[7:5]) in the last CFGB of s."""
    i = s.rindex("LDI  R3, ") + 9
    j = s.index("\n", i)
    return s[:i] + str(int(s[i:j]) | e << 5) + s[j:]


@cocotb.test(skip=GL)  # run time
@cocotb.parametrize(p=[10, 9])
async def test_rx_bound(dut, p):
    """Check 25: bursts of 30 units, all 8 channels finish a unit on the same edge every p clocks, the host ACKs at once.
    p = 10: no loss, every bit right. p = 9: a loss, reported, and what arrived before it is right."""
    import random
    src = "".join(cfg_src(c, MOSI, cpin=SCK, nm1=0, mode=1) for c in range(8)) + link_ld(0x08, mask=0xFF, rs=START)
    pads, mon = await boot(dut, src + "    HALT\n", {}, host_oe=0x58, host_val=0)
    hl = HostLink(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    await until_commit(dut, mon, is_ch(3))
    await tick(dut, 400)
    g = random.Random(5)
    bits = [g.randrange(2) for _ in range(30 * (4 if p == 10 else 1))]
    for i, b in enumerate(bits):
        set_uio(pads, MOSI, b)
        await tick(dut, 1)
        set_uio(pads, SCK, 1)
        await tick(dut, 4)
        set_uio(pads, SCK, 0)
        await tick(dut, p - 5)
        if i % 30 == 29:
            await tick(dut, 3000)
    await tick(dut, 3000)
    lost = {m["ch"] for m in hl.taken() if m["loss"]}
    got = {c: [u for m in hl.taken() if m["ch"] == c for u in m["bytes"]] for c in range(8)}
    for c in range(8):
        assert got[c] == bits[:len(got[c])], f"ch{c}: wrong data"
        assert (len(got[c]) == len(bits)) == (c not in lost), f"ch{c}: {len(got[c])} units, loss {c in lost}"
    assert bool(lost) == (p == 9), f"{p} clocks per unit: channels with a loss {lost}"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # run time
async def test_loss_in_flight(dut):
    """Check 13: a loss while a message of ch1 is in flight: that message has loss 0, the next one has loss 1."""
    src = cfg_src(1, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1) + link_ld(0x08, mask=2, rs=START)
    pads, mon = await boot(dut, src + "    HALT\n", {}, host_oe=0x5C, host_val=1 << (CS - 8))
    hl = HostLink(4, ack_delay=150)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    await until_commit(dut, mon, is_ch(3))
    await tick(dut, 400)
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    u = pattern(8, 5)
    await clock_bits(dut, pads, mon, u, 1, 2, 2)
    await tick(dut, 30)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)
    set_uio(pads, CS, 1)
    cut = mon.e
    await tick(dut, 1500)
    got = [(m["ch"], m["loss"], list(m["bytes"])) for m in hl.taken()]
    assert got == [(1, 0, [unit_value(u, 1)]), (1, 1, [])], got
    assert hl.taken()[0]["xfers"][0][0] < cut < hl.taken()[0]["ack"], "fixture: the loss is not inside the message"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # run time
async def test_loss_above_limit(dut):
    """Check 29: N = 16, 18 units, then CS rises in a unit: messages of 16 and 2 units, loss 1 only on the last."""
    c = 5
    src = cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=15, msb=1, mode=1) + link_ld(0x08, mask=1 << c, rs=START)
    pads, mon = await boot(dut, src + "    HALT\n", {}, host_oe=0x5C, host_val=0x40 | 1 << (CS - 8))
    hl = HostLink(4)
    hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    await until_commit(dut, mon, is_ch(3))
    set_uio(pads, CS, 0)
    await tick(dut, 3)
    units = [pattern(16, 500 + u) for u in range(18)]
    for u in units + [[1, 0, 1]]:
        await clock_bits(dut, pads, mon, u, 1, 2, 2)
    set_uio(pads, CS, 1)
    await tick(dut, 20)
    hl.release()
    await tick(dut, 1500)
    assert [(m["ch"], m["loss"], m["count"]) for m in hl.taken()] == [(c, 0, 32), (c, 1, 4)]
    assert [x for m in hl.taken() for x in HostLink.units(m, 16)] == [unit_value(u, 1) for u in units]
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # run time
async def test_full_and_ack(dut):
    """Check 14 with the host's own ACK: the store is full (32), unit 33 is done at X = e0 + 3 (section 5), the ACK frees the store at
    K = ACK row + 3. X + 1 >= K: kept. Earlier: lost and reported."""
    c, seen = 1, set()
    for d in range(-4, 5):
        src = cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x08, mask=1 << c, rs=START)
        pads, mon = await boot(dut, src + "    HALT\n", {}, host_oe=0x58, host_val=0x40)
        hl = HostLink(4)
        hl.busy()
        task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
        await until_commit(dut, mon, is_ch(3))
        await tick(dut, 300)
        units = [pattern(8, 700 + u) for u in range(33)]
        for u in units[:32]:
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
        await clock_bits(dut, pads, mon, units[32][:7], 1, 2, 2)
        set_uio(pads, SCK, 0)
        set_uio(pads, MOSI, units[32][7])
        r = await release_at(dut, hl)
        ack = r + 3 + 1 + 4 * 66 + 2     # M = r + 3, 67 transfers, last toggle at P + R / 2, the ACK in that row
        while mon.e < ack - 1 + d:
            await tick(dut)
        set_uio(pads, SCK, 1)
        e0 = mon.e
        await tick(dut, 900)
        k = hl.taken()[0]["ack"] + 3
        off = e0 + 4 - k
        seen.add(off)
        kept = off >= 0
        want = [(c, 0, 32), (c, 0, 1)] if kept else [(c, 0, 32), (c, 1, 0)]
        assert [(m["ch"], m["loss"], m["count"]) for m in hl.taken()] == want, f"X + 1 = K {off:+d}"
        assert [b for m in hl.taken() for b in m["bytes"]] == [unit_value(u, 1) for u in units[:32 + kept]], f"X + 1 = K {off:+d}"
        task.cancel()
        mon.stop()
        pads.stop()
    assert {-1, 0, 1} <= seen, f"fixture: offsets {sorted(seen)}"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # run time
async def test_cfg_in_message(dut):
    """Checks 20 and 35 with the real link: ch1 has 21 units of 16 bits, the program does CFGB on ch1 at C, swept over the message start
    M. C >= M: the message goes out whole (16 units), the other 5 are dropped. C < M: all 21 are dropped. Then a
    message with count 0 and loss 1."""
    c, seen = 1, set()
    units = [pattern(16, 800 + u) for u in range(21)]
    want = [unit_value(u, 1) for u in units[:16]]
    kw = dict(cpin=SCK, nm1=15, msb=1, mode=1)
    for d in list(range(-34, 4)) + [40, 150]:
        src = cfg_src(c, MOSI, **kw) + cfg_src(2, 0, cpin=1, nm1=0, nb=1) + link_ld(0x08, mask=6, rs=START)
        src += "    LDI  R4, 4\n    LDI  R5, 0\n    WAIT R4, R4, R5\n" + cfgb_only(c, MOSI, **kw) + "    HALT\n"
        pads, mon = await boot(dut, src, {}, host_oe=0x58, host_val=0x40)
        hl = HostLink(4)
        hl.busy()
        task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
        await until_commit(dut, mon, is_ch(3))
        await tick(dut, 300)
        for u in units:
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
        await tick(dut, 20)
        for i in range(-40, 160):
            if i == 0:
                n = len(hl.pin)
                hl.release(rule=False)
            if i == d:
                set_ui(dut, 1, 1)
            await tick(dut)
        await tick(dut, 1200)
        r = next(e for e in sorted(hl.pin)[n - 1:] if hl.pin[e] == 0)  # the first low row, as in release_at
        cc, m = mon.chq(is_ch(1))[-1], r + 3
        seen.add(cc - m)
        got = [(x["loss"], HostLink.units(x, 16)) for x in hl.taken()]
        assert got == ([(0, want)] if cc >= m else []) + [(1, [])], f"C = M {cc - m:+d}: {[(a, len(b)) for a, b in got]}"
        set_ui(dut, 1, 0)
        task.cancel()
        mon.stop()
        pads.stop()
    assert {-1, 0, 1} <= seen, f"fixture: offsets {sorted(seen)}"


@cocotb.test(skip=GL)  # RTL probes
async def test_full_queue_wait_timeout(dut):
    """Check 18: a TX queue of a stopped channel is full (34). WAIT D with timeout 4,096 ends with WTO = 1, so the program jumps
    over the PUSH behind it: 34 PUSHes in all, nothing lost."""
    c = 4
    src = cfg_src(c, 5, dir=1) + "    LDI  R5, 34\nf:\n" + f"    PUSH {c}, R5, 0, 1\n    DJNZ R5, f\n"
    src += f"    LDI  R1, {1 << c}\n    LDI  R3, 0x80\n    WAIT R1, R1, R3\n    LDI  R2, 30\n    JC   R2, p\n    HALT\np:\n    PUSH {c}, R5, 0, 1\n    HALT\n"
    h = chan(dut, c)
    pads, mon = await boot(dut, src, {"fc": lambda: sig(h, "fc"), "l": lambda: sig(h, "lflag")})
    w = (await until_commit(dut, mon, is_ch(4)))[0]
    await until_commit(dut, mon, lambda x: x == 0x4000, timeout=5000)
    nxt = mon.commits(lambda x: x == 0x021E)[0]  # LDI R2, 30
    assert nxt == w + 4096 + 2, f"the WAIT ended after {nxt - w} clocks"
    assert len(mon.commits(lambda x: is_ch(2)(x) and x >> 3 & 1)) == 34, "the PUSH behind the WAIT was not skipped"
    assert int(rtl(dut).wto.value) == 1 and (mon.rows[-1]["fc"], mon.rows[-1]["l"]) == (34, 0)
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_core_only_overrun(dut):
    """Check 23: NB = 1, two units with no RCV: L = 1, slot 0 = the newest, nothing stored, no message with the link on."""
    c = 3
    src = cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + link_ld(0x08, mask=1 << c, rs=START) + "    HALT\n"
    pads, mon = await boot(dut, src, {}, host_oe=0x58, host_val=0)
    hl = HostLink(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    await until_commit(dut, mon, is_ch(3))
    h = chan(dut, c)
    a, b = pattern(8, 31), pattern(8, 32)
    await clock_bits(dut, pads, mon, a, 1, 2, 2)
    await tick(dut, 8)
    assert (sig(h, "uv"), sig(h, "lflag"), sig(h, "slot0")) == (1, 0, unit_value(a, 1)), "first unit"
    await clock_bits(dut, pads, mon, b, 1, 2, 2)
    await tick(dut, 1500)
    assert a != b and (sig(h, "uv"), sig(h, "lflag"), sig(h, "slot0")) == (1, 1, unit_value(b, 1)), "second unit"
    assert int(rtl(dut).chans.qc.value) == 0 and not hl.msgs and not hl.xfers, "a core-only unit left the channel"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # run time
async def test_rx_largest_b(dut):
    """Check 33: UART frames with B = 32,768, N = 2, sender exact and 2 % off: each unit reaches the host, no loss."""
    c = 6
    src = with_e(cfg_src(c, 0, b=0, nm1=1, mode=0, se=1, il=1), 7)
    pads, mon = await boot(dut, src + link_ld(0x08, mask=1 << c, rs=START) + "    HALT\n", {}, host_oe=0x40, host_val=0)
    hl = HostLink(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    set_ui(dut, 0, 1)
    await tick(dut, 400)
    want = []
    for u, b in ((1, 32768), (2, 33423), (1, 32113)):
        for i, lv in enumerate((0, u & 1, u >> 1, 1)):
            set_ui(dut, 0, lv)
            if (u, i) == (2, 2):
                e0 = mon.e  # the last data edge of this frame: the relock makes all after it independent of the sender
            await tick(dut, b)
        want.append((c, 0, bytes([u])))
    await tick(dut, 1000)
    assert [(m["ch"], m["loss"], m["bytes"]) for m in hl.taken()] == want, hl.taken()
    x = e0 + 2 + 16384 + 32768  # section 5: half a bit, then one bit to the stop sample, unit done one clock after it
    assert hl.taken()[1]["xfers"][0][0] == x + 5, f"first toggle {hl.taken()[1]['xfers'][0][0]}, want {x + 5}"
    task.cancel()
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ ST (docs/isa.md, ST)

IS_ST = lambda w: w >> 12 == 0xE  # noqa: E731
IS_HALT = lambda w: w == 0x4000  # noqa: E731


async def st_boot(dut, src, dmem, host_oe=0x18, extra=()):
    """Reset, load dmem (zeros up to 256) and the program, monitor with the registers after each edge. extra = words without a
    mnemonic, put before the last word (HALT)."""
    from chtb import Mon
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=host_oe, host_val=0)
    if dmem:
        await load_dmem_pads(dut, pads, list(dmem) + [0] * (256 - len(dmem)))
        pads.drive(host_oe=host_oe, host_val=0)  # load_dmem_pads releases uio[1:0]
    ws = asm(src)
    await load(dut, pads, ws[:-1] + list(extra) + ws[-1:])
    regs, ch, dm = dut.DUT.datapath.regs.mem, dut.DUT.datapath.chans, dut.DUT.dmem
    # hit: an ST in the clock of a TX queue read (bit 0), an RX store write (bit 1), an RX store read for the link (bit 2)
    return pads, Mon(dut, {"rf": lambda: [int(regs[r].value) for r in range(8)],
                           "hit": lambda: int(dm.cwen.value) and (int(ch.tg_v.value) | int(ch.gnt_v.value) << 1 | int(ch.lk_rd.value) << 2)})


def dmem_now(dut):
    return [int(dut.DUT.dmem.sram.mem[a].value) for a in range(256)]


@cocotb.test(skip=GL)  # RTL probes
@cocotb.parametrize(strobes=[0, 1])
async def test_st_all_addresses(dut, strobes):
    """ST to all 256 addresses, from 0x80 up over the wrap 255 -> 0. Rm + 1 every time, no pin changes. strobes = 1: the host
    strobes other data at the same time, which must do nothing (it loads only before the start). Then a reset and a second
    program that loads every byte back: reset does not clear the data memory."""
    import random
    old = [random.Random(9).randrange(256) for _ in range(256)]
    want = [(0x35 - (a - 0x80)) & 0xFF for a in range(256)]
    old = [o if o != w else o ^ 0xFF for o, w in zip(old, want)]
    src = "    LDI  R2, 0x80\n    LDI  R5, 0x35\n    LDI  R6, 0\nl:\n    ST   [R2], R5\n    DJNZ R5, n\nn:\n    DJNZ R6, l\n    HALT\n"
    pads, mon = await st_boot(dut, src, old, host_oe=0x1B if strobes else 0x18)
    if strobes:
        for i in range(800):
            dut.ui_in.value = 0xA5 ^ i & 0xFF
            pads.drive(host_val=3 * (i & 1))
            await tick(dut, 2 + (i & 1))
        pads.drive(host_val=0)
    await until_commit(dut, mon, IS_HALT, timeout=4000)
    c = mon.commits(IS_ST)
    assert len(c) == 256, f"{len(c)} ST"
    assert [mon.rows[e]["rf"][2] for e in c] == [(0x81 + i) & 0xFF for i in range(256)], "Rm is not + 1 in the clock after the ST"
    got = dmem_now(dut)
    assert got == want, f"wrong at {[hex(a) for a in range(256) if got[a] != want[a]][:8]}"
    assert len({(r["uo"], r["oe"]) for r in mon.rows}) == 1, "a pin changed"
    mon.stop()
    pads.stop()
    src = "    LDI  R2, 0\n    LDI  R6, 0\nl:\n    LD   R0, [R2]\n    DJNZ R6, l\n    HALT\n"
    pads, mon = await st_boot(dut, src, None)
    await until_commit(dut, mon, IS_HALT, timeout=4000)
    back = [mon.rows[e + 1]["rf"][0] for e in mon.commits(lambda w: w >> 12 == 7)]
    assert back == want, "LD after the reset"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_st_register_pairs(dut):
    """Every Rs with every Rm: dmem[Rm] <- Rs, Rm + 1, no other register and no other address changes. Rs = Rm: the old value, the
    address, is stored. The reserved words at the end (1011 to 1101, CH fn 110 and 111) must not write the memory."""
    import random
    g = random.Random(4)
    pairs = [(s, m) for s in range(8) for m in range(8)]
    g.shuffle(pairs)
    addr = [255] + g.sample(range(255), 63)
    old = [g.randrange(256) for _ in range(256)]
    want, src = list(old), ""
    for (s, m), a in zip(pairs, addr):
        v = a if s == m else old[a] ^ g.randrange(1, 256)
        src += (f"    LDI  R{s}, {v}\n" if s != m else "") + f"    LDI  R{m}, {a}\n    ST   [R{m}], R{s}\n"
        want[a] = v
    pads, mon = await st_boot(dut, src + "    HALT\n", old, extra=[o << 12 | 0x053 for o in range(11, 14)] + [0xF056, 0xF057])
    await until_commit(dut, mon, IS_HALT)
    c = mon.commits(IS_ST)
    assert len(c) == 64
    for e, (s, m), a in zip(c, pairs, addr):
        b = list(mon.rows[e - 1]["rf"])
        b[m] = (a + 1) & 0xFF
        assert mon.rows[e]["rf"] == b, f"ST [R{m}], R{s}: registers {mon.rows[e]['rf']}, want {b}"
    got = dmem_now(dut)
    assert got == want, f"wrong at {[(hex(a), got[a], want[a]) for a in range(256) if got[a] != want[a]][:6]}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_st_order_and_clocks(dut):
    """ST takes 1 clock: in a stream the next op commits at S + 1. An LD right after an ST of the same address reads the new byte, an
    ST right after an LD does not change what the LD read, two ST in a row both land. After a timed op of Rd the op after ST never
    starts later than after LD in the same place, and never before the Rd clocks are over: with a stream running into the timed op
    and without. ST is not prefetched, so it cannot hide in a long hold (Rd = 8). No measured clock numbers here."""
    const = "    LDI  R0, 0xC4\n    LDI  R1, 7\n    LDI  R2, 7\n    LDI  R3, 0x3A\n    LDI  R4, 0x22\n    LDI  R5, 2\n    LDI  R7, 0x1C\n"
    old = [0x11 * (i + 1) for i in range(12)]
    for stream in (0, 1):
        pre = const + ("    IN   R4, R6, R5\n    LDI  R6, 1\n" if stream else "")
        for name, ops, mem, regs in (
                ("ST LD", "    ST   [R1], R0\n    LD   R3, [R2]\n", {7: 0xC4}, {1: 8, 2: 8, 3: 0xC4}),
                ("LD ST", "    LD   R3, [R2]\n    ST   [R1], R0\n", {7: 0xC4}, {1: 8, 2: 8, 3: 0x88}),
                ("ST ST", "    ST   [R1], R0\n    ST   [R1], R3\n", {7: 0xC4, 8: 0x3A}, {1: 9}),
                ("ST ST same", "    ST   [R1], R0\n    ST   [R2], R3\n", {7: 0x3A}, {1: 8, 2: 8})):
            pads, mon = await st_boot(dut, pre + ops + "    LDI  R7, 0x5E\n    HALT\n", old)
            await until_commit(dut, mon, IS_HALT)
            tag = f"{name} stream={stream}"
            m = dmem_now(dut)[:12]
            assert m == [mem.get(a, old[a]) for a in range(12)], f"{tag}: {m}"
            r = mon.rows[-1]["rf"]
            assert all(r[k] == v for k, v in regs.items()), f"{tag}: registers {r}, want {regs}"
            if stream:
                c = mon.commits(lambda w: w >> 12 in (7, 0xE) or w == 0x075E)
                gaps = [c[1] - c[0], c[2] - c[1]]
                n = {"ST LD": 1, "LD ST": 0}.get(name, 2)  # LD stops the stream: only the ST before it are checked
                assert gaps[:n] == [1] * n, f"{tag}: clocks {gaps}, want 1 for each ST before an LD"
            mon.stop()
            pads.stop()
    for stream, rd in [(s, r) for s in (0, 1) for r in range(1, 9)]:
        gap = {}
        for op in ("ST   [R1], R0", "LD   R0, [R1]"):
            src = const + ("    IN   R4, R6, R5\n" if stream else "") + f"    LDI  R5, {rd}\n    LDI  R4, 0x22\n    LDI  R4, 0x22\n    PSET R4, 0, R5\n    {op}\n    PSET R4, 1, R5\n    HALT\n"
            pads, mon = await st_boot(dut, src, old)
            await tick(dut, 60)
            low = [e for e in range(mon.e) if not mon.pad(e, 2)]
            gap[op[:2]] = len(low)
            assert low and low[-1] - low[0] + 1 == len(low), f"{op} Rd={rd} stream={stream}: pin low {low}"
            pre = mon.commits(lambda w: w == 0x0422)[-2:]
            assert not stream or pre[1] - pre[0] == 1, f"fixture: no stream before the timed op: {pre}"
            mon.stop()
            pads.stop()
        assert rd <= gap["ST"] <= gap["LD"], f"Rd={rd} stream={stream}: low {gap}, want Rd <= ST <= LD"
        assert rd < 8 or gap["ST"] > rd, f"Rd={rd} stream={stream}: low {gap}: ST was prefetched"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_st_and_outm_stream(dut):
    """ST at every place around the refill of an OUTM stream (Rd >= 4): the stream sends its bytes, the ST lands, and the stream pointer
    R6 is right. The ST can also change the byte that the stream reads next: before the 8th OUTM the new byte goes out,
    after it the old one. The stored register can be R0, the shifter of the stream itself. Rd 9 and 20: long OUTM."""
    old = [0xD2, 0x4B, 0x96, 0x33, 0x0F, 0x55]
    for rd in (4, 5, 6, 9, 20):
        for at in range(5, 13):
            for a, rs in ((5, 7), (1, 7), (5, 0), (1, 0)):
                new = 0xA7 if rs else 0xD2 >> at if at < 8 else old[1] >> (at - 8)
                src = f"    LDI  R2, 0x55\n    LDI  R4, {rd}\n    LDI  R6, 0\n    LDI  R1, {a}\n    LDI  R7, 0xA7\n    LD   R0, [R6]\n"
                src += "".join((f"    ST   [R1], R{rs}\n" if k == at else "") + "    OUTM R2, R0, R4\n" for k in range(16)) + "    HALT\n"
                pads, mon = await st_boot(dut, src, old)
                bits = []
                dp = dut.DUT.datapath
                for _ in range(500):
                    await tick(dut)
                    if int(dp.do_start.value) and int(dp.op_word.value) >> 12 == 2:
                        bits.append(int(dp.regs.mem[0].value) & 1)
                        if len(bits) == 16:
                            r6 = int(dp.regs.mem[6].value)  # one refill is done: 2. The second refill would hide a lost write.
                    if mon.commits(IS_HALT):
                        break
                tag = f"Rd={rd} ST R{rs} before OUTM {at} to {a}"
                b1 = new if a == 1 and at < 8 else old[1]
                assert bits == [0xD2 >> i & 1 for i in range(8)] + [b1 >> i & 1 for i in range(8)], f"{tag}: {bits}"
                await tick(dut, 8)
                m = dmem_now(dut)[:6]
                assert m == [new if q == a else old[q] for q in range(6)], f"{tag}: memory {m}"
                r = mon.rows[-1]["rf"]
                assert (r[1], r6, r[6]) == (a + 1, 2, 3), f"{tag}: R1 = {r[1]}, R6 = {r6} before the second refill, {r[6]} at the end"
                mon.stop()
                pads.stop()


@cocotb.test()
async def test_st_channel_bytes(dut):
    """The use: bytes come in on a channel (RCV), go to the data memory (ST) and are sent back later (LD, PUSH) on a UART. Pads only."""
    from chtb import Mon
    from test_rx import Pads, asm, load, reset
    data = [0x4E, 0xB1, 0x07, 0xD8, 0x62]
    src = cfg_src(3, MOSI, cpin=SCK, nm1=7, msb=1, mode=1, nb=1) + cfg_src(1, 2, mode=0, dir=1, se=1, il=1, b=16) + ctl_src(8, START)
    src += f"""
    LDI  R5, 0xFD
    LDI  R2, 8
    LDI  R3, 0
    LDI  R7, {len(data)}
in:
    WAIT R2, R3, R3
    RCV  R1, 3, 0
    ST   [R5], R1
    DJNZ R7, in
    LDI  R5, 0xFD
    LDI  R7, {len(data)}
out:
    LD   R1, [R5]
    PUSH 1, R1, 0, 1
    DJNZ R7, out
""" + ctl_src(2, START) + "    HALT\n"
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=0x18, host_val=0)
    await load(dut, pads, asm(src))
    mon = Mon(dut, pads_only=True)
    await tick(dut, 150)
    for v in data:
        await clock_bits(dut, pads, mon, [v >> (7 - i) & 1 for i in range(8)], 1, 6, 6)
    await tick(dut, 200 + 16 * 11 * len(data))
    got, e = [], next(e for e in range(150, mon.e) if not mon.pad(e, 2))
    for _ in data:
        while mon.pad(e, 2):
            e += 1
        got.append(sum(mon.pad(e + 8 + 16 * (i + 1), 2) << i for i in range(8)))
        assert mon.pad(e + 8, 2) == 0 and mon.pad(e + 8 + 16 * 9, 2) == 1, "UART frame"
        e += 8 + 16 * 9
    assert got == data, f"{[hex(x) for x in got]}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_st_full_tx_queue(dut):
    """ST next to a full TX queue. 34 bytes go into the queue of a stopped UART channel, an ST of the same byte after each PUSH: the
    queue is full (34, section 2.1), nothing is dropped. Then 4 ST with the queue full, and 6,800 ST on almost every clock while the
    queue is refilled and sent. Every ST lands, no other address changes, the UART sends the 34 bytes in order."""
    import random
    old = [random.Random(68).randrange(256) for _ in range(256)]
    src = cfg_src(1, 2, mode=0, dir=1, se=1, il=1, b=16) + """
    LDI  R5, 0x10
    LDI  R1, 0x35
    LDI  R7, 34
    LDI  R3, 2
    LDI  R6, 0xBB
    IN   R6, R2, R3
in:
    PUSH 1, R1, 0, 1
    ST   [R5], R1
    DJNZ R1, n
n:
    DJNZ R7, in
    LDI  R4, 0x5C
""" + "    ST   [R5], R4\n" * 4 + ctl_src(2, START) + """
    LDI  R3, 2
    LDI  R4, 0xC3
    LDI  R6, 0xBB
    LDI  R7, 68
    IN   R6, R2, R3
s:
""" + "    ST   [R5], R4\n    ST   [R5], R7\n" * 50 + "    DJNZ R4, m\nm:\n    DJNZ R7, s\n    HALT\n"
    pads, mon = await st_boot(dut, src, old)
    ch = chan(dut, 1)
    await until_commit(dut, mon, IS_ST, n=38, settle=2)
    assert (sig(ch, "fc"), sig(ch, "lflag")) == (34, 0), "fixture: the queue is not full, or a PUSH was dropped"
    await until_commit(dut, mon, IS_HALT, timeout=20000)
    start = mon.commits(is_ch(3))[0]
    last = mon.commits(IS_ST)[-1]
    assert last - start > 33 * 160, f"fixture: the last ST at {last - start} after the start, the queue is empty long before"
    await tick(dut, 400)
    data = [0x35 - i for i in range(34)]
    want = list(old)
    for i, v in enumerate(data + [0x5C] * 4 + [v for p in range(68) for v in (0xC3 - p & 0xFF, 68 - p) * 50]):
        want[0x10 + i & 0xFF] = v
    got = dmem_now(dut)
    assert got == want, f"wrong at {[(hex(a), got[a], want[a]) for a in range(256) if got[a] != want[a]][:6]}"
    assert mon.rows[-1]["rf"][5] == 0x10 + 38 + 6800 & 0xFF, "address register"
    hits = sum(x["hit"] & 1 for x in mon.rows)
    assert hits >= 10, f"fixture: only {hits} ST in the clock of a queue read"
    e, sent = start, []
    for k in range(34):
        while mon.pad(e, 2):
            e += 1
        f = [mon.pad(e + 8 + 16 * i, 2) for i in range(10)]
        assert (f[0], f[9]) == (0, 1), f"UART frame {k}: {f}"
        sent.append(sum(b << i for i, b in enumerate(f[1:9])))
        e += 8 + 16 * 9
    assert sent == data, f"sent {sent}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_st_and_long_wait(dut):
    """ST directly before and after a WAIT that only its timeout ends (256 and 4,096 clocks, section 4). The ST before it lands at once.
    The two after it do nothing until the timeout is over, then both land, the second one stores its own address."""
    old = [0x11] * 0x50
    for to, t in ((1, 256), (2, 4096)):
        src = f"""
    LDI  R1, 0
    LDI  R2, 0
    LDI  R3, {to << 6}
    LDI  R4, 0x5A
    LDI  R5, 0x40
    LDI  R7, 0xB6
    ST   [R5], R7
    WAIT R1, R2, R3
    ST   [R5], R4
    ST   [R5], R5
    HALT
"""
        pads, mon = await st_boot(dut, src, old)
        w = (await until_commit(dut, mon, is_ch(4)))[0]
        while mon.e < w + t - 4:
            await tick(dut)
        m = dmem_now(dut)[0x3F:0x44]
        assert m == [0x11, 0xB6, 0x11, 0x11, 0x11], f"timeout {t}: memory during the WAIT {m}"
        assert mon.rows[-1]["rf"][5] == 0x41, f"timeout {t}: R5 during the WAIT"
        await until_commit(dut, mon, IS_HALT, timeout=200)
        c = mon.commits(IS_ST)
        assert len(c) == 3 and c[0] < w and c[1] >= w + t, f"timeout {t}: ST at {c}, WAIT at {w}"
        m = dmem_now(dut)[0x3F:0x44]
        assert m == [0x11, 0xB6, 0x5A, 0x42, 0x11], f"timeout {t}: memory {m}"
        assert mon.rows[-1]["rf"][5] == 0x43, f"timeout {t}: R5"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes
@cocotb.parametrize(ack_delay=[0, 60])
async def test_st_and_busy_link(dut, ack_delay):
    """ST all the time while a channel sends its received bytes to the host, with a fast and a slow host. The host gets every byte once
    and in order, every ST lands. 60 passes of 100 ST on almost every clock, the values change with each pass."""
    data = [(0x47 * i + 0x1D) & 0xFF for i in range(40)]
    src = cfg_src(1, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + link_ld(0x08, mask=0x02, rs=START) + """
    LDI  R5, 0
    LDI  R3, 2
    LDI  R4, 251
    LDI  R6, 0xBB
    LDI  R7, 60
    IN   R6, R2, R3
s:
""" + "    ST   [R5], R4\n    ST   [R5], R7\n" * 50 + "    DJNZ R4, m\nm:\n    DJNZ R7, s\n    HALT\n"
    pads, mon = await st_boot(dut, src, [0] * 256, host_oe=0x58)
    hl = PinHost(4, ack_delay=ack_delay)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=0))
    c = (await until_commit(dut, mon, is_ch(3)))[0]
    for v in data:
        await clock_bits(dut, pads, mon, [v >> (7 - i) & 1 for i in range(8)], 1, 3, 3)
    await until_commit(dut, mon, IS_HALT, timeout=30000)
    st = mon.commits(IS_ST)
    want = [0] * 256
    for i in range(6000):
        want[i & 0xFF] = (60 if i & 1 else 251) - i // 100
    assert len(st) == 6000, f"{len(st)} ST"
    got = dmem_now(dut)
    assert got == want, f"wrong at {[(hex(a), got[a], want[a]) for a in range(256) if got[a] != want[a]][:6]}"
    assert mon.rows[-1]["rf"][5] == 6000 & 0xFF, "address register"
    for _ in range(8000):
        if sum(len(m["bytes"]) for m in hl.taken()) >= len(data):
            break
        await tick(dut)
    assert b"".join(m["bytes"] for m in hl.taken()) == bytes(data), f"host got {[(m['status'], m['bytes'].hex()) for m in hl.msgs]}"
    assert all(m["status"] == "taken" and (m["ch"], m["loss"]) == (1, 0) for m in hl.msgs), "a message was lost or sent again"
    n = len([m for m in hl.msgs if c < m["at"] < st[-1]])
    assert n >= 3, f"fixture: only {n} messages while the ST run"
    hits = [sum(x["hit"] >> b & 1 for x in mon.rows) for b in (1, 2)]
    assert min(hits) >= 10, f"fixture: ST in the clock of a store write, read: {hits}"
    task.cancel()
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes
async def test_st_after_inw(dut):
    """ST directly after INW (docs/isa.md, IN and Interlock). It does nothing before the edge. After it, an ST that stores the shifted
    register, or uses it as the address, uses the new value: the new level on top of old[7:1]. An ST of other registers lands too."""
    old = [0x11 ^ a for a in range(256)]
    for level in (0, 1):
        new = level << 7 | 0x2D >> 1
        for rd in (1, 2, 3, 4, 7):
            for k in (3, 4, 25):
                for op, a, v, reg in (("ST   [R1], R0", 0x60, new, 1), ("ST   [R0], R7", new, 0xA7, 0), ("ST   [R1], R7", 0x60, 0xA7, 1)):
                    src = f"    LDI  R0, 0x2D\n    LDI  R1, 0x60\n    LDI  R2, 0xBB\n    LDI  R4, {rd}\n    LDI  R7, 0xA7\n    INW  R2, R0, R4\n    {op}\n    HALT\n"
                    pads, mon = await st_boot(dut, src, old)
                    set_uio(pads, SCK, 1 - level)
                    await tick(dut, 60 + k)
                    tag = f"{op} level={level} Rd={rd} k={k}"
                    assert not mon.commits(IS_ST) and dmem_now(dut) == old, f"{tag}: ST before the edge"
                    e = mon.e
                    set_uio(pads, SCK, level)
                    await until_commit(dut, mon, IS_HALT, settle=12)
                    c = mon.commits(IS_ST)
                    assert len(c) == 1 and c[0] > e, f"{tag}: ST at {c}, edge at {e}"
                    m = dmem_now(dut)
                    assert m == [v if q == a else old[q] for q in range(256)], f"{tag}: {[(hex(q), m[q]) for q in range(256) if m[q] != old[q]]}, want {v} at {a:#x}"
                    want = {0: new, 1: 0x60, 7: 0xA7}
                    want[reg] = a + 1
                    r = mon.rows[-1]["rf"]
                    assert all(r[q] == x for q, x in want.items()), f"{tag}: registers {r}, want {want}"
                    mon.stop()
                    pads.stop()


# ------------------------------------------------------------------ PUSH stall: WAIT timeout, word 511, OUTM stream (owner 2027-01-01)

async def pins_boot(dut, words, chs, dmem=()):
    """Reset, load dmem and the program words, SCK driven low. Monitor: pads only at gate level, else the TX queue
    probes of chs."""
    from chtb import Mon
    from test_rx import Pads, load, load_dmem_pads, reset
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=0x08, host_val=0)
    if dmem:
        await load_dmem_pads(dut, pads, list(dmem))
        pads.drive(host_oe=0x08, host_val=0)    # load_dmem_pads releases uio[1:0]
    await load(dut, pads, words)
    return pads, Mon(dut, None if GL else txq_probes(dut, chs), pads_only=GL)


@cocotb.test(timeout_time=1500, timeout_unit="sec")
async def test_push_wait_then_wait_timeout(dut):
    """2.1 PUSH stall: "The op after a PUSH that waited starts at the edge its entry enters ...: ... a 2-clock op (JC, RCV)
    or a WAIT takes that edge as the commit edge of its own timing"; "A pop at edge E on a full queue lets the entry of
    the stalled PUSH enter at E + 2 + j" (j = 0). Section 5, WAIT: "a timeout T ends the wait as a condition true at
    X = C + T (C = the WAIT commit edge)"; "a buffered timed op moves its pad at X + 3". Section 4: WAIT "Rd[7:6] timeout:
    ... 01 256"; types "110, 111: never true".
    ch3 (N = 1, one pop per SCK rise) holds 34 entries, the 35th PUSH waits; directly after it WAIT (both types 110,
    timeout 256), then PSET uo7 low. The program is at the PUSH within 400 clocks (isa.md: one op per 2 clocks, about 90
    ops). One SCK rise driven after e0 pops at E = e0 + 3 (section 5: S = e0 + 2, commit at S + 1), the entry enters at
    Y = E + 2 = C, so uo7 falls at Y + 256 + 3 and not before. Not streaming, and in a stream (isa.md Streaming: IN with
    Rd = 2 starts it). Gate-level safe (pads only). RTL also (fixture): the count is 34, 33, 33, 34 at E - 1 .. E + 2;
    the LDI before the PUSH and the PUSH commit 1 clock apart in the stream and 2 clocks apart without it (isa.md
    Streaming: "one op per clock"; "Without the start op, a run of non-timed ops is one op per 2 clocks")."""
    from test_rx import asm
    c, t = 3, 256
    for stream in (0, 1):
        tag = f"stream {stream}"
        src = (STREAM_SRC * stream + fill_src(c, QVALS[:34]) + ctl_src(1 << c, START)
               + f"    LDI  R1, {1 << c}\n    LDI  R2, 0\n    LDI  R3, {(1 << 6) | 0o66}\n    LDI  R5, 0x77\n    LDI  R6, 2\n"
               + f"    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n    WAIT R1, R2, R3\n    PSET R5, 0, R6\n    HALT\n")
        pads, mon = await pins_boot(dut, asm(src), [c])
        await tick(dut, 400)
        e0 = mon.e
        await rise_at(dut, pads, mon, e0, high=3)
        await tick(dut, t + 40)
        E = e0 + 3
        y = E + 2
        if not GL:
            cnt = [mon.rows[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
            assert cnt == [34, 33, 33, 34], f"{tag}: fixture: count at E - 1 .. E + 2 {cnt}: the PUSH did not wait for the pop at E"
            gap = mon.commits(push_l(c))[34] - mon.commits(lambda w: w == 0x0400 | QVALS[34])[0]
            assert gap == (1 if stream else 2), f"{tag}: fixture: the LDI before the PUSH and the PUSH commit {gap} clocks apart, want {1 if stream else 2}"
        falls = [e for e in range(1, mon.e + 1) if mon.pad(e, 7) == 0 and mon.pad(e - 1, 7) == 1]
        assert falls == [y + t + 3], f"{tag}: uo7 falls at {falls}, want Y + 256 + 3 = {y + t + 3} (Y = {y}, the edge the entry enters)"
        if not GL:
            txq_clean(mon, [c], tag)
        mon.stop()
        pads.stop()


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_push_wait_word_511(dut):
    """2.1 PUSH stall: "A PUSH that waits at word 511: the core halts (halt after word 511), the PUSH stays in the stage
    and its entry enters as usual"; "A pop at edge E on a full queue lets the entry of the stalled PUSH enter at
    E + 2 + j" (j = 0: one channel). isa.md: "After word 511 the core halts, as if a HALT stood there".
    ch0 UART (B = 32, N = 8, SE = 1: one pop per 320 clocks, section 5 Period TX) is started empty. 35 PUSHes: the first
    is popped at once (section 2, TX details: "a push starts a frame at once"), 34 fill the queue, all within 35 x 4
    clocks (isa.md: one op per 2 clocks). Then JMP 511, and word 511 is the 36th PUSH: the queue is full, it waits.
    All 36 units come out on uo0, whole and in push order. Gate-level safe (pads only).
    RTL also: the count is 34 in the clock after the commit of the PUSH at word 511 (fixture); at the next pop E the
    count is 34, 33, 33, 34 at E - 1 .. E + 2; word 0 does not run again (one CFGA, 36 PUSHes); no op at all commits
    after the PUSH at word 511; L stays 0."""
    from test_rx import asm
    c, bt = 0, 32
    vals = [0x5D] + QVALS
    head = asm(cfg_src(c, 0, b=bt, nm1=7, mode=0, dir=1, se=1, il=1) + ctl_src(1 << c, START)
               + "".join(push_src(c, v, 1) for v in vals[:35]) + f"    LDI  R4, {vals[35]}\n    JMP  511\n")
    words = head + [0x4000] * (511 - len(head)) + asm(f"    PUSH {c}, R4, 0, 1\n")
    assert len(words) == 512 and push_l(c)(words[511]), "fixture: word 511 is not the PUSH"
    pads, mon = await pins_boot(dut, words, [c])
    await tick(dut, 10 * bt * 38 + 300)         # 36 units of 320 clocks, plus the program; fixed wait (no internal handle)
    mon.stop()
    pads.stop()
    got = uart_frames(mon, 0, bt, 8)
    assert got == vals, f"units on uo0 {[hex(x) for x in got]}, want the 36 pushed in order, the one of word 511 last"
    if not GL:
        r, pc = mon.rows, mon.commits(push_l(c))
        assert (len(pc), len(mon.commits(is_ch(0)))) == (36, 1), \
            f"{len(pc)} PUSH commits, {len(mon.commits(is_ch(0)))} CFGA commits, want 36 and 1: the core did not halt after word 511"
        p = pc[35]
        late = mon.commits(lambda w: True, after=p)
        assert not late, f"ops commit at {late[:8]} after the PUSH at word 511 (commit {p}): the core did not halt"
        assert r[p][f"fc{c}"] == 34, f"fixture: count {r[p][f'fc{c}']} in the clock after the commit of the PUSH at word 511: it did not wait"
        E = next(e for e in range(p + 1, len(r)) if r[e][f"fc{c}"] != 34)
        cnt = [r[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
        assert cnt == [34, 33, 33, 34], f"count at E - 1 .. E + 2 {cnt} (E = {E}, the first pop after the PUSH): the entry must enter at E + 2"
        txq_clean(mon, [c], "word 511")


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_push_wait_outm_stream(dut):
    """2.1 PUSH stall: "A waiting PUSH does not stop a stream"; "A PUSH that waits inside a timed hold: the next timed op
    starts at the edge the entry enters, or at its normal time if that is later"; "A pop at edge E on a full queue lets
    the entry of the stalled PUSH enter at E + 2 + j" (j = 0).
    isa.md OUT: "M ... Issue drives ~Rs[0] ...; after Rd >> 1 clocks those pins XOR"; "then Rs <- {0, Rs[7:1]}. Wait Rd
    clocks"; "LD into Rs also arms an OUTM stream. After 8 OUTMs of that Rs, leftover hold loads dmem[dptr] into Rs";
    Duration: "After hold hits 0 the pin keeps its level".
    LD R0, then 24 OUTMs on uo7 (3 bytes of dmem, LSB first). ch3 (N = 1, one pop per SCK rise) holds 34 entries. One
    PUSH to ch3 stands after OUTM number `at`: after the 8th (the refill is in that hold) or after the 11th. It waits.
    T1 = the first fall of uo7 (byte 1 has bit 0 = 1, uo7 is high from reset). OUTM k starts at T1 + (k - 1) x Rd for
    k <= at. uo7 keeps the level of OUTM `at` until the SCK rise driven after e0 (500 clocks after the start: isa.md,
    one op per 2 clocks, about 85 ops, then at most 11 x 10 clocks) pops at E = e0 + 3 (section 5). OUTM at + 1 starts
    at E + 2, each later one Rd after the one before. Every row of uo7 from T1 to the end of the 24th OUTM is checked.
    Rd = 4 and 10 (even: "after Rd >> 1 clocks" has one reading). Fixture: E + 2 is later than the normal time of OUTM
    at + 1: Rd plus the cost of one hidden non-timed op (isa.md Fetch; the larger of the streamed and the not streamed
    value: Rd = 4: 2, Rd = 10: 0). Gate-level safe (pads only). RTL also (fixture): count 34, 33, 33, 34 at E - 1 .. E + 2."""
    from test_rx import asm
    c, n = 3, 24
    data = [0xD3, 0x4A, 0x96, 0x33]
    bits = [data[k // 8] >> (k % 8) & 1 for k in range(n)]
    for rd, cost in ((4, 2), (10, 0)):
        for at in (8, 11):
            tag = f"Rd={rd} PUSH after OUTM {at}"
            src = (fill_src(c, QVALS[:34]) + ctl_src(1 << c, START)
                   + f"    LDI  R2, 0x77\n    LDI  R5, {rd}\n    LDI  R6, 0\n    LDI  R4, {QVALS[34]}\n    LD   R0, [R6]\n"
                   + "".join("    OUTM R2, R0, R5\n" + (f"    PUSH {c}, R4, 0, 1\n" if k == at else "") for k in range(1, n + 1))
                   + "    HALT\n")
            pads, mon = await pins_boot(dut, asm(src), [c], dmem=data)
            await tick(dut, 500)
            e0 = mon.e
            await rise_at(dut, pads, mon, e0, high=3)
            await tick(dut, (n - at) * rd + 40)
            E = e0 + 3
            t1 = next((e for e in range(1, mon.e + 1) if mon.pad(e, 7) == 0), None)
            assert t1 is not None, f"{tag}: fixture: uo7 never fell (no OUTM)"
            starts = [t1 + k * rd for k in range(at)] + [E + 2 + k * rd for k in range(n - at)]
            assert starts[at - 1] + rd + cost < E + 2, \
                f"{tag}: fixture: the entry enters at {E + 2}, not after the normal time {starts[at - 1] + rd + cost} of OUTM {at + 1}"
            if not GL:
                cnt = [mon.rows[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
                assert cnt == [34, 33, 33, 34], f"{tag}: fixture: count at E - 1 .. E + 2 {cnt}: the PUSH did not wait for the pop at E"
            want = expect_wave([x for s, b in zip(starts, bits) for x in ((s, 1 - b), (s + rd // 2, b))])
            check_wave(mon, 7, want, t1, starts[-1] + rd, tag)
            if not GL:
                txq_clean(mon, [c], tag)
            mon.stop()
            pads.stop()


FS_OPS = (MARK, 0x013C, 0x02C3)             # LDI R7, 0x5A; LDI R1, 0x3C; LDI R2, 0xC3


@cocotb.test(timeout_time=1500, timeout_unit="sec")
async def test_push_wait_fetch_stream(dut):
    """2.1 PUSH stall: "The op after a PUSH that waited starts at the edge its entry enters ...: a 1-clock op commits at
    that edge"; "A waiting PUSH does not stop a stream: not the fetch stream (isa.md, Streaming; after the wait the ops
    commit one per clock again)"; "A pop at edge E on a full queue lets the entry of the stalled PUSH enter at E + 2 + j"
    (j = 0: one channel). isa.md Streaming: "Start: a timed op with Rd=2 (IN or PSET) followed by non-timed ops"; LDI and
    CH ops keep it; "A timed op in a stream starts in its own slot: its pad changes at the edge at which a non-timed op
    in that place would commit".
    The program streams from an IN with Rd = 2. ch3 (N = 1, one pop per SCK rise) holds 34 entries, the 35th PUSH waits,
    then three LDIs and PSET uo7 low with Rd = 1. The program is at the PUSH within 400 clocks (about 90 ops). One SCK
    rise driven after e0 pops at E = e0 + 3 (section 5: S = e0 + 2, commit at S + 1); the entry enters at Y = E + 2.
    Pins (gate-level safe): uo7 falls at Y + 3, the slot after the three LDIs, and only there.
    RTL also: the three LDIs commit at Y, Y + 1, Y + 2. Fixtures: LDI + PUSH of the fill take 2 clocks (the stream runs);
    the count is 34, 33, 33, 34 at E - 1 .. E + 2."""
    from test_rx import asm
    c = 3
    src = (STREAM_SRC + fill_src(c, QVALS[:34]) + ctl_src(1 << c, START)
           + f"    LDI  R5, 0x77\n    LDI  R6, 1\n    LDI  R4, {QVALS[34]}\n    PUSH {c}, R4, 0, 1\n"
           + MARK_SRC + "    LDI  R1, 0x3C\n    LDI  R2, 0xC3\n    PSET R5, 0, R6\n    HALT\n")
    pads, mon = await pins_boot(dut, asm(src), [c])
    await tick(dut, 400)
    e0 = mon.e
    await rise_at(dut, pads, mon, e0, high=3)
    await tick(dut, 30)
    E, r = e0 + 3, mon.rows
    y = E + 2
    if not GL:
        pc = mon.commits(push_l(c))
        assert len(pc) == 35 and pc[33] - pc[32] == 2, f"fixture: {len(pc)} PUSHes; LDI + PUSH not 2 clocks apart (not in a stream)"
        cnt = [r[e][f"fc{c}"] for e in (E - 1, E, E + 1, E + 2)]
        assert cnt == [34, 33, 33, 34], f"fixture: count at E - 1 .. E + 2 {cnt}: the entry must enter at E + 2"
        got = [mon.commits(lambda w, x=x: w == x) for x in FS_OPS]
        assert got == [[y], [y + 1], [y + 2]], f"the three LDIs after the PUSH commit at {got}, want Y, Y + 1, Y + 2 (Y = {y}, the edge the entry enters)"
        txq_clean(mon, [c], "fetch stream")
    falls = [e for e in range(1, mon.e + 1) if mon.pad(e, 7) == 0 and mon.pad(e - 1, 7) == 1]
    assert falls == [y + 3], f"uo7 falls at {falls}, want Y + 3 = {y + 3} (Y = {y}, the edge the entry enters)"
    mon.stop()
    pads.stop()
