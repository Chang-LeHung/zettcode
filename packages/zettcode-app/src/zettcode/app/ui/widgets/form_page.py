"""The bottom panel that asks for several lines at once: Tab moves between them and Enter saves them all."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic

from zettcode.plugin_api.panels import pressed
from zettcode.plugin_api.switch import SWITCH_WIDTH, Rail, draw_switch
from zettcode.tui import (
    PROMPT,
    SEPARATOR,
    AnyEvent,
    Canvas,
    Host,
    MouseAction,
    MouseEvent,
    Rect,
    RichText,
    Span,
    Style,
    Text,
    TextArea,
    TextLine,
    Theme,
    VBox,
    Widget,
    event_key,
)
from zettcode.tui.core.geometry import Constraints, Point
from zettcode.tui.layout import Slot
from zettcode.tui.render import blend, display_width, truncate, wrap_words

#: What stands in for each character of a secret, so the reader sees that something was typed.
MASK = "\u2022"

#: The corners and rules of a field's box.
BOX_TOP_LEFT, BOX_TOP_RIGHT = "\u256d", "\u256e"
BOX_BOTTOM_LEFT, BOX_BOTTOM_RIGHT = "\u2570", "\u256f"
BOX_HORIZONTAL, BOX_VERTICAL = "\u2500", "\u2502"

#: Rows a boxed line takes (the top border with its label, the text, the bottom border) and a bare one.
BOXED_ROWS = 3
BARE_ROWS = 1

#: Rows besides the lines: the title, the reason a save was refused, two for the hint of the line the cursor is in (it
#: wraps rather than being cut off), and the keys. A form that is given a note has one more.
FORM_CHROME_ROWS = 5

#: The gap between a bare line's label and its editor, and the width of the marker that stands before the label of
#: the line the cursor is in.
LABEL_GAP = 2
MARKER_WIDTH = 2


@dataclass(frozen=True, slots=True)
class Field:
    """One line of a form.

    Attributes:
        key: What the line is called in the answers handed to the form's owner.
        label: What the reader sees beside the line.
        initial: The text it starts with.
        placeholder: Shown, muted, while the line is empty.
        hint: One sentence shown under the form while the cursor is in this line.
        required: Refuse a save while the line is empty; the label then carries a star.
        secret: Paint the line as bullets, for a token.
        switch: The word of off and then of on when the line is a switch rather than an editor.
        value: For a switch, which of its words it starts on.
    """

    key: str
    label: str
    initial: str = ""
    placeholder: str = ""
    hint: str = ""
    required: bool = False
    secret: bool = False
    switch: tuple[str, str] | None = None
    value: int = 0


class LineArea(TextArea):
    """A :class:`TextArea` that holds one line: no newline can be typed or pasted into it.

    A key is not a paragraph. A paste that carries the newline it was copied with (a token selected by triple click
    takes it along) would otherwise leave a second row in a field that has room for one, and the value saved with a
    line break inside it. Single-line editors scroll horizontally around the cursor rather than wrapping vertically
    onto a hidden second row, so the typed value always remains visible even in narrow bare-mode fields.
    """

    NEWLINE_KEYS: tuple[str, ...] = ()

    def paste(self, text: str) -> None:
        """Insert pasted text with its line breaks removed."""
        self._insert(text.replace("\r", "").replace("\n", ""))

    def _cell_width(self, text: str) -> int:
        """Return the columns ``text`` occupies when this editor paints it."""
        return display_width(text)

    def render(self, canvas: Canvas) -> None:
        """Paint one horizontally scrolled line keeping the cursor and surrounding text visible."""
        if self.rect.empty:
            return
        theme = self.theme
        width = max(1, self.rect.width)
        top = 1 if self.surface and self.rect.height >= 3 else 0
        background = theme.surface_alt if self.surface else None
        if self.surface:
            canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=background))
        body_style = Style(foreground=theme.text, background=background)
        y = self.rect.y + top
        prompt_width = self.prompt_width
        if self.prompt:
            canvas.draw_text(
                self.rect.x,
                y,
                self.prompt,
                Style(foreground=theme.accent_bright, background=background, bold=True),
                max_width=width,
            )
        field_x = self.rect.x + prompt_width
        room = width - prompt_width
        if room <= 0:
            self._cursor_screen = Point(self.rect.x + min(width - 1, prompt_width), y)
            return
        if not self.text:
            if self.placeholder:
                canvas.draw_text(
                    field_x,
                    y,
                    truncate(self.placeholder, room),
                    Style(foreground=theme.muted, background=background),
                    max_width=room,
                )
            self._cursor_screen = Point(field_x, y)
            return

        # Compute a horizontal window in character indices that keeps the cursor on screen.
        pos = max(0, min(self.position, len(self.text)))
        # Keep a cell for the cursor whenever the editor is focused, including mid-line
        # insertion points, so it is drawn on the character it precedes.
        cursor_room = max(1, room - 1) if self.focused else room
        start = 0
        before_w = self._cell_width(self.text[:pos])
        if before_w > cursor_room:
            # Walk left from pos until the slice fits cursor_room.
            used = 0
            start = pos
            while start > 0:
                step = self._cell_width(self.text[start - 1])
                if used + step > cursor_room:
                    break
                used += step
                start -= 1
        # Collect as many characters from start as fit in room.
        end = start
        used = 0
        while end < len(self.text):
            step = self._cell_width(self.text[end])
            if used + step > room:
                break
            used += step
            end += 1
        visible = self.text[start:end]
        if not self.expand_tabs:
            visible = visible.replace("\t", "\u21e5")
        canvas.draw_spans(field_x, y, self.spans_for(visible, start, body_style), max_width=room)
        cursor_col = min(max(0, room - 1), self._cell_width(self.text[start:pos]))
        self._cursor_screen = Point(field_x + cursor_col, y)


class SecretLine(LineArea):
    """A :class:`LineArea` that paints a bullet for every character instead of the character.

    Only the painting is changed; the text, the cursor and the editing keys are the editor's own, so a paste,
    Backspace and Ctrl-U work as they do anywhere, and what is saved is what was typed.
    """

    def spans_for(self, line: str, start: int, body: Style) -> tuple[Span, ...]:
        """Paint the row as bullets."""
        return (Span(MASK * len(line), body),)

    def _cell_width(self, text: str) -> int:
        """Return the columns ``text`` occupies as masked bullets, one per character."""
        return display_width(MASK) * len(text)


def _boxed_frame(canvas: Canvas, theme: Theme, rect: Rect, label: str, here: bool) -> None:
    """Draw one form box and its label, shared by editors and switches."""
    style = Style(foreground=theme.accent_bright if here else theme.muted)
    width, x, y = rect.width, rect.x, rect.y
    rule = BOX_HORIZONTAL * max(0, width - 2)
    canvas.draw_text(x, y, f"{BOX_TOP_LEFT}{rule}{BOX_TOP_RIGHT}", style, max_width=width)
    canvas.draw_text(x, y + 1, BOX_VERTICAL, style, max_width=1)
    canvas.draw_text(x + width - 1, y + 1, BOX_VERTICAL, style, max_width=1)
    canvas.draw_text(x, y + 2, f"{BOX_BOTTOM_LEFT}{rule}{BOX_BOTTOM_RIGHT}", style, max_width=width)
    if width > 6:
        words = Style(foreground=theme.accent_bright if here else theme.subtle, bold=here)
        canvas.draw_text(x + 2, y, truncate(f" {label} ", width - 4), words, max_width=width - 4)


def _bare_label(canvas: Canvas, theme: Theme, rect: Rect, label: str, here: bool, column: int) -> None:
    """Draw a form line's label outside a box, shared by editors and switches."""
    marker = f"{PROMPT} " if here else "  "
    words = Style(foreground=theme.accent_bright if here else theme.muted, bold=here)
    budget = max(0, column - 1)
    canvas.draw_text(rect.x, rect.y, truncate(marker + label, budget), words, max_width=budget)


class FieldBox(Widget):
    """One line of a form: an editor inside a box that carries the line's label.

    Shape, boxed (three rows), the box bright and the label bold while the cursor is in it::

        ╭─ Model id * ─────────────────────────────╮
        │ deepseek-chat                         │
        ╰──────────────────────────────────────╯

    Shape, bare (one row), for a terminal too short for boxes: the label, then the editor on a band of its own::

        › Model id *   deepseek-chat

    A press anywhere on the box, its border included, puts the cursor in the editor.
    """

    def __init__(self, form: FormPage, field: Field, area: LineArea) -> None:
        """Hold one editor for one line of ``form``."""
        super().__init__()
        self.form = form
        self.field = field
        self.area = area

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the editor."""
        return (self.area,)

    @property
    def here(self) -> bool:
        """Return whether the cursor is in this line."""
        return self.area.focused

    def layout(self, rect: Rect) -> None:
        """Put the editor inside the border, or after the label when there is no room for a border."""
        super().layout(rect)
        if self.form.boxed:
            self.area.layout(Rect(rect.x + 2, rect.y + 1, max(0, rect.width - 4), 1))
        else:
            column = self.form.column
            self.area.layout(Rect(rect.x + column, rect.y, max(0, rect.width - column), 1))

    def render(self, canvas: Canvas) -> None:
        """Draw the box and its label, or the bare label and the band, then the editor."""
        if self.rect.empty:
            return
        theme = self.theme
        label = self.form.label_of(self.field)
        if self.form.boxed:
            _boxed_frame(canvas, theme, self.rect, label, self.here)
        else:
            _bare_label(canvas, theme, self.rect, label, self.here, self.form.column)
            canvas.fill(self.area.rect.x, self.area.rect.y, self.area.rect.width, 1, Style(background=theme.surface))
        self.area.render(canvas)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        """Take a press on the border or the label: the editor takes one inside it for itself."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and self.rect.contains(event.x, event.y):
            host.focus(self.area)
            return True
        return False

    def cursor(self) -> Point | None:
        """Forward the editor's cursor."""
        return self.area.cursor()


class SwitchBox(Widget):
    """One line of a form that is a switch: a rail with a knob between two words.

    It is the same row the model panel uses, so a yes-or-no answer is turned over with Left, Right or Space
    instead of typed. Tab moves to it and off it like any line, Enter saves the form.
    """

    def __init__(self, form: FormPage, field: Field) -> None:
        """Start the knob on the field's word."""
        super().__init__()
        self.form = form
        self.field = field
        self.rail = Rail(field.switch or (), field.value)
        self._body = Rect(0, 0, 0, 0)
        self._token = f"form-switch:{field.key}:{id(self)}"

    @property
    def focusable(self) -> bool:
        """Take the cursor: there is no editor in the row to hold it."""
        return True

    @property
    def here(self) -> bool:
        """Return whether the cursor is in this line."""
        return self.focused

    @property
    def answer(self) -> str:
        """Return ``yes`` or ``no``: the words are what is drawn, not what the form means."""
        return "yes" if self.rail.selected else "no"

    def layout(self, rect: Rect) -> None:
        """Put the rail inside the border, or after the label when there is no room for a border."""
        super().layout(rect)
        if self.form.boxed:
            self._body = Rect(rect.x + 2, rect.y + 1, max(0, rect.width - 4), 1)
        else:
            column = self.form.column
            self._body = Rect(rect.x + column, rect.y, max(0, rect.width - column), 1)

    def render(self, canvas: Canvas) -> None:
        """Draw the box and its label, or the bare label, then the switch."""
        if self.rect.empty:
            return
        theme = self.theme
        label = self.form.label_of(self.field)
        if self.form.boxed:
            _boxed_frame(canvas, theme, self.rect, label, self.here)
        else:
            _bare_label(canvas, theme, self.rect, label, self.here, self.form.column)
            canvas.fill(self._body.x, self._body.y, self._body.width, 1, Style(background=theme.surface_alt))
        on = bool(self.rail.selected)
        draw_switch(
            canvas,
            theme,
            self._body.y,
            self._body.x,
            self.rail.position(self._now()),
            blend(theme.muted, theme.surface_alt, 0.55),
        )
        canvas.draw_text(
            self._body.x + SWITCH_WIDTH + 1,
            self._body.y,
            self.rail.words[self.rail.selected],
            Style(foreground=theme.accent if on else theme.muted, background=theme.surface_alt),
            max_width=max(0, self._body.right - self._body.x - SWITCH_WIDTH - 1),
        )

    def handle(self, event: AnyEvent, host: Host) -> bool:
        """Take a press on the line, and Left, Right, Home, End and Space on the switch."""
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and self.rect.contains(event.x, event.y):
            host.focus(self)
            if self._body.contains(event.x, event.y):
                self.choose(1 - self.rail.selected)
            return True
        key = pressed(event)
        match key:
            case "left":
                self.choose(self.rail.selected - 1)
            case "right":
                self.choose(self.rail.selected + 1)
            case "home":
                self.choose(0)
            case "end":
                self.choose(len(self.rail.words) - 1)
            case " " | "space":
                self.choose(1 - self.rail.selected)
            case _:
                return False
        return True

    def _now(self) -> float:
        """Return the frame clock, or a plain monotonic one before the widget is mounted."""
        return self.app.clock() if self.app is not None else monotonic()

    def choose(self, index: int) -> None:
        """Send the knob to a word, sliding there unless the reader asked for less motion."""
        chosen = max(0, min(len(self.rail.words) - 1, index))
        if chosen == self.rail.selected:
            return
        instant = self.app is not None and self.app.reduced_motion
        if self.rail.choose(chosen, self._now(), instant=instant) and self.app is not None:
            self.app.scheduler.animate(self._token)
        self.form._edited()
        self.invalidate()

    def on_tick(self) -> bool:
        """Hand the frame loop back once the knob has arrived; say whether the picture is still changing."""
        landed = self.rail.arrive(self._now())
        if not self.rail.moving and self.app is not None:
            self.app.scheduler.animate(self._token, active=False)
        return self.rail.moving or landed

    def on_unmount(self) -> None:
        """Release the frame loop, so a form put away mid-slide stops costing frames."""
        self.rail.moving = False
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    def cursor(self) -> Point | None:
        """Put the text cursor on the switch, which has none of its own."""
        return Point(self._body.x, self._body.y)


class FormPage(VBox):
    """Ask for several lines on one page, and refuse a save that will not do.

    Shape::

        Add a model at DeepSeek
        ● address is required                     <- why the last save was refused
        ╭─ Model id * ─────────────────────────────╮
        │ deepseek-chat                         │
        ╰──────────────────────────────────────╯
        ╭─ Token ───────────────────────────────╮
        │                                       │
        ╰──────────────────────────────────────╯
        The id the provider calls the model, exactly as its documentation writes it.
        tab next line · enter save · esc back

    Every line is a box, bright while the cursor is in it, so it reads as something to type into. A terminal too
    short for the boxes (see :func:`form_rows`) gets one row per line instead, the editor on a band of its own.

    ``on_submit`` is given every line's trimmed text by key and answers ``None`` when it took them, or ``(key, sentence)``
    when it did not; the sentence is shown above the lines, the cursor goes to the line it names, and every line stays as
    typed, so a slip costs one correction rather than the whole entry.

    Args:
        title: What is being asked, in a few words.
        fields: The lines, top to bottom.
        on_submit: Receives the trimmed answers; returns ``None`` to accept or a refusal.
        on_cancel: Called on Escape.
        note: One line under the title that says how to use the form; none by default, because the keys line does.
        cancel_label: What the keys line says Escape does.
        save_label: What the keys line says Enter does.
    """

    def __init__(
        self,
        title: str,
        fields: Sequence[Field],
        *,
        on_submit: Callable[[dict[str, str]], tuple[str, str] | None],
        on_cancel: Callable[[], None],
        note: str = "",
        cancel_label: str = "esc back",
        save_label: str = "enter save",
    ) -> None:
        """Build the form with the cursor in the first line."""
        if not fields:
            raise ValueError("A form needs at least one line")
        self.title = title
        self.fields = tuple(fields)
        self.note = note
        self.on_submit = on_submit
        self.on_cancel = on_cancel
        #: Why the last save was refused; empty until one is, and again as soon as the reader types.
        self.refusal = ""
        #: Whether the lines are drawn in boxes; decided at each layout, by whether the panel is tall enough.
        self.boxed = True
        self.areas: dict[str, LineArea] = {}
        self.switches: dict[str, SwitchBox] = {}
        self.controls: dict[str, Widget] = {}
        for field in self.fields:
            if field.switch is not None:
                switch = SwitchBox(self, field)
                self.switches[field.key] = switch
                self.controls[field.key] = switch
                continue
            area = (SecretLine if field.secret else LineArea)(
                prompt="", placeholder=field.placeholder, max_height=1, on_change=self._edited
            )
            if field.initial:
                area.set_text(field.initial)
            self.areas[field.key] = area
            self.controls[field.key] = area
        #: Where a bare line's editor starts: after the marker, the longest label, and the gap.
        self._natural_column = (
            max(display_width(self.label_of(field)) for field in self.fields) + MARKER_WIDTH + LABEL_GAP
        )
        self.column = self._natural_column
        self._field_top = 0
        self._field_visible = len(self.fields)
        #: Width the heading is laid out in while windowed, so its scroll counter never overlaps it.
        self._heading_room: int | None = None
        self._heading = RichText(self._heading_lines, word_wrap=True)
        self._hint = RichText(self._hint_line, wrap=True, word_wrap=True)
        self._save_label = save_label
        self._cancel_label = cancel_label
        self._keys = Text(self._keys_line, muted=True)
        rows: list[Slot] = [
            Slot(self._heading, size=lambda width: self._heading.measure(Constraints(max_width=width)).height)
        ]
        field_widgets: list[Widget] = []
        for field in self.fields:
            widget: Widget = (
                self.switches[field.key] if field.switch is not None else FieldBox(self, field, self.areas[field.key])
            )
            field_widgets.append(widget)
            rows.append(Slot(widget, size=lambda width: self.line_rows))
        self._field_widgets: tuple[Widget, ...] = tuple(field_widgets)
        rows += [Slot(self._hint, size=2), Slot(self._keys, size=1)]
        super().__init__(rows)

    def _keys_line(self) -> str:
        """Pick the richest key footer that fits on one row."""
        full = f"tab next line {SEPARATOR} {self._save_label} {SEPARATOR} {self._cancel_label}"
        width = self.rect.width or 80
        if display_width(full) <= width:
            return full
        compact = f"tab {SEPARATOR} {self._save_label} {SEPARATOR} {self._cancel_label}"
        if display_width(compact) <= width:
            return compact
        return truncate(f"{self._save_label} {SEPARATOR} {self._cancel_label}", width)

    # -- geometry --------------------------------------------------------------------
    @property
    def line_rows(self) -> int:
        """Return the rows one line takes now: three in a box, one without."""
        return BOXED_ROWS if self.boxed else BARE_ROWS

    def layout(self, rect: Rect) -> None:
        """Choose boxes when the panel is tall enough, or window bare lines so the focused field stays visible."""
        self._heading_room = None
        self.boxed = rect.height >= form_rows(len(self.fields), note=bool(self.note))
        if rect.width > 0:
            max_col = max(10, rect.width // 2) if rect.width >= 20 else max(4, rect.width // 2)
            self.column = min(self._natural_column, max_col)
        else:
            self.column = self._natural_column

        heading_h = self._heading.measure(Constraints(max_width=max(1, rect.width))).height
        bare_needed = heading_h + len(self.fields) + 3
        if self.boxed or rect.empty or bare_needed <= rect.height:
            self._field_top = 0
            self._field_visible = len(self.fields)
            super().layout(rect)
            return

        # Short terminal: even one row per field overflows. Keep heading, keys, optional hint,
        # and a scrolling window of bare fields centered around the currently focused field.
        Widget.layout(self, rect)
        focused_idx = self._focused_index()
        tag = f"{focused_idx + 1}/{len(self.fields)}"
        tag_w = display_width(tag)
        counter_w = tag_w + 1 if rect.width >= tag_w + 8 else 0
        self._heading_room = max(1, rect.width - counter_w)
        heading_h = self._heading.measure(Constraints(max_width=self._heading_room)).height
        min_body = 2 if rect.height >= 3 else 1
        if self.refusal:
            # A refusal answers Enter, so show all of its rows before spending rows elsewhere.
            head_cap = max(1, min(heading_h, rect.height - min_body))
        elif self.note:
            note_rows = len(wrap_words(self.note, self._heading_room))
            head_cap = max(1, min(heading_h, 1 + note_rows, rect.height - min_body))
        else:
            head_cap = 1
        head_h = min(heading_h, head_cap, rect.height)
        keys_h = 1 if rect.height - head_h >= 2 else 0
        remaining = max(0, rect.height - head_h - keys_h)
        has_hint = bool(self._hint_line().text)
        hint_h = 1 if has_hint and remaining >= 3 else 0
        field_rows = max(0, remaining - hint_h)
        self._field_visible = min(len(self.fields), field_rows)
        if self._field_visible > 0:
            if focused_idx < self._field_top:
                self._field_top = focused_idx
            elif focused_idx >= self._field_top + self._field_visible:
                self._field_top = focused_idx - self._field_visible + 1
            self._field_top = max(0, min(self._field_top, len(self.fields) - self._field_visible))
        else:
            self._field_top = 0

        y = rect.y
        self._heading.layout(Rect(rect.x, y, self._heading_room, head_h))
        y += head_h
        visible_end = self._field_top + self._field_visible
        for idx, widget in enumerate(self._field_widgets):
            if self._field_top <= idx < visible_end:
                widget.layout(Rect(rect.x, y, rect.width, 1))
                y += 1
            else:
                widget.layout(Rect(rect.x, rect.y, 0, 0))
        self._hint.layout(Rect(rect.x, y, rect.width, hint_h))
        y += hint_h
        self._keys.layout(Rect(rect.x, y, rect.width, keys_h))

    def _focused_index(self) -> int:
        """Return the zero-based index of the currently focused field, defaulting to 0."""
        for idx, field in enumerate(self.fields):
            if self.controls[field.key].focused:
                return idx
        return 0

    @staticmethod
    def label_of(field: Field) -> str:
        """Return a line's label, starred when the line is required."""
        return f"{field.label} *" if field.required else field.label

    # -- painting --------------------------------------------------------------------
    def render(self, canvas: Canvas) -> None:
        """Fill the panel first: a page over the conversation owes the screen a surface.

        Without the fill whatever the frame underneath drew in these cells shows through the gaps between the panel's
        own text.
        """
        canvas.fill(
            self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=self.theme.surface_alt)
        )
        super().render(canvas)
        if 0 < self._field_visible < len(self.fields) and self._heading.rect.height > 0:
            tag = f"{self._focused_index() + 1}/{len(self.fields)}"
            tag_w = display_width(tag)
            if self.rect.width >= tag_w + 8:
                canvas.draw_text(
                    self.rect.right - tag_w,
                    self._heading.rect.y,
                    tag,
                    Style(foreground=self.theme.muted, background=self.theme.surface_alt),
                    max_width=tag_w,
                )

    def _heading_lines(self) -> tuple[TextLine, ...]:
        """Return the title, the last refusal, the form's note, and a blank breathing row when there is neither."""
        theme = self.theme
        title = self.title
        if self._heading_room is not None:
            title = truncate(title, max(1, self._heading_room))
        lines = [TextLine((Span(title, Style(foreground=theme.text, bold=True)),))]
        if self.refusal:
            lines.append(TextLine((Span(self.refusal, Style(foreground=theme.warning)),)))
        if self.note:
            lines.append(TextLine((Span(self.note, Style(foreground=theme.muted)),)))
        if not self.refusal and not self.note:
            lines.append(TextLine())
        return tuple(lines)

    def _hint_line(self) -> TextLine:
        """Return the hint of the line the cursor is in, or nothing when it is in none."""
        for field in self.fields:
            if self.controls[field.key].focused and field.hint:
                return TextLine((Span(field.hint, Style(foreground=self.theme.muted)),))
        return TextLine()

    def _edited(self) -> None:
        """Forget the refusal once the reader starts correcting it."""
        self.refusal = ""

    # -- the answers -----------------------------------------------------------------
    @property
    def values(self) -> dict[str, str]:
        """Return every line's answer by key: trimmed text, or ``yes``/``no`` for a switch."""
        return {
            field.key: (
                "yes"
                if field.switch is not None and self.switches[field.key].rail.selected
                else "no"
                if field.switch is not None
                else self.areas[field.key].text.strip()
            )
            for field in self.fields
        }

    def focus_key(self) -> str | None:
        """Return the key of the line the cursor is in, if it is in one."""
        return next((key for key, control in self.controls.items() if control.focused), None)

    def _refuse(self, host: Host, key: str, reason: str) -> None:
        """Say why nothing was saved and put the cursor where it can be fixed."""
        self.refusal = reason
        control = self.controls.get(key)
        if control is not None:
            host.focus(control)
        host.request_layout()

    def _submit(self, host: Host) -> None:
        """Save, unless a required line is empty or the owner refuses; never clears a line."""
        values = self.values
        for field in self.fields:
            if field.required and not values[field.key]:
                self._refuse(host, field.key, f"{field.label.lower()} is required")
                return
        refused = self.on_submit(values)
        if refused is not None:
            self._refuse(host, *refused)

    def _move(self, host: Host, step: int) -> None:
        """Put the cursor in the next or the previous line, going round at either end."""
        keys = [field.key for field in self.fields]
        here = self.focus_key()
        index = (keys.index(here) + step) % len(keys) if here in keys else 0
        host.focus(self.controls[keys[index]])
        if self._field_visible < len(self.fields):
            host.request_layout()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Take Escape, Enter and the keys that move between lines before the editor can.

        Up and Down move between lines as Tab and Shift-Tab do: in a one-line editor they have nothing else to do
        (the history of what was typed elsewhere is not wanted here).
        """
        if isinstance(event, MouseEvent) and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            if self.rect.contains(event.x, event.y) and len(self.fields) > 1:
                self._move(host, -1 if event.action is MouseAction.SCROLL_UP else 1)
                return True
        key = event_key(event)
        if key == "escape":
            self.on_cancel()
            return True
        if key == "enter":
            self._submit(host)
            return True
        if key in ("tab", "down"):
            self._move(host, 1)
            return True
        if key in ("backtab", "up"):
            self._move(host, -1)
            return True
        return False

    @property
    def focusable(self) -> bool:
        """Leave focus to the lines inside."""
        return False

    def preferred_height(self, width: int) -> int:
        """Return how many rows the panel needs."""
        return self.measure(Constraints(max_width=width)).height


def form_rows(fields: int, *, note: bool = False) -> int:
    """Return the height of a panel whose lines are all in boxes: three rows each, and the rows around them.

    A panel given fewer rows than this (a short terminal) draws its lines bare, one row each.
    """
    return FORM_CHROME_ROWS + (1 if note else 0) + BOXED_ROWS * fields


__all__ = ["FORM_CHROME_ROWS", "Field", "FieldBox", "FormPage", "LineArea", "SecretLine", "SwitchBox", "form_rows"]
