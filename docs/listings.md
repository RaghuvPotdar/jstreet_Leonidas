# Listings (what the chip does today)

Every protocol below is a **program** on the verbs in [isa.md](isa.md). There is no protocol opcode. RX is `IN` / `INW` (`uart_rx_echo.asm`, `eth_10t_rx_echo.asm`) or a channel with the push host link (`i2c_target_burst.asm`, `spi_target_rx.asm`, and the listings in [channels.md](channels.md) section 8).

Clock target 60 MHz. `Rd` is clocks per level (or per Manchester bit for `OUTM`).

## UART TX — `asm/examples/uart.asm`

- Pin `uo_out[1]`, descriptor `0x11`.
- Idle high. `PSET` low = start, eight `OUT`s LSB first, `PSET` high = stop.
- Byte `LDI R0, 0xB1` (not dmem). `R3 = 16` clocks/bit. Change the immediate to change baud.
- After eight `OUT`s `R0` is 0. The loop stops because `DJNZ` hits 0.

Hex: `0211 0310 00B1 1460 0108 2418 3105 1560 4000`.

## SPI mode 0 TX — `asm/examples/spi.asm`

- CS `uo[2]` (`0x22`), SCK `uo[3]` (`0x33`), MOSI `uo[4]` (`0x44`).
- Byte on the wire is `0xB1` MSB first → `LDI R0, 0x8D` because `OUT` is LSB-first on `Rs[0]`.
- **8 means 8/8.** `HALF=8` high. MOSI `OUT` cannot overlap a pin hold, so it stretches SCK low by `MOSI_T+1`. Compiler: `Rd_sck_high = HALF`, `Rd_sck_low = HALF - MOSI_T - 1` → `MOSI_T=1`, `LOW=6`. Period is not `50+50` ns for that reason (the MOSI tax).
- Interior SCK lows are 8 after that accounting. First high/low pair is the same 8/8.

No MISO. Duplex needs `IN` (not silicon).

## I2C controller write — `asm/examples/i2c_write.asm`

- Assemble with `python asm/assemble.py asm/examples/i2c_write.asm -o i2c_write.hex`.
- Connect SDA to `uio[2]` and SCL to `uio[3]`, each with an external pull-up. The program uses `PSET` to drive low and `REL` to release the line.
- Writes `0xB1` to the 7-bit address `0x50`. On each ACK slot, `JL` polls SCL for clock stretching and branches on SDA. A NACK takes the STOP path.
- The short holds match the cocotb fixture. It checks START, the transmitted bytes, clock stretching, the ACK slots, and STOP. A second case NACKs the address and checks that the controller stops before sending the data byte. For a slow bench test with a physical target, start with a 1 MHz core clock.

## I2C target on channels: `asm/examples/ch_i2c_target.asm`

I2C target at address 0x50 on `uio[2]` (SDA) and `uio[3]` (SCL), external pull-ups, 100 kHz or 400 kHz. No I2C hardware: four channels and the core.

- Write: each byte is ACKed and goes to the host by the push link as a 9-bit unit {our ACK bit for the byte before, byte}. Store full: NACK.
- Read: sends a counter that starts at 0x42 and counts down.
- The setup, the program steps and the limits: [channels.md](channels.md) sections 1 and 8.

## I2C controller on channels: `asm/examples/ch_i2c_write.asm`, `ch_i2c_read.asm`

- SDA `uio[2]`, SCL `uio[3]`, external pull-ups. ch2 makes the SCL pulses and waits while a target holds SCL low (WL, [channels.md](channels.md) section 2), ch1 sends 9-bit units on SDA, ch0 receives them. The core does START, STOP and the ACK decision; it is free while the 9 pulses of a byte run.
- `ch_i2c_write.asm`: address `0x50`, data `0xB1`, `0x3E`, STOP. A NACK of the address or of a byte goes to STOP at once.
- `ch_i2c_read.asm`: 2 bytes (ACK, NACK), repeated START, 1 byte (NACK), STOP. Each received unit goes out on a UART, `uo[4]`, 115,200 baud: start, ACK bit, byte LSB first, stop (9 data bits).
- SCL held low by the bus: after 65,536 clocks (`WAIT` timeout) the program releases both lines and halts. SDA or SCL low before START: it halts and drives nothing. SDA stuck low during a transfer reads as an ACK ([channels.md](channels.md) section 1).
- Speed: `BM`, `BE`, `T` in the file. 100 kHz: 75, 0x44, 150. 400 kHz: 79, 0x04, 40. Measured in the cocotb model (`test_i2c_ch.py`) at 60 MHz: 90.5 to 99.5 kHz and 335 to 373 kHz, for the maximum rise time and for none. The bus times are in [channels.md](channels.md) section 5.
- ch1 uses the launch delay (LD, B = 17): SDA changes 20 clocks (333 ns) after the SCL fall, at both speeds ([channels.md](channels.md) section 2).
- `i2c_write.asm` and `i2c_read.asm` do the same job with the core driving SCL.

## I2C target with a register bank: `asm/examples/i2c_target_burst.asm`, `i2c_target_rt.asm`

- ch0 is the I2C target in hardware ([channels.md](channels.md) section 2.2). Address `0x50`, SDA `uio[2]`, SCL `uio[3]`, external pull-ups. The core sets it up, fills the 64-register bank with `PUSH` and does not poll the bus.
- Write: the first byte sets the register pointer, the next bytes go to the registers. Read: the registers from the pointer on. Each write byte also goes to the host by the push link as a {F, byte} unit (F = 1 on the pointer byte).
- `i2c_target_burst.asm` fills the bank and halts. `i2c_target_rt.asm` shows a register map (ID, VERSION, TICKS, STATUS) and refreshes it about every 4,100 clocks.
- A full store (host busy, 32 units) holds SCL up to about 4,096 clocks, then NACKs the byte. Limits: [channels.md](channels.md) section 1.
- Measured in the cocotb model (`test_hlink.py`, `test_i2ct.py`): 100 kHz and 400 kHz with rise times and a bus timing monitor; SCL low 11 and high 11 clocks work with clock stretching.

## SPI target receive — `asm/examples/spi_target_rx.asm`

- Mode 0, MSB first, receive only. MISO is never driven. CS `uio2`, SCK `uio3`, MOSI `uio4`. ch0 RX on MOSI, clocked by the SCK rise, gated by CS low; each byte goes to the host by the push link. The core only sets up and halts.
- Another target's traffic (CS high) adds no byte, from the load on. A CS rise in a byte drops its bits and is a loss (cause 2). A full store (32 bytes, host too slow) is a loss (cause 1). After a loss the channel restarts at the first CS fall after the host ACK ([channels.md](channels.md) section 3.4).
- Rates: [channels.md](channels.md) section 1. Measured in `test_hlink.py`: SCK high 2 and low 2 clocks, frames of 1 to 300 bytes back to back.

## USB LS ACK — `asm/examples/usb_ls_ack.asm`

- D+ `uo[4]`, D− `uo[5]`, descriptor `0x54`. Bit = 40 clocks, SE0 = 80.
- Listing stores **NRZI D+ levels**, not PID bytes. No NRZI in the shifter. Compiler (or a human) writes line levels. Toggle = USB 0, stay = USB 1.
- LS J is D+ = 0. `OUT` drives pin1 from `Rs[0]` and pin2 from `~Rs[0]`.
- SYNC field is seven 0s then 1 = byte **`0x80`** LSB-first, not `0x01`. ACK PID is **`0xD2`**.
- Level bytes in the listing: `0x00`, `0xD5`, `0xE4`, then SE0 `PSET` both 0, idle J.
- Do not read the analog as `J`/`K` or `DF`/`EF` when the question is pin-4 high/low bits.

## USB FS ACK — `asm/examples/usb_fs_ack.asm`

- Same pins and shape. Bit = 5, SE0 = 10. J is D+ = 1 (LS inverted).
- Inter-byte `LDI` does not fit in a 5-clock hold. Last `OUT` of SYNC uses `R6=4` so the sticky tail restores 5.
- Level bytes: `0x01`, `0x2A`, `0x1B` (= LS levels XOR `0xFF`).
- **`0x2A` is eight D+ levels, LSB first, not a USB PID and not analog.**
- **FS TX is in scope. FS RX is a limitation** (5 clocks/bit will not be software-sampled).

## 10BASE-T TX

- Pin `uo[6]`, descriptor `0x66`. `OUTM`, `R3=6` (IEEE Manchester: 1 = low then high, 0 = high then low). Complement is off-chip.
- Preamble is **7× `0x55` + SFD `0xD5`** (64 bits), not 1500. 1500 is max payload. Min Ethernet frame is 64 bytes.
- `eth_10t.asm` — unrolled. `eth_10t_loop.asm` + `eth_10t_loop.dmem` — 27-byte runt, 216 bits, first `LD` in idle arms the OUTM stream, then `OUTM`+`DJNZ`. Leftover hold 5 hides `DJNZ` and the every-8-bits dmem refill.
- Ethernet is LSB-first on the wire. FCS is in the dmem image (`eth_tx.py` / WIRE).
- **NLP** is the 10BASE-T link pulse (~100 ns every ~16 ms), not the frame. Not listed yet.
- Other 10BASE-T-family PHYs (T1S / T1L) are different. Not this `OUTM`.

## Files that are not silicon

USB listings still `LDI` the shifter. Moving them to dmem+`LD` is later.

## JTAG / SWD / PS/2 / CAN

No TX listing yet. Plan: those TX programs, then RX, then details (NLP, real eth size), then optimize. See [future.md](future.md).
