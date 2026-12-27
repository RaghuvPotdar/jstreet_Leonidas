# I2C target at address 0x50 on four channels, no I2C hardware used.
# SDA uio2 (10), SCL uio3 (11), open drain, pull-ups on both.
# ch0 watcher:  RX, data and clock pin SDA, either edge, gate SCL high, N = 1, core only. Bit 0 = START, 1 = STOP.
# ch1 address:  RX, SCL rise, core only. N = 8: the address byte. Reads: N = 9 {byte, ACK of the controller}.
# ch2 data in:  RX, SCL rise, N = 9 {our ACK bit, byte}, goes to the host.
# ch3 data out: TX, SCL fall, launch delay, N = 9 {ACK slot, byte}, open drain. Empty queue = released.
# Read data: R5, counts down (a stand-in for real data).
# The core must answer in time (docs/channels.md section 1): no other work here at 400 kHz.
# The #@ lines mark the points where test_i2c_cht.py makes the core late.
.equ LDB, 17
    LDI  R1, 0xAA
    LDI  R2, 0x1B
    LDI  R3, LDB
    CFGA R1, R2, R3      # ch0, gate SCL
    LDI  R1, 0xBA
    LDI  R2, 0x20
    CFGA R1, R2, R3      # ch1
    LDI  R2, 0x40
    CFGA R1, R2, R3      # ch2
    LDI  R2, 0x60
    CFGA R1, R2, R3      # ch3
    LDI  R1, 0xC0
    LDI  R2, 0x02
    LDI  R3, 0x01
    CFGB R1, R2, R3      # ch0: either edge, gate active high, core only
    LDI  R1, 0x68
    LDI  R2, 0x40
    LDI  R3, 0x00
    CFGB R1, R2, R3      # ch2: rise, MSB first, N = 9
    LDI  R1, 0xA8
    LDI  R2, 0x79
    LDI  R3, 0x08
    CFGB R1, R2, R3      # ch3: fall, MSB first, N = 9, open drain, IL = 1, LD
    LDI  R0, 0           # WAIT type D; JC index of the watcher bit
    LDI  R7, 0x1F        # JC index: always jumps
    LDI  R6, 0x0E        # mask ch1..ch3, and CTL stop + clear + flush
    LDI  R5, 0x42
    LDI  R1, 1
    LDI  R2, 0x41
    LDI  R3, 0x08
    CTL  R1, R2, R3      # watcher on, host link on
idle:
    LDI  R2, 0x01
    WAIT R2, R2, R0
event:                   # START or STOP: everything else stops, SDA released
    RCV  R3, 0, 0
    CTL  R6, R6
    JC   R0, start
    JC   R7, idle
start:
    #@START
    LDI  R1, 0x67        # ch1: rise, MSB first, N = 8
    LDI  R2, 0x20
    LDI  R3, 1
    CFGB R1, R2, R3
    LDI  R2, 0x02
    CTL  R2, R3
    LDI  R2, 0x03
    LDI  R4, 0x17        # indexes loaded early: the address check is short of time
    LDI  R1, 0x27
    LDI  R3, 0x26
    WAIT R2, R2, R0      # address byte, or START / STOP
    JC   R4, addr
    JC   R7, event
addr:                    # 1010 000x
    #@ADDR
    JC   R1, idle
    JC   R3, a5
    JC   R7, idle
a5:
    LDI  R4, 0x25
    JC   R4, idle
    LDI  R4, 0x24
    JC   R4, a3
    JC   R7, idle
a3:
    LDI  R4, 0x23
    JC   R4, a2
    JC   R7, idle
a2:
    LDI  R4, 0x22
    JC   R4, a1
    JC   R7, idle
a1:
    LDI  R4, 0x21
    JC   R4, mine
    JC   R7, idle
mine:
    LDI  R2, 0x01
    LDI  R3, 0x03
    WAIT R2, R2, R3      # SCL low, or START / STOP in the high time of the last address bit
    LDI  R4, 0x17
    JC   R4, slot
    JC   R7, event
late:                    # too late for this ACK: send nothing = NACK until the next START
    CTL  R6, R6
    JC   R7, idle
slot:
    LDI  R3, 1
    LDI  R4, 0x20
    JC   R4, write
read:
    LDI  R2, 0x08
    PUSH 3, R5, 0, 1     # ACK, first byte
    LDI  R4, 0x38
    JC   R4, late        # ch1 has a new bit: the 9th SCL rise is over
    CTL  R2, R3
    DJNZ R5, r1
r1:
    PUSH 3, R3, 1, 0
    PUSH 3, R5, 0, 1     # ACK slot released, second byte
    DJNZ R5, r2
r2:
    LDI  R1, 0x68        # ch1: N = 9
    LDI  R2, 0x20
    CFGB R1, R2, R3
    LDI  R2, 0x01
    LDI  R4, 0x12
    WAIT R2, R2, R4      # SCL high: the 9th rise is over
    LDI  R2, 0x02
    CTL  R2, R3
rloop:
    LDI  R2, 0x03
    WAIT R2, R2, R0
    LDI  R4, 0x17
    JC   R4, rack
    JC   R7, event
rack:
    #@RACK
    LDI  R4, 0x20        # the controller's ACK bit
    JC   R4, more
    CTL  R6, R6          # NACK: release SDA before the next bit
    JC   R7, idle
more:
    RCV  R1, 1, 0
    PUSH 3, R3, 1, 0
    PUSH 3, R5, 0, 1
    DJNZ R5, rloop
    JC   R7, rloop
write:
    LDI  R2, 0x0C
    LDI  R1, 0xFF
    PUSH 3, R1, 0, 1     # ACK
    LDI  R4, 0x38
    JC   R4, late
    CTL  R2, R3          # data in and data out
    LDI  R2, 0x01
    LDI  R4, 0x12
    WAIT R2, R2, R4      # SCL high: data in must have one bit now
    LDI  R4, 0x58
    JC   R4, wset        # E = 0: it listens
    LDI  R2, 0x04        # still stopped by an old loss: keep it off, or it restarts in the middle of a byte
    CTL  R2, R6
wset:
    LDI  R2, 0x05
    LDI  R3, 0x5C
wloop:
    LDI  R4, 0x17
    WAIT R2, R2, R0
    JC   R4, byte
    JC   R7, event
byte:
    #@BYTE
    RCV  R4, 2, 0
    JC   R3, safe        # no loss
    JC   R7, wloop       # lost: send nothing = NACK
safe:                    # An ACK in the queue too late would go out for the next byte. So push only when
    LDI  R4, 0x19        # SCL is still high ...
    JC   R4, late
    LDI  R4, 0x58        # ... and data in has no new bit: this is the high time of the 8th bit
    JC   R4, late
    PUSH 3, R1, 0, 1
    JC   R7, wloop
