"""The bridge: the watch on one side (an encrypted session over the app channel), Claude on the other.

Three tasks share one channel, as the SDK's own bridge does: the receiver reads frames, the sender writes the
queue in order (sealing each message as it goes, so counters follow the send order) and the ticker flushes reply
text and heartbeats. State lives here, so a watch that reconnects or loses track gets all of it again (`I`)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from . import proto
from .backend import Backend
from .proto import (APPROVAL, DONE, DOUBLE, ERROR, FINISHED, STOPPED, THINKING, WORKING, WRITING,
                    HostSession)
from .reply import Reply
from .text import label

HEARTBEAT = 4.0  # s without a frame to the watch before an H
FLUSH_BYTES = 60  # reply bytes worth a T message at once
FLUSH_WAIT = 0.4  # s after which fewer go too
TICK = 0.1
BUSY = (THINKING, WORKING, WRITING, APPROVAL)


def _no_app(e: BaseException) -> bool:
    return type(e).__name__ == "NoApp"


@dataclass
class Approval:
    aid: int
    call_id: str
    label: str


@dataclass
class Request:
    rid: int
    prompt: str
    state: int = THINKING
    status: str = ""
    reply: Reply = field(default_factory=Reply)
    sent: bytes = b""  # reply bytes the watch holds
    flushed: float = 0.0
    finished: bool = False
    stopping: bool = False
    approvals: list[Approval] = field(default_factory=list)
    task: asyncio.Task | None = None
    started: float = field(default_factory=time.monotonic)

    @property
    def busy(self) -> bool:
        return not self.finished


class TurnView:
    """The `Turn` a backend reports to; it goes quiet once the bridge has moved on from its request."""

    def __init__(self, bridge: Bridge, req: Request):
        self.bridge, self.req = bridge, req

    def _live(self) -> bool:
        return self.bridge.req is self.req and not self.req.finished

    def status(self, state: int, text: str = "") -> None:
        if self._live():
            self.bridge._status(self.req, state, text)

    def reply(self, raw: str) -> None:
        if self._live():
            self.req.reply.update(raw)
            if self.req.state == THINKING and self.req.reply.text:
                self.bridge._status(self.req, WRITING)

    def approval(self, call_id: str, text: str) -> None:
        if self._live():
            self.bridge._approval(self.req, call_id, text)

    def approval_closed(self, call_id: str) -> None:
        if self._live():
            self.bridge._approval_closed(self.req, call_id)

    def done(self, state: int, text: str = "") -> None:
        if self._live():
            self.bridge._done(self.req, state, text)


class Bridge:
    def __init__(self, channel, key: bytes, presets: list[str], backend: Backend, log=print,
                 clock=time.monotonic):
        self.ch, self.key, self.presets, self.backend = channel, key, presets, backend
        self.log, self.clock = log, clock
        self.host = HostSession(key)
        self.gen = 0  # session generation: queued messages of an earlier session are dropped
        self.queue: asyncio.Queue = asyncio.Queue()
        self.req: Request | None = None
        self.follow_ups: list[str] = []  # of the latest finished reply: what F asks
        self.last_sent = 0.0
        self.ok_sent: bool | None = None
        self.next_aid = 0
        self._halting: asyncio.Task | None = None
        self.connected = False

    # --- the three tasks --------------------------------------------------------------------------------------

    async def run(self) -> None:
        self.log("waiting for the watch: open Claude on it")
        await self.backend.check()
        async with asyncio.TaskGroup() as g:
            g.create_task(self._receiver())
            g.create_task(self._sender())
            g.create_task(self._ticker())

    async def _receiver(self) -> None:
        while True:
            m = await self.ch.recv()
            self.on_frame(m.data)

    async def _sender(self) -> None:
        while True:
            gen, raw, item = await self.queue.get()
            if gen != self.gen:
                continue
            if raw:
                frame = item
            elif self.host.ready:
                frame = self.host.seal(item)
            else:
                continue
            try:
                await self.ch.send(frame)
                self.last_sent = self.clock()
            except TimeoutError:
                self.log("the watch is out of reach: a message was lost (it asks again if it needs it)")
            except Exception as e:
                if not _no_app(e):
                    raise
                if self.connected:
                    self.log("the Claude app on the watch was closed")
                self._lost()

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            self.tick()

    # --- the watch's side --------------------------------------------------------------------------------------

    def _lost(self) -> None:
        self.host = HostSession(self.key)
        self.gen += 1
        self.connected = False

    def _raw(self, frame: bytes) -> None:
        self.queue.put_nowait((self.gen, True, frame))

    def send(self, plain: bytes) -> None:
        self.queue.put_nowait((self.gen, False, plain))

    def on_frame(self, frame: bytes) -> None:
        r = self.host.receive(frame)
        for note in r.notes:
            if note != "new session":
                self.log(note)
        if any(f[:3] == proto.ACCEPT for f in r.send):
            self.gen += 1  # a new handshake: what was queued for the old session is void
        for f in r.send:
            self._raw(f)
        if r.started:
            self.connected = True
            self.log("watch connected")
        for plain in r.messages:
            msg = proto.parse(plain)
            if msg is None:
                self.log(f"unknown message from the watch: {plain[:1]!r}")
            else:
                self.on_message(msg)

    def on_message(self, msg: proto.WatchMessage) -> None:
        match msg:
            case proto.Info():
                self.replay()
            case proto.Ask(rid, i):
                if i < len(self.presets):
                    self.start(rid, self.presets[i])
                else:
                    self.send(proto.status(rid, ERROR, "That prompt is gone: reopen the app"))
            case proto.FollowUp(rid, i):
                if i < len(self.follow_ups):
                    self.start(rid, self.follow_ups[i])
                else:
                    self.send(proto.status(rid, ERROR, "That follow-up is gone"))
            case proto.Answer(aid, allow):
                self.answer(aid, allow)
            case proto.Stop(rid):
                if self.req and self.req.rid == rid and self.req.busy:
                    self.log("stop asked on the watch")
                    self.req.stopping = True
                    self._halt(self.req)
            case proto.Clear():
                if self.req and self.req.busy:
                    self.req.stopping = True
                    self._halt(self.req)
                self.req, self.follow_ups = None, []
                self.backend.new_conversation()
                self.log("new conversation")

    def replay(self) -> None:
        """Everything the watch shows, from scratch: after the handshake, or when it lost track."""
        n = len(self.presets)
        for i, p in enumerate(self.presets):
            self.send(proto.preset(i, n, label(p, proto.LABEL_MAX)))
        r = self.req
        if r:
            shown = r.approvals[0] if r.approvals else None
            self.send(proto.status(r.rid, APPROVAL if shown else r.state, "" if shown else r.status))
            r.sent = b""
            self.flush(r, force=True)
            if r.finished:
                self._suggestions(r)
            if shown:
                self.send(proto.approval(shown.aid, r.rid, shown.label))
        self._heartbeat()

    def tick(self) -> None:
        r = self.req
        if r and not r.finished:
            self.flush(r)
        if not self.host.ready:
            return
        if self.backend.ok != self.ok_sent or self.clock() - self.last_sent >= HEARTBEAT:
            self._heartbeat()

    def _heartbeat(self) -> None:
        self.ok_sent = self.backend.ok
        self.last_sent = self.clock()  # the queued H counts: no second one before it goes
        self.send(proto.heartbeat(self.backend.ok))

    # --- requests ----------------------------------------------------------------------------------------------

    def start(self, rid: int, prompt: str) -> None:
        old = self.req
        if old and old.busy:
            old.stopping = True
            self._halt(old)
        self.req = req = Request(rid, prompt)
        self.log(f"> {prompt}")
        self.send(proto.status(rid, THINKING))
        req.task = asyncio.get_running_loop().create_task(self._run(req))

    async def _run(self, req: Request) -> None:
        if self._halting:
            await asyncio.shield(self._halting)
        try:
            await self.backend.ask(req.prompt, TurnView(self, req))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.log(f"Claude failed: {e}")
            TurnView(self, req).done(ERROR, _short(e))
            return
        TurnView(self, req).done(STOPPED if req.stopping else DONE)

    def _halt(self, req: Request) -> None:
        async def halt():
            try:
                await self.backend.stop()
            except Exception as e:
                self.log(f"could not stop Claude: {e}")
            if req.task and not req.task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(req.task), 10)
                except (TimeoutError, asyncio.CancelledError, Exception):
                    req.task.cancel()
            if self.req is req:
                TurnView(self, req).done(STOPPED)  # no-op if the turn already reported its end
            req.finished = True

        self._halting = asyncio.get_running_loop().create_task(halt())

    def _status(self, req: Request, state: int, text: str = "") -> None:
        if (req.state, req.status) == (state, text):
            return
        req.state, req.status = state, text
        if not req.approvals:
            self.send(proto.status(req.rid, state, label(text, proto.STATUS_MAX) if text else ""))

    def _approval(self, req: Request, call_id: str, text: str) -> None:
        self.next_aid = self.next_aid % 255 + 1
        a = Approval(self.next_aid, call_id, label(text, proto.APPROVAL_MAX))
        req.approvals.append(a)
        self.log(f"Claude asks to: {text} (answer on the watch)")
        if len(req.approvals) == 1:
            self.send(proto.approval(a.aid, req.rid, a.label))

    def _approval_closed(self, req: Request, call_id: str) -> None:
        first = req.approvals[0] if req.approvals else None
        req.approvals = [a for a in req.approvals if a.call_id != call_id]
        if first and first.call_id == call_id:
            self._next_approval(req)

    def _next_approval(self, req: Request) -> None:
        if req.approvals:
            a = req.approvals[0]
            self.send(proto.approval(a.aid, req.rid, a.label))
        else:
            self.send(proto.status(req.rid, req.state, label(req.status, proto.STATUS_MAX)))

    def answer(self, aid: int, allow: bool) -> None:
        req = self.req
        if not req or not req.approvals or req.approvals[0].aid != aid:
            return
        a = req.approvals.pop(0)
        self.log(f"{'allowed' if allow else 'denied'} on the watch: {a.label}")
        asyncio.get_running_loop().create_task(self._answer(a, allow))
        self._next_approval(req)

    async def _answer(self, a: Approval, allow: bool) -> None:
        try:
            await self.backend.answer(a.call_id, allow)
        except Exception as e:
            self.log(f"could not pass the answer on to Claude: {e}")

    def _done(self, req: Request, state: int, text: str = "") -> None:
        final = req.reply.close()
        self.flush(req, final=True)
        req.finished, req.state, req.status = True, state, text
        if req.approvals:
            req.approvals = []
        self.follow_ups = list(req.reply.suggestions)
        self._suggestions(req)
        self.send(proto.status(req.rid, state, label(text, proto.STATUS_MAX) if text else ""))
        self.send(proto.buzz({DONE: FINISHED, ERROR: DOUBLE}.get(state, proto.TICK)))
        took = self.clock() - req.started
        if state == DONE:
            self.log(f"< {req.reply.shown()}\n  ({took:.1f} s, {len(final.encode())} bytes on the watch)")
        elif state == ERROR:
            self.log(f"! {text or 'failed'}")
        else:
            self.log("stopped")

    def _suggestions(self, req: Request) -> None:
        s = req.reply.suggestions
        for i, text in enumerate(s):
            self.send(proto.suggestion(req.rid, i, len(s), text))

    def flush(self, req: Request, final: bool = False, force: bool = False) -> None:
        """Sends the reply text the watch does not hold yet: whole words while it streams, all of it at the end."""
        final = final or (force and req.finished)
        text = req.reply.text
        data = text.encode("utf-8")
        if req.reply.restarted or not data.startswith(req.sent):
            req.reply.restarted, req.sent = False, b""
        if final:
            target = data
        else:
            cut = max(text.rfind(" "), text.rfind("\n"))
            target = text[:cut].rstrip().encode("utf-8") if cut > 0 else b""
        new = len(target) - len(req.sent)
        now = self.clock()
        if not final and (new <= 0 or (not force and new < FLUSH_BYTES and now - req.flushed < FLUSH_WAIT)):
            return
        for m in proto.text_parts(req.rid, target[len(req.sent):].decode("utf-8"), len(req.sent), last=final):
            self.send(m)
        req.sent, req.flushed = target, now


def _short(e: Exception) -> str:
    s = str(e).strip().split("\n")[0] or type(e).__name__
    return s[:60]
