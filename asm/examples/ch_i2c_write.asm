# I2C controller write on three channels: address 0x50, data 0xB1, 0x3E, then STOP.
#
# SDA uio2 (10), SCL uio3 (11), external pull-ups on both.
# ch2 clock:    period TX, start bit, IL = 0, open drain, WL (waits while SCL is held low), LSB first.
#               One unit 0xAAAA = 9 SCL pulses. SCL then stays low until the next unit.
# ch1 data out: TX, launches on the SCL fall, MSB first, N = 9, open drain, IL = 1. Launch delay (LD, B = 17):
#               SDA changes 20 clocks (333 ns) after the SCL fall at the pin.
# ch0 data in:  RX, samples on the SCL rise, MSB first, N = 9, core only (NB).
# A unit is 9 bits: the byte, then the ACK bit. We send ACK bit 1 (released), so the unit is
# byte x 2 + 1. The received unit has the target's ACK in bit 0 (0 = ACK).
# START and STOP are core PSET / REL while the channels are stopped.
# A NACK (address or data) goes to STOP. SCL held low: the WAIT timeout (65,536 clocks from the
# SCL unit) ends the transfer, both lines are released.
# SDA or SCL low before START: HALT, nothing is driven. SDA stuck low later reads as an ACK.
#
# SCL low = B clocks. SCL high = B + 3 clocks, measured from the high level at the pin.
# Speed at 60 MHz:   100 kHz          400 kHz
#   BM, BE           75, 0x44         79, 0x04    B = BM << BE[7:5] = 300 or 79. BE[2] = WL.
#   T                150              40          START / STOP hold = 2 x T, data setup = T
.equ BM, 75
.equ BE, 0x44
.equ T, 150
.equ SDA, 0xAA
.equ SCL, 0xBB
# Units, low byte and bit 8: 0xA0 -> 0x141, 0xB1 -> 0x163, 0x3E -> 0x07D
.equ ADR_L, 0x41
.equ ADR_H, 1
.equ D1_L, 0x63
.equ D1_H, 1
.equ D2_L, 0x7D
.equ D2_H, 0
.equ UNITS, 3

    LDI  R1, 0xBA        # CPIN SCL, DPIN SDA
    LDI  R2, 0x00        # ch0
    LDI  R3, 17          # ch1: B = 17, SDA changes 16 clocks later (LD). ch0: not used
    CFGA R1, R2, R3
    LDI  R2, 0x20        # ch1
    CFGA R1, R2, R3
    LDI  R1, 0x0B        # DPIN SCL
    LDI  R2, 0x40        # ch2
    LDI  R3, BM
    CFGA R1, R2, R3
    LDI  R1, 0x68        # rise, MSB first, N = 9
    LDI  R2, 0x00        # ch0, RX
    LDI  R3, 0x01        # NB
    CFGB R1, R2, R3
    LDI  R1, 0xA8        # fall, MSB first, N = 9
    LDI  R2, 0x39        # ch1, OD, IL = 1, TX
    LDI  R3, 0x08        # LD (launch delay)
    CFGB R1, R2, R3
    LDI  R1, 0x0F        # period, LSB first, N = 16
    LDI  R2, 0x55        # ch2, OD, IL = 0, SE, TX
    LDI  R3, BE
    CFGB R1, R2, R3

    LDI  R4, ADR_L       # all units into the ch1 queue
    PUSH 1, R4, 0, 0
    LDI  R4, ADR_H
    PUSH 1, R4, 1, 1
    LDI  R4, D1_L
    PUSH 1, R4, 0, 0
    LDI  R4, D1_H
    PUSH 1, R4, 1, 1
    LDI  R4, D2_L
    PUSH 1, R4, 0, 0
    LDI  R4, D2_H
    PUSH 1, R4, 1, 1

    LDI  R0, 0xC9        # WAIT: type E, timeout 65,536
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, T
    LDI  R5, 1           # CTL start
    LDI  R6, 0x07        # ch0, ch1, ch2
    LDI  R7, UNITS
    JL   R1, busy        # SDA or SCL low: a line is stuck, drive nothing
    JL   R2, busy
    PSET R1, 0, R3       # START
    PSET R1, 0, R3
    PSET R2, 0, R3

byte:
    CTL  R6, R5          # start: ch1 puts the first bit on SDA, ch2 holds SCL low
    PSET R2, 0, R3       # data setup time
    LDI  R4, 0xAA
    PUSH 2, R4, 0, 0
    PUSH 2, R4, 1, 1     # 9 SCL pulses
    LDI  R4, 0x04
    WAIT R4, R4, R0      # until ch2 is done
    LDI  R4, 30
    JC   R4, in_time     # WTO = 0
    LDI  R4, 0x0A        # SCL stuck low: stop, flush, the core holds SDA and SCL low
    CTL  R6, R4
    PSET R2, 0, R3       # full SCL low time: the target can let go of SCL just now
    PSET R2, 0, R3
    REL  R2, R3          # release both lines, SCL first (a STOP if the bus is free)
    REL  R2, R3
    REL  R2, R3
    REL  R1, R3
busy:
    HALT
in_time:
    LDI  R4, 0x00
    JC   R4, acked       # ch0 bit 0 = the ACK bit
    LDI  R7, 1           # NACK: this was the last unit
acked:
    DJNZ R7, byte

    LDI  R4, 0x0A        # STOP: stop and flush, the core holds SDA and SCL low again
    CTL  R6, R4
    PSET R2, 0, R3
    REL  R2, R3
stop:
    JL   R2, stop
    REL  R2, R3
    REL  R2, R3
    REL  R1, R3
    HALT
