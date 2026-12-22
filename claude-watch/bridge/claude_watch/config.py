"""Where the bridge keeps its files, and what the user can configure.

~/.config/claude-watch/
    key          the pairing key, 64 hex digits (secret: it is also built into your watch app)
    config.json  presets, model, effort, tools (yours to edit; made on first run)
    agent.json   ids of the Managed Agents environment and agent this bridge created (personal, not secret)
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import crypto

HOME = Path(os.environ.get("CLAUDE_WATCH_HOME") or Path.home() / ".config" / "claude-watch")
KEY = HOME / "key"
CONFIG = HOME / "config.json"
AGENT = HOME / "agent.json"

# the key the watch app gets when it is built without one (`make build-dev`): public, so for the simulator only
DEV_KEY = b"claude-watch-dev-key-INSECURE!!!"

PRESETS = [
    "Teach me one surprising fact",
    "Give me a 1-minute breathing exercise",
    "What should I focus on next?",
    "Tell me a short joke",
    "Quiz me on something new",
    "Motivate me in two sentences",
]


@dataclass
class Config:
    presets: list[str] = field(default_factory=lambda: list(PRESETS))
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    # web search and fetch for Claude: off unless you turn it on (they also let web pages reach the conversation).
    # The web tools reach only the hosts in web_hosts, unless network is "unrestricted" (any host)
    web: bool = False
    web_hosts: list[str] = field(default_factory=list)
    network: str = "limited"
    # macOS Shortcuts as tools: Claude can list them, and run one after you allow it on the watch
    shortcuts: bool = True
    # for the Console link the bridge prints; your workspace id if the API key is not in the Default workspace
    workspace: str = "default"

    @classmethod
    def load(cls, path: Path = CONFIG) -> Config:
        if not path.exists():
            cfg = cls()
            cfg.save(path)
            return cfg
        raw = json.loads(path.read_text())
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        if not isinstance(cfg.presets, list) or not all(isinstance(p, str) for p in cfg.presets):
            raise ValueError(f"{path}: presets must be a list of strings")
        cfg.presets = [p for p in cfg.presets if p.strip()][:8]  # the watch holds 8
        if cfg.network not in ("limited", "unrestricted"):
            raise ValueError(f'{path}: network is "limited" or "unrestricted"')
        return cfg

    def save(self, path: Path = CONFIG) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n")


def _private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def new_key(path: Path = KEY, force: bool = False) -> bytes:
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists. A new key means rebuilding and reinstalling the watch app; "
                              "pass --force if that is what you want")
    key = secrets.token_bytes(32)
    _private(path, key.hex() + "\n")
    return key


def load_key(path: Path = KEY) -> bytes:
    try:
        key = bytes.fromhex(path.read_text().strip())
    except FileNotFoundError:
        raise FileNotFoundError(f"no pairing key at {path}: run 'claude-watch keygen' first") from None
    if len(key) != 32:
        raise ValueError(f"{path} must hold 64 hex digits")
    return key


def key_id(key: bytes) -> str:
    return crypto.kid(key).hex()


@dataclass
class AgentIds:
    environment_id: str = ""
    agent_id: str = ""
    version: int = 0
    spec_hash: str = ""

    @classmethod
    def load(cls, path: Path = AGENT) -> AgentIds:
        try:
            raw = json.loads(path.read_text())
        except FileNotFoundError:
            return cls()
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path = AGENT) -> None:
        _private(path, json.dumps(asdict(self), indent=2) + "\n")
