# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import functools
import os
import random
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly, Timer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "asm"))
from assemble import assemble  # noqa: E402
from eth_tx import ETH_TX, WIRE, expect_runs  # noqa: E402
from usb_tx import DUMMY_PACKETS, USB_DM, USB_DP, build_dummy_tx  # noqa: E402

ASM = Path(__file__).resolve().parents[1] / "asm" / "examples"
GOLDEN = Path(__file__).resolve().parent / "golden"
GL = os.environ.get("GATES") == "yes"


def _hex(sig):
    v = sig.value
    return format(int(v), "02x") if v.is_resolvable else str(v)


def golden(func):
    """Record pins (and pc/halted in RTL) every clock; diff against test/golden.

    Row i is the state at RisingEdge+ReadOnly of the test's i-th clock edge.
    GOLDEN_WRITE=1 rewrites the file and then fails the test (a write is never a pass).
    """
    @functools.wraps(func)
    async def wrapper(dut, **kwargs):
        name = func.__name__ + "".join(f"_{k}={v}" for k, v in sorted(kwargs.items()))
        rows = []

        async def record():
            while True:
                await RisingEdge(dut.clk)
                await ReadOnly()
                row = [_hex(s) for s in (dut.uo_out, dut.uio_out, dut.uio_oe, dut.ui_in, dut.uio_in)]
                dp = engine(dut)
                if dp is not None:
                    row += [_hex(dp.pc), str(dp.halted.value)]
                rows.append(" ".join(row))

        task = cocotb.start_soon(record())
        await func(dut, **kwargs)
        task.cancel()
        path = GOLDEN / f"{name}.txt"
        if os.environ.get("GOLDEN_WRITE"):
            GOLDEN.mkdir(exist_ok=True)
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
            raise AssertionError(f"golden {name} written; rerun without GOLDEN_WRITE to check")
        want = path.read_text(encoding="utf-8").splitlines()
        width = 5 if GL else 7
        got = [" ".join(r.split()[:width]) for r in rows]
        want = [" ".join(r.split()[:width]) for r in want]
        for i, (g, w) in enumerate(zip(got, want)):
            assert g == w, f"golden {name}: cycle {i} got '{g}' want '{w}'"
        assert len(got) == len(want), f"golden {name}: {len(got)} cycles, want {len(want)}"

    return wrapper


async def clock_edge(dut):
    await RisingEdge(dut.clk)
    await ReadOnly()
    await Timer(1, unit="ns")


async def byte_strobe(dut, code, data):
    """Present one byte. The strobe returns to idle before the next byte."""
    dut.ui_in.value = data
    dut.uio_in.value = code
    await clock_edge(dut)
    dut.uio_in.value = 0
    await clock_edge(dut)


async def load_program(dut, words):
    for index, word in enumerate(words):
        last = index == len(words) - 1
        await byte_strobe(dut, 0b01, word & 0xFF)
        await byte_strobe(dut, 0b10 if last else 0b01, (word >> 8) & 0xFF)


def loader(dut):
    try:
        return dut.DUT.imem
    except AttributeError:
        return None


def engine(dut):
    try:
        return dut.DUT.datapath
    except AttributeError:
        return None


def payload(dut):
    try:
        return dut.DUT.dmem
    except AttributeError:
        return None


async def bus_settle(dut):
    """The host bus is synchronized in leonidas.sv: a byte lands 3 clocks after its strobe."""
    for _ in range(3):
        await clock_edge(dut)


async def load_dmem(dut, data):
    for byte in data:
        await byte_strobe(dut, 0b11, byte)


def pin_byte(level):
    return 0xFF if level else 0xFD


def rf_at(dp, index):
    return int(dp.regs.mem[index].value)


@cocotb.test()
@golden
async def test_uart_program(dut):
    """UART and SPI on the compressed ISA (R0-R7, PSET, OUT, …)."""
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.clk.value = 0
    dut.rst_n.value = 0
    await Timer(1, unit="ns")
    Clock(dut.clk, 10, unit="us").start()

    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)
    imem = loader(dut)

    await byte_strobe(dut, 0b01, 0xCD)
    await byte_strobe(dut, 0b01, 0xAB)
    await byte_strobe(dut, 0b01, 0x34)
    await byte_strobe(dut, 0b01, 0x12)
    await bus_settle(dut)
    assert int(dut.uo_out.value) == 0xFF
    if imem is not None:
        assert int(imem.running.value) == 0
        assert int(imem.wr_addr.value) == 2

    dut.rst_n.value = 0
    dut.uio_in.value = 0
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)

    dut.ui_in.value = 0x55
    dut.uio_in.value = 0b01
    await clock_edge(dut)
    await clock_edge(dut)
    await clock_edge(dut)
    await bus_settle(dut)
    assert int(dut.uo_out.value) == 0xFF
    if imem is not None:
        assert int(imem.half.value) == 1
        assert int(imem.wr_addr.value) == 0

    dut.uio_in.value = 0
    await clock_edge(dut)
    dut.uio_in.value = 0b11
    await clock_edge(dut)
    dut.uio_in.value = 0
    await clock_edge(dut)
    await bus_settle(dut)
    assert int(dut.uo_out.value) == 0xFF
    if imem is not None:
        assert int(imem.half.value) == 1
        assert int(imem.running.value) == 0
    mem = payload(dut)
    if mem is not None:
        assert int(mem.wptr.value) == 1
        assert int(mem.sram.mem[0].value) == 0x55

    dut.rst_n.value = 0
    dut.uio_in.value = 0
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)

    uart = assemble((ASM / "uart.asm").read_text(encoding="utf-8"))
    await load_program(dut, uart)

    expect = [pin_byte(0)] * 16
    for bit in (1, 0, 0, 0, 1, 1, 0, 1):
        expect += [pin_byte(bit)] * 16
    expect += [pin_byte(1)] * 16

    got = [int(dut.uo_out.value)]
    for _ in range(4 + len(expect) + 16):
        await clock_edge(dut)
        got.append(int(dut.uo_out.value))
    while got and got[0] == pin_byte(1):
        got.pop(0)
    got = got[: len(expect)]
    assert got == expect, f"UART pin mismatch\n got {got}\n exp {expect}"

    for _ in range(4):
        await clock_edge(dut)
        assert int(dut.uo_out.value) == 0xFF

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0
        assert rf_at(dp, 1) == 0

    # SPI: LDI R0 with bit-reversed 0xB1; OUT is LSB-first.
    dut.rst_n.value = 0
    dut.uio_in.value = 0
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)

    spi = assemble((ASM / "spi.asm").read_text(encoding="utf-8"))
    await load_program(dut, spi)

    samples = [int(dut.uo_out.value)]
    for _ in range(799):
        await clock_edge(dut)
        samples.append(int(dut.uo_out.value))

    for sample in samples:
        assert sample & 0b11100011 == 0b11100011, f"unexpected pin {sample:#04x}"

    def bit(sample, index):
        return (sample >> index) & 1

    cs_low = [i for i, sample in enumerate(samples) if bit(sample, 2) == 0]
    assert cs_low, "CS never fell"
    assert cs_low[-1] - cs_low[0] + 1 == len(cs_low), "CS rose mid-frame"
    assert cs_low[-1] < len(samples) - 1, "CS still low at end"

    frame = samples[cs_low[0] : cs_low[-1] + 1]
    assert bit(frame[0], 3) == 0, "SCK high when CS fell"

    sck = [bit(s, 3) for s in frame]
    sck_runs = usb_runs(sck)
    # Idle-low setup, then 8 highs. Interior lows are HALF; MOSI OUT is
    # subtracted from the low PSET so visible high == visible low == 8.
    highs = [n for level, n in sck_runs if level == 1]
    lows = [n for level, n in sck_runs if level == 0]
    assert highs == [8] * 8, f"SCK high runs {highs}, want eight 8s"
    assert len(lows) >= 8, f"SCK low runs {lows}"
    assert lows[1:8] == [8] * 7, f"SCK interior lows {lows[1:8]}, want seven 8s"

    bits = []
    for prev, cur in zip(frame, frame[1:]):
        mosi = bit(cur, 4)
        if bit(prev, 3) == 0 and bit(cur, 3) == 1:
            assert bit(prev, 4) == mosi, "MOSI changed on SCK rise"
            bits.append(mosi)
        if bit(cur, 3) == 1:
            assert mosi == bits[-1], "MOSI changed while SCK high"
    assert bits == [1, 0, 1, 1, 0, 0, 0, 1], f"MOSI bits {bits}"

    after = samples[cs_low[-1] + 1]
    assert bit(after, 2) == 1 and bit(after, 3) == 0

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0
        assert rf_at(dp, 1) == 0


@cocotb.test()
@cocotb.parametrize(ack_address=[True, False])
@golden
async def test_i2c_write(dut, ack_address):
    """A target stretches SCL and either accepts or rejects the address."""
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.clk.value = 0
    dut.rst_n.value = 0
    dut.uio_in.value = 0
    await Timer(1, unit="ns")
    Clock(dut.clk, 10, unit="us").start()
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)

    await load_program(dut, assemble((ASM / "i2c_write.asm").read_text()))

    dut.uio_in.value = 0b1100

    expected_bytes = [0xA0, 0xB1] if ack_address else [0xA0]
    bits = []
    byte_bits = 0
    prev_sda, prev_scl = 1, 1
    saw_start = False
    saw_stop = False
    ack_phase = False
    sampled_bit = None
    bytes_done = 0
    stretch_left = 0
    stretched = 0
    for _ in range(4000):
        oe = int(dut.uio_oe.value)
        out = int(dut.uio_out.value)
        ina = int(dut.uio_in.value)
        oe_sda, oe_scl = (oe >> 2) & 1, (oe >> 3) & 1
        out_sda, out_scl = (out >> 2) & 1, (out >> 3) & 1
        in_sda, in_scl = (ina >> 2) & 1, (ina >> 3) & 1
        sda = out_sda if oe_sda else in_sda
        scl = out_scl if oe_scl else in_scl

        if prev_scl == 1 and prev_sda == 1 and scl == 1 and sda == 0:
            saw_start = True
        if saw_start and prev_scl == 1 and scl == 1 and prev_sda == 0 and sda == 1:
            saw_stop = True
        if (
            prev_scl == 0
            and scl == 1
            and saw_start
            and not saw_stop
            and not ack_phase
            and bytes_done < 2
        ):
            if byte_bits < 8:
                sampled_bit = sda
            elif oe_sda == 0:
                ack_phase = True
        if prev_scl == 1 and scl == 0:
            if ack_phase:
                ack_phase = False
                byte_bits = 0
                bytes_done += 1
            elif sampled_bit is not None:
                # Commit a bit only when its clock pulse finishes. A STOP
                # raises SCL with SDA held low, then releases SDA while high.
                bits.append(sampled_bit)
                sampled_bit = None
                byte_bits += 1
                if byte_bits == 8 and bytes_done == 0:
                    stretch_left = 250
        if byte_bits == 8 and bytes_done == 0 and oe_scl == 0 and scl == 0:
            stretched += 1

        prev_sda, prev_scl = sda, scl
        drive_sda = 0 if ack_address and (ack_phase or byte_bits == 8) else 1
        drive_scl = 0 if stretch_left else 1
        if stretch_left:
            stretch_left -= 1
        dut.uio_in.value = (drive_sda << 2) | (drive_scl << 3)
        await clock_edge(dut)
        if saw_stop and bytes_done >= len(expected_bytes):
            break

    for _ in range(30):
        await clock_edge(dut)

    assert saw_start, "no START"
    expected_bits = [(byte >> shift) & 1 for byte in expected_bytes for shift in range(7, -1, -1)]
    assert bits == expected_bits, f"I2C bits {bits}"
    # The target holds SCL for 250 clocks from the fall. The chip lets go after PHASE + SETUP = 12 .
    assert stretched == 239, f"SCL waited for {stretched} clocks"
    assert saw_stop and bytes_done == len(expected_bytes), f"stop={saw_stop} bytes={bytes_done}"

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1


def usb_dp_dm(uo):
    return ((int(uo) >> USB_DP) & 1, (int(uo) >> USB_DM) & 1)


def usb_runs(samples):
    """Collapse consecutive identical (dp, dm) samples into (state, clocks)."""
    runs = []
    for state in samples:
        if runs and runs[-1][0] == state:
            runs[-1] = (state, runs[-1][1] + 1)
        else:
            runs.append((state, 1))
    return runs


_clock = []


async def reset_dut(dut):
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


async def run_usb_words(dut, label, words, expect, bit_time, se0_time):
    await load_program(dut, words)

    total_bits = sum(n for _, n in expect)
    n = total_bits + 64
    samples = [usb_dp_dm(dut.uo_out.value)]
    for _ in range(n - 1):
        await clock_edge(dut)
        samples.append(usb_dp_dm(dut.uo_out.value))

    while samples and samples[0] == (1, 1):
        samples.pop(0)
    assert samples, f"{label}: USB never left idle SE1"

    runs = usb_runs(samples)
    assert len(runs) >= len(expect), (
        f"{label}: too few runs\n got {runs}\n exp {expect}"
    )

    for i, ((got_s, got_n), (exp_s, exp_n)) in enumerate(
        zip(runs[: len(expect)], expect)
    ):
        assert got_s == exp_s, (
            f"{label}: state[{i}] {got_s}, want {exp_s}\n runs {runs}"
        )
        if i == len(expect) - 1:
            assert got_n >= exp_n, (
                f"{label}: idle J held {got_n}, want >= {exp_n}"
            )
        else:
            assert got_n == exp_n, (
                f"{label}: state[{i}] {got_s} held {got_n}, want {exp_n}"
            )

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0


@cocotb.test()
@golden
async def test_usb_ls_ack(dut):
    """Hand asm: USB LS ACK handshake on D+/D-."""
    await reset_dut(dut)
    words = assemble((ASM / "usb_ls_ack.asm").read_text(encoding="utf-8"))
    _, expect, bit_time, se0_time = build_dummy_tx("ack", fs=False)
    await run_usb_words(dut, "usb_ls_ack.asm", words, expect, bit_time, se0_time)


@cocotb.test()
@golden
async def test_usb_fs_ack(dut):
    """Hand asm: USB FS ACK handshake on D+/D-."""
    await reset_dut(dut)
    words = assemble((ASM / "usb_fs_ack.asm").read_text(encoding="utf-8"))
    _, expect, bit_time, se0_time = build_dummy_tx("ack", fs=True)
    await run_usb_words(dut, "usb_fs_ack.asm", words, expect, bit_time, se0_time)


@cocotb.test()
@golden
async def test_usb_dummy_packets(dut):
    """Dummy TOKEN/DATA/handshake/SOF packets, LS and FS (fake CRC, no stuffing)."""
    await reset_dut(dut)
    for fs in (False, True):
        speed = "fs" if fs else "ls"
        for name in DUMMY_PACKETS:
            dut.rst_n.value = 0
            dut.uio_in.value = 0
            await clock_edge(dut)
            dut.rst_n.value = 1
            await clock_edge(dut)

            words, expect, bit_time, se0_time = build_dummy_tx(name, fs=fs)
            await run_usb_words(
                dut, f"{speed}/{name}", words, expect, bit_time, se0_time
            )


@cocotb.test()
@golden
async def test_ldi_then_out(dut):
    """LDI R0 immediately before OUT must be visible (1-cycle write/read)."""
    from assemble import OP_HALT, OP_LDI, encode, encode_out, encode_pset, reg_field

    await reset_dut(dut)
    words = [
        encode(OP_LDI, reg_field(2), 0x11),
        encode(OP_LDI, reg_field(3), 4),
        encode(OP_LDI, reg_field(4), 8),
        encode_pset(2, 0, 3),
        encode(OP_LDI, reg_field(0), 0x01),
        encode_out(2, 0, 4),
        encode(OP_HALT, 0, 0),
    ]
    await load_program(dut, words)

    samples = [int(dut.uo_out.value)]
    for _ in range(32):
        await clock_edge(dut)
        samples.append(int(dut.uo_out.value))

    bits = [((s >> 1) & 1) for s in samples]
    # idle 1, PSET 0 for 4, then OUT of R0[0]=1 for 8, sticky 1
    while bits and bits[0] == 1:
        bits.pop(0)
    assert bits, "pin 1 never left idle high"
    lows = 0
    while bits and bits[0] == 0:
        lows += 1
        bits.pop(0)
    assert lows == 5, f"PSET low held {lows}, want 4 + 1 (isa.md: one LDI after Rd = 4 costs 1)"
    highs = 0
    while bits and bits[0] == 1:
        highs += 1
        bits.pop(0)
    assert highs >= 8 and not bits, f"OUT high held {highs}, want 8 and then the same level to the end"
    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0


@cocotb.test()
@golden
async def test_pset_two_levels(dut):
    """PSET L1/L2: pin0=0, pin1=1 on descriptor 0x10."""
    from assemble import OP_HALT, OP_LDI, encode, encode_pset, reg_field

    await reset_dut(dut)
    words = [
        encode(OP_LDI, reg_field(1), 0x10),
        encode(OP_LDI, reg_field(3), 8),
        encode_pset(1, 0, 3, 1),
        encode(OP_HALT, 0, 0),
    ]
    await load_program(dut, words)
    # Fixed count, not break-on-halt: GL has no engine handle, and the golden is 16 clocks.
    for _ in range(16):
        await clock_edge(dut)
    if engine(dut) is not None:
        assert int(engine(dut).halted.value) == 1
    uo = int(dut.uo_out.value)
    assert (uo & 1) == 0, f"pin0 want 0, uo={uo:#04x}"
    assert (uo >> 1) & 1 == 1, f"pin1 want 1, uo={uo:#04x}"
    assert (uo & 0xFC) == 0xFC


@cocotb.test()
@golden
async def test_dmem_ld(dut):
    """Strobe 11 fills dmem; LD Rn, [Rm] reads it and post-increments Rm."""
    from assemble import OP_HALT, OP_LDI, encode, encode_ld, encode_out, reg_field

    await reset_dut(dut)
    await load_dmem(dut, [0x5A, 0x3C])
    await bus_settle(dut)
    mem = payload(dut)
    if mem is not None:
        assert int(mem.wptr.value) == 2
        assert int(mem.sram.mem[0].value) == 0x5A
        assert int(mem.sram.mem[1].value) == 0x3C

    words = [
        encode(OP_LDI, reg_field(2), 0x11),
        encode(OP_LDI, reg_field(3), 8),
        encode(OP_LDI, reg_field(5), 0),
        encode_ld(0, 5),
        encode_out(2, 0, 3),
        encode_ld(1, 5),
        encode(OP_HALT, 0, 0),
    ]
    await load_program(dut, words)

    samples = [int(dut.uo_out.value)]
    for _ in range(64):
        await clock_edge(dut)
        samples.append(int(dut.uo_out.value))

    bits = [((s >> 1) & 1) for s in samples]
    while bits and bits[0] == 1:
        bits.pop(0)
    assert bits, "pin 1 never left idle high"
    lows = 0
    while bits and bits[0] == 0:
        lows += 1
        bits.pop(0)
    # 0x5A LSB is 0; OUT holds it for 8, then sticky
    assert lows >= 8 and not bits, f"OUT from dmem[0]=0x5A held {lows}, want 8 and then the same level to the end"

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0x2D
        assert rf_at(dp, 1) == 0x3C
        assert rf_at(dp, 5) == 2


@cocotb.test()
@golden
async def test_outm_mid_invert(dut):
    """OUTM IEEE: Rs[0]=1 → 3 clocks low then 3 high; two-pin stays complementary."""
    from assemble import OP_HALT, OP_LDI, encode, encode_out, pin_desc, reg_field

    await reset_dut(dut)
    words = [
        encode(OP_LDI, reg_field(2), pin_desc(1)),
        encode(OP_LDI, reg_field(3), 6),
        encode(OP_LDI, reg_field(0), 0x01),
        encode_out(2, 0, 3, invert=True),
        encode(OP_HALT, 0, 0),
    ]
    await load_program(dut, words)

    bits = []
    for _ in range(24):
        bits.append((int(dut.uo_out.value) >> 1) & 1)
        await clock_edge(dut)

    while bits and bits[0] == 1:
        bits.pop(0)
    assert bits, "pin 1 never left idle high"
    lows = 0
    while bits and bits[0] == 0:
        lows += 1
        bits.pop(0)
    assert lows == 3, f"OUTM first half held {lows}, want 3"
    highs = 0
    while bits and bits[0] == 1:
        highs += 1
        bits.pop(0)
    assert highs >= 3 and not bits, f"OUTM second half held {highs}, want 3 and then the same level to the end"

    dut.rst_n.value = 0
    dut.uio_in.value = 0
    await clock_edge(dut)
    dut.rst_n.value = 1
    await clock_edge(dut)

    words = [
        encode(OP_LDI, reg_field(2), pin_desc(USB_DP, USB_DM)),
        encode(OP_LDI, reg_field(3), 6),
        encode(OP_LDI, reg_field(0), 0x01),
        encode_out(2, 0, 3, invert=True),
        encode(OP_HALT, 0, 0),
    ]
    await load_program(dut, words)

    samples = []
    for _ in range(24):
        samples.append(usb_dp_dm(dut.uo_out.value))
        await clock_edge(dut)

    while samples and samples[0] == (1, 1):
        samples.pop(0)
    assert samples, "USB pair never left idle SE1"
    first = []
    while samples and samples[0] == (0, 1):
        first.append(samples.pop(0))
    second = []
    while samples and samples[0] == (1, 0):
        second.append(samples.pop(0))
    assert len(first) == 3, f"OUTM pair first half {len(first)}, want 3"
    assert len(second) >= 3, f"OUTM pair second half {len(second)}, want >= 3"
    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0


def eth_tx(uo):
    return (int(uo) >> ETH_TX) & 1


def assert_eth_runs(samples, expect, name):
    """Idle-high strip, then exact IEEE run lengths (3 / 6). Last run may stick."""
    while samples and samples[0] == 1:
        samples.pop(0)
    assert samples, f"{name} never left idle"
    runs = usb_runs(samples)
    assert len(runs) >= len(expect), (
        f"{name}: too few runs\n got {runs}\n exp {expect}"
    )
    for i, ((got_s, got_n), (exp_s, exp_n)) in enumerate(
        zip(runs[: len(expect)], expect)
    ):
        assert got_s == exp_s, (
            f"{name}: state[{i}] {got_s}, want {exp_s}\n runs {runs}"
        )
        if i == len(expect) - 1:
            assert got_n >= exp_n, (
                f"{name}: last held {got_n}, want >= {exp_n}"
            )
        else:
            assert got_n == exp_n, (
                f"{name}: state[{i}] {got_s} held {got_n}, want {exp_n}"
            )


@cocotb.test()
@golden
async def test_eth_10t(dut):
    """Hand asm: 10BASE-T TX, IEEE Manchester on one pin."""
    await reset_dut(dut)
    words = assemble((ASM / "eth_10t.asm").read_text(encoding="utf-8"))
    expect = expect_runs(WIRE)

    await load_program(dut, words)
    total = sum(n for _, n in expect) + 64
    samples = [eth_tx(dut.uo_out.value)]
    for _ in range(total - 1):
        await clock_edge(dut)
        samples.append(eth_tx(dut.uo_out.value))

    assert_eth_runs(samples, expect, "eth_10t")

    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 0) == 0


@cocotb.test()
@golden
async def test_eth_10t_loop(dut):
    """Same runt frame as eth_10t: first LD in idle, then OUTM+DJNZ bits."""
    await reset_dut(dut)
    await load_dmem(dut, list(WIRE))
    words = assemble((ASM / "eth_10t_loop.asm").read_text(encoding="utf-8"))
    expect = expect_runs(WIRE)
    await load_program(dut, words)

    total = sum(n for _, n in expect) + 64
    samples = [eth_tx(dut.uo_out.value)]
    for _ in range(total - 1):
        await clock_edge(dut)
        samples.append(eth_tx(dut.uo_out.value))

    assert_eth_runs(samples, expect, "eth_10t_loop")
    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1
        assert rf_at(dp, 4) == 0
        # Last OUTM prefetches one byte past the frame into R0 / R5.
        assert rf_at(dp, 5) == len(WIRE) + 1


# ---------------------------------------------------------------- IN / INW

CLK_NS = 10_000  # 10 us clock (matches reset_dut)


async def load_program_idle(dut, words, idle):
    """load_program, but keep `idle` on uio_in[7:2] so RX pins never glitch."""
    for index, word in enumerate(words):
        last = index == len(words) - 1
        for code, data in ((0b01, word & 0xFF),
                           (0b10 if last else 0b01, (word >> 8) & 0xFF)):
            dut.ui_in.value = data
            dut.uio_in.value = idle | code
            await clock_edge(dut)
            dut.uio_in.value = idle
            await clock_edge(dut)


async def uart_send(dut, bit_idx, byte, bit_ns, delay_ns):
    """Drive one 8N1 frame on uio_in[bit_idx], asynchronous to clk."""
    await Timer(delay_ns, unit="ns")
    for level in [0] + [(byte >> i) & 1 for i in range(8)] + [1]:
        dut.uio_in.value = level << bit_idx
        await Timer(bit_ns, unit="ns")


async def uart_recv_uo(dut, pin, bit_clocks, timeout=4000):
    """Decode one 8N1 frame on uo_out[pin]. Checks IN never drives uio."""
    for _ in range(timeout):
        await clock_edge(dut)
        assert int(dut.uio_oe.value) == 0, "IN drove a uio pin"
        if not (int(dut.uo_out.value) >> pin) & 1:
            break
    else:
        raise AssertionError("echo start bit never came")
    for _ in range(bit_clocks // 2):
        await clock_edge(dut)
    assert not (int(dut.uo_out.value) >> pin) & 1, "start bit too short"
    byte = 0
    for i in range(8):
        for _ in range(bit_clocks):
            await clock_edge(dut)
        byte |= ((int(dut.uo_out.value) >> pin) & 1) << i
    for _ in range(bit_clocks):
        await clock_edge(dut)
    assert (int(dut.uo_out.value) >> pin) & 1, "stop bit not high"
    return byte


@cocotb.test()
@golden
async def test_in_uart_echo(dut):
    """IN/INW: UART RX at odd phases and +/-3% baud, echoed back on uo[1]."""
    await reset_dut(dut)
    rx = 2
    idle = 1 << rx
    dut.uio_in.value = idle
    words = assemble((ASM / "uart_rx_echo.asm").read_text(encoding="utf-8"))
    await load_program_idle(dut, words, idle)

    # (byte, baud error, start phase as a fraction of a clock)
    cases = [(0xB1, 0.0, 0.37), (0x5A, +0.03, 0.81), (0x0F, -0.03, 0.12)]
    for byte, err, phase in cases:
        for _ in range(40):
            await clock_edge(dut)
        bit_ns = round(16 * CLK_NS * (1 + err))
        tx = cocotb.start_soon(
            uart_send(dut, rx, byte, bit_ns, round(phase * CLK_NS)))
        got = await uart_recv_uo(dut, 1, 16)
        await tx
        assert got == byte, f"sent {byte:#04x} err {err:+} got {got:#04x}"

    for _ in range(40):
        await clock_edge(dut)
    dp = engine(dut)
    if dp is not None:
        assert int(dp.halted.value) == 1


async def manchester_send(dut, bit_idx, data, half_ns, delay_ns):
    """IEEE 802.3: 1 = low then high, 0 = high then low. LSB first."""
    await Timer(delay_ns, unit="ns")
    for byte in data:
        for i in range(8):
            b = (byte >> i) & 1
            for level in ((0, 1) if b else (1, 0)):
                dut.uio_in.value = level << bit_idx
                await Timer(half_ns, unit="ns")
    dut.uio_in.value = 0


@cocotb.test()
@golden
async def test_inw_manchester_relock(dut):
    """INW re-locks every bit: 64 Manchester bits at 6 clk/bit, +/-3% skew."""
    rx = 6
    # 6x preamble, SFD, then one payload byte the echo must match.
    frame = [0x55] * 6 + [0xD5, 0xA3]
    words = assemble((ASM / "eth_10t_rx_echo.asm").read_text(encoding="utf-8"))
    for err, phase in ((0.0, 0.5), (+0.03, 0.2), (-0.03, 0.9)):
        await reset_dut(dut)
        await load_program_idle(dut, words, 0)
        for _ in range(20):
            await clock_edge(dut)
        half_ns = round(3 * CLK_NS * (1 + err))
        tx = cocotb.start_soon(
            manchester_send(dut, rx, frame, half_ns, round(phase * CLK_NS)))
        got = await uart_recv_uo(dut, 1, 16)
        await tx
        # A missed or extra edge either hangs the 64-bit loop (no echo)
        # or shifts R0 off the payload byte.
        assert got == 0xA3, f"skew {err:+}: got {got:#04x}, want 0xa3"


@cocotb.test()
@golden
async def test_strobe_skew_goes_to_dmem(dut):
    """Pin skew on a 00->11 dmem strobe (one clock of 01) must not write imem."""
    await reset_dut(dut)
    dut.ui_in.value = 0x77
    dut.uio_in.value = 0b01
    await clock_edge(dut)
    dut.uio_in.value = 0b11
    await clock_edge(dut)
    dut.uio_in.value = 0
    await clock_edge(dut)
    await bus_settle(dut)
    imem, mem = loader(dut), payload(dut)
    if imem is not None:
        assert int(imem.half.value) == 0, "skewed dmem strobe was taken as an imem byte"
    if mem is not None:
        assert int(mem.wptr.value) == 1
        assert int(mem.sram.mem[0].value) == 0x77


# --- 512-word program memory, jumps, SEQ / SNEQ and the end of the memory. From docs/isa.md (first section,
# Targets, HALT, JMP, SEQ) and docs/info.md (loading). Pads only. Two images are compared clock by clock, or
# the pins say which words ran. Unused words are HALT: a wrong jump stops before the end marker (pin 7 low).

DONE = ["LDI R6, 0x77", "PSET R6, 0, R5", "HALT"]


def image(parts, size=0):
    """{address: words} -> program, HALT in all other words."""
    words = [0x4000] * max([size] + [a + len(w) for a, w in parts.items()])
    for a, w in parts.items():
        assert all(x == 0x4000 for x in words[a:a + len(w)]), "fixture: parts overlap"
        words[a:a + len(w)] = w
    return words


def asm(*ops):
    return assemble("\n".join(ops))


def asm_at(base, *ops):
    """The words of ops, with its labels for address `base`."""
    return assemble("\n".join(["HALT"] * base + list(ops)))[base:]


START = ["LDI R5, 4", "LDI R6, 0x44", "PSET R6, 0, R5", "PSET R6, 1, R5"]    # pin 4 pulses: a second start shows


async def run_words(dut, words, clocks=8000, end=True):
    """Load and start; (uo, uio, oe) of every clock until 20 clocks after pin 7 goes low (end=False: of all `clocks`)."""
    await reset_dut(dut)
    await load_dmem(dut, [(37 * i + 11) & 0xFF for i in range(32)])
    await load_program(dut, words)
    trace, left = [], None
    for _ in range(clocks):
        await clock_edge(dut)
        assert dut.uo_out.value.is_resolvable, "X on a pin"
        uo = int(dut.uo_out.value)
        trace.append((uo, str(dut.uio_out.value), str(dut.uio_oe.value)))
        if end and left is None and not uo & 0x80:
            left = 20
        if left is not None:
            if left == 0:
                return trace
            left -= 1
    if not end:
        return trace
    raise AssertionError(f"the end marker did not come in {clocks} clocks")


def pin_falls(trace):
    """The pins 0..7 in the order in which they go low."""
    return [p for a, b in zip([(0xFF,)] + trace, trace) for p in range(8) if a[0] >> p & 1 and not b[0] >> p & 1]


def same(a, b, what):
    assert a == b, f"{what}: first difference at clock {next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))}"


def random_code(rnd, n, jumps=True):
    """Random ops with visible pins. Then all of R0..R4 on pin 3 and the end marker."""
    out = [f"LDI R{i}, {rnd.randrange(256)}" for i in range(5)] + ["LDI R5, 3", "LDI R6, 0x33"]
    for i in range(n):
        a, b = rnd.sample(range(5), 2)
        kind = rnd.choice(["ldi", "pset", "pset", "out", "outm", "in", "ld", "st", "rcv", "wait"]
                          + ["loop", "jl", "jc"] * (2 if jumps else 0))
        if rnd.random() < 0.5:
            out.append(f"LDI R5, {rnd.randint(1, 9)}")
        out += {
            "ldi": [f"LDI R{a}, {rnd.randrange(256)}"],
            "pset": [f"PSET R6, {rnd.randrange(2)}, R5"],
            "out": [f"OUT R6, R{a}, R5"],
            "outm": [f"OUTM R6, R{a}, R5"],
            "in": [f"IN R6, R{a}, R5"],
            "ld": [f"LDI R{b}, {rnd.randrange(32)}", f"LD R{a}, [R{b}]"],
            "st": [f"LDI R{b}, {rnd.randrange(32)}", f"ST [R{b}], R{a}"],
            "rcv": [f"RCV R{a}, 0, 0"],
            "wait": [f"LDI R{a}, 0", f"LDI R{b}, 0x40", f"WAIT R{a}, R{a}, R{b}"],      # 256 clocks
            "loop": [f"LDI R7, {rnd.randint(1, 3)}", f"n{i}:", f"PSET R6, {i % 2}, R5", f"LDI R{a}, {i}",
                     f"DJNZ R7, n{i}"],
            # Pin 11 is low: jumps. Pin 0 is an output and reads 1: goes on.
            "jl": [f"LDI R{a}, {rnd.choice((0xBB, 0x00))}", f"JL R{a}, n{i}", f"LDI R{b}, 7", "PSET R6, 0, R5", f"n{i}:"],
            # 31 always jumps, 30 (timeout of the last WAIT) depends on the code before.
            "jc": [f"LDI R{a}, {rnd.choice((31, 30))}", f"JC R{a}, n{i}", f"LDI R{b}, 9", "PSET R6, 1, R5", f"n{i}:"],
        }[kind]
    for i in range(5):
        out += [f"OUT R6, R{i}, R5"] * 8
    return out + DONE


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_same_timing_anywhere(dut):
    """The same code at 10, at 266, across 255/256 and at the end of the memory: the same pins in every clock.
    DJNZ, JL and JC jump up to the next label and DJNZ loops, so with the code across the border they cross it."""
    for seed in range(2 if GL else 24):
        rnd = random.Random(seed)
        code = random_code(rnd, rnd.randint(8, 22))
        n = len(asm_at(0, *code))
        low = await run_words(dut, image({0: asm("JMP 10"), 10: asm_at(10, *code)}, 512))
        for base in (256 - rnd.randint(1, n - 1),) if GL else (266, 512 - n, 256 - n // 2, 256 - rnd.randint(1, n - 1)):
            got = await run_words(dut, image({0: asm(f"JMP {base}"), base: asm_at(base, *code)}, 512))
            same(low, got, f"seed {seed}, at {base}")


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_loop_over_the_border(dut):
    """A timed loop with one hidden op in each bit, at each place across 255/256: no bit gets longer or shorter.
    Loops with DJNZ, JL and JC (31: always jumps; a DJNZ ends these)."""
    for back in ("DJNZ R7, loop",), ("DJNZ R7, more", "HALT", "more:", "JL R3, loop"), ("DJNZ R7, more", "HALT", "more:", "JC R4, loop"):
        code = ["LDI R5, 6", "LDI R6, 0x33", "LDI R7, 9", "LDI R3, 0xBB", "LDI R4, 31", "LDI R0, 0x5A", "loop:",
                "PSET R6, 0, R5", "LDI R1, 1", "OUT R6, R0, R5", "LDI R1, 2", "PSET R6, 1, R5", *back]
        n = len(asm_at(0, *code))
        low = await run_words(dut, image({0: asm("JMP 10"), 10: asm_at(10, *code)}, 512), 600, end=False)
        assert len(pin_falls(low)) >= 9, "fixture: the loop did not run"
        for before in (7, n - 1) if GL else range(1, n):
            base = 256 - before
            got = await run_words(dut, image({0: asm(f"JMP {base}"), base: asm_at(base, *code)}, 512), 600, end=False)
            same(low, got, f"{back[-1]}, {before} words before 256")


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_run_255_to_256(dut):
    """Code without jumps over the 255/256 border: the same pins in every clock as in the lower half."""
    for seed in range(1 if GL else 6):
        code = asm(*random_code(random.Random(seed), 20, jumps=False))
        low = await run_words(dut, image({0: asm("JMP 20"), 20: code}))
        for before in (9, 20) if GL else range(1, 40, 2 if seed else 1):
            high = await run_words(dut, image({0: asm(f"JMP {256 - before}"), 256 - before: code}))
            same(low, high, f"seed {seed}, {before} words before 256")


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_jmp_like_taken_djnz(dut):
    """JMP takes the clocks of a taken DJNZ in the same place: after every hold length, bare, in a
    stream, after LD, ST, RCV, WAIT. Also when it goes far (256 words), in both directions."""
    segments = [[f"LDI R5, {d}", "PSET R6, 0, R5"] + x for d in range(1, 10) for x in ([], ["LDI R0, 5"])]
    segments += [[f"LDI R5, {d}", "PSET R6, 0, R5", op] for d in (1, 2, 3, 6) for op in
                 ("LD R0, [R1]", "ST [R1], R0", "RCV R0, 0, 0", "WAIT R2, R2, R3")]
    segments += [[f"LDI R5, {d}", op] for d in (1, 2, 4, 7) for op in
                 ("OUT R6, R0, R5", "OUTM R6, R0, R5", "REL R6, R5", "IN R6, R0, R5")]
    segments += [[]] * 3                                       # a jump to a jump
    for seed in range(1 if GL else 8):
        rnd = random.Random(seed)
        chain = [(["PSET R6, 1, R4"] if rnd.random() < 0.5 else []) + s for s in rnd.sample(segments, len(segments))]
        setup = ["LDI R0, 0x5A", "LDI R1, 0", "LDI R2, 0", "LDI R3, 0x40", f"LDI R4, {rnd.randint(1, 6)}",
                 "LDI R6, 0x33", "LDI R7, 0"]                  # R7: DJNZ jumps 255 times
        # Two chains of half the segments, each part at a random place, a HALT after each jump.
        for half in (chain[::2], chain[1::2]):
            place, at = {}, len(setup) + 2
            for k in rnd.sample(range(len(half)), len(half)):
                place[k], at = at, at + len(half[k]) + 2
            place[len(half)] = at
            assert at + len(DONE) <= 256, "fixture: too long for 256 words"

            def build(jump, up):
                """jump: JMP or DJNZ. up(k): part k is in the upper half."""
                where = lambda k: place[k] + 256 * up(k)
                to = lambda k: f"JMP {where(k)}" if jump == "JMP" else f"DJNZ R7, {place[k]}"
                parts = {0: asm(*setup, to(0)), where(len(half)): asm(*DONE)}
                parts |= {where(k): asm(*s, to(k + 1)) for k, s in enumerate(half)}
                return image(parts)

            want = await run_words(dut, build("DJNZ", lambda k: 0))
            for what, up in (("lower half", lambda k: 0), ("upper half", lambda k: 1),
                             ("256 words away each time", lambda k: k % 2)):
                same(want, await run_words(dut, build("JMP", up)), f"seed {seed}, JMP, {what}")


@cocotb.test()
async def test_jmp_changes_no_register(dut):
    """R0..R7 before and after a JMP up and a JMP down. R5 (hold) and R6 (pin) are seen in the bits."""
    value = [0x1E, 0xA5, 0x3C, 0x81, 0x7B, 4, 0x33, 0xD2]
    shown = [0, 1, 2, 3, 4, 7]
    show = ["PSET R6, 0, R5"] + [f"OUT R6, R{r}, R5" for r in shown for _ in range(8)]
    trace = await run_words(dut, image({
        0: asm(*[f"LDI R{r}, {v}" for r, v in enumerate(value)], "JMP 300"),
        300: asm("JMP 100"), 100: asm("JMP 511"), 511: asm("JMP 200"), 200: asm(*show, *DONE)}))
    pin = [t[0] >> 3 & 1 for t in trace]
    first = pin.index(0)
    bits = [value[r] >> i & 1 for r in shown for i in range(8)]
    assert pin[first:first + 4 * 49] == [b for b in [0] + bits for _ in range(4)]
    assert {t[0] | 0x88 for t in trace} == {0xFF} and len({t[1:] for t in trace}) == 1, "another pin changed"


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_jmp_in_outm_stream(dut):
    """JMP changes no stream: in the middle of an OUTM stream with refills it is a taken DJNZ, clock by clock."""
    for d in (4, 9) if GL else (4, 5, 6, 9):
        for cut in (7, 8, 17) if GL else range(1, 24):
            def img(jump, to):
                head = asm(f"LDI R5, {d}", "LDI R6, 0x33", "LDI R7, 0", "LDI R1, 3", "PSET R6, 1, R5",
                           "LD R0, [R1]", *["OUTM R6, R0, R5"] * cut, f"{jump} {to}")
                return image({0: head, to: asm(*["OUTM R6, R0, R5"] * (24 - cut), *["OUT R6, R1, R5"] * 3, *DONE)}, 512)
            ref = await run_words(dut, img("DJNZ R7,", 100))
            for to in (100, 356):
                same(ref, await run_words(dut, img("JMP", to)), f"hold {d}, after {cut} bits, to {to}")


@cocotb.test()
async def test_halt_other_bits(dut):
    """HALT ignores its bits 10:0 (bit 11 = 0): the core stops, nothing behind it and no target runs."""
    pulse = asm("LDI R6, 0x22", "PSET R6, 0, R5", *DONE)
    for word in (0x4000, 0x4001, 0x4064, 0x4100, 0x4200, 0x4400, 0x4600, 0x47FF):
        head = asm(*START, "LDI R6, 0x11", "PSET R6, 0, R5", "LDI R6, 0x22") + [word]
        img = image({0: head + pulse, 100: pulse, 256: pulse, 356: pulse, 511: asm("PSET R6, 0, R5")}, 512)
        got = pin_falls(await run_words(dut, img, 150, end=False))
        assert got == [4, 1], f"HALT {word:#06x}: pins {got}"


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_halt_after_511(dut):
    """After word 511 the core halts, exactly as if a HALT stood there: the same pins as the same code with a HALT behind
    it at 300. The hold of the last op finishes, the pins stay, a channel goes on sending, word 0 does not run again."""
    last = ["PSET R6, 0, R5", "OUT R6, R0, R5", "OUTM R6, R0, R5", "REL R6, R5", "IN R6, R0, R5", "LDI R0, 5", "LD R0, [R1]",
            "ST [R1], R0", "RCV R2, 0, 0", "WAIT R1, R1, R3", "PUSH 4, R0, 0, 1", "DJNZ R4, 5", "JL R1, 5", "JC R7, 5",
            "SEQ R0, R1", "SEQ R0, R0", "SNEQ R0, 0x5A", "SNEQ R0, 1"]
    # ch4 sends 3 units of 16 bits on uio3 by itself, 32 clocks per bit: longer than the program.
    head = ["LDI R1, 0x0B", "LDI R2, 0x80", "LDI R3, 32", "CFGA R1, R2, R3", "LDI R1, 0x0F", "LDI R2, 0x81", "LDI R3, 0",
            "CFGB R1, R2, R3", "LDI R0, 0x55", *["PUSH 4, R0, 0, 0", "PUSH 4, R0, 1, 1"] * 3, "LDI R1, 0x10", "LDI R2, 1",
            "CTL R1, R2, R3", "LDI R1, 0", "LDI R3, 0x40", "WAIT R1, R1, R3", "LDI R0, 0x5A", "LDI R4, 1", "LDI R7, 30",
            "LDI R6, 0x33"]
    for op in ("PSET R6, 0, R5", "OUTM R6, R0, R5", "RCV R2, 0, 0", "SEQ R0, R0") if GL else last:
        for d in (1, 6) if GL else (1, 2, 3, 4, 6, 9):
            for before in ([], ["PSET R6, 1, R5"], ["LDI R2, 1"] * 3):
                code = [*head, f"LDI R5, {d}", "PSET R6, 1, R5", *before, op]
                n = len(code)
                # Word 0 again would give a second fall of pin 1.
                img = lambda at: image({0: asm("LDI R5, 4", "LDI R6, 0x11", "PSET R6, 0, R5", "PSET R6, 1, R5", f"JMP {at}"),
                                        at: asm(*code)}, 512)
                want = await run_words(dut, img(300), 900, end=False)
                got = await run_words(dut, img(512 - n), 900, end=False)
                same(want, got, f"{op}, hold {d}, {before[:1]}")
                assert pin_falls(got).count(1) == 1, f"{op}: word 0 ran again"
                assert len({t[1] for t in got[800:]}) > 1, "the channel stopped"


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_jumps_at_the_border(dut):
    """DJNZ, JL and JC in words 255, 256 and 511, to 100 and 356. Taken: the target. Not taken: the next word,
    and after 511 the core halts. With no hold before it and after holds."""
    ops = {("DJNZ", 1): ("LDI R7, 2", "DJNZ R7,"), ("DJNZ", 0): ("LDI R7, 1", "DJNZ R7,"),
           ("JL", 1): ("LDI R7, 0xBB", "JL R7,"), ("JL", 0): ("LDI R7, 0x00", "JL R7,"),
           # 31: always jumps. 30: the WAIT below ended by its timeout, reads 1.
           ("JC", 1): ("LDI R7, 31", "JC R7,"), ("JC", 0): ("LDI R7, 30", "JC R7,")}
    land = lambda pin: asm(f"LDI R6, {pin * 0x11}", "PSET R6, 0, R5", *DONE)
    for (name, taken), (load, op) in ops.items():
        for at, to in ((255, 100), (255, 356), (256, 100), (256, 356), (511, 100), (511, 356)):
            for d in (0, 6) if GL else (0, 1, 2, 3, 4, 5, 6, 9):
                hold = asm("PSET R4, 0, R3") if d else []
                parts = {0: asm(*START, "LDI R4, 0x00", f"LDI R3, {d}", "LDI R0, 0", "LDI R1, 0x40",
                                "WAIT R0, R0, R1", load, f"JMP {at - len(hold)}"),
                         at - len(hold): hold + asm(f"{op} {to}"), 100: land(1), 356: land(2)}
                if at < 511:
                    parts[at + 1] = land(3)
                halts = at == 511 and not taken
                want = [4] + [0] * bool(d) + ([] if halts else [(1 if to == 100 else 2) if taken else 3, 7])
                got = pin_falls(await run_words(dut, image(parts, 512), 600 if halts else 8000, end=not halts))
                assert got == want, f"{name} taken={taken} at {at} to {to}, hold {d}: pins {got}, want {want}"


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_seq_values(dut):
    """SEQ skips the next word if the two are equal, SNEQ if they are not. Every pair of registers, SNEQ also with the
    number, equal and one bit different (each of the 8 bits). The reserved bits 3:0 of the register form do nothing."""
    rnd = random.Random(1)
    pairs = [(n, m, k) for n in range(8) for m in range(8) for k in (None, (n + m) % 8)]
    for n, m, k in pairs[::17] if GL else pairs:
        a = rnd.randrange(256)
        b = a if k is None or n == m else a ^ 1 << k
        pin, dur = [r for r in range(8) if r not in (n, m)][:2]
        load = [f"LDI R{pin}, 0x11", f"LDI R{dur}, 4", f"LDI R{n}, {a}", f"LDI R{m}, {b}"]
        # Skipped: only pin 2 goes low. Not skipped: pin 1.
        out = ["JMP no", f"LDI R{pin}, 0x22", "no:", f"PSET R{pin}, 0, R{dur}", f"LDI R{pin}, 0x77", f"PSET R{pin}, 0, R{dur}", "HALT"]
        for op, skip in ((f"SEQ R{n}, R{m}", a == b), (f"SNEQ R{n}, R{m}", a != b), (f"SNEQ R{n}, {b}", a != b)):
            words = asm(*load, op, *out)
            if not op.endswith(f" {b}"):
                words[4] |= rnd.randrange(16)
            got = pin_falls(await run_words(dut, words))
            assert got == [2 if skip else 1, 7], f"{op}, {a:#x} and {b:#x}: pins {got}"


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_seq_like_jc(dut):
    """SEQ and SNEQ take the clocks of a JC in the same place, skip or no skip: after every timed op and hold length, bare, in a stream,
    after LD, ST, RCV. They change no register, no pin, not the timeout flag of WAIT and not a running OUTM stream."""
    segments = [[f"LDI R5, {d}", op] for d in range(1, 10) for op in
                ("PSET R6, 0, R5", "OUT R6, R0, R5", "OUTM R6, R0, R5", "REL R6, R5", "IN R6, R2, R5")]
    segments += [["LD R3, [R1]"], ["ST [R1], R0"], ["RCV R2, 0, 0"], [], ["LDI R2, 3"],
                 ["LDI R5, 6", "LD R0, [R1]", *["OUTM R6, R0, R5"] * 5]]
    for seed in range(1 if GL else 12):
        rnd = random.Random(seed)
        plan = [(s, ["LDI R3, 1"] * rnd.randrange(3), rnd.randrange(2), rnd.randrange(3)) for s in rnd.sample(segments, len(segments) // 2)]

        def build(seq):
            code = ["LDI R0, 0", "LDI R1, 0x40", "WAIT R0, R0, R1", "LDI R0, 0x5A", "LDI R1, 0", "LDI R4, 3", "LDI R6, 0x33"]
            for i, (before, gap, skip, form) in enumerate(plan):
                # R7: 31 = JC always jumps, 30 = JC reads 1 (the WAIT ended by its timeout) and goes on.
                same_op = [("SEQ R7, R7", "SNEQ R7, 30"), ("SNEQ R7, 200", "SNEQ R7, R7"), ("SNEQ R7, R4", "SEQ R7, R4")][form][not skip]
                code += [f"LDI R7, {31 if skip else 30}", *before, *gap, same_op if seq else f"JC R7, s{i}", "PSET R6, 1, R4", f"s{i}:"]
            code += ["LDI R5, 4"] + [f"OUT R6, R{r}, R5" for r in (0, 1, 2, 3, 4, 7) for _ in range(8)]
            return asm(*code, "LDI R7, 30", "JC R7, bad", *DONE, "bad:", "HALT")

        same(await run_words(dut, build(0)), await run_words(dut, build(1)), f"seed {seed}")


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_seq_in_outm_stream(dut):
    """SEQ and SNEQ change no stream: at each place in an OUTM stream with refills they are a JC, clock by clock."""
    for d in (4, 9) if GL else (4, 5, 6, 9):
        for cut in (7, 8, 17) if GL else range(1, 24):
            for skip in (0, 1):
                def img(op):
                    return asm(f"LDI R5, {d}", "LDI R6, 0x33", "LDI R2, 0", "LDI R1, 0x40", "WAIT R2, R2, R1", "LDI R1, 3",
                               "LDI R4, 0xF0", f"LDI R7, {31 if skip else 30}", "PSET R6, 1, R5", "LD R0, [R1]",
                               *["OUTM R6, R0, R5"] * cut, op, "LDI R4, 0x0F", "on:", *["OUTM R6, R0, R5"] * (24 - cut),
                               *["OUT R6, R4, R5"] * 8, *["OUT R6, R1, R5"] * 3, *DONE)
                ref = await run_words(dut, img("JC R7, on"))
                for op in ("SEQ R7, R7", "SNEQ R7, R2", "SNEQ R7, 0") if skip else ("SNEQ R7, R7", "SEQ R7, R2", "SNEQ R7, 30"):
                    same(ref, await run_words(dut, img(op)), f"{op}, hold {d}, after {cut} bits")


@cocotb.test()
async def test_seq_after_ld_and_rcv(dut):
    """SEQ and SNEQ directly after an LD or RCV that writes the register they compare use the new value. The old value would
    skip the other way. dmem[3] = 122; RCV of byte 2 gives 0 (docs/channels.md, RCV)."""
    for load, new in (("LD R0, [R1]", 122), ("RCV R0, 0, 2", 0)):
        for op, old, skip in (("SEQ R0, R2", 9, 1), ("SEQ R2, R0", 9, 1), ("SNEQ R0, R2", 9, 0), (f"SNEQ R0, {new}", 9, 0),
                              ("SEQ R0, R3", 9, 0), ("SNEQ R0, 9", 9, 1)):
            for stream in (0, 1):                              # PSET with Rd = 2 starts a stream (docs/isa.md, Streaming)
                words = asm(f"LDI R0, {old}", "LDI R1, 3", f"LDI R2, {new}", "LDI R3, 9", "LDI R5, 4", "LDI R6, 0x44", "LDI R7, 2",
                            *["PSET R6, 0, R7"] * stream, "LDI R6, 0x11", load, op, "LDI R6, 0x22",
                            "PSET R6, 0, R5", *DONE)
                want = [4] * stream + [1 if skip else 2, 7]
                got = pin_falls(await run_words(dut, words))
                assert got == want, f"{load}, {op}, stream {stream}: pins {got}, want {want}"


@cocotb.test()
async def test_skip_at_the_border(dut):
    """SEQ and SNEQ at 253 to 256 and 508 to 511: skip goes on 2 words later, no skip 1 word later. Past word 511: halt."""
    for at in (253, 254, 255, 256, 508, 509, 510, 511):
        for op, skip in (("SEQ R0, R0", 1), ("SNEQ R0, R0", 0), ("SNEQ R0, 6", 1), ("SNEQ R0, 5", 0)):
            words = image({0: asm(*START, "LDI R0, 5", "LDI R1, 0x11", "LDI R2, 0x22", f"JMP {at}"), at: asm(op)}, 512)
            for k, w in enumerate(asm("PSET R1, 0, R5", "PSET R2, 0, R5", "HALT")):
                if at + 1 + k < 512:
                    words[at + 1 + k] = w
            want = [4] + [p for k, p in enumerate((1, 2)) if k >= skip and at + 1 + k < 512]
            got = pin_falls(await run_words(dut, words, 120, end=False))
            assert got == want, f"{op} at {at}: pins {got}, want {want}"


@cocotb.test()
async def test_load_sizes(dut):
    """256 words: the last one is there and the program starts. Word 257 goes to 256 and leaves word 0
    alone. Word 513 goes to 0 again."""
    await run_words(dut, image({0: asm("LDI R5, 4", *DONE)}, 512))          # HALT behind the short program
    trace = await run_words(dut, asm("LDI R6, 0x77", "LDI R5, 0", "JMP 256") + [0x4000] * 253 + asm("PSET R6, 0, R5"))
    assert pin_falls(trace) == [7]
    pins = lambda pin: asm("LDI R5, 4", f"LDI R6, {pin * 0x11}", "PSET R6, 0, R5", *DONE)
    trace = await run_words(dut, image({0: asm("JMP 255"), 10: pins(3), 255: asm("JMP 10")}))
    assert pin_falls(trace) == [3, 7]
    trace = await run_words(dut, image({0: asm("JMP 100"), 100: pins(1), 300: pins(2)}, 512) + asm("JMP 300"))
    assert pin_falls(trace) == [2, 7]


@cocotb.test(timeout_time=3000, timeout_unit="sec")
async def test_long_program_from_the_assembler(dut):
    """A program with labels and any length: JL up, DJNZ and JC down, near and far, and code that runs over 255/256.
    The parts run in the order of the source."""
    pulse = lambda pin: [f"LDI R6, {pin * 0x11}", "PSET R6, 0, R5", "PSET R6, 1, R5"]
    for pad in (2, 250) if GL else (2, *range(224, 257), 300, 400):
        words = asm("LDI R5, 4", "LDI R1, 0xBB", "LDI R2, 31", "LDI R3, 0x00", *pulse(0), "JL R1, up1", "HALT",
                    "low1:", *pulse(3), "JMP up2",
                    "low2:", *pulse(4), *["LDI R0, 1"] * pad, *pulse(5), "JL R3, low1", *DONE,
                    "up1:", *pulse(1), "LDI R7, 3",
                    "up2:", *pulse(2), "DJNZ R7, low1", "JC R2, low2", "HALT")
        assert (len(words) > 256) == (pad > 2), "fixture"
        got = pin_falls(await run_words(dut, words))
        assert got == [0, 1, 2, 3, 2, 3, 2, 4, 5, 7], f"pad {pad}: parts {got}"



@cocotb.test()
async def test_timed_word_0_after_511(dut):
    """After word 511 the core halts, exactly like a HALT, also when word 0 is a timed op: it runs once only.
    A reset sets all registers to 0 (isa.md, Register file), so at the start word 0 pulls pin 0 low; a second time
    it would be pin 1 (R6 = 0x11). Word 510 is a timed op, so word 511 is reached in its hold; or word 510 is a
    skip over a word 511 that would pull pin 1 low."""
    ends = [("PSET R3, 1, R5", last) for last in ("PSET R3, 1, R5", "LDI R2, 1", "LD R2, [R1]", "SEQ R0, R0", "SNEQ R0, R0")]
    ends += [("SEQ R0, R0", "PSET R6, 0, R5"), ("SNEQ R0, R6", "PSET R6, 0, R5")]
    cases = [(word0, end, d) for word0 in ("PSET R6, 0, R5", "OUT R6, R0, R5", "REL R6, R5") for end in ends for d in (1, 2, 3, 6)]
    for word0, end, d in cases[::17] if GL else cases:      # gate level: 5 of 84, run time
        tail = asm("LDI R3, 0x33", "LDI R6, 0x11", f"LDI R5, {d}", *end)
        words = image({0: asm(word0, f"JMP {512 - len(tail)}"), 512 - len(tail): tail}, 512)
        got = pin_falls(await run_words(dut, words, 600, end=False))
        assert got == [0], f"word 0 {word0}, words 510 and 511 {end}, hold {d}: pins {got}"


@cocotb.test()
async def test_reset_clears_registers(dut):
    """isa.md, Register file: a reset sets all registers to 0. A program that loads nothing finds 0 in all eight: only then
    does it pull pin 7 low. The program before it left 0xFF in every register. The check sees each single register
    that is not 0."""
    check = [x for n in range(8) for x in (f"SNEQ R{n}, 0", f"JMP ok{n}", "HALT", f"ok{n}:")]
    check += ["LDI R5, 4", "LDI R6, 0x77", "PSET R6, 0, R5", "HALT"]
    for n in range(8):
        trace = await run_words(dut, asm(f"LDI R{n}, 0xA5", *check), 300, end=False)
        assert all(uo & 0x80 for uo, _, _ in trace), f"fixture: R{n} = 0xA5 is not seen"
    await run_words(dut, asm(*[f"LDI R{n}, 0xFF" for n in range(8)], "HALT"), 100, end=False)
    await run_words(dut, asm(*check), 300)                  # raises if pin 7 does not go low
