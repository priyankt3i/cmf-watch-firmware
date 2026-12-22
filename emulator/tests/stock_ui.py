"""Where things are on the stock firmware's screens (1.00_2408181820), as
recorded in the emulator. Coordinates are panel pixels, 466 x 466.

A firmware that keeps the stock UI keeps these; one that moves things around
updates them here, in one place."""

import watch as W

# App list (side button on the face), top to bottom, with how to reach each
# row: swipe up the list `swipes` times (each swipe moves it about four rows),
# turn the crown `notches` (negative: down, about 30 px per notch), then tap
# the row at y. view is the view ID the app opens.
APPS = {
    #  name               swipes notches  y   view
    "exercise":           (0,  0, 129, 106),
    "exercise_records":   (0,  0, 233, 110),
    "heart_rate":         (0,  0, 330, 178),
    "blood_oxygen":       (0, -4, 321, 115),
    "active_score":       (1,  0, 130, 232),
    "activity":           (1,  0, 235, 121),
    "sleep":              (1,  0, 340, 233),
    "stress":             (1, -4, 323, 155),
    "cycles":             (2,  0, 139, 217),
    "world_clock":        (2,  0, 240, 235),
    "reminder":           (2,  0, 345, 220),
    "phone_call":         (3,  4, 167, 197),
    "music":              (3,  0, 160, 144),
    "camera_remote":      (3,  0, 250, 136),
    "weather":            (3,  0, 360, 90),
    "breathing":          (4,  3, 137, 140),
    "voice_assistant":    (4,  0, 160, 207),
    "stopwatch":          (4,  0, 255, 28),
    "timers":             (4,  0, 357, 97),
    "alarms":             (5,  0, 70, 129),
    "calculator":         (5,  0, 160, 205),
    "calendar":           (5,  0, 262, 206),
    "flashlight":         (6,  0, 130, 134),
    "find_my_phone":      (6,  0, 235, 67),
    "settings":           (6,  0, 338, 68),
}

# Quick settings (swipe down from the face): a 3 x 2 grid of round buttons.
QS_DND = (114, 208)             # do not disturb: asks first (W.CONFIRM)
QS_POWER_SAVING = (240, 208)    # asks first (W.CONFIRM)
QS_WRIST_RAISE = (368, 208)     # toggles; the button is white while on
SPO2_MEASURE = (240, 405)       # blood oxygen app: the Measure button
QS_BRIGHTNESS = (114, 334)
QS_FLASHLIGHT = (240, 334)      # opens the flashlight app
QS_SETTINGS = (368, 334)        # opens settings

CONFIRM_NO = (160, 386)         # the prompt's two buttons
CONFIRM_YES = (320, 386)

SETTINGS_WATCH_FACE = (233, 175)    # Settings: "Watch face settings", the first row

POWER_RESTART = (240, 104)      # power menu (button held 4 s)
POWER_OFF = (240, 316)

STOPWATCH_START = (320, 380)    # start / pause; the left button resets

CALC_KEYS = {"7": (88, 158), "8": (164, 158), "+": (390, 234), "=": (350, 384)}


def open_app_list(w):
    w.press_button()
    w.wait_shown(W.APP_LIST)
    w.run(0.3)
    return w


def open_app(w, name):
    """From the watch face: open the app list, find the app's row and tap it.
    Returns the view ID the app should open (not checked here)."""
    swipes, notches, y, view = APPS[name]
    open_app_list(w)
    for _ in range(swipes):
        w.swipe_up()
        w.run(0.8)
        w.settle()
    if notches:
        w.scroll(notches)
        w.run(0.3)
        w.settle()
    w.tap(W.CENTER[0], y)
    return view
