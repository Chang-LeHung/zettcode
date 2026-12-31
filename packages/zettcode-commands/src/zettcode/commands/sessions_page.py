"""The bottom-panel list of recent sessions opened by ``/resume``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import NamedTuple

from zettcode.presenters.usage_charts import compact
from zettcode.sdk.external_session import ForegroundSessionInfo
from zettcode.sdk.harnesses import external_model_display
from zettcode.sdk.types import SessionInfo, SessionStatsInfo
from zettcode.tui import (
    ELLIPSIS,
    SEPARATOR,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    PasteEvent,
    Rect,
    Style,
    TextEvent,
    Theme,
    Widget,
)
from zettcode.tui.render import blend, display_width, wrap_words
from zettcode.tui.render.text import truncate
from zettcode.tui.widgets.chrome import EMPTY_VALUE, KeyHint, draw_key_footer, draw_rule, format_ago
from zettcode.tui.widgets.list import Part, draw_parts
from zettcode.tui.widgets.search_field import BOX_ROWS, draw_search
from zettcode.wording import UNTITLED_SESSION

#: Columns the marker takes at the left of a row, and the gap between the title and the figures, as the list lays them.
MARKER = 2
GAP = 2

#: The shortest a title is cut to before a column of figures is given up for it.
MIN_TITLE = 18

#: What a figure reads as when the session has none: a subagent's, or one the totals could not be read for.
NONE = EMPTY_VALUE

#: How much of its column's colour a heading takes, over the muted text colour.
HEADING_SHARE = 0.6

#: How much of the cached column's colour a share of nothing keeps; a share of everything keeps all of it.
CACHE_FLOOR = 0.4

#: The width the panel is built for before it has been laid out, so a page painted without a layout is complete.
DEFAULT_WIDTH = 120

#: Rows the page spends above the first session: top pad, title, search box, column heading, and rule.
HEADER_ROWS = 2 + BOX_ROWS + 2

#: What the search box says before anything is typed into it.
SEARCH_HINT = "search by title or id"

#: The keys line while nothing is typed; once a search narrows the list, Escape has a job before it can close.
KEYS = f"type to search {SEPARATOR} enter open {SEPARATOR} esc back"
SEARCHING_KEYS = f"enter open {SEPARATOR} esc clear"

_IDLE_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
    (("Type", "search"), ("\u2191 \u2193", "move"), ("Enter", "open"), ("Esc", "back")),
    (("Type", "search"), ("Enter", "open"), ("Esc", "back")),
    (("Enter", "open"), ("Esc", "back")),
)
_SEARCHING_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
    (("\u2191 \u2193", "move"), ("Enter", "open"), ("Esc", "clear")),
    (("Enter", "open"), ("Esc", "clear")),
)


def _session_label(session: SessionInfo) -> str:
    if isinstance(session, ForegroundSessionInfo):
        title, label = external_model_display(session.harness, session.model or "")
        return f"{title} {SEPARATOR} {label}"
    return session.title or UNTITLED_SESSION


def _plain(theme: Theme) -> str:
    """Return the colour of a column with nothing to say about itself: the readable secondary text."""
    return theme.subtle


class _Column(NamedTuple):
    """One column of figures: its heading, its cells, which side they line up on, and what colour they are.

    ``hue`` is the colour the column is known by, the one the same figure has on the ``/usage`` page; ``strength``
    is how much of it each cell takes, from ``0`` (the plain secondary colour) to ``1`` (all of it), or ``None``
    when every cell takes all of it. A cell with no figure is always the muted colour.
    """

    heading: str
    cells: tuple[str, ...]
    right: bool
    hue: Callable[[Theme], str] = _plain
    strength: tuple[float, ...] | None = None

    def colour(self, theme: Theme, index: int) -> str:
        """Return the colour of one cell."""
        if self.cells[index] == NONE:
            return theme.muted
        amount = 1.0 if self.strength is None else self.strength[index]
        return blend(theme.subtle, self.hue(theme), amount)

    def head_colour(self, theme: Theme) -> str:
        """Return the colour of the heading: the column's own, turned down so the figures stay the loudest."""
        return blend(theme.muted, self.hue(theme), HEADING_SHARE)

    @property
    def width(self) -> int:
        """Return the columns it takes: the widest of its heading and its cells."""
        return max(display_width(self.heading), *(display_width(cell) for cell in self.cells), 0)

    def cell(self, index: int) -> str:
        """Return one cell padded to the column's width."""
        text = self.cells[index]
        pad = " " * (self.width - display_width(text))
        return pad + text if self.right else text + pad

    def head(self) -> str:
        """Return the heading padded to the column's width."""
        pad = " " * (self.width - display_width(self.heading))
        return pad + self.heading if self.right else self.heading + pad


def _share(stats: SessionStatsInfo) -> str:
    """Return the cached share as a percent to two places, or a dash before any input or when it was not measured."""
    share = stats.cache_share
    return NONE if share is None else f"{share * 100:.2f}%"


class SessionsPage(ListPage):
    """Recent sessions as a selectable :class:`ListPage`, each with how big it is and what it cost.

    Shape::

        Sessions
        \u256d\u2500 Search \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256e
        \u2502 search by title or id                  \u2502
        \u2570\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256f
                                             Updated  Entries   Input  Output  Cached  ID
          \u25b8 1. Fix the parser crash          3m ago       41   12.3K    1.2K     87%  1a2b3c4d
            2. New session                    17h ago        3    3.9K       2     0%  9f8e7d6c   <- still unnamed
        type to search \u00b7 enter open \u00b7 esc back

    Entries are the message records the session's file holds; input and output are the tokens its model replies
    were charged for, the input counting what came from the provider's cache, and the cached share is that part
    of the input. A fork is not charged for the replies it copied, so it shows only what it spent after the fork
    (see :mod:`zettcode.engine.storage.ledger`). The heading over the figures is the page's subtitle, aligned
    with the column the list itself lays the figures in.

    Typing narrows the list as it goes: every character goes into the search box, Backspace takes one out, and a
    session stays only while the query appears in its title or its id, case folded, so a short id from this very
    panel finds the session again. The order is the store's, newest first, filtered rather than sorted; an empty
    box is the whole list in that order. The box and the list are one ring for the arrow keys: Up on the first row
    puts the caret in the box, Up in the box wraps to the last row, and Down in the box goes back to the first, so
    the box is reachable without a mouse. Typing fills the box from either stop, but the caret is drawn only in the
    box's own stop and while the terminal window has focus — the list keeps the keyboard until the reader asks for
    the box. Enter opens the highlighted row
    from either stop. Escape gives the list back to the page before it gives the page up: with something in the box
    it clears it, and a second press closes the panel.

    The rows are made for the width the page is given: when the panel is narrower than the title and every
    column need, the columns on the right are given up one at a time, last first, until the longest title has
    :data:`MIN_TITLE` columns (or all of it, when it is shorter), and only then is the title cut with an
    ellipsis. The ``Updated`` column is never given up. A session without a title reads as ``New session``, the
    same name the status line shows; the short id is what tells two of them apart. Rows commit the session id,
    which the shell turns into ``use_session``.

    Args:
        sessions: Metadata rows to show, newest first, as returned by the store.
        stats: Each session's totals by session id. A session without an entry shows dashes. ``None`` shows no
            figures at all, only the age and the id: what a store that could not be read gets.
        on_select: Receives the chosen session id.
        on_cancel: Called when the user presses Escape.
        now: Current time for the age column; tests inject it, everything else reads the clock so a long-open
            panel keeps counting.
    """

    def __init__(
        self,
        sessions: Sequence[SessionInfo],
        *,
        stats: Mapping[str, SessionStatsInfo] | None = None,
        on_select: Callable[[str], None],
        on_cancel: Callable[[], None],
        now: datetime | None = None,
    ) -> None:
        """Make the rows for a wide panel; they are made again when the page learns its width."""
        self._sessions = tuple(sessions)
        self._visible = self._sessions
        self._query = ""
        self._stats = None if stats is None else dict(stats)
        self._now = now
        self._built_for = DEFAULT_WIDTH
        self._head: tuple[int, Sequence[_Column]] = (0, ())
        self._stats_tasks: tuple[object, ...] = ()
        self._closed = False
        items = self.arrange(DEFAULT_WIDTH)
        super().__init__(
            items,
            title="Sessions",
            footer=KEYS,
            on_select=lambda item: on_select(str(item.value)),
            on_cancel=on_cancel,
        )

    def set_stats(self, stats: Mapping[str, SessionStatsInfo] | None) -> None:
        """Populate or update session token statistics in place without losing search or highlight."""
        if self._closed:
            return
        self._stats = None if stats is None else dict(stats)
        selected = self.list.selected
        top = self.list.top
        items = self.arrange(self._built_for)
        self.list.set_items(items)
        if 0 <= selected < len(items):
            self.list.selected = selected
        self.list.top = max(0, min(top, max(0, len(items) - max(1, self.list.rect.height))))
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def attach_stats_loader(self, *tasks: object) -> None:
        """Bind background stats-loading tasks so closing the panel cancels all of them."""
        self._stats_tasks = tuple(task for task in tasks if task is not None)

    def on_unmount(self) -> None:
        self._closed = True
        tasks, self._stats_tasks = self._stats_tasks, ()
        for task in tasks:
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()
        super().on_unmount()

    @property
    def query(self) -> str:
        """Return what is in the search box."""
        return self._query

    @property
    def heading(self) -> str:
        """Return the heading over the figures as one plain row: the columns' names at the widths they are drawn."""
        indent, shown = self._head
        return " " * indent + (" " * GAP).join(figures.head() for figures in shown)

    def matching(self, query: str) -> tuple[SessionInfo, ...]:
        """Return the sessions a query keeps, in the store's order: newest first, never sorted again.

        A query is read case folded, trimmed, and matched anywhere in the name a row shows or in the session id,
        so ``fix`` finds a title and ``1a2b`` finds the id printed on the row. A blank query keeps everything,
        which is the list the panel opened with.
        """
        wanted = query.strip().casefold()
        if not wanted:
            return self._sessions
        return tuple(
            session
            for session in self._sessions
            if wanted in _session_label(session).casefold() or wanted in session.id.casefold()
        )

    def search(self, text: str) -> None:
        """Add what was typed to the search box and make the rows again."""
        self._set_query(self._query + text)

    def _set_query(self, query: str) -> None:
        """Put a query in the box, narrow the list to it, and reset the highlight to the first match.

        A query of nothing but spaces is no query at all: the list shows everything and Escape closes the panel
        as it does from an empty box, rather than clearing an invisible character first. Spaces inside the box are
        kept as typed — ``fix parser`` has to be typable — and trimmed when the rows are matched.
        """
        if not query.strip():
            query = ""
        if query == self._query:
            return
        self._query = query
        self._visible = self.matching(query)
        items = self.arrange(self._built_for)
        self.list.set_items(items)
        self.footer = SEARCHING_KEYS if query else KEYS
        self.invalidate()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Take typing as a search before the list can see it, and make the box and the list one up/down cycle.

        Every character is a search term here, whichever of the two stops has the keyboard. The box is the stop
        above the list: Up on the first row puts the cursor in the box, Up in the box wraps to the last row, and
        Down in the box goes back to the first — so the search is reachable with the arrows and left the same way,
        without a click. Escape still clears the box before it gives the panel up.
        """
        if isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            self.search(event.text)
            return True
        if isinstance(event, PasteEvent) and not (event.alt or event.control or event.meta):
            self.search(" ".join(event.text.split()))
            return True
        if isinstance(event, KeyEvent) and not (event.alt or event.control or event.meta):
            if event.key == "backspace":
                self._set_query(self._query[:-1])
                return True
            if event.key == "escape" and self._query:
                self._set_query("")
                return True
            if self.focused:
                if event.key == "up":
                    self._leave_box(host, len(self.list.items) - 1)
                    return True
                if event.key == "down":
                    self._leave_box(host, 0)
                    return True
                if event.key == "enter":
                    # With no match there is no row to open, but the key still belongs to the panel: it must not
                    # fall through to the shell from a box that said it was taking Enter.
                    self.list.activate()
                    return True
            elif self.list.focused and self.list.items:
                if event.key == "up" and self.list.selected == 0:
                    self._enter_box(host)
                    return True
                if event.key == "down" and self.list.selected == len(self.list.items) - 1:
                    self._enter_box(host)
                    return True
        return super().capture_event(event, host)

    def _enter_box(self, host: Host | None) -> None:
        """Put the keyboard in the search box, keeping the row the list had highlighted."""
        if host is None:
            return
        host.focus(self)
        self.invalidate()

    def _leave_box(self, host: Host | None, index: int) -> None:
        """Hand the keyboard back to the list on one row, unless there is no host or no row to go to."""
        if host is None or not self.list.items:
            return
        self.list.select(index, notify=False)
        host.focus(self.list)
        self.invalidate()

    def columns(self) -> list[_Column]:
        """Return the columns of figures, most wanted first."""
        sessions = self._visible
        ages = tuple(format_ago(session.updated_at, now=self._now) for session in sessions)
        ids = tuple(session.id[:8] for session in sessions)
        age = _Column("Updated", ages, True)
        short = _Column("ID", ids, False, lambda theme: theme.muted)
        stats = self._stats
        if stats is None:
            return [age, short]
        rows = [stats.get(session.id) for session in sessions]

        def cells(pick: Callable[[SessionStatsInfo], str]) -> tuple[str, ...]:
            return tuple(NONE if row is None else pick(row) for row in rows)

        shares = tuple(0.0 if row is None else row.cache_share or 0.0 for row in rows)
        # A cache that did little is dimmer than one that did most of the work, so the column can be read down.
        weights = tuple(CACHE_FLOOR + (1 - CACHE_FLOOR) * share for share in shares)

        return [
            age,
            _Column("Entries", cells(lambda row: compact(row.entries)), True),
            _Column("Input", cells(lambda row: compact(row.input_tokens)), True, lambda theme: theme.accent),
            _Column("Output", cells(lambda row: compact(row.output_tokens)), True, lambda theme: theme.warning),
            _Column("Cached", cells(_share), True, lambda theme: theme.tools.subagent, weights),
            short,
        ]

    def arrange(self, width: int) -> list[ListItem]:
        """Return the rows for a list ``width`` columns wide and remember the heading that goes over them."""
        sessions = self._visible
        digits = len(str(len(sessions))) if sessions else 1
        titles = [f"{index:>{digits}}. {_session_label(session)}" for index, session in enumerate(sessions, 1)]
        widest = max((display_width(title) for title in titles), default=0)
        columns = self.columns()
        # Give up the columns on the right while the title would be cut below what is readable.
        keep = len(columns)
        while keep > 1 and self._room(width, columns[:keep]) < min(MIN_TITLE, widest):
            keep -= 1
        shown = columns[:keep]
        room = max(4, self._room(width, shown))
        titles = [
            title if display_width(title) <= room else truncate(title, room, ellipsis=ELLIPSIS) for title in titles
        ]
        column = max((display_width(title) for title in titles), default=0)
        items = [
            ListItem(
                session.id,
                title,
                (" " * GAP).join(figures.cell(index) for figures in shown),
                parts=self._figures(shown, index),
            )
            for index, (session, title) in enumerate(zip(sessions, titles, strict=True))
        ]
        self._head = (MARKER + column + GAP, shown)
        return items

    @staticmethod
    def _figures(shown: Sequence[_Column], index: int) -> Callable[[Theme], list[Part]]:
        """Return a row's figures as coloured pieces, each column in its own hue and the gaps between them bare."""

        def parts(theme: Theme) -> list[Part]:
            pieces: list[Part] = []
            for position, figures in enumerate(shown):
                if position:
                    pieces.append((" " * GAP, None))
                pieces.append((figures.cell(index), figures.colour(theme, index)))
            return pieces

        return parts

    def _heading_parts(self, theme: Theme, *, indent: int | None = None) -> list[Part]:
        """Return the heading over the figures with each heading word in the hue of the column under it."""
        base_indent, shown = self._head
        actual_indent = base_indent if indent is None else indent
        pieces: list[Part] = [(" " * actual_indent, None)]
        for position, figures in enumerate(shown):
            if position:
                pieces.append((" " * GAP, None))
            pieces.append((figures.head(), figures.head_colour(theme)))
        return pieces

    def _expanded_column(self, room: int) -> int:
        """Return the rendered label column width, right-aligning figures to the panel edge on wide screens."""
        _, shown = self._head
        natural = max((display_width(item.label) for item in self.list.items), default=0)
        if not shown or not self.list.items:
            return natural
        figures_w = sum(col.width for col in shown) + GAP * max(0, len(shown) - 1)
        return max(natural, room - MARKER - GAP - figures_w)

    def _detail_lines(self, room: int) -> list[str]:
        """Return full selected-session details when its title was truncated or any figure column was dropped."""
        if not self._visible or not self.list.items or room < 18 or self.rect.height < HEADER_ROWS + 6:
            return []
        idx = self.list.selected
        if not 0 <= idx < len(self._visible):
            return []
        session = self._visible[idx]
        item = self.list.items[idx]
        title_truncated = item.label.endswith(ELLIPSIS)
        _, shown = self._head
        all_cols = self.columns()
        dropped_cols = len(shown) < len(all_cols)
        if not (title_truncated or dropped_cols):
            return []
        parts: list[str] = [_session_label(session)]
        metrics: list[str] = []
        if dropped_cols:
            metrics.append(format_ago(session.updated_at, now=self._now))
            if self._stats is not None:
                row = self._stats.get(session.id)
                if row is not None:
                    metrics.append(f"{compact(row.entries)} entries")
                    metrics.append(f"in {compact(row.input_tokens)}")
                    metrics.append(f"out {compact(row.output_tokens)}")
                    metrics.append(f"cached {_share(row)}")
            metrics.append(f"id {session.id[:8]}")
        free_rows = max(0, self.rect.height - HEADER_ROWS - 2 - len(self.list.items))
        max_lines = min(5, 2 + free_rows) if self.rect.height >= HEADER_ROWS + 8 else 1
        if metrics and title_truncated and max_lines >= 2:
            title_lines = wrap_words(parts[0], room)
            metric_lines = wrap_words(f" {SEPARATOR} ".join(metrics), room)
            if len(title_lines) + len(metric_lines) <= max_lines:
                return [*title_lines, *metric_lines]
            kept_metrics = metric_lines[: max(1, max_lines - 1)]
            if len(metric_lines) > len(kept_metrics):
                kept_metrics[-1] = truncate(" ".join(metric_lines[len(kept_metrics) - 1 :]), room, ellipsis=ELLIPSIS)
            title_cap = max(1, max_lines - len(kept_metrics))
            kept_title = title_lines[:title_cap]
            if len(title_lines) > title_cap:
                kept_title[-1] = truncate(" ".join(title_lines[title_cap - 1 :]), room, ellipsis=ELLIPSIS)
            return [*kept_title, *kept_metrics][:max_lines]
        text = f" {SEPARATOR} ".join([*parts, *metrics])
        wrapped = wrap_words(text, room)
        if len(wrapped) > max_lines:
            return [*wrapped[: max_lines - 1], truncate(" ".join(wrapped[max_lines - 1 :]), room, ellipsis=ELLIPSIS)]
        return wrapped

    def _list_geometry(self, rect: Rect) -> tuple[int, list[str], bool]:
        """Return ``(list_rows, detail_lines, has_bottom_rule)`` consistently for both layout and render."""
        room = max(0, rect.width - 4)
        bottom = rect.bottom - 1
        rule_y = rect.y + HEADER_ROWS - 1
        has_bottom_rule = rect.height >= HEADER_ROWS + 4 and bottom - 1 > rule_y
        detail_lines = self._detail_lines(room)
        list_avail = (bottom - (1 if has_bottom_rule else 0)) - (rule_y + 1)
        if detail_lines and list_avail <= len(detail_lines) + 1:
            detail_lines = []
        list_rows = max(0, list_avail - len(detail_lines))
        return list_rows, detail_lines, has_bottom_rule

    @staticmethod
    def _room(width: int, columns: Sequence[_Column]) -> int:
        """Return the columns a title may take beside these columns of figures in a list ``width`` wide."""
        figures = sum(figure.width for figure in columns) + GAP * max(0, len(columns) - 1)
        return width - MARKER - GAP - figures

    def layout(self, rect: Rect) -> None:
        """Make the rows again when the width has changed since they were made, keeping the highlighted one.

        The list starts under the title, the boxed search field and the heading, which no longer fits a
        :class:`ListPage`'s three-row frame; the rows below are bounded so the keys keep the bottom row.
        """
        width = max(0, rect.width - 4)
        if width != self._built_for:
            self._built_for = width
            items = self.arrange(width)
            selected = max(0, self.list.selected)
            self.list.set_items(items)
            self.list.select(selected, notify=False)
        Widget.layout(self, rect)
        list_rows, _, _ = self._list_geometry(rect)
        self.list.layout(Rect(rect.x + 2, rect.y + HEADER_ROWS, max(0, rect.width - 4), list_rows))

    def render(self, canvas: Canvas) -> None:
        """Fill the page, then draw what fits of the title, count, box, heading, rule, rows, and keys."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        room = max(0, self.rect.width - 4)
        x = self.rect.x + 2
        heading = Style(foreground=theme.text, background=surface, bold=True)
        hint = Style(foreground=theme.muted, background=surface)
        bottom = self.rect.bottom - 1
        if self.rect.y + 1 < bottom:
            canvas.draw_text(x, self.rect.y + 1, self.title, heading, max_width=room)
            total = len(self._sessions)
            shown = len(self._visible)
            if self._query:
                count_text = f"{shown} of {total}"
                count_style = Style(
                    foreground=theme.accent_bright if shown else theme.warning,
                    background=surface,
                    bold=True,
                )
            else:
                count_text = f"{total} {'session' if total == 1 else 'sessions'}"
                count_style = hint
            count_w = display_width(count_text)
            if display_width(self.title) + 2 + count_w <= room:
                canvas.draw_text(x + room - count_w, self.rect.y + 1, count_text, count_style, max_width=count_w)
        if self.rect.y + 2 + BOX_ROWS - 1 < bottom:
            self._paint_search(canvas, x, self.rect.y + 2, room)
        render_col = self._expanded_column(room)
        heading_indent = MARKER + render_col + GAP if self.list.items else self._head[0]
        heading_y = self.rect.y + 2 + BOX_ROWS
        if heading_y < bottom:
            draw_parts(canvas, x, heading_y, self._heading_parts(theme, indent=heading_indent), hint, max_width=room)
            if heading_indent >= MARKER + display_width("Session") + 2 and self.list.items:
                canvas.draw_text(
                    x + MARKER,
                    heading_y,
                    "Session",
                    Style(foreground=theme.subtle, background=surface, bold=True),
                    max_width=heading_indent - MARKER - 1,
                )
        rule_y = heading_y + 1
        if rule_y < bottom:
            draw_rule(canvas, theme, x, rule_y, room, background=surface)
        list_rows, detail_lines, has_bottom_rule = self._list_geometry(self.rect)
        self.list.layout(Rect(x, rule_y + 1, room, list_rows))
        if self.list.items:
            self.list.render_rows(canvas, self.list.items, column=render_col)
        elif self._query and rule_y + 1 < bottom:
            canvas.draw_text(x, rule_y + 1, self._no_match(), hint, max_width=room)
        if detail_lines:
            detail_y = bottom - (1 if has_bottom_rule else 0) - len(detail_lines)
            detail_style = Style(foreground=theme.subtle, background=surface)
            for idx, line in enumerate(detail_lines):
                canvas.draw_text(x, detail_y + idx, truncate(line, room), detail_style, max_width=room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, bottom - 1, room, background=surface)
            if len(self.list.items) > list_rows > 0:
                shown_end = min(len(self.list.items), self.list.top + list_rows)
                pos_tag = f" {self.list.top + 1}-{shown_end}/{len(self.list.items)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        bottom - 1,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
        draw_key_footer(
            canvas,
            theme,
            x,
            bottom,
            room,
            _SEARCHING_FOOTER if self._query else _IDLE_FOOTER,
            background=surface,
        )

    def _paint_search(self, canvas: Canvas, x: int, y: int, room: int) -> None:
        """Draw the rounded box, its label, and the query — or what the box is for while it is empty.

        The box is :mod:`~zettcode.tui.widgets.search_field`'s: the same one ``/plugins`` draws, so the two pages
        that narrow a list by typing are one field, and the caret is drawn only while the box has the keys and the
        terminal window has focus.
        """
        draw_search(
            canvas,
            self.theme,
            x,
            y,
            room,
            self._query,
            hint=SEARCH_HINT,
            active=self.focused and (self.app is None or self.app.window_focused),
        )

    def _no_match(self) -> str:
        """Return the line a search with no matches leaves in place of the rows."""
        return f"No session matches \u201c{self._query.strip()}\u201d"
