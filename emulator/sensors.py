"""The watch's sensors and the bus they hang on.

I2CMT ("I2C master with tasks", i2cmt_leopard.c) runs I2C transfers set up as
tasks, each with its own DMA buffer. A task starts by software (SOFT_ST) or by
a PPI trigger, such as a sensor's interrupt pin. The sensor HAL
(sensor_bus.c) uses software tasks for register access. A sensor streaming
data uses a PPI-triggered task in DMA reload mode: each trigger reads one
frame into a ring buffer, with an interrupt at half and at full.

PPI (in the WIC block, soc_ppi.c) routes a trigger source to a task. Timer
triggers are modelled: a channel from TIMERn fires its task once per timer
period, the period taken from the timer's reload value and its clock
(CMU_TIMERnCLK: 0 the 32 MHz crystal, 4 the 32 kHz RC). Pin triggers are
not routed: a sensor that raises its interrupt fires the armed reload task
addressed to it on its bus directly.

Devices:
  STK8321  3-axis accelerometer, I2CMT1 address 0x1F (sensor_acc_stk8321.c; the SDK board uses 0x0F)
"""

import collections
import math
import struct

WIC_BASE = 0x40090000          # TRIGGER_EN +0, TRIGGER_EN1 +4, TRIGGER_PD +8, TRIGGER_PD1 +0xC, PPI_CH_CFG[12] +0x10
PPI_I2CMT_TASK0 = 16           # task select: SPIMT0 0-7, SPIMT1 8-15, I2CMT0 16-19, I2CMT1 20-23

# AUTO_TASK_IE / IP bits for task n: TC at n, half at 4 + n, NACK at 8 + n, bus error at 12 + n
TC, HF, NAK = 0, 4, 8
SOFT_ST = 1 << 31


class RegDevice:
    """A register-file I2C slave: a transfer's first written byte sets the
    register pointer, the rest are written from there; reads continue from the
    pointer. read_reg / write_reg are the hooks for registers with side effects."""

    def __init__(self, name, addr):
        self.name, self.addr = name, addr
        self.regs = bytearray(256)
        self.ptr = 0
        self.log = collections.Counter()

    def write(self, data):
        if not data:
            return
        self.ptr, data = data[0], data[1:]
        self.log["w%02x" % self.ptr] += 1
        for b in data:
            self.write_reg(self.ptr, b)
            self.ptr = (self.ptr + 1) & 0xFF

    def read(self, n):
        self.log["r%02x" % self.ptr] += 1
        out = bytearray()
        for _ in range(n):
            out.append(self.read_reg(self.ptr) & 0xFF)
            self.ptr = self.advance(self.ptr)
        return bytes(out)

    def advance(self, reg):
        return (reg + 1) & 0xFF

    def write_reg(self, reg, val):
        self.regs[reg] = val

    def read_reg(self, reg):
        return self.regs[reg]


class I2CMT:
    """One I2CMT controller. CTL +0, NML_STA +4, NML_DAT +8, AUTO_TASK_STAT +0xC,
    AUTO_TASK_IE +0x10, AUTO_TASK_IP +0x14 (write 1 to clear), AUTO_TASK_CFG +0x20,
    task n at +0x100 + 0x40n: CTL, DMA_CTL, DMA_ADD, DMA_CNT, DMA_RC, SLAVE_ADDR."""

    def __init__(self, m, base, irq, bus):
        self.m, self.base, self.irq, self.bus = m, base, irq, bus
        self.regs = {}
        self.ie = self.ip = 0
        self.devices = {}
        self.ring_pos = {}             # armed reload task -> next DMA offset
        self.log = collections.Counter()

    # -- registers ------------------------------------------------------------------
    def task_reg(self, task, idx):
        return self.regs.get(0x100 + task * 0x40 + idx * 4, 0)

    def read(self, off):
        if off == 0x10:
            return self.ie
        if off == 0x14:
            return self.ip
        if off >= 0x100 and (off - 0x100) % 0x40 == 0x10:          # DMA_RC: bytes left in the pass
            task = (off - 0x100) // 0x40
            return max(0, self.task_reg(task, 3) - self.ring_pos.get(task, 0))
        return self.regs.get(off, 0)

    def write(self, off, val):
        if off == 0x14:
            self.ip &= ~val
            return
        old = self.regs.get(off, 0)
        self.regs[off] = val
        if off == 0x10:
            self.ie = val
            self.raise_irq()
            return
        if off < 0x100 or off >= 0x200:
            return
        task, idx = divmod(off - 0x100, 0x40)
        if idx == 0 and val & SOFT_ST and not old & SOFT_ST:
            self.soft_start(task)
        elif idx == 4:                                              # DMA_CTL: start, reload
            if val & 3 == 3 and not self.task_reg(task, 0) & SOFT_ST:
                self.ring_pos[task] = 0
            elif not val & 1:
                self.ring_pos.pop(task, None)

    def raise_irq(self):
        if self.ip & self.ie:
            self.m.irq_pending[self.irq] = True

    # -- transfers ------------------------------------------------------------------
    def decode(self, task):
        ctl, sdev = self.task_reg(task, 0), self.task_reg(task, 5)
        return dict(rd=sdev & 1, dev=sdev >> 1 & 0x7F, reg=sdev >> 8 & 0xFFFF,
                    n=ctl >> 16 & 0xFFF, no_reg=ctl >> 28 & 1, single=ctl >> 29 & 1,
                    dma_addr=self.task_reg(task, 2), dma_cnt=self.task_reg(task, 3))

    def transfer(self, task, length=None):
        """Run the task's I2C transfer once. Return the bytes read (b"" for a
        write), or None if no device answered."""
        t = self.decode(task)
        dev = self.devices.get(t["dev"])
        self.log["%s %02x:%02x %s" % ("rd" if t["rd"] else "wr", t["dev"], t["reg"], dev.name if dev else "NACK")] += 1
        if dev is None:
            return None
        if t["rd"]:
            if not t["no_reg"]:
                dev.write(bytes([t["reg"] & 0xFF]))
            return dev.read(length or t["n"] or t["dma_cnt"])
        if t["single"]:
            dev.write(bytes([t["reg"] & 0xFF, t["n"] & 0xFF]))
        else:
            data = bytes(self.m.uc.mem_read(t["dma_addr"], t["dma_cnt"])) if t["dma_cnt"] else b""
            dev.write(data if t["no_reg"] else bytes([t["reg"] & 0xFF]) + data)
        return b""

    def soft_start(self, task):
        data = self.transfer(task)
        if data is None:
            self.ip |= 1 << (NAK + task)
        else:
            t = self.decode(task)
            if data and t["dma_addr"]:
                self.m.uc.mem_write(t["dma_addr"], data[:t["dma_cnt"] or len(data)])
            self.ip |= (1 << (TC + task)) | (1 << (HF + task))
        self.raise_irq()

    def run_triggered(self, task):
        """A PPI trigger for this task: if it is armed (DMA in reload mode), run
        one transfer into the ring buffer, with the half and full interrupts."""
        if task not in self.ring_pos:
            return False
        t, pos = self.decode(task), self.ring_pos[task]
        if not t["rd"] or not t["dma_cnt"]:
            return False
        data = self.transfer(task)
        if data is None:
            self.ip |= 1 << (NAK + task)
        else:
            cnt, half = t["dma_cnt"], t["dma_cnt"] // 2
            data = data[:cnt - pos]
            self.m.uc.mem_write(t["dma_addr"] + pos, data)
            new = pos + len(data)
            if pos < half <= new:
                self.ip |= 1 << (HF + task)
            if new >= cnt:
                self.ip |= 1 << (TC + task)
                new = 0
            self.ring_pos[task] = new
        self.raise_irq()
        return True

    def trigger(self, dev_addr):
        """A device on this bus raised its interrupt: run the armed reload task
        addressed to it, if any. Return True if one ran."""
        for task in list(self.ring_pos):
            if self.decode(task)["dev"] == dev_addr and self.run_triggered(task):
                return True
        return False


class PPI:
    """Timer-triggered PPI channels (see the module notes)."""
    def __init__(self, m):
        self.m = m
        self.seq = 0
        self.active = {}                        # channel -> ((trigger, task, period), schedule id)
        self.fired = collections.Counter()      # task select -> triggers

    def write(self, off, val):
        if off in (0x0, 0x4) or 0x10 <= off < 0x40:
            self.rearm()

    def channels(self):
        regs = self.m.regs
        en = regs.get(WIC_BASE, 0) | regs.get(WIC_BASE + 4, 0) << 32
        for ch in range(12):
            cfg = regs.get(WIC_BASE + 0x10 + 4 * ch, 0)
            trig, task = cfg & 0x3F, cfg >> 8 & 0x1F
            if cfg >> 31 and trig < 5 and en >> trig & 1:
                yield ch, trig, task

    def period(self, n):
        """Seconds between reloads of timer n, or None if it is not running."""
        if n >= len(self.m.timers):
            return None
        t = self.m.timers[n]
        if not t.running or not t.ctl & 4:
            return None
        return max(0.001, (t.val + 1) / t.rate())

    def rearm(self):
        """Start, keep or stop each channel's schedule. A channel whose trigger,
        task and period are unchanged keeps its phase (timer writes are frequent:
        the system tick rewrites its own timer all the time)."""
        want = {}
        for ch, trig, task in self.channels():
            p = self.period(trig)
            if p is not None:
                want[ch] = (trig, task, p)
        for ch in list(self.active):
            if self.active[ch][0] != want.get(ch):
                del self.active[ch]
        for ch, cfg in want.items():
            if ch not in self.active:
                self.seq += 1
                self.active[ch] = (cfg, self.seq)
                self.m.at(self.m.vtime() + cfg[2], lambda ch=ch, seq=self.seq: self.tick(ch, seq))

    def tick(self, ch, seq):
        cur = self.active.get(ch)
        if cur is None or cur[1] != seq:
            return
        (trig, task, p), _ = cur
        self.fire(task)
        self.m.at(self.m.vtime() + p, lambda: self.tick(ch, seq))

    def fire(self, task):
        self.fired[task] += 1
        if PPI_I2CMT_TASK0 <= task < PPI_I2CMT_TASK0 + 8:
            bus, n = divmod(task - PPI_I2CMT_TASK0, 4)
            self.m.i2cmt_bus[bus].run_triggered(n)


# -- motion ------------------------------------------------------------------------
G = 9.80665


def still(face_up=True):
    """Lying flat: gravity on +z (face up) or -z."""
    z = 1.0 if face_up else -1.0
    return lambda t: (0.0, 0.0, z)


def arm_down():
    """Arm hanging by the side. On this board that reads +1 g on the chip's x
    axis: the stock raise-to-wake detector fires for a turn from +x to +z and
    for no other starting axis."""
    return lambda t: (1.0, 0.0, 0.0)


def wrist_raise(t0=0.0, duration=0.6, before=None):
    """Arm down until t0, then turn the wrist to look at the screen over duration
    seconds (gravity rotates from +x to +z), and hold it there."""
    before = before or arm_down()

    def f(t):
        if t < t0:
            return before(t)
        a = min(1.0, (t - t0) / duration) * math.pi / 2
        return (math.cos(a), 0.0, math.sin(a))
    return f


def walking(steps_per_min=110, t0=0.0, amplitude=0.35):
    """The arm swinging while walking: gravity mostly on +x (arm down) plus a
    vertical bounce once per step and a forward-back swing once per two steps."""
    f = steps_per_min / 60.0

    def g(t):
        if t < t0:
            return arm_down()(t)
        p = 2 * math.pi * f * (t - t0)
        return (1.0 + amplitude * math.sin(p),
                0.5 * amplitude * math.sin(p / 2),
                0.25 * amplitude * math.cos(p))
    return g


class STK8321(RegDevice):
    """Sensortek STK8321 accelerometer (register map from the datasheet and
    sensor_acc_stk8321.c): 0x00 CHIP_ID 0x23, 0x02-0x07 X/Y/Z as 12-bit values
    in the top bits of little-endian words, 0x0C FIFO status (frame count),
    0x0F range, 0x10 bandwidth, 0x11 power mode, 0x14 soft reset, 0x16/0x17
    interrupt enables, 0x19/0x1A interrupt maps, 0x3D FIFO watermark, 0x3E FIFO
    mode, 0x3F FIFO output (6 bytes a frame). The CMF board has it at 0x1F.

    Samples come from self.motion(t) -> (x, y, z) in g, at the output data rate
    the firmware set (the low-power sleep duration, else twice the bandwidth).
    They are produced lazily, when the firmware looks or when an enabled
    interrupt is due, so a fast rate costs nothing while nobody reads.
    """
    CHIP_ID = 0x23
    RANGE_MG = {0x03: 0.98, 0x05: 1.95, 0x08: 3.91, 0x0C: 7.81}     # mg per LSB
    SLEEP_S = {0: 0.0005, 1: 0.0005, 2: 0.0005, 3: 0.0005, 4: 0.0005, 5: 0.0005, 6: 0.001, 7: 0.002,
               8: 0.004, 9: 0.006, 10: 0.010, 11: 0.025, 12: 0.050, 13: 0.100, 14: 0.500, 15: 1.0}
    FIFO_DEPTH = 32

    def __init__(self, m, bus, addr=0x1F, motion=None):
        super().__init__("STK8321", addr)
        self.m, self.bus = m, bus
        self.motion = motion or still()
        self.samples = 0                   # samples taken since power-on
        self.ints = 0
        self.timer_seq = 0
        self.reset()

    def reset(self):
        self.regs[:] = bytes(256)
        self.regs[0x00] = self.CHIP_ID
        self.regs[0x0F] = 0x03
        self.regs[0x10] = 0x0F
        self.regs[0x11] = 0x80             # suspended until configured
        self.fifo = collections.deque(maxlen=self.FIFO_DEPTH)
        self.fifo_byte = 0
        self.overrun = False
        self.latest = (0, 0, 0)
        self.next_t = None                 # time of the next sample, None while suspended

    # -- configuration ----------------------------------------------------------------
    def period(self):
        """Seconds between samples, or None while suspended."""
        pm = self.regs[0x11]
        if pm & 0x80:
            return None
        if pm & 0x40:
            return self.SLEEP_S[pm >> 1 & 0xF]
        bw = 7.81 * 2 ** max(0, min(7, (self.regs[0x10] & 0x1F) - 8))
        return 1.0 / (2 * bw)

    def odr(self):
        p = self.period()
        return 1.0 / p if p else 0.0

    def lsb_g(self):
        return self.RANGE_MG.get(self.regs[0x0F] & 0x0F, 0.98) / 1000.0

    def write_reg(self, reg, val):
        self.catch_up()
        if reg == 0x14 and val == 0xB6:
            self.reset()
            return
        self.regs[reg] = val
        if reg == 0x3E:
            self.fifo.clear()
            self.fifo_byte = 0
            self.overrun = False
        if reg in (0x10, 0x11):
            p = self.period()
            self.next_t = None if p is None else self.m.vtime() + p
        if reg in (0x10, 0x11, 0x17, 0x3D, 0x3E):
            self.arm_timer()

    # -- data -------------------------------------------------------------------------
    def sample(self, t):
        lsb = self.lsb_g()
        return tuple(max(-2048, min(2047, int(round(v / lsb)))) for v in self.motion(t))

    @staticmethod
    def frame(xyz):
        return b"".join(struct.pack("<h", n << 4) for n in xyz)

    def catch_up(self, now=None):
        """Take every sample due by now."""
        if self.next_t is None:
            return
        now = self.m.vtime() if now is None else now
        p = self.period()
        if now < self.next_t:
            return
        n = int((now - self.next_t) / p) + 1
        fifo_on = self.regs[0x3E] >> 6
        # only the newest FIFO_DEPTH frames can still be in the FIFO
        first = max(0, n - self.FIFO_DEPTH) if fifo_on else n - 1
        if fifo_on and len(self.fifo) + n > self.FIFO_DEPTH:
            self.overrun = True
        for i in range(first, n):
            self.latest = self.sample(self.next_t + i * p)
            if fifo_on:
                self.fifo.append(self.frame(self.latest))
        self.samples += n
        self.next_t += n * p

    def read_reg(self, reg):
        self.catch_up()
        if 0x02 <= reg <= 0x07:
            b = self.frame(self.latest)[reg - 0x02]
            return b | 1 if reg % 2 == 0 else b            # bit 0 of the low byte: new data
        if reg == 0x0C:
            return len(self.fifo) | (0x80 if self.overrun else 0)
        if reg == 0x3F:
            if not self.fifo:
                return 0
            b = self.fifo[0][self.fifo_byte]
            self.fifo_byte += 1
            if self.fifo_byte == 6:
                self.fifo.popleft()
                self.fifo_byte = 0
                self.overrun = False
            return b
        return self.regs[reg]

    def advance(self, reg):
        return reg if reg == 0x3F else (reg + 1) & 0xFF        # the FIFO port does not auto-increment

    # -- interrupts ----------------------------------------------------------------------
    def int_due(self):
        """When the next enabled interrupt is due, or None."""
        p = self.period()
        if p is None or self.next_t is None:
            return None
        if self.regs[0x17] & 0x10:                          # new data
            return self.next_t
        if self.regs[0x17] & 0x40 and self.regs[0x3E] >> 6:  # FIFO watermark
            need = max(1, (self.regs[0x3D] & 0x3F or 1) - len(self.fifo))
            return self.next_t + (need - 1) * p
        return None

    def arm_timer(self):
        t = self.int_due()
        self.timer_seq += 1
        if t is not None:
            seq = self.timer_seq
            self.m.at(t, lambda: self.on_timer(seq))

    def on_timer(self, seq):
        if seq != self.timer_seq:                           # superseded by a reconfiguration
            return
        self.catch_up()
        due = self.int_due()
        if due is not None and due <= self.m.vtime() + 1e-9:
            self.ints += 1
            self.bus.trigger(self.addr)                     # the PPI task reads the FIFO
            if self.regs[0x17] & 0x40 and self.int_due() is not None and self.int_due() <= self.m.vtime():
                # nobody drained the FIFO: the level stays high, try again next sample
                self.timer_seq += 1
                seq = self.timer_seq
                self.m.at(self.m.vtime() + self.period(), lambda: self.on_timer(seq))
                return
        self.arm_timer()


class VC9202(RegDevice):
    """Vcare VC9202 optical heart-rate / SpO2 front end on I2CMT0, address 0x33,
    its INT line on GPIO 22. Modelled from the vendor driver (vc9202_driver.c):

      0x00 chip ID 0x21      0x01 status (0: no overload or conflict)
      0x02 events of the last interrupt (the driver reads it twice per interrupt):
           PPG 1<<0, ENV 1<<1, FIFO 1<<2, OV 1<<3, PS 1<<4
      0x03 FIFO write index, 0x80..0xFF; samples are big-endian 16-bit, one per slot
      0x04-0x06 4-bit pre / ambient / PS levels   0x07-0x0A oscillator count, twice
      0x10 slots (bit 0 slot 0, bit 1 slot 1) and bit 7 run   0x11 interrupt enables
      0x13 FIFO depth - 1 (samples per interrupt)   0x14-0x15 20 kHz / rate - 1
      0x16 PS interval   0x3B <- 0x5A soft reset   0x41-0x46 8-bit ambient / pre / PS
      0x47-0x4A PD bias (ambient)   0x4B-0x4E bio (skin) values   0x80-0xFF FIFO

    Sampling runs while 0x10 bit 7 is set. Every FIFO depth samples the chip
    sets FIFO (and PS) in 0x02 and pulses INT. The wrist is set with wear():
    worn (PS high, ambient dark, skin detected) with a pulse at bpm, or off
    the wrist. In HR mode slot 0 is the green LED; in SpO2 mode slot 0 is
    infrared and slot 1 red, with a red/infrared perfusion ratio of 0.5. The
    stock SpO2 algorithm reads 97-98 % for any ratio from 0.3 to 0.8, so the
    model has no SpO2 setting: it gives a healthy reading."""
    CHIP_ID = 0x21
    INT_PIN = 22
    OSC_HZ = 20_000
    PPG_DC = 2400                   # ADC counts with the AGC's default LED current
    PERFUSION = 0.012               # pulse amplitude / DC, green light at the wrist

    def __init__(self, m, bus, addr=0x33):
        super().__init__("VC9202", addr)
        self.m, self.bus = m, bus
        self.worn, self.bpm = True, 72.0
        self.seq = 0
        self.ints = 0
        self.samples = 0
        self.reset()

    def wear(self, worn=True, bpm=72.0):
        self.worn, self.bpm = worn, float(bpm)
        self.update_levels()

    def reset(self):
        self.regs[:] = bytes(256)
        self.regs[0x00] = self.CHIP_ID
        self.regs[0x03] = 0x80
        self.running = False
        self.next_t = None
        self.seq += 1
        self.update_levels()

    def update_levels(self):
        """The slowly changing values: PS (skin reflection), ambient light, skin (bio)."""
        r = self.regs
        if self.worn:
            ps, env, pdbias, bio = 0xC8, 0x1, 0x20, 0x0640
        else:
            ps, env, pdbias, bio = 0x10, 0x9, 0x90, 0x0080
        r[0x04] = env << 4 | 0x2
        r[0x05] = env << 4 | 0x2
        r[0x06] = env << 4 | ps >> 4
        r[0x41:0x44] = bytes([env << 4] * 3)
        r[0x44:0x46] = b"\x20\x20"
        r[0x46] = ps
        r[0x47:0x4B] = bytes([0, 0, pdbias >> 4, pdbias & 0xF])
        r[0x4B:0x4F] = struct.pack(">HH", bio, bio)

    # -- registers ------------------------------------------------------------------
    def write_reg(self, reg, val):
        if reg == 0x3B:
            if val == 0x5A:
                self.reset()
            return
        if reg in (0x00, 0x02, 0x03) or reg >= 0x40:
            return                              # read-only
        old = self.regs[reg]
        self.regs[reg] = val
        if reg == 0x10 and (old ^ val) & 0x80:
            self.start() if val & 0x80 else self.stop()

    def read_reg(self, reg):
        if 0x07 <= reg <= 0x0A:
            n = int(self.m.vtime() * self.OSC_HZ) & 0xFFFF
            return n >> 8 if reg in (0x07, 0x09) else n & 0xFF
        if reg == 0x4D:                         # read little-endian by the ESD check
            return self.regs[0x4E]
        if reg == 0x4E:
            return self.regs[0x4D]
        return self.regs[reg]

    # -- sampling -------------------------------------------------------------------
    def rate(self):
        div = self.regs[0x14] << 8 | self.regs[0x15]
        return self.OSC_HZ / (div + 1) if div else 25.0

    def slots(self):
        return [i for i in (0, 1) if self.regs[0x10] >> i & 1]

    def start(self):
        self.running = True
        self.m.gpio_set(self.INT_PIN, 0)
        self.next_t = self.m.vtime() + 1 / self.rate()
        self.seq += 1
        self.schedule()

    def stop(self):
        self.running = False
        self.seq += 1

    def schedule(self):
        n = self.regs[0x13] + 1
        when = self.next_t + (n - 1) / self.rate()
        seq = self.seq
        self.m.at(when, lambda: self.on_fifo(seq))

    def on_fifo(self, seq):
        if seq != self.seq or not self.running:
            return
        n, rate = self.regs[0x13] + 1, self.rate()
        slots = self.slots()
        w = self.regs[0x03]
        for k in range(n):
            t = self.next_t + k / rate
            for slot in slots:
                self.regs[w:w + 2] = struct.pack(">H", self.ppg(slot, t))
                w = 0x80 if w >= 0xFE else w + 2
            self.samples += 1
        self.regs[0x03] = w
        self.next_t += n / rate
        events = (FIFO_EVENT if slots else 0) | PS_EVENT
        self.regs[0x02] = events & self.regs[0x11]
        if self.regs[0x02]:
            self.ints += 1
            self.m.gpio_set(self.INT_PIN, 1)
            self.m.at(self.m.vtime() + 0.001, lambda: self.m.gpio_set(self.INT_PIN, 0))
        self.schedule()

    def ppg(self, slot, t):
        """One ADC sample. Worn: a pulse wave at bpm (a fast systolic rise, a
        slower fall with a dicrotic notch) on the DC level; off the wrist:
        flat."""
        if not self.worn:
            return 300
        phase = (t * self.bpm / 60.0) % 1.0
        wave = pulse_wave(phase)
        ac = self.PERFUSION
        if self.regs[0x10] & 3 == 3 and slot == RED_SLOT:     # SpO2: red
            ac *= SPO2_RATIO
        return int(self.PPG_DC * (1.0 - ac * wave))


FIFO_EVENT, PS_EVENT = 1 << 2, 1 << 4
RED_SLOT = 1
SPO2_RATIO = 0.5                # red AC/DC over infrared AC/DC


def pulse_wave(phase):
    """Blood volume over one beat, 0..1 (light absorbed rises with volume)."""
    if phase < 0.15:
        return math.sin(phase / 0.15 * math.pi / 2)
    x = (phase - 0.15) / 0.85
    return max(0.0, (1 - x) ** 1.5 + 0.12 * math.exp(-((x - 0.35) / 0.08) ** 2))
