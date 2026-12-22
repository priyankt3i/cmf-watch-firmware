"""Fixtures for the watch feature tests.

The suite drives the emulated watch the way a person would (touch, side
button, crown) and checks where each input lands: the view the UI manager
reports, and the screen against a golden image recorded from the stock
firmware. Run it against any firmware build to see what changed:

    pytest emulator/tests                               # repo's original.bin
    pytest emulator/tests --firmware my_build.bin -n 4  # another build, 4 workers
    pytest emulator/tests --update-golden               # re-record the screens

Tests marked @pytest.mark.variant("stock") or ("claude") run only on that
firmware: the Claude build (tools/claude_patch.py) changes what a long press
on the face does, so the stock expectation for it is skipped there and the
Claude tests run instead. The variant is detected from the firmware's code;
--variant overrides it.

Every test boots its own watch from the same saved flash state, so tests are
independent and runs are deterministic.
"""

import hashlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
EMU = os.path.dirname(HERE)
REPO = os.path.dirname(EMU)
sys.path.insert(0, EMU)
sys.path.insert(0, os.path.join(REPO, "tools"))

import leopard_emu as L  # noqa: E402
import watch as W  # noqa: E402
import claude_patch  # noqa: E402

GOLDEN = os.path.join(HERE, "golden")
OUTPUT = os.path.join(HERE, "output")      # failure artifacts (gitignored)
CACHE = os.path.join(HERE, ".cache")       # saved base states (gitignored)


def pytest_addoption(parser):
    g = parser.getgroup("watch")
    g.addoption("--firmware", default=os.environ.get("WATCH_FIRMWARE", os.path.join(REPO, "original.bin")),
                help="firmware to test: OTA file, 'actfw unpack' directory or app.bin "
                     "(default: $WATCH_FIRMWARE or the repo's original.bin)")
    g.addoption("--update-golden", action="store_true",
                help="write the current screens as the new golden images instead of comparing")
    g.addoption("--setup-poke", default="0x%X:%d" % W.SETUP_DONE_POKE[:2],
                help="ADDR:VALUE RAM byte that marks first-boot setup done (default: the stock "
                     "build's); 'none' to leave the watch in first-boot setup")
    g.addoption("--variant", choices=("auto", "stock", "claude"), default="auto",
                help="which behaviour to expect: stock firmware, or with the Claude entry points "
                     "(default: detected from the firmware)")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, "rep_" + rep.when, rep)


# -- firmware and flash state --------------------------------------------------
@pytest.fixture(scope="session")
def firmware(request):
    """{file name: bytes} of the firmware under test, loaded once per session."""
    path = request.config.getoption("--firmware")
    if not os.path.exists(path):
        pytest.skip("no firmware at %s (pass --firmware or set WATCH_FIRMWARE)" % path)
    return L.load_firmware(path)


@pytest.fixture(scope="session")
def variant(request, firmware):
    """'claude' if the firmware has the Claude entry-point patches, else 'stock'."""
    v = request.config.getoption("--variant")
    if v == "auto":
        v = "claude" if claude_patch.is_patched(firmware["app.bin"]) else "stock"
    return v


@pytest.fixture(autouse=True)
def _only_on_variant(request):
    marker = request.node.get_closest_marker("variant")
    if marker:
        v = request.getfixturevalue("variant")
        if v not in marker.args:
            pytest.skip("expects %s firmware; this is %s" % (" or ".join(marker.args), v))


@pytest.fixture(scope="session")
def setup_pokes(request):
    spec = request.config.getoption("--setup-poke")
    if spec.lower() == "none":
        return []
    addr, val = spec.split(":")
    return [(int(addr, 0), int(val, 0), W.SETUP_DONE_POKE[2])]


def _digest(files):
    h = hashlib.sha1()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + hashlib.sha1(files[name]).digest())
    return h.hexdigest()[:16]


@pytest.fixture(scope="session")
def base_state(firmware):
    """Flash data after the very first power-on, as a --state file.

    On blank flash the firmware restores its factory data and reboots; this
    boots once through that and saves the result, so tests start from a watch
    that powers straight up. Cached per firmware in tests/.cache/."""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "base-%s.state" % _digest(firmware))
    if not os.path.exists(path):
        w = W.Watch(firmware)
        w.run_until(1.0)
        while w.boots < 2 and w.now < 15.0:
            w.run(0.5)
        w.run(3.0)                          # let the second boot write its settings
        tmp = "%s.%d.tmp" % (path, os.getpid())
        w.save_state(tmp)
        os.replace(tmp, path)               # atomic: parallel workers may race here
    return path


# -- the watch ------------------------------------------------------------------
def boot(firmware, base_state, pokes, max_boots=1):
    """A watch powered on from the base state with setup done, on its face,
    with the neighbouring pages loaded. max_boots=1: any reboot fails the test."""
    w = W.Watch(firmware, state=base_state, pokes=pokes, max_boots=max_boots)
    try:
        w.wait_shown(W.FACE)
    except W.WatchError:
        raise W.WatchError("the watch face did not come up within 10 s of power-on (focused view: %s). "
                           "If the firmware stops in first-boot setup, check --setup-poke.\n%s"
                           % (w.focused_view(), w.tail())) from None
    w.run(1.0)                              # the face loads its neighbour pages after showing
    w.settle()
    return w


@pytest.fixture
def watch(request, firmware, base_state, setup_pokes):
    """A fresh watch on its face. On failure, its screen and console go to tests/output/."""
    marker = request.node.get_closest_marker("max_boots")
    w = boot(firmware, base_state, setup_pokes, max_boots=marker.args[0] if marker else 1)
    yield w
    rep = getattr(request.node, "rep_call", None)
    if rep is not None and rep.failed:
        _save_artifacts(request.node, w)
    W.assert_healthy(w)


def _save_artifacts(node, w):
    os.makedirs(OUTPUT, exist_ok=True)
    stem = os.path.join(OUTPUT, _safe(node.name))
    W.save_png(stem + ".png", w.screen())
    with open(stem + ".log", "w") as f:
        f.write("inputs:\n%s\n\n" % "\n".join("  %7.3f s  %s" % i for i in w.inputs))
        f.write(w.log_since(0))


def _safe(name):
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def pytest_configure(config):
    config.addinivalue_line("markers", "max_boots(n): allow the watch n boots (default 1: no reboot)")
    config.addinivalue_line("markers", "variant(*names): run only on these firmware variants ('stock', 'claude')")


# -- golden screens ---------------------------------------------------------------
@pytest.fixture
def expect_screen(request, watch):
    """expect_screen(name, tolerance=0.005): the screen must match golden/<name>.png.

    tolerance is the fraction of the round panel allowed to differ (pixels off
    by more than a small threshold). The same firmware gives the same pixels,
    so this is only slack for another build drawing at slightly different
    moments: 0.5% by default (a changed digit is about 0.1-0.2%, so tests that
    check digits pass less), more for screens with clock hands or marquees. With --update-golden the
    current screen is written instead. A mismatch writes <name>.actual.png and
    <name>.diff.png (magenta = different) to tests/output/."""
    update = request.config.getoption("--update-golden")

    def check(name, tolerance=0.005, w=None):
        img = (w or watch).screen()
        path = os.path.join(GOLDEN, name + ".png")
        if update:
            os.makedirs(GOLDEN, exist_ok=True)
            W.save_png(path, img)
            return 0.0
        if not os.path.exists(path):
            pytest.fail("no golden screen %s.png: run with --update-golden to record it" % name)
        gold = W.load_png(path)
        diff = W.screen_diff(gold, img)
        if diff > tolerance:
            os.makedirs(OUTPUT, exist_ok=True)
            stem = os.path.join(OUTPUT, name)
            W.save_png(stem + ".actual.png", img)
            W.save_png(stem + ".diff.png", W.diff_image(gold, img))
            pytest.fail("screen %r differs from golden in %.1f%% of the panel (allowed %.1f%%); "
                        "see tests/output/%s.diff.png" % (name, diff * 100, tolerance * 100, name))
        return diff
    return check
