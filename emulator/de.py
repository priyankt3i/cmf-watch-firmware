"""The ATS3089's display engine (DE), as programmed by de_leopard.c.

The DE composes up to three memory layers over a background color and a
color-fill rectangle. It writes the result either back to memory (LVGL's
2D acceleration: fills, blits, alpha blends and glyph drawing go through
it) or straight to the LCD controller. A separate rotation unit (RT_CTL)
does fast RGB565 clears and circular/rectangular image rotation.

Register map, layer slots and pixel formats follow
bootloader/drivers/display/engine/private/de_leopard.[ch]:

  * layers stack bottom to top L0, L1, L2 (the driver puts the topmost
    layer in L2), then the CTL color fill on top of them;
  * L0's format bits are in CTL, L1's in CTL as well, L2's in CTL1;
  * ABMP layers are 1/2/4/8-bit alpha masks tinted with the layer's
    DEF_COLOR (font glyphs) or color-table indices (CLUT_CTL/CLUT_DATA);
  * ALPHA_CTL turns on per-pixel blending, coverage or premultiplied, with
    a plane alpha for the topmost layer;
  * L1/L2 can scale (SC_LX_*) or rotate (layer 2's RT_* registers).

Rotation of whole images through the RT unit (circle/rect mode) is counted
but not drawn yet; its fill mode is drawn.
"""

import collections
import struct

try:
    import numpy as np
except ImportError:                     # the DE needs numpy to draw; without it, it only acknowledges
    np = None

try:
    from unicorn import UcError
except ImportError:                     # pragma: no cover
    UcError = Exception

IRQ_DE = 49
RT_STAT_COMPLETE = 1 << 7

# per-layer bit positions (register, enable, format, rb_swap, !byte_swap, is_6666,
# alpha_off, color fill, no-stride, scaling, rotation)
LAYER_BITS = {
    0: dict(reg=0x00, en=20, fmt=15, rb=18, nbs=14, s6=19, aoff=10, fill=None, nostride=31, sc=None, rt=None),
    1: dict(reg=0x00, en=26, fmt=21, rb=24, nbs=27, s6=25, aoff=11, fill=28, nostride=30, sc=0, rt=1),
    2: dict(reg=0x24, en=26, fmt=21, rb=24, nbs=27, s6=25, aoff=11, fill=28, nostride=30, sc=0, rt=1),
}
LAYER_BASE = {0: 0x100, 1: 0x200, 2: 0x700}
ABMP_BITS = {0: 8, 1: 4, 2: 1, 3: 2}
FORMAT_NAMES = {0: "RGB565", 1: "RGB666", 2: "RGB888", 3: "ARGB8888", 4: "BGRA8888", 5: "AX",
                6: "ARGB8565", 7: "ABMP"}


def _s16(v):
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def _s32(v):
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


def _x5(v):
    return (v << 3) | (v >> 2)


def _x6(v):
    return (v << 2) | (v >> 4)


class DisplayEngine:
    def __init__(self, m):
        self.m = m
        self.regs = {}
        self.sta = 0
        self.rt_done = False
        self.ops = collections.Counter()
        self.formats = collections.Counter()
        self.to_lcd = False
        self.clut = [[0] * 256 for _ in range(3)]
        self.clut_ptr = (0, 0)

    # -- registers -----------------------------------------------------------
    def r(self, reg):
        return self.regs.get(reg, 0)

    def read(self, reg):
        if reg == 0x30C:
            return self.sta
        if reg == 0x400:
            return (self.r(reg) & ~RT_STAT_COMPLETE & ~(1 << 16)) | (RT_STAT_COMPLETE if self.rt_done else 0)
        return self.r(reg)

    def write(self, reg, val):
        if reg == 0x30C:                        # STA: write 1 to clear
            self.sta &= ~val
            return
        if reg == 0x338:                        # CLUT_CTL: table select, start index
            self.clut_ptr = ((val >> 8) % 3, val & 0xFF)
            return
        if reg == 0x33C:                        # CLUT_DATA: auto-increment
            t, i = self.clut_ptr
            self.clut[t][i] = val
            self.clut_ptr = (t, (i + 1) & 0xFF)
            return
        if reg == 0x400:                        # RT_CTL
            if val & RT_STAT_COMPLETE:
                self.rt_done = False
            self.regs[reg] = val & ~RT_STAT_COMPLETE
            if val & (1 << 31):                 # RT_EN: run a rotate/fill command
                self.rotate(val)
            return
        self.regs[reg] = val
        if reg == 0x20 and val & 1:             # CTL2.START
            self.start()

    # -- the rotation unit -----------------------------------------------------
    def rotate(self, ctl):
        if ctl & (1 << 16):                     # RT_COLOR_FILL_START: RGB565 fast clear
            size = self.r(0x404)
            w, h = size & 0x1FF, size >> 16
            dst, stride = self.r(0x410), self.r(0x414) or w * 2
            row = struct.pack("<H", self.r(0x438) & 0xFFFF) * w
            try:
                for y in range(h):
                    self.m.uc.mem_write(dst + y * stride, row)
            except UcError:
                self.ops["fault"] += 1
            self.ops["fast clear"] += 1
        else:
            self.ops["rotate (not drawn)"] += 1
        self.rt_done = True
        if ctl & (1 << 4):                      # RT_IRQ_EN
            self.m.irq_pending[IRQ_DE] = True

    # -- composing -------------------------------------------------------------
    def _read(self, addr, nbytes, rows, stride, flip=False):
        out = np.zeros((rows, nbytes), np.uint8)
        try:
            for y in range(rows):
                a = addr - y * stride if flip else addr + y * stride
                out[y] = np.frombuffer(bytes(self.m.uc.mem_read(a, nbytes)), np.uint8)
        except UcError:
            self.ops["fault"] += 1
        return out

    @staticmethod
    def _bpp(fmt, s6):
        return 2 if fmt == 0 else 3 if (fmt in (1, 2, 6) or (fmt in (3, 4) and s6)) else 4

    def _decode(self, raw, w, fmt, bits):
        """Raw rows (n, bytes) -> (n, w, 4) RGBA."""
        b = raw.astype(np.uint32)
        bpp = self._bpp(fmt, bits["s6"])
        b = b[:, :w * bpp].reshape(raw.shape[0], w, bpp)
        a = np.full(b.shape[:2], 255, np.uint32)
        if fmt == 0:
            v = b[..., 0] | b[..., 1] << 8 if bits["nbs"] else b[..., 0] << 8 | b[..., 1]
            if bits["s6"]:                      # ARGB1555
                a = ((v >> 15) & 1) * 255
                r, g, bl = _x5((v >> 10) & 31), _x5((v >> 5) & 31), _x5(v & 31)
            else:
                r, g, bl = _x5((v >> 11) & 31), _x6((v >> 5) & 63), _x5(v & 31)
        elif fmt == 6:                          # ARGB8565: RGB565 then alpha
            v = b[..., 0] | b[..., 1] << 8
            r, g, bl = _x5((v >> 11) & 31), _x6((v >> 5) & 63), _x5(v & 31)
            a = b[..., 2]
        elif bpp == 3:                          # RGB888, RGB666 or a 6666 format
            v = b[..., 0] | b[..., 1] << 8 | b[..., 2] << 16
            if fmt == 2:
                r, g, bl = v >> 16 & 255, v >> 8 & 255, v & 255
            else:
                r, g, bl = _x6(v >> 12 & 63), _x6(v >> 6 & 63), _x6(v & 63)
                if fmt in (3, 4):
                    a = _x6(v >> 18 & 63)
        else:                                   # ARGB8888 / BGRA8888
            v = b[..., 0] | b[..., 1] << 8 | b[..., 2] << 16 | b[..., 3] << 24
            if fmt == 4:
                a, r, g, bl = v & 255, v >> 8 & 255, v >> 16 & 255, v >> 24
            else:
                a, r, g, bl = v >> 24, v >> 16 & 255, v >> 8 & 255, v & 255
        if bits["rb"]:
            r, bl = bl, r
        if bits["aoff"]:
            a = np.full_like(a, 255)
        return np.stack((r, g, bl, a), axis=-1).astype(np.uint8)

    def _abmp(self, idx, addr, w, h, stride, nostride, flip, color, ax=None):
        """1/2/4/8-bit alpha masks (tinted with color) or color-table indices."""
        if ax is None:
            ctl = self.r(0x340) >> (8 * idx)
            n = ABMP_BITS[ctl & 3]
            msb_first, indexed, ofs = bool(ctl & 4), bool(ctl & 8), (ctl >> 4) & 7
        else:                                   # legacy AX format: A8, A4 or A1, MSB first
            n, msb_first, indexed, ofs = ax, True, False, 0
        order = "big" if msb_first else "little"
        weights = (1 << np.arange(n)[::-1]) if msb_first else (1 << np.arange(n))
        if nostride:
            raw = self._read(addr, (w * h * n + 7) // 8, 1, 0)
            bitsarr = np.unpackbits(raw, axis=1, bitorder=order)[0, :w * h * n].reshape(h, w, n)
        else:
            raw = self._read(addr, (ofs + w * n + 7) // 8, h, stride, flip)
            bitsarr = np.unpackbits(raw, axis=1, bitorder=order)[:, ofs:ofs + w * n].reshape(h, w, n)
        vals = (bitsarr.astype(np.uint32) * weights).sum(axis=-1)
        if indexed:
            lut = np.array(self.clut[idx], np.uint32)[vals]
            return np.stack((lut >> 16 & 255, lut >> 8 & 255, lut & 255, lut >> 24), axis=-1).astype(np.uint8)
        alpha = vals * (255 // ((1 << n) - 1))
        out = np.empty((h, w, 4), np.uint8)
        out[..., 0], out[..., 1], out[..., 2] = color >> 16 & 255, color >> 8 & 255, color & 255
        out[..., 3] = alpha
        return out

    def _layer(self, idx, flip):
        spec = LAYER_BITS[idx]
        reg = self.r(spec["reg"])
        bits = {k: spec[k] is not None and bool(reg >> spec[k] & 1)
                for k in ("en", "rb", "nbs", "s6", "aoff", "fill", "nostride", "sc", "rt")}
        if not bits["en"]:
            return None
        base = LAYER_BASE[idx]
        pos, size, addr, stride, color = (self.r(base + o) for o in (0, 4, 8, 0xC, 0x1C))
        x, y = pos & 0xFFFF, pos >> 16
        w, h = (size & 0xFFFF) + 1, (size >> 16) + 1
        if bits["fill"] or (idx == 0 and addr == 0):     # L0 has no fill bit: a null address
            out = np.empty((h, w, 4), np.uint8)
            out[...] = (color >> 16 & 255, color >> 8 & 255, color & 255, color >> 24)
            self.formats["fill"] += 1
            return x, y, out
        fmt = (reg >> spec["fmt"]) & 7
        self.formats[FORMAT_NAMES[fmt]] += 1
        sw, sh = w, h                                   # source size
        if bits["sc"]:
            src = self.r(0x600)
            sw, sh = (src & 0xFFFF) + 1, (src >> 16) + 1
        rot = bits["rt"] and idx == 2
        if rot:
            src = self.r(0x720)
            sw, sh = (src & 0xFFFF) + 1, (src >> 16) + 1
        if fmt == 7 or fmt == 5:
            ax = None
            if fmt == 5:                                # legacy AX: type and color in AX_COLOR
                axc = self.r(0x330)
                color, ax = axc & 0xFFFFFF, {0: 8, 1: 4, 2: 1}.get(axc >> 24 & 3, 8)
            img = self._abmp(idx, addr, sw, sh, stride, bits["nostride"], flip, color, ax)
        else:
            bpp = self._bpp(fmt, bits["s6"])
            if bits["nostride"] or not stride:
                stride = sw * bpp
            if rot:                                     # the driver advanced ADDR to the start pixel
                x0, y0 = _s32(self.r(0x72C)), _s32(self.r(0x730))
                addr -= (y0 >> 12) * stride + (x0 >> 12) * bpp
            img = self._decode(self._read(addr, sw * bpp, sh, stride, flip and not rot), sw, fmt, bits)
        if bits["sc"]:
            rate, off = self.r(0x604), self.r(0x608)
            hr, vr = rate & 0xFFFF or 4096, rate >> 16 or 4096
            xs = np.clip((((off & 0xFFFF) + np.arange(w) * hr) >> 12), 0, sw - 1)
            ys = np.clip((((off >> 16) + np.arange(h) * vr) >> 12), 0, sh - 1)
            img = img[ys][:, xs]
            self.ops["scale"] += 1
        elif rot:
            x0, y0 = _s32(self.r(0x72C)), _s32(self.r(0x730))
            dx, dy = self.r(0x724), self.r(0x728)
            i, j = np.meshgrid(np.arange(w), np.arange(h))
            fx = x0 + i * _s16(dx) + j * _s16(dy)
            fy = y0 + i * _s16(dx >> 16) + j * _s16(dy >> 16)
            sx, sy = fx >> 12, fy >> 12
            inside = (sx >= 0) & (sx < sw) & (sy >= 0) & (sy < sh)
            out = np.zeros((h, w, 4), np.uint8)
            out[inside] = img[sy[inside], sx[inside]]
            img = out
            self.ops["rotate layer"] += 1
        return x, y, img

    def compose(self, argb_out=False):
        """Compose the current setup into an (h, w, 4) RGBA canvas."""
        size = self.r(0x10)
        w, h = (size & 0xFFFF) + 1, (size >> 16) + 1
        ctl = self.r(0x00)
        flip = bool(ctl & (1 << 7)) if self.out_mode() else bool(ctl & (1 << 6))
        bg = self.r(0x14)
        canvas = np.empty((h, w, 4), np.float32)
        canvas[...] = (bg >> 16 & 255, bg >> 8 & 255, bg & 255, (bg >> 24) if argb_out else 255)
        alpha_ctl = self.r(0x300)
        blending = bool(alpha_ctl & (1 << 31))
        premult = bool(alpha_ctl & (1 << 10))
        layers = [(i, self._layer(i, flip)) for i in (0, 1, 2)]
        layers = [(i, lay) for i, lay in layers if lay is not None]
        for n, (idx, (x, y, img)) in enumerate(layers):
            lh, lw = img.shape[:2]
            cw, ch = min(lw, w - x), min(lh, h - y)
            if cw <= 0 or ch <= 0:
                continue
            src = img[:ch, :cw].astype(np.float32)
            dst = canvas[y:y + ch, x:x + cw]
            if not blending:
                dst[...] = src
                continue
            a = src[..., 3:4] / 255.0
            if n == len(layers) - 1:                    # plane alpha on the topmost layer
                a = a * ((alpha_ctl & 0xFF) / 255.0)
            rgb = src[..., :3]
            if premult:
                safe = np.maximum(src[..., 3:4], 1.0)
                rgb = np.clip(rgb * 255.0 / safe, 0, 255)
            da = dst[..., 3:4] / 255.0
            out_a = a + da * (1 - a)
            mix = rgb * a + dst[..., :3] * da * (1 - a)
            dst[..., :3] = np.where(out_a > 0, mix / np.maximum(out_a, 1e-6), 0)
            dst[..., 3:4] = out_a * 255.0
            self.ops["blend"] += 1
        if ctl & (1 << 5):                              # color fill on top of everything
            pos, fsz, c = self.r(0x324), self.r(0x328), self.r(0x32C)
            fx, fy = pos & 0xFFFF, pos >> 16
            fw, fh = (fsz & 0xFFFF) + 1, (fsz >> 16) + 1
            canvas[fy:fy + fh, fx:fx + fw] = (c >> 16 & 255, c >> 8 & 255, c & 255, c >> 24)
        # rows come out in hardware order: with y-flip on, the last row first
        return np.clip(canvas + 0.5, 0, 255).astype(np.uint8)

    def out_mode(self):
        """CTL.OUT_MODE: 0 to the LCD, 1 to the LCD and memory, 2 to memory."""
        return self.r(0x00) >> 8 & 3

    def render(self):
        """What the LCDC pulls when the DE feeds it: (width, RGB rows, 3)."""
        if np is None:
            return 0, [], 3
        img = self.compose()
        if self.r(0x00) & (1 << 6):             # display y-flip: a panel that scans bottom-up
            img = img[::-1]
        w = img.shape[1]
        return w, [img[y, :, :3].tobytes() for y in range(img.shape[0])], 3

    def start(self):
        mode = self.out_mode()
        if mode in (0, 1):
            self.ops["to LCD"] += 1
            self.to_lcd = True                  # the LCDC pulls the pixels when it starts
            if mode == 0:
                return
        wb = self.r(0x31C)
        ctl = self.r(0x00)
        fmt = ctl >> 2 & 3
        xrgb = bool(ctl & (1 << 13))
        if np is not None:
            img = self.compose(argb_out=(fmt == 3 and not xrgb))
            r, g, b, a = (img[..., i].astype(np.uint32) for i in range(4))
            if fmt == 0:
                data = ((r >> 3) << 11 | (g >> 2) << 5 | b >> 3).astype("<u2")
                bpp = 2
            elif fmt == 3:
                data = (b | g << 8 | r << 16 | ((a if not xrgb else 255) << 24)).astype("<u4")
                bpp = 4
            else:
                data = np.stack((b, g, r), axis=-1).astype(np.uint8)
                bpp = 3
            stride = self.r(0x320) or img.shape[1] * bpp
            step = -stride if ctl & (1 << 7) else stride
            try:
                for y in range(img.shape[0]):
                    self.m.uc.mem_write(wb + y * step, data[y].tobytes())
            except UcError:
                self.ops["fault"] += 1
        self.ops["write-back"] += 1
        self.sta |= 1 << 30                     # DE_STAT_WB_FTC
        self.m.irq_pending[IRQ_DE] = True

    def frame_done(self):
        if self.to_lcd:
            self.to_lcd = False
            self.sta |= 1 << 31                 # DE_STAT_DEV_FTC
            self.m.irq_pending[IRQ_DE] = True
