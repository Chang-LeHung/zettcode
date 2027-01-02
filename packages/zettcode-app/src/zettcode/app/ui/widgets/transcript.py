"""The transcript view: a virtualized window over the conversation model.

The model itself lives in ``app.agent.transcript``, because that is what the
agent projector writes into; this module only turns it into lines and mouse
handling, so the dependency arrow points one way (ui reads agent).
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from time import monotonic, perf_counter
from typing import Literal

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.plugin_api.entries import Entry, EntryKind, MarkdownEntry, RelayEntry, ToolEntry
from zettcode.plugin_api.presenters import Presenters, ToolDisplayMode, content_width, right_margin
from zettcode.presenters.groups import (
    CompactItem,
    StripLeadingBlank,
    ToolGroup,
    WithTrailingHint,
    is_hidden_in_compact,
    project_compact_entries,
    tool_group_block,
)
from zettcode.presenters.presenters import block_for
from zettcode.presenters.text import TOOL_EXPANDED_VIEWPORT
from zettcode.tui import (
    ARROW_DOWN,
    SEPARATOR,
    Canvas,
    Host,
    IconSet,
    LineSource,
    MouseAction,
    MouseEvent,
    Rect,
    ScrollView,
    Span,
    Style,
    TextLine,
    Theme,
    current_icons,
)
from zettcode.tui.render import Cell, display_width, image_capability_epoch

#: Badge shown once the reader scrolls away from the newest line. It names the
#: shortcut so the mouse and the keyboard offer the same way back.
BADGE_ARROW = ARROW_DOWN
BADGE_LABEL = f" back to bottom {SEPARATOR} Esc"
BACK_TO_BOTTOM = BADGE_ARROW + BADGE_LABEL
_BADGE_FALLBACKS = (
    BADGE_LABEL,
    f" bottom {SEPARATOR} Esc",
    " Esc",
    "",
)

#: Minimum hold duration (seconds) a tool viewport edge detent absorbs continuous momentum scrolling.
TOOL_EDGE_DETENT_SECONDS = 0.45
#: Minimum extra wheel ticks absorbed before continuous scrolling passes through a tool viewport edge.
TOOL_EDGE_DETENT_TICKS = 4
#: Pause (seconds) after hitting a tool edge that marks the next scroll as an intentional pass-through.
TOOL_EDGE_GESTURE_GAP = 0.22
#: Duration (seconds) the top/bottom boundary highlight stays lit after the last edge scroll.
TOOL_EDGE_HIGHLIGHT_SECONDS = 1.1
#: Recent outer-transcript scroll grace window so passing over an already-at-edge tool does not snag.
TOOL_OUTER_SCROLL_GRACE = 0.25


@dataclass(slots=True)
class _ToolEdgeDetent:
    """Short-lived boundary hold preventing tool wheel momentum from immediately scrolling the page."""

    entry_id: int
    edge: Literal["top", "bottom"]
    armed_at: float
    last_hit_at: float
    hits: int = 0


#: The same jump keys in the live conversation and the read-only snapshot.
MESSAGE_JUMP_KEYS = {"alt_up": -1, "ctrl_up": -1, "alt_down": 1, "ctrl_down": 1}
MESSAGE_JUMP_HINT = "Alt/Ctrl+↑/↓ jump"

#: Pause between background offscreen reflow slices (seconds) so keyboard input and
#: interactive frames always take priority on the event loop.
REFLOW_SLICE_DELAY = 0.008

#: Maximum wall time (seconds) spent resolving offscreen entries in one background slice.
REFLOW_SLICE_BUDGET = 0.003

#: Extra entries resolved above and below the visible viewport on a width change so
#: immediate wheel scrolling hits already-resolved blocks.
VIEWPORT_BUFFER_ENTRIES = 10


@dataclass(slots=True)
class _WidthLayout:
    """One complete block layout of a transcript at a width, kept for a width toggle.

    Toggling a sidebar or stepping back to a recent width restores the cached layout
    instead of rebuilding every block. Only fully resolved layouts whose version, theme,
    icons and presenters still match the transcript are ever stored or restored.
    """

    width: int
    version: int
    theme: Theme
    icons: IconSet
    presenters: Presenters
    image_epoch: int
    starts: list[int]
    heights: list[int]
    blocks: list[LineSource | None]
    items: list[Entry | ToolGroup]
    count: int
    entry_count: int
    compact_entry_starts: list[int]
    compact_meta: list[tuple[bool, bool, bool]]
    last_hint_slot: int


def _is_compact_hint_target(slot: CompactItem) -> bool:
    """Return whether a projected compact slot qualifies for the trailing expand hint."""
    target = slot.target
    return isinstance(target, ToolGroup) or (
        isinstance(target, ToolEntry)
        and not slot.in_expanded_group
        and not target.expanded
        and (target.foldable or target.running)
    )


def _is_compact_tool_slot(slot: CompactItem) -> bool:
    """Return whether a projected compact slot renders as a compact single-line tool row."""
    target = slot.target
    return isinstance(target, ToolGroup) or (
        isinstance(target, ToolEntry) and not slot.in_expanded_group and not target.expanded
    )


def _estimate_height(item: Entry | ToolGroup, *, compact: bool) -> int:
    """Return a cheap initial row-height estimate for an unresolved offscreen item."""
    if isinstance(item, ToolGroup):
        return 2
    if isinstance(item, MarkdownEntry):
        return max(3, item.text.count("\n") + 2)
    if compact and isinstance(item, ToolEntry) and not item.expanded:
        return 2
    return 3


class TranscriptSource(LineSource):
    """LineSource over the transcript: every entry's block, stacked, rendered at most once.

    A *block* is one entry presented as rows (``presenters.block_for``); this stacks
    them into the single line source the scrolling view reads, remembering where each
    one starts so a line index finds its entry without walking the list.

    When :attr:`lazy` is enabled (live terminal painting), a width or mode change creates
    a skeleton layout in O(N) integer arithmetic and resolves only the blocks needed for
    the visible viewport synchronously; offscreen blocks finish incrementally in small
    background slices without blocking input.
    """

    #: How many alternate-width layouts are kept so sidebar/right-panel toggles and
    #: repeated `[`/`]` adjustments restore recent widths from cache.
    _CACHED_WIDTHS = 6

    #: Below this many items, measuring every block eagerly takes under a millisecond.
    _LAZY_THRESHOLD = 24

    def __init__(self, transcript: Transcript, *, theme: Theme, frame: Callable[[], int] = lambda: 0) -> None:
        """Serve ``transcript`` as lines, caching blocks per width and version.

        Args:
            transcript: Model to read; its ``version`` invalidates this cache.
            theme: Palette handed to each entry's presenter.
            frame: Pulled lazily so the animation frame is only read for the
                rows that are actually rendered.
        """
        self.transcript = transcript
        self.theme = theme
        self.frame = frame
        #: When true, width/mode rebuilds over large transcripts defer offscreen blocks.
        self.lazy = False
        self._width = 0
        self._version = -1
        self._theme: Theme | None = None
        self._icons: IconSet | None = None
        self._presenters: Presenters | None = None
        self._image_epoch = -1
        self._detailed_presenters: Presenters | None = None
        self._starts: list[int] = []
        self._heights: list[int] = []
        self._blocks: list[LineSource | None] = []
        self._items: list[Entry | ToolGroup] = []
        self._count = 0
        self._entry_count = 0
        self._unresolved_count = 0
        self._compact_entry_starts: list[int] = []
        self._compact_meta: list[tuple[bool, bool, bool]] = []
        self._last_hint_slot = -1
        self._expanded_groups_snapshot: frozenset[int] = frozenset()
        self._width_layouts: dict[int, _WidthLayout] = {}
        self._line_cache: dict[int, TextLine] = {}
        self._last_owner_pos = 0
        self._sync_locked = False

    @property
    def width(self) -> int:
        """Return the width the current block layout was built for (0 before first sync)."""
        return self._width

    @property
    def has_unresolved(self) -> bool:
        """Return whether any offscreen blocks still use estimated heights at the current width."""
        return self._unresolved_count > 0

    def count(self, width: int) -> int:
        """Return how many terminal lines the transcript occupies at ``width``."""
        if not (self._sync_locked and width == self._width):
            self._sync(width)
        return self._count

    def cache_key(self, width: int) -> object | None:
        """Return an immutable snapshot key so ``ScrollView`` can blit unchanged viewports."""
        if not (self._sync_locked and width == self._width):
            self._sync(width)
        return (
            self._width,
            self._version,
            self._theme,
            self._icons,
            self._presenters,
            self._image_epoch,
            self._unresolved_count,
            self._count,
            self._expanded_groups_snapshot,
            self._last_hint_slot,
        )

    def line(self, index: int, width: int) -> TextLine:
        """Return one rendered line, resolving its owning entry block on demand if needed."""
        if not (self._sync_locked and width == self._width):
            self._sync(width)
        cached = self._line_cache.get(index)
        if cached is not None:
            return cached
        if not self._blocks:
            return TextLine()
        position = self._owner(index)
        block = self._blocks[position]
        if block is None:
            self._resolve_positions((position,), width)
            block = self._blocks[position]
            assert block is not None
            position = self._owner(min(index, max(0, self._count - 1)))
            block = self._blocks[position]
            if block is None:
                self._resolve_positions((position,), width)
                block = self._blocks[position]
                assert block is not None
        local = index - self._starts[position]
        if local < 0:
            local = 0
        elif local >= self._heights[position]:
            local = max(0, self._heights[position] - 1)
        result = block.line(local, width)
        if len(self._line_cache) >= 2048:
            self._line_cache.clear()
        self._line_cache[index] = result
        return result

    def entry_at(self, index: int, width: int) -> Entry | None:
        """Return the entry that owns a rendered line, for hit testing."""
        self._sync(width)
        if not 0 <= index < self._count:
            return None
        owner = self._items[self._owner(index)]
        return owner.entries[0] if isinstance(owner, ToolGroup) else owner

    def anchor_at(self, line_index: int) -> tuple[Entry | ToolGroup, int] | None:
        """Return ``(owning_item, offset_within_item)`` for ``line_index`` using the current layout."""
        if not self._items or self._count <= 0:
            return None
        clamped = min(max(0, line_index), self._count - 1)
        pos = self._owner(clamped)
        return self._items[pos], max(0, clamped - self._starts[pos])

    def entry_start(self, entry: Entry, width: int) -> int | None:
        """Return the first line of this entry (or the group containing it) if still in the transcript."""
        self._sync(width)
        for i, item in enumerate(self._items):
            if item is entry or (isinstance(item, ToolGroup) and any(member is entry for member in item.entries)):
                return self._starts[i]
        return None

    def content_at(self, index: int, width: int) -> Entry | None:
        """Return the owner of a nonblank row, whether it is a heading or body text."""
        entry = self.entry_at(index, width)
        return entry if entry is not None and self.line(index, width).text.strip() else None

    def target_at(self, index: int, width: int) -> Entry | ToolGroup | None:
        """Return the nonblank entry or collapsed tool group at ``index`` for fold click handling."""
        self._sync(width)
        if not 0 <= index < self._count or not self.line(index, width).text.strip():
            return None
        return self._items[self._owner(index)]

    def user_starts(self, width: int) -> list[int]:
        """Return the line each message addressed to this session begins on, in order.

        A message addressed to this session is one the reader sent, or one another session or external sender
        sent to this session (one-to-one or in a group), so the jump keys visit both. A message this session sent
        out is not one: it is something the reader did, not something they are finding their way back to. A side
        question is not one either: it is answered apart from the conversation and is not something the reader
        would be looking for when they go back through what they asked.
        """
        self._sync(width)
        return [
            self._starts[position]
            for position, item in enumerate(self._items[: len(self._starts)])
            if isinstance(item, Entry)
            and (
                (item.kind is EntryKind.USER and not getattr(item, "side", False))
                or (isinstance(item, RelayEntry) and not item.outgoing)
            )
        ]

    def _owner(self, index: int) -> int:
        """Return the position of the block that owns a line.

        ``_starts`` holds the first line of every block, so the last start at or
        before ``index`` names it. Sequential row iteration checks the last
        matched block and its successor in O(1) before falling back to binary search.
        """
        n = len(self._blocks)
        pos = self._last_owner_pos
        starts = self._starts
        heights = self._heights
        if 0 <= pos < n:
            start = starts[pos]
            if start <= index < start + heights[pos]:
                return pos
            nxt = pos + 1
            if nxt < n:
                next_start = starts[nxt]
                if next_start <= index < next_start + heights[nxt]:
                    self._last_owner_pos = nxt
                    return nxt
        pos = min(max(0, bisect_right(starts, index) - 1), n - 1)
        self._last_owner_pos = pos
        return pos

    def _find_item_pos(self, target: Entry | ToolGroup) -> int | None:
        """Return the position of ``target`` (or its enclosing group) in ``self._items``."""
        needle = target.entries[0] if isinstance(target, ToolGroup) else target
        for pos, item in enumerate(self._items):
            if item is target or item is needle:
                return pos
            if isinstance(item, ToolGroup) and any(member is needle for member in item.entries):
                return pos
        return None

    def _recompute_starts(self, from_index: int) -> None:
        """Recompute ``_starts[from_index:]`` and ``_count`` from ``_heights`` in one tight loop."""
        heights = self._heights
        starts = self._starts
        n = len(heights)
        if n == 0:
            starts.clear()
            self._count = 0
            return
        if len(starts) != n:
            starts[:] = [0] * n
            from_index = 0
        pos = max(0, from_index)
        total = 0 if pos == 0 else starts[pos - 1] + heights[pos - 1]
        for idx in range(pos, n):
            starts[idx] = total
            total += heights[idx]
        self._count = total

    def _build_block(self, pos: int, width: int, frame: int) -> LineSource:
        """Construct the ``LineSource`` block for item ``pos`` at ``width``."""
        item = self._items[pos]
        if self._compact_meta:
            in_expanded_group, leading_gap, show_hint = self._compact_meta[pos]
            if isinstance(item, ToolGroup):
                return tool_group_block(item, width, self.theme, leading_gap=leading_gap, show_hint=show_hint)
            if isinstance(item, ToolEntry) and in_expanded_group:
                detailed = self._detailed_presenters or self.transcript.presenters.with_tool_display(
                    ToolDisplayMode.DETAILED
                )
                return block_for(item, width, self.theme, frame, presenters=detailed)
            block = block_for(item, width, self.theme, frame, presenters=self.transcript.presenters)
            if isinstance(item, ToolEntry) and not item.expanded and not leading_gap:
                block = StripLeadingBlank(block)
            if show_hint and isinstance(item, ToolEntry):
                block = WithTrailingHint(block, self.theme)
            return block
        assert isinstance(item, Entry)
        return block_for(item, width, self.theme, frame, presenters=self.transcript.presenters)

    def _resolve_positions(
        self,
        positions: list[int] | tuple[int, ...],
        width: int,
    ) -> None:
        """Resolve unresolved blocks at ``positions`` and recompute affected prefix sums."""
        if not positions or self._unresolved_count == 0:
            return
        frame = self.frame()
        blocks = self._blocks
        heights = self._heights
        min_changed = len(blocks)
        for pos in positions:
            if blocks[pos] is not None:
                continue
            block = self._build_block(pos, width, frame)
            new_h = block.count(width)
            old_h = heights[pos]
            blocks[pos] = block
            self._unresolved_count -= 1
            if new_h != old_h:
                heights[pos] = new_h
                if pos < min_changed:
                    min_changed = pos
        if min_changed < len(blocks):
            self._recompute_starts(min_changed + 1)
        self._line_cache.clear()
        self._last_owner_pos = 0

    def resolve_viewport(
        self,
        width: int,
        *,
        follow_tail: bool,
        top: int,
        viewport_height: int,
        anchor: tuple[Entry | ToolGroup, int] | None = None,
        buffer_entries: int = VIEWPORT_BUFFER_ENTRIES,
    ) -> int | None:
        """Ensure every block overlapping the visible viewport is resolved at ``width``.

        Returns:
            Updated ``top`` line index when scrolled up and resolving changed heights above
            the viewport (or anchored to an entry across a width change), else ``None``.
        """
        self._sync(width)
        n = len(self._blocks)
        if n == 0:
            return None
        if self._unresolved_count == 0:
            if anchor is not None and not follow_tail:
                pos = self._find_item_pos(anchor[0])
                if pos is not None:
                    return self._starts[pos] + min(anchor[1], max(0, self._heights[pos] - 1))
            return None

        frame = self.frame()
        blocks = self._blocks
        heights = self._heights

        if follow_tail:
            # Resolve backward from the tail until the exact resolved suffix covers the
            # viewport plus a scrolling buffer; offscreen history stays estimated for now.
            needed_rows = max(1, viewport_height) + 24
            covered = 0
            extra = 0
            min_changed = n
            for pos in range(n - 1, -1, -1):
                if blocks[pos] is None:
                    block = self._build_block(pos, width, frame)
                    new_h = block.count(width)
                    old_h = heights[pos]
                    blocks[pos] = block
                    self._unresolved_count -= 1
                    if new_h != old_h:
                        heights[pos] = new_h
                        if pos < min_changed:
                            min_changed = pos
                covered += heights[pos]
                if covered >= needed_rows:
                    extra += 1
                    if extra >= buffer_entries:
                        break
            if min_changed < n:
                self._recompute_starts(min_changed + 1)
            self._line_cache.clear()
            self._last_owner_pos = 0
            return None

        anchor_pos: int | None = None
        anchor_offset = 0
        if anchor is not None:
            anchor_pos = self._find_item_pos(anchor[0])
            anchor_offset = anchor[1]
        if anchor_pos is None:
            clamped = min(max(0, top), max(0, self._count - 1))
            anchor_pos = self._owner(clamped)
            anchor_offset = max(0, clamped - self._starts[anchor_pos])

        # Resolve the anchor and enough entries forward to cover the viewport, plus a
        # buffer on both sides so immediate wheel/key scrolling stays instant.
        needed_rows = max(1, viewport_height) + 16
        covered = 0
        min_changed = n
        pos = anchor_pos
        while pos < n and covered < needed_rows:
            if blocks[pos] is None:
                block = self._build_block(pos, width, frame)
                new_h = block.count(width)
                old_h = heights[pos]
                blocks[pos] = block
                self._unresolved_count -= 1
                if new_h != old_h:
                    heights[pos] = new_h
                    if pos < min_changed:
                        min_changed = pos
            covered += heights[pos]
            pos += 1
        end_buf = min(n, pos + buffer_entries)
        for idx in range(pos, end_buf):
            if blocks[idx] is None:
                block = self._build_block(idx, width, frame)
                new_h = block.count(width)
                old_h = heights[idx]
                blocks[idx] = block
                self._unresolved_count -= 1
                if new_h != old_h:
                    heights[idx] = new_h
                    if idx < min_changed:
                        min_changed = idx
        start_buf = max(0, anchor_pos - buffer_entries)
        for idx in range(anchor_pos - 1, start_buf - 1, -1):
            if blocks[idx] is None:
                block = self._build_block(idx, width, frame)
                new_h = block.count(width)
                old_h = heights[idx]
                blocks[idx] = block
                self._unresolved_count -= 1
                if new_h != old_h:
                    heights[idx] = new_h
                    if idx < min_changed:
                        min_changed = idx
        if min_changed < n:
            self._recompute_starts(min_changed + 1)
        self._line_cache.clear()
        self._last_owner_pos = 0
        return self._starts[anchor_pos] + min(anchor_offset, max(0, heights[anchor_pos] - 1))

    def resolve_budget(
        self,
        width: int,
        *,
        budget_seconds: float = REFLOW_SLICE_BUDGET,
        anchor_line: int | None = None,
        follow_tail: bool = True,
    ) -> tuple[bool, int]:
        """Resolve offscreen blocks for up to ``budget_seconds``.

        Returns:
            ``(still_has_unresolved, delta_above_anchor)``.
        """
        if self._width != width or self._unresolved_count == 0 or not self._blocks:
            return False, 0
        blocks = self._blocks
        heights = self._heights
        n = len(blocks)
        anchor_pos: int | None = None
        anchor_offset = 0
        if not follow_tail and anchor_line is not None and self._count > 0:
            clamped = min(max(0, anchor_line), self._count - 1)
            anchor_pos = self._owner(clamped)
            anchor_offset = max(0, clamped - self._starts[anchor_pos])

        frame = self.frame()
        deadline = perf_counter() + max(0.0, budget_seconds)
        min_changed = n
        resolved_any = False
        # Walk backward from the newest unresolved entries so scrolling upward hits exact blocks first.
        for pos in range(n - 1, -1, -1):
            if blocks[pos] is not None:
                continue
            block = self._build_block(pos, width, frame)
            new_h = block.count(width)
            old_h = heights[pos]
            blocks[pos] = block
            self._unresolved_count -= 1
            resolved_any = True
            if new_h != old_h:
                heights[pos] = new_h
                if pos < min_changed:
                    min_changed = pos
            if self._unresolved_count == 0:
                break
            if resolved_any and perf_counter() >= deadline:
                break
        if resolved_any:
            self._line_cache.clear()
            self._last_owner_pos = 0
        if min_changed < n:
            self._recompute_starts(min_changed + 1)
        if anchor_pos is not None and anchor_line is not None:
            new_top = self._starts[anchor_pos] + min(anchor_offset, max(0, heights[anchor_pos] - 1))
            return self._unresolved_count > 0, new_top - anchor_line
        return self._unresolved_count > 0, 0

    def resolve_all(self, width: int) -> None:
        """Synchronously resolve every remaining offscreen block at ``width``."""
        self._sync(width)
        if self._unresolved_count == 0:
            return
        positions = [pos for pos, block in enumerate(self._blocks) if block is None]
        self._resolve_positions(positions, width)

    def _stash_layout(self, icons: IconSet, image_epoch: int) -> None:
        """Keep the current layout under its width when it is complete and matches the transcript.

        Called just before the current layout is replaced by a rebuild or another width's restored
        layout, so a width toggle can come back to it without rewrapping every block again.
        """
        theme = self._theme
        if (
            self._width <= 0
            or self._unresolved_count > 0
            or self._version != self.transcript.version
            or theme is None
            or theme != self.theme
            or self._icons is not icons
            or self._presenters is not self.transcript.presenters
            or self._image_epoch != image_epoch
        ):
            return
        self._width_layouts[self._width] = _WidthLayout(
            width=self._width,
            version=self._version,
            theme=theme,
            icons=icons,
            presenters=self._presenters,
            image_epoch=image_epoch,
            starts=self._starts,
            heights=self._heights,
            blocks=self._blocks,
            items=self._items,
            count=self._count,
            entry_count=self._entry_count,
            compact_entry_starts=self._compact_entry_starts,
            compact_meta=self._compact_meta,
            last_hint_slot=self._last_hint_slot,
        )
        while len(self._width_layouts) > self._CACHED_WIDTHS:
            self._width_layouts.pop(next(iter(self._width_layouts)))

    def _sync(self, width: int) -> None:
        """Rebuild the block boundaries when the width or the transcript changed.

        Only the entries the model marked dirty are re-measured. In-place edits
        (folding a row, advancing an animation, streaming a token) update only the
        exact modified entries and shift prefix sums in one integer pass; compact mode
        re-projects only the affected tail instead of rebuilding the whole list.

        A pure width change restores a cached layout when available, or — when
        :attr:`lazy` is enabled on a large transcript — installs a skeleton with
        previous-height estimates so only the visible viewport is rewrapped on the
        interactive frame.
        """
        icons = current_icons()
        image_epoch = image_capability_epoch()
        if (
            width == self._width
            and self.transcript.version == self._version
            and (self._theme is self.theme or self._theme == self.theme)
            and self._icons is icons
            and self._presenters is self.transcript.presenters
            and self._image_epoch == image_epoch
        ):
            if not self.lazy and self._unresolved_count > 0:
                positions = [pos for pos, block in enumerate(self._blocks) if block is None]
                self._resolve_positions(positions, width)
            return
        self._line_cache.clear()
        self._last_owner_pos = 0
        entries = self.transcript.entries
        compact = self.transcript.presenters.tool_display is ToolDisplayMode.COMPACT
        if self._presenters is not self.transcript.presenters:
            self._detailed_presenters = self.transcript.presenters.with_tool_display(ToolDisplayMode.DETAILED)
        version = self.transcript.version
        theme = self.theme
        presenters = self.transcript.presenters
        for cached_width, cached in list(self._width_layouts.items()):
            if not (
                cached.version == version
                and cached.theme == theme
                and cached.icons is icons
                and cached.presenters is presenters
                and cached.image_epoch == image_epoch
            ):
                del self._width_layouts[cached_width]
        restore = self._width_layouts.pop(width, None) if width != self._width else None
        if restore is not None:
            self._stash_layout(icons, image_epoch)
            self._starts = restore.starts
            self._heights = restore.heights
            self._blocks = restore.blocks
            self._items = restore.items
            self._count = restore.count
            self._entry_count = restore.entry_count
            self._unresolved_count = 0
            self._compact_entry_starts = restore.compact_entry_starts
            self._compact_meta = restore.compact_meta
            self._last_hint_slot = restore.last_hint_slot
            self._expanded_groups_snapshot = frozenset(self.transcript.expanded_groups)
            self._width = width
            self._version = restore.version
            self._theme = restore.theme
            self._icons = icons
            self._presenters = restore.presenters
            self._image_epoch = image_epoch
            # The restored layout already reflects every entry change up to its version.
            self.transcript.take_dirty_changes()
            return
        prev_heights = self._heights
        prev_items = self._items
        self._stash_layout(icons, image_epoch)
        full_env_change = (
            width != self._width
            or self._theme != theme
            or self._icons is not icons
            or self._presenters is not presenters
            or self._image_epoch != image_epoch
        )
        dirty, exact = self.transcript.take_dirty_changes()
        if full_env_change:
            dirty = None
            exact = None
        self._width = width
        self._version = version
        self._theme = theme
        self._icons = icons
        self._presenters = presenters
        self._image_epoch = image_epoch
        frame = self.frame()

        if compact:
            expanded_now = frozenset(self.transcript.expanded_groups)
            expanded_changed = expanded_now != self._expanded_groups_snapshot
            self._expanded_groups_snapshot = expanded_now
            if not full_env_change and not expanded_changed and dirty is not None and self._compact_entry_starts:
                self._sync_compact_incremental(entries, dirty, width, frame)
            else:
                self._sync_compact_full(entries, width, frame, prev_heights=prev_heights, prev_items=prev_items)
            self._entry_count = len(entries)
            return

        self._compact_entry_starts = []
        self._compact_meta = []
        self._last_hint_slot = -1
        self._expanded_groups_snapshot = frozenset()

        # Fast path: pure in-place edit(s) (fold toggle, streaming token, wait tick) with
        # unchanged list length — re-measure ONLY the exact modified entry indices.
        if (
            exact is not None
            and not full_env_change
            and len(entries) == self._entry_count
            and len(self._items) == len(entries)
        ):
            min_changed = len(entries)
            for idx in sorted(exact):
                if not 0 <= idx < len(entries):
                    continue
                entry = entries[idx]
                self._items[idx] = entry
                if self._blocks[idx] is None:
                    continue
                block = block_for(entry, width, theme, frame, presenters=presenters)
                new_h = block.count(width)
                self._blocks[idx] = block
                if new_h != self._heights[idx]:
                    self._heights[idx] = new_h
                    if idx < min_changed:
                        min_changed = idx
            if min_changed < len(entries):
                self._recompute_starts(min_changed + 1)
            return

        # Lazy full rebuild path: defer offscreen blocks when live-presenting a large transcript.
        if dirty is None and self.lazy and len(entries) > self._LAZY_THRESHOLD:
            reuse_heights = len(prev_heights) == len(entries) and len(prev_items) == len(entries)
            self._items = list(entries)
            self._blocks = [None] * len(entries)
            self._heights = (
                list(prev_heights) if reuse_heights else [_estimate_height(entry, compact=False) for entry in entries]
            )
            self._unresolved_count = len(entries)
            self._starts = [0] * len(entries)
            self._recompute_starts(0)
            self._entry_count = len(entries)
            return

        start = 0 if dirty is None else min(dirty, self._entry_count, len(entries))
        if start == 0:
            self._starts = []
            self._heights = []
            self._blocks = []
            self._items = []
            self._unresolved_count = 0
            total = 0
        else:
            dropped_unresolved = sum(1 for b in self._blocks[start:] if b is None)
            self._unresolved_count = max(0, self._unresolved_count - dropped_unresolved)
            total = self._starts[start] if start < len(self._starts) else self._count
            del self._starts[start:]
            del self._heights[start:]
            del self._blocks[start:]
            del self._items[start:]
        for entry in entries[start:]:
            self._starts.append(total)
            block = block_for(entry, width, theme, frame, presenters=presenters)
            h = block.count(width)
            self._blocks.append(block)
            self._heights.append(h)
            self._items.append(entry)
            total += h
        self._count = total
        self._entry_count = len(entries)

    def _sync_compact_full(
        self,
        entries: list[Entry],
        width: int,
        frame: int,
        *,
        prev_heights: list[int],
        prev_items: list[Entry | ToolGroup],
    ) -> None:
        """Rebuild the virtualized blocks with consecutive tool runs grouped into single-line summaries."""
        projected = project_compact_entries(entries, expanded_groups=self.transcript.expanded_groups)
        last_hint_index = -1
        for idx in range(len(projected) - 1, -1, -1):
            if _is_compact_hint_target(projected[idx]):
                last_hint_index = idx
                break

        entry_starts: list[int] = []
        meta: list[tuple[bool, bool, bool]] = []
        items: list[Entry | ToolGroup] = []
        prev_was_compact_tool = False
        for idx, slot in enumerate(projected):
            target = slot.target
            entry_starts.append(slot.source_start)
            show_hint = idx == last_hint_index
            is_compact_tool = _is_compact_tool_slot(slot)
            leading_gap = not (is_compact_tool and prev_was_compact_tool)
            meta.append((slot.in_expanded_group, leading_gap, show_hint))
            items.append(target)
            prev_was_compact_tool = is_compact_tool

        self._items = items
        self._compact_entry_starts = entry_starts
        self._compact_meta = meta
        self._last_hint_slot = last_hint_index

        if self.lazy and len(items) > self._LAZY_THRESHOLD:
            reuse_heights = len(prev_heights) == len(items) and len(prev_items) == len(items)
            self._blocks = [None] * len(items)
            self._heights = (
                list(prev_heights) if reuse_heights else [_estimate_height(item, compact=True) for item in items]
            )
            self._unresolved_count = len(items)
            self._starts = [0] * len(items)
            self._recompute_starts(0)
            return

        self._starts = []
        self._heights = []
        self._blocks = []
        self._unresolved_count = 0
        total = 0
        for idx in range(len(items)):
            self._starts.append(total)
            block = self._build_block(idx, width, frame)
            h = block.count(width)
            self._blocks.append(block)
            self._heights.append(h)
            total += h
        self._count = total

    def _sync_compact_incremental(self, entries: list[Entry], dirty: int, width: int, frame: int) -> None:
        """Incrementally update compact slots from the earliest affected tool-run boundary on.

        Streaming an answer token or ticking the pinned wait row only touches the trailing
        1–2 slots instead of re-projecting and rebuilding the entire conversation.
        """
        safe_entry = min(dirty, self._entry_count, len(entries))
        # Walk back across any contiguous tool run (including hidden settled thinking rows) that could regroup.
        while safe_entry > 0 and (
            isinstance(entries[safe_entry - 1], ToolEntry) or is_hidden_in_compact(entries[safe_entry - 1])
        ):
            safe_entry -= 1
        if safe_entry == 0 or not self._compact_entry_starts:
            self._sync_compact_full(entries, width, frame, prev_heights=self._heights, prev_items=self._items)
            return

        cut_slot = bisect_right(self._compact_entry_starts, safe_entry) - 1
        if cut_slot < 0:
            cut_slot = 0
        cut_entry = self._compact_entry_starts[cut_slot]

        # Remember whether the slot immediately before ``cut_slot`` is a compact tool row.
        if cut_slot > 0:
            prev_item = self._items[cut_slot - 1]
            prev_in_exp = self._compact_meta[cut_slot - 1][0]
            prev_was_compact_tool = isinstance(prev_item, ToolGroup) or (
                isinstance(prev_item, ToolEntry) and not prev_in_exp and not prev_item.expanded
            )
        else:
            prev_was_compact_tool = False

        suffix_projected = project_compact_entries(entries[cut_entry:], expanded_groups=self.transcript.expanded_groups)
        suffix_hint_offset = -1
        for idx in range(len(suffix_projected) - 1, -1, -1):
            if _is_compact_hint_target(suffix_projected[idx]):
                suffix_hint_offset = idx
                break

        old_hint_slot = self._last_hint_slot
        if suffix_hint_offset >= 0:
            new_hint_slot = cut_slot + suffix_hint_offset
        elif old_hint_slot < cut_slot:
            new_hint_slot = old_hint_slot
        else:
            new_hint_slot = -1
            for idx in range(cut_slot - 1, -1, -1):
                item = self._items[idx]
                in_exp = self._compact_meta[idx][0]
                if isinstance(item, ToolGroup) or (
                    isinstance(item, ToolEntry) and not in_exp and not item.expanded and (item.foldable or item.running)
                ):
                    new_hint_slot = idx
                    break

        # Truncate suffix arrays from ``cut_slot`` on.
        dropped_unresolved = sum(1 for b in self._blocks[cut_slot:] if b is None)
        self._unresolved_count = max(0, self._unresolved_count - dropped_unresolved)
        del self._starts[cut_slot:]
        del self._heights[cut_slot:]
        del self._blocks[cut_slot:]
        del self._items[cut_slot:]
        del self._compact_entry_starts[cut_slot:]
        del self._compact_meta[cut_slot:]

        # If the trailing hint moved to or from a preserved prefix slot, update only that slot.
        min_changed = cut_slot
        if old_hint_slot != new_hint_slot:
            if 0 <= old_hint_slot < cut_slot:
                in_exp, gap, _ = self._compact_meta[old_hint_slot]
                self._compact_meta[old_hint_slot] = (in_exp, gap, False)
                if self._blocks[old_hint_slot] is not None:
                    block = self._build_block(old_hint_slot, width, frame)
                    self._blocks[old_hint_slot] = block
                    self._heights[old_hint_slot] = block.count(width)
                    min_changed = min(min_changed, old_hint_slot)
            if 0 <= new_hint_slot < cut_slot:
                in_exp, gap, _ = self._compact_meta[new_hint_slot]
                self._compact_meta[new_hint_slot] = (in_exp, gap, True)
                if self._blocks[new_hint_slot] is not None:
                    block = self._build_block(new_hint_slot, width, frame)
                    self._blocks[new_hint_slot] = block
                    self._heights[new_hint_slot] = block.count(width)
                    min_changed = min(min_changed, new_hint_slot)
        self._last_hint_slot = new_hint_slot

        for offset, slot in enumerate(suffix_projected):
            target = slot.target
            slot_idx = cut_slot + offset
            show_hint = slot_idx == new_hint_slot
            is_compact_tool = _is_compact_tool_slot(slot)
            leading_gap = not (is_compact_tool and prev_was_compact_tool)
            self._compact_entry_starts.append(cut_entry + slot.source_start)
            self._compact_meta.append((slot.in_expanded_group, leading_gap, show_hint))
            self._items.append(target)
            block = self._build_block(slot_idx, width, frame)
            h = block.count(width)
            self._blocks.append(block)
            self._heights.append(h)
            self._starts.append(0)
            prev_was_compact_tool = is_compact_tool

        self._recompute_starts(min_changed)


@dataclass(frozen=True)
class _FoldPress:
    """The original fold target and selection row of a stationary press."""

    target: Entry | ToolGroup
    x: int
    y: int
    rect: Rect
    index: int


class TranscriptView(ScrollView):
    """Scrollable transcript with selectable rows and click-to-fold content.

    Shape, one blank row between entries::

        > inspect the project                   <- user prompt: U+276F flush left,
                                                   text under the composer caret
          ▾ Thinking  1.2 s                     <- reasoning row; ▸ collapsed,
            checking the renderer                  ▾ expanded, also while running
          x Read app.py  1.2 s v                <- tool row: glyph, what the call
              | import os                         did, duration, and U+25B8 when
                ...                               its bounded output can open
          Fixed parse.                          <- answer: parsed as Markdown

    Every row starts at the composer's caret column — the width of its ``\u203a ``
    prompt — so text never sits left of where the user types. A user prompt is
    the one exception: its own ``\u203a `` draws at column zero, flush with the
    edge like the composer's, and its text lands on that same shared margin.

    The last two rows are the same entry: a tool row collapses its output to
    `TOOL_PREVIEW_ROWS` unless it is expanded. A stationary primary click on a
    nonblank header or body row toggles a foldable entry on release. Selection,
    including double clicks and copying, belongs to ScrollView.
    """

    def __init__(
        self,
        transcript: Transcript,
        *,
        theme: Theme,
        wheel_speed: float = 1.0,
        back_badge: bool = True,
        on_scroll_above: Callable[[], None] | None = None,
        on_scroll_state_change: Callable[[], None] | None = None,
    ) -> None:
        """Scroll the transcript and keep its line source in sync with the theme.

        Args:
            transcript: Model rendered by this view.
            theme: Initial palette; ``render`` refreshes it from the live theme.
            wheel_speed: Rows one wheel event scrolls (``transcript.mouse_scroll_speed``).
        """
        self.transcript = transcript
        self.transcript_source = TranscriptSource(transcript, theme=theme, frame=lambda: transcript.frame)
        transcript._view_sources[self] = self.transcript_source
        super().__init__(
            self.transcript_source,
            follow_tail=True,
            selectable=True,
            wheel_speed=wheel_speed,
            cache_rows=True,
        )
        self._fold_press: _FoldPress | None = None
        self._back_badge = back_badge
        self._on_scroll_above = on_scroll_above
        self._on_scroll_state_change = on_scroll_state_change
        self._reflow_timer: asyncio.TimerHandle | None = None
        self._pending_anchor: tuple[Entry | ToolGroup, int] | None = None
        self._badge_hovered = False
        self._scrollbar_dragging = False
        self._scrollbar_drag_offset = 0
        self._pointer_cursor_active = False
        self._last_scrolled_up = False
        self._tool_edge_detent: _ToolEdgeDetent | None = None
        self._tool_edge_timer: asyncio.TimerHandle | None = None
        self._tool_frame_start: dict[int, int] = {}
        self._tool_wheel_owed: tuple[int, Literal["up", "down"], float] | None = None
        self._last_outer_scroll: tuple[float, Literal["up", "down"]] | None = None
        self._clock: Callable[[], float] = monotonic
        self._badge_cache: tuple[tuple[bool, bool, Rect], tuple[Rect, str] | None] | None = None
        self._badge_cells_cache: tuple[tuple[object, ...], list[Cell]] | None = None
        self._last_hover_key: tuple[int, int, int, Rect, int, bool, bool] | None = None

    def _presenting(self) -> bool:
        """Return whether a live runner is painting this view, enabling viewport-first lazy reflow."""
        app = self.app
        return app is not None and app.presenting

    def _schedule_reflow(self) -> None:
        """Schedule the next non-blocking background slice to resolve offscreen blocks."""
        if self._reflow_timer is not None or not self.transcript_source.has_unresolved:
            return
        if not self._presenting():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reflow_timer = loop.call_later(REFLOW_SLICE_DELAY, self._on_reflow_slice)

    def _cancel_reflow(self) -> None:
        """Cancel any pending background offscreen reflow timer."""
        timer, self._reflow_timer = self._reflow_timer, None
        if timer is not None:
            timer.cancel()

    def _clear_tool_edge(self, *, invalidate: bool = True) -> bool:
        """Cancel any pending edge-highlight fade timer and clear the active tool boundary highlight."""
        timer, self._tool_edge_timer = self._tool_edge_timer, None
        if timer is not None:
            timer.cancel()
        detent, self._tool_edge_detent = self._tool_edge_detent, None
        if detent is not None:
            changed = self.transcript.set_tool_scroll_edge(detent.entry_id, None)
            if changed and invalidate and self.app is not None:
                self.app.invalidate()
            return changed
        return False

    def _schedule_tool_edge_clear(self) -> None:
        """Schedule automatic fade-out for an expanded tool's top/bottom boundary highlight."""
        timer, self._tool_edge_timer = self._tool_edge_timer, None
        if timer is not None:
            timer.cancel()
        if not self._presenting():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._tool_edge_timer = loop.call_later(TOOL_EDGE_HIGHLIGHT_SECONDS, self._on_tool_edge_timeout)

    def _on_tool_edge_timeout(self) -> None:
        """Fade the tool edge highlight once the reader stops bumping against the boundary."""
        self._tool_edge_timer = None
        if not self._mounted:
            self._tool_edge_detent = None
            return
        self._clear_tool_edge(invalidate=True)

    def _handle_tool_wheel(self, target: ToolEntry, action: MouseAction, host: Host) -> bool:
        """Scroll an expanded tool viewport in place, with per-frame clamping and boundary detent."""
        presenter = self.transcript.presenters.for_entry(target)
        total_fn = getattr(presenter, "expanded_body_total", None)
        if not callable(total_fn):
            return False
        total_rows = int(total_fn(target, content_width(self.line_width), self.theme))
        max_scroll = max(0, total_rows - TOOL_EXPANDED_VIEWPORT)
        if max_scroll <= 0:
            return False
        direction: Literal["up", "down"] = "up" if action is MouseAction.SCROLL_UP else "down"
        edge: Literal["top", "bottom"] = "top" if direction == "up" else "bottom"
        now = self._clock()
        current = max(0, min(max_scroll, target.scroll_offset))

        # Respect wheel_speed with fractional accumulation (matching outer ScrollView) so trackpads
        # advance smoothly instead of leaping past lines.
        prev_owed = self._tool_wheel_owed
        owed = (
            prev_owed[2] if prev_owed is not None and prev_owed[0] == target.id and prev_owed[1] == direction else 0.0
        )
        owed += max(0.25, float(self.wheel_speed))
        rows = int(owed)
        self._tool_wheel_owed = (target.id, direction, owed - rows)
        if rows <= 0:
            return True

        step = -rows if direction == "up" else rows
        desired = max(0, min(max_scroll, current + step))

        # Clamp single-frame travel so batched trackpad bursts never jump past middle content
        # without painting it (strictly below 1/3 of TOOL_EXPANDED_VIEWPORT).
        frame_limit = max(1, min(6, TOOL_EXPANDED_VIEWPORT // 4))
        frame_start = self._tool_frame_start.setdefault(target.id, current)
        if direction == "down":
            next_offset = min(desired, frame_start + frame_limit)
        else:
            next_offset = max(desired, frame_start - frame_limit)

        # If we still have room to scroll in this direction but hit the per-frame travel cap,
        # absorb excess queued ticks in this frame without triggering edge detent or bubbling.
        if next_offset == current and desired != current:
            self._last_outer_scroll = None
            return True

        if next_offset != current:
            landed_edge: Literal["top", "bottom"] | None = (
                edge
                if (next_offset == 0 and direction == "up") or (next_offset == max_scroll and direction == "down")
                else None
            )
            if self._tool_edge_detent is not None and self._tool_edge_detent.entry_id != target.id:
                self._clear_tool_edge(invalidate=False)
            self.transcript.scroll_tool(target.id, next_offset, edge=landed_edge)
            if landed_edge is not None:
                self._tool_edge_detent = _ToolEdgeDetent(target.id, landed_edge, armed_at=now, last_hit_at=now, hits=0)
                self._schedule_tool_edge_clear()
            else:
                timer, self._tool_edge_timer = self._tool_edge_timer, None
                if timer is not None:
                    timer.cancel()
                self._tool_edge_detent = None
            self._last_outer_scroll = None
            host.invalidate()
            return True

        detent = self._tool_edge_detent
        active = (
            detent is not None
            and detent.entry_id == target.id
            and detent.edge == edge
            and (now - detent.last_hit_at) <= TOOL_EDGE_HIGHLIGHT_SECONDS
        )
        if not active:
            if self._last_outer_scroll is not None:
                last_at, last_dir = self._last_outer_scroll
                if last_dir == direction and (now - last_at) <= TOOL_OUTER_SCROLL_GRACE:
                    return False
            self._clear_tool_edge(invalidate=False)
            self._tool_edge_detent = _ToolEdgeDetent(target.id, edge, armed_at=now, last_hit_at=now, hits=1)
            self.transcript.scroll_tool(target.id, current, edge=edge)
            self._schedule_tool_edge_clear()
            host.invalidate()
            return True

        assert detent is not None
        if detent.hits == 0:
            detent.hits = 1
            detent.last_hit_at = now
            self.transcript.set_tool_scroll_edge(target.id, edge)
            self._schedule_tool_edge_clear()
            host.invalidate()
            return True

        paused_then_scrolled = (now - detent.last_hit_at) >= TOOL_EDGE_GESTURE_GAP
        pushed_past_detent = (
            now - detent.armed_at
        ) >= TOOL_EDGE_DETENT_SECONDS and detent.hits >= TOOL_EDGE_DETENT_TICKS
        if paused_then_scrolled or pushed_past_detent:
            self._clear_tool_edge(invalidate=False)
            self._last_outer_scroll = (now, direction)
            host.invalidate()
            return False

        detent.hits += 1
        detent.last_hit_at = now
        self.transcript.set_tool_scroll_edge(target.id, edge)
        self._schedule_tool_edge_clear()
        host.invalidate()
        return True

    def _on_reflow_slice(self) -> None:
        """Resolve a bounded slice of offscreen entries and keep the scrolled anchor steady."""
        self._reflow_timer = None
        if not self._mounted or not self._presenting() or not self.transcript_source.has_unresolved:
            return
        width = self.line_width
        more, delta = self.transcript_source.resolve_budget(
            width,
            budget_seconds=REFLOW_SLICE_BUDGET,
            anchor_line=self.top,
            follow_tail=self.follow_tail,
        )
        if not self.follow_tail and delta:
            self.top = max(0, self.top + delta)
        if more:
            self._schedule_reflow()

    def on_unmount(self) -> None:
        """Drop any pending background reflow so a closed view cannot wake the event loop."""
        self._cancel_reflow()
        self._clear_tool_edge(invalidate=False)
        self._pending_anchor = None
        if self._pointer_cursor_active:
            self._pointer_cursor_active = False
            if self.app is not None:
                self.app.set_pointer_shape(None)
        super().on_unmount()

    def set_transcript(self, transcript: Transcript) -> None:
        """Bind this view to another ``Transcript`` model, reusing its cached source if present."""
        self._fold_press = None
        self._cancel_reflow()
        self._clear_tool_edge(invalidate=False)
        self._last_outer_scroll = None
        self._pending_anchor = None
        self.transcript = transcript
        cached = transcript._view_sources.get(self)
        if isinstance(cached, TranscriptSource):
            cached.theme = self.transcript_source.theme
            source = cached
        else:
            source = TranscriptSource(transcript, theme=self.transcript_source.theme, frame=lambda: transcript.frame)
            transcript._view_sources[self] = source
        self.transcript_source = source
        self.set_source(self.transcript_source)

    def scroll_by(self, amount: int) -> None:
        if amount < 0 and self.top == 0 and self._on_scroll_above is not None:
            self._on_scroll_above()
        super().scroll_by(amount)

    def render(self, canvas: Canvas) -> None:
        """Refresh the source theme, resolve the visible viewport at the live width, then paint."""
        presenting = self._presenting()
        self.transcript_source.theme = self.theme
        self.transcript_source.lazy = presenting
        width = self.line_width
        if not self.rect.empty:
            anchor = self._pending_anchor
            self._pending_anchor = None
            if anchor is None and not self.follow_tail and self.transcript_source.width not in (0, width):
                anchor = self.transcript_source.anchor_at(self.top)
            adjusted_top = self.transcript_source.resolve_viewport(
                width,
                follow_tail=self.follow_tail,
                top=self.top,
                viewport_height=self.rect.height,
                anchor=anchor,
            )
            if not self.follow_tail and adjusted_top is not None:
                self.top = max(0, adjusted_top)
            if presenting and self.transcript_source.has_unresolved:
                self._schedule_reflow()
            elif not presenting:
                self._cancel_reflow()
        self._tool_frame_start.clear()
        if not self.rect.empty:
            self.transcript_source._sync_locked = True
        try:
            super().render(canvas)
            self._render_scrollbar(canvas)
            self._render_badge(canvas)
        finally:
            self.transcript_source._sync_locked = False

    @property
    def scrolled_up(self) -> bool:
        """Return whether the newest lines are out of view."""
        return not self.follow_tail

    def jump_to_message(self, direction: int) -> bool:
        """Scroll so a message addressed to this session is the first row: the one above the view, or the one below it.

        Both messages the reader sent and messages another session or an external sender sent to this session
        count; a message this session sent out does not. Going back, the target is the nearest message that begins
        above the first visible row, so pressing again walks back one message at a time; with none above, the view
        goes to the top of the conversation. Going forward, it is the nearest one that begins below the first row,
        and with none left the view goes back to the newest line and follows it again.

        Args:
            direction: ``-1`` for the previous message, ``1`` for the next.

        Returns:
            Whether the view moved, which is false only when there is nothing to move to.
        """
        starts = self.transcript_source.user_starts(self.line_width)
        if direction < 0:
            above = [start for start in starts if start < self.top]
            if not above:
                if self.top == 0:
                    return False
                self.scroll_to(0)
                return True
            self.scroll_to(above[-1])
            return True
        below = [start for start in starts if start > self.top]
        if below:
            self.scroll_to(below[0])
            return True
        if self.follow_tail:
            return False
        self.scroll_end()
        return True

    def _badge_layout(self) -> tuple[Rect, str] | None:
        """Return the rectangle and label of the return badge, stepping down cleanly on narrow viewports."""
        key = (self._back_badge, self.scrolled_up, self.rect)
        cached = self._badge_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        result: tuple[Rect, str] | None = None
        if self._back_badge and self.scrolled_up and not self.rect.empty:
            margin = right_margin(self.rect.width)
            available = self.rect.width - margin
            if available >= 3:
                for label in _BADGE_FALLBACKS:
                    width = display_width(BADGE_ARROW + label) + 2
                    if width <= available:
                        x = self.rect.x + self.rect.width - width - margin
                        result = (Rect(x, self.rect.bottom - 1, width, 1), label)
                        break
        self._badge_cache = (key, result)
        return result

    def badge_rect(self) -> Rect | None:
        """Return the cell rectangle of the return badge, or None while at the tail.

        The badge is anchored to the bottom-right corner with the same two-cell
        margin the header, the status bar, and the composer keep, so it lines up
        with the rest of the frame instead of the edge.
        """
        layout = self._badge_layout()
        return None if layout is None else layout[0]

    def _scrollbar_geometry(self) -> tuple[int, int, int, int] | None:
        """Return ``(x, thumb_top, thumb_size, total_rows)`` when the quiet scrolled-up scrollbar is visible."""
        if not self.scrolled_up or self.rect.empty or self.rect.height < 4 or self.rect.width < 20:
            return None
        if right_margin(self.rect.width) < 1:
            return None
        total = self.transcript_source.count(self.line_width)
        height = self.rect.height
        if total <= height:
            return None
        size = max(1, min(height - 1, round(height * height / total)))
        travel = height - size
        max_top = max(1, total - height)
        clamped_top = max(0, min(self.top, max_top))
        thumb_top = round(travel * clamped_top / max_top)
        return self.rect.right - 1, thumb_top, size, total

    def _render_scrollbar(self, canvas: Canvas) -> None:
        """Draw a whisper-quiet 1-cell scrollbar in the right margin while scrolled up."""
        geom = self._scrollbar_geometry()
        if geom is None:
            return
        x, thumb_top, thumb_size, _total = geom
        badge = self.badge_rect()
        badge_y = -1 if badge is None else badge.y
        track_style = Style(foreground=self.theme.hairline)
        thumb_style = Style(foreground=self.theme.accent if self._scrollbar_dragging else self.theme.subtle)
        rect_y = self.rect.y
        thumb_end = thumb_top + thumb_size
        if not canvas.uses_rust and canvas._cells is not None and 0 <= x < canvas.width:
            from zettcode.tui.render.canvas import _shared_cell, _with_background

            cells = canvas._cells
            row_uniform = canvas._row_uniform
            clean_from = canvas._row_clean_from
            height = canvas.height
            width = canvas.width
            x_next = x + 1
            track_cell_default = _shared_cell("\u2502", track_style)
            thumb_cell_default = _shared_cell("\u2503", thumb_style)
            for row in range(self.rect.height):
                y = rect_y + row
                if y == badge_y or not (0 <= y < height):
                    continue
                target_row = cells[y]
                if clean_from is None or x < clean_from[y]:
                    if target_row[x].continuation or (x_next < width and target_row[x_next].continuation):
                        canvas._clear_glyph_at(target_row, x)
                in_thumb = thumb_top <= row < thumb_end
                existing_bg = target_row[x].style.background
                if existing_bg is None:
                    target_row[x] = thumb_cell_default if in_thumb else track_cell_default
                elif in_thumb:
                    target_row[x] = _shared_cell("\u2503", _with_background(thumb_style, existing_bg))
                else:
                    target_row[x] = _shared_cell("\u2502", _with_background(track_style, existing_bg))
                if row_uniform is not None:
                    row_uniform[y] = False
                if clean_from is not None and x_next > clean_from[y]:
                    clean_from[y] = x_next
            return
        for row in range(self.rect.height):
            y = rect_y + row
            if y == badge_y:
                continue
            in_thumb = thumb_top <= row < thumb_end
            canvas.set_cell(x, y, "\u2503" if in_thumb else "\u2502", thumb_style if in_thumb else track_style)

    def _scroll_to_scrollbar_y(self, y: int) -> None:
        geom = self._scrollbar_geometry()
        if geom is None:
            return
        _x, _thumb_top, thumb_size, total = geom
        height = self.rect.height
        travel = max(1, height - thumb_size)
        local = max(0, min(travel, y - self.rect.y - self._scrollbar_drag_offset))
        max_top = max(0, total - height)
        target = round(max_top * local / travel)
        if target >= max_top:
            self.scroll_end()
        else:
            self.scroll_to(target)

    def _render_badge(self, canvas: Canvas) -> None:
        """Paint the return badge in the composer's raised-surface colours (highlighted on hover)."""
        layout = self._badge_layout()
        if layout is None:
            return
        rect, label = layout
        theme = self.theme
        bg = theme.selection if self._badge_hovered else theme.surface_alt
        x0 = rect.x
        y = rect.y
        x1 = min(canvas.width, x0 + rect.width)
        if not canvas.uses_rust and canvas._cells is not None and 0 <= y < canvas.height and 0 <= x0 < x1:
            key: tuple[object, ...] = (
                x1 - x0,
                label,
                self._badge_hovered,
                bg,
                theme.text,
                theme.muted,
                theme.accent_bright,
            )
            cached = self._badge_cells_cache
            cells = canvas._cells
            row = cells[y]
            if cached is not None and cached[0] == key:
                canvas.blit_cells(y, x0, cached[1])
                return
            spans = self._badge_spans(label, bg)
            canvas.draw_spans(x0, y, spans, max_width=rect.width)
            self._badge_cells_cache = (key, list(row[x0:x1]))
            return
        canvas.draw_spans(
            rect.x,
            rect.y,
            self._badge_spans(label, bg),
            max_width=rect.width,
        )

    def _badge_spans(self, label: str, bg: str) -> tuple[Span, ...]:
        """Build spans for the floating scroll-to-bottom badge with an accented ``Esc`` keycap."""
        theme = self.theme
        style = Style(foreground=theme.text, background=bg, bold=self._badge_hovered)
        arrow = Style(foreground=theme.accent_bright, background=bg, bold=True)
        if not label:
            return (Span(" ", style), Span(BADGE_ARROW, arrow), Span(" ", style))
        sep = f" {SEPARATOR} "
        if sep in label:
            head, _, tail = label.rpartition(sep)
            return (
                Span(" ", style),
                Span(BADGE_ARROW, arrow),
                Span(head, style),
                Span(sep, Style(foreground=theme.muted, background=bg)),
                Span(tail, arrow),
                Span(" ", style),
            )
        return (Span(" ", style), Span(BADGE_ARROW, arrow), Span(label, style), Span(" ", style))

    def _press_valid(self, press: _FoldPress) -> bool:
        """Keep the original target, but never fold a replacement with the same id."""
        if press.rect != self.rect:
            return False
        if isinstance(press.target, ToolGroup):
            return self.transcript.entry(press.target.group_id) is press.target.entries[0]
        return self.transcript.entry(press.target.id) is press.target

    def copy_selection(self, host: Host) -> bool:
        """Copy the transcript selection (or painted screen cells) through the active host."""
        selected = self.selected_text() or host.screen_selection_text()
        if not selected:
            return False
        host.copy(selected)
        self.clear_selection()
        host.clear_screen_selection()
        host.invalidate()
        return True

    def clear_selection(self) -> None:
        """Clearing a drag also cancels any fold it might have begun."""
        self._fold_press = None
        super().clear_selection()

    def on_resize(self, rect: Rect) -> None:
        """Cancel any pending fold press and remember the scrolled reading anchor across width changes."""
        self._fold_press = None
        new_width = max(1, rect.width)
        old_width = self.transcript_source.width
        if not self.follow_tail and self._pending_anchor is None and old_width not in (0, new_width):
            self._pending_anchor = self.transcript_source.anchor_at(self.top)
        if old_width not in (0, new_width):
            # Row-based selection indices lose meaning across a rewrap and would otherwise
            # force synchronous resolution of offscreen blocks inside ScrollView.render.
            if self.selection_bounds() is not None:
                self.clear_selection()
            self._cancel_reflow()
        elif old_width != new_width:
            self._cancel_reflow()
        super().on_resize(rect)

    def clear_hover(self, host: Host) -> None:
        """Reset badge hover and pointer shape when the pointer leaves the transcript."""
        self._last_hover_key = None
        changed = False
        if self._badge_hovered:
            self._badge_hovered = False
            changed = True
        if self._pointer_cursor_active:
            self._pointer_cursor_active = False
            host.set_pointer_shape(None)
        if changed:
            host.invalidate()

    def _sync_scroll_state(self) -> None:
        """Clear stale badge/pointer hover on returning to tail and notify hover-tracking owners."""
        scrolled = self.scrolled_up
        if not scrolled:
            self._last_hover_key = None
            self._badge_hovered = False
            if self._pointer_cursor_active:
                self._pointer_cursor_active = False
                if self.app is not None:
                    self.app.set_pointer_shape(None)
        if scrolled != self._last_scrolled_up:
            self._last_hover_key = None
            self._last_scrolled_up = scrolled
            if self._on_scroll_state_change is not None:
                self._on_scroll_state_change()

    def scroll_end(self) -> None:
        """Following the tail cancels a pending fold click."""
        self._fold_press = None
        self._pending_anchor = None
        super().scroll_end()
        self._sync_scroll_state()

    def scroll_to(self, index: int) -> None:
        """Scrolling cancels a click even if the viewport later returns."""
        self._fold_press = None
        self._pending_anchor = None
        super().scroll_to(index)
        self._sync_scroll_state()

    def handle(self, event, host: Host) -> bool:
        """Let selection finish before folding a stationary fold click."""
        press = self._fold_press
        if not isinstance(event, MouseEvent):
            self._fold_press = None
            self._scrollbar_dragging = False
            return super().handle(event, host)
        if self._scrollbar_dragging:
            if event.action is MouseAction.MOVE:
                self._scroll_to_scrollbar_y(event.y)
                host.invalidate()
                return True
            if event.action is MouseAction.UP:
                self._scrollbar_dragging = False
                host.invalidate()
                return True
        if event.action is MouseAction.MOVE and event.button == 3:
            if press is not None and (not self._press_valid(press) or (event.x, event.y) != (press.x, press.y)):
                self._fold_press = None
            hover_key = (
                event.x,
                event.y,
                self.top,
                self.rect,
                self.transcript.version,
                self.scrolled_up,
                self._back_badge,
            )
            if hover_key == self._last_hover_key and press is None:
                return super().handle(event, host)
            self._last_hover_key = hover_key
            badge = self.badge_rect()
            over_badge = badge is not None and badge.contains(event.x, event.y)
            if over_badge != self._badge_hovered:
                self._badge_hovered = over_badge
                host.invalidate()
            geom = self._scrollbar_geometry()
            over_bar = geom is not None and event.x == geom[0] and self.rect.y <= event.y < self.rect.bottom
            want_pointer = over_badge or over_bar
            if not want_pointer and self.rect.contains(event.x, event.y):
                index = self.top + event.y - self.rect.y
                target = self.transcript_source.target_at(index, self.line_width)
                want_pointer = isinstance(target, ToolGroup) or self.transcript.can_toggle(target)
            if want_pointer != self._pointer_cursor_active:
                self._pointer_cursor_active = want_pointer
                host.set_pointer_shape("pointer" if want_pointer else None)
            return super().handle(event, host)
        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN) and self.rect.contains(event.x, event.y):
            index = self.top + event.y - self.rect.y
            target = self.transcript_source.target_at(index, self.line_width)
            if isinstance(target, ToolEntry) and target.expanded and not target.running:
                if self._handle_tool_wheel(target, event.action, host):
                    return True
            if self._clear_tool_edge(invalidate=False):
                host.invalidate()
            self._last_outer_scroll = (self._clock(), "up" if event.action is MouseAction.SCROLL_UP else "down")
        if (
            event.action is MouseAction.SCROLL_UP
            and self.top == 0
            and self.rect.contains(event.x, event.y)
            and self._on_scroll_above is not None
        ):
            self._on_scroll_above()
        unmodified = not (event.shift or event.alt or event.control or event.meta)
        primary = event.button == 0 and unmodified
        primary_release = event.action is MouseAction.UP and event.button == 3 and unmodified
        if press is not None and (
            not self._press_valid(press)
            or not (primary or primary_release)
            or event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN)
            or (event.x, event.y) != (press.x, press.y)
        ):
            self._fold_press = None
        if event.action is MouseAction.DOWN:
            self._fold_press = None
            badge = self.badge_rect()
            if badge is not None and badge.contains(event.x, event.y):
                self._badge_hovered = False
                if self._pointer_cursor_active:
                    self._pointer_cursor_active = False
                    host.set_pointer_shape(None)
                self.scroll_end()
                host.invalidate()
                return True
            geom = self._scrollbar_geometry()
            if primary and geom is not None and event.x == geom[0] and self.rect.y <= event.y < self.rect.bottom:
                _x, thumb_top, thumb_size, _total = geom
                local_y = event.y - self.rect.y
                if thumb_top <= local_y < thumb_top + thumb_size:
                    self._scrollbar_drag_offset = local_y - thumb_top
                else:
                    self._scrollbar_drag_offset = thumb_size // 2
                    self._scroll_to_scrollbar_y(event.y)
                self._scrollbar_dragging = True
                host.invalidate()
                return True
            handled = super().handle(event, host)
            # Base DOWN selects the whole header on double-click; do not arm a second fold.
            if primary and self.rect.contains(event.x, event.y) and not self.has_selection():
                index = self.top + event.y - self.rect.y
                target = self.transcript_source.target_at(index, self.line_width)
                if isinstance(target, ToolGroup) or self.transcript.can_toggle(target):
                    assert target is not None
                    self._fold_press = _FoldPress(
                        target,
                        event.x,
                        event.y,
                        self.rect,
                        index,
                    )
            return handled
        press = self._fold_press
        if press is not None and event.action is MouseAction.MOVE:
            # A same-cell motion report is still stationary, even as rows stream.
            return True
        selection_event = event
        if press is not None and event.action is MouseAction.UP:
            # Selection is row-index based. An automatic tail shift must not
            # turn this stationary click into a drag to the newly visible row.
            selection_event = replace(event, y=self.rect.y + press.index - self.top)
        handled = super().handle(selection_event, host)
        if event.action is MouseAction.UP:
            self._fold_press = None
            if (
                press is not None
                and self._press_valid(press)
                and self.rect.contains(event.x, event.y)
                and not self.has_selection()
            ):
                toggled = (
                    self.transcript.expand_group(press.target.group_id)
                    if isinstance(press.target, ToolGroup)
                    else self.transcript.toggle(press.target.id)
                )
                if toggled:
                    self.clear_selection()
                    self._keep_click_at_cell(event.x, event.y)
                    host.invalidate()
                    return True
        return handled
