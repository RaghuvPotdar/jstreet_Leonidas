import pytest

from assemble import assemble


@pytest.mark.parametrize("src", ["LDI R0, 300", "LDI R0, -1", "DJNZ R1, 256", "JL R0, 0x1FF"])
def test_rejects_out_of_range_operand(src):
    with pytest.raises(ValueError, match="0..255"):
        assemble(src)


def test_rejects_duplicate_label():
    with pytest.raises(ValueError, match="duplicate label"):
        assemble("x:\nHALT\nx:\nHALT\n")


def test_edges_still_assemble():
    assert assemble("LDI R0, 255\nJL R0, 0\nx:\nDJNZ R1, x") == [0x00FF, 0x6000, 0x3102]


@pytest.mark.parametrize("word", [0x9000, 0xA000, 0xB000, 0xC000, 0xD000])
def test_free_opcodes_have_no_mnemonic(word):
    # 1001..1101 are reserved no-ops (the old RX ops). 1110 is ST, 1111 is CH (docs/channels.md section 4).
    import assemble as asm

    ops = {v for k, v in vars(asm).items() if k.startswith("OP_")}
    assert word >> 12 not in ops


@pytest.mark.parametrize("src", ["CAP R5", "SMP R6, R3", "HCFG R1, R2, R3", "LDH", "ODO R4, R7", "HLNK R0, R1, R2"])
def test_removed_mnemonics_reject(src):
    with pytest.raises(ValueError):
        assemble(src)


# Hand-encoded from docs/channels.md section 4, not from the encoder functions.
# CH: 1111 | [11:9] a | [8:6] b | [5:3] c | [2:0] fn.
@pytest.mark.parametrize(
    "src, word",
    [
        ("CFGA R1, R2, R3", 0xF298),         # 1111 001 010 011 000
        ("CFGB R7, R6, R5", 0xFFA9),         # 1111 111 110 101 001
        ("PUSH 5, R3, 2, 1", 0xFAEA),        # 1111 101 011 10 1 010
        ("PUSH 0, R4, 3, 0", 0xF132),        # 1111 000 100 11 0 010
        ("CTL R6, R1", 0xFC43),              # 1111 110 001 000 011
        ("CTL R6, R1, R5", 0xFC6B),          # 1111 110 001 101 011 (Rd = link settings)
        ("WAIT R1, R2, R4", 0xF2A4),         # 1111 001 010 100 100
        ("RCV R3, 6, 1", 0xF795),            # 1111 011 110 01 0 101
        ("JC R5, 0x12", 0x6B12),             # 0110 101 1 00010010
        ("x:\nJC R0, x", 0x6100),            # 0110 000 1 00000000
    ],
)
def test_ch_opcodes(src, word):
    assert assemble(src) == [word]


# docs/isa.md: 1110 | [11:9] Rs | [8:6] Rm | 0
@pytest.mark.parametrize("src, word", [("ST [R5], R1", 0xE340), ("ST [R0], R7", 0xEE00), ("ST [R6], R6", 0xED80)])
def test_st(src, word):
    assert assemble(src) == [word]


@pytest.mark.parametrize("src", ["ST [R5]", "ST [R5], R1, 0", "ST [R8], R1"])
def test_st_rejects_bad_operands(src):
    with pytest.raises(ValueError):
        assemble(src)


def test_jc_is_jl_with_bit8():
    assert assemble("JC R2, 7")[0] == assemble("JL R2, 7")[0] | 0x100


@pytest.mark.parametrize(
    "src",
    ["CFGA R1, R2", "CTL R1", "CTL R1, R2, R3, R4", "WAIT R1, R2", "PUSH 1, R2, 0", "RCV R1, 2",
     "JC R1", "PUSH 8, R1, 0, 0", "PUSH 0, R1, 4, 0", "PUSH 0, R1, 0, 2", "RCV R1, 8, 0",
     "RCV R1, 0, 4", "JC R0, 256"],
)
def test_ch_opcodes_reject_bad_operands(src):
    with pytest.raises(ValueError):
        assemble(src)
