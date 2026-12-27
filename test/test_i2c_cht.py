# SPDX-License-Identifier: Apache-2.0
"""I2C target on four channels: asm/examples/ch_i2c_target.asm (docs/channels.md section 8).

Bench: SDA uio2, SCL uio3, open drain with pull-ups and the rise time of the speed, SCL low and high at the
UM10204 minimum times, BusMon checks the bus times, chtb.HostLink takes the push link. Pads only, except
test_cht_host_back. At gate level some tests are left out for run time."""
import cocotb
import test_rx as rx
from chtb import HostLink, boot, chan, sig, tick
from test_hlink import listing
from test_i2ct import RisePads, BusMon, SPEED, Ctl

# clocks at 60 MHz: SCL low, SCL high, rise, at the UM10204 minimum times
SP = {"400k": (78, 36, 18, "Fm"), "100k": (282, 240, 60, "Sm")}
W, RD = 0xA0, 0xA1


class C(Ctl):
    """UM10204 set-up and hold times around a repeated START are full H (the base class uses H / 2)."""
    async def rstart(self):
        await self._wait(self.hold)
        self._set(sda=1)
        await self._wait(self.L - self.hold)
        await self._scl_up()
        await self._wait(self.H)
        self._set(sda=0)
        await self._wait(self.H)
        self._set(scl=0)


def prog(at=None, nops=0):
    """The listing. nops: the core is late by nops LDIs (2 clocks each) at the marker `at`."""
    s = listing("ch_i2c_target.asm")
    if at:
        m = f"    #@{at}\n"
        assert m in s
        s = s.replace(m, "    LDI R4, 0\n" * nops)
    return s


async def bench(dut, sp="400k", hold=None, busy=False, at=None, nops=0):
    L, H, tr, name = SP[sp]
    pads, mon = await boot(dut, prog(at, nops), {}, host_oe=0x40, host_val=0x40, od=rx.I2C_OD)
    pads.stop()
    pads = RisePads(dut, rx.I2C_OD, tr)
    pads.drive(host_oe=0x40, host_val=0x40)
    hl = HostLink(4)
    if busy:
        hl.busy()
    t = [mon, pads, cocotb.start_soon(hl.run(dut, pads, mon, pre=1))]
    bm = BusMon(dut, pads, SPEED[name])
    c = C(dut, pads, L, H, hold)
    c.buf = L + tr
    await tick(dut, 300)
    return c, hl, bm, t


def end(t, bm):
    bm.stop()
    for x in t:
        x.cancel() if hasattr(x, "cancel") else x.stop()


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


@cocotb.test()
@cocotb.parametrize(wake=["idle"] if rx.GL else ["idle", "before", "mid"])
async def test_cht_full(dut, wake):
    """I7. Host busy: 32 bytes ACKed, then NACK. Rule checked: ACKed bytes == bytes the host gets."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True)
    d = [(5 * i + 1) & 0xFF for i in range(38)]
    r = await wr(c, d)
    acked = [b for b, a in zip(d, r[1:]) if a == 0]
    cocotb.log.info(f"FULL: {len(acked)} bytes ACKed, pattern {''.join(map(str, r))}")
    assert r == [0] * 33 + [1] * 6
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
    await tick(dut, 1500)
    r3 = await wr(c, [0xE1, 0xE2])
    await tick(dut, 1500)
    end(t, bm)
    cocotb.log.info(f"FULL {wake}: second {r2}, third {r3}, host {len(host(hl))}, losses {sum(m['loss'] for m in hl.taken())}")
    assert r3 == [0, 0, 0]
    assert host(hl) == acked + [0xE1, 0xE2]
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(nops=list(range(4, 40, 6)) + list(range(40, 120, 10)))
async def test_cht_late_ack(dut, nops):
    """The core is late at every byte, 2 * nops clocks. Never an ACK after a NACK in one transfer; the host has every ACKed
    byte, and at most two NACKed bytes per transfer (stored, but the ACK was too late).
    Bit 8 of a unit is the ACK bit we sent for the byte before it: 1 marks that byte as NACKed."""
    c, hl, bm, t = await bench(dut, hold=20, at="BYTE", nops=nops)
    d = [[0x10 * k + i for i in range(6)] for k in (1, 2)]
    r = [await wr(c, x) for x in d]
    await tick(dut, 800)
    end(t, bm)
    h = [x for m in hl.taken() for x in HostLink.units(m, 9)]
    cocotb.log.info(f"LATE {nops}: acks {r}, host {[hex(x) for x in h]}")
    for x, a in zip(d, r):
        n = a.index(1) if 1 in a else len(a)
        assert a == [0] * n + [1] * (len(a) - n) and n >= 1, a
        g = [b for b in h if b >> 4 & 0xF == x[0] >> 4]
        # unit i = {the ACK bit sent for the byte before it, byte i}. a[i] is that ACK bit.
        assert g == [a[i] << 8 | x[i] for i in range(len(g))], (a, [hex(b) for b in g])
        assert n - 1 <= len(g) <= n + 1, (a, len(g))
    assert not bm.bad, bm.bad[:4]


@cocotb.test(skip=rx.GL)  # run time
@cocotb.parametrize(seed=list(range(12)))
async def test_cht_random(dut, seed):
    """Random traffic at 400 kHz: writes, reads, foreign frames, STOP or repeated START after any bit of a
    written byte or address, host busy at random times (odd seeds). Every ACKed byte reaches the host once and
    in order, no NACKed one does, bit 8 is the ACK bit sent before the byte."""
    import random
    g = random.Random(seed)
    c, hl, bm, t = await bench(dut, hold=g.choice([0, 20, None]))
    want, joined, first = [], False, c.L  # want: (unit, must arrive)

    async def host_busy():
        while True:
            await tick(dut, g.randrange(500, 9000))
            hl.busy()
            await tick(dut, g.randrange(500, 60000))
            hl.release()
    if seed & 1:
        t.append(cocotb.start_soon(host_busy()))
    for _ in range(14):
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
            assert a == (kind == "foreign"), f"{kind}: address ACK bit {a}"
            for _ in range(g.choice([0, 1, 3, 9, 36] if seed & 1 else [0, 1, 3, 9])):
                b = g.randrange(256)
                n = await c.write_byte(b)
                if n == 0:
                    want.append((a << 8 | b, True))
                assert kind == "write" or n, "ACK in a foreign transfer"
                a = n
            if g.randrange(2):
                b, cut = g.randrange(256), g.randrange(8)
                for i in range(cut):
                    await c.write_bit(b >> (7 - i) & 1)
        joined = g.randrange(3) == 0
        if cut == 7 and kind == "write":  # the event is in the 8th clock: a whole byte, no ACK slot, can arrive
            want.append((a << 8 | b & 0xFE | joined, False))
        if not joined:
            await c.stop()
    if joined:
        await c.stop()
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
@cocotb.parametrize(rw=[0, 1], nops=[0, 10, 18, 38, 50, 70, 90, 110])
async def test_cht_late_address(dut, rw, nops):
    """The core is late at the address. ACK or NACK, but SDA is free for the STOP after a NACK, no bus
    violation, and the next transfer works.
    KNOWN LIMIT, not tested here: 40 to 72 clocks late (nops 20 to 36) the ACK meets the SCL rise and the chip
    changes SDA too close to it or during it (docs/channels.md section 1). Clock hold will close this."""
    c, hl, bm, t = await bench(dut, hold=20, at="ADDR", nops=nops)
    await c.start()
    a = await c.write_byte(RD if rw else W)
    if a or not rw:
        await c.stop()
    else:
        await c.read_byte(False)
        await c.stop()
    await c._wait(60)
    cocotb.log.info(f"LATE ADDRESS rw {rw} nops {nops}: ack {a}")
    assert rx.bit(dut.uio_in.value, rx.SDA) == 1, "SDA held after the STOP"
    vd = [x for x in bm.bad if "t_VD" not in x[1]]  # a late ACK may miss t_VD;ACK
    assert not vd, vd[:3]
    assert nops or a == 0
    r = await wr(c, [0x66])
    assert r[0] == a and (a or r == [0, 0]), r
    await tick(dut, 500)
    end(t, bm)
    assert host(hl) == ([] if a else [0x66])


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
    Returns (restart clock of data in relative to the 9th SCL rise, ACK bits, problem or None)."""
    c, hl, bm, t = await bench(dut, hold=20, busy=True)
    c.L, c.H = 44, 36
    d = [(5 * i + 1) & 0xFF for i in range(33)]
    r = await wr(c, d)
    assert r == [0] * 33 + [1], r
    c.L = 78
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
    if r3 != [0, 0, 0] or u != want or r2[0] or bm.bad or sum(m["loss"] for m in hl.taken()) != 1:
        bad = f"acks {r2} {r3}, host tail {[hex(x) for x in u[32:]]}, bus {bm.bad[:1]}"
    return ev.get("restart", 10 ** 6) - ev["rise9"], r2, bad


@cocotb.test(skip=rx.GL)  # back_case reads RTL signals
@cocotb.parametrize(rels=[(300, 600, 632, 1100), (644, 647, 648, 650), (652, 654, 659, 661)])
async def test_cht_host_back(dut, rels):
    """A start that waits for an old loss must not start data in in the middle of a byte. The restart is swept
    over the 9th SCL rise, where the program checks that data in listens."""
    at = []
    for x in rels:
        t, acks, why = await back_case(dut, x)
        cocotb.log.info(f"BACK rel {x} at {t} acks {acks}")
        assert not why, (x, t, why)
        at.append(t)
    if rels[0] == 644:
        assert any(-6 <= x <= 0 for x in at), f"fixture: no restart just before the 9th rise {at}"
    if rels[0] == 652:
        assert any(0 < x < 12 for x in at) and at[-1] > 1000, f"fixture: no restart just after the 9th rise {at}"
