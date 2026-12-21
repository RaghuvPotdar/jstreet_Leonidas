# Full-duplex UART. TX: 0xB1 frames on uo4 (pin 4) by the core, repeated.
# RX: ch0, period mode with a start bit (SE = 1), IL = 1, B = BIT clocks per
# bit, 8 bits LSB first, on uio2 (pin 10). Each byte goes to the host by the
# push link (docs/channels.md section 6: uo[3:0], uio7, uio6).
# The core never reads RX: TX timing does not depend on RX. A host that is
# too slow fills the store (32 bytes); then the link reports a loss.
# The host keeps uio2 high (UART idle) from before the program starts.
.equ TX, 0x44
.equ BIT, 16
.equ Z, 0x88          # uio0 is low after the load: JL Z always jumps

    LDI  R3, BIT
    LDI  R1, 0x0A        # DPIN uio2 (10)
    LDI  R2, 0x00        # ch0, no gate
    CFGA R1, R2, R3
    LDI  R1, 0x07        # period, LSB first, N = 8
    LDI  R2, 0x0C        # ch0, IL = 1, SE = 1, RX
    LDI  R4, 0
    CFGB R1, R2, R4
    LDI  R1, 0x01        # ch0
    LDI  R2, 0x41        # start, link load
    LDI  R4, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R4
    LDI  R2, TX
    LDI  R7, Z
top:
    LDI  R0, 0xB1
    PSET R2, 0, R3
    LDI  R1, 8
bit:
    OUT  R2, R0, R3
    DJNZ R1, bit
    PSET R2, 1, R3
    JL   R7, top
