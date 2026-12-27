# SPDX-License-Identifier: Apache-2.0
"""I6-U2, U3: I2C target on ch0, controller writes and the register bank (spec .claude i6 R1..R24).

Bench: SDA uio2 (pin 10), SCL uio3 (pin 11), open drain with pull-ups, address 0x50, push link
R = 4, W = 256 (chtb.HostLink). Edge numbers as in chtb: row e = flops / pads after edge e; a bench
pin change seen first in row r was driven at e0 = r - 1. Expected edges come from the spec.
RTL only: the tests read engine flops (s, k, u, hs, pv, q, t, wcm)."""

import cocotb

import test_rx as rx
from chtb import HostLink, boot, chan, is_ch, set_uio, sig, tick, until_commit

GL = rx.GL
SDA_P, SCL_P = 10, 11
ADDR = 0x50
IDLE, ADR, WR, RD = 0, 1, 2, 3
PROBES = ("qfull", "s", "k", "u", "hs", "pv", "q", "t", "wcm", "sh", "qwr", "ls", "lp", "run", "fF", "lflag",
          "P", "bw", "br", "rif", "tr", "rreq", "twr", "push", "fw")


def src(e=0, nf=7, link=True, tail="", ge=False, wl=0, ld=0):
    """CFGA ch0 SDA/SCL/address, CFGB I2C mode (Rp[4] = 1, N field nf, E), CTL start (+ link on).
    ge: GE = 1, GPIN = uio4 (12), GPOL = 0 (act while uio4 = 0). R0 = 1 (ch0 mask) after it."""
    return f"""
    LDI  R1, 0xBA
    LDI  R2, {0x10 | 12 if ge else 0}
    LDI  R3, {ADDR}
    CFGA R1, R2, R3
    LDI  R2, 0
    LDI  R1, {0x10 | nf}
    LDI  R3, {e << 5 | ld << 3 | wl << 2}
    CFGB R1, R2, R3
    LDI  R0, 1
    LDI  R1, {0x41 if link else 0x01}
    LDI  R2, 0x08
    CTL  R0, R1, R2
""" + tail + "    HALT\n"


def wait_pin(p, lbl):
    return f"    LDI  R7, {p}\n{lbl}:\n    JL   R7, {lbl}\n"


class Ctl(rx.I2CController):
    """test_rx controller plus a bench fault: stuck = SDA held low by the bus."""
    stuck = False
    buf = 0  # extra bus free time after STOP (t_BUF; with a rise time SDA must be seen high first)

    async def stop(self):
        await super().stop()
        await self._wait(self.buf)

    def _set(self, sda=None, scl=None):
        if sda is not None:
            self.sda_rel = sda
        if scl is not None:
            self.scl_rel = scl
        s = 0 if self.stuck else self.sda_rel
        self.pads.drive(target=0xFF & ~(((1 - s) << rx.SDA) | ((1 - self.scl_rel) << rx.SCL)))


async def port_rule(dut):
    """R26a: txstore never has a write and a read in the same clock (A_MEN, A_WEN, A_REN all 1)."""
    from cocotb.triggers import ReadOnly, RisingEdge
    ts = rx.rtl(dut).chans.txstore
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        v = [ts.A_MEN.value, ts.A_WEN.value, ts.A_REN.value]
        assert not (all(x.is_resolvable for x in v) and all(int(x) for x in v)), "txstore A_WEN and A_REN both 1"


class RisePads(rx.Pads):
    """R16: open-drain lines with a rise time. A rising bus level is seen on uio_in only after it has
    been released for more than n clock edges (rise >= n clocks = ceil(t_r / T)). Falls are seen at once."""

    def __init__(self, dut, od, n):
        self.n, self.seen, self.cnt = n, od, {b: 0 for b in range(8) if od >> b & 1}
        super().__init__(dut, od)
        self.rtask = cocotb.start_soon(self._rise())

    def raw(self):
        """Bus level as the drivers set it (the start of a rise)."""
        return rx.Pads.bus(self)

    def bus(self):
        raw = self.raw()
        self.seen &= raw | ~self.od
        return raw & (self.seen | ~self.od)

    async def _rise(self):
        while True:
            await rx.clock_edge(self.dut)
            raw = self.raw()
            for b in self.cnt:
                self.cnt[b] = self.cnt[b] + 1 if raw >> b & 1 and not self.seen >> b & 1 else 0
                if self.cnt[b] > self.n:
                    self.seen |= 1 << b
            self.apply()

    def stop(self):
        self.task.cancel()
        self.rtask.cancel()


# I2C bus timing per speed (UM10204 table 10), in ns: rise time t_r (bench), t_SU;DAT, t_VD;DAT.
SPEED = {"Sm": dict(tr=1000, su=250, vd=3450, buf=4700), "Fm": dict(tr=300, su=100, vd=900, buf=1300)}
CLK_NS = 1000 / 60  # T at 60 MHz


class BusMon:
    """R16 bus monitor, one sample per clock (falling clk edge). SCL rise = the start of the rise
    (raw level); SDA level = the level seen after its rise time. Asserts at every SCL edge:
    - rise: SDA is not mid-rise, and SDA was stable >= t_SU;DAT before it.
    - chip SDA drive changes only while raw SCL is low (t_HD;DAT >= 0).
    - a chip SDA change in an SCL low: SDA at its new level <= t_VD;DAT after the fall.
    Records the worst values in clocks: su (min, all rises), su_chip (min, rises after a chip SDA change),
    vd (max), hd (min fall to chip SDA change)."""

    def __init__(self, dut, pads, sp):
        self.dut, self.pads = dut, pads
        self.su_min, self.vd_max = -(-sp["su"] // CLK_NS), sp["vd"] // CLK_NS  # clocks
        self.su = self.su_chip = self.hd = 10 ** 9
        self.vd, self.bad, self.rises = 0, [], 0
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        from cocotb.triggers import FallingEdge, ReadOnly
        d, c, prev = self.dut, 0, None
        f = last_sd = oe_c = vd_c = -1
        while True:
            await FallingEdge(d.clk)
            await ReadOnly()
            raw = self.pads.raw()
            rc, rd = raw >> rx.SCL & 1, raw >> rx.SDA & 1
            sd, co = int(d.uio_in.value) >> rx.SDA & 1, int(d.uio_oe.value) >> rx.SDA & 1
            if prev is not None:
                prc, psd, pco = prev
                if sd != psd:
                    last_sd = c
                if co != pco:
                    if rc:
                        self.bad.append((c, "chip SDA change while SCL high or rising"))
                    else:
                        if oe_c < f:
                            self.hd = min(self.hd, c - f)
                        oe_c = c
                # chip SDA valid: the bus first shows the chip's level (oe 1 -> 0, oe 0 -> released, 1)
                if oe_c > f and vd_c < oe_c and sd == 1 - co:
                    vd_c = c
                if rc and not prc:
                    self.rises += 1
                    su = c - last_sd
                    self.su = min(self.su, su)
                    if rd != sd or su < self.su_min:
                        self.bad.append((c, f"t_SU;DAT {su} clocks, SDA raw {rd} seen {sd}"))
                    if oe_c > f:  # released while another driver holds SDA low: the chip's part ends at oe_c
                        self.su_chip = min(self.su_chip, su)
                        vd = max(oe_c, vd_c) - f
                        self.vd = max(self.vd, vd)
                        if vd > self.vd_max:
                            self.bad.append((c, f"t_VD;DAT {vd} clocks"))
                if prc and not rc:
                    f = c
            prev = (rc, sd, co)
            c += 1

    def stop(self):
        self.task.cancel()

    def report(self):
        ns = lambda x: round(x * CLK_NS)  # noqa: E731
        return (f"SCL rises {self.rises}: min t_SU;DAT {self.su} clk ({ns(self.su)} ns, need {ns(self.su_min)}), "
                f"chip-driven bits {self.su_chip} clk ({ns(self.su_chip)} ns), "
                f"max t_VD;DAT {self.vd} clk ({ns(self.vd)} ns, limit {ns(self.vd_max)}), "
                f"min chip t_HD;DAT {self.hd} clk ({ns(self.hd)} ns)")


async def bench(dut, e=0, nf=7, link=True, tail="", busy=False, low=20, high=20, hold=None, ge=False, rise=0, wl=0, ld=0):
    h = chan(dut, 0)
    probes = {n: (lambda n: lambda: sig(h, n))(n) for n in PROBES}
    probes["lk_rd"] = lambda: int(dut.DUT.datapath.chans.lk_rd.value)
    probes["qc"] = lambda: int(dut.DUT.datapath.chans.qc.value) & 0x3F
    host = 1 << 6 if link else 0
    pads, mon = await boot(dut, src(e, nf, link, tail, ge, wl, ld), probes, host_oe=host, host_val=host, od=rx.I2C_OD)
    if rise:  # R16: swap in the rise-time pads after the load (the bus is idle, both lines high)
        pads.stop()
        pads = RisePads(dut, rx.I2C_OD, rise)
        pads.drive(host_oe=host, host_val=host)
    hl, tasks = None, [mon, pads, cocotb.start_soon(port_rule(dut))]
    if link:
        hl = HostLink(4)
        if busy:
            hl.busy()
        tasks.append(cocotb.start_soon(hl.run(dut, pads, mon, pre=1)))
    await until_commit(dut, mon, is_ch(3), settle=4)
    return pads, mon, hl, tasks, Ctl(dut, pads, low, high, hold)


def done(tasks):
    for x in tasks:
        x.cancel() if hasattr(x, "cancel") else x.stop()


def got(hl):
    return [b for m in hl.taken() if m["ch"] == 0 for b in m["bytes"]]


def no_loss(hl):
    bad = [(m["status"], m.get("loss")) for m in hl.msgs if m["status"] != "taken" or m["loss"]]
    assert not bad, f"messages not taken or with a loss: {bad}"


async def write(ctl, addr, data, stop=True, rw=0):
    await ctl._wait(30)
    await ctl.start()
    a = await ctl.write_byte((addr << 1) | rw)
    acks = [await ctl.write_byte(b) for b in data]
    if stop:
        await ctl.stop()
    return a, acks


def pin(mon, r, p):
    return (mon.rows[r]["uin"] >> (p - 8)) & 1


def scl_edges(mon, after=0):
    """(rises, falls) of the SCL bus as pin edges e0 (bench drive: seen in row e0 + 1)."""
    ri, fa = [], []
    for r in range(max(after, 1), len(mon.rows)):
        a, b = pin(mon, r - 1, SCL_P), pin(mon, r, SCL_P)
        if a != b:  # a rise made by the chip's SCL release is at the pad edge r itself
            (ri if b else fa).append(r if b and mon.oe(r - 1, SCL_P) and not mon.oe(r, SCL_P) else r - 1)
    return ri, fa


def commits(mon):
    """(row, byte, F) of each write commit strobe (R20a)."""
    return [(r, x["sh"] & 0xFF, x["sh"] >> 8 & 1) for r, x in enumerate(mon.rows) if x["wcm"]]


def updates(mon):
    """Update edges U: u 1 -> 0 with the hold kept (events clear hs at the same edge), not a timeout."""
    r = mon.rows
    return [e for e in range(1, len(r)) if r[e - 1]["u"] and not r[e]["u"] and r[e]["hs"]
            and not (r[e - 1]["s"] == WR and r[e - 1]["k"] == 8 and r[e - 1]["pv"])]


def release(mon, u):
    return next(e for e in range(u, len(mon.rows)) if not mon.rows[e]["hs"])


def oe_rows(mon, p, val=1, after=0):
    """Rows where pad p oe changes to val."""
    return [e for e in range(max(after, 1), len(mon.rows)) if mon.oe(e, p) == val and mon.oe(e - 1, p) != val]


# ------------------------------------------------------------------------------ register bank helpers (U3)
WORDS = [(0x1C35 + 0x2F47 * i) & 0xFFFF for i in range(32)]


def fill_src(words):
    """PUSH each 16-bit word to ch0 (fill mode, R20c: entry i = registers 2i, 2i + 1)."""
    return "".join(f"    LDI  R4, {w & 0xFF}\n    PUSH 0, R4, 0, 0\n    LDI  R4, {w >> 8}\n    PUSH 0, R4, 1, 1\n"
                   for w in words)


async def halted(dut, mon):
    await until_commit(dut, mon, lambda w: w == 0x4000, timeout=4000)


def mem(dut, i):
    return int(rx.rtl(dut).chans.txstore.mem[i].value)


class Bank:
    """Spec model (R19, R20a, b): register r = entry r >> 1, byte r & 1; P wraps at 64."""

    def __init__(self, words):
        self.r = [b for w in words for b in (w & 0xFF, w >> 8)] + [None] * (64 - 2 * len(words))
        self.p = 0

    def write(self, data):
        """One write transaction: pointer byte, then data bytes, all committed."""
        self.p = data[0] & 0x3F
        for b in data[1:]:
            self.r[self.p] = b
            self.p = (self.p + 1) & 0x3F

    def read(self, n):
        v = []
        for _ in range(n):
            v.append(self.r[self.p])
            self.p = (self.p + 1) & 0x3F
        return v

    def entry(self, i):
        return self.r[2 * i] | self.r[2 * i + 1] << 8


async def read(ctl, n, ptr=None):
    """[START A0 ptr Sr] A1, n bytes (the last NACKed), STOP. Returns (ACK bits, bytes)."""
    await ctl._wait(30)
    await ctl.start()
    acks = []
    if ptr is not None:
        acks += [await ctl.write_byte(ADDR << 1), await ctl.write_byte(ptr)]
        await ctl.rstart()
    acks.append(await ctl.write_byte(ADDR << 1 | 1))
    v = [await ctl.read_byte(ack=i < n - 1) for i in range(n)]
    await ctl.stop()
    return acks, v


def bank_writes(mon, after=0):
    """Rows (clocks) where ch0's bank write uses the txstore port (bw and no PUSH fill)."""
    return [e for e in range(after, len(mon.rows)) if mon.rows[e]["bw"] and not mon.rows[e]["fw"]]


# ------------------------------------------------------------------------------ I1, I2
async def basic(dut, e, lead, low=20):
    pads, mon, hl, tasks, ctl = await bench(dut, e=e, low=low)
    rule = rx.SdaRule(dut)
    n0 = mon.e
    a, acks = await write(ctl, ADDR, [0x5A, 0xC3])
    await tick(dut, 400)
    assert (a, acks) == (0, [0, 0]), f"ACK bits address {a} data {acks}"
    assert got(hl) == [0x5A, 0xC3], f"host bytes {[hex(b) for b in got(hl)]}"
    no_loss(hl)
    # R5/R22/R29: the hold is visible when the controller's low < 2^E + 8 (2^E + 22 at our ACK and read bits, section 1); E = 4 here
    assert e or ctl.stretched == 0, f"SCL stretched {ctl.stretched} clocks"
    cocotb.log.info(f"E = {e}: SCL stretched {ctl.stretched} clocks in total")
    ri, fa = scl_edges(mon, n0)
    acko = oe_rows(mon, SDA_P, 1, n0)
    # falls[0] = START fall; falls[9b + j] = fall after rise j of byte b; rises[9b + j - 1] = rise j.
    want = [fa[9 * b + 8] + lead for b in range(3)]
    assert acko == want, f"SDA oe rows {acko}, want fall 8 + {lead} = {want}"
    xs = [r for r in range(n0 + 1, len(mon.rows)) if mon.rows[r]["pv"] and not mon.rows[r - 1]["pv"]]
    assert xs == [ri[9 * b + 7] + 3 for b in (1, 2)], f"X rows {xs}, want rise 8 + 3 {[ri[9 * b + 7] + 3 for b in (1, 2)]}"
    assert [(b, f) for _, b, f in commits(mon)] == [(0x5A, 1), (0xC3, 0)], f"commits {commits(mon)}"
    cm = [r for r, _, _ in commits(mon)]
    assert cm == [ri[9 * b + 8] + 2 for b in (1, 2)], f"commit rows {cm}, want rise 9 clock {[ri[9 * b + 8] + 2 for b in (1, 2)]}"
    done(tasks + [rule])
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(skip=GL)
async def test_i1_write(dut):
    """I1: A0 5A C3 STOP, SCL low 24 (> 2^E + 22, the SCL release at our ACK, R29), high 20, E = 0: all ACKed, host
    5A C3, X = e0(rise 8) + 3, SDA oe at e0(fall 8) + 5, no visible stretch, F = 1 on the first byte,
    commits at the 9th rises."""
    await basic(dut, 0, 5, low=24)


@cocotb.test(skip=GL)
async def test_i2_write_e4(dut):
    """I2: as I1 with E = 4 and SCL 20/20 (the hold is visible): SDA oe at e0(fall 8) + 4 + 2^E = + 20, no SDA change while SCL high."""
    await basic(dut, 4, 20)


# ------------------------------------------------------------------------------ I16 (R16)
async def i16_run(dut, sp, low, high, hold):
    """E = 4, rise time and bus monitor of speed sp. Write pointer 0x0B + 3 data bytes, then
    A0 0A Sr A1 and read 5 registers (the last NACKed). The bus monitor runs through both."""
    t = SPEED[sp]
    pads, mon, hl, tasks, ctl = await bench(dut, e=4, tail=fill_src(WORDS[:8]), low=low, high=high, hold=hold,
                                            rise=int(-(-t["tr"] // CLK_NS)))
    await halted(dut, mon)
    ctl.buf = int(-(-t["buf"] // CLK_NS))
    bm = BusMon(dut, pads, t)
    bank = Bank(WORDS[:8])
    data = [0x0B, 0x5A, 0xC3, 0x96]
    w = await write(ctl, ADDR, data)
    acks, v = await read(ctl, 5, ptr=0x0A)
    await tick(dut, 400)
    bank.write(data)
    bank.write([0x0A])
    cocotb.log.info(f"I16 {sp}: {bm.report()}")
    done(tasks + [bm])
    assert w == (0, [0] * 4) and acks == [0, 0, 0], f"ACK bits write {w} read {acks}"
    assert v == bank.read(5), f"read {[hex(x) for x in v]}"
    assert got(hl) == data + [0x0A], f"host bytes {[hex(b) for b in got(hl)]}"
    no_loss(hl)
    assert bm.rises > 100, f"monitor saw {bm.rises} SCL rises"
    assert bm.bad == [], f"I16 {sp} bus timing ({bm.report()}): {bm.bad[:8]}"


@cocotb.test(skip=GL)
async def test_i16_sm_100k(dut):
    """I16 (R16) Sm 100 kHz, E = 4, t_r 1000 ns (60 clocks): SCL low 290, high 250 clocks (period
    >= 600 clocks with the rise), controller data 60 clocks after its fall. Write + read pass and every
    SCL edge meets t_SU;DAT 250 ns, t_HD;DAT >= 0, t_VD;DAT 3.45 us."""
    await i16_run(dut, "Sm", 290, 250, 60)


@cocotb.test(skip=GL)
async def test_i16_fm_400k(dut):
    """I16 (R16) Fm 400 kHz, E = 4, t_r 300 ns (18 clocks): SCL low 80 (>= 1.3 us), high 52 clocks
    (period 150 clocks with the rise), controller data 20 clocks after its fall. Write + read pass and
    every SCL edge meets t_SU;DAT 100 ns, t_HD;DAT >= 0, t_VD;DAT 0.9 us."""
    await i16_run(dut, "Fm", 80, 52, 20)


async def short_low_read(dut, sp, low, high):
    """Reviewer probes (R22, R28): E = 4, rise time of sp, controller SCL low shorter than the chip's
    SDA update + rise, data at its fall (hold 0): it relies on the SCL hold. A1 + 4 bytes from P = 0
    (35 1C 7C 4B; the last bit is 1, so the NACK needs no rise). Every SDA edge after the address is
    chip-driven: the R22 match rule must hold SCL until SDA is up at the pins. BusMon clean."""
    t = SPEED[sp]
    pads, mon, hl, tasks, ctl = await bench(dut, e=4, tail=fill_src(WORDS[:8]), low=low, high=high, hold=0,
                                            rise=int(-(-t["tr"] // CLK_NS)))
    await halted(dut, mon)
    ctl.buf = int(-(-t["buf"] // CLK_NS))
    bm = BusMon(dut, pads, t)
    await ctl._wait(30)
    await ctl.start()
    a = await ctl.write_byte(ADDR << 1 | 1)
    v = [await ctl.read_byte(ack=i < 3) for i in range(4)]
    await ctl.stop()
    await tick(dut, 200)
    done(tasks + [bm])
    cocotb.log.info(f"{sp} low {low}: SCL held {ctl.stretched} clocks, {bm.report()}")
    assert a == 0 and v == [0x35, 0x1C, 0x7C, 0x4B], f"ack {a} read {[hex(x) for x in v]}"
    assert ctl.stretched > 0, "fixture: the controller low did not need the hold"
    assert bm.bad == [], f"{bm.report()} {bm.bad[:4]}"


@cocotb.test(skip=GL)
async def test_probe_fm_short_low_read(dut):
    """400 kHz, t_r 300 ns (18 clocks), controller SCL low 26, high 52, hold 0."""
    await short_low_read(dut, "Fm", 26, 52)


@cocotb.test(skip=GL)
async def test_probe_sm_slow_rise_stretch(dut):
    """100 kHz, t_r 1000 ns (60 clocks), controller SCL low 78, high 250, hold 0: the SDA rise of a
    read 1-bit (20 + 60 clocks + sync + 15 matches) fits in the R28 cap of 128 clocks after U, and
    the 15 matches (R29) give t_SU;DAT >= 250 ns."""
    await short_low_read(dut, "Sm", 78, 250)


# ------------------------------------------------------------------------------ I3, address only, I4
@cocotb.test(skip=GL)
async def test_i3_wrong_address(dut):
    """I3: addresses 0x51, 0x10, 0x00 with data A0 12 CD: NACK, SDA never driven, nothing stored or sent."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    n0 = mon.e
    for addr in (0x51, 0x10, 0x00):
        a, acks = await write(ctl, addr, [0xA0, 0x12, 0xCD])
        assert (a, acks) == (1, [1, 1, 1]), f"address {addr:#x}: ACK bits {a} {acks}"
    await tick(dut, 300)
    assert not oe_rows(mon, SDA_P, 1, n0), "chip drove SDA"
    assert not any(r["pv"] for r in mon.rows[n0:]) and got(hl) == [] and not commits(mon), "stored or sent"
    assert ctl.stretched == 0, f"SCL held {ctl.stretched} clocks"
    done(tasks)


@cocotb.test(skip=GL)
async def test_address_only_write(dut):
    """R20a, N5: A0 STOP and A0 Sr A0 STOP: address ACKed, no unit, no commit, nothing sent, P and
    the bank unchanged (P = 0x15 from a write before, no bank write)."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    p0 = await write(ctl, ADDR, [0x15])
    assert p0 == (0, [0]) and mon.rows[-1]["P"] == 0x15, f"fixture: pointer write {p0} P {mon.rows[-1]['P']}"
    n0 = mon.e
    a, _ = await write(ctl, ADDR, [])
    assert a == 0, "address not ACKed"
    a, _ = await write(ctl, ADDR, [], stop=False)
    await ctl.rstart()
    b = await ctl.write_byte(ADDR << 1)
    await ctl.stop()
    await tick(dut, 300)
    assert (a, b) == (0, 0), f"ACKs {a} {b}"
    assert not any(r["pv"] for r in mon.rows[n0:]) and got(hl) == [0x15] and len(commits(mon)) == 1, \
        "address-only write sent or committed data"
    assert mon.rows[-1]["s"] == IDLE
    assert mon.rows[-1]["P"] == 0x15 and not any(r["bw"] for r in mon.rows[n0:]), "N5: P or bank changed"
    done(tasks)


@cocotb.test(skip=GL)
async def test_i4_first_flag(dut):
    """I4 (R8): N field 8: A0 01 02 Sr A0 03 STOP -> units 0x101, 0x002, 0x103."""
    pads, mon, hl, tasks, ctl = await bench(dut, nf=8)
    a, acks = await write(ctl, ADDR, [0x01, 0x02], stop=False)
    await ctl.rstart()
    b = await ctl.write_byte(ADDR << 1)
    c = await ctl.write_byte(0x03)
    await ctl.stop()
    await tick(dut, 400)
    assert (a, acks, b, c) == (0, [0, 0], 0, 0), "ACK bits"
    u = [x for m in hl.taken() for x in HostLink.units(m, 9)]
    assert u == [0x101, 0x002, 0x103], f"units {[hex(x) for x in u]}"
    no_loss(hl)
    done(tasks)


# ------------------------------------------------------------------------------ I8 (R1)
def held33(mon):
    """Row where the hold of byte 33's ACK slot starts (hs <- 1 in WR,8 with pv = 1)."""
    return next(e for e in range(1, len(mon.rows)) if mon.rows[e]["hs"] and not mon.rows[e - 1]["hs"]
                and mon.rows[e]["s"] == WR and mon.rows[e]["k"] == 8 and mon.rows[e]["pv"])


DATA40 = [(0x3B + 29 * i) & 0xFF for i in range(40)]


@cocotb.test(skip=GL)
async def test_i8a_host_acks_in_time(dut):
    """I8 (a): 40 bytes, host busy until byte 33 is held 300 clocks: all ACKed, 40 delivered, loss 0."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True)

    async def host():
        while not any(r["hs"] and r["pv"] and r["s"] == WR and r["k"] == 8 for r in mon.rows[-1:]):
            await tick(dut)
        await tick(dut, 300)
        hl.release()
    hw = cocotb.start_soon(host())
    a, acks = await write(ctl, ADDR, DATA40)
    await tick(dut, 1500)
    assert (a, acks) == (0, [0] * 40), f"ACK bits {acks}"
    assert got(hl) == DATA40, f"host {len(got(hl))} bytes"
    no_loss(hl)
    h = held33(mon)
    assert 300 < ctl.stretched < 4096, f"stretch {ctl.stretched}"
    assert mon.rows[h]["qc"] == 32, "fixture: store not full at the hold"
    done(tasks + [hw])


@cocotb.test(skip=GL)
async def test_i8b_timeout_nack(dut):
    """I8 (b): host busy: bytes 1..32 ACKed, byte 33 NACKed at hold + 4096 (s <- IDLE, SDA never
    driven), SCL hold ends 4 clocks later (R22), byte 33 not stored, 1..32 delivered, no L."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True)
    a, acks = await write(ctl, ADDR, DATA40[:33])
    assert (a, acks) == (0, [0] * 32 + [1]), f"ACK bits {acks}"
    h = held33(mon)
    r = mon.rows
    _, fa = scl_edges(mon)
    f8 = max(x for x in fa if x < h)
    assert h == f8 + 4, f"hold row {h}, want e0(fall 8) + 4 = {f8 + 4}"
    to = h + 4096
    assert (r[to - 1]["s"], r[to - 1]["pv"], r[to]["s"], r[to]["pv"], r[to]["q"]) == (WR, 1, IDLE, 0, 1), \
        f"timeout edge {to}: {r[to - 1]} -> {r[to]}"
    assert (r[to + 3]["hs"], r[to + 4]["hs"]) == (1, 0), f"hs release, want edge {to + 4}"
    assert (mon.oe(to + 4, SCL_P), mon.oe(to + 5, SCL_P)) == (1, 0), f"SCL pad release, want row {to + 5}"
    assert not oe_rows(mon, SDA_P, 1, f8), "SDA driven for byte 33"
    hl.release()
    await tick(dut, 1500)
    assert got(hl) == DATA40[:32], f"host {len(got(hl))} bytes"
    no_loss(hl)
    assert len(commits(mon)) == 32 and not any(x["lflag"] for x in mon.rows), "commits / L"
    # R20a, N2: pointer 0x3B + 31 data bytes committed; byte 33 (timeout NACK) not written
    assert len(bank_writes(mon)) == 31 and mon.rows[-1]["P"] == (0x3B + 31) & 0x3F, \
        f"bank writes {len(bank_writes(mon))} P {mon.rows[-1]['P']:#x}"
    done(tasks)


async def i8c_run(dut, rel):
    """Host busy; byte 33 held; host lowers its busy level (no 6.4 hold rule) at row hold + rel."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True)

    async def host():
        while not any(r["hs"] and r["pv"] and r["s"] == WR and r["k"] == 8 for r in mon.rows[-1:]):
            await tick(dut)
        h0 = mon.e
        await tick(dut, rel - 1)
        assert mon.e == h0 + rel - 1
        hl.release(rule=False)
    hw = cocotb.start_soon(host())
    res = await write(ctl, ADDR, DATA40[:33])
    await tick(dut, 1500)
    h = held33(mon)
    w = [e + 1 for e in range(h, len(mon.rows)) if mon.rows[e]["qwr"]]
    done(tasks + [hw])
    return h, w, res, got(hl), commits(mon), mon, hl


@cocotb.test(skip=GL)
async def test_i8c_timeout_same_edge(dut):
    """I8 (c), R5: the store write W lands at the timeout edge (hold + 4096): the write wins, U = W + 1,
    byte 33 ACKed and delivered once. One clock later: timeout wins, NACK, byte 33 not stored."""
    rel, seen = 3000, []
    for _ in range(4):  # the host-to-W delay is fixed in this bench: find it, then align
        h, w, res, g, cm, mon, hl = await i8c_run(dut, rel)
        seen.append((rel, w[0] - h if w else None))
        if not w:
            break
        if w[0] == h + 4096:
            break
        rel += h + 4096 - w[0]
    assert w and w[0] == h + 4096, f"fixture: could not align W to the timeout edge {seen}"
    r = mon.rows
    assert res == (0, [0] * 33), f"ACK bits {res}"
    assert (r[w[0]]["s"], r[w[0] + 1]["q"], r[w[0] + 1]["u"]) == (WR, 0, 0), f"U at W + 1 = {w[0] + 1}"
    assert g == DATA40[:33] and len(cm) == 33, f"host {len(g)} bytes, commits {len(cm)}"
    no_loss(hl)
    h, w2, res, g, cm, mon, hl = await i8c_run(dut, rel + 1)
    assert res == (0, [0] * 32 + [1]), f"one clock late: ACK bits {res[1][-2:]}"
    assert g == DATA40[:32] and len(cm) == 32, f"one clock late: host {len(g)} bytes"
    no_loss(hl)
    cocotb.log.info(f"I8c measured (release offset, W - hold): {seen}")


# ------------------------------------------------------------------------------ I9, I15, R18
@cocotb.test(skip=GL)
async def test_i9_start_stop_mid_byte(dut):
    """I9: START at k = 3 of a WR byte: partial dropped (no loss), the next address is decoded.
    STOP at k = 4: IDLE at e0(SDA rise) + 5 (R18a). The next write works."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    a, acks = await write(ctl, ADDR, [0x11], stop=False)
    for b in (1, 0, 1):
        await ctl.write_bit(b)
    assert mon.rows[-1]["k"] == 3 and mon.rows[-1]["s"] == WR, "fixture: not at k = 3"
    await ctl.rstart()
    b1 = await ctl.write_byte(ADDR << 1)
    b2 = await ctl.write_byte(0x22)
    for b in (0, 1, 1, 0):
        await ctl.write_bit(b)
    n = mon.e
    await ctl.stop()
    await tick(dut, 10)
    sr = next(r - 1 for r in range(n + 1, len(mon.rows)) if pin(mon, r, SDA_P) and not pin(mon, r - 1, SDA_P))
    assert (mon.rows[sr + 4]["s"], mon.rows[sr + 5]["s"]) == (WR, IDLE), f"STOP: s at {sr + 4}, {sr + 5}"
    c = await write(ctl, ADDR, [0x33])
    await tick(dut, 400)
    assert (a, acks, b1, b2, c) == (0, [0], 0, 0, (0, [0])), "ACK bits"
    assert got(hl) == [0x11, 0x22, 0x33], f"host {got(hl)}"
    no_loss(hl)
    done(tasks)


@cocotb.test(skip=GL)
async def test_i15_sda_with_scl_fall(dut):
    """I15 (RTL only): the controller changes SDA in the clock of the SCL fall, SCL 11/11:
    no false START/STOP (one ADR entry, IDLE only at the STOP), data delivered."""
    pads, mon, hl, tasks, ctl = await bench(dut, low=11, high=11, hold=0)
    n0 = mon.e
    res = await write(ctl, ADDR, [0x5A, 0xC3, 0xA5])
    await tick(dut, 400)
    assert res == (0, [0, 0, 0]), f"ACK bits {res}"
    ss = [mon.rows[e]["s"] for e in mon.changes(lambda e: mon.rows[e]["s"], n0)]
    assert ss == [ADR, WR, IDLE], f"s sequence {ss}"
    assert got(hl) == [0x5A, 0xC3, 0xA5]
    done(tasks)


@cocotb.test(skip=GL)
async def test_r18a_sync_skew(dut):
    """R18a: SDA changes at the pins 1 clock before SCL falls (as a 1-clock sync skew does), so in the
    synced copy SDA changes while SCL is still seen high. START/STOP use SDA delayed 2 and 3 clocks:
    no false START/STOP, all ACKed, data delivered."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    L = H = 20
    data = [0x5A, 0xA5, 0x0F]
    bits = [x for byte in [ADDR << 1] + data for x in [(byte >> i) & 1 for i in range(7, -1, -1)] + [1]]
    n0 = mon.e
    await ctl._wait(30)
    await ctl.start()
    acks = []
    ctl._set(sda=bits[0])
    for i, b in enumerate(bits):
        await ctl._wait(L)
        await ctl._scl_up()
        await ctl._wait(H // 2)
        if i % 9 == 8:
            acks.append(ctl.sda())
        await ctl._wait(H - H // 2 - 1)
        if i + 1 < len(bits):
            ctl._set(sda=bits[i + 1])  # 1 clock before the fall
        await ctl._wait(1)
        ctl._set(scl=0)
    ctl._set(sda=0)
    await ctl._wait(L)
    await ctl._scl_up()
    await ctl._wait(H)
    ctl._set(sda=1)
    await tick(dut, 400)
    ss = [mon.rows[e]["s"] for e in mon.changes(lambda e: mon.rows[e]["s"], n0)]
    assert ss == [ADR, WR, IDLE], f"s sequence {ss} (false START/STOP)"
    assert acks == [0] * 4, f"ACK bits {acks}"
    assert got(hl) == data, f"host {got(hl)}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_r18b_start_before_rise9(dut):
    """R18b: store full, byte 33 in pv; a repeated START while SCL is high after its 8th rise:
    byte 33 dropped (no loss, no L, no commit), the next address and byte are ACKed and delivered."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True)
    data = DATA40[:32]
    a, acks = await write(ctl, ADDR, data, stop=False)
    for b in (1, 0, 1, 1, 0, 0, 1):
        await ctl.write_bit(b)
    await ctl._wait(ctl.hold)
    ctl._set(sda=1)                    # bit 8 = 1
    await ctl._wait(ctl.L - ctl.hold)
    await ctl._scl_up()
    await ctl._wait(ctl.H // 2)
    assert mon.rows[-1]["pv"] == 1 and mon.rows[-1]["k"] == 8, "fixture: byte 33 not in pv"
    n = mon.e
    ctl._set(sda=0)                    # START while SCL high
    await ctl._wait(ctl.H - ctl.H // 2)
    ctl._set(scl=0)
    assert (mon.rows[n + 5]["pv"], mon.rows[n + 5]["s"], mon.rows[n + 4]["pv"]) == (0, ADR, 1), \
        "pv dropped and s = ADR at e0(SDA fall) + 5"

    async def host():
        await tick(dut, 200)
        hl.release()
    hw = cocotb.start_soon(host())
    b1 = await ctl.write_byte(ADDR << 1)
    b2 = await ctl.write_byte(0x77)
    await ctl.stop()
    await tick(dut, 1500)
    assert (a, acks, b1, b2) == (0, [0] * 32, 0, 0), "ACK bits"
    assert got(hl) == data + [0x77], f"host {len(got(hl))} bytes, last {got(hl)[-2:]}"
    no_loss(hl)
    assert [b for _, b, _ in commits(mon)] == data + [0x77], "commits"
    done(tasks + [hw])


# ------------------------------------------------------------------------------ I11, I12, I19, R21
@cocotb.test(skip=GL)
async def test_i11_ctl_stop_in_hold(dut):
    """I11 (R18b): CTL stop during a store-full hold: hs <- 0 at Q, SCL pad released at Q + 1,
    no ACK, pv dropped at Q (Q = commit + 1); the host later gets bytes 1..32 only, no loss."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=wait_pin(12, "w1") + "    LDI  R5, 2\n    CTL  R0, R5\n")

    async def trig():
        while not any(r["hs"] and r["pv"] and r["s"] == WR and r["k"] == 8 for r in mon.rows[-1:]):
            await tick(dut)
        await tick(dut, 100)
        set_uio(pads, 12, 1)
    tw = cocotb.start_soon(trig())
    a, acks = await write(ctl, ADDR, DATA40[:33])
    c = mon.commits(is_ch(3))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    r = mon.rows
    assert (r[c - 1]["hs"], r[c - 1]["pv"], r[c]["hs"], r[c]["pv"], r[c]["s"]) == (1, 1, 0, 0, IDLE), f"C = {c}"
    assert (mon.oe(c, SCL_P), mon.oe(c + 1, SCL_P)) == (1, 0), f"SCL pad release, want row {c + 1}"
    assert (a, acks) == (0, [0] * 32 + [1]), "byte 33 must not be ACKed"
    hl.release()
    await tick(dut, 1500)
    assert got(hl) == DATA40[:32]
    no_loss(hl)
    done(tasks + [tw])


@cocotb.test(skip=GL)
async def test_i12_cfgb_drops_units(dut):
    """I12 (3.5, Store, R13): CFGB on ch0 with 3 unsent units: count-0 loss-1 message, ls = 1, the
    address is NACKed (also after CTL start while ls = 1); after the host ACK (GE = 0 rq rule) the
    next write is ACKed and delivered."""
    tail = (wait_pin(12, "w1") + "    LDI  R1, 0x17\n    LDI  R2, 0\n    LDI  R3, 0\n    CFGB R1, R2, R3\n"
            + wait_pin(13, "w2") + "    LDI  R5, 1\n    CTL  R0, R5\n")
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=tail)
    a = await write(ctl, ADDR, [0x61, 0x62, 0x63])
    set_uio(pads, 12, 1)
    await tick(dut, 60)
    cf = mon.commits(is_ch(1))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert (mon.rows[cf]["ls"], mon.rows[cf]["lp"], mon.rows[cf]["qc"]) == (1, 1, 0), "CFGB: ls, lp, count"
    b = await write(ctl, ADDR, [0x64])
    set_uio(pads, 13, 1)
    await tick(dut, 60)
    st = mon.commits(is_ch(3))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert mon.rows[st]["run"] == 1 and mon.rows[st]["ls"] == 1, "CTL start: run, ls"
    c = await write(ctl, ADDR, [0x65])
    hl.release()
    for _ in range(3000):
        await tick(dut)
        if not mon.rows[-1]["ls"]:
            break
    d = await write(ctl, ADDR, [0x6B])
    await tick(dut, 600)
    assert a == (0, [0, 0, 0]) and b[0] == 1 and c[0] == 1 and d == (0, [0]), f"ACKs {a} {b} {c} {d}"
    ms = [(m["count"], m["loss"], list(m["bytes"])) for m in hl.taken()]
    assert ms == [(0, 1, []), (1, 0, [0x6B])], f"messages {ms}"
    assert not oe_rows(mon, SDA_P, 1, cf) or oe_rows(mon, SDA_P, 1, cf)[0] > st, "SDA driven while ls = 1"
    done(tasks)


@cocotb.test(skip=GL)
async def test_i19_reset_in_hold(dut):
    """I19 (R10): reset while ch0 drives SDA (ACK) and holds SCL: both pads oe = 0 at once (async)."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    w = cocotb.start_soon(write(ctl, ADDR, [0x12]))
    for _ in range(3000):
        await tick(dut)
        oe = int(dut.uio_oe.value)
        if oe >> rx.SDA & 1 and oe >> rx.SCL & 1:
            break
    else:
        raise AssertionError("fixture: SDA and SCL never driven together")
    dut.rst_n.value = 0
    await tick(dut)
    oe = int(dut.uio_oe.value)
    assert oe >> rx.SDA & 1 == 0 and oe >> rx.SCL & 1 == 0, f"oe {oe:#x} after reset"
    assert sig(chan(dut, 0), "i2c") == 0 and sig(chan(dut, 0), "hs") == 0
    dut.rst_n.value = 1
    done(tasks + [w])


@cocotb.test(skip=GL)
async def test_r21_link_off(dut):
    """R21: link off: 40-byte write all ACKed, no store write (pv never 1, count 0), 40 commits. SCL low
    24 (our ACK releases SCL at fall + 23, R29): no stretch."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, low=24)
    n0 = mon.e
    res = await write(ctl, ADDR, DATA40)
    await tick(dut, 50)
    assert res == (0, [0] * 40), f"ACK bits {res}"
    assert not any(r["pv"] or r["qc"] or r["qwr"] for r in mon.rows[n0:]), "store written with the link off"
    assert [b for _, b, _ in commits(mon)] == DATA40, "commits"
    assert ctl.stretched == 0
    done(tasks)


# ------------------------------------------------------------------------------ R22 release
@cocotb.test(skip=GL)
async def test_r22_release(dut):
    """R22: updates where ch0 does not drive SDA (controller bits incl. 0 bits, controller ACK at
    RD,8, NACK) release SCL at U + 4. Our ACK (q = 0) and RD bits release after 15 matches (R29): U + 18
    when SDA changes, U + 15 when it is already at q (T6).
    SDA stuck low during RD 1-bits: release at U + 128 (cap, R28)."""
    pads, mon, hl, tasks, ctl = await bench(dut, low=90, high=20, tail=fill_src([0xFFFF, 0xFFA5]))
    await halted(dut, mon)
    n0 = mon.e
    res = await write(ctl, ADDR, [0x00, 0x80])             # many controller 0 bits; P <- 0, reg 0 <- 0x80
    a = await write(ctl, ADDR, [], stop=False, rw=1)
    rd = [await ctl.read_byte(ack=True), await ctl.read_byte(ack=False)]  # regs 1, 2
    await ctl.stop()
    await tick(dut, 50)
    assert res == (0, [0, 0]) and a[0] == 0 and rd == [0xFF, 0xA5], f"{res} {a} {rd}"
    meas = {}
    for u in updates(mon):
        if u <= n0:
            continue
        p, x = mon.rows[u - 1], mon.rows[u]
        own = x["q"] == 0 or (x["s"] == RD and x["k"] < 8)
        d = release(mon, u) - u
        meas.setdefault((p["s"], p["k"], x["q"]), set()).add(d)
        if not own:
            assert d == 4, f"U {u} s,k {p['s']},{p['k']} q {x['q']}: release U + {d}, want U + 4"
        else:
            # T6: SDA pad changes at U + 1 (1e), seen at S = e0 + 2 = U + 3, 15 matching samples -> U + 18;
            # SDA already at q: the 15 matches start at once -> U + 15
            want = 15 if pin(mon, u, SDA_P) == x["q"] else 18
            assert d == want, f"U {u} s,k {p['s']},{p['k']} q {x['q']}: matched release U + {d}, want U + {want}"
    assert (RD, 8, 1) in meas and (WR, 3, 1) in meas, f"fixture: cases {meas}"
    rdq = {(k[2], d) for k, ds in meas.items() if k[0] == RD and k[1] < 8 for d in ds}
    assert rdq == {(0, 15), (0, 18), (1, 15), (1, 18)}, f"fixture: RD bit cases (q, U + d) {rdq}"
    cocotb.log.info(f"R22 release (s, k, q) -> U + d: {meas}")
    # stuck-low SDA during RD 1-bits (register 3 = 0xFF, ch0 releases SDA): cap
    n1 = mon.e
    await write(ctl, ADDR, [], stop=False, rw=1)
    ctl.stuck = True
    ctl._set()
    vb = 0
    for _ in range(8):
        vb = vb << 1 | await ctl.read_bit()
    ctl.stuck = False
    await ctl.write_bit(1)
    await ctl.stop()
    await tick(dut, 50)
    caps = [(release(mon, u) - u) for u in updates(mon) if u > n1 and mon.rows[u]["s"] == RD and mon.rows[u]["k"] < 8]
    assert vb == 0 and len(caps) == 8 and set(caps) == {128}, f"stuck SDA: bits {vb:#x}, releases {caps}"
    done(tasks)




@cocotb.test(skip=GL)
async def test_probe_r29_match_in_a_row(dut):
    """R29: 15 matching SDA samples IN A ROW. A 2-clock low pulse on SDA 8 clocks after U of an RD 1-bit
    restarts the count: release >= U + 8 + 2 + 15. A count that is not reset releases near U + 18."""
    pads, mon, hl, tasks, ctl = await bench(dut, low=90, high=20, tail=fill_src([0xFFFF]))
    await halted(dut, mon)
    n0 = mon.e
    hit = []

    async def glitch():
        while True:
            await tick(dut)
            r = mon.rows
            if (len(r) > 1 and r[-2]["u"] and not r[-1]["u"] and r[-1]["hs"] and r[-1]["s"] == RD
                    and r[-1]["k"] < 8 and r[-1]["q"] == 1):
                hit.append(len(r) - 1)
                await tick(dut, 8)
                ctl.stuck = True
                ctl._set()
                await tick(dut, 2)
                ctl.stuck = False
                ctl._set()
    g = cocotb.start_soon(glitch())
    acks, v = await read(ctl, 1, ptr=0)
    g.cancel()
    await tick(dut, 50)
    ds = [release(mon, u) - u for u in updates(mon)
          if u > n0 and mon.rows[u]["s"] == RD and mon.rows[u]["k"] < 8 and mon.rows[u]["q"] == 1]
    cocotb.log.info(f"releases {ds} hits {hit}")
    assert ds and all(d >= 25 for d in ds), f"releases U + {ds}, want >= U + 25 (count restarts after the pulse)"
    done(tasks)


# ------------------------------------------------------------------------------ review round 1 (R23)
@cocotb.test(skip=GL)
async def test_r23a_sda_before_rise(dut):
    """R23a: the controller changes SDA 1 clock before each SCL rise (1 -> 0 and 0 -> 1 data bits):
    no false START/STOP (s sequence ADR, WR, IDLE), all ACKed, data delivered."""
    pads, mon, hl, tasks, ctl = await bench(dut, hold=19)
    n0 = mon.e
    data = [0x5A, 0xA5, 0x0F]
    res = await write(ctl, ADDR, data)
    await tick(dut, 400)
    ss = [mon.rows[e]["s"] for e in mon.changes(lambda e: mon.rows[e]["s"], n0)]
    assert ss == [ADR, WR, IDLE], f"s sequence {ss} (false START/STOP)"
    assert res == (0, [0, 0, 0]) and got(hl) == data, f"{res} host {got(hl)}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_r23b_spike_after_fall8(dut):
    """R23b: read, after the 8th fall of a data byte an SCL spike 2 clocks later with SDA high
    (a controller NACK): RD,8 rise with u = 1 -> s IDLE, u cleared, hs = 0 within 64 clocks.
    E = 4 so that U (fall + 19) is after the spike. Register 0 = 0xA7: bit 0 = 1, SDA released."""
    pads, mon, hl, tasks, ctl = await bench(dut, e=4, tail=fill_src([0x00A7]))
    await halted(dut, mon)
    a = await write(ctl, ADDR, [], stop=False, rw=1)
    for _ in range(8):
        await ctl.read_bit()
    await ctl._wait(1)
    ctl._set(sda=1, scl=1)
    await ctl._wait(2)
    ctl._set(scl=0)
    n = mon.e
    await tick(dut, 64)
    r = mon.rows
    assert a[0] == 0, "fixture: read address not ACKed"
    assert any(r[e]["u"] and r[e]["s"] == RD for e in range(n - 4, n + 4)), "fixture: spike not while u = 1"
    assert (r[-1]["s"], r[-1]["u"], r[-1]["hs"]) == (IDLE, 0, 0), f"after the spike: {r[-1]}"
    assert mon.oe(mon.e, SCL_P) == 0, "SCL still held"
    await ctl.stop()
    c = await write(ctl, ADDR, [0x44])
    await tick(dut, 300)
    assert c == (0, [0]) and got(hl) == [0x44]
    done(tasks)


async def f3_run(dut, rel_rel, ev=None, rel_ev=None):
    """Store full, byte 33 in pv, SCL kept high after its 8th rise. Host lowers busy at h0 + rel_rel
    (h0 = first row with byte 33 in pv); event ev ('start': SDA falls, 'ctl': CTL stop trigger)
    at h0 + rel_ev. Returns h0, grant rows, event rows, mon, hl, ack bits."""
    tail = wait_pin(12, "w1") + "    LDI  R5, 2\n    CTL  R0, R5\n"
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=tail)
    a, acks = await write(ctl, ADDR, DATA40[:32], stop=False)
    for b in (1, 0, 1, 1, 0, 0, 1):
        await ctl.write_bit(b)
    await ctl._wait(ctl.hold)
    ctl._set(sda=1)
    await ctl._wait(ctl.L - ctl.hold)
    await ctl._scl_up()
    while not mon.rows[-1]["pv"]:
        await tick(dut)
    h0 = mon.e
    end = h0 + max(rel_rel, rel_ev or 0) + 40
    while mon.e < end:
        if mon.e == h0 + rel_rel - 1:
            hl.release(rule=False)
        if ev == "start" and mon.e == h0 + rel_ev:
            ctl._set(sda=0)
        if ev == "ctl" and mon.e == h0 + rel_ev:
            set_uio(pads, 12, 1)
        await tick(dut)
    ctl._set(scl=0)
    if ev == "start":
        b = [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x77)]
    else:
        b = [await ctl.read_bit()]
    await ctl.stop()
    await tick(dut, 800)
    g = [e for e in range(h0, len(mon.rows)) if mon.rows[e]["qwr"]]
    done(tasks)
    return h0, g, mon, hl, (a, acks, b)


@cocotb.test(skip=GL)
async def test_r23c_grant_masked_on_drop(dut):
    """R23c: the store grant for byte 33 falls in the clock of a START that drops pv: the byte is not
    written and the host never gets it. R23d: the same with a CTL stop (not masked, timing): the byte is
    written and reaches the host, not committed, pv cleared, no ACK. Alignment found by measurement."""
    h0, g, mon, hl, _ = await f3_run(dut, 50)
    d = g[0] - h0 - 50                                  # host-lowers-to-grant-clock delay
    # START: SDA pin falls at e0 -> sst clock row e0 + 4 (s changes at e0 + 5)
    h0, g, mon, hl, res = await f3_run(dut, 50, "start", 50 + d - 4)
    r, x = mon.rows, h0 + 50 + d
    # run 1 (same bench up to the event) granted in clock x; here the START is in clock x
    assert (r[x]["pv"], r[x]["qfull"], r[x]["lk_rd"], r[x + 1]["s"], r[x + 1]["pv"]) == (1, 0, 0, ADR, 0), \
        f"fixture: grant clock {x} not the START clock: {r[x]} {r[x + 1]}"
    assert not any(r[e]["qwr"] for e in range(h0, x + 2)), "byte 33 written in the START clock"
    assert got(hl) == DATA40[:32] + [0x77] and res[2] == [0, 0], f"START case: host {got(hl)[-3:]} acks {res[2]}"
    no_loss(hl)
    # CTL stop: measure trigger -> channel edge Q, then align the clock before Q (Q - 1) to the room clock
    h0, g, mon, hl, _ = await f3_run(dut, 400, "ctl", 50)
    lc = mon.commits(is_ch(3))[-1] + 1 - (h0 + 50)  # channel edge Q = commit + 1 (CH stage)
    rel, rr = 50 + d + 1 - lc, 50
    for _ in range(4):  # the JL poll quantizes the commit to 2 clocks: move the host release instead
        h0, g, mon, hl, res = await f3_run(dut, rr, "ctl", rel)
        r, c = mon.rows, mon.commits(is_ch(3))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
        if c - 1 == h0 + rr + d:
            break
        rr += (c - 1) - (h0 + rr + d)
        rel = max(rel, rr + 1)
    assert c - 1 == h0 + rr + d and r[c - 1]["pv"] and not r[c - 1]["qfull"] and not r[c - 1]["lk_rd"], \
        f"fixture: CTL clock {c - 1} not the grant clock {h0 + rr + d}"
    assert [e for e in range(h0, c + 1) if r[e]["qwr"]] == [c - 1] and not r[c]["pv"], "R23d: byte 33 not written in the CTL clock"
    assert got(hl) == DATA40[:32] + [0xB3] and res[2] == [1], f"CTL case: host {len(got(hl))} acks {res[2]}"
    assert len(commits(mon)) == 32, "R23d: byte 33 committed"
    no_loss(hl)


@cocotb.test(skip=GL)
async def test_probe_ge_gate_mid_byte(dut):
    """Reviewer probe. Event 1 (act = 0): the gate closes at k = 3 of data byte 2: s IDLE, byte 2 not
    ACKed, not stored, SDA/SCL never driven while gated; after the gate opens + STOP the next write works."""
    pads, mon, hl, tasks, ctl = await bench(dut, ge=True)
    set_uio(pads, 12, 0)
    a, acks = await write(ctl, ADDR, [0x11], stop=False)
    for b in (0, 0, 1):
        await ctl.write_bit(b)
    g0 = mon.e
    set_uio(pads, 12, 1)                 # gate closes
    for b in (0, 0, 0, 1, 0):
        await ctl.write_bit(b)
    nack = await ctl.read_bit()
    g1 = mon.e
    set_uio(pads, 12, 0)                 # gate opens
    await tick(dut, 10)
    await ctl.stop()
    c = await write(ctl, ADDR, [0x33])
    await tick(dut, 400)
    r = mon.rows
    assert all(r[e]["s"] == IDLE for e in range(g0 + 6, g1)), "s not IDLE while gated"
    assert not any(r[e]["hs"] or mon.oe(e, SDA_P) or mon.oe(e, SCL_P) for e in range(g0 + 6, g1)), "pads driven while gated"
    assert (a, acks, nack, c) == (0, [0], 1, (0, [0])), f"ACKs {a} {acks} gated byte {nack} next {c}"
    assert got(hl) == [0x11, 0x33], f"host {got(hl)}"
    no_loss(hl)
    done(tasks)


@cocotb.test(skip=GL)
async def test_probe_timeout_e7(dut):
    """Reviewer probe. R5 timeout with E = 7: NACK at the edge ending the clock with t = 2^E - 1 + 4096,
    i.e. edge h + 127 + 4096 (h = first hs row of byte 33)."""
    pads, mon, hl, tasks, ctl = await bench(dut, e=7, busy=True)
    a, acks = await write(ctl, ADDR, DATA40[:33])
    assert (a, acks) == (0, [0] * 32 + [1]), f"ACK bits {acks}"
    h = held33(mon)
    r = mon.rows
    to = h + 127 + 4096
    first = next(e for e in range(h, len(r)) if r[e]["s"] == IDLE)
    assert (r[to - 1]["s"], r[to - 1]["pv"], r[to]["s"], r[to]["pv"]) == (WR, 1, IDLE, 0), \
        f"timeout edge want {to} = h + 4223, got IDLE at h + {first - h}"
    hl.release()
    await tick(dut, 1500)
    assert got(hl) == DATA40[:32]
    done(tasks)


@cocotb.test(skip=GL)
async def test_t2_after_ctl_stop(dut):
    """T2: ch0 stopped by CTL stop: A0 and data are NACKed, SDA and SCL never driven."""
    pads, mon, hl, tasks, ctl = await bench(dut, tail="    LDI  R5, 2\n    CTL  R0, R5\n")
    await until_commit(dut, mon, is_ch(3), n=2)
    n0 = mon.e
    assert mon.rows[n0]["run"] == 0, "fixture: ch0 running"
    res = await write(ctl, ADDR, [0x12])
    await tick(dut, 100)
    assert res == (1, [1]), f"ACK bits {res}"
    assert not any(mon.oe(e, SDA_P) or mon.oe(e, SCL_P) for e in range(n0, mon.e)), "pad driven"
    assert got(hl) == []
    done(tasks)


@cocotb.test(skip=GL)
async def test_t3_start_stop_mid_address(dut):
    """T3: a repeated START at k = 4 and a STOP at k = 3 of an address byte: dropped, no ACK drive in
    them; the next addresses are decoded and the writes delivered."""
    pads, mon, hl, tasks, ctl = await bench(dut)
    await ctl._wait(30)
    await ctl.start()
    for b in (1, 0, 1, 0):
        await ctl.write_bit(b)
    assert (mon.rows[-1]["s"], mon.rows[-1]["k"]) == (ADR, 4), "fixture: not at ADR, k = 4"
    await ctl.rstart()
    a1 = await ctl.write_byte(ADDR << 1)
    b1 = await ctl.write_byte(0x21)
    await ctl.rstart()
    for b in (1, 0, 1):
        await ctl.write_bit(b)
    n = mon.e
    await ctl.stop()
    await tick(dut, 10)
    assert mon.rows[-1]["s"] == IDLE, "STOP mid address: not IDLE"
    assert not any(mon.oe(e, SDA_P) for e in range(n, mon.e)), "SDA driven after the partial address"
    c = await write(ctl, ADDR, [0x22])
    await tick(dut, 400)
    assert (a1, b1, c) == (0, 0, (0, [0])), "ACK bits"
    assert got(hl) == [0x21, 0x22], f"host {got(hl)}"
    no_loss(hl)
    done(tasks)


@cocotb.test(skip=GL)
async def test_t4_ge_gate_restart(dut):
    """T4 (3.4, Store): GE = 1. CFGB drops 3 unsent units: ls = 1. After CTL start and the host ACK
    of the loss message, the address is still NACKed while the gate stays active (GE = 1 uses the gate
    rule, not the rq rule); a gate close + open restarts, then the write is ACKed and delivered."""
    tail = (wait_pin(13, "w1") + "    LDI  R1, 0x17\n    LDI  R2, 0\n    LDI  R3, 0\n    CFGB R1, R2, R3\n"
            + "    LDI  R6, 2\nw2:\n    JL   R7, x2\n    LDI  R6, 2\n    DJNZ R6, w2\nx2:\n"
            + "    LDI  R5, 1\n    CTL  R0, R5\n")
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=tail, ge=True)
    set_uio(pads, 12, 0)
    a = await write(ctl, ADDR, [0x61, 0x62, 0x63])
    set_uio(pads, 13, 1)
    await tick(dut, 60)
    cf = mon.commits(is_ch(1))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert (mon.rows[cf]["ls"], mon.rows[cf]["lp"]) == (1, 1), "CFGB: ls, lp"
    set_uio(pads, 13, 0)
    await tick(dut, 60)
    st = mon.commits(is_ch(3))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert mon.rows[st]["run"] == 1, "fixture: CTL start"
    hl.release()
    for _ in range(3000):
        await tick(dut)
        if not mon.rows[-1]["lp"]:
            break
    await tick(dut, 20)
    b = await write(ctl, ADDR, [0x64])
    assert mon.rows[-1]["ls"] == 1 and b[0] == 1, "restarted without a gate edge (rq rule used)"
    set_uio(pads, 12, 1)
    await tick(dut, 10)
    set_uio(pads, 12, 0)
    await tick(dut, 10)
    assert mon.rows[-1]["ls"] == 0, "gate close + open did not restart"
    c = await write(ctl, ADDR, [0x6B])
    await tick(dut, 600)
    assert a == (0, [0, 0, 0]) and c == (0, [0]), f"ACKs {a} {c}"
    ms = [(m["count"], m["loss"], list(m["bytes"])) for m in hl.taken()]
    assert ms == [(0, 1, []), (1, 0, [0x6B])], f"messages {ms}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_t5_ch1_on_scl_pad(dut):
    """T5 (R10, pad priority): ch1 TX push-pull on ch0's CPIN pad (uio3) while ch0 is in I2C mode:
    the pad shows only ch0 (out 0, oe = hs one edge later); the write works, no high drive."""
    import chtb
    tail = chtb.cfg_src(1, SCL_P, b=8, nm1=7, mode=0, dir=1, il=1) + "".join(
        f"    LDI  R4, {v}\n    PUSH 1, R4, 0, 1\n" for v in (0x00, 0x55, 0x0F)) + chtb.ctl_src(2, chtb.START)
    pads, mon, hl, tasks, ctl = await bench(dut, tail=tail)
    await until_commit(dut, mon, is_ch(3), n=2)
    h1 = chan(dut, 1)
    assert sig(h1, "own") == 1 and sig(h1, "dpin") == SCL_P, "fixture: ch1 does not own uio3"
    n0 = mon.e
    res = await write(ctl, ADDR, [0x5A, 0xC3])
    await tick(dut, 200)
    assert res == (0, [0, 0]) and got(hl) == [0x5A, 0xC3], f"{res} host {got(hl)}"
    bad = [e for e in range(n0 + 1, mon.e) if mon.oe(e, SCL_P) != mon.rows[e - 1]["hs"]
           or (mon.oe(e, SCL_P) and mon.pad(e, SCL_P))]
    assert not bad, f"SCL pad not ch0's hold at rows {bad[:5]}"
    assert any(mon.rows[e]["hs"] for e in range(n0, mon.e)), "fixture: no hold"
    done(tasks)


@cocotb.test(skip=GL)
async def test_t6_link_off_while_waiting(dut):
    """T6 (R23f): link on at X of byte 33 (store full, pv = 1); the program turns the link off while
    the byte waits: still held, NACK at hold + 4096, byte not stored."""
    tail = wait_pin(12, "w1") + "    LDI  R5, 0x40\n    LDI  R6, 0\n    CTL  R0, R5, R6\n"
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=tail)

    async def trig():
        while not any(r["hs"] and r["pv"] and r["s"] == WR and r["k"] == 8 for r in mon.rows[-1:]):
            await tick(dut)
        await tick(dut, 50)
        set_uio(pads, 12, 1)
    tw = cocotb.start_soon(trig())
    a, acks = await write(ctl, ADDR, DATA40[:33])
    h = held33(mon)
    r = mon.rows
    lo = mon.commits(is_ch(3))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert h < lo < h + 4096 and sig(dut.DUT.datapath.chans.hlink, "en") == 0, "fixture: link not turned off in the hold"
    to = h + 4096
    assert (r[to - 1]["s"], r[to - 1]["pv"], r[to]["s"], r[to]["pv"]) == (WR, 1, IDLE, 0), f"timeout edge {to}"
    assert (a, acks) == (0, [0] * 32 + [1]), "byte 33 must be NACKed"
    assert not any(x["qwr"] for x in r[h:]), "byte 33 written"
    done(tasks + [tw])


# ------------------------------------------------------------------------------ U3: register bank (R19, R20, R21)
@cocotb.test(skip=GL)
async def test_b1_byte_write_keeps_other_byte(dut):
    """B1 (R20d, e): PUSH 0xBBAA to entry 2, the controller writes 0x11 to register 5, a read of
    registers 4, 5 returns AA, 11; entry 2 = 0x11AA (bit mask keeps the low byte). Reads are not sent."""
    words = [0x1234, 0x5678, 0xBBAA]
    pads, mon, hl, tasks, ctl = await bench(dut, tail=fill_src(words))
    await halted(dut, mon)
    w = await write(ctl, ADDR, [0x05, 0x11])
    acks, v = await read(ctl, 2, ptr=0x04)
    await tick(dut, 400)
    assert w == (0, [0, 0]) and acks == [0, 0, 0] and v == [0xAA, 0x11], f"{w} {acks} {[hex(x) for x in v]}"
    assert [mem(dut, i) for i in range(3)] == [0x1234, 0x5678, 0x11AA], f"entries {[hex(mem(dut, i)) for i in range(3)]}"
    assert mon.rows[-1]["P"] == 6, f"P {mon.rows[-1]['P']}"
    assert got(hl) == [0x05, 0x11, 0x04], f"host {got(hl)}"
    no_loss(hl)
    done(tasks)


@cocotb.test(skip=GL)
async def test_i5p_combined_read(dut):
    """I5' (R20b): N field 8. A0 11 Sr A1, 4 bytes, NACK, STOP: registers 11..14, P = 0x15, the host
    gets only the pointer unit 0x111, no L, no SCL stretch seen (E = 0, SCL low 24 > 2^E + 22 for
    the edges ch0 drives, R29; high 20), SDA changes only while SCL is low."""
    pads, mon, hl, tasks, ctl = await bench(dut, nf=8, tail=fill_src(WORDS), low=24)
    await halted(dut, mon)
    rule = rx.SdaRule(dut)
    bank = Bank(WORDS)
    acks, v = await read(ctl, 4, ptr=0x11)
    await tick(dut, 400)
    bank.write([0x11])
    assert acks == [0, 0, 0] and v == bank.read(4), f"{acks} {[hex(x) for x in v]}"
    assert mon.rows[-1]["P"] == bank.p == 0x15, f"P {mon.rows[-1]['P']:#x}"
    u = [x for m in hl.taken() for x in HostLink.units(m, 9)]
    assert u == [0x111], f"host units {[hex(x) for x in u]}"
    no_loss(hl)
    assert ctl.stretched == 0 and not any(r["lflag"] for r in mon.rows), f"stretched {ctl.stretched}"
    done(tasks + [rule])
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(skip=GL)
async def test_i6p_write_then_read_back(dut):
    """I6' (R20a, d): register 7 (high byte of entry 3) <- C3, register 0x0A (low byte of entry 5) <- 3C;
    a read of 6 registers from 6 returns the new values, every other byte unchanged (all 32 entries)."""
    pads, mon, hl, tasks, ctl = await bench(dut, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    w1 = await write(ctl, ADDR, [0x07, 0xC3])
    w2 = await write(ctl, ADDR, [0x0A, 0x3C])
    acks, v = await read(ctl, 6, ptr=0x06)
    await tick(dut, 400)
    bank.write([0x07, 0xC3])
    bank.write([0x0A, 0x3C])
    bank.write([0x06])
    assert (w1, w2, acks) == ((0, [0, 0]), (0, [0, 0]), [0, 0, 0]), f"ACK bits {w1} {w2} {acks}"
    assert v == bank.read(6), f"read {[hex(x) for x in v]}"
    assert mem(dut, 3) == 0xC300 | WORDS[3] & 0xFF and mem(dut, 5) == WORDS[5] & 0xFF00 | 0x3C, "byte masks"
    bad = [i for i in range(32) if mem(dut, i) != bank.entry(i)]
    assert not bad, f"entries changed {bad}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_i7p_wrap_and_pointer_bits(dut):
    """I7' (R19, R20h): pointer 0xFE (bits 7:6 ignored -> 0x3E), data 71 72 73 -> registers 3E, 3F, 00,
    P = 01. A read from pointer 0xBE returns 71 72 73, P = 01 after the NACK."""
    pads, mon, hl, tasks, ctl = await bench(dut, tail=fill_src(WORDS))
    await halted(dut, mon)
    w = await write(ctl, ADDR, [0xFE, 0x71, 0x72, 0x73])
    await tick(dut, 20)
    p1 = mon.rows[-1]["P"]
    acks, v = await read(ctl, 3, ptr=0xBE)
    await tick(dut, 20)
    assert w == (0, [0] * 4) and acks == [0, 0, 0] and v == [0x71, 0x72, 0x73], f"{w} {acks} {[hex(x) for x in v]}"
    assert (p1, mon.rows[-1]["P"]) == (1, 1), f"P after write {p1}, after read {mon.rows[-1]['P']}"
    assert (mem(dut, 31), mem(dut, 0)) == (0x7271, WORDS[0] & 0xFF00 | 0x73), "entries 31, 0"
    done(tasks)


@cocotb.test(skip=GL)
async def test_b3_read_wrap(dut):
    """B3 (R20b): read 3 from 0x3E: registers 3E, 3F, 00; P = 01 after the NACK."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=fill_src(WORDS))
    await halted(dut, mon)
    acks, v = await read(ctl, 3, ptr=0x3E)
    await tick(dut, 20)
    want = [WORDS[31] & 0xFF, WORDS[31] >> 8, WORDS[0] & 0xFF]
    assert acks == [0, 0, 0] and v == want, f"{acks} {[hex(x) for x in v]} want {[hex(x) for x in want]}"
    assert mon.rows[-1]["P"] == 1, f"P {mon.rows[-1]['P']}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_r21_bank_link_off(dut):
    """R21: link off: pointer 3B + 6 data bytes go to the bank (no store write), read back over the wrap."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    data = [0x3B, 0xE1, 0x2D, 0x96, 0x4B, 0xF0, 0x0F]
    w = await write(ctl, ADDR, data)
    acks, v = await read(ctl, 6, ptr=0x3B)
    await tick(dut, 20)
    bank.write(data)
    assert w == (0, [0] * 7) and acks == [0, 0, 0] and v == data[1:], f"{w} {acks} {[hex(x) for x in v]}"
    assert not any(r["pv"] or r["qwr"] for r in mon.rows), "store written with the link off"
    bad = [i for i in range(32) if mem(dut, i) != bank.entry(i)]
    assert not bad and mon.rows[-1]["P"] == 1, f"entries {bad} P {mon.rows[-1]['P']}"
    done(tasks)


CFGA_I2C = f"    LDI  R1, 0xBA\n    LDI  R2, 0\n    LDI  R3, {ADDR}\n    CFGA R1, R2, R3\n"
CFGB_I2C = "    LDI  R1, 0x17\n    LDI  R2, 0\n    LDI  R3, 0\n    CFGB R1, R2, R3\n"
CTL_GO = "    LDI  R5, 1\n    CTL  R0, R5\n"


@cocotb.test(skip=GL)
async def test_n1_pointer_reset_and_keep(dut):
    """N1 (R20g): P kept across START, STOP, NACK and CTL stop + start; P <- 0 at CFGA, CFGB of ch0
    and at reset. Bank not cleared by CFGA / CFGB. T5 (R20c): PUSH, CFGA, PUSH: the 2nd PUSH goes to
    entry 0 (fill <- 0); the same with CFGB."""
    X1, Y1, X2, Y2 = 0x7E42, 0x6B19, 0x3DC8, 0x52F7
    tail = (fill_src(WORDS[:8]) + wait_pin(12, "w1") + "    LDI  R5, 2\n    CTL  R0, R5\n" + CTL_GO
            + wait_pin(13, "w2") + fill_src([X1]) + CFGA_I2C + fill_src([Y1]) + CTL_GO
            + wait_pin(14, "w3") + fill_src([X2]) + CFGB_I2C + fill_src([Y2]) + CTL_GO)
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=tail)
    await until_commit(dut, mon, is_ch(2), n=16)
    bank = Bank(WORDS[:8])
    P = lambda: mon.rows[-1]["P"]  # noqa: E731
    w = await write(ctl, ADDR, [0x03])
    assert w == (0, [0]) and P() == 3, f"pointer write {w} P {P()}"
    _, v = await read(ctl, 1)                                # START, NACK, STOP: P = last loaded + 1
    bank.write([0x03])
    assert v == bank.read(1) and P() == 4, f"read {v} P {P()}"
    set_uio(pads, 12, 1)
    c = [e + 1 for e in await until_commit(dut, mon, is_ch(3), n=3)]  # channel edge Q = commit + 1 (CH stage)
    assert [mon.rows[e]["P"] for e in c[1:]] == [4, 4] and mon.rows[c[1]]["run"] == 0, "CTL stop / start changed P"
    _, v = await read(ctl, 1)
    assert v == bank.read(1) and P() == 5, f"read after CTL {v} P {P()}"
    set_uio(pads, 13, 1)
    a = (await until_commit(dut, mon, is_ch(0), n=2))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert (mon.rows[a - 1]["P"], mon.rows[a]["P"]) == (5, 0), "CFGA: P <- 0"
    await until_commit(dut, mon, is_ch(3), n=4)
    assert (mon.rows[a - 1]["tr"], mon.rows[a]["tr"]) == (9, 0) and mon.rows[-1]["tr"] == 1, "CFGA: fill <- 0"
    _, v = await read(ctl, 1)
    bank.p = 0
    bank.r[0], bank.r[1] = Y1 & 0xFF, Y1 >> 8
    assert v == bank.read(1) and P() == 1, f"read after CFGA {v} P {P()}"
    w = await write(ctl, ADDR, [0x09])
    set_uio(pads, 14, 1)
    b = (await until_commit(dut, mon, is_ch(1), n=2))[-1] + 1  # channel edge Q = commit + 1 (CH stage)
    assert (mon.rows[b - 1]["P"], mon.rows[b]["P"]) == (9, 0), "CFGB: P <- 0"
    await until_commit(dut, mon, is_ch(3), n=5)
    assert (mon.rows[b - 1]["tr"], mon.rows[b]["tr"]) == (2, 0) and mon.rows[-1]["tr"] == 1, "CFGB: fill <- 0"
    w2 = await write(ctl, ADDR, [0x0B])
    assert (w, w2) == ((0, [0]), (0, [0])) and P() == 0x0B, f"{w} {w2} P {P()}"
    want = [Y2, X2] + WORDS[2:8] + [X1]
    got_ = [mem(dut, i) for i in range(9)]
    assert got_ == want, f"entries {[hex(x) for x in got_]}, want {[hex(x) for x in want]}"
    dut.rst_n.value = 0
    await tick(dut)
    assert sig(chan(dut, 0), "P") == 0, "reset: P"
    dut.rst_n.value = 1
    done(tasks)


@cocotb.test(skip=GL)
async def test_n2_no_commit_no_bank_change(dut):
    """N2 (R20a, R18b, R1): link on, host busy. Pointer 05 + 31 data bytes fill the store (32 units).
    Data byte 32 is dropped by a START after its 8th rise (R18b); then a new write's pointer byte 0x30
    waits for room and is NACKed at the timeout. Bank = pointer 05 + 31 bytes only, P = 0x24."""
    pads, mon, hl, tasks, ctl = await bench(dut, busy=True, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    data = DATA40[:32]
    a, acks = await write(ctl, ADDR, [0x05] + data[:31], stop=False)
    for b in (1, 0, 1, 1, 0, 0, 1):
        await ctl.write_bit(b)
    await ctl._wait(ctl.hold)
    ctl._set(sda=1)
    await ctl._wait(ctl.L - ctl.hold)
    await ctl._scl_up()
    await ctl._wait(ctl.H // 2)
    assert mon.rows[-1]["pv"] == 1 and mon.rows[-1]["k"] == 8, "fixture: byte in pv"
    ctl._set(sda=0)                    # START while SCL high: the byte is dropped
    await ctl._wait(ctl.H - ctl.H // 2)
    ctl._set(scl=0)
    b1 = await ctl.write_byte(ADDR << 1)
    b2 = await ctl.write_byte(0x30)    # pointer byte: store full, timeout NACK
    await ctl.stop()
    await tick(dut, 50)
    bank.write([0x05] + data[:31])
    assert (a, acks, b1, b2) == (0, [0] * 32, 0, 1), f"ACK bits {acks} {b1} {b2}"
    assert mon.rows[-1]["P"] == bank.p == 0x24, f"P {mon.rows[-1]['P']:#x}"
    bad = [i for i in range(32) if mem(dut, i) != bank.entry(i)]
    assert not bad, f"entries {bad}"
    assert len(commits(mon)) == 32 and len(bank_writes(mon)) == 31, "commits / bank writes"
    done(tasks)


PUSH_CHAIN = "    PUSH 0, R4, 0, 1\n" * 12


async def trigger(dut, mon, pads, pin, cond):
    while not cond(mon.rows[-1]):
        await tick(dut)
    set_uio(pads, pin, 1)


async def n3_run(dut, d):
    """Fill 8 words; 12 PUSHes (0x006D, entries 8..19) start at the ACK of data byte 0x77 (register 5),
    12 more (0x005E, entries 20..31) at the RD,8 update of the 1st read byte. d: extra controller delay
    (CH ops commit every 2 clocks: d moves the bank ops against the PUSH clocks)."""
    tail = (fill_src(WORDS[:8]) + "    LDI  R4, 0x6D\n" + wait_pin(12, "w1") + PUSH_CHAIN
            + "    LDI  R4, 0x5E\n" + wait_pin(13, "w2") + PUSH_CHAIN)
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=tail)
    mon.probes["g0"] = lambda: sig(chan(dut, 0), "rgnt")
    await until_commit(dut, mon, is_ch(2), n=16)
    await ctl._wait(d)
    t1 = cocotb.start_soon(trigger(dut, mon, pads, 12, lambda r: r["s"] == WR and r["k"] == 8 and r["q"] == 0
                                   and (r["sh"] & 0xFF) == 0x77))
    w = await write(ctl, ADDR, [0x05, 0x77])
    t2 = cocotb.start_soon(trigger(dut, mon, pads, 13, lambda r: r["s"] == RD and r["k"] == 8 and r["hs"] and r["q"]))
    acks, v = await read(ctl, 2, ptr=0x05)
    await tick(dut, 100)
    r = mon.rows
    words = WORDS[:8] + [0x006D] * 12 + [0x005E] * 12
    words[2] = 0x7700 | words[2] & 0xFF
    assert w == (0, [0, 0]) and acks == [0, 0, 0], f"d {d}: ACK bits {w} {acks}"
    assert v == [0x77, WORDS[3] & 0xFF], f"d {d}: read {[hex(x) for x in v]}"
    assert [mem(dut, i) for i in range(32)] == words, f"d {d}: entries {[hex(mem(dut, i)) for i in range(32)]}"
    assert r[-1]["tr"] == 0 and len([e for e in range(len(r)) if r[e]["fw"]]) == 32, f"d {d}: fill {r[-1]['tr']}"
    assert not any(x["lflag"] for x in r), f"d {d}: L"
    bwr = bank_writes(mon)
    cw = [e for e in range(len(r)) if r[e]["bw"] and r[e]["fw"]]
    cr = [e for e in range(len(r)) if r[e]["br"] and r[e]["fw"]]
    assert len(bwr) == 1 and all(e + 1 == bwr[0] for e in cw), f"d {d}: bank write {bwr}, PUSH in its clock {cw}"
    assert all(not r[e]["g0"] and r[e + 1]["g0"] for e in cr), f"d {d}: bank read not granted after the PUSH {cr}"
    done(tasks + [t1, t2])
    return bool(cw), bool(cr)


@cocotb.test(skip=GL)
async def test_n3_push_vs_bank_write_and_read(dut):
    """N3 (R26a): the fill-copy write of a ch0 PUSH (the clock after its channel edge Q = commit + 1) in the clock of a bank
    write or a bank read wins the port; the bank op takes the next clock (the SCL hold covers it); nothing is lost (all 32 PUSH words and the
    byte write in the bank, register 5 read back), no L. Runs with d = 0..3 until both collisions are seen."""
    seen = [False, False]
    for d in range(4):
        cw, cr = await n3_run(dut, d)
        seen = [seen[0] or cw, seen[1] or cr]
        if all(seen):
            break
    assert all(seen), f"fixture: collisions bank write {seen[0]}, bank read {seen[1]} not reached"


class Ctl9(Ctl):
    """Also drives pin 13 with SCL during the 9th bit of each byte (ch1's clock: a pop at the rise
    the chip sees in the same clock as the 9th SCL rise)."""
    tog = False

    def _set(self, sda=None, scl=None):
        super()._set(sda, scl)
        if self.tog and scl is not None:
            set_uio(self.pads, 13, scl)

    async def write_byte(self, b):
        for i in range(7, -1, -1):
            await self.write_bit((b >> i) & 1)
        self.tog = True
        a = await self.read_bit()
        self.tog = False
        return a

    async def read_byte(self, ack):
        v = 0
        for _ in range(8):
            v = (v << 1) | await self.read_bit()
        self.tog = True
        await self.write_bit(0 if ack else 1)
        self.tog = False
        return v


async def n3c1_run(dut, dl=None, d=0):
    """ch1 TX (clock mode, N = 1, clock on uio5) pops a unit at each 9th SCL rise, so its refill read asks
    for the port in the clock of ch0's bank write / bank read. dl: one PUSH 0 (0x006D -> entry 4),
    started dl clocks after the ACK update of data byte 0x77 (only the write is run then).
    d: extra controller delay before the write (moves the bank write against the 2-clock JL poll).
    Returns (rows, first row, refill wait runs as (row, length))."""
    import chtb
    vals = [(0x21 + 0x1D * i) & 0xFF for i in range(34)]
    tail = (fill_src(WORDS[:4]) + chtb.cfg_src(1, 0, cpin=13, mode=1, nm1=0, dir=1)
            + "".join(f"    LDI  R4, {x}\n    PUSH 1, R4, 0, 1\n" for x in vals) + chtb.ctl_src(2, chtb.START)
            + ("" if dl is None else "    LDI  R4, 0x6D\n" + wait_pin(12, "w1") + "    PUSH 0, R4, 0, 1\n"))
    pads, mon, hl, tasks, _ = await bench(dut, link=False, tail=tail)
    h1 = chan(dut, 1)
    for k, n in (("rq1", "rreq"), ("g1", "rgnt"), ("fc1", "fc"), ("l1", "lflag"), ("ur1", "ur")):
        mon.probes[k] = (lambda n: lambda: sig(h1, n))(n)
    mon.probes["g0"] = lambda: sig(chan(dut, 0), "rgnt")
    await until_commit(dut, mon, is_ch(3), n=2)
    set_uio(pads, 13, 0)
    ctl = Ctl9(dut, pads, 24, 20)  # low 24: no stretch at our ACK and read bits (R29), so pin 13 follows SCL
    n0 = mon.e
    ts = []
    if dl is not None:
        async def trig():
            while not (mon.rows[-1]["s"] == WR and mon.rows[-1]["k"] == 8 and mon.rows[-1]["q"] == 0
                       and (mon.rows[-1]["sh"] & 0xFF) == 0x77):
                await tick(dut)
            await tick(dut, dl)
            set_uio(pads, 12, 1)
        ts.append(cocotb.start_soon(trig()))
    await ctl._wait(d)
    w = await write(ctl, ADDR, [0x05, 0x77])
    pops = 3
    if dl is None:
        acks, v = await read(ctl, 2, ptr=0x04)
        assert acks == [0, 0, 0] and v == [WORDS[2] & 0xFF, 0x77], f"{acks} {[hex(x) for x in v]}"
        pops = 8
    await tick(dut, 50)
    r = mon.rows
    assert w == (0, [0, 0]), f"dl {dl}: {w}"
    runs, e = [], n0
    while e < len(r):
        if r[e]["rq1"] and not r[e]["g1"]:
            n = 0
            while r[e + n]["rq1"] and not r[e + n]["g1"]:
                assert r[e + n]["fw"] or r[e + n]["bw"] or r[e + n]["g0"], f"row {e + n}: ch1 refill lost to nothing of ch0"
                n += 1
            runs.append((e, n))
            e += n
        e += 1
    assert r[-1]["fc1"] == 34 - pops and not any(x["l1"] or x["ur1"] or x["lflag"] for x in r[n0:]), \
        f"dl {dl}: ch1 count {r[-1]['fc1']} or L / UR"
    if dl is not None:
        assert mem(dut, 4) == 0x006D and mem(dut, 2) == 0x7700 | WORDS[2] & 0xFF, f"dl {dl}: entries 2, 4"
    done(tasks + ts)
    return r, n0, runs


@cocotb.test(skip=GL)
async def test_n3_ch1_refill_same_clock(dut):
    """N3, R26c: ch0 wins the port; a ch1 refill that meets one ch0 bank op is granted one clock later
    (j + 1); no L, no idle unit; ch0 data correct."""
    r, n0, runs = await n3c1_run(dut)
    assert all(n == 1 for _, n in runs), f"refill waits {runs}"
    assert any(r[e]["bw"] for e, _ in runs) and sum(1 for e, _ in runs if r[e]["g0"]) == 2, \
        f"fixture: collisions bank write {[e for e, _ in runs if r[e]['bw']]} read {[e for e, _ in runs if r[e]['g0']]}"


@cocotb.test(skip=GL)
async def test_t3_ch1_refill_fill_and_bank_write(dut):
    """T3 (R26c): a PUSH 0 whose fill-copy write is in the bank-write clock, with ch1's refill asking in
    that clock: fill write, then bank write, then the refill: +2 (the bound when they meet); every other
    refill waits at most 1. The PUSH start is moved (dl) and the controller start (d, the JL poll
    parity) until the three meet."""
    for d, dl in ((d, dl) for d in (0, 1) for dl in range(0, 30)):
        r, n0, runs = await n3c1_run(dut, dl, d)
        assert all(n <= 2 for _, n in runs), f"d {d} dl {dl}: refill waits {runs}"
        hit = [(e, n) for e, n in runs if r[e]["fw"] and r[e]["bw"]]
        if hit:
            break
    else:
        raise AssertionError("fixture: fill write, bank write and refill never in one clock")
    (e, n), = hit
    assert n == 2 and r[e + 1]["bw"] and not r[e + 1]["fw"] and r[e + 2]["g1"], f"row {e}: wait {n} (want 2) {runs}"


@cocotb.test(skip=GL)
async def test_n4_stop_sr_mid_read_byte(dut):
    """N4 (R20b): STOP after 3 bits of the 2nd read byte: P = last loaded + 1 = 0x12. Sr after 4 bits of
    the 2nd byte, then A1 and one byte: it is register 0x22, P = 0x23."""
    words = list(WORDS[:18])
    words[8], words[16], words[17] = 0xFF3C, 0xFFC5, words[17] & 0xFF00 | 0x96
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=fill_src(words))
    await halted(dut, mon)
    await ctl._wait(30)
    await ctl.start()
    a = [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x10)]
    await ctl.rstart()
    a.append(await ctl.write_byte(ADDR << 1 | 1))
    v = [await ctl.read_byte(ack=True)] + [await ctl.read_bit() for _ in range(3)]
    await ctl.stop()
    await tick(dut, 20)
    p1 = mon.rows[-1]["P"]
    await ctl._wait(30)
    await ctl.start()
    a += [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x20)]
    await ctl.rstart()
    a.append(await ctl.write_byte(ADDR << 1 | 1))
    v += [await ctl.read_byte(ack=True)] + [await ctl.read_bit() for _ in range(4)]
    await ctl.rstart()
    a.append(await ctl.write_byte(ADDR << 1 | 1))
    v.append(await ctl.read_byte(ack=False))
    await ctl.stop()
    await tick(dut, 20)
    assert a == [0] * 7, f"ACK bits {a}"
    assert v == [0x3C, 1, 1, 1, 0xC5, 1, 1, 1, 1, 0x96], f"read {v}"
    assert (p1, mon.rows[-1]["P"]) == (0x12, 0x23), f"P after STOP {p1:#x}, after Sr read {mon.rows[-1]['P']:#x}"
    done(tasks)


async def i14p_run(dut, d):
    tail = fill_src(WORDS[:8]) + "    LDI  R5, 8\n" + wait_pin(12, "w1") + "    CTL  R0, R5\n" * 30
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=tail)
    await until_commit(dut, mon, is_ch(2), n=16)
    await ctl._wait(d)
    bank = Bank(WORDS[:8])
    t = cocotb.start_soon(trigger(dut, mon, pads, 12, lambda r: r["s"] == RD and r["k"] == 8 and r["hs"] and r["q"]))
    acks, v = await read(ctl, 4, ptr=0x06)
    await tick(dut, 20)
    r = mon.rows
    fl = [c + 1 for c in mon.commits(is_ch(3))[1:]]  # channel edge Q = commit + 1 (CH stage)
    assert len(fl) == 30, "fixture: flushes"
    bank.write([0x06])
    assert acks == [0, 0, 0] and v == bank.read(4), f"d {d}: {acks} {[hex(x) for x in v]}"
    assert r[-1]["P"] == 0x0A and r[-1]["tr"] == 0 and r[fl[0] - 1]["tr"] == 8 and r[fl[0]]["tr"] == 0, "P / fill"
    assert (sig(chan(dut, 0), "ty") >> 1) & 1 == 1, "WAIT E after the flush"
    done(tasks + [t])
    return any(r[c - 1]["br"] for c in fl)


@cocotb.test(skip=GL)
async def test_i14p_flush_during_read(dut):
    """I14' (R20c): CTL flush (30, one per 2 clocks) during a 4-byte read; runs with d = 0..3 until one
    flush is in the clock where the bank read is granted. The read is not changed (registers 6..9),
    P = 0x0A, fill = 0, E = 1."""
    for d in range(4):
        if await i14p_run(dut, d):
            break
    else:
        raise AssertionError("fixture: no flush in a bank read grant clock")


@cocotb.test(skip=GL)
async def test_rd0_waits_for_bank_data(dut):
    """R20b: RD,0 ready = data landed. The controller's ACK after each read byte has SCL high for 1 clock
    (the fall is seen 1 clock after the rise), so the RD,0 update would come before the bank read
    (requested at that rise) lands: it waits; the bytes are correct."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    w = await write(ctl, ADDR, [0x21])
    await ctl._wait(30)
    await ctl.start()
    a = await ctl.write_byte(ADDR << 1 | 1)
    v = []
    for i in range(3):
        x = 0
        for _ in range(8):
            x = (x << 1) | await ctl.read_bit()
        v.append(x)
        await ctl._wait(ctl.hold)
        ctl._set(sda=int(i == 2))       # ACK, ACK, NACK
        await ctl._wait(ctl.L - ctl.hold)
        ctl._set(scl=1)                  # 1-clock SCL high pulse
        await ctl._wait(1)
        ctl._set(scl=0)
    await ctl.stop()
    await tick(dut, 20)
    bank.write([0x21])
    assert w == (0, [0]) and a == 0 and v == bank.read(3), f"{w} {a} {[hex(x) for x in v]}"
    assert sum(1 for x in mon.rows if x["u"] and x["s"] == RD and x["k"] == 0 and x["rif"]) == 2, \
        "fixture: the RD,0 updates of bytes 2, 3 did not wait for the bank read"
    done(tasks)


# ------------------------------------------------------------------------------ U3 review probes (T4)
@cocotb.test(skip=GL)
async def test_u3p1_wrap66_bits01(dut):
    """Pointer 0x45 (bits 7:6 = 01 -> 0x05), 66 data bytes, link off: registers 05..3F, 00..06
    (05, 06 overwritten by bytes 59, 60 (0-based)), P = 0x07. Read 4 from 0x3E: wrap."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    data = [0x45] + [(0x91 + 0x3B * i) & 0xFF for i in range(66)]
    w = await write(ctl, ADDR, data)
    await tick(dut, 20)
    bank.write(data)
    assert w == (0, [0] * 67), f"ACK {w}"
    assert mon.rows[-1]["P"] == bank.p == 0x07, f"P {mon.rows[-1]['P']:#x} model {bank.p:#x}"
    bad = [(i, hex(mem(dut, i)), hex(bank.entry(i))) for i in range(32) if mem(dut, i) != bank.entry(i)]
    assert not bad, f"entries {bad}"
    acks, v = await read(ctl, 4, ptr=0x3E)
    bank.write([0x3E])
    assert v == bank.read(4), f"read {[hex(x) for x in v]}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_u3p2_first_read_and_same_txn(dut):
    """(a) First read after boot, no pointer write: registers 0, 1 (P = 0 after reset / CFG).
    (b) One transaction: S A0 05 77 Sr A0 05 Sr A1 rd rd(NACK) P: 77, reg 6; P = 7.
    (c) S A0 09 5A Sr A1 rd(NACK) P: reads register 0x0A (P after the data byte), P = 0x0B."""
    pads, mon, hl, tasks, ctl = await bench(dut, link=True, tail=fill_src(WORDS))
    await halted(dut, mon)
    bank = Bank(WORDS)
    _, v0 = await read(ctl, 2)
    assert v0 == bank.read(2) and mon.rows[-1]["P"] == 2, f"(a) {[hex(x) for x in v0]} P {mon.rows[-1]['P']}"
    await ctl._wait(30)
    await ctl.start()
    a = [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x05), await ctl.write_byte(0x77)]
    await ctl.rstart()
    a += [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x05)]
    await ctl.rstart()
    a.append(await ctl.write_byte(ADDR << 1 | 1))
    v = [await ctl.read_byte(ack=True), await ctl.read_byte(ack=False)]
    await ctl.stop()
    await tick(dut, 20)
    bank.write([0x05, 0x77])
    bank.write([0x05])
    assert a == [0] * 6 and v == bank.read(2) == [0x77, WORDS[3] & 0xFF], f"(b) {a} {[hex(x) for x in v]}"
    assert mon.rows[-1]["P"] == 7, f"(b) P {mon.rows[-1]['P']}"
    await ctl._wait(30)
    await ctl.start()
    a = [await ctl.write_byte(ADDR << 1), await ctl.write_byte(0x09), await ctl.write_byte(0x5A)]
    await ctl.rstart()
    a.append(await ctl.write_byte(ADDR << 1 | 1))
    v = [await ctl.read_byte(ack=False)]
    await ctl.stop()
    await tick(dut, 20)
    bank.write([0x09, 0x5A])
    assert a == [0] * 4 and v == bank.read(1), f"(c) {a} {[hex(x) for x in v]}"
    assert mon.rows[-1]["P"] == 0x0B, f"(c) P {mon.rows[-1]['P']:#x}"
    done(tasks)


@cocotb.test(skip=GL)
async def test_u3p3_gate_close_at_commit_rise(dut):
    """Same edge, event 1 wins (2.2, R20a): the gate closes (act = 0) in the clock where the ACK rise of
    the pointer byte 0x2A is seen -> no commit, P stays 0. Gate closing one clock later -> P = 0x2A.
    Scans the gate pin change against the SCL rise until the same-clock case is seen."""
    hit = False
    for d in range(10):
        pads, mon, hl, tasks, ctl = await bench(dut, link=False, ge=True)
        h = chan(dut, 0)
        for n in ("act", "rise"):
            mon.probes[n] = (lambda n: lambda: sig(h, n))(n)
        set_uio(pads, 12, 0)
        await ctl._wait(30)
        await ctl.start()
        a = await ctl.write_byte(ADDR << 1)
        for i in range(7, -1, -1):
            await ctl.write_bit((0x2A >> i) & 1)
        ctl._set(sda=1)
        await ctl._wait(ctl.L - 5)
        for i in range(10):
            if i == d:
                set_uio(pads, 12, 1)
            if i == 5:
                ctl._set(scl=1)
            await tick(dut)
        await ctl._wait(ctl.H)
        ctl._set(scl=0)
        await tick(dut, 30)
        r = mon.rows
        e = [x for x in range(len(r)) if r[x].get("rise") and r[x]["s"] == WR and r[x]["k"] == 8 and not r[x]["fF"]]
        p = r[-1]["P"]
        cocotb.log.info(f"d {d}: ACK rise rows {e} act {[r[x]['act'] for x in e]} P {p:#x}")
        if e:
            want = 0x2A if r[e[0]]["act"] else 0
            assert p == want, f"d {d}: act {r[e[0]]['act']} at the commit rise, P {p:#x}, want {want:#x}"
            hit = hit or not r[e[0]]["act"]
        set_uio(pads, 12, 0)
        done(tasks)
        if hit:
            break
    assert hit, "fixture: gate close never in the rise clock"


async def t2_run(dut, d):
    """ch3 TX (not started, 2 flop entries + 1 txstore entry). (1) PUSH 3 right after a PUSH 0 (the clock
    after the fill-copy write). (2) CTL clear of ch3, then 12 PUSH 3 (every 2 clocks) started at the ACK
    of data byte 0x77: d moves the bank write against the PUSH clocks. Returns (rows, pushes of ch3)."""
    import chtb
    V = [0x31, 0x4C, 0x97, 0xA2, 0x5D]
    tail = (fill_src(WORDS[:4]) + chtb.cfg_src(3, 1, mode=0, dir=1)
            + "".join(f"    LDI  R4, {v}\n    PUSH 3, R4, 0, 1\n" for v in V[:3])
            + f"    LDI  R4, {V[3]}\n    LDI  R5, 0x96\n    PUSH 0, R5, 0, 0\n    LDI  R5, 0x3C\n    PUSH 0, R5, 1, 1\n"
            + "    PUSH 3, R4, 0, 1\n" + chtb.ctl_src(8, chtb.CLR) + f"    LDI  R4, {V[4]}\n"
            + wait_pin(12, "w1") + "    PUSH 3, R4, 0, 1\n" * 12)
    pads, mon, hl, tasks, ctl = await bench(dut, link=False, tail=tail)
    h3 = chan(dut, 3)
    for k, n in (("p3", "push"), ("fc3", "fc"), ("l3", "lflag")):
        mon.probes[k] = (lambda n: lambda: sig(h3, n))(n)
    await until_commit(dut, mon, is_ch(3), n=2)           # the CTL clear of ch3
    await ctl._wait(d)
    t = cocotb.start_soon(trigger(dut, mon, pads, 12, lambda r: r["s"] == WR and r["k"] == 8 and r["q"] == 0
                                  and (r["sh"] & 0xFF) == 0x77))
    w = await write(ctl, ADDR, [0x05, 0x77])
    await tick(dut, 60)
    r = mon.rows
    n0 = next(e for e in range(len(r)) if "p3" in r[e])
    assert not r[n0]["p3"] and r[n0]["fc3"] == 0, "fixture: ch3 pushes before the probes"
    ps = [e for e in range(n0, len(r)) if r[e]["p3"]]
    assert w == (0, [0, 0]) and len(ps) == 16, f"d {d}: {w} ch3 pushes seen {len(ps)}"
    vals = V[:4] + [V[4]] * 12
    kept = []
    for e, v in zip(ps, vals):
        hit = r[e]["fw"] or r[e]["bw"]
        assert (r[e + 1]["fc3"] - r[e]["fc3"], r[e + 1]["l3"]) == ((0, 1) if hit else (1, r[e]["l3"])), \
            f"d {d}: ch3 PUSH row {e} (ch0 port {hit}): count {r[e]['fc3']} -> {r[e + 1]['fc3']}, L {r[e + 1]['l3']}"
        if not hit:
            kept.append(v)
    m = rx.rtl(dut).chans.txstore.mem
    want0 = WORDS[:2] + [0x7700 | WORDS[2] & 0xFF, WORDS[3], 0x3C96]
    assert [mem(dut, i) for i in range(5)] == want0, f"d {d}: ch0 entries"
    want3 = kept[2:]                                  # 2 flop entries, then txstore {3, 0..}
    assert [int(m[96 + i].value) for i in range(len(want3))] == want3 and r[-1]["fc3"] == len(kept), \
        f"d {d}: ch3 entries / count {r[-1]['fc3']}"
    done(tasks + [t])
    return r, ps


@cocotb.test(skip=GL)
async def test_t2_ch3_push_in_ch0_port_clock(dut):
    """T2 (R26b): until U8, a ch1..ch7 PUSH whose txstore write meets a ch0 fill-copy write or bank write is
    dropped and sets L (documented limit); every other PUSH is stored; no other channel's data changes.
    A fill-copy write cannot meet a PUSH (CH ops >= 2 clocks apart, checked); the bank-write case is found
    with d = 0..3."""
    seen_bw = False
    for d in range(4):
        r, ps = await t2_run(dut, d)
        # CH ops commit >= 2 clocks apart: the PUSH 3 right after a PUSH 0 is in the clock after the
        # fill-copy write, never in it (measured; not reachable from a program)
        assert r[ps[3] - 1]["fw"] and not r[ps[3]]["fw"], "fixture: PUSH 3 not right after the fill-copy write"
        seen_bw = any(r[e]["bw"] and not r[e]["fw"] for e in ps)
        if seen_bw:
            break
    assert seen_bw, "fixture: no PUSH 3 in a bank write clock"


@cocotb.test(skip=GL)
async def test_wl_ignored(dut):
    """CFGB Rd[2] (WL, docs/channels.md section 2) has no effect on ch0 in I2C target mode: a write, a
    combined read and the SCL holds are the same at every edge, pads and state, with WL = 0 and 1."""
    trace = []
    for wl in (0, 1):
        pads, mon, hl, tasks, ctl = await bench(dut, e=2, tail=fill_src(WORDS[:4]), wl=wl)
        await halted(dut, mon)
        assert sig(chan(dut, 0), "wl") == wl, "fixture: WL"
        w = await write(ctl, ADDR, [0x02, 0x5A, 0xC3])
        acks, v = await read(ctl, 3, ptr=0x01)
        assert w == (0, [0] * 3) and v[1:] == [0x5A, 0xC3] and ctl.stretched > 0, f"fixture: WL={wl}: {w} {acks} {v}"
        trace.append([(r["uio"], r["oe"], r["uin"], r["s"], r["k"], r["hs"], r["q"], r["t"]) for r in mon.rows])
        done(tasks)
    d = [i for i, (x, y) in enumerate(zip(*trace)) if x != y]
    assert not d and len(trace[0]) == len(trace[1]), f"WL = 1 differs from WL = 0 at edges {d[:5]}"


@cocotb.test(skip=GL)
async def test_ld_ignored(dut):
    """CFGB Rd[3] (LD, docs/channels.md section 2) has no effect on ch0 in I2C target mode: a write, a
    combined read and the SCL holds are the same at every edge, pads and state, with LD = 0 and 1."""
    trace = []
    for ld in (0, 1):
        pads, mon, hl, tasks, ctl = await bench(dut, e=2, tail=fill_src(WORDS[:4]), ld=ld)
        await halted(dut, mon)
        assert sig(chan(dut, 0), "ld") == ld, "fixture: LD"
        w = await write(ctl, ADDR, [0x02, 0x5A, 0xC3])
        acks, v = await read(ctl, 3, ptr=0x01)
        assert w == (0, [0] * 3) and v[1:] == [0x5A, 0xC3] and ctl.stretched > 0, f"fixture: LD={ld}: {w} {acks} {v}"
        trace.append([(r["uio"], r["oe"], r["uin"], r["s"], r["k"], r["hs"], r["q"], r["t"]) for r in mon.rows])
        done(tasks)
    d = [i for i, (x, y) in enumerate(zip(*trace)) if x != y]
    assert not d and len(trace[0]) == len(trace[1]), f"LD = 1 differs from LD = 0 at edges {d[:5]}"
