"""Text for the watch: its font draws printable ASCII and Cyrillic only (anything else is a `?`), and a reply holds
at most 2000 bytes. Claude's text streams in, so the cleaner works character by character and only ever looks
back: what it has already produced never changes when more text arrives, and the part already sent to the watch
stays valid."""

from __future__ import annotations

import unicodedata

from .proto import REPLY_MAX

MORE = " [more on the Mac]"

# characters with an obvious ASCII stand-in
_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"', "\u00ab": '"', "\u00bb": '"',
    "\u2013": "-", "\u2014": " - ", "\u2212": "-", "\u2010": "-", "\u2011": "-",
    "\u2026": "...", "\u2022": "-", "\u00b7": "-", "\u25cf": "-", "\u25aa": "-",
    "\u00d7": "x", "\u2192": "->", "\u2190": "<-", "\u21d2": "=>", "\u2264": "<=", "\u2265": ">=",
    "\u2260": "!=", "\u00b0": " deg", "\u20ac": "EUR", "\u00a3": "GBP", "\u00a9": "(c)", "\u2122": "(TM)",
    "\u00a0": " ", "\u2009": " ", "\u202f": " ", "\u2002": " ", "\u2003": " ", "\t": " ", "\r": "",
}


def _drawable(c: str) -> bool:
    o = ord(c)
    return c == "\n" or 0x20 <= o <= 0x7E or 0x0410 <= o <= 0x044F or o in (0x0401, 0x0451)


def char(c: str) -> str:
    """One character as the watch can draw it ('' to drop it)."""
    if _drawable(c):
        return c
    if c in _MAP:
        return _MAP[c]
    # é -> e, ﬁ -> fi, full-width forms -> ASCII
    folded = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x))
    if folded and all(_drawable(x) for x in folded):
        return folded
    return ""  # emoji, symbols, other scripts


class Cleaner:
    """Streams Claude's text into watch text: drops Markdown markers (`*`, `_` pairs, backticks, heading `#`s),
    maps or drops what the font cannot draw, folds runs of blank lines and caps the size."""

    def __init__(self, limit: int = REPLY_MAX):
        self.limit = limit
        self.out: list[str] = []
        self.size = 0  # UTF-8 bytes in out
        self.line_start = True  # nothing but heading marks since the last newline
        self.hashes = False  # the line so far is only '#'s
        self.newlines = 0  # newlines just emitted
        self.full = False

    @property
    def text(self) -> str:
        return "".join(self.out)

    def _emit(self, s: str) -> None:
        for c in s:
            if self.full:
                return
            if c == "\n":
                if self.newlines >= 2 or self.size == 0:
                    continue
                self.newlines += 1
            elif c == " " and (self.size == 0 or self.newlines or self.out[-1] == " "):
                continue  # no leading or double spaces
            else:
                self.newlines = 0
            n = len(c.encode("utf-8"))
            if self.size + n > self.limit - len(MORE):
                self._finish_cut()
                return
            self.out.append(c)
            self.size += n

    def _finish_cut(self) -> None:
        # end at the last space so no word is cut, then say where the rest is
        text = "".join(self.out)
        cut = text.rfind(" ", max(0, len(text) - 40))
        if cut > 0:
            text = text[:cut]
        text = text.rstrip() + MORE
        self.out, self.size, self.full = list(text), len(text.encode("utf-8")), True

    def feed(self, raw: str) -> None:
        """Adds Claude's next text to `text`. Text only grows, except once: the cut at the limit may take back the
        last partial word before it adds MORE. A sender that has already sent more than `text` starts again."""
        for c in raw:
            if c == "\n":
                self.line_start, self.hashes = True, False
                self._emit("\n")
                continue
            if self.line_start and c == "#":
                self.hashes = True
                continue
            if self.hashes and c == " ":
                self.hashes = self.line_start = False
                continue
            if c in "*`":
                continue  # Markdown emphasis and code marks
            self.line_start = self.hashes = False
            self._emit(char(c))

    def close(self) -> str:
        """The final text: trailing blank lines dropped."""
        while self.out and self.out[-1] in "\n ":
            self.size -= 1
            self.out.pop()
        return self.text


def clean(raw: str, limit: int = REPLY_MAX) -> str:
    c = Cleaner(limit)
    c.feed(raw)
    return c.close()


def label(raw: str, limit: int) -> str:
    """A one-line label (preset, suggestion, approval) of at most `limit` UTF-8 bytes, cut at a word with '...'."""
    s = " ".join(clean(raw, 10_000).split())
    if len(s.encode("utf-8")) <= limit:
        return s
    while len(s.encode("utf-8")) > limit - 3:
        cut = s.rfind(" ", 0, len(s) - 1)
        s = s[:cut] if cut > limit // 2 else s[:-1]
    return s.rstrip(" ,.;:") + "..."
