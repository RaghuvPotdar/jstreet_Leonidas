# SPI controller, up to three devices on one bus (docs/channels.md section 8, example 5).
#
# SCK uio3 (11), MOSI uio4 (12), MISO uio5 (13), shared. CS: uo4, uo5, uo6. The uo pins are high
# from reset, so no device is selected before the program runs.
# ch0, ch1, ch2: RX MISO of device 1, 2, 3. All three read the same pin, only the channel of the
# selected device runs. The host sees the channel number, so it knows the device.
# ch3: TX MOSI. ch4: TX SCK, one 16-bit unit per byte, B clocks per half period.
# ch0 to ch3 follow the SCK loopback. No gates: a channel can look at one CS only.
# The data memory says what to send:
#   each frame: two CS bytes: the pins to pull low, one or two in each byte (0x44 = uo4, 0x54 = uo4 + uo5).
#               One device: the same byte twice (0x44, 0x44, or 0x55, or 0x66).
#               start mask (0x08 + the MISO channel: 0x09, 0x0A, 0x0C), number of parts (1 or more)
#               Broadcast, send only: all CS pins (0x54, 0x66 = uo4 to uo6), start mask 0x08, no MISO
#               channel; the devices must not drive MISO.
#   each part:  index of "store not empty" of the MISO channel (0x1A, 0x3A, 0x5A); broadcast: 0x10
#               (always reads 0: no wait for the host),
#               number of bytes n (1..32), n MOSI bytes
#   0 at the end of the list. Write it at every load: a reset does not clear the data memory, and without
#   the 0 the program goes on with the bytes behind the list. 0 parts or 0 bytes mean 256.
# The bytes are loaded before CS goes low. A frame over 32 bytes is sent in parts: SCK pauses at
# its idle level and CS stays low while the next part is loaded.
# Before each part the program waits until the host has taken all bytes of this device, so the
# receive store cannot overflow. No time limit: if the host stops, SPI stops.
# The bytes are queued with ch3 and ch4 stopped: a PUSH next to a running queue can be lost
# (section 2.1). The start of ch3 puts bit 0 on MOSI. While they are stopped the core holds SCK
# at its idle level and MOSI low.
# The two CS bytes act one after the other: LEAD counts from the last CS that goes low, LAG to the first
# that goes high, GAP from the last that goes high.
# From the data sheets of the devices, in clocks: LEAD = CS low before the first SCK edge,
# LAG = CS low after the last SCK edge (never less than half an SCK period), GAP = CS high between
# frames.
# Speed: SCK = 60 MHz / (2 x B x 2^E), B = 1..255 or 0 (= 256), BE = E << 5, E = 0..7. B x 2^E >= 3.
# Mode (the same for all devices): SCKU, SCKRS, EDGE. CPOL 0: 0x55, 0x81. CPOL 1: 0xAA, 0x89.
# EDGE = the sampling edge: mode 0 and 3 rise (0x67), mode 1 and 2 fall (0xA7).
.equ CPOL,  0
.equ SCKU,  0x55
.equ SCKRS, 0x81
.equ EDGE,  0x67
.equ B,     3
.equ BE,    0x00
.equ LEAD,  6
.equ LAG,   6
.equ GAP,   6
    LDI  R5, 0xBC        # MOSI low, SCK idle from the core, before any channel looks at SCK
    LDI  R6, 1
    PSET R5, 0, CPOL, R6
    LDI  R1, 0x0B        # DPIN SCK (11)
    LDI  R2, 0x80        # ch4
    LDI  R3, B
    CFGA R1, R2, R3
    LDI  R1, 0x0F        # period, LSB first, N = 16
    LDI  R2, SCKRS       # ch4, TX, IL = CPOL
    LDI  R3, BE
    CFGB R1, R2, R3
    LDI  R3, 0
    LDI  R1, 0xBC        # CPIN SCK, DPIN MOSI (12)
    LDI  R2, 0x60        # ch3, no gate
    CFGA R1, R2, R3
    LDI  R4, EDGE
    LDI  R2, 0x61        # ch3, TX, IL = 0
    CFGB R4, R2, R3
    LDI  R1, 0xBD        # CPIN SCK, DPIN MISO (13)
    LDI  R2, 0x00        # ch0, RX, no gate
    CFGA R1, R2, R3
    CFGB R4, R2, R3
    LDI  R2, 0x20        # ch1, the same
    CFGA R1, R2, R3
    CFGB R4, R2, R3
    LDI  R2, 0x40        # ch2, the same
    CFGA R1, R2, R3
    CFGB R4, R2, R3
    LDI  R1, 0x00
    LDI  R3, 0x08        # link on, R = 4, W = 256
    CTL  R1, R2, R3      # R2 = 0x40: link load
    LDI  R7, 0
frame:
    LD   R5, [R7]        # first CS byte
    SNEQ R5, 0
    JMP  done            # 0: end of the list
    LD   R0, [R7]        # second CS byte
    LD   R1, [R7]        # start mask
    LD   R2, [R7]        # number of parts
part:
    LD   R4, [R7]        # "store not empty"
    LDI  R3, 0x1F        # always jumps
busy:
    JC   R4, taken
    JC   R3, busy
taken:
    LD   R6, [R7]        # number of bytes
    LDI  R3, SCKU
byte:
    LD   R4, [R7]
    PUSH 3, R4, 0, 1
    PUSH 4, R3, 0, 0     # one SCK unit per byte
    PUSH 4, R3, 1, 1
    DJNZ R6, byte
    LDI  R6, 1
    CTL  R1, R6          # start MOSI (bit 0) and the MISO channel of this device
    LDI  R4, LEAD
    PSET R5, 0, R6       # CS low (from the second part on it is low already)
    PSET R0, 0, R4
    LDI  R3, 0x10
    CTL  R3, R6          # start SCK
    LDI  R4, 0x09        # type E on ch4: all SCK units sent
    WAIT R3, R3, R4
    LDI  R6, LAG
    PSET R5, 0, R6       # CS stays low
    LDI  R6, 2
    CTL  R3, R6          # stop SCK
    CTL  R1, R6          # stop MOSI and MISO, received bytes stay in the store
    DJNZ R2, part
    PSET R5, 1, R6       # CS high
    LDI  R6, GAP
    PSET R0, 1, R6
    JMP  frame
done:
    HALT
