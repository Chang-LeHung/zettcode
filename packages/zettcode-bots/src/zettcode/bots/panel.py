"""Interactive right-sidebar ``BotTasksPanel`` showing Running / Pending / Completed worktree tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTask, BotTaskCounts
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
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate

from .runtime import get_bot_coordinator

__all__ = [
    "BotTaskDetailWidget",
    "BotTasksPanel",
    "BotTasksWidget",
]


@dataclass(frozen=True, slots=True)
class _TaskRow:
    kind: Literal["section", "task", "empty"]
    label: str
    section: Literal["running", "pending", "completed"] | None = None
    task: BotTask | None = None


class BotTaskDetailWidget(Widget):
    """Scrollable task detail modal showing metadata, prompt, summary/error, output excerpt, and cancel action."""

    def __init__(
        self,
        task: BotTask,
        *,
        on_close: Callable[[], None],
        on_cancel_task: Callable[[BotTask], None] | None = None,
    ) -> None:
        super().__init__()
        self._task = task
        self._on_close = on_close
        self._on_cancel_task = on_cancel_task
        self._scroll = 0
        self._lines = self._build_lines(task)

    @property
    def focusable(self) -> bool:
        return True

    @staticmethod
    def _build_lines(task: BotTask) -> list[tuple[str, str]]:
        """Build ``(tone, text)`` display lines for the task detail modal."""
        lines: list[tuple[str, str]] = [
            ("accent", f"{task.task_id}  [{task.status.upper()}]  {task.title}"),
            ("muted", f"Bot: {task.bot_id}"),
        ]
        if task.branch:
            lines.append(("muted", f"Branch: {task.branch}"))
        if task.worktree_path is not None:
            lines.append(("muted", f"Worktree: {task.worktree_path}"))
        if task.daemon_session_id:
            lines.append(("muted", f"Daemon: {task.daemon_session_id}"))
        if task.depends_on:
            lines.append(("muted", f"Depends on: {', '.join(task.depends_on)}"))
        lines.append(("text", ""))
        lines.append(("accent", "Prompt:"))
        for line in task.prompt.splitlines() or ("(empty)",):
            lines.append(("text", f"  {line}"))
        if task.summary:
            lines.append(("text", ""))
            lines.append(("addition", "Summary:"))
            for line in task.summary.splitlines():
                lines.append(("text", f"  {line}"))
        if task.error:
            lines.append(("text", ""))
            lines.append(("warning", "Error / Reason:"))
            for line in task.error.splitlines():
                lines.append(("warning", f"  {line}"))
        if task.output_excerpt and task.output_excerpt.strip() != task.summary.strip():
            lines.append(("text", ""))
            lines.append(("accent", "Daemon Output:"))
            for line in task.output_excerpt.splitlines():
                lines.append(("subtle", f"  {line}"))
        return lines

    def measure(self, constraints: Constraints) -> Size:
        w = min(constraints.max_width or 80, 86)
        h = min(constraints.max_height or 24, max(12, len(self._lines) + 4))
        return constraints.constrain(Size(max(36, w), max(10, h)))

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        canvas.fill(x, y, w, h, Style(background=theme.surface))
        canvas.fill(x, y, w, 1, Style(background=theme.surface_alt))
        header = f" ◈ Task Details: {self._task.task_id}"
        canvas.draw_text(
            x,
            y,
            truncate(header, w, ellipsis=ELLIPSIS),
            Style(foreground=theme.text, background=theme.surface_alt, bold=True),
            max_width=w,
        )

        body_h = max(0, h - 2)
        max_scroll = max(0, len(self._lines) - body_h)
        self._scroll = max(0, min(self._scroll, max_scroll))
        tone_colors = {
            "accent": theme.accent_bright,
            "addition": theme.addition,
            "warning": theme.warning,
            "subtle": theme.subtle,
            "muted": theme.muted,
            "text": theme.text,
        }
        for offset in range(body_h):
            idx = self._scroll + offset
            if idx >= len(self._lines):
                break
            tone, text = self._lines[idx]
            fg = tone_colors.get(tone, theme.text)
            canvas.draw_text(
                x + 1,
                y + 1 + offset,
                truncate(text, max(1, w - 2), ellipsis=ELLIPSIS),
                Style(foreground=fg, background=theme.surface, bold=tone in ("accent", "addition")),
                max_width=max(1, w - 2),
            )

        footer_y = self.rect.bottom - 1
        if footer_y > y:
            canvas.fill(x, footer_y, w, 1, Style(background=theme.surface_alt))
            can_cancel = not self._task.is_terminal and self._on_cancel_task is not None
            hint = " ↑↓ scroll  c cancel task  Esc close" if can_cancel else " ↑↓ scroll  Esc close"
            canvas.draw_text(
                x,
                footer_y,
                truncate(hint, w, ellipsis=ELLIPSIS),
                Style(foreground=theme.subtle, background=theme.surface_alt),
                max_width=w,
            )

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            if key == "escape":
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
            if key in ("c", "x") and not self._task.is_terminal and self._on_cancel_task is not None:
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
    ) -> None:
        super().__init__()
        self._context = context
        self._coordinator = coordinator
        self._selected_task_id: str | None = None
        self._scroll = 0
        self._collapsed: set[str] = set()
        self._row_hitboxes: dict[int, _TaskRow] = {}
        self._unsubscribe: Callable[[], None] | None = coordinator.subscribe(self._on_bot_changed)
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._unmounted = False

    @property
    def focusable(self) -> bool:
        return True

    def update_context(self, context: RightPanelContext) -> None:
        """Refresh bound context when switching between Bot sessions."""
        if context.bot_id != self._context.bot_id:
            self._selected_task_id = None
            self._scroll = 0
        self._context = context
        self.invalidate()

    def _on_bot_changed(self, bot_id: str) -> None:
        if self._context.bot_id == bot_id:
            self._context.request_refresh()
            self.invalidate()

    def on_unmount(self) -> None:
        self._unmounted = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        # Do not cancel in-flight coordinator mutations (e.g. cancel_task) on unmount so a stopped daemon
        # never leaves its ledger entry stuck in 'running'. Clear references as tasks finish.
        self._background_tasks.clear()

    def _rows(self) -> tuple[list[_TaskRow], BotTaskCounts, int]:
        bot_id = self._context.bot_id
        if not bot_id:
            return [_TaskRow("empty", "No Bot linked to this session")], BotTaskCounts(), 3
        bot = self._coordinator.registry.find(bot_id)
        if bot is None:
            return [_TaskRow("empty", f"Bot '{bot_id}' not registered")], BotTaskCounts(), 3
        tasks = self._coordinator.list_tasks(bot_id)
        counts = self._coordinator.counts(bot_id)
        rows: list[_TaskRow] = []

        running = [t for t in tasks if t.status == "running"]
        pending = [t for t in tasks if t.status == "pending"]
        finished = [t for t in tasks if t.is_terminal]

        sections: tuple[tuple[Literal["running", "pending", "completed"], str, list[BotTask]], ...] = (
            ("running", f"RUNNING ({len(running)}/{bot.max_concurrency})", running),
            ("pending", f"PENDING ({len(pending)})", pending),
            ("completed", f"COMPLETED ({len(finished)})", list(reversed(finished))),
        )
        for sec_id, heading, items in sections:
            rows.append(_TaskRow("section", heading, section=sec_id))
            if sec_id in self._collapsed:
                continue
            if not items:
                rows.append(_TaskRow("empty", f"No {sec_id} tasks", section=sec_id))
                continue
            for task in items:
                rows.append(_TaskRow("task", task.title, section=sec_id, task=task))
        return rows, counts, bot.max_concurrency

    def _selectable_tasks(self, rows: list[_TaskRow]) -> list[BotTask]:
        return [row.task for row in rows if row.kind == "task" and row.task is not None]

    def _selected_task(self, rows: list[_TaskRow]) -> BotTask | None:
        tasks = self._selectable_tasks(rows)
        if not tasks:
            self._selected_task_id = None
            return None
        for task in tasks:
            if task.task_id == self._selected_task_id:
                return task
        self._selected_task_id = tasks[0].task_id
        return tasks[0]

    def _schedule_cancel(self, task: BotTask) -> None:
        if task.is_terminal or not self._context.bot_id:
            return
        bot_id = self._context.bot_id

        async def _run() -> None:
            try:
                await self._coordinator.cancel_task(bot_id, task.task_id, reason="Cancelled from Bot Tasks panel")
                if not self._unmounted:
                    self._context.notify(f"Cancelled task {task.task_id}: {task.title}")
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
                    self._context.request_refresh()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        bg = loop.create_task(_run())
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)

    def _open_details(self, task: BotTask) -> None:
        detail = BotTaskDetailWidget(
            task,
            on_close=self._context.close_modal,
            on_cancel_task=self._schedule_cancel,
        )
        self._context.open_modal(detail)

    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 34
        h = constraints.max_height if constraints.max_height is not None else 12
        return constraints.constrain(Size(w, h))

    def render(self, canvas: Canvas) -> None:
        self._row_hitboxes.clear()
        if self.rect.empty:
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        rows, counts, max_conc = self._rows()
        selected = self._selected_task(rows)
        focused = self.app is not None and self.app.focused_widget() is self

        # Summary bar (row 0)
        summary_y = y
        summary_bg = theme.surface
        canvas.fill(x, summary_y, w, 1, Style(background=summary_bg))
        summary_text = f" {counts.running}/{max_conc}⚡  {counts.pending}…  {counts.completed}✓"
        if counts.failed:
            summary_text += f"  {counts.failed}✗"
        canvas.draw_text(
            x,
            summary_y,
            truncate(summary_text, w, ellipsis=ELLIPSIS),
            Style(foreground=theme.subtle, background=summary_bg),
            max_width=w,
        )

        footer_rows = 1 if h >= 5 else 0
        list_y = y + 1
        list_h = max(0, h - 1 - footer_rows)

        if selected is not None and list_h > 0:
            sel_idx = next(
                (i for i, r in enumerate(rows) if r.task is not None and r.task.task_id == selected.task_id), 0
            )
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
            if row.kind == "section":
                bg = blend(theme.surface, theme.surface_alt, 0.45)
                arrow = "▸" if row.section in self._collapsed else "▾"
                canvas.fill(x, ry, w, 1, Style(background=bg))
                canvas.draw_spans(
                    x,
                    ry,
                    (
                        Span(f" {arrow} ", Style(foreground=theme.accent, background=bg, bold=True)),
                        Span(
                            truncate(row.label, max(1, w - 3), ellipsis=ELLIPSIS),
                            Style(foreground=theme.subtle, background=bg, bold=True),
                        ),
                    ),
                    max_width=w,
                )
            elif row.kind == "empty":
                canvas.draw_text(
                    x + 2,
                    ry,
                    truncate(row.label, max(1, w - 3), ellipsis=ELLIPSIS),
                    Style(foreground=theme.muted),
                    max_width=max(1, w - 3),
                )
            elif row.kind == "task" and row.task is not None:
                task = row.task
                is_sel = selected is not None and task.task_id == selected.task_id
                row_bg = theme.selection if (is_sel and focused) else (theme.surface if is_sel else None)
                if row_bg is not None:
                    canvas.fill(x, ry, w, 1, Style(background=row_bg))
                glyph, g_fg = self._task_glyph(task)
                badge = ""
                if task.status == "pending" and task.depends_on:
                    badge = f"↳{len(task.depends_on)}"
                elif task.branch:
                    badge = task.branch.rsplit("/", 1)[-1][:10]
                badge_w = display_width(badge) + 1 if badge and w >= 22 else 0
                title_budget = max(1, w - 4 - badge_w)
                canvas.draw_spans(
                    x,
                    ry,
                    (
                        Span(" ", Style(background=row_bg)),
                        Span(glyph, Style(foreground=g_fg, background=row_bg, bold=True)),
                        Span(" ", Style(background=row_bg)),
                        Span(
                            truncate(task.title, title_budget, ellipsis=ELLIPSIS),
                            Style(
                                foreground=theme.text if (is_sel or task.status == "running") else theme.subtle,
                                background=row_bg,
                                bold=is_sel,
                            ),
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
                        Style(foreground=theme.muted, background=row_bg),
                        max_width=display_width(badge),
                    )

        if footer_rows:
            fy = self.rect.bottom - 1
            canvas.fill(x, fy, w, 1, Style(background=theme.surface_alt))
            hint = " ↑↓ nav · Enter view · c cancel" if focused else " Ctrl+X i focus · [ ] size"
            canvas.draw_text(
                x,
                fy,
                truncate(hint, w, ellipsis=ELLIPSIS),
                Style(foreground=theme.muted, background=theme.surface_alt),
                max_width=w,
            )

    def _task_glyph(self, task: BotTask) -> tuple[str, str]:
        theme = self.theme
        if task.status == "running":
            return "⚡", theme.accent_bright
        if task.status == "pending":
            return "…", theme.subtle
        if task.status == "completed":
            return "✓", theme.addition
        if task.status == "failed":
            return "✗", theme.warning
        return "⊘", theme.muted

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button in (0, 1):
            if not self.rect.contains(event.x, event.y):
                return False
            host.focus(self)
            row = self._row_hitboxes.get(event.y)
            if row is not None:
                if row.kind == "section" and row.section is not None:
                    if row.section in self._collapsed:
                        self._collapsed.remove(row.section)
                    else:
                        self._collapsed.add(row.section)
                    host.invalidate()
                    return True
                if row.kind == "task" and row.task is not None:
                    was_selected = self._selected_task_id == row.task.task_id
                    self._selected_task_id = row.task.task_id
                    host.invalidate()
                    if was_selected:
                        self._open_details(row.task)
                    return True
            host.invalidate()
            return True

        if isinstance(event, (KeyEvent, TextEvent)):
            key = event_key(event)
            rows, _, _ = self._rows()
            tasks = self._selectable_tasks(rows)
            if key in ("down", "j") and tasks:
                idx = next((i for i, t in enumerate(tasks) if t.task_id == self._selected_task_id), -1)
                self._selected_task_id = tasks[(idx + 1) % len(tasks)].task_id
                host.invalidate()
                return True
            if key in ("up", "k") and tasks:
                idx = next((i for i, t in enumerate(tasks) if t.task_id == self._selected_task_id), 0)
                self._selected_task_id = tasks[(idx - 1) % len(tasks)].task_id
                host.invalidate()
                return True
            if key == "enter":
                selected = self._selected_task(rows)
                if selected is not None:
                    self._open_details(selected)
                    return True
            if key in ("c", "x"):
                selected = self._selected_task(rows)
                if selected is not None and not selected.is_terminal:
                    self._schedule_cancel(selected)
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

    def __init__(self, *, coordinator_provider: Callable[[], BotCoordinator] = get_bot_coordinator) -> None:
        self._coordinator_provider = coordinator_provider
        self._current_bot_id: str | None = None

    @property
    def title(self) -> str:  # type: ignore[override]
        if self._current_bot_id:
            bot = self._coordinator_provider().registry.find(self._current_bot_id)
            if bot is not None:
                return f"{bot.name} · Tasks"
        return "Bot Tasks"

    def build(self, context: RightPanelContext) -> Widget:
        self._current_bot_id = context.bot_id
        return BotTasksWidget(context, coordinator=self._coordinator_provider())

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        self._current_bot_id = context.bot_id
        if isinstance(widget, BotTasksWidget):
            widget.update_context(context)

    def on_unmount(self, widget: Widget) -> None:
        if isinstance(widget, BotTasksWidget):
            widget.on_unmount()
