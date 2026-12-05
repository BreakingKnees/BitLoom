import pytest
from bitloom.asm import assemble
from bitloom.model import BitLoom, R

RUN, LOOPBACK, TXCHAIN = 0x1, 0x4, 0x10


def make(prog, div=4, k=1, pat0=0, pat1=1, diff=0, lsb=True, idle=1, stuff=0, **regs):
    m = BitLoom()
    words, _ = assemble(prog)
    m.load(words)
    m.write(R["CLKDIV"], div)
    m.write(R["SHAPE"], (k - 1) | (diff << 3))
    m.write(R["SHAPE_PAT"], pat0 | (pat1 << 8))
    m.write(R["SHIFT"], (0 if lsb else 1) | (idle << 12))
    m.write(R["STUFF"], stuff)
    for name, v in regs.items():
        m.write(R[name], v)
    m.pad_in = 0x1FFF
    return m


def levels(m):
    """TX line per cycle with idle shown as 1."""
    return [1 if v is None else v for v in m.wave]


def uart_decode(wave, div):
    out, i = [], 1
    while i < len(wave):
        if wave[i - 1] == 1 and wave[i] == 0:
            mid = i + div // 2
            if mid + 9 * div >= len(wave):
                break
            bits_ = [wave[mid + (b + 1) * div] for b in range(8)]
            assert wave[mid + 9 * div] == 1, "stop bit missing"
            out.append(sum(b << n for n, b in enumerate(bits_)))
            i = mid + 9 * div
        i += 1
    return out


UART_TX = """
loop:
    pull
    tx.const 0, 1
    tx 8
    tx.const 1, 1
    jmp loop
"""


def test_uart_tx_through_chain():
    m = make(UART_TX, div=6)
    for b in (0x55, 0xA3, 0x00):
        m.write(R["TXFIFO"], b)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(6 * 10 * 3 + 40)
    assert uart_decode(levels(m), 6) == [0x55, 0xA3, 0x00]


def test_back_to_back_bits_have_no_gap():
    m = make(UART_TX, div=3)
    m.write(R["TXFIFO"], 0xFF)
    m.write(R["TXFIFO"], 0xFF)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(100)
    w = m.wave
    first = next(i for i, v in enumerate(w) if v is not None)
    last = max(i for i, v in enumerate(w) if v is not None)
    assert all(v is not None for v in w[first:first + 30]), "gap inside a frame"


def ref_stuff(bits_, n):
    out, run, last = [], 0, None
    for b in bits_:
        out.append(b)
        run = run + 1 if b == last else 1
        last = b
        if run == n:
            out.append(b ^ 1)
            last, run = b ^ 1, 1
    return out


@pytest.mark.parametrize("word", [0x0000, 0xFFFF, 0x07C1, 0xF0F0, 0x1234])
def test_stuffing_matches_reference(word):
    prog = """
        pull
        tx 16 stuff
        ctl halt
    """
    m = make(prog, div=1, lsb=False, stuff=5)
    m.write(R["TXFIFO"], word)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(60)
    got = [v for v in m.wave if v is not None]
    data = [(word >> (15 - i)) & 1 for i in range(16)]
    assert got == ref_stuff(data, 5)


def test_unstuffed_tail_resets_run():
    prog = """
        tx.const 0, 4 stuff
        tx.const 0, 4
        ctl halt
    """
    m = make(prog, div=1, stuff=5)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(30)
    assert [v for v in m.wave if v is not None] == [0] * 8


# ---- CRC against the reveng catalogue check values ("123456789") ----
CATALOG = [
    # name, width, poly, init, refin, refout, xorout, check
    ("CRC-15/CAN", 15, 0x4599, 0x0000, False, False, 0x0000, 0x059E),
    ("CRC-5/USB", 5, 0x05, 0x1F, True, True, 0x1F, 0x19),
    ("CRC-16/USB", 16, 0x8005, 0xFFFF, True, True, 0xFFFF, 0xB4C8),
    ("CRC-16/IBM-3740", 16, 0x1021, 0xFFFF, False, False, 0x0000, 0x29B1),
    ("CRC-8/SMBUS", 8, 0x07, 0x00, False, False, 0x00, 0xF4),
]


def rev(v, w):
    return int(f"{v:0{w}b}"[::-1], 2)


@pytest.mark.parametrize("name,w,poly,init,refin,refout,xorout,check", CATALOG)
def test_crc_unit_matches_catalog(name, w, poly, init, refin, refout, xorout, check):
    m = BitLoom()
    m.write(R["CRC_POLY"], poly)
    m.write(R["CRC_CFG"], (w - 1) | (1 << 4))
    m.write(R["CRC_XOROUT"], xorout)
    m.crc = init
    for byte in b"123456789":
        order = range(8) if refin else range(7, -1, -1)
        for i in order:
            m.crc_bit((byte >> i) & 1)
    reg = rev(m.crc, w) if refout else m.crc
    assert reg ^ xorout == check, name
    # the bits we put on the wire are what a receiver feeding wire order expects
    wire = m.crc_residue_bits()
    expect_val = check
    expect = [(expect_val >> i) & 1 for i in (range(w) if refout else range(w - 1, -1, -1))]
    assert wire == expect, name


def test_crc_emit_on_wire_and_residue():
    """CAN-style: data + CRC-15 sent MSB-first; a receiver LFSR over all bits ends at 0."""
    prog = """
        ctl crc_init
        pull
        tx 16 crc
        crc.emit
        ctl halt
    """
    m = make(prog, div=1, lsb=False, CRC_POLY=0x4599, CRC_CFG=14 | 16)
    m.write(R["TXFIFO"], 0xBEEF)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(80)
    wire = [v for v in m.wave if v is not None]
    assert len(wire) == 31
    rx = BitLoom()
    rx.write(R["CRC_POLY"], 0x4599)
    rx.write(R["CRC_CFG"], 14)
    for b in wire:
        rx.crc_bit(b)
    assert rx.crc == 0


# ---- symbol shaper ----
def shaped(prog_bits, div, k, pat0, pat1, diff=0):
    prog = "pull\ntx 8\nctl halt"
    m = make(prog, div=div, k=k, pat0=pat0, pat1=pat1, diff=diff, lsb=False)
    m.write(R["TXFIFO"], prog_bits << 8)   # MSB-first: data is left-aligned in OSR
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(8 * k * div + 20)
    return [v for v in m.wave if v is not None]


def test_manchester():
    got = shaped(0b10110000, 1, 2, 0b10, 0b01)
    assert got == [0, 1, 1, 0, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1, 0]


def test_ws2812_patterns():
    got = shaped(0b10000000, 2, 3, 0b100, 0b110)
    assert got[:6] == [1, 1, 1, 1, 0, 0]
    assert got[6:12] == [1, 1, 0, 0, 0, 0]


def test_nrzi_usb_style():
    # DIFF mode, K=1: 0 -> toggle, 1 -> keep (PAT0=1 toggle, PAT1=0 keep)
    got = shaped(0b00000001, 1, 1, 1, 0, diff=1)
    # starting from line=1: seven toggles then a keep
    assert got == [0, 1, 0, 1, 0, 1, 0, 0]


# ---- bit monitor / arbitration ----
ARB = """
    pull
    tx 8 mon
    jmp mon, lost
    ctl irq 0
    ctl halt
lost:
    ctl irq 1
    ctl halt
"""


def test_arbitration_won_when_bus_follows_us():
    m = make(ARB, div=8, lsb=False, MON_SAMPLE=6, PINMODE=0x01, PINCFG0=0x00, IRQ_EN=0xF00)
    m.write(R["TXFIFO"], 0b10101010 << 8)
    m.write(R["CTRL"], RUN | TXCHAIN)
    m.run(200)
    assert m.halted and m.irq_bits == 0b01


def test_arbitration_lost_releases_line():
    m = make(ARB, div=8, lsb=False, MON_SAMPLE=6, PINMODE=0x01, PINCFG0=0x00)
    m.write(R["TXFIFO"], 0b11111111 << 8)
    m.write(R["CTRL"], RUN | TXCHAIN)
    for cyc in range(200):
        m.pad_in = 0x1FFE if 20 <= cyc < 40 else 0x1FFF   # another node drives dominant
        m.step()
    assert m.halted and m.irq_bits == 0b10
    lvl, oe = m.outputs()
    assert oe & 1 == 0, "pin must be released after losing arbitration"
