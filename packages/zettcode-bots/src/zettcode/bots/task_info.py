"""Read-only helpers that turn a :class:`BotTask` and its live worker daemon into presentable data."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from zettcode.sdk.bot_runner import WorkerTranscript
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.types import DaemonInfo

__all__ = [
    "LAST_REPLY_LIMIT",
    "daemon_fields",
    "find_daemon",
    "latest_assistant_reply",
    "task_brief",
]

#: Upper bound for the worker reply embedded in tool output and the detail view.
LAST_REPLY_LIMIT = 4000


def latest_assistant_reply(transcript: WorkerTranscript | None, *, limit: int = LAST_REPLY_LIMIT) -> str | None:
    """Return the worker's newest non-empty assistant message, bounded to ``limit`` characters."""
    if transcript is None:
        return None
    for message in reversed(transcript.messages):
        if message.role != "assistant":
            continue
        text = message.text.strip()
        if not text:
            continue
        if len(text) > limit:
            return text[: max(1, limit - 1)].rstrip() + "…"
        return text
    return None


def find_daemon(session_id: str | None, daemons: Iterable[DaemonInfo] | None = None) -> DaemonInfo | None:
    """Return the live :class:`DaemonInfo` for ``session_id``, or ``None`` when no daemon record matches.

    ``daemons`` lets a caller that already listed daemons reuse the list; otherwise :func:`list_daemons` runs once and
    any lookup error is treated as "no live daemon" so a detail view still renders.
    """
    if not session_id:
        return None
    if daemons is None:
        try:
            from zettcode.sdk.daemons import list_daemons

            daemons = list_daemons()
        except Exception:  # noqa: BLE001 - a missing daemon registry must not break task inspection
            return None
    for info in daemons:
        if info.session_id == session_id:
            return info
    return None


def daemon_fields(daemon: DaemonInfo | None) -> dict[str, Any]:
    """Return the live daemon fields a task detail embeds, all ``None`` when no daemon record was found."""
    if daemon is None:
        return {
            "daemon_status": None,
            "daemon_model": None,
            "daemon_effort": None,
            "daemon_pid": None,
            "context_tokens": None,
            "context_window": None,
            "input_tokens": None,
            "output_tokens": None,
            "output_rate": None,
            "requests": None,
        }
    return {
        "daemon_status": daemon.status,
        "daemon_model": daemon.model,
        "daemon_effort": daemon.effort,
        "daemon_pid": daemon.pid or None,
        "context_tokens": daemon.context_tokens,
        "context_window": daemon.context_window,
        "input_tokens": daemon.input_tokens,
        "output_tokens": daemon.output_tokens,
        "output_rate": daemon.output_rate,
        "requests": daemon.requests,
    }


def task_brief(task: BotTask) -> dict[str, Any]:
    """Return the compact JSON-ready representation of a task record."""
    return {
        "bot_id": task.bot_id,
        "task_id": task.task_id,
        "title": task.title,
        "status": task.status,
        "note": task.note,
        "branch": task.branch,
        "worktree_path": str(task.worktree_path) if task.worktree_path is not None else None,
        "daemon_session_id": task.daemon_session_id,
        "model": task.model,
        "effort": task.effort,
        "permission": task.permission,
        "harness": task.harness,
        "base_ref": task.base_ref,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }
