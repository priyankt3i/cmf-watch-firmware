"""Moving around: swipes on the face, the side button, the crown, long press."""

import pytest

import watch as W
import stock_ui as UI


def test_swipe_left_cycles_pages(watch, expect_screen):
    for view in W.TILES + (W.FACE,):
        watch.swipe_left()
        watch.wait_shown(view)
        if view != W.FACE:
            expect_screen("page_%d" % view)


def test_swipe_right_cycles_pages_backwards(watch):
    for view in tuple(reversed(W.TILES)) + (W.FACE,):
        watch.swipe_right()
        watch.wait_shown(view)


def test_swipe_down_opens_quick_settings(watch, expect_screen):
    watch.swipe_down()
    watch.wait_shown(W.QUICK_SETTINGS)
    expect_screen("quick_settings")
    watch.swipe_up()
    watch.wait_shown(W.FACE)


def test_swipe_up_opens_notifications(watch, expect_screen):
    watch.swipe_up()
    watch.wait_shown(W.NOTIFICATIONS)
    expect_screen("notifications_empty")


@pytest.mark.parametrize("swipe", ["swipe_down", "swipe_up"])
def test_button_closes_face_overlays(watch, swipe):
    getattr(watch, swipe)()
    watch.wait_shown(W.QUICK_SETTINGS if swipe == "swipe_down" else W.NOTIFICATIONS)
    watch.press_button()
    watch.wait_shown(W.FACE)


@pytest.mark.variant("stock")
def test_long_press_on_face_opens_face_picker(watch, expect_screen):
    watch.long_press(*W.CENTER)
    watch.wait_shown(W.FACE_PICKER)
    expect_screen("face_picker", tolerance=0.03)
    watch.press_button()
    watch.wait_shown(W.FACE)


def test_face_picker_opens_from_settings(watch, expect_screen):
    watch.wait_shown(UI.open_app(watch, "settings"))
    watch.tap(*UI.SETTINGS_WATCH_FACE)
    watch.wait_shown(W.FACE_PICKER)
    expect_screen("face_picker", tolerance=0.03)


def test_button_opens_app_list_and_goes_home(watch, expect_screen):
    UI.open_app_list(watch)
    expect_screen("app_list")
    watch.press_button()
    watch.wait_shown(W.FACE)


def test_button_on_a_page_goes_back_to_face(watch):
    watch.swipe_left()
    watch.wait_shown(W.TILES[0])
    watch.press_button()
    watch.wait_shown(W.FACE)


def test_crown_scrolls_app_list(watch, expect_screen):
    UI.open_app_list(watch)
    top = watch.screen()
    watch.scroll(-4)
    watch.run(0.3)
    watch.settle()
    assert W.screen_diff(top, watch.screen()) > 0.02, "crown did not move the list"
    expect_screen("app_list_crown_down_4")
    watch.scroll(4)
    watch.run(0.3)
    watch.settle()
    assert W.screen_diff(top, watch.screen()) < 0.02, "crown back up did not return to the top"
    assert watch.focused_view() == W.APP_LIST


def test_swipe_scrolls_app_list_to_the_end(watch, expect_screen):
    UI.open_app_list(watch)
    shots = []
    for _ in range(7):
        watch.swipe_up()
        watch.run(0.8)
        watch.settle()
        shots.append(watch.screen())
    assert all(W.screen_diff(a, b) > 0.02 for a, b in zip(shots[:5], shots[1:6])), "a swipe did not move the list"
    assert W.screen_diff(shots[-2], shots[-1]) < 0.01, "the list should stop at its end"
    expect_screen("app_list_end")


def test_crown_on_face_stays_on_face(watch):
    watch.scroll(-2)
    watch.run(0.5)
    assert watch.focused_view() == W.FACE
    watch.scroll(2)
    watch.run(0.5)
    assert watch.focused_view() == W.FACE
