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

from chtb import CLR, START, STOP, HostLink, Mon, cfg_src, chan, ctl_src, is_ch, set_uio, sig, tick, until_commit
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


# ------------------------------------------------------------------ TX L: a sent unit cut by the gate
# docs/channels.md section 2, Gate goes inactive; SPI target rule T8.

L_TO_PIN = f"""    LDI  R5, {(1 << 5) | 28}
    LDI  R1, 0x40
    LDI  R2, 1
w:
    JC   R5, w
    CTL  R1, R2
    HALT
"""  # JC index 28 = L of ch1, jumps while it is 0 (section 4). L = 1: start ch6, uo5 goes from 1 (not driven) to its IL 0.


def cut_src(units, fb=0, period=False, tail=L_TO_PIN, **kw):
    """ch1 TX on MISO, gate CS (active low), N = 8, MSB first, IL = 1: clock mode (SCK rise) or period mode (B = 16).
    kw: other cfg_src fields (se, ld, pd, b, nm1). ch6: period TX on uo5, IL = 0, started only by the tail.
    `units` are queued before the CTL start of ch1."""
    k = dict(gpin=CS, ge=1, nm1=7, msb=1, dir=1, il=1)
    k.update(dict(b=16, mode=0) if period else dict(cpin=SCK, mode=1, fb=fb))
    k.update(kw)
    return (cfg_src(1, MISO, **k) + cfg_src(6, 5, b=8, mode=0, dir=1, il=0)
            + "".join(f"    LDI  R4, {u}\n    PUSH 1, R4, 0, 1\n" for u in units) + ctl_src(2, START) + tail)


async def cut_boot(dut, src, settle=200):
    """CS high, SCK low. RTL: probes L, UR, count of ch1. Gate level: pads only. settle: fixed wait for the setup
    (about 35 ops), then MISO must be released and uo5 high (L not seen)."""
    probes = None if GL else {k: (lambda k: lambda: sig(chan(dut, 1), k))(k) for k in ("lflag", "ur", "fc")}
    pads, mon, hl, task = await sboot(dut, src, probes=probes, host_oe=0x0C, host_val=1 << 2, pads_only=GL)
    if settle:
        await tick(dut, settle)
        assert mon.oe(mon.e, MISO) == 0 and mon.pad(mon.e, 5) == 1, "fixture: MISO driven or uo5 low before the first frame"
    return pads, mon, (task, mon, pads)


async def cut_at(dut, pads, mon, rises, off, high=3, low=3):
    """CS low, 8 clocks (T3), `rises` SCK rises (`high` clocks high, `low` clocks low). CS rises `off` clocks after the
    row of the last SCK rise (off < 0: before it). SCK falls `high` clocks after each rise, the last one not earlier than
    3 clocks after the CS rise when off <= high. Returns (MISO bits latched at each rise from the pad row before it, the
    row after which CS rises: the gate is seen inactive at S = that row + 2, section 5). Ends 12 clocks after the last
    pin change."""
    t0 = mon.e
    rr = [t0 + 8 + i * (high + low) for i in range(rises)]
    up = rr[-1] + off if rises else t0 + 9
    ev = {}
    for t, pin, lv in ([(t0, CS, 0), (up, CS, 1)] + [(r, SCK, 1) for r in rr] + [(r + high, SCK, 0) for r in rr[:-1]]
                       + ([(rr[-1] + high if off > high else max(rr[-1] + high, up + 3), SCK, 0)] if rises else [])):
        ev.setdefault(t, []).append((pin, lv))
    got = []
    while mon.e <= max(ev):
        for pin, lv in ev.get(mon.e, []):
            set_uio(pads, pin, lv)
        if mon.e in rr:
            got.append(mon.pad(mon.e - 1, MISO))
        await tick(dut)
    await tick(dut, 12)
    return got, up


async def cut_frame(dut, pads, mon, rises, low=3, end_high=False):
    """A frame by the rules T2 to T4: CS rises 1 clock after the last low time. end_high: CS rises 3 clocks after the
    last SCK rise, SCK still high."""
    return await cut_at(dut, pads, mon, rises, 3 if end_high else 3 + low + 1, low=low)


def l_seen(mon):
    """The program saw L = 1 with JC (L_TO_PIN): uo5 is low."""
    return mon.pad(mon.e, 5) == 0


U0, U1, U2 = 0xB4, 0x6D, 0x93


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_cut_sets_l(dut):
    """Section 2, Gate goes inactive: "TX: drops the unit in the shifter and releases DPIN"; "Cut ...: the unit was taken
    from the queue and the channel had not ended it. Then L <- 1 (a sent unit was cut): the program reads it with JC". T8: "The partial sent unit is
    used up and L of the send channel is set; the next frame sends the next queued unit ... MISO is released".
    CS rises after 1, 3 and 7 bits of the queued 0xB4: MISO showed those bits, is released, the program sees L = 1 (JC
    index 28, shown on uo5), and the next frame sends 0x6D whole. Gate-level safe (pads only); RTL also: L and the count."""
    for k in (1, 3, 7):
        pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2]))
        got, up = await cut_frame(dut, pads, mon, k)
        await tick(dut, 40)
        assert got == msb_bits([U0])[:k], f"{k} bits: MISO {got}, want the first {k} bits of {U0:#x}"
        assert mon.oe(mon.e, MISO) == 0, f"{k} bits: MISO not released after CS rose"
        assert l_seen(mon), f"{k} bits: the program did not see L = 1 (JC 28) after the cut"
        if not GL:
            r = mon.rows[mon.e]
            lr = mon.rises("lflag")
            assert (r["lflag"], r["fc"]) == (1, 2), f"{k} bits: (L, count) {(r['lflag'], r['fc'])}, want (1, 2): cut unit used up"
            assert lr == [up + 3], f"{k} bits: L rises at {lr}, want S + 1 = {up + 3} (section 2: \"L is set at S + 1\")"
        got, _ = await cut_frame(dut, pads, mon, 8)
        assert to_bytes(got) == [U1], f"{k} bits: next frame MISO {[hex(b) for b in to_bytes(got)]}, want {U1:#x}"
        stop(*stp)


@cocotb.test(skip=GL)  # RTL probes
async def test_cut_not_inside_unit(dut):
    """Section 2, Gate goes inactive: "Ended: clock modes, the N-th MODE edge of the unit (the same with FB)"; "A unit
    that is only peeked (load point passed, no commit edge yet) stays in the TX queue: nothing is lost, no L".
    a) CS rises after all 8 rises of 0xB4: L = 0, count 1, the next frame sends 0x6D.
    b) CS low then high with no SCK edge: L = 0, count 2, the next frame sends 0xB4 first."""
    for rises, cnt, first, nxt in ((8, 1, [U0], U1), (0, 2, [], U0)):
        tag = f"{rises} rises"
        pads, mon, stp = await cut_boot(dut, cut_src([U0, U1]))
        got, _ = await cut_frame(dut, pads, mon, rises)
        await tick(dut, 40)
        assert to_bytes(got) == first, f"{tag}: MISO {[hex(b) for b in to_bytes(got)]}"
        r = mon.rows[mon.e]
        assert not mon.rises("lflag") and not l_seen(mon), f"{tag}: L set at {mon.rises('lflag')} (no unit was cut)"
        assert r["fc"] == cnt, f"{tag}: count {r['fc']}, want {cnt}"
        got, _ = await cut_frame(dut, pads, mon, 8)
        assert to_bytes(got) == [nxt], f"{tag}: next frame MISO {[hex(b) for b in to_bytes(got)]}, want {nxt:#x}"
        assert not mon.rises("lflag"), f"{tag}: L set in the next frame"
        stop(*stp)


@cocotb.test(skip=GL)  # RTL probes
async def test_cut_idle_unit(dut):
    """Section 2, Gate goes inactive: "An idle unit sets nothing"; section 2 TX: an empty peek "sends an idle unit
    (N x IL) and sets UR". Empty queue, CS rises after 3 bits of the idle unit: MISO showed IL (1, 1, 1), L = 0, UR = 1."""
    pads, mon, stp = await cut_boot(dut, cut_src([]))
    got, _ = await cut_frame(dut, pads, mon, 3)
    await tick(dut, 40)
    r = mon.rows[mon.e]
    assert got == [1, 1, 1], f"MISO {got}, want IL"
    assert not mon.rises("lflag") and not l_seen(mon), f"L set at {mon.rises('lflag')} by an idle unit"
    assert r["ur"] == 1, "UR not set by the idle unit"
    stop(*stp)


async def ctl_vs_cut(dut, q, mask, op, d, tag):
    """0xB4, 0x6D queued; CS rises after 3 bits of 0xB4, seen inactive at S; `CTL mask, op` has its channel edge at
    Q = S + d (q: that edge, from a run of the same program; the program does not depend on the pins). Returns L."""
    src = cut_src([U0, U1], tail="    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(mask, op) + "    HALT\n")
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    if q is None:
        q = (await until_commit(dut, mon, is_ch(3), n=2))[1] + 1
        stop(*stp)
        return q
    up = q - d - 2                           # CS rise driven after row up: S = up + 2 = Q - d
    while mon.e < up - 27:                   # cut_frame(3): CS rises 8 + 3 * 6 + 1 = 27 clocks after CS falls
        await tick(dut)
    assert len(mon.commits(is_ch(3))) == 1, f"{tag}: fixture: ch1 not started before CS falls, or the CTL came early"
    got, e_up = await cut_frame(dut, pads, mon, 3)
    await tick(dut, 20)
    r = mon.rows
    assert e_up == up and mon.chq(is_ch(3))[1] == q, f"{tag}: fixture: CS rise at {e_up}, want {up}; CTL edge {mon.chq(is_ch(3))[1]}, want {q}"
    assert got == msb_bits([U0])[:3] and r[min(q, up + 2) - 1]["fc"] == 1, f"{tag}: fixture: not inside the unit {U0:#x}"
    stop(*stp)
    return r[-1]["lflag"]


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_ctl_same_edge(dut):
    """Section 2, Gate goes inactive: "with the gate seen inactive at sample edge S ..., L is set at S + 1. A CTL start or
    stop of the channel with its channel edge Q <= S + 1 wins: no L". CS rises after 3 bits of the queued 0xB4 (S = e0 + 2,
    section 5). Sweep Q - S = -2 .. +3, CTL stop and CTL start of ch1: Q <= S + 1: L = 0; Q >= S + 2: L = 1.
    Same cut with the CTL absent (mask 0 at Q = S): L = 1, so every L = 0 is the work of the CTL."""
    q = await ctl_vs_cut(dut, None, 2, STOP, 0, "")
    for op, name in ((STOP, "stop"), (START, "start")):
        got = await ctl_vs_cut(dut, q, 0, op, 0, f"no CTL ({name}, mask 0)")
        assert got == 1, f"CTL {name} with mask 0 at Q = S: L = {got}, want 1 (the cut alone sets L)"
        for d in range(-2, 4):
            tag = f"CTL {name} Q = S {d:+d}"
            got = await ctl_vs_cut(dut, q, 2, op, d, tag)
            assert got == int(d >= 2), f"{tag}: L = {got}, want {int(d >= 2)}"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_ctl_clear_same_edge(dut):
    """Section 2, Gate goes inactive: "L is set at S + 1 ... A CTL clear at the same edge as the cut loses: L stays 1";
    section 4 CTL: "[2] clear uv, L, UR". CTL clear of ch1 with its channel edge Q at S (before L is set) and at S + 1
    (the edge L is set): L = 1 after. Q = S + 2 and S + 3: L = 0 after."""
    q = await ctl_vs_cut(dut, None, 2, CLR, 0, "")
    for d, want in ((0, 1), (1, 1), (2, 0), (3, 0)):
        got = await ctl_vs_cut(dut, q, 2, CLR, d, f"CTL clear Q = S {d:+d}")
        assert got == want, f"CTL clear at Q = S {d:+d}: L = {got}, want {want}"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_ended_clock(dut):
    """Section 2, Gate goes inactive: "Ended: clock modes, the N-th MODE edge of the unit (the same with FB)"; "L is set
    at S + 1". N = 8, three units queued. CS rises 1 clock before the 8th SCK rise (the gate is seen inactive one sample
    before the edge, so the edge is not a MODE edge of an active channel): L = 1, at S + 1. CS rises 1 clock after the
    8th rise: the unit had ended, L = 0. FB = 0 and FB = 1 (SCK low 5). The next frame sends 0x6D in all four."""
    for fb in (0, 1):
        for off, want in ((-1, 1), (1, 0)):
            tag = f"FB {fb}, CS rise {off:+d} from rise 8"
            pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2], fb=fb))
            got, up = await cut_at(dut, pads, mon, 8, off, low=5 if fb else 3)
            await tick(dut, 40)
            r = mon.rows[mon.e]
            assert got[:7] == msb_bits([U0])[:7], f"{tag}: fixture: MISO {got}"
            assert (r["lflag"], int(l_seen(mon))) == (want, want), f"{tag}: L = {r['lflag']}, seen by JC {l_seen(mon)}, want {want}"
            assert mon.rises("lflag") == ([up + 3] if want else []), f"{tag}: L rises at {mon.rises('lflag')}, want {[up + 3] if want else []}"
            assert r["fc"] == 2, f"{tag}: count {r['fc']}, want 2 (0xB4 was taken)"
            got, _ = await cut_frame(dut, pads, mon, 8, low=5 if fb else 3)
            assert to_bytes(got) == [U1], f"{tag}: next frame MISO {[hex(b) for b in to_bytes(got)]}, want {U1:#x}"
            stop(*stp)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_ld_pd_n1(dut):
    """Section 2, Gate goes inactive: "A pending launch delay (LD) or PD = 1 changes nothing: the unit had not ended, so
    L <- 1"; "A unit with N = 1 can never be cut"; Launch delay: "Every MODE edge acts B - 1 clocks later"; "If the dropped
    edge is the first one of a unit, the unit stays in the TX queue".
    LD = 1, B = 8 (SCK high 4, low 4), three units queued:
    a) CS rises 3 clocks after the 8th rise (its delayed edge is pending): L = 1 at S + 1, count 2.
    b) CS rises 14 clocks after the 8th rise (the delayed edge has acted): L = 0, count 2.
    c) CS rises 3 clocks after the 1st rise (the first edge of the unit is pending): the unit was not taken: L = 0, count 3.
    PD = 1: CS rises after 3 bits: L = 1 at S + 1, count 2. Nothing is asserted on the pin (PD drives it with CS high).
    N = 1, units 0, 1, 0: CS rises 1 and 7 clocks after the one rise of the first unit: L = 0, count 2 (the unit is
    used); the next frame sends 1, then 0."""
    for name, rises, off, want, cnt in (("a", 8, 3, 1, 2), ("b", 8, 14, 0, 2), ("c", 1, 3, 0, 3)):
        pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2], ld=1, b=8))
        _, up = await cut_at(dut, pads, mon, rises, off, high=4, low=4)
        await tick(dut, 40)
        r = mon.rows[mon.e]
        assert (r["lflag"], int(l_seen(mon)), r["fc"]) == (want, want, cnt), \
            f"LD {name}: (L, seen by JC, count) {(r['lflag'], int(l_seen(mon)), r['fc'])}, want {(want, want, cnt)}"
        assert mon.rises("lflag") == ([up + 3] if want else []), f"LD {name}: L rises at {mon.rises('lflag')}"
        stop(*stp)

    pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2], pd=1), settle=0)
    await tick(dut, 200)
    _, up = await cut_frame(dut, pads, mon, 3)
    await tick(dut, 40)
    r = mon.rows[mon.e]
    assert (r["lflag"], int(l_seen(mon)), r["fc"]) == (1, 1, 2), f"PD: (L, seen by JC, count) {(r['lflag'], int(l_seen(mon)), r['fc'])}, want (1, 1, 2)"
    assert mon.rises("lflag") == [up + 3], f"PD: L rises at {mon.rises('lflag')}, want S + 1 = {up + 3}"
    stop(*stp)

    for off in (1, 7):
        pads, mon, stp = await cut_boot(dut, cut_src([0, 1, 0], nm1=0))
        got, _ = await cut_at(dut, pads, mon, 1, off)
        await tick(dut, 40)
        assert got == [0] and mon.rows[mon.e]["fc"] == 2, f"N = 1, CS rise +{off}: MISO {got}, count {mon.rows[mon.e]['fc']}, want [0], 2"
        got, _ = await cut_frame(dut, pads, mon, 2)
        assert got == [1, 0], f"N = 1, CS rise +{off}: next frame MISO {got}, want [1, 0]"
        assert not mon.rises("lflag") and not l_seen(mon), f"N = 1, CS rise +{off}: L set at {mon.rises('lflag')}"
        stop(*stp)


@cocotb.test(skip=GL)  # RTL probes
async def test_cut_fb(dut):
    """Section 2, Gate goes inactive, with FB = 1: "Ended: clock modes, the N-th MODE edge of the unit (the same with
    FB)"; section 2 TX: "with FB the next opposite edge" is the load point. SCK high 3, low 5.
    a) CS rises after 7 rises of 0xB4: L = 1, the next frame sends 0x6D.
    b) CS rises 3 clocks after the 8th rise, before the SCK fall: the unit had ended, L = 0; the next frame sends 0x6D."""
    for rises, want in ((7, 1), (8, 0)):
        tag = f"FB {rises} rises"
        pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2], fb=1))
        got, up = await cut_frame(dut, pads, mon, rises, low=5, end_high=rises == 8)
        await tick(dut, 40)
        assert got == msb_bits([U0])[:rises], f"{tag}: MISO {got}"
        assert (mon.rows[mon.e]["lflag"], int(l_seen(mon))) == (want, want), \
            f"{tag}: L = {mon.rows[mon.e]['lflag']}, seen by JC {l_seen(mon)}, want {want}"
        assert mon.rises("lflag") == ([up + 3] if want else []), \
            f"{tag}: L rises at {mon.rises('lflag')}, want {[up + 3] if want else []} (S + 1)"
        got, _ = await cut_frame(dut, pads, mon, 8, low=5)
        assert to_bytes(got) == [U1], f"{tag}: next frame MISO {[hex(b) for b in to_bytes(got)]}, want {U1:#x}"
        stop(*stp)


@cocotb.test(skip=GL)  # RTL probes
async def test_cut_period_mode(dut):
    """Section 2, Gate goes inactive: "Ended: ... period mode, the time of the last bit is over, and with SE = 1 the time
    of the stop bit"; "An idle unit sets nothing".
    ch1 period TX (B = 16, SE = 0, N = 8, MSB first) with the gate CS. Gate active at A = e0 + 2: the load pops at once,
    bit j is on the pad from A + 2 + 16 j (section 5, Period TX).
    a) two units queued, CS rises in the middle of bit 2 of 0xB4: L = 1, MISO released; the next activation sends 0x6D.
    b) one unit queued, CS rises in the middle of bit 0 of the idle unit after it (the time of the last bit is over): all
    8 bits went out, L = 0, UR = 1.
    "Ended: ... period mode, the time of the last bit is over, and with SE = 1 the time of the stop bit": one unit queued,
    SE = 0, cut in the middle of the last bit: L = 1. SE = 1 (start, 8 bits, stop, each B): cut in the middle of the
    start bit and of the stop bit: L = 1; in the middle of the bit time after the stop bit: L = 0. L rises at S + 1."""
    b = 16

    async def frame(pads, mon, clocks):
        set_uio(pads, CS, 0)
        a = mon.e + 2
        await tick(dut, clocks)
        set_uio(pads, CS, 1)
        frame.up = mon.e
        await tick(dut, 12)
        return [mon.pad(a + 2 + b * j + b // 2, MISO) for j in range(clocks // b)]

    pads, mon, stp = await cut_boot(dut, cut_src([U0, U1], period=True))
    got = await frame(pads, mon, 2 * b + b // 2)
    await tick(dut, 40)
    assert got == msb_bits([U0])[:2], f"a: MISO bits {got}"
    assert mon.oe(mon.e, MISO) == 0, "a: MISO not released"
    assert mon.rows[mon.e]["lflag"] == 1 and l_seen(mon), "a: L not set by the cut inside bit 2"
    got = await frame(pads, mon, 8 * b)
    assert to_bytes(got) == [U1], f"a: next activation sent {[hex(x) for x in to_bytes(got)]}, want {U1:#x}"
    stop(*stp)

    pads, mon, stp = await cut_boot(dut, cut_src([U0], period=True))
    got = await frame(pads, mon, 8 * b + b // 2)
    await tick(dut, 40)
    r = mon.rows[mon.e]
    assert to_bytes(got) == [U0], f"b: MISO {[hex(x) for x in to_bytes(got)]}"
    assert not mon.rises("lflag") and not l_seen(mon), f"b: L set at {mon.rises('lflag')} by a cut idle unit"
    assert r["ur"] == 1, "b: UR not set by the idle unit (SE = 0)"
    stop(*stp)

    # Ended, period mode (one unit queued; the gate is seen inactive at A + clocks, bit j of the frame starts at A + 1 + 16 j).
    for se, clocks, want, what in ((0, 7 * b + b // 2, 1, "inside the last bit"), (1, b // 2, 1, "inside the start bit"),
                                   (1, 9 * b + b // 2, 1, "inside the stop bit"), (1, 10 * b + b // 2, 0, "after the stop bit")):
        tag = f"SE = {se}, cut {what}"
        pads, mon, stp = await cut_boot(dut, cut_src([U0], period=True, se=se))
        await frame(pads, mon, clocks)
        await tick(dut, 40)
        assert (mon.rows[mon.e]["lflag"], int(l_seen(mon))) == (want, want), f"{tag}: L = {mon.rows[mon.e]['lflag']}, want {want}"
        assert mon.rises("lflag") == ([frame.up + 3] if want else []), \
            f"{tag}: L rises at {mon.rises('lflag')}, want {[frame.up + 3] if want else []} (S + 1)"
        stop(*stp)


# ------------------------------------------------------------------ cut borders (section 2, Gate goes inactive, "Borders")

@cocotb.test(skip=GL)  # RTL probes
async def test_cut_period_border(dut):
    """Section 2, Gate goes inactive: "Ended: ... period mode, the time of the last bit is over on the pin (the pad edge,
    section 5), and with SE = 1 the time of the stop bit. If another unit is queued it is taken at that edge, so a cut
    after it is a cut of the next unit"; Borders: "Period mode: if S + 1 is the pad edge at which the time of the last
    bit (SE = 1: the stop bit) ends, the unit has ended: no L if no other unit is queued; one sample earlier: L <- 1. With
    another unit queued, the tie is a cut of the next unit: it is already taken, so L <- 1".
    ch1 period TX (B = 16, N = 8, MSB first), gate CS. CS falls after row e0: A = e0 + 2; CS rises `clocks` later:
    S = A + clocks. Section 5, Period TX: "bit j on the pad from A+2+B.j to A+2+B.(j+1)"; "SE = 1: start, N bits, stop,
    each B". So the last bit (SE = 1: the stop bit) ends on the pad at A + 2 + T, T = B x N (SE = 1: B x (N + 2)).
    One unit 0xB4 queued: S = A + T - 1 and S = A + T (one sample before the tie): L = 1, set at S + 1.
    S = A + T + 1 (the tie, S + 1 = A + 2 + T): no L.
    Three units queued, S = A + T + 1 (the tie) and S = A + T + 2 (one sample after unit 1 has ended): L = 1, set at
    S + 1, and the count is 1: unit 2 was taken."""
    b, n = 16, 8
    for se in (0, 1):
        t = b * (n + 2 * se)
        for units, d, want, cnt in (([U0], -1, 1, 0), ([U0], 0, 1, 0), ([U0], 1, 0, 0),
                                     ([U0, U1, U2], 1, 1, 1), ([U0, U1, U2], 2, 1, 1)):
            tag = f"SE = {se}, {len(units)} queued, gate seen inactive at S = A + T {d:+d}"
            pads, mon, stp = await cut_boot(dut, cut_src(units, period=True, se=se))
            a = mon.e + 2
            set_uio(pads, CS, 0)
            await tick(dut, t + d)
            set_uio(pads, CS, 1)
            up = mon.e                       # S = up + 2 = A + T + d
            await tick(dut, 52)
            mid = a + 2 + b * (n - 1 + se) + b // 2
            assert (mon.pad(mid, MISO), mon.oe(mid, MISO)) == (U0 & 1, 1), f"{tag}: fixture: the last bit of {U0:#x} is not on MISO in its middle"
            r = mon.rows[mon.e]
            assert (r["lflag"], int(l_seen(mon))) == (want, want), f"{tag}: L = {r['lflag']}, seen by JC {l_seen(mon)}, want {want}"
            assert mon.rises("lflag") == ([up + 3] if want else []), \
                f"{tag}: L rises at {mon.rises('lflag')}, want {[up + 3] if want else []} (S + 1)"
            assert r["fc"] == cnt, f"{tag}: count {r['fc']}, want {cnt}"
            stop(*stp)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_same_sample_as_last_edge(dut):
    """Section 2, Gate goes inactive, Borders: "a gate seen inactive in the same sample as the N-th MODE edge: that edge is
    not counted, the unit had not ended, L <- 1"; "L is set at S + 1". N = 8, three units queued. CS rises in the same
    row as the 8th SCK rise (both driven at e0 + 1 ns, both in s1 from S = e0 + 2, section 5): L = 1, set at S + 1; 0xB4
    was taken (count 2) and the next frame sends 0x6D. FB = 0 and FB = 1 (SCK low 5)."""
    for fb in (0, 1):
        tag = f"FB {fb}, CS rise with rise 8"
        pads, mon, stp = await cut_boot(dut, cut_src([U0, U1, U2], fb=fb))
        got, up = await cut_at(dut, pads, mon, 8, 0, low=5 if fb else 3)
        await tick(dut, 40)
        r = mon.rows[mon.e]
        assert got[:7] == msb_bits([U0])[:7], f"{tag}: fixture: MISO {got}"
        assert (r["lflag"], int(l_seen(mon))) == (1, 1), f"{tag}: L = {r['lflag']}, seen by JC {l_seen(mon)}, want 1"
        assert mon.rises("lflag") == [up + 3], f"{tag}: L rises at {mon.rises('lflag')}, want S + 1 = {up + 3}"
        assert r["fc"] == 2, f"{tag}: count {r['fc']}, want 2 (0xB4 was taken)"
        got, _ = await cut_frame(dut, pads, mon, 8, low=5 if fb else 3)
        assert to_bytes(got) == [U1], f"{tag}: next frame MISO {[hex(x) for x in to_bytes(got)]}, want {U1:#x}"
        stop(*stp)


@cocotb.test(skip=GL)  # not needed at gate level
async def test_cut_pd_pin_after(dut):
    """Section 2, Gate goes inactive: "with PD the pin then shows bit 0 of the TX queue head as the PD rule says (or IL if
    the queue is empty)"; TX: "Bit 0 of a unit in FB and PD means the first bit sent"; Ownership: "owns DPIN when TX &&
    run && (act || PD). Push-pull: pad = q, oe = 1". PD = 1, IL = 1, MSB first, cut after 3 bits (the 4th bit is on the
    pad when CS rises: pad at S + 2 of the 3rd rise, section 5).
    a) 0xB4, 0x6D queued: the 4th bit of 0xB4 is 1; after the cut MISO is driven 0, the first bit of 0x6D; the next frame
    sends 0x6D whole.
    b) 0x0F queued: the 4th bit is 0; after the cut the queue is empty and MISO is driven 1 = IL.
    "The level is given, no clock": the level is read 52 clocks after the last pin change."""
    for name, units, bit3, want in (("a", [U0, U1], 1, 0), ("b", [0x0F], 0, 1)):
        pads, mon, stp = await cut_boot(dut, cut_src(units, pd=1), settle=0)
        await tick(dut, 200)
        got, up = await cut_frame(dut, pads, mon, 3)
        await tick(dut, 40)
        assert got == msb_bits(units[:1])[:3] and (mon.pad(up, MISO), mon.oe(up, MISO)) == (bit3, 1), \
            f"{name}: fixture: MISO bits {got}, pad at the CS rise {mon.pad(up, MISO)}, want the 4th bit {bit3}"
        assert l_seen(mon), f"{name}: fixture: the cut did not set L (JC 28)"
        assert (mon.pad(mon.e, MISO), mon.oe(mon.e, MISO)) == (want, 1), \
            f"{name}: MISO after the cut (pad, oe) {(mon.pad(mon.e, MISO), mon.oe(mon.e, MISO))}, want ({want}, 1)"
        if name == "a":
            got, _ = await cut_frame(dut, pads, mon, 8)
            assert to_bytes(got) == [U1], f"a: next frame MISO {[hex(x) for x in to_bytes(got)]}, want {U1:#x}"
        stop(*stp)


async def cfg_vs_cut(dut, q, fn, c, d, tag):
    """As ctl_vs_cut, with a CFGA (fn 0) or CFGB (fn 1) of channel c in place of the CTL, with the values ch1 was set up
    with in cut_src; its channel edge is at Q = S + d. q None: returns Q of a run of the same program. Else returns
    (edges where L of ch1 rises, L in the row before Q, L at the end, S + 1)."""
    lines = cfg_src(c, MISO, gpin=CS, ge=1, nm1=7, msb=1, dir=1, il=1, cpin=SCK, mode=1).splitlines(True)
    src = cut_src([U0, U1], tail="    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + "".join(lines[5:] if fn else lines[1:5]) + "    HALT\n")
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    if q is None:
        q = (await until_commit(dut, mon, is_ch(fn), n=3))[2] + 1
        stop(*stp)
        return q
    up = q - d - 2                           # CS rise driven after row up: S = up + 2 = Q - d
    while mon.e < up - 27:                   # cut_frame(3): CS rises 8 + 3 * 6 + 1 = 27 clocks after CS falls
        await tick(dut)
    assert len(mon.commits(is_ch(fn))) == 2, f"{tag}: fixture: the CFG came before CS falls, or the setup is not done"
    got, e_up = await cut_frame(dut, pads, mon, 3)
    await tick(dut, 20)
    r = mon.rows
    assert e_up == up and mon.chq(is_ch(fn))[2] == q, f"{tag}: fixture: CS rise at {e_up}, want {up}; CFG edge {mon.chq(is_ch(fn))[2]}, want {q}"
    assert got == msb_bits([U0])[:3] and r[min(q, up + 2) - 1]["fc"] == 1, f"{tag}: fixture: not inside the unit {U0:#x}"
    stop(*stp)
    return mon.rises("lflag"), r[q - 1]["lflag"], r[-1]["lflag"], up + 3


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_cfg_same_edge(dut):
    """Section 2, Gate goes inactive: "with the gate seen inactive at sample edge S ..., L is set at S + 1"; Borders: "A CFGA
    or CFGB of the channel with its channel edge Q <= S + 1 wins and clears L"; section 4 CFGA: "L, UR clear", CFGB: "Same
    clear as CFGA". CS rises after 3 bits of the queued 0xB4. CFGA and CFGB of ch1:
    Q = S and Q = S + 1 (the tie): L never rises and is 0 at the end.
    Q = S + 2: L rises at S + 1 and is 0 from Q (the clear of the CFG itself).
    The same CFG of ch5 (not ch1) at Q = S + 1: L of ch1 rises at S + 1 and stays 1, so the L = 0 of the tie is the work of
    the CFG of ch1."""
    for fn, name in ((0, "CFGA"), (1, "CFGB")):
        q = await cfg_vs_cut(dut, None, fn, 1, 0, "")
        rises, _, end, s1 = await cfg_vs_cut(dut, q, fn, 5, 1, f"{name} of ch5 at Q = S + 1")
        assert (rises, end) == ([s1], 1), f"{name} of ch5 at Q = S + 1: L of ch1 rises at {rises}, ends {end}, want [{s1}], 1"
        for d in (0, 1):
            rises, _, end, _ = await cfg_vs_cut(dut, q, fn, 1, d, f"{name} Q = S {d:+d}")
            assert (rises, end) == ([], 0), f"{name} at Q = S {d:+d}: L rises at {rises}, ends {end}, want no rise, 0"
        rises, before, end, s1 = await cfg_vs_cut(dut, q, fn, 1, 2, f"{name} Q = S +2")
        assert (rises, before, end) == ([s1], 1, 0), \
            f"{name} at Q = S + 2: L rises at {rises}, is {before} before Q and {end} at the end, want [{s1}], 1, 0"


L_STEPS = f"""    LDI  R5, {(1 << 5) | 28}
    LDI  R1, 2
    LDI  R2, 0
    LDI  R6, 4
w1:
    JC   R5, w1
    LDI  R4, 0xA1
    PUSH 1, R4, 0, 1
    LDI  R3, 2
    WAIT R1, R2, R3
    LDI  R3, 3
    WAIT R1, R2, R3
    LDI  R4, 0xE2
    JC   R5, s2
    LDI  R4, 0xA2
s2:
    PUSH 1, R4, 0, 1
    CTL  R1, R6
    LDI  R4, 0xA3
    JC   R5, s3
    LDI  R4, 0xE3
s3:
    PUSH 1, R4, 0, 1
w2:
    JC   R5, w2
    LDI  R4, 0xA4
    PUSH 1, R4, 0, 1
    HALT
"""


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_cut_l_sticky_jc(dut):
    """Section 2, Gate goes inactive: "the program reads it with JC and clears it with CTL; nothing is sent again by the
    chip"; section 4: JC index "28 L", "Jumps if the bit is 0"; CTL "[2] clear uv, L, UR". The program reports on MISO:
    it waits with JC 28 for L = 1, then queues 0xA1; waits for the next frame to start and end (WAIT types A, I); queues
    0xA2 if JC still reads L = 1 (else 0xE2); does CTL clear; queues 0xA3 if JC now reads L = 0 (else 0xE3); waits with
    JC for L = 1 again and queues 0xA4. Frames: 0xB4 cut after 3 bits; 0x6D whole; 0xA1 whole; 0xA2 cut after 3 bits;
    then 0xA3, 0xA4 in one frame. Gate-level safe (pads only)."""
    pads, mon, stp = await cut_boot(dut, cut_src([U0, U1], tail=L_STEPS))
    seen = []
    for rises in (3, 8, 8, 3, 16):
        got, _ = await cut_frame(dut, pads, mon, rises)
        await tick(dut, 60)
        seen.append(got)
    assert seen[0] == msb_bits([U0])[:3] and to_bytes(seen[1]) == [U1], f"frames 1, 2: {seen[:2]}"
    assert to_bytes(seen[2]) == [0xA1], f"frame 3: {[hex(x) for x in to_bytes(seen[2])]}, want 0xa1 (JC saw L = 1 after the first cut)"
    assert seen[3] == msb_bits([0xA2])[:3], f"frame 4: {seen[3]}, want the first 3 bits of 0xa2 (L still 1 after a whole frame)"
    assert to_bytes(seen[4]) == [0xA3, 0xA4], \
        f"frame 5: {[hex(x) for x in to_bytes(seen[4])]}, want 0xa3 (L = 0 after CTL clear), 0xa4 (L = 1 after the second cut)"
    stop(*stp)


T8_TX = [0xB1, 0x4E, 0x07]


async def t8_cut(dut, pads_only, ack_delay=0):
    """ch_spi_target.asm, mode 0, MISO queue 0xB1, 0x4E, 0x07. Past the link quiet time (W = 256, section 5), one frame is
    cut after 3 bits. Returns (pads, mon, hl, task, MISO bits, row of the CS rise)."""
    probes = None if pads_only else {k: (lambda k: lambda: sig(chan(dut, 1), k))(k) for k in ("lflag", "fc")}
    pads, mon, hl, task = await sboot(dut, target_src(0, nmiso=3), T8_TX, probes, host_oe=0x1C, host_val=1 << 2,
                                      pads_only=pads_only)
    hl.ack_delay = ack_delay                # the ACK rise comes this many rows after the last toggle
    await tick(dut, 500)
    got, up = await cut_frame(dut, pads, mon, 3)
    return pads, mon, hl, task, got, up


def link_msgs(hl):
    return [(m["status"], m.get("ch"), m.get("loss"), m.get("count")) for m in hl.msgs]


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_cut_both_ways(dut):
    """T8: "CS rises inside a unit: the partial received unit is dropped and the host gets a loss (cause 2) at that place.
    The partial sent unit is used up and L of the send channel is set; the next frame sends the next queued unit ... MISO
    is released. The next frame is received whole if it starts after the host's ACK". ch_spi_target.asm, frame 1 cut after
    3 bits: MISO showed 3 bits of 0xB1 and is released; the host gets one ch0 message, loss 1, count 0, and ACKs it.
    Frame 2 (0x5A, whole): MISO sends 0x4E; the host gets 0x5A with loss 0. Gate-level safe (pads only). RTL also:
    L of ch1 = 1 and count 2 after the cut."""
    pads, mon, hl, task, got, up = await t8_cut(dut, GL)
    for _ in range(1500):
        if hl.acks:
            break
        await tick(dut)
    await tick(dut, 20)
    assert got == msb_bits(T8_TX)[:3] and mon.oe(mon.e, MISO) == 0, f"frame 1: MISO {got}, oe {mon.oe(mon.e, MISO)}"
    assert link_msgs(hl) == [("taken", 0, 1, 0)], f"after the cut: link messages {link_msgs(hl)}, want one ch0 loss, count 0"
    if not GL:
        r = mon.rows[mon.e]
        assert (r["lflag"], r["fc"]) == (1, 2), f"ch1 (L, count) {(r['lflag'], r['fc'])}, want (1, 2)"
    bits = await spi_frame(dut, pads, mon, 0, [0x5A], 3, 3, 8)
    await host_wait(dut, hl, 0, 1)
    await tick(dut, 40)
    assert to_bytes(bits) == [T8_TX[1]], f"frame 2: MISO {[hex(x) for x in to_bytes(bits)]}, want {T8_TX[1]:#x}"
    assert host_bytes(hl, 0) == [0x5A] and link_msgs(hl)[1:] == [("taken", 0, 0, 1)], \
        f"frame 2: host bytes {[hex(x) for x in host_bytes(hl, 0)]}, messages {link_msgs(hl)[1:]}, want 0x5a whole, loss 0"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # cycle-exact edges
async def test_spi_target_frame_after_ack(dut):
    """Section 1, limits: "after a unit is cut by the gate, a frame that starts before the host has ACKed the loss
    message is missed whole, with no second loss message. A TX channel on the same gate still sends in that frame".
    3.4: the restart point is "the first activation ... whose active sample is after the edge where lp cleared"; section 5:
    an ACK rise driven after row a is registered at K = a + 3, a CS fall driven after row f is seen at S = f + 2.
    Empty store, the host ACKs 4 clocks after the last toggle. f = a + 2 (S = K + 1): the frame is received whole.
    f = a + 1 (S = K): missed whole, no second loss message. MISO sends 0x4E in both.
    The 18 clocks of the limits row are "with the fastest host", not a guarantee: not asserted."""
    for off, whole in ((2, True), (1, False)):
        tag = f"CS fall at ACK row + {off}"
        pads, mon, hl, task, got, up = await t8_cut(dut, False, ack_delay=4)
        for _ in range(1500):
            if hl.acks:
                break
            await tick(dut)
        a = hl.acks[0]
        assert mon.e <= a + off - 1, f"{tag}: fixture: ACK row {a} seen too late ({mon.e})"
        while mon.e < a + off - 1:
            await tick(dut)
        bits = await spi_frame(dut, pads, mon, 0, [0x5A], 3, 3, 8)     # its CS fall is driven one row after the call
        await tick(dut, 400)
        assert to_bytes(bits) == [T8_TX[1]], f"{tag}: MISO {[hex(x) for x in to_bytes(bits)]}, want {T8_TX[1]:#x}"
        want = [("taken", 0, 1, 0)] + ([("taken", 0, 0, 1)] if whole else [])
        assert link_msgs(hl) == want and host_bytes(hl, 0) == ([0x5A] if whole else []), \
            f"{tag}: messages {link_msgs(hl)}, host bytes {host_bytes(hl, 0)}; want {want}"
        stop(task, mon, pads)


# ------------------------------------------------------------------ cut: N = 1 and a CTL start before the cut (owner 2027-01-01)

@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_cut_period_n1(dut):
    """Section 2, Gate goes inactive: "Clock modes: a unit with N = 1 can never be cut. Period mode: it can, like any other
    unit (its one bit lasts B clocks)"; "with the gate seen inactive at sample edge S ..., L is set at S + 1".
    ch1 period TX (B = 16, SE = 0, N = 1, IL = 1) with the gate CS; units 0, 1, 0 queued. CS falls after row e0: A = e0 + 2,
    the load pops at once (section 2, TX) and the one bit of the first unit is on the pad from A + 2 to A + 2 + 16
    (section 5, Period TX: "bit j on the pad from A+2+B.j to A+2+B.(j+1)"). CS rises 8 clocks after it fell: the gate is
    seen inactive at S = A + 8, in the middle of that bit. MISO showed the 0 and is released; the program sees L = 1 (JC
    index 28, shown on uo5). Gate-level safe (pads only). RTL also: L rises at S + 1, count 2 (the cut unit was taken)."""
    pads, mon, stp = await cut_boot(dut, cut_src([0, 1, 0], period=True, nm1=0))
    set_uio(pads, CS, 0)
    a = mon.e + 2
    await tick(dut, 8)
    set_uio(pads, CS, 1)
    up = mon.e                               # S = up + 2 = A + 8
    await tick(dut, 52)
    assert (mon.pad(a + 6, MISO), mon.oe(a + 6, MISO)) == (0, 1), "fixture: the one bit (0) is not on MISO before the cut"
    assert mon.oe(mon.e, MISO) == 0, "MISO not released after CS rose"
    assert l_seen(mon), "the program did not see L = 1 (JC 28) after the cut inside the one bit"
    if not GL:
        r = mon.rows[mon.e]
        assert mon.rises("lflag") == [up + 3], f"L rises at {mon.rises('lflag')}, want S + 1 = {up + 3}"
        assert (r["lflag"], r["fc"]) == (1, 2), f"(L, count) {(r['lflag'], r['fc'])}, want (1, 2)"
    stop(*stp)


async def period_start_vs_cut(dut, q, mask, d, tag, units=(U0, U1, U2)):
    """ch1 period TX (B = 16, N = 8, SE = 0, MSB first), gate CS, `units` queued (0xB4 first). `CTL mask, start` has its
    channel edge at Q (q: that edge, from a run of the same program; the program does not depend on the pins). CS falls
    so that A = Q - d - 40 and rises so that the gate is seen inactive at S = A + 40 = Q - d: inside bit 2 of 0xB4, which
    is on the pad from A + 34 to A + 50 (section 5, Period TX). q None: returns Q. Else returns (edges where L rises, count
    in rows Q and Q + 1, L at the end, S + 1, count at the end, UR at the end)."""
    src = cut_src(list(units), period=True, tail="    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(mask, START) + "    HALT\n")
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    if q is None:
        q = (await until_commit(dut, mon, is_ch(3), n=2))[1] + 1
        stop(*stp)
        return q
    up = q - d - 2                           # CS rise driven after row up: S = up + 2 = Q - d
    a = up + 2 - 40
    while mon.e < a - 2:
        await tick(dut)
    assert mon.e == a - 2 and len(mon.commits(is_ch(3))) == 1, f"{tag}: fixture: ch1 not started before CS falls, or the CTL came early"
    set_uio(pads, CS, 0)                     # A = this row + 2
    await tick(dut, 40)
    set_uio(pads, CS, 1)
    e_up = mon.e
    await tick(dut, 30)
    r = mon.rows
    assert e_up == up and mon.chq(is_ch(3))[1] == q, f"{tag}: fixture: CS rise at {e_up}, want {up}; CTL edge {mon.chq(is_ch(3))[1]}, want {q}"
    got = [(mon.pad(e, MISO), mon.oe(e, MISO)) for e in (a + 10, a + 26, a + 36)]
    assert got == [(b, 1) for b in msb_bits([U0])[:3]] and r[min(q, up + 2) - 1]["fc"] == len(units) - 1, \
        f"{tag}: fixture: not inside bit 2 of the unit {U0:#x}: MISO (pad, oe) {got}, count {r[min(q, up + 2) - 1]['fc']}"
    stop(*stp)
    return mon.rises("lflag"), (r[q]["fc"], r[q + 1]["fc"]), r[-1]["lflag"], up + 3, r[-1]["fc"], r[-1]["ur"]


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_period_ctl_start_before(dut):
    """Section 2, Gate goes inactive: "with the gate seen inactive at sample edge S ..., L is set at S + 1"; "Period mode:
    only a CTL start with Q = S or S + 1 wins: the unit in the shifter is dropped without L, and no further unit is taken
    while the gate is inactive. A start with Q <= S - 1 takes the next queued unit at Q + 1, and that unit is then cut:
    L <- 1". ch1 period TX, three units queued, the gate is seen inactive at S inside bit 2 of 0xB4; CTL start of the
    running ch1 with its channel edge at Q.
    Q = S and Q = S + 1: L never rises; the count stays 2 in rows Q and Q + 1 and is 2 at the end.
    Q = S - 1 and Q = S - 2: the count goes from 2 to 1 at Q + 1 (0x6D is taken), L rises at S + 1 and stays 1; the count
    is 1 at the end.
    The same CTL with mask 0 at Q = S: L rises at S + 1, so every L = 0 is the work of the CTL start."""
    q = await period_start_vs_cut(dut, None, 2, 0, "")
    rises, _, end, s1, _, _ = await period_start_vs_cut(dut, q, 0, 0, "no CTL (mask 0)")
    assert (rises, end) == ([s1], 1), f"CTL start with mask 0 at Q = S: L rises at {rises}, ends {end}, want [{s1}], 1 (the cut alone sets L)"
    for d in (0, 1):
        rises, cnt, end, _, last, _ = await period_start_vs_cut(dut, q, 2, d, f"CTL start Q = S {d:+d}")
        assert (rises, end) == ([], 0), f"CTL start at Q = S {d:+d}: L rises at {rises}, ends {end}, want no rise, 0"
        assert cnt == (2, 2), f"CTL start at Q = S {d:+d}: count at Q, Q + 1 {cnt}, want (2, 2): no further unit is taken"
        assert last == 2, f"CTL start at Q = S {d:+d}: count at the end {last}, want 2 (no further unit is taken while the gate is inactive)"
    for d in (-1, -2):
        rises, cnt, end, s1, last, _ = await period_start_vs_cut(dut, q, 2, d, f"CTL start Q = S {d:+d}")
        assert cnt == (2, 1), f"CTL start at Q = S {d:+d}: count at Q, Q + 1 {cnt}, want (2, 1): the next unit is taken at Q + 1"
        assert (rises, end) == ([s1], 1), f"CTL start at Q = S {d:+d}: L rises at {rises}, ends {end}, want [{s1}] (S + 1), 1"
        assert last == 1, f"CTL start at Q = S {d:+d}: count at the end {last}, want 1 (one unit taken at Q + 1, no other)"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_period_start_empty_queue(dut):
    """Section 2, Gate goes inactive: "A start with Q <= S - 1 takes the next queued unit at Q + 1, and that unit is then
    cut: L <- 1. With an empty queue that start begins an idle unit: no L (UR <- 1 with SE = 0)"; "An idle unit sets
    nothing". ch1 period TX (B = 16, N = 8, SE = 0), gate CS, one unit 0xB4 queued: it is taken at the activation and the
    queue is empty (fixture: count 0). The gate is seen inactive at S inside bit 2 of 0xB4; CTL start of the running ch1
    with its channel edge at Q = S - 2. L never rises and is 0 at the end; UR is 1 at the end; the count stays 0.
    The same CTL with mask 0 at Q = S - 2: L rises at S + 1 (the cut of 0xB4 alone sets L) and UR stays 0."""
    q = await period_start_vs_cut(dut, None, 2, 0, "", units=(U0,))
    rises, _, end, s1, _, ur = await period_start_vs_cut(dut, q, 0, -2, "no CTL (mask 0)", units=(U0,))
    assert (rises, end, ur) == ([s1], 1, 0), f"CTL start with mask 0 at Q = S - 2: L rises at {rises}, ends {end}, UR {ur}, want [{s1}], 1, 0"
    rises, cnt, end, _, last, ur = await period_start_vs_cut(dut, q, 2, -2, "CTL start Q = S - 2, empty queue", units=(U0,))
    assert (rises, end) == ([], 0), f"CTL start at Q = S - 2, empty queue: L rises at {rises}, ends {end}, want no rise, 0"
    assert ur == 1, "CTL start at Q = S - 2, empty queue: UR = 0 at the end, want 1 (the start begins an idle unit, SE = 0)"
    assert (cnt, last) == ((0, 0), 0), f"CTL start at Q = S - 2, empty queue: count at Q, Q + 1 {cnt}, at the end {last}, want 0"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_cut_n1_same_sample(dut):
    """Section 2, Gate goes inactive, Borders: "a gate seen inactive in the same sample as the N-th MODE edge: that edge is
    not counted ... With N = 1 that edge is also the commit edge: the unit is only peeked, no L, and it goes out in the
    next frame". ch1 clock TX (SCK rise), N = 1, units 0, 1, 0 queued. CS rises in the same row as the one SCK rise (both
    driven at e0 + 1 ns, both in s1 from S = e0 + 2, section 5). MISO showed the 0 before the rise (the peek); the program
    sees no L (JC 28 on uo5); the next frame of 3 rises sends 0, 1, 0: the first unit again. FB = 0 and FB = 1 (SCK
    low 5). Gate-level safe (pads only). RTL also: the count is still 3 after the first frame, L never rises."""
    for fb in (0, 1):
        tag = f"N = 1, FB {fb}, CS rise with the rise"
        pads, mon, stp = await cut_boot(dut, cut_src([0, 1, 0], fb=fb, nm1=0))
        got, _ = await cut_at(dut, pads, mon, 1, 0, low=5 if fb else 3)
        await tick(dut, 40)
        assert got == [0], f"{tag}: fixture: MISO {got}, want [0] (the peeked unit)"
        assert not l_seen(mon), f"{tag}: the program saw L = 1 (JC 28): the unit was only peeked"
        if not GL:
            assert mon.rows[mon.e]["fc"] == 3, f"{tag}: count {mon.rows[mon.e]['fc']}, want 3 (the unit stays in the queue)"
        got, _ = await cut_frame(dut, pads, mon, 3, low=5 if fb else 3)
        await tick(dut, 40)
        assert got == [0, 1, 0], f"{tag}: next frame MISO {got}, want [0, 1, 0]"
        assert not l_seen(mon), f"{tag}: the program saw L = 1 (JC 28) after the next frame"
        if not GL:
            assert not mon.rises("lflag"), f"{tag}: L set at {mon.rises('lflag')}"
        stop(*stp)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_cut_fb_n1(dut):
    """Section 2, Gate goes inactive: "Ended: clock modes, the N-th MODE edge of the unit (the same with FB)"; "Clock modes:
    a unit with N = 1 can never be cut"; "A unit that is only peeked (load point passed, no commit edge yet) stays in the
    TX queue: nothing is lost, no L". ch1 clock TX (SCK rise), FB = 1, N = 1, units 0, 1, 0 queued; SCK high 3, low 5.
    CS rises 1 clock after the one SCK rise of the first unit (SCK still high), and 7 clocks after it (4 clocks after the
    SCK fall, the load point of the next unit with FB, section 2 TX; fixture for this case: section 1, FB: "Bit 0
    launches on the opposite edge and reaches the pad 3 to 4 clocks after it", so the 1 of the next unit is on MISO, driven,
    in the row after the CS rise row, one row before the gate is seen inactive). In both: MISO showed the 0 at the rise, the program
    sees no L (JC 28 on uo5), and the next frame sends 1, then 0. Gate-level safe (pads only). RTL also: L never rises,
    count 2 after the first frame (the unit is used)."""
    for off in (1, 7):
        tag = f"FB, N = 1, CS rise +{off}"
        pads, mon, stp = await cut_boot(dut, cut_src([0, 1, 0], fb=1, nm1=0))
        got, up = await cut_at(dut, pads, mon, 1, off, low=5)
        await tick(dut, 40)
        assert got == [0], f"{tag}: fixture: MISO {got}, want [0]"
        if off == 7:                            # SCK fell after row up - 4: bit 0 of the next unit on the pad from row up
            assert (mon.pad(up + 1, MISO), mon.oe(up + 1, MISO)) == (1, 1), \
                f"{tag}: fixture: MISO (pad, oe) {(mon.pad(up + 1, MISO), mon.oe(up + 1, MISO))} in the row after the CS rise row, want (1, 1)"
        assert not l_seen(mon), f"{tag}: the program saw L = 1 (JC 28): a unit with N = 1 was cut"
        if not GL:
            assert mon.rows[mon.e]["fc"] == 2, f"{tag}: count {mon.rows[mon.e]['fc']}, want 2"
        got, _ = await cut_frame(dut, pads, mon, 2, low=5)
        await tick(dut, 40)
        assert got == [1, 0], f"{tag}: next frame MISO {got}, want [1, 0]"
        assert not l_seen(mon), f"{tag}: the program saw L = 1 (JC 28) after the next frame"
        if not GL:
            assert not mon.rises("lflag"), f"{tag}: L set at {mon.rises('lflag')}"
        stop(*stp)


# ------------------------------------------------------------------ T11: refill of a running frame (owner 2027-01-01)

REFILL_N = 60
REFILL_DATA = [(37 * i + 5) & 0xFF for i in range(REFILL_N)]
REFILL_LOOPS = {  # name: (ops before the loop, the loop, units in push order)
    "LD PUSH DJNZ": ("    LDI  R7, 0\n", "m:\n    LD   R4, [R7]\n    PUSH 1, R4, 0, 1\n    DJNZ R6, m\n", REFILL_DATA),
    "stream PUSH DJNZ": ("    LDI  R0, 0\n    LDI  R1, 2\n    IN   R0, R0, R1\n", "m:\n    PUSH 1, R6, 0, 1\n    DJNZ R6, m\n",
                         list(range(REFILL_N, 0, -1))),
    "LD PUSH ST JMP DJNZ": ("    LDI  R7, 0\n    LDI  R3, 128\n",
                            "m:\n    LD   R4, [R7]\n    PUSH 1, R4, 0, 1\n    ST   [R3], R4\n    JMP  n\nn:\n    DJNZ R6, m\n", REFILL_DATA),
}
REFILL_TAIL = f"""    LDI  R1, 0x44
    LDI  R2, 2
    PSET R1, 0, R2
    PSET R1, 1, R2
    LDI  R1, 2
    LDI  R2, 0
    LDI  R3, 3
    WAIT R1, R2, R3
    LDI  R5, {(1 << 5) | 29}
    JC   R5, ur0
    HALT
ur0:
    LDI  R1, 0x55
    LDI  R2, 2
    PSET R1, 0, R2
    LDI  R5, {(1 << 5) | 28}
    JC   R5, l0
    HALT
l0:
    LDI  R1, 0x66
    PSET R1, 0, R2
    HALT
"""  # loop done: uo4 low for 2 clocks. WAIT type I of ch1 (CS high). JC 29: UR = 0 -> uo5 low. JC 28: L = 0 -> uo6 low.


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_spi_target_refill_loop(dut):
    """SPI target rules, T11: "The chip sends the units the program queued, in order. With nothing queued the unit is at
    the idle level ... and UR is set. The first unit of a frame must be queued before CS falls. For a frame longer than
    the queue the program refills it while the frame runs: a PUSH to a full queue waits (2.1)"; 2.1 No drop: "A TX queue
    never drops an entry. A PUSH never sets L"; 2.1 PUSH stall: "The op after a PUSH that waited starts at the edge its
    entry enters"; "A waiting PUSH does not stop a stream".
    ch1 as in ch_spi_target.asm (TX on MISO, SCK rise, gate CS low, N = 8, MSB first, IL = 1), started. The program then
    pushes 60 units in a loop: 34 fill the queue (2.1), the 35th PUSH waits. 800 clocks after the start (34 rounds of at
    most 5 ops and an LD, isa.md: one op per 2 clocks) one frame of 60 bytes, mode 0, SCK period 6 (T2), CS lead 8 (T3):
    one unit leaves per 48 clocks, so each of the other 26 PUSHes meets a full queue. Three loops, each its own run:
    LD / PUSH / DJNZ (the listing's loop); PUSH / DJNZ in a fetch stream (isa.md Streaming: "Start: a timed op with Rd=2
    (IN or PSET) followed by non-timed ops"; LDI, DJNZ and CH ops keep it), the unit is the loop counter 60 .. 1;
    LD / PUSH / ST / JMP / DJNZ.
    After the loop the program pulses uo4 low, waits for CS high (WAIT type I, section 4) and reads UR and L of ch1 with
    JC (29, 28: "Jumps if the bit is 0"): UR = 0 -> uo5 low, then L = 0 -> uo6 low.
    Pins: all 60 units on MISO, whole and in order; uo4 fell exactly once; uo5 and uo6 are high when CS rises and low
    after. Gate-level safe (pads only). RTL also: the count is 34 when CS falls (fixture) and 0 at the end, UR = L = 0;
    in the stream loop the first PUSHes commit 2 clocks apart (fixture: one op per clock). A PUSH waits if the count is 34
    in the clock after its commit (2.1: "waits in hardware while count = 34"): 26 of the 60 do (60 - 34). For each of
    them: no op commits before the edge at which the count goes up again (2.1: "no op commits while it waits"), and the
    next op (DJNZ, or ST in the third loop, both 1 clock) commits at that edge (2.1: "a 1-clock op commits at that
    edge")."""
    for name, (pre, loop, units) in REFILL_LOOPS.items():
        src = (cfg_src(1, MISO, cpin=SCK, gpin=CS, ge=1, nm1=7, msb=1, mode=1, dir=1, il=1) + ctl_src(2, START)
               + f"    LDI  R6, {REFILL_N}\n" + pre + loop + REFILL_TAIL)
        probes = None if GL else {k: (lambda k: lambda: sig(chan(dut, 1), k))(k) for k in ("lflag", "ur", "fc")}
        pads, mon, hl, task = await sboot(dut, src, REFILL_DATA, probes, host_oe=0x1C, host_val=1 << 2, pads_only=GL)
        await tick(dut, 800)
        assert mon.oe(mon.e, MISO) == 0 and mon.pad(mon.e, 4) == 1, f"{name}: fixture: MISO driven or uo4 low before the frame"
        f = mon.e + 1                           # spi_frame drives the CS fall after this row
        bits = await spi_frame(dut, pads, mon, 0, [0] * REFILL_N, 3, 3, 8)
        end = mon.e                             # the CS rise was driven after row end - 1: seen inactive at end + 1
        await tick(dut, 80)
        got = to_bytes(bits)
        assert got == units, f"{name}: MISO {[hex(x) for x in got]}, want the {REFILL_N} units in push order"
        falls = [e for e in range(1, mon.e + 1) if mon.pad(e, 4) == 0 and mon.pad(e - 1, 4) == 1]
        assert len(falls) == 1, f"{name}: uo4 fell at {falls}, want once (the loop ended once)"
        assert (mon.pad(end, 5), mon.pad(end, 6)) == (1, 1), f"{name}: uo5 or uo6 low before the program could see CS high"
        assert mon.pad(mon.e, 5) == 0, f"{name}: uo5 high: the program read UR = 1 after the frame (JC 29), or did not get there"
        assert mon.pad(mon.e, 6) == 0, f"{name}: uo6 high: the program read L = 1 after the frame (JC 28)"
        if not GL:
            r = mon.rows
            assert r[f]["fc"] == 34, f"{name}: fixture: count {r[f]['fc']} when CS falls, want 34 (queue full, a PUSH waiting)"
            assert (r[-1]["fc"], r[-1]["ur"], r[-1]["lflag"]) == (0, 0, 0), \
                f"{name}: (count, UR, L) at the end {(r[-1]['fc'], r[-1]['ur'], r[-1]['lflag'])}, want (0, 0, 0)"
            assert not mon.rises("ur") and not mon.rises("lflag"), f"{name}: UR at {mon.rises('ur')}, L at {mon.rises('lflag')}"
            pc = mon.commits(is_ch(2))
            waited = [p for p in pc if r[p]["fc"] == 34]
            assert len(waited) == REFILL_N - 34, f"{name}: {len(waited)} PUSHes met count 34, want {REFILL_N - 34}"
            for p in waited:
                n = next(e for e in range(p + 1, len(r)) if r[e]["fc"] > r[e - 1]["fc"])
                nxt = mon.commits(lambda w: True, after=p)[:1]
                assert nxt == [n], f"{name}: PUSH commit {p}, entry enters at {n}: the next op commits at {nxt}, want [{n}]"
            if name.startswith("stream"):
                assert pc[1] - pc[0] == 2, f"{name}: fixture: PUSH, DJNZ take {pc[1] - pc[0]} clocks, want 2 (not in a stream)"
        stop(task, mon, pads)


# ------------------------------------------------------------------ cut: flush, clear with start or stop, CTL stop inside a unit (owner 2027-01-01)

FLUSH_BIT = 0x08                             # section 4, CTL: Rs[3] flush the TX queue


async def ctl_cut_l(dut, q, mask, op, d, tag):
    """As ctl_vs_cut: 0xB4, 0x6D queued; CS rises after 3 bits of 0xB4, seen inactive at S; `CTL mask, op` has its channel
    edge at Q = S + d. q None: returns Q of a run of the same program. Else returns (edges where L rises, L at the end,
    S + 1)."""
    src = cut_src([U0, U1], tail="    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(mask, op) + "    HALT\n")
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    if q is None:
        q = (await until_commit(dut, mon, is_ch(3), n=2))[1] + 1
        stop(*stp)
        return q
    up = q - d - 2                           # CS rise driven after row up: S = up + 2 = Q - d
    while mon.e < up - 27:                   # cut_frame(3): CS rises 8 + 3 * 6 + 1 = 27 clocks after CS falls
        await tick(dut)
    assert len(mon.commits(is_ch(3))) == 1, f"{tag}: fixture: ch1 not started before CS falls, or the CTL came early"
    got, e_up = await cut_frame(dut, pads, mon, 3)
    await tick(dut, 20)
    r = mon.rows
    assert e_up == up and mon.chq(is_ch(3))[1] == q, f"{tag}: fixture: CS rise at {e_up}, want {up}; CTL edge {mon.chq(is_ch(3))[1]}, want {q}"
    assert got == msb_bits([U0])[:3] and r[min(q, up + 2) - 1]["fc"] == 1, f"{tag}: fixture: not inside the unit {U0:#x}"
    stop(*stp)
    return mon.rises("lflag"), r[-1]["lflag"], up + 3


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_flush_same_edge(dut):
    """Section 2, Gate goes inactive: "with the gate seen inactive at sample edge S ..., L is set at S + 1"; "A flush (CTL
    Rs[3]) at that edge changes nothing: it empties the queue, the unit in the shifter was cut by the gate, L <- 1"; "A CTL
    clear at the same edge as the cut loses: L stays 1". ch1 clock TX, N = 8, CS rises after 3 bits of 0xB4. CTL of ch1
    with flush only, and with flush + clear, with its channel edge at Q = S and Q = S + 1: L rises at S + 1 (once) and is
    1 at the end."""
    q = await ctl_cut_l(dut, None, 2, FLUSH_BIT, 0, "")
    for op, name in ((FLUSH_BIT, "flush"), (FLUSH_BIT | CLR, "flush + clear")):
        for d in (0, 1):
            tag = f"CTL {name} Q = S {d:+d}"
            rises, end, s1 = await ctl_cut_l(dut, q, 2, op, d, tag)
            assert (rises, end) == ([s1], 1), f"{tag}: L rises at {rises}, ends {end}, want [{s1}] (S + 1), 1"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_cut_clear_with_start_stop(dut):
    """Section 2, Gate goes inactive: "A CTL start or stop of the channel with its channel edge Q <= S + 1 wins for the unit
    it drops: no L for that unit"; "A CTL with clear and start or stop together at that edge: the start or stop wins, L is
    0 after it". ch1 clock TX, N = 8, CS rises after 3 bits of 0xB4. CTL of ch1 with clear + stop, and with clear + start,
    with its channel edge at Q = S and Q = S + 1: L never rises and is 0 at the end. The same CTL with mask 0 at Q = S:
    L rises at S + 1 and stays 1, so every L = 0 is the work of the CTL."""
    q = await ctl_cut_l(dut, None, 2, CLR | STOP, 0, "")
    for op, name in ((CLR | STOP, "clear + stop"), (CLR | START, "clear + start")):
        rises, end, s1 = await ctl_cut_l(dut, q, 0, op, 0, f"no CTL ({name}, mask 0)")
        assert (rises, end) == ([s1], 1), f"CTL {name} with mask 0 at Q = S: L rises at {rises}, ends {end}, want [{s1}], 1"
        for d in (0, 1):
            tag = f"CTL {name} Q = S {d:+d}"
            rises, end, _ = await ctl_cut_l(dut, q, 2, op, d, tag)
            assert (rises, end) == ([], 0), f"{tag}: L rises at {rises}, ends {end}, want no rise, 0"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_ctl_stop_inside_unit_no_l(dut):
    """Section 2, Gate goes inactive: "A CTL stop inside a unit with the gate active drops the unit and sets no L: the stop
    is the program's own act"; Ownership: "A channel owns DPIN when TX && run && (act || PD)"; section 4 CTL: "[1] stop".
    ch1 clock TX (SCK rise, N = 8, MSB first, gate CS), 0xB4, 0x6D, 0x93 queued. The program: CTL stop of ch1, a delay,
    CTL start of ch1, then the JC 28 loop that shows L on uo5. Q = the channel edge of the stop, from a run of the same
    program. CS falls 26 clocks before Q and stays low over Q; 3 SCK rises, the third is counted 3 clocks before Q
    (section 5: commit at e0 + 3). MISO showed 3 bits of 0xB4. CS rises 10 clocks after Q (the channel is stopped). After
    the CTL start a frame of 8 rises sends 0x6D. uo5 stays high (no L). RTL also: L never rises; the count is 2 from the
    first rise to the second frame and 1 after it; MISO is not driven in the row CS rises (stopped, gate still active)."""
    tail = ("    LDI  R5, 120\nd:\n    DJNZ R5, d\n" + ctl_src(2, STOP) + "    LDI  R5, 60\nd2:\n    DJNZ R5, d2\n"
            + ctl_src(2, START) + L_TO_PIN)
    src = cut_src([U0, U1, U2], tail=tail)
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    q = (await until_commit(dut, mon, is_ch(3), n=2))[1] + 1
    stop(*stp)
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    while mon.e < q - 26:
        await tick(dut)
    assert mon.e == q - 26 and len(mon.commits(is_ch(3))) == 1, "fixture: ch1 not started before CS falls, or the CTL stop came early"
    got, up = await cut_at(dut, pads, mon, 3, 16)            # rises at rows Q - 18, Q - 12, Q - 6; CS rises after row Q + 10
    q2 = (await until_commit(dut, mon, is_ch(3), n=3, settle=6))[2] + 1
    r = mon.rows
    assert mon.chq(is_ch(3))[1] == q and up == q + 10 and q2 > up + 2, \
        f"fixture: CTL stop edge {mon.chq(is_ch(3))[1]}, want {q}; CS rise at {up}, want {q + 10}; CTL start edge {q2}"
    assert got == msb_bits([U0])[:3] and r[q - 1]["fc"] == 2, f"fixture: not inside the unit {U0:#x}: MISO {got}, count {r[q - 1]['fc']}"
    assert mon.oe(up, MISO) == 0, "MISO driven 10 clocks after the CTL stop, with CS still low"
    assert r[mon.e]["fc"] == 2, f"count {r[mon.e]['fc']} after the stop and the start, want 2 (the stopped unit is gone, nothing else taken)"
    got, _ = await cut_frame(dut, pads, mon, 8)
    await tick(dut, 40)
    assert to_bytes(got) == [U1], f"frame after the CTL start: MISO {[hex(x) for x in to_bytes(got)]}, want {U1:#x}"
    assert not mon.rises("lflag") and not l_seen(mon), f"L set at {mon.rises('lflag')}, seen by JC {l_seen(mon)}: a CTL stop sets no L"
    assert mon.rows[mon.e]["fc"] == 1, f"count {mon.rows[mon.e]['fc']} at the end, want 1"
    stop(*stp)


async def first_unit_case(dut, q, d, tag):
    """ch1 as in ch_spi_target.asm (TX on MISO, SCK rise, N = 8, MSB first, IL = 1, gate CS low), started with an empty
    queue; after a delay one PUSH of 0xB4 with its channel edge Q (q None: returns Q of a run of the same program; the
    program does not depend on the pins). CS falls after row Q - d - 2, so the chip sees CS low at S = Q - d (section 5:
    S = e0 + 2); then a whole frame of 8 SCK rises. Returns (MISO bits, rows where UR rises, UR at the end)."""
    src = cut_src([], tail=f"    LDI  R5, 120\nd:\n    DJNZ R5, d\n    LDI  R4, {U0}\n    PUSH 1, R4, 0, 1\n    HALT\n")
    pads, mon, stp = await cut_boot(dut, src, settle=0)
    if q is None:
        q = (await until_commit(dut, mon, push_of(1)))[0] + 1
        stop(*stp)
        return q
    f = q - d - 2
    while mon.e < f:
        await tick(dut)
    assert mon.e == f and len(mon.commits(is_ch(3))) == 1, f"{tag}: fixture: row {mon.e}, want {f}; ch1 not started before CS falls"
    got, _ = await cut_frame(dut, pads, mon, 8)          # CS falls after row f
    await tick(dut, 20)
    r = mon.rows
    assert mon.chq(push_of(1)) == [q], f"{tag}: fixture: PUSH channel edge {mon.chq(push_of(1))}, want [{q}]"
    assert (r[q - 1]["fc"], r[q - 1]["ur"]) == (0, 0), f"{tag}: fixture: (count, UR) before the PUSH edge {(r[q - 1]['fc'], r[q - 1]['ur'])}, want (0, 0)"
    stop(*stp)
    return got, mon.rises("ur"), r[-1]["ur"]


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probes / cycle-exact RTL edges
async def test_spi_target_first_unit_border(dut):
    """T11: "The first unit of a frame must be queued before CS falls: the channel edge of its PUSH at least one clock
    before the edge at which the chip sees CS low (the same clock is not promised)"; "With nothing queued the unit is at
    the idle level the program set (IL) and UR is set". Section 5, Convention: "an input change at e0 + 1 ns is in s1
    from edge S = e0 + 2". Empty queue, one PUSH of 0xB4 with channel edge Q = S - 1 and Q = S - 3, then a frame of 8
    SCK rises: MISO = 0xB4 (not the idle 0xFF) and UR never rises. Q = S is not promised: not tested."""
    q = await first_unit_case(dut, None, 0, "")
    for d in (-1, -3):
        tag = f"PUSH Q = S {d:+d}"
        got, ur_rises, ur = await first_unit_case(dut, q, d, tag)
        assert to_bytes(got) == [U0], f"{tag}: MISO {[hex(x) for x in to_bytes(got)]}, want {U0:#x} (the pushed unit first)"
        assert (ur_rises, ur) == ([], 0), f"{tag}: UR rises at {ur_rises}, ends {ur}, want no rise, 0"


# ------------------------------------------------------------------ loss to ACK: the edges S, X_L, M, T, K (owner 2027-01-02)
# docs/channels.md 3.2, 3.3, 3.4, 6.2, 6.3 and section 5 (Convention, Host link). e0 = the row after which the gate pin
# (CS) goes inactive inside a unit. Every number is derived from these sentences:
#   S = e0 + 2             Convention: "an input change at e0 + 1 ns is in s1 from edge S = e0 + 2"
#   X_L = S + 1 = e0 + 3   3.2: "Cause 2: X_L = S + 1"
#   M = e0 + 4             Start: "M is the first edge for which, after edge M - 1, a channel is ready ..."; the channel is
#                          ready after edge X_L (6.3: "lp = 1 with pv = 0"), so M - 1 = X_L
#   P_i = M + 1 + (i-1) R  Transfers; the toggle is at P_i + R/2; L = 3 + 2 x count
#   T = M + 1 + (L-1) R + R/2   Last toggle. Count 0: T = e0 + 5 + 2.5 R
#   K = a + 3              ACK window: "A pin rise just after e0 gives K = e0 + 3"; a = the row after which the host raises
#                          uio[6]. a = T: K = e0 + 8 + 2.5 R

LINK_RATE = {4: 0, 8: 1, 16: 2, 32: 3}      # section 4, CTL link load: "R = 4 << Rd[1:0]"
K_AT = {4: 18, 8: 28, 16: 48, 32: 88}       # K - e0 for count 0 and a host rise just after T


def loss_src(c, r):
    """Channel c: RX from MOSI, SCK rise, MSB first, N = 8, gate CS (active low), NB = 0. One CTL starts it and loads
    the link: on, rate R, W = 256 (section 4)."""
    return (cfg_src(c, MOSI, cpin=SCK, gpin=CS, ge=1, nm1=7, msb=1, mode=1)
            + f"    LDI  R1, {1 << c}\n    LDI  R2, 0x41\n    LDI  R3, {0x08 | LINK_RATE[r]}\n    CTL  R1, R2, R3\n    HALT\n")


def hold_high(hl, until):
    """The host keeps uio[6] high (6.1: "High = busy") after every row below until[0]; hl.pin records it."""
    step = hl.step

    def f(e, tog, nib):
        hl.pin[e] = step(e, tog, nib) | int(e < until[0])
        return hl.pin[e]
    hl.step = f


def lp_edges(mon):
    """RTL probe lp of the channel: (edges where it rises, edges where it falls)."""
    r = mon.rows
    return mon.rises("lp"), [e for e in range(1, len(r)) if r[e - 1]["lp"] and not r[e]["lp"]]


async def loss_case(dut, tag, r=4, c=0, ack_delay=0, stored=(), prior=False, fall=None):
    """Channel c of loss_src, link rate R. Past the quiet time, CS falls, 3 SCK rises, CS rises after row e0 (a cut
    inside a unit). The host model ACKs `ack_delay` rows after the last toggle.
    prior: first a whole frame (0xC3) that the host takes and ACKs (the scan then starts at c + 1, 6.3).
    stored: these bytes are received whole in the cut frame before the 3 rises; the host holds uio[6] high from reset
    and lowers it after row e0 + 1, so s1(uio6) = 0 first after edge e0 + 3 = X_L and nothing is sent before.
    fall: a whole frame 0x5A whose CS fall is driven after row e0 + fall (gate-active sample at e0 + fall + 2).
    Fixtures: the link enable is seen on uio[7] oe (row Q + 1, section 5 Quiet time) and M = e0 + 4 >= Q + W + 1;
    uio[6] is driven low from 8 rows before e0 (stored: from row e0 + 1) to the row before the last toggle.
    Returns mon, hl, e0, p (the rows P_i of the loss message), msgs (the messages after the prior one)."""
    probes = None if GL else {"lp": (lambda h: lambda: sig(h, "lp"))(chan(dut, c))}
    pads, mon, hl, task = await sboot(dut, loss_src(c, r), probes=probes, host_oe=0x1C, host_val=1 << 2, pads_only=GL)
    hl.r, hl.ack_delay = r, ack_delay
    until = [1 << 30 if stored else 0]
    hold_high(hl, until)
    await tick(dut, 500)
    en = [e for e in range(1, mon.e + 1) if mon.oe(e, 15) and not mon.oe(e - 1, 15)]
    assert len(en) == 1 and not hl.xfers, f"{tag}: fixture: link enable (uio7 oe rise) at rows {en}, toggles {hl.xfers}"
    if prior:
        await spi_frame(dut, pads, mon, 0, [0xC3], 3, 3, 8)
        for _ in range(1500):
            if hl.acks:
                break
            await tick(dut)
        await tick(dut, 60)
        assert link_msgs(hl) == [("taken", c, 0, 1)], f"{tag}: fixture: messages before the cut {link_msgs(hl)}"
    n0, a0 = len(hl.msgs), len(hl.acks)
    if stored:
        await spi_frame(dut, pads, mon, 0, list(stored), 3, 3, 8, cs_up=False)
        until[0] = mon.e + 28                # low from row e0 + 1
    want_e0 = mon.e + 27                     # cut_frame(3): CS rises 8 + 2 * 6 + 7 clocks after its first row
    _, e0 = await cut_frame(dut, pads, mon, 3)
    assert e0 == want_e0, f"{tag}: fixture: CS rise after row {e0}, want {want_e0}"
    assert e0 + 4 >= en[0] - 1 + 256 + 1, f"{tag}: fixture: quiet time not over at M = {e0 + 4} (link pads at {en[0]})"
    if fall is not None:
        assert mon.e <= e0 + fall - 1, f"{tag}: fixture: too late for a CS fall at e0 + {fall} (row {mon.e - e0:+d})"
        while mon.e < e0 + fall - 1:
            await tick(dut)
        await spi_frame(dut, pads, mon, 0, [0x5A], 3, 3, 8)     # its CS fall is driven one row after the call
    for _ in range(3000):
        if len(hl.acks) > a0:
            break
        await tick(dut)
    await tick(dut, 400 if fall is not None else 20)
    p = [e0 + 5 + i * r for i in range(3 + 2 * len(stored))]
    high = [x for x in range(e0 + 1 if stored else e0 - 8, p[-1] + r // 2) if hl.pin[x]]
    assert not high, f"{tag}: fixture: the host drove uio[6] high after rows {high}"
    if stored:
        assert all(hl.pin[x] for x in range(e0 - 8, e0 + 1)), f"{tag}: fixture: uio[6] not high up to row e0"
    stop(task, mon, pads)
    return dict(mon=mon, hl=hl, e0=e0, p=p, msgs=hl.msgs[n0:])


def nib_rows(mon, p, r):
    """uo[3:0] in the rows P .. P + R - 1 (section 5, Transfers: changes at P_i, "Setup = R/2, hold = R/2")."""
    return [mon.rows[x]["uo"] & 0xF for x in range(p, p + r)]


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_loss_to_ack_edges(dut):
    """3.2: "Cause 2: X_L = S + 1, S = the sample edge at which the gate is seen inactive". Section 5, Start: "M is the
    first edge for which, after edge M - 1, a channel is ready, s1(uio6) = 0, no message is unACKed and the quiet time is
    over"; Transfers: "uo[3:0] changes at P_i = M + 1 + (i-1) x R. uio[7] toggles at P_i + R/2"; Last toggle: "T = M + 1 +
    (L-1) x R + R/2"; ACK window: "The ACK is registered at K = S + 1. A pin rise just after e0 gives K = e0 + 3". 3.3:
    "Count 0 is legal"; 6.2: transfer 1 = loss, ch; transfer 2 = seq, 0, count[5:4]; transfer 3 = count[3:0]; 6.4: "The
    first message has seq 0".
    ch0 gated RX, store empty, link idle, uio[6] low, R = 4, 8, 16, 32. CS rises after row e0 with 3 bits in: M = e0 + 4,
    so uo[3:0] shows 1000, 0000, 0000 from rows e0 + 5 + (i-1) R for R rows each, uio[7] toggles at those rows + R/2 and
    nowhere else, T = e0 + 5 + 2.5 R. The host raises uio[6] after row T. Gate-level safe (pads only) up to here.
    RTL also (probe lp): lp rises at X_L = e0 + 3 and falls at K = e0 + 18, 28, 48, 88."""
    for r in (4, 8, 16, 32):
        tag = f"R = {r}"
        o = await loss_case(dut, tag, r=r)
        mon, hl, e0, p = o["mon"], o["hl"], o["e0"], o["p"]
        t = p[2] + r // 2
        assert t + 3 == e0 + K_AT[r], f"{tag}: derivation: T + 3 = e0 + {t + 3 - e0}, table {K_AT[r]}"
        assert link_msgs(hl) == [("taken", 0, 1, 0)], f"{tag}: messages {link_msgs(hl)}, want one ch0 loss, count 0"
        for i, nib in enumerate((0b1000, 0, 0)):
            got = nib_rows(mon, p[i], r)
            assert got == [nib] * r, f"{tag}: uo[3:0] in rows e0 + {p[i] - e0} .. + {r - 1}: {got}, want {nib:04b} (transfer {i + 1})"
        togs = [x[0] - e0 for x in hl.xfers]
        assert togs == [x + r // 2 - e0 for x in p], f"{tag}: uio[7] toggles at e0 + {togs}, want e0 + {[x + r // 2 - e0 for x in p]}"
        assert hl.acks == [t], f"{tag}: fixture: host rise after row {hl.acks}, want T = {t}"
        if not GL:
            up, down = lp_edges(mon)
            assert up == [e0 + 3], f"{tag}: lp rises at e0 + {[x - e0 for x in up]}, want e0 + 3 (X_L = S + 1)"
            assert down == [e0 + K_AT[r]], f"{tag}: lp cleared at e0 + {[x - e0 for x in down]}, want K = e0 + {K_AT[r]}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_loss_message_start_no_scan_cost(dut):
    """Section 5, Start: "M is the first edge for which, after edge M - 1, a channel is ready, s1(uio6) = 0, no message is
    unACKed and the quiet time is over; the scan of 6.3 takes no clocks". 6.3: "After the ACK of channel c, the scan
    starts at c + 1 mod 8. After reset or a CTL link load, it starts at 0".
    R = 4. The losing channel is ch0 or ch7 (the only channel set up). Scan start 0: no message since the link load.
    Scan start c + 1: the host took and ACKed one unit of the same channel before (the losing channel is then the last
    one in the scan). In all four runs M = e0 + 4: transfer 1 (loss, ch) is on uo[3:0] in rows e0 + 5 .. e0 + 8 and the
    first toggle is at e0 + 7. Gate-level safe (pads only)."""
    for c in (0, 7):
        for prior in (False, True):
            tag = f"ch{c}, scan starts at {(c + 1) % 8 if prior else 0}"
            o = await loss_case(dut, tag, c=c, prior=prior)
            mon, e0, p, m = o["mon"], o["e0"], o["p"], o["msgs"]
            got = [(x["status"], x.get("ch"), x.get("loss"), x.get("count")) for x in m]
            assert got == [("taken", c, 1, 0)], f"{tag}: messages after the cut {got}, want one ch{c} loss, count 0"
            first, rows = m[0]["xfers"][0][0], nib_rows(mon, p[0], 4)
            assert first == e0 + 7 and rows == [8 | c] * 4, \
                f"{tag}: first toggle at e0 + {first - e0}, uo[3:0] in rows e0 + 5 .. 8 {rows}; want e0 + 7 and {8 | c:04b} (M = e0 + 4)"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_loss_to_ack_with_stored_units(dut):
    """3.3: "A message of channel c has loss = 1 exactly when, from the flops after edge M - 1: lp = 1, pv = 0, and qc <=
    the message's unit limit (6.2). The message then carries all stored units, and the loss is right after them"; 6.2:
    "Unit limit = 32, 16 for bpu = 1, 2". Section 5: "L = 3 + 2 x count", "T = M + 1 + (L-1) x R + R/2", "A pin rise just
    after e0 gives K = e0 + 3"; Start: "after edge M - 1, a channel is ready, s1(uio6) = 0".
    R = 4, ch0. The host holds uio[6] high (busy) while 0x5A, 0xC3, 0x81 are received whole, so they stay stored; the
    frame is then cut after 3 more bits (CS rises after row e0) and the host lowers uio[6] after row e0 + 1, so s1(uio6)
    is 0 first after edge e0 + 3 = X_L: M = e0 + 4. One message: loss 1, count 3, the three bytes; 9 toggles, the last
    at T = e0 + 39. The host raises uio[6] after row T. Gate-level safe (pads only) up to here.
    RTL also (probe lp): lp rises at e0 + 3 and falls at K = e0 + 42."""
    data = [0x5A, 0xC3, 0x81]
    o = await loss_case(dut, "3 stored", stored=data)
    mon, hl, e0, p = o["mon"], o["hl"], o["e0"], o["p"]
    assert link_msgs(hl) == [("taken", 0, 1, 3)] and host_bytes(hl, 0) == data, \
        f"messages {link_msgs(hl)}, bytes {[hex(b) for b in host_bytes(hl, 0)]}; want one ch0 message, loss 1, count 3, {data}"
    togs = [x[0] - e0 for x in hl.xfers]
    assert togs == [7 + 4 * i for i in range(9)], f"uio[7] toggles at e0 + {togs}, want e0 + 7 .. e0 + 39, 4 apart (T = e0 + 39)"
    assert hl.acks == [e0 + 39], f"fixture: host rise after row {hl.acks}, want T = {e0 + 39}"
    if not GL:
        up, down = lp_edges(mon)
        assert (up, down) == ([e0 + 3], [e0 + 42]), \
            f"lp rises at e0 + {[x - e0 for x in up]}, cleared at e0 + {[x - e0 for x in down]}; want e0 + 3 and K = e0 + 42"


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probe (lp)
async def test_loss_to_ack_late_host(dut):
    """Section 5, ACK window: "O = T + 1. ACK = s1(uio6) low after edge S - 1 and high after edge S, with S - 1 >= O and
    S <= O + W. The ACK is registered at K = S + 1. A pin rise just after e0 gives K = e0 + 3".
    R = 4, ch0, store empty, count 0: T = e0 + 15. The host raises uio[6] after row T + 10 = e0 + 25 (inside the window,
    W = 256): lp rises at X_L = e0 + 3 and is cleared at K = e0 + 28, not earlier."""
    o = await loss_case(dut, "late host", ack_delay=10)
    mon, hl, e0 = o["mon"], o["hl"], o["e0"]
    assert link_msgs(hl) == [("taken", 0, 1, 0)] and hl.acks == [e0 + 25], \
        f"fixture: messages {link_msgs(hl)}, host rise after row e0 + {[x - e0 for x in hl.acks]}; want one loss message, e0 + 25"
    up, down = lp_edges(mon)
    assert (up, down) == ([e0 + 3], [e0 + 28]), \
        f"lp rises at e0 + {[x - e0 for x in up]}, cleared at e0 + {[x - e0 for x in down]}; want e0 + 3 and K = e0 + 28"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_restart_border_after_ack(dut):
    """3.4, GE = 1: "the first activation (a gate-inactive sample, then a gate-active sample) whose active sample is after
    the edge where lp cleared: with lp cleared at K, the active sample must be at K + 1 or later; an active sample at K
    does not count. If the gate is active at that edge, the channel waits for inactive, then active". Section 1: "a frame
    that starts before the host has ACKed the loss message is missed whole, with no second loss message".
    R = 4, ch0, store empty, the host raises uio[6] after row T = e0 + 15: K = e0 + 18 (section 5). A whole frame 0x5A
    whose CS fall is driven after row f is seen active at f + 2 (Convention). f = e0 + 17 (active sample at K + 1): the
    host gets 0x5A in a message with loss 0. f = e0 + 16 (at K) and f = e0 + 15 (at K - 1): no unit and no second loss
    message in 400 clocks. Gate-level safe (pads only)."""
    for fall, at, whole in ((17, "K + 1", True), (16, "K", False), (15, "K - 1", False)):
        tag = f"active sample at {at}"
        o = await loss_case(dut, tag, fall=fall)
        hl, e0 = o["hl"], o["e0"]
        assert hl.acks[:1] == [e0 + 15], f"{tag}: fixture: host rise after row e0 + {[x - e0 for x in hl.acks]}, want e0 + 15 first"
        want = [("taken", 0, 1, 0)] + ([("taken", 0, 0, 1)] if whole else [])
        assert link_msgs(hl) == want and host_bytes(hl, 0) == ([0x5A] if whole else []), \
            f"{tag}: messages {link_msgs(hl)}, host bytes {[hex(b) for b in host_bytes(hl, 0)]}; want {want}"


# ------------------------------------------------------------------ CTL flush on an RX channel

RX_FLUSH_PAD = 10                            # LDI ops between the WAIT and the flush CTL (set-up only, checked by the fixture)


def rx_flush_src():
    """ch0 as in loss_src (gated RX, NB = 0), started with the link on (R = 4, W = 256). Then WAIT on ch0 type F
    (section 4: "100 F | RX: qc > 0"), no timeout, and a CTL on ch0 with Rs[3] (flush) only."""
    return (cfg_src(0, MOSI, cpin=SCK, gpin=CS, ge=1, nm1=7, msb=1, mode=1)
            + "    LDI  R1, 1\n    LDI  R2, 0x41\n    LDI  R3, 0x08\n    CTL  R1, R2, R3\n"
            + "    LDI  R0, 0\n    LDI  R2, 0x04\n    WAIT R1, R0, R2\n"
            + f"    LDI  R4, {FLUSH_BIT}\n" + "    LDI  R5, 0\n" * RX_FLUSH_PAD
            + "    CTL  R1, R4, R0\n    HALT\n")


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # RTL probe (the commit edge of the CTL, fixture)
async def test_rx_flush_no_effect(dut):
    """Section 4, CTL: "[3] flush the TX queue (an RX channel: no effect)". 6.1: uio[6] "High = busy"; 6.2: "Units =
    min(qc, limit)"; 3.3: loss = 1 only with lp = 1; T10: "in order".
    ch0 gated RX to the host, the host busy from the start. One frame of 0x5A, 0xC3, SCK period 12. The program waits
    for a stored unit (WAIT type F, no timeout), then does CTL with Rs = 0x08 on ch0.
    Fixture (section 5: a pin change after row e0 is in s1 from S = e0 + 2, a clock-mode edge is counted in (S, S + 1),
    "Unit done at X = S + 1"): the channel edge Q of that CTL is after the edge that counts SCK rise 9 and before the
    edge X of unit 2; nothing went to the host before the release.
    Then the host is released: one message, channel 0, loss 0, count 2, bytes 0x5A, 0xC3; nothing else in 400 clocks."""
    data = [0x5A, 0xC3]
    probes = {k: (lambda k: lambda: sig(chan(dut, 0), k))(k) for k in ("uv", "lflag")}
    pads, mon, hl, task = await sboot(dut, rx_flush_src(), probes=probes, host_oe=0x1C, host_val=1 << 2)
    hl.busy()
    await tick(dut, 500)
    f = mon.e + 1                           # spi_frame: CS falls after row f, SCK rise j (from 0) after row f + 8 + 12 j
    await spi_frame(dut, pads, mon, 0, data, 6, 6, 8)
    await tick(dut, 100)
    q = mon.chq(is_ch(3))
    lo, hi = f + 8 + 8 * 12 + 3, f + 8 + 15 * 12 + 3
    assert len(q) == 2 and lo < q[1] < hi, \
        f"fixture: CTL channel edges {q}; want 2, the second inside unit 2 (after edge {lo}, before edge {hi})"
    r0 = mon.rows[q[1]]                     # at Q, before unit 2 is done: uv is still the one unit 1 set
    assert (r0["uv"], r0["lflag"]) == (1, 0), f"at Q: (uv, L) {(r0['uv'], r0['lflag'])}, want (1, 0)"
    assert not hl.xfers and not hl.msgs, f"fixture: the host was not busy: messages {link_msgs(hl)}"
    r = mon.rows[mon.e]                     # section 2, RX unit done: "Slot 0 <- unit, uv <- 1"; NB = 0 sets no L
    assert (r["uv"], r["lflag"]) == (1, 0), f"flush changed uv or L of the RX channel: (uv, L) {(r['uv'], r['lflag'])}, want (1, 0)"
    hl.release()
    await host_wait(dut, hl, 0, len(data))
    await tick(dut, 400)
    assert link_msgs(hl) == [("taken", 0, 0, 2)] and host_bytes(hl, 0) == data, \
        f"messages {link_msgs(hl)}, bytes {[hex(b) for b in host_bytes(hl, 0)]}; want one ch0 message, loss 0, count 2, " \
        f"{[hex(b) for b in data]}"
    stop(task, mon, pads)


# ------------------------------------------------------------------ SPI target examples: long list, store, two targets
# docs/channels.md "SPI target: rules" T1 to T13 (owner approved 2027-01-01), sections 1, 2, 2.1, 3, 5, 6, docs/isa.md
# and the headers of ch_spi_target_long.asm, ch_spi_target_store.asm and ch_spi_target_two.asm. Every expected value
# comes from a rule or from a listing header, none from a run. Mode 0, 8 bits, MSB first, as the listings are.

import re  # noqa: E402

LONG, STORE, TWO = "ch_spi_target_long.asm", "ch_spi_target_store.asm", "ch_spi_target_two.asm"
CSB = 9                                      # ch_spi_target_two.asm: "Target B: CS uio1 (9)"
T_A, T_B = (CS,), (CSB,)


def equ(src, **kw):
    """The listing text with the values of these .equ constants replaced. Nothing else changes."""
    for k, v in kw.items():
        src, n = re.subn(rf"(?m)^\.equ {k},.*$", f".equ {k}, {v}", src)
        assert n == 1, f"fixture: .equ {k} found {n} times"
    return src


def t_data(n, a, b):
    """n units, none of them 0x00 or 0xFF: an idle unit (N x IL, T11) never equals a unit of a list."""
    return [(a * i + b) % 251 + 2 for i in range(n)]


def first_diff(got, want):
    i = next((i for i, (g, w) in enumerate(zip(got, want)) if g != w), min(len(got), len(want)))
    return f"{len(got)} long, want {len(want)}; first difference at index {i}: {got[i:i + 4]}, want {want[i:i + 4]}"


async def t_boot(dut, src, dmem, chans=(1,), wait=1000):
    """Reset, load dmem and the program with CS A (uio2) and CS B (uio1) high, SCK and MOSI low, then a fixed wait for
    the set-up (isa.md: at most 3 clocks per op here; the listings' headers: 7 clocks per pass of a first-units loop, at
    most 34 passes per list; two lists: about 550 clocks). RTL: probes L, UR and count of the TX channels `chans`
    (keys lflag1, ur1, fc1). Gate level: pads only. T6: MISO is not driven while every CS is high."""
    probes = None if GL else {f"{k}{c}": (lambda c, k: lambda: sig(chan(dut, c), k))(c, k)
                              for c in chans for k in ("lflag", "ur", "fc")}
    pads, mon, hl, task = await sboot(dut, src, dmem, probes, host_oe=0x1E, host_val=(1 << 2) | (1 << 1), pads_only=GL)
    await tick(dut, wait)
    assert mon.oe(mon.e, MISO) == 0, "MISO driven with every CS high (T6)"
    return pads, mon, hl, task


async def t_frame(dut, pads, mon, mosi, nbits=None, h=3, lead=8, lag=None, cs=T_A, lo=None, hi=None, oe=1, mode=0):
    """One mode 0 frame as the TB controller (other modes: the last paragraph). Rows as in spi_frame: a pin is driven after row mon.e, MISO is latched at
    each SCK rise from the pad row before it. The CS pins `cs` fall (none: traffic with every CS high), the first SCK
    rise comes `lead` clocks later (T3), SCK is h clocks high and h clocks low (T2: period 2h >= 6), MOSI changes at
    the SCK fall, the CS pins rise `lag` clocks after the last SCK fall (default h: half an SCK period, T4).
    nbits: only the first nbits bits are clocked (a cut inside a unit). lo / hi: {bit index: extra clocks} of SCK low
    before that rise / SCK high after it (T2: "SCK may pause any time with CS low").
    oe: the MISO output enable wanted in each latched row. Returns (MISO bits, the row after which CS rose).
    mode = 2 x (SCK idle level) + (1 if the controller samples on the second edge of a bit). The caller has SCK at its
    idle level before the call. The first SCK edge of a bit comes where the rise comes in mode 0, the second h clocks
    later (lo / hi: before / after the first edge). MISO is latched at the sampling edge, from the pad row before it.
    MOSI changes at the other edge; when the first edge samples, bit 0 is set at the CS fall."""
    lo, hi = lo or {}, hi or {}
    idle, second = mode >> 1, mode & 1
    for p in cs:
        set_uio(pads, p, 0)
    got, low = [], lead

    def latch(j):
        got.append(mon.pad(mon.e - 1, MISO))
        assert mon.oe(mon.e - 1, MISO) == oe, f"MISO output enable {1 - oe} at the sampling edge of bit {j}, want {oe}"

    for j, b in enumerate(msb_bits(mosi)[:nbits]):
        if not second:
            set_uio(pads, MOSI, b)
        await tick(dut, low + lo.get(j, 0))
        set_uio(pads, SCK, 1 - idle)
        if second:
            set_uio(pads, MOSI, b)
        else:
            latch(j)
        await tick(dut, h + hi.get(j, 0))
        set_uio(pads, SCK, idle)
        if second:
            latch(j)
        low = h
    await tick(dut, h if lag is None else lag)
    for p in cs:
        set_uio(pads, p, 1)
    return got, mon.e


def rev8(b):
    """The 8 bits of b in the other order."""
    return int(f"{b:08b}"[::-1], 2)


async def t_frames(dut, pads, mon, plan, gap=6, lsb=0, **kw):
    """Frames one after the other. plan: [(CS pins, units)]; the MOSI units are one running list. CS is high for `gap`
    clocks at the pins between two frames (T5: one SCK period), and MISO must be released by then (T6; section 2: the
    gate "releases DPIN"). Returns [(MISO bytes, MOSI bytes)], one pair per frame.
    lsb = 1: the lowest bit of each 8-bit unit is first on both lines (section 2, TX: "LSB first sends bit 0 first");
    the bytes returned are unit values, as with lsb = 0."""
    rx = t_data(sum(n for _, n in plan), 59, 17)
    out, i = [], 0
    for cs, n in plan:
        bits, _ = await t_frame(dut, pads, mon, [rev8(b) if lsb else b for b in rx[i:i + n]], cs=cs, **kw)
        out.append(([rev8(b) if lsb else b for b in to_bytes(bits)], rx[i:i + n]))
        i += n
        await tick(dut, gap)
        assert mon.oe(mon.e, MISO) == 0, f"MISO still driven {gap} clocks after CS rose (T6)"
    return out


async def t_host(dut, hl, want, tag):
    """T10: "Received units go to the host, in order, with their channel number". want: {channel: bytes}; no other
    channel has a message, and no message has a loss (3.6: no loss when the ACKs keep up)."""
    for ch, w in want.items():
        await host_wait(dut, hl, ch, len(w))
    await tick(dut, 60)
    got = {ch: host_bytes(hl, ch) for ch in set(want) | {m["ch"] for m in hl.taken()}}
    for ch in sorted(got):
        assert got[ch] == want.get(ch, []), f"{tag}: host, channel {ch}: {first_diff(got[ch], want.get(ch, []))}"
    no_loss(hl, tag)


def t_flags(mon, c):
    """RTL probes of TX channel c in the last row: (UR, L, count)."""
    r = mon.rows[mon.e]
    return r[f"ur{c}"], r[f"lflag{c}"], r[f"fc{c}"]


# ---- ch_spi_target_long.asm

async def long_case(dut, tag, first, rest, sizes, h=3, il=1, wait=1000, cfg=None, mode=0, **kw):
    """ch_spi_target_long.asm with the constants FIRST and REST (header: "Send list: dmem[0 .. N - 1], N = FIRST +
    REST"). Frames of `sizes` units, SCK period 2h, CS low h clocks after the last SCK edge (T4) and high 2h clocks
    between two frames (T5). The frames together are at least as long as the list.
    T11: MISO = the list in order, then units at the idle level (header: IL = 1, 0xFF). T10: the MOSI units reach the
    host in order on channel 0. il = 0: CFGB Rs[3] (section 4: "Rs[3] IL") is 0 in the constant TXRS, so the idle unit
    is 0x00; t_frame also wants MISO driven there.
    cfg: other values for the listing's constants RXCFG and TXCFG. mode: the SPI mode of the TB controller (t_frame);
    SCK goes to its idle level with CS high, one SCK period before the first frame (T7: "Traffic with CS high is
    ignored"; T5).
    RTL also: the count is min(N, 34) when CS first falls (fixture: 2.1, "count (0..34)", the 35th PUSH waits); at the
    end the count is 0 and L is 0; UR is 1 only if a unit was clocked after the list (section 2, TX: a load point "only
    peeks", the next MODE edge "sends an idle unit (N x IL) and sets UR"). Returns (mon, the row of the first CS fall)."""
    n, total = first + rest, sum(sizes)
    assert total >= n, "fixture: the frames must use up the list"
    tx = t_data(n, 73, 41)
    src = equ(listing(LONG), FIRST=first, REST=rest)
    if not il:
        assert ".equ TXRS, 0x29" in src, "fixture: the CFGB Rs of ch1"
        src = equ(src, TXRS="0x21")
    src = equ(src, **(cfg or {}))
    pads, mon, hl, task = await t_boot(dut, src, tx, wait=wait)
    if mode >> 1:
        set_uio(pads, SCK, 1)
        await tick(dut, 2 * h)
    f = mon.e
    fr = await t_frames(dut, pads, mon, [(T_A, k) for k in sizes], gap=2 * h, h=h, mode=mode, **kw)
    got, rx = [b for m, _ in fr for b in m], [b for _, m in fr for b in m]
    want = tx + [0xFF if il else 0x00] * (total - n)
    assert got == want, f"{tag}: MISO {first_diff(got, want)}"
    await t_host(dut, hl, {0: rx}, tag)
    if not GL:
        assert mon.rows[f]["fc1"] == min(n, 34), f"{tag}: fixture: count {mon.rows[f]['fc1']} when CS falls, want {min(n, 34)}"
        assert t_flags(mon, 1) == (int(total > n), 0, 0), f"{tag}: ch1 (UR, L, count) {t_flags(mon, 1)}, want {(int(total > n), 0, 0)}"
    stop(task, mon, pads)
    return mon, f


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time; gate level: test_spi_target_long_pads_only
async def test_spi_target_long_100(dut):
    """T11: "The chip sends the units the program queued, in order ... For a frame longer than the queue the program
    refills it while the frame runs: a PUSH to a full queue waits (2.1)". T10: "Received units go to the host, in order,
    with their channel number". ch_spi_target_long.asm as it is (FIRST 34, REST 66): one frame of 100 units, SCK period
    6 (T2): MISO = dmem[0 .. 99] in order, the host gets the 100 MOSI units in order on channel 0, no loss."""
    await long_case(dut, "100 units", 34, 66, [100])


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_fall_edge(dut):
    """T1: "Modes 0 to 3 ... Set by program constants". Section 2, MODE: "01 rise, 10 fall"; section 4, CFGB: "Rp[7:6]
    MODE". Section 5, Clock-mode edge: "RX samples s1(DPIN) in that cycle ... TX: q at S + 1, pad at S + 2";
    Activation: "Gate: A = S of the gate edge. TX bit 0 (the peek): q at A + 1, pad at A + 2". Section 2, TX: a load
    point is "activation, the N-th MODE edge".
    ch_spi_target_long.asm with RXCFG = TXCFG = 0xA7 (MODE 10 fall, MSB first, N = 8), FIRST 34, REST 66. The TB
    controller samples MISO on the SCK fall and changes MOSI on the SCK rise (bit 0 at the CS fall when the fall is
    the first edge): the two SPI modes that sample on the fall, mode 1 (SCK idle low) and mode 2 (SCK idle high). One
    frame of 100 units, SCK period 6 (T2), CS fall to the first fall 11 and 8 clocks (T3). Expected as in
    test_spi_target_long_100: MISO = dmem[0 .. 99] in order (T11), the host gets the 100 MOSI units in order on
    channel 0, no loss (T10)."""
    for mode in (1, 2):
        await long_case(dut, f"fall edge, mode {mode}", 34, 66, [100], cfg={"RXCFG": "0xA7", "TXCFG": "0xA7"}, mode=mode)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_lsb_first(dut):
    """T1: "MSB or LSB first ... Set by program constants". Section 2: MSB "1 = MSB first"; section 4, CFGB: "Rp[5]
    MSB". Section 2, TX: "LSB first sends bit 0 first"; Unit layout: "Right-justified in [N-1:0] ... LSB first: insert
    at bit N-1, lower bits shift down".
    ch_spi_target_long.asm with RXCFG = TXCFG = 0x47 (MODE 01 rise, MSB bit 0, N = 8), FIRST 34, REST 66. The TB
    controller is in mode 0 and puts the lowest bit of each unit first on MOSI and takes the first MISO bit as the
    lowest. One frame of 100 units, SCK period 6 (T2). Expected as in test_spi_target_long_100: MISO = dmem[0 .. 99]
    in order (T11), the host gets the 100 MOSI units in order on channel 0, no loss (T10)."""
    both = t_data(100, 73, 41) + t_data(100, 59, 17)    # the send list and the MOSI units of long_case
    assert all(rev8(b) != b for b in both[:1] + both[100:101]), "fixture: the first units read the same in both bit orders"
    await long_case(dut, "LSB first", 34, 66, [100], cfg={"RXCFG": "0x47", "TXCFG": "0x47"}, lsb=1)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_lengths(dut):
    """T11: "The chip sends the units the program queued, in order". Header: "N = FIRST + REST = 1 to 256. FIRST = units
    queued before the start, 1 to 34. REST = units pushed after the start, 0 to 222". N = 1 (1 + 0), 34 (34 + 0),
    35 (34 + 1) and 256 (34 + 222), one frame of N units each: MISO = the list, the host gets the MOSI units, UR = 0."""
    for first, rest in ((1, 0), (34, 0), (34, 1), (34, 222)):
        await long_case(dut, f"FIRST {first} REST {rest}", first, rest, [first + rest])


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_slow_and_pause(dut):
    """T2: "No lower speed limit; SCK may pause any time with CS low". FIRST 3, REST 2, one frame of 5 units.
    a) SCK at 100 kHz: 300 clocks high, 300 low (60 MHz / 100 kHz = 600).
    b) SCK period 6 with three pauses of 600 clocks: SCK low inside unit 2 (before bit 11 of the frame), SCK high
    inside unit 3 (bit 18), SCK low between units 3 and 4 (before bit 24).
    Both: MISO = the list in order, the host gets the MOSI units in order, no loss."""
    await long_case(dut, "100 kHz", 3, 2, [5], h=300)
    await long_case(dut, "pauses", 3, 2, [5], lo={11: 600, 24: 600}, hi={18: 600})


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_back_to_back(dut):
    """T4: "CS stays low >= half an SCK period after the last SCK edge". T5: "CS stays high >= one SCK period between
    frames". SCK period 6: CS rises 3 clocks after the last SCK fall and is high for 6 clocks. Frames of 1, 2, 40, 7
    and 50 units, back to back: MISO over the frames = dmem[0 .. 99] in order (T11), the host gets all MOSI units in
    order, no loss (T10)."""
    await long_case(dut, "back to back", 34, 66, [1, 2, 40, 7, 50])


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_long_short_frame(dut):
    """T11: "The chip sends the units the program queued, in order". Header: "A frame shorter than the list: the rest
    goes out in the next frames". A frame of 10 units, then one of 90: the second frame starts with unit 11."""
    await long_case(dut, "10 + 90", 34, 66, [10, 90])


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_long_frame_past_list(dut):
    """T11: "With nothing queued the unit is at the idle level the program set (IL) and UR is set". Header: "After the
    list: the idle level (0xFF) goes out and UR is set". FIRST 3, REST 2, one frame of 8 units: MISO = the 5 units, then
    3 units at the idle level: 0xFF with IL = 1 (the listing), 0x00 and driven with IL = 0. The host gets all 8 MOSI
    units. Gate-level safe (pads only).
    RTL also: UR rises once, at S + 1 of the first SCK rise after the list (section 2, TX: "The first MODE edge after
    the load point ... sends an idle unit (N x IL) and sets UR"; section 5: "commits the unit at its S + 1", "an input
    change at e0 + 1 ns is in s1 from edge S = e0 + 2"): rise 41 is driven after row f + 8 + 40 x 6, so UR at that + 3."""
    for il in (1, 0):
        mon, f = await long_case(dut, f"IL {il}", 3, 2, [8], il=il)
        if not GL:
            assert mon.rises("ur1") == [f + 8 + 40 * 6 + 3], f"IL {il}: UR rises at {mon.rises('ur1')}, want [{f + 8 + 40 * 6 + 3}]"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_long_store_full(dut):
    """T9: "Full receive store (32 units): loss, cause 1. An SPI target cannot make the controller wait. MISO is not
    affected". 3.3: the message with loss = 1 "carries all stored units, and the loss is right after them"; 6.2: "Unit
    limit = 32" for 1-byte units; 6.1: uio[6] "High = busy". Section 10, check 8: "host busy, 40 units: loss = 1,
    count = 32, bytes 1..32. Units 33..40 ignored".
    ch_spi_target_long.asm as it is. The host is busy from before the frame; one frame of 40 units, SCK period 6; then
    the host is ready. MISO = dmem[0 .. 39]. The host gets one message: channel 0, loss 1, count 32, MOSI units 1 to
    32, and nothing more in 400 clocks. Gate-level safe (pads only)."""
    tx = t_data(100, 73, 41)
    pads, mon, hl, task = await t_boot(dut, listing(LONG), tx)
    hl.busy()
    ((got, rx),) = await t_frames(dut, pads, mon, [(T_A, 40)])
    await tick(dut, 100)
    assert not hl.xfers and not hl.msgs, f"fixture: the host was not busy: messages {link_msgs(hl)}"
    hl.release()
    for _ in range(1500):
        if hl.acks:
            break
        await tick(dut)
    await tick(dut, 400)
    assert got == tx[:40], f"MISO {first_diff(got, tx[:40])}"
    assert link_msgs(hl) == [("taken", 0, 1, 32)], f"link messages {link_msgs(hl)}, want one: channel 0, loss 1, count 32"
    assert host_bytes(hl, 0) == rx[:32], f"host {first_diff(host_bytes(hl, 0), rx[:32])}"
    stop(task, mon, pads)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_long_pads_only(dut):
    """Gate level, pads only: test_spi_target_long_100 with a short list. T11, T10. FIRST 3, REST 2, one frame of 5
    units, SCK period 6: MISO = the list in order, the host gets the 5 MOSI units in order on channel 0, no loss."""
    await long_case(dut, "5 units", 3, 2, [5], wait=400)


# ---- ch_spi_target_store.asm

STORE_OLD = t_data(256, 89, 3)               # the data memory before the first frame


async def store_case(dut, tag, frames, h, gap, pulses=0):
    """ch_spi_target_store.asm as it is, dmem = STORE_OLD. frames: [(MOSI units, bits clocked or None = all)].
    Header: "received unit 1 = a place P in the data memory. Each later received unit is stored at P, P + 1, ... The
    chip sends FIX1, FIX2, then the old contents of P, P + 1, ... (read before the store)"; "CS high: the two replies not
    sent are flushed, flags cleared, FIX1 and FIX2 queued again"; "P + k goes from 255 to 0"; "CS rises inside a later
    unit: that received unit is dropped and not stored". T12: "The program may use a received unit for a later unit it
    sends, or store it in the data memory". So with `mem` = the memory before a frame, sent unit m (m >= 3) is
    mem[P + m - 3], and each whole received unit k (k >= 2) is then in mem[P + k - 2], both modulo 256.
    Each frame's MISO bits are checked against that. SCK period 2h, CS low h clocks after the last SCK fall (T4), CS
    high `gap` clocks after each frame. T10 (core only) and the header ("The host sees nothing of this target"): no
    link transfer at all. Returns the MISO bytes of each frame.
    pulses = n: the first n frames are CS pulses with no SCK edge (nbits = 0). RTL: UR and L of ch1 and L of ch0
    are 0 and have not risen up to `gap` clocks after the last pulse (header: "no unit, no flag"; section 2: "RX with
    0 < k < N ... L <- 1", so k = 0 sets no L). The T6 check runs after a pulse too:
    section 2, the gate "releases DPIN without delay"; section 5, "Pin change = 3 to 4 clocks after the pin edge"."""
    assert all(nbits == 0 for _, nbits in frames[:pulses]), "fixture: a CS pulse has no SCK edge"
    src = listing(STORE)
    fix = [int(re.search(rf"(?m)^\.equ {k},\s*(\w+)", src).group(1), 0) for k in ("FIX1", "FIX2")]
    pads, mon, hl, task = await t_boot(dut, src, STORE_OLD, chans=(0, 1), wait=400)
    mem, out = list(STORE_OLD), []
    for i, (mosi, nbits) in enumerate(frames):
        p = mosi[0]
        want = msb_bits(fix + [mem[(p + j) % 256] for j in range(len(mosi) - 2)])[:nbits]
        bits, _ = await t_frame(dut, pads, mon, mosi, nbits=nbits, h=h)
        assert bits == want, f"{tag}: frame {i + 1}: MISO bytes {[hex(b) for b in to_bytes(bits)]} (bits {first_diff(bits, want)}), " \
                             f"want {[hex(b) for b in to_bytes(want)]}"
        for k in range(1, len(mosi) if nbits is None else nbits // 8):
            mem[(p + k - 1) % 256] = mosi[k]
        out.append(to_bytes(bits))
        await tick(dut, gap)
        assert mon.oe(mon.e, MISO) == 0, f"{tag}: frame {i + 1}: MISO still driven {gap} clocks after CS rose (T6)"
        if pulses and i + 1 == pulses and not GL:
            assert t_flags(mon, 1)[:2] == (0, 0) and not mon.rises("ur1") and not mon.rises("lflag1") \
                    and t_flags(mon, 0)[1] == 0 and not mon.rises("lflag0"), \
                f"{tag}: after {pulses} CS pulses: ch1 (UR, L) {t_flags(mon, 1)[:2]}, UR rises {mon.rises('ur1')}, " \
                f"L rises {mon.rises('lflag1')}, ch0 L {t_flags(mon, 0)[1]}, L rises {mon.rises('lflag0')}, want no flag"
    await tick(dut, 40)
    assert not hl.xfers and not hl.msgs, f"{tag}: the link moved: {len(hl.xfers)} transfers"
    stop(task, mon, pads)
    return out


STORE_A, STORE_B = [0x40, 0x11, 0x22, 0x33, 0x44, 0x55], [0x40, 0x66, 0x77, 0x88, 0x99, 0xAA]


@cocotb.test(skip=GL, timeout_time=2000, timeout_unit="sec")  # gate level: test_spi_target_store_pads_only
async def test_spi_target_store_read_back(dut):
    """T12: "The program may use a received unit for a later unit it sends, or store it in the data memory". Header:
    "The chip sends FIX1, FIX2, then the old contents of P, P + 1, ... (read before the store)". SCK period 12, CS high
    100 clocks (the listing's rule: >= 37). Frame 1, place 0x40, 6 units: MISO = FIX1, FIX2, the loaded dmem[0x40 ..
    0x43]. Frame 2, the same place: MISO = FIX1, FIX2, then units 2 to 5 of frame 1."""
    got = await store_case(dut, "period 12", [(STORE_A, None), (STORE_B, None)], 6, 100)
    assert got[0][2:] == STORE_OLD[0x40:0x44] and got[1][2:] == STORE_A[1:5], f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_period_6(dut):
    """T12: "With one unit in between, T2 holds"; T2: "SCK period >= 6 (10 MHz), high >= 2, low >= 2". Header: "the reply
    to received unit k is sent unit k + 2". test_spi_target_store_read_back at SCK period 6 (3 high, 3 low).
    Gate-level safe (pads only)."""
    got = await store_case(dut, "period 6", [(STORE_A, None), (STORE_B, None)], 3, 100)
    assert got[0][2:] == STORE_OLD[0x40:0x44] and got[1][2:] == STORE_A[1:5], f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_cs_high_37(dut):
    """Header: "Rule of this listing: CS high >= 37 clocks between two frames, from the CS rise to the next CS fall at the
    pins (T5 is not enough here). FIX1 and FIX2 must be queued before the CS fall (T11)"; "The 37 counts up to the PUSH of FIX2; only FIX1 must be queued before the CS
    fall (T11), so about 10 clocks are spare (bench: works from 26). A controller that is not on the chip's clock is
    covered."
    SCK period 6, CS rises 3 clocks after the last SCK fall (T4), CS is high for exactly 37 clocks at the pin, then
    falls. Frame 2 on the same place: MISO = FIX1, FIX2, then units 2 to 5 of frame 1 (T12). Gate-level safe."""
    got = await store_case(dut, "CS high 37", [(STORE_A, None), (STORE_B, None)], 3, 37)
    assert got[0][2:] == STORE_OLD[0x40:0x44] and got[1][2:] == STORE_A[1:5], f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_cut(dut):
    """T8: "CS rises inside a unit: the partial received unit is dropped ... The partial sent unit is used up". Section 2,
    Gate goes inactive: "RX with 0 < k < N ...: the bits are thrown away ... NB = 1: L <- 1, the channel does not stop".
    Header: "CS rises inside a later unit: that received unit is dropped and not stored; the flags are cleared at CS
    high and the program does nothing else".
    SCK period 6. Frame 1, place 0x40: units 0x11, 0x22 whole, then CS rises after 5 bits of 0xD6 (unit 4). MISO showed
    FIX1, FIX2, the loaded dmem[0x40] and 5 bits of dmem[0x41]. Frame 2 (CS high 100 clocks), the same place, 6 units:
    MISO = FIX1, FIX2, 0x11, 0x22, then the loaded dmem[0x42] (nothing of 0xD6) and dmem[0x43]. Gate-level safe."""
    cut = [0x40, 0x11, 0x22, 0xD6]
    assert STORE_OLD[0x42] != 0xD6, "fixture: the cut unit equals the old contents of its place"
    got = await store_case(dut, "cut", [(cut, 29), (STORE_B, None)], 3, 100)
    assert got[1][2:] == [0x11, 0x22] + STORE_OLD[0x42:0x44], f"frame 2 MISO {[hex(b) for b in got[1]]}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_wrap(dut):
    """isa.md, ST: "dmem[Rm] <- Rs, then Rm <- Rm + 1", "Rm wraps from 255 to 0"; LD: "Rn <- dmem[Rm], then Rm <- Rm +
    1". Header: "P + k goes from 255 to 0". SCK period 6, CS high 100 clocks.
    Frame 1, place 255, units 0x11, 0x22, 0x33: MISO = FIX1, FIX2, the loaded dmem[255], dmem[0].
    Frame 2, place 255, 5 units (0x44, 0x55, 0x66, 0x77): MISO = FIX1, FIX2, 0x11, 0x22, 0x33.
    Frame 3, place 0, 3 units: MISO = FIX1, FIX2, 0x55: the second stored unit of frame 2 is in place 0.
    Gate-level safe (pads only)."""
    frames = [([255, 0x11, 0x22, 0x33], None), ([255, 0x44, 0x55, 0x66, 0x77], None), ([0, 0x88, 0x99], None)]
    got = await store_case(dut, "wrap", frames, 3, 100)
    assert got[0][2:] == [STORE_OLD[255], STORE_OLD[0]] and got[1][2:] == [0x11, 0x22, 0x33] and got[2][2:] == [0x55], \
        f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_pads_only(dut):
    """Gate level, pads only: test_spi_target_store_read_back with 4 units per frame. T12 and the header. SCK period
    12, CS high 100 clocks. Frame 1, place 0x40: MISO = FIX1, FIX2, the loaded dmem[0x40], dmem[0x41]. Frame 2, the same
    place: MISO = FIX1, FIX2, then units 2 and 3 of frame 1."""
    got = await store_case(dut, "pads only", [(STORE_A[:4], None), (STORE_B[:4], None)], 6, 100)
    assert got[0][2:] == STORE_OLD[0x40:0x42] and got[1][2:] == STORE_A[1:3], f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_store_short_frames(dut):
    """Header: "Each frame: received unit 1 = a place P in the data memory. Each later received unit is stored at P, P +
    1, ... The chip sends FIX1, FIX2, then the old contents of P, P + 1, ... (read before the store)"; "CS high: the two
    replies not sent are flushed, flags cleared, FIX1 and FIX2 queued again"; "Rule of this listing: CS high >= 37
    clocks between two frames, from the CS rise to the next CS fall at the pins". T12: "The program may use a received
    unit for a later unit it sends, or store it in the data memory".
    SCK period 6, CS rises 3 clocks after the last SCK fall (T4), CS high exactly 37 clocks at the pins before every
    frame but the first. Frame 1: 1 unit (place 0x41): MISO = FIX1. Frame 2: 2 units (place 0x40, then 0x5E): MISO =
    FIX1, FIX2. Frame 3, place 0x40, 6 units: MISO = FIX1, FIX2, 0x5E (stored by frame 2), then the loaded dmem[0x41 ..
    0x43] (frame 1 stored nothing). Frame 4, the same place: MISO = FIX1, FIX2, then units 2 to 5 of frame 3.
    Gate-level safe (pads only)."""
    assert STORE_OLD[0x40] != 0x5E, "fixture: the stored unit equals the old contents of its place"
    got = await store_case(dut, "short frames", [([0x41], 8), ([0x40, 0x5E], None), (STORE_A, None), (STORE_B, None)], 3, 37)
    fix1, fix2 = (int(re.search(rf"(?m)^\.equ {k},\s*(\w+)", listing(STORE)).group(1), 0) for k in ("FIX1", "FIX2"))
    assert len({fix1, fix2, 0xFF}) == 3, f"fixture: FIX1 {fix1:#x}, FIX2 {fix2:#x} and the idle unit 0xFF must all differ"
    assert got[0] == [fix1] and got[1] == [fix1, fix2], f"MISO of the short frames {got[:2]}, want FIX1 and FIX1, FIX2"
    assert got[2][2:] == [0x5E] + STORE_OLD[0x41:0x44] and got[3][2:] == STORE_A[1:5], f"MISO {got}"


@cocotb.test(timeout_time=2000, timeout_unit="sec")
@cocotb.parametrize(n=[1, 2, 3])
async def test_spi_target_store_cs_pulse(dut, n):
    """Header, Limits: "A CS pulse with no SCK edge: no unit, no flag; FIX1 and FIX2 stay queued and the next frame is a
    normal frame after any CS high time that T5 allows. The CS high before the pulse is under the 37-clock rule like
    any other." T5: "CS stays high >= one SCK period between frames".
    One, two and three CS pulses (three cases) with no SCK edge: CS low 3 clocks, CS high 6 clocks (one SCK period, T5) at the pins after each.
    Then, 6 clocks after the last pulse, a frame at SCK period 6, place 0x40, 6 units: MISO = FIX1, FIX2, then the
    loaded dmem[0x40 .. 0x43] (no unit: nothing was stored). MISO is released 6 clocks after each CS rise (T6). RTL
    also: UR and L of ch1 and L of ch0 are 0 after the pulses (no flag). Gate-level safe (pads only, the flags are not read there)."""
    got = await store_case(dut, f"{n} CS pulses", [([0x40], 0)] * n + [(STORE_A, None)], 3, 6, pulses=n)
    fix1, fix2 = (int(re.search(rf"(?m)^\.equ {k},\s*(\w+)", listing(STORE)).group(1), 0) for k in ("FIX1", "FIX2"))
    assert len({fix1, fix2, 0xFF}) == 3, f"fixture: FIX1 {fix1:#x}, FIX2 {fix2:#x} and the idle unit 0xFF must all differ"
    assert got[:n] == [[]] * n, f"fixture: the pulses clocked bits: {got[:n]}"
    assert got[n] == [fix1, fix2] + STORE_OLD[0x40:0x44], f"MISO after the pulses {[hex(b) for b in got[n]]}"


# ---- ch_spi_target_two.asm

async def two_boot(dut, na=100, nb=100, first=34, wait=1000):
    """ch_spi_target_two.asm with lists of na and nb units: ENDA = na, ENDB = 128 + nb (header: "List dmem[0 .. ENDA -
    1]", "List dmem[128 .. ENDB - 1]", "or 0 for a list that ends at dmem[255]"), FIRSTA = FIRSTB = first. The file has
    34, 100 and 228. Returns (pads, mon, hl, task, list A, list B)."""
    la, lb = t_data(na, 73, 41), t_data(nb, 101, 7)
    src = equ(listing(TWO), FIRSTA=first, FIRSTB=first, ENDA=na, ENDB=(128 + nb) % 256)
    pads, mon, hl, task = await t_boot(dut, src, la + [0] * (128 - na) + lb, chans=(1, 3), wait=wait)
    return pads, mon, hl, task, la, lb


def two_check(tag, fr, want):
    for k, ((got, _), w) in enumerate(zip(fr, want)):
        assert got == w, f"{tag}: frame {k + 1}: MISO {first_diff(got, w)}"


async def two_abba(dut, tag, n, first, wait):
    """T13: "Several targets in one chip: each CS has its own channels and data". T11: "in order". Header: "The host gets
    the bytes with the channel number (ch0 = A, ch2 = B)". Lists of 2n units each; frames A, B, B, A of n units, SCK
    period 6, CS high 6 clocks between two frames: MISO = A's units 1..n, B's 1..n, B's n+1..2n, A's n+1..2n. The host
    gets the MOSI units of frames 1 and 4 on channel 0 and of frames 2 and 3 on channel 2, in order, no loss.
    RTL also: UR = 0, L = 0, count 0 on ch1 and ch3 at the end."""
    pads, mon, hl, task, la, lb = await two_boot(dut, 2 * n, 2 * n, first, wait)
    fr = await t_frames(dut, pads, mon, [(T_A, n), (T_B, n), (T_B, n), (T_A, n)])
    two_check(tag, fr, [la[:n], lb[:n], lb[n:], la[n:]])
    await t_host(dut, hl, {0: fr[0][1] + fr[3][1], 2: fr[1][1] + fr[2][1]}, tag)
    if not GL:
        assert (t_flags(mon, 1), t_flags(mon, 3)) == ((0, 0, 0), (0, 0, 0)), \
            f"{tag}: (UR, L, count) ch1 {t_flags(mon, 1)} ch3 {t_flags(mon, 3)}, want all 0"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time; gate level: test_spi_target_two_pads_only
async def test_spi_target_two_abba(dut):
    """T13, T11 (see two_abba). Frames A, B, B, A with 60 units each, lists of 120 units (ENDA 120, ENDB 248), FIRST 34."""
    await two_abba(dut, "ABBA 60", 60, 34, 1000)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_two_b_while_a_full(dut):
    """T11: "The chip sends the units the program queued, in order ... the program refills it while the frame runs".
    2.1: "A PUSH after a WAIT D that found room waits only for the port". Header: "a full queue of one target never
    blocks the other". The file as it is (100 units each). A is never selected, so its queue stays full. One frame of
    100 units to B: MISO = B's list in order; no unit of the list is 0xFF, so no idle unit is inside it. The host gets
    the 100 MOSI units on channel 2 and nothing on channel 0.
    RTL also: ch1 count = 34 when CS B falls and at the end (fixture: A's queue was full); ch3: UR = 0, L = 0, count 0."""
    pads, mon, hl, task, la, lb = await two_boot(dut)
    assert 0xFF not in lb, "fixture: a unit of list B equals the idle unit"
    f = mon.e
    fr = await t_frames(dut, pads, mon, [(T_B, 100)])
    two_check("B only", fr, [lb])
    await t_host(dut, hl, {2: fr[0][1]}, "B only")
    if not GL:
        assert (mon.rows[f]["fc1"], mon.rows[mon.e]["fc1"]) == (34, 34), \
            f"fixture: ch1 count {(mon.rows[f]['fc1'], mon.rows[mon.e]['fc1'])} at the CS fall and at the end, want 34"
        assert t_flags(mon, 3) == (0, 0, 0), f"ch3 (UR, L, count) {t_flags(mon, 3)}, want (0, 0, 0)"
    stop(task, mon, pads)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_two_lengths(dut):
    """T11: "With nothing queued the unit is at the idle level the program set (IL) and UR is set". Header: "A list at
    its end address: ... nothing is pushed after the list", "After a list: the idle level (0xFF) goes out and UR of that
    channel is set". List A 40 units (ENDA 40), list B 90 (ENDB 218). Frames: B 10 units; A 42: its 40 units, then 0xFF
    twice; B 82: its units 11 to 90 (B goes on after A's list ended), then 0xFF twice; A 1: 0xFF. The host gets the
    MOSI units per channel, no loss.
    RTL also: UR of ch1 and ch3 is 0 before the first frame and 1 at the end; L = 0 and count 0 on both."""
    pads, mon, hl, task, la, lb = await two_boot(dut, 40, 90)
    f = mon.e
    fr = await t_frames(dut, pads, mon, [(T_B, 10), (T_A, 42), (T_B, 82), (T_A, 1)])
    two_check("lengths", fr, [lb[:10], la + [0xFF] * 2, lb[10:] + [0xFF] * 2, [0xFF]])
    await t_host(dut, hl, {0: fr[1][1] + fr[3][1], 2: fr[0][1] + fr[2][1]}, "lengths")
    if not GL:
        assert (mon.rows[f]["ur1"], mon.rows[f]["ur3"]) == (0, 0), "UR set before the first frame"
        assert (t_flags(mon, 1), t_flags(mon, 3)) == ((1, 0, 0), (1, 0, 0)), \
            f"(UR, L, count) ch1 {t_flags(mon, 1)} ch3 {t_flags(mon, 3)}, want (1, 0, 0) both"
    stop(task, mon, pads)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_two_both_cs_low(dut):
    """T13: "Both CS low at once is the controller's mistake: the lower channel number has the MISO pin, both receive,
    and the other's send units for that frame are used up unseen". The file as it is. Frame 1: both CS fall and rise in
    the same clocks, 36 units: MISO = A's units 1 to 36 (ch1 is below ch3); the host gets the 36 MOSI units on channel 0
    and on channel 2. Frame 2, B alone, 5 units: B's units 37 to 41. Frame 3, A alone, 5 units: A's units 37 to 41.
    No loss. Gate-level safe (pads only)."""
    pads, mon, hl, task, la, lb = await two_boot(dut)
    fr = await t_frames(dut, pads, mon, [(T_A + T_B, 36), (T_B, 5), (T_A, 5)])
    two_check("both CS low", fr, [la[:36], lb[36:41], la[36:41]])
    await t_host(dut, hl, {0: fr[0][1] + fr[2][1], 2: fr[0][1] + fr[1][1]}, "both CS low")
    stop(task, mon, pads)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_two_cut_on_a(dut):
    """T8: "CS rises inside a unit: the partial received unit is dropped and the host gets a loss (cause 2) at that
    place ... MISO is released". T13: "each CS has its own channels and data". 3.2: "Other channels carry on".
    The file as it is. Frame on A: 0x5A, 0xC3 whole, then CS A rises after 3 bits of 0x81: MISO showed the first 19
    bits of list A. CS B falls 6 clocks after CS A rose (before the host can have ACKed A's loss): 5 units to B.
    B's frame is whole both ways: MISO = B's units 1 to 5; the host gets the 5 MOSI units on channel 2, loss 0.
    Channel 0: the host gets 0x5A, 0xC3, and the last channel 0 message, and only that one, has loss = 1.
    T8: "The partial sent unit is used up and L of the send channel is set; the next frame sends the next queued unit
    ... The next frame is received whole if it starts after the host's ACK"; header: "the next frame goes on with the
    next unit of that list". Section 5, Loss to ACK: "The channel takes the next frame only if its gate-active sample
    is at K + 1 or later"; ACK window: "A pin rise just after e0 gives K = e0 + 3". Then, with CS A falling at least 2
    rows after the host's ACK rise, 5 units to A: MISO = A's units 4 to 8; the host gets the 5 MOSI units on channel 0,
    loss 0, and nothing else. Gate-level safe (pads only). RTL also: L of ch1 = 1 and L of ch3 = 0 after the cut."""
    pads, mon, hl, task, la, lb = await two_boot(dut)
    ma = [0x5A, 0xC3, 0x81]
    bits, _ = await t_frame(dut, pads, mon, ma, nbits=19)
    await tick(dut, 6)
    assert mon.oe(mon.e, MISO) == 0, "MISO not released after the cut (T8)"
    ((got, rx),) = await t_frames(dut, pads, mon, [(T_B, 5)])
    for _ in range(3000):
        if len(host_bytes(hl, 2)) >= 5 and any(m["loss"] for m in hl.taken() if m["ch"] == 0):
            break
        await tick(dut)
    await tick(dut, 60)
    assert bits == msb_bits(la)[:19], f"frame A: MISO bits {first_diff(bits, msb_bits(la)[:19])}"
    assert got == lb[:5], f"frame B: MISO {first_diff(got, lb[:5])}"
    a, b = ([(m["status"], m["loss"]) for m in hl.msgs if m.get("ch") == c] for c in (0, 2))
    assert len(hl.msgs) == len(a) + len(b), f"link messages {link_msgs(hl)}: want channels 0 and 2 only, all whole"
    assert host_bytes(hl, 2) == rx and b and all(x == ("taken", 0) for x in b), \
        f"channel 2: host {[hex(x) for x in host_bytes(hl, 2)]}, messages {b}; want {[hex(x) for x in rx]}, loss 0"
    assert host_bytes(hl, 0) == ma[:2] and a == [("taken", 0)] * (len(a) - 1) + [("taken", 1)], \
        f"channel 0: host {[hex(x) for x in host_bytes(hl, 0)]}, messages {a}; want 0x5a, 0xc3 and a loss in the last message only"
    if not GL:
        ll = (mon.rows[mon.e]["lflag1"], mon.rows[mon.e]["lflag3"])
        assert ll == (1, 0), f"L of (ch1, ch3) after the cut on A {ll}, want (1, 0) (T8, T13)"
    ack = [m["ack"] for m in hl.taken() if m["ch"] == 0 and m["loss"]]
    assert len(ack) == 1 and mon.e >= ack[0] + 2, \
        f"fixture: loss ACK rows {ack}, CS A falls after row {mon.e}: want S = row + 2 >= K + 1 = ACK row + 4 (section 5)"
    n0, mc = len(hl.msgs), t_data(5, 31, 90)
    bits, _ = await t_frame(dut, pads, mon, mc)
    await host_wait(dut, hl, 0, 2 + 5)
    await tick(dut, 60)
    assert to_bytes(bits) == la[3:8], f"frame A after the ACK: MISO {first_diff(to_bytes(bits), la[3:8])}"
    c = [(m["status"], m.get("ch"), m.get("loss")) for m in hl.msgs[n0:]]
    assert host_bytes(hl, 0)[2:] == mc and c and all(x == ("taken", 0, 0) for x in c), \
        f"frame A after the ACK: host channel 0 {[hex(x) for x in host_bytes(hl, 0)[2:]]}, messages {c}; want {[hex(x) for x in mc]}, loss 0"
    stop(task, mon, pads)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_two_cs_high(dut):
    """T6: "The chip drives MISO only while its CS is low". T7: "Traffic with CS high is ignored: no unit, no loss".
    The file as it is. Fixture: the link is on (uio[7] output enable rose once, at Q + 1) and its quiet time is over
    (section 5: "M >= Q + W + 1", W = 256) before the traffic. 3 units of SCK and MOSI traffic with both CS high, SCK
    period 6, then 400 clocks: MISO is never driven, no link transfer at all. Then 3 units to A and 3 to B: MISO =
    units 1 to 3 of each list (the traffic used up nothing), the host gets only those MOSI units, no loss.
    Gate-level safe (pads only)."""
    pads, mon, hl, task, la, lb = await two_boot(dut)
    e = mon.e
    en = [r for r in range(1, e + 1) if mon.oe(r, 15) and not mon.oe(r - 1, 15)]
    assert len(en) == 1 and e >= en[0] + 256, f"fixture: link enable (uio7 oe rise) at rows {en}, traffic from row {e}"
    await t_frame(dut, pads, mon, [0xA7, 0x19, 0x5C], cs=(), oe=0)
    await tick(dut, 400)
    driven = [r for r in range(e, mon.e + 1) if mon.oe(r, MISO)]
    assert not driven, f"MISO driven with both CS high at rows {driven[:4]} (T6)"
    assert not hl.xfers and not hl.msgs, f"traffic with both CS high reached the host: {link_msgs(hl)} (T7)"
    fr = await t_frames(dut, pads, mon, [(T_A, 3), (T_B, 3)])
    two_check("after the traffic", fr, [la[:3], lb[:3]])
    await t_host(dut, hl, {0: fr[0][1], 2: fr[1][1]}, "after the traffic")
    stop(task, mon, pads)


@cocotb.test(timeout_time=2000, timeout_unit="sec")
async def test_spi_target_two_pads_only(dut):
    """Gate level, pads only: test_spi_target_two_abba with short lists. T13, T11 (see two_abba). Frames A, B, B, A
    with 3 units each, lists of 6 units (FIRSTA = FIRSTB = 2, ENDA 6, ENDB 134)."""
    await two_abba(dut, "ABBA 3", 3, 2, 400)


@cocotb.test(skip=GL, timeout_time=3000, timeout_unit="sec")  # run time
async def test_spi_target_two_max_lists(dut):
    """Header: "ENDA = address after the last unit of A, FIRSTA + 1 to 128", "ENDB = ... or 0 for a list that ends at
    dmem[255] (the pointer goes from 255 to 0)", "A list at its end address: ... nothing is pushed after the list",
    "After a list: the idle level (0xFF) goes out and UR of that channel is set (T11)". T11: "The chip sends the units
    the program queued, in order. With nothing queued the unit is at the idle level the program set (IL) and UR is set".
    ENDA = 128 (list A = dmem[0 .. 127]), ENDB = 0 (list B = dmem[128 .. 255]), FIRSTA = FIRSTB = 34. One frame of 129
    units to A, then one of 129 units to B, SCK period 6: each MISO = the 128 units of that list in order, then 0xFF.
    The host gets the MOSI units per channel (T10), no loss.
    RTL also: UR = 1, L = 0, count 0 on ch1 and ch3 at the end."""
    pads, mon, hl, task, la, lb = await two_boot(dut, 128, 128)
    assert 0xFF not in la + lb, "fixture: a unit of a list equals the idle unit"
    fr = await t_frames(dut, pads, mon, [(T_A, 129), (T_B, 129)])
    two_check("largest lists", fr, [la + [0xFF], lb + [0xFF]])
    await t_host(dut, hl, {0: fr[0][1], 2: fr[1][1]}, "largest lists")
    if not GL:
        assert (t_flags(mon, 1), t_flags(mon, 3)) == ((1, 0, 0), (1, 0, 0)), \
            f"(UR, L, count) ch1 {t_flags(mon, 1)} ch3 {t_flags(mon, 3)}, want (1, 0, 0) both"
    stop(task, mon, pads)
