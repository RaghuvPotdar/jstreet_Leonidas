# RXPHASE1: receive path and host link, design log

Checkpoint of 2026-12-20. This file records what was decided, why, what was tried first, the limits and the timing. It is the input for the next revision of [channels.md](channels.md). **It is design only. Sections 3 to 6 are not in channels.md and not in RTL.** Where this file and channels.md disagree, this file is newer.

Status words:
- **AGREED**: the owner decided or accepted it.
- **PROPOSED**: put to the owner, no objection, no explicit yes. Confirm in the spec review.
- **OPEN**: not decided.
- **BUILT**: in the working tree today.

Clock: 60 MHz, T = 16.67 ns. "Host" = RP2350 on the board. "Peripheral" = the device on the protocol pins.

## 1. Pick up from here

0. The current spec is [channels.md](channels.md) (RXPHASE1, 2026-12-20). Where this file and channels.md disagree, channels.md wins.
1. The owner says "start" when work may begin. Until then: design talk only, no edits to RTL, spec or tests. Do not keep asking for permission.
2. First step after "start": leonidas-architect rewrites channels.md from this file (all corner cases, section 7). The owner reads it before any RTL change.
3. Then leonidas-implementer builds: new host link, TX queue with stall, stop-on-loss, automatic restart, stop-bit check, and the round 3 items that still apply (section 9).
4. Then both reviewers, then a full rerun by the coordinator. Loop limit 4 rounds. Report open items; do not claim a pass.
5. Later, in order: UART on channels, I2C on channels, GDS build, then the faster MISO path (section 8).

This checkpoint is on branch `rxphase1`, first commit 078e6bb. No agent is running.

## 2. Goal and principles (AGREED)

- The chip runs many protocols at once. Channels do the bit work in hardware. The core does not poll and does not move received data.
- No op, field or name is specific to a protocol.
- The program says **what** to listen to, never **when**. Setup configures a channel and starts it; it then listens all the time. The programmer only has to know the order of operations, not arrival times.
- For each limit, state whose problem it is: chip, protocol, host or user. Trust the user on pin plans and protocol mixes.
- Hardware handles hazards. No "wait a few cycles" rules for the programmer.
- The peripheral cannot be paused. Do not design anything that depends on pausing it.
- Never hand over wrong data silently. Point to the loss.

## 3. Receive path

### 3.1 Flow

1. **Load (BUILT).** The host puts bytes on `ui_in[7:0]` and strobes `uio[1:0]`: 00 idle, 01 program byte, 11 data byte, 10 last program byte and start. It returns to 00 between bytes. The first byte of a word is bits [7:0]. Program: 256 x 16 (imem). Data: 256 x 8 (dmem). All data to transmit is loaded here (AGREED).
2. **Setup (BUILT).** The core runs `CFGA`, `CFGB`, `CTL start` per channel. One `CTL` can start several channels in the same clock.
3. **Listen (BUILT).** pin -> 2-flop sync -> shifter -> holding slot (1 per channel) -> RX store `chstore` -> host link. `chstore` is not `rxmem`; `rxmem` is the old `CAP`/`SMP` FIFO and channels do not use it.
4. **Send to host (AGREED, not built).** Section 4.

The core may be transmitting, stalled or halted during 3 and 4.

### 3.2 RX store (BUILT)

- 2 x 256x16 (data) + 1 x 256x8 (tag) SRAM, one port. Fixed partition: channel c owns entries 32c to 32c+31. One entry holds one unit of 1 to 32 bits.
- Port priority: host read > channel 0 > ... > channel 7. A finished unit waits in its slot.
- A busy or full channel cannot use or damage the space of another channel.

### 3.3 When the core does need a received byte

Example: an SPI reply that depends on the command byte. The program loops: `WAIT` on a mask of channels, find which one with `JC`, `RCV`, handle, repeat. `WAIT` ends on the event. Its timeout (none, 256, 4,096 or 65,536 clocks) is only a safety net that the programmer picks; the compiler does not compute a time. Example: a UART byte at 1 Mbaud is 600 clocks, so 4,096 is sensible. With "none" the core waits forever if nothing comes (user).

## 4. Host link (AGREED unless marked)

The chip pushes. The host never asks. This replaces the host commands READ, WRITE, STATUS and CHSTAT, and with them the CHSTAT loss-bit rules.

### 4.1 Pins

| Pin | Direction | Use |
|---|---|---|
| `uo[3:0]` | chip -> host | message, 4 bits per transfer |
| `uio[7]` | chip -> host | toggles with every transfer (both directions of change count). The first toggle after silence = a new message. |
| `uio[6]` | host -> chip | low = ready, send. Rise after the last transfer = received (ACK). High = busy. |
| `uio[1:0]` | host -> chip | load strobes. Reserved, also after the load. |
| `ui_in[7:0]` | host -> chip | load bytes. Free after start (usable as channel inputs; core ops cannot read `ui_in`). |
| `uo[7:4]` | chip -> outside | free for TX |

Link pins are dedicated. They cannot be shared with protocol pins.

### 4.2 Message

| Transfer | Bit 3 | Bit 2 | Bits 1:0 |
|---|---|---|---|
| 1 | loss | channel[2] | channel[1:0] |
| 2 | sequence | 0 (spare) | count[5:4] |
| 3 | count[3] | count[2] | count[1:0] |
| 4 ... 3 + 2 x count | data | | |

- **count** = number of good bytes in this message, 0 to 32. Not the length of one unit.
- **loss = 1**: data was lost right after the good bytes of this message. If byte 13 is lost and nothing was sent before: loss = 1, count = 12, 12 bytes. The host sees 12 good bytes, so byte 13 is the bad one. If some good bytes went out in earlier messages, count covers only the rest; the host adds them up.
- loss = 1 with count = 0 is legal: all good bytes were already sent.
- Bytes: low 4 bits first, low byte of a unit first (PROPOSED, same order as the built link). A unit uses ceil(N/8) bytes. The host knows N for each channel because it wrote the program.
- A message holds whole units only (PROPOSED). With 3-byte units the maximum is 30 bytes.
- The amount and the loss bit are fixed when the message starts. Later data or loss goes in a later message.

Example: UART byte 0x41 on channel 1, sequence 0: `0001`, `0000`, `0001`, `0001`, `0100`.

### 4.3 Rate

- One transfer every 4 clocks (66.7 ns). The rate is a program setting. State it in the spec (AGREED).
- Why not 1 clock: an RP2350 at 150 MHz has 2.5 of its own cycles per 60 MHz clock. At 4 clocks it has 10.
- Message length = (3 + 2 x count) x 4 clocks, without the ACK:

| count | Transfers | Clocks | Time | Payload rate without ACK |
|---|---|---|---|---|
| 0 | 3 | 12 | 0.2 µs | 0 |
| 1 | 5 | 20 | 0.33 µs | 3.0 MB/s |
| 12 | 27 | 108 | 1.8 µs | 6.7 MB/s |
| 32 | 67 | 268 | 4.47 µs | 7.2 MB/s |

The ACK handshake adds time to each message: 2 sync flops on the rise, at least 4 clocks high, 2 sync flops on the fall, plus the host's reaction. Not measured. If the sum is 20 clocks, single-byte messages carry 1.5 MB/s. Need for comparison: SPI at 10 MHz = 1.25 MB/s, one byte per 48 clocks. The link corrects itself: if it falls behind, more bytes wait and the next messages are longer and more efficient.

### 4.4 ACK, busy and resend

| `uio[6]` | Meaning |
|---|---|
| Rises after the last transfer, then falls | Received. Continue with the next message. |
| Rises after the last transfer, stays high | Received, and the host is busy. Wait without limit. No resend attempt is used. |
| High before a message | Busy. Do not start. Wait without limit. No attempt is used. |
| Rises in the middle of a message | Not an ACK. The chip finishes the message and sends it again when the pin is low. |
| Does not rise within the ACK wait | Send the same message again, same sequence bit, same content. |

- The high pulse must be at least 4 clocks (67 ns).
- ACK wait: default 256 clocks (4.27 µs), counted from the last transfer (PROPOSED reference point). It is a setting of the **chip program**, because the chip does this waiting.
- At most 3 sends of one message. Then the chip stops sending, **keeps the data**, and tries again after `uio[6]` has gone high and low again. That high is a sign of life, not an ACK; the message goes out again and the sequence bit removes a copy.
- Store space is freed only on ACK. Data that is not acknowledged is never overwritten.

### 4.5 Sequence bit

It flips for each new message and stays the same on a resend. One bit for the whole link, because only one message is in flight (PROPOSED: not per channel). Same bit twice = a copy: the host ACKs it and throws it away. Needed because a late ACK causes a resend of data that the host already has. After a chip reset the first message has sequence 0 (PROPOSED). A host that restarts alone has no history and accepts the first message (a copy is then possible: host).

### 4.6 Position and recovery (host side)

- The host counts transfers: 1 header, 2 for the count, 2 x count data. Then the position returns to 1 by itself.
- Silence limit: no toggle for about 64 clocks inside a message (a missed toggle or a host restart). The host drops the incomplete message, returns to position 1 and does not ACK. The chip then resends. This is a `#define` in the **host firmware**.
- **Rule: ACK wait > silence limit.** Otherwise a resend starts while the host still thinks it is inside the old message.

### 4.7 Order of channels

After the ACK: the next channel with data (or with a loss to report), in number order, 0 after 7. One message, at most 32 bytes, per turn. A message is never interrupted. No channel starves.

### 4.8 Host firmware idea (not written, not tested)

PIO waits for a change of `uio[7]`, reads 4 pins, counts transfers and drives the ACK. DMA copies to memory. C code parses the messages later. The ACK should come from PIO (expected well under 1 µs); an interrupt in C can take several µs, and all other channels wait for it.

## 5. Loss (AGREED)

Causes:
1. The store part of the channel is full when a unit finishes.
2. The unit is cut off: the gate (CS) goes inactive with 0 < k < N bits in the shifter, or with a unit waiting for its stop sample (SE = 1). k = 0 is a normal end, not a loss.
3. Bad stop bit on a channel with start bits (PROPOSED). Today the hardware never checks the stop bit, so a broken UART byte is delivered as good.
4. The slot still waits for the store when the next unit finishes. Cannot happen if each unit takes at least 9 clocks (section 8).

On a loss:
1. The bad or incomplete unit is thrown away. Partial units are never sent.
2. That channel stops listening. Later bits are ignored. Other channels carry on.
3. The good units already stored are kept and sent. The last message of them has loss = 1.
4. After the host ACKs that message, the **hardware** restarts the channel at a clean point (PROPOSED; the owner rejected a restart by the program):

| Channel | Listens again |
|---|---|
| Gated (SPI with CS) | at the next change of the gate from inactive to active |
| Start bit (UART) | at the next start bit after the line was at idle level for one full unit time |
| Clocked without a gate | OPEN: there is no clean point. The program should use a gate. |

Synchronisation and loss are different things. Every gate activation restarts at bit 0 and every start bit restarts the unit, so one bad unit cannot shift the units after it. Synchronisation cannot bring back bits that did not arrive.

**Store full, host busy, peripheral still sending** (SPI, 8-bit units): units 1 to 32 fill the part; unit 33 is dropped and the channel stops; units 34 and later are ignored; when the host is ready it gets loss = 1, count = 32 and the 32 good bytes; after the ACK the channel listens again at the next CS.

Time to fill 32 entries:

| | 8-bit units | 32-bit units |
|---|---|---|
| SPI, 10 MHz | 25.6 µs | 102 µs |
| UART, 1 Mbaud | 320 µs | not usable: each UART byte has its own start bit |

Advice for the spec: fast SPI should use 32-bit units.

## 6. Transmit queue (AGREED)

- Longer queue **and** `PUSH` stalls the core while the queue of that channel is full. Today (BUILT): 4 entries, and a `PUSH` to a full queue is dropped and sets the L flag.
- Depth 32 entries per channel, with its own memory, so TX and RX do not compete for a port (depth PROPOSED; the owner said it will fit).
- Example: "HELLO!" over UART at 1 Mbaud (10 µs per byte). Today H is being sent, E L L O fill the queue and ! is dropped. With the stall the core waits and all 6 bytes go out.
- Limit (user): if the queue never drains (channel stopped, or an SPI controller that stops clocking), the core stays in `PUSH` forever. A program that needs an escape uses `WAIT` type D with a timeout first.
- Implementation note: the SPI launch timing needs the head entry in flops. Keep a small flop stage in front of the memory.

## 7. Corner cases that the spec must cover

1. `uio[6]` high before, in the middle of, and after a message; a pulse shorter than 4 clocks; `uio[6]` at reset. The host must drive it before start; an undriven pin is undefined.
2. ACK in the same clock as the end of the ACK wait.
3. Late ACK while the resend is already running: it is a rise in the middle of a message, so not an ACK. The host sees the same sequence bit and drops the copy.
4. Third send without ACK; then `uio[6]` moves.
5. Loss while a message of the same channel is being sent; loss with count = 0; loss on several channels at once.
6. New units that arrive while their channel is being sent; the store becoming full in the clock of the ACK.
7. Unit sizes that are not a multiple of 4 or 8 bits (for example 12 bits = 2 bytes, upper bits 0), and 3-byte units at the 32-byte limit.
8. A gate that goes inactive in the same clock as the last bit; a gate glitch; a gate that is still active when the ACK of the loss arrives (wait for the next activation).
9. UART restart on a line without gaps: the channel stays stopped (section 10). A line held at the start level (break). A start bit shorter than half a bit: today it is accepted as a start (OPEN: check it in its middle and ignore a false start).
10. `CFGA`, `CFGB` or `CTL` on a channel whose message is being sent or waits for an ACK (OPEN). Today `CFGA`/`CFGB` stop the channel and clear its queue, and `CTL` start restarts a running channel and drops the bits of the current unit.
11. Channels with NB = 1 (core only, not sent to the host): stop on loss or overwrite (OPEN). Today: overwrite and set L.
12. Order of header, count and data pads relative to the `uio[7]` toggle: setup and hold time for the host (OPEN: give exact clocks).
13. Program setting fields: rate, ACK wait, link pins (OPEN: new `HLNK` encoding). The built `HLNK` uses a pin mask, a strobe pin and a toggle pin.
14. Old `HCFG` path and the new link enabled together: not allowed (program rule).

## 8. Timing and limits of the channels (BUILT, from channels.md)

An input change just after clock edge e0 is seen at S = e0 + 2.

| What | Timing |
|---|---|
| RX unit done | X = S + 1 of its last sampling edge |
| Store write | X + 1 + j, j = higher-priority users of the port in that clock (j ≤ 8) |
| `WAIT` wake on an event at X | buffered non-timed op commits at X + 2; timed op moves its pad at X + 3; the op after the woken one at X + 5. Condition true at the first check (clock after the commit C): next op at C + 2, the op after at C + 4; `WAIT` hidden in a `PSET` hold: C + 2 and C + 4 (Rd 4), C + 4 and C + 6 (Rd 5), C + 2 and C + 5 (Rd 6 to 9) |
| CH stage | a CH op that commits at C acts on the channels at Q = C + 1; `RCV` takes 2 clocks (Rn written at Q) |
| TX after a clock edge | q at S + 1, pad at S + 2: 3 to 4 clocks after the pin edge |
| `JC` | 1 clock more than `JL`. Sees events at X ≤ Y, Y = its commit edge (reads the channel bit in its second clock) |
| No slot loss | each RX unit takes at least 9 clocks (8 channels + 1 host read) |
| UART sampling | B clocks per bit, samples mid-bit, relocks on every data edge. Last data bit is sampled 8.5 bit times after the start edge |
| UART clock error | \|Δf/f\| x M x B + 1 < B/2, M = bits since the last edge. About ±3.9% at B = 8 |
| UART lowest rate | B ≤ 256: 234 kbaud |
| SPI target, full duplex | 10 MHz (6T) is the promise. 12 MHz (5T) passed the bench only when SCK was not late. 15 MHz (4T) fails |
| SPI target, shared MISO | CS low at least about 5 clocks before the first sampling edge |
| SPI target, reply from the core in the next byte (`FB`) | SCK high of the last bit ≥ 10 clocks, SCK low ≥ 5 clocks: about 4 MHz |
| SPI controller | B ≥ 3: 10 MHz. SCK must be on a uio pin |

The 12 MHz point is not a proven ceiling. After the GDS build shows the timing room, try to remove one output flop (2 to 3 clocks instead of 3 to 4).

Register hazards after `IN`/`OUTM` (AGREED): the hardware inserts a bubble. An op never reads a stale register, and an op without a hazard costs 0 extra. Cost table: [isa.md](isa.md), Interlock (round 3, not reviewed).

Other channel decisions that stay valid (AGREED): 8 channels; units of 1 to 32 bits; MSB or LSB first; modes period, rise, fall, either edge; a TX load point only peeks and the entry is popped (or UR set) at the first launching edge; `FB` and `PD` as in channels.md; `SMP`, `LDH`, `ODO`, `HCFG`, `HRDY` stay for now and are compressed into `CH` later; opcode `1110` is free.

## 9. State of the working tree

Branch `rxphase1`, commit 078e6bb. `main` (f62fab3) does not have the channel work.

- **Round 2:** 125 of 125 cocotb tests and 41 of 41 assembler tests passed. Both reviewers still failed it.
- **Round 3:** stopped halfway by the coordinator. **Unreviewed, and not run by the coordinator.** Run everything before you trust it, and confirm that no mutation is left in the source.
- Changed since round 2: `chan.sv`, `chans.sv`, `datapath.sv`, `test/Makefile`, `chtb.py`, `test_chan.py`, `test_spi_ch.py`, `ch_spi_fb_reply.asm`, `ch_spi_target.asm`, `channels.md`, `isa.md`.

Round 3 items that still apply: flush of a peeked TX unit (a mixed unit 0x80 + 0x01 -> 0x81 was sent); `WAIT` timeout flag clearing and the latched Rs mask; register interlock tests; CFG clearing read pointer, pv and UR; controller B = 2 exact failure; core write to an owned pad shows on release; CS skew of -1; late push with `FB` and mode 1; one pads-only test for `GATES=yes`; Makefile line endings; a failing (mutation) run as proof for each fix.

Items that the new design removes: partial entries in the store, the CHSTAT loss bit, READ/WRITE/STATUS, and most of `test_hlink.py`.

Never run: `GATES=yes`, yosys, GDS, static timing, macro fit. Macro positions in `src/config.json` are guesses.

SHA-1 (first 12) at this checkpoint:

| File | SHA-1 |
|---|---|
| `src/chan.sv` | `46c43d38944c` |
| `src/chans.sv` | `fdb9e1df10fd` |
| `src/chstore.sv` | `27e7b887ced9` |
| `src/datapath.sv` | `7d9fb4f7daf7` |
| `src/leonidas.sv` | `78d6e4ea1f71` |
| `src/config.json` | `6a475b8bd3b3` |
| `info.yaml` | `92c98cb42e2d` |
| `asm/assemble.py` | `027cc7d3ca1d` |
| `asm/test_assemble.py` | `1d25123c2302` |
| `asm/examples/ch_spi_controller.asm` | `6e34e6b5d470` |
| `asm/examples/ch_spi_fb_reply.asm` | `3ea03c91ebe0` |
| `asm/examples/ch_spi_target.asm` | `bf17e9b607dc` |
| `asm/examples/ch_spi_uart.asm` | `2b0ae17bc6f2` |
| `test/Makefile` | `239afd0f49e0` |
| `test/chtb.py` | `9afaaf4e1375` |
| `test/test_chan.py` | `f7ff2f1165aa` |
| `test/test_hlink.py` | `a32664606175` |
| `test/test_spi_ch.py` | `2c23d85fdaeb` |
| `docs/channels.md` | `cd2b410f1adb` |
| `docs/isa.md` | `30149cfd69de` |

Commands (Windows host, WSL):

```
wsl bash -lc 'source /mnt/c/Desktop/jstreet_Leonidas/.venv/bin/activate && cd /mnt/c/Desktop/jstreet_Leonidas/test && make -B'
wsl bash -lc 'source /mnt/c/Desktop/jstreet_Leonidas/.venv/bin/activate && cd /mnt/c/Desktop/jstreet_Leonidas && python -m pytest asm/test_assemble.py -q'
```

## 10. Limits to state in the spec

| Limit | Why | Whose |
|---|---|---|
| The host cannot give the chip new data or commands while it runs | The link is one way; `uio[6]` carries only ready/ACK. New data needs a reset and a reload. | chip |
| The host cannot ask the peripheral for byte 13 again through the chip | Same reason. The peripheral must also support a resend: a flash can be read again from an address, a plain UART sender cannot. | chip / protocol |
| Data is lost if the host stays busy longer than the fill time (section 5) | Finite store, and the peripheral cannot be paused. The loss is reported. | host |
| A host that shows ready but never ACKs blocks all channels | 3 x (268 + 256) = 1,572 clocks = 26 µs for a full message, about the fill time of SPI at 10 MHz with 8-bit units. | host |
| A UART line with no gap of one unit time never restarts after a loss | From the middle of a stream without gaps, a start bit cannot be told from a data bit. | protocol |
| A flipped bit between chip and host is not detected | No checksum. The wires are short. | chip, accepted |
| The number of lost units is not reported | Only the position of the first lost one is. | chip |
| At most 8 channels | 3-bit channel field in the header and in the ops. | chip |
| `uo` pins cannot be open drain, released or read back | Tiny Tapeout pads. So I2C, shared MISO and the SCK of our controller need `uio`. | user (pin plan) |
| Some protocol mixes do not fit the pins | 8 `uio`, of which 4 are used by link and load. | user |

## 11. OPEN: duties toward the peripheral

Not designed in this checkpoint. Do not lose these.

1. **Protocol ACKs.** Some protocols require an answer from the receiver on the bus itself. This is separate from the host ACK on `uio[6]`.
   - I2C: pull SDA low in the 9th bit. A response slot is specified (`RS`, `RV`, `RB` in channels.md section 2): the channel drives a preset bit after N bits. Registers exist, the slot is **not built** (phase 3). For the address byte the core decides ACK or NACK.
   - USB: handshake packet within a short deadline. CAN: ACK slot. Both deferred.
   - SPI and plain UART have no ACK.
   - To decide: what a channel answers when its store is full or it stopped after a loss. Natural choice for I2C: NACK, so that the sender knows. I2C can also hold SCL low; the core does that, not the channel (phase 3).
2. **CRC, bit stuffing, NRZI.** Agreed to come after SPI. Not designed. To decide: in the channel, beside it, or in the core; and whether a CRC error counts as a loss.
3. UART parity: not designed.

## 12. How the design got here

| Stage | Design | Problem | Change |
|---|---|---|---|
| 1 | Polling SPI: the core waits on each SCK edge, SPI-like ops | The core is busy for the whole transfer. At 1 MHz that is 60 clocks per bit. Ops named after one protocol. | Generic channels in hardware |
| 2 | One shared RX buffer with a channel tag, 4 channels | One slow reader blocks all; partition unclear | 8 channels, a fixed part of the store for each |
| 3 | TX popped its entry at the load point | A reply was lost when the frame ended before it was sent | Peek at the load point, pop at the first launching edge |
| 4 | Host pulls: READ, WRITE, STATUS, CHSTAT on `ui_in` with a toggle | The host must keep asking. `ui_in` is blocked. A loss after the last entry was invisible. | First a patch (CHSTAT bit 7 with an empty queue), then the push link |
| 5 | Push link, header in 4 bits, ACK per 4 bits | Channel, loss and amount do not fit in 4 bits. An ACK per 4 bits is slow. | Two header transfers |
| 6 | Header per stored unit with a partial flag and a bit count | Half of the link was header for 8-bit units. Partial units are not useful to the host. | Count = good bytes in the message. Incomplete unit = loss |
| 7 | 4-bit counts in a chain, `0000` = end | Needs another count every 15 bytes; 16 cannot be coded. On a failure it is not clear what to resend. | One count at the front, in one byte with the sequence bit |
| 8 | Count up to 255 | No ACK means up to 34 µs wasted per send, longer than the SPI fill time | Limit 32 bytes per message |
| 9 | Data pins only, the host counts clocks | It needs a start signal and must guess the pad delay, which is unknown before silicon | `uio[7]` toggles with each transfer, at no extra pin |
| 10 | ACK as a short high pulse, busy also high | The chip cannot tell them apart | Level: rise = received, high = busy, low = ready |
| 11 | Resend after a timeout, at most 3 times | A late ACK stores data twice. Giving up loses data. | Sequence bit. Keep the data after 3 sends |
| 12 | On loss: keep receiving, mark the next entry | The host cannot tell where to continue | Stop, send the good bytes, mark the loss right after them |
| 13 | The program restarts the channel and checks "nearly full" | The program cannot know when data arrives, and the peripheral cannot be paused | Hardware restart at a clean point. "Nearly full" rejected |
| 14 | TX queue of 4, drops when full | Data disappears unless the program puts a `WAIT` before each `PUSH` | Longer queue and a stall |

### Trade-offs taken

- **Push instead of pull:** simpler host and free `ui_in`, but no live data from the host.
- **4 data pins instead of 8:** half the rate, but `uo[7:4]` stay free for protocols.
- **32 bytes per message:** header is 3 of 67 transfers (4.5%) at best; in return a lost message costs at most 4.5 µs and turns are short.
- **One message in flight:** simple resend and one sequence bit, but every channel waits for each ACK.
- **Fixed store partition:** no interference between channels, but unused parts are wasted.
- **Stop on loss:** exact position of the loss, but good data after it is ignored until the restart.
- **`JC` registered:** 1 clock slower, easier timing at 60 MHz.
- **More SRAM:** chosen over complexity. Area is accepted by the owner, fit is checked at the GDS build.
