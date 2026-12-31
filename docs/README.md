# Leonidas docs

Leonidas is a dumb pin machine on Tiny Tapeout (IHP). Top module `tt_um_RaghuvPotdar_Leonidas`. The opcode is a verb. The protocol is the program. Load a different listing to change protocol.

Target clock **60 MHz** (STA period 16.667 ns). Questa TB uses 20 ns. Pins `uo_out` idle `8'hFF`. `ui_in` is the host byte, not a pin. Jane Street question we want: **what else can this chip do?** not a catalog of extra opcodes.

The RTL implements the opcodes `LDI` `PSET` `OUT`/`OUTM` `DJNZ` `HALT`/`JMP` `REL` `JL` `JC` `SEQ`/`SNEQ` `LD` `ST` `IN`/`INW` and `CH` (channel ops `CFGA` `CFGB` `PUSH` `CTL` `WAIT` `RCV`), a 3R1W register file, 512×16 instruction memory (two 256×16 SRAMs), 256×8 data SRAM, eight channels with RX store and TX queues, and a push host link ([channels.md](channels.md)). Opcodes `1011`–`1101` are reserved no-ops (the RX Stage 1 ops `CAP` `SMP` `HCFG`/`HRDY` `LDH` `ODO` are removed). Examples cover UART, SPI, I2C, USB LS/FS ACK transmission, Manchester TX and RX, and UART, SPI and I2C controller and target receive on channels.

Consult before ISA, RTL, or listing changes. Do not spend the reserved opcodes `1011`–`1101` for foresight. Do not revert unsolicited work without asking.

## Read in this order

| File | What |
|---|---|
| [info.md](info.md) | Tiny Tapeout page: load strobes, how to test |
| [isa.md](isa.md) | 16-bit ISA as implemented |
| [channels.md](channels.md) | Channels, RX store, TX queues, push host link (RXPHASE1) |
| [listings.md](listings.md) | Programs, pins, timings, USB/eth bytes |
| [programmability.md](programmability.md) | Why the chip looks like this |
| [future.md](future.md) | RX draft, roadmap, rejected ideas, every parking-lot note |
| [sim.md](sim.md) | Questa and cocotb commands |

Old UART-only notes in `notes/programmability.md` are **historical**. They do not describe this chip.

## What is in the tree

| Path | Role |
|---|---|
| `src/` | RTL (`leonidas.sv` top wrapper) |
| `asm/assemble.py` | Assembler → hex |
| `asm/examples/` | Protocol programs |
| `test/` | cocotb + Icarus (WSL) |
| `questa/` | RTL sim + WLF (Windows Questa) |
