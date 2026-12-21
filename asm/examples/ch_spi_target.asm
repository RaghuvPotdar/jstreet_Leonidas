# SPI target, mode 0, full duplex (docs/channels.md section 8, example 1).
#
# CS uio2 (pin 10), SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13). Gate: CS low.
# ch0 RX MOSI: samples on the SCK rise. One unit = 8 bits, MSB first. Each byte goes to the host
# by the push link (section 6: uo[3:0], uio7, uio6).
# ch1 TX MISO: bit 0 goes out at the CS fall, each next bit on the SCK rise (after the
# sampling edge: the controller then has a full SCK period, section 5). IL = 1.
# MISO bytes: dmem[0 .. NMISO - 1], pushed into the ch1 queue (34 deep) before the start.
# An empty queue at the last rise of a byte makes the next byte 0xFF; its first rise sets UR.
# Limits (section 1): full duplex at SCK period >= 6 clocks (10 MHz); CS fall to the first SCK rise
# >= 5 clocks (MISO shared). The core does nothing after the setup.
.equ NMISO, 4
    LDI  R3, 0
    LDI  R1, 0xBC        # CPIN SCK (11), DPIN MOSI (12)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS (10)
    CFGA R1, R2, R3
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x00        # ch0, RX, gate active low
    CFGB R1, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x3A        # ch1, GE, GPIN CS
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x29        # ch1, IL = 1, TX
    CFGB R1, R2, R3
    LDI  R7, 0
    LDI  R6, NMISO
m:
    LD   R4, [R7]        # MISO bytes into the ch1 queue
    PUSH 1, R4, 0, 1
    DJNZ R6, m
    LDI  R1, 0x03
    LDI  R2, 0x41        # start ch0 and ch1, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    HALT
