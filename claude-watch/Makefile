# claude-watch: the watch app (app/), the Mac bridge (bridge/) and their protocol (PROTOCOL.md).
SDK_URL ?= https://github.com/fmctools/cmf-watch-sdk
SDK_REV ?= 1ffefa8f2f4a82d8a6d0e3dc6901269dd95fb983
KEY ?= $(HOME)/.config/claude-watch/key
HOST := $(shell rustc -vV | sed -n 's/^host: //p')

.PHONY: sdk test test-app test-bridge build build-dev sim install scan clean

# the SDK, pinned: path dependencies of the app, the wp2apps tool of the bridge
sdk:
	@if [ ! -e .sdk/cmf-watch-sdk ]; then mkdir -p .sdk && git clone $(SDK_URL) .sdk/cmf-watch-sdk; fi
	git -C .sdk/cmf-watch-sdk fetch --depth 1 origin $(SDK_REV) 2>/dev/null || true
	git -C .sdk/cmf-watch-sdk checkout --quiet $(SDK_REV)

test: test-app test-bridge

test-app:
	cd app && cargo test --target $(HOST)

test-bridge:
	cd bridge && uv run --locked python -m unittest discover -s tests -v

# the app with your pairing key (claude-watch keygen writes it)
build:
	@test -f $(KEY) || { echo "no key at $(KEY): run 'cd bridge && uv run claude-watch keygen' first"; exit 1; }
	CLAUDE_WATCH_KEY_FILE=$(KEY) scripts/build

# the app with the public dev key: for the simulator only, never for your watch
build-dev:
	scripts/build

sim:
	scripts/sim --tcp 7600

# the watch's address (macOS: a CoreBluetooth UUID; keep it to yourself); turn the phone's Bluetooth off first
scan:
	cd .sdk/cmf-watch-sdk && uv run --locked wp2apps scan --show-address

# writes to your watch: make install ADDRESS=<uuid from make scan>
install:
	@test -n "$(ADDRESS)" || { echo "usage: make install ADDRESS=<uuid from make scan>"; exit 1; }
	@test -f target/claude.wp2app || { echo "no target/claude.wp2app: run make build"; exit 1; }
	cd .sdk/cmf-watch-sdk && uv run --locked wp2apps install $(CURDIR)/target/claude.wp2app --address $(ADDRESS)

clean:
	rm -rf target
