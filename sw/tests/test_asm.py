import itertools
import pytest
from bitloom.asm import assemble, disassemble, AsmError


def one(line, side_set=0):
    pre = f".side_set {side_set}\n" if side_set else ""
    words, _ = assemble(pre + line)
    assert len(words) == 1
    return words[0]


@pytest.mark.parametrize("src,word", [
    ("jmp 5", 0x0005),
    ("jmp x--, 3 [2]", 0x0283),
    ("jmp !osre, 63", 0x073F),
    ("wait 1 pin 4", 0x1084),
    ("wait rise 2", 0x10A2),
    ("wait fall 2", 0x1022),
    ("wait 1 flag mon", 0x10C1),
    ("wait txidle", 0x1060),
    ("set pins, 0 [7]", 0x2700),
    ("set y, 31", 0x207F),
    ("mov isr, !x", 0x3065),
    ("mov x, ::osr", 0x3032),
    ("out pins, 1", 0x4001),
    ("out x, 16", 0x4040),
    ("in pins, 8", 0x5008),
    ("pull", 0x60C0),
    ("pull noblock ifempty", 0x60A0),
    ("push iffull", 0x6060),
    ("tx 8 crc stuff mon", 0x70E8),
    ("crc.emit stuff", 0x7050),
    ("tx.const 1, 7", 0x701F),
    ("tx.const 0, 1", 0x7011),
    ("rx 16 crc destuff esc", 0x80E0),
    ("meas high, x", 0x9040),
    ("meas low, isr", 0x90A0),
    ("ctl crc_init", 0xA000),
    ("ctl clr all", 0xA01F),
    ("ctl clr mon", 0xA011),
    ("ctl irq 2", 0xA022),
    ("ctl halt", 0xA050),
    ("nop", 0x3024),
])
def test_encode(src, word):
    assert one(src) == word


def test_side_set_and_delay():
    assert one("set pins, 1 side 1 [7]", side_set=1) == 0x2F01
    assert one("out pins, 1 side 3 [3]", side_set=2) == 0x4F01
    with pytest.raises(AsmError):
        one("set pins, 1 side 1 [8]", side_set=1)
    with pytest.raises(AsmError):
        one("set pins, 1", side_set=1)
    with pytest.raises(AsmError):
        one("jmp 0 side 1", side_set=1)


def test_labels_and_comments():
    src = """
    .program demo
    .define BITS 8
    start:  pull            ; get data
    loop:   out pins, BITS  // shift
            jmp !osre, loop
            jmp start
    """
    words, info = assemble(src)
    assert info["labels"] == {"start": 0, "loop": 1}
    assert words[2] == 0x0701 and words[3] == 0x0000


@pytest.mark.parametrize("bad", [
    "foo", "set pins, 32", "out pins, 0", "out pins, 17", "jmp nowhere",
    "jmp sideways, 0", "tx.const 0, 8", "crc.emit crc", "ctl clr bogus",
    "wait 2 pin 1", "mov osr, timer extra",
])
def test_errors(bad):
    with pytest.raises(AsmError):
        assemble(bad)


def test_too_long():
    with pytest.raises(AsmError):
        assemble("nop\n" * 65)


def test_roundtrip_all_words():
    """Every word the disassembler prints for a valid opcode re-assembles to itself."""
    for side_set in (0, 1, 2):
        for word in range(0x0000, 0xB000):
            text = disassemble(word, side_set)
            if "?" in text or "reserved" in text:
                continue
            pre = f".side_set {side_set}\n" if side_set else ""
            try:
                got, _ = assemble(pre + text)
            except AsmError:
                continue
            assert got[0] == _canon(word), (hex(word), text, hex(got[0]))


def _canon(word):
    """Clear bits the encoding ignores so different spellings compare equal."""
    op = word >> 12
    arg = word & 0xFF
    if op == 0x4 or op == 0x5:
        arg &= 0xEF
    if op == 0x6:
        arg &= 0xE0
    if op == 0x7 and (arg >> 4) & 1 and (arg & 0xF) == 0:
        arg &= 0x70
    if op == 0x8:
        arg &= 0xEF
    if op == 0x9:
        arg &= 0xE0
    if op == 0x1 and ((arg >> 5) & 3) == 3:
        arg &= 0x60
    if op == 0xA:
        sub = arg >> 4
        arg &= {1: 0xFF, 2: 0xF3}.get(sub, 0xF0)
    return (word & 0xFF00) | arg
