import asyncio
import unittest

from claude_watch import crypto, proto
from claude_watch.backend import BrokenBackend, EchoBackend
from claude_watch.bridge import Bridge

from fakewatch import FakeChannel, FakeWatch, until

KEY = bytes(range(32))
PRESETS = ["What's the weather?", "Run my shortcut", "Tell me a joke"]


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.watch = FakeWatch(KEY)
        self.ch = FakeChannel(self.watch)
        self.logs: list[str] = []
        self.backend = EchoBackend(delay=0.002)
        self.bridge = Bridge(self.ch, KEY, PRESETS, self.backend, log=self.logs.append)
        self.task = asyncio.create_task(self.bridge.run())

    async def asyncTearDown(self):
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass

    async def connect(self):
        self.ch.push(self.watch.hello())
        await until(lambda: self.watch.ks is not None, what="accept")
        self.ch.push(self.watch.seal(b"I\x01\x01\x00"))
        await until(lambda: self.watch.heartbeats, what="whole state")

    async def test_handshake_sends_the_whole_state(self):
        await self.connect()
        self.assertEqual(self.watch.presets, dict(enumerate(PRESETS)))
        self.assertEqual(self.watch.heartbeats[-1], 1)
        self.assertIn("watch connected", self.logs)

    async def test_a_question_streams_its_answer_and_follow_ups(self):
        await self.connect()
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.DONE, what="done")
        text = self.watch.text.decode()
        self.assertTrue(text.startswith("This is the echo backend, turn 1. You asked: What's the weather?"))
        self.assertNotIn(">>", text)
        self.assertTrue(self.watch.last)
        self.assertEqual(self.watch.suggestions, {0: "Tell me more", 1: "Another one", 2: "Thanks!"})
        self.assertEqual(self.watch.buzzes[-1], proto.FINISHED)
        self.assertEqual(self.watch.lost_track, 0)
        # it came in several parts, each a run of whole words
        parts = [m for m in self.watch.messages if m[:1] == b"T"]
        self.assertGreater(len(parts), 1)

    async def test_a_follow_up_asks_the_suggestion(self):
        await self.connect()
        self.ch.push(self.watch.ask(2))
        await until(lambda: self.watch.state == proto.DONE)
        self.ch.push(self.watch.follow(1))
        await until(lambda: self.watch.state == proto.DONE and b"Another one" in self.watch.text, what="follow-up")
        self.assertIn(b"turn 2", self.watch.text)

    async def test_an_approval_waits_for_the_watch(self):
        await self.connect()
        self.ch.push(self.watch.ask(1))
        await until(lambda: self.watch.approval, what="approval")
        aid, label = self.watch.approval
        self.assertEqual(label, 'Run the shortcut "Lights off"')
        await asyncio.sleep(0.05)
        self.assertEqual(self.watch.state, proto.APPROVAL)  # nothing moves on without an answer
        self.ch.push(self.watch.seal(bytes([ord("Y"), aid])))
        await until(lambda: self.watch.state == proto.DONE)
        self.assertIsNone(self.watch.approval)
        self.assertTrue(any("allowed on the watch" in l for l in self.logs))

    async def test_a_stale_answer_is_ignored(self):
        await self.connect()
        self.ch.push(self.watch.ask(1))
        await until(lambda: self.watch.approval)
        aid, _ = self.watch.approval
        self.ch.push(self.watch.seal(bytes([ord("Y"), (aid + 7) % 256])))
        await asyncio.sleep(0.05)
        self.assertEqual(self.watch.state, proto.APPROVAL)

    async def test_stop(self):
        self.backend.delay = 0.02
        await self.connect()
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.WRITING)
        self.ch.push(self.watch.seal(bytes([ord("X"), self.watch.rid])))
        await until(lambda: self.watch.state == proto.STOPPED, what="stopped")

    async def test_a_new_question_replaces_a_running_one(self):
        self.backend.delay = 0.02
        await self.connect()
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.WRITING)
        self.ch.push(self.watch.ask(2))
        await until(lambda: self.watch.state == proto.DONE, what="second answer")
        self.assertIn(b"Tell me a joke", self.watch.text)
        self.assertEqual(self.watch.lost_track, 0)

    async def test_a_watch_that_lost_track_gets_everything_again(self):
        await self.connect()
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.DONE)
        full = self.watch.text
        self.watch.text, self.watch.rid, self.watch.suggestions = b"", 0, {}  # as after a relaunch
        self.ch.push(self.watch.seal(b"I\x01\x01\x00"))
        await until(lambda: self.watch.text == full, what="replayed reply")
        self.assertEqual(len(self.watch.suggestions), 3)
        self.assertNotEqual(self.watch.rid, 0)

    async def test_new_chat(self):
        await self.connect()
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.DONE)
        self.ch.push(self.watch.seal(b"C"))
        await until(lambda: "new conversation" in self.logs)
        self.assertIsNone(self.bridge.req)
        self.assertEqual(self.backend.turns, 0)

    async def test_a_watch_with_another_key_is_told_in_the_log(self):
        other = FakeWatch(bytes(32))
        self.ch.push(other.hello())
        await until(lambda: any("another key" in l for l in self.logs))
        self.assertEqual(self.ch.sent, [])

    async def test_frames_without_a_session_ask_for_a_hello(self):
        await self.connect()
        stranger = FakeWatch(KEY)
        stranger.ks, stranger.nw = bytes(32), b"\0" * 8
        self.ch.push(stranger.seal(b"I\x01\x01\x00"))
        await until(lambda: self.watch.rehellos == 1, what="rehello")

    async def test_replayed_frames_are_dropped(self):
        await self.connect()
        frame = self.watch.ask(0)
        self.ch.push(frame)
        await until(lambda: self.watch.state == proto.DONE)
        self.ch.push(frame)
        await until(lambda: any("replayed" in l for l in self.logs))
        self.assertEqual(self.backend.turns, 1)

    async def test_heartbeats_say_when_claude_is_down(self):
        self.task.cancel()
        self.bridge = Bridge(self.ch, KEY, PRESETS, BrokenBackend(), log=self.logs.append)
        self.task = asyncio.create_task(self.bridge.run())
        await self.connect()
        self.assertEqual(self.watch.heartbeats[-1], 0)
        self.ch.push(self.watch.ask(0))
        await until(lambda: self.watch.state == proto.ERROR)
        self.assertEqual(self.watch.status, "Claude is unreachable from the Mac")

    async def test_a_closed_app_ends_the_session(self):
        await self.connect()
        self.ch.no_app = True
        self.ch.push(self.watch.ask(0))
        await until(lambda: not self.bridge.host.ready, what="session dropped")
        self.ch.no_app = False
        await self.connect()  # the app opens again: a new handshake, everything again
        self.assertEqual(len(self.watch.presets), 3)


if __name__ == "__main__":
    unittest.main()
