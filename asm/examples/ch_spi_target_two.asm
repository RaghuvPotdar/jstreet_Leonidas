# Two SPI targets on one bus, mode 0, both with long send lists (docs/channels.md, SPI
# target rules T11, T13).
#
# Shared: SCK uio3 (pin 11), MOSI uio4 (12), MISO uio5 (13). 8 bits, MSB first.
# Target A: CS uio2 (10). ch0 RX MOSI to the host, ch1 TX MISO. List dmem[0 .. ENDA - 1].
# Target B: CS uio1 (9).  ch2 RX MOSI to the host, ch3 TX MISO. List dmem[128 .. ENDB - 1].
# Each target: gate = its CS low, IL = 1. The host gets the bytes with the channel number
# (ch0 = A, ch2 = B) by the push link (section 6).
#   FIRSTA, FIRSTB = units queued before the start, 1 to 34.
#   ENDA = address after the last unit of A, FIRSTA + 1 to 128.
#   ENDB = address after the last unit of B, 128 + FIRSTB + 1 to 255, or 0 for a list that
#          ends at dmem[255] (the pointer goes from 255 to 0).
# One CTL starts the four channels and the link. Then one loop refills both queues:
# WAIT until ch1 or ch3 has room (type D, no timeout), test ch1 and push one unit of A,
# test ch3 and push one unit of B. The PUSH comes only after the test found room, so it
# waits only for the port (2.1) and a full queue of one target never blocks the other.
# A list at its end address: its WAIT mask becomes 0 and its room test becomes JC index 31
# (always "no room"), so nothing is pushed after the list. Both lists done: HALT.
# After a list: the idle level (0xFF) goes out and UR of that channel is set (T11).
# One pass of the loop takes at most about 30 clocks; one unit takes >= 48 (SCK period >= 6, T2).
# Limits, and whose problem:
# - CS B is on a load strobe pin: the board must give uio1 to the host until the program
#   runs. board.
# - Each list must be longer than its FIRST: the loop pushes one unit before it compares
#   the address. For a list of up to 34 units use ch_spi_target.asm. user.
# - Both lists are in the one 256-byte data memory. chip.
# - Both CS low at once: A has the MISO pin, both receive, and the send units of B for
#   that frame are used up unseen (T13). controller.
# - The program never looks at L. CS rises inside a sent unit: the unit is used up, the
#   next frame goes on with the next unit of that list (T8). user.
# - All 8 registers are used.
.equ FIRSTA, 34
.equ ENDA, 100
.equ FIRSTB, 34
.equ ENDB, 228
    LDI  R3, 0           # B mantissa (not used in the clock modes); NB = 0, FB = 0
    LDI  R1, 0xBC        # CPIN SCK (11), DPIN MOSI (12)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS A (10)
    CFGA R1, R2, R3
    LDI  R2, 0x59        # ch2, GE, GPIN CS B (9)
    CFGA R1, R2, R3
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x00        # ch0, RX, gate active low
    CFGB R1, R2, R3
    LDI  R2, 0x40        # ch2, RX, gate active low
    CFGB R1, R2, R3
    LDI  R2, 0x29        # ch1, IL = 1, TX, gate active low
    CFGB R1, R2, R3
    LDI  R2, 0x69        # ch3, IL = 1, TX, gate active low
    CFGB R1, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x3A        # ch1, GE, GPIN CS A
    CFGA R1, R2, R3
    LDI  R2, 0x79        # ch3, GE, GPIN CS B
    CFGA R1, R2, R3
    LDI  R6, 0           # pointer of list A
    LDI  R0, FIRSTA
fa:
    LD   R5, [R6]
    PUSH 1, R5, 0, 1
    DJNZ R0, fa
    LDI  R7, 128         # pointer of list B
    LDI  R0, FIRSTB
fb:
    LD   R5, [R7]
    PUSH 3, R5, 0, 1
    DJNZ R0, fb          # leaves R0 = 0: WAIT types D and D, no timeout
    LDI  R1, 0x0F        # mask: ch0 to ch3
    LDI  R2, 0x41        # start, link load
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3
    LDI  R1, 0x02        # WAIT Rp mask: ch1 (list A)
    LDI  R2, 0x08        # WAIT Rs mask: ch3 (list B)
    LDI  R3, 0x37        # JC: ch1, index 23 (D: room in the queue)
    LDI  R4, 0x77        # JC: ch3, index 23
loop:
    WAIT R1, R2, R0
    JC   R3, b           # no room on ch1, or list A done
    LD   R5, [R6]
    PUSH 1, R5, 0, 1
    SNEQ R6, ENDA
    JMP  enda
b:
    JC   R4, loop        # no room on ch3, or list B done
    LD   R5, [R7]
    PUSH 3, R5, 0, 1
    SNEQ R7, ENDB
    JMP  endb
    JMP  loop
enda:
    LDI  R1, 0           # ch1 no longer ends the WAIT
    LDI  R3, 0x1F        # JC index 31: always jumps
    SNEQ R2, 0           # list B also done: stop
    HALT
    JMP  b
endb:
    LDI  R2, 0           # ch3 no longer ends the WAIT
    LDI  R4, 0x1F
    SNEQ R1, 0           # list A also done: stop
    HALT
    JMP  loop
