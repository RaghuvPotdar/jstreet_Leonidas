# I2C target at 7-bit address 0x50, multi-byte write.
# Write 0xA0, D1..DN: the target ACKs the address and each data byte. Each
# data byte goes to the host by the push link (docs/channels.md section 6:
# uo[3:0], uio7, uio6). STOP or a repeated START ends the write. After a
# repeated START the target decodes the next address. An address mismatch or
# a read (0xA1) gets no ACK and the target goes back to idle. The target
# never drives high and never stretches SCL.
#
# ch0 RX on SDA, samples on the SCL rise, 8 bits MSB first: each byte is the
# wire byte. The core starts (restarts) ch0 in the SCL low after each ACK
# clock, so the ACK bit is never in a unit, and stops it in idle and at a
# repeated START (the bits of a byte not done are dropped, not a loss).
#
# The core decodes the address and finds START, STOP and the ACK slots.
# Bit 7 of each byte: wait for the SCL rise, then poll SCL and SDA while SCL
# is high. SCL falls first: data bit. SDA changes and SCL is still high
# after it: STOP (rise) or repeated START (fall). The SCL check after the SDA
# change lets the controller change SDA on the SCL fall (hold time 0).
# Bits 6..0: INW SCL rise, INW fall.
#
# SDA = uio2, SCL = uio3. Program rules: the controller changes SDA only while
# SCL is low, except at START, repeated START and STOP.
#
# Host rule: a full store does not NACK. The target ACKs every byte; a unit
# that finds the store full (32 bytes) is lost and the link reports the loss.
# After the host ACK the channel restarts at the next byte (CTL start, 3.4).
.equ SDA, 0xAA
.equ SCL, 0xBB
.equ Z, 0x88

    LDI  R0, 0
    LDI  R3, 0
    LDI  R1, 0xBA        # CPIN SCL (11), DPIN SDA (10)
    CFGA R1, R0, R3      # ch0
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    CFGB R1, R0, R3      # ch0 RX
    LDI  R1, 0x40        # link load
    LDI  R2, 0x08        # link on, R = 4, W = 256
    CTL  R0, R1, R2
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, 1           # also: ch0 mask, CTL start
    LDI  R5, 2           # CTL stop
    LDI  R7, Z

idle:
    CTL  R3, R5          # stop ch0
wt:                       # START: SDA falls while SCL is high
    JL   R1, wt
    JL   R2, wt
sw:
    JL   R2, wt
    JL   R1, start
    JL   R7, sw

start:                      # SCL falls after START. Poll, not INW: SCL can be low already
    CTL  R3, R5             # stop ch0 (repeated START)
sl:
    JL   R2, s0
    JL   R7, sl
s0:
    INW  R2, R6, R3         # bit 7 = 1
    JL   R1, idle
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 6 = 0
    JL   R1, b6
    JL   R7, idle
b6:
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 5 = 1
    JL   R1, idle
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 4 = 0
    JL   R1, b4
    JL   R7, idle
b4:
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 3 = 0
    JL   R1, b3
    JL   R7, idle
b3:
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 2 = 0
    JL   R1, b2
    JL   R7, idle
b2:
    INW  R2, R6, R3
    INW  R2, R6, R3         # bit 1 = 0
    JL   R1, b1
    JL   R7, idle
b1:
    INW  R2, R6, R3
    INW  R2, R6, R3         # R/W: 0 = write
    JL   R1, write
    JL   R7, idle           # read: no ACK

write:
    INW  R2, R6, R3
    PSET R1, 0, R3          # ACK address
ack:
    INW  R2, R6, R3
    INW  R2, R6, R3
    REL  R1, R3
    CTL  R3, R3             # (re)start ch0: the next 8 SCL rises are a data byte
    INW  R2, R6, R3         # SCL rise: bit 7, STOP or repeated START
    JL   R1, lo
hi:
    JL   R2, more           # SCL fell: data bit 1
    JL   R1, hsda
    JL   R7, hi
hsda:                       # SDA fell. SCL still high after it: repeated START
    JL   R2, more           # SCL fell first: data hold of 0, not a START
    JL   R7, start
lo:
    JL   R2, more           # SCL fell: data bit 0
    JL   R1, lo
    JL   R2, more           # SDA rose after SCL fell: data hold of 0, not a STOP
    JL   R7, idle           # SDA rose with SCL high: STOP
more:
    LDI  R4, 7
d:
    INW  R2, R6, R3
    INW  R2, R6, R3
    DJNZ R4, d
    PSET R1, 0, R3          # ACK data
    JL   R7, ack
