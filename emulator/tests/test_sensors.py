"""Sensors: the STK8321 accelerometer feeding the stock firmware's motion
algorithms (step counting, raise to wake), and the VC9202 optical sensor
feeding its heart-rate and blood-oxygen measurements.

The emulator models the accelerometer (sensors.STK8321) and the way the
firmware samples it: TIMER3, clocked from the 32 kHz RC oscillator, triggers
I2CMT1 task 0 through PPI 25 times a second; each trigger reads one x/y/z
sample into a ring buffer, and every five samples the ring's half-full
interrupt hands them to the sensor service, also while the screen is off and
the CPU sleeps. What the wrist does comes from watch.set_motion and its
helpers walk() and raise_wrist(); by default the watch lies still, face up.

The optical sensor (sensors.VC9202) sits on I2CMT0 and raises GPIO 22 every
ten samples (400 ms). Its driver checks the chip's 20 kHz oscillator against
TIMER4 (1 MHz) before it trusts the data, then the vendor algorithm turns the
pulse wave into a heart rate. The watch is worn with a pulse of 72 bpm unless
a test calls watch.wear(bpm) or watch.take_off()."""

import pytest

import sensors
import watch as W
import stock_ui as UI


def test_sensors_found_at_boot(watch):
    log = watch.log_since(0)
    assert "sensor[ACC] = STK8321" in log, "the accelerometer was not detected"
    assert "sensor[HR] = VC9202" in log, "the heart-rate sensor was not detected"
    assert "sensor init failed" not in log


def test_accelerometer_sampled_25_times_a_second(watch):
    """The stock firmware's rate; a build that changes it changes what the
    motion algorithms see."""
    fired = watch.m.ppi.fired
    task = sensors.PPI_I2CMT_TASK0 + 4      # I2CMT1 task 0
    before = fired[task]
    watch.run(4.0)
    assert 98 <= fired[task] - before <= 102


def test_lying_still_counts_no_steps(watch):
    watch.run(30.0)
    assert watch.reported_steps() in (None, 0)


def test_walking_counts_steps(watch, expect_screen):
    """40 s at 110 steps a minute is 73 steps (the stock firmware counts 74).
    The screen goes off ten seconds in, so most are counted while the CPU
    sleeps."""
    watch.walk(40.0, steps_per_min=110)
    watch.go_home()
    steps = watch.reported_steps()
    assert steps is not None and 60 <= steps <= 80, "counted %s steps" % steps
    view = UI.open_app(watch, "activity")
    watch.wait_shown(view)
    watch.run(0.5)
    watch.settle()
    watch.swipe_up()                        # the rings, then steps and distance
    watch.run(1.0)
    watch.settle()
    expect_screen("activity_after_walk", tolerance=0.001)


def wait_for_display(w, seconds):
    end = w.now + seconds
    while w.now < end and not w.display_on:
        w.run(0.1)
    return w.display_on


def arm_down_until_dark(w):
    w.set_motion(sensors.arm_down())
    w.run(8.0)
    assert not w.display_on, "the display should be off 8 s after the last input"


def test_raise_to_wake(watch):
    arm_down_until_dark(watch)
    t = watch.now
    watch.raise_wrist(duration=0.6)
    assert wait_for_display(watch, 2.0), "raising the wrist did not wake the display"
    assert watch.now - t < 1.5, "the display woke %.1f s after the raise began" % (watch.now - t)
    assert watch.focused_view() == W.FACE


def test_raise_to_wake_can_be_turned_off(watch):
    watch.swipe_down()
    watch.wait_shown(W.QUICK_SETTINGS)
    watch.tap(*UI.QS_WRIST_RAISE)           # on by default: this turns it off
    watch.run(0.5)
    watch.go_home()
    arm_down_until_dark(watch)
    watch.raise_wrist(duration=0.6)
    assert not wait_for_display(watch, 2.0), "the display woke with wrist raise turned off"


def measure_heart_rate(w, settle=5.0):
    """Open the heart-rate app and run until it reports, then a little longer
    for the reading to settle. Returns the last reported value."""
    view = UI.open_app(w, "heart_rate")
    w.wait_shown(view)
    w.wait_for(r"hb_val--\[\d+\]", timeout=30.0)
    w.run(settle)
    return w.reported_heart_rate()


def test_heart_rate_measured(watch, expect_screen):
    """About ten seconds after the app opens, the stock firmware shows the
    pulse (70, settling at 72 bpm), the day's graph and its range."""
    assert abs(measure_heart_rate(watch) - 72) <= 2
    watch.settle()
    expect_screen("heart_rate_72", tolerance=0.002)


@pytest.mark.parametrize("bpm", [55, 110])
def test_heart_rate_follows_pulse(watch, bpm):
    watch.wear(bpm=bpm)
    reading = measure_heart_rate(watch)
    assert abs(reading - bpm) <= 3, "a pulse of %d bpm read as %d" % (bpm, reading)


def test_heart_rate_asks_to_wear_when_off_wrist(watch, expect_screen):
    watch.take_off()
    view = UI.open_app(watch, "heart_rate")
    watch.wait_shown(view)
    watch.wait_for_view(W.NOT_WORN, timeout=10.0, since=0)
    watch.settle()
    expect_screen("heart_rate_not_worn")
    assert watch.reported_heart_rate() in (None, 0)  # off the wrist it reports 0


def test_blood_oxygen_measured(watch, expect_screen):
    """Measure counts down from 3, asks the wearer to hold still, and about
    twelve seconds later shows the saturation. The model's red/infrared ratio
    reads 97 % on the stock algorithm."""
    view = UI.open_app(watch, "blood_oxygen")
    watch.wait_shown(view)
    watch.run(0.5)
    watch.settle()
    watch.tap(*UI.SPO2_MEASURE)
    watch.wait_for(r"spo2_val--\[\d+\]", timeout=30.0)
    assert 95 <= watch.reported_spo2() <= 100
    watch.wait_shown(view)
    expect_screen("blood_oxygen_97", tolerance=0.002)
