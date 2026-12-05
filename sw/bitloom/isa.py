"""Single source of truth for the BitLoom instruction set (spec section 5)."""

PROG_DEPTH = 64

OP = {
    "jmp": 0x0, "wait": 0x1, "set": 0x2, "mov": 0x3, "out": 0x4, "in": 0x5,
    "pushpull": 0x6, "tx": 0x7, "rx": 0x8, "meas": 0x9, "ctl": 0xA,
}
OP_NAME = {v: k for k, v in OP.items()}

JMP_COND = {
    "always": 0, "!x": 1, "x--": 2, "!y": 3, "y--": 4, "x!=y": 5, "pin": 6,
    "!osre": 7, "crc_ok": 8, "mon": 9, "tmo": 10, "esc": 11, "err": 12,
    "match": 13, "txe": 14, "rxf": 15,
}
JMP_COND_NAME = {v: k for k, v in JMP_COND.items()}

FLAGS = {"crc_ok": 0, "mon": 1, "tmo": 2, "esc": 3, "err": 4, "match": 5}
FLAG_NAME = {v: k for k, v in FLAGS.items()}

WAIT_SRC = {"pin": 0, "edge": 1, "flag": 2, "txidle": 3}

SET_DST = {"pins": 0, "pindirs": 1, "x": 2, "y": 3}
MOV_DST = {"pins": 0, "x": 1, "y": 2, "isr": 3, "osr": 4}
MOV_SRC = {"pins": 0, "x": 1, "y": 2, "isr": 3, "osr": 4, "timer": 5, "meas": 6, "null": 7}
MOV_OP = {"": 0, "!": 1, "::": 2}
OUT_DST = {"pins": 0, "pindirs": 1, "x": 2, "y": 3, "null": 4}
IN_SRC = {"pins": 0, "x": 1, "y": 2, "null": 3}
MEAS_WHAT = {"edge": 0, "high": 1, "low": 2}
MEAS_DST = {"x": 0, "isr": 1}
CTL_SUB = {"crc_init": 0, "clr": 1, "irq": 2, "idle": 3, "release": 4, "halt": 5}


def inv(d):
    return {v: k for k, v in d.items()}
