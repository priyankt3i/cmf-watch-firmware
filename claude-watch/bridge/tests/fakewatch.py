"""The watch's side of PROTOCOL.md in Python, and an in-memory channel: the bridge's tests talk to this."""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass

from claude_watch import crypto, proto


@dataclass(frozen=True)
class Message:
    seq: int
    slot: int
    data: bytes


class FakeWatch:
    def __init__(self, key: bytes, launch: int = 1):
        self.key, self.launch, self.handshakes = key, launch, 0
        self.nw = b""
        self.ks: bytes | None = None
        self.tx = self.rx = 0
        self.presets: dict[int, str] = {}
        self.rid, self.state, self.status = 0, None, ""
        self.text, self.last = b"", False
        self.suggestions: dict[int, str] = {}
        self.approval: tuple[int, str] | None = None
        self.buzzes: list[int] = []
        self.heartbeats: list[int] = []
        self.rehellos = 0
        self.lost_track = 0  # T at an offset the watch did not hold
        self.messages: list[bytes] = []

    def hello(self) -> bytes:
        self.handshakes += 1
        self.nw = struct.pack("<HHI", self.launch, self.handshakes, 1766400000)
        self.ks = None
        return proto.hello(crypto.kid(self.key), self.nw)

    def seal(self, plain: bytes) -> bytes:
        self.tx += 1
        return proto.data(self.ks, crypto.W, self.tx, plain)

    def from_mac(self, f: bytes) -> None:
        kind = f[:3]
        if kind == proto.ACCEPT:
            nh, tag = f[3:11], f[11:27]
            ks = crypto.hchacha20(self.key, self.nw + nh)
            if crypto.open_(ks, crypto.nonce(crypto.H, 0), proto.ACCEPT + self.nw + nh, tag) == b"":
                self.ks, self.tx, self.rx = ks, 0, 0
        elif kind == proto.REHELLO:
            self.rehellos += 1
        elif kind == proto.DATA and self.ks:
            opened = proto.open_data(self.ks, crypto.H, f)
            assert opened is not None, "a data frame the watch cannot open"
            ctr, plain = opened
            assert ctr > self.rx, "counter went back"
            self.rx = ctr
            self.messages.append(plain)
            self.apply(plain)

    def _ours(self, rid: int) -> bool:
        if self.rid == 0:
            self.rid = rid
        return rid == self.rid

    def apply(self, m: bytes) -> None:
        k = m[:1]
        if k == b"P":
            if m[1] == 0:
                self.presets = {}
            self.presets[m[1]] = m[3:].decode()
        elif k == b"H":
            self.heartbeats.append(m[1])
        elif k == b"B":
            self.buzzes.append(m[1])
        elif k == b"S" and self._ours(m[1]):
            self.state, self.status = m[2], m[3:].decode()
            if self.state != proto.APPROVAL:
                self.approval = None
        elif k == b"T" and self._ours(m[1]):
            off, last, part = struct.unpack_from("<H", m, 2)[0], m[4], m[5:]
            if off == 0:
                self.text, self.suggestions = b"", {}
            if off != len(self.text):
                self.lost_track += 1
                return
            self.text += part
            self.last = bool(last)
        elif k == b"G" and self._ours(m[1]):
            if m[2] == 0:
                self.suggestions = {}
            self.suggestions[m[2]] = m[4:].decode()
        elif k == b"Q" and self._ours(m[2]):
            self.approval = (m[1], m[3:].decode())
            self.state = proto.APPROVAL

    # what the watch sends
    def ask(self, preset: int) -> bytes:
        self.rid = self.rid % 255 + 1
        self.text, self.suggestions, self.last = b"", {}, False
        return self.seal(bytes([ord("A"), self.rid, preset]))

    def follow(self, i: int) -> bytes:
        self.rid = self.rid % 255 + 1
        self.text, self.suggestions, self.last = b"", {}, False
        return self.seal(bytes([ord("F"), self.rid, i]))


class FakeChannel:
    def __init__(self, watch: FakeWatch):
        self.watch = watch
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[bytes] = []
        self.no_app = False

    async def send(self, data: bytes, timeout: float = 10.0) -> None:
        if self.no_app:
            raise type("NoApp", (Exception,), {})()
        self.sent.append(data)
        self.watch.from_mac(data)

    async def recv(self, timeout: float | None = None) -> Message:
        return Message(0, 0, await self.inbox.get())

    async def drop(self) -> None:
        pass

    def push(self, frame: bytes) -> None:
        self.inbox.put_nowait(frame)


async def until(cond, timeout: float = 5.0, what: str = "") -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what or cond}")
        await asyncio.sleep(0.005)
