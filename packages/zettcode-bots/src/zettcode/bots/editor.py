"""Interactive Bot creator / editor modal used by ``/bot new``, ``/bot edit``, and the left sidebar ``BOTS +`` action."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from zettcode.sdk.bots import BotRecord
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
from zettcode.tui.render import blend, display_width, truncate

from .panel import _paint_key_hints, _permission_color
from .roles import BUILTIN_BOT_ROLES, CUSTOM_ROLE_NAME

__all__ = ["BotEditorDraft", "BotEditorPage"]

_PERMISSIONS = ("full", "safe", "ask", "deny")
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


class BotEditorPage(Widget):
    """Multi-field modal for creating or editing a first-class Bot."""

    def __init__(
        self,
        *,
        default_workspace: Path,
        roles: Sequence[BotRole] = BUILTIN_BOT_ROLES,
        existing: BotRecord | None = None,
        on_submit: Callable[[BotEditorDraft], None],
        on_cancel: Callable[[], None],
    ) -> None:
        super().__init__()
        self._existing = existing
        base_roles = tuple(r for r in (roles or BUILTIN_BOT_ROLES) if r.name != CUSTOM_ROLE_NAME) or BUILTIN_BOT_ROLES
        self._roles: tuple[BotRole, ...] = (*base_roles, _CUSTOM_PRESET)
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
            self._perm_idx = (
                _PERMISSIONS.index(existing.worker_permission) if existing.worker_permission in _PERMISSIONS else 0
            )
        else:
            self._name.set_text("")
            self._workspace.set_text(str(default_workspace))
            self._custom_role.set_text("")
            self._concurrency.set_text(str(self._roles[0].default_max_concurrency))
            self._prompt.set_text("")
            self._role_idx = 0
            default_perm = self._roles[0].default_worker_permission
            self._perm_idx = _PERMISSIONS.index(default_perm) if default_perm in _PERMISSIONS else 0

        self._fields: tuple[TextArea, ...] = (
            self._name,
            self._workspace,
            self._custom_role,
            self._concurrency,
            self._prompt,
        )
        # 0=name, 1=workspace, 2=role preset, 6=custom role slug (when Custom selected),
        # 3=permission, 4=concurrency, 5=prompt
        self._active_row = 0
        self._row_rects: dict[int, Rect] = {}

    @property
    def _is_custom_role(self) -> bool:
        return self._roles[self._role_idx].name == CUSTOM_ROLE_NAME

    def _row_order(self) -> tuple[int, ...]:
        if self._is_custom_role:
            return (0, 1, 2, 6, 3, 4, 5)
        return (0, 1, 2, 3, 4, 5)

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
        w = min(constraints.max_width or 76, 76)
        h = min(constraints.max_height or 16, 16)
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
        inner_x = rect.x + 2
        inner_w = max(10, rect.width - 4)
        label_w = 14
        field_x = inner_x + label_w
        field_w = max(8, inner_w - label_w)
        # Reserve 1 header row + 1 footer row (+ 1 error row when space allows).
        compact = rect.height < 16
        gap = 0 if compact else 1
        y = rect.y + (1 if compact else 2)
        footer_reserve = 2 if rect.height >= 10 else 1
        content_bottom = max(y + 1, rect.bottom - footer_reserve)

        single_rows: tuple[tuple[int, TextArea | None], ...] = (
            (0, self._name),
            (1, self._workspace),
            (2, None),
            (3, None),
            (4, self._concurrency),
        )
        custom_placed = False
        for row_id, widget in single_rows:
            if y < content_bottom:
                self._row_rects[row_id] = Rect(inner_x, y, inner_w, 1)
                if row_id == 2 and self._is_custom_role and field_w >= 8:
                    prefix_w = 12 if field_w > 16 else max(4, field_w // 2)
                    custom_w = max(4, field_w - prefix_w)
                    self._custom_role.layout(Rect(field_x + prefix_w, y, custom_w, 1))
                    self._row_rects[6] = Rect(field_x + prefix_w, y, custom_w, 1)
                    custom_placed = True
                elif widget is not None:
                    widget.layout(Rect(field_x, y, field_w, 1))
            elif widget is not None:
                widget.layout(Rect(field_x, y, 0, 0))
            y += 1 + gap

        if not custom_placed:
            self._custom_role.layout(Rect(field_x, rect.y, 0, 0))

        prompt_h = max(0, min(3, content_bottom - y))
        if prompt_h > 0:
            self._row_rects[5] = Rect(inner_x, y, inner_w, prompt_h)
            self._prompt.layout(Rect(field_x, y, field_w, prompt_h))
        else:
            self._prompt.layout(Rect(field_x, y, 0, 0))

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
            3: "Permission",
            4: "Concurrency",
            5: "Prompt",
        }
        for row_id in (0, 1, 2, 3, 4, 5):
            row_rect = self._row_rects.get(row_id)
            if row_rect is None:
                continue
            active = row_id == self._active_row or (row_id == 2 and self._active_row == 6)
            if active:
                canvas.draw_text(
                    x,
                    row_rect.y,
                    "▌",
                    Style(foreground=theme.accent_bright, background=theme.surface, bold=True),
                    max_width=1,
                )
            label_style = Style(
                foreground=theme.accent_bright if active else theme.subtle,
                background=theme.surface,
                bold=active,
            )
            canvas.draw_text(row_rect.x, row_rect.y, f"{labels[row_id]}:", label_style, max_width=13)
            if row_id == 2:
                role = self._roles[self._role_idx]
                role_selector_active = self._active_row == 2
                val_bg = theme.selection if role_selector_active else theme.surface_alt
                val_w = max(1, row_rect.width - 14)
                if self._is_custom_role:
                    prefix_budget = 11 if val_w > 16 else max(4, val_w // 2 - 1)
                    val = "‹ Custom ›" if prefix_budget >= 10 else "‹C›"
                    canvas.draw_text(
                        row_rect.x + 14,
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
                    if role.description and used + 3 < val_w:
                        desc_budget = val_w - used - 2
                        val_spans.append(Span("  ", Style(background=theme.surface)))
                        val_spans.append(
                            Span(
                                truncate(role.description, desc_budget, ellipsis=ELLIPSIS),
                                Style(foreground=theme.muted, background=theme.surface),
                            )
                        )
                    canvas.draw_spans(row_rect.x + 14, row_rect.y, tuple(val_spans), max_width=val_w)
            elif row_id == 3:
                perm = _PERMISSIONS[self._perm_idx]
                perm_fg = _permission_color(theme, perm)
                val = f"‹ {perm} ›"
                val_bg = theme.selection if active else blend(theme.surface_alt, perm_fg, 0.14)
                val_style = Style(
                    foreground=perm_fg,
                    background=val_bg,
                    bold=True,
                )
                canvas.draw_text(
                    row_rect.x + 14,
                    row_rect.y,
                    truncate(val, max(1, row_rect.width - 14)),
                    val_style,
                    max_width=max(1, row_rect.width - 14),
                )

        for editor in self._fields:
            if not editor.rect.empty:
                canvas.fill(
                    editor.rect.x,
                    editor.rect.y,
                    editor.rect.width,
                    editor.rect.height,
                    Style(background=theme.surface_alt),
                )
                editor.render(canvas)

        footer_y = self.rect.bottom - 1
        if self._error and footer_y > y + 1:
            canvas.draw_text(
                x + 2,
                footer_y - 1,
                truncate(self._error, max(1, w - 4), ellipsis=ELLIPSIS),
                Style(foreground=theme.error, background=theme.surface, bold=True),
                max_width=max(1, w - 4),
            )
        _paint_key_hints(
            canvas,
            x,
            footer_y,
            w,
            theme,
            (
                ("Tab/↑↓", "field", None),
                ("‹›", "cycle", None),
                ("Enter", "save", "accent"),
                ("Shift+Enter", "newline", None),
                ("Esc", "cancel", None),
            ),
            background=theme.surface_alt,
            focused=True,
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
            worker_permission=_PERMISSIONS[self._perm_idx],
            max_concurrency=conc,
            custom_prompt=self._prompt.text.strip(),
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
                if role.default_worker_permission in _PERMISSIONS:
                    self._perm_idx = _PERMISSIONS.index(role.default_worker_permission)
                self._concurrency.set_text(str(role.default_max_concurrency))
            if not self.rect.empty:
                self.layout(self.rect)
            host.invalidate()
            return True
        if self._active_row == 3:
            self._perm_idx = (self._perm_idx + delta) % len(_PERMISSIONS)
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
            for row_id in (0, 1, 2, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    if row_id in (2, 3):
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
            if self._active_row in (2, 3):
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
            for row_id in (0, 1, 2, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    if row_id in (2, 3):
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
            for row_id in (0, 1, 2, 3, 4, 5):
                row_rect = self._row_rects.get(row_id)
                if row_rect is not None and row_rect.contains(event.x, event.y):
                    self._active_row = row_id
                    self._focus_active(host)
                    return True
        return False
