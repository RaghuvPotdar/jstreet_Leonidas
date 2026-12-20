# SPI controller (docs/channels.md section 8, example 3). Four bytes per frame.
#
# CS uio2 (10) by PSET. SCK uio3 (11): period TX ch2, one 16-bit unit (0x5555 or 0xAAAA,
# LSB first) per byte, B clocks per half period. MOSI uio4 (12): TX ch1, MISO uio5 (13):
# RX ch0, both clocked from the SCK loopback and gated by CS low. MOSI launches on the
# sampling edge (4 clocks after it at the pin), so MOSI setup = (2B - 4) clocks - t_out.
# Rule: B >= 3 (section 1). MOSI bytes come from dmem[0..3]. MISO bytes go to the ch0
# queue; the host reads them with READ 0 (link: data uo0..uo7, strobe uio7, toggle uio6).
# Mode: SCKU = 0x55 for CPOL 0 (first SCK edge rises), 0xAA for CPOL 1. SCKRS = CFGB Rs of
# ch2: 0x41 (TX, IL = 0) for CPOL 0, 0x49 (IL = 1) for CPOL 1.
# EDGE = the sampling edge: mode 0 rise (0x67), mode 1 fall (0xA7), mode 2 fall (0xA7),
# mode 3 rise (0x67).
.equ SCKU,  0x55
.equ SCKRS, 0x41
.equ EDGE,  0x67
.equ B,     3
    LDI  R1, 0xFF
    LDI  R2, 0x00
    LDI  R3, 0xFE        # link: strobe pin 15, enable, toggle uio6
    HLNK R1, R2, R3
    LDI  R5, 0xAA        # CS descriptor (pin 10)
    LDI  R6, 1
    PSET R5, 1, R6       # CS high
    LDI  R1, 0x0B        # DPIN SCK (11)
    LDI  R2, 0x40        # ch2
    LDI  R3, B
    CFGA R1, R2, R3
    LDI  R1, 0x0F        # period, LSB first, N = 16
    LDI  R2, SCKRS       # ch2, TX, IL = CPOL
    LDI  R3, 0
    CFGB R1, R2, R3
    LDI  R1, 0xBC        # CPIN SCK, DPIN MOSI (12)
    LDI  R2, 0x3A        # ch1, GE, GPIN CS (10)
    CFGA R1, R2, R3
    LDI  R1, EDGE
    LDI  R2, 0x21        # ch1, TX, IL = 0
    CFGB R1, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS
    CFGA R1, R2, R3
    LDI  R1, EDGE
    LDI  R2, 0x00        # ch0, RX
    CFGB R1, R2, R3
    LDI  R1, 0x07
    LDI  R2, 0x01
    CTL  R1, R2          # start SCK, MOSI, MISO
    LDI  R7, 0
    LDI  R6, 4
m:
    LD   R4, [R7]        # MOSI bytes into the ch1 FIFO before CS falls
    PUSH 1, R4, 0, 1
    DJNZ R6, m
    LDI  R6, 1
    PSET R5, 0, R6       # CS low
    LDI  R4, SCKU
    LDI  R6, 4
s:
    PUSH 2, R4, 0, 0     # one SCK unit per byte
    PUSH 2, R4, 1, 1
    DJNZ R6, s
    LDI  R1, 0x04
    LDI  R2, 0x00
    LDI  R3, 0x01        # type E on ch2: all SCK units sent
    WAIT R1, R2, R3
    LDI  R6, 1
    PSET R5, 1, R6       # CS high
    HALT
