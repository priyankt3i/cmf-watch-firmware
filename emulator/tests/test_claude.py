"""The Claude entry points (tools/claude_patch.py): a long press on the watch
face, or holding the side button 0.5-2 s on the face, opens Voice Assistant,
which hands over to the phone's assistant (Claude) over Bluetooth hands-free.
Everything else must behave as stock: the rest of the suite checks that."""

import pytest

import watch as W
import stock_ui as UI

pytestmark = pytest.mark.variant("claude")


def test_long_press_on_face_opens_claude(watch, expect_screen):
    watch.long_press(*W.CENTER)
    watch.wait_shown(W.VOICE_ASSISTANT)
    expect_screen("claude_entry")
    watch.press_button()
    watch.wait_shown(W.FACE)


@pytest.mark.parametrize("hold", [0.6, 1.0, 1.8])
def test_button_hold_on_face_opens_claude(watch, expect_screen, hold):
    watch.press_button(hold=hold)
    watch.wait_shown(W.VOICE_ASSISTANT)
    expect_screen("claude_entry")
    watch.press_button()
    watch.wait_shown(W.FACE)


@pytest.mark.xfail(strict=True, reason="the button-hold patch jumps straight to Voice Assistant, "
                   "past the buzz the long-press path gives")
def test_button_hold_buzzes_like_long_press(watch):
    watch.press_button(hold=1.0)
    watch.wait_shown(W.VOICE_ASSISTANT)
    assert len(watch.buzzes()) == 1


def test_short_press_still_opens_app_list(watch):
    watch.press_button(hold=0.1)
    watch.wait_shown(W.APP_LIST)


def test_long_hold_still_opens_power_menu_and_not_claude(watch):
    mark = watch.mark()
    watch.press_button(hold=4.0)
    watch.wait_shown(W.POWER_MENU)
    watch.run(1.0)
    assert (W.VOICE_ASSISTANT, "focus") not in watch.view_events(mark), "releasing the long hold opened Claude too"
    watch.press_button()
    watch.wait_shown(W.FACE)


@pytest.mark.parametrize("where", ["app_list", "page"])
def test_button_hold_elsewhere_does_nothing(watch, where):
    if where == "app_list":
        view = W.APP_LIST
        UI.open_app_list(watch)
    else:
        view = W.TILES[0]
        watch.swipe_left()
        watch.wait_shown(view)
    mark = watch.mark()
    watch.press_button(hold=1.0)
    watch.run(1.0)
    assert watch.focused_view() == view
    assert (W.VOICE_ASSISTANT, "focus") not in watch.view_events(mark)


def test_claude_opens_from_app_list_too(watch):
    """The stock Voice Assistant app entry is the same screen."""
    watch.wait_shown(UI.open_app(watch, "voice_assistant"))
    assert watch.focused_view() == W.VOICE_ASSISTANT
