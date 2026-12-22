"""claude-watch: the Mac end of Claude on the watch.

  claude-watch keygen              make the pairing key (once; the watch app is built with it)
  claude-watch setup               create or update the Claude agent (once, and after editing config.json)
  claude-watch run --address ADDR  bridge the watch at ADDR to Claude (macOS: the id `wp2apps scan` shows)
  claude-watch run --sim 7600      bridge the simulator (scripts/sim --tcp 7600) instead
  claude-watch info                where the files are, the key id, the presets
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from . import config
from .backend import EchoBackend
from .bridge import Bridge
from .config import AgentIds, Config

LOGIN = ("Claude needs credentials on this Mac: run 'ant auth login' (the Anthropic CLI, "
         "https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart) or set ANTHROPIC_API_KEY.")


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def _client():
    import anthropic
    try:
        return anthropic.AsyncAnthropic()
    except anthropic.AnthropicError as e:
        sys.exit(f"{LOGIN}\n({e})")


async def _setup(cfg: Config):
    import anthropic
    client = _client()
    try:
        ids = await config_agent(client, cfg)
    except anthropic.AuthenticationError:
        sys.exit(LOGIN)
    return client, ids


async def config_agent(client, cfg: Config) -> AgentIds:
    from .managed import ensure_agent
    return await ensure_agent(client, cfg, AgentIds.load(), log)


def cmd_keygen(a) -> None:
    try:
        key = config.new_key(force=a.force)
    except FileExistsError as e:
        sys.exit(str(e))
    print(f"pairing key written to {config.KEY} (key id {config.key_id(key)})")
    print("Keep it private: anyone with it can talk to your watch app. Build the app with it: make build")


def cmd_setup(a) -> None:
    cfg = Config.load()
    _, ids = asyncio.run(_setup(cfg))
    print(f"agent {ids.agent_id} version {ids.version}, environment {ids.environment_id}")
    print(f"model {cfg.model} (effort {cfg.effort}); web {'on' if cfg.web else 'off'}; "
          f"shortcuts {'on' if cfg.shortcuts else 'off'}")


def cmd_info(a) -> None:
    cfg = Config.load()
    print(f"files: {config.HOME}")
    try:
        print(f"key id: {config.key_id(config.load_key())}")
    except (FileNotFoundError, ValueError) as e:
        print(f"key: {e}")
    ids = AgentIds.load()
    print(f"agent: {ids.agent_id or '(not set up)'} v{ids.version}")
    print("presets:")
    for p in cfg.presets:
        print(f"  - {p}")


def cmd_run(a) -> None:
    cfg = Config.load()
    if a.dev_key:
        if not a.sim:
            sys.exit("--dev-key is for the simulator: the dev key is public, so a watch app built with it is open to "
                     "anyone nearby. Build yours with your own key (make build).")
        key = config.DEV_KEY
    else:
        key = config.load_key()
    asyncio.run(_run(a, cfg, key))


async def _run(a, cfg: Config, key: bytes) -> None:
    from wp2apps.channel import Channel, SimChannel

    if a.backend == "echo":
        backend = EchoBackend(delay=0.08)
        log("echo backend: no Claude, canned answers")
    else:
        from .mac import MacTools
        from .managed import ManagedBackend
        client, ids = await _setup(cfg)
        tools = MacTools(cfg.shortcuts)
        if cfg.shortcuts and not tools.available:
            log("macOS Shortcuts not found: Claude's shortcut tools will report that")
        backend = ManagedBackend(client, ids, tools, log, cfg.workspace)
    ch = SimChannel(a.sim) if a.sim else Channel(address=a.address, hci_port=a.hci_port, channel_key=True)
    log(f"key id {config.key_id(key)}; {len(cfg.presets)} presets; " +
        (f"simulator on port {a.sim}" if a.sim else f"watch {a.address or 'on hci ' + str(a.hci_port)}"))
    try:
        await Bridge(ch, key, cfg.presets, backend, log).run()
    finally:
        await ch.drop()


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="claude-watch", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen", help="make the pairing key")
    k.add_argument("--force", action="store_true", help="replace an existing key (rebuild the app after)")
    k.set_defaults(fn=cmd_keygen)
    sub.add_parser("setup", help="create or update the Claude agent").set_defaults(fn=cmd_setup)
    sub.add_parser("info", help="files, key id, presets").set_defaults(fn=cmd_info)
    r = sub.add_parser("run", help="bridge the watch to Claude")
    where = r.add_mutually_exclusive_group(required=True)
    where.add_argument("--address", help="the watch's BLE address (macOS: its id from `wp2apps scan`)")
    where.add_argument("--hci-port", type=int, help="an HCI controller over TCP (the emulator's)")
    where.add_argument("--sim", type=int, metavar="PORT", help="the simulator's --tcp port")
    r.add_argument("--backend", choices=["managed", "echo"], default="managed",
                   help="managed: Claude through Managed Agents (default); echo: canned answers, no account")
    r.add_argument("--dev-key", action="store_true", help="the public dev key (simulator only)")
    r.set_defaults(fn=cmd_run)
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except KeyboardInterrupt:
        pass
    except (FileNotFoundError, ValueError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
