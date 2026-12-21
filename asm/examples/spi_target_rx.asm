# SPI target, mode 0 (CPOL = 0, CPHA = 0), receive only, MSB first.
# CS uio2 (pin 10), SCK uio3 (11), MOSI uio4 (12). MISO is never driven.
# ch0 RX MOSI: samples on the SCK rise while CS is low (gate). One unit is
# 8 bits, MSB first, so each byte is the wire byte. Each byte goes to the
# host by the push link (docs/channels.md section 6). The core does nothing
# after the setup.
# Another target's traffic (CS high) adds nothing. A CS rise in a byte drops
# its bits and the link reports a loss (cause 2). A full store (32 bytes,
# host too slow) is a loss too (cause 1). After a loss the channel restarts
# at the first CS fall after the host ACK (section 3.4). Rates: section 1.
    LDI  R3, 0
    LDI  R1, 0xBC        # CPIN SCK (11), DPIN MOSI (12)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS (10)
    CFGA R1, R2, R3
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x00        # ch0, RX, gate active low
    CFGB R1, R2, R3
    LDI  R1, 0x01        # ch0
    LDI  R2, 0x41        # start, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    HALT
