"""Power-on, first boot, screen timeout, power menu: the watch as a whole."""

import pytest

import watch as W


def test_boots_to_watch_face(watch, expect_screen):
    assert watch.focused_view() == W.FACE
    assert watch.display_on
    assert watch.now < 5.0, "face took %.2f s to come up" % watch.now
    expect_screen("face", tolerance=0.03)


def test_blank_flash_restores_factory_data_and_reboots(firmware):
    """First power-on ever: factory data is written, the watch reboots once and
    lands in first-boot setup (language picker)."""
    w = W.Watch(firmware, max_boots=2)
    w.wait_shown(W.LANGUAGE, timeout=15.0)
    assert w.boots == 2
    W.assert_healthy(w)


def test_first_boot_setup_asks_for_language(firmware, base_state, expect_screen):
    w = W.Watch(firmware, state=base_state, max_boots=1)    # setup not marked done
    w.wait_shown(W.LANGUAGE)
    expect_screen("language_picker", w=w)
    W.assert_healthy(w)


def test_screen_turns_off_when_idle_and_button_wakes_it(watch, expect_screen):
    while watch.display_on and watch.now < 15.0:
        watch.run(0.1)
    assert not watch.display_on, "display still on after 15 s"
    assert watch.brightness() == 0
    watch.run(1.0)
    watch.press_button()
    watch.run(0.5)
    watch.settle()
    assert watch.display_on
    assert watch.focused_view() == W.FACE, "a press with the screen off should only wake it"
    expect_screen("face_after_wake", tolerance=0.03)


def test_screen_timeout_is_about_five_seconds(watch):
    watch.tap(*W.CENTER)                    # an input on the face restarts the timer
    t0 = watch.now
    while watch.display_on and watch.now - t0 < 15.0:
        watch.run(0.1)
    assert 3.5 <= watch.now - t0 <= 7.0, "display turned off %.1f s after the last touch" % (watch.now - t0)


def test_holding_the_button_opens_the_power_menu(watch, expect_screen):
    watch.press_button(hold=4.0)
    watch.wait_shown(W.POWER_MENU)
    expect_screen("power_menu")


@pytest.mark.variant("stock")          # the Claude build opens Claude on this hold
def test_short_hold_does_not_open_the_power_menu(watch):
    watch.press_button(hold=1.5)
    watch.run(1.0)
    assert watch.focused_view() == W.FACE


def test_button_closes_power_menu(watch):
    watch.press_button(hold=4.0)
    watch.wait_shown(W.POWER_MENU)
    watch.press_button()
    watch.wait_shown(W.FACE)
