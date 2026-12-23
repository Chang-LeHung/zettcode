"""Dedicated transcript presenters for ``zettcode-bots`` worktree orchestration tools."""

from __future__ import annotations

import json
from typing import Any

from zettcode.plugin_api.entries import Entry, EntryStatus, ToolEntry
from zettcode.plugin_api.presenters import (
    CONTENT_INDENT,
    NextPresenter,
    Presenter,
    ToolDisplayMode,
    current_tool_display,
)
from zettcode.tui import (
    DONE,
    ELLIPSIS,
    EXPANDED,
    FAILED,
    MARKER,
    SKIPPED,
    STATUS,
    Span,
    Style,
    TextLine,
    Theme,
    current_icons,
)
from zettcode.tui.render import blend, display_width, layout_rich_lines, truncate, wrap_words

from .extension import (
    BOT_CANCEL_TASK_TOOL,
    BOT_DISPATCH_TASK_TOOL,
    BOT_GET_TASK_TOOL,
    BOT_LIST_TASKS_TOOL,
)

__all__ = ["BotToolsPresenter"]

_BOT_TOOL_NAMES = frozenset(
    {
        BOT_DISPATCH_TASK_TOOL,
        BOT_LIST_TASKS_TOOL,
        BOT_GET_TASK_TOOL,
        BOT_CANCEL_TASK_TOOL,
    }
)

_PREVIEW_TABLE_ROWS = 8
_EXPANDED_TABLE_ROWS = 30


def _duration_text(seconds: float) -> str:
    if seconds < 1.0:
        return f"{int(seconds * 1000)}ms"
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    minutes, rem = divmod(int(seconds), 60)
    return f"{minutes}m {rem:02d}s"


def _parse_json_payload(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _status_badge(status: str, theme: Theme) -> tuple[str, str]:
    icons = current_icons()
    norm = status.lower()
    if norm == "running":
        return f"{icons.task_running} running", theme.accent_bright
    if norm == "pending":
        return f"{icons.task_pending} pending", theme.warning
    if norm == "completed":
        return f"{icons.task_completed} done", theme.addition
    if norm == "failed":
        return f"{icons.task_failed} failed", theme.error
    if norm == "cancelled":
        return f"{icons.task_cancelled} cancel", theme.muted
    return norm or "-", theme.subtle


def _pad_cell(text: str, width: int) -> str:
    clipped = truncate(text, width, ellipsis=ELLIPSIS)
    rem = max(0, width - display_width(clipped))
    return clipped + (" " * rem)


def _tree_lead(index: int, total: int, has_more: bool = False) -> str:
    branch = "└ " if (index == total - 1 and not has_more) else "│ "
    return (" " * CONTENT_INDENT) + branch


class BotToolsPresenter(Presenter[ToolEntry]):
    """Renders Bot orchestration tool calls as clean tables and structured cards in the transcript."""

    gutter = True
    priority = 20

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        if isinstance(entry, ToolEntry) and entry.presentation_tool in _BOT_TOOL_NAMES:
            return self
        return next(entry)

    def lines(self, entry: ToolEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        del frame
        running = entry.running
        payload = None if running else _parse_json_payload(entry.text)
        tool_error = (
            payload.get("error")
            if isinstance(payload, dict) and "task_id" not in payload and "tasks" not in payload
            else None
        )
        is_failed = entry.status is EntryStatus.FAILED or bool(tool_error)
        symbol = (
            STATUS
            if running
            else (
                FAILED
                if is_failed
                else {
                    EntryStatus.COMPLETED: DONE,
                    EntryStatus.SKIPPED: SKIPPED,
                }.get(entry.status, STATUS)
            )
        )
        hue = (
            theme.error
            if is_failed
            else (theme.warning if entry.status is EntryStatus.SKIPPED else theme.tools.subagent)
        )
        marker_fg = theme.addition if (entry.status is EntryStatus.COMPLETED and not is_failed) else hue
        muted = Style(foreground=theme.muted)
        compact = current_tool_display() is ToolDisplayMode.COMPACT
        timing = f"  {_duration_text(entry.duration)}" if entry.duration is not None else ""
        disclosure = "" if not entry.foldable else (f" {EXPANDED}" if entry.expanded else f" {MARKER}")

        verb, subject, extra_spans = self._heading_parts(entry, payload, theme, is_failed=is_failed)
        heading: list[Span] = [
            Span(f"{symbol} ", Style(foreground=marker_fg)),
            Span(verb, Style(foreground=hue, bold=not is_failed and entry.status is not EntryStatus.SKIPPED)),
        ]
        if subject:
            heading.append(Span(f" {subject}", Style(foreground=theme.error if is_failed else theme.text)))
        heading.extend(extra_spans)
        if timing:
            heading.append(Span(timing, muted))
        if disclosure:
            heading.append(Span(disclosure, muted))

        rows: list[TextLine] = [TextLine(), TextLine(tuple(heading))]
        if running:
            rows.append(
                TextLine((Span(_tree_lead(0, 1), muted), Span(f"Running{ELLIPSIS}", Style(foreground=theme.subtle))))
            )
        elif compact and not entry.expanded:
            if is_failed:
                err_text = str(tool_error or entry.text).splitlines()[0] if (tool_error or entry.text) else "Failed"
                rows.append(
                    TextLine(
                        (
                            Span(_tree_lead(0, 1), muted),
                            Span(truncate(err_text, max(1, width - 4)), Style(foreground=theme.error)),
                        )
                    )
                )
        else:
            if tool_error:
                rows.extend(self._error_rows(str(tool_error), width, theme, muted))
            elif payload is not None:
                tool_name = entry.presentation_tool
                if tool_name == BOT_LIST_TASKS_TOOL:
                    rows.extend(self._list_table_rows(payload, width, theme, muted, expanded=entry.expanded))
                elif tool_name == BOT_DISPATCH_TASK_TOOL:
                    rows.extend(self._dispatch_card_rows(payload, width, theme, muted))
                elif tool_name == BOT_GET_TASK_TOOL:
                    rows.extend(self._detail_card_rows(payload, width, theme, muted, expanded=entry.expanded))
                elif tool_name == BOT_CANCEL_TASK_TOOL:
                    rows.extend(self._cancel_card_rows(payload, width, theme, muted))
            elif entry.text:
                rows.extend(self._fallback_rows(entry.text, width, theme, muted))

        return [layout_rich_lines((line,), width, wrap=False)[0] if line.spans else line for line in rows]

    @staticmethod
    def _heading_parts(
        entry: ToolEntry,
        payload: dict[str, Any] | None,
        theme: Theme,
        *,
        is_failed: bool,
    ) -> tuple[str, str, list[Span]]:
        tool_name = entry.presentation_tool
        extras: list[Span] = []
        if tool_name == BOT_LIST_TASKS_TOOL:
            bot_id = str(payload.get("bot_id", "")) if isinstance(payload, dict) else ""
            counts = (
                payload.get("counts") if isinstance(payload, dict) and isinstance(payload.get("counts"), dict) else None
            )
            if counts is not None and not is_failed:
                icons = current_icons()
                run_n = int(counts.get("running", 0))
                pend_n = int(counts.get("pending", 0))
                done_n = int(counts.get("completed", 0))
                fail_n = int(counts.get("failed", 0))
                cancel_n = int(counts.get("cancelled", 0))
                extras.append(Span("  ", Style()))
                extras.append(
                    Span(
                        f"{icons.task_running}{run_n}",
                        Style(foreground=theme.accent_bright if run_n else theme.muted, bold=run_n > 0),
                    )
                )
                extras.append(Span(" ", Style()))
                extras.append(
                    Span(
                        f"{icons.task_pending}{pend_n}",
                        Style(foreground=theme.warning if pend_n else theme.muted, bold=pend_n > 0),
                    )
                )
                extras.append(Span(" ", Style()))
                extras.append(
                    Span(
                        f"{icons.task_completed}{done_n}",
                        Style(foreground=theme.addition if done_n else theme.muted, bold=done_n > 0),
                    )
                )
                if fail_n:
                    extras.append(Span(" ", Style()))
                    extras.append(Span(f"{icons.task_failed}{fail_n}", Style(foreground=theme.error, bold=True)))
                if cancel_n:
                    extras.append(Span(" ", Style()))
                    extras.append(Span(f"{icons.task_cancelled}{cancel_n}", Style(foreground=theme.muted, bold=False)))
            return "Bot Tasks", bot_id, extras

        if tool_name == BOT_DISPATCH_TASK_TOOL:
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "")) if isinstance(payload, dict) else ""
            if status and not is_failed:
                badge_txt, badge_fg = _status_badge(status, theme)
                extras.extend(
                    [
                        Span("  ", Style()),
                        Span(
                            f" {badge_txt} ",
                            Style(foreground=badge_fg, background=blend(theme.surface_alt, badge_fg, 0.20), bold=True),
                        ),
                    ]
                )
            return "Dispatch Task", title, extras

        if tool_name == BOT_GET_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "")) if isinstance(payload, dict) else ""
            subject = f"{tid} · {title}" if tid and title else (tid or title)
            if status and not is_failed:
                badge_txt, badge_fg = _status_badge(status, theme)
                extras.extend(
                    [
                        Span("  ", Style()),
                        Span(
                            f" {badge_txt} ",
                            Style(foreground=badge_fg, background=blend(theme.surface_alt, badge_fg, 0.20), bold=True),
                        ),
                    ]
                )
            return "Task Detail", subject, extras

        if tool_name == BOT_CANCEL_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "cancelled")) if isinstance(payload, dict) else "cancelled"
            subject = f"{tid} · {title}" if tid and title else (tid or title)
            if not is_failed and payload is not None:
                badge_txt, badge_fg = _status_badge(status, theme)
                extras.extend(
                    [
                        Span("  ", Style()),
                        Span(
                            f" {badge_txt} ",
                            Style(foreground=badge_fg, background=blend(theme.surface_alt, badge_fg, 0.20), bold=True),
                        ),
                    ]
                )
            return "Cancel Task", subject, extras

        return entry.title, "", extras

    @staticmethod
    def _error_rows(message: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(12, width - CONTENT_INDENT * 2 - 2)
        wrapped = wrap_words(message, room) or [message]
        err_style = Style(foreground=theme.error)
        return [
            TextLine((Span(_tree_lead(i, len(wrapped)), muted), Span(line, err_style)))
            for i, line in enumerate(wrapped)
        ]

    @staticmethod
    def _list_table_rows(
        payload: dict[str, Any],
        width: int,
        theme: Theme,
        muted: Style,
        *,
        expanded: bool,
    ) -> list[TextLine]:
        raw_tasks = payload.get("tasks")
        tasks = [item for item in raw_tasks if isinstance(item, dict)] if isinstance(raw_tasks, list) else []
        if not tasks:
            return [
                TextLine((Span(_tree_lead(0, 1), muted), Span("No tasks in queue.", Style(foreground=theme.muted))))
            ]

        limit = _EXPANDED_TABLE_ROWS if expanded else _PREVIEW_TABLE_ROWS
        shown = tasks[:limit]
        omitted = max(0, len(tasks) - len(shown))

        avail = max(32, width - CONTENT_INDENT * 2 - 2)
        id_w = min(10, max(6, max(display_width(str(t.get("task_id", ""))) for t in shown)))
        status_w = 10
        show_deps = avail >= 66
        show_branch = avail >= 52
        deps_w = 10 if show_deps else 0
        branch_w = 12 if show_branch else 0
        gaps = 2 * (2 + int(show_branch) + int(show_deps))
        title_w = max(10, avail - id_w - status_w - branch_w - deps_w - gaps)

        hdr_style = Style(foreground=theme.subtle, bold=True)
        rule_style = Style(foreground=theme.border)
        sep = Span("  ", Style())

        header_spans: list[Span] = [
            Span(_tree_lead(0, len(shown) + 2, has_more=True), muted),
            Span(_pad_cell("ID", id_w), hdr_style),
            sep,
            Span(_pad_cell("STATUS", status_w), hdr_style),
            sep,
            Span(_pad_cell("TITLE", title_w), hdr_style),
        ]
        rule_parts = ["─" * id_w, "─" * status_w, "─" * title_w]
        if show_branch:
            header_spans.extend([sep, Span(_pad_cell("BRANCH", branch_w), hdr_style)])
            rule_parts.append("─" * branch_w)
        if show_deps:
            header_spans.extend([sep, Span(_pad_cell("DEPS", deps_w), hdr_style)])
            rule_parts.append("─" * deps_w)

        lines: list[TextLine] = [
            TextLine(tuple(header_spans)),
            TextLine(
                (Span(_tree_lead(1, len(shown) + 2, has_more=True), muted), Span("  ".join(rule_parts), rule_style))
            ),
        ]

        for idx, task in enumerate(shown):
            tid = str(task.get("task_id", ""))
            status = str(task.get("status", ""))
            title = str(task.get("title", ""))
            branch_raw = str(task.get("branch") or "")
            branch = branch_raw.rsplit("/", 1)[-1] if branch_raw else "-"
            deps_list = task.get("depends_on")
            deps = ",".join(str(d) for d in deps_list) if isinstance(deps_list, list) and deps_list else "-"
            badge_txt, badge_fg = _status_badge(status, theme)
            is_last = idx == len(shown) - 1 and omitted == 0
            lead = (" " * CONTENT_INDENT) + ("└ " if is_last else "│ ")
            row_spans: list[Span] = [
                Span(lead, muted),
                Span(_pad_cell(tid, id_w), Style(foreground=theme.tools.message)),
                sep,
                Span(_pad_cell(badge_txt, status_w), Style(foreground=badge_fg, bold=status == "running")),
                sep,
                Span(
                    _pad_cell(title, title_w),
                    Style(
                        foreground=theme.error
                        if status == "failed"
                        else (theme.text if status == "running" else theme.subtle),
                        bold=status == "running",
                    ),
                ),
            ]
            if show_branch:
                row_spans.extend(
                    [
                        sep,
                        Span(
                            _pad_cell(branch, branch_w),
                            Style(foreground=theme.tools.subagent if branch != "-" else theme.muted),
                        ),
                    ]
                )
            if show_deps:
                row_spans.extend(
                    [
                        sep,
                        Span(_pad_cell(deps, deps_w), Style(foreground=theme.warning if deps != "-" else theme.muted)),
                    ]
                )
            lines.append(TextLine(tuple(row_spans)))

        if omitted:
            lines.append(
                TextLine(
                    (Span((" " * CONTENT_INDENT) + "└ ", muted), Span(f"{ELLIPSIS} {omitted} more task(s)", muted))
                )
            )
        return lines

    @staticmethod
    def _dispatch_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2 - 2)
        items: list[tuple[str, str, str]] = []
        tid = str(payload.get("task_id", ""))
        branch = str(payload.get("branch") or "")
        daemon = str(payload.get("daemon_session_id") or "")
        wt = str(payload.get("worktree_path") or "")
        deps = payload.get("depends_on")
        meta_bits: list[str] = []
        if tid:
            meta_bits.append(f"id: {tid}")
        if branch:
            meta_bits.append(f"branch: {branch}")
        if daemon:
            meta_bits.append(f"worker: {daemon}")
        if meta_bits:
            items.append(("Task", "  ·  ".join(meta_bits), theme.tools.subagent))
        if isinstance(deps, list) and deps:
            items.append(("Depends", ", ".join(str(d) for d in deps), theme.warning))
        if wt:
            items.append(("Worktree", wt, theme.tools.read))
        if payload.get("error"):
            items.append(("Error", str(payload["error"]), theme.error))
        lines: list[TextLine] = []
        for idx, (label, val, fg) in enumerate(items):
            lead = _tree_lead(idx, len(items))
            lbl = f"{label}: "
            lines.append(
                TextLine(
                    (
                        Span(lead, muted),
                        Span(lbl, Style(foreground=theme.subtle)),
                        Span(truncate(val, max(8, room - display_width(lbl)), ellipsis=ELLIPSIS), Style(foreground=fg)),
                    )
                )
            )
        return lines

    @staticmethod
    def _detail_card_rows(
        payload: dict[str, Any],
        width: int,
        theme: Theme,
        muted: Style,
        *,
        expanded: bool,
    ) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2 - 2)
        rows_spec: list[tuple[str, str, str]] = []
        meta_bits: list[str] = []
        if payload.get("branch"):
            meta_bits.append(f"branch: {payload['branch']}")
        if payload.get("daemon_session_id"):
            meta_bits.append(f"worker: {payload['daemon_session_id']}")
        if meta_bits:
            rows_spec.append(("Meta", "  ·  ".join(meta_bits), theme.tools.subagent))
        if payload.get("worktree_path"):
            rows_spec.append(("Worktree", str(payload["worktree_path"]), theme.tools.read))
        deps = payload.get("depends_on")
        if isinstance(deps, list) and deps:
            rows_spec.append(("Depends", ", ".join(str(d) for d in deps), theme.warning))
        if payload.get("summary"):
            for i, line in enumerate(wrap_words(str(payload["summary"]), max(16, room - 10))[: (8 if expanded else 3)]):
                rows_spec.append(("Summary" if i == 0 else "       ", line, theme.text))
        if payload.get("error"):
            for i, line in enumerate(wrap_words(str(payload["error"]), max(16, room - 8))[: (6 if expanded else 2)]):
                rows_spec.append(("Error" if i == 0 else "     ", line, theme.error))
        if expanded and payload.get("output_excerpt"):
            excerpt = str(payload["output_excerpt"]).strip()
            if excerpt != str(payload.get("summary") or "").strip():
                for i, line in enumerate(excerpt.splitlines()[:10]):
                    rows_spec.append(("Output" if i == 0 else "      ", line, theme.subtle))
        lines: list[TextLine] = []
        for idx, (label, val, fg) in enumerate(rows_spec):
            lead = _tree_lead(idx, len(rows_spec))
            lbl = f"{label}: " if label.strip() else (" " * (len(label) + 2))
            lines.append(
                TextLine(
                    (
                        Span(lead, muted),
                        Span(lbl, Style(foreground=theme.subtle)),
                        Span(truncate(val, max(8, room - display_width(lbl)), ellipsis=ELLIPSIS), Style(foreground=fg)),
                    )
                )
            )
        return lines

    @staticmethod
    def _cancel_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2 - 2)
        status = str(payload.get("status") or "cancelled")
        if status != "cancelled":
            detail = str(payload.get("summary") or payload.get("error") or f"Already finished ({status})")
            return [
                TextLine(
                    (
                        Span(_tree_lead(0, 1), muted),
                        Span("Status: ", Style(foreground=theme.subtle)),
                        Span(
                            truncate(f"Already {status} — {detail}", max(8, room - 8), ellipsis=ELLIPSIS),
                            Style(foreground=theme.subtle),
                        ),
                    )
                )
            ]
        reason = str(payload.get("error") or "Cancelled")
        warning = str(payload.get("warning") or payload.get("worktree_error") or "").strip()
        items: list[tuple[str, str, str]] = [("Reason: ", reason, theme.warning)]
        if warning:
            items.append(("Warning: ", warning, theme.error))
        return [
            TextLine(
                (
                    Span(_tree_lead(i, len(items)), muted),
                    Span(lbl, Style(foreground=theme.subtle)),
                    Span(
                        truncate(val, max(8, room - display_width(lbl)), ellipsis=ELLIPSIS),
                        Style(foreground=fg),
                    ),
                )
            )
            for i, (lbl, val, fg) in enumerate(items)
        ]

    @staticmethod
    def _fallback_rows(text: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(16, width - CONTENT_INDENT * 2 - 2)
        raw_lines = [line for line in text.splitlines() if line.strip()][:5]
        return [
            TextLine(
                (Span(_tree_lead(i, len(raw_lines)), muted), Span(truncate(line, room), Style(foreground=theme.subtle)))
            )
            for i, line in enumerate(raw_lines)
        ]
