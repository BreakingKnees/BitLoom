"""BitLoom assembler and disassembler.

Syntax (pioasm-like):
    .side_set N            side-set bits taken from the SD field (0..2)
    .define NAME value
    label:
    mnemonic args [side V] [[delay]]     ; or // comments

Examples:
    pull                     ; blocking pull
    set pins, 0  side 1 [3]
    out pins, 1
    jmp x--, loop
    wait 0 pin 2 / wait rise 2 / wait 1 flag mon / wait txidle
    tx 8 crc stuff mon       ; 8 bits through the TX chain with tags
    crc.emit stuff mon       ; send CRC residue
    rx 8 crc destuff esc
    meas high, x
    ctl crc_init / ctl clr 0b111 / ctl irq 1 / ctl idle / ctl release / ctl halt
"""
import re
import sys
from . import isa


class AsmError(Exception):
    def __init__(self, msg, line=None):
        super().__init__(f"line {line}: {msg}" if line else msg)


def _num(tok, defines, line):
    tok = tok.strip().lower()
    if tok in defines:
        return defines[tok]
    try:
        return int(tok, 0)
    except ValueError:
        raise AsmError(f"bad number '{tok}'", line)


def _field(val, bits, what, line):
    if not 0 <= val < (1 << bits):
        raise AsmError(f"{what} {val} does not fit in {bits} bits", line)
    return val


def _lookup(table, key, what, line):
    if key not in table:
        raise AsmError(f"unknown {what} '{key}' (expected one of {', '.join(table)})", line)
    return table[key]


def _count16(n, line):
    if not 1 <= n <= 16:
        raise AsmError(f"bit count {n} must be 1..16", line)
    return n & 0xF


def _split_suffix(text, line):
    delay = None
    side = None
    m = re.search(r"\[([^\]]+)\]\s*$", text)
    if m:
        delay = m.group(1)
        text = text[: m.start()].strip()
    m = re.search(r"\bside\s+(\S+)\s*$", text)
    if m:
        side = m.group(1)
        text = text[: m.start()].strip()
    return text, side, delay


def assemble(src):
    """Return (words, info) where info holds labels and side_set."""
    defines = {}
    labels = {}
    side_count = 0
    stmts = []

    for lineno, raw in enumerate(src.splitlines(), 1):
        text = re.split(r";|//", raw, maxsplit=1)[0].strip()
        if not text:
            continue
        while True:
            m = re.match(r"^([A-Za-z_]\w*)\s*:\s*(.*)$", text)
            if not m:
                break
            name = m.group(1).lower()
            if name in labels:
                raise AsmError(f"duplicate label '{name}'", lineno)
            labels[name] = len(stmts)
            text = m.group(2).strip()
        if not text:
            continue
        if text.startswith("."):
            parts = text.split()
            d = parts[0].lower()
            if d == ".side_set":
                side_count = _num(parts[1], defines, lineno)
                if side_count not in (0, 1, 2):
                    raise AsmError(".side_set must be 0, 1 or 2", lineno)
                if stmts:
                    raise AsmError(".side_set must come before instructions", lineno)
            elif d == ".define":
                defines[parts[1].lower()] = _num(parts[2], defines, lineno)
            elif d == ".program":
                pass
            else:
                raise AsmError(f"unknown directive {d}", lineno)
            continue
        stmts.append((lineno, text))

    if len(stmts) > isa.PROG_DEPTH:
        raise AsmError(f"program has {len(stmts)} instructions, max {isa.PROG_DEPTH}")

    words = [_encode(text, lineno, labels, defines, side_count) for lineno, text in stmts]
    return words, {"labels": labels, "side_set": side_count}


def _encode(text, line, labels, defines, side_count):
    body, side, delay = _split_suffix(text, line)
    parts = body.replace(",", " ").split()
    mn = parts[0].lower()
    args = [a.lower() for a in parts[1:]]

    if mn == "jmp":
        if side is not None:
            raise AsmError("jmp cannot side-set (format J)", line)
        d = _field(_num(delay, defines, line) if delay else 0, 2, "jmp delay", line)
        if len(args) == 1:
            cond, target = "always", args[0]
        elif len(args) == 2:
            cond, target = args
        else:
            raise AsmError("jmp expects [cond,] label", line)
        c = _lookup(isa.JMP_COND, cond, "jmp condition", line)
        if target in labels:
            addr = labels[target]
        else:
            addr = _num(target, defines, line)
        _field(addr, 6, "jmp target", line)
        return (isa.OP["jmp"] << 12) | (c << 8) | (d << 6) | addr

    delay_bits = 4 - side_count
    sv = 0
    if side_count:
        if side is None:
            raise AsmError(f".side_set {side_count} requires 'side' on every instruction", line)
        sv = _field(_num(side, defines, line), side_count, "side value", line)
    elif side is not None:
        raise AsmError("'side' used without .side_set", line)
    dv = _field(_num(delay, defines, line) if delay else 0, delay_bits, "delay", line)
    sd = (sv << delay_bits) | dv

    op, arg = _encode_arg(mn, args, line, defines)
    return (op << 12) | (sd << 8) | arg


def _encode_arg(mn, args, line, defines):
    O = isa.OP
    if mn == "wait":
        if args == ["txidle"]:
            return O["wait"], (isa.WAIT_SRC["txidle"] << 5)
        if len(args) == 2 and args[0] in ("rise", "fall"):
            pol = 1 if args[0] == "rise" else 0
            idx = _field(_num(args[1], defines, line), 5, "pin", line)
            return O["wait"], (pol << 7) | (isa.WAIT_SRC["edge"] << 5) | idx
        if len(args) == 3 and args[1] in ("pin", "flag"):
            pol = _field(_num(args[0], defines, line), 1, "polarity", line)
            if args[1] == "pin":
                idx = _field(_num(args[2], defines, line), 5, "pin", line)
            else:
                idx = _lookup(isa.FLAGS, args[2], "flag", line)
            return O["wait"], (pol << 7) | (isa.WAIT_SRC[args[1]] << 5) | idx
        raise AsmError("wait expects: <0|1> pin N | rise N | fall N | <0|1> flag NAME | txidle", line)

    if mn == "set":
        if len(args) != 2:
            raise AsmError("set expects dst, imm", line)
        dst = _lookup(isa.SET_DST, args[0], "set destination", line)
        imm = _field(_num(args[1], defines, line), 5, "set immediate", line)
        return O["set"], (dst << 5) | imm

    if mn == "mov":
        if len(args) != 2:
            raise AsmError("mov expects dst, src", line)
        dst = _lookup(isa.MOV_DST, args[0], "mov destination", line)
        s = args[1]
        op = 0
        for prefix, code in (("::", 2), ("!", 1), ("~", 1)):
            if s.startswith(prefix):
                op, s = code, s[len(prefix):]
                break
        src = _lookup(isa.MOV_SRC, s, "mov source", line)
        return O["mov"], (dst << 5) | (src << 2) | op

    if mn == "out":
        if len(args) != 2:
            raise AsmError("out expects dst, n", line)
        dst = _lookup(isa.OUT_DST, args[0], "out destination", line)
        return O["out"], (dst << 5) | _count16(_num(args[1], defines, line), line)

    if mn == "in":
        if len(args) != 2:
            raise AsmError("in expects src, n", line)
        src = _lookup(isa.IN_SRC, args[0], "in source", line)
        return O["in"], (src << 5) | _count16(_num(args[1], defines, line), line)

    if mn in ("push", "pull"):
        block, cond = 1, 0
        for a in args:
            if a == "block":
                block = 1
            elif a == "noblock":
                block = 0
            elif (mn == "push" and a == "iffull") or (mn == "pull" and a == "ifempty"):
                cond = 1
            else:
                raise AsmError(f"bad {mn} option '{a}'", line)
        return O["pushpull"], ((mn == "pull") << 7) | (block << 6) | (cond << 5)

    if mn in ("tx", "crc.emit", "tx.const"):
        tags = {"crc": 0, "stuff": 0, "mon": 0}
        rest = []
        for a in args:
            if a in tags:
                tags[a] = 1
            else:
                rest.append(a)
        if mn == "crc.emit":
            if rest:
                raise AsmError("crc.emit takes only tags (stuff, mon)", line)
            if tags["crc"]:
                raise AsmError("crc.emit cannot carry the crc tag", line)
            n, src = 0, 1
        elif mn == "tx.const":
            if len(rest) != 2:
                raise AsmError("tx.const expects bit, count", line)
            bit = _field(_num(rest[0], defines, line), 1, "constant bit", line)
            cnt = _num(rest[1], defines, line)
            if not 1 <= cnt <= 7:
                raise AsmError("tx.const count must be 1..7", line)
            n, src = (bit << 3) | cnt, 1
        else:
            if len(rest) != 1:
                raise AsmError("tx expects a bit count", line)
            n, src = _count16(_num(rest[0], defines, line), line), 0
        return O["tx"], (tags["crc"] << 7) | (tags["stuff"] << 6) | (tags["mon"] << 5) | (src << 4) | n

    if mn == "rx":
        tags = {"crc": 0, "destuff": 0, "esc": 0}
        rest = []
        for a in args:
            if a in tags:
                tags[a] = 1
            else:
                rest.append(a)
        if len(rest) != 1:
            raise AsmError("rx expects a bit count", line)
        n = _count16(_num(rest[0], defines, line), line)
        return O["rx"], (tags["crc"] << 7) | (tags["destuff"] << 6) | (tags["esc"] << 5) | n

    if mn == "meas":
        if len(args) != 2:
            raise AsmError("meas expects what, dst", line)
        what = _lookup(isa.MEAS_WHAT, args[0], "meas event", line)
        dst = _lookup(isa.MEAS_DST, args[1], "meas destination", line)
        return O["meas"], (what << 6) | (dst << 5)

    if mn == "ctl":
        if not args:
            raise AsmError("ctl expects a sub-operation", line)
        sub = _lookup(isa.CTL_SUB, args[0], "ctl operation", line)
        p = 0
        if args[0] == "clr":
            if len(args) != 2:
                raise AsmError("ctl clr expects a flag name or 'all'", line)
            p = 0xF if args[1] == "all" else _lookup(isa.FLAGS, args[1], "flag", line)
        elif args[0] == "irq":
            if len(args) != 2:
                raise AsmError("ctl irq expects a bit number 0..3", line)
            p = _field(_num(args[1], defines, line), 2, "irq bit", line)
        elif len(args) != 1:
            raise AsmError(f"ctl {args[0]} takes no parameter", line)
        return O["ctl"], (sub << 4) | p

    if mn == "nop":
        return O["mov"], (isa.MOV_DST["x"] << 5) | (isa.MOV_SRC["x"] << 2)

    raise AsmError(f"unknown instruction '{mn}'", line)


def disassemble(word, side_count=0):
    op = (word >> 12) & 0xF
    if op == isa.OP["jmp"]:
        c = (word >> 8) & 0xF
        d = (word >> 6) & 0x3
        t = word & 0x3F
        s = f"jmp {t}" if c == 0 else f"jmp {isa.JMP_COND_NAME[c]}, {t}"
        return s + (f" [{d}]" if d else "")
    sd = (word >> 8) & 0xF
    arg = word & 0xFF
    dbits = 4 - side_count
    delay = sd & ((1 << dbits) - 1)
    side = sd >> dbits
    name = isa.OP_NAME.get(op)
    if name == "wait":
        pol, src, idx = arg >> 7, (arg >> 5) & 3, arg & 0x1F
        if src == 3:
            body = "wait txidle"
        elif src == 1:
            body = f"wait {'rise' if pol else 'fall'} {idx}"
        elif src == 2:
            body = f"wait {pol} flag {isa.FLAG_NAME.get(idx, idx)}"
        else:
            body = f"wait {pol} pin {idx}"
    elif name == "set":
        body = f"set {isa.inv(isa.SET_DST).get(arg >> 5, '?')}, {arg & 0x1F}"
    elif name == "mov":
        o = {0: "", 1: "!", 2: "::"}.get(arg & 3, "?")
        body = f"mov {isa.inv(isa.MOV_DST).get(arg >> 5, '?')}, {o}{isa.inv(isa.MOV_SRC)[(arg >> 2) & 7]}"
    elif name == "out":
        body = f"out {isa.inv(isa.OUT_DST).get(arg >> 5, '?')}, {(arg & 0xF) or 16}"
    elif name == "in":
        body = f"in {isa.inv(isa.IN_SRC).get(arg >> 5, '?')}, {(arg & 0xF) or 16}"
    elif name == "pushpull":
        pull = arg >> 7
        body = "pull" if pull else "push"
        if not (arg >> 6) & 1:
            body += " noblock"
        if (arg >> 5) & 1:
            body += " ifempty" if pull else " iffull"
    elif name == "tx":
        tags = [t for t, b in (("crc", 7), ("stuff", 6), ("mon", 5)) if (arg >> b) & 1]
        if (arg >> 4) & 1 and (arg & 0xF) == 0:
            body = " ".join(["crc.emit"] + [t for t in tags if t != "crc"])
        elif (arg >> 4) & 1:
            body = " ".join([f"tx.const {(arg >> 3) & 1}, {arg & 7}"] + tags)
        else:
            body = " ".join(["tx", str((arg & 0xF) or 16)] + tags)
    elif name == "rx":
        tags = [t for t, b in (("crc", 7), ("destuff", 6), ("esc", 5)) if (arg >> b) & 1]
        body = " ".join(["rx", str((arg & 0xF) or 16)] + tags)
    elif name == "meas":
        body = f"meas {isa.inv(isa.MEAS_WHAT).get(arg >> 6, '?')}, {isa.inv(isa.MEAS_DST)[(arg >> 5) & 1]}"
    elif name == "ctl":
        sub = isa.inv(isa.CTL_SUB).get(arg >> 4, "?")
        p = arg & 0xF
        if sub == "clr":
            body = "ctl clr " + ("all" if p == 0xF else isa.FLAG_NAME.get(p, str(p)))
        elif sub == "irq":
            body = f"ctl irq {p}"
        else:
            body = f"ctl {sub}"
    else:
        body = "nop  ; reserved opcode"
    if side_count:
        body += f" side {side}"
    if delay:
        body += f" [{delay}]"
    return body


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="BitLoom assembler")
    p.add_argument("source")
    p.add_argument("-f", "--format", choices=["hex", "list", "py"], default="list")
    a = p.parse_args(argv)
    with open(a.source) as f:
        try:
            words, info = assemble(f.read())
        except AsmError as e:
            print(f"{a.source}: {e}", file=sys.stderr)
            return 1
    if a.format == "hex":
        print("\n".join(f"{w:04x}" for w in words))
    elif a.format == "py":
        print("[" + ", ".join(f"0x{w:04x}" for w in words) + "]")
    else:
        names = {v: k for k, v in info["labels"].items()}
        for i, w in enumerate(words):
            lab = f"{names[i]}:" if i in names else ""
            print(f"{i:2d}  {w:04x}  {lab:<10} {disassemble(w, info['side_set'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
