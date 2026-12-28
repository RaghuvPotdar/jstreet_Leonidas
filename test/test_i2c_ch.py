# SPDX-License-Identifier: Apache-2.0
"""I2C controller on three channels: asm/examples/ch_i2c_write.asm and ch_i2c_read.asm
(docs/channels.md section 8; the clock channel uses WL, section 2).

Bench: SDA uio2, SCL uio3, open drain with pull-ups and the rise time of the speed (i2cbus.RisePads),
a pad-level target, a bus recorder. Bus times are checked against UM10204 table 10 at T = 16.67 ns.
Pads only, no RTL handle: every test here also runs at gate level, except test_i2c_ch_stuck_scl
(run time)."""

import cocotb

import test_rx as rx
from chtb import boot, tick
from test_hlink import listing
from i2cbus import CLK_NS, RisePads

SDA, SCL = rx.SDA, rx.SCL
UART, UART_B = 4, 520  # ch_i2c_read.asm: uo4, 65 << 3

# UM10204 table 10, minimum times in ns. tr: the bench rise time (the maximum of the speed).
SPEED = {
    "100k": dict(f=100e3, tr=1000, low=4700, high=4000, su_dat=250, su_sta=4700, hd_sta=4000, su_sto=4000),
    "400k": dict(f=400e3, tr=300, low=1300, high=600, su_dat=100, su_sta=600, hd_sta=600, su_sto=600)}
EQU = {"100k": ("75", "0x44", "150"), "400k": ("79", "0x04", "40")}  # BM, BE, T: the values in the listings


def prog(name, sp):
    """The listing with the .equ values of the speed. The 100k values are the ones in the file."""
    s = listing(name)
    for k, old, new in zip(("BM", "BE", "T"), EQU["100k"], EQU[sp]):
        assert f".equ {k}, {old}\n" in s, f"fixture: .equ {k}"
        s = s.replace(f".equ {k}, {old}\n", f".equ {k}, {new}\n")
    return s


class Target:
    """Pad-level I2C target at address 0x50. frames = the 9-bit units {byte, ACK bit} seen on the bus, one
    list per START. nack = (byte index) not ACKed by the target. data = read bytes. stretch {(byte, bit): n}:
    SCL held low for n clocks from the fall before that bit (all frames; used once).
    stuck {line: n}: SDA or SCL held low for ever from the n-th SCL fall on (0: from the start)."""

    def __init__(self, dut, pads, data=(), nack=(), stretch=(), stuck=()):
        self.stuck = dict(stuck)
        self.dut, self.pads, self.data, self.nack = dut, pads, list(data), nack
        self.stretch = dict(stretch)
        self.frames, self.stops, self.falls, self.held = [], 0, 0, 0
        self._drive(0)
        self.task = cocotb.start_soon(self._run())

    def _drive(self, low):
        self.pads.drive(target=0xFF & ~(low | sum(1 << p for p, n in self.stuck.items() if self.falls >= n)))

    async def _run(self):
        prev, cur, on, rd, low, hold, byte = tuple(int(self.stuck.get(p) != 0) for p in (SDA, SCL)), [], False, False, 0, 0, None
        while True:
            await rx.clock_edge(self.dut)
            bus = int(self.dut.uio_in.value)
            sda, scl = rx.bit(bus, SDA), rx.bit(bus, SCL)
            if hold:
                hold -= 1
                self.held += not rx.bit(self.dut.uio_oe.value, SCL)
            if prev[1] and scl and sda != prev[0]:
                cur, low, rd = [], 0, False
                on = not sda
                if on:
                    self.frames.append([])
                else:
                    self.stops += 1
            elif scl and not prev[1]:
                cur.append(sda)
            elif prev[1] and not scl:
                self.falls += 1
                if on:
                    f = self.frames[-1]
                    if len(cur) == 9:
                        f.append(int("".join(map(str, cur)), 2))
                        ack = not cur[8]
                        rd = ack and (rd or len(f) == 1 and f[0] >> 1 & 1)
                        byte = self.data.pop(0) if rd else None
                        on, cur = ack, []
                    n = len(cur)
                    mine = f[0] >> 2 == 0x50 if f else n == 8 and int("".join(map(str, cur)), 2) >> 1 == 0x50
                    if not on:
                        low = 0
                    elif rd:
                        low = n < 8 and not byte >> (7 - n) & 1
                    else:
                        low = n == 8 and mine and len(f) not in self.nack
                    hold = self.stretch.pop((len(f), n), 0)
            prev = (sda, scl)
            self._drive(low << SDA | (hold > 0) << SCL)


class Bus:
    """Records per clock: raw (start of a rise) and seen (end of a rise) SDA and SCL, chip oe, uo."""

    def __init__(self, dut, pads):
        self.rows = []
        self.task = cocotb.start_soon(self._run(dut, pads))

    async def _run(self, dut, pads):
        while True:
            await rx.clock_edge(dut)
            raw, seen, oe = pads.raw(), int(dut.uio_in.value), int(dut.uio_oe.value)
            self.rows.append(tuple(rx.bit(v, b) for v in (raw, seen, oe) for b in (SDA, SCL)) + (int(dut.uo_out.value),))

    def times(self):
        """Worst times in clocks. Conservative: a high time starts at the end of the rise (seen), a low time
        and a setup time end at the start of the SCL rise (raw)."""
        m = {k: [] for k in ("low", "high", "su_dat", "su_sta", "hd_sta", "su_sto", "period", "hd_chip")}
        fall = rise = up = sda = None  # last SCL fall, raw rise, seen rise, last seen SDA change
        start = None  # SDA fall of a START not yet followed by the SCL fall
        for c in range(1, len(self.rows)):
            (rd0, rc0, sd0, sc0, od0, _, _), (rd, rc, sd, sc, od, _, _) = self.rows[c - 1], self.rows[c]
            if rc and not rc0:
                if fall is not None:
                    m["low"].append(c - fall)
                if rise is not None:
                    m["period"].append(c - rise)
                rise = c
                if sda is not None:
                    m["su_dat"].append(c - sda if rd == sd else 0)
            if sc and not sc0:
                up = c
            if od != od0 and not sc and not rc and fall is not None:
                m["hd_chip"].append(c - fall)  # the first change after each fall is the smallest
            if sc and sc0 and rd != rd0:  # START, or STOP (raw: start of the SDA rise)
                if not rd:
                    start = c
                    if up is not None:
                        m["su_sta"].append(c - up)
                else:
                    m["su_sto"].append(c - up)
            if sd != sd0:
                sda = c
            if sc0 and not sc:
                if start is not None:
                    m["hd_sta"].append(c - start)
                elif up is not None:
                    m["high"].append(c - up)
                fall, start = c, None
        return {k: min(v) for k, v in m.items() if v}

    def uart(self):
        """9-bit units on uo4: start, 9 bits LSB first, stop; every bit is sampled in its middle."""
        lv, out, c = [r[6] >> UART & 1 for r in self.rows], [], 1
        while c < len(lv):
            if lv[c - 1] and not lv[c]:
                b = [lv[c + UART_B // 2 + j * UART_B] for j in range(11)]
                assert (b[0], b[10]) == (0, 1), f"UART framing {b}"
                out.append(sum(x << j for j, x in enumerate(b[1:10])))
                c += 10 * UART_B + UART_B // 2
            c += 1
        return out


async def run(dut, name, sp, rise=True, src=None, until=None, limit=90000, tail=200, **kw):
    """Run a listing to STOP + tail clocks (or until(target)). Returns (target, bus, times)."""
    pads, mon = await boot(dut, src or prog(name, sp), od=rx.I2C_OD)
    mon.stop()
    pads.stop()
    pads = RisePads(dut, rx.I2C_OD, int(-(-SPEED[sp]["tr"] // CLK_NS)) if rise else 0)
    t, bus = Target(dut, pads, **kw), Bus(dut, pads)
    for _ in range(limit):
        if until(t) if until else t.stops:
            break
        await tick(dut)
    else:
        raise AssertionError(f"{name} {sp}: no end in {limit} clocks: frames {t.frames}, stops {t.stops}")
    await tick(dut, tail)
    for x in (t.task, bus.task):
        x.cancel()
    pads.stop()
    return t, bus, bus.times()


def after(n):
    """until= for run: stop n clocks after the load."""
    left = iter(range(n))
    return lambda t: next(left, None) is None


def check_times(m, sp, tag):
    ns = {k: v * CLK_NS for k, v in m.items()}
    f = 1e9 / ns["period"]
    cocotb.log.info(f"BUS {tag}: max f_SCL {f / 1e3:.1f} kHz, " + ", ".join(f"{k} {v:.0f}" for k, v in ns.items()) + " ns")
    s = SPEED[sp]
    bad = {k: round(ns[k]) for k in ("low", "high", "su_dat", "su_sta", "hd_sta", "su_sto") if k in ns and ns[k] < s[k]}
    assert not bad, f"{tag}: below UM10204 {bad}, need {s}"
    assert {"low", "high", "su_dat", "hd_sta", "su_sto"} <= set(ns), f"{tag}: not measured, got {sorted(ns)}"
    assert f <= s["f"], f"{tag}: SCL is {f:.0f} Hz"
    assert ns.get("hd_chip", 0) >= 300, f"{tag}: SDA changes {ns.get('hd_chip')} ns after the SCL fall, need 300"  # LD


def idle(bus, tag):
    assert bus.rows[-1][:6] == (1, 1, 1, 1, 0, 0), f"{tag}: lines not released at the end: {bus.rows[-1]}"


W = [0xA0 << 1, 0xB1 << 1, 0x3E << 1]  # units of the write with ACK = 0
D = [0x96, 0x3C, 0xE7]
R = [[0xA1 << 1, D[0] << 1, D[1] << 1 | 1], [0xA1 << 1, D[2] << 1 | 1]]  # ACK, then NACK by the controller
STRETCH = {(0, 0): 700, (1, 4): 1100, (1, 8): 900, (2, 0): 800}  # first pulse, mid byte, ACK, first bit of a byte


async def write_case(dut, sp, rise=True, stretch=(), src=None, tag=""):
    t, bus, m = await run(dut, "ch_i2c_write.asm", sp, rise, src=src, stretch=stretch)
    tag = f"write {sp} rise={rise} {tag}"
    assert (t.frames, t.stops, t.falls) == ([W], 1, 28), f"{tag}: {[[hex(u) for u in f] for f in t.frames]} stops {t.stops} falls {t.falls}"
    check_times(m, sp, tag)
    idle(bus, tag)
    return t, bus, m


async def read_case(dut, sp, rise=True, stretch=(), tag=""):
    t, bus, m = await run(dut, "ch_i2c_read.asm", sp, rise, stretch=stretch, data=D, tail=30000)
    tag = f"read {sp} rise={rise} {tag}"
    assert (t.frames, t.stops) == (R, 1), f"{tag}: {[[hex(u) for u in f] for f in t.frames]} stops {t.stops}"
    # START 1, 27 pulses, Sr 1, 18 pulses.
    assert t.falls == 47, f"{tag}: {t.falls} SCL falls"
    assert bus.uart() == R[0] + R[1], f"{tag}: UART {[hex(u) for u in bus.uart()]}"
    assert "su_sta" in m, f"{tag}: no repeated START"
    check_times(m, sp, tag)
    idle(bus, tag)
    return t, m


@cocotb.test()
async def test_i2c_ch_write(dut):
    """ch_i2c_write.asm at 100 and 400 kHz, with the maximum rise time and with none (the highest SCL
    frequency): START, 0xA0, 0xB1, 0x3E all ACKed, STOP, the bus times of UM10204."""
    for sp in SPEED:
        for rise in (True, False):
            await write_case(dut, sp, rise)


@cocotb.test()
async def test_i2c_ch_read(dut):
    """ch_i2c_read.asm at 100 and 400 kHz, with the maximum rise time and with none: ACK, NACK, repeated
    START, NACK, STOP, the bus times. The UART gets the 5 units."""
    for sp in SPEED:
        for rise in (True, False):
            await read_case(dut, sp, rise)


@cocotb.test()
async def test_i2c_ch_stretch(dut):
    """The target holds SCL in the first pulse, mid byte, at the ACK and before the first bit of a byte, at
    both speeds: same units, no SCL pulse shorter than allowed, the hold lasts as long as the target asks."""
    for sp in SPEED:
        for case in (write_case, read_case):
            r = await case(dut, sp, stretch=STRETCH, tag="stretch")
            low = 5 * 60  # largest SCL low of the listings + margin: the held clocks after the chip released SCL
            assert r[0].held > sum(STRETCH.values()) - 4 * low - 4 * 60, f"{sp}: held {r[0].held}"
            assert not r[0].stretch, f"fixture: stretch not used {r[0].stretch}"


@cocotb.test()
async def test_i2c_ch_nack(dut):
    """Write: an address NACK, and a NACK on data byte 1: STOP after that byte, nothing more is sent. Read:
    an address NACK in both frames: repeated START, then STOP."""
    for sp in SPEED:
        for nack, want in (((0,), [W[0] | 1]), ((1,), [W[0], W[1] | 1])):
            t, bus, m = await run(dut, "ch_i2c_write.asm", sp, nack=nack, tail=2000)
            assert (t.frames, t.stops, t.falls) == ([want], 1, 9 * len(want) + 1), f"{sp} nack {nack}: {t.frames} {t.stops} {t.falls}"
            check_times(m, sp, f"write {sp} nack {nack}")
            idle(bus, f"{sp} nack {nack}")
        t, bus, m = await run(dut, "ch_i2c_read.asm", sp, nack=(0,), tail=14000)
        n = 0xA1 << 1 | 1
        assert (t.frames, t.stops, bus.uart()) == ([[n], [n]], 1, [n, n]), f"{sp} read: {t.frames} {t.stops} {bus.uart()}"
        check_times(m, sp, f"read {sp} nack")
        idle(bus, f"{sp} read nack")


LISTINGS = ("ch_i2c_write.asm", "ch_i2c_read.asm")


@cocotb.test()
async def test_i2c_ch_stuck_sda(dut):
    """SDA, or SCL, held low by the bus from the start: a stuck SDA would read as an ACK for every byte.
    The listing halts before START: no SCL fall, the chip never drives a line. Read: SDA stuck from the
    last SCL fall of frame 1 on: no repeated START, no SCL fall after it."""
    for name in LISTINGS:
        for line in (SDA, SCL):
            t, bus, _ = await run(dut, name, "400k", until=after(3000), tail=0, stuck={line: 0})
            assert all(r[line - SDA] == 0 for r in bus.rows[2:]), "fixture: the line is not low"
            assert t.falls == 0 and not any(r[4] or r[5] for r in bus.rows), f"{name} pin {line} stuck: falls {t.falls}, driven"
    t, bus, _ = await run(dut, "ch_i2c_read.asm", "400k", until=after(9000), tail=0, stuck={SDA: 28}, data=D)
    assert (t.falls, t.frames, t.stops) == (28, [R[0]], 0), f"stuck at Sr: falls {t.falls} frames {t.frames} stops {t.stops}"
    assert bus.rows[-1][4:6] == (0, 0), "stuck at Sr: a line is driven at the end"


@cocotb.test()
async def test_i2c_ch_timeout_low(dut):
    """The target lets go of SCL around the clock of the WAIT timeout (cut to 256 or 4,096 clocks in the
    test copy): every SCL low is at least t_LOW, and the STOP has t_SU;STO. near: the hold end is swept
    around the timeout. fall: it is one SCL high time (B + 3) earlier, so ch2 pulls SCL low just before
    the timeout; at 100 kHz this needs the longer timeout. A short SCL high can come out if the target
    lets go just before the chip stops (section 1): only a pulse that the timeout itself cuts."""
    near = range(-8, 9)
    cases = [("100k", 0x49, 256, near), ("100k", 0x89, 4096, range(-311, -294, 2)),
             ("400k", 0x49, 256, near), ("400k", 0x49, 256, range(-90, -73))]
    for name in LISTINGS:
        seen = []
        for sp, code, clocks, sweep in cases:
            src = prog(name, sp)
            assert src.count("LDI  R0, 0xC9") == 1, "fixture: the WAIT timeout"
            src = src.replace("LDI  R0, 0xC9", f"LDI  R0, {code}")
            _, bus, _ = await run(dut, name, sp, False, src=src, until=after(1200 + clocks), tail=0,
                                  stretch={(0, 0): 9000}, data=D)
            scl, sda = [r[5] for r in bus.rows], [r[4] for r in bus.rows]
            f = scl.index(1)
            c0 = sda.index(1, scl.index(0, f)) - f  # the core gets SDA back (low): the timeout path
            falls = set()
            for d in sweep:
                tag = f"{name} {sp}: hold ends at the timeout {d:+}"
                t, bus, m = await run(dut, name, sp, False, src=src, until=after(f + c0 + 1000), tail=0,
                                      stretch={(0, 0): c0 + d}, data=D)
                ns = {k: v * CLK_NS for k, v in m.items()}
                assert ns["low"] >= SPEED[sp]["low"], f"{tag}: SCL low {ns['low']:.0f} ns"
                assert t.stops == 1 and ns["su_sto"] >= SPEED[sp]["su_sto"], f"{tag}: stops {t.stops}, {ns}"
                assert t.falls in (1, 2), f"{tag}: {t.falls} SCL falls"
                falls.add(t.falls)
                lv = [r[3] for r in bus.rows]
                ed = [i for i in range(1, len(lv)) if lv[i] != lv[i - 1]]
                short = [b for a, b in zip(ed, ed[1:]) if lv[a] and (b - a) * CLK_NS < SPEED[sp]["high"]]
                assert short in ([], [f + c0]), f"{tag}: short SCL highs end at {short}, the timeout is at {f + c0}"
                idle(bus, tag)
            seen.append(falls)
        assert seen[0] == seen[2] == {1, 2} and 2 in seen[1] and 2 in seen[3], f"fixture: {name}: the sweeps miss the timeout {seen}"


# Skipped at gate level: four runs of 60,000 to 71,000 clocks would add hours to the CI gate-level job. The
# timeout path itself runs at gate level in test_i2c_ch_timeout_low.
@cocotb.test(timeout_time=20000, timeout_unit="ms", skip=rx.GL)
async def test_i2c_ch_stuck_scl(dut):
    """SCL held low for ever in byte 1: the WAIT timeout ends the transfer 65,536 clocks after the SCL unit,
    both lines are released, no more SCL pulse after the target lets go. A hold of 60,000 clocks is not a
    timeout: the transfer ends normally. Hold before bit 2 of the read byte 0x96 (a 0 bit): the target
    drives SDA low and waits for the next SCL fall, so SDA stays low after the timeout. There only the
    chip's own drive is checked."""
    for name, n in (("ch_i2c_write.asm", 3), ("ch_i2c_read.asm", 3), ("ch_i2c_read.asm", 2)):
        seen = []

        def off(t):
            seen.append((t.falls, int(dut.uio_oe.value) >> SDA & 3))
            return len(seen) > 70000
        t, bus, _ = await run(dut, name, "400k", until=off, limit=71000, tail=0, stretch={(1, n): 67000}, data=D)
        f0 = next(i for i, x in enumerate(seen) if x[0] == 10 + n)  # START fall, 9 falls, n falls: the hold starts
        assert t.falls == 10 + n and t.stops == 0 and len(t.frames) == 1, f"{name}: falls {t.falls} stops {t.stops} {t.frames}"
        # The unit started 3 pulses before the hold, a pulse is < 200 clocks. In the wait SCL is released.
        assert all(not o >> 1 for _, o in seen[f0 + 200:f0 + 64000]), f"{name}: SCL driven in the wait"
        assert all(o == 0 for _, o in seen[f0 + 65536 + 400:]), f"{name}: lines not released after the timeout"
        if n == 3:
            idle(bus, name)
        else:
            assert bus.rows[-1][:2] == (0, 1), "fixture: the target does not hold SDA low"
    await write_case(dut, "400k", stretch={(1, 3): 60000}, tag="60,000 clock hold")


@cocotb.test()
async def test_i2c_ch_core_uart(dut):
    """The core does not work on the bus during a byte: in ch_i2c_write.asm at 400 kHz it sends 3 UART frames
    by OUT on uo1 while each I2C byte runs. Every UART bit is exactly 40 clocks, the I2C units and
    times are as without it."""
    send, data = "", (0x53, 0xCA, 0x71)
    for i, v in enumerate(data):
        send += (f"    LDI  R4, {v}\n    PSET R1, 0, R3\n    LDI  R5, 8\nu{i}:\n    OUT  R1, R4, R3\n    DJNZ R5, u{i}\n"
                 "    PSET R1, 1, R3\n")
    old = "    LDI  R4, 0x04\n    WAIT R4, R4, R0"
    src = prog("ch_i2c_write.asm", "400k")
    assert src.count(old) == 1, "fixture: the WAIT of the listing"
    src = src.replace(old, "    LDI  R1, 0x11\n" + send + "    LDI  R1, SDA\n    LDI  R5, 1\n" + old)
    t, bus, _ = await write_case(dut, "400k", src=src, tag="core UART")
    lv, scl = [r[6] >> 1 & 1 for r in bus.rows], [r[1] for r in bus.rows]
    c, n = 1, 0
    while c < len(lv):
        if lv[c - 1] and not lv[c]:
            bits = [0] + [data[n % 3] >> j & 1 for j in range(8)] + [1]
            want = [b for b in bits for _ in range(40)]
            assert lv[c:c + 400] == want, f"UART frame {n} at clock {c}: wrong level or bit time"
            assert any(a and not b for a, b in zip(scl[c:c + 400], scl[c + 1:])), f"UART frame {n}: SCL is not running"
            n, c = n + 1, c + 399
        c += 1
    assert n == 9, f"{n} UART frames, want 3 per I2C byte"
