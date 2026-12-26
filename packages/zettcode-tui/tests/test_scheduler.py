"""The scheduler's split requested/animation CPU budgets and frame cadence."""

from __future__ import annotations

import pytest

from zettcode.tui.core.scheduler import (
    _PAINT_EMA_ALPHA,
    DEFAULT_ANIMATION_CPU_BUDGET,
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
    assert DEFAULT_CPU_BUDGET == 0.08
    assert DEFAULT_ANIMATION_CPU_BUDGET == 0.04
    assert DEFAULT_MAX_BUDGET == 1.2
    assert _PAINT_EMA_ALPHA == 0.35
    assert (scheduler.cpu_budget, scheduler.animation_cpu_budget, scheduler.max_budget) == (0.08, 0.04, 1.2)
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
    scheduler = Scheduler(max_fps=10, clock=Clock())
    assert scheduler.poll() is True
    scheduler.record_paint(0.032)  # first sample: 0.032 / 0.08 = 0.4 s
    assert scheduler.requested is True
    assert scheduler.budget == pytest.approx(0.4)

    scheduler.request_repaint()
    assert scheduler.delay(now=0.0) == pytest.approx(0.4)
    assert scheduler.delay(now=0.15) == pytest.approx(0.25)
    assert scheduler.poll(now=0.39) is False
    assert scheduler.poll(now=0.4) is True
    assert scheduler.requested is True

    # A second sample is smoothed with alpha 0.35 rather than replacing the average.
    scheduler.record_paint(0.008)
    smoothed = _PAINT_EMA_ALPHA * 0.008 + (1.0 - _PAINT_EMA_ALPHA) * 0.032
    assert scheduler.budget == pytest.approx(smoothed / 0.08)
    # And the animation slot is still untouched.
    assert scheduler._budget_for(False) == pytest.approx(scheduler.interval)


def test_animation_paint_uses_a_separate_ema_and_budget():
    clock = Clock()
    scheduler = Scheduler(max_fps=10, clock=clock)
    assert scheduler.poll() is True
    scheduler.record_paint(0.032)  # requested slot: 0.032 / 0.08 = 0.4 s
    scheduler.animate("spin")

    clock.now = 0.1
    assert scheduler.poll() is True
    assert scheduler.requested is False
    scheduler.record_paint(0.02)  # animation slot: 0.02 / 0.04 = 0.5 s
    assert scheduler.budget == pytest.approx(0.5)
    assert scheduler.delay(now=0.1) == pytest.approx(0.5)
    assert scheduler.delay(now=0.35) == pytest.approx(0.25)
    assert scheduler.poll(now=0.59) is False
    assert scheduler.poll(now=0.6) is True
    assert scheduler.requested is False
    scheduler.record_paint(0.004)
    animation_smoothed = _PAINT_EMA_ALPHA * 0.004 + (1.0 - _PAINT_EMA_ALPHA) * 0.02
    assert scheduler.budget == pytest.approx(animation_smoothed / 0.04)

    # A pending repaint asks for the requested budget, whose average was never mixed with animation frames.
    scheduler.request_repaint()
    assert scheduler.delay(now=0.6) == pytest.approx(0.4)
    assert scheduler.poll(now=0.99) is False
    assert scheduler.poll(now=1.0) is True
    assert scheduler.requested is True

    # After a requested frame the animation budget is still the animation average.
    scheduler.record_paint(0.016)
    requested_smoothed = _PAINT_EMA_ALPHA * 0.016 + (1.0 - _PAINT_EMA_ALPHA) * 0.032
    assert scheduler.budget == pytest.approx(requested_smoothed / 0.08)
    assert scheduler.delay(now=1.0) == pytest.approx(animation_smoothed / 0.04)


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
    scheduler.record_paint(0.2)  # 0.2 / 0.08 = 2.5s -> clamped to max_budget (1.2s)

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
