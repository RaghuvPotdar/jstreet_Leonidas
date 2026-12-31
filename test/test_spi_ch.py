# SPDX-License-Identifier: Apache-2.0
"""SPI on channels and the section 8 example listings (docs/channels.md section 9: SPI).

Bench models (zero-delay RTL, so the analog margins are modelled in clocks):
- TB controller: drives CS/SCK/MOSI at e0 + 1 ns. A skew moves every edge of one pin by
  -1, 0 or +1 clock against the other pins (the chip sees that pin early or late). It
  latches MISO at its nominal sampling edge n from the pad row n - 1: one clock stands for
  t_in + t_out + t_su (section 5, full-duplex ceiling).
- TB target (for the chip as controller): latches MOSI at a SCK pad edge from the row
  before the edge (setup > 0), drives MISO 1 clock after its launch edge (bench output delay).
"""

import os
import random
from pathlib import Path

import cocotb

from chtb import HostLink, Mon, chan, is_ch, set_uio, sig, tick, until_commit
from test_rx import Pads, asm, load, load_dmem_pads, reset

ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"
CS, SCK, MOSI, MISO = 10, 11, 12, 13
EDGE = {0: 0x67, 1: 0xA7, 2: 0xA7, 3: 0x67}  # CFGB Rp: MODE = the sampling edge, MSB first, N = 8

GL = os.environ.get("GATES") == "yes"  # same convention as test_rx.py


def listing(name):
    return (ASM / name).read_text(encoding="utf-8")


def target_src(mode, pd=False, fb=False, nmiso=4):
    s = listing("ch_spi_target.asm").replace("LDI  R1, 0x67", f"LDI  R1, {EDGE[mode]:#x}")
    s = s.replace(".equ NMISO, 4", f".equ NMISO, {nmiso}")
    if pd or fb:
        a = "    LDI  R2, 0x29        # ch1, IL = 1, TX\n    CFGB R1, R2, R3\n"
        assert a in s
        rd = (0x02 if pd else 0) | (0x10 if fb else 0)
        s = s.replace(a, f"    LDI  R2, 0x29\n    LDI  R3, {rd:#x}\n    CFGB R1, R2, R3\n    LDI  R3, 0\n")
    return s


async def sboot(dut, src, dmem=(), probes=None, host_oe=0, host_val=0, pads_only=False):
    """Reset, load dmem (the TX bytes) and the program, with uio6 high from reset (6.1); then the
    monitor and the push link host model (R = 4, the listings' CTL). Returns (pads, mon, hl, task)."""
    await reset(dut)
    pads = Pads(dut)
    oe, val = host_oe | 1 << 6, host_val | 1 << 6
    pads.drive(host_oe=oe, host_val=val)
    if dmem:
        await load_dmem_pads(dut, pads, list(dmem))
    await load(dut, pads, asm(src))
    pads.drive(host_oe=oe, host_val=val)       # the dmem loader releases uio[1:0]
    mon = Mon(dut, probes, pads_only=pads_only)
    hl = HostLink(4)
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    return pads, mon, hl, task


def host_bytes(hl, ch):
    return [b for m in hl.taken() if m["ch"] == ch for b in m["bytes"]]


async def host_wait(dut, hl, ch, n, timeout=3000):
    """Host bytes of channel ch once it has n of them, or what it has after the timeout."""
    for _ in range(timeout):
        if len(host_bytes(hl, ch)) >= n:
            break
        await tick(dut)
    return host_bytes(hl, ch)


def no_loss(hl, tag):
    bad = [(m["status"], m.get("ch"), m.get("loss")) for m in hl.msgs if m["status"] != "taken" or m["loss"]]
    assert not bad, f"{tag}: link messages not taken or with a loss: {bad}"


def stop(*xs):
    for x in xs:
        x.cancel() if hasattr(x, "cancel") else x.stop()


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
    src = target_src(mode, pd, nmiso=len(miso))
    cpol = mode >> 1
    pads, mon, hl, task = await sboot(dut, src, miso, host_oe=0x1C, host_val=(1 << 2) | (cpol << 3))
    await until_commit(dut, mon, is_ch(3), settle=6)
    bits = await spi_frame(dut, pads, mon, mode, mosi, h1, h2, lead, skew=skew)
    got_mosi = await host_wait(dut, hl, 0, len(mosi))
    await tick(dut, 40)
    got_mosi = host_bytes(hl, 0)
    no_loss(hl, f"mode {mode}")
    stop(task, mon, pads)
    return to_bytes(bits), got_mosi


MISO_DATA = [0xB1, 0x4E, 0x07, 0xD8]
MOSI_DATA = [0x5A, 0xC3, 0x81, 0x3C]


@cocotb.test(skip=GL, timeout_time=4000, timeout_unit="sec")
async def test_spi_target_modes(dut):
    """ch_spi_target.asm, modes 0..3 full duplex. Period 6T passes with every skew pattern
    (each pin -1 and +1, and random per-pin -1/0/+1); 5T passes without skew, fails with
    SCK 1 clock late (section 1), and is only reported with the other skews; 4T is the expected failure: MISO launched on sampling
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
            bits = msb_bits(MISO_DATA)
            late = to_bytes(bits[:1] + bits[:-1])
            if sk == "sck+1":  # section 1: SCK 1 clock late fails in all four modes, MISO one sample late
                assert (miso, mosi) == (late, MOSI_DATA), f"mode {mode} 5T SCK late: MISO {[hex(b) for b in miso]}"
            if sk == "-":
                assert ok, f"mode {mode} 5T without skew must pass"
        miso, mosi = await target_case(dut, mode, MISO_DATA, MOSI_DATA, 2, 2, 8)
        assert mosi == MOSI_DATA, f"mode {mode} 4T: MOSI must still be received {mosi}"
        assert miso == late, f"mode {mode} 4T: MISO {[hex(b) for b in miso]}, want one sample late {[hex(b) for b in late]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_spi_target_cs_lead(dut):
    """CS fall to the first sampling edge (shared MISO): bit 0 is on the pad at A + 2 =
    CS e0 + 4, latched from row lead - 1: lead 5 passes; lead 4 latches IL (1): the channel
    owns the pad one clock before bit 0 (0x4E -> 0xCE); lead 3 latches the undriven pad (core value 0) (0xB1 -> 0x31). PD puts bit 0 on the pad before CS falls:
    lead 3 passes."""
    bad = [MISO_DATA[0] & 0x7F] + MISO_DATA[1:]
    low = [0x4E, 0x35, 0x07, 0xD8]  # the first bit is not IL
    for lead, pd, data, want in ((5, False, MISO_DATA, MISO_DATA), (5, False, low, low), (4, False, low, [0xCE] + low[1:]),
                                 (3, False, MISO_DATA, bad), (3, True, MISO_DATA, MISO_DATA)):
        miso, mosi = await target_case(dut, 0, data, MOSI_DATA, 4, 4, lead, pd=pd)
        assert miso == want and mosi == MOSI_DATA, \
            f"lead {lead} PD {pd}: MISO {[hex(b) for b in miso]}, want {[hex(b) for b in want]}"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_spi_target_partial_and_foreign(dut):
    """CS rise mid-byte: cause 2 loss (lp at S + 1, no entry) and MISO released at S + 1.
    SCK and MOSI traffic with CS high (another target): no entry, MISO not driven. The host
    gets one ch0 message: loss 1, count 0 (section 6)."""
    pads, mon, hl, task = await sboot(dut, target_src(0, nmiso=1), [0x00],
                                      {"pv": lambda: sig(chan(dut, 0), "pv"), "lp": lambda: sig(chan(dut, 0), "lp")},
                                      host_oe=0x1C, host_val=1 << 2)
    await until_commit(dut, mon, is_ch(3), settle=6)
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
    await tick(dut, 400)                     # past the link quiet time W = 256
    got = [(m["status"], m["ch"], m["loss"], m["count"]) for m in hl.msgs]
    assert got == [("taken", 0, 1, 0)], f"link messages {got}: want one ch0 loss message, count 0"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")
async def test_spi_fb_reply(dut):
    """ch_spi_fb_reply.asm: reply byte k+1 = dmem[MOSI byte k] made by the core (FB = 1).
    SCK high of the last bit of each byte = 10 clocks and SCK low = 5 passes (section 1 rules;
    10 = 9 + 1 for the CH stage: RCV and PUSH reach the channel one clock later).
    High 9: the PUSH comes after the FB load point; the peek saw an empty FIFO, so byte k+1
    is the idle unit 0xFF and each reply goes out one byte late (D1). Low 4: bit 0 of each
    later byte reaches the pad at the next sampling edge, so the controller latches the last
    bit of the byte before (MSB of byte k = LSB of byte k-1)."""
    table = [(0x3D * i + 0x11) & 0xFF for i in range(256)]
    mosi = [0x05, 0xE2, 0x7F, 0x90, 0x2B]
    want = [0x5A] + [table[b] for b in mosi[:-1]]
    late = [0x5A, 0xFF] + [table[b] for b in mosi[:-2]]
    low4 = [want[0]] + [(want[k] & 0x7F) | ((want[k - 1] & 1) << 7) for k in range(1, 5)]
    assert low4 != want, "fixture: low 4 pattern equals the pass pattern"
    for high, low, exp in ((10, 5, want), (9, 5, late), (10, 4, low4)):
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
    """TB target on the chip's CS (10), SCK (11), MOSI (12) pads; drives MISO (uio5) 1 clock after
    the launch edge (a real device has an output delay: a chip that samples on the launch edge fails)."""
    cpol, cpha = mode >> 1, mode & 1
    bits = msb_bits(miso)
    got, j = [], 0
    pads.drive(host_oe=pads.host_oe | (1 << 5))
    last, late = mon.e, None
    while not stop[0]:
        await tick(dut)
        if late is not None:
            set_uio(pads, MISO, late)
            late = None
        e = mon.e
        for r in range(last + 1, e + 1):
            cs_fall = mon.pad(r, CS) == 0 and mon.pad(r - 1, CS) == 1
            if cs_fall:
                j = 0
                if not cpha:
                    late = bits[0]
            if mon.pad(r, CS) == 0 and mon.pad(r, SCK) != mon.pad(r - 1, SCK):
                leading = mon.pad(r, SCK) != cpol
                if leading == (not cpha):            # sampling edge: MOSI from the row before
                    got.append(mon.pad(r - 1, MOSI))
                    j += 1
                elif j < len(bits) and (cpha or j > 0):  # launch edge
                    late = bits[j]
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
            dp = dut.DUT.datapath
            pads, mon, hl, task = await sboot(dut, src, mosi, {"st": lambda: int(dp.op_word.value)
                                              if int(dp.do_start.value) or int(dp.do_defer.value) else None})
            stop_m = [False]
            model = cocotb.start_soon(spi_target_model(dut, pads, mon, mode, miso, stop_m))
            await until_commit(dut, mon, lambda w: w == 0x4000, timeout=4000, settle=8)
            stop_m[0] = True
            got_bits = await model
            got_mosi = to_bytes(got_bits)
            got_miso = await host_wait(dut, hl, 0, len(miso))
            tag = f"mode {mode} B={b}"
            assert got_miso == miso, f"{tag}: MISO to the host {[hex(x) for x in got_miso]}"
            no_loss(hl, tag)
            # CS by PSET: high, low, high; each pad change at the PSET execute edge S (the
            # core pad flop; docs/isa.md: execute of a timed op is do_start / do_defer), no other.
            ps = [e + 1 for e, r in enumerate(mon.rows) if r["st"] is not None and r["st"] >> 12 == 1
                  and (r["st"] >> 9) & 7 == 5]
            cs_ch = mon.changes(lambda e: mon.pad(e, CS))
            assert len(ps) == 3 and cs_ch == ps, f"{tag}: CS changes {cs_ch}, PSET execute edges {ps}"
            # SCK idles at CPOL while CS is high (from the CTL start pad edge A + 2); 64 edges in the frame.
            cpol = mode >> 1
            a = mon.commits(is_ch(3))[0] + 1    # A = channel edge Q = CTL commit + 1
            idle = [e for e in list(range(a + 2, cs_ch[1])) + list(range(cs_ch[2], mon.e)) if mon.pad(e, SCK) != cpol]
            assert not idle, f"{tag}: SCK not at CPOL {cpol} with CS high at edges {idle[:6]}"
            n_sck = len([e for e in mon.changes(lambda e: mon.pad(e, SCK)) if cs_ch[1] <= e < cs_ch[2]])
            assert n_sck == 64, f"{tag}: {n_sck} SCK edges in the frame, want 64"
            bits = msb_bits(mosi)
            want = mosi if ok else to_bytes(bits[:1] + bits[:-1])
            assert got_mosi == want, f"{tag}: MOSI at the target {[hex(x) for x in got_mosi]}, want {[hex(x) for x in want]}"
            stop(task, mon, pads)


def push_of(c):
    """PUSH to channel c with l = 1 (fn 010, a = c, [3] l)."""
    return lambda w: w >> 12 == 0xF and w & 7 == 2 and (w >> 9) & 7 == c and (w >> 3) & 1


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_two_targets_and_host(dut):
    """Two SPI targets and the push link at once. Target A = example 1 channels (ch0/ch1, CS uio2,
    SCK uio3, MOSI uio4, MISO uio5). Target B: ch4/ch5, CS uio0, SCK uio1, MOSI ui_in0, MISO uo4.
    Link: uo0..uo3, toggle uio7, ready uio6. Frames of A and B overlap in time, and the host gets
    the first A byte while both frames still run. The MISO bytes are queued before the start:
    B gets one more (0x77). B's last load point only peeks 0x77 (D1): it stays, no UR."""
    ma, mb = [0x35, 0xCA, 0x0E], [0x9B, 0x61, 0xF4]
    src = target_src(0, nmiso=3)
    a = "    LDI  R1, 0x03\n    LDI  R2, 0x41"
    assert a in src
    src = src.replace(a, """    LDI  R1, 0x90        # CPIN uio1 (9), DPIN ui_in0
    LDI  R2, 0x98        # ch4, GE, GPIN uio0 (8)
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x80
    CFGB R1, R2, R3
    LDI  R1, 0x94        # CPIN uio1, DPIN uo4
    LDI  R2, 0xB8        # ch5, GE, GPIN uio0
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0xA9
    CFGB R1, R2, R3
    LDI  R6, 4
b:
    LD   R4, [R7]
    PUSH 5, R4, 0, 1
    DJNZ R6, b
    LDI  R1, 0x33
    LDI  R2, 0x41""")
    probes = {"ur": lambda: sig(chan(dut, 5), "ur"), "fc": lambda: sig(chan(dut, 5), "fc")}
    pads, mon, hl, task = await sboot(dut, src, ma + mb + [0x77], probes, host_oe=0x1F, host_val=(1 << 2) | 1)
    c = (await until_commit(dut, mon, is_ch(3), settle=6))[0]
    while mon.e < c + 260:                      # past the link quiet time W = 256 (section 5)
        await tick(dut)
    da, db = [0x12, 0xEF, 0x70], [0x8C, 0x03, 0x5D]
    fa = cocotb.start_soon(spi_frame(dut, pads, mon, 0, da, 3, 3, 8))
    await tick(dut, 11)
    fb = cocotb.start_soon(spi_frame(dut, pads, mon, 0, db, 4, 3, 7, pins=(8, 9, 0, 4)))
    while not host_bytes(hl, 0) and not fa.done():
        await tick(dut)
    assert host_bytes(hl, 0) and not fa.done() and not fb.done(), "first A byte not at the host during the frames"
    ra, rb = to_bytes(await fa), to_bytes(await fb)
    await tick(dut, 10)
    assert ra == ma and rb == mb, f"MISO A {[hex(x) for x in ra]} B {[hex(x) for x in rb]}"
    r = mon.rows[mon.e]
    assert (r["ur"], r["fc"]) == (0, 1), f"ch5 after the frame: UR {r['ur']} count {r['fc']}, want 0, 1"
    got = {ch: await host_wait(dut, hl, ch, 3) for ch in (0, 4)}
    assert got == {0: da, 4: db}, f"MOSI to the host {got}"
    no_loss(hl, "two targets")
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_uart_example(dut):
    """ch_spi_uart.asm: an SPI frame, a UART byte in (uio1) and a UART byte out (uo4) at once.
    UART TX: the core pushes into the idle channel at P; channel edge Q = P + 1; start bit on the pad
    at Q + 2 = P + 3 (section 5)."""
    from test_chan import send_order, uart_send
    pads, mon, hl, task = await sboot(dut, listing("ch_spi_uart.asm"), [0xE4, 0x2D, 0x96],
                                      host_oe=0x1E, host_val=(1 << 2) | (1 << 1))
    dut._mon = mon
    await until_commit(dut, mon, is_ch(3), settle=6)
    spi = cocotb.start_soon(spi_frame(dut, pads, mon, 0, [0x71, 0xB8], 3, 3, 8))
    await uart_send(dut, pads, 9, [0] + send_order(0x4B, 8, 0) + [1, 1], 16)
    miso = to_bytes(await spi)
    await tick(dut, 200)
    assert miso == [0xE4, 0x2D], f"SPI MISO {miso}"
    got = {c: await host_wait(dut, hl, c, n) for c, n in ((0, 2), (2, 1))}
    assert got == {0: [0x71, 0xB8], 2: [0x4B]}, f"host bytes {got}"
    no_loss(hl, "spi uart")
    (p,) = mon.commits(push_of(3))
    frame = [0] + send_order(0x96, 8, 0) + [1]
    for k, bit in enumerate(frame):
        e = p + 3 + 16 * k
        assert mon.pad(e, 4) == bit and mon.pad(e + 15, 4) == bit, f"UART TX bit {k} at {e}: {mon.pad(e, 4)}"
    assert mon.pad(p + 2, 4) == 1, "UART TX start bit early"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_target_multiframe(dut):
    """D1 regression (one byte per frame). Queue 0xB1, 0x4E, 0x07 (dmem); frames with MOSI
    0x5A, 0xC3, 0x81, 0x3C. The load point at the end of each frame only peeks, so CS high
    loses nothing: MISO 0xB1, 0x4E, 0x07, 0xFF; ch1 (UR, count) after each frame (0, 2),
    (0, 1), (0, 0), (1, 0) (UR at the first rise of frame 4); the host gets the MOSI bytes.
    Mode 0, mode 0 with FB = 1 (SCK low 5), mode 1."""
    for mode, fb in ((0, False), (0, True), (1, False)):
        tag = f"mode {mode} FB {int(fb)}"
        probes = {"ur": lambda: sig(chan(dut, 1), "ur"), "fc": lambda: sig(chan(dut, 1), "fc")}
        pads, mon, hl, task = await sboot(dut, target_src(mode, fb=fb, nmiso=3), [0xB1, 0x4E, 0x07], probes,
                                          host_oe=0x1C, host_val=(1 << 2) | ((mode >> 1) << 3))
        await until_commit(dut, mon, is_ch(3), settle=6)
        got, st = [], []
        for m in MOSI_DATA:
            got += to_bytes(await spi_frame(dut, pads, mon, mode, [m], 3, 5 if fb else 3, 8))
            await tick(dut, 6)
            st.append((mon.rows[mon.e]["ur"], mon.rows[mon.e]["fc"]))
        reads = await host_wait(dut, hl, 0, 4)
        assert got == [0xB1, 0x4E, 0x07, 0xFF], f"{tag}: MISO {[hex(b) for b in got]}"
        assert st == [(0, 2), (0, 1), (0, 0), (1, 0)], f"{tag}: (UR, count) {st}"
        assert reads == MOSI_DATA, f"{tag}: host {[hex(b) for b in reads]}"
        no_loss(hl, tag)
        stop(task, mon, pads)


LATE_PUSH = """    LDI  R1, 1
    LDI  R2, 0
    LDI  R3, 0xC0        # WAIT type D on ch0 (the first MOSI byte), timeout 65,536
    WAIT R1, R2, R3
    LDI  R6, 4
d:
    DJNZ R6, d
    LDI  R4, 0xA3
    PUSH 1, R4, 0, 1
    HALT"""


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")
async def test_spi_target_late_push(dut):
    """D1: queue = 0xB1 only. A 2-byte frame; the core pushes 0xA3 after the first MOSI byte
    (WAIT type D on ch0), so it lands after the load point of byte 2 (which peeked an empty
    queue) and before the first MODE edge of byte 2. Byte 2 = 0xFF (idle unit), UR = 1, and
    0xA3 stays: (UR, count) = (1, 1). The next frame sends 0xA3 whole; UR stays until a CTL
    clear: (1, 0). Load point: sampling edge 8, or with FB = 1 the opposite edge after it.
    Modes 0 and 1."""
    for mode, fb in ((0, False), (0, True), (1, False)):
        tag = f"mode {mode} FB {int(fb)}"
        src = target_src(mode, fb=fb, nmiso=1)
        assert src.rstrip().endswith("HALT")
        src = src.rstrip()[:-len("HALT")].rstrip(" ") + LATE_PUSH + "\n"
        probes = {"ur": lambda: sig(chan(dut, 1), "ur"), "fc": lambda: sig(chan(dut, 1), "fc")}
        pads, mon, hl, task = await sboot(dut, src, [0xB1], probes, host_oe=0x1C, host_val=1 << 2)
        await until_commit(dut, mon, is_ch(3), settle=6)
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
                while not mon.commits(push_of(1), after=r):
                    await tick(dut)
                (p,) = mon.commits(push_of(1), after=r)
                entry = p + 1                                # flop entry at the channel edge Q = P + 1 (2.1)
                assert entry > load_pt + 3, f"{tag}: fixture: entry not after the load point"
                while mon.e < entry + 1:
                    await tick(dut)
        await tick(dut, 4)
        set_uio(pads, CS, 1)
        await tick(dut, 8)
        assert to_bytes(got) == [0xB1, 0xFF], f"{tag}: MISO {[hex(b) for b in to_bytes(got)]}, want 0xb1, 0xff"
        v = (mon.rows[mon.e]["ur"], mon.rows[mon.e]["fc"])
        assert v == (1, 1), f"{tag}: (UR, count) {v}: want (1, 1)"
        bits = await spi_frame(dut, pads, mon, mode, [0x5C], 3, 3, 8)
        assert to_bytes(bits) == [0xA3], f"{tag}: next frame MISO {[hex(b) for b in to_bytes(bits)]}, want 0xa3 whole"
        v = (mon.rows[mon.e]["ur"], mon.rows[mon.e]["fc"])
        assert v == (1, 0), f"{tag}: (UR, count) after the next frame {v}: want (1, 0)"
        reads = await host_wait(dut, hl, 0, 3)
        assert reads == [0x96, 0x3C, 0x5C], f"{tag}: host {[hex(b) for b in reads]}"
        no_loss(hl, tag)
        stop(task, mon, pads)


@cocotb.test()
async def test_spi_target_pads_only(dut):
    """Gate-level safe: pads only, no internal handle. ch_spi_target.asm, mode 0, 6T: MISO
    bytes from dmem, a 2-byte frame, the MOSI bytes at the host by the push link. MISO is
    released with CS high."""
    tx, rx = [0xB1, 0x4E], [0x5A, 0xC3]
    pads, mon, hl, task = await sboot(dut, target_src(0, nmiso=2), tx, host_oe=0x1C, host_val=1 << 2,
                                      pads_only=True)
    await tick(dut, 160)                        # setup: fixed wait, about 30 ops
    assert mon.oe(mon.e, MISO) == 0, "MISO driven with CS high"
    miso = to_bytes(await spi_frame(dut, pads, mon, 0, rx, 3, 3, 8))
    await tick(dut, 8)
    assert miso == tx, f"MISO {[hex(b) for b in miso]}, want {[hex(b) for b in tx]}"
    assert mon.oe(mon.e, MISO) == 0, "MISO not released after CS rose"
    await host_wait(dut, hl, 0, 2)
    await tick(dut, 40)
    assert host_bytes(hl, 0) == rx, f"host {[hex(b) for b in host_bytes(hl, 0)]}, want {[hex(b) for b in rx]}"
    no_loss(hl, "pads only")
    stop(task, mon, pads)


async def spi_bus_device(dut, pads, mon, cs, mode, replies, frames, stop, delay=1):
    """One TB device on a shared bus. It looks only at its own CS. Selected: it latches MOSI at each
    sampling edge from the row before the edge (the chip must drive it) and drives MISO (reply k in
    its frame k; None: a broadcast, it drives nothing) `delay` clocks after the launch edge at the pin,
    its output delay. Not selected: it drives nothing. frames: one entry per CS frame, its MOSI bits."""
    cpol, cpha = mode >> 1, mode & 1
    bits, j, last, late = [], 0, mon.e, []                   # late: (clock, level) still to drive
    while not stop[0]:
        await tick(dut)
        while late and late[0][0] <= mon.e:
            set_uio(pads, MISO, late.pop(0)[1])
        for r in range(last + 1, mon.e + 1):
            now, was = mon.pad(r, cs), mon.pad(r - 1, cs)
            if (was, now) == (1, 0):
                reply = replies[len(frames)]
                bits, j = msb_bits(reply or []), 0
                frames.append([])
                if reply:
                    pads.drive(host_oe=pads.host_oe | 1 << (MISO - 8))
                if reply and not cpha:
                    late = [(r + delay, bits[0])]
            elif (was, now) == (0, 1):
                late = []
                pads.drive(host_oe=pads.host_oe & ~(1 << (MISO - 8)))
            elif now == 0 and mon.pad(r, SCK) != mon.pad(r - 1, SCK):
                leading = mon.pad(r, SCK) != cpol
                if leading == (not cpha):                    # sampling edge
                    assert mon.oe(r - 1, MOSI) == 1, f"MOSI not driven at the sampling edge {r}"
                    frames[-1].append(mon.pad(r - 1, MOSI))
                    j += 1
                elif j < len(bits) and (cpha or j > 0):      # launch edge
                    late.append((r + delay, bits[j]))
        last = mon.e


SPI_MULTI = {"CPOL,  0": lambda m: m >> 1, "SCKU,  0x55": lambda m: 0xAA if m >> 1 else 0x55,
             "SCKRS, 0x81": lambda m: 0x89 if m >> 1 else 0x81, "EDGE,  0x67": lambda m: EDGE[m]}


async def spi_multi_run(dut, plan, mode, lead, lag, gap, slow=False, speed=(3, 0), delay=1, busy=False):
    """ch_spi_multi.asm with the frame list `plan` = [(device 0..2, bytes)], random data both ways.
    Several devices instead of one: a broadcast, send only. speed = (B, E): SCK half period B << E clocks.
    Checks the data at the devices and at the host, and the rules of docs/channels.md section 1
    (SPI controller, several devices). slow: the host is busy until 1,500 clocks after the first 32
    bytes; until then the program must send nothing more to this device: in a longer frame SCK pauses
    with CS low, before a new frame CS stays high. busy: the host is busy until the last broadcast is
    over. delay: output delay of the devices in clocks. Pads and host link only."""
    b, cpol = speed[0] << speed[1], mode >> 1
    plan = [(d if isinstance(d, tuple) else (d,), n) for d, n in plan]
    tag = f"mode {mode} B {b} lead {lead} lag {lag} gap {gap}{' slow host' if slow else ''}{' busy host' if busy else ''} device delay {delay}"
    rnd = random.Random(f"{plan} {mode}")
    tx = [[rnd.randrange(256) for _ in range(n)] for _, n in plan]
    rx = [[rnd.randrange(256) for _ in range(n)] if len(ds) == 1 else None for ds, n in plan]
    table = []
    for (ds, n), data in zip(plan, tx):
        parts = [data[i:i + 32] for i in range(0, n, 32)]
        cs2 = [(4 + pin_b) << 4 | (4 + pin_a) for pin_a, pin_b in ((ds[0], ds[:2][-1]), (ds[-1], ds[-1]))]     # the two CS bytes
        table += [*cs2, 0x08 | (1 << ds[0] if len(ds) == 1 else 0), len(parts)]
        for p in parts:
            table += [ds[0] << 5 | 26 if len(ds) == 1 else 0x10, len(p)] + p   # 0x10: a broadcast does not wait
    table.append(0)
    assert len(table) <= 256, "fixture: the list is too long"
    src = listing("ch_spi_multi.asm")
    edits = [(k, f"{k.split(',')[0]}, {f(mode):#x}") for k, f in SPI_MULTI.items()]
    edits += [("LEAD,  6", f"LEAD, {lead}"), ("LAG,   6", f"LAG, {lag}"), ("GAP,   6", f"GAP, {gap}"),
              ("B,     3", f"B, {speed[0]}"), ("BE,    0x00", f"BE, {speed[1] << 5:#x}")]
    for old, new in edits:
        assert src.count(f".equ {old}\n") == 1, f"fixture: .equ {old}"
        src = src.replace(f".equ {old}\n", f".equ {new}\n")
    pads, mon, hl, task = await sboot(dut, src, table, pads_only=True)
    if slow or busy:
        hl.busy()
    first, done, seen = mon.e, [False], [[], [], []]
    devs = [cocotb.start_soon(spi_bus_device(dut, pads, mon, 4 + d, mode,
                                             [r for (ds, _), r in zip(plan, rx) if d in ds], seen[d], done, delay))
            for d in range(3)]
    if slow:
        assert plan[0][1] >= 32 and (plan[0][1] > 32 or plan[1][0] == plan[0][0]), \
            "fixture: more bytes for the same device must follow the first 32"
        cs, edges, e = 4 + plan[0][0][0], 0, mon.e
        while edges < 16 * 32:
            await tick(dut)
            assert mon.e < first + 6000, f"{tag}: {edges} SCK edges, want {16 * 32}"
            edges += sum(mon.pad(r, SCK) != mon.pad(r - 1, SCK) for r in range(e + 1, mon.e + 1))
            e = mon.e
        await tick(dut, 1500)
        bad = [r for r in range(e + 1, mon.e + 1) if mon.pad(r, SCK) != cpol]
        assert not bad, f"{tag}: SCK moved while the host had not taken the bytes, at {bad[:4]}"
        moves = [mon.pad(r, p) for r in range(e + 1, mon.e + 1) for p in (4, 5, 6) if mon.pad(r, p) != mon.pad(r - 1, p)]
        assert moves == ([] if plan[0][1] > 32 else [1]), f"{tag}: CS changes while the host is busy: {moves}"
        assert mon.pad(mon.e, cs) == (0 if plan[0][1] > 32 else 1), f"{tag}: CS level while the host is busy"
        assert not hl.taken(), "fixture: the host was not busy"
        hl.release()
    if busy:
        total, n, group = sum(len(ds) > 1 for ds, _ in plan), 0, set()
        while n < total:
            await tick(dut)
            assert mon.e < first + 20000, f"{tag}: the host is busy: {n} of {total} broadcasts sent"
            now = tuple(d for d in range(3) if mon.pad(mon.e, 4 + d) == 0)
            n += len(group) > 1 and not now
            group = group | set(now) if now else set()
        assert not hl.taken(), "fixture: the host was not busy"
        hl.release()
    want = [[x for (ds, _), r in zip(plan, rx) if ds == (d,) for x in r] for d in range(3)]
    all_sent = lambda: all(sum(map(len, seen[d])) >= bits_all[d] for d in range(3))
    bits_all = [8 * sum(n for ds, n in plan if d in ds) for d in range(3)]
    for _ in range(12000 + 32 * b * sum(n for _, n in plan)):
        if all(len(host_bytes(hl, d)) >= len(want[d]) for d in range(3)) and all_sent():
            break
        await tick(dut)
    await tick(dut, gap + 1000 + 2 * b)                              # nothing more may come
    done[0] = True
    for x in devs:
        await x
    # Each device: exactly its own frames, whole bytes. The host: channel d = the replies of device d.
    for d in range(3):
        sent = [msb_bits(x) for (ds, _), x in zip(plan, tx) if d in ds]
        assert seen[d] == sent, f"{tag}: device {d}: bits per frame {[len(f) for f in seen[d]]}, " \
                                f"bytes {[[hex(x) for x in to_bytes(f)] for f in seen[d]]}"
        assert host_bytes(hl, d) == want[d], f"{tag}: host, channel {d}: {[hex(x) for x in host_bytes(hl, d)]}, " \
                                             f"want {[hex(x) for x in want[d]]}"
    assert {m["ch"] for m in hl.taken()} == {ds[0] for ds, _ in plan if len(ds) == 1}, f"{tag}: channels {[m['ch'] for m in hl.taken()]}"
    assert not [m for m in hl.taken() if m["loss"]], f"{tag}: a message with a loss"
    no_loss(hl, tag)
    if slow:
        edge = [e for e in range(first + 1, mon.e + 1) if mon.pad(e, SCK) != mon.pad(e - 1, SCK)
                and any(mon.pad(e, p) == 0 for p in (4, 5, 6))]
        assert edge[16 * 32] > hl.acks[0], f"{tag}: SCK went on at {edge[16 * 32]}, the host took the bytes at {hl.acks[0]}"
    # The CS and SCK rules.
    # A frame: from the first CS low until all are high again. Exactly the devices of the plan take part, each CS goes low
    # and high once. So never two in a two-way frame. LEAD: from the last CS that goes low, LAG: to the first that goes high.
    low = [tuple(d for d in range(3) if mon.pad(e, 4 + d) == 0) for e in range(first, mon.e + 1)]
    turns = [(first + i, low[i - 1], low[i]) for i in range(1, len(low)) if low[i] != low[i - 1]]
    assert low[0] == low[-1] == (), f"{tag}: CS low at the start or the end"
    groups = []                                                   # per frame: [(clock, device, level)]
    for e, x, y in turns:
        if not x:
            groups.append([])
        groups[-1] += [(e, d, 0) for d in y if d not in x] + [(e, d, 1) for d in x if d not in y]
    assert [sorted((d, v) for _, d, v in g) for g in groups] == [sorted((d, v) for d in ds for v in (0, 1)) for ds, _ in plan], \
        f"{tag}: CS changes {groups}"
    selected = set()
    for k, (g, (_, n)) in enumerate(zip(groups, plan)):
        falls, rises = [e for e, _, v in g if v == 0], [e for e, _, v in g if v == 1]
        lo, hi = falls[0], rises[-1]
        selected |= set(range(lo, hi))
        sck = [e for e in range(lo, hi + 1) if mon.pad(e, SCK) != mon.pad(e - 1, SCK)]
        assert len(sck) == 16 * n, f"{tag} frame {k}: {len(sck)} SCK edges, want {16 * n}"
        assert sck[0] - falls[-1] >= lead, f"{tag} frame {k}: CS low {sck[0] - falls[-1]} clocks before SCK, want {lead}"
        assert rises[0] - sck[-1] >= max(b, lag), f"{tag} frame {k}: CS low {rises[0] - sck[-1]} after SCK, want {max(b, lag)}"
        half = [y - x for x, y in zip(sck, sck[1:])]
        pause = range(16 * 32 - 1, len(half), 16 * 32)       # SCK may pause only after each 32 bytes
        bad = [(i, h) for i, h in enumerate(half) if (h < b if i in pause else h != b)]
        assert not bad, f"{tag} frame {k}: SCK half periods (index, clocks) {bad[:4]}, want {b}"
        if k:
            up = lo - groups[k - 1][-1][0]
            assert up >= gap, f"{tag} frame {k}: CS high {up} clocks, want {gap}"
    assert all(mon.oe(e, MISO) == 0 for e in range(first, mon.e + 1)), f"{tag}: the chip drives MISO"
    idle = [e for e in range(groups[0][0][0], mon.e + 1) if e not in selected and mon.pad(e, SCK) != cpol]
    assert not idle, f"{tag}: SCK not at {cpol} with no device selected at {idle[:4]}"
    stop(task, mon, pads)


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_devices(dut):
    """Three devices on one bus: frames of 4, 1, 40, 2 and 33 bytes, both directions, 10 MHz, modes
    0..3 (gate level: mode 0). LEAD, LAG and GAP belong to the user: other values in modes 1 to 3."""
    plan = [(0, 4), (1, 1), (2, 40), (0, 2), (2, 33)]
    for mode, times in enumerate(((6, 6, 6), (40, 1, 6), (6, 40, 6), (6, 6, 250))[:1 if GL else 4]):
        await spi_multi_run(dut, plan, mode, *times)


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_slow_host(dut):
    """The host is busy. In a 40-byte frame SCK pauses with CS low after 32 bytes. With two 32-byte frames
    to one device the second frame does not start. No byte is lost, and the next frames are right."""
    for plan in ([(1, 40), (1, 32), (0, 3)], [(2, 32), (2, 32), (0, 3)]):
        await spi_multi_run(dut, plan, 0, 6, 6, 6, slow=True)


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_broadcast(dut):
    """One frame to several devices at once, send only: all of them get the same bytes, the others nothing, and nothing
    goes to the host for it. To all three (3 and 40 bytes) and to each pair. Two-way frames before and after are right.
    LEAD, LAG and GAP belong to the user: other values in modes 1 to 3."""
    plan = [(0, 2), ((0, 1, 2), 3), (1, 2), ((0, 1), 2), ((1, 2), 1), ((0, 2), 2), ((0, 1, 2), 40), (2, 1)]
    for mode, times in enumerate(((6, 6, 6), (40, 1, 6), (6, 40, 6), (6, 6, 250))[:1 if GL else 4]):
        await spi_multi_run(dut, plan, mode, *times)


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_broadcast_busy_host(dut):
    """docs/channels.md section 1: a broadcast does not wait for the host. The host takes nothing, and bytes of
    device 0 and 1 wait for it. The broadcasts of 3 and 40 bytes to all three are sent all the same."""
    for mode in (0,) if GL else range(4):
        await spi_multi_run(dut, [(0, 2), ((0, 1, 2), 3), (1, 4), ((0, 1, 2), 40), (2, 1)], mode, 6, 6, 6, busy=True)


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_slow_device(dut):
    """docs/channels.md section 1: MISO may come up to B x 2^E clocks after the SCK edge at our pin: 3 clocks
    at 10 MHz (and less: 2), 4 with B = 4 and with B = 2, E = 1."""
    for mode in (0,) if GL else range(4):
        for speed, delay in (((3, 0), 3), ((3, 0), 2), ((4, 0), 4), ((2, 1), 4))[:1 if GL else 4]:
            await spi_multi_run(dut, [(0, 2), (1, 3), (2, 1)], mode, 6, 6, 6, speed=speed, delay=delay)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")
async def test_spi_controller_speeds(dut):
    """The user sets the speed: SCK = 60 MHz / (2 x B << E). 5 MHz, 1 MHz, 500 kHz and 100 kHz (300 clocks
    per half period need the multiplier E), one mode each. 10 MHz: the tests above."""
    for mode, speed in enumerate(((6, 0), (30, 0), (60, 0), (150, 1))):
        await spi_multi_run(dut, [(0, 2), (1, 1), (0, 1)], mode, 6, 6, 6, speed=speed)


@cocotb.test()
async def test_spi_controller_empty_list(dut):
    """ch_spi_multi.asm: a 0 ends the frame list. A 0 as the first byte: no CS goes low, SCK stays low and
    nothing goes to the host, although a whole frame for device 0 follows the 0 in data memory."""
    pads, mon, hl, task = await sboot(dut, listing("ch_spi_multi.asm"), [0, 0x44, 0x44, 0x09, 1, 0x1A, 1, 0xA5, 0],
                                      pads_only=True)
    first = mon.e
    await tick(dut, 3000)
    rows = range(first + 1, mon.e + 1)
    low = [e for e in rows for p in (4, 5, 6) if mon.pad(e, p) == 0 and mon.oe(e, p)]
    assert not low, f"a CS is low at {low[:4]}"
    high = [e for e in rows if mon.oe(e, SCK) and mon.pad(e, SCK) == 1]
    assert not high, f"SCK is high at {high[:4]}"                # mode 0: SCK idles low
    assert mon.oe(mon.e, SCK) == 1, "the chip does not drive SCK: the program did not start"
    assert not hl.taken(), f"host: {hl.taken()}"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_controller_full_list(dut):
    """docs/channels.md section 1: the whole frame list must fit in the 256-byte data memory. A list of exactly
    256 bytes, the closing 0 in the last byte: every frame is right, the last one a broadcast to all three."""
    plan = [(0, 32), (1, 32), (2, 32), (0, 32), (1, 32), (2, 32), ((0, 1, 2), 21)]
    assert sum(4 + 2 + n for _, n in plan) + 1 == 256, "fixture: the list does not have 256 bytes"
    await spi_multi_run(dut, plan, 0, 6, 6, 6)
