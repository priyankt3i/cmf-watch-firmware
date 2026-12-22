# leopard_emu — boot-test watch firmware before flashing

`leopard_emu.py` runs a CMF Watch Pro 2 firmware image on an emulated
Actions ATS3089C ("leopard", Cortex-M33), with its screen, touch panel, side
button and crown. It boots the stock firmware to the watch face and every app,
so a firmware change can be tried, and the [feature tests](#feature-tests)
run, before anything is flashed.

```
pip install -r emulator/requirements.txt    # unicorn 2.1+, numpy, pillow, pytest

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
| `--frames DIR` | save the panel as PNG after each screen update has landed (at most one per `--frame-gap` s, default 0.25) |
| `--screen PNG` | save the panel at the end of the run |
| `--touch T:X,Y[:HOLD]` | touch the screen at virtual time T s, held HOLD s (1.0 or more is a long press); repeatable |
| `--swipe T:X0,Y0:X1,Y1[:DUR]` | drag a finger from (X0,Y0) to (X1,Y1) over DUR s (default 0.3) |
| `--button T[:HOLD]` | press the side button (the crown) at T s, held HOLD s (default 0.1; 4 s opens the power menu) |
| `--scroll T:STEPS` | turn the crown STEPS notches from T s, 0.3 s apart (negative: the other way) |
| `--max-boots N` | follow up to N reboots (default 3); NOR, NAND and the RTC "remain" registers survive, like a real reset |
| `--expect TEXT` | fail unless TEXT appears on UART0; repeatable |
| `--state FILE` | keep the watch's data partitions (settings, NVRAM, user data) in FILE: loaded at the start if it exists, saved at the end, like a watch's flash between power-ups. Firmware images are never taken from it, so one state file works across firmware changes |
| `--poke ADDR=VAL[@T]` | write VAL to RAM at ADDR, T s (default 0.5) into every boot; one byte if VAL < 256, else a word. A test-harness shortcut, see below |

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
- the UI: the "cmf by NOTHING" boot logo, then the launcher. On a watch that
  was never set up it shows the language picker (view 164); a tap on the
  check mark (`--touch 5.5:233,397` on the second boot) leads to the
  "Scanning QR code to pair" screen
- on the very first boot the CMF code finds no saved settings, runs its
  factory recovery and reboots; the emulator follows the reboot and the
  second boot reads the settings back

Screens are rendered the way the watch renders them: the VG-Lite GPU draws
into the frame buffers, the display engine composes them, and the LCD
controller streams them to the panel. Text, images, rotated clock hands and
QR codes come out as on the watch.

### Getting to the watch face

The stock firmware shows its watch face only after the phone app has paired
with it. The emulator has no phone yet, so for testing it can pretend the
pairing happened: the launcher's "set up" check (setting 81) reads the byte
at `0x3800756d` in the settings block of this firmware build, and a poke
sets it on every boot:

```
python3 emulator/leopard_emu.py unpacked/ --syms stock.syms \
    --state watch.state --poke 0x3800756d=1 --frames shots
```

The first run with a new state file also goes through the first-boot
factory recovery (about 2.5 s of watch time); later runs with the same
`--state` start straight at the watch face. The address is specific to
`1.00_2408181820`; another build needs it found again (`0x101a9210` is the
setting getter, its table at `0x101f0028` holds a setter and getter per
setting).

## Driving it from Python

`watch.py` wraps the emulator for scripts and tests. Times are virtual
seconds; the same firmware, state and inputs always give the same screens.

```python
from watch import Watch
w = Watch("original.bin", state="watch.state", setup_done=True)
w.wait_shown(16)                # the watch face (view IDs: see watch.py)
w.press_button()                # app list
w.wait_shown(18)
w.scroll(-4)                    # crown, four notches down
w.tap(233, 321)                 # Blood Oxygen
w.wait_shown(115)
w.save_screen("bo.png")
print(w.focused_view(), w.display_on, w.log_since(0)[-2000:])
```

Inputs: `tap`, `long_press`, `swipe` / `swipe_left|right|up|down`,
`press_button(hold=)`, `scroll(steps)`, `go_home()`. The wrist:
`set_motion(fn)` (fn gives the accelerometer's x, y, z in g against seconds;
`sensors.py` has `still`, `arm_down`, `wrist_raise` and `walking`),
`walk(seconds, steps_per_min)`, `raise_wrist()`, `wear(bpm)` and `take_off()`;
the watch starts worn, lying still, with a pulse of 72 bpm. What the firmware
made of them: `buzzes()` (vibration motor runs), `reported_steps()`,
`reported_heart_rate()`, `reported_spo2()`. State: `focused_view()`
and `view_events()` come from the UI manager's console lines, `screen()` is the
panel as a numpy array (black while the display is off), `wait_for(regex)`
waits on the console. `run()` follows reboots and raises `WatchError` on a
CPU fault.

## Feature tests

`tests/` replays what a person does with the watch and checks where each input
lands: the view the UI reports, and the screen against a golden image
recorded from the stock firmware. They are the regression suite for firmware
changes: build or patch a firmware, run the suite against it, and everything
that still behaves like stock passes.

```
pytest emulator/tests -n 4                            # the repo's original.bin, 4 workers (~5 min)
pytest emulator/tests -n 4 --firmware build/claude.bin # the Claude build (tools/claude_patch.py)
pytest emulator/tests -k app_opens                    # just the apps
pytest emulator/tests --update-golden                 # re-record the screens after an intended change
```

| File | Covers |
|---|---|
| `test_system.py` | boot to the face, blank-flash factory restore and reboot, first-boot language picker, screen timeout and button wake, power menu (button held 4 s) |
| `test_navigation.py` | swipes around the face's pages (both ways), quick settings, notifications, long press face picker, button to the app list and back, crown and swipe scrolling of the list, crown on the face |
| `test_apps.py` | all 25 apps open from the list to their own view and screen, and the button returns to the face |
| `test_controls.py` | quick-settings wrist raise toggle, do not disturb and power saving prompts, flashlight and settings buttons, stopwatch start and pause, calculator 7 + 8 |
| `test_motor.py` | the vibration motor: the power-on buzz, the long-press buzz on the face, crown detents in the app list, the power menu, and no buzz for taps, swipes and short presses |
| `test_sensors.py` | accelerometer and heart-rate sensor: both found at boot, the 25 Hz sample rate, no steps lying still, 40 s of walking counted (74 steps) and shown in Activity, raise to wake from sleep and its quick-settings switch; heart rate measured (72 bpm) and following the pulse (55, 110), the off-wrist prompt, blood oxygen measured (97 %) |
| `test_claude.py` | the Claude build only: long press on the face and a 0.6-1.8 s button hold open Claude (Voice Assistant); short press, the power menu and holds off the face are unchanged |
| `stock_ui.py` | where things are on the stock screens (list rows, buttons); one place to update if a firmware moves them |

Tests marked `variant("stock")` or `variant("claude")` run only on that
firmware; the suite tells the two apart from the firmware's code
(`tools/claude_patch.py --check`), or `--variant` sets it. On the Claude build
the two stock expectations it changes on purpose (long press on the face opens
the face picker; a 1.5 s button hold does nothing) are skipped and
`test_claude.py` runs instead.

Each test boots its own watch from a flash state saved after the first
power-on (built once per firmware, cached in `tests/.cache/`), so tests are
independent; a reboot or a firmware fatal error fails the test. A screen
check allows 2-3% of the panel to differ, enough for a clock hand a tick
later but not for a missing icon or a different page. On a failure the
screen, the diff against the golden image (magenta = different) and the
console go to `tests/output/`.

Getting to the face needs the first-boot setup marked as done; the suite
pokes the stock build's byte (see "Getting to the watch face"). For a build
whose RAM layout differs, pass `--setup-poke ADDR:VALUE`.

Known gaps, all visible in the log:

| Missing | Effect |
|---|---|
| factory NVRAM (`nvram_factory`) | blank, so `Factory Config: init err`: no factory BT MAC, serial number or sensor calibration |
| I2C 0x6A | `i2c timeout` once at boot; the stock firmware carries on without it |
| ambient light, NFC, sensor pin triggers | PPI channels started by a GPIO are not modelled (the stock firmware uses only TIMER3's); no ambient light reading |
| SpO2 level | the model gives one red/infrared ratio, read as 97 %; the stock algorithm reads 97-98 % for any plausible ratio, so a test cannot set the level |
| battery NTC | `Bat NTC sample fail` |
| phone | no phone app: the watch stays unpaired (see "Getting to the watch face") |
| touch on the power menu | taps on Restart / Power off are seen by the touch driver but do nothing; unknown whether the watch does the same |
| button hold 1.5-4 s | the power menu needs a 4 s hold; the exact threshold is not known |

## What is modelled

| Part | Model |
|---|---|
| CPU | Cortex-M33 via Unicorn. NVIC, SCB, PendSV, SVC, BASEPRI/PRIMASK masking, tail-chaining and exception entry/return are done in Python, because Unicorn has no M-profile exception model. That includes the extended frame (s0-s15 and FPSCR) for a thread that has used the FPU (CONTROL.FPCA), which Zephyr's context switch relies on to keep the floating-point registers of threads apart. |
| Memory | SRAM, PSRAM (cached, write-through and uncached aliases on one buffer), and a virtual NOR with XIP windows at 0x10000000 (SYSTEM partition), 0x12000000 (sdfs) and 0x14000000 (raw, uncached) |
| Boot state | what the bootloader leaves behind: `boot_info` at 0x2FF60000, the "ACPT" partition table and "FVER" record in the param partition, and Timer2 running as the cycle counter |
| Boot ROM | high-level stand-ins for the ROM API tables at 0x188, 0x7030, 0x7090 and 0x70A0 (libc, printf, SPI NOR driver, the LZ4 `decompress` used for compressed bitmaps) |
| SPI-NAND | the `spinand` flash device is replaced by a logical NAND image built from `res.bin`, `fonts.bin`, `res_e.bin` and `sdfs_k.bin`; `res_b` gets an empty valid SDFS directory unless a `res_b.bin` sits next to the firmware |
| Timers | Timer0-5: Timer0 (system tick), Timer1 (hrtimer), Timer2 (free-running), Timer3 (accelerometer pacing), Timer4 (heart-rate clock check). Each counts at the clock `CMU_TIMERnCLK` selects: 32 MHz, 1 MHz (HOSC/32) or 32.768 kHz (the RC oscillator the firmware switches to before deep sleep) |
| PPI | the WIC's PPI channels: a timer trigger starts an I2CMT task, as the firmware does to sample the accelerometer 25 times a second without the CPU |
| I2CMT | the two I2C controllers that run transfer lists on their own (`sensors.py`): tasks with read and write descriptors, auto-reload ring buffers with half-full and complete interrupts |
| Accelerometer | `sensors.STK8321` on I2CMT1: chip ID, range and rate registers, the data registers sampled from a motion function, FIFO. The axes match the watch: arm hanging down reads +1 g on x. |
| Heart-rate sensor | `sensors.VC9202` on I2CMT0: its register set, the 20 kHz oscillator the driver calibrates against Timer4, a 128-byte sample FIFO filled at the configured rate, wear detection (proximity, ambient and skin levels) and the interrupt on GPIO 22. Samples are a pulse wave at the set rate (a fast rise, a slower fall with a dicrotic notch); in SpO2 mode the red and infrared LEDs differ in their ratio of pulse to level |
| Vibration motor | PWM channel 0: the model records each run (start, stop, duty) |
| PDMA, SDMA | PDMA: memory to UART and memory to memory. SDMA : the 2D copy/fill channels 1-4 and the LCD stream on channel 0, with completion IRQs |
| GPU | `vglite.py`: the VG-Lite command stream (state writes, rectangle draws), filled vector paths (lines and Bezier curves, non-zero and even-odd fill, 4x4 anti-aliasing: arcs, rings, rounded cards), solid fills and image blits through the inverse matrix (rotation and scaling, as for clock hands) in the formats the firmware uses (RGB565, ARGB8565, ARGB8888, A4/A8 and others), the ten hardware blend modes. Register meanings come from running and disassembling the driver library itself. |
| Display engine | `de.py`: three layers in every format the driver uses (RGB565, ARGB8888, ARGB8565, ARGB6666, A1-A8 glyph masks, CLUT indices), per-pixel blending with plane alpha, scaling, layer rotation, color fill, write-back to memory or feed to the LCD, the rotation unit's fast clear |
| LCD | QSPI command and frame path to a 466x466 panel (CASET/RASET windows), tearing-effect pulses at 55 Hz on the TE GPIO; the CO5300's sleep, display on/off and brightness commands, and its status registers for the driver's ESD check |
| JPEG decoder | the hardware decoder (`jpeg_hw`): the SDMA input stream is traced back to its JPEG file and decoded with Pillow, then written out as RGB565 or RGB888 through the output channel, including the SRAM bounce buffer used for PSRAM targets |
| Bluetooth controller | `btc.py`: the second CPU's side of the shared-RAM ring buffers; answers `MSG_BT_HCI_BUF` and every HCI command, records advertising data. No radio. |
| I2C, touch | I2C controllers with a CST820 touch model (`--touch`, `--swipe`), GPIO interrupts |
| Side button | the PMU ON/OFF key (`--button`): the pressed bit the driver polls, short and long press pending bits and the PMU interrupt |
| Crown rotation | the MT3511 optical sensor on I2C2 (`--scroll`): motion registers with 12-bit deltas and the motion interrupt on GPIO 58 |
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
CMF adds one partition the SDK does not have: its settings store
(`data_storage_*`), file id 249 on NAND, at least 0x158000 bytes. Without it
every boot falls back to default settings and runs a factory recovery.
The firmware only needs the table to be self-consistent, with one constraint
from the stock sdfs driver: `fw0_sdfs` must sit inside the 4 MiB XIP window
that starts at `fw0_sys`, or the Bluetooth tables never load. The emulator
never writes anything back to a watch.

## Next steps

1. The Claude build should buzz on a button hold as it does on a long press (`test_claude.py` keeps this as an expected failure until it does).
2. Charger and battery: the charging screen, low-battery warnings.
3. A phone stand-in on the Bluetooth side, for pairing and for the agent link.
4. Speed: Python MMIO callbacks dominate in polling-heavy phases.
