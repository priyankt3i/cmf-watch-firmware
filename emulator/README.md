# leopard_emu — boot-test watch firmware before flashing

`leopard_emu.py` runs a CMF Watch Pro 2 firmware image on an emulated
Actions ATS3089C ("leopard", Cortex-M33). It is a smoke test: it tells you
whether an image gets through early boot, kernel start and driver init without
faulting, so a broken image is caught here and not on the watch.

```
pip install unicorn pyelftools          # unicorn 2.1+

# stock firmware, straight from the OTA file
python3 emulator/leopard_emu.py original.bin

# a directory made by tools/actfw.py unpack (e.g. after patching TEMP/app.bin)
python3 emulator/leopard_emu.py unpacked/

# an SDK build, with symbols
python3 emulator/leopard_emu.py build/zephyr/zephyr.bin --elf build/zephyr/zephyr.elf

# fail unless the kernel banner shows up
python3 emulator/leopard_emu.py original.bin --expect "Booting Zephyr OS"
```

Useful options:

| Option | What it does |
|---|---|
| `--syms FILE` | symbols for the report and stack names: an ELF, or a `tools/libmatch.py` symbol file for the stripped stock image |
| `--frames DIR` | save the panel as PNG after LCD frames (at most one per `--frame-gap` s, default 0.25) |
| `--screen PNG` | save the panel at the end of the run |
| `--touch T:X,Y[:HOLD]` | touch the screen at virtual time T s, held HOLD s (1.0 or more is a long press); repeatable |
| `--max-boots N` | follow up to N reboots (default 3); NOR, NAND and the RTC "remain" registers survive, like a real reset |
| `--expect TEXT` | fail unless TEXT appears on UART0; repeatable |

The UART0 console is printed as it runs. At the end the emulator prints a
report: whether it faulted, the last PC, exception counts, boot-ROM calls,
what the display engine, 2D DMA, LCD and Bluetooth controller did, and which
hardware wait loops it had to release. The exit status is 0 if there was no
fault (and every `--expect` text was seen).

## Where the stock firmware gets to

With the unmodified stock image (`1.00_2408181820`, built Aug 18 2024) and
symbols from `libmatch.py`, the emulator boots the whole system in 10-30 s of
wall time per boot:

- every init level, `*** Booting Zephyr OS ***`, the partition table, sdfs
  (with the Bluetooth tables from `bttbl.bin`/`bt_pth.bin`), the NAND
  resource disks `/NAND:A`, `B`, `C`, `E` and `K` (all five pass `sdfs_verify`)
- the Bluetooth controller: the host stack finishes init and starts LE
  advertising as `leopard_bt`
- the UI: boot logo, then the launcher (`default_app: launcher`, view 164)
- on the first boot the CMF code runs its factory recovery and reboots; the
  emulator follows the reboot

Screens are rendered by the same display engine composition the watch does,
so text, images and QR codes come out pixel-exact. One example: with an empty
`res_b`, the stock image shows its "Please connect to the app to upgrade
again" screen with a QR code.

Known gaps, all visible in the log:

| Missing | Effect |
|---|---|
| factory NVRAM (`nvram_factory`) | blank, so `Factory Config: init err`, no BT MAC or calibration, and the factory-recover reboot repeats each boot |
| sensors on I2CMT (STK8321, VC9202), I2C 0x6A/0x75 | `i2c timeout`, `sensor init failed` |
| battery NTC | `Bat NTC sample fail` |
| GPU (VG-Lite) | command buffers are acknowledged but not drawn (DE, SDMA and LCDC are drawn) |
| ROM `decompress` | the compressed boot-logo bitmap fails to load (`bitmap load error -1`) |
| panel register reads | the ESD check reads zeros and resets the panel after ~3 s |
| key/button | no `keyadc` model yet |

## What is modelled

| Part | Model |
|---|---|
| CPU | Cortex-M33 via Unicorn. NVIC, SCB, PendSV, SVC, BASEPRI/PRIMASK masking, tail-chaining and exception entry/return are done in Python, because Unicorn has no M-profile exception model. |
| Memory | SRAM, PSRAM (cached, write-through and uncached aliases on one buffer), and a virtual NOR with XIP windows at 0x10000000 (SYSTEM partition), 0x12000000 (sdfs) and 0x14000000 (raw, uncached) |
| Boot state | what the bootloader leaves behind: `boot_info` at 0x2FF60000, the "ACPT" partition table and "FVER" record in the param partition, and Timer2 running as the cycle counter |
| Boot ROM | high-level stand-ins for the ROM API tables at 0x188, 0x7030, 0x7090 and 0x70A0 (libc, printf, SPI NOR driver) |
| SPI-NAND | the `spinand` flash device is replaced by a logical NAND image built from `res.bin`, `fonts.bin`, `res_e.bin` and `sdfs_k.bin`; `res_b` gets an empty valid SDFS directory unless a `res_b.bin` sits next to the firmware |
| Timers | Timer0 (system tick), Timer1 (hrtimer), Timer2 (free-running) |
| PDMA, SDMA | PDMA: memory to UART and memory to memory. SDMA : the 2D copy/fill channels 1-4 and the LCD stream on channel 0, with completion IRQs |
| Display engine | `de.py`: three layers in every format the driver uses (RGB565, ARGB8888, ARGB8565, ARGB6666, A1-A8 glyph masks, CLUT indices), per-pixel blending with plane alpha, scaling, layer rotation, color fill, write-back to memory or feed to the LCD, the rotation unit's fast clear |
| LCD | QSPI command and frame path to a 466x466 panel (CASET/RASET windows), tearing-effect pulses at 55 Hz on the TE GPIO |
| Bluetooth controller | `btc.py`: the second CPU's side of the shared-RAM ring buffers; answers `MSG_BT_HCI_BUF` and every HCI command, records advertising data. No radio. |
| I2C, touch | I2C controllers with a CST820 touch model (`--touch`), GPIO interrupts |
| UART0-2 | TX captured, so UART0 is the console |
| PMU ADC | every channel ready, battery at `--battery-mv` (default 3900 mV), no charger |
| Reboot | a watchdog reset from `sys_pm_reboot()` starts a fresh CPU on the same flash |
| Everything else | a register file: writes are stored and reads return them. A firmware loop spinning on one register is detected and released by trying other values. Every such register is listed in the report, which doubles as a to-do list of peripherals worth modelling. |

Virtual time is counted in instructions (1 instruction = 1 tick of the 32 MHz
timer clock), so runs are deterministic.

## Partition layout

The OTA package does not contain the param partition, so the emulator builds a
partition table from the ATS3089 reference layout in the Actions SDK
(`application/bt_watch/boards/ats3089_dev_watch/firmware.xml`). Its names and
file ids match the CMF `ota.xml` (`res_a` 10, `font` 12, `res_e` 14 and
`fw0_sdfs` 20 on NAND, plus `fw0_temp` 254). CMF's real NOR offsets may differ.
The firmware only needs the table to be self-consistent, with one constraint
from the stock sdfs driver: `fw0_sdfs` must sit inside the 4 MiB XIP window
that starts at `fw0_sys`, or the Bluetooth tables never load. The emulator
never writes anything back to a watch.

## Next steps

1. Factory NVRAM contents (BT MAC, calibration, factory flags) so first boot settles into the watch face.
2. Key (`keyadc`) input, then test the long-press → Claude overlay path with `--touch`.
3. GPU (VG-Lite) drawing for screens that use it; ROM `decompress` for compressed bitmaps.
4. Speed: Python MMIO callbacks dominate in polling-heavy phases.
