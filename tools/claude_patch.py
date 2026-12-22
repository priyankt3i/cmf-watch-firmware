#!/usr/bin/env python3
"""claude_patch.py: add the Claude entry points to the stock firmware.

Patches the stock CMF Watch Pro 2 app (1.00_2408181820) so that on the watch
face:

  - a long press on the screen opens Voice Assistant (view 207) instead of the
    face picker (view 17). It still buzzes as before. The face picker stays in
    Settings > Watch face settings.
  - holding the side button for 0.5-2 s and releasing opens Voice Assistant.
    A short press still opens the app list, and holding 2 s or more still opens
    the power menu.

Voice Assistant is the stock feature that asks the paired phone to start its
assistant over Bluetooth hands-free (AT+BVRA), using the watch's microphone
and speaker. With Claude set as the phone's assistant, these are the Claude
entry points. Everything else in the firmware is unchanged.

    python3 tools/claude_patch.py original.bin build/claude.bin
    python3 tools/claude_patch.py --check build/claude.bin     # which patches an image has

Every patch site is checked against the stock bytes first, so the tool
refuses any other build rather than patching the wrong code. The output is
verified with actfw (checksums, board name, partition sizes) and should be run
through the emulator's feature tests before it goes near a watch:

    pytest emulator/tests -n 4 --firmware build/claude.bin
"""

import argparse
import os
import shutil
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import actfw  # noqa: E402

BASE = 0x10000000           # app.bin file offset 0 (the ACTH header) is linked here
STOCK_VERSION = "1.00_2408181820"


def thumb(*halfwords):
    return b"".join(struct.pack("<H", h) for h in halfwords)


# (address, stock bytes, patched bytes, what it does)
PATCHES = [
    # "clocksel view enter" (0x100ae440), the face's long-press handler: buzz
    # (ux2sys setting 38 = 6), then view_jump(17, 0). Jump to 207 instead.
    (0x100ae46e, thumb(0x2011), thumb(0x20CF),
     "face long press: view_jump(17) -> view_jump(207)  [movs r0, #17 -> #207]"),

    # _launcher_key_event_handle: the long-press shortcut of key 0x36 (a key
    # this one-button watch does not have) compares against 0x10000036. Make
    # it match the side button's long-press release, 0x02000001, instead...
    (0x1005B238, struct.pack("<I", 0x10000036), struct.pack("<I", 0x02000001),
     "launcher key handler: shortcut key 0x10000036 -> button long-press release 0x02000001"),

    # ...and in place of reading key 0x36's shortcut setting:
    #     cmp  r4, #16        ; focused view is the watch face?
    #     bne  0x1005b0c4     ; no: carry on as for any other key (does nothing)
    #     b    0x1005b104     ; yes: the stock "Voice Assistant" shortcut,
    #     nop                 ;      view_jump(207, 0)
    (0x1005B0F4, thumb(0x2204, 0x4641, 0x208E, 0xE7E1), thumb(0x2C10, 0xD1E5, 0xE004, 0xBF00),
     "launcher key handler: on the face, button long-press release -> Voice Assistant (207)"),
]


def state(app):
    """'stock', 'patched' or 'unknown' for each patch site of an app.bin."""
    out = []
    for addr, old, new, _ in PATCHES:
        cur = app[addr - BASE:addr - BASE + len(old)]
        out.append("stock" if cur == old else "patched" if cur == new else "unknown")
    return out


def is_patched(app):
    return all(s == "patched" for s in state(app))


def patch_app(app):
    sites = state(app)
    if "unknown" in sites:
        bad = [hex(p[0]) for p, s in zip(PATCHES, sites) if s == "unknown"]
        raise SystemExit("app.bin is not the stock %s build: unexpected bytes at %s" % (STOCK_VERSION, ", ".join(bad)))
    app = bytearray(app)
    for addr, old, new, what in PATCHES:
        app[addr - BASE:addr - BASE + len(new)] = new
        print("  0x%08x  %s -> %s  %s" % (addr, old.hex(), new.hex(), what))
    return bytes(actfw.acth_fix(bytes(app)))


def read_app(path):
    """app.bin from an OTA package, an unpack directory or a bare app.bin."""
    if os.path.isdir(path):
        return open(os.path.join(path, "TEMP", "app.bin"), "rb").read()
    data = open(path, "rb").read()
    if data[:4] != b"AOTA":
        return data
    for e in actfw.aota_parse(data)["entries"]:
        if e["name"] == "TEMP.bin":
            raw, _, _ = actfw.lzma_unchunk(e["data"], e["data"].find(b"LZMA"))
            for f in actfw.aota_parse(raw)["entries"]:
                if f["name"] == "app.bin":
                    return f["data"]
    raise SystemExit("no app.bin in %s" % path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src", help="stock OTA package (original.bin)")
    ap.add_argument("out", nargs="?", help="patched OTA package to write")
    ap.add_argument("--version-name", default="1.00_claude01",
                    help="version name shown in Settings (default 1.00_claude01)")
    ap.add_argument("--check", action="store_true", help="only report which patches src has")
    a = ap.parse_args(argv)

    if a.check:
        app = read_app(a.src)
        for (addr, _, _, what), s in zip(PATCHES, state(app)):
            print("  %-8s 0x%08x  %s" % (s, addr, what))
        return 0 if is_patched(app) else 1
    if not a.out:
        ap.error("give an output file")

    tmp = tempfile.mkdtemp(prefix="claude_patch_")
    try:
        actfw.unpack(a.src, tmp)
        app_path = os.path.join(tmp, "TEMP", "app.bin")
        app = open(app_path, "rb").read()
        print("patching %s:" % app_path.replace(tmp, os.path.basename(a.src)))
        open(app_path, "wb").write(patch_app(app))
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        actfw.pack(tmp, a.out, version_name=a.version_name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    errors = actfw.verify(a.out, ref=a.src)
    if errors:
        print("%s FAILED verification: do not flash it" % a.out)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
