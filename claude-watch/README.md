# claude-watch: Claude on the CMF Watch Pro 2

Tap a prompt on the watch. Claude answers on the watch, a reply streaming in as it is written, with up to three
follow-ups to tap next. When Claude wants to do something on your Mac (run one of your Shortcuts), the watch buzzes
and asks **Allow?**, and nothing runs until you tap Allow.

```text
 watch app  <── Bluetooth, encrypted ──>  Mac bridge  <── HTTPS ──>  Claude (Managed Agents)
 app/                                     bridge/                    agent "Claude Watch"
 (cmf-watch-sdk app,                      claude-watch run           + your macOS Shortcuts, run
  ~64 KB, installed over BLE)                                          on the Mac after Allow
```

- **No new firmware per change.** The watch runs the stock 1.0.0.73 firmware with the
  [cmf-watch-sdk](https://github.com/fmctools/cmf-watch-sdk) stub and App Loader, put on once. The Claude app
  installs into the loader over Bluetooth, and updates and removals go the same way. Every stock feature stays.
- **Step-by-step install on your watch:** [../docs/flashing-procedure.md](../docs/flashing-procedure.md).

## What is here

| Path | What |
|---|---|
| `app/` | The watch app (Rust, `no_std`): screens, model, protocol, storage. `cargo test` covers all but the device loop |
| `bridge/` | The Mac bridge (Python): `claude-watch keygen / setup / run / info`. Claude runs through Managed Agents |
| `PROTOCOL.md` | Wire protocol between the two, with the encryption (the SDK's channel is open to anyone in range) |
| `vectors/proto.json` | Test vectors both sides are checked against |
| `scripts/build` | Builds `target/claude.wp2app` |
| `scripts/sim` | Runs the app in the SDK's simulator (a window, or headless with screenshots) |

## Build and test (macOS)

```bash
xcode-select --install                     # git, make, a C compiler
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
rustup target add thumbv7em-none-eabi
rustup component add llvm-tools            # llvm-objcopy for the build
brew install uv resvg                      # Python tooling; the icon renderer

make sdk                                   # the SDK at the pinned commit, in .sdk/
make test                                  # 24 app tests + 34 bridge tests
```

Run it with no watch and no Claude account (two terminals):

```bash
make sim                                                            # the app in a window, port 7600
cd bridge && uv run claude-watch run --sim 7600 --dev-key --backend echo
```

In the window, the mouse is touch, the wheel or arrow keys are the crown, and Esc is the side button. The echo
backend sends canned answers. It asks **Allow?** when a prompt contains "shortcut".

With real Claude in the simulator: `ant auth login` (or set `ANTHROPIC_API_KEY`; ant CLI:
https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart), `uv run claude-watch setup`, then the run
line above without `--backend echo`.

## Keys and secrets

- `claude-watch keygen` writes the pairing key to `~/.config/claude-watch/key` (mode 0600). `make build` compiles it
  into the app, so the app and the bridge share it without sending it over the air.
- **Never commit or share** that key, `target/claude.wp2app` (it contains the key),
  `~/.cache/wp2apps/sessions.json` (the watch's session keys), or your watch's Bluetooth address. `target/`,
  `*.wp2app` and `*.key` are gitignored.
- The simulator uses a public dev key. The app then says "Ready (dev key, not private)", and the bridge refuses
  the dev key except with `--sim`.
- A leaked key: run `claude-watch keygen --force`, `make build`, `make install` again. The old app can no longer talk
  to the bridge.

## Settings: `~/.config/claude-watch/config.json`

Created on first use. Run `uv run claude-watch setup` again after changing `model`, `effort`, `web`, `web_hosts` or
`shortcuts`. Presets apply at the next `claude-watch run`.

| Key | Default | Meaning |
|---|---|---|
| `presets` | six prompts | What the watch's home screen offers, at most 8 |
| `model` | `claude-opus-5-6` | Opus 5.6 needs your Console organization on 30-day data retention; under zero data retention use `claude-opus-5-5` |
| `effort` | `medium` | `low` … `max`: how hard Claude thinks before answering |
| `shortcuts` | `true` | Claude can list your macOS Shortcuts and run one, each run approved on the watch |
| `web` | `false` | Web search and fetch for Claude |
| `web_hosts` | `[]` | With `web` on: the only hosts the agent's environment may reach (`network: "limited"`) |
| `network` | `limited` | `unrestricted` lets the agent's environment reach any host: your call, not a default |

## Claude: Managed Agents

The bridge uses Claude Managed Agents. Anthropic runs the agent loop. The bridge creates the agent and its
environment once (`claude-watch setup`, ids in `~/.config/claude-watch/agent.json`) and keeps one session per
conversation ("New chat" on the watch starts a new one).

- It is a **beta**. It bills **session runtime on top of tokens**, and keeps session history (your prompts and
  Claude's replies) until you delete the sessions in the Console. The bridge never deletes them.
- **Async tools are on**: Claude can keep writing while a Shortcut runs.
- The Shortcut tools are custom tools. They run on your Mac, not in Anthropic's sandbox: `run_shortcut` always
  asks first (`always_ask`), and the question goes to the watch. Unanswered for 5 minutes, it counts as Deny.
- Rather host the loop yourself on the Messages API? The bridge's `Backend` protocol (`bridge/claude_watch/backend.py`)
  is the place to plug it in.

## What "control the watch" can and cannot mean

Through the SDK, the app can draw the screen, vibrate, keep the screen on, store data and show a widget card. Claude
reaches those: it writes the answers, follow-ups and approvals, and buzzes when a reply is done or needs you.
**Stock functions are out of reach** (alarms, Do Not Disturb, workouts, heart-rate readings, watch faces): the SDK
has no API for them. Anything a macOS Shortcut can do (HomeKit, Reminders, Music, Messages, scripts) Claude can do
through `run_shortcut`, with your Allow on the watch each time.

Getting to Claude fast. The stock long press on the face stays the face picker. Instead:

- **Page:** long press the Claude row in Custom Apps, then **Add page**. Claude is one swipe from the face.
- **Double press** (firmware with the Settings → Double press row): pick Claude, and a double press of the side button
  opens it from anywhere.
- **Widget card:** "Claude · Tap to ask" on the cards left of the face.

## Known limits

- **One Bluetooth central.** The watch talks to one host at a time. While the bridge holds it, Nothing X on your phone
  can't connect (phone notifications pause). Stop the bridge (Ctrl-C) to give the watch back. A phone relay next to
  Nothing X is the planned fix (the SDK's channel-key host, `docs/abi-1.4.md` there).
- **No voice.** The WP2 has a microphone, but the SDK has no audio input API. Prompts are taps: presets and follow-ups.
- **Canvas UI.** The SDK's `AGENTS.md` asks for native LVGL components ("the Storage look"). This app draws on a canvas
  (`cmf-wp2-ui`) so the headless simulator can test every screen. A move to LVGL is possible later.
- Tested in the simulator and with unit tests; **not yet on a physical watch**.
