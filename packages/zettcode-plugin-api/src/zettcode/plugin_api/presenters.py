"""What a plugin implements to draw a row: the base class, and how a drawn block is cached.

A presenter turns one kind of row into lines. The built-in ones live in `zettcode.presenters`; a plugin registers its
own through `ctx.tui.register_presenter`, and the row it draws is the same kind of object, so this — the base class and
the rule for when a row is drawn again — is part of the plugin contract, not part of the terminal. A presenter takes
part in the registry's chain through its own `handle(entry, next)`: it returns itself to claim the row, or calls
`next(entry)` to leave it to the presenters after it.

The registry (`Presenters`) is here and not with the built-in rows because `Presenter.block` takes it as its `owner`:
the base class names the registry in its own signature, so moving the registry out would make the base class import its
implementation for a type.

The line sources here are how a block is cached and fitted: the entry keeps the last block it was drawn as, its key
made of the width, the palette, the registry, the icon set and what the row looks like, so a frame that changes
nothing redraws nothing, and the margin wrappers reserve the transcript's left indent and right breathing room.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from typing import Any, ClassVar, Generic, TypeVar

from zettcode._compat import StrEnum
from zettcode.tui import LineSource, Span, StaticLines, Style, TextLine, Theme, current_icons
from zettcode.tui.render import image_capability_epoch, inset_line, layout_rich_lines, wrap_words

from .entries import Entry, ToolEntry


class ToolDisplayMode(StrEnum):
    """How tool call bodies are drawn in the transcript.

    Attributes:
        DETAILED: Show each tool call with its bounded preview body (the default).
        COMPACT: Collapse tool call bodies to a single heading line unless individually expanded
            or carrying a failure summary.
    """

    DETAILED = "detailed"
    COMPACT = "compact"


_TOOL_DISPLAY: ContextVar[ToolDisplayMode] = ContextVar("zettcode_tool_display", default=ToolDisplayMode.DETAILED)


def current_tool_display() -> ToolDisplayMode:
    """Return the active tool display mode for the presenter call in progress."""
    return _TOOL_DISPLAY.get()


@dataclass(frozen=True)
class ToolRenderingAlias:
    """An explicit tool rendering family and title prefix, never a change to its runtime identity."""

    name: str
    title_prefix: str = ""


#: Columns a row's content is inset by, past the gutter marker.
CONTENT_INDENT = 2

#: Columns kept clear at the right edge of every transcript row, matching the left indent so
#: text, rules, tables and surfaces never touch or clip against the frame's edge.
CONTENT_RIGHT_MARGIN = CONTENT_INDENT


def right_margin(width: int, *, left: int = 0) -> int:
    """Return the columns kept clear at the right edge of a row ``width`` columns wide.

    Args:
        width: Columns available to the row, which is the transcript viewport's width.
        left: Columns already taken on the left, such as the indent of a non-gutter row. The
            reserve shrinks on a narrow row so at least one column of content always remains.
    """
    return min(CONTENT_RIGHT_MARGIN, max(0, width - max(0, left) - 1))


def content_width(width: int, *, left: int = 0) -> int:
    """Return the columns left for a row's content after both transcript margins.

    Args:
        width: Columns available to the row.
        left: Columns already taken on the left; zero for a gutter row, which draws its
            own marker in the first column. The result is never below one column.
    """
    margin = max(0, left)
    return max(1, width - margin - right_margin(width, left=margin))


#: The entry a presenter accepts; each subclass pins it to one entry type.
E = TypeVar("E", bound=Entry)

#: The rest of the chain: asks the presenters after this one who draws the entry.
NextPresenter = Callable[[Entry], "Presenter[Any]"]


#: The entry fields that are not part of how a row looks: its identity, and the
#: slots the cache itself lives in.
_NOT_LOOK = frozenset({"id", "block", "block_key"})


_LOOK_FIELDS: dict[type, tuple[str, ...]] = {}


def _look_fields(entry_type: type) -> tuple[str, ...]:
    """Return the names of the fields a row of this type may look different for.

    Worked out once per entry class and kept, because it is asked for every entry
    every time the transcript view measures it.
    """
    names = _LOOK_FIELDS.get(entry_type)
    if names is None:
        names = tuple(field.name for field in dataclass_fields(entry_type) if field.name not in _NOT_LOOK)
        _LOOK_FIELDS[entry_type] = names
    return names


class Presenter(Generic[E], ABC):
    """Turns one kind of entry into rows.

    The type parameter is the entry the presenter handles: :meth:`handle` claims it, then :meth:`lines` draws it.

    Attributes:
        gutter: Whether the rows open with a marker the presenter draws in the
            gutter's own column — the user's arrow, the wait row's sparkle, a
            tool's outcome. Every other row is inset past the gutter, so every
            leading glyph sits in one column and every line of content in the next.
        priority: How strongly this presenter claims the rows it draws, when more than one could draw
            them. The higher number wins, and an equal number goes to whichever was registered later,
            so the built-in presenters - priority 0, registered first - are what a transcript uses
            until a plugin registers its own. A plugin that wants to replace only some families of a
            kind, or to beat another plugin, raises this.
    """

    gutter: ClassVar[bool] = False
    #: Whether the rows span the full viewport width without reserving the transcript's right margin
    #: (used by full-width surface bars such as user prompts and relayed messages so they align flush
    #: with the composer edge-to-edge).
    full_width: ClassVar[bool] = False
    priority: ClassVar[int] = 0
    #: Whether :meth:`handle` decides purely from ``(type(entry), entry.kind, entry.presentation_tool)``.
    #: When every presenter in a registry sets this to ``True``, :meth:`Presenters.for_entry` caches
    #: resolved presenters in O(1) instead of walking the full chain on every entry.
    pure_dispatch: ClassVar[bool] = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Reset ``pure_dispatch`` on subclasses that override ``handle`` without opting back in."""
        super().__init_subclass__(**kwargs)
        if "handle" in cls.__dict__ and "pure_dispatch" not in cls.__dict__:
            cls.pure_dispatch = False

    def tool_rendering_alias(self, name: str) -> ToolRenderingAlias | None:
        """Opt a tool into another rendering family; unrecognized names must return ``None``.

        The alias applies only to rendering. Events and transcript entries retain the actual tool name.
        """
        return None

    @abstractmethod
    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Return the presenter that draws ``entry``, handing it to ``next`` when this one does not claim it.

        This is the chain's one decision: every presenter is asked in turn, and each answers for itself. A
        presenter returns ``self`` to claim the entry, or calls ``next(entry)`` to pass it on. The registry orders
        the chain and starts it, but never matches an entry itself.
        """

    @abstractmethod
    def lines(self, entry: E, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Return the rows this entry paints at the available width.

        For foldable entries, a stationary click on any nonblank row toggles
        the fold; a drag remains a text selection.
        """

    def look(self, entry: E, frame: int) -> object:
        """Return what the entry's rows depend on, so unchanged ones are not drawn again.

        The default is every field of the entry. That is the safe direction to be
        wrong in: a field nobody told the cache about changes the key and costs one
        more render, where a hand-written list that forgot it would keep showing
        the row as it was. A presenter narrows it only to leave out something that
        changes without changing the rows, and adds to it only what is not a field.
        """
        return tuple(getattr(entry, name) for name in _look_fields(type(entry)))

    def block(self, entry: E, width: int, theme: Theme, frame: int, owner: Presenters) -> LineSource:
        """Return the entry's cached rows, rendering them again only when the look changed.

        The rows are laid out inside the transcript's margins: a non-gutter row keeps
        :data:`CONTENT_INDENT` free on the left, and every row keeps the right-hand
        breathing margin clear so nothing runs into the frame's edge. Both shrink on a
        narrow row so at least one column of content remains.

        Args:
            entry: The entry to present; its cache slots hold the last result.
            width: Columns available.
            theme: Palette the rows are drawn in.
            frame: Animation step, which only a presenter that animates reads.
            owner: The registry this call came through, part of the key so a
                transcript given other presenters never reuses these rows.
        """
        key: tuple[object, ...] = (
            width,
            theme,
            owner,
            current_icons(),
            image_capability_epoch(),
            self.look(entry, frame),
        )
        if entry.block is None or entry.block_key != key:
            left = 0 if self.gutter else min(CONTENT_INDENT, max(0, width - 1))
            room = max(1, width - left) if self.full_width else content_width(width, left=left)
            rendered = StaticLines(self.lines(entry, room, theme, frame))
            entry.block = rendered if self.gutter else Indented(rendered)
            entry.block_key = key
        return entry.block

    @staticmethod
    def text_lines(text: str, width: int, style: Style, *, indent: int = 0, words: bool = False) -> list[TextLine]:
        """Wrap text with the same layout used by RichText and Markdown.

        Args:
            text: What to wrap; each newline starts a new row.
            width: Columns available.
            style: The ink the text is drawn in.
            indent: Columns left empty at the start of every row.
            words: Break between words and not mid-word. For a sentence a reader is meant to read, such as an
                error naming a command to try; left off, a row breaks at the column, as code and output must.
        """
        margin = min(indent, max(0, width - 1))
        room = max(1, width - margin)
        if words:
            rows = [piece for line in text.split("\n") for piece in wrap_words(line, room)]
            # A character wider than the whole row (a wide glyph in a column or two) cannot be placed in it;
            # the layout that wraps by column cuts such a row to the budget, and so does this.
            fitted = layout_rich_lines(tuple(TextLine((Span(row, style),)) for row in rows), room, wrap=False)
            return [inset_line(row, margin) for row in fitted]
        source = tuple(TextLine((Span(line, style),)) for line in text.split("\n"))
        return [inset_line(row, margin) for row in layout_rich_lines(source, room)]


class LeadingGap(LineSource):
    """LineSource that renders one blank row before a nested source.

    Streamed answers are served by ``Markdown`` so their parsing stays
    incremental, which means the separating blank line cannot come from the
    generic presenter.
    """

    def __init__(self, source: LineSource) -> None:
        """Wrap the nested line source.

        Args:
            source: Line source whose rows shift down by one; it is a
                ``LineSource`` itself, so the wrapper stays composable.
        """
        self.source = source

    def count(self, width: int) -> int:
        """Return the nested line count plus the leading blank row."""
        return self.source.count(width) + 1

    def line(self, index: int, width: int) -> TextLine:
        """Shift the index past the blank row and delegate to the nested source."""
        if index == 0:
            return TextLine()
        return self.source.line(index - 1, width)


class Indented(LineSource):
    """LineSource that shifts every row right by a fixed margin.

    The margin is drawn with the row's own leading style, so a line that carries
    a background keeps it across the gutter. The nested source wraps at the
    remaining width, which keeps long lines inside the window instead of
    wrapping past its right edge.
    """

    def __init__(self, source: LineSource, columns: int = CONTENT_INDENT) -> None:
        """Wrap ``source`` with ``columns`` cells of leading space.

        Args:
            source: Line source to shift right.
            columns: Margin in cells; the nested source wraps that much narrower.
        """
        self.source = source
        self.columns = max(0, columns)
        self._cache_width: int = -1
        self._cache: dict[int, tuple[TextLine, TextLine]] = {}

    def count(self, width: int) -> int:
        """Return the nested row count, which the margin does not change."""
        return self.source.count(max(1, width - self._margin(width)))

    def line(self, index: int, width: int) -> TextLine:
        """Draw the margin, then the nested row at the reduced width."""
        margin = self._margin(width)
        row = self.source.line(index, max(1, width - margin))
        if margin <= 0 or not row.spans:
            return row
        if width != self._cache_width:
            self._cache.clear()
            self._cache_width = width
        cached = self._cache.get(index)
        if cached is not None and cached[0] is row:
            return cached[1]
        indented = inset_line(row, margin)
        if len(self._cache) >= 512:
            self._cache.clear()
        self._cache[index] = (row, indented)
        return indented

    def _margin(self, width: int) -> int:
        """Keep at least one column available for content on narrow screens."""
        return min(self.columns, max(0, width - 1))


class ReservedRight(LineSource):
    """LineSource that keeps the transcript's breathing margin clear at the right edge.

    The nested source is laid out that many columns narrower, so its rows wrap or
    truncate inside the inner width instead of running into the frame's right edge;
    nothing is painted in the reserved columns. On a narrow screen the reserve shrinks
    until at least one column of content remains, mirroring :class:`Indented`.
    """

    def __init__(self, source: LineSource, columns: int = CONTENT_RIGHT_MARGIN) -> None:
        """Wrap ``source`` so its rightmost ``columns`` cells stay empty.

        Args:
            source: Line source laid out narrower.
            columns: Margin in cells; the nested source wraps that much narrower.
        """
        self.source = source
        self.columns = max(0, columns)

    def count(self, width: int) -> int:
        """Return the nested row count at the reduced width."""
        return self.source.count(self._inner(width))

    def line(self, index: int, width: int) -> TextLine:
        """Return the nested row, laid out at the reduced width."""
        return self.source.line(index, self._inner(width))

    def _inner(self, width: int) -> int:
        """Keep at least one column of content on narrow screens."""
        return max(1, width - min(self.columns, max(0, width - 1)))


class Presenters:
    """The chain of presenters one transcript asks, strongest claim first, with a fallback last.

    Every presenter in the chain is asked through :meth:`Presenter.handle`: it decides whether it draws the entry
    and hands it to the next presenter when it does not. The chain is ordered by :attr:`Presenter.priority` and then
    by registration order, later first. The registry only starts the chain; it never matches an entry itself.
    """

    def __init__(
        self, presenters: Iterable[Presenter[Any]], *, tool_display: ToolDisplayMode = ToolDisplayMode.DETAILED
    ) -> None:
        """Build the chain; a later registration wins at equal priority."""
        self._registered = tuple(presenters)
        ordered = sorted(enumerate(self._registered), key=lambda pair: (pair[1].priority, pair[0]), reverse=True)
        self._chain: tuple[Presenter[Any], ...] = tuple(presenter for _, presenter in ordered)
        self._tool_display = tool_display
        self._alias_cache: dict[str, ToolRenderingAlias | None] = {}
        self._pure_dispatch = bool(self._chain) and all(presenter.pure_dispatch for presenter in self._chain)
        self._dispatch_cache: dict[tuple[type[Entry], object, str | None], Presenter[Any]] = {}
        self._entry_point: NextPresenter = self._build_entry_point(self._chain)

    @staticmethod
    def _build_entry_point(chain: tuple[Presenter[Any], ...]) -> NextPresenter:
        """Pre-build static continuation closures so ``for_entry`` allocates zero closures per call."""

        def miss(current: Entry) -> Presenter[Any]:
            raise ValueError(f"No presenter for a {current.kind.value} row")

        step: NextPresenter = miss
        for presenter in reversed(chain):
            handle = presenter.handle
            nxt = step

            def call(
                current: Entry,
                _handle: Callable[[Entry, NextPresenter], Presenter[Any]] = handle,
                _nxt: NextPresenter = nxt,
            ) -> Presenter[Any]:
                return _handle(current, _nxt)

            step = call
        return step

    @property
    def tool_display(self) -> ToolDisplayMode:
        """Return whether tool calls draw their preview bodies or fold to one line."""
        return self._tool_display

    @property
    def presenters(self) -> tuple[Presenter[Any], ...]:
        """Return the presenters in registration order, which is what a new registry is built from."""
        return self._registered

    @property
    def chain(self) -> tuple[Presenter[Any], ...]:
        """Return the presenters in the order the chain asks them."""
        return self._chain

    def replacing(self, *presenters: Presenter[Any]) -> Presenters:
        """Return a registry that appends the given presenters to this chain."""
        return Presenters((*self._registered, *presenters), tool_display=self._tool_display)

    def with_tool_display(self, mode: ToolDisplayMode) -> Presenters:
        """Return a registry with the same chain and a different tool display mode."""
        if mode is self._tool_display:
            return self
        return Presenters(self._registered, tool_display=mode)

    def tool_rendering_alias(self, name: str) -> ToolRenderingAlias | None:
        """Resolve an explicit alias in priority order, without inferring namespace suffixes."""
        cache = self._alias_cache
        try:
            return cache[name]
        except KeyError:
            pass
        alias: ToolRenderingAlias | None = None
        for presenter in self._chain:
            alias = presenter.tool_rendering_alias(name)
            if alias is not None:
                break
        cache[name] = alias
        return alias

    def _rendering_entry(self, entry: Entry) -> Entry:
        """Give presenters a rendering-only copy when a plugin supplied an alias."""
        if isinstance(entry, ToolEntry) and entry.external_arguments is None:
            alias = self.tool_rendering_alias(entry.tool)
            if alias is not None:
                shown = copy(entry)
                shown.tool = alias.name
                return shown
        return entry

    def for_entry(self, entry: Entry) -> Presenter[Any]:
        """Ask the chain, presenter by presenter, which one draws the entry, else raise.

        The registry only starts the chain: each presenter's :meth:`Presenter.handle` decides whether it claims
        the entry and hands it to the next when it does not.
        """
        if not self._chain:
            raise ValueError(f"No presenter for a {entry.kind.value} row")
        shown = self._rendering_entry(entry)
        if self._pure_dispatch:
            key = (type(shown), shown.kind, shown.presentation_tool if isinstance(shown, ToolEntry) else None)
            cached = self._dispatch_cache.get(key)
            if cached is not None:
                return cached
            resolved = self._entry_point(shown)
            if len(self._dispatch_cache) < 256:
                self._dispatch_cache[key] = resolved
            return resolved
        return self._entry_point(shown)

    def lines(self, entry: Entry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Return the rows an entry paints, rendered now and not cached."""
        shown = self._rendering_entry(entry)
        token = _TOOL_DISPLAY.set(self._tool_display)
        try:
            return self.for_entry(shown).lines(shown, width, theme, frame)
        finally:
            _TOOL_DISPLAY.reset(token)

    def block(self, entry: Entry, width: int, theme: Theme, frame: int) -> LineSource:
        """Return an entry's rows as a cached line source, in the gutter's layout."""
        shown = self._rendering_entry(entry)
        token = _TOOL_DISPLAY.set(self._tool_display)
        try:
            block = self.for_entry(shown).block(shown, width, theme, frame, self)
        finally:
            _TOOL_DISPLAY.reset(token)
        if shown is not entry:
            entry.block, entry.block_key = shown.block, shown.block_key
        return block
