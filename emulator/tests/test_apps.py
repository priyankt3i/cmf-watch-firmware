"""Every app in the list opens to its own screen, and the button brings the face back."""

import pytest

import watch as W
import stock_ui as UI


# Screens that move by themselves (marquee text, measuring animations).
TOLERANCE = {"phone_call": 0.03, "heart_rate": 0.01, "stress": 0.01}


@pytest.mark.parametrize("app", list(UI.APPS))
def test_app_opens(watch, expect_screen, app):
    view = UI.open_app(watch, app)
    watch.wait_shown(view)
    watch.run(0.5)
    watch.settle()
    assert watch.display_on
    expect_screen("app_" + app, tolerance=TOLERANCE.get(app, 0.005))
    watch.go_home()
    assert watch.focused_view() == W.FACE
