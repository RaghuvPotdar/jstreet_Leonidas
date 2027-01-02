# SPI target, mode 0: the program uses the received units (docs/channels.md, SPI target
# rules T10 to T12).
#
# CS uio2 (pin 10), SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13). Gate: CS low.
# ch0 RX MOSI on the SCK rise, 8 bits, MSB first, NB = 1 (core only: nothing to the host).
# ch1 TX MISO: bit 0 goes out at the CS fall, each next bit on the SCK rise. IL = 1.
# Each frame: received unit 1 = a place P in the data memory. Each later received unit is
# stored at P, P + 1, ... The chip sends FIX1, FIX2, then the old contents of P, P + 1, ...
# (read before the store). So the reply to received unit k is sent unit k + 2.
# CS high: the two replies not sent are flushed, flags cleared, FIX1 and FIX2 queued again.
#
# Time for one unit (why SCK period 6, T2, is enough). Received unit k is done at edge X.
# Its reply must be in the queue before the 8th SCK rise of unit k + 1: X + 48 at period 6.
# The core: JC at X + 2, RCV X + 5, LD X + 8, PUSH X + 11 (channel edge X + 12), ST X + 13,
# JMP X + 15, WAIT X + 17. So the core is back in the WAIT 31 clocks before the next unit.
#
# Rule of this listing: CS high >= 37 clocks between two frames, from the CS rise to the
# next CS fall at the pins (T5 is not enough here).
# FIX1 and FIX2 must be queued before the CS fall (T11). Counts (no stream: 2 clocks per
# op, 3 after JC, RCV, LD and after the op that a WAIT woke):
# a. The core waits when CS rises. S = the edge at which the chip sees CS high.
#    JC S + 2, LDI S + 5, LDI S + 7, CTL S + 9, LDI S + 11, PUSH S + 13, LDI S + 15,
#    PUSH S + 17, channel edge S + 18. The next CS fall must be seen at S + 19 or later.
# b. CS rises while the core still handles the last unit, done at X (1 clock after the chip
#    sees the 8th SCK rise). WAIT at X + 17 as above, it ends at its first check: JC X + 19,
#    LDI X + 22, LDI X + 24, CTL X + 26, LDI X + 28, PUSH X + 30, LDI X + 32, PUSH X + 34,
#    channel edge X + 35. The next CS fall must be seen at X + 36 or later: 37 clocks after
#    the chip sees the last SCK rise.
# CS rises after the last SCK rise, so CS high >= 37 at the pins covers a and b with room.
# The 37 counts up to the PUSH of FIX2; only FIX1 must be queued before the CS fall (T11),
# so about 10 clocks are spare (bench: works from 26). A controller that is not on the
# chip's clock is covered.
# Limits, and whose problem:
# - CS high shorter than the rule: FIX1 or FIX2 is late or flushed, wrong units go out in
#   the next frame. No flag. controller.
# - A CS pulse with no SCK edge: no unit, no flag; FIX1 and FIX2 stay queued and the next
#   frame is a normal frame after any CS high time that T5 allows. The CS high before the pulse is under
#   the 37-clock rule like any other. controller.
# - CS rises inside unit 1 of a frame: the program still waits for unit 1 and queues
#   nothing again. FIX1 is used up (T8), so the next frame starts with FIX2. controller.
# - CS rises inside a later unit: that received unit is dropped and not stored; the flags
#   are cleared at CS high and the program does nothing else. controller.
# - P + k goes from 255 to 0. No protection of the data memory (isa.md, ST). user.
# - The host sees nothing of this target (NB = 1). chip.
# - RCV is used twice for unit 1 (no register copy op): slot 0 keeps the unit.
# - All 8 registers are used.
.equ FIX1, 0xA5
.equ FIX2, 0x3C
    LDI  R0, 0           # B mantissa (not used in the clock modes); WAIT: mask 0, types D
    LDI  R1, 0xBC        # CPIN SCK (11), DPIN MOSI (12)
    LDI  R2, 0x1A        # ch0, GE, GPIN CS (10)
    CFGA R1, R2, R0
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x00        # ch0, RX, gate active low
    LDI  R3, 0x01        # NB = 1
    CFGB R1, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x3A        # ch1, GE, GPIN CS
    CFGA R1, R2, R0
    LDI  R1, 0x67        # MODE rise, MSB first, N = 8
    LDI  R2, 0x29        # ch1, IL = 1, TX, gate active low
    CFGB R1, R2, R0      # Rd = 0: FB = 0
    LDI  R4, FIX1
    PUSH 1, R4, 0, 1
    LDI  R4, FIX2
    PUSH 1, R4, 0, 1
    LDI  R1, 0x03        # mask: ch0 and ch1
    LDI  R2, 0x01        # start (no link: nothing goes to the host)
    CTL  R1, R2, R0
    LDI  R1, 0x01        # WAIT masks: ch0
    LDI  R2, 0x18        # WAIT types: Rp mask D (unit ready), Rs mask I (gate inactive)
    LDI  R3, 0x17        # JC: ch0, index 23 (D: unit ready)
first:
    WAIT R1, R0, R0      # unit 1 of a frame: ch0 type D only, no timeout
    RCV  R6, 0, 0        # R6 = P, the read pointer
    RCV  R7, 0, 0        # R7 = P, the store pointer (slot 0 again)
    LD   R5, [R6]        # old dmem[P]: sent unit 3
    PUSH 1, R5, 0, 1
loop:
    WAIT R1, R1, R2      # a unit on ch0, or CS high
    JC   R3, idle        # the unit first: a unit that ends with the frame is not lost
    RCV  R4, 0, 0
    LD   R5, [R6]        # the old unit one place ahead of the store
    PUSH 1, R5, 0, 1
    ST   [R7], R4
    JMP  loop
idle:
    LDI  R4, 0x03        # mask: ch0 and ch1
    LDI  R5, 0x0C        # clear uv, L, UR; flush the TX queue (ch0 has none)
    CTL  R4, R5, R0
    LDI  R4, FIX1
    PUSH 1, R4, 0, 1
    LDI  R4, FIX2
    PUSH 1, R4, 0, 1
    JMP  first
