"""VeriSilicon VG-Lite GPU: the command-stream subset the stock firmware uses.

The driver (framework/display/vg_lite/libvg_lite.a, VGLiteKernel in zephyr/
drivers/gpu) builds command buffers of 64-bit aligned entries and starts one by
writing its address to CMDBUF_ADDRESS (0x500) and its length, in 8-byte units,
to CMDBUF_SIZE (0x504):

    0x3NNNAAAA  state write: N words follow, to state registers AAAA..
    0x4000NNNN  data: one pad word, then N 64-bit entries.  With the control
                state in rectangle mode N is 1 and the entry is
                (x | y << 16, w | h << 16): draw that rectangle.
    0x1/0x2...  semaphore / stall (no effect here)
    0x00000000  end of buffer

State registers this model reads (the meaning comes from what libvg_lite's
vg_lite_clear() and vg_lite_blit() write, run and disassembled from the
library itself):

    0A00  control: bit 0 draw rectangles, bit 2 fast clear of the target,
          bits 8-11 blend mode (convert_blend(): 1 src-over .. 10 subtract),
          bits 12-13 image mode (1 normal, 2 multiply by the paint colour)
    0A02  paint / clear colour, 0xAARRGGBB
    0A10  target format (low 6 bits), 0A11 address, 0A12 stride,
    0A13  target clip size (w | h << 16)
    0A18-0A1A, 0A1C-0A1E, 0A20-0A22  float inverse matrix of an image draw:
          (u, v, w) at pixel (0, 0), per x step and per y step; u / w and
          v / w are normalised image coordinates (0..1 across the image)
    0A25  image format (convert_source_format()) and filter bits
    0A29  image address, 0A2B stride (for 3-byte formats the stock driver
          writes 4/3 of the real stride), 0A2F size (w | h << 16)

Pixel formats are named from the lowest bit up, as in vg_lite.h: BGR565 is
the usual RGB565 with blue in bits 0-4.  Path drawing (vg_lite_draw) and
colour look-up tables are not modelled yet; such draws are counted in
`skipped` and leave the target as it was.
"""

import collections
import struct

try:
    import numpy as np
except ImportError:      # the emulator runs without numpy; then nothing is drawn
    np = None

ORDER = {0: "BGRA", 1: "ABGR", 2: "RGBA", 3: "ARGB"}   # swizzle bits 4-5


def _layout(kind, swizzle):
    """[(channel, bits), ...] from the lowest bit, or None if unknown."""
    sizes = {
        "565": dict(R=5, G=6, B=5, A=0), "4444": dict(R=4, G=4, B=4, A=4),
        "5551": dict(R=5, G=5, B=5, A=1), "8888": dict(R=8, G=8, B=8, A=8),
        "X8888": dict(R=8, G=8, B=8, A=8), "888": dict(R=8, G=8, B=8, A=0),
        "5658": dict(R=5, G=6, B=5, A=8),
    }.get(kind)
    if sizes is None:
        return None
    out = [(c, sizes[c]) for c in ORDER[swizzle] if sizes[c]]
    if kind == "X8888":
        out = [("X" if c == "A" else c, b) for c, b in out]
    return out


def source_format(code):
    """Image format code (state 0A25) -> (name, layout or single channel)."""
    if code & 0x60000000:
        kind = {0x20000000: "888", 0x40000000: "5658"}.get(code & 0x60000000)
        return (kind, _layout(kind, code >> 4 & 3)) if kind else (None, None)
    if code & 0xE00:
        return ("INDEX%d" % {1: 1, 2: 2, 3: 4, 4: 8}.get(code >> 9 & 7, 0), None)
    base = code & 0xF
    single = {0: "L8", 1: "A4", 2: "A8"}.get(base)
    if single:
        return single, single
    kind = {3: "4444", 4: "5551", 5: "565", 6: "X8888", 7: "8888"}.get(base)
    return (kind, _layout(kind, code >> 4 & 3)) if kind else (None, None)


def target_format(code):
    """Target format code (state 0A10) -> (name, layout or single channel)."""
    base = code & 0xF
    single = {0: "A8", 6: "L8"}.get(base)
    if single:
        return single, single
    kind = {1: "565", 2: "X8888", 3: "8888", 4: "4444", 5: "5551"}.get(base)
    return (kind, _layout(kind, code >> 4 & 3)) if kind else (None, None)


def _bytes(layout):
    if layout in ("A8", "L8"):
        return 1
    if layout == "A4":
        return 0.5
    return sum(b for _, b in layout) // 8


def _f32(v):
    return struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]


class VGLite:
    def __init__(self, m):
        self.m = m
        self.state = {}
        self.ops = collections.Counter()      # what was drawn
        self.skipped = collections.Counter()  # what was not
        self.formats = collections.Counter()
        self.errors = 0

    def s(self, reg):
        return self.state.get(reg, 0)

    # -- command stream -------------------------------------------------
    def submit(self, addr, size8):
        try:
            raw = bytes(self.m.uc.mem_read(addr, size8 * 8))
        except Exception:
            self.skipped["unreadable buffer"] += 1
            return
        w = struct.unpack("<%dI" % (len(raw) // 4), raw)
        i = 0
        while i < len(w):
            c = w[i]
            op = c >> 28
            if op == 3:
                n = (c >> 16) & 0xFFF
                for k in range(n):
                    self.state[(c & 0xFFFF) + k] = w[i + 1 + k]
                i += (2 + n) & ~1
            elif op == 4:
                n = c & 0xFFFF
                try:
                    self.data(w[i + 2:i + 2 + 2 * n])
                except Exception as e:      # a modelling gap must not stop the firmware
                    self.skipped["error: %s" % type(e).__name__] += 1
                    if not self.errors:
                        import traceback
                        traceback.print_exc()
                    self.errors += 1
                i += 2 + 2 * n
            elif op == 0:
                break
            elif op in (1, 2):
                i += 2
            else:
                self.skipped["command %x" % (c >> 24)] += 1
                i += 2

    def data(self, words):
        ctl = self.s(0xA00)
        if ctl & 1 and len(words) == 2:
            x, y = words[0] & 0xFFFF, words[0] >> 16
            w, h = words[1] & 0xFFFF, words[1] >> 16
            self.rect(ctl, x, y, w, h)
        else:
            self.skipped["path draw"] += 1

    # -- pixels ---------------------------------------------------------
    def _read(self, addr, stride, x, y, w, h, nbytes):
        raw = self.m.uc.mem_read(addr + y * stride, (h - 1) * stride + int((x + w) * nbytes + 0.5))
        rows = np.frombuffer(bytes(raw) + b"\0" * (h * stride - len(raw)), np.uint8).reshape(h, stride)
        return rows

    def _unpack(self, rows, x, w, layout):
        """(h, stride) bytes -> (h, w, 4) float RGBA in 0..1."""
        h = rows.shape[0]
        if layout in ("A8", "L8"):
            v = rows[:, x:x + w].astype(np.float32) / 255
            one = np.ones_like(v)
            return np.stack((one, one, one, v) if layout == "A8" else (v, v, v, one), -1)
        if layout == "A4":
            b = rows[:, x // 2:(x + w + 1) // 2 + 1]
            nib = np.stack((b & 15, b >> 4), -1).reshape(h, -1)[:, x & 1:(x & 1) + w]
            v = nib.astype(np.float32) / 15
            one = np.ones_like(v)
            return np.stack((one, one, one, v), -1)
        nb = _bytes(layout)
        b = rows[:, x * nb:(x + w) * nb].reshape(h, w, nb).astype(np.uint32)
        v = np.zeros((h, w), np.uint32)
        for k in range(nb):
            v |= b[..., k] << (8 * k)
        ch = {"R": None, "G": None, "B": None, "A": None}
        shift = 0
        for c, bits in layout:
            if c in ch:
                ch[c] = ((v >> shift) & ((1 << bits) - 1)).astype(np.float32) / ((1 << bits) - 1)
            shift += bits
        one = np.ones((h, w), np.float32)
        return np.stack([ch[c] if ch[c] is not None else one for c in "RGBA"], -1)

    def _pack(self, rgba, layout):
        """(h, w, 4) float RGBA -> (h, w * bytes) uint8."""
        h, w = rgba.shape[:2]
        if layout in ("A8", "L8"):
            k = 3 if layout == "A8" else 0
            return np.clip(rgba[..., k] * 255 + 0.5, 0, 255).astype(np.uint8)
        v = np.zeros((h, w), np.uint32)
        shift = 0
        for c, bits in layout:
            mx = (1 << bits) - 1
            val = rgba[..., "RGBA".index(c)] if c != "X" else np.ones((h, w), np.float32)
            v |= (np.clip(val * mx + 0.5, 0, mx).astype(np.uint32)) << shift
            shift += bits
        nb = _bytes(layout)
        return np.stack([(v >> (8 * k)) & 255 for k in range(nb)], -1).astype(np.uint8).reshape(h, w * nb)

    def _image(self, x, y, w, h):
        """Sample the bound image for the target pixels: (rgba, mask) or None."""
        name, layout = source_format(self.s(0xA25))
        self.formats[name or "0x%x" % self.s(0xA25)] += 1
        if layout is None:
            self.skipped["image format %s" % (name or "0x%x" % self.s(0xA25))] += 1
            return None
        iw, ih = self.s(0xA2F) & 0xFFFF, self.s(0xA2F) >> 16
        if not iw or not ih:
            return None
        c = [_f32(self.s(r)) for r in (0xA18, 0xA19, 0xA1A)]
        dx = [_f32(self.s(r)) for r in (0xA1C, 0xA1D, 0xA1E)]
        dy = [_f32(self.s(r)) for r in (0xA20, 0xA21, 0xA22)]
        px, py = np.meshgrid(np.arange(x, x + w, dtype=np.float64), np.arange(y, y + h, dtype=np.float64))
        uvw = [c[k] + dx[k] * px + dy[k] * py for k in range(3)]
        wq = np.where(np.abs(uvw[2]) < 1e-12, 1e-12, uvw[2])
        u = np.floor(uvw[0] / wq * iw)
        v = np.floor(uvw[1] / wq * ih)
        mask = (u >= 0) & (u < iw) & (v >= 0) & (v < ih)
        if not mask.any():
            return None
        ui = np.clip(u, 0, iw - 1).astype(np.int64)
        vi = np.clip(v, 0, ih - 1).astype(np.int64)
        v0, v1 = int(vi[mask].min()), int(vi[mask].max()) + 1
        stride = self.s(0xA2B)
        if _bytes(layout) == 3:             # 24-bit images: the driver writes the stride * 4 / 3
            stride = stride * 3 // 4
        rows = self._read(self.s(0xA29), stride, 0, v0, iw, v1 - v0, _bytes(layout))
        img = self._unpack(rows, 0, iw, layout)
        return img[np.clip(vi - v0, 0, v1 - v0 - 1), ui], mask

    def rect(self, ctl, x, y, w, h):
        if np is None:
            self.skipped["no numpy"] += 1
            return
        name, layout = target_format(self.s(0xA10))
        if layout is None:
            self.skipped["target format 0x%x" % self.s(0xA10)] += 1
            return
        cw, ch = self.s(0xA13) & 0xFFFF, self.s(0xA13) >> 16
        x1, y1 = min(x + w, cw), min(y + h, ch)
        if x1 <= x or y1 <= y:
            return
        w, h = x1 - x, y1 - y
        col = self.s(0xA02)
        paint = np.array([(col >> 16 & 255), (col >> 8 & 255), (col & 255), col >> 24], np.float32) / 255
        mode = ctl >> 12 & 3
        mask = None
        if mode:
            got = self._image(x, y, w, h)
            if got is None:
                return
            src, mask = got
            if mode == 2:
                src = src * paint
            self.ops["blit"] += 1
        else:
            src = np.broadcast_to(paint, (h, w, 4))
            self.ops["fill"] += 1
        nb = _bytes(layout)
        addr, stride = self.s(0xA11), self.s(0xA12)
        rows = self._read(addr, stride, x, y, w, h, nb)
        dst = self._unpack(rows, x, w, layout)
        out = self._blend(ctl >> 8 & 15, src, dst)
        if mask is not None:
            out = np.where(mask[..., None], out, dst)
        packed = self._pack(out, layout)
        for r in range(h):
            self.m.uc.mem_write(addr + (y + r) * stride + x * nb, packed[r].tobytes())

    @staticmethod
    def _blend(mode, s, d):
        sa, da = s[..., 3:4], d[..., 3:4]
        sp = np.concatenate((s[..., :3] * sa, sa), -1)   # premultiplied
        dp = np.concatenate((d[..., :3] * da, da), -1)
        if mode == 0:
            o = sp
        elif mode == 1:
            o = sp + dp * (1 - sa)
        elif mode == 2:
            o = sp * (1 - da) + dp
        elif mode == 3:
            o = sp * da
        elif mode == 4:
            o = dp * sa
        elif mode == 5:
            o = sp * (1 - da) + dp * (1 - sa) + sp * dp
        elif mode == 6:
            o = sp + dp - sp * dp
        elif mode in (7, 8):
            a, b = sp + dp * (1 - sa), sp * (1 - da) + dp
            o = np.minimum(a, b) if mode == 7 else np.maximum(a, b)
        elif mode == 9:
            o = sp + dp
        else:
            o = dp * (1 - sa)
        o = np.clip(o, 0, 1)
        a = o[..., 3:4]
        rgb = np.where(a > 0, o[..., :3] / np.maximum(a, 1e-6), 0)
        return np.concatenate((rgb, a), -1)

    def summary(self):
        parts = ["%s x%d" % kv for kv in sorted(self.ops.items())]
        if self.skipped:
            parts.append("not drawn: " + ", ".join("%s x%d" % kv for kv in sorted(self.skipped.items())))
        return ", ".join(parts) or "nothing drawn"
