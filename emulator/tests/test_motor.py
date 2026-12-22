"""The vibration motor. It hangs on PWM channel 0 (watch.MOTOR_PWM); the
emulator records when the firmware starts and stops that channel, and
watch.buzzes() returns the runs. These are the buzzes the stock firmware gives."""

import pytest

import watch as W
import stock_ui as UI


def one_buzz(w, length, starts_within, since=None):
    """Assert exactly one finished buzz since the last input (or since), of a
    length within the (min, max) seconds given, starting within starts_within
    seconds of it; return its start."""
    since = w._input_t if since is None else since
    runs = w.buzzes(since)
    assert len(runs) == 1, "expected one buzz, got %s" % runs
    start, end, strength = runs[0]
    assert end is not None, "the motor was left running"
    assert length[0] <= end - start <= length[1], "buzz of %.3f s" % (end - start)
    assert starts_within[0] <= start - since <= starts_within[1], "buzz %.3f s after the input" % (start - since)
    assert strength > 0.5, "buzz at %.0f%% strength" % (strength * 100)
    return start


def test_power_on_buzz(watch):
    one_buzz(watch, length=(0.04, 0.1), starts_within=(0.0, 1.0), since=0.0)


def test_long_press_on_face_buzzes(watch):
    """A short buzz once the press counts as long. Both builds: on the Claude
    build the buzz comes before the jump to Voice Assistant."""
    watch.long_press(*W.CENTER)
    watch.run(0.3)
    one_buzz(watch, length=(0.04, 0.1), starts_within=(0.3, 0.8))


def test_power_menu_buzzes(watch):
    watch.press_button(hold=4.0)
    watch.wait_shown(W.POWER_MENU)
    one_buzz(watch, length=(0.2, 0.4), starts_within=(1.8, 2.8))
    watch.press_button()
    watch.wait_shown(W.FACE)


@pytest.mark.parametrize("action", ["tap", "swipe", "short_press", "crown_on_face"])
def test_no_buzz_for_ordinary_input(watch, action):
    if action == "tap":
        watch.tap(*W.CENTER)
    elif action == "swipe":
        watch.swipe_left()
    elif action == "short_press":
        watch.press_button()
    else:
        watch.scroll(2)                     # the crown does nothing on the face
    watch.run(0.5)
    assert watch.buzzes() == []


def test_crown_ticks_while_scrolling_the_list(watch):
    """A short tick for each notch that moves the app list, like a detent."""
    UI.open_app_list(watch)
    watch.scroll(-3)
    watch.run(0.3)
    runs = watch.buzzes()
    assert 2 <= len(runs) <= 3, runs
    for start, end, strength in runs:
        assert end is not None and 0.01 <= end - start <= 0.04, runs
    gaps = [b[0] - a[0] for a, b in zip(runs, runs[1:])]
    assert all(0.2 <= g <= 0.4 for g in gaps), "ticks not one per notch: %s" % gaps
