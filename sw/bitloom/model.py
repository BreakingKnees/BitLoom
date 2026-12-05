"""Cycle-level golden model of BitLoom (spec v0.1).

This file *defines* cycle behaviour; the RTL must match it in lockstep for the
sequencer, FIFOs, registers and pins. TX chain is modelled bit-exactly.
RX chain and MEAS are not implemented yet (raise NotImplementedError).
"""
from collections import deque
from . import isa

R = dict(CTRL=0x00, STATUS=0x01, IRQ_EN=0x02, PC=0x03, CLKDIV=0x04, PINCFG0=0x05,
         PINCFG1=0x06, PINMODE=0x07, SHIFT=0x08, CRC_POLY=0x09, CRC_INIT=0x0A,
         CRC_XOROUT=0x0B, CRC_CHECK=0x0C, CRC_CFG=0x0D, STUFF=0x0E, SHAPE=0x0F,
         SHAPE_PAT=0x10, MON_SAMPLE=0x11, MISC=0x12, TIMEOUT=0x13, MATCH_MASK=0x14,
         MATCH_VAL=0x15, TXFIFO=0x16, RXFIFO=0x17, TIMER=0x18, PINCFG2=0x19)

FIFO_DEPTH = 4
TXQ_DEPTH = 2
M16 = 0xFFFF


def bits(v, lo, n):
    return (v >> lo) & ((1 << n) - 1)


class BitLoom:
    def __init__(self):
        self.prog = [0] * isa.PROG_DEPTH
        self.regs = [0] * 0x40
        self.regs[R["CLKDIV"]] = 1
        self.pad_in = 0          # what the outside world drives onto P0..P12 (set by testbench)
        self.reset()

    # ---------------- host side -----------------
    def reset(self):
        self.pc = 0
        self.x = self.y = 0
        self.osr = 0
        self.osr_cnt = 16        # bits already shifted out; 16 = empty
        self.isr = 0
        self.isr_cnt = 0
        self.flags = 0
        self.delay = 0
        self.wait_timer = 0
        self.txf = deque()
        self.rxf = deque()
        self.pin_out = 0
        self.pin_dir = 0
        self.timer = 0
        self.irq_bits = 0
        self.halted = False
        self.sync = [0, 0]       # 2FF input synchronizer
        self._prev_in = 0
        self.meas_result = 0
        self.crc = 0
        self.tx_busy_instr = None   # remaining bits of an in-progress TX
        # TX chain
        self.txq = deque()
        self.ser = None          # current bit being shaped: dict
        self.stuff_run = 0
        self.stuff_last = None
        self.stuff_pending = None
        self.line = 1            # current TX line level
        self.tx_driving = False
        self.mon_released = False
        self.wave = []           # optional trace of (cycle, tx_level)

    def load(self, words):
        assert not self.regs[R["CTRL"]] & 1, "program store is writable only while RUN=0"
        for i, w in enumerate(words):
            self.prog[i] = w & M16

    def write(self, addr, val):
        val &= M16
        if addr >= 0x40:
            assert not self.regs[R["CTRL"]] & 1
            self.prog[addr - 0x40] = val
        elif addr == R["STATUS"]:
            self.flags &= ~val & 0x3F
        elif addr == R["TXFIFO"]:
            if len(self.txf) < FIFO_DEPTH:
                self.txf.append(val)
        elif addr == R["PC"]:
            self.pc = val & (isa.PROG_DEPTH - 1)
        elif addr == R["CTRL"]:
            if val & 2:
                self.reset()
                val &= ~2
            self.regs[addr] = val
            self.halted = self.halted and not (val & 1)
        else:
            self.regs[addr] = val

    def read(self, addr):
        if addr >= 0x40:
            return self.prog[addr - 0x40]
        if addr == R["STATUS"]:
            return (self.flags | (self.halted << 6) | (len(self.txf) << 7)
                    | (len(self.rxf) << 10))
        if addr == R["RXFIFO"]:
            return self.rxf.popleft() if self.rxf else 0
        if addr == R["PC"]:
            return self.pc
        if addr == R["TIMER"]:
            return self.timer & M16
        return self.regs[addr]

    @property
    def irq(self):
        en = self.regs[R["IRQ_EN"]]
        src = self.flags | ((not self.txf) << 6) | (bool(self.rxf) << 7) | (self.irq_bits << 8)
        return int(bool(src & en))

    # ---------------- config helpers -----------------
    def r(self, name):
        return self.regs[R[name]]

    def cfg(self, name, lo, n):
        return bits(self.r(name), lo, n)

    # ---------------- pins -----------------
    def outputs(self):
        """Return (level, oe) 16-bit masks after open-drain and TX-chain ownership."""
        level, dirs = self.pin_out, self.pin_dir | 0x3F00   # P8..P13 always outputs
        if self.r("CTRL") & 0x10:                           # TX chain owns TX_PIN
            p = self.cfg("PINCFG0", 0, 4)
            idle = self.cfg("SHIFT", 12, 2)
            if self.tx_driving and not self.mon_released:
                lv, oe = self.line, 1
            elif idle == 2 or self.mon_released:
                lv, oe = 1, 0
            else:
                lv, oe = idle, 1
            level = (level & ~(1 << p)) | (lv << p)
            dirs = (dirs & ~(1 << p)) | (oe << p)
        od = self.r("PINMODE") & 0xFF
        for i in range(8):
            if od >> i & 1:
                drive_low = (dirs >> i & 1) and not (level >> i & 1)
                dirs = (dirs & ~(1 << i)) | (drive_low << i)
                level &= ~(1 << i)
        return level & 0x3FFF, dirs & 0x3FFF

    def pad_value(self):
        """Value seen on the pads: wired-AND of outside world and our drivers (P0..P7)."""
        level, oe = self.outputs()
        v = self.pad_in & 0x1FFF
        for i in range(8):
            if oe >> i & 1:
                v = (v & ~(1 << i)) | ((level >> i & 1 & (self.pad_in >> i & 1)) << i)
        if self.r("CTRL") & 0x4:                             # loopback
            p_rx = self.cfg("PINCFG0", 4, 4)
            p_tx = self.cfg("PINCFG0", 0, 4)
            v = (v & ~(1 << p_rx)) | ((level >> p_tx & 1) << p_rx)
        return v

    def pins_in(self):
        return self.sync[1]

    # ---------------- shift registers -----------------
    def _shift_out(self, n):
        msb = self.cfg("SHIFT", 0, 1)
        if msb:
            v = (self.osr >> (16 - n)) & ((1 << n) - 1)
            self.osr = (self.osr << n) & M16
        else:
            v = self.osr & ((1 << n) - 1)
            self.osr >>= n
        self.osr_cnt = min(16, self.osr_cnt + n)
        return v

    def _shift_in(self, val, n):
        msb = self.cfg("SHIFT", 1, 1)
        val &= (1 << n) - 1
        if msb:
            self.isr = ((self.isr << n) | val) & M16
        else:
            self.isr = ((self.isr >> n) | (val << (16 - n))) & M16
        self.isr_cnt = min(16, self.isr_cnt + n)
        mask = self.r("MATCH_MASK")
        if mask and (self.isr & mask) == (self.r("MATCH_VAL") & mask):
            self.flags |= 1 << isa.FLAGS["match"]

    def _thresh(self, lo):
        t = self.cfg("SHIFT", lo, 4)
        return t or 16

    def _need_osr(self, n):
        """Autopull before OUT/TX. Returns False if we must stall."""
        if self.cfg("SHIFT", 2, 1) and self.osr_cnt >= self._thresh(4):
            if not self.txf:
                return False
            self.osr, self.osr_cnt = self.txf.popleft(), 0
        return True

    def _autopush(self):
        if self.cfg("SHIFT", 3, 1) and self.isr_cnt >= self._thresh(8):
            if len(self.rxf) >= FIFO_DEPTH:
                return False
            self.rxf.append(self.isr)
            self.isr, self.isr_cnt = 0, 0
        return True

    # ---------------- CRC -----------------
    def crc_width(self):
        return self.cfg("CRC_CFG", 0, 4) + 1

    def crc_bit(self, b):
        w = self.crc_width()
        top = (self.crc >> (w - 1)) & 1
        self.crc = (self.crc << 1) & ((1 << w) - 1)
        if top ^ b:
            self.crc ^= self.r("CRC_POLY") & ((1 << w) - 1)

    def crc_residue_bits(self):
        w = self.crc_width()
        v = (self.crc ^ self.r("CRC_XOROUT")) & ((1 << w) - 1)
        order = range(w - 1, -1, -1) if self.cfg("CRC_CFG", 4, 1) else range(w)
        return [(v >> i) & 1 for i in order]

    # ---------------- TX chain -----------------
    def _symbols(self, b):
        k = self.cfg("SHAPE", 0, 3) + 1
        pat = self.cfg("SHAPE_PAT", 8 if b else 0, 8)
        diff = self.cfg("SHAPE", 3, 1)
        out = []
        lv = self.line
        for i in range(k - 1, -1, -1):
            s = (pat >> i) & 1
            if diff:
                lv = lv ^ s
                out.append(lv)
            else:
                out.append(s)
        return out

    def _start_bit(self, b, mon):
        self.ser = dict(syms=self._symbols(b), idx=0, cnt=0, t=0, bit=b, mon=mon)
        self.tx_driving = True
        self.line = self.ser["syms"][0]

    def _tx_chain_tick(self):
        div = max(1, self.r("CLKDIV"))
        s = self.ser
        if s is not None:
            if s["mon"] and s["t"] == self.r("MON_SAMPLE"):
                rb = (self.pins_in() >> self.cfg("PINCFG0", 4, 4)) & 1
                intended = s["bit"]
                if rb != intended:
                    self.flags |= 1 << isa.FLAGS["mon"]
                    if self.cfg("MISC", 0, 1) == 0 and intended == 1:
                        self.txq.clear()
                        self.stuff_pending = None
                        self.mon_released = True
                        self.tx_busy_instr = None
                        self.ser = None
                        self.tx_driving = False
                        return
            s["t"] += 1
            s["cnt"] += 1
            if s["cnt"] >= div:
                s["cnt"] = 0
                s["idx"] += 1
                if s["idx"] < len(s["syms"]):
                    self.line = s["syms"][s["idx"]]
                else:
                    self.ser = None
        if self.ser is None:
            nxt = self._next_bit()
            if nxt is None:
                self.tx_driving = False
            else:
                self._start_bit(*nxt)

    def _next_bit(self):
        if self.mon_released:
            return None
        if self.stuff_pending is not None:
            b, mon = self.stuff_pending
            self.stuff_pending = None
            self._count_run(b, True)
            return b, mon
        if not self.txq:
            return None
        b, stuff, mon = self.txq.popleft()
        self._count_run(b, stuff)
        if stuff and self.stuff_run >= self.cfg("STUFF", 0, 4) > 0:
            self.stuff_pending = (b ^ 1, mon)
        return b, mon

    def _count_run(self, b, stuff):
        if not stuff:
            self.stuff_run, self.stuff_last = 0, None
            return
        if b == self.stuff_last:
            self.stuff_run += 1
        else:
            self.stuff_last, self.stuff_run = b, 1

    # ---------------- sequencer -----------------
    def _side_and_delay(self, w):
        side_n = self.cfg("PINCFG1", 4, 2)
        sd = bits(w, 8, 4)
        dbits = 4 - side_n
        if side_n:
            base = self.cfg("PINCFG1", 0, 4)
            val = sd >> dbits
            for i in range(side_n):
                self._set_pin(base + i, (val >> i) & 1)
        return sd & ((1 << dbits) - 1)

    def _owned_by_chain(self, p):
        return bool(self.r("CTRL") & 0x10) and p == self.cfg("PINCFG0", 0, 4)

    def _set_pin(self, p, v):
        if p > 13 or self._owned_by_chain(p):
            return
        self.pin_out = (self.pin_out & ~(1 << p)) | ((v & 1) << p)

    def _set_dir(self, p, v):
        if p > 7 or self._owned_by_chain(p):
            return
        self.pin_dir = (self.pin_dir & ~(1 << p)) | ((v & 1) << p)

    def _write_pins(self, val, base, count, dirs=False):
        for i in range(count):
            (self._set_dir if dirs else self._set_pin)(base + i, (val >> i) & 1)

    def _read_pins(self, base, n):
        v = self.pins_in()
        return sum(((v >> ((base + i) & 15)) & 1) << i for i in range(n))

    def _tick_timeout(self):
        """Advance WAIT timeout. Returns True if it expired this cycle."""
        to = self.r("TIMEOUT")
        if not to:
            return False
        self.wait_timer += 1
        if self.wait_timer >= to << self.cfg("MISC", 4, 4):
            self.flags |= 1 << isa.FLAGS["tmo"]
            return True
        return False

    def _exec(self, w):
        """Execute one instruction for one cycle. Returns (done, next_pc)."""
        op = w >> 12
        nxt = (self.pc + 1) % isa.PROG_DEPTH
        arg = w & 0xFF

        if op == isa.OP["jmp"]:
            c, tgt = bits(w, 8, 4), w & 0x3F
            take = {
                0: lambda: True,
                1: lambda: self.x == 0,
                2: lambda: self.x != 0,
                3: lambda: self.y == 0,
                4: lambda: self.y != 0,
                5: lambda: self.x != self.y,
                6: lambda: bool((self.pins_in() >> self.cfg("PINCFG1", 6, 4)) & 1),
                7: lambda: self.osr_cnt < self._thresh(4),
                14: lambda: not self.txf,
                15: lambda: len(self.rxf) >= FIFO_DEPTH,
            }
            if c in take:
                t = take[c]()
            else:
                t = bool(self.flags >> (c - 8) & 1)
            if c == 2:
                self.x = (self.x - 1) & M16
            if c == 4:
                self.y = (self.y - 1) & M16
            return True, (tgt if t else nxt)

        if op == isa.OP["wait"]:
            pol, src, idx = arg >> 7, bits(arg, 5, 2), arg & 0x1F
            if src == 0:
                ok = ((self.pins_in() >> idx) & 1) == pol
            elif src == 1:
                cur = (self.pins_in() >> idx) & 1
                prev = (self._prev_in >> idx) & 1
                ok = cur == pol and prev != pol
            elif src == 2:
                ok = ((self.flags >> idx) & 1) == pol
            else:
                ok = not self.txq and self.ser is None and self.stuff_pending is None
            if ok:
                self.wait_timer = 0
                return True, nxt
            if self._tick_timeout():
                self.wait_timer = 0
                return True, nxt
            return False, self.pc

        if op == isa.OP["set"]:
            dst, imm = arg >> 5, arg & 0x1F
            base = self.cfg("PINCFG1", 10, 4)
            cnt = self.cfg("PINCFG2", 0, 3)
            if dst == 0:
                self._write_pins(imm, base, cnt)
            elif dst == 1:
                self._write_pins(imm, base, cnt, dirs=True)
            elif dst == 2:
                self.x = imm
            elif dst == 3:
                self.y = imm
            return True, nxt

        if op == isa.OP["mov"]:
            dst, src, mop = arg >> 5, bits(arg, 2, 3), arg & 3
            v = {0: lambda: self._read_pins(self.cfg("PINCFG2", 8, 4), 16), 1: lambda: self.x,
                 2: lambda: self.y, 3: lambda: self.isr, 4: lambda: self.osr,
                 5: lambda: self.timer & M16, 6: lambda: self.meas_result,
                 7: lambda: 0}[src]()
            if mop == 1:
                v = ~v & M16
            elif mop == 2:
                v = int(f"{v:016b}"[::-1], 2)
            if dst == 0:
                self._write_pins(v, self.cfg("PINCFG1", 10, 4), self._out_count())
            elif dst == 1:
                self.x = v
            elif dst == 2:
                self.y = v
            elif dst == 3:
                self.isr, self.isr_cnt = v, 0
            elif dst == 4:
                self.osr, self.osr_cnt = v, 0
            return True, nxt

        if op == isa.OP["out"]:
            dst, n = arg >> 5, (arg & 0xF) or 16
            if not self._need_osr(n):
                return False, self.pc
            v = self._shift_out(n)
            base = self.cfg("PINCFG1", 10, 4)
            if dst == 0:
                self._write_pins(v, base, min(n, self._out_count()))
            elif dst == 1:
                self._write_pins(v, base, min(n, self._out_count()), dirs=True)
            elif dst == 2:
                self.x = v
            elif dst == 3:
                self.y = v
            return True, nxt

        if op == isa.OP["in"]:
            src, n = arg >> 5, (arg & 0xF) or 16
            if not self._autopush():
                return False, self.pc
            v = {0: lambda: self._read_pins(self.cfg("PINCFG2", 8, 4), n), 1: lambda: self.x,
                 2: lambda: self.y, 3: lambda: 0}[src]()
            self._shift_in(v, n)
            self._autopush()
            return True, nxt

        if op == isa.OP["pushpull"]:
            pull, block, cond = arg >> 7, bits(arg, 6, 1), bits(arg, 5, 1)
            if pull:
                if cond and self.osr_cnt < self._thresh(4):
                    return True, nxt
                if self.txf:
                    self.osr, self.osr_cnt = self.txf.popleft(), 0
                    return True, nxt
                if block:
                    return False, self.pc
                self.osr, self.osr_cnt = self.x, 0
                return True, nxt
            if cond and self.isr_cnt < self._thresh(8):
                return True, nxt
            if len(self.rxf) < FIFO_DEPTH:
                self.rxf.append(self.isr)
                self.isr, self.isr_cnt = 0, 0
                return True, nxt
            return (False, self.pc) if block else (True, nxt)

        if op == isa.OP["tx"]:
            return self._exec_tx(w, nxt)

        if op == isa.OP["ctl"]:
            sub, p = arg >> 4, arg & 0xF
            if sub == 0:
                self.crc = self.r("CRC_INIT") & ((1 << self.crc_width()) - 1)
            elif sub == 1:
                self.flags &= 0 if p == 0xF else ~(1 << p) & 0x3F
            elif sub == 2:
                self.irq_bits |= 1 << (p & 3)
            elif sub == 3:
                self.mon_released = False
            elif sub == 4:
                self.mon_released = True
            elif sub == 5:
                self.halted = True
            return True, nxt

        if op in (isa.OP["rx"], isa.OP["meas"]):
            raise NotImplementedError("RX chain / MEAS not modelled yet")

        return True, nxt   # reserved -> NOP

    def _out_count(self):
        c = self.cfg("PINCFG2", 3, 5)
        return 16 if c == 0 else c

    def _exec_tx(self, w, nxt):
        arg = w & 0xFF
        crc_t, stuff_t, mon_t, src = arg >> 7, bits(arg, 6, 1), bits(arg, 5, 1), bits(arg, 4, 1)
        if self.mon_released:              # arbitration lost earlier: TX is a no-op
            self.tx_busy_instr = None
            return True, nxt
        if self.tx_busy_instr is None:
            if src == 1 and (arg & 0xF) == 0:
                seq = self.crc_residue_bits()
                crc_t = 0
            elif src == 1:
                seq = [bits(arg, 3, 1)] * (arg & 7)
            else:
                n = (arg & 0xF) or 16
                if not self._need_osr(n):
                    return False, self.pc
                v = self._shift_out(n)
                msb = self.cfg("SHIFT", 0, 1)
                seq = [(v >> (n - 1 - i)) & 1 for i in range(n)] if msb else [(v >> i) & 1 for i in range(n)]
            self.tx_busy_instr = deque(seq)
        q = self.tx_busy_instr
        if q and len(self.txq) < TXQ_DEPTH:
            b = q.popleft()
            if crc_t:
                self.crc_bit(b)
            self.txq.append((b, stuff_t, mon_t))
        if not q:
            self.tx_busy_instr = None
            return True, nxt
        return False, self.pc

    # ---------------- one clock -----------------
    def step(self):
        self._prev_in = self.sync[1]
        self.sync = [self.pad_value(), self.sync[0]]
        self.timer = (self.timer + 1) & 0xFFFFFFFF
        running = self.r("CTRL") & 1 and not self.halted
        if running:
            if self.delay:
                self.delay -= 1
            else:
                w = self.prog[self.pc]
                d = self._side_and_delay(w) if (w >> 12) != 0 else bits(w, 6, 2)
                done, npc = self._exec(w)
                if done:
                    self.pc = npc
                    self.delay = d
        self._tx_chain_tick()
        if self.r("CTRL") & 0x10:
            self.wave.append(self.line if self.tx_driving and not self.mon_released else None)

    def run(self, cycles):
        for _ in range(cycles):
            self.step()
