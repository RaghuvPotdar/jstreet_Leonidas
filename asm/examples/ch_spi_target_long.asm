# SPI target, mode 0, one long frame both ways (docs/channels.md, SPI target rules T10, T11).
#
# CS uio2 (pin 10), SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13). Gate: CS low.
# ch0 RX MOSI: samples on the SCK rise, 8 bits, MSB first. Each byte goes to the host by the
# push link (section 6), as in ch_spi_target.asm.
# ch1 TX MISO: bit 0 goes out at the CS fall, each next bit on the SCK rise. IL = 1.
# Send list: dmem[0 .. N - 1], N = FIRST + REST = 1 to 256.
#   FIRST = units queued before the start, 1 to 34 (the queue has 34 places).
#   REST  = units pushed after the start, 0 to 222. 0 = none.
# After the start the core pushes the rest: a PUSH to the full queue waits until the
# controller has taken a unit (2.1). After the last PUSH the core halts and the queue
# empties. After the list: the idle level (0xFF) goes out and UR is set (T11).
# SCK period >= 6 clocks (T2): one unit takes >= 48 clocks, one pass of the loop takes 7.
# Limits, and whose problem:
# - The program never looks at L (owner's choice). CS rises inside a sent unit: that unit
#   is used up, the next frame goes on with the next unit of the list (T8). user.
# - A frame shorter than the list: the rest goes out in the next frames. user.
# - The controller stops clocking with units left to push: the core stays in the PUSH
#   until a reset (section 1, "PUSH to a TX queue that never drains"). user / controller.
# - FIRST above 34: the PUSH waits for ever, the channel is not started yet. user.
# - FIRST = 0 is not allowed: DJNZ would count 256. user.
.equ FIRST, 34
.equ REST, 66
# Channel settings (section 4, CFGB). A user changes the edge, the bit order and the idle level here.
#   RXCFG = ch0 CFGB Rp: Rp[7:6] MODE (the sampling edge: 01 rise, 10 fall), Rp[5] MSB, Rp[3:0] N - 1.
#   TXCFG = ch1 CFGB Rp: the same fields; MODE = the edge on which bits 1 to N - 1 go out.
#   TXRS  = ch1 CFGB Rs: Rs[7:5] channel number, Rs[3] IL (idle level), Rs[1] GPOL, Rs[0] DIR.
# Which RXCFG and TXCFG edges go together: section 2 (MODE, FB), section 5 (Activation: bit 0), rule T1.
.equ RXCFG, 0x67
.equ TXCFG, 0x67
.equ TXRS, 0x29
    LDI  R3, 0           # B mantissa (not used in the clock modes); NB = 0, FB = 0
    LDI  R1, 0xBC        # CPIN SCK (11), DPIN MOSI (12)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS (10)
    CFGA R1, R2, R3
    LDI  R1, RXCFG       # as set in RXCFG (default: MODE rise, MSB first, N = 8)
    LDI  R2, 0x00        # ch0, RX, gate active low
    CFGB R1, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x3A        # ch1, GE, GPIN CS
    CFGA R1, R2, R3
    LDI  R1, TXCFG       # as set in TXCFG (default: MODE rise, MSB first, N = 8)
    LDI  R2, TXRS        # ch1, IL = 1, TX, gate active low
    CFGB R1, R2, R3
    LDI  R7, 0           # list pointer
    LDI  R6, FIRST
m:
    LD   R4, [R7]        # the first units, before the start
    PUSH 1, R4, 0, 1
    DJNZ R6, m
    LDI  R1, 0x03        # mask: ch0 and ch1
    LDI  R2, 0x41        # start, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    LDI  R6, REST
    SNEQ R6, 0           # REST = 0: nothing more to push
    JMP  done
r:
    LD   R4, [R7]        # the rest: this PUSH waits while the queue is full
    PUSH 1, R4, 0, 1
    DJNZ R6, r
done:
    HALT
