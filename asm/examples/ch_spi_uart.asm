# SPI target + UART RX/TX at once (docs/channels.md section 8, example 4).
#
# SPI target as example 1: CS uio2, SCK uio3, MOSI uio4 -> ch0, MISO uio5 <- ch1.
# UART RX ch2 on uio1 (pin 9), UART TX ch3 on uo4 (pin 4): period channels, SE = 1,
# IL = 1, B = 16 clocks per bit, 8 bits LSB first.
# Host link: data uo0..uo3 (n = 4), strobe uio7 (15), toggle uio6.
# Host: READ 0 (MOSI byte), READ 2 (UART byte), WRITE 1 (MISO byte), WRITE 3 (UART byte).
    LDI  R1, 0x0F        # link mask uo0..uo3
    LDI  R2, 0x00
    LDI  R3, 0xFE
    HLNK R1, R2, R3
    LDI  R3, 0
    LDI  R1, 0xBC
    LDI  R2, 0x1A
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x00
    CFGB R1, R2, R3
    LDI  R1, 0xBD
    LDI  R2, 0x3A
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x29
    CFGB R1, R2, R3
    LDI  R3, 16
    LDI  R1, 0x09        # DPIN uio1 (9)
    LDI  R2, 0x40        # ch2
    CFGA R1, R2, R3
    LDI  R1, 0x04        # DPIN uo4
    LDI  R2, 0x60        # ch3
    CFGA R1, R2, R3
    LDI  R3, 0
    LDI  R1, 0x07        # period, LSB first, N = 8
    LDI  R2, 0x4C        # ch2, IL = 1, SE = 1, RX
    CFGB R1, R2, R3
    LDI  R2, 0x6D        # ch3, IL = 1, SE = 1, TX
    CFGB R1, R2, R3
    LDI  R1, 0x0F
    LDI  R2, 0x01
    CTL  R1, R2
    HALT
