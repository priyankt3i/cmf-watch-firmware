#!/usr/bin/env python3
"""actfw - unpack, repack and verify Actions ATS30xx ("leopard") OTA firmware.

Built for the CMF Watch Pro 2 (board jx402_01_3089c, Actions ATS3089C), but the
formats are the generic ones produced by the Actions Zephyr SDK
(https://github.com/lvgl/lv_port_actions_technology):

  zephyr/tools/build_ota_image.py   -> "AOTA" container, "LZMA" chunking, TEMP.bin
  zephyr/tools/pack_app_image.py    -> "ACTH" app image header and checksums
  bootloader/soc/arm/actions/leopard/boot/soc_boot_priv.c -> what the bootloader checks

Layout of a watch OTA file (original.bin):

  AOTA (outer)
    ota.xml                    partition list, sizes, CRC32s
    TEMP.bin                   LZMA chunks (2 MiB blocks) of an inner AOTA:
        ota.xml
        app.bin                ACTH header + Cortex-M33 Zephyr image, runs at 0x10000000
        sdfs.bin
    res.bin, fonts.bin, res_e.bin, sdfs_k.bin   LZMA chunks (32 KiB blocks)
  trailer (outside AOTA)       "AGPS" block, firmware for the GNSS chip; kept as-is

Commands:
  actfw.py unpack  <ota.bin> <outdir>         split everything into editable files
  actfw.py pack    <outdir>  <new-ota.bin>    rebuild with fresh checksums
  actfw.py verify  <ota.bin> [--ref stock.bin]  run every check the watch runs, and more
  actfw.py fix-app <app.bin>                  recompute ACTH checksums in place
  actfw.py info    <app.bin>                  print the ACTH header and vector table

Only the Python standard library is used.
"""

import argparse
import array
import json
import lzma
import os
import re
import struct
import sys
import zlib

# ---------------------------------------------------------------------------
# Constants (all from the Actions SDK sources named above)
# ---------------------------------------------------------------------------

AOTA_MAGIC = b"AOTA"
AOTA_HDR_FMT = "<4sIHHHHHHII36x"  # magic, hdr_crc, ver, hdr_size, cnt, flag, dir_off, data_off, data_end, data_crc
AOTA_DIR_OFFSET = 0x200
AOTA_DATA_OFFSET = 0x400
AOTA_DIR_ENTRY = "<12s4xII4xI"  # name, offset, length, crc32
AOTA_VERSION = 0x0100

LZMA_MAGIC = b"LZMA"
LZMA_HDR_FMT = "<4sIII"  # magic, hdr_size(16), compressed_len, original_len

ACTH_MAGIC0 = 0x48544341  # "ACTH"
ACTH_MAGIC1 = 0x41435448  # "HTCA"
ACTH_FMT = "<III8sIIIIHHHHI"  # magic0, magic1, load, name, entry, img_size, img_chk, hdr_chk, hdr_size, ptlv, tlv, ver, flags
ACTH_F_ENCRYPTED = 0x04
APP_RUN_ADDR = 0x10000000  # bootloader maps app.bin (header included) here

# Cortex-M33 RAM windows seen on leopard (internal SRAM + PSRAM aliases)
RAM_WINDOWS = [(0x2FF00000, 0x30000000), (0x30000000, 0x40000000), (0x20000000, 0x30000000)]


class FwError(Exception):
    pass


def crc32(b):
    return zlib.crc32(b) & 0xFFFFFFFF


def sum32(b):
    if len(b) % 4:
        b = b + b"\0" * (4 - len(b) % 4)
    return sum(array.array("I", b)) & 0xFFFFFFFF


def pad512(n):
    return (512 - n % 512) % 512


# ---------------------------------------------------------------------------
# AOTA container
# ---------------------------------------------------------------------------

def aota_parse(data):
    if data[:4] != AOTA_MAGIC:
        raise FwError("not an AOTA image (magic %r)" % data[:4])
    (magic, hdr_crc, ver, hdr_size, cnt, flag, dir_off, data_off,
     data_end, data_crc) = struct.unpack(AOTA_HDR_FMT, data[:64])
    entries = []
    for i in range(cnt):
        o = dir_off + i * 32
        name, off, length, crc = struct.unpack(AOTA_DIR_ENTRY, data[o:o + 32])
        entries.append({
            "name": name.rstrip(b"\0").decode(),
            "offset": off, "length": length, "crc": crc,
            "data": data[off:off + length],
        })
    dir_bytes = data[dir_off:dir_off + cnt * 32]
    dir_bytes += b"\0" * pad512(len(dir_bytes))
    return {
        "hdr_crc": hdr_crc, "version": ver, "hdr_size": hdr_size, "flag": flag,
        "dir_off": dir_off, "data_off": data_off, "data_end": data_end, "data_crc": data_crc,
        "version_area": data[64:dir_off],
        "entries": entries,
        "calc_hdr_crc": crc32(data[8:dir_off] + dir_bytes),
        "calc_data_crc": crc32(data[data_off:data_end]),
        "size": len(data),
    }


def aota_build(files, version_area):
    """files: list of (name, bytes). Mirrors build_ota_image.py ota_fw.pack()."""
    if len(version_area) != AOTA_DIR_OFFSET - 64:
        raise FwError("version area must be %d bytes" % (AOTA_DIR_OFFSET - 64))
    file_data = bytearray()
    dir_data = bytearray()
    off = AOTA_DATA_OFFSET
    for name, blob in files:
        nb = name.encode()
        if len(nb) > 12:
            raise FwError("file name too long for AOTA: %s" % name)
        dir_data += struct.pack(AOTA_DIR_ENTRY, nb, off, len(blob), crc32(blob))
        p = pad512(len(blob))
        file_data += blob + b"\0" * p
        off += len(blob) + p
    dir_data += b"\0" * pad512(len(dir_data))
    head = struct.pack(AOTA_HDR_FMT, AOTA_MAGIC, 0, AOTA_VERSION, AOTA_DATA_OFFSET,
                       len(files), 0, AOTA_DIR_OFFSET, AOTA_DATA_OFFSET, off, crc32(file_data))
    head += version_area
    hcrc = crc32(head[8:] + dir_data)
    head = head[:4] + struct.pack("<I", hcrc) + head[8:]
    return bytes(head + dir_data + file_data)


def version_area_parse(va):
    name, board, code, res = struct.unpack("<32s24s4xIxI", va[:69])
    return {"version_name": name.rstrip(b"\0").decode(errors="replace"),
            "board_name": board.rstrip(b"\0").decode(errors="replace"),
            "version_code": code, "version_res": res}


def version_area_set(va, version_name=None, version_code=None):
    va = bytearray(va)
    if version_name is not None:
        nb = version_name.encode()
        if len(nb) >= 32:
            raise FwError("version name too long")
        va[0:32] = nb + b"\0" * (32 - len(nb))
    if version_code is not None:
        va[60:64] = struct.pack("<I", version_code)
    return bytes(va)


# ---------------------------------------------------------------------------
# LZMA chunking ("LZMA" 16-byte header + xz stream, repeated)
# ---------------------------------------------------------------------------

def is_lzma_chunked(b):
    return len(b) >= 16 and b[:4] == LZMA_MAGIC and struct.unpack("<I", b[4:8])[0] == 16


def lzma_unchunk(b, start=0):
    """Return (raw_bytes, block_size, prefix_bytes)."""
    out = bytearray()
    p = start
    block = None
    while p < len(b):
        magic, hs, clen, olen = struct.unpack(LZMA_HDR_FMT, b[p:p + 16])
        if magic != LZMA_MAGIC or hs != 16:
            raise FwError("bad LZMA chunk header at 0x%x" % p)
        raw = lzma.decompress(b[p + 16:p + 16 + clen], format=lzma.FORMAT_XZ)
        if len(raw) != olen:
            raise FwError("LZMA chunk at 0x%x: expected %d bytes, got %d" % (p, olen, len(raw)))
        if block is None:
            block = olen
        out += raw
        p += 16 + clen
    return bytes(out), block, b[:start]


def lzma_chunk(raw, block):
    """Mirrors build_ota_image.py __build_lzma_image (lzma.compress defaults)."""
    out = bytearray()
    for i in range(0, len(raw), block):
        piece = raw[i:i + block]
        xz = lzma.compress(piece)
        out += struct.pack(LZMA_HDR_FMT, LZMA_MAGIC, 16, len(xz), len(piece)) + xz
    return bytes(out)


# ---------------------------------------------------------------------------
# ota.xml
# ---------------------------------------------------------------------------

def xml_partitions(xml_text):
    parts = {}
    for m in re.finditer(r"<partition>(.*?)</partition>", xml_text, re.S):
        body = m.group(1)
        d = dict(re.findall(r"<(\w+)>([^<]*)</\1>", body))
        if "file_name" in d:
            parts[d["file_name"]] = d
    return parts


def xml_update(xml_text, fname, file_size, orig_size, checksum):
    def fix(m):
        body = m.group(0)
        if "<file_name>%s</file_name>" % fname not in body:
            return body
        body = re.sub(r"<file_size>[^<]*</file_size>", "<file_size>%s</file_size>" % hex(file_size), body)
        body = re.sub(r"<orig_size>[^<]*</orig_size>", "<orig_size>%s</orig_size>" % hex(orig_size), body)
        body = re.sub(r"<checksum>[^<]*</checksum>", "<checksum>%s</checksum>" % hex(checksum), body)
        return body
    return re.sub(r"<partition>.*?</partition>", fix, xml_text, flags=re.S)


def xml_set_version(xml_text, version_name=None, version_code=None):
    if version_name is not None:
        xml_text = re.sub(r"<version_name>[^<]*</version_name>",
                          "<version_name>%s</version_name>" % version_name, xml_text, count=1)
    if version_code is not None:
        xml_text = re.sub(r"<version_code>[^<]*</version_code>",
                          "<version_code>%s</version_code>" % hex(version_code), xml_text, count=1)
    return xml_text


# ---------------------------------------------------------------------------
# ACTH app image
# ---------------------------------------------------------------------------

def acth_parse(app):
    if len(app) < 0x208:
        raise FwError("app image too small")
    f = struct.unpack(ACTH_FMT, app[:48])
    keys = ["magic0", "magic1", "load_addr", "name", "entry", "img_size", "img_chksum",
            "hdr_chksum", "hdr_size", "ptlv_size", "tlv_size", "version", "flags"]
    h = dict(zip(keys, f))
    h["name"] = h["name"].rstrip(b"\0").decode(errors="replace")
    return h


def acth_check(app, code_max_len=None):
    """Re-implements app_image_check() from the leopard bootloader.

    Returns (ok, list_of_messages). code_max_len defaults to len(app) rounded up.
    """
    msgs = []
    ok = True
    h = acth_parse(app)
    if h["magic0"] != ACTH_MAGIC0 or h["magic1"] != ACTH_MAGIC1:
        return False, ["ACTH magic missing at offset 0 (only header-at-0 images are produced by this SDK lineage)"]
    hs = h["hdr_size"]
    sp, run = struct.unpack("<II", app[0x200:0x208])
    if code_max_len is None:
        code_max_len = (len(app) + 0xFFF) & ~0xFFF
    if not (APP_RUN_ADDR <= run <= APP_RUN_ADDR + code_max_len) or not (run & 1):
        ok = False
        msgs.append("reset vector 0x%08x outside 0x%08x..+0x%x or not Thumb (bootloader error -12)" % (run, APP_RUN_ADDR, code_max_len))
    if h["img_size"] > code_max_len:
        ok = False
        msgs.append("img_size 0x%x > code_max_len 0x%x (bootloader error -13)" % (h["img_size"], code_max_len))
    if sum32(app[:hs]) != 0xFFFFFFFF:
        ok = False
        msgs.append("header checksum wrong (bootloader error -14)")
    if h["flags"] & ACTH_F_ENCRYPTED:
        msgs.append("ENCRYPTED/signed flag set: bootloader will RSA-verify; this tool cannot sign")
        ok = False
    else:
        if (sum32(app[hs:hs + h["img_size"]]) + h["img_chksum"]) & 0xFFFFFFFF != 0xFFFFFFFF:
            ok = False
            msgs.append("image checksum wrong (bootloader error -15)")
    if hs + h["img_size"] > len(app):
        ok = False
        msgs.append("img_size runs past end of file")
    if not any(lo <= sp < hi for lo, hi in RAM_WINDOWS):
        msgs.append("warning: initial SP 0x%08x is not in a known RAM window" % sp)
    if h["entry"] != run:
        msgs.append("warning: header entry 0x%08x != reset vector 0x%08x" % (h["entry"], run))
    if ok:
        msgs.append("ACTH ok: entry=0x%08x sp=0x%08x img_size=0x%x" % (run, sp, h["img_size"]))
    return ok, msgs


def acth_fix(app):
    """Recompute ACTH sizes/checksums exactly like pack_app_image.py (header-at-0 variant)."""
    app = bytearray(app)
    if len(app) % 4:
        app += b"\0" * (4 - len(app) % 4)
    h = acth_parse(app)
    if h["magic0"] != ACTH_MAGIC0 or h["magic1"] != ACTH_MAGIC1:
        raise FwError("no ACTH header at offset 0")
    hs = h["hdr_size"] or 0x200
    run = struct.unpack("<I", app[0x204:0x208])[0]
    struct.pack_into("<I", app, 0x08, run)
    struct.pack_into("<I", app, 0x14, run)
    # Stock images declare img_size = len(file) - header, except for a small
    # trailer the vendor tooling appends; keep the declared size if it is
    # already consistent, otherwise cover the whole file.
    if not (0 < h["img_size"] <= len(app) - hs):
        struct.pack_into("<I", app, 0x18, len(app) - hs)
    img_size = struct.unpack("<I", app[0x18:0x1C])[0]
    struct.pack_into("<I", app, 0x1C, (0xFFFFFFFF - sum32(bytes(app[hs:hs + img_size]))) & 0xFFFFFFFF)
    struct.pack_into("<I", app, 0x20, 0)
    struct.pack_into("<I", app, 0x20, (0xFFFFFFFF - sum32(bytes(app[:hs]))) & 0xFFFFFFFF)
    return bytes(app)


# ---------------------------------------------------------------------------
# High level: unpack / pack / verify
# ---------------------------------------------------------------------------

def unpack(ota_path, outdir):
    data = open(ota_path, "rb").read()
    outer = aota_parse(data)
    os.makedirs(outdir, exist_ok=True)
    manifest = {"source": os.path.basename(ota_path), "size": len(data),
                "version_area": outer["version_area"].hex(),
                "version": version_area_parse(outer["version_area"]), "files": []}
    for e in outer["entries"]:
        rec = {"name": e["name"]}
        blob = e["data"]
        if e["name"] == "TEMP.bin":
            # optional ota_app.bin prefix, then LZMA chunks of an inner AOTA
            start = blob.find(LZMA_MAGIC)
            raw, block, prefix = lzma_unchunk(blob, start)
            inner = aota_parse(raw)
            rec.update(kind="temp", block=block, prefix_len=len(prefix),
                       version_area=inner["version_area"].hex(),
                       version=version_area_parse(inner["version_area"]),
                       files=[x["name"] for x in inner["entries"]])
            tdir = os.path.join(outdir, "TEMP")
            os.makedirs(tdir, exist_ok=True)
            for x in inner["entries"]:
                open(os.path.join(tdir, x["name"]), "wb").write(x["data"])
            if prefix:
                open(os.path.join(tdir, "_ota_app_prefix.bin"), "wb").write(prefix)
        elif is_lzma_chunked(blob):
            raw, block, _ = lzma_unchunk(blob)
            rec.update(kind="lzma", block=block)
            open(os.path.join(outdir, e["name"]), "wb").write(raw)
        else:
            rec.update(kind="raw")
            open(os.path.join(outdir, e["name"]), "wb").write(blob)
        manifest["files"].append(rec)
    if len(data) > outer["data_end"]:
        trailer = data[outer["data_end"]:]
        open(os.path.join(outdir, "_trailer.bin"), "wb").write(trailer)
        manifest["trailer"] = {"file": "_trailer.bin", "magic": trailer[:4].decode(errors="replace"),
                               "length": len(trailer), "crc32": "%08x" % crc32(trailer)}
    with open(os.path.join(outdir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
    return manifest


def pack(indir, out_path, version_name=None, version_code=None, fix_app=True, log=print):
    manifest = json.load(open(os.path.join(indir, "manifest.json")))
    xml = open(os.path.join(indir, "ota.xml"), "rb").read().decode()
    xml = xml_set_version(xml, version_name, version_code)
    va = version_area_set(bytes.fromhex(manifest["version_area"]), version_name, version_code)
    built = {}
    for rec in manifest["files"]:
        name = rec["name"]
        if rec["kind"] == "raw":
            continue  # ota.xml handled last
        if rec["kind"] == "temp":
            tdir = os.path.join(indir, "TEMP")
            ixml = open(os.path.join(tdir, "ota.xml"), "rb").read().decode()
            ixml = xml_set_version(ixml, version_name, version_code)
            inner_files = []
            for fn in rec["files"]:
                if fn == "ota.xml":
                    continue
                b = open(os.path.join(tdir, fn), "rb").read()
                if fn == "app.bin" and fix_app:
                    b2 = acth_fix(b)
                    if b2 != b:
                        log("  app.bin: ACTH checksums updated")
                    b = b2
                inner_files.append((fn, b))
                ixml = xml_update(ixml, fn, len(b), len(b), crc32(b))
            ordered = [("ota.xml", ixml.encode())] + inner_files
            ordered.sort(key=lambda t: rec["files"].index(t[0]))
            iva = version_area_set(bytes.fromhex(rec["version_area"]), version_name, version_code)
            inner = aota_build(ordered, iva)
            prefix = b""
            if rec.get("prefix_len"):
                prefix = open(os.path.join(tdir, "_ota_app_prefix.bin"), "rb").read()
            blob = prefix + lzma_chunk(inner, rec["block"])
            built[name] = blob
            xml = xml_update(xml, name, len(blob), len(blob), crc32(blob))
        else:
            raw = open(os.path.join(indir, name), "rb").read()
            blob = lzma_chunk(raw, rec["block"])
            built[name] = blob
            xml = xml_update(xml, name, len(blob), len(raw), crc32(raw))
    files = []
    for rec in manifest["files"]:
        if rec["name"] == "ota.xml":
            files.append(("ota.xml", xml.encode()))
        else:
            files.append((rec["name"], built[rec["name"]]))
    out = aota_build(files, va)
    if manifest.get("trailer"):
        out += open(os.path.join(indir, manifest["trailer"]["file"]), "rb").read()
    with open(out_path, "wb") as f:
        f.write(out)
    return out


def verify(path, ref=None, log=print):
    """Return number of errors."""
    errs = 0

    def bad(msg):
        nonlocal errs
        errs += 1
        log("  FAIL " + msg)

    def good(msg):
        log("  ok   " + msg)

    data = open(path, "rb").read()
    log("%s (%d bytes)" % (path, len(data)))
    outer = aota_parse(data)
    v = version_area_parse(outer["version_area"])
    log("  version %(version_name)s code=0x%(version_code)x board=%(board_name)s" % v)
    (good if outer["hdr_crc"] == outer["calc_hdr_crc"] else bad)("outer header CRC")
    (good if outer["data_crc"] == outer["calc_data_crc"] else bad)("outer data CRC")
    if v["board_name"] != "jx402_01_3089c":
        bad("board name %r is not the CMF Watch Pro 2 board (jx402_01_3089c)" % v["board_name"])
    xml_text = None
    for e in outer["entries"]:
        (good if crc32(e["data"]) == e["crc"] else bad)("dir CRC %s" % e["name"])
        if e["name"] == "ota.xml":
            xml_text = e["data"].decode(errors="replace")
    parts = xml_partitions(xml_text or "")
    refsizes = {}
    if ref:
        r = aota_parse(open(ref, "rb").read())
        for e in r["entries"]:
            refsizes[e["name"]] = len(e["data"])
            b = e["data"]
            if e["name"] == "TEMP.bin":
                raw, _, _ = lzma_unchunk(b, b.find(LZMA_MAGIC))
                for x in aota_parse(raw)["entries"]:
                    refsizes["TEMP/" + x["name"]] = len(x["data"])
            elif is_lzma_chunked(b):
                refsizes[e["name"] + ":raw"] = len(lzma_unchunk(b)[0])
    for e in outer["entries"]:
        n, b = e["name"], e["data"]
        if n == "ota.xml":
            continue
        p = parts.get(n)
        if not p:
            bad("%s missing from ota.xml" % n)
            continue
        if int(p["file_size"], 0) != len(b):
            bad("%s: ota.xml file_size %s != %d" % (n, p["file_size"], len(b)))
        if n == "TEMP.bin":
            raw, block, prefix = lzma_unchunk(b, b.find(LZMA_MAGIC))
            (good if int(p["checksum"], 0) == crc32(b) else bad)("TEMP.bin ota.xml checksum")
            inner = aota_parse(raw)
            (good if inner["hdr_crc"] == inner["calc_hdr_crc"] else bad)("inner header CRC")
            (good if inner["data_crc"] == inner["calc_data_crc"] else bad)("inner data CRC")
            iv = version_area_parse(inner["version_area"])
            if iv["version_name"] != v["version_name"] or iv["version_code"] != v["version_code"]:
                bad("inner/outer version mismatch")
            ixml = ""
            for x in inner["entries"]:
                (good if crc32(x["data"]) == x["crc"] else bad)("inner dir CRC %s" % x["name"])
                if x["name"] == "ota.xml":
                    ixml = x["data"].decode(errors="replace")
            iparts = xml_partitions(ixml)
            for x in inner["entries"]:
                if x["name"] == "ota.xml":
                    continue
                ip = iparts.get(x["name"])
                if not ip or int(ip["checksum"], 0) != crc32(x["data"]) or int(ip["file_size"], 0) != len(x["data"]):
                    bad("inner ota.xml entry for %s is stale" % x["name"])
                rs = refsizes.get("TEMP/" + x["name"])
                if rs is not None:
                    if len(x["data"]) > rs:
                        bad("TEMP/%s is %d bytes, larger than stock (%d): may not fit its flash partition" % (x["name"], len(x["data"]), rs))
                    else:
                        good("TEMP/%s size %d <= stock %d" % (x["name"], len(x["data"]), rs))
                if x["name"] == "app.bin":
                    ok, msgs = acth_check(x["data"])
                    for m in msgs:
                        (good if ok and not m.startswith("warning") else (log if m.startswith("warning") else bad))(
                            ("  note " + m) if m.startswith("warning") else "app.bin " + m)
        else:
            raw = lzma_unchunk(b)[0] if is_lzma_chunked(b) else b
            (good if int(p["checksum"], 0) == crc32(raw) else bad)("%s ota.xml checksum (of decompressed data)" % n)
            if int(p["orig_size"], 0) != len(raw):
                bad("%s: ota.xml orig_size %s != %d" % (n, p["orig_size"], len(raw)))
            rs = refsizes.get(n + ":raw")
            if rs is not None and len(raw) > rs:
                bad("%s is %d bytes decompressed, larger than stock (%d)" % (n, len(raw), rs))
    if len(data) > outer["data_end"]:
        t = data[outer["data_end"]:]
        log("  note trailer after AOTA: %r block, %d bytes (GNSS firmware, passed through unchecked)" % (t[:4], len(t)))
    log("%s: %d error(s)" % ("PASS" if errs == 0 else "FAIL", errs))
    return errs


def info(path):
    """Describe an OTA package (and the app.bin inside it) or a bare app.bin."""
    app = open(path, "rb").read()
    if app[:4] == AOTA_MAGIC:
        outer = aota_parse(app)
        va = version_area_parse(outer["version_area"])
        print("OTA package   %s (%d bytes)" % (path, len(app)))
        for k, val in va.items():
            print("  %-12s %s" % (k, hex(val) if isinstance(val, int) else val))
        inner_app = None
        for e in outer["entries"]:
            print("  %-12s %10d bytes  crc32 %08x%s" % (e["name"], e["length"], e["crc"],
                  "  (LZMA chunked)" if is_lzma_chunked(e["data"]) else ""))
            if e["name"] == "TEMP.bin":
                raw, _, _ = lzma_unchunk(e["data"], e["data"].find(b"LZMA"))
                for x in aota_parse(raw)["entries"]:
                    print("    TEMP/%-7s %10d bytes" % (x["name"], x["length"]))
                    if x["name"] == "app.bin":
                        inner_app = x["data"]
        if app[outer["data_end"]:outer["data_end"] + 4]:
            print("  trailer      %10d bytes  magic %r" % (len(app) - outer["data_end"],
                  app[outer["data_end"]:outer["data_end"] + 4]))
        if inner_app is None:
            return 0
        print("TEMP/app.bin:")
        app = inner_app
    h = acth_parse(app)
    for k, val in h.items():
        print("%-11s %s" % (k, hex(val) if isinstance(val, int) else val))
    vt = struct.unpack("<16I", app[0x200:0x240])
    names = ["initial_sp", "reset", "nmi", "hardfault", "memmanage", "busfault", "usagefault",
             "securefault", "rsvd", "rsvd", "rsvd", "svcall", "debugmon", "rsvd", "pendsv", "systick"]
    for n, val in zip(names, vt):
        print("  %-12s 0x%08x" % (n, val))
    ok, msgs = acth_check(app)
    for m in msgs:
        print(m)
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("unpack"); p.add_argument("ota"); p.add_argument("outdir")
    p = sub.add_parser("pack"); p.add_argument("indir"); p.add_argument("out")
    p.add_argument("--version-name"); p.add_argument("--version-code", type=lambda s: int(s, 0))
    p.add_argument("--no-fix-app", action="store_true", help="do not recompute app.bin ACTH checksums")
    p = sub.add_parser("verify"); p.add_argument("ota"); p.add_argument("--ref", help="stock OTA to compare partition sizes against")
    p = sub.add_parser("fix-app"); p.add_argument("app")
    p = sub.add_parser("info"); p.add_argument("app")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "unpack":
            m = unpack(a.ota, a.outdir)
            print("unpacked %d files from %s -> %s" % (len(m["files"]), a.ota, a.outdir))
            print("version: %(version_name)s code=0x%(version_code)x board=%(board_name)s" % m["version"])
        elif a.cmd == "pack":
            out = pack(a.indir, a.out, a.version_name, a.version_code, not a.no_fix_app)
            print("wrote %s (%d bytes, crc32 %08x)" % (a.out, len(out), crc32(out)))
        elif a.cmd == "verify":
            return 1 if verify(a.ota, a.ref) else 0
        elif a.cmd == "fix-app":
            b = open(a.app, "rb").read()
            open(a.app, "wb").write(acth_fix(b))
            ok, msgs = acth_check(open(a.app, "rb").read())
            print("\n".join(msgs))
            return 0 if ok else 1
        elif a.cmd == "info":
            return info(a.app)
    except FwError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
