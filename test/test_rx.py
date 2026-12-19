# SPDX-License-Identifier: Apache-2.0
"""RX Stage 1 tests (contract v5). All checks are on pins unless noted."""

import os
import re
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import First, ReadOnly, RisingEdge, Timer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "asm"))
from assemble import assemble, strip_comment  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"
GL = os.environ.get("GATES") == "yes"
WINDOW = 64  # every absence check
SERVE_LAT = 4  # v7: request toggle at E0+1 ns -> strobe pad after E4, data after E5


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


# ------------------------------------------------------------------ test 2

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
    for _ in range(4000):
        bus = int(dut.uio_in.value)
        s, c = bit(bus, sda), bit(bus, scl)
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
    assert bytes_done == 2 and stretched >= 5, f"bytes={bytes_done} stretched={stretched}"


# ------------------------------------------------------------------ helpers

Z = 0x88  # JL on uio0: the loader leaves it low, so JL Z always jumps


def pads16(dut):
    """(value, oe) of the 16 pins: uo 0..7 = pin 0..7, uio 0..7 = pin 8..15."""
    return int(dut.uo_out.value) | (int(dut.uio_out.value) << 8), 0xFF | (int(dut.uio_oe.value) << 8)


def pin(dut, p):
    return bit(dut.uo_out.value, p) if p < 8 else bit(dut.uio_out.value, p - 8)


def cfg_lines(um, im, stb, req, rsvd=0):
    return f"""
    LDI  R1, {um}
    LDI  R2, {im}
    LDI  R3, {(stb << 4) | (rsvd << 3) | req}
    HCFG R1, R2, R3
"""


def chunks_of(byte, n):
    """Spec §4.4: chunk c holds bits c*n .. c*n+n-1, LSB-aligned."""
    return [(byte >> (c * n)) & ((1 << n) - 1) for c in range(8 // n)]


class Host:
    """Host side of the pull handshake (§4.4, §4.5)."""

    def __init__(self, dut, pads, mask, stb, req):
        self.dut, self.pads = dut, pads
        self.pins = [p for p in range(16) if (mask >> p) & 1]
        self.n = len(self.pins)
        self.stb, self.req = stb, req
        pads.drive(host_oe=pads.host_oe | (1 << req))

    async def wait_live(self, timeout=200):
        """Host rule: start 3 clocks after the uio strobe pad turns on (C+1), at the end of the 4-clock blank."""
        assert self.stb >= 8, "wait_live needs a uio strobe pad"
        for _ in range(timeout):
            await clock_edge(self.dut)
            if bit(self.dut.uio_oe.value, self.stb - 8):
                break
        else:
            raise AssertionError("strobe pad never turned on (config not valid)")
        for _ in range(3):
            await clock_edge(self.dut)

    def data(self):
        return sum(pin(self.dut, p) << i for i, p in enumerate(self.pins))

    def check_oe(self):
        oe = int(self.dut.uio_oe.value)
        for p in self.pins + [self.stb]:
            if p >= 8:
                assert bit(oe, p - 8), f"owned uio pad {p} not driven"
        assert not bit(oe, self.req), "request pad driven"

    def toggle(self):
        self.pads.drive(host_val=self.pads.host_val ^ (1 << self.req))

    async def chunk(self, timeout=1200, latency=None):
        """Toggle once, wait for the strobe, latch 2 clocks later.

        Returns (data, clocks from the toggle to the strobe edge)."""
        s0, d0 = pin(self.dut, self.stb), self.data()
        self.toggle()
        for k in range(1, timeout + 1):
            await clock_edge(self.dut)
            if pin(self.dut, self.stb) != s0:
                break
        else:
            raise AssertionError(f"no strobe within {timeout} clocks")
        if latency is not None:
            assert k == latency, f"strobe {k} clocks after request, want {latency}"
        assert self.data() == d0, "data changed with the strobe edge"
        await clock_edge(self.dut)
        new = self.data()
        self.check_oe()
        await clock_edge(self.dut)
        assert self.data() == new, "data did not hold"
        return new, k

    async def byte(self, timeout=1200, latency=None):
        got = 0
        for c in range(8 // self.n):
            d, _ = await self.chunk(timeout, latency)
            got |= d << (c * self.n)
        return got

    async def no_strobe(self, toggle=True, window=WINDOW):
        s0 = pin(self.dut, self.stb)
        if toggle:
            self.toggle()
        for _ in range(window):
            await clock_edge(self.dut)
            assert pin(self.dut, self.stb) == s0, "unexpected strobe edge"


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
    """assemble() plus `HRDY Rp` = HCFG word with bit 0 set (Rs, Rd fields 0)."""
    lines = [strip_comment(ln) for ln in src.splitlines()]
    lines = [ln for ln in lines if ln and not ln.endswith(":") and not ln.lower().startswith(".equ")]
    at = [i for i, ln in enumerate(lines) if ln.upper().startswith("HRDY")]
    words = assemble(re.sub(r"(?im)^(\s*)HRDY\s+(R\d)", r"\1HCFG \2, R0, R0", src))
    for i in at:
        assert words[i] >> 12 == 0xB, f"HRDY patch at word {i} hit opcode {words[i] >> 12:#x}"
        words[i] |= 1
    return words


N_READY = 1  # ready pad fall edge minus the last strobe pad edge (RTL plan, Amendment 3)
FCFG = (0x1C4F, 14, 7)  # n=8: uo0..3, uo6, uio2..4; strobe uio6 (pin 14), request uio7
RDY = 13  # ready pin uio5: free with FCFG, GO (uio1) and Z (uio0)
HRDY_ON = 0x80 | RDY


def fill_src(n, tag="f"):
    """n CAPs of R1 = n, n-1, ..., 1 (n=0: 256 CAPs 0, 255, ..., 1). Uses R1 only."""
    return f"    LDI  R1, {n}\n{tag}:\n    CAP  R1\n    DJNZ R1, {tag}\n"


def fill_order(n):
    return [(n - i) % 256 for i in range(n or 256)]


class PinLog:
    """Row c = the 16 pin values (bits 0..15) and uio_oe (bits 16..23) after edge c. Pins only (GL-safe)."""

    def __init__(self, dut):
        self.dut, self.rows = dut, []
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        while True:
            await RisingEdge(self.dut.clk)
            await ReadOnly()
            self.rows.append(pads16(self.dut)[0] | (int(self.dut.uio_oe.value) << 16))

    def now(self):
        return len(self.rows) - 1

    def changes(self, p, after=1):
        r = self.rows
        return [c for c in range(max(after, 1), len(r)) if (r[c] >> p) & 1 != (r[c - 1] >> p) & 1]

    def stop(self):
        self.task.cancel()


async def fast_chunks(host, n, timeout=600):
    """Toggle again on each strobe edge, latch 2 clocks after it. Returns (data list, k list).

    k = clocks from the toggle to the strobe. The host rule allows this: each toggle
    follows the strobe that answered the previous one."""
    dut, data, ks = host.dut, [], []
    s0 = pin(dut, host.stb)
    host.toggle()
    for i in range(n):
        k = 0
        while pin(dut, host.stb) == s0:
            await clock_edge(dut)
            k += 1
            if k == 2 and i:
                data.append(host.data())
            assert k <= timeout, f"chunk {i}: no strobe within {timeout} clocks"
        s0 = pin(dut, host.stb)
        ks.append(k)
        if i < n - 1:
            host.toggle()
    for _ in range(2):
        await clock_edge(dut)
    data.append(host.data())
    return data, ks


async def drain(host, want, timeout=1200, latency=None):
    for i, b in enumerate(want):
        got = await host.byte(timeout, latency)
        assert got == b, f"byte {i}: got {got:#04x}, want {b:#04x}"


async def trace(dut, cycles):
    rows = []
    for _ in range(cycles):
        await clock_edge(dut)
        rows.append((int(dut.uo_out.value), int(dut.uio_out.value), int(dut.uio_oe.value)))
    return rows


# ------------------------------------------------------------------ test 3

UART = (ASM / "uart.asm").read_text(encoding="utf-8")
HIDDEN = ["CAP R7", "SMP R7, R7", "HCFG R7, R7, R7", "LDH"]


def uart_with(slot, op):
    if slot == "loop":
        return UART.replace("    DJNZ R1, loop", f"    {op}\n    DJNZ R1, loop")
    return UART.replace("    LDI  R1, 8", f"    {op}\n    LDI  R1, 8")


@cocotb.test()
async def test_hidden_op_equivalence(dut):
    """CAP/SMP/HCFG(masks 0)/LDH in an LDI slot give the same pins as LDI R7,0."""
    for slot in ("loop", "pset"):
        pads = await start(dut, uart_with(slot, "LDI R7, 0"))
        ref = await trace(dut, 400)
        pads.stop()
        assert any(r[0] != 0xFF for r in ref), "reference never transmitted"
        for op in HIDDEN:
            pads = await start(dut, uart_with(slot, op))
            got = await trace(dut, 400)
            pads.stop()
            for i, (g, r) in enumerate(zip(got, ref)):
                assert g == r, f"{slot}/{op}: cycle {i} pins {g} want {r}"


# ------------------------------------------------------------------ test 4

def store_prog(um, im, stb, req, data):
    src = cfg_lines(um, im, stb, req) + "    LDI R6, 0x77\n"
    for i, b in enumerate(data):
        src += f"    LDI R4, {b}\n    CAP R4\nw{i}:\n    JL R6, w{i}\n"
    return src + "    HALT\n"


HS_CASES = [
    # (name, n, mask, strobe pin, request uio index)
    ("uo1", 1, 0x0008, 14, 7),
    ("uo2", 2, 0x000C, 14, 7),
    ("uo4", 4, 0x000F, 14, 7),
    ("uo8", 8, 0x00FF, 14, 7),
    ("uio1", 1, 0x0800, 4, 7),
    ("uio2", 2, 0x0C00, 4, 7),
    ("uio4", 4, 0x3C00, 4, 7),
    ("mix2", 2, 0x1002, 0, 7),
    ("mix4", 4, 0x8421, 1, 3),
    ("mix8", 8, 0x3C0F, 7, 6),
]
VECTORS = {1: [0x55], 2: [0xCC], 4: [0xF0], 8: [0xA5, 0x5A]}


@cocotb.test()
async def test_handshake(dut):
    """n=1/2/4/8 on uo, uio and mixed pins; strobe 1 clock before data; latency SERVE_LAT."""
    for name, n, mask, stb, req in HS_CASES:
        data = VECTORS[n] + [0xB1]
        pads = await start(dut, store_prog(mask & 0xFF, mask >> 8, stb, req, data))
        host = Host(dut, pads, mask, stb, req)
        for _ in range(40):  # program reaches its first JL loop
            await clock_edge(dut)
        dp = rtl(dut)
        if dp is not None:
            assert int(dp.rxp_v.value) == 1 and int(dp.hr_blank.value) == 0, "byte not ready"
        for i, b in enumerate(data):
            got = []
            for c in range(8 // n):
                # The first chunk of a later byte may wait for the program's CAP.
                d, _ = await host.chunk(latency=None if (i and not c) else SERVE_LAT)
                got.append(d)
            assert got == chunks_of(b, n), f"{name}: byte {b:#04x} chunks {got}"
            if name == "mix4" and b == 0xB1:
                # Hand-derived: pins {0,5,10,15}: chunk0 = 1,0,0,0; chunk1 = 1,1,0,1.
                assert got == [0b0001, 0b1011], f"mix4 0xB1 chunks {got}"
        v, oe = pads16(dut)
        free = ~(mask | (1 << stb) | (1 << (8 + req))) & 0xFFFF
        assert v & free & 0xFF == 0xFF & free, f"{name}: core uo pins changed"
        assert (oe >> 8) & (free >> 8) == 0, f"{name}: free uio pad driven"
        pads.stop()


# ------------------------------------------------------------------ test 9

ODO_SRC = """
    LDI  R2, {pin}
    LDI  R3, 16
    LDI  R1, 8
    LDI  R5, 0x33
    LDI  R0, {byte}
    LDH
    PSET R5, 0, R3
l:
    {op}
    DJNZ R1, l
    PSET R5, 1, R3
    HALT
"""


async def odo_run(dut, op, pin_, byte, ui=0):
    od = 1 << (pin_ & 7) if pin_ & 8 and op.startswith("ODO") else 0
    pads = await start(dut, ODO_SRC.format(pin=pin_, byte=byte, op=op), od=od)
    dut.ui_in.value = ui  # stable well before LDH (6 words later)
    rows = await trace(dut, 260)
    pads.stop()
    s0 = next(i for i, r in enumerate(rows) if not bit(r[0], 3))
    return rows, s0


def marker_rise(rows, s0):
    return next(i for i in range(s0, len(rows)) if bit(rows[i][0], 3)) - s0


@cocotb.test()
async def test_odo(dut):
    """ODO: same hold as OUT, oe = ~txr[7] MSB first, out stays 0, uo pin no-op."""
    rows, s0 = await odo_run(dut, "ODO R2, R3", 0xCC, 0, ui=0xB1)
    want = [0, 1, 0, 0, 1, 1, 1, 0]  # 0xB1 MSB first, inverted (§11.11)
    # Rd=16 keeps the ODO/DJNZ loop gapless (same as uart.asm), so window = hold.
    for k in range(8):
        for c in range(16):
            _, out, oe = rows[s0 + 16 * (k + 1) + c]
            assert bit(oe, 4) == want[k], f"ODO window {k} cycle {c}: oe {bit(oe, 4)}"
            assert not bit(out, 4), "ODO drove high"
    assert marker_rise(rows, s0) == 144, f"ODO loop length {marker_rise(rows, s0)}"

    # ODO 0x55 (oe 1,0,1,0..) vs OUT 0x55 (out 1,0,1,0..): both toggle every op from idle.
    rows_o, so = await odo_run(dut, "ODO R2, R3", 0xCC, 0, ui=0x55)
    rows_t, st = await odo_run(dut, "OUT R2, R0, R3", 0xCC, 0x55)
    eo = [i - so for i in range(1, len(rows_o)) if bit(rows_o[i][2], 4) != bit(rows_o[i - 1][2], 4)]
    et = [i - st for i in range(1, len(rows_t)) if bit(rows_t[i][1], 4) != bit(rows_t[i - 1][1], 4)]
    assert eo == et, f"ODO edges {eo} OUT edges {et}"
    assert marker_rise(rows_o, so) == marker_rise(rows_t, st) == 144

    # ODO on a uo pin: no pin change, same hold.
    rows, s0 = await odo_run(dut, "ODO R2, R3", 0x22, 0, ui=0x00)
    assert all(bit(r[0], 2) for r in rows), "ODO changed a uo pin"
    assert all(r[2] == 0 for r in rows), "ODO on a uo pin touched uio oe"
    assert marker_rise(rows, s0) == 144

    # 1110 and 1111 are no-ops: same trace as two LDIs in their place.
    src = "LDI R5, 0x33\nLDI R3, 5\nPSET R5, 0, R3\nLDI R7, 1\nLDI R7, 1\nPSET R5, 1, R3\nHALT\n"

    def raw(words):
        return words[:3] + [0xE5A5, 0xFFFF] + words[5:]
    pads = await start(dut, src)
    ref = await trace(dut, 40)
    pads.stop()
    pads = await start(dut, src, extra=raw)
    got = await trace(dut, 40)
    pads.stop()
    assert got == ref, "1110/1111 changed the pin trace"


# ------------------------------------------------------------------ UART helpers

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


UDX = (ASM / "uart_duplex.asm").read_text(encoding="utf-8")
UDX_STB, UDX_REQ, UDX_RX = 12, 5, 2


def udx_src(bclk, um, im):
    return (UDX.replace(".equ BIT, 16", f".equ BIT, {bclk}")
               .replace(".equ UMASK, 0xFD", f".equ UMASK, {um}")
               .replace(".equ IOMASK, 0x08", f".equ IOMASK, {im}"))


async def duplex(dut, bclk, um, im, rx, err=0.0, phase=0.37, host_on=True, record=0):
    """Run uart_duplex; return (host bytes, TX frames, unowned-pin trace)."""
    mask = um | (im << 8)
    pads = await start(dut, udx_src(bclk, um, im), host_oe=1 << UDX_RX, host_val=1 << UDX_RX)
    host = Host(dut, pads, mask, UDX_STB, UDX_REQ)
    owned_uo = (mask | (1 << UDX_STB)) & 0xFF
    owned_io = ((mask | (1 << UDX_STB)) >> 8) | (1 << UDX_REQ)
    rows = []

    async def recorder():
        for _ in range(record):
            await clock_edge(dut)
            rows.append((int(dut.uo_out.value) & ~owned_uo & 0xFF,
                         int(dut.uio_out.value) & ~owned_io & 0xFF,
                         int(dut.uio_oe.value) & ~owned_io & 0xFF))
    rec = cocotb.start_soon(recorder())
    await host.wait_live()
    bit_ns = round(bclk * CLK_NS * (1 + err))
    tx = cocotb.start_soon(uart_host_send(pads, UDX_RX, rx, bit_ns, round((40 + phase) * CLK_NS)))
    frames = cocotb.start_soon(uart_pin_frames(dut, 1, bclk, 3, timeout=40 * bclk))
    got = []
    if host_on:
        for _ in rx:
            got.append(await host.byte(timeout=30 * bclk))
    await tx
    tx_frames = await frames
    await rec
    pads.stop()
    return got, tx_frames, rows


CLK_NS = 10_000


# ------------------------------------------------------------------ test 10

def per_byte_clocks(n, op, t_host):
    """§11.10: per chunk = op * ceil((T_host + 5) / op); worst case adds one op."""
    return (8 // n) * op * -(-(t_host + 5) // op) + op


@cocotb.test()
async def test_uart_duplex(dut):
    """Simultaneous TX/RX, independent phases, 16/52/104 clk/bit, +/-3%, host T_host=2."""
    rx = [0x5A, 0xC3, 0x0F, 0xF0]
    cases = [  # (clk/bit, uo mask, uio mask, baud error, phase)
        (16, 0xFD, 0x08, 0.0, 0.37),
        (16, 0xFD, 0x08, +0.03, 0.81),
        (16, 0xFD, 0x08, -0.03, 0.12),
        (52, 0xFD, 0x08, 0.0, 0.55),
        (104, 0xFD, 0x08, +0.03, 0.2),
        (16, 0x01, 0x00, 0.0, 0.63),  # n=1
    ]
    for bclk, um, im, err, phase in cases:
        n = bin(um | (im << 8)).count("1")
        data = rx if bclk < 100 else rx[:2]
        got, frames, _ = await duplex(dut, bclk, um, im, data, err, phase)
        assert got == data, f"B={bclk} n={n} err={err:+}: host read {[hex(b) for b in got]}"
        assert frames == [0xB1] * 3, f"B={bclk}: TX frames {frames}"
        # T_host = 2 (Host.chunk latches 2 clocks after the strobe, then toggles).
        fits = per_byte_clocks(n, bclk, 2) <= 10 * bclk
        assert fits, f"B={bclk} n={n}: formula says overflow, test vector is wrong"
        dp = rtl(dut)
        if dp is not None:
            assert int(dp.rx_ovf.value) == 0, f"B={bclk} n={n}: rx_ovf set"


@cocotb.test()
async def test_duplex_two_run_diff(dut):
    """uart_duplex with and without host requests: unowned pins identical every cycle."""
    rx = [0x5A, 0xC3, 0x0F]
    cycles = 16 * 10 * len(rx) + 400
    _, _, with_host = await duplex(dut, 16, 0xFD, 0x08, rx, record=cycles)
    _, _, without = await duplex(dut, 16, 0xFD, 0x08, rx, host_on=False, record=cycles)
    assert len(with_host) == len(without) == cycles
    for i, (a, b) in enumerate(zip(with_host, without)):
        assert a == b, f"cycle {i}: with host {a} without {b}"


# ------------------------------------------------------------------ test 11

def bitrev(b):
    return int(f"{b:08b}"[::-1], 2)


@cocotb.test()
async def test_spi_duplex(dut):
    """SPI mode 0: 0xB1 out on MOSI and 0x4D in on MISO in the same frame."""
    miso_pin = 2
    pads = await start(dut, (ASM / "spi_duplex.asm").read_text(encoding="utf-8"),
                       host_oe=1 << miso_pin, host_val=0)
    host = Host(dut, pads, 0x0063, 7, 7)
    miso = 0x4D
    mosi_bits, k, prev_sck, cs_seen, rises = [], 0, 0, False, 0
    for _ in range(600):
        await clock_edge(dut)
        uo = int(dut.uo_out.value)
        cs, sck, mosi = bit(uo, 2), bit(uo, 3), bit(uo, 4)
        if not cs and not cs_seen:
            cs_seen = True
            assert not sck, "SCK high when CS fell"
            set_host_bit(pads, miso_pin, (miso >> 7) & 1)
        if cs_seen and not cs:
            if not prev_sck and sck:
                mosi_bits.append(mosi)
                rises += 1
            if prev_sck and not sck and k < 7:
                k += 1
                set_host_bit(pads, miso_pin, (miso >> (7 - k)) & 1)
        prev_sck = sck
        if cs_seen and cs:
            break
    assert cs_seen and rises == 8, f"cs={cs_seen} SCK rises {rises}"
    assert mosi_bits == [(0xB1 >> (7 - i)) & 1 for i in range(8)], f"MOSI {mosi_bits}"
    for _ in range(8):  # CS-high PSET hold ends, core halts
        await clock_edge(dut)
    got = await host.byte(latency=SERVE_LAT)
    assert got == bitrev(miso), f"host read {got:#04x}, want bitrev(0x4D)={bitrev(miso):#04x}"
    pads.stop()


# ------------------------------------------------------------------ spies (RTL only)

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


async def wait_until(dut, cond, timeout, what):
    """Bounded wait: fail after `timeout` clocks."""
    for _ in range(timeout):
        if cond():
            return
        await clock_edge(dut)
    raise AssertionError(f"timeout ({timeout} clocks) waiting for {what}")


async def wait_pin(dut, p, level, timeout=2000):
    for k in range(timeout):
        if pin(dut, p) == level:
            return k
        await clock_edge(dut)
    raise AssertionError(f"pin {p} never reached {level}")


MIX8 = (0x3C0F, 7, 6)  # uo0..3 + uio2..5 (pins 10..13), strobe uo7, request uio6


# ------------------------------------------------------------------ test 7

STATUS_SRC = cfg_lines(0x00, 0x3C, 14, 7) + """
    LDI  R6, 0x77
    LDI  R7, 0x66
    LDI  R5, 0x00
    LDI  R3, 4
    LDI  R4, 0xB1
    CAP  R4
    JL   R6, full
    HALT
full:
""" + fill_src(255) + """
    PSET R5, 0, R3
    LDI  R4, 0x4D
    CAP  R4
    JL   R7, ovf
    HALT
ovf:
    LDI  R5, 0x11
    PSET R5, 0, R3
    LDI  R0, 0
    LDI  R1, 7
    LDI  R2, 0x55
    IN   R6, R0, R3
sh:
    IN   R2, R0, R3
    DJNZ R1, sh
    LDI  R2, 0x22
    OUT  R2, R0, R3
    INW  R6, R0, R3
    LDI  R2, 0x33
    PSET R2, 0, R3
    HALT
"""


@cocotb.test(timeout_time=80, timeout_unit="ms")
async def test_status_and_overflow(dut):
    """A39: the 257th byte is dropped, the 256 kept; status pins 7/6 via JL (right after CAP), IN, INW."""
    pads = await start(dut, STATUS_SRC)
    host = Host(dut, pads, 0x3C00, 14, 7)
    await host.wait_live()
    await wait_pin(dut, 2, 0, 2000)  # OUT of the IN-sampled pin-7 level
    uo = int(dut.uo_out.value)
    assert not bit(uo, 0), "JL pin 7 right after CAP did not see the byte"
    assert not bit(uo, 1), "JL pin 6 did not see the overflow"
    assert not bit(uo, 2), "IN pin 7 did not read 0"
    for _ in range(WINDOW):  # INW on pin 7 waits while the byte is unread
        await clock_edge(dut)
        assert bit(dut.uo_out.value, 3), "INW pin 7 finished with the byte unread"
    got = await host.byte(latency=SERVE_LAT)
    assert got == 0xB1, f"first byte {got:#04x}, want 0xb1"
    for _ in range(WINDOW):  # 255 bytes left: INW still waits
        await clock_edge(dut)
        assert bit(dut.uo_out.value, 3), "INW pin 7 finished with bytes unread"
    await drain(host, fill_order(255), latency=SERVE_LAT)
    await wait_pin(dut, 3, 0, 100)  # INW saw pin 7 return to 1
    await host.no_strobe()  # the dropped byte never appears
    pads.stop()


CAPT_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 0x66
    LDI  R4, 0x3C
    REL  R5, R6
    CAP  R4
    JL   R7, ovf
    HALT
ovf:
    LDI  R5, 0x55
    PSET R5, 0, R6
    HALT
"""


CAPT_FULL_SRC = CAPT_SRC.replace("    CAP  R4\n    LDI  R5, 0x44", "    CAP  R4\n" + fill_src(255) + "    LDI  R5, 0x44", 1)


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def test_cap_vs_serve(dut):
    """A33/V42: CAP at E-1, E, E+1 of a last-chunk serve: accepted at count 1, dropped at count 256 (E+2 accepted)."""
    assert CAPT_FULL_SRC != CAPT_SRC
    for full, delta in [(f, d) for f in (False, True) for d in (-1, 0, 1, 2)]:
        pads = await start(dut, CAPT_FULL_SRC if full else CAPT_SRC)
        host = Host(dut, pads, *MIX8)
        spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), cap=lambda dp: sig(dp, "cap_cmt"))
        await wait_pin(dut, 4, 0, 2000)  # REL marker: S
        # REL Rd=16 commits the hidden CAP at S+15; a toggle at X+1ns serves at X+3.
        for _ in range(12 - delta):
            await clock_edge(dut)
        d, k = await host.chunk(latency=SERVE_LAT)
        assert d == 0xA5, f"delta {delta}: data at E+1 {d:#04x}, want the old byte"
        spy.stop()
        if spy.dp is not None:
            got = spy.hits["cap"][-1] - spy.hits["serve"][-1]
            assert got == delta, f"CAP at E{got:+}, test wanted E{delta:+}"
        for _ in range(30):
            await clock_edge(dut)
        dropped = not bit(dut.uo_out.value, 5)
        assert dropped == (full and delta <= 1), f"full={full} delta {delta}: rx_ovf via JL pin 6 = {dropped}"
        if full:
            await drain(host, fill_order(255), latency=SERVE_LAT)
        if dropped:
            await host.no_strobe()
        else:
            d, _ = await host.chunk(latency=SERVE_LAT)
            assert d == 0x3C, f"full={full} delta {delta}: last byte {d:#04x}"
            await host.no_strobe()
        pads.stop()


TIE_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R1, 0x0F
    LDI  R2, 2
    SMP  R1, R2
    LDI  R5, 0x44
    LDI  R6, 40
    LDI  R7, 0x66
    LDI  R4, 0x3C
    REL  R5, R6
    CAP  R4
    JL   R7, ovf
    HALT
ovf:
    LDI  R5, 0x55
    PSET R5, 0, R6
    HALT
"""


TIE_HELD_SRC = TIE_SRC.replace("    LDI  R5, 0x44\n", "    LDI  R5, 0x11\n    CAP  R5\n    LDI  R5, 0x44\n", 1)


@cocotb.test(timeout_time=30, timeout_unit="ms")
async def test_cap_sampler_tie(dut):
    """Sampler and CAP in the same clock: the sampler byte wins, CAP sets rx_ovf. Also at count 1 (V90)."""
    assert TIE_HELD_SRC != TIE_SRC
    for held in (False, True):
        await tie_case(dut, held)


async def tie_case(dut, held):
    rx = 7
    pads = await start(dut, TIE_HELD_SRC if held else TIE_SRC, host_oe=1 << rx, host_val=1 << rx)
    host = Host(dut, pads, *MIX8)
    spy = Spy(dut, fire=lambda dp: sig(dp, "smp_fire"), cap=lambda dp: sig(dp, "cap_cmt"))
    await wait_pin(dut, 4, 0, 200)  # S; CAP commits at S+39
    # Start bit at X+1ns: E = X+2, 8th sample (B=2, half=1) at E+1+16 = X+19 -> X = S+20.
    for _ in range(20):
        await clock_edge(dut)
    byte = 0x96
    set_host_bit(pads, rx, 0)
    for k in range(8):
        for _ in range(2):
            await clock_edge(dut)
            set_host_bit(pads, rx, (byte >> k) & 1)
    await clock_edge(dut)
    set_host_bit(pads, rx, 1)
    for _ in range(80):  # the JL-ovf path holds a PSET of 40; let it end
        await clock_edge(dut)
    spy.stop()
    if spy.dp is not None:
        assert spy.hits["fire"] and spy.hits["fire"][0] in spy.hits["cap"], \
            f"no tie: fire {spy.hits['fire']} cap {spy.hits['cap']}"
    assert not bit(dut.uo_out.value, 5), "CAP in the tie did not set rx_ovf"
    if held:
        assert await host.byte(latency=SERVE_LAT) == 0x11, "held byte not first"
    got = await host.byte(latency=SERVE_LAT)
    assert got == byte, f"tie kept {got:#04x}, want the sampler byte {byte:#04x}"
    await host.no_strobe()  # the CAP byte 0x3c was dropped
    pads.stop()


FWD_BODY = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R6, 0x66
    LDI  R4, 0x44
    LDI  R7, 4
    LDI  R0, 0
    LDI  R1, 7
    LDI  R2, 0xFF
    LDI  R3, 16
l:
    IN   R2, R0, R3
    DJNZ R1, l
    {rd}
    IN   R2, R0, R3
    {mid}
    CAP  R0
    JL   R6, bad
    HALT
bad:
    PSET R4, 0, R7
    HALT
"""
STREAM_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R2, 0x55
    LDI  R3, 3
    LDI  R5, 0
    LD   R0, [R5]
""" + "    OUTM R2, R0, R3\n" * 8 + """
    CAP  R0
    HALT
"""


@cocotb.test()
async def test_cap_forwarding(dut):
    """IN Rd=2/3 then CAP gets the full byte; each CAP forwarding branch fires."""
    branches = {"fire": 0, "wr": 0, "refill": 0}
    conds = dict(
        fire=lambda dp: sig(dp, "cap_cmt") and sig(dp, "in_fire")
        and sig(dp, "in_fire_rs") == (sig(dp, "op_word") >> 8) & 7,
        wr=lambda dp: sig(dp, "cap_cmt") and sig(dp, "in_wr_v")
        and sig(dp, "in_rs") == (sig(dp, "op_word") >> 8) & 7,
        refill=lambda dp: sig(dp, "cap_cmt") and sig(dp, "refill_pend")
        and sig(dp, "stream_rs") == (sig(dp, "op_word") >> 8) & 7,
        cap=lambda dp: sig(dp, "cap_cmt"),
    )
    branches["cap"] = 0
    rx = 7  # uio7 = pin 15, held high: 8 INs from R0=0 give 0xFF only with the last bit
    for rd in ("LDI R3, 2", "LDI R3, 3"):
        for mid in ("", "LDI R5, 0x11"):
            pads = await start(dut, FWD_BODY.format(rd=rd, mid=mid), host_oe=1 << rx, host_val=1 << rx)
            host = Host(dut, pads, *MIX8)
            spy = Spy(dut, **conds)
            for _ in range(300):
                await clock_edge(dut)
            spy.stop()
            for k in branches:
                branches[k] += len(spy.hits[k])
            # R27: one CAP word must commit once (a second commit overflows -> JL pin 6).
            assert bit(dut.uo_out.value, 4), f"{rd} mid='{mid}': CAP committed twice (rx_ovf)"
            if spy.dp is not None:
                assert len(spy.hits["cap"]) == 1, f"{rd} mid='{mid}': {len(spy.hits['cap'])} CAP commits"
            got = await host.byte(latency=SERVE_LAT)
            assert got == 0xFF, f"{rd} mid='{mid}': CAP got {got:#04x}, want 0xff"
            await host.no_strobe()  # FIFO: a second commit would be a second byte
            pads.stop()

    # OUTM stream: CAP in the refill clock forwards the dmem byte.
    await reset(dut)
    pads = Pads(dut)
    await load_dmem_pads(dut, pads, [0x11, 0xC6])
    for _ in range(3):
        await clock_edge(dut)
    spy = Spy(dut, **conds)
    await load(dut, pads, assemble(STREAM_SRC))
    host = Host(dut, pads, *MIX8)
    for _ in range(80):
        await clock_edge(dut)
    spy.stop()
    for k in branches:
        branches[k] += len(spy.hits[k])
    got = await host.byte(latency=SERVE_LAT)
    assert got == 0xC6, f"stream CAP got {got:#04x}, want dmem[1]=0xc6"
    pads.stop()
    if rtl(dut) is not None:
        assert all(v for k, v in branches.items() if k != "cap"), f"forwarding branch hits {branches}"


# ------------------------------------------------------------------ test 8

SMP_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R4, {src}
    LDI  R5, {b}
    SMP  R4, R5
    HALT
"""


def smp_expect(d, b):
    """§11.7: bit k is the level driven at clock X + half + B*(k+1) - 1 (X = start edge)."""
    B = 256 if b == 0 else b
    half = 128 if b == 0 else b >> 1
    return sum(d[half + B * (k + 1) - 1] << k for k in range(8))


@cocotb.test()
async def test_sampler(dut):
    """Sample clocks vs E for B=1,2,16,170,171,255,0; uio and ui_in sources."""
    import random
    rnd = random.Random(0x5A)
    for b, src in [(1, 0x0F), (2, 0x0F), (16, 0x0F), (170, 0x0F), (171, 0x0F),
                   (255, 0x0F), (0, 0x0F), (16, 0x85)]:
        ui = src & 0x80
        idx = src & 7
        B = 256 if b == 0 else b
        length = (128 if b == 0 else b >> 1) + 8 * B + 2
        while True:
            d = [0] + [rnd.randint(0, 1) for _ in range(length)]
            want = smp_expect(d, b)
            # The vector must tell a 1-clock sample shift apart.
            if all(smp_expect(d[s:] + [1] * 4, b) != want for s in (1,)) and \
               smp_expect([1] + d, b) != want:
                break
        if ui:
            pads = await start(dut, SMP_SRC.format(src=src, b=b))
            dut.ui_in.value = 1 << idx

            def drive(level):
                dut.ui_in.value = level << idx
        else:
            pads = await start(dut, SMP_SRC.format(src=src, b=b), host_oe=1 << idx, host_val=1 << idx)

            def drive(level):
                set_host_bit(pads, idx, level)
        host = Host(dut, pads, *MIX8)
        for _ in range(40):
            await clock_edge(dut)
        spy = Spy(dut, cap=lambda dp: sig(dp, "rxp_v"))
        for level in d:
            drive(level)
            await clock_edge(dut)
        drive(1)
        got = await host.byte(timeout=600)
        spy.stop()
        assert got == want, f"B={b} src={src:#x}: got {got:#04x}, want {want:#04x}"
        if spy.dp is not None:
            # Spy clock c is edge X+c. rxp_v is first 1 after the capture edge E+half+8B.
            half = 128 if b == 0 else b >> 1
            assert spy.hits["cap"][:1] == [2 + half + 8 * B], \
                f"B={b}: capture at clock {spy.hits['cap'][:1]}, want E+half+8B = {2 + half + 8 * B}"
        pads.stop()


@cocotb.test()
async def test_sampler_arm(dut):
    """Disarm, re-arm waits for idle, and the sampler runs during INW, hold and HALT."""
    rx = 7
    # Disarm: SMP R0 (R0=0) after arming.
    src = SMP_SRC.format(src=0x0F, b=16).replace("    HALT", "    SMP  R0, R5\n    HALT")
    pads = await start(dut, src, host_oe=1 << rx, host_val=1 << rx)
    host = Host(dut, pads, *MIX8)
    for _ in range(40):
        await clock_edge(dut)
    await uart_host_send(pads, rx, [0x00], 16 * CLK_NS, 0)
    await host.no_strobe()
    pads.stop()

    # Re-arm waits for idle: line stays low after frame 1 (no stop bit).
    pads = await start(dut, SMP_SRC.format(src=0x0F, b=16), host_oe=1 << rx, host_val=1 << rx)
    host = Host(dut, pads, *MIX8)
    for _ in range(40):
        await clock_edge(dut)
    reader = cocotb.start_soon(host.byte())
    for level in [0] + [(0x2C >> k) & 1 for k in range(7)] + [0]:  # bit 7 = 0
        set_host_bit(pads, rx, level)
        await Timer(16 * CLK_NS, unit="ns")
    await Timer(40 * CLK_NS, unit="ns")  # still low: no new frame may start
    set_host_bit(pads, rx, 1)
    assert await reader == 0x2C
    reader = cocotb.start_soon(host.byte())
    await Timer(20 * CLK_NS, unit="ns")
    await uart_host_send(pads, rx, [0xD3], 16 * CLK_NS, 0)
    assert await reader == 0xD3, "re-arm did not wait for idle"
    pads.stop()

    # Runs during INW (wait on pin 9), during a 256-clock PSET hold, and after HALT.
    src = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R4, 0x0F
    LDI  R5, 16
    SMP  R4, R5
    LDI  R1, 0x99
    LDI  R2, 1
    LDI  R6, 0x44
    LDI  R7, 0
    INW  R1, R0, R2
    PSET R6, 0, R7
    HALT
"""
    pads = await start(dut, src, host_oe=1 << rx, host_val=1 << rx)
    pads.drive(host_oe=pads.host_oe | 2, host_val=pads.host_val | 2)  # pin 9 high
    host = Host(dut, pads, *MIX8)
    for _ in range(40):
        await clock_edge(dut)
    await uart_host_send(pads, rx, [0x61], 16 * CLK_NS, 0)  # during INW
    assert bit(dut.uo_out.value, 4), "INW ended early"
    assert await host.byte() == 0x61
    set_host_bit(pads, 1, 0)  # end INW; PSET hold of 256 starts
    await wait_pin(dut, 4, 0, 20)
    await uart_host_send(pads, rx, [0x9E], 16 * CLK_NS, 0)
    assert not bit(dut.uo_out.value, 4), "hold ended before the frame"
    assert await host.byte() == 0x9E
    for _ in range(200):  # HALT
        await clock_edge(dut)
    await uart_host_send(pads, rx, [0x3B], 16 * CLK_NS, 0)
    assert await host.byte() == 0x3B
    pads.stop()


class Edges:
    """Edge index counter, plus the edge indices where uo[p] changed."""

    def __init__(self, dut, p):
        self.dut, self.p, self.c, self.tx = dut, p, 0, []
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        prev = bit(self.dut.uo_out.value, self.p)
        while True:
            await RisingEdge(self.dut.clk)
            await ReadOnly()
            self.c += 1
            v = bit(self.dut.uo_out.value, self.p)
            if v != prev:
                self.tx.append(self.c)
            prev = v

    async def until(self, c):
        while self.c < c:
            await clock_edge(self.dut)

    def stop(self):
        self.task.cancel()


# ------------------------------------------------------------------ test 5

TXB_SRC = cfg_lines(0x00, 0x10, 15, 6) + """
    LDI  R2, 0x11
    LDI  R3, 16
    LDI  R4, 0xC3
    CAP  R4
    LDI  R0, 0x55
    LDI  R4, 0x96
    LDI  R5, 8
    LDI  R6, 1
    LDI  R7, 0
    PSET R2, 0, R3
    LDI  R1, 8
bit:
    OUT  R2, R0, R3
    DJNZ R1, bit
    PSET R2, 1, R3
    CAP  R4
    PSET R2, 0, R7
r1:
    PSET R2, 1, R6
    PSET R2, 0, R6
    DJNZ R5, r1
    LDI  R2, 0xDD
    REL  R2, R7
    IN   R2, R0, R7
    INW  R2, R0, R7
    HALT
"""


@cocotb.test()
async def test_tx_busy(dut):
    """Serve only at TX op boundaries; Rd=1 ops, REL, IN, INW and HALT never block."""
    pads = await start(dut, TXB_SRC, host_oe=1 << 5, host_val=0)
    host = Host(dut, pads, 0x1000, 15, 6)
    ed = Edges(dut, 1)
    await host.wait_live()
    await wait_until(dut, lambda: ed.tx, 400, "the TX frame start")
    s0 = ed.tx[0]  # start bit of the 0x55 frame: ops start at s0 + 16*i
    data = []

    async def req(at, blocked_until=None):
        await ed.until(at)
        t = ed.c
        d, k = await host.chunk(timeout=600)
        data.append(d)
        s = t + k  # strobe edge index
        if blocked_until is None:
            assert k == SERVE_LAT, f"request at {t - s0}: strobe after {k}, want {SERVE_LAT} (not blocked)"
        else:
            # v7: the serve edge is the op start S = blocked_until; the strobe pad moves at S+1.
            assert s == blocked_until + 1, \
                f"request at {t - s0}: strobe at {s - s0}, want the next op start + 1 {blocked_until + 1 - s0}"
            assert s - 1 in ed.tx, f"{s - 1 - s0} is not a TX edge {ed.tx}"
        return s

    for i in range(1, 9):  # mid-hold of each OUT: served at the next op start
        await req(s0 + 16 * i + 5, blocked_until=s0 + 16 * (i + 1))
    await req(s0 + 160 + 20, blocked_until=s0 + 160 + 256)  # Rd=0 PSET
    await req(s0 + 416 + 2)  # inside the Rd=1 burst
    burst_end = s0 + 416
    await wait_until(dut, lambda: ed.c - ed.tx[-1] >= 10, 400, "the end of the Rd=1 burst")
    burst_end = ed.tx[-1]
    await req(burst_end + 20)  # REL Rd=0
    await req(burst_end + 300)  # IN Rd=0
    await req(burst_end + 600)  # INW waiting
    set_host_bit(pads, 5, 1)  # INW sees pin 13 change, then holds 256
    await req(ed.c + 20)
    await req(ed.c + 300)  # HALT
    await req(ed.c + 5)
    ed.stop()
    pads.stop()
    got = [sum(b << i for i, b in enumerate(data[j:j + 8])) for j in (0, 8)]
    assert got == [0xC3, 0x96], f"bytes {[hex(b) for b in got]}"


# ------------------------------------------------------------------ test 6

@cocotb.test()
async def test_hcfg_request_baseline(dut):
    """No false serve: request idling high; request pad core-driven before HCFG."""
    # Request pad held high by the host from reset; uo strobe.
    pads = await start(dut, store_prog(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2], [0x5A]),
                       host_oe=1 << MIX8[2], host_val=1 << MIX8[2])
    host = Host(dut, pads, *MIX8)
    for _ in range(40):  # program reaches HCFG and its JL loop
        await clock_edge(dut)
    await host.no_strobe(toggle=False)
    assert await host.byte(latency=SERVE_LAT) == 0x5A
    pads.stop()

    # Core drives the request pad high before HCFG; the host drives it low once released.
    src = """
    LDI  R1, 0xEE
    LDI  R2, 30
    PSET R1, 1, R2
""" + store_prog(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2], [0xA7])
    pads = await start(dut, src)
    await wait_pin(dut, 14, 1, 100)
    assert bit(dut.uio_oe.value, 6), "core did not drive the request pad"
    await wait_until(dut, lambda: not bit(dut.uio_oe.value, 6), 200, "HCFG to release the request pad")
    pads.drive(host_oe=pads.host_oe | (1 << 6), host_val=pads.host_val & ~(1 << 6))
    host = Host(dut, pads, *MIX8)
    await host.no_strobe(toggle=False)
    assert await host.byte(latency=SERVE_LAT) == 0xA7
    pads.stop()


GO = 0x99  # pin 9 (uio1): the host pulls it low to let the program go on


def go_wait(tag):
    return f"""
    LDI  R6, {GO}
    LDI  R7, {Z}
{tag}:
    JL   R6, {tag}_go
    JL   R7, {tag}
{tag}_go:
"""


@cocotb.test()
async def test_hcfg_mid_byte(dut):
    """HCFG n=1 -> n=4 after chunk 5: same byte again from chunk 0, next byte intact."""
    src = cfg_lines(0x01, 0x00, 15, 6) + """
    LDI  R4, 0xB1
    CAP  R4
""" + go_wait("g") + cfg_lines(0x0F, 0x00, 15, 6) + """
    LDI  R6, 0x77
w:
    JL   R6, w
    LDI  R4, 0x4D
    CAP  R4
    HALT
"""
    pads = await start(dut, src, host_oe=2, host_val=2)
    host = Host(dut, pads, 0x0001, 15, 6)
    await host.wait_live()
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(5)]
    assert got == chunks_of(0xB1, 1)[:5], f"n=1 chunks {got}"
    set_host_bit(pads, 1, 0)
    host = Host(dut, pads, 0x000F, 15, 6)
    await host.no_strobe(toggle=False)  # same strobe pin: no edge at HCFG
    assert await host.byte(latency=SERVE_LAT) == 0xB1, "HCFG mid-byte did not restart at chunk 0"
    assert await host.byte() == 0x4D
    pads.stop()


INVALID = [
    # (name, smp source or None, uo mask, uio mask, strobe pin, request, rsvd)
    ("popcount3", None, 0x07, 0x00, 15, 6, 0),
    ("strobe_in_mask", None, 0x0F, 0x00, 3, 6, 0),
    ("request_in_mask", None, 0x01, 0x40, 15, 6, 0),
    ("strobe_is_request", None, 0x01, 0x00, 14, 6, 0),
    ("rsvd", None, 0x01, 0x00, 15, 6, 1),
    ("sampler_in_mask", 0x0D, 0x01, 0x20, 15, 6, 0),
    ("sampler_is_strobe", 0x0F, 0x01, 0x00, 15, 6, 0),
]


@cocotb.test()
async def test_hcfg_invalid(dut):
    """Invalid configs leave the path off; pins keep core values."""
    for name, smp, um, im, stb, req, rsvd in INVALID:
        src = ""
        if smp is not None:
            src += f"    LDI R4, {smp}\n    LDI R5, 16\n    SMP R4, R5\n"
        src += cfg_lines(um, im, stb, req, rsvd) + "    LDI R4, 0xFF\n    CAP R4\n    HALT\n"
        pads = await start(dut, src, host_oe=0xA0, host_val=0xA0)  # uio5, uio7 idle high
        host = Host(dut, pads, um | (im << 8), stb, req)
        for _ in range(40):
            await clock_edge(dut)
        await host.no_strobe()
        assert int(dut.uo_out.value) == 0xFF, f"{name}: uo pins left core values"
        assert int(dut.uio_oe.value) == 0, f"{name}: a uio pad is driven"
        pads.stop()

    # Valid, then SMP on a masked uio pad makes it invalid.
    src = cfg_lines(0x01, 0x04, 15, 6) + "    LDI R4, 0xFF\n    CAP R4\n" + go_wait("g") + \
        "    LDI R4, 0x0A\n    LDI R5, 16\n    SMP R4, R5\n    HALT\n"
    pads = await start(dut, src, host_oe=2, host_val=2)
    host = Host(dut, pads, 0x0401, 15, 6)
    await host.wait_live()
    assert (await host.chunk(latency=SERVE_LAT))[0] == 0b11
    set_host_bit(pads, 1, 0)
    for _ in range(30):
        await clock_edge(dut)
    await host.no_strobe()
    assert int(dut.uo_out.value) == 0xFF and int(dut.uio_oe.value) == 0, "SMP did not turn the path off"
    pads.stop()


@cocotb.test()
async def test_hcfg_disable_and_restrobe(dut):
    """Disable restores core pins; owned-pin core writes reappear; strobe baselines."""
    src = cfg_lines(0x0F, 0x00, 15, 6) + """
    LDI  R4, 0xFF
    CAP  R4
    LDI  R5, 0x00
    LDI  R4, 1
    PSET R5, 0, R4
""" + go_wait("g1") + cfg_lines(0x00, 0x3C, 3, 6) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R6, 0x99
g2:
    JL   R6, g2
""" + cfg_lines(0x00, 0x00, 0, 0) + "    HALT\n"
    pads = await start(dut, src, host_oe=2, host_val=2)
    host = Host(dut, pads, 0x000F, 15, 6)
    await host.wait_live()
    assert await host.byte(latency=SERVE_LAT) == 0xFF
    assert pin(dut, 0) == 1, "owned pin shows the core write instead of data"
    # Valid -> valid: the new strobe uo3 was a mask pin at 1. No edge.
    set_host_bit(pads, 1, 0)
    for _ in range(WINDOW):
        await clock_edge(dut)
        assert pin(dut, 3) == 1, "new strobe pin moved at HCFG"
    host = Host(dut, pads, 0x3C00, 3, 6)
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(2)]
    assert got == chunks_of(0xA5, 4), f"second config chunks {got}"
    set_host_bit(pads, 1, 1)  # program leaves g2 and disables the path
    for _ in range(WINDOW):
        await clock_edge(dut)
    assert int(dut.uo_out.value) == 0xFE, f"uo {int(dut.uo_out.value):#04x}, want core 0xfe"
    assert int(dut.uio_oe.value) == 0, "uio pads still driven after disable"
    pads.stop()


@cocotb.test()
async def test_hcfg_vs_serve(dut):
    """HCFG committing on E+1 of a last-chunk serve: the byte is served again from chunk 0."""
    m, stb, req = MIX8
    src = cfg_lines(m & 0xFF, m >> 8, stb, req) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    REL  R5, R6
    HCFG R1, R2, R3
    HALT
"""
    pads = await start(dut, src)
    host = Host(dut, pads, *MIX8)
    spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), hcfg=lambda dp: sig(dp, "hcfg_cmt"))
    await wait_pin(dut, 4, 0, 200)  # S; HCFG commits at S+15 = E+1 -> toggle at S+11
    for _ in range(11):
        await clock_edge(dut)
    d, _ = await host.chunk(latency=SERVE_LAT)
    assert d == 0x00, f"data after a colliding HCFG {d:#04x}, want 0 (hr_dout reset)"
    spy.stop()
    if spy.dp is not None:
        assert spy.hits["hcfg"][-1] - spy.hits["serve"][-1] == 1, "HCFG not on E+1"
    for _ in range(10):
        await clock_edge(dut)
    assert await host.byte(latency=SERVE_LAT) == 0xA5, "byte not served again"
    pads.stop()


@cocotb.test()
async def test_serve_then_hcfg_no_pulse(dut):
    """v7: HCFG at C moves the pads at C+1; serve at C-1 with HCFG at C gives no strobe pulse."""
    m, stb, req = MIX8
    src = cfg_lines(m & 0xFF, m >> 8, stb, req) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    REL  R5, R6
    HCFG R1, R2, R3
    HALT
"""
    pads = await start(dut, src)
    host = Host(dut, pads, *MIX8)
    # Spy index c = the clock that ends at edge c+1, so a commit seen at c is edge C = c+1.
    spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), hcfg=lambda dp: sig(dp, "hcfg_cmt"),
              live=lambda dp: int(dut.uio_oe.value) & (m >> 8) == m >> 8,
              hi=lambda dp: pin(dut, stb) == 1)
    await wait_pin(dut, 4, 0, 200)  # S; HCFG commits at S+15, serve at S+14 = C-1
    for _ in range(11):
        await clock_edge(dut)
    s1 = 1 - pin(dut, stb)
    await host.chunk(latency=SERVE_LAT)
    for _ in range(WINDOW):  # a pulse would put the strobe back at C+1
        assert pin(dut, stb) == s1, "strobe pulse: pad went back after the serve edge"
        await clock_edge(dut)
    spy.stop()
    if spy.dp is not None:
        h = spy.hits["hcfg"]
        assert len(h) == 2, f"HCFG commits {h}, want 2"
        assert h[1] - spy.hits["serve"][-1] == 1, "serve not at C-1"
        # V60: from the serve edge E = C-1 to C+64 the strobe pin changes once, at C.
        c, hi = h[1] + 1, set(spy.hits["hi"])
        changes = [e for e in range(c, c + 65) if (e in hi) != (e - 1 in hi)]
        assert changes == [c], f"strobe changes at edges {[e - c for e in changes]} (rel. C), want [0]"
        # First HCFG at C = h[0]+1: mask uio pads turn on at C+1, not at C.
        assert spy.hits["live"][:1] == [h[0] + 2], \
            f"pads live at edge {spy.hits['live'][:1]}, want C+1 = {h[0] + 2}"
    pads.stop()


async def commit_rows(dut, cycles):
    """Row i = (hcfg_cmt, smp_cmt, uo, uio_out, uio_oe) after edge i. A commit seen in row i is edge C = i+1."""
    dp = rtl(dut)
    rows = []
    for _ in range(cycles):
        await RisingEdge(dut.clk)
        await ReadOnly()
        rows.append((sig(dp, "hcfg_cmt"), sig(dp, "smp_cmt"),
                     int(dut.uo_out.value), int(dut.uio_out.value), int(dut.uio_oe.value)))
    await Timer(1, unit="ns")
    return rows


def commits(rows):
    return [i for i, r in enumerate(rows) if r[0] or r[1]]


V61_CFG = f"""
    LDI  R1, {MIX8[0] & 0xFF}
    LDI  R2, {MIX8[0] >> 8}
    LDI  R3, {(MIX8[1] << 4) | MIX8[2]}
"""


@cocotb.test(skip=GL)  # C comes from hcfg_cmt/smp_cmt: RTL only
async def test_commit_pads_at_c_plus_1(dut):
    """V61: after an HCFG or SMP commit at C the first pad change is at C+1, never at C."""
    # (c) core-driven request pad and (d) uo mask/strobe values on an enabling HCFG.
    src = "    LDI  R1, 0xEE\n    LDI  R2, 1\n    PSET R1, 1, R2\n" + V61_CFG + "    HCFG R1, R2, R3\n    HALT\n"
    pads = await start(dut, src)
    rows = await commit_rows(dut, 40)
    pads.stop()
    (i,) = commits(rows)
    before, at_c, after = rows[i][2:], rows[i + 1][2:], rows[i + 2][2:]
    assert before[2] & 0x40 and before[1] & 0x40, "core did not drive the request pad high"
    assert at_c == before, f"enable: pads changed at C {before} -> {at_c}"
    assert after[0] & 0x0F == 0, f"enable: uo mask pins {after[0]:#04x} at C+1, want hr_dout = 0"
    assert after[0] & 0x80 == before[0] & 0x80, "enable: strobe pin moved"
    assert after[0] | 0x0F == before[0] | 0x0F, "enable: an unowned uo pin moved"
    assert after[2] == 0x3C, f"enable: uio_oe {after[2]:#04x} at C+1, want mask 0x3c, request oe 0"

    # (a) disabling HCFG and (b) invalidating SMP. The host drives the request pad.
    src = V61_CFG + """
    LDI  R4, 0x0A
    LDI  R5, 16
    LDI  R0, 0
    HCFG R1, R2, R3
    LDI  R6, 0
    LDI  R6, 0
    HCFG R0, R0, R0
    LDI  R6, 0
    LDI  R6, 0
    HCFG R1, R2, R3
    LDI  R6, 0
    LDI  R6, 0
    SMP  R4, R5
    HALT
"""
    pads = await start(dut, src)
    Host(dut, pads, *MIX8)
    rows = await commit_rows(dut, 80)
    pads.stop()
    cm = commits(rows)
    assert len(cm) == 4, f"commits at rows {cm}, want 4"
    for name, i, live in (("enable", cm[0], True), ("disable", cm[1], False),
                          ("re-enable", cm[2], True), ("invalidating SMP", cm[3], False)):
        before, at_c, after = rows[i][2:], rows[i + 1][2:], rows[i + 2][2:]
        assert at_c == before, f"{name}: pads changed at C {before} -> {at_c}"
        if live:
            assert after[2] == 0x3C and after[0] & 0x0F == 0, f"{name}: pads at C+1 {after}"
        else:
            assert after[0] == 0xFF and after[2] == 0, f"{name}: pads at C+1 {after}, want core uo 0xff, oe 0"

    # HCFG at C, invalidating SMP at C+1: exactly one live clock (C+1), core again at C+2.
    # Non-timed ops commit 2 clocks apart; behind REL Rd=2 the HCFG commits at hold==1, SMP right after.
    src = V61_CFG + "    LDI  R4, 0x0A\n    LDI  R5, 16\n    LDI  R6, 2\n    LDI  R7, 0x88\n    REL  R7, R6\n" \
        "    HCFG R1, R2, R3\n    SMP  R4, R5\n    HALT\n"
    pads = await start(dut, src)
    Host(dut, pads, *MIX8)  # request pad host-driven: the fixture fails on contention
    rows = await commit_rows(dut, 60)
    pads.stop()
    cm = commits(rows)
    assert len(cm) == 2 and rows[cm[0]][0] and rows[cm[1]][1] and cm[1] == cm[0] + 1, \
        f"want HCFG at C and SMP at C+1, got rows {cm}"
    i = cm[0]
    core = rows[i][2:]
    assert rows[i + 1][2:] == core, "pads changed at C"
    assert rows[i + 2][4] == 0x3C, f"uio_oe {rows[i + 2][4]:#04x} at C+1, want 0x3c"
    assert all(r[2:] == core for r in rows[i + 3:]), "core values not back from C+2 on"
    assert sum(1 for r in rows if r[4]) == 1, "live window is not exactly one clock"


V62_SRC = "    LDI  R4, 0xA5\n    CAP  R4\n" + cfg_lines(0x0F, 0x00, 15, 6) + "    HALT\n"


@cocotb.test()
async def test_blank_boundary(dut):
    """V62: a request synced in the last blank clock (edge C+4) is lost; one clock later it is served.

    A pin toggle at X+1 ns reaches uio_s1 after X+2. The blank absorbs uio_s1 through edge C+4,
    so X = C+1 is lost and X = C+2 is served at SERVE_LAT."""
    for lost in (True, False):
        pads = await start(dut, V62_SRC)
        host = Host(dut, pads, 0x000F, 15, 6)
        spy = Spy(dut, hcfg=lambda dp: sig(dp, "hcfg_cmt"), on=lambda dp: bit(dut.uio_oe.value, 7))
        await wait_until(dut, lambda: bit(dut.uio_oe.value, 7), 100, "the strobe pad to turn on")
        spy.stop()  # now at edge C+1 + 1 ns
        if spy.dp is not None:
            assert spy.hits["hcfg"] == [spy.hits["on"][0] - 2], \
                f"strobe oe on at {spy.hits['on'][:1]}, HCFG row {spy.hits['hcfg']}"
        if lost:
            await host.no_strobe()  # toggle at C+1 + 1 ns
        else:
            await clock_edge(dut)  # toggle at C+2 + 1 ns
            d, _ = await host.chunk(latency=SERVE_LAT)
            assert d == 0x5, f"chunk {d:#x}, want chunk 0 of 0xa5"
        pads.stop()


V63A_SRC = """
    LDI  R4, 0xB1
    CAP  R4
    LDI  R1, 0x01
    LDI  R2, 0x04
    LDI  R3, 0xF6
    HCFG R1, R2, R3
    LDI  R6, 0xBB
    LDI  R7, 0x88
g0:
    JL   R6, g0_go
    JL   R7, g0
g0_go:
    LDI  R4, 0x0A
    LDI  R5, 16
    LDI  R6, 2
    LDI  R7, 0x88
    REL  R7, R6
    HCFG R1, R2, R3
    SMP  R4, R5
""" + go_wait("g") + """
    SMP  R0, R5
    HALT
"""


@cocotb.test()
async def test_revalidate_after_smp(dut):
    """V63(a)/V70: HCFG at C, invalidating SMP at C+1, disarm re-validates: no strobe edge, chunk 0 next.

    One chunk is served first, so hr_stb_q (1) differs from the core value of strobe pin 15 (0)
    when SMP turns the config valid again. The baseline must be the pad value, not hr_stb_q."""
    go0, go = 3, 1  # uio3 (pin 11) releases g0, uio1 (pin 9) releases g; both held high
    pads = await start(dut, V63A_SRC, host_oe=(1 << go0) | (1 << go), host_val=(1 << go0) | (1 << go))
    host = Host(dut, pads, 0x0401, 15, 6)
    await host.wait_live()
    d, _ = await host.chunk(latency=SERVE_LAT)
    assert d == chunks_of(0xB1, 2)[0], f"first chunk {d}"
    assert pin(dut, 15) == 1, "strobe pin not 1 after one serve (core value is 0)"
    spy = Spy(dut, hcfg=lambda dp: sig(dp, "hcfg_cmt"), smp=lambda dp: sig(dp, "smp_cmt"),
              live=lambda dp: bit(dut.uio_oe.value, 2))
    set_host_bit(pads, go0, 0)  # REL, HCFG at C, SMP at C+1; no op writes the strobe pin
    for _ in range(60):
        await clock_edge(dut)
    assert pin(dut, 15) == 0, "strobe pin did not return to its core value 0 while invalid"
    dp = rtl(dut)
    if dp is not None:
        assert sig(dp, "hr_stb_q") == 1, "test setup: hr_stb_q must differ from the core value"
    set_host_bit(pads, go, 0)  # disarm SMP re-validates
    for _ in range(WINDOW):
        await clock_edge(dut)
        assert pin(dut, 15) == 0, "strobe edge at re-validation"
    spy.stop()
    if spy.dp is not None:
        h, sm, live = spy.hits["hcfg"], spy.hits["smp"], set(spy.hits["live"])
        assert len(h) == 1 and len(sm) == 2 and sm[0] == h[0] + 1, f"HCFG {h} SMP {sm}"
        assert h[0] + 2 in live and h[0] + 3 not in live, "pads not core again at C+2"
        assert min(e for e in live if e > h[0] + 3) == sm[1] + 2, "re-validated pads not live at C'+1"
        assert sig(spy.dp, "hr_valid") == 1, "disarm did not re-validate"
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(4)]
    assert got == chunks_of(0xB1, 2), f"chunks {got}, want chunk 0 first"
    pads.stop()


@cocotb.test()
async def test_serve_on_hcfg_clock(dut):
    """V63(b): serve edge E = HCFG commit C: no strobe, toggle lost; a new toggle gets chunk 0."""
    src = cfg_lines(0x0F, 0x00, 15, 6) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    REL  R5, R6
    HCFG R1, R2, R3
    HALT
"""
    pads = await start(dut, src)
    host = Host(dut, pads, 0x000F, 15, 6)
    spy = Spy(dut, both=lambda dp: sig(dp, "hcfg_cmt") and sig(dp, "hr_serve"))
    await wait_pin(dut, 4, 0, 200)  # S; HCFG commits at S+15
    for _ in range(12):  # toggle at S+12 -> serve edge S+15 = C
        await clock_edge(dut)
    await host.no_strobe()
    spy.stop()
    if spy.dp is not None:
        assert len(spy.hits["both"]) == 1, f"serve and HCFG not in one clock: {spy.hits['both']}"
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(2)]
    assert got == chunks_of(0xA5, 4), f"chunks {got}, want chunk 0 first"
    pads.stop()


OUTM_HOLD_SRC = """
    LDI  R1, {m1}
    LDI  R2, {m2}
    LDI  R3, {sr}
    LDI  R4, 0x55
    LDI  R0, 0x5A
    LDI  R6, {rd}
    OUTM R4, R0, R6
    {op}
    OUTM R4, R0, R6
    OUTM R4, R0, R6
    HALT
"""
GOLDEN = Path(__file__).resolve().parent / "golden"


@cocotb.test()
async def test_hcfg_in_outm_hold(dut):
    """OUTM Rd 2/3 with HCFG at hold==1: unowned pins equal the 663dec1 LDI-version golden.

    GOLDEN_WRITE=1 (run on 663dec1 src) records only the LDI version, then fails."""
    m, stb, req = MIX8
    owned_uo = (m | (1 << stb)) & 0xFF
    owned_io = (m >> 8) | (1 << req)
    write = bool(os.environ.get("GOLDEN_WRITE"))

    def unowned(rows):
        return [(u & ~owned_uo & 0xFF, o & ~owned_io & 0xFF, e & ~owned_io & 0xFF) for u, o, e in rows]
    for rd in (2, 3):
        path = GOLDEN / f"outm_hold_rd{rd}.txt"
        fmt = dict(m1=m & 0xFF, m2=m >> 8, sr=(stb << 4) | req, rd=rd)
        pads = await start(dut, OUTM_HOLD_SRC.format(op="LDI  R7, 0", **fmt))
        ref = await trace(dut, 60)
        pads.stop()
        if write:
            path.write_text("".join(f"{u:02x} {o:02x} {e:02x}\n" for u, o, e in ref), encoding="utf-8")
            continue
        gold = [tuple(int(x, 16) for x in line.split()) for line in path.read_text(encoding="utf-8").splitlines()]
        assert ref == gold, f"Rd={rd}: LDI version differs from the 663dec1 golden"
        pads = await start(dut, OUTM_HOLD_SRC.format(op="HCFG R1, R2, R3", **fmt))
        spy = Spy(dut, h1=lambda dp: sig(dp, "hcfg_cmt") and sig(dp, "hold") == 1,
                  valid=lambda dp: sig(dp, "hr_valid"))
        got = await trace(dut, 60)
        spy.stop()
        pads.stop()
        if spy.dp is not None:
            assert spy.hits["valid"], f"Rd={rd}: HCFG config was not valid"
            if rd == 3:
                assert spy.hits["h1"], "HCFG did not commit at hold==1"
        assert unowned(got) == unowned(gold), f"Rd={rd}: HCFG changed unowned pins vs golden"
    assert not write, "outm_hold goldens written; rerun without GOLDEN_WRITE to check"


@cocotb.test()
async def test_request_on_loader_pins(dut):
    """Request on uio0 or uio1 is served and has no loader effect while running."""
    for req in (0, 1):
        src = cfg_lines(0x01, 0x00, 15, req) + """
    LDI  R4, 0x69
    CAP  R4
    LDI  R6, 0x77
    LDI  R5, 0x44
    LDI  R3, 4
w:
    JL   R6, w
    PSET R5, 0, R3
    HALT
"""
        pads = await start(dut, src)
        imem = dut.DUT.imem if not GL else None
        host = Host(dut, pads, 0x0001, 15, req)
        await host.wait_live()
        assert await host.byte(latency=None) == 0x69
        await wait_pin(dut, 4, 0, 50)  # program kept running after the byte drained
        if imem is not None:
            assert int(imem.wr_addr.value) == len(assemble(src)), "a request toggle wrote imem"
        pads.stop()


# ------------------------------------------------------------------ test 13

RST_SRC = """
    LDI  R6, 0x66
    LDI  R7, 0x77
    LDI  R5, 0x44
    LDI  R3, 4
    JL   R6, bad6
    JL   R7, bad7
""" + cfg_lines(0x0F, 0x00, 15, 6) + """
    LDI  R4, 0xB1
    CAP  R4
""" + fill_src(255) + """
    CAP  R4
    LDI  R0, """ + str(HRDY_ON) + """
    HRDY R0
    LDI  R3, 4
    LDI  R5, 0x66
    JL   R5, ovf
    HALT
ovf:
    PSET R5, 0, R3
    HALT
bad6:
    PSET R5, 0, R3
    HALT
bad7:
    LDI  R5, 0x55
    PSET R5, 0, R3
    HALT
"""


RST2_SRC = RST_SRC.replace("    LDI  R4, 0xB1", "    LDI  R4, 0x4E")  # differs from the stale head 0xb1


@cocotb.test(timeout_time=80, timeout_unit="ms")
async def test_reset(dut):
    """Reset of a full FIFO with rx_ovf and ready on: pads FF/inputs at the first low edge; no false serve;
    status reads 1; ready pad back to core until HRDY (R76)."""
    pads = await start(dut, RST_SRC)
    host = Host(dut, pads, 0x000F, 15, 6)
    await host.wait_live()
    assert int(dut.uo_out.value) & 0x0F == 0, "mask pins should show hr_dout=0"
    await wait_pin(dut, 6, 0, 2000)  # 257th CAP dropped: JL pin 6 marker
    for _ in range(4):  # HRDY commits right before the JL
        await clock_edge(dut)
    assert pin(dut, RDY) == 1 and bit(dut.uio_oe.value, RDY - 8), "ready pad not 1 on a full FIFO"
    d, _ = await host.chunk(latency=SERVE_LAT)
    assert d == 0x1
    dp = rtl(dut)
    if dp is not None:
        assert int(dp.rx_ovf.value) == 1, "257th CAP should overflow"
    # Reset mid-byte (chunk 1 of 2 read). Request pad keeps its toggled level.
    dut.rst_n.value = 0
    await clock_edge(dut)
    assert int(dut.uo_out.value) == 0xFF, "uo not FF at the first reset edge"
    assert int(dut.uio_oe.value) == 0, "uio driven at the first reset edge (strobe)"
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)
    await load(dut, pads, asm(RST2_SRC))
    await host.wait_live()
    assert not bit(dut.uio_oe.value, RDY - 8), "ready pad driven after reset, before HRDY"
    await host.no_strobe(toggle=False)  # no false serve from the old toggle
    for _ in range(10):
        await clock_edge(dut)
    assert pin(dut, 4) == 1 and pin(dut, 5) == 1, "status pin read 0 after reload"
    assert await host.byte(latency=SERVE_LAT) == 0x4E, "byte after restart not the new byte from chunk 0"
    pads.stop()


# ------------------------------------------------------------------ test 12 (I2C)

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


@cocotb.test()
async def test_i2c_read(dut):
    """i2c_read.asm: ACK/NACK, repeated START, stretching, STOP; host reads each byte."""
    data = [0x3C, 0xE7, 0x81]
    pads = await start(dut, (ASM / "i2c_read.asm").read_text(encoding="utf-8"), od=I2C_OD)
    dut.ui_in.value = 0xA1  # address byte for LDH, stable long before it runs
    target = I2CTarget(dut, pads, data + [0x00], {"first": 40, "mid": 25})
    rule = SdaRule(dut)
    host = Host(dut, pads, 0x00FF, 15, 6)
    await host.wait_live()
    got = [await host.byte(timeout=1500) for _ in data]
    for _ in range(200):
        await clock_edge(dut)
    target.stop()
    rule.stop()
    pads.stop()
    assert got == [bitrev(b) for b in data], f"host read {[hex(b) for b in got]}"
    assert target.addrs == [0xA1, 0xA1], f"addresses {[hex(a) for a in target.addrs]}"
    assert target.acks == [0, 1, 1], f"controller ACK/NACK {target.acks}"
    assert target.starts == 2 and target.stops == 1, f"starts {target.starts} stops {target.stops}"
    assert target.held >= 40, f"controller did not wait for the stretch ({target.held})"
    # Chip SDA changes with SCL high: only START (drive), Sr (drive), STOP (release).
    assert [oe for _, oe in rule.high] == [1, 1, 0], f"SDA changed with SCL high: {rule.high}"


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


RT = (ASM / "i2c_target_rt.asm").read_text(encoding="utf-8")
READY = 5


def reply_of(d):
    return (d + 0x11) & 0xFF


async def rt_host(dut, pads, host):
    """Once the target holds SCL low, read D, put the reply on ui_in, pull READY low."""
    await wait_until(dut, lambda: bit(dut.uio_oe.value, SCL), 20000, "the target to hold SCL")
    d = bitrev(await host.byte(timeout=20000))
    dut.ui_in.value = reply_of(d)
    for _ in range(3):  # ui_in stable >= 2 clocks before READY
        await clock_edge(dut)
    set_host_bit(pads, READY, 0)
    return d


async def rt_round(dut, pads, host, d, low, high, pre=0, answer=True, addr=0x50):
    ctl = I2CController(dut, pads, low, high)
    await ctl._wait(30 + pre)  # bus free time; the target is back in its idle poll
    await ctl.start()
    ack = await ctl.write_byte(addr << 1)
    if addr != 0x50:
        await ctl.stop()
        return ack, None, None, ctl
    assert ack == 0, "address (write) not ACKed"
    assert await ctl.write_byte(d) == 0, "data byte not ACKed"
    hosted = cocotb.start_soon(rt_host(dut, pads, host)) if answer else None
    await ctl.rstart()
    assert await ctl.write_byte((addr << 1) | 1) == 0, "address (read) not ACKed"
    r = await ctl.read_byte(ack=False)
    await ctl.stop()
    seen = await hosted if answer else None
    set_host_bit(pads, READY, 1)
    return ack, r, seen, ctl


async def rt_start(dut):
    pads = await start(dut, RT, od=I2C_OD, host_oe=1 << READY, host_val=1 << READY)
    host = Host(dut, pads, 0x00FF, 15, 6)
    await host.wait_live()
    return pads, host


@cocotb.test()
async def test_i2c_target_round_trip(dut):
    """Target round trip: live host reply from the observed byte, before STOP."""
    pads, host = await rt_start(dut)
    rule = SdaRule(dut)
    for d in (0x5C, 0xA3):
        _, r, seen, ctl = await rt_round(dut, pads, host, d, 20, 20)
        assert seen == d, f"host saw {seen:#04x}, controller wrote {d:#04x}"
        assert r == reply_of(d), f"controller read {r:#04x}, want {reply_of(d):#04x}"
        assert ctl.stretched > 0, "target did not stretch SCL for the host reply"
    rule.stop()
    pads.stop()
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test()
async def test_i2c_target_cases(dut):
    """Address mismatch, DJNZ timeout reply 0xFF, JL-race START sweep, 100 kHz at 600 clk/bit."""
    # Address mismatch: NACK and the chip never drives SDA or SCL.
    pads, host = await rt_start(dut)
    rule = SdaRule(dut)
    driven = []

    async def watch():
        while True:
            await clock_edge(dut)
            driven.append(int(dut.uio_oe.value) & I2C_OD)
    w = cocotb.start_soon(watch())
    ack, *_ = await rt_round(dut, pads, host, 0, 20, 20, addr=0x51)
    w.cancel()
    assert ack == 1, "mismatched address was ACKed"
    assert not any(driven), "chip drove SDA/SCL on a mismatched address"
    # Then a matching round trip still works.
    _, r, _, _ = await rt_round(dut, pads, host, 0x42, 20, 20)
    assert r == reply_of(0x42)
    # Timeout: the host never answers -> 0xFF.
    _, r, _, _ = await rt_round(dut, pads, host, 0x17, 20, 20, answer=False)
    assert r == 0xFF, f"timeout reply {r:#04x}, want 0xff"
    await host.byte(timeout=200)  # drain the unanswered byte
    rule.stop()
    pads.stop()
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"

    # JL race: START at 8 phase steps across one idle poll loop.
    for k in range(8):
        pads, host = await rt_start(dut)
        _, r, seen, _ = await rt_round(dut, pads, host, 0x96, 20, 20, pre=k)
        assert (seen, r) == (0x96, reply_of(0x96)), f"phase {k}: seen {seen} reply {r}"
        pads.stop()

    # 100 kHz at 60 MHz: 600 clocks per bit.
    pads, host = await rt_start(dut)
    rule = SdaRule(dut)
    _, r, seen, _ = await rt_round(dut, pads, host, 0xC9, 300, 300)
    rule.stop()
    pads.stop()
    assert (seen, r) == (0xC9, reply_of(0xC9))
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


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


async def burst_start(dut):
    pads = await start(dut, (ASM / "i2c_target_burst.asm").read_text(encoding="utf-8"), od=I2C_OD)
    host = Host(dut, pads, 0x00FF, 15, 6)
    await host.wait_live()
    return pads, host, SdaRule(dut)


async def burst_case(dut, pads, host, frames, half, hold=None, quiet=False):
    """One transfer, then drain. Only 0x50 writes are ACKed and reach the FIFO.

    quiet: the chip must not drive SDA or SCL in this case. Never: SCL drive or stretch."""
    oe = []

    async def watch():
        while True:
            await clock_edge(dut)
            oe.append(int(dut.uio_oe.value) & I2C_OD)
    w = cocotb.start_soon(watch())
    ctl, acks = await burst_write(dut, pads, frames, half, hold)
    ok = [(a, d) for a, d in frames if a == 0x50 and d is not None]
    for (a, d), (aa, da) in zip(frames, acks):
        hit = (a, d) in ok
        assert aa == (not hit), f"address {a:#04x} data {d}: ACK bit {aa}"
        assert da == [int(not hit)] * len(d or []), f"address {a:#04x}: data ACK bits {da}"
    # IN shifts LSB first, so the FIFO holds each wire byte bit-reversed.
    # The FIFO holds 256 bytes; the program ACKs and drops the rest (rx_ovf).
    want = [bitrev(b) for _, d in ok for b in d][:256]
    await drain(host, want, timeout=400)
    w.cancel()
    assert ctl.stretched == 0, f"target stretched SCL for {ctl.stretched} clocks"
    assert not any(v & (1 << SCL) for v in oe), "chip drove SCL"
    assert not (quiet and any(oe)), "chip drove SDA/SCL in a transfer it must ignore"


@cocotb.test(timeout_time=5000, timeout_unit="ms")
async def test_i2c_target_burst(dut):
    """i2c_target_burst.asm: writes of 1, 2, 16, 200 bytes, repeated START, reads, wrong addresses."""
    pads, host, rule = await burst_start(dut)
    for n, seed in ((1, 0x5A), (2, 0xC3), (16, 0x01), (200, 0x96)):
        await burst_case(dut, pads, host, [(0x50, burst_data(n, seed))], 20)
    # Repeated START ends a write; the next frame is decoded again.
    await burst_case(dut, pads, host, [(0x50, [0x12, 0xF0]), (0x50, [0x7E])], 20)
    # Read 0xA1: no ACK, no drive. After a write and Sr: no ACK, only the written byte.
    await burst_case(dut, pads, host, [(0x50, None)], 20, quiet=True)
    await burst_case(dut, pads, host, [(0x50, [0x12]), (0x50, None)], 20)
    # Wrong addresses (0x00 = general call) with data on the bus. 0xA0 in the data
    # is the target write address: an idle target that saw a false START would ACK it.
    for addr in (0x51, 0x10, 0x00):
        await burst_case(dut, pads, host, [(addr, [0xA0, 0x12, 0xCD])], 20, quiet=True)
    # The next byte drained is the next matching write, so the ignored transfers added nothing.
    await burst_case(dut, pads, host, [(0x50, [0x3C])], 20)
    await host.no_strobe()
    rule.stop()
    pads.stop()
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(timeout_time=3000, timeout_unit="ms")
async def test_i2c_target_burst_full(dut):
    """257-byte write, no drain during it: all ACKed, 256 kept in order, the 257th dropped (rx_ovf)."""
    pads, host, rule = await burst_start(dut)
    await burst_case(dut, pads, host, [(0x50, burst_data(257, 0x33))], 20)
    dp = rtl(dut)
    if dp is not None:
        assert int(dp.rx_ovf.value) == 1, "rx_ovf not set by the 257th byte"
    await host.no_strobe()  # the 257th byte never appears
    rule.stop()
    pads.stop()
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(timeout_time=1500, timeout_unit="ms")
async def test_i2c_target_burst_400k(dut):
    """i2c_target_burst.asm at 400 kHz for 60 MHz (SCL low 75, high 75 clocks) and at the
    measured limit (low 11, high 11). Each also with SDA changed on the SCL fall clock (hold 0)."""
    pads, host, rule = await burst_start(dut)
    frames = [(0x50, burst_data(16, 0x2D)), (0x50, [0x80, 0x01, 0xFF, 0x00])]
    for half in (75, 11):
        await burst_case(dut, pads, host, frames, half)
        await burst_case(dut, pads, host, frames, half, hold=0)
    rule.stop()
    pads.stop()
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


# ------------------------------------------------------------------ R27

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


# ------------------------------------------------------------------ R26

R26_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R4, 0x0F
    LDI  R5, 16
    SMP  R4, R5
""" + go_wait("g") + """
    {mid}
    SMP  R4, R5
    HALT
"""


async def uart_clocked(dut, pads, i, byte, bclk):
    """8N1 on uio[i], each level set right after a clock edge (start bit at the current edge)."""
    for level in [0] + [(byte >> k) & 1 for k in range(8)] + [1]:
        set_host_bit(pads, i, level)
        for _ in range(bclk):
            await clock_edge(dut)


@cocotb.test()
async def test_sampler_rearm_mid_byte(dut):
    """R26: SMP (disarm + re-arm, or re-SMP) mid-byte restarts at sample 0."""
    rx = 7
    for mid in ("SMP  R0, R5", ""):
        pads = await start(dut, R26_SRC.format(mid=mid), host_oe=(1 << rx) | 2, host_val=(1 << rx) | 2)
        host = Host(dut, pads, *MIX8)
        for _ in range(40):
            await clock_edge(dut)
        k_at_cmt = Spy(dut, k=lambda dp: sig(dp, "smp_cmt") and sig(dp, "smp_k") != 0)
        set_host_bit(pads, rx, 0)  # start bit, then data bits 1, 0, 1 ...
        for level in (1, 0, 1):
            for _ in range(16):
                await clock_edge(dut)
            set_host_bit(pads, rx, level)
        for _ in range(8):
            await clock_edge(dut)
        set_host_bit(pads, 1, 0)  # program aborts the byte with SMP
        for _ in range(30):
            await clock_edge(dut)
        set_host_bit(pads, rx, 1)
        for _ in range(40):
            await clock_edge(dut)
        k_at_cmt.stop()
        if k_at_cmt.dp is not None:
            assert k_at_cmt.hits["k"], f"mid='{mid}': no SMP commit with a partial byte"
        spy = Spy(dut, cap=lambda dp: sig(dp, "rxp_v"))
        await uart_clocked(dut, pads, rx, 0xB1, 16)
        got = await host.byte(timeout=400)
        spy.stop()
        assert got == 0xB1, f"mid='{mid}': got {got:#04x}, want 0xb1"
        if spy.dp is not None:
            assert spy.hits["cap"][:1] == [2 + 8 + 8 * 16], f"mid='{mid}': capture at {spy.hits['cap'][:1]}, want E+half+8B = 138"
        pads.stop()


# ------------------------------------------------------------------ R28

R28_SRC = cfg_lines(MIX8[0] & 0xFF, MIX8[0] >> 8, MIX8[1], MIX8[2]) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 0x0A
    REL  R5, R6
    SMP  R7, R6
""" + go_wait("g") + """
    SMP  R0, R0
    HCFG R1, R2, R3
    HALT
"""


@cocotb.test()
async def test_serve_vs_invalidating_smp(dut):
    """R28: a serve edge in the clock where SMP makes the config invalid is cancelled."""
    pads = await start(dut, R28_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, *MIX8)
    spy = Spy(dut, hit=lambda dp: sig(dp, "smp_cmt") and sig(dp, "hr_pending") and sig(dp, "rxp_v")
              and not sig(dp, "serve_d") and not sig(dp, "tx_busy"))
    await wait_pin(dut, 4, 0, 200)  # REL marker S; SMP commits at S+15
    for _ in range(12):  # toggle at S+12 -> serve edge E = S+15
        await clock_edge(dut)
    await host.no_strobe()
    spy.stop()
    if spy.dp is not None:
        assert spy.hits["hit"], "serve condition did not fall in the SMP commit clock"
    set_host_bit(pads, 1, 0)  # disarm the sampler, valid HCFG again
    for _ in range(20):
        await clock_edge(dut)
    d, _ = await host.chunk(timeout=200, latency=SERVE_LAT)
    assert d == 0xA5, f"byte after re-enable {d:#04x}, want 0xa5 from chunk 0"
    pads.stop()


# ------------------------------------------------------------------ V29

STATUS6_SRC = cfg_lines(0x00, 0x3C, 14, 7) + """
    LDI  R4, 0x09
    LDI  R2, 16
    SMP  R4, R2
    LDI  R7, 0x66
    LDI  R5, 0x00
    LDI  R3, 4
    LDI  R4, 0xB1
    CAP  R4
""" + fill_src(255) + """
    PSET R5, 0, R3
    INW  R7, R0, R3
    LDI  R5, 0x11
    PSET R5, 0, R3
    LDI  R1, 7
    LDI  R2, 0x55
    IN   R7, R0, R3
sh:
    IN   R2, R0, R3
    DJNZ R1, sh
    LDI  R2, 0x44
    OUT  R2, R0, R3
    HALT
"""


@cocotb.test(timeout_time=80, timeout_unit="ms")
async def test_status_pin6_in_inw(dut):
    """Status pin 6 through INW (waits for the overflow on a full FIFO) and IN (reads 0 after it)."""
    rx = 1  # sampler on uio1 (pin 9), idle high
    pads = await start(dut, STATUS6_SRC, host_oe=1 << rx, host_val=1 << rx)
    host = Host(dut, pads, 0x3C00, 14, 7)
    await host.wait_live()
    await wait_pin(dut, 0, 0, 2000)  # FIFO holds 256; INW on pin 6 now waits
    for _ in range(WINDOW):
        await clock_edge(dut)
        assert bit(dut.uo_out.value, 1), "INW pin 6 finished before any overflow"
    await uart_clocked(dut, pads, rx, 0x5A, 16)  # sampler byte -> dropped, rx_ovf
    await wait_pin(dut, 1, 0, 100)  # INW saw pin 6 go to 0
    await wait_pin(dut, 4, 0, 200)  # IN of pin 6 read 0
    dp = rtl(dut)
    if dp is not None:
        assert int(dp.rx_ovf.value) == 1
    for _ in range(8):  # the OUT hold ends, the core halts
        await clock_edge(dut)
    assert await host.byte(latency=SERVE_LAT) == 0xB1, "first byte not intact"
    await drain(host, fill_order(255), latency=SERVE_LAT)
    await host.no_strobe()  # the sampler byte 0x5a was dropped
    pads.stop()


# ------------------------------------------------------------------ Phase 3: RX FIFO + HRDY (contract v7, A3)

def fcfg():
    m, stb, req = FCFG
    return cfg_lines(m & 0xFF, m >> 8, stb, req)


def hrdy(rp, reg="R0"):
    return f"    LDI  {reg}, {rp}\n    HRDY {reg}\n"


def ready_on(dut):
    return pin(dut, RDY) == 1 and bit(dut.uio_oe.value, RDY - 8) == 1


def fcfg_data(v):
    return sum(((v >> p) & 1) << i for i, p in enumerate(p for p in range(16) if (FCFG[0] >> p) & 1))


FILL_SRC = fcfg() + hrdy(HRDY_ON) + fill_src(0) + """
    LDI  R4, 0xEE
    CAP  R4
    LDI  R7, 0x77
    LDI  R5, 0x44
    LDI  R3, 4
    JL   R7, full
    HALT
full:
    PSET R5, 0, R3
    LDI  R7, 0x66
    JL   R7, ovf
    HALT
ovf:
    LDI  R5, 0x55
    PSET R5, 0, R3
    HALT
"""


@cocotb.test(timeout_time=120, timeout_unit="ms")
async def test_fifo_fill_order(dut):
    """V81: CAP fill gives [0, 255, ..., 1]; the 257th byte is dropped (rx_ovf); at count 256 the ready
    pad is 1 and status pin 7 reads 0; drain with n=8 at SERVE_LAT; ready falls N_READY after the last strobe."""
    pads = await start(dut, FILL_SRC)
    host = Host(dut, pads, *FCFG)
    await wait_pin(dut, 4, 0, 2000)  # JL pin 7 jumped: status 0 with 256 bytes held
    await wait_pin(dut, 5, 0, 50)  # JL pin 6 jumped: the 257th CAP was dropped
    assert ready_on(dut), "ready pad not 1 at count 256"
    for _ in range(8):  # the marker PSET hold (tx_busy) ends
        await clock_edge(dut)
    log = PinLog(dut)
    for i, b in enumerate(fill_order(0)):
        got = await host.byte(latency=SERVE_LAT)
        assert got == b, f"byte {i}: got {got:#04x}, want {b:#04x}"
        if i < 255:
            assert ready_on(dut), f"ready pad low with {255 - i} bytes left"
    log.stop()
    s = log.changes(FCFG[1])[-1]
    r = log.changes(RDY)
    assert r == [s + N_READY], f"ready pad edges {[e - s for e in r]} rel. the last strobe, want [{N_READY}]"
    assert pin(dut, RDY) == 0 and bit(dut.uio_oe.value, RDY - 8), "ready pad not driven 0 when empty"
    await host.no_strobe()  # 0xee was dropped
    pads.stop()


WRAP_SRC = fcfg() + hrdy(HRDY_ON) + fill_src(200) + go_wait("g") + fill_src(0, "f2") + """
    LDI  R5, 0x44
    LDI  R3, 4
    PSET R5, 0, R3
    HALT
"""


@cocotb.test(timeout_time=150, timeout_unit="ms")
async def test_fifo_wraparound(dut):
    """V83: fill/drain 200, then fill/drain 256: the pointers wrap, order holds, ready follows the count."""
    pads = await start(dut, WRAP_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, *FCFG)
    await host.wait_live()
    await drain(host, fill_order(200))
    assert pin(dut, RDY) == 0 and bit(dut.uio_oe.value, RDY - 8), "ready pad not 0 after 200 of 200"
    set_host_bit(pads, 1, 0)
    await wait_pin(dut, 4, 0, 2000)
    assert ready_on(dut), "ready pad not 1 at count 256 after wrap"
    for _ in range(8):  # the marker PSET hold (tx_busy) ends
        await clock_edge(dut)
    await drain(host, fill_order(0), latency=SERVE_LAT)
    assert pin(dut, RDY) == 0, "ready pad not 0 after the wrapped drain"
    await host.no_strobe()
    pads.stop()


EDGE_SRC = fcfg() + hrdy(HRDY_ON) + go_wait("g") + """
    LDI  R5, 0x44
    LDI  R4, 16
    LDI  R3, 0xA5
    REL  R5, R4
    CAP  R3
    HALT
"""


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def test_ready_edges_empty_wait(dut):
    """V80/V84: a request waits on an empty FIFO. CAP at Ec = S+15 (hidden in REL Rd=16 at marker S):
    ready pad rises at Ec+1, strobe at Ec+2, data at Ec+3; ready falls at the last strobe + N_READY."""
    pads = await start(dut, EDGE_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, *FCFG)
    await host.wait_live()
    for _ in range(10):  # HRDY commits after the HCFG
        await clock_edge(dut)
    assert pin(dut, RDY) == 0 and bit(dut.uio_oe.value, RDY - 8), "ready pad not driven 0 on an empty FIFO"
    stb = FCFG[1]
    s0 = pin(dut, stb)
    host.toggle()
    for _ in range(WINDOW):
        await clock_edge(dut)
        assert pin(dut, stb) == s0, "strobe on an empty FIFO"
    log = PinLog(dut)
    spy = Spy(dut, cap=lambda dp: sig(dp, "cap_cmt"))
    set_host_bit(pads, 1, 0)
    await wait_until(dut, lambda: pin(dut, stb) != s0, 100, "the strobe")
    for _ in range(4):
        await clock_edge(dut)
    log.stop()
    spy.stop()
    S = log.changes(4)[0]
    ec = S + 15
    data = [c for c in range(1, len(log.rows)) if fcfg_data(log.rows[c]) != fcfg_data(log.rows[c - 1])]
    assert log.changes(stb) == [ec + 2], f"strobe at {[e - ec for e in log.changes(stb)]} rel. Ec, want [2]"
    assert data[:1] == [ec + 3], f"data at {[e - ec for e in data[:1]]} rel. Ec, want [3]"
    assert log.changes(RDY) == [ec + 1, ec + 2 + N_READY], \
        f"ready edges {[e - ec for e in log.changes(RDY)]} rel. Ec, want [1, {2 + N_READY}]"
    assert host.data() == 0xA5
    if spy.dp is not None:
        assert spy.hits["cap"] == [ec], f"CAP at log edge {spy.hits['cap']}, test wanted Ec = {ec}"
    pads.stop()


HRDY_BAD = [
    # (name, SMP Rp before the config or None, HRDY Rp, op after HRDY)
    ("ready_in_mask", None, 0x80, ""),
    ("ready_is_strobe", None, 0x80 | 14, ""),
    ("ready_is_request", None, 0x80 | 15, ""),
    ("ready_is_sampler", 0x09, 0x80 | 9, ""),
    ("rsvd_bits", None, 0x90 | RDY, ""),
    ("rsvd_bits_disabled", None, 0x10 | RDY, ""),
    # Ready on uo4, then the main HCFG swaps mask pin 6 for pin 4 (n stays 8).
    ("hcfg_onto_ready", None, 0x84, "    LDI  R1, 0x1F\n    HCFG R1, R2, R3\n"),
    ("smp_onto_ready", None, HRDY_ON, f"    LDI  R4, {RDY}\n    LDI  R5, 16\n    SMP  R4, R5\n"),
]


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_hrdy_invalid(dut):
    """V85/R78: HRDY overlap or reserved bits make the config invalid; HCFG and SMP re-check the ready pin."""
    # Control: a legal HRDY keeps the path on and drives the ready pad.
    pads = await start(dut, fcfg() + hrdy(HRDY_ON) + "    LDI R4, 0xFF\n    CAP R4\n    HALT\n",
                       host_oe=2, host_val=2)
    host = Host(dut, pads, *FCFG)
    await host.wait_live()
    for _ in range(10):  # HRDY and CAP commit after the HCFG
        await clock_edge(dut)
    assert ready_on(dut), "legal HRDY: ready pad not 1 with a byte held"
    assert await host.byte(latency=SERVE_LAT) == 0xFF
    pads.stop()
    for name, smp, rp, after in HRDY_BAD:
        src = ""
        if smp is not None:
            src += f"    LDI R4, {smp}\n    LDI R5, 16\n    SMP R4, R5\n"
        src += fcfg() + hrdy(rp) + after + "    LDI R4, 0xFF\n    CAP R4\n    HALT\n"
        dut._log.info(f"test_hrdy_invalid case {name}")
        pads = await start(dut, src, host_oe=2, host_val=2)  # uio1 idle high
        host = Host(dut, pads, *FCFG)
        for _ in range(40):
            await clock_edge(dut)
        await host.no_strobe()
        assert int(dut.uo_out.value) == 0xFF, f"{name}: uo pins left core values"
        assert int(dut.uio_oe.value) == 0, f"{name}: a uio pad is driven"
        pads.stop()


KEEP_SRC = cfg_lines(0x01, 0x00, 14, 7) + """
    LDI  R4, 0xB1
    CAP  R4
""" + go_wait("g") + hrdy(HRDY_ON) + "    HALT\n"


@cocotb.test(timeout_time=30, timeout_unit="ms")
async def test_hrdy_keeps_validity(dut):
    """R72: an HRDY that keeps the config valid does not restart chunking and starts no blank."""
    pads = await start(dut, KEEP_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, 0x0001, 14, 7)
    await host.wait_live()
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(3)]
    set_host_bit(pads, 1, 0)
    await wait_until(dut, lambda: bit(dut.uio_oe.value, RDY - 8), 60, "HRDY to drive the ready pad")
    # Ready pad on = C+1. A restart would blank this toggle and serve chunk 0 again.
    got += [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(5)]
    assert got == chunks_of(0xB1, 1), f"chunks {got}, want {chunks_of(0xB1, 1)}"
    await host.no_strobe()
    pads.stop()


R72_SRC = fcfg() + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 0x80
    REL  R5, R6
    HRDY R7
""" + go_wait("g") + hrdy(HRDY_ON) + "    HALT\n"


@cocotb.test(timeout_time=40, timeout_unit="ms")
async def test_hrdy_invalidate_at_e_and_e1(dut):
    """R72: an invalidating HRDY at the serve edge E cancels the serve; at E+1 it wins over the data edge.
    The byte is not consumed (R73) and a valid HRDY serves it again from chunk 0."""
    stb = FCFG[1]
    for at in (0, 1):  # HRDY commit C = E + at
        pads = await start(dut, R72_SRC, host_oe=2, host_val=2)
        host = Host(dut, pads, *FCFG)
        log = PinLog(dut)
        spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), hrdy=lambda dp: sig(dp, "hrdy_cmt"))
        await wait_pin(dut, 4, 0, 200)  # S; HRDY (ready pin 0 = mask pin) commits at S+15
        for _ in range(12 - at):  # toggle at S+12-at -> E = S+15-at
            await clock_edge(dut)
        host.toggle()
        for _ in range(WINDOW):
            await clock_edge(dut)
        spy.stop()
        S = log.changes(4)[0]
        c = S + 15
        moves = [e - c for e in log.changes(stb, after=S)]
        if at == 0:
            assert moves == [], f"at=E: strobe moved at {moves} rel. C, want no edge"
        else:  # strobe at E+1 = C, then the path is off at C+1 and the pad shows its core value
            assert moves == [0, 1], f"at=E+1: strobe moved at {moves} rel. C, want [0, 1]"
        assert int(dut.uio_oe.value) == 0 and int(dut.uo_out.value) | 0x10 == 0xFF, f"at={at}: path not off"
        if spy.dp is not None:
            assert spy.hits["hrdy"][:1] and spy.hits["hrdy"][0] - spy.hits["serve"][0] == at, \
                f"at={at}: HRDY {spy.hits['hrdy']} serve {spy.hits['serve'][:2]}"
        set_host_bit(pads, 1, 0)  # valid HRDY: validity rises, restart
        await host.wait_live()
        assert ready_on(dut), f"at={at}: ready pad not 1, the byte was consumed"
        assert await host.byte(latency=SERVE_LAT) == 0xA5, f"at={at}: byte not served again from chunk 0"
        await host.no_strobe()
        log.stop()
        pads.stop()


R73_SRC = fcfg() + hrdy(HRDY_ON) + """
    LDI  R4, 0xA5
    CAP  R4
    LDI  R4, 0x3C
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    REL  R5, R6
    HCFG R1, R2, R3
    HALT
"""


@cocotb.test(timeout_time=30, timeout_unit="ms")
async def test_restart_never_decrements(dut):
    """R73: an HCFG restart on the data edge E+1 of a last chunk consumes nothing: A again, then B, then empty."""
    pads = await start(dut, R73_SRC)
    host = Host(dut, pads, *FCFG)
    spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), hcfg=lambda dp: sig(dp, "hcfg_cmt"))
    await wait_pin(dut, 4, 0, 200)  # S; HCFG commits at S+15 = E+1 -> toggle at S+11
    for _ in range(11):
        await clock_edge(dut)
    d, _ = await host.chunk(latency=SERVE_LAT)
    assert d == 0x00, f"data after a colliding HCFG {d:#04x}, want 0 (hr_dout reset)"
    spy.stop()
    if spy.dp is not None:
        assert spy.hits["hcfg"][-1] - spy.hits["serve"][-1] == 1, "HCFG not on E+1"
    for _ in range(10):
        await clock_edge(dut)
    assert await host.byte(latency=SERVE_LAT) == 0xA5, "A not served again"
    assert ready_on(dut), "ready pad 0 with B still held: the restart consumed a byte"
    assert await host.byte(latency=SERVE_LAT) == 0x3C, "B lost"
    await clock_edge(dut)
    assert pin(dut, RDY) == 0, "ready pad 1 on an empty FIFO"
    await host.no_strobe()
    pads.stop()


R70_SRC = fcfg() + hrdy(HRDY_ON) + fill_src(255) + go_wait("g") + """
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 2
    LDI  R3, 0xAA
    LDI  R4, 0xBB
    REL  R5, R6
    REL  R5, R7
    CAP  R3
    CAP  R4
    HALT
"""


@cocotb.test(timeout_time=80, timeout_unit="ms")
async def test_sram_full_no_deadlock(dut):
    """R70/A42/V86: CAPs at X and X+1 of a last-chunk drain at count 255 put 256 bytes in the SRAM
    (wr_ptr == rd_ptr, head empty). The refill still runs: next strobe at X+6 (2 clocks blocked by stg
    writes), then the rest in order at SERVE_LAT."""
    pads = await start(dut, R70_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, *FCFG)
    await host.wait_live()
    for _ in range(1300):  # 255 CAP/DJNZ loops of 4 clocks
        await clock_edge(dut)
    assert ready_on(dut)
    spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), cap=lambda dp: sig(dp, "cap_cmt"),
              full=lambda dp: sig(dp, "count") == 256 and not sig(dp, "rxp_v") and not sig(dp, "stg_v")
              and not sig(dp, "rd_pend") and sig(dp, "wr_ptr") == sig(dp, "rd_ptr"))
    set_host_bit(pads, 1, 0)
    await wait_pin(dut, 4, 0, 100)  # S; REL Rd=2 at S+16, CAPs at S+18 = X and S+19 (spy-checked)
    for _ in range(14):  # toggle at S+14 -> E = S+17
        await clock_edge(dut)
    want = fill_order(255) + [0xAA, 0xBB]
    data, ks = await fast_chunks(host, len(want))
    spy.stop()
    assert data == want, f"order broken at {[i for i, (a, b) in enumerate(zip(data, want)) if a != b][:3]}"
    assert ks[:2] == [SERVE_LAT, SERVE_LAT + 2], f"strobe latencies {ks[:3]}, want X+4 then X+6"
    assert set(ks[2:]) == {SERVE_LAT}, f"later latencies {sorted(set(ks[2:]))}"
    if spy.dp is not None:
        e = spy.hits["serve"][0]
        assert spy.hits["cap"] == [e + 1, e + 2], f"CAPs {spy.hits['cap']} rel. E={e}, want E+1, E+2"
        assert spy.hits["full"], "SRAM never held 256 with the head empty: test is vacuous"
    await clock_edge(dut)
    assert pin(dut, RDY) == 0
    await host.no_strobe()
    pads.stop()


CC_SRC = fcfg() + """
    LDI  R4, 0x11
    CAP  R4
{fill}
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 0x66
    LDI  R4, 0x22
    REL  R5, R6
    CAP  R4
    JL   R7, ovf
    HALT
ovf:
    LDI  R5, 0x55
    PSET R5, 0, R6
    HALT
"""


@cocotb.test(timeout_time=80, timeout_unit="ms")
async def test_cap_at_completion(dut):
    """V87/V84: CAP and last-chunk completion X in one clock. Count 1: accepted, next strobe at X+5
    (stg write blocks the refill one clock). Count 256: dropped (rx_ovf), next strobe at X+4."""
    for full in (False, True):
        pads = await start(dut, CC_SRC.format(fill=fill_src(255) if full else ""))
        host = Host(dut, pads, *FCFG)
        spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), cap=lambda dp: sig(dp, "cap_cmt"))
        await wait_pin(dut, 4, 0, 2000)  # S; CAP commits at S+15 = X -> toggle at S+11
        for _ in range(11):
            await clock_edge(dut)
        want = [0x11] + (fill_order(255) if full else [0x22])
        data, ks = await fast_chunks(host, len(want))
        spy.stop()
        assert data == want, f"full={full}: bytes {[hex(b) for b in data[:4]]}..."
        assert ks[:2] == [SERVE_LAT, SERVE_LAT + (0 if full else 1)], f"full={full}: latencies {ks[:3]}"
        if spy.dp is not None:
            assert spy.hits["cap"][-1] - spy.hits["serve"][0] == 1, f"full={full}: CAP not at X"
        assert bit(dut.uo_out.value, 5) == (0 if full else 1), f"full={full}: rx_ovf via JL pin 6"
        await host.no_strobe()
        pads.stop()


LIVE_SRC = fcfg() + """
    LDI  R1, 0x09
    LDI  R2, 2
    SMP  R1, R2
    LDI  R4, 0x11
    CAP  R4
    LDI  R4, 0x22
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R7, 2
    LDI  R3, 0xAA
    LDI  R4, 0xBB
    REL  R5, R6
    REL  R5, R7
    CAP  R3
    CAP  R4
    HALT
"""
CDR_SRC = fcfg() + """
    LDI  R4, 0x11
    CAP  R4
    LDI  R4, 0x22
    CAP  R4
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R4, 0x33
    REL  R5, R6
    CAP  R4
    HALT
"""


@cocotb.test(timeout_time=40, timeout_unit="ms")
async def test_cap_during_refill(dut):
    """V88/A41: CAP at X+1 (refill read clock) and X+2 (rd_pend clock) goes behind the SRAM byte.
    Liveness: CAP, CAP, sampler capture in 3 clocks still refill the head in order."""
    for delta in (1, 2):  # CAP at X + delta, X = S+15-delta
        pads = await start(dut, CDR_SRC)
        host = Host(dut, pads, *FCFG)
        spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), cap=lambda dp: sig(dp, "cap_cmt"))
        await wait_pin(dut, 4, 0, 200)
        for _ in range(11 - delta):  # toggle at S+11-delta -> E = S+14-delta
            await clock_edge(dut)
        data, ks = await fast_chunks(host, 3)
        spy.stop()
        assert data == [0x11, 0x22, 0x33], f"delta {delta}: bytes {[hex(b) for b in data]}"
        assert ks == [SERVE_LAT] * 3, f"delta {delta}: latencies {ks}"
        if spy.dp is not None:
            assert spy.hits["cap"][-1] - spy.hits["serve"][0] == 1 + delta, f"delta {delta}: CAP not at X+{delta}"
        await host.no_strobe()
        pads.stop()

    # Liveness: CAP pair at X, X+1, then a sampler capture at X+2. Three stg writes block the
    # refill (R74); the head still refills: next strobe at X+4+3, order kept.
    rx = 1  # sampler on uio1 (pin 9), idle high
    pads = await start(dut, LIVE_SRC, host_oe=1 << rx, host_val=1 << rx)
    host = Host(dut, pads, *FCFG)
    spy = Spy(dut, serve=lambda dp: sig(dp, "hr_serve"), cap=lambda dp: sig(dp, "cap_cmt"),
              fire=lambda dp: sig(dp, "smp_fire"))
    await wait_pin(dut, 4, 0, 200)  # S; REL Rd=2 at S+16, CAPs at S+18 = X and S+19

    async def uart():  # B=2: start bit set at S+1 -> 8th sample fires at S+20 = X+2
        await clock_edge(dut)
        set_host_bit(pads, rx, 0)
        for k in range(8):
            for _ in range(2):
                await clock_edge(dut)
            set_host_bit(pads, rx, (0x96 >> k) & 1)
        await clock_edge(dut)
        set_host_bit(pads, rx, 1)
    tx = cocotb.start_soon(uart())
    for _ in range(14):  # toggle at S+14 -> E = S+17
        await clock_edge(dut)
    data, ks = await fast_chunks(host, 5)
    await tx
    spy.stop()
    assert data == [0x11, 0x22, 0xAA, 0xBB, 0x96], f"liveness: bytes {[hex(b) for b in data]}"
    assert ks[:2] == [SERVE_LAT, SERVE_LAT + 3], f"liveness: latencies {ks}, want X+4 then X+7"
    if spy.dp is not None:
        e = spy.hits["serve"][0]
        assert spy.hits["cap"][-2:] == [e + 1, e + 2] and spy.hits["fire"] == [e + 3], \
            f"liveness: CAPs {spy.hits['cap']} fire {spy.hits['fire']} rel. E={e}, want E+1, E+2, E+3"
    await host.no_strobe()
    pads.stop()


ENDIS_SRC = cfg_lines(0x01, 0x00, 14, 7) + """
    LDI  R4, 0xB1
    CAP  R4
""" + go_wait("g") + f"""
    LDI  R5, 0x44
    LDI  R6, 16
    LDI  R0, {HRDY_ON}
    REL  R5, R6
    HRDY R0
    LDI  R5, 0x55
    LDI  R0, 0
    REL  R5, R6
    HRDY R0
    HALT
"""


@cocotb.test(timeout_time=30, timeout_unit="ms")
async def test_hrdy_enable_disable_c_plus_1(dut):
    """V85/V87: with one byte held, HRDY_ON at C1 drives the ready pad (1, oe=1) from C1+1;
    HRDY 0x00 at C2 returns it to the core value (0, oe=0) at C2+1. Neither restarts chunking."""
    pads = await start(dut, ENDIS_SRC, host_oe=2, host_val=2)
    host = Host(dut, pads, 0x0001, 14, 7)
    await host.wait_live()
    got = [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(3)]
    log = PinLog(dut)
    spy = Spy(dut, hrdy=lambda dp: sig(dp, "hrdy_cmt"))
    set_host_bit(pads, 1, 0)
    await wait_pin(dut, 5, 0, 200)  # second REL marker S2
    for _ in range(24):
        await clock_edge(dut)
    log.stop()
    spy.stop()
    c1, c2 = log.changes(4)[0] + 15, log.changes(5)[0] + 15  # HRDY hidden in REL Rd=16 at S+15
    oe = 16 + RDY - 8
    assert log.changes(RDY) == [c1 + 1, c2 + 1], \
        f"ready pad value edges {log.changes(RDY)}, want C1+1={c1 + 1}, C2+1={c2 + 1}"
    assert log.changes(oe) == [c1 + 1, c2 + 1], \
        f"ready pad oe edges {log.changes(oe)}, want C1+1={c1 + 1}, C2+1={c2 + 1}"
    assert pin(dut, RDY) == 0 and not bit(dut.uio_oe.value, RDY - 8), "ready pad not back to core (0, oe=0)"
    assert log.changes(14) == [], "strobe moved at an HRDY"
    if spy.dp is not None:
        assert spy.hits["hrdy"] == [c1, c2], f"HRDY commits at {spy.hits['hrdy']}, test wanted {[c1, c2]}"
    got += [(await host.chunk(latency=SERVE_LAT))[0] for _ in range(5)]
    assert got == chunks_of(0xB1, 1), f"chunks {got}: an HRDY restarted the byte"
    await host.no_strobe()
    pads.stop()


CORE_SRC = fcfg() + f"""
    LDI  R4, 0x5A
    CAP  R4
    LDI  R5, {0x11 * RDY}
    LDI  R6, 8
    PSET R5, 1, R6
    PSET R5, 0, R6
    PSET R5, 1, R6
    HALT
"""


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def test_ready_pin_core_before_hrdy(dut):
    """V90/R53: with a valid config and a byte held but no HRDY, the ready pin shows the core PSET values."""
    pads = await start(dut, CORE_SRC)
    host = Host(dut, pads, *FCFG)
    log = PinLog(dut)
    await host.wait_live()
    for _ in range(40):
        await clock_edge(dut)
    log.stop()
    e = log.changes(RDY)
    assert len(e) == 3 and [b - a for a, b in zip(e, e[1:])] == [8, 8], f"ready pin edges {e}, want 3 core edges 8 apart"
    assert [(log.rows[c] >> RDY) & 1 for c in e] == [1, 0, 1], "ready pin levels are not the core PSET levels"
    assert log.changes(16 + RDY - 8)[:1] == e[:1], "core PSET did not drive the oe"
    assert pin(dut, RDY) == 1 and bit(dut.uio_oe.value, RDY - 8)
    assert await host.byte(latency=SERVE_LAT) == 0x5A
    assert pin(dut, RDY) == 1, "ready pin followed the FIFO without HRDY"
    pads.stop()


# ------------------------------------------------------------------ SPI target RX

SPI_SRC = (ASM / "spi_target_rx.asm").read_text(encoding="utf-8")
CS_B, SCK_B, MOSI_B = 2, 3, 4  # uio bits: CS pin 10, SCK pin 11, MOSI pin 12
SPI_PINS = (1 << CS_B) | (1 << SCK_B) | (1 << MOSI_B)
# Limits in clocks seen by the sync, zero skew (the asm header and docs use the same numbers).
# bnd: last SCK fall of a byte to the next first rise. lead: CS fall to the first SCK rise (negative:
# the rise comes first), MOSI changing with the CS fall. With MOSI set 2 clocks before the rise the lead
# limit is SPI_LEAD_EARLY. The CS high time and the last fall -> CS rise have no limit.
SPI_LIMITS = dict(high=2, low=2, bnd=2, lead=-1)
SPI_LEAD_EARLY = -2
SPI_MIN = dict(high=2, low=2, bnd=2, lead=-1, lag=0, gap=4)
SPI_SLOW = dict(high=12, low=12, bnd=12, lead=12, lag=1, gap=12)
SPI_ADV = dict(high={"rise"}, low={"fall"}, bnd={"bfall"}, lead={"mosi"})  # the late edge that shrinks it
SPI_CHAIN = 5  # fall chain: 4 JL SCK + the back jump (the one clock it does not poll SCK)
SPI_IDLE = 5  # idle: a fall chain like f7 (4 JL SCK + JL Z), entered when CS is high at a bit 7 rise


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


def spi_expect(frames):
    """FIFO bytes: each whole wire byte of a CS frame, bit-reversed (IN shifts LSB first)."""
    out = []
    for f in frames:
        if f["cs"]:
            assert len(f["bits"]) % 8 == 0, "spi_expect: whole bytes only"
            for j in range(0, len(f["bits"]), 8):
                out.append(bitrev(int("".join(map(str, f["bits"][j:j + 8])), 2)))
    return out


async def spi_start(dut, src=SPI_SRC, during=None):
    """Reset, load, wait until the config is live. CS=1, SCK=0, MOSI=0 before the load.

    during: async fn(pads) started right after the load (pins driven while the setup runs); it ends
    before the check that the program waits in w7 (SCK low, the bit 7 rise wait).
    V11: from the load to the end of the case, uio_oe is 0x00, then 0x80 (strobe uio7) only."""
    oe = []

    async def oe_watch():
        while True:
            await RisingEdge(dut.clk)
            await ReadOnly()
            oe.append(int(dut.uio_oe.value))
    pads = await start(dut, src, host_oe=SPI_PINS, host_val=1 << CS_B)
    w = cocotb.start_soon(oe_watch())
    early = cocotb.start_soon(during(pads)) if during else None
    host = Host(dut, pads, 0x00FF, 15, 6)
    await host.wait_live()
    for _ in range(30):  # the setup LDIs after HCFG, the primer, idle, then w7
        await clock_edge(dut)
    if early is not None:
        await early
        for _ in range(8):
            await clock_edge(dut)
    dp = rtl(dut)
    if dp is not None:
        w7 = asm_label(src, "w7")
        assert sig(dp, "count") == 0 or during, "FIFO not empty before the case"
        assert sig(dp, "asked_addr") in (w7, w7 + 1), "program not in w7 before the case"

    def check_oe():
        w.cancel()
        assert set(oe) <= {0x00, 0x80} and oe[-1] == 0x80 and 0x00 not in oe[oe.index(0x80):], \
            f"uio_oe not 0x00 then 0x80: {sorted(set(oe))}"
    return pads, host, check_oe


def asm_label(src, name):
    """Word address of `name:` in a listing (one word per instruction line)."""
    n = 0
    for ln in (strip_comment(x) for x in src.splitlines()):
        if ln == f"{name}:":
            return n
        if ln and not ln.endswith(":") and not ln.lower().startswith(".equ"):
            n += 1
    raise KeyError(name)


def fifo_count(dut):
    dp = rtl(dut)
    return None if dp is None else int(dp.count.value)


async def spi_collect(dut, host, got, done=None):
    """Read bytes until the FIFO is empty (RTL count). done: a list; keep reading until done[0]."""
    while True:
        n = fifo_count(dut)
        if n is None:  # GL: no count, stop at the first missing strobe
            try:
                got.append(await host.byte(timeout=60))
            except AssertionError as e:
                if "no strobe" not in str(e):
                    raise
                return got
        elif n:
            got.append(await host.byte(timeout=200))
        elif done is None or done[0]:
            return got
        else:
            await clock_edge(dut)


def spi_classify(got, want):
    """('pass'|'value'|'missing'|'extra', first bad index)."""
    for i, (g, w) in enumerate(zip(got, want)):
        if g != w:
            return "value", i
    if len(got) == len(want):
        return "pass", None
    return ("missing" if len(got) < len(want) else "extra"), min(len(got), len(want))


async def spi_case(dut, frames, t, skew=(), want=None, src=SPI_SRC, drain="after", bnd_at=None, high_at=None,
                   seed=None, during=None):
    """One case from reset: play, drain, no_strobe. Does not assert the data; returns the result."""
    pads, host, check_oe = await spi_start(dut, src, during)
    sched = SpiSchedule(frames, bnd_at=bnd_at, high_at=high_at, skew=skew, **t)
    want = spi_expect(frames) if want is None else want
    got, done = [], [False]
    reader = cocotb.start_soon(spi_collect(dut, host, got, done)) if drain == "during" else None
    await spi_play(dut, pads, sched)
    for _ in range(40):  # the program is back in a wait loop
        await clock_edge(dut)
    if reader is not None:
        done[0] = True
        await reader
    else:
        await spi_collect(dut, host, got)
    await host.no_strobe()
    dp = rtl(dut)
    ovf = None if dp is None else int(dp.rx_ovf.value)
    check_oe()
    pads.stop()
    cls, idx = spi_classify(got, want)
    return dict(cls=cls, idx=idx, got=got, want=want, ovf=ovf, widths=sched.mins(), seed=seed)


SPI_SEED = int(os.environ.get("SPI_SEED", "20261218"))
# Not palindromes under bit reversal; 0xAA next to 0x55; 0x01 and 0x80.
SPI_SWEEP = [spi_frame([0xB1, 0x01, 0xAA, 0x55]), spi_frame([0x80, 0x0F, 0x37, 0xC8, 0x6B])]


def spi_data(n, seed, head=(0x01, 0xB1, 0x0F, 0xAA, 0x55, 0x80, 0x00, 0xFF)):
    import random
    rng = random.Random(seed)
    return (list(head) + [rng.randrange(256) for _ in range(n)])[:n]


def spi_functional_frames():
    return [spi_frame([0x01]), spi_frame([0xB1, 0x0F]), spi_frame(spi_data(16, SPI_SEED)),
            spi_frame(spi_data(200, SPI_SEED + 1))]


@cocotb.test(timeout_time=60000, timeout_unit="ms")
async def test_spi_target_rx(dut):
    """spi_target_rx.asm: frames of 1, 2, 16 and 200 bytes back to back, at the limits and slow.

    FIFO byte = bit-reversed wire byte. Drain after the burst and during it give the same bytes."""
    assert [bitrev(b) for b in (0x01, 0xB1, 0x0F)] == [0x80, 0x8D, 0xF0]
    r = await spi_case(dut, [spi_frame([0x01, 0xB1, 0x0F])], SPI_SLOW)
    assert r["got"] == [0x80, 0x8D, 0xF0], f"hard-coded bytes: {r['got']}"
    frames = spi_functional_frames()
    runs = {}
    for name, t, drain in (("slow", SPI_SLOW, "after"), ("min", SPI_MIN, "after"), ("min", SPI_MIN, "during")):
        r = await spi_case(dut, frames, t, drain=drain)
        dut._log.info(f"SPI {name}/{drain}: {r['cls']} {len(r['got'])} bytes, rx_ovf={r['ovf']}, wire {r['widths']}")
        assert r["cls"] == "pass", f"{name}/{drain}: {r['cls']} at byte {r['idx']}"
        assert r["ovf"] in (0, None), f"{name}/{drain}: rx_ovf set"
        runs[(name, drain)] = r["got"]
    assert runs[("min", "after")] == runs[("min", "during")]
    # 300 bytes at the limits with a concurrent drain: no byte lost, no overflow.
    r = await spi_case(dut, [spi_frame(spi_data(300, SPI_SEED + 2))], SPI_MIN, drain="during")
    assert r["cls"] == "pass" and r["ovf"] in (0, None), f"300 bytes, drain during: {r['cls']} {r['idx']} ovf={r['ovf']}"


@cocotb.test(timeout_time=30000, timeout_unit="ms")
async def test_spi_target_overflow(dut):
    """257 bytes at the limits, no drain: 256 kept in order, the 257th dropped, rx_ovf=1. A later frame lands."""
    pads, host, check_oe = await spi_start(dut)
    data = spi_data(257, SPI_SEED + 3)
    await spi_play(dut, pads, SpiSchedule([spi_frame(data)], **SPI_MIN))
    for _ in range(40):
        await clock_edge(dut)
    dp = rtl(dut)
    if dp is not None:
        assert int(dp.rx_ovf.value) == 1 and int(dp.count.value) == 256, "257th byte not dropped"
    got = await spi_collect(dut, host, [])
    assert got == [bitrev(b) for b in data[:256]], f"first bad byte {spi_classify(got, [bitrev(b) for b in data[:256]])}"
    await host.no_strobe()
    host.toggle()  # take back the unanswered request, or it takes the next byte
    for _ in range(8):
        await clock_edge(dut)
    await spi_play(dut, pads, SpiSchedule([spi_frame([0x01, 0xB1])], **SPI_MIN))
    for _ in range(40):
        await clock_edge(dut)
    assert await spi_collect(dut, host, []) == [0x80, 0x8D], "frame after the overflow lost"
    await host.no_strobe()
    if dp is not None:
        assert int(dp.rx_ovf.value) == 1, "rx_ovf is not sticky"
    check_oe()
    pads.stop()


SPI_PATS = ["-", "rise", "falls", "rise+falls", "mosi", "cs0", "rnd1", "rnd2", "rnd3"]
SPI_PULSES = ("high", "low", "bnd")


def spi_skew(name, seed=SPI_SEED):
    import random
    falls = {"fall", "bfall", "lastfall"}
    if name.startswith("rnd"):
        return random.Random(seed + int(name[3:]))
    if name.startswith("rise@b"):  # only the rise of wire bit N of each byte is late (bit 7 is sent first)
        n = 7 - int(name[6:])
        return lambda kind, frame, bit: kind == "rise" and bit % 8 == n
    return {"-": (), "falls": falls, "rise+falls": falls | {"rise"}}.get(name, {name})


def spi_chain_len(src):
    """Words from the f6 label to its back jump, and the idle loop length (the poll periods P)."""
    lines = [strip_comment(x) for x in src.splitlines()]
    lines = [x for x in lines if x and not x.lower().startswith(".equ")]

    def loop(label):
        i = lines.index(f"{label}:") + 1
        n = 0
        while not lines[i].endswith(f", {label}"):
            n += 1 if not lines[i].endswith(":") else 0
            i += 1
        return n + 1
    return loop("f6"), loop("idle")


class SpiSweep:
    """PASS/FAIL points. A point runs each skew pattern x residue (relaxed widths >= 12 get +r: the
    chain phase follows the detected rise, so every phase of the 5-clock chain is hit).

    PASS: every run passes, and with zero skew the seen widths are the requested ones (VR-6).
    FAIL: some run fails with a class in `classes` and every seen SCK pulse >= 1 clock (VR-5, VR-7);
    runs that fail only with a 0-clock seen pulse do not count. `seen`: widths the failing run must show."""

    def __init__(self, dut):
        self.dut, self.rows = dut, []

    async def point(self, name, t, pats, want_pass, residues=1, high_at=None, classes=None, idx=None,
                    seen=None, frames=SPI_SWEEP):
        bad, zero = None, 0
        for pat in pats:
            for r in range(residues):
                tt = {k: v + r if isinstance(v, int) and v >= 12 else v for k, v in t.items()}
                tt["pre"] = 6 + r
                res = await spi_case(self.dut, frames, tt, skew=spi_skew(pat), high_at=high_at)
                w = res["widths"]
                if pat == "-":
                    req = {k: tt[k] for k in ("high", "low", "bnd", "lead")}
                    if high_at:
                        req["high"] = min([req["high"]] + list(high_at.values()))
                    assert all(w[k] == v for k, v in req.items()), f"{name}: seen {w} not requested {req}"
                if res["cls"] == "pass":
                    assert res["ovf"] in (0, None), f"{name}: rx_ovf"
                    continue
                if min(w[k] for k in SPI_PULSES) < 1:
                    zero += 1
                    continue
                bad = (pat, r, res)
                break
            if bad and not want_pass:
                break
        if bad:
            pat, r, res = bad
            what = f"FAIL {res['cls']} idx {res['idx']} (skew {pat}, residue {r}, seen {res['widths']})"
        else:
            what = "PASS" + (f" ({zero} run(s) failed only with a 0-clock seen pulse)" if zero else "")
        self.rows.append(f"{name:44} skews {'/'.join(pats):34} -> {what}")
        self.dut._log.info("SPI SWEEP " + self.rows[-1])
        if want_pass:
            assert bad is None and not zero, self.rows[-1]
            return
        assert bad is not None, self.rows[-1]
        res = bad[2]
        assert classes is None or res["cls"] in classes, f"VR-7 class: {self.rows[-1]}"
        assert idx is None or res["cls"] != "value" or res["idx"] in idx, f"VR-7 index: {self.rows[-1]}"
        assert all(res["widths"][k] == v for k, v in (seen or {}).items()), f"VR-6 seen: {self.rows[-1]}"


SPI_MV = ("missing", "value")  # low / bnd at limit - 1: a fall is missed (a bit too few) or a bit is wrong
SPI_FIRST = {0, 4}  # first byte of each SPI_SWEEP frame


@cocotb.test(timeout_time=900000, timeout_unit="ms")
async def test_spi_target_ceiling(dut):
    """Measured limits: PASS at the limit, FAIL at limit - 1 (class and seen widths checked).

    Each run starts from reset. Widths are the clocks seen by the sync; the wire monitor checks the
    pads and the stream guard checks one op per clock. Skew: an edge is seen 1 clock late."""
    assert spi_chain_len(SPI_SRC) == (SPI_CHAIN, SPI_IDLE)
    sw = SpiSweep(dut)
    slow = dict(SPI_SLOW, lag=1)
    cls = dict(high=("value",), low=SPI_MV, bnd=SPI_MV)
    # Zero skew, one width at a time, the others relaxed, every chain residue.
    for p in SPI_PULSES:
        m = SPI_LIMITS[p]
        await sw.point(f"{p}={m}, others relaxed", dict(slow, **{p: m}), ["-"], True, residues=SPI_CHAIN)
        await sw.point(f"{p}={m - 1}, others relaxed", dict(slow, **{p: m - 1}), ["-"], False,
                       residues=SPI_CHAIN, classes=cls[p], idx={0} if p == "high" else None)
    # VR-1: +-1 skew. limit + 1 passes every pattern; at the limit the late start edge shrinks it to m - 1.
    for p in SPI_PULSES:
        m = SPI_LIMITS[p]
        await sw.point(f"skew: {p}={m + 1}, others relaxed", dict(slow, **{p: m + 1}), SPI_PATS, True,
                       residues=SPI_CHAIN)
        await sw.point(f"skew: {p}={m}, others relaxed", dict(slow, **{p: m}), sorted(SPI_ADV[p]), False,
                       residues=SPI_CHAIN, classes=cls[p], idx={0} if p == "high" else None, seen={p: m - 1})
    # Lead (CS fall -> first rise; negative = rise first). CS is read once, at the bit 7 rise: CS must be
    # low by the clock after the IN. MOSI tied to the CS fall: bit 7 must be on MOSI for the IN.
    lcls = dict(classes=SPI_MV, idx=SPI_FIRST)
    for ms, m, late in ((None, SPI_LIMITS["lead"], "mosi"), (2, SPI_LEAD_EARLY, "cs0")):
        tag = "MOSI with CS" if ms is None else "MOSI 2 early"
        t = dict(slow, mosi_setup=ms)
        await sw.point(f"lead={m} ({tag})", dict(t, lead=m), ["-"], True)
        await sw.point(f"lead={m - 1} ({tag})", dict(t, lead=m - 1), ["-"], False, **lcls)
        await sw.point(f"skew: lead={m + 1} ({tag})", dict(t, lead=m + 1), SPI_PATS, True)
        # MOSI late leaves the CS lead as it is; CS fall late makes it 1 clock shorter.
        await sw.point(f"skew: lead={m} ({tag})", dict(t, lead=m), [late], False,
                       seen=dict(lead=m - (late == "cs0")), **lcls)
    # All at the limits together (zero skew), and each one at limit - 1 with the others at the limits.
    await sw.point("all limits (2,2,2, lead -1)", SPI_MIN, ["-"], True, residues=SPI_IDLE)
    for p in SPI_LIMITS:
        await sw.point(f"all limits, {p}-1", dict(SPI_MIN, **{p: SPI_MIN[p] - 1}), ["-"], False,
                       residues=SPI_IDLE, **(lcls if p == "lead" else dict(classes=cls[p])))
    # VR-2: low = 1 (L = G = 1). A fall first seen on the back-jump clock of the chain is missed.
    # Bits 1..6: back jump at H mod 5 = 1. Bits 7 and 0 (one more op after the IN): H mod 5 = 2.
    l1 = dict(slow, low=1, bnd=1)
    b70 = [i for i in range(64) if i % 8 in (0, 7)]
    for h, ok in ((2, False), (3, True), (4, True), (5, True), (6, False)):
        await sw.point(f"L=G=1, H={h} on every bit", dict(l1, high=h), ["-"], ok, classes=("value",))
    for h, h70, ok in ((7, 3, True), (11, 3, False), (5, 6, True), (5, 7, False), (5, 8, True)):
        await sw.point(f"L=G=1, H={h} on bits 1..6, {h70} on bits 7, 0", dict(l1, high=h), ["-"], ok,
                       high_at={i: h70 for i in b70}, classes=("value",))
    # Byte period 26 = 6 x (2+1) + 2 x (3+1): bits 7 and 0 high 3, the others 2, every low 1.
    hi = {i: 3 for i in b70}
    await sw.point("byte period 26 (H=2, H7=H0=3, L=G=1)", dict(SPI_MIN, low=1, bnd=1), ["-"], True, high_at=hi)
    await sw.point("byte period 25 (H0=2)", dict(SPI_MIN, low=1, bnd=1), ["-"], False, classes=SPI_MV,
                   high_at={i: v for i, v in hi.items() if i % 8 == 0})
    # Boundary sums (zero skew), H0 = bit 0 high, G = boundary low, H7 = next bit 7 high.
    for h0, g, h7, ok in ((2, 2, 2, True), (2, 2, 3, True), (3, 1, 3, True), (3, 1, 2, True), (2, 1, 3, False)):
        await sw.point(f"(H0,G,H7)=({h0},{g},{h7})", dict(slow, bnd=g), ["-"], ok, residues=SPI_CHAIN,
                       high_at={i: (h0 if i % 8 == 7 else h7) for i in b70}, classes=SPI_MV)
    # Architect points under +-1 skew per edge (lead 1 with MOSI tied: the skew lead limit is 0).
    sk = dict(SPI_MIN, lead=1)
    await sw.point("skew: (H,L,G)=(3,2,2)", dict(sk, high=3), SPI_PATS, True)
    # (3,2,1): the uniform patterns fail only with a 0-clock seen pulse; a late bit-0 rise alone gives
    # seen (H0, G) = (2, 1), the zero-skew (2,1,3) failure.
    await sw.point("skew: (H,L,G)=(3,2,1)", dict(sk, high=3, bnd=1), SPI_PATS + ["rise@b0"], False,
                   classes=SPI_MV, seen=dict(h0=2, bnd=1))
    # (3,1,2): likewise; a late bit-7 rise alone gives seen (H7, L) = (2, 1).
    await sw.point("skew: (H,L,G)=(3,1,2)", dict(sk, high=3, low=1), SPI_PATS + ["rise@b7"], False,
                   classes=SPI_MV, seen=dict(h7=2, low=1))
    await sw.point("skew: H=2 (L,G relaxed)", dict(slow, high=2), SPI_PATS, False, classes=("value",))
    await sw.point("skew: 50% duty (3,3,3), f/6", dict(sk, high=3, low=3, bnd=3), SPI_PATS, True)
    await sw.point("skew: relaxed (H,L,G)=(3,3,3)", dict(slow, high=3, low=3, bnd=3, lead=1), SPI_PATS, True,
                   residues=SPI_CHAIN)


def spi_local(pos, combo):
    """VR-8 skew: frame f gets combo f (bits: previous fall, rise, fall) at bit `pos`, nothing else."""
    def f(kind, frame, bit):
        c = combo(frame)
        if bit is None or c is None:
            return False
        if kind == "rise":
            return bit == pos and bool(c & 2)
        if kind in ("fall", "bfall", "lastfall"):
            return (bit == pos and bool(c & 1)) or (bit == pos - 1 and bool(c & 4))
        return False
    return f


@cocotb.test(timeout_time=600000, timeout_unit="ms")
async def test_spi_target_skew_local(dut):
    """VR-8: every one of the 8 skews of (previous fall, rise, fall) at every bit of a 2-byte frame,
    at (H, L, G) = (3, 2, 2) and (3, 3, 3). One run per bit position: 8 frames, frame c gets skew c."""
    data = [0xB1, 0x6B]
    frames = [spi_frame(data) for _ in range(8)]
    for t in (dict(SPI_MIN, high=3, lead=1), dict(SPI_MIN, high=3, low=3, bnd=3, lead=1)):
        for pos in range(16):
            r = await spi_case(dut, frames, dict(t, gap=12, lag=2), skew=spi_local(pos, lambda c: c))
            assert r["cls"] == "pass", f"VR-8 {t} bit {pos}: {r['cls']} idx {r['idx']} (frame {r['idx'] // 2})"
        dut._log.info(f"SPI LOCAL SKEW (H,L,G)=({t['high']},{t['low']},{t['bnd']}): 16 bits x 8 skews PASS")


@cocotb.test(timeout_time=120000, timeout_unit="ms")
async def test_spi_target_cs(dut):
    """CS is read once per byte, at the bit 7 rise (the pad 2 clocks after the rise is seen). SCK traffic
    while CS is high adds no byte: before the first frame, between frames, and from the load on.

    d = foreign first SCK rise - our CS rise. Zero skew: -2 passes, -3 is received. CS rise seen late:
    -1 passes, -2 is received. The CS high time between our frames has no limit (1 clock passes)."""
    junk = wire_bits([0x6B])[:5] + wire_bits([0xC8])[:7]  # 12 bits: not whole bytes
    a, b = [0x01, 0xB1, 0x0F], [0xAA, 0x55, 0x80]

    def foreign(t, d):
        return [spi_frame(bits=junk, cs=False), spi_frame(a, gap=12),
                spi_frame(bits=junk, cs=False, gap=d - t["lead"]), spi_frame(b, gap=40)]
    for base_name, base in (("min", SPI_MIN), ("slow", SPI_SLOW)):
        t = dict(base, lag=20, gap=12)  # lag 20: the foreign frame starts after our last fall
        for d, ok in ((12, True), (4, True), (0, True), (-1, True), (-2, True), (-3, False)):
            r = await spi_case(dut, foreign(t, d), t)
            dut._log.info(f"SPI CS {base_name} foreign rise {d:+} after the CS rise: "
                          f"{r['cls'].upper()} idx {r['idx']} got {len(r['got'])} bytes")
            assert (r["cls"] == "pass") == ok, f"{base_name} d={d}: {r['cls']} {r['got']}"
            assert ok or (r["cls"], r["idx"]) == ("value", 3), f"d={d}: the foreign byte is not the one taken"
    # VR-3: skew. d=-1 passes every pattern; d=-2 fails when the CS rise is seen late.
    t = dict(SPI_SLOW, lag=20, gap=12)
    for pat in ["-", "cs1", "rise", "rnd1", "rnd2", "rnd3"]:
        r = await spi_case(dut, foreign(t, -1), t, skew=spi_skew(pat))
        assert r["cls"] == "pass", f"skew {pat} d=-1: {r['cls']} {r['idx']}"
    r = await spi_case(dut, foreign(t, -2), t, skew=spi_skew("cs1"))
    dut._log.info(f"SPI CS skew cs1 d=-2: {r['cls'].upper()} idx {r['idx']}")
    assert (r["cls"], r["idx"]) == ("value", 3), f"skew cs1 d=-2: {r['cls']} {r['idx']}"
    for g in (1, 2):
        r = await spi_case(dut, [spi_frame(a), spi_frame(b), spi_frame([0x37])], dict(SPI_MIN, lead=0, lag=2, gap=g))
        dut._log.info(f"SPI CS high {g} clock(s) between frames: {r['cls'].upper()}")
        assert r["cls"] == "pass", f"CS gap {g}: {r['cls']} {r['idx']}"
    for pat in ("cs0", "cs1", "rnd1", "rnd2", "rnd3"):  # NW-2: CS high 1 clock under skew, (3,3,3)
        r = await spi_case(dut, [spi_frame(a), spi_frame(b), spi_frame([0x37])],
                           dict(SPI_MIN, high=3, low=3, bnd=3, lead=1, lag=2, gap=1), skew=spi_skew(pat))
        assert r["cls"] == "pass", f"CS gap 1, skew {pat}: {r['cls']} {r['idx']}"
    # Foreign traffic from the load on (setup, primer, idle, w7 all see it), every phase of a 4-clock SCK.
    for pre in range(4):
        sched = SpiSchedule([spi_frame(bits=junk * 3, cs=False)], **dict(SPI_MIN, pre=pre + 1))

        async def during(pads, sched=sched):
            await spi_play(dut, pads, sched, guard=False)
        r = await spi_case(dut, [spi_frame(a)], SPI_MIN, during=during)
        assert r["cls"] == "pass", f"foreign traffic from the load, phase {pre}: {r['cls']} got {r['got']}"
    dut._log.info("SPI CS foreign traffic from the load (4 phases): PASS, 0 extra bytes")


def spi_old_idle():
    """Round 2 idle (2-op loop JL SCK / JL Z, entered by a JL Z after the CS check): misses our first rise
    after another target's byte unless an idle poll (every 2nd clock) lands in the gap."""
    new = """    JL   R7, idle           # after the load: wait for SCK low first
w7:
    JL   R2, w7             # bit 7: wait for the SCK rise
    IN   R5, R0, R4
    JL   R1, f7             # CS low at the bit 7 rise: our byte
idle:                       # CS high: not for this target. Same chain and phase as f7
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R7, idle
"""
    old = "idle:\n    JL   R2, w7\n    JL   R7, idle\nw7:\n    JL   R2, w7\n    IN   R5, R0, R4\n" \
          "    JL   R1, f7\n    JL   R7, idle\n"
    assert new in SPI_SRC
    return SPI_SRC.replace(new, old)


def spi_after_foreign(hf, g):
    """Another target's 2 bits (CS high, last SCK high hf), then our frame: first rise g clocks after
    the foreign last fall (lag 0, lead 0: our CS falls with our first rise)."""
    return [spi_frame(bits=[1, 0], cs=False, high=hf), spi_frame([0xB1, 0x6B], gap=g)]


@cocotb.test(timeout_time=600000, timeout_unit="ms")
async def test_spi_target_foreign_gap(dut):
    """RTL-7: G' = another target's last SCK fall -> our first rise, H_f = its last SCK high (seen clocks).

    CS high at the bit 7 rise falls into idle, a fall chain with the phase of f7, so our first rise is
    caught as after our own bit 7: it is missed when the foreign last fall is first seen on the chain's
    back-jump clock. The chain starts at that target's last rise, so zero skew: G' >= 2; G' = 1 unless
    H_f mod 5 = 2. +-1 skew: G' >= 3; 2 unless H_f mod 5 = 1. H_f sets the idle phase; two periods are
    tested. The r loop (relaxed widths + r) moves only the absolute start. A miss takes our bit 6 as
    bit 7: value at byte 0. The round 2 idle (a 2-op loop) misses (2,1), (2,2), (3,1)."""
    def t(r):
        return dict(SPI_SLOW, lag=0, lead=0, low=12 + r, bnd=12 + r, pre=6 + r)

    async def run(hf, g, src=SPI_SRC, pats=("-",), residues=SPI_IDLE):
        for pat in pats:
            for r in range(residues):
                res = await spi_case(dut, spi_after_foreign(hf, g), t(r), skew=spi_skew(pat), src=src)
                if pat == "-":
                    assert res["widths"]["gp"] == g and res["widths"]["high"] == hf, f"VR-6: {res['widths']}"
                if res["cls"] != "pass":
                    return f"FAIL {res['cls']} idx {res['idx']} (skew {pat}, residue {r}, seen G' " \
                           f"{res['widths']['gp']}, H {res['widths']['high']})", res
        return "PASS", None
    rows = []
    for hf in range(2, 7):
        for g in (1, 2, 3):
            what, res = await run(hf, g)
            rows.append(f"H_f={hf} G'={g} zero skew -> {what}")
            assert (res is None) == (g >= 2 or hf % 5 != 2), rows[-1]
            assert res is None or (res["cls"], res["idx"]) == ("value", 0), rows[-1]
    skew_pats = ("rise", "falls", "cs0", "cs1", "rnd1", "rnd2", "rnd3")
    for hf in range(2, 7):
        for g in (2, 3):
            what, res = await run(hf, g, pats=skew_pats)
            rows.append(f"H_f={hf} G'={g} skew {'/'.join(skew_pats)} -> {what}")
            assert (res is None) == (g >= 3 or hf % 5 != 1), rows[-1]
            assert res is None or ((res["cls"], res["idx"]) == ("value", 0) and res["widths"]["gp"] == 1
                                   and min(res["widths"][k] for k in SPI_PULSES) >= 1), rows[-1]
    # Second period of the 5-clock chain: (H_f, G', skew, pass?) and a passing neighbour of each.
    for hf, g, pat, ok in ((7, 1, "-", False), (8, 1, "-", True), (11, 2, "falls", False), (12, 2, "falls", True)):
        what, res = await run(hf, g, pats=(pat,))
        rows.append(f"H_f={hf} G'={g} skew {pat} -> {what}")
        assert (res is None) == ok, rows[-1]
        assert res is None or (res["cls"], res["idx"]) == ("value", 0), rows[-1]
    old = spi_old_idle()
    for hf, g, ok in ((2, 1, False), (2, 2, False), (2, 3, True), (3, 1, False), (3, 2, True), (4, 1, True)):
        what, res = await run(hf, g, src=old, residues=2)
        rows.append(f"round 2 idle: H_f={hf} G'={g} -> {what}")
        assert (res is None) == ok, rows[-1]
        assert res is None or (res["cls"], res["idx"]) == ("value", 0), rows[-1]
    for row in rows:
        dut._log.info("SPI FOREIGN GAP " + row)


SPI_W7_AFTER_LOAD = 30  # measured: clocks from the end of the load to the first w7 (strobe pad on: 12)


@cocotb.test(timeout_time=30000, timeout_unit="ms")
async def test_spi_target_start_slip(dut):
    """RTL-2: a frame with CS low while the setup runs. The target counts bits from the first SCK rise
    after it reaches w7, so it slips by the rises before that. 8 SCK pulses with CS high realign it (the
    first ones complete the junk byte, the rest start bytes with CS high and are dropped); then a frame
    is received. The clean frame starts >= 14 clocks after the last pulse (G' rule not binding)."""
    wire, pulses = [0xB1, 0x6B, 0x0F], [1, 0, 1, 0, 1, 0, 1, 0]
    w7, t0 = asm_label(SPI_SRC, "w7"), SPI_W7_AFTER_LOAD
    for lost, t in ((1, dict(SPI_SLOW, lead=10, lag=4, pre=0)),  # rises 10, 34, ...
                    (3, dict(SPI_SLOW, high=2, low=9, bnd=9, lead=1, lag=4, pre=0))):  # rises 1, 12, 23, 34
        sched = SpiSchedule([spi_frame(wire), spi_frame(bits=pulses, cs=False)], **t)
        rises = sorted(e[0] for e in sched.ev if e[2] == SCK_B and e[3] == 1)
        falls = sorted(e[0] for e in sched.ev if e[2] == SCK_B and e[3] == 0)
        # fixture: exactly `lost` rises (and their falls) well before w7, the next rise well after it
        assert sum(x < t0 - 4 for x in rises) == lost and rises[lost] > t0 + 2, rises[:5]
        assert falls[lost - 1] < t0 - 3, falls[:5]
        first_w7 = []

        async def during(pads, sched=sched, first_w7=first_w7):
            spy = Spy(dut, w7=lambda dp: sig(dp, "asked_addr") == w7)
            await spi_play(dut, pads, sched, guard=False)
            spy.stop()
            first_w7.extend(spy.hits["w7"][:1])
        # Model, independent of the RTL: wire bits from `lost` on, then the first `lost` pulses.
        seen = wire_bits(wire)[lost:] + pulses[:lost]
        want = [bitrev(int("".join(map(str, seen[j:j + 8])), 2)) for j in range(0, 24, 8)]
        want += [bitrev(x) for x in (0x01, 0x80)]
        r = await spi_case(dut, [spi_frame([0x01, 0x80])], SPI_SLOW, want=want, during=during)
        if rtl(dut) is not None:
            assert first_w7 == [t0], f"first w7 at {first_w7}: the fixture timing moved"
        assert r["cls"] == "pass", f"slip {lost}: {r['cls']} {r['idx']}: got {[hex(x) for x in r['got']]}"
        assert r["got"][:3] != [bitrev(x) for x in wire], "fixture: no slip"
        dut._log.info(f"SPI START SLIP {lost} bit(s): PASS, junk {[hex(x) for x in r['got'][:3]]}")


@cocotb.test(timeout_time=20000, timeout_unit="ms")
async def test_spi_target_mid_byte_cs(dut):
    """Host rule violation: CS rises after 11 bits. The target does not see it; the next frame's
    bits complete the byte. A frame that ends on the target's byte boundary realigns it."""
    f1 = wire_bits([0xB1]) + [1, 0, 1]
    f2 = wire_bits([0x6B, 0x0F]) + [0, 1, 1, 0, 1]
    stream = f1 + f2  # 32 bits: the target's 4 bytes
    want = [bitrev(int("".join(map(str, stream[j:j + 8])), 2)) for j in range(0, 32, 8)]
    want += [bitrev(x) for x in (0x01, 0x80)]
    frames = [spi_frame(bits=f1), spi_frame(bits=f2), spi_frame([0x01, 0x80])]
    r = await spi_case(dut, frames, SPI_SLOW, want=want)
    assert r["cls"] == "pass", f"{r['cls']} {r['idx']}: got {r['got']} want {want}"
    assert r["got"][:4] != [bitrev(x) for x in (0xB1, 0x6B, 0x0F)][:4], "fixture: the case is not a slip"


def spi_mutant(kind="ldi"):
    """ldi: one clock added to the receive loop (an LDI between the bit 4 rise wait and its IN).
    chain3: the bit 3 fall chain has 3 JL SCK + the back jump (period 4, not 5)."""
    lines = SPI_SRC.splitlines()
    if kind == "ldi":
        i = next(n for n, ln in enumerate(lines) if "# bit 4" in ln)
        assert lines[i + 1].strip() == "IN   R5, R0, R4"
        lines.insert(i + 1, "    LDI  R6, 0")
    else:
        i = lines.index("f3:")
        assert lines[i + 1].strip() == "JL   R2, w2"
        del lines[i + 1]
    return "\n".join(lines)


@cocotb.test(timeout_time=30000, timeout_unit="ms")
async def test_spi_target_mutation(dut):
    """The sweep points must catch one clock: an LDI in the loop fails at SCK high 2 (passes at 3); a
    4-clock fall chain on one bit fails at L=G=1, H=5 (the listing passes both)."""
    res = {}
    l1 = dict(SPI_SLOW, lag=1, low=1, bnd=1, high=5)
    for name, src, t in (("listing", SPI_SRC, SPI_MIN), ("ldi", spi_mutant("ldi"), SPI_MIN),
                         ("ldi", spi_mutant("ldi"), dict(SPI_MIN, high=3)),
                         ("listing", SPI_SRC, l1), ("chain3", spi_mutant("chain3"), l1)):
        assert name == "listing" or src != SPI_SRC
        r = await spi_case(dut, SPI_SWEEP, t, src=src)
        res[(name, t["high"], t["low"])] = r["cls"]
        dut._log.info(f"SPI MUTATION {name} H={t['high']} L={t['low']}: {r['cls'].upper()} idx {r['idx']}")
    assert res[("listing", 2, 2)] == "pass" and res[("ldi", 3, 2)] == "pass", res
    assert res[("ldi", 2, 2)] != "pass", "LDI mutant passed at the limit: the test cannot see one clock"
    assert res[("listing", 5, 1)] == "pass" and res[("chain3", 5, 1)] == "value", res


@cocotb.test(skip=GL)  # the stream guard is RTL only
async def test_spi_target_no_primer(dut):
    """VR-10: the listing without the Rd=2 primer runs 1 op per 2 clocks; the stream guard catches it."""
    src = SPI_SRC.replace("    IN   R6, R6, R3         # primer", "    # no primer")
    assert src != SPI_SRC
    try:
        await spi_case(dut, SPI_SWEEP, SPI_SLOW, src=src)
    except AssertionError as e:
        assert "stream guard" in str(e), e
    else:
        raise AssertionError("no stream guard failure without the primer")


# ------------------------------------------------------------------ issue timing (isa.md fetch, LD, IN, INW)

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
    "DJNZ taken": "    DJNZ R5, n\nn:", "CAP": "    CAP  R6", "HCFG": "    HCFG R0, R0, R0",
    "IN Rd=1": "    IN   R0, R6, R4", "timed Rd=2 then non-timed": "    IN   R0, R6, R3",
    "PSET Rd=1": "    PSET R2, 0, R4", "OUT Rd=1": "    OUT  R2, R6, R4", "REL Rd=1": "    REL  R2, R4",
    "ODO Rd=1": "    ODO  R2, R4", "SMP": "    SMP  R0, R0", "LDH": "    LDH",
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
    in its own clock keeps one op per clock (JL taken or not, LDI, DJNZ, CAP, HCFG, SMP, LDH, IN Rd=1,
    PSET/OUT/REL/ODO Rd=1, IN mode 1x). INW, LD, HALT, a deferred timed op and a hold >= 2 on a buffered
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
