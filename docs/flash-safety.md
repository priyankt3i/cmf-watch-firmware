# Flashing a modified firmware without bricking the watch

This plan is based on the Actions SDK bootloader and OTA source
(`bootloader/soc/arm/actions/leopard/boot/soc_boot_priv.c`,
`bootloader/application/recovery/src/main.c`, `framework/ota/libota/ota_upgrade.c`)
and on the stock firmware run in the emulator. It has **not yet been checked on a
real CMF Watch Pro 2**. CMF's bootloader is not in the update package, so the
boot-side points below come from the SDK reference, not from CMF's own code. Do the
hardware steps in order, and stop at the first surprise.

## Where the firmware lives

There is no EEPROM. The stock firmware drives two flash chips and a PSRAM. Which
chip each update file goes to comes from the package (`storage_id` 0 or 2 in
`ota.xml`); where the boot code and NVRAM sit follows the SDK reference layout.

| Chip | Holds | Written by an update? |
|---|---|---|
| SPI NOR (runs code in place) | bootloader, boot parameters, recovery, the app (`fw0_sys`), its `sdfs`, NVRAM settings | only the app and its `sdfs`, copied from the staging area |
| SPI NAND (`libspinand` FTL) | pictures (`res_a`, `res_e`), fonts, `sdfs_k`, the update staging area (`fw0_temp`), user data, health records | resources in place; the new app into `fw0_temp` |
| PSRAM | RAM | no |

Flash is erased in blocks before it is written, so a write that is cut off leaves a
block half old, half erased. A handful of updates is nowhere near its erase-cycle limit.

## What protects the watch

1. **OTA never rewrites the boot chain or your data.** The update package lists
   only `fw0_temp` (app + sdfs), `res_a`, `font`, `res_e` and `sdfs_k`. The
   bootloader, boot parameters, recovery, NVRAM (pairing, settings) and user data
   are not in it. `build/claude.bin` has the same list; every file in it is
   byte-identical to stock except 19 bytes of `app.bin` (the three patches and
   the header checksums).
2. **The device rejects packages for another board.** The OTA code checks the
   board name (`jx402_01_3089c`, `ota_upgrade.c`). `actfw verify` checks it too.
3. **The new app is staged, checked, then copied.** The running app writes the new
   app into `fw0_temp` on the NAND and keeps running from the old one. Every file is
   CRC-checked after it is written. Only a complete, verified package marks the
   update pending; the recovery stage then re-checks the whole staging area and copies
   it over `fw0_sys`. Progress is kept in a breakpoint record, so power lost during
   the copy resumes it from the intact staged copy on the next boot.
4. **The bootloader checks the app before it runs it** (`app_image_check`):
   ACTH magic, header and body checksums, and a reset vector inside the image.
5. **The stock image is not signed** (`flags = 0`, no TLV), so a modified image
   only needs correct checksums. `actfw pack` fixes them automatically.
6. **Downgrades are allowed.** The stock app starts its OTA service with
   `no_version_control` set (read from the running stock firmware in the emulator:
   flags `use_recovery | no_version_control | erase_part_for_upg`), so it accepts
   an older or equal version. This is what makes rolling back to stock possible.

## What does not protect the watch

- **There is no second app slot.** Once the copy finishes the old app is gone.
  Rolling back means flashing stock again over Bluetooth, which needs the new app
  to boot far enough to run Bluetooth and the update service.
- **Resources are written in place**, not staged. If an update stops while
  `res_a`, `font` or `res_e` is being written, those are damaged until the update
  is resumed or redone. In the emulator, stock with all four resource partitions
  erased still boots without a crash, starts BLE advertising and the update
  service, but cannot draw the watch face. So the watch should stay flashable;
  its screen may not work until the update completes.
- **An app that passes the checks but crashes or hangs at boot** is started on
  every boot. In the SDK reference, a boot failure goes to an OTA stage
  (`ota_main`) that only loops, so it does **not** fall back to ADFU by itself.
  The ways out are then:
  - ADFU (USB/UART download mode). The boot ROM has UART and ADFU launchers (the
    firmware calls them through the ROM table), and the SDK recovery checks a key
    or UART TX/RX pins at power-up (`check_adfu()`; both off on the reference
    3089C board). We don't know if CMF's charging pins carry USB or UART data, or
    how CMF enters ADFU.
  - SWD. On this SoC, SWDIO and SWDCLK share the UART0 RX/TX pads, according to the
    SDK README. This needs the back opened and a debug probe.

That is why every image runs in `emulator/leopard_emu.py` before it goes near a
watch. For `build/claude.bin`, boot plus a normal-use session (app list, crown,
swipes, quick settings, a tap) gave a console log identical to stock line for line
(3,425 lines) and an identical screen; the patched instructions never ran until a
long press or button hold.

## Rolling back

1. Flash `original.bin` (the official package) with the same tool. Allowed by
   point 6; settings and pairing are untouched (point 1).
2. If Nothing X offers its official update, that also replaces the app. Unconfirmed
   whether it does for a watch reporting a non-stock version name.
3. Hardware: ADFU or SWD, as above. Unconfirmed on this watch.

Check the firmware version the watch reports in Nothing X before step 1 of the
ladder. If it is newer than `1.00_2408181820`, step 1 is a downgrade, not a
no-change update.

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
