"""The bottom panel a question from the model appears in."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.sdk.events import QuestionAsked
from zettcode.tui import (
    DONE,
    ELLIPSIS,
    MARKER,
    PROMPT,
    SEPARATOR,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    PasteEvent,
    RichText,
    Span,
    Style,
    Text,
    TextArea,
    TextEvent,
    TextLine,
    VBox,
    Widget,
    event_key,
)
from zettcode.tui.core.geometry import Constraints, Rect, Size
from zettcode.tui.layout import Slot
from zettcode.tui.render import display_width, wrap_styled_words

#: Options drawn at once; a longer list scrolls around the highlight, because
#: the model may offer twenty and the panel cannot grow to fit them all.
VISIBLE_OPTIONS = 6

#: Rows the choices ask for: the visible options plus the row that announces the
#: ones above and the one that announces the ones below.
OPTION_ROWS = VISIBLE_OPTIONS + 2

#: Keys that edit the draft, by the names this framework folds modifiers into.
#: Only these (and text or a paste) take the marker back to the line: a shell
#: shortcut, a page key, or a key nothing handles must leave it where the reader
#: put it. Printable input arrives as text, so a bare letter is not listed.
EDITING_KEYS = frozenset(
    {
        "left",
        "right",
        "home",
        "end",
        "ctrl_home",
        "ctrl_end",
        "ctrl_left",
        "ctrl_right",
        "alt_left",
        "alt_right",
        "ctrl_a",
        "ctrl_b",
        "ctrl_e",
        "ctrl_f",
        "ctrl_p",
        "ctrl_n",
        "backspace",
        "delete",
        "ctrl_d",
        "ctrl_w",
        "alt_backspace",
        "ctrl_u",
        "ctrl_k",
        "ctrl_y",
        "ctrl_z",
        "ctrl_underscore",
        "ctrl_r",
        "alt_enter",
        "shift_enter",
    }
)

#: The Alt keys the editor handles when a terminal reports the modifier as a flag
#: rather than folding it into the name — its legacy ``ESC <key>`` motions.
LEGACY_ALT_EDITS = frozenset({"b", "f", "d", "<", ">"})

#: What the row that finishes a multiple-choice answer looks like.
SEND = "\u27a4 send"


def _rows(widget: Widget) -> Callable[[int], int]:
    """Return the height one child asks for at the width it is given."""
    return lambda width: widget.measure(Constraints(max_width=width)).height


class _ChoicesView(Widget):
    """Wrapped, full-width banded option rows windowed cleanly around the highlighted option."""

    def __init__(self, page: AskUserPage) -> None:
        super().__init__()
        self.page = page

    def _option_visual_rows(self, index: int, width: int) -> list[tuple[tuple[Span, ...], str | None]]:
        """Wrap one option label with hanging indent under its text, returning ``(spans, band_bg)`` rows."""
        theme = self.theme
        highlighted = index == self.page.selected and not self.page._typing
        checked = self.page._checked(index)
        marker = f"{MARKER} " if highlighted else "  "
        if highlighted:
            bg: str | None = theme.selection
            style = Style(foreground=theme.text, background=bg, bold=True)
        elif checked:
            bg = theme.surface
            style = Style(foreground=theme.text, background=bg)
        else:
            bg = None
            style = Style(foreground=theme.text)
        prefix_lead = f" {marker}"
        box_text = f"{DONE}  " if checked else "   "
        number_text = f"{index + 1}. "
        prefix_w = display_width(prefix_lead) + display_width(box_text) + display_width(number_text)
        body_room = max(1, width - prefix_w)
        label_text = self.page._one_line(self.page.question.options[index])
        wrapped = wrap_styled_words((Span(label_text, style),), body_room)
        box_span = Span(box_text, Style(foreground=theme.accent, background=bg))
        rows: list[tuple[tuple[Span, ...], str | None]] = []
        for pos, chunk in enumerate(wrapped):
            if pos == 0:
                spans = (Span(prefix_lead, style), box_span, Span(number_text, style), *chunk)
            else:
                spans = (Span(" " * prefix_w, style), *chunk)
            rows.append((spans, bg))
        return rows

    def _window_rows_with_options(
        self, width: int, view: int
    ) -> tuple[list[tuple[tuple[Span, ...], str | None]], list[int | None]]:
        """Return ``(visual_rows, row_option_indices)`` for the visible slice inside ``view`` rows."""
        total = len(self.page.question.options)
        if total == 0 or width <= 0 or view <= 0:
            return [], []
        theme = self.theme
        # Start from the option slice, then trim if wrapped rows exceed the available visual budget.
        start, stop = self.page._window(view)
        selected = min(max(self.page.selected, 0), total - 1)
        rendered_by_opt = {idx: self._option_visual_rows(idx, width) for idx in range(start, stop)}
        # Ensure the selected option's rows always fit; shrink farthest options if wrapped rows overflow ``view``.
        while True:
            announces = (1 if start > 0 else 0) + (1 if stop < total else 0)
            body_rows = sum(len(rendered_by_opt[idx]) for idx in range(start, stop))
            if body_rows + announces <= view:
                break
            if stop - start <= 1:
                break
            if selected - start >= stop - 1 - selected and start < selected:
                start += 1
            elif stop - 1 > selected:
                stop -= 1
            elif start < selected:
                start += 1
            else:
                break
        announces = (1 if start > 0 else 0) + (1 if stop < total else 0)
        body_rows = sum(len(rendered_by_opt[idx]) for idx in range(start, stop))
        show_announcements = body_rows + announces <= view
        rows: list[tuple[tuple[Span, ...], str | None]] = []
        row_options: list[int | None] = []
        if start > 0 and show_announcements:
            rows.append(((Span(f"  {ELLIPSIS} {start} above", Style(foreground=theme.muted)),), None))
            row_options.append(None)
        for idx in range(start, stop):
            opt_rows = rendered_by_opt[idx]
            rows.extend(opt_rows)
            row_options.extend([idx] * len(opt_rows))
        if stop < total and show_announcements:
            rows.append(((Span(f"  {ELLIPSIS} {total - stop} below", Style(foreground=theme.muted)),), None))
            row_options.append(None)
        return rows[:view], row_options[:view]

    def _window_rows(self, width: int, view: int) -> list[tuple[tuple[Span, ...], str | None]]:
        """Return the wrapped visual rows for the visible option slice inside ``view`` rows."""
        return self._window_rows_with_options(width, view)[0]

    def measure(self, constraints: Constraints) -> Size:
        """Ask for the wrapped height of the visible option window at the offered width."""
        width = constraints.max_width if constraints.max_width is not None else 80
        total = len(self.page.question.options)
        if total == 0:
            return constraints.constrain(Size(0, 0))
        if self.page._option_view is not None:
            view = self.page._option_view
            rows = self._window_rows(max(1, width), view)
            return constraints.constrain(Size(width, len(rows)))
        # Natural measurement: show up to VISIBLE_OPTIONS options fully wrapped, capped at 10 rows
        # when many multi-line options exist so the question panel stays compact over the transcript.
        start, stop = self.page._window(OPTION_ROWS)
        announces = (1 if start > 0 else 0) + (1 if stop < total else 0)
        height = announces + sum(len(self._option_visual_rows(idx, max(1, width))) for idx in range(start, stop))
        if total > 2:
            height = min(height, max(OPTION_ROWS, 10))
        # Snap to the exact rows the window paints at that height so wrapped options and
        # announcements never leave an allocatable blank row inside the choices block.
        for _ in range(3):
            painted = len(self._window_rows(max(1, width), max(1, height)))
            if painted == height or painted <= 0:
                break
            height = painted
        return constraints.constrain(Size(width, height))

    def render(self, canvas: Canvas) -> None:
        """Paint each visible wrapped row with a full-width band for highlighted/checked options."""
        if self.rect.empty:
            return
        rows = self._window_rows(self.rect.width, self.rect.height)
        for offset, (spans, bg) in enumerate(rows[: self.rect.height]):
            y = self.rect.y + offset
            if bg is not None:
                canvas.fill(self.rect.x, y, self.rect.width, 1, Style(background=bg))
            canvas.draw_spans(self.rect.x, y, spans, max_width=self.rect.width)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        """Allow clicking an option row to highlight/select or toggle it immediately."""
        if not isinstance(event, MouseEvent) or not self.rect.contains(event.x, event.y):
            return False
        if event.action is MouseAction.DOWN and event.button == 0:
            _, row_options = self._window_rows_with_options(self.rect.width, self.rect.height)
            row = event.y - self.rect.y
            if 0 <= row < len(row_options):
                opt_index = row_options[row]
                if opt_index is not None:
                    self.page._set_typing(False)
                    self.page.selected = opt_index
                    if not self.page._act(host):
                        host.request_layout()
                    return True
        return False


class AskUserPage(VBox):
    """One question, its choices, and the line an answer can be typed into.

    Shape::

        Which format should I write the summary in?
         \u25b8 \u2713 1. Markdown                     <- the choices, marked while they have the focus
            2. Plain text
         \u203a my own words                        <- the line, marked while it is being written
        up/down choose, enter sends \u00b7 type or tab to edit \u00b7 esc

    A single-choice question sends the highlighted row on ``Enter``, the way every
    other picker in the shell works. A multiple-choice one checks and unchecks
    rows instead, and grows a ``send`` row to finish with::

         \u25b8 \u2713 1. Summary
           \u2713 2. Diff
           \u27a4 send

    Under the choices sits the answer line, with no label of its own, so a reader
    can pick a choice or answer in their own words — and a multiple-choice answer
    is its ticks *plus* whatever was typed beside them.

    The marker and the band say which block has the focus. Typing (or any other
    edit) puts them on the answer line; ``Up``/``Down`` give them back to the
    choices with the text still in the line, ``Tab`` moves to the line and
    ``Shift-Tab`` back to the choices without changing it. So a reader can pick a
    row, change their mind, and go on writing the draft — and ``Enter`` acts on
    whatever is marked: the words while the line is being written, the highlighted
    row after that. Choosing a row sends that row, not a draft that was left in
    the line.

    A draft long enough to scroll takes the prompt row with it; the band across
    the editor's visible rows is what still says the line has the focus.

    The choice rows never leave the panel; when the terminal is too short for the
    question and its rows, the choices are windowed to the rows they are given,
    around the highlight, so the row the arrows are on is always on screen.

    Without choices, the panel has one labelled editor and keeps the keys below
    it, where they remain visible while typing::

        What should I call it?
        Answer \u203a
        Enter to send \u00b7 Esc to cancel

    Args:
        question: What the model asked, with its options.
        on_answer: Receives the trimmed answer when the reader sends it.
        on_cancel: Called when the reader presses Escape; the shell tells the
            model the question was declined.
        position: Reads this question's place among the ones waiting, as
            ``(index, total)`` at paint time; shown when the model asked several
            in one response.
    """

    def __init__(
        self,
        question: QuestionAsked,
        *,
        on_answer: Callable[[str], None],
        on_cancel: Callable[[], None],
        position: Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        """Build the panel, with the answer line focused and the first row highlighted."""
        self.question = question
        self.on_answer = on_answer
        self.on_cancel = on_cancel
        self.position = position
        self.selected = 0
        self.note = ""
        self.chosen: list[str] = []
        self._typing = False
        #: Rows the choices were given by the last layout; ``None`` measures the
        #: widest window, so a measurement never depends on the frame before it.
        self._option_view: int | None = None
        self.answer = TextArea(
            prompt=f"{PROMPT} " if question.options else f"Answer {PROMPT} ",
            max_height=3,
            on_change=self._edited,
        )
        self._heading = RichText(self._question_lines, word_wrap=True)
        slots = [Slot(self._heading, size=_rows(self._heading))]
        if question.options:
            self._choices: Widget = _ChoicesView(self)
            slots.append(Slot(self._choices, size=_rows(self._choices)))
        self._send: Text | None = Text(self._send_line, muted=True) if self._needs_send_row else None
        if self._send is not None:
            slots.append(Slot(self._send, size=1))
        slots.append(Slot(self.answer, size=self.answer.preferred_height))
        self._keys = RichText(self._keys_rich, word_wrap=True)
        slots.append(Slot(self._keys, size=_rows(self._keys)))
        super().__init__(slots)

    # -- geometry -----------------------------------------------------------
    @property
    def _needs_send_row(self) -> bool:
        """Return whether the choices need a row to finish on.

        A single-choice question is finished by choosing; a multiple-choice one
        collects ticks, so it needs somewhere to say "that is all of them".
        """
        return self.question.allow_multiple and bool(self.question.options)

    def preferred_height(self, width: int) -> int:
        """Return how many rows this question needs, so the panel fits it."""
        return self.measure(Constraints(max_width=width)).height

    def measure(self, constraints: Constraints) -> Size:
        """Measure the panel as if the choices had the widest window.

        The rows the choices were given belong to the frame, not to what the
        panel asks for: measuring with them would let a panel that shrank keep
        asking for the smaller height and never grow back when the terminal does.
        """
        view, self._option_view = self._option_view, None
        try:
            return super().measure(constraints)
        finally:
            self._option_view = view

    def layout(self, rect: Rect) -> None:
        """Keep a row for the answer line and one for every block that has content.

        A short terminal cannot show everything the question asks for. The line
        that is being written keeps a row, and the choices, the keys and the send
        row keep one even when the tracks have to shrink, because a row that is
        not drawn cannot be selected. The leftover rows go to the answer line,
        and the choices are windowed to the rows they are given when painted.
        """
        self._option_view = None
        if self.preferred_height(rect.width) <= rect.height:
            super().layout(rect)
        else:
            # Priority-budget rows so the question heading and keys hint are never clipped
            # while the choices viewport still has rows to spare.
            Widget.layout(self, rect)
            width = max(1, rect.width)
            room = rect.height

            def take(wanted: int) -> int:
                nonlocal room
                used = min(max(0, wanted), room)
                room -= used
                return used

            answer_wanted = self.answer.preferred_height(width)
            heading_wanted = self._heading.measure(Constraints(max_width=width)).height
            keys_wanted = self._keys.measure(Constraints(max_width=width)).height
            choices_wanted = self._choices.measure(Constraints(max_width=width)).height if self.question.options else 0

            # Guarantee one row for the editor, one for heading, one for choices, and one for send when present.
            answer_h = take(min(1, answer_wanted))
            heading_h = take(min(1, heading_wanted))
            choices_h = take(min(1, choices_wanted)) if self.question.options else 0
            send_h = take(1) if self._send is not None else 0
            # Give the heading its full wrapped height (up to 1/3 of the panel) before expanding choices.
            heading_cap = min(heading_wanted, max(1, rect.height // 3))
            heading_h += take(heading_cap - heading_h)
            keys_h = take(min(1, keys_wanted))
            if self.question.options:
                choices_h += take(choices_wanted - choices_h)
            answer_h += take(answer_wanted - answer_h)
            keys_h += take(keys_wanted - keys_h)
            heading_h += take(heading_wanted - heading_h)
            if self.question.options and room > 0:
                choices_h += take(room)

            heights: dict[Widget, int] = {
                self._heading: heading_h,
                self.answer: answer_h,
                self._keys: keys_h,
            }
            if self.question.options:
                heights[self._choices] = choices_h
            if self._send is not None:
                heights[self._send] = send_h

            y = rect.y
            for slot in self.slots:
                height = heights.get(slot.widget, 0)
                slot.widget.layout(Rect(rect.x, y, rect.width, height))
                y += height
        if self.question.options:
            self._option_view = self._choices.rect.height

    # -- painting -----------------------------------------------------------
    def _question_lines(self) -> tuple[TextLine, ...]:
        """Return the heading: the question, which question this is, and any note.

        The note lives here rather than under the answer line because it has to
        be readable while that line holds what the reader typed.
        """
        theme = self.theme
        heading = self.question.question
        if self.position is not None:
            index, total = self.position()
            if total > 1:
                heading = f"({index} of {total}) {heading}"
        spans = [Span(heading, Style(foreground=theme.text, bold=True))]
        tail = self.note
        if tail:
            tone = theme.warning if self.note else theme.muted
            spans.append(Span(f"  {SEPARATOR} {tail}", Style(foreground=tone)))
        return (TextLine(tuple(spans)),)

    def _option_lines(self) -> tuple[TextLine, ...]:
        """Return the choice rows, windowed to the rows the panel gives them.

        The choices stay on screen while the reader writes in the answer line;
        only the marker and the band move to the line. A short terminal gives the
        choices fewer rows than the window would like, so ``_window`` keeps the
        highlighted row inside whatever it has and announces the rest.
        """
        theme = self.theme
        rows: list[TextLine] = []
        view = OPTION_ROWS if self._option_view is None else self._option_view
        start, stop = self._window(view)
        # An announcement is a row too: a panel with no room for it shows the
        # choices instead, and the window that needed one has already been made
        # smaller, so the marked row is never the one an announcement pushes out.
        announces = (1 if start > 0 else 0) + (1 if stop < len(self.question.options) else 0)
        show_announcements = stop - start + announces <= view
        if start > 0 and show_announcements:
            rows.append(TextLine((Span(f"  {ELLIPSIS} {start} above", Style(foreground=theme.muted)),)))
        for index in range(start, stop):
            highlighted = index == self.selected and not self._typing
            checked = self._checked(index)
            marker = f"{MARKER} " if highlighted else "  "
            # Three states read at a glance: the row the cursor is on is banded
            # strongest, a chosen one keeps a raised background of its own, and
            # the check itself carries the accent colour.
            if highlighted:
                style = Style(foreground=theme.text, background=theme.selection, bold=True)
            elif checked:
                style = Style(foreground=theme.text, background=theme.surface)
            else:
                style = Style(foreground=theme.text)
            # The box is three cells either way, so the option texts line up
            # whether or not a row is checked.
            box = Span(f"{DONE}  " if checked else "   ", Style(foreground=theme.accent, background=style.background))
            label = Span(f"{index + 1}. {self._one_line(self.question.options[index])}", style)
            rows.append(TextLine((Span(f" {marker}", style), box, label)))
        if stop < len(self.question.options) and show_announcements:
            rows.append(
                TextLine(
                    (Span(f"  {ELLIPSIS} {len(self.question.options) - stop} below", Style(foreground=theme.muted)),)
                )
            )
        return tuple(rows)

    @staticmethod
    def _one_line(label: str) -> str:
        """Return an option label as one row: an option is a row, not a block of text."""
        return label.replace("\r", " ").replace("\n", " ")

    def _send_line(self) -> str:
        """Return the row that finishes a multiple-choice answer.

        It stays in place while the reader writes, without the marker: the row is
        still one ``Down`` away, and a panel that grew and shrank as the focus
        moved would take the line out from under the cursor.
        """
        picked = len(self._picked())
        marker = f"{MARKER} " if (not self._typing and self._on_send_row) else "  "
        return f" {marker}{SEND} ({picked} chosen)" if picked else f" {marker}{SEND}"

    def _keys_rich(self) -> TextLine:
        """Return the styled keys line for word-wrapped rendering."""
        return TextLine((Span(self._keys_line(), Style(foreground=self.theme.muted)),))

    def _keys_line(self) -> str:
        """Return the keys this question answers to, adapting cleanly to narrow viewports."""
        width = self.rect.width or 80
        if not self.question.options:
            return f"Enter to send {SEPARATOR} Esc to cancel"
        if self._typing:
            sent = "ticks + yours" if self.question.allow_multiple else "yours"
            full = f"enter sends {sent} {SEPARATOR} shift-tab for choices {SEPARATOR} esc"
            return full if display_width(full) <= width else f"enter send {SEPARATOR} shift-tab choices {SEPARATOR} esc"
        if self.question.allow_multiple:
            if self._on_send_row:
                full = f"enter sends {SEPARATOR} up/down moves {SEPARATOR} esc"
                return full if display_width(full) <= width else f"enter send {SEPARATOR} ↑↓ {SEPARATOR} esc"
            full = f"up/down move {SEPARATOR} enter ticks {SEPARATOR} down to send {SEPARATOR} esc"
            return full if display_width(full) <= width else f"↑↓ move {SEPARATOR} enter tick {SEPARATOR} esc"
        full = f"up/down choose, enter sends {SEPARATOR} type or tab to edit {SEPARATOR} esc"
        return (
            full
            if display_width(full) <= width
            else f"↑↓ choose {SEPARATOR} enter {SEPARATOR} tab edit {SEPARATOR} esc"
        )

    def _sync_input(self) -> None:
        """Point the answer line's prompt at whichever block has the focus.

        While the reader writes, the line wears the selection marker and the
        choices do not; moving back hands the marker to the choices while the
        words stay in the line.
        """
        if self.question.options:
            self.answer.prompt = f"{MARKER} " if self._typing else f"{PROMPT} "

    def render(self, canvas: Canvas) -> None:
        """Fill the panel, then paint the question, the choices, and the answer line."""
        if self.rect.empty:
            return
        # A page over the conversation owes the screen a surface: without the
        # fill, whatever the previous frame left in these cells shows through.
        canvas.fill(
            self.rect.x,
            self.rect.y,
            self.rect.width,
            self.rect.height,
            Style(background=self.theme.surface_alt),
        )
        if self._typing and not self.answer.rect.empty:
            # The row the reader is writing in is the highlighted one.
            canvas.fill(
                self.answer.rect.x,
                self.answer.rect.y,
                self.answer.rect.width,
                self.answer.rect.height,
                Style(background=self.theme.selection),
            )
        elif not self._typing and self._on_send_row and self._send is not None and not self._send.rect.empty:
            canvas.fill(
                self._send.rect.x,
                self._send.rect.y,
                self._send.rect.width,
                self._send.rect.height,
                Style(background=self.theme.selection),
            )
        super().render(canvas)

    # -- reading the state --------------------------------------------------
    def _window(self, rows: int) -> tuple[int, int]:
        """Return the slice of options to draw, keeping the highlight inside it.

        ``rows`` is what the panel actually gave the choices, and the two
        ellipsis rows are paid for out of it, so the marked row can never be the
        one that is clipped. A panel with room for only one row shows the marked
        one rather than an announcement about the others.
        """
        total = len(self.question.options)
        if total == 0:
            return 0, 0
        rows = max(1, rows)
        if total <= rows:
            return 0, total
        row = min(max(self.selected, 0), total - 1)
        for body in range(min(rows, total), 0, -1):
            start = self._slide(row, body, total)
            markers = (1 if start > 0 else 0) + (1 if start + body < total else 0)
            if body + markers <= rows:
                return start, start + body
        start = min(max(0, row - rows // 2), total - rows)
        return start, start + rows

    @staticmethod
    def _slide(row: int, body: int, total: int) -> int:
        """Return a window start that keeps ``row`` inside ``body`` option rows."""
        start = min(max(0, row - (body - 1) // 2), total - body)
        if row < start:
            return row
        if row >= start + body:
            return row - body + 1
        return start

    @property
    def _on_send_row(self) -> bool:
        """Return whether the highlight is on the row that finishes the answer."""
        return self._needs_send_row and self.selected >= len(self.question.options)

    def _picked(self) -> list[str]:
        """Return the ticks the answer carries, in the order they were chosen."""
        return list(self.chosen)

    def _checked(self, index: int) -> bool:
        """Return whether an option reads as the answer.

        A ticked row follows its tick. A one-answer question has no ticks: its
        box follows the answer line — the row the marker is on while the choices
        have it and the line is empty, and nothing at all once the line holds
        words of the reader's own, because then the answer is not any of the rows.
        """
        option = self.question.options[index]
        if self.question.allow_multiple:
            return option in self.chosen
        written = self.answer.text.strip()
        if written:
            return written == option
        return not self._typing and index == self.selected

    # -- input --------------------------------------------------------------
    def interrupt(self) -> bool:
        """Decline the question on Ctrl-C, the same as Escape, closing its panel."""
        self.on_cancel()
        return True

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Take the list keys and leave the editor everything else."""
        if isinstance(event, MouseEvent) and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            if self.question.options and self._row_count() > 0 and self.rect.contains(event.x, event.y):
                self._leave_typing()
                self._move(-1 if event.action is MouseAction.SCROLL_UP else 1, host)
                return True
        key = event_key(event)
        if key == "escape":
            self.on_cancel()
            return True
        if self.question.options and key in ("up", "down"):
            if self._row_count() == 0:
                # No row was drawn to move to; the line keeps the marker it has.
                return True
            # The choices take the marker; the draft stays in the line. Down past
            # the last row lands on the send row. Consumed even at an end, so the
            # key can never fall through to the editor's history instead.
            self._leave_typing()
            self._move(-1 if key == "up" else 1, host)
            return True
        if self.question.options and key in ("tab", "backtab"):
            # Tab is the explicit way across, for a reader who does not want the
            # arrows to change the row they are on. Shift-Tab only goes back when
            # there is a drawn row to put the marker on.
            if key == "backtab" and self._row_count() == 0:
                return True
            self._set_typing(key == "tab")
            return True
        if key == "enter":
            # The marker says what Enter acts on: the words while the line is
            # being written, the highlighted row after the arrows handed it back.
            sent_or_handled = self._submit() if (self._typing or not self.question.options) else self._act(host)
            if not sent_or_handled:
                host.request_layout()  # The refusal on the heading may wrap.
            return True
        if self.question.options and not self._typing and self._edits(event):
            self._set_typing(True)
        return False

    def _edits(self, event: AnyEvent) -> bool:
        """Return whether an event edits the draft rather than navigating the panel.

        Only an editing key, text, a paste, or a click in the line takes the
        marker there. A shell shortcut or a key nothing handles leaves it where
        the reader put it, so a stray Ctrl-L cannot silently re-arm Enter.
        """
        if isinstance(event, MouseEvent):
            return (
                event.action is MouseAction.DOWN
                and not self.answer.rect.empty
                and self.answer.rect.contains(event.x, event.y)
            )
        if isinstance(event, (TextEvent, PasteEvent)):
            return True
        if isinstance(event, KeyEvent):
            if event.key in EDITING_KEYS:
                return True
            return event.alt and event.key.lower() in LEGACY_ALT_EDITS
        return False

    def _set_typing(self, typing: bool) -> None:
        """Give the marker to the answer line or back to the choices."""
        if self._typing == typing:
            return
        self._typing = typing
        self._sync_input()
        if self.app is not None:
            self.app.request_layout()

    def _leave_typing(self) -> None:
        """Give the marker back to the choices, if the reader was writing."""
        self._set_typing(False)

    def _move(self, step: int, host: Host) -> None:
        """Move the highlight, stopping at both ends."""
        rows = self._row_count()
        if rows == 0:
            return
        self.selected = min(max(0, self.selected + step), rows - 1)
        self.note = ""
        self._sync_input()
        # The marker moved, and the block can need a different number of rows as
        # announcements come and go, so this is a layout change, not just a repaint.
        host.request_layout()

    def _row_count(self) -> int:
        """Return how many rows the highlight can sit on.

        A row the panel did not draw is not a row the reader can move to: a
        terminal too short for the send row must not leave it armed behind
        ``Enter``. The choices are checked first, so a panel with no room for
        them at all leaves the arrows to do nothing.
        """
        if self.question.options and not self._choices.rect.height:
            return 0
        send = 1 if self._send is not None and self._send.rect.height else 0
        return len(self.question.options) + send

    def _row_is_drawn(self) -> bool:
        """Return whether the row the marker is on is one the panel actually drew."""
        if not self.question.options:
            return False
        if self._on_send_row:
            return self._send is not None and bool(self._send.rect.height)
        return bool(self._choices.rect.height)

    def _act(self, host: Host) -> bool:
        """Act on the highlighted row: choose it, tick it, or finish."""
        if not self._row_is_drawn():
            # The terminal shrank under the marker: do not submit a row nobody can see.
            return False
        if self._on_send_row:
            return self._submit()
        if not self.question.options:
            return False
        option = self.question.options[self.selected]
        if not self.question.allow_multiple:
            # The row has the marker, so Enter sends the row. The draft stays in
            # the line until a row is sent (and with it the panel closes); the
            # reader who wants their own words back types again before that.
            self.answer.set_text(option)
            self.note = ""
            self._sync_input()
            host.invalidate()
            return self._submit()
        if option in self.chosen:
            self.chosen.remove(option)
        else:
            self.chosen.append(option)
        self.note = ""
        self._sync_input()
        host.request_layout()
        return True

    def _edited(self) -> None:
        """Clear the heading's refusal once the reader changes the draft."""
        if self.note:
            self.note = ""
            if self.app is not None:
                self.app.request_layout()

    def _submit(self) -> bool:
        """Send the answer, refusing an empty one.

        A multiple-choice answer is its ticks and then whatever was typed beside
        them, comma separated; a one-answer one is the line itself.
        """
        parts = [*self.chosen, self.answer.text.strip()] if self.question.allow_multiple else [self.answer.text.strip()]
        # A word typed that is already ticked is the same answer, not a second one.
        answer = ", ".join(dict.fromkeys(part for part in parts if part))
        if not answer:
            self.note = (
                "type an answer, or choose one of the options" if self.question.options else "type an answer first"
            )
            return False
        self.on_answer(answer)
        return True
