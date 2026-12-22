"""Tools that run on the Mac: the user's macOS Shortcuts. Claude can list them freely; it runs one only after the
user allows that run on the watch (the tool's `always_ask` policy)."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

RESULT_MAX = 4000  # characters of a tool result for Claude
RUN_TIMEOUT = 120.0

LIST_SHORTCUTS = {
    "type": "custom",
    "name": "list_shortcuts",
    "description": "List the names of the macOS Shortcuts on the user's Mac. Read-only.",
    "input_schema": {"type": "object", "properties": {}},
    "permission_policy": {"type": "auto"},
}

RUN_SHORTCUT = {
    "type": "custom",
    "name": "run_shortcut",
    "description": ("Run one of the user's macOS Shortcuts on their Mac, optionally with text input, and return its "
                    "output. Shortcuts can do anything the user built them for (lights, messages, reminders, "
                    "files), so the user approves each run on their watch."),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The shortcut's exact name, as list_shortcuts returns it"},
            "input": {"type": "string", "description": "Optional text passed to the shortcut as its input"},
        },
        "required": ["name"],
    },
    "permission_policy": {"type": "always_ask"},
}


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 3] + "..."


class MacTools:
    def __init__(self, enabled: bool = True, exe: str | None = None):
        self.enabled = enabled
        self.exe = exe or shutil.which("shortcuts")

    @property
    def available(self) -> bool:
        return self.enabled and self.exe is not None

    def describe(self, name: str, args: dict) -> str:
        """What the call does, in a few words, for the watch."""
        if name == "run_shortcut":
            s = f'Run the shortcut "{args.get("name", "?")}"'
            if args.get("input"):
                s += f' with "{_cut(str(args["input"]), 40)}"'
            return s
        if name == "list_shortcuts":
            return "Look at your shortcuts"
        return f"Use {name}"

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        """Runs a tool call: (text for Claude, is_error)."""
        if not self.available:
            return "macOS Shortcuts is not available on the bridge's computer.", True
        try:
            if name == "list_shortcuts":
                out = await self._run(["list"])
                names = [l for l in out.splitlines() if l.strip()]
                return _cut("\n".join(names) or "(no shortcuts)", RESULT_MAX), False
            if name == "run_shortcut":
                return await self._shortcut(str(args.get("name", "")), args.get("input"))
        except TimeoutError:
            return f"{name} took longer than {RUN_TIMEOUT:.0f} s and was stopped.", True
        except RuntimeError as e:
            return str(e), True
        return f"Unknown tool {name}.", True

    async def _shortcut(self, shortcut: str, text) -> tuple[str, bool]:
        if not shortcut:
            return "run_shortcut needs the shortcut's name.", True
        with tempfile.TemporaryDirectory(prefix="claude-watch-") as tmp:
            out = Path(tmp) / "output"
            args = ["run", shortcut, "--output-path", str(out)]
            if text:
                inp = Path(tmp) / "input.txt"
                inp.write_text(str(text))
                args += ["--input-path", str(inp)]
            await self._run(args)
            result = out.read_text(errors="replace").strip() if out.exists() else ""
        return _cut(result or f'Ran "{shortcut}" (it returned nothing).', RESULT_MAX), False

    async def _run(self, args: list[str]) -> str:
        p = await asyncio.create_subprocess_exec(self.exe, *args, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(), RUN_TIMEOUT)
        except TimeoutError:
            p.kill()
            await p.wait()
            raise
        if p.returncode != 0:
            raise RuntimeError(_cut(err.decode(errors="replace").strip() or f"shortcuts exited {p.returncode}", 500))
        return out.decode(errors="replace")
