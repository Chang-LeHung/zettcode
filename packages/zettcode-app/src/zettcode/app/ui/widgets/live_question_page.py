"""A live question with a scrollable prompt and controls on the same page."""

from __future__ import annotations

from collections.abc import Callable

from zettcode.tui import (
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListView,
    PasteEvent,
    Rect,
    Style,
    TextArea,
    TextEvent,
    Widget,
    key_id,
)

from .document_page import DocumentPage


class LiveQuestionPage(Widget):
    """Keep a question readable without using its answer keys to scroll it."""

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

        def select(row: ListItem) -> None:
            if self.expired or self.options.rect.empty or (self.foreground and not self._painted):
                return
            if on_multiple is not None:
                if self.checked:
                    on_multiple(tuple(sorted(self.checked)))
                else:
                    self.notice = "Check an option with Space before sending."
            elif isinstance(row.value, int):
                on_option(row.value)

        self.labels = options
        self.checked: set[int] = set()
        self.on_multiple = on_multiple
        self.prompt = DocumentPage(prompt, plain=True, on_cancel=on_cancel, scroll_hint="PgUp/PgDn read · Esc back")
        self.options = ListView(self._rows(), on_select=select, band=True)
        self.answer = TextArea(prompt="Answer › ", max_height=3, expand_tabs=False, on_change=self._edited)
        self.on_answer = on_answer
        self.on_cancel = on_cancel

    def _rows(self) -> list[ListItem]:
        if self.on_multiple is None:
            return [ListItem(i, label) for i, label in enumerate(self.labels)]
        return [ListItem(i, f"[{'x' if i in self.checked else ' '}] {label}") for i, label in enumerate(self.labels)]

    @property
    def children(self) -> tuple[Widget, ...]:
        # Put the controls first so focus opens on a choice (or in the editor).
        options = (self.options,) if self.options.items else ()
        answer = (self.answer,) if self.on_answer is not None else ()
        return (*options, *answer, self.prompt)

    def layout(self, rect: Rect) -> None:
        if rect != self.rect:
            self._painted = False
        super().layout(rect)
        has_options = bool(self.options.items) and not self.expired
        has_answer = self.on_answer is not None and not self.expired
        room = max(0, rect.height - 1)  # Keep the last line for the controls' hint.
        # Leave room for the prompt, but never let a long prompt crowd the actions off screen.
        answer_rows = 0
        if has_answer:
            answer_rows = min(self.answer.preferred_height(rect.width), max(1, room - 4 - has_options), room)
        option_rows = 0
        if has_options:
            option_rows = min(len(self.options.items), 5, max(1, room - 4 - answer_rows), room - answer_rows)
        prompt_rows = room - option_rows - answer_rows
        self.prompt.layout(Rect(rect.x, rect.y, rect.width, prompt_rows))
        self.options.layout(Rect(rect.x, rect.y + prompt_rows, rect.width, option_rows))
        self.answer.layout(Rect(rect.x, rect.y + prompt_rows + option_rows, rect.width, answer_rows))

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=self.theme.surface_alt))
        self.prompt.render(canvas)
        if not self.expired:
            self.options.render(canvas)
            if not self.answer.rect.empty:
                self.answer.render(canvas)
        if self.on_multiple is not None:
            keys = "↑/↓ move · Space toggle · Enter send"
            if self.on_answer is not None:
                keys += " · Tab custom answer"
            keys += " · Esc back"
        elif self.options.items and self.on_answer is not None:
            keys = "↑/↓ choose · type or paste · Tab switch · Enter send · Esc back"
        elif self.options.items:
            keys = "↑/↓ choose · Enter send · Esc back"
        else:
            keys = "Enter send · Esc back"
        if self.foreground:
            keys = keys.replace("Esc back", "Esc decline batch")
        hint = self.notice or keys
        canvas.draw_text(rect.x, rect.bottom - 1, hint, Style(foreground=self.theme.muted), max_width=rect.width)
        self._painted = True

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        key = event.key if isinstance(event, KeyEvent) else None
        if key == "escape" or (self.foreground and isinstance(event, KeyEvent) and key_id(event) == "ctrl_c"):
            self.on_cancel()
            return True
        if key in ("page_up", "page_down") and not self.prompt.rect.empty:
            return self.prompt.handle(event, host)
        if self.expired:
            return isinstance(event, (KeyEvent, PasteEvent, TextEvent))
        if self.foreground and isinstance(event, KeyEvent) and key == "enter":
            # Real terminals can deliver a burst without setting repeat. Do not submit before the page paints.
            if not self._painted:
                self.notice = "Review the question, then press Enter to send."
                host.invalidate()
                return True
            if event.repeat:
                return True
        focused = host.focused_widget()
        if self.on_multiple is not None and focused is self.options:
            space = key == "space" or (isinstance(event, TextEvent) and event.text == " ")
            if space and not (event.control or event.alt or event.meta):
                if not self.options.rect.empty and self.options.selected >= 0:
                    selected, top = self.options.selected, self.options.top
                    self.checked.symmetric_difference_update((selected,))
                    self.options.set_items(self._rows())
                    self.options.select(selected, notify=False)
                    self.options.top = top
                    self.notice = ""
                    host.invalidate()
                return True
        if self.on_answer is None or self.answer.rect.empty:
            return key == "enter" and self.options.rect.empty
        if key in ("tab", "backtab") and self.options.items:
            host.focus(self.options if focused is self.answer else self.answer)
            return True
        if key == "enter" and focused is self.answer:
            self.on_answer(self.answer.text)
            return True
        if focused is not self.answer and isinstance(event, (PasteEvent, TextEvent)):
            host.focus(self.answer)
            return self.answer.handle(event, host)
        return False

    def _edited(self) -> None:
        self.notice = ""

    def interrupt(self) -> bool:
        self.on_cancel()
        return True

    def on_unmount(self) -> None:
        if self.foreground:
            self.on_cancel()

    def expire(self) -> None:
        self.expired = True
        self.notice = "Choice no longer pending · Esc back"
