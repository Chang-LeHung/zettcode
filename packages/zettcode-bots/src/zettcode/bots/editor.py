"""Interactive Bot creator / editor modal used by ``/bot new``, ``/bot edit``, and the left sidebar ``BOTS +`` action."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from zettcode.sdk.bots import DEFAULT_BOT_HARNESS, BotRecord
from zettcode.sdk.harnesses import (
    daemon_default_permission,
    daemon_permissions,
    external_backends,
    external_harness_title,
)
from zettcode.session_mode import BotRole
from zettcode.tui import (
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Rect,
    Size,
    Span,
    Style,
    TextArea,
    TextEvent,
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate, wrap_columns, wrap_words

from .panel import _clamp_wrapped_lines, _paint_key_hints, _permission_color
from .roles import BUILTIN_BOT_ROLES, CUSTOM_ROLE_NAME

__all__ = ["BotEditorDraft", "BotEditorPage"]

_PERMISSIONS = ("full", "safe", "ask", "deny")
_PERMISSION_DESCRIPTIONS: dict[str, str] = {
    "full": "Unrestricted shell & file access for workers",
    "safe": "Read-only & safe commands; no destructive writes",
    "ask": "Prompt for approval before running shell commands",
    "deny": "Disable shell execution in worker sessions",
    "auto": "Autonomous worker execution without approval prompts",
    "workspace-write": "Workspace-scoped writes in worker sessions",
    "read-only": "Read-only workspace access in worker sessions",
}


def _available_harnesses(existing_harness: str | None = None) -> tuple[str, ...]:
    choices: list[str] = [DEFAULT_BOT_HARNESS]
    for hid in external_backends():
        if daemon_permissions(hid):
            choices.append(hid)
    if existing_harness and existing_harness not in choices:
        choices.append(existing_harness)
    return tuple(choices)


def _harness_label(harness: str) -> str:
    if harness == DEFAULT_BOT_HARNESS:
        return "ZettCode"
    title = external_harness_title(harness)
    if title and title != harness:
        return f"{title} ({harness})"
    return harness


def _permissions_for_harness(harness: str, *, fallback_permission: str | None = None) -> tuple[str, ...]:
    if harness == DEFAULT_BOT_HARNESS:
        return _PERMISSIONS
    modes = daemon_permissions(harness)
    choices: list[str] = list(modes) if modes else []
    if fallback_permission and fallback_permission not in choices:
        choices.append(fallback_permission)
    return tuple(choices) if choices else ("auto",)


_ROLE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_CUSTOM_PRESET = BotRole(
    name=CUSTOM_ROLE_NAME,
    title="Custom",
    description="Type any custom role slug",
    system_prompt="",
    default_worker_permission="full",
    default_max_concurrency=5,
)


@dataclass(frozen=True, slots=True)
class BotEditorDraft:
    """Validated form submission returned by :class:`BotEditorPage`."""

    name: str
    workspace: Path
    role: str
    worker_permission: str
    max_concurrency: int
    custom_prompt: str
    harness: str = DEFAULT_BOT_HARNESS


class BotEditorPage(Widget):
    """Multi-field modal for creating or editing a first-class Bot."""

    def __init__(
        self,
        *,
        default_workspace: Path,
        roles: Sequence[BotRole] = BUILTIN_BOT_ROLES,
        harnesses: Sequence[str] | None = None,
        existing: BotRecord | None = None,
        on_submit: Callable[[BotEditorDraft], None],
        on_cancel: Callable[[], None],
    ) -> None:
        super().__init__()
        self._existing = existing
        base_roles = tuple(r for r in (roles or BUILTIN_BOT_ROLES) if r.name != CUSTOM_ROLE_NAME) or BUILTIN_BOT_ROLES
        self._roles: tuple[BotRole, ...] = (*base_roles, _CUSTOM_PRESET)
        existing_harness = existing.harness if existing is not None else None
        if harnesses is not None:
            deduped = list(dict.fromkeys(h.strip().lower() for h in harnesses if h and h.strip()))
            if not deduped:
                deduped = [DEFAULT_BOT_HARNESS]
            if existing_harness and existing_harness not in deduped:
                deduped.append(existing_harness)
            self._harnesses: tuple[str, ...] = tuple(deduped)
        else:
            self._harnesses = _available_harnesses(existing_harness)
        self._on_submit = on_submit
        self._on_cancel = on_cancel
        self._error: str = ""

        self._name = TextArea(
            prompt="", placeholder="e.g. Release Orchestrator", max_height=1, on_submit=lambda _: False
        )
        self._workspace = TextArea(prompt="", max_height=1, on_submit=lambda _: False)
        self._custom_role = TextArea(
            prompt="", placeholder="e.g. release-lead", max_height=1, on_submit=lambda _: False
        )
        self._concurrency = TextArea(prompt="", max_height=1, on_submit=lambda _: False)
        self._prompt = TextArea(
            prompt="",
            placeholder="Optional extra instructions (Shift+Enter newline)",
            max_height=3,
            on_submit=lambda _: False,
        )

        if existing is not None:
            self._name.set_text(existing.name)
            self._workspace.set_text(str(existing.workspace))
            self._concurrency.set_text(str(existing.max_concurrency))
            self._prompt.set_text(existing.custom_prompt)
            role_names = [r.name for r in base_roles]
            if existing.role in role_names:
                self._role_idx = role_names.index(existing.role)
                self._custom_role.set_text("")
            else:
                # Unknown or custom role: select Custom preset and populate the editable role slug field.
                self._role_idx = len(self._roles) - 1
                self._custom_role.set_text(existing.role)
            self._harness_idx = self._harnesses.index(existing.harness) if existing.harness in self._harnesses else 0
            perms = self._permissions()
            self._perm_idx = perms.index(existing.worker_permission) if existing.worker_permission in perms else 0
        else:
            self._name.set_text("")
            self._workspace.set_text(str(default_workspace))
            self._custom_role.set_text("")
            self._concurrency.set_text(str(self._roles[0].default_max_concurrency))
            self._prompt.set_text("")
            self._role_idx = 0
            self._harness_idx = 0
            perms = self._permissions()
            default_perm = self._default_permission_for(self._current_harness())
            self._perm_idx = perms.index(default_perm) if default_perm in perms else 0

        self._fields: tuple[TextArea, ...] = (
            self._name,
            self._workspace,
            self._custom_role,
            self._concurrency,
            self._prompt,
        )
        # 0=name, 1=workspace, 2=role preset, 6=custom role slug (when Custom selected),
        # 7=worker harness, 3=permission, 4=concurrency, 5=prompt
        self._active_row = 0
        self._row_rects: dict[int, Rect] = {}
        self._label_w = 14
        self._role_desc_rect: Rect | None = None
        self._role_desc_lines: tuple[str, ...] = ()
        self._role_desc_inline = False

    def _current_harness(self) -> str:
        return self._harnesses[self._harness_idx]

    def _permissions(self) -> tuple[str, ...]:
        fallback = (
            self._existing.worker_permission
            if self._existing is not None and self._current_harness() == self._existing.harness
            else None
        )
        return _permissions_for_harness(self._current_harness(), fallback_permission=fallback)

    def _current_permission(self) -> str:
        perms = self._permissions()
        return perms[self._perm_idx % len(perms)]

    def _default_permission_for(self, harness: str) -> str:
        if harness == DEFAULT_BOT_HARNESS:
            role = self._roles[self._role_idx]
            if role.name != CUSTOM_ROLE_NAME and role.default_worker_permission in _PERMISSIONS:
                return role.default_worker_permission
            return "full"
        default = daemon_default_permission(harness)
        if default is not None:
            return default
        perms = _permissions_for_harness(harness)
        return perms[0]

    @property
    def _is_custom_role(self) -> bool:
        return self._roles[self._role_idx].name == CUSTOM_ROLE_NAME

    def _row_order(self) -> tuple[int, ...]:
        if self._is_custom_role:
            return (0, 1, 2, 6, 7, 3, 4, 5)
        return (0, 1, 2, 7, 3, 4, 5)

    @property
    def focusable(self) -> bool:
        return self._active_editor() is None

    @property
    def children(self) -> tuple[Widget, ...]:
        return self._fields

    def _active_editor(self) -> TextArea | None:
        return {
            0: self._name,
            1: self._workspace,
            6: self._custom_role if self._is_custom_role else None,
            4: self._concurrency,
            5: self._prompt,
        }.get(self._active_row)

    def _focus_active(self, host: Host) -> None:
        editor = self._active_editor()
        host.focus(editor if editor is not None else self)
        host.invalidate()

    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 88
        h = constraints.max_height if constraints.max_height is not None else 18
        return constraints.constrain(Size(max(36, w), max(12, h)))

    def set_error(self, message: str) -> None:
        """Display an inline validation or persistence error without closing the modal."""
        self._error = message
        self.invalidate()
        if self.app is not None:
            # A persistence error arrives from a background submit, so wake the frame loop to show it.
            self.app.invalidate()

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self._row_rects.clear()
        self._role_desc_rect = None
        self._role_desc_lines = ()
        self._role_desc_inline = False
        if rect.empty:
            for editor in self._fields:
                editor.layout(Rect(rect.x, rect.y, 0, 0))
            return

        pad_x = 1 if rect.width < 52 else 2
        inner_x = rect.x + pad_x
        inner_w = max(10, rect.width - pad_x * 2)
        label_w = 13 if rect.width < 52 else 14
        self._label_w = label_w
        field_x = inner_x + label_w
        field_w = max(8, inner_w - label_w)

        # Header (1) + footer (1) + error row reserve (1 when height >= 11).
        footer_reserve = 2 if rect.height >= 11 else 1
        top_pad = 1 if rect.height >= 15 else 0
        y = rect.y + 1 + top_pad
        content_bottom = max(y + 1, rect.bottom - footer_reserve)
        avail_h = max(1, content_bottom - y)

        # Base minimum rows needed for the 7 fields:
        # Name(1), Workspace(1), Role(1), Harness(1), Perm(1), Concurrency(1), Prompt(1).
        extra_h = max(0, avail_h - 7)

        # Allocate wrapped Role description lines right under Role when it does not fit inline.
        role = self._roles[self._role_idx]
        role_desc_h = 0
        if not self._is_custom_role and role.description:
            role_icon = self.icons.role_icon(role.name)
            role_pill = f"‹ {role_icon} {role.title} ({role.name}) ›"
            if display_width(role_pill) + 2 + display_width(role.description) <= field_w:
                self._role_desc_inline = True
            elif extra_h >= 1:
                wrapped = wrap_words(role.description, field_w) or []
                max_desc = min(2, extra_h)
                clamped_desc, _ = _clamp_wrapped_lines(wrapped, max_desc, field_w)
                self._role_desc_lines = tuple(clamped_desc)
                role_desc_h = len(self._role_desc_lines)
                extra_h -= role_desc_h

        # Let long Name / Workspace values wrap to 2 rows instead of scrolling off the start when height allows.
        name_h = 2 if (extra_h >= 2 and display_width(self._name.text) >= field_w) else 1
        extra_h -= name_h - 1
        ws_h = 2 if (extra_h >= 2 and display_width(self._workspace.text) >= field_w) else 1
        extra_h -= ws_h - 1
        self._name.max_height = name_h
        self._workspace.max_height = ws_h

        # Give Prompt generous vertical space (up to 12 rows) to fill available panel height cleanly.
        prompt_target = min(12, 1 + max(0, extra_h - (1 if extra_h >= 4 else 0)))
        extra_h = max(0, extra_h - (prompt_target - 1))
        gap_before_prompt = 1 if extra_h >= 1 else 0
        extra_h -= gap_before_prompt

        # Place Name, Workspace, Role (+ optional description), Harness, Permission, Concurrency.
        field_specs: tuple[tuple[int, TextArea | None, int], ...] = (
            (0, self._name, name_h),
            (1, self._workspace, ws_h),
            (2, None, 1),
            (7, None, 1),
            (3, None, 1),
            (4, self._concurrency, 1),
        )
        custom_placed = False
        for row_id, widget, row_h in field_specs:
            if y < content_bottom:
                actual_h = min(row_h, content_bottom - y)
                self._row_rects[row_id] = Rect(inner_x, y, inner_w, actual_h)
                if row_id == 2 and self._is_custom_role and field_w >= 8:
                    prefix_w = 12 if field_w > 16 else max(4, field_w // 2)
                    custom_w = max(4, field_w - prefix_w)
                    self._custom_role.layout(Rect(field_x + prefix_w, y, custom_w, 1))
                    self._row_rects[6] = Rect(field_x + prefix_w, y, custom_w, 1)
                    custom_placed = True
                elif row_id == 4 and widget is not None:
                    conc_w = min(field_w, 6)
                    widget.layout(Rect(field_x, y, conc_w, 1))
                elif widget is not None:
                    widget.layout(Rect(field_x, y, field_w, actual_h))
                y += actual_h
                if row_id == 2 and role_desc_h > 0 and y < content_bottom:
                    desc_h = min(role_desc_h, content_bottom - y)
                    self._role_desc_rect = Rect(field_x, y, field_w, desc_h)
                    y += desc_h
            elif widget is not None:
                widget.layout(Rect(field_x, y, 0, 0))

        if not custom_placed:
            self._custom_role.layout(Rect(field_x, rect.y, 0, 0))

        y += gap_before_prompt
        prompt_h = max(0, min(prompt_target, content_bottom - y))
        self._prompt.max_height = max(1, prompt_h)
        if prompt_h > 0:
            self._row_rects[5] = Rect(inner_x, y, inner_w, prompt_h)
            self._prompt.layout(Rect(field_x, y, field_w, prompt_h))
        else:
            self._prompt.layout(Rect(field_x, y, 0, 0))

    @staticmethod
    def _wrap_tail_preview(text: str, width: int, height: int) -> list[str]:
        """Keep the exact tail of a long path wrapped cleanly into ``height`` rows, even with CJK glyphs."""
        if width <= 0 or height <= 0:
            return []
        wrapped_full = wrap_columns(text, width)
        if len(wrapped_full) <= height:
            return wrapped_full
        # Build the suffix greedily from the end, then trim from the left until ``… + tail`` wraps into <= height rows.
        total_budget = width * height
        ell_w = display_width(ELLIPSIS)
        rem = max(0, total_budget - ell_w)
        kept: list[str] = []
        used = 0
        for ch in reversed(text):
            cw = display_width(ch)
            if used + cw > rem:
                break
            kept.append(ch)
            used += cw
        tail_chars = list(reversed(kept))
        while tail_chars:
            candidate = ELLIPSIS + "".join(tail_chars)
            lines = wrap_columns(candidate, width)
            if len(lines) <= height:
                return lines
            tail_chars.pop(0)
        return [truncate(text, width, ellipsis=ELLIPSIS)]

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        icons = self.icons
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        canvas.fill(x, y, w, h, Style(background=theme.surface))
        title = f"Edit Bot: {self._existing.name}" if self._existing is not None else "New Bot"
        canvas.fill(x, y, w, 1, Style(background=theme.surface_alt))
        canvas.draw_spans(
            x + 1,
            y,
            (
                Span(f"{icons.bot} ", Style(foreground=theme.tools.subagent, background=theme.surface_alt, bold=True)),
                Span(
                    truncate(title, max(1, w - 4), ellipsis=ELLIPSIS),
                    Style(foreground=theme.text, background=theme.surface_alt, bold=True),
                ),
            ),
            max_width=max(1, w - 2),
        )

        labels = {
            0: "Name",
            1: "Workspace",
            2: "Role",
            7: "Harness",
            3: "Permission",
            4: "Concurrency",
            5: "Prompt",
        }
        label_w = self._label_w
        for row_id in (0, 1, 2, 7, 3, 4, 5):
            row_rect = self._row_rects.get(row_id)
            if row_rect is None:
                continue
            active = row_id == self._active_row or (row_id == 2 and self._active_row == 6)
            if active:
                for dy in range(row_rect.height):
                    canvas.draw_text(
                        x,
                        row_rect.y + dy,
                        "▌",
                        Style(foreground=theme.accent_bright, background=theme.surface, bold=True),
                        max_width=1,
                    )
            label_style = Style(
                foreground=theme.accent_bright if active else theme.subtle,
                background=theme.surface,
                bold=active,
            )
            canvas.draw_text(row_rect.x, row_rect.y, f"{labels[row_id]}:", label_style, max_width=label_w - 1)
            val_x = row_rect.x + label_w
            val_w = max(1, row_rect.width - label_w)
            if row_id == 2:
                role = self._roles[self._role_idx]
                role_selector_active = self._active_row == 2
                val_bg = theme.selection if role_selector_active else theme.surface_alt
                if self._is_custom_role:
                    prefix_budget = 11 if val_w > 16 else max(4, val_w // 2 - 1)
                    val = "‹ Custom ›" if prefix_budget >= 10 else "‹C›"
                    canvas.draw_text(
                        val_x,
                        row_rect.y,
                        truncate(val, prefix_budget, ellipsis=ELLIPSIS),
                        Style(foreground=theme.tools.subagent, background=val_bg, bold=True),
                        max_width=prefix_budget,
                    )
                else:
                    role_icon = icons.role_icon(role.name)
                    val = f"‹ {role_icon} {role.title} ({role.name}) ›"
                    val_spans: list[Span] = [
                        Span(
                            truncate(val, val_w, ellipsis=ELLIPSIS),
                            Style(foreground=theme.tools.subagent, background=val_bg, bold=True),
                        )
                    ]
                    used = display_width(val)
                    if self._role_desc_inline and role.description and used + 3 < val_w:
                        desc_budget = val_w - used - 2
                        val_spans.append(Span("  ", Style(background=theme.surface)))
                        val_spans.append(
                            Span(
                                truncate(role.description, desc_budget, ellipsis=ELLIPSIS),
                                Style(foreground=theme.muted, background=theme.surface),
                            )
                        )
                    canvas.draw_spans(val_x, row_rect.y, tuple(val_spans), max_width=val_w)
            elif row_id == 7:
                harness = self._current_harness()
                harness_label = _harness_label(harness)
                val = f"‹ {harness_label} ›"
                val_bg = theme.selection if active else theme.surface_alt
                harness_spans: list[Span] = [
                    Span(
                        truncate(val, val_w, ellipsis=ELLIPSIS),
                        Style(foreground=theme.accent_bright, background=val_bg, bold=True),
                    )
                ]
                harness_hint = "default worker daemon engine"
                used = display_width(val)
                if used + 4 < val_w:
                    harness_spans.append(Span("  ", Style(background=theme.surface)))
                    harness_spans.append(
                        Span(
                            truncate(harness_hint, val_w - used - 2, ellipsis=ELLIPSIS),
                            Style(foreground=theme.muted, background=theme.surface),
                        )
                    )
                canvas.draw_spans(val_x, row_rect.y, tuple(harness_spans), max_width=val_w)
            elif row_id == 3:
                perm = self._current_permission()
                perm_fg = _permission_color(theme, perm)
                val = f"‹ {perm} ›"
                val_bg = theme.selection if active else blend(theme.surface_alt, perm_fg, 0.14)
                perm_spans: list[Span] = [
                    Span(
                        truncate(val, val_w, ellipsis=ELLIPSIS),
                        Style(foreground=perm_fg, background=val_bg, bold=True),
                    )
                ]
                perm_desc = _PERMISSION_DESCRIPTIONS.get(perm, "")
                used = display_width(val)
                if perm_desc and used + 4 < val_w:
                    perm_spans.append(Span("  ", Style(background=theme.surface)))
                    perm_spans.append(
                        Span(
                            truncate(perm_desc, val_w - used - 2, ellipsis=ELLIPSIS),
                            Style(foreground=theme.muted, background=theme.surface),
                        )
                    )
                canvas.draw_spans(val_x, row_rect.y, tuple(perm_spans), max_width=val_w)
            elif row_id == 4:
                conc_w = self._concurrency.rect.width
                hint_x = val_x + conc_w + 2
                hint_w = (row_rect.x + row_rect.width) - hint_x
                if hint_w >= 8:
                    hint_text = "advisory max parallel workers (1–32)" if hint_w >= 24 else "1–32 workers"
                    canvas.draw_text(
                        hint_x,
                        row_rect.y,
                        truncate(hint_text, hint_w, ellipsis=ELLIPSIS),
                        Style(foreground=theme.muted, background=theme.surface),
                        max_width=hint_w,
                    )

        if self._role_desc_rect is not None and self._role_desc_lines:
            for idx, desc_line in enumerate(self._role_desc_lines[: self._role_desc_rect.height]):
                canvas.draw_text(
                    self._role_desc_rect.x,
                    self._role_desc_rect.y + idx,
                    truncate(desc_line, self._role_desc_rect.width, ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=theme.surface),
                    max_width=self._role_desc_rect.width,
                )

        focused_widget = self.app.focused_widget() if self.app is not None else None
        for editor in self._fields:
            if editor.rect.empty:
                continue
            is_focused = focused_widget is editor
            field_bg = blend(theme.surface_alt, theme.accent, 0.14) if is_focused else theme.surface_alt
            canvas.fill(
                editor.rect.x,
                editor.rect.y,
                editor.rect.width,
                editor.rect.height,
                Style(background=field_bg),
            )
            # An unfocused Name/Workspace/Role TextArea with text longer than its box scrolls past the beginning to
            # the trailing cursor; paint a clean wrapped/tail-ellipsis preview across its rows instead.
            if (
                not is_focused
                and editor in (self._name, self._workspace, self._custom_role)
                and editor.text
                and len(wrap_columns(editor.text, editor.rect.width)) > editor.rect.height
            ):
                if editor is self._workspace:
                    preview_lines = self._wrap_tail_preview(editor.text, editor.rect.width, editor.rect.height)
                else:
                    preview_lines, _ = _clamp_wrapped_lines(
                        wrap_columns(editor.text, editor.rect.width),
                        editor.rect.height,
                        editor.rect.width,
                    )
                for line_idx, piece in enumerate(preview_lines[: editor.rect.height]):
                    canvas.draw_text(
                        editor.rect.x,
                        editor.rect.y + line_idx,
                        piece,
                        Style(foreground=theme.text, background=field_bg),
                        max_width=editor.rect.width,
                    )
            else:
                editor.render(canvas)

        footer_y = self.rect.bottom - 1
        err_pad = 1 if w < 52 else 2
        if self._error and footer_y > y + 1:
            canvas.draw_text(
                x + err_pad,
                footer_y - 1,
                truncate(self._error, max(1, w - err_pad * 2), ellipsis=ELLIPSIS),
                Style(foreground=theme.error, background=theme.surface, bold=True),
                max_width=max(1, w - err_pad * 2),
            )
        _paint_key_hints(
            canvas,
            x,
            footer_y,
            w,
            theme,
            (
                ("Enter", "save", "accent"),
                ("Tab/↑↓", "field", None),
                ("‹›", "cycle", None),
                ("Shift+Enter", "newline", None),
                ("Esc", "cancel", None),
            ),
            background=theme.surface_alt,
            focused=True,
            preserve_last=True,
        )

    def cursor(self):
        editor = self._active_editor()
        return editor.cursor() if editor is not None else None

    def submit(self) -> bool:
        """Validate form fields and invoke ``on_submit`` if valid."""
        name = self._name.text.strip()
        if not name:
            self._error = "Bot name is required"
            self.invalidate()
            return False
        ws_raw = self._workspace.text.strip()
        if not ws_raw:
            self._error = "Workspace path is required"
            self.invalidate()
            return False
        ws = Path(ws_raw).expanduser().resolve()
        if not ws.is_dir():
            self._error = f"Workspace directory does not exist: {ws}"
            self.invalidate()
            return False
        if self._is_custom_role:
            role_slug = self._custom_role.text.strip().lower()
            if not role_slug:
                self._error = "Custom role slug is required (e.g. release-lead)"
                self.invalidate()
                return False
            if not _ROLE_SLUG_RE.fullmatch(role_slug):
                self._error = "Role must be lowercase letters, digits, '-' or '_' starting with a letter"
                self.invalidate()
                return False
        else:
            role_slug = self._roles[self._role_idx].name
        conc_raw = self._concurrency.text.strip() or "5"
        try:
            conc = int(conc_raw)
        except ValueError:
            self._error = "Concurrency must be an integer between 1 and 32"
            self.invalidate()
            return False
        if conc < 1 or conc > 32:
            self._error = "Concurrency must be between 1 and 32"
            self.invalidate()
            return False
        self._error = ""
        draft = BotEditorDraft(
            name=name,
            workspace=ws,
            role=role_slug,
            worker_permission=self._current_permission(),
            max_concurrency=conc,
            custom_prompt=self._prompt.text.strip(),
            harness=self._current_harness(),
        )
        self._on_submit(draft)
        return True

    def _move_row(self, delta: int, host: Host) -> None:
        order = self._row_order()
        pos = order.index(self._active_row) if self._active_row in order else 0
        self._active_row = order[(pos + delta) % len(order)]
        self._focus_active(host)

    def _cycle_option(self, delta: int, host: Host) -> bool:
        if self._active_row == 2:
            self._role_idx = (self._role_idx + delta) % len(self._roles)
            role = self._roles[self._role_idx]
            if self._existing is None and role.name != CUSTOM_ROLE_NAME:
                perms = self._permissions()
                if self._current_harness() == DEFAULT_BOT_HARNESS and role.default_worker_permission in perms:
                    self._perm_idx = perms.index(role.default_worker_permission)
                self._concurrency.set_text(str(role.default_max_concurrency))
            if not self.rect.empty:
                self.layout(self.rect)
            host.invalidate()
            return True
        if self._active_row == 7:
            prev_perm = self._current_permission()
            self._harness_idx = (self._harness_idx + delta) % len(self._harnesses)
            perms = self._permissions()
            if prev_perm in perms:
                self._perm_idx = perms.index(prev_perm)
            else:
                default_perm = self._default_permission_for(self._current_harness())
                self._perm_idx = perms.index(default_perm) if default_perm in perms else 0
            host.invalidate()
            return True
        if self._active_row == 3:
            perms = self._permissions()
            self._perm_idx = (self._perm_idx + delta) % len(perms)
            host.invalidate()
            return True
        return False

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            # Check custom role inline TextArea before the surrounding row 2 rect.
            if (
                self._is_custom_role
                and not self._custom_role.rect.empty
                and self._custom_role.rect.contains(event.x, event.y)
            ):
                self._active_row = 6
                host.invalidate()
                return False
            for row_id in (0, 1, 2, 7, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    if row_id in (2, 7, 3):
                        self._cycle_option(1, host)
                        self._focus_active(host)
                        return True
                    # Let the TextArea itself also process the click for cursor placement, while keeping _active_row synced.
                    editor = self._active_editor()
                    if editor is not None and not editor.rect.contains(event.x, event.y):
                        self._focus_active(host)
                        return True
                    host.invalidate()
                    return False
        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            if key == "escape":
                self._on_cancel()
                return True
            if key == "tab" or (key == "down" and self._active_row != 5):
                self._move_row(1, host)
                return True
            if key in ("backtab", "shift_tab") or (key == "up" and self._active_row != 5):
                self._move_row(-1, host)
                return True
            if key == "ctrl_s":
                self.submit()
                return True
            if key == "enter" and not (isinstance(event, KeyEvent) and event.alt):
                self.submit()
                return True
            if self._active_row in (2, 7, 3):
                if key in ("left", "h"):
                    return self._cycle_option(-1, host)
                if key in ("right", "l", "space"):
                    return self._cycle_option(1, host)
        return False

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            if (
                self._is_custom_role
                and not self._custom_role.rect.empty
                and self._custom_role.rect.contains(event.x, event.y)
            ):
                self._active_row = 6
                self._focus_active(host)
                return True
            for row_id in (0, 1, 2, 7, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    if row_id in (2, 7, 3):
                        self._cycle_option(1, host)
                    self._focus_active(host)
                    return True
            return False
        if isinstance(event, (KeyEvent, TextEvent)):
            return self.capture_event(event, host)
        return False

    def bubble_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            if (
                self._is_custom_role
                and not self._custom_role.rect.empty
                and self._custom_role.rect.contains(event.x, event.y)
            ):
                self._active_row = 6
                self._focus_active(host)
                return True
            for row_id in (0, 1, 2, 7, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    self._focus_active(host)
                    return True
        return False
