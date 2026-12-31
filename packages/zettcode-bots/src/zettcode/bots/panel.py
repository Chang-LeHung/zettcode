"""Interactive right-sidebar ``BotTasksPanel`` showing a Bot's stored worktree tasks and live worker details."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.sdk.bot_runner import BotCoordinator, WorkerTranscript, read_worker_transcript
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.sdk.types import DaemonInfo
from zettcode.session_mode import MODE_BOT

if TYPE_CHECKING:
    from zettcode.im.bindings import BindingRuntimeStatus, BindingsStore, ChannelBinding
from zettcode.tui import (
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Size,
    Span,
    Style,
    TextEvent,
    Theme,
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, expand_tabs, truncate, wrap_columns, wrap_words

from .runtime import get_bot_coordinator
from .task_info import find_daemon, latest_assistant_reply

__all__ = [
    "BotTaskDetailWidget",
    "BotTasksPanel",
    "BotTasksWidget",
]

logger = logging.getLogger(__name__)

_HintSpec = tuple[str, str, str | None]  # (key, label, optional tone: "error" | "accent" | "muted" | None)


def _permission_color(theme: Theme, permission: str) -> str:
    if permission in ("full", "auto"):
        return theme.warning
    if permission in ("safe", "read-only"):
        return theme.addition
    if permission == "deny":
        return theme.error
    return theme.accent_bright


def _status_color(theme: Theme, status: str) -> str:
    if status == "running":
        return theme.accent_bright
    if status == "completed":
        return theme.addition
    if status == "failed":
        return theme.error
    return theme.muted


def _permission_tone(permission: str) -> str:
    if permission in ("full", "auto"):
        return "warning"
    if permission in ("safe", "read-only"):
        return "addition"
    if permission == "deny":
        return "error"
    return "accent"


def _status_tone(status: str) -> str:
    if status in ("running", "working"):
        return "accent"
    if status == "completed":
        return "addition"
    if status in ("failed", "dead"):
        return "error"
    return "muted"


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes}m {rem:02d}s" if rem else f"{minutes}m"
    if total < 86_400:
        hours, rem = divmod(total, 3600)
        minutes = rem // 60
        return f"{hours}h {minutes:02d}m" if minutes else f"{hours}h"
    days, rem = divmod(total, 86_400)
    hours = rem // 3600
    return f"{days}d {hours}h" if hours else f"{days}d"


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def _sanitize_log_lines(raw_log: str) -> list[str]:
    """Normalize CRLF/carriage-return progress lines and strip ANSI escape sequences."""
    if not raw_log.strip():
        return []
    cleaned: list[str] = []
    for raw_line in raw_log.replace("\r\n", "\n").split("\n"):
        if "\r" in raw_line:
            parts = [part for part in raw_line.split("\r") if part]
            raw_line = parts[-1] if parts else ""
        cleaned.append(_ANSI_ESCAPE_RE.sub("", raw_line))
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return cleaned


def _clamp_wrapped_lines(wrapped: Sequence[str], max_lines: int, width: int) -> tuple[list[str], bool]:
    """Clamp already-wrapped lines to ``max_lines`` with an ellipsis, avoiding spurious spaces inside CJK/paths."""
    if not wrapped:
        return [""], False
    if len(wrapped) <= max_lines:
        return list(wrapped), False
    kept = list(wrapped[: max_lines - 1])
    last = wrapped[max_lines - 1].rstrip()
    ell_w = display_width(ELLIPSIS)
    if display_width(last) + ell_w <= width:
        tail = last + ELLIPSIS
    else:
        tail = truncate(last, max(1, width - ell_w), ellipsis="") + ELLIPSIS
    return [*kept, tail], True


def _is_upper_key(event: AnyEvent, char: str) -> bool:
    """Match an uppercase shortcut whether delivered as Shift+key, TextEvent(char), or KeyEvent(char)."""
    key = event_key(event)
    if key == f"shift_{char.lower()}":
        return True
    if isinstance(event, TextEvent) and event.text == char:
        return True
    if isinstance(event, KeyEvent) and event.key == char:
        return True
    return False


def _is_preformatted_line(raw: str) -> bool:
    """Detect structured JSON, code, table, or indented lines whose spacing should be preserved."""
    if raw.startswith(("  ", "\t")):
        return True
    stripped = raw.lstrip()
    if not stripped:
        return False
    return stripped.startswith(
        ("{", "}", "[", "]", "|", "```", "$ ", ">>> ", "+ ", "- ", "@@ ", "Traceback ", 'File "')
    )


def _scrollbar_thumb(height: int, total: int, scroll: int) -> tuple[int, int]:
    """Return ``(thumb_top, thumb_height)`` inside ``height`` rows for ``total`` logical rows."""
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
    """Paint a 1-column vertical scrollbar matching the left workspace sidebar."""
    if height <= 0 or total <= height:
        return
    track = Style(foreground=theme.muted, background=background)
    thumb = Style(foreground=theme.accent, background=background)
    thumb_y, thumb_h = _scrollbar_thumb(height, total, scroll)
    for row in range(height):
        in_thumb = thumb_y <= row < thumb_y + thumb_h
        canvas.draw_text(bar_x, top_y + row, "┃" if in_thumb else "│", thumb if in_thumb else track, max_width=1)


def _compact_shortcut_key(key: str) -> str:
    return key.replace("Ctrl+", "^").replace("Shift+", "⇧").replace("Option+", "⌥").replace("Cmd+", "⌘")


def _hint_spec_width(spec: _HintSpec) -> int:
    key, label, _ = spec
    return display_width(key) + (1 + display_width(label) if label else 0)


def _fit_hint_specs(
    specs: Sequence[_HintSpec],
    width: int,
    *,
    preserve_last: bool = False,
) -> tuple[tuple[_HintSpec, ...], str]:
    """Fit keycap shortcut hints into ``width`` columns, tightening gap and compacting keys before dropping items."""
    budget = max(0, width - 2 if width >= 4 else width)
    if budget <= 0 or not specs:
        return (), "  "

    def _total(items: Sequence[_HintSpec], gap: int) -> int:
        if not items:
            return 0
        return sum(_hint_spec_width(item) for item in items) + gap * (len(items) - 1)

    if _total(specs, 2) <= budget:
        return tuple(specs), "  "
    if _total(specs, 1) <= budget:
        return tuple(specs), " "
    compacted = tuple((_compact_shortcut_key(k), lbl, tone) for k, lbl, tone in specs)
    if _total(compacted, 2) <= budget:
        return compacted, "  "
    if _total(compacted, 1) <= budget:
        return compacted, " "
    kept: list[_HintSpec] = []
    for item in compacted:
        candidate = (*kept, item)
        if _total(candidate, 1) <= budget:
            kept.append(item)
        else:
            break
    if preserve_last and len(compacted) >= 2:
        last = compacted[-1]
        if last not in kept:
            for trim_len in range(len(kept), -1, -1):
                candidate = (*kept[:trim_len], last)
                if _total(candidate, 1) <= budget:
                    return candidate, " "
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
    preserve_last: bool = False,
    right_note: str = "",
) -> None:
    """Paint tactile keycap shortcut hints matching the left workspace sidebar style."""
    canvas.fill(x, y, width, 1, Style(background=background))
    note_w = display_width(right_note) if right_note else 0
    hints_width = width
    draw_note = False
    if note_w > 0 and width >= note_w + 10:
        draw_note = True
        hints_width = width - note_w - 2
    fitted, gap_str = _fit_hint_specs(specs, hints_width, preserve_last=preserve_last)
    if fitted:
        pad = Style(foreground=theme.muted, background=background)
        spans: list[Span] = [Span(" ", pad)]
        for idx, (key, label, tone) in enumerate(fitted):
            if idx:
                spans.append(Span(gap_str, pad))
            if tone == "error":
                key_fg = theme.error
                key_bg = blend(background, theme.error, 0.18)
                label_fg = theme.subtle
            elif tone == "muted":
                key_fg = theme.muted
                key_bg = theme.surface_alt
                label_fg = theme.muted
            elif focused or tone == "accent":
                key_fg = theme.accent_bright
                key_bg = theme.surface_alt
                label_fg = theme.subtle
            else:
                key_fg = blend(theme.subtle, theme.accent_bright, 0.45)
                key_bg = theme.surface_alt
                label_fg = theme.subtle
            spans.append(Span(key, Style(foreground=key_fg, background=key_bg, bold=tone != "muted")))
            if label:
                spans.append(Span(f" {label}", Style(foreground=label_fg, background=background)))
        canvas.draw_spans(x, y, tuple(spans), max_width=max(1, hints_width - 1 if hints_width >= 4 else hints_width))
    if draw_note:
        note_x = x + width - note_w - 1
        canvas.draw_text(
            note_x,
            y,
            right_note,
            Style(foreground=theme.muted, background=background),
            max_width=note_w,
        )


_SectionId = Literal["running", "completed", "failed", "cancelled"]
_SECTION_ORDER: tuple[_SectionId, ...] = ("running", "completed", "failed", "cancelled")
_SECTION_TITLES: dict[_SectionId, str] = {
    "running": "RUNNING",
    "completed": "COMPLETED",
    "failed": "FAILED",
    "cancelled": "CANCELLED",
}
#: Row action keys; when wheel scrolling left the selected row out of view, the first such key reveals it first.
_REVEAL_KEYS = frozenset({"enter", "space", "i", "o", "L", "s", "x", "c", "d", "left", "h", "right", "l"})

#: Seconds between checks of a mounted task list's shared ledger for writes made by another process. The Bot
#: conversation runs in the workspace's server process (or a worker updates the ledger), so coordinator listeners
#: in the terminal process never hear those writes; a stat-only poll keeps the panel and BOTS counts in step.
TASKS_LEDGER_POLL_INTERVAL = 0.5


def _status_glyph(status: str) -> str:
    if status == "running":
        return "●"
    if status == "completed":
        return "✓"
    if status == "failed":
        return "✕"
    if status == "cancelled":
        return "⊘"
    return "·"


@dataclass(frozen=True, slots=True)
class _TaskRow:
    kind: Literal["section", "task", "empty"]
    label: str = ""
    section: _SectionId | None = None
    task: BotTask | None = None


@dataclass(frozen=True, slots=True)
class _DetailLine:
    kind: Literal["blank", "kv", "heading", "body", "log"]
    label: str = ""
    value: str = ""
    tone: str = "text"
    meta: str = ""
    pairable: bool = False
    card: str = ""
    glyph: str = ""


@dataclass(frozen=True, slots=True)
class _RenderLine:
    kind: Literal["blank", "kv", "kv_pair", "heading", "body", "log"]
    label: str = ""
    text: str = ""
    tone: str = "text"
    bold: bool = False
    meta: str = ""
    right_label: str = ""
    right_text: str = ""
    right_tone: str = "text"
    right_col: int = 0
    card: str = ""
    glyph: str = ""


DetailTab = Literal["overview", "log"]
_DETAIL_TABS: tuple[DetailTab, ...] = ("overview", "log")


class BotTaskDetailWidget(Widget):
    """Scrollable task inspector showing Overview (record, live daemon, prompt, last reply) and Daemon Log."""

    def __init__(
        self,
        task: BotTask,
        *,
        on_close: Callable[[], None],
        on_cancel_task: Callable[[BotTask], None] | None = None,
        on_delete_task: Callable[[BotTask], None] | None = None,
        on_open_worker: Callable[[BotTask], None] | None = None,
        initial_tab: DetailTab = "overview",
        transcript_loader: Callable[[BotTask], WorkerTranscript] | None = None,
        daemon_loader: Callable[[BotTask], DaemonInfo | None] | None = None,
        task_reloader: Callable[[], BotTask | None] | None = None,
        store_root: Path | None = None,
    ) -> None:
        super().__init__()
        self._task = task
        self._on_close = on_close
        self._on_cancel_task = on_cancel_task
        self._on_delete_task = on_delete_task
        self._on_open_worker = on_open_worker
        self._tab: DetailTab = initial_tab if initial_tab in _DETAIL_TABS else "overview"
        self._store_root = store_root
        self._transcript_loader = transcript_loader or (
            lambda item: read_worker_transcript(item, store_root=self._store_root)
        )
        self._daemon_loader = daemon_loader or (lambda item: find_daemon(item.daemon_session_id))
        self._task_reloader = task_reloader
        self._transcript: WorkerTranscript | None = None
        self._daemon: DaemonInfo | None = None
        self._loading = False
        self._load_error: str | None = None
        self._load_gen = 0
        self._load_task: asyncio.Task[None] | None = None
        self._unmounted = False
        self._scroll = 0
        self._confirm_delete = False
        self._tab_hitboxes: list[tuple[int, int, int, DetailTab]] = []
        self._scrollbar_visible = False
        self._scrollbar_grab: int | None = None
        self._body_top = 0
        self._body_h = 0
        self._total_lines = 0
        self._log_line_count = 0
        self._overview_lines = self._build_overview_lines(
            task,
            can_open_worker=bool(task.daemon_session_id and on_open_worker is not None),
        )
        self._log_lines: list[_DetailLine] = []
        self._ensure_transcript_loaded()

    @property
    def focusable(self) -> bool:
        return True

    @property
    def active_tab(self) -> DetailTab:
        return self._tab

    @staticmethod
    def _format_timestamp(value: float) -> str:
        if value <= 0:
            return "—"
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))

    def _apply_transcript(self, task: BotTask, transcript: WorkerTranscript, daemon: DaemonInfo | None) -> None:
        self._task = task
        self._transcript = transcript
        self._daemon = daemon
        self._loading = False
        self._load_error = None
        self._rebuild_overview()
        self._log_lines, self._log_line_count = self._build_log_lines(task, transcript, daemon=daemon)

    def _rebuild_overview(self) -> None:
        self._overview_lines = self._build_overview_lines(
            self._task,
            daemon=self._daemon,
            transcript=self._transcript,
            loading=self._loading,
            load_error=self._load_error,
            can_open_worker=bool(self._task.daemon_session_id and self._on_open_worker is not None),
        )

    def _load_transcript_sync(
        self, *, reload_task: bool = False
    ) -> tuple[BotTask, WorkerTranscript, DaemonInfo | None]:
        task = self._task
        if reload_task and self._task_reloader is not None:
            latest = self._task_reloader()
            if latest is not None:
                task = latest
        transcript = self._transcript_loader(task)
        try:
            daemon = self._daemon_loader(task)
        except Exception:  # noqa: BLE001 - live daemon state is optional; the stored record still renders
            daemon = None
        return task, transcript, daemon

    def _ensure_transcript_loaded(self, *, reload_task: bool = False) -> None:
        """Load the worker transcript off the event loop when running asynchronously, or synchronously in sync tests."""
        if reload_task:
            self._load_error = None
        elif self._load_error is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                task, transcript, daemon = self._load_transcript_sync(reload_task=reload_task)
            except Exception as error:  # noqa: BLE001 - record load failure instead of retrying on every render
                self._loading = False
                self._load_error = str(error) or type(error).__name__
                self._rebuild_overview()
                self._log_lines = []
                self._log_line_count = 0
                return
            self._apply_transcript(task, transcript, daemon)
            return
        if self._loading and not reload_task:
            return
        if self._load_task is not None and not self._load_task.done():
            self._load_task.cancel()
        self._loading = True
        self._rebuild_overview()
        self._load_gen += 1
        gen = self._load_gen

        async def _run() -> None:
            try:
                task, transcript, daemon = await asyncio.to_thread(self._load_transcript_sync, reload_task=reload_task)
            except asyncio.CancelledError:
                return
            except Exception as error:  # noqa: BLE001 - stop automatic retries; user can press r to retry
                if gen == self._load_gen:
                    self._loading = False
                    self._load_error = str(error) or type(error).__name__
                    self._rebuild_overview()
                    self._log_lines = []
                    self._log_line_count = 0
                    self._request_repaint()
                return
            if gen == self._load_gen:
                self._apply_transcript(task, transcript, daemon)
                self._request_repaint()

        self._load_task = loop.create_task(_run())

    def _request_repaint(self) -> None:
        """Mark the detail for paint and wake the mounted app, so a background load shows when it finishes."""
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def _cancel_load(self) -> None:
        self._load_gen += 1
        self._loading = False
        if self._load_task is not None and not self._load_task.done():
            self._load_task.cancel()
        self._load_task = None

    def on_unmount(self) -> None:
        self._unmounted = True
        self._scrollbar_grab = None
        self._cancel_load()

    def _refresh(self) -> None:
        if self._unmounted:
            return
        self._confirm_delete = False
        self._ensure_transcript_loaded(reload_task=True)
        self._request_repaint()

    def reload_from_ledger(self) -> bool:
        """Reload the open task record and worker transcript after the shared ledger changed elsewhere.

        Returns:
            Whether the detail is still mounted and was reloaded; ``False`` means it was already closed.
        """
        if self._unmounted:
            return False
        self._ensure_transcript_loaded(reload_task=True)
        self._request_repaint()
        return True

    def _set_tab(self, tab: DetailTab) -> None:
        if tab != self._tab:
            self._tab = tab
            self._scroll = 0
            self._scrollbar_grab = None
        if tab == "log" and self._transcript is None and self._load_error is None:
            self._ensure_transcript_loaded()
        self._request_repaint()

    def _semantic_lines(self) -> list[_DetailLine]:
        if self._tab == "log":
            if self._load_error is not None:
                return [
                    _DetailLine(
                        "body",
                        value=f"Could not load daemon log: {self._load_error}. Press r to retry.",
                        tone="error",
                    )
                ]
            if self._transcript is None:
                return [_DetailLine("body", value="Loading daemon log…", tone="muted")]
            return self._log_lines
        return self._overview_lines

    @staticmethod
    def _build_overview_lines(
        task: BotTask,
        *,
        daemon: DaemonInfo | None = None,
        transcript: WorkerTranscript | None = None,
        loading: bool = False,
        load_error: str | None = None,
        can_open_worker: bool = False,
    ) -> list[_DetailLine]:
        """Build structured semantic display lines for the Overview tab."""
        lines: list[_DetailLine] = [
            _DetailLine("kv", "Title", task.title, "text", pairable=False, card="meta"),
            _DetailLine("kv", "Status", task.status, _status_tone(task.status), pairable=True, card="meta"),
        ]
        if task.bot_id:
            lines.append(_DetailLine("kv", "Bot", task.bot_id, "subagent", pairable=True, card="meta"))
        model_bits = " · ".join(part for part in (task.model, task.effort) if part)
        lines.append(
            _DetailLine(
                "kv",
                "Model",
                model_bits or "(default)",
                "subagent" if model_bits else "muted",
                pairable=True,
                card="meta",
            )
        )
        permission = task.permission or (daemon.permission if daemon is not None and daemon.permission else None)
        if permission:
            lines.append(
                _DetailLine("kv", "Permission", permission, _permission_tone(permission), pairable=True, card="meta")
            )
        if task.branch:
            lines.append(_DetailLine("kv", "Branch", task.branch, "subagent", pairable=True, card="meta"))
        if task.base_ref:
            lines.append(_DetailLine("kv", "Base", task.base_ref, "subtle", pairable=True, card="meta"))
        if task.worktree_path is not None:
            lines.append(_DetailLine("kv", "Worktree", str(task.worktree_path), "read", pairable=False, card="meta"))
        if task.daemon_session_id:
            lines.append(_DetailLine("kv", "Daemon", task.daemon_session_id, "message", pairable=True, card="meta"))
            fallback_status = transcript.daemon_status if transcript is not None else None
            lines.extend(BotTaskDetailWidget._daemon_lines(daemon, fallback_status))
        created_text = BotTaskDetailWidget._format_timestamp(task.created_at)
        updated_text = BotTaskDetailWidget._format_timestamp(task.updated_at)
        if task.created_at > 0 and task.updated_at - task.created_at >= 1.0:
            updated_text = f"{updated_text} (+{_format_elapsed(task.updated_at - task.created_at)})"
        lines.append(_DetailLine("kv", "Created", created_text, "subtle", pairable=True, card="meta"))
        lines.append(_DetailLine("kv", "Updated", updated_text, "subtle", pairable=True, card="meta"))

        note_section: list[_DetailLine] = []
        if task.note.strip():
            note_tone = (
                "addition"
                if task.status == "completed"
                else ("error" if task.status == "failed" else ("muted" if task.status == "cancelled" else "warning"))
            )
            note_body_tone = "error" if task.status == "failed" else "text"
            note_section.append(_DetailLine("blank"))
            note_section.append(_DetailLine("heading", "Note", tone=note_tone, glyph=_status_glyph(task.status)))
            for raw in task.note.strip().splitlines() or ("",):
                note_section.append(_DetailLine("body", value=raw, tone=note_body_tone, card="outcome"))

        prompt_section: list[_DetailLine] = [
            _DetailLine("blank"),
            _DetailLine("heading", "Prompt", tone="accent", glyph="›"),
        ]
        for raw in task.prompt.splitlines() or ("",):
            prompt_section.append(_DetailLine("body", value=raw, tone="text", card="prompt"))

        reply_section: list[_DetailLine] = [_DetailLine("blank")]
        reply_meta = ""
        if transcript is not None and transcript.messages:
            msg_count = len(transcript.messages)
            noun = "msg" if msg_count == 1 else "msgs"
            reply_meta = f"{msg_count} {noun} · s worker" if can_open_worker else f"{msg_count} {noun}"
        reply_heading_tone = "error" if task.status == "failed" else "addition"
        reply_section.append(_DetailLine("heading", "Last reply", tone=reply_heading_tone, meta=reply_meta, glyph="◆"))
        if loading and transcript is None:
            reply_section.append(_DetailLine("body", value="Loading worker reply…", tone="muted", card="prompt"))
        elif load_error is not None:
            reply_section.append(
                _DetailLine(
                    "body",
                    value=f"Could not load worker transcript: {load_error}. Press r to retry.",
                    tone="error",
                    card="error",
                )
            )
        else:
            reply = latest_assistant_reply(transcript)
            if reply:
                for raw in reply.splitlines() or ("",):
                    reply_section.append(_DetailLine("body", value=raw, tone="text", card="reply"))
            else:
                reply_section.append(_DetailLine("body", value="No reply yet.", tone="muted", card="prompt"))

        lines.extend(note_section)
        # For finished tasks, surface the worker's final reply immediately after Note;
        # for active running tasks, keep Prompt directly visible above Last reply.
        if task.status in ("completed", "failed", "cancelled"):
            lines.extend(reply_section)
            lines.extend(prompt_section)
        else:
            lines.extend(prompt_section)
            lines.extend(reply_section)
        return lines

    @staticmethod
    def _daemon_lines(daemon: DaemonInfo | None, fallback_status: str | None) -> list[_DetailLine]:
        lines: list[_DetailLine] = []
        if daemon is None:
            status = fallback_status or "not running"
            lines.append(_DetailLine("kv", "Worker", status, _status_tone(status), pairable=True, card="meta"))
            return lines
        state_bits = [daemon.status]
        if daemon.pid:
            state_bits.append(f"pid {daemon.pid}")
        if daemon.model:
            state_bits.append(daemon.model)
        if daemon.effort:
            state_bits.append(daemon.effort)
        lines.append(
            _DetailLine("kv", "Worker", " · ".join(state_bits), _status_tone(daemon.status), pairable=True, card="meta")
        )
        usage: list[str] = []
        usage_tone = "subtle"
        if daemon.context_tokens is not None or daemon.context_window is not None:
            context_tokens = daemon.context_tokens if daemon.context_tokens is not None else "?"
            context_window = daemon.context_window if daemon.context_window is not None else "?"
            pct_suffix = ""
            if daemon.context_tokens is not None and daemon.context_window is not None and daemon.context_window > 0:
                pct = min(999, round(daemon.context_tokens * 100 / daemon.context_window))
                pct_suffix = f" ({pct}%)"
                if pct >= 90:
                    usage_tone = "error"
                elif pct >= 75:
                    usage_tone = "warning"
            usage.append(f"{context_tokens}/{context_window} ctx{pct_suffix}")
        if daemon.input_tokens is not None:
            usage.append(f"{daemon.input_tokens} in")
        if daemon.output_tokens is not None:
            usage.append(f"{daemon.output_tokens} out")
        if daemon.output_rate is not None:
            usage.append(f"{daemon.output_rate:.1f} tok/s")
        if daemon.requests is not None:
            usage.append(f"{daemon.requests} calls")
        if usage:
            lines.append(_DetailLine("kv", "Usage", " · ".join(usage), usage_tone, pairable=False, card="meta"))
        return lines

    @staticmethod
    def _log_line_tone(raw: str) -> str:
        lower = raw.lower()
        if any(tok in lower for tok in ("error", "traceback", "failed", "exception", "fatal", "assertionerror")):
            return "error"
        if any(tok in lower for tok in (" warn", "[warn", "warning")):
            return "warning"
        if any(tok in lower for tok in (" debug", "[debug", " trace", "[trace")):
            return "muted"
        return "subtle"

    @staticmethod
    def _build_log_lines(
        task: BotTask,
        transcript: WorkerTranscript,
        *,
        daemon: DaemonInfo | None = None,
    ) -> tuple[list[_DetailLine], int]:
        """Format live daemon stderr/stdout log tail for the Daemon Log tab."""
        lines: list[_DetailLine] = []
        raw_lines = _sanitize_log_lines(transcript.log_tail)
        line_count = len(raw_lines)
        if task.daemon_session_id:
            status_text = (daemon.status if daemon is not None else None) or transcript.daemon_status or "not running"
            header_bits = [f"{task.daemon_session_id}  [{status_text}]"]
            if daemon is not None and daemon.pid:
                header_bits.append(f"pid {daemon.pid}")
            if line_count:
                header_bits.append(f"{line_count} {'line' if line_count == 1 else 'lines'}")
            lines.append(_DetailLine("kv", "Daemon", " · ".join(header_bits), "message", pairable=False, card="meta"))
            lines.append(_DetailLine("blank"))
        if not raw_lines:
            lines.append(
                _DetailLine(
                    "body",
                    value="No daemon log output available yet. Press r to refresh.",
                    tone="muted",
                    card="prompt",
                )
            )
            return lines, 0
        num_w = max(2, len(str(line_count)))
        for idx, raw in enumerate(raw_lines, start=1):
            lines.append(
                _DetailLine(
                    "log",
                    value=raw,
                    tone=BotTaskDetailWidget._log_line_tone(raw),
                    meta=f"{idx:>{num_w}}",
                )
            )
        return lines, line_count

    @staticmethod
    def _normalize_kv_value(raw: str) -> str:
        if not raw:
            return "—"
        cleaned = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").splitlines())
        return expand_tabs(cleaned, tab_size=4) if cleaned else "—"

    @staticmethod
    def _layout_kv(entry: _DetailLine, inner_w: int) -> list[_RenderLine]:
        label_text = f"{entry.label}: "
        label_w = display_width(label_text)
        value = BotTaskDetailWidget._normalize_kv_value(entry.value)
        budget = inner_w - label_w
        is_title = entry.label == "Title"
        card = entry.card
        if budget < 10:
            body_w = max(1, inner_w - 2)
            out = [_RenderLine("kv", label=label_text, tone=entry.tone, bold=is_title, card=card)]
            for piece in wrap_words(value, body_w):
                out.append(_RenderLine("body", text=piece, tone=entry.tone, bold=is_title, card=card))
            return out
        # When narrow (< 54 cols) and the value wraps, switch continuation lines to a compact 2-space indent
        # instead of repeating a wide 10+ column label gutter.
        if inner_w < 54 and display_width(value) > budget:
            first_chunks = wrap_words(value, budget)
            first_line = first_chunks[0]
            out = [_RenderLine("kv", label=label_text, text=first_line, tone=entry.tone, bold=is_title, card=card)]
            remainder = value[len(first_line) :].lstrip(" ") if value.startswith(first_line) else ""
            if remainder:
                cont_w = max(1, inner_w - 2)
                for piece in wrap_words(remainder, cont_w):
                    out.append(_RenderLine("kv", label="  ", text=piece, tone=entry.tone, bold=is_title, card=card))
            elif len(first_chunks) > 1:
                for piece in first_chunks[1:]:
                    out.append(_RenderLine("kv", label="  ", text=piece, tone=entry.tone, bold=is_title, card=card))
            return out
        out = []
        for index, piece in enumerate(wrap_words(value, budget)):
            if index == 0:
                out.append(_RenderLine("kv", label=label_text, text=piece, tone=entry.tone, bold=is_title, card=card))
            else:
                out.append(
                    _RenderLine("kv", label=" " * label_w, text=piece, tone=entry.tone, bold=is_title, card=card)
                )
        return out

    @staticmethod
    def _layout_kv_block(block: Sequence[_DetailLine], inner_w: int) -> list[_RenderLine]:
        """Lay out a contiguous KV metadata block with a unified vertical divider across paired rows."""
        if inner_w < 52:
            wrapped: list[_RenderLine] = []
            for entry in block:
                wrapped.extend(BotTaskDetailWidget._layout_kv(entry, inner_w))
            return wrapped

        # First decide which consecutive pairable entries fit side-by-side and measure their widths.
        candidates: list[tuple[int, int, int, int]] = []
        i = 0
        n = len(block)
        while i < n:
            cur = block[i]
            if cur.pairable and i + 1 < n and block[i + 1].pairable:
                nxt = block[i + 1]
                l_w = display_width(f"{cur.label}: ") + display_width(
                    BotTaskDetailWidget._normalize_kv_value(cur.value)
                )
                r_w = display_width(f"{nxt.label}: ") + display_width(
                    BotTaskDetailWidget._normalize_kv_value(nxt.value)
                )
                if l_w + 3 + r_w <= inner_w:
                    candidates.append((i, i + 1, l_w, r_w))
                    i += 2
                    continue
            i += 1

        # Every paired row shares one divider column, so a pair wider than the rest would push it out of reach
        # and leave the block crooked. Drop the widest pairs until one column fits them all; those rows fall
        # back to full-width wrapped lines instead of drifting dividers or clipped values.
        kept = list(candidates)
        while kept:
            max_left = max(l_w for _, _, l_w, _ in kept)
            max_right = max(r_w for _, _, _, r_w in kept)
            if max_left + 3 + max_right <= inner_w:
                break
            widest = max(range(len(kept)), key=lambda index: kept[index][2] + kept[index][3])
            kept.pop(widest)

        sep_col: int | None = None
        if kept:
            max_left = max(l_w for _, _, l_w, _ in kept)
            max_right = max(r_w for _, _, _, r_w in kept)
            half = (inner_w - 3) // 2
            # Hug the actual left-column content (with a modest minimum for visual balance) instead of drifting
            # 100 columns away on ultra-wide monitors, while keeping every paired divider laser-aligned.
            target = max(max_left + 2, min(36, half))
            sep_col = max(max_left, min(target, inner_w - 3 - max_right))

        paired_right = {left_idx: right_idx for left_idx, right_idx, _l_w, _r_w in kept}
        rendered: list[_RenderLine] = []
        idx = 0
        while idx < n:
            ri = paired_right.get(idx)
            if ri is None:
                rendered.extend(BotTaskDetailWidget._layout_kv(block[idx], inner_w))
                idx += 1
                continue
            left = block[idx]
            right = block[ri]
            l_lbl = f"{left.label}: "
            l_val = BotTaskDetailWidget._normalize_kv_value(left.value)
            r_lbl = f"{right.label}: "
            r_val = BotTaskDetailWidget._normalize_kv_value(right.value)
            assert sep_col is not None
            rendered.append(
                _RenderLine(
                    "kv_pair",
                    label=l_lbl,
                    text=l_val,
                    tone=left.tone,
                    right_label=r_lbl,
                    right_text=r_val,
                    right_tone=right.tone,
                    right_col=sep_col,
                    card=left.card,
                )
            )
            idx = ri + 1
        return rendered

    @staticmethod
    def _layout_lines(lines: Sequence[_DetailLine], inner_w: int) -> list[_RenderLine]:
        rendered: list[_RenderLine] = []
        card_inner_w = max(1, inner_w - 2)
        plain_body_w = max(1, inner_w - 1)
        idx = 0
        total = len(lines)
        while idx < total:
            entry = lines[idx]
            if entry.kind == "blank":
                rendered.append(_RenderLine("blank"))
                idx += 1
                continue
            if entry.kind == "heading":
                rendered.append(
                    _RenderLine(
                        "heading",
                        label=truncate(entry.label, max(1, inner_w - 2), ellipsis=ELLIPSIS),
                        tone=entry.tone,
                        bold=True,
                        meta=entry.meta,
                        glyph=entry.glyph,
                    )
                )
                idx += 1
                continue
            if entry.kind == "kv":
                end = idx + 1
                while end < total and lines[end].kind == "kv" and lines[end].card == entry.card:
                    end += 1
                kv_w = card_inner_w if entry.card else inner_w
                rendered.extend(BotTaskDetailWidget._layout_kv_block(lines[idx:end], kv_w))
                idx = end
                continue
            if entry.kind == "log":
                expanded = expand_tabs(entry.value, tab_size=4)
                if inner_w >= 54 and entry.meta:
                    gutter = f"{entry.meta} │ "
                    cont_gutter = (" " * display_width(entry.meta)) + " · "
                    log_w = max(1, inner_w - display_width(gutter))
                    for chunk_idx, piece in enumerate(wrap_columns(expanded, log_w)):
                        rendered.append(
                            _RenderLine(
                                "log",
                                label=gutter if chunk_idx == 0 else cont_gutter,
                                text=piece,
                                tone=entry.tone,
                            )
                        )
                else:
                    for piece in wrap_columns(expanded, inner_w):
                        rendered.append(_RenderLine("log", text=piece, tone=entry.tone))
                idx += 1
                continue
            body_w = card_inner_w if entry.card else plain_body_w
            for raw in entry.value.splitlines() or [""]:
                expanded = expand_tabs(raw, tab_size=4)
                if not expanded.strip():
                    rendered.append(_RenderLine("blank", card=entry.card))
                    continue
                chunks = (
                    wrap_columns(expanded, body_w) if _is_preformatted_line(expanded) else wrap_words(expanded, body_w)
                )
                for piece in chunks:
                    rendered.append(_RenderLine("body", text=piece, tone=entry.tone, card=entry.card))
            idx += 1
        return rendered

    def _rendered_lines(self, inner_w: int) -> list[_RenderLine]:
        return self._layout_lines(self._semantic_lines(), inner_w)

    def _footer_hint_groups(self) -> tuple[list[_HintSpec], list[_HintSpec]]:
        navigation: list[_HintSpec] = [
            ("Tab/←→", "tab", None),
            ("↑↓/PgUpDn", "scroll", None),
            ("r", "refresh", None),
        ]
        actions: list[_HintSpec] = []
        if self._task.daemon_session_id and self._on_open_worker is not None:
            actions.append(("s", "worker", None))
        if self._task.status == "running" and self._on_cancel_task is not None:
            actions.append(("x", "stop", "error"))
        if self._on_delete_task is not None:
            actions.append(
                (
                    "d",
                    "confirm" if self._confirm_delete else "delete",
                    "error" if self._confirm_delete else None,
                )
            )
        actions.append(("Esc", "close", None))
        return navigation, actions

    def _footer_row_count(self, width: int, height: int) -> int:
        if height < 5:
            return 0
        if height < 10:
            return 1
        navigation, actions = self._footer_hint_groups()
        combined = [*navigation, *actions]
        fitted, _ = _fit_hint_specs(combined, width)
        hint_rows = 1 if len(fitted) == len(combined) else 2
        return hint_rows + (1 if height >= 12 else 0)

    def _layout_for_viewport(self, width: int, height: int) -> tuple[list[_RenderLine], int, int, int, bool]:
        """Compute laid-out lines, body_top offset, body_h, inner_w, and scrollbar visibility."""
        show_tabs = height >= 6
        show_rule = show_tabs and height >= 8
        footer_rows = self._footer_row_count(width, height)
        header_and_tabs = (3 if show_rule else 2) if show_tabs else 1
        body_h = max(0, height - header_and_tabs - footer_rows)
        inner_w = max(1, width - 2)
        lines = self._rendered_lines(inner_w)
        show_scrollbar = len(lines) > body_h and width >= 20 and body_h > 0
        if show_scrollbar:
            inner_w = max(1, width - 3)
            lines = self._rendered_lines(inner_w)
        return lines, header_and_tabs, body_h, inner_w, show_scrollbar

    def _card_bg(self, card: str) -> str:
        theme = self.theme
        if not card:
            return theme.surface
        if card == "meta" or card == "prompt":
            return theme.surface_alt
        if card == "error":
            return blend(theme.surface, theme.error, 0.14)
        if card == "outcome":
            if self._task.status == "completed":
                return blend(theme.surface, theme.addition, 0.12)
            if self._task.status == "failed":
                return blend(theme.surface, theme.error, 0.13)
            if self._task.status == "running":
                return blend(theme.surface, theme.warning, 0.11)
            return theme.surface_alt
        if card == "reply":
            if self._task.status == "completed":
                return blend(theme.surface, theme.addition, 0.09)
            if self._task.status == "failed":
                return blend(theme.surface, theme.error, 0.09)
            return blend(theme.surface, theme.accent, 0.08)
        return theme.surface_alt

    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 100
        h = constraints.max_height if constraints.max_height is not None else 30
        return constraints.constrain(Size(max(40, w), max(11, h)))

    def render(self, canvas: Canvas) -> None:
        self._tab_hitboxes.clear()
        self._scrollbar_visible = False
        if self.rect.empty:
            return
        theme = self.theme
        icons = self.icons
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        bg = theme.surface
        canvas.fill(x, y, w, h, Style(background=bg))

        lines, header_and_tabs, body_h, inner_w, show_scrollbar = self._layout_for_viewport(w, h)
        body_top = y + header_and_tabs
        footer_rows = self._footer_row_count(w, h)
        max_scroll = max(0, len(lines) - body_h)
        self._scroll = max(0, min(self._scroll, max_scroll))
        self._scrollbar_visible = show_scrollbar
        self._body_top = body_top
        self._body_h = body_h
        self._total_lines = len(lines)

        # Header row: icon + task_id + tinted semantic status pill + title snippet + right-aligned bot pill.
        status_fg = _status_color(theme, self._task.status)
        status_pill = f" {_status_glyph(self._task.status)} {self._task.status.upper()} "
        status_bg = blend(bg, status_fg, 0.20)
        right_end = x + w - 1
        if self._task.bot_id and w >= 52:
            bot_badge = f" {icons.bot} {self._task.bot_id} "
            bot_w = display_width(bot_badge)
            if bot_w + display_width(status_pill) + 18 <= w:
                bx = right_end - bot_w
                canvas.draw_text(
                    bx,
                    y,
                    bot_badge,
                    Style(foreground=theme.tools.subagent, background=theme.surface_alt),
                    max_width=bot_w,
                )
                right_end = bx - 1

        left_budget = min(w, max(1, right_end - x))
        lead_text = f" {icons.panel} "
        lead_w = display_width(lead_text)
        pill_w = display_width(status_pill)
        id_label = f"Task {self._task.task_id}"
        id_budget = max(1, left_budget - lead_w - pill_w - 2)
        shown_id = truncate(id_label, id_budget, ellipsis=ELLIPSIS)
        header_spans: list[Span] = [
            Span(lead_text, Style(foreground=theme.tools.subagent, background=bg, bold=True)),
            Span(shown_id, Style(foreground=theme.text, background=bg, bold=True)),
            Span(" ", Style(background=bg)),
            Span(status_pill, Style(foreground=status_fg, background=status_bg, bold=True)),
        ]
        used_header = lead_w + display_width(shown_id) + 1 + pill_w
        title_room = left_budget - used_header - 3
        clean_header_title = " ".join(self._task.title.replace("\r\n", "\n").replace("\r", "\n").splitlines())
        if title_room >= 10 and clean_header_title:
            header_spans.append(Span(" · ", Style(foreground=theme.muted, background=bg)))
            header_spans.append(
                Span(
                    truncate(clean_header_title, title_room, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                )
            )
        canvas.draw_spans(x, y, tuple(header_spans), max_width=left_budget)

        # Segmented tab bar row: Apple-style inset pills on the left, live status / scroll position on the right.
        tab_y = y + 1
        show_tabs = header_and_tabs >= 2
        if show_tabs:
            log_label = f"2 Log ({self._log_line_count})" if self._log_line_count > 0 else "2 Log"
            tabs: tuple[tuple[DetailTab, str], ...] = (
                ("overview", "1 Overview"),
                ("log", log_label),
            )
            tx = x + 1
            for tab_id, label in tabs:
                pill = f" {label} "
                pw = display_width(pill)
                if tx + pw > x + w - 1:
                    fallback = " 2 Log " if tab_id == "log" else pill
                    pw = display_width(fallback)
                    if tx + pw > x + w - 1:
                        break
                    pill = fallback
                active = tab_id == self._tab
                tab_bg = theme.selection if active else theme.surface_alt
                tab_fg = theme.text if active else theme.muted
                canvas.draw_text(
                    tx, tab_y, pill, Style(foreground=tab_fg, background=tab_bg, bold=active), max_width=pw
                )
                self._tab_hitboxes.append((tab_y, tx, tx + pw, tab_id))
                tx += pw + 1

            status_note = ""
            status_note_fg = theme.muted
            if self._loading:
                status_note = "Loading…"
                status_note_fg = theme.accent
            elif self._load_error is not None:
                status_note = "Load error"
                status_note_fg = theme.error
            elif len(lines) > body_h and body_h > 0:
                first_vis = self._scroll + 1
                last_vis = min(len(lines), self._scroll + body_h)
                pct = 100 if max_scroll == 0 else round(self._scroll * 100 / max_scroll)
                status_note = f"{first_vis}–{last_vis}/{len(lines)} ({pct}%)"
            elif lines:
                status_note = f"{len(lines)} lines"
            if status_note:
                note_w = display_width(status_note)
                if tx + 2 + note_w > x + w - 1 and len(lines) > body_h and body_h > 0:
                    pct = 100 if max_scroll == 0 else round(self._scroll * 100 / max_scroll)
                    status_note = f"{pct}%"
                    note_w = display_width(status_note)
                if tx + 2 + note_w <= x + w - 1:
                    canvas.draw_text(
                        x + w - 1 - note_w,
                        tab_y,
                        status_note,
                        Style(foreground=status_note_fg, background=bg),
                        max_width=note_w,
                    )

        if header_and_tabs >= 3:
            canvas.draw_text(x, y + 2, "─" * w, Style(foreground=theme.border, background=bg), max_width=w)

        tone_colors = {
            "accent": theme.accent_bright,
            "addition": theme.addition,
            "warning": theme.warning,
            "error": theme.error,
            "subagent": theme.tools.subagent,
            "read": theme.tools.read,
            "message": theme.tools.message,
            "search": theme.tools.search,
            "subtle": theme.subtle,
            "muted": theme.muted,
            "text": theme.text,
        }
        right_limit = x + w
        card_inner_w = max(1, inner_w - 2)
        for offset in range(body_h):
            idx = self._scroll + offset
            if idx >= len(lines):
                break
            entry = lines[idx]
            ry = body_top + offset
            row_bg = self._card_bg(entry.card)
            in_card = bool(entry.card)
            if in_card:
                fill_x = x + 1
                fill_w = min(inner_w, right_limit - fill_x)
                if fill_x < right_limit and fill_w > 0:
                    canvas.fill(fill_x, ry, fill_w, 1, Style(background=row_bg))
            if entry.kind == "blank":
                continue
            fg = tone_colors.get(entry.tone, theme.text)
            row_x = x + 2 if in_card else x + 1
            row_w = card_inner_w if in_card else inner_w
            divider_fg = blend(row_bg, theme.border, 0.80) if in_card else theme.border
            rule_style = Style(foreground=divider_fg, background=row_bg)

            if entry.kind == "kv_pair":
                if row_x < right_limit:
                    clamped_row_w = min(row_w, right_limit - row_x)
                    sep_col = entry.right_col
                    left_max = min(max(1, sep_col), clamped_row_w)
                    left_text_budget = max(0, left_max - display_width(entry.label))
                    canvas.draw_spans(
                        row_x,
                        ry,
                        (
                            Span(entry.label, Style(foreground=theme.muted, background=row_bg)),
                            Span(
                                truncate(entry.text, left_text_budget, ellipsis=ELLIPSIS) if entry.text else "",
                                Style(foreground=fg, background=row_bg),
                            ),
                        ),
                        max_width=left_max,
                    )
                    sep_x = row_x + sep_col
                    if sep_x < right_limit:
                        right_max = min(max(1, row_w - sep_col), right_limit - sep_x)
                        right_fg = tone_colors.get(entry.right_tone, theme.text)
                        right_budget = max(1, right_max - 3)
                        right_text_budget = max(0, right_budget - display_width(entry.right_label))
                        canvas.draw_spans(
                            sep_x,
                            ry,
                            (
                                Span(" │ ", rule_style),
                                Span(entry.right_label, Style(foreground=theme.muted, background=row_bg)),
                                Span(
                                    truncate(entry.right_text, right_text_budget, ellipsis=ELLIPSIS)
                                    if entry.right_text
                                    else "",
                                    Style(foreground=right_fg, background=row_bg),
                                ),
                            ),
                            max_width=right_max,
                        )
            elif entry.kind == "kv":
                if row_x < right_limit:
                    draw_w = min(row_w, right_limit - row_x)
                    text_budget = max(1, draw_w - display_width(entry.label))
                    canvas.draw_spans(
                        row_x,
                        ry,
                        (
                            Span(entry.label, Style(foreground=theme.muted, background=row_bg)),
                            Span(
                                truncate(entry.text, text_budget, ellipsis=ELLIPSIS) if entry.text else "",
                                Style(foreground=fg, background=row_bg, bold=entry.bold),
                            ),
                        ),
                        max_width=draw_w,
                    )
            elif entry.kind == "heading":
                head_x = x + 1
                if head_x < right_limit:
                    head_w = min(inner_w, right_limit - head_x)
                    head_spans: list[Span] = []
                    used_h = 0
                    if entry.glyph:
                        glyph_lead = f"{entry.glyph} "
                        head_spans.append(Span(glyph_lead, Style(foreground=fg, background=bg, bold=True)))
                        used_h += display_width(glyph_lead)
                    head_spans.append(Span(entry.label, Style(foreground=fg, background=bg, bold=True)))
                    used_h += display_width(entry.label)
                    if entry.meta and used_h + 3 + display_width(entry.meta) <= head_w:
                        meta_chunk = f"  ({entry.meta})"
                        head_spans.append(Span(meta_chunk, Style(foreground=theme.muted, background=bg)))
                        used_h += display_width(meta_chunk)
                    rem_rule = head_w - used_h - 1
                    if rem_rule >= 3:
                        head_spans.append(
                            Span(
                                " " + ("─" * rem_rule),
                                Style(foreground=blend(theme.border, fg, 0.25), background=bg),
                            )
                        )
                    canvas.draw_spans(head_x, ry, tuple(head_spans), max_width=head_w)
            elif entry.kind == "log":
                log_x = x + 1
                if log_x < right_limit:
                    log_w = min(inner_w, right_limit - log_x)
                    if entry.label:
                        gutter_w = display_width(entry.label)
                        text_budget = max(1, log_w - gutter_w)
                        canvas.draw_spans(
                            log_x,
                            ry,
                            (
                                Span(entry.label, Style(foreground=theme.muted, background=bg)),
                                Span(
                                    truncate(entry.text, text_budget, ellipsis=ELLIPSIS),
                                    Style(foreground=fg, background=bg),
                                ),
                            ),
                            max_width=log_w,
                        )
                    else:
                        canvas.draw_text(
                            log_x,
                            ry,
                            truncate(entry.text, log_w, ellipsis=ELLIPSIS),
                            Style(foreground=fg, background=bg),
                            max_width=log_w,
                        )
            else:
                text_x = row_x if in_card else x + 2
                if text_x < right_limit:
                    text_w = min(row_w if in_card else max(1, inner_w - 1), right_limit - text_x)
                    canvas.draw_text(
                        text_x,
                        ry,
                        truncate(entry.text, text_w, ellipsis=ELLIPSIS),
                        Style(foreground=fg, background=row_bg, bold=entry.bold),
                        max_width=text_w,
                    )

        if show_scrollbar:
            _paint_scrollbar(canvas, x + w - 1, body_top, body_h, len(lines), self._scroll, theme, background=bg)

        if footer_rows:
            footer_y = self.rect.bottom - footer_rows
            has_footer_rule = h >= 12 and footer_rows >= 2
            if has_footer_rule:
                canvas.draw_text(
                    x,
                    footer_y,
                    "─" * w,
                    Style(foreground=blend(theme.border, theme.accent, 0.45), background=bg),
                    max_width=w,
                )
                hint_y = footer_y + 1
                hint_rows = footer_rows - 1
            else:
                hint_y = footer_y
                hint_rows = footer_rows

            if self._confirm_delete:
                confirm_bg = blend(bg, theme.error, 0.16)
                confirm_hints: list[_HintSpec] = [
                    ("d", "confirm delete", "error"),
                    ("Esc", "cancel", None),
                ]
                if hint_rows >= 2:
                    confirm_fill_x = x + 1
                    confirm_fill_w = min(max(0, w - 2), right_limit - confirm_fill_x)
                    if confirm_fill_x < right_limit and confirm_fill_w > 0:
                        canvas.fill(confirm_fill_x, hint_y, confirm_fill_w, 1, Style(background=confirm_bg))
                    confirm_draw_x = x + 2
                    if confirm_draw_x < right_limit:
                        confirm_draw_w = min(max(1, w - 4), right_limit - confirm_draw_x)
                        prompt_msg = truncate(f"Delete task {self._task.task_id}?", confirm_draw_w, ellipsis=ELLIPSIS)
                        canvas.draw_text(
                            confirm_draw_x,
                            hint_y,
                            prompt_msg,
                            Style(foreground=theme.error, background=confirm_bg, bold=True),
                            max_width=confirm_draw_w,
                        )
                    _paint_key_hints(
                        canvas,
                        x,
                        hint_y + 1,
                        w,
                        theme,
                        confirm_hints,
                        background=confirm_bg,
                        focused=True,
                        preserve_last=True,
                    )
                else:
                    _paint_key_hints(
                        canvas,
                        x,
                        hint_y,
                        w,
                        theme,
                        confirm_hints,
                        background=confirm_bg,
                        focused=True,
                        preserve_last=True,
                        right_note=f"Delete {self._task.task_id}?",
                    )
            else:
                navigation, actions = self._footer_hint_groups()
                if hint_rows >= 2:
                    _paint_key_hints(canvas, x, hint_y, w, theme, navigation, background=bg, focused=True)
                    _paint_key_hints(
                        canvas,
                        x,
                        hint_y + 1,
                        w,
                        theme,
                        actions,
                        background=bg,
                        focused=True,
                        preserve_last=True,
                    )
                else:
                    _paint_key_hints(
                        canvas,
                        x,
                        hint_y,
                        w,
                        theme,
                        [*navigation, *actions],
                        background=bg,
                        focused=True,
                        preserve_last=True,
                    )

    def _max_scroll(self) -> int:
        if self.rect.empty:
            return 0
        lines, _header_and_tabs, body_h, _inner_w, _show_sb = self._layout_for_viewport(
            self.rect.width, self.rect.height
        )
        return max(0, len(lines) - body_h)

    def _scroll_to_thumb(self, top: int) -> None:
        height = self._body_h
        total = self._total_lines
        if height <= 0 or total <= height:
            return
        _thumb_top, size = _scrollbar_thumb(height, total, self._scroll)
        travel = height - size
        if travel > 0:
            self._scroll = round(min(travel, max(0, top)) * (total - height) / travel)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            if self._scrollbar_grab is not None:
                if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                    self._scrollbar_grab = None
                    return True
                if event.action is MouseAction.MOVE:
                    self._scroll_to_thumb(event.y - self._body_top - self._scrollbar_grab)
                    host.invalidate()
                    return True
            if event.action is MouseAction.SCROLL_UP:
                self._confirm_delete = False
                self._scroll = max(0, self._scroll - 3)
                host.invalidate()
                return True
            if event.action is MouseAction.SCROLL_DOWN:
                self._confirm_delete = False
                self._scroll = min(self._max_scroll(), self._scroll + 3)
                host.invalidate()
                return True
            if event.action is MouseAction.DOWN and event.button in (0, 1):
                for ty, x0, x1, tab_id in self._tab_hitboxes:
                    if event.y == ty and x0 <= event.x < x1:
                        self._confirm_delete = False
                        self._set_tab(tab_id)
                        host.invalidate()
                        return True
                if (
                    self._scrollbar_visible
                    and self._body_h > 0
                    and event.x >= self.rect.right - 2
                    and self._body_top <= event.y < self._body_top + self._body_h
                ):
                    rel_y = event.y - self._body_top
                    thumb_top, size = _scrollbar_thumb(self._body_h, self._total_lines, self._scroll)
                    if thumb_top <= rel_y < thumb_top + size:
                        self._scrollbar_grab = rel_y - thumb_top
                    else:
                        self._scroll_to_thumb(rel_y - size // 2)
                    host.invalidate()
                    return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            was_confirm_delete = self._confirm_delete
            if self._confirm_delete and key != "d":
                self._confirm_delete = False
                host.invalidate()
            if key == "escape":
                if was_confirm_delete:
                    # First Esc cancels the pending delete (as the banner's hint promises) without closing.
                    return True
                self._cancel_load()
                self._on_close()
                return True
            if key in ("down", "j"):
                self._scroll = min(self._max_scroll(), self._scroll + 1)
                host.invalidate()
                return True
            if key in ("up", "k"):
                self._scroll = max(0, self._scroll - 1)
                host.invalidate()
                return True
            if key in ("page_down", "space"):
                step = max(1, (self._body_h or max(1, self.rect.height - 4)) - 1)
                self._scroll = min(self._max_scroll(), self._scroll + step)
                host.invalidate()
                return True
            if key in ("page_up", "b"):
                step = max(1, (self._body_h or max(1, self.rect.height - 4)) - 1)
                self._scroll = max(0, self._scroll - step)
                host.invalidate()
                return True
            if key == "end" or _is_upper_key(event, "G"):
                self._scroll = self._max_scroll()
                host.invalidate()
                return True
            if key in ("home", "g"):
                self._scroll = 0
                host.invalidate()
                return True
            if key in ("2", "o") or _is_upper_key(event, "L"):
                self._set_tab("log")
                host.invalidate()
                return True
            if key == "1":
                self._set_tab("overview")
                host.invalidate()
                return True
            if key in ("tab", "right", "l"):
                idx = (_DETAIL_TABS.index(self._tab) + 1) % len(_DETAIL_TABS)
                self._set_tab(_DETAIL_TABS[idx])
                host.invalidate()
                return True
            if key in ("backtab", "left", "h"):
                idx = (_DETAIL_TABS.index(self._tab) - 1) % len(_DETAIL_TABS)
                self._set_tab(_DETAIL_TABS[idx])
                host.invalidate()
                return True
            if key == "r":
                self._refresh()
                host.invalidate()
                return True
            if key in ("x", "c") and self._task.status == "running" and self._on_cancel_task is not None:
                self._cancel_load()
                self._on_cancel_task(self._task)
                self._on_close()
                return True
            if key == "d" and self._on_delete_task is not None:
                if self._confirm_delete:
                    self._confirm_delete = False
                    self._cancel_load()
                    self._on_delete_task(self._task)
                    self._on_close()
                    return True
                self._confirm_delete = True
                host.invalidate()
                return True
            if key == "s" and self._on_open_worker is not None and self._task.daemon_session_id:
                self._on_open_worker(self._task)
                return True
        return False


class BotTasksWidget(Widget):
    """Interactive task list mounted inside the right sidebar for an active ``mode="bot"`` session."""

    def __init__(
        self,
        context: RightPanelContext,
        *,
        coordinator: BotCoordinator,
        on_edit_bot: Callable[[str], None] | None = None,
        on_connect_bot: Callable[[str], None] | None = None,
        bindings_store: BindingsStore | None = None,
        hub_is_running: Callable[[BindingsStore], bool] | None = None,
        store_root_provider: Callable[[Path], Path | None] | None = None,
        on_tasks_changed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._context = context
        self._coordinator = coordinator
        self._on_edit_bot = on_edit_bot
        self._on_connect_bot = on_connect_bot
        if bindings_store is None:
            from zettcode.im.bindings import BindingsStore as _BindingsStore

            bindings_store = _BindingsStore()
        self._bindings_store = bindings_store
        if hub_is_running is None:
            from zettcode.im.hub import hub_running as _hub_running

            hub_is_running = _hub_running
        self._hub_is_running = hub_is_running
        self._store_root_provider = store_root_provider
        self._on_tasks_changed = on_tasks_changed
        self._selected_task_id: str | None = None
        self._selected_section: _SectionId | None = None
        self._pending_delete_id: str | None = None
        self._scroll = 0
        self._follow_selection = True
        self._collapsed: set[str] = set()
        self._row_hitboxes: dict[int, _TaskRow] = {}
        self._channels_row_y: int | None = None
        self._hover_channels = False
        self._pointer: tuple[int, int] | None = None
        self._hover_target: _TaskRow | None = None
        self._pointer_cursor_active = False
        self._scrollbar_visible = False
        self._scrollbar_grab: int | None = None
        self._last_row_heights: list[int] = []
        self._last_list_y = 0
        self._last_list_h = 0
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._unmounted = False
        self._bot: BotRecord | None = None
        self._tasks: list[BotTask] = []
        self._bindings: list[ChannelBinding] = []
        self._channel_status: dict[str, BindingRuntimeStatus] = {}
        self._hub_alive = False
        self._channels_stamp: tuple[str | None, tuple[int, int, int], tuple[int, int, int], bool] = (
            None,
            (-1, -1, -1),
            (-1, -1, -1),
            False,
        )
        self._loading = True
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_requested = False
        self._ledger_poll_interval = TASKS_LEDGER_POLL_INTERVAL
        self._ledger_watch_task: asyncio.Task[None] | None = None
        self._watched_ledger: tuple[str, tuple[int, int, int] | None] | None = None
        self._detail_widgets: list[BotTaskDetailWidget] = []
        self._unsubscribe: Callable[[], None] | None = coordinator.subscribe(self._on_bot_changed)
        self._refresh_snapshot()

    @property
    def bot_name(self) -> str | None:
        return self._bot.name if self._bot is not None else None

    @property
    def focusable(self) -> bool:
        return True

    def update_context(self, context: RightPanelContext) -> None:
        """Refresh bound context when switching between Bot sessions."""
        changed = context.bot_id != self._context.bot_id
        self._context = context
        if changed:
            self._selected_task_id = None
            self._selected_section = None
            self._pending_delete_id = None
            self._scroll = 0
            self._follow_selection = True
            self._collapsed.clear()
            self._bot = None
            self._tasks = []
            self._bindings = []
            self._channel_status = {}
            self._channels_stamp = (None, (-1, -1, -1), (-1, -1, -1), False)
            self._loading = True
            self._watched_ledger = None
            self._refresh_snapshot()
        self.invalidate()

    def _on_bot_changed(self, bot_id: str) -> None:
        if self._context.bot_id == bot_id:
            self._refresh_snapshot()

    def _channels_fingerprint(
        self, bot_id: str | None
    ) -> tuple[str | None, tuple[int, int, int], tuple[int, int, int], bool]:
        if not bot_id:
            return (None, (0, 0, 0), (0, 0, 0), False)
        return (
            bot_id,
            self._bindings_store.fingerprint(),
            self._bindings_store.status_fingerprint(),
            self._hub_is_running(self._bindings_store),
        )

    def _load_channels(
        self, bot_id: str | None
    ) -> tuple[
        list[ChannelBinding],
        dict[str, BindingRuntimeStatus],
        bool,
        tuple[str | None, tuple[int, int, int], tuple[int, int, int], bool],
    ]:
        fp = self._channels_fingerprint(bot_id)
        if not bot_id:
            return [], {}, False, fp
        bindings = self._bindings_store.list_for_bot(bot_id)
        alive = fp[3]
        snap = self._bindings_store.read_status() if alive else None
        return bindings, (dict(snap.bindings) if snap is not None else {}), alive, fp

    def refresh_channels(self) -> None:
        """Immediately reload external IM channel bindings and live hub status for the active Bot."""
        if self._unmounted:
            return
        bindings, status, alive, fp = self._load_channels(self._context.bot_id)
        self._bindings = bindings
        self._channel_status = status
        self._hub_alive = alive
        self._channels_stamp = fp
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def _load_snapshot(self, bot_id: str | None) -> tuple[BotRecord | None, list[BotTask]]:
        bot = self._coordinator.registry.find(bot_id) if bot_id else None
        if bot is None:
            return None, []
        return bot, self._coordinator.list_tasks(bot.bot_id)

    def _ledger_stamp(self, bot_id: str | None) -> tuple[int, int, int] | None:
        """Return the shared ledger's cheap change fingerprint for ``bot_id``, or ``None`` when there is none."""
        if not bot_id:
            return None
        try:
            return self._coordinator.tasks.ledger_stamp(bot_id)
        except Exception:  # noqa: BLE001 - a transient ledger read failure must not stop the watcher
            return None

    def _refresh_snapshot(self) -> None:
        if self._unmounted:
            return
        self._refresh_requested = True
        if self._refresh_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A stand-alone widget can also be used without an event loop.
            bot_id = self._context.bot_id
            # Read the fingerprint before the snapshot: a write landing during the read leaves the recorded stamp
            # older than the file, so the watcher reloads once more instead of missing the change.
            stamp = self._ledger_stamp(bot_id)
            try:
                self._bot, self._tasks = self._load_snapshot(bot_id)
                self._bindings, self._channel_status, self._hub_alive, self._channels_stamp = self._load_channels(
                    bot_id
                )
                self._watched_ledger = (bot_id, stamp) if bot_id else None
            except (ZettCodeError, OSError) as error:
                self._bot, self._tasks = None, []
                self._context.notify(f"Could not load Bot tasks: {error}")
            self._loading = self._refresh_requested = False
            return

        async def _refresh() -> None:
            try:
                while self._refresh_requested:
                    self._refresh_requested = False
                    bot_id = self._context.bot_id
                    stamp = await asyncio.to_thread(self._ledger_stamp, bot_id)
                    bot, tasks = await asyncio.to_thread(self._load_snapshot, bot_id)
                    bindings, ch_status, alive, ch_fp = await asyncio.to_thread(self._load_channels, bot_id)
                    if not self._unmounted and bot_id == self._context.bot_id and not self._refresh_requested:
                        self._bot, self._tasks = bot, tasks
                        self._bindings, self._channel_status, self._hub_alive, self._channels_stamp = (
                            bindings,
                            ch_status,
                            alive,
                            ch_fp,
                        )
                        self._loading = False
                        self._watched_ledger = (bot_id, stamp) if bot_id else None
                        self._context.request_refresh()
                        self.invalidate()
            except (ZettCodeError, OSError) as error:
                if not self._unmounted:
                    self._loading = False
                    self._context.notify(f"Could not load Bot tasks: {error}")
                    self.invalidate()
            finally:
                self._refresh_task = None

        self._refresh_task = loop.create_task(_refresh())

    def on_mount(self) -> None:
        self._start_ledger_watch()

    def _start_ledger_watch(self) -> None:
        """Start polling the shared ledger for writes from another process while this panel is mounted."""
        if self._ledger_watch_task is not None or self._unmounted:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # A stand-alone widget has no event loop to poll on.
        self._ledger_watch_task = loop.create_task(self._watch_ledger())

    def _stop_ledger_watch(self) -> None:
        task, self._ledger_watch_task = self._ledger_watch_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _watch_ledger(self) -> None:
        """Reload the snapshot when the Bot's shared task ledger changed in another process."""
        try:
            while not self._unmounted:
                await asyncio.sleep(self._ledger_poll_interval)
                if self._unmounted:
                    return
                bot_id = self._context.bot_id
                stamp = await asyncio.to_thread(self._ledger_stamp, bot_id)
                ch_fp = await asyncio.to_thread(self._channels_fingerprint, bot_id)
                if self._unmounted or bot_id != self._context.bot_id:
                    continue  # Unmounted, or the context switched while the fingerprint was read: drop it.
                if ch_fp != self._channels_stamp:
                    bindings, ch_status, alive, ch_fp = await asyncio.to_thread(self._load_channels, bot_id)
                    if not self._unmounted and bot_id == self._context.bot_id:
                        self._bindings = bindings
                        self._channel_status = ch_status
                        self._hub_alive = alive
                        self._channels_stamp = ch_fp
                        self.invalidate()
                        if self.app is not None:
                            self.app.invalidate()
                watched = self._watched_ledger
                if watched is None or watched[0] != bot_id:
                    # First poll for this Bot: record the baseline the next poll compares against.
                    self._watched_ledger = (bot_id, stamp) if bot_id else None
                    continue
                if watched[1] == stamp:
                    continue
                # The ledger changed since the snapshot was loaded: reload it and let the shell refresh siblings
                # (the left-sidebar BOTS running counts) that read the same shared ledger.
                self._watched_ledger = (bot_id, stamp) if bot_id else None
                self._refresh_snapshot()
                self._reload_open_details()
                self._notify_tasks_changed(bot_id)
        except asyncio.CancelledError:
            raise

    def _reload_open_details(self) -> None:
        """Reload task detail overlays opened from this panel when the shared ledger changed."""
        for detail in list(self._detail_widgets):
            if not detail.reload_from_ledger():
                self._detail_widgets.remove(detail)

    def _notify_tasks_changed(self, bot_id: str) -> None:
        """Tell the host a background ledger change was picked up, so sibling views can refresh too."""
        callback = self._on_tasks_changed
        if callback is None or self._unmounted:
            return
        try:
            callback(bot_id)
        except Exception:  # noqa: BLE001 - a sibling refresh failure must not stop task auto-refresh
            logger.warning("bot_tasks_panel.tasks_changed_listener_failed", extra={"bot_id": bot_id}, exc_info=True)

    def _clear_pointer_cursor(self, host: Host | None = None) -> None:
        if self._pointer_cursor_active:
            self._pointer_cursor_active = False
            target = host if host is not None else self.app
            if target is not None:
                target.set_pointer_shape(None)

    def clear_hover(self, host: Host) -> None:
        """Clear row hover highlight and pointer cursor when the pointer leaves the panel."""
        if (
            self._pointer is not None
            or self._hover_target is not None
            or self._hover_channels
            or self._pointer_cursor_active
        ):
            had_visual = self._hover_target is not None or self._hover_channels or self._pointer_cursor_active
            self._pointer = None
            self._hover_target = None
            self._hover_channels = False
            self._clear_pointer_cursor(host)
            if had_visual:
                host.invalidate()

    def on_unmount(self) -> None:
        self._unmounted = True
        self._stop_ledger_watch()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        self._detail_widgets.clear()
        self._pointer = None
        self._hover_target = None
        self._scrollbar_grab = None
        self._clear_pointer_cursor()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        # Do not cancel in-flight coordinator mutations (e.g. cancel_task) on unmount so a stopped daemon
        # never leaves its ledger entry stuck as running. Clear references as tasks finish.
        self._background_tasks.clear()

    def _rows(self) -> tuple[list[_TaskRow], dict[str, int], bool]:
        bot_id = self._context.bot_id
        counts: dict[str, int] = {status: 0 for status in _SECTION_ORDER}
        if not bot_id:
            return [_TaskRow("empty", label="No Bot linked to this session")], counts, False
        if self._loading:
            return [_TaskRow("empty", label="Loading Bot tasks…")], counts, False
        bot = self._bot
        if bot is None:
            return [_TaskRow("empty", label=f"Bot '{bot_id}' not registered")], counts, False
        groups: dict[str, list[BotTask]] = {status: [] for status in _SECTION_ORDER}
        for task in self._tasks:
            if task.status in groups:
                groups[task.status].append(task)
        counts = {status: len(groups[status]) for status in _SECTION_ORDER}
        rows: list[_TaskRow] = []
        for status in _SECTION_ORDER:
            items = groups[status]
            if not items:
                continue
            rows.append(_TaskRow("section", f"{_SECTION_TITLES[status]} ({len(items)})", section=status))
            if status in self._collapsed:
                continue
            # The store returns tasks oldest first; the panel shows newest first inside every section.
            for task in reversed(items):
                rows.append(_TaskRow("task", task.title, section=status, task=task))
        return rows, counts, True

    @staticmethod
    def _task_row_match(row: _TaskRow, other: _TaskRow) -> bool:
        if row.kind != other.kind or row.section != other.section:
            return False
        if row.kind == "task":
            return row.task is not None and other.task is not None and row.task.task_id == other.task.task_id
        return row.label == other.label

    def _interactive_rows(self, rows: list[_TaskRow]) -> list[_TaskRow]:
        return [row for row in rows if row.kind in ("section", "task")]

    def _selected_row(self, rows: list[_TaskRow]) -> _TaskRow | None:
        interactive = self._interactive_rows(rows)
        if not interactive:
            self._selected_task_id = None
            self._selected_section = None
            return None
        if self._selected_task_id is not None:
            for row in interactive:
                if row.kind == "task" and row.task is not None and row.task.task_id == self._selected_task_id:
                    return row
            self._selected_task_id = None
        if self._selected_section is not None:
            for row in interactive:
                if row.kind == "section" and row.section == self._selected_section:
                    return row
            self._selected_section = None
        for row in interactive:
            if row.kind == "task" and row.task is not None:
                self._selected_task_id = row.task.task_id
                return row
        first = interactive[0]
        if first.kind == "section":
            self._selected_section = first.section
        return first

    def _selected_task(self, rows: list[_TaskRow]) -> BotTask | None:
        sel = self._selected_row(rows)
        return sel.task if sel is not None and sel.kind == "task" else None

    def _schedule_cancel(self, task: BotTask) -> None:
        if not self._context.bot_id or self._unmounted:
            return
        bot_id = self._context.bot_id

        async def _run() -> None:
            try:
                result = await self._coordinator.cancel_task(bot_id, task.task_id)
                if not self._unmounted:
                    self._context.notify(f"Cancelled task {result.task_id}: {result.title}")
            except (ZettCodeError, ValueError, OSError) as error:
                if not self._unmounted:
                    self._context.notify(f"Could not cancel {task.task_id}: {error}")
            except Exception as error:  # noqa: BLE001 - an unexpected worker-stop failure still surfaces in the UI
                if not self._unmounted:
                    self._context.notify(f"Could not cancel {task.task_id}: {error}")
            finally:
                if not self._unmounted:
                    self._refresh_snapshot()
                    self._context.request_refresh()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bg = loop.create_task(_run())
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)

    def _schedule_delete(self, task: BotTask) -> None:
        if not self._context.bot_id or self._unmounted:
            return
        bot_id = self._context.bot_id
        if self._selected_task_id == task.task_id:
            self._selected_task_id = None

        async def _run() -> None:
            try:
                result = await self._coordinator.delete_task(bot_id, task.task_id)
                if not self._unmounted:
                    self._context.notify(f"Deleted task {result.task_id}: {result.title}")
            except (ZettCodeError, ValueError, OSError) as error:
                if not self._unmounted:
                    self._context.notify(f"Could not delete {task.task_id}: {error}")
            except Exception as error:  # noqa: BLE001 - surface an unexpected delete failure in the UI
                if not self._unmounted:
                    self._context.notify(f"Could not delete {task.task_id}: {error}")
            finally:
                if not self._unmounted:
                    self._refresh_snapshot()
                    self._context.request_refresh()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bg = loop.create_task(_run())
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)

    def _open_worker(self, task: BotTask) -> None:
        """Ask the shell to switch to the task's worker session, which holds the whole conversation."""
        open_session = self._context.open_session
        session_id = task.daemon_session_id
        if not session_id:
            self._context.notify("This task has no worker session yet.")
            return
        if open_session is None:
            self._context.notify("This host cannot open worker sessions.")
            return
        # The host closes this panel's overlays when it accepts the switch; closing them here as well would
        # close twice.
        open_session(session_id)

    def _open_details(self, task: BotTask, *, initial_tab: DetailTab = "overview") -> None:
        bot_id = self._context.bot_id

        def _reload_task() -> BotTask | None:
            if not bot_id:
                return None
            try:
                return self._coordinator.get_task(bot_id, task.task_id)
            except Exception:  # noqa: BLE001 - a task deleted while its detail is open simply stops reloading
                return None

        store_root = self._coordinator.store_root
        if store_root is None and self._store_root_provider is not None:
            store_root = self._store_root_provider(self._context.workspace)
        workspace = self._context.workspace

        def _load_transcript(item: BotTask) -> WorkerTranscript:
            from zettcode.config import load_config

            root = store_root if store_root is not None else load_config(workspace, require_models=False).store
            return read_worker_transcript(item, store_root=root)

        def _load_daemon(item: BotTask) -> DaemonInfo | None:
            return find_daemon(item.daemon_session_id)

        detail: BotTaskDetailWidget | None = None

        def _close() -> None:
            if detail is not None and detail in self._detail_widgets:
                self._detail_widgets.remove(detail)
            self._context.close_modal()

        detail = BotTaskDetailWidget(
            task,
            on_close=_close,
            on_cancel_task=self._schedule_cancel,
            on_delete_task=self._schedule_delete,
            on_open_worker=self._open_worker,
            initial_tab=initial_tab,
            task_reloader=_reload_task,
            transcript_loader=_load_transcript,
            daemon_loader=_load_daemon,
        )
        self._detail_widgets.append(detail)
        self._context.open_modal(detail)

    @staticmethod
    def _footer_rows(height: int) -> int:
        if height >= 10:
            return 3
        if height >= 7:
            return 2
        if height >= 5:
            return 1
        return 0

    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 34
        h = constraints.max_height if constraints.max_height is not None else 12
        return constraints.constrain(Size(w, h))

    @staticmethod
    def _summary_text(counts: dict[str, int]) -> str:
        parts = [f"{counts.get(status, 0)} {status}" for status in _SECTION_ORDER if counts.get(status, 0)]
        return " · ".join(parts) if parts else "No tasks yet"

    def _compact_summary_spans(self, counts: dict[str, int], *, bg: str) -> tuple[Span, ...]:
        theme = self.theme
        icons = self.icons
        status_meta: tuple[tuple[_SectionId, str, str], ...] = (
            ("running", icons.task_running, theme.accent_bright),
            ("completed", icons.task_completed, theme.addition),
            ("failed", icons.task_failed, theme.error),
            ("cancelled", icons.task_cancelled, theme.muted),
        )
        spans: list[Span] = []
        for status, glyph, fg in status_meta:
            count = counts.get(status, 0)
            if not count:
                continue
            if spans:
                spans.append(Span(" ", Style(background=bg)))
            spans.append(Span(f"{count}{glyph}", Style(foreground=fg, background=bg, bold=status == "running")))
        if not spans:
            return (Span("No tasks yet", Style(foreground=theme.muted, background=bg)),)
        return tuple(spans)

    def _summary_spans(self, counts: dict[str, int], *, bg: str) -> tuple[Span, ...]:
        theme = self.theme
        status_meta: tuple[tuple[_SectionId, str, bool], ...] = (
            ("running", theme.accent_bright, True),
            ("completed", theme.addition, False),
            ("failed", theme.error, True),
            ("cancelled", theme.muted, False),
        )
        spans: list[Span] = []
        for status, fg, is_bold in status_meta:
            count = counts.get(status, 0)
            if not count:
                continue
            if spans:
                spans.append(Span(" · ", Style(foreground=theme.muted, background=bg)))
            spans.append(Span(f"{count} {status}", Style(foreground=fg, background=bg, bold=is_bold)))
        if not spans:
            return (Span("No tasks yet", Style(foreground=theme.muted, background=bg)),)
        return tuple(spans)

    def _paint_summary(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        w: int,
        counts: dict[str, int],
        *,
        available: bool,
        scroll_note: str = "",
    ) -> None:
        theme = self.theme
        bg = theme.surface
        canvas.fill(x, y, w, 1, Style(background=bg))
        if not available:
            return
        right_end = x + w
        if scroll_note:
            note_w = display_width(scroll_note)
            if w >= note_w + 10:
                nx = right_end - note_w - 1
                canvas.draw_text(nx, y, scroll_note, Style(foreground=theme.muted, background=bg), max_width=note_w)
                right_end = nx - 1
        summary_x = x + 1
        if summary_x >= right_end:
            return
        left_budget = right_end - summary_x
        full = self._summary_text(counts)
        if display_width(full) <= left_budget:
            canvas.draw_spans(summary_x, y, self._summary_spans(counts, bg=bg), max_width=left_budget)
            return
        compact = self._compact_summary_spans(counts, bg=bg)
        canvas.draw_spans(summary_x, y, compact, max_width=left_budget)

    def _section_accent(self, section: _SectionId | None) -> str:
        theme = self.theme
        if section == "running":
            return theme.accent_bright
        if section == "completed":
            return theme.addition
        if section == "failed":
            return theme.error
        if section == "cancelled":
            return theme.muted
        return theme.accent

    def _paint_footer(
        self,
        canvas: Canvas,
        x: int,
        w: int,
        footer_rows: int,
        *,
        focused: bool,
        selected: BotTask | None,
    ) -> None:
        theme = self.theme
        footer_bg = theme.surface
        start_y = self.rect.bottom - footer_rows
        if footer_rows >= 3:
            canvas.draw_text(
                x,
                start_y,
                "─" * w,
                Style(
                    foreground=blend(theme.border, theme.accent, 0.45) if focused else theme.border,
                    background=footer_bg,
                ),
                max_width=w,
            )
            content_y = start_y + 1
            content_rows = 2
        else:
            content_y = start_y
            content_rows = footer_rows

        can_cancel = selected is not None and selected.status == "running"
        can_worker = (
            selected is not None and selected.daemon_session_id is not None and self._context.open_session is not None
        )
        pending_delete = selected is not None and self._pending_delete_id == selected.task_id
        stop_tone = "error" if can_cancel else "muted"
        delete_tone = "error" if pending_delete else ("muted" if selected is None else None)

        if focused:
            if selected is not None:
                top_hints: list[_HintSpec] = [
                    ("↑↓", "nav", None),
                    ("Enter", "view", None),
                    ("x", "stop", stop_tone),
                ]
                if can_worker:
                    top_hints.append(("s", "worker", None))
                bottom_hints: list[_HintSpec] = [
                    ("←→", "fold", None),
                    ("d", "confirm" if pending_delete else "del", delete_tone),
                    ("r", "sync", None),
                ]
            else:
                top_hints = [
                    ("↑↓", "nav", None),
                    ("←→", "fold", "accent"),
                    ("Enter", "toggle", None),
                ]
                bottom_hints = [("r", "sync", None)]
            if self._on_connect_bot is not None and self._context.bot_id:
                bottom_hints.append(("b", "connect", None))
            if self._on_edit_bot is not None and self._context.bot_id:
                bottom_hints.append(("e", "edit", None))
            bottom_hints.append(("[ ]", "size", None))
            bottom_hints.append(("Esc", "back", None))
        else:
            top_hints = [
                ("Ctrl+X i", "focus", "accent"),
                ("Ctrl+X r", "hide", None),
            ]
            bottom_hints = [
                ("Enter", "view", None),
                ("x", "stop", stop_tone),
                ("d", "confirm" if pending_delete else "del", delete_tone),
                ("r", "sync", None),
            ]

        if pending_delete and focused and selected is not None:
            confirm_bg = blend(footer_bg, theme.error, 0.16)
            confirm_hints: list[_HintSpec] = [
                ("d", "confirm", "error"),
                ("Esc", "cancel", None),
            ]
            if content_rows >= 2:
                right_limit = x + w
                canvas.fill(x, content_y, w, 1, Style(background=footer_bg))
                fill_x = x + 1
                fill_w = min(max(0, w - 2), right_limit - fill_x)
                if fill_x < right_limit and fill_w > 0:
                    canvas.fill(fill_x, content_y, fill_w, 1, Style(background=confirm_bg))
                draw_x = x + 2
                if draw_x < right_limit:
                    draw_w = min(max(1, w - 4), right_limit - draw_x)
                    canvas.draw_text(
                        draw_x,
                        content_y,
                        truncate(f"Delete {selected.task_id}?", draw_w, ellipsis=ELLIPSIS),
                        Style(foreground=theme.error, background=confirm_bg, bold=True),
                        max_width=draw_w,
                    )
                _paint_key_hints(
                    canvas,
                    x,
                    content_y + 1,
                    w,
                    theme,
                    confirm_hints,
                    background=confirm_bg,
                    focused=True,
                    preserve_last=True,
                )
            else:
                _paint_key_hints(
                    canvas,
                    x,
                    content_y,
                    w,
                    theme,
                    confirm_hints,
                    background=confirm_bg,
                    focused=True,
                    preserve_last=True,
                )
            return

        if content_rows >= 2:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)
            _paint_key_hints(
                canvas,
                x,
                content_y + 1,
                w,
                theme,
                bottom_hints,
                background=footer_bg,
                focused=focused,
                preserve_last=focused,
            )
        else:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)

    @staticmethod
    def _format_task_meta(task: BotTask, content_w: int) -> str:
        """Format ``id · model · effort`` preserving effort when a long model name would crowd it out."""
        meta_parts = [task.task_id]
        if task.model:
            meta_parts.append(task.model)
        if task.effort:
            meta_parts.append(task.effort)
        meta = " · ".join(meta_parts)
        if display_width(meta) > content_w and task.model and task.effort:
            fixed_w = display_width(f"{task.task_id} ·  · {task.effort}")
            model_budget = content_w - fixed_w
            if model_budget >= 5:
                meta = f"{task.task_id} · {truncate(task.model, model_budget, ellipsis=ELLIPSIS)} · {task.effort}"
        return truncate(meta, content_w, ellipsis=ELLIPSIS)

    @staticmethod
    def _card_content_width(row_w: int) -> int:
        inset = 1 if row_w >= 12 else 0
        cw = max(1, row_w - inset * 2)
        return max(1, cw - 4)

    @staticmethod
    def _task_row_layout(
        task: BotTask,
        row_w: int,
        *,
        selected: bool,
    ) -> tuple[list[str], str, list[str], bool, bool]:
        """Lay out one task row into ``(title_lines, meta, note_lines, title_clipped, note_clipped)``."""
        content_w = BotTasksWidget._card_content_width(row_w)
        clean_title = " ".join(task.title.replace("\r\n", "\n").replace("\r", "\n").splitlines())
        wrapped_title = wrap_words(clean_title, content_w) or [""]
        title_lines, title_clipped = _clamp_wrapped_lines(wrapped_title, 2, content_w)

        meta = BotTasksWidget._format_task_meta(task, content_w)

        note_lines: list[str] = []
        note_clipped = False
        clean_note = " ".join(task.note.strip().split())
        if clean_note and content_w >= 8:
            note_w = max(1, content_w - 2)
            wrapped_note = wrap_words(clean_note, note_w) or [""]
            max_note_lines = 2 if (selected and row_w >= 26) else 1
            note_lines, note_clipped = _clamp_wrapped_lines(wrapped_note, max_note_lines, note_w)
        return title_lines, meta, note_lines, title_clipped, note_clipped

    @classmethod
    def _row_height(cls, row: _TaskRow, row_w: int, *, selected_task_id: str | None) -> int:
        if row.kind != "task" or row.task is None:
            return 1
        is_sel = selected_task_id is not None and row.task.task_id == selected_task_id
        title_lines, _meta, note_lines, _tc, _nc = cls._task_row_layout(row.task, row_w, selected=is_sel)
        return len(title_lines) + 1 + len(note_lines)

    @classmethod
    def _row_heights(cls, rows: Sequence[_TaskRow], row_w: int, *, selected_task_id: str | None) -> list[int]:
        return [cls._row_height(row, row_w, selected_task_id=selected_task_id) for row in rows]

    @staticmethod
    def _visible_scroll(row_heights: Sequence[int], sel_idx: int, scroll: int, height: int) -> int:
        if not row_heights:
            return 0
        scroll = max(0, min(scroll, len(row_heights) - 1))
        if sel_idx < scroll:
            return sel_idx
        used = sum(row_heights[i] for i in range(scroll, sel_idx))
        sel_h = row_heights[sel_idx]
        if used + sel_h <= height:
            return scroll
        remaining = height - sel_h
        new_scroll = sel_idx
        j = sel_idx - 1
        while j >= 0 and remaining > 0:
            if row_heights[j] <= remaining:
                remaining -= row_heights[j]
                new_scroll = j
                j -= 1
            else:
                break
        return new_scroll

    @staticmethod
    def _max_scroll(row_heights: Sequence[int], height: int) -> int:
        """Return the largest first-row index whose suffix still fills ``height`` cells."""
        if height <= 0 or not row_heights:
            return 0
        used = 0
        for index in range(len(row_heights) - 1, -1, -1):
            used += row_heights[index]
            if used >= height:
                return index
        return 0

    def _header_rows(self, height: int, *, available: bool) -> int:
        return 2 if (available and height >= 6) else 1

    def _list_height(self) -> int:
        if self.rect.empty:
            return 0
        header_rows = self._header_rows(self.rect.height, available=not self._loading and self._bot is not None)
        return max(0, self.rect.height - header_rows - self._footer_rows(self.rect.height))

    def _paint_channels_strip(self, canvas: Canvas, x: int, y: int, w: int) -> None:
        """Paint the Bot's linked external IM channels as a clean inset pill below the summary bar."""
        theme = self.theme
        surface = theme.surface
        canvas.fill(x, y, w, 1, Style(background=surface))
        right_limit = x + w
        inset = 1 if w >= 14 else 0
        cx = x + inset
        cw = min(max(1, w - inset * 2), right_limit - cx)
        bg = blend(theme.surface_alt, theme.accent, 0.14) if self._hover_channels else theme.surface_alt
        if cw > 0:
            canvas.fill(cx, y, cw, 1, Style(background=bg))
        inner_x = cx + 1
        if inner_x >= right_limit:
            return
        inner_w = min(max(1, cw - 2), right_limit - inner_x)
        if not self._bindings:
            text = "⇄ Channels: none · /connect" if inner_w >= 28 else "⇄ /connect"
            fg = theme.accent_bright if self._hover_channels else theme.muted
            canvas.draw_text(
                inner_x,
                y,
                truncate(text, inner_w, ellipsis=ELLIPSIS),
                Style(foreground=fg, background=bg),
                max_width=inner_w,
            )
            return

        pending_total = sum(len(b.active_pending_pairs()) for b in self._bindings)
        badge = f"{pending_total} pair" if pending_total else ""
        badge_w = display_width(badge) + 1 if badge else 0
        left_budget = min(max(1, inner_w - badge_w), right_limit - inner_x)
        use_short = left_budget < 32
        from zettcode.im.adapter import PLATFORM_META

        spans: list[Span] = [Span("⇄ ", Style(foreground=theme.accent_bright, background=bg, bold=True))]
        for idx, binding in enumerate(self._bindings):
            if idx:
                spans.append(Span(" · ", Style(foreground=theme.muted, background=bg)))
            meta = PLATFORM_META.get(binding.platform)
            label = (meta.short_label if use_short else meta.title) if meta is not None else binding.platform
            live = self._channel_status.get(binding.binding_id) if self._hub_alive else None
            if not binding.enabled:
                dot, fg = "○", theme.muted
            elif not self._hub_alive or live is None:
                dot, fg = "◐", theme.warning
            elif live.state == "connected":
                dot, fg = "●", theme.addition
            elif live.state == "error":
                dot, fg = "✕", theme.error
            else:
                dot, fg = "◐", theme.warning
            spans.append(Span(f"{dot} ", Style(foreground=fg, background=bg, bold=True)))
            spans.append(Span(label, Style(foreground=theme.text, background=bg)))
        canvas.draw_spans(inner_x, y, tuple(spans), max_width=left_budget)
        if badge and inner_w >= badge_w + 8:
            canvas.draw_text(
                cx + cw - 1 - display_width(badge),
                y,
                badge,
                Style(foreground=theme.warning, background=bg, bold=True),
                max_width=display_width(badge),
            )

    def _row_index(self, rows: Sequence[_TaskRow], row: _TaskRow | None) -> int | None:
        if row is None:
            return None
        return next((index for index, item in enumerate(rows) if self._task_row_match(item, row)), None)

    def _paint_section_row(
        self,
        canvas: Canvas,
        x: int,
        ry: int,
        w: int,
        row: _TaskRow,
        *,
        focused: bool,
        selected_row: _TaskRow | None,
        hovered: bool,
    ) -> None:
        theme = self.theme
        icons = self.icons
        surface = theme.surface
        sec_fg = self._section_accent(row.section)
        is_sec_selected = (
            selected_row is not None and selected_row.kind == "section" and row.section == selected_row.section
        )
        is_sec_focused = focused and is_sec_selected
        right_limit = x + w
        inset = 1 if w >= 12 else 0
        cx = x + inset
        cw = min(max(1, w - inset * 2), right_limit - cx)
        if is_sec_focused:
            bg = theme.selection
        elif is_sec_selected or hovered:
            bg = theme.surface_alt
        else:
            bg = surface
        arrow = icons.chevron_right if row.section in self._collapsed else icons.chevron_down
        canvas.fill(x, ry, w, 1, Style(background=surface))
        if bg != surface and cw > 0:
            canvas.fill(cx, ry, cw, 1, Style(background=bg))

        inner_x = cx + 1
        if inner_x >= right_limit:
            return
        inner_w = min(max(1, cw - 2), right_limit - inner_x)
        arrow_txt = f"{arrow} "
        label_txt = truncate(row.label, max(1, inner_w - display_width(arrow_txt)), ellipsis=ELLIPSIS)
        spans: list[Span] = [
            Span(
                arrow_txt,
                Style(foreground=theme.accent_bright if is_sec_focused else sec_fg, background=bg, bold=True),
            ),
            Span(
                label_txt,
                Style(
                    foreground=theme.text if (hovered or is_sec_focused) else sec_fg,
                    background=bg,
                    bold=True,
                ),
            ),
        ]
        used = display_width(arrow_txt) + display_width(label_txt)
        rem_rule = inner_w - used - 1
        if bg == surface and rem_rule >= 3:
            spans.append(
                Span(" " + ("─" * rem_rule), Style(foreground=blend(theme.border, sec_fg, 0.25), background=bg))
            )
        canvas.draw_spans(inner_x, ry, tuple(spans), max_width=inner_w)

    def _paint_task_row(
        self,
        canvas: Canvas,
        x: int,
        ry: int,
        w: int,
        task: BotTask,
        *,
        selected: bool,
        focused: bool,
        hovered: bool,
        max_rows: int | None = None,
    ) -> tuple[int, bool, bool]:
        theme = self.theme
        surface = theme.surface
        title_lines, meta, note_lines, title_clipped, note_clipped = self._task_row_layout(
            task, w, selected=selected and focused
        )
        full_h = len(title_lines) + 1 + len(note_lines)
        row_h = min(full_h, max_rows) if max_rows is not None else full_h
        if row_h <= 0:
            return 0, title_clipped, note_clipped

        if selected and focused:
            row_bg = theme.selection
        elif selected:
            row_bg = theme.surface_alt
        elif hovered:
            row_bg = blend(surface, theme.surface_alt, 0.60)
        else:
            row_bg = surface

        right_limit = x + w
        inset = 1 if w >= 12 else 0
        cx = x + inset
        cw = min(max(1, w - inset * 2), right_limit - cx)
        inner_x = cx + 1
        inner_w = min(max(1, cw - 2), max(0, right_limit - inner_x))
        content_x = inner_x + 2
        content_w = min(max(1, cw - 4), max(0, right_limit - content_x))

        canvas.fill(x, ry, w, row_h, Style(background=surface))
        if row_bg != surface and cw > 0:
            canvas.fill(cx, ry, cw, row_h, Style(background=row_bg))

        glyph, glyph_fg = self._task_glyph(task)
        if selected or hovered or task.status == "running":
            title_fg = theme.text
        elif task.status == "failed":
            title_fg = theme.error
        elif task.status == "completed":
            title_fg = blend(theme.subtle, theme.text, 0.55)
        else:
            title_fg = theme.muted
        title_style = Style(foreground=title_fg, background=row_bg, bold=selected or task.status == "running")

        duration_tag = ""
        if cw >= 28 and len(title_lines) == 1 and task.created_at > 0 and task.updated_at - task.created_at >= 1.0:
            cand = _format_elapsed(task.updated_at - task.created_at)
            if display_width(title_lines[0]) + 2 + display_width(cand) <= content_w:
                duration_tag = cand

        cur_y = ry
        limit_y = ry + row_h
        for t_idx, title_line in enumerate(title_lines):
            if cur_y >= limit_y:
                return row_h, True, note_clipped
            if t_idx == 0:
                if inner_x < right_limit and inner_w > 0:
                    title_budget = max(1, content_w - (display_width(duration_tag) + 1 if duration_tag else 0))
                    canvas.draw_spans(
                        inner_x,
                        cur_y,
                        (
                            Span(glyph, Style(foreground=glyph_fg, background=row_bg, bold=True)),
                            Span(" ", Style(background=row_bg)),
                            Span(truncate(title_line, title_budget, ellipsis=ELLIPSIS), title_style),
                        ),
                        max_width=inner_w,
                    )
                    if duration_tag:
                        dur_w = display_width(duration_tag)
                        dur_fg = blend(theme.subtle, theme.text, 0.55) if selected else theme.muted
                        canvas.draw_text(
                            cx + cw - 1 - dur_w,
                            cur_y,
                            duration_tag,
                            Style(foreground=dur_fg, background=row_bg),
                            max_width=dur_w,
                        )
            elif content_x < right_limit and content_w > 0:
                canvas.draw_text(
                    content_x,
                    cur_y,
                    truncate(title_line, content_w, ellipsis=ELLIPSIS),
                    title_style,
                    max_width=content_w,
                )
            cur_y += 1

        if cur_y >= limit_y:
            return row_h, title_clipped, bool(note_lines) or note_clipped
        meta_fg = blend(theme.subtle, theme.text, 0.50) if selected else theme.muted
        if content_x < right_limit and content_w > 0:
            canvas.draw_text(
                content_x,
                cur_y,
                meta,
                Style(foreground=meta_fg, background=row_bg),
                max_width=content_w,
            )
        cur_y += 1

        note_fg = (
            theme.error
            if task.status == "failed"
            else (blend(theme.subtle, theme.text, 0.65) if selected else theme.subtle)
        )
        if task.status == "completed":
            note_lead, note_lead_fg = "✓ ", theme.addition
        elif task.status == "failed":
            note_lead, note_lead_fg = "✕ ", theme.error
        else:
            note_lead, note_lead_fg = "↳ ", theme.muted
        for n_idx, note_line in enumerate(note_lines):
            if cur_y >= limit_y:
                return row_h, title_clipped, True
            if content_x < right_limit and content_w > 0:
                prefix = note_lead if n_idx == 0 else "  "
                canvas.draw_spans(
                    content_x,
                    cur_y,
                    (
                        Span(prefix, Style(foreground=note_lead_fg, background=row_bg)),
                        Span(
                            truncate(note_line, max(1, content_w - 2), ellipsis=ELLIPSIS),
                            Style(foreground=note_fg, background=row_bg),
                        ),
                    ),
                    max_width=content_w,
                )
            cur_y += 1
        return row_h, title_clipped, note_clipped

    def _paint_empty_state(self, canvas: Canvas, x: int, top_y: int, w: int, body_h: int) -> None:
        theme = self.theme
        bg = theme.surface
        right_limit = x + w
        draw_x = x + 2
        if draw_x >= right_limit:
            return
        inner_w = min(max(1, w - 4), right_limit - draw_x)
        cy = top_y + (1 if body_h >= 6 else 0)
        if cy >= top_y + body_h:
            return
        canvas.draw_spans(
            draw_x,
            cy,
            (
                Span("◌ ", Style(foreground=theme.muted, background=bg)),
                Span(
                    truncate("No tasks yet", max(1, inner_w - 2), ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg, bold=True),
                ),
            ),
            max_width=inner_w,
        )
        cy += 1
        for line in wrap_words("Tasks dispatched by this Bot appear here.", inner_w)[:3]:
            if cy >= top_y + body_h:
                break
            canvas.draw_text(draw_x, cy, line, Style(foreground=theme.muted, background=bg), max_width=inner_w)
            cy += 1

    def _paint_selected_preview(
        self,
        canvas: Canvas,
        x: int,
        top_y: int,
        w: int,
        spare_h: int,
        task: BotTask,
        *,
        title_clipped: bool,
        note_clipped: bool,
    ) -> None:
        """Use leftover vertical space below a short task list for a clean inset selected-task preview card."""
        if spare_h < 4 or w < 18:
            return
        theme = self.theme
        surface = theme.surface
        card_bg = theme.surface_alt
        pad_top = 1 if spare_h >= 5 else 0
        card_y = top_y + pad_top
        card_h = spare_h - pad_top
        inset = 1 if w >= 12 else 0
        card_x = x + inset
        card_w = max(1, w - inset * 2)
        inner_x = card_x + 1
        inner_w = max(1, card_w - 2)

        preview_lines: list[tuple[str, str, bool]] = []
        clean_title = " ".join(task.title.strip().split())
        if title_clipped and clean_title:
            for piece in wrap_words(clean_title, inner_w):
                preview_lines.append((piece, "text", True))
        if task.note.strip() and (note_clipped or (spare_h - pad_top) >= 6):
            note_text = " ".join(task.note.strip().split())
            note_tone = (
                "addition" if task.status == "completed" else ("error" if task.status == "failed" else "warning")
            )
            for i, piece in enumerate(wrap_words(f"Note: {note_text}", inner_w)):
                preview_lines.append((piece, note_tone if (i == 0 or task.status == "failed") else "subtle", False))
        prompt_clean = " ".join(task.prompt.strip().split())
        if prompt_clean:
            for piece in wrap_words(f"Prompt: {prompt_clean}", inner_w):
                preview_lines.append((piece, "subtle", False))
        if not preview_lines:
            return

        avail_card_h = spare_h - pad_top
        max_body = max(1, avail_card_h - 1)
        truncated_more = len(preview_lines) > max_body
        shown = preview_lines[:max_body]
        # Hug the card height tightly to its actual content instead of stretching an empty rectangle to the footer.
        card_h = min(avail_card_h, 1 + len(shown))

        canvas.fill(x, top_y, w, spare_h, Style(background=surface))
        canvas.fill(card_x, card_y, card_w, card_h, Style(background=card_bg))

        # Card header: tinted semantic status pill + task_id + optional duration.
        status_fg = _status_color(theme, task.status)
        status_pill = f" {_status_glyph(task.status)} {task.status.upper()} "
        status_bg = blend(card_bg, status_fg, 0.22)
        dur_text = (
            _format_elapsed(task.updated_at - task.created_at)
            if task.created_at > 0 and task.updated_at - task.created_at >= 1.0
            else ""
        )
        right_end = card_x + card_w - 1
        if (
            dur_text
            and inner_w >= display_width(status_pill) + display_width(task.task_id) + display_width(dur_text) + 4
        ):
            dur_w = display_width(dur_text)
            canvas.draw_text(
                right_end - dur_w,
                card_y,
                dur_text,
                Style(foreground=theme.muted, background=card_bg),
                max_width=dur_w,
            )
            right_end -= dur_w + 1

        head_budget = max(1, right_end - inner_x)
        canvas.draw_spans(
            inner_x,
            card_y,
            (
                Span(status_pill, Style(foreground=status_fg, background=status_bg, bold=True)),
                Span(" ", Style(background=card_bg)),
                Span(
                    truncate(task.task_id, max(1, head_budget - display_width(status_pill) - 1), ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=card_bg, bold=True),
                ),
            ),
            max_width=head_budget,
        )

        ell_w = display_width(ELLIPSIS)
        for idx, (text, tone, is_bold) in enumerate(shown):
            if truncated_more and idx == max_body - 1:
                trimmed = text.rstrip()
                if display_width(trimmed) + ell_w <= inner_w:
                    text = trimmed + ELLIPSIS
                else:
                    text = truncate(trimmed, max(1, inner_w - ell_w), ellipsis="") + ELLIPSIS
            fg = (
                theme.text
                if tone == "text"
                else (
                    theme.addition
                    if tone == "addition"
                    else (theme.error if tone == "error" else (theme.warning if tone == "warning" else theme.subtle))
                )
            )
            canvas.draw_text(
                inner_x,
                card_y + 1 + idx,
                truncate(text, inner_w, ellipsis=ELLIPSIS),
                Style(foreground=fg, background=card_bg, bold=is_bold),
                max_width=inner_w,
            )

    def render(self, canvas: Canvas) -> None:
        self._row_hitboxes.clear()
        self._scrollbar_visible = False
        if self.rect.empty:
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        canvas.fill(x, y, w, h, Style(background=theme.surface))
        rows, counts, available = self._rows()
        sel_row = self._selected_row(rows)
        selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None
        focused = self.app is not None and self.app.focused_widget() is self
        sel_task_id = selected.task_id if (focused and selected is not None) else None

        header_rows = self._header_rows(h, available=available)
        footer_rows = self._footer_rows(h)
        list_y = y + header_rows
        list_h = max(0, h - header_rows - footer_rows)

        row_heights = self._row_heights(rows, w, selected_task_id=sel_task_id)
        total_h = sum(row_heights)
        show_scrollbar = total_h > list_h and w >= 18 and list_h > 0
        row_w = max(1, w - 2) if show_scrollbar else w
        if show_scrollbar:
            row_heights = self._row_heights(rows, row_w, selected_task_id=sel_task_id)
            total_h = sum(row_heights)
        self._scrollbar_visible = show_scrollbar
        self._last_row_heights = row_heights
        self._last_list_y = list_y
        self._last_list_h = list_h

        sel_idx = self._row_index(rows, sel_row)
        if sel_idx is not None and list_h > 0 and self._follow_selection:
            self._scroll = self._visible_scroll(row_heights, sel_idx, self._scroll, list_h)
        max_scroll = self._max_scroll(row_heights, list_h)
        self._scroll = max(0, min(self._scroll, max_scroll))

        scroll_note = ""
        if show_scrollbar and rows:
            total_tasks = sum(1 for r in rows if r.kind == "task")
            if total_tasks > 0:
                if sel_row is not None and sel_row.kind == "task" and sel_row.task is not None:
                    task_rows = [r for r in rows if r.kind == "task" and r.task is not None]
                    pos = next(
                        (
                            i + 1
                            for i, r in enumerate(task_rows)
                            if r.task is not None and r.task.task_id == sel_row.task.task_id
                        ),
                        1,
                    )
                    scroll_note = f"{pos}/{total_tasks}"
                else:
                    pct = 100 if max_scroll == 0 else round(self._scroll * 100 / max_scroll)
                    scroll_note = f"{pct}%"

        self._paint_summary(canvas, x, y, w, counts, available=available, scroll_note=scroll_note)
        if header_rows >= 2:
            self._channels_row_y = y + 1
            self._paint_channels_strip(canvas, x, y + 1, w)
        else:
            self._channels_row_y = None

        pointer_inside = self._pointer is not None and self.rect.contains(self._pointer[0], self._pointer[1])
        idx = self._scroll
        ry = list_y
        sel_title_clipped = False
        sel_note_clipped = False
        if available and not rows and list_h > 0:
            self._paint_empty_state(canvas, x, list_y, w, list_h)
        while idx < len(rows) and ry < list_y + list_h:
            row = rows[idx]
            row_h = row_heights[idx]
            avail_h = (list_y + list_h) - ry
            if row_h > avail_h:
                if row.kind == "task" and row.task is not None and avail_h >= 2:
                    row_h = avail_h
                else:
                    break
            for offset in range(row_h):
                self._row_hitboxes[ry + offset] = row
            hovered = (
                pointer_inside
                and self._pointer is not None
                and (not show_scrollbar or self._pointer[0] < x + row_w)
                and self._row_hitboxes.get(self._pointer[1]) == row
            )
            if row.kind == "section":
                self._paint_section_row(
                    canvas,
                    x,
                    ry,
                    row_w,
                    row,
                    focused=focused,
                    selected_row=sel_row,
                    hovered=hovered,
                )
            elif row.kind == "empty":
                empty_x = x + 2
                empty_w = min(max(1, row_w - 2), x + row_w - empty_x)
                if empty_x < x + row_w and empty_w > 0:
                    canvas.draw_spans(
                        empty_x,
                        ry,
                        (
                            Span("◌ ", Style(foreground=theme.muted, background=theme.surface)),
                            Span(
                                truncate(row.label, max(1, empty_w - 2), ellipsis=ELLIPSIS),
                                Style(foreground=theme.muted, background=theme.surface),
                            ),
                        ),
                        max_width=empty_w,
                    )
            elif row.kind == "task" and row.task is not None:
                is_sel = selected is not None and row.task.task_id == selected.task_id
                painted_h, t_clip, n_clip = self._paint_task_row(
                    canvas,
                    x,
                    ry,
                    row_w,
                    row.task,
                    selected=is_sel,
                    focused=focused,
                    hovered=hovered,
                    max_rows=avail_h,
                )
                row_h = painted_h
                if is_sel:
                    sel_title_clipped = t_clip
                    sel_note_clipped = n_clip
            idx += 1
            ry += row_h

        if show_scrollbar:
            scroll_units_total = max(list_h + 1, total_h)
            scroll_units_top = sum(row_heights[: self._scroll])
            _paint_scrollbar(
                canvas, x + w - 1, list_y, list_h, scroll_units_total, scroll_units_top, theme, background=theme.surface
            )
        elif selected is not None and self._scroll == 0:
            spare_h = (list_y + list_h) - ry
            if spare_h >= 4:
                self._paint_selected_preview(
                    canvas,
                    x,
                    ry,
                    row_w,
                    spare_h,
                    selected,
                    title_clipped=sel_title_clipped,
                    note_clipped=sel_note_clipped,
                )

        if footer_rows:
            self._paint_footer(canvas, x, w, footer_rows, focused=focused, selected=selected)

    def _task_glyph(self, task: BotTask) -> tuple[str, str]:
        theme = self.theme
        icons = self.icons
        if task.status == "running":
            return icons.task_running, theme.accent_bright
        if task.status == "completed":
            return icons.task_completed, theme.addition
        if task.status == "failed":
            return icons.task_failed, theme.error
        return icons.task_cancelled, theme.muted

    def _scroll_to_thumb(self, top: int) -> None:
        height = self._last_list_h
        heights = self._last_row_heights
        if height <= 0 or not heights:
            return
        total_h = sum(heights)
        if total_h <= height:
            return
        _thumb_top, size = _scrollbar_thumb(height, total_h, sum(heights[: self._scroll]))
        travel = height - size
        if travel <= 0:
            return
        target_unit = round(min(travel, max(0, top)) * (total_h - height) / travel)
        acc = 0
        max_sc = self._max_scroll(heights, height)
        for i, rh in enumerate(heights):
            if acc >= target_unit or i >= max_sc:
                self._follow_selection = False
                self._scroll = min(i, max_sc)
                return
            acc += rh

    def _update_hover(self, event: MouseEvent, host: Host) -> None:
        inside = self.rect.contains(event.x, event.y)
        self._pointer = (event.x, event.y) if inside else None
        on_channels = (
            inside
            and self._channels_row_y is not None
            and event.y == self._channels_row_y
            and self._on_connect_bot is not None
            and bool(self._context.bot_id)
        )
        on_sb = self._scrollbar_visible and event.x >= self.rect.right - 2
        row = self._row_hitboxes.get(event.y) if (inside and not on_sb and not on_channels) else None
        clickable = on_channels or (row is not None and row.kind in ("section", "task"))
        target = row if (row is not None and row.kind in ("section", "task")) else None
        if clickable != self._pointer_cursor_active:
            self._pointer_cursor_active = clickable
            host.set_pointer_shape("pointer" if clickable else None)
        if target != self._hover_target or on_channels != self._hover_channels:
            self._hover_target = target
            self._hover_channels = on_channels
            host.invalidate()

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            if self._scrollbar_grab is not None:
                if event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
                    self._scrollbar_grab = None
                    return True
                if event.action is MouseAction.MOVE:
                    self._scroll_to_thumb(event.y - self._last_list_y - self._scrollbar_grab)
                    host.invalidate()
                    return True
            if event.action is MouseAction.SCROLL_UP:
                self._pending_delete_id = None
                self._follow_selection = False
                self._scroll = max(0, self._scroll - 2)
                host.invalidate()
                return True
            if event.action is MouseAction.SCROLL_DOWN:
                self._pending_delete_id = None
                self._follow_selection = False
                self._scroll += 2
                host.invalidate()
                return True
            if event.action is MouseAction.MOVE:
                self._update_hover(event, host)
                return False
            if event.action is MouseAction.DOWN and event.button in (0, 1):
                if not self.rect.contains(event.x, event.y):
                    return False
                host.focus(self)
                if (
                    self._scrollbar_visible
                    and self._last_list_h > 0
                    and event.x >= self.rect.right - 2
                    and self._last_list_y <= event.y < self._last_list_y + self._last_list_h
                ):
                    total_h = sum(self._last_row_heights)
                    rel_y = event.y - self._last_list_y
                    thumb_top, size = _scrollbar_thumb(
                        self._last_list_h, total_h, sum(self._last_row_heights[: self._scroll])
                    )
                    if thumb_top <= rel_y < thumb_top + size:
                        self._scrollbar_grab = rel_y - thumb_top
                    else:
                        self._scroll_to_thumb(rel_y - size // 2)
                    host.invalidate()
                    return True
                if (
                    self._channels_row_y is not None
                    and event.y == self._channels_row_y
                    and self._on_connect_bot is not None
                    and self._context.bot_id
                ):
                    self._on_connect_bot(self._context.bot_id)
                    return True
                row = self._row_hitboxes.get(event.y)
                if row is not None:
                    if row.kind == "section" and row.section is not None:
                        self._pending_delete_id = None
                        self._selected_task_id = None
                        self._selected_section = row.section
                        self._follow_selection = True
                        if row.section in self._collapsed:
                            self._collapsed.remove(row.section)
                        else:
                            self._collapsed.add(row.section)
                        host.invalidate()
                        return True
                    if row.kind == "task" and row.task is not None:
                        was_selected = self._selected_task_id == row.task.task_id
                        if self._pending_delete_id != row.task.task_id:
                            self._pending_delete_id = None
                        self._selected_task_id = row.task.task_id
                        self._selected_section = None
                        self._follow_selection = True
                        host.invalidate()
                        if was_selected:
                            self._open_details(row.task)
                        return True
                host.invalidate()
                return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            was_pending_delete = self._pending_delete_id is not None
            if was_pending_delete and key != "d":
                self._pending_delete_id = None
                host.invalidate()
            if key == "escape" and was_pending_delete:
                # First Esc cancels the pending delete (as the banner's hint promises) without leaving the panel.
                return True
            rows, _, _ = self._rows()
            interactive = self._interactive_rows(rows)
            sel_row = self._selected_row(rows)
            selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None

            if key in _REVEAL_KEYS and sel_row is not None:
                sel_idx = self._row_index(rows, sel_row)
                list_h = self._list_height()
                if sel_idx is not None and list_h > 0:
                    focused = self.app is not None and self.app.focused_widget() is self
                    sel_tid = selected.task_id if (focused and selected is not None) else None
                    eff_w = (
                        max(1, self.rect.width - (2 if self._scrollbar_visible else 0)) if not self.rect.empty else 34
                    )
                    heights = self._row_heights(rows, eff_w, selected_task_id=sel_tid)
                    self._scroll = min(self._scroll, self._max_scroll(heights, list_h))
                    target = self._visible_scroll(heights, sel_idx, self._scroll, list_h)
                    if target != self._scroll:
                        # The first row action after scrolling reveals its target rather than acting blindly.
                        self._scroll = target
                        self._follow_selection = True
                        host.invalidate()
                        return True

            def _select_interactive(target_row: _TaskRow) -> None:
                if target_row.kind == "task" and target_row.task is not None:
                    self._selected_task_id = target_row.task.task_id
                    self._selected_section = None
                else:
                    self._selected_task_id = None
                    self._selected_section = target_row.section
                self._follow_selection = True

            if key in ("down", "j") and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), -1)
                    if sel_row
                    else -1
                )
                _select_interactive(interactive[(idx + 1) % len(interactive)])
                host.invalidate()
                return True
            if key in ("up", "k") and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), 0)
                    if sel_row
                    else 0
                )
                _select_interactive(interactive[(idx - 1) % len(interactive)])
                host.invalidate()
                return True
            if (key == "end" or _is_upper_key(event, "G")) and interactive:
                _select_interactive(interactive[-1])
                host.invalidate()
                return True
            if key in ("home", "g") and interactive:
                _select_interactive(interactive[0])
                host.invalidate()
                return True
            if key == "page_down" and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), 0)
                    if sel_row
                    else 0
                )
                step = max(1, (self._list_height() or 6) // 3)
                _select_interactive(interactive[min(len(interactive) - 1, idx + step)])
                host.invalidate()
                return True
            if key == "page_up" and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), 0)
                    if sel_row
                    else 0
                )
                step = max(1, (self._list_height() or 6) // 3)
                _select_interactive(interactive[max(0, idx - step)])
                host.invalidate()
                return True
            if (key == "o" or _is_upper_key(event, "L")) and selected is not None:
                self._open_details(selected, initial_tab="log")
                return True
            if key in ("left", "h") and sel_row is not None:
                sec = sel_row.section
                if sec is not None:
                    self._collapsed.add(sec)
                    self._selected_task_id = None
                    self._selected_section = sec
                    self._follow_selection = True
                    host.invalidate()
                return True
            if key in ("right", "l") and sel_row is not None:
                if sel_row.kind == "section" and sel_row.section is not None:
                    sec = sel_row.section
                    if sec in self._collapsed:
                        self._collapsed.remove(sec)
                    else:
                        first_in_sec = next(
                            (r.task for r in rows if r.kind == "task" and r.section == sec and r.task is not None),
                            None,
                        )
                        if first_in_sec is not None:
                            self._selected_task_id = first_in_sec.task_id
                            self._selected_section = None
                    self._follow_selection = True
                    host.invalidate()
                    return True
                if selected is not None:
                    self._open_details(selected)
                    return True
            if key in ("enter", "space", "i") and sel_row is not None:
                if sel_row.kind == "section" and sel_row.section is not None and key != "i":
                    sec = sel_row.section
                    if sec in self._collapsed:
                        self._collapsed.remove(sec)
                    else:
                        self._collapsed.add(sec)
                    host.invalidate()
                    return True
                if selected is not None:
                    self._open_details(selected)
                    return True
            if key == "s" and selected is not None:
                self._open_worker(selected)
                return True
            if key in ("x", "c") and selected is not None:
                if selected.status == "running":
                    self._schedule_cancel(selected)
                return True
            if key == "d" and selected is not None:
                if self._pending_delete_id == selected.task_id:
                    self._pending_delete_id = None
                    self._schedule_delete(selected)
                    return True
                self._pending_delete_id = selected.task_id
                self._context.notify(f"Press d again to delete task {selected.task_id}")
                host.invalidate()
                return True
            if key == "b" and self._on_connect_bot is not None and self._context.bot_id:
                self._on_connect_bot(self._context.bot_id)
                return True
            if key == "e" and self._on_edit_bot is not None and self._context.bot_id:
                self._on_edit_bot(self._context.bot_id)
                return True
            if key == "r":
                self._pending_delete_id = None
                self._refresh_snapshot()
                self._context.request_refresh()
                host.invalidate()
                return True
        return False


class BotTasksPanel(RightPanelProvider):
    """Built-in right sidebar provider showing worktree tasks for ``mode="bot"`` sessions."""

    name = "bot-tasks"
    modes = (MODE_BOT,)
    auto_open = True
    priority = 50

    def __init__(
        self,
        *,
        coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator,
        on_edit_bot: Callable[[str], None] | None = None,
        on_connect_bot: Callable[[str], None] | None = None,
        bindings_store: BindingsStore | None = None,
        bindings_store_provider: Callable[[], BindingsStore] | None = None,
        store_root_provider: Callable[[Path], Path | None] | None = None,
        on_mount: Callable[[str], None] | None = None,
        on_tasks_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._on_edit_bot = on_edit_bot
        self._on_connect_bot = on_connect_bot
        self._bindings_store = bindings_store
        self._bindings_store_provider = bindings_store_provider
        self._store_root_provider = store_root_provider
        self._on_mount = on_mount
        self._on_tasks_changed = on_tasks_changed
        self._widget: BotTasksWidget | None = None

    def set_on_mount(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked with ``bot_id`` when the panel is mounted for a Bot session."""
        self._on_mount = callback

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked when pressing ``e`` inside the Bot Tasks panel."""
        self._on_edit_bot = callback

    def set_on_connect_bot(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked when clicking the channels strip or pressing ``b``."""
        self._on_connect_bot = callback
        if self._widget is not None:
            self._widget._on_connect_bot = callback

    def refresh_channels(self) -> None:
        """Refresh the mounted widget's external IM channels strip immediately."""
        if self._widget is not None:
            self._widget.refresh_channels()

    def set_store_root_provider(self, provider: Callable[[Path], Path | None] | None) -> None:
        """Install or clear the store-root lookup used when inspecting worker transcripts."""
        self._store_root_provider = provider

    def set_on_tasks_changed(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked with ``bot_id`` when a background refresh applied a ledger change."""
        self._on_tasks_changed = callback
        if self._widget is not None:
            self._widget._on_tasks_changed = callback

    @property
    def title(self) -> str:  # type: ignore[override]
        name = self._widget.bot_name if self._widget is not None else None
        return f"{name} · Tasks" if name else "Bot Tasks"

    def build(self, context: RightPanelContext) -> Widget:
        store = self._bindings_store
        if store is None and self._bindings_store_provider is not None:
            store = self._bindings_store_provider()
        widget = BotTasksWidget(
            context,
            coordinator=self._coordinator_provider(),
            on_edit_bot=self._on_edit_bot,
            on_connect_bot=self._on_connect_bot,
            bindings_store=store,
            store_root_provider=self._store_root_provider,
            on_tasks_changed=self._on_tasks_changed,
        )
        self._widget = widget
        if self._on_mount is not None and context.bot_id:
            self._on_mount(context.bot_id)
        return widget

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        if isinstance(widget, BotTasksWidget):
            self._widget = widget
            widget._on_edit_bot = self._on_edit_bot
            widget._on_connect_bot = self._on_connect_bot
            widget._store_root_provider = self._store_root_provider
            widget._on_tasks_changed = self._on_tasks_changed
            widget.update_context(context)

    def on_unmount(self, widget: Widget) -> None:
        if isinstance(widget, BotTasksWidget):
            widget.on_unmount()
            if self._widget is widget:
                self._widget = None
