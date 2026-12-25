# I2C target at 7-bit address 0x50 with a register bank (docs/channels.md 2.2).
# ch0 is the target in hardware. The core sets it up, fills the bank and halts.
# The core does not poll and does not wake for a transfer.
#
# Bank: 64 byte registers 0x00..0x3F in the ch0 TX store part. Register 2i is
# byte 0 and register 2i + 1 is byte 1 of entry i. This listing fills entry i
# with {0xA5, 0x20 - i}: register 2i = 0x20 - i, register 2i + 1 = 0xA5.
#
# Write A0, P, D1..DN: the target ACKs each byte. P sets the pointer (bits 5:0).
# D1..DN go to registers P, P + 1, ... (wrap 0x3F -> 0x00). Each byte also goes
# to the host by the push link (section 6: uo[3:0], uio7, uio6) as a 9-bit
# unit {F, byte}. F = 1 marks the pointer byte (N field 8).
# Read A1: the target ACKs and sends registers P, P + 1, ... until the
# controller NACKs. Reads do not go to the host.
# Store full (host busy, 32 units): SCL is held up to 4,096 clocks, then the
# byte is NACKed and not stored (section 1).
#
# SDA = uio2, SCL = uio3, open drain, pull-ups on the board. E = 4: SDA
# changes 4 + 2^E = 20 clocks (333 ns) after the SCL fall, for 100 kHz and
# 400 kHz.

    LDI  R0, 0
    LDI  R1, 0xBA        # CPIN SCL (uio3 = 11), DPIN SDA (uio2 = 10)
    LDI  R3, 0x50        # target address
    CFGA R1, R0, R3      # ch0
    LDI  R1, 0x18        # Rp[4] = 1: I2C target. N field 8: units {F, byte}
    LDI  R3, 0x80        # E = 4
    CFGB R1, R0, R3      # ch0, fill index 0
    LDI  R4, 0x20        # register 2i
    LDI  R5, 0xA5        # register 2i + 1
fill:
    PUSH 0, R4, 0, 0
    PUSH 0, R5, 1, 1     # entry i
    DJNZ R4, fill        # 32 entries
    LDI  R3, 1           # ch0 mask
    LDI  R1, 0x41        # start, link load
    LDI  R2, 0x08        # link on, R = 4, W = 256
    CTL  R3, R1, R2
    HALT
