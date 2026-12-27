# I2C controller read on three channels, address 0x50: START, 0xA1, 2 bytes (ACK, NACK),
# repeated START, 0xA1, 1 byte (NACK), STOP.
#
# SDA uio2 (10), SCL uio3 (11), external pull-ups on both. ch0 data in, ch1 data out, ch2 clock:
# see ch_i2c_write.asm. To read a byte, ch1 sends 0x1FE (SDA released for 8 bits, then ACK) or
# 0x1FF (then NACK). The received unit is {byte, ACK bit}.
# Rule of the loop: the ACK bit is 1 (address NACK, or our NACK after the last byte) = the frame ends.
# So an address NACK in the first frame goes to the repeated START, in the second frame to STOP.
# Output: the core copies each received unit (also the address) to a UART TX on ch3, uo4 (pin 4),
# 115,200 baud: start, ACK bit, byte LSB first, stop (9 data bits, LSB first).
# SCL held low: the WAIT timeout (65,536 clocks from the SCL unit) ends the program, both lines
# are released.
# SDA or SCL low before a START: HALT, nothing is driven. SDA stuck low later reads as an ACK.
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
    LDI  R1, 0x04        # DPIN uo4
    LDI  R2, 0x60        # ch3
    LDI  R3, 65          # B = 65 << 3 = 520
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
    LDI  R1, 0x08        # period, LSB first, N = 9
    LDI  R2, 0x6D        # ch3, IL = 1, SE, TX
    LDI  R3, 0x60        # E = 3
    CFGB R1, R2, R3
    LDI  R4, 0x08
    LDI  R5, 1           # CTL start
    CTL  R4, R5          # start ch3

    LDI  R4, 0x43        # frame 1: 0xA1 -> 0x143, 0x1FE (ACK), 0x1FF (NACK)
    PUSH 1, R4, 0, 0
    PUSH 1, R5, 1, 1     # R5 = 1 = bit 8 of every unit
    LDI  R4, 0xFE
    PUSH 1, R4, 0, 0
    PUSH 1, R5, 1, 1
    LDI  R4, 0xFF
    PUSH 1, R4, 0, 0
    PUSH 1, R5, 1, 1

    LDI  R0, 0xC9        # WAIT: type E, timeout 65,536
    LDI  R1, SDA
    LDI  R2, SCL
    LDI  R3, T
    LDI  R6, 0x07        # ch0, ch1, ch2
    LDI  R7, 2           # frames

start:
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
    RCV  R4, 0, 0        # received unit -> UART
    PUSH 3, R4, 0, 0
    RCV  R4, 0, 1
    PUSH 3, R4, 1, 1
    LDI  R4, 0x00
    JC   R4, byte        # ch0 bit 0 = the ACK bit: 0 = next unit

    LDI  R4, 0x0A        # frame end: stop and flush, the core holds SDA and SCL low again
    CTL  R6, R4
    DJNZ R7, again

    PSET R2, 0, R3       # STOP
    REL  R2, R3
stop:
    JL   R2, stop
    REL  R2, R3
    REL  R2, R3
    REL  R1, R3
    HALT

again:
    REL  R1, R3          # repeated START: SDA high, then SCL high
    REL  R2, R3
rstart:
    JL   R2, rstart
    REL  R2, R3
    REL  R2, R3
    LDI  R4, 0x43        # frame 2: 0xA1, 0x1FF (NACK)
    PUSH 1, R4, 0, 0
    PUSH 1, R5, 1, 1
    LDI  R4, 0xFF
    PUSH 1, R4, 0, 0
    PUSH 1, R5, 1, 1
    LDI  R4, 31          # JC 31 always jumps
    JC   R4, start
