# SPDX-License-Identifier: Apache-2.0
"""Core tests kept from the RX Stage 1 file (the CAP/SMP/HCFG/LDH/ODO ops, the RX FIFO and the old
host link are removed) and the shared bench: reset, loader, pad fixture, assembler wrapper, and the
I2C, SPI and UART bus models used by test_hlink.py, test_spi_ch.py, test_chan.py and chtb.py."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import First, ReadOnly, RisingEdge, Timer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "asm"))
from assemble import assemble  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"
GL = os.environ.get("GATES") == "yes"


async def clock_edge(dut):
    await RisingEdge(dut.clk)
    await ReadOnly()
    await Timer(1, unit="ns")


def engine(dut):
    try:
        return dut.DUT.datapath
    except AttributeError:
        return None


def rtl(dut):
    """Internal-signal checks are RTL only; they must not pass silently in RTL."""
    dp = engine(dut)
    if not GL:
        assert dp is not None, "datapath not visible in RTL sim"
    return dp


class Pads:
    """Owns uio_in.

    Open-drain pads `od`: chip = oe ? out : 1, bus = chip & target, uio_in = bus.
    Host pads: TB drives `host_val` where `host_oe` is set.
    Other pads read back the chip value while the chip drives them, else 0.
    On every chip output change: no open-drain pad drives high, and no pad
    is driven by the chip and the TB at once.
    """

    def __init__(self, dut, od=0):
        self.dut = dut
        self.od = od
        self.target = 0xFF
        self.host_oe = 0
        self.host_val = 0
        self.apply()
        self.task = cocotb.start_soon(self._watch())

    def bus(self):
        oe, out = self.dut.uio_oe.value, self.dut.uio_out.value
        if not (oe.is_resolvable and out.is_resolvable):
            return self.target
        oe, out = int(oe), int(out)
        return ((out & oe) | (~oe & 0xFF)) & self.target

    def apply(self):
        oe, out = self.dut.uio_oe.value, self.dut.uio_out.value
        if oe.is_resolvable and out.is_resolvable:
            oe, out = int(oe), int(out)
            assert oe & out & self.od == 0, f"open-drain pad driven high oe={oe:#04x} out={out:#04x}"
            assert oe & self.host_oe == 0, f"contention oe={oe:#04x} host_oe={self.host_oe:#04x}"
            loop = out & oe & ~self.host_oe & ~self.od
        else:
            loop = 0
        self.dut.uio_in.value = (self.host_val & self.host_oe) | (self.bus() & self.od) | loop

    async def _watch(self):
        while True:
            await First(self.dut.uio_oe.value_change, self.dut.uio_out.value_change)
            self.apply()

    def drive(self, host_oe=None, host_val=None, target=None):
        if host_oe is not None:
            assert host_oe & self.od == 0, "fixture: host pad marked open-drain"
            self.host_oe = host_oe
        if host_val is not None:
            self.host_val = host_val
        if target is not None:
            self.target = target
        self.apply()

    def stop(self):
        self.task.cancel()


_clock = []


async def reset(dut):
    # One clock driver only: a second Clock on clk corrupts the period.
    while _clock:
        _clock.pop().stop()
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.clk.value = 0
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    _clock.append(Clock(dut.clk, 10, unit="us"))
    _clock[0].start()
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)


async def load(dut, pads, words):
    """Loader on uio[1:0] through the fixture; other host pads keep their values."""
    keep, oe0 = pads.host_val, pads.host_oe & 3
    for index, word in enumerate(words):
        last = index == len(words) - 1
        for code, data in ((0b01, word & 0xFF), (0b10 if last else 0b01, word >> 8)):
            dut.ui_in.value = data
            pads.drive(host_oe=pads.host_oe | 0b11, host_val=(keep & ~3) | code)
            await clock_edge(dut)
            pads.drive(host_val=keep & ~3)
            await clock_edge(dut)
    # Give uio[1:0] back to whatever drove them before the load.
    pads.drive(host_oe=(pads.host_oe & ~3) | oe0, host_val=keep)


def bit(v, i):
    return (int(v) >> i) & 1


def i2c_line_times(rows):
    """Shortest times in clocks of a controller run, rows = (SDA, SCL) per clock: SCL low, SCL high of the data bits, SDA
    stable before an SCL rise, SDA fall to SCL fall at a START."""
    m = {k: 10 ** 9 for k in ("low", "high", "setup", "start")}
    n, sda, edge = None, 0, 0
    for i in range(1, len(rows)):
        (ps, pc), (s, c) = rows[i - 1], rows[i]
        if s != ps:
            sda = i
            if c and pc:
                n = None if s else 0  # STOP, START
        if c and not pc and n is not None:
            n += 1
            m["low"], m["setup"] = min(m["low"], i - edge), min(m["setup"], i - sda)
        if pc and not c and n is not None:
            if n == 0:
                m["start"] = min(m["start"], i - sda)
            elif n % 9:
                m["high"] = min(m["high"], i - edge)
        if c != pc:
            edge = i
    return m


@cocotb.test()
async def test_i2c_write_wired(dut):
    """i2c_write.asm on the wired-AND fixture: no pad drives high, no contention."""
    await reset(dut)
    sda, scl = 2, 3
    pads = Pads(dut, od=(1 << sda) | (1 << scl))
    await load(dut, pads, assemble((ASM / "i2c_write.asm").read_text()))

    bits, byte_bits, bytes_done = [], 0, 0
    prev = (1, 1)
    saw_start = saw_stop = ack_phase = False
    sampled = None
    stretch = stretched = 0
    lines = []
    for _ in range(4000):
        bus = int(dut.uio_in.value)
        s, c = bit(bus, sda), bit(bus, scl)
        lines.append((s, c))
        if prev == (1, 1) and (s, c) == (0, 1):
            saw_start = True
        if saw_start and prev == (0, 1) and (s, c) == (1, 1):
            saw_stop = True
        if prev[1] == 0 and c == 1 and saw_start and not saw_stop and not ack_phase:
            if byte_bits < 8:
                sampled = s
            else:
                ack_phase = True
        if prev[1] == 1 and c == 0:
            if ack_phase:
                ack_phase, byte_bits = False, 0
                bytes_done += 1
            elif sampled is not None:
                bits.append(sampled)
                sampled = None
                byte_bits += 1
                if byte_bits == 8 and bytes_done == 0:
                    stretch = 250
        if stretch and c == 0 and not bit(dut.uio_oe.value, scl):
            stretched += 1
        prev = (s, c)
        ack = ack_phase or byte_bits == 8
        pads.drive(target=0xFF & ~((ack << sda) | ((stretch > 0) << scl)))
        stretch = max(0, stretch - 1)
        await clock_edge(dut)
        if saw_stop and bytes_done >= 2:
            break
    pads.stop()
    want = [(b >> i) & 1 for b in (0xA0, 0xB1) for i in range(7, -1, -1)]
    assert saw_start and saw_stop, f"start={saw_start} stop={saw_stop}"
    assert bits == want, f"I2C bits {bits}"
    assert bytes_done == 2 and stretched == 238, f"bytes={bytes_done} stretched={stretched}"  # 250 - PHASE - SETUP
    m = i2c_line_times(lines)  # the listing: PHASE = 8, SETUP = 4, every SCL low = both
    assert m["low"] >= 12 and m["high"] >= 8 and m["setup"] >= 4 and m["start"] >= 8, m


async def start(dut, src, od=0, host_oe=0, host_val=0, extra=None, target=0xFF):
    """Reset, load `src` (asm text; `extra` may edit the words), return the fixture.

    host_oe/host_val/target are on the pads from reset, before and during the load."""
    await reset(dut)
    pads = Pads(dut, od=od)
    pads.drive(host_oe=host_oe, host_val=host_val, target=target)
    words = asm(src) if extra is None else extra(asm(src))
    await load(dut, pads, words)
    return pads


def asm(src):
    return assemble(src)


async def trace(dut, cycles):
    rows = []
    for _ in range(cycles):
        await clock_edge(dut)
        rows.append((int(dut.uo_out.value), int(dut.uio_out.value), int(dut.uio_oe.value)))
    return rows


def set_host_bit(pads, i, level):
    pads.drive(host_val=(pads.host_val & ~(1 << i)) | (level << i))


async def uart_host_send(pads, i, data, bit_ns, delay_ns):
    """8N1 frames on uio[i], back to back, asynchronous to clk."""
    if delay_ns:
        await Timer(delay_ns, unit="ns")
    for b in data:
        for level in [0] + [(b >> k) & 1 for k in range(8)] + [1]:
            set_host_bit(pads, i, level)
            await Timer(bit_ns, unit="ns")


async def uart_pin_frames(dut, p, bclk, frames, timeout=4000):
    """Decode `frames` 8N1 frames on uo[p] (mid-bit sampling)."""
    got = []
    for _ in range(frames):
        for _ in range(timeout):
            await clock_edge(dut)
            if not bit(dut.uo_out.value, p):
                break
        else:
            raise AssertionError("TX start bit never came")
        for _ in range(bclk // 2):
            await clock_edge(dut)
        assert not bit(dut.uo_out.value, p), "TX start bit too short"
        b = 0
        for k in range(8):
            for _ in range(bclk):
                await clock_edge(dut)
            b |= bit(dut.uo_out.value, p) << k
        for _ in range(bclk):
            await clock_edge(dut)
        assert bit(dut.uo_out.value, p), "TX stop bit low"
        got.append(b)
    return got


CLK_NS = 10_000


class Spy:
    """Clock index of each cycle where cond(dp) holds. Inactive in GL."""

    def __init__(self, dut, **conds):
        self.dp = rtl(dut)
        self.hits = {k: [] for k in conds}
        self.dut, self.c = dut, 0
        self.task = cocotb.start_soon(self._run(conds)) if self.dp is not None else None

    async def _run(self, conds):
        c = 0
        while True:
            await RisingEdge(self.dut.clk)
            await ReadOnly()
            c += 1
            self.c = c
            for k, f in conds.items():
                if f(self.dp):
                    self.hits[k].append(c)

    def stop(self):
        if self.task:
            self.task.cancel()


def sig(dp, name):
    return int(getattr(dp, name).value)


async def load_dmem_pads(dut, pads, data):
    for b in data:
        dut.ui_in.value = b
        pads.drive(host_oe=pads.host_oe | 3, host_val=(pads.host_val & ~3) | 3)
        await clock_edge(dut)
        pads.drive(host_val=pads.host_val & ~3)
        await clock_edge(dut)
    pads.drive(host_oe=pads.host_oe & ~3)


SDA, SCL = 2, 3
I2C_OD = (1 << SDA) | (1 << SCL)


class SdaRule:
    """Every chip SDA drive change must see bus SCL low, except at START/Sr/STOP.

    Records (clock, scl, new oe) for changes made while SCL was high."""

    def __init__(self, dut):
        self.dut, self.high, self.c = dut, [], 0
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        prev = bit(self.dut.uio_oe.value, SDA)
        while True:
            await clock_edge(self.dut)
            self.c += 1
            oe = bit(self.dut.uio_oe.value, SDA)
            if oe != prev and bit(self.dut.uio_in.value, SCL):
                self.high.append((self.c, oe))
            prev = oe

    def stop(self):
        self.task.cancel()


class I2CTarget:
    """Bus-level target at 0x50 that answers reads with `data`, stretching SCL."""

    def __init__(self, dut, pads, data, stretch):
        self.dut, self.pads, self.data = dut, pads, list(data)
        self.stretch = dict(stretch)  # event name -> clocks to hold SCL low
        self.state, self.prev = "idle", (1, 1)
        self.starts = self.stops = 0
        self.addrs, self.acks = [], []
        self.sda_low = self.hold = 0
        self.held = 0  # clocks the target held SCL while the chip had released it
        self.task = cocotb.start_soon(self._run())

    def _drive(self):
        self.pads.drive(target=0xFF & ~((self.sda_low << SDA) | ((self.hold > 0) << SCL)))

    def _present(self):
        self.sda_low = 1 - ((self.byte >> self.tb) & 1)

    def _stretch(self, name):
        self.hold = self.stretch.pop(name, 0)

    async def _run(self):
        while True:
            await clock_edge(self.dut)
            bus = int(self.dut.uio_in.value)
            sda, scl = bit(bus, SDA), bit(bus, SCL)
            psda, pscl = self.prev
            if self.hold:
                self.hold -= 1
                if not bit(self.dut.uio_oe.value, SCL):
                    self.held += 1
            if pscl and scl and psda and not sda:
                self.starts += 1
                self.state, self.bits, self.sh, self.sda_low = "addr", 0, 0, 0
            elif pscl and scl and not psda and sda:
                self.stops += 1
                self.state, self.sda_low = "idle", 0
            elif not pscl and scl:  # SCL rise
                if self.state == "addr":
                    self.sh, self.bits = (self.sh << 1) | sda, self.bits + 1
                elif self.state == "rx_ack":
                    self.acks.append(sda)
            elif pscl and not scl:  # SCL fall
                if self.state == "addr" and self.bits == 8:
                    self.addrs.append(self.sh)
                    if self.sh >> 1 == 0x50:
                        self.sda_low, self.state = 1, "ack_addr"
                    else:
                        self.state = "idle"
                elif self.state == "ack_addr":
                    self.sda_low = 0
                    if self.addrs[-1] & 1:
                        self.byte, self.tb, self.state = self.data.pop(0), 7, "tx"
                        self._present()
                        self._stretch("first")
                    else:
                        self.state = "idle"
                elif self.state == "tx":
                    if self.tb == 0:
                        self.sda_low, self.state = 0, "rx_ack"
                    else:
                        self.tb -= 1
                        self._present()
                        if self.tb == 3:
                            self._stretch("mid")
                elif self.state == "rx_ack":
                    if self.acks[-1] == 0:
                        self.byte, self.tb, self.state = self.data.pop(0), 7, "tx"
                        self._present()
                    else:
                        self.state = "idle"
            self.prev = (sda, scl)
            self._drive()

    def stop(self):
        self.task.cancel()


class I2CController:
    """Bus-level controller: SCL low L clocks, high H clocks, honours stretching.

    A write bit changes SDA `hold` clocks after the SCL fall (default L // 2)."""

    def __init__(self, dut, pads, low, high, hold=None):
        self.dut, self.pads, self.L, self.H = dut, pads, low, high
        self.hold = low // 2 if hold is None else hold
        self.sda_rel = self.scl_rel = 1
        self.stretched = 0

    def _set(self, sda=None, scl=None):
        if sda is not None:
            self.sda_rel = sda
        if scl is not None:
            self.scl_rel = scl
        self.pads.drive(target=0xFF & ~(((1 - self.sda_rel) << SDA) | ((1 - self.scl_rel) << SCL)))

    async def _wait(self, n):
        for _ in range(n):
            await clock_edge(self.dut)

    def sda(self):
        return bit(self.dut.uio_in.value, SDA)

    async def _scl_up(self, timeout=5000):
        self._set(scl=1)
        for _ in range(timeout):
            await clock_edge(self.dut)
            if bit(self.dut.uio_in.value, SCL):
                return
            self.stretched += 1
        raise AssertionError("SCL held low too long")

    async def start(self):
        self._set(sda=0)
        await self._wait(self.H)
        self._set(scl=0)

    async def write_bit(self, b):
        await self._wait(self.hold)
        self._set(sda=b)
        await self._wait(self.L - self.hold)
        await self._scl_up()
        await self._wait(self.H)
        self._set(scl=0)

    async def read_bit(self):
        self._set(sda=1)
        await self._wait(self.L)
        await self._scl_up()
        await self._wait(self.H // 2)
        v = self.sda()
        await self._wait(self.H - self.H // 2)
        self._set(scl=0)
        return v

    async def write_byte(self, b):
        for i in range(7, -1, -1):
            await self.write_bit((b >> i) & 1)
        return await self.read_bit()  # 0 = ACK

    async def read_byte(self, ack):
        v = 0
        for _ in range(8):
            v = (v << 1) | await self.read_bit()
        await self.write_bit(0 if ack else 1)
        return v

    async def rstart(self):
        await self._wait(self.L // 2)
        self._set(sda=1)
        await self._wait(self.L - self.L // 2)
        await self._scl_up()
        await self._wait(self.H // 2)
        self._set(sda=0)
        await self._wait(self.H - self.H // 2)
        self._set(scl=0)

    async def stop(self):
        await self._wait(self.L // 2)
        self._set(sda=0)
        await self._wait(self.L - self.L // 2)
        await self._scl_up()
        await self._wait(self.H)
        self._set(sda=1)


def reply_of(d):
    return (d + 0x11) & 0xFF


def burst_data(n, seed):
    return [(seed + 37 * i) & 0xFF for i in range(n)]


async def burst_write(dut, pads, frames, half, hold=None):
    """frames = [(addr, data), ...] joined by repeated STARTs, then STOP.

    data None = read (R/W 1, no data). Data bytes go on the bus also after a NACK.
    Returns the controller and, per frame, the address ACK and data ACKs (0 = ACK)."""
    ctl = I2CController(dut, pads, half, half, hold)
    await ctl._wait(30)  # bus free time
    await ctl.start()
    acks = []
    for i, (addr, data) in enumerate(frames):
        if i:
            await ctl.rstart()
        a = await ctl.write_byte((addr << 1) | (data is None))
        acks.append((a, [await ctl.write_byte(b) for b in data or []]))
    await ctl.stop()
    return ctl, acks


R27_SRC = """
    LDI  R2, 0x11
    LDI  R3, {rd}
    LDI  R1, 4
    LDI  R0, 0xAA
    LDI  R4, 0x44
    LDI  R5, 8
l:
    OUT  R2, R0, R3
    DJNZ R1, l
    PSET R4, 0, R5
    HALT
"""


@cocotb.test()
async def test_r27_timed_op_then_djnz(dut):
    """Baseline ops only: OUT Rd=2/3 + DJNZ R1 with R1=4 gives exactly 4 OUT windows."""
    for rd in (2, 3):
        pads = await start(dut, R27_SRC.format(rd=rd))
        spy = Spy(dut, djnz=lambda dp: sig(dp, "do_one") and (sig(dp, "op_word") >> 12) == 3,
                  out=lambda dp: sig(dp, "do_start") and (sig(dp, "op_word") >> 12) == 2)
        rows = await trace(dut, 120)
        spy.stop()
        pads.stop()
        # 0xAA LSB first = 0,1,0,1,...: every OUT window toggles uo1 from idle high.
        lv = [1] + [bit(r[0], 1) for r in rows]
        edges = sum(1 for x, y in zip(lv, lv[1:]) if x != y)
        assert not bit(rows[-1][0], 4), f"Rd={rd}: program did not reach the marker"
        if spy.dp is not None:
            assert len(spy.hits["out"]) == 4 and len(spy.hits["djnz"]) == 4,                 f"Rd={rd}: OUT starts {len(spy.hits['out'])}, DJNZ commits {len(spy.hits['djnz'])}"
        assert edges == 4, f"Rd={rd}: {edges} OUT windows on uo1, want 4"


CS_B, SCK_B, MOSI_B = 2, 3, 4  # uio bits: CS pin 10, SCK pin 11, MOSI pin 12
SPI_PINS = (1 << CS_B) | (1 << SCK_B) | (1 << MOSI_B)
SPI_SLOW = dict(high=12, low=12, bnd=12, lead=12, lag=1, gap=12)


def wire_bits(data):
    """MSB first, as on the wire."""
    return [(b >> i) & 1 for b in data for i in range(7, -1, -1)]


def spi_frame(data=None, bits=None, cs=True, gap=None, high=None):
    """One CS frame (cs=False: foreign traffic, CS stays high). gap: CS high time before it.
    high: SCK high of every bit of this frame (else the schedule's)."""
    return dict(bits=wire_bits(data) if bits is None else bits, cs=cs, gap=gap, high=high)


class SpiSchedule:
    """Open-loop mode 0 controller schedule in clocks (CPOL=0, CPHA=0, MSB first).

    MOSI changes in the clock of the SCK fall and, for bit 7, of the CS fall (or mosi_setup clocks
    before the first rise). After the last fall of a frame MOSI goes to ~bit0. skew: kinds whose edge
    the sync sees 1 clock late ({"rise", "fall", "bfall", "lastfall", "cs0", "cs1", "mosi"}),
    a random.Random for a seeded random 0/1 skew per edge, or a function (kind, frame, bit) -> bool."""

    def __init__(self, frames, high, low, bnd, lead, lag, gap, bnd_at=None, high_at=None, pre=6, skew=(),
                 mosi_setup=None):
        self.ev, self.widths = [], {k: [] for k in ("high", "low", "bnd", "lead", "lag", "gap", "end", "h0", "h7", "gp")}
        self.skew = skew  # gp: last SCK fall of the frame before -> first rise of this one
        k, ref, cs1, lastfall, fall = pre, None, None, None, None
        for fi, f in enumerate(frames):
            if ref is not None:
                k = ref + (gap if f["gap"] is None else f["gap"])
            bits = f["bits"]
            t0 = self._e(k, CS_B, 0, "cs0", fi) if f["cs"] else None
            if t0 is not None and cs1 is not None:
                self.widths["gap"].append(t0 - cs1)
                self.widths["end"].append(t0 - lastfall)  # last SCK fall -> CS fall
            # lead < 0: the first rise comes before the CS fall. mosi_setup: bit 7 is on MOSI that many
            # clocks before the first rise (else it changes with the CS fall).
            self._e(k if mosi_setup is None else k + lead - mosi_setup, MOSI_B, bits[0], "mosi", fi)
            k += lead
            for i, b in enumerate(bits):
                r = self._e(k, SCK_B, 1, "rise", fi, i)
                if i == 0 and t0 is not None:
                    self.widths["lead"].append(r - t0)
                if i == 0 and fall is not None:
                    self.widths["gp"].append(r - fall[0])
                elif fall is not None:
                    self.widths[fall[1]].append(r - fall[0])
                k += (high_at or {}).get(i, f["high"] or high)
                last = i == len(bits) - 1
                kind = "lastfall" if last else "bfall" if i % 8 == 7 else "fall"
                fall = (self._e(k, SCK_B, 0, kind, fi, i), "bnd" if kind == "bfall" else "low")
                self.widths["high"].append(fall[0] - r)
                if i % 8 in (0, 7):
                    self.widths["h7" if i % 8 == 0 else "h0"].append(fall[0] - r)
                self._e(k, MOSI_B, 1 - b if last else bits[i + 1], "mosi", fi)
                if not last:
                    k += (bnd_at or {}).get(i // 8, bnd) if kind == "bfall" else low
            k += lag
            if f["cs"]:
                cs1, lastfall = self._e(k, CS_B, 1, "cs1", fi), fall[0]
                self.widths["lag"].append(cs1 - fall[0])
            ref = k  # nominal: a skewed edge does not move the next frame
        self.end = k + gap

    def _e(self, k, b, level, kind, frame, bit=None):
        if callable(self.skew):  # skew(kind, frame, bit) -> late by 1 clock?
            s = self.skew(kind, frame, bit)
        else:
            s = self.skew.random() < 0.5 if hasattr(self.skew, "random") else kind in self.skew
        self.ev.append((k + int(s), len(self.ev), b, level))
        return k + int(s)

    def wire(self, pads):
        """Pad changes [(clock, bit, level)] from the pad levels now. Events in one clock: the last wins."""
        lv, out, evs = {b: pads >> b & 1 for b in (CS_B, SCK_B, MOSI_B)}, [], sorted(self.ev)
        for t in sorted({e[0] for e in evs}):
            new = dict(lv)
            for _, _, b, level in (e for e in evs if e[0] == t):
                new[b] = level
            out += [(t, b, new[b]) for b in (CS_B, SCK_B, MOSI_B) if new[b] != lv[b]]
            lv = new
        return out

    def mins(self):
        return {k: min(v) for k, v in self.widths.items() if v}


async def spi_play(dut, pads, sched, guard=True):
    """Drive the schedule 1 ns after each clk rise; a wire monitor samples uio_in at each rise.

    Asserts that the pads changed exactly as scheduled (V2: the widths on the wire are the requested ones).
    Stream guard (RTL): the listing needs one op per clock, so on every clock of the case `issue` is
    high and one op executes. A fetch change that breaks streaming fails here, not as a slower SPI."""
    rows, lost = [int(dut.uio_in.value) & SPI_PINS], []  # row 0: the pads before the first event
    dp = rtl(dut)

    async def monitor():
        while True:
            await RisingEdge(dut.clk)
            await ReadOnly()
            rows.append(int(dut.uio_in.value) & SPI_PINS)
            if guard and dp is not None and not (sig(dp, "issue") and (sig(dp, "do_one") or sig(dp, "do_start"))):
                lost.append(len(rows))
    mon = cocotb.start_soon(monitor())
    want = sched.wire(pads.host_val)
    evs, c, i = sorted(sched.ev), 0, 0
    assert evs[0][0] >= 0, "fixture: an event before clock 0 (raise pre)"
    while c <= sched.end:
        val = pads.host_val
        while i < len(evs) and evs[i][0] == c:
            _, _, b, level = evs[i]
            val = (val & ~(1 << b)) | (level << b)
            i += 1
        pads.drive(host_val=val)
        await clock_edge(dut)
        c += 1
    mon.cancel()
    assert not lost, f"stream guard: no issue or no op on clocks {lost[:8]} of {len(rows)}"
    seen, prev = [], rows[0]
    for t, v in enumerate(rows[1:], 1):
        for b in (CS_B, SCK_B, MOSI_B):
            if (v ^ prev) >> b & 1:
                seen.append((t, b, v >> b & 1))
        prev = v
    assert len(seen) == len(want) and all(
        (s[1], s[2], s[0] - seen[0][0]) == (w[1], w[2], w[0] - want[0][0]) for s, w in zip(seen, want)
    ), "wire monitor: the pads did not change as scheduled"


SPI_SEED = int(os.environ.get("SPI_SEED", "20261218"))


def spi_data(n, seed, head=(0x01, 0xB1, 0x0F, 0xAA, 0x55, 0x80, 0x00, 0xFF)):
    import random
    rng = random.Random(seed)
    return (list(head) + [rng.randrange(256) for _ in range(n)])[:n]


TIMING_SRC = """
    LDI  R3, {rd}
    LDI  R2, 0x11
    LDI  R5, 0x00
    PSET R2, 0, R3
    {op}
    PSET R2, 1, R3
    HALT
"""


def is_start(op):
    return lambda dp: sig(dp, "do_start") and (sig(dp, "op_word") >> 12) == op


@cocotb.test(skip=GL)  # do_start / in_fire are RTL signals
async def test_issue_timing(dut):
    """isa.md claims: a non-timed op after a timed op of Rd costs {1:3, 2:1, 3:0, 4:1, 5:2, 6+:0}
    clocks; LD costs 2 for Rd >= 3, 3 for Rd=2, 4 for Rd=1 (never hidden); IN samples ceil(Rd/2) clocks after issue
    (Rd=1: at issue); INW Rd=1 and Rd=2 are the same; a hidden op after INW Rd=3 is free only
    if the edge is seen 2 or more clocks after the issue."""
    async def gap(op, rd):
        pads = await start(dut, TIMING_SRC.format(rd=rd, op=op))
        spy = Spy(dut, pset=is_start(0x1))
        await trace(dut, 40)
        spy.stop()
        pads.stop()
        a, b = spy.hits["pset"]
        return b - a - rd
    hidden = {rd: await gap("LDI  R4, 7", rd) for rd in range(1, 9)}
    assert hidden == {1: 3, 2: 1, 3: 0, 4: 1, 5: 2, 6: 0, 7: 0, 8: 0}, f"LDI after PSET Rd: {hidden}"
    ld = {rd: await gap("LD   R4, [R5]", rd) for rd in range(1, 7)}
    assert ld == {1: 4, 2: 3, 3: 2, 4: 2, 5: 2, 6: 2}, f"LD after PSET Rd: {ld}"
    for rd in range(1, 8):
        pads = await start(dut, f"    LDI  R3, {rd}\n    LDI  R2, 0xBB\n    IN   R2, R0, R3\n    HALT\n")
        spy = Spy(dut, start=is_start(0x8), fire=lambda dp: sig(dp, "in_fire"))
        await trace(dut, 30)
        spy.stop()
        pads.stop()
        assert spy.hits["fire"][0] - spy.hits["start"][0] == (rd + 1) // 2 * (rd > 1), f"IN Rd={rd}: {spy.hits}"
    # INW on uio3: the pad rises k clocks after the marker PSET starts (the INW issues 2 clocks
    # after it). k=0: the new level is visible at the issue and becomes the reference: no fire.
    res = {}
    for rd in (1, 2, 3, 4):
        for k in (0, 1, 2):
            pads = await start(dut, f"""
    LDI  R3, {rd}
    LDI  R1, 1
    LDI  R2, 0xBB
    LDI  R6, 0x11
    PSET R6, 0, R1
    INW  R2, R7, R3
    LDI  R4, 7
    PSET R6, 1, R1
    HALT
""", host_oe=1 << 3, host_val=0)
            spy = Spy(dut, pset=is_start(0x1), inw=is_start(0x8), fire=lambda dp: sig(dp, "in_fire"))
            for _ in range(80):
                await clock_edge(dut)
                if spy.hits["pset"] and len(spy.hits["pset"]) == 1 and spy.hits["pset"][0] + k == spy.c:
                    pads.drive(host_val=1 << 3)
            spy.stop()
            pads.stop()
            s_, ps = spy.hits["inw"][0], spy.hits["pset"]
            res[(rd, k)] = None if len(ps) < 2 else (spy.hits["fire"][0] - s_, ps[1] - spy.hits["fire"][0])
    # (edge seen D - issue S, next timed op - D)
    assert res[(1, 0)] is None and res[(2, 0)] is None, f"INW caught a level already visible at issue: {res}"
    assert all(res[(1, k)] == res[(2, k)] for k in (1, 2)), f"INW Rd=1 and Rd=2 differ: {res}"
    assert res[(3, 1)] == (1, 5) and res[(3, 2)] == (2, 3) and res[(4, 1)] == (1, 4), f"INW hide: {res}"


TIMING_PRIMER = "    LDI  R1, 2\n    LDI  R6, 0\n    IN   R6, R6, R1\n"  # Rd=2 primer: the stream runs into the PSET


@cocotb.test(skip=GL)  # do_start / issue are RTL signals
async def test_issue_timing_streamed(dut):
    """The cost tables of test_issue_timing with the stream running into the first PSET (measured):
    a non-timed op after a timed op of Rd costs {1:1, 2:0, 3:1, 4:2, 5:0, 6+:0}; LD costs 3 for Rd=1, else 2."""
    async def gap(op, rd):
        pads = await start(dut, TIMING_PRIMER + TIMING_SRC.format(rd=rd, op=op))
        spy = Spy(dut, pset=is_start(0x1), st=lambda dp: sig(dp, "issue") and (sig(dp, "do_one") or sig(dp, "do_start")))
        await trace(dut, 40)
        spy.stop()
        pads.stop()
        a, b = spy.hits["pset"]
        assert a - 1 in spy.hits["st"], f"Rd={rd}: not streaming in the clock before the PSET"
        return b - a - rd
    hidden = {rd: await gap("LDI  R4, 7", rd) for rd in range(1, 9)}
    ld = {rd: await gap("LD   R4, [R5]", rd) for rd in range(1, 7)}
    dut._log.info(f"STREAMED cost: non-timed {hidden}, LD {ld}")
    assert hidden == {1: 1, 2: 0, 3: 1, 4: 2, 5: 0, 6: 0, 7: 0, 8: 0}, f"streamed LDI after PSET Rd: {hidden}"
    assert ld == {1: 3, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2}, f"streamed LD after PSET Rd: {ld}"


FETCH_STREAM_SRC = """
    LDI  R1, 3
    LDI  R2, 0x11
    LDI  R3, 2
    LDI  R4, 1
    LDI  R5, 200
    LDI  R7, 0x88
    LDI  R0, 0
    LDI  R6, 0
{primer}
l:
{op}
    JL   R7, l
"""
STREAM_KEEP = {  # op in a JL loop after the primer: one op per clock
    "JL taken": "    JL   R7, n\nn:", "JL not taken": "    JL   R4, l", "LDI": "    LDI  R6, 9",
    "DJNZ taken": "    DJNZ R5, n\nn:",
    "IN Rd=1": "    IN   R0, R6, R4", "timed Rd=2 then non-timed": "    IN   R0, R6, R3",
    "PSET Rd=1": "    PSET R2, 0, R4", "OUT Rd=1": "    OUT  R2, R6, R4", "REL Rd=1": "    REL  R2, R4",
}
STREAM_START = {  # primers before the LDI loop: each starts the stream
    "IN Rd=2 after LDI": "    IN   R6, R6, R3",
    "IN Rd=2 after PSET Rd=1": "    PSET R2, 0, R4\n    IN   R6, R6, R3",
    "IN Rd=2 deferred after PSET Rd=3": "    PSET R2, 0, R1\n    IN   R6, R6, R3",
    "PSET Rd=2": "    PSET R2, 0, R3",
    # Rd=3 outside a stream also starts it: the primer's stream stops at the first PSET Rd=3, the second
    # PSET Rd=3 runs outside it and starts it again.
    "PSET Rd=3 after a stopped stream": "    IN   R6, R6, R3\n    PSET R2, 0, R1\n    LDI  R6, 9\n    LDI  R6, 9\n"
                                        "    PSET R2, 0, R1",
    "PSET Rd=3, no stream before": "    PSET R2, 0, R1",
}
STREAM_NO_START = {  # a timed op of this Rd outside a stream, then the LDI loop: no stream (1 op per 2 clocks)
    f"PSET Rd={rd}": f"    LDI  R6, {rd}\n    PSET R2, 0, R6" for rd in (1, 4, 5, 6)
}


def in_1x(ws):
    """IN mode 1x (reserved, a no-op): set bit 1 of the loop op (word 9 of FETCH_STREAM_SRC)."""
    assert ws[9] >> 12 == 0x8 and ws[9] & 3 == 0
    return ws[:9] + [ws[9] | 2] + ws[10:]


STREAM_STOP = {
    "LD": "    LD   R6, [R0]", "INW": "    INW  R2, R6, R4", "HALT": "    HALT",
    "timed Rd=2 then timed (deferred)": "    PSET R2, 0, R3\n    PSET R2, 1, R4",
    "timed Rd=3 (hold 2, word buffered)": "    PSET R2, 0, R1",
    "timed Rd=4": "    LDI  R6, 4\n    PSET R2, 0, R6", "timed Rd=6": "    LDI  R6, 6\n    PSET R2, 0, R6",
}
STREAM_AFTER = {  # the primer, then ONE timed op with Rd >= 3, then the LDI loop: does the stream come back?
    f"one PSET Rd={rd}": f"    IN   R6, R6, R3\n    LDI  R6, {rd}\n    PSET R2, 0, R6" for rd in (3, 4, 6)
}


@cocotb.test(skip=GL)  # issue / do_one / do_start are RTL signals
async def test_fetch_stream(dut):
    """isa.md Fetch, streaming: after a timed op with Rd=2 and nothing buffered, every op that issues
    in its own clock keeps one op per clock (JL taken or not, LDI, DJNZ, IN Rd=1,
    PSET/OUT/REL Rd=1, IN mode 1x). INW, LD, HALT, a deferred timed op and a hold >= 2 on a buffered
    word or any timed op with Rd >= 3 stop it, and it does not come back after the hold (a new Rd=2
    primer is needed). No primer: 1 op per 2 clocks. Each STREAM_START primer starts the stream."""
    async def rate(op, primer="    IN   R6, R6, R3", extra=None, spy=None):
        pads = await start(dut, FETCH_STREAM_SRC.format(primer=primer, op=op), host_oe=1 << 3, host_val=0,
                           extra=extra)
        dp = rtl(dut)
        sp = Spy(dut, **spy) if spy else None
        for _ in range(40):
            await clock_edge(dut)
        n = 0
        for _ in range(40):
            await clock_edge(dut)
            n += bool(sig(dp, "issue") and (sig(dp, "do_one") or sig(dp, "do_start")))
        pads.stop()
        if sp:
            sp.stop()
            spy.update(sp.hits)
        return n
    got = {k: await rate(v) for k, v in {**STREAM_KEEP, **STREAM_STOP}.items()}
    got["no primer"] = await rate(STREAM_KEEP["LDI"], primer="")
    got["IN mode 1x"] = await rate("    IN   R0, R6, R4", extra=in_1x)
    start_ = {k: await rate(STREAM_KEEP["LDI"], primer=v) for k, v in STREAM_START.items()}
    after = {k: await rate(STREAM_KEEP["LDI"], primer=v) for k, v in STREAM_AFTER.items()}
    no_start = {k: await rate(STREAM_KEEP["LDI"], primer=v) for k, v in STREAM_NO_START.items()}
    dut._log.info(f"STREAM no start: {no_start}")
    assert all(v == 20 for v in no_start.values()), f"RTL-9: a timed op of Rd 1, 4, 5 or 6 started the stream: {no_start}"
    dut._log.info(f"STREAM ops with issue per 40 clocks: {got}; start: {start_}; after one hold: {after}")
    # NW-4: in the deferred case the IN Rd=2 really starts by do_defer (at the PSET's hold == 1).
    hits = dict(defer_in=lambda dp: sig(dp, "do_defer") and sig(dp, "op_word") >> 12 == 0x8, start_in=is_start(0x8))
    n = await rate(STREAM_KEEP["LDI"], primer=STREAM_START["IN Rd=2 deferred after PSET Rd=3"], spy=hits)
    dut._log.info(f"STREAM deferred primer: {n}/40, IN do_defer at {hits['defer_in']}, IN do_start at {hits['start_in']}")
    assert n == 40 and len(hits["defer_in"]) == 1, f"deferred primer: {n}/40, {hits}"
    assert all(got[k] == 40 for k in list(STREAM_KEEP) + ["IN mode 1x"]), f"stream broken by a keeper: {got}"
    assert all(v == 40 for v in start_.values()), f"a primer did not start the stream: {start_}"
    assert all(got[k] < 40 for k in STREAM_STOP), f"a stopper kept the stream: {got}"
    assert got["no primer"] == 20, f"no primer: {got['no primer']}/40"
    # RTL-8: one timed op with Rd >= 3 stops the stream for good: the loop after it is 1 op per 2 clocks.
    assert all(v == 20 for v in after.values()), f"after one Rd >= 3 hold: {after}"
