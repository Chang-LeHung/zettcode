"""The page a plugin's Markdown document opens: rendered as Markdown, scrolled, closed with Escape.

A command that answers with a document rather than a line puts it here instead of into the conversation: it is a
thing to read on its own, not a message between two turns. Nothing of it joins the session or reaches the model.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ..core.events import KeyEvent, MouseAction, MouseEvent
from ..core.geometry import Rect
from ..core.widget import Widget
from ..glyphs import SEPARATOR
from ..render import Span, Style, TextLine, display_width, layout_rich_lines, truncate, wrap_columns, wrap_words
from .chrome import EMPTY_VALUE, RULE_GLYPH, DetailSection, _safe_text, draw_rule
from .markdown import Markdown

#: Rows a wheel notch moves the document.
WHEEL_ROWS = 3

#: What the footer says when the document is longer than the page.
SCROLL_HINT = f"\u2191 \u2193 scroll {SEPARATOR} esc back"

#: What it says when the whole document is already on screen: there is nothing to scroll.
SHORT_HINT = "esc back"


class DocumentPage(Widget):
    """A Markdown document from a command, drawn a screen at a time."""

    def __init__(
        self,
        markdown: str,
        *,
        title: str = "",
        on_cancel: Callable[[], None] | None = None,
        plain: bool = False,
        action_hint: str = "",
        scroll_hint: str = SCROLL_HINT,
    ) -> None:
        """Keep the document and start at its first line; optionally show it as literal text."""
        super().__init__()
        self.title = title.strip()
        self.on_cancel = on_cancel
        self.action_hint = action_hint
        self.scroll_hint = scroll_hint
        self.document = Markdown(markdown) if not plain else None
        self._plain = tuple(markdown.split("\n")) if plain else ()
        self._plain_cache: tuple[int, object, tuple[TextLine, ...]] | None = None
        self.offset = 0
        self._body_rows = 0

    @property
    def focusable(self) -> bool:
        """Take the keyboard when the page opens, so its keys work without a click."""
        return True

    def close(self) -> None:
        """Leave the page: through the owner's callback when it gave one, else by popping itself."""
        if self.on_cancel is not None:
            self.on_cancel()
        elif self.app is not None and self.app.screens.top.widget is self:
            self.app.pop_screen()
            self.app.request_layout()

    def capture_event(self, event, host) -> bool:
        """Close on Escape before anything else can take the key."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            self.close()
            return True
        return False

    def handle(self, event, host) -> bool:
        """Scroll the document, or close it."""
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._scroll(-WHEEL_ROWS)
            elif event.action is MouseAction.SCROLL_DOWN:
                self._scroll(WHEEL_ROWS)
            else:
                return False
            host.invalidate()
            return True
        key = self._key_of(event)
        if key is None:
            return False
        if key in ("up", "k"):
            self._scroll(-1)
        elif key in ("down", "j"):
            self._scroll(1)
        elif key == "page_up":
            self._scroll(-max(1, self._body_rows - 1))
        elif key == "page_down":
            self._scroll(max(1, self._body_rows - 1))
        elif key == "home":
            self.offset = 0
        elif key == "end":
            self._scroll(10**9)
        elif key in ("q", "escape"):
            self.close()
        else:
            return False
        host.invalidate()
        return True

    @staticmethod
    def _key_of(event: object) -> str | None:
        """Return the key an event names, whether it came as a key or as typed text."""
        if isinstance(event, KeyEvent):
            return None if event.alt or event.control else event.key
        text = getattr(event, "text", None)
        return text if isinstance(text, str) and len(text) == 1 else None

    def _scroll(self, rows: int) -> None:
        """Move the document, never past its first line or its last."""
        total = (
            self.document.line_count(self._width()) if self.document is not None else len(self._lines(self._width()))
        )
        furthest = max(0, total - self._body_rows)
        self.offset = min(max(0, self.offset + rows), furthest)

    def _width(self) -> int:
        """Return the columns the document is rendered in."""
        return max(1, self.rect.width - 4)

    def _lines(self, width: int) -> Sequence[TextLine]:
        if self.document is not None:
            self.document.theme = self.theme
            return self.document.lines(width)
        cached = self._plain_cache
        if cached is not None and cached[0] == width and cached[1] == self.theme:
            return cached[2]
        style = Style(foreground=self.theme.text)
        if width >= 24:
            result = tuple(TextLine((Span(row, style),)) for line in self._plain for row in wrap_words(line, width))
        else:
            result = layout_rich_lines([TextLine((Span(line, style),)) for line in self._plain], width)
        self._plain_cache = (width, self.theme, result)
        return result

    def render(self, canvas) -> None:
        """Fill the page, then draw the title, the document, and the footer."""
        if self.rect.empty:
            return
        theme = self.theme
        rect = self.rect
        bg = theme.surface_alt
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=bg))
        room = self._width()
        x = rect.x + 2
        compact = rect.height < 6
        title_y = rect.y if compact else rect.y + 1
        top = (rect.y + 1 if self.title else rect.y) if compact else (rect.y + 3 if self.title else rect.y + 1)
        footer_reserve = 1 if compact else 2
        self._body_rows = max(0, rect.bottom - footer_reserve - top)
        if self.document is not None:
            self.document.theme = theme
            total = self.document.line_count(room)
            lines: Sequence[TextLine] | None = None
        else:
            lines = self._lines(room)
            total = len(lines)
        self.offset = min(self.offset, max(0, total - self._body_rows))
        scrollable = total > self._body_rows > 0
        pos_tag = f"{self.offset + 1}\u2013{min(total, self.offset + self._body_rows)}/{total}" if scrollable else ""
        pos_w = display_width(pos_tag)

        if self.title:
            title_room = room
            title_w = display_width(self.title)
            if pos_tag and room >= pos_w + 10:
                beside = room - pos_w - 1
                if title_w > room or title_w <= beside:
                    title_room = max(1, beside)
                    canvas.draw_text(
                        x + room - pos_w,
                        title_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=bg),
                        max_width=pos_w,
                    )
                else:
                    pos_tag = ""  # A title that fits the row whole is never cut for the badge.
            canvas.draw_text(
                x,
                title_y,
                truncate(self.title, title_room),
                Style(foreground=theme.text, background=bg, bold=True),
                max_width=title_room,
            )
            if not compact and rect.height >= 7 and rect.y + 2 < rect.bottom - 2:
                draw_rule(canvas, theme, x, rect.y + 2, room, background=bg)

        if lines is None:
            assert self.document is not None
            visible = min(self._body_rows, max(0, total - self.offset))
            for row in range(visible):
                line = self.document.line_at(self.offset + row, room)
                canvas.draw_spans(x, top + row, line.spans, max_width=room)
        else:
            for row, line in enumerate(lines[self.offset : self.offset + self._body_rows]):
                canvas.draw_spans(x, top + row, line.spans, max_width=room)

        if not compact and rect.height >= 7 and rect.bottom - 2 >= top:
            draw_rule(canvas, theme, x, rect.bottom - 2, room, background=bg)

        hint = self.scroll_hint if total > self._body_rows else SHORT_HINT
        if self.action_hint:
            hint = f"{self.action_hint} {SEPARATOR} {hint}"
        hint_room = room
        if not self.title and pos_tag and room >= pos_w + 12:
            hint_room = room - pos_w - 2
            canvas.draw_text(
                x + room - pos_w,
                rect.bottom - 1,
                pos_tag,
                Style(foreground=theme.muted, background=bg),
                max_width=pos_w,
            )
        canvas.draw_text(
            x,
            rect.bottom - 1,
            truncate(hint, hint_room),
            Style(foreground=theme.muted, background=bg),
            max_width=hint_room,
        )


class DetailPage(DocumentPage):
    """Grouped key-value detail viewer shared by ``/hub``, ``/tree``, and plugins."""

    def __init__(
        self,
        sections: Sequence[DetailSection],
        *,
        title: str,
        note: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        super().__init__("", title=title, plain=True, on_cancel=on_cancel)
        self._heading = title
        self._sections = tuple(
            (heading, tuple((label, value) for label, value in pairs)) for heading, pairs in sections if pairs
        )
        self._note = note
        self._detail_cache: tuple[int, object, tuple[TextLine, ...]] | None = None

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.title = self._heading if rect.height >= 6 else ""

    def _lines(self, width: int) -> Sequence[TextLine]:
        theme = self.theme
        cached = self._detail_cache
        if cached is not None and cached[0] == width and cached[1] == theme:
            return cached[2]
        heading_style = Style(foreground=theme.accent_bright, bold=True)
        rule_style = Style(foreground=theme.border)
        label_style = Style(foreground=theme.muted)
        value_style = Style(foreground=theme.text)

        all_labels = [label for _, pairs in self._sections for label, _ in pairs]
        label_width = (max((display_width(label) for label in all_labels), default=0) + 2) if all_labels else 0
        stacked = width < label_width + 16 or (label_width > 16 and label_width > (width * 2) // 5)
        lines: list[TextLine] = []
        for heading, pairs in self._sections:
            if lines:
                lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, heading_style),)) for row in wrap_words(heading, width))
            lines.append(TextLine((Span(RULE_GLYPH * max(1, width), rule_style),)))
            for label, raw_value in pairs:
                value = _safe_text(raw_value) or EMPTY_VALUE
                if stacked:
                    lines.extend(TextLine((Span(row, label_style),)) for row in wrap_words(label, width))
                room = max(1, width if stacked else width - label_width)
                wrap_fn = wrap_words if room >= 24 else wrap_columns
                wrapped = [row for part in value.split("\n") for row in wrap_fn(part, room)]
                for idx, row in enumerate(wrapped):
                    label_cell = label if idx == 0 else ""
                    padded_label = label_cell + " " * max(0, label_width - display_width(label_cell))
                    prefix = () if stacked else (Span(padded_label, label_style),)
                    lines.append(TextLine((*prefix, Span(row, value_style))))
        if self._note:
            lines.append(TextLine(()))
            lines.extend(TextLine((Span(row, label_style),)) for row in wrap_words(self._note, width))
        result = tuple(lines)
        self._detail_cache = (width, theme, result)
        return result


__all__ = ["DetailPage", "DocumentPage", "SCROLL_HINT", "SHORT_HINT", "WHEEL_ROWS"]
