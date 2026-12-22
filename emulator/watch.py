"""Drive the emulated watch from Python: boot it, touch it, press and turn the
crown, and look at the screen and the console. The test suite in tests/ is
built on this; it is also handy for poking at the firmware by hand:

    from watch import Watch
    w = Watch("original.bin", state="watch.state", setup_done=True)
    w.wait_shown(16)                      # the watch face
    w.press_button()                      # app list
    w.scroll(-2)                          # crown: two notches down
    w.tap(233, 240)
    w.save_screen("app.png")
    print(w.log_since(0)[-2000:])

All times are virtual seconds since power-on. Runs are deterministic: the same
firmware, state and inputs give the same screens and console, bit for bit.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import leopard_emu as L  # noqa: E402
import sensors  # noqa: E402

try:
    import numpy as np
except ImportError:                     # screen comparisons need numpy
    np = None

W = H = L.LCD_W
CENTER = (W // 2, H // 2)

# Stock firmware 1.00_2408181820: RAM byte that says first-boot setup (phone
# pairing) is done. The launcher shows the language picker until it is set;
# it is loaded from settings at boot, so it is poked again at every boot.
SETUP_DONE_POKE = (0x3800756D, 1, 0.5)

# Stock view IDs (the UI manager's numbers, as the console logs them).
FACE = 16                   # watch face; swipe left/right cycles FACE -> 208 -> 209 -> 210 -> 211
TILES = (208, 209, 210, 211)    # weather + activity, health, music + steps, calls
QUICK_SETTINGS = 1          # swipe down from the face
NOTIFICATIONS = 22          # swipe up from the face
FACE_PICKER = 17            # long press on the face
APP_LIST = 18               # side button on the face
POWER_MENU = 62             # side button held 4 s
CONFIRM = 152               # "turn on ...?" prompt (do not disturb, power saving)
VOICE_ASSISTANT = 207       # asks the phone's assistant (AT+BVRA); the Claude build's entry point
LANGUAGE = 164              # first-boot setup: language picker
NOT_WORN = 21               # "Please wear your watch to measure" (heart rate, off the wrist)

MOTOR_PWM = 0               # the vibration motor's PWM channel (a 61 ms pulse on a long press)

# Console lines that mean the firmware hit a fatal error or an assertion.
FATAL = re.compile(rb"ZEPHYR FATAL ERROR|ASSERTION FAIL|FATAL error!|system panic!|Kernel panic")

# View events, from two sources: the launcher's "----->view:N ... ev:[event]"
# trace (most views) and the SDK view manager's own "view N focused" lines,
# which also cover views that never print the trace (Exercise Records, ...).
VIEW_EVENT = re.compile(rb"----->view:(\d+), reg:0x[0-9a-f]+, ev:\[(\w+)\]"
                        rb"|\[view\]\[I\]\[\d+\]: view (\d+) (focused|defocused|deleted) ")
VIEW_MANAGER_EVENT = {b"focused": "focus", b"defocused": "defocus", b"deleted": "delete"}


class WatchError(AssertionError):
    """The firmware faulted, rebooted too often, or never did what was waited for."""


class Watch:
    def __init__(self, firmware, syms=None, state=None, pokes=(), setup_done=False,
                 battery_mv=3900, echo=False, max_boots=4):
        """firmware: an OTA file, an 'actfw unpack' directory, app.bin, or the
        files dict load_firmware() returns (load it once to boot many watches).
        state: a --state file with the watch's data partitions (not changed).
        pokes: (addr, value, t) RAM writes at t seconds into every boot."""
        self.files = firmware if isinstance(firmware, dict) else L.load_firmware(firmware)
        self.syms = syms if isinstance(syms, L.Symbols) else L.Symbols(syms)
        self.pokes = list(pokes) + ([SETUP_DONE_POKE] if setup_done else [])
        self.battery_mv, self.echo, self.max_boots = battery_mv, echo, max_boots
        layout = None
        if state:
            layout = L.FlashLayout(self.files)
            L.load_state(state, layout)
        self.boots, self.t_base = 0, 0.0
        self._prior = bytearray()           # console of earlier boots
        self.last_frame = 0.0
        self.frames = 0
        self.inputs = []                    # (time, description)
        self._input_mark, self._input_t = 0, 0.0    # console position and time of the last input
        self._motion = sensors.still()      # the wrist, in harness time: see set_motion
        self._wrist = (True, 72.0)          # heart-rate sensor: worn, bpm (see wear)
        self._boot(layout, {})

    # -- machine ---------------------------------------------------------------
    def _boot(self, layout, rtc):
        m = L.Leopard(self.files, self.syms, battery_mv=self.battery_mv, layout=layout, rtc=rtc)
        m.echo_console = self.echo
        for addr, val, t in self.pokes:
            data = bytes([val]) if val < 256 else val.to_bytes(4, "little")
            m.at(t, lambda addr=addr, data=data, m=m: m.uc.mem_write(addr, data))
        m.lcd.on_frame.append(self._on_frame)
        self.m = m
        self.boots += 1
        self._install_motion()
        m.hr.wear(*self._wrist)

    def _install_motion(self):
        tb, motion = self.t_base, self._motion
        self.m.accel.motion = lambda t: motion(tb + t)

    def _on_frame(self, lcd):
        self.last_frame = self.now
        self.frames += 1

    @property
    def now(self):
        """Virtual seconds since power-on (across reboots)."""
        return self.t_base + self.m.vtime()

    def run(self, seconds):
        """Let the watch run for this many virtual seconds, following reboots."""
        end = self.now + seconds
        while self.now < end - 1e-9:
            m = self.m
            target = int((end - self.t_base) * L.CPU_HZ * L.INSTR_PER_TIMER_TICK)
            if not m.run(target, 1e9):
                raise WatchError("firmware stopped at %.3f s: %s\n%s" % (self.now, m.stop_reason, self.tail()))
            if m.reboot is not None:
                if self.boots >= self.max_boots:
                    raise WatchError("more than %d boots" % self.max_boots)
                layout = m.layout
                layout.nor[:] = bytes(m.nor)
                rtc = {k: v for k, v in m.regs.items() if k in L.RTC_REMAIN}
                self._prior += m.console["UART0"]
                self.t_base += m.vtime()
                self._boot(layout, rtc)
        return self

    def run_until(self, t):
        return self.run(max(0.0, t - self.now))

    def save_state(self, path):
        """Write the data partitions (settings, NVRAM, user data) for a later --state / state=."""
        self.m.layout.nor[:] = bytes(self.m.nor)
        L.save_state(path, self.m.layout)

    # -- console ------------------------------------------------------------------
    @property
    def console(self):
        """UART0 bytes since power-on."""
        return bytes(self._prior + self.m.console["UART0"])

    def mark(self):
        """A position in the console, for log_since() / wait_for(since=...)."""
        return len(self._prior) + len(self.m.console["UART0"])

    def log_since(self, mark=0):
        return self.console[mark:].decode("utf-8", "replace").replace("\r", "")

    def tail(self, lines=25):
        return "\n".join(self.log_since(0).splitlines()[-lines:])

    def wait_for(self, pattern, timeout=5.0, since=None, step=0.05):
        """Run until UART0 shows pattern (a regex) after since (default: now). Returns the match."""
        since = self.mark() if since is None else since
        rx = re.compile(pattern.encode() if isinstance(pattern, str) else pattern)
        end = self.now + timeout
        while True:
            hit = rx.search(self.console, since)
            if hit:
                return hit
            if self.now >= end:
                raise WatchError("%r not seen within %.1f s (now %.2f s). Console tail:\n%s"
                                 % (rx.pattern, timeout, self.now, self.tail()))
            self.run(step)

    # -- UI state (the stock UI manager logs every view event) --------------------
    def view_events(self, since=0):
        """[(view id, event)] from the console, e.g. (18, 'focus')."""
        out = []
        for v, e, mv, me in VIEW_EVENT.findall(self.console[since:]):
            ev = (int(v), e.decode()) if v else (int(mv), VIEW_MANAGER_EVENT[me])
            if not out or out[-1] != ev:        # both sources log most events: keep one
                out.append(ev)
        return out

    def focused_view(self):
        """The view that last took focus, or None."""
        for v, e in reversed(self.view_events()):
            if e == "focus":
                return v
        return None

    def wait_for_view(self, view, timeout=5.0, since=None, event="focus"):
        """Run until the given view logs event (default: takes focus) after since (default: now)."""
        mgr = {v: k for k, v in VIEW_MANAGER_EVENT.items()}.get(event)
        pat = rb"----->view:%d, reg:0x[0-9a-f]+, ev:\[%s\]" % (view, event.encode())
        if mgr:
            pat += rb"|\[view\]\[I\]\[\d+\]: view %d %s " % (view, mgr)
        return self.wait_for(pat, timeout, since)

    def wait_shown(self, view, timeout=10.0, dwell=0.5):
        """Run until view has taken focus after the last input (or power-on) and
        its drawing has settled. The UI logs from a background thread, so the
        focus line can come before or after the view's frames: once it is seen,
        give the view up to dwell seconds to draw (longer if nothing has been
        drawn since the input), then wait for the screen to go quiet."""
        self.wait_for_view(view, timeout, self._input_mark)
        seen = self.now
        end = seen + (dwell if self.last_frame > self._input_t else timeout)
        while self.last_frame <= seen and self.now < end:
            self.run(0.01)
        return self.settle()

    def wait_frame(self, timeout=5.0, step=0.01):
        """Run until the next LCD frame lands."""
        n, end = self.frames, self.now + timeout
        while self.frames == n:
            if self.now >= end:
                raise WatchError("no screen update within %.1f s" % timeout)
            self.run(step)
        return self

    # -- input ---------------------------------------------------------------------
    def _input(self, what, duration, settle):
        self.inputs.append((self.now, what))
        self._input_mark, self._input_t = self.mark(), self.now
        self.run(duration)
        if settle:
            self.settle()
        return self

    def tap(self, x, y, hold=0.1, settle=True):
        self.m.press(self.m.vtime() + 0.001, x, y, hold)
        return self._input("tap (%d,%d)" % (x, y), hold + 0.05, settle)

    def long_press(self, x=CENTER[0], y=CENTER[1], hold=1.5, settle=True):
        self.m.press(self.m.vtime() + 0.001, x, y, hold)
        return self._input("long press (%d,%d) %.1fs" % (x, y, hold), hold + 0.05, settle)

    def swipe(self, x0, y0, x1, y1, duration=0.3, settle=True):
        self.m.swipe(self.m.vtime() + 0.001, x0, y0, x1, y1, duration)
        return self._input("swipe (%d,%d)->(%d,%d)" % (x0, y0, x1, y1), duration + 0.1, settle)

    def swipe_left(self, **kw):             # finger moves right to left: next page
        return self.swipe(380, 233, 80, 233, **kw)

    def swipe_right(self, **kw):
        return self.swipe(80, 233, 380, 233, **kw)

    def swipe_up(self, **kw):               # finger moves bottom to top
        return self.swipe(233, 400, 233, 100, **kw)

    def swipe_down(self, **kw):
        return self.swipe(233, 60, 233, 360, **kw)

    def go_home(self, presses=3):
        """Press the button until the watch face is back (at most presses times).
        A press with the display off only wakes it, so this may take two."""
        for _ in range(presses):
            if self.focused_view() == 16 and self.display_on:
                return self
            self.press_button()
            try:
                self.wait_shown(16, timeout=2.0)
                return self
            except WatchError:
                continue
        raise WatchError("watch face not back after %d button presses (focused view %s)"
                         % (presses, self.focused_view()))

    def press_button(self, hold=0.1, settle=True):
        """Press the crown (the side button)."""
        self.m.button(self.m.vtime() + 0.001, hold)
        return self._input("button %.1fs" % hold, hold + 0.05, settle)

    def scroll(self, steps, gap=0.3, settle=True):
        """Turn the crown steps notches (negative: the other way), gap seconds apart."""
        self.m.scroll(self.m.vtime() + 0.001, steps, gap=gap)
        return self._input("crown %+d" % steps, abs(steps) * gap + 0.05, settle)

    # -- vibration motor ---------------------------------------------------------------
    def buzzes(self, since=None):
        """The motor's runs as (start, end, strength 0..1), times in virtual
        seconds; end is None while it is still running. since defaults to the
        last input; runs from earlier boots are not kept."""
        if since is None:
            since = getattr(self, "_input_t", 0.0)
        out = []
        for _, a, b, duty in self.m.pwm.pulses(MOTOR_PWM):
            a, b = self.t_base + a, None if b is None else self.t_base + b
            if a >= since - 1e-9:
                out.append((a, b, duty))
        return out

    # -- motion (accelerometer) -------------------------------------------------------
    # Readings in g on the STK8321's axes: +z out of the screen. Lying face up
    # on a table reads (0, 0, 1); an arm hanging down reads (1, 0, 0) (see
    # sensors.arm_down). The default is lying still, face up.
    def set_motion(self, fn):
        """From now on the wrist moves as fn(t) -> (x, y, z), t in seconds since this call."""
        t0 = self.now
        self._motion = lambda t: fn(t - t0)
        self._install_motion()
        self.inputs.append((t0, "motion %s" % getattr(fn, "__qualname__", "?")))
        return self

    def walk(self, seconds, steps_per_min=110):
        """Walk for this many seconds, arm swinging, then stand with the arm down."""
        self.set_motion(sensors.walking(steps_per_min))
        self.run(seconds)
        self.set_motion(sensors.arm_down())
        return self

    def raise_wrist(self, duration=0.6):
        """From arm down, turn the wrist to look at the screen over duration seconds, and hold."""
        self.set_motion(sensors.wrist_raise(0.0, duration))
        return self

    def reported_steps(self):
        """The last step count the firmware logged ("normal step:N"), or None."""
        found = re.findall(rb"normal step:(\d+)", bytes(self._prior) + self.m.console["UART0"])
        return int(found[-1]) if found else None

    # -- heart-rate sensor --------------------------------------------------------------
    # From power-on the watch is worn, with a steady pulse of 72 bpm.
    def wear(self, bpm=72):
        """Put the watch on a wrist with a pulse of bpm beats a minute."""
        self._wrist = (True, float(bpm))
        self.m.hr.wear(*self._wrist)
        self.inputs.append((self.now, "wear %g bpm" % bpm))
        return self

    def take_off(self):
        """Take the watch off the wrist: the optical sensor sees no skin."""
        self._wrist = (False, 0.0)
        self.m.hr.wear(*self._wrist)
        self.inputs.append((self.now, "take off"))
        return self

    def reported_heart_rate(self):
        """The last heart rate the firmware logged ("hb_val--[N]"), or None."""
        found = re.findall(rb"hb_val--\[(\d+)\]", bytes(self._prior) + self.m.console["UART0"])
        return int(found[-1]) if found else None

    def reported_spo2(self):
        """The last blood oxygen the firmware logged ("spo2_val--[N]"), or None."""
        found = re.findall(rb"spo2_val--\[(\d+)\]", bytes(self._prior) + self.m.console["UART0"])
        return int(found[-1]) if found else None

    # -- screen ----------------------------------------------------------------------
    def settle(self, quiet=0.3, timeout=1.5, step=0.05):
        """Run until the screen has not been updated for quiet seconds, or for
        timeout seconds (animated views never go quiet). Keep it short: the
        display turns off 4.8 s after the last input."""
        end = self.now + timeout
        while self.now < end and self.now - self.last_frame < quiet:
            self.run(step)
        return self

    def screen(self):
        """What the panel shows, as a (466, 466, 3) uint8 array (black while it is off)."""
        return np.frombuffer(self.m.lcd.visible(), np.uint8).reshape(H, W, 3).copy()

    @property
    def display_on(self):
        return self.m.lcd.lit

    def save_screen(self, path):
        self.m.lcd.save(path)
        return path

    def brightness(self):
        """Mean pixel value, 0..255 (0: panel black)."""
        return float(self.screen().mean())


def assert_healthy(w):
    """Raise WatchError if the console shows a fatal error or a failed assertion."""
    hit = FATAL.search(w.console)
    if hit:
        line = w.console[w.console.rfind(b"\n", 0, hit.start()) + 1:].split(b"\n", 1)[0]
        raise WatchError("firmware reported: %s" % line.decode("utf-8", "replace").strip())


# -- screen comparison --------------------------------------------------------------
def disc_mean(img, x, y, r=8):
    """Mean colour (r, g, b) of the pixels within r of (x, y)."""
    yy, xx = np.ogrid[:img.shape[0], :img.shape[1]]
    m = (xx - x) ** 2 + (yy - y) ** 2 <= r * r
    return tuple(float(c) for c in img[m].mean(axis=0))


def luma(img, x, y, r=8):
    """Mean brightness 0..255 around (x, y)."""
    rr, g, b = disc_mean(img, x, y, r)
    return 0.299 * rr + 0.587 * g + 0.114 * b


def load_png(path):
    from PIL import Image
    return np.asarray(Image.open(path).convert("RGB"), np.uint8)


def save_png(path, img):
    L.write_png(path, img.shape[1], img.shape[0], np.ascontiguousarray(img, np.uint8).tobytes())


def screen_diff(a, b, threshold=48):
    """Fraction of pixels (inside the round panel) whose colour differs by more than threshold."""
    d = np.abs(a.astype(np.int16) - b.astype(np.int16)).max(axis=2) > threshold
    yy, xx = np.ogrid[:H, :W]
    inside = (xx - CENTER[0]) ** 2 + (yy - CENTER[1]) ** 2 <= (W // 2) ** 2
    return float(d[inside].mean())


def diff_image(a, b, threshold=48):
    """a dimmed, with differing pixels in magenta: for test failure reports."""
    d = np.abs(a.astype(np.int16) - b.astype(np.int16)).max(axis=2) > threshold
    out = (a // 3).copy()
    out[d] = (255, 0, 255)
    return out
