# Flashing `build/claude.bin` to the CMF Watch Pro 2 — step by step

This is the detailed procedure for putting the Claude build on a real watch.
Read it to the end **before** you start. The important thing to know up front:

> **There is no one-click way to flash custom firmware to this watch yet.**
> The official CMF / Nothing X app only accepts firmware that Nothing has
> signed, and the watch's own Bluetooth update channel requires an
> authenticated, encrypted session that only the official app knows how to set
> up. So the real work is *getting an upload path that the watch will accept*.
> Everything below is about that.

The firmware itself is ready and checked (see `flash-safety.md`): `build/claude.bin`
is byte-for-byte stock except 19 bytes of the app, it boots cleanly in the
emulator, and it passes the full feature suite. The blocker is the delivery, not
the image.

---

## Part A — Pre-flight (do this regardless of path)

These steps don't touch the watch. Do all of them first.

### A1. Confirm the watch's current firmware version

On your phone, in the **Nothing X** (or CMF Watch) app:
**Devices → your Watch Pro 2 → About / Firmware**. Write the version down.

Why: the repo was built against **`1.00_2408181820`**. If your watch reports a
*newer* build, the Claude patch's hook addresses may have moved, and flashing it
could land on the wrong code. If it's newer, tell me the version and I'll re-check
the patch against it before you flash anything.

### A2. Back up the stock firmware (your rollback image)

You already have `original.bin` in the repo — that is the official
`1.00_2408181820` package, and it's your rollback image. Keep a copy somewhere
off this machine (the container is wiped between sessions). If your watch is on a
different version, also get *that* version's official package if you can, so you
can roll back to exactly what you have now.

### A3. Verify the candidate image one more time

```bash
cd cmf-watch-firmware
python3 tools/actfw.py verify build/claude.bin --ref original.bin   # must PASS
python3 emulator/leopard_emu.py build/claude.bin --expect "Booting Zephyr OS"
pytest emulator/tests -n 4 --firmware build/claude.bin               # must pass
```

All three must pass. `verify --ref` also enforces that no partition grew past its
stock size, so a modified image can't spill into the next partition.

### A4. Charge the watch to 60%+ and keep it on the charger during the flash

A flash interrupted by a dead battery is the single most likely way to brick it.

---

## Part B — Choosing a flash path

Three ways to get the image onto the watch. They are **not** equally easy.

| Path | What it needs | Risk | Reversible without opening the watch? |
|---|---|---|---|
| **B1. Gadgetbridge (BLE)** | A locally-built, modified Gadgetbridge APK | Low–medium | Yes (re-flash stock the same way) |
| **B2. Custom flasher app (BLE)** | Re-implementing CMF's pairing + session crypto | Medium, lots of work | Yes |
| **B3. Hardware (ADFU / USB / SWD)** | Opening the watch, a USB/UART or SWD probe | Higher (physical) | Yes, and it's the recovery path if B1/B2 brick it |

**Recommended: B1 (Gadgetbridge).** Gadgetbridge has already reverse-engineered
CMF's Bluetooth pairing and authentication, which is the hard part. Its CMF
firmware-update code exists but is **disabled** in release builds, so you build a
version with it enabled. B2 is the same work from scratch and isn't worth it. B3
is your safety net, not your first move.

Why not the official app: it validates a Nothing signature on the package and
rejects anything else, so `build/claude.bin` won't install through it. There's no
flag to turn that off.

---

## Part C — Path B1: flashing with Gadgetbridge (recommended)

> Status: this is the documented community route, but **I have not run it against
> a real watch** — I don't have the hardware. Treat C5 (the actual flash) as the
> first *unproven* step and stop at the first thing that doesn't match.

### C1. Un-pair the official app first

Gadgetbridge and Nothing X can't both own the Bluetooth connection. In Nothing X,
remove / forget the watch (or at least turn Bluetooth off for that app). You can
re-pair the official app later to roll back.

### C2. Install Gadgetbridge and confirm your watch is supported

Install Gadgetbridge (the main build, from its F-Droid repo or Codeberg). Pair the
watch in Gadgetbridge. Confirm it connects and syncs (steps, time). Gadgetbridge
lists the Watch Pro 2 as supported for day-to-day sync; firmware update is the
part that's switched off.

### C3. Build a Gadgetbridge APK with CMF firmware update enabled

The firmware-install handler for CMF watches is disabled because Gadgetbridge
can't read the version string out of an arbitrary firmware file and refuses to
flash without a version check. You enable it in a local build:

1. Clone Gadgetbridge's source (Codeberg: `Freeyourgadget/Gadgetbridge`).
2. Find the CMF Watch Pro device code under
   `app/src/main/java/.../service/devices/cmfwatchpro/` and the coordinator under
   `.../devices/cmfwatchpro/`.
3. In the firmware-install handler, the version check / "disabled" guard is the
   bit to change. The upstream note says it "requires the firmware version to be
   changed manually in the code" — i.e. hard-code the version so it stops
   refusing. Our package's version name is **`1.00_2408181820`** (in `ota.xml`).
4. Build the debug APK and install it.

I couldn't fetch the exact file/line from here (the container's network blocks
Codeberg). When you're ready, allow `codeberg.org` for this session and I'll pull
the exact handler, tell you the precise lines to change, and confirm whether the
coordinator even wires firmware-update up for the Pro **2** (model D398) versus
the original Watch Pro — that's worth checking before you build.

### C4. Point Gadgetbridge at `build/claude.bin`

Copy `build/claude.bin` to the phone. In Gadgetbridge, use the firmware/file
install action and pick it. Gadgetbridge recognises the Nothing/CMF OTA container
and sends it over the watch's update channel, handling the pairing/session crypto
for you (that's the whole reason to use it).

### C5. Flash and watch the progress

- Keep the watch on the charger and the phone close.
- The watch shows an update/progress UI. **Do not** touch either device until it
  finishes and reboots on its own.
- The firmware is staged to a temporary area, verified, then copied over the app,
  and the watch reboots. If power is lost mid-copy, the next boot resumes from the
  staged copy (see `flash-safety.md`, "What protects the watch").

### C6. Verify the Claude build is running

After it reboots to the watch face:

- Everything should look and work exactly as before (that's by design — only a
  long-press behaviour changed).
- **Long-press the watch face** (or hold the side button ~0.5–2 s on the face):
  it should open the Voice Assistant, which is the hook that will hand over to
  Claude on the phone. On stock, a long-press opens the face picker instead — so
  the face picker *not* appearing, and Voice Assistant appearing, is your proof
  the patch is live.

---

## Part D — Rolling back to stock

Same path, stock image:

1. In Gadgetbridge, install **`original.bin`** the same way you installed the
   Claude build. The stock OTA accepts an equal-or-older version (the firmware
   runs its update service with version-control off), so this is allowed.
2. Reboot; long-press the face — the **face picker** should come back, confirming
   stock behaviour.
3. If you want the official app back, re-pair Nothing X. If it offers its own
   official update, that also replaces the app.

Your settings, pairing data, downloaded watch faces and health history are **not**
touched by any of this — the update only writes the app and its resources, never
the data partitions (see `flash-safety.md`, point 1).

---

## Part E — If the watch won't boot (recovery)

This is why B3 exists. If a flash leaves the watch stuck:

1. **Try re-flashing** first. A staged, interrupted copy usually resumes or can be
   re-sent over BLE if the watch still reaches its update service.
2. If BLE is dead, the recovery is **hardware ADFU / USB download mode or SWD**.
   The boot ROM has USB/UART download launchers, and SWD is available on pads that
   share the UART0 lines. Both need the back of the watch open and a probe. We
   don't yet know CMF's exact ADFU entry (which pads, which key combo) — that's an
   open item, and I'd want it pinned down *before* a first flash, not after.

Because the hardware recovery path is still unverified on this specific watch,
**the honest risk statement is: a bad flash could require opening the watch to
recover, and we haven't proven that recovery yet.** You said this isn't your only
watch — good, because that's the right stance until B1 is proven once.

---

## What I'd suggest as the actual next move

1. **You:** get me the firmware version from A1. If it's not `1.00_2408181820`,
   I re-check the patch before anything else.
2. **Me (with `codeberg.org` allowed for a session):** pull Gadgetbridge's CMF
   firmware-install code, confirm it covers the Pro 2 (D398), and write out the
   exact lines to change in C3 — or tell you if it doesn't support the Pro 2 and
   B3 (hardware) is really the only path.
3. **Then** decide: build the Gadgetbridge APK (C3) and do a *dry run* that sends
   stock `original.bin` to the watch first — a no-op reflash that proves the whole
   pipeline works before the Claude build ever goes on. If the stock reflash
   succeeds and the watch is fine, flashing `build/claude.bin` is the same motion.

That dry-run-with-stock step is the single best way to de-risk this: it exercises
every part of the flash with an image that can't change the watch's behaviour.
