# SPDX-License-Identifier: Apache-2.0
"""The section 8 example listings ported from the removed CAP/SMP/HCFG/LDH/ODO ops and the old
link (READ/WRITE/STATUS/CHSTAT) to channels and the push host link (docs/channels.md sections 6, 8).
The push link itself is tested in test_chan.py (U5, U6) and test_hostlink_model.py."""

from pathlib import Path

import cocotb

from chtb import HostLink, boot, is_ch, tick, until_commit
import test_rx as rx

# ================================================== example listings on the push link (U9 ports)
# The ports of the old CAP/SMP/HCFG/LDH/ODO listings. Data reaches the host by the push link
# (docs/channels.md section 6), modelled by chtb.HostLink with R = 4, W = 256 (the listings' CTL).
# Bus models and schedules are the ones of the old tests (test_rx.py). Channel units are MSB first
# where the old FIFO byte was bit-reversed, so the host gets the wire byte.


ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"


def listing(name):
    return (ASM / name).read_text(encoding="utf-8")


async def ex_boot(dut, src, host_oe=0, host_val=0, od=0, busy=False):
    """Reset and load with uio6 driven high (busy) from reset (6.1), then the HostLink model.
    busy: the host stays busy until hl.release(). Returns (pads, mon, hl, task)."""
    pads, mon = await boot(dut, src, host_oe=host_oe | 1 << 6, host_val=host_val | 1 << 6, od=od)
    hl = HostLink(4)
    if busy:
        hl.busy()
    task = cocotb.start_soon(hl.run(dut, pads, mon, pre=1))
    return pads, mon, hl, task


def got_bytes(hl, ch=0):
    return [b for m in hl.taken() if m["ch"] == ch for b in m["bytes"]]


async def wait_bytes(dut, hl, n, ch=0, timeout=20000):
    for _ in range(timeout):
        if len(got_bytes(hl, ch)) >= n:
            return got_bytes(hl, ch)
        await tick(dut)
    raise AssertionError(f"host has {len(got_bytes(hl, ch))} of {n} bytes of ch{ch} after {timeout} clocks")


def clean(hl, what):
    """Every message framed by the host was taken, with loss 0."""
    bad = [(m["status"], m.get("loss")) for m in hl.msgs if m["status"] != "taken" or m["loss"]]
    assert not bad, f"{what}: messages not taken or with a loss: {bad}"


def ex_stop(*xs):
    for x in xs:
        x.cancel() if hasattr(x, "cancel") else x.stop()


# ---------------------------------------------------------------- uart_duplex.asm

UDX_RX, UDX_TX = 2, 4  # RX uio2 (pin 10), TX uo4


async def udx(dut, bclk, data, err=0.0, phase=0.37, busy=False, record=0):
    """Run uart_duplex. Returns (host bytes, TX frames, trace of the pins that are not link pins)."""
    src = listing("uart_duplex.asm").replace(".equ BIT, 16", f".equ BIT, {bclk}")
    pads, mon, hl, task = await ex_boot(dut, src, host_oe=1 << UDX_RX, host_val=1 << UDX_RX, busy=busy)
    await until_commit(dut, mon, is_ch(3), settle=2)  # ch0 listens from the CTL commit
    rows = []

    async def recorder():
        for _ in range(record):
            await tick(dut)
            rows.append((int(dut.uo_out.value) & 0xF0, int(dut.uio_out.value) & 0x3F, int(dut.uio_oe.value) & 0x3F))
    rec = cocotb.start_soon(recorder())
    bit_ns = round(bclk * rx.CLK_NS * (1 + err))
    tx = cocotb.start_soon(rx.uart_host_send(pads, UDX_RX, data, bit_ns, round((40 + phase) * rx.CLK_NS)))
    frames = cocotb.start_soon(rx.uart_pin_frames(dut, UDX_TX, bclk, 3, timeout=40 * bclk))
    got = None if busy else await wait_bytes(dut, hl, len(data), timeout=40 * bclk * len(data))
    await tx
    tx_frames = await frames
    await rec
    if not busy:
        await tick(dut, 100)
        got = got_bytes(hl)
        clean(hl, f"B={bclk}")
    ex_stop(task, mon, pads)
    return got, tx_frames, rows


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_uart_duplex(dut):
    """uart_duplex.asm: TX 0xB1 frames on uo4 while ch0 receives 8N1 on uio2: 16/52/104 clk/bit,
    +/-3%, every byte reaches the host once, in order, loss 0."""
    data = [0x5A, 0xC3, 0x0F, 0xF0]
    for bclk, err, phase in ((16, 0.0, 0.37), (16, +0.03, 0.81), (16, -0.03, 0.12), (52, 0.0, 0.55),
                             (104, +0.03, 0.2)):
        d = data if bclk < 100 else data[:2]
        got, frames, _ = await udx(dut, bclk, d, err, phase)
        assert got == d, f"B={bclk} err={err:+}: host got {[hex(b) for b in got]}"
        assert frames == [0xB1] * 3, f"B={bclk}: TX frames {frames}"


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_duplex_two_run_diff(dut):
    """uart_duplex with a host that takes the messages and with a host that is always busy: the
    pins that are not link pins are identical every cycle (TX does not depend on RX or the link)."""
    data = [0x5A, 0xC3, 0x0F]
    cycles = 16 * 10 * len(data) + 400
    _, _, with_host = await udx(dut, 16, data, record=cycles)
    _, _, busy = await udx(dut, 16, data, busy=True, record=cycles)
    assert len(with_host) == len(busy) == cycles
    for i, (a, b) in enumerate(zip(with_host, busy)):
        assert a == b, f"cycle {i}: host taking {a} host busy {b}"


# ---------------------------------------------------------------- spi_duplex.asm

@cocotb.test()
async def test_spi_duplex(dut):
    """spi_duplex.asm, SPI mode 0: 0xB1 out on MOSI (uo5) and 0x4D in on MISO (uio2) in the same
    frame. CS uo4, SCK uio3. The MISO byte reaches the host as the wire byte."""
    miso_b, miso = 2, 0x4D
    pads, mon, hl, task = await ex_boot(dut, listing("spi_duplex.asm"), host_oe=1 << miso_b)
    mosi_bits, k, prev_sck, cs_seen, rises = [], 0, 0, False, 0
    for _ in range(600):
        await tick(dut)
        uo, uio = int(dut.uo_out.value), int(dut.uio_out.value)
        cs, sck, mosi = (uo >> 4) & 1, (uio >> 3) & 1, (uo >> 5) & 1
        if not cs and not cs_seen:
            cs_seen = True
            assert not sck and (int(dut.uio_oe.value) >> 3) & 1, "SCK not driven low when CS fell"
            rx.set_host_bit(pads, miso_b, (miso >> 7) & 1)
        if cs_seen and not cs:
            if not prev_sck and sck:
                mosi_bits.append(mosi)
                rises += 1
            if prev_sck and not sck and k < 7:
                k += 1
                rx.set_host_bit(pads, miso_b, (miso >> (7 - k)) & 1)
        prev_sck = sck
        if cs_seen and cs:
            break
    assert cs_seen and rises == 8, f"cs={cs_seen} SCK rises {rises}"
    assert mosi_bits == [(0xB1 >> (7 - i)) & 1 for i in range(8)], f"MOSI {mosi_bits}"
    got = await wait_bytes(dut, hl, 1, timeout=400)
    await tick(dut, 100)
    assert got_bytes(hl) == [miso], f"host got {[hex(b) for b in got_bytes(hl)]}, want [0x4d]"
    clean(hl, "spi_duplex")
    ex_stop(task, mon, pads)


# ---------------------------------------------------------------- spi_target_rx.asm

# Channel RX in clock mode: SCK high and low >= 2 clocks (seen width, docs/channels.md section 5).
# The CS lead is >= 1: a rise before the CS fall is not in the frame (gate).
SPI_FAST = dict(high=2, low=2, bnd=2, lead=2, lag=0, gap=4)


async def spi_rx_case(dut, frames, t, busy=False, after=None):
    """From reset: play the frames, then 400 clocks. after: async fn(hl) run between the frames
    and that wait. Returns the HostLink."""
    pads, mon, hl, task = await ex_boot(dut, listing("spi_target_rx.asm"), host_oe=rx.SPI_PINS,
                                        host_val=1 << rx.CS_B, busy=busy)
    await until_commit(dut, mon, is_ch(3), settle=4)
    await rx.spi_play(dut, pads, rx.SpiSchedule(frames, **t), guard=False)
    if after is not None:
        await after(dut, pads, hl)
    await tick(dut, 400)
    assert int(dut.uio_oe.value) == 0x80, "a uio pin other than the link toggle is driven"
    ex_stop(task, mon, pads)
    return hl


def wire(frames):
    return [int("".join(map(str, f["bits"][j:j + 8])), 2) for f in frames if f["cs"]
            for j in range(0, len(f["bits"]), 8)]


@cocotb.test(timeout_time=60000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_spi_target_rx(dut):
    """spi_target_rx.asm: frames of 1, 2, 16 and 200 bytes back to back, fast (SCK high and low
    2 clocks) and slow, then 300 bytes fast. The host gets every wire byte once, in order, loss 0."""
    hl = await spi_rx_case(dut, [rx.spi_frame([0x01, 0xB1, 0x0F])], rx.SPI_SLOW)
    assert got_bytes(hl) == [0x01, 0xB1, 0x0F], f"hard-coded bytes: {got_bytes(hl)}"
    frames = [rx.spi_frame([0x01]), rx.spi_frame([0xB1, 0x0F]), rx.spi_frame(rx.spi_data(16, rx.SPI_SEED)),
              rx.spi_frame(rx.spi_data(200, rx.SPI_SEED + 1))]
    for name, t in (("slow", rx.SPI_SLOW), ("fast", SPI_FAST)):
        hl = await spi_rx_case(dut, frames, t)
        assert got_bytes(hl) == wire(frames), f"{name}: host bytes differ"
        clean(hl, name)
    frames = [rx.spi_frame(rx.spi_data(300, rx.SPI_SEED + 2))]
    hl = await spi_rx_case(dut, frames, SPI_FAST)
    assert got_bytes(hl) == wire(frames), "300 bytes: host bytes differ"
    clean(hl, "300 bytes")


@cocotb.test(timeout_time=30000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_spi_target_overflow(dut):
    """Host busy during 40 bytes: the store keeps 32, unit 33 is a loss (cause 1), 34..40 are not
    received (the channel waits for a restart point). The host then takes one message: loss 1,
    count 32, bytes 1..32. A frame after the ACK (next CS fall: restart point) arrives with loss 0."""
    data = rx.spi_data(40, rx.SPI_SEED + 3)

    async def after(dut, pads, hl):
        hl.release()
        await wait_bytes(dut, hl, 32, timeout=2000)
        await tick(dut, 40)  # the ACK is in
        await rx.spi_play(dut, pads, rx.SpiSchedule([rx.spi_frame([0x01, 0xB1])], **SPI_FAST), guard=False)
    hl = await spi_rx_case(dut, [rx.spi_frame(data)], SPI_FAST, busy=True, after=after)
    t = hl.taken()
    assert [(m["loss"], m["count"]) for m in t[:1]] == [(1, 32)], f"first message {[(m['loss'], m['count']) for m in t]}"
    assert got_bytes(hl) == data[:32] + [0x01, 0xB1], f"host bytes {[hex(b) for b in got_bytes(hl)]}"
    assert all(m["loss"] == 0 for m in t[1:]), "a loss after the restart"


@cocotb.test(timeout_time=30000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_spi_target_cs(dut):
    """SCK traffic with CS high (another target) adds no byte: before, between and after our frames,
    and from the load on (the channel starts while the foreign traffic runs)."""
    junk = rx.wire_bits([0x6B])[:5] + rx.wire_bits([0xC8])[:7]  # 12 bits: not whole bytes
    a, b = [0x01, 0xB1, 0x0F], [0xAA, 0x55, 0x80]
    for t in (SPI_FAST, rx.SPI_SLOW):
        frames = [rx.spi_frame(bits=junk, cs=False), rx.spi_frame(a, gap=12), rx.spi_frame(bits=junk, cs=False),
                  rx.spi_frame(b, gap=40), rx.spi_frame(bits=junk, cs=False)]
        hl = await spi_rx_case(dut, frames, dict(t, lag=4, gap=12))
        assert got_bytes(hl) == a + b, f"host bytes {[hex(x) for x in got_bytes(hl)]}"
        clean(hl, "foreign")
    for pre in range(4):  # foreign traffic during the setup, every phase of a 4-clock SCK
        pads, mon, hl, task = await ex_boot(dut, listing("spi_target_rx.asm"), host_oe=rx.SPI_PINS,
                                            host_val=1 << rx.CS_B)
        await rx.spi_play(dut, pads, rx.SpiSchedule([rx.spi_frame(bits=junk * 3, cs=False)],
                                                    **dict(SPI_FAST, pre=pre + 1)), guard=False)
        assert mon.commits(is_ch(3)), "fixture: the CTL did not commit during the foreign traffic"
        await rx.spi_play(dut, pads, rx.SpiSchedule([rx.spi_frame(a)], **SPI_FAST), guard=False)
        await tick(dut, 300)
        assert got_bytes(hl) == a, f"phase {pre}: host bytes {[hex(x) for x in got_bytes(hl)]}"
        clean(hl, f"phase {pre}")
        ex_stop(task, mon, pads)


@cocotb.test(timeout_time=30000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_spi_target_mid_byte_cs(dut):
    """CS rises after 11 bits: 0xB1 is received, the 3 bits are dropped and the link reports a loss
    right after 0xB1 (cause 2). The next frame after the ACK of the loss arrives with loss 0."""
    f1 = rx.wire_bits([0xB1]) + [1, 0, 1]

    async def after(dut, pads, hl):
        for _ in range(2000):
            if any(m["loss"] for m in hl.taken()):
                break
            await tick(dut)
        await tick(dut, 40)  # the ACK of the loss message is in
        await rx.spi_play(dut, pads, rx.SpiSchedule([rx.spi_frame([0x01, 0x80])], **rx.SPI_SLOW), guard=False)
    hl = await spi_rx_case(dut, [rx.spi_frame(bits=f1)], rx.SPI_SLOW, after=after)
    t = hl.taken()
    at = [sum(m["count"] for m in t[:i]) + m["count"] for i, m in enumerate(t) if m["loss"]]
    assert at == [1], f"loss after byte(s) {at}, want one loss after byte 1: {[(m['loss'], m['count']) for m in t]}"
    assert got_bytes(hl) == [0xB1, 0x01, 0x80], f"host bytes {[hex(x) for x in got_bytes(hl)]}"


# ---------------------------------------------------------------- i2c_read.asm

@cocotb.test()
async def test_i2c_read(dut):
    """i2c_read.asm: ACK/NACK, repeated START, stretching, STOP; the host gets each read byte."""
    data = [0x3C, 0xE7, 0x81]
    pads, mon, hl, task = await ex_boot(dut, listing("i2c_read.asm"), od=rx.I2C_OD)
    target = rx.I2CTarget(dut, pads, data + [0x00], {"first": 40, "mid": 25})
    rule = rx.SdaRule(dut)
    await wait_bytes(dut, hl, len(data), timeout=6000)
    await tick(dut, 200)
    ex_stop(target, rule, task, mon, pads)
    assert got_bytes(hl) == data, f"host got {[hex(b) for b in got_bytes(hl)]}"
    clean(hl, "i2c_read")
    assert target.addrs == [0xA1, 0xA1], f"addresses {[hex(a) for a in target.addrs]}"
    assert target.acks == [0, 1, 1], f"controller ACK/NACK {target.acks}"
    assert target.starts == 2 and target.stops == 1, f"starts {target.starts} stops {target.stops}"
    assert target.held >= 40, f"controller did not wait for the stretch ({target.held})"
    # Chip SDA changes with SCL high: only START (drive), Sr (drive), STOP (release).
    assert [oe for _, oe in rule.high] == [1, 1, 0], f"SDA changed with SCL high: {rule.high}"


# ---------------------------------------------------------------- I2C target listings (2.2)
# i2c_target_burst.asm and i2c_target_rt.asm run ch0 as the I2C target in hardware: address 0x50,
# SDA uio2, SCL uio3, E = 4, N field 8 (the host gets 9-bit units {F, byte}, F = 1 on the pointer
# byte). The core does not poll the bus. Expected values come from the bank model of 2.2.

def host_units(hl):
    return [u for m in hl.taken() if m["ch"] == 0 for u in HostLink.units(m, 9)]


async def wait_units(dut, hl, n, timeout=20000):
    for _ in range(timeout):
        if len(host_units(hl)) >= n:
            return host_units(hl)
        await tick(dut)
    raise AssertionError(f"host has {len(host_units(hl))} of {n} units after {timeout} clocks")


class Regs:
    """Bank model (2.2): 64 byte registers, pointer P wraps at 64. A write: the first byte sets P
    (bits 5:0), each later byte goes to register P, then P + 1. A read returns P, then P + 1."""

    def __init__(self, regs):
        self.r, self.p = list(regs), 0

    def write(self, d):
        if d:
            self.p = d[0] & 0x3F
            for b in d[1:]:
                self.r[self.p] = b
                self.p = (self.p + 1) & 0x3F

    def read(self, n):
        v = [self.r[(self.p + i) & 0x3F] for i in range(n)]
        self.p = (self.p + n) & 0x3F
        return v


async def xfer(dut, pads, frames, half, hold=None, pre=0):
    """frames = [(addr, data)]: data = write bytes, or an int n = read n bytes (the last NACKed).
    Joined by repeated STARTs, then STOP. Data bytes go on the bus also after a NACK.
    Returns the controller and, per frame, (address ACK bit, data ACK bits or read bytes)."""
    ctl = rx.I2CController(dut, pads, half, half, hold)
    await ctl._wait(30 + pre)  # bus free time
    await ctl.start()
    out = []
    for i, (addr, data) in enumerate(frames):
        if i:
            await ctl.rstart()
        rd = isinstance(data, int)
        a = await ctl.write_byte(addr << 1 | rd)
        out.append((a, [await ctl.read_byte(ack=j < data - 1) for j in range(data)] if rd
                    else [await ctl.write_byte(b) for b in data]))
    await ctl.stop()
    return ctl, out


async def i2c_case(dut, pads, hl, regs, frames, half, hold=None, stretch=False, pre=0):
    """One transfer, then 400 clocks. 0x50: address and write bytes ACKed, reads from the bank
    model, write bytes to the host as units. Other addresses: NACK, reads 0xFF, SDA never driven.
    stretch = False: the controller never sees SCL held."""
    sda, n0 = [], len(host_units(hl))

    async def watch():
        while True:
            await tick(dut)
            sda.append(int(dut.uio_oe.value) >> rx.SDA & 1)
    w = cocotb.start_soon(watch())
    ctl, out = await xfer(dut, pads, frames, half, hold, pre)
    want = []
    for (a, d), (aa, r) in zip(frames, out):
        hit = a == 0x50
        assert aa == (not hit), f"address {a:#04x}: ACK bit {aa}"
        if isinstance(d, int):
            v = regs.read(d) if hit else [0xFF] * d
            assert r == v, f"read of {a:#04x}: {[hex(x) for x in r]}, want {[hex(x) for x in v]}"
        else:
            assert r == [int(not hit)] * len(d), f"address {a:#04x}: data ACK bits {r}"
            if hit:
                regs.write(d)
                want += [0x100 | x for x in d[:1]] + d[1:]
    await tick(dut, 400)
    w.cancel()
    got = host_units(hl)[n0:]
    assert got == want, f"host units {[hex(x) for x in got]}, want {[hex(x) for x in want]}"
    assert stretch or ctl.stretched == 0, f"SCL held {ctl.stretched} clocks"
    assert any(a == 0x50 for a, _ in frames) or not any(sda), "chip drove SDA in a transfer it must ignore"
    return ctl


# ---------------------------------------------------------------- i2c_target_rt.asm
RT_MAP = [0x4C, 0x06, None, 0x5A]  # ID, VERSION, TICKS, STATUS (the listing header)


async def rt_start(dut):
    pads, mon, hl, task = await ex_boot(dut, listing("i2c_target_rt.asm"), od=rx.I2C_OD)
    await until_commit(dut, mon, is_ch(3), settle=200)  # CTL start + link, then the first refresh
    return pads, mon, hl, [task, mon, pads]


def rt_regs(ticks):
    return Regs(RT_MAP[:2] + [ticks] + RT_MAP[3:] + [0] * 60)


async def rt_ticks(dut, pads, half=20):
    _, out = await xfer(dut, pads, [(0x50, [0x02]), (0x50, 1)], half)
    return out[1][1][0]


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_round_trip(dut):
    """i2c_target_rt.asm: the register map reads back (ID 4C, VERSION 06, TICKS, STATUS 5A); a write
    of 5C A3 to registers 10, 11 reads back; the host gets the write log (pointer units F = 1, then
    the data). TICKS steps down once per refresh (period 4,096 to 4,096 + 64 clocks, the WAIT timeout
    plus the loop). SDA changes only while SCL is low."""
    pads, mon, hl, stop = await rt_start(dut)
    rule = rx.SdaRule(dut)
    t0, e0 = await rt_ticks(dut, pads), mon.e
    regs = rt_regs(None)  # TICKS is read only by rt_ticks
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x00]), (0x50, 2)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x03]), (0x50, 1)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x10, 0x5C, 0xA3])], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x10]), (0x50, 2)], 20, stretch=True)
    await tick(dut, 9000)
    t1, e1 = await rt_ticks(dut, pads), mon.e
    n = (t0 - t1) & 0xFF
    assert (e1 - e0) // (4096 + 64) <= n <= -(-(e1 - e0) // 4096), f"TICKS {t0} -> {t1} in {e1 - e0} clocks"
    want = [0x102, 0x100, 0x103, 0x110, 0x5C, 0xA3, 0x110, 0x102]
    assert host_units(hl) == want, f"write log {[hex(x) for x in host_units(hl)]}"
    clean(hl, "round trip")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_cases(dut):
    """i2c_target_rt.asm: address 0x51 (write and read) NACKed, SDA never driven, nothing to the host.
    After a write to ID (register 0), the next refresh restores 4C; a write to register 20 stays. 8 transfers at 8 phases against the refresh loop. 100 kHz at 60 MHz (300/300 clocks)."""
    pads, mon, hl, stop = await rt_start(dut)
    rule = rx.SdaRule(dut)
    regs = rt_regs(None)
    await i2c_case(dut, pads, hl, regs, [(0x51, [0x00, 0x42]), (0x51, 2)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x00, 0x99]), (0x50, [0x20, 0x77])], 20, stretch=True)
    await tick(dut, 4096 + 200)  # one refresh
    regs.r[0] = 0x4C
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x00]), (0x50, 2)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x20]), (0x50, 1)], 20, stretch=True)
    for k in range(8):  # register 0x28 + k, START 517 clocks later each time
        d = (0x3C + 0x45 * k) & 0xFF
        await i2c_case(dut, pads, hl, regs, [(0x50, [0x28 + k, d]), (0x50, [0x28 + k]), (0x50, 1)], 20,
                       stretch=True, pre=517 * k)
    # 100 kHz: no SCL hold seen by the controller
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x30, 0xC9, 0x36]), (0x50, [0x30]), (0x50, 2)], 300)
    clean(hl, "cases")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


# ---------------------------------------------------------------- i2c_target_burst.asm
BURST_REGS = [b for i in range(32) for b in (0x20 - i, 0xA5)]  # entry i = {A5, 20 - i}


async def burst_start(dut, busy=False):
    pads, mon, hl, task = await ex_boot(dut, listing("i2c_target_burst.asm"), od=rx.I2C_OD, busy=busy)
    await until_commit(dut, mon, is_ch(3), settle=4)  # setup and fill done
    return pads, hl, rx.SdaRule(dut), [task, mon, pads]


ALL = [(0x50, [0x00]), (0x50, 64)]  # read the whole bank


@cocotb.test(timeout_time=5000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst(dut):
    """i2c_target_burst.asm: the filled bank reads back. Writes of 1, 2, 16, 200 bytes (the 200 wrap
    the bank 3 times), repeated START, write then read back, address-only write, wrong addresses
    (0x00 = general call) with write and read frames. SCL 20/20 (the chip holds SCL in its SDA
    update, E = 4). At the end the whole bank equals the model."""
    pads, hl, rule, stop = await burst_start(dut)
    regs = Regs(BURST_REGS)
    await i2c_case(dut, pads, hl, regs, ALL, 20, stretch=True)
    for n, seed in ((1, 0x5A), (2, 0xC3), (16, 0x01), (200, 0x96)):
        await i2c_case(dut, pads, hl, regs, [(0x50, rx.burst_data(n, seed))], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x12, 0xF0]), (0x50, [0x7E])], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, [0x05, 0x11, 0x22]), (0x50, [0x05]), (0x50, 3)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, [(0x50, []), (0x50, 2)], 20, stretch=True)  # P unchanged
    # 0xA0 in the data is the target write address: an idle target that saw a false START would ACK it.
    for addr in (0x51, 0x10, 0x00):
        await i2c_case(dut, pads, hl, regs, [(addr, [0xA0, 0x12, 0xCD]), (addr, 2)], 20, stretch=True)
    await i2c_case(dut, pads, hl, regs, ALL, 20, stretch=True)
    clean(hl, "burst")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


async def release_on_hold(dut, hl, n):
    """Host busy until the chip has held SCL for n clocks in a row."""
    k = 0
    while k < n:
        await tick(dut)
        k = k + 1 if int(dut.uio_oe.value) >> rx.SCL & 1 else 0
    hl.release()


@cocotb.test(timeout_time=3000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst_full(dut):
    """i2c_target_burst.asm, store full (2.2, section 1): host busy, 40-byte write (pointer + 39).
    (b) Units 1..32 fill the store part, byte 33 is held 4,096 clocks, then NACKed and not stored;
    34..40 NACKed (target idle). Host ready: units 1..32, loss 0. The bank has bytes 2..32 only.
    (a) Host busy again, 40-byte write: the host gets ready after 200 clocks of SCL hold: all 40
    ACKed and delivered, loss 0. The whole bank equals the model after (b) and after (a)."""
    pads, hl, rule, stop = await burst_start(dut, busy=True)
    regs = Regs(BURST_REGS)
    data = rx.burst_data(40, 0x33)
    ctl, out = await xfer(dut, pads, [(0x50, data)], 20)
    assert out == [(0, [0] * 32 + [1] * 8)], f"ACK bits {out}"
    assert ctl.stretched >= 4096, f"SCL held {ctl.stretched} clocks"
    regs.write(data[:32])
    hl.release()
    want = [0x100 | data[0]] + data[1:32]
    assert await wait_units(dut, hl, 32, timeout=3000) == want, f"host units {host_units(hl)}"
    await i2c_case(dut, pads, hl, regs, ALL, 20, stretch=True)  # byte 33 is not in the bank
    want += [0x100]
    hl.busy()
    data2 = rx.burst_data(40, 0x0C)
    cocotb.start_soon(release_on_hold(dut, hl, 200))
    ctl, out = await xfer(dut, pads, [(0x50, data2)], 20)
    assert out == [(0, [0] * 40)] and ctl.stretched >= 200, f"ACK bits {out}, SCL held {ctl.stretched}"
    regs.write(data2)
    want += [0x100 | data2[0]] + data2[1:]
    assert await wait_units(dut, hl, 73, timeout=3000) == want, f"host units {host_units(hl)}"
    await i2c_case(dut, pads, hl, regs, ALL, 20, stretch=True)
    clean(hl, "full")
    assert not any(m["loss"] for m in hl.msgs), "a loss"
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(timeout_time=4000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst_400k(dut):
    """i2c_target_burst.asm at 400 kHz for 60 MHz (SCL low 75, high 75 clocks: no SCL hold seen) and at
    SCL low 11, high 11 (the chip holds SCL in each SDA update). Each also with SDA changed on the SCL
    fall clock (hold 0). Write 16 + 4 bytes, read them back."""
    pads, hl, rule, stop = await burst_start(dut)
    regs = Regs(BURST_REGS)
    frames = [(0x50, rx.burst_data(16, 0x2D)), (0x50, [0x30, 0x80, 0x01, 0xFF, 0x00]),
              (0x50, [0x2D]), (0x50, 15), (0x50, [0x30]), (0x50, 4)]
    for half in (75, 11):
        await i2c_case(dut, pads, hl, regs, frames, half, stretch=half < 75)
        await i2c_case(dut, pads, hl, regs, frames, half, hold=0, stretch=half < 75)
    clean(hl, "400k")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"
