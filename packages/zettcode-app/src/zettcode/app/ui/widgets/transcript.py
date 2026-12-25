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

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.plugin_api.entries import Entry, EntryKind, RelayEntry, ToolEntry
from zettcode.plugin_api.presenters import Presenters, ToolDisplayMode, right_margin
from zettcode.presenters.groups import (
    StripLeadingBlank,
    ToolGroup,
    WithTrailingHint,
    project_compact_entries,
    tool_group_block,
)
from zettcode.presenters.presenters import block_for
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
from zettcode.tui.render import display_width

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

#: The same jump keys in the live conversation and the read-only snapshot.
MESSAGE_JUMP_KEYS = {"alt_up": -1, "ctrl_up": -1, "alt_down": 1, "ctrl_down": 1}
MESSAGE_JUMP_HINT = "Alt/Ctrl+↑/↓ jump"

#: Seconds the transcript waits after the last interactive width change before rewrapping every block.
#: Each sidebar `[`/`]` step or divider drag changes the transcript width, and a full rewrap of a long
#: conversation costs far more than a frame. The view keeps painting its settled width while steps are
#: arriving and rebuilds once when the user stops; headless renders and the first layout are immediate.
RESIZE_SETTLE_SECONDS = 0.12


@dataclass(slots=True)
class _WidthLayout:
    """One complete block layout of a transcript at a width, kept for a width toggle.

    Toggling a sidebar changes the transcript width and therefore rewraps every block; keeping the
    outgoing width's layout lets the toggle back restore it instead of rebuilding a long
    conversation twice. Only layouts whose version, theme, icons and presenters still match the
    transcript are ever restored.
    """

    width: int
    version: int
    theme: Theme
    icons: IconSet
    presenters: Presenters
    starts: list[int]
    blocks: list[LineSource]
    items: list[Entry | ToolGroup]
    count: int
    entry_count: int


class TranscriptSource(LineSource):
    """LineSource over the transcript: every entry's block, stacked, rendered at most once.

    A *block* is one entry presented as rows (``presenters.block_for``); this stacks
    them into the single line source the scrolling view reads, remembering where each
    one starts so a line index finds its entry without walking the list.
    """

    #: How many alternate-width layouts are kept so a sidebar toggle rewraps back from the cache.
    #: A few steps back is enough to cover toggling the sidebar/right panel in sequence; the lists hold
    #: references to the blocks, not rendered lines, so the bound stays cheap.
    _CACHED_WIDTHS = 3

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
        self._width = 0
        self._version = -1
        self._theme: Theme | None = None
        self._icons: IconSet | None = None
        self._presenters: Presenters | None = None
        self._detailed_presenters: Presenters | None = None
        self._starts: list[int] = []
        self._blocks: list[LineSource] = []
        self._items: list[Entry | ToolGroup] = []
        self._count = 0
        self._entry_count = 0
        self._width_layouts: dict[int, _WidthLayout] = {}

    def count(self, width: int) -> int:
        """Return how many terminal lines the transcript occupies at ``width``."""
        self._sync(width)
        return self._count

    def line(self, index: int, width: int) -> TextLine:
        """Return one rendered line, resolving its owning entry block first."""
        self._sync(width)
        if not self._blocks:
            return TextLine()
        position = self._owner(index)
        return self._blocks[position].line(index - self._starts[position], width)

    def entry_at(self, index: int, width: int) -> Entry | None:
        """Return the entry that owns a rendered line, for hit testing."""
        self._sync(width)
        if not 0 <= index < self._count:
            return None
        owner = self._items[self._owner(index)]
        return owner.entries[0] if isinstance(owner, ToolGroup) else owner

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
        before ``index`` names it.
        """
        return min(max(0, bisect_right(self._starts, index) - 1), len(self._blocks) - 1)

    def _stash_layout(self, icons: IconSet) -> None:
        """Keep the current layout under its width when it still matches the transcript.

        Called just before the current layout is replaced by a rebuild or another width's restored
        layout, so a width toggle can come back to it without rewrapping every block again.
        """
        theme = self._theme
        if (
            self._width <= 0
            or self._version != self.transcript.version
            or theme is None
            or theme != self.theme
            or self._icons is not icons
            or self._presenters is not self.transcript.presenters
        ):
            return
        self._width_layouts[self._width] = _WidthLayout(
            width=self._width,
            version=self._version,
            theme=theme,
            icons=icons,
            presenters=self._presenters,
            starts=self._starts,
            blocks=self._blocks,
            items=self._items,
            count=self._count,
            entry_count=self._entry_count,
        )
        while len(self._width_layouts) > self._CACHED_WIDTHS:
            self._width_layouts.pop(next(iter(self._width_layouts)))

    def _sync(self, width: int) -> None:
        """Rebuild the block boundaries when the width or the transcript changed.

        Only the entries the model marked dirty are re-measured. Streaming one
        answer dirties a single index, so a token lands in O(1) work instead of
        re-walking every entry ever written; a width, theme, icon, or presenter
        change still rebuilds the whole list because it invalidates every block.

        A pure width change (opening or closing a sidebar) restores the layout this width had
        before when it is still current — same transcript version, theme, icons and presenters —
        so toggling the sidebar does not rewrap a long conversation twice.
        """
        icons = current_icons()
        if (
            width == self._width
            and self.transcript.version == self._version
            and self._theme == self.theme
            and self._icons is icons
            and self._presenters is self.transcript.presenters
        ):
            return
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
            ):
                del self._width_layouts[cached_width]
        restore = self._width_layouts.pop(width, None) if width != self._width else None
        if restore is not None:
            self._stash_layout(icons)
            self._starts = restore.starts
            self._blocks = restore.blocks
            self._items = restore.items
            self._count = restore.count
            self._entry_count = restore.entry_count
            self._width = width
            self._version = restore.version
            self._theme = restore.theme
            self._icons = icons
            self._presenters = restore.presenters
            # The restored layout already reflects every entry change up to its version.
            self.transcript.take_dirty()
            return
        self._stash_layout(icons)
        rebuild_all = (
            compact
            or width != self._width
            or self._theme != theme
            or self._icons is not icons
            or self._presenters is not presenters
        )
        dirty = None if rebuild_all else self.transcript.take_dirty()
        if compact:
            # Consume the dirty marker so subsequent detailed switches start clean.
            self.transcript.take_dirty()
        start = 0 if dirty is None else min(dirty, self._entry_count, len(entries))
        self._width = width
        self._version = version
        self._theme = theme
        self._icons = icons
        self._presenters = presenters
        frame = self.frame()
        if compact:
            self._sync_compact(entries, width, frame)
            self._entry_count = len(entries)
            return
        if start == 0:
            self._starts = []
            self._blocks = []
            self._items = []
            total = 0
        else:
            total = self._starts[start] if start < len(self._starts) else self._count
            del self._starts[start:]
            del self._blocks[start:]
            del self._items[start:]
        for entry in entries[start:]:
            self._starts.append(total)
            block = block_for(entry, width, self.theme, frame, presenters=self.transcript.presenters)
            self._blocks.append(block)
            self._items.append(entry)
            total += block.count(width)
        self._count = total
        self._entry_count = len(entries)

    def _sync_compact(self, entries: list[Entry], width: int, frame: int) -> None:
        """Rebuild the virtualized blocks with consecutive tool runs grouped into single-line summaries."""
        projected = project_compact_entries(entries, expanded_groups=self.transcript.expanded_groups)
        last_hint_index = -1
        for idx in range(len(projected) - 1, -1, -1):
            slot = projected[idx]
            target = slot.target
            if isinstance(target, ToolGroup) or (
                isinstance(target, ToolEntry)
                and not slot.in_expanded_group
                and not target.expanded
                and (target.foldable or target.running)
            ):
                last_hint_index = idx
                break

        detailed = self._detailed_presenters or self.transcript.presenters.with_tool_display(ToolDisplayMode.DETAILED)
        self._starts = []
        self._blocks = []
        self._items = []
        total = 0
        prev_was_compact_tool = False
        for idx, slot in enumerate(projected):
            target = slot.target
            show_hint = idx == last_hint_index
            is_compact_tool = isinstance(target, ToolGroup) or (
                isinstance(target, ToolEntry) and not slot.in_expanded_group and not target.expanded
            )
            leading_gap = not (is_compact_tool and prev_was_compact_tool)
            if isinstance(target, ToolGroup):
                block = tool_group_block(target, width, self.theme, leading_gap=leading_gap, show_hint=show_hint)
            elif isinstance(target, ToolEntry) and slot.in_expanded_group:
                block = block_for(target, width, self.theme, frame, presenters=detailed)
            else:
                block = block_for(target, width, self.theme, frame, presenters=self.transcript.presenters)
                if is_compact_tool and not leading_gap:
                    block = StripLeadingBlank(block)
                if show_hint and isinstance(target, ToolEntry):
                    block = WithTrailingHint(block, self.theme)
            self._starts.append(total)
            self._blocks.append(block)
            self._items.append(target)
            total += block.count(width)
            prev_was_compact_tool = is_compact_tool
        self._count = total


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
    ) -> None:
        """Scroll the transcript and keep its line source in sync with the theme.

        Args:
            transcript: Model rendered by this view.
            theme: Initial palette; ``render`` refreshes it from the live theme.
            wheel_speed: Rows one wheel event scrolls (``transcript.mouse_scroll_speed``).
        """
        self.transcript = transcript
        self.transcript_source = TranscriptSource(transcript, theme=theme, frame=lambda: transcript.frame)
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
        #: Width whose layout is currently shown; the outgoing width is kept while an interactive resize settles.
        self._settled_width = 0
        #: Width the last layout step asked for while the settle timer is pending, or None when settled.
        self._pending_width: int | None = None
        self._resize_timer: asyncio.TimerHandle | None = None

    @property
    def line_width(self) -> int:
        """Return the width lines are wrapped to, holding the settled width while an interactive resize settles.

        The sidebar, right panel and terminal can change the viewport every keypress or drag step. Rewrapping
        every block is far more expensive than painting a frame, so while a resize is pending the view keeps
        serving its previous layout (the renderer clips it to the new viewport) and switches to the final width
        once the steps stop.
        """
        if self._pending_width is not None and self._settled_width > 0:
            return self._settled_width
        return max(1, self.rect.width)

    def _presenting(self) -> bool:
        """Return whether a live runner is painting this view, so a resize may defer its rewrap."""
        app = self.app
        return app is not None and app.presenting

    def _note_width(self, width: int) -> None:
        """Record a layout width, settling now or scheduling one rewrap after the steps stop."""
        if self._settled_width == 0 or not self._presenting():
            self._cancel_resize_settle()
            self._pending_width = None
            self._settled_width = width
            return
        if self._pending_width is None:
            if width == self._settled_width:
                return
            self._pending_width = width
        elif width == self._settled_width:
            # The divider came back to the settled width: the layout already on screen is correct.
            self._cancel_resize_settle()
            self._pending_width = None
            return
        elif width == self._pending_width:
            return
        else:
            self._pending_width = width
        self._schedule_resize_settle()

    def _schedule_resize_settle(self) -> None:
        """Restart the quiet-period timer that switches to the final width."""
        self._cancel_resize_settle()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No event loop (static renders and headless callers): there can be no further steps to merge.
            self._settle_resize()
            return
        self._resize_timer = loop.call_later(RESIZE_SETTLE_SECONDS, self._on_resize_settle_timer)

    def _on_resize_settle_timer(self) -> None:
        """Switch to the width the resize stopped at, or settle immediately if painting ended."""
        self._resize_timer = None
        self._settle_resize()

    def _cancel_resize_settle(self) -> None:
        timer, self._resize_timer = self._resize_timer, None
        if timer is not None:
            timer.cancel()

    def _settle_resize(self, *, repaint: bool = True) -> None:
        """Adopt the current viewport width and repaint the blocks wrapped for it."""
        self._cancel_resize_settle()
        self._pending_width = None
        previous, self._settled_width = self._settled_width, max(1, self.rect.width)
        if self._settled_width == previous or not repaint:
            return
        self.invalidate()
        app = self.app
        if app is not None and self._mounted:
            app.invalidate()

    def on_unmount(self) -> None:
        """Drop any pending rewrap so a closed view cannot wake the frame loop."""
        self._cancel_resize_settle()
        self._pending_width = None
        self._settled_width = 0
        super().on_unmount()

    def set_transcript(self, transcript: Transcript) -> None:
        """Bind this view to another ``Transcript`` model without rebuilding the widget."""
        self._fold_press = None
        self.transcript = transcript
        self.transcript_source = TranscriptSource(
            transcript, theme=self.transcript_source.theme, frame=lambda: transcript.frame
        )
        self.set_source(self.transcript_source)

    def scroll_by(self, amount: int) -> None:
        if amount < 0 and self.top == 0 and self._on_scroll_above is not None:
            self._on_scroll_above()
        super().scroll_by(amount)

    def render(self, canvas: Canvas) -> None:
        """Refresh the source theme, settle a deferred width if painting stopped, then float the return badge."""
        if self._pending_width is not None and not self._presenting():
            # This frame already paints the new width, so settle without asking for another frame.
            self._settle_resize(repaint=False)
        self.transcript_source.theme = self.theme
        super().render(canvas)
        self._render_badge(canvas)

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
        if not self._back_badge or not self.scrolled_up or self.rect.empty:
            return None
        margin = right_margin(self.rect.width)
        available = self.rect.width - margin
        if available < 3:
            return None
        for label in _BADGE_FALLBACKS:
            width = display_width(BADGE_ARROW + label) + 2
            if width <= available:
                x = self.rect.x + self.rect.width - width - margin
                return Rect(x, self.rect.bottom - 1, width, 1), label
        return None

    def badge_rect(self) -> Rect | None:
        """Return the cell rectangle of the return badge, or None while at the tail.

        The badge is anchored to the bottom-right corner with the same two-cell
        margin the header, the status bar, and the composer keep, so it lines up
        with the rest of the frame instead of the edge.
        """
        layout = self._badge_layout()
        return None if layout is None else layout[0]

    def _render_badge(self, canvas: Canvas) -> None:
        """Paint the return badge in the composer's raised-surface colours."""
        layout = self._badge_layout()
        if layout is None:
            return
        rect, label = layout
        style = Style(foreground=self.theme.text, background=self.theme.surface_alt)
        arrow = Style(foreground=self.theme.accent_bright, background=self.theme.surface_alt, bold=True)
        spans = (
            (Span(" ", style), Span(BADGE_ARROW, arrow), Span(label, style), Span(" ", style))
            if label
            else (Span(" ", style), Span(BADGE_ARROW, arrow), Span(" ", style))
        )
        canvas.draw_spans(
            rect.x,
            rect.y,
            spans,
            max_width=rect.width,
        )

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
        """A rewrap cancels a press even if the original size is restored, and coalesces interactive widths."""
        self._fold_press = None
        super().on_resize(rect)
        self._note_width(max(1, rect.width))

    def scroll_end(self) -> None:
        """Following the tail cancels a pending fold click."""
        self._fold_press = None
        super().scroll_end()

    def scroll_to(self, index: int) -> None:
        """Scrolling cancels a click even if the viewport later returns."""
        self._fold_press = None
        super().scroll_to(index)

    def handle(self, event, host: Host) -> bool:
        """Let selection finish before folding a stationary fold click."""
        press = self._fold_press
        if not isinstance(event, MouseEvent):
            self._fold_press = None
            return super().handle(event, host)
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
                self.scroll_end()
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
