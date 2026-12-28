# I2C target at address 0x50 on four channels, no I2C hardware used.
# SDA uio2 (10), SCL uio3 (11), open drain, pull-ups on both.
# ch0 watcher:  RX, data and clock pin SDA, either edge, gate SCL high, N = 1, core only. Bit 0 = START, 1 = STOP.
# ch1 address:  RX, SCL rise, core only. N = 8: the address byte. Reads: N = 9 {byte, ACK of the controller}.
# ch2 data in:  RX, SCL rise, N = 9 {our ACK bit, byte}, goes to the host.
# ch3 data out: TX, SCL fall, launch delay, N = 9 {ACK slot, byte}, open drain, clock hold: when the next unit is
#               due and the queue is empty, ch3 holds SCL low until a PUSH (ACK or data) or a stop (NACK).
# Ready before START: after a STOP the program starts ch1 and ch3 at once. SCL has no edge until the next transfer, so a START
# from an idle bus needs no fast answer. A repeated START, and a START when not ready (power-on, after a NACK or another
# address), must be answered while SCL is still high (docs/channels.md section 1).
# Data in has room for 32 bytes. R7 = places left + 1. After the 32nd the program holds SCL until the host took all bytes,
# HOLD x 2,050 clocks at most (1 ms), once. A byte that finds no room is dropped by ch2 (L flag) and NACKed. Once it
# was full (R7 = 1) our write address gets no ACK until the host took all bytes.
# Every WAIT inside a transfer has a timeout of 65,536 clocks (Rd[7:6] = 11): then SDA and SCL are released, no ACK.
# Read data: R5, counts down (a stand-in for real data).
# The #@ lines mark the points where test_i2c_cht.py makes the core late.
.equ LDB, 19
.equ HOLD, 29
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
    LDI  R1, 0xB8
    LDI  R2, 0x7D
    LDI  R3, 0x08
    CFGB R1, R2, R3      # ch3: fall, MSB first, N = 9, open drain, IL = 1, LD, clock hold, set-up 4 x LDB = 76 clocks
    LDI  R1, 0x67
    LDI  R2, 0x20
    LDI  R3, 0x01
    CFGB R1, R2, R3      # ch1: rise, MSB first, N = 8, core only
    LDI  R0, 0           # WAIT type D; JC index of the watcher bit
    LDI  R7, 33          # places left in data in + 1
    LDI  R6, 0x0E        # mask ch1..ch3, and CTL stop + clear + flush. JC R6 always jumps (ch0 bit 14 = 0)
    LDI  R5, 0x42
    LDI  R1, 1
    LDI  R2, 0x41
    LDI  R3, 0x08
    CTL  R1, R2, R3      # watcher on, host link on
idle:                    # not ready: ch1..ch3 are stopped, the bus may be busy
    LDI  R2, 0x01
    WAIT R2, R2, R0
event:                   # START or STOP: everything else stops, SDA and SCL released
    RCV  R3, 0, 0
    CTL  R6, R6
    JC   R0, start
stop:                    # STOP: get ready
    #@STOP
    CTL  R6, R6
    LDI  R4, 0x1C
    JC   R4, arm         # ch0 L = 0: no event was missed
lost:                    # the core missed an event: no ACK, start again from the next one
    CTL  R6, R6
    LDI  R2, 0x01
    LDI  R3, 0x04
    CTL  R2, R3          # clear L
    JC   R6, idle
arm:
    LDI  R2, 0x0A
    LDI  R3, 1
    CTL  R2, R3          # ch1 and ch3 in one clock, SCL high
    LDI  R4, 0x17
    JC   R4, ready
    JC   R6, event       # a START came first: maybe too late, do it again
ready:
    LDI  R2, 0x01
    LDI  R3, 0x03
    WAIT R2, R2, R3      # START or STOP, or SCL low
    JC   R4, nack        # SCL low without a START (stray pulses, false STOP): let go, or ch3 holds SCL for ever
    #@READY
    RCV  R3, 0, 0
    JC   R0, begun
    JC   R6, stop
begun:                   # START: ch1 and ch3 run already
    LDI  R4, 0x1C
    JC   R4, first
    JC   R6, lost
start:                   # START, not ready
    #@START
    LDI  R2, 0x0A
    LDI  R3, 1
    CTL  R2, R3          # SCL must still be high here
    LDI  R2, 0x01
    LDI  R3, 0xC3
    WAIT R2, R2, R3      # the first SCL low, or START / STOP
    LDI  R4, 0x38
    JC   R4, nack        # E = 0: ch1 has a bit before the first SCL low. Started one SCL pulse too late: no ACK.
    JC   R6, fell
first:                   # data out: empty queue and SCL high = 9 released bits (START high time, address), no hold.
                         # So its next unit is the ACK.
    LDI  R2, 0x01
    LDI  R3, 0xC3
    WAIT R2, R2, R3      # the first SCL low, or START / STOP
fell:
    LDI  R4, 12
sent:
    DJNZ R4, sent        # LDB + 3 clocks after the fall ch3 has taken its released unit: UR = 1
    LDI  R4, 0x7D
    JC   R4, nack        # UR = 0: started too late, ch3 holds SCL (or no SCL fall came). Let go, no ACK.
    LDI  R4, 0x5A
    JC   R4, room        # the host took everything
    JC   R6, full
room:
    LDI  R7, 33
full:
    LDI  R1, 0xFF
    PUSH 3, R1, 0, 0     # low byte of the ACK unit, waits in the staging register: saves time at the ACK
    LDI  R2, 0x27        # mask ch0, ch1 (ch2 and ch5 have no unit), and the index of address bit 7
    LDI  R1, 0xC0
    LDI  R4, 0x37        # indexes loaded early: the address check is short of time
    LDI  R3, 0x26
    WAIT R2, R2, R1      # address byte, or START / STOP
    JC   R4, noaddr      # 1010 000x
    #@ADDR
    JC   R2, nack
    JC   R3, a5
    JC   R6, nack
a5:
    LDI  R4, 0x25
    JC   R4, nack
    LDI  R4, 0x24
    JC   R4, a3
    JC   R6, nack
a3:
    LDI  R4, 0x23
    JC   R4, a2
    JC   R6, nack
a2:
    LDI  R4, 0x22
    JC   R4, a1
    JC   R6, nack
a1:
    LDI  R4, 0x21
    JC   R4, mine
    JC   R6, nack
mine:
    LDI  R4, 0x20
    JC   R4, write
read:
    LDI  R3, 1
    LDI  R4, 0xC3
    WAIT R3, R3, R4      # SCL low, or START / STOP in the high time of the last address bit
    LDI  R4, 0x17
    JC   R4, r3
    JC   R6, event
r3:
    PUSH 3, R5, 0, 1     # ACK, first byte
    LDI  R4, 0x1E
    JC   R4, r2
    JC   R6, nack        # timeout, SCL stuck high: the PUSH is flushed
r2:
    LDI  R1, 0x68        # ch1: N = 9
    LDI  R2, 0x20
    CFGB R1, R2, R3
    LDI  R2, 0x01
    LDI  R4, 0xD2
    WAIT R2, R2, R4      # SCL high: the 9th rise is over
    #@NINTH
    LDI  R2, 0x02
    CTL  R2, R3
    LDI  R4, 0x1E
    JC   R4, r1
    JC   R6, rend        # timeout
r1:
    DJNZ R5, r0
r0:
    PUSH 3, R3, 1, 0
    PUSH 3, R5, 0, 1     # ACK slot released, second byte
    DJNZ R5, rloop
rloop:
    LDI  R2, 0x03
    LDI  R4, 0xC0
    LDI  R1, 0x17        # loaded early: a NACK must be answered within the bus times
    WAIT R2, R2, R4
    JC   R1, rack
    JC   R6, rend
rack:
    #@RACK
    LDI  R4, 0x20        # the controller's ACK bit
    JC   R4, more
rend:                    # NACK, START, STOP or timeout: stop, ch1 back to N = 8. idle finds the event.
    CTL  R6, R6
    LDI  R1, 0x67
    LDI  R2, 0x20
    LDI  R3, 1
    CFGB R1, R2, R3
    JC   R6, idle
more:
    LDI  R4, 0x37
    JC   R4, rend        # no unit: timeout, the ACK bit is an old one
    RCV  R1, 1, 0
    PUSH 3, R3, 1, 0
    PUSH 3, R5, 0, 1
    DJNZ R5, rloop
    JC   R6, rloop
noaddr:                  # START or STOP, or timeout
    LDI  R4, 0x17
    JC   R4, nack
    JC   R6, event
nack:                    # stop = SDA and SCL released, nothing is sent until the next START
    CTL  R6, R6
    JC   R6, idle
write:
    DJNZ R7, accept      # the 1 comes back after the ACK
    LDI  R4, 0x5A        # the store was full at the last look
    JC   R4, empty       # the host took everything since then
    LDI  R7, 1           # the host is still busy: no ACK
    JC   R6, nack
empty:
    LDI  R7, 32
accept:
    #@SLOT
    LDI  R2, 0x04
    LDI  R3, 1
    CTL  R2, R3          # data in first (the 8th SCL rise is over): ch3 holds SCL until the ACK is pushed,
    #@ACK
    PUSH 3, R0, 1, 1     # ACK: {0, 0xFF}. So data in always sees the 9th rise
    LD   R4, [R7]        # only for its R7 + 1
    #@PUSHED
    LDI  R2, 0x05
    LDI  R1, 0xFF
wloop:                   # a byte, START / STOP, or ch3 has sent its unit (type E): the byte is over
    LDI  R3, 0x08
    LDI  R4, 0xC8
    WAIT R2, R3, R4
    LDI  R4, 0x17
    JC   R4, byte
    JC   R6, event
byte:
    #@BYTE
    LDI  R4, 0x57
    JC   R4, nack        # timeout, or the byte is over and data in did not get it (still stopped by a loss)
    RCV  R4, 2, 0
    LDI  R3, 0x5C
    JC   R3, stored      # L = 0: no loss
    LDI  R7, 1
    JC   R6, nack        # dropped
stored:
    DJNZ R7, count
    LDI  R7, 1           # the store was full before: ACK, no second hold, R7 stays 1 until the host took all bytes
    JC   R6, ack
count:
    DJNZ R7, left
    LDI  R7, 1
    LDI  R4, 0x5A        # the 32nd byte: no ACK yet, so ch3 holds SCL
    LDI  R3, 0x17
    LDI  R2, HOLD
h1:
    LDI  R1, 0
h2:
    JC   R4, taken
    JC   R3, h3
    JC   R6, event
h3:
    DJNZ R1, h2
    DJNZ R2, h1
    JC   R6, h4          # timeout: this byte is stored, so ACK it. No second hold before the host took all bytes.
taken:
    LDI  R7, 33
h4:
    LDI  R1, 0xFF
    LDI  R2, 0x05
    JC   R6, ack
left:
    LD   R4, [R7]        # only for its R7 + 1
ack:
    PUSH 3, R1, 0, 1
    JC   R6, wloop
