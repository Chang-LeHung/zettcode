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
    BOT_DELETE_TASK_TOOL,
    BOT_DISPATCH_TASK_TOOL,
    BOT_GET_TASK_TOOL,
    BOT_LIST_TASKS_TOOL,
    BOT_SET_TITLE_TOOL,
    BOT_UPDATE_TASK_TOOL,
)
from .panel import _clamp_wrapped_lines

__all__ = ["BotToolsPresenter"]

_BOT_TOOL_NAMES = frozenset(
    {
        BOT_DISPATCH_TASK_TOOL,
        BOT_LIST_TASKS_TOOL,
        BOT_GET_TASK_TOOL,
        BOT_UPDATE_TASK_TOOL,
        BOT_CANCEL_TASK_TOOL,
        BOT_DELETE_TASK_TOOL,
        BOT_SET_TITLE_TOOL,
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
    """Renders Bot orchestration tool calls as clean tables and structured cards in the transcript.

    Rows fill the width the transcript hands in, which already excludes the transcript's right margin, so only the
    tree hook's own columns come off before a table or a card takes the rest.
    """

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
                elif tool_name == BOT_UPDATE_TASK_TOOL:
                    rows.extend(self._detail_card_rows(payload, width, theme, muted, expanded=entry.expanded))
                elif tool_name == BOT_CANCEL_TASK_TOOL:
                    rows.extend(self._cancel_card_rows(payload, width, theme, muted))
                elif tool_name == BOT_DELETE_TASK_TOOL:
                    rows.extend(self._delete_card_rows(payload, width, theme, muted))
                elif tool_name == BOT_SET_TITLE_TOOL:
                    rows.extend(self._set_title_card_rows(payload, width, theme, muted))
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

        if tool_name == BOT_UPDATE_TASK_TOOL:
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
            return "Update Task", subject, extras

        if tool_name == BOT_DELETE_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            subject = f"{tid} · {title}" if tid and title else (tid or title)
            return "Delete Task", subject, extras

        if tool_name == BOT_SET_TITLE_TOOL:
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            return "Set Title", title, extras

        return entry.title, "", extras

    @staticmethod
    def _error_rows(message: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(12, width - CONTENT_INDENT * 2)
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
                TextLine((Span(_tree_lead(0, 1), muted), Span("No tasks recorded.", Style(foreground=theme.muted))))
            ]

        limit = _EXPANDED_TABLE_ROWS if expanded else _PREVIEW_TABLE_ROWS
        shown = tasks[:limit]
        omitted = max(0, len(tasks) - len(shown))

        avail = max(32, width - CONTENT_INDENT * 2)
        id_w = min(18, max(6, max(display_width(str(t.get("task_id", ""))) for t in shown)))
        status_w = 10
        branch_values = [(str(t.get("branch") or "").rsplit("/", 1)[-1] or "-") for t in shown]
        note_values = [" ".join(str(t.get("note") or "").split()) for t in shown]
        show_branch = avail >= 52
        branch_w = 0
        if show_branch:
            max_branch = max(display_width("BRANCH"), *(display_width(b) for b in branch_values))
            branch_w = min(max_branch, max(12, avail // 4))
        show_note = avail >= 100 and any(note_values)
        note_w = 0
        if show_note:
            max_note = max(display_width("NOTE"), *(display_width(n) for n in note_values))
            note_w = min(max_note, max(16, avail // 4))
        gaps = 2 * (2 + int(show_branch) + int(show_note))
        title_w = avail - id_w - status_w - branch_w - note_w - gaps
        if show_note and title_w < 24:
            note_w = 0
            show_note = False
            gaps = 2 * (2 + int(show_branch))
            title_w = avail - id_w - status_w - branch_w - gaps
        if show_branch and title_w < 12:
            branch_w = max(8, branch_w - (12 - title_w))
            title_w = avail - id_w - status_w - branch_w - gaps
        title_w = max(10, title_w)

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
        if show_note:
            header_spans.extend([sep, Span(_pad_cell("NOTE", note_w), hdr_style)])
            rule_parts.append("─" * note_w)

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
            branch = branch_values[idx]
            note = note_values[idx] or "-"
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
            if show_note:
                row_spans.extend(
                    [
                        sep,
                        Span(
                            _pad_cell(note, note_w),
                            Style(
                                foreground=theme.error
                                if (status == "failed" and note != "-")
                                else (theme.subtle if note != "-" else theme.muted)
                            ),
                        ),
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
        room = max(20, width - CONTENT_INDENT * 2)
        items: list[tuple[str, str, str]] = []
        tid = str(payload.get("task_id", ""))
        branch = str(payload.get("branch") or "")
        daemon = str(payload.get("daemon_session_id") or "")
        wt = str(payload.get("worktree_path") or "")
        meta_bits: list[str] = []
        if tid:
            meta_bits.append(f"id: {tid}")
        if branch:
            meta_bits.append(f"branch: {branch}")
        if daemon:
            meta_bits.append(f"worker: {daemon}")
        if meta_bits:
            items.append(("Task", "  ·  ".join(meta_bits), theme.tools.subagent))
        model_bits = " · ".join(part for part in (payload.get("model"), payload.get("effort")) if part)
        if model_bits:
            items.append(("Model", model_bits, theme.tools.subagent))
        if payload.get("permission"):
            items.append(("Permission", str(payload["permission"]), theme.subtle))
        if wt:
            items.append(("Worktree", wt, theme.tools.read))
        if payload.get("error"):
            items.append(("Error", str(payload["error"]), theme.error))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _card_rows(
        items: list[tuple[str, str, str]],
        room: int,
        theme: Theme,
        muted: Style,
        *,
        max_lines_per_item: int = 4,
    ) -> list[TextLine]:
        expanded_rows: list[tuple[str, str, str]] = []
        for label, val, fg in items:
            lbl = f"{label}: "
            lbl_w = display_width(lbl)
            val_budget = max(8, room - lbl_w)
            wrapped, _ = _clamp_wrapped_lines(wrap_words(val, val_budget) or [val], max_lines_per_item, val_budget)
            cont_lbl = " " * lbl_w
            for idx, piece in enumerate(wrapped):
                expanded_rows.append((lbl if idx == 0 else cont_lbl, piece, fg))
        lines: list[TextLine] = []
        for idx, (lbl, val, fg) in enumerate(expanded_rows):
            lead = _tree_lead(idx, len(expanded_rows))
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
        room = max(20, width - CONTENT_INDENT * 2)
        rows_spec: list[tuple[str, str, str, int]] = []
        meta_bits: list[str] = []
        if payload.get("branch"):
            meta_bits.append(f"branch: {payload['branch']}")
        if payload.get("base_ref"):
            meta_bits.append(f"base: {payload['base_ref']}")
        if payload.get("daemon_session_id"):
            meta_bits.append(f"worker: {payload['daemon_session_id']}")
        model_bits = " · ".join(part for part in (payload.get("model"), payload.get("effort")) if part)
        if model_bits:
            meta_bits.append(f"model: {model_bits}")
        if payload.get("permission"):
            meta_bits.append(f"perm: {payload['permission']}")
        if meta_bits:
            rows_spec.append(("Meta", "  ·  ".join(meta_bits), theme.tools.subagent, 8))
        if payload.get("worktree_path"):
            rows_spec.append(("Worktree", str(payload["worktree_path"]), theme.tools.read, 3))
        daemon_bits: list[str] = []
        if payload.get("daemon_status"):
            daemon_bits.append(str(payload["daemon_status"]))
        if payload.get("daemon_pid"):
            daemon_bits.append(f"pid {payload['daemon_pid']}")
        context_tokens = payload.get("context_tokens")
        context_window = payload.get("context_window")
        if context_tokens is not None or context_window is not None:
            tokens_text = "?" if context_tokens is None else context_tokens
            window_text = "?" if context_window is None else context_window
            daemon_bits.append(f"{tokens_text}/{window_text} ctx")
        if payload.get("requests") is not None:
            daemon_bits.append(f"{payload['requests']} calls")
        if daemon_bits:
            rows_spec.append(("Daemon", "  ·  ".join(daemon_bits), theme.accent_bright, 3))
        note = str(payload.get("note") or "").strip()
        if note:
            rows_spec.append(("Note", note, theme.text, 6 if expanded else 3))
        prompt = str(payload.get("prompt") or "").strip()
        if prompt:
            rows_spec.append(("Prompt", prompt, theme.subtle, 8 if expanded else 3))
        reply = str(payload.get("last_reply") or "").strip()
        if reply:
            rows_spec.append(("Reply", reply, theme.text, 8 if expanded else 4))
        if payload.get("error"):
            rows_spec.append(("Error", str(payload["error"]), theme.error, 6 if expanded else 3))

        expanded_rows: list[tuple[str, str, str]] = []
        for label, val, fg, max_lines in rows_spec:
            lbl = f"{label}: "
            lbl_w = display_width(lbl)
            prose_pad = 2 if label in ("Note", "Prompt", "Reply", "Error") else 0
            val_budget = max(8, room - lbl_w - prose_pad)
            wrapped, _ = _clamp_wrapped_lines(wrap_words(val, val_budget) or [val], max_lines, val_budget)
            cont_lbl = " " * lbl_w
            for idx, piece in enumerate(wrapped):
                expanded_rows.append((lbl if idx == 0 else cont_lbl, piece, fg))

        lines: list[TextLine] = []
        for idx, (lbl, val, fg) in enumerate(expanded_rows):
            lead = _tree_lead(idx, len(expanded_rows))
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
        room = max(20, width - CONTENT_INDENT * 2)
        status = str(payload.get("status") or "cancelled")
        items: list[tuple[str, str, str]] = [
            ("Status", status, theme.addition if status == "cancelled" else theme.warning)
        ]
        note = str(payload.get("note") or "").strip()
        if note:
            items.append(("Note", note, theme.text))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _delete_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        tid = str(payload.get("task_id", ""))
        title = str(payload.get("title", ""))
        subject = f"{tid} · {title}" if tid and title else (tid or title)
        items: list[tuple[str, str, str]] = [("Deleted", subject or "task", theme.addition)]
        branch = str(payload.get("branch") or "")
        if branch:
            items.append(("Branch", branch, theme.tools.subagent))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _set_title_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        title = str(payload.get("title") or "").strip()
        previous = payload.get("previous_title")
        items: list[tuple[str, str, str]] = [("Title", title or "-", theme.addition)]
        if isinstance(previous, str) and previous.strip() and previous.strip() != title:
            items.append(("Previous", previous.strip(), theme.subtle))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _fallback_rows(text: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(16, width - CONTENT_INDENT * 2)
        raw_lines = [line for line in text.splitlines() if line.strip()][:5]
        return [
            TextLine(
                (Span(_tree_lead(i, len(raw_lines)), muted), Span(truncate(line, room), Style(foreground=theme.subtle)))
            )
            for i, line in enumerate(raw_lines)
        ]
