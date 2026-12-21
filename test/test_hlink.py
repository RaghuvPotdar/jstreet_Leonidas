# SPDX-License-Identifier: Apache-2.0
"""Host link tests (docs/channels.md sections 5, 6; section 9 Link).

Toggle driven at e0 + 1 ns is seen at S = e0 + 3 (2-flop sync plus one flop).
First reply chunk: data pads at S + 4, strobe pad at S + 5. Later chunks: S + 2, S + 3.
"""

import os

import cocotb

from chtb import (CHSTAT, READ, START, STATUS, WRITE, Link, boot, cfg_src, chan, ctl_src, hlnk_src, is_ch,
                  set_uio, sig, tick, until_commit)
from test_chan import MOSI, SCK, clock_bits, pattern, unit_value

STB, TOG = 15, 6
MASKS = {1: 1 << 3, 2: (1 << 1) | (1 << 13), 4: (1 << 0) | (1 << 2) | (1 << 5) | (1 << 13), 8: 0x00FF}

GL = os.environ.get("GATES") == "yes"  # same convention as test_rx.py


def link_src(mask, extra=""):
    return hlnk_src(mask, STB, TOG) + extra + "    HALT\n"


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_sizes(dut):
    """READ, WRITE, STATUS, CHSTAT for n = 1, 2, 4, 8 and N = 8, 9, 16, 32.
    READ: ceil(N/8) bytes, low first, then pop. WRITE: ceil(N/8) data toggles, low byte
    first; after the last at S the FIFO entry is there at S + 2."""
    crx, ctx = 1, 5
    for n, mask in MASKS.items():
        for nb in (8, 9, 16, 32):
            body = (cfg_src(crx, MOSI, cpin=SCK, nm1=nb - 1, msb=0, mode=1)
                    + cfg_src(ctx, 2, nm1=nb - 1, mode=0, dir=1, il=1) + ctl_src(1 << crx, START))
            pads, mon = await boot(dut, link_src(mask, body), {"fc": lambda: sig(chan(dut, ctx), "fc")},
                                   host_oe=0x18, host_val=0)
            link = Link(dut, pads, mon, mask, STB, TOG)
            await until_commit(dut, mon, is_ch(3), settle=6)
            tag = f"n={n} N={nb}"
            bits = pattern(nb, n * 50 + nb)
            await clock_bits(dut, pads, mon, bits, 1, 2, 2)
            await tick(dut, 6)
            want = unit_value(bits, 0)
            nbytes = (nb + 7) // 8
            v, _ = await link.reply(1, cmd=(CHSTAT << 6) | crx)
            assert v == 0x20 | (nb - 1), f"{tag}: CHSTAT RX {v:#x}, want head valid, bits-1 = {nb - 1}"
            v, _ = await link.reply(1, cmd=STATUS << 6)
            assert v == (1 << crx) | (1 << ctx), f"{tag}: STATUS {v:#x}"
            v, _ = await link.reply(nbytes, cmd=(READ << 6) | crx)
            assert v == want, f"{tag}: READ {v:#x}, want {want:#x}"
            v, _ = await link.reply(1, cmd=STATUS << 6)
            assert v == 1 << ctx, f"{tag}: STATUS after the pop {v:#x}"
            w = (0x9C3E_71A5 >> (32 - nb)) if nb < 32 else 0x9C3E_71A5
            last = await link.write((WRITE << 6) | ctx, [(w >> (8 * i)) & 0xFF for i in range(nbytes)])
            fc_up = [e for e in range(last, mon.e) if mon.rows[e]["fc"] == 1 and mon.rows[e - 1]["fc"] == 0]
            assert fc_up == [last + 3 + 2], f"{tag}: FIFO entry at {fc_up}, want S + 2 = {last + 5}"
            f = int(chan(dut, ctx).f.value) & 0xFFFF_FFFF
            assert f == w, f"{tag}: WRITE entry {f:#x}, want {w:#x}"
            v, _ = await link.reply(1, cmd=(CHSTAT << 6) | ctx)
            assert v == 0x20 | 1, f"{tag}: CHSTAT TX {v:#x}, want not full, count 1"
            mon.stop()
            pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_latency(dut):
    """Exact data edges: chunk 0 data changes at S + 4, chunk 1 at S + 2 of its toggle
    (n = 4, READ of 0xA5: chunks 5 then A, data pads 0 before)."""
    crx = 0
    body = cfg_src(crx, MOSI, cpin=SCK, nm1=7, msb=0, mode=1) + ctl_src(1, START)
    mask = MASKS[4]
    pads, mon = await boot(dut, link_src(mask, body), host_oe=0x18, host_val=0)
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(3), settle=6)
    await clock_bits(dut, pads, mon, [(0xA5 >> j) & 1 for j in range(8)], 1, 2, 2)
    await tick(dut, 6)
    v, at = await link.reply(1, cmd=(READ << 6) | crx)
    assert v == 0xA5, f"READ {v:#x}"
    for i, (d, _) in enumerate(at):
        assert link.data(d - 1) != link.data(d), f"chunk {i}: data did not change at {d}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_read_waits(dut):
    """READ of an empty queue waits; the first chunk comes at W + 4 / W + 5 (W = the queue
    write edge). A new toggle cancels the wait and is a command."""
    crx = 3
    body = cfg_src(crx, MOSI, cpin=SCK, nm1=7, msb=1, mode=1) + ctl_src(1 << crx, START)
    mask = MASKS[8]
    dp = dut.DUT.datapath
    pads, mon = await boot(dut, link_src(mask, body), {"wr": lambda: int(dp.st_wen.value)}, host_oe=0x18, host_val=0)
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(3), settle=6)
    # Cancel: READ waits, then STATUS replies (queue still empty: 0).
    s0 = link.strobe(mon.e)
    link.toggle((READ << 6) | crx)
    await tick(dut, 40)
    assert link.strobe(mon.e) == s0, "READ of an empty queue replied"
    v, _ = await link.reply(1, cmd=STATUS << 6)
    assert v == 0, f"STATUS after the cancel {v:#x}"
    byte = pattern(8, 7)

    async def make_entry():
        await clock_bits(dut, pads, mon, byte, 1, 2, 2)
        while not any(r["wr"] for r in mon.rows[-8:]):
            await tick(dut)
        return max(e for e, r in enumerate(mon.rows) if r["wr"]) + 1   # W
    v, _ = await link.reply(1, cmd=(READ << 6) | crx, first=make_entry)
    assert v == unit_value(byte, 1), f"waited READ {v:#x}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_blank_and_skew(dut):
    """HLNK commit at C: pads change at C + 1 (mask pads 0, strobe baseline, uio oe), then 4
    clocks with no toggle detect: a toggle seen in s1 at C + 3 is lost, at C + 4 it is served.
    ui_in skew 0 and 1 clock after the toggle both give the right command."""
    mask = (1 << 1) | (1 << 13)
    src = link_src(mask)
    pads, mon = await boot(dut, src, host_oe=0x00, host_val=0)
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(6), settle=6)
    c = mon.commits(is_ch(6))[0]
    assert mon.oe(c, 13) == 0 and mon.oe(c + 1, 13) == 1 and mon.oe(c + 1, STB) == 1, "link oe not at C + 1"
    assert mon.pad(c + 1, 1) == 0 and mon.pad(c + 1, 13) == 0, "mask pads not 0 at C + 1"
    assert mon.pad(c, STB) == mon.pad(c + 1, STB), "strobe edge at HLNK"
    mon.stop()
    pads.stop()
    for off, served in ((1, False), (2, True)):
        pads, mon = await boot(dut, src, host_oe=0x00, host_val=0)
        link = Link(dut, pads, mon, mask, STB, TOG)
        while mon.e < c + off:
            await tick(dut)
        assert mon.commits(is_ch(6)) == [c], "fixture: HLNK commit moved between runs"
        s0 = link.strobe(mon.e)
        link.toggle(STATUS << 6)               # s1 changes at e0 + 2 = C + off + 2
        await tick(dut, 20)
        got = link.strobe(mon.e) != s0
        assert got == served, f"toggle with s1 at C + {off + 2}: served {got}, want {served}"
        mon.stop()
        pads.stop()
    for skew in (0, 1):
        crx = 2
        body = (cfg_src(crx, MOSI, cpin=SCK, nm1=7, mode=1) + cfg_src(5, 2, mode=0, dir=1)
                + ctl_src(1 << crx, START))
        pads, mon = await boot(dut, link_src(mask, body), host_oe=0x18, host_val=0)
        link = Link(dut, pads, mon, mask, STB, TOG)
        await until_commit(dut, mon, is_ch(3), settle=6)
        dut.ui_in.value = STATUS << 6          # a different byte before the command
        await tick(dut, 3)
        v, _ = await link.reply(1, cmd=(CHSTAT << 6) | crx, skew=skew)
        assert v == 0, f"skew {skew}: CHSTAT of an empty RX queue {v:#x} (STATUS would be 0x20)"
        dut.ui_in.value = (CHSTAT << 6) | crx
        await tick(dut, 3)
        v, _ = await link.reply(1, cmd=STATUS << 6, skew=skew)
        assert v == 1 << 5, f"skew {skew}: STATUS {v:#x}, want 0x20 (TX ch5 not full)"
        mon.stop()
        pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_core_host_same_clock(dut):
    """A host WRITE entry and a core PUSH to the same channel in the same clock: core first,
    host one clock later (section 5)."""
    ctx = 4
    mask = MASKS[8]
    src = link_src(mask, cfg_src(ctx, 2, mode=0, dir=1, il=1) + "    LDI  R6, 90\nd:\n    DJNZ R6, d\n"
                   + "    LDI  R4, 0xC1\n    PUSH 4, R4, 0, 1\n")
    probes = {"fc": lambda: sig(chan(dut, ctx), "fc")}
    pads, mon = await boot(dut, src, probes)
    await until_commit(dut, mon, is_ch(2))
    p = mon.commits(is_ch(2))[0]
    mon.stop()
    pads.stop()
    pads, mon = await boot(dut, src, probes)
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(6), settle=6)
    link.toggle((WRITE << 6) | ctx)
    while mon.e < p - 5:
        await tick(dut)
    e0 = link.toggle(0x7E)                  # S = P - 2: the host push would be at S + 2 = P
    await until_commit(dut, mon, is_ch(2), settle=6)
    assert mon.commits(is_ch(2)) == [p] and e0 == p - 5, "fixture: alignment moved"
    assert [mon.rows[e]["fc"] for e in (p - 1, p, p + 1)] == [0, 1, 2], \
        f"FIFO counts {[mon.rows[e]['fc'] for e in (p - 1, p, p + 1)]}: want core at P, host at P + 1"
    f = int(chan(dut, ctx).f.value)
    assert (f & 0xFF, (f >> 32) & 0xFF) == (0xC1, 0x7E), f"FIFO order {f & 0xFF:#x}, {(f >> 32) & 0xFF:#x}"
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_chstat_tx_and_rules(dut):
    """Section 6. TX CHSTAT: [7] L, [6] UR, [5] not full, [2:0] count; it clears L and UR.
    State: ch1 period TX (B = 256, N = 32) started with an empty FIFO (UR = 1 at the start),
    five host WRITEs: all five are kept (U7: TX queue 34, section 2.1). CHSTAT = 0x65, then 0x25.
    A command byte with [5:3] != 0 is ignored (no strobe edge); the next command works."""
    ctx = 1
    mask = MASKS[8]
    body = cfg_src(ctx, 2, b=0, nm1=31, mode=0, dir=1, il=1) + ctl_src(1 << ctx, START)
    pads, mon = await boot(dut, link_src(mask, body), {"ur": lambda: sig(chan(dut, ctx), "ur")})
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(3), settle=6)
    assert mon.rows[-1]["ur"] == 1, "fixture: UR not set by the empty start"
    for i in range(5):
        await link.write((WRITE << 6) | ctx, [(0x1F2E3D4C >> (8 * k)) & 0xFF ^ i for k in range(4)])
    v, _ = await link.reply(1, cmd=(CHSTAT << 6) | ctx)
    assert v == 0x65, f"TX CHSTAT {v:#x}: want L = 0, UR = 1, not full, count 5"  # U7: was 0xC4 (FIFO 4)
    v, _ = await link.reply(1, cmd=(CHSTAT << 6) | ctx)
    assert v == 0x25, f"TX CHSTAT after read {v:#x}: UR not cleared"  # U7: was 0x04 (FIFO 4)
    s0 = link.strobe(mon.e)
    link.toggle((CHSTAT << 6) | (1 << 3) | ctx)
    await tick(dut, 20)
    assert link.strobe(mon.e) == s0, "a command with [5:3] != 0 replied"
    v, _ = await link.reply(1, cmd=STATUS << 6)
    assert v == 1 << ctx, f"STATUS after the ignored command {v:#x} (ch1 not full: bit 1 = 1)"  # U7: was 0 (FIFO 4 full)
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_chstat_tx_saturates(dut):
    """TX CHSTAT [4:0] = count, 31 for 31..34 (U7). ch1 TX not started: 31 core PUSHes, then
    3 host WRITEs. Counts 31, 32, 33: 0x3F (not full, 31). Count 34: 0x1F (full, 31)."""
    ctx = 1
    mask = MASKS[8]
    body = (cfg_src(ctx, 2, b=0, nm1=31, mode=0, dir=1, il=1)
            + "    LDI  R6, 31\nfill:\n    PUSH 1, R6, 0, 1\n    DJNZ R6, fill\n")
    pads, mon = await boot(dut, link_src(mask, body), {"fc": lambda: sig(chan(dut, ctx), "fc")})
    link = Link(dut, pads, mon, mask, STB, TOG)
    await until_commit(dut, mon, is_ch(2), n=31, timeout=4000)
    for n in (31, 32, 33, 34):
        assert mon.rows[-1]["fc"] == n, f"fixture: count {mon.rows[-1]['fc']}, want {n}"
        v, _ = await link.reply(1, cmd=(CHSTAT << 6) | ctx)
        want = (0x20 if n < 34 else 0) | 31
        assert v == want, f"count {n}: TX CHSTAT {v:#x}, want {want:#x}"
        if n < 34:
            await link.write((WRITE << 6) | ctx, [0xA5 ^ n, 0x3C, 0x96, 0x5A])
            await tick(dut, 4)
    mon.stop()
    pads.stop()


@cocotb.test(skip=GL)  # RTL probes / cycle-exact RTL edges
async def test_link_valid_rules(dut):
    """HLNK validity (section 6, 7): n = popcount(mask) must be 1, 2, 4 or 8; the strobe pin
    and the toggle pin must not be in the mask and must differ. Else the link is off: no
    reply, mask pads not driven by the link. A valid control config replies."""
    cases = [("n = 3", 0x0007, STB, TOG, False), ("n = 0", 0x0000, STB, TOG, False),
             ("strobe in mask", 0x000F, 3, TOG, False), ("toggle in mask", 0x000F | (1 << (8 + TOG)), STB, TOG, False),
             ("strobe = toggle pin", 0x000F, 8 + TOG, TOG, False), ("n = 16", 0xFFFF, 0, 0, False),
             ("valid n = 4", 0x000F, STB, TOG, True)]
    for tag, mask, stb, tog, ok in cases:
        src = (f"    LDI  R5, 0x00\n    LDI  R4, 1\n    PSET R5, 1, R4\n"     # core: uo0 = 1
               + hlnk_src(mask, stb, tog) + "    HALT\n")
        pads, mon = await boot(dut, src)
        pads.drive(host_oe=pads.host_oe | (1 << tog))
        await until_commit(dut, mon, is_ch(6), settle=8)
        assert sig(dut.DUT.datapath.chans, "hl_on") == int(ok), f"{tag}: hl_on"
        s0 = mon.pad(mon.e, stb)
        dut.ui_in.value = STATUS << 6
        pads.drive(host_val=pads.host_val ^ (1 << tog))
        await tick(dut, 20)
        replied = any(mon.pad(e, stb) != s0 for e in range(mon.e - 19, mon.e + 1))
        assert replied == ok, f"{tag}: replied {replied}, want {ok}"
        if not ok:
            assert mon.pad(mon.e, 0) == 1, f"{tag}: uo0 not the core value"
        mon.stop()
        pads.stop()
