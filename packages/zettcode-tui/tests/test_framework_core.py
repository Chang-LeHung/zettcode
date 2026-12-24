"""Contract tests for the standalone TUI framework core and its test harness."""

import pytest

from zettcode.tui import (
    AnyEvent,
    Completer,
    Constraints,
    EdgeInsets,
    EventKind,
    FocusEvent,
    Host,
    KeyEvent,
    LineSource,
    MarkdownSource,
    PasteEvent,
    Point,
    Rect,
    Size,
    StaticLines,
    Style,
    TextEvent,
    TuiApp,
    Widget,
)
from zettcode.tui.testing import Harness


class Demo(Widget):
    """Minimal editable widget exercising every part of the contract."""

    def __init__(self) -> None:
        super().__init__()
        self.typed = ""
        self.keys: list[str] = []
        self.resizes: list[Rect] = []
        self.focused = False

    def render(self, canvas) -> None:
        canvas.draw_text(self.rect.x, self.rect.y, f"demo:{self.typed}", max_width=self.rect.width)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, (TextEvent, PasteEvent)):
            self.typed += event.text
            return True
        if isinstance(event, KeyEvent):
            self.keys.append(event.key)
            if event.key == "backspace" and self.typed:
                self.typed = self.typed[:-1]
                return True
            if event.key == "ctrl_c":
                host.copy(self.typed)
                return True
            if event.key == "escape":
                host.exit()
                return True
        return False

    def cursor(self) -> Point | None:
        return Point(self.rect.x + 5 + len(self.typed), self.rect.y)

    def on_resize(self, rect: Rect) -> None:
        self.resizes.append(rect)

    def on_focus(self) -> None:
        self.focused = True

    def on_blur(self) -> None:
        self.focused = False


class Tracked(Widget):
    """Widget that counts lifecycle calls and exposes explicit children."""

    def __init__(self, kids: tuple[Widget, ...] = ()) -> None:
        super().__init__()
        self.kids = kids
        self.mounts = 0
        self.unmounts = 0

    @property
    def children(self) -> tuple[Widget, ...]:
        return self.kids

    def on_mount(self) -> None:
        self.mounts += 1

    def on_unmount(self) -> None:
        self.unmounts += 1


class Badge(Widget):
    """Widget painting one styled run."""

    def render(self, canvas) -> None:
        canvas.draw_text(0, 0, "hi", Style(foreground="#ff0000", bold=True))


def test_rect_geometry_is_clipped_and_absolute():
    rect = Rect(1, 2, 3, 4)

    assert (rect.right, rect.bottom) == (4, 6)
    assert rect.contains(1, 2)
    assert not rect.contains(4, 2)
    assert rect.inset(EdgeInsets.symmetric(vertical=1, horizontal=1)) == Rect(2, 3, 1, 2)
    assert rect.translate(2, -1) == Rect(3, 1, 3, 4)
    assert rect.intersection(Rect(3, 3, 5, 5)) == Rect(3, 3, 1, 3)
    assert Rect(0, 0, 0, 0).union(rect) == rect


def test_host_is_abstract_and_tui_app_implements_all_of_it():
    """The contract is enforced by inheritance, not by looking compatible."""

    class Partial(Host):
        def focus(self, widget) -> None:
            return None

    assert issubclass(TuiApp, Host)

    with pytest.raises(TypeError, match="abstract"):
        Host()
    with pytest.raises(TypeError, match="abstract"):
        Partial()

    # TuiApp answers every method, so it is the one class that can be built.
    assert TuiApp(Widget(), width=4, height=1).focused_widget() is None


def test_line_source_and_completer_are_abstract_too():
    """Every framework contract is a base class, and its users subclass it."""

    assert issubclass(StaticLines, LineSource)
    assert issubclass(MarkdownSource, LineSource)

    with pytest.raises(TypeError, match="abstract"):
        LineSource()
    with pytest.raises(TypeError, match="abstract"):
        Completer()


class Panel(Widget):
    """Widget painting text it does not model, the way a page does."""

    def render(self, canvas) -> None:
        canvas.draw_text(2, 0, "Select Model", max_width=canvas.width)
        canvas.draw_text(2, 1, "1. GPT-4o", max_width=canvas.width)
        canvas.draw_text(2, 2, "2. DeepSeek", max_width=canvas.width)


def test_a_drag_over_text_no_widget_owns_copies_it_from_the_frame():
    """A panel paints text without modelling it, so the frame is the source."""
    harness = Harness(Panel(), width=20, height=4)
    harness.render()

    harness.mouse_down(2, 1)
    harness.mouse_move(8, 2)
    harness.mouse_up(8, 2)

    # The first row runs to the frame edge; the second starts at column zero,
    # so it carries the panel's own left padding the way a terminal does.
    assert harness.clipboard == "1. GPT-4o\n  2. Dee"


def test_a_frame_selection_that_names_a_missing_row_copies_nothing():
    """One surviving row is not enough: the frame no longer holds what was dragged."""
    harness = Harness(Panel(), width=20, height=4)
    harness.render()

    harness.mouse_down(2, 1)
    harness.mouse_move(8, 3)
    harness.resize(20, 3)
    harness.render()

    assert harness.app.screen_selection_text() == ""


def test_a_click_that_is_not_a_drag_copies_nothing():
    harness = Harness(Panel(), width=20, height=4)
    harness.render()

    harness.mouse_down(4, 1)
    harness.mouse_up(4, 1)

    assert harness.clipboard == ""


def test_the_frame_selection_stays_marked_until_it_is_cleared():
    """The mark is the sign of what was copied, like a terminal's selection."""
    harness = Harness(Panel(), width=20, height=4)
    harness.render()
    harness.mouse_down(2, 1)
    harness.mouse_move(8, 1)
    harness.mouse_up(8, 1)

    marked = [cell.style.reverse for cell in harness.app.render().cells[1][2:8]]
    assert any(marked)

    harness.app.clear_screen_selection()

    assert not any(cell.style.reverse for cell in harness.app.render().cells[1][2:8])


def test_a_frame_selection_drag_asks_for_the_next_frame():
    """Nothing else repaints while the button is held, so the mark must ask."""
    harness = Harness(Panel(), width=20, height=4)
    harness.render()
    harness.app.scheduler.poll(now=0.0)

    harness.mouse_down(2, 1)
    harness.mouse_move(8, 1)

    assert harness.app.scheduler.poll(now=1.0) is True


def test_every_glyph_the_interface_draws_is_one_cell_wide():
    """The layout maths assume one cell per glyph, so a wide one would shift rows."""
    from zettcode.tui import glyphs
    from zettcode.tui.render import display_width

    drawn = [value for name, value in vars(glyphs).items() if name.isupper() and isinstance(value, str)]
    drawn += [*glyphs.SPINNER, *glyphs.RUNNING]

    assert drawn
    for glyph in drawn:
        assert display_width(glyph) == 1, f"{glyph!r} is not one cell wide"


def test_every_icon_in_every_icon_set_is_one_cell_wide_and_switchable():
    """Both Nerd Font and Unicode icon sets guarantee 1-cell glyphs and clean TuiApp switching."""
    from dataclasses import fields

    import pytest

    from zettcode.tui import ICON_SETS, NERD_ICONS, UNICODE_ICONS, current_icons, icons_named, use_icons
    from zettcode.tui.render import display_width

    assert icons_named(None) is NERD_ICONS
    assert icons_named("nerd") is NERD_ICONS
    assert icons_named("UNICODE") is UNICODE_ICONS
    with pytest.raises(ValueError, match="Unknown icon set"):
        icons_named("ascii")

    for icon_set in ICON_SETS.values():
        for item in fields(icon_set):
            if item.name == "name":
                continue
            glyph = getattr(icon_set, item.name)
            assert display_width(glyph) == 1, f"{icon_set.name}.{item.name}={glyph!r} is not one cell wide"
        assert icon_set.role_icon("orchestrator") == icon_set.bot_orchestrator
        assert icon_set.role_icon("implementer") == icon_set.bot_implementer
        assert icon_set.role_icon("reviewer") == icon_set.bot_reviewer
        assert icon_set.role_icon("debugger") == icon_set.bot_debugger
        assert icon_set.role_icon("maintainer") == icon_set.bot_maintainer
        assert icon_set.role_icon("custom-role") == icon_set.bot

    panel = Panel()
    harness = Harness(panel, width=20, height=4, icons=UNICODE_ICONS)
    assert panel.icons is UNICODE_ICONS
    assert current_icons() is NERD_ICONS
    with use_icons(UNICODE_ICONS):
        assert current_icons() is UNICODE_ICONS
    assert current_icons() is NERD_ICONS
    harness.app.icons = NERD_ICONS
    assert panel.icons is NERD_ICONS


def test_every_nerd_icon_stays_in_a_range_mainstream_nerd_fonts_carry():
    """A private-use glyph past the ranges older Nerd Font builds carry falls back to tofu on real terminals."""
    from dataclasses import fields

    from zettcode.tui import NERD_ICONS, UNICODE_ICONS
    from zettcode.tui.icons import NERD_FONT_SAFE_RANGES

    for item in fields(NERD_ICONS):
        if item.name == "name":
            continue
        glyph = getattr(NERD_ICONS, item.name)
        assert len(glyph) == 1, f"NERD_ICONS.{item.name} must be one code point"
        code = ord(glyph)
        if code >= 0xE000:  # the private use area is where Nerd Font glyphs live
            assert any(low <= code <= high for low, high in NERD_FONT_SAFE_RANGES), (
                f"NERD_ICONS.{item.name}=U+{code:04X} is outside the ranges older Nerd Font builds carry"
            )

    # Nerd Fonts 3.2.0 added codicons past U+EBEB (nf-cod-sparkle U+EC10 among them) and Font Awesome glyphs
    # past U+F2E0; the guard must stay at the pre-3.2 ceiling so none of them can slip back in.
    for later_addition in (0xEBEC, 0xEC10, 0xF2F2):
        assert not any(low <= later_addition <= high for low, high in NERD_FONT_SAFE_RANGES), (
            f"U+{later_addition:04X} only exists in Nerd Fonts 3.2.0+ and must stay outside NERD_FONT_SAFE_RANGES"
        )
    # nf-cod-sparkle (U+EC10) rendered as [?] in the footer; nf-fa-lightbulb (U+F0EB) exists since v2.3.3.
    assert NERD_ICONS.hint_default != "\uec10"
    assert NERD_ICONS.hint_default == "\uf0eb"
    # Both sets share the bold filled triangles so disclosure arrows stay crisp and font-safe.
    assert NERD_ICONS.chevron_right == UNICODE_ICONS.chevron_right == "\u25b8"
    assert NERD_ICONS.chevron_down == UNICODE_ICONS.chevron_down == "\u25be"


def test_the_apps_icon_set_is_bound_while_measuring_dispatching_and_ticking():
    """A row a widget builds outside ``render`` must not fall back to the default icons.

    Measuring is where a widget asks a presenter for its rows, and a click hit-tests the transcript, so both
    build rows that are then cached; reading the ambient default there would leave Nerd glyphs on a Unicode app.
    """
    from zettcode.tui import UNICODE_ICONS, current_icons

    seen: list[tuple[str, str]] = []

    class Probe(Widget):
        def measure(self, constraints: Constraints) -> Size:
            seen.append(("measure", current_icons().name))
            return constraints.constrain(Size(4, 1))

        def layout(self, rect: Rect) -> None:
            seen.append(("layout", current_icons().name))
            super().layout(rect)

        def render(self, canvas) -> None:
            seen.append(("render", current_icons().name))

        def handle(self, event: AnyEvent, host: Host) -> bool:
            seen.append(("handle", current_icons().name))
            return True

        def on_tick(self) -> bool:
            seen.append(("tick", current_icons().name))
            return False

    app = TuiApp(Probe(), width=10, height=2, icons=UNICODE_ICONS)
    app.render()
    app.dispatch(KeyEvent(key="a"))
    app.tick()

    assert [phase for phase, _ in seen] == ["layout", "render", "handle", "tick"]
    assert {name for _, name in seen} == {"unicode"}
    assert current_icons().name == "nerd"


def test_constraints_clamp_measurements_and_deflate():
    assert Constraints.tight(Size(10, 5)).constrain(Size(3, 3)) == Size(10, 5)
    assert Constraints.loose(Size(10, 5)).constrain(Size(100, 100)) == Size(10, 5)
    assert Constraints.unbounded().constrain(Size(7, 9)) == Size(7, 9)
    assert Constraints(min_width=2, max_width=8).constrain(Size(1, 1)) == Size(2, 1)
    deflated = Constraints.loose(Size(10, 10)).deflate(EdgeInsets.all(2))
    assert deflated.constrain(Size(99, 99)) == Size(6, 6)


def test_events_carry_kind_and_modifiers():
    key = KeyEvent(key="a", control=True, repeat=True)
    text = TextEvent(text="é")

    assert key.kind is EventKind.KEY
    assert text.kind is EventKind.TEXT
    assert (key.control, key.repeat) == (True, True)
    assert key.alt is False
    assert isinstance(key, KeyEvent)
    assert not isinstance(text, KeyEvent)


def test_widget_mount_runs_once_and_links_children():
    child = Tracked()
    root = Tracked((child,))

    root.mount()
    root.mount()

    assert (root.mounts, child.mounts) == (1, 1)
    assert child.parent is root

    root.unmount()

    assert (root.unmounts, child.unmounts) == (1, 1)


def test_mounting_a_subtree_inherits_the_apps_theme():
    app = TuiApp(Widget(), width=4, height=1)
    app.mount()
    try:
        leaf = Tracked()
        subtree = Tracked((Tracked((leaf,)),))
        subtree.app = app
        subtree.mount()
        assert leaf.app is app and leaf.theme is app.theme
        subtree.unmount()
    finally:
        app.close()


def test_widget_reports_resize_only_when_the_rectangle_changes():
    demo = Demo()

    demo.layout(Rect(0, 0, 10, 4))
    demo.layout(Rect(0, 0, 10, 4))
    demo.layout(Rect(0, 0, 20, 4))

    assert demo.resizes == [Rect(0, 0, 10, 4), Rect(0, 0, 20, 4)]


def test_harness_paints_a_snapshot_through_the_real_renderer():
    harness = Harness(Badge(), width=6, height=2)

    snapshot = harness.render()

    assert snapshot.lines[0] == "hi    "
    assert snapshot.text.splitlines()[0] == "hi"
    assert snapshot.styled[0][0].text == "hi"
    assert snapshot.styled[0][0].style.bold is True
    assert "\x1b[" in harness.last_frame


def test_harness_delivers_text_keys_and_paste():
    harness = Harness(Demo(), width=40, height=2)

    assert harness.write("hey") is True
    assert harness.press("backspace") is True
    assert harness.paste("!!") is True

    assert harness.text().splitlines()[0] == "demo:he!!"
    assert harness.root.keys == ["backspace"]


def test_harness_focus_hooks_and_cursor_follow_the_focused_widget():
    demo = Demo()
    harness = Harness(demo, width=20, height=2)

    harness.focus(demo)
    harness.write("ab")

    assert demo.focused is True
    assert harness.render().cursor == Point(7, 0)

    harness.focus(None)

    assert demo.focused is False


def test_the_cursor_is_hidden_while_the_terminal_window_is_unfocused():
    demo = Demo()
    harness = Harness(demo, width=20, height=2)
    harness.focus(demo)
    harness.write("ab")
    assert harness.render().cursor == Point(7, 0)

    assert harness.dispatch(FocusEvent(focused=False)) is False
    assert harness.render().cursor is None

    harness.dispatch(FocusEvent(focused=True))
    assert harness.render().cursor == Point(7, 0)


def test_harness_resize_and_host_services_reach_the_widget():
    demo = Demo()
    harness = Harness(demo, width=20, height=2)
    harness.write("abc")

    harness.resize(30, 5)
    harness.render()

    assert demo.resizes[-1] == Rect(0, 0, 30, 5)

    harness.press("ctrl_c")
    assert harness.clipboard == "abc"

    harness.press("escape")
    assert harness.exited is True
