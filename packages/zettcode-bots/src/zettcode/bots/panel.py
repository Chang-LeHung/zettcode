"""Interactive right-sidebar ``BotTasksPanel`` showing Running / Pending / Completed worktree tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.sdk.bot_runner import (
    BotCoordinator,
    TaskCancelWorktreeError,
    WorkerTranscript,
    read_worker_transcript,
)
from zettcode.sdk.bot_tasks import BotTask, BotTaskCounts
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.errors import ZettCodeError
from zettcode.session_mode import MODE_BOT
from zettcode.tui import (
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    IconSet,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Size,
    Span,
    Style,
    TextEvent,
    Theme,
    Widget,
    current_icons,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate, wrap_words

from .runtime import get_bot_coordinator

__all__ = [
    "BotTaskDetailWidget",
    "BotTasksPanel",
    "BotTasksWidget",
]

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
    if status == "pending":
        return theme.warning
    if status == "completed":
        return theme.addition
    if status == "failed":
        return theme.error
    return theme.muted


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


_SectionId = Literal["running", "pending", "completed", "failed", "cancelled"]


@dataclass(frozen=True, slots=True)
class _TaskRow:
    kind: Literal["section", "task", "empty"]
    label: str
    section: _SectionId | None = None
    task: BotTask | None = None


@dataclass(frozen=True, slots=True)
class _DetailLine:
    kind: Literal["blank", "kv", "heading", "body"]
    label: str = ""
    value: str = ""
    tone: str = "text"


DetailTab = Literal["overview", "messages", "log"]
_DETAIL_TABS: tuple[DetailTab, ...] = ("overview", "messages", "log")


class BotTaskDetailWidget(Widget):
    """Scrollable multi-tab task inspector showing Overview, live Worker Messages, and Daemon Log."""

    def __init__(
        self,
        task: BotTask,
        *,
        on_close: Callable[[], None],
        on_cancel_task: Callable[[BotTask], None] | None = None,
        initial_tab: DetailTab = "overview",
        transcript_loader: Callable[[BotTask], WorkerTranscript] | None = None,
        task_reloader: Callable[[], BotTask | None] | None = None,
        store_root: Path | None = None,
    ) -> None:
        super().__init__()
        self._task = task
        self._on_close = on_close
        self._on_cancel_task = on_cancel_task
        self._tab: DetailTab = initial_tab if initial_tab in _DETAIL_TABS else "overview"
        self._store_root = store_root
        self._transcript_loader = transcript_loader or (
            lambda item: read_worker_transcript(item, store_root=self._store_root)
        )
        self._task_reloader = task_reloader
        self._transcript: WorkerTranscript | None = None
        self._loading = False
        self._load_error: str | None = None
        self._load_gen = 0
        self._load_task: asyncio.Task[None] | None = None
        self._scroll = 0
        self._tab_hitboxes: list[tuple[int, int, int, DetailTab]] = []
        self._overview_lines = self._build_overview_lines(task)
        self._message_lines: list[_DetailLine] = []
        self._log_lines: list[_DetailLine] = []
        if self._tab in ("messages", "log"):
            self._ensure_transcript_loaded()

    @property
    def focusable(self) -> bool:
        return True

    @property
    def active_tab(self) -> DetailTab:
        return self._tab

    def _apply_transcript(self, task: BotTask, transcript: WorkerTranscript) -> None:
        self._task = task
        self._transcript = transcript
        self._loading = False
        self._load_error = None
        self._overview_lines = self._build_overview_lines(task, daemon_status=transcript.daemon_status)
        self._message_lines = self._build_message_lines(task, transcript, icons=self.icons)
        self._log_lines = self._build_log_lines(task, transcript)

    def _load_transcript_sync(self, *, reload_task: bool = False) -> tuple[BotTask, WorkerTranscript]:
        task = self._task
        if reload_task and self._task_reloader is not None:
            latest = self._task_reloader()
            if latest is not None:
                task = latest
        transcript = self._transcript_loader(task)
        return task, transcript

    def _ensure_transcript_loaded(self, *, reload_task: bool = False) -> None:
        """Load worker transcript off the event loop when running asynchronously, or synchronously in sync tests."""
        if reload_task:
            self._load_error = None
        elif self._load_error is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                task, transcript = self._load_transcript_sync(reload_task=reload_task)
            except Exception as error:  # noqa: BLE001 - record load failure instead of retrying on every render
                self._loading = False
                self._load_error = str(error) or type(error).__name__
                return
            self._apply_transcript(task, transcript)
            return
        if self._loading and not reload_task:
            return
        if self._load_task is not None and not self._load_task.done():
            self._load_task.cancel()
        self._loading = True
        self._load_gen += 1
        gen = self._load_gen

        async def _run() -> None:
            try:
                task, transcript = await asyncio.to_thread(self._load_transcript_sync, reload_task=reload_task)
            except asyncio.CancelledError:
                return
            except Exception as error:  # noqa: BLE001 - stop automatic retries; user can press r to retry
                if gen == self._load_gen:
                    self._loading = False
                    self._load_error = str(error) or type(error).__name__
                    self.invalidate()
                return
            if gen == self._load_gen:
                self._apply_transcript(task, transcript)
                self.invalidate()

        self._load_task = loop.create_task(_run())

    def _cancel_load(self) -> None:
        self._load_gen += 1
        self._loading = False
        if self._load_task is not None and not self._load_task.done():
            self._load_task.cancel()
        self._load_task = None

    def on_unmount(self) -> None:
        self._cancel_load()

    def _load_transcript(self) -> None:
        task, transcript = self._load_transcript_sync(reload_task=False)
        self._apply_transcript(task, transcript)

    def _refresh(self) -> None:
        self._ensure_transcript_loaded(reload_task=True)
        self.invalidate()

    def _set_tab(self, tab: DetailTab) -> None:
        if tab != self._tab:
            self._tab = tab
            self._scroll = 0
        if tab in ("messages", "log") and self._transcript is None and self._load_error is None:
            self._ensure_transcript_loaded()
        self.invalidate()

    def _active_lines(self) -> list[_DetailLine]:
        if self._tab == "messages":
            if self._load_error is not None:
                return [
                    _DetailLine(
                        "body",
                        value=f"Could not load worker messages: {self._load_error}. Press r to retry.",
                        tone="error",
                    )
                ]
            if self._transcript is None:
                self._ensure_transcript_loaded()
                if self._load_error is not None:
                    return [
                        _DetailLine(
                            "body",
                            value=f"Could not load worker messages: {self._load_error}. Press r to retry.",
                            tone="error",
                        )
                    ]
                if self._transcript is None:
                    return [_DetailLine("body", value="Loading worker messages…", tone="muted")]
            return self._message_lines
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
                self._ensure_transcript_loaded()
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
    def _build_overview_lines(task: BotTask, *, daemon_status: str | None = None) -> list[_DetailLine]:
        """Build structured semantic display lines for the Overview tab."""
        lines: list[_DetailLine] = [
            _DetailLine("kv", "Title", task.title, "text"),
            _DetailLine("kv", "Bot", task.bot_id, "subagent"),
        ]
        if task.branch:
            lines.append(_DetailLine("kv", "Branch", task.branch, "subagent"))
        if task.worktree_path is not None:
            lines.append(_DetailLine("kv", "Worktree", str(task.worktree_path), "read"))
        if task.daemon_session_id:
            suffix = f" ({daemon_status})" if daemon_status else ""
            lines.append(_DetailLine("kv", "Daemon", f"{task.daemon_session_id}{suffix}", "message"))
        if task.depends_on:
            lines.append(_DetailLine("kv", "Depends on", ", ".join(task.depends_on), "warning"))
        lines.append(_DetailLine("blank"))
        lines.append(_DetailLine("heading", "Prompt", tone="accent"))
        for line in task.prompt.splitlines() or ("(empty)",):
            lines.append(_DetailLine("body", value=line, tone="text"))
        if task.summary:
            lines.append(_DetailLine("blank"))
            lines.append(_DetailLine("heading", "Summary", tone="addition"))
            for line in task.summary.splitlines():
                lines.append(_DetailLine("body", value=line, tone="text"))
        if task.error:
            lines.append(_DetailLine("blank"))
            lines.append(_DetailLine("heading", "Error / Reason", tone="error"))
            for line in task.error.splitlines():
                lines.append(_DetailLine("body", value=line, tone="error"))
        if task.output_excerpt and task.output_excerpt.strip() != task.summary.strip():
            lines.append(_DetailLine("blank"))
            lines.append(_DetailLine("heading", "Daemon Output", tone="search"))
            for line in task.output_excerpt.splitlines():
                lines.append(_DetailLine("body", value=line, tone="subtle"))
        return lines

    @staticmethod
    def _build_message_lines(
        task: BotTask, transcript: WorkerTranscript, *, icons: IconSet | None = None
    ) -> list[_DetailLine]:
        """Format live worktree daemon conversation messages & tool calls for the Worker Messages tab."""
        active_icons = icons if icons is not None else current_icons()
        lines: list[_DetailLine] = []
        if task.daemon_session_id:
            status_text = transcript.daemon_status or ("exited" if task.is_terminal else "starting")
            lines.append(_DetailLine("kv", "Worker", f"{task.daemon_session_id}  [{status_text}]", "message"))
        if not transcript.messages:
            lines.append(_DetailLine("blank"))
            if not task.daemon_session_id:
                lines.append(_DetailLine("body", value="Task has not spawned a worker daemon yet.", tone="muted"))
            else:
                lines.append(
                    _DetailLine(
                        "body",
                        value="No worker conversation messages recorded yet. Press r to refresh.",
                        tone="muted",
                    )
                )
            return lines
        for idx, msg in enumerate(transcript.messages):
            if idx > 0 or lines:
                lines.append(_DetailLine("blank"))
            if msg.role == "user":
                lines.append(_DetailLine("heading", "Dispatch Prompt", tone="accent"))
                for raw in msg.text.splitlines():
                    for wrapped in wrap_words(raw, 76) or [""]:
                        lines.append(_DetailLine("body", value=wrapped, tone="subtle"))
            elif msg.role == "assistant":
                lines.append(_DetailLine("heading", "Worker", tone="subagent"))
                if msg.text:
                    for raw in msg.text.splitlines():
                        for wrapped in wrap_words(raw, 76) or [""]:
                            lines.append(_DetailLine("body", value=wrapped, tone="text"))
                for call in msg.tool_calls:
                    lines.append(_DetailLine("body", value=f"{active_icons.task_running} {call}", tone="warning"))
            elif msg.role == "tool":
                tone = "error" if msg.is_error else "addition"
                icon = active_icons.task_failed if msg.is_error else active_icons.task_completed
                lines.append(_DetailLine("heading", f"{icon} {msg.tool_name or 'tool'}", tone=tone))
                excerpt_lines = msg.text.splitlines()[:8]
                for raw in excerpt_lines:
                    for wrapped in wrap_words(raw, 76) or [""]:
                        lines.append(_DetailLine("body", value=wrapped, tone="error" if msg.is_error else "subtle"))
                if len(msg.text.splitlines()) > 8:
                    lines.append(_DetailLine("body", value="… (truncated)", tone="muted"))
        return lines

    @staticmethod
    def _build_log_lines(task: BotTask, transcript: WorkerTranscript) -> list[_DetailLine]:
        """Format live daemon stderr/stdout log tail for the Daemon Log tab."""
        lines: list[_DetailLine] = []
        if task.daemon_session_id:
            status_text = transcript.daemon_status or ("exited" if task.is_terminal else "starting")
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

    def measure(self, constraints: Constraints) -> Size:
        w = min(constraints.max_width or 88, 92)
        active = self._active_lines()
        h = min(constraints.max_height or 26, max(14, len(active) + 5))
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
            msg_count = len(self._transcript.messages) if self._transcript is not None else None
            msg_label = f"2 Worker ({msg_count})" if msg_count is not None else "2 Worker"
            tabs: tuple[tuple[DetailTab, str], ...] = (
                ("overview", "1 Overview"),
                ("messages", msg_label),
                ("log", "3 Log"),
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
        body_h = max(0, h - (3 if show_tabs else 2))
        lines = self._active_lines()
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
        inner_w = max(1, w - 2)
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
                label_text = f"{entry.label}: "
                label_w = display_width(label_text)
                val_budget = max(1, inner_w - label_w)
                canvas.draw_spans(
                    x + 1,
                    ry,
                    (
                        Span(label_text, Style(foreground=theme.subtle, background=theme.surface)),
                        Span(
                            truncate(entry.value, val_budget, ellipsis=ELLIPSIS),
                            Style(foreground=fg, background=theme.surface, bold=entry.label == "Title"),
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
                    truncate(entry.value, max(1, inner_w - 2), ellipsis=ELLIPSIS),
                    Style(foreground=fg, background=theme.surface),
                    max_width=max(1, inner_w - 2),
                )

        footer_y = self.rect.bottom - 1
        if footer_y > body_top - 1:
            can_cancel = not self._task.is_terminal and self._on_cancel_task is not None
            hints: list[_HintSpec] = [
                ("Tab/←→", "tab", None),
                ("↑↓", "scroll", None),
                ("r", "refresh", None),
            ]
            if can_cancel:
                hints.append(("c", "cancel", "error"))
            hints.append(("Esc", "close", None))
            _paint_key_hints(
                canvas,
                x,
                footer_y,
                w,
                theme,
                hints,
                background=theme.surface_alt,
                focused=True,
            )

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            if event.action is MouseAction.SCROLL_UP:
                self._scroll = max(0, self._scroll - 3)
                host.invalidate()
                return True
            if event.action is MouseAction.SCROLL_DOWN:
                self._scroll += 3
                host.invalidate()
                return True
            if event.action is MouseAction.DOWN and event.button in (0, 1):
                for ty, x0, x1, tab_id in self._tab_hitboxes:
                    if event.y == ty and x0 <= event.x < x1:
                        self._set_tab(tab_id)
                        host.invalidate()
                        return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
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
                self._scroll = max(0, len(self._active_lines()) - max(1, self.rect.height - 3))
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
            if key in ("2", "m", "w"):
                self._set_tab("messages")
                host.invalidate()
                return True
            if key in ("3", "o", "L"):
                self._set_tab("log")
                host.invalidate()
                return True
            if key == "r":
                self._refresh()
                host.invalidate()
                return True
            if key in ("c", "x") and not self._task.is_terminal and self._on_cancel_task is not None:
                self._cancel_load()
                self._on_cancel_task(self._task)
                self._on_close()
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
    ) -> None:
        super().__init__()
        self._context = context
        self._coordinator = coordinator
        self._on_edit_bot = on_edit_bot
        self._store_root_provider = store_root_provider
        self._selected_task_id: str | None = None
        self._selected_section: _SectionId | None = None
        self._scroll = 0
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
            self._scroll = 0
            self._bot = None
            self._tasks = []
            self._loading = True
            self._refresh_snapshot()
        self.invalidate()

    def _on_bot_changed(self, bot_id: str) -> None:
        if self._context.bot_id == bot_id:
            self._refresh_snapshot()

    def _load_snapshot(self, bot_id: str | None) -> tuple[BotRecord | None, list[BotTask]]:
        bot = self._coordinator.registry.find(bot_id) if bot_id else None
        return bot, self._coordinator.tasks.list_tasks(bot.bot_id) if bot else []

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
            self._bot, self._tasks = self._load_snapshot(self._context.bot_id)
            self._loading = self._refresh_requested = False
            return

        async def _refresh() -> None:
            try:
                while self._refresh_requested:
                    self._refresh_requested = False
                    bot_id = self._context.bot_id
                    bot, tasks = await asyncio.to_thread(self._load_snapshot, bot_id)
                    if not self._unmounted and bot_id == self._context.bot_id and not self._refresh_requested:
                        self._bot, self._tasks = bot, tasks
                        self._loading = False
                        self._context.request_refresh()
                        self.invalidate()
            except (ZettCodeError, OSError) as error:
                self._loading = False
                self._context.notify(f"Could not load Bot tasks: {error}")
                self.invalidate()
            finally:
                self._refresh_task = None

        self._refresh_task = loop.create_task(_refresh())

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
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        self._pointer = None
        self._clear_pointer_cursor()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        # Do not cancel in-flight coordinator mutations (e.g. cancel_task) on unmount so a stopped daemon
        # never leaves its ledger entry stuck in 'running'. Clear references as tasks finish.
        self._background_tasks.clear()

    def _rows(self) -> tuple[list[_TaskRow], BotTaskCounts, int, str, str, str]:
        bot_id = self._context.bot_id
        if not bot_id:
            return [_TaskRow("empty", "No Bot linked to this session")], BotTaskCounts(), 5, "", "", ""
        if self._loading:
            return [_TaskRow("empty", "Loading Bot tasks…")], BotTaskCounts(), 5, "", "", ""
        bot = self._bot
        if bot is None:
            return [_TaskRow("empty", f"Bot '{bot_id}' not registered")], BotTaskCounts(), 5, "", "", ""
        tasks = self._tasks
        rows: list[_TaskRow] = []

        running = [t for t in tasks if t.status == "running"]
        pending = [t for t in tasks if t.status == "pending"]
        completed = [t for t in tasks if t.status == "completed"]
        failed = [t for t in tasks if t.status == "failed"]
        cancelled = [t for t in tasks if t.status == "cancelled"]
        counts = BotTaskCounts(
            running=len(running),
            pending=len(pending),
            completed=len(completed),
            failed=len(failed),
            cancelled=len(cancelled),
        )

        sections: list[tuple[_SectionId, str, list[BotTask]]] = [
            ("running", f"RUNNING ({len(running)}/{bot.max_concurrency})", running),
            ("pending", f"PENDING ({len(pending)})", pending),
            ("completed", f"COMPLETED ({len(completed)})", list(reversed(completed))),
        ]
        if failed:
            sections.append(("failed", f"FAILED ({len(failed)})", list(reversed(failed))))
        if cancelled:
            sections.append(("cancelled", f"CANCELLED ({len(cancelled)})", list(reversed(cancelled))))
        for sec_id, heading, items in sections:
            rows.append(_TaskRow("section", heading, section=sec_id))
            if sec_id in self._collapsed:
                continue
            if not items:
                rows.append(_TaskRow("empty", f"No {sec_id} tasks", section=sec_id))
                continue
            for task in items:
                rows.append(_TaskRow("task", task.title, section=sec_id, task=task))
        ws_label = bot.workspace.name or str(bot.workspace)
        return rows, counts, bot.max_concurrency, bot.role, bot.worker_permission, ws_label

    def _interactive_rows(self, rows: list[_TaskRow]) -> list[_TaskRow]:
        return [row for row in rows if row.kind in ("section", "task")]

    def _selectable_tasks(self, rows: list[_TaskRow]) -> list[BotTask]:
        return [row.task for row in rows if row.kind == "task" and row.task is not None]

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
        if task.is_terminal or not self._context.bot_id:
            return
        bot_id = self._context.bot_id

        async def _run() -> None:
            try:
                result = await self._coordinator.cancel_task(
                    bot_id, task.task_id, reason="Cancelled from Bot Tasks panel"
                )
                if not self._unmounted:
                    if result.status == "cancelled":
                        self._context.notify(f"Cancelled task {result.task_id}: {result.title}")
                    elif result.is_terminal:
                        self._context.notify(
                            f"Task {result.task_id} already finished ({result.status}): {result.title}"
                        )
                    else:
                        self._context.notify(
                            f"Task {result.task_id} could not be cancelled (status: {result.status}): {result.title}"
                        )
            except TaskCancelWorktreeError as error:
                if not self._unmounted:
                    self._context.notify(
                        f"Cancelled task {error.task.task_id}: {error.task.title} "
                        f"(warning: worktree cleanup failed: {error.worktree_error})"
                    )
            except Exception as error:  # noqa: BLE001
                if not self._unmounted:
                    self._context.notify(f"Could not cancel {task.task_id}: {error}")
            finally:
                if not self._unmounted:
                    self._context.request_refresh()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bg = loop.create_task(_run())
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)

    def _schedule_reconcile(self) -> None:
        if not self._context.bot_id:
            return
        bot_id = self._context.bot_id

        async def _run() -> None:
            try:
                dead = await self._coordinator.reconcile(bot_id)
                if dead and not self._unmounted:
                    self._context.notify(f"Marked {len(dead)} exited worker task(s) as failed")
            except Exception as error:  # noqa: BLE001
                if not self._unmounted:
                    self._context.notify(f"Refresh failed: {error}")
            finally:
                if not self._unmounted:
                    self._refresh_snapshot()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bg = loop.create_task(_run())
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)

    def _open_details(self, task: BotTask, *, initial_tab: DetailTab = "overview") -> None:
        bot_id = self._context.bot_id

        def _reload_task() -> BotTask | None:
            if not bot_id:
                return None
            try:
                return self._coordinator.get_task(bot_id, task.task_id)
            except Exception:  # noqa: BLE001
                return None

        store_root = self._coordinator.store_root
        if store_root is None and self._store_root_provider is not None:
            store_root = self._store_root_provider(self._context.workspace)
        workspace = self._context.workspace

        def _load_transcript(item: BotTask) -> WorkerTranscript:
            from zettcode.config import load_config

            root = store_root if store_root is not None else load_config(workspace, require_models=False).store
            return read_worker_transcript(item, store_root=root)

        detail = BotTaskDetailWidget(
            task,
            on_close=self._context.close_modal,
            on_cancel_task=self._schedule_cancel,
            initial_tab=initial_tab,
            task_reloader=_reload_task,
            transcript_loader=_load_transcript,
        )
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

    def _paint_summary(self, canvas: Canvas, x: int, y: int, w: int, counts: BotTaskCounts, max_conc: int) -> None:
        theme = self.theme
        icons = self.icons
        bg = theme.surface
        canvas.fill(x, y, w, 1, Style(background=bg))
        pad = Style(background=bg)
        gap = " " if w >= 28 else ""
        spans: list[Span] = [Span(" ", pad)]

        run_fg = theme.accent_bright if counts.running > 0 else theme.muted
        spans.append(
            Span(f"{icons.task_running}{gap}", Style(foreground=run_fg, background=bg, bold=counts.running > 0))
        )
        spans.append(
            Span(
                f"{counts.running}/{max_conc}",
                Style(foreground=run_fg, background=bg, bold=counts.running > 0),
            )
        )

        pend_fg = theme.warning if counts.pending > 0 else theme.muted
        spans.append(Span("  ", pad))
        spans.append(
            Span(f"{icons.task_pending}{gap}", Style(foreground=pend_fg, background=bg, bold=counts.pending > 0))
        )
        spans.append(Span(f"{counts.pending}", Style(foreground=pend_fg, background=bg, bold=counts.pending > 0)))

        done_fg = theme.addition if counts.completed > 0 else theme.muted
        spans.append(Span("  ", pad))
        spans.append(
            Span(f"{icons.task_completed}{gap}", Style(foreground=done_fg, background=bg, bold=counts.completed > 0))
        )
        spans.append(Span(f"{counts.completed}", Style(foreground=done_fg, background=bg, bold=counts.completed > 0)))

        if counts.failed:
            spans.append(Span("  ", pad))
            spans.append(
                Span(
                    f"{icons.task_failed}{gap}{counts.failed}", Style(foreground=theme.error, background=bg, bold=True)
                )
            )
        if counts.cancelled:
            spans.append(Span("  ", pad))
            spans.append(
                Span(f"{icons.task_cancelled}{gap}{counts.cancelled}", Style(foreground=theme.muted, background=bg))
            )

        canvas.draw_spans(x, y, tuple(spans), max_width=w)

    def _paint_bot_meta(
        self, canvas: Canvas, x: int, y: int, w: int, role: str, permission: str, ws_label: str
    ) -> None:
        theme = self.theme
        icons = self.icons
        bg = blend(theme.surface, theme.surface_alt, 0.35)
        canvas.fill(x, y, w, 1, Style(background=bg))
        perm_fg = _permission_color(theme, permission)
        perm_bg = blend(bg, perm_fg, 0.16)
        role_text = truncate(role, max(4, w - 12), ellipsis=ELLIPSIS)
        role_icon = icons.role_icon(role)
        left_spans = (
            Span(f" {role_icon} ", Style(foreground=theme.tools.subagent, background=bg, bold=True)),
            Span(role_text, Style(foreground=theme.tools.subagent, background=bg, bold=True)),
            Span(" ", Style(background=bg)),
            Span(f" {permission} ", Style(foreground=perm_fg, background=perm_bg, bold=True)),
        )
        left_w = sum(display_width(s.text) for s in left_spans)
        canvas.draw_spans(x, y, left_spans, max_width=w)
        if ws_label and left_w + 4 < w:
            ws_budget = w - left_w - 4
            ws_text = truncate(ws_label, max(1, ws_budget), ellipsis=ELLIPSIS)
            ws_w = display_width(ws_text) + 2
            wx = x + w - ws_w - 1
            canvas.draw_spans(
                wx,
                y,
                (
                    Span(f"{icons.folder} ", Style(foreground=theme.subtle, background=bg)),
                    Span(ws_text, Style(foreground=theme.muted, background=bg)),
                ),
                max_width=ws_w,
            )

    def _section_accent(self, section: _SectionId | None) -> str:
        theme = self.theme
        if section == "running":
            return theme.accent_bright
        if section == "pending":
            return theme.warning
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

        can_cancel = selected is not None and not selected.is_terminal
        cancel_tone = "error" if can_cancel else "muted"

        if focused:
            if selected is not None:
                top_hints: list[_HintSpec] = [
                    ("↑↓", "nav", None),
                    ("Enter", "view", None),
                    ("m", "msg", "accent"),
                    ("c", "cancel", cancel_tone),
                ]
                bottom_hints: list[_HintSpec] = [
                    ("←→", "fold", None),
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
                ("m", "msg", None),
                ("c", "cancel", cancel_tone),
                ("r", "sync", None),
            ]

        if content_rows >= 2:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)
            _paint_key_hints(canvas, x, content_y + 1, w, theme, bottom_hints, background=footer_bg, focused=focused)
        else:
            _paint_key_hints(canvas, x, content_y, w, theme, top_hints, background=footer_bg, focused=focused)

    def render(self, canvas: Canvas) -> None:
        self._row_hitboxes.clear()
        if self.rect.empty:
            return
        theme = self.theme
        icons = self.icons
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        rows, counts, max_conc, role, permission, ws_label = self._rows()
        sel_row = self._selected_row(rows)
        selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None
        focused = self.app is not None and self.app.focused_widget() is self
        guide_fg = blend(theme.border, theme.muted, 0.55)

        # Row 0: Colored summary bar; Row 1 (when space allows): Bot role & permission strip
        self._paint_summary(canvas, x, y, w, counts, max_conc)
        header_rows = 1
        if role and h >= 11:
            self._paint_bot_meta(canvas, x, y + 1, w, role, permission, ws_label)
            header_rows = 2

        footer_rows = self._footer_rows(h)
        list_y = y + header_rows
        list_h = max(0, h - header_rows - footer_rows)

        if sel_row is not None and list_h > 0:
            sel_idx = next((i for i, r in enumerate(rows) if r == sel_row), 0)
            if sel_idx < self._scroll:
                self._scroll = sel_idx
            elif sel_idx >= self._scroll + list_h:
                self._scroll = sel_idx - list_h + 1
        max_scroll = max(0, len(rows) - list_h)
        self._scroll = max(0, min(self._scroll, max_scroll))

        for offset in range(list_h):
            idx = self._scroll + offset
            if idx >= len(rows):
                break
            row = rows[idx]
            ry = list_y + offset
            self._row_hitboxes[ry] = row
            hovered = self._pointer is not None and self._pointer[1] == ry and x <= self._pointer[0] < x + w

            if row.kind == "section":
                sec_fg = self._section_accent(row.section)
                is_sec_focused = (
                    focused and sel_row is not None and sel_row.kind == "section" and row.section == sel_row.section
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
                            Style(
                                foreground=theme.accent_bright if is_sec_focused else sec_fg, background=bg, bold=True
                            ),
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
                task = row.task
                is_sel = focused and selected is not None and task.task_id == selected.task_id
                if is_sel:
                    row_bg: str | None = theme.selection
                elif hovered:
                    row_bg = theme.surface_alt
                else:
                    row_bg = None
                if row_bg is not None:
                    canvas.fill(x, ry, w, 1, Style(background=row_bg))
                glyph, g_fg = self._task_glyph(task)
                badge = ""
                badge_fg = theme.muted
                if task.status == "pending" and task.depends_on:
                    badge = f"↳{len(task.depends_on)}"
                    badge_fg = theme.warning
                elif task.branch:
                    short_branch = task.branch.rsplit("/", 1)[-1]
                    badge = f"{icons.branch} {short_branch[:9]}" if w >= 28 else short_branch[:10]
                    badge_fg = theme.tools.subagent if task.status == "running" else theme.tools.search
                badge_w = display_width(badge) + 1 if badge and w >= 22 else 0
                lead_span = (
                    Span("▌ ", Style(foreground=theme.accent_bright, background=row_bg, bold=True))
                    if is_sel
                    else Span("│ ", Style(foreground=guide_fg, background=row_bg))
                )
                title_budget = max(1, w - 5 - badge_w)
                title_fg = (
                    theme.text
                    if (is_sel or task.status == "running" or hovered)
                    else (theme.error if task.status == "failed" else theme.subtle)
                )
                canvas.draw_spans(
                    x,
                    ry,
                    (
                        Span(" ", Style(background=row_bg)),
                        lead_span,
                        Span(glyph, Style(foreground=g_fg, background=row_bg, bold=True)),
                        Span(" ", Style(background=row_bg)),
                        Span(
                            truncate(task.title, title_budget, ellipsis=ELLIPSIS),
                            Style(foreground=title_fg, background=row_bg, bold=is_sel or task.status == "running"),
                        ),
                    ),
                    max_width=max(1, w - badge_w),
                )
                if badge and badge_w > 0:
                    bx = x + w - display_width(badge) - 1
                    canvas.draw_text(
                        bx,
                        ry,
                        badge,
                        Style(foreground=badge_fg, background=row_bg),
                        max_width=display_width(badge),
                    )

        if footer_rows:
            self._paint_footer(canvas, x, w, footer_rows, focused=focused, selected=selected)

    def _task_glyph(self, task: BotTask) -> tuple[str, str]:
        theme = self.theme
        icons = self.icons
        if task.status == "running":
            return icons.task_running, theme.accent_bright
        if task.status == "pending":
            return icons.task_pending, theme.warning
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
                self._scroll = max(0, self._scroll - 2)
                host.invalidate()
                return True
            if event.action is MouseAction.SCROLL_DOWN:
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
                        self._selected_task_id = None
                        self._selected_section = row.section
                        if row.section in self._collapsed:
                            self._collapsed.remove(row.section)
                        else:
                            self._collapsed.add(row.section)
                        host.invalidate()
                        return True
                    if row.kind == "task" and row.task is not None:
                        was_selected = self._selected_task_id == row.task.task_id
                        self._selected_task_id = row.task.task_id
                        self._selected_section = None
                        host.invalidate()
                        if was_selected:
                            self._open_details(row.task)
                        return True
                host.invalidate()
                return True
            return False

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            rows, _, _, _, _, _ = self._rows()
            interactive = self._interactive_rows(rows)
            sel_row = self._selected_row(rows)
            selected = sel_row.task if sel_row is not None and sel_row.kind == "task" else None

            if key in ("down", "j") and interactive:
                idx = next((i for i, r in enumerate(interactive) if r == sel_row), -1)
                nxt = interactive[(idx + 1) % len(interactive)]
                if nxt.kind == "task" and nxt.task is not None:
                    self._selected_task_id = nxt.task.task_id
                    self._selected_section = None
                else:
                    self._selected_task_id = None
                    self._selected_section = nxt.section
                host.invalidate()
                return True
            if key in ("up", "k") and interactive:
                idx = next((i for i, r in enumerate(interactive) if r == sel_row), 0)
                prev = interactive[(idx - 1) % len(interactive)]
                if prev.kind == "task" and prev.task is not None:
                    self._selected_task_id = prev.task.task_id
                    self._selected_section = None
                else:
                    self._selected_task_id = None
                    self._selected_section = prev.section
                host.invalidate()
                return True
            if key in ("left", "h") and sel_row is not None:
                sec = sel_row.section
                if sec is not None:
                    self._collapsed.add(sec)
                    self._selected_task_id = None
                    self._selected_section = sec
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
                    host.invalidate()
                    return True
                if selected is not None:
                    self._open_details(selected)
                    return True
            if key in ("enter", "space") and sel_row is not None:
                if sel_row.kind == "section" and sel_row.section is not None:
                    sec = sel_row.section
                    if sec in self._collapsed:
                        self._collapsed.remove(sec)
                    else:
                        self._collapsed.add(sec)
                    host.invalidate()
                    return True
                if selected is not None and key == "enter":
                    self._open_details(selected)
                    return True
                if selected is not None and key == "space" and sel_row.section is not None:
                    self._collapsed.add(sel_row.section)
                    self._selected_task_id = None
                    self._selected_section = sel_row.section
                    host.invalidate()
                    return True
            if key in ("m", "w") and selected is not None:
                self._open_details(selected, initial_tab="messages")
                return True
            if key in ("o", "L") and selected is not None:
                self._open_details(selected, initial_tab="log")
                return True
            if key in ("c", "x"):
                if selected is not None and not selected.is_terminal:
                    self._schedule_cancel(selected)
                    return True
            if key == "e" and self._on_edit_bot is not None and self._context.bot_id:
                self._on_edit_bot(self._context.bot_id)
                return True
            if key == "r":
                self._schedule_reconcile()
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
    ) -> None:
        self._coordinator_provider = coordinator_provider
        self._on_edit_bot = on_edit_bot
        self._store_root_provider = store_root_provider
        self._widget: BotTasksWidget | None = None

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        """Install or clear the callback invoked when pressing ``e`` inside the Bot Tasks panel."""
        self._on_edit_bot = callback

    def set_store_root_provider(self, provider: Callable[[Path], Path | None] | None) -> None:
        """Install or clear the store-root lookup used when inspecting worker transcripts."""
        self._store_root_provider = provider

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
        )
        self._widget = widget
        return widget

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        if isinstance(widget, BotTasksWidget):
            self._widget = widget
            widget._on_edit_bot = self._on_edit_bot
            widget._store_root_provider = self._store_root_provider
            widget.update_context(context)

    def on_unmount(self, widget: Widget) -> None:
        if isinstance(widget, BotTasksWidget):
            widget.on_unmount()
            if self._widget is widget:
                self._widget = None
