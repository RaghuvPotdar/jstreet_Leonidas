# SPI target, mode 0, full duplex, host READ/WRITE (docs/channels.md section 8, example 1).
#
# CS uio2 (pin 10), SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13). Gate: CS low.
# ch0 RX MOSI: samples on the SCK rise. One unit = 8 bits, MSB first.
# ch1 TX MISO: bit 0 goes out at the CS fall, each next bit on the SCK rise (after the
# sampling edge: the controller then has a full SCK period, section 5). IL = 1.
# An empty FIFO at the last rise of a byte makes the next byte 0xFF; its first rise sets UR.
# Host link: data uo0..uo7 (n = 8), strobe uio7 (15), toggle uio6.
# Host: WRITE 1 + one byte puts a MISO byte in the FIFO (4 deep). READ 0 gets a MOSI byte.
# Limits (section 1): full duplex at SCK period >= 6 clocks (10 MHz); CS fall to the first SCK rise
# >= 5 clocks (MISO shared). The core does nothing after the setup.
    LDI  R1, 0xFF        # link mask uo0..uo7
    LDI  R2, 0x00
    LDI  R3, 0xFE        # strobe pin 15, enable, toggle uio6
    HLNK R1, R2, R3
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
    LDI  R1, 0x03
    LDI  R2, 0x01
    CTL  R1, R2          # start ch0 and ch1 in one clock
    HALT
