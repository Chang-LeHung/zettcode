"""The bottom panel ``/statusline`` opens: every named part of the header and status line, each with a switch."""

from __future__ import annotations

from collections.abc import Callable, Collection
from pathlib import PurePosixPath
from time import monotonic

from zettcode.plugin_api.panels import pressed
from zettcode.plugin_api.switch import SWITCH_WIDTH, Rail, draw_switch
from zettcode.presenters import labels
from zettcode.presenters.statusline import GAP, PET, Part, Row
from zettcode.tui import ARROW_DOWN, ARROW_UP, SEPARATOR, Canvas, Host, MouseAction, MouseEvent, Span, Widget
from zettcode.tui.render import Style, blend, display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, accent_ink, draw_key_footer, draw_rule

#: Rows the panel needs besides the list: top pad, title, rule, three preview rows, gap, then below the list
#: the selected part's description and the key footer.
CHROME = 10

#: The first row of the list, counted from the top of the panel.
LIST_TOP = 7

#: The least rows the list may be left with on a short screen, and the rows of the screen the panel leaves to
#: the conversation above it.
MIN_LIST = 4
LEFT_FOR_CONVERSATION = 8

STATUS_TITLE = "Status line"

#: The heading of the line a request ends on, and of the plugins' items beside the program's own.
TURN_TITLE = "Request line"

#: The rows of the screen as the panel shows them, each as its left and right side. They are built by the
#: functions that build the real rows, on a plausible session rather than the reader's own, so the names and
#: descriptions listed here are the ones the rows declare and cannot drift from them.
SAMPLE: dict[str, tuple[Row, Row]] = {
    "Header": (
        labels.header_left(PurePosixPath("~/projects/api"), "Fix the parser", "fix-the-parser"),
        labels.header_right("gpt-5", "medium"),
    ),
    STATUS_TITLE: (
        labels.status_left(
            "ready",
            permission="safe",
            self_compact=True,
            tokens=f"{ARROW_UP}12.3k {ARROW_DOWN}1.2k",
            cache="77.3% cached",
            speed="48 tok/s",
            ctx="ctx 34.0%",
        ),
        labels.status_right(),
    ),
    TURN_TITLE: (labels.turn_line(), Row()),
}

#: Every part, in the order the rows show them, and the title of the row each is on. The pet is on no row of
#: the screen; it stands under a heading of its own, last.
PARTS: tuple[Part, ...] = (*(part for sides in SAMPLE.values() for side in sides for part in side.parts()), PET)
ROW_OF: dict[str, str] = {
    **{part.name: title for title, sides in SAMPLE.items() for side in sides for part in side.parts()},
    PET.name: "Companion",
}

#: One row for each part, and one heading for each group of them.
LIST_ROWS = len(PARTS) + len(SAMPLE) + 1

#: Columns the part names take, the switch, and the word beside it.
NAME_WIDTH = 14
WORD_WIDTH = 7

#: The least columns a description is worth drawing in; narrower and the line under the list says it alone.
MIN_DESCRIPTION = 18


def statusline_rows(height: int) -> int:
    """Return the rows to ask for: the whole list when the screen has room for it, else what it can spare."""
    return max(CHROME + MIN_LIST, min(CHROME + LIST_ROWS, height - LEFT_FOR_CONVERSATION))


class StatuslinePage(Widget):
    """Choose which named parts of the header and the status line are shown.

    Shape::

        Status line                                          12 of 14 shown

          ◈ zettcode  Fix the parser · ~/projects/api              gpt-5 · medium
          ● ready · safe  ↑12.3k ↓1.2k · 77.3% cached · ctx 34.0%     ^C stop  ^D exit

          Header ──────────────────────────────────────────────────────────────
            app           ━━━━●  shown   The mark and name of the program
          ▸ session       ━━━━●  shown   The session's title; New session until it has one
            handle        ●────  hidden  The @name other sessions reach this one by
          …
          session: The session's title; New session until it has one
          ↑ ↓ part · ← → hide or show · enter apply · esc cancel

    Up and Down move between the parts, round from the last to the first and back, Left and Right (or Space) hide and show the one the marker is on, and
    the two rows above the list are what the header and the status line would look like with the choices as
    they stand, the marked part picked out. Nothing changes in the shell until Enter: Escape applies nothing.
    The switches travel the way the other panels' knobs do, from the clock and not from a frame count, and the
    list scrolls when the screen is too short for it.

    Args:
        hidden: The names of the parts that are hidden now; every other part is shown.
        extra: Items of the line a request ends on that plugins added; they are listed with the program's own.
        on_apply: Receives every part's name and whether it is shown when Enter is pressed.
        on_cancel: Called when the reader backs out.
    """

    HINT = f"{ARROW_UP} {ARROW_DOWN} part {SEPARATOR} \u2190 \u2192 hide or show {SEPARATOR} enter apply {SEPARATOR} esc cancel"
    _FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
        (
            (f"{ARROW_UP} {ARROW_DOWN}", "part"),
            ("\u2190 \u2192", "hide/show"),
            ("Space", "toggle"),
            ("Enter", "apply"),
            ("Esc", "cancel"),
        ),
        ((f"{ARROW_UP} {ARROW_DOWN}", "part"), ("\u2190 \u2192", "toggle"), ("Enter", "apply"), ("Esc", "cancel")),
        (("Space", "toggle"), ("Enter", "apply"), ("Esc", "cancel")),
        (("Enter", "apply"), ("Esc", "cancel")),
    )

    def __init__(
        self,
        hidden: Collection[str],
        extra: Collection[Part] = (),
        *,
        on_apply: Callable[[dict[str, bool]], None],
        on_cancel: Callable[[], None],
    ) -> None:
        """Start with every switch where the settings are now, and the marker on the first part."""
        super().__init__()
        self.parts: tuple[Part, ...] = (*PARTS[:-1], *extra, PET)
        self.row_of = {**ROW_OF, **{part.name: TURN_TITLE for part in extra}}
        self.start = {part.name: part.name not in hidden for part in self.parts}
        self.switches = {name: Rail(("hidden", "shown"), int(shown)) for name, shown in self.start.items()}
        self.on_apply = on_apply
        self.on_cancel = on_cancel
        #: The part the marker is on, as an index into :data:`PARTS`.
        self.mark = 0
        #: The first visible row of the list, counted in list rows (headings included).
        self.top = 0
        self._token = f"statusline-panel:{id(self)}"
        self._lines: list[tuple[str, int]] = []
        previous = None
        for index, part in enumerate(self.parts):
            if self.row_of[part.name] != previous:
                self._lines.append(("heading", index))
                previous = self.row_of[part.name]
            self._lines.append(("part", index))

    @property
    def focusable(self) -> bool:
        """Take focus when the shell pushes the page, so the keys reach it."""
        return True

    @property
    def shown(self) -> dict[str, bool]:
        """Return every part's name and whether it is shown once the switches arrive."""
        return {name: bool(rail.selected) for name, rail in self.switches.items()}

    @property
    def changed(self) -> bool:
        """Return whether any switch is anywhere but where it started."""
        return self.shown != self.start

    @property
    def moving(self) -> bool:
        """Return whether a switch is still on its way."""
        return any(rail.moving for rail in self.switches.values())

    def _now(self) -> float:
        return self.app.clock() if self.app is not None else monotonic()

    def set(self, name: str, shown: bool) -> None:
        """Send one part's switch to shown or hidden, and set the marker on it."""
        self.mark = next(index for index, part in enumerate(self.parts) if part.name == name)
        reduced = self.app is not None and self.app.reduced_motion
        if self.switches[name].choose(int(shown), self._now(), instant=reduced) and self.app is not None:
            self.app.scheduler.animate(self._token)

    def on_unmount(self) -> None:
        """Release the frame loop, so a panel put away mid-slide stops costing frames."""
        for rail in self.switches.values():
            rail.moving = False
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    def on_tick(self) -> bool:
        """Hand the frame loop back once every switch has arrived; say whether the picture is still changing."""
        now = self._now()
        landed = False
        for rail in self.switches.values():
            landed |= rail.arrive(now)
        if not self.moving and self.app is not None:
            self.app.scheduler.animate(self._token, active=False)
        return self.moving or landed

    def capture_event(self, event, host: Host) -> bool:
        """Take Escape before the focused widget can."""
        if pressed(event) == "escape":
            self.on_cancel()
            return True
        return False

    def handle(self, event, host: Host) -> bool:
        """Move the marker with Up and Down, hide and show with Left and Right, and apply with Enter."""
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)
        name = self.parts[self.mark].name
        match pressed(event):
            case "up" | "backtab":
                self.mark = (self.mark - 1) % len(self.parts)
            case "down" | "tab":
                self.mark = (self.mark + 1) % len(self.parts)
            case "pageup" | "page_up":
                self.mark = max(0, self.mark - max(1, self._view() - 1))
            case "pagedown" | "page_down":
                self.mark = min(len(self.parts) - 1, self.mark + max(1, self._view() - 1))
            case "home":
                self.mark = 0
            case "end":
                self.mark = len(self.parts) - 1
            case "left":
                self.set(name, False)
            case "right":
                self.set(name, True)
            case " ":
                self.set(name, not self.switches[name].selected)
            case "enter":
                self.on_apply(self.shown)
            case _:
                return False
        return True

    def _handle_mouse(self, event: MouseEvent) -> bool:
        """Mark the part under a click, and flip its switch when the click is on the switch or its word."""
        if event.action is MouseAction.SCROLL_UP:
            self.mark = max(0, self.mark - 1)
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            self.mark = min(len(self.parts) - 1, self.mark + 1)
            return True
        if event.action is not MouseAction.DOWN:
            return False
        offset = event.y - (self.rect.y + LIST_TOP)
        index = self.top + offset
        if not 0 <= offset < self._view() or index >= len(self._lines):
            return False
        kind, part = self._lines[index]
        if kind != "part":
            return False
        name = self.parts[part].name
        start = self._switch_column()
        if start <= event.x < start + SWITCH_WIDTH + 1 + WORD_WIDTH:
            self.set(name, not self.switches[name].selected)
        else:
            self.mark = part
        return True

    def _name_width(self) -> int:
        """Return responsive part-name column width: grows for custom plugin parts, shrinks on narrow screens."""
        room = max(0, self.rect.width - 4)
        switch_block = SWITCH_WIDTH + 1 + WORD_WIDTH
        natural = max((display_width(part.name) for part in self.parts), default=NAME_WIDTH)
        desired = max(NAME_WIDTH, natural + 1) if room >= 72 else NAME_WIDTH
        avail = room - 2 - switch_block
        if avail < desired:
            return max(8, min(desired, avail))
        return min(desired, 24)

    def _view(self) -> int:
        """Return how many rows of the list the panel has room for."""
        return max(1, self.rect.height - CHROME)

    def _switch_column(self) -> int:
        """Return the column the first switch cell is in."""
        return self.rect.x + 2 + 2 + self._name_width()

    def _reveal(self) -> None:
        """Scroll the list the least that shows the marked part, and its heading when it is the first of its row."""
        view = self._view()
        row = self._lines.index(("part", self.mark))
        first = row - 1 if self._lines[row - 1][0] == "heading" else row
        if first < self.top:
            self.top = first
        if row >= self.top + view:
            self.top = row - view + 1
        self.top = max(0, min(self.top, len(self._lines) - view))

    def render(self, canvas: Canvas) -> None:
        """Fill the panel, then draw the title, the preview, the list, the description and the keys."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        bold = Style(foreground=theme.text, background=surface, bold=True)
        canvas.draw_text(x, self.rect.y + 1, STATUS_TITLE, bold, max_width=room)
        count = sum(self.shown.values())
        gap = room - display_width(STATUS_TITLE) - 2
        right_spans: tuple[Span, ...] = ()
        if self.changed:
            pill = Span(
                " not applied ", Style(foreground=accent_ink(theme, theme.warning), background=theme.warning, bold=True)
            )
            full = (
                Span(f"{count} of {len(self.parts)} shown ", Style(foreground=theme.subtle, background=surface)),
                pill,
            )
            compact = (Span(f"{count}/{len(self.parts)} ", Style(foreground=theme.subtle, background=surface)), pill)
            for candidate in (full, compact, (pill,)):
                if sum(display_width(span.text) for span in candidate) <= gap:
                    right_spans = candidate
                    break
        else:
            for text in (f"{count} of {len(self.parts)} shown", f"{count}/{len(self.parts)}"):
                if display_width(text) <= gap:
                    right_spans = (Span(text, Style(foreground=theme.muted, background=surface)),)
                    break
        if right_spans:
            rw = sum(display_width(span.text) for span in right_spans)
            canvas.draw_spans(self.rect.right - 2 - rw, self.rect.y + 1, right_spans, max_width=rw)

        draw_rule(canvas, theme, x, self.rect.y + 2, room, background=surface)
        marked_row = self.row_of[self.parts[self.mark].name]
        for offset, (title, (left, right)) in enumerate(SAMPLE.items()):
            # Compute the shortcut at paint time so the guide can select a platform-independent example.
            if title == STATUS_TITLE:
                right = labels.status_right()
            self._draw_preview(canvas, (left, right), self.rect.y + 3 + offset, active=title == marked_row)
        self._reveal()
        part = self.parts[self.mark]
        description = (
            f"{part.name}: {part.summary}" if self.shown[part.name] else f"{part.name} is hidden: {part.summary}"
        )
        head = f"{part.name}:" if self.shown[part.name] else f"{part.name} is hidden:"
        desc_lines = wrap_words(description, max(1, room))
        self._draw_list(canvas)
        # CHROME reserves rect.bottom - 3 between the list and rect.bottom - 2; reuse it when the summary wraps.
        if len(desc_lines) > 1 and self.rect.bottom - 3 >= self.rect.y + LIST_TOP + self._view():
            top_y = self.rect.bottom - 3
            second_line = truncate(" ".join(desc_lines[1:]), room) if len(desc_lines) > 2 else desc_lines[1]
            canvas.draw_text(
                x, top_y, desc_lines[0], Style(foreground=theme.subtle, background=surface), max_width=room
            )
            canvas.draw_text(x, top_y, head, bold, max_width=min(room, display_width(head)))
            canvas.draw_text(
                x,
                self.rect.bottom - 2,
                second_line,
                Style(foreground=theme.subtle, background=surface),
                max_width=room,
            )
        else:
            canvas.draw_text(
                x,
                self.rect.bottom - 2,
                truncate(description, room),
                Style(foreground=theme.subtle, background=surface),
                max_width=room,
            )
            canvas.draw_text(x, self.rect.bottom - 2, head, bold, max_width=min(room, display_width(head)))
        draw_key_footer(canvas, theme, x, self.rect.bottom - 1, room, self._FOOTER_CANDIDATES, background=surface)

    def _draw_preview(self, canvas: Canvas, sides: tuple[Row, Row], y: int, *, active: bool = False) -> None:
        """Draw one row of the screen as it would read with the switches as they stand, in a strip of its own."""
        theme = self.theme
        strip = blend(theme.surface_alt, theme.accent if active else theme.muted, 0.14 if active else 0.10)
        left = self.rect.x
        width = self.rect.width
        canvas.fill(left, y, width, 1, Style(background=strip))
        gutter_colour = theme.accent_bright if active else theme.border
        canvas.draw_text(left, y, "\u258e", Style(foreground=gutter_colour, background=strip, bold=active))
        hidden = {name for name, shown in self.shown.items() if not shown}
        runs = [self._runs(side, hidden) for side in sides]
        lengths = [sum(display_width(text) for text, _ in side) for side in runs]
        if not any(lengths):
            canvas.draw_text(
                left + 2, y, "nothing is shown here", Style(foreground=theme.muted, background=strip, italic=True)
            )
            return
        # The right side keeps its width and the left gives way, as the real bar does.
        content_left = left + 1
        content_width = max(0, width - (1 if lengths[1] else 3))
        right_at = max(content_left, content_left + content_width - lengths[1])
        room = max(0, right_at - content_left - (display_width(GAP) if lengths[1] else 0))
        self._draw_runs(canvas, runs[0], content_left, y, min(room, content_width), strip)
        self._draw_runs(canvas, runs[1], right_at, y, lengths[1], strip)

    @staticmethod
    def _runs(side: Row, hidden: Collection[str]) -> list[tuple[str, str | None]]:
        """Return a side as the runs of text it is written in, each with the part it belongs to (``None`` for glue)."""
        runs: list[tuple[str, str | None]] = []
        for glue, part in side.shown(hidden):
            runs.extend([(glue, None), (part.text, part.name)])
        return [*runs, (side.trail, None)] if runs and side.trail else runs

    def _draw_runs(
        self, canvas: Canvas, runs: list[tuple[str, str | None]], x: int, y: int, room: int, strip: str
    ) -> None:
        """Draw a side's runs one after the other, the marked part picked out, and stop when the room is used."""
        theme = self.theme
        marked = self.parts[self.mark].name
        column = x
        for piece, name in runs:
            left = room - (column - x)
            if left <= 0:
                break
            style = (
                Style(foreground=theme.text, background=strip, bold=True)
                if name == marked
                else Style(foreground=theme.muted, background=strip)
            )
            text = truncate(piece, left) if display_width(piece) > left else piece
            canvas.draw_text(column, y, text, style, max_width=left)
            column += display_width(text)

    def _draw_list(self, canvas: Canvas) -> None:
        """Draw the visible rows of the list: a heading for each screen row, then its parts with their switches."""
        theme = self.theme
        surface = theme.surface_alt
        x = self.rect.x + 2
        right = self.rect.right - 2
        view = self._view()
        name_w = self._name_width()
        switch = self._switch_column()
        scrollable = len(self._lines) > view
        now = self._now()
        for offset in range(view):
            index = self.top + offset
            if index >= len(self._lines):
                break
            y = self.rect.y + LIST_TOP + offset
            kind, at = self._lines[index]
            if kind == "heading":
                title = self.row_of[self.parts[at].name]
                canvas.draw_text(x, y, "\u25c8 ", Style(foreground=theme.accent_bright, background=surface, bold=True))
                canvas.draw_text(x + 2, y, title, Style(foreground=theme.text, background=surface, bold=True))
                start = x + 2 + display_width(title) + 1
                if start < right:
                    draw_rule(canvas, theme, start, y, right - start, background=surface)
                continue
            part = self.parts[at]
            rail = self.switches[part.name]
            on = rail.position(now)
            marked = at == self.mark
            band = theme.selection if marked else surface
            groove = blend(theme.muted, band, 0.55)
            if marked:
                canvas.fill(x, y, max(0, right - x), 1, Style(background=band))
                canvas.draw_text(x, y, "\u25b8", Style(foreground=theme.accent, background=band, bold=True))
            lit = blend(theme.muted, theme.text, 0.55) if on < 0.5 else theme.text
            name_style = Style(foreground=lit if on >= 0.5 else blend(theme.muted, band, 0.25), background=band)
            if marked:
                name_style = Style(foreground=theme.text, background=band, bold=True)
            name_text = part.name if display_width(part.name) < name_w else truncate(part.name, max(1, name_w - 1))
            canvas.draw_text(x + 2, y, name_text, name_style, max_width=name_w)
            if switch + SWITCH_WIDTH <= right:
                draw_switch(canvas, theme, y, switch, on, groove, background=band)
            word = "shown" if rail.selected else "hidden"
            word_x = switch + SWITCH_WIDTH + 1
            word_room = max(0, min(WORD_WIDTH, right - word_x))
            if word_room > 0:
                canvas.draw_text(
                    word_x,
                    y,
                    truncate(word, word_room),
                    Style(
                        foreground=theme.accent if rail.selected else blend(theme.muted, band, 0.25),
                        background=band,
                    ),
                    max_width=word_room,
                )
            start = switch + SWITCH_WIDTH + 1 + WORD_WIDTH + 1
            room = right - (2 if scrollable else 0) - start
            if room >= MIN_DESCRIPTION:
                canvas.draw_text(
                    start,
                    y,
                    truncate(part.summary, room),
                    Style(foreground=blend(theme.muted, band, 0.15), background=band),
                    max_width=room,
                )
        # A mark at the edge says there is more list than the screen could give it.
        edge = Style(foreground=theme.muted, background=surface)
        if self.top > 0:
            canvas.draw_text(self.rect.right - 2, self.rect.y + LIST_TOP, "\u25b2", edge)
        if self.top + view < len(self._lines):
            canvas.draw_text(self.rect.right - 2, self.rect.y + LIST_TOP + view - 1, "\u25bc", edge)

    def _draw_switch(self, canvas: Canvas, y: int, x: int, position: float, groove: str) -> None:
        """Draw one part's switch; see :func:`draw_switch`."""
        draw_switch(canvas, self.theme, y, x, position, groove)
