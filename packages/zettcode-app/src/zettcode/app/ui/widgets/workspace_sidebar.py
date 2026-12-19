"""Collapsible left sidebar listing workspaces and mixed concurrent sessions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from zettcode.app.agent.workbench import HISTORY_PAGE_STEP, TuiSessionState, WorkbenchState
from zettcode.tui import (
    ELLIPSIS,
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
    Widget,
    event_key,
)
from zettcode.tui.render import display_width, truncate
from zettcode.wording import UNTITLED_SESSION

#: Compact harness badges so mixed sessions stay legible in a 26–30 column sidebar.
_HARNESS_TAGS: dict[str, str] = {
    "codex": "cx",
    "claude-code": "cl",
    "agy": "ag",
}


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


def _harness_tag(session: TuiSessionState) -> str:
    parts: list[str] = []
    if session.runtime_kind == "external" and session.harness_id:
        short = _HARNESS_TAGS.get(session.harness_id, session.harness_id[:4])
        parts.append(f"[{short}]")
    if session.locked:
        parts.append("[ro]")
    return " ".join(parts)


class WorkspaceSidebar(Widget):
    """Two-level workspace and session tree with anti-jitter focus freeze."""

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
        self._selected: tuple[str, Path | None, str | None] | None = None
        self._scroll_top = 0
        self._focused = False
        self._hovered = False
        self._hover_row: int | None = None
        self._hover_new = False
        self._hover_fold_all = False
        self._spinner_index = 0
        self._last_spinner_at = 0.0
        self._new_hitboxes: dict[int, tuple[int, int, Path]] = {}
        self._fold_all_hitbox: tuple[int, int, int] | None = None
        self._renaming_key: str | None = None
        self._rename_text: str = ""
        self._rename_cursor: int = 0
        self._hint_focus = "Shift+Tab"
        self._hint_toggle = "Ctrl+\\"
        self._hint_chord = "Ctrl+X"

    @property
    def is_renaming(self) -> bool:
        """Whether a session title is currently being edited inline."""
        return self._renaming_key is not None

    def set_keybind_hints(self, *, focus: str, toggle: str, chord: str) -> None:
        """Update footer shortcut hints when the user customizes keybinds."""
        self._hint_focus = focus or "Shift+Tab"
        self._hint_toggle = toggle or "Ctrl+\\"
        self._hint_chord = chord or "Ctrl+X"
        self.invalidate()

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
        """Clear hover state and unfreeze sorting when the pointer leaves the sidebar."""
        if self._hovered or self._hover_row is not None or self._hover_new or self._hover_fold_all:
            self._hovered = False
            self._hover_row = None
            self._hover_new = False
            self._hover_fold_all = False
            self._sync_freeze()
            host.invalidate()

    def clear_interaction_state(self) -> None:
        """Release hover/focus freeze when the sidebar is hidden or collapsed by resize."""
        self._hovered = False
        self._focused = False
        self._hover_row = None
        self._hover_new = False
        self._hover_fold_all = False
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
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

    def _sync_freeze(self) -> None:
        self.workbench.set_sort_frozen(self._focused or self._hovered)

    def on_focus(self) -> None:
        self._focused = True
        self._sync_freeze()
        rows = self.build_rows()
        if rows:
            idx = self._selected_index(rows)
            self._selected = rows[idx].identity
        self.invalidate()

    def on_blur(self) -> None:
        self._focused = False
        self._renaming_key = None
        self._rename_text = ""
        self._rename_cursor = 0
        self._sync_freeze()
        self.invalidate()

    def measure(self, constraints: Constraints) -> Size:
        width = constraints.max_width if constraints.max_width is not None else self.workbench.sidebar_width
        height = constraints.max_height if constraints.max_height is not None else 1
        return constraints.constrain(Size(width, height))

    @staticmethod
    def _footer_rows(height: int) -> int:
        if height >= 8:
            return 3
        if height >= 6:
            return 2
        if height >= 4:
            return 1
        return 0

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        rows = self.build_rows()
        self._new_hitboxes.clear()
        self._fold_all_hitbox = None
        height = self.rect.height
        footer_rows = self._footer_rows(height)
        list_height = max(1, height - footer_rows)
        selected_idx = self._selected_index(rows)
        if self._focused:
            self._ensure_visible(selected_idx, list_height)
        max_scroll = max(0, len(rows) - list_height)
        self._scroll_top = max(0, min(self._scroll_top, max_scroll))
        labels = self.workbench.workspace_labels()

        for offset in range(list_height):
            row_idx = self._scroll_top + offset
            if row_idx >= len(rows):
                break
            row = rows[row_idx]
            y = self.rect.y + offset
            is_selected = self._focused and row_idx == selected_idx
            is_active = row.kind == "session" and row.session_key == self.workbench.active_session_key
            is_hovered = self._hovered and self._hover_row == row_idx
            bg = theme.selection if is_selected else (theme.surface if (is_active or is_hovered) else None)
            if bg is not None:
                canvas.fill(self.rect.x, y, self.rect.width, 1, Style(background=bg))
            self._paint_row(
                canvas,
                y,
                row,
                labels,
                bg=bg,
                active=is_active,
                selected=is_selected,
                hovered_new=is_hovered and self._hover_new,
                hovered_fold=is_hovered and self._hover_fold_all,
            )

        if footer_rows:
            self._paint_footer(canvas, footer_rows)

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
            if self.is_renaming:
                hint_lines: tuple[str, ...] = (
                    "Rename session title",
                    "Enter save · Esc cancel",
                )
            elif self._focused:
                hint_lines = (
                    "↑↓ ←→ c fold p pin i rename",
                    f"Enter · n new · {self._hint_focus}",
                )
            else:
                hint_lines = (
                    f"{self._hint_focus} focus · Drag bar",
                    f"{self._hint_toggle} hide · {self._hint_chord} menu",
                )
        elif footer_rows == 2:
            if self.is_renaming:
                hint_lines = (
                    "Rename session title",
                    "Enter save · Esc cancel",
                )
            elif self._focused:
                hint_lines = (
                    "↑↓ ←→ c fold p pin i rename",
                    f"Enter · n new · {self._hint_focus}",
                )
            else:
                hint_lines = (
                    f"{self._hint_focus} focus · Drag bar",
                    f"{self._hint_toggle} hide · {self._hint_chord} menu",
                )
        else:
            if self.is_renaming:
                hint_lines = ("Enter save · Esc cancel",)
            else:
                hint_lines = (
                    f"↑↓ · p pin · {self._hint_focus}" if self._focused else f"{self._hint_focus} focus · Drag bar",
                )
        hint_fg = theme.subtle if self._focused else theme.muted
        for offset, raw in enumerate(hint_lines):
            text = truncate(f" {raw}", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(x, start_y + offset, (Span(text, Style(foreground=hint_fg)),), max_width=width)

    def _paint_row(
        self,
        canvas: Canvas,
        y: int,
        row: SidebarRow,
        labels: dict[Path, str],
        *,
        bg: str | None,
        active: bool,
        selected: bool,
        hovered_new: bool = False,
        hovered_fold: bool = False,
    ) -> None:
        theme = self.theme
        x = self.rect.x
        width = self.rect.width
        if row.kind == "workspace" and row.workspace is not None:
            entry = self.workbench.workspaces[row.workspace]
            arrow = "▸" if entry.collapsed else "▾"
            pin = "★" if entry.pinned else "☆"
            attn, work, unread = self.workbench.workspace_summary(row.workspace)
            rollup = ""
            if entry.collapsed:
                parts = []
                if attn:
                    parts.append(f"{attn}!")
                if work:
                    parts.append(f"{work}⚡")
                if unread:
                    parts.append(f"{unread}●")
                if parts:
                    rollup = " ".join(parts) + " "
            plus = "[+]"
            right_text = f"{rollup}{plus}"
            right_w = display_width(right_text)
            left_budget = max(1, width - right_w - 1)
            prefix = f"{arrow} {pin} "
            name = truncate(
                labels.get(row.workspace, entry.label), max(1, left_budget - display_width(prefix)), ellipsis=ELLIPSIS
            )
            left_style = Style(foreground=theme.text, background=bg, bold=True)
            canvas.draw_spans(
                x,
                y,
                (
                    Span(f"{arrow} ", Style(foreground=theme.muted, background=bg)),
                    Span(
                        f"{pin} ",
                        Style(
                            foreground=theme.accent_bright if entry.pinned else theme.muted,
                            background=bg,
                            bold=entry.pinned,
                        ),
                    ),
                    Span(name, left_style),
                ),
                max_width=left_budget,
            )
            plus_x = x + max(0, width - display_width(plus))
            if rollup:
                rollup_x = max(x + left_budget, plus_x - display_width(rollup))
                rollup_fg = theme.warning if attn else (theme.accent if work else theme.addition)
                canvas.draw_spans(
                    rollup_x,
                    y,
                    (Span(rollup, Style(foreground=rollup_fg, background=bg, bold=True)),),
                    max_width=plus_x - rollup_x,
                )
            canvas.draw_spans(
                plus_x,
                y,
                (
                    Span(
                        plus,
                        Style(
                            foreground=theme.accent_bright if hovered_new else theme.accent, background=bg, bold=True
                        ),
                    ),
                ),
                max_width=display_width(plus),
            )
            self._new_hitboxes[y] = (plus_x, plus_x + display_width(plus), row.workspace)
            return

        if row.kind == "session" and row.session_key is not None:
            session = self.workbench.sessions.get(row.session_key)
            if session is None:
                return
            if self._renaming_key == row.session_key:
                self._paint_rename_row(canvas, x, y, width, bg)
                return
            glyph, glyph_fg = self._session_glyph(session)
            pin = "★" if session.pinned else "☆"
            pin_w = display_width(pin)
            tag = _harness_tag(session)
            tag_w = pin_w + (1 + display_width(tag) if tag else 0)
            title_budget = max(1, width - 4 - tag_w)
            title = truncate(session.title, title_budget, ellipsis=ELLIPSIS)
            fg = (
                theme.text
                if (active or selected or session.unread or session.is_attention or session.is_working)
                else theme.muted
            )
            spans = [
                Span("  ", Style(background=bg)),
                Span(
                    f"{glyph} ",
                    Style(foreground=glyph_fg, background=bg, bold=session.is_attention or session.is_working),
                ),
                Span(title, Style(foreground=fg, background=bg, bold=active or session.unread)),
            ]
            canvas.draw_spans(x, y, tuple(spans), max_width=max(1, width - tag_w))
            pin_x = x + max(0, width - pin_w)
            canvas.draw_spans(
                pin_x,
                y,
                (
                    Span(
                        pin,
                        Style(
                            foreground=theme.accent_bright if session.pinned else theme.muted,
                            background=bg,
                            bold=session.pinned,
                        ),
                    ),
                ),
                max_width=pin_w,
            )
            if tag:
                tag_x = x + max(0, width - pin_w - 1 - display_width(tag))
                canvas.draw_spans(
                    tag_x,
                    y,
                    (Span(tag, Style(foreground=theme.subtle, background=bg)),),
                    max_width=display_width(tag),
                )
            return

        if row.kind == "more":
            ws_entry = self.workbench.workspaces.get(row.workspace) if row.workspace is not None else None
            has_disk = ws_entry is not None and ws_entry.has_more_on_disk
            if row.hidden_count <= 0:
                label = "  … Load more sessions"
            else:
                step = min(HISTORY_PAGE_STEP, row.hidden_count)
                suffix = "+" if has_disk else ""
                label = (
                    f"  … +{step} more ({row.hidden_count}{suffix} left)"
                    if row.hidden_count > HISTORY_PAGE_STEP or has_disk
                    else f"  … +{row.hidden_count} more"
                )
            text = truncate(label, width, ellipsis=ELLIPSIS)
            canvas.draw_spans(x, y, (Span(text, Style(foreground=theme.muted, background=bg)),), max_width=width)
            return

        if row.kind == "less":
            text = truncate("  − Show less", width, ellipsis=ELLIPSIS)
            canvas.draw_spans(x, y, (Span(text, Style(foreground=theme.subtle, background=bg)),), max_width=width)
            return

        if row.kind == "add":
            has_expanded = any(not entry.collapsed for entry in self.workbench.workspaces.values())
            fold_btn = "[fold]" if has_expanded and width >= 22 else ""
            fold_w = display_width(fold_btn)
            add_budget = max(1, width - (fold_w + 1 if fold_btn else 0))
            text = truncate("  + Add workspace", add_budget, ellipsis=ELLIPSIS)
            canvas.draw_spans(x, y, (Span(text, Style(foreground=theme.accent, background=bg)),), max_width=add_budget)
            if fold_btn:
                fold_x = x + max(0, width - fold_w)
                canvas.draw_spans(
                    fold_x,
                    y,
                    (
                        Span(
                            fold_btn,
                            Style(foreground=theme.text if hovered_fold else theme.muted, background=bg),
                        ),
                    ),
                    max_width=fold_w,
                )
                self._fold_all_hitbox = (y, fold_x, fold_x + fold_w)

    def _session_glyph(self, session: TuiSessionState) -> tuple[str, str]:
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
        return "○", theme.muted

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
            return self._handle_key(event, host)
        return False

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        inside = self.rect.contains(event.x, event.y)
        list_height = max(1, self.rect.height - self._footer_rows(self.rect.height))
        if event.action is MouseAction.MOVE:
            rel_y = event.y - self.rect.y
            rows = self.build_rows() if inside else []
            next_row = (
                self._scroll_top + rel_y
                if (inside and 0 <= rel_y < list_height and self._scroll_top + rel_y < len(rows))
                else None
            )
            box = self._new_hitboxes.get(event.y) if inside else None
            next_new = box is not None and box[0] <= event.x < box[1]
            fold_box = self._fold_all_hitbox if inside else None
            next_fold = fold_box is not None and fold_box[0] == event.y and fold_box[1] <= event.x < fold_box[2]
            if (
                self._hovered != inside
                or self._hover_row != next_row
                or self._hover_new != next_new
                or self._hover_fold_all != next_fold
            ):
                self._hovered = inside
                self._hover_row = next_row
                self._hover_new = next_new
                self._hover_fold_all = next_fold
                self._sync_freeze()
                host.invalidate()
            return False
        if not inside:
            return False
        if event.action is MouseAction.SCROLL_UP:
            self._scroll_top = max(0, self._scroll_top - 1)
            host.invalidate()
            return True
        if event.action is MouseAction.SCROLL_DOWN:
            rows = self.build_rows()
            self._scroll_top = min(max(0, len(rows) - list_height), self._scroll_top + 1)
            host.invalidate()
            return True
        if event.action is MouseAction.DOWN and event.button in (0, 1):
            rel_y = event.y - self.rect.y
            if rel_y >= list_height:
                host.focus(self)
                return True
            if self._fold_all_hitbox is not None:
                fy, fx0, fx1 = self._fold_all_hitbox
                if event.y == fy and fx0 <= event.x < fx1:
                    host.focus(self)
                    if self._on_collapse_all is not None:
                        self._on_collapse_all()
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
                if row.kind != "session":
                    host.focus(self)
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
        list_height = max(1, self.rect.height - self._footer_rows(self.rect.height))
        key = event_key(event)
        if key in ("up", "k"):
            idx = max(0, idx - 1)
            self._selected = rows[idx].identity
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("down", "j"):
            idx = min(len(rows) - 1, idx + 1)
            self._selected = rows[idx].identity
            self._ensure_visible(idx, list_height)
            host.invalidate()
            return True
        if key in ("left", "h"):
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
