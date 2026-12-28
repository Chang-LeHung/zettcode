"""Tests for TuiApp opaque full-screen occlusion culling."""

from __future__ import annotations

from zettcode.tui import Canvas, Screen, Style, TuiApp, Widget


class _CountingBase(Widget):
    def __init__(self) -> None:
        super().__init__()
        self.renders = 0
        self.ticks = 0

    def render(self, canvas: Canvas) -> None:
        self.renders += 1
        canvas.draw_text(0, 0, "base", Style())

    def on_tick(self) -> bool:
        self.ticks += 1
        return False


class _OpaquePage(Widget):
    opaque = True

    def render(self, canvas: Canvas) -> None:
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style())
        canvas.draw_text(0, 0, "opaque", Style())


class _TranslucentPanel(Widget):
    opaque = False

    def render(self, canvas: Canvas) -> None:
        canvas.draw_text(1, 1, "panel", Style())


def test_opaque_full_screen_overlay_skips_occluded_base_render_and_tick() -> None:
    base = _CountingBase()
    app = TuiApp(base, width=80, height=24)
    app.mount()
    app.render()
    app.tick()
    assert base.renders == 1
    assert base.ticks == 1

    # Full-screen opaque page covers base completely: base render is skipped while tick still settles timers.
    app.push_screen(Screen(_OpaquePage(), name="full"))
    app.render()
    app.tick()
    assert base.renders == 1
    assert base.ticks == 2

    # Popping restores base rendering; translucent overlay keeps base rendered.
    app.pop_screen()
    app.push_screen(Screen(_TranslucentPanel(), name="modal"))
    app.render()
    assert base.renders == 2
