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


# ---------------------------------------------------------------- i2c_target_rt.asm

async def rt_reply(dut, hl, n0):
    """Host: when D (byte n0 of ch0) arrives, send reply_of(D) on ch2: bit on ui_in[0], then a
    toggle of ui_in[1], MSB first, each level 2 clocks."""
    d = (await wait_bytes(dut, hl, n0 + 1, timeout=20000))[n0]
    r = rx.reply_of(d)
    for i in range(7, -1, -1):
        dut.ui_in.value = (int(dut.ui_in.value) & ~1) | ((r >> i) & 1)
        await tick(dut, 2)
        dut.ui_in.value = int(dut.ui_in.value) ^ 2
        await tick(dut, 2)
    return d


async def rt_round(dut, pads, hl, d, low, high, pre=0, answer=True, addr=0x50):
    ctl = rx.I2CController(dut, pads, low, high)
    await ctl._wait(30 + pre)  # bus free time; the target is back in its idle poll
    await ctl.start()
    ack = await ctl.write_byte(addr << 1)
    if addr != 0x50:
        await ctl.stop()
        return ack, None, None, ctl
    assert ack == 0, "address (write) not ACKed"
    n0 = len(got_bytes(hl))
    assert await ctl.write_byte(d) == 0, "data byte not ACKed"
    hosted = cocotb.start_soon(rt_reply(dut, hl, n0)) if answer else None
    await ctl.rstart()
    assert await ctl.write_byte((addr << 1) | 1) == 0, "address (read) not ACKed"
    r = await ctl.read_byte(ack=False)
    await ctl.stop()
    seen = await hosted if answer else (await wait_bytes(dut, hl, n0 + 1, timeout=400))[n0]
    return ack, r, seen, ctl


async def rt_start(dut):
    pads, mon, hl, task = await ex_boot(dut, listing("i2c_target_rt.asm"), od=rx.I2C_OD)
    dut.ui_in.value = 0  # ch2 lines idle before the CTL start
    await until_commit(dut, mon, is_ch(3), settle=4)  # setup done (the old test waited for HCFG)
    return pads, hl, [task, mon, pads]


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_round_trip(dut):
    """i2c_target_rt.asm: D reaches the host, the live host reply goes out in the same transfer
    (repeated START, read), the target stretches SCL for it. SDA changes only with SCL low."""
    pads, hl, stop = await rt_start(dut)
    rule = rx.SdaRule(dut)
    for d in (0x5C, 0xA3):
        _, r, seen, ctl = await rt_round(dut, pads, hl, d, 20, 20)
        assert seen == d, f"host saw {seen:#04x}, controller wrote {d:#04x}"
        assert r == rx.reply_of(d), f"controller read {r:#04x}, want {rx.reply_of(d):#04x}"
        assert ctl.stretched > 0, "target did not stretch SCL for the host reply"
    clean(hl, "round trip")
    assert got_bytes(hl) == [0x5C, 0xA3], f"host bytes {got_bytes(hl)}"
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_cases(dut):
    """Address mismatch, timeout reply 0xFF, START at 8 phases of the idle poll, 100 kHz at 600 clk/bit."""
    pads, hl, stop = await rt_start(dut)
    rule = rx.SdaRule(dut)
    driven = []

    async def watch():
        while True:
            await tick(dut)
            driven.append(int(dut.uio_oe.value) & rx.I2C_OD)
    w = cocotb.start_soon(watch())
    ack, *_ = await rt_round(dut, pads, hl, 0, 20, 20, addr=0x51)
    w.cancel()
    assert ack == 1, "mismatched address was ACKed"
    assert not any(driven), "chip drove SDA/SCL on a mismatched address"
    _, r, _, _ = await rt_round(dut, pads, hl, 0x42, 20, 20)
    assert r == rx.reply_of(0x42)
    # Timeout: the host never answers -> 0xFF. D still reaches the host.
    _, r, seen, _ = await rt_round(dut, pads, hl, 0x17, 20, 20, answer=False)
    assert r == 0xFF and seen == 0x17, f"timeout reply {r:#04x} (want 0xff), host saw {seen:#04x}"
    await tick(dut, 200)
    assert got_bytes(hl) == [0x42, 0x17], f"host bytes {got_bytes(hl)}: the mismatched transfer added one"
    clean(hl, "cases")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"

    for k in range(8):  # START at 8 phase steps across one idle poll loop
        pads, hl, stop = await rt_start(dut)
        _, r, seen, _ = await rt_round(dut, pads, hl, 0x96, 20, 20, pre=k)
        assert (seen, r) == (0x96, rx.reply_of(0x96)), f"phase {k}: seen {seen} reply {r}"
        ex_stop(*stop)

    pads, hl, stop = await rt_start(dut)  # 100 kHz at 60 MHz: 600 clocks per bit
    rule = rx.SdaRule(dut)
    _, r, seen, _ = await rt_round(dut, pads, hl, 0xC9, 300, 300)
    ex_stop(rule, *stop)
    assert (seen, r) == (0xC9, rx.reply_of(0xC9))
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


# ---------------------------------------------------------------- i2c_target_burst.asm

async def burst_start(dut, busy=False):
    pads, mon, hl, task = await ex_boot(dut, listing("i2c_target_burst.asm"), od=rx.I2C_OD, busy=busy)
    await until_commit(dut, mon, is_ch(3), settle=4)  # setup done (the old test waited for HCFG)
    return pads, hl, rx.SdaRule(dut), [task, mon, pads]


async def burst_case(dut, pads, hl, frames, half, hold=None, quiet=False, keep=None):
    """One transfer, then 400 clocks. Only 0x50 writes are ACKed and reach the host.
    quiet: the chip must not drive SDA or SCL. Never: SCL drive or stretch. keep: bytes the host
    gets (default all 0x50 write bytes)."""
    oe, n0 = [], len(got_bytes(hl))

    async def watch():
        while True:
            await tick(dut)
            oe.append(int(dut.uio_oe.value) & rx.I2C_OD)
    w = cocotb.start_soon(watch())
    ctl, acks = await rx.burst_write(dut, pads, frames, half, hold)
    ok = [(a, d) for a, d in frames if a == 0x50 and d is not None]
    for (a, d), (aa, da) in zip(frames, acks):
        hit = (a, d) in ok
        assert aa == (not hit), f"address {a:#04x} data {d}: ACK bit {aa}"
        assert da == [int(not hit)] * len(d or []), f"address {a:#04x}: data ACK bits {da}"
    want = [b for _, d in ok for b in d] if keep is None else keep
    await tick(dut, 400)
    w.cancel()
    got = got_bytes(hl)[n0:]
    assert got == want, f"host bytes {[hex(b) for b in got]}, want {[hex(b) for b in want]}"
    assert ctl.stretched == 0, f"target stretched SCL for {ctl.stretched} clocks"
    assert not any(v & (1 << rx.SCL) for v in oe), "chip drove SCL"
    assert not (quiet and any(oe)), "chip drove SDA/SCL in a transfer it must ignore"


@cocotb.test(timeout_time=5000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst(dut):
    """i2c_target_burst.asm: writes of 1, 2, 16, 200 bytes, repeated START, reads, wrong addresses."""
    pads, hl, rule, stop = await burst_start(dut)
    for n, seed in ((1, 0x5A), (2, 0xC3), (16, 0x01), (200, 0x96)):
        await burst_case(dut, pads, hl, [(0x50, rx.burst_data(n, seed))], 20)
    # Repeated START ends a write; the next frame is decoded again.
    await burst_case(dut, pads, hl, [(0x50, [0x12, 0xF0]), (0x50, [0x7E])], 20)
    # Read 0xA1: no ACK, no drive. After a write and Sr: no ACK, only the written byte.
    await burst_case(dut, pads, hl, [(0x50, None)], 20, quiet=True)
    await burst_case(dut, pads, hl, [(0x50, [0x12]), (0x50, None)], 20)
    # Wrong addresses (0x00 = general call) with data on the bus. 0xA0 in the data
    # is the target write address: an idle target that saw a false START would ACK it.
    for addr in (0x51, 0x10, 0x00):
        await burst_case(dut, pads, hl, [(addr, [0xA0, 0x12, 0xCD])], 20, quiet=True)
    await burst_case(dut, pads, hl, [(0x50, [0x3C])], 20)
    clean(hl, "burst")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(timeout_time=3000, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst_full(dut):
    """40-byte write with the host busy: all ACKed (a full store does not NACK), the store keeps 32,
    byte 33 is a loss (cause 1), 34..40 are not received. Host ready: one message, loss 1, count 32,
    bytes 1..32. The next write (channel restart by CTL start, 3.4) arrives with loss 0."""
    pads, hl, rule, stop = await burst_start(dut, busy=True)
    data = rx.burst_data(40, 0x33)
    await burst_case(dut, pads, hl, [(0x50, data)], 20, keep=[])
    hl.release()
    await wait_bytes(dut, hl, 32, timeout=2000)
    await burst_case(dut, pads, hl, [(0x50, [0x3C, 0xC3])], 20, keep=[0x3C, 0xC3])
    t = hl.taken()
    assert (t[0]["loss"], t[0]["count"]) == (1, 32), f"messages {[(m['loss'], m['count']) for m in t]}"
    assert got_bytes(hl) == data[:32] + [0x3C, 0xC3], f"host bytes {[hex(b) for b in got_bytes(hl)]}"
    assert all(m["loss"] == 0 for m in t[1:]), "a loss after the restart"
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"


@cocotb.test(timeout_time=1500, timeout_unit="ms", skip=rx.GL)  # until_commit reads RTL signals
async def test_i2c_target_burst_400k(dut):
    """i2c_target_burst.asm at 400 kHz for 60 MHz (SCL low 75, high 75 clocks) and at SCL low 11,
    high 11. Each also with SDA changed on the SCL fall clock (hold 0)."""
    pads, hl, rule, stop = await burst_start(dut)
    frames = [(0x50, rx.burst_data(16, 0x2D)), (0x50, [0x80, 0x01, 0xFF, 0x00])]
    for half in (75, 11):
        await burst_case(dut, pads, hl, frames, half)
        await burst_case(dut, pads, hl, frames, half, hold=0)
    clean(hl, "400k")
    ex_stop(rule, *stop)
    assert rule.high == [], f"chip changed SDA while SCL high: {rule.high}"
