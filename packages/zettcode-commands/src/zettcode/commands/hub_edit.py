"""Interactive daemon editor modal opened by ``e`` in ``/hub``.

Lets a reader adjust a daemon's label, title, model, reasoning effort, shell permission, and role prompt in one
grouped view, showing live vs next-turn vs restart impact before saving and keeping edits intact if an update fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import Literal

from zettcode.app.ui.widgets.chrome import (
    EMPTY_VALUE,
    KeyHint,
    accent_ink,
    draw_key_footer,
    draw_rule,
    state_colour,
    state_glyph,
)
from zettcode.app.ui.widgets.effort_page import heat_colour
from zettcode.app.ui.widgets.form_page import LineArea
from zettcode.daemon import HARNESS_AGY, PERMISSIONS
from zettcode.engine.storage import MAX_TITLE
from zettcode.presenters.labels import compact_path
from zettcode.presenters.text import terminal_safe
from zettcode.tui import (
    ARROW_DOWN,
    ARROW_UP,
    PROMPT,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Rect,
    Style,
    TextEvent,
    Theme,
    Widget,
    event_key,
)
from zettcode.tui.core.geometry import Point
from zettcode.tui.render import blend, display_width, truncate, wrap_words
from zettcode.tui.widgets.textarea import TextArea, layout_input
from zettcode.wire import HARNESS_ZETTCODE

__all__ = ["DaemonEditPage", "DaemonEditTarget", "DaemonPatch", "ModelChoice"]

#: Maximum content column width on ultra-wide terminals so labels and controls stay visually connected.
_MAX_CONTENT_WIDTH = 160
_MIN_MARGIN = 2
_LABEL_WIDTH = 13
_ROLE_ROWS = 3
_MAX_ROLE_ROWS = 8

#: Choice markers shared with settings pages.
_ON, _OFF = "\u25c9", "\u25cb"
_BAR = "\u2503"  # ┃ focus bar beside text editors
_RESTART_GLYPH = "\u21bb"  # ↻
_DOT = " \u00b7 "

_FieldKey = Literal["name", "title", "model", "effort", "permission", "system_prompt", "actions"]


@dataclass(frozen=True, slots=True)
class ModelChoice:
    """One configured model selectable for a running native daemon."""

    name: str
    model_id: str = ""
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    context_window: int | None = None


@dataclass(frozen=True, slots=True)
class DaemonEditTarget:
    """Snapshot of the daemon record being edited."""

    session_id: str
    label: str
    status: str
    harness: str = HARNESS_ZETTCODE
    harness_title: str = "ZettCode"
    workspace: str = ""
    name: str = ""
    title: str = ""
    model: str = ""
    effort: str = ""
    permission: str = ""
    system_prompt: str = ""
    requested_model: str = ""
    requested_effort: str = ""
    requested_error: str = ""

    @property
    def is_native(self) -> bool:
        return self.harness == HARNESS_ZETTCODE

    @property
    def is_live(self) -> bool:
        return self.status not in ("dead", "unknown", "offline")

    @property
    def is_working(self) -> bool:
        return self.status == "working"

    @property
    def is_agy(self) -> bool:
        return self.harness == HARNESS_AGY


@dataclass(frozen=True, slots=True)
class DaemonPatch:
    """Only the daemon fields the reader actually changed.

    ``None`` means unchanged; ``""`` for ``name`` or ``system_prompt`` clears the recorded value.
    """

    name: str | None = None
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    permission: str | None = None
    system_prompt: str | None = None

    @property
    def empty(self) -> bool:
        return (
            self.name is None
            and self.title is None
            and self.model is None
            and self.effort is None
            and self.permission is None
            and self.system_prompt is None
        )

    @property
    def restarts_when_live(self) -> bool:
        return self.permission is not None or self.system_prompt is not None

    def changed_fields(self) -> tuple[str, ...]:
        names: list[str] = []
        if self.name is not None:
            names.append("name")
        if self.title is not None:
            names.append("title")
        if self.model is not None:
            names.append("model")
        if self.effort is not None:
            names.append("effort")
        if self.permission is not None:
            names.append("permission")
        if self.system_prompt is not None:
            names.append("role")
        return tuple(names)


def _format_window(tokens: int | None) -> str:
    if tokens is None or tokens <= 0:
        return ""
    if tokens >= 1_000_000:
        val = tokens / 1_000_000
        return f"{val:.1f}M" if val % 1 else f"{int(val)}M"
    if tokens >= 1_000:
        return f"{round(tokens / 1_000)}k"
    return str(tokens)


def _permission_colour(theme: Theme, level: str) -> str:
    if level == "deny":
        return theme.subtle
    if level == "ask":
        return theme.warning
    if level == "safe":
        return theme.accent
    if level == "full":
        return blend(theme.warning, theme.error, 0.55)
    return theme.muted


def _find_model_index(models: Sequence[ModelChoice], wanted: str) -> int | None:
    if not wanted:
        return None
    for idx, entry in enumerate(models):
        if entry.name == wanted:
            return idx
    for idx, entry in enumerate(models):
        if entry.model_id and entry.model_id == wanted:
            return idx
    lowered = wanted.casefold()
    for idx, entry in enumerate(models):
        if entry.name.casefold() == lowered or (entry.model_id and entry.model_id.casefold() == lowered):
            return idx
    return None


@dataclass(slots=True)
class _RowHit:
    """One painted row's clickable geometry."""

    key: _FieldKey
    y: int
    height: int


@dataclass(slots=True)
class _OptionHit:
    """One clickable option pill inside a choice or action row."""

    key: _FieldKey
    value: str
    x: int
    y: int
    width: int


class DaemonEditPage(Widget):
    """Full-screen modal editor for a single daemon record from ``/hub``."""

    @property
    def focusable(self) -> bool:
        return True

    def __init__(
        self,
        target: DaemonEditTarget,
        *,
        models: Sequence[ModelChoice] = (),
        on_save: Callable[[DaemonPatch], Awaitable[str | None]],
        on_close: Callable[[], None],
    ) -> None:
        super().__init__()
        self.target = target
        self.models = tuple(models)
        self._on_save = on_save
        self._on_close = on_close

        # Initial effective values shown to the reader.
        self._initial_name = target.name
        self._initial_title = target.title
        self._initial_model = target.requested_model or target.model
        self._initial_effort = target.requested_effort or target.effort
        self._initial_permission = target.permission if target.permission in PERMISSIONS else (target.permission or "")
        self._initial_role = target.system_prompt

        # Focus & UI state (initialized before editors because set_text triggers on_change).
        self._fields: tuple[_FieldKey, ...] = self._build_fields()
        self._focus_index: int = 0
        self._action_index: int = 0  # 0 = Save, 1 = Cancel
        self._scroll_top: int = 0
        self._error: str = ""
        self._saving: bool = False
        self._save_task: asyncio.Task[None] | None = None
        self._closed: bool = False

        # Inline searchable model picker overlay state.
        self._model_picker_open: bool = False
        self._model_picker_query: str = ""
        self._model_picker_index: int = 0

        # Click hitboxes rebuilt during render.
        self._row_hits: list[_RowHit] = []
        self._option_hits: list[_OptionHit] = []
        self._picker_hits: list[tuple[int, int]] = []  # (y, filtered_index)

        # Interactive text editors (mounted as children so TextArea gets cursor & IME/paste).
        # ``surface=False`` keeps every row usable (including all 3 rows of ``role_editor``) and preserves
        # the ``theme.surface`` band painted underneath in ``_render_field_row``.
        self.name_editor = LineArea(
            prompt="",
            placeholder="optional label (leave blank to clear)",
            max_height=1,
            on_change=self._edited,
            surface=False,
        )
        self.name_editor.set_text(self._initial_name)
        self.name_editor.parent = self

        self.title_editor = LineArea(
            prompt="",
            placeholder="session title",
            max_height=1,
            on_change=self._edited,
            surface=False,
        )
        self.title_editor.set_text(self._initial_title)
        self.title_editor.parent = self

        self.role_editor = TextArea(
            prompt="",
            placeholder="optional role instructions (Enter for newline; Ctrl+S saves; blank clears)",
            max_height=_ROLE_ROWS,
            on_change=self._edited,
            surface=False,
        )
        self.role_editor.set_text(self._initial_role)
        self.role_editor.parent = self

        # Choice state for model, effort, permission.
        self._model_index: int | None = _find_model_index(self.models, self._initial_model)
        self._selected_model: str = (
            self.models[self._model_index].name if self._model_index is not None else self._initial_model
        )
        # Canonicalize initial model to the resolved choice name so an entry matched by model_id starts clean.
        self._initial_model = self._selected_model
        self._selected_effort: str = self._initial_effort
        self._selected_permission: str = self._initial_permission

    def _build_fields(self) -> tuple[_FieldKey, ...]:
        fields: list[_FieldKey] = ["name", "title", "model", "effort"]
        if not self.target.is_agy:
            fields.append("permission")
        fields.append("system_prompt")
        fields.append("actions")
        return tuple(fields)

    @property
    def children(self) -> tuple[Widget, ...]:
        return (self.name_editor, self.title_editor, self.role_editor)

    # -- editability & model/effort coupling ------------------------------------------------------------
    def can_edit(self, key: _FieldKey) -> bool:
        if key == "name" or key == "actions":
            return True
        if key == "title":
            return self.target.is_native or not self.target.is_live
        if key == "model":
            return self.target.is_native and self.target.is_live and bool(self.models)
        if key == "effort":
            return self.target.is_native and self.target.is_live and bool(self.available_efforts())
        if key == "permission":
            return self.target.is_native and not self.target.is_working
        if key == "system_prompt":
            if self.target.is_native:
                return not self.target.is_working
            if self.target.is_agy:
                return False
            return not self.target.is_live
        return False

    def lock_reason(self, key: _FieldKey) -> str:
        if key == "title" and not self.target.is_native and self.target.is_live:
            return "stop first"
        if key == "model":
            if not self.target.is_native:
                return f"{self.target.harness_title} fixed"
            if not self.target.is_live:
                return "start first"
            if not self.models:
                return "no models"
        if key == "effort":
            if not self.target.is_native:
                return f"{self.target.harness_title} fixed"
            if not self.target.is_live:
                return "start first"
            if not self.available_efforts():
                return "not configurable"
        if key == "permission":
            if not self.target.is_native:
                return f"{self.target.harness_title} fixed"
            if self.target.is_working:
                return "busy \u00b7 wait for turn"
        if key == "system_prompt":
            if self.target.is_agy:
                return "AGY fixed"
            if not self.target.is_native and self.target.is_live:
                return "stop first"
            if self.target.is_native and self.target.is_working:
                return "busy \u00b7 wait for turn"
        return ""

    def current_model_choice(self) -> ModelChoice | None:
        if self._model_index is not None and 0 <= self._model_index < len(self.models):
            return self.models[self._model_index]
        return None

    def available_efforts(self) -> tuple[str, ...]:
        choice = self.current_model_choice()
        if choice is not None:
            return choice.efforts
        return ()

    def _select_model(self, index: int) -> None:
        if not self.models:
            return
        self._model_index = index % len(self.models)
        chosen = self.models[self._model_index]
        self._selected_model = chosen.name
        # Keep effort compatible with the newly chosen model so save never fails on an invalid pair.
        if chosen.efforts:
            if self._selected_effort not in chosen.efforts:
                if chosen.default_effort and chosen.default_effort in chosen.efforts:
                    self._selected_effort = chosen.default_effort
                else:
                    self._selected_effort = chosen.efforts[0]
        else:
            self._selected_effort = ""
        self._edited()

    # -- patch & dirty computation ----------------------------------------------------------------------
    def build_patch(self) -> DaemonPatch:
        name: str | None = None
        if self.can_edit("name"):
            cleaned_name = self.name_editor.text.strip()
            if cleaned_name != self._initial_name.strip():
                name = cleaned_name

        title: str | None = None
        if self.can_edit("title"):
            cleaned_title = self.title_editor.text.strip()
            if cleaned_title != self._initial_title.strip():
                title = cleaned_title

        model: str | None = None
        if self.can_edit("model"):
            if self._selected_model and self._selected_model != self._initial_model:
                model = self._selected_model

        effort: str | None = None
        if self.can_edit("effort"):
            if self._selected_effort and self._selected_effort != self._initial_effort:
                effort = self._selected_effort
            elif model is not None and self._selected_effort and self.target.requested_effort:
                # If an earlier request pinned a different effort, pass the valid effort explicitly.
                if self._selected_effort != self.target.requested_effort:
                    effort = self._selected_effort

        permission: str | None = None
        if self.can_edit("permission"):
            if self._selected_permission in PERMISSIONS and self._selected_permission != self._initial_permission:
                permission = self._selected_permission

        system_prompt: str | None = None
        if self.can_edit("system_prompt"):
            cleaned_role = self.role_editor.text.strip()
            if cleaned_role != self._initial_role.strip():
                system_prompt = cleaned_role

        return DaemonPatch(
            name=name,
            title=title,
            model=model,
            effort=effort,
            permission=permission,
            system_prompt=system_prompt,
        )

    @property
    def dirty(self) -> bool:
        return not self.build_patch().empty

    def _field_dirty(self, key: _FieldKey, patch: DaemonPatch) -> bool:
        if key == "name":
            return patch.name is not None
        if key == "title":
            return patch.title is not None
        if key == "model":
            return patch.model is not None
        if key == "effort":
            return patch.effort is not None
        if key == "permission":
            return patch.permission is not None
        if key == "system_prompt":
            return patch.system_prompt is not None
        return False

    # -- lifecycle & focus ------------------------------------------------------------------------------
    def on_mount(self) -> None:
        self._focus_current()

    def on_unmount(self) -> None:
        self._closed = True

    def _edited(self) -> None:
        if self._error:
            self._error = ""
        self.invalidate()

    @property
    def focused_field(self) -> _FieldKey:
        return self._fields[self._focus_index]

    def _editor_for(self, key: _FieldKey) -> TextArea | None:
        if key == "name":
            return self.name_editor
        if key == "title":
            return self.title_editor
        if key == "system_prompt":
            return self.role_editor
        return None

    def _focus_current(self) -> None:
        app = self.app
        if app is None:
            return
        if self._model_picker_open or self._saving:
            app.focus(self)
            return
        key = self.focused_field
        editor = self._editor_for(key)
        if editor is not None and self.can_edit(key):
            app.focus(editor)
        else:
            app.focus(self)

    def _move_focus(self, delta: int) -> None:
        self._focus_index = (self._focus_index + delta) % len(self._fields)
        if self.focused_field == "actions":
            self._action_index = 0
        self._ensure_visible()
        self._focus_current()
        self.invalidate()

    def _focus_field(self, key: _FieldKey) -> None:
        if key in self._fields:
            self._focus_index = self._fields.index(key)
            self._ensure_visible()
            self._focus_current()
            self.invalidate()

    # -- geometry & scrolling ---------------------------------------------------------------------------
    def _content_frame(self) -> tuple[int, int]:
        """Return ``(left_x, content_width)`` centered on wide terminals with comfortable margins."""
        avail = max(0, self.rect.width - 2 * _MIN_MARGIN)
        width = min(avail, _MAX_CONTENT_WIDTH)
        left = self.rect.x + max(_MIN_MARGIN, (self.rect.width - width) // 2)
        return left, width

    def _banner_text(self) -> tuple[str, bool]:
        """Return ``(message, is_error)`` for the optional banner under the top rule."""
        if self._error:
            return self._error, True
        if self.target.requested_error and self.build_patch().model is None and self.build_patch().effort is None:
            return f"Last model request failed: {self.target.requested_error}", False
        return "", False

    def _body_bounds(self) -> tuple[int, int]:
        """Return ``(body_top_y, body_height)`` inside ``self.rect``."""
        banner, _ = self._banner_text()
        top = self.rect.y + (4 if banner else 3)
        footer_rows = 3  # impact hint + rule + key footer
        height = max(0, self.rect.bottom - footer_rows - top)
        return top, height

    def _label_width(self, width: int) -> int:
        return 11 if width < 56 else _LABEL_WIDTH

    def _badge_reserve_for(self, key: _FieldKey, width: int, patch: DaemonPatch) -> int:
        cap = 22 if width >= 72 else (16 if width >= 62 else (10 if width >= 46 else 0))
        if not cap:
            return 0
        if key in ("name", "title", "system_prompt"):
            # Align the right edges of text inputs, reserving what each badge needs once its field becomes dirty too
            # so the editors do not jump in width when the first edit appears.
            badges: list[str] = []
            for text_key in ("name", "title", "system_prompt"):
                editable = self.can_edit(text_key)
                changed = self._field_dirty(text_key, patch)
                badges.append(self._badge_for(text_key, editable, changed)[0])
                if editable:
                    badges.append(self._badge_for(text_key, True, not changed)[0])
            needed = max((display_width(text) for text in badges), default=0)
            return min(cap, needed)
        editable = self.can_edit(key)
        changed = self._field_dirty(key, patch)
        badge = self._badge_for(key, editable, changed)[0]
        if editable and key in ("effort", "permission"):
            # Wrapped pill rows must keep their height when the dirty badge appears.
            badge = max((badge, self._badge_for(key, True, not changed)[0]), key=display_width)
        return min(cap, display_width(badge)) if badge else 0

    def _field_val_bounds(self, key: _FieldKey, left: int, width: int, patch: DaemonPatch) -> tuple[int, int, int]:
        label_w = self._label_width(width)
        badge_reserve = self._badge_reserve_for(key, width, patch)
        val_x = left + 2 + label_w
        val_w = max(0, left + width - badge_reserve - val_x - (1 if badge_reserve else 0))
        return val_x, val_w, badge_reserve

    @staticmethod
    def _wrap_pill_rows(pill_widths: Sequence[int], avail: int, gap: int) -> list[list[int]]:
        """Group option indices into wrapped lines that fit inside ``avail`` columns."""
        if not pill_widths or avail <= 0:
            return []
        rows: list[list[int]] = []
        current: list[int] = []
        used = 0
        for idx, pw in enumerate(pill_widths):
            step = pw if not current else gap + pw
            if current and used + step > avail:
                rows.append(current)
                current = [idx]
                used = pw
            else:
                current.append(idx)
                used += step
        if current:
            rows.append(current)
        return rows

    def _effort_row_count(self, width: int, patch: DaemonPatch) -> int:
        if not self.can_edit("effort"):
            return 1
        efforts = self.available_efforts()
        if not efforts:
            return 1
        left, cw = self._content_frame()
        _, val_w, _ = self._field_val_bounds("effort", left, width or cw, patch)
        # Account for the selected pill's extra 2 padding columns when focused.
        pill_widths = [display_width(f" {_ON} {level} ") for level in efforts]
        return max(1, len(self._wrap_pill_rows(pill_widths, val_w, gap=2)))

    def _permission_row_count(self, width: int, patch: DaemonPatch) -> int:
        if "permission" not in self._fields or not self.can_edit("permission"):
            return 1
        left, cw = self._content_frame()
        _, val_w, _ = self._field_val_bounds("permission", left, width or cw, patch)
        pill_widths = [display_width(f" {_ON} {level} ") for level in PERMISSIONS]
        return max(1, len(self._wrap_pill_rows(pill_widths, val_w, gap=1)))

    def _role_height(self, *, fixed_rows: int = 11) -> int:
        _, body_h = self._body_bounds()
        if body_h <= 0:
            return _ROLE_ROWS
        if body_h >= fixed_rows + _ROLE_ROWS:
            return min(_MAX_ROLE_ROWS, body_h - fixed_rows)
        return min(_ROLE_ROWS, max(1, body_h))

    def _row_plan(self) -> list[tuple[str, _FieldKey | None, int]]:
        """Return ordered body items as ``(kind, field_key, height)``."""
        _, width = self._content_frame()
        patch = self.build_patch()
        effort_h = self._effort_row_count(width, patch)
        perm_h = self._permission_row_count(width, patch) if "permission" in self._fields else 0
        items: list[tuple[str, _FieldKey | None, int]] = [
            ("heading", None, 1),  # IDENTITY
            ("field", "name", 1),
            ("field", "title", 1),
            ("gap", None, 1),
            ("heading", None, 1),  # RUNTIME
            ("field", "model", 1),
            ("field", "effort", effort_h),
        ]
        if "permission" in self._fields:
            items.append(("field", "permission", perm_h))
        fixed_rows = sum(h for _, _, h in items) + 4  # gap + heading + gap + actions
        items.extend(
            [
                ("gap", None, 1),
                ("heading", None, 1),  # ROLE
                ("field", "system_prompt", self._role_height(fixed_rows=fixed_rows)),
                ("gap", None, 1),
                ("field", "actions", 1),
            ]
        )
        return items

    def _total_body_rows(self) -> int:
        return sum(h for _, _, h in self._row_plan())

    def _field_vertical_span(self, target_key: _FieldKey) -> tuple[int, int]:
        y = 0
        for _, key, height in self._row_plan():
            if key == target_key:
                return y, height
            y += height
        return 0, 1

    def _ensure_visible(self) -> None:
        _, body_h = self._body_bounds()
        if body_h <= 0:
            return
        max_scroll = max(0, self._total_body_rows() - body_h)
        start, height = self._field_vertical_span(self.focused_field)
        if start < self._scroll_top:
            self._scroll_top = start
        elif start + height > self._scroll_top + body_h:
            self._scroll_top = start + height - body_h
        self._scroll_top = max(0, min(self._scroll_top, max_scroll))

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self._ensure_visible()
        self._layout_editors()

    def _layout_editors(self) -> None:
        left, width = self._content_frame()
        body_top, body_h = self._body_bounds()
        body_bottom = body_top + body_h
        patch = self.build_patch()

        y = body_top - self._scroll_top
        for _, key, height in self._row_plan():
            editor = self._editor_for(key) if key is not None else None
            if editor is not None and key is not None:
                val_x, val_w, _ = self._field_val_bounds(key, left, width, patch)
                edit_x = val_x + 2  # room for left focus bar + space
                edit_w = max(0, val_w - 2)
                if key == "system_prompt":
                    self.role_editor.max_height = max(1, height)
                visible = (
                    not self._model_picker_open
                    and self.can_edit(key)
                    and body_h > 0
                    and y >= body_top
                    and y + height <= body_bottom
                    and edit_w > 0
                )
                if visible:
                    editor.layout(Rect(edit_x, y, edit_w, height))
                else:
                    editor.layout(Rect(0, 0, 0, 0))
            y += height

    # -- model picker helpers ---------------------------------------------------------------------------
    def _filtered_models(self) -> list[tuple[int, ModelChoice]]:
        q = self._model_picker_query.strip().casefold()
        if not q:
            return list(enumerate(self.models))
        return [
            (idx, m)
            for idx, m in enumerate(self.models)
            if q in m.name.casefold() or (m.model_id and q in m.model_id.casefold())
        ]

    def _open_model_picker(self) -> None:
        if not self.can_edit("model"):
            return
        self._model_picker_open = True
        self._model_picker_query = ""
        self._model_picker_index = self._model_index or 0
        self._layout_editors()
        self._focus_current()
        self.invalidate()

    def _close_model_picker(self) -> None:
        self._model_picker_open = False
        self._model_picker_query = ""
        self._layout_editors()
        self._focus_current()
        self.invalidate()

    # -- async save flow --------------------------------------------------------------------------------
    def _submit(self) -> None:
        if self._saving:
            return
        patch = self.build_patch()
        if patch.empty:
            self._close()
            return
        if patch.title is not None:
            if not patch.title:
                self._error = "Title needs at least one character."
                self._focus_field("title")
                self.invalidate()
                return
            if len(patch.title) > MAX_TITLE:
                self._error = f"Title must be at most {MAX_TITLE} characters."
                self._focus_field("title")
                self.invalidate()
                return
        self._error = ""
        self._saving = True
        self._focus_current()
        self.invalidate()

        async def _run() -> None:
            try:
                await self._on_save(patch)
            except asyncio.CancelledError:
                return
            except Exception as error:  # noqa: BLE001 - show exact backend error without losing edits
                if not self._closed:
                    self._saving = False
                    self._error = str(error)
                    self._layout_editors()
                    self._focus_current()
                    self.invalidate()
                return
            if not self._closed:
                self._saving = False
                self._close()

        self._save_task = asyncio.ensure_future(_run())

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._on_close()

    # -- event handling ---------------------------------------------------------------------------------
    def capture_event(self, event: AnyEvent, host: Host | None = None) -> bool:
        key = event_key(event)

        if self._saving:
            # While an update (or daemon restart) is in flight, ignore edits; Esc dismisses the modal while
            # letting the worker-thread update finish and refresh Hub cleanly in the background.
            if key in ("escape", "ctrl_c"):
                self._close()
            return True

        if self._model_picker_open:
            return self._handle_model_picker_event(event, key)

        if isinstance(event, MouseEvent):
            return self._handle_mouse(event)

        if key == "escape":
            self._close()
            return True
        if key == "ctrl_s":
            self._submit()
            return True
        if key == "tab":
            self._move_focus(1)
            return True
        if key == "backtab":
            self._move_focus(-1)
            return True

        focused = self.focused_field

        # TextArea / LineArea navigation boundaries: Up/Down moves fields unless inside wrapped/multiline role body.
        if focused == "system_prompt" and self.can_edit("system_prompt"):
            role_w = max(1, self.role_editor.rect.width or 40)
            wrapped, (role_row, _) = layout_input(
                self.role_editor.text, self.role_editor.position, role_w, self.role_editor.prompt_width
            )
            if key == "up" and role_row == 0:
                self._move_focus(-1)
                return True
            if key == "down" and role_row >= len(wrapped) - 1:
                self._move_focus(1)
                return True
            # Inside Role editor, plain Enter inserts a newline; Ctrl+S saves from anywhere.
            if key == "enter":
                self.role_editor.paste("\n")
                return True
            return False

        if focused in ("name", "title") and self.can_edit(focused):
            if key == "up":
                self._move_focus(-1)
                return True
            if key == "down":
                self._move_focus(1)
                return True
            if key == "enter":
                self._move_focus(1)
                return True
            return False

        # Non-editor or locked fields.
        if key == "up":
            self._move_focus(-1)
            return True
        if key == "down":
            self._move_focus(1)
            return True

        if focused == "model" and self.can_edit("model"):
            if key in ("left", "h"):
                cur = self._model_index if self._model_index is not None else 0
                self._select_model(cur - 1)
                return True
            if key in ("right", "l"):
                cur = self._model_index if self._model_index is not None else -1
                self._select_model(cur + 1)
                return True
            if key in ("enter", "space", " "):
                self._open_model_picker()
                return True
            return False

        if focused == "effort" and self.can_edit("effort"):
            efforts = self.available_efforts()
            if efforts and key in ("left", "right", "space", " ", "h", "l"):
                idx = efforts.index(self._selected_effort) if self._selected_effort in efforts else 0
                step = -1 if key in ("left", "h") else 1
                self._selected_effort = efforts[(idx + step) % len(efforts)]
                self._edited()
                return True
            if key == "enter":
                self._move_focus(1)
                return True
            return False

        if focused == "permission" and self.can_edit("permission"):
            if key in ("left", "right", "space", " ", "h", "l"):
                idx = PERMISSIONS.index(self._selected_permission) if self._selected_permission in PERMISSIONS else 0
                step = -1 if key in ("left", "h") else 1
                self._selected_permission = PERMISSIONS[(idx + step) % len(PERMISSIONS)]
                self._edited()
                return True
            if key == "enter":
                self._move_focus(1)
                return True
            return False

        if focused == "actions":
            if key in ("left", "right", "h", "l"):
                self._action_index = 1 - self._action_index
                self.invalidate()
                return True
            if key in ("enter", "space", " "):
                if self._action_index == 0:
                    self._submit()
                else:
                    self._close()
                return True
            return False

        if key == "enter":
            self._move_focus(1)
            return True
        return False

    def _handle_model_picker_event(self, event: AnyEvent, key: str | None) -> bool:
        filtered = self._filtered_models()
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.DOWN and event.button == 0:
                for y, f_idx in self._picker_hits:
                    if event.y == y and 0 <= f_idx < len(filtered):
                        self._select_model(filtered[f_idx][0])
                        self._close_model_picker()
                        return True
                return True
            if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN) and filtered:
                step = -1 if event.action is MouseAction.SCROLL_UP else 1
                self._model_picker_index = max(0, min(len(filtered) - 1, self._model_picker_index + step))
                self.invalidate()
                return True
            return True
        if key == "escape":
            self._close_model_picker()
            return True
        if key in ("up", "ctrl_p") and filtered:
            self._model_picker_index = (self._model_picker_index - 1) % len(filtered)
            self.invalidate()
            return True
        if key in ("down", "ctrl_n") and filtered:
            self._model_picker_index = (self._model_picker_index + 1) % len(filtered)
            self.invalidate()
            return True
        if key == "enter":
            if filtered:
                idx = max(0, min(self._model_picker_index, len(filtered) - 1))
                self._select_model(filtered[idx][0])
            self._close_model_picker()
            return True
        if key == "backspace":
            if self._model_picker_query:
                self._model_picker_query = self._model_picker_query[:-1]
                self._model_picker_index = 0
                self.invalidate()
            return True
        if key == "ctrl_u":
            self._model_picker_query = ""
            self._model_picker_index = 0
            self.invalidate()
            return True
        if isinstance(event, TextEvent) and event.text and event.text.isprintable():
            self._model_picker_query += event.text
            self._model_picker_index = 0
            self.invalidate()
            return True
        if isinstance(event, PasteEvent) and event.text:
            cleaned = event.text.replace("\r", "").replace("\n", "")
            self._model_picker_query += cleaned
            self._model_picker_index = 0
            self.invalidate()
            return True
        if isinstance(event, KeyEvent) and len(event.key) == 1 and event.key.isprintable():
            self._model_picker_query += event.key
            self._model_picker_index = 0
            self.invalidate()
            return True
        return True

    def _handle_mouse(self, event: MouseEvent) -> bool:
        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            _, body_h = self._body_bounds()
            max_scroll = max(0, self._total_body_rows() - body_h)
            step = -1 if event.action is MouseAction.SCROLL_UP else 1
            self._scroll_top = max(0, min(max_scroll, self._scroll_top + step))
            self._layout_editors()
            self.invalidate()
            return True
        if event.action is not MouseAction.DOWN or event.button != 0:
            return False
        # Check clickable option pills first.
        for hit in self._option_hits:
            if hit.y == event.y and hit.x <= event.x < hit.x + hit.width:
                self._focus_field(hit.key)
                if hit.key == "model" and self.can_edit("model"):
                    if hit.value == "__prev__":
                        self._select_model((self._model_index or 0) - 1)
                    elif hit.value == "__next__":
                        self._select_model((self._model_index if self._model_index is not None else -1) + 1)
                    elif hit.value == "__pick__":
                        self._open_model_picker()
                elif hit.key == "effort" and self.can_edit("effort"):
                    self._selected_effort = hit.value
                    self._edited()
                elif hit.key == "permission" and self.can_edit("permission"):
                    self._selected_permission = hit.value
                    self._edited()
                elif hit.key == "actions":
                    if hit.value == "save":
                        self._action_index = 0
                        self._submit()
                    else:
                        self._action_index = 1
                        self._close()
                return True
        # Otherwise click any row to focus it (letting editor handle caret positioning).
        for row in self._row_hits:
            if row.y <= event.y < row.y + row.height:
                self._focus_field(row.key)
                editor = self._editor_for(row.key)
                if editor is not None and self.can_edit(row.key) and editor.rect.contains(event.x, event.y):
                    return False  # pass through to TextArea so click places caret
                return True
        return False

    # -- hint & impact copy -----------------------------------------------------------------------------
    def _impact_line(self, patch: DaemonPatch) -> tuple[str, bool]:
        """Return ``(summary_text, warns_restart)`` for the line above the footer rule."""
        if self._saving:
            if patch.restarts_when_live and self.target.is_live:
                return "Stopping idle daemon and restarting with updated settings\u2026", True
            return "Saving daemon settings\u2026", False
        if self._model_picker_open:
            return "Filter configured models by name or model ID \u00b7 Enter selects, Esc returns.", False
        if not patch.empty:
            parts: list[str] = []
            warns = False
            if patch.restarts_when_live and self.target.is_live:
                warns = True
                what = " & ".join(
                    label
                    for flag, label in (
                        (patch.permission is not None, "permission"),
                        (patch.system_prompt is not None, "role"),
                    )
                    if flag
                )
                parts.append(f"{_RESTART_GLYPH} {what.capitalize()} change restarts the idle daemon on this session")
            elif patch.restarts_when_live:
                parts.append("Saved for next start")
            if patch.model is not None or patch.effort is not None:
                parts.append("Model/effort applies before next turn")
            if patch.name is not None or patch.title is not None:
                parts.append("Identity updates live" if self.target.is_live else "Identity saved to record")
            return " \u00b7 ".join(parts), warns

        # Contextual help for the currently focused field when no edits are pending yet.
        key = self.focused_field
        hints: dict[_FieldKey, str] = {
            "name": "Short label shown in Hub, roster and messages; leave blank to clear.",
            "title": (
                "Session title \u00b7 updates live on native daemons without interrupting a turn."
                if self.target.is_native
                else "Local display title \u00b7 editable while the external daemon is stopped."
            ),
            "model": (
                "Choose a configured model (\u2190/\u2192 cycle, Enter/Space search) \u00b7 applies on next beat or turn."
                if self.can_edit("model")
                else "Only a running ZettCode daemon can switch models."
            ),
            "effort": (
                "Reasoning level for the selected model \u00b7 applies on next beat or turn."
                if self.can_edit("effort")
                else "Reasoning effort follows the active native model."
            ),
            "permission": (
                "Shell permission level \u00b7 changing it on an idle daemon restarts it on the same session."
                if self.can_edit("permission")
                else "Wait for the current turn to end (or stop the daemon) to change shell permission."
            ),
            "system_prompt": (
                "Role prompt appended to the daemon's instructions \u00b7 restarts an idle native daemon on save."
                if self.can_edit("system_prompt")
                else "Role prompt cannot be edited in the daemon's current state."
            ),
            "actions": "Save writes only changed fields; Esc closes without saving.",
        }
        return hints[key], False

    def _footer_candidates(self) -> list[list[KeyHint]]:
        if self._saving:
            return [[("Esc", "cancel")]]
        if self._model_picker_open:
            return [
                [("type", "filter"), ("\u2191\u2193", "select"), ("Enter", "choose"), ("Esc", "back")],
                [("\u2191\u2193", "select"), ("Enter", "choose"), ("Esc", "back")],
            ]
        focused = self.focused_field
        if focused == "model" and self.can_edit("model"):
            return [
                [
                    ("\u2191\u2193/Tab", "field"),
                    ("\u2190\u2192", "cycle"),
                    ("Enter", "search models"),
                    ("Ctrl+S", "save"),
                    ("Esc", "cancel"),
                ],
                [("Tab", "field"), ("\u2190\u2192", "cycle"), ("Ctrl+S", "save"), ("Esc", "cancel")],
            ]
        if focused in ("effort", "permission") and self.can_edit(focused):
            return [
                [
                    ("\u2191\u2193/Tab", "field"),
                    ("\u2190\u2192/Space", "choose"),
                    ("Ctrl+S", "save"),
                    ("Esc", "cancel"),
                ],
                [("Tab", "field"), ("\u2190\u2192", "choose"), ("Ctrl+S", "save"), ("Esc", "cancel")],
            ]
        if focused == "system_prompt" and self.can_edit("system_prompt"):
            return [
                [("Tab", "next field"), ("Enter", "newline"), ("Ctrl+S", "save"), ("Esc", "cancel")],
                [("Tab", "field"), ("Ctrl+S", "save"), ("Esc", "cancel")],
            ]
        return [
            [("\u2191\u2193/Tab", "field"), ("Ctrl+S", "save"), ("Esc", "cancel")],
            [("Tab", "field"), ("Ctrl+S", "save"), ("Esc", "cancel")],
        ]

    # -- rendering --------------------------------------------------------------------------------------
    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        self._row_hits.clear()
        self._option_hits.clear()
        self._picker_hits.clear()

        theme = self.theme
        bg = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=bg))

        left, width = self._content_frame()
        if width < 10:
            return
        patch = self.build_patch()

        # 1. Header strip.
        self._render_header(canvas, theme, left, width, patch)

        # 2. Top rule.
        draw_rule(canvas, theme, left, self.rect.y + 2, width, background=bg)

        # 3. Optional error / request-failure banner.
        banner, is_err = self._banner_text()
        if banner:
            col = theme.error if is_err else theme.warning
            canvas.draw_text(
                left,
                self.rect.y + 3,
                truncate(f"! {terminal_safe(banner)}", width),
                Style(foreground=col, background=bg, bold=is_err),
                max_width=width,
            )

        # 4. Body (either inline model picker or grouped form).
        body_top, body_h = self._body_bounds()
        if self._model_picker_open:
            self._render_model_picker(canvas, theme, left, body_top, width, body_h)
        else:
            self._layout_editors()
            self._render_form_body(canvas, theme, left, body_top, width, body_h, patch)

        # 5. Bottom impact hint, rule, and responsive key footer.
        hint_y = self.rect.bottom - 3
        rule_y = self.rect.bottom - 2
        footer_y = self.rect.bottom - 1
        if hint_y >= body_top:
            hint_text, warns = self._impact_line(patch)
            hint_col = theme.warning if warns else theme.subtle
            canvas.draw_text(
                left,
                hint_y,
                truncate(hint_text, width),
                Style(foreground=hint_col, background=bg, bold=warns),
                max_width=width,
            )
        if rule_y >= self.rect.y + 2:
            draw_rule(canvas, theme, left, rule_y, width, background=bg)
        if footer_y >= self.rect.y:
            draw_key_footer(canvas, theme, left, footer_y, width, self._footer_candidates(), background=bg)

    def _render_header(self, canvas: Canvas, theme: Theme, left: int, width: int, patch: DaemonPatch) -> None:
        bg = theme.surface_alt
        y = self.rect.y + 1
        target = self.target

        # Right-hand pill badge or compact workspace path.
        right_w = 0
        if self._saving:
            pill = " restarting\u2026 " if (patch.restarts_when_live and target.is_live) else " saving\u2026 "
            right_w = display_width(pill)
            canvas.draw_text(
                left + width - right_w,
                y,
                pill,
                Style(foreground=accent_ink(theme, theme.warning), background=theme.warning, bold=True),
                max_width=right_w,
            )
        elif not patch.empty:
            count = len(patch.changed_fields())
            pill = f" edited ({count}) " if count > 1 else " edited "
            right_w = display_width(pill)
            canvas.draw_text(
                left + width - right_w,
                y,
                pill,
                Style(foreground=accent_ink(theme, theme.accent), background=theme.accent, bold=True),
                max_width=right_w,
            )
        elif target.workspace:
            state_name_pre = "offline" if target.status in ("dead", "unknown", "offline") else target.status
            short_id_pre = target.session_id[:8]
            label_pre = terminal_safe(target.label or target.title or short_id_pre)
            left_needed = (
                display_width(f"{state_glyph(state_name_pre)} {state_name_pre}")
                + 2
                + display_width(label_pre)
                + display_width(f" \u00b7 {short_id_pre}")
                + 2
                + display_width(f" {target.harness_title} ")
            )
            ws_limit = (
                max(12, min(width // 2, width - left_needed - 2)) if width > left_needed + 14 else max(12, width // 3)
            )
            ws_text = compact_path(PurePath(target.workspace), limit=ws_limit)
            right_w = display_width(ws_text)
            canvas.draw_text(
                left + width - right_w,
                y,
                ws_text,
                Style(foreground=theme.muted, background=bg),
                max_width=right_w,
            )

        avail = max(0, width - right_w - (2 if right_w else 0))
        x = left

        # Edit title + status glyph.
        state_name = "offline" if target.status in ("dead", "unknown", "offline") else target.status
        glyph = state_glyph(state_name)
        s_col = state_colour(theme, state_name)
        lead = f"{glyph} {state_name}"
        lead_w = display_width(lead)
        if lead_w <= avail:
            canvas.draw_text(x, y, lead, Style(foreground=s_col, background=bg, bold=True), max_width=avail)
            x += lead_w + 2
            avail -= lead_w + 2

        # Harness badge pill.
        harness_pill = f" {target.harness_title} "
        harness_w = display_width(harness_pill)
        short_id = target.session_id[:8]
        id_str = f" \u00b7 {short_id}"
        id_w = display_width(id_str)

        # Reserve space for harness pill if it fits nicely.
        show_harness = avail >= harness_w + 8
        name_budget = avail - (harness_w + 2 if show_harness else 0)
        show_id = name_budget >= id_w + 6
        label_budget = name_budget - (id_w if show_id else 0)

        label = terminal_safe(target.label or target.title or short_id)
        if label_budget > 0:
            shown_label = truncate(label, label_budget)
            canvas.draw_text(
                x, y, shown_label, Style(foreground=theme.text, background=bg, bold=True), max_width=label_budget
            )
            x += display_width(shown_label)
        if show_id:
            canvas.draw_text(x, y, id_str, Style(foreground=theme.muted, background=bg), max_width=id_w)
            x += id_w
        if show_harness:
            x += 2
            canvas.draw_text(
                x,
                y,
                harness_pill,
                Style(foreground=theme.accent_bright, background=theme.surface, bold=True),
                max_width=harness_w,
            )

    def _render_form_body(
        self,
        canvas: Canvas,
        theme: Theme,
        left: int,
        body_top: int,
        width: int,
        body_h: int,
        patch: DaemonPatch,
    ) -> None:
        if body_h <= 0:
            return
        bg = theme.surface_alt
        body_bottom = body_top + body_h
        headings = iter(("IDENTITY", "RUNTIME", "ROLE"))
        y = body_top - self._scroll_top

        for kind, key, height in self._row_plan():
            if kind == "heading":
                title = next(headings, "")
                if body_top <= y < body_bottom:
                    canvas.draw_text(
                        left + 2,
                        y,
                        title,
                        Style(foreground=theme.accent_bright, background=bg, bold=True),
                        max_width=max(0, width - 2),
                    )
            elif kind == "field" and key is not None:
                if y >= body_top and y + height <= body_bottom:
                    self._row_hits.append(_RowHit(key, y, height))
                    if key == "actions":
                        self._render_actions_row(canvas, theme, left, y, width, patch)
                    else:
                        self._render_field_row(canvas, theme, left, y, width, height, key, patch)
            y += height

        # Subtle scroll indicators when terminal is short.
        total = self._total_body_rows()
        if self._scroll_top > 0:
            canvas.draw_text(
                left + width - 1, body_top, ARROW_UP, Style(foreground=theme.muted, background=bg), max_width=1
            )
        if self._scroll_top + body_h < total:
            canvas.draw_text(
                left + width - 1, body_bottom - 1, ARROW_DOWN, Style(foreground=theme.muted, background=bg), max_width=1
            )

    def _render_editor(self, canvas: Canvas, editor: TextArea) -> None:
        """Draw an editor; while unfocused, show the start of its draft instead of the caret's tail."""
        if editor.focused:
            editor.render(canvas)
            return
        position = editor.position
        editor.position = 0
        try:
            editor.render(canvas)
        finally:
            editor.position = position

    def _render_field_row(
        self,
        canvas: Canvas,
        theme: Theme,
        left: int,
        y: int,
        width: int,
        height: int,
        key: _FieldKey,
        patch: DaemonPatch,
    ) -> None:
        bg = theme.surface_alt
        here = self.focused_field == key
        editable = self.can_edit(key)
        changed = self._field_dirty(key, patch)

        labels: dict[_FieldKey, str] = {
            "name": "Name",
            "title": "Title",
            "model": "Model",
            "effort": "Effort",
            "permission": "Permission",
            "system_prompt": "Role",
            "actions": "",
        }
        label = labels[key]

        # Focus marker & label.
        label_w = self._label_width(width)
        if here:
            marker_col = theme.accent if editable else theme.muted
            canvas.draw_text(left, y, PROMPT, Style(foreground=marker_col, background=bg, bold=True), max_width=1)
        label_col = theme.text if here and editable else (theme.subtle if editable else theme.muted)
        canvas.draw_text(
            left + 2,
            y,
            truncate(label, label_w - 1),
            Style(foreground=label_col, background=bg, bold=here and editable),
            max_width=label_w - 1,
        )

        # Right-side status / diff badge.
        badge_text, badge_col, badge_bold = self._badge_for(key, editable, changed)
        val_x, val_w, badge_reserve = self._field_val_bounds(key, left, width, patch)
        if badge_reserve and badge_text:
            shown_badge = truncate(badge_text, badge_reserve)
            bx = left + width - display_width(shown_badge)
            canvas.draw_text(
                bx,
                y,
                shown_badge,
                Style(foreground=badge_col, background=bg, bold=badge_bold),
                max_width=badge_reserve,
            )
        if val_w <= 0:
            return

        # Render control by field kind.
        if key in ("name", "title", "system_prompt"):
            editor = self._editor_for(key)
            if editable and editor is not None:
                bar_col = theme.accent if here else blend(theme.border, bg, 0.3)
                for row in range(height):
                    canvas.draw_text(val_x, y + row, _BAR, Style(foreground=bar_col, background=bg), max_width=1)
                if not editor.rect.empty:
                    canvas.fill(
                        editor.rect.x,
                        editor.rect.y,
                        editor.rect.width,
                        editor.rect.height,
                        Style(background=theme.surface),
                    )
                    self._render_editor(canvas, editor)
            else:
                raw = (
                    self._initial_title
                    if key == "title"
                    else (self._initial_role if key == "system_prompt" else self._initial_name)
                )
                text_w = max(0, val_w - 2)
                if key == "system_prompt" and height > 1 and raw and text_w > 0:
                    wrapped: list[str] = []
                    for para in raw.splitlines() or [""]:
                        safe = terminal_safe(para)
                        wrapped.extend(wrap_words(safe, text_w) if safe else [""])
                    clipped = len(wrapped) > height
                    for row_idx, line in enumerate(wrapped[:height]):
                        if clipped and row_idx == height - 1 and text_w > 1:
                            line = truncate(line + "\u2026", text_w)
                        canvas.draw_text(
                            val_x + 2,
                            y + row_idx,
                            truncate(line, text_w),
                            Style(foreground=theme.muted, background=bg),
                            max_width=text_w,
                        )
                else:
                    shown = terminal_safe(raw.replace("\n", " ")) if raw else EMPTY_VALUE
                    canvas.draw_text(
                        val_x + 2,
                        y,
                        truncate(shown, text_w),
                        Style(foreground=theme.muted, background=bg),
                        max_width=text_w,
                    )
            return

        if key == "model":
            self._render_model_control(canvas, theme, val_x, y, val_w, here, editable)
            return

        if key == "effort":
            self._render_effort_control(canvas, theme, val_x, y, val_w, height, here, editable)
            return

        if key == "permission":
            self._render_permission_control(canvas, theme, val_x, y, val_w, height, here, editable)

    def _badge_for(self, key: _FieldKey, editable: bool, changed: bool) -> tuple[str, str, bool]:
        theme = self.theme
        if not editable:
            return self.lock_reason(key), theme.muted, False
        if changed:
            if key in ("permission", "system_prompt") and self.target.is_live:
                return f"{_RESTART_GLYPH} restarts \u00b7 \u2022", theme.warning, True
            if key in ("model", "effort"):
                return "next turn \u2022", theme.accent_bright, True
            if self.target.is_live:
                return "live \u2022", theme.accent, True
            return "saved \u2022", theme.accent, True
        # Unchanged, editable subtle hints.
        if key == "model" and self.target.requested_model and self.target.requested_model != self.target.model:
            return "queued", theme.warning, False
        if key == "effort" and self.target.requested_effort and self.target.requested_effort != self.target.effort:
            return "queued", theme.warning, False
        if key in ("permission", "system_prompt") and self.target.is_live:
            return f"{_RESTART_GLYPH} if changed", theme.muted, False
        if key in ("name", "title") and self.target.is_live:
            return "live", theme.muted, False
        return "", theme.muted, False

    def _render_model_control(
        self, canvas: Canvas, theme: Theme, x: int, y: int, width: int, here: bool, editable: bool
    ) -> None:
        bg = theme.surface_alt
        if not editable:
            shown = terminal_safe(self._selected_model or "no model")
            canvas.draw_text(x + 2, y, truncate(shown, max(0, width - 2)), Style(foreground=theme.muted, background=bg))
            return

        choice = self.current_model_choice()
        name = terminal_safe(self._selected_model or "no model")
        meta_parts: list[str] = []
        if self._model_index is not None:
            meta_parts.append(f"{self._model_index + 1}/{len(self.models)}")
        if choice is not None and (win := _format_window(choice.context_window)):
            meta_parts.append(f"{win} ctx")
        meta = f"  {_DOT.join(meta_parts)}" if meta_parts else ""
        meta_w = display_width(meta)

        arrow_style = Style(foreground=theme.accent_bright if here else theme.subtle, background=bg, bold=here)
        canvas.draw_text(x, y, "\u25c2", arrow_style, max_width=1)
        self._option_hits.append(_OptionHit("model", "__prev__", x, y, 2))

        pill_max = max(6, width - 4 - (meta_w if width > meta_w + 18 else 0))
        pill_text = f" {truncate(name, max(1, pill_max - 2))} "
        pill_w = display_width(pill_text)
        pill_x = x + 2
        pill_bg = theme.accent if here else theme.surface
        pill_fg = accent_ink(theme, theme.accent) if here else theme.text
        canvas.draw_text(
            pill_x, y, pill_text, Style(foreground=pill_fg, background=pill_bg, bold=here), max_width=pill_w
        )
        self._option_hits.append(_OptionHit("model", "__pick__", pill_x, y, pill_w))

        right_x = pill_x + pill_w + 1
        if right_x < x + width:
            canvas.draw_text(right_x, y, "\u25b8", arrow_style, max_width=1)
            self._option_hits.append(_OptionHit("model", "__next__", right_x, y, 2))
        if meta and right_x + 2 + meta_w <= x + width:
            canvas.draw_text(right_x + 1, y, meta, Style(foreground=theme.muted, background=bg), max_width=meta_w)

    def _render_effort_control(
        self, canvas: Canvas, theme: Theme, x: int, y: int, width: int, height: int, here: bool, editable: bool
    ) -> None:
        bg = theme.surface_alt
        efforts = self.available_efforts()
        if not editable or not efforts:
            shown = terminal_safe(self._selected_effort or EMPTY_VALUE)
            canvas.draw_text(x + 2, y, truncate(shown, max(0, width - 2)), Style(foreground=theme.muted, background=bg))
            return

        total = len(efforts)
        pill_widths = [display_width(f" {_ON} {level} ") for level in efforts]
        rows = self._wrap_pill_rows(pill_widths, width, gap=2)
        for row_idx, indices in enumerate(rows[:height]):
            ry = y + row_idx
            cx = x
            for idx in indices:
                level = efforts[idx]
                selected = level == self._selected_effort
                heat = 0.0 if total <= 1 else idx / (total - 1)
                col = heat_colour(theme, heat)
                token = f"{_ON if selected else _OFF} {level}"
                avail = x + width - cx
                if avail <= 0:
                    break
                if selected:
                    style = Style(
                        foreground=accent_ink(theme, col) if here else col,
                        background=col if here else bg,
                        bold=True,
                    )
                    pill = f" {token} " if here else token
                    pw = display_width(pill)
                    if pw <= avail:
                        canvas.draw_text(cx, ry, pill, style, max_width=pw)
                        self._option_hits.append(_OptionHit("effort", level, cx, ry, pw))
                        cx += pw + 2
                        continue
                shown = truncate(token, avail)
                sw = display_width(shown)
                style = Style(foreground=col if selected else theme.subtle, background=bg, bold=selected)
                canvas.draw_text(cx, ry, shown, style, max_width=sw)
                self._option_hits.append(_OptionHit("effort", level, cx, ry, sw))
                cx += sw + 2

    def _render_permission_control(
        self, canvas: Canvas, theme: Theme, x: int, y: int, width: int, height: int, here: bool, editable: bool
    ) -> None:
        bg = theme.surface_alt
        if not editable:
            shown = terminal_safe(self._selected_permission or EMPTY_VALUE)
            canvas.draw_text(x + 2, y, truncate(shown, max(0, width - 2)), Style(foreground=theme.muted, background=bg))
            return

        pill_widths = [display_width(f" {_ON} {level} ") for level in PERMISSIONS]
        rows = self._wrap_pill_rows(pill_widths, width, gap=1)
        for row_idx, indices in enumerate(rows[:height]):
            ry = y + row_idx
            cx = x
            for idx in indices:
                level = PERMISSIONS[idx]
                selected = level == self._selected_permission
                col = _permission_colour(theme, level)
                pill = f" {_ON if selected else _OFF} {level} "
                avail = x + width - cx
                if avail <= 0:
                    break
                shown = truncate(pill, avail)
                pw = display_width(shown)
                if selected:
                    p_bg = col if here else theme.surface
                    p_fg = accent_ink(theme, col) if here else col
                    style = Style(foreground=p_fg, background=p_bg, bold=True)
                else:
                    style = Style(foreground=theme.subtle, background=bg)
                canvas.draw_text(cx, ry, shown, style, max_width=pw)
                self._option_hits.append(_OptionHit("permission", level, cx, ry, pw))
                cx += pw + 1

    def _render_actions_row(
        self, canvas: Canvas, theme: Theme, left: int, y: int, width: int, patch: DaemonPatch
    ) -> None:
        bg = theme.surface_alt
        here = self.focused_field == "actions"
        x = left + 2 + self._label_width(width)

        if here:
            canvas.draw_text(left, y, PROMPT, Style(foreground=theme.accent, background=bg, bold=True), max_width=1)

        save_label = (
            " Save & Restart "
            if (patch.restarts_when_live and self.target.is_live)
            else (" Save changes " if not patch.empty else " Done ")
        )
        cancel_label = " Cancel "

        save_active = here and self._action_index == 0
        cancel_active = here and self._action_index == 1

        if save_active:
            s_bg = theme.warning if (patch.restarts_when_live and self.target.is_live) else theme.accent
            s_style = Style(foreground=accent_ink(theme, s_bg), background=s_bg, bold=True)
        elif not patch.empty:
            s_fg = theme.warning if (patch.restarts_when_live and self.target.is_live) else theme.accent_bright
            s_style = Style(foreground=s_fg, background=theme.surface, bold=True)
        else:
            s_style = Style(foreground=theme.subtle, background=theme.surface)

        c_style = (
            Style(foreground=accent_ink(theme, theme.subtle), background=theme.subtle, bold=True)
            if cancel_active
            else Style(foreground=theme.muted, background=theme.surface)
        )

        sw = display_width(save_label)
        cw = display_width(cancel_label)
        if x + sw + 2 + cw > left + width:
            x = left + 2
        if x + sw <= left + width:
            canvas.draw_text(x, y, save_label, s_style, max_width=sw)
            self._option_hits.append(_OptionHit("actions", "save", x, y, sw))
        cx = x + sw + 2
        if cx + cw <= left + width:
            canvas.draw_text(cx, y, cancel_label, c_style, max_width=cw)
            self._option_hits.append(_OptionHit("actions", "cancel", cx, y, cw))

    def _render_model_picker(
        self, canvas: Canvas, theme: Theme, left: int, body_top: int, width: int, body_h: int
    ) -> None:
        if body_h < 3:
            return
        bg = theme.surface_alt
        filtered = self._filtered_models()
        self._model_picker_index = max(0, min(self._model_picker_index, max(0, len(filtered) - 1)))

        # Picker title + search input line.
        canvas.draw_text(
            left + 2,
            body_top,
            "SELECT MODEL",
            Style(foreground=theme.accent_bright, background=bg, bold=True),
            max_width=width - 2,
        )
        search_y = body_top + 1
        prompt = f"/ {self._model_picker_query}" if self._model_picker_query else "/ type to filter models"
        p_style = Style(foreground=theme.text if self._model_picker_query else theme.muted, background=theme.surface)
        canvas.fill(left + 2, search_y, max(0, width - 4), 1, Style(background=theme.surface))
        canvas.draw_text(left + 3, search_y, truncate(prompt, max(0, width - 6)), p_style, max_width=max(0, width - 6))

        list_top = body_top + 3
        list_h = max(0, body_top + body_h - list_top)
        if list_h <= 0:
            return
        if not filtered:
            canvas.draw_text(
                left + 2,
                list_top,
                "No matching models.",
                Style(foreground=theme.muted, background=bg),
                max_width=width - 2,
            )
            return

        # Keep selected row inside the visible window.
        start = 0
        if self._model_picker_index >= list_h:
            start = self._model_picker_index - list_h + 1
        visible = filtered[start : start + list_h]

        for offset, (orig_idx, entry) in enumerate(visible):
            row_y = list_top + offset
            f_idx = start + offset
            selected = f_idx == self._model_picker_index
            is_current = orig_idx == self._model_index
            row_bg = theme.selection if selected else bg
            canvas.fill(left + 2, row_y, max(0, width - 4), 1, Style(background=row_bg))

            mark = f"{PROMPT} " if selected else ("* " if is_current else "  ")
            mark_col = theme.accent_bright if selected else (theme.accent if is_current else theme.muted)
            canvas.draw_text(
                left + 2, row_y, mark, Style(foreground=mark_col, background=row_bg, bold=selected), max_width=2
            )

            meta_bits: list[str] = []
            if win := _format_window(entry.context_window):
                meta_bits.append(f"{win} ctx")
            if entry.efforts:
                meta_bits.append(f"{len(entry.efforts)} efforts")
            meta = " \u00b7 ".join(meta_bits)
            meta_w = display_width(meta)

            show_meta = bool(meta_w and width - 4 > meta_w + 16)
            name_w = max(8, width - 6 - (meta_w + 2 if show_meta else 0))
            canvas.draw_text(
                left + 4,
                row_y,
                truncate(terminal_safe(entry.name), name_w),
                Style(foreground=theme.text, background=row_bg, bold=selected or is_current),
                max_width=name_w,
            )
            if show_meta:
                canvas.draw_text(
                    left + width - 2 - meta_w,
                    row_y,
                    meta,
                    Style(foreground=theme.subtle if selected else theme.muted, background=row_bg),
                    max_width=meta_w,
                )
            self._picker_hits.append((row_y, f_idx))

    def cursor(self) -> Point | None:
        return None
