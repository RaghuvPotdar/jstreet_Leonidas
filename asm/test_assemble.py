import pytest

from assemble import assemble


@pytest.mark.parametrize("src", ["LDI R0, 300", "LDI R0, -1", "SNEQ R0, 256", "SNEQ R0, -1"])
def test_rejects_out_of_range_operand(src):
    with pytest.raises(ValueError, match="0..255"):
        assemble(src)


@pytest.mark.parametrize("src", ["x:\nHALT\nx:\nHALT", ".equ x, 1\n.equ x, 2\nHALT", ".equ x, 1\nx:\nHALT", "x:\nHALT\n.equ x, 1"])
def test_rejects_a_name_used_twice(src):
    with pytest.raises(ValueError, match=r"\bx\b"):
        assemble(src)


def test_edges_still_assemble():
    assert assemble("LDI R0, 255\nJL R0, 0\nx:\nDJNZ R1, x") == [0x00FF, 0x6000, 0x3102]


@pytest.mark.parametrize("word", [0xB000, 0xC000, 0xD000])
def test_free_opcodes_have_no_mnemonic(word):
    # docs/isa.md: 1011..1101 are reserved no-ops.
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
        ("JC R5, 0x12", 0x9A12),             # 1001 101 0 00010010
        ("x:\nJC R0, x", 0x9000),            # 1001 000 0 00000000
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


@pytest.mark.parametrize(
    "src",
    ["CFGA R1, R2", "CTL R1", "CTL R1, R2, R3, R4", "WAIT R1, R2", "PUSH 1, R2, 0", "RCV R1, 2",
     "JC R1", "PUSH 8, R1, 0, 0", "PUSH 0, R1, 4, 0", "PUSH 0, R1, 0, 2", "RCV R1, 8, 0",
     "RCV R1, 0, 4", "JC R0, 512"],
)
def test_ch_opcodes_reject_bad_operands(src):
    with pytest.raises(ValueError):
        assemble(src)


# --- 512 words, jumps, SEQ / SNEQ (docs/isa.md: Targets, HALT, JMP, SEQ).

@pytest.mark.parametrize("src, word", [("HALT", 0x4000), ("JMP 0", 0x4800), ("JMP 255", 0x48FF),
                                       ("JMP 256", 0x4900), ("JMP 511", 0x49FF), ("x:\nJMP x", 0x4800)])
def test_jmp(src, word):
    assert assemble(src) == [word]


@pytest.mark.parametrize("src", ["JMP", "JMP 512", "JMP -1", "JMP 1, 2"])
def test_jmp_rejects(src):
    with pytest.raises(ValueError):
        assemble(src)


# DJNZ: 0011 | target bit 8 | Rn | target 7:0. JL: 0110 | Rp | target(9). JC: 1001 | Rp | target(9).
@pytest.mark.parametrize("src, word", [("DJNZ R1, 0", 0x3100), ("DJNZ R1, 255", 0x31FF), ("DJNZ R1, 256", 0x3900),
                                       ("DJNZ R7, 511", 0x3FFF), ("JL R1, 0", 0x6200), ("JL R1, 255", 0x62FF),
                                       ("JL R1, 256", 0x6300), ("JL R7, 511", 0x6FFF), ("JC R1, 255", 0x92FF),
                                       ("JC R1, 256", 0x9300), ("JC R7, 511", 0x9FFF)])
def test_9_bit_targets(src, word):
    assert assemble(src) == [word]


@pytest.mark.parametrize("op", ["DJNZ R1,", "JL R1,", "JC R1,", "JMP"])
def test_rejects_bad_targets(op):
    for to in ("512", "-1"):
        with pytest.raises(ValueError):
            assemble(f"{op} {to}")
    # A label behind the last word: there is nothing to jump to. The error names the label.
    with pytest.raises(ValueError, match=r"\bnowhere\b"):
        assemble(f"HALT\n{op} nowhere\nHALT\nnowhere:")
    assert len(assemble(f"HALT\n{op} last\nlast:\nHALT")) == 3


# 1010 | 0 | Rn | number(8), and 1010 | 1 | Rn | Rm | N | 0000 with N = 0 SEQ, 1 SNEQ.
@pytest.mark.parametrize("src, word", [("SNEQ R0, 0", 0xA000), ("SNEQ R4, 0xA0", 0xA4A0), ("SNEQ R7, 255", 0xA7FF),
                                       (".equ K, 7\nSNEQ R2, K", 0xA207), ("SEQ R0, R0", 0xA800), ("SEQ R4, R5", 0xACA0),
                                       ("SEQ R7, R7", 0xAFE0), ("SNEQ R0, R0", 0xA810), ("SNEQ R4, R5", 0xACB0)])
def test_seq(src, word):
    assert assemble(src) == [word]


@pytest.mark.parametrize("src", ["SEQ R1, 5", "SEQ R1", "SNEQ R1", "SNEQ R8, 1", "SNEQ R1, R8", "SEQ R1, R2, R3"])
def test_seq_rejects(src):
    with pytest.raises(ValueError, match="SNEQ.*register" if src == "SEQ R1, 5" else None):
        assemble(src)


def test_memory_holds_512_words():
    assert assemble("HALT\n" * 512) == [0x4000] * 512
    with pytest.raises(ValueError, match="512"):
        assemble("HALT\n" * 513)


def test_one_line_is_one_word(capsys):
    """Jumps between any two places add nothing and print nothing. 512 words with far jumps fit."""
    words = assemble("a:\nDJNZ R1, b\nJL R2, b\nJC R3, b\n" + "HALT\n" * 505 + "b:\nDJNZ R1, a\nJL R2, a\nJC R3, a\nJMP a")
    assert words == [0x39FC, 0x65FC, 0x97FC] + [0x4000] * 505 + [0x3100, 0x6400, 0x9600, 0x4800]
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")
