# I2C target at 7-bit address 0x50, multi-byte write.
# Write 0xA0, D1..DN: the target ACKs the address and each data byte, and
# CAPs each byte into the RX FIFO. The host reads the bytes with the pull
# handshake. STOP or a repeated START ends the write. After a repeated
# START the target decodes the next address. An address mismatch or a
# read (0xA1) gets no ACK and the target goes back to idle. The target
# never drives high and never stretches SCL.
#
# Bit 7 of each byte: sample SDA at the SCL rise. Then poll SCL and SDA
# while SCL is high. SCL falls first: data bit. SDA changes and SCL is
# still high after it: STOP (rise) or repeated START (fall). The SCL check
# after the SDA change lets the controller change SDA on the SCL fall
# (hold time 0). Bits 6..0: INW SCL rise, IN, INW fall.
#
# SDA=uio2, SCL=uio3. IN shifts LSB first: each FIFO byte is the wire byte
# bit-reversed. Host pins (HCFG): data uo0..uo7, n=8. Strobe pin 15.
# Request uio6. Program rules: the controller changes SDA only while SCL
# is low, except at START, repeated START and STOP. Measured in the cocotb
# model: SCL low >= 11 clocks, SCL high >= 10 clocks (repeated START SDA
# fall at mid-high). 400 kHz at 60 MHz is 75/75.
#
# Host rule: a full FIFO does not NACK. The target ACKs every byte; a CAP
# into a full FIFO (256 bytes) drops the byte and sets rx_ovf. Drain fast
# enough. rx_ovf = 1 means data was lost.
.equ SDA, 0xAA
.equ SCL, 0xBB
.equ Z, 0x88

    LDI  R1, 0xFF
    LDI  R2, 0x00
    LDI  R3, 0xF6
    HCFG R1, R2, R3
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, 1
    LDI  R7, Z

idle:                       # START: SDA falls while SCL is high
    JL   R1, idle
    JL   R2, idle
sw:
    JL   R2, idle
    JL   R1, start
    JL   R7, sw

start:                      # SCL falls after START. Poll, not INW: SCL can be low already
    JL   R2, s0
    JL   R7, start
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
    INW  R2, R6, R3         # SCL rise: bit 7, STOP or repeated START
    IN   R1, R0, R3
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
    IN   R1, R0, R3
    INW  R2, R6, R3
    DJNZ R4, d
    CAP  R0
    PSET R1, 0, R3          # ACK data
    JL   R7, ack
