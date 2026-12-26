"""One-line status bar with left and right segments."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TypeAlias

from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import DEFAULT_STYLE, Canvas, Span, Style, TextLine, truncate_spans

Text: TypeAlias = str | TextLine | Callable[[], str | TextLine]


#: Columns kept empty between the two segments. Without it a long left segment runs into the right one and the
#: row reads as a single run of words; the gap is what says which part belongs to which side.
GAP = 2


class StatusBar(Widget):
    """Render a left-aligned and a right-aligned segment on one row.

    Shape::

        zettcode              openai/gpt-5 <- right segment, flush to the edge
        ^^^^^^^^^^^^^^^^^^^^^^                ^^^^^^^^^^^^^
        left segment                          never truncated

    The right segment wins when space runs out: it keeps its width and the left
    one is cut instead. A right segment wider than the whole row is drawn alone.
    Either segment may be a callable, read once per paint.

    At least :data:`GAP` columns are left empty between the two. A left segment
    with no room for even one character next to that gap is dropped rather than
    drawn as a stray ellipsis against the right segment, so a narrow row says
    what the row is about and nothing half-written.

    A segment can be a styled :class:`~zettcode.tui.render.TextLine`; its spans
    keep their own colours and attributes. A span that sets no style of its own
    is painted with the bar's muted style, so a plain ``str``, an unstyled line,
    and the golden default all look the same.
    """

    def __init__(
        self,
        left: Text = "",
        right: Text = "",
        *,
        fit_left: Callable[[int], str | TextLine] | None = None,
        gap_fill: Callable[[int, int, int], str | TextLine] | None = None,
        surface: bool = False,
    ) -> None:
        """Store both segments; either may be a callback evaluated at paint time.

        Args:
            left: Drawn at the left edge, truncated when the right segment wins.
            right: Drawn flush to the right edge; it is never truncated, so it
                keeps the width it asks for even at the left segment's expense.
            fit_left: If supplied, render the left segment with its actual column budget after reserving the right.
            gap_fill: Optional callback ``(start_col, gap_width, total_width)`` that paints the space between
                the left and right segments (e.g. a full-width header light sweep).
            surface: Fill the whole row with the theme's raised surface, so the bar reads as a component of its
                own rather than as plain text on the page.
        """
        super().__init__()
        self.left = left
        self.right = right
        self.fit_left = fit_left
        self.gap_fill = gap_fill
        self.surface = surface

    def measure(self, constraints: Constraints) -> Size:
        """Ask for one row and the combined width of both segments."""
        wanted = self._line(self.left).width + self._line(self.right).width
        return constraints.constrain(Size(wanted, 1))

    def render(self, canvas: Canvas) -> None:
        """Draw both segments, letting the right one win when space runs out."""
        if self.rect.empty:
            return
        width = min(self.rect.width, canvas.width - self.rect.x)
        if width <= 0:
            return
        if self.surface:
            canvas.fill(self.rect.x, self.rect.y, width, 1, Style(background=self.theme.surface))
        right = self._line(self.right)
        right_width = right.width
        if right_width >= width:
            canvas.draw_spans(
                self.rect.x,
                self.rect.y,
                truncate_spans(right.spans, width),
                max_width=width,
            )
            return
        room = width - right_width
        if room <= GAP:
            # Less than one column beside the gap: the right segment is the whole row.
            if self.gap_fill is not None and room > 0:
                gap = self._line(self.gap_fill(0, room, width))
                if gap.spans:
                    canvas.draw_spans(self.rect.x, self.rect.y, truncate_spans(gap.spans, room), max_width=room)
            canvas.draw_spans(
                self.rect.x + width - right_width,
                self.rect.y,
                right.spans,
                max_width=right_width,
            )
            return
        room -= GAP
        left = self._line(self.left if self.fit_left is None else self.fit_left(room))
        left_spans = truncate_spans(left.spans, room)
        left_width = canvas.draw_spans(self.rect.x, self.rect.y, left_spans, max_width=room)
        if self.gap_fill is not None:
            gap_width = width - right_width - left_width
            if gap_width > 0:
                gap = self._line(self.gap_fill(left_width, gap_width, width))
                if gap.spans:
                    canvas.draw_spans(
                        self.rect.x + left_width,
                        self.rect.y,
                        truncate_spans(gap.spans, gap_width),
                        max_width=gap_width,
                    )
        canvas.draw_spans(
            self.rect.x + width - right_width,
            self.rect.y,
            right.spans,
            max_width=right_width,
        )

    def _line(self, text: Text) -> TextLine:
        """Resolve a segment to a styled line, applying the bar style to bare spans."""
        value = text() if callable(text) else text
        fallback = Style(foreground=self.theme.muted, background=self.theme.surface if self.surface else None)
        if isinstance(value, TextLine):
            return TextLine(tuple(self._tint(span, fallback) for span in value.spans), metadata=value.metadata)
        return TextLine((Span(value, fallback),))

    @staticmethod
    def _tint(span: Span, fallback: Style) -> Span:
        """Give an unstyled span the bar's style, and inherit surface background on styled spans."""
        if span.style == DEFAULT_STYLE:
            return Span(span.text, fallback)
        if fallback.background is not None and span.style.background is None:
            return Span(span.text, replace(span.style, background=fallback.background))
        return span
