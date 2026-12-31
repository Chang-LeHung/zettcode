"""Static display primitives: a label and a horizontal rule."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeAlias

from zettcode.tui import RULE

from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import Alignment, Canvas, Span, Style, TextLine, display_width
from .rich_text import RichText

Value: TypeAlias = str | Callable[[], str]


class Text(RichText):
    """A label that may compute its value at paint time and wrap to its width.

    Shape::

        bold heading                      <- bold=True
        muted caption that wraps across   <- muted=True, wrapped at rect.width
        rows
                            right aligned <- align="right"

    It uses the same styled-line layout as :class:`RichText`; the label never
    grows past the rectangle it was given, it just writes fewer rows.
    """

    #: The label resolves to text only, never to styled fragments.
    value: Value

    def __init__(
        self,
        value: Value = "",
        *,
        align: Alignment = "left",
        bold: bool = False,
        muted: bool = False,
    ) -> None:
        """Configure the label's content and its paint-time styling.

        Args:
            value: Static text, or a callback re-evaluated on every paint so the
                label can mirror live state without the owner calling invalidate.
            align: ``"left"``, ``"center"``, or ``"right"`` within the widget
                rectangle, as :func:`layout_rich_lines` implements them; a value
                the layout does not know raises rather than falling back, so a
                caller that misspells one hears about it. Wrapping is unaffected.
            bold: Draw every span bold.
            muted: Use the theme's muted colour instead of the body text colour.
        """
        super().__init__(value, align=align)
        self.value = value
        self.bold = bold
        self.muted = muted

    @property
    def content(self) -> str:
        """Resolve the current text, calling the value when it is a provider."""
        return self.value() if callable(self.value) else self.value

    def style_for(self) -> Style:
        """Return the style this label paints with."""
        theme = self.theme
        return Style(foreground=theme.muted if self.muted else theme.text, bold=self.bold)

    def _lines(self) -> tuple[TextLine, ...]:
        """Return the label as styled lines for the shared layout."""
        style = self.style_for()
        return tuple(TextLine((Span(source, style),)) for source in self.content.split("\n"))


class Rule(Widget):
    """A one-row horizontal separator.

    Shape::

        --------------------------------  <- character repeated rect.width times

    Drawn with U+2500 by default. It asks for a single cell and takes whatever
    width its slot gives it, so it is normally used as ``Slot(Rule(), size=1)``
    between two regions.
    """

    def __init__(self, character: str = RULE, *, hairline: bool = False) -> None:
        """Set the glyph the rule repeats across its width.

        Args:
            character: Repeated once per column; the default is a box-drawing dash.
            hairline: Draw in the theme's calm hairline colour instead of ``border``.
        """
        super().__init__()
        self.character = character
        self.hairline = hairline

    def measure(self, constraints: Constraints) -> Size:
        """Claim a single cell; the parent box supplies the real width."""
        return constraints.constrain(Size(1, 1))

    def render(self, canvas: Canvas) -> None:
        """Fill the assigned row with the rule character."""
        if self.rect.empty:
            return
        colour = self.theme.hairline if self.hairline else self.theme.border
        canvas.draw_text(
            self.rect.x,
            self.rect.y,
            self.character * self.rect.width,
            Style(foreground=colour),
            max_width=self.rect.width,
        )


class VRule(Widget):
    """A one-column vertical separator drawn with U+2502 by default."""

    def __init__(self, character: str = "\u2502") -> None:
        super().__init__()
        self.character = character
        self._single_col_cache: tuple[str, bool] = (character, len(character) == 1 and display_width(character) == 1)

    def measure(self, constraints: Constraints) -> Size:
        """Claim a single cell; the parent box supplies the full height."""
        return constraints.constrain(Size(1, 1))

    def render(self, canvas: Canvas) -> None:
        """Fill the assigned column with the rule character."""
        if self.rect.empty:
            return
        style = Style(foreground=self.theme.border)
        x = self.rect.x
        y0 = self.rect.y
        ch = self.character
        cached_ch, single_col = self._single_col_cache
        if cached_ch != ch:
            single_col = len(ch) == 1 and display_width(ch) == 1
            self._single_col_cache = (ch, single_col)
        if single_col:
            if not canvas.uses_rust and canvas._cells is not None and 0 <= x < canvas.width:
                from ..render.canvas import _shared_cell, _with_background

                cells = canvas._cells
                row_uniform = canvas._row_uniform
                clean_from = canvas._row_clean_from
                y1 = min(canvas.height, y0 + self.rect.height)
                y_start = max(0, y0)
                last_bg: str | None = None
                cell = _shared_cell(ch, style)
                x_next = x + 1
                width = canvas.width
                for y in range(y_start, y1):
                    row = cells[y]
                    if clean_from is None or x < clean_from[y]:
                        if row[x].continuation or (x_next < width and row[x_next].continuation):
                            canvas._clear_glyph_at(row, x)
                    existing_bg = row[x].style.background
                    if existing_bg != last_bg:
                        last_bg = existing_bg
                        cell = _shared_cell(ch, style if existing_bg is None else _with_background(style, existing_bg))
                    row[x] = cell
                    if row_uniform is not None:
                        row_uniform[y] = False
                    if clean_from is not None and x_next > clean_from[y]:
                        clean_from[y] = x_next
                return
            for offset in range(self.rect.height):
                canvas.set_cell(x, y0 + offset, ch, style)
            return
        for offset in range(self.rect.height):
            canvas.draw_text(x, y0 + offset, ch, style, max_width=1)
