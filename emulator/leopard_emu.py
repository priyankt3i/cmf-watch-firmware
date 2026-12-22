#!/usr/bin/env python3
"""leopard_emu - boot-test Actions ATS30xx ("leopard") watch firmware before flashing.

Runs a real app.bin (stock CMF Watch Pro 2 image, a patched stock image, or one
built from the Actions SDK) on an emulated Cortex-M33 and reports how far it
gets. This is a smoke test, not a full watch simulator: it answers "does this
image get through early boot, kernel start and driver init without faulting?"
before the image ever reaches real flash.

What is modelled
  CPU        Cortex-M33 via Unicorn, with exception entry/return, NVIC, PendSV,
             SVC, BASEPRI/PRIMASK masking and WFI implemented here (Unicorn has
             no NVIC of its own).
  Memory     XIP flash at 0x10000000 (app.bin incl. its 512-byte ACTH header),
             SRAM 0x2FF00000-0x30080000, PSRAM 0x38000000 (32 MiB).
  Boot ROM   High-level stand-ins for the ROM API tables the firmware calls
             (0x188 brom_api, 0x7030 libc, 0x7090 misc, 0x70a0 libgui).
  Timer0/2   0x4000C100, IRQ 2 - drives the Zephyr system tick.
  PDMA       0x4001C000 - copies printk ring-buffer data to the UART console.
  UART0-2    0x40038000/0x4003C000/0x40040000 - TX captured as console output.
  Everything else in 0x40000000-0x400FFFFF and the BT controller window
  0x01100000 is a register file: writes are stored, reads return the stored
  value. Polling loops that spin on a register are detected and released by
  trying other values, and every such register is listed in the report.

Not modelled: display output, touch, sensors, flash controller writes,
Bluetooth radio, DSP. Code paths that wait on those for real will show up in
the report as the last PCs reached or as auto-released polls.

Usage
  leopard_emu.py app.bin [--elf zephyr.elf] [--max-instr 200000000] [--seconds 2]
  leopard_emu.py original_ota.bin      (OTA files are unpacked automatically)

Exit status: 0 = reached the run budget without a fault, 1 = fault/lockup.
"""

import argparse
import bisect
import ctypes
import collections
import heapq
import os
import struct
import sys
import time
import zlib

from unicorn import (Uc, UcError, UC_ARCH_ARM, UC_PROT_ALL, UC_MODE_THUMB, UC_MODE_MCLASS,
                     UC_HOOK_CODE, UC_HOOK_INTR, UC_HOOK_MEM_UNMAPPED,
                     UC_HOOK_MEM_READ_UNMAPPED, UC_HOOK_MEM_WRITE_UNMAPPED,
                     UC_HOOK_MEM_FETCH_UNMAPPED)
from unicorn.arm_const import *  # noqa: F401,F403

from btc import BTController, INT_TO_BT_CPU, PENDING_FROM_BT_CPU  # noqa: E402
from de import DisplayEngine  # noqa: E402
import sensors  # noqa: E402
from vglite import VGLite  # noqa: E402

try:
    import numpy as np                  # optional: faster pixel conversion for screenshots
except ImportError:
    np = None

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

FLASH_BASE = 0x10000000
FLASH_SIZE = 0x01000000
SRAM_BASE = 0x2FF00000
SRAM_SIZE = 0x00180000          # up to 0x30080000: SRAM, SHARE_RAM, DSP_SRAM, IDT_LIST
PSRAM_BASE = 0x38000000
PSRAM_WT = 0x34000000           # write-through alias
PSRAM_UNCACHED = 0x3C000000
FLASH_UNCACHED = 0x14000000
PSRAM_SIZE = 0x02000000
ROM_BASE = 0x00000000
ROM_SIZE = 0x00010000
PERIPH_BASE = 0x40000000
PERIPH_SIZE = 0x00100000
BTC_BASE = 0x01100000
BTC_SIZE = 0x00100000
SCS_BASE = 0xE000E000
SCS_SIZE = 0x00001000
EXC_RETURN_PAGE = 0xFFFFF000
NOR_SIZE = 0x01000000           # 16 MiB virtual SPI NOR behind the ROM driver
SDFS_VADDR = 0x12000000         # CONFIG_SD_FS_VADDR_START: XIP window onto the sdfs partition
BOOT_INFO_ADDR = 0x2FF60000     # CONFIG_SRAM_BASE_ADDRESS - 0x400 (soc_boot.h)
NOR_CHIPID = 0x1940C8           # GigaDevice, 256 Mbit

EARLY_STOP_INSTR = 200         # virtual instructions charged for a chunk cut short
STEP_WINDOW = 64               # instructions single-stepped while an exception is masked
CPU_HZ = 32_000_000            # timer clock (HOSC) per CONFIG_SYS_CLOCK_HW_CYCLES_PER_SEC
INSTR_PER_TIMER_TICK = 1       # 1 instruction == 1 timer cycle (coarse, deterministic)
CMU_TIMER0CLK = 0x40001040     # clock source of TIMERn at +4n

UART_BASES = {0x40038000: "UART0", 0x4003C000: "UART1", 0x40040000: "UART2"}
TIMER_BASE = 0x4000C100
RTC_REG_BASE = 0x4000C000         # RTC power domain: survives a reboot
WD_CTL = RTC_REG_BASE + 0x20
RTC_REMAIN = range(RTC_REG_BASE + 0x30, RTC_REG_BASE + 0x48, 4)     # RTC_REMAIN0..5: reboot reason, pstore
PMUADC_CTL = 0x40004200           # adc_acts_leopard.c struct acts_pmu_adc
PMUADC_INTMASK = 0x40004204
PMUADC_PD = 0x40004208
BATADC_DATA = 0x40004214
IRQ_LRADC = 51
# Side button: the PMU's ON/OFF key (soc_pmu.c, onoff_key_acts.c). While it is
# held SYSTEM_SET_SVCC bit 17 reads 1; a press sets WAKE_PD_SVCC pending bits
# (write 1 to clear) and raises IRQ_PMU when PMU_INTMASK enables them.
PMU_INTMASK = 0x40004040
SYSTEM_SET_SVCC = 0x40004108
WAKE_PD_SVCC = 0x40004114
ONOFF_PRES = 1 << 17
WAKE_ONOFF_L, WAKE_ONOFF_S = 1 << 0, 1 << 1
ONOFF_LONG_S = 1.0                  # hardware long-press pending (only used when short detect is off)
IRQ_PMU = 52
MT3511_STEP = 24                    # crown motion counts per notch (the stock driver reports at > 19)
I2C_BASES = {0x40044000: 18, 0x40048000: 19, 0x4004C000: 25, 0x40074000: 26}   # base -> IRQ
I2CMT_BASES = {0x40088000: (62, 0), 0x4008C000: (63, 1)}    # base -> (IRQ, bus id), i2cmt_leopard.c
PWM_BASE = 0x40060000               # soc_regs.h PWM_REG_BASE: channel n at +0x100n (pwm_acts.c)
GPIO_BASE = 0x40068000              # soc_gpio.h: CTL(n) +4n, ODAT +0x200, BSR +0x210, BRR +0x220, IDAT +0x230, IRQ_PD +0x240
IRQ_GPIO = 37
LCD_W = LCD_H = 466
GPU_BASE = 0x40070000               # VeriSilicon VG-Lite (vg_lite_hw.h)
IRQ_GPU = 59
TE_HZ = 55                          # jx07003_co5300 "set refresh 55 Hz"
SDMA_BASE = 0x40078000              # dma2d_lite.h SDMA_Type: CHAN_CTL[n] +0x100(n+1), LINE_CTL[n] +0xC00+0x20n
SDMA_IRQS = {0: 38, 1: 39, 2: 44, 3: 45, 4: 42}     # soc_irq.h IRQ_ID_SDMA0..4
LCDC_BASE = 0x40064000              # lcdc_leopard.h LCDC_Type
IRQ_LCD = 43
SETTLE = 0.02                       # --frames: a screen update is complete after this long without transfers
LCD_FRAME_S = 0.008                 # QSPI time for one full 466x466 RGB565 frame (~55 MB/s)
JPEG_BASE = 0x40094000              # jpeg_hw.h JPEG_HW_Type
IRQ_JPEG = 57
DE_BASE = 0x4006C000                # de_leopard.h DE_Type
IRQ_DE = 49
DMA_BASE = 0x4001C000
DMA_CHANNELS = 10
IRQ_TIMER0 = 2
IRQ_DMA0 = 27
NUM_IRQS = 64

# Exception numbers
EXC_NMI, EXC_HARDFAULT, EXC_SVC, EXC_PENDSV, EXC_SYSTICK = 2, 3, 11, 14, 15


class EmuStop(Exception):
    pass


def poll_candidates(v):
    """Values to try, in order, for a register a wait loop is stuck on.

    Wait loops usually test one bit (set or clear) or compare a small field
    with a constant (e.g. a FIFO level == 16), so try inverted/all/none first,
    then single bits, then small integers in the low byte.
    """
    c = [v ^ 0xFFFFFFFF, 0xFFFFFFFF, 0, v | 1, v & ~1]
    c += [v | (1 << k) for k in range(32)] + [v & ~(1 << k) for k in range(32)]
    c += [(v & ~0xFF) | k for k in range(256)]
    seen, out = set(), []
    for x in c:
        x &= 0xFFFFFFFF
        if x != v and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------------------------------------------------------------------
# Symbols (optional, from an ELF built with the SDK)
# ---------------------------------------------------------------------------

class Symbols:
    """Function names from an ELF (SDK builds) or a text symbol file
    ("0xADDR name ..." per line, as tools/libmatch.py writes for stock images)."""

    def __init__(self, elf=None):
        self.addrs, self.names = [], []
        if elf and open(elf, "rb").read(4) != b"\x7fELF":
            syms = []
            for line in open(elf):
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith("0x") and (len(parts) < 3 or parts[2] != "data"):
                    syms.append((int(parts[0], 16) & ~1, parts[1]))
            syms.sort()
            self.addrs = [a for a, _ in syms]
            self.names = [n for _, n in syms]
            return
        if elf:
            try:
                from elftools.elf.elffile import ELFFile
            except ImportError:
                print("note: pyelftools not installed, no symbols", file=sys.stderr)
                return
            with open(elf, "rb") as f:
                e = ELFFile(f)
                st = e.get_section_by_name(".symtab")
                syms = []
                for s in st.iter_symbols():
                    if s["st_info"]["type"] == "STT_FUNC" and s["st_value"]:
                        syms.append((s["st_value"] & ~1, s.name))
                syms.sort()
                self.addrs = [a for a, _ in syms]
                self.names = [n for _, n in syms]

    def lookup(self, addr):
        if not self.addrs:
            return "0x%08x" % addr
        i = bisect.bisect_right(self.addrs, addr & ~1) - 1
        if i < 0:
            return "0x%08x" % addr
        return "%s+0x%x" % (self.names[i], (addr & ~1) - self.addrs[i])

    def addr_of(self, name):
        try:
            return self.addrs[self.names.index(name)]
        except ValueError:
            return None


# ---------------------------------------------------------------------------
# Timers (soc_timer.h / acts_timer.c / acts_hrtimer.c)
#   CTL bit0 ZIPD pending (write 1 clears), bit1 ZIEN irq enable, bit2 RELO,
#   bit5 EN, bit11 count up. Up-counters raise the IRQ when CNT reaches VAL
#   (Timer0: system tick, Timer2: free-running cycle counter); down-counters
#   load VAL on enable and raise the IRQ at zero (Timer1: hrtimer).
# ---------------------------------------------------------------------------

class Timer:
    IRQS = [2, 3, 4, 5, 6, 10]                  # TIMER0..TIMER5 (soc_irq.h)

    def __init__(self, idx, m):
        self.idx, self.m = idx, m
        self.ctl = 0
        self.val = 0
        self.pending = 0
        self.base_cnt = 0
        self.base_instr = 0
        self.last = 0

    @property
    def running(self):
        return bool(self.ctl & (1 << 5))

    @property
    def up(self):
        return bool(self.ctl & (1 << 11))

    # CMU_TIMERnCLK picks the counting clock: 0 the 32 MHz crystal (HOSC),
    # 1 HOSC/32 = 1 MHz (i2cmt_lark.c; TIMER4, the heart-rate driver's clock
    # check), 4 the 32 kHz RC oscillator, which the firmware switches to before
    # it sleeps (acts_timer.c) and which TIMER3 uses to pace the accelerometer.
    # The firmware takes the RC oscillator to run at 32768 Hz (its calibration
    # reads 0 here and it falls back to that).
    CLOCKS = {0: CPU_HZ, 1: CPU_HZ // 32, 4: 32_768}

    def rate(self):
        return self.CLOCKS.get(self.m.regs.get(CMU_TIMER0CLK + 4 * self.idx, 0) & 7, CPU_HZ)

    def elapsed(self):
        n = (self.m.instr - self.base_instr) // INSTR_PER_TIMER_TICK
        rate = self.rate()
        return n if rate == CPU_HZ else n * rate // CPU_HZ

    def to_instr(self, ticks):
        """Instruction ticks until the counter has moved on by ticks."""
        rate = self.rate()
        if rate == CPU_HZ:
            return ticks
        done = (self.m.instr - self.base_instr) // INSTR_PER_TIMER_TICK
        need = -(-(self.elapsed() + ticks) * CPU_HZ // rate)
        return max(0, need - done)

    def set_clock(self, v):
        """CMU_TIMERnCLK is about to change: keep the count, restart the base."""
        if self.running:
            self.base_cnt = self.cnt()
            self.base_instr = self.m.instr

    def cnt(self):
        if not self.running:
            return self.base_cnt
        e = self.elapsed()
        if self.up:
            if self.ctl & 4 and self.val:            # reload: wrap at VAL
                return (self.base_cnt + e) % (self.val + 1) if self.val != 0xFFFFFFFF else (self.base_cnt + e) & 0xFFFFFFFF
            return (self.base_cnt + e) & 0xFFFFFFFF
        if self.ctl & 4 and self.val:
            period = self.val
            return period - ((period - self.base_cnt + e) % period) if e else self.base_cnt
        return max(0, self.base_cnt - e)

    def restart(self, cnt):
        self.base_cnt = cnt & 0xFFFFFFFF
        self.base_instr = self.m.instr
        self.last = self.base_cnt

    def write_ctl(self, v):
        if v & 1:
            self.pending = 0
            self.m.irq_pending[self.IRQS[self.idx]] = False
        was = self.running
        cur = self.cnt()
        self.ctl = v & ~1
        if self.running and not was:
            self.restart(0 if self.up else self.val)
        elif not self.running and was:
            self.base_cnt = cur

    def write_val(self, v):
        self.val = v & 0xFFFFFFFF
        self.last = self.cnt()

    def set_cnt(self, v):
        self.restart(v)

    def cycles_to_event(self):
        if not (self.running and self.ctl & 2) or self.pending:
            return None
        c = self.cnt()
        if self.up:
            d = (self.val - c) & 0xFFFFFFFF
            return self.to_instr(d) if d < 0x80000000 else None
        return self.to_instr(c)

    def update(self):
        if not self.running:
            return
        c = self.cnt()
        fire = False
        if self.up:
            # did CNT pass VAL since the last look? (modular, forward only)
            if ((self.val - self.last) & 0xFFFFFFFF) <= ((c - self.last) & 0xFFFFFFFF) and c != self.last:
                fire = True
        else:
            if c == 0 and self.last != 0:
                fire = True
        self.last = c
        if fire:
            self.pending = 1
            if self.ctl & 2:
                self.m.irq_pending[self.IRQS[self.idx]] = True


# ---------------------------------------------------------------------------
# The machine
# ---------------------------------------------------------------------------

class Leopard:
    def __init__(self, files, symbols, verbose=False, trace_mmio=False, battery_mv=3900,
                 layout=None, rtc=None):
        if isinstance(files, (bytes, bytearray)):
            files = {"app.bin": bytes(files)}
        self.files = files
        self.battery_mv = battery_mv
        self.sym = symbols
        self.verbose = verbose
        self.trace_mmio = trace_mmio
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M33)

        # memory
        uc.mem_map(ROM_BASE, ROM_SIZE)
        # Flash (XIP via SPI0 cache) and PSRAM (SPI1 cache) are each visible
        # at several aliases (spicache.h); back every alias with one buffer.
        # NOR: the uncached window (0x14000000) shows the chip from offset 0;
        # the XIP window (0x10000000) starts at the SYSTEM partition and the
        # sdfs window (0x12000000) at the sdfs partition (spicache.c).
        self._bufs = []
        self.layout = layout or FlashLayout(files)     # a reboot passes the old flash contents in
        nor = ctypes.create_string_buffer(bytes(self.layout.nor), NOR_SIZE)
        self._bufs.append(nor)
        self.nor = (ctypes.c_char * NOR_SIZE).from_buffer(nor)
        base = ctypes.addressof(nor)
        uc.mem_map_ptr(FLASH_UNCACHED, NOR_SIZE, UC_PROT_ALL, base)
        sys_off, sdfs_off = self.layout.sys_off, self.layout.sdfs_off
        uc.mem_map_ptr(FLASH_BASE, NOR_SIZE - sys_off, UC_PROT_ALL, base + sys_off)
        uc.mem_map_ptr(SDFS_VADDR, NOR_SIZE - sdfs_off, UC_PROT_ALL, base + sdfs_off)
        uc.mem_map(SRAM_BASE, SRAM_SIZE)
        uc.mem_write(BOOT_INFO_ADDR, self.layout.boot_info())
        self._alias(PSRAM_SIZE, [PSRAM_BASE, PSRAM_WT, PSRAM_UNCACHED])
        uc.mem_map(EXC_RETURN_PAGE, 0x1000)
        uc.mmio_map(PERIPH_BASE, PERIPH_SIZE, self._p_read, None, self._p_write, None)
        uc.mmio_map(BTC_BASE, BTC_SIZE, self._p_read_btc, None, self._p_write_btc, None)
        uc.mmio_map(SCS_BASE, SCS_SIZE, self._scs_read, None, self._scs_write, None)

        # state
        self.regs = dict(rtc or {})             # generic register file (RTC domain carried over a reboot)
        self.reboot = None                      # reboot type once the firmware resets the chip
        # always-on (SVCC) domain of a watch that has been running before:
        # WKEN_CTL_SVCC bits 30-31 mark "not the first boot after the battery
        # was connected" (soc_pm.c bat_poweron_init powers off otherwise)
        self.regs[0x40004110] = 3 << 30
        # I2C buses; the CST820 touch controller answers at 0x15 on I2C0.
        # Other addresses NACK (the CST820 bootloader at 0x6a included, so
        # the stock driver skips its touch-firmware update).
        self.i2c = {b: I2CController(self, b, irq) for b, irq in I2C_BASES.items()}
        self.touch = CST820()
        self.i2c[0x40044000].devices[0x15] = self.touch
        # The crown's rotation sensor on I2C2 (the stock "knob" device);
        # pressing the crown is the PMU ON/OFF key below.
        self.crown = MT3511(self)
        self.i2c[0x4004C000].devices[0x75] = self.crown
        self.onoff_down = False
        self.wake_pd = 0
        # GPIO: levels the emulator drives (pin -> 0/1) and interrupt pending bits
        self.gpio_level = {}
        self.gpio_pd = [0, 0, 0]
        self.schedule = []                      # heap of (instr, seq, callback)
        self.sched_seq = 0
        self.touch_int_pin = None
        self.gpu_intr = 0
        self.gpu_kicks = 0
        self.te_int_pin = None
        self.te_count = 0
        self.sdma = SDMA(self)
        self.pwm = PWM(self)
        # The sensor buses (I2CMT0/1) and the sensors on them.
        self.i2cmt = {b: sensors.I2CMT(self, b, irq, bus) for b, (irq, bus) in I2CMT_BASES.items()}
        self.i2cmt_bus = {c.bus: c for c in self.i2cmt.values()}
        self.accel = sensors.STK8321(self, self.i2cmt_bus[1])
        self.i2cmt_bus[1].devices[self.accel.addr] = self.accel
        self.ppi = sensors.PPI(self)
        self.hr = sensors.VC9202(self, self.i2cmt_bus[0])
        self.i2cmt_bus[0].devices[self.hr.addr] = self.hr
        self.jpeg = JPEGDecoder(self)
        self.lcd = LCDC(self)
        self.de = DisplayEngine(self)
        self.gpu = VGLite(self)
        self.btc = BTController(self)
        self.at(0.001, self._btc_tick)
        self.at(0.1, self._te_tick)
        # VG-Lite identity the firmware's vg_lite_options.h expects (GC265 rev 0x2001, CID 0x421)
        self.regs.update({GPU_BASE + 0x20: 0x265, GPU_BASE + 0x24: 0x2001, GPU_BASE + 0x30: 0x421, GPU_BASE + 0xE8: 0})
        self.events = []                        # log of injected input
        self.nor_writes = self.nor_erases = 0
        self.console = {n: bytearray() for n in UART_BASES.values()}
        self.echo_console = True                # print UART0 lines as they arrive
        self.console_line = bytearray()
        self.poll_count = collections.Counter()
        self.poll_last = {}
        self.released_polls = collections.OrderedDict()
        self.overrides = {}
        self.mmio_seq = 0
        self.unmapped = []
        self.mmio_touched = collections.Counter()
        self.instr = 0                          # executed instructions (virtual time)
        self.wfi_skips = 0
        self.chunks = 0
        self.stop_reason = None
        self.fault = None

        # NVIC / SCB
        self.vtor = FLASH_BASE + 0x200
        self.irq_enabled = [False] * NUM_IRQS
        self.irq_pending = [False] * NUM_IRQS
        self.irq_prio = [0] * NUM_IRQS
        self.shpr = [0] * 16
        self.pendsv_pending = False
        self.active = []                        # stack of active exception numbers
        self.ccr = 0x200
        self.exc_counts = collections.Counter()

        # timers (see Timer class)
        self.timers = [Timer(i, self) for i in range(len(Timer.IRQS))]
        # The bootloader leaves Timer2 running as the free cycle counter
        # (bootloader/drivers/timer/acts_timer.c); early k_busy_wait() needs it.
        self.timers[2].write_val(0xFFFFFFFF)
        self.timers[2].write_ctl(0x824)
        self.early_stop = False

        # dma
        self.dma_ip = 0
        self.dma_ie = 0
        self.dma = [[0] * 8 for _ in range(DMA_CHANNELS)]

        self.hle_funcs = {}
        self.flash_abi = None
        self._install_rom()
        self._setup_spinand()
        uc.hook_add(UC_HOOK_INTR, self._on_intr)
        uc.hook_add(UC_HOOK_CODE, self._on_rom_code, begin=ROM_BASE, end=ROM_BASE + ROM_SIZE - 1)
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._on_unmapped)

    def _alias(self, size, bases):
        buf = ctypes.create_string_buffer(size)
        self._bufs.append(buf)
        for b in bases:
            self.uc.mem_map_ptr(b, size, UC_PROT_ALL, ctypes.addressof(buf))

    # -- helpers ----------------------------------------------------------
    def r(self, reg):
        return self.uc.reg_read(reg)

    def w(self, reg, val):
        self.uc.reg_write(reg, val & 0xFFFFFFFF)

    def rd32(self, addr):
        return struct.unpack("<I", self.uc.mem_read(addr, 4))[0]

    def wr32(self, addr, val):
        self.uc.mem_write(addr, struct.pack("<I", val & 0xFFFFFFFF))

    def cstr(self, addr, limit=4096):
        out = bytearray()
        while len(out) < limit:
            b = self.uc.mem_read(addr + len(out), 64)
            i = b.find(b"\0")
            if i >= 0:
                out += b[:i]
                break
            out += b
        return bytes(out)

    def pc_name(self, pc=None):
        if pc is None:
            pc = self.r(UC_ARM_REG_PC)
        return self.sym.lookup(pc)

    # -- boot ROM high-level emulation -------------------------------------
    def _install_rom(self):
        """Fill ROM API tables with pointers to HLE stubs (each stub is 'bx lr')."""
        self.rom_funcs = {}
        uc = self.uc
        stub_base = 0x8000
        tables = {
            0x188: ["mbrc_brec_data_check", "nor_read", "snand_read", "card_read", "uart_launcher",
                    "adfu_launcher", "launch", None, "memset", "memcpy", "memcmp", "vsnprintf_mem",
                    None, None, None, None, "image_checksum32"],
            0x7030: ["strcpy", "strncpy", "strchr", "strrchr", "strlen", "strnlen", "strcmp", "strncmp",
                     "strtok_r", "strcat", "strncat", "strstr", "strspn", "strcspn", "memcmp", "memmove",
                     "memcpy", "memset", "memchr", "cbvprintf", "vsnprintf"],
            0x7090: ["decompress"],
            0x70A0: ["gui_%d" % i for i in range(30)],
        }
        n = 0
        for base, names in tables.items():
            for i, name in enumerate(names):
                if name is None:
                    continue
                addr = stub_base + n * 4
                n += 1
                uc.mem_write(addr, b"\x70\x47\x00\xbf")       # bx lr; nop
                self.rom_funcs[addr] = name
                uc.mem_write(base + i * 4, struct.pack("<I", addr | 1))
        # SPI NOR driver table (p_brom_api->p_spinor_api), backed by self.nor
        spinor_names = ["nor_init", "nor_set_clk", "nor_read_chipid", "nor_read_status", "nor_write_status",
                        "nor_read", "nor_write", "nor_erase", "nor_cont_read_reset", "nor_write_rdm",
                        "nor_set_addr_mode", "nor_write_cmd", "nor_transfer"]
        self.spinor_table = 0x7400
        for i, name in enumerate(spinor_names):
            addr = stub_base + n * 4
            n += 1
            uc.mem_write(addr, b"\x70\x47\x00\xbf")
            self.rom_funcs[addr] = name
            uc.mem_write(self.spinor_table + i * 4, struct.pack("<I", addr | 1))
        uc.mem_write(0x188 + 7 * 4, struct.pack("<I", self.spinor_table))
        # cbvprintf needs to call back into firmware code: a Thumb thunk that
        # loops over a buffer we prepare and calls out(c, ctx) for each byte.
        #   push {r4-r7,lr}; mov r4,r0; mov r5,r1; nop(HLE fills r6=buf r7=len)
        #   loop: cbz r7,done; ldrb r0,[r6],#1; mov r1,r5; blx r4; subs r7,#1; b loop
        #   done: ldr r0,=count (HLE writes r0 into scratch) ; pop {r4-r7,pc}
        self.cbv_thunk = 0x9000
        thunk = bytes.fromhex(
            "f0b5"      # push {r4-r7, lr}
            "0446"      # mov r4, r0
            "0d46"      # mov r5, r1
            "00bf"      # nop            <- HLE point (fills r6, r7)
            "2fb1"      # cbz r7, done
            "16f8010b"  # ldrb.w r0, [r6], #1
            "2946"      # mov r1, r5
            "a047"      # blx r4
            "013f"      # subs r7, #1
            "f8e7"      # b loop
            "00bf"      # nop            <- HLE point (sets r0 = count)
            "f0bd"      # pop {r4-r7, pc}
        )
        uc.mem_write(self.cbv_thunk, thunk)
        self.cbv_fill_pc = self.cbv_thunk + 6
        self.cbv_done_pc = self.cbv_thunk + 22
        self.cbv_stack = []
        self.cbv_buf = 0xA000                   # 24 KiB of scratch for formatted text
        self.cbv_buf_next = self.cbv_buf
        # point the cbvprintf table entry at the thunk instead of a plain stub
        idx = tables[0x7030].index("cbvprintf")
        uc.mem_write(0x7030 + idx * 4, struct.pack("<I", self.cbv_thunk | 1))

    def _ret(self, val=None):
        if val is not None:
            self.w(UC_ARM_REG_R0, val)
        self.w(UC_ARM_REG_PC, self.r(UC_ARM_REG_LR))

    def _on_rom_code(self, uc, addr, size, _):
        if addr == self.cbv_fill_pc:
            fmt = self.r(UC_ARM_REG_R2)
            ap = self.r(UC_ARM_REG_R3)
            text = self.format_va(fmt, ap)
            if self.cbv_buf_next + len(text) > self.cbv_buf + 0x6000:
                self.cbv_buf_next = self.cbv_buf
            buf = self.cbv_buf_next
            self.cbv_buf_next += len(text) + 1
            uc.mem_write(buf, text)
            self.cbv_stack.append(len(text))
            self.w(UC_ARM_REG_R6, buf)
            self.w(UC_ARM_REG_R7, len(text))
            return
        if addr == self.cbv_done_pc:
            self.w(UC_ARM_REG_R0, self.cbv_stack.pop() if self.cbv_stack else 0)
            return
        name = self.rom_funcs.get(addr)
        if name is None:
            if addr < 0x8000 or (0x9000 <= addr < 0xA000):
                return
            self.stop("executed unknown ROM address 0x%x" % addr)
            return
        self.exc_counts["rom:" + name] += 1
        r0, r1, r2, r3 = (self.r(UC_ARM_REG_R0), self.r(UC_ARM_REG_R1),
                          self.r(UC_ARM_REG_R2), self.r(UC_ARM_REG_R3))
        m = uc.mem_read
        if name == "memset":
            if r2:
                uc.mem_write(r0, bytes([r1 & 0xFF]) * r2)
            return self._ret(r0)
        if name in ("memcpy", "memmove"):
            if r2:
                uc.mem_write(r0, bytes(m(r1, r2)))
            return self._ret(r0)
        if name == "memcmp":
            a, b = bytes(m(r0, r2)), bytes(m(r1, r2))
            res = 0
            for x, y in zip(a, b):
                if x != y:
                    res = x - y
                    break
            return self._ret(res & 0xFFFFFFFF)
        if name == "memchr":
            # scan in blocks: callers use memchr(s, 0, SIZE_MAX) as strlen
            want, pos, left = bytes([r1 & 0xFF]), r0, r2
            while left > 0:
                k = min(left, 256, 0x1000 - (pos & 0xFFF))
                i = bytes(m(pos, k)).find(want)
                if i >= 0:
                    return self._ret(pos + i)
                pos, left = pos + k, left - k
            return self._ret(0)
        if name == "strlen":
            return self._ret(len(self.cstr(r0, 1 << 20)))
        if name == "strnlen":
            return self._ret(min(len(self.cstr(r0, r1 + 1)), r1))
        if name == "strcpy":
            s = self.cstr(r1, 1 << 20)
            uc.mem_write(r0, s + b"\0")
            return self._ret(r0)
        if name == "strncpy":
            s = self.cstr(r1, r2)[:r2]
            uc.mem_write(r0, s + b"\0" * (r2 - len(s)))
            return self._ret(r0)
        if name in ("strcmp", "strncmp"):
            lim = r2 if name == "strncmp" else 1 << 20
            a, b = self.cstr(r0, lim)[:lim], self.cstr(r1, lim)[:lim]
            res = 0
            for x, y in zip(a + b"\0", b + b"\0"):
                if x != y:
                    res = x - y
                    break
                if x == 0:
                    break
            return self._ret(res & 0xFFFFFFFF)
        if name in ("strchr", "strrchr"):
            s = self.cstr(r0, 1 << 20) + b"\0"
            c = bytes([r1 & 0xFF])
            i = s.find(c) if name == "strchr" else s.rfind(c)
            return self._ret(0 if i < 0 else r0 + i)
        if name in ("strcat", "strncat"):
            d = self.cstr(r0, 1 << 20)
            s = self.cstr(r1, 1 << 20)
            if name == "strncat":
                s = s[:r2]
            uc.mem_write(r0 + len(d), s + b"\0")
            return self._ret(r0)
        if name == "strstr":
            hay, needle = self.cstr(r0, 1 << 20), self.cstr(r1, 1 << 20)
            i = hay.find(needle)
            return self._ret(0 if i < 0 else r0 + i)
        if name in ("strspn", "strcspn"):
            s, acc = self.cstr(r0, 1 << 20), set(self.cstr(r1, 256))
            n = 0
            for ch in s:
                if (ch in acc) != (name == "strspn"):
                    break
                n += 1
            return self._ret(n)
        if name == "strtok_r":
            sep = set(self.cstr(r1, 256))
            p = r0 if r0 else self.rd32(r2)
            if p == 0:
                return self._ret(0)
            s = self.cstr(p, 1 << 20)
            i = 0
            while i < len(s) and s[i] in sep:
                i += 1
            if i == len(s):
                self.wr32(r2, 0)
                return self._ret(0)
            j = i
            while j < len(s) and s[j] not in sep:
                j += 1
            if j < len(s):
                uc.mem_write(p + j, b"\0")
                self.wr32(r2, p + j + 1)
            else:
                self.wr32(r2, 0)
            return self._ret(p + i)
        if name == "vsnprintf":
            text = self.format_va(r2, r3)
            if r1:
                out = text[:r1 - 1]
                uc.mem_write(r0, out + b"\0")
            return self._ret(len(text))
        if name == "image_checksum32":
            data = bytes(m(r0, r1 & ~3))
            return self._ret(sum(struct.unpack("<%dI" % (len(data) // 4), data)) & 0xFFFFFFFF)
        if name.startswith("nor_"):
            return self._nor(name, r0, r1, r2, r3)
        if name == "decompress":            # (src, dst, compressed size, max size): LZ4 block
            out = lz4_block_decompress(bytes(m(r0, r2)), r3)
            if out is None:
                return self._ret(0xFFFFFFFF)
            uc.mem_write(r1, out)
            return self._ret(len(out))
        if name.startswith("gui_"):
            return self._ret(0)            # software blend/rotate: no display modelled
        self.stop("ROM function %s is not emulated (called from %s)" % (name, self.pc_name(self.r(UC_ARM_REG_LR))))

    def _nor(self, name, r0, r1, r2, r3):
        uc = self.uc
        self.exc_counts["rom:" + name] += 1
        nor = self.nor
        if name == "nor_read_chipid":
            return self._ret(NOR_CHIPID)
        if name in ("nor_read", "nor_write", "nor_write_rdm"):
            addr, buf, ln = r1 % len(nor), r2, r3
            if ln <= 0 or ln > 0x1000000:
                return self._ret(0)
            if name == "nor_read":
                uc.mem_write(buf, bytes(nor[addr:addr + ln]))
            else:
                data = bytes(uc.mem_read(buf, ln))
                old = bytes(nor[addr:addr + ln])  # NOR: bits only go 1 -> 0
                nor[addr:addr + ln] = bytes(a & b for a, b in zip(old, data))
                self.nor_writes += ln
            return self._ret(0)
        if name == "nor_erase":
            addr, ln = r1 % len(nor), r2
            nor[addr:addr + ln] = b"\xff" * ln
            self.nor_erases += ln
            return self._ret(0)
        if name == "nor_transfer":
            # (sni, cmd, addr, addr_len, buf, length, dummy, flag): args 4+ on stack
            sp = self.r(UC_ARM_REG_SP)
            buf, length = self.rd32(sp), self.rd32(sp + 4)
            cmd, addr = r1 & 0xFF, r2
            if buf and 0 < length < 0x100000:
                if cmd == 0x9F:
                    data = struct.pack("<I", NOR_CHIPID)[:3].ljust(length, b"\0")
                elif cmd in (0x03, 0x0B, 0x3B, 0x6B, 0xBB, 0xEB, 0x13, 0x0C):
                    a = addr % len(nor)
                    data = bytes(nor[a:a + length])
                else:
                    data = b"\0" * length
                if not (r1 & 0x100):
                    uc.mem_write(buf, data[:length])
            return self._ret(0)
        return self._ret(0)   # init, set_clk, status, cmd, addr mode: succeed

    def format_va(self, fmt_addr, ap):
        """printf-style formatting with an AAPCS va_list (a pointer to the args)."""
        fmt = self.cstr(fmt_addr, 2048)
        out = bytearray()
        i = 0

        def arg32():
            nonlocal ap
            v = self.rd32(ap)
            ap += 4
            return v

        def arg64():
            nonlocal ap
            ap = (ap + 7) & ~7
            lo, hi = self.rd32(ap), self.rd32(ap + 4)
            ap += 8
            return lo | (hi << 32)

        while i < len(fmt):
            c = fmt[i]
            if c != 0x25:
                out.append(c)
                i += 1
                continue
            i += 1
            if i < len(fmt) and fmt[i] == 0x25:
                out.append(0x25)
                i += 1
                continue
            flags = b""
            while i < len(fmt) and fmt[i] in b"-+ #0":
                flags += bytes([fmt[i]])
                i += 1
            width = b""
            if i < len(fmt) and fmt[i] == 0x2A:
                width = str(arg32()).encode()
                i += 1
            while i < len(fmt) and 0x30 <= fmt[i] <= 0x39:
                width += bytes([fmt[i]])
                i += 1
            prec = None
            if i < len(fmt) and fmt[i] == 0x2E:
                i += 1
                prec = b""
                if i < len(fmt) and fmt[i] == 0x2A:
                    prec = str(arg32()).encode()
                    i += 1
                while i < len(fmt) and 0x30 <= fmt[i] <= 0x39:
                    prec += bytes([fmt[i]])
                    i += 1
            length = b""
            while i < len(fmt) and fmt[i] in b"hljztL":
                length += bytes([fmt[i]])
                i += 1
            if i >= len(fmt):
                break
            conv = chr(fmt[i])
            i += 1
            spec = "%" + flags.decode() + width.decode() + (("." + prec.decode()) if prec is not None else "")
            try:
                if conv in "di":
                    v = arg64() if length in (b"ll", b"j") else arg32()
                    bits = 64 if length in (b"ll", b"j") else 32
                    if v >> (bits - 1):
                        v -= 1 << bits
                    out += ((spec + "d") % v).encode()
                    continue
                if conv in "uxXo":
                    v = arg64() if length in (b"ll", b"j") else arg32()
                    out += ((spec + conv) % v).encode()
                    continue
                if conv == "p":
                    out += b"0x%08x" % arg32()
                    continue
                if conv == "c":
                    out += ((spec + "c") % chr(arg32() & 0xFF)).encode("latin-1")
                    continue
                if conv == "s":
                    p = arg32()
                    s = self.cstr(p, 1024) if p else b"(null)"
                    if prec:
                        s = s[:int(prec)]
                    wd = int(width or b"0")
                    out += s.ljust(wd) if b"-" in flags else s.rjust(wd)
                    continue
                if conv in "fFeEgG":
                    v = struct.unpack("<d", struct.pack("<Q", arg64()))[0]
                    out += ((spec + conv) % v).encode()
                    continue
            except Exception:
                out += b"<?>"
                continue
            out += b"%" + bytes([ord(conv)])
        return bytes(out)

    # -- stand-ins for firmware functions -------------------------------------
    def hle(self, addr, fn):
        """Run fn() instead of the firmware function at addr (fn sets r0 and returns via _ret)."""
        addr &= ~1
        self.hle_funcs[addr] = fn
        self.uc.hook_add(UC_HOOK_CODE, self._on_hle, begin=addr, end=addr)

    def _on_hle(self, uc, addr, size, _):
        fn = self.hle_funcs.get(addr)
        if fn is not None:
            self.exc_counts["hle:" + fn.__name__.lstrip("_")] += 1
            fn()

    def _setup_spinand(self):
        """SPI-NAND: the stock image links Actions' libspinand (an FTL over SPI3).

        Instead of the chip, emulate the 'spinand' Zephyr flash device: its
        init succeeds and read/write/erase work on the logical NAND image built
        from the partition layout (res.bin, fonts.bin, res_e.bin, sdfs_k.bin).
        """
        found = find_device(self.files["app.bin"], "spinand")
        if not found or found[1] is None:
            return
        self.spinand_dev, init = found
        self.hle(init, self._spinand_init)

    def _spinand_init(self):
        api = self.rd32(self.spinand_dev + 8)
        fns = [self.rd32(api + 4 * i) for i in range(8)]
        names = [self._spinand_read, self._spinand_write, self._spinand_erase]
        for i, f in enumerate(fns):
            if not (f & 1 and FLASH_BASE <= f < FLASH_BASE + FLASH_SIZE):
                if i >= 3:
                    break
                continue
            self.hle(f, names[i] if i < 3 else self._spinand_ok)
        self._ret(0)

    def _flash_args(self, has_buf=True):
        """(offset, buf, len) of a Zephyr flash API call.

        Zephyr's own flash API passes (dev, off_t offset, void *data, size_t len)
        in r0-r3; the public Actions SDK widened offset and len to uint64_t,
        which puts offset in r2:r3 and the rest on the stack. The stock CMF
        image uses the 32-bit form. Decided on the first read.
        """
        r1, r2, r3 = self.r(UC_ARM_REG_R1), self.r(UC_ARM_REG_R2), self.r(UC_ARM_REG_R3)
        sp = self.r(UC_ARM_REG_SP)
        if self.flash_abi is None:
            ram = lambda v: 0x2FF00000 <= v < 0x30100000 or 0x34000000 <= v < 0x40000000
            self.flash_abi = 32 if ram(r2) and r3 < 0x1000000 else 64
        if self.flash_abi == 32:
            return (r1, r2, r3) if has_buf else (r1, None, r2)
        off = r2 | (r3 << 32)
        return (off, self.rd32(sp), self.rd32(sp + 8)) if has_buf else (off, None, self.rd32(sp))

    def _spinand_read(self):
        off, buf, n = self._flash_args()
        nand = self.layout.nand
        nand.reads += n
        self.uc.mem_write(buf, nand.read(off, n))
        self._ret(0)

    def _spinand_write(self):
        off, buf, n = self._flash_args()
        self.layout.nand.writes += n
        self.layout.nand.write(off, bytes(self.uc.mem_read(buf, n)))
        self._ret(0)

    def _spinand_erase(self):
        off, _, n = self._flash_args(has_buf=False)
        self.layout.nand.erases += n
        self.layout.nand.erase(off, n)
        self._ret(0)

    def _spinand_ok(self):
        self._ret(0)

    # -- peripherals ---------------------------------------------------------
    POLL_LIMIT = 64

    def _poll_guard(self, addr, val):
        """Detect firmware spinning on one register and try other values.

        Registers in the generic register file only change when firmware
        writes them, so one instruction reading the same value many times is
        a wait on hardware we do not model. The register is then overridden
        (for every reader, so debounce loops see a stable value) with a series
        of candidates until the wait ends. A firmware write drops the override.
        """
        ov = self.overrides.get(addr)
        if ov is not None:
            val = ov["cands"][ov["idx"]]
        pc = self.r(UC_ARM_REG_PC)
        key = (pc, addr)
        self.mmio_seq += 1
        last = self.poll_last.get(key)
        # a wait loop re-reads the same register with few other MMIO accesses between
        if last is not None and last[0] == val and self.mmio_seq - last[1] <= 4:
            self.poll_count[key] += 1
        else:
            self.poll_count[key] = 0
        self.poll_last[key] = (val, self.mmio_seq)
        if self.poll_count[key] >= self.POLL_LIMIT:
            self.poll_count[key] = 0
            if ov is None:
                base = val
                ov = {"cands": poll_candidates(base), "idx": 0}
                self.overrides[addr] = ov
            else:
                ov["idx"] = (ov["idx"] + 1) % len(ov["cands"])
            val = ov["cands"][ov["idx"]]
            self.poll_last[key] = (val, self.mmio_seq)
            if key not in self.released_polls:
                self.released_polls[key] = (self.pc_name(pc), addr, last[0] if last else 0, val)
        return val

    def _p_read(self, uc, off, size, _):
        addr = PERIPH_BASE + off
        self.mmio_touched[addr & ~0xFFF] += 1
        base = addr & ~0xFFF
        if base in self.i2c and addr - base < 0x2C:
            return self.i2c[base].read(addr - base)
        if GPIO_BASE + 0x230 <= addr < GPIO_BASE + 0x23C:          # IDAT
            grp = (addr - GPIO_BASE - 0x230) // 4
            v = self.regs.get(addr, 0)
            for pin, lvl in self.gpio_level.items():
                if pin // 32 == grp:
                    v = (v | (1 << pin % 32)) if lvl else (v & ~(1 << pin % 32))
            return v
        if GPIO_BASE + 0x240 <= addr < GPIO_BASE + 0x24C:          # IRQ_PD
            return self.gpio_pd[(addr - GPIO_BASE - 0x240) // 4]
        if SDMA_BASE <= addr < SDMA_BASE + 0xD0C:
            return self.sdma.read(addr - SDMA_BASE)
        if base in self.i2cmt:
            return self.i2cmt[base].read(addr - base)
        if addr == SYSTEM_SET_SVCC:
            return self.regs.get(addr, 0) & ~ONOFF_PRES | (ONOFF_PRES if self.onoff_down else 0)
        if addr == WAKE_PD_SVCC:
            return self.regs.get(addr, 0) & ~0x1FFFFF | self.wake_pd
        if base == LCDC_BASE:
            return self.lcd.read(addr - base)
        if JPEG_BASE <= addr < JPEG_BASE + 0x60:
            return self.jpeg.read(addr - JPEG_BASE)
        if DE_BASE <= addr < DE_BASE + 0x800:
            return self.de.read(addr - DE_BASE)
        if base == GPU_BASE:
            if addr == GPU_BASE + 0x004:          # idle: every module idle (VG_LITE_HW_IDLE_STATE 0xB05 included)
                return 0x7FFFFFFF
            if addr == GPU_BASE + 0x010:          # interrupt status, cleared by reading
                v, self.gpu_intr = self.gpu_intr, 0
                return v
            return self.regs.get(addr, 0)
        # UART
        if base in UART_BASES:
            reg = addr - base
            if reg == 0x0C:   # stat: tx fifo empty, rx fifo empty, not full
                return (1 << 10) | (1 << 5)
            if reg == 0x04:
                return 0
        # Timers 0..5 at 0x4000C100 + 0x20*i
        if TIMER_BASE <= addr < TIMER_BASE + 0x20 * len(self.timers):
            t, reg = self.timers[(addr - TIMER_BASE) // 0x20], (addr - TIMER_BASE) % 0x20
            if reg == 0x00:
                t.update()
                return t.ctl | t.pending
            if reg == 0x04:
                return t.val
            if reg == 0x08:
                return t.cnt()
        # DMA
        if DMA_BASE <= addr < DMA_BASE + 0x100 * (DMA_CHANNELS + 1):
            if addr == DMA_BASE:
                return self.dma_ip
            if addr == DMA_BASE + 4:
                return self.dma_ie
            ch, reg = (addr - DMA_BASE) // 0x100 - 1, (addr - DMA_BASE) % 0x100
            if 0 <= ch < DMA_CHANNELS and reg < 0x20:
                if reg == 0x04:
                    return 0            # transfers complete instantly
                if reg == 0x1C:
                    return 0            # remaining count
                return self.dma[ch][reg // 4]
        # PMU ADC (adc_acts_leopard.c): every enabled channel has a fresh
        # sample; battery at --battery-mv (bat_charge_ctrl.c: mv = adc * 300 / 1024),
        # no charger (DC5V 0).
        if PMUADC_CTL <= addr <= PMUADC_CTL + 0x3C:
            if addr == PMUADC_PD:
                return 0xFFF
            if addr == BATADC_DATA:
                return min(0x3FFF, self.battery_mv * 1024 // 300)
            return self.regs.get(addr, 0)
        val = self.regs.get(addr, 0)
        val = self._poll_guard(addr, val)
        if self.trace_mmio:
            print("  R %08x -> %08x @%s" % (addr, val, self.pc_name()), file=sys.stderr)
        return val

    def _p_write(self, uc, off, size, val, _):
        addr = PERIPH_BASE + off
        self.mmio_touched[addr & ~0xFFF] += 1
        base = addr & ~0xFFF
        if self.trace_mmio:
            print("  W %08x <- %08x @%s" % (addr, val, self.pc_name()), file=sys.stderr)
        if base in UART_BASES and addr - base == 0x08:
            self.uart_out(UART_BASES[base], bytes([val & 0xFF]))
            return
        if base in self.i2c and addr - base < 0x2C:
            self.i2c[base].write(addr - base, val)
            return
        if GPIO_BASE + 0x240 <= addr < GPIO_BASE + 0x24C:          # IRQ_PD, write 1 to clear
            self.gpio_pd[(addr - GPIO_BASE - 0x240) // 4] &= ~val
            return
        if SDMA_BASE <= addr < SDMA_BASE + 0xD0C:
            self.sdma.write(addr - SDMA_BASE, val)
            return
        if base in self.i2cmt:
            self.i2cmt[base].write(addr - base, val)
            return
        if PWM_BASE <= addr < PWM_BASE + 0xF00:
            self.regs[addr] = val
            self.pwm.write(addr - PWM_BASE, val)
            return
        if addr == WD_CTL and val == 0x5F:          # sys_pm_reboot(): watchdog reset, now
            self.regs[addr] = val
            self.reboot = self.regs.get(RTC_REG_BASE + 0x3C, 0) & 0xFFFF
            return
        if addr == INT_TO_BT_CPU:
            self.regs[addr] = val
            if val & 1:
                self.btc.notify()
            return
        if addr == PENDING_FROM_BT_CPU:
            self.regs[addr] = 0
            return
        if base == LCDC_BASE:
            self.lcd.write(addr - base, val)
            return
        if JPEG_BASE <= addr < JPEG_BASE + 0x60:
            self.jpeg.write(addr - JPEG_BASE, val)
            return
        if DE_BASE <= addr < DE_BASE + 0x800:
            self.de.write(addr - DE_BASE, val)
            return
        if base == GPU_BASE:
            self.regs[addr] = val
            if addr == GPU_BASE + 0x504:          # CMDBUF_SIZE kicks a command buffer
                # The buffer is drawn at once and "finishes" with the END
                # event (EVENT_END = 0 -> bit 0), like a fast GPU.
                self.gpu_kicks += 1
                self.gpu.submit(self.regs.get(GPU_BASE + 0x500, 0), val)
                self.gpu_intr |= 1
                if self.regs.get(GPU_BASE + 0x014, 0):
                    self.irq_pending[IRQ_GPU] = True
            return
        if CMU_TIMER0CLK <= addr < CMU_TIMER0CLK + 4 * len(self.timers):
            t = self.timers[(addr - CMU_TIMER0CLK) // 4]
            t.set_clock(val)
            self.regs[addr] = val
            t.last = t.cnt()
            self.ppi.rearm()
            return
        if TIMER_BASE <= addr < TIMER_BASE + 0x20 * len(self.timers):
            t, reg = self.timers[(addr - TIMER_BASE) // 0x20], (addr - TIMER_BASE) % 0x20
            if reg == 0x00:
                t.write_ctl(val)
            elif reg == 0x04:
                t.write_val(val)
            elif reg == 0x08:
                t.set_cnt(val)
            self.ppi.rearm()
            return
        if sensors.WIC_BASE <= addr < sensors.WIC_BASE + 0x40:
            self.regs[addr] = val
            self.ppi.write(addr - sensors.WIC_BASE, val)
            return
        if DMA_BASE <= addr < DMA_BASE + 0x100 * (DMA_CHANNELS + 1):
            if addr == DMA_BASE:
                self.dma_ip &= ~val
                return
            if addr == DMA_BASE + 4:
                self.dma_ie = val
                return
            ch, reg = (addr - DMA_BASE) // 0x100 - 1, (addr - DMA_BASE) % 0x100
            if 0 <= ch < DMA_CHANNELS and reg < 0x20:
                self.dma[ch][reg // 4] = val
                if reg == 0x04 and (val & 1):
                    self.dma_run(ch)
                return
        if addr == SYSTEM_SET_SVCC:
            self.regs[addr] = val & ~ONOFF_PRES
            return
        if addr == WAKE_PD_SVCC:                 # pending bits: write 1 to clear
            self.wake_pd &= ~val
            self.regs[addr] = val & ~0x1FFFFF
            return
        if addr in (PMUADC_CTL, PMUADC_INTMASK, PMUADC_PD):
            if addr != PMUADC_PD:
                self.regs[addr] = val
            # a conversion is always ready: interrupt while any enabled
            # channel is unmasked (the ISR masks them once it has its samples)
            ctl, mask = self.regs.get(PMUADC_CTL, 0), self.regs.get(PMUADC_INTMASK, 0)
            if ctl & (1 << 23) and ctl & mask & 0xFFF:
                self.irq_pending[IRQ_LRADC] = True
            return
        self.regs[addr] = val
        self.overrides.pop(addr, None)

    # -- GPIO and input ------------------------------------------------------
    def gpio_irq_pins(self):
        """Pins with their interrupt enabled: {pin: trigger} (0 rising, 1 falling, 2 both, 3 high, 4 low)."""
        out = {}
        for pin in range(96):
            ctl = self.regs.get(GPIO_BASE + 4 * pin, 0)
            if ctl & (1 << 20):
                out[pin] = (ctl >> 21) & 7
        return out

    def gpio_set(self, pin, level):
        """Drive an input pin; raises the GPIO interrupt the pin is set up for."""
        old = self.gpio_level.get(pin, 1)
        self.gpio_level[pin] = level
        ctl = self.regs.get(GPIO_BASE + 4 * pin, 0)
        if not ctl & (1 << 20):
            return
        trig = (ctl >> 21) & 7
        fire = ((trig == 0 and not old and level) or (trig == 1 and old and not level) or
                (trig == 2 and old != level) or (trig == 3 and level) or (trig == 4 and not level))
        if fire:
            self.gpio_pd[pin // 32] |= 1 << (pin % 32)
            self.irq_pending[IRQ_GPIO] = True

    def te_pin(self):
        """The panel TE (tearing effect / vsync) line: --te-pin, else the only rising-edge interrupt pin."""
        if self.te_int_pin is not None:
            return self.te_int_pin
        # The panel driver arms TE long before any other rising-edge line
        # (sensors, charger), so lock onto the first one seen. The heart-rate
        # sensor's INT is rising-edge too: leave it out by name.
        rising = [p for p, t in self.gpio_irq_pins().items()
                  if t in (0, 3) and p not in (self.touch_pin(), sensors.VC9202.INT_PIN)]
        if len(rising) == 1:
            self.te_int_pin = rising[0]
        return self.te_int_pin

    def _te_tick(self):
        """Panel vsync: the AMOLED pulses TE high once per refresh (55 Hz on this panel)."""
        pin = self.te_pin()
        if pin is not None:
            self.te_count += 1
            self.gpio_set(pin, 0)
            self.gpio_set(pin, 1)
        self.at(self.vtime() + 1.0 / TE_HZ, self._te_tick)

    def _btc_tick(self):
        self.btc.tick()
        self.at(self.vtime() + 0.001, self._btc_tick)

    def touch_pin(self):
        """The touch INT pin: given with --touch-pin, else the only falling-edge interrupt pin."""
        if getattr(self, "touch_int_pin", None) is not None:
            return self.touch_int_pin
        falling = [p for p, t in self.gpio_irq_pins().items() if t in (1, 2) and p != MT3511.PIN]
        return falling[0] if len(falling) == 1 else None

    def touch_report(self, event, x, y):
        self.touch.report(event, x, y, fingers=0 if event == CST820.EV_UP else 1)
        pin = self.touch_pin()
        if pin is None:
            self.events.append((self.vtime(), "touch: no touch interrupt pin found (pins: %s)" % self.gpio_irq_pins()))
            return
        self.gpio_set(pin, 1)
        self.gpio_set(pin, 0)          # INT pulses low for each report
        self.at(self.vtime() + 0.001, lambda: self.gpio_level.__setitem__(pin, 1))

    def press(self, t, x, y, hold, report_ms=20):
        """Finger down at (x, y) at virtual time t for hold seconds, reporting every report_ms."""
        def down():
            self.events.append((self.vtime(), "touch down (%d,%d) for %.2fs" % (x, y, hold)))
            self.touch_report(CST820.EV_DOWN, x, y)
        self.at(t, down)
        k = 1
        while k * report_ms / 1000 < hold:
            self.at(t + k * report_ms / 1000, lambda: self.touch_report(CST820.EV_CONTACT, x, y))
            k += 1

        def up():
            self.events.append((self.vtime(), "touch up (%d,%d)" % (x, y)))
            self.touch_report(CST820.EV_UP, x, y)
        self.at(t + hold, up)

    def swipe(self, t, x0, y0, x1, y1, duration=0.3, report_ms=20):
        """Finger down at (x0, y0) at virtual time t, dragged in a straight line to (x1, y1)."""
        steps = max(1, int(duration * 1000 / report_ms))
        pts = [(round(x0 + (x1 - x0) * k / steps), round(y0 + (y1 - y0) * k / steps)) for k in range(steps + 1)]

        def down():
            self.events.append((self.vtime(), "swipe (%d,%d) -> (%d,%d) in %.2fs" % (x0, y0, x1, y1, duration)))
            self.touch_report(CST820.EV_DOWN, x0, y0)
        self.at(t, down)
        for k, (x, y) in enumerate(pts[1:], 1):
            self.at(t + k * report_ms / 1000, lambda x=x, y=y: self.touch_report(CST820.EV_CONTACT, x, y))
        self.at(t + duration + report_ms / 1000, lambda: self.touch_report(CST820.EV_UP, x1, y1))

    def button(self, t, hold=0.1):
        """Press the side button (the crown) at virtual time t for hold seconds."""
        def down():
            self.events.append((self.vtime(), "button down for %.2fs" % hold))
            self.onoff_down = True
            mask = self.regs.get(PMU_INTMASK, 0)
            if mask & WAKE_ONOFF_S:
                self.wake_pd |= WAKE_ONOFF_S
                self.irq_pending[IRQ_PMU] = True
            elif mask & WAKE_ONOFF_L:
                self.at(self.vtime() + ONOFF_LONG_S, long)

        def long():
            if self.onoff_down:
                self.wake_pd |= WAKE_ONOFF_L
                self.irq_pending[IRQ_PMU] = True

        def up():
            self.events.append((self.vtime(), "button up"))
            self.onoff_down = False
        self.at(t, down)
        self.at(t + hold, up)

    def scroll(self, t, steps, counts=MT3511_STEP, gap=0.3):
        """Turn the crown at virtual time t by steps notches (sign gives the direction)."""
        sign = 1 if steps > 0 else -1
        for k in range(abs(steps)):
            def turn(k=k):
                if k == 0:
                    self.events.append((self.vtime(), "crown %+d steps" % steps))
                self.crown.move(sign * counts)
            self.at(t + k * gap, turn)

    def vtime(self):
        return self.instr / INSTR_PER_TIMER_TICK / CPU_HZ

    def at(self, t, fn):
        self.sched_seq += 1
        heapq.heappush(self.schedule, (int(t * CPU_HZ * INSTR_PER_TIMER_TICK), self.sched_seq, fn))

    def run_scheduled(self):
        while self.schedule and self.schedule[0][0] <= self.instr:
            heapq.heappop(self.schedule)[2]()

    def dma_run(self, ch):
        ctl, _, saddr, _, daddr, _, bc, _ = self.dma[ch]
        if bc and 0 < bc < (1 << 20):
            dbase = daddr & ~0xFFF
            if dbase in UART_BASES and daddr - dbase == 0x08:
                try:
                    data = bytes(self.uc.mem_read(saddr, bc))
                    self.uart_out(UART_BASES[dbase], data)
                except UcError:
                    pass
            elif (daddr >> 28) in (0x1, 0x2, 0x3) and (saddr >> 28) in (0x1, 0x2, 0x3) and not (ctl & (1 << 15)):
                try:
                    self.uc.mem_write(daddr, bytes(self.uc.mem_read(saddr, bc)))
                except UcError:
                    pass
        self.dma_ip |= (1 << ch) | (1 << (ch + 16))
        if self.dma_ie & ((1 << ch) | (1 << (ch + 16))):
            self.irq_pending[IRQ_DMA0 + ch] = True

    def _p_read_btc(self, uc, off, size, _):
        addr = BTC_BASE + off
        return self._poll_guard(addr, self.regs.get(addr, 0))

    def _p_write_btc(self, uc, off, size, val, _):
        self.regs[BTC_BASE + off] = val
        self.overrides.pop(BTC_BASE + off, None)

    def uart_out(self, name, data):
        self.console[name] += data
        if name == "UART0":
            for b in data:
                if b == 0x0A:
                    line = self.console_line.decode("utf-8", "replace").rstrip("\r")
                    if self.echo_console:
                        print("[uart0] " + line, flush=True)
                    self.console_line = bytearray()
                else:
                    self.console_line.append(b)

    # -- System Control Space: NVIC + SCB -----------------------------------
    def _scs_read(self, uc, off, size, _):
        addr = SCS_BASE + off
        if 0xE000E100 <= addr < 0xE000E180:       # ISER
            i = (addr - 0xE000E100) // 4
            return sum(1 << b for b in range(32) if i * 32 + b < NUM_IRQS and self.irq_enabled[i * 32 + b])
        if 0xE000E180 <= addr < 0xE000E200:       # ICER
            i = (addr - 0xE000E180) // 4
            return sum(1 << b for b in range(32) if i * 32 + b < NUM_IRQS and self.irq_enabled[i * 32 + b])
        if 0xE000E200 <= addr < 0xE000E300:       # ISPR/ICPR
            i = ((addr - 0xE000E200) % 0x80) // 4
            return sum(1 << b for b in range(32) if i * 32 + b < NUM_IRQS and self.irq_pending[i * 32 + b])
        if 0xE000E400 <= addr < 0xE000E400 + NUM_IRQS:   # IPR (byte access)
            i = addr - 0xE000E400
            v = 0
            for k in range(size):
                if i + k < NUM_IRQS:
                    v |= self.irq_prio[i + k] << (8 * k)
            return v
        if addr == 0xE000ED00:
            return 0x410FD213                     # CPUID Cortex-M33 r0p3
        if addr == 0xE000ED04:                    # ICSR
            v = self.active[-1] if self.active else 0
            if self.pendsv_pending:
                v |= 1 << 28
            return v
        if addr == 0xE000ED08:
            return self.vtor
        if addr == 0xE000ED14:
            return self.ccr
        if 0xE000ED18 <= addr < 0xE000ED24:       # SHPR1-3
            i = 4 + (addr - 0xE000ED18)
            v = 0
            for k in range(size):
                v |= self.shpr[(i + k) % 16] << (8 * k)
            return v
        if addr == 0xE000ED90:                    # MPU_TYPE: 8 regions (not enforced)
            return 8 << 8
        if addr == 0xE000E004:                    # ICTR
            return (NUM_IRQS // 32) - 1
        return self.regs.get(addr, 0)

    def _scs_write(self, uc, off, size, val, _):
        addr = SCS_BASE + off
        if 0xE000E100 <= addr < 0xE000E180:
            i = (addr - 0xE000E100) // 4
            for b in range(32):
                if val >> b & 1 and i * 32 + b < NUM_IRQS:
                    self.irq_enabled[i * 32 + b] = True
            return
        if 0xE000E180 <= addr < 0xE000E200:
            i = (addr - 0xE000E180) // 4
            for b in range(32):
                if val >> b & 1 and i * 32 + b < NUM_IRQS:
                    self.irq_enabled[i * 32 + b] = False
            return
        if 0xE000E200 <= addr < 0xE000E280:
            i = (addr - 0xE000E200) // 4
            changed = False
            for b in range(32):
                if val >> b & 1 and i * 32 + b < NUM_IRQS and not self.irq_pending[i * 32 + b]:
                    self.irq_pending[i * 32 + b] = True
                    changed = True
            if changed:
                self.early_stop = True
                uc.emu_stop()
            return
        if 0xE000E280 <= addr < 0xE000E300:
            i = (addr - 0xE000E280) // 4
            for b in range(32):
                if val >> b & 1 and i * 32 + b < NUM_IRQS:
                    self.irq_pending[i * 32 + b] = False
            return
        if 0xE000E400 <= addr < 0xE000E400 + NUM_IRQS:
            i = addr - 0xE000E400
            for k in range(size):
                if i + k < NUM_IRQS:
                    self.irq_prio[i + k] = (val >> (8 * k)) & 0xFF
            return
        if addr == 0xE000ED04:
            if val & (1 << 28) and not self.pendsv_pending:
                # Unicorn re-executes an MMIO store after emu_stop, so only
                # stop when the state changes (the repeat is then a no-op).
                self.pendsv_pending = True
                self.early_stop = True
                uc.emu_stop()
            if val & (1 << 27):
                self.pendsv_pending = False
            return
        if addr == 0xE000ED08:
            self.vtor = val
            return
        if addr == 0xE000ED0C and (val >> 16) == 0x05FA and (val & 4):
            self.stop("firmware requested a system reset (AIRCR.SYSRESETREQ) at %s" % self.pc_name())
            return
        if addr == 0xE000ED14:
            self.ccr = val
            return
        if 0xE000ED18 <= addr < 0xE000ED24:
            i = 4 + (addr - 0xE000ED18)
            for k in range(size):
                self.shpr[(i + k) % 16] = (val >> (8 * k)) & 0xFF
            return
        self.regs[addr] = val

    # -- exceptions -----------------------------------------------------------
    def exc_prio(self, exc):
        if exc == EXC_HARDFAULT:
            return -1
        if exc == EXC_NMI:
            return -2
        if exc < 16:
            return self.shpr[exc]
        return self.irq_prio[exc - 16]

    def current_prio(self):
        p = 256
        if self.active:
            p = min(self.exc_prio(e) for e in self.active)
        basepri = self.r(UC_ARM_REG_BASEPRI) & 0xFF
        if basepri:
            p = min(p, basepri)
        if self.r(UC_ARM_REG_PRIMASK) & 1:
            p = min(p, 0)
        return p

    def pick_pending(self):
        best = None
        cur = self.current_prio()
        cands = []
        if self.pendsv_pending:
            cands.append(EXC_PENDSV)
        for i in range(NUM_IRQS):
            if self.irq_pending[i] and self.irq_enabled[i]:
                cands.append(16 + i)
        for e in cands:
            p = self.exc_prio(e)
            if p < cur and (best is None or p < self.exc_prio(best)):
                best = e
        return best

    def any_pending(self):
        if self.pendsv_pending:
            return True
        return any(p and e for p, e in zip(self.irq_pending, self.irq_enabled))

    def take_exception(self, exc, ret_pc):
        uc = self.uc
        self.exc_counts[exc] += 1
        control = self.r(UC_ARM_REG_CONTROL)
        handler = bool(self.active)
        use_psp = (not handler) and bool(control & 2)
        sp = self.r(UC_ARM_REG_PSP if use_psp else UC_ARM_REG_MSP)
        xpsr = self.r(UC_ARM_REG_XPSR)
        # CONTROL.FPCA: the interrupted code has live FPU state. Push the
        # extended frame (s0-s15, FPSCR) and say so in EXC_RETURN bit 4, which
        # is what tells Zephyr's PendSV to save s16-s31 on a context switch.
        fpca = bool(control & 4)
        size = 0x68 if fpca else 0x20
        align = sp & 4
        sp = (sp - size) & ~7
        if align:
            xpsr |= 1 << 9
        frame = [self.r(UC_ARM_REG_R0), self.r(UC_ARM_REG_R1), self.r(UC_ARM_REG_R2),
                 self.r(UC_ARM_REG_R3), self.r(UC_ARM_REG_R12), self.r(UC_ARM_REG_LR),
                 ret_pc & ~1, (xpsr | (1 << 24)) & ~0x1FF | (self.active[-1] if self.active else 0)]
        if fpca:
            frame += [self.r(UC_ARM_REG_S0 + i) for i in range(16)] + [self.r(UC_ARM_REG_FPSCR), 0]
        uc.mem_write(sp, struct.pack("<%dI" % len(frame), *frame))
        if use_psp:
            self.w(UC_ARM_REG_PSP, sp)
        else:
            self.w(UC_ARM_REG_MSP, sp)
        if handler:
            exc_ret = 0xFFFFFFF1
        elif use_psp:
            exc_ret = 0xFFFFFFFD
        else:
            exc_ret = 0xFFFFFFF9
        if fpca:
            exc_ret &= ~0x10
        self.active.append(exc)
        if exc == EXC_PENDSV:
            self.pendsv_pending = False
        elif exc >= 16:
            self.irq_pending[exc - 16] = False
        # Enter handler mode on MSP. Clear SPSEL while still in thread mode so
        # QEMU swaps its banked stack pointers, then set IPSR. The handler
        # starts with no FPU context of its own (FPCA clear).
        if use_psp or fpca:
            self.w(UC_ARM_REG_CONTROL, control & ~(2 if use_psp else 0) & ~4)
        # handler starts with clean flags and no IT state
        self.w(UC_ARM_REG_XPSR, (1 << 24) | exc)
        self.w(UC_ARM_REG_LR, exc_ret)
        vec = self.rd32(self.vtor + exc * 4)
        if vec == 0 or not (vec & 1):
            self.stop("exception %d has no valid vector (0x%08x)" % (exc, vec))
            return
        self.w(UC_ARM_REG_PC, vec)

    def exception_return(self, exc_ret):
        if not self.active:
            self.stop("exception return 0x%08x outside of a handler at %s" % (exc_ret, self.pc_name()))
            return
        self.active.pop()
        to_thread = bool(exc_ret & 8)
        use_psp = to_thread and bool(exc_ret & 4)
        sp = self.r(UC_ARM_REG_PSP if use_psp else UC_ARM_REG_MSP)
        r0, r1, r2, r3, r12, lr, pc, xpsr = struct.unpack("<8I", self.uc.mem_read(sp, 32))
        extended = not exc_ret & 0x10
        if extended:
            fp = struct.unpack("<17I", self.uc.mem_read(sp + 32, 68))
            for i in range(16):
                self.w(UC_ARM_REG_S0 + i, fp[i])
            self.w(UC_ARM_REG_FPSCR, fp[16])
        sp += 0x68 if extended else 0x20
        if xpsr & (1 << 9):
            sp += 4
        if use_psp:
            self.w(UC_ARM_REG_PSP, sp)
        else:
            self.w(UC_ARM_REG_MSP, sp)
        # Back to thread mode first (QEMU now sees SPSEL=0, SP=MSP), then
        # select PSP through CONTROL so the banked SPs swap.
        # restore flags, GE and IT/ICI state of the interrupted code
        self.w(UC_ARM_REG_XPSR, (xpsr & ~0x3FF & ~(1 << 9)) | (1 << 24) | (0 if to_thread else (xpsr & 0x1FF)))
        # CONTROL.FPCA = NOT EXC_RETURN[4]
        ctl = self.r(UC_ARM_REG_CONTROL) & ~4 | (4 if extended else 0)
        self.w(UC_ARM_REG_CONTROL, ctl | 2 if use_psp else ctl)
        for reg, v in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
                           UC_ARM_REG_R12, UC_ARM_REG_LR), (r0, r1, r2, r3, r12, lr)):
            self.w(reg, v)
        self.w(UC_ARM_REG_PC, pc | 1)

    def _on_intr(self, uc, intno, _):
        pc = self.r(UC_ARM_REG_PC)
        if intno == 2:                           # SVC
            self.take_exception(EXC_SVC, pc)
            return
        if intno == 8:                           # exception return
            self.exception_return(pc | 1)
            # Tail-chain: anything pending that the return unmasked (e.g. the
            # PendSV that arch_swap() requested) must run before thread code.
            if self.stop_reason is None:
                exc = self.pick_pending()
                if exc is not None:
                    self.take_exception(exc, self.r(UC_ARM_REG_PC))
            return
        if intno == 7:                           # BKPT
            self.stop("BKPT at %s" % self.pc_name(pc))
            return
        if intno in (0x10001,):                  # WFI/WFE halt
            self.idle(pc)
            return
        names = {1: "undefined instruction", 3: "prefetch abort / bad fetch", 4: "data abort",
                 17: "coprocessor access", 18: "invalid state", 19: "stack overflow (stack limit)",
                 22: "unaligned access"}
        self.stop("CPU exception %d (%s) at %s" % (intno, names.get(intno, "?"), self.pc_name(pc)))

    def idle(self, pc):
        """WFI: jump virtual time forward to the next timer compare."""
        self.wfi_skips += 1
        if not self.any_pending():
            waits = [w for w in (t.cycles_to_event() for t in self.timers) if w is not None]
            if self.schedule:
                waits.append(max(0, (self.schedule[0][0] - self.instr) // INSTR_PER_TIMER_TICK))
            self.instr += (min(waits) + 1) * INSTR_PER_TIMER_TICK if waits else CPU_HZ // 100
            self.run_scheduled()
            self.update_timers()
        self.w(UC_ARM_REG_PC, pc + 2)
        self.early_stop = True
        self.uc.emu_stop()

    def _on_unmapped(self, uc, access, addr, size, val, _):
        pc = self.r(UC_ARM_REG_PC)
        kind = {UC_HOOK_MEM_READ_UNMAPPED: "read", UC_HOOK_MEM_WRITE_UNMAPPED: "write",
                UC_HOOK_MEM_FETCH_UNMAPPED: "fetch"}.get(access, "access")
        # Map unknown device windows lazily as register files so boot can go on;
        # record them for the report.
        if kind != "fetch" and (0x40000000 <= addr < 0x60000000 or 0xE0000000 <= addr < 0xE0100000
                                or 0x01000000 <= addr < 0x02000000 or 0x30000000 <= addr < 0x38000000):
            page = addr & ~0xFFFF
            self.unmapped.append((kind, addr, self.pc_name(pc)))
            uc.mmio_map(page, 0x10000,
                        lambda u, o, s, d, b=page: self._poll_guard(b + o, self.regs.get(b + o, 0)), None,
                        lambda u, o, s, v, d, b=page: self.regs.__setitem__(b + o, v), None)
            return True
        self.fault = "unmapped %s of 0x%08x (size %d) at %s" % (kind, addr, size, self.pc_name(pc))
        return False

    def stop(self, reason):
        if self.stop_reason is None:
            self.stop_reason = reason
        self.early_stop = True
        self.uc.emu_stop()

    # -- timer interrupts -------------------------------------------------------
    def update_timers(self):
        for t in self.timers:
            t.update()

    # -- main loop --------------------------------------------------------------------
    def run(self, max_instr, wall_seconds, chunk=20000):
        uc = self.uc
        if getattr(self, "started", False):
            pc = self.r(UC_ARM_REG_PC)          # resume where the last run() stopped
        else:
            self.started = True
            sp, reset = struct.unpack("<II", bytes(uc.mem_read(self.vtor, 8)))
            self.w(UC_ARM_REG_MSP, sp)
            self.w(UC_ARM_REG_SP, sp)
            pc = reset
        t0 = time.time()
        last_pcs = collections.deque(maxlen=8)
        stuck = 0
        while self.instr < max_instr and time.time() - t0 < wall_seconds:
            start = pc | 1
            self.early_stop = False
            try:
                uc.emu_start(start, 0xFFFFFFFF, count=chunk)
            except UcError as e:
                if self.stop_reason is None:
                    self.stop_reason = self.fault or ("CPU error %s at %s" % (e, self.pc_name()))
            # Unicorn does not report how many instructions ran; a chunk cut
            # short by emu_stop() is counted as a small fixed amount.
            self.instr += EARLY_STOP_INSTR if self.early_stop else chunk
            self.chunks += 1
            if self.stop_reason:
                break
            pc = self.r(UC_ARM_REG_PC)
            if self.reboot is not None:
                break
            last_pcs.append(pc)
            self.run_scheduled()
            self.update_timers()
            exc = self.pick_pending()
            if exc is None and self.any_pending():
                # Something is pending but masked (BASEPRI/PRIMASK or a higher
                # priority handler). Unicorn cannot tell us when firmware
                # unmasks, so single-step a little while to take it promptly;
                # e.g. arch_swap() pends PendSV and unmasks 2 instructions later.
                for _ in range(STEP_WINDOW):
                    try:
                        uc.emu_start(pc | 1, 0xFFFFFFFF, count=1)
                    except UcError as e:
                        if self.stop_reason is None:
                            self.stop_reason = self.fault or ("CPU error %s at %s" % (e, self.pc_name()))
                        break
                    self.instr += 1
                    pc = self.r(UC_ARM_REG_PC)
                    if self.stop_reason:
                        break
                    exc = self.pick_pending()
                    if exc is not None:
                        break
                if self.stop_reason:
                    break
            if exc is not None:
                self.take_exception(exc, pc)
                if self.stop_reason:
                    break
                pc = self.r(UC_ARM_REG_PC)
        self.elapsed = time.time() - t0
        self.last_pc = self.r(UC_ARM_REG_PC)
        return self.stop_reason is None

    def report(self, ok):
        print()
        print("=" * 72)
        print("result      : %s" % ("OK - no fault within budget" if ok else "STOPPED - " + self.stop_reason))
        print("instructions: ~%d (%.1f s wall, %.1f M instr/s)" % (
            self.instr, self.elapsed, self.instr / max(self.elapsed, 1e-6) / 1e6))
        print("virtual time: %.3f s at %d MHz timer clock" % (self.instr / INSTR_PER_TIMER_TICK / CPU_HZ, CPU_HZ // 1_000_000))
        print("idle (WFI)  : %d times" % self.wfi_skips)
        print("last pc     : %s (lr %s)" % (self.pc_name(self.last_pc), self.pc_name(self.r(UC_ARM_REG_LR))))
        if self.active:
            print("in handler  : %s" % self.active)
        excs = {k: v for k, v in self.exc_counts.items() if not str(k).startswith(("rom:", "hle:"))}
        if excs:
            print("exceptions  : %s" % ", ".join("%s x%d" % (k, v) for k, v in sorted(excs.items(), key=str)))
        rom = {k[4:]: v for k, v in self.exc_counts.items() if str(k).startswith("rom:")}
        if rom:
            print("ROM calls   : %s" % ", ".join("%s x%d" % kv for kv in sorted(rom.items())))
        hle = {k[4:]: v for k, v in self.exc_counts.items() if str(k).startswith("hle:")}
        if hle:
            print("stand-ins   : %s" % ", ".join("%s x%d" % kv for kv in sorted(hle.items())))
        nand = self.layout.nand
        if nand.reads or nand.writes or nand.erases:
            print("SPI-NAND    : %d bytes read, %d written, %d erased" % (nand.reads, nand.writes, nand.erases))
        print("uart0 bytes : %d" % len(self.console["UART0"]))
        for b, c in sorted(self.i2c.items()):
            if c.xfers:
                print("I2C 0x%08x: %s" % (b, ", ".join("addr %s x%d%s" % (a, n, "" if int(a, 16) in c.devices else " (NACK)")
                                                       for a, n in sorted(c.xfers.items()))))
        if self.touch.log:
            print("touch regs  : %s" % ", ".join("%s x%d" % kv for kv in sorted(self.touch.log.items())))
        pins = self.gpio_irq_pins()
        if pins:
            names = ["rising", "falling", "both", "high", "low", "?", "?", "?"]
            print("GPIO irqs   : %s (touch INT: %s, panel TE: %s, %d pulses)" % (
                ", ".join("pin %d %s" % (p, names[t]) for p, t in sorted(pins.items())),
                self.touch_pin(), self.te_pin(), self.te_count))
        if self.gpu_kicks:
            print("GPU         : %d command buffers; %s" % (self.gpu_kicks, self.gpu.summary()))
        if self.sdma.ops:
            print("2D DMA      : %s" % ", ".join("%s x%d" % kv for kv in sorted(self.sdma.ops.items())))
        if self.jpeg.ops:
            print("JPEG        : %s" % ", ".join("%s x%d" % kv for kv in sorted(self.jpeg.ops.items())))
        if self.de.ops:
            print("display eng.: %s; layers %s" % (", ".join("%s x%d" % kv for kv in sorted(self.de.ops.items())),
                                                  ", ".join("%s x%d" % kv for kv in self.de.formats.most_common())))
        if self.btc.cmds or self.btc.ready:
            print("Bluetooth   : controller %s, %d HCI commands answered%s%s" % (
                "ready" if self.btc.ready else "not started", sum(self.btc.cmds.values()),
                ", advertising as %r" % self.btc.adv_name() if self.btc.adv_enabled else "",
                ", unknown %s" % ", ".join("%04x" % o for o in sorted(self.btc.unknown)) if self.btc.unknown else ""))
        if self.lcd.frames or self.lcd.cmds:
            print("LCD         : %d frame transfers (%d px), %d panel commands" % (
                self.lcd.frames, self.lcd.pixels, sum(self.lcd.cmds.values())))
        for t, what in self.events:
            print("input %7.3fs: %s" % (t, what))
        if self.released_polls:
            print("released polling loops (hardware the emulator does not model):")
            for (pc, addr), (name, a, v, alt) in list(self.released_polls.items())[:20]:
                print("   %-40s reg 0x%08x stuck at 0x%x" % (name, a, v))
        if self.unmapped:
            print("lazily mapped device windows:")
            seen = set()
            for kind, addr, where in self.unmapped:
                if addr & ~0xFFFF in seen:
                    continue
                seen.add(addr & ~0xFFFF)
                print("   %s 0x%08x at %s" % (kind, addr, where))
        print("=" * 72)


def write_png(path, width, height, rgb):
    """Write 8-bit RGB pixels (bytes, row-major) as a PNG; stdlib only."""
    raw = b"".join(b"\0" + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def to_rgb(data, bpp, rb_swap=False):
    """Convert little-endian pixels (RGB565, RGB888 or ARGB8888) to RGB bytes."""
    if bpp == 2:
        if np is not None:
            v = np.frombuffer(data, "<u2").astype(np.uint32)
            r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
            out = np.stack(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)), axis=-1).astype(np.uint8)
        else:
            out = bytearray()
            for (v,) in struct.iter_unpack("<H", data):
                r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
                out += bytes(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)))
            return bytes(out) if not rb_swap else swap_rb(bytes(out))
    elif bpp == 3:
        out = np.frombuffer(data, np.uint8).reshape(-1, 3)[:, ::-1] if np is not None else None
    else:
        out = np.frombuffer(data, np.uint8).reshape(-1, 4)[:, 2::-1] if np is not None else None
    if out is None:
        return bytes(len(data) // bpp * 3)
    if rb_swap:
        out = out[:, ::-1]
    return np.ascontiguousarray(out).tobytes()


def swap_rb(rgb):
    b = bytearray(rgb)
    b[0::3], b[2::3] = b[2::3], b[0::3]
    return bytes(b)


class PWM:
    """Actions PWM controller (pwm_acts.c). Channel n's registers sit at
    PWM_BASE + 0x100n: CTRL, C, Q, H, L, DUTYMAX, DUTY. CTRL bits 0-1 are the
    mode (0 fixed, 1 breath, 2 program), bit 2 active-high, bit 3 enable,
    bit 4 start. Nothing is generated: the model records when each channel
    starts and stops, which is all a test can see of the vibration motor.
    """
    EN_START = 0x18

    def __init__(self, m):
        self.m = m
        self.running = {}           # channel -> (start time, duty 0..1, mode)
        self.events = []            # (time, channel, "on"|"off", duty 0..1, mode)

    def write(self, off, val):
        chan, reg = divmod(off, 0x100)
        if reg != 0:
            return
        now = self.m.vtime()
        on = val & self.EN_START == self.EN_START
        if on:
            base = PWM_BASE + chan * 0x100
            dmax = self.m.regs.get(base + 0x14, 0) & 0xFFFF
            duty = (self.m.regs.get(base + 0x18, 0) & 0xFFFF) / dmax if dmax else 0.0
            if not val & 4:                          # active low: the line is high for the rest
                duty = 1.0 - duty
            mode = val & 3
            if chan not in self.running:
                self.events.append((now, chan, "on", duty, mode))
            self.running[chan] = (now, duty, mode)
        elif chan in self.running and not val & 0x8:
            _, duty, mode = self.running.pop(chan)
            # pin_set() writes CTRL = 0 and then CTRL |= EN | START in one call:
            # a restart, not an off and an on. Record the off when it lasts.
            self.events.append((now, chan, "off", duty, mode))

    def pulses(self, chan=None, since=0.0):
        """Return (channel, start, end or None if still on, duty) for each run,
        merging an off/on pair at the same instant (a restart) into one run."""
        runs, open_ = [], {}
        for t, c, what, duty, _ in self.events:
            if chan is not None and c != chan:
                continue
            if what == "on":
                if c in open_ and open_[c][2] is not None and t - open_[c][2] < 1e-4:
                    open_[c][2] = None                # restart: keep the run going
                    continue
                open_[c] = [c, t, None, duty]
                runs.append(open_[c])
            elif c in open_:
                open_[c][2] = t
        return [tuple(r) for r in runs if r[2] is None or r[2] >= since]


class SDMA:
    """The SDMA block (dma2d_lite.c, lcdc_leopard.c). Channel 0 streams frames
    to the LCD controller and finishes when the LCDC transfer does; channels
    1-4 are memory-to-memory copies and color fills (2D "stride mode" when
    CTL bit 24 is set) that complete at once and raise their interrupt.
    CTL bits 0-5 and 8-13 name the source and destination (0 = memory, else
    a peripheral such as the JPEG decoder, vdma_acts.c); transfers with a
    peripheral end only complete."""

    def __init__(self, m):
        self.m = m
        self.ip = self.ie = 0
        self.chan = [[0] * 8 for _ in range(5)]     # CTL START SADDR - DADDR - BC RC
        self.line = [[0] * 8 for _ in range(5)]     # LENGTH COUNT SSTRIDE DSTRIDE REMAIN ...
        self.fill = [0, 0, 0]
        self.misc = {}                              # COUPLE_CONFIG (0xA0), COUPLE_BUF_ADDR, ... 
        self.ops = collections.Counter()

    def read(self, reg):
        if reg == 0:
            return self.ip
        if reg == 4:
            return self.ie
        if 0x70 <= reg < 0x100:
            return self.misc.get(reg, 0)
        if 0x100 <= reg < 0x600 and reg % 0x100 < 0x20:
            return self.chan[reg // 0x100 - 1][reg % 0x100 // 4]
        if 0xC00 <= reg < 0xCA0:
            return self.line[(reg - 0xC00) // 0x20][(reg - 0xC00) % 0x20 // 4]
        if 0xD00 <= reg < 0xD0C:
            return self.fill[(reg - 0xD00) // 4]
        return 0

    def write(self, reg, val):
        if reg == 0:
            self.ip &= ~val
        elif reg == 4:
            self.ie = val
        elif 0x100 <= reg < 0x600 and reg % 0x100 < 0x20:
            n, r = reg // 0x100 - 1, reg % 0x100 // 4
            self.chan[n][r] = val
            if r == 1 and val & 1 and n > 0:
                self.run(n)
        elif 0xC00 <= reg < 0xCA0:
            self.line[(reg - 0xC00) // 0x20][(reg - 0xC00) % 0x20 // 4] = val
        elif 0xD00 <= reg < 0xD0C:
            self.fill[(reg - 0xD00) // 4] = val
        elif 0x70 <= reg < 0x100:
            self.misc[reg] = val

    def rows(self, n):
        """(src, dst, length) per line of channel n's transfer."""
        ctl, _, saddr, _, daddr, _, bc, _ = self.chan[n]
        length, count, sstride, dstride = self.line[n][:4]
        if ctl & (1 << 24):
            sstep = -sstride if ctl & (1 << 6) else sstride
            return [(saddr + i * sstep, daddr + i * dstride, length) for i in range(count)]
        return [(saddr, daddr, bc)]

    def run(self, n):
        ctl = self.chan[n][0]
        uc = self.m.uc
        src_dev, dst_dev = ctl & 0x3F & ~2, ctl >> 8 & 0x3F     # DMA_CTL_SRC/DST_TYPE, 0 = memory
        if src_dev or dst_dev:
            # A peripheral FIFO end (the JPEG decoder's input and output, for
            # one): nothing to copy, and the address registers are not memory.
            self.ops["device %d->%d" % (src_dev, dst_dev)] += 1
            self.done(n)
            return
        try:
            if ctl & 2:
                pattern = struct.pack("<3I", *self.fill)
                for _, dst, length in self.rows(n):
                    uc.mem_write(dst, (pattern * (length // 12 + 1))[:length])
                self.ops["fill"] += 1
            else:
                for src, dst, length in self.rows(n):
                    uc.mem_write(dst, bytes(uc.mem_read(src, length)))
                self.ops["copy"] += 1
        except UcError:
            self.ops["fault"] += 1
        self.done(n)

    def done(self, n):
        self.chan[n][1] = 0
        self.chan[n][7] = 0
        self.ip |= 1 << n
        if self.ie & (1 << n):
            self.m.irq_pending[SDMA_IRQS[n]] = True


class JPEGDecoder:
    """The hardware JPEG decoder (jpeg_hw.c). The driver parses the headers
    itself, loads the tables, points an SDMA channel at the stream (CTL
    destination type set) and another at the output (source type set, bit 24,
    bits 20-23 output format: 0 RGB888, else RGB565), sets the crop window
    (WINDOW_START x|y<<16, WINDOW_SIZE w|h<<16) and writes ENABLE |= 5. Output
    to PSRAM goes through an SRAM bounce buffer and the "couple" channel
    (SDMA COUPLE_CONFIG/COUPLE_BUF_ADDR). Here the stream is decoded whole
    with Pillow, the window written to the final destination row by row, and
    INTERRUPT bit 1 (frame finished) raised with IRQ_JPEG. The stream the
    driver hands over starts after the headers, so the decoder looks back for
    the file's start-of-image marker and lets Pillow decode the whole file.""" 
    ENABLE, INTERRUPT, WINDOW_SIZE, WINDOW_START = 0x00, 0x04, 0x18, 0x20

    def __init__(self, m):
        self.m = m
        self.regs = {}
        self.ops = collections.Counter()

    def read(self, reg):
        return self.regs.get(reg, 0)

    def write(self, reg, val):
        old = self.regs.get(reg, 0)
        self.regs[reg] = val
        if reg == self.ENABLE and val & 1 and not old & 1:
            self.m.at(self.m.vtime() + 0.0005, self.decode)

    def decode(self):
        sd, uc = self.m.sdma, self.m.uc
        inp = [n for n in range(1, 5) if sd.chan[n][0] >> 8 & 0x3F]
        out = [n for n in range(1, 5) if sd.chan[n][0] & 0x3F and sd.chan[n][0] & (1 << 24)]
        status = 2
        try:
            if not inp or not out:
                raise ValueError("no SDMA channels set up")
            src, n = sd.chan[inp[0]][2], sd.chan[inp[0]][6]
            ctl = sd.chan[out[0]][0]
            dst, line = sd.chan[out[0]][4], sd.line[out[0]]
            couple = sd.misc.get(0xA0, 0)
            if couple:                                  # bounce buffer + couple channel
                buf = sd.misc.get(0xA4, 0)
                cpl = [k for k in range(1, 5) if k != out[0] and sd.chan[k][2] == buf]
                if cpl:
                    dst, line = sd.chan[cpl[0]][4], sd.line[cpl[0]]
            # The stream starts at the entropy-coded data (the driver parsed the
            # headers): find the file's start-of-image marker just before it.
            back = min(0x4000, src & 0xFFFFF)
            data = bytes(uc.mem_read(src - back, back + n))
            soi = data.rfind(b"\xff\xd8\xff", 0, back + 1)
            if soi < 0:
                raise ValueError("no JPEG header before the stream")
            from PIL import Image
            import io
            img = Image.open(io.BytesIO(data[soi:])).convert("RGB")
            ws, wz = self.regs.get(self.WINDOW_START, 0), self.regs.get(self.WINDOW_SIZE, 0)
            x, y, w, h = ws & 0xFFFF, ws >> 16, wz & 0xFFFF, wz >> 16
            w, h = w or img.width, h or img.height
            px = img.crop((x, y, x + w, y + h)).tobytes()
            fmt = ctl >> 20 & 0xF
            if fmt == 0:                                # RGB888, stored B, G, R
                rows = [bytes(b for i in range(w) for b in px[(r * w + i) * 3:(r * w + i) * 3 + 3][::-1])
                        for r in range(h)]
            else:                                       # RGB565 little-endian
                rows = []
                for r in range(h):
                    seg = px[r * w * 3:(r + 1) * w * 3]
                    rows.append(b"".join(struct.pack("<H", (seg[i] >> 3) << 11 | (seg[i + 1] >> 2) << 5 | seg[i + 2] >> 3)
                                         for i in range(0, len(seg), 3)))
            stride = line[3] or len(rows[0])
            for r, row in enumerate(rows):
                uc.mem_write(dst + r * stride, row)
            self.ops["%dx%d %s" % (w, h, "RGB888" if fmt == 0 else "RGB565")] += 1
        except Exception as e:                          # a modelling gap must not stop the firmware
            self.ops["failed: %s" % e] += 1
            status = 0x08                               # an error bit the driver reports
        self.regs[self.INTERRUPT] = status
        if self.regs.get(self.ENABLE, 0) & 4:
            self.m.irq_pending[IRQ_JPEG] = True


class LCDC:
    """The LCD controller on its QSPI port (lcdc_leopard.c) and the panel
    behind it. Panel commands arrive as QSPI_CMD + DATA; CASET/RASET (0x2A,
    0x2B) set the window the next pixels land in. Setting SPI_CTL.START sends
    a frame, from SDMA channel 0 or from the display engine; it lands in a
    466x466 framebuffer and LCD_FRAME_S later the transfer-complete
    interrupt fires (PENDING bit 3, IRQ 43 when SPI_CTL bit 30 enables it)."""

    def __init__(self, m):
        self.m = m
        self.regs = {}
        self.pending = 0
        self.busy = False
        self.win = [0, 0, LCD_W - 1, LCD_H - 1]
        self.fb = bytearray(LCD_W * LCD_H * 3)
        self.frames = self.pixels = 0
        self.cmds = collections.Counter()
        self.on_frame = []                  # callbacks(lcdc) after each frame lands
        self.last_frame_t = self.burst_t = 0.0
        # The CO5300 AMOLED panel's own state, as set by its commands
        self.sleeping, self.display_on, self.brightness = True, False, 255

    @property
    def lit(self):
        """Is the panel showing its picture (awake, display on, brightness above 0)?"""
        return not self.sleeping and self.display_on and self.brightness > 0

    def panel_reg(self, reg):
        """Panel register reads (lcdc_read_config): the driver's ESD check wants
        0x0A (power mode) 0x9C when awake and on, 0x0F not 0xC1, 0x66 and 0x0D 0."""
        if reg == 0x0A:
            return 0x88 | (0 if self.sleeping else 0x10) | (0x04 if self.display_on else 0)
        if reg == 0x0F:
            return 0xC0
        return 0

    def read(self, reg):
        if reg == 0x48:
            return self.pending
        if reg == 0x20 and self.regs.get(0x34, 0) >> 24 == 0x03:     # QSPI read command
            return self.panel_reg(self.regs[0x34] >> 8 & 0xFF)
        v = self.regs.get(reg, 0)
        if reg == 0x2C and not self.busy:
            v &= ~(1 << 31)
        return v

    def write(self, reg, val):
        if reg == 0x48:
            self.pending &= ~val
            return
        old = self.regs.get(reg, 0)
        self.regs[reg] = val
        if reg == 0x20:                         # DATA: the (last) parameter word of a panel command
            cmd = (self.regs.get(0x34, 0) >> 8) & 0xFF
            self.cmds[cmd] += 1
            if cmd in (0x10, 0x11):             # sleep in / out
                self.sleeping = cmd == 0x10
            elif cmd in (0x28, 0x29):           # display off / on
                self.display_on = cmd == 0x29
            elif cmd == 0x51:                   # brightness
                self.brightness = val & 0xFFFF
            if cmd in (0x2A, 0x2B):
                lo, hi = val >> 16 & 0xFFFF, val & 0xFFFF
                if cmd == 0x2A:
                    self.win[0], self.win[2] = lo, hi
                else:
                    self.win[1], self.win[3] = lo, hi
        elif reg == 0x2C and val & (1 << 31) and not (old & (1 << 31) and self.busy):
            self.start_frame(val)

    def start_frame(self, ctl):
        bpp = {0: 2, 1: 3, 2: 3, 3: 4, 4: 4}.get(ctl >> 24 & 7, 2)
        rb_swap = bool(ctl & (1 << 4))
        src = ctl >> 10 & 3                     # 1 display engine, 2 SDMA
        sd = self.m.sdma
        rows = None
        if src == 2 or sd.chan[0][1] & 1:
            size = self.regs.get(0x08, 0)
            w = (size & 0xFFFF) + 1
            try:
                rows = [bytes(self.m.uc.mem_read(s, n)) for s, _, n in sd.rows(0)]
            except UcError:
                rows = None
            bpp = max(1, (len(rows[0]) // w) if rows else bpp)
        elif src == 1:
            w, rows, bpp = self.m.de.render()
        if rows:
            self.blit(rows, w, bpp, rb_swap)
        self.busy = True
        self.m.at(self.m.vtime() + LCD_FRAME_S * (len(rows) * w / (LCD_W * LCD_H) if rows else 1), self.end_frame)

    def blit(self, rows, w, bpp, rb_swap):
        x0, y0 = self.win[0], self.win[1]
        w = min(w, LCD_W - x0)
        for i, row in enumerate(rows):
            y = y0 + i
            if not 0 <= y < LCD_H or w <= 0:
                break
            rgb = to_rgb(row[:w * bpp], bpp, rb_swap)
            self.fb[(y * LCD_W + x0) * 3:(y * LCD_W + x0 + w) * 3] = rgb
        self.frames += 1
        self.pixels += w * len(rows)

    def end_frame(self):
        self.busy = False
        sd = self.m.sdma
        if sd.chan[0][1] & 1:
            sd.done(0)
        ctl = self.regs.get(0x2C, 0)
        self.regs[0x2C] = ctl & ~(1 << 31)
        self.pending |= 1 << 3                  # LCD_STAT_SPI_FTC
        if ctl & (1 << 30):
            self.m.irq_pending[IRQ_LCD] = True
        self.m.de.frame_done()
        for cb in self.on_frame:
            cb(self)

    def visible(self):
        """What the panel shows: its memory when lit, else black."""
        return bytes(self.fb) if self.lit else bytes(len(self.fb))

    def save(self, path):
        write_png(path, LCD_W, LCD_H, self.visible())


class I2CDevice:
    """A register-file I2C slave: a write sets the register pointer and writes
    the following bytes; a read returns bytes from the pointer onwards."""

    def __init__(self, name, regs=None):
        self.name = name
        self.regs = bytearray(256)
        for k, v in (regs or {}).items():
            self.regs[k] = v
        self.ptr = 0
        self.log = collections.Counter()

    def write(self, data, start=True):
        if start and data:
            self.ptr, data = data[0], data[1:]
            self.log["w%02x" % self.ptr] += 1
        for b in data:
            self.on_write(self.ptr, b)
            self.ptr = (self.ptr + 1) & 0xFF

    def on_write(self, reg, val):
        self.regs[reg] = val

    def read(self, n):
        self.log["r%02x" % self.ptr] += 1
        out = bytes(self.regs[(self.ptr + i) & 0xFF] for i in range(n))
        self.ptr = (self.ptr + n) & 0xFF
        return out


class CST820(I2CDevice):
    """Hynitron CST820 capacitive touch controller (CST816 register map).

    0x01 gesture, 0x02 finger count, 0x03/0x04 event<<6|X, 0x05/0x06 Y,
    0xA7 chip id, 0xA8 project id, 0xA9 firmware version. It pulls its INT
    line low for each new report (falling edge on the watch's GPIO).
    """
    EV_DOWN, EV_UP, EV_CONTACT = 0, 1, 2

    def __init__(self):
        super().__init__("cst820", {0xA7: 0xB7, 0xA8: 0x01, 0xA9: 0x01})
        self.report(self.EV_UP, 0, 0, fingers=0)

    def report(self, event, x, y, fingers=1, gesture=0):
        r = self.regs
        r[0x01] = gesture
        r[0x02] = fingers
        r[0x03] = (event << 6) | ((x >> 8) & 0x0F)
        r[0x04] = x & 0xFF
        r[0x05] = (y >> 8) & 0x0F
        r[0x06] = y & 0xFF


class MT3511(I2CDevice):
    """The crown's rotation sensor: an "mt3511" optical motion sensor on I2C2 at
    0x75, with PixArt PAT9125-style registers as the stock driver reads them:
    0x02 motion status (bit 7), 0x03/0x04 delta X/Y low bytes, 0x12 their high
    nibbles (X << 4 | Y), all 12-bit two's complement. Reading 0x02 latches the
    motion gathered since the last read and clears it. The motion line (GPIO 58,
    GPIOB pin 26) is low while motion is waiting to be read: the driver takes a
    falling-edge interrupt, then polls every 20 ms. It turns X motion into
    scroll keys (codes 30/31) once a read moves more than 2 counts and the sum
    passes 19.
    """
    PIN = 58

    def __init__(self, m):
        super().__init__("mt3511", {0x00: 0x31, 0x01: 0x91})
        self.m = m
        self.dx = self.dy = 0

    def move(self, dx, dy=0):
        self.dx += dx
        self.dy += dy
        self.m.gpio_set(self.PIN, 0)

    def read(self, n):
        if self.ptr == 0x02:
            dx = max(-2048, min(2047, self.dx))
            dy = max(-2048, min(2047, self.dy))
            self.dx = self.dy = 0
            r = self.regs
            r[0x02] = 0x80 if dx or dy else 0
            r[0x03], r[0x04] = dx & 0xFF, dy & 0xFF
            r[0x12] = (dx >> 8 & 0xF) << 4 | (dy >> 8 & 0xF)
            self.m.gpio_set(self.PIN, 1)
        return super().read(n)


class I2CController:
    """Actions I2C controller in FIFO-command mode (i2c_acts.c).

    A transfer is staged in the TX FIFO (address byte, register bytes, data)
    and started by writing CMD with EXEC; the emulated bus completes it at
    once: the addressed device ACKs (or not), the RX FIFO is filled, and
    CECB/IRQP are set with an interrupt if IRQE is enabled.
    """
    CTL, CLKDIV, STAT, ADDR, TXDAT, RXDAT, CMD, FIFOCTL, FIFOSTAT, DATCNT, RCNT = range(0, 0x2C, 4)

    def __init__(self, m, base, irq):
        self.m, self.base, self.irq = m, base, irq
        self.devices = {}
        self.ctl = self.stat = self.cmd = self.datcnt = 0
        self.tx, self.rx = [], collections.deque()
        self.done = self.nack = False
        self.cur = None
        self.xfers = collections.Counter()

    def fifostat(self):
        v = 0
        if self.done:
            v |= 1                       # CECB: command executed
        if self.nack:
            v |= 2                       # RNB: no ACK
        if not self.rx:
            v |= 4                       # RFE
        if not self.tx:
            v |= 1 << 4                  # TFE
        return v | (min(len(self.rx), 15) << 8)

    def read(self, reg):
        if reg == self.STAT:
            return self.stat
        if reg == self.RXDAT:
            return self.rx.popleft() if self.rx else 0
        if reg == self.FIFOSTAT:
            return self.fifostat()
        if reg == self.FIFOCTL:
            return 0                     # FIFO resets complete at once
        if reg == self.CTL:
            return self.ctl
        if reg == self.CMD:
            return self.cmd & ~(1 << 15)
        if reg == self.DATCNT:
            return self.datcnt
        return self.m.regs.get(self.base + reg, 0)

    def write(self, reg, val):
        if reg == self.CTL:
            self.ctl = val
            gbcc = (val >> 2) & 3
            if gbcc == 1:
                self.stat |= 1 << 7      # TCB after a START
            elif gbcc == 2:
                self.stat |= 1 << 4      # STPD after a STOP
                self.cur = None
        elif reg == self.STAT:
            self.stat &= ~val
        elif reg == self.TXDAT:
            self.tx.append(val & 0xFF)
        elif reg == self.FIFOCTL:
            if val & 2:
                self.rx.clear()
            if val & 4:
                self.tx.clear()
            if val & 6:
                self.done = self.nack = False
        elif reg == self.DATCNT:
            self.datcnt = val
        elif reg == self.CMD:
            self.cmd = val
            if val & (1 << 15):
                self.execute(val)
        else:
            self.m.regs[self.base + reg] = val

    def execute(self, cmd):
        start, n_addr = cmd & 1, (cmd >> 1) & 7
        restart, stop = (cmd >> 4) & 1, (cmd >> 10) & 1
        tx, self.tx = self.tx, []
        self.nack = False
        if start and tx:
            addr, rd = tx[0] >> 1, tx[0] & 1
            dev = self.devices.get(addr)
            self.cur = dev
            self.xfers["0x%02x" % addr] += 1
            if dev is None:
                self.nack = True
            elif rd:
                self.rx.extend(dev.read(self.datcnt))
            elif restart and len(tx) > n_addr:
                dev.write(bytes(tx[1:n_addr]))
                self.rx.extend(dev.read(self.datcnt))
            else:
                dev.write(bytes(tx[1:]))
        elif self.cur is not None and tx:
            self.cur.write(bytes(tx), start=False)
        if stop:
            self.cur = None
        self.done = True
        self.stat |= (1 << 2) | (1 << 7) | ((1 << 4) if stop else 0)
        if self.ctl & (1 << 6):
            self.m.irq_pending[self.irq] = True


class NandStore:
    """Logical SPI-NAND contents (what the FTL presents), sparse, 0xFF when unwritten."""
    CHUNK = 0x10000

    def __init__(self, size=0x10000000):
        self.size = size
        self.chunks = {}
        self.reads = self.writes = self.erases = 0

    def _chunk(self, i, create):
        c = self.chunks.get(i)
        if c is None and create:
            c = self.chunks[i] = bytearray(b"\xff") * self.CHUNK
        return c

    def read(self, off, n):
        out = bytearray()
        while n > 0:
            i, o = divmod(off, self.CHUNK)
            k = min(n, self.CHUNK - o)
            c = self._chunk(i, False)
            out += c[o:o + k] if c is not None else b"\xff" * k
            off, n = off + k, n - k
        return bytes(out)

    def write(self, off, data):
        p = 0
        while p < len(data):
            i, o = divmod(off + p, self.CHUNK)
            k = min(len(data) - p, self.CHUNK - o)
            self._chunk(i, True)[o:o + k] = data[p:p + k]
            p += k

    def erase(self, off, n):
        self.write(off, b"\xff" * n)


STATE_MAGIC = b"LEOPARD-STATE-1\n"


def state_parts():
    """The partitions --state keeps: data the firmware writes, never images."""
    return [p for p in LAYOUT if p[1] == "DATA" and p[7] is None]


def save_state(path, layout):
    """Write the data partitions (NOR slices, written NAND chunks) to PATH."""
    import json
    parts, blobs = [], []
    for name, typ, fid, stor, mir, addr, size, fname in state_parts():
        if stor == 0:
            parts.append(dict(name=name, storage=0, addr=addr, size=size))
            blobs.append(bytes(layout.nor[addr:addr + size]))
            continue
        for i in sorted(layout.nand.chunks):
            start = i * NandStore.CHUNK
            if addr <= start < addr + size:
                parts.append(dict(name=name, storage=2, addr=start, size=NandStore.CHUNK))
                blobs.append(bytes(layout.nand.chunks[i]))
    head = json.dumps(dict(parts=parts)).encode()
    with open(path, "wb") as f:
        f.write(zlib.compress(STATE_MAGIC + struct.pack("<I", len(head)) + head + b"".join(blobs), 6))


def load_state(path, layout):
    import json
    raw = zlib.decompress(open(path, "rb").read())
    if not raw.startswith(STATE_MAGIC):
        raise SystemExit("%s is not an emulator state file" % path)
    p = len(STATE_MAGIC)
    n = struct.unpack_from("<I", raw, p)[0]
    head = json.loads(raw[p + 4:p + 4 + n])
    p += 4 + n
    keep = {(q[0], q[3]) for q in state_parts()}
    for part in head["parts"]:
        data = raw[p:p + part["size"]]
        p += part["size"]
        if (part["name"], part["storage"]) not in keep:
            continue                            # a partition this emulator no longer keeps
        if part["storage"] == 0:
            layout.nor[part["addr"]:part["addr"] + len(data)] = data
        else:
            layout.nand.write(part["addr"], data)


def find_device(image, name, base=FLASH_BASE):
    """Find a Zephyr 2.7 'struct device' by name in a stripped image.

    Returns (device address, init function) or None. A device is a word
    pointing at its name string followed by config, api and state pointers;
    its init function is found through the SYS_INIT entry {init, device}.
    """
    import re
    fallback = None
    for m in re.finditer(re.escape(name.encode()) + b"\x00", image):
        if m.start() and image[m.start() - 1] != 0:
            continue
        ptr = struct.pack("<I", base + m.start())
        for w in re.finditer(re.escape(ptr), image):
            o = w.start()
            if o % 4 or o + 32 > len(image):
                continue
            _, cfg, api, state = struct.unpack_from("<4I", image, o)
            ram = lambda v: 0x2FF00000 <= v < 0x30100000 or 0x38000000 <= v < 0x3A000000
            if not (ram(state) and (ram(api) or base <= api < base + len(image))):
                continue
            dev = base + o
            for e in re.finditer(re.escape(struct.pack("<I", dev)), image):
                if e.start() % 4 == 0 and e.start() >= 4:
                    fn = struct.unpack_from("<I", image, e.start() - 4)[0]
                    if fn & 1 and base <= fn < base + len(image):
                        return dev, fn & ~1
            fallback = fallback or (dev, None)   # literal pools can look like devices too
    return fallback


# Partition layout of the reference ATS3089 bt_watch board
# (application/bt_watch/boards/ats3089_dev_watch/firmware.xml), which matches
# the names and file ids in the CMF OTA package. CMF's own NOR offsets are not
# in the OTA; the firmware only needs this table to be self-consistent, with
# one constraint from the stock sdfs driver: fw0_sdfs must lie inside the
# 4 MiB XIP window that starts at fw0_sys (sdfs - sys + size <= 0x400000),
# otherwise "sdfs partition offset invalid" and the BT tables never load.
#        name               type        id  stor mirror  address     size       file
LAYOUT = [
    ("fw0_boot",         "BOOT",       1,   0, 0,   0x0,        0x1000,    None),
    ("fw0_param",        "SYS_PARAM",  2,   0, 0,   0x1000,     0x1000,    None),
    ("fw1_boot",         "BOOT",       1,   0, 1,   0x2000,     0x1000,    None),
    ("fw1_param",        "SYS_PARAM",  2,   0, 1,   0x3000,     0x1000,    None),
    ("fw0_rec",          "RECOVERY",   3,   0, 0,   0x4000,     0x20000,   None),
    ("fw0_sys",          "SYSTEM",     4,   0, 0,   0x24000,    0x3B0000,  "app.bin"),
    ("fw0_sdfs",         "DATA",       5,   0, 0,   0x3D4000,   0x20000,   "sdfs.bin"),
    ("nvram_factory",    "DATA",       6,   0, 0xF, 0x6EB000,   0x1000,    None),
    ("nvram_factory_rw", "DATA",       7,   0, 0xF, 0x6EC000,   0x2000,    None),
    ("nvram_user",       "DATA",       8,   0, 0xF, 0x6EE000,   0x2000,    None),
    ("user_rw",          "DATA",       9,   0, 0xF, 0x6F0000,   0x10000,   None),
    ("logbuf",           "DATA",       251, 0, 0xF, 0x700000,   0x4000,    None),
    ("evtbuf",           "DATA",       252, 0, 0xF, 0x704000,   0x2000,    None),
    ("coredump",         "DATA",       253, 0, 0xF, 0x706000,   0xA000,    None),
    ("res_a",            "DATA",       10,  2, 0xF, 0x0,        0x1000000, "res.bin"),
    ("font",             "DATA",       12,  2, 0xF, 0x1000000,  0x1000000, "fonts.bin"),
    ("res_e",            "DATA",       14,  2, 0xF, 0x2000000,  0x4000000, "res_e.bin"),
    ("res_b",            "DATA",       11,  2, 0xF, 0x6000000,  0x790000,  "res_b.bin"),
    ("fw0_sdfs",         "DATA",       20,  2, 0xF, 0x6790000,  0xB0000,   "sdfs_k.bin"),
    ("fw0_temp",         "TEMP",       254, 2, 0xF, 0x6840000,  0x4C0000,  None),
    ("runtimelog",       "DATA",       250, 2, 0xF, 0x6D00000,  0x100000,  None),
    ("udisk",            "DATA",       40,  2, 0xF, 0x6E00000,  0x7D00000, None),
    # CMF's own settings store (data_storage_*: settings, user, messages,
    # health records...).  The app looks it up as file_id 249 on the NAND and
    # needs 0x158000 bytes; without it every boot falls back to defaults and
    # runs a factory recover.  The real name and place are not known.
    ("ux_data",          "DATA",       249, 2, 0xF, 0xEB00000,  0x200000,  None),
]
PART_TYPES = {"RESERVED": 0, "BOOT": 1, "SYSTEM": 2, "RECOVERY": 3, "DATA": 4, "TEMP": 5, "SYS_PARAM": 6}


class FlashLayout:
    """Build the NOR contents and boot_info the bootloader would leave behind."""

    def __init__(self, files, version_name="emulator", board_name="jx402_01_3089c"):
        import zlib
        self.files = files
        self.nor = bytearray(b"\xff") * NOR_SIZE
        part = {p[0] + ("" if p[3] == 0 else "@nand"): p for p in LAYOUT}
        self.sys_off = part["fw0_sys"][5]
        self.sdfs_off = part["fw0_sdfs"][5]
        self.param_off = part["fw0_param"][5]
        for name, typ, fid, stor, mir, addr, size, fname in LAYOUT:
            if stor == 0 and fname and fname in files:
                data = files[fname]
                if len(data) > size:
                    raise SystemExit("%s (%d bytes) does not fit partition %s (%d bytes)"
                                     % (fname, len(data), name, size))
                self.nor[addr:addr + len(data)] = data
        # partition table 'ACPT' (build_firmware.py generate_partition_table)
        tbl = bytearray(0x2E8)
        struct.pack_into("<IHHHH", tbl, 0, 0x54504341, 0x0101, 0x2E8, len(LAYOUT), 0x18)
        for i, (name, typ, fid, stor, mir, addr, size, fname) in enumerate(LAYOUT):
            struct.pack_into("<8sBBBBIII", tbl, 16 + i * 0x18, name.encode()[:8], PART_TYPES[typ], fid,
                             (mir & 0xF) | (stor << 4), 0, addr, size, addr)
        struct.pack_into("<I", tbl, 0x2E4, zlib.crc32(bytes(tbl[:0x2E4])))
        # firmware version 'FVER' right after it (SOC_BOOT_FIRMWARE_VERSION_OFFSET)
        fver = bytearray(0x80)
        struct.pack_into("<IIII64s32s", fver, 0, 0x52455646, 0x10000, 0x10000, 0,
                         version_name.encode(), board_name.encode())
        struct.pack_into("<I", fver, 0x7C, zlib.crc32(bytes(fver[:0x7C])))
        self.param = bytes(tbl + fver)
        self.nor[self.param_off:self.param_off + len(self.param)] = self.param
        self.nand = NandStore()
        self.seeded = []
        for name, typ, fid, stor, mir, addr, size, fname in LAYOUT:
            if stor == 2 and fname and fname in files:
                self.nand.write(addr, files[fname][:size])
            elif name == "res_b":
                # res_b (/NAND:B) holds resources the phone app installs; the OTA
                # never carries it, but the CMF build verifies it at every boot
                # and falls back to the "connect to the app" screen when the
                # directory is not valid SDFS. Give it an empty, valid one.
                self.nand.write(addr, empty_sdfs())
                self.seeded.append(name)

    def boot_info(self):
        # soc_boot.h boot_info_t; the param copy is read through the XIP alias
        return struct.pack("<6II2III5I",
                           0,                                   # mbrec_phy_addr
                           FLASH_UNCACHED + self.param_off,     # param_save_addr
                           self.sys_off,                        # system_phy_addr
                           0, 0, 0,                             # reboot_reason, nand id offs/len
                           0,                                   # watchdog/mirror/apm/psram_off bits
                           0, 0,                                # reserved
                           self.param_off,                      # param_phy_addr
                           self.sys_off,                        # nor_offset
                           0, 0, 0, 0, 0)                       # code_len, res0, dvfs, res1[2]


def lz4_block_decompress(src, max_out):
    """Decode one raw LZ4 block, like LZ4_decompress_safe(); None on bad input.

    The boot ROM's decompress() is this decoder: the SDK's PC simulator calls
    LZ4_decompress_safe() with the same arguments in its place
    (res_manager_api.c), for compressed bitmaps such as the boot logo.
    """
    out = bytearray()
    i, n = 0, len(src)
    try:
        while i < n:
            token = src[i]
            i += 1
            lit = token >> 4
            if lit == 15:
                while True:
                    b = src[i]
                    i += 1
                    lit += b
                    if b != 255:
                        break
            out += src[i:i + lit]
            i += lit
            if i >= n:                      # the last sequence is literals only
                break
            off = src[i] | src[i + 1] << 8
            i += 2
            ml = token & 15
            if ml == 15:
                while True:
                    b = src[i]
                    i += 1
                    ml += b
                    if b != 255:
                        break
            ml += 4
            if off == 0 or off > len(out):
                return None
            start = len(out) - off
            if off >= ml:
                out += out[start:start + ml]
            else:                           # overlapping copy repeats the last off bytes
                out += (out[start:] * (ml // off + 1))[:ml]
            if len(out) > max_out:
                return None
    except IndexError:
        return None
    return bytes(out) if len(out) <= max_out else None


def empty_sdfs():
    """An SDFS image with no files: just the 'sdfs.bin' directory header
    (name, entry count, total size, reserved, directory checksum, checksum)."""
    return struct.pack("<12siiIII", b"sdfs.bin", 0, 32, 0, 0, 0)


def load_firmware(path):
    """Return {file name: bytes} from an OTA package, an actfw unpack dir or a bare app image."""
    import actfw  # noqa: E402
    nand_names = [p[7] for p in LAYOUT if p[3] == 2 and p[7]]
    if os.path.isdir(path):
        files = {}
        for sub in ("TEMP", "."):
            d = os.path.join(path, sub)
            for f in ["app.bin", "sdfs.bin"] + nand_names:
                if f not in files and os.path.exists(os.path.join(d, f)):
                    files[f] = open(os.path.join(d, f), "rb").read()
        if "app.bin" not in files:
            raise SystemExit("no app.bin in %s" % path)
        return files
    data = open(path, "rb").read()
    if data[:4] != b"AOTA":
        return {"app.bin": data}
    files = {}
    for e in actfw.aota_parse(data)["entries"]:
        b = e["data"]
        if e["name"] == "TEMP.bin":
            raw, _, _ = actfw.lzma_unchunk(b, b.find(b"LZMA"))
            files.update({x["name"]: x["data"] for x in actfw.aota_parse(raw)["entries"]})
        elif e["name"] in nand_names:
            files[e["name"]] = actfw.lzma_unchunk(b)[0] if actfw.is_lzma_chunked(b) else b
    if "app.bin" not in files:
        raise SystemExit("no TEMP.bin/app.bin inside %s" % path)
    print("loaded %s from OTA package %s" % (", ".join(sorted(files)), path))
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", help="app.bin / zephyr.bin, a full OTA file, or an 'actfw unpack' directory")
    ap.add_argument("--elf", "--syms", dest="elf",
                    help="symbols: an ELF (SDK builds) or a libmatch.py symbol file (stock images)")
    ap.add_argument("--max-instr", type=int, default=400_000_000)
    ap.add_argument("--seconds", type=float, default=120.0, help="wall-clock budget")
    ap.add_argument("--trace-mmio", action="store_true")
    ap.add_argument("--battery-mv", type=int, default=3900, help="battery voltage the PMU ADC reports")
    ap.add_argument("--expect", action="append", default=[],
                    help="text that must appear on UART0 for the run to pass (repeatable)")
    ap.add_argument("--touch", action="append", default=[], metavar="T:X,Y[:HOLD]",
                    help="touch the screen at virtual time T seconds at pixel X,Y, held HOLD s "
                         "(default 0.1; 1.0 or more is a long press). Repeatable.")
    ap.add_argument("--touch-pin", type=int, help="GPIO of the touch INT line (default: auto-detect)")
    ap.add_argument("--swipe", action="append", default=[], metavar="T:X0,Y0:X1,Y1[:DUR]",
                    help="drag a finger from X0,Y0 to X1,Y1 starting at T, over DUR s (default 0.3). Repeatable.")
    ap.add_argument("--button", action="append", default=[], metavar="T[:HOLD]",
                    help="press the side button (crown) at T, held HOLD s (default 0.1). Repeatable.")
    ap.add_argument("--scroll", action="append", default=[], metavar="T:STEPS",
                    help="turn the crown STEPS notches at T (negative: the other way). Repeatable.")
    ap.add_argument("--screen", metavar="PNG", help="save the panel contents at the end of the run")
    ap.add_argument("--frames", metavar="DIR",
                    help="save the panel after LCD frames, at most one PNG per --frame-gap seconds")
    ap.add_argument("--frame-gap", type=float, default=0.25, metavar="S")
    ap.add_argument("--max-boots", type=int, default=3,
                    help="follow up to this many reboots (flash contents are kept, like a real reset)")
    ap.add_argument("--state", metavar="FILE",
                    help="keep the watch's data partitions (settings, NVRAM, user data) in FILE: "
                         "loaded at the start if it exists, saved at the end. Firmware images are "
                         "never taken from it, so it survives a firmware change.")
    ap.add_argument("--poke", action="append", default=[], metavar="ADDR=VAL[@T]",
                    help="write VAL to RAM address ADDR T seconds (default 0.5) into every boot: "
                         "one byte if VAL < 256, else a 32-bit word. Repeatable.")
    a = ap.parse_args()
    files, syms = load_firmware(a.image), Symbols(a.elf)
    touches = []
    for spec in a.touch:
        parts = spec.split(":")
        x, y = (int(v) for v in parts[1].split(","))
        touches.append((float(parts[0]), x, y, float(parts[2]) if len(parts) > 2 else 0.1))
    inputs = []                                 # (t, method, args)
    for spec in a.swipe:
        parts = spec.split(":")
        p0, p1 = ([int(v) for v in q.split(",")] for q in parts[1:3])
        inputs.append((float(parts[0]), "swipe", (*p0, *p1, float(parts[3]) if len(parts) > 3 else 0.3)))
    for spec in a.button:
        parts = spec.split(":")
        inputs.append((float(parts[0]), "button", (float(parts[1]) if len(parts) > 1 else 0.1,)))
    for spec in a.scroll:
        t, steps = spec.split(":")
        inputs.append((float(t), "scroll", (int(steps),)))
    if a.frames:
        os.makedirs(a.frames, exist_ok=True)
    pokes = []
    for spec in a.poke:
        what, _, when = spec.partition("@")
        addr, val = (int(v, 0) for v in what.split("="))
        pokes.append((float(when) if when else 0.5, addr,
                      struct.pack("<B" if val < 256 else "<I", val)))
    layout, rtc, t_base, last = None, {}, 0.0, [-1e9, False]   # last shot, burst pending
    if a.state and os.path.exists(a.state):
        layout = FlashLayout(files)
        load_state(a.state, layout)
        print("state       : loaded %s" % a.state)
    instr_left, wall_left, console = a.max_instr, a.seconds, b""
    for boot in range(a.max_boots):
        m = Leopard(files, syms, trace_mmio=a.trace_mmio, battery_mv=a.battery_mv, layout=layout, rtc=rtc)
        m.touch_int_pin = a.touch_pin
        for t, addr, data in pokes:
            m.at(t, lambda addr=addr, data=data, m=m: m.uc.mem_write(addr, data))
        for t, x, y, hold in touches:           # times are since power-on, across reboots
            if t >= t_base:
                m.press(t - t_base, x, y, hold)
        for t, method, args in inputs:
            if t >= t_base:
                getattr(m, method)(t - t_base, *args)
        if a.frames:
            # A screen update arrives as a burst of window transfers (often a
            # dozen tiles), so save each picture once its burst is over: when
            # no transfer has landed for SETTLE seconds.
            def save(lcd, m=m, base=t_base, final=False):
                if not last[1]:
                    return
                if not final and m.vtime() - lcd.last_frame_t < SETTLE * 0.99:
                    m.at(lcd.last_frame_t + SETTLE, lambda: save(lcd))
                    return
                lcd.save(os.path.join(a.frames, "frame_%07.3fs.png" % (lcd.burst_t + base)))
                last[1] = False

            def snap(lcd, m=m, base=t_base):
                lcd.last_frame_t = m.vtime()
                if last[1]:
                    return
                if base + m.vtime() - last[0] >= a.frame_gap:
                    last[0], last[1] = base + m.vtime(), True
                    lcd.burst_t = m.vtime()
                    m.at(m.vtime() + SETTLE, lambda: save(lcd))
            m.lcd.on_frame.append(snap)
        t0 = time.time()
        ok = m.run(instr_left, wall_left)
        if a.frames:
            save(m.lcd, final=True)             # a burst still settling when the run ended
        instr_left -= m.instr
        wall_left -= time.time() - t0
        console += m.console["UART0"]
        if m.reboot is None or not ok or boot == a.max_boots - 1:
            break
        print("=" * 72)
        print("reboot      : type 0x%x at %.3f s (boot %d); flash and RTC registers kept" % (
            m.reboot, t_base + m.vtime(), boot + 1))
        print("=" * 72, flush=True)
        layout = m.layout
        layout.nor[:] = bytes(m.nor)            # what the firmware wrote to NOR (NAND is shared)
        rtc = {k: v for k, v in m.regs.items() if k in RTC_REMAIN}
        t_base += m.vtime()
    m.report(ok)
    if boot:
        print("boots       : %d (the report above covers the last one)" % (boot + 1))
    if a.state:
        m.layout.nor[:] = bytes(m.nor)
        save_state(a.state, m.layout)
        print("state       : saved %s" % a.state)
    if a.screen:
        m.lcd.save(a.screen)
        print("screen      : %s" % a.screen)
    text = console.decode("utf-8", "replace")
    missing = [e for e in a.expect if e not in text]
    for e in missing:
        print("expected UART text not seen: %r" % e)
    return 0 if ok and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
