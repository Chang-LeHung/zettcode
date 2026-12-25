"""A responsive table widget with full-width column allocation and word-wrapped cells."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ..core.geometry import Constraints, Size
from ..core.theme import Theme
from ..core.widget import Widget
from ..glyphs import ELLIPSIS, RULE
from ..render import Canvas, Span, Style, TextLine
from ..render.text import display_width, wrap_styled_words
from .markdown import inline_markdown, plain_inline

ALIGNMENTS = ("left", "center", "right")
#: Default column gap when space is plentiful, tightened on narrower screens.
DEFAULT_GAP = 3
#: Minimum column width before dropping trailing columns on extreme widths.
MIN_COLUMN = 4
#: Tightest column width used before dropping a column altogether.
HARD_MIN_COLUMN = 2


@dataclass(frozen=True, slots=True)
class Column:
    """One table column and how its cells line up.

    Attributes:
        title: Header text; an empty title on every column hides the header row.
        align: One of ``ALIGNMENTS``; anything else is rejected.
        width: Pins the column to a fixed cell count. It is still raised to the
            minimum and shrunk when the width budget is tight; ``None`` lets the
            column size from its content and expand when space allows.
        min_width: Optional floor in display columns when shrinking under tight
            widths.
        weight: Relative share of extra space when ``Table(expand=True)``
            distributes unused horizontal width.
    """

    title: str = ""
    align: str = "left"
    width: int | None = None
    min_width: int | None = None
    weight: float = 1.0

    def __post_init__(self) -> None:
        """Reject alignments or weights the table renderer does not know."""
        if self.align not in ALIGNMENTS:
            raise ValueError(f"Unknown alignment: {self.align!r}")
        if self.weight <= 0:
            raise ValueError(f"Column weight must be positive: {self.weight!r}")


def _natural_widths(columns: Sequence[Column], rows: Sequence[Sequence[str]]) -> list[int]:
    """Measure each column's unwrapped display width from its header and cells."""
    widths: list[int] = []
    for index, column in enumerate(columns):
        widest = display_width(plain_inline(column.title)) if column.title else 0
        for row in rows:
            if index < len(row):
                widest = max(widest, display_width(plain_inline(row[index])))
        floor = max(HARD_MIN_COLUMN, column.min_width) if column.min_width is not None else MIN_COLUMN
        natural = max(floor, widest)
        if column.width is not None:
            natural = max(HARD_MIN_COLUMN, column.width)
        widths.append(natural)
    return widths


def _choose_gap(count: int, natural: Sequence[int], width: int) -> int:
    """Pick the widest column gap (3, 2, or 1) that keeps columns comfortable."""
    if count <= 1:
        return 0
    total = sum(natural)
    if total + DEFAULT_GAP * (count - 1) <= width:
        return DEFAULT_GAP
    if count * (MIN_COLUMN + 2) - 2 <= width and width >= 52:
        return 2
    return 1


def _allocate_widths(
    columns: Sequence[Column],
    rows: Sequence[Sequence[str]],
    width: int,
    *,
    expand: bool,
) -> tuple[list[int], int, int]:
    """Resolve ``(widths, gap, dropped_count)`` for ``columns`` inside ``width`` cells."""
    if not columns or width <= 0:
        return [], 0, len(columns)

    natural_all = _natural_widths(columns, rows)
    count = len(columns)
    # Keep every column while each can hold at least MIN_COLUMN cells with a 2-cell gap
    # (or 1-cell gap when all natural widths fit); only drop trailing columns when the
    # viewport is genuinely too narrow for readable columns.
    if count > 1 and sum(natural_all) + (count - 1) > width:
        while count > 1 and count * (MIN_COLUMN + 2) - 2 > width:
            count -= 1
    dropped = len(columns) - count

    # Reserve a dedicated overflow indicator column when columns were dropped so the
    # last surviving column keeps its header and cell values intact, and ensure each
    # kept column still has comfortable room alongside the indicator.
    overflow_reserve = 2 if dropped > 0 and width >= 4 else 0
    if dropped > 0:
        while count > 1 and count * (MIN_COLUMN + DEFAULT_GAP) + 1 > width:
            count -= 1
            dropped = len(columns) - count
    usable = max(1, width - overflow_reserve)

    kept_cols = columns[:count]
    widths = list(natural_all[:count])
    gap = _choose_gap(count, widths, usable)
    budget = max(count, usable - gap * max(0, count - 1))

    # Floors: respect explicit min_width when possible, relaxing gracefully on ultra-narrow screens.
    floors = [
        max(HARD_MIN_COLUMN, col.min_width if col.min_width is not None else min(MIN_COLUMN, widths[i]))
        for i, col in enumerate(kept_cols)
    ]
    if sum(floors) > budget:
        floors = [HARD_MIN_COLUMN] * count
        if sum(floors) > budget:
            floors = [1] * count

    # Shrink widest columns first (water-filling) while preserving short columns.
    while sum(widths) > budget:
        shrinkable = [i for i in range(count) if widths[i] > floors[i]]
        if not shrinkable:
            shrinkable = [i for i in range(count) if widths[i] > 1]
        if not shrinkable:
            break
        largest = max(shrinkable, key=lambda i: (widths[i] - floors[i], widths[i]))
        widths[largest] -= 1

    # Expand to fill available width when requested, distributing extra space cleanly
    # across flexible columns so wide terminals have no wasted trailing blank area.
    extra = budget - sum(widths)
    if expand and extra > 0:
        flex = [i for i, col in enumerate(kept_cols) if col.width is None]
        if flex:
            # Prefer expanding non-right-aligned (text/prose) columns when any exist so
            # compact right-aligned metric/status columns stay flush at the right edge.
            preferred = [i for i in flex if kept_cols[i].align != "right"]
            targets = preferred or flex
            weights = [kept_cols[i].weight * max(widths[i], 4) for i in targets]
            total_weight = sum(weights)
            if total_weight > 0:
                shares = [int(extra * w / total_weight) for w in weights]
                remainder = extra - sum(shares)
                order = sorted(
                    range(len(targets)),
                    key=lambda idx: ((extra * weights[idx] / total_weight) - shares[idx], widths[targets[idx]]),
                    reverse=True,
                )
                for idx in order[:remainder]:
                    shares[idx] += 1
                for idx, add in zip(targets, shares, strict=True):
                    widths[idx] += add

    return widths, gap, dropped


def _table_rule(widths: Sequence[int], gap: int, theme: Theme, *, overflow: bool) -> TextLine:
    """Return one per-column horizontal rule row."""
    segments = (" " * gap).join(RULE * width for width in widths)
    if overflow:
        segments = f"{segments} {RULE}" if segments else RULE
    return TextLine((Span(segments, Style(foreground=theme.subtle)),))


def _table_row(
    cells: Sequence[Sequence[tuple[Span, ...]]],
    widths: Sequence[int],
    alignments: Sequence[str],
    gap: int,
    theme: Theme,
    *,
    header: bool = False,
    overflow: bool = False,
) -> list[TextLine]:
    """Lay wrapped cells into one or more lines, padding each column by display width."""
    base = Style(foreground=theme.text, bold=header)
    height = max((len(cell) for cell in cells), default=1)
    lines: list[TextLine] = []
    for index in range(height):
        spans: list[Span] = []
        for column, width in enumerate(widths):
            if column and gap:
                spans.append(Span(" " * gap, base))
            part = cells[column][index] if index < len(cells[column]) else ()
            used = sum(display_width(span.text) for span in part)
            remaining = max(0, width - used)
            alignment = alignments[column]
            left = remaining if alignment == "right" else remaining // 2 if alignment == "center" else 0
            right = remaining - left
            if left:
                spans.append(Span(" " * left, base))
            spans.extend(part)
            if right and (column < len(widths) - 1 or overflow):
                spans.append(Span(" " * right, base))
        if overflow:
            marker = ELLIPSIS if index == 0 else " "
            spans.append(Span(f" {marker}", Style(foreground=theme.muted, bold=header)))
        lines.append(TextLine(tuple(spans)))
    return lines


class Table(Widget):
    """Lay rows out in columns that fill and adapt to the widget rectangle.

    Shape::

        Name           Files   State
        -------------  -----   -----          <- one rule per column, subtle
        parser            12   done           <- per-column alignment
        renderer           7    wip

    Cells wrap at word boundaries (falling back to display columns for unbroken
    tokens and CJK runs) instead of being silently clipped. Column gaps tighten
    smoothly on narrow screens before any column is dropped, and when ``expand``
    is true flexible columns distribute spare width so wide terminals show full
    values without wasted blank space.
    """

    def __init__(
        self,
        columns: Sequence[Column],
        rows: Sequence[Sequence[str]] = (),
        *,
        header: bool = True,
        expand: bool = True,
        row_rules: bool = True,
    ) -> None:
        """Store the columns and rows; a header hides itself when no title is set.

        Args:
            columns: Column definitions, left to right.
            rows: Cell text, padded to the column count.
            header: Draw the title row; ignored when every title is empty.
            expand: Distribute unused horizontal width across flexible columns.
            row_rules: Draw subtle horizontal rules after each body row.
        """
        super().__init__()
        self.columns = tuple(columns)
        self.rows = tuple(tuple(row) for row in rows)
        self.header = header and any(column.title for column in self.columns)
        self.expand = expand
        self.row_rules = row_rules

    @property
    def body_height(self) -> int:
        """Return how many body rows the table holds."""
        return len(self.rows)

    def column_widths(self, width: int) -> tuple[list[int], int, int]:
        """Return ``(widths, gap, dropped)`` resolved for ``width`` columns."""
        return _allocate_widths(self.columns, self.rows, width, expand=self.expand)

    def rendered_lines(self, width: int) -> list[TextLine]:
        """Render the table into wrapped :class:`TextLine` rows for ``width`` columns."""
        if not self.columns or width <= 0:
            return []
        theme = self.theme
        widths, gap, dropped = self.column_widths(width)
        count = len(widths)
        overflow = dropped > 0 and width >= 4
        kept = self.columns[:count]
        alignments = [col.align for col in kept]
        lines: list[TextLine] = []
        if self.header:
            header_cells = [
                wrap_styled_words(
                    inline_markdown(col.title, base=Style(foreground=theme.text, bold=True), theme=theme),
                    widths[index],
                )
                for index, col in enumerate(kept)
            ]
            lines.extend(_table_row(header_cells, widths, alignments, gap, theme, header=True, overflow=overflow))
            lines.append(_table_rule(widths, gap, theme, overflow=overflow))
        for row in self.rows:
            cells = [
                wrap_styled_words(
                    inline_markdown(row[index] if index < len(row) else "", theme=theme),
                    widths[index],
                )
                for index in range(count)
            ]
            lines.extend(_table_row(cells, widths, alignments, gap, theme, overflow=overflow))
            if self.row_rules:
                lines.append(_table_rule(widths, gap, theme, overflow=overflow))
        return lines

    def measure(self, constraints: Constraints) -> Size:
        """Measure natural width from headers and cells, and wrapped height at the offered width."""
        if not self.columns:
            return constraints.constrain(Size(0, 0))
        natural = _natural_widths(self.columns, self.rows)
        natural_width = sum(natural) + DEFAULT_GAP * max(0, len(self.columns) - 1)
        width = min(natural_width, constraints.max_width) if constraints.max_width is not None else natural_width
        height = len(self.rendered_lines(max(1, width)))
        return constraints.constrain(Size(width, height))

    def render(self, canvas: Canvas) -> None:
        """Paint the table rows into the assigned rectangle."""
        if not self.columns or self.rect.empty:
            return
        lines = self.rendered_lines(self.rect.width)
        for index, line in enumerate(lines[: self.rect.height]):
            canvas.draw_spans(self.rect.x, self.rect.y + index, line.spans, max_width=self.rect.width)
