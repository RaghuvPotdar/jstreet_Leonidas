# SPDX-License-Identifier: Apache-2.0
"""Channel tests (docs/channels.md section 9: Channel, Store, Ops, Pads).

Each check names the spec edge it tests. Expected edges and values come from
docs/channels.md section 5, derived from the input drive edges, not from the RTL.
"""

import os

import cocotb

from chtb import (CLR, FLUSH, START, STOP, boot, cfg_src, chan, ctl_src, is_ch, set_uio, sig,
                  store_entry, tick, until_commit)

CS, SCK, MOSI, MISO = 10, 11, 12, 13  # uio2..uio5

GL = os.environ.get("GATES") == "yes"  # same convention as test_rx.py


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
            "slot0": lambda: int(h.f.value) & 0xFFFF_FFFF, "lflag": lambda: sig(h, "lflag")}


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rx_clock_units(dut):
    """Every MODE, N = 1, 7, 8, 9, 16, 31, 32, MSB and LSB first.

    Section 5: an edge seen at S is counted in (S, S+1); the unit is done at X = S + 1
    (slot 0, uv, pv). Section 3: no contention, so the queue write is at X + 1."""
    c = 3
    for mode in (1, 2, 3):
        for n in (1, 7, 8, 9, 16, 31, 32):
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
                data, meta = store_entry(dut, c, 0)
                assert data == want and meta == n - 1, f"{tag}: entry {data:#x}/{meta:#x} want {want:#x}/{n - 1:#x}"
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
    A PUSH that commits at P shows at P + 2. Empty FIFO: IL. Activation keeps bit 0
    (0x5D: bit 0 = 1, bit 1 = 0): pad 1 at A + 1 and A + 2; the first MODE edge at S puts
    bit 1 on the pad at S + 2."""
    c, il = 2, 0
    src = (cfg_src(c, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=0, mode=2, dir=1, il=il, pd=1)
           + ctl_src(1 << c, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + push_src(c, 0x5D, 1)
           + "    LDI  R5, 40\nd2:\n    DJNZ R5, d2\n" + push_src(c, 0x22, 1) + "    HALT\n")
    pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x0C, host_val=1 << (CS - 8))
    await tick(dut, 300)
    p = mon.commits(is_ch(2))
    assert len(p) == 2, f"PUSH commits {p}"
    start = mon.commits(is_ch(3))[0]
    # Owned from start + 1 (PD, gate inactive); value IL until the first push.
    assert mon.oe(start, MISO) == 0 and mon.oe(start + 1, MISO) == 1, "PD ownership not at C + 1"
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
    a PUSH into idle at P puts the start bit on the pad at P + 2.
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
    a = mon.commits(is_ch(3))[0]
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
    a = mon.commits(is_ch(3))[0]
    p = mon.commits(is_ch(2))[-1]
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
    """Period RX with SE (section 2, 5). With no relocks this equals SMP: the done edge of a
    unit is X = E + half + B*N, E = S of the start edge. B = 2, 3, 8, 255, 0 (256)."""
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
        x = e0 + 2 + half + bb * 8
        assert mon.rises("pv") == [x], f"B={bb}: done at {mon.rises('pv')}, want E + half + B*N = {x}"
        assert mon.rows[x]["slot0"] == byte, f"B={bb}: unit {mon.rows[x]['slot0']:#x} want {byte:#x}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_relock(dut):
    """Relock (section 2): N = 32, B = 16, sender 2% fast and 2% slow. With an edge at least
    every 4 bits the rule |df/f|*M*B + 1 < B/2 holds, so every bit is right. The same frame
    without relock (no edges after the start) would drift 0.02*33*16 = 10.6 > 8 clocks."""
    c, pin, b = 6, 12, 16
    word = 0x6B2D_95A3  # an edge within every 4 bits
    for err in (0.02, -0.02):
        src = cfg_src(c, pin, b=b, nm1=31, msb=0, mode=0, se=1, il=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=0x10)
        dut._mon = mon
        await until_commit(dut, mon, is_ch(3))
        await uart_send(dut, pads, pin, [0] + send_order(word, 32, 0) + [1, 1], b * (1 - err))
        await tick(dut, 10)
        got = [mon.rows[x]["slot0"] for x in mon.rises("pv")]
        assert got == [word], f"err={err}: units {[hex(g) for g in got]} want {word:#x}"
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
async def test_rx_gate_partial(dut):
    """Gate (section 2, 5). CS rise with 0 < k < N writes a partial unit at X = S + 1:
    MSB first holds [k-1:0], LSB first [N-1:N-k]; meta P = 1, bits-1 = k-1.
    A SCK edge in the same clock as the CS rise is not counted.
    CTL stop mid-unit drops the partial unit and does not write it."""
    c = 5
    for msb, k, same_clock in ((1, 5, False), (0, 3, False), (1, 6, True)):
        src = cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=msb, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
        pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x1C, host_val=1 << (CS - 8))
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        bits = pattern(k, msb + k)
        await clock_bits(dut, pads, mon, bits, 1, 2, 2)
        if same_clock:
            # SCK low first, then SCK 0 -> 1 and CS 0 -> 1 in one drive: the rise is in the
            # gate-change clock, so it is not counted (k stays 6, meta 0x25, not 0x26).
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
        want = unit_value(bits, 1) if msb else sum(b << (8 - k + j) for j, b in enumerate(bits))
        tag = f"msb={msb} k={k} same_clock={same_clock}"
        assert mon.rises("pv") == [x], f"{tag}: partial at {mon.rises('pv')}, want X = S + 1 = {x}"
        assert mon.rows[x]["slot0"] == want, f"{tag}: partial {mon.rows[x]['slot0']:#x} want {want:#x}"
        data, meta = store_entry(dut, c, 0)
        assert (data, meta) == (want, 0x20 | (k - 1)), f"{tag}: entry {data:#x}/{meta:#x} want {want:#x}/{0x20 | (k - 1):#x}"
        # Gate on again: a new unit starts at k = 0.
        set_uio(pads, CS, 0)
        await tick(dut, 3)
        bits2 = pattern(8, 77)
        e0 = await clock_bits(dut, pads, mon, bits2, 1, 2, 2)
        await tick(dut, 4)
        assert mon.rises("pv")[-1] == e0[-1] + 3 and mon.rows[e0[-1] + 3]["slot0"] == unit_value(bits2, msb), \
            f"{tag}: unit after the gate came back is wrong"
        mon.stop()
        pads.stop()

    # CTL stop mid-unit: no write.
    src = (cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START)
           + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + ctl_src(1 << c, STOP) + "    HALT\n")
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    await clock_bits(dut, pads, mon, pattern(4, 9), 1, 2, 2)
    await tick(dut, 2)
    assert mon.rows[mon.e]["k"] == 4, "fixture: 4 bits not in before the stop"
    await until_commit(dut, mon, is_ch(3), n=2)
    stop = mon.commits(is_ch(3))[1]
    assert mon.rows[stop]["k"] == 0 and not mon.rises("pv"), "CTL stop wrote the partial unit"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_fifo_full_flush(dut):
    """TX FIFO depth 4 (section 2): the 5th PUSH is dropped and sets L at its commit edge.
    CTL flush empties the FIFO at its commit edge. CTL clear clears L."""
    c = 6
    src = cfg_src(c, 2, mode=0, dir=1, il=1)
    for i in range(5):
        src += push_src(c, 0x11 * (i + 1), 1)
    src += ctl_src(1 << c, FLUSH) + ctl_src(1 << c, CLR) + "    HALT\n"
    pads, mon = await boot(dut, src, tx_probes(dut, c))
    await until_commit(dut, mon, is_ch(3), n=2)
    p = mon.commits(is_ch(2))
    ctl = mon.commits(is_ch(3))
    assert [mon.rows[e]["fc"] for e in p] == [1, 2, 3, 4, 4], f"FIFO counts at the PUSH edges {[mon.rows[e]['fc'] for e in p]}"
    assert mon.rises("lflag") == [p[4]], f"L at {mon.rises('lflag')}, want the 5th PUSH edge {p[4]}"
    f = int(chan(dut, c).f.value)
    assert [(f >> (32 * i)) & 0xFF for i in range(4)] == [0x11, 0x22, 0x33, 0x44], "FIFO entries"
    assert mon.rows[ctl[0] - 1]["fc"] == 4 and mon.rows[ctl[0]]["fc"] == 0, "flush not at the CTL edge"
    assert mon.rows[ctl[1] - 1]["lflag"] == 1 and mon.rows[ctl[1]]["lflag"] == 0, "CTL clear did not clear L"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_rcv_push_bytes(dut):
    """RCV every byte index of slot 0 (and uv <- 0); PUSH every byte index of the staging
    register; l = 1 pushes and clears the staging register."""
    c_rx, c_tx = 2, 7
    word = 0xC3A5_5A3C
    src = (cfg_src(c_rx, MOSI, cpin=SCK, nm1=31, msb=1, mode=1) + cfg_src(c_tx, 3, mode=0, dir=1)
           + ctl_src(1 << c_rx, START) + """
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
    await clock_bits(dut, pads, mon, [(word >> (31 - j)) & 1 for j in range(32)], 1, 2, 2)
    await until_commit(dut, mon, is_ch(2), n=5)
    dp = dut.DUT.datapath
    regs = [int(dp.regs.mem[i].value) for i in (4, 5, 6, 7)]
    assert regs == [0x3C, 0x5A, 0xA5, 0xC3], f"RCV bytes {[hex(r) for r in regs]}"
    rcv = mon.commits(is_ch(5))
    assert mon.rows[rcv[0]]["uv"] == 0 and mon.rows[rcv[0] - 1]["uv"] == 1, "RCV did not clear uv at its edge"
    f = int(chan(dut, c_tx).f.value)
    assert f & 0xFFFF_FFFF == 0x9E6C_17D2, f"PUSH entry {f & 0xFFFF_FFFF:#x}"
    assert (f >> 32) & 0xFFFF_FFFF == 0x81, f"staging not cleared after l=1: {(f >> 32) & 0xFFFF_FFFF:#x}"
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
    assert mon.rows[mon.commits(is_ch(4))[0] - 1]["k"] == 3, "fixture: E was true at the WAIT commit"
    e0 = await clock_bits(dut, pads, mon, bits[3:], 1, 2, 2)
    x = e0[-1] + 3 + 1
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, _ = wake_edges(mon)
    assert l1 == [x + 2] and l2 == [x + 5], f"E: ops at {l1} {l2}, want {x + 2} {x + 5}"
    mon.stop()
    pads.stop()

    # TX D (FIFO not full): full at the commit. Activation only peeks (D1), so CS low does
    # not make room; the first SCK rise commits (pops) the head at S + 1 = X.
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, mode=1, dir=1, il=1)
    pre_t = tx + "".join(push_src(2, 0x30 + i, 1) for i in range(4)) + ctl_src(4, START)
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

    # Already true at the commit: no stall (TX D with an empty FIFO), WTO <- 0.
    pads, mon = await boot(dut, wait_src(tx + ctl_src(4, START), 0x04, 0x00, 0o00), tx_probes(dut, 2))
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, w = wake_edges(mon)
    assert l1 == [w[0] + 2], f"no-stall WAIT: next op at {l1}, want C + 2 = {w[0] + 2}"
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
    """JC (section 4): all 32 indices. Jumps if the bit is 0. 0..22 slot-0 bits, 23 D, 24 E,
    25 A, 26 F, 27 RB, 28 L, 29 UR, 30 WTO, 31 constant 0. The states make each swap of
    neighbour indices visible: ch3 RX NB = 1, gate active, k = 3 after two 23-bit units
    (D = 1, E = 0, A = 1, F = 0, L = 1, UR = 0); ch4 TX never started with one entry
    (D = 1, E = 0, A = 0, F = 1, RB = 0); ch5 TX period running empty (E = 1, UR = 1);
    WTO = 1 after a timeout (so 30 differs from A of ch4)."""
    v1, v2, w4 = 0x2A5A5A, 0x5C369B, 0x3A5C69
    sweep = ([(3, i) for i in range(32)] + [(4, i) for i in range(32)]
             + [(5, i) for i in (23, 24, 25, 26, 27, 28, 29)])
    src = (cfg_src(3, MOSI, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=22, msb=1, mode=1, nb=1)
           + cfg_src(4, MISO, cpin=SCK, mode=1, dir=1, il=1) + push_src(4, w4, 3)
           + cfg_src(5, 2, b=2, mode=0, dir=1)
           + ctl_src(0x28, START) + "    LDI  R1, 0\n    LDI  R3, 0x86\n    WAIT R1, R1, R3\n")
    for c, i in sweep:
        src += f"    LDI  R5, {(c << 5) | i}\n    JC   R5, t{c}_{i}\n    LDI  R6, {i}\nt{c}_{i}:\n"
    src += "    HALT\n"
    pads, mon = await boot(dut, src, addr_probe(dut), host_oe=0x1C, host_val=0)
    await until_commit(dut, mon, is_ch(4))
    for v in (v1, v2):
        await clock_bits(dut, pads, mon, [(v >> (22 - j)) & 1 for j in range(23)], 1, 2, 2)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)      # k = 3, gate still active
    await until_commit(dut, mon, lambda w: w == 0x4000, timeout=8000)
    wto = 1
    bits = {3: {**{i: (v2 >> i) & 1 for i in range(23)},
                23: 1, 24: 0, 25: 1, 26: 0, 27: 0, 28: 1, 29: 0, 30: wto, 31: 0},
            4: {**{i: (w4 >> i) & 1 for i in range(23)},
                23: 1, 24: 0, 25: 0, 26: 1, 27: 0, 28: 0, 29: 0, 30: wto, 31: 0},
            5: {23: 1, 24: 1, 25: 1, 26: 0, 27: 0, 28: 0, 29: 1}}
    # Each swap the spec names must change the result.
    for c, x, y in ((3, 23, 24), (3, 24, 25), (4, 26, 27), (4, 30, 25), (3, 28, 29)):
        assert bits[c][x] != bits[c][y], f"fixture: swap {x}<->{y} not visible on ch{c}"
    jcs = [r["cmt"] for r in mon.rows if r["cmt"] is not None and r["cmt"] >> 12 == 6]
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
    flops after edge Y - 1. A channel event at edge X is visible iff X <= Y - 1. An op that
    commits just before the JC is visible."""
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
        ys = mon.commits(lambda w: w >> 8 == 0x6B)        # JC R5, p
        y_last = ys[-1]
        assert y_last - 1 >= x, f"off={off}: JC at {y_last} fell through but X = {x} > Y - 1"
        assert all(y - 1 < x for y in ys[:-1]), f"off={off}: a JC at Y with Y - 1 >= X = {x} jumped: {ys}"
        seen_eq |= y_last - 1 == x
        seen_miss |= len(ys) > 1 and ys[-2] == x
        mon.stop()
        pads.stop()
    assert seen_eq and seen_miss, f"boundary not hit: X = Y - 1 {seen_eq}, X = Y {seen_miss}"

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
        j = [k for k, (_, _, w) in enumerate(rows) if w >> 12 == 6][0]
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


LINK = (0x00FF, 15, 6)  # data uo0..uo7 (n = 8), strobe uio7, toggle uio6


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_store_eight_and_read(dut):
    """Section 3/5: 8 channels done at X and a host read in the same clock: the read at X + 1,
    then ch0..ch7 at X + 2 .. X + 9 (priority read > ch0 > ... > ch7)."""
    from chtb import READ, Link, hlnk_src
    src = hlnk_src(*LINK)
    for c in range(8):
        src += cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1)
    src += ctl_src(0xFF, START) + "    HALT\n"
    probes = {**store_probe(dut), "pv0": lambda: sig(chan(dut, 0), "pv")}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    link = Link(dut, pads, mon, *LINK)
    await until_commit(dut, mon, is_ch(3))
    u1, u2 = pattern(8, 21), pattern(8, 22)
    await clock_bits(dut, pads, mon, u1, 1, 2, 2)
    await tick(dut, 20)
    await clock_bits(dut, pads, mon, u2[:7], 1, 2, 2)
    set_uio(pads, SCK, 0)
    await tick(dut, 2)
    set_uio(pads, MOSI, u2[7])
    e0t = link.toggle((READ << 6) | 0)
    await tick(dut, 1)
    set_uio(pads, SCK, 1)
    x = mon.e + 3
    assert e0t == x - 4, "fixture: READ toggle not aligned"
    await tick(dut, 16)
    assert mon.rises("pv0")[-1] == x, "fixture: X"
    rd = [e + 1 for e in range(x - 2, x + 12) if mon.rows[e]["rd"] is not None]
    wr = [(e + 1, mon.rows[e]["wr"]) for e in range(x - 2, x + 12) if mon.rows[e]["wr"] is not None]
    assert rd == [x + 1], f"host read at {rd}, want X + 1 = {x + 1}"
    assert wr == [(x + 2 + c, (c << 5) | 1) for c in range(8)], f"writes {wr}, want ch0..ch7 at X+2..X+9"
    # The reply is entry 0 of ch0 (the first unit): data pads at S + 4, strobe at S + 5.
    s_ = e0t + 3
    assert link.data(s_ + 4) == unit_value(u1, 1) and link.strobe(s_ + 5) != link.strobe(s_ + 4), \
        f"READ reply {link.data(s_ + 4):#x} at S + 4, want {unit_value(u1, 1):#x}"
    mon.stop()
    pads.stop()


def arb_model(done_edges, nch, t_end):
    """Section 3 rules, independent of the RTL: grant the lowest pv each clock; a unit done
    while pv is still set (and not written at that edge) is dropped and sets L and Lnext;
    the next accepted unit carries meta L."""
    pv, lnext, ml, lf = [0] * nch, [0] * nch, [0] * nch, [0] * nch
    writes, ptr = [], [0] * nch
    for t in range(min(done_edges), t_end):
        g = next((c for c in range(nch) if pv[c]), None)
        if g is not None:
            writes.append((t, (g << 5) | ptr[g], ml[g]))
            ptr[g] += 1
            pv[g] = 0
        if t in done_edges:
            for c in range(nch):
                if pv[c]:
                    lf[c] = lnext[c] = 1
                else:
                    pv[c], ml[c], lnext[c] = 1, lnext[c], 0
    return writes, lf


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_store_short_units(dut):
    """Units shorter than NCH + 1 = 9 clocks on all channels: loss, flagged by L; the next
    accepted entry has meta L = 1. N = 1 on every SCK rise, period 4 clocks. Write edges,
    addresses and meta L match an independent model of the section 3 rules."""
    src = ""
    for c in range(8):
        src += cfg_src(c, MOSI, cpin=SCK, nm1=0, mode=1)
    src += ctl_src(0xFF, START) + "    HALT\n"
    probes = {**store_probe(dut), **{f"l{c}": (lambda h: lambda: sig(h, "lflag"))(chan(dut, c)) for c in range(8)}}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3))
    bits = pattern(10, 31)
    e0 = await clock_bits(dut, pads, mon, bits, 1, 2, 2)
    await tick(dut, 40)
    done = {e + 3 for e in e0}
    writes, lf = arb_model(done, 8, mon.e - 2)
    got = [(e + 1, mon.rows[e]["wr"]) for e in range(len(mon.rows)) if mon.rows[e]["wr"] is not None]
    assert got == [(t, a) for t, a, _ in writes], f"write edges/addresses {got[:12]}..., model {writes[:12]}..."
    for t, a, l in writes:
        _, meta = store_entry(dut, a >> 5, a & 31)
        assert (meta >> 6) & 1 == l, f"entry {a:#x}: meta L {(meta >> 6) & 1}, model {l}"
    assert [mon.rows[-1][f"l{c}"] for c in range(8)] == lf, f"L flags {[mon.rows[-1][f'l{c}'] for c in range(8)]}, model {lf}"
    assert lf[0] == 0 and lf[7] == 1, "fixture: no loss on ch7 or loss on ch0"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_store_queue_full(dut):
    """32 entries per channel (256 / 8). The 33rd unit is dropped (L, Lnext). After one host
    READ, the next unit is written with meta L = 1. RX CHSTAT [7] is the meta L of the head
    entry (D2): 0 while entries 0..31 are the head, 1 when the entry after the loss is the
    head. A read does not clear it. The channel L stays for JC 28."""
    from chtb import CHSTAT, READ, Link, hlnk_src
    c = 2
    src = hlnk_src(*LINK) + cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, {**store_probe(dut), **rx_probes(dut, c)}, host_oe=0x18, host_val=0)
    link = Link(dut, pads, mon, *LINK)
    await until_commit(dut, mon, is_ch(3))
    units = [pattern(8, 100 + u) for u in range(33)]
    for u in units:
        await clock_bits(dut, pads, mon, u, 1, 2, 2)
    await tick(dut, 6)
    wr = [mon.rows[e]["wr"] for e in range(len(mon.rows)) if mon.rows[e]["wr"] is not None]
    assert wr == [(c << 5) | i for i in range(32)], f"{len(wr)} writes; want 32"
    assert mon.rises("lflag") == [mon.rises("pv")[-1] + 1], "33rd unit not dropped at X + 1"
    v, _ = await link.reply(1, cmd=(CHSTAT << 6) | c)
    assert v == 0x20 | 7, f"CHSTAT {v:#x}: head entry 0 has meta L = 0 (the loss is after entry 31)"
    assert mon.rows[-1]["lflag"] == 1, "channel L not kept for JC 28"
    v, _ = await link.reply(1, cmd=(READ << 6) | c)
    assert v == unit_value(units[0], 1), f"READ {v:#x} want the first unit"
    await clock_bits(dut, pads, mon, pattern(8, 200), 1, 2, 2)
    await tick(dut, 6)
    data, meta = store_entry(dut, c, 0)
    assert data == unit_value(pattern(8, 200), 1) and meta == 0x40 | 7, f"entry after loss {data:#x}/{meta:#x}: want meta L=1"
    for u in range(1, 32):
        v, _ = await link.reply(1, cmd=(READ << 6) | c)
        assert v == unit_value(units[u], 1), f"READ {u}: {v:#x}"
    for _ in range(2):  # the entry after the loss is the head now; CHSTAT does not clear it
        v, _ = await link.reply(1, cmd=(CHSTAT << 6) | c)
        assert v == 0x80 | 0x20 | 7, f"CHSTAT {v:#x}: want meta L = 1 of the head, head valid, bits-1 = 7"
    v, _ = await link.reply(1, cmd=(READ << 6) | c)
    assert v == unit_value(pattern(8, 200), 1), f"READ after the loss {v:#x}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ pads

DELAY = "    LDI  R6, 12\n{l}:\n    DJNZ R6, {l}\n"


def ctl_marks(mon):
    return mon.commits(is_ch(3))


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_priority_channels(dut):
    """Section 7: ch0 > ... > ch7 > core, on a uo pin and on a uio pin. A pad changes at C + 1
    after the CTL commit C. Core writes to an owned pad show again on release."""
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
async def test_pad_priority_link_hcfg(dut):
    """Section 7: old HCFG > link > ch0. HLNK and HCFG commits change pads at C + 1."""
    from chtb import hlnk_src
    for pin, other in ((2, 4), (12, 13)):
        src = (cfg_src(0, pin, b=2, mode=0, dir=1, il=1) + ctl_src(0x01, START) + DELAY.format(l="a")
               + hlnk_src(1 << pin, 5, 6) + DELAY.format(l="b")      # link data 0 wins over ch0 (1)
               + hlnk_src(1 << pin, 5, 6, en=0) + DELAY.format(l="c")  # link off: ch0 again
               + hlnk_src(1 << other, pin, 6) + DELAY.format(l="d")    # link strobe on pin: baseline 1
               + f"    LDI  R1, {(1 << pin) & 0xFF}\n    LDI  R2, {(1 << pin) >> 8}\n    LDI  R3, 0x37\n    HCFG R1, R2, R3\n"
               + DELAY.format(l="e")
               + "    LDI  R1, 0\n    LDI  R2, 0\n    HCFG R1, R2, R3\n" + DELAY.format(l="f") + "    HALT\n")
        pads, mon = await boot(dut, src)
        await until_commit(dut, mon, lambda w: w == 0x4000, settle=2)
        hl = mon.commits(is_ch(6))
        hc = mon.commits(lambda w: w >> 12 == 0xB)
        steps = [(hl[0], 1, 0, "link over ch0"), (hl[1], 0, 1, "link off"), (hl[2], 1, 1, "link strobe baseline"),
                 (hc[0], 1, 0, "HCFG over link"), (hc[1], 0, 1, "HCFG off: link strobe")]
        for c, old, new, tag in steps:
            assert (mon.pad(c, pin), mon.pad(c + 1, pin)) == (old, new), \
                f"pin {pin} {tag}: C={c}: pad {mon.pad(c, pin)}->{mon.pad(c + 1, pin)}, want {old}->{new}"
            assert mon.oe(c + 1, pin) == 1, f"pin {pin} {tag}: not driven"
        mon.stop()
        pads.stop()

        # Link > core and the core value again on release; HCFG > channel and the channel again.
        hcfg = f"    LDI  R1, {(1 << pin) & 0xFF}\n    LDI  R2, {(1 << pin) >> 8}\n    LDI  R3, 0x37\n    HCFG R1, R2, R3\n"
        src = (f"    LDI  R5, {pin | (pin << 4)}\n    LDI  R4, 1\n    PSET R5, 1, R4\n" + DELAY.format(l="a")
               + hlnk_src(1 << pin, 5, 6) + DELAY.format(l="b")          # link data 0 over core 1
               + hlnk_src(1 << pin, 5, 6, en=0) + DELAY.format(l="c")    # link off: core 1 again
               + cfg_src(0, pin, b=2, mode=0, dir=1, il=1) + f"    PSET R5, 0, R4\n" + DELAY.format(l="d")
               + ctl_src(0x01, START) + DELAY.format(l="e")              # ch0 1 over core 0
               + hcfg + DELAY.format(l="f")                              # HCFG 0 over ch0
               + "    LDI  R1, 0\n    LDI  R2, 0\n    HCFG R1, R2, R3\n" + DELAY.format(l="g")  # ch0 again
               + ctl_src(0x01, STOP) + DELAY.format(l="h") + "    HALT\n")  # core 0 again
        pads, mon = await boot(dut, src)
        await until_commit(dut, mon, lambda w: w == 0x4000, settle=2)
        hl = mon.commits(is_ch(6))
        hc = mon.commits(lambda w: w >> 12 == 0xB)
        ctl = mon.commits(is_ch(3))
        steps = [(hl[0], 1, 0, "link over core"), (hl[1], 0, 1, "link off: core again"),
                 (ctl[0], 0, 1, "ch0 over core"), (hc[0], 1, 0, "HCFG over ch0"),
                 (hc[1], 0, 1, "HCFG off: ch0 again"), (ctl[1], 1, 0, "ch0 stop: core again")]
        for c, old, new, tag in steps:
            assert (mon.pad(c, pin), mon.pad(c + 1, pin)) == (old, new), \
                f"pin {pin} {tag}: C={c}: pad {mon.pad(c, pin)}->{mon.pad(c + 1, pin)}, want {old}->{new}"
            assert mon.oe(c + 1, pin) == 1, f"pin {pin} {tag}: not driven"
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
    a = mon.commits(is_ch(3))[0]
    for k in range(8):
        e = a + 2 + 3 * k
        b1, b2 = (words[0] >> k) & 1, (words[1] >> k) & 1
        assert (mon.pad(e, 13), mon.oe(e, 13)) == (0, 1 - b1), f"OD uio bit {k}: pad/oe {(mon.pad(e, 13), mon.oe(e, 13))}"
        assert mon.pad(e, 3) == b2, f"OD on uo bit {k}: pad {mon.pad(e, 3)}, want push-pull {b2}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ round 2 checks

def fwd_probes(dut, c):
    """br: the Rs path of a CH op that commits at e + 1 (CAP forwarding, docs/isa.md CAP)."""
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
    """Section 4: CH ops read Rs with the CAP forwarding (same-clock IN sample, deferred IN
    write, OUTM refill). Old Rs differs from the new value in each case.
    WAIT: Rs mask 0x80 = TX ch7 (type D true: FIFO not full) -> no stall: the next op
    commits at the same edge as after a CH op with no effect (CTL with mask 0) in the same
    place (C + 1 in a stream, C + 2 outside), and WTO = 0 (old Rs 0 would wait for the 256
    timeout). PUSH: the entry is 0x80 (old 0).
    CTL Rs 0x01 starts ch7 (old 0x03 or 0x00: stop wins or no start)."""
    from test_rx import Pads, asm, load, load_dmem_pads, reset
    from chtb import Mon
    dp = dut.DUT.datapath
    tx7 = cfg_src(7, 2, b=2, mode=0, dir=1, il=1)
    ops = {"BASE": ("LDI  R1, 0\n    LDI  R4, 0x40\n", "CTL  R1, R0", 0x80),
           "WAIT": ("LDI  R1, 0\n    LDI  R4, 0x40\n", "WAIT R1, R0, R4", 0x80),
           "PUSH": ("", "PUSH 7, R0, 0, 1", 0x80),
           "CTL": ("LDI  R1, 0x80\n", "CTL  R1, R0", 0x01)}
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
                assert l1 == [c + base[(rd, mid)]], \
                    f"{tag}: next op at {l1}, want C + {base[(rd, mid)]} = {c + base[(rd, mid)]} (no stall)"
                assert int(dp.wto.value) == 0, f"{tag}: WTO = 1 (the WAIT timed out on the old Rs)"
            elif name == "PUSH":
                f = int(chan(dut, 7).f.value) & 0xFFFF_FFFF
                assert f == 0x80, f"{tag}: entry {f:#x}, want 0x80"
            elif name == "CTL":
                assert mon.rows[c]["run"] == 1, f"{tag}: ch7 not started by Rs = 0x01"
            mon.stop()
            pads.stop()
    for name in ("WAIT", "PUSH", "CTL"):
        assert {"fire", "wr", "refill"} <= seen[name], f"{name}: forwarding paths hit {seen[name]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_nb_rcv_same_clock(dut):
    """D3 (section 2): NB = 1 sets L only on a real loss. Unit 2 done at X while unit 1 is
    still unread (uv = 1). RCV at X reads unit 1, unit 2 lands with uv = 1 and L = 0.
    RCV at X + 1 is too late: L = 1 and RCV reads unit 2. RCV before X: no loss."""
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
        x = rcv - delta                        # RCV commits at X + delta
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
    h7, dp = chan(dut, 7), dut.DUT.datapath
    probes = {**rx_probes(dut, 7), **store_probe(dut), "run": lambda: sig(h7, "run"),
              "k6": lambda: sig(chan(dut, 6), "k"),
              "q7": lambda: (int(dp.chans.qc.value) >> (6 * 7)) & 0x3F,
              "qw7": lambda: (int(dp.chans.qw.value) >> (5 * 7)) & 0x1F}
    pads, mon = await boot(dut, src, probes, host_oe=0x1C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), settle=2)
    await clock_bits(dut, pads, mon, pattern(8, 60), 3, 3, 3)                # two slow units: no loss
    await tick(dut, 10)
    await clock_bits(dut, pads, mon, pattern(15, 61), 3, 1, 1, data_lead=0)  # units 4 clocks apart + k = 3
    await until_commit(dut, mon, is_ch(0), n=9, settle=2)
    c = mon.commits(is_ch(0))[8]
    b, a = mon.rows[c - 1], mon.rows[c]
    assert b["k"] == 3 and b["lflag"] == 1 and b["q7"] == 3 and b["run"] == 1 and b["uv"] == 1, \
        f"fixture: before CFGA k={b['k']} L={b['lflag']} queue={b['q7']} run={b['run']} uv={b['uv']}"
    got = {k: a[k] for k in ("k", "uv", "pv", "lflag", "run", "q7", "qw7")}
    assert got == dict(k=0, uv=0, pv=0, lflag=0, run=0, q7=0, qw7=0), f"after CFGA at C = {c}: {got}"
    assert a["k6"] == 3, "CFGA of ch7 changed ch6"
    await until_commit(dut, mon, is_ch(3), n=2, settle=2)
    await clock_bits(dut, pads, mon, pattern(4, 62), 3, 1, 1)
    await tick(dut, 12)
    after = mon.commits(is_ch(3))[1]
    w7 = [mon.rows[e]["wr"] for e in range(after, mon.e) if mon.rows[e]["wr"] is not None
          and mon.rows[e]["wr"] >> 5 == 7]
    assert w7[:1] == [7 << 5], f"ch7 writes after the restart {w7}, want pointer 0 first"
    mon.stop()
    pads.stop()

    # TX: N = 1, five pushes (FIFO 4, L = 1), two rises pop two: FIFO 2, k = 1. Then CFGB.
    tx = dict(cpin=SCK, gpin=CS, ge=1, gpol=1, nm1=0, mode=1, dir=1, il=1)
    src = cfg_src(2, MISO, **tx) + "".join(push_src(2, 0x31 + 0x22 * i, 1) for i in range(5)) + ctl_src(4, START)
    src += "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + cfgb_only(2, MISO, **tx) + push_src(2, 0xC6, 1) + "    HALT\n"
    h2 = chan(dut, 2)
    probes = {**tx_probes(dut, 2), "k": lambda: sig(h2, "k"), "run": lambda: sig(h2, "run")}
    pads, mon = await boot(dut, src, probes, host_oe=0x0C, host_val=1 << (CS - 8))
    await until_commit(dut, mon, is_ch(3), settle=4)
    for _ in range(2):
        set_uio(pads, SCK, 1)
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        await tick(dut, 3)
    await until_commit(dut, mon, is_ch(1), n=2, settle=3)
    c = mon.commits(is_ch(1))[1]
    b, a = mon.rows[c - 1], mon.rows[c]
    assert (b["fc"], b["lflag"], b["k"], b["run"]) == (2, 1, 1, 1), f"fixture: before CFGB {b}"
    assert (a["fc"], a["lflag"], a["k"], a["run"], a["ur"]) == (0, 0, 0, 0, 0), f"after CFGB at C = {c}: {a}"
    assert mon.oe(c, MISO) == 1 and mon.oe(c + 1, MISO) == 0, "MISO not released at C + 1"
    await until_commit(dut, mon, is_ch(2), n=6, settle=2)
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
    """TX clock modes (section 5) for MODE 10, 11 and N = 1, 31, 32: after CTL start at A
    bit 0 is on the pad at A + 2; MODE edge i seen at S puts bit i of the stream (units back
    to back, then IL) on the pad at S + 2. The idle unit is committed by edge 2N + 1: UR at
    its S + 1 (D1)."""
    c, il = 6, 0
    for mode, n in ((2, 8), (3, 8), (1, 1), (1, 31), (1, 32)):
        nb = (n + 7) // 8
        mask = (1 << n) - 1
        w = [(0x9C3E_71A5 >> (32 - n)) & mask if n < 32 else 0x9C3E_71A5, 0x5A17_C3E9 & mask]
        if n == 1:
            w = [1, 0]
        src = (cfg_src(c, MISO, cpin=SCK, nm1=n - 1, msb=0, mode=mode, dir=1, il=il)
               + push_src(c, w[0], nb) + push_src(c, w[1], nb) + ctl_src(1 << c, START) + "    HALT\n")
        pads, mon = await boot(dut, src, tx_probes(dut, c), host_oe=0x08, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        a = mon.commits(is_ch(3))[0]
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
    partial is not written. CTL clear at C clears uv, L (RX NB = 1) and UR, L (TX)."""
    src = (cfg_src(1, MISO, cpin=SCK, nm1=7, msb=1, mode=1, dir=1, il=1) + push_src(1, 0xB4, 1)
           + push_src(1, 0x6D, 1) + cfg_src(2, MOSI, cpin=SCK, nm1=7, msb=1, mode=1)
           + ctl_src(0x06, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + ctl_src(0x06, START) + "    HALT\n")
    probes = {**tx_probes(dut, 1), **rx_probes(dut, 2)}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=2)
    await clock_bits(dut, pads, mon, [1, 0, 1], 1, 2, 2)
    set_uio(pads, SCK, 0)
    await until_commit(dut, mon, is_ch(3), n=2, settle=4)
    c = mon.commits(is_ch(3))[1]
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

    # CTL clear: ch3 RX NB = 1 (uv = 1, L = 1), ch5 TX period empty (UR = 1), ch6 TX 5 pushes (L = 1).
    src = (cfg_src(3, MOSI, cpin=SCK, nm1=3, msb=1, mode=1, nb=1) + cfg_src(5, 2, b=2, mode=0, dir=1)
           + cfg_src(6, 3, mode=0, dir=1) + "".join(push_src(6, 0x10 + i, 1) for i in range(5))
           + ctl_src(0x28, START) + "    LDI  R5, 60\nd:\n    DJNZ R5, d\n" + ctl_src(0x68, CLR) + "    HALT\n")
    h3, h5, h6 = chan(dut, 3), chan(dut, 5), chan(dut, 6)
    probes = {"uv": lambda: sig(h3, "uv"), "l3": lambda: sig(h3, "lflag"), "ur5": lambda: sig(h5, "ur"),
              "l6": lambda: sig(h6, "lflag")}
    pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
    await until_commit(dut, mon, is_ch(3), settle=2)
    await clock_bits(dut, pads, mon, pattern(8, 72), 1, 2, 2)
    await until_commit(dut, mon, is_ch(3), n=2, settle=2)
    c = mon.commits(is_ch(3))[1]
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
    p = mon.commits(is_ch(2))[0]
    assert (mon.rows[p]["slot0"], mon.rows[p]["uv"], mon.rows[p]["lflag"]) == (unit_value(bits, 1), 1, 0), \
        f"PUSH to RX changed the channel: {mon.rows[p]}"
    assert int(dut.DUT.datapath.regs.mem[5].value) == unit_value(bits, 1), "RCV after PUSH"
    mon.stop()
    pads.stop()


async def wait_tx_case(dut, pre, mp, ms, rd, drive, tag, host_val, link=False):
    from chtb import Link
    pads, mon = await boot(dut, wait_src(pre, mp, ms, rd), tx_probes(dut, 2), host_oe=0x1C, host_val=host_val)
    lk = Link(dut, pads, mon, *LINK) if link else None
    await until_commit(dut, mon, is_ch(4))
    x = await drive(pads, mon, lk)
    await until_commit(dut, mon, lambda w: w == L2)
    l1, l2, w = wake_edges(mon)
    assert l1 == [x + 2] and l2 == [x + 5], f"{tag}: ops at {l1} {l2}, want X + 2 = {x + 2}, X + 5 (WAIT {w})"
    assert int(dut.DUT.datapath.wto.value) == 0, f"{tag}: WTO"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_wait_tx_types(dut):
    """WAIT on TX types (section 4): E = FIFO empty and no data unit shifting (true at the
    peek of the next unit with an empty FIFO, S + 1 of the 8th rise), F = FIFO not empty (a
    host WRITE entry at S + 2), A (gate on at S), I (gate off at S). Next op at X + 2."""
    from chtb import WRITE, hlnk_src
    tx = cfg_src(2, MISO, cpin=SCK, gpin=CS, ge=1, gpol=0, nm1=7, msb=1, mode=1, dir=1, il=1)
    hi = 1 << (CS - 8)

    async def eight_rises(pads, mon, lk):
        set_uio(pads, CS, 0)
        await tick(dut, 4)
        for _ in range(8):
            set_uio(pads, SCK, 1)
            e = mon.e
            await tick(dut, 3)
            set_uio(pads, SCK, 0)
            await tick(dut, 3)
        return e + 3

    async def write(pads, mon, lk):
        last = await lk.write((WRITE << 6) | 2, [0x99])
        return last + 3 + 2

    async def cs(level):
        async def f(pads, mon, lk):
            set_uio(pads, CS, level)
            return mon.e + 2
        return f

    await wait_tx_case(dut, tx + push_src(2, 0xC3, 1) + ctl_src(4, START), 0x04, 0, 0o01, eight_rises, "TX E", hi)
    await wait_tx_case(dut, hlnk_src(*LINK) + tx, 0x04, 0, 0o04, write, "TX F", hi, link=True)
    await wait_tx_case(dut, tx + ctl_src(4, START), 0, 0x04, 0o20, await cs(0), "TX A", hi)
    await wait_tx_case(dut, tx + ctl_src(4, START), 0, 0x04, 0o30, await cs(1), "TX I", 0)


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_period_rx_se0_and_frames(dut):
    """Period RX (section 2). SE = 0 starts at A as if a data edge came at A: sample j at
    A + half + B*j, done at X = A + half + B*(N-1). A data edge in the clock of a due sample:
    the sample reads the new level, then the schedule relocks (next sample at S + half).
    SE = 1 frames back to back (stop bit, then the next start edge at once)."""
    c, pin, b = 4, 12, 8
    half = b >> 1
    # SE = 0, N = 8, lattice data: bit j in s1 from A + B*j.
    byte = 0xB6
    src = cfg_src(c, pin, b=b, nm1=7, msb=0, mode=0, se=0) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=(byte & 1) << 4)
    await until_commit(dut, mon, is_ch(3), settle=0)
    a = mon.commits(is_ch(3))[0]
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
    # the change to bit 2 is in s1 from A + half + 2B - 1. Then relock: sample 3 at that S + half.
    bits = [1, 0, 1, 1]
    src = cfg_src(c, pin, b=b, nm1=3, msb=0, mode=0, se=0) + ctl_src(1 << c, START) + "    HALT\n"
    pads, mon = await boot(dut, src, rx_probes(dut, c), host_oe=0x10, host_val=1 << 4)
    await until_commit(dut, mon, is_ch(3), settle=0)
    a = mon.commits(is_ch(3))[0]
    for j, s_ in ((1, a + b), (2, a + half + 2 * b - 1)):
        while mon.e < s_ - 2:
            await tick(dut)
        set_uio(pads, pin, bits[j])
    await tick(dut, 3 * b)
    x = a + half + 2 * b - 1 + half
    assert mon.rises("pv") == [x], f"due-sample edge: done at {mon.rises('pv')}, want relocked S + half = {x} (not {a + half + 3 * b})"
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
    want = [e + half + b * 8, e + 10 * b + half + b * 8]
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
    a = mon.commits(is_ch(3))[0]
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
    cf = (await until_commit(dut, mon, is_ch(3), n=2))[1]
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
        st, cf = mon.commits(is_ch(3))
        p = mon.commits(is_ch(2))[-1]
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
    jc = mon.commits(lambda v: v >> 8 == 0x6F)                # JC R7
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
    """Section 4: CFGA and CFGB also clear the read pointer, pv, Lnext and UR. ch7 (lowest
    priority of 8) has one entry read (qr = 1), then two units 4 clocks apart on all
    channels: unit 1 waits in pv, unit 2 is dropped (Lnext). The CFG commits then. After a
    restart: the old unit is never written, the first entry is at pointer 0 with meta L = 0,
    and a host READ returns it."""
    from chtb import READ, Link, hlnk_src
    rx = dict(cpin=SCK, nm1=3, msb=1, mode=3)
    h7, dp = chan(dut, 7), dut.DUT.datapath
    for fn, only in ((0, cfga_only), (1, cfgb_only)):
        src = hlnk_src(*LINK) + "".join(cfg_src(c, MOSI, **rx) for c in range(8)) + ctl_src(0xFF, START)
        src += "    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + only(7, MOSI, **rx)
        src += "    LDI  R5, 40\nd2:\n    DJNZ R5, d2\n" + ctl_src(0x80, START) + "    HALT\n"
        probes = {**rx_probes(dut, 7), **store_probe(dut), "lnext": lambda: sig(h7, "lnext"),
                  "qr7": lambda: (int(dp.chans.qr.value) >> 35) & 0x1F}
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        cf = (await until_commit(dut, mon, is_ch(fn), n=9))[8]
        mon.stop()
        pads.stop()
        pads, mon = await boot(dut, src, probes, host_oe=0x18, host_val=0)
        link = Link(dut, pads, mon, *LINK)
        await until_commit(dut, mon, is_ch(3))
        await clock_bits(dut, pads, mon, pattern(8, 91), 3, 3, 3)
        await tick(dut, 14)
        await link.reply(1, cmd=(READ << 6) | 7)
        assert mon.e < cf - 12, "fixture: too late"
        while mon.e < cf - 12:
            await tick(dut)
        await clock_bits(dut, pads, mon, [1, 0, 1, 1, 0, 1, 1, 0], 3, 1, 1, data_lead=0)  # X = C - 6, C - 2
        await tick(dut, 20)
        b, a = mon.rows[cf - 1], mon.rows[cf]
        tag = "CFGA" if fn == 0 else "CFGB"
        assert mon.commits(is_ch(fn))[8] == cf, "fixture: CFG moved"
        keys = ("pv", "lnext", "qr7")
        assert [b[k] for k in keys] == [1, 1, 1], f"{tag}: fixture: before C {[b[k] for k in keys]}"
        assert [a[k] for k in keys] == [0, 0, 0], f"{tag}: after C: pv, lnext, qr = {[a[k] for k in keys]}"
        await until_commit(dut, mon, is_ch(3), n=2)
        new = pattern(4, 93)
        await clock_bits(dut, pads, mon, new, 3, 3, 3)
        await tick(dut, 16)
        w7 = [mon.rows[e]["wr"] for e in range(cf, mon.e) if mon.rows[e]["wr"] is not None and mon.rows[e]["wr"] >> 5 == 7]
        assert w7 == [7 << 5], f"{tag}: ch7 writes after C {w7}, want only pointer 0"
        assert store_entry(dut, 7, 0) == (unit_value(new, 1), 3), f"{tag}: entry {store_entry(dut, 7, 0)}: want meta L = 0"
        v, _ = await link.reply(1, cmd=(READ << 6) | 7)
        assert v == unit_value(new, 1), f"{tag}: READ {v:#x} after the CFG, want the new unit {unit_value(new, 1):#x}"
        mon.stop()
        pads.stop()

        # UR: ch2 TX with an empty FIFO; the first rise commits an idle unit.
        tx = dict(cpin=SCK, nm1=7, mode=1, dir=1, il=1)
        src = cfg_src(2, MISO, **tx) + ctl_src(4, START) + "    LDI  R5, 40\nd:\n    DJNZ R5, d\n" + only(2, MISO, **tx) + "    HALT\n"
        pads, mon = await boot(dut, src, tx_probes(dut, 2), host_oe=0x08, host_val=0)
        await until_commit(dut, mon, is_ch(3))
        set_uio(pads, SCK, 1)
        c = (await until_commit(dut, mon, is_ch(fn), n=2))[1]
        assert (mon.rows[c - 1]["ur"], mon.rows[c]["ur"]) == (1, 0), f"{tag}: UR {mon.rows[c - 1]['ur']}->{mon.rows[c]['ur']} at C"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_pad_core_write_while_owned(dut):
    """Section 7: a core write to a pad that a channel or the link owns does not change the
    pad, and shows on release (C + 1). Core 0, owner 0, PSET 1 while owned, release: 1."""
    from chtb import hlnk_src
    for pin in (2, 12):
        pset = f"    LDI  R5, {pin | (pin << 4)}\n    LDI  R4, 1\n"
        for who, on, off, fn in (
                ("ch0", cfg_src(0, pin, b=2, mode=0, dir=1, il=0) + ctl_src(1, START), ctl_src(1, STOP), 3),
                ("link", hlnk_src(1 << pin, 5, 6), hlnk_src(1 << pin, 5, 6, en=0), 6)):
            src = (pset + "    PSET R5, 0, R4\n" + on + DELAY.format(l="a") + pset + "    PSET R5, 1, R4\n"
                   + DELAY.format(l="b") + off + DELAY.format(l="c") + "    HALT\n")
            pads, mon = await boot(dut, src, {"core": lambda p=pin: (int(dut.DUT.datapath.uo_q.value) | int(dut.DUT.datapath.uio_q.value) << 8) >> p & 1})
            await until_commit(dut, mon, lambda w: w == 0x4000)
            c1, c2 = mon.commits(is_ch(fn))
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
    a = (await until_commit(dut, mon, is_ch(3)))[0]
    await tick(dut, 140)
    assert mon.rises("pv") == [a + 60, a + 124], f"units at {[e - a for e in mon.rises('pv')]} after A, want 60, 124"
    assert mon.rows[a + 60]["slot0"] == 0xFF, f"unit {mon.rows[a + 60]['slot0']:#x}"
    mon.stop()
    pads.stop()


# ------------------------------------------------------------------ interlock (docs/isa.md, Register file)

ARCH = ("uo_q uio_q oe_q txr halted wto smp_on smp_ui smp_idx smp_b hm hr_stb hr_req hr_valid rdy_pin rdy_en "
        "rxp rxp_v wt_on wt_mp wt_ms wt_tp wt_ts").split()
CH_ARCH = "run dir dpin cpin gpin ge gpol b nm1 msb mode se il od nb pd rs rv fb fc".split()


def raw(word):
    """A word the assembler has no mnemonic for, as a placeholder LDI R7 that run_il patches."""
    return f"RAW {word:#x}"


async def run_il(dut, src, clocks, dmem=(0x11, 0xC6, 0x37, 0x58, 0x99, 0x6A), settle=0, ev=()):
    """Load and run src (one op per line, or RAW words). ev = [(monitor edge, uio pin, level)]. Returns (commits, state, rows):
    commits = [(clock, address, word)] of every op that executes (do_one or do_start)."""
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
            st[f"ch{c}.head"] = (int(h.f.value) >> (32 * sig(h, "fr"))) & 0xFFFF_FFFF
    for k in ("hl_m", "hl_stb", "hl_tog", "hl_on", "pstg"):
        st[k] = int(getattr(dp.chans, k).value)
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
    ("ODO P", "ODO  {x}, R3", 0x0C, 0x19, 0), ("ODO D", "ODO  R1, {x}", 5, 10, 0),
    ("IN P", "IN   {x}, R5, R3", 0x0F, 0x1E, 0), ("IN S", "IN   R1, {x}, R3", 0x41, 0x82, 0),
    ("IN D", "IN   R1, R5, {x}", 5, 10, 0),
    ("DJNZ fall", "DJNZ {x}, t", 1, 2, 0), ("DJNZ jump", "DJNZ {x}, t", 0x80, 1, 0),
    ("JL jump", "JL   {x}, t", 0x0C, 0x18, 0), ("JL fall", "JL   {x}, t", 0x0F, 0x1E, 0),
    ("JC fall", "JC   {x}, t", 0x17, 0x2E, 0), ("LD S", "LD   R5, [{x}]", 2, 4, 0),
    ("CAP S", "CAP  {x}", 0xA5, 0x4B, 1), ("SMP P", "SMP  {x}, R3", 0x0B, 0x16, 0),
    ("SMP D", "SMP  R1, {x}", 5, 10, 0), ("HCFG P", "HCFG {x}, R3, R5", 0x0F, 0x1E, 0),
    ("HCFG S", "HCFG R3, {x}, R5", 0x0F, 0x1E, 0), ("HCFG D", "HCFG R3, R5, {x}", 0x4F, 0x9E, 0),
    ("HRDY P", "HRDY {x}", 0x85, 0x0B, 0),
    ("CFGA P", "CFGA {x}, R3, R5", 0x4C, 0x98, 0), ("CFGA S", "CFGA R1, {x}, R5", 0x4C, 0x98, 1),
    ("CFGA D", "CFGA R1, R3, {x}", 0x4C, 0x98, 0), ("CFGB P", "CFGB {x}, R3, R5", 0x4C, 0x98, 0),
    ("CFGB S", "CFGB R1, {x}, R5", 0x4C, 0x98, 1), ("CFGB D", "CFGB R1, R3, {x}", 0x02, 0x05, 0),
    ("PUSH S", "PUSH 0, {x}, 0, 1", 0x4C, 0x98, 1), ("CTL P", "CTL  {x}, R1", 0x02, 0x04, 0),
    ("CTL S", "CTL  R3, {x}", 0x01, 0x02, 1), ("WAIT P", "WAIT {x}, R5, R1", 0x01, 0x02, 0),
    ("WAIT S", "WAIT R5, {x}, R5", 0x01, 0x02, 1), ("WAIT D", "WAIT R5, R5, {x}", 0x43, 0x86, 0),
    ("HLNK P", "HLNK {x}, R5, R5", 0x0F, 0x1E, 0), ("HLNK S", "HLNK R5, {x}, R5", 0x0F, 0x1E, 1),
    ("HLNK D", "HLNK R1, R5, {x}", 0x7E, 0xFC, 0),
]
# Register fields that the op does not read (X = R0 in them): never a wait.
IL_UNUSED = [("PUSH channel 0", "PUSH 0, R5, 0, 1"), ("RCV channel 0", "RCV  R5, 0, 0"), ("JL bits 8:0", "JL   R1, t"),
             ("HRDY Rs Rd", raw(0xB001 | 5 << 9)), ("CTL Rd", "CTL  R3, R4"), ("CAP", "CAP  R5"),
             ("LDH", "LDH"), ("IN 1x", raw(0x8002)), ("1110", raw(0xE000)), ("CH 111", raw(0xF007)),
             ("LDI", "LDI  R5, 0"), ("LD Rn", "LD   R5, [R3]"), ("DJNZ", "DJNZ R5, t"), ("SMP Rs", "SMP  R1, R3")]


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
    dmem = (0x11, new if path == "refill" else 0xC6, 0x37, 0x58, 0x99, 0x6A)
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
          ("DJNZ", "DJNZ {x}, t", 0), ("LD S", "LD   R5, [{x}]", 0), ("CAP S", "CAP  {x}", 0),
          ("CTL P", "CTL  {x}, R1", 0), ("CTL S", "CTL  R1, {x}", 0), ("SMP D", "SMP  R1, {x}", 0)]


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
    op commits in the same clock as the unused opcode 1110 in its place; a timed op after an
    IN of Rd >= 3 starts at S + Rd (gapless)."""
    paths = [("in", rd, st) for rd in (2, 3, 4, 5) for st in (0, 1)] + [("refill", rd, 0) for rd in (1, 2, 3, 4)]
    errs = []
    for path, rd, stream in paths:
        async def commit(op, new=0x22, old=0x44):
            com, _, _ = await run_il(dut, il_src(op, path, rd, stream, "", old, new), 120, settle=4)
            st = [k for k, (_, _, w) in enumerate(com) if w >> 12 == (2 if path == "refill" else 8)]
            iw = st[7] if path == "refill" else st[stream]
            return com[iw + 1][0] - com[iw][0], com[iw + 1][2]
        base, _ = await commit(raw(0xE000))
        for name, op, *v in IL_UNUSED + IL_OPS:
            got, w = await commit(op.format(x="R7"), *v[:2])
            timed = w >> 12 in (1, 2, 5, 13) or (w >> 12 == 8 and not w & 2)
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


def il_random(rng):
    """Random program, as a list of one-word ops. It keeps the two write-order rules of isa.md:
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
        kind = rng.choice("ldi in in in djnz djnz jl jl jc out pset cap push ctl ld rel stream smp cfgb".split())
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
        elif kind == "cap":
            put(f"CAP  R{x}", (x,))
        elif kind == "push":
            put(f"PUSH 0, R{x}, {rng.randrange(4)}, {rng.randint(0, 1)}", (x,))
        elif kind == "ctl":
            put(f"CTL  R{x}, R{y}", (x, y))
        elif kind == "cfgb":
            put(f"CFGB R{x}, R{y}, R{x}", (x, y))
        elif kind == "smp":
            put(f"SMP  R7, R{x}", (x,))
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
    program with four unused opcodes (1110) after each op, where no write is ever in flight.
    Same ops in the same order: no op lost, doubled, or fetched from a wrong target."""
    import random
    # Pins that IN, JL read are static. ch0 is TX so PUSH and JC have state to act on.
    head = cfg_src(0, 1, dir=1, mode=1) + "".join(
        f"    LDI  R{q}, {v}\n" for q, v in ((0, 0x1B), (1, 0x8C), (2, 0x07), (3, 0xF1), (4, 0x3C), (5, 2), (6, 0), (7, 0x33)))
    for seed in range(120):
        ops = il_random(random.Random(seed))
        tail = [raw(0xE000)] * 6 + ["    HALT"]
        mix = [w for o in ops for w in ([o] if o.endswith(":") else [o] + [raw(0xE000)] * 4)]
        (a, sa, _), (b, sb, _) = [await run_il(dut, head + "\n".join(v + tail) + "\n", 6000, settle=60) for v in (ops, mix)]
        for st in (sa, sb):                 # sampler timing is real time: only its setup is compared
            st.pop("rxp"), st.pop("rxp_v")
        wa, wb = [[v[2] & 0xF000 if v[2] >> 12 in (3, 6) else v[2] for v in c if v[2] != 0xE000] for c in (a, b)]
        assert wa and wa[-1] == wb[-1] == 0x4000, f"seed {seed}: no HALT: last {a[-1]} {b[-1]} (deadlock)"
        assert wa == wb, f"seed {seed}: op order differs at {next(i for i, (p, q) in enumerate(zip(wa, wb)) if p != q)}"
        diff = {q: (sa[q], sb[q]) for q in sb if sa[q] != sb[q]}
        assert not diff, f"seed {seed}: state (got, want) {diff}\n" + "\n".join(ops)
    dut._log.info(f"RULE 120 random programs equal to the spaced program")


# ------------------------------------------------------------------ RX loss with an empty queue (section 6)

@cocotb.test(skip=GL, timeout_time=4000, timeout_unit="sec")
async def test_chstat_loss_empty_queue(dut):
    """Section 6, RX CHSTAT [7], link only. 32 units fill the queue, unit 33 is lost, traffic
    stops. While an old entry is the head: 0x27 (L = 0). Queue empty: 0x80 (L = 1, not valid),
    twice (a read does not clear it). The next unit carries L = 1: 0xA7; after its READ: 0x00.
    The CHSTAT that samples at edge T = S + 1 around the unit (X = done, X + 1 = written):
    T <= X gives 0x80, T > X gives 0xA7. It is never without the loss."""
    from chtb import CHSTAT, READ, Link, hlnk_src
    c = 3
    src = hlnk_src(*LINK) + cfg_src(c, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << c, START) + "    HALT\n"
    chstat = (CHSTAT << 6) | c
    for d in (None, -4, -3, -2, -1, 0, 1, 2):
        pads, mon = await boot(dut, src, host_oe=0x18, host_val=0)
        link = Link(dut, pads, mon, *LINK)
        await until_commit(dut, mon, is_ch(3))
        units = [pattern(8, 300 + u) for u in range(34)]
        for u in units[:33]:
            await clock_bits(dut, pads, mon, u, 1, 2, 2)
        await tick(dut, 6)
        for k in range(32):
            if d is None:
                v = (await link.reply(1, cmd=chstat))[0]
                assert v == 0x27, f"CHSTAT with entry {k} at the head {v:#x}, want 0x27"
            v = (await link.reply(1, cmd=(READ << 6) | c))[0]
            assert v == unit_value(units[k], 1), f"READ {k}: {v:#x}"
        if d is None:
            for _ in range(2):
                v = (await link.reply(1, cmd=chstat))[0]
                assert v == 0x80, f"CHSTAT of the empty queue {v:#x}, want 0x80 (a unit was lost, no entry)"
            await clock_bits(dut, pads, mon, units[33], 1, 2, 2)
            await tick(dut, 6)
            want = 0xA7
        else:
            await clock_bits(dut, pads, mon, units[33][:7], 1, 2, 2)
            set_uio(pads, SCK, 0)
            set_uio(pads, MOSI, units[33][7])
            await tick(dut, 2)
            t0, task = mon.e + 5, None
            while task is None or mon.e < t0 + 4:
                await tick(dut)
                if mon.e == t0:
                    set_uio(pads, SCK, 1)
                if mon.e == t0 + d:
                    task = cocotb.start_soon(link.reply(1, cmd=chstat))
            v = (await task)[0]
            x, t = t0 + 3, t0 + d + 4
            want = 0x80 if t <= x else 0xA7
            assert v == want, f"CHSTAT at T = X {t - x:+d}: {v:#x}, want {want:#x}"
        v = (await link.reply(1, cmd=chstat))[0]
        assert v == 0xA7, f"CHSTAT of the entry after the loss {v:#x}, want 0xa7"
        v = (await link.reply(1, cmd=(READ << 6) | c))[0]
        assert v == unit_value(units[33], 1), f"READ of the entry after the loss {v:#x}"
        v = (await link.reply(1, cmd=chstat))[0]
        assert v == 0x00, f"CHSTAT after that READ {v:#x}, want 0"
        mon.stop()
        pads.stop()
