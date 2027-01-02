# Channels

Generic I/O channels. A channel moves bits between a pin and a queue. The program sets the timing, the gate and the width. No op, field or name is specific to a protocol.

Status: approved spec for phase 1 (channels + SPI). It becomes silicon only after the phase 1 tests pass. [isa.md](isa.md) stays the reference for the existing ops. `HCFG`/`HRDY`, `SMP`, `CAP`, `LDH`, `ODO`, the old RX FIFO (`rxmem`) and the old command link (`HLNK`, READ/WRITE/STATUS/CHSTAT) are removed (U9): opcodes `1001`–`1101` and CH fn 110 are reserved no-ops.

RXPHASE1 (owner approved 2026-12-20) changes the receive path, the TX queue and the host link. This file is the current spec. The design log is [rxphase1.md](rxphase1.md). Each changed section starts with a status line that names its build unit (U1 to U10). U1 to U10 are built.

Owner decisions (2026-12-19 and 2026-12-20) are in this file. Points marked **rule** are program or host rules: hardware does not check them.

## 1. Limits and what will not work

Status: built, except the rows marked planned or deferred.

Whose problem: **chip** = this design. **protocol** = the bus standard. **host** = the external host. **user** = the program and the pin plan. **board** = the PCB (pull-ups, rise times, noise). **controller** = the external I2C controller.

| What | Why | Whose | Direction |
|---|---|---|---|
| Period RX below B = 6 or period TX below B = 1: program error. RX B = 1 receives nothing and sets no flag. RX B = 2 to 5 can read wrong bits from a sender 3% off. | RX samples half = B >> 1 clocks after the seen edge, with 2 clocks of input sync. At B = 1, half = 0 and the relock load wraps. Minimums measured with a sender 3% fast and 3% slow. | chip | Accept. Use B >= 6 for period RX. |
| Period B above 32,768 clocks (below 1,831 baud at 60 MHz). 1,200 baud cannot be set. | B = mantissa << E with E <= 7. | chip | Accept. |
| SPI target reply in byte k+1 that depends on byte k, with bit 0 launched after the sampling edge | Bit 0 of byte k+1 goes out on the edge where byte k completes. | chip | `FB` = 1 (CFGB Rd[4]): bit 0 of each unit launches on the opposite edge. Data-request latency rule below. |
| Core-made reply in byte k+1 (`FB`) | `RCV`, `LD`, `PUSH` must finish before the opposite edge of the last bit of byte k. | chip / user | **Rule:** SCK high (mode 0) of the last bit ≥ 10 clocks for a dmem-table reply (9 + 1 for the CH stage, section 4). A preloaded reply has no limit. A host-made reply: host latency, host problem. Later: a hardware table lookup. |
| `FB`: bit 0 of each later unit has only the half period after the opposite edge (found in phase 1) | Bit 0 launches on the opposite edge and reaches the pad 3 to 4 clocks after it, so it must be there before the next sampling edge. | chip | **Rule (approved 2026-12-19):** SCK low (mode 0) ≥ 4T + t_in + t_out + t_su: 5 clocks in the phase 1 bench model. Low 4 fails: the controller latches the last bit of byte k-1 as bit 0 of byte k. Accept, or slow the low phase. |
| SPI target full duplex above 10 MHz: not supported. 10 MHz (6T) is the supported rate. 12 MHz (5T) works only when SCK is not late against the other pins: in the phase 1 bench it passes without skew, and it fails in all four modes with SCK 1 clock late (MISO one sample late). Above 12 MHz: will not work. | MISO reaches the pad 3 to 4 clocks after the SCK pad edge, plus t_in + t_out (2-flop sync at 60 MHz). | chip | Accept. |
| SPI target, MISO shared, CS fall to first sampling edge < about 5 clocks: will not work | Bit 0 is not on the pad in time. | protocol / controller | Slow the controller CS setup. If MISO is not shared, use `PD`. |
| RX channel with NB = 1 (core only): the host is told nothing, also not about a loss | The channel has no messages. On a loss it sets L, throws the unit away and keeps listening; the program reads L with `JC` and clears it with `CTL`. | chip | The program handles it. A report from the program to the host waits for the host link work ([future.md](future.md)). |
| Gated RX channel that sends to the host: after a unit is cut by the gate, a frame that starts before the host has ACKed the loss message is missed whole, with no second loss message. A TX channel on the same gate still sends in that frame | The channel does not listen from the loss until the ACK (3.2, 3.4). The stored units go to the host first, then the loss mark; the channel is deaf from the sample edge S at which it sees the gate inactive until the edge K at which the chip takes in the host's ACK (section 5). The ACK comes at S + 6 + 2.5R at the earliest with nothing stored (section 5, Loss to ACK); stored bytes add 2R each per message; the rest is the host. | controller / host | Do not cut a unit. After a cut, leave time for the host before the next frame. |
| Gated TX channel: for 1 clock after the gate goes active the pin shows the idle level IL, then bit 0 | The pin is driven 2 to 3 clocks after the gate edge, bit 0 is on it 3 to 4 clocks after. | chip | None needed if the first sampling edge comes 5 clocks or more after the gate edge (row above). |
| TX channel with an empty queue when a unit is due (clock modes with CK = 0, and period mode with SE = 0; period mode with SE = 1 is idle with no UR, and CK = 1 holds the clock if it is low at the load point, section 2): the whole unit is at the idle level IL (all 0s or all 1s) and UR is set. No other fallback unit can be chosen | IL is 1 bit per channel (CFGB). | user | Queue every unit in time; then every bit is the program's. The first unit of a gated frame must be queued before the gate goes active: a unit pushed later goes out second. |
| SPI controller with B × 2^E < 3 (above 10 MHz): will not work | MOSI launches 4 clocks after the loopback edge. Setup is 0 at B × 2^E = 2. | chip | Later: a period-aligned MOSI. |
| SPI controller: a device whose MISO answer comes later than B × 2^E clocks after the SCK edge at our pin, pad delays included (3 clocks = 50 ns at 10 MHz): will not work | That is half an SCK period: MISO is sampled on the opposite edge. A later answer gives wrong bytes and no error. | protocol / user | Accepted (owner, 2026-12-30). Use a lower SCK speed. |
| SPI controller: CS timing | The chip does not know CS. The devices need it: see their data sheets (CS setup, CS hold, CS high time). | user | **Rule (owner, 2026-12-30):** the program keeps CS low at least LEAD clocks before the first SCK edge, at least LAG clocks and half an SCK period after the last one, and high at least GAP clocks between two frames. LEAD, LAG and GAP are numbers in the program. SCK changes its idle level only while every CS is high. |
| SPI controller, several devices: at most one CS low in a two-way transfer | The devices share MISO. | protocol | Accept. No daisy chain. |
| SPI controller, several devices: MOSI needs a `CTL` stop, then a `CTL` start after the new bytes are queued, in every frame | A channel can look at one CS only, so there is no gate. After the last bit the channel has already looked for the next unit (section 2, TX): without the start a zero byte goes out first. | program | Solved in `ch_spi_multi.asm`. |
| SPI controller, several devices: which device sent a byte | The link carries the channel, not the CS. | program | One RX channel per device, all on the MISO pin; only the one of the selected device runs. At most 6 devices by channels (8, less SCK and MOSI), 5 by pins with the host link on (CS on uo4 to uo7 and uio2). |
| SPI controller: a frame over 32 bytes | The queues are filled while they are stopped, and the RX store has 32 places. | chip / program | Send it in parts of up to 32 bytes: SCK pauses at its idle level with CS low. Wait before each part until the host has taken all bytes (`JC` index 26 = 0): no byte is lost with a slow host. The wait has no time limit: if the host stops, SPI stops, also with CS low. The whole frame list must fit in the 256-byte data memory. A device with a time limit for the pause: keep to 32 bytes. |
| SPI controller: the average speed is below the SCK speed | The bytes of a part are loaded into the queue before it is sent. In `ch_spi_multi.asm` 32 bytes take about 400 clocks to load and 1,536 clocks to send at 10 MHz: about 7.9 Mbit/s on average (measured, for information). | chip / program | Accepted (owner, 2026-12-30). The first part is loaded before CS goes low, so the device does not wait. In a frame over 32 bytes the later parts are loaded with CS low: SCK pauses for about 400 clocks (6.7 µs) after each 32 bytes. |
| SPI controller, broadcast (several CS low together): send only | The devices share MISO. Two that drive it fight. | board / user | **Rule:** only frames in which no device drives MISO. No MISO channel runs, nothing goes to the host, so a broadcast does not wait for the host: in the frame list of `ch_spi_multi.asm` its index is 0x10, a bit that always reads 0. Every selected CS is low at least LEAD clocks before the first SCK edge and stays low at least LAG clocks after the last one (owner, 2026-12-30). They need not change in the same clock: one `PSET` changes at most two. |
| SPI controller, several devices: one mode and one speed for all | The channels are set up once. | program | Set the channels up again between two frames, with every CS high. Wait first until the host has taken all bytes: CFGA and CFGB drop unsent units. Not in `ch_spi_multi.asm`. |
| SPI controller: a CS on a uio pin floats until the program drives it | uio pins are inputs from reset. | board | Use uo4 to uo7 (high from reset), or a pull-up. |
| Controller SCK on a uo pin: will not work | MOSI and MISO are clocked from the SCK loopback. uo pins cannot be read. | user | Put SCK on uio. |
| Open drain on a uo pin: will not work | uo cannot tri-state. `OD` on uo acts as push-pull. | user | Use uio. |
| RXPHASE1. RX units shorter than NCH + 2 = 10 clocks on all channels: loss | One store port. A link read can take 2 port clocks in any 9. Each channel holds 1 finished unit. | chip | The loss is reported (section 3). |
| RXPHASE1. A channel's store part is full: loss, and the channel stops until a restart point | Fixed part of 32 entries. The peripheral cannot be paused. | host | Send the ACK sooner. Fast SPI should use 16-bit units: at 10 MHz the part fills in 25.6 µs with 8-bit units, 51.2 µs with 16-bit units. |
| RXPHASE1. The number of lost units is not reported | Only the position of the first lost unit is. | chip | Accept. |
| RXPHASE1. The host cannot give the chip data or commands while it runs | The link is one way. uio[6] carries only ready and ACK. | chip | Reset and load again. |
| RXPHASE1. The host cannot get a lost unit again through the chip | Same reason. | chip / protocol | The peripheral must support a resend (for example a flash read from an address). |
| RXPHASE1. A host that shows ready but never ACKs blocks all channels | One message in flight. 3 sends of a 32-byte message take 3 × 525 = 1,575 clocks at R = 4, W = 256. Then the chip waits for the host (give-up, 6.4). | host | PIO ACK. |
| RXPHASE1. The host does not drive uio[6] from reset | A floating pin can read as ready, busy or ACK. | host | Drive uio[6] high (busy) from reset. |
| RXPHASE1. ACK wait W not above S_h + 2R | The resend can start before the host drops the partial message. | host | **Rule:** W > S_h + 2R (6.4). |
| RXPHASE1. At R = 4, setup and hold of each link transfer is 33 ns, minus skew | Setup = hold = R/2. | host | Use a larger R if the host cannot sample in 33 ns. |
| RXPHASE1. UART sender more than about 5% fast, frames back to back: the next start edge can come in the clock of the stop sample. That stop reads ~IL (bad stop). The next frame is lost too: its start edge is used up, so a later data edge to ~IL can start a wrong frame | The stop sample is half a bit into the stop bit; the drift over N + 1 bits eats that half. | protocol | Accept. Supported sender error is ±3%. |
| RXPHASE1. A UART line with no idle gap of (N+2) × B clocks never restarts after a loss | In a stream without gaps a start bit cannot be told from a data bit. | protocol | Accept. |
| RXPHASE1. An ungated clock-mode or SE = 0 channel has no clean restart point after a loss | Bit alignment is unknown after a loss. | user | Use a gate. Otherwise the channel waits for `CTL` start (3.4). |
| RXPHASE1. Reconfiguring an RX channel to TX or core-only drops unsent units without telling the host | The new config sends no messages. | user | Wait for the queue to empty first (`WAIT`), or accept. |
| RXPHASE1. A flipped bit between chip and host is not detected | No checksum. | chip | Accept. Wires are short. |
| RXPHASE1. `PUSH` to a TX queue that never drains stalls the core forever | The stall has no timeout. A stopped channel, or a controller that stops clocking, never pops. A wait for the port ends by itself. A wait for room ends only by a pop or a chip reset; a flush cannot, because no op commits while the `PUSH` waits. | user | Do a `WAIT` type D with a timeout first. |
| A `PUSH` with l = 1 can wait with room in the queue: 1 clock for each refill read of a TX channel granted ahead of it, 8 clocks at most when every TX unit takes ≥ 10 clocks; with shorter units longer, but the wait ends by itself | The TX store has one port and a refill read goes first (2.1). | chip | No `PUSH` right before a pin op that must be clock-exact. |
| RXPHASE1. TX underrun (idle unit, UR) | Queue head empty at the load point: the program is late, or the refill is late because a TX unit took < 10 clocks. | user | Push earlier. Keep each TX unit ≥ 10 clocks. |
| NCH > 8: will not work with this encoding | Channel fields are 3 bits. | chip | Revise the encoding. `CTL` Rs[7] is reserved for this. |
| Units are 1..16 bits (was 1..32, owner decision 2026-12-22) | The 32-bit unit paths did not route (Metal3 at 103%). | chip | Use two units for a 17..32-bit word. The program or the host joins them. |
| JC sees status one clock late | JC is registered (Plan B) for 60 MHz timing. | chip | Section 4 gives the exact visibility (approved 2026-12-19). |
| WAIT with timeout 00 never ends if nothing happens | That is its definition. | user | Use a timeout. |
| Period RX drift with no data edge | Relock happens only on data edges. | protocol / user | **Rule:** \|Δf/f\| · M · B + 1 < B/2, M = bits since the last edge. UART (M ≤ 10): about ±3.9% at B = 8. |
| A glitch on a clock pin | Each seen edge counts. No filter. I2C at 400 kHz expects inputs to ignore spikes up to 50 ns: not done. | user / board | Clean the clock. Not built (owner, 2026-12-28): the number comes from one protocol. |
| An edge in the same clock as the gate going inactive | Not counted (same s1 sample). | protocol | A compliant CS changes away from SCK edges. |
| Core-made reply: the first byte of a frame is the reply to the last byte of the frame before (`ch_spi_fb_reply.asm`) | The core also queues a reply to the last byte of a frame. No clock edge is left to send it, so it stays in the TX queue. | user | If this is not wanted: while CS is high, and after that last `PUSH`, flush the TX channel (`CTL` Rs[3]) and `PUSH` the first byte again. |
| Launch delay (LD) with B outside 2..P + 1, P = clocks between two MODE edges (MODE 11: half a clock period) | One counter holds one pending edge. B above P + 1: bits are lost. B = 1: no edge ever acts, only the first bit is on the pad. | user | **Rule:** 2 ≤ B ≤ P + 1, with the smallest P the chip sees. A clock with jitter can be seen 1 clock shorter than it is at the pin. |
| I2C controller on channels: SDA changes 333 ns after our SCL falls | ch1 uses the launch delay (LD, B = 17): 20 clocks after the SCL fall at the pin. I2C asks a device for 300 ns inside, to bridge the SCL fall time. | n/a | Solved by LD. Without LD it is 50 to 70 ns. |
| I2C controller on channels: 400 kHz mode runs below 400 kHz | SCL low must be ≥ 1.3 µs, and the high time counts from the high level at the pin. | user | Accept: 400 kHz is a maximum. Measured speeds: section 5. |
| I2C controller on channels: 3 channels per bus | Clock, data out, data in. | chip | Accept. 5 channels are left. |
| I2C controller on channels: sharing a bus with another controller will not work | Our controller programs do not do arbitration. They only check that both lines are high before START. | chip | Use the chip as the only controller on the bus. Out of scope (I10). |
| I2C controller on channels: a received unit is 9 bits, {byte, ACK} | The byte is split over `RCV` b = 0 and b = 1. With NB = 0 the host gets 2 bytes per unit. | chip | The core or the host shifts it by 1. |
| I2C controller on channels: SCL stuck low at STOP or at a repeated START: the listings wait forever | There the core polls SCL with `JL`. The `WAIT` timeout covers only the 9 pulses of a byte. | user | Add a poll counter if the bus can lock up there. |
| I2C controller on channels: SDA that gets stuck low during a transfer reads as an ACK. The written data is lost and the program does not see it | An ACK is SDA = 0; the 9th bit cannot tell a target from a stuck line. The listings check SDA and SCL only before each START. | protocol / user | **Rule:** before START, check that both lines read high; if not, do not start. Check the SDA level again after STOP, or read important data back. |
| I2C controller on channels: SDA can stay low after the `WAIT` timeout | The chip releases both lines, but a target that was sending a 0 bit waits for more SCL pulses and holds SDA. The next run of a listing then halts before START. | protocol / user | Bus recovery: up to 9 SCL pulses with SDA released, then STOP. The listings do not do this. |
| I2C controller on channels: a short SCL high pulse can come out at the `WAIT` timeout | The target lets go of SCL just before the program stops the channels (down to 2 clocks seen in simulation). The transfer is already given up. | user | Free the bus (up to 9 SCL pulses, then STOP) before the next START. |
| I2C controller on channels, B = 79: only 17 ns of SCL low margin | SCL low is 1,317 ns with an instant fall, the minimum is 1,300 ns. The SCL fall time makes the low time at the pin shorter. | board / user | **Rule:** add the SCL fall time to the low time: raise B by 1 for each 17 ns. |
| WL = 1 and a line that never goes high | The bit does not end. The channel waits forever. | user | `WAIT` type E with a timeout, then `CTL` stop. |
| Clock hold (CK): a device that ignores a held clock | The hold is an open-drain 0. A clock source that drives high or does not look at the line goes on. | protocol / controller | Do not use CK there. Bits are lost, and a push-pull clock is a short. |
| Clock hold: the program is stuck | The hold has no time limit in hardware. | user | **Rule:** put a timeout on every wait while a clock hold can start, and stop the channel when it ends. The host can stop or reset the chip at any time. |
| Clock hold: holds low only | See section 2, Clock hold. | chip | Deferred (owner, 2026-12-27). |
| Clock hold: set-up time and launch delay use one number B | The set-up time is B x 1, 2, 4 or 8, at most 32,767 clocks. | chip / user | Raise B, or let the core also hold the pin with `PSET` for as long as it wants. |
| I2C target on channels: a repeated START, and a START when the program is not ready, need a fast answer | After a STOP the program is ready: then the next START can be seen late, the address is ACKed anyway. It is not ready after power-on, after a NACK, after another device's address and after SCL pulses with no START, until the next STOP. After a STOP it needs its free time: up to 40 clocks late there is fine at 400 kHz. When not ready, and at every repeated START, it must start its channels in the SCL high time after the START: 36 clocks at 400 kHz. Up to 6 clocks late is fine. Later: the whole transfer is ACKed or refused. Later than about one SCL low time: the chip can pull SCL down just after its rise. 116 to 130 clocks late: the address can be read shifted by one bit, so the chip can answer another device's address. | chip / user | Accepted (owner, 2026-12-27). Give the core no other work between transfers at 400 kHz. At 100 kHz there is more time. The address ACK and a byte ACK can be late: the clock hold keeps SCL low. |
| I2C target on channels: at a repeated START, and at a START when the program is not ready, the core is held up after it started its channels in time | The program then checks whether ch1 already has a bit, to see if it started too late. Later than the first SCL low time (78 clocks at 400 kHz) the first address bit is there and the check gives a false alarm: the whole transfer can be refused. No wrong byte, both lines free, the next transfer is normal. | chip / user | Known limitation (owner, 2026-12-28). The controller tries again. To be looked at again when two protocols run together. |
| I2C target on channels: a START in the middle of a read, after an ACK instead of a NACK, is refused | The program must first set its address channel back to 8 bits and then misses the short time after the START. | controller | Accepted (owner, 2026-12-27). Send a NACK before the end of a read. The transfer after it works. The same for a STOP without a NACK: if the next data bit is 0, SDA stays low until the timeout (1.09 ms), then the bus is free (owner, 2026-12-29). |
| I2C target on channels: a pause of more than 1.09 ms inside a transfer | Every wait inside a transfer has the longest `WAIT` timeout, 65,536 clocks. Then the program lets go of both lines and gives no ACK until the next START. In a read the controller then reads 0xFF and sees no error (owner, 2026-12-29). A byte whose 8th SCL rise comes in the few clocks after the timeout is stored but gets no ACK. | chip / controller | Accepted (owner, 2026-12-27). |
| I2C target on channels: SCL pulses after a STOP, then a START with no STOP before it, and the core more than about 100 clocks late | The address channel has counted the pulses, so the address can be read shifted and the chip can answer another device's address. With the core on time any number of pulses is fine. | controller / user | Send a STOP after the pulses, as I2C bus recovery does. Accepted (owner, 2026-12-28). |
| I2C target on channels: in a read the core has two deadlines that the clock hold does not cover | 1. ch1 must be started again between the 9th SCL rise of the address and the next rise (114 clocks at 400 kHz). 2. The controller's NACK must be seen within 72 clocks. Later, the next data bits go out and SDA can stay low after the STOP. Then the next transfers can read as ACKed although their bytes are lost. | chip / user | Accepted (owner, 2026-12-27). Keep the core free during a read. |
| I2C target on channels: a controller that ignores clock stretching | It clocks on while the chip holds SCL. | controller | **Will not work** when the core is late or the host is busy for more than 32 bytes. |
| I2C target on channels: a busy host holds the bus for up to 1 ms | After 32 bytes the program holds SCL until the host took all of them, then goes on. After 1 ms it ACKs the stored byte and does not hold again until the host has caught up; a byte with no room is dropped and NACKed. | host | The time is one number in the program (`HOLD`). I2C has no limit, SMBus allows 25 ms per transfer. |
| I2C target on channels: a byte cut by a STOP or START in the SCL high time of its 8th bit reaches the host | It was stored, no ACK was sent. | user / host | Bit 8 of a unit is the ACK bit of the byte before it. Use a sequence number in the data if this matters. A NACKed byte does not reach the host, except in the row "a pause of more than 1.09 ms". If the core is late there (40 clocks or more), the chip can pull SDA low for about 20 clocks, with SCL held, in an address bit of the next transfer. |
| I2C target on channels: the core reads a STOP or repeated START after a write very late (about 1,000 clocks = 17 µs, less if the last byte was cut) | Data in takes the next address bits as a byte. The host gets a byte that nobody wrote. | chip / user | Accepted (owner, 2026-12-28). Do not give the core other work for so long. |
| I2C target on channels: a core later than the limits in the rows above | The transfers in that time can go wrong as those rows say. | chip / user | **Rule (owner, 2026-12-28):** once the core has caught up and a STOP has come, both lines are free and the next transfer is normal. In a read the core can need the 65,536-clock timeout to catch up. |
| I2C target on channels: SDA that changes before the SCL fall, as the chip sees it: false START or STOP | 1 clock early is enough. No filter on the lines. | board / controller | The byte is lost and NACKed. The chip lets go of both lines. The controller must keep SDA until SCL is low. No filter on the gate (owner, 2026-12-28): it would report a real START later, and a repeated START at 400 kHz has only about 6 clocks to spare. |
| I2C target on channels: after a NACK our write address gets no ACK until the host took all bytes | The program sees "all taken" or "not all taken", not the number of free places. So it also refuses when some places are free again (owner, 2026-12-27). | host | The controller tries again. |
| I2C target on channels: read data is fetched 2 units ahead | The TX queue must have the next unit before the ACK of this one. | user | After a NACK 1 fetched byte was not sent, after a STOP or START without a NACK 2. The program must step its source back. |
| I2C target: the chip does not arbitrate between controllers | Controllers settle this themselves: one that sends a 1 but sees SDA at 0 backs off. The target only follows the winner. | protocol / controller | Accept. This is normal I2C. |
| Planned, not built. I2C target with item numbers (register pointer): another controller can change the item number between two transfers | There is one item number per device. If controller A sends it and then STOP, controller B can send a different one before A reads. | controller | Use a repeated START between sending the item number and reading. |
| Planned, not built. I2C target with item numbers: a read, change and write back in separate transfers can lose an update | Another controller can write in between. The chip cannot prevent it. | controller | The controllers must agree on who changes which item. |
| Deferred: NRZI, bit stuffing, CRC, Manchester / 10BASE-T, CAN, JTAG / SWD, USB RX | Out of phases 1 to 3. | n/a | [future.md](future.md). |

## 2. Channel model

Status: The TX queue is built (U7, section 2.1). The RX queue pointers are built (U4). NB, lp/ls/rq, listening, gate inactive and RX unit done are built (U3), the ACK that clears lp too (U6). The B row and the period RX relock rule are built (U1). UART frame: built (U2, loss state U3).

`NCH` = 8 (RTL parameter, max 8 with this encoding). Each channel is RX or TX.

**Pin spaces.** Input fields: 0..7 = `ui_in[0..7]` (`byte_s2`), 8..15 = `uio[0..7]` (`uio_s1`). Output fields: 0..7 = `uo_out`, 8..15 = `uio`.

**Per-channel registers.**

| Register | Bits | Meaning |
|---|---|---|
| DIR | 1 | 0 RX, 1 TX |
| DPIN | 4 | data pin (RX: input space, TX: output space) |
| MODE | 2 | 00 period B. 01 rise, 10 fall, 11 either edge of CPIN |
| CPIN | 4 | clock pin (input space). It may equal DPIN. |
| B | 8 + 3 | Period mode clocks per bit: B = (Rd = 0 ? 256 : Rd) << E. Rd from CFGA, E from CFGB Rd[7:5]. Range 1..32,768. Period counter t is 15 bits. half = B >> 1. Minimum B (by test, sender 3% off): RX 6, TX 1. Smaller B is a program error (section 1). TX clock mode with LD = 1: the launch delay is B - 1 clocks. |
| SE | 1 | period mode: start bit. Ignored in clock modes. |
| IL | 1 | idle level. TX idle and stop bit = IL, start bit = ~IL. RX SE start = change to ~IL. |
| GE, GPOL, GPIN | 1, 1, 4 | gate enable, active level, gate pin (input space) |
| N | 4 | bits per unit, field + 1 = 1..16. |
| MSB | 1 | 1 = MSB first |
| OD | 1 | TX and response drive: open drain (uio only) |
| NB | 1 | RX: 1 = core only. Units are never written to the store and never sent to the host. |
| PD | 1 | TX clock mode: drive bit 0 of the TX queue head while the gate is inactive (unshared lines only) |
| WL | 1 | TX period mode, OD = 1, DPIN on uio: wait for line (Wait for line, below). Ignored in every other case. |
| LD | 1 | TX clock mode, FB = 0: launch delay of B - 1 clocks (Launch delay, below). Ignored in every other case. |
| CK | 1 | TX clock mode, FB = 0, CPIN on uio: clock hold (Clock hold, below). Ignored in every other case. SE and WL then set the set-up time. |
| FB | 1 | TX clock mode: bit 0 of each unit launches on the edge opposite to MODE; bits 1..N-1 launch on the MODE edge |
| lp, ls, rq | 1, 1, 1 | RX, NB = 0. lp = a loss not yet reported. ls = stopped by a loss, waiting for a restart point. rq = `CTL` start seen during ls. |
| state | | run, k, t, ph, shifter 16, q, cprev, dprev, uv, pv, L, UR. |
| TX queue | 34 entries | 2 entries in flops (head + next) plus 32 entries in txstore (section 2.1). Each entry is 16 bits. RX channels use flop entry 0 as slot 0. |
| RX queue | | qw, qr, qc (0..32) for the channel's part of chstore. qr = oldest entry not yet ACKed. |

**Active.** `act = run && (!GE || s1(GPIN) == GPOL)`. A TX channel shifts only while act = 1. An RX channel shifts (listens) only while run && !lp && !ls && act.

**Gate goes inactive.** RX with 0 < k < N, or a unit waiting for its stop sample (SE = 1): the bits are thrown away. NB = 0: loss, cause 2 (section 3.1). NB = 1: L ← 1, the channel does not stop. TX: drops the unit in the shifter and releases DPIN (unless PD). Cut (owner 2027-01-01): the unit was taken from the queue and the channel had not ended it. Then L ← 1 ("a sent unit was cut"): the program reads it with `JC` and clears it with `CTL`; nothing is sent again by the chip. Ended: clock modes, the N-th MODE edge of the unit (the same with FB); period mode, the time of the last bit is over on the pin (the pad edge, section 5), and with SE = 1 the time of the stop bit. If another unit is queued it is taken at that edge, so a cut after it is a cut of the next unit. On a period channel, L after a cut inside the last bit can mean that the partner did receive the unit: the chip knows only its own timing, and a protocol that needs certainty uses its own acknowledge. An idle unit sets nothing. Timing: with the gate seen inactive at sample edge S (section 5 convention), L is set at S + 1. A `CTL` start or stop of the channel with its channel edge Q ≤ S + 1 wins for the unit it drops: no L for that unit (the same tie rule as for an RX unit, 3.1). A unit taken after a start is cut like any other. Period mode: a `CTL` stop wins as above; a `CTL` start wins only with Q = S or S + 1: the unit in the shifter is dropped without L, and no further unit is taken while the gate is inactive. A start with Q ≤ S - 1 takes the next queued unit at Q + 1, and that unit is then cut: L ← 1. With an empty queue nothing is taken after that start: no L (SE = 0: an idle unit begins and UR ← 1; SE = 1: the channel stays idle). A `CTL` clear at the same edge as the cut loses: L stays 1. A `CTL` with clear and start or stop together at that edge: the start or stop wins, L is 0 after it. A flush (`CTL` Rs[3]) at that edge changes nothing: it empties the queue, the unit in the shifter was cut by the gate, L ← 1. A `CTL` stop inside a unit with the gate active drops the unit and sets no L: the stop is the program's own act (owner 2027-01-01). A pending launch delay (LD) or PD = 1 changes nothing: the unit had not ended, so L ← 1; with PD the pin then shows bit 0 of the TX queue head as the `PD` rule says (or IL if the queue is empty); the level is given, no clock. Clock modes: a unit with N = 1 can never be cut. Period mode: it can, like any other unit (its one bit lasts B clocks). A gated period TX channel with SE = 0 has no frame end by the gate without a flag: gate inactive before the last bit ends sets L; later the next unit is already due, and with an empty queue that is an idle unit with UR. A program that wants neither flag stops the channel with `CTL` stop inside the last bit (the bit is then at least 1 clock short), or stops after it and clears UR with `CTL` clear. Borders (owner 2027-01-01): a gate seen inactive in the same sample as the N-th MODE edge: that edge is not counted, the unit had not ended, L ← 1. With N = 1 that edge is also the commit edge: the unit is only peeked, no L, and it goes out in the next frame. Period mode: if S + 1 is the pad edge at which the time of the last bit (SE = 1: the stop bit) ends, the unit has ended: no L if no other unit is queued; one sample earlier: L ← 1. With another unit queued, the tie is a cut of the next unit: it is already taken, so L ← 1. A cut while the last bit is stretched by WL: L ← 1. A CFGA or CFGB of the channel with its channel edge Q ≤ S + 1 wins and clears L. A unit that is only peeked (load point passed, no commit edge yet) stays in the TX queue: nothing is lost, no L. `CTL` stop or restart drops the bits of an RX unit not yet done and does not write them. This is not a loss.

**UART frame** (period RX, SE = 1):
1. A change to ~IL starts a frame.
2. The first sample is the start sample. If it reads IL: false start. Nothing is stored, no loss. The channel waits for the next change to ~IL.
3. N data samples.
4. One stop sample, B after the last data sample. The unit is done at X = S + 1 of the stop sample.
5. Stop sample reads ~IL: NB = 0: loss, cause 3. NB = 1: L ← 1, the channel does not stop. The unit is thrown away.
6. After the stop sample, the channel waits for the next change to ~IL.

**RX unit done** (good units only). Slot 0, uv and pv are written only if the unit is kept.
- Slot 0 ← unit, uv ← 1.
- NB = 0: pv ← 1. If pv is still 1 from the previous unit: loss, cause 4. The new unit is dropped and slot 0, uv and pv do not change. The unit in pv is still written to the store.
- NB = 0: when pv clears and a new unit is done at the same edge, the set wins (no loss).
- NB = 1: if uv was already 1, slot 0 is overwritten and L ← 1, but not when an `RCV` of this channel has its channel edge Q (section 5) at the same edge: the `RCV` reads the old unit, the new unit lands with uv = 1 and L = 0 (no loss).
- NB = 1, causes 2 and 3: the unit is thrown away, L ← 1. The channel does not stop.

A unit that is not complete is never stored or delivered. The old meta bits P and L are removed.

**Unit layout.** Right-justified in [N-1:0]. MSB first: shift in at bit 0. LSB first: insert at bit N-1, lower bits shift down.

**TX.** q = the current bit, IL between units. Clock modes (owner decision 2026-12-19): a load point (activation, the N-th MODE edge, or with `FB` the next opposite edge) only peeks the TX queue head: q = its bit 0, or IL if the head is empty. It does not pop. The first MODE edge after the load point commits the unit: it pops the head, or, if the peek saw an empty head, it sends an idle unit (N × IL) and sets UR. With N = 1 that edge is also the next load point. Period mode: a load point pops at once; an empty head starts an idle unit, UR ← 1 if SE = 0. LSB first sends bit 0 first. MSB first sends bit N-1 first. "Bit 0 of a unit" in `FB` and `PD` means the first bit sent. The peek, the period load and `PD` use the flop head only (section 2.1).

**Flush** (`CTL` Rs[3], commit edge C). The TX queue is empty from C (count = 0, section 2.1). What follows from the peek rule above:
- A unit that is already committed (clock modes) or popped (period mode) goes out whole. This includes a unit whose commit edge is C.
- A unit that is peeked but not committed becomes an idle unit: the pad shows IL from C + 1, N × IL go out, and UR ← 1 at its commit edge.
- A `PUSH` after the flush does not fill that idle unit. It goes out whole as the next unit.
- Gate inactive: nothing is peeked, so the next `PUSH` is the first unit of the next frame and UR stays 0. With `PD` the pad shows the old head until C + 1 and IL from C + 2; a push at P puts its bit 0 on the pad at P + 2.

**Ownership.** A channel owns DPIN when TX && run && (act || PD). Push-pull: pad = q, oe = 1. OD on uio: pad 0, oe = !q. RX channels never drive.

**Wait for line** (WL = 1, CFGB Rd[2]). Built. For a channel that is TX, period mode, OD = 1 and has DPIN on uio. While the channel has released the line (q = 1) and s1(DPIN) = 0, the bit timer does not count and the bit does not end. So a released bit gets its B clocks only when the line is really high: a slow rise or another device that holds the line low (I2C clock stretching) makes the bit longer.
- The line is pulled low again in the same released bit: the timer stops again until the line is high.
- `CTL` stop or start, CFGA, CFGB and !running act in the wait as at any other time. They end the wait.
- `WAIT` type E stays 0 in the wait. A line that is stuck low waits forever: use the `WAIT` timeout.
- WL is ignored in the clock modes, for RX, with OD = 0 and with DPIN on uo. WL = 0: the timer always counts.

**Launch delay** (LD = 1, CFGB Rd[3]). Built. For a channel that is TX, clock mode, FB = 0. Every MODE edge acts B - 1 clocks later than with LD = 0. The bit change, the unit commit (pop), UR and the peek of the next unit all move together. LD = 0: no delay.
- The first bit after activation (gate or `CTL` start) is not delayed. A MODE edge in the first active clock is ignored, as with LD = 0.
- The channel goes inactive (gate, `CTL` stop or start, CFGA, CFGB) while an edge is pending: that edge is dropped. It does not act later. The gate still releases DPIN without delay. A `CTL` stop or start exactly at the edge where the delayed edge acts: the edge counts, as with LD = 0.
- If the dropped edge is the first one of a unit, the unit stays in the TX queue and is sent again, also if the other side already read that bit. **Rule:** keep the gate active for at least B clocks after that edge.
- A `PUSH` or a refill that lands before the delayed peek is in time for that peek. A flush acts at once.
- **Rule:** 2 ≤ B ≤ P + 1, P = clocks between two MODE edges as the chip sees them (section 1).
- LD is ignored for RX, in period mode and with FB = 1.

**Clock hold** (CK = 1, CFGB Rp[4]). For a channel that is TX, clock mode, FB = 0 and has CPIN on uio. A channel that must load its next unit and has none holds its clock pin low until the program gives it one. The channel does not know what the unit means. CK is ignored in every other case. CK = 0: no hold.
- **Start.** At a load point (activation, or the N-th MODE edge with its launch delay) with the queue head empty and s1(CPIN) = 0: CPIN is driven 0, DPIN = IL, no idle unit, UR does not change, type E = 1. s1(CPIN) = 1 at the load point: no hold, an idle unit as with CK = 0. So MODE 01 holds only at an activation. The channel does not pull a high clock low, except in the 3 clocks before it can see a rise.
- **End.** A unit reaches the head: its bit 0 goes to DPIN, CPIN stays low for the set-up time S, then it is released. The next MODE edge commits the unit. S = B << {CFGB Rs[2], Rd[2]} = B x 1, 2, 4, 8 clocks. These are the SE and WL bits, which have no other use in TX clock mode. **Rule:** S ≤ 32,767.
- **Released at once** by `CTL` stop or start, CFGA, CFGB, the gate, or the core not running. After a start the channel is at a load point again.
- A flush in the hold drops the unit; the hold goes on and waits again. A flush after the release: an idle unit, as with CK = 0. A unit still on its way from txstore counts as empty.
- **No time limit.** The program sets it: `WAIT` with a timeout, or a loop, then `CTL` stop.
- **Rule:** clock low time ≥ B + 5 clocks, else the hold comes too late. Do not stop or start the channel in the set-up time with a 0 on DPIN: both lines rise together, there is no set-up time.
- Hold level: low only. The level should not be fixed for ever. The channel already knows which clock edge it changes data on, so it can hold the level that follows: low after a fall, high after a rise. This needs no extra setting, only a little logic. Holding high can short against a controller pulling low, so the program should use it only where the protocol allows it. We know of no common protocol that does. So it is deferred.

**Response slot.** Removed (never built). RB is 0 on every channel (`WAIT` type 101 and `JC` 27 read 0).

**Period RX relock.** On each data edge D (s1(DPIN) ≠ dprev), the next sample is the one just before edge D + half; the samples after it come every B. half = B >> 1 (128 for B = 0). SE = 1: the first sample after the start edge is the start bit and is not stored. With no relocks this equals `SMP`. If a data edge comes in the clock of a due sample, the sample is taken (it reads the new level) and the schedule does not relock in that clock: the next sample is B later. The edge is treated as a late bit start; a relock there would read the same bit twice. Exception, SE = 1: a change to ~IL in the clock of the start sample is a new start edge. It relocks and is not sampled; the next sample is the start sample. SE = 0: the schedule starts at activation A as if a data edge came at A. SE = 1: the stop sample follows the N-th data sample (UART frame above), then the channel waits for the next change to ~IL.

**TX details (phase 1).** An edge counted in the activation clock does not launch a bit: activation peeks bit 0. `FB`: after bit N-1, the N-th MODE edge does not launch (it is the sampling edge of the last bit); the next opposite edge is the load point. Types: D (count < 34) changes at the commit edge, not at the peek. E is true from the load point that peeks an empty queue (the last data unit is done). Period SE = 1 with an empty queue at the end of the stop bit: the channel is idle (q = IL) and a push starts a frame at once (no UR).

### 2.1 TX queue

Status: built (U7): txstore = 1 × `RM_IHPSG13_1P_256x16_c2_bm_bist` (`datapath.chans.txstore`), flops, refill, flush, count, `stall_c`. The `PUSH` stall is built (U8).

- **Storage.** txstore = 1 × `RM_IHPSG13_1P_256x16_c2_bm_bist` (16-bit entries). One port, 1-clock read, address {c, ptr}, 32 entries per channel. Each TX channel has 2 flop entries in front. count (0..34) = flop entries + reads in flight + SRAM entries.
- **Head.** The TX peek, the period load and `PD` use the flop head only. count is used only for `WAIT` types D, F, E and for the `PUSH` stall.
- **PUSH**, l = 1, to a TX channel: if the SRAM part is empty, no read is in flight and a flop entry is free (ff < 2 before the edge, flops only, so `stall_c` depends on flops only), the entry goes to the flops at its channel edge Q = P + 1, P = the commit edge (section 5; `PD` shows bit 0 at Q + 2). Otherwise it is written to txstore at Q.
- **Refill.** A channel with SRAM entries and fewer than 2 flop entries (a read in flight counts as an entry) asks for a read. Priority: ch0 > ... > ch7 > `PUSH` write. A read granted at edge r lands in the flops at r + 1.
- **Port rule.** A `PUSH` write and a refill read never use the txstore port in the same clock.
- **PUSH stall.** A `PUSH` with l = 1 to a TX channel waits in hardware while count = 34, or while the entry must go to txstore and a refill read takes the port in that clock. The wait is decided in the CH stage at the channel edge Q, not at decode (rule below). The entry is the value Rs has, with forwarding, at the commit of the `PUSH` in the core; it is held in the stage. A pop at edge E on a full queue lets the entry of the stalled `PUSH` enter at E + 2 + j, j = refill reads of other channels granted ahead of it. j ≤ 7 when every TX unit takes ≥ 10 clocks. The staging register keeps its bytes while the `PUSH` waits: it changes only at the edge the entry enters. A chip reset clears a waiting `PUSH` with everything else: its entry is not stored. A `PUSH` that waits inside a timed hold: the next timed op starts at the edge the entry enters, or at its normal time if that is later. "Starts" is the edge at which its pad changes. The op after a `PUSH` that waited starts at the edge its entry enters (owner 2027-01-01): a 1-clock op commits at that edge, and a 2-clock op (`JC`, `RCV`) or a `WAIT` takes that edge as the commit edge of its own timing. A waiting `PUSH` does not stop a stream: not the fetch stream ([isa.md](isa.md), Streaming; after the wait the ops commit one per clock again) and not an `OUTM` stream (its refill after 8 `OUTM`s still happens). A `PUSH` that waits at word 511: the core halts (halt after word 511), the `PUSH` stays in the stage and its entry enters as usual. Only a chip reset ends that halt; it drops a `PUSH` that still waits.
  - **U8 rule with the CH stage (owner decision OD3, 2026-12-25, built).** The stall cannot be decided at decode: `stall_c` comes from the channel flops, and the `PUSH` before it can still be in the CH stage. Example: count = 33, `PUSH` A commits at C - 1 and is in the stage in clock C, so decode of `PUSH` B in clock C sees count = 33 and no stall. A lands at C (count = 34), B is in the stage in clock C + 1 and finds the queue full. So the stall acts at Q: the stage holds the `PUSH` (stg_cmt stays 1 at Q, the entry enters at a later edge) while the queue is full or the port is taken, and hz gets a "stage busy" term: no op commits in a clock in which the stage holds a stalled `PUSH`.
- **Stall signal.** stall_c[7:0] (one bit per channel) is combinational from flops only, with no extra register. The path added is an 8:1 mux by the c field of the CH stage into the core's wait (hz).
- **No stall.** `PUSH` with l = 0, or `PUSH` to an RX channel, never stalls. A push to an RX channel is ignored; it is a program mistake, and the staging register is undefined after it. A `PUSH` with l = 0 to a full queue writes its byte to the staging register as always.
- **No drop.** A TX queue never drops an entry. A `PUSH` never sets L. TX L has one cause: a sent unit cut by the gate (section 2, Gate goes inactive).
- **Flush (`CTL` Rs[3]) or CFGA/CFGB at edge C.** count = 0 from C. Reads granted at edges ≤ C for that channel are discarded. A refill read granted at edge C can happen; its data is discarded. The flush resets the read pointer and wins over the increment of that grant. There is no path from decode to the grant. The rules for a peeked or committed unit do not change (Flush, section 2).
- **Refill bound.** No underrun from a late refill if every TX unit takes ≥ 10 clocks. Each channel asks for at most 1 read per pop. If all 8 channels pop at edge E, the reads are granted ch0 .. ch7 at E + 1 .. E + 8, so the read of ch7 lands at E + 9. The two modes differ in when the landed entry is needed:
  - Period mode: the load at the next pop uses the flops as they are after the edge before it, and the other flop entry is still there (2 pops of slack). Units of 8 or 9 clocks give UR = 0. Units of 7 clocks underrun (8 reads per 7 clocks on one port).
  - Clock mode, N = 1: the commit edge is also the next load point, and the peek uses the flops before the landing of that edge. With 9-clock units the read of ch7 lands at E + 9, the same edge as the next commit. The peek sees an empty head, so the commit at E + 18 is an idle unit and UR ← 1. With 10-clock units it lands one edge before the next commit: no underrun.

  10 clocks is the worst case of the two modes, so it is the guarantee. If the bound is broken: an idle unit goes out and UR ← 1. The data is not wrong and L stays 0.

## 3. RX store, loss, restart

Status: built (U3, U4), and the link that drives it (U5, U6). U4: store port priority, qw/qr/qc freed only at the ACK, store full with an ACK at the same edge, the CFG drop with f (same-edge start and ACK rules), the units and loss of a message from the flops (3.3) and ready (6.3). The link inputs (start, ACK, read) come from hlink; the U4 tests still force them. chstore.meta is removed; chstore.lo is built (chstore.hi is removed with the 16-bit unit cut).

**Macros.** chstore.lo = 1 × `RM_IHPSG13_1P_256x16_c2_bm_bist` (data [15:0]), src/chstore.sv. chstore.meta (256x8) is removed: every stored unit has the channel's current N, because CFGA/CFGB drop unsent units. One port, 1-clock read. The RTL supports NBANK = 1 only (a simulation check stops on other values). Owner decision: SRAM size is not limited; raise NBANK (or move to a larger macro once its sg13cmos5l LEF is confirmed) after the first GDS build.

**Address.** {c, ptr}, 32 entries per channel (256·NBANK/NCH at NBANK = 1, NCH = 8).

**Port priority each clock.** Link read > ch0 write > ch1 > ... > ch7. A finished unit waits in pv. Write edge = X + 1 + j, j ≤ 9.

**Store full (cause 1).** In the clock after X, if pv = 1, qc = 32 and no ACK frees entries of this channel at that edge, the unit is dropped at edge X + 1. If an ACK frees entries at X + 1, the unit is kept and written at X + 2 + j.

**3.1 Loss causes** (NB = 0):
1. Store full.
2. Gate goes inactive with 0 < k < N, or a unit waiting for its stop sample (SE = 1). A gate change in the same sample as the N-th edge is included: that edge is not counted, so k < N.
3. Bad stop bit (SE = 1).
4. pv still 1 when the next unit is done.

A false start is not a loss. `CTL` stop or restart in the middle of a unit drops the bits and is not a loss. A `CTL` stop or start at the edge of a loss wins only for causes 2 and 3 (partial bits dropped): no loss. Causes 1 and 4 (a finished unit dropped) stay a loss.

**3.2 On a loss** at edge X_L: lp ← 1, ls ← 1, L ← 1, k ← 0, rq ← 0. Bits after X_L are ignored. Units already stored, and a unit in pv, are kept and sent. Other channels carry on. Cause 2: X_L = S + 1, S = the sample edge at which the gate is seen inactive (section 5 convention; owner 2027-01-02).

**3.3 Loss in a message.** A message of channel c has loss = 1 exactly when, from the flops after edge M - 1: lp = 1, pv = 0, and qc ≤ the message's unit limit (6.2). The message then carries all stored units, and the loss is right after them. Count 0 is legal. The ACK of that message clears lp, but only if lp has stayed 1 since M (a CFGA/CFGB that cleared lp, then a new loss: the new loss is kept for the next message). If qc is above the limit, the earlier messages have loss = 0 (example: bpu = 2, qc = 20: messages of 16 and 4 units, only the last has loss = 1).

**3.4 Restart point.** ls clears and the channel listens again at the first point below where lp = 0 and run = 1:
- GE = 1: the first activation (a gate-inactive sample, then a gate-active sample) whose active sample is after the edge where lp cleared: with lp cleared at K, the active sample must be at K + 1 or later; an active sample at K does not count (owner 2027-01-02). If the gate is already active at K (its active sample was at K or earlier), the channel waits for inactive, then active.
- GE = 0, period, SE = 1: the first change to ~IL that follows ≥ (N+2) × B clocks of the line at IL. The idle counter counts consecutive samples at IL, clears on any ~IL sample and saturates at (N+2) × B. It reuses t and k. The idle count runs only while run = 1 (idle time before lp clears counts). A `CTL` start and a second loss reset it.
- Others (ungated clock modes, period SE = 0): the first edge where lp = 0 and rq = 1. rq is set by `CTL` start during ls, and cleared at a loss and by CFGA/CFGB.

`CTL` start never clears lp. On a channel with a restart point, `CTL` start sets run but does not clear ls. A restart point at a CFGA/CFGB or `CTL` stop edge is suppressed. A restart point at a `CTL` start edge (channel already running) is not suppressed for GE = 1: ls clears, rq stays 0, and the activation starts the frame. For GE = 0 it is suppressed (the `CTL` start drops the start edge), and the UART idle count restarts from 0.

**3.5 CFGA / CFGB on channel c** (commit edge C): run ← 0, rq ← 0. Unsent units are dropped: qw ← qr + f, qc ← f. f = the units of an in-flight message of c (sent, not ACKed), else 0. f also counts a message whose start is decided in the clock before M when C = M. That message does not change. A unit in pv is dropped and counts as dropped.
- Result RX with NB = 0: if units were dropped, lp ← 1. Then ls ← lp.
- Result TX or NB = 1: lp ← 0, ls ← 0. The drop is not reported.

`CTL` clear (Rs[2]) clears L only, not lp or ls.

**Same edge.** The ACK applies first. Then CFGA/CFGB computes f (f = 0 if the in-flight message is ACKed at that edge). If the ACK clears lp and the CFG drops units at the same edge, lp ← 1. If the CFG result is TX or NB = 1, lp ← 0 and ls ← 0 (that rule wins). An ACK and a store write of the same channel at one edge: qc ← qc - units + 1. A `CTL` link load at the ACK edge K: the ACK counts.

**3.6 Bounds.** No loss if every RX unit takes ≥ 10 clocks (NCH + 2) and the ACKs keep up. Link reads use at most 2 port clocks in any 9 clocks. With 9-clock units a cause 4 loss can occur; it is reported.

## 4. ISA

Status: `CTL Rp,Rs,Rd` link load (enable, rate, W stored) and the read set 1111 are built (U5). fn 110 is a reserved no-op (U9). The `PUSH` stall is built (U8). `PUSH` into the TX queue and the TX `WAIT` types D, E, F on the count are built (U7). The CFG store drop is built (U4). The CFGB B exponent (E) is built (U1).

**`1111` CH.** `[11:9] a`, `[8:6] b`, `[5:3] c`, `[2:0] fn`. Non-timed (LDI path). WAIT stalls. `PUSH` with l = 1 can stall (2.1).

| fn | Asm | [11:9] | [8:6] | [5:3] | Effect |
|---|---|---|---|---|---|
| 000 | `CFGA Rp,Rs,Rd` | Rp | Rs | Rd | Rp[3:0] DPIN, Rp[7:4] CPIN. Rs[3:0] GPIN, Rs[4] GE, Rs[7:5] c. Rd = B mantissa (0 = 256). Channel c stops. TX queue (2.1), pv, uv, k, L, UR clear. Store pointers, lp, ls and rq as in 3.5. |
| 001 | `CFGB Rp,Rs,Rd` | Rp | Rs | Rd | Rp[3:0] N-1, Rp[4] CK (clock hold, section 2), Rp[5] MSB, Rp[7:6] MODE. Rs[0] DIR, Rs[1] GPOL, Rs[2] SE, Rs[3] IL, Rs[4] OD, Rs[7:5] c. Rd[0] NB, Rd[1] PD, Rd[2] WL (wait for line, section 2), Rd[3] LD (launch delay, section 2), Rd[4] FB, Rd[7:5] E, B exponent: B = mantissa << E. Old listings have E = 0, unchanged. Same clear as CFGA. |
| 010 | `PUSH c,Rs,b,l` | c | Rs | [5:4] b, [3] l | Byte b of the shared 16-bit staging register ← Rs. b = 2, 3: the staging register does not change (l acts as usual). l = 1: push staging as one entry into channel c's TX queue, then clear staging. Full TX queue: the `PUSH` stalls (2.1). It never drops. RX channel: ignored, no stall. Rs is forwarded (section 4, Rs forwarding). |
| 011 | `CTL Rp,Rs,Rd` | Rp | Rs | Rd | Rp = channel mask. Rs[0] start (start on a running channel = restart), [1] stop (stop wins), [2] clear uv, L, UR, [3] flush the TX queue (an RX channel: no effect), [5:4] reserved, no effect, write 0, [6] link load, [7] reserved, 0. All channels in the mask act in one clock. Rs[6] = 1: load the link settings from Rd (below). Rs[6] = 0: the link does not change and Rd is ignored. The channel actions and the link load take effect at the same commit edge C. `CTL Rp,Rs` is still valid in the assembler (Rd field 000). |
| 100 | `WAIT Rp,Rs,Rd` | Rp | Rs | Rd | Wait until any channel in Rp meets type Rd[2:0], or any channel in Rs meets type Rd[5:3], or the timeout ends. Rd[7:6] timeout: 00 none, 01 256, 10 4,096, 11 65,536 clocks. |
| 101 | `RCV Rn,c,b` | Rn | c | [5:4] b, [3] 0 | Rn ← byte b of slot 0. b = 2, 3: Rn ← 0. uv ← 0. Slot 0 does not change: a second `RCV` reads the same unit until a new one lands. Writes the RF on the 1W port in the clock after its commit (its channel clock, CH stage): 2 clocks, like JC. |
| 110 | reserved | | | | No-op. (Was `HLNK`; it is merged into `CTL`.) |
| 111 | reserved | | | | No-op |

**CTL link load (Rs[6] = 1).** Rd fields:

| Rd bits | Field | Values |
|---|---|---|
| [1:0] | rate | R = 4 << Rd[1:0] = 4, 8, 16, 32 clocks per transfer |
| [2] | reserved | write 0 |
| [3] | enable | 1 = link on |
| [5:4] | ACK wait | W = 256 << (2 × Rd[5:4]) = 256, 1,024, 4,096, 16,384 clocks |
| [7:6] | reserved | write 0 |

Every link load, also one with the same settings, aborts a message in flight (6.4) and starts the quiet time with the new W (section 5).

**Interlock.** `CTL` reads Rp, Rs and Rd (read set {fwd, P, S, D} = 1111, was 1110). Rs is forwarded. `CTL` always reads Rd, so a `CTL` with Rs[6] = 0 can wait one bubble on Rd ([isa.md](isa.md), Interlock). Rs[7:6] must be 0 in programs written before RXPHASE1.

**WAIT types (levels, from flops).**

| Type | Meaning |
|---|---|
| 000 D | RX: uv. TX: count < 34. A `PUSH` after a `WAIT` D that found room waits only for the port (2.1). |
| 001 E | RX: (k = 0 or the channel is stopped, ls = 1) and pv = 0. TX: count = 0 and no data unit shifting. |
| 010 A | act |
| 011 I | !act |
| 100 F | RX: qc > 0. TX: count > 0. |
| 101 RB | 0 on every channel (the response slot is removed). |
| 110, 111 | never true |

Masks and types latch at commit. The first check is in the clock after the commit (CH stage, D4): it sees every CH op before the `WAIT`. A condition true at the first check ends the wait there. With no hold before the `WAIT`: the next op commits at C + 2, the op after it at C + 4. `WAIT` hidden in a `PSET` hold (measured, `test_chs_wait_first_check_hidden_rd`; owner accepted 2026-12-25): Rd = 4: next op at C + 2, the op after it at C + 4; Rd = 5: C + 4 and C + 6; Rd = 6 to 9: C + 2 and C + 5. WTO ← 1 when the timeout ends the wait, WTO ← 0 when a condition ends it (also when it is true at the first check).

**JC: opcode `1001`.** `1001 | Rp | target(9)`. Rp[7:5] = c, Rp[4:0] = index. 0..15 = slot-0 bits 0..15. 16..22 read 0. 23 D, 24 E, 25 A, 26 F, 27 RB (reads 0), 28 L, 29 UR, 30 WTO (global), 31 constant 0 (always jumps). Jumps if the bit is 0.

**JC timing: Plan B (owner decision).** JC reads the channel bit in its second (pend) clock, from the CH stage (D5). JC costs 1 clock more than JL and is not prefetched at hold == 2. `JL` does not change.

**JC visibility rule (phase 1, `test_jc_visibility`; approved 2026-12-19).** A JC commits at edge Y (the end of its decode clock, the same edge at which a JL would commit). In the clock after Y the bit is selected from the status flops as they are after edge Y (WTO, index 30, is taken at Y). An op or channel event that changes a status flop at edge X is visible to the JC if and only if X ≤ Y. So a CH op that commits just before the JC (at Y-1, for example `RCV` or `CTL`, channel edge Y) is visible, a unit done at X = Y is visible, and a unit done at X = Y + 1 is not. In the clock after Y the JC issues its target (bit 0) or the next address (bit 1). Cost (`test_jc_cost`): in a stream the next op commits at Y + 2 (JL: Y + 1) and the stream continues; not streaming, at Y + 3 (JL: Y + 2).

**Rs forwarding.** All CH ops read Rs at [8:6] with forwarding (`IN` sample in the same clock, a deferred `IN` write, an `OUTM` refill). This includes the Rs mask of `WAIT`. The forwarded value is taken at the commit and held in the CH stage. Rp and Rd are not forwarded (same as other ops).

**Registers in flight.** No op uses a stale register. If Rp, Rd or a pointer is the target of an `IN` or an `OUTM` refill that has not landed, the op waits in hardware and then uses the new value ([isa.md](isa.md), Register file, Interlock; owner decision 2026-12-20). A forwarded Rs does not wait.

**Fetch.** CH ops keep the stream and hide like `LDI`, except `RCV`: it is not prefetched at hold == 2 and takes 2 clocks like JC (in a stream the next op commits at C + 2, else at C + 3; after a `WAIT` wake it costs nothing extra). WAIT uses the INW stall: it buffers the next word, wakes with hold_n ← 1, and stops the stream. A `PUSH` stall holds the `PUSH` in the CH stage; no op commits while it waits (2.1).

**CH stage.** Every CH op (also `RCV`, the JC channel read and the `WAIT` check) goes through one flop stage between execute and the channels (owner decisions D1 to D5, 2026-12-25). Commit at edge C writes the stage; the channels and the link see only the stage, in clock Q = C + 1, and act at the channel edge Q (section 5). The stage holds one op and is never full: a CH op that commits at C + 1 enters at C + 1 while the old one acts. It runs in Q also when the core is in HALT, `WAIT`, INW or a pend clock. `running` low in Q drops it. So CH ops act in order, and a CH read after a CH write always sees the write.

**Full channel config.** CFGA + CFGB + at most 6 LDI. One CTL starts any set of channels in the same clock.

## 5. Timing (cycle exact)

Status: Host link start, transfers, last toggle, busy, ACK window and quiet time are built (U5). The timeout and resend at O + W + 1 are built (U6). Period RX SE = 1 unit done: built (U2). Clock modes, activation, period TX and WAIT are built.

**Convention** (isa.md SMP): an input change at e0 + 1 ns is in s1 from edge S = e0 + 2. A pad flop that changes at edge P is on the pin at P + t_out.

**Data-in steady time (clock modes).** The bit taken is the level of DPIN at the first system clock edge after the sampling CPIN edge at the pin. So DPIN must be steady from the sampling edge until 1 clock after it. A change at the edge or before it is taken as the new level. Measured in simulation (2027-01-01), rise and fall; the flop set-up and hold and the skew between the two pins come on top.

**Channel edge (Q = commit + 1).** A CH op that commits at edge C acts on the channels and the link at its channel edge Q = C + 1 (CH stage, section 4). In sections 2, 3 and 5 every channel effect of a CH op "at its commit edge" is at Q. Every program-to-channel latency is 1 clock more than before the CH stage.

**Clock-mode edge.** Counted in (S, S+1) when s1(CPIN) ≠ cprev and act = 1 in the same sample. cprev follows s1(CPIN) in every clock, also while the channel is not active; a clock level that changed while the gate was inactive gives no edge at activation. RX samples s1(DPIN) in that cycle. Unit done at X = S + 1. TX: q at S + 1, pad at S + 2. Pin change = 3 to 4 clocks after the pin edge, plus t_in + t_out. TX with LD = 1 (section 2): q, pop and UR at S + B, pad at S + B + 1 = e0 + B + 3. Seen width ≥ 1 clock is guaranteed for real high/low ≥ 2 clocks.

**Period RX, SE = 1.** The unit is done at the stop sample: X = S + 1 of the sample at (last data sample + B). This is B later than in phase 1.

**Activation A.** CTL start: A = channel edge Q. Gate: A = S of the gate edge. TX bit 0 (the peek): q at A + 1, pad at A + 2. The first MODE edge commits the unit at its S + 1 (pop, or UR for an idle unit). PD: the pad follows the TX queue head (push with channel edge Q: pad at Q + 2).

**Period TX.** SE = 0: bit j on the pad from A+2+B·j to A+2+B·(j+1). SE = 1: start, N bits, stop, each B. A push into idle with channel edge Q puts the start bit on the pad at Q + 2.

**Period TX with WL = 1** (section 2). A low bit is B clocks on the pad. A released bit after a low bit ends B + 3 clocks after the line goes high at the pin (1 pad clock + 2 sync clocks), for any rise time and any hold. A second released bit in a row is B clocks. The line pulled low again for n clocks in the same bit adds n clocks, if the pull comes at most B - 1 clocks after the line went high. **Rule:** B ≥ 4. Hold the line low for at least 3 clocks before the first released bit, else the first pulse is up to 2 clocks shorter (the channel still reads the old high level).

**Store write.** pv at X. Written at X + 1 + j, j = higher-priority users in that clock (j ≤ 9).

**WAIT.** Condition true from edge X: a buffered non-timed op commits at X + 2; a buffered timed op moves its pad at X + 3; a timeout counts from the WAIT commit. A condition already true at the first check: section 4. Phase 1 detail: a timeout T ends the wait as a condition true at X = C + T (C = the WAIT commit edge). The woken op commits at hold == 1 and does not issue its successor (the INW wake path), so the op after it commits at X + 5; then one op per 2 clocks (approved 2026-12-19).

**SPI target full-duplex ceiling.** P ≥ 4T + t_in + t_out + t_su. High ≥ 2T, low ≥ 2T. P = 6T (10 MHz) is the supported rate. P = 5T (12 MHz) works only when SCK is not late against the other pins. P = 4T will not work. Controller hold on MISO ≥ 3T.

**SPI controller ceiling.** B ≥ 3 (SCK period 6T, 10 MHz). MOSI setup = (2B - 4)·T - t_out. MISO is sampled 1 to 2 clocks after the SCK pin edge.

**Host link.** All numbers are pad-flop edges; a pin follows at + t_out. s1(uio6) is the 2-flop sync of uio[6].
- **Start.** A message starts at edge M. It needs a ready channel (6.3) and s1(uio6) = 0 after edge M - 1. A new message (not a resend) starts at the first edge M for which, after edge M - 1, the link is on, a channel is ready, s1(uio6) = 0, no message is unACKed, the quiet time is over and no `CTL` link load has its channel edge at M; the scan of 6.3 takes no clocks (owner 2027-01-02).
- **Transfers.** L = 3 + 2 × count. Transfer i (1..L): uo[3:0] changes at P_i = M + 1 + (i-1) × R. uio[7] toggles at P_i + R/2. The host samples uo[3:0] when it sees the uio[7] change. Setup = R/2, hold = R/2, minus skew. At R = 4: 33 ns each.
- **Last toggle.** T = M + 1 + (L-1) × R + R/2. A message is always sent to its last transfer.
- **Busy.** If s1(uio6) = 1 after any edge from M through T + 1, the message is not taken and no ACK window opens. The resend starts at the edge after the first s1(uio6) = 0 sample after an edge ≥ T + 2 (so the resend starts at M' ≥ T + 3). That send counts toward the 3-send limit (6.4).
- **ACK window.** O = T + 1. ACK = s1(uio6) low after edge S - 1 and high after edge S, with S - 1 ≥ O and S ≤ O + W. The ACK is registered at K = S + 1. A pin rise just after e0 gives K = e0 + 3.
- **Loss to ACK** (owner 2027-01-02; checked by a run). A gated RX channel (NB = 0) that sees its gate inactive at sample edge S inside a unit sets lp at S + 1 (3.2). With the link idle, uio[6] low, the quiet time over, pv = 0 and no other channel ready, its message starts at M = S + 2 if nothing is stored, and the ACK is registered at K = M + 4 + (2 + 2 × count) × R + R/2 + h, where count = the bytes of that message (0 to 32) and h = clocks from the last toggle edge T to the host's rise (h ≥ 0). Count 0, h = 0: K = S + 16, 26, 46, 86 at R = 4, 8, 16, 32. If more is stored than one message carries, the earlier messages go first (3.3), the loss is in the last one, and K is later. The channel takes the next frame only if its gate-active sample is at K + 1 or later (3.4).
- **Timeout.** No ACK by O + W: the resend starts at O + W + 1, same content and seq. A rise seen at S = O + W is an ACK (it wins). If s1(uio6) is high after O + W with no rise (a legal host cannot do this), the chip waits for a low sample and resends at the next edge; after the 3rd send that high counts as the give-up high.
- **Quiet time.** `CTL` link load with channel edge Q: link pads change at Q + 1, and M ≥ Q + W + 1 with the new W. uo[3:0] is undefined until P_1 (no toggle before it).

I2C controller on channels (section 8), measured at the pins by `test_i2c_ch.py` (T = 16.67 ns, falls at once, `ch_i2c_write.asm` and `ch_i2c_read.asm`; worst value of both, UM10204 minimum in brackets):

| Speed | B | t_r | Highest f_SCL | SCL low | SCL high | t_SU;DAT | t_HD;STA | t_SU;STA | t_SU;STO |
|---|---|---|---|---|---|---|---|---|---|
| 100 kHz | 300 | 1,000 ns | 90.5 kHz | 5,000 ns (4,700) | 5,033 ns (4,000) | 1,483 ns (250) | 5,000 ns (4,000) | 6,800 ns (4,700) | 6,483 ns (4,000) |
| 100 kHz | 300 | none | 99.5 kHz | 5,000 ns | 5,033 ns | 2,483 ns | 5,000 ns | 7,800 ns | 7,483 ns |
| 400 kHz | 79 | 300 ns | 335 kHz | 1,317 ns (1,300) | 1,350 ns (600) | 350 ns (100) | 1,333 ns (600) | 2,000 ns (600) | 1,683 ns (600) |
| 400 kHz | 79 | none | 373 kHz | 1,317 ns | 1,350 ns | 650 ns | 1,333 ns | 2,300 ns | 1,983 ns |

A high time counts from the end of the rise, a low time and a setup time end at the start of the SCL rise. "None" is 1 clock in the bench. SDA changes 20 clocks (333 ns) after the SCL fall (LD, B = 17). The bus free time t_BUF is not measured: each listing makes one transfer.

## 6. Host link

Status: 6.1, 6.2, 6.3 and 6.4 are built (U5, U6, `src/hlink.sv`): ACK, seq, busy resend, timeout, the 3-send give-up and a link load during a message. Host model built (U10). The old command link is removed (U9).

The chip pushes, the host never asks. The host commands READ, WRITE, STATUS and CHSTAT, the link mask, strobe and toggle fields, and the link valid rules are removed. The link settings come from `CTL` with Rs[6] = 1 (section 4).

**6.1 Pins** (fixed):

| Pin | Dir | Use |
|---|---|---|
| uo[3:0] | chip -> host | 4 bits per transfer |
| uio[7] | chip -> host | Toggles once per transfer. oe = 1 only while the link is enabled. Level 0 at enable. A link load that keeps the link enabled keeps the level (no toggle). |
| uio[6] | host -> chip, oe = 0 | Low = ready. A rise in the ACK window = ACK. High = busy. The host must drive it from reset. |

The pins are dedicated while the link is enabled. Pad priority: link > clock hold > ch0..ch7 > core. The first edge after enable can look like a toggle to a host with a pull-up on uio[7]; the host drops it by its silence limit (the quiet time W > S_h covers it).

**6.2 Message:**

| Transfer | Bit 3 | Bit 2 | Bits 1:0 |
|---|---|---|---|
| 1 | loss | ch[2] | ch[1:0] |
| 2 | seq | 0 | count[5:4] |
| 3 | count[3:0] | | |
| 4..3+2×count | data | | |

- count = good bytes, 0..32.
- Unit = bpu = ceil(N/8) = 1 or 2 bytes. The upper bits of the last byte are 0.
- Whole units only. Unit limit = 32, 16 for bpu = 1, 2. Units = min(qc, limit).
- Order: low byte first, low nibble first (0x1234 -> 4, 3, 2, 1).
- The channel, units, bpu, count and loss are latched from the flops after edge M - 1. The content is fixed for all sends of the message.
- Example: 0x41 on ch1, seq 0 = 0001 0000 0001 0001 0100.

**6.3 Order:**
- Ready = an RX channel with NB = 0 and (qc > 0, or lp = 1 with pv = 0). lp = 1 with pv = 1 is not ready.
- After the ACK of channel c, the scan starts at c + 1 mod 8. After reset or a `CTL` link load, it starts at 0.
- After a `CTL` link load with an unACKed message, that message is resent first, before any scan.
- A message is never cut. The same message is resent until it is ACKed.

**6.4 ACK, resend, give-up:**
- ACK at K: qr += units, qc -= units (the store is freed only here), seq ← ~seq, lp ← 0 if the message had loss = 1 and lp has stayed 1 since M (3.3). Same-edge rules with CFGA/CFGB and store writes: section 3, Same edge.
- The next message starts at M' ≥ K + 1, with the pin low.
- A rise before O is not an ACK.
- Give-up: after the 3rd send without an ACK, the chip waits for s1(uio6) high, then low. It sends again at the edge after the low sample, and the send count restarts at 1. The data is kept. A busy high during the 3rd send counts as the give-up high: the next send starts at the edge after the first s1(uio6) = 0 sample after an edge ≥ T + 2 (so the resend starts at M' ≥ T + 3).
- Every `CTL` link load resets the send count to 1 (also during give-up: the wait for high, then low, ends).
- An ACK and a `CTL` link load in the same clock: the ACK counts (the message is freed, seq toggles), and the load still restarts the link (the scan starts at 0).
- Seq: one bit for the link, 0 after reset. The first message has seq 0. The host drops a message whose seq equals the last one it took, and still ACKs it.
- `CTL` link load while a message is in flight (disable, new settings, or the same settings): the message stops at once, stays unACKed, and is resent from transfer 1 with the same seq after the quiet time.

**Host rules** (the chip does not check them):
- Drive uio[6] from reset.
- ACK pulse: high ≥ 4 clocks, low ≥ 4 clocks.
- A rise the host drives at or after the row of the last toggle (row T) is read as an ACK. The host must take that message. Busy must be raised before row T.
- Silence limit S_h: drop a partial message after S_h clocks with no toggle, and do not ACK it. W > S_h + 2R.
- A host that raises uio[6] during a message (busy, missed toggles) keeps it high until it has seen no toggle for S_h clocks, resets its position to transfer 1, then lowers it. Otherwise it takes the resend header as data of the old message.

**6.5 Rates** (R = 4): one message = (3 + 2 × count) × R clocks + ACK. Count 1: 20 clocks. Count 32: 268 clocks.

## 7. Pins

Status: The link rows are built (U5).

**Pad priority (no checks):** link > clock hold (any channel) > ch0 > ... > ch7 > core. Selects and values come from flops. Core writes to an owned pad update the core state and show again on release.

| Role | Pins | Rule |
|---|---|---|
| RX DPIN, CPIN, GPIN | ui_in or uio | |
| TX DPIN push-pull | uo or uio | |
| TX DPIN open drain | uio | uo cannot be open drain |
| Controller SCK (loopback) | uio | |
| Link | uo[3:0], uio[7], uio[6] | Fixed (6.1) |
| Load strobes | uio[1:0] | Reserved |

Channels are cleared while !running. They own nothing during the load. HALT does not clear `running`: channels and the link keep running after HALT.

## 8. Examples

Status: built (U9): the examples get their TX data from dmem by `LD` + `PUSH` and send RX data to the host by the link (R = 4, W = 256). The RX Stage 1 listings `uart_duplex.asm`, `spi_duplex.asm`, `spi_target_rx.asm` and `i2c_read.asm` are ported the same way (`test/test_hlink.py`).

I2C controller on three channels: built. No I2C hardware: ch2 makes the clock with WL (section 2), ch1 sends, ch0 receives. SDA uio2, SCL uio3, address 0x50. Tests: `test_i2c_ch.py`.

| Channel | Setup |
|---|---|
| ch2 clock | TX, period, SE = 1, IL = 0, OD, WL, N = 16, LSB first, DPIN SCL. One `PUSH` of 0xAAAA = 9 SCL pulses, then SCL stays low. |
| ch1 data out | TX, CPIN SCL, fall, MSB first, N = 9, OD, IL = 1, LD, B = 17, DPIN SDA. Unit = byte × 2 + 1 to write, 0x1FE (ACK) or 0x1FF (NACK) to read. |
| ch0 data in | RX, CPIN SCL, rise, MSB first, N = 9, NB = 1, DPIN SDA. Bits 8..1 = the byte, bit 0 = the ACK bit. |

- Per byte: `PUSH` the unit to ch1 (the listings queue all units of a frame first), `CTL` start all three, wait the SDA rise + setup time, `PUSH` 0xAAAA to ch2, `WAIT` type E on ch2, `JC` on ch0 bit 0. The core is free while the 9 pulses run.
- START, repeated START and STOP are `PSET` / `REL` by the core. **Rule:** `CTL` stop all three first, else their SCL edges count as bits.
- **Rule:** before START, both lines must read high. The listings check this (also at the repeated START) and `HALT` without driving if one is low.
- **Rule:** after STOP wait at least t_BUF before the next START: 4.7 µs at 100 kHz, 1.3 µs at 400 kHz. The listings make one transfer and do not wait. A loop that starts again at once measured 2,167 ns and 1,033 ns: too short.
- `ch_i2c_write.asm`: address and 2 data bytes. A NACK goes to STOP.
- `ch_i2c_read.asm`: 2 bytes (ACK, NACK), repeated START, 1 byte (NACK), STOP. The received units go to a UART TX (ch3, uo4).
- Both: SCL held low for 65,536 clocks from the ch2 unit: the `WAIT` timeout. The core then holds SCL low for a full low time, releases SCL, then SDA, and halts. The speed is set by three `.equ` constants (100 kHz in the file, 400 kHz in the comment).

I2C target on four channels: built. No I2C hardware. SDA uio2, SCL uio3, address 0x50. Tests: `test_i2c_cht.py`. Listing: `ch_i2c_target.asm`.

| Channel | Setup |
|---|---|
| ch0 watcher | RX, DPIN = CPIN = SDA, either edge, gate SCL high, N = 1, NB = 1. Bit 0 after a unit: 0 = START, 1 = STOP. |
| ch1 address | RX, CPIN SCL, rise, MSB first, NB = 1. N = 8 for the address byte. For a read N = 9: bits 8..1 = the byte, bit 0 = the controller's ACK bit. |
| ch2 data in | RX, CPIN SCL, rise, MSB first, N = 9, NB = 0. Bit 8 = the ACK bit we sent for the byte before, bits 7..0 = the byte. |
| ch3 data out | TX, CPIN SCL, fall, MSB first, N = 9, OD, IL = 1, LD, B = 19, CK (clock hold, set-up 76 clocks). Bit 8 = the ACK slot, bits 7..0 = the byte. |

- STOP: `CTL` stop, clear and flush ch1..ch3, then start ch1 and ch3 with one `CTL`: ready. The queue of ch3 is empty and SCL is high: 9 released bits (START high time, address), no hold. So the next unit of ch3 is due at the ACK bit, and a late core holds SCL there. The START itself starts nothing.
- START when not ready, and repeated START: the same `CTL` in the SCL high time after the START. After the first SCL fall ch3 UR must be 1; if not, it started too late and holds SCL: stop it, no ACK. The same if ch1 has a bit before the first SCL low (type E = 0).
- Ready, and SCL goes low but no START came (stray or recovery pulses, false STOP): stop ch1 and ch3 at once. Without this ch3 can hold SCL for ever: that wait has no timeout. ch0 L = 1 (two events before the core looked): no ACK, start again from the next event.
- Address match, write: start data in (the 8th SCL rise is over), then `PUSH` the ACK unit, so a late core cannot start data in too late. Read: `PUSH` the ACK and the first byte in the SCL low. No match: stop ch3, SDA is not driven.
- Write: one `PUSH` of 0x0FF (ACK, then released) per byte. A lost byte (ch2 L, store full): stop ch3 = NACK. An empty queue is a hold, not a NACK.
- R7 = places left, 32 when ch2 type F = 0 at a START. At no place left the program waits, with SCL held, until F = 0 (the host took all bytes) or about 60,000 clocks (`HOLD` x 2,050 at most, `HOLD` = 29). R7 then stays 0 until F = 0 at a START or a write address: no ACK of our write address before that.
- After an ACK the program waits for a byte (ch2 type D), START / STOP, or the end of the ch3 unit (type E: the byte is over). The byte is over and ch2 has none: ch2 still waits for its restart point after a loss that a late core did not see. NACK of that byte.
- Every `WAIT` inside a transfer has the 65,536-clock timeout, then: stop, no ACK until the next START. The two idle waits have none.
- Read: first unit 0x000 + byte, then 0x100 + byte, two units ahead. On a NACK stop ch3 before the next SCL fall. The listing sends a counter.

Phase 1 delivers assembled and simulated versions of:
1. SPI target, mode 0, full duplex (CS uio2, SCK uio3, MOSI uio4, MISO uio5).
2. SPI target with a core-made dmem-table reply in byte k+1 (`FB` = 1).
3. SPI controller, modes 0 to 3 (SCK as a period TX channel of 0x55/0xAA units, MOSI and MISO clocked from the SCK loopback, CS by `PSET`).
4. SPI target + UART RX/TX at once (UART on period channels with SE).

SPI target: channel settings for the four SPI clock forms (owner 2027-01-02). This is an example of how a program uses the channel settings, not a chip rule; the chip knows no SPI modes. Checked by `test_spi_target_modes` on `ch_spi_target.asm`.

| SPI name | SCK idle | Data sampled on | MODE of the RX and the TX channel (CFGB Rp[7:6]) | CFGB Rp for MSB first, N = 8 |
|---|---|---|---|---|
| mode 0 | low | rise | 01 rise | 0x67 |
| mode 1 | low | fall | 10 fall | 0xA7 |
| mode 2 | high | fall | 10 fall | 0xA7 |
| mode 3 | high | rise | 01 rise | 0x67 |

Both channels get the same value: the RX channel samples on that edge, the TX channel puts bit 0 out at the CS fall and each next bit after that edge (section 5), so the controller has a full SCK period. No `FB` and no `LD`. LSB first: clear Rp[5].

Added later:

5. SPI controller, up to three devices on one bus (`ch_spi_multi.asm`): MISO ch0 to ch2 (one per device), MOSI ch3, SCK ch4, no gates. CS uo4 to uo6 by `PSET`. SCK = 60 MHz / (2 × B × 2^E), B × 2^E ≥ 3, set in the program. The frame list is in the data memory, with a 0 at its end. Each frame: two CS bytes (the pins to pull low, one or two in each byte; one device: the same byte twice), start mask, number of parts, then for each part the "store not empty" index of the MISO channel, the number of bytes and the bytes. Per part: wait for an empty store, queue the bytes, start MOSI and MISO, CS low, LEAD, start SCK, wait for the last SCK unit, LAG, stop. After the last part: CS high, GAP. The rules are in section 1.

### SPI target: rules (owner approved 2027-01-01)

Numbers in clocks of 60 MHz. The rules give no meaning to any byte or bit and there are no modes: what a unit means (address, command, read or write) is the program's.

| No. | Rule |
|---|---|
| T1 | Modes 0 to 3; MSB or LSB first; 8 or 16 bits per unit. Set by program constants. |
| T2 | SCK period ≥ 6 (10 MHz), high ≥ 2, low ≥ 2. No lower speed limit; SCK may pause any time with CS low. |
| T3 | CS fall to the first sampling edge ≥ 5 (MISO shared). |
| T4 | CS stays low ≥ half an SCK period after the last SCK edge. |
| T5 | CS stays high ≥ one SCK period between frames. |
| T6 | The chip drives MISO only while its CS is low. |
| T7 | Traffic with CS high is ignored: no unit, no loss. |
| T8 | CS rises inside a unit: the partial received unit is dropped and the host gets a loss (cause 2) at that place. The partial sent unit is used up and L of the send channel is set; the next frame sends the next queued unit. Whether to send the cut unit again is the program's choice. MISO is released. The next frame is received whole if it starts after the host's ACK (3.4, and the limits in section 1). |
| T9 | Full receive store (32 units): loss (cause 1 inside the chip; the host sees loss = 1 after the 32 stored units). An SPI target cannot make the controller wait. MISO is not affected. |
| T10 | Received units go to the host, in order, with their channel number; or to the core only, where the program reads them. The program's choice per channel. |
| T11 | The chip sends the units the program queued, in order. With nothing queued the unit is at the idle level the program set (IL) and UR is set. The first unit of a frame must be queued before CS falls: the channel edge of its `PUSH` at least one clock before the edge at which the chip sees CS low (the same clock is not promised). For a frame longer than the queue the program refills it while the frame runs: a `PUSH` to a full queue waits (2.1). A program that must act on a cut cannot sit in a waiting `PUSH`: it does a `WAIT` (room in the queue, or gate inactive) before each `PUSH`, then reads L. |
| T12 | The program may use a received unit for a later unit it sends, or store it in the data memory. For the very next unit: SCK high of the last bit ≥ 10 and SCK low ≥ 5 (about 4 MHz). With one unit in between, T2 holds. |
| T13 | Several targets in one chip: each CS has its own channels and data. Both CS low at once is the controller's mistake: the lower channel number has the MISO pin, both receive, and the other's send units for that frame are used up unseen. |

## 9. Phase 1 test plan (channels + SPI)

Status: built (U9, U10). The RXPHASE1 checks are in section 10.

Each test checks exact edges, uses non-reset data, and states its failure reason.
- **Channel:** CFGA/CFGB fields and clear. Every MODE. N = 1, 7, 8, 9, 15, 16. CK (CFGB Rp[4]) = 1 is ignored where it does not apply. LSB/MSB first. Seen width 1 and 2 at every phase. Gate on/off, CTL stop drops the bits of a unit not done, edge in the gate-change clock. TX launch timing, PD, FB, underrun. Period lattice; one CTL starts three channels aligned. RX period B = 6, 8, 255, 0 and B = 32,768; relock with a sender ±2% off. Flush.
- **Ops:** WAIT every type, both masks, every timeout exact, WTO, wake latency, stream stop. JC all 32 indices, Plan B visibility rule, index 31. RCV and PUSH every byte index (b = 2, 3: RCV reads 0, PUSH does not change the data). JC 16..22 read 0 with unit 0xFFFF.
- **Pads:** every priority pair on uo and uio. OD on uio. OD on uo is push-pull. Nothing driven before start.
- **SPI:** target modes 0 to 3, full duplex, ±1 clock skew per pin: 6T passes, 5T passes without skew, fails with SCK 1 clock late and is only reported with the other skews, 4T expected failure (MISO one sample late). CS lead 5 passes, 4 and 3 fail (shared; seen only if bit 0 differs from the pad: IL at lead 4, not driven at lead 3); PD passes. CS rise mid-byte gives a loss (cause 2) and releases MISO. Foreign CS traffic ignored. FB core reply in byte k+1 at SCK high ≥ 10. Controller modes 0 to 3: B = 3 passes, B = 2 expected setup failure. Two SPI targets and the host at once. Controller with three devices: each device gets only its own bytes, the host gets the replies per channel, the CS rules of section 1, frames over 32 bytes, a slow host, a broadcast to several devices, 5 MHz to 100 kHz.
- **Regression:** every existing test and listing passes unchanged, except the tests that RXPHASE1 makes obsolete: the old link tests of test_hlink.py and the RX Stage 1 tests of test_rx.py (removed ops); in test_chan.py test_rx_gate_partial (becomes a loss), test_fifo_full_flush, test_txq_port_drop (now test_txq_port_wait), test_ctl_restart_and_clear and test_cfg_clear_running (drop becomes a stall; L of a TX channel now comes from a cut unit), test_store_queue_full (on the push link), test_chstat_loss_empty_queue (removed), test_pad_priority_link_hcfg (now test_pad_priority_link); in test_spi_ch.py every READ/WRITE use (now dmem and the push link) and test_spi_target_partial_and_foreign (becomes a loss).

Phase 1 files: `src/chan.sv` (one channel), `src/chans.sv` (channels, queues, staging, pad overlay), `src/chstore.sv`, `src/hlink.sv` (new, host link), `src/datapath.sv` (`PUSH` stall), `test/chtb.py` (bench and host model), `test/test_chan.py` (Channel, Store, Ops, Pads), `test/test_spi_ch.py` (SPI and the section 8 listings `asm/examples/ch_spi_target.asm`, `ch_spi_fb_reply.asm`, `ch_spi_controller.asm`, `ch_spi_uart.asm`). The response slot (RS, RV, RB) is removed. Its CFGB bits Rd[2] and Rd[3] are now WL and LD (section 2).

Phase 2: UART on channels. I2C controller and target: programs on channels (section 8).

## 10. RXPHASE1 acceptance checks

Status: built (U1 to U10).

R = 4, W = 256 unless stated. The bench drives the host (U10). Each expected edge comes from this file, not from the RTL.

| # | Check |
|---|---|
| 1 | Store holds 0x41 on ch1, seq 0: P1 = M+1 0001, P2 = M+5 0000, P3 = M+9 0001, P4 = M+13 0001, P5 = M+17 0100. Toggles at P_i + 2. T = M+19. |
| 2 | Same, ACK rise at e0 = M+25: K = M+28, seq 1, qc(ch1) = 0, no message before K+1. |
| 3 | No ACK: resends at M+277 and M+554, identical, then nothing for 10,000 clocks. Pin high 4 clocks then low: the 4th send starts at the edge after the low sample. |
| 4 | Busy: pin high from M+10 to M+40. The message still goes to its last transfer, is not taken, and opens no ACK window. The resend starts at the edge after the first s1 = 0 sample after an edge ≥ T+2 (M' ≥ T+3), same seq. The bench drives the pin with a fixed phase and the test states the one exact resend edge it computes from section 5. |
| 5 | Rise seen at exactly S = O + W: ACK, no resend. |
| 6 | Pin high at the start decision: no start for 10,000 clocks. Pin low: M = next edge. |
| 7 | A 1-clock pulse in the window is always seen (RTL sim). Shorter is not modeled. |
| 8 | SPI 10 MHz, 8-bit, host busy, 40 units: loss = 1, count = 32, bytes 1..32. Units 33..40 ignored. After the ACK, the first CS fall restarts. The next frame has loss = 0. |
| 9 | CS rises with k = 5 after 3 good units: loss = 1, count = 3. CS rise in the same sample as the 8th edge: loss. |
| 10 | UART stop bit at ~IL: no unit, loss = 1. Restart only after (N+2) × B of IL plus a start edge. With no gaps: never restarts. |
| 11 | Start glitch of B/4: no unit, no loss. |
| 12 | Loss on ch2 and ch5 in the same clock, qc = 0, scan at 0 after reset: two count-0 loss-1 messages, ch2 then ch5. |
| 13 | Loss while a ch1 message is in flight: that message has loss = 0; the next ch1 message has loss = 1. |
| 14 | Store full and ACK in the same clock (X+1 = K): the unit is written at X + 2 + j, no loss. |
| 15 | N = 12, unit 0xABC: 2 bytes, nibbles C, B, A, 0. N = 16 with 17 units: messages of 16 units (32 bytes) and 1 unit. |
| 16 | TX queue full (34), pop at E: the entry of the stalled `PUSH` enters at E + 2 (j = 0), and at E + 2 + j with refills of other channels granted ahead. |
| 17 | "HELLO!" + 30 bytes, UART 1 Mbaud: all 36 in order, UR = 0. |
| 18 | `PUSH` to the full queue of a stopped channel, behind `WAIT` D with timeout 4,096: WTO = 1, no stall. |
| 19 | Flush with a read in flight: the read data is discarded, count = 0 from C. |
| 20 | CFGB on ch1 during its message, with 5 unsent units: the message does not change, the ACK frees it, then a count-0 loss-1 message. |
| 21 | `CTL` link load disable in the middle of a message, link load enable at C: M ≥ C + 257, same seq. |
| 22 | B = 195 << 5 at 9,600 baud, sender ±2%: all bytes good. CFGB with E = 0: old listings bit-exact. |
| 23 | NB = 1 overrun: L = 1, slot 0 = newest, no store write, no message. |
| 24 | Every round-3 item in [rxphase1.md](rxphase1.md) section 9 that still applies, each as its own test with a failing mutation run. |
| 25 | RX bound: every channel sends a burst of 30 units, all 8 finish on the same edge each time, units 10 clocks apart, the host ACKs at once: no loss. Required failing run: the same with 9-clock units gives a cause 4 loss, reported. |
| 26 | Refill bound: 8 TX channels, all queues full, pops on one edge, 10-clock units: UR = 0 in period mode and in clock mode N = 1 (one shared CPIN). Failing runs: period mode with 7-clock units: UR = 1. Clock mode N = 1 with 9-clock units: ch7 UR = 1 at E + 18, data correct, L = 0. |
| 27 | rq path for an ungated channel: `CTL` start during ls, restart at the ACK. |
| 28 | NB = 1, causes 2 and 3: L = 1, the channel does not stop, no unit. |
| 29 | Loss message with qc above the limit: bpu = 2, qc = 18: messages of 16, 2 units, loss = 1 only on the last. |
| 30 | `WAIT` D, E, F at count 34. |
| 31 | lp = 1 with pv = 1: not ready. |
| 32 | uio[7] = 0 and oe = 0 before enable. |
| 33 | B = 32,768. |
| 34 | `CTL` link load field decode, reserved bits included. |
| 35 | CFGA/CFGB at C = M: f counts the message (3.5). |
| 36 | Flush at the grant edge C: the read data is discarded, the read pointer is reset. |
| 37 | Peek with empty flops while a refill lands. |
| 38 | Busy at T (section 5, Busy). |
| 39 | CFGB to TX with unsent units: units dropped, lp = 0, ls = 0, no loss message. Same with an ACK at the same edge. |
| 40 | One `CTL` with channel start and link enable. |
