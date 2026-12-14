"""The page ``/usage`` opens: where the tokens went, by model, by session, and by day."""

from __future__ import annotations

import colorsys
from collections.abc import Callable
from datetime import date, timedelta

from zettcode.presenters import usage_charts as charts
from zettcode.sdk.types import WorkspaceUsage
from zettcode.tui import KeyEvent, MouseAction, MouseEvent, Span, Style, Theme, Widget
from zettcode.tui.render import blend, display_width, parse_hex, relative_luminance
from zettcode.tui.widgets.chrome import (
    KeyHint,
    TabHitbox,
    TabItem,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
    tail_text,
)

#: The tabs, in the order Tab walks through them.
TABS = ("Models", "Sessions", "Calendar")

#: Rows above the body: a blank, the title, the tabs, and the totals.
HEAD_ROWS = 4

#: How far a mouse-wheel notch moves the body.
WHEEL_ROWS = 3

#: Shade of each calendar level, as how far it sits from the page colour towards the busiest day's colour.
#: The first level starts well clear of the empty cell, as GitHub's does: an active day must not read as
#: a quiet one, on a dark page least of all, where a faint blend vanishes into the background. The steps
#: still grow towards the top, so the busiest days pull away from the ones below them. They are wide at the
#: bottom (a pale green was hard to tell from the level above it) and narrow at the top.
HEAT = (0.0, 0.45, 0.65, 0.83, 1.0)

#: How far the calendar's colour sits between the palette's warning yellow (0) and its orange, the write colour (1):
#: an orange-gold that no other part of the page uses for data, and one every palette defines.
HEAT_ORANGE = 0.5

#: How the busiest day deepens the accent: more saturation and less lightness, so the top of
#: the ramp reads as a deeper colour than the accent the rest of the page draws.
DEEPER_SATURATION = 1.25
DEEPER_LIGHTNESS = 0.88


def deepened_accent(colour: str) -> str:
    """Return ``colour`` deeper and more saturated: the shade of the busiest calendar day.

    The ramp runs from the page towards this shade rather than towards the colour itself, so
    the four levels spread over a wider range and the top one is deeper than anything else on
    the page. A colour that cannot be parsed is returned unchanged, as :func:`blend` does.
    """
    rgb = parse_hex(colour)
    if rgb is None:
        return colour
    hue, lightness, saturation = colorsys.rgb_to_hls(*(channel / 255 for channel in rgb))
    deepened = colorsys.hls_to_rgb(hue, lightness * DEEPER_LIGHTNESS, min(1.0, saturation * DEEPER_SATURATION))
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in deepened)


def heat_colour(theme: Theme) -> str:
    """Return the colour of the busiest calendar day in a palette: a deepened orange-gold.

    The calendar used to be shades of the accent, and the accent is a green made for text on a dark page; its four
    levels sat close together and close to the empty cell. An orange-gold is told apart from the grey of an empty
    day and from its own neighbours, and it takes nothing from the green the rest of the page draws.
    """
    return deepened_accent(blend(theme.warning, theme.tools.write, HEAT_ORANGE))


class UsagePage(Widget):
    """A full-screen page with three views of one workspace's usage.

    Shape::

        Usage  ~/projects/api                       <- title and workspace
        Models  Sessions  Calendar                  <- tabs; the open one is filled
        All models   1.2B tokens   in ...           <- totals, on every tab
        <body>                                      <- scrolls
        tab switch · ↑↓ scroll · esc back           <- footer

    **Models** draws two bars for each model, **Sessions** one row for each session with its
    input and output, and **Calendar** a grid of weeks like the one GitHub draws for
    contributions: a column is a week, a square a day, and the shade is the day's tokens.
    On the calendar the arrow keys choose a day and the line under the grid says what it
    spent.

    The page is the whole screen, and paints on every frame from the lines the chart module
    describes, so a resize costs nothing but a repaint.
    """

    def __init__(
        self,
        ledger: WorkspaceUsage,
        *,
        workspace: str = "",
        on_cancel: Callable[[], None] | None = None,
        today: date | None = None,
        tab: str = TABS[0],
    ) -> None:
        """Hold the ledger to draw and start on one tab.

        Args:
            ledger: What the workspace has spent.
            workspace: Shown beside the title, so the page says whose usage it is.
            on_cancel: Called on Escape instead of the page popping itself, for an owner that
                keeps its own screen stack; most callers leave it out.
            today: The last day the calendar draws; the real date when omitted.
            tab: Which tab opens first.
        """
        super().__init__()
        self.ledger = ledger
        self.workspace = workspace
        self.on_cancel = on_cancel
        self.today = today or date.today()
        self.tab = TABS.index(tab) if tab in TABS else 0
        self.selected = self.today
        self.offset = 0
        self._body_rows = 0
        self._tab_hitboxes: list[TabHitbox] = []

    @property
    def focusable(self) -> bool:
        """Take the keyboard when the page opens, so its keys work without a click."""
        return True

    @property
    def tab_name(self) -> str:
        """Return the name of the open tab."""
        return TABS[self.tab]

    # -- content ------------------------------------------------------------
    def lines(self, width: int) -> tuple[list[charts.Line], list[charts.Line]]:
        """Return the open tab's fixed heading lines and its scrolling body."""
        if self.tab_name == "Models":
            return charts.models_tab(self.ledger, width)
        if self.tab_name == "Sessions":
            return charts.sessions_tab(self.ledger, width)
        head, body, _, _ = charts.calendar_tab(self.ledger, width, self.today, self.selected)
        return head, body

    # -- input --------------------------------------------------------------
    def close(self) -> None:
        """Leave the page: through the owner's callback when it gave one, else by popping itself."""
        if self.on_cancel is not None:
            self.on_cancel()
        elif self.app is not None and self.app.screens.top.widget is self:
            self.app.pop_screen()
            self.app.request_layout()

    def capture_event(self, event, host) -> bool:
        """Close on Escape before anything else can take the key."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            self.close()
            return True
        return False

    def handle(self, event, host) -> bool:
        """Switch tabs, scroll the body, or move the day chosen on the calendar."""
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._scroll(-WHEEL_ROWS)
            elif event.action is MouseAction.SCROLL_DOWN:
                self._scroll(WHEEL_ROWS)
            elif event.action is MouseAction.DOWN and event.y == self.rect.y + 1:
                for start_x, end_x, idx in self._tab_hitboxes:
                    if start_x <= event.x < end_x:
                        self._open(idx)
                        host.invalidate()
                        return True
                return False
            else:
                return False
            host.invalidate()
            return True
        key = self._key_of(event)
        if key is None:
            return False
        if key in ("tab", "backtab"):
            self._open((self.tab + (1 if key == "tab" else -1)) % len(TABS))
        elif key in ("1", "2", "3"):
            self._open(int(key) - 1)
        elif self.tab_name == "Calendar" and key in ("left", "right", "up", "down", "home", "end"):
            self._move_day(key)
        elif key in ("left", "right"):
            self._open((self.tab + (1 if key == "right" else -1)) % len(TABS))
        elif key in ("up", "k"):
            self._scroll(-1)
        elif key in ("down", "j"):
            self._scroll(1)
        elif key == "page_up":
            self._scroll(-max(1, self._body_rows - 1))
        elif key == "page_down":
            self._scroll(max(1, self._body_rows - 1))
        elif key == "home":
            self.offset = 0
        elif key == "end":
            self._scroll(10**9)
        elif key == "q":
            self.close()
        else:
            return False
        host.invalidate()
        return True

    @staticmethod
    def _key_of(event: object) -> str | None:
        """Return the key an event names, whether it came as a key or as typed text."""
        if isinstance(event, KeyEvent):
            return None if event.alt or event.control else event.key
        text = getattr(event, "text", None)
        return text if isinstance(text, str) and len(text) == 1 else None

    def _open(self, tab: int) -> None:
        """Show another tab from its top."""
        self.tab = tab
        self.offset = 0

    def _scroll(self, rows: int) -> None:
        """Move the body, never past its first row or its last."""
        _, body = self.lines(max(1, self.rect.width - 4))
        furthest = max(0, len(body) - self._body_rows)
        self.offset = min(max(0, self.offset + rows), furthest)

    def _move_day(self, key: str) -> None:
        """Move the chosen calendar day: a day for up and down, a week for left and right."""
        step = {"left": -7, "right": 7, "up": -1, "down": 1}.get(key)
        earliest = charts.first_day(self.today, charts.weeks_that_fit(max(1, self.rect.width - 4)))
        if key == "home":
            self.selected = earliest
        elif key == "end":
            self.selected = self.today
        elif step is not None:
            self.selected = min(self.today, max(earliest, self.selected + timedelta(days=step)))

    # -- painting -----------------------------------------------------------
    def style_of(self, role: str) -> Style:
        """Return how a role is painted in the active theme."""
        theme = self.theme
        page = theme.surface_alt
        lum = relative_luminance(page)
        dark = lum is None or lum < 0.5
        if role.startswith("heat"):
            chosen = role.endswith("*")
            level = int(role.removeprefix("heat").removesuffix("*"))
            if level == 0:
                colour = blend(page, theme.text, 0.14)
            else:
                colour = blend(page, heat_colour(theme), HEAT[level])
            # The day the arrow keys are on sits on a neutral lift of the page: the ramp's own colours are the data,
            # and a tinted ground would pull the cell towards one of its neighbours.
            ground = blend(page, theme.text, 0.24 if dark else 0.18) if chosen else page
            return Style(foreground=colour, background=ground, bold=chosen)
        reasoning = "#c084fc" if dark else "#7c3aed"
        rank_top = "#fbbf24" if dark else "#b45309"
        cached = "#45b8ac" if dark else "#0d9488"
        colours = {
            "text": theme.text,
            "heading": theme.text,
            "value": theme.text,
            "subtle": theme.subtle,
            "muted": theme.muted,
            "accent": theme.accent_bright,
            "rank_top": rank_top,
            "reasoning": reasoning,
            "input": theme.accent,
            "output": theme.warning,
            "cached": cached,
            "cached_value": cached,
            "input_label": blend(theme.muted, theme.accent, 0.72),
            "output_label": blend(theme.muted, theme.warning, 0.72),
            "cached_label": blend(theme.muted, cached, 0.72),
            "track": blend(page, theme.text, 0.24),
        }
        bold = role in ("heading", "value", "rank_top")
        return Style(foreground=colours.get(role, theme.text), background=page, bold=bold)

    def render(self, canvas) -> None:
        """Fill the page, then draw the unified tab bar, rule, totals, scrolling body, and key footer."""
        if self.rect.empty:
            self._tab_hitboxes.clear()
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x = rect.x + 2
        room = max(0, rect.width - 4)
        if rect.height < 3:
            self._tab_hitboxes.clear()
            draw_key_footer(
                canvas, theme, x, rect.bottom - 1, room, self._footer_candidates(scrollable=False), background=surface
            )
            return

        tabs = (
            TabItem("Models", len(self.ledger.models)),
            TabItem("Sessions", len(self.ledger.sessions)),
            TabItem("Calendar"),
        )
        right_spans: tuple[Span, ...] = ()
        if self.workspace:
            ws_budget = max(12, min(32, room // 3))
            right_spans = (
                Span(tail_text(self.workspace, ws_budget), Style(foreground=theme.muted, background=surface)),
            )
        draw_tab_bar(
            canvas,
            theme,
            x,
            rect.y + 1,
            room,
            title="Usage",
            tabs=tabs,
            active=self.tab,
            right_spans=right_spans,
            background=surface,
            hitboxes=self._tab_hitboxes,
        )
        rule_y = rect.y + 2
        if rule_y < rect.bottom - 1:
            draw_rule(canvas, theme, x, rule_y, room, background=surface)

        head, body = self.lines(room)
        head_y = rect.y + 3
        for row, line in enumerate(head):
            if head_y + row >= rect.bottom - 1:
                break
            self._draw(canvas, x, head_y + row, line, room)
        top = head_y + len(head) + 1
        footer_y = rect.bottom - 1
        bottom_rule_y = footer_y - 1
        has_bottom_rule = bottom_rule_y > top + 2
        body_end = bottom_rule_y if has_bottom_rule else footer_y
        self._body_rows = max(0, body_end - top)
        self.offset = min(self.offset, max(0, len(body) - self._body_rows))
        for row, line in enumerate(body[self.offset : self.offset + self._body_rows]):
            self._draw(canvas, x, top + row, line, room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, bottom_rule_y, room, background=surface)
            if len(body) > self._body_rows:
                shown_end = min(len(body), self.offset + self._body_rows)
                pos_tag = f" {self.offset + 1}-{shown_end}/{len(body)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        bottom_rule_y,
                        pos_tag,
                        Style(foreground=theme.muted, background=surface),
                        max_width=tag_w,
                    )
        draw_key_footer(
            canvas,
            theme,
            x,
            footer_y,
            room,
            self._footer_candidates(scrollable=len(body) > self._body_rows),
            background=surface,
        )

    def _footer_candidates(self, *, scrollable: bool) -> tuple[tuple[KeyHint, ...], ...]:
        if self.tab_name == "Calendar":
            return (
                (("Tab / 1-3", "switch"), ("\u2190\u2192\u2191\u2193", "choose day"), ("Esc", "back")),
                (("Tab", "switch"), ("arrows", "day"), ("Esc", "back")),
                (("Tab", "switch"), ("Esc", "back")),
            )
        if scrollable:
            return (
                (("Tab / 1-3", "switch"), ("\u2191\u2193", "scroll"), ("Esc", "back")),
                (("Tab", "switch"), ("\u2191\u2193", "scroll"), ("Esc", "back")),
                (("Tab", "switch"), ("Esc", "back")),
            )
        return (
            (("Tab / 1-3", "switch"), ("Esc", "back")),
            (("Tab", "switch"), ("Esc", "back")),
        )

    def _draw(self, canvas, x: int, y: int, line: charts.Line, room: int) -> None:
        """Draw one line of roles from ``x``, stopping at the edge of the page."""
        used = 0
        for text, role in line:
            if used >= room:
                break
            used += canvas.draw_text(x + used, y, text, self.style_of(role), max_width=room - used)
