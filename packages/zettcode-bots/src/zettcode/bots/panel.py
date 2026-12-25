"""Interactive right-sidebar ``BotTasksPanel`` showing a Bot's stored worktree tasks and live worker details."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.sdk.bot_runner import BotCoordinator, WorkerTranscript, read_worker_transcript
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.sdk.types import DaemonInfo
from zettcode.session_mode import MODE_BOT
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
from zettcode.tui.render import blend, display_width, truncate, wrap_words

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
    if permission == "full":
        return theme.warning
    if permission == "safe":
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


def _status_tone(status: str) -> str:
    if status in ("running", "working"):
        return "accent"
    if status == "completed":
        return "addition"
    if status in ("failed", "dead"):
        return "error"
    return "muted"


def _compact_shortcut_key(key: str) -> str:
    return key.replace("Ctrl+", "^").replace("Shift+", "⇧").replace("Option+", "⌥").replace("Cmd+", "⌘")


def _hint_spec_width(spec: _HintSpec) -> int:
    key, label, _ = spec
    return display_width(key) + (1 + display_width(label) if label else 0)


def _fit_hint_specs(specs: Sequence[_HintSpec], width: int) -> tuple[tuple[_HintSpec, ...], str]:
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
) -> None:
    """Paint tactile keycap shortcut hints matching the left workspace sidebar style."""
    canvas.fill(x, y, width, 1, Style(background=background))
    fitted, gap_str = _fit_hint_specs(specs, width)
    if not fitted:
        return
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
    canvas.draw_spans(x, y, tuple(spans), max_width=max(1, width - 1 if width >= 4 else width))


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


@dataclass(frozen=True, slots=True)
class _TaskRow:
    kind: Literal["section", "task", "empty"]
    label: str = ""
    section: _SectionId | None = None
    task: BotTask | None = None

    @property
    def height(self) -> int:
        return 2 if self.kind == "task" else 1


@dataclass(frozen=True, slots=True)
class _DetailLine:
    kind: Literal["blank", "kv", "heading", "body"]
    label: str = ""
    value: str = ""
    tone: str = "text"


@dataclass(frozen=True, slots=True)
class _RenderLine:
    kind: Literal["blank", "kv", "heading", "body"]
    label: str = ""
    text: str = ""
    tone: str = "text"
    bold: bool = False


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
        self._overview_lines = self._build_overview_lines(task)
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
        self._log_lines = self._build_log_lines(task, transcript)

    def _rebuild_overview(self) -> None:
        self._overview_lines = self._build_overview_lines(
            self._task,
            daemon=self._daemon,
            transcript=self._transcript,
            loading=self._loading,
            load_error=self._load_error,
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
    ) -> list[_DetailLine]:
        """Build structured semantic display lines for the Overview tab."""
        lines: list[_DetailLine] = [
            _DetailLine("kv", "Title", task.title, "text"),
            _DetailLine("kv", "Status", task.status, _status_tone(task.status)),
        ]
        if task.note.strip():
            lines.append(_DetailLine("blank"))
            lines.append(_DetailLine("heading", "Note", tone="warning"))
            for raw in task.note.strip().splitlines() or ("",):
                lines.append(_DetailLine("body", value=raw, tone="text"))
        model_bits = " · ".join(part for part in (task.model, task.effort) if part)
        lines.append(_DetailLine("kv", "Model", model_bits or "(default)", "subagent" if model_bits else "muted"))
        if task.branch:
            lines.append(_DetailLine("kv", "Branch", task.branch, "subagent"))
        if task.worktree_path is not None:
            lines.append(_DetailLine("kv", "Worktree", str(task.worktree_path), "read"))
        if task.daemon_session_id:
            lines.append(_DetailLine("kv", "Daemon", task.daemon_session_id, "message"))
            fallback_status = transcript.daemon_status if transcript is not None else None
            lines.extend(BotTaskDetailWidget._daemon_lines(daemon, fallback_status))
        lines.append(_DetailLine("kv", "Created", BotTaskDetailWidget._format_timestamp(task.created_at), "subtle"))
        lines.append(_DetailLine("kv", "Updated", BotTaskDetailWidget._format_timestamp(task.updated_at), "subtle"))
        lines.append(_DetailLine("blank"))
        lines.append(_DetailLine("heading", "Prompt", tone="accent"))
        for raw in task.prompt.splitlines() or ("",):
            lines.append(_DetailLine("body", value=raw, tone="text"))
        lines.append(_DetailLine("blank"))
        lines.append(_DetailLine("heading", "Last reply", tone="addition"))
        if loading and transcript is None:
            lines.append(_DetailLine("body", value="Loading worker reply…", tone="muted"))
        elif load_error is not None:
            lines.append(
                _DetailLine(
                    "body",
                    value=f"Could not load worker transcript: {load_error}. Press r to retry.",
                    tone="error",
                )
            )
        else:
            reply = latest_assistant_reply(transcript)
            if reply:
                for raw in reply.splitlines() or ("",):
                    lines.append(_DetailLine("body", value=raw, tone="text"))
            else:
                lines.append(_DetailLine("body", value="No reply yet.", tone="muted"))
        return lines

    @staticmethod
    def _daemon_lines(daemon: DaemonInfo | None, fallback_status: str | None) -> list[_DetailLine]:
        lines: list[_DetailLine] = []
        if daemon is None:
            status = fallback_status or "not running"
            lines.append(_DetailLine("kv", "Worker", status, _status_tone(status)))
            return lines
        state_bits = [daemon.status]
        if daemon.pid:
            state_bits.append(f"pid {daemon.pid}")
        if daemon.model:
            state_bits.append(daemon.model)
        if daemon.effort:
            state_bits.append(daemon.effort)
        lines.append(_DetailLine("kv", "Worker", " · ".join(state_bits), _status_tone(daemon.status)))
        usage: list[str] = []
        if daemon.context_tokens is not None or daemon.context_window is not None:
            context_tokens = daemon.context_tokens if daemon.context_tokens is not None else "?"
            context_window = daemon.context_window if daemon.context_window is not None else "?"
            usage.append(f"{context_tokens}/{context_window} ctx")
        if daemon.input_tokens is not None:
            usage.append(f"{daemon.input_tokens} in")
        if daemon.output_tokens is not None:
            usage.append(f"{daemon.output_tokens} out")
        if daemon.output_rate is not None:
            usage.append(f"{daemon.output_rate:.1f} tok/s")
        if daemon.requests is not None:
            usage.append(f"{daemon.requests} calls")
        if usage:
            lines.append(_DetailLine("kv", "Usage", " · ".join(usage), "subtle"))
        return lines

    @staticmethod
    def _build_log_lines(task: BotTask, transcript: WorkerTranscript) -> list[_DetailLine]:
        """Format live daemon stderr/stdout log tail for the Daemon Log tab."""
        lines: list[_DetailLine] = []
        if task.daemon_session_id:
            status_text = transcript.daemon_status or "not running"
            lines.append(_DetailLine("kv", "Daemon", f"{task.daemon_session_id}  [{status_text}]", "message"))
            lines.append(_DetailLine("blank"))
        if not transcript.log_tail.strip():
            lines.append(
                _DetailLine(
                    "body",
                    value="No daemon log output available yet. Press r to refresh.",
                    tone="muted",
                )
            )
            return lines
        for raw in transcript.log_tail.splitlines():
            tone = "error" if any(tok in raw.lower() for tok in ("error", "traceback", "failed")) else "subtle"
            lines.append(_DetailLine("body", value=raw, tone=tone))
        return lines

    @staticmethod
    def _layout_lines(lines: Sequence[_DetailLine], inner_w: int) -> list[_RenderLine]:
        rendered: list[_RenderLine] = []
        body_w = max(1, inner_w - 2)
        for entry in lines:
            if entry.kind == "blank":
                rendered.append(_RenderLine("blank"))
                continue
            if entry.kind == "heading":
                label = truncate(entry.label, max(1, inner_w - 2), ellipsis=ELLIPSIS)
                rendered.append(_RenderLine("heading", label=label, tone=entry.tone, bold=True))
                continue
            if entry.kind == "kv":
                label_text = f"{entry.label}: "
                label_w = display_width(label_text)
                budget = inner_w - label_w
                value = entry.value if entry.value else "—"
                if budget < 8:
                    rendered.append(_RenderLine("kv", label=label_text, tone=entry.tone, bold=entry.label == "Title"))
                    for piece in wrap_words(value, body_w):
                        rendered.append(_RenderLine("body", text=piece, tone=entry.tone))
                    continue
                for index, piece in enumerate(wrap_words(value, budget)):
                    if index == 0:
                        rendered.append(
                            _RenderLine(
                                "kv",
                                label=label_text,
                                text=piece,
                                tone=entry.tone,
                                bold=entry.label == "Title",
                            )
                        )
                    else:
                        rendered.append(_RenderLine("kv", label=" " * label_w, text=piece, tone=entry.tone))
                continue
            for raw in entry.value.splitlines() or [""]:
                if not raw.strip():
                    rendered.append(_RenderLine("blank"))
                    continue
                for piece in wrap_words(raw, body_w):
                    rendered.append(_RenderLine("body", text=piece, tone=entry.tone))
        return rendered

    def _rendered_lines(self, inner_w: int) -> list[_RenderLine]:
        return self._layout_lines(self._semantic_lines(), inner_w)

    def _inner_width(self) -> int:
        width = self.rect.width if not self.rect.empty else 70
        return max(1, width - 2)

    def measure(self, constraints: Constraints) -> Size:
        w = min(constraints.max_width or 88, 92)
        rendered = self._rendered_lines(max(1, max(44, w) - 2))
        h = min(constraints.max_height or 26, max(14, len(rendered) + 5))
        return constraints.constrain(Size(max(44, w), max(11, h)))

    def render(self, canvas: Canvas) -> None:
        self._tab_hitboxes.clear()
        if self.rect.empty:
            return
        theme = self.theme
        icons = self.icons
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        canvas.fill(x, y, w, h, Style(background=theme.surface))
        canvas.fill(x, y, w, 1, Style(background=theme.surface_alt))

        status_fg = _status_color(theme, self._task.status)
        status_pill = f" {self._task.status.upper()} "
        status_bg = blend(theme.surface_alt, status_fg, 0.22)
        header_spans = (
            Span(f" {icons.panel} ", Style(foreground=theme.tools.subagent, background=theme.surface_alt, bold=True)),
            Span(
                truncate(f"Task {self._task.task_id}", max(1, w - display_width(status_pill) - 5), ellipsis=ELLIPSIS),
                Style(foreground=theme.text, background=theme.surface_alt, bold=True),
            ),
            Span(" ", Style(background=theme.surface_alt)),
            Span(status_pill, Style(foreground=status_fg, background=status_bg, bold=True)),
        )
        canvas.draw_spans(x, y, header_spans, max_width=w)

        tab_y = y + 1
        show_tabs = h >= 6
        if show_tabs:
            tab_bar_bg = blend(theme.surface, theme.surface_alt, 0.45)
            canvas.fill(x, tab_y, w, 1, Style(background=tab_bar_bg))
            tabs: tuple[tuple[DetailTab, str], ...] = (
                ("overview", "1 Overview"),
                ("log", "2 Log"),
            )
            tx = x + 1
            for tab_id, label in tabs:
                pill = f" {label} "
                pw = display_width(pill)
                if tx + pw > x + w - 1:
                    break
                active = tab_id == self._tab
                bg = blend(tab_bar_bg, theme.accent, 0.30) if active else tab_bar_bg
                fg = theme.accent_bright if active else theme.subtle
                canvas.draw_text(tx, tab_y, pill, Style(foreground=fg, background=bg, bold=active), max_width=pw)
                self._tab_hitboxes.append((tab_y, tx, tx + pw, tab_id))
                tx += pw + 1

        body_top = y + (2 if show_tabs else 1)
        footer_rows = 2 if h >= 10 else (1 if h >= 5 else 0)
        body_h = max(0, h - (2 if show_tabs else 1) - footer_rows)
        inner_w = max(1, w - 2)
        lines = self._rendered_lines(inner_w)
        max_scroll = max(0, len(lines) - body_h)
        self._scroll = max(0, min(self._scroll, max_scroll))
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
        for offset in range(body_h):
            idx = self._scroll + offset
            if idx >= len(lines):
                break
            entry = lines[idx]
            ry = body_top + offset
            if entry.kind == "blank":
                continue
            fg = tone_colors.get(entry.tone, theme.text)
            if entry.kind == "kv":
                text_budget = max(1, inner_w - display_width(entry.label))
                canvas.draw_spans(
                    x + 1,
                    ry,
                    (
                        Span(entry.label, Style(foreground=theme.subtle, background=theme.surface, bold=entry.bold)),
                        Span(
                            truncate(entry.text, text_budget, ellipsis=ELLIPSIS) if entry.text else "",
                            Style(foreground=fg, background=theme.surface, bold=entry.bold),
                        ),
                    ),
                    max_width=inner_w,
                )
            elif entry.kind == "heading":
                canvas.draw_spans(
                    x + 1,
                    ry,
                    (
                        Span("▌ ", Style(foreground=fg, background=theme.surface, bold=True)),
                        Span(
                            truncate(entry.label, max(1, inner_w - 2), ellipsis=ELLIPSIS),
                            Style(foreground=fg, background=theme.surface, bold=True),
                        ),
                    ),
                    max_width=inner_w,
                )
            else:
                canvas.draw_text(
                    x + 3,
                    ry,
                    truncate(entry.text, max(1, inner_w - 2), ellipsis=ELLIPSIS),
                    Style(foreground=fg, background=theme.surface),
                    max_width=max(1, inner_w - 2),
                )

        if footer_rows:
            footer_y = self.rect.bottom - footer_rows
            navigation: list[_HintSpec] = [
                ("Tab/←→", "tab", None),
                ("↑↓", "scroll", None),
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
            if footer_rows >= 2:
                _paint_key_hints(canvas, x, footer_y, w, theme, navigation, background=theme.surface_alt, focused=True)
                _paint_key_hints(canvas, x, footer_y + 1, w, theme, actions, background=theme.surface_alt, focused=True)
            else:
                _paint_key_hints(
                    canvas,
                    x,
                    footer_y,
                    w,
                    theme,
                    [*navigation, *actions],
                    background=theme.surface_alt,
                    focused=True,
                )

    def _max_scroll(self) -> int:
        if self.rect.empty:
            return 0
        footer_rows = 2 if self.rect.height >= 10 else (1 if self.rect.height >= 5 else 0)
        body_h = max(0, self.rect.height - (2 if self.rect.height >= 6 else 1) - footer_rows)
        return max(0, len(self._rendered_lines(self._inner_width())) - body_h)

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._confirm_delete = False
                self._scroll = max(0, self._scroll - 3)
                host.invalidate()
                return True
            if event.action is MouseAction.SCROLL_DOWN:
                self._confirm_delete = False
                self._scroll += 3
                host.invalidate()
                return True
            if event.action is MouseAction.DOWN and event.button in (0, 1):
                for ty, x0, x1, tab_id in self._tab_hitboxes:
                    if event.y == ty and x0 <= event.x < x1:
                        self._confirm_delete = False
                        self._set_tab(tab_id)
                        host.invalidate()
                        return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            if self._confirm_delete and key != "d":
                self._confirm_delete = False
                host.invalidate()
            if key == "escape":
                self._cancel_load()
                self._on_close()
                return True
            if key in ("down", "j"):
                self._scroll += 1
                host.invalidate()
                return True
            if key in ("up", "k"):
                self._scroll = max(0, self._scroll - 1)
                host.invalidate()
                return True
            if key == "page_down":
                self._scroll += max(1, self.rect.height - 4)
                host.invalidate()
                return True
            if key == "page_up":
                self._scroll = max(0, self._scroll - max(1, self.rect.height - 4))
                host.invalidate()
                return True
            if key == "home":
                self._scroll = 0
                host.invalidate()
                return True
            if key == "end":
                self._scroll = self._max_scroll()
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
            if key == "1":
                self._set_tab("overview")
                host.invalidate()
                return True
            if key in ("2", "o", "L"):
                self._set_tab("log")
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
        store_root_provider: Callable[[Path], Path | None] | None = None,
        on_tasks_changed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._context = context
        self._coordinator = coordinator
        self._on_edit_bot = on_edit_bot
        self._store_root_provider = store_root_provider
        self._on_tasks_changed = on_tasks_changed
        self._selected_task_id: str | None = None
        self._selected_section: _SectionId | None = None
        self._pending_delete_id: str | None = None
        self._scroll = 0
        self._follow_selection = True
        self._collapsed: set[str] = set()
        self._row_hitboxes: dict[int, _TaskRow] = {}
        self._pointer: tuple[int, int] | None = None
        self._pointer_cursor_active = False
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._unmounted = False
        self._bot: BotRecord | None = None
        self._tasks: list[BotTask] = []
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
            self._loading = True
            self._watched_ledger = None
            self._refresh_snapshot()
        self.invalidate()

    def _on_bot_changed(self, bot_id: str) -> None:
        if self._context.bot_id == bot_id:
            self._refresh_snapshot()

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
                    if not self._unmounted and bot_id == self._context.bot_id and not self._refresh_requested:
                        self._bot, self._tasks = bot, tasks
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
                if self._unmounted or bot_id != self._context.bot_id:
                    continue  # Unmounted, or the context switched while the fingerprint was read: drop it.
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
        if self._pointer is not None or self._pointer_cursor_active:
            self._pointer = None
            self._clear_pointer_cursor(host)
            host.invalidate()

    def on_unmount(self) -> None:
        self._unmounted = True
        self._stop_ledger_watch()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        self._detail_widgets.clear()
        self._pointer = None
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

    def _paint_summary(
        self, canvas: Canvas, x: int, y: int, w: int, counts: dict[str, int], *, available: bool
    ) -> None:
        theme = self.theme
        bg = theme.surface
        canvas.fill(x, y, w, 1, Style(background=bg))
        if not available:
            return
        text = truncate(self._summary_text(counts), max(1, w - 1), ellipsis=ELLIPSIS)
        canvas.draw_text(
            x + 1,
            y,
            text,
            Style(foreground=theme.muted, background=bg),
            max_width=max(1, w - 1),
        )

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
            canvas.draw_spans(
                x,
                start_y,
                (
                    Span(
                        ("━" if focused else "─") * w,
                        Style(foreground=theme.accent_bright if focused else theme.border, bold=focused),
                    ),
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
            if self._on_edit_bot is not None and self._context.bot_id:
                bottom_hints.append(("e", "edit", None))
            bottom_hints.append(("Esc", "back", None))
            bottom_hints.append(("[ ]", "size", None))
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

        if content_rows >= 2:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)
            _paint_key_hints(canvas, x, content_y + 1, w, theme, bottom_hints, background=footer_bg, focused=focused)
        else:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)

    @staticmethod
    def _visible_scroll(rows: Sequence[_TaskRow], sel_idx: int, scroll: int, height: int) -> int:
        scroll = max(0, min(scroll, max(0, len(rows) - 1)))
        if sel_idx < scroll:
            return sel_idx
        used = sum(rows[i].height for i in range(scroll, sel_idx))
        sel_h = rows[sel_idx].height
        if used + sel_h <= height:
            return scroll
        remaining = height - sel_h
        new_scroll = sel_idx
        j = sel_idx - 1
        while j >= 0 and remaining > 0:
            if rows[j].height <= remaining:
                remaining -= rows[j].height
                new_scroll = j
                j -= 1
            else:
                break
        return new_scroll

    @staticmethod
    def _max_scroll(rows: Sequence[_TaskRow], height: int) -> int:
        """Return the largest first-row index whose suffix still fills ``height`` cells."""
        if height <= 0 or not rows:
            return 0
        used = 0
        for index in range(len(rows) - 1, -1, -1):
            used += rows[index].height
            if used >= height:
                return index
        return 0

    def _list_height(self) -> int:
        if self.rect.empty:
            return 0
        return max(0, self.rect.height - 1 - self._footer_rows(self.rect.height))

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
        sec_fg = self._section_accent(row.section)
        is_sec_focused = (
            focused
            and selected_row is not None
            and selected_row.kind == "section"
            and row.section == selected_row.section
        )
        if is_sec_focused:
            bg = theme.selection
        elif hovered:
            bg = theme.surface_alt
        else:
            bg = blend(theme.surface, sec_fg, 0.10)
        arrow = icons.chevron_right if row.section in self._collapsed else icons.chevron_down
        canvas.fill(x, ry, w, 1, Style(background=bg))
        lead_span = (
            Span("▌", Style(foreground=theme.accent_bright, background=bg, bold=True))
            if is_sec_focused
            else Span(" ", Style(background=bg))
        )
        canvas.draw_spans(
            x,
            ry,
            (
                lead_span,
                Span(
                    f"{arrow} ",
                    Style(foreground=theme.accent_bright if is_sec_focused else sec_fg, background=bg, bold=True),
                ),
                Span(
                    truncate(row.label, max(1, w - 3), ellipsis=ELLIPSIS),
                    Style(
                        foreground=theme.text if (hovered or is_sec_focused) else sec_fg,
                        background=bg,
                        bold=True,
                    ),
                ),
            ),
            max_width=w,
        )

    def _paint_task_row(
        self,
        canvas: Canvas,
        x: int,
        ry: int,
        w: int,
        task: BotTask,
        guide_fg: str,
        *,
        selected: bool,
        hovered: bool,
    ) -> None:
        theme = self.theme
        row_bg = theme.selection if selected else (theme.surface_alt if hovered else None)
        if row_bg is not None:
            canvas.fill(x, ry, w, 2, Style(background=row_bg))
        glyph, glyph_fg = self._task_glyph(task)
        lead_span = (
            Span("▌ ", Style(foreground=theme.accent_bright, background=row_bg, bold=True))
            if selected
            else Span("│ ", Style(foreground=guide_fg, background=row_bg))
        )
        title_fg = (
            theme.text
            if (selected or hovered or task.status == "running")
            else (theme.error if task.status == "failed" else theme.subtle)
        )
        canvas.draw_spans(
            x,
            ry,
            (
                lead_span,
                Span(glyph, Style(foreground=glyph_fg, background=row_bg, bold=True)),
                Span(" ", Style(background=row_bg)),
                Span(
                    truncate(task.title, max(1, w - 4), ellipsis=ELLIPSIS),
                    Style(
                        foreground=title_fg,
                        background=row_bg,
                        bold=selected or task.status == "running",
                    ),
                ),
            ),
            max_width=w,
        )
        meta_parts = [task.task_id]
        if task.model:
            meta_parts.append(task.model)
        if task.effort:
            meta_parts.append(task.effort)
        meta = " · ".join(meta_parts)
        canvas.draw_spans(
            x,
            ry + 1,
            (
                lead_span,
                Span("  ", Style(background=row_bg)),
                Span(
                    truncate(meta, max(1, w - 4), ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted, background=row_bg),
                ),
            ),
            max_width=w,
        )

    def render(self, canvas: Canvas) -> None:
        self._row_hitboxes.clear()
        if self.rect.empty:
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        rows, counts, available = self._rows()
        sel_row = self._selected_row(rows)
        selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None
        focused = self.app is not None and self.app.focused_widget() is self
        guide_fg = blend(theme.border, theme.muted, 0.55)

        self._paint_summary(canvas, x, y, w, counts, available=available)
        header_rows = 1
        footer_rows = self._footer_rows(h)
        list_y = y + header_rows
        list_h = max(0, h - header_rows - footer_rows)

        sel_idx = self._row_index(rows, sel_row)
        if sel_idx is not None and list_h > 0 and self._follow_selection:
            self._scroll = self._visible_scroll(rows, sel_idx, self._scroll, list_h)
        self._scroll = max(0, min(self._scroll, self._max_scroll(rows, list_h)))

        pointer_inside = self._pointer is not None and self.rect.contains(self._pointer[0], self._pointer[1])
        idx = self._scroll
        ry = list_y
        while idx < len(rows) and ry < list_y + list_h:
            row = rows[idx]
            row_h = row.height
            if ry + row_h > list_y + list_h:
                break
            for offset in range(row_h):
                self._row_hitboxes[ry + offset] = row
            hovered = pointer_inside and self._pointer is not None and self._row_hitboxes.get(self._pointer[1]) == row
            if row.kind == "section":
                self._paint_section_row(
                    canvas,
                    x,
                    ry,
                    w,
                    row,
                    focused=focused,
                    selected_row=sel_row,
                    hovered=hovered,
                )
            elif row.kind == "empty":
                canvas.draw_spans(
                    x,
                    ry,
                    (
                        Span(" │ ", Style(foreground=guide_fg)),
                        Span(
                            truncate(row.label, max(1, w - 4), ellipsis=ELLIPSIS),
                            Style(foreground=theme.muted),
                        ),
                    ),
                    max_width=w,
                )
            elif row.kind == "task" and row.task is not None:
                is_sel = focused and selected is not None and row.task.task_id == selected.task_id
                self._paint_task_row(
                    canvas,
                    x,
                    ry,
                    w,
                    row.task,
                    guide_fg,
                    selected=is_sel,
                    hovered=hovered,
                )
            idx += 1
            ry += row_h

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

    def _update_hover(self, event: MouseEvent, host: Host) -> None:
        inside = self.rect.contains(event.x, event.y)
        prev = self._pointer
        self._pointer = (event.x, event.y) if inside else None
        row = self._row_hitboxes.get(event.y) if inside else None
        clickable = row is not None and row.kind in ("section", "task")
        if clickable != self._pointer_cursor_active:
            self._pointer_cursor_active = clickable
            host.set_pointer_shape("pointer" if clickable else None)
        if prev != self._pointer:
            host.invalidate()

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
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
            if self._pending_delete_id is not None and key != "d":
                self._pending_delete_id = None
                host.invalidate()
            rows, _, _ = self._rows()
            interactive = self._interactive_rows(rows)
            sel_row = self._selected_row(rows)
            selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None

            if key in _REVEAL_KEYS and sel_row is not None:
                sel_idx = self._row_index(rows, sel_row)
                list_h = self._list_height()
                if sel_idx is not None and list_h > 0:
                    self._scroll = min(self._scroll, self._max_scroll(rows, list_h))
                    target = self._visible_scroll(rows, sel_idx, self._scroll, list_h)
                    if target != self._scroll:
                        # The first row action after scrolling reveals its target rather than acting blindly.
                        self._scroll = target
                        self._follow_selection = True
                        host.invalidate()
                        return True

            if key in ("down", "j") and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), -1)
                    if sel_row
                    else -1
                )
                nxt = interactive[(idx + 1) % len(interactive)]
                if nxt.kind == "task" and nxt.task is not None:
                    self._selected_task_id = nxt.task.task_id
                    self._selected_section = None
                else:
                    self._selected_task_id = None
                    self._selected_section = nxt.section
                self._follow_selection = True
                host.invalidate()
                return True
            if key in ("up", "k") and interactive:
                idx = (
                    next((i for i, r in enumerate(interactive) if self._task_row_match(r, sel_row)), 0)
                    if sel_row
                    else 0
                )
                prev = interactive[(idx - 1) % len(interactive)]
                if prev.kind == "task" and prev.task is not None:
                    self._selected_task_id = prev.task.task_id
                    self._selected_section = None
                else:
                    self._selected_task_id = None
                    self._selected_section = prev.section
                self._follow_selection = True
                host.invalidate()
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
            if key in ("o", "L") and selected is not None:
                self._open_details(selected, initial_tab="log")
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
            if key == "e" and self._on_edit_bot is not None and self._context.bot_id:
                self._on_edit_bot(self._context.bot_id)
                return True
            if key == "r":
                self._pending_delete_id = None
                self._refresh_snapshot()
                self._context.request_refresh()
                host.invalidate()
                return True
            if key == "escape" and self._pending_delete_id is not None:
                self._pending_delete_id = None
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
        store_root_provider: Callable[[Path], Path | None] | None = None,
        on_mount: Callable[[str], None] | None = None,
        on_tasks_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._on_edit_bot = on_edit_bot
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
        widget = BotTasksWidget(
            context,
            coordinator=self._coordinator_provider(),
            on_edit_bot=self._on_edit_bot,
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
            widget._store_root_provider = self._store_root_provider
            widget._on_tasks_changed = self._on_tasks_changed
            widget.update_context(context)

    def on_unmount(self, widget: Widget) -> None:
        if isinstance(widget, BotTasksWidget):
            widget.on_unmount()
            if self._widget is widget:
                self._widget = None
