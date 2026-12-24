"""A global binding runs before any widget sees the event, so a key such as quit leaves from any focus."""

from __future__ import annotations

from zettcode.tui import (
    AnyEvent,
    Constraints,
    Host,
    KeyEvent,
    Keymap,
    Size,
    TuiApp,
    Widget,
)


class _Greedy(Widget):
    """A widget that would take every key, in the capture chain and as the focused target."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    @property
    def focusable(self) -> bool:
        return True

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(constraints.max_width or 0, constraints.max_height or 0))

    def render(self, canvas) -> None:
        return None

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self.seen.append("capture")
        return True

    def handle(self, event: AnyEvent, host: Host) -> bool:
        del event, host
        self.seen.append("handle")
        return True


def test_global_is_a_priority_of_its_own():
    keymap = Keymap()
    keymap.bind("ctrl_d", "quit", priority="global")

    assert keymap.resolve(KeyEvent(key="ctrl_d"), priority="global") == "quit"
    assert keymap.resolve(KeyEvent(key="ctrl_d"), priority="capture") is None
    assert keymap.resolve(KeyEvent(key="ctrl_d"), priority="bubble") is None


def test_a_global_binding_wins_over_a_widget_that_would_take_the_key():
    root = _Greedy()
    app = TuiApp(root, width=10, height=3)
    app.mount()
    app.focus(root)
    fired: list[str] = []
    app.commands.add("quit", lambda event, host: fired.append("quit") or True)
    app.commands.add("capture_command", lambda event, host: fired.append("capture") or True)
    app.keymap.bind("ctrl_d", "capture_command", priority="capture")
    app.keymap.bind("ctrl_d", "quit", priority="global")

    assert app.dispatch(KeyEvent(key="ctrl_d")) is True
    assert fired == ["quit"]
    assert root.seen == []
