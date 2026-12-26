"""Layout styled lines without requiring a mounted widget.

RichText widgets and virtualized LineSources use the same column-aware
wrapping and indentation. The resulting TextLines are plain render data;
scrolling and focus stay with the widget that presents them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, TypeAlias

from .style import Span, Style, TextLine
from .text import truncate_spans, wrap_spans

Alignment: TypeAlias = Literal["left", "center", "right"]


def inset_line(line: TextLine, columns: int) -> TextLine:
    """Shift a nonblank line right, retaining the style of its first run."""
    if columns <= 0 or not line.spans:
        return line
    first, *rest = line.spans
    return TextLine((Span(" " * columns + first.text, first.style), *rest), metadata=line.metadata)


def align_line(line: TextLine, columns: int) -> TextLine:
    """Shift a line right by ``columns`` of plain space, leaving its own styling where it is.

    This is not :func:`inset_line`, which gives the margin the style of the first run. That is
    what a wrapped continuation wants — the indent of a list item belongs to the item — and it
    is wrong for alignment: a run that carries a background would drag it across the whole
    margin, and a line meant to be a pill would be a stripe from the edge of the screen to the
    last word. The margin of an aligned line is empty.
    """
    if columns <= 0 or not line.spans:
        return line
    return TextLine((Span(" " * columns, Style()), *line.spans), metadata=line.metadata)


def layout_rich_lines(
    lines: Sequence[TextLine],
    width: int,
    *,
    wrap: bool = True,
    align: Alignment = "left",
) -> tuple[TextLine, ...]:
    """Wrap or truncate styled lines within a display-column budget.

    ``TextLine.metadata`` may contain an integer hanging indent. That indent
    is applied to continuation rows, so a list wraps beneath its own text.
    Alignment adds space only to rows narrower than the available width.
    """
    if width <= 0:
        return ()
    if align not in ("left", "center", "right"):
        raise ValueError(f"Unknown alignment: {align!r}")
    if not wrap and align == "left":
        # Truncation already keeps every row within ``width``; preserve non-indent dict metadata
        # (such as native image placements) whenever the line was not truncated past its width.
        return tuple(
            TextLine(
                truncate_spans(line.spans, width),
                metadata=line.metadata if (isinstance(line.metadata, dict) and line.width <= width) else None,
            )
            for line in lines
        )
    laid_out: list[TextLine] = []
    for line in lines:
        if align == "left" and line.width <= width:
            if not line.spans:
                laid_out.append(TextLine())
                continue
            if all(span.text for span in line.spans):
                laid_out.append(line if line.metadata is None else TextLine(line.spans))
                continue
        indent = line.metadata if isinstance(line.metadata, int) and line.metadata > 0 else 0
        if wrap:
            rows = wrap_spans(line.spans, width)
            if len(rows) > 1 and indent:
                remainder = tuple(span for row in rows[1:] for span in row)
                rows = [rows[0], *wrap_spans(remainder, max(1, width - min(indent, width - 1)))]
        else:
            rows = [truncate_spans(line.spans, width)]
        for position, spans in enumerate(rows):
            row = TextLine(tuple(spans))
            if wrap and position and indent:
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
