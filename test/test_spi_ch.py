# SPDX-License-Identifier: Apache-2.0
"""SPI on channels and the section 8 example listings (docs/channels.md section 9: SPI).

Bench models (zero-delay RTL, so the analog margins are modelled in clocks):
- TB controller: drives CS/SCK/MOSI at e0 + 1 ns. A skew moves every edge of one pin by
  -1, 0 or +1 clock against the other pins (the chip sees that pin early or late). It
  latches MISO at its nominal sampling edge n from the pad row n - 1: one clock stands for
  t_in + t_out + t_su (section 5, full-duplex ceiling).
- TB target (for the chip as controller): latches MOSI at a SCK pad edge from the row
  before the edge (setup > 0), drives MISO on its launch edge.
"""

import os
import random
from pathlib import Path

import cocotb

from chtb import (CHSTAT, READ, STATUS, WRITE, Link, Mon, boot, chan, is_ch, set_uio, sig,
                  tick, until_commit)
from test_rx import Pads, asm, load, load_dmem_pads, reset

ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"
CS, SCK, MOSI, MISO = 10, 11, 12, 13
EDGE = {0: 0x67, 1: 0xA7, 2: 0xA7, 3: 0x67}  # CFGB Rp: MODE = the sampling edge, MSB first, N = 8

GL = os.environ.get("GATES") == "yes"  # same convention as test_rx.py


def listing(name):
    return (ASM / name).read_text(encoding="utf-8")


def target_src(mode, pd=False, fb=False):
    s = listing("ch_spi_target.asm").replace("LDI  R1, 0x67", f"LDI  R1, {EDGE[mode]:#x}")
    if pd or fb:
        a = "    LDI  R2, 0x29        # ch1, IL = 1, TX\n    CFGB R1, R2, R3\n"
        assert a in s
        rd = (0x02 if pd else 0) | (0x10 if fb else 0)
        s = s.replace(a, f"    LDI  R2, 0x29\n    LDI  R3, {rd:#x}\n    CFGB R1, R2, R3\n    LDI  R3, 0\n")
    return s


def msb_bits(data):
    return [(b >> (7 - i)) & 1 for b in data for i in range(8)]


def to_bytes(bits):
    return [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits) - len(bits) % 8, 8)]


async def spi_frame(dut, pads, mon, mode, data, h1, h2, lead, lag=4, skew=None, pins=(CS, SCK, MOSI, MISO),
                    cs_up=True):
    """One CS frame as the TB controller. h1 = leading to trailing edge, h2 = trailing to the
    next leading edge. skew(kind) -> -1/0/+1. Returns the MISO bits latched (margin 1 clock)."""
    cs, sck, mosi, miso = pins
    cpol, cpha = mode >> 1, mode & 1
    bits = msb_bits(data)
    ev, samp = [(0, cs, 0, "cs")], []
    if not cpha:
        ev.append((0, mosi, bits[0], "mosi"))
    t = lead
    for j, b in enumerate(bits):
        lead_e, trail_e = t, t + h1
        ev.append((lead_e, sck, 1 - cpol, "lead"))
        if cpha:
            ev.append((lead_e, mosi, b, "mosi"))
            samp.append(trail_e)
        else:
            samp.append(lead_e)
            if j + 1 < len(bits):
                ev.append((trail_e, mosi, bits[j + 1], "mosi"))
        ev.append((trail_e, sck, cpol, "trail"))
        t = trail_e + h2
    if cs_up:
        ev.append((trail_e + lag, cs, 1, "cs"))
    ev = sorted((tt + (skew(kind) if skew else 0), k, p, lv) for k, (tt, p, lv, kind) in enumerate(ev))
    base = mon.e + 1                        # one clock ahead, so an event at -1 is really early
    i = 0
    while i < len(ev) or mon.e < base + max(samp) + 2:
        while i < len(ev) and ev[i][0] <= mon.e - base:
            at, _, p, lv = ev[i]
            assert at == mon.e - base, f"fixture: event for pin {p} fired at {mon.e - base}, want {at}"
            if p >= 8:
                set_uio(pads, p, lv)
            else:
                dut.ui_in.value = (int(dut.ui_in.value) & ~(1 << p)) | (lv << p)
            i += 1
        await tick(dut)
    return [mon.pad(base + n - 1, miso) for n in samp]


PIN_OF = {"lead": "sck", "trail": "sck", "mosi": "mosi", "cs": "cs"}


def skews(name, seed=7):
    """'-': none. 'sck-1', 'mosi+1', ...: one pin early or late by 1 clock. 'rndK': each pin
    gets a random offset in {-1, 0, +1} (fixed per run)."""
    if name == "-":
        return None
    if name.startswith("rnd"):
        rng = random.Random(seed * 1000 + sum(map(ord, name)))
        off = {p: rng.choice((-1, 0, 1)) for p in ("sck", "mosi", "cs")}
    else:
        pin, d = name[:-2], int(name[-2:])
        off = {"sck": 0, "mosi": 0, "cs": 0, pin: d}
    return lambda kind: off[PIN_OF[kind]]


async def target_case(dut, mode, miso, mosi, h1, h2, lead, skew=None, pd=False):
    src = target_src(mode, pd)
    cpol = mode >> 1
    pads, mon = await boot(dut, src, host_oe=0x1C, host_val=(1 << 2) | (cpol << 3))
    link = Link(dut, pads, mon, 0x00FF, 15, 6)
    await until_commit(dut, mon, is_ch(3), settle=6)
    for b in miso:
        await link.write((WRITE << 6) | 1, [b])
    await tick(dut, 6)
    bits = await spi_frame(dut, pads, mon, mode, mosi, h1, h2, lead, skew=skew)
    await tick(dut, 8)
    got_mosi = []
    while (await link.reply(1, cmd=STATUS << 6))[0] & 1:
        got_mosi.append((await link.reply(1, cmd=(READ << 6) | 0))[0])
    mon.stop()
    pads.stop()
    return to_bytes(bits), got_mosi


MISO_DATA = [0xB1, 0x4E, 0x07, 0xD8]
MOSI_DATA = [0x5A, 0xC3, 0x81, 0x3C]


@cocotb.test(skip=GL, timeout_time=4000, timeout_unit="sec")
async def test_spi_target_modes(dut):
    """ch_spi_target.asm, modes 0..3 full duplex. Period 6T passes with every skew pattern
    (each pin -1 and +1, and random per-pin -1/0/+1); 5T passes without skew and is only
    reported with skew (section 9); 4T is the expected failure: MISO launched on sampling
    edge j reaches the pad at S + 2 = the next sampling edge, so the controller latches the
    previous bit (sample j + 1 = bit j). MOSI is still received."""
    for mode in range(4):
        for sk in ("-", "sck-1", "sck+1", "mosi-1", "mosi+1", "cs-1", "cs+1", "rnd1", "rnd2", "rnd3"):
            miso, mosi = await target_case(dut, mode, MISO_DATA, MOSI_DATA, 3, 3, 8, skews(sk, mode))
            assert (miso, mosi) == (MISO_DATA, MOSI_DATA), \
                f"mode {mode} 6T skew {sk}: MISO {[hex(b) for b in miso]} MOSI {[hex(b) for b in mosi]}"
        for sk in ("-", "sck+1", "mosi-1", "rnd1"):
            miso, mosi = await target_case(dut, mode, MISO_DATA, MOSI_DATA, 3, 2, 8, skews(sk, mode))
            ok = (miso, mosi) == (MISO_DATA, MOSI_DATA)
            dut._log.info(f"SPI target mode {mode} 5T skew {sk}: {'pass' if ok else 'FAIL'} "
                          f"MISO {[hex(b) for b in miso]}")
            if sk == "-":
                assert ok, f"mode {mode} 5T without skew must pass"
        miso, mosi = await target_case(dut, mode, MISO_DATA, MOSI_DATA, 2, 2, 8)
        assert mosi == MOSI_DATA, f"mode {mode} 4T: MOSI must still be received {mosi}"
        bits = msb_bits(MISO_DATA)
        late = to_bytes(bits[:1] + bits[:-1])
        assert miso == late, f"mode {mode} 4T: MISO {[hex(b) for b in miso]}, want one sample late {[hex(b) for b in late]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_spi_target_cs_lead(dut):
    """CS fall to the first sampling edge (shared MISO): bit 0 is on the pad at A + 2 =
    CS e0 + 4, latched from row lead - 1: lead 5 passes; lead 3 latches the undriven pad
    (core value 0) for bit 0 only (0xB1 -> 0x31). PD puts bit 0 on the pad before CS falls:
    lead 3 passes."""
    bad = [MISO_DATA[0] & 0x7F] + MISO_DATA[1:]
    for lead, pd, want in ((5, False, MISO_DATA), (3, False, bad), (3, True, MISO_DATA)):
        miso, mosi = await target_case(dut, 0, MISO_DATA, MOSI_DATA, 4, 4, lead, pd=pd)
        assert miso == want and mosi == MOSI_DATA, \
            f"lead {lead} PD {pd}: MISO {[hex(b) for b in miso]}, want {[hex(b) for b in want]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_spi_target_partial_and_foreign(dut):
    """CS rise mid-byte: cause 2 loss (lp at S + 1, no entry) and MISO released at S + 1.
    SCK and MOSI traffic with CS high (another target): no entry, MISO not driven."""
    pads, mon = await boot(dut, target_src(0), {"pv": lambda: sig(chan(dut, 0), "pv"), "lp": lambda: sig(chan(dut, 0), "lp")},
                           host_oe=0x1C, host_val=1 << 2)
    link = Link(dut, pads, mon, 0x00FF, 15, 6)
    await until_commit(dut, mon, is_ch(3), settle=6)
    await link.write((WRITE << 6) | 1, [0x00])
    # Foreign traffic: two bytes with CS held high.
    e_a = mon.e
    await spi_frame(dut, pads, mon, 0, [0xA7, 0x19], 3, 3, 6, cs_up=False,
                    pins=(9, SCK, MOSI, MISO))  # "CS" on uio1: ours (uio2) stays high
    assert not mon.rises("pv", e_a) and all(mon.oe(e, MISO) == 0 for e in range(e_a, mon.e)), \
        "traffic with CS high made an entry or drove MISO"
    # Our frame: 5 bits, then CS rises mid-byte.
    set_uio(pads, CS, 0)
    await tick(dut, 6)
    for b in (1, 0, 1, 1, 0):
        set_uio(pads, MOSI, b)
        await tick(dut, 2)
        set_uio(pads, SCK, 1)
        await tick(dut, 3)
        set_uio(pads, SCK, 0)
        await tick(dut, 2)
    set_uio(pads, CS, 1)
    e_up = mon.e
    await tick(dut, 8)
    assert mon.oe(e_up + 2, MISO) == 1 and mon.oe(e_up + 3, MISO) == 0, "MISO not released at S + 1"
    # U3: partial units are removed (section 2); CS rise mid-byte is a cause 2 loss (3.1).
    assert not mon.rises("pv", e_a) and mon.rises("lp", e_a) == [e_up + 3], \
        f"pv {mon.rises('pv', e_a)} lp {mon.rises('lp', e_a)}: want no entry, loss at X_L = {e_up + 3}"
    v, _ = await link.reply(1, cmd=(CHSTAT << 6) | 0)
    assert v == 0x80, f"CHSTAT {v:#x}: want 0x80 (lp = 1, queue empty)"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")
async def test_spi_fb_reply(dut):
    """ch_spi_fb_reply.asm: reply byte k+1 = dmem[MOSI byte k] made by the core (FB = 1).
    SCK high of the last bit of each byte = 9 clocks and SCK low = 5 passes (section 1 rules).
    High 8: the PUSH comes after the FB load point; the peek saw an empty FIFO, so byte k+1
    is the idle unit 0xFF and each reply goes out one byte late (D1). Low 4: bit 0 of each
    later byte reaches the pad at the next sampling edge, so the controller latches the last
    bit of the byte before (MSB of byte k = LSB of byte k-1)."""
    table = [(0x3D * i + 0x11) & 0xFF for i in range(256)]
    mosi = [0x05, 0xE2, 0x7F, 0x90, 0x2B]
    want = [0x5A] + [table[b] for b in mosi[:-1]]
    late = [0x5A, 0xFF] + [table[b] for b in mosi[:-2]]
    low4 = [want[0]] + [(want[k] & 0x7F) | ((want[k - 1] & 1) << 7) for k in range(1, 5)]
    assert low4 != want, "fixture: low 4 pattern equals the pass pattern"
    for high, low, exp in ((9, 5, want), (8, 5, late), (9, 4, low4)):
        await reset(dut)
        pads = Pads(dut)
        pads.drive(host_oe=0x1C, host_val=1 << 2)
        await load_dmem_pads(dut, pads, table)
        await load(dut, pads, asm(listing("ch_spi_fb_reply.asm")))
        mon = Mon(dut)
        await until_commit(dut, mon, is_ch(4), settle=10)
        bits = []
        # Byte by byte: the last bit of each byte has the long high (h1), others 3.
        base_bits = msb_bits(mosi)
        set_uio(pads, CS, 0)
        await tick(dut, 8)
        for j, b in enumerate(base_bits):
            set_uio(pads, MOSI, b)
            await tick(dut, low)
            set_uio(pads, SCK, 1)
            n = mon.e
            await tick(dut, high if j % 8 == 7 else 3)
            bits.append(mon.pad(n - 1, MISO))
            set_uio(pads, SCK, 0)
        await tick(dut, 4)
        set_uio(pads, CS, 1)
        await tick(dut, 4)
        got = to_bytes(bits)
        assert got == exp, f"high {high} low {low}: MISO {[hex(b) for b in got]}, want {[hex(b) for b in exp]}"
        mon.stop()
        pads.stop()


async def spi_target_model(dut, pads, mon, mode, miso, stop):
    """TB target on the chip's CS (10), SCK (11), MOSI (12) pads; drives MISO (uio5)."""
    cpol, cpha = mode >> 1, mode & 1
    bits = msb_bits(miso)
    got, j = [], 0
    pads.drive(host_oe=pads.host_oe | (1 << 5))
    last = mon.e
    while not stop[0]:
        await tick(dut)
        e = mon.e
        for r in range(last + 1, e + 1):
            cs_fall = mon.pad(r, CS) == 0 and mon.pad(r - 1, CS) == 1
            if cs_fall:
                j = 0
                if not cpha:
                    set_uio(pads, MISO, bits[0])
            if mon.pad(r, CS) == 0 and mon.pad(r, SCK) != mon.pad(r - 1, SCK):
                leading = mon.pad(r, SCK) != cpol
                if leading == (not cpha):            # sampling edge: MOSI from the row before
                    got.append(mon.pad(r - 1, MOSI))
                    j += 1
                elif j < len(bits) and (cpha or j > 0):  # launch edge
                    set_uio(pads, MISO, bits[j])
        last = e
    return got


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_controller(dut):
    """ch_spi_controller.asm, modes 0..3: B = 3 passes, B = 2 is the expected setup failure
    (MOSI launches 4 clocks after the loopback sampling edge, setup = (2B - 4) clocks). With
    setup 0 the target latches each bit before it changes: bit 0 is right (it goes out at the
    start), each later sample is the bit before."""
    mosi = [0x96, 0x0F, 0xE1, 0x3B]
    miso = [0xC7, 0x52, 0x18, 0xAD]
    for mode in range(4):
        for b, ok in ((3, True), (2, False)):
            src = (listing("ch_spi_controller.asm")
                   .replace(".equ SCKU,  0x55", f".equ SCKU,  {0xAA if mode >> 1 else 0x55:#x}")
                   .replace(".equ SCKRS, 0x41", f".equ SCKRS, {0x49 if mode >> 1 else 0x41:#x}")
                   .replace(".equ EDGE,  0x67", f".equ EDGE,  {EDGE[mode]:#x}")
                   .replace(".equ B,     3", f".equ B,     {b}"))
            await reset(dut)
            pads = Pads(dut)
            await load_dmem_pads(dut, pads, mosi)
            await load(dut, pads, asm(src))
            dp = dut.DUT.datapath
            mon = Mon(dut, {"st": lambda: int(dp.op_word.value) if int(dp.do_start.value) or int(dp.do_defer.value) else None})
            link = Link(dut, pads, mon, 0x00FF, 15, 6)
            stop = [False]
            model = cocotb.start_soon(spi_target_model(dut, pads, mon, mode, miso, stop))
            await until_commit(dut, mon, lambda w: w == 0x4000, timeout=4000, settle=8)
            stop[0] = True
            got_bits = await model
            got_mosi = to_bytes(got_bits)
            got_miso = []
            while (await link.reply(1, cmd=STATUS << 6))[0] & 1:
                got_miso.append((await link.reply(1, cmd=(READ << 6) | 0))[0])
            tag = f"mode {mode} B={b}"
            assert got_miso == miso, f"{tag}: MISO into the queue {[hex(x) for x in got_miso]}"
            # CS by PSET: high, low, high; each pad change at the PSET execute edge S (the
            # core pad flop; docs/isa.md: execute of a timed op is do_start / do_defer), no other.
            ps = [e + 1 for e, r in enumerate(mon.rows) if r["st"] is not None and r["st"] >> 12 == 1
                  and (r["st"] >> 9) & 7 == 5]
            cs_ch = mon.changes(lambda e: mon.pad(e, CS))
            assert len(ps) == 3 and cs_ch == ps, f"{tag}: CS changes {cs_ch}, PSET execute edges {ps}"
            # SCK idles at CPOL while CS is high (from the CTL start pad edge A + 2); 64 edges in the frame.
            cpol = mode >> 1
            a = mon.commits(is_ch(3))[0]
            idle = [e for e in list(range(a + 2, cs_ch[1])) + list(range(cs_ch[2], mon.e)) if mon.pad(e, SCK) != cpol]
            assert not idle, f"{tag}: SCK not at CPOL {cpol} with CS high at edges {idle[:6]}"
            n_sck = len([e for e in mon.changes(lambda e: mon.pad(e, SCK)) if cs_ch[1] <= e < cs_ch[2]])
            assert n_sck == 64, f"{tag}: {n_sck} SCK edges in the frame, want 64"
            bits = msb_bits(mosi)
            want = mosi if ok else to_bytes(bits[:1] + bits[:-1])
            assert got_mosi == want, f"{tag}: MOSI at the target {[hex(x) for x in got_mosi]}, want {[hex(x) for x in want]}"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_two_targets_and_host(dut):
    """Two SPI targets and the host link at once. Target A = example 1 channels (ch0/ch1, CS uio2,
    SCK uio3, MOSI uio4, MISO uio5). Target B: ch4/ch5, CS uio0, SCK uio1, MOSI uio7, MISO uo4.
    Link: data uo0..uo3 (n = 4), strobe uo7, toggle uio6. Frames of A and B overlap in time."""
    src = listing("ch_spi_target.asm")
    a = "    LDI  R1, 0x03\n    LDI  R2, 0x01\n    CTL  R1, R2"
    assert a in src
    src = src.replace("LDI  R1, 0xFF        # link mask uo0..uo7", "LDI  R1, 0x0F")
    src = src.replace("LDI  R3, 0xFE        # strobe pin 15, enable, toggle uio6", "LDI  R3, 0x7E")
    src = src.replace(a, """    LDI  R3, 0
    LDI  R1, 0x9F
    LDI  R2, 0x98
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x80
    CFGB R1, R2, R3
    LDI  R1, 0x94
    LDI  R2, 0xB8
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0xA9
    CFGB R1, R2, R3
    LDI  R1, 0x33
    LDI  R2, 0x01
    CTL  R1, R2""")
    pads, mon = await boot(dut, src, host_oe=0x9F, host_val=(1 << 2) | 1)
    link = Link(dut, pads, mon, 0x0F, 7, 6)
    await until_commit(dut, mon, is_ch(3), settle=6)
    ma, mb = [0x35, 0xCA, 0x0E], [0x9B, 0x61, 0xF4]
    for b in ma:
        await link.write((WRITE << 6) | 1, [b])
    for b in mb:
        await link.write((WRITE << 6) | 5, [b])
    da, db = [0x12, 0xEF, 0x70], [0x8C, 0x03, 0x5D]
    fa = cocotb.start_soon(spi_frame(dut, pads, mon, 0, da, 3, 3, 8))
    await tick(dut, 11)
    fb = cocotb.start_soon(spi_frame(dut, pads, mon, 0, db, 4, 3, 7, pins=(8, 9, 15, 4)))
    st = (await link.reply(1, cmd=STATUS << 6))[0]
    # READ and WRITE while both frames run.
    while not (await link.reply(1, cmd=STATUS << 6))[0] & 1:   # first A byte in the queue
        pass
    r0 = (await link.reply(1, cmd=(READ << 6) | 0))[0]
    await link.write((WRITE << 6) | 5, [0x77])
    assert not fa.done() and not fb.done(), "fixture: READ/WRITE not during the frames"
    ra, rb = to_bytes(await fa), to_bytes(await fb)
    await tick(dut, 10)
    assert ra == ma and rb == mb, f"MISO A {[hex(x) for x in ra]} B {[hex(x) for x in rb]}"
    # B's last load point only peeks 0x77 (D1): it stays in the FIFO, no UR.
    v = (await link.reply(1, cmd=(CHSTAT << 6) | 5))[0]
    assert v == 0x21, f"CHSTAT 5 after the frame {v:#x}: want not full, count 1"
    got = {0: [r0]}
    for c in (0, 4):
        got.setdefault(c, [])
        while (await link.reply(1, cmd=STATUS << 6))[0] & (1 << c):
            got[c].append((await link.reply(1, cmd=(READ << 6) | c))[0])
    assert got[0] == da and got[4] == db, f"MOSI A {got[0]} B {got[4]}"
    assert st & 0x22 == 0x22, f"STATUS during the frames {st:#x}: TX FIFOs not full"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_uart_example(dut):
    """ch_spi_uart.asm: an SPI frame, a UART byte in (uio1) and a UART byte out (uo4) at once."""
    from test_chan import send_order, uart_send
    pads, mon = await boot(dut, listing("ch_spi_uart.asm"), host_oe=0x1E, host_val=(1 << 2) | (1 << 1))
    dut._mon = mon
    link = Link(dut, pads, mon, 0x0F, 15, 6)
    await until_commit(dut, mon, is_ch(3), settle=6)
    await link.write((WRITE << 6) | 1, [0xE4])
    await link.write((WRITE << 6) | 1, [0x2D])
    w = await link.write((WRITE << 6) | 3, [0x96])
    tx_from = w + 3 + 2
    spi = cocotb.start_soon(spi_frame(dut, pads, mon, 0, [0x71, 0xB8], 3, 3, 8))
    await uart_send(dut, pads, 9, [0] + send_order(0x4B, 8, 0) + [1, 1], 16)
    miso = to_bytes(await spi)
    await tick(dut, 200)
    assert miso == [0xE4, 0x2D], f"SPI MISO {miso}"
    got = {}
    for c in (0, 2):
        got[c] = []
        while (await link.reply(1, cmd=STATUS << 6))[0] & (1 << c):
            got[c].append((await link.reply(1, cmd=(READ << 6) | c))[0])
    assert got == {0: [0x71, 0xB8], 2: [0x4B]}, f"host reads {got}"
    # UART TX: the entry is there at S + 2; start bit at P + 2 (push into idle).
    frame = [0] + send_order(0x96, 8, 0) + [1]
    for k, bit in enumerate(frame):
        e = tx_from + 2 + 16 * k
        assert mon.pad(e, 4) == bit and mon.pad(e + 15, 4) == bit, f"UART TX bit {k} at {e}: {mon.pad(e, 4)}"
    assert mon.pad(tx_from + 1, 4) == 1, "UART TX start bit early"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_target_multiframe(dut):
    """D1 regression (one byte per frame). Host WRITE 1 = 0xB1, 0x4E, 0x07; frames with MOSI
    0x5A, 0xC3, 0x81, 0x3C. The load point at the end of each frame only peeks, so CS high
    loses nothing: MISO 0xB1, 0x4E, 0x07, 0xFF; CHSTAT 1 after each frame 0x22, 0x21, 0x20,
    0x60 (UR at the first rise of frame 4); READ 0 x 4 = the MOSI bytes. Mode 0, mode 0 with
    FB = 1 (SCK low 5), mode 1."""
    for mode, fb in ((0, False), (0, True), (1, False)):
        tag = f"mode {mode} FB {int(fb)}"
        pads, mon = await boot(dut, target_src(mode, fb=fb), host_oe=0x1C, host_val=(1 << 2) | ((mode >> 1) << 3))
        link = Link(dut, pads, mon, 0x00FF, 15, 6)
        await until_commit(dut, mon, is_ch(3), settle=6)
        for b in (0xB1, 0x4E, 0x07):
            await link.write((WRITE << 6) | 1, [b])
        await tick(dut, 6)
        got, st = [], []
        for m in MOSI_DATA:
            got += to_bytes(await spi_frame(dut, pads, mon, mode, [m], 3, 5 if fb else 3, 8))
            await tick(dut, 6)
            st.append((await link.reply(1, cmd=(CHSTAT << 6) | 1))[0])
        reads = [(await link.reply(1, cmd=(READ << 6) | 0))[0] for _ in range(4)]
        assert got == [0xB1, 0x4E, 0x07, 0xFF], f"{tag}: MISO {[hex(b) for b in got]}"
        assert st == [0x22, 0x21, 0x20, 0x60], f"{tag}: CHSTAT {[hex(b) for b in st]}"
        assert reads == MOSI_DATA, f"{tag}: READ {[hex(b) for b in reads]}"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")
async def test_spi_target_late_push(dut):
    """D1: FIFO = 0xB1 only. A 2-byte frame; the host entry 0xA3 lands after the load point of
    byte 2 (which peeked an empty FIFO) and before the first MODE edge of byte 2. Byte 2 = 0xFF
    (idle unit), UR = 1, and 0xA3 stays: CHSTAT 0x61. The next frame sends 0xA3 whole.
    Load point: sampling edge 8, or with FB = 1 the opposite edge after it. Modes 0 and 1."""
    for mode, fb in ((0, False), (0, True), (1, False)):
        tag = f"mode {mode} FB {int(fb)}"
        pads, mon = await boot(dut, target_src(mode, fb=fb), host_oe=0x1C, host_val=1 << 2)
        link = Link(dut, pads, mon, 0x00FF, 15, 6)
        await until_commit(dut, mon, is_ch(3), settle=6)
        await link.write((WRITE << 6) | 1, [0xB1])
        await tick(dut, 6)
        set_uio(pads, CS, 0)
        await tick(dut, 8)
        got, entry = [], None
        for j, b in enumerate(msb_bits([0x96, 0x3C])):
            set_uio(pads, MOSI, b)
            if mode == 0:
                await tick(dut, 1)
            else:
                set_uio(pads, SCK, 1)           # mode 1: launch edge, then the sampling fall
                await tick(dut, 3)
            if j == 8:
                assert entry is not None and mon.e > entry, f"{tag}: fixture: entry not before sampling edge 9"
            set_uio(pads, SCK, 1 - mode)
            r = load_pt = mon.e
            got.append(mon.pad(r - 1, MISO))
            await tick(dut, 3)
            if mode == 0:
                set_uio(pads, SCK, 0)
                load_pt = mon.e if fb else r
                await tick(dut, 4 if fb else 2)
            if j == 7:
                last = await link.write((WRITE << 6) | 1, [0xA3])
                entry = last + 5                    # host entry at S + 2
                assert entry > load_pt + 3, f"{tag}: fixture: entry not after the load point"
                while mon.e < entry + 1:
                    await tick(dut)
        await tick(dut, 4)
        set_uio(pads, CS, 1)
        await tick(dut, 8)
        assert to_bytes(got) == [0xB1, 0xFF], f"{tag}: MISO {[hex(b) for b in to_bytes(got)]}, want 0xb1, 0xff"
        v = (await link.reply(1, cmd=(CHSTAT << 6) | 1))[0]
        assert v == 0x61, f"{tag}: CHSTAT {v:#x}: want UR, not full, count 1"
        bits = await spi_frame(dut, pads, mon, mode, [0x5C], 3, 3, 8)
        assert to_bytes(bits) == [0xA3], f"{tag}: next frame MISO {[hex(b) for b in to_bytes(bits)]}, want 0xa3 whole"
        v = (await link.reply(1, cmd=(CHSTAT << 6) | 1))[0]
        assert v == 0x20, f"{tag}: CHSTAT after the next frame {v:#x}"
        mon.stop()
        pads.stop()


@cocotb.test()
async def test_spi_target_pads_only(dut):
    """Gate-level safe: pads only, no internal handle. ch_spi_target.asm, mode 0, 6T: host
    WRITE 1 x 2, a 2-byte frame, STATUS, READ 0 x 2. MISO is released with CS high."""
    await reset(dut)
    pads = Pads(dut)
    pads.drive(host_oe=0x1C, host_val=1 << 2)
    await load(dut, pads, asm(listing("ch_spi_target.asm")))
    mon = Mon(dut, pads_only=True)
    link = Link(dut, pads, mon, 0x00FF, 15, 6)
    await tick(dut, 120)                        # setup: fixed wait, about 25 ops
    tx, rx = [0xB1, 0x4E], [0x5A, 0xC3]
    for b in tx:
        await link.write((WRITE << 6) | 1, [b])
    await tick(dut, 6)
    assert mon.oe(mon.e, MISO) == 0, "MISO driven with CS high"
    miso = to_bytes(await spi_frame(dut, pads, mon, 0, rx, 3, 3, 8))
    await tick(dut, 8)
    assert miso == tx, f"MISO {[hex(b) for b in miso]}, want {[hex(b) for b in tx]}"
    assert mon.oe(mon.e, MISO) == 0, "MISO not released after CS rose"
    st = (await link.reply(1, cmd=STATUS << 6))[0]
    assert st & 3 == 3, f"STATUS {st:#x}: want ch0 not empty, ch1 not full"
    got = [(await link.reply(1, cmd=(READ << 6) | 0))[0] for _ in rx]
    assert got == rx, f"READ {[hex(b) for b in got]}, want {[hex(b) for b in rx]}"
    st = (await link.reply(1, cmd=STATUS << 6))[0]
    assert st & 1 == 0, f"STATUS {st:#x}: ch0 queue not empty after the reads"
    mon.stop()
    pads.stop()
