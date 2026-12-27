"""Tests for the M2 runtime: themes, scheduling, keymaps, focus, and routing."""

import pytest

from zettcode.tui import (
    Anchor,
    CommandRegistry,
    Constraints,
    KeyEvent,
    Keymap,
    MouseAction,
    MouseEvent,
    Overlay,
    OverlaySlot,
    PasteEvent,
    Rect,
    ResizeEvent,
    Scheduler,
    Screen,
    Size,
    Style,
    Text,
    TextEvent,
    Theme,
    TuiApp,
    Widget,
    key_id,
    normalize_key,
    theme_named,
)
from zettcode.tui.core.theme import DARK, LIGHT


class Pane(Widget):
    """Test widget that records event phases and can split its rect."""

    def __init__(
        self,
        name: str,
        log: list[str],
        *,
        kids: tuple[Widget, ...] = (),
        focusable: bool = False,
        split: bool = False,
        consume: bool = False,
    ) -> None:
        super().__init__()
        self.name = name
        self.log = log
        self.kids = kids
        self._focusable = focusable
        self.split = split
        self.consume = consume

    @property
    def children(self) -> tuple[Widget, ...]:
        return self.kids

    @property
    def focusable(self) -> bool:
        return self._focusable

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        if self.split and self.kids:
            share = max(1, rect.height // len(self.kids))
            y = rect.y
            for index, child in enumerate(self.kids):
                height = rect.y + rect.height - y if index == len(self.kids) - 1 else share
                child.layout(Rect(rect.x, y, rect.width, max(0, height)))
                y += height
            return
        for child in self.kids:
            child.layout(rect)

    def capture_event(self, event, host) -> bool:
        self.log.append(f"capture:{self.name}")
        return False

    def handle(self, event, host) -> bool:
        self.log.append(f"handle:{self.name}")
        return self.consume

    def bubble_event(self, event, host) -> bool:
        self.log.append(f"bubble:{self.name}")
        return False


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Filler(Widget):
    """Paint one character across the whole rectangle."""

    def __init__(self, character: str = "A") -> None:
        super().__init__()
        self.character = character

    def measure(self, constraints: Constraints):
        return constraints.constrain(Size(constraints.max_width or 0, constraints.max_height or 0))

    def render(self, canvas) -> None:
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(), self.character)


def canvas_text(app: TuiApp) -> str:
    canvas = app.render()
    return "\n".join("".join(cell.character for cell in row if not cell.continuation) for row in canvas.cells)


@pytest.mark.parametrize("end", ["end_painting", "exit", "close"])
def test_presentation_end_notifies_before_teardown_and_only_once(end):
    app = TuiApp(Pane("root", []))
    app.mount()
    app.begin_painting()
    seen = []
    app.on_presentation_end(lambda: seen.append(app.presenting))
    app.on_presentation_end(lambda: pytest.fail("detached listener fired"))()
    getattr(app, end)()
    app.close()
    app.end_painting()
    assert seen == [True]


def test_popping_a_screen_clears_what_the_overlay_covered():
    app = TuiApp(Filler("A"), width=12, height=4)
    app.mount()

    assert set(canvas_text(app).replace("\n", "")) == {"A"}

    app.push_screen(
        Screen(
            Overlay(
                [
                    OverlaySlot(
                        Filler("B"),
                        Anchor(horizontal="center", vertical="center", width=4, height=2),
                    )
                ]
            ),
            modal=True,
        )
    )
    covered = canvas_text(app)

    assert "B" in covered
    assert "A" in covered

    app.pop_screen()

    assert set(canvas_text(app).replace("\n", "")) == {"A"}


def test_a_framed_overlay_is_opaque():
    """An overlay panel must not let the screen behind it show through."""
    from zettcode.tui.layout import Border

    app = TuiApp(Filler("A"), width=20, height=6)
    app.mount()
    panel = Border()

    app.push_screen(
        Screen(
            Overlay(
                [
                    OverlaySlot(
                        panel,
                        Anchor(horizontal="center", vertical="center", width=10, height=3),
                    )
                ]
            ),
            modal=True,
        )
    )
    rows = canvas_text(app).split("\n")

    assert panel.rect == Rect(5, 1, 10, 3)
    assert rows[1][5] == "\u256d" and rows[1][14] == "\u256e"
    interior = "".join(row[6:14] for row in rows[2:4])
    assert "A" not in interior


def test_theme_tokens_are_semantic_and_named_lookup_works():
    assert DARK.accent != LIGHT.accent
    assert DARK.name == "dark"
    assert theme_named("light") is LIGHT
    assert Theme(name="custom").text

    with pytest.raises(ValueError, match="Unknown theme"):
        theme_named("solarized")


def test_switching_the_theme_repaints_the_whole_frame():
    """A palette switch drops the previous frame instead of diffing against it.

    Widgets read the theme while painting, but the differential renderer still
    holds the cells it wrote last; repainting the whole screen is what keeps a
    switch from leaving the parts that happen to match in the old palette.
    """
    from zettcode.tui.testing import Harness

    app = TuiApp(Text("hello"), width=20, height=3, theme=DARK)
    harness = Harness(app=app)
    harness.render()

    app.theme = LIGHT
    harness.render()

    # The whole screen is erased and repainted, inside one synchronized update, with the cursor hidden while it is.
    assert harness.last_frame.startswith("\x1b[?2026h\x1b[?25l\x1b[2J")
    assert harness.last_frame.endswith("\x1b[?2026l")


def test_scheduler_frames_repaints_and_animation_budget():
    clock = FakeClock()
    scheduler = Scheduler(max_fps=10, clock=clock)

    assert scheduler.poll() is True
    assert scheduler.poll() is False
    scheduler.request_repaint()
    # Repaints within the active frame interval wait for the next frame boundary.
    assert scheduler.delay() == pytest.approx(0.1)
    assert scheduler.poll() is False
    clock.now = 0.1
    assert scheduler.delay() == 0.0
    assert scheduler.poll() is True
    assert scheduler.delay() is None

    scheduler.animate("spin")
    assert scheduler.animating is True
    assert scheduler.animations == ("spin",)
    assert scheduler.poll() is False
    clock.now = 0.2
    assert scheduler.poll() is True

    scheduler.animate("spin", active=False)
    assert scheduler.animating is False
    assert scheduler.delay() is None

    with pytest.raises(ValueError, match="max_fps"):
        Scheduler(max_fps=0)
    with pytest.raises(ValueError, match="token"):
        scheduler.animate("")


def test_keymap_normalizes_spellings_and_modifiers():
    assert normalize_key("Ctrl-C") == "ctrl_c"
    assert normalize_key("alt+enter") == "alt_enter"
    assert normalize_key("page_up") == "page_up"
    assert key_id(KeyEvent(key="a", control=True)) == "ctrl_a"
    assert key_id(KeyEvent(key="ctrl_c")) == "ctrl_c"
    assert key_id(KeyEvent(key="a", alt=True, shift=True)) == "alt_shift_a"

    keymap = Keymap()
    keymap.bind("Ctrl+C", "quit", priority="capture")

    assert keymap.resolve(KeyEvent(key="ctrl_c"), priority="capture") == "quit"
    assert keymap.resolve(KeyEvent(key="ctrl_c"), priority="bubble") is None
    assert keymap.bindings_for("ctrl+c")[0].command == "quit"


def test_keymap_matches_a_typed_character_as_well_as_a_named_key():
    """A terminal reports a printable key as text, so bindings must see both."""
    keymap = Keymap()
    keymap.bind("q", "quit", priority="capture")

    assert keymap.resolve(TextEvent(text="q"), priority="capture") == "quit"
    assert keymap.resolve(KeyEvent(key="q"), priority="capture") == "quit"
    assert keymap.resolve(TextEvent(text="quit"), priority="capture") is None
    assert keymap.resolve(PasteEvent(text="q"), priority="capture") is None


def test_keymap_context_predicates_split_priorities_and_unbind():
    enabled = False
    keymap = Keymap()
    keymap.bind("x", "capture_action", priority="capture")
    keymap.bind("x", "context_action", when=lambda: enabled)

    assert keymap.resolve(KeyEvent(key="x"), priority="bubble") is None
    assert keymap.resolve(KeyEvent(key="x"), priority="capture") == "capture_action"

    enabled = True
    assert keymap.resolve(KeyEvent(key="x"), priority="bubble") == "context_action"
    assert keymap.unbind("x", "context_action") == 1
    assert keymap.resolve(KeyEvent(key="x"), priority="bubble") is None
    assert keymap.unbind("x") == 1
    assert keymap.unbind("x") == 0

    with pytest.raises(ValueError, match="priority"):
        keymap.bind("y", "action", priority="middle")
    with pytest.raises(ValueError, match="command"):
        keymap.bind("y", "")


def test_command_registry_runs_named_commands():
    registry = CommandRegistry()
    registry.add("ping", lambda event, host: True, description="respond")
    seen: list[str] = []
    registry.add("record", lambda event, host: seen.append("ran") or True)

    assert registry.names == ("ping", "record")
    assert registry.run("record", KeyEvent(key="a"), None) is True
    assert seen == ["ran"]
    assert registry.run("missing", KeyEvent(key="a"), None) is False
    assert registry.get("ping").description == "respond"

    with pytest.raises(ValueError, match="name"):
        registry.add("", lambda event, host: True)


def test_routing_runs_capture_target_then_bubble():
    log: list[str] = []
    leaf = Pane("leaf", log, focusable=True)
    mid = Pane("mid", log, kids=(leaf,))
    root = Pane("root", log, kids=(mid,))
    app = TuiApp(root, width=20, height=4)
    app.mount()
    app.focus(leaf)

    handled = app.dispatch(KeyEvent(key="a"))

    assert handled is False
    assert log == ["capture:root", "capture:mid", "capture:leaf", "handle:leaf", "bubble:mid", "bubble:root"]


def test_a_consuming_target_stops_the_bubble_phase():
    log: list[str] = []
    leaf = Pane("leaf", log, focusable=True, consume=True)
    root = Pane("root", log, kids=(leaf,))
    app = TuiApp(root, width=20, height=4)
    app.mount()
    app.focus(leaf)

    assert app.dispatch(KeyEvent(key="a")) is True
    assert log == ["capture:root", "capture:leaf", "handle:leaf"]


def test_capture_binding_wins_and_bubble_binding_runs_after_the_target():
    log: list[str] = []
    leaf = Pane("leaf", log, focusable=True)
    root = Pane("root", log, kids=(leaf,))
    app = TuiApp(root, width=20, height=4)
    app.mount()
    app.focus(leaf)
    app.commands.add("cap", lambda event, host: log.append("cap") or True)
    app.commands.add("bub", lambda event, host: log.append("bub") or True)
    app.keymap.bind("x", "cap", priority="capture")
    app.keymap.bind("x", "bub")

    assert app.dispatch(KeyEvent(key="x")) is True
    assert log == ["capture:root", "capture:leaf", "cap"]

    log.clear()
    app.keymap.unbind("x", "cap")

    assert app.dispatch(KeyEvent(key="x")) is True
    # The bubble binding runs before the bubble hooks, so consuming it there
    # means the tree never sees the event again on the way back up.
    assert log == ["capture:root", "capture:leaf", "handle:leaf", "bub"]


def test_focus_traversal_visits_focusable_widgets_in_tree_order():
    log: list[str] = []
    first = Pane("first", log, focusable=True)
    second = Pane("second", log, focusable=True)
    root = Pane("root", log, kids=(first, second))
    app = TuiApp(root, width=20, height=4)
    app.mount()

    # Mounting focuses the first Tab stop so a composer is ready immediately.
    assert app.focused_widget() is first
    assert app.focus_next() is second
    assert app.focus_next() is first
    assert app.focus_next(-1) is second
    assert app.focus_manager.focusables(root) == [first, second]


def test_modal_screen_traps_input_and_restores_focus_on_pop():
    log: list[str] = []
    base_leaf = Pane("base_leaf", log, focusable=True)
    base = Pane("base", log, kids=(base_leaf,))
    modal_leaf = Pane("modal_leaf", log, focusable=True)
    modal = Pane("modal", log, kids=(modal_leaf,))
    app = TuiApp(base, width=20, height=4)
    app.mount()
    app.focus(base_leaf)

    app.push_screen(Screen(modal, name="modal", modal=True))

    assert app.focused_widget() is modal_leaf
    log.clear()
    app.dispatch(KeyEvent(key="a"))
    assert log == ["capture:modal", "capture:modal_leaf", "handle:modal_leaf", "bubble:modal"]

    log.clear()
    app.dispatch(MouseEvent(x=1, y=1, action=MouseAction.DOWN))
    assert all("base" not in entry for entry in log)

    app.pop_screen()

    assert app.focused_widget() is base_leaf
    assert len(app.screens) == 1
    assert app.pop_screen() is None


def test_mouse_routing_uses_paint_order_and_resize_updates_geometry():
    log: list[str] = []
    top = Pane("top", log, focusable=True)
    bottom = Pane("bottom", log, focusable=True)
    root = Pane("root", log, kids=(top, bottom), split=True)
    app = TuiApp(root, width=20, height=4)
    app.mount()
    app.layout()

    log.clear()
    app.dispatch(MouseEvent(x=1, y=0, action=MouseAction.DOWN))
    assert log == ["capture:root", "capture:top", "handle:top", "bubble:root"]

    log.clear()
    app.dispatch(MouseEvent(x=1, y=2, action=MouseAction.DOWN))
    assert "handle:bottom" in log

    app.dispatch(ResizeEvent(width=30, height=8))
    assert (app.width, app.height) == (30, 8)
    app.layout()
    assert top.rect == Rect(0, 0, 30, 4)
    assert bottom.rect == Rect(0, 4, 30, 4)


def test_a_non_interactive_screen_lets_input_reach_the_layer_below():
    log: list[str] = []
    base_leaf = Pane("base_leaf", log, focusable=True)
    base = Pane("base", log, kids=(base_leaf,))
    overlay = Overlay([OverlaySlot(Pane("toast", log), Anchor(horizontal="end", vertical="end", width=5, height=1))])
    app = TuiApp(base, width=20, height=4)
    app.mount()
    app.push_screen(Screen(overlay, name="toast", interactive=False))

    log.clear()
    app.dispatch(MouseEvent(x=1, y=1, action=MouseAction.SCROLL_UP))

    # The full-rect overlay would otherwise be the hit for every cell and
    # swallow the wheel event, since it has no handler of its own.
    assert log == ["capture:base", "capture:base_leaf", "handle:base_leaf", "bubble:base"]


def test_modal_bottom_overlay_passes_backdrop_scroll_to_base_but_traps_panel_clicks_and_keys():
    log: list[str] = []
    base_leaf = Pane("base_leaf", log, focusable=True)
    base = Pane("base", log, kids=(base_leaf,))
    panel = Pane("panel", log, focusable=True)
    overlay = Overlay([OverlaySlot(panel, Anchor(horizontal="stretch", vertical="end", height=3))])
    app = TuiApp(base, width=20, height=10)
    app.mount()
    app.push_screen(Screen(overlay, name="page", modal=True))
    app.layout()

    # Wheel scroll over the uncovered upper backdrop (y=2, above panel rows 7..9) reaches base.
    log.clear()
    app.dispatch(MouseEvent(x=5, y=2, action=MouseAction.SCROLL_UP))
    assert log == ["capture:base", "capture:base_leaf", "handle:base_leaf", "bubble:base"]

    # Wheel scroll inside the bottom panel itself (y=8) stays in the panel.
    log.clear()
    app.dispatch(MouseEvent(x=5, y=8, action=MouseAction.SCROLL_DOWN))
    assert log == ["capture:panel", "handle:panel"]

    # Clicks, drags, and keyboard input remain trapped by the modal layer even over the backdrop.
    log.clear()
    app.dispatch(MouseEvent(x=5, y=2, action=MouseAction.DOWN))
    app.dispatch(MouseEvent(x=6, y=3, action=MouseAction.MOVE))
    app.dispatch(MouseEvent(x=6, y=3, action=MouseAction.UP))
    assert all("base" not in entry for entry in log)
    log.clear()
    app.dispatch(KeyEvent(key="a"))
    assert log == ["capture:panel", "handle:panel"]

    # Paint-only toast above the bottom panel still lets backdrop scroll reach base.
    toast = Overlay([OverlaySlot(Pane("toast", log), Anchor(horizontal="end", vertical="end", width=5, height=1))])
    app.push_screen(Screen(toast, name="toast", interactive=False))
    app.layout()
    log.clear()
    app.dispatch(MouseEvent(x=5, y=2, action=MouseAction.SCROLL_UP))
    assert log == ["capture:base", "capture:base_leaf", "handle:base_leaf", "bubble:base"]
    app.pop_screen()

    # A dimmed scrim overlay (e.g. confirmation dialog) still traps scroll on its backdrop.
    dialog = Pane("dialog", log, focusable=True)
    scrim = Overlay(
        [OverlaySlot(dialog, Anchor(horizontal="center", vertical="center", width=10, height=3))], scrim=True
    )
    app.push_screen(Screen(scrim, name="confirm", modal=True))
    app.layout()
    log.clear()
    app.dispatch(MouseEvent(x=1, y=0, action=MouseAction.SCROLL_UP))
    assert all("base" not in entry for entry in log)
    app.pop_screen()

    # An explicit pass_scroll=False overlay traps backdrop scroll even without a scrim.
    opaque_overlay = Overlay(
        [OverlaySlot(Pane("boxed", log), Anchor(horizontal="center", vertical="center", width=10, height=3))],
        pass_scroll=False,
    )
    app.push_screen(Screen(opaque_overlay, name="boxed", modal=True))
    app.layout()
    log.clear()
    app.dispatch(MouseEvent(x=1, y=0, action=MouseAction.SCROLL_UP))
    assert all("base" not in entry for entry in log)


def test_backdrop_scroll_stops_at_intermediate_full_modal_and_opaque_ancestors():
    log: list[str] = []
    base = Pane("base", log, focusable=True)
    full_modal = Pane("full_modal", log, focusable=True)
    bottom = Pane("bottom", log, focusable=True)
    bottom_overlay = Overlay([OverlaySlot(bottom, Anchor(horizontal="stretch", vertical="end", height=3))])

    app = TuiApp(base, width=20, height=10)
    app.mount()
    app.push_screen(Screen(full_modal, name="full", modal=True))
    app.push_screen(Screen(bottom_overlay, name="bottom", modal=True))
    app.layout()

    # Backdrop scroll above the bottom panel reaches the full-screen modal beneath it, never base.
    log.clear()
    app.dispatch(MouseEvent(x=5, y=2, action=MouseAction.SCROLL_UP))
    assert log == ["capture:full_modal", "handle:full_modal"]

    # Stacked bottom overlays of different heights route scroll to whichever layer is uncovered at y.
    shorter = Pane("shorter", log, focusable=True)
    shorter_overlay = Overlay([OverlaySlot(shorter, Anchor(horizontal="stretch", vertical="end", height=1))])
    app.push_screen(Screen(shorter_overlay, name="shorter", modal=True))
    app.layout()
    log.clear()
    app.dispatch(MouseEvent(x=5, y=8, action=MouseAction.SCROLL_UP))
    assert log == ["capture:bottom", "handle:bottom"]
    log.clear()
    app.dispatch(MouseEvent(x=5, y=2, action=MouseAction.SCROLL_UP))
    assert log == ["capture:full_modal", "handle:full_modal"]

    # An internal non-scrim Overlay inside an opaque full-screen modal never leaks scroll to base.
    inner_overlay = Overlay(
        [OverlaySlot(Pane("badge", log), Anchor(horizontal="end", vertical="end", width=4, height=1))]
    )
    opaque_page = Pane("opaque_page", log, kids=(inner_overlay,), focusable=True)
    app.push_screen(Screen(opaque_page, name="opaque_page", modal=True))
    app.layout()
    log.clear()
    app.dispatch(MouseEvent(x=1, y=1, action=MouseAction.SCROLL_UP))
    assert all("base" not in entry and "full_modal" not in entry for entry in log)


def test_widgets_see_the_app_theme_and_unhandled_events_return_false():
    log: list[str] = []
    root = Pane("root", log)
    app = TuiApp(root, width=20, height=4, theme=LIGHT)
    app.mount()

    assert root.theme is LIGHT
    assert app.dispatch(KeyEvent(key="a")) is False
    assert app.running is True

    app.exit()

    assert app.running is False


def test_the_copy_handler_chains_what_was_installed_before_it():
    """Whichever sink installs last must not take the clipboard from the first.

    The runner installs the writer that reaches the system clipboard when it
    starts — after a shell has already installed one to react to a copy — so
    replacing rather than chaining would silently disable the shell's.
    """
    app = TuiApp(Widget())
    first: list[str] = []
    second: list[str] = []
    app.set_copy_handler(first.append)

    app.set_copy_handler(second.append)
    app.copy("hello")

    assert first == ["hello"] and second == ["hello"]
    assert app.clipboard == "hello"

    app.set_copy_handler(None)
    app.copy("again")

    assert first == ["hello"] and second == ["hello"], "clearing clears"
