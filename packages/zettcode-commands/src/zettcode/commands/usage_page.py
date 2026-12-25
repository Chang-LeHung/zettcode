"""The page ``/usage`` opens: where the tokens went, by model, by session, and by day."""

from __future__ import annotations

import asyncio
import colorsys
from collections.abc import Awaitable, Callable
from datetime import date, timedelta

from zettcode.presenters import usage_charts as charts
from zettcode.sdk.translation import (
    TIME_WINDOWS,
    slice_global_usage,
    slice_workspace_usage,
    workspace_usage_for,
)
from zettcode.sdk.types import GlobalUsage, WorkspaceUsage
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

#: The single-workspace tabs, in the order Tab walks through them.
TABS = ("Models", "Sessions", "Calendar")

#: The tabs when global multi-workspace data is available.
ALL_TABS = ("Models", "Sessions", "Calendar", "All Models", "Workspaces")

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
    """A full-screen page showing workspace and global token usage.

    Shape::

        Usage   Models  Sessions  Calendar  All Models  Workspaces    Workspace ~/api · g
        ─────────────────────────────────────────────────────────────────────────────────
         Workspace  ~/api   1.2B tokens   ↑ in ...   ↓ out ...   ⚡ cached ...
        <body>                                                        <- scrolls
        Tab / 1-5 switch · s sort · g global · ↑↓ scroll · Esc back   <- footer

    **Models** shows the active workspace's models with a Braille donut chart and detail
    bars, **Sessions** and **Calendar** show sessions and a GitHub-style weekly heatmap
    (toggleable between this workspace and global via ``g``), **All Models** aggregates
    every model across all workspaces, and **Workspaces** ranks workspaces with a donut
    share chart and detail bars.
    """

    def __init__(
        self,
        ledger: WorkspaceUsage,
        *,
        workspace: str = "",
        workspace_path: str | None = None,
        global_ledger: GlobalUsage | None = None,
        load_global: Callable[[], Awaitable[GlobalUsage]] | None = None,
        scope: str = "workspace",
        window: str = "all",
        on_cancel: Callable[[], None] | None = None,
        today: date | None = None,
        tab: str = TABS[0],
    ) -> None:
        """Hold the ledger to draw and start on one tab.

        Args:
            ledger: What the current workspace has spent.
            workspace: Compact path shown beside the title, so the page says whose usage it is.
            workspace_path: Resolved canonical path of the current workspace, used to highlight
                it inside the global ``Workspaces`` ranking.
            global_ledger: Preloaded usage aggregated across all workspaces, if already fetched.
            load_global: Async loader called lazily the first time the user opens the global
                scope or ``Workspaces`` tab.
            scope: Starting scope for ``Sessions``/``Calendar`` (``"workspace"`` or ``"global"``).
            window: Starting time window (``"all"``, ``"30d"``, ``"7d"``, or ``"today"``).
            on_cancel: Called on Escape instead of the page popping itself, for an owner that
                keeps its own screen stack; most callers leave it out.
            today: The last day the calendar draws; the real date when omitted.
            tab: Which tab opens first.
        """
        super().__init__()
        self.ledger = ledger
        self.workspace = workspace
        self.workspace_path = workspace_path
        self.global_ledger = global_ledger
        self._load_global = load_global
        self._has_global = global_ledger is not None or load_global is not None
        self._tabs = ALL_TABS if self._has_global else TABS
        self.scope = "global" if scope == "global" and self._has_global else "workspace"
        window_keys = [key for key, _ in TIME_WINDOWS]
        self.window_index = window_keys.index(window) if window in window_keys else 0
        self.sort_index = 0
        self.model_sort_index = 0
        self.selected_workspace = 0
        self.inspected_workspace: str | None = None
        self._inspected_ledger: WorkspaceUsage | None = None
        self._ws_slice_cache: tuple[tuple[int, str, date], WorkspaceUsage] | None = None
        self._global_slice_cache: tuple[tuple[int, str, date], GlobalUsage] | None = None
        self._style_cache: tuple[Theme, dict[str, Style]] | None = None
        self.on_cancel = on_cancel
        self.today = today or date.today()
        self.tab = self._tabs.index(tab) if tab in self._tabs else 0
        self.selected = self.today
        self.offset = 0
        self._body_rows = 0
        self._tab_hitboxes: list[TabHitbox] = []
        self._scope_hitbox: tuple[int, int] | None = None
        self._closed = False
        self._load_task: asyncio.Task[None] | None = None
        self._load_error: str | None = None
        if self._needs_global():
            self._ensure_global_loaded()

    @property
    def focusable(self) -> bool:
        """Take the keyboard when the page opens, so its keys work without a click."""
        return True

    @property
    def tab_name(self) -> str:
        """Return the name of the open tab."""
        return self._tabs[self.tab]

    @property
    def window(self) -> str:
        """Return the active time window key (``all``, ``30d``, ``7d``, or ``today``)."""
        return TIME_WINDOWS[self.window_index][0]

    @property
    def window_label(self) -> str:
        """Return the display label for the active time window."""
        return TIME_WINDOWS[self.window_index][1]

    @property
    def sort_by(self) -> str:
        """Return the active sort key for the ``Workspaces`` tab."""
        return charts.WORKSPACE_SORTS[self.sort_index][0]

    @property
    def model_sort_by(self) -> str:
        """Return the active sort key for ``Models`` and ``All Models`` tabs."""
        return charts.MODEL_SORTS[self.model_sort_index][0]

    def _effective_workspace_ledger(self) -> WorkspaceUsage:
        base = self._inspected_ledger if self._inspected_ledger is not None else self.ledger
        key = (id(base), self.window, self.today)
        if self._ws_slice_cache is not None and self._ws_slice_cache[0] == key:
            return self._ws_slice_cache[1]
        sliced = slice_workspace_usage(base, self.window, self.today)
        self._ws_slice_cache = (key, sliced)
        return sliced

    def _effective_global_ledger(self) -> GlobalUsage | None:
        if self.global_ledger is None:
            return None
        key = (id(self.global_ledger), self.window, self.today)
        if self._global_slice_cache is not None and self._global_slice_cache[0] == key:
            return self._global_slice_cache[1]
        sliced = slice_global_usage(self.global_ledger, self.window, self.today)
        self._global_slice_cache = (key, sliced)
        return sliced

    def _is_global_view(self) -> bool:
        """Return whether the currently open tab is showing global (all-workspaces) data."""
        if not self._has_global:
            return False
        if self.tab_name in ("All Models", "Workspaces"):
            return True
        if self.tab_name == "Models" or self.inspected_workspace is not None:
            return False
        return self.scope == "global"

    def _needs_global(self) -> bool:
        return self._is_global_view()

    def _scope_badge(self, base: str) -> str:
        return f"{base} \u00b7 {self.window_label}" if self.window != "all" else base

    def _ensure_global_loaded(self) -> None:
        if (
            self.global_ledger is not None
            or self._load_global is None
            or self._load_task is not None
            or self._closed
            or self._load_error is not None
        ):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._load_error = None
        self._load_task = asyncio.create_task(self._fetch_global())

    async def _fetch_global(self) -> None:
        try:
            assert self._load_global is not None
            loaded = await self._load_global()
            if self._closed:
                return
            self.global_ledger = loaded
            self._load_error = None
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - keep the page interactive and allow retry
            self._load_error = str(error)
        finally:
            self._load_task = None
            if not self._closed and self.app is not None:
                self.app.invalidate()

    # -- content ------------------------------------------------------------
    def lines(self, width: int) -> tuple[list[charts.Line], list[charts.Line]]:
        """Return the open tab's fixed heading lines and its scrolling body."""
        if self._is_global_view():
            self._ensure_global_loaded()
            global_data = self._effective_global_ledger()
            if global_data is None:
                if self._load_error is not None:
                    return [], [[(f"Could not load global usage: {self._load_error} (press g to retry).", "muted")]]
                return [], [[("Loading usage across all workspaces\u2026", "muted")]]
            ws_count = len(global_data.workspaces)
            ws_word = "workspace" if ws_count == 1 else "workspaces"
            global_label = f"{ws_count} {ws_word}"
            badge = self._scope_badge("Global")
            if self.tab_name == "Workspaces":
                if ws_count:
                    self.selected_workspace = min(max(0, self.selected_workspace), ws_count - 1)
                else:
                    self.selected_workspace = 0
                return charts.workspaces_tab(
                    global_data,
                    width,
                    current_workspace=self.workspace_path,
                    scope_tag=badge,
                    sort_by=self.sort_by,
                    selected_index=self.selected_workspace if ws_count else None,
                )
            if self.tab_name == "All Models":
                return charts.models_tab(
                    global_data,
                    width,
                    scope_label=global_label,
                    scope_tag=badge,
                    workspaces=ws_count,
                    sort_by=self.model_sort_by,
                )
            if self.tab_name == "Sessions":
                return charts.sessions_tab(
                    global_data,
                    width,
                    show_workspace=True,
                    scope_label=global_label,
                    scope_tag=badge,
                    workspaces=ws_count,
                )
            head, body, _, _ = charts.calendar_tab(
                global_data,
                width,
                self.today,
                self.selected,
                scope_label=global_label,
                scope_tag=badge,
                workspaces=ws_count,
                window=self.window,
            )
            return head, body

        ws_ledger = self._effective_workspace_ledger()
        if self.inspected_workspace is not None:
            ws_title = charts.workspace_display_path(self.inspected_workspace)
            scope_tag: str | None = self._scope_badge("Inspect")
            scope_label = tail_text(ws_title, max(12, min(40, width // 2)))
        elif self._has_global:
            ws_title = self.workspace or "This workspace"
            scope_tag = self._scope_badge("Workspace")
            scope_label = tail_text(ws_title, max(12, min(40, width // 2)))
        else:
            scope_tag = self.window_label if self.window != "all" else None
            scope_label = "All models"
        if self.tab_name == "Models":
            return charts.models_tab(
                ws_ledger,
                width,
                scope_label=scope_label,
                scope_tag=scope_tag,
                sort_by=self.model_sort_by,
            )
        if self.tab_name == "Sessions":
            return charts.sessions_tab(
                ws_ledger,
                width,
                show_workspace=None if self.inspected_workspace is None else False,
                scope_label=scope_label,
                scope_tag=scope_tag,
            )
        head, body, _, _ = charts.calendar_tab(
            ws_ledger,
            width,
            self.today,
            self.selected,
            scope_label=scope_label,
            scope_tag=scope_tag,
            window=self.window,
        )
        return head, body

    # -- input --------------------------------------------------------------
    def _stop_loading(self) -> None:
        self._closed = True
        if self._load_task is not None:
            self._load_task.cancel()
            self._load_task = None

    def on_unmount(self) -> None:
        """Cancel any in-flight global load if the screen stack unmounts the page directly."""
        self._stop_loading()

    def close(self) -> None:
        """Leave the page: through the owner's callback when it gave one, else by popping itself."""
        self._stop_loading()
        if self.on_cancel is not None:
            self.on_cancel()
        elif self.app is not None and self.app.screens.top.widget is self:
            self.app.pop_screen()
            self.app.request_layout()

    def capture_event(self, event, host) -> bool:
        """Exit workspace drill-down on Escape first, otherwise close the page."""
        if isinstance(event, KeyEvent) and event.key == "escape":
            if self.inspected_workspace is not None:
                self._exit_inspect()
                host.invalidate()
                return True
            self.close()
            return True
        return False

    def handle(self, event, host) -> bool:
        """Switch tabs, toggle scope, change workspace sort, scroll, or choose a calendar day."""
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
                if self._scope_hitbox is not None:
                    s_start, s_end = self._scope_hitbox
                    if s_start <= event.x < s_end:
                        self._toggle_scope()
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
            self._open((self.tab + (1 if key == "tab" else -1)) % len(self._tabs))
        elif key in ("1", "2", "3", "4", "5") and int(key) <= len(self._tabs):
            self._open(int(key) - 1)
        elif key == "t":
            self.window_index = (self.window_index + 1) % len(TIME_WINDOWS)
            self.selected_workspace = 0
            self.offset = 0
        elif key == "backspace" and self.inspected_workspace is not None:
            self._exit_inspect()
        elif key == "enter" and self.tab_name == "Workspaces":
            self._enter_workspace()
        elif key == "g" and self._has_global:
            self._toggle_scope()
        elif key == "s" and self.tab_name == "Workspaces":
            self.sort_index = (self.sort_index + 1) % len(charts.WORKSPACE_SORTS)
            self.selected_workspace = 0
            self.offset = 0
        elif key == "s" and self.tab_name in ("Models", "All Models"):
            self._cycle_model_sort()
        elif self.tab_name == "Workspaces" and key in ("up", "k", "down", "j", "home", "end", "page_up", "page_down"):
            self._move_workspace(key)
        elif self.tab_name == "Calendar" and key in ("left", "right", "up", "down", "home", "end"):
            self._move_day(key)
        elif key in ("left", "right"):
            self._open((self.tab + (1 if key == "right" else -1)) % len(self._tabs))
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
        if self.tab_name in ("All Models", "Workspaces"):
            self.inspected_workspace = None
            self._inspected_ledger = None
            self._ws_slice_cache = None
        if self._needs_global():
            self._ensure_global_loaded()

    def _enter_workspace(self) -> None:
        """Drill into the currently highlighted workspace from the ``Workspaces`` table."""
        global_data = self._effective_global_ledger()
        if global_data is None or self.global_ledger is None or not global_data.workspaces:
            return
        ranked = charts.ranked_workspaces(global_data, self.sort_by)
        idx = min(max(0, self.selected_workspace), len(ranked) - 1)
        target = ranked[idx].workspace
        full = workspace_usage_for(self.global_ledger, target)
        if full is None:
            return
        self.inspected_workspace = target
        self._inspected_ledger = full
        self._ws_slice_cache = None
        self.tab = 0
        self.offset = 0

    def _cycle_model_sort(self) -> None:
        """Advance model sort order, skipping timing sorts when no model has timing data."""
        active: WorkspaceUsage | GlobalUsage | None = (
            self._effective_global_ledger() if self._is_global_view() else self._effective_workspace_ledger()
        )
        has_timing = active is not None and any(
            m.tokens.duration_ns > 0 or m.tokens.avg_ttft_s is not None or m.tokens.tokens_per_second is not None
            for m in active.models
        )
        total = len(charts.MODEL_SORTS)
        for _ in range(total):
            self.model_sort_index = (self.model_sort_index + 1) % total
            if has_timing or charts.MODEL_SORTS[self.model_sort_index][0] not in ("speed", "time"):
                break
        self.offset = 0

    def _exit_inspect(self) -> None:
        """Leave workspace drill-down and return to the ``Workspaces`` table."""
        self.inspected_workspace = None
        self._inspected_ledger = None
        self._ws_slice_cache = None
        if "Workspaces" in self._tabs:
            self.tab = self._tabs.index("Workspaces")
        self._ensure_workspace_visible()

    def _ensure_workspace_visible(self) -> None:
        """Adjust ``offset`` so ``selected_workspace`` sits inside the visible body viewport."""
        global_data = self._effective_global_ledger()
        count = len(global_data.workspaces) if global_data is not None else 0
        if count <= 0:
            self.offset = 0
            return
        self.selected_workspace = min(max(0, self.selected_workspace), count - 1)
        if self.selected_workspace == 0:
            self.offset = 0
            return
        _, body = self.lines(max(1, self.rect.width - 4))
        row_index = max(0, len(body) - count + self.selected_workspace)
        if self._body_rows > 0:
            if row_index < self.offset:
                self.offset = row_index
            elif row_index >= self.offset + self._body_rows:
                self.offset = row_index - self._body_rows + 1
            furthest = max(0, len(body) - self._body_rows)
            self.offset = min(max(0, self.offset), furthest)

    def _move_workspace(self, key: str) -> None:
        """Move the selection cursor in the ``Workspaces`` table and keep it scrolled into view."""
        global_data = self._effective_global_ledger()
        count = len(global_data.workspaces) if global_data is not None else 0
        if count <= 0:
            return
        step_page = max(1, self._body_rows - 1)
        if key in ("up", "k"):
            self.selected_workspace = max(0, self.selected_workspace - 1)
        elif key in ("down", "j"):
            self.selected_workspace = min(count - 1, self.selected_workspace + 1)
        elif key == "page_up":
            self.selected_workspace = max(0, self.selected_workspace - step_page)
        elif key == "page_down":
            self.selected_workspace = min(count - 1, self.selected_workspace + step_page)
        elif key == "home":
            self.selected_workspace = 0
        elif key == "end":
            self.selected_workspace = count - 1
        self._ensure_workspace_visible()

    def _toggle_scope(self) -> None:
        """Switch between current-workspace and all-workspaces views."""
        if not self._has_global:
            return
        if self.inspected_workspace is not None:
            self._exit_inspect()
            return
        if self.tab_name == "Models":
            self._open(self._tabs.index("All Models"))
            return
        if self.tab_name in ("All Models", "Workspaces"):
            if self._load_error is not None and self.global_ledger is None:
                self._load_error = None
                self._ensure_global_loaded()
                return
            self.scope = "workspace"
            self._open(0)
            return
        if self.scope == "global" and self._load_error is not None and self.global_ledger is None:
            self._load_error = None
            self._ensure_global_loaded()
            return
        self.scope = "global" if self.scope == "workspace" else "workspace"
        self.offset = 0
        if self._needs_global():
            self._ensure_global_loaded()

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
        """Return how a role is painted in the active theme, cached per theme and role."""
        theme = self.theme
        cached = self._style_cache
        if cached is None or cached[0] is not theme:
            styles: dict[str, Style] = {}
            self._style_cache = (theme, styles)
        else:
            styles = cached[1]
        style = styles.get(role)
        if style is not None:
            return style
        style = self._compute_style(role, theme)
        styles[role] = style
        return style

    def _compute_style(self, role: str, theme: Theme) -> Style:
        """Build one role's style for ``theme``, blending its colours once."""
        page = theme.surface_alt
        lum = relative_luminance(page)
        dark = lum is None or lum < 0.5
        if role.startswith("sel:"):
            base = self.style_of(role.removeprefix("sel:"))
            ground = blend(page, theme.accent, 0.18 if dark else 0.14)
            return Style(foreground=base.foreground, background=ground, bold=base.bold)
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
        if role.startswith("cool"):
            level = int(role.removeprefix("cool"))
            cached_base = "#45b8ac" if dark else "#0d9488"
            if level == 0:
                colour = blend(page, theme.text, 0.14)
            else:
                colour = blend(page, cached_base, HEAT[level])
            return Style(foreground=colour, background=page)
        if role == "scope_ws":
            return Style(foreground=theme.text, background=blend(page, theme.text, 0.16), bold=True)
        if role == "scope_global":
            return Style(foreground=theme.accent_bright, background=blend(page, theme.accent, 0.26), bold=True)
        reasoning = "#c084fc" if dark else "#7c3aed"
        rank_top = "#fbbf24" if dark else "#b45309"
        cached = "#45b8ac" if dark else "#0d9488"
        pie_sky = "#38bdf8" if dark else "#0284c7"
        pie_rose = "#fb7185" if dark else "#e11d48"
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
            "pie0": theme.accent,
            "pie1": pie_sky,
            "pie2": theme.warning,
            "pie3": reasoning,
            "pie4": pie_rose,
            "pie5": cached,
            "pie_other": theme.muted,
        }
        bold = role in ("heading", "value", "rank_top")
        return Style(foreground=colours.get(role, theme.text), background=page, bold=bold)

    def render(self, canvas) -> None:
        """Fill the page, then draw the unified tab bar, rule, totals, scrolling body, and key footer."""
        if self.rect.empty:
            self._tab_hitboxes.clear()
            self._scope_hitbox = None
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x = rect.x + 2
        room = max(0, rect.width - 4)
        if rect.height < 3:
            self._tab_hitboxes.clear()
            self._scope_hitbox = None
            draw_key_footer(
                canvas, theme, x, rect.bottom - 1, room, self._footer_candidates(scrollable=False), background=surface
            )
            return

        ws_ledger = self._effective_workspace_ledger()
        global_ledger = self._effective_global_ledger()
        sessions_ledger = (
            global_ledger
            if (self._has_global and self.scope == "global" and self.inspected_workspace is None)
            else ws_ledger
        )
        sessions_count = len(sessions_ledger.sessions) if sessions_ledger is not None else None
        tab_items: list[TabItem] = [
            TabItem("Models", len(ws_ledger.models)),
            TabItem("Sessions", sessions_count),
            TabItem("Calendar"),
        ]
        if self._has_global:
            all_models_count = len(global_ledger.models) if global_ledger is not None else None
            ws_count = len(global_ledger.workspaces) if global_ledger is not None else None
            tab_items.append(TabItem("All Models", all_models_count))
            tab_items.append(TabItem("Workspaces", ws_count))

        right_spans = self._right_header_spans(theme, surface, room)
        full_strip = draw_tab_bar(
            canvas,
            theme,
            x,
            rect.y + 1,
            room,
            title="Usage",
            tabs=tuple(tab_items),
            active=self.tab,
            right_spans=right_spans,
            background=surface,
            hitboxes=self._tab_hitboxes,
        )
        self._scope_hitbox = None
        if self._has_global and right_spans and full_strip:
            right_width = sum(display_width(span.text) for span in right_spans)
            tabs_end = self._tab_hitboxes[-1][1] if self._tab_hitboxes else x
            right_edge = x + room
            if tabs_end + 2 + right_width <= right_edge:
                self._scope_hitbox = (right_edge - right_width, right_edge)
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

    def _right_header_spans(self, theme: Theme, surface: str, room: int) -> tuple[Span, ...]:
        ws_budget = max(12, min(36, room // 3))
        win_suffix = f" \u00b7 {self.window_label}" if self.window != "all" else ""
        if self._has_global:
            if self.inspected_workspace is not None:
                ws_label = tail_text(charts.workspace_display_path(self.inspected_workspace), max(8, ws_budget - 12))
                return (
                    Span("Inspect ", Style(foreground=theme.warning, background=surface, bold=True)),
                    Span(ws_label, Style(foreground=theme.text, background=surface)),
                    Span(f"{win_suffix} \u00b7 esc", Style(foreground=theme.muted, background=surface)),
                )
            if self._is_global_view():
                global_data = self._effective_global_ledger()
                label = "Global"
                if global_data is not None:
                    label = f"Global ({len(global_data.workspaces)} ws)"
                return (
                    Span(label, Style(foreground=theme.accent_bright, background=surface, bold=True)),
                    Span(f"{win_suffix} \u00b7 g", Style(foreground=theme.muted, background=surface)),
                )
            ws_label = tail_text(self.workspace or "This workspace", max(8, ws_budget - 10))
            return (
                Span("Workspace ", Style(foreground=theme.muted, background=surface)),
                Span(ws_label, Style(foreground=theme.subtle, background=surface)),
                Span(f"{win_suffix} \u00b7 g", Style(foreground=theme.muted, background=surface)),
            )
        if self.workspace:
            text = tail_text(self.workspace, ws_budget) + win_suffix
            return (Span(text, Style(foreground=theme.muted, background=surface)),)
        return ()

    def _footer_candidates(self, *, scrollable: bool) -> tuple[tuple[KeyHint, ...], ...]:
        tab_key = f"Tab / 1-{len(self._tabs)}"
        esc_label = "workspaces" if self.inspected_workspace is not None else "back"
        window_hint: KeyHint = ("t", f"range:{self.window_label}")
        scope_hint: tuple[KeyHint, ...] = (
            (
                (
                    "g",
                    "workspaces" if self.inspected_workspace else ("workspace" if self._is_global_view() else "global"),
                ),
            )
            if self._has_global
            else ()
        )
        if self.tab_name == "Workspaces":
            return (
                (
                    (tab_key, "switch"),
                    ("Enter", "inspect"),
                    ("s", "sort"),
                    window_hint,
                    *scope_hint,
                    ("Esc", esc_label),
                ),
                (("Tab", "switch"), ("Enter", "inspect"), ("s", "sort"), ("t", "range"), ("Esc", esc_label)),
                (("Tab", "switch"), ("Enter", "inspect"), ("Esc", esc_label)),
            )
        if self.tab_name in ("Models", "All Models"):
            scroll_hint: tuple[KeyHint, ...] = (("\u2191\u2193", "scroll"),) if scrollable else ()
            return (
                ((tab_key, "switch"), ("s", "sort"), window_hint, *scope_hint, *scroll_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("s", "sort"), ("t", "range"), *scope_hint, ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
            )
        if self.tab_name == "Calendar":
            return (
                (
                    (tab_key, "switch"),
                    window_hint,
                    *scope_hint,
                    ("\u2190\u2192\u2191\u2193", "choose day"),
                    ("Esc", esc_label),
                ),
                (("Tab", "switch"), ("t", "range"), *scope_hint, ("arrows", "day"), ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
            )
        if scrollable:
            return (
                ((tab_key, "switch"), window_hint, *scope_hint, ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), ("t", "range"), ("\u2191\u2193", "scroll"), ("Esc", esc_label)),
                (("Tab", "switch"), ("Esc", esc_label)),
            )
        return (
            ((tab_key, "switch"), window_hint, *scope_hint, ("Esc", esc_label)),
            (("Tab", "switch"), ("Esc", esc_label)),
        )

    def _draw(self, canvas, x: int, y: int, line: charts.Line, room: int) -> None:
        """Draw one line of roles from ``x``, stopping at the edge of the page."""
        used = 0
        for text, role in line:
            if used >= room:
                break
            used += canvas.draw_text(x + used, y, text, self.style_of(role), max_width=room - used)
