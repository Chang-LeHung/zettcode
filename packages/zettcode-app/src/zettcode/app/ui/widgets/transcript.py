"""The transcript view: a virtualized window over the conversation model.

The model itself lives in ``app.agent.transcript``, because that is what the
agent projector writes into; this module only turns it into lines and mouse
handling, so the dependency arrow points one way (ui reads agent).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.plugin_api.entries import Entry, EntryKind
from zettcode.plugin_api.presenters import Presenters
from zettcode.presenters.presenters import block_for
from zettcode.tui import (
    ARROW_DOWN,
    SEPARATOR,
    Canvas,
    Host,
    LineSource,
    MouseAction,
    MouseEvent,
    Rect,
    ScrollView,
    Span,
    Style,
    TextLine,
    Theme,
)
from zettcode.tui.render import display_width

#: Badge shown once the reader scrolls away from the newest line. It names the
#: shortcut so the mouse and the keyboard offer the same way back.
BADGE_ARROW = ARROW_DOWN
BADGE_LABEL = f" back to bottom {SEPARATOR} Esc"
BACK_TO_BOTTOM = BADGE_ARROW + BADGE_LABEL

#: The same jump keys in the live conversation and the read-only snapshot.
MESSAGE_JUMP_KEYS = {"alt_up": -1, "ctrl_up": -1, "alt_down": 1, "ctrl_down": 1}
MESSAGE_JUMP_HINT = "Alt/Ctrl+↑/↓ jump"


class TranscriptSource(LineSource):
    """LineSource over the transcript: every entry's block, stacked, rendered at most once.

    A *block* is one entry presented as rows (``presenters.block_for``); this stacks
    them into the single line source the scrolling view reads, remembering where each
    one starts so a line index finds its entry without walking the list.
    """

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
        self._presenters: Presenters | None = None
        self._starts: list[int] = []
        self._blocks: list[LineSource] = []
        self._count = 0
        self._entry_count = 0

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
        return self.transcript.entries[self._owner(index)]

    def entry_start(self, entry: Entry, width: int) -> int | None:
        """Return the first line of this entry if it is still in the transcript."""
        self._sync(width)
        return next((self._starts[i] for i, item in enumerate(self.transcript.entries) if item is entry), None)

    def content_at(self, index: int, width: int) -> Entry | None:
        """Return the owner of a nonblank row, whether it is a heading or body text."""
        entry = self.entry_at(index, width)
        return entry if entry is not None and self.line(index, width).text.strip() else None

    def user_starts(self, width: int) -> list[int]:
        """Return the line each message the reader sent begins on, in order.

        A side question is not one of them: it is answered apart from the conversation and is not something the
        reader would be looking for when they go back through what they asked.
        """
        self._sync(width)
        return [
            self._starts[position]
            for position, entry in enumerate(self.transcript.entries[: len(self._starts)])
            if entry.kind is EntryKind.USER and not getattr(entry, "side", False)
        ]

    def _owner(self, index: int) -> int:
        """Return the position of the block that owns a line.

        ``_starts`` holds the first line of every block, so the last start at or
        before ``index`` names it.
        """
        return min(max(0, bisect_right(self._starts, index) - 1), len(self._blocks) - 1)

    def _sync(self, width: int) -> None:
        """Rebuild the block boundaries when the width or the transcript changed.

        Only the entries the model marked dirty are re-measured. Streaming one
        answer dirties a single index, so a token lands in O(1) work instead of
        re-walking every entry ever written; a width, theme, or presenter change
        still rebuilds the whole list because it invalidates every block.
        """
        if (
            width == self._width
            and self.transcript.version == self._version
            and self._theme == self.theme
            and self._presenters is self.transcript.presenters
        ):
            return
        entries = self.transcript.entries
        rebuild_all = (
            width != self._width or self._theme != self.theme or self._presenters is not self.transcript.presenters
        )
        dirty = None if rebuild_all else self.transcript.take_dirty()
        if dirty is None:
            start = 0
        else:
            start = min(dirty, self._entry_count, len(entries))
        self._width = width
        self._version = self.transcript.version
        self._theme = self.theme
        self._presenters = self.transcript.presenters
        frame = self.frame()
        if start == 0:
            self._starts = []
            self._blocks = []
            total = 0
        else:
            total = self._starts[start] if start < len(self._starts) else self._count
            del self._starts[start:]
            del self._blocks[start:]
        for entry in entries[start:]:
            self._starts.append(total)
            block = block_for(entry, width, self.theme, frame, presenters=self.transcript.presenters)
            self._blocks.append(block)
            total += block.count(width)
        self._count = total
        self._entry_count = len(entries)


@dataclass(frozen=True)
class _FoldPress:
    """The original fold target and selection row of a stationary press."""

    entry: Entry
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
        super().__init__(self.transcript_source, follow_tail=True, selectable=True, wheel_speed=wheel_speed)
        self._fold_press: _FoldPress | None = None
        self._back_badge = back_badge
        self._on_scroll_above = on_scroll_above

    def scroll_by(self, amount: int) -> None:
        if amount < 0 and self.top == 0 and self._on_scroll_above is not None:
            self._on_scroll_above()
        super().scroll_by(amount)

    def render(self, canvas: Canvas) -> None:
        """Refresh the source theme, then float the return badge over the rows."""
        self.transcript_source.theme = self.theme
        super().render(canvas)
        self._render_badge(canvas)

    @property
    def scrolled_up(self) -> bool:
        """Return whether the newest lines are out of view."""
        return not self.follow_tail

    def jump_to_message(self, direction: int) -> bool:
        """Scroll so a message the reader sent is the first row: the one above the view, or the one below it.

        Going back, the target is the nearest message that begins above the first visible row, so pressing again
        walks back one message at a time; with none above, the view goes to the top of the conversation. Going
        forward, it is the nearest one that begins below the first row, and with none left the view goes back to
        the newest line and follows it again.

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

    def badge_rect(self) -> Rect | None:
        """Return the cell rectangle of the return badge, or None while at the tail.

        The badge is anchored to the bottom-right corner with the same two-cell
        margin the header, the status bar, and the composer keep, so it lines up
        with the rest of the frame instead of the edge.
        """
        if not self._back_badge or not self.scrolled_up or self.rect.empty:
            return None
        width = display_width(BACK_TO_BOTTOM) + 2
        if width > self.rect.width:
            return None
        x = max(self.rect.x, self.rect.x + self.rect.width - width - 2)
        return Rect(x, self.rect.bottom - 1, width, 1)

    def _render_badge(self, canvas: Canvas) -> None:
        """Paint the return badge in the composer's raised-surface colours."""
        rect = self.badge_rect()
        if rect is None:
            return
        style = Style(foreground=self.theme.text, background=self.theme.surface_alt)
        arrow = Style(foreground=self.theme.accent_bright, background=self.theme.surface_alt, bold=True)
        canvas.draw_spans(
            rect.x,
            rect.y,
            (
                Span(" ", style),
                Span(BADGE_ARROW, arrow),
                Span(BADGE_LABEL, style),
                Span(" ", style),
            ),
            max_width=rect.width,
        )

    def _press_valid(self, press: _FoldPress) -> bool:
        """Keep the original target, but never fold a replacement with the same id."""
        return press.rect == self.rect and self.transcript.entry(press.entry.id) is press.entry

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
        """A rewrap cancels a press even if the original size is restored."""
        self._fold_press = None
        super().on_resize(rect)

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
                entry = self.transcript_source.content_at(index, self.line_width)
                if self.transcript.can_toggle(entry):
                    self._fold_press = _FoldPress(
                        entry,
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
                and self.transcript.toggle(press.entry.id)
            ):
                self.clear_selection()
                self._keep_click_at_cell(event.x, event.y)
                host.invalidate()
                return True
        return handled
