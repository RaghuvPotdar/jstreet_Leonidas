# Listings (what the chip does today)

Every protocol below is a **program** on the verbs in [isa.md](isa.md). There is no protocol opcode. RX is `IN` / `INW`: `uart_rx_echo.asm`, `eth_10t_rx_echo.asm`, `i2c_target_burst.asm`, `spi_target_rx.asm`.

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

## I2C target burst write — `asm/examples/i2c_target_burst.asm`

- Target at the 7-bit address `0x50`. SDA `uio[2]`, SCL `uio[3]`, external pull-ups. The target drives low only and never stretches SCL.
- A write of N bytes: ACK the address and each byte, `CAP` each byte into the RX FIFO. STOP or a repeated START ends the write. A read (`0xA1`) or another address gets no ACK.
- `IN` is LSB first, so each FIFO byte is the wire byte bit-reversed. The host reads it with the pull handshake (data `uo0..uo7`, strobe pin 15, request `uio6`).
- A full FIFO still ACKs: the byte is dropped and `rx_ovf` is set. The host must drain fast enough.
- Measured in the cocotb model: SCL low 11 clocks or more, SCL high 10 clocks or more. 400 kHz at 60 MHz (75/75) passes.

## SPI target receive — `asm/examples/spi_target_rx.asm`

- Mode 0 (CPOL=0, CPHA=0), MSB first, receive only. MISO is never driven. CS `uio2` (`0xAA`), SCK `uio3` (`0xBB`), MOSI `uio4` (`0xCC`), all inputs. Host pins as the I2C target: data `uo0..uo7` (n=8), strobe pin 15, request `uio6`. `uio0` must stay low (`JL Z` always jumps).
- The speed depends on **fetch streaming** ([isa.md](isa.md), Fetch): after the `Rd=2` primer every op (`JL`, `IN Rd=1`, `CAP`) runs in its own clock, so a `JL` polls a pin every clock. `INW`, `LD`, `HALT` or a hold ≥ 2 in the loop stops the stream; a stream guard in every SPI test fails if one op per clock is lost (`test_spi_target_no_primer` shows it firing).
- Per bit: `wK: JL SCK,wK` loops while SCK is low; on high `IN MOSI` (`Rd=1`) samples. `fK`: four `JL SCK` (exit on low) and a back jump (fall chain, period 5). Bit 7: one `JL` on CS after the `IN`: CS high means the byte is not for this target: fall into `idle`, a fall chain like `f7` (four `JL SCK,w7` and a back jump) with the same phase, so the next rise is caught as after our own bit 7. Bit 0: `CAP` after the `IN`. After the load the program enters `idle` (waits for SCK low). CS is read only at bit 7, once per byte (26 clocks per byte at the limit). 76 words, unrolled.
- `IN` is LSB first: each FIFO byte is the wire byte bit-reversed (`0xB1` → `0x8D`).
- Limits, clocks seen by the 2-flop sync. **Measured**: PASS at the limit and FAIL at limit − 1 in `test_spi_target_ceiling`; the `G'` row in `test_spi_target_foreign_gap`; the CS rise and CS high rows in `test_spi_target_cs` (failure class and seen widths checked; skew = an edge seen 1 clock late, 9 patterns, every chain phase).

| Phase | Zero skew (measured) | ±1 skew per edge, real time (measured) |
|---|---|---|
| SCK high | ≥ 2 (33 ns) | ≥ 3 (50 ns) |
| SCK low | ≥ 2. 1 also works unless the fall is first seen on the back-jump clock: fails at high mod 5 = 1 (bits 6..1), = 2 (bits 7, 0) | ≥ 3; 2 with high 3 |
| Byte boundary low (`G`) | ≥ 2; (`H0`, `G`, `H7`) = (3, 1, 3), (3, 1, 2) pass, (2, 1, 3) fails | ≥ 3; 2 with high 3 |
| CS fall → first SCK rise, program in `w7` (after a whole byte of ours, or after the load) | ≥ −1: a MOSI setup limit (MOSI changes with the CS fall). MOSI set 2 clocks early: ≥ −2, the CS read limit. Margin only: a compliant mode 0 controller has lead > 0 | ≥ 0; ≥ −1 with MOSI early |
| Another target's last SCK fall → our first rise (`G'`; `H_f` = its last SCK high) | ≥ 2; 1 unless the foreign last fall is first seen on the chain's back-jump clock (the bit 7 rule). Common case, the chain started at that target's last rise: unless `H_f` mod 5 = 2 | ≥ 3; 2 unless `H_f` mod 5 = 1 (same back-jump condition) |
| CS rise for another target's traffic | ≤ 2 clocks after its first SCK rise | ≤ 1 |
| CS high time between frames | no limit (1 clock passes) | no limit |

  Fastest byte (zero skew): 26 clocks = 6 × (2+1) + 2 × (3+1); 25 fails. With skew: (H, L, G) = (3, 2, 2) passes every pattern and every one of the 8 skews of (previous fall, rise, fall) at every bit (`test_spi_target_skew_local`), 12 MHz SCK at 60 MHz; H = 2 fails (seen high 1); (3, 2, 1) fails when only the bit-0 rise is late (seen `H0` 2, `G` 1) and (3, 1, 2) when only the bit-7 rise is late (seen `H7` 2, low 1), the zero-skew failures above; the 9 uniform patterns make them fail only with a 0-clock seen pulse; 50% duty (3, 3, 3) passes, 10 MHz.
- **Proven** (window argument, not a test): these are the ceiling of this ISA under the assumptions 1 op per clock (streaming), one pin per op, `JL` jumps on low only, `IN` always shifts, 256-word imem with `pc` wrap, `SMP` cannot be clocked by SCK. The sweep measures each bound; the 26-clock byte is measured only for the shape tested (bits 7 and 0 high 3, others 2, all lows 1).
- Cycle trace, steady bit (`E` = the edge where the first sync flop takes the SCK rise): `E+1` `wK` sees it and falls through. `E+2` `IN` samples MOSI (the pad at `E+1`): MOSI changes with the fall, so high ≥ 2. `E+3..E+6` the chain reads SCK, `E+7` back jump (SCK not read), then again. Fall at `F`: `F+1` a chain `JL` sees it and jumps; `F+2` `w(K-1)` polls. If `F+1` is the back jump the fall is seen at `F+2`: with low 1 the next rise is already there and the bit is lost.
- Byte boundary: bit 0 `E+3` `CAP`, `E+4..` chain, which jumps straight to `w7`. Bit 7 `E+3` reads CS (the pad at `E+2`), so its chain starts at `E+4`. CS must be low at `E+2`: 2 clocks after the rise is seen, so the CS fall may follow the first rise (lead ≥ −2 when MOSI is set early; with MOSI moving at the CS fall the `IN` at `E+2` needs it at `E+1`: lead ≥ −1).
- Host rules: whole bytes only. A CS rise in a byte is not seen: the next frame's bits complete the byte; alignment comes back when a byte starts with CS high (that byte is dropped) or a frame ends on the target's byte boundary. Another target's SCK traffic is ignored if CS is high at most 2 clocks after its first rise; traffic with CS high adds no byte at any time, from the load on; our next frame must keep the `G'` row above (also after the 8-pulse realign and after a byte that starts with CS high). A full FIFO drops the byte and sets `rx_ovf`; SPI has no NACK. Every SCK edge counts: a glitch is a bit.
- Host start rule: the program reaches `w7` 30 clocks after the load ends (18 after the strobe pad turns on; measured). SCK rises with CS low before that are lost and the target slips (`test_spi_target_start_slip`: 1 and 3 bits lost, 3 junk bytes each). Recovery: 8 SCK pulses with CS high (the first ones complete one junk byte, the rest are dropped), then frames are received.
- `uio0` high: every `JL Z` falls through (misalignment); the one in the last word runs into unloaded imem (undefined on silicon).
- Alternatives measured (zero skew limits): `INW` rise / `IN` / `INW` fall, unrolled (the first version): high ≥ 5, low ≥ 3, boundary ≥ 7, ±1 skew 6/4/8, 6 MHz. The same with a `DJNZ` loop: high 5, low 5, boundary 11. CS check at the bit-7 rise with `INW`: high ≥ 6. Streamed with the CS check after the last fall (`lo: JL CS`): `G + H7` ≥ 4, and the CS rise must come with the last fall to be seen. Streamed with `idle` waiting for CS low: lead ≥ 3 from idle. Streamed with a 2-op `idle` (`JL SCK,w7` / `JL Z,idle`, entered by a `JL Z` after the CS check): `idle` reads SCK only every 2nd clock from `E+5`, so after another target's byte our first rise is missed at (`H_f`, `G'`) = (2, 1), (2, 2), (3, 1) and passes at (2, 3), (3, 2), (4, 1) (`test_spi_target_foreign_gap` keeps it as a mutant). The current `idle` (a fall chain with the phase of `f7`) moves that limit to the bit 7 rule.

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
