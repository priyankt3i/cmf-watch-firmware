# Flashing a modified firmware without bricking the watch

This plan is based on the Actions SDK bootloader and recovery source
(`bootloader/soc/arm/actions/leopard/boot/soc_boot_priv.c`,
`bootloader/application/recovery/src/main.c`). It has **not yet been checked on a
real CMF Watch Pro 2**. Do the hardware steps in order, and stop at the first
surprise.

## What protects the watch

1. **OTA never rewrites the boot chain.** The bootloader and recovery
   partitions have `enable_ota=false`, so a bad update package cannot overwrite
   the code that boots the watch.
2. **The device rejects packages for another board.** The OTA code checks the
   board name (`jx402_01_3089c`, `ota_upgrade.c`). `actfw verify` checks it too.
3. **The bootloader checks the app before it runs it** (`app_image_check`):
   ACTH magic, header and body checksums, and a reset vector inside the image.
   An image that fails these checks is not started. Boot falls back to OTA
   mode and then to ADFU (USB/UART download mode).
4. **The stock image is not signed** (`flags = 0`, no TLV), so a modified image
   only needs correct checksums. `actfw pack` fixes them automatically.

## What does not protect the watch

An image that passes the checks but **crashes or hangs at runtime** will be
started on every boot. The ways out of that state are:

- ADFU mode, entered by key or by the UART TX/RX pins at power-up (`check_adfu()`
  in recovery). We don't yet know which key, or whether the CMF bootloader keeps
  this path.
- SWD. On this SoC, SWDIO and SWDCLK share the UART0 RX/TX pads, according to the
  SDK README. This needs the back opened and a debug probe.

That is why every image runs in `emulator/leopard_emu.py` before it goes near a watch.

## Test ladder

| Step | Image | Purpose | Gate to the next step |
|---|---|---|---|
| 0 | stock `original.bin` | emulator baseline | boots to `ui_service` in the emulator ✅ |
| 1 | `actfw unpack` + `pack` of stock (byte-identical) | proves the toolchain on the device: the OTA install path, with zero code change | the watch updates and works as before |
| 2 | stock with only the version name changed | proves a *re-packed* package is accepted | the version name shows in settings |
| 3 | stock app with one harmless code patch (e.g. a changed string) | proves a modified app passes the bootloader | the patched string is visible |
| 4 | `build/claude.bin` from `tools/claude_patch.py` (long press / button hold opens Voice Assistant) | the real feature | long press on the face opens Voice Assistant; the rest as stock |

Before each hardware step:

```
python3 tools/actfw.py verify  candidate.bin --ref original.bin   # must PASS
python3 emulator/leopard_emu.py candidate.bin --expect "Booting Zephyr OS"
pytest emulator/tests -n 4 --firmware candidate.bin                # must pass
```

Keep every partition at or below its stock size (`verify --ref` enforces this):
CMF's flash layout is not public, so a larger partition could spill into the
next one.
