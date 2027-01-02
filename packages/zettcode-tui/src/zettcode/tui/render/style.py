"""Styled text primitives shared by every render target."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - annotations only, avoids an import cycle
    from .rich_text import Alignment


_STYLE_CACHE_LIMIT = 8192
_STYLE_CACHE: dict[tuple[str | None, str | None, bool, bool, bool, bool, bool, bool, str | None], Style] = {}


@dataclass(frozen=True, slots=True, eq=False, init=False)
class Style:
    """Terminal style independent from ANSI encoding.

    Attributes:
        foreground: Hex colour, or ``None`` to leave the terminal default.
        background: Hex colour, or ``None`` for no background.
        bold: Emit the bold attribute.
        italic: Emit the italic attribute.
        dim: Emit the faint attribute, used for de-emphasised structure.
        strike: Emit the crossed-out attribute, used for text a writer removed.
        reverse: Swap foreground and background; a text selection is painted
            this way so it works over any colour underneath.
        underline: Emit SGR 4 underline (used for hyperlinks, active tabs, and emphasis).
        link: Optional OSC 8 hyperlink target URL rendered by terminals that support it.
    """

    foreground: str | None = None
    background: str | None = None
    bold: bool = False
    italic: bool = False
    dim: bool = False
    strike: bool = False
    reverse: bool = False
    underline: bool = False
    link: str | None = None
    _hash_cache: int | None = field(default=None, init=False, repr=False, compare=False)
    _rust_id: int | None = field(default=None, init=False, repr=False, compare=False)

    def __new__(
        cls,
        foreground: str | None = None,
        background: str | None = None,
        bold: bool = False,
        italic: bool = False,
        dim: bool = False,
        strike: bool = False,
        reverse: bool = False,
        underline: bool = False,
        link: str | None = None,
    ) -> Style:
        """Return the shared instance for these style fields, bounded by ``_STYLE_CACHE_LIMIT``."""
        fields = (
            foreground,
            background,
            bool(bold),
            bool(italic),
            bool(dim),
            bool(strike),
            bool(reverse),
            bool(underline),
            link,
        )
        if cls is Style:
            cached = _STYLE_CACHE.get(fields)
            if cached is not None:
                return cached
            if len(_STYLE_CACHE) >= _STYLE_CACHE_LIMIT:
                _STYLE_CACHE.clear()
        style = object.__new__(cls)
        object.__setattr__(style, "foreground", fields[0])
        object.__setattr__(style, "background", fields[1])
        object.__setattr__(style, "bold", fields[2])
        object.__setattr__(style, "italic", fields[3])
        object.__setattr__(style, "dim", fields[4])
        object.__setattr__(style, "strike", fields[5])
        object.__setattr__(style, "reverse", fields[6])
        object.__setattr__(style, "underline", fields[7])
        object.__setattr__(style, "link", fields[8])
        object.__setattr__(style, "_hash_cache", hash(fields))
        object.__setattr__(style, "_rust_id", None)
        if cls is Style:
            _STYLE_CACHE[fields] = style
        return style

    def __init__(
        self,
        foreground: str | None = None,
        background: str | None = None,
        bold: bool = False,
        italic: bool = False,
        dim: bool = False,
        strike: bool = False,
        reverse: bool = False,
        underline: bool = False,
        link: str | None = None,
    ) -> None:
        """The fields are set in ``__new__``; the explicit signature serves ``dataclasses.replace`` and type checkers."""

    def __reduce__(
        self,
    ) -> tuple[type[Style], tuple[str | None, str | None, bool, bool, bool, bool, bool, bool, str | None]]:
        """Rebuild through the constructor, so copying or unpickling reuses the interned instance."""
        return (
            type(self),
            (
                self.foreground,
                self.background,
                self.bold,
                self.italic,
                self.dim,
                self.strike,
                self.reverse,
                self.underline,
                self.link,
            ),
        )

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, Style):
            return NotImplemented
        h1 = self._hash_cache
        h2 = other._hash_cache
        if h1 is not None and h2 is not None and h1 != h2:
            return False
        return (
            self.foreground == other.foreground
            and self.background == other.background
            and self.bold == other.bold
            and self.italic == other.italic
            and self.dim == other.dim
            and self.strike == other.strike
            and self.reverse == other.reverse
            and self.underline == other.underline
            and self.link == other.link
        )

    def __hash__(self) -> int:
        cached = self._hash_cache
        if cached is None:
            cached = hash(
                (
                    self.foreground,
                    self.background,
                    self.bold,
                    self.italic,
                    self.dim,
                    self.strike,
                    self.reverse,
                    self.underline,
                    self.link,
                )
            )
            object.__setattr__(self, "_hash_cache", cached)
        return cached


DEFAULT_STYLE = Style()


_measure: Callable[[str], int] | None = None


def _display_width() -> Callable[[str], int]:
    """Return ``text.display_width``, imported the first time it is needed and kept.

    ``text`` builds on the types in this module, so this module cannot import it when
    it loads; asking for the function inside every call was a statement the
    interpreter had to resolve each time, and a transcript measures a span tens of
    thousands of times.
    """
    global _measure
    if _measure is None:
        from .text import display_width

        _measure = display_width
    return _measure


@dataclass(frozen=True, slots=True)
class Span:
    """One styled text fragment.

    Attributes:
        text: Characters that share one style; no newlines.
        style: Style applied to every character in ``text``.
    """

    text: str
    style: Style = DEFAULT_STYLE
    _width: int | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def width(self) -> int:
        """Return the columns this fragment paints, including wide glyphs."""
        cached = self._width
        if cached is None:
            cached = _display_width()(self.text)
            object.__setattr__(self, "_width", cached)
        return cached


@dataclass(frozen=True, slots=True)
class TextLine:
    """One logical line with optional component-owned metadata.

    Attributes:
        spans: Styled fragments in paint order.
        metadata: Free-form slot for the component that produced the line; the
            canvas ignores it, hit-testing and callers may read it.
    """

    spans: tuple[Span, ...] = ()
    metadata: object | None = None
    _width: int | None = field(default=None, init=False, repr=False, compare=False)
    _text: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def text(self) -> str:
        """Return the concatenated text of every span."""
        cached = self._text
        if cached is None:
            cached = "".join(span.text for span in self.spans)
            object.__setattr__(self, "_text", cached)
        return cached

    @property
    def width(self) -> int:
        """Return the displayed column width of this line."""
        cached = self._width
        if cached is None:
            cached = sum(span.width for span in self.spans)
            object.__setattr__(self, "_width", cached)
        return cached

    def layout(self, width: int, *, wrap: bool = True, align: Alignment = "left") -> tuple[TextLine, ...]:
        """Lay out this line using the same rules as a RichText widget."""
        from .rich_text import layout_rich_lines

        return layout_rich_lines((self,), width, wrap=wrap, align=align)


@dataclass(frozen=True, slots=True, eq=False)
class Cell:
    """One terminal column; wide glyph tails use continuation=True.

    Attributes:
        character: Glyph drawn in this column, or ``""`` on a continuation cell.
        style: Style of the cell; a continuation cell repeats its leader's style.
        continuation: This cell is the second half of a wide glyph, so the
            renderer must skip it and the leader must be repainted together.
    """

    character: str = " "
    style: Style = DEFAULT_STYLE
    continuation: bool = False
    _inverted: Cell | None = field(default=None, init=False, repr=False, compare=False)

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, Cell):
            return NotImplemented
        return (
            self.character == other.character
            and self.continuation == other.continuation
            and (self.style is other.style or self.style == other.style)
        )

    def __hash__(self) -> int:
        return hash((self.character, self.style, self.continuation))


#: Shared immutable blank cell reused across every newly allocated Canvas row.
BLANK_CELL = Cell()
