# Putting Claude on the CMF Watch Pro 2: step by step (Mac + Android phone)

This replaces the earlier plan, which flashed a whole patched firmware (`build/claude.bin`) through Gadgetbridge.
That route needed an authkey Gadgetbridge could not get, hooks for an older build, and a reflash for every change.
The route below uses [cmf-watch-sdk](https://github.com/fmctools/cmf-watch-sdk):

1. **Once:** the watch gets the SDK's firmware. It is your stock `1.0.0.73` with a small stub added, and the
   **App Loader** goes on its storage. All stock features stay, and so do your settings and health data.
2. **Then, as often as you like:** the Claude app (`claude.wp2app`, about 64 KB) installs into the loader over
   Bluetooth from the Mac. Updating or removing it never touches the firmware.
3. **To use it:** the bridge on your Mac (`claude-watch run`) connects the app to Claude.

Your watch qualifies: model D398 (board JX402) on firmware 1.0.0.73, the exact build the SDK's addresses are for.

> **Ground rules.** Nothing in this guide writes to the watch until a step says so, and every writing step is marked
> ✍️. Do them yourself, when you are ready. Never post your pairing key, `claude.wp2app`, the watch's Bluetooth
> address or `~/.cache/wp2apps/sessions.json` anywhere: they are what lets someone talk to your watch.

---

## Part A: Before you start (nothing touches the watch)

**A1. Charge** the watch to 60 % or more, and keep it on the charger during the firmware update (Part C).

**A2. Know your way back.** Part G covers removal and rollback. The firmware update is staged: the watch keeps
running the old firmware until the new one is fully received and checked. In the SDK's own test on a real watch, a
failed update left it booting stock (`docs/ota.md` in the SDK). More in [flash-safety.md](flash-safety.md).

**A3. Sync Nothing X** once, so your health data is on the phone before anything changes.

---

## Part B: Set up the Mac (15 minutes, nothing touches the watch)

```bash
xcode-select --install                     # git, make, compilers (skip if already installed)
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh      # Rust; open a new terminal after
rustup target add thumbv7em-none-eabi      # the watch's CPU
rustup component add llvm-tools
brew install uv resvg                      # Python tooling, icon renderer (Homebrew: https://brew.sh)

git clone -b claude/determined-meitner-lhjrfv https://github.com/priyankt3i/cmf-watch-firmware.git
cd cmf-watch-firmware/claude-watch
make sdk                                   # fetches cmf-watch-sdk at the tested commit
make test                                  # expect: 24 app tests and 34 bridge tests passing
```

**B1. Try it in the simulator first** (two terminals, both in `claude-watch/`):

```bash
make sim                                                               # terminal 1: the watch app in a window
cd bridge && uv run claude-watch run --sim 7600 --dev-key --backend echo   # terminal 2: the bridge, canned answers
```

The window should go from "Looking for your Mac" to "Ready (dev key, not private)". Click a prompt (the mouse is
your finger, the scroll wheel is the crown, Esc is the side button).

**B2. Sign in to Claude** (a Claude Console account, separate from claude.ai) and create the agent:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
cd bridge && uv run claude-watch setup
```

`setup` prints `agent agent_… version 1`. Run the simulator again without `--backend echo` to talk to real Claude.
What it costs and keeps: [../claude-watch/README.md](../claude-watch/README.md), "Claude: Managed Agents".

---

## Part C: The SDK firmware and App Loader (once)

Two ways in. Use the first unless you have a reason not to.

### C1. Through FMC (recommended)

The SDK publishes its firmware and the App Loader on the **FMC store, https://fmc.tools** (its firmware shelf), and
installs them with its **FMC Companion** app on the phone. These are the builds its owner checks before release.
I couldn't open fmc.tools from my environment, so I can't describe its screens. Follow its instructions for the
**Watch Pro 2**:

1. ✍️ Install the **patched firmware** for the Watch Pro 2 (from stock 1.0.0.73). Keep the watch on the charger and
   the phone next to it until the watch restarts.
2. ✍️ Install the **App Loader**.

### C2. Build it yourself on the Mac (advanced)

Needed only without FMC. It takes the SDK's developer setup: a `cmf-watch-utils` checkout with the stock image
(`JX402_V1.0.0.73.bin`), `make fw-ota` in the SDK, then its OTA client with a fresh bind. Follow the SDK's
`docs/ota.md` ("Real watch") and `README.md` exactly. Two warnings from it: turn the phone's Bluetooth **off** during
the update, and a stale authkey makes the watch reboot without updating (it comes back on stock; bind again and
retry). A fresh bind from the Mac may also mean pairing Nothing X again afterwards.

### C3. Check (both ways)

- **Settings → About** shows the version as `1.0.0.73-fmc` (or another `-name`): the stub is in.
- **Apps** (the list style) has a **Custom Apps** row first. Tapping it opens the loader's menu, empty for now.
- Your watch face, notifications, health data and settings are as before.

---

## Part D: Build and install the Claude app

**D1. Make your pairing key and build the app with it** (nothing touches the watch):

```bash
cd bridge && uv run claude-watch keygen && cd ..    # once: ~/.config/claude-watch/key
make build                                          # target/claude.wp2app, about 64 KB, with your key inside
```

**D2. Free the watch from the phone.** The watch talks to one Bluetooth host at a time. Turn the **phone's Bluetooth
off** (or disconnect the watch in Nothing X).

**D3. Find the watch from the Mac.** Allow Terminal to use Bluetooth if macOS asks.

```bash
make scan          # lists CMF watches nearby with an address; on macOS a UUID like 1A2B3C4D-…
```

Keep that address to yourself. Below it is `<ADDRESS>`.

**D4. ✍️ Install.** The watch should be on its face (not inside an app):

```bash
make install ADDRESS=<ADDRESS>        # prints {"installed": "0"} (the slot number)
```

The watch shows the stock **"Paired"** popup: close it with the side button. If a later `make scan` finds nothing,
macOS is still holding the watch: toggle the Mac's Bluetooth off and on.

**D5. Check:** Apps → Custom Apps → a **Claude** row with an orange speech-bubble icon.

---

## Part E: Use it

```bash
cd bridge && uv run claude-watch run --address <ADDRESS>
```

The terminal says `waiting for the watch: open Claude on it`. On the watch: **Apps → Custom Apps → Claude**.

1. The home screen goes from "Looking for your Mac" to **Ready**, and the terminal logs `watch connected`.
2. Tap a prompt. A spinner shows **Thinking**, then the answer streams in. Scroll with the crown. Follow-ups are
   at the end, and **Done** goes home. **Stop** works at any point.
3. If Claude wants to run one of your Shortcuts, the watch buzzes and shows **Allow?** with what exactly. **Deny**
   or **Allow**. The terminal logs your choice.
4. **Last answer** brings the previous reply back. **New chat** starts a fresh conversation.
5. Leave with the crown press or a right swipe. Ctrl-C in the terminal stops the bridge. Then turn the phone's
   Bluetooth back on for Nothing X.

**Quick access**, instead of going through Apps every time:

- ✍️ Long press the Claude row in Custom Apps, then **Add page**: Claude sits one swipe from the watch face.
- If your Settings has a **Double press** row (newer stubs): pick Claude there, and a double press of the side button
  opens it from anywhere.

**Your prompts:** edit `~/.config/claude-watch/config.json` (up to 8), then restart `claude-watch run`.

---

## Part F: If something is off

| What you see | What to do |
|---|---|
| "Looking for your Mac" stays | Is `claude-watch run --address` running with the right address? Is the phone's Bluetooth off? |
| "Key mismatch: rebuild the app" | The app was built with another key: `make build`, then `make install ADDRESS=…` |
| "Mac here, Claude unreachable" | The bridge can't reach Claude: check the terminal; `ant auth login`, network |
| "Mac offline" | The bridge stopped or lost the watch: start `claude-watch run` again |
| "Something went wrong" + a reason | Claude's turn failed (the reason says why); tap a prompt to try again |
| `make install` says BUSY | Close Claude on the watch (or its page must not be on screen), then again |
| `make scan` finds nothing | Phone Bluetooth off; Mac Bluetooth off and on; watch not inside an app |

---

## Part G: Undo

- **Remove the Claude app:** ✍️ on the watch, long press its row in Custom Apps, then **Delete**. That removes the
  app and its data. Everything else stays.
- **Lost or leaked key:** `claude-watch keygen --force`, `make build`, ✍️ `make install ADDRESS=…`. The old key stops
  working.
- **Stock firmware back:** ✍️ through FMC if it offers the stock build, or the same OTA route as C2 with the stock
  `1.0.0.73` image. The update only writes the firmware's own partitions, so settings, pairing and health data stay
  ([flash-safety.md](flash-safety.md), "Rolling back").
- **Claude's side:** sessions stay in the Console until you delete them. The agent and its environment can be
  archived there too.

---

## Status

- Done and tested here: the watch app (24 unit tests, built for the watch: 63 KB), the bridge (34 tests, including a
  scripted Managed Agents server), and the two together in the SDK simulator. That run covered connecting, a
  question, the streamed reply, a follow-up, an approval and Allow, with the dev key and with a freshly made key.
- Not done yet: anything on a physical watch, and live Claude calls (my environment can't reach the Claude API).
  The first run on your watch is the real test. Please send me the terminal log if anything looks wrong, but
  **not** the key or the address.
