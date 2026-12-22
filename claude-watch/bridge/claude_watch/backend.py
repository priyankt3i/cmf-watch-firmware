"""What the bridge needs from Claude, and a stand-in that needs no account (for the simulator and the tests).

A backend runs one turn at a time: `ask` gets the prompt and a `Turn` to report on, and returns when the turn is
over. The bridge cancels the task of a turn it no longer wants, after `stop`."""

from __future__ import annotations

import asyncio
from typing import Protocol

from .proto import DONE, ERROR, STOPPED, THINKING, WORKING


class Turn(Protocol):
    """Reports of one turn. Calls for a turn the bridge has moved on from are ignored."""

    def status(self, state: int, text: str = "") -> None: ...

    def reply(self, raw: str) -> None:
        """Claude's whole reply so far (it grows; a rewrite is allowed)."""

    def approval(self, call_id: str, label: str) -> None:
        """Claude wants to do `label`: ask on the watch, answer with `Backend.answer`."""

    def approval_closed(self, call_id: str) -> None:
        """The approval no longer waits (answered elsewhere, or the call was closed)."""

    def done(self, state: int, text: str = "") -> None:
        """The turn is over: DONE, ERROR (text says why) or STOPPED."""


class Backend(Protocol):
    ok: bool  # Claude is reachable

    async def check(self) -> None: ...

    async def ask(self, prompt: str, turn: Turn) -> None: ...

    async def answer(self, call_id: str, allow: bool) -> None: ...

    async def stop(self) -> None: ...

    def new_conversation(self) -> None: ...


class EchoBackend:
    """Answers without Claude: shows the watch side working end to end. A prompt that mentions 'shortcut' asks for
    an approval first."""

    def __init__(self, delay: float = 0.05):
        self.ok = True
        self.delay = delay
        self.turns = 0
        self._answers: dict[str, asyncio.Future] = {}
        self._stopping = False

    async def check(self) -> None:
        self.ok = True

    async def ask(self, prompt: str, turn: Turn) -> None:
        self.turns += 1
        self._stopping = False
        turn.status(THINKING)
        await asyncio.sleep(self.delay * 4)
        if "shortcut" in prompt.lower():
            call = f"call{self.turns}"
            fut = self._answers[call] = asyncio.get_running_loop().create_future()
            turn.approval(call, 'Run the shortcut "Lights off"')
            allowed = await fut
            turn.status(WORKING, "Running Lights off" if allowed else "Not allowed")
            await asyncio.sleep(self.delay * 4)
        words = (f"This is the echo backend, turn {self.turns}. You asked: {prompt}. With Claude connected, "
                 "the answer streams here while it is written, and the crown scrolls it.").split(" ")
        raw = ""
        for w in words:
            if self._stopping:
                turn.done(STOPPED)
                return
            raw += ("" if not raw else " ") + w
            turn.reply(raw)
            await asyncio.sleep(self.delay)
        turn.reply(raw + "\n>> Tell me more | Another one | Thanks!")
        turn.done(DONE)

    async def answer(self, call_id: str, allow: bool) -> None:
        fut = self._answers.pop(call_id, None)
        if fut and not fut.done():
            fut.set_result(allow)

    async def stop(self) -> None:
        self._stopping = True
        for fut in self._answers.values():
            if not fut.done():
                fut.set_result(False)
        self._answers.clear()

    def new_conversation(self) -> None:
        self.turns = 0


class BrokenBackend(EchoBackend):
    """Claude unreachable: for the tests of the error path."""

    def __init__(self):
        super().__init__()
        self.ok = False

    async def check(self) -> None:
        self.ok = False

    async def ask(self, prompt: str, turn: Turn) -> None:
        turn.status(THINKING)
        turn.done(ERROR, "Claude is unreachable from the Mac")
