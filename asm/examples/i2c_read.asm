# I2C controller read from 7-bit address 0x50 (0xA1 on the wire).
# START, address, read byte 1 (ACK), read byte 2 (NACK), repeated START,
# address again, read byte 3 (NACK), STOP.
# SDA = uio2, SCL = uio3, external pull-ups. The core drives SCL: PSET only
# drives low, REL releases. After each SCL release the core polls SCL
# (stretch). START, repeated START, STOP and the ACK bits are core PSET/REL.
# ch1 TX, open drain on SDA, launches on the SCL fall, MSB first: sends the
# address. Activation puts bit 7 on SDA while SCL is low. After the 8th fall
# it releases SDA (IL = 1) for the target ACK.
# ch0 RX on SDA, samples on the SCL rise, MSB first: the core starts it
# before a read byte and stops it before the ACK clock. Each byte goes to the
# host by the push link (docs/channels.md section 6: uo[3:0], uio7, uio6).
.equ SDA, 0xAA
.equ SCL, 0xBB
.equ SETUP, 4
.equ PHASE, 8
.equ POLL, 1
.equ ADDR, 0xA1

    LDI  R0, 0
    LDI  R3, 0
    LDI  R1, 0xBA        # CPIN SCL (11), DPIN SDA (10)
    CFGA R1, R0, R3      # ch0
    LDI  R2, 0x20
    CFGA R1, R2, R3      # ch1
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    CFGB R1, R0, R3      # ch0 RX
    LDI  R1, 0xA7        # MODE fall, MSB first, N = 8
    LDI  R2, 0x39        # ch1, OD, IL = 1, TX
    CFGB R1, R2, R3
    LDI  R1, 0x40        # link load
    LDI  R2, 0x08        # link on, R = 4, W = 256
    CTL  R0, R1, R2
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, SETUP
    LDI  R4, PHASE
    LDI  R5, POLL        # also: ch0 mask, CTL start
    LDI  R7, 2           # ch1 mask, CTL stop
    LDI  R0, ADDR
    PSET R1, 0, R4       # START
    PSET R2, 0, R4
    PUSH 1, R0, 0, 1
    CTL  R7, R5          # start ch1: address bit 7 on SDA
    REL  R1, R3          # core SDA state: released (ch1 owns the pad)

    LDI  R6, 8
abit:
    REL  R2, R5
apoll:
    JL   R2, apoll
    REL  R2, R4
    PSET R2, 0, R4       # SCL fall: ch1 sends the next bit
    DJNZ R6, abit
    CTL  R7, R7          # stop ch1 (SDA released after the 8th fall)
    REL  R2, R5          # target ACK?
akp:
    JL   R2, akp
    JL   R1, acked
    PSET R2, 0, R4       # NACK: STOP
    PSET R1, 0, R3
    REL  R2, R4
    REL  R1, R3
    HALT

acked:
    PSET R2, 0, R4
    CTL  R5, R5          # start ch0: the next 8 SCL rises are byte 1
    LDI  R6, 8
r1:
    REL  R2, R5
r1p:
    JL   R2, r1p
    REL  R2, R4          # SCL high for PHASE clocks
    PSET R2, 0, R4
    DJNZ R6, r1
    CTL  R5, R7          # stop ch0 before the ACK clock
    PSET R1, 0, R3       # ACK byte 1
    REL  R2, R5
k1p:
    JL   R2, k1p
    REL  R2, R4
    PSET R2, 0, R4
    REL  R1, R3

    CTL  R5, R5          # byte 2
    LDI  R6, 8
r2:
    REL  R2, R5
r2p:
    JL   R2, r2p
    REL  R2, R4
    PSET R2, 0, R4
    DJNZ R6, r2
    CTL  R5, R7
    REL  R2, R5          # NACK byte 2 (SDA stays released)
k2p:
    JL   R2, k2p
    REL  R2, R4
    PSET R2, 0, R4

    REL  R1, R3          # repeated START
    REL  R2, R5
srp:
    JL   R2, srp
    REL  R2, R4
    PSET R1, 0, R4
    PSET R2, 0, R4
    PUSH 1, R0, 0, 1
    CTL  R7, R5
    REL  R1, R3
    LDI  R6, 8
a2bit:
    REL  R2, R5
a2p:
    JL   R2, a2p
    REL  R2, R4
    PSET R2, 0, R4
    DJNZ R6, a2bit
    CTL  R7, R7
    REL  R2, R5
a2k:
    JL   R2, a2k
    JL   R1, acked2
    PSET R2, 0, R4
    PSET R1, 0, R3
    REL  R2, R4
    REL  R1, R3
    HALT

acked2:
    PSET R2, 0, R4
    CTL  R5, R5          # byte 3
    LDI  R6, 8
r3:
    REL  R2, R5
r3p:
    JL   R2, r3p
    REL  R2, R4
    PSET R2, 0, R4
    DJNZ R6, r3
    CTL  R5, R7
    REL  R2, R5          # NACK byte 3
k3p:
    JL   R2, k3p
    REL  R2, R4
    PSET R2, 0, R4

    PSET R1, 0, R3       # STOP
    REL  R2, R5
stp:
    JL   R2, stp
    REL  R2, R4
    REL  R1, R3
    HALT
