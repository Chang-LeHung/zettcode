"""Collapsible left sidebar listing workspaces and mixed concurrent sessions."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time
from typing import Literal

from zettcode.app.agent.workbench import HISTORY_PAGE_STEP, TuiSessionState, WorkbenchState
from zettcode.tui import (
    ELLIPSIS,
    SEPARATOR,
    SPINNER,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Size,
    Span,
    Style,
    TextEvent,
    Theme,
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate
from zettcode.wording import UNTITLED_SESSION

#: Compact harness badges so mixed sessions stay legible in a narrow sidebar.
_HARNESS_TAGS: dict[str, str] = {
    "codex": "cx",
    "claude-code": "cl",
    "agy": "ag",
}
_SCROLLBAR_COLS = 2
_TIME_MIN_WIDTH = 30
_HintPair = tuple[str, str]
_HINT_SEPARATOR = f" {SEPARATOR} "
_HINT_SEPARATOR_WIDTH = display_width(_HINT_SEPARATOR)
#: Columns a second the sliding hint moves left, and seconds it holds at the left edge before leaving.
#: The speed is high enough that the frame loop can paint a column at a time instead of jumping between sparse
#: timer ticks, which is what reads as stutter.
_HINT_SLIDE_SPEED = 30.0
_HINT_SLIDE_HOLD = 1.2
#: Slack applied to the slide's clock arithmetic so an exact column boundary lands on the later phase.
_HINT_EPSILON = 1e-6


def _hint_key(value: str, default: str) -> str:
    """Return a displayable footer key: empty when explicitly unbound, else the value or its default."""
    if value == "(unbound)":
        return ""
    return value or default


@dataclass(frozen=True, slots=True)
class SidebarRow:
    """One rendered row in the workspace sidebar."""

    kind: Literal["workspace", "session", "more", "less", "add"]
    workspace: Path | None = None
    session_key: str | None = None
    hidden_count: int = 0

    @property
    def identity(self) -> tuple[str, Path | None, str | None]:
        return (self.kind, self.workspace, self.session_key)


def _compact_age(timestamp: float, *, now: float) -> tuple[str, float | None]:
    """Return a compact 2-4 cell relative age string and age in seconds."""
    if not math.isfinite(timestamp) or timestamp <= 0.0:
        return "", None
    age = max(0.0, now - timestamp)
    seconds = int(age)
    if seconds < 60:
        return "now", age
    if seconds < 3600:
        return f"{seconds // 60}m", age
    if seconds < 86_400:
        return f"{seconds // 3600}h", age
    days = seconds // 86_400
    if days < 14:
        return f"{days}d", age
    if days < 60:
        return f"{days // 7}w", age
    if days < 365:
        return f"{days // 30}mo", age
    return f"{days // 365}y", age


def _age_colour(theme: Theme, age_seconds: float | None, *, selected: bool = False) -> str:
    if selected:
        return blend(theme.subtle, theme.text, 0.65)
    if age_seconds is None:
        return theme.muted
    if age_seconds < 3600:
        return theme.accent
    if age_seconds < 86_400:
        return theme.subtle
    return theme.muted


def _harness_badge(session: TuiSessionState, theme: Theme, *, selected: bool = False) -> tuple[str, str] | None:
    if session.runtime_kind != "external" or not session.harness_id:
        return None
    short = _HARNESS_TAGS.get(session.harness_id, session.harness_id[:4])
    if session.harness_id == "claude-code":
        return short, theme.accent
    if session.harness_id == "codex":
        return short, theme.addition
    if session.harness_id == "agy":
        return short, theme.warning
    return short, blend(theme.subtle, theme.text, 0.65) if selected else theme.subtle


def _rollup_spans(
    attn: int,
    work: int,
    unread: int,
    theme: Theme,
    *,
    bg: str | None,
) -> tuple[Span, ...]:
    """Build coloured live-status count spans (attention, working, unread)."""
    spans: list[Span] = []
    if attn:
        spans.append(Span(f"{attn}!", Style(foreground=theme.warning, background=bg, bold=True)))
    if work:
        if spans:
            spans.append(Span(" ", Style(background=bg)))
        spans.append(Span(f"{work}⚡", Style(foreground=theme.accent, background=bg, bold=True)))
    if unread:
        if spans:
            spans.append(Span(" ", Style(background=bg)))
        spans.append(Span(f"{unread}●", Style(foreground=theme.addition, background=bg, bold=True)))
    return tuple(spans)


class WorkspaceSidebar(Widget):
    """Two-level workspace and session tree that holds the focused or hovered row in place."""

    def __init__(
        self,
        workbench: WorkbenchState,
        *,
        on_activate: Callable[[str], None],
        on_new_session: Callable[[Path], None],
        on_toggle_collapse: Callable[[Path], None],
        on_toggle_show_all: Callable[[Path], None],
        on_toggle_pin_workspace: Callable[[Path], None],
        on_toggle_pin_session: Callable[[str], None],
        on_close_session: Callable[[str], None],
        on_add_workspace: Callable[[], None],
        on_leave: Callable[[], None],
        on_collapse_history: Callable[[Path], None] | None = None,
        on_collapse_all: Callable[[], None] | None = None,
        on_resize: Callable[[int], None] | None = None,
        on_rename_session: Callable[[str, str], None] | None = None,
        shortcut_hints: Callable[[], tuple[tuple[_HintPair, ...], tuple[_HintPair, ...]]] | None = None,
        shortcut_index: Callable[[], int] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__()
        self.workbench = workbench
        self._on_activate = on_activate
        self._on_new_session = on_new_session
        self._on_toggle_collapse = on_toggle_collapse
        self._on_toggle_show_all = on_toggle_show_all
        self._on_toggle_pin_workspace = on_toggle_pin_workspace
        self._on_toggle_pin_session = on_toggle_pin_session
        self._on_close_session = on_close_session
        self._on_add_workspace = on_add_workspace
        self._on_leave = on_leave
        self._on_collapse_history = on_collapse_history
        self._on_collapse_all = on_collapse_all
        self._on_resize = on_resize
        self._on_rename_session = on_rename_session
        self._clock: Callable[[], float] = clock if clock is not None else getattr(workbench, "_clock", time)
        self._selected: tuple[str, Path | None, str | None] | None = None
        self._scroll_top = 0
        self._follow_selection = True
        self._focused = False
        self._hovered = False
        self._pointer: tuple[int, int] | None = None
        self._scrollbar_grab: int | None = None
        self._spinner_index = 0
        self._last_spinner_at = 0.0
        self._new_hitboxes: dict[int, tuple[int, int, Path]] = {}
        self._fold_all_hitbox: tuple[int, int, int] | None = None
        self._scrollbar_visible = False
        self._renaming_key: str | None = None
        self._rename_text: str = ""
        self._rename_cursor: int = 0
        self._hint_focus = "Shift+Tab"
        self._hint_toggle = "Ctrl+\\"
        self._hint_chord = "Ctrl+X"
        self._shortcut_hints = shortcut_hints
        self._shortcut_index = shortcut_index if shortcut_index is not None else (lambda: 0)
        self._hint_token = f"sidebar-hints:{id(self)}"
        self._hint_animating = False
        self._hint_scroll_start: float | None = None
        self._hint_scroll_key: int | None = None
        self._hint_scroll_hints: tuple[_HintPair, ...] = ()
        self._hint_drawn_frame: tuple[_HintPair, int, int] | None = None

    @property
    def is_renaming(self) -> bool:
        """Whether a session title is currently being edited inline."""
        return self._renaming_key is not None

    def set_keybind_hints(self, *, focus: str, toggle: str, chord: str) -> None:
        """Update footer shortcut hints when the user customizes keybinds."""
        self._hint_focus = _hint_key(focus, "Shift+Tab")
        self._hint_toggle = _hint_key(toggle, "Ctrl+\\")
        self._hint_chord = _hint_key(chord, "Ctrl+X")
        self._request_repaint()

    def _request_repaint(self) -> None:
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    @property
    def focusable(self) -> bool:
        return True

    @property
    def selects_text(self) -> bool:
        return True

    def advance_spinner(self) -> bool:
        """Advance the working indicator frame when any session is actively working (throttled to ~8 Hz)."""
        _, working, _ = self.workbench.global_summary()
        if working <= 0:
            return False
        now = monotonic()
        if now - self._last_spinner_at < 0.12:
            return False
        self._last_spinner_at = now
        self._spinner_index = (self._spinner_index + 1) % len(SPINNER)
        self.invalidate()
        return True

    def clear_hover(self, host: Host) -> None:
        """Clear hover state and release the hovered row's anchor when the pointer leaves the sidebar."""
        if self._hovered:
            self._hovered = False
            self._pointer = None
            self._sync_freeze()
            host.invalidate()

    def clear_interaction_state(self) -> None:
        """Release hover/focus anchoring when the sidebar is hidden or collapsed by resize."""
        self._hovered = False
        self._focused = False
        self._pointer = None
        self._scrollbar_grab = None
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        self._release_hint_animation()
        self._reset_hint_scroll()
        self._sync_freeze()

    def build_rows(self) -> list[SidebarRow]:
        """Materialize the visible two-level workspace/session tree rows."""
        rows: list[SidebarRow] = []
        for ws_path in self.workbench.ordered_workspaces():
            entry = self.workbench.workspaces[ws_path]
            rows.append(SidebarRow("workspace", workspace=ws_path))
            if not entry.collapsed:
                visible, hidden = self.workbench.visible_sessions(ws_path)
                for session in visible:
                    rows.append(SidebarRow("session", workspace=ws_path, session_key=session.key))
                if hidden > 0 or entry.has_more_on_disk:
                    rows.append(SidebarRow("more", workspace=ws_path, hidden_count=hidden))
                if self.workbench.can_collapse_history(ws_path):
                    rows.append(SidebarRow("less", workspace=ws_path))
        rows.append(SidebarRow("add"))
        return rows

    def _selected_index(self, rows: list[SidebarRow]) -> int:
        if not rows:
            return 0
        if self._selected is not None:
            for idx, row in enumerate(rows):
                if row.identity == self._selected:
                    return idx
        active_key = self.workbench.active_session_key
        if active_key is not None:
            for idx, row in enumerate(rows):
                if row.kind == "session" and row.session_key == active_key:
                    self._selected = row.identity
                    return idx
        self._selected = rows[0].identity
        return 0

    def _ensure_visible(self, index: int, height: int) -> None:
        if height <= 0:
            return
        if index < self._scroll_top:
            self._scroll_top = index
        elif index >= self._scroll_top + height:
            self._scroll_top = index - height + 1

    def _row_under_pointer(self) -> SidebarRow | None:
        """Return the list row under the pointer, if it is over one."""
        pointer = self._pointer
        if pointer is None or self.rect.empty:
            return None
        x, y = pointer
        if not self.rect.contains(x, y):
            return None
        if self._scrollbar_visible and x >= self.rect.right - _SCROLLBAR_COLS:
            return None
        list_y, list_height = self._list_bounds()
        rel = y - list_y
        if rel < 0 or rel >= list_height:
            return None
        rows = self.build_rows()
        idx = self._scroll_top + rel
        if 0 <= idx < len(rows):
            return rows[idx]
        return None

    def _hover_row(self) -> SidebarRow | None:
        """Return the hovered row when it names a workspace; the add row has no anchor of its own."""
        row = self._row_under_pointer()
        return row if row is not None and row.workspace is not None else None

    def _sync_freeze(self, *, prefer_hover: bool = False) -> None:
        """Anchor the row the reader is on; the rest of the sidebar keeps sorting live around it.

        Only a workspace header or a session row is anchored: a ``more``/``less`` row holds its workspace
        header, and the add row falls back to the focused selection (or releases the anchor when nothing is
        selected).
        """
        target: SidebarRow | None = None
        if prefer_hover and self._hovered:
            target = self._hover_row()
        if target is None and self._focused:
            rows = self.build_rows()
            if rows:
                selected = rows[self._selected_index(rows)]
                if selected.workspace is not None:
                    target = selected
        if target is None and self._hovered:
            target = self._hover_row()
        if target is None or target.workspace is None:
            self.workbench.clear_sort_anchor()
            return
        self.workbench.set_sort_anchor(target.workspace, target.session_key if target.kind == "session" else None)

    def on_focus(self) -> None:
        self._focused = True
        self._follow_selection = True
        rows = self.build_rows()
        if rows:
            idx = self._selected_index(rows)
            self._selected = rows[idx].identity
        self._release_hint_animation()
        self._reset_hint_scroll()
        self._sync_freeze()
        self._request_repaint()

    def on_blur(self) -> None:
        self._focused = False
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        self._reset_hint_scroll()
        self._sync_freeze()
        self._request_repaint()

    def on_unmount(self) -> None:
        """Release the slide's frame-loop animation when the sidebar leaves the tree."""
        self._release_hint_animation()
        self._reset_hint_scroll()

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width if constraints.max_width is not None else self.workbench.sidebar_width
        height = constraints.max_height if constraints.max_height is not None else 1
        return constraints.constrain(Size(width, height))

    @staticmethod
    def _header_rows(height: int) -> int:
        return 1 if height >= 7 else 0

    @staticmethod
    def _footer_rows(height: int) -> int:
        if height >= 9:
            return 3
        if height >= 6:
            return 2
        if height >= 4:
            return 1
        return 0

    def _list_bounds(self) -> tuple[int, int]:
        height = self.rect.height
        header_rows = self._header_rows(height)
        footer_rows = self._footer_rows(height)
        return self.rect.y + header_rows, max(0, height - header_rows - footer_rows)

    def render(self, canvas: Canvas) -> None:
        self._new_hitboxes.clear()
        self._fold_all_hitbox = None
        self._scrollbar_visible = False
        if self.rect.empty:
            return
        theme = self.theme
        rows = self.build_rows()
        height = self.rect.height
        header_rows = self._header_rows(height)
        footer_rows = self._footer_rows(height)
        list_y = self.rect.y + header_rows
        list_height = max(0, height - header_rows - footer_rows)

        if header_rows:
            self._paint_header(canvas, self.rect.y)

        if list_height > 0:
            selected_idx = self._selected_index(rows)
            if self._focused and self._follow_selection:
                self._ensure_visible(selected_idx, list_height)
            max_scroll = max(0, len(rows) - list_height)
            self._scroll_top = max(0, min(self._scroll_top, max_scroll))
            show_scrollbar = len(rows) > list_height and self.rect.width >= 18
            self._scrollbar_visible = show_scrollbar
            row_width = max(1, self.rect.width - (_SCROLLBAR_COLS if show_scrollbar else 0))
            labels = self.workbench.workspace_labels()
            now = self._clock()
            scores = {ws: self.workbench.workspace_score(ws, now=now) for ws in self.workbench.workspaces}

            for offset in range(list_height):
                row_idx = self._scroll_top + offset
                if row_idx >= len(rows):
                    break
                row = rows[row_idx]
                y = list_y + offset
                is_selected = self._focused and row_idx == selected_idx
                is_active = row.kind == "session" and row.session_key == self.workbench.active_session_key
                is_hovered = self._pointer_in(y, self.rect.x, self.rect.x + row_width)
                if is_selected:
                    bg: str | None = theme.selection
                elif row.kind == "workspace":
                    bg = theme.surface_alt if is_hovered else theme.surface
                elif is_active or is_hovered:
                    bg = theme.surface
                else:
                    bg = None
                if bg is not None:
                    canvas.fill(self.rect.x, y, row_width, 1, Style(background=bg))
                self._paint_row(
                    canvas,
                    y,
                    row_width,
                    row,
                    labels,
                    scores,
                    now=now,
                    bg=bg,
                    active=is_active,
                    selected=is_selected,
                )

            if show_scrollbar:
                self._paint_scrollbar(canvas, list_y, list_height, len(rows))

        if footer_rows:
            self._paint_footer(canvas, footer_rows)

    def _pointer_in(self, y: int, x_start: int, x_end: int) -> bool:
        return self._pointer is not None and self._pointer[1] == y and x_start <= self._pointer[0] < x_end

    def _paint_header(self, canvas: Canvas, y: int) -> None:
        theme = self.theme
        x = self.rect.x
        width = self.rect.width
        fill = theme.surface_alt
        canvas.fill(x, y, width, 1, Style(background=fill))

        right_end = x + width
        has_expanded = any(not entry.collapsed for entry in self.workbench.workspaces.values())
        if self._on_collapse_all is not None and width >= 18:
            fold_glyph = "⊟" if has_expanded else "⊞"
            fold_label = f" {fold_glyph} "
            fold_w = display_width(fold_label)
            fold_x = right_end - fold_w
            hovered = self._pointer_in(y, fold_x, right_end)
            canvas.draw_spans(
                fold_x,
                y,
                (
                    Span(
                        fold_label,
                        Style(
                            foreground=theme.accent_bright if hovered else theme.subtle,
                            background=fill,
                            bold=hovered,
                        ),
                    ),
                ),
                max_width=fold_w,
            )
            self._fold_all_hitbox = (y, fold_x, fold_x + fold_w)
            right_end = fold_x

        attn, work, unread = self.workbench.global_summary()
        summary = _rollup_spans(attn, work, unread, theme, bg=fill)
        summary_w = sum(display_width(span.text) for span in summary)
        avail = right_end - x
        full_title = "Workspaces"
        short_title = "WS"
        if summary_w > 0:
            if avail >= display_width(f" ◫ {full_title}") + summary_w + 1:
                title_text = full_title
            elif avail >= display_width(f" ◫ {short_title}") + summary_w + 1:
                title_text = short_title
            else:
                title_text = full_title if width >= 22 else short_title
                summary = ()
                summary_w = 0
        else:
            title_text = full_title if width >= 22 else short_title
        if summary_w > 0:
            sum_x = right_end - summary_w
            canvas.draw_spans(sum_x, y, summary, max_width=summary_w)
            right_end = sum_x - 1

        left_budget = max(1, right_end - x)
        title_spans = (
            Span(" ◫ ", Style(foreground=theme.accent, background=fill, bold=True)),
            Span(
                truncate(title_text, max(0, left_budget - 3), ellipsis=ELLIPSIS),
                Style(foreground=theme.text, background=fill, bold=True),
            ),
        )
        canvas.draw_spans(x, y, title_spans, max_width=left_budget)

    def _scrollbar_thumb(self, height: int, total: int) -> tuple[int, int]:
        size = max(1, min(height - 1, round(height * height / total)))
        travel = height - size
        return round(travel * self._scroll_top / (total - height)), size

    def _scroll_to_thumb(self, top: int, height: int, total: int) -> None:
        if height <= 0 or total <= height:
            return
        thumb_top, size = self._scrollbar_thumb(height, total)
        travel = height - size
        if travel > 0 and top != thumb_top:
            self._follow_selection = False
            self._scroll_top = round(min(travel, max(0, top)) * (total - height) / travel)

    def _paint_scrollbar(self, canvas: Canvas, list_y: int, list_height: int, total: int) -> None:
        theme = self.theme
        bar_x = self.rect.right - 1
        track = Style(foreground=theme.muted)
        thumb = Style(foreground=theme.accent)
        thumb_y, thumb_h = self._scrollbar_thumb(list_height, total)
        for row in range(list_height):
            in_thumb = thumb_y <= row < thumb_y + thumb_h
            canvas.draw_text(bar_x, list_y + row, "┃" if in_thumb else "│", thumb if in_thumb else track, max_width=1)

    def _paint_hint_line(self, canvas: Canvas, x: int, y: int, width: int, pairs: Sequence[_HintPair]) -> None:
        theme = self.theme
        key_style = Style(foreground=theme.accent_bright if self._focused else theme.subtle, bold=True)
        label_style = Style(foreground=theme.subtle if self._focused else theme.muted)
        sep_style = Style(foreground=theme.muted)
        spans: list[Span] = [Span(" ", label_style)]
        used = 1
        for idx, (key, label) in enumerate(pairs):
            piece_w = self._hint_pair_width((key, label))
            need = piece_w + (_HINT_SEPARATOR_WIDTH if idx else 0)
            if used + need > width:
                break
            if idx:
                spans.append(Span(_HINT_SEPARATOR, sep_style))
                used += _HINT_SEPARATOR_WIDTH
            spans.append(Span(key, key_style))
            used += display_width(key)
            if label:
                spans.append(Span(f" {label}", label_style))
                used += 1 + display_width(label)
        canvas.draw_spans(x, y, tuple(spans), max_width=width)

    @staticmethod
    def _hint_pair_width(pair: _HintPair) -> int:
        key, label = pair
        return display_width(key) + (1 + display_width(label) if label else 0)

    @classmethod
    def _hint_line_width(cls, pairs: Sequence[_HintPair]) -> int:
        if not pairs:
            return 0
        return 1 + sum(cls._hint_pair_width(pair) for pair in pairs) + _HINT_SEPARATOR_WIDTH * (len(pairs) - 1)

    @classmethod
    def _fit_fixed_pairs(cls, pairs: Sequence[_HintPair], width: int) -> tuple[_HintPair, ...]:
        """Keep every fixed key that fits; labels spend only the columns the keys leave over."""
        if not pairs:
            return ()
        keys_only = tuple((key, "") for key, _ in pairs)
        keys_width = cls._hint_line_width(keys_only)
        if keys_width > width:
            fitted: list[_HintPair] = []
            used = 1
            for key, _ in pairs:
                need = display_width(key) + (_HINT_SEPARATOR_WIDTH if fitted else 0)
                if used + need > width:
                    break
                fitted.append((key, ""))
                used += need
            return tuple(fitted)
        spare = width - keys_width
        fitted = []
        for key, label in pairs:
            cost = 1 + display_width(label) if label else 0
            if label and cost <= spare:
                fitted.append((key, label))
                spare -= cost
            else:
                fitted.append((key, ""))
        return tuple(fitted)

    @classmethod
    def _fitting_hints(cls, pairs: Sequence[_HintPair], width: int) -> tuple[_HintPair, ...]:
        """Keep the whole hints that fit a line, never a truncated one."""
        if width <= 0:
            return ()
        return tuple(pair for pair in pairs if cls._hint_pair_width(pair) <= width - 1)

    @classmethod
    def _rotating_pair(cls, pairs: Sequence[_HintPair], index: int, width: int) -> _HintPair | None:
        """Pick one whole rotating hint that fits the line, never a truncated one."""
        fitting = cls._fitting_hints(pairs, width)
        if not fitting:
            return None
        return fitting[index % len(fitting)]

    def footer_visible(self) -> bool:
        """Return whether the lower-left shortcut footer has at least one row on screen."""
        return self.rect.width > 0 and self._footer_rows(self.rect.height) >= 1

    def _footer_on_screen(self) -> bool:
        """Whether no interactive page covers the base screen and the terminal window holds focus."""
        app = self.app
        if app is None:
            return True
        top = next((screen for screen in reversed(app.screens) if screen.interactive), app.screens.base)
        return app.window_focused and top is app.screens.base

    def _animation_now(self) -> float:
        """Return the animation clock: the app's when mounted, otherwise the sidebar's injected clock."""
        return self.app.clock() if self.app is not None else self._clock()

    def _slides_hints(self) -> bool:
        """Whether the lower-left flow row should slide right-to-left rather than step between hints."""
        return (
            self._footer_on_screen()
            and not self._focused
            and not self.is_renaming
            and not (self.app is not None and self.app.reduced_motion)
        )

    def _hint_spans(self, pair: _HintPair) -> tuple[Span, ...]:
        """Return one hint's styled spans, including its leading space."""
        theme = self.theme
        key_style = Style(foreground=theme.subtle, bold=True)
        label_style = Style(foreground=theme.muted)
        key, label = pair
        spans = [Span(" ", label_style), Span(key, key_style)]
        if label:
            spans.append(Span(f" {label}", label_style))
        return tuple(spans)

    @staticmethod
    def _slice_hint_spans(spans: Sequence[Span], skip: int, width: int) -> tuple[Span, ...]:
        """Clip styled spans to ``width`` columns after dropping ``skip`` columns from the left."""
        if width <= 0:
            return ()
        clipped: list[Span] = []
        column = 0
        used = 0
        for span in spans:
            characters: list[str] = []
            for character in span.text:
                size = display_width(character)
                if size <= 0:
                    if characters:
                        characters.append(character)
                    continue
                start = column
                column += size
                if column <= skip:
                    continue
                if start < skip:
                    # A wide glyph straddling the left edge leaves its visible columns blank.
                    pad = min(column - skip, width - used)
                    characters.append(" " * pad)
                    used += pad
                    continue
                if used + size > width:
                    break
                characters.append(character)
                used += size
            if characters:
                clipped.append(Span("".join(characters), span.style))
            if used >= width:
                break
        return tuple(clipped)

    @classmethod
    def _hint_slide_frame(cls, pairs: Sequence[_HintPair], width: int, elapsed: float) -> tuple[_HintPair, int, int]:
        """Return ``(hint, columns moved left from the right edge, hint width)`` for one instant."""
        if not pairs:
            return ("", ""), 0, 0
        schedule: list[tuple[_HintPair, int, float, float]] = []
        total = 0.0
        for pair in pairs:
            hint_width = cls._hint_line_width((pair,))
            enter = max(1, width) / _HINT_SLIDE_SPEED
            exit_ = hint_width / _HINT_SLIDE_SPEED
            span = enter + _HINT_SLIDE_HOLD + exit_
            schedule.append((pair, hint_width, enter, span))
            total += span
        cursor = elapsed % total if total > 0 else 0.0
        for pair, hint_width, enter, span in schedule:
            if cursor < span:
                if cursor + _HINT_EPSILON < enter:
                    offset = min(width, int((cursor + _HINT_EPSILON) * _HINT_SLIDE_SPEED))
                elif cursor < enter + _HINT_SLIDE_HOLD - _HINT_EPSILON:
                    offset = width
                else:
                    exited = int((cursor - enter - _HINT_SLIDE_HOLD + _HINT_EPSILON) * _HINT_SLIDE_SPEED)
                    offset = width + min(hint_width, max(0, exited))
                return pair, offset, hint_width
            cursor -= span
        pair, hint_width, _, _ = schedule[-1]
        return pair, width + hint_width, hint_width

    @staticmethod
    def _hint_frame_signature(
        pair: _HintPair, offset: int, hint_width: int, width: int
    ) -> tuple[_HintPair, int, int] | None:
        """Return what the frame actually shows, or ``None`` when the hint is completely off the row."""
        start = width - offset
        left = max(start, 0)
        right = min(start + hint_width, width)
        return (pair, offset, hint_width) if right > left else None

    def _paint_sliding_hint(self, canvas: Canvas, x: int, y: int, width: int, pairs: Sequence[_HintPair]) -> bool:
        """Paint one fitting hint sliding in from the right and out to the left; return whether it is active."""
        fitting = self._fitting_hints(pairs, width)
        if not fitting:
            self._release_hint_animation()
            self._reset_hint_scroll()
            return False
        now = self._animation_now()
        if self._hint_scroll_start is None or self._hint_scroll_key != width:
            self._hint_scroll_key = width
            # Begin with the first hint held at the left edge; it leaves left and the next enters from the right.
            self._hint_scroll_start = now - width / _HINT_SLIDE_SPEED
        self._hint_scroll_hints = fitting
        elapsed = max(0.0, now - self._hint_scroll_start)
        pair, offset, hint_width = self._hint_slide_frame(fitting, width, elapsed)
        signature = self._hint_frame_signature(pair, offset, hint_width, width)
        self._hint_drawn_frame = signature
        if signature is None:
            return True
        start = x + width - offset
        left = max(start, x)
        right = min(start + hint_width, x + width)
        spans = self._slice_hint_spans(self._hint_spans(pair), left - start, right - left)
        if spans:
            canvas.draw_spans(left, y, spans, max_width=right - left)
        return True

    def _reset_hint_scroll(self) -> None:
        self._hint_scroll_start = None
        self._hint_scroll_key = None
        self._hint_scroll_hints = ()
        self._hint_drawn_frame = None

    def _release_hint_animation(self) -> None:
        if self._hint_animating:
            self._hint_animating = False
            if self.app is not None:
                self.app.scheduler.animate(self._hint_token, active=False)

    def _hint_slide_ready(self) -> bool:
        """Whether a running shell should keep painting the sliding hint footer."""
        return (
            self.app is not None
            and not self.app.reduced_motion
            and self._footer_on_screen()
            and not self._focused
            and not self.is_renaming
            and self.rect.width > 0
            and self._footer_rows(self.rect.height) >= 2
        )

    def _sync_hint_animation(self, active: bool) -> None:
        if self.app is None:
            self._hint_animating = False
            return
        if active and self._hint_slide_ready():
            if not self._hint_animating:
                self._hint_animating = True
                self.app.scheduler.animate(self._hint_token)
            return
        self._release_hint_animation()

    def on_tick(self) -> bool:
        """Ask for the next frame only when the sliding hint has moved to another column."""
        if not self._hint_animating:
            return False
        if not self._hint_slide_ready():
            self._release_hint_animation()
            return False
        if self._hint_scroll_start is None or not self._hint_scroll_hints:
            self._release_hint_animation()
            return False
        elapsed = max(0.0, self._animation_now() - self._hint_scroll_start)
        pair, offset, hint_width = self._hint_slide_frame(self._hint_scroll_hints, self.rect.width, elapsed)
        signature = self._hint_frame_signature(pair, offset, hint_width, self.rect.width)
        return signature != self._hint_drawn_frame

    def _inactive_hint_groups(self) -> tuple[tuple[_HintPair, ...], tuple[_HintPair, ...]]:
        """Return the fixed and flowing hints shown while focus is outside the sidebar."""
        if self._shortcut_hints is None:
            pinned: tuple[_HintPair, ...] = ((self._hint_focus, "focus"),) if self._hint_focus else ()
            flow: list[_HintPair] = [("Drag", "bar")]
            if self._hint_toggle:
                flow.append((self._hint_toggle, "hide"))
            if self._hint_chord:
                flow.append((self._hint_chord, "menu"))
            return pinned, tuple(flow)
        pinned_hints, sliding = self._shortcut_hints()
        extras: list[_HintPair] = [("Drag", "bar")]
        if self._hint_chord and self._hint_chord != "(unbound)":
            extras.append((self._hint_chord, "menu"))
        flow_hints = tuple(dict.fromkeys((*extras, *sliding)))
        return tuple(pinned_hints), flow_hints

    def _rescue_dropped_pinned(
        self, pinned: Sequence[_HintPair], fixed: Sequence[_HintPair], flow: Sequence[_HintPair], width: int
    ) -> tuple[_HintPair, ...]:
        """Put any pinned key the fixed row could not keep into the flow rather than hiding it."""
        dropped = pinned[len(fixed) :]
        if not dropped or width <= 0:
            return tuple(flow)
        rescued: list[_HintPair] = []
        for pair in dropped:
            key, _label = pair
            if self._hint_pair_width(pair) <= width - 1:
                rescued.append(pair)
            elif display_width(key) <= width - 1:
                rescued.append((key, ""))
        return tuple(dict.fromkeys((*rescued, *flow)))

    def _paint_footer(self, canvas: Canvas, footer_rows: int) -> None:
        theme = self.theme
        x = self.rect.x
        width = self.rect.width
        start_y = self.rect.bottom - footer_rows
        if footer_rows == 3:
            canvas.draw_spans(
                x,
                start_y,
                (Span("─" * width, Style(foreground=theme.accent if self._focused else theme.border)),),
                max_width=width,
            )
            start_y += 1
        if self.is_renaming or self._focused:
            self._release_hint_animation()
            self._reset_hint_scroll()
        if self.is_renaming:
            if footer_rows >= 2:
                canvas.draw_spans(
                    x,
                    start_y,
                    (
                        Span(
                            truncate(" Rename session title", width, ellipsis=ELLIPSIS), Style(foreground=theme.subtle)
                        ),
                    ),
                    max_width=width,
                )
                self._paint_hint_line(canvas, x, start_y + 1, width, (("Enter", "save"), ("Esc", "cancel")))
            else:
                self._paint_hint_line(canvas, x, start_y, width, (("Enter", "save"), ("Esc", "cancel")))
            return
        if self._focused:
            focus_hint = ((self._hint_focus, ""),) if self._hint_focus else ()
            if footer_rows >= 2:
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y,
                    width,
                    (("↑↓", ""), ("c", "fold"), ("p", "pin"), ("i", "rename")),
                )
                self._paint_hint_line(
                    canvas,
                    x,
                    start_y + 1,
                    width,
                    (("Enter", ""), ("n", "new"), *focus_hint),
                )
            else:
                self._paint_hint_line(canvas, x, start_y, width, (("↑↓", ""), ("p", "pin"), *focus_hint))
            return
        pinned, sliding = self._inactive_hint_groups()
        fixed = self._fit_fixed_pairs(pinned, width)
        flow_hints = self._rescue_dropped_pinned(pinned, fixed, sliding, width)
        if footer_rows >= 2:
            if self._slides_hints():
                if fixed:
                    self._paint_hint_line(canvas, x, start_y, width, fixed)
                    active = self._paint_sliding_hint(canvas, x, start_y + 1, width, flow_hints)
                else:
                    active = self._paint_sliding_hint(canvas, x, start_y, width, flow_hints)
                self._sync_hint_animation(active)
            else:
                self._release_hint_animation()
                self._reset_hint_scroll()
                flow = self._rotating_pair(flow_hints, self._shortcut_index(), width)
                if fixed:
                    self._paint_hint_line(canvas, x, start_y, width, fixed)
                    if flow is not None:
                        self._paint_hint_line(canvas, x, start_y + 1, width, (flow,))
                elif flow is not None:
                    self._paint_hint_line(canvas, x, start_y, width, (flow,))
            return
        # One row: keep the fixed prefix complete first, then spend whatever is left on one fitting hint.
        self._release_hint_animation()
        self._reset_hint_scroll()
        index = self._shortcut_index()
        pairs = fixed
        if fixed and len(fixed) == len(pinned):
            room = width - self._hint_line_width(fixed) - _HINT_SEPARATOR_WIDTH
            flow = self._rotating_pair(flow_hints, index, room + 1) if room > 0 else None
            if flow is not None:
                pairs = (*fixed, flow)
        elif not fixed:
            flow = self._rotating_pair(flow_hints, index, width)
            if flow is not None:
                pairs = (flow,)
        if pairs:
            self._paint_hint_line(canvas, x, start_y, width, pairs)

    def _paint_row(
        self,
        canvas: Canvas,
        y: int,
        width: int,
        row: SidebarRow,
        labels: dict[Path, str],
        scores: dict[Path, int],
        *,
        now: float,
        bg: str | None,
        active: bool,
        selected: bool,
    ) -> None:
        theme = self.theme
        x = self.rect.x
        guide_fg = blend(theme.border, theme.muted, 0.55)
        sel_sub = blend(theme.subtle, theme.text, 0.65)

        if row.kind == "workspace" and row.workspace is not None:
            entry = self.workbench.workspaces[row.workspace]
            arrow = "▸" if entry.collapsed else "▾"
            attn, work, unread = self.workbench.workspace_summary(row.workspace)
            score = scores.get(row.workspace, 0)
            plus = " + "
            plus_w = display_width(plus)
            right_end = x + width

            plus_x = max(x, right_end - plus_w)
            canvas.draw_spans(
                plus_x,
                y,
                (
                    Span(
                        plus,
                        Style(
                            foreground=(
                                theme.accent_bright if self._pointer_in(y, plus_x, plus_x + plus_w) else theme.accent
                            ),
                            background=bg,
                            bold=True,
                        ),
                    ),
                ),
                max_width=plus_w,
            )
            self._new_hitboxes[y] = (plus_x, plus_x + plus_w, row.workspace)
            right_end = plus_x

            arrow_fg = sel_sub if selected else (theme.subtle if not entry.collapsed else theme.muted)
            prefix_spans: list[Span] = [
                Span(" ", Style(background=bg)),
                Span(f"{arrow} ", Style(foreground=arrow_fg, background=bg)),
            ]
            if entry.pinned:
                prefix_spans.append(Span("★ ", Style(foreground=theme.accent_bright, background=bg, bold=True)))
            prefix_w = sum(display_width(span.text) for span in prefix_spans)

            if entry.collapsed:
                rollup = _rollup_spans(attn, work, unread, theme, bg=bg)
                rollup_w = sum(display_width(span.text) for span in rollup)
                if rollup_w > 0 and right_end - x >= prefix_w + 5 + rollup_w + 1:
                    rx = right_end - rollup_w
                    canvas.draw_spans(rx, y, rollup, max_width=rollup_w)
                    right_end = rx - 1
            else:
                count = len(self.workbench.sessions_in(row.workspace))
                if count > 0:
                    count_text = str(count)
                    count_w = display_width(count_text)
                    if right_end - x >= prefix_w + 8 + count_w + 1:
                        cx = right_end - count_w
                        canvas.draw_spans(
                            cx,
                            y,
                            (Span(count_text, Style(foreground=sel_sub if selected else theme.muted, background=bg)),),
                            max_width=count_w,
                        )
                        right_end = cx - 1

            left_budget = max(1, right_end - x)
            name_budget = max(1, left_budget - prefix_w)
            name = truncate(labels.get(row.workspace, entry.label), name_budget, ellipsis=ELLIPSIS)
            warm = score > 0 or entry.pinned or attn > 0 or work > 0
            name_fg = theme.text if (warm or selected) else blend(theme.subtle, theme.text, 0.25)
            prefix_spans.append(Span(name, Style(foreground=name_fg, background=bg, bold=True)))
            canvas.draw_spans(x, y, tuple(prefix_spans), max_width=left_budget)
            return

        if row.kind == "session" and row.session_key is not None:
            session = self.workbench.sessions.get(row.session_key)
            if session is None:
                return
            if self._renaming_key == row.session_key:
                self._paint_rename_row(canvas, x, y, width, bg)
                return
            glyph, glyph_fg = self._session_glyph(session, selected=selected)

            # Build optional right-side metadata from right to left, leaving room for the title.
            right_parts: list[tuple[str, Style]] = []
            if session.pinned:
                right_parts.append(("★", Style(foreground=theme.accent_bright, background=bg, bold=True)))
            if session.locked:
                right_parts.append(("[ro]", Style(foreground=theme.warning, background=bg)))
            if (badge := _harness_badge(session, theme, selected=selected)) is not None:
                tag_text, tag_fg = badge
                right_parts.append((tag_text, Style(foreground=tag_fg, background=bg)))
            if self.rect.width >= _TIME_MIN_WIDTH:
                age_text, age_secs = _compact_age(session.last_activity_at, now=now)
                if age_text:
                    right_parts.append(
                        (age_text, Style(foreground=_age_colour(theme, age_secs, selected=selected), background=bg))
                    )

            lead_w = 3 + display_width(glyph) + 1  # "▌  " or " │ " (3) + "{glyph} "
            min_title = 7
            right_end = x + width - 1  # Keep 1-cell breathing margin on the right edge.
            drawn_right: list[tuple[int, str, Style]] = []
            cursor_x = right_end
            for text, style in right_parts:
                piece_w = display_width(text)
                if cursor_x - piece_w < x + lead_w + min_title + 1:
                    continue
                cursor_x -= piece_w
                drawn_right.append((cursor_x, text, style))
                cursor_x -= 1  # Gap before the next tag to the left.

            right_limit = drawn_right[-1][0] - 1 if drawn_right else max(x + lead_w, x + width - 1)
            title_budget = max(1, right_limit - (x + lead_w))
            title = truncate(session.title, title_budget, ellipsis=ELLIPSIS)
            fg = (
                theme.text
                if (active or selected or session.unread or session.is_attention or session.is_working)
                else theme.subtle
            )
            lead_span = (
                Span("▌  ", Style(foreground=theme.accent_bright, background=bg, bold=True))
                if active
                else Span(" │ ", Style(foreground=guide_fg, background=bg))
            )
            left_spans = (
                lead_span,
                Span(
                    f"{glyph} ",
                    Style(
                        foreground=glyph_fg,
                        background=bg,
                        bold=active or session.is_attention or session.is_working or session.unread,
                    ),
                ),
                Span(title, Style(foreground=fg, background=bg, bold=active or session.unread)),
            )
            canvas.draw_spans(x, y, left_spans, max_width=max(1, right_limit - x))
            for rx, text, style in drawn_right:
                canvas.draw_spans(rx, y, (Span(text, style),), max_width=display_width(text))
            return

        if row.kind == "more":
            ws_entry = self.workbench.workspaces.get(row.workspace) if row.workspace is not None else None
            has_disk = ws_entry is not None and ws_entry.has_more_on_disk
            if row.hidden_count <= 0:
                label = "… Load more sessions"
            else:
                step = min(HISTORY_PAGE_STEP, row.hidden_count)
                suffix = "+" if has_disk else ""
                label = (
                    f"… +{step} more ({row.hidden_count}{suffix} left)"
                    if row.hidden_count > HISTORY_PAGE_STEP or has_disk
                    else f"… +{row.hidden_count} more"
                )
            text = truncate(label, max(1, width - 3), ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" │ ", Style(foreground=guide_fg, background=bg)),
                    Span(text, Style(foreground=theme.text if selected else theme.subtle, background=bg)),
                ),
                max_width=width,
            )
            return

        if row.kind == "less":
            text = truncate("− Show less", max(1, width - 3), ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(" │ ", Style(foreground=guide_fg, background=bg)),
                    Span(text, Style(foreground=theme.text if selected else theme.subtle, background=bg)),
                ),
                max_width=width,
            )
            return

        if row.kind == "add":
            text = truncate(" + Add workspace", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(
                x,
                y,
                (Span(text, Style(foreground=theme.text if selected else theme.accent, background=bg)),),
                max_width=width,
            )

    def _session_glyph(self, session: TuiSessionState, *, selected: bool = False) -> tuple[str, str]:
        theme = self.theme
        if session.is_attention:
            return "!", theme.warning
        if session.is_working:
            reduced = self.app is not None and self.app.reduced_motion
            return ("⚡" if reduced else SPINNER[self._spinner_index % len(SPINNER)]), theme.accent
        if session.unread:
            return "●", theme.addition
        if session.key == self.workbench.active_session_key:
            return "▸", theme.accent
        return "○", blend(theme.subtle, theme.text, 0.65) if selected else theme.muted

    def _paint_rename_row(self, canvas: Canvas, x: int, y: int, width: int, bg: str | None) -> None:
        theme = self.theme
        edit_bg = theme.surface_alt if hasattr(theme, "surface_alt") else (bg or theme.selection)
        canvas.fill(x, y, width, 1, Style(background=edit_bg))
        prefix = "  ✎ "
        prefix_w = display_width(prefix)
        budget = max(1, width - prefix_w)
        text = self._rename_text
        cursor = max(0, min(self._rename_cursor, len(text)))
        before = text[:cursor]
        at_char = text[cursor] if cursor < len(text) else " "
        after = text[cursor + 1 :] if cursor < len(text) else ""
        # Keep the cursor visible by trimming the left side when text exceeds the column budget.
        at_w = display_width(at_char)
        avail_before = max(0, budget - at_w)
        while before and display_width(before) > avail_before:
            before = before[1:]
        rem_after = max(0, budget - display_width(before) - at_w)
        visible_after = truncate(after, rem_after, ellipsis="") if rem_after > 0 else ""
        spans = (
            Span(prefix, Style(foreground=theme.accent, background=edit_bg, bold=True)),
            Span(before, Style(foreground=theme.text, background=edit_bg)),
            Span(at_char, Style(foreground=theme.background, background=theme.accent, bold=True)),
            Span(visible_after, Style(foreground=theme.text, background=edit_bg)),
        )
        canvas.draw_spans(x, y, spans, max_width=width)

    def _start_rename(self, session_key: str, host: Host) -> None:
        session = self.workbench.sessions.get(session_key)
        if session is None:
            return
        self._renaming_key = session_key
        initial = "" if session.title in ("New session", UNTITLED_SESSION) else session.title
        self._rename_text = initial
        self._rename_cursor = len(initial)
        host.invalidate()

    def _cancel_rename(self, host: Host) -> None:
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        host.invalidate()

    def _commit_rename(self, host: Host) -> None:
        key = self._renaming_key
        new_title = self._rename_text.strip()
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        if key is not None and new_title and self._on_rename_session is not None:
            self._on_rename_session(key, new_title)
        host.invalidate()

    def _handle_rename_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, PasteEvent):
            if not (event.alt or event.control or event.meta):
                pasted = " ".join(event.text.splitlines()).strip()
                if pasted:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + pasted + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor += len(pasted)
                    host.invalidate()
            return True
        if isinstance(event, TextEvent):
            if not (event.alt or event.control or event.meta) and event.text:
                cleaned = event.text.replace("\r", "").replace("\n", "")
                if cleaned:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + cleaned + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor += len(cleaned)
                    host.invalidate()
            return True
        if isinstance(event, KeyEvent):
            key = event_key(event)
            if key == "escape":
                self._cancel_rename(host)
                return True
            if key == "enter":
                self._commit_rename(host)
                return True
            if key == "backspace":
                if self._rename_cursor > 0:
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor - 1] + self._rename_text[self._rename_cursor :]
                    )
                    self._rename_cursor -= 1
                    host.invalidate()
                return True
            if key == "delete":
                if self._rename_cursor < len(self._rename_text):
                    self._rename_text = (
                        self._rename_text[: self._rename_cursor] + self._rename_text[self._rename_cursor + 1 :]
                    )
                    host.invalidate()
                return True
            if key in ("left", "ctrl_b"):
                self._rename_cursor = max(0, self._rename_cursor - 1)
                host.invalidate()
                return True
            if key in ("right", "ctrl_f"):
                self._rename_cursor = min(len(self._rename_text), self._rename_cursor + 1)
                host.invalidate()
                return True
            if key in ("alt_left", "ctrl_left", "alt_b"):
                pos = self._rename_cursor
                while pos > 0 and self._rename_text[pos - 1].isspace():
                    pos -= 1
                while pos > 0 and not self._rename_text[pos - 1].isspace():
                    pos -= 1
                self._rename_cursor = pos
                host.invalidate()
                return True
            if key in ("alt_right", "ctrl_right", "alt_f"):
                pos = self._rename_cursor
                n = len(self._rename_text)
                while pos < n and self._rename_text[pos].isspace():
                    pos += 1
                while pos < n and not self._rename_text[pos].isspace():
                    pos += 1
                self._rename_cursor = pos
                host.invalidate()
                return True
            if key in ("home", "ctrl_a"):
                self._rename_cursor = 0
                host.invalidate()
                return True
            if key in ("end", "ctrl_e"):
                self._rename_cursor = len(self._rename_text)
                host.invalidate()
                return True
            if key == "ctrl_u":
                self._rename_text = self._rename_text[self._rename_cursor :]
                self._rename_cursor = 0
                host.invalidate()
                return True
            if key == "ctrl_k":
                self._rename_text = self._rename_text[: self._rename_cursor]
                host.invalidate()
                return True
            if key in ("ctrl_w", "alt_backspace"):
                head = self._rename_text[: self._rename_cursor].rstrip()
                cut = head.rfind(" ") + 1 if " " in head else 0
                self._rename_text = self._rename_text[:cut] + self._rename_text[self._rename_cursor :]
                self._rename_cursor = cut
                host.invalidate()
                return True
            return True
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if self._renaming_key is not None:
            if isinstance(event, MouseEvent):
                if event.action is MouseAction.DOWN:
                    self._cancel_rename(host)
                return self._handle_mouse(event, host)
            return self._handle_rename_event(event, host)
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
        if isinstance(event, (KeyEvent, TextEvent)):
            handled = self._handle_key(event, host)
            if handled:
                self._sync_freeze()
            return handled
        return False

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        inside = self.rect.contains(event.x, event.y)
        list_y, list_height = self._list_bounds()
        on_scrollbar = (
            inside
            and self._scrollbar_visible
            and event.x >= self.rect.right - _SCROLLBAR_COLS
            and list_height > 0
            and list_y <= event.y < list_y + list_height
        )
        if event.action in (MouseAction.MOVE, MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            pointer = (event.x, event.y) if inside else None
            if self._pointer != pointer:
                self._pointer = pointer
                if self._hovered != inside:
                    self._hovered = inside
                    host.invalidate()
                self._sync_freeze(prefer_hover=True)
        if self._scrollbar_grab is not None:
            if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                self._scrollbar_grab = None
                return True
            if event.action is MouseAction.MOVE:
                self._scroll_to_thumb(event.y - list_y - self._scrollbar_grab, list_height, len(self.build_rows()))
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
        if event.action is MouseAction.MOVE:
            return False
        if not inside:
            return False
        if event.action is MouseAction.SCROLL_UP:
            if list_height > 0:
                self._follow_selection = False
                self._scroll_top = max(0, self._scroll_top - 2)
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            if list_height > 0:
                rows = self.build_rows()
                self._follow_selection = False
                self._scroll_top = min(max(0, len(rows) - list_height), self._scroll_top + 2)
                self._sync_freeze(prefer_hover=True)
                host.invalidate()
            return True
        if event.action is MouseAction.DOWN and event.button in (0, 1):
            if self._fold_all_hitbox is not None:
                fy, fx0, fx1 = self._fold_all_hitbox
                if event.y == fy and fx0 <= event.x < fx1:
                    host.focus(self)
                    if self._on_collapse_all is not None:
                        self._on_collapse_all()
                    host.invalidate()
                    return True
            rel_y = event.y - list_y
            if rel_y < 0 or rel_y >= list_height:
                host.focus(self)
                return True
            if on_scrollbar:
                total = len(self.build_rows())
                if total > list_height:
                    thumb_top, size = self._scrollbar_thumb(list_height, total)
                    if thumb_top <= rel_y < thumb_top + size:
                        self._scrollbar_grab = rel_y - thumb_top
                    else:
                        self._scroll_to_thumb(rel_y - size // 2, list_height, total)
                        self._sync_freeze(prefer_hover=True)
                host.invalidate()
                return True
            if (box := self._new_hitboxes.get(event.y)) is not None:
                x0, x1, ws = box
                if x0 <= event.x < x1:
                    self._on_new_session(ws)
                    return True
            rows = self.build_rows()
            idx = self._scroll_top + rel_y
            if 0 <= idx < len(rows):
                row = rows[idx]
                self._selected = row.identity
                self._follow_selection = True
                if row.kind != "session":
                    host.focus(self)
                self._sync_freeze()
                self._trigger_row(row)
                host.invalidate()
                return True
            host.focus(self)
            return True
        return False

    def _handle_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        rows = self.build_rows()
        if not rows:
            return False
        idx = self._selected_index(rows)
        row = rows[idx]
        _, list_height = self._list_bounds()
        key = event_key(event)
        if key in ("enter", "i", "p", "x", "n", "c", "left", "h", "right", "l") and list_height > 0:
            if not self._scroll_top <= idx < self._scroll_top + list_height:
                # The first row action after scrolling reveals its target rather than acting blindly.
                self._follow_selection = True
                self._ensure_visible(idx, list_height)
                host.invalidate()
                return True
        if key in ("up", "k"):
            idx = max(0, idx - 1)
            self._selected = rows[idx].identity
            self._follow_selection = True
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("down", "j"):
            idx = min(len(rows) - 1, idx + 1)
            self._selected = rows[idx].identity
            self._follow_selection = True
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("left", "h"):
            self._follow_selection = True
            if row.kind == "workspace" and row.workspace is not None:
                if not self.workbench.workspaces[row.workspace].collapsed:
                    self._on_toggle_collapse(row.workspace)
            elif row.workspace is not None:
                for p_idx, item in enumerate(rows):
                    if item.kind == "workspace" and item.workspace == row.workspace:
                        self._selected = item.identity
                        self._ensure_visible(p_idx, list_height)
                        break
            host.invalidate()
            return True
        if key in ("right", "l"):
            if row.kind == "workspace" and row.workspace is not None:
                if self.workbench.workspaces[row.workspace].collapsed:
                    self._on_toggle_collapse(row.workspace)
            elif row.kind == "more" and row.workspace is not None:
                self._on_toggle_show_all(row.workspace)
            host.invalidate()
            return True
        if key == "c" and row.workspace is not None:
            if not self.workbench.workspaces[row.workspace].collapsed:
                for item in rows:
                    if item.kind == "workspace" and item.workspace == row.workspace:
                        self._selected = item.identity
                        break
                self._on_toggle_collapse(row.workspace)
            else:
                self._on_toggle_collapse(row.workspace)
            host.invalidate()
            return True
        if key in ("a", "shift_c") and self._on_collapse_all is not None:
            if row.workspace is not None:
                self._selected = ("workspace", row.workspace, None)
            self._on_collapse_all()
            host.invalidate()
            return True
        if key == "enter":
            self._trigger_row(row)
            return True
        if key == "i" and row.kind == "session" and row.session_key is not None:
            self._start_rename(row.session_key, host)
            return True
        if key == "n" and row.workspace is not None:
            self._on_new_session(row.workspace)
            return True
        if key == "p":
            if row.kind == "session" and row.session_key is not None:
                self._on_toggle_pin_session(row.session_key)
            elif row.workspace is not None:
                self._on_toggle_pin_workspace(row.workspace)
            return True
        if key == "x" and row.kind == "session" and row.session_key is not None:
            self._on_close_session(row.session_key)
            return True
        if key == "[" and self._on_resize is not None:
            self._on_resize(-2)
            return True
        if key == "]" and self._on_resize is not None:
            self._on_resize(2)
            return True
        if key in ("escape", "tab", "backtab"):
            self._on_leave()
            return True
        return False

    def _trigger_row(self, row: SidebarRow) -> None:
        if row.kind == "workspace" and row.workspace is not None:
            self._on_toggle_collapse(row.workspace)
        elif row.kind == "session" and row.session_key is not None:
            self._on_activate(row.session_key)
        elif row.kind == "more" and row.workspace is not None:
            self._on_toggle_show_all(row.workspace)
        elif row.kind == "less" and row.workspace is not None:
            if self._on_collapse_history is not None:
                self._on_collapse_history(row.workspace)
                self._selected = ("workspace", row.workspace, None)
        elif row.kind == "add":
            self._on_add_workspace()


class SidebarDivider(Widget):
    """Draggable 1-column divider between ``WorkspaceSidebar`` and the main transcript."""

    def __init__(
        self,
        *,
        on_drag: Callable[[int], None],
        on_drag_end: Callable[[], None],
    ) -> None:
        super().__init__()
        self._on_drag = on_drag
        self._on_drag_end = on_drag_end
        self._hovered = False
        self._dragging = False

    @property
    def selects_text(self) -> bool:
        return True

    def measure(self, constraints: Constraints) -> Size:
        return constraints.constrain(Size(1, constraints.max_height or 1))

    def reset_interaction(self) -> None:
        """Reset hover and drag state when the divider is hidden or collapsed by resize."""
        self._hovered = False
        self._dragging = False

    def clear_hover(self, host: Host) -> None:
        """Reset hover state and pointer shape when the pointer leaves the divider."""
        if not self._dragging and self._hovered:
            self._hovered = False
            host.set_pointer_shape(None)
            host.invalidate()

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        active = self._dragging or self._hovered
        mid_start = self.rect.height // 2 - 1
        mid_end = mid_start + 3
        accent_style = Style(foreground=theme.accent, bold=self._dragging)
        idle_style = Style(foreground=theme.border)
        grip_idle = Style(foreground=theme.muted)
        for dy in range(self.rect.height):
            in_grip = mid_start <= dy < mid_end
            glyph = "┃" if (active or in_grip) else "│"
            style = accent_style if active else (grip_idle if in_grip else idle_style)
            canvas.draw_text(self.rect.x, self.rect.y + dy, glyph, style, max_width=1)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if not isinstance(event, MouseEvent):
            return False
        inside = self.rect.contains(event.x, event.y)
        if event.action is MouseAction.MOVE:
            if self._dragging:
                if event.button == 3:
                    self._dragging = False
                    self._hovered = inside
                    host.set_pointer_shape("ew-resize" if inside else None)
                    self._on_drag_end()
                    host.invalidate()
                    return False
                host.set_pointer_shape("ew-resize")
                self._on_drag(event.x)
                host.invalidate()
                return True
            if self._hovered != inside:
                self._hovered = inside
                host.set_pointer_shape("ew-resize" if inside else None)
                host.invalidate()
            return False
        if event.action is MouseAction.DOWN and inside and event.button in (0, 1):
            self._dragging = True
            self._hovered = True
            host.set_pointer_shape("ew-resize")
            self._on_drag(event.x)
            host.invalidate()
            return True
        if event.action is MouseAction.UP and self._dragging:
            self._dragging = False
            self._hovered = inside
            host.set_pointer_shape("ew-resize" if inside else None)
            self._on_drag(event.x)
            self._on_drag_end()
            host.invalidate()
            return True
        return False
