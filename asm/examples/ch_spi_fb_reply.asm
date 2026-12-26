# SPI target, mode 0, with a reply made by the core (docs/channels.md section 8, example 2).
#
# Reply byte k+1 = dmem[MOSI byte k]. The first reply byte is 0x5A.
# CS uio2 (10), SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13). Gate: CS low.
# ch0 RX MOSI on the SCK rise, NB = 1 (core only). ch1 TX MISO: MODE rise with FB = 1, so
# bit 0 of each later byte goes out on the SCK fall after the last sampling rise.
# Core: WAIT for the byte, RCV, LD the table, PUSH the reply. Rule (section 1): SCK high of
# the last bit of each byte >= 10 clocks (RCV at X + 2, LD, PUSH at X + 8, its channel edge
# X + 9 (CH stage); X = S + 1).
# The core also queues a reply to the last byte of a frame. It goes out first in the next
# frame. If this is not wanted: while CS is high, and after that PUSH, flush ch1 (CTL with
# Rs = 0x08) and PUSH the first byte again. This listing does not do that.
    LDI  R3, 0
    LDI  R1, 0xBC        # CPIN SCK, DPIN MOSI
    LDI  R2, 0x1A        # ch0, GE, GPIN CS
    CFGA R1, R2, R3
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x00        # ch0 RX
    LDI  R3, 0x01        # NB = 1
    CFGB R1, R2, R3
    LDI  R3, 0
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO
    LDI  R2, 0x3A        # ch1, GE, GPIN CS
    CFGA R1, R2, R3
    LDI  R1, 0x67
    LDI  R2, 0x29        # ch1, IL = 1, TX
    LDI  R3, 0x10        # FB = 1
    CFGB R1, R2, R3
    LDI  R4, 0x5A        # first reply byte
    PUSH 1, R4, 0, 1
    LDI  R1, 0x03
    LDI  R2, 0x01
    CTL  R1, R2
    LDI  R1, 0x01        # WAIT mask: ch0
    LDI  R2, 0x00
    LDI  R3, 0x00        # type D (RX: uv), no timeout
    LDI  R7, 0x1F        # JC index 31: always jumps
loop:
    WAIT R1, R2, R3
    RCV  R4, 0, 0        # R4 = MOSI byte, uv <- 0
    LD   R5, [R4]        # R5 = dmem[byte]
    PUSH 1, R5, 0, 1
    JC   R7, loop
