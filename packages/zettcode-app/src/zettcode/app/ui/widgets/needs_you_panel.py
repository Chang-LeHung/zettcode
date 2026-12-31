"""Right-sidebar ``NeedsYouWidget``: unified inline Pending review (single/multi-select, text, approval) and History."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from time import time
from typing import Literal
from unicodedata import category

from zettcode.presenters.text import terminal_safe
from zettcode.tui import (
    ELLIPSIS,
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
from zettcode.tui.render import blend, display_width, expand_tabs, truncate, wrap_words
from zettcode.tui.render.text import character_width, wrap_columns

_MAX_INLINE_ANSWER = 4096
_MARKDOWN_STRONG_RE = re.compile(r"\*\*(.+?)\*\*")
_MARKDOWN_UNDER_RE = re.compile(r"(?<!\S)__([^\s_](?:.*?[^\s_])?)__(?!\S)")
_FULL_ACCESS_WARNINGS: dict[Literal["connection", "daemon", "session"], str] = {
    "connection": "Full access: allows all later actions on this connection without asking. Never carried on resume.",
    "daemon": "Full access: upgrades this daemon to full shell access and persists to its daemon record.",
    "session": "Full access: switches this session to full shell access and remembers it for this session.",
}

__all__ = [
    "HistoryFilter",
    "HistoryRecord",
    "InlineSubmission",
    "NeedsYouItem",
    "NeedsYouKind",
    "NeedsYouSnapshot",
    "NeedsYouSourceKind",
    "NeedsYouSummary",
    "NeedsYouWidget",
    "QuestionStep",
]

NeedsYouKind = Literal["approval", "question", "choice", "note"]
NeedsYouSourceKind = Literal["broker", "workbench", "local"]
HistoryFilter = Literal["all", "approval", "question", "note"]

_HISTORY_FILTERS: tuple[HistoryFilter, ...] = ("all", "approval", "question", "note")
_FILTER_LABELS: dict[HistoryFilter, tuple[str, str]] = {
    "all": ("All", "All"),
    "approval": ("Approvals", "Appr"),
    "question": ("Replies", "Q&A"),
    "note": ("Notes", "Notes"),
}
_HARNESS_SHORT: dict[str, str] = {
    "codex": "cx",
    "claude-code": "cl",
    "agy": "ag",
}
_HintSpec = tuple[str, str, str | None]


@dataclass(frozen=True, slots=True)
class QuestionStep:
    """One question step in a single- or multi-question inline review."""

    title: str
    prompt: str
    options: tuple[str, ...] = ()
    option_descriptions: tuple[str, ...] = ()
    multiple: bool = False
    allow_text: bool = False
    markdown: bool = False


@dataclass(frozen=True, slots=True)
class InlineSubmission:
    """Structured answer emitted by :class:`NeedsYouWidget` when the user completes an inline review."""

    item: NeedsYouItem
    #: For approval: ``"deny"``, ``"allow_once"``, ``"safe"``, ``"full"``, ``"always"``.
    #: For choice/question: ``"option"``, ``"multiple"``, ``"text"``, ``"batch"``, ``"handle"``.
    action: Literal["deny", "allow_once", "safe", "full", "always", "option", "multiple", "text", "batch", "handle"]
    option_index: int | None = None
    option_indices: tuple[int, ...] = ()
    text: str | None = None
    batch_answers: tuple[tuple[int, ...] | str, ...] = ()


@dataclass(frozen=True, slots=True)
class NeedsYouSummary:
    """Compact summary rendered in the left sidebar's ``Needs you`` row and header badge."""

    total: int = 0
    approvals: int = 0
    questions: int = 0
    notes: int = 0
    history_count: int | None = None
    panel_open: bool = False
    active_tab: Literal["pending", "history"] | None = None


@dataclass(frozen=True, slots=True)
class NeedsYouItem:
    """One pending decision waiting for the user across any source."""

    id: str
    kind: NeedsYouKind
    source_kind: NeedsYouSourceKind
    title: str
    body: str
    source_label: str
    source_meta: tuple[str, ...] = ()
    session_key: str | None = None
    session_id: str | None = None
    harness_id: str | None = None
    workspace_label: str = ""
    waiting_since: float | None = None
    urgency: int = 0
    is_active_session: bool = False
    is_bot: bool = False
    badge: str = ""
    options: tuple[str, ...] = ()
    option_descriptions: tuple[str, ...] = ()
    multiple: bool = False
    allow_text: bool = False
    can_full_access: bool = False
    full_access_scope: Literal["connection", "daemon", "session"] = "connection"
    can_run_safe: bool = False
    can_always: bool = False
    markdown: bool = False
    steps: tuple[QuestionStep, ...] = ()
    raw: object = None

    def effective_steps(self) -> tuple[QuestionStep, ...]:
        """Return the ordered question steps for inline review (single step for ordinary items)."""
        if self.steps:
            return self.steps
        return (
            QuestionStep(
                title=self.title,
                prompt=self.body,
                options=self.options,
                option_descriptions=self.option_descriptions,
                multiple=self.multiple,
                allow_text=self.allow_text,
                markdown=self.markdown,
            ),
        )

    def mode_summary(self) -> str:
        """Concise tag shown in list cards so single-select, multi-select, text, and approval are obvious."""
        if self.kind == "approval":
            return "Approval"
        steps = self.effective_steps()
        if len(steps) > 1:
            return f"{len(steps)} Qs"
        step = steps[0]
        if step.multiple and step.options:
            return f"Multi \u00b7 {len(step.options)}"
        if step.options:
            return f"Single \u00b7 {len(step.options)}"
        if step.allow_text:
            return "Reply"
        return "Note"


@dataclass(frozen=True, slots=True)
class HistoryRecord:
    """One read-only historical replied/handled entry shown in the History tab."""

    id: str
    kind: NeedsYouKind
    title: str
    prompt: str
    answer: str
    outcome: str
    decided_at: datetime | None = None
    session_id: str = ""
    session_title: str = ""
    harness_id: str = ""
    workspace: str = ""
    request_id: str = ""
    raw: object = None


@dataclass(frozen=True, slots=True)
class NeedsYouSnapshot:
    """Full live state painted by :class:`NeedsYouWidget`."""

    pending: tuple[NeedsYouItem, ...] = ()
    history: tuple[HistoryRecord, ...] = ()
    history_loaded: bool = False
    history_loading: bool = False
    status_message: str = ""
    status_tone: Literal["info", "success", "error"] = "info"
    warning_message: str = ""
    notes_error: str = ""
    history_error: str = ""
    receipt_limit_reached: bool = False
    sending: bool = False


def _one_line(text: str) -> str:
    return terminal_safe(text).replace("\n", " ").strip()


def _compact_age(timestamp: float | None, *, now: float) -> tuple[str, float | None]:
    if timestamp is None or not math.isfinite(timestamp) or timestamp <= 0.0:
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


def _datetime_age(dt: datetime | None, *, now: float) -> tuple[str, float | None]:
    if dt is None:
        return "", None
    ts = (
        dt.astimezone(timezone.utc).timestamp()
        if dt.tzinfo is not None
        else dt.replace(tzinfo=timezone.utc).timestamp()
    )
    return _compact_age(ts, now=now)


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


def _harness_style(theme: Theme, harness_id: str) -> tuple[str, str]:
    short = _HARNESS_SHORT.get(harness_id, harness_id[:4])
    if harness_id == "claude-code":
        return short, theme.accent
    if harness_id == "codex":
        return short, theme.addition
    if harness_id == "agy":
        return short, theme.warning
    return short, theme.subtle


def _outcome_visual(theme: Theme, outcome: str, kind: NeedsYouKind) -> tuple[str, str, str]:
    if outcome == "full_access":
        return "\u26a1", theme.warning, "FULL ACCESS"
    if outcome == "allowed_safe":
        return "\u2713", theme.accent_bright, "SANDBOX"
    if outcome == "allowed_remembered":
        return "\u2713", theme.accent_bright, "ALWAYS"
    if outcome == "allowed":
        return "\u2713", theme.addition, "ALLOWED"
    if outcome == "denied":
        return "\u2715", theme.error, "DENIED"
    if outcome == "cancelled":
        return "\u2298", theme.muted, "DECLINED"
    if outcome == "answered":
        return "\u25c6", theme.accent_bright, "REPLIED"
    if kind in ("note", "choice"):
        return "\u2713", theme.subtle, "HANDLED"
    return "\u2713", theme.addition, "DONE"


def _scrollbar_thumb(height: int, total: int, scroll: int) -> tuple[int, int]:
    if height <= 0 or total <= height:
        return 0, max(0, height)
    size = max(1, min(height - 1, round(height * height / total)))
    travel = height - size
    max_scroll = max(1, total - height)
    clamped = max(0, min(scroll, max_scroll))
    return round(travel * clamped / max_scroll), size


def _paint_scrollbar(
    canvas: Canvas,
    bar_x: int,
    top_y: int,
    height: int,
    total: int,
    scroll: int,
    theme: Theme,
    *,
    background: str | None = None,
) -> None:
    if height <= 0 or total <= height:
        return
    track = Style(foreground=theme.muted, background=background)
    thumb = Style(foreground=theme.accent, background=background)
    thumb_y, thumb_h = _scrollbar_thumb(height, total, scroll)
    for row in range(height):
        in_thumb = thumb_y <= row < thumb_y + thumb_h
        canvas.draw_text(
            bar_x, top_y + row, "\u2503" if in_thumb else "\u2502", thumb if in_thumb else track, max_width=1
        )


def _hint_width(spec: _HintSpec) -> int:
    key, label, _ = spec
    return display_width(key) + (1 + display_width(label) if label else 0)


def _fit_hints(specs: Sequence[_HintSpec], width: int) -> tuple[tuple[_HintSpec, ...], str]:
    budget = max(0, width - 2 if width >= 4 else width)
    if budget <= 0 or not specs:
        return (), "  "

    def _total(items: Sequence[_HintSpec], gap: int) -> int:
        return sum(_hint_width(item) for item in items) + gap * max(0, len(items) - 1)

    if _total(specs, 2) <= budget:
        return tuple(specs), "  "
    if _total(specs, 1) <= budget:
        return tuple(specs), " "
    kept: list[_HintSpec] = []
    for item in specs:
        cand = (*kept, item)
        if _total(cand, 1) <= budget:
            kept.append(item)
        else:
            break
    return tuple(kept), " "


def _paint_key_hints(
    canvas: Canvas,
    x: int,
    y: int,
    width: int,
    theme: Theme,
    specs: Sequence[_HintSpec],
    *,
    background: str,
    focused: bool,
    right_note: str = "",
) -> None:
    canvas.fill(x, y, width, 1, Style(background=background))
    note_w = display_width(right_note) if right_note else 0
    hints_w = width
    draw_note = False
    if note_w > 0 and width >= note_w + 10:
        draw_note = True
        hints_w = width - note_w - 2
    fitted, gap = _fit_hints(specs, hints_w)
    if fitted:
        pad = Style(foreground=theme.muted, background=background)
        spans: list[Span] = [Span(" ", pad)]
        for idx, (key, label, tone) in enumerate(fitted):
            if idx:
                spans.append(Span(gap, pad))
            if tone == "warning":
                k_fg = theme.warning
                k_bg = blend(background, theme.warning, 0.20)
                l_fg = theme.subtle
            elif tone == "error":
                k_fg = theme.error
                k_bg = blend(background, theme.error, 0.18)
                l_fg = theme.subtle
            elif tone == "muted":
                k_fg = theme.muted
                k_bg = theme.surface_alt
                l_fg = theme.muted
            elif focused or tone == "accent":
                k_fg = theme.accent_bright
                k_bg = theme.surface_alt
                l_fg = theme.subtle
            else:
                k_fg = blend(theme.subtle, theme.accent_bright, 0.45)
                k_bg = theme.surface_alt
                l_fg = theme.subtle
            spans.append(Span(key, Style(foreground=k_fg, background=k_bg, bold=tone != "muted")))
            if label:
                spans.append(Span(f" {label}", Style(foreground=l_fg, background=background)))
        canvas.draw_spans(x, y, tuple(spans), max_width=max(1, hints_w - 1 if hints_w >= 4 else hints_w))
    if draw_note:
        canvas.draw_text(
            x + width - note_w - 1,
            y,
            right_note,
            Style(foreground=theme.muted, background=background),
            max_width=note_w,
        )


def _strip_simple_markdown(text: str) -> str:
    """Cleanly strip basic Markdown emphasis for trusted local notes without mangling identifiers like ``__init__``."""
    return _MARKDOWN_UNDER_RE.sub(r"\1", _MARKDOWN_STRONG_RE.sub(r"\1", text))


def _literal_line(text: str) -> str:
    """Render one untrusted scope line literally without collapsing spaces or losing escape boundaries."""
    parts: list[str] = []
    for char in text:
        if char == "\t":
            parts.append("\\t")
        elif char == "\r":
            parts.append("\\r")
        elif category(char) in {"Cc", "Cs"}:
            parts.append(f"\\x{ord(char):02x}" if ord(char) < 0x100 else f"\\u{ord(char):04x}")
        else:
            parts.append(char)
    return terminal_safe("".join(parts))


def _inline_display_char(char: str) -> str:
    if char == "\n":
        return "\u21b5"
    if char == "\t":
        return "\u21e5"
    return terminal_safe(char)


def _text_viewport(text: str, cursor: int, max_cols: int) -> tuple[str, str]:
    """Slice ``text`` into ``(before_cursor, after_cursor)`` strictly within ``max_cols`` display columns."""
    if max_cols <= 0:
        return "", ""
    clamped = max(0, min(cursor, len(text)))
    glyphs = [_inline_display_char(ch) for ch in text]
    widths = [max(1, character_width(g)) if len(g) == 1 else max(1, display_width(g)) for g in glyphs]
    total_w = sum(widths)
    if total_w <= max_cols:
        return "".join(glyphs[:clamped]), "".join(glyphs[clamped:])

    # Keep the cursor visible within the window, biasing slightly right so newly typed text stays visible.
    budget = max(1, max_cols)
    left = clamped
    right = clamped
    used = 0

    # Grow left from cursor up to 3/4 of budget first, then fill right, then remaining left.
    left_target = max(1, (budget * 3) // 4)
    while left > 0 and used + widths[left - 1] <= left_target:
        left -= 1
        used += widths[left]
    while right < len(glyphs) and used + widths[right] <= budget:
        used += widths[right]
        right += 1
    while left > 0 and used + widths[left - 1] <= budget:
        left -= 1
        used += widths[left]

    prefix = "".join(glyphs[left:clamped])
    suffix = "".join(glyphs[clamped:right])
    if left > 0 and display_width(prefix) >= 2:
        # Replace leading glyph(s) with ellipsis without exceeding budget
        trimmed = prefix
        while trimmed and display_width("\u2026" + trimmed) > display_width(prefix):
            trimmed = trimmed[1:]
        prefix = "\u2026" + trimmed
    if right < len(glyphs) and display_width(suffix) >= 2:
        trimmed_s = suffix
        while trimmed_s and display_width(trimmed_s + "\u2026") > display_width(suffix):
            trimmed_s = trimmed_s[:-1]
        suffix = trimmed_s + "\u2026"
    return prefix, suffix


def _sanitize_paste_text(raw: str) -> str:
    """Keep printable text plus ``\\n``/``\\t`` (matching broker ``valid_answer_text``), dropping other control chars."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in normalized if ch in ("\n", "\t") or category(ch) not in {"Cc", "Cs"})


class NeedsYouWidget(Widget):
    """Self-contained right-sidebar drawer: Pending/History list AND inline review/detail with zero extra popups."""

    def __init__(
        self,
        *,
        snapshot_provider: Callable[[], NeedsYouSnapshot],
        on_submit_inline: Callable[[InlineSubmission], bool],
        on_jump_session: Callable[[str], None] | None = None,
        on_refresh: Callable[[], None] | None = None,
        on_history_activated: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
        on_unmount_cb: Callable[[Widget], None] | None = None,
        occluded: Callable[[], bool] | None = None,
        initial_tab: Literal["pending", "history"] | None = None,
        clock: Callable[[], float] = time,
    ) -> None:
        super().__init__()
        self._snapshot_provider = snapshot_provider
        self._on_submit_inline = on_submit_inline
        self._on_jump_session = on_jump_session
        self._on_refresh = on_refresh
        self._on_history_activated = on_history_activated
        self._on_close = on_close
        self._on_unmount_cb = on_unmount_cb
        self._occluded = occluded
        self._clock = clock

        initial_snap = snapshot_provider()
        if initial_tab is not None:
            self._active_tab: Literal["pending", "history"] = initial_tab
        else:
            self._active_tab = "pending" if initial_snap.pending else "history"

        # View state: "list" | "pending_detail" | "history_detail"
        self._view: Literal["list", "pending_detail", "history_detail"] = "list"
        self._history_filter: HistoryFilter = "all"
        self._selected_id: dict[str, str | None] = {"pending": None, "history": None}
        self._scroll_top: dict[str, int] = {"pending": 0, "history": 0}
        self._follow_selection = True

        # Inline Pending Detail state
        self._detail_item: NeedsYouItem | None = None
        self._detail_step: int = 0
        self._detail_batch_answers: list[tuple[int, ...] | str] = []
        self._detail_option_idx: int = 0
        self._detail_checked: set[int] = set()
        self._detail_text: str = ""
        self._detail_cursor: int = 0
        self._detail_focus_text: bool = False
        self._detail_prompt_scroll: int = 0
        self._detail_prompt_total: int = 0
        self._detail_prompt_h: int = 0
        self._detail_prompt_visible: bool = False
        self._detail_prompt_reviewed: int = 0
        self._detail_scope_seen_bottom: bool = False
        self._detail_painted_options: set[int] = set()
        self._detail_seen_options: set[int] = set()
        self._detail_confirm_painted: bool = False
        self._detail_confirming_full: bool = False
        self._detail_feedback: str = ""
        self._detail_expired: bool = False
        self._detail_painted_once: bool = False
        self._detail_last_size: tuple[int, int] = (0, 0)
        self._detail_body_sig: tuple[object, ...] = ()

        # Inline History Detail state
        self._history_record: HistoryRecord | None = None
        self._history_detail_scroll: int = 0
        self._history_detail_total: int = 0
        self._history_detail_h: int = 0

        # Pointer & Hitboxes
        self._pointer: tuple[int, int] | None = None
        self._pointer_cursor_active = False
        self._tab_hitboxes: list[tuple[int, int, int, Literal["pending", "history"]]] = []
        self._filter_hitboxes: list[tuple[int, int, int, HistoryFilter]] = []
        self._card_hitboxes: list[tuple[int, int, str, Literal["pending", "history"]]] = []
        self._empty_cta_hitbox: tuple[int, int, int] | None = None
        self._back_hitbox: tuple[int, int, int] | None = None
        self._jump_hitbox: tuple[int, int, int] | None = None
        self._option_hitboxes: list[tuple[int, int, int]] = []  # (y0, y1, option_index)
        self._text_input_hitbox: tuple[int, int, int] | None = None
        self._submit_btn_hitbox: tuple[int, int, int] | None = None
        self._confirm_full_hitbox: tuple[int, int, int] | None = None
        self._scrollbar_rect: tuple[int, int, int] | None = None
        self._scrollbar_grab: int | None = None
        self._total_rows = 0
        self._body_h = 0

        if self._active_tab == "history" and self._on_history_activated is not None:
            self._on_history_activated()

    @property
    def focusable(self) -> bool:
        return True

    @property
    def active_tab(self) -> Literal["pending", "history"]:
        return self._active_tab

    @property
    def view_mode(self) -> Literal["list", "pending_detail", "history_detail"]:
        return self._view

    @property
    def history_filter(self) -> HistoryFilter:
        return self._history_filter

    @property
    def active_pending_item(self) -> NeedsYouItem | None:
        return self._detail_item if self._view == "pending_detail" else None

    @property
    def active_history_record(self) -> HistoryRecord | None:
        return self._history_record if self._view == "history_detail" else None

    def set_tab(self, tab: Literal["pending", "history"]) -> None:
        self._view = "list"
        self._detail_item = None
        self._history_record = None
        if tab == self._active_tab:
            self.invalidate()
            return
        self._active_tab = tab
        self._follow_selection = True
        if tab == "history" and self._on_history_activated is not None:
            self._on_history_activated()
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def set_filter(self, flt: HistoryFilter) -> None:
        if flt == self._history_filter:
            return
        self._history_filter = flt
        self._scroll_top["history"] = 0
        self._follow_selection = True
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def open_pending_item(self, item: NeedsYouItem) -> None:
        """Transition smoothly in-place to the inline review view for ``item``."""
        self._view = "pending_detail"
        self._detail_item = item
        self._detail_step = 0
        self._detail_batch_answers = []
        self._reset_step_controls(item, step_index=0)
        self._detail_expired = False
        self._detail_painted_once = False
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def open_history_record(self, record: HistoryRecord) -> None:
        """Transition smoothly in-place to the read-only History detail view."""
        self._view = "history_detail"
        self._history_record = record
        self._history_detail_scroll = 0
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def return_to_list(self) -> None:
        self._view = "list"
        self._detail_item = None
        self._history_record = None
        self._detail_confirming_full = False
        self._detail_feedback = ""
        self._detail_expired = False
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def interrupt(self) -> bool:
        """Back out of an inline detail view without sending an answer."""
        if self._view in ("pending_detail", "history_detail"):
            self.return_to_list()
            return True
        return False

    def _reset_step_controls(self, item: NeedsYouItem, *, step_index: int) -> None:
        steps = item.effective_steps()
        step = steps[min(step_index, len(steps) - 1)]
        self._detail_option_idx = 0
        self._detail_checked = set()
        self._detail_text = ""
        self._detail_cursor = 0
        self._detail_focus_text = bool(item.kind != "approval" and not step.options and step.allow_text)
        self._detail_prompt_scroll = 0
        self._detail_prompt_total = 0
        self._detail_prompt_h = 0
        self._detail_prompt_visible = False
        self._detail_prompt_reviewed = 0
        self._detail_scope_seen_bottom = False
        self._detail_painted_options = set()
        self._detail_seen_options = set()
        self._detail_confirm_painted = False
        self._detail_confirming_full = False
        self._detail_feedback = ""
        self._detail_painted_once = False
        self._detail_body_sig = ()

    def _is_occluded(self) -> bool:
        return bool(self._occluded is not None and self._occluded())

    def _approval_scroll_ceiling(self, max_scroll: int) -> int:
        hwm = self._detail_prompt_reviewed if self._detail_prompt_h <= 1 else self._detail_prompt_reviewed - 1
        return min(max_scroll, max(self._detail_prompt_scroll, hwm))

    def _sync_live_detail(self, snapshot: NeedsYouSnapshot) -> NeedsYouItem | None:
        """Keep the inline pending detail synced with live pending state; lock controls if expired."""
        if self._detail_item is None:
            return None
        match = next((it for it in snapshot.pending if it.id == self._detail_item.id), None)
        if match is None:
            self._detail_expired = True
            self._detail_confirming_full = False
            return self._detail_item
        self._detail_item = match
        return match

    def _filtered_history(self, snapshot: NeedsYouSnapshot) -> tuple[HistoryRecord, ...]:
        if self._history_filter == "all":
            return snapshot.history
        if self._history_filter == "approval":
            return tuple(rec for rec in snapshot.history if rec.kind == "approval")
        if self._history_filter == "question":
            return tuple(rec for rec in snapshot.history if rec.kind == "question")
        return tuple(rec for rec in snapshot.history if rec.kind in ("note", "choice"))

    def _approval_choices(self, item: NeedsYouItem) -> tuple[tuple[str, str, str], ...]:
        """Return ``(action, label, tone)`` choices in strict Deny-first order."""
        choices: list[tuple[str, str, str]] = [
            ("deny", "Deny", "error"),
            ("allow_once", "Allow once", "addition"),
        ]
        if item.can_always:
            choices.append(("always", "Always this command", "accent"))
        if item.can_run_safe:
            choices.append(("safe", "Sandbox (safe)", "accent"))
        if item.can_full_access:
            choices.append(("full", "Full access", "warning"))
        return tuple(choices)

    def _set_cursor(self, shape: str | None, host: Host | None = None) -> None:
        active = shape is not None
        if active == self._pointer_cursor_active:
            return
        self._pointer_cursor_active = active
        target = host if host is not None else self.app
        if target is not None:
            target.set_pointer_shape(shape)

    def clear_hover(self, host: Host) -> None:
        if self._pointer is not None or self._pointer_cursor_active:
            self._pointer = None
            self._set_cursor(None, host)
            host.invalidate()

    def on_unmount(self) -> None:
        self._pointer = None
        self._scrollbar_grab = None
        self._set_cursor(None)
        if self._on_unmount_cb is not None:
            self._on_unmount_cb(self)

    def _pointer_over_interactive(self, x: int, y: int) -> bool:
        for ty, x0, x1, _ in self._tab_hitboxes:
            if y == ty and x0 <= x < x1:
                return True
        for fy, x0, x1, _ in self._filter_hitboxes:
            if y == fy and x0 <= x < x1:
                return True
        for box in (
            self._empty_cta_hitbox,
            self._back_hitbox,
            self._jump_hitbox,
            self._text_input_hitbox,
            self._submit_btn_hitbox,
            self._confirm_full_hitbox,
        ):
            if box is not None and y == box[0] and box[1] <= x < box[2]:
                return True
        for y0, y1, _ in self._option_hitboxes:
            if y0 <= y < y1 and self.rect.x <= x < self.rect.right:
                return True
        for y0, y1, _, _ in self._card_hitboxes:
            if y0 <= y < y1 and self.rect.x <= x < self.rect.right:
                if self._scrollbar_rect is not None and x >= self._scrollbar_rect[0] - 1:
                    return False
                return True
        return False

    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 38
        h = constraints.max_height if constraints.max_height is not None else 16
        return constraints.constrain(Size(w, h))

    @staticmethod
    def _footer_rows(height: int) -> int:
        if height >= 11:
            return 3
        if height >= 7:
            return 2
        if height >= 5:
            return 1
        return 0

    def render(self, canvas: Canvas) -> None:
        self._tab_hitboxes.clear()
        self._filter_hitboxes.clear()
        self._card_hitboxes.clear()
        self._empty_cta_hitbox = None
        self._back_hitbox = None
        self._jump_hitbox = None
        self._option_hitboxes.clear()
        self._text_input_hitbox = None
        self._submit_btn_hitbox = None
        self._confirm_full_hitbox = None
        self._scrollbar_rect = None
        if self.rect.empty:
            return

        snapshot = self._snapshot_provider()
        focused = self.app is not None and self.app.focused_widget() is self
        self._detail_painted_options.clear()
        self._detail_confirm_painted = False
        cur_size = (self.rect.width, self.rect.height)
        if cur_size != self._detail_last_size:
            self._detail_last_size = cur_size
            self._detail_painted_once = False
            self._detail_scope_seen_bottom = False
            self._detail_prompt_visible = False
            self._detail_prompt_reviewed = 0
            self._detail_seen_options.clear()

        if self._view == "pending_detail" and self._detail_item is not None:
            self._render_pending_detail(canvas, snapshot, focused=focused)
            return
        if self._view == "history_detail" and self._history_record is not None:
            self._render_history_detail(canvas, focused=focused)
            return
        self._view = "list"
        self._render_list(canvas, snapshot, focused=focused)

    # ── LIST VIEW ─────────────────────────────────────────────────────────────

    def _banner_lines(self, snapshot: NeedsYouSnapshot) -> list[tuple[str, str, str]]:
        banners: list[tuple[str, str, str]] = []
        if snapshot.warning_message:
            banners.append(("\u25b2", snapshot.warning_message, "error"))
        if self._active_tab == "pending":
            if snapshot.notes_error:
                banners.append(("\u2715", snapshot.notes_error, "error"))
            elif snapshot.status_message:
                glyph = (
                    "\u2713"
                    if snapshot.status_tone == "success"
                    else ("\u2715" if snapshot.status_tone == "error" else "\u00b7")
                )
                banners.append((glyph, snapshot.status_message, snapshot.status_tone))
        else:
            if snapshot.history_error:
                banners.append(("\u2715", snapshot.history_error, "error"))
            elif snapshot.history_loading and not snapshot.history_loaded:
                banners.append(("\u25cc", "Loading reply history\u2026", "info"))
            elif snapshot.notes_error:
                banners.append(("\u2715", snapshot.notes_error, "error"))
        return banners[:2]

    def _render_list(self, canvas: Canvas, snapshot: NeedsYouSnapshot, *, focused: bool) -> None:
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        bg = theme.surface
        canvas.fill(x, y, w, h, Style(background=bg))

        cursor_y = y
        if h >= 3:
            self._paint_tab_bar(canvas, x, cursor_y, w, snapshot)
            cursor_y += 1

        footer_rows = self._footer_rows(h)
        footer_top = self.rect.bottom - footer_rows

        # Inline warning/status banner
        for b_glyph, b_text, b_tone in self._banner_lines(snapshot):
            if cursor_y >= footer_top:
                break
            if b_tone == "error":
                b_fg, b_bg = theme.error, blend(bg, theme.error, 0.14)
            elif b_tone == "success":
                b_fg, b_bg = theme.addition, blend(bg, theme.addition, 0.10)
            else:
                b_fg, b_bg = theme.subtle, theme.surface_alt
            canvas.fill(x, cursor_y, w, 1, Style(background=b_bg))
            canvas.draw_spans(
                x,
                cursor_y,
                (
                    Span(f" {b_glyph} ", Style(foreground=b_fg, background=b_bg, bold=b_tone == "error")),
                    Span(
                        truncate(_one_line(b_text), max(1, w - 4), ellipsis=ELLIPSIS),
                        Style(foreground=b_fg, background=b_bg, bold=b_tone == "error"),
                    ),
                ),
                max_width=w,
            )
            cursor_y += 1

        # Filter bar on History tab (always shown once history is loaded or when a non-all filter is active)
        if (
            self._active_tab == "history"
            and (snapshot.history or snapshot.history_loaded or self._history_filter != "all")
            and cursor_y + 3 <= footer_top
            and w >= 18
        ):
            self._paint_filter_bar(canvas, x, cursor_y, w)
            cursor_y += 1

        # Leave 1 clean top padding row when viewport has comfortable height
        if cursor_y + 4 <= footer_top:
            cursor_y += 1

        body_top = cursor_y
        body_h = max(0, footer_top - body_top)
        card_step = 3 if body_h >= 9 else (2 if body_h >= 4 else 1)
        card_paint_h = 2 if card_step >= 2 else 1

        if self._active_tab == "pending":
            items_seq: Sequence[NeedsYouItem | HistoryRecord] = snapshot.pending
        else:
            items_seq = self._filtered_history(snapshot)

        # Resolve selection
        selected_id = self._selected_id.get(self._active_tab)
        if not items_seq:
            selected_id = None
            self._selected_id[self._active_tab] = None
        else:
            if not any(it.id == selected_id for it in items_seq):
                selected_id = items_seq[0].id
                self._selected_id[self._active_tab] = selected_id

        total_rows = max(0, len(items_seq) * card_step - (1 if card_step == 3 and items_seq else 0))
        self._total_rows = total_rows
        self._body_h = body_h

        scroll = self._scroll_top.get(self._active_tab, 0)
        if self._follow_selection and selected_id is not None and body_h > 0:
            for idx, it in enumerate(items_seq):
                if it.id == selected_id:
                    r0 = idx * card_step
                    r1 = r0 + card_paint_h
                    if r0 < scroll:
                        scroll = r0
                    elif r1 > scroll + body_h:
                        scroll = max(0, r1 - body_h)
                    break
        max_scroll = max(0, total_rows - body_h)
        scroll = max(0, min(scroll, max_scroll))
        self._scroll_top[self._active_tab] = scroll

        show_bar = body_h > 0 and total_rows > body_h and w >= 18
        content_w = max(1, w - (2 if show_bar else 0))

        if body_h > 0:
            if not items_seq:
                self._paint_empty_state(canvas, x, body_top, w, body_h, snapshot)
            else:
                now = self._clock()
                for idx, entry in enumerate(items_seq):
                    r0 = idx * card_step
                    r1 = r0 + card_paint_h
                    if r1 <= scroll:
                        continue
                    if r0 >= scroll + body_h:
                        break
                    sy = body_top + (r0 - scroll)
                    vis_top = max(body_top, sy)
                    vis_bot = min(body_top + body_h, sy + card_paint_h)
                    is_sel = entry.id == selected_id
                    is_hov = (
                        self._pointer is not None
                        and vis_top <= self._pointer[1] < vis_bot
                        and x <= self._pointer[0] < x + content_w
                    )
                    self._card_hitboxes.append((vis_top, vis_bot, entry.id, self._active_tab))
                    if isinstance(entry, NeedsYouItem):
                        self._paint_pending_card(
                            canvas,
                            x,
                            sy,
                            content_w,
                            entry,
                            height=card_paint_h,
                            clip_top=body_top,
                            clip_bottom=body_top + body_h,
                            selected=is_sel,
                            focused=focused,
                            hovered=is_hov,
                            now=now,
                        )
                    else:
                        self._paint_history_card(
                            canvas,
                            x,
                            sy,
                            content_w,
                            entry,
                            height=card_paint_h,
                            clip_top=body_top,
                            clip_bottom=body_top + body_h,
                            selected=is_sel,
                            focused=focused,
                            hovered=is_hov,
                            now=now,
                        )
                if show_bar:
                    bar_x = x + w - 1
                    self._scrollbar_rect = (bar_x, body_top, body_h)
                    _paint_scrollbar(canvas, bar_x, body_top, body_h, total_rows, scroll, theme, background=bg)

        if footer_rows > 0:
            selected_entry = next((it for it in items_seq if it.id == selected_id), None)
            self._paint_list_footer(
                canvas, x, w, footer_rows, focused=focused, selected=selected_entry, snapshot=snapshot
            )

    def _paint_tab_bar(self, canvas: Canvas, x: int, y: int, w: int, snapshot: NeedsYouSnapshot) -> None:
        """Paint an Apple-style inset segmented control for Pending / History."""
        theme = self.theme
        surface = theme.surface
        canvas.fill(x, y, w, 1, Style(background=surface))

        pending_n = len(snapshot.pending)
        has_approvals = any(item.kind == "approval" for item in snapshot.pending)
        history_n = len(snapshot.history)
        pending_active = self._active_tab == "pending"
        history_active = not pending_active

        inset = 1 if w >= 16 else 0
        track_x = x + inset
        track_w = max(4, w - inset * 2)
        track_bg = theme.surface_alt
        canvas.fill(track_x, y, track_w, 1, Style(background=track_bg))

        half = track_w // 2
        p_x0, p_w = track_x, half
        h_x0, h_w = track_x + half, track_w - half

        def _hov(x0: int, x1: int) -> bool:
            return self._pointer is not None and self._pointer[1] == y and x0 <= self._pointer[0] < x1

        p_hov = _hov(p_x0, p_x0 + p_w)
        h_hov = _hov(h_x0, h_x0 + h_w)

        p_accent = theme.warning if has_approvals else theme.accent_bright
        p_seg_bg = theme.selection if pending_active else (blend(track_bg, theme.text, 0.06) if p_hov else track_bg)
        h_seg_bg = theme.selection if history_active else (blend(track_bg, theme.text, 0.06) if h_hov else track_bg)

        canvas.fill(p_x0, y, p_w, 1, Style(background=p_seg_bg))
        canvas.fill(h_x0, y, h_w, 1, Style(background=h_seg_bg))

        p_label = "Pending" if p_w >= 11 else "Wait"
        p_count = str(pending_n)
        p_text_w = display_width(p_label) + 1 + display_width(p_count)
        p_pad = max(0, (p_w - p_text_w) // 2)
        p_fg = theme.text if pending_active else (theme.subtle if p_hov else theme.muted)
        p_cnt_fg = p_accent if pending_n > 0 else theme.muted
        canvas.draw_spans(
            p_x0 + p_pad,
            y,
            (
                Span(p_label, Style(foreground=p_fg, background=p_seg_bg, bold=pending_active)),
                Span(" ", Style(background=p_seg_bg)),
                Span(p_count, Style(foreground=p_cnt_fg, background=p_seg_bg, bold=pending_n > 0)),
            ),
            max_width=max(1, p_w - p_pad),
        )
        self._tab_hitboxes.append((y, p_x0, p_x0 + p_w, "pending"))

        h_label = "History" if h_w >= 11 else "Done"
        h_count = str(history_n) if snapshot.history_loaded else ("\u2026" if snapshot.history_loading else "")
        h_text_w = display_width(h_label) + (1 + display_width(h_count) if h_count else 0)
        h_pad = max(0, (h_w - h_text_w) // 2)
        h_fg = theme.text if history_active else (theme.subtle if h_hov else theme.muted)
        h_spans: list[Span] = [Span(h_label, Style(foreground=h_fg, background=h_seg_bg, bold=history_active))]
        if h_count:
            h_spans.append(Span(" ", Style(background=h_seg_bg)))
            h_spans.append(
                Span(
                    h_count,
                    Style(
                        foreground=theme.accent_bright if history_active else theme.muted,
                        background=h_seg_bg,
                        bold=history_active,
                    ),
                )
            )
        canvas.draw_spans(h_x0 + h_pad, y, tuple(h_spans), max_width=max(1, h_w - h_pad))
        self._tab_hitboxes.append((y, h_x0, h_x0 + h_w, "history"))

    def _paint_filter_bar(self, canvas: Canvas, x: int, y: int, w: int) -> None:
        theme = self.theme
        bg = theme.surface
        canvas.fill(x, y, w, 1, Style(background=bg))
        compact = w < 34
        cx = x + 1
        for flt in _HISTORY_FILTERS:
            full_lbl, short_lbl = _FILTER_LABELS[flt]
            chip = f" {short_lbl if compact else full_lbl} "
            chip_w = display_width(chip)
            if cx + chip_w > x + w:
                break
            active = flt == self._history_filter
            hov = self._pointer is not None and self._pointer[1] == y and cx <= self._pointer[0] < cx + chip_w
            c_fg = theme.text if active else (theme.subtle if hov else theme.muted)
            c_bg = theme.selection if active else (theme.surface_alt if hov else bg)
            canvas.draw_text(cx, y, chip, Style(foreground=c_fg, background=c_bg, bold=active), max_width=chip_w)
            self._filter_hitboxes.append((y, cx, cx + chip_w, flt))
            cx += chip_w + 1

    def _paint_pending_card(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        w: int,
        item: NeedsYouItem,
        *,
        height: int,
        clip_top: int,
        clip_bottom: int,
        selected: bool,
        focused: bool,
        hovered: bool,
        now: float,
    ) -> None:
        theme = self.theme
        if item.kind == "approval":
            glyph, accent = "\u25cf", theme.warning
        elif item.kind == "question":
            glyph, accent = "\u25cf", theme.accent_bright
        else:
            glyph, accent = "\u25cb", theme.accent

        surface = theme.surface
        if selected and focused:
            bg = theme.selection
        elif selected:
            bg = theme.surface_alt
        elif hovered:
            bg = blend(surface, theme.surface_alt, 0.60)
        else:
            bg = surface

        inset = 1 if w >= 12 else 0
        cx = x + inset
        cw = max(1, w - inset * 2)
        inner_x = cx + 1
        inner_right = cx + cw - 1

        if clip_top <= y < clip_bottom:
            canvas.fill(x, y, w, 1, Style(background=surface))
            if bg != surface:
                canvas.fill(cx, y, cw, 1, Style(background=bg))
            age_text, age_secs = _compact_age(item.waiting_since, now=now)
            right_end = inner_right
            if age_text and cw >= 16:
                age_w = display_width(age_text)
                canvas.draw_text(
                    right_end - age_w,
                    y,
                    age_text,
                    Style(foreground=_age_colour(theme, age_secs, selected=selected), background=bg),
                    max_width=age_w,
                )
                right_end -= age_w + 1

            title_budget = max(1, right_end - (inner_x + 2))
            canvas.draw_spans(
                inner_x,
                y,
                (
                    Span(f"{glyph} ", Style(foreground=accent, background=bg, bold=True)),
                    Span(
                        truncate(_one_line(item.title) or item.mode_summary(), title_budget, ellipsis=ELLIPSIS),
                        Style(foreground=theme.text, background=bg, bold=selected or item.kind == "approval"),
                    ),
                ),
                max_width=max(1, right_end - inner_x),
            )

        y2 = y + 1
        if height >= 2 and clip_top <= y2 < clip_bottom:
            canvas.fill(x, y2, w, 1, Style(background=surface))
            if bg != surface:
                canvas.fill(cx, y2, cw, 1, Style(background=bg))
            mode_tag = item.mode_summary()
            meta_x = inner_x + 2
            budget = max(1, inner_right - meta_x)
            spans2: list[Span] = [Span(mode_tag, Style(foreground=accent, background=bg))]
            used = display_width(mode_tag)
            if item.harness_id:
                h_short, h_fg = _harness_style(theme, item.harness_id)
                if used + 3 + display_width(h_short) <= budget:
                    spans2.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
                    spans2.append(Span(h_short, Style(foreground=h_fg, background=bg, bold=True)))
                    used += 3 + display_width(h_short)
            if item.is_bot and used + 6 <= budget:
                spans2.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
                spans2.append(Span("bot", Style(foreground=theme.tools.subagent, background=bg, bold=True)))
                used += 6
            source_txt = _one_line(item.source_label)
            if source_txt and used + 5 <= budget:
                spans2.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
                spans2.append(
                    Span(
                        truncate(source_txt, max(1, budget - used - 3), ellipsis=ELLIPSIS),
                        Style(foreground=theme.subtle if selected else theme.muted, background=bg),
                    )
                )
            canvas.draw_spans(meta_x, y2, tuple(spans2), max_width=budget)

    def _paint_history_card(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        w: int,
        record: HistoryRecord,
        *,
        height: int,
        clip_top: int,
        clip_bottom: int,
        selected: bool,
        focused: bool,
        hovered: bool,
        now: float,
    ) -> None:
        theme = self.theme
        glyph, outcome_fg, _ = _outcome_visual(theme, record.outcome, record.kind)
        surface = theme.surface
        if selected and focused:
            bg = theme.selection
        elif selected:
            bg = theme.surface_alt
        elif hovered:
            bg = blend(surface, theme.surface_alt, 0.60)
        else:
            bg = surface

        inset = 1 if w >= 12 else 0
        cx = x + inset
        cw = max(1, w - inset * 2)
        inner_x = cx + 1
        inner_right = cx + cw - 1

        if clip_top <= y < clip_bottom:
            canvas.fill(x, y, w, 1, Style(background=surface))
            if bg != surface:
                canvas.fill(cx, y, cw, 1, Style(background=bg))
            age_text, age_secs = _datetime_age(record.decided_at, now=now)
            right_end = inner_right
            if age_text and cw >= 16:
                age_w = display_width(age_text)
                canvas.draw_text(
                    right_end - age_w,
                    y,
                    age_text,
                    Style(foreground=_age_colour(theme, age_secs, selected=selected), background=bg),
                    max_width=age_w,
                )
                right_end -= age_w + 1

            lead_spans: list[Span] = [
                Span(
                    f"{glyph} ",
                    Style(
                        foreground=outcome_fg,
                        background=bg,
                        bold=selected or record.outcome in ("full_access", "denied"),
                    ),
                ),
            ]
            budget = max(1, right_end - (inner_x + 2))
            title_txt = _one_line(record.title)
            answer_txt = _one_line(record.answer)
            if record.kind == "approval":
                if title_txt and title_txt.lower() != "tool approval" and display_width(answer_txt) + 5 < budget:
                    lead_spans.append(Span(answer_txt, Style(foreground=outcome_fg, background=bg, bold=True)))
                    lead_spans.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
                    lead_spans.append(
                        Span(
                            truncate(title_txt, max(1, budget - display_width(answer_txt) - 3), ellipsis=ELLIPSIS),
                            Style(foreground=theme.text if selected else theme.subtle, background=bg),
                        )
                    )
                else:
                    lead_spans.append(
                        Span(
                            truncate(answer_txt or "Tool approval", budget, ellipsis=ELLIPSIS),
                            Style(foreground=outcome_fg, background=bg, bold=True),
                        )
                    )
            else:
                lead_spans.append(
                    Span(
                        truncate(title_txt or answer_txt or "Replied item", budget, ellipsis=ELLIPSIS),
                        Style(
                            foreground=theme.text if selected else blend(theme.subtle, theme.text, 0.5),
                            background=bg,
                            bold=selected,
                        ),
                    )
                )
            canvas.draw_spans(inner_x, y, tuple(lead_spans), max_width=max(1, right_end - inner_x))

        y2 = y + 1
        if height >= 2 and clip_top <= y2 < clip_bottom:
            canvas.fill(x, y2, w, 1, Style(background=surface))
            if bg != surface:
                canvas.fill(cx, y2, cw, 1, Style(background=bg))
            meta_x = inner_x + 2
            budget = max(1, inner_right - meta_x)
            spans2: list[Span] = []
            used = 0
            source_txt = _one_line(record.session_title or record.session_id) or (
                "Local" if record.kind in ("note", "choice") else ""
            )
            if record.kind == "approval":
                if source_txt and used < budget:
                    src_shown = truncate(source_txt, max(1, budget - used), ellipsis=ELLIPSIS)
                    spans2.append(
                        Span(
                            src_shown,
                            Style(foreground=theme.subtle if selected else theme.muted, background=bg),
                        )
                    )
                    used += display_width(src_shown)
                    if record.harness_id:
                        h_short, h_fg = _harness_style(theme, record.harness_id)
                        if used + 3 + display_width(h_short) <= budget:
                            spans2.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
                            spans2.append(Span(h_short, Style(foreground=h_fg, background=bg, bold=True)))
                elif record.harness_id:
                    h_short, h_fg = _harness_style(theme, record.harness_id)
                    spans2.append(Span(h_short, Style(foreground=h_fg, background=bg, bold=True)))
            else:
                reply_txt = _one_line(record.answer) or "Handled"
                spans2.append(
                    Span(
                        truncate(reply_txt, budget, ellipsis=ELLIPSIS),
                        Style(foreground=outcome_fg if record.outcome != "cancelled" else theme.muted, background=bg),
                    )
                )
            if spans2:
                canvas.draw_spans(meta_x, y2, tuple(spans2), max_width=budget)

    def _paint_empty_state(
        self, canvas: Canvas, x: int, top_y: int, w: int, body_h: int, snapshot: NeedsYouSnapshot
    ) -> None:
        theme = self.theme
        bg = theme.surface
        inner_w = max(1, w - 4)
        cy = top_y + (1 if body_h >= 6 else 0)
        if self._active_tab == "pending":
            canvas.draw_spans(
                x + 2,
                cy,
                (
                    Span("\u2713 ", Style(foreground=theme.addition, background=bg, bold=True)),
                    Span(
                        truncate("All caught up", max(1, inner_w - 2), ellipsis=ELLIPSIS),
                        Style(foreground=theme.text, background=bg, bold=True),
                    ),
                ),
                max_width=inner_w,
            )
            cy += 1
            for line in wrap_words("No approvals, questions, or notes waiting for you.", inner_w)[:3]:
                if cy >= top_y + body_h:
                    break
                canvas.draw_text(x + 2, cy, line, Style(foreground=theme.muted, background=bg), max_width=inner_w)
                cy += 1
            if cy + 1 < top_y + body_h:
                cy += 1
                cta = " View replied history \u203a "
                cta_w = display_width(cta)
                if cta_w <= inner_w:
                    hov = (
                        self._pointer is not None
                        and self._pointer[1] == cy
                        and x + 2 <= self._pointer[0] < x + 2 + cta_w
                    )
                    cta_bg = blend(bg, theme.accent, 0.22 if hov else 0.12)
                    canvas.draw_text(
                        x + 2,
                        cy,
                        cta,
                        Style(foreground=theme.accent_bright if hov else theme.accent, background=cta_bg, bold=hov),
                        max_width=cta_w,
                    )
                    self._empty_cta_hitbox = (cy, x + 2, x + 2 + cta_w)
            return

        if snapshot.history_loading and not snapshot.history_loaded:
            canvas.draw_text(
                x + 2,
                cy,
                truncate("Loading reply history\u2026", inner_w, ellipsis=ELLIPSIS),
                Style(foreground=theme.muted, background=bg),
                max_width=inner_w,
            )
            return
        if snapshot.history and self._history_filter != "all":
            lbl = _FILTER_LABELS[self._history_filter][0].lower()
            canvas.draw_text(
                x + 2,
                cy,
                truncate(f"No {lbl} in history", inner_w, ellipsis=ELLIPSIS),
                Style(foreground=theme.subtle, background=bg, bold=True),
                max_width=inner_w,
            )
            if cy + 1 < top_y + body_h:
                canvas.draw_text(
                    x + 2,
                    cy + 1,
                    truncate("Press f to switch filter.", inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=bg),
                    max_width=inner_w,
                )
            return
        canvas.draw_spans(
            x + 2,
            cy,
            (
                Span("\u25cc ", Style(foreground=theme.muted, background=bg)),
                Span(
                    truncate("No reply history yet", max(1, inner_w - 2), ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg, bold=True),
                ),
            ),
            max_width=inner_w,
        )
        cy += 1
        for line in wrap_words("Approvals, answered questions, and handled notes appear here.", inner_w)[:3]:
            if cy >= top_y + body_h:
                break
            canvas.draw_text(x + 2, cy, line, Style(foreground=theme.muted, background=bg), max_width=inner_w)
            cy += 1

    def _paint_list_footer(
        self,
        canvas: Canvas,
        x: int,
        w: int,
        footer_rows: int,
        *,
        focused: bool,
        selected: NeedsYouItem | HistoryRecord | None,
        snapshot: NeedsYouSnapshot,
    ) -> None:
        theme = self.theme
        bg = theme.surface
        start_y = self.rect.bottom - footer_rows
        if footer_rows >= 3:
            canvas.draw_text(
                x,
                start_y,
                "\u2500" * w,
                Style(
                    foreground=blend(theme.border, theme.accent, 0.45) if focused else theme.border,
                    background=bg,
                ),
                max_width=w,
            )
            content_y = start_y + 1
            content_rows = 2
        else:
            content_y = start_y
            content_rows = footer_rows

        can_jump = False
        if selected is not None and self._on_jump_session is not None:
            if isinstance(selected, NeedsYouItem) and (selected.session_key or selected.session_id):
                can_jump = True
            elif isinstance(selected, HistoryRecord) and selected.session_id:
                can_jump = True

        if self._active_tab == "pending":
            top_hints: list[_HintSpec] = []
            if isinstance(selected, NeedsYouItem):
                act = "review" if selected.kind == "approval" else "open"
                tone = "warning" if selected.kind == "approval" else "accent"
                top_hints.append(("Enter", act, tone))
            if can_jump:
                top_hints.append(("g", "session", None))
            top_hints.append(("Tab", "history", None))
            bottom_hints: list[_HintSpec] = [("r", "sync", None), ("[ ]", "size", None), ("Esc", "back", None)]
        else:
            top_hints = []
            if selected is not None:
                top_hints.append(("Enter", "detail", "accent"))
            if snapshot.history:
                top_hints.append(("f", "filter", None))
            if can_jump:
                top_hints.append(("g", "session", None))
            if not top_hints:
                top_hints.append(("Tab", "pending", None))
            bottom_hints = [("Tab", "pending", None), ("r", "sync", None), ("Esc", "back", None)]

        note = (
            "latest 200"
            if self._active_tab == "history" and snapshot.receipt_limit_reached and not snapshot.history_error
            else ""
        )
        _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=bg, focused=focused)
        if content_rows >= 2:
            _paint_key_hints(
                canvas, x, content_y + 1, w, theme, bottom_hints, background=bg, focused=focused, right_note=note
            )

    # ── INLINE PENDING DETAIL VIEW (ZERO EXTRA POPUPS!) ───────────────────────

    def _detail_prompt_lines(
        self, item: NeedsYouItem, step: QuestionStep, inner_w: int
    ) -> list[tuple[Literal["meta", "sep", "warn", "body"], str]]:
        """Build tagged lines separating trusted metadata/warnings from untrusted prompt/scope body."""
        lines: list[tuple[Literal["meta", "sep", "warn", "body"], str]] = []
        is_approval = item.kind == "approval"

        if is_approval and self._detail_confirming_full:
            warn_text = _FULL_ACCESS_WARNINGS.get(item.full_access_scope, _FULL_ACCESS_WARNINGS["connection"])
            for chunk in wrap_words(warn_text, inner_w):
                lines.append(("warn", chunk))
            lines.append(("sep", ""))

        if item.source_meta and item.source_kind in ("broker", "workbench"):
            for field in item.source_meta:
                for chunk in (
                    wrap_columns(_one_line(field), inner_w) if is_approval else wrap_words(_one_line(field), inner_w)
                ):
                    lines.append(("meta", chunk))
            if step.prompt:
                lines.append(("sep", ""))

        if is_approval:
            raw_body = step.prompt
            if raw_body:
                for raw_line in raw_body.splitlines():
                    lit = _literal_line(raw_line)
                    if not lit:
                        lines.append(("body", ""))
                    else:
                        for chunk in wrap_columns(lit, inner_w):
                            lines.append(("body", chunk))
        else:
            body = step.prompt
            if step.markdown and item.source_kind == "local":
                body = _strip_simple_markdown(body)
            safe = terminal_safe(body).strip()
            if safe:
                for raw_line in safe.splitlines():
                    expanded = expand_tabs(raw_line, tab_size=4)
                    if not expanded.strip():
                        lines.append(("body", ""))
                    else:
                        for chunk in wrap_words(expanded, inner_w):
                            lines.append(("body", chunk))

        if not lines:
            lines.append(("meta", "(no additional details)"))
        return lines

    def _render_pending_detail(self, canvas: Canvas, snapshot: NeedsYouSnapshot, *, focused: bool) -> None:
        item = self._sync_live_detail(snapshot)
        if item is None:
            self.return_to_list()
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        bg = theme.surface
        canvas.fill(x, y, w, h, Style(background=bg))

        steps = item.effective_steps()
        step_idx = min(self._detail_step, len(steps) - 1)
        step = steps[step_idx]
        is_approval = item.kind == "approval"
        is_multi = not is_approval and step.multiple and bool(step.options)
        has_options = is_approval or bool(step.options)
        has_text = not is_approval and step.allow_text
        is_plain_note = not is_approval and not step.options and not step.allow_text

        body_sig: tuple[object, ...] = (
            item.id,
            step_idx,
            step.prompt,
            item.source_meta,
            self._detail_confirming_full,
        )
        if body_sig != self._detail_body_sig:
            self._detail_body_sig = body_sig
            self._detail_scope_seen_bottom = False
            self._detail_painted_once = False
            self._detail_prompt_visible = False
            self._detail_prompt_reviewed = 0
            self._detail_seen_options.clear()

        cursor_y = y
        # 1. Top Nav Bar: "← Back" pill + Type badge
        if h >= 3:
            back_lbl = " \u2190 Back "
            back_w = display_width(back_lbl)
            back_hov = (
                self._pointer is not None
                and self._pointer[1] == cursor_y
                and x + 1 <= self._pointer[0] < x + 1 + back_w
            )
            back_bg = theme.surface_alt if back_hov else bg
            canvas.draw_text(
                x + 1,
                cursor_y,
                back_lbl,
                Style(foreground=theme.accent_bright if back_hov else theme.subtle, background=back_bg, bold=back_hov),
                max_width=back_w,
            )
            self._back_hitbox = (cursor_y, x + 1, x + 1 + back_w)

            if self._detail_expired:
                pill_txt, pill_fg = " EXPIRED ", theme.error
            elif is_approval:
                pill_txt, pill_fg = " APPROVAL ", theme.warning
            elif len(steps) > 1:
                pill_txt, pill_fg = f" Q {step_idx + 1}/{len(steps)} ", theme.accent_bright
            elif is_multi:
                pill_txt, pill_fg = " MULTI-SELECT ", theme.accent_bright
            elif step.options:
                pill_txt, pill_fg = " SINGLE ", theme.accent_bright
            elif has_text:
                pill_txt, pill_fg = " TEXT REPLY ", theme.accent
            else:
                pill_txt, pill_fg = " NOTE ", theme.subtle
            pill_w = display_width(pill_txt)
            if w >= back_w + pill_w + 3:
                pill_bg = blend(bg, pill_fg, 0.20)
                canvas.draw_text(
                    x + w - pill_w - 1,
                    cursor_y,
                    pill_txt,
                    Style(foreground=pill_fg, background=pill_bg, bold=True),
                    max_width=pill_w,
                )
            cursor_y += 1
            canvas.draw_text(x, cursor_y, "\u2500" * w, Style(foreground=theme.border, background=bg), max_width=w)
            cursor_y += 1

        footer_rows = self._footer_rows(h)
        footer_top = self.rect.bottom - footer_rows
        inner_w = max(1, w - 3)

        # 2. Title + Source row (with clickable jump-to-session link when session available)
        title_text = _one_line(step.title or item.title) or item.mode_summary()
        title_lines = wrap_words(title_text, inner_w)[:2]
        for tline in title_lines:
            if cursor_y >= footer_top:
                break
            canvas.draw_text(
                x + 2, cursor_y, tline, Style(foreground=theme.text, background=bg, bold=True), max_width=inner_w
            )
            cursor_y += 1

        if cursor_y < footer_top:
            src_right = x + w - 1
            can_jump = bool(self._on_jump_session is not None and (item.session_key or item.session_id))
            if can_jump and w >= 24:
                j_lbl = " \u2197 session "
                j_w = display_width(j_lbl)
                j_x = src_right - j_w
                j_hov = (
                    self._pointer is not None and self._pointer[1] == cursor_y and j_x <= self._pointer[0] < j_x + j_w
                )
                canvas.draw_text(
                    j_x,
                    cursor_y,
                    j_lbl,
                    Style(
                        foreground=theme.accent_bright if j_hov else theme.accent,
                        background=theme.surface_alt if j_hov else bg,
                        bold=j_hov,
                    ),
                    max_width=j_w,
                )
                self._jump_hitbox = (cursor_y, j_x, j_x + j_w)
                src_right = j_x - 1
            src_budget = max(1, src_right - (x + 2))
            src_bits = [part for part in (item.harness_id, item.source_label) if part]
            src_line = " \u00b7 ".join(_one_line(b) for b in src_bits)
            if src_line:
                canvas.draw_text(
                    x + 2,
                    cursor_y,
                    truncate(src_line, src_budget, ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=bg),
                    max_width=src_budget,
                )
            cursor_y += 1

        # Optional status/expired/confirm banner (initial estimate before prompt layout)
        extra_banner: tuple[str, str] | None = None
        if self._detail_expired:
            extra_banner = ("Choice no longer pending \u00b7 Esc back", "error")
        elif self._detail_confirming_full:
            extra_banner = ("Confirm Full access (Shift+F)", "warning")
        elif self._detail_feedback:
            extra_banner = (self._detail_feedback, "error")
        elif snapshot.sending:
            extra_banner = ("Sending response\u2026", "info")
        elif is_approval:
            # Reserve 1 row in case scope overflows; removed below if whole scope fits cleanly.
            extra_banner = ("Scroll scope to bottom to allow (PgDn)", "warning")

        # 3. Compute space needed for bottom action controls (always preserving readable prompt rows)
        if self._detail_expired:
            controls_h = 1 if extra_banner is not None else 0
        else:
            if is_approval:
                opt_count = len(self._approval_choices(item))
            else:
                opt_count = len(step.options)
            fixed_ctrl = 1  # breathing row above options
            if is_multi:
                fixed_ctrl += 2  # spacer + Submit button
            if has_text:
                fixed_ctrl += 2  # spacer + input box
            if is_plain_note:
                fixed_ctrl += 2  # spacer + Mark handled button
            if is_approval and self._detail_confirming_full:
                fixed_ctrl += 1  # clickable Confirm Full access button
            if extra_banner is not None:
                fixed_ctrl += 1
            avail_total = max(0, footer_top - cursor_y)
            min_prompt = min(4, max(1, avail_total - fixed_ctrl - min(opt_count, 3))) if avail_total > 0 else 0
            max_opt_rows = (
                min(opt_count, max(1, avail_total - fixed_ctrl - min_prompt)) if avail_total > fixed_ctrl else 0
            )
            controls_h = fixed_ctrl + max_opt_rows

        # 4. Scrollable Prompt / Scope Box (non-sticky read-all gate recomputed EVERY frame!)
        prompt_top = cursor_y + (1 if footer_top - cursor_y - controls_h >= 5 else 0)
        prompt_h = max(0, footer_top - controls_h - prompt_top)
        box_w = max(1, w - 4)
        prompt_lines = self._detail_prompt_lines(item, step, box_w)
        show_prompt_bar = len(prompt_lines) > prompt_h and prompt_h > 0 and w >= 18
        if show_prompt_bar:
            box_w = max(1, w - 5)
            prompt_lines = self._detail_prompt_lines(item, step, box_w)
        max_p_scroll = max(0, len(prompt_lines) - prompt_h) if prompt_h > 0 else len(prompt_lines)
        self._detail_prompt_scroll = max(0, min(self._detail_prompt_scroll, max_p_scroll))
        self._detail_prompt_total = len(prompt_lines)
        self._detail_prompt_h = prompt_h

        # Non-sticky read-all gate: ONLY open when prompt actually painted its final line and is NOT occluded!
        self._detail_scope_seen_bottom = False
        prompt_rows_painted = 0
        box_bg = theme.surface_alt
        card_x = x + 1
        card_w = max(1, w - 2)
        for offset in range(prompt_h):
            ry = prompt_top + offset
            if ry >= footer_top:
                break
            prompt_rows_painted += 1
            canvas.fill(card_x, ry, card_w, 1, Style(background=box_bg))
            idx = self._detail_prompt_scroll + offset
            if idx < len(prompt_lines):
                line_kind, line_txt = prompt_lines[idx]
            else:
                line_kind, line_txt = "body", ""
            max_line_w = max(1, card_w - (3 if show_prompt_bar else 2))
            if line_kind == "sep":
                canvas.draw_text(
                    card_x + 1,
                    ry,
                    "\u2500" * max_line_w,
                    Style(foreground=theme.border, background=box_bg),
                    max_width=max_line_w,
                )
            elif line_kind == "warn":
                canvas.draw_text(
                    card_x + 1,
                    ry,
                    truncate(line_txt, max_line_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.warning, background=box_bg, bold=True),
                    max_width=max_line_w,
                )
            elif line_kind == "meta":
                canvas.draw_text(
                    card_x + 1,
                    ry,
                    truncate(line_txt, max_line_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=box_bg),
                    max_width=max_line_w,
                )
            else:
                canvas.draw_text(
                    card_x + 1,
                    ry,
                    truncate(line_txt, max_line_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.text if is_approval else theme.subtle, background=box_bg),
                    max_width=max_line_w,
                )
        if show_prompt_bar and prompt_rows_painted > 0:
            bar_x = card_x + card_w - 1
            self._scrollbar_rect = (bar_x, prompt_top, prompt_rows_painted)
            _paint_scrollbar(
                canvas,
                bar_x,
                prompt_top,
                prompt_rows_painted,
                len(prompt_lines),
                self._detail_prompt_scroll,
                theme,
                background=box_bg,
            )

        self._detail_prompt_visible = prompt_rows_painted > 0 and prompt_top < footer_top
        if self._detail_prompt_visible and not self._is_occluded():
            self._detail_prompt_reviewed = max(
                self._detail_prompt_reviewed,
                min(len(prompt_lines), self._detail_prompt_scroll + prompt_rows_painted),
            )
            if (
                len(prompt_lines) > 0
                and self._detail_prompt_reviewed >= len(prompt_lines)
                and self._detail_prompt_scroll >= max_p_scroll
            ):
                self._detail_scope_seen_bottom = True

        # Recompute warning banner after evaluating the true non-sticky gate
        if is_approval and not self._detail_expired and not self._detail_confirming_full:
            if not self._detail_scope_seen_bottom:
                if not self._detail_feedback:
                    extra_banner = ("Scroll scope to bottom to allow (PgDn)", "warning")
            elif extra_banner is not None and extra_banner[0].startswith("Scroll scope"):
                extra_banner = None

        ctrl_y = prompt_top + prompt_rows_painted

        # Optional banner line (inset soft pill, no harsh full-bleed flash)
        if extra_banner is not None and ctrl_y < footer_top:
            b_txt, b_tone = extra_banner
            b_fg = theme.warning if b_tone == "warning" else (theme.error if b_tone == "error" else theme.accent_bright)
            b_bg = blend(bg, b_fg, 0.14)
            canvas.fill(x + 1, ctrl_y, max(1, w - 2), 1, Style(background=b_bg))
            canvas.draw_text(
                x + 2,
                ctrl_y,
                truncate(b_txt, max(1, w - 4), ellipsis=ELLIPSIS),
                Style(foreground=b_fg, background=b_bg, bold=True),
                max_width=max(1, w - 4),
            )
            ctrl_y += 1

        # 5. Interactive Controls (Apple inset selection pills, calm negative space above)
        if not self._detail_expired and ctrl_y < footer_top:
            ctrl_y += 1  # clean breathing row instead of noisy dashed line

            if is_approval:
                choices = self._approval_choices(item)
                self._detail_option_idx = max(0, min(self._detail_option_idx, len(choices) - 1))
                reserve_a = 1 if self._detail_confirming_full else 0
                avail_appr_rows = max(0, footer_top - ctrl_y - reserve_a)
                appr_start = 0
                if avail_appr_rows > 0 and len(choices) > avail_appr_rows:
                    appr_start = max(
                        0, min(self._detail_option_idx - avail_appr_rows + 1, len(choices) - avail_appr_rows)
                    )
                appr_end = min(len(choices), appr_start + avail_appr_rows)
                for idx in range(appr_start, appr_end):
                    if ctrl_y >= footer_top:
                        break
                    act, lbl, tone = choices[idx]
                    is_sel = idx == self._detail_option_idx
                    is_hov = self._pointer is not None and self._pointer[1] == ctrl_y and x <= self._pointer[0] < x + w
                    blocked = act != "deny" and not self._detail_scope_seen_bottom
                    tone_fg = (
                        theme.error
                        if tone == "error"
                        else (
                            theme.addition
                            if tone == "addition"
                            else (theme.warning if tone == "warning" else theme.accent_bright)
                        )
                    )
                    row_bg = (
                        theme.selection
                        if (is_sel and focused)
                        else (theme.surface_alt if is_sel else (blend(bg, theme.surface_alt, 0.60) if is_hov else bg))
                    )
                    canvas.fill(x + 1, ctrl_y, max(1, w - 2), 1, Style(background=row_bg))
                    icon = "\u2715" if act == "deny" else ("\u26a1" if act == "full" else "\u2713")
                    fg = theme.muted if blocked else (tone_fg if is_sel else theme.text)
                    suffix = " (Shift+F)" if (act == "full" and self._detail_confirming_full) else ""
                    canvas.draw_spans(
                        x + 2,
                        ctrl_y,
                        (
                            Span(f"{idx + 1} ", Style(foreground=theme.muted, background=row_bg)),
                            Span(
                                f"{icon} ",
                                Style(foreground=theme.muted if blocked else tone_fg, background=row_bg, bold=is_sel),
                            ),
                            Span(
                                truncate(lbl + suffix, max(1, w - 8), ellipsis=ELLIPSIS),
                                Style(foreground=fg, background=row_bg, bold=is_sel and not blocked),
                            ),
                        ),
                        max_width=max(1, w - 4),
                    )
                    self._option_hitboxes.append((ctrl_y, ctrl_y + 1, idx))
                    self._detail_painted_options.add(idx)
                    ctrl_y += 1

            elif has_options:
                opts = step.options
                self._detail_option_idx = max(0, min(self._detail_option_idx, len(opts) - 1))
                # Reserve rows for text input & submit button below options
                reserve = (2 if has_text else 0) + (2 if is_multi else 0)
                avail_opt_rows = max(1, footer_top - ctrl_y - reserve)
                # Scroll window around selected option if there are many options
                opt_start = 0
                if len(opts) > avail_opt_rows:
                    opt_start = max(0, min(self._detail_option_idx - avail_opt_rows + 1, len(opts) - avail_opt_rows))
                opt_end = min(len(opts), opt_start + avail_opt_rows)
                for idx in range(opt_start, opt_end):
                    if ctrl_y >= footer_top:
                        break
                    is_sel = not self._detail_focus_text and idx == self._detail_option_idx
                    is_hov = self._pointer is not None and self._pointer[1] == ctrl_y and x <= self._pointer[0] < x + w
                    row_bg = (
                        theme.selection
                        if (is_sel and focused)
                        else (theme.surface_alt if is_sel else (blend(bg, theme.surface_alt, 0.60) if is_hov else bg))
                    )
                    canvas.fill(x + 1, ctrl_y, max(1, w - 2), 1, Style(background=row_bg))
                    if is_multi:
                        checked = idx in self._detail_checked
                        mark = "[\u2713]" if checked else "[ ]"
                        mark_fg = theme.addition if checked else (theme.accent_bright if is_sel else theme.muted)
                    else:
                        mark = "\u25cf" if is_sel else "\u25cb"
                        mark_fg = theme.accent_bright if is_sel else theme.muted
                    num_txt = f"{idx + 1}. " if idx < 9 else ""
                    opt_label = _one_line(opts[idx])
                    desc = (
                        _one_line(step.option_descriptions[idx])
                        if idx < len(step.option_descriptions) and step.option_descriptions[idx]
                        else ""
                    )
                    full_opt = f"{opt_label} \u2014 {desc}" if desc and w >= 36 else opt_label
                    lead_w = display_width(mark) + 1 + display_width(num_txt)
                    canvas.draw_spans(
                        x + 2,
                        ctrl_y,
                        (
                            Span(
                                f"{mark} ",
                                Style(
                                    foreground=mark_fg,
                                    background=row_bg,
                                    bold=is_sel or (is_multi and idx in self._detail_checked),
                                ),
                            ),
                            Span(num_txt, Style(foreground=theme.muted, background=row_bg)),
                            Span(
                                truncate(full_opt, max(1, w - 4 - lead_w), ellipsis=ELLIPSIS),
                                Style(
                                    foreground=theme.text
                                    if (is_sel or (is_multi and idx in self._detail_checked))
                                    else theme.subtle,
                                    background=row_bg,
                                    bold=is_sel,
                                ),
                            ),
                        ),
                        max_width=max(1, w - 4),
                    )
                    self._option_hitboxes.append((ctrl_y, ctrl_y + 1, idx))
                    self._detail_painted_options.add(idx)
                    self._detail_seen_options.add(idx)
                    ctrl_y += 1

            if has_text and ctrl_y < footer_top:
                if has_options and ctrl_y + 1 < footer_top:
                    ctrl_y += 1
                input_bg = (
                    blend(theme.surface_alt, theme.accent, 0.16)
                    if (self._detail_focus_text and focused)
                    else theme.surface_alt
                )
                canvas.fill(x + 2, ctrl_y, max(1, w - 4), 1, Style(background=input_bg))
                if self._detail_text:
                    avail_t = max(1, w - 7)
                    caret = "\u258e" if (self._detail_focus_text and focused) else ""
                    before_txt, after_txt = _text_viewport(
                        self._detail_text, self._detail_cursor, max(1, avail_t - (1 if caret else 0))
                    )
                    spans_in: list[Span] = [
                        Span(
                            "\u203a ",
                            Style(
                                foreground=theme.accent_bright if self._detail_focus_text else theme.muted,
                                background=input_bg,
                                bold=True,
                            ),
                        ),
                    ]
                    if before_txt:
                        spans_in.append(Span(before_txt, Style(foreground=theme.text, background=input_bg)))
                    if caret:
                        spans_in.append(
                            Span(caret, Style(foreground=theme.accent_bright, background=input_bg, bold=True))
                        )
                    if after_txt:
                        spans_in.append(Span(after_txt, Style(foreground=theme.text, background=input_bg)))
                    canvas.draw_spans(x + 2, ctrl_y, tuple(spans_in), max_width=max(1, w - 4))
                else:
                    placeholder = "Type reply\u2026" if not has_options else "Custom reply (Tab)\u2026"
                    caret = "\u258e" if (self._detail_focus_text and focused) else ""
                    canvas.draw_spans(
                        x + 2,
                        ctrl_y,
                        (
                            Span(
                                "\u203a ",
                                Style(
                                    foreground=theme.accent_bright if self._detail_focus_text else theme.muted,
                                    background=input_bg,
                                    bold=True,
                                ),
                            ),
                            Span(caret, Style(foreground=theme.accent_bright, background=input_bg, bold=True)),
                            Span(
                                truncate(placeholder, max(1, w - 8), ellipsis=ELLIPSIS),
                                Style(foreground=theme.muted, background=input_bg),
                            ),
                        ),
                        max_width=max(1, w - 4),
                    )
                self._text_input_hitbox = (ctrl_y, x + 2, x + w - 2)
                ctrl_y += 1

            # Primary Submit button for Multi-select or Plain Note
            if (is_multi or is_plain_note) and ctrl_y < footer_top:
                if ctrl_y + 1 < footer_top:
                    ctrl_y += 1
                if is_multi:
                    n_sel = len(self._detail_checked)
                    btn_lbl = f" \u2713 Submit ({n_sel} selected) " if n_sel > 0 else " Select options above "
                    active_btn = n_sel > 0
                else:
                    btn_lbl = " \u2713 Mark handled "
                    active_btn = True
                btn_w = min(max(1, w - 4), display_width(btn_lbl))
                btn_hov = (
                    self._pointer is not None
                    and self._pointer[1] == ctrl_y
                    and x + 2 <= self._pointer[0] < x + 2 + btn_w
                )
                btn_fg = (
                    theme.text if (active_btn and btn_hov) else (theme.accent_bright if active_btn else theme.muted)
                )
                btn_bg = blend(bg, theme.accent, 0.30 if btn_hov else 0.20) if active_btn else theme.surface_alt
                canvas.draw_text(
                    x + 2,
                    ctrl_y,
                    truncate(btn_lbl, btn_w, ellipsis=ELLIPSIS),
                    Style(foreground=btn_fg, background=btn_bg, bold=active_btn),
                    max_width=btn_w,
                )
                if active_btn:
                    self._submit_btn_hitbox = (ctrl_y, x + 2, x + 2 + btn_w)

            # Clickable Confirm Full access button (mouse + keyboard parity!)
            if is_approval and self._detail_confirming_full and ctrl_y < footer_top:
                ready_full = self._detail_scope_seen_bottom and not self._is_occluded()
                btn_lbl = " \u26a1 Confirm Full access (Shift+F) " if ready_full else " Scroll scope to confirm "
                btn_w = min(max(1, w - 4), display_width(btn_lbl))
                btn_hov = (
                    self._pointer is not None
                    and self._pointer[1] == ctrl_y
                    and x + 2 <= self._pointer[0] < x + 2 + btn_w
                )
                btn_fg = theme.text if (ready_full and btn_hov) else (theme.warning if ready_full else theme.muted)
                btn_bg = blend(bg, theme.warning, 0.30 if btn_hov else 0.18) if ready_full else theme.surface_alt
                canvas.draw_text(
                    x + 2,
                    ctrl_y,
                    truncate(btn_lbl, btn_w, ellipsis=ELLIPSIS),
                    Style(foreground=btn_fg, background=btn_bg, bold=ready_full),
                    max_width=btn_w,
                )
                if ready_full:
                    self._confirm_full_hitbox = (ctrl_y, x + 2, x + 2 + btn_w)
                    self._detail_confirm_painted = True

        # 6. Footer hints
        if footer_rows > 0:
            start_y = self.rect.bottom - footer_rows
            if footer_rows >= 3:
                canvas.draw_text(
                    x,
                    start_y,
                    "\u2500" * w,
                    Style(
                        foreground=blend(theme.border, theme.accent, 0.45) if focused else theme.border,
                        background=bg,
                    ),
                    max_width=w,
                )
                content_y, content_rows = start_y + 1, 2
            else:
                content_y, content_rows = start_y, footer_rows

            if self._detail_expired:
                top_h: Sequence[_HintSpec] = [("Esc", "back to list", "accent")]
                bot_h: Sequence[_HintSpec] = []
            elif is_approval:
                if self._detail_confirming_full:
                    top_h = [("Shift+F", "confirm Full", "warning"), ("Esc", "cancel", None)]
                else:
                    top_h = [("\u2191\u2193", "choose", None), ("Enter", "confirm", "warning")]
                bot_h = [("PgDn", "scroll", None), ("Esc", "back", None)]
            elif is_multi:
                top_h = [("Space/1-9", "toggle", "accent"), ("Enter", "submit", "accent")]
                bot_h = ([("Tab", "text", None)] if has_text else []) + [("Esc", "back", None)]
            elif has_options:
                top_h = [("1-9/Enter", "pick", "accent")] + ([("Tab", "text", None)] if has_text else [])
                bot_h = [("\u2191\u2193", "move", None), ("Esc", "back", None)]
            elif has_text:
                top_h = [("Enter", "send", "accent"), ("Esc", "back", None)]
                bot_h = [("PgUp/Dn", "scroll", None)]
            else:
                top_h = [("Enter", "mark handled", "accent"), ("Esc", "back", None)]
                bot_h = [("PgUp/Dn", "scroll", None)]
            _paint_key_hints(canvas, x, content_y, w, theme, top_h, background=bg, focused=focused)
            if content_rows >= 2 and bot_h:
                _paint_key_hints(canvas, x, content_y + 1, w, theme, bot_h, background=bg, focused=focused)

        self._detail_painted_once = self._detail_prompt_visible

    # ── INLINE HISTORY DETAIL VIEW (ZERO EXTRA POPUPS!) ───────────────────────

    def _history_detail_lines(self, rec: HistoryRecord, inner_w: int) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        title_txt = _one_line(rec.title) or "Replied item"
        for chunk in wrap_words(title_txt, inner_w):
            out.append(("title", "", chunk))
        meta_bits: list[str] = []
        if rec.session_title or rec.session_id:
            meta_bits.append(_one_line(rec.session_title or rec.session_id))
        if rec.harness_id:
            meta_bits.append(_one_line(rec.harness_id))
        if rec.workspace:
            meta_bits.append(_one_line(rec.workspace))
        if meta_bits:
            for chunk in wrap_words(" \u00b7 ".join(meta_bits), inner_w):
                out.append(("muted", "", chunk))
        if rec.decided_at is not None:
            ts_str = f"{rec.decided_at.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC"
            out.append(("muted", "", ts_str))
        if rec.request_id:
            out.append(("muted", "", f"Request: {_one_line(rec.request_id)}"))

        out.append(("blank", "", ""))
        out.append(("heading", "YOUR REPLY", rec.outcome))
        ans_text = terminal_safe(rec.answer) or "(no reply text)"
        for raw_line in ans_text.splitlines() or [ans_text]:
            expanded = expand_tabs(raw_line, tab_size=4)
            if not expanded.strip():
                out.append(("reply", "", ""))
            else:
                for chunk in wrap_words(expanded, max(1, inner_w - 3)):
                    out.append(("reply", "", chunk))

        out.append(("blank", "", ""))
        hdr = "COMMAND / SCOPE" if rec.kind == "approval" else ("PROMPT" if rec.kind == "question" else "NOTE")
        out.append(("heading", hdr, "accent"))
        prompt_text = terminal_safe(rec.prompt).strip()
        if prompt_text:
            for raw_line in prompt_text.splitlines():
                expanded = expand_tabs(raw_line, tab_size=4)
                if not expanded.strip():
                    out.append(("blank", "", ""))
                else:
                    for chunk in wrap_words(expanded, max(1, inner_w - 1)):
                        out.append(("body", "", chunk))
        else:
            out.append(("muted", "", "(no additional prompt saved)"))
        return out

    def _render_history_detail(self, canvas: Canvas, *, focused: bool) -> None:
        rec = self._history_record
        if rec is None:
            self.return_to_list()
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        bg = theme.surface
        canvas.fill(x, y, w, h, Style(background=bg))

        glyph, outcome_fg, pill_text = _outcome_visual(theme, rec.outcome, rec.kind)
        cursor_y = y
        if h >= 3:
            back_lbl = " \u2190 History "
            back_w = display_width(back_lbl)
            back_hov = (
                self._pointer is not None
                and self._pointer[1] == cursor_y
                and x + 1 <= self._pointer[0] < x + 1 + back_w
            )
            canvas.draw_text(
                x + 1,
                cursor_y,
                back_lbl,
                Style(
                    foreground=theme.accent_bright if back_hov else theme.subtle,
                    background=theme.surface_alt if back_hov else bg,
                    bold=back_hov,
                ),
                max_width=back_w,
            )
            self._back_hitbox = (cursor_y, x + 1, x + 1 + back_w)

            pill = f" {glyph} {pill_text} "
            pill_w = display_width(pill)
            right_edge = x + w - 1
            if w >= back_w + pill_w + 3:
                canvas.draw_text(
                    right_edge - pill_w,
                    cursor_y,
                    pill,
                    Style(foreground=outcome_fg, background=blend(bg, outcome_fg, 0.20), bold=True),
                    max_width=pill_w,
                )
                right_edge -= pill_w + 1
            if rec.session_id and self._on_jump_session is not None:
                j_lbl = " \u2197 session "
                j_w = display_width(j_lbl)
                if right_edge - j_w >= x + 1 + back_w + 1:
                    j_x = right_edge - j_w
                    j_hov = (
                        self._pointer is not None
                        and self._pointer[1] == cursor_y
                        and j_x <= self._pointer[0] < j_x + j_w
                    )
                    canvas.draw_text(
                        j_x,
                        cursor_y,
                        j_lbl,
                        Style(
                            foreground=theme.accent_bright if j_hov else theme.accent,
                            background=theme.surface_alt if j_hov else bg,
                            bold=j_hov,
                        ),
                        max_width=j_w,
                    )
                    self._jump_hitbox = (cursor_y, j_x, j_x + j_w)
            cursor_y += 1
            canvas.draw_text(x, cursor_y, "\u2500" * w, Style(foreground=theme.border, background=bg), max_width=w)
            cursor_y += 1

        footer_rows = self._footer_rows(h)
        footer_top = self.rect.bottom - footer_rows
        body_top = cursor_y + (1 if footer_top - cursor_y >= 5 else 0)
        body_h = max(0, footer_top - body_top)

        inner_w = max(1, w - 4)
        lines = self._history_detail_lines(rec, inner_w)
        show_bar = len(lines) > body_h and body_h > 0 and w >= 18
        if show_bar:
            inner_w = max(1, w - 5)
            lines = self._history_detail_lines(rec, inner_w)
        max_scroll = max(0, len(lines) - body_h)
        self._history_detail_scroll = max(0, min(self._history_detail_scroll, max_scroll))
        self._history_detail_total = len(lines)
        self._history_detail_h = body_h

        cx = x + 2
        for offset in range(body_h):
            idx = self._history_detail_scroll + offset
            if idx >= len(lines):
                break
            ry = body_top + offset
            kind, label, text = lines[idx]
            if kind == "blank":
                continue
            if kind == "title":
                canvas.draw_text(
                    cx, ry, text, Style(foreground=theme.text, background=bg, bold=True), max_width=inner_w
                )
            elif kind == "muted":
                canvas.draw_text(cx, ry, text, Style(foreground=theme.muted, background=bg), max_width=inner_w)
            elif kind == "heading":
                if text == rec.outcome:
                    h_fg = outcome_fg
                elif text == "accent":
                    h_fg = theme.accent
                else:
                    h_fg = theme.muted
                canvas.draw_text(
                    cx,
                    ry,
                    truncate(label, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=h_fg, background=bg, bold=True),
                    max_width=inner_w,
                )
            elif kind == "reply":
                r_bg = blend(bg, outcome_fg, 0.14)
                card_x = x + 1
                card_w = max(1, w - (3 if show_bar else 2))
                canvas.fill(card_x, ry, card_w, 1, Style(background=r_bg))
                canvas.draw_text(
                    card_x + 1,
                    ry,
                    truncate(text, max(1, card_w - 2), ellipsis=ELLIPSIS),
                    Style(foreground=theme.text, background=r_bg, bold=True),
                    max_width=max(1, card_w - 2),
                )
            else:
                canvas.draw_text(cx, ry, text, Style(foreground=theme.subtle, background=bg), max_width=max(1, inner_w))

        if show_bar:
            bar_x = x + w - 1
            self._scrollbar_rect = (bar_x, body_top, body_h)
            _paint_scrollbar(
                canvas, bar_x, body_top, body_h, len(lines), self._history_detail_scroll, theme, background=bg
            )

        if footer_rows > 0:
            start_y = self.rect.bottom - footer_rows
            if footer_rows >= 3:
                canvas.draw_text(
                    x,
                    start_y,
                    "\u2500" * w,
                    Style(
                        foreground=blend(theme.border, theme.accent, 0.45) if focused else theme.border,
                        background=bg,
                    ),
                    max_width=w,
                )
                content_y, content_rows = start_y + 1, 2
            else:
                content_y, content_rows = start_y, footer_rows
            top_h: list[_HintSpec] = [("\u2191\u2193", "scroll", None)]
            if rec.session_id and self._on_jump_session is not None:
                top_h.append(("g", "session", "accent"))
            top_h.append(("Esc", "back", None))
            _paint_key_hints(
                canvas, x, content_y, w, theme, top_h, background=bg, focused=focused, right_note="read-only"
            )
            if content_rows >= 2:
                _paint_key_hints(
                    canvas, x, content_y + 1, w, theme, [("[ ]", "size", None)], background=bg, focused=focused
                )

    # ── SUBMISSION HELPERS ────────────────────────────────────────────────────

    def _finish_submission(self, submission: InlineSubmission) -> None:
        if self._detail_expired:
            return
        accepted = self._on_submit_inline(submission)
        if accepted:
            self.return_to_list()
            return
        snap = self._snapshot_provider()
        self._detail_feedback = snap.status_message or "Action could not be completed."
        self.invalidate()

    def _submit_current_step(self, *, force_option: int | None = None, confirm_full: bool = False) -> None:
        item = self._detail_item
        if item is None or self._detail_expired or not self._detail_painted_once or not self._detail_prompt_visible:
            return
        snapshot = self._snapshot_provider()
        if snapshot.sending:
            return
        if not any(it.id == item.id for it in snapshot.pending):
            self._detail_expired = True
            self.invalidate()
            return

        if item.kind == "approval":
            choices = self._approval_choices(item)
            idx = force_option if force_option is not None else self._detail_option_idx
            if not (0 <= idx < len(choices)):
                return
            action = choices[idx][0]
            # Never submit an approval choice that was not actually painted in the current frame!
            if idx not in self._detail_painted_options:
                return
            if action != "deny":
                if self._is_occluded():
                    return
                if not self._detail_scope_seen_bottom:
                    self._detail_feedback = "Scroll scope to bottom before allowing."
                    self.invalidate()
                    return
            if action == "full":
                if not confirm_full:
                    self._detail_option_idx = idx
                    self._detail_confirming_full = True
                    self._detail_prompt_scroll = 0
                    self._detail_prompt_reviewed = 0
                    self._detail_scope_seen_bottom = False
                    self._detail_painted_once = False
                    self._detail_confirm_painted = False
                    self._detail_feedback = ""
                    self.invalidate()
                    return
                if not self._detail_confirm_painted:
                    return
            self._detail_confirming_full = False
            self._finish_submission(InlineSubmission(item=item, action=action))  # type: ignore[arg-type]
            return

        steps = item.effective_steps()
        step = steps[min(self._detail_step, len(steps) - 1)]
        is_multi = step.multiple and bool(step.options)
        is_batch = len(steps) > 1

        # Text submission (when focused on text input or text-only question)
        if step.allow_text and (self._detail_focus_text or not step.options):
            if not self._detail_text.strip():
                self._detail_feedback = "Enter a nonblank reply."
                self.invalidate()
                return
            if is_batch:
                self._advance_batch(item, self._detail_text)
            else:
                self._finish_submission(InlineSubmission(item=item, action="text", text=self._detail_text))
            return

        # Plain note without options
        if not step.options:
            self._finish_submission(InlineSubmission(item=item, action="handle"))
            return

        # Multi-select options
        if is_multi:
            if not self._detail_checked:
                self._detail_feedback = "Check at least one option."
                self.invalidate()
                return
            if not self._detail_checked.issubset(self._detail_seen_options):
                self._detail_feedback = "Scroll to review selected options before submitting."
                self.invalidate()
                return
            picked = tuple(sorted(self._detail_checked))
            if is_batch:
                self._advance_batch(item, picked)
            else:
                self._finish_submission(InlineSubmission(item=item, action="multiple", option_indices=picked))
            return

        # Single-select option (must have been painted in the current frame!)
        idx = force_option if force_option is not None else self._detail_option_idx
        if not (0 <= idx < len(step.options)) or idx not in self._detail_painted_options:
            return
        if is_batch:
            self._advance_batch(item, (idx,))
        else:
            self._finish_submission(InlineSubmission(item=item, action="option", option_index=idx))

    def _advance_batch(self, item: NeedsYouItem, answer: tuple[int, ...] | str) -> None:
        self._detail_batch_answers[self._detail_step :] = [answer]
        steps = item.effective_steps()
        if len(self._detail_batch_answers) >= len(steps):
            self._finish_submission(
                InlineSubmission(item=item, action="batch", batch_answers=tuple(self._detail_batch_answers))
            )
            return
        self._detail_step = len(self._detail_batch_answers)
        self._reset_step_controls(item, step_index=self._detail_step)
        self.invalidate()

    # ── EVENTS ────────────────────────────────────────────────────────────────

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
        if isinstance(event, PasteEvent):
            return self._handle_paste(event, host)
        if isinstance(event, (KeyEvent, TextEvent)):
            return self._handle_key(event, host)
        return False

    def _handle_paste(self, event: PasteEvent, host: Host) -> bool:
        if self._view != "pending_detail" or self._detail_item is None or self._detail_expired:
            return False
        step = self._detail_item.effective_steps()[min(self._detail_step, len(self._detail_item.effective_steps()) - 1)]
        if not step.allow_text or self._detail_item.kind == "approval":
            return False
        cleaned = _sanitize_paste_text(event.text)
        remaining = max(0, _MAX_INLINE_ANSWER - len(self._detail_text))
        truncated = len(cleaned) > remaining
        piece = cleaned[:remaining]
        self._detail_focus_text = True
        if piece:
            self._detail_text = (
                self._detail_text[: self._detail_cursor] + piece + self._detail_text[self._detail_cursor :]
            )
            self._detail_cursor += len(piece)
        self._detail_feedback = f"Reply capped at {_MAX_INLINE_ANSWER} characters." if truncated else ""
        host.invalidate()
        return True

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        inside = self.rect.contains(event.x, event.y)
        if self._scrollbar_grab is not None:
            if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                self._scrollbar_grab = None
                return True
            if event.action is MouseAction.MOVE and self._scrollbar_rect is not None:
                _, top_y, body_h = self._scrollbar_rect
                if self._view == "pending_detail":
                    total, cur = self._detail_prompt_total, self._detail_prompt_scroll
                elif self._view == "history_detail":
                    total, cur = self._history_detail_total, self._history_detail_scroll
                else:
                    total, cur = self._total_rows, self._scroll_top.get(self._active_tab, 0)
                _, thumb_h = _scrollbar_thumb(body_h, total, cur)
                travel = max(1, body_h - thumb_h)
                rel = max(0, min(travel, event.y - top_y - self._scrollbar_grab))
                max_s = max(0, total - body_h)
                new_s = round(rel * max_s / travel)
                if self._view == "pending_detail":
                    if self._detail_item is not None and self._detail_item.kind == "approval":
                        new_s = min(new_s, self._approval_scroll_ceiling(max_s))
                    self._detail_prompt_scroll = new_s
                    self._detail_scope_seen_bottom = False
                elif self._view == "history_detail":
                    self._history_detail_scroll = new_s
                else:
                    self._follow_selection = False
                    self._scroll_top[self._active_tab] = new_s
                host.invalidate()
                return True

        if event.action is MouseAction.MOVE:
            prev = self._pointer
            self._pointer = (event.x, event.y) if inside else None
            self._set_cursor("pointer" if (inside and self._pointer_over_interactive(event.x, event.y)) else None, host)
            if prev != self._pointer:
                host.invalidate()
            return False

        if not inside:
            return False

        if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
            delta = -2 if event.action is MouseAction.SCROLL_UP else 2
            if self._view == "pending_detail":
                if not self._detail_painted_once or self._detail_prompt_h <= 0:
                    return True
                max_p = max(0, self._detail_prompt_total - self._detail_prompt_h)
                new_s = max(0, min(max_p, self._detail_prompt_scroll + delta))
                if delta > 0 and self._detail_item is not None and self._detail_item.kind == "approval":
                    new_s = min(new_s, self._approval_scroll_ceiling(max_p))
                self._detail_prompt_scroll = new_s
                self._detail_scope_seen_bottom = False
                host.invalidate()
                return True
            if self._view == "history_detail":
                max_h = max(0, self._history_detail_total - self._history_detail_h)
                self._history_detail_scroll = max(0, min(max_h, self._history_detail_scroll + delta))
                host.invalidate()
                return True
            max_s = max(0, self._total_rows - self._body_h)
            cur = self._scroll_top.get(self._active_tab, 0)
            self._follow_selection = False
            self._scroll_top[self._active_tab] = max(0, min(max_s, cur + delta))
            host.invalidate()
            return True

        if event.action is MouseAction.DOWN and event.button in (0, 1):
            host.focus(self)
            # Scrollbar click/grab
            if self._scrollbar_rect is not None:
                bar_x, top_y, body_h = self._scrollbar_rect
                if event.x >= bar_x - 1 and top_y <= event.y < top_y + body_h:
                    if self._view == "pending_detail":
                        total, cur = self._detail_prompt_total, self._detail_prompt_scroll
                    elif self._view == "history_detail":
                        total, cur = self._history_detail_total, self._history_detail_scroll
                    else:
                        total, cur = self._total_rows, self._scroll_top.get(self._active_tab, 0)
                    thumb_y, thumb_h = _scrollbar_thumb(body_h, total, cur)
                    rel = event.y - top_y
                    if thumb_y <= rel < thumb_y + thumb_h:
                        self._scrollbar_grab = rel - thumb_y
                    else:
                        travel = max(1, body_h - thumb_h)
                        new_s = round(max(0, min(travel, rel - thumb_h // 2)) * max(0, total - body_h) / travel)
                        if self._view == "pending_detail":
                            if self._detail_item is not None and self._detail_item.kind == "approval":
                                max_p = max(0, total - body_h)
                                new_s = min(new_s, self._approval_scroll_ceiling(max_p))
                            self._detail_prompt_scroll = new_s
                            self._detail_scope_seen_bottom = False
                        elif self._view == "history_detail":
                            self._history_detail_scroll = new_s
                        else:
                            self._follow_selection = False
                            self._scroll_top[self._active_tab] = new_s
                    host.invalidate()
                    return True

            # Back pill click
            if self._back_hitbox is not None:
                by, x0, x1 = self._back_hitbox
                if event.y == by and x0 <= event.x < x1:
                    self.return_to_list()
                    host.invalidate()
                    return True

            # Jump to session click (works in both pending detail and history detail!)
            if self._jump_hitbox is not None and self._on_jump_session is not None:
                jy, x0, x1 = self._jump_hitbox
                if event.y == jy and x0 <= event.x < x1:
                    target: str | None = None
                    if self._view == "pending_detail" and self._detail_item is not None:
                        target = self._detail_item.session_key or self._detail_item.session_id
                    elif self._view == "history_detail" and self._history_record is not None:
                        target = self._history_record.session_id or None
                    if target:
                        self._on_jump_session(target)
                        host.invalidate()
                        return True

            # Pending detail interactions
            if self._view == "pending_detail" and self._detail_item is not None and not self._detail_expired:
                if self._confirm_full_hitbox is not None:
                    cy, x0, x1 = self._confirm_full_hitbox
                    if event.y == cy and x0 <= event.x < x1:
                        self._submit_current_step(confirm_full=True)
                        host.invalidate()
                        return True
                if self._text_input_hitbox is not None:
                    ty, x0, x1 = self._text_input_hitbox
                    if event.y == ty and x0 <= event.x < x1:
                        self._detail_focus_text = True
                        self._detail_feedback = ""
                        host.invalidate()
                        return True
                if self._submit_btn_hitbox is not None:
                    sy, x0, x1 = self._submit_btn_hitbox
                    if event.y == sy and x0 <= event.x < x1:
                        self._detail_focus_text = False
                        self._submit_current_step()
                        host.invalidate()
                        return True
                for y0, y1, opt_idx in self._option_hitboxes:
                    if y0 <= event.y < y1:
                        self._detail_focus_text = False
                        was_confirming_same = (
                            self._detail_item.kind == "approval"
                            and self._detail_confirming_full
                            and opt_idx == self._detail_option_idx
                        )
                        self._detail_option_idx = opt_idx
                        self._detail_feedback = ""
                        step = self._detail_item.effective_steps()[
                            min(self._detail_step, len(self._detail_item.effective_steps()) - 1)
                        ]
                        if self._detail_item.kind != "approval" and step.multiple:
                            if opt_idx in self._detail_checked:
                                self._detail_checked.remove(opt_idx)
                            else:
                                self._detail_checked.add(opt_idx)
                        else:
                            if not was_confirming_same:
                                self._detail_confirming_full = False
                            self._submit_current_step(force_option=opt_idx, confirm_full=was_confirming_same)
                        host.invalidate()
                        return True
                host.invalidate()
                return True

            # List view interactions
            for ty, x0, x1, tab in self._tab_hitboxes:
                if event.y == ty and x0 <= event.x < x1:
                    self.set_tab(tab)
                    host.invalidate()
                    return True
            for fy, x0, x1, flt in self._filter_hitboxes:
                if event.y == fy and x0 <= event.x < x1:
                    self.set_filter(flt)
                    host.invalidate()
                    return True
            if self._empty_cta_hitbox is not None:
                ey, x0, x1 = self._empty_cta_hitbox
                if event.y == ey and x0 <= event.x < x1:
                    self.set_tab("history")
                    host.invalidate()
                    return True
            for y0, y1, entry_id, tab in self._card_hitboxes:
                if y0 <= event.y < y1:
                    self._selected_id[tab] = entry_id
                    self._follow_selection = True
                    snap = self._snapshot_provider()
                    if tab == "pending":
                        found_p = next((it for it in snap.pending if it.id == entry_id), None)
                        if found_p is not None:
                            self.open_pending_item(found_p)
                    else:
                        found_h = next((rec for rec in self._filtered_history(snap) if rec.id == entry_id), None)
                        if found_h is not None:
                            self.open_history_record(found_h)
                    host.invalidate()
                    return True
            host.invalidate()
            return True
        return False

    def _handle_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        if self._view == "pending_detail":
            return self._handle_pending_detail_key(event, host)
        if self._view == "history_detail":
            return self._handle_history_detail_key(event, host)
        return self._handle_list_key(event, host)

    def _handle_list_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        key = event_key(event)
        if key in ("tab", "backtab"):
            self.set_tab("history" if self._active_tab == "pending" else "pending")
            host.invalidate()
            return True
        if key in ("left", "h", "1"):
            self.set_tab("pending")
            host.invalidate()
            return True
        if key in ("right", "l", "2"):
            self.set_tab("history")
            host.invalidate()
            return True
        if key in ("up", "k", "down", "j", "page_up", "page_down", "home", "end"):
            snap = self._snapshot_provider()
            seq: Sequence[NeedsYouItem | HistoryRecord] = (
                snap.pending if self._active_tab == "pending" else self._filtered_history(snap)
            )
            if not seq:
                return True
            cur_id = self._selected_id.get(self._active_tab)
            cur_idx = next((i for i, it in enumerate(seq) if it.id == cur_id), 0)
            if key in ("up", "k"):
                new_idx = max(0, cur_idx - 1)
            elif key in ("down", "j"):
                new_idx = min(len(seq) - 1, cur_idx + 1)
            elif key == "page_up":
                new_idx = max(0, cur_idx - max(1, self._body_h // 3))
            elif key == "page_down":
                new_idx = min(len(seq) - 1, cur_idx + max(1, self._body_h // 3))
            elif key == "home":
                new_idx = 0
            else:
                new_idx = len(seq) - 1
            self._selected_id[self._active_tab] = seq[new_idx].id
            self._follow_selection = True
            host.invalidate()
            return True
        if key == "f" and self._active_tab == "history":
            idx = _HISTORY_FILTERS.index(self._history_filter)
            self.set_filter(_HISTORY_FILTERS[(idx + 1) % len(_HISTORY_FILTERS)])
            host.invalidate()
            return True
        if key == "r":
            if self._on_refresh is not None:
                self._on_refresh()
            host.invalidate()
            return True
        if key == "enter":
            snap = self._snapshot_provider()
            if self._active_tab == "pending":
                cur_id = self._selected_id.get("pending")
                found_p = next(
                    (it for it in snap.pending if it.id == cur_id), snap.pending[0] if snap.pending else None
                )
                if found_p is not None:
                    self.open_pending_item(found_p)
                else:
                    self.set_tab("history")
            else:
                filtered = self._filtered_history(snap)
                cur_id = self._selected_id.get("history")
                found_h = next((rec for rec in filtered if rec.id == cur_id), filtered[0] if filtered else None)
                if found_h is not None:
                    self.open_history_record(found_h)
            host.invalidate()
            return True
        if key == "g" and self._on_jump_session is not None:
            snap = self._snapshot_provider()
            if self._active_tab == "pending":
                cur_id = self._selected_id.get("pending")
                found_p = next((it for it in snap.pending if it.id == cur_id), None)
                if found_p is not None and (target := found_p.session_key or found_p.session_id):
                    self._on_jump_session(target)
                    host.invalidate()
                    return True
            else:
                filtered = self._filtered_history(snap)
                cur_id = self._selected_id.get("history")
                found_h = next((rec for rec in filtered if rec.id == cur_id), None)
                if found_h is not None and found_h.session_id:
                    self._on_jump_session(found_h.session_id)
                    host.invalidate()
                    return True
        if key == "escape" and self._on_close is not None:
            self._on_close()
            return True
        return False

    def _handle_pending_detail_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        item = self._detail_item
        if item is None:
            self.return_to_list()
            return True
        key = event_key(event)

        if key == "escape":
            if self._detail_confirming_full:
                self._detail_confirming_full = False
                host.invalidate()
                return True
            step = item.effective_steps()[min(self._detail_step, len(item.effective_steps()) - 1)]
            if self._detail_focus_text and step.options:
                self._detail_focus_text = False
                host.invalidate()
                return True
            if self._detail_step > 0 and self._detail_batch_answers:
                del self._detail_batch_answers[self._detail_step - 1 :]
                self._detail_step -= 1
                self._reset_step_controls(item, step_index=self._detail_step)
                host.invalidate()
                return True
            self.return_to_list()
            host.invalidate()
            return True

        if key == "ctrl_c":
            self.return_to_list()
            host.invalidate()
            return True

        # Prompt scrolling works from anywhere once the first frame has painted
        if key in ("page_up", "page_down"):
            if not self._detail_painted_once or self._detail_prompt_h <= 0:
                return True
            if key == "page_down" and item.kind == "approval" and isinstance(event, KeyEvent) and event.repeat:
                return True
            max_p = max(0, self._detail_prompt_total - self._detail_prompt_h)
            step_rows = max(1, self._detail_prompt_h - 1)
            delta = -step_rows if key == "page_up" else step_rows
            new_s = max(0, min(max_p, self._detail_prompt_scroll + delta))
            if key == "page_down" and item.kind == "approval":
                # Never allow queued non-repeat PageDown bursts to jump past rows that were never painted!
                new_s = min(new_s, self._approval_scroll_ceiling(max_p))
            self._detail_prompt_scroll = new_s
            self._detail_scope_seen_bottom = False
            host.invalidate()
            return True

        if self._detail_expired:
            return True

        step = item.effective_steps()[min(self._detail_step, len(item.effective_steps()) - 1)]
        is_approval = item.kind == "approval"
        is_multi = not is_approval and step.multiple and bool(step.options)
        has_options = is_approval or bool(step.options)
        has_text = not is_approval and step.allow_text

        # Shift+F confirms Full access when in confirmation state
        if is_approval and self._detail_confirming_full:
            is_shift_f = (
                key == "shift_f"
                or (isinstance(event, TextEvent) and event.text == "F")
                or (isinstance(event, KeyEvent) and event.key == "F")
            )
            if is_shift_f:
                self._submit_current_step(confirm_full=True)
                host.invalidate()
                return True

        # Tab switches between options and custom text input
        if key in ("tab", "backtab") and has_text and has_options:
            self._detail_focus_text = not self._detail_focus_text
            self._detail_feedback = ""
            host.invalidate()
            return True

        # Text input mode
        if self._detail_focus_text and has_text:
            if key == "enter":
                if isinstance(event, KeyEvent) and event.repeat:
                    return True
                self._submit_current_step()
                host.invalidate()
                return True
            if key == "backspace":
                if self._detail_cursor > 0:
                    self._detail_text = (
                        self._detail_text[: self._detail_cursor - 1] + self._detail_text[self._detail_cursor :]
                    )
                    self._detail_cursor -= 1
                    self._detail_feedback = ""
                    host.invalidate()
                return True
            if key == "delete":
                if self._detail_cursor < len(self._detail_text):
                    self._detail_text = (
                        self._detail_text[: self._detail_cursor] + self._detail_text[self._detail_cursor + 1 :]
                    )
                    host.invalidate()
                return True
            if key == "left":
                self._detail_cursor = max(0, self._detail_cursor - 1)
                host.invalidate()
                return True
            if key == "right":
                self._detail_cursor = min(len(self._detail_text), self._detail_cursor + 1)
                host.invalidate()
                return True
            if key in ("home", "ctrl_a"):
                self._detail_cursor = 0
                host.invalidate()
                return True
            if key in ("end", "ctrl_e"):
                self._detail_cursor = len(self._detail_text)
                host.invalidate()
                return True
            if key == "ctrl_u":
                self._detail_text = self._detail_text[self._detail_cursor :]
                self._detail_cursor = 0
                host.invalidate()
                return True
            if key == "ctrl_w":
                head = self._detail_text[: self._detail_cursor].rstrip()
                cut = head.rfind(" ") + 1 if " " in head else 0
                self._detail_text = self._detail_text[:cut] + self._detail_text[self._detail_cursor :]
                self._detail_cursor = cut
                host.invalidate()
                return True
            if isinstance(event, TextEvent) and event.text and event.text.isprintable():
                remaining = max(0, _MAX_INLINE_ANSWER - len(self._detail_text))
                if remaining > 0:
                    piece = event.text[:remaining]
                    self._detail_text = (
                        self._detail_text[: self._detail_cursor] + piece + self._detail_text[self._detail_cursor :]
                    )
                    self._detail_cursor += len(piece)
                    self._detail_feedback = ""
                else:
                    self._detail_feedback = f"Reply capped at {_MAX_INLINE_ANSWER} characters."
                host.invalidate()
                return True
            return True

        # Options navigation / toggle / submit
        if has_options:
            total_opts = len(self._approval_choices(item)) if is_approval else len(step.options)
            if key in ("up", "k"):
                self._detail_option_idx = max(0, self._detail_option_idx - 1)
                self._detail_confirming_full = False
                self._detail_feedback = ""
                host.invalidate()
                return True
            if key in ("down", "j"):
                self._detail_option_idx = min(total_opts - 1, self._detail_option_idx + 1)
                self._detail_confirming_full = False
                self._detail_feedback = ""
                host.invalidate()
                return True
            is_space = key == "space" or (isinstance(event, TextEvent) and event.text == " ")
            if is_multi and is_space:
                if self._detail_option_idx in self._detail_checked:
                    self._detail_checked.remove(self._detail_option_idx)
                else:
                    self._detail_checked.add(self._detail_option_idx)
                self._detail_feedback = ""
                host.invalidate()
                return True
            # Number quick-keys 1-9
            digit = event.text if isinstance(event, TextEvent) else (key if key and len(key) == 1 else "")
            if digit and "1" <= digit <= "9":
                num_idx = int(digit) - 1
                if num_idx < total_opts:
                    self._detail_option_idx = num_idx
                    self._detail_confirming_full = False
                    self._detail_feedback = ""
                    if is_multi:
                        if num_idx in self._detail_checked:
                            self._detail_checked.remove(num_idx)
                        else:
                            self._detail_checked.add(num_idx)
                    elif not is_approval:
                        self._submit_current_step(force_option=num_idx)
                    host.invalidate()
                    return True
        else:
            # No options (plain note): ↑↓ scroll the note body
            if key in ("up", "k"):
                self._detail_prompt_scroll = max(0, self._detail_prompt_scroll - 1)
                host.invalidate()
                return True
            if key in ("down", "j"):
                max_p = max(0, self._detail_prompt_total - self._detail_prompt_h)
                self._detail_prompt_scroll = min(max_p, self._detail_prompt_scroll + 1)
                host.invalidate()
                return True

        if key == "enter":
            if isinstance(event, KeyEvent) and event.repeat:
                return True
            self._submit_current_step()
            host.invalidate()
            return True

        if key == "g" and self._on_jump_session is not None and (target := item.session_key or item.session_id):
            self._on_jump_session(target)
            host.invalidate()
            return True

        return False

    def _handle_history_detail_key(self, event: KeyEvent | TextEvent, host: Host) -> bool:
        key = event_key(event)
        if key in ("escape", "left", "h", "q"):
            self.return_to_list()
            host.invalidate()
            return True
        max_h = max(0, self._history_detail_total - self._history_detail_h)
        if key in ("up", "k"):
            self._history_detail_scroll = max(0, self._history_detail_scroll - 1)
            host.invalidate()
            return True
        if key in ("down", "j"):
            self._history_detail_scroll = min(max_h, self._history_detail_scroll + 1)
            host.invalidate()
            return True
        if key == "page_up":
            self._history_detail_scroll = max(0, self._history_detail_scroll - max(1, self._history_detail_h - 1))
            host.invalidate()
            return True
        if key == "page_down":
            self._history_detail_scroll = min(max_h, self._history_detail_scroll + max(1, self._history_detail_h - 1))
            host.invalidate()
            return True
        if key == "home":
            self._history_detail_scroll = 0
            host.invalidate()
            return True
        if key == "end":
            self._history_detail_scroll = max_h
            host.invalidate()
            return True
        if (
            key == "g"
            and self._history_record is not None
            and self._history_record.session_id
            and self._on_jump_session is not None
        ):
            self._on_jump_session(self._history_record.session_id)
            host.invalidate()
            return True
        return False
