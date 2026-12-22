"""One reply as the watch shows it. Claude's raw text comes in whole each time (it grows as Claude writes, and can
be rewritten); out come the watch text, which only grows unless a rewrite forces a fresh start, and the follow-ups.

Claude ends each reply with a line `>> first | second | third`: the follow-ups the watch offers as buttons. That
line is held back while it streams and never shown as text."""

from __future__ import annotations

from .proto import SUGGESTION_MAX
from .text import Cleaner, label

FOLLOW = ">>"
MAX_SUGGESTIONS = 3


def _follow_line(line: str) -> bool:
    return line.lstrip().startswith(FOLLOW)


def _maybe_follow(partial: str) -> bool:
    """The start of a line that may still become the follow-up line."""
    s = partial.lstrip()
    return s.startswith(FOLLOW) or FOLLOW.startswith(s)


class Reply:
    def __init__(self):
        self.raw = ""  # Claude's text so far
        self._fed = 0  # characters of raw handled
        self._line = ""  # held part of the current line
        self._passing = False  # the current line is known not to be the follow-up line
        self.cleaner = Cleaner()
        self.suggestions: list[str] = []
        self.restarted = False  # set when a rewrite replaced text the watch may hold: send from 0

    @property
    def text(self) -> str:
        return self.cleaner.text

    def update(self, raw: str) -> None:
        if not raw.startswith(self.raw[: self._fed]):
            self.__init__()
            self.restarted = True
        self.raw = raw
        new, self._fed = raw[self._fed:], len(raw)
        for c in new:
            if c == "\n":
                line, self._line, passing = self._line, "", self._passing
                self._passing = False
                if not passing and _follow_line(line):
                    self._suggest(line)
                else:
                    self.cleaner.feed(line + "\n")
                continue
            if self._passing:
                self.cleaner.feed(c)
                continue
            self._line += c
            if not _maybe_follow(self._line):
                self.cleaner.feed(self._line)
                self._line, self._passing = "", True

    def _suggest(self, line: str) -> None:
        parts = line.lstrip()[len(FOLLOW):].split("|")
        self.suggestions = [s for s in (label(p, SUGGESTION_MAX) for p in parts) if s][:MAX_SUGGESTIONS]

    def close(self) -> str:
        """The reply is complete: the held line is a follow-up line or text. Returns the final watch text."""
        if self._line:
            line, self._line = self._line, ""
            if _follow_line(line):
                self._suggest(line)
            else:
                self.cleaner.feed(line)
        return self.cleaner.close()

    def shown(self) -> str:
        """Claude's raw text without the follow-up line, for the Mac's terminal."""
        return "\n".join(l for l in self.raw.split("\n") if not _follow_line(l)).strip()
