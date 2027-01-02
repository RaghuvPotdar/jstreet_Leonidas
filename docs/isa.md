# ISA

A program is a list of 16-bit words in a 512-word memory. The address of a word is 9 bits. Execution starts at word 0. After word 511 the core halts, as if a `HALT` stood there (a jump that is taken at 511 still jumps). This halt is implied: it is not an instruction. A `HALT` written at word 511 is an instruction like any other (owner 2027-01-01). A skip (`SEQ`, `SNEQ`) at 510 or 511 also halts. The opcode is bits 15 through 12. The other bits mean whatever that opcode says.

The first byte stored for a word is bits 7 through 0. The second byte is bits 15 through 8. How those bytes are strobed in is in [info.md](info.md).

```
15        12 11        8 7         0
+-----------+-----------+-----------+
| opcode    | payload, per opcode   |
+-----------+-----------+-----------+
```

| Opcode | Name | Encoding |
|---|---|---|
| `0000` | `LDI` | `0` ‖ `Rn`(3) ‖ imm(8) |
| `0001` | `PSET` | `Rp`(3) ‖ `L1` ‖ `Rd`(3) ‖ `L2` ‖ 0 |
| `0010` | `OUT` | `Rp`(3) ‖ `Rs`(3) ‖ `Rd`(3) ‖ `M` ‖ 0 |
| `0011` | `DJNZ` | target bit 8 ‖ `Rn`(3) ‖ target bits 7:0 |
| `0100` | `HALT` / `JMP` | bit 11 = 0: `HALT`, the other bits are ignored. Bit 11 = 1: `JMP`, 0(2) ‖ target(9) |
| `0101` | `REL` | `Rp`(3) ‖ `Rd`(3) ‖ 0 |
| `0110` | `JL` | `Rp`(3) ‖ target(9) |
| `0111` | `LD` | `Rn`(3) ‖ `Rm`(3) ‖ 0 |
| `1000` | `IN` | `Rp`(3) ‖ `Rs`(3) ‖ `Rd`(3) ‖ 0 ‖ `W` ‖ `M` |
| `1001` | `JC` | `Rp`(3) ‖ target(9). See [channels.md](channels.md) section 4 |
| `1010` | `SNEQ` / `SEQ` | `0` ‖ `Rn`(3) ‖ number(8): `SNEQ`. `1` ‖ `Rn`(3) ‖ `Rm`(3) ‖ `N` ‖ 0(4): `N` = 0 `SEQ`, 1 `SNEQ` |
| `1011`–`1101` | reserved (no-op) | ignored |
| `1110` | `ST` | `Rs`(3) ‖ `Rm`(3) ‖ 0 |
| `1111` | `CH` | `a`(3) ‖ `b`(3) ‖ `c`(3) ‖ `fn`(3). fn: 000 `CFGA`, 001 `CFGB`, 010 `PUSH`, 011 `CTL Rp,Rs,Rd` (Rs[6] = 1 loads the host link settings from Rd), 100 `WAIT`, 101 `RCV`, 110 reserved (no-op, was `HLNK`), 111 reserved (no-op). See [channels.md](channels.md) section 4. Channel units are 1..16 bits. `CFGB` Rp[4] = 1 turns on the clock hold. `PUSH` and `RCV` byte 2 and 3 carry no data (`RCV` reads 0), `JC` indices 16..22 read 0. Status: built. |

## Register file

Eight architectural registers, `R0`–`R7`, each 8 bits. The file is **3R1W**: combinational reads on ports **P** (descriptor), **S** (shifter / `DJNZ`), **D** (duration); one clocked write. A reset sets all registers to 0.

A timed op (`PSET` / `OUT` / `REL`) issues in **one cycle** and needs those three values at once. That is why there are three read ports, not one. Serializing the reads would add issue clocks and break 5-clock FS bits.

`LDI` writes a register (descriptors, counts, **dmem addresses**). Payload bytes do not live in the instruction stream. They live in a second SRAM (`256x8` dmem). The compiler emits `LDI Rn, addr`; `LD Rn, [Rm]` reads `dmem[Rm]` and post-increments `Rm`. Loading either SRAM is the host strobe path in [info.md](info.md).

A register is read only when an op **issues**. Pin levels live in `uo` / `uio` / `oe` flops after that. `LDI` into a register does not change a pin that already holds a level. Overwriting a descriptor does not release the old pin — `PSET` / `REL` that pin first.

**Interlock (owner decision 2026-12-20).** No op uses a stale register. Two ops write a register after their start clock `S`:

| Write | Lands in clock |
|---|---|
| `IN` sample into `Rs` | `S + ceil(Rd/2)` (`Rd=1`: `S`; `INW`: the clock that sees the edge). If another op writes a register in that clock: the first later clock with no register write. |
| `OUTM` stream refill into `Rs` | `S + 2`, `S` = start of the 8th `OUTM` |
| `OUTM` stream pointer write-back into `Rm` | `S + 3`, or the first later clock with no register write |

If an op reads (`Rp`, `Rs` or `Rd`) a register with such a write still to land, it waits. It commits in the clock after the write lands, with the new value. Only fields that the op really reads count: for example not the channel number of `PUSH`. The channel ops forward `Rs`: they do not wait for an `IN` sample, and they wait for a refill only until `S + 2`. A `JL` that waits samples the pin in its real commit clock.

Cost = the wait. The op and all ops after it move later by the same number of clocks, and a stream continues. Nothing else changes: an op with no register in flight costs 0 extra. For the op directly after `IN Rp, Rs, Rd` that reads `Rs` (not forwarded):

| | `Rd=1` | `Rd=2` | `Rd=3` | `Rd≥4` |
|---|---|---|---|---|
| In a stream | 0 | 1 (timed op: 0) | 1 (timed op: 0) | 0 |
| Not in a stream | 0 | 0 | 1 (timed op: 0) | 0 |

With `Rd≥4` the write lands before a hidden op commits (`hold==1`), so the wait is 0. A hidden register write in the sample clock (`Rd` 2 or 3) delays the `IN` write by 1 clock; the next op pays 1 clock if it reads `Rs`. A buffered `DJNZ` or `JL` that prefetches at `hold==2` while its register is in flight issues its target again at the commit: cost 0. The stream can then go on after it, so the ops after the next one can start earlier than without the `IN` hazard, never later. After the 8th `OUTM` with `Rd≥4`, the refilled `Rs` costs 0; the pointer `Rm` costs 1 for a hidden non-timed op at `Rd=4`, else 0.

`CTL` always reads `Rd`, also when Rs[6] = 0 and the link is not loaded. So a `CTL` whose `Rd` field names a register with a write still to land waits one bubble, even if it does not use `Rd`.

The interlock does not order two writes: see the write rule in `IN`, and the `Rd≥4` rule of the stream in `OUT`.

## Pin descriptor

An 8-bit descriptor is two pin numbers:

```
7        4 3        0
|  pin    |  pin    |
```

Write the same pin in both nibbles for one pin. Write two different pins to touch both in one op. There is no pair type and no 2p/2p+1 index.

- `PSET`: low nibble ← `L1`; if the nibbles differ, high nibble ← `L2`. Same pin twice uses `L1` only.
- `OUT`: low nibble ← `Rs[0]`; if the nibbles differ, high nibble ← `~Rs[0]`.
- `REL`: release every distinct pin in the descriptor.
- `JL`: tests the low nibble.

Pin numbers are 4 bits. Pins 0–7 are `uo_out[0]`–`[7]`. Pins 8–15 are `uio[0]`–`[7]`. `ui_in` is not in the pin space. `uo_out` resets high. `uio` resets to inputs.

USB D+/D− is `0x54` (pins 5 and 4). One pin, e.g. D− only, is `0x55`.

## Duration

`Rd` is a register. That is the baud / bit-time. There is no baud generator. `LDI R3, N` then `OUT …, R3` / `PSET …, R3` holds the pin for `N` clocks (`N=0` means 256). The listing picks `N`; the chip does not.

On issue, `hold ← Rd−1` (a datapath flop, not dmem, not the shifter). `hold` counts down every clock. The start clock is one of the duration clocks, so leftover is `Rd−1`. After `hold` hits 0 the pin **keeps its level** until a later op writes that same pin.

Driving a `uio` pin turns `uio_oe` on. `REL` turns it off (`uo` is driven 0).

## Fetch / `pc` / `asked`

imem is 1-port SRAM. It reads in one clock: the address on `pc` in clock `c` gives the word on `instr` in clock `c+1`. `issue` sends `issue_addr` into that SRAM. `asked` is `issue` delayed two flops and gates execution. The op that executes is the word of the **latest** issued address (`asked_addr`), not the address of the issue that set `asked`. So after a re-issue, a target can execute one clock after its own issue. This is why `Rd=2` costs less than `Rd=1` in the table below. `pc` is **the address being issued**, not the op that is executing. `shown` holds the last `pc` when `issue` is 0.

**Streaming.** Because `asked` comes from the issue two clocks back but the word comes from the latest address, two issues in flight give one op per clock, with no branch penalty. A timed op in a stream, after a non-timed op or an `Rd=1` timed op, starts in its own slot: its pad changes at the edge at which a non-timed op in that place would commit (measured with `PSET`, `Rd=1`; owner 2027-01-01). Keep (each issues in its own clock): `JL` taken or not, `LDI`, `DJNZ`, `ST`, `IN` with `Rd=1`, `PSET` / `OUT` / `REL` with `Rd=1`, `IN` mode `1x` (no-op), and a timed op with `Rd=2` followed by a non-timed op. `JC`, `SEQ` and `SNEQ` also keep the stream, but take 2 clocks. Start: a timed op with `Rd=2` (`IN` or `PSET`) followed by non-timed ops; tested after `LDI`, after `PSET Rd=1`, and deferred after `PSET Rd=3`. A timed op with `Rd=3` that runs **outside** a stream also starts it (tested with no stream before, and after a stream that an `Rd=3` op stopped). `Rd` 1, 4, 5 and 6 outside a stream do not start it. Stop: `INW` (no issue while it waits), `LD`, `HALT`, a timed op with `Rd=2` followed by a timed op (deferred at `hold==1`), any timed op with `Rd≥3` inside the stream (measured `Rd` 3, 4, 6). The stream does not come back after the stop: the ops after one `Rd≥3` hold run at one op per 2 clocks until the next start op. Without the start op, a run of non-timed ops is one op per 2 clocks. This depends on the 1-clock imem read. `test_fetch_stream` checks each case. The cost tables below are **not streaming** (no start op before the timed op). With the stream running into the timed op (`test_issue_timing_streamed`): one non-timed op after `Rd` costs `Rd=1` +1, `Rd=2` 0, `Rd=3` +1, `Rd=4` +2, `Rd≥5` 0; `LD` then the next op costs `Rd`+3 for `Rd=1`, `Rd`+2 for `Rd≥2`. The 0 for `Rd≥5` is not for ops that are not prefetched (`LD`, `ST`, `JC`, `SEQ`, `SNEQ`, `RCV`): they cost more there.

A timed op (`PSET` / `OUT` / `REL`) issues the next sequential address on its start clock, then keeps issuing that same address every leftover clock until the word arrives and is buffered (`!buf_v`). Two consecutive `issue`s of the same address → `asked` **high for two clocks** and `instr` repeats. Once `buf_v` is set, leftover clocks do not re-issue.

At `hold==2`, a buffered non-pin op (`DJNZ` / `LDI` / `JL` …) issues its **target** (or `addr+1`) so the next timed op is already in flight. At `hold==1` that op commits (RF write). The prefetch is skipped when `asked` is high at `hold==2`: the word is buffered instead. Cost of one non-timed op between two timed ops, in clocks after `Rd`, not streaming (streamed: see Streaming above; measured, approved by the owner 2026-12-27): `Rd=1` +3, `Rd=2` +1, `Rd=3` 0, `Rd=4` +1, `Rd=5` +2, `Rd≥6` 0. The 0 for `Rd≥6` is not for ops that are not prefetched (`LD`, `ST`, `JC`, `SEQ`, `SNEQ`, `RCV`): they cost more there. Two non-timed ops cannot both hide in one hold. Execute of a timed op is `do_start` (or `do_defer` at `hold==1` if the next op is also timed).

The memory is two 256x16 SRAMs. Both read in every clock; a flop picks the right word in the next clock. The program does not see the two SRAMs.

`next_addr` is written by execute: `op_addr+1`, or the `DJNZ`/`JL`/`JMP` target. That is what advances `pc`.

## LDI — `0000`

```
15    12 11 10     8 7          0
| 0000  | 0 |  Rn  | immediate |
```

Writes the immediate into `Rn`.

## PSET — `0001`

```
15    12 11  9 8  7   5  4  3    0
| 0001  |  Rp |L1| Rd  |L2|  0   |
```

Drive `pin1` to `L1`. If the descriptor has two pins, drive `pin2` to `L2`. One pin: `L2` is ignored. Wait `Rd` clocks.

Assembler: `PSET Rp, L, Rd` writes `L1=L2=L`. `PSET Rp, L1, L2, Rd` sets them separately.

## OUT — `0010`

```
15    12 11  9 8   6 5   3 2 1 0
| 0010  |  Rp |  Rs |  Rd |M| 0 |
```

Low nibble ← `Rs[0]`; if the two pin fields differ, high nibble ← `~Rs[0]`; then `Rs ← {0, Rs[7:1]}`. Wait `Rd` clocks.

`M` (`[2]`) is IEEE 802.3 Manchester. Issue drives `~Rs[0]` (pin2 `Rs[0]`); after `Rd >> 1` clocks those pins XOR, so a `1` is low then high and a `0` is high then low. `Rd=0` is 256 clocks, flip at 128. `Rd=1` never flips. Assembler: `OUT` has `M=0`, `OUTM` has `M=1`. `[1:0]` stay 0.

UART / SPI duplicate one pin in both nibbles. USB puts D+ and D− in the two nibbles.

**UART** (`asm/examples/uart.asm`): idle high, `PSET` low = start, eight `OUT`s = data LSB first, `PSET` high = stop. The byte is `LDI R0, 0xB1` — **not dmem**. `R3` is clocks/bit (16 in that listing; change the immediate). `R1` is the bit count (`DJNZ`). `R0` is the shifter: `LDI` fills it; each `OUT` writes `{0, R0[7:1]}`. After eight `OUT`s `R0` is 0. Nothing auto-reloads on `OUT`. The bit loop stops because `DJNZ R1` hits 0, not because the shifter is empty.

Small immediates can stay `LDI R0, byte`. Long payloads use dmem:

```
LDI  R5, pkt        ; address in dmem, not the bytes
LDI  R4, nbytes
L:   LD   R0, [R5]  ; 2 clocks: REN+R5++ then R0 ← dout
     OUT  R1, R0, R3
     DJNZ R4, L
```

`LD` into `Rs` also arms an **OUTM stream**. After 8 `OUTM`s of that `Rs`, leftover hold loads `dmem[dptr]` into `Rs` and write-backs `Rm`. Count is 8 issues, not `Rs==0` (`0x01` is empty after one shift). `OUT` does not refill. `LDI` into `Rs` disarms. First byte is a software `LD` in idle (legal high). Last `OUTM` prefetches one extra dmem byte. Needs leftover hold ≥ 3 (`Rd` ≥ 4). **Rule (known chip limit):** with `Rd` = 4, put one other instruction between the 8th `OUTM` and an `LD`: a useful one, or `LDI` into a free register. An `LD` directly there loses the last `Rm` write-back, so `Rm` is 1 too low, and nothing reports it. `Rd` ≥ 5 needs nothing. `ST` there is right.

10BASE-T TX is `OUTM` with `R3=6` (one data bit per issue) and a bit-count `DJNZ`. RX is `INW` (see `IN`).

NRZI and stuffing are compiler work (bytes in dmem are line levels). Manchester polarity is IEEE in the chip.

## DJNZ — `0011`

```
15    12 11 10     8 7          0
| 0011  | t8|  Rn  |  t7..t0   |
```

`Rn ← Rn - 1`. If not 0, jump to `target`.

**Targets.** `DJNZ`, `JL`, `JC` and `JMP` have a 9-bit target: any of the 512 words. Where the jump or its target is does not change the clocks. In the assembler a target is a label or a number (0 to 511). The assembler makes one word of each line and adds nothing. It gives an error for more than 512 words, a jump to a label behind the last word, and a name (label or `.equ`) used twice.

## HALT — `0100`

Stops new issue. An in-progress hold finishes. Pins stay. `running` stays set. Bit 11 = 0, the assembler writes `0x4000`.

## JMP — `0100`, bit 11 = 1

```
15    12 11 10  9 8          0
| 0100  | 1 |  0  |  target   |
```

Jump to `target`, any of the 512 words. Always taken. Changes no register, no pin, no flag and no stream. Bits 10:9 are reserved: write 0. It takes the same clocks as a taken `DJNZ` in the same place and hides in a hold like it.

## REL — `0101`

```
15    12 11  9 8   6 5        0
| 0101  |  Rp |  Rd |    0     |
```

Release every distinct pin in `Rp`. Wait `Rd` clocks.

## JL — `0110`

```
15    12 11  9 8            0
| 0110  |  Rp |    target   |
```

If `pin1` of `Rp` reads 0 on `uio`, jump; else fall through. `uo_out` reads as 1. Sample is **two flops** behind the pad.
When a buffered `JL` prefetches its destination at `hold == 2`, that sample determines the branch. Exception: if `Rp` is in flight at that clock (Interlock), the `JL` samples at its commit.

## LD — `0111`

```
15    12 11  9 8   6 5        0
| 0111  |  Rn |  Rm |    0     |
```

`Rn ← dmem[Rm]`, then `Rm ← Rm + 1`. `Rm` wraps from 255 to 0. Two clocks because the file is 1W: cycle 0 asserts REN and writes `Rm`; cycle 1 writes `Rn` from `A_DOUT`. `LD` never hides: it is not prefetched at `hold==2`. After a timed op of `Rd`, not streaming, `LD` then the next op costs (measured, for information) `Rd`+2 clocks for `Rd≥3`, `Rd`+3 for `Rd=2`, `Rd`+4 for `Rd=1`. Keep it off an FS bit boundary. The same `LD` arms `OUTM` to consume the rest of dmem during leftover hold (see `OUT`).

## ST — `1110`

```
15    12 11  9 8   6 5        0
| 1110  |  Rs |  Rm |    0     |
```

`ST [Rm], Rs`: `dmem[Rm] ← Rs`, then `Rm ← Rm + 1`. The mirror of `LD`, for any data that a program wants to keep: received bytes, tables, or a register it needs for something else. Bits 1:0 of `ST` and of `LD` are reserved for a memory page: write 0.

- One clock (`LD` takes two): one memory write and one register write. Like `LD` it is not prefetched at `hold==2`. **Rule:** after a timed op, the op after `ST` never starts later than it would after `LD` in the same place. Measured, for information only, not streaming: `ST` then the next op costs `Rd`+3 clocks for `Rd=1`, `Rd`+1 for `Rd=2`, `Rd` for `Rd=3`, `Rd`+1 for `Rd=4`, `Rd`+2 for `Rd` 5 to 8.
- `Rm` wraps from 255 to 0. `Rs` = `Rm`: the old value, the address, is stored.
- An `LD` of the same address right after the `ST` reads the new byte.
- `ST` waits if `Rs` or `Rm` still has a write on the way (Interlock).
- It does not start, stop or move an `OUTM` stream. A stream (`Rd≥4`) reads its next byte from dmem at its refill: a byte stored before the 8th `OUTM` is sent, one stored after it is too late and the old byte is sent.
- The host loads dmem only before the start. Its strobes do nothing while the program runs. Reset does not clear dmem.

| Limit | Whose problem | What to do |
|---|---|---|
| 256 bytes for loaded and stored data together | chip | Plan the memory in the program. |
| No protection and no end of a buffer: `ST` overwrites what is there, 255 goes to 0 | user | Check a start address that comes from outside with `JC` on its bits, limit the bytes with `DJNZ`. |
| The core moves each byte: `RCV` 2 + `ST` 1 clocks plus the loop | chip | Enough for I2C, UART and SPI at the rates in [channels.md](channels.md) section 1. |
| `Rm` is the pointer of an `OUTM` stream that still runs: the stream writes its own address back into it | user | Use another register for `ST`. |
| `ST` directly after the 8th `OUTM` of a stream with `Rd` < 4: the byte can go to the stream's address, or `Rm` is not increased. No error | user | Keep the stream rule `Rd` ≥ 4. |
| The host cannot read dmem | chip | The program sends the bytes on a TX channel. Bytes that a channel receives can also go to the host directly (`NB` = 0). |

## IN — `1000`

```
15    12 11  9 8   6 5   3 2 1 0
| 1000  |  Rp |  Rs |  Rd |0|mode|
```

Listen on `pin1` of `Rp`. Never drives, never sets `oe`. Shift `Rs ← {bit, Rs[7:1]}` (LSB first, same as `OUT`). `uo` pins read 1. Sample is the 2-flop synced `uio`, same as `JL`.

| `[1:0]` | Asm | Behaviour |
|---|---|---|
| `00` | `IN Rp, Rs, Rd` | Timed op, hold `Rd`. Sample at `hold == Rd>>1` (same clock as the `OUTM` flip): `ceil(Rd/2)` clocks after issue. `Rd=1` samples on issue. |
| `01` | `INW Rp, Rs, Rd` | Stall until `pin1` differs from its level at issue. Shift in the **new** level. Then hold `Rd` from that clock, like a timed op issued at the edge. `Rd=1` and `Rd=2` are the same (hold 2). Waits forever. A level that is already visible at issue becomes the reference: that edge is not caught. |
| `1x` | — | Reserved. Executes as a no-op. |

`INW` issued at `S`, edge seen at `D` (`INW` stops the stream, so this is not streaming): the next timed op starts at `D+2` (`Rd≤2`). A non-timed op after `INW` hides only if its word arrives by `D`: with `D ≥ S+2`, `Rd=3` hides it; with `D = S+1`, `Rd≥4` is needed.

`Rs` is read at issue and written at the sample. An op that reads `Rs` before that waits (Interlock). Do not write `Rs` with a hidden op between (`LDI`, `LD`): the sample lands later and wins. `RCV` writes the RF in the clock after its commit (CH stage, [channels.md](channels.md) section 4): it takes 2 clocks, like `JC`. A hidden `RCV` into `Rs` writes after the sample, so the `RCV` byte wins (`IN` with `Rd` 2–3, `test_chs_rcv_after_in_sample`). If another hidden op writes the RF on the sample clock, the sample lands one clock later (`IN` with `Rd` 2–3 and a hidden op after it); this does not apply to `RCV`, which writes in the clock after its commit.

UART RX: `INW` on the start edge with `Rd = bit`, then eight `IN …, bit` (`asm/examples/uart_rx_echo.asm`). Manchester RX: `INW` with `Rd` ≈ ¾ bit, looped. Each mid-bit edge re-locks, so sender clock error does not accumulate (`asm/examples/eth_10t_rx_echo.asm`).

## SEQ, SNEQ — `1010`

```
15    12 11 10     8 7          0
| 1010  | 0 |  Rn  |   number   |    SNEQ Rn, number

15    12 11 10     8 7    5  4  3      0
| 1010  | 1 |  Rn  |  Rm  | N |   0    |    N = 0: SEQ Rn, Rm    N = 1: SNEQ Rn, Rm
```

`SEQ`: skip the next word if the two are equal, else run it. `SNEQ`: skip it if they are not equal. The number is 0 to 255. Bits 3:0 of the register form are reserved: write 0.

- Changes no register, no pin, no flag and no stream.
- Waits for a register that is still being written (Interlock).
- Takes the clocks of `JC`, the same for skip and no skip, and is not prefetched: 1 clock more than `JL` ([channels.md](channels.md) section 4, JC timing).
- `SEQ` with a number does not exist. The assembler gives an error. Use `SNEQ`, or put the number in a register.
- One word is skipped. To pass more, put a `JMP` there. "If R4 is 5, go to x": `SNEQ R4, 5`, then `JMP x`.

## Reserved opcodes — `1011`–`1101`

No-op: next word. `1001`–`1101` were the RX Stage 1 ops (`CAP`, `SMP`, `HCFG`/`HRDY`, `LDH`, `ODO`), the receive FIFO and the pin host read. Channels and the push host link replace them ([channels.md](channels.md)). The assembler has no mnemonic for them.

`CH` fn 110 and 111 are also reserved no-ops. The `EXT` draft in [future.md](future.md) is superseded. Do not spend a reserved opcode for foresight.

## Scope notes

- **FS TX** is in scope (5 clocks/bit). **FS RX is a limitation** (not software-sampled).
- No PID comparator, no protocol-select pin, no ALU. A PID check is a program (`SNEQ` compares a whole byte).
- No `OUTD`. Two pins live in the descriptor nibbles. `PSET` has `L1`/`L2`.
- No circular imem. Payload is dmem (`256x8`), 8-bit address in an `Rn`.
- `OUT[1:0]` stay 0. RX is its own opcode (`IN`), not an `OUT` overload.
- Programs, pins, and timings: [listings.md](listings.md). Drafts and ideas: [future.md](future.md). How to run sim: [sim.md](sim.md).
