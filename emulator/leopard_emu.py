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
import os
import struct
import sys
import time

from unicorn import (Uc, UcError, UC_ARCH_ARM, UC_PROT_ALL, UC_MODE_THUMB, UC_MODE_MCLASS,
                     UC_HOOK_CODE, UC_HOOK_INTR, UC_HOOK_MEM_UNMAPPED,
                     UC_HOOK_MEM_READ_UNMAPPED, UC_HOOK_MEM_WRITE_UNMAPPED,
                     UC_HOOK_MEM_FETCH_UNMAPPED)
from unicorn.arm_const import *  # noqa: F401,F403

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

UART_BASES = {0x40038000: "UART0", 0x4003C000: "UART1", 0x40040000: "UART2"}
TIMER_BASE = 0x4000C100
PMUADC_PD = 0x40004208
BATADC_DATA = 0x40004214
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
    def __init__(self, elf=None):
        self.addrs, self.names = [], []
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
    IRQS = [2, 3, 4, 5]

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

    def elapsed(self):
        return (self.m.instr - self.base_instr) // INSTR_PER_TIMER_TICK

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
            return d if d < 0x80000000 else None
        return c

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
    def __init__(self, files, symbols, verbose=False, trace_mmio=False, battery_mv=3900):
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
        self.layout = FlashLayout(files)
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
        self.regs = {}                          # generic register file
        self.nor_writes = self.nor_erases = 0
        self.console = {n: bytearray() for n in UART_BASES.values()}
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
        self.timers = [Timer(i, self) for i in range(4)]
        # The bootloader leaves Timer2 running as the free cycle counter
        # (bootloader/drivers/timer/acts_timer.c); early k_busy_wait() needs it.
        self.timers[2].write_val(0xFFFFFFFF)
        self.timers[2].write_ctl(0x824)
        self.early_stop = False

        # dma
        self.dma_ip = 0
        self.dma_ie = 0
        self.dma = [[0] * 8 for _ in range(DMA_CHANNELS)]

        self._install_rom()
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
            data = bytes(m(r0, r2))
            i = data.find(bytes([r1 & 0xFF]))
            return self._ret(0 if i < 0 else r0 + i)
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
        if name == "decompress":
            return self._ret(0xFFFFFFFF)   # not available: callers see an error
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
        # UART
        if base in UART_BASES:
            reg = addr - base
            if reg == 0x0C:   # stat: tx fifo empty, rx fifo empty, not full
                return (1 << 10) | (1 << 5)
            if reg == 0x04:
                return 0
        # Timers 0..3 at 0x4000C100 + 0x20*i
        if TIMER_BASE <= addr < TIMER_BASE + 0x80:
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
        # PMU ADC (adc_acts_leopard.c): every channel sampled, battery at
        # --battery-mv (bat_charge_ctrl.c: mv = adc * 300 / 1024), no charger.
        if PMUADC_PD <= addr <= PMUADC_PD + 0x34:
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
        if TIMER_BASE <= addr < TIMER_BASE + 0x80:
            t, reg = self.timers[(addr - TIMER_BASE) // 0x20], (addr - TIMER_BASE) % 0x20
            if reg == 0x00:
                t.write_ctl(val)
            elif reg == 0x04:
                t.write_val(val)
            elif reg == 0x08:
                t.set_cnt(val)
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
        self.regs[addr] = val
        self.overrides.pop(addr, None)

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
        align = sp & 4
        sp = (sp - 32) & ~7
        if align:
            xpsr |= 1 << 9
        frame = [self.r(UC_ARM_REG_R0), self.r(UC_ARM_REG_R1), self.r(UC_ARM_REG_R2),
                 self.r(UC_ARM_REG_R3), self.r(UC_ARM_REG_R12), self.r(UC_ARM_REG_LR),
                 ret_pc & ~1, (xpsr | (1 << 24)) & ~0x1FF | (self.active[-1] if self.active else 0)]
        uc.mem_write(sp, struct.pack("<8I", *frame))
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
        self.active.append(exc)
        if exc == EXC_PENDSV:
            self.pendsv_pending = False
        elif exc >= 16:
            self.irq_pending[exc - 16] = False
        # Enter handler mode on MSP. Clear SPSEL while still in thread mode so
        # QEMU swaps its banked stack pointers, then set IPSR.
        if use_psp:
            self.w(UC_ARM_REG_CONTROL, control & ~2)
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
        sp += 32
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
        if use_psp:
            self.w(UC_ARM_REG_CONTROL, self.r(UC_ARM_REG_CONTROL) | 2)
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
            self.instr += (min(waits) + 1) * INSTR_PER_TIMER_TICK if waits else CPU_HZ // 100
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
            last_pcs.append(pc)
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
        excs = {k: v for k, v in self.exc_counts.items() if not str(k).startswith("rom:")}
        if excs:
            print("exceptions  : %s" % ", ".join("%s x%d" % (k, v) for k, v in sorted(excs.items(), key=str)))
        rom = {k[4:]: v for k, v in self.exc_counts.items() if str(k).startswith("rom:")}
        if rom:
            print("ROM calls   : %s" % ", ".join("%s x%d" % kv for kv in sorted(rom.items())))
        print("uart0 bytes : %d" % len(self.console["UART0"]))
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


# Partition layout of the reference ATS3089 bt_watch board
# (application/bt_watch/boards/ats3089_dev_watch/firmware.xml), which matches
# the names and file ids in the CMF OTA package. CMF's own NOR offsets are not
# in the OTA; the firmware only needs this table to be self-consistent.
#        name               type        id  stor mirror  address     size       file
LAYOUT = [
    ("fw0_boot",         "BOOT",       1,   0, 0,   0x0,        0x1000,    None),
    ("fw0_param",        "SYS_PARAM",  2,   0, 0,   0x1000,     0x1000,    None),
    ("fw1_boot",         "BOOT",       1,   0, 1,   0x2000,     0x1000,    None),
    ("fw1_param",        "SYS_PARAM",  2,   0, 1,   0x3000,     0x1000,    None),
    ("fw0_rec",          "RECOVERY",   3,   0, 0,   0x4000,     0x20000,   None),
    ("fw0_sys",          "SYSTEM",     4,   0, 0,   0x24000,    0x6B7000,  "app.bin"),
    ("fw0_sdfs",         "DATA",       5,   0, 0,   0x6DB000,   0x10000,   "sdfs.bin"),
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
    ("res_b",            "DATA",       11,  2, 0xF, 0x6000000,  0x790000,  None),
    ("fw0_sdfs",         "DATA",       20,  2, 0xF, 0x6790000,  0xB0000,   "sdfs_k.bin"),
    ("fw0_temp",         "TEMP",       254, 2, 0xF, 0x6840000,  0x4C0000,  None),
    ("runtimelog",       "DATA",       250, 2, 0xF, 0x6D00000,  0x100000,  None),
    ("udisk",            "DATA",       40,  2, 0xF, 0x6E00000,  0x7D00000, None),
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


def load_firmware(path):
    """Return {file name: bytes} from an OTA package, an actfw unpack dir or a bare app image."""
    import actfw  # noqa: E402
    if os.path.isdir(path):
        files = {}
        for sub in ("TEMP", "."):
            d = os.path.join(path, sub)
            for f in ("app.bin", "sdfs.bin"):
                if f not in files and os.path.exists(os.path.join(d, f)):
                    files[f] = open(os.path.join(d, f), "rb").read()
        if "app.bin" not in files:
            raise SystemExit("no app.bin in %s" % path)
        return files
    data = open(path, "rb").read()
    if data[:4] != b"AOTA":
        return {"app.bin": data}
    for e in actfw.aota_parse(data)["entries"]:
        if e["name"] == "TEMP.bin":
            b = e["data"]
            raw, _, _ = actfw.lzma_unchunk(b, b.find(b"LZMA"))
            files = {x["name"]: x["data"] for x in actfw.aota_parse(raw)["entries"]}
            print("loaded %s from OTA package %s" % (", ".join(sorted(files)), path))
            return files
    raise SystemExit("no TEMP.bin inside %s" % path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", help="app.bin / zephyr.bin, a full OTA file, or an 'actfw unpack' directory")
    ap.add_argument("--elf", help="ELF with symbols (SDK builds)")
    ap.add_argument("--max-instr", type=int, default=400_000_000)
    ap.add_argument("--seconds", type=float, default=120.0, help="wall-clock budget")
    ap.add_argument("--trace-mmio", action="store_true")
    ap.add_argument("--battery-mv", type=int, default=3900, help="battery voltage the PMU ADC reports")
    ap.add_argument("--expect", action="append", default=[],
                    help="text that must appear on UART0 for the run to pass (repeatable)")
    a = ap.parse_args()
    m = Leopard(load_firmware(a.image), Symbols(a.elf), trace_mmio=a.trace_mmio, battery_mv=a.battery_mv)
    ok = m.run(a.max_instr, a.seconds)
    m.report(ok)
    text = m.console["UART0"].decode("utf-8", "replace")
    missing = [e for e in a.expect if e not in text]
    for e in missing:
        print("expected UART text not seen: %r" % e)
    return 0 if ok and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
