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
from .panel import _clamp_wrapped_lines, _format_elapsed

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
_BODY_INSET = " " * (CONTENT_INDENT + 2)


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


def _status_accent(status: str, theme: Theme) -> str:
    norm = status.lower()
    if norm == "running":
        return theme.accent_bright
    if norm == "completed":
        return theme.addition
    if norm == "failed":
        return theme.error
    return theme.muted


def _pad_cell(text: str, width: int) -> str:
    single = " ".join(text.replace("\r\n", "\n").replace("\r", "\n").splitlines())
    clipped = truncate(single, width, ellipsis=ELLIPSIS)
    rem = max(0, width - display_width(clipped))
    return clipped + (" " * rem)


def _wrap_multiline(text: str, width: int) -> list[str]:
    """Split on CR/LF breaks before wrapping each line so no newline ever reaches ``Span.text``."""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    wrapped: list[str] = []
    for raw in raw_lines:
        if not raw:
            wrapped.append("")
        else:
            wrapped.extend(wrap_words(raw, width))
    return wrapped or [""]


def _status_pill_spans(status: str, theme: Theme) -> list[Span]:
    badge_txt, badge_fg = _status_badge(status, theme)
    return [
        Span("  ", Style()),
        Span(
            f" {badge_txt} ",
            Style(foreground=badge_fg, background=blend(theme.surface_alt, badge_fg, 0.22), bold=True),
        ),
    ]


class BotToolsPresenter(Presenter[ToolEntry]):
    """Renders Bot orchestration tool calls as clean tables and structured cards in the transcript.

    Rows fill the width the transcript hands in, which already excludes the transcript's right margin, so only the
    body inset's own columns come off before a table or a card takes the rest.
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

        verb, subject_spans, extra_spans = self._heading_parts(entry, payload, theme, is_failed=is_failed)
        heading: list[Span] = [
            Span(f"{symbol} ", Style(foreground=marker_fg)),
            Span(verb, Style(foreground=hue, bold=not is_failed and entry.status is not EntryStatus.SKIPPED)),
        ]
        heading.extend(subject_spans)
        heading.extend(extra_spans)
        if timing:
            heading.append(Span(timing, muted))
        if disclosure:
            heading.append(Span(disclosure, muted))

        rows: list[TextLine] = [TextLine(), TextLine(tuple(heading))]
        if running:
            rows.append(
                TextLine((Span(_BODY_INSET, muted), Span(f"Running{ELLIPSIS}", Style(foreground=theme.subtle))))
            )
        elif compact and not entry.expanded:
            if is_failed:
                err_text = str(tool_error or entry.text).splitlines()[0] if (tool_error or entry.text) else "Failed"
                rows.append(
                    TextLine(
                        (
                            Span(_BODY_INSET, muted),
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
                elif tool_name in (BOT_GET_TASK_TOOL, BOT_UPDATE_TASK_TOOL):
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
    def _subject_spans(tid: str, title: str, theme: Theme, *, is_failed: bool) -> list[Span]:
        tid = " ".join(tid.replace("\r\n", "\n").replace("\r", "\n").splitlines())
        title = " ".join(title.replace("\r\n", "\n").replace("\r", "\n").splitlines())
        if is_failed:
            subject = f"{tid} · {title}" if tid and title else (tid or title)
            return [Span(f" {subject}", Style(foreground=theme.error))] if subject else []
        spans: list[Span] = []
        if tid and title:
            spans.append(Span(f" {tid}", Style(foreground=theme.subtle)))
            spans.append(Span(" · ", Style(foreground=theme.muted)))
            spans.append(Span(title, Style(foreground=theme.text, bold=True)))
        elif tid or title:
            spans.append(Span(f" {tid or title}", Style(foreground=theme.text, bold=bool(title))))
        return spans

    @staticmethod
    def _heading_parts(
        entry: ToolEntry,
        payload: dict[str, Any] | None,
        theme: Theme,
        *,
        is_failed: bool,
    ) -> tuple[str, list[Span], list[Span]]:
        tool_name = entry.presentation_tool
        extras: list[Span] = []
        if tool_name == BOT_LIST_TASKS_TOOL:
            bot_id = str(payload.get("bot_id", "")) if isinstance(payload, dict) else ""
            subj = [Span(f" {bot_id}", Style(foreground=theme.text, bold=True))] if bot_id else []
            if isinstance(payload, dict) and not is_failed:
                raw_tasks = payload.get("tasks")
                if isinstance(raw_tasks, list):
                    counts = {"running": 0, "completed": 0, "failed": 0, "cancelled": 0}
                    for item in raw_tasks:
                        if isinstance(item, dict):
                            st = str(item.get("status", "")).lower()
                            if st in counts:
                                counts[st] += 1
                    pill_meta = (
                        ("running", "running", theme.accent_bright),
                        ("completed", "done", theme.addition),
                        ("failed", "failed", theme.error),
                        ("cancelled", "cancel", theme.muted),
                    )
                    first_pill = True
                    for st_key, lbl, fg in pill_meta:
                        cnt = counts[st_key]
                        if not cnt:
                            continue
                        extras.append(Span("  " if first_pill else " ", Style()))
                        first_pill = False
                        extras.append(
                            Span(
                                f" {cnt} {lbl} ",
                                Style(
                                    foreground=fg,
                                    background=blend(theme.surface_alt, fg, 0.20),
                                    bold=st_key in ("running", "failed"),
                                ),
                            )
                        )
            return "Bot Tasks", subj, extras

        if tool_name == BOT_DISPATCH_TASK_TOOL:
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "")) if isinstance(payload, dict) else ""
            if status and not is_failed:
                extras.extend(_status_pill_spans(status, theme))
            return "Dispatch Task", BotToolsPresenter._subject_spans("", title, theme, is_failed=is_failed), extras

        if tool_name == BOT_GET_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "")) if isinstance(payload, dict) else ""
            if status and not is_failed:
                extras.extend(_status_pill_spans(status, theme))
            return "Task Detail", BotToolsPresenter._subject_spans(tid, title, theme, is_failed=is_failed), extras

        if tool_name == BOT_CANCEL_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "cancelled")) if isinstance(payload, dict) else "cancelled"
            if not is_failed and payload is not None:
                extras.extend(_status_pill_spans(status, theme))
            return "Cancel Task", BotToolsPresenter._subject_spans(tid, title, theme, is_failed=is_failed), extras

        if tool_name == BOT_UPDATE_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            status = str(payload.get("status", "")) if isinstance(payload, dict) else ""
            if status and not is_failed:
                extras.extend(_status_pill_spans(status, theme))
            return "Update Task", BotToolsPresenter._subject_spans(tid, title, theme, is_failed=is_failed), extras

        if tool_name == BOT_DELETE_TASK_TOOL:
            tid = str(payload.get("task_id", "")) if isinstance(payload, dict) else ""
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            return "Delete Task", BotToolsPresenter._subject_spans(tid, title, theme, is_failed=is_failed), extras

        if tool_name == BOT_SET_TITLE_TOOL:
            title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
            return "Set Title", BotToolsPresenter._subject_spans("", title, theme, is_failed=is_failed), extras

        return entry.title, [], extras

    @staticmethod
    def _error_rows(message: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(12, width - CONTENT_INDENT * 2)
        wrapped = _wrap_multiline(message, room)
        err_style = Style(foreground=theme.error)
        return [TextLine((Span(_BODY_INSET, muted), Span(line, err_style))) for line in wrapped]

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
            return [TextLine((Span(_BODY_INSET, muted), Span("No tasks recorded.", Style(foreground=theme.muted))))]

        limit = _EXPANDED_TABLE_ROWS if expanded else _PREVIEW_TABLE_ROWS
        shown = tasks[:limit]
        omitted = max(0, len(tasks) - len(shown))

        avail = max(32, width - CONTENT_INDENT * 2)
        id_w = min(18, max(6, max(display_width(str(t.get("task_id", ""))) for t in shown)))
        status_w = 12
        branch_values = [(str(t.get("branch") or "").rsplit("/", 1)[-1] or "—") for t in shown]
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

        hdr_style = Style(foreground=theme.muted, bold=True)
        rule_style = Style(foreground=theme.border)
        sep = Span("  ", Style())

        header_spans: list[Span] = [
            Span(_BODY_INSET, muted),
            Span(_pad_cell("ID", id_w), hdr_style),
            sep,
            Span(_pad_cell(" STATUS", status_w), hdr_style),
            sep,
            Span(_pad_cell("TITLE", title_w), hdr_style),
        ]
        if show_branch:
            header_spans.extend([sep, Span(_pad_cell("BRANCH", branch_w), hdr_style)])
        if show_note:
            header_spans.extend([sep, Span(_pad_cell("NOTE", note_w), hdr_style)])

        table_w = id_w + status_w + title_w + branch_w + note_w + gaps
        lines: list[TextLine] = [
            TextLine(tuple(header_spans)),
            TextLine((Span(_BODY_INSET, muted), Span("─" * table_w, rule_style))),
        ]

        for idx, task in enumerate(shown):
            tid = str(task.get("task_id", ""))
            status = str(task.get("status", ""))
            title = str(task.get("title", ""))
            branch = branch_values[idx]
            note = note_values[idx] or "—"
            badge_txt, badge_fg = _status_badge(status, theme)
            badge_bg = blend(theme.surface_alt, badge_fg, 0.18)
            pill_text = truncate(f" {badge_txt} ", status_w, ellipsis=ELLIPSIS)
            pill_pad = " " * max(0, status_w - display_width(pill_text))
            title_fg = (
                theme.error
                if status == "failed"
                else (theme.text if status in ("running", "completed") else theme.muted)
            )
            row_spans: list[Span] = [
                Span(_BODY_INSET, muted),
                Span(_pad_cell(tid, id_w), Style(foreground=theme.subtle)),
                sep,
                Span(
                    pill_text,
                    Style(foreground=badge_fg, background=badge_bg, bold=status in ("running", "failed")),
                ),
            ]
            if pill_pad:
                row_spans.append(Span(pill_pad, Style()))
            row_spans.extend(
                [
                    sep,
                    Span(_pad_cell(title, title_w), Style(foreground=title_fg, bold=status == "running")),
                ]
            )
            if show_branch:
                row_spans.extend(
                    [
                        sep,
                        Span(
                            _pad_cell(branch, branch_w),
                            Style(foreground=theme.tools.subagent if branch != "—" else theme.muted),
                        ),
                    ]
                )
            if show_note:
                note_fg = (
                    theme.error
                    if (status == "failed" and note != "—")
                    else (theme.subtle if note != "—" else theme.muted)
                )
                row_spans.extend([sep, Span(_pad_cell(note, note_w), Style(foreground=note_fg))])
            lines.append(TextLine(tuple(row_spans)))

        if omitted:
            lines.append(TextLine((Span(_BODY_INSET, muted), Span(f"{ELLIPSIS} {omitted} more task(s)", muted))))
        return lines

    @staticmethod
    def _dispatch_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        items: list[tuple[str, str, str, str | None]] = []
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
            items.append(("Task", "  ·  ".join(meta_bits), theme.tools.subagent, None))
        model_bits = " · ".join(part for part in (payload.get("model"), payload.get("effort")) if part)
        if model_bits:
            items.append(("Model", model_bits, theme.tools.subagent, None))
        if payload.get("permission"):
            items.append(("Permission", str(payload["permission"]), theme.subtle, None))
        if wt:
            items.append(("Worktree", wt, theme.tools.read, None))
        if payload.get("error"):
            items.append(("Error", str(payload["error"]), theme.error, theme.error))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _card_rows(
        items: list[tuple[str, str, str, str | None]],
        room: int,
        theme: Theme,
        muted: Style,
        *,
        max_lines_per_item: int = 4,
    ) -> list[TextLine]:
        lines: list[TextLine] = []
        for label, val, fg, lbl_fg in items:
            lbl = f"{label}: "
            lbl_w = display_width(lbl)
            val_budget = max(8, room - lbl_w)
            wrapped, _ = _clamp_wrapped_lines(_wrap_multiline(val, val_budget), max_lines_per_item, val_budget)
            cont_lbl = " " * lbl_w
            label_style = Style(foreground=lbl_fg or theme.muted, bold=lbl_fg is not None)
            for idx, piece in enumerate(wrapped):
                lines.append(
                    TextLine(
                        (
                            Span(_BODY_INSET, muted),
                            Span(lbl if idx == 0 else cont_lbl, label_style if idx == 0 else muted),
                            Span(
                                truncate(piece, max(8, room - lbl_w), ellipsis=ELLIPSIS),
                                Style(foreground=fg),
                            ),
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
        status = str(payload.get("status") or "").lower()
        status_fg = _status_accent(status, theme)

        meta_specs: list[tuple[str, str, str, str | None, int]] = []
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
        created_at = payload.get("created_at")
        updated_at = payload.get("updated_at")
        if (
            isinstance(created_at, (int, float))
            and isinstance(updated_at, (int, float))
            and created_at > 0
            and updated_at - created_at >= 1.0
        ):
            meta_bits.append(f"elapsed: {_format_elapsed(updated_at - created_at)}")
        if meta_bits:
            meta_specs.append(("Meta", "  ·  ".join(meta_bits), theme.tools.subagent, None, 8))
        if payload.get("worktree_path"):
            meta_specs.append(("Worktree", str(payload["worktree_path"]), theme.tools.read, None, 3))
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
            meta_specs.append(("Daemon", "  ·  ".join(daemon_bits), theme.accent_bright, None, 3))

        outcome_specs: list[tuple[str, str, str, str | None, int]] = []
        note = str(payload.get("note") or "").strip()
        if note:
            note_lbl_fg = status_fg if status in ("completed", "failed") else theme.warning
            note_val_fg = theme.error if status == "failed" else theme.text
            outcome_specs.append(("Note", note, note_val_fg, note_lbl_fg, 6 if expanded else 3))
        reply = str(payload.get("last_reply") or "").strip()
        if reply:
            reply_lbl_fg = theme.addition if status == "completed" else theme.accent_bright
            outcome_specs.append(("Reply", reply, theme.text, reply_lbl_fg, 8 if expanded else 4))
        prompt = str(payload.get("prompt") or "").strip()
        if prompt:
            outcome_specs.append(("Prompt", prompt, theme.subtle, None, 8 if expanded else 3))
        if payload.get("error"):
            outcome_specs.append(("Error", str(payload["error"]), theme.error, theme.error, 6 if expanded else 3))

        def _render_specs(specs: list[tuple[str, str, str, str | None, int]]) -> list[TextLine]:
            out: list[TextLine] = []
            for label, val, fg, lbl_fg, max_lines in specs:
                lbl = f"{label}: "
                lbl_w = display_width(lbl)
                prose_pad = 2 if label in ("Note", "Prompt", "Reply", "Error") else 0
                val_budget = max(8, room - lbl_w - prose_pad)
                wrapped, _ = _clamp_wrapped_lines(_wrap_multiline(val, val_budget), max_lines, val_budget)
                cont_lbl = " " * lbl_w
                lbl_style = Style(foreground=lbl_fg or theme.muted, bold=lbl_fg is not None)
                val_style = Style(foreground=fg, bold=label == "Note" and status in ("completed", "failed"))
                for idx, piece in enumerate(wrapped):
                    out.append(
                        TextLine(
                            (
                                Span(_BODY_INSET, muted),
                                Span(lbl if idx == 0 else cont_lbl, lbl_style if idx == 0 else muted),
                                Span(truncate(piece, max(8, room - lbl_w), ellipsis=ELLIPSIS), val_style),
                            )
                        )
                    )
            return out

        lines: list[TextLine] = []
        if meta_specs:
            lines.extend(_render_specs(meta_specs))
        if meta_specs and outcome_specs:
            lines.append(TextLine((Span(_BODY_INSET, muted), Span("─" * room, Style(foreground=theme.border)))))
        if outcome_specs:
            lines.extend(_render_specs(outcome_specs))
        return lines

    @staticmethod
    def _cancel_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        status = str(payload.get("status") or "cancelled")
        status_fg = theme.addition if status == "cancelled" else theme.warning
        items: list[tuple[str, str, str, str | None]] = [("Status", status, status_fg, status_fg)]
        note = str(payload.get("note") or "").strip()
        if note:
            items.append(("Note", note, theme.text, theme.subtle))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _delete_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        tid = str(payload.get("task_id", ""))
        title = str(payload.get("title", ""))
        subject = f"{tid} · {title}" if tid and title else (tid or title)
        items: list[tuple[str, str, str, str | None]] = [("Deleted", subject or "task", theme.addition, theme.addition)]
        branch = str(payload.get("branch") or "")
        if branch:
            items.append(("Branch", branch, theme.tools.subagent, None))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _set_title_card_rows(payload: dict[str, Any], width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(20, width - CONTENT_INDENT * 2)
        title = str(payload.get("title") or "").strip()
        previous = payload.get("previous_title")
        items: list[tuple[str, str, str, str | None]] = [("Title", title or "-", theme.addition, theme.addition)]
        if isinstance(previous, str) and previous.strip() and previous.strip() != title:
            items.append(("Previous", previous.strip(), theme.subtle, None))
        return BotToolsPresenter._card_rows(items, room, theme, muted)

    @staticmethod
    def _fallback_rows(text: str, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        room = max(16, width - CONTENT_INDENT * 2)
        raw_lines = [line for line in text.splitlines() if line.strip()][:5]
        return [
            TextLine((Span(_BODY_INSET, muted), Span(truncate(line, room), Style(foreground=theme.subtle))))
            for line in raw_lines
        ]
