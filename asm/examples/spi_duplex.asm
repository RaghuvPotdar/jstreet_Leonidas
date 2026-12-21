# SPI mode 0 controller, full duplex, one byte each way, MSB first.
# CS = uo4, SCK = uio3 (pin 11), MOSI = uo5, MISO = uio2 (pin 10).
# Core, per bit: OUT MOSI (SCK low), PSET SCK high, PSET SCK low.
# ch0 RX MISO on the SCK rise (pad loopback, so SCK is on uio), 8 bits MSB
# first. The byte goes to the host by the push link (docs/channels.md
# section 6). OUT shifts LSB first: MOSI loads 0xB1 bit-reversed (0x8D).
.equ CS,   0x44
.equ SCK,  0xBB
.equ MOSI, 0x55
.equ T,    4

    LDI  R3, SCK
    LDI  R6, T
    PSET R3, 0, R6       # drive SCK low before ch0 listens
    LDI  R1, 0xBA        # CPIN SCK (11), DPIN MISO (10)
    LDI  R2, 0x00        # ch0, no gate
    LDI  R4, 0
    CFGA R1, R2, R4
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    CFGB R1, R2, R4      # ch0 RX
    LDI  R1, 0x01        # ch0
    LDI  R2, 0x41        # start, link load
    LDI  R4, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R4
    LDI  R2, CS
    LDI  R4, MOSI
    LDI  R0, 0x8D
    LDI  R1, 8
    PSET R2, 0, R6       # CS low
bit:
    OUT  R4, R0, R6
    PSET R3, 1, R6
    PSET R3, 0, R6
    DJNZ R1, bit
    PSET R2, 1, R6
    HALT
