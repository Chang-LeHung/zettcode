"""The scheduler's split requested/animation CPU budgets and frame cadence."""

from __future__ import annotations

import pytest

from zettcode.tui.core.scheduler import (
    _PAINT_EMA_ALPHA,
    DEFAULT_ANIMATION_CPU_BUDGET,
    DEFAULT_BOOST_CPU_BUDGET,
    DEFAULT_CPU_BUDGET,
    DEFAULT_MAX_BUDGET,
    DEFAULT_MAX_FPS,
    Scheduler,
)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_default_budgets_and_ema_alpha_match_the_split_budget_recipe():
    scheduler = Scheduler()
    assert DEFAULT_MAX_FPS == 60.0
    assert DEFAULT_CPU_BUDGET == 0.50
    assert DEFAULT_BOOST_CPU_BUDGET == 0.80
    assert DEFAULT_ANIMATION_CPU_BUDGET == 0.25
    assert DEFAULT_MAX_BUDGET == 1.2
    assert _PAINT_EMA_ALPHA == 0.35
    assert (
        scheduler.cpu_budget,
        scheduler.boost_cpu_budget,
        scheduler.animation_cpu_budget,
        scheduler.max_budget,
    ) == (0.50, 0.80, 0.25, 1.2)
    assert scheduler.interval == pytest.approx(1 / 60)
    # No paint sample yet: both kinds use the plain frame interval.
    assert scheduler.budget == pytest.approx(scheduler.interval)
    assert scheduler._budget_for(True) == pytest.approx(scheduler.interval)
    assert scheduler._budget_for(False) == pytest.approx(scheduler.interval)


def test_validation_refuses_unusable_budgets():
    with pytest.raises(ValueError, match="animation_cpu_budget"):
        Scheduler(animation_cpu_budget=0)
    with pytest.raises(ValueError, match="animation_cpu_budget"):
        Scheduler(animation_cpu_budget=1.5)
    with pytest.raises(ValueError, match="cpu_budget"):
        Scheduler(cpu_budget=0)
    with pytest.raises(ValueError, match="boost_cpu_budget"):
        Scheduler(cpu_budget=0.6, boost_cpu_budget=0.5)
    with pytest.raises(ValueError, match="boost_cpu_budget"):
        Scheduler(boost_cpu_budget=1.5)
    with pytest.raises(ValueError, match="max_budget"):
        Scheduler(max_budget=0)


def test_first_paint_waits_one_interval_without_any_sample():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, clock=clock)
    assert scheduler.poll() is True
    assert scheduler.requested is True
    scheduler.request_repaint()
    assert scheduler.delay(now=0.04) == pytest.approx(0.06)
    assert scheduler.poll(now=0.09) is False
    assert scheduler.poll(now=0.1) is True


def test_requested_paint_uses_its_own_ema_and_budget():
    scheduler = Scheduler(max_fps=10, cpu_budget=0.50, boost_cpu_budget=0.50, clock=Clock())
    assert scheduler.poll() is True
    scheduler.record_paint(0.2)  # first sample: 0.2 / 0.50 = 0.4 s
    assert scheduler.requested is True
    assert scheduler.budget == pytest.approx(0.4)

    scheduler.request_repaint()
    assert scheduler.delay(now=0.0) == pytest.approx(0.4)
    assert scheduler.delay(now=0.15) == pytest.approx(0.25)
    assert scheduler.poll(now=0.39) is False
    assert scheduler.poll(now=0.4) is True
    assert scheduler.requested is True

    # A second sample is smoothed with alpha 0.35 rather than replacing the average.
    scheduler.record_paint(0.05)
    smoothed = _PAINT_EMA_ALPHA * 0.05 + (1.0 - _PAINT_EMA_ALPHA) * 0.2
    assert scheduler.budget == pytest.approx(smoothed / 0.50)
    # And the animation slot is still untouched.
    assert scheduler._budget_for(False) == pytest.approx(scheduler.interval)


def test_recent_lag_adaptively_boosts_cpu_budget_up_to_80_percent_and_decays():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, cpu_budget=0.50, boost_cpu_budget=0.80, clock=clock)
    assert scheduler.poll() is True
    assert scheduler.effective_cpu_budget == pytest.approx(0.50)

    # Repeated heavy frames exceeding the base 50% allowance (0.05s at 10fps) boost budget up to 80%.
    for _ in range(4):
        scheduler.record_paint(0.08)
    assert scheduler.effective_cpu_budget == pytest.approx(0.80)
    # At 80% budget, a 0.08s frame stays at 0.1s (full 10 fps) instead of backing off to 0.16s!
    assert scheduler.budget == pytest.approx(0.1)

    # Once frames become light again, the effective budget gradually settles back to 50%.
    for _ in range(40):
        scheduler.record_paint(0.005)
    assert scheduler.effective_cpu_budget == pytest.approx(0.50)


def test_animation_budget_above_boost_is_never_lowered_under_lag():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, cpu_budget=0.50, boost_cpu_budget=0.80, animation_cpu_budget=0.90, clock=clock)
    assert scheduler.poll() is True
    for _ in range(4):
        scheduler.record_paint(0.08)
    assert scheduler.effective_animation_cpu_budget == pytest.approx(0.90)


def test_configure_updates_fps_and_budgets_live():
    scheduler = Scheduler(max_fps=60, cpu_budget=0.50, boost_cpu_budget=0.80, animation_cpu_budget=0.25)
    scheduler.configure(max_fps=30, cpu_budget=0.60, boost_cpu_budget=0.90, animation_cpu_budget=0.30)
    assert scheduler.max_fps == 30.0
    assert scheduler.interval == pytest.approx(1 / 30)
    assert (scheduler.cpu_budget, scheduler.boost_cpu_budget, scheduler.animation_cpu_budget) == (0.60, 0.90, 0.30)


def test_animation_paint_uses_a_separate_ema_and_budget():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, cpu_budget=0.50, boost_cpu_budget=0.50, animation_cpu_budget=0.25, clock=clock)
    assert scheduler.poll() is True
    scheduler.record_paint(0.2)  # requested slot: 0.2 / 0.50 = 0.4 s
    scheduler.animate("spin")

    clock.now = 0.1
    assert scheduler.poll() is True
    assert scheduler.requested is False
    scheduler.record_paint(0.125)  # animation slot: 0.125 / 0.25 = 0.5 s
    assert scheduler.budget == pytest.approx(0.5)
    assert scheduler.delay(now=0.1) == pytest.approx(0.5)
    assert scheduler.delay(now=0.35) == pytest.approx(0.25)
    assert scheduler.poll(now=0.59) is False
    assert scheduler.poll(now=0.6) is True
    assert scheduler.requested is False
    scheduler.record_paint(0.025)
    animation_smoothed = _PAINT_EMA_ALPHA * 0.025 + (1.0 - _PAINT_EMA_ALPHA) * 0.125
    assert scheduler.budget == pytest.approx(animation_smoothed / 0.25)

    # A pending repaint asks for the requested budget, whose average was never mixed with animation frames.
    scheduler.request_repaint()
    assert scheduler.delay(now=0.6) == pytest.approx(0.4)
    assert scheduler.poll(now=0.99) is False
    assert scheduler.poll(now=1.0) is True
    assert scheduler.requested is True

    # After a requested frame the animation budget is still the animation average.
    scheduler.record_paint(0.1)
    requested_smoothed = _PAINT_EMA_ALPHA * 0.1 + (1.0 - _PAINT_EMA_ALPHA) * 0.2
    assert scheduler.budget == pytest.approx(requested_smoothed / 0.50)
    assert scheduler.delay(now=1.0) == pytest.approx(animation_smoothed / 0.25)


def test_heavy_frames_raise_each_budget_to_max_budget_and_light_frames_return_to_interval():
    requested = Scheduler(max_fps=10, clock=Clock())
    requested.poll()
    requested.record_paint(10.0)
    assert requested.budget == pytest.approx(requested.max_budget)
    for _ in range(60):
        requested.record_paint(0.0)
    assert requested.budget == pytest.approx(requested.interval)

    clock = Clock()
    animation = Scheduler(max_fps=10, clock=clock)
    animation.poll()
    animation.animate("spin")
    assert animation.poll(now=0.1) is True and animation.requested is False
    animation.record_paint(10.0)
    assert animation.budget == pytest.approx(animation.max_budget)
    for _ in range(60):
        animation.record_paint(0.0)
    assert animation.budget == pytest.approx(animation.interval)


def test_an_idle_scheduler_never_polls_or_reports_a_delay():
    scheduler = Scheduler(max_fps=10, clock=Clock())
    assert scheduler.poll() is True
    assert scheduler.poll(now=1_000_000.0) is False
    assert scheduler.delay(now=1_000_000.0) is None
    scheduler.request_repaint()
    assert scheduler.poll(now=2_000_000.0) is True
    assert scheduler.poll(now=2_000_000.0) is False
    assert scheduler.delay(now=2_000_000.0) is None


def test_poll_marks_a_frame_as_requested_only_when_a_repaint_was_pending():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, clock=clock)
    assert scheduler.poll() is True and scheduler.requested is True

    scheduler.animate("spin")
    clock.now = 0.2
    assert scheduler.poll() is True and scheduler.requested is False

    scheduler.request_repaint()
    assert scheduler.poll(now=0.4) is True and scheduler.requested is True

    # An animation that falls due on the same poll as a request is still a requested frame.
    scheduler.animate("other")
    scheduler.request_repaint()
    assert scheduler.poll(now=0.6) is True and scheduler.requested is True


def test_animation_tokens_add_release_order_and_wakeups():
    scheduler = Scheduler(clock=Clock())
    wakeups: list[int] = []
    scheduler.on_request = lambda: wakeups.append(1)
    assert scheduler.poll() is True

    assert scheduler.animations == () and scheduler.animating is False
    scheduler.animate("b")
    scheduler.animate("a")
    scheduler.animate("a")  # registering the same token twice is harmless
    assert scheduler.animations == ("a", "b")
    assert len(wakeups) == 3

    scheduler.animate("a", active=False)
    assert scheduler.animations == ("b",)
    assert scheduler.animating is True
    assert len(wakeups) == 3, "releasing a token does not wake a sleeping driver"

    scheduler.animate("missing", active=False)
    assert scheduler.animations == ("b",)
    scheduler.animate("b", active=False)
    assert scheduler.animations == () and scheduler.animating is False
    assert scheduler.delay(now=100.0) is None
    with pytest.raises(ValueError, match="token"):
        scheduler.animate("")


def test_injected_clock_drives_poll_and_delay_when_now_is_omitted():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, clock=clock)
    assert scheduler.poll() is True
    scheduler.request_repaint()
    clock.now = 0.04
    assert scheduler.delay() == pytest.approx(0.06)
    assert scheduler.poll() is False
    clock.now = 0.1
    assert scheduler.poll() is True


def test_urgent_repaint_bypasses_ema_cooldown_but_respects_max_fps():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, clock=clock)
    assert scheduler.poll() is True
    scheduler.record_paint(2.0)  # exceeds max_budget even at boosted budget -> clamped to max_budget (1.2s)

    # A non-urgent repaint respects the adaptive EMA cooldown.
    scheduler.request_repaint()
    assert scheduler.urgent is False
    assert scheduler.delay(now=0.0) == pytest.approx(scheduler.max_budget)
    assert scheduler.poll(now=0.1) is False

    # Direct user input marks the repaint urgent: waits only one max_fps interval (0.1s).
    scheduler.request_repaint(urgent=True)
    assert scheduler.urgent is True
    assert scheduler.delay(now=0.0) == pytest.approx(0.1)
    assert scheduler.poll(now=0.09) is False
    assert scheduler.poll(now=0.1) is True
    assert scheduler.urgent is False

    # Subsequent non-urgent repaints still follow the adaptive EMA cooldown.
    scheduler.request_repaint()
    assert scheduler.delay(now=0.1) == pytest.approx(scheduler.max_budget)


def test_runner_urgent_classification_excludes_hover_motion_and_focus():
    from zettcode.tui.core.events import (
        FocusEvent,
        KeyEvent,
        MouseAction,
        MouseEvent,
        PasteEvent,
        ResizeEvent,
        TextEvent,
    )
    from zettcode.tui.runner import _is_urgent_input

    assert _is_urgent_input(KeyEvent(key="enter")) is True
    assert _is_urgent_input(TextEvent(text="]")) is True
    assert _is_urgent_input(PasteEvent(text="abc")) is True
    assert _is_urgent_input(ResizeEvent(width=120, height=40)) is True
    assert _is_urgent_input(MouseEvent(x=1, y=1, action=MouseAction.DOWN, button=0)) is True
    assert _is_urgent_input(MouseEvent(x=1, y=1, action=MouseAction.SCROLL_UP, button=4)) is True
    assert _is_urgent_input(MouseEvent(x=1, y=1, action=MouseAction.MOVE, button=0)) is True  # drag
    assert _is_urgent_input(MouseEvent(x=1, y=1, action=MouseAction.MOVE, button=3)) is False  # hover
    assert _is_urgent_input(FocusEvent(focused=True)) is False
