"""A structured live question in a bottom panel, over the transcript or Inbox."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.broker.choices import MAX_ANSWER_LENGTH, valid_answer_text
from zettcode.tui import (
    DONE,
    Anchor,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListView,
    MouseAction,
    MouseEvent,
    Overlay,
    OverlaySlot,
    PasteEvent,
    Rect,
    Span,
    Style,
    TextArea,
    TextEvent,
    TextLine,
    Widget,
    event_key,
)
from zettcode.tui.core.geometry import Constraints, Size
from zettcode.tui.render import display_width, layout_rich_lines, truncate, wrap_words

PROMPT_ROWS = 8
OPTION_ROWS = 5
HINT_ROWS = 2
COMPACT_HINT_WIDTH = 42
CHECK_OPTION = "Check an option with Space before sending."


class _QuestionText(Widget):
    """A literal, wrapped viewport with no extra chrome or Tab stop."""

    def __init__(self, prompt: str) -> None:
        super().__init__()
        self._text = prompt.split("\n")
        self._wrap_width = 0
        self._lines: tuple[TextLine, ...] = ()
        self._offset = 0

    def line_count(self, width: int) -> int:
        if width <= 0:
            return 0
        if width != self._wrap_width:
            self._wrap_width = width
            wrapped: list[TextLine] = []
            for raw in self._text:
                for row in wrap_words(raw, width):
                    wrapped.append(TextLine((Span(row),)))
            self._lines = tuple(wrapped)
        return len(self._lines)

    def scroll(self, rows: int) -> None:
        limit = max(0, self.line_count(self.rect.width) - self.rect.height)
        self._offset = min(limit, max(0, self._offset + rows))

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            self.scroll(-3 if event.action is MouseAction.SCROLL_UP else 3)
            return True
        return False

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        self.scroll(0)
        total = len(self._lines)
        visible = self.rect.height
        scroll_tag = (
            f"{self._offset + 1}\u2013{min(total, self._offset + visible)}/{total}" if total > visible > 0 else ""
        )
        tag_w = display_width(scroll_tag)
        for idx, line in enumerate(self._lines[self._offset : self._offset + visible]):
            y = self.rect.y + idx
            heading = self._offset == 0 and idx == 0
            style = Style(
                foreground=self.theme.accent_bright if heading else self.theme.text,
                background=self.theme.surface_alt,
                bold=heading,
            )
            row_room = self.rect.width
            if idx == 0 and scroll_tag and self.rect.width >= tag_w + 10:
                row_room = self.rect.width - tag_w - 2
                canvas.draw_text(
                    self.rect.x + self.rect.width - tag_w,
                    y,
                    scroll_tag,
                    Style(foreground=self.theme.muted, background=self.theme.surface_alt),
                    max_width=tag_w,
                )
            text = truncate(line.text, row_room) if row_room < self.rect.width else line.text
            canvas.draw_text(self.rect.x, y, text, style, max_width=row_room)


class LiveQuestionPage(Widget):
    """Keep choices and the literal editor on screen while the prompt scrolls."""

    def __init__(
        self,
        prompt: str,
        options: tuple[str, ...],
        *,
        on_option: Callable[[int], None],
        on_answer: Callable[[str], None] | None,
        on_cancel: Callable[[], None],
        on_multiple: Callable[[tuple[int, ...]], None] | None = None,
        foreground: bool = False,
    ) -> None:
        super().__init__()
        self.notice = ""
        self.expired = False
        self.foreground = foreground
        self._painted = False
        self._viewport: Size | None = None

        def select(row: ListItem) -> None:
            if self.expired or self.prompt.rect.empty or self.options.rect.empty or not self._painted:
                return
            if on_multiple is not None:
                if self.checked:
                    on_multiple(tuple(sorted(self.checked)))
                else:
                    self.notice = CHECK_OPTION
                    self._refresh()
            elif isinstance(row.value, int):
                on_option(row.value)

        self.labels = options
        self.checked: set[int] = set()
        self.on_multiple = on_multiple
        self.prompt = _QuestionText(prompt)
        self._prompt_plain = prompt
        self.options = ListView(self._rows(), on_select=select, on_highlight=lambda _: self._refresh(), band=True)
        self.answer = TextArea(prompt="Answer › ", max_height=3, expand_tabs=False, on_change=self._edited)
        self.on_answer = on_answer
        self.on_cancel = on_cancel
        self._preview_rect = Rect(0, 0, 0, 0)
        self._hint_rect = Rect(0, 0, 0, 0)

    def panel(self) -> Overlay:
        """Anchor to the bottom like native Ask User, leaving the parent view in place."""
        return Overlay([OverlaySlot(self, Anchor(horizontal="stretch", vertical="end"))])

    def _rows(self) -> list[ListItem]:
        if self.on_multiple is not None and self.labels:
            rows = [
                ListItem(i, f"{DONE if i in self.checked else ' '} {i + 1}. {label}")
                for i, label in enumerate(self.labels)
            ]
            rows.append(ListItem("send", "➤ send"))
            return rows
        return [ListItem(i, f"{i + 1}. {label}") for i, label in enumerate(self.labels)]

    @property
    def children(self) -> tuple[Widget, ...]:
        # Focus opens on a choice (or in the editor for a text-only question).
        options = (self.options,) if self.labels else ()
        answer = (self.answer,) if self.on_answer is not None else ()
        return (*options, *answer, self.prompt)

    def _hint_lines(self, width: int, prompt_rows: int, *, compact: bool = False) -> tuple[TextLine, ...]:
        style = Style(foreground=self.theme.warning if self.notice or self.expired else self.theme.muted)
        if self.expired:
            hint = "Choice no longer pending · Esc back"
        elif self.notice:
            hint = self.notice
            if width < COMPACT_HINT_WIDTH and self.notice == CHECK_OPTION:
                hint = "Space to check"
        elif compact or width < COMPACT_HINT_WIDTH:
            edit = self.on_answer is not None and bool(self.labels)
            pick = bool(self.labels) and not self.answer.focused
            # Keep whole key names on screen even when only one row fits.
            short_keys = ["Enter", "Esc"]
            if pick and self.on_multiple is not None:
                short_keys.append("Space")
            elif pick:
                short_keys.append("↑/↓")
            if edit:
                short_keys.append("Tab")
            hints = [" ".join(short_keys)]
            if 0 < prompt_rows < self.prompt.line_count(width):
                hints.append("PgUp/PgDn read")
            return tuple(TextLine((Span(line, style),)) for line in hints)
        else:
            cancel = "Esc decline batch" if self.foreground else "Esc back"
            if self.on_multiple is not None and not self.answer.focused:
                keys = "↑/↓ move · Space toggle · Enter send"
            elif self.labels and not self.answer.focused:
                keys = "↑/↓ choose · Enter send"
            else:
                keys = "Enter send"
            if self.labels and self.on_answer is not None:
                keys += " · Tab choices" if self.answer.focused else " · Tab custom answer"
            read = "PgUp/PgDn read · " if 0 < prompt_rows < self.prompt.line_count(width) else ""
            hint = f"{read}{keys} · {cancel}"
        return layout_rich_lines((TextLine((Span(hint, style),)),), width)[:HINT_ROWS]

    def _selected_preview_lines(self, width: int) -> tuple[str, ...]:
        """Return wrapped full text of the highlighted option when ListView truncated it and the prompt lacks it."""
        if self.expired or not self.labels or width < 8:
            return ()
        selected = self.options.selected
        if not 0 <= selected < len(self.labels):
            return ()
        item = self.options.current
        if item is None:
            return ()
        if display_width(item.label) + self.options.MARKER_WIDTH <= width:
            return ()
        label = self.labels[selected]
        if label in self._prompt_plain:
            return ()
        wrapped = wrap_words(label, max(1, width - 2))
        return tuple(wrapped[:3])

    def _caps(self, available: int | None) -> tuple[int, int]:
        """Scale prompt and option caps on tall terminals while keeping compact budgets on short screens."""
        if available is None or available <= 24:
            return PROMPT_ROWS, OPTION_ROWS
        return max(PROMPT_ROWS, (available * 2) // 5), max(OPTION_ROWS, available // 3)

    def _preferred_rows(self, width: int, *, available: int | None = None) -> tuple[int, int, int, int, int]:
        prompt_cap, option_cap = self._caps(available)
        prompt = min(prompt_cap, self.prompt.line_count(width))
        option_count = len(self.labels) + (1 if self.on_multiple is not None and self.labels else 0)
        options = min(option_cap, option_count) if not self.expired else 0
        preview = len(self._selected_preview_lines(width))
        answer = self.answer.preferred_height(width) if not self.expired and self.on_answer is not None else 0
        return prompt, options, preview, answer, len(self._hint_lines(width, prompt))

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width or 80
        available = constraints.max_height
        height = sum(self._preferred_rows(width, available=available))
        if available is not None:
            # On a short terminal shrink the panel, not the view behind it.
            keep = min(4, available // 6) if available <= 24 else max(4, min(10, available // 5))
            height = min(height, max(1, available - keep))
        return constraints.constrain(Size(width, height))

    def layout(self, rect: Rect) -> None:
        viewport = self.parent.rect.size if self.parent is not None else rect.size
        if viewport != self._viewport:
            self._painted = False
            self._viewport = viewport
        super().layout(rect)
        available_h = self.parent.rect.height if self.parent is not None and not self.parent.rect.empty else rect.height
        prompt, options, preview, answer, hint = self._preferred_rows(rect.width, available=available_h)
        # Reserve a row for each control and the prompt before allocating extra
        # rows. A long title, list, or draft must not push another control out.
        room = rect.height

        def take(wanted: int) -> int:
            nonlocal room
            rows = min(wanted, room)
            room -= rows
            return rows

        prompt_rows = take(min(1, prompt))
        option_rows = take(min(1, options))
        answer_rows = take(min(1, answer))
        hint_rows = take(min(1, hint))
        prompt_rows += take(min(4, prompt) - prompt_rows)
        answer_rows += take(answer - answer_rows)
        option_rows += take(options - option_rows)
        preview_rows = take(preview)
        prompt_rows += take(prompt - prompt_rows)
        hint = len(self._hint_lines(rect.width, prompt_rows))
        hint_rows += take(hint - hint_rows)
        y = rect.y
        self.prompt.layout(Rect(rect.x, y, rect.width, prompt_rows))
        y += prompt_rows
        self.options.layout(Rect(rect.x, y, rect.width, option_rows))
        y += option_rows
        self._preview_rect = Rect(rect.x, y, rect.width, preview_rows)
        y += preview_rows
        self.answer.layout(Rect(rect.x, y, rect.width, answer_rows))
        y += answer_rows
        self._hint_rect = Rect(rect.x, y, rect.width, hint_rows)

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=self.theme.surface_alt))
        self.prompt.render(canvas)
        if not self.expired:
            self.options.render(canvas)
            if not self._preview_rect.empty:
                preview_lines = self._selected_preview_lines(rect.width)
                lead_style = Style(foreground=self.theme.accent, background=self.theme.surface_alt)
                body_style = Style(foreground=self.theme.subtle, background=self.theme.surface_alt)
                for idx, preview_text in enumerate(preview_lines[: self._preview_rect.height]):
                    prefix = "  " if idx else "› "
                    canvas.draw_spans(
                        self._preview_rect.x,
                        self._preview_rect.y + idx,
                        (Span(prefix, lead_style), Span(preview_text, body_style)),
                        max_width=self._preview_rect.width,
                    )
            if not self.answer.rect.empty:
                self.answer.render(canvas)
        hints = self._hint_lines(rect.width, self.prompt.rect.height)
        if len(hints) > self._hint_rect.height:
            hints = self._hint_lines(rect.width, self.prompt.rect.height, compact=True)
        for i, line in enumerate(hints[: self._hint_rect.height]):
            canvas.draw_spans(rect.x, self._hint_rect.y + i, line.spans, max_width=rect.width)
        self._painted = True

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        key = event_key(event)
        if key in ("escape", "ctrl_c"):
            self.on_cancel()
            return True
        if key in ("page_up", "page_down"):
            if not self.prompt.rect.empty:
                page = max(1, self.prompt.rect.height - 1)
                self.prompt.scroll(-page if key == "page_up" else page)
            return True
        if self.expired:
            # The stale prompt is still readable, but none of its controls are live.
            return isinstance(event, (KeyEvent, TextEvent, PasteEvent))
        focused = host.focused_widget()
        has_options = not self.options.rect.empty
        has_answer = self.on_answer is not None and not self.answer.rect.empty
        if isinstance(event, KeyEvent) and key == "enter":
            # Own Enter before the shell's completion bindings. A burst of input
            # must not submit a step the reader hasn't seen.
            if self._painted and not event.repeat:
                if focused is self.options and has_options:
                    self.options.activate()
                elif focused is self.answer and has_answer:
                    self._submit_draft(host)
            return True
        if focused is self.options:
            space = key == "space" or (
                isinstance(event, TextEvent) and event.text == " " and not (event.control or event.alt or event.meta)
            )
            if self.on_multiple is not None and space and has_options:
                selected, top = self.options.selected, self.options.top
                if 0 <= selected < len(self.labels):
                    self.checked.symmetric_difference_update((selected,))
                    self.options.set_items(self._rows())
                    self.options.select(selected, notify=False)
                    self.options.top = top
                    self._edited()
                return True
        if key in ("tab", "backtab", "shift_tab"):
            if has_options and has_answer:
                host.focus(self.options if focused is self.answer else self.answer)
                host.request_layout()
            return True
        if has_answer and focused is not self.answer and isinstance(event, (PasteEvent, TextEvent)):
            host.focus(self.answer)
            return self.answer.handle(event, host)
        return False

    def _submit_draft(self, host: Host) -> None:
        if self.on_answer is None:
            return
        if valid_answer_text(self.answer.text):
            self.on_answer(self.answer.text)
        else:
            self.notice = f"Enter 1–{MAX_ANSWER_LENGTH} characters of nonblank text (no control codes)."
            host.request_layout()

    def _refresh(self) -> None:
        if self.app is not None:
            self.app.request_layout()

    def _edited(self) -> None:
        self.notice = ""
        self._refresh()

    def on_unmount(self) -> None:
        if self.foreground:
            self.on_cancel()

    def expire(self) -> None:
        self.expired = True
        if self.app is not None and self.app.focused_widget() in (self.options, self.answer):
            self.app.focus(self)
        self._refresh()
