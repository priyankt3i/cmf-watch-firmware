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

The UART0 console is printed as it runs. At the end the emulator prints a
report: whether it faulted, the last PC, exception counts, which boot-ROM
functions were called, and which hardware wait loops it had to release.
The exit status is 0 if there was no fault (and every `--expect` text was seen).

## Where the stock firmware gets to

With the unmodified stock image (`1.00_2408181820`, built Aug 18 2024) the
emulator reaches the running UI service in about 35 s of wall time:

- the system and PRE_KERNEL init levels, including the partition table, sdfs,
  battery driver ("power on, no dc5v!" → "bat driver init ok"), DMA and the
  I2C/I2CMT, DAC/ADC and audio drivers
- the Bluetooth controller driver, DE, DMA2D, JPEG and GPU, the LCD controller
  and panel, RTC, the CST820 touch controller, the AG3352 GPS, the motor,
  the light sensor and the knob
- `*** Booting Zephyr OS build 55ed87387834 ***`, the firmware version banner,
  MPU setup, the watchdog and JX data storage init
- the `ui_service` thread running, the 6.7 MB resource heap and the bitmap
  font cache

Known gaps, all expected, all visible in the log:

| Missing model | Effect in the log |
|---|---|
| SPI-NAND (SPI3) | `Can't get spinand id`: UI resources, fonts and the user data area are unavailable |
| I2C devices | touch (0x15) and sensor (0x6a) transfers time out |
| PMU ADC interrupt | `battery ADC read error -11` after boot (the boot-time read works) |
| Display | the LCD controller and DE take commands, but no frame is captured yet |

## What is modelled

| Part | Model |
|---|---|
| CPU | Cortex-M33 via Unicorn. NVIC, SCB, PendSV, SVC, BASEPRI/PRIMASK masking, tail-chaining and exception entry/return are done in Python, because Unicorn has no M-profile exception model. |
| Memory | SRAM, PSRAM (cached, write-through and uncached aliases on one buffer), and a virtual NOR with XIP windows at 0x10000000 (SYSTEM partition), 0x12000000 (sdfs) and 0x14000000 (raw, uncached) |
| Boot state | what the bootloader leaves behind: `boot_info` at 0x2FF60000, the "ACPT" partition table and "FVER" record in the param partition, and Timer2 running as the cycle counter |
| Boot ROM | high-level stand-ins for the ROM API tables at 0x188, 0x7030, 0x7090 and 0x70A0 (libc, printf, SPI NOR driver) |
| Timers | Timer0 (system tick, count up, compare IRQ), Timer1 (hrtimer, count down), Timer2 (free-running) |
| PDMA | memory to UART (the printk path) and memory to memory, with completion IRQs |
| UART0-2 | TX captured, so UART0 is the console |
| PMU ADC | every channel ready, battery at `--battery-mv` (default 3900 mV), no charger |
| Everything else | a register file: writes are stored and reads return them. A firmware loop spinning on one register is detected and released by trying other values. Every such register is listed in the report, which doubles as a to-do list of peripherals worth modelling. |

Virtual time is counted in instructions (1 instruction = 1 tick of the 32 MHz
timer clock), so runs are deterministic.

## Partition layout

The OTA package does not contain the param partition, so the emulator builds a
partition table from the ATS3089 reference layout in the Actions SDK
(`application/bt_watch/boards/ats3089_dev_watch/firmware.xml`). Its names and
file ids match the CMF `ota.xml` (`res_a` 10, `font` 12, `res_e` 14 and
`fw0_sdfs` 20 on NAND, plus `fw0_temp` 254). CMF's real NOR offsets may differ.
The firmware only needs the table to be self-consistent, and the emulator never
writes anything back to a watch.

## Next steps

1. SPI-NAND model behind SPI3, filled with `res.bin`, `fonts.bin`, `res_e.bin` and `sdfs_k.bin` from the OTA file, so the UI can load its resources.
2. Capture LCDC/DE output to PNG, so we can see the watch face.
3. Touch (CST820 over I2C) and key input injection, to test the long-press → Claude overlay path.
4. Speed: Python MMIO callbacks dominate in polling-heavy phases.
