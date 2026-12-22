"""Frames, the Mac's side of the session and the app messages of PROTOCOL.md."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

from . import crypto

HELLO, ACCEPT, DATA, REHELLO = b"c1H", b"c1A", b"c1E", b"c1R"
VERSION = 1
MSG_MAX = 128
PLAIN_MAX = MSG_MAX - 7 - crypto.TAG  # 105

# request states (S messages)
IDLE, THINKING, WORKING, WRITING, DONE, APPROVAL, ERROR, STOPPED = range(8)
# buzz patterns (B messages)
TICK, DOUBLE, ALERT, FINISHED = range(4)

TEXT_PART = 100  # bytes of reply text per T message
REPLY_MAX = 2000  # what the watch holds
LABEL_MAX, SUGGESTION_MAX, APPROVAL_MAX, STATUS_MAX = 40, 32, 96, 64


def hello(kid: bytes, nw: bytes) -> bytes:
    return HELLO + bytes([VERSION]) + kid + nw


def accept(ks: bytes, nw: bytes, nh: bytes) -> bytes:
    tag = crypto.seal(ks, crypto.nonce(crypto.H, 0), ACCEPT + nw + nh, b"")
    return ACCEPT + nh + tag


def data(ks: bytes, direction: int, ctr: int, plain: bytes) -> bytes:
    if not 1 <= len(plain) <= PLAIN_MAX:
        raise ValueError(f"app message must be 1..{PLAIN_MAX} bytes, got {len(plain)}")
    head = DATA + struct.pack("<I", ctr)
    return head + crypto.seal(ks, crypto.nonce(direction, ctr), head, plain)


def open_data(ks: bytes, direction: int, frame: bytes) -> tuple[int, bytes] | None:
    if len(frame) < 7 + crypto.TAG + 1 or frame[:3] != DATA:
        return None
    ctr = struct.unpack_from("<I", frame, 3)[0]
    plain = crypto.open_(ks, crypto.nonce(direction, ctr), frame[:7], frame[7:])
    return None if plain is None else (ctr, plain)


@dataclass
class Received:
    """What one frame from the watch led to."""

    send: list[bytes] = field(default_factory=list)  # frames to send back now (accept, rehello)
    messages: list[bytes] = field(default_factory=list)  # decrypted app messages
    notes: list[str] = field(default_factory=list)  # for the log
    started: bool = False  # a new session started (the watch's first data frame decrypted)


class HostSession:
    """The Mac's end: answers hellos, opens the watch's data frames, seals its own."""

    def __init__(self, key: bytes, random=os.urandom):
        if len(key) != 32:
            raise ValueError("the pairing key is 32 bytes")
        self.key, self.kid, self.random = key, crypto.kid(key), random
        self.ks: bytes | None = None
        self.nw: bytes | None = None
        self.tx = 0  # last counter sent
        self.rx = 0  # last counter accepted
        self.proven = False  # the watch's first data frame decrypted: it holds K

    @property
    def ready(self) -> bool:
        return self.ks is not None and self.proven

    def receive(self, frame: bytes) -> Received:
        out = Received()
        kind = frame[:3]
        if kind == HELLO:
            if len(frame) != 16 or frame[3] != VERSION:
                out.notes.append(f"hello of another version or size ({frame[3:4].hex()}, {len(frame)} bytes)")
                return out
            if frame[4:8] != self.kid:
                out.notes.append("the watch app was built with another key: rebuild and reinstall it "
                                 "(make build install), or use that key")
                return out
            nw = frame[8:16]
            nh = self.random(8)
            if nw != self.nw:
                out.notes.append("new session")
            self.nw, self.ks = nw, crypto.hchacha20(self.key, nw + nh)
            self.tx, self.rx, self.proven = 0, 0, False
            out.send.append(accept(self.ks, nw, nh))
        elif kind == DATA:
            opened = open_data(self.ks, crypto.W, frame) if self.ks else None
            if opened is None:
                out.notes.append("data frame without a session or with a bad tag: asking for a hello")
                out.send.append(REHELLO)
                return out
            ctr, plain = opened
            if ctr <= self.rx:
                out.notes.append(f"replayed or old frame (counter {ctr} <= {self.rx}): dropped")
                return out
            self.rx = ctr
            if not self.proven:
                self.proven = out.started = True
            out.messages.append(plain)
        return out

    def seal(self, plain: bytes) -> bytes:
        if not self.ready:
            raise RuntimeError("no session with the watch")
        self.tx += 1
        return data(self.ks, crypto.H, self.tx, plain)


# --- app messages, Mac -> watch --------------------------------------------------------------------------------


def _utf8(text: str, limit: int) -> bytes:
    """`text` as UTF-8, cut at a character boundary to at most `limit` bytes."""
    b = text.encode("utf-8")
    if len(b) <= limit:
        return b
    b = b[:limit]
    while b and (b[-1] & 0xC0) == 0x80:  # a continuation byte: drop the partial character
        b = b[:-1]
    if b and b[-1] >= 0xC0:
        b = b[:-1]
    return b


def heartbeat(claude_ok: bool) -> bytes:
    return b"H" + bytes([1 if claude_ok else 0])


def preset(idx: int, total: int, label: str) -> bytes:
    return b"P" + bytes([idx, total]) + _utf8(label, LABEL_MAX)


def status(rid: int, state: int, text: str = "") -> bytes:
    return b"S" + bytes([rid, state]) + _utf8(text, STATUS_MAX)


def text_part(rid: int, offset: int, part: bytes, last: bool) -> bytes:
    if len(part) > TEXT_PART:
        raise ValueError("text part too long")
    return b"T" + bytes([rid]) + struct.pack("<H", offset) + bytes([1 if last else 0]) + part


def text_parts(rid: int, text: str, offset: int = 0, last: bool = True) -> list[bytes]:
    """`text` (already for the watch) as T messages from byte `offset`, cut at character boundaries."""
    b = text.encode("utf-8")
    out, i = [], 0
    while i < len(b) or (last and not out):
        part = _utf8(b[i:].decode("utf-8"), TEXT_PART)
        i += len(part)
        out.append(text_part(rid, offset + i - len(part), part, last and i >= len(b)))
        if not part:
            break
    return out


def suggestion(rid: int, idx: int, total: int, label: str) -> bytes:
    return b"G" + bytes([rid, idx, total]) + _utf8(label, SUGGESTION_MAX)


def approval(aid: int, rid: int, label: str) -> bytes:
    return b"Q" + bytes([aid, rid]) + _utf8(label, APPROVAL_MAX)


def buzz(pattern: int) -> bytes:
    return b"B" + bytes([pattern])


# --- app messages, watch -> Mac --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Info:
    proto: int
    app_version: int
    flags: int


@dataclass(frozen=True)
class Ask:
    rid: int
    preset: int


@dataclass(frozen=True)
class FollowUp:
    rid: int
    idx: int


@dataclass(frozen=True)
class Answer:
    aid: int
    allow: bool


@dataclass(frozen=True)
class Stop:
    rid: int


@dataclass(frozen=True)
class Clear:
    pass


WatchMessage = Info | Ask | FollowUp | Answer | Stop | Clear


def parse(plain: bytes) -> WatchMessage | None:
    k, n = plain[:1], len(plain)
    if k == b"I" and n >= 4:
        return Info(plain[1], plain[2], plain[3])
    if k == b"A" and n == 3:
        return Ask(plain[1], plain[2])
    if k == b"F" and n == 3:
        return FollowUp(plain[1], plain[2])
    if k in (b"Y", b"N") and n == 2:
        return Answer(plain[1], k == b"Y")
    if k == b"X" and n == 2:
        return Stop(plain[1])
    if k == b"C" and n == 1:
        return Clear()
    return None
