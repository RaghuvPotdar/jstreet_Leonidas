# I2C target at 7-bit address 0x50 with a live host reply.
# Write 0xA0, D: the target ACKs and D goes to the host by the push link
# (docs/channels.md section 6: uo[3:0], uio7, uio6). Then repeated START,
# read 0xA1: the target ACKs and stretches SCL until the reply is there. The
# host sends the reply on ch2. ch1 sends it on SDA, MSB first, one bit per SCL
# fall. After 8 bits SDA is released for the controller ACK/NACK.
# If the reply does not come within 4,096 clocks, the reply is 0xFF.
# Address mismatch: no ACK, back to idle. The target never drives high.
#
# ch0 RX on SDA, samples on the SCL rise, 8 bits MSB first: D. The core starts
#     it in the SCL low after the address ACK and stops it in idle.
# ch1 TX on SDA, open drain, launches on the SCL fall, MSB first, IL = 1. The
#     core starts it with SCL held low (bit 7 on SDA), and stops it after the
#     8th fall.
# ch2 RX from the host, core only (NB = 1): data ui_in[0], clock ui_in[1],
#     either edge, 8 bits MSB first. Host: put a bit on ui_in[0], then toggle
#     ui_in[1]; each level >= 2 clocks.
#
# SDA = uio2, SCL = uio3. Program rules: the controller changes SDA only
# while SCL is low, except at START, repeated START and STOP. Host rule: one
# reply of 8 bits for each D, sent before the timeout or not at all.
.equ SDA, 0xAA
.equ SCL, 0xBB
.equ Z, 0x88

    LDI  R0, 0
    LDI  R3, 0
    LDI  R1, 0xBA        # CPIN SCL (11), DPIN SDA (10)
    CFGA R1, R0, R3      # ch0
    LDI  R2, 0x20
    CFGA R1, R2, R3      # ch1
    LDI  R1, 0x10        # CPIN ui_in1, DPIN ui_in0
    LDI  R2, 0x40
    CFGA R1, R2, R3      # ch2
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    CFGB R1, R0, R3      # ch0 RX
    LDI  R1, 0xE7        # MODE either edge, MSB first, N = 8
    LDI  R3, 0x01        # NB = 1
    CFGB R1, R2, R3      # ch2 RX, core only
    LDI  R1, 0xA7        # MODE fall, MSB first, N = 8
    LDI  R2, 0x39        # ch1, OD, IL = 1, TX
    LDI  R3, 0
    CFGB R1, R2, R3
    LDI  R1, 0x04        # ch2
    LDI  R2, 0x41        # start, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, 1           # also: ch0 mask, CTL start
    LDI  R5, 2           # also: ch1 mask, CTL stop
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

start:
    INW  R2, R6, R3         # SCL falls after START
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
    INW  R2, R6, R3         # R/W
    JL   R1, write
                            # read: ACK, stretch, wait for the host reply
    INW  R2, R6, R3
    PSET R1, 0, R3
    INW  R2, R6, R3
    INW  R2, R6, R3
    PSET R2, 0, R3          # hold SCL low
    REL  R1, R3
    LDI  R4, 0x04           # WAIT mask: ch2
    LDI  R6, 0x80           # type D (uv), timeout 4,096 clocks
    WAIT R4, R0, R6
    LDI  R4, 0xFF           # timeout: reply 0xFF
    LDI  R6, 0x1E           # JC index 30: WTO
    JC   R6, got            # WTO = 0: the reply is there
    JL   R7, send
got:
    RCV  R4, 2, 0
send:
    PUSH 1, R4, 0, 1
    CTL  R5, R3             # start ch1: bit 7 on SDA while SCL is still low
    LDI  R4, 8
    REL  R2, R3             # release SCL
tb:
    JL   R2, tb             # wait for SCL high, then for the fall
    INW  R2, R6, R3         # ch1 sends bits 6..0; after the 8th fall it releases SDA
    DJNZ R4, tb
    CTL  R5, R5             # stop ch1
    INW  R2, R6, R3         # controller ACK/NACK clock
    INW  R2, R6, R3
    JL   R7, idle

write:
    INW  R2, R6, R3
    PSET R1, 0, R3          # ACK address
    INW  R2, R6, R3
    INW  R2, R6, R3
    REL  R1, R3
    CTL  R3, R3             # start ch0: the next 8 SCL rises are D
    LDI  R4, 8
d:
    INW  R2, R6, R3
    INW  R2, R6, R3
    DJNZ R4, d
    PSET R1, 0, R3          # ACK data
    INW  R2, R6, R3
    INW  R2, R6, R3
    REL  R1, R3
    JL   R7, idle
