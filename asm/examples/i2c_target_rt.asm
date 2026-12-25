# I2C target at 7-bit address 0x50: register table (rt) with a write log
# (docs/channels.md 2.2). ch0 is the target in hardware. The core keeps a few
# registers up to date and does not poll the bus.
#
# Register map (64 byte registers in the ch0 bank):
#   0x00  ID       0x4C   restored every refresh
#   0x01  VERSION  0x06   restored every refresh
#   0x02  TICKS    0, 255, 254, ...: one step down per refresh
#   0x03  STATUS   0x5A   restored every refresh
#   0x04..0x3F     general registers, 0 after the load, written only by the
#                  controller
# Refresh: about every 4,100 clocks (68 us) the core writes entries 0 and 1
# (registers 0x00..0x03) again. A controller write to 0x00..0x03 is stored,
# and it stays only until the next refresh. The bank has no write protect.
#
# Write A0, P, D1..DN: P sets the pointer (bits 5:0), D1..DN go to registers
# P, P + 1, ... Read A1: registers P, P + 1, ... until the controller NACKs.
# Write log: each write byte goes to the host by the push link (section 6) as
# a 9-bit unit {F, byte}. F = 1: a write starts at register byte[5:0]. Each
# unit with F = 0 is the byte written at the next register. Reads do not go to
# the host.
#
# SDA = uio2, SCL = uio3, open drain, pull-ups on the board. E = 4: SDA
# changes 4 + 2^E = 20 clocks (333 ns) after the SCL fall.
.equ ID, 0x4C
.equ VER, 0x06
.equ STAT, 0x5A
.equ Z, 0x88

    LDI  R0, 0
    LDI  R1, 0xBA        # CPIN SCL (uio3 = 11), DPIN SDA (uio2 = 10)
    LDI  R3, 0x50        # target address
    CFGA R1, R0, R3      # ch0
    LDI  R1, 0x18        # Rp[4] = 1: I2C target. N field 8: units {F, byte}
    LDI  R3, 0x80        # E = 4
    CFGB R1, R0, R3      # ch0, fill index 0
    LDI  R4, 32
clr:
    PUSH 0, R0, 0, 0
    PUSH 0, R0, 1, 1     # entries 0..31 = 0
    DJNZ R4, clr
    LDI  R3, 1           # ch0 mask
    LDI  R1, 0x41        # start, link load
    LDI  R2, 0x08        # link on, R = 4, W = 256
    CTL  R3, R1, R2
    LDI  R1, ID
    LDI  R2, VER
    LDI  R5, STAT
    LDI  R6, 0x80        # WAIT: no channel, timeout 4,096 clocks
    LDI  R7, Z
    LDI  R0, 0x08        # CTL flush: fill index 0 (no other effect in I2C mode)
refresh:                 # R4 = TICKS (0 after the clear loop)
    CTL  R3, R0
    PUSH 0, R1, 0, 0
    PUSH 0, R2, 1, 1     # entry 0: ID, VERSION
    PUSH 0, R4, 0, 0
    PUSH 0, R5, 1, 1     # entry 1: TICKS, STATUS
    LDI  R0, 0           # WAIT masks: no channel
    WAIT R0, R0, R6
    LDI  R0, 0x08
    DJNZ R4, refresh
    JL   R7, refresh
