"""A retained widget for small styled text blocks."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeAlias, cast

from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import Canvas, Span, Style, TextLine
from ..render.rich_text import Alignment, align_line, inset_line, layout_rich_lines
from ..render.text import display_width, truncate_spans, wrap_styled_words

RichContent: TypeAlias = str | Span | TextLine | Sequence[Span] | Sequence[TextLine]
RichValue: TypeAlias = RichContent | Callable[[], RichContent]


def _join_word_wrapped_rows(rows: Sequence[tuple[Span, ...]]) -> tuple[Span, ...]:
    """Re-join word-wrapped rows, restoring the word breaks the wrapper dropped."""
    joined: list[Span] = []
    for row in rows:
        if not row:
            continue
        if joined:
            joined.append(Span(" ", row[0].style))
        joined.extend(row)
    return tuple(joined)


def _layout_word_wrapped(lines: Sequence[TextLine], width: int, *, align: Alignment) -> tuple[TextLine, ...]:
    """Wrap styled lines at word boundaries while preserving hanging indent metadata and alignment."""
    if width <= 0:
        return ()
    laid_out: list[TextLine] = []
    for line in lines:
        indent = line.metadata if isinstance(line.metadata, int) and line.metadata > 0 else 0
        rows = wrap_styled_words(line.spans, width)
        if len(rows) > 1 and indent:
            remainder = _join_word_wrapped_rows(rows[1:])
            rows = [rows[0], *wrap_styled_words(remainder, max(1, width - min(indent, width - 1)))]
        for position, spans in enumerate(rows):
            row = TextLine(tuple(spans))
            if position and indent:
                row = inset_line(row, min(indent, width - 1))
            used = row.width
            if used > width:
                row = TextLine(truncate_spans(row.spans, width))
                used = row.width
            if align != "left" and used < width and row.spans:
                gap = (width - used) // 2 if align == "center" else width - used
                row = align_line(row, gap)
            laid_out.append(row)
    return tuple(laid_out)


class RichText(Widget):
    """Draw a small block of styled lines, with optional wrapping and alignment.

    A value may be a string, a Span, a TextLine, a sequence of spans or
    lines, or a callable evaluated at paint time. Long histories instead
    use a LineSource and the same ``layout_rich_lines`` function, without
    mounting a widget for each message.

    Args:
        value: Text or lines to show, optionally computed on each paint.
        wrap: Wrap within the given width; otherwise clip with an ellipsis.
        align: ``"left"``, ``"center"``, or ``"right"``.
        word_wrap: Break wrapped lines at word boundaries (falling back to
            column breaks for unbroken tokens) instead of hard column breaks.
    """

    def __init__(
        self,
        value: RichValue = "",
        *,
        wrap: bool = True,
        align: Alignment = "left",
        word_wrap: bool = False,
    ) -> None:
        super().__init__()
        if align not in ("left", "center", "right"):
            raise ValueError(f"Unknown alignment: {align!r}")
        self.value = value
        self.wrap = wrap
        self.align = align
        self.word_wrap = word_wrap

    def set_content(self, value: RichValue) -> None:
        """Replace the content and ask the parent to measure it again."""
        self.value = value
        self.request_layout()
        if self.app is not None:
            self.app.request_layout()

    def _lines(self) -> tuple[TextLine, ...]:
        """Resolve the current value into immutable styled lines."""
        value = self.value() if callable(self.value) else self.value
        if isinstance(value, str):
            style = Style(foreground=self.theme.text)
            return tuple(TextLine((Span(line, style),)) for line in value.split("\n"))
        if isinstance(value, Span):
            return (TextLine((value,)),)
        if isinstance(value, TextLine):
            return (value,)
        items: tuple[Span | TextLine, ...] = tuple(value)
        if not items:
            return ()
        if isinstance(items[0], TextLine):
            if not all(isinstance(item, TextLine) for item in items):
                raise TypeError("RichText content cannot mix TextLine and Span")
            return cast(tuple[TextLine, ...], items)
        if not all(isinstance(item, Span) for item in items):
            raise TypeError("RichText content must be Span or TextLine values")
        return (TextLine(cast(tuple[Span, ...], items)),)

    def _laid_out(self, lines: Sequence[TextLine], width: int) -> tuple[TextLine, ...]:
        if self.wrap and self.word_wrap:
            return _layout_word_wrapped(lines, width, align=self.align)
        return layout_rich_lines(lines, width, wrap=self.wrap, align=self.align)

    def measure(self, constraints: Constraints) -> Size:
        """Measure the text by visible columns and wrapped line count."""
        lines = self._lines()
        if not lines:
            return constraints.constrain(Size(0, 0))
        natural = max(display_width(line.text) for line in lines)
        width = min(natural, constraints.max_width) if constraints.max_width is not None else natural
        height = len(self._laid_out(lines, max(1, width)))
        return constraints.constrain(Size(width, height))

    def render(self, canvas: Canvas) -> None:
        """Paint only rows inside the assigned rectangle."""
        if self.rect.empty:
            return
        rows = self._laid_out(self._lines(), self.rect.width)
        for offset, row in enumerate(rows[: self.rect.height]):
            canvas.draw_spans(self.rect.x, self.rect.y + offset, row.spans, max_width=self.rect.width)
