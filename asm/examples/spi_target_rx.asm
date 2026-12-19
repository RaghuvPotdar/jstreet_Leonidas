# SPI target, mode 0 (CPOL=0, CPHA=0), receive only, MSB first.
# The controller changes MOSI on the SCK fall. The target samples MOSI
# after the SCK rise and CAPs each byte into the RX FIFO. MISO is never
# driven. The host reads the bytes with the pull handshake.
#
# Speed comes from fetch streaming (docs/isa.md, Fetch): after the Rd=2
# primer, every op here (JL taken or not, IN Rd=1, CAP) issues in its own
# clock, so a JL polls a pin once per clock. Do not add INW, LD, HALT, a
# timed op with Rd >= 3, or a timed op with Rd=2 followed by a timed op:
# each one stops the stream (docs/isa.md, Streaming).
#
# Per bit: wK: JL SCK,wK loops while SCK is low. SCK high: IN MOSI (Rd=1)
# samples at once. fK: four JL SCK (exit on low) and a back jump. Bit 7:
# one JL on CS after the IN. CS low: our byte. CS high: the rise is not for
# this target: fall into idle, a fall chain like f7 (same phase), so the
# next rise is caught as after our own bit 7. Bit 0: CAP after the IN. CS is
# read only there, once per byte.
#
# CS=uio2, SCK=uio3, MOSI=uio4. Z=uio0 reads low (loader idle): JL Z always
# jumps. IN shifts LSB first: each FIFO byte is the wire byte bit-reversed
# (0xB1 on the wire is 0x8D in the FIFO). Host pins (HCFG): data uo0..uo7,
# n=8. Strobe pin 15. Request uio6.
#
# Limits, measured in the cocotb sweep (pass at the limit, fail at limit-1),
# in clocks seen by the 2-flop sync. 1 clock = 16.667 ns at 60 MHz.
#   SCK high >= 2. SCK low >= 2. Byte boundary low >= 2.
#   Low 1 also works unless the fall is first seen on the back-jump clock
#   of the chain: high mod 5 = 1 fails on bits 6..1, high mod 5 = 2 on bits
#   7 and 0 (high 2..5 and 3..6 are safe). Fastest byte: 26 clocks.
#   CS fall to the first SCK rise >= -1 (the rise may come first; MOSI must
#   hold bit 7 when the IN samples). MOSI set 2 clocks early: >= -2 (the CS
#   read). This holds when the program waits in w7: after a whole byte of
#   ours, or after the load. A compliant mode 0 controller has lead > 0, so
#   this is margin, not a limit.
#   After another target's byte (CS high at its bit 7 rise), the target is
#   in idle with the phase of f7: its last SCK fall to our first rise >= 2,
#   or 1 unless that fall is first seen on the chain's back-jump clock (the
#   bit 7 rule; commonly: its last high mod 5 = 2).
#   The CS high time between frames has no limit.
# The sync can see an edge 1 clock late: real SCK high >= 3 (50 ns), low
# >= 2 with high 3, else >= 3; CS fall to first rise >= 0 (>= -1 with MOSI
# early); another target's last fall to our first rise >= 3 (2 unless its
# last high mod 5 = 1). 60 MHz / (3 + 2) = 12 MHz SCK; 50% duty 10 MHz.
#
# Host rules: whole bytes only. A CS rise in a byte is not seen: the bits
# of the next frame complete that byte. Alignment comes back when a byte
# starts with CS high (that byte is dropped), or a frame ends on the
# target's byte boundary. A full FIFO drops the byte and
# sets rx_ovf (no NACK in SPI). Each SCK edge counts: a glitch on SCK is a
# bit. Another target's traffic: CS must rise no later than 2 clocks after
# its first SCK rise (1 with skew). Start: the program waits in w7 30 clocks
# after the load (18 after the strobe pad turns on). SCK rises with CS low
# before that are lost: the target slips. 8 SCK pulses with CS high realign
# it (the first ones complete one junk byte). SCK traffic with CS high adds
# no byte at any time; our next frame must then keep the gap rule above.
# Keep uio0 low: with uio0 high every JL Z falls through (misalignment);
# the one in the last word runs into unloaded imem (undefined on silicon).
.equ CS,   0xAA
.equ SCK,  0xBB
.equ MOSI, 0xCC
.equ Z,    0x88

    LDI  R1, 0xFF
    LDI  R2, 0x00
    LDI  R3, 0xF6
    HCFG R1, R2, R3
    LDI  R1, CS
    LDI  R2, SCK
    LDI  R5, MOSI
    LDI  R7, Z
    LDI  R3, 2
    LDI  R4, 1
    LDI  R6, 0
    IN   R6, R6, R3         # primer: Rd=2 on uo0 (listen only) starts the stream
    JL   R7, idle           # after the load: wait for SCK low first
w7:
    JL   R2, w7             # bit 7: wait for the SCK rise
    IN   R5, R0, R4
    JL   R1, f7             # CS low at the bit 7 rise: our byte
idle:                       # CS high: not for this target. Same chain and phase as f7
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R7, idle
f7:
    JL   R2, w6
    JL   R2, w6
    JL   R2, w6
    JL   R2, w6
    JL   R7, f7
w6:
    JL   R2, w6             # bit 6: wait for the SCK rise
    IN   R5, R0, R4
f6:
    JL   R2, w5
    JL   R2, w5
    JL   R2, w5
    JL   R2, w5
    JL   R7, f6
w5:
    JL   R2, w5             # bit 5: wait for the SCK rise
    IN   R5, R0, R4
f5:
    JL   R2, w4
    JL   R2, w4
    JL   R2, w4
    JL   R2, w4
    JL   R7, f5
w4:
    JL   R2, w4             # bit 4: wait for the SCK rise
    IN   R5, R0, R4
f4:
    JL   R2, w3
    JL   R2, w3
    JL   R2, w3
    JL   R2, w3
    JL   R7, f4
w3:
    JL   R2, w3             # bit 3: wait for the SCK rise
    IN   R5, R0, R4
f3:
    JL   R2, w2
    JL   R2, w2
    JL   R2, w2
    JL   R2, w2
    JL   R7, f3
w2:
    JL   R2, w2             # bit 2: wait for the SCK rise
    IN   R5, R0, R4
f2:
    JL   R2, w1
    JL   R2, w1
    JL   R2, w1
    JL   R2, w1
    JL   R7, f2
w1:
    JL   R2, w1             # bit 1: wait for the SCK rise
    IN   R5, R0, R4
f1:
    JL   R2, w0
    JL   R2, w0
    JL   R2, w0
    JL   R2, w0
    JL   R7, f1
w0:
    JL   R2, w0             # bit 0: wait for the SCK rise
    IN   R5, R0, R4
    CAP  R0
f0:
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R2, w7
    JL   R7, f0
