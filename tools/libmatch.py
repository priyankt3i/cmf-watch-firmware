#!/usr/bin/env python3
"""libmatch - recover function names in a stripped firmware image from static libraries.

The stock CMF firmware is stripped, but it links prebuilt libraries from the
Actions SDK unchanged (libdisplay.a, libspinand.a, libbt_stack.a, ...). Their
machine code is in the image byte for byte, except where the linker patched
relocations. libmatch:

  1. reads every function from the given .a files (ELF objects built with
     -ffunction-sections), masking the bytes that relocations patch;
  2. finds each function in the image; a function found at exactly one place
     is a match;
  3. follows the relocations of matched functions: a BL to symbol S at a known
     place gives S's address, and so does a literal-pool word pointing at S.
     This also names functions that are not in any library (application code
     the library calls into), and it repeats until nothing new is found.

Output: a symbol file, one "address name kind source" line per symbol
(kind: func or data), which leopard_emu.py --syms and humans can read.

  libmatch.py app.bin lib1.a lib2.a ... -o stock.syms [--base 0x10000000]
"""

import argparse
import collections
import os
import struct
import sys

from elftools.elf.elffile import ELFFile
from elftools.elf.relocation import RelocationSection

R_ARM_ABS32 = 2
R_ARM_REL32 = 3
R_ARM_THM_CALL = 10
R_ARM_THM_JUMP24 = 30
R_ARM_THM_MOVW_ABS_NC = 47
R_ARM_THM_MOVT_ABS = 48
R_ARM_THM_JUMP19 = 51
R_ARM_THM_JUMP11 = 102
R_ARM_THM_JUMP8 = 103
R_ARM_V4BX = 40
RELOC_SIZE = {R_ARM_THM_JUMP11: 2, R_ARM_THM_JUMP8: 2, R_ARM_V4BX: 0}

MIN_FIXED = 12          # a function needs this many unrelocated bytes to be matched


def read_ar(path):
    """Yield (member name, bytes) for each member of a GNU/SysV ar archive."""
    data = open(path, "rb").read()
    if data[:8] != b"!<arch>\n":
        raise ValueError("%s is not an ar archive" % path)
    pos, longnames = 8, b""
    while pos + 60 <= len(data):
        hdr = data[pos:pos + 60]
        name = hdr[:16].rstrip()
        size = int(hdr[48:58])
        body = data[pos + 60:pos + 60 + size]
        pos += 60 + size + (size & 1)
        if name == b"//":
            longnames = body
            continue
        if name in (b"/", b"/SYM64/"):
            continue
        if name.startswith(b"/") and name[1:].isdigit():
            off = int(name[1:])
            name = longnames[off:longnames.index(b"/\n", off)]
        yield name.rstrip(b"/").decode(errors="replace"), body


class Func:
    __slots__ = ("name", "src", "code", "mask", "relocs", "anchor", "anchor_off", "fixed")

    def __init__(self, name, src, code, mask, relocs):
        self.name, self.src, self.code, self.mask, self.relocs = name, src, code, mask, relocs
        # longest run of unmasked bytes, used to find candidates quickly
        best, cur_start, best_start = 0, 0, 0
        for i in range(len(code) + 1):
            if i == len(code) or mask[i]:
                if i - cur_start > best:
                    best, best_start = i - cur_start, cur_start
                cur_start = i + 1
        self.anchor_off = best_start
        self.anchor = code[best_start:best_start + best]
        self.fixed = len(code) - sum(mask)


def load_lib_functions(path):
    import io
    funcs = []
    for member, blob in read_ar(path):
        if blob[:4] != b"\x7fELF":
            continue
        try:
            elf = ELFFile(io.BytesIO(blob))
        except Exception:
            continue
        if elf["e_machine"] != "EM_ARM":
            continue
        symtab = elf.get_section_by_name(".symtab")
        if symtab is None:
            continue
        syms = list(symtab.iter_symbols())
        by_sec = collections.defaultdict(list)
        for s in syms:
            if s["st_info"]["type"] == "STT_FUNC" and s["st_size"] > 0 and isinstance(s["st_shndx"], int):
                by_sec[s["st_shndx"]].append(s)
        relsecs = {}
        for sec in elf.iter_sections():
            if isinstance(sec, RelocationSection):
                relsecs[sec["sh_info"]] = sec
        for shndx, fsyms in by_sec.items():
            sec = elf.get_section(shndx)
            data = sec.data()
            relocs = []
            if shndx in relsecs:
                for r in relsecs[shndx].iter_relocations():
                    t = r["r_info_type"]
                    sym = syms[r["r_info_sym"]]
                    tname = sym.name
                    if not tname and sym["st_info"]["type"] == "STT_SECTION":
                        tname = "<sec:%s>" % elf.get_section(sym["st_shndx"]).name
                    addend = 0
                    if t == R_ARM_ABS32 and r["r_offset"] + 4 <= len(data):
                        addend = struct.unpack_from("<I", data, r["r_offset"])[0]
                    relocs.append((r["r_offset"], t, tname, addend))
            for s in fsyms:
                start = s["st_value"] & ~1
                end = start + s["st_size"]
                code = data[start:end]
                mask = bytearray(len(code))
                frel = []
                for off, t, tname, addend in relocs:
                    if start <= off < end:
                        n = RELOC_SIZE.get(t, 4)
                        for k in range(n):
                            if off - start + k < len(mask):
                                mask[off - start + k] = 1
                        frel.append((off - start, t, tname, addend))
                funcs.append(Func(s.name, "%s:%s" % (os.path.basename(path), member), code, mask, frel))
    return funcs


def match_at(image, pos, f):
    if pos < 0 or pos + len(f.code) > len(image):
        return False
    seg = image[pos:pos + len(f.code)]
    code, mask = f.code, f.mask
    for i in range(len(code)):
        if not mask[i] and seg[i] != code[i]:
            return False
    return True


def find_function(image, f, limit=4):
    hits = []
    if len(f.anchor) < 4:
        return hits
    start = 0
    while len(hits) < limit:
        i = image.find(f.anchor, start)
        if i < 0:
            break
        pos = i - f.anchor_off
        if pos % 2 == 0 and match_at(image, pos, f):
            hits.append(pos)
        start = i + 1
    return hits


def decode_bl(hw1, hw2):
    """Offset of a Thumb-2 BL/B.W (T4) instruction pair, or None."""
    if (hw1 & 0xF800) != 0xF000 or (hw2 & 0xD000) not in (0xD000, 0x9000, 0xC000):
        return None
    s = (hw1 >> 10) & 1
    imm10 = hw1 & 0x3FF
    j1, j2 = (hw2 >> 13) & 1, (hw2 >> 11) & 1
    imm11 = hw2 & 0x7FF
    i1, i2 = 1 - (j1 ^ s), 1 - (j2 ^ s)
    off = (s << 24) | (i1 << 23) | (i2 << 22) | (imm10 << 12) | (imm11 << 1)
    if s:
        off -= 1 << 25
    return off


def follow_veneer(image, base, addr):
    """Linker veneer 'ldr.w pc, [pc, #-0]; .word target' -> target."""
    p = addr - base
    if 0 <= p and p + 8 <= len(image) and image[p:p + 4] == b"\x5f\xf8\x00\xf0":
        return struct.unpack_from("<I", image, p + 4)[0] & ~1
    return addr


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("libs", nargs="+")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--base", type=lambda s: int(s, 0), default=0x10000000,
                    help="address of the image's first byte (app.bin incl. its ACTH header: 0x10000000)")
    a = ap.parse_args(argv)
    image = open(a.image, "rb").read()
    base = a.base
    funcs = []
    for lib in a.libs:
        fl = load_lib_functions(lib)
        print("%-60s %5d functions" % (lib, len(fl)), file=sys.stderr)
        funcs += fl

    syms = {}          # name -> (addr, kind, how); kind is "func" or "data"
    addr_names = collections.defaultdict(set)

    def add(name, addr, how, kind="func"):
        if name in syms or not name or name.startswith("<sec:") or name.startswith("$"):
            return False
        syms[name] = (addr, kind, how)
        addr_names[addr].add(name)
        return True

    # 1. direct byte matches
    placed = {}
    ambiguous = 0
    for f in funcs:
        if f.fixed < MIN_FIXED:
            continue
        hits = find_function(image, f)
        if len(hits) == 1:
            if add(f.name, base + hits[0], "match " + f.src):
                placed[f.name] = (f, hits[0])
        elif hits:
            ambiguous += 1
    print("direct matches: %d (ambiguous: %d)" % (len(placed), ambiguous), file=sys.stderr)

    # 2. propagate through relocations of placed functions
    changed = True
    rounds = 0
    while changed and rounds < 10:
        changed = False
        rounds += 1
        for name, (f, pos) in list(placed.items()):
            for off, t, tname, addend in f.relocs:
                p = pos + off
                if t in (R_ARM_THM_CALL, R_ARM_THM_JUMP24) and p + 4 <= len(image):
                    hw1, hw2 = struct.unpack_from("<HH", image, p)
                    d = decode_bl(hw1, hw2)
                    if d is None:
                        continue
                    target = follow_veneer(image, base, base + p + 4 + d)
                    if add(tname, target, "call from " + name):
                        changed = True
                elif t == R_ARM_ABS32 and p + 4 <= len(image):
                    val = struct.unpack_from("<I", image, p)[0]
                    if addend == 0 and tname:
                        code = val & 1 and base <= val < base + len(image)   # Thumb function pointer
                        if add(tname, val & ~1 if code else val, "ref from " + name,
                               "func" if code else "data"):
                            changed = True
        # newly named functions that are also in a library: place them too
        for f in funcs:
            if f.name in syms and f.name not in placed:
                addr = syms[f.name][0]
                p = addr - base
                if 0 <= p and match_at(image, p, f):
                    placed[f.name] = (f, p)
                    changed = True
    print("after propagation: %d symbols (%d rounds)" % (len(syms), rounds), file=sys.stderr)

    with open(a.out, "w") as fo:
        for name, (addr, kind, how) in sorted(syms.items(), key=lambda kv: kv[1][0]):
            fo.write("0x%08x %s %s %s\n" % (addr, name, kind, how.replace(" ", "_")))
    print("wrote %s" % a.out, file=sys.stderr)


if __name__ == "__main__":
    main()
