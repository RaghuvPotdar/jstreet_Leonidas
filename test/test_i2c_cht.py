# SPDX-License-Identifier: Apache-2.0
"""I2C target on four channels: asm/examples/ch_i2c_target.asm (docs/channels.md section 8).

Bench: SDA uio2, SCL uio3, open drain with pull-ups and the rise time of the speed, SCL low and high at the
UM10204 minimum times, BusMon checks the bus times, chtb.HostLink takes the push link. Pads only, except
test_cht_host_back. At gate level some tests are left out for run time."""
import os
import random

import cocotb
import test_rx as rx
from chtb import HostLink, asm, boot, chan, is_ch, rtl, sig, tick
from test_hlink import listing
from i2cbus import RisePads, BusMon, SPEED, Ctl

# clocks at 60 MHz: SCL low, SCL high, rise, at the UM10204 minimum times
SP = {"400k": (78, 36, 18, "Fm"), "100k": (282, 240, 60, "Sm")}
W, RD = 0xA0, 0xA1


class C(Ctl):
    """UM10204 set-up and hold times around a repeated START are full H (the base class uses H / 2)."""
    async def _scl_up(self, timeout=80000):  # the program holds SCL for 1 ms = 60,000 clocks at most
        n = self.stretched
        await super()._scl_up(timeout)
        self.log.append(("rise", self.mon.e))
        self.held += max(0, self.stretched - n - self.tr)  # without the rise time

    held = tr = 0
    eight = 0  # bytes written up to their 8th bit, addresses included
    mon = None  # bench(): the clock of the log
    log = ()  # (what, clock) of START, STOP and the SCL edges, as the chip's pins see them

    def _set(self, sda=None, scl=None):
        if sda is not None and sda != self.sda_rel and self.scl_rel:
            self.log.append(("STOP", self.mon.e + self.tr) if sda else ("START", self.mon.e))
        if scl == 0 and self.scl_rel:
            self.log.append(("fall", self.mon.e))
        super()._set(sda, scl)

    async def write_byte(self, b):
        for i in range(7, -1, -1):
            await self.write_bit(b >> i & 1)
        self.eight += 1
        return await self.read_bit()

    async def rstart(self):
        await self._wait(self.hold)
        self._set(sda=1)
        await self._wait(self.L - self.hold)
        await self._scl_up()
        await self._wait(self.H)
        self._set(sda=0)
        await self._wait(self.H)
        self._set(scl=0)


async def byte32(c, n=1):
    """Until the 8th bit of the 32 * n-th data byte of one write: there the store is full with a busy host."""
    while c.eight < 1 + 32 * n:
        await c._wait(1)


def prog(at=None, nops=0, short=False, data=0x42, places=32):
    """The listing. nops: the core is late by 2 * nops clocks at the marker `at`.
    short: the full-buffer hold ends after about 4,000 clocks, not 60,000 (run time).
    places: the program counts this many places in data in (run time: a full buffer after fewer bytes)."""
    s = listing("ch_i2c_target.asm")
    assert s.count("LDI  R5, 0x42") == 1
    s = s.replace("LDI  R5, 0x42", f"LDI  R5, {data}")
    if short:
        assert ".equ HOLD, 29\n" in s
        s = s.replace(".equ HOLD, 29\n", ".equ HOLD, 2\n")
    if places != 32:
        assert s.count("LDI  R7, 32") == 4
        s = s.replace("LDI  R7, 32", f"LDI  R7, {places}")
    if at:
        m = f"    #@{at}\n"
        assert s.count(m) == 1, at
        if nops <= 10:
            late = "    LDI R4, 0\n" * nops
        else:  # the program memory is short: loops, 2 clocks per turn. R4 is free at every marker.
            n = [250] * (nops // 250) + [nops % 250] * (nops % 250 > 0)
            late = "".join(f"    LDI R4, {x}\nlate{i}:\n    DJNZ R4, late{i}\n" for i, x in enumerate(n))
        s = s.replace(m, late)
    return s


async def bench(dut, sp="400k", hold=None, busy=False, at=None, nops=0, short=False, data=0x42, places=32):
    L, H, tr, name = SP[sp]
    pads, mon = await boot(dut, prog(at, nops, short, data, places), {}, host_oe=0x40, host_val=0x40, od=rx.I2C_OD)
    pads.stop()
    pads = RisePads(dut, rx.I2C_OD, tr)
    pads.drive(host_oe=0x40, host_val=0x40)
    hl = HostLink(4)
    if busy:
        hl.busy()
    t = [mon, pads, cocotb.start_soon(hl.run(dut, pads, mon, pre=1))]
    bm = BusMon(dut, pads, SPEED[name])
    c = C(dut, pads, L, H, hold)
    c.buf, c.tr, c.mon, c.log = L + tr, tr, mon, []
    await tick(dut, 300)
    return c, hl, bm, t


def end(t, bm):
    bm.stop()
    for x in t:
        x.cancel() if hasattr(x, "cancel") else x.stop()


def units(hl):
    """All 9 bits: bit 8 is the ACK bit before the byte."""
    return [x for m in hl.taken() for x in HostLink.units(m, 9)]


def host(hl):
    u = [x for m in hl.taken() if m["ch"] == 2 for x in HostLink.units(m, 9)]
    assert all(m["ch"] == 2 for m in hl.taken())
    assert all(x < 256 for x in u), [hex(x) for x in u]
    return u


async def wr(c, data, start=None, stop=True, a=W):
    await (start or c.start)()
    r = [await c.write_byte(a)] + [await c.write_byte(b) for b in data]
    if stop:
        await c.stop()
    return r


async def rd(c, n, start=None, stop=True):
    await (start or c.start)()
    a = await c.write_byte(RD)
    d = [await c.read_byte(i < n - 1) for i in range(n)]
    if stop:
        await c.stop()
    return a, d


def down(first, n):
    return [(first - i) & 0xFF for i in range(n)]


@cocotb.test()
@cocotb.parametrize(case=[("400k", 0), ("400k", None), ("100k", 20)] + ([] if rx.GL else
                         [("400k", 20), ("100k", 0), ("100k", None)]))
async def test_cht_write(dut, case):
    """I3, I5: two writes of 6 bytes. hold: clocks from the SCL fall to the controller's SDA change
    (0 = both in one clock, None = half of the low time)."""
    sp, hold = case
    c, hl, bm, t = await bench(dut, sp, hold)
    d = [0x00, 0xFF, 0xA5, 0x5A, 0x01, 0x80]
    r = await wr(c, d)
    r2 = await wr(c, d[::-1])
    await tick(dut, 800)
    end(t, bm)
    cocotb.log.info(f"BUS write {sp} hold {hold}: {bm.report()}")
    assert bm.hd >= 18, f"SDA hold {bm.hd} clocks, need 300 ns"
    assert (r, r2) == ([0] * 7, [0] * 7)
    assert host(hl) == d + d[::-1]
    assert c.held == 0, f"SCL held {c.held} clocks by a core that is not late"
    assert not any(m["loss"] for m in hl.msgs)
    assert not bm.bad, bm.bad[:4]


@cocotb.test()
@cocotb.parametrize(sp=["400k", "100k"])
async def test_cht_read(dut, sp):
    """I4, I5: a read of 4 bytes, then of 1 byte. The last byte is NACKed; the next byte would start with a 0,
    so SDA must be released in time for the STOP."""
    c, hl, bm, t = await bench(dut, sp, 20)
    a, d = await rd(c, 4)
    # read-ahead: 1 byte was fetched and not sent (0x3E)
    a2, d2 = await rd(c, 1)
    await tick(dut, 300)
    end(t, bm)
    cocotb.log.info(f"BUS read {sp}: {bm.report()} got {[hex(x) for x in d + d2]}")
    assert bm.hd >= 18, f"SDA hold {bm.hd} clocks, need 300 ns"
    assert (a, a2) == (0, 0) and d == down(0x42, 4), [hex(x) for x in d]
    assert d2 == [0x3D] and not hl.taken(), d2
    assert c.held == 0, f"SCL held {c.held} clocks by a core that is not late"
    assert not bm.bad, bm.bad[:4]
    assert rx.bit(dut.uio_oe.value, rx.SDA) == 0


@cocotb.test(skip=rx.GL)  # run time
async def test_cht_address(dut):
    """Every one-bit neighbour, 0x00 and 0x7F get no ACK, the host sees nothing, SDA is never driven."""
    c, hl, bm, t = await bench(dut, hold=20)
    for a in [0x50 ^ 1 << i for i in range(7)] + [0, 0x7F]:
        for rw in (0, 1):
            assert await wr(c, [0x00], a=a << 1 | rw) == [1, 1], hex(a)
    assert not any(r["oe"] >> rx.SDA & 1 for r in t[0].rows), "SDA driven in a foreign transfer"
    assert await wr(c, [0x77]) == [0, 0]
    await tick(dut, 400)
    end(t, bm)
    assert host(hl) == [0x77] and not bm.bad


@cocotb.test()
async def test_cht_mixed(dut):
    """Repeated STARTs write -> read -> write, a START and a STOP in the middle of a byte, then a normal write."""
    c, hl, bm, t = await bench(dut, hold=20)
    assert await wr(c, [0x11, 0x22], stop=False) == [0] * 3
    a, d = await rd(c, 3, start=c.rstart, stop=False)
    assert (a, d) == (0, down(0x42, 3)), [hex(x) for x in d]
    assert await wr(c, [0x33], start=c.rstart, stop=False) == [0, 0]
    for b in (1, 0, 1):
        await c.write_bit(b)
    assert await wr(c, [0x44], start=c.rstart, stop=False) == [0, 0]
    for b in (1, 0, 1, 1, 0):
        await c.write_bit(b)
    await c.stop()
    assert await wr(c, [0x55]) == [0, 0]
    await tick(dut, 400)
    end(t, bm)
    assert host(hl) == [0x11, 0x22, 0x33, 0x44, 0x55]
    assert not any(m["loss"] for m in hl.msgs) and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
async def test_cht_long(dut):
    """80 bytes in one write: more than the store holds."""
    c, hl, bm, t = await bench(dut, hold=20)
    d = [(7 * i + 3) & 0xFF for i in range(80)]
    assert await wr(c, d) == [0] * 81
    await tick(dut, 800)
    end(t, bm)
    assert host(hl) == d and not bm.bad
    cocotb.log.info(f"LONG: SCL held {c.held} clocks")
    assert c.held == 0, f"SCL held {c.held} clocks with a host that is ready"


@cocotb.test()
@cocotb.parametrize(wake=["idle"] if rx.GL else ["idle", "before", "mid"])
async def test_cht_full(dut, wake):
    """I7. Host busy: 32 bytes ACKed, the last one after an SCL hold of about 1 ms, then NACK. While the host is busy
    our write address gets no ACK. Rule checked: ACKed bytes == bytes the host gets."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True)
    d = [(5 * i + 1) & 0xFF for i in range(38)]
    r = await wr(c, d)
    acked = [b for b, a in zip(d, r[1:]) if a == 0]
    cocotb.log.info(f"FULL: {len(acked)} bytes ACKed, pattern {''.join(map(str, r))}, SCL held {c.held} clocks")
    assert r == [0] * 33 + [1] * 6
    assert 57000 < c.held <= 60000, f"SCL held {c.held} clocks, want about 60,000"
    second = [0x91, 0x92, 0x93, 0x94]
    if wake == "idle":           # host back while the bus is idle
        hl.release()
        await tick(dut, 1500)
    if wake == "before":
        hl.release()             # host back during the next START / address
    if wake == "mid":            # host back in the middle of a data byte
        async def later():
            await tick(dut, 1700)
            hl.release()
        cocotb.start_soon(later())
    r2 = await wr(c, second)
    acked += [b for b, a in zip(second, r2[1:]) if a == 0]
    assert r2 == ([1] * 5 if wake == "mid" else [0] * 5), f"{wake}: {r2}"
    await tick(dut, 1500)
    r3 = await wr(c, [0xE1, 0xE2])
    await tick(dut, 1500)
    end(t, bm)
    cocotb.log.info(f"FULL {wake}: second {r2}, third {r3}, host {len(host(hl))}, losses {sum(m['loss'] for m in hl.taken())}")
    assert r3 == [0, 0, 0]
    assert host(hl) == acked + [0xE1, 0xE2]
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(back=[3000, 20000, 45000])
async def test_cht_host_busy_hold(dut, back):
    """The host is busy when the 32nd byte arrives and comes back `back` clocks later: SCL is held until then, no
    byte is lost or NACKed. Then the same again with the next 32 bytes."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True)
    d = [(11 * i + 7) & 0xFF for i in range(70)]

    async def host_side():
        for n in (1, 2):
            hl.busy()
            await byte32(c, n)
            await tick(dut, back)
            hl.release()
            await tick(dut, 1500)
    w = cocotb.start_soon(host_side())
    r = await wr(c, d)
    await tick(dut, 1500)
    w.cancel()
    end(t, bm)
    cocotb.log.info(f"BUSY {back}: SCL held {c.held} clocks in all")
    assert r == [0] * 71 and host(hl) == d
    # after the release: the host's own wait (64), then 2 messages of 67 transfers of 4 clocks with their ACKs, about 540:
    # below 800 clocks per hold
    assert 2 * back - 200 < c.held < 2 * (back + 800), c.held
    assert not any(m["loss"] for m in hl.msgs) and not bm.bad, bm.bad[:4]


LATE = list(range(0, 40, 4)) + list(range(40, 121, 10))


def setups(mon):
    """Clocks from the last SDA change of the chip to each release of SCL by the chip."""
    out, sda = [], 0
    for e in range(1, len(mon.rows)):
        if mon.oe(e, 8 + rx.SDA) != mon.oe(e - 1, 8 + rx.SDA):
            sda = e
        if mon.oe(e - 1, 8 + rx.SCL) and not mon.oe(e, 8 + rx.SCL):
            out.append(e - sda)
    return out


@cocotb.test()
@cocotb.parametrize(case=[("400k", 60)] if rx.GL else [("400k", n) for n in LATE] + [("100k", n) for n in (0, 60, 110, 130, 150, 180, 250)])
async def test_cht_late_ack(dut, case):
    """The core is late at every byte, 2 * nops clocks: SCL is held, every byte is ACKed and reaches the host. The ACK is
    on SDA for the set-up time of the listing, 4 x 19 = 76 clocks, before SCL is let go."""
    sp, nops = case
    c, hl, bm, t = await bench(dut, sp, hold=20, at="BYTE", nops=nops)
    d = [[0x10 * k + i for i in range(6)] for k in (1, 2)]
    r = [await wr(c, x) for x in d]
    await tick(dut, 800)
    end(t, bm)
    cocotb.log.info(f"LATE {sp} {nops}: SCL held {c.held} clocks, {bm.report()}")
    assert r == [[0] * 7] * 2 and host(hl) == d[0] + d[1], r
    assert not bm.bad, bm.bad[:4]
    assert nops < SP[sp][0] * 3 // 4 or c.held > 12 * 40, "fixture: no hold"
    assert all(x == 76 for x in setups(t[0])), setups(t[0])


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(seed=list(range(12)))
async def test_cht_random(dut, seed):
    """Random traffic at 400 kHz: writes, reads, foreign frames, STOP or repeated START after any bit of a
    written byte or address, host busy at random times (odd seeds). Every ACKed byte reaches the host once and
    in order, no NACKed one does, bit 8 is the ACK bit sent before the byte."""
    g = random.Random(seed)
    c, hl, bm, t = await bench(dut, hold=g.choice([0, 20, None]), short=True)
    want, joined, first = [], False, c.L  # want: (unit, must arrive)

    async def host_busy():
        while True:
            await tick(dut, g.randrange(500, 9000))
            hl.busy()
            await tick(dut, g.randrange(500, 60000))
            hl.release()
    if seed & 1:
        t.append(cocotb.start_soon(host_busy()))
    since = 0  # units stored since the last START at which the host had taken everything

    def taken():
        return [x for m in hl.taken() for x in HostLink.units(m, 9)]

    def left():
        """The tail of `want` that the host has not got (a unit that need not arrive is skipped if it did not)."""
        got, i = taken(), 0
        for k, (u, must) in enumerate(want):
            if i == len(got):
                return want[k:]
            i += got[i] == u
        return []
    for _ in range(14):
        if not left():
            since = 0
        c.L, c.H = first + g.choice([0, 0, 7, 40]), 36 + g.choice([0, 0, 5, 30])
        kind = g.choice(["write", "write", "write", "read", "foreign", "cut"])
        await (c.rstart if joined else c.start)()
        cut = None
        if kind == "cut":            # inside the address
            for i in range(g.randrange(8)):
                await c.write_bit(W >> (7 - i) & 1)
        elif kind == "read":
            a = await c.write_byte(RD)
            assert a == 0, "read address NACK"
            n = g.randrange(1, 5)
            d = [await c.read_byte(i < n - 1) for i in range(n)]
            assert d == down(d[0], n), [hex(x) for x in d]
        else:
            a = await c.write_byte(W if kind == "write" else g.choice([0x52, 0x20, 0xB0, 0xD0]))
            # a write address is refused only if the store was full since the host had taken everything (spec 7)
            assert a == (kind == "foreign") or since >= 32, f"{kind}: address ACK bit {a}, {since} units"
            assert a or kind == "write", "ACK of a foreign address"
            for _ in range(g.choice([0, 1, 3, 9, 36] if seed & 1 else [0, 1, 3, 9])):
                b = g.randrange(256)
                full = len(left()) >= 32
                n = await c.write_byte(b)
                # a NACK needs a reason: foreign, NACK before in this transfer, store full
                assert n == 0 or a or full, f"NACK with {len(left())} units in the store"
                if n == 0:
                    want.append((a << 8 | b, True))
                    since += 1
                assert kind == "write" or n, "ACK in a foreign transfer"
                assert seed & 1 or n == (kind == "foreign"), "NACK with a host that is ready"
                a = n
            if g.randrange(2):
                b, cut = g.randrange(256), g.randrange(8)
                for i in range(cut):
                    await c.write_bit(b >> (7 - i) & 1)
        joined = g.randrange(3) == 0
        if cut == 7 and kind == "write":  # the event is in the 8th clock: a whole byte, no ACK slot, can arrive
            want.append((a << 8 | b & 0xFE | joined, False))
            since += 1
        if not joined:
            await c.stop()
    if joined:
        await c.stop()
        if cut == 7 and kind == "write":  # the last event was a STOP after all
            want[-1] = (want[-1][0] & ~1, False)
    if seed & 1:
        t.pop().cancel()
        hl.release()
    await tick(dut, 3000)
    end(t, bm)
    got = [x for m in hl.taken() for x in HostLink.units(m, 9)]
    cocotb.log.info(f"RANDOM {seed}: {len(want)} units, losses {sum(m['loss'] for m in hl.taken())}")
    i = 0
    for u, must in want:
        if i < len(got) and got[i] == u:
            i += 1
        else:
            assert not must, f"unit {hex(u)} missing at {i}: {[hex(x) for x in got[i:i + 4]]}"
    assert i == len(got), f"extra units {[hex(x) for x in got[i:i + 4]]}"
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(rw=[0, 1], nops=LATE)
async def test_cht_late_address(dut, rw, nops):
    """The core is late at the address, 2 * nops clocks: SCL is held, the address is ACKed, the data is right."""
    c, hl, bm, t = await bench(dut, hold=20, at="ADDR", nops=nops)
    if rw:
        assert await rd(c, 3) == (0, down(0x42, 3))
    else:
        assert await wr(c, [0x66, 0x67]) == [0, 0, 0]
    await tick(dut, 60)
    assert rx.bit(dut.uio_in.value, rx.SDA) == 1, "SDA held after the STOP"
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    cocotb.log.info(f"LATE ADDRESS rw {rw} nops {nops}: SCL held {c.held} clocks, {bm.report()}")
    assert host(hl) == ([] if rw else [0x66, 0x67]) + [0x68]
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=LATE)
async def test_cht_late_foreign(dut, nops):
    """Another address with a late core: SCL is held at most for the time the core is late, SDA is never driven."""
    c, hl, bm, t = await bench(dut, hold=20, at="ADDR", nops=nops)
    assert await wr(c, [0x00, 0x5A], a=0x52) == [1, 1, 1]
    assert not any(r["oe"] >> rx.SDA & 1 for r in t[0].rows), "SDA driven in a foreign transfer"
    cocotb.log.info(f"LATE FOREIGN {nops}: SCL held {c.held} clocks")
    assert c.held <= 2 * nops and (nops > 60) <= (c.held > 0), c.held
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x68] and not bm.bad, bm.bad[:4]


async def recover(c, hl, t, wait=600, stop=True, seen=host):
    """After a transfer that went wrong: both lines are free, and after one more STOP the next write is normal.
    stop=False: a STOP has come already. seen=units: older bytes may be ones nobody wrote."""
    await tick(c.dut, wait)
    assert released(c.dut), "the chip still drives a line"
    if stop:
        await c._wait(c.L)
        c._set(sda=0, scl=0)
        await c.stop()
    n = len(seen(hl))
    assert await wr(c, [0x77, 0x78]) == [0, 0, 0], "the next write"
    await tick(c.dut, 500)
    assert seen(hl)[n:] == [0x77, 0x78]


def released(dut):
    return int(dut.uio_oe.value) >> rx.SDA & 3 == 0  # SDA uio2, SCL uio3


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=[0, 4, 8, 12, 20, 30, 33, 36, 40, 60, 90, 120])
async def test_cht_late_read(dut, nops):
    """The core is late at every byte of a read: right data, or SCL held. The NACK of the last byte must be seen within
    72 clocks (docs/channels.md section 1): then the STOP is good. Later: the chip lets go and the next write works."""
    c, hl, bm, t = await bench(dut, hold=20, at="RACK", nops=nops)
    a, d = await rd(c, 5, stop=2 * nops <= 72)
    cocotb.log.info(f"LATE READ {nops}: {[hex(x) for x in d]}, SCL held {c.held} clocks")
    assert a == 0 and d == down(0x42, 5), [hex(x) for x in d]
    assert not bm.bad, bm.bad[:4]
    if 2 * nops <= 72:
        await tick(dut, 60)
        assert rx.bit(dut.uio_in.value, rx.SDA) == 1, "SDA low after the STOP"
        assert await wr(c, [0x68]) == [0, 0]
    else:
        await recover(c, hl, t)
    end(t, bm)


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=[0, 20, 40, 45, 80, 120])
async def test_cht_late_read_start(dut, nops):
    """The core is late when it starts ch1 again after the 9th SCL rise of a read address. The deadline is the next rise,
    114 clocks (docs/channels.md section 1), with the program's own steps in it: 90 clocks late must work. Later: recovery."""
    c, hl, bm, t = await bench(dut, hold=20, at="NINTH", nops=nops)
    a, d = await rd(c, 4, stop=nops <= 45)
    cocotb.log.info(f"LATE READ START {nops}: ACK {a}, {[hex(x) for x in d]}")
    if nops <= 45:
        assert a == 0 and d == down(0x42, 4), [hex(x) for x in d]
        assert await wr(c, [0x68]) == [0, 0] and not bm.bad, bm.bad[:4]
    else:
        await recover(c, hl, t, 65536 + 1000)  # spec 6: at the latest the timeout lets go
    end(t, bm)


def scl_highs(mon, start=0):
    """Lengths of the SCL high times between two falls, as seen at the pin, from clock `start` on."""
    v = [r["uin"] >> rx.SCL & 1 for r in mon.rows[start:]]
    f = [e for e in range(1, len(v)) if v[e] != v[e - 1]]
    return [b - a for a, b in zip(f, f[1:]) if v[a]]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(rs=[0, 1], nops=list(range(0, 52, 3)) + list(range(52, 62)))
async def test_cht_late_start(dut, rs, nops):
    """A START that needs a fast answer: the first one after power-on (rs = 0) or a repeated one (rs = 1). The core is late
    2 * nops clocks. Up to 6 clocks: ACK. Later: ACK or refusal of the whole transfer. SCL is always let go, the host gets
    exactly the ACKed bytes. An SCL high time is cut short only if the core is about one SCL low time late (section 1)."""
    c, hl, bm, t = await bench(dut, hold=20, at="START", nops=nops)
    if rs:
        await c.start()
        for b in (1, 0, 1):
            await c.write_bit(b)
        await tick(dut, 200)
    r = await wr(c, [0x66, 0x67], start=c.rstart if rs else c.start)
    await tick(dut, 500)
    short = [x for x in scl_highs(t[0]) if x < c.H]
    cocotb.log.info(f"LATE START rs {rs} nops {nops}: {r}, short SCL highs {short}")
    assert r in ([0] * 3, [1] * 3) and (nops > 3 or r == [0] * 3), r
    assert rx.bit(dut.uio_in.value, rx.SDA) == 1 and rx.bit(dut.uio_in.value, rx.SCL) == 1
    assert host(hl) == ([] if r[0] else [0x66, 0x67])
    assert not bm.bad, bm.bad[:4]
    assert not short or 2 * nops >= 78, short  # one SCL low time
    assert await wr(c, [0x68]) == [0, 0], "the next transfer comes after a STOP"
    end(t, bm)


ANY_LATE = [0, 5, 10, 18, 30, 45, 60, 80, 120, 200, 350, 500, 620, 700]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=ANY_LATE)
async def test_cht_ready_start(dut, nops):
    """Spec 1: after a STOP the chip is ready. However late the core sees the next START, our address and the bytes are
    ACKed and right. Write, read, write."""
    c, hl, bm, t = await bench(dut, hold=20, at="READY", nops=nops)
    assert await wr(c, [0x11]) == [0, 0]
    assert await wr(c, [0x66, 0x67]) == [0] * 3
    assert await rd(c, 3) == (0, down(0x42, 3))
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    cocotb.log.info(f"READY START {nops}: SCL held {c.held} clocks")
    assert host(hl) == [0x11, 0x66, 0x67, 0x68] and not bm.bad, bm.bad[:4]
    # The address ACK comes about 1,090 clocks after the START at 400 kHz. nops = 620 is 1,240 clocks late: SCL must be held.
    assert nops < 620 or c.held > 0, "fixture: never late at the ACK"


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(case=[("READY", n) for n in (0, 20, 40, 58, 65, 75, 200)] + [("STOP", n) for n in (0, 20, 40, 58, 65, 75)])
async def test_cht_late_foreign_start(dut, case):
    """Other addresses after a STOP, with a core that is late at the START or at the STOP. 0x28 and 0x68 are ours shifted by one
    bit. SDA is never driven. READY: at any time. STOP: up to 150 clocks (a START handled 116 clocks late or more is
    an open point)."""
    at, nops = case
    c, hl, bm, t = await bench(dut, hold=20, at=at, nops=nops)
    assert await wr(c, [], a=0x20) == [1]  # gives the first STOP
    for a in (0x28, 0x68, 0x52, 0x14):
        assert await wr(c, [0x50, 0xA0], a=a << 1) == [1] * 3, hex(a)
        await tick(dut, 200 if at == "READY" else 0)  # STOP: the shortest bus free time, so the START can come first
    assert not any(r["oe"] >> rx.SDA & 1 for r in t[0].rows), "SDA driven in a foreign transfer"
    await tick(dut, 500)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=[0, 10, 20, 30, 40, 50, 60, 70])
async def test_cht_late_stop(dut, nops):
    """Spec 3: the core is late at the STOP, 2 * nops clocks, and the next START comes after the shortest bus free time. The
    next transfer is ACKed whole or refused whole; ACKed up to 40 clocks late (the free time is 78). Then normal again."""
    c, hl, bm, t = await bench(dut, hold=20, at="STOP", nops=nops)
    assert await wr(c, [0x11]) == [0, 0]
    r = await wr(c, [0x66, 0x67])
    cocotb.log.info(f"LATE STOP {nops}: {r}")
    assert r in ([0] * 3, [1] * 3) and (nops > 20 or r == [0] * 3), r
    await tick(dut, 600)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x11] + ([] if r[0] else [0x66, 0x67]) + [0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(case=[(W, 3), (0x28 << 1, 3), (0x68 << 1, 3), (W, 0), (0x40, 0)])
async def test_cht_missed_event(dut, case):
    """Spec 4: START, 3 bits or none, and a repeated START before the core looks (1,000 clocks late): that transfer is refused, SDA is
    not driven, SCL is let go, the next transfer is normal and after it the chip is ready again (spec 1: ch1 and ch3 run). With no
    bits, address byte 0x40 looks like our address: the pulse of the repeated START is in front of it."""
    a, n = case
    c, hl, bm, t = await bench(dut, hold=20, at="READY", nops=500)
    assert await wr(c, [], a=0x20) == [1]
    e = t[0].e
    await c.start()
    for b in (1, 0, 1)[:n]:
        await c.write_bit(b)
    assert await wr(c, [0x66, 0x67], start=c.rstart, a=a) == [1] * 3
    assert not any(r["oe"] >> rx.SDA & 1 for r in t[0].rows[e:]), "SDA driven"
    await tick(dut, 500)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x68] and not bm.bad, bm.bad[:4]
    assert [sig(chan(dut, i), "run") for i in (1, 3)] == [1, 1], "not ready after the STOP"


@cocotb.test()
@cocotb.parametrize(n=[9] if rx.GL else [0, 1, 3, 6, 7, 8, 9, 10, 18, 27])
async def test_cht_bus_recovery(dut, n):
    """Spec 5: n + 1 SCL pulses with SDA released and no START, after a STOP. The chip never pulls SCL or SDA. The next transfer works."""
    c, hl, bm, t = await bench(dut, hold=20)
    assert await wr(c, [0x11]) == [0, 0]
    await tick(dut, 200)
    e = t[0].e
    c._set(scl=0)
    for _ in range(n):
        await c.write_bit(1)
    await c._wait(c.L)
    await c._scl_up()
    await tick(dut, 3000)
    assert not any(r["oe"] >> rx.SDA & 3 for r in t[0].rows[e:]), "a line is driven with no transfer"
    assert await wr(c, [0x68]) == [0, 0] and await wr(c, [0x69]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x11, 0x68, 0x69] and not bm.bad, bm.bad[:4]


@cocotb.test()
@cocotb.parametrize(case=[(0x46, 1)] if rx.GL else [(a, d) for a in (0x46, W) for d in (1, 3, 8, 14)])
async def test_cht_false_stop(dut, case):
    """Spec 5: in a data byte, also of another device, SDA rises d clocks before an SCL fall as the chip sees it: a false STOP. At the end of
    that SCL low the chip does not hold SCL. After a real STOP the next write is normal."""
    a, d = case
    c, hl, bm, t = await bench(dut)
    await wr(c, [0x11], a=a)
    await tick(dut, 300)
    await c.start()
    await c.write_byte(a)
    await c.write_bit(0)
    await c._wait(20)
    c._set(sda=0)
    await c._wait(c.L - 20)
    await c._scl_up()
    await c._wait(c.H - c.tr - 1 - d)
    c._set(sda=1)  # seen high c.tr + 1 clocks later
    await c._wait(c.tr + 1 + d)
    c._set(scl=0)
    await c._wait(c.L)
    assert int(dut.uio_oe.value) >> rx.SDA & 3 == 0, "the chip drives a line after a false STOP"
    await c._scl_up()
    await c._wait(c.H)
    c._set(scl=0)
    await c._wait(c.L // 2)
    await c.stop()
    await tick(dut, 300)
    n = len(host(hl))
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl)[n:] == [0x68], [hex(x) for x in host(hl)]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=[200, 250, 320, 335, 350, 400])
async def test_cht_late_recovery(dut, nops):
    """Spec 5 with the core late at the STOP, so it gets ready in the middle of 20 recovery pulses: SCL is let go, and after a STOP the
    next write is normal."""
    c, hl, bm, t = await bench(dut, hold=20, at="STOP", nops=nops)
    assert await wr(c, [0x11]) == [0, 0]
    await tick(dut, 300)
    c._set(scl=0)
    for _ in range(20):
        await c.write_bit(1)
    assert c.held < c.L, "SCL held longer than one SCL low time"
    await c.stop()
    await tick(dut, 2 * nops + 300)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x11, 0x68]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(rs=[0, 1], n=[3, 8, 9, 20])
async def test_cht_busy_bus(dut, rs, n):
    """Spec 2: the chip starts in the middle of another transfer (no START seen, n more bits). No line is driven. Then a STOP and
    our transfer, or a repeated START and our transfer: ACK."""
    c, hl, bm, t = await bench(dut, hold=20)
    c._set(scl=0)
    for i in range(n):
        await c.write_bit(0xA0 >> (7 - i % 8) & 1)
    await c._wait(c.hold)
    if not rs:
        await c.stop()
    await tick(dut, 200)
    assert not any(r["oe"] >> rx.SDA & 3 for r in t[0].rows), "a line is driven in a foreign transfer"
    assert await wr(c, [0x66], start=c.rstart if rs else c.start) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x66] and not bm.bad, bm.bad[:4]


async def pause(c, bits, level, clocks):
    """`bits` more clock pulses with SDA = the bits (None: released, a slot of the chip), then SCL stays at `level` for `clocks`
    in the next bit."""
    for b in bits:
        await c.write_bit(1 if b is None else b)
    await c._wait(c.hold)
    c._set(sda=1)
    await c._wait(c.L - c.hold)
    if level:
        await c._scl_up()
    await c._wait(clocks)


ADDR = [1, 0, 1, 0, 0, 0, 0]
# where the controller stops: name -> (bits after the START, whole bytes that were stored before it)
STUCK = {"address": (ADDR[:4], []), "write ACK": (ADDR + [0], []), "write byte": (ADDR + [0, None, 1, 0], []),
         "byte ACK": (ADDR + [0, None] + [1, 0] * 4, [0xAA]), "read ACK": (ADDR + [1], []),
         "read byte": (ADDR + [1, None] + [None] * 3, []), "read ACK slot": (ADDR + [1, None] + [None] * 8, []),
         "read bit 8": (ADDR, []), "read byte 2": (ADDR + [1, None] + [None] * 8 + [0] + [None] * 3, [])}


@cocotb.test(skip=rx.GL, timeout_time=4000, timeout_unit="sec")  # run time
@cocotb.parametrize(where=list(STUCK), level=[0, 1])
async def test_cht_stuck(dut, where, level):
    """Spec 6: the controller stops clocking inside a transfer, SCL low or high. After 65,536 clocks (plus the steps since the
    last wait began) the chip has let go of both lines and gives no ACK until the next START, also if the rest of our address comes.
    Then it is normal again."""
    c, hl, bm, t = await bench(dut, hold=20)
    assert await wr(c, [0x11]) == [0, 0]
    await c.start()
    await pause(c, STUCK[where][0], level, 65536 + 1000)
    assert released(dut), "a line is still driven after the timeout"
    e = t[0].e
    rest = where == "address" and not level  # the paused bit is then a 0
    if level:
        c._set(scl=0)
    else:
        if rest:
            c._set(sda=0)
            await c._wait(c.L)
        await c._scl_up()
        await c._wait(c.H)
        c._set(scl=0)
    for b in [0] * 3 * rest + [1] * 20:
        await c.write_bit(b)
    assert not any(r["oe"] >> rx.SDA & 3 for r in t[0].rows[e:]), "a line is driven after the timeout"
    await c.stop()
    await tick(dut, 200)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x11] + STUCK[where][1] + [0x68], [hex(x) for x in host(hl)]
    # The timeout itself lets go of SDA: level 1 with SCL high, level 0 late in a long SCL low (t_VD). Nothing else may be wrong.
    bad = [x for x in bm.bad if "t_VD" not in x[1]]
    assert level or not bad, bad[:4]


@cocotb.test(skip=rx.GL, timeout_time=4000, timeout_unit="sec")  # run time
@cocotb.parametrize(ready=[0, 1])
async def test_cht_stuck_start(dut, ready):
    """Spec 6 right after the START (SCL stays high), ready and not ready: after the timeout no line is driven and there is no ACK
    until the next START, then normal again."""
    c, hl, bm, t = await bench(dut, hold=20)
    if ready:
        assert await wr(c, [0x11]) == [0, 0]
    c._set(sda=0)
    await c._wait(65536 + 1000)
    e = t[0].e
    c._set(scl=0)
    for b in ADDR + [0] + [1] * 12:
        await c.write_bit(b)
    assert not any(r["oe"] >> rx.SDA & 3 for r in t[0].rows[e:]), "a line is driven after the timeout"
    await c.stop()
    await tick(dut, 200)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x11] * ready + [0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(n=[1, 2, 3])
async def test_cht_read_cut(dut, n):
    """Spec 11: a repeated START after n bytes that were all ACKed (no NACK). The next write is ACKed whole or refused whole, the one after
    it is normal. The read data starts at 0xC2 here: the next bit is a 1, so SDA is free for the START."""
    c, hl, bm, t = await bench(dut, hold=20, data=0xC2)
    await c.start()
    assert await c.write_byte(RD) == 0
    assert [await c.read_byte(1) for _ in range(n)] == down(0xC2, n)
    r = await wr(c, [0x66, 0x67], start=c.rstart)
    cocotb.log.info(f"READ CUT {n}: {r}")
    assert r in ([0] * 3, [1] * 3), r
    await tick(dut, 200)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == ([] if r[0] else [0x66, 0x67]) + [0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL, timeout_time=4000, timeout_unit="sec")  # run time
@cocotb.parametrize(level=[0, 1], k=[3, 8, 12, 17])
async def test_cht_long_pause(dut, level, k):
    """Section 1: a pause up to 1.09 ms (65,536 clocks) is allowed. 60,000 clocks in bit k of a write (a wait can have begun up to
    one byte, about 1,200 clocks, before): every byte is ACKed. Bits 0..8 = the address and its ACK."""
    c, hl, bm, t = await bench(dut, hold=20)
    bits = [int(x) for x in f"{W:08b}"] + [None] + [int(x) for x in f"{0x5A:08b}"] + [None]
    await c.start()
    ack = []
    for i, b in enumerate(bits):
        await c._wait(c.hold)
        c._set(sda=1 if b is None else b)
        await c._wait(c.L - c.hold + (60000 if i == k and not level else 0))
        await c._scl_up()
        await c._wait(c.H // 2)
        if b is None:
            ack.append(c.sda())
        await c._wait(c.H - c.H // 2 + (60000 if i == k and level else 0))
        c._set(scl=0)
    await c.stop()
    assert ack == [0, 0]
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == [0x5A, 0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(at=["SLOT", "ACK", "PUSHED"], nops=[0, 5, 12, 24, 33, 40, 48, 68, 90, 200, 560, 620, 740])
async def test_cht_late_slot(dut, at, nops):
    """Spec 9: the core is late (2 * nops clocks) before it starts data in, between that and the address ACK, or after the
    ACK, when a whole byte can have arrived already. Every byte is ACKed and reaches the host."""
    c, hl, bm, t = await bench(dut, hold=20, at=at, nops=nops)
    assert await wr(c, [0x66, 0x67, 0x68]) == [0] * 4
    await tick(dut, 500)
    end(t, bm)
    cocotb.log.info(f"LATE {at} {nops}: SCL held {c.held} clocks")
    assert host(hl) == [0x66, 0x67, 0x68] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
async def test_cht_short_writes(dut):
    """Spec 7. Host busy, 1-byte writes. 32 places: 32 writes are ACKed. No hold before the 32nd byte, there the
    hold until the timeout. The 33rd write is refused. The host gets exactly the 32 bytes, then writes work again."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True, short=True)
    r = [await wr(c, [i]) for i in range(31)]
    assert c.held == 0, "a hold with places left"
    r.append(await wr(c, [31]))
    assert c.held > 3000, "no hold at the 32nd byte"
    assert await wr(c, [0xEE]) == [1, 1], "no place left and the host is busy"
    hl.release()
    await tick(dut, 2500)
    assert await wr(c, [0x68]) == [0, 0]
    await tick(dut, 500)
    end(t, bm)
    assert r == [[0, 0]] * 32, [i for i, x in enumerate(r) if x != [0, 0]]
    assert host(hl) == list(range(32)) + [0x68] and not bm.bad, bm.bad[:4]


async def full_then_16(dut, d, short=True):
    """Host busy, one write: byte 32 is held until the timeout and ACKed, then the host takes one message (16 units) and is busy
    again: 16 places are free. The transfer is still open. The bytes d[32:] go on."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True, short=short)

    async def one():
        await byte32(c)
        await tick(dut, 6000 if short else 63000)
        hl.release()
        for _ in range(20000):
            if hl.taken():
                break
            await tick(dut)
        assert hl.taken(), "fixture: the host took nothing"
        hl.busy()
    w = cocotb.start_soon(one())
    assert await wr(c, d[:32], stop=False) == [0] * 33
    await w
    for b in d[32:]:
        assert await c.write_byte(b) == 0, "a place is free"
    return c, hl, bm, t


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(more=[0, 1, 10])
async def test_cht_partly_empty(dut, more):
    """Spec 7 (owner's choice A): the store was full, the host took 16 of 32, `more` bytes went in after that. Our write address is refused
    until the host has taken everything, then writes work again. Reads are never refused."""
    d = [(5 * i + 2) & 0xFF for i in range(32 + more)]
    c, hl, bm, t = await full_then_16(dut, d)
    await c.stop()
    assert [await wr(c, [0xEE]) for _ in range(2)] == [[1, 1]] * 2
    assert await rd(c, 2) == (0, down(0x42, 2))
    hl.release()
    await tick(dut, 2500)
    assert await wr(c, [0x68, 0x69]) == [0] * 3
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == d + [0x68, 0x69] and not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(back=[None, 200, 700, 1200, 1500, 1800, 2100])
async def test_cht_old_loss(dut, back):
    """Spec 7, 10: a byte is dropped (store full) and the STOP comes in the high time of its 8th bit, so the program does not see the loss.
    The host comes back `back` clocks after the START of the next write (None: after it): that write is taken whole or refused
    whole, the host gets exactly the ACKed bytes, the write after it is normal."""
    d = [(3 * i + 1) & 0xFF for i in range(48)]
    c, hl, bm, t = await full_then_16(dut, d)
    for i in range(7):               # byte 49: dropped, cut by a STOP in its 8th bit
        await c.write_bit(1)
    await c.stop()
    s = [0x91, 0x92, 0x93]
    if back is not None:
        async def later():
            await tick(dut, back)
            hl.release()
        cocotb.start_soon(later())
    r = await wr(c, s)
    hl.release()
    await tick(dut, 3000)
    assert await wr(c, [0x68, 0x69]) == [0] * 3
    await tick(dut, 1500)
    end(t, bm)
    cocotb.log.info(f"OLD LOSS {back}: {r}")
    assert r in ([0] * 4, [1] * 4) and (back is not None or r[0] == 1), r
    assert sum(m["loss"] for m in hl.taken()) == 1, "fixture: byte 49 was not dropped"
    assert host(hl) == d + (s if r[0] == 0 else []) + [0x68, 0x69], [hex(x) for x in host(hl)]
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(back=[None, 100, 500, 900, 1300, 1700])
async def test_cht_loss_not_seen(dut, back):
    """Spec 10 with a late core (1,360 clocks after each address ACK) and a busy host: 31 bytes, then two writes that are cut by a STOP in the
    8th bit of their first byte. The first of these bytes takes the last place, the second is dropped, the program sees neither.
    Next write: a byte is ACKed only if it reaches the host, and SCL is held only for the rest of the time the core is late. The write after it is normal."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True, at="PUSHED", nops=680)
    d = [(3 * i + 1) & 0xFF for i in range(31)]
    assert await wr(c, d) == [0] * 32
    await tick(dut, 1500)
    for _ in range(2):
        assert await wr(c, [], stop=False) == [0]
        for _ in range(7):
            await c.write_bit(1)
        await c.stop()
        await tick(dut, 1500)
    s = [0x91, 0x92, 0x93]
    if back is not None:
        async def later():
            await tick(dut, back)
            hl.release()
        cocotb.start_soon(later())
    held = c.held
    r = await wr(c, s)
    held = c.held - held
    hl.release()
    await tick(dut, 3000)
    assert await wr(c, [0x68, 0x69]) == [0] * 3
    await tick(dut, 1500)
    end(t, bm)
    cocotb.log.info(f"LOSS NOT SEEN {back}: {r}, SCL held {held} clocks")
    assert sum(m["loss"] for m in hl.taken()) == 1, "fixture: no byte was dropped"
    assert host(hl) == d + [0xFE] + [b for b, a in zip(s, r[1:]) if a == 0] + [0x68, 0x69], [hex(x) for x in host(hl)]
    assert r == sorted(r), f"a byte ACKed after a NACK: {r}"
    # late 1,360 clocks, of which the ACK bit and 8 data bits take at least 9 * (78 + 36) = 1,026; then a NACK, or an ACK with 76 clocks of set-up
    assert held <= 1360 - 1026 + 76, held
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
async def test_cht_one_hold(dut):
    """The host takes one message (16 units) during the hold and is busy again: one hold only. Then bytes are ACKed while there is
    room, the first dropped one is NACKed, and the host gets exactly the ACKed bytes."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True, short=True)

    async def one():
        await byte32(c)
        n = len(hl.taken())
        hl.release()
        while len(hl.taken()) == n:
            await tick(dut)
        hl.busy()
    w = cocotb.start_soon(one())
    d = [(3 * i + 1) & 0xFF for i in range(60)]
    r = await wr(c, d)
    hl.release()
    await tick(dut, 2500)
    w.cancel()
    end(t, bm)
    n = r[1:].index(1)
    cocotb.log.info(f"ONE HOLD: {n} bytes ACKed, SCL held {c.held} clocks")
    assert n == 48 and r == [0] * 49 + [1] * 12, r
    assert c.held < 5000 and host(hl) == d[:48] and not bm.bad, (c.held, bm.bad[:4])


@cocotb.test()
@cocotb.parametrize(case=[(8, 0), (8, 1)] if rx.GL else [(b, rw) for b in range(1, 9) for rw in ((0, 1) if b == 8 else (0,))])
async def test_cht_abort_address(dut, case):
    """STOP or repeated START in the SCL high time of an address bit: a 0 bit can only become a STOP,
    a 1 bit only a START."""
    bit, rw = case
    sr = (RD if rw else W) >> (8 - bit) & 1
    c, hl, bm, t = await bench(dut, hold=20)
    await c.start()
    for i in range(bit - 1):
        await c.write_bit((RD if rw else W) >> (7 - i) & 1)
    await c._wait(20)
    c._set(sda=sr)
    await c._wait(c.L - 20)
    await c._scl_up()
    await c._wait(c.H)
    c._set(sda=1 - sr)
    await c._wait(c.H if sr else c.buf)
    if sr:                       # the event is the START
        c._set(scl=0)
        r = [await c.write_byte(b) for b in (W, 0x55)]
        await c.stop()
    else:
        r = await wr(c, [0x55])
    await tick(dut, 500)
    end(t, bm)
    assert r == [0, 0], r
    assert host(hl) == [0x55] and not bm.bad, bm.bad[:4]


async def back_case(dut, rel):
    """Store full, then the host is released rel clocks after the START of the next transfer (< 0: before it).
    Returns (restart clock of data in relative to the 9th SCL rise, ACK bits, problem or None).
    The address is ACKed only if the host took everything before the program looked."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True, short=True)
    d = [(5 * i + 1) & 0xFF for i in range(33)]
    r = await wr(c, d)
    assert r == [0] * 33 + [1], r
    h, now, ev = chan(dut, 2), [0], {}

    async def watch():
        p_ls, p_scl, rises = 1, 1, 0
        for i in range(12000):
            if i == 1000 + rel:
                hl.release()
            await rx.clock_edge(dut)
            ls, scl = sig(h, "ls"), rx.bit(dut.uio_in.value, rx.SCL)
            if p_ls and not ls:
                ev.setdefault("restart", i)
            if scl and not p_scl:
                rises += 1
                if rises == 9:
                    ev["rise9"] = i
            p_ls, p_scl = ls, scl
    w = cocotb.start_soon(watch())
    await tick(dut, 1000)
    s = [0x91, 0x92, 0x93]
    r2 = await wr(c, s)
    await tick(dut, 1500)
    r3 = await wr(c, [0xE1, 0xE2])
    await tick(dut, 1200)
    w.cancel()
    end(t, bm)
    u = [x for m in hl.taken() for x in HostLink.units(m, 9)]
    want = d[:32] + [b for b, a in zip(s, r2[1:]) if a == 0] + [0xE1, 0xE2]
    bad = None
    if r3 != [0, 0, 0] or u != want or r2 not in ([0] * 4, [1] * 4) or bm.bad or sum(m["loss"] for m in hl.taken()) != 1:
        bad = f"acks {r2} {r3}, host tail {[hex(x) for x in u[32:]]}, bus {bm.bad[:1]}"
    return ev.get("restart", 10 ** 6) - ev["rise9"], r2, bad


@cocotb.test(skip=rx.GL)  # back_case reads RTL signals
@cocotb.parametrize(rels=[(100, 300, 500, 540), (560, 580, 590, 600), (610, 620, 640, 1100)])
async def test_cht_host_back(dut, rels):
    """The host comes back around the address of the next transfer: that transfer is taken whole or refused whole."""
    got = []
    for x in rels:
        t, acks, why = await back_case(dut, x)
        cocotb.log.info(f"BACK rel {x} at {t} acks {acks}")
        assert not why, (x, t, why)
        got.append(acks[0])
    assert got == sorted(got), got
    assert rels[0] != 100 or got[0] == 0, "fixture: never taken"
    assert rels[-1] != 1100 or got[-1] == 1, "fixture: never refused"


# The core is late once, in front of any instruction of the unchanged program. Clocks; none is a whole number of bits at 400 kHz.
DELAYS = (50, 90, 170, 330, 700, 1540)


def place(mark):
    """Address of the first instruction after a label or a #@ marker."""
    s = listing("ch_i2c_target.asm")
    k = [k for k in (s.find(f"\n{mark}:"), s.find(f"#@{mark}\n")) if k >= 0]
    assert len(k) == 1, mark
    ops = [x.split("#")[0].strip() for x in s[:k[0]].split("\n")]
    return sum(1 for x in ops if x and x[-1] != ":" and x[0] != ".")


class Late:
    """Holds the core for d clocks when it comes to the instruction at `addr`, once: the program word becomes a jump to
    itself (JC R6 always jumps after the set-up part), then it is put back. No register changes."""

    def __init__(self, dut, mon, addr, d):
        self.dut, self.mon, self.d, self.addr = dut, mon, d, addr
        self.mem = dut.DUT.imem.sram.mem
        self.old, self.trap = int(self.mem[addr].value), asm("x:\n JC R6, x\n")[0] | addr
        self.hit = self.go = None  # clocks: held from, let go
        self.mem[addr].value = self.trap
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        while self.mon.rows[-1]["cmt"] != self.trap:
            await tick(self.dut)
        self.hit = self.mon.e
        await tick(self.dut, self.d)
        self.mem[self.addr].value = self.old
        self.go = self.mon.e

    def stop(self):
        self.task.cancel()

    async def done(self):
        """After the core was held: wait until it runs again. Never held: take the jump away. Returns True if it was held."""
        if self.hit is None:
            self.task.cancel()
            self.mem[self.addr].value = self.old
        else:
            await self.task
        return self.hit is not None


is_wait = is_ch(4)


def lateness(mon, log, x, reads):
    """How late the held core came to every event that has a limit in docs/channels.md section 1:
    [(kind, clocks, number of the first transfer it can hurt)]. "START": late at the START itself, which has no limit after a
    STOP. reads: START number in the log -> data bytes of that read.
    Not late: a core that sits in its WAIT at the event, or one held after it has answered the event."""
    rows = mon.rows

    def late(t, end, answered=False):
        if x.hit >= end or x.go <= t and is_wait(next(r["cmt"] for r in rows[t::-1] if r["cmt"] is not None)):
            return 0
        if x.hit >= t:
            return 0 if answered else x.d
        w = next((e for e in range(t, len(rows)) if rows[e]["cmt"] is not None and is_wait(rows[e]["cmt"])), len(rows))
        return min(x.d, w - t)
    out, n, idle = [], -1, True
    for i, (what, t) in enumerate(log):
        nxt = lambda k, m=1: ([e for w, e in log[i:] if w == k] + [mon.e] * m)[m - 1]  # noqa: B023,E731
        if what == "STOP":
            v = late(t, nxt("START"), x.addr in range(place("ready"), place("READY")))   # ready again
            out += [("STOP", v, n + 1), ("START", max(0, v - (nxt("START") - t)), n + 1)]
            idle = True
        if what == "START":
            n += 1
            if not idle:
                started = x.addr in range(place("start") + 3, place("first") - 1)  # after its CTL, up to the check
                v = late(t, nxt("fall"), started)
                out += [("rSTART", v, n), ("START", v, n)]
                if started and t <= x.hit < nxt("rise", 9):
                    out.append(("check", x.go - nxt("fall"), n))   # from the first SCL fall
            idle = False
            if n in reads:
                out.append(("ch1", late(nxt("rise", 9), nxt("rise", 10), x.addr >= place("NINTH") + 2), n))  # its CTL is done
                e = nxt("rise", 9 * (reads[n] + 1))
                out.append(("NACK", late(e, e + 72, x.addr > place("rend") or x.addr < place("NINTH")), n))  # stopped
    return out


# docs/channels.md section 1. ch1: 114 clocks with the program's own steps in it, 90 clocks late must work.
LIMIT = {"STOP": 40, "rSTART": 6, "ch1": 90, "NACK": 72}
SWEEP = os.environ.get("I2C_SWEEP") == "1"  # every delay at every instruction at both speeds: hours
PARTS = 48 if SWEEP else 6


async def free(dut, limit):
    """Both lines let go by the chip for 600 clocks."""
    n = 0
    for _ in range(limit):
        await tick(dut)
        n = n + 1 if released(dut) else 0
        if n == 600:
            return
    raise AssertionError("the chip still drives a line")


async def write_steps(c, k):
    """Step k of a sweep of writes: [(kind, bytes written, ACKs)]."""
    if k == 0:
        return [("w", [0x66, 0xA7], await wr(c, [0x66, 0xA7]))]
    if k == 1:
        a = await wr(c, [0x11], stop=False)
        return [("w", [0x11], a), ("w", [0x12], await wr(c, [0x12], start=c.rstart))]
    return [("foreign", [0x50], await wr(c, [0x50], a=0x28 << 1))]


async def read_steps(c, k, reads):
    """The same for reads: [("r", ACK, bytes read)]."""
    async def r(n, start=None):
        reads[sum(w == "START" for w, _ in c.log)] = n
        return ("r", *await rd(c, n, start=start))
    if k == 0:
        return [await r(3)]
    if k == 1:
        a = await wr(c, [0x11], stop=False)
        return [("w", [0x11], a), await r(2, c.rstart)]
    return [("w", [0x31], await wr(c, [0x31]))]


def is_part(part, whole):
    """part is in whole, in order. Bit 8 (the ACK before the byte) does not count."""
    it = iter(v & 0xFF for v in whole)
    return all(v & 0xFF in it for v in part)


async def sweep_case(dut, b, rw, addr, d, arm, first):
    """One held core, from step `arm` on. first: the first byte the next read must give, None = not known. Returns the next one."""
    c, hl, bm, t = b
    c.log.clear()
    e0, n0, reads, res, x, last = t[0].e, len(units(hl)), {}, [], None, 2
    t[:] = [y for y in t if not isinstance(y, Late)]  # the trap of the case before; end() stops the last one
    for k in range(3):
        if k == arm:
            x = Late(dut, t[0], addr, d)
            t.append(x)
        res += await (read_steps(c, k, reads) if rw else write_steps(c, k))
        if x and x.hit is not None and last == 2:
            last = min(k + 1, 2)     # the transfer after it, then the normal write below
        if k == last:
            break
    await tick(dut, 200)
    assert await x.done(), f"fixture: the core was never held at {addr}, step {arm}"
    await tick(dut, 200)
    late = lateness(t[0], c.log, x, reads)
    over = [q for q in late if q[0] in LIMIT and q[1] > LIMIT[q[0]]]
    rd_from = min([n for q, _, n in over if q in ("ch1", "NACK")], default=99)  # the first transfer a missed read deadline can hurt

    # Known limitation (section 1): the check after a repeated START comes later than the first SCL low time. Only that transfer
    # may be refused, whole; everything else stays strict.
    known = {n for q, v, n in late if q == "check" and v > c.L}

    def ev(j=99):
        """The latest answer to a STOP or repeated START, over its limit, that can hurt transfer j."""
        return max([v for q, v, n in over if q in ("STOP", "rSTART") and n <= j], default=0)
    # A read deadline missed: at the latest the 65,536-clock timeout lets go
    await free(dut, 66600 if rd_from < 99 else 3000)
    got = units(hl)[n0:]
    short = [v for v in scl_highs(t[0], e0) if v < c.H]
    msg = f"addr {addr} step {arm} late {d}: {res}, host {got}, over the limit {over}, bus {bm.bad[:2]}, short SCL highs {short}"
    shifted = False
    for j, q in enumerate(res):                    # one START each
        if j >= rd_from:
            break
        if q[0] == "w":                            # whole or refused, however late
            assert len(set(q[2])) == 1 and (ev(j) or j in known or q[2][0] == 0), msg
        if q[0] == "foreign" and set(q[2]) != {1}:  # 116 to 130 clocks late at the START, 400 kHz: an address can be read shifted
            shifted = True
            assert c.L == SP["400k"][0] and any(w == "START" and n == j and 116 <= v <= 130 for w, v, n in late), msg
        if q[0] == "r":
            assert ev(j) or j in known or q[1] == 0, msg
            assert q[2] == (down(q[2][0], len(q[2])) if q[1] == 0 else [0xFF] * len(q[2])), msg
            if q[1] == 0:
                assert ev(j) or first is None or q[2][0] == first, msg
            if ev(j) or q[1] == 0:
                first = None if ev(j) else (q[2][-1] - 2) & 0xFF  # 1 byte was fetched and not sent
    acked, every = ([v for q in qs if q[0] == "w" for v, a in zip(q[1], q[2][1:]) if a == 0] for qs in (res[:rd_from], res))
    # "about 1,000 clocks" late at a STOP or repeated START after a write: one byte nobody wrote. shifted: one byte of the other device
    extra = shifted or any(q in ("STOP", "rSTART") and v >= 900 and n and res[n - 1][0] == "w" for q, v, n in over)
    if extra:
        assert is_part(acked, got) and any(is_part(got[:i] + got[i + 1:], every) for i in range(len(got) + 1)), msg
    elif rd_from < 99:                             # later ACKed bytes can be lost, but none is made up and none was NACKed
        assert [v & 0xFF for v in got[:len(acked)]] == acked, msg
        assert is_part(got, every), msg
    else:
        assert got == acked, msg
    if rd_from == 99:
        assert not bm.bad, msg
        # SCL pulled low just after its rise: only later than one SCL low time at a START
        assert not short or any(w == "START" and v >= c.L for w, v, _ in late), msg
    # The rule for a core later than the limits: it has caught up and a STOP has come, so all is normal
    bm.bad.clear()
    try:
        await recover(c, hl, t, 1, stop=False, seen=units)
    except AssertionError as e:
        raise AssertionError(f"{e} | {msg}") from e
    assert not bm.bad, msg
    return None if ev() or rd_from < 99 else first


async def executed(dut, b, rw):
    """[(address, step)]: every instruction the sweep runs with the core on time, held from step 0 on. Those for START and STOP
    also from step 1 on: a STOP before another address, and a repeated START."""
    seen, reads, dp = {0: set(), 1: set()}, {}, rtl(dut)
    b[0].log.clear()
    now = [0]

    async def look():
        while True:
            await tick(dut)
            if int(dp.do_one.value):
                for k in range(now[0] + 1):
                    seen[k].add(int(dp.op_addr.value))
    w = cocotb.start_soon(look())
    for k in range(3):
        now[0] = min(k, 1)
        await (read_steps(b[0], k, reads) if rw else write_steps(b[0], k))
    await tick(dut, 200)
    w.cancel()
    await recover(b[0], b[1], b[3])
    return [(a, 0) for a in sorted(seen[0])] + [(a, 1) for a in sorted(seen[1]) if a < place("first")]


@cocotb.test(skip=rx.GL, timeout_time=9000, timeout_unit="sec")  # patches the program memory
@cocotb.parametrize(sp=["400k", "100k"], rw=[0, 1], part=list(range(PARTS)))
async def test_cht_late_anywhere(dut, sp, rw, part):
    """The core is late once, in front of every instruction that writes (rw = 0) or reads (rw = 1) run. Within the limits of
    docs/channels.md section 1 everything is right. Later: only what section 1 says can go wrong, and once the core has caught
    up and a STOP has come, both lines are free and the next transfer is normal.
    Each instruction gets one delay, at 100 kHz every 4th instruction. I2C_SWEEP=1: all."""
    b = await bench(dut, sp, 20)
    assert await wr(b[0], [0x10]) == [0, 0]
    await tick(dut, 500)
    where, first = await executed(dut, b, rw), None
    assert all(a >= place("idle") for a, _ in where), where
    cases = [(*q, d) for q in where for d in (DELAYS if SWEEP else random.Random(f"{sp}{rw}{q}").sample(DELAYS, 1))]
    if sp == "100k" and not SWEEP:
        cases = cases[::4]
    bad = []
    for a, arm, d in cases[part::PARTS]:
        try:
            first = await sweep_case(dut, b, rw, a, d, arm, first)
        except AssertionError as e:                # go on with a fresh chip, report all at the end
            cocotb.log.error(f"SWEEP FAIL {sp} rw {rw}: {e}")
            bad.append((a, arm, d))
            end(b[3], b[2])
            b, first = await bench(dut, sp, 20), None
            assert await wr(b[0], [0x10]) == [0, 0]
            await tick(dut, 500)
    end(b[3], b[2])
    assert not bad, f"{len(bad)} cases (address, step, clocks late): {bad}"
    cocotb.log.info(f"LATE ANYWHERE {sp} rw {rw}: {len(cases[part::PARTS])} of {len(cases)} cases, held in each")
    assert cases[part::PARTS], "fixture: no case"


async def empties(dut, b, n, mark, d, back, seed, steps):
    """Host busy, n bytes stored (n = places). It comes back `back` clocks after the START of the next write, takes all n and is
    busy again. The core is held at `mark` in that write. steps: HOLD of the program. Returns (held, address ACKed, the host was
    done during the address)."""
    c, hl, bm, t = b
    mon, n0 = t[0], len(host(hl))
    old, new = ([(seed + j + 5 * i) & 0xFF for i in range(n)] for j in (0, 128))
    hl.busy()
    assert await wr(c, old) == [0] * (n + 1)
    await tick(dut, 200)
    done = []

    async def host_side():
        await tick(dut, 1000 + back)
        hl.release()
        for _ in range(20000):
            await tick(dut)
            if len(host(hl)) == n0 + n:
                break
        done.append(mon.e)
        hl.busy()
    w = cocotb.start_soon(host_side())
    x = Late(dut, mon, place(mark), d)
    await tick(dut, 1000)
    start, h0 = mon.e, c.held
    await c.start()
    r = [await c.write_byte(W)]
    ack = mon.e
    for v in new[:-1]:
        r.append(await c.write_byte(v))
    h1 = c.held
    r.append(await c.write_byte(new[-1]))
    await c.stop()
    h2 = c.held
    await w
    held = await x.done()
    assert len(host(hl)) >= n0 + n, "fixture: the host did not take everything"
    msg = f"{mark} late {d} back {back}: {r}, host done {done[0] - start} clocks after START, held {h1 - h0} and {h2 - h1}"
    assert len(set(r)) == 1, msg                                # taken whole or refused whole
    assert r[0] == 0 or done[0] >= start, msg                   # the host had everything before the START
    assert r[0] == 1 or done[0] <= ack, msg                     # not before the host took everything
    assert h1 - h0 < (d if held else 0) + 2050, msg             # no full-buffer hold before the last place
    if r[0] == 0:
        # the last place: the hold until its timeout, HOLD x 2,050 clocks at most, then the set-up time of 76
        assert 0.95 * 2050 * steps < h2 - h1 <= 2050 * steps + 76, msg
    hl.release()
    await tick(dut, 1500)
    assert host(hl)[n0:] == old + (new if r[0] == 0 else []), msg
    assert not bm.bad and not any(m["loss"] for m in hl.taken()), msg
    return held, r[0] == 0, start <= done[0] <= ack


@cocotb.test(skip=rx.GL)  # patches the program memory
@cocotb.parametrize(mark=["full", "ADDR", "write", "empty"], d=DELAYS)
async def test_cht_late_emptied(dut, mark, d):
    """Clock hold spec 7, 8 with a late core: the host takes everything before or during the address. The transfer is taken
    whole or refused whole, and after an ACK exactly the full number of places is there again."""
    b = await bench(dut, hold=20, busy=True, short=True, places=4)
    r = [await empties(dut, b, 4, mark, d, x, 7 * i, 2)
         for i, x in enumerate((-600, -200, 0, 150, 300, 500, 700, 850, 1030, 1150))]
    end(b[3], b[2])
    cocotb.log.info(f"LATE EMPTIED {mark} {d}: (held, ACK, host done in the address) {r}")
    assert any(h and x for h, _, x in r), "fixture: never held in a transfer in which the host got done during the address"
    assert d > 90 or not all(a for _, a, _ in r), "fixture: never refused"


async def after_hold(dut, mark, ds, more, short=True):
    """The hold ran out at byte 32, the host took 16 units and is busy again. `more` bytes come, the core is held ds[0], ds[1],
    ds[2] clocks at `mark` in byte 1, 16 and 17 of them."""
    d = [(5 * i + 2) & 0xFF for i in range(32 + more)]
    c, hl, bm, t = await full_then_16(dut, d[:32], short)
    h0, r, sum_d = c.held, [], 0
    for i, v in enumerate(d[32:], 1):
        k = {1: 0, 16: 1, 17: 2}.get(i)
        x = Late(dut, t[0], place(mark), ds[k]) if k is not None else None
        r.append(await c.write_byte(v))
        if x:
            held = await x.done()
            sum_d += ds[k] if held else 0
            assert held or i == 17 and mark != "BYTE", "fixture: the core was not held"  # byte 17 is dropped: never stored
    await c.stop()
    msg = f"{mark} {ds} more {more}: {r}, SCL held {c.held - h0} clocks"
    cocotb.log.info(f"AFTER HOLD {msg}")
    assert r == [0] * min(more, 16) + [1] * (more - 16), msg    # 16 places
    assert c.held - h0 < sum_d + 2050, msg                      # no second hold
    assert await wr(c, [0xEE]) == [1, 1], "the host has not taken everything"
    hl.release()
    await tick(dut, 2500)
    assert await wr(c, [0x68, 0x69]) == [0] * 3
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == d[:48] + [0x68, 0x69] and not bm.bad, (msg, bm.bad[:4])
    assert sum(m["loss"] for m in hl.taken()) == (more > 16), msg


@cocotb.test(skip=rx.GL, timeout_time=4000, timeout_unit="sec")  # patches the program memory
@cocotb.parametrize(case=[(m, k, 20) for m in ("BYTE", "stored", "ack") for k in range(6)] +
                    [("BYTE", 1, 1), ("stored", 3, 1), ("ack", 5, 1), ("BYTE", 4, 16), ("stored", 0, 16), ("ack", 2, 16)])
async def test_cht_late_after_hold(dut, case):
    """docs/channels.md section 1, busy host, with a late core: no second hold, a byte with room is stored and ACKed, the first
    one without room is dropped and NACKed and never reaches the host."""
    mark, k, more = case
    await after_hold(dut, mark, [DELAYS[(k + j) % 6] for j in range(3)], more)


@cocotb.test(skip=rx.GL, timeout_time=4000, timeout_unit="sec")  # run time
@cocotb.parametrize(case=["ADDR", "write", "empty", "BYTE", "stored", "ack"])
async def test_cht_late_real_hold(dut, case):
    """Late core with the real numbers of the program: 32 places and the 1 ms hold."""
    if case in ("BYTE", "stored", "ack"):
        return await after_hold(dut, case, [1540, 330, 90], 20, short=False)
    b = await bench(dut, hold=20, busy=True)
    held, ack, inside = await empties(dut, b, 32, case, 330, 150, 1, 29)
    end(b[3], b[2])
    assert held and ack and inside, "fixture: held, and the host took everything during the address"
