# SPI target + UART RX/TX at once (docs/channels.md section 8, example 4).
#
# SPI target as example 1: CS uio2, SCK uio3, MOSI uio4 -> ch0, MISO uio5 <- ch1.
# UART RX ch2 on uio1 (pin 9), UART TX ch3 on uo4 (pin 4): period channels, SE = 1,
# IL = 1, B = 16 clocks per bit, 8 bits LSB first.
# MOSI (ch0) and UART RX (ch2) bytes go to the host by the push link (section 6: uo[3:0],
# uio7, uio6). MISO bytes: dmem[0 .. NMISO - 1], pushed before the start. UART TX byte:
# dmem[NMISO], pushed after the start (a push into idle starts the frame at once).
.equ NMISO, 2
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
    LDI  R7, 0
    LDI  R6, NMISO
m:
    LD   R4, [R7]        # MISO bytes into the ch1 queue
    PUSH 1, R4, 0, 1
    DJNZ R6, m
    LDI  R1, 0x0F
    LDI  R2, 0x41        # start ch0..ch3, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    LD   R4, [R7]        # the UART TX byte
    PUSH 3, R4, 0, 1
    HALT
