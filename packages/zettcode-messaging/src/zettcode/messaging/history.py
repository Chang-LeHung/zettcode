"""Bounded model-facing rendering of broker history, shared by native and external daemons."""

from __future__ import annotations

import time
from typing import Any

#: Maximum characters of one stored message shown to the model, before a truncation notice.
HISTORY_TEXT = 600


def format_history(messages: list[dict[str, Any]], me: str) -> str:
    """Render a broker page in its existing order, identifying the reader and bounding each message."""
    if not messages:
        return "No messages yet."
    lines = [f"{len(messages)} message{'s' if len(messages) != 1 else ''}, oldest first:"]
    for item in messages:
        sender = item.get("from", {})
        to = item.get("to", {})
        who = "you" if sender.get("session_id") == me else f"@{sender.get('handle', '?')}"
        if to.get("kind") == "group":
            where = f"#{to.get('name', '?')}"
        else:
            where = "you" if to.get("session_id") == me else f"@{to.get('handle', '?')}"
        text = str(item.get("text", ""))
        if len(text) > HISTORY_TEXT:
            text = f"{text[:HISTORY_TEXT]}... [{len(text)} characters]"
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(item.get("ts", 0))))
        lines.append(f"[{when}] {who} -> {where}: {text}")
    return "\n".join(lines)
