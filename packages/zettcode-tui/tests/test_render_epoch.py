"""TuiApp.render() bumps a render epoch around the pass and always clears the flag."""

from __future__ import annotations

from io import StringIO
from types import SimpleNamespace

import pytest

from zettcode.tui import ColorDepth, Constraints, Size, TuiApp, Widget
from zettcode.tui.runner import TerminalRunner


class Observer(Widget):
    def __init__(self, *, explode: bool = False) -> None:
        super().__init__()
        self.seen: list[tuple[int, bool]] = []
        self.explode = explode

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(10, 3))

    def render(self, canvas) -> None:
        assert self.app is not None
        self.seen.append((self.app.render_epoch, self.app.rendering))
        if self.explode:
            raise RuntimeError("boom")


def test_render_marks_the_pass_number_and_clears_the_rendering_flag():
    root = Observer()
    app = TuiApp(root, width=10, height=3)
    app.mount()
    assert (app.render_epoch, app.rendering) == (0, False)

    app.render()
    assert root.seen == [(1, True)]
    assert (app.render_epoch, app.rendering) == (1, False)

    app.render()
    assert root.seen == [(1, True), (2, True)]
    assert (app.render_epoch, app.rendering) == (2, False)


def test_a_widget_exception_still_clears_the_rendering_flag_and_bumps_the_epoch():
    root = Observer(explode=True)
    app = TuiApp(root, width=10, height=3)
    app.mount()
    with pytest.raises(RuntimeError, match="boom"):
        app.render()
    assert (app.render_epoch, app.rendering) == (1, False)

    root.explode = False
    app.render()
    assert root.seen == [(1, True), (2, True)]
    assert (app.render_epoch, app.rendering) == (2, False)


def test_layout_triggered_by_render_runs_inside_the_same_pass():
    root = Observer()
    app = TuiApp(root, width=10, height=3)
    app.mount()
    app.request_layout()
    app.render()
    assert root.seen == [(1, True)]
    assert (app.render_epoch, app.rendering) == (1, False)


class _Terminal:
    """The runner only needs an output sink, capabilities, and a write method for ``paint``."""

    def __init__(self) -> None:
        self.output = StringIO()
        self.capabilities = SimpleNamespace(color_depth=ColorDepth.TRUECOLOR)
        self.writes: list[str] = []

    def write(self, value: str) -> None:
        self.writes.append(value)


class _Probe(Widget):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self.log = log

    def render(self, canvas) -> None:
        self.log.append("render")

    def on_tick(self) -> bool:
        self.log.append("tick")
        return False


def test_runner_paint_times_only_the_render_when_the_clock_is_the_real_monotonic(monkeypatch):
    import zettcode.tui.runner as runner_module

    log: list[str] = []
    times = iter((100.0, 102.5))

    def fake_thread_time() -> float:
        log.append("timer")
        return next(times)

    monkeypatch.setattr(runner_module, "thread_time", fake_thread_time)
    app = TuiApp(_Probe(log), width=20, height=3)
    app.mount()
    runner = TerminalRunner(app, terminal=_Terminal())
    runner.paint()
    assert log == ["tick", "timer", "render", "timer"], "tick runs before the measured renderer work"
    assert app.scheduler._has_paint_sample
    assert app.scheduler._smoothed_paint == pytest.approx(2.5)


def test_runner_paint_does_not_measure_thread_time_for_an_injected_clock(monkeypatch):
    import zettcode.tui.runner as runner_module

    def fail_thread_time() -> float:
        raise AssertionError("an injected test clock must not be timed as paint CPU")

    monkeypatch.setattr(runner_module, "thread_time", fail_thread_time)
    log: list[str] = []
    app = TuiApp(_Probe(log), width=20, height=3, clock=lambda: 0.0)
    app.mount()
    runner = TerminalRunner(app, terminal=_Terminal())
    runner.paint()
    assert log == ["tick", "render"]
    assert not app.scheduler._has_paint_sample
