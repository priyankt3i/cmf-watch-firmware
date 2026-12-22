# Plan: a Claude agent on the CMF Watch Pro 2

Goal: keep every stock watch feature, and add a Claude agent. A long press on
the watch face or on the button opens it, and it can do what a Meta Muse
Charm-style assistant does (voice questions, notes, reminders, proactive nudges).
It can also control the watch's own features.

## Constraints from the hardware

- The SoC is an Actions ATS3089C (Cortex-M33, Zephyr 2.7, LVGL), with Bluetooth
  only. No Wi-Fi, no cellular and no camera. All network access goes through the
  paired phone.
- It has a microphone and speaker, supports HFP/SCO voice and voice-assistant
  triggering (`AT+BVRA`), ANCS notifications and quick replies. These already
  exist in the stock firmware.

## Architecture

```
 watch (patched stock firmware)                 phone (companion app)                cloud
 ┌──────────────────────────────┐   BLE GATT    ┌─────────────────────────┐   HTTPS   ┌────────────┐
 │ long press → Claude overlay  │◄────────────► │ bridge service          │◄────────► │ Claude API │
 │  (LVGL screen, mic button)   │   HFP/SCO     │  speech-to-text         │           │ (agent,    │
 │ voice capture / playback     │◄────────────► │  text-to-speech         │           │  tools)    │
 │ watch-control command handler│               │  tool runner            │           └────────────┘
 └──────────────────────────────┘               └─────────────────────────┘
```

- **Trigger:** hook the watch face's `LV_EVENT_LONG_PRESSED` handler and the
  long-press dispatch of the key, in the stock `ui_view` / `view_manager` code.
  The firmware is the SDK's `bt_watch` application customised by the ODM ("JX").
  The hook points are found by matching stock functions against an SDK build
  with symbols.
- **Overlay:** a small LVGL screen added to the image, placed in space reclaimed
  from unused features or loaded into PSRAM from a resource partition.
- **Agent:** runs on the phone. The watch is the microphone, speaker, screen
  and actuator.
- **Watch control:** the agent's tools map to watch actions in two ways:
  - commands the phone already sends to the watch over CMF's BLE protocol
    (alarms, reminders, find-my-phone, settings, and so on)
  - new commands handled by the overlay module, which calls stock functions
    directly (brightness, timers, workout start, and so on), using addresses
    recovered by function matching

## Work order

1. ✅ Firmware container formats fully decoded, byte-identical repack (`tools/actfw.py`).
2. ✅ Emulator that boots the stock image to the UI service (`emulator/`).
3. Emulator: SPI-NAND resources, display capture, touch and key injection.
4. Recover symbols in the stock image (function matching against an SDK
   `bt_watch` build), and find the long-press hook points.
5. Minimal patch: a long press opens a "Hello from Claude" overlay. Emulator first,
   then the test ladder in `flash-safety.md`.
6. Phone bridge and agent tools.
