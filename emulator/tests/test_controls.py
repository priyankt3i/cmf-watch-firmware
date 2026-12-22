"""Doing things inside screens: quick-settings toggles, stopwatch, calculator."""

import watch as W
import stock_ui as UI


def open_quick_settings(w):
    w.swipe_down()
    w.wait_shown(W.QUICK_SETTINGS)
    return w


def test_wrist_raise_toggles(watch, expect_screen):
    open_quick_settings(watch)
    x, y = UI.QS_WRIST_RAISE
    ring = (x + 40, y)                      # inside the button, clear of its icon
    assert W.luma(watch.screen(), *ring) > 200, "wrist raise should start on (white button)"
    watch.tap(x, y)
    watch.run(0.5)
    watch.settle()
    assert W.luma(watch.screen(), *ring) < 100, "wrist raise did not turn off"
    expect_screen("qs_wrist_raise_off", tolerance=0.03)
    watch.tap(x, y)
    watch.run(0.5)
    watch.settle()
    assert W.luma(watch.screen(), *ring) > 200, "wrist raise did not turn back on"


def test_do_not_disturb_asks_first(watch, expect_screen):
    open_quick_settings(watch)
    watch.tap(*UI.QS_DND)
    watch.wait_shown(W.CONFIRM)
    expect_screen("qs_dnd_prompt")
    watch.press_button()
    watch.wait_shown(W.FACE)


def test_power_saving_asks_first(watch, expect_screen):
    open_quick_settings(watch)
    watch.tap(*UI.QS_POWER_SAVING)
    watch.wait_shown(W.CONFIRM)
    expect_screen("qs_power_saving_prompt")
    watch.press_button()
    watch.wait_shown(W.FACE)


def test_quick_settings_flashlight(watch):
    open_quick_settings(watch)
    watch.tap(*UI.QS_FLASHLIGHT)
    watch.wait_shown(UI.APPS["flashlight"][3])
    assert watch.brightness() > 100, "flashlight screen should be mostly white"


def test_quick_settings_settings(watch):
    open_quick_settings(watch)
    watch.tap(*UI.QS_SETTINGS)
    watch.wait_shown(UI.APPS["settings"][3])


def test_stopwatch_runs_and_pauses(watch, expect_screen):
    watch.wait_shown(UI.open_app(watch, "stopwatch"))
    zero = watch.screen()
    watch.tap(*UI.STOPWATCH_START)
    watch.run(2.0)
    running = watch.screen()
    assert W.screen_diff(zero, running) > 0.005, "stopwatch did not start"
    watch.tap(*UI.STOPWATCH_START)          # pause
    watch.run(0.3)
    paused = watch.screen()
    watch.run(1.0)
    assert W.screen_diff(paused, watch.screen()) < 0.002, "stopwatch kept running after pause"
    expect_screen("stopwatch_paused", tolerance=0.03)


def test_calculator_adds(watch, expect_screen):
    watch.wait_shown(UI.open_app(watch, "calculator"))
    before = watch.screen()
    for key in "7+8=":
        watch.tap(*UI.CALC_KEYS[key])
        watch.run(0.2)
    watch.settle()
    assert W.screen_diff(before, watch.screen()) > 0.002, "the display did not change"
    expect_screen("calculator_7_plus_8", tolerance=0.0005)     # the result digits are ~0.1%
