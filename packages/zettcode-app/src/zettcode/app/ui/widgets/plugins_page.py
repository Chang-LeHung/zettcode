"""The page ``/plugins`` opens: every plugin there is, and a switch for each one that can have one.

Which rows have a switch is not this page's decision: the engine's catalog works it out (a plugin the program
requires has none; the others do, unless a line of the configuration holds them), so the editor's panel and this one
cannot disagree. What a switch writes is a promise about
the *next* start — the file is read once, when a process starts — and this one keeps what it already loaded.

The page draws the rows it can switch first and the ones nothing here can move — a plugin the configuration file
holds, or one the program cannot run without — after them, so the list a reader can act on is the top of the list.
Every row carries its number, and typing narrows the list to the plugins whose name, distribution or description holds
what was typed, so a reader who knows roughly what a plugin adds finds it without scrolling: the number, the setting
and the switch beside it are the same as they were.

Nothing here imports the engine: a row is the few facts the page draws, and the command that opens it fills them in.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic

from zettcode.plugin_api.panels import pressed
from zettcode.plugin_api.switch import SWITCH_WIDTH, Rail, draw_switch
from zettcode.tui import (
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Span,
    TextEvent,
    Widget,
)
from zettcode.tui.render import Style, blend, display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import KeyHint, accent_ink, draw_key_footer, draw_rule

from .search_field import BOX_ROWS, draw_search

#: Rows above the list in the full layout: the top margin, title, search box, column heading, and the rule under it.
HEADER_ROWS = 2 + BOX_ROWS + 2

#: The first row of the list, counted from the top of the page: under the title, the search box, the heading and rule.
LIST_TOP = HEADER_ROWS

#: What a row without a switch says in the switch column, when the configuration file holds the switch.
OFF_IN_CONFIG = "fixed"

#: Columns the plugin's name takes, the switch, and the word beside it. The name column fits the longest one the
#: program ships (``project-instructions``); a name longer than it is cut with an ellipsis, and either sort sits
#: against the switch.
NAME_WIDTH = 24
WORD_WIDTH = 8

#: What the empty search box says a query is matched against.
SEARCH_HINT = "search name, distribution or description"

#: Columns between the plugin's number and the name it belongs to.
NUMBER_GAP = 1

#: Columns the setting (a compiled-in plugin's key) or the distribution (an installed one's) takes, so that the
#: description beside it starts in the same place on every row. It fits the longest the program ships
#: (``harness.todowrite``), and a longer one is cut rather than moving the column.
SETTING_WIDTH = 20

#: Columns between the setting column and the description.
COLUMN_GAP = 2

#: The least columns a description is worth drawing in; narrower and the line under the list says it alone. A page
#: with no room for the setting *and* a description keeps the setting, which is what this page has always shown.
MIN_DESCRIPTION = 16

#: Columns kept free at the right of the list, where the marks saying it scrolls go.
EDGE = 2


@dataclass(frozen=True, slots=True)
class PluginRow:
    """One plugin as the page draws it.

    Attributes:
        name: What the plugin calls itself.
        origin: The entry-point name it is published under, and the name a switch is written with.
        required: The program cannot run without it, so its row has no switch.
        enabled: Whether the next start does its work.
        failure: Why it could not load here, or ``""`` when it did.
        setting: The configuration key that decides the plugin, such as ``"skills.enabled"``; empty for one that
            ``[plugins] disable`` holds.
        switchable: Whether there is a switch to draw; the catalog decides it, so the editor's panel agrees.
        why: Why there is none, when there is none.
        note: What else the row has to say — a plugin that lost its name to one loaded before it, for instance.
        description: What the plugin adds, in one line: its own, or the summary its distribution declares when this
            process never loaded it. Drawn beside the setting when the page is wide enough for both columns.
    """

    name: str
    origin: str
    required: bool = False
    enabled: bool = True
    failure: str = ""
    setting: str = ""
    switchable: bool = True
    why: str = ""
    note: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class _Layout:
    """Where each part of the page sits, relative to the page's top row.

    One computation answers the questions the renderer, the scrolling and mouse hit-testing all ask — where the
    list starts, how many rows it shows, and whether the heading, the rules, the description and the keys have a
    row of their own. Keeping them in one place is what stops two parts drawing on the same row.
    """

    list_top: int
    view: int
    title: int | None = None
    search: int | None = None
    heading: int | None = None
    rule: int | None = None
    description: int | None = None
    bottom_rule: int | None = None
    footer: int | None = None


def _layout_for(height: int, *, detail_rows: int = 1) -> _Layout:
    """Return the rows a page ``height`` tall can give each part, without two parts sharing a row."""
    if height <= 0:
        return _Layout(0, 0)
    if height >= LIST_TOP + 2:
        # Full layout: title, search box, column heading and rule, the list, and the keys at the bottom.
        list_top = LIST_TOP
        heading = 2 + BOX_ROWS
        footer = height - 1
        extra = 1 if detail_rows >= 2 and height >= 16 else 0
        description = height - 2 - extra if height - 2 - extra > list_top else None
        bottom_rule = description - 1 if description is not None and description - 1 > list_top else None
        end = bottom_rule if bottom_rule is not None else description if description is not None else footer
        return _Layout(
            list_top,
            max(0, end - list_top),
            title=1,
            search=2,
            heading=heading,
            rule=heading + 1,
            description=description,
            bottom_rule=bottom_rule,
            footer=footer,
        )
    if height >= 2 + BOX_ROWS + 2:
        # Short layout: title and search box stay; the heading and its rule are the first things given up.
        list_top = 2 + BOX_ROWS
        footer = height - 1
        description = height - 2 if height - 2 > list_top else None
        end = description if description is not None else footer
        return _Layout(
            list_top,
            max(0, end - list_top),
            title=1,
            search=2,
            description=description,
            footer=footer,
        )
    if height >= BOX_ROWS + 2:
        # Shorter still: the search box starts at the top and the title goes; the list keeps the row under it.
        list_top = BOX_ROWS
        footer = height - 1
        description = height - 2 if height - 2 > list_top else None
        end = description if description is not None else footer
        return _Layout(
            list_top,
            max(0, end - list_top),
            search=0,
            description=description,
            footer=footer,
        )
    # A handful of rows: the list takes what the keys leave, and the keys are kept when there is a row for them.
    keys_row: int | None = height - 1 if height >= 2 else None
    end = keys_row if keys_row is not None else height
    return _Layout(0, max(0, end), footer=keys_row)


class PluginsPage(Widget):
    """Choose which plugins the next start does the work of.

    Shape::

        Plugins                                                                                      4 of 6 on

          ╭─ Search ─────────────────────────────────────────────────────────────────────────────────────╮
          │ search name, distribution or description                                                     │
          ╰──────────────────────────────────────────────────────────────────────────────────────────────╯
                  Plugin                 Switch          Writes               About
          ▸ 1. presenters               ━━━━━━━━━● on    rows.enabled         The rows of the conversation…
            2. skills                   ━━━━━━━━━● on    skills.enabled       The skills a workspace declares…
            3. mcp                      ━━━━━━━━━● on    mcp.enabled          MCP servers from the configurati…
            4. todos                    ●───────── off   harness.todowrite    The todo_write tool and the plan…
            5. monitor                  ━━━━━━━━━● on    zettcode-monitor     Every model call, exported as HTML
            6. recap                    ●───────── off   zettcode-recap       A recap of what the session did…
            7. coding                   failed           zettcode-sdk         could not load: no plugin provides…
          ──────────────────────────────────────────────────────────────────────────────────────────────
          presenters: zettcode-presenters (rows.enabled) loads at the next start
          Type search · ↑ ↓ plugin · ← → switch · Enter apply · Esc cancel

    The rows a reader can switch come first, in the order the catalog gave them, and the ones nothing here can move —
    a plugin the configuration file holds, and one the program cannot run without — are after them, so the part of
    the list a reader can act on is the part at the top. Every row keeps the number it has in that order, which a
    search does not renumber: a match says where the plugin sits in the whole list.

    Up and Down move the marker, round from the last row to the first and back; Left and Right move the switch of the
    marked plugin, and a click on it does the same. Enter hands every change to the caller, which writes them down and
    closes the page. Escape clears the search box first; a second press writes nothing and closes the page.

    Typing narrows the list as it goes: every character goes into the search box, Backspace takes one out, and a
    plugin stays only while the query appears, case folded, in the name it calls itself, the distribution it comes
    from, or the one line saying what it adds. A search filters the rows the page already ordered, so the numbers keep
    their places and an empty box is the whole list again. The page opens with the keyboard on the list, so the box
    shows no caret until the reader types or clicks it; moving through the rows or clicking one hands it back.

    After the switch a row says where it writes — the plugin's setting, or its distribution —
    and then, where the page is wide enough for both, what the plugin adds in one line. The two columns are a page
    narrower than about ninety columns too much for, and there the setting keeps the line to itself, as it always
    had; the line under the list still says what the marked plugin does.

    Every row has a switch but the ones a reader cannot move, and those say why on the line under the list: a
    plugin the program requires, one whose switch is a line in the configuration file, and a group the configuration
    turned off as a whole. A plugin that failed keeps its switch, because `[plugins] disable` is exactly what would
    leave it out.

    Args:
        rows: The plugins a list shows, in the order the catalog gave them; the page puts the fixed ones last.
        on_apply: Receives every changed plugin's origin and the state to write when Enter is pressed.
        on_cancel: Called when the reader backs out.
    """

    #: The keys line, longest first: the first candidate that fits the page is drawn.
    _FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
        (
            ("Type", "search"),
            ("\u2191 \u2193", "plugin"),
            ("\u2190 \u2192", "switch"),
            ("Enter", "apply"),
            ("Esc", "cancel"),
        ),
        (("\u2191 \u2193", "plugin"), ("\u2190 \u2192", "switch"), ("Enter", "apply"), ("Esc", "cancel")),
        (("Enter", "apply"), ("Esc", "cancel")),
        (("Esc", "cancel"),),
    )

    #: The keys line while a search narrows the list: Escape has the box to clear before it can close the page.
    _SEARCHING_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
        (
            ("Type", "search"),
            ("\u2191 \u2193", "plugin"),
            ("\u2190 \u2192", "switch"),
            ("Enter", "apply"),
            ("Esc", "clear"),
        ),
        (("\u2191 \u2193", "plugin"), ("\u2190 \u2192", "switch"), ("Enter", "apply"), ("Esc", "clear")),
        (("Enter", "apply"), ("Esc", "clear")),
        (("Esc", "clear"),),
    )

    def __init__(
        self,
        rows: Sequence[PluginRow],
        *,
        on_apply: Callable[[dict[str, bool]], None],
        on_cancel: Callable[[], None],
    ) -> None:
        """Start with every switch where the file has it, and the marker on the first row the page draws."""
        super().__init__()
        # Stable, so the rows a reader can switch keep the catalog's order and the fixed ones keep theirs after them.
        self.rows: tuple[PluginRow, ...] = tuple(sorted(rows, key=lambda row: not row.switchable))
        #: Columns the widest number takes, so the names line up and the switch column moves with the count.
        self.digits = max(1, len(str(len(self.rows))))
        self.start = {row.origin: row.enabled for row in self.rows if row.switchable}
        self.switches = {row.origin: Rail(("off", "on"), int(row.enabled)) for row in self.rows if row.switchable}
        self.on_apply = on_apply
        self.on_cancel = on_cancel
        #: The plugin the marker is on, as an index into :attr:`rows`.
        self.mark = 0
        #: What is in the search box; an empty box is the whole list.
        self._query = ""
        #: Whether the search box holds the keyboard. The page opens on the list: the first typed character or a
        #: click on the box gives it the caret, and moving through the rows or clicking one leaves it again.
        self._box_focused = False
        #: The first visible row of the list.
        self.top = 0
        #: Why the last press did nothing, on the line under the list; cleared by the next move.
        self.note: str | None = None
        self._token = f"plugins-panel:{id(self)}"
        #: The rows the list shows, as positions in :attr:`rows`: every one until a query narrows them.
        self._lines: list[int] = list(range(len(self.rows)))

    @property
    def focusable(self) -> bool:
        """Take focus when the shell pushes the page, so the keys reach it."""
        return True

    def switchable(self, row: PluginRow) -> bool:
        """Return whether this plugin has a switch here: the catalog works it out, so every front end agrees."""
        return row.switchable

    @property
    def shown(self) -> dict[str, bool]:
        """Return every switchable plugin's origin and the state its switch is heading for."""
        return {name: bool(rail.selected) for name, rail in self.switches.items()}

    @property
    def changes(self) -> dict[str, bool]:
        """Return the switches that are anywhere but where `[plugins] disable` has them."""
        return {name: state for name, state in self.shown.items() if state != self.start[name]}

    @property
    def moving(self) -> bool:
        """Return whether a switch is still on its way."""
        return any(rail.moving for rail in self.switches.values())

    def _now(self) -> float:
        return self.app.clock() if self.app is not None else monotonic()

    @property
    def query(self) -> str:
        """Return what is in the search box."""
        return self._query

    def matching(self, query: str) -> list[int]:
        """Return the positions of the rows a query keeps, in the order the page draws them.

        A query is trimmed, case folded, and matched anywhere in the name the plugin calls itself, the entry point
        it is published under (the second column), or the one line saying what it adds. A blank query keeps every
        row, which is the list the page opened with.
        """
        wanted = query.strip().casefold()
        if not wanted:
            return list(range(len(self.rows)))
        return [
            index
            for index, row in enumerate(self.rows)
            if any(wanted in field.casefold() for field in (row.name, row.origin, row.description))
        ]

    def search(self, text: str) -> None:
        """Add what was typed to the search box and narrow the list to it."""
        self._set_query(self._query + text)

    def _set_query(self, query: str) -> None:
        """Put a query in the box, narrow the list to it, and keep the marker on a row the query leaves."""
        if not query.strip():
            query = ""
        if query == self._query:
            return
        self._query = query
        self._lines = self.matching(query)
        self.note = None
        if self.mark not in self._lines and self._lines:
            self.mark = self._lines[0]
        self.top = 0

    def set(self, origin: str, on: bool) -> None:
        """Send one plugin's switch to on or off, and say on the line below why when it cannot move.

        A row whose switch cannot move is the one this shows, and it shows it: a query that hides that row is cleared,
        because the reason belongs on the line under a list the reader can see, and a marker left on a hidden row
        would leave the visible ones unmarked. A switch that does move needs none of that — the reader may be
        narrowing the list for the next row. The row is found by position rather than by value, because two rows of
        one plugin (a name taken, say) are equal.
        """
        marked = self.rows[self.mark] if self.rows else None
        at = (
            self.mark
            if marked is not None and marked.origin == origin
            else next((index for index, row in enumerate(self.rows) if row.origin == origin), None)
        )
        if at is None:
            return
        row = self.rows[at]
        if not self.switchable(row):
            if at not in self._lines:
                self._set_query("")
            self.mark = at
            self.note = self._why_fixed(row)
            return
        self.note = None
        reduced = self.app is not None and self.app.reduced_motion
        if self.switches[origin].choose(int(on), self._now(), instant=reduced) and self.app is not None:
            self.app.scheduler.animate(self._token)

    def on_unmount(self) -> None:
        """Release the frame loop, so a page put away mid-slide stops costing frames."""
        for rail in self.switches.values():
            rail.moving = False
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    def on_tick(self) -> bool:
        """Hand the frame loop back once every switch has arrived; say whether the picture is still changing."""
        now = self._now()
        landed = False
        for rail in self.switches.values():
            landed |= rail.arrive(now)
        if not self.moving and self.app is not None:
            self.app.scheduler.animate(self._token, active=False)
        return self.moving or landed

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Take typing into the search box, and Escape to clear it before the focused widget can hear it."""
        if isinstance(event, TextEvent) and not (event.alt or event.control or event.meta):
            self._box_focused = True
            self.search(event.text)
            return True
        if isinstance(event, PasteEvent) and not (event.alt or event.control or event.meta):
            self._box_focused = True
            self.search(" ".join(event.text.split()))
            return True
        if isinstance(event, KeyEvent) and not (event.alt or event.control or event.meta):
            if event.key == "backspace":
                self._box_focused = True
                self._set_query(self._query[:-1])
                return True
            if event.key == "escape" and self._query:
                self._set_query("")
                return True
        if pressed(event) == "escape":
            self.on_cancel()
            return True
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        """Move with Up and Down, flip with Left and Right, and apply with Enter.

        The space bar is not the switch here: every printable character, the space included, is a search term, which
        is what makes a description with spaces in it findable.
        """
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)
        if not self.rows:
            return False
        key = pressed(event)
        if key == "enter":
            self.on_apply(self.changes)
            return True
        if not self._lines:
            # Nothing matches, so there is no row to move to or switch; Enter above still writes what was already
            # switched, and Escape in the box is what takes the query back.
            return False
        name = self.rows[self.mark].origin
        match key:
            case "up" | "backtab":
                self._move(self._where() - 1)
            case "down" | "tab":
                self._move(self._where() + 1)
            case "pageup" | "page_up":
                self._move(self._where() - max(1, self._view() - 1))
            case "pagedown" | "page_down":
                self._move(self._where() + max(1, self._view() - 1))
            case "home":
                self._move(0)
            case "end":
                self._move(len(self._lines) - 1)
            case "left":
                self.set(name, False)
            case "right":
                self.set(name, True)
            case _:
                return False
        self._box_focused = False
        return True

    def _where(self) -> int:
        """Return the marked plugin's position among the rows the search leaves, or the first when it has none."""
        return self._lines.index(self.mark) if self.mark in self._lines else 0

    def _move(self, position: int) -> None:
        """Put the marker on a visible row, round the ends, and take back what the last press said."""
        self.note = None
        self._box_focused = False
        if self._lines:
            self.mark = self._lines[position % len(self._lines)]

    def _handle_mouse(self, event: MouseEvent) -> bool:
        """Mark the row under a click, and flip its switch when the click is on the switch or its word."""
        if event.action is MouseAction.SCROLL_UP:
            self._move(self._where() - 1)
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            self._move(self._where() + 1)
            return True
        if event.action is not MouseAction.DOWN:
            return False
        layout = self._layout()
        if layout.search is not None and self._in_search_box(event, layout):
            self._box_focused = True
            return True
        self._box_focused = False
        offset = event.y - (self.rect.y + layout.list_top)
        index = self.top + offset
        if not 0 <= offset < layout.view or index >= len(self._lines):
            return False
        at = self._lines[index]
        row = self.rows[at]
        start = self._switch_column()
        if start <= event.x < start + SWITCH_WIDTH + 1 + WORD_WIDTH:
            self.mark = at
            rail = self.switches.get(row.origin)
            self.set(row.origin, not (rail.selected if rail is not None else False))
        else:
            self.note = None
            self.mark = at
        return True

    def _detail_lines(self, room: int) -> tuple[str, list[str]]:
        """Return ``(head, wrapped_lines)`` for the marked plugin's bottom detail area."""
        if not self.rows or not self._lines:
            return "", []
        row = self.rows[self.mark]
        head = f"{row.name}:"
        detail = self.note or self._description(row)
        if not self.note and row.description and self._wide():
            about_room = self.rect.right - 2 - EDGE - self._description_column()
            if display_width(row.description) > about_room:
                detail = f"{detail} \u2014 {row.description}"
        return head, wrap_words(f"{head} {detail}", max(1, room))

    def _layout(self) -> _Layout:
        """Return where the parts of the page sit for the height it was given."""
        detail_rows = 1
        if self.rect.height >= 16 and self.rect.width >= 20 and self.rows and self._lines:
            _, wrapped = self._detail_lines(max(1, self.rect.width - 4))
            if len(wrapped) > 1:
                detail_rows = 2
        return _layout_for(self.rect.height, detail_rows=detail_rows)

    def _in_search_box(self, event: MouseEvent, layout: _Layout) -> bool:
        """Return whether a pointer event falls on the search box drawn at ``layout.search``."""
        if layout.search is None:
            return False
        top = self.rect.y + layout.search
        return self.rect.x + 2 <= event.x < self.rect.right - 2 and top <= event.y < top + BOX_ROWS

    def _list_top(self) -> int:
        """Return the row the list starts on, counted from the top of the page."""
        return self._layout().list_top

    def _view(self) -> int:
        """Return how many rows of the list the page has room for."""
        return self._layout().view

    def _name_width(self) -> int:
        """Return responsive plugin-name column width: shrinks on narrow screens, expands on wide ones."""
        room = max(0, self.rect.width - 4)
        switch_block = SWITCH_WIDTH + 1 + WORD_WIDTH
        prefix = 2 + self.digits + NUMBER_GAP + 1
        avail_for_name = room - prefix - switch_block
        if avail_for_name < NAME_WIDTH:
            return max(8, avail_for_name)
        max_name = max((display_width(row.name) for row in self.rows), default=NAME_WIDTH)
        if self.rect.width >= 120 and max_name > NAME_WIDTH:
            # Grow for long plugin names only while keeping full room for Writes + About.
            reserve = switch_block + 1 + SETTING_WIDTH + COLUMN_GAP + 28 + EDGE
            extra_cap = max(NAME_WIDTH, room - prefix - reserve)
            return min(max_name + 1, min(36, extra_cap))
        return NAME_WIDTH

    def _setting_width(self) -> int:
        """Return responsive setting/distribution column width, growing on wide terminals when needed."""
        max_setting = max((display_width(row.setting or row.origin) for row in self.rows), default=SETTING_WIDTH)
        if self.rect.width >= 120 and max_setting > SETTING_WIDTH:
            right = self.rect.right - 2
            room = right - EDGE - self._setting_column()
            cap = max(SETTING_WIDTH, room - COLUMN_GAP - 28)
            return min(max_setting, min(40, cap))
        return SETTING_WIDTH

    def _switch_column(self) -> int:
        """Return the column the first switch cell is in, right after the name column."""
        return self._name_column() + self._name_width()

    def _setting_column(self) -> int:
        """Return the column the setting or distribution name starts in, after the switch's word."""
        return self._switch_column() + SWITCH_WIDTH + 1 + WORD_WIDTH + 1

    def _description_column(self) -> int:
        """Return the column what a plugin adds starts in, after the setting column."""
        return self._setting_column() + self._setting_width() + COLUMN_GAP

    def _wide(self) -> bool:
        """Return whether the page has room for the setting column and a description beside it."""
        right = self.rect.right - 2
        return right - EDGE - self._setting_column() >= self._setting_width() + COLUMN_GAP + MIN_DESCRIPTION

    def _name_column(self) -> int:
        """Return the column the first letter of a name is in: after the marker, the number and the space after it."""
        return self.rect.x + 4 + self.digits + NUMBER_GAP + 1

    def _reveal(self) -> None:
        """Scroll the list the least that shows the marked plugin."""
        if self.mark not in self._lines:
            return
        view = self._view()
        if view <= 0:
            self.top = 0
            return
        row = self._lines.index(self.mark)
        if row < self.top:
            self.top = row
        if row >= self.top + view:
            self.top = row - view + 1
        self.top = max(0, min(self.top, max(0, len(self._lines) - view)))

    def render(self, canvas: Canvas) -> None:
        """Fill the page, then draw the title, the search box, the heading, the list, the description, and the keys."""
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=surface))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        muted = Style(foreground=theme.muted, background=surface)
        bold = Style(foreground=theme.text, background=surface, bold=True)
        layout = self._layout()
        if layout.title is not None:
            title_y = self.rect.y + layout.title
            canvas.draw_text(x, title_y, "Plugins", bold, max_width=room)
            self._draw_state(canvas, title_y, room, surface)
        if layout.search is not None:
            draw_search(
                canvas,
                theme,
                x,
                self.rect.y + layout.search,
                room,
                self._query,
                hint=SEARCH_HINT,
                active=self._box_focused and self.focused and (self.app is None or self.app.window_focused),
            )
        if layout.heading is not None:
            self._draw_headings(canvas, self.rect.y + layout.heading, surface)
        if layout.rule is not None:
            draw_rule(canvas, theme, x, self.rect.y + layout.rule, room, background=surface)
        self._reveal()
        self._draw_list(canvas, layout)
        if layout.view > 0:
            list_y = self.rect.y + layout.list_top
            if not self.rows:
                canvas.draw_text(x, list_y, "No plugin is loaded.", muted, max_width=room)
            elif not self._lines:
                said = truncate(f"No plugin matches \u201c{self._query.strip()}\u201d", room)
                canvas.draw_text(x, list_y, said, muted, max_width=room)
        if layout.description is not None and self.rows and self._lines:
            head, wrapped_detail = self._detail_lines(room)
            line_style = Style(
                foreground=theme.warning if self.note else theme.subtle,
                background=surface,
            )
            description_y = self.rect.y + layout.description
            detail_rows = (layout.footer - layout.description) if layout.footer is not None else 1
            if detail_rows >= 2 and len(wrapped_detail) > 1:
                second_line = (
                    truncate(" ".join(wrapped_detail[1:]), room) if len(wrapped_detail) > 2 else wrapped_detail[1]
                )
                canvas.draw_text(x, description_y, wrapped_detail[0], line_style, max_width=room)
                canvas.draw_text(x, description_y, head, bold, max_width=min(room, display_width(head)))
                canvas.draw_text(x, description_y + 1, second_line, line_style, max_width=room)
            elif wrapped_detail:
                canvas.draw_text(
                    x,
                    description_y,
                    truncate(" ".join(wrapped_detail), room),
                    line_style,
                    max_width=room,
                )
                canvas.draw_text(x, description_y, head, bold, max_width=min(room, display_width(head)))
        if layout.bottom_rule is not None:
            rule_y = self.rect.y + layout.bottom_rule
            draw_rule(canvas, theme, x, rule_y, room, background=surface)
            if len(self._lines) > layout.view > 0:
                shown_end = min(len(self._lines), self.top + layout.view)
                pos_tag = f" {self.top + 1}-{shown_end}/{len(self._lines)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        rule_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
        if layout.footer is not None:
            draw_key_footer(
                canvas,
                theme,
                x,
                self.rect.y + layout.footer,
                room,
                self._SEARCHING_FOOTER if self._query else self._FOOTER_CANDIDATES,
                background=surface,
            )

    def _draw_state(self, canvas: Canvas, y: int, room: int, surface: str) -> None:
        """Draw the count of switches on now, and a pill when the switches have not been applied yet."""
        theme = self.theme
        on = sum(1 for state in self.shown.values() if state)
        total = len(self.shown)
        changes = len(self.changes)
        gap = room - display_width("Plugins") - 2
        if total:
            labels = (f"{on} of {total} on", f"{on}/{total}")
        else:
            labels = ("nothing here can be switched", "no switch")
        right_spans: tuple[Span, ...] = ()
        if changes:
            pill = Span(
                " not applied ",
                Style(foreground=accent_ink(theme, theme.warning), background=theme.warning, bold=True),
            )
            for text in labels:
                candidate = (Span(f"{text} ", Style(foreground=theme.subtle, background=surface)), pill)
                width = sum(display_width(span.text) for span in candidate)
                if width <= gap:
                    right_spans = candidate
                    break
            if not right_spans and display_width(pill.text) <= gap:
                right_spans = (pill,)
        else:
            for text in labels:
                if display_width(text) <= gap:
                    right_spans = (Span(text, Style(foreground=theme.muted, background=surface)),)
                    break
        if right_spans:
            width = sum(display_width(span.text) for span in right_spans)
            canvas.draw_spans(self.rect.right - 2 - width, y, right_spans, max_width=width)

    def _draw_headings(self, canvas: Canvas, y: int, surface: str) -> None:
        """Draw the column headings over the list, aligned with the columns the rows use."""
        theme = self.theme
        style = Style(foreground=theme.muted, background=surface)
        right = self.rect.right - 2
        name = self._name_column()
        name_w = self._name_width()
        if right - EDGE - name >= display_width("Plugin"):
            canvas.draw_text(name, y, "Plugin", style, max_width=name_w)
        switch = self._switch_column()
        if right - EDGE - switch >= display_width("Switch"):
            canvas.draw_text(switch, y, "Switch", style, max_width=SWITCH_WIDTH)
        setting = self._setting_column()
        setting_room = right - EDGE - setting
        if setting_room >= MIN_DESCRIPTION:
            canvas.draw_text(setting, y, "Writes", style, max_width=setting_room)
        if self._wide():
            description = self._description_column()
            description_room = right - EDGE - description
            if description_room >= display_width("About"):
                canvas.draw_text(description, y, "About", style, max_width=description_room)

    def _description(self, row: PluginRow) -> str:
        """Return what the marked plugin does at the next start, or why it is not the reader's to switch."""
        if row.note:
            return row.note
        if row.failure:
            return f"could not load: {row.failure}"
        if not row.switchable:
            return row.why
        rail = self.switches[row.origin]
        state = "loads at the next start" if rail.selected else "is left out of the next start"
        where = f" ({row.setting})" if row.setting else ""
        return f"{row.origin}{where} {state}"

    def _why_fixed(self, row: PluginRow) -> str:
        """Return why the switch of one row cannot move, for the line under the list."""
        if row.note:
            return row.note
        return "it could not load, so there is no switch to move" if row.failure else row.why

    def _draw_list(self, canvas: Canvas, layout: _Layout) -> None:
        """Draw the visible rows: each plugin with its switch, banding the marked row."""
        theme = self.theme
        surface = theme.surface_alt
        x = self.rect.x + 2
        right = self.rect.right - 2
        list_top = layout.list_top
        view = layout.view
        now = self._now()
        wide = self._wide()
        name_w = self._name_width()
        setting_w = self._setting_width()
        setting_column = self._setting_column()
        description_column = self._description_column()
        for offset in range(view):
            index = self.top + offset
            if index >= len(self._lines):
                break
            y = self.rect.y + list_top + offset
            at = self._lines[index]
            row = self.rows[at]
            rail = self.switches.get(row.origin) if row.switchable else None
            on = rail.position(now) if rail is not None else float(row.enabled)
            marked = at == self.mark
            band = theme.selection if marked else surface
            groove = blend(theme.muted, band, 0.55)
            if marked:
                canvas.fill(x, y, max(0, right - x), 1, Style(background=band))
                canvas.draw_text(x, y, "\u25b8", Style(foreground=theme.accent_bright, background=band, bold=True))
            lit = theme.text if marked or on >= 0.5 else blend(theme.muted, band, 0.25)
            # The number is the plugin's place in the whole list, not in what the query leaves: a search narrows the
            # rows but does not renumber them, so the number a reader saw before typing still names the same plugin.
            canvas.draw_text(
                x + 2,
                y,
                f"{at + 1:>{self.digits}}.",
                Style(foreground=theme.muted, background=band, bold=marked),
                max_width=self.digits + 1,
            )
            shown_name = truncate(row.name, max(1, name_w - 1)) if display_width(row.name) > name_w else row.name
            canvas.draw_text(
                self._name_column(),
                y,
                shown_name,
                Style(foreground=lit, background=band, bold=marked),
                max_width=name_w,
            )
            switch = self._switch_column()
            word_at = switch + SWITCH_WIDTH + 1
            if rail is None:
                if row.note:
                    text, colour = "name taken", theme.muted
                elif row.failure:
                    text, colour = "failed", theme.error
                else:
                    text, colour = OFF_IN_CONFIG, theme.warning
                canvas.draw_text(
                    switch,
                    y,
                    truncate(text, max(1, min(SWITCH_WIDTH + 1 + WORD_WIDTH, right - switch))),
                    Style(foreground=colour, background=band),
                    max_width=max(0, min(SWITCH_WIDTH + 1 + WORD_WIDTH, right - switch)),
                )
            else:
                if switch + SWITCH_WIDTH <= right:
                    draw_switch(canvas, theme, y, switch, on, groove, background=band)
                word_room = max(0, min(WORD_WIDTH, right - word_at))
                if word_room > 0:
                    canvas.draw_text(
                        word_at,
                        y,
                        truncate("on" if rail.selected else "off", word_room),
                        Style(
                            foreground=theme.accent if rail.selected else blend(theme.muted, band, 0.25),
                            background=band,
                        ),
                        max_width=word_room,
                    )
            room = right - EDGE - setting_column
            if wide and room >= setting_w + COLUMN_GAP + MIN_DESCRIPTION:
                # Wide enough for both columns: where the switch writes (or which distribution it came from), then
                # what the plugin does. The setting is the footnote, so it is the dimmer of the two. A row nothing
                # writes from — a compiled-in plugin that failed, whose setting never loaded — has no second column
                # to line up with, so what it has to say starts where the first one would have.
                setting = row.setting or row.origin
                said_at = setting_column
                if setting:
                    canvas.draw_text(
                        setting_column,
                        y,
                        truncate(setting, setting_w),
                        Style(foreground=blend(theme.muted, band, 0.35), background=band),
                        max_width=setting_w,
                    )
                    said_at = description_column
                said = f"could not load: {row.failure}" if row.failure else row.description
                said_room = right - EDGE - said_at
                if said and said_room > 0:
                    canvas.draw_text(
                        said_at,
                        y,
                        truncate(said, said_room),
                        Style(foreground=theme.error if row.failure else theme.muted, background=band),
                        max_width=said_room,
                    )
                continue
            if room >= MIN_DESCRIPTION:
                if row.failure:
                    text, colour = f"could not load: {row.failure}", theme.error
                else:
                    text, colour = row.setting or row.origin, blend(theme.muted, band, 0.35)
                canvas.draw_text(
                    setting_column,
                    y,
                    truncate(text, room),
                    Style(foreground=colour, background=band),
                    max_width=room,
                )
        edge = Style(foreground=theme.muted, background=surface)
        if self.top > 0:
            canvas.draw_text(self.rect.right - 1, self.rect.y + list_top, "\u25b2", edge)
        if self.top + view < len(self._lines):
            canvas.draw_text(self.rect.right - 1, self.rect.y + list_top + view - 1, "\u25bc", edge)
