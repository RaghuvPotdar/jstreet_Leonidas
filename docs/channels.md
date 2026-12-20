# Channels

Generic I/O channels. A channel moves bits between a pin and a queue. The program sets the timing, the gate and the width. No op, field or name is specific to a protocol.

Status: approved spec for phase 1 (channels + SPI). It becomes silicon only after the phase 1 tests pass. [isa.md](isa.md) stays the reference for the existing ops. `HCFG`/`HRDY`, `SMP`, `CAP`, `LDH`, `ODO` and the old RX FIFO do not change. Later, when channels pass, those ops are compressed (mostly deleted).

Owner decisions (2026-12-19) are in this file. Points marked **rule** are program or host rules: hardware does not check them.

## 1. Limits and what will not work

Whose problem: **chip** = this design. **protocol** = the bus standard. **host** = the external host. **user** = the program and the pin plan.

| What | Why | Whose | Direction |
|---|---|---|---|
| SPI target reply in byte k+1 that depends on byte k, with bit 0 launched after the sampling edge | Bit 0 of byte k+1 goes out on the edge where byte k completes. | chip | `FB` = 1 (CFGB Rd[4]): bit 0 of each unit launches on the opposite edge. Data-request latency rule below. |
| Core-made reply in byte k+1 (`FB`) | `RCV`, `LD`, `PUSH` must finish before the opposite edge of the last bit of byte k. | chip / user | **Rule:** SCK high (mode 0) of the last bit ≥ 9 clocks for a dmem-table reply. A preloaded reply has no limit. A host-made reply: host latency, host problem. Later: a hardware table lookup. |
| `FB`: bit 0 of each later unit has only the half period after the opposite edge (found in phase 1) | Bit 0 launches on the opposite edge and reaches the pad 3 to 4 clocks after it, so it must be there before the next sampling edge. | chip | **Rule (approved 2026-12-19):** SCK low (mode 0) ≥ 4T + t_in + t_out + t_su: 5 clocks in the phase 1 bench model. Low 4 fails: the controller latches the last bit of byte k-1 as bit 0 of byte k. Accept, or slow the low phase. |
| SPI target full duplex above 10 MHz: not supported. 10 MHz (6T) is the supported rate. 12 MHz (5T) works only when SCK is not late against the other pins: in the phase 1 bench it passes without skew, and it fails in all four modes with SCK 1 clock late (MISO one sample late). Above 12 MHz: will not work. | MISO reaches the pad 3 to 4 clocks after the SCK pad edge, plus t_in + t_out (2-flop sync at 60 MHz). | chip | Accept. |
| SPI target, MISO shared, CS fall to first sampling edge < about 5 clocks: will not work | Bit 0 is not on the pad in time. | protocol / controller | Slow the controller CS setup. If MISO is not shared, use `PD`. |
| SPI controller with B < 3 (above 10 MHz): will not work | MOSI launches 4 clocks after the loopback edge. Setup is 0 at B = 2. | chip | Later: a period-aligned MOSI. |
| Controller SCK on a uo pin: will not work | MOSI and MISO are clocked from the SCK loopback. uo pins cannot be read. | user | Put SCK on uio. |
| Open drain on a uo pin: will not work | uo cannot tri-state. `OD` on uo acts as push-pull. | user | Use uio. |
| RX units shorter than NCH + 1 clocks on all channels, with a host read in the same clock: loss | One SRAM port. Each channel holds 1 finished unit. | chip | Bound in section 3. Loss is flagged (L). |
| Queue full: loss | Fixed partition. | host | Drain faster. Loss is flagged. |
| The host cannot tell how many units were lost, and it sees a loss after the last entry only when the queue is empty | L is one bit. While the queue has a head entry, CHSTAT [7] describes that entry (owner decision 2026-12-20). | host | After traffic stops: drain the queue, then one CHSTAT. [5] = 0 and [7] = 1: at least one unit was lost after the last entry. |
| Protocol inputs on ui_in while the host link is enabled: will not work | ui_in carries the link bytes. | user | Put protocol inputs on uio. |
| Old `HCFG` path and new link enabled together | Both drive host pins. Old wins on its pads. | user | **Rule:** enable one at a time. |
| NCH > 8: will not work with this encoding | Channel fields are 3 bits. | chip | Revise the encoding. CTL Rs[7:6] is reserved for this. |
| JC cannot test unit bits 23..31 | JC index space is 5 bits. | chip | Use RCV. Later: a wider JC. |
| JC sees status one clock late | JC is registered (Plan B) for 60 MHz timing. | chip | Section 4 gives the exact visibility (approved 2026-12-19). |
| WAIT with timeout 00 never ends if nothing happens | That is its definition. | user | Use a timeout. |
| Period RX drift with no data edge | Relock happens only on data edges. | protocol / user | **Rule:** \|Δf/f\| · M · B + 1 < B/2, M = bits since the last edge. UART (M ≤ 10): about ±3.9% at B = 8. |
| RX period mode B = 1 | half = 0: samples land at the edges. | user | B ≥ 2. B ≥ 8 recommended. |
| A glitch on a clock pin | Each seen edge counts. No filter. | user / board | Clean the clock. |
| An edge in the same clock as the gate going inactive | Not counted (same s1 sample). | protocol | A compliant CS changes away from SCK edges. |
| Core-made reply: the first byte of a frame is the reply to the last byte of the frame before (`ch_spi_fb_reply.asm`) | The core also queues a reply to the last byte of a frame. No clock edge is left to send it, so it stays in the FIFO. | user | If this is not wanted: while CS is high, and after that last `PUSH`, flush the TX channel (`CTL` Rs[3]) and `PUSH` the first byte again. |
| TX underrun | Clock modes: the load point peeks an empty FIFO; the first MODE edge after it commits an idle unit (N × IL) and sets UR. A PUSH that comes after the peek is not used for that unit: it goes out whole in the next unit or frame. Period mode: an empty FIFO at the load point. | host / user | Feed earlier: the entry must be in the FIFO before the load point. Depth is 4. |
| A channel cannot stretch a clock | Channels never hold another pin. | chip | The core stretches with `PSET` (phase 3). |
| Deferred: NRZI, bit stuffing, CRC, Manchester / 10BASE-T, CAN, JTAG / SWD, USB RX | Out of phases 1 to 3. | n/a | [future.md](future.md). |

## 2. Channel model

`NCH` = 8 (RTL parameter, max 8 with this encoding). Each channel is RX or TX.

**Pin spaces.** Input fields: 0..7 = `ui_in[0..7]` (`byte_s2`), 8..15 = `uio[0..7]` (`uio_s1`). Output fields: 0..7 = `uo_out`, 8..15 = `uio`.

**Per-channel registers.**

| Register | Bits | Meaning |
|---|---|---|
| DIR | 1 | 0 RX, 1 TX |
| DPIN | 4 | data pin (RX: input space, TX: output space) |
| MODE | 2 | 00 period B. 01 rise, 10 fall, 11 either edge of CPIN |
| CPIN | 4 | clock pin (input space). It may equal DPIN. |
| B | 8 | clocks per bit, 0 = 256 (period mode) |
| SE | 1 | period mode: start bit. Ignored in clock modes. |
| IL | 1 | idle level. TX idle and stop bit = IL, start bit = ~IL. RX SE start = change to ~IL. |
| GE, GPOL, GPIN | 1, 1, 4 | gate enable, active level, gate pin (input space) |
| N | 5 | bits per unit, field + 1 = 1..32 |
| MSB | 1 | 1 = MSB first |
| OD | 1 | TX and response drive: open drain (uio only) |
| NB | 1 | RX: 1 = do not write the queue (core only) |
| PD | 1 | TX clock mode: drive bit 0 of the FIFO head while the gate is inactive (unshared lines only) |
| RS, RV | 1, 1 | response slot after N bits (clock modes), and the bit to drive |
| FB | 1 | TX clock mode: bit 0 of each unit launches on the edge opposite to MODE; bits 1..N-1 launch on the MODE edge |
| state | | run, k, t, ph, shifter 32, q, cprev, dprev, slot, RB, uv, pv, pcnt, pP, Lnext, L, UR |
| TX FIFO | | 4 × 32 flops plus pointers. RX: slot 0 = holding / last unit. |
| RX queue | | write and read pointers, count (SRAM partition) |

TX FIFO is in flops: an SRAM FIFO would share one port with RX writes and host reads and make cycle-exact launch depend on arbitration.

**Active.** `act = run && (!GE || s1(GPIN) == GPOL)`. A channel shifts only while act = 1.

**Gate goes inactive.** RX with 0 < k < N: writes a partial unit (P = 1, count = k). TX: drops the unit in the shifter and releases DPIN (unless PD). A unit that is only peeked (load point passed, no commit edge yet) stays in the FIFO: nothing is lost. `CTL` stop or restart drops a partial unit and does not write it.

**RX unit done (also partial).** Slot 0 ← unit, uv ← 1, pv ← 1 if NB = 0. If pv was already 1, the new unit is dropped and L, Lnext ← 1. If NB = 1 and uv was 1, slot 0 is overwritten and L ← 1, but not when an `RCV` of this channel commits at the same edge: the `RCV` reads the old unit, the new unit lands with uv = 1 and L = 0 (no loss). When pv clears and a new unit completes at the same edge, the set wins.

**Unit layout.** Right-justified in [N-1:0]. MSB first: shift in at bit 0. LSB first: insert at bit N-1, lower bits shift down. Partial: MSB first holds bits [k-1:0]; LSB first holds [N-1:N-k].

**TX.** q = the current bit, IL between units. Clock modes (owner decision 2026-12-19): a load point (activation, the N-th MODE edge, or with `FB` the next opposite edge) only peeks the FIFO head: q = its bit 0, or IL if the FIFO is empty. It does not pop. The first MODE edge after the load point commits the unit: it pops the head, or, if the peek saw an empty FIFO, it sends an idle unit (N × IL) and sets UR. With N = 1 that edge is also the next load point. Period mode: a load point pops at once; an empty FIFO starts an idle unit, UR ← 1 if SE = 0. LSB first sends bit 0 first. MSB first sends bit N-1 first. "Bit 0 of a unit" in `FB` and `PD` means the first bit sent.

**Flush** (`CTL` Rs[3], commit edge C). The FIFO is empty from C. What follows from the peek rule above:
- A unit that is already committed (clock modes) or popped (period mode) goes out whole. This includes a unit whose commit edge is C.
- A unit that is peeked but not committed becomes an idle unit: the pad shows IL from C + 1, N × IL go out, and UR ← 1 at its commit edge.
- A `PUSH` after the flush does not fill that idle unit. It goes out whole as the next unit.
- Gate inactive: nothing is peeked, so the next `PUSH` is the first unit of the next frame and UR stays 0. With `PD` the pad shows the old head until C + 1 and IL from C + 2; a push at P puts its bit 0 on the pad at P + 2.

**Ownership.** A channel owns DPIN when TX && run && (act || PD), or during its response slot. Push-pull: pad = q, oe = 1. OD on uio: pad 0, oe = !q. RX channels drive only in a response slot.

**Response slot** (RS = 1, clock modes, phase 3). Phase 1: CFGB stores RS and RV, CTL writes RV, but the slot is not built. RB stays 0. After the N-th counted edge: the slot starts at the next edge of the other polarity; the counted edge inside the slot samples RB and is not a data bit; the next edge of the other polarity ends the slot. RX drives RV (OD) during the slot. TX releases during the slot. After RB = 1, TX stops launching until `CTL` start. Ignored in period mode.

**Period RX relock.** On each data edge D (s1(DPIN) ≠ dprev), the next sample is the one just before edge D + half; the samples after it come every B. half = B >> 1 (128 for B = 0). SE = 1: the first sample after the start edge is the start bit and is not stored. With no relocks this equals `SMP`. If a data edge comes in the clock of a due sample, the sample is taken (it reads the new level), then the schedule relocks. SE = 0: the schedule starts at activation A as if a data edge came at A. SE = 1: after the N-th data sample the channel waits for the next change to ~IL.

**TX details (phase 1).** An edge counted in the activation clock does not launch a bit: activation peeks bit 0. `FB`: after bit N-1, the N-th MODE edge does not launch (it is the sampling edge of the last bit); the next opposite edge is the load point. Types: D (FIFO not full) changes at the commit edge, not at the peek. E is true from the load point that peeks an empty FIFO (the last data unit is done). Period SE = 1 with an empty FIFO at the end of the stop bit: the channel is idle (q = IL) and a push starts a frame at once (no UR).

## 3. Shared RX store

**Macros.** Per bank: 2 × `RM_IHPSG13_1P_256x16_c2_bm_bist` (data [31:0]) + 1 × `RM_IHPSG13_1P_256x8_c3_bm_bist` (meta). Phase 1 instances: `chstore.lo`, `chstore.hi`, `chstore.meta` (src/chstore.sv). The RTL supports NBANK = 1 only (a simulation check stops on other values). These two macro types already pass this flow. `NBANK` is an RTL parameter, start 1. Owner decision: SRAM size is not limited; raise NBANK (or move to a larger macro once its sg13cmos5l LEF is confirmed) after the first GDS build. One port, 1-clock read like `rxmem`. The old `rxmem` stays.

**Address.** `{c, ptr}`: 256·NBANK/NCH entries per channel (32 at NBANK = 1, NCH = 8).

**Meta per entry.** [4:0] bits-1, [5] P, [6] L (this channel lost ≥ 1 unit before this entry), [7] 0.

**Port priority each clock.** Host-link read > ch0 write > ch1 > ... > ch7. A channel waits in pv. A full queue drops the unit and sets L and Lnext; the next accepted entry carries meta L = 1.

**Loss bound.** No loss if every RX channel's unit time ≥ NCH + 1 = 9 clocks and its queue is not full.

## 4. ISA

**`1111` CH.** `[11:9] a`, `[8:6] b`, `[5:3] c`, `[2:0] fn`. Non-timed (LDI path). WAIT stalls.

| fn | Asm | [11:9] | [8:6] | [5:3] | Effect |
|---|---|---|---|---|---|
| 000 | `CFGA Rp,Rs,Rd` | Rp | Rs | Rd | Rp[3:0] DPIN, Rp[7:4] CPIN. Rs[3:0] GPIN, Rs[4] GE, Rs[7:5] c. Rd = B. Channel c stops. FIFO, queue pointers, pv, uv, k and flags clear. |
| 001 | `CFGB Rp,Rs,Rd` | Rp | Rs | Rd | Rp[4:0] N-1, Rp[5] MSB, Rp[7:6] MODE. Rs[0] DIR, Rs[1] GPOL, Rs[2] SE, Rs[3] IL, Rs[4] OD, Rs[7:5] c. Rd[0] NB, Rd[1] PD, Rd[2] RS, Rd[3] RV, Rd[4] FB, Rd[7:5] = 0. Same clear as CFGA. |
| 010 | `PUSH c,Rs,b,l` | c | Rs | [5:4] b, [3] l | Byte b of the shared staging register ← Rs. l = 1: push staging as one entry into channel c's FIFO, then clear staging. FIFO full: dropped, L ← 1. RX channel: ignored. Rs forwards like CAP. |
| 011 | `CTL Rp,Rs` | Rp | Rs | 000 | Rp = channel mask. Rs[0] start (start on a running channel = restart), [1] stop (stop wins), [2] clear uv, L, UR, RB, [3] flush the TX FIFO, [4] RV ← Rs[5], [7:6] = 0. All channels in the mask act in one clock. |
| 100 | `WAIT Rp,Rs,Rd` | Rp | Rs | Rd | Wait until any channel in Rp meets type Rd[2:0], or any channel in Rs meets type Rd[5:3], or the timeout ends. Rd[7:6] timeout: 00 none, 01 256, 10 4,096, 11 65,536 clocks. |
| 101 | `RCV Rn,c,b` | Rn | c | [5:4] b, [3] 0 | Rn ← byte b of slot 0. uv ← 0. Writes the RF on the 1W port. |
| 110 | `HLNK Rp,Rs,Rd` | Rp | Rs | Rd | Host link. Mask = {Rs uio, Rp uo}. Rd[7:4] strobe pin (0..15). Rd[3] enable. Rd[2:0] toggle uio index. |
| 111 | reserved | | | | No-op |

**WAIT types (levels, from flops).**

| Type | Meaning |
|---|---|
| 000 D | RX: uv. TX: FIFO not full. |
| 001 E | RX: k = 0 and pv = 0. TX: FIFO empty and no data unit shifting. |
| 010 A | act |
| 011 I | !act |
| 100 F | RX: queue not empty. TX: FIFO not empty. |
| 101 RB | RB = 1 |
| 110, 111 | never true |

Masks and types latch at commit. A condition already true at commit: no stall. WTO ← 1 when the timeout ends the wait, WTO ← 0 when a condition ends it (also when it is true at commit).

**JC = `JL` with bit 8 = 1.** `0110 | Rp | 1 | target`. Rp[7:5] = c, Rp[4:0] = index. 0..22 = slot-0 bits 0..22. 23 D, 24 E, 25 A, 26 F, 27 RB, 28 L, 29 UR, 30 WTO (global), 31 constant 0 (always jumps). Jumps if the bit is 0.

**JC timing: Plan B (owner decision).** The tested bit is registered. JC costs 1 clock more than JL and is not prefetched at hold == 2. `JL` does not change.

**JC visibility rule (phase 1, `test_jc_visibility`; approved 2026-12-19).** A JC commits at edge Y (the end of its decode clock, the same edge at which a JL would commit). In that clock the bit is selected from the status flops as they are after edge Y-1, and is registered at Y. An op or channel event that changes a status flop at edge X is visible to the JC if and only if X ≤ Y-1. So an op that commits just before the JC (at Y-1, for example `RCV` or `CTL`) is visible, and a unit done at X = Y is not. In the clock after Y the JC issues its target (bit 0) or the next address (bit 1). Cost (`test_jc_cost`): in a stream the next op commits at Y + 2 (JL: Y + 1) and the stream continues; not streaming, at Y + 3 (JL: Y + 2).

**Rs forwarding.** All CH ops read Rs at [8:6] with the same forwarding as `CAP` (`IN` sample in the same clock, a deferred `IN` write, an `OUTM` refill). This includes the Rs mask of `WAIT`. Rp and Rd are not forwarded (same as other ops).

**Registers in flight.** No op uses a stale register. If Rp, Rd or a pointer is the target of an `IN` or an `OUTM` refill that has not landed, the op waits in hardware and then uses the new value ([isa.md](isa.md), Register file, Interlock; owner decision 2026-12-20). A forwarded Rs does not wait.

**Fetch.** CH ops keep the stream and hide like CAP. WAIT uses the INW stall: it buffers the next word, wakes with hold_n ← 1, and stops the stream.

**Full channel config.** CFGA + CFGB + at most 6 LDI. One CTL starts any set of channels in the same clock.

## 5. Timing (cycle exact)

**Convention** (isa.md SMP): an input change at e0 + 1 ns is in s1 from edge S = e0 + 2. A pad flop that changes at edge P is on the pin at P + t_out.

**Clock-mode edge.** Counted in (S, S+1) when s1(CPIN) ≠ cprev and act = 1 in the same sample. RX samples s1(DPIN) in that cycle. Unit done at X = S + 1. TX: q at S + 1, pad at S + 2. Pin change = 3 to 4 clocks after the pin edge, plus t_in + t_out. Seen width ≥ 1 clock is guaranteed for real high/low ≥ 2 clocks.

**Activation A.** CTL start: A = commit edge. Gate: A = S of the gate edge. TX bit 0 (the peek): q at A + 1, pad at A + 2. The first MODE edge commits the unit at its S + 1 (pop, or UR for an idle unit). PD: the pad follows the FIFO head (push at P: pad at P + 2).

**Period TX.** SE = 0: bit j on the pad from A+2+B·j to A+2+B·(j+1). SE = 1: start, N bits, stop, each B. A push into idle at P puts the start bit on the pad at P + 2.

**Queue write.** pv at X. Written at X + 1 + j, j = higher-priority users in that clock (j ≤ 8).

**WAIT.** Condition true from edge X: a buffered non-timed op commits at X + 2; a buffered timed op moves its pad at X + 3; a timeout counts from the WAIT commit. Phase 1 detail: a timeout T ends the wait as a condition true at X = C + T (C = the WAIT commit edge). The woken op commits at hold == 1 and does not issue its successor (the INW wake path), so the op after it commits at X + 5; then one op per 2 clocks (approved 2026-12-19).

**SPI target full-duplex ceiling.** P ≥ 4T + t_in + t_out + t_su. High ≥ 2T, low ≥ 2T. P = 6T (10 MHz) is the supported rate. P = 5T (12 MHz) works only when SCK is not late against the other pins. P = 4T will not work. Controller hold on MISO ≥ 3T.

**SPI controller ceiling.** B ≥ 3 (SCK period 6T, 10 MHz). MOSI setup = (2B - 4)·T - t_out. MISO is sampled 1 to 2 clocks after the SCK pin edge.

**Host link.** Toggle seen at S (2-flop uio sync plus one flop): a toggle driven at e0 + 1 ns gives S = e0 + 3. Command byte ← `byte_s2` at S + 1.
- **Rule (host):** ui_in valid before the toggle and stable until the next toggle; pin skew < 1 clock.
- First chunk of a reply (READ, CHSTAT, STATUS): data pads at S + 4, strobe pad at S + 5.
- Each later chunk: the host toggles again during the reply; the ui_in byte is ignored. Data at S + 2, strobe at S + 3. The host latches data on or after the strobe change.
- READ of an empty queue waits for an entry: first chunk at W + 4 / W + 5 (W = write edge). A new toggle cancels the wait and is a command.
- Phase 1 detail (approved 2026-12-19): READ pops the entry at its SRAM read edge (S + 2, or W + 2); the reply comes from a register. A toggle that comes before the strobe of the current chunk is kept and served after it.
- WRITE: the next ceil(N/8) toggles carry data bytes, low byte first. After the last at S, the FIFO entry is there at S + 2. Same clock as a core PUSH to the same channel: core first, host one clock later.
- `HLNK` commit at C: pads change at C + 1, then 4 clocks with no toggle detect.

## 6. Host link

**Command byte.** [7:6] op, [5:0] channel (≤ 63; with NCH = 8, [5:3] = 0). Phase 1: a command with [5:3] ≠ 0 is ignored (no reply).

| op | Command | Reply |
|---|---|---|
| 00 | READ c | ceil(N/8) bytes of the head entry, low byte first, then pop |
| 01 | WRITE c | none. The next ceil(N/8) toggles carry data bytes, low first, into c's FIFO. Full: dropped, L ← 1. |
| 10 | STATUS | ceil(NCH/8) bytes. Bit c = RX queue not empty / TX FIFO not full. |
| 11 | CHSTAT c | 1 byte. RX: [7] meta L of the head entry (at least one unit was lost just before this entry), [6] P of head, [5] head valid, [4:0] head bits-1; [6] and [4:0] are 0 if the queue is empty. Queue empty ([5] = 0): [7] = 1 if at least one unit was lost after the last entry that the host could read (owner decision 2026-12-20). It stays 1 until the next entry is the head, and that entry carries meta L = 1: there is no clock in which CHSTAT shows no loss in between. CFGA/CFGB clear it; `CTL` does not. An RX CHSTAT clears nothing (owner decision 2026-12-19). The channel L flag is a different flag: JC index 28 shows it (also for NB = 1), `CTL` clear and CFGA/CFGB clear it. TX: [7] L, [6] UR, [5] not full, [2:0] count; a TX CHSTAT clears L and UR. |

Each reply byte goes out in 8/n chunks over the mask pins, chunk 0 = low bits. n = 1, 2, 4 or 8.

**Link valid.** Enable = 1, n ∈ {1,2,4,8}, the strobe pin is not in the mask, the toggle pad is neither in the mask nor the strobe pin. Else the link is off.

## 7. Pins

**Pad priority (no checks):** old HCFG overlay > link > ch0 > ... > ch7 > core. Selects and values come from flops. Core writes to an owned pad update the core state and show again on release.

| Role | Pins | Rule |
|---|---|---|
| RX DPIN, CPIN, GPIN | ui_in or uio | No ui_in while the link is on |
| TX DPIN push-pull | uo or uio | |
| TX DPIN open drain, response slot | uio | uo cannot be open drain |
| Controller SCK (loopback) | uio | |
| Link data mask, strobe | uo or uio | Host does not drive them |
| Link toggle | uio input | uio0/uio1 are fine after start |
| Link byte | ui_in[7:0] | |

Channels are cleared while !running. They own nothing during the load.

## 8. Examples

Phase 1 delivers assembled and simulated versions of:
1. SPI target, mode 0, full duplex, host READ/WRITE (CS uio2, SCK uio3, MOSI uio4, MISO uio5).
2. SPI target with a core-made dmem-table reply in byte k+1 (`FB` = 1).
3. SPI controller, modes 0 to 3 (SCK as a period TX channel of 0x55/0xAA units, MOSI and MISO clocked from the SCK loopback, CS by `PSET`).
4. SPI target + UART RX/TX at once (UART on period channels with SE).

## 9. Phase 1 test plan (channels + SPI)

Each test checks exact edges, uses non-reset data, and states its failure reason.
- **Channel:** CFGA/CFGB fields and clear. Every MODE. N = 1, 7, 8, 9, 16, 31, 32. LSB/MSB first. Seen width 1 and 2 at every phase. Gate on/off, partial units, CTL stop drops a partial, edge in the gate-change clock. TX launch timing, PD, FB, underrun. Period lattice; one CTL starts three channels aligned. RX period B = 2, 3, 8, 255, 0; relock with a sender ±2% off. FIFO full drop, flush, core and host write in one clock.
- **Store:** 8 channels and a host read in one clock (writes X+1..X+9). Units shorter than 9 clocks: L. Queue full. RX CHSTAT shows the meta L of the head entry, and with an empty queue a loss after the last entry.
- **Ops:** WAIT every type, both masks, every timeout exact, WTO, wake latency, stream stop. JC all 32 indices, Plan B visibility rule, index 31. RCV and PUSH every byte index.
- **Link:** READ, WRITE, STATUS, CHSTAT for n = 1, 2, 4, 8 and N = 8, 9, 16, 32. Latencies. Empty READ waits; a new toggle cancels. Blank after HLNK. ui_in skew 0 and 1 clock pass.
- **Pads:** every priority pair on uo and uio. OD on uio. OD on uo is push-pull. Nothing driven before start.
- **SPI:** target modes 0 to 3, full duplex, ±1 clock skew per pin: 6T passes, 5T passes without skew and is only reported with skew (SCK 1 clock late fails), 4T expected failure (MISO one sample late). CS lead 5 passes, 3 fails (shared); PD passes. CS rise mid-byte gives a partial entry and releases MISO. Foreign CS traffic ignored. FB core reply in byte k+1 at SCK high ≥ 9. Controller modes 0 to 3: B = 3 passes, B = 2 expected setup failure. Two SPI targets and the host at once.
- **Regression:** every existing test and listing passes unchanged.

Phase 1 files: `src/chan.sv` (one channel), `src/chans.sv` (channels, queues, staging, host link, pad overlay), `src/chstore.sv`, `test/test_chan.py` (Channel, Store, Ops, Pads), `test/test_hlink.py` (Link), `test/test_spi_ch.py` (SPI and the section 8 listings `asm/examples/ch_spi_target.asm`, `ch_spi_fb_reply.asm`, `ch_spi_controller.asm`, `ch_spi_uart.asm`). Not built in phase 1: the response slot (RS, RV, RB; phase 3).

Phase 2: UART on channels. Phase 3: I2C (RS/RV, START/STOP detection, address ACK by JC, core stretch).
