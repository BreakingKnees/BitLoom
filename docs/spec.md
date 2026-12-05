# BitLoom v0.1 specification

Status: draft for sign-off. Target: Jane Street Protocol Emulator ASIC Competition, Tiny Tapeout IHP 130nm (CMOS5L), 8x4 tiles, deadline 2027-01-18 AoE.

## 1. Idea in one paragraph

Every serial protocol is **timing and control flow** plus a few **bit transforms**: an integrity check (CRC), a run-length rule (bit stuffing), a line code (how a bit becomes a waveform), and sometimes a bus rule (read back what you drove). PIO-style engines do the first part and push the second onto a CPU. BitLoom keeps a small PIO-like sequencer for timing and control, and feeds bits through a chain of **protocol-agnostic, register-configured stages**. Every stage is described by numbers (a polynomial, a run length, a sub-symbol pattern, a sample point), never by a protocol name, so the same hardware serves protocols nobody listed at design time.

## 2. Top level

```
             RP2350 on demo board (host)
                  | SPI (oversampled, mode 0) + IRQ
                  v
+--------------------------------------------------------------------------+
| host i/f: register map, 64x16 program store, TX FIFO 4x16, RX FIFO 4x16  |
|                                                                          |
| sequencer: PC, X, Y, OSR, ISR (16-bit), delay, timeout, side-set, flags  |
|    |  TX n {crc,stuff,mon} / RX n {crc,destuff,esc} / MEAS / WAIT        |
|    v                                                                     |
| TX chain: OSR -> CRC gen -> stuffer -> symbol shaper -> pin (pp / od)    |--> P0..P13
|                                                   \-> bit monitor <------|
| RX chain: pin(s) -> 2FF sync -> sub-symbol DPLL -> symbol decoder        |<-- P0..P12
|           -> destuffer -> CRC check -> ISR -> RX FIFO                    |
| pulse meter (MEAS), match unit, free-running timer                       |
+--------------------------------------------------------------------------+
```

One lane (one sequencer, one TX chain, one RX chain). Core clock target 60 MHz, single clock domain.

## 3. Pins

Tiny Tapeout gives `ui_in[7:0]` (in), `uo_out[7:0]` (out), `uio[7:0]` (bidir with `uio_oe`), plus `clk`, `rst_n`, `ena`.

| TT pin | Use |
|---|---|
| `ui_in[0]` | host SPI SCLK |
| `ui_in[1]` | host SPI MOSI |
| `ui_in[2]` | host SPI CS_N |
| `ui_in[7:3]` | engine pins P8..P12, **input only** |
| `uo_out[0]` | host SPI MISO |
| `uo_out[1]` | IRQ (active high) |
| `uo_out[7:2]` | engine pins P8..P13, **output only** |
| `uio[7:0]` | engine pins P0..P7, bidirectional, per-pin push-pull or open-drain |

Engine pin space is P0..P15 (4-bit index). Reads of P13..P15 return 0. Writes to P14..P15 are ignored. Protocols that need bidirectional or open-drain lines (I2C, 1-Wire, CAN with transceiver, USB D+/D-) use P0..P7.

Every input (including host SPI) passes through a 2-flip-flop synchronizer. Software must budget 2-3 core clocks of input latency.

## 4. Programmer's model

| State | Width | Notes |
|---|---|---|
| PC | 6 | 64 instructions |
| X, Y | 16 | scratch, loop counters |
| OSR | 16 + count | output shift register, autopull optional |
| ISR | 16 + count | input shift register, autopush optional |
| flags | 6 | CRC_OK, MON, TMO, ESC, ERR, MATCH (sticky, cleared by host or CTL) |
| TIMER | 16 | free-running core-clock counter |

Datapath is 16 bits (not 32) to save area. Longer fields (CAN 29-bit ID) use two OUT/TX instructions.

As in PIO, with MSB-first shifting the OSR shifts out from bit 15, so an 8-bit value must be written left-aligned (`byte << 8`). With LSB-first shifting it is right-aligned.

`PINCFG2` (0x19): [2:0] SET_COUNT (0-5), [7:3] OUT_COUNT (0 = 16), [11:8] IN_BASE. `CTRL[4]` TXCHAIN_EN: when set, the TX chain owns `TX_PIN` and SET/OUT/side-set writes to that pin are ignored.

## 5. Instruction set

16-bit instructions. `op = instr[15:12]`.

**Format A** (all ops except JMP): `[15:12] op | [11:8] SD | [7:0] arg`

`SD` is shared between side-set and delay, like PIO. `SIDE_COUNT` (0..2, register `PINCFG1`) top bits of SD are side-set values for pins `SIDE_BASE..`; the remaining bits are a delay (extra idle cycles after the instruction completes).

**Format J** (JMP): `[15:12] 0x0 | [11:8] cond | [7:6] delay | [5:0] target`

| op | Mnemonic | arg layout | Meaning |
|---|---|---|---|
| 0x0 | `JMP cond, label` | format J | conditional jump |
| 0x1 | `WAIT pol, src, idx` | `[7] pol [6:5] src [4:0] idx` | src: 0 pin level, 1 pin edge (pol=1 rising), 2 flag set/clear, 3 TX idle. Aborts after `TIMEOUT` ticks if nonzero, setting TMO. An edge-wait on the RX pin re-phases the RX bit timer. |
| 0x2 | `SET dst, imm5` | `[7:5] dst [4:0] imm` | dst: 0 PINS (from SET_BASE), 1 PINDIRS, 2 X, 3 Y |
| 0x3 | `MOV dst, op src` | `[7:5] dst [4:2] src [1:0] op` | dst: 0 PINS, 1 X, 2 Y, 3 ISR, 4 OSR. src: 0 PINS, 1 X, 2 Y, 3 ISR, 4 OSR, 5 TIMER, 6 MEAS result, 7 NULL. op: 0 none, 1 invert, 2 bit-reverse |
| 0x4 | `OUT dst, n` | `[7:5] dst [3:0] n` | shift n bits (0 means 16) from OSR. dst: 0 PINS, 1 PINDIRS, 2 X, 3 Y, 4 NULL. Raw, bypasses the TX chain |
| 0x5 | `IN src, n` | `[7:5] src [3:0] n` | shift n bits into ISR. src: 0 PINS, 1 X, 2 Y, 3 NULL. Raw, bypasses the RX chain |
| 0x6 | `PUSH` / `PULL` | `[7] 0=push 1=pull [6] block [5] iffull/ifempty` | FIFO transfer, as in PIO |
| 0x7 | `TX n {crc,stuff,mon}` | `[7] crc [6] stuff [5] mon [4] src [3:0] n` | src=0: send n bits (0 means 16) from OSR through the TX chain. src=1, n=0: send the CRC residue. src=1, n!=0: send `n[2:0]` (1-7) copies of constant bit `n[3]` (`tx.const`), for start/stop bits, delimiters, CAN EOF, USB SYNC |
| 0x8 | `RX n {crc,destuff,esc}` | `[7] crc [6] destuff [5] esc_end [3:0] n` | receive n decoded bits into ISR through the RX chain |
| 0x9 | `MEAS what, dst` | `[7:6] what [5] dst` | what: 0 time to next RX-pin edge, 1 width of current high level, 2 width of current low level. dst: 0 X, 1 ISR (16 bits). Counts in prescaled ticks, saturates at 0xFFFF, obeys TIMEOUT |
| 0xA | `CTL sub, p` | `[7:4] sub [3:0] p` | 0 CRC_INIT, 1 CLR flag p (p = flag index 0-5, or 15 = all), 2 IRQ set bit p (0-3), 3 TX hold idle, 4 TX release pin, 5 HALT |
| 0xB-0xF | reserved | | decode as NOP |

JMP conditions: 0 always, 1 X==0, 2 X!=0 then X--, 3 Y==0, 4 Y!=0 then Y--, 5 X!=Y, 6 JMP_PIN high, 7 OSR not empty, 8 CRC_OK, 9 MON, 10 TMO, 11 ESC, 12 ERR, 13 MATCH, 14 TX FIFO empty, 15 RX FIFO full.

Pseudo-instructions in the assembler: `NOP` = `MOV X, X`; `CRC.EMIT` = `TX src=1, n=0`; `TX.CONST b, n` = `TX src=1, n=(b<<3)|n`.

Example, UART 8N1 transmit through the chain (K=1 NRZ, LSB-first, CLKDIV = clocks per bit, TX_IDLE = drive 1):

```
loop:
    pull
    tx.const 0, 1      ; start bit
    tx 8               ; data, LSB first
    tx.const 1, 1      ; stop bit
    jmp loop
```

### Timing rules (the contract)

1. Every instruction takes 1 cycle plus stalls plus delay. Side-set is applied when the instruction issues and holds through stalls. Delay starts after the instruction completes.
2. `TX` completes when its last bit has entered the TX bit queue (depth 2). It stalls while the queue is full. Stuff bits are inserted by the stuffer, not by the program, so a `TX n` can take longer than n bit times; the sequencer just stalls.
3. **Attributes travel with bits.** `crc`, `stuff` and `mon` are tags carried by each queued bit, not global modes. Turning stuffing off for a frame tail is simply a `TX` with `stuff=0`. Nothing reconfigures the pipeline mid-flight, so there is no flush hazard. The stuffer's run counter resets when a bit without the `stuff` tag goes out.
4. **No-gap guarantee.** If the program issues the next `TX` before the bit queue drains, consecutive bits are back to back on the wire with no idle cycle. Rule of thumb: the gap between two `TX` instructions must be less than one bit time minus 2 cycles. The assembler's timing checker warns when a loop can violate this.
5. If the queue does run dry, the line holds the idle level from `SHIFT.TX_IDLE` (drive 0, drive 1, or release).

## 6. TX chain

1. **CRC generator.** Serial LFSR, width 1..16, polynomial/init/final-XOR in registers. Updated with each `crc`-tagged data bit before stuffing (as CAN and USB require). `TX src=crc` emits `(residue XOR XOROUT)` in the order set by `CRC_CFG.EMIT_MSB_FIRST`. Bit order of the data itself follows OSR shift direction, so LSB-first protocols (USB) and MSB-first protocols (CAN) both work. CRC-32 is out of scope (16-bit datapath); see section 11.
2. **Stuffer.** After `STUFF.N` consecutive equal output bits (counting stuff bits, as CAN and USB do), inserts the complement bit. Applies only to `stuff`-tagged bits.
3. **Symbol shaper.** Each bit becomes K sub-symbols (K = 1..8), each lasting `CLKDIV` core clocks, so bit time = K x CLKDIV. Patterns `PAT0` and `PAT1` (8 bits each) give the sub-symbol levels for a 0 and a 1. With `DIFF=1`, a pattern means "toggle/keep relative to the previous level" instead of absolute levels.

   | Line code | K | PAT0 | PAT1 | DIFF |
   |---|---|---|---|---|
   | NRZ (UART, SPI data, CAN) | 1 | 0 | 1 | 0 |
   | NRZI (USB) | 1 | toggle | keep | 1 |
   | Manchester (IEEE) | 2 | 10 | 01 | 0 |
   | Differential Manchester / biphase mark | 2 | per table in appendix | | 1 |
   | WS2812 | 3 | 100 | 110 | 0 |
   | DShot (37.5% / 75%) | 8 | 11100000 | 11111100 | 0 |
   | NEC IR mark/space | via MEAS/OUT timing, not shaper | | | |

4. **Pin driver.** `TX_PIN` push-pull, or open-drain if its `PINMODE` bit is set (drive 0 = output enable on, drive 1 = release).
5. **Bit monitor.** For `mon`-tagged bits, samples the synchronized readback at `MON_SAMPLE` clocks after the bit starts (set it around 75-85% of the bit, after transceiver delay and the 2-3 clock sync latency). Mode `ARB`: driven recessive (1) but read dominant (0) sets MON, flushes the TX queue and releases the pin immediately (CAN and multi-master I2C arbitration). Mode `ERR`: any mismatch sets MON and keeps going (CAN bit error, LIN, 1-Wire checks). Arbitration is therefore a property of bits, not a separate instruction, and works on stuffed bits.

## 7. RX chain

1. **Input.** `RX_PIN`, optionally paired with `RX_PIN_B` (`PAIR_EN`). In pair mode the data bit comes from `RX_PIN` and the state "both pins equal" is an **escape symbol** that sets ESC. This detects USB SE0 end-of-packet, and any other protocol that signals framing with an out-of-band line state. With `esc_end`, an escape ends the `RX` early without an ERR.
2. **Sub-symbol DPLL.** A counter tracks sub-symbol phase. An edge-wait (`WAIT` on the RX pin) sets bit alignment. After that, any edge within `RX_WINDOW` clocks of an expected **sub-symbol** boundary pulls the phase onto that boundary; edges outside the window are ignored. Because tracking is per sub-symbol, not per bit, Manchester mid-bit edges and boundary edges are both legal boundaries and the receiver cannot lock half a bit off. Bit alignment comes only from the start edge.
3. **Symbol decoder.** Samples the centre of each of the K sub-symbols and compares against `PAT0`/`PAT1` (or relative pattern with `DIFF`). No match sets ERR (symbol error).
4. **Destuffer.** For `destuff`-tagged reception, after N equal bits the next bit is dropped. If it is not the complement, ERR is set (stuff error).
5. **CRC checker.** Same LFSR as TX, fed with `crc`-tagged bits after destuffing. CRC_OK is set when the register equals `CRC_CHECK` (the protocol's residue constant).
6. **Match unit.** After each `IN`/`RX` shift, `(ISR & MATCH_MASK) == MATCH_VAL` sets MATCH. Used for address matching, sync detection and triggers.

## 8. Pulse meter

`MEAS` counts ticks of `core_clk >> MEAS_PRESCALE` for one of three events on the RX pin and writes a 16-bit result. This gives pulse-width protocols (NEC IR, SENT, DHT11/22, N64/GameCube Joybus, DShot telemetry) without a shift-register trick.

## 9. Host interface

SPI mode 0, `CS_N` low frames a transaction, MSB first, all three lines oversampled by the core clock (max SCLK = core/6, about 10 MHz at 60 MHz). No second clock domain.

Frame: `[R/W(1) | addr(7)]` then 16 data bits. Read data comes out on MISO during the data bits. Addresses 0x00-0x3F are registers, 0x40-0x7F are program words 0-63. The program store is writable only while `CTRL.RUN=0`. Tiny Tapeout resets a design when it is deselected, so the host must reload the program after every select.

## 10. Register map (16-bit words)

| Addr | Name | Fields |
|---|---|---|
| 0x00 | CTRL | [0] RUN, [1] SOFT_RESET (self-clear), [2] LOOPBACK (RX input = TX output), [3] STEP (one instruction) |
| 0x01 | STATUS | [5:0] flags (write 1 to clear), [6] HALTED, [9:7] TX FIFO level, [12:10] RX FIFO level |
| 0x02 | IRQ_EN | [5:0] flag enables, [6] TX FIFO empty, [7] RX FIFO not empty, [11:8] CTL IRQ bits |
| 0x03 | PC | read current PC; write sets PC while halted |
| 0x04 | CLKDIV | sub-symbol period in core clocks (1-65535) |
| 0x05 | PINCFG0 | [3:0] TX_PIN, [7:4] RX_PIN, [11:8] RX_PIN_B, [12] PAIR_EN |
| 0x06 | PINCFG1 | [3:0] SIDE_BASE, [5:4] SIDE_COUNT, [9:6] JMP_PIN, [13:10] SET/OUT_BASE |
| 0x07 | PINMODE | [7:0] open-drain enable for P0-P7 |
| 0x08 | SHIFT | [0] OUT/TX MSB-first, [1] IN/RX MSB-first, [2] AUTOPULL, [3] AUTOPUSH, [7:4] PULL_THRESH, [11:8] PUSH_THRESH, [13:12] TX_IDLE |
| 0x09 | CRC_POLY | |
| 0x0A | CRC_INIT | |
| 0x0B | CRC_XOROUT | |
| 0x0C | CRC_CHECK | |
| 0x0D | CRC_CFG | [3:0] width-1, [4] EMIT_MSB_FIRST |
| 0x0E | STUFF | [3:0] N |
| 0x0F | SHAPE | [2:0] K-1, [3] DIFF, [4] idle level for DIFF |
| 0x10 | SHAPE_PAT | [7:0] PAT0, [15:8] PAT1 |
| 0x11 | MON_SAMPLE | sample point, clocks from bit start |
| 0x12 | MISC | [0] MON_MODE (0 ARB, 1 ERR), [7:4] MEAS_PRESCALE, [15:8] RX_WINDOW |
| 0x13 | TIMEOUT | ticks, 0 = off |
| 0x14 | MATCH_MASK | |
| 0x15 | MATCH_VAL | |
| 0x16 | TXFIFO | write pushes |
| 0x17 | RXFIFO | read pops |
| 0x18 | TIMER | read only |

## 11. Scope

In scope, must work: UART TX/RX, SPI master modes 0-3, I2C master 100/400 kHz with clock stretching.
In scope, designed for: CAN 2.0A frame TX/RX (stuffing, CRC-15, arbitration), USB low-speed packet TX/RX (NRZI, stuffing, CRC-5/16, SE0), WS2812, 1-Wire, NEC IR.
Freeze-and-draw pool: chosen after freeze (section 13).
Out of scope: 10BASE-T (needs line driving our pads cannot do well, and 3 clocks per half-bit leaves no margin), CRC-32, second lane, SRAM macros.

## 12. Area plan (estimates, replaced by synthesis numbers in week 2)

| Block | Estimate | Tiles of 32 |
|---|---|---|
| Program store 64x16 flip-flops + 64:1 read mux | ~1,024 FF + mux | 4-5 |
| Sequencer, X/Y/OSR/ISR, decode, delay, timeout, timer | ~1.5k cells | 2 |
| TX chain (CRC, stuffer, shaper, monitor) | ~0.8k cells | 1 |
| RX chain (DPLL, decoder, destuffer, CRC, match) | ~1.2k cells | 1.5 |
| FIFOs 2 x 4x16 | ~130 FF | 1 |
| Host SPI, register map, pin mux, IRQ | ~1k cells | 1.5 |
| **Total** | | **~11-12** |

Depth of the program store is a parameter; raise to 96 or 128 only if synthesis shows room and programs need it.

## 13. Verification plan

| Layer | What | Tool |
|---|---|---|
| 1 | Sequencer, ISA, FIFOs, registers in lockstep with the Python golden model every clock | cocotb + Icarus |
| 2 | Bit stages: formal round trips (destuff(stuff(x)) = x, shaper decode(encode(x)) = x, CRC unit = reference LFSR, FIFOs never silently over/underflow) | SymbiYosys |
| 3 | End-to-end protocols decoded by independent sigrok decoders from VCD | sigrok-cli |
| 4 | Constrained-random programs and bus traffic against the model | cocotb |
| 5 | Fault injection: +/-4% baud drift, stuff violations, flipped CRC bits, arbitration loss mid-ID, 1-cycle glitches, FIFO over/underflow | cocotb |
| 6 | Gate-level simulation of the protocol suite on every push from week 2 | TT `gds` + `test_gl` actions |

Every bug gets a line in `docs/bugs.md` naming the layer that caught it.

**Flexibility proof.** Before the freeze, publish a protocol pool and eligibility rules (digital only, at most 8 bidirectional pins, at most 2 Mbit/s, documented publicly). At freeze, publish the commit hash on the Tiny Tapeout Discord. Draw 3 protocols from the pool using a public randomness source fixed in advance (a NIST beacon pulse at a stated time), plus one slot for a protocol nominated by the community after the hash is public. Implement each in BitLoom assembly only, gate-level simulate it on the frozen netlist, and log time taken, instruction count and stages used. Separately, a fresh AI session gets only the public datasheet and writes one drawn protocol cold; everywhere it gets stuck is a documentation bug.

## 14. Schedule

| Week | Goal |
|---|---|
| 1 (Dec 7-13) | Spec sign-off. ISA file, assembler, golden model. Template repo with stub passing GDS/precheck in CI. sigrok-cli VCD decode working |
| 2 (Dec 14-20) | Sequencer, pins, FIFOs, host SPI in Verilog. Lockstep tests. UART/SPI/I2C programs pass. Gate-level sim green in CI. First area report |
| 3 (Dec 21-27) | TX chain + monitor + formal proofs. CAN TX with arbitration |
| 4 (Dec 28-Jan 6) | RX chain, DPLL, pulse meter. CAN RX, WS2812, 1-Wire, NEC IR. Fault-injection suite. USB-LS if time. **Freeze by Jan 6** |
| 5 (Jan 7-12) | Draw, implement unseen protocols in firmware only, cold-start datasheet test, doc fixes |
| 6 (Jan 13-18) | Write-up, diagrams, optional video. **Submit by Jan 16** |

## 15. Review fixes log

| Review point | Resolution in this spec |
|---|---|
| Stuffing / CFG pipeline hazard | Attributes are per-bit tags carried with each queued bit (section 5, rule 3); stall and side-set semantics defined |
| 16-bit immediate for CRC poly | CRC parameters live in host registers; instructions carry only tags |
| CRC bit order, init, final XOR | CRC_INIT, CRC_XOROUT, CRC_CHECK, EMIT_MSB_FIRST, OSR shift direction |
| Manchester DPLL false lock | DPLL tracks sub-symbol phase; bit alignment only from the start edge |
| USB SE0 | Pin-pair mode with escape symbol and `esc_end` |
| ARB as instruction | `mon` bit tag with ARB/ERR modes and configurable sample point |
| SPI clock domain | Host SPI oversampled in core clock domain |
| IRQ, loopback | IRQ on `uo_out[1]`, `CTRL.LOOPBACK` |
| "Hardwired stretch goals" | Symbol shaper with programmable patterns; pulse meter; bit monitor generalized beyond CAN |
| Program store risk | 64x16 flip-flops, no SRAM macro |
| Golden model scope | Lockstep limited to sequencer/ISA/FIFOs; bit stages verified formally + sigrok |
| GLS late | Gate-level sim from week 2 |
| Week 4 overload | 10BASE-T and second lane dropped, arbitration moved to week 3, freeze may slip to Jan 6 |
| Negative tests | Fault-injection layer 5 |
| (added) Pin budget | Section 3 |
| (added) Async inputs | 2FF sync on every input |
