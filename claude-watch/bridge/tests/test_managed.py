"""ManagedBackend against a scripted stand-in for the Managed Agents API: the event shapes are those of the SDK's
models (anthropic.types.beta.sessions), built as plain objects."""

import asyncio
import itertools
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from claude_watch import proto
from claude_watch.config import AgentIds, Config
from claude_watch.managed import ManagedBackend, agent_spec, environment_config
from claude_watch.mac import MacTools

from fakewatch import until

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
ids = itertools.count(1)


def ev(type_, persist=True, **kw):
    return NS(type=type_, id=f"sevt_{next(ids)}" if persist else None, processed_at=NOW if persist else None, **kw)


def message(text, id_=None):
    e = ev("agent.message", content=[NS(type="text", text=text)])
    if id_:
        e.id = id_
    return e


def start(id_):
    return NS(type="event_start", event=NS(type="agent.message", id=id_))


def delta(id_, text, index=0):
    return NS(type="event_delta", event_id=id_, delta=NS(type="content_delta", index=index,
                                                           content=NS(type="text", text=text)))


def idle(reason="end_turn", details=None):
    return ev("session.status_idle", stop_reason=NS(type=reason), stop_details=details)


class Server:
    """Sessions, their history and live streams; `script` plays one turn per user.message."""

    def __init__(self, script):
        self.script = script
        self.history: list = []
        self.streams: list[asyncio.Queue] = []
        self.sent: list[dict] = []
        self.created: list[dict] = []
        self.drop_after: int | None = None  # end the next stream after this many events
        self.tasks = []

    def emit(self, e):
        if getattr(e, "id", None):
            self.history.append(e)
        for q in list(self.streams):
            q.put_nowait(e)

    async def wait_sent(self, pred):
        await until(lambda: any(pred(s) for s in self.sent), what="an event from the client")
        return next(s for s in self.sent if pred(s))

    # the API surface ManagedBackend uses
    async def create(self, **kw):
        self.created.append(kw)
        return NS(id=f"sesn_{len(self.created)}")

    def list(self, sid, **kw):
        async def gen():
            for e in list(self.history):
                yield e
        return gen()

    async def stream(self, sid, event_deltas=None):
        server = self

        class Stream:
            async def __aenter__(self):
                self.q = asyncio.Queue()
                self.left = server.drop_after
                server.drop_after = None
                server.streams.append(self.q)
                return self

            async def __aexit__(self, *exc):
                server.streams.remove(self.q)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.left == 0:
                    raise StopAsyncIteration
                if self.left:
                    self.left -= 1
                return await self.q.get()

        return Stream()

    async def send(self, sid, events):
        for e in events:
            self.sent.append(e)
            if e["type"] == "user.message":
                self.tasks.append(asyncio.create_task(self.script(self, e)))
            elif e["type"] == "user.interrupt":
                self.emit(idle())
            elif e["type"] in ("user.tool_confirmation", "user.custom_tool_result"):
                echo = ev(e["type"], **{k: v for k, v in e.items() if k != "type"})
                self.emit(echo)


class Client:
    def __init__(self, server):
        sessions = NS(create=server.create, events=NS(list=server.list, stream=server.stream, send=server.send))
        self.beta = NS(sessions=sessions)


class Recorder:
    """A Turn that remembers what it was told; allows or denies approvals as set."""

    def __init__(self, backend, allow=True):
        self.backend, self.allow = backend, allow
        self.states, self.replies, self.approvals, self.closed, self.end = [], [], [], [], None

    def status(self, state, text=""):
        self.states.append((state, text))

    def reply(self, raw):
        self.replies.append(raw)

    def approval(self, call_id, label):
        self.approvals.append((call_id, label))
        if self.allow is not None:
            asyncio.get_running_loop().create_task(self.backend.answer(call_id, self.allow))

    def approval_closed(self, call_id):
        self.closed.append(call_id)

    def done(self, state, text=""):
        self.end = (state, text)


class FakeTools(MacTools):
    def __init__(self):
        super().__init__(True, exe="/bin/true")
        self.calls = []

    async def call(self, name, args):
        self.calls.append((name, args))
        return "Lights are off.", False


async def plain_turn(s, msg):
    m = f"sevt_m{next(ids)}"
    s.emit(ev("session.status_running"))
    s.emit(start(m))
    s.emit(delta(m, "The answer "))
    s.emit(delta(m, "is 42."))
    s.emit(message("The answer is 42.\n>> Why 42? | Thanks", m))
    s.emit(idle())


async def tool_turn(s, msg):
    s.emit(ev("session.status_running"))
    s.emit(message("Turning the lights off.", "m1"))
    call = ev("agent.custom_tool_use", name="run_shortcut", input={"name": "Lights off"},
              evaluated_permission="ask")
    s.emit(call)
    conf = await s.wait_sent(lambda e: e.get("tool_use_id") == call.id)
    if conf["result"] == "allow":
        await s.wait_sent(lambda e: e.get("custom_tool_use_id") == call.id)
        s.emit(message("Done, they are off.", "m2"))
    else:
        s.emit(ev("user.custom_tool_result", custom_tool_use_id=call.id))  # the server's error result
        s.emit(message("OK, I left them on.", "m2"))
    s.emit(idle())


async def slow_turn(s, msg):
    s.emit(ev("session.status_running"))
    s.emit(start("m1"))
    s.emit(delta("m1", "Thinking about "))  # then nothing: the client interrupts


class ManagedTest(unittest.IsolatedAsyncioTestCase):
    def backend(self, script):
        self.server = Server(script)
        self.tools = FakeTools()
        ids_ = AgentIds("env_1", "agent_1", 3, "x")
        b = ManagedBackend(Client(self.server), ids_, self.tools, log=lambda m: None, clock=lambda: "Tue 12:00")
        return b

    async def test_a_reply_streams_then_settles(self):
        b = self.backend(plain_turn)
        t = Recorder(b)
        await asyncio.wait_for(b.ask("Meaning of life?", t), 5)
        self.assertEqual(t.end, (proto.DONE, ""))
        self.assertEqual(t.replies[:2], ["The answer ", "The answer is 42."])
        self.assertEqual(t.replies[-1], "The answer is 42.\n>> Why 42? | Thanks")
        sent = self.server.sent[0]
        self.assertEqual(sent["content"][0]["text"], "[Tue 12:00]\nMeaning of life?")
        created = self.server.created[0]
        self.assertEqual(created["agent"], {"type": "agent", "id": "agent_1", "version": 3})
        self.assertEqual(created["async_tools"], {"type": "enabled"})

    async def test_the_session_carries_on_until_a_new_chat(self):
        b = self.backend(plain_turn)
        await b.ask("one", Recorder(b))
        t = Recorder(b)
        await b.ask("two", t)
        self.assertEqual(len(self.server.created), 1)
        self.assertEqual(t.replies[-1], "The answer is 42.\n>> Why 42? | Thanks")  # not the first turn's again
        b.new_conversation()
        await b.ask("three", Recorder(b))
        self.assertEqual(len(self.server.created), 2)

    async def test_an_allowed_shortcut_runs_once_after_the_echo(self):
        b = self.backend(tool_turn)
        t = Recorder(b, allow=True)
        await asyncio.wait_for(b.ask("Lights off", t), 5)
        self.assertEqual(t.approvals[0][1], 'Run the shortcut "Lights off"')
        self.assertEqual(self.tools.calls, [("run_shortcut", {"name": "Lights off"})])
        result = next(e for e in self.server.sent if e["type"] == "user.custom_tool_result")
        self.assertEqual(result["content"][0]["text"], "Lights are off.")
        self.assertFalse(result["is_error"])
        self.assertIn((proto.WORKING, 'Run the shortcut "Lights off"'), t.states)
        self.assertEqual(t.replies[-1], "Turning the lights off.\n\nDone, they are off.")
        self.assertEqual(t.end[0], proto.DONE)

    async def test_a_denied_shortcut_never_runs(self):
        b = self.backend(tool_turn)
        t = Recorder(b, allow=False)
        await asyncio.wait_for(b.ask("Lights off", t), 5)
        conf = next(e for e in self.server.sent if e["type"] == "user.tool_confirmation")
        self.assertEqual((conf["result"], conf["deny_message"]), ("deny", "The user said no on their watch."))
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(t.replies[-1], "Turning the lights off.\n\nOK, I left them on.")

    async def test_a_dropped_stream_is_picked_up_from_the_history(self):
        b = self.backend(tool_turn)
        self.server.drop_after = 3  # the stream ends right after the tool call
        t = Recorder(b, allow=True)
        await asyncio.wait_for(b.ask("Lights off", t), 10)
        self.assertEqual(len(self.tools.calls), 1)
        self.assertEqual(len(t.approvals), 1)
        self.assertEqual(t.end[0], proto.DONE)

    async def test_stop_interrupts(self):
        b = self.backend(slow_turn)
        t = Recorder(b)
        task = asyncio.create_task(b.ask("Long one", t))
        await until(lambda: t.replies)
        await b.stop()
        await asyncio.wait_for(task, 5)
        self.assertEqual(t.end, (proto.STOPPED, ""))
        self.assertEqual(self.server.sent[-1], {"type": "user.interrupt"})

    async def test_refusal_and_errors_end_the_turn_with_a_reason(self):
        async def refused(s, msg):
            s.emit(idle("end_turn", NS(type="refusal")))

        async def failed(s, msg):
            s.emit(ev("session.error", error=NS(type="model_overloaded_error", message="Overloaded")))
            s.emit(idle("retries_exhausted"))

        for script, want in ((refused, "Claude declined this one"), (failed, "Overloaded")):
            b = self.backend(script)
            t = Recorder(b)
            await asyncio.wait_for(b.ask("x", t), 5)
            self.assertEqual(t.end, (proto.ERROR, want))


class SpecTest(unittest.TestCase):
    def test_default_agent_has_no_sandbox_tools_and_asks_before_shortcuts(self):
        spec = agent_spec(Config())
        self.assertEqual(spec["model"], {"id": "claude-opus-5-6", "effort": "medium"})
        names = {t.get("name", t["type"]): t for t in spec["tools"]}
        self.assertEqual(set(names), {"list_shortcuts", "run_shortcut"})
        self.assertEqual(names["run_shortcut"]["permission_policy"], {"type": "always_ask"})
        self.assertIn(">> ", spec["system"])

    def test_web_turns_on_only_the_web_tools(self):
        spec = agent_spec(Config(web=True, shortcuts=False))
        (toolset,) = spec["tools"]
        self.assertEqual(toolset["default_config"]["enabled"], False)
        self.assertEqual({c["name"] for c in toolset["configs"] if c["enabled"]}, {"web_search", "web_fetch"})
        env = environment_config(Config(web=True, web_hosts=["en.wikipedia.org"]))
        self.assertEqual(env["networking"]["type"], "limited")
        self.assertEqual(env["networking"]["allowed_hosts"], ["en.wikipedia.org"])


if __name__ == "__main__":
    unittest.main()
