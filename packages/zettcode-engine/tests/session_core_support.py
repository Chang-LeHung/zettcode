"""Reference Python readers and builders for the native session-core differential tests."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path

from zett_agent.extensions.events import MessageTiming
from zett_agent.messages import AnyMessage, AssistantMessage, UserMessage
from zett_agent.model import ModelUsage

from zettcode.engine.dialogue.side import is_side_line, is_watched_side_line
from zettcode.engine.extensions.usage import UsageSnapshot, session_usage
from zettcode.engine.server_tools import runs_in_blocks
from zettcode.engine.storage.ledger import MESSAGE_MARKS, _row_of
from zettcode.engine.storage.records import (
    LINES,
    STORE_FILE,
    CompactionLine,
    HeadLine,
    MessageLine,
    Session,
    SessionLine,
    now,
)

#: Transcript window slack the app uses; the differential tests pass it explicitly so the
#: reference and the native call always agree on the parameter.
WINDOW_SLACK = 64


def timing(
    duration_ns: int = 0,
    *,
    reasoning: tuple[datetime, datetime, int] | None = None,
    content: tuple[datetime, datetime, int] | None = None,
) -> MessageTiming:
    """Build a stored timing record, optionally with a reasoning or content span."""
    fields: dict[str, object] = {}
    if reasoning is not None:
        fields.update(
            reasoning_started_at=reasoning[0],
            reasoning_completed_at=reasoning[1],
            reasoning_duration_ns=reasoning[2],
        )
    if content is not None:
        fields.update(
            content_started_at=content[0],
            content_completed_at=content[1],
            content_duration_ns=content[2],
        )
    return MessageTiming(
        started_at=now(),
        completed_at=now(),
        duration_ns=duration_ns,
        **fields,  # type: ignore[arg-type]
    )


def usage(
    input_tokens: int = 0,
    output_tokens: int = 0,
    *,
    cache_read: int = 0,
    cache_write: int = 0,
    cache_reported: bool = True,
    reasoning: int = 0,
    ttft_any_ns: int | None = None,
    ttft_content_ns: int | None = None,
) -> ModelUsage:
    """Build one stored model usage block."""
    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        cache_reported=cache_reported,
        reasoning_tokens=reasoning,
        ttft_any_ns=ttft_any_ns,
        ttft_content_ns=ttft_content_ns,
    )


def header(session_id: str = "s1", **fields: object) -> SessionLine:
    """Return a session header line."""
    return SessionLine(version=1, session_id=session_id, created_at=now(), **fields)  # type: ignore[arg-type]


def message(
    node_id: str,
    parent: str | None,
    messages: Sequence[AnyMessage] | Sequence[dict[str, object]],
    *,
    session_id: str = "s1",
    request_id: str | None = None,
    timing_value: MessageTiming | None = None,
    usage_value: ModelUsage | None = None,
    metadata: dict[str, object] | None = None,
    tags: dict[str, object] | None = None,
    created_at: datetime | None = None,
) -> MessageLine:
    """Return a message line built from runtime messages or raw envelopes."""
    return MessageLine(
        id=node_id,
        parent=parent,
        session_id=session_id,
        request_id=request_id or node_id,
        message=list(messages),  # type: ignore[arg-type]
        timing=timing_value or timing(),
        usage=usage_value,
        metadata=dict(metadata or {}),
        tags=dict(tags or {}),
        created_at=created_at or now(),
    )


def compaction(
    node_id: str,
    parent: str,
    version: int,
    *,
    session_id: str = "s1",
    summary: str = "summary",
    created_at: datetime | None = None,
) -> CompactionLine:
    """Return a checkpoint line."""
    from zett_agent.extensions.compaction import CompactedMessage

    return CompactionLine(
        id=node_id,
        parent=parent,
        version=version,
        message=(CompactedMessage(content=summary),),
        created_at=created_at or now(),
    )


def head(head_id: str | None, *, created_at: datetime | None = None) -> HeadLine:
    """Return a head selection line."""
    return HeadLine(head_id=head_id, created_at=created_at or now())


def line_json(line: object) -> str:
    """Serialize one record the same way the store's writer does."""
    if hasattr(line, "model_dump"):
        payload = line.model_dump(mode="json")  # type: ignore[attr-defined]
    else:
        payload = line
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)


def write_session(path: Path, lines: Iterable[object], *, trailing_newline: bool = True) -> Path:
    """Write records as a conversation file and return its path.

    A ``bytes`` or ``str`` line is written verbatim (apart from a trailing ``\n``), which lets a
    test splice malformed JSON into an otherwise valid file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[bytes] = []
    for line in lines:
        if isinstance(line, bytes):
            chunks.append(line.rstrip(b"\n"))
        elif isinstance(line, str):
            chunks.append(line.encode("utf-8"))
        else:
            chunks.append(line_json(line).encode("utf-8"))
    data = b"\n".join(chunks)
    if trailing_newline and data:
        data += b"\n"
    path.write_bytes(data)
    return path


def write_session_bytes(path: Path, raw: bytes) -> Path:
    """Write raw conversation bytes and return the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def session_file(tmp_path: Path, session_id: str = "s1") -> Path:
    """Return the conventional conversation path under ``tmp_path``."""
    return tmp_path / session_id / STORE_FILE


def parse_session(path: Path) -> Session:
    """Parse a conversation file with the production Python reader."""
    from zettcode.engine.storage.store import SessionPersistenceMixin

    session, _reading = SessionPersistenceMixin._parse_records(path, None, path.read_bytes())
    return session


def entries_added_by(message: AnyMessage) -> int:
    """Mirror ``zettcode.app.agent.conversation.replay.entries_added_by`` without importing the app."""
    match message:
        case UserMessage():
            return 1
        case AssistantMessage():
            stopped = message.stop is not None and not message.stop.ok
            return (
                bool(message.reasoning)
                + bool(message.content)
                + len(message.tool_calls)
                + len(runs_in_blocks(message.replay_blocks))
                + stopped
            )
        case _:
            return 0


def window_start(lines: Sequence[MessageLine], entries: int, slack: int = WINDOW_SLACK) -> int:
    """Mirror the app's window selection with an explicit slack value."""
    wanted = entries + slack
    seen = 0
    for index in range(len(lines) - 1, -1, -1):
        if is_side_line(lines[index]) and not is_watched_side_line(lines[index]):
            continue
        seen += entries_added_by(lines[index].message[0])
        if seen >= wanted:
            return index
    return 0


def raw_lines_by_id(path: Path) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Return raw line bytes keyed by message id and by compaction id."""
    messages: dict[str, bytes] = {}
    compactions: dict[str, bytes] = {}
    for raw in path.read_bytes().split(b"\n"):
        if not raw.strip():
            continue
        line = LINES.validate_json(raw)
        if isinstance(line, MessageLine):
            messages[line.id] = raw
        elif isinstance(line, CompactionLine):
            compactions[line.id] = raw
    return messages, compactions


def reference_window(path: Path, max_entries: int, window_slack: int) -> tuple[bytes, dict[str, object], int]:
    """Return the Python window bytes, usage dict and window start index."""
    session = parse_session(path)
    branch = session.branch()
    start = window_start(branch, max_entries, window_slack)
    raw_messages, _ = raw_lines_by_id(path)
    window = b"\n".join(raw_messages[line.id] for line in branch[start:]) if branch[start:] else b""
    snapshot = session_usage(branch)
    return window, usage_dict(snapshot), start


def usage_dict(snapshot: UsageSnapshot) -> dict[str, object]:
    """Return a UsageSnapshot as the nine-field dictionary the native core returns."""
    return {
        "input_tokens": snapshot.input_tokens,
        "output_tokens": snapshot.output_tokens,
        "cache_read_tokens": snapshot.cache_read_tokens,
        "cache_write_tokens": snapshot.cache_write_tokens,
        "cache_reported": snapshot.cache_reported,
        "reasoning_tokens": snapshot.reasoning_tokens,
        "seconds": snapshot.seconds,
        "requests": snapshot.requests,
        "context_tokens": snapshot.context_tokens,
    }


def reference_context(path: Path) -> tuple[bytes, int]:
    """Return the Python context bytes and context token count."""
    session = parse_session(path)
    branch = session.branch()
    checkpoint, tail = session.active()
    raw_messages, raw_compactions = raw_lines_by_id(path)
    parts: list[bytes] = []
    if checkpoint is not None:
        parts.append(raw_compactions[checkpoint.id])
    parts.extend(raw_messages[line.id] for line in tail)
    usage_snapshot = session_usage(branch)
    return b"\n".join(parts), usage_snapshot.context_tokens


def reference_scan(path: Path, start_offset: int) -> tuple[list[list[object]], int, int] | None:
    """Return what ``_scan``'s full-rescan Python loop would produce from ``start_offset``."""
    data = path.read_bytes()
    if start_offset > len(data):
        return None
    rows: list[list[object]] = []
    entries = 0
    offset = start_offset
    position = start_offset
    while position < len(data):
        newline = data.find(b"\n", position)
        if newline < 0:
            break
        raw = data[position : newline + 1]
        if any(mark in raw for mark in MESSAGE_MARKS):
            entries += 1
        row = _row_of(raw.decode("utf-8", errors="replace"))
        if row is not None:
            rows.append(list(row))
        offset = newline + 1
        position = newline + 1
    return rows, entries, offset


def header_offset(path: Path) -> int:
    """Return the byte offset just past the first line, as ledger ``_scan`` computes it."""
    first = path.read_bytes().split(b"\n", 1)[0]
    return len(first) + 1 if path.read_bytes().startswith(first + b"\n") else 0


def utc(*args: int) -> datetime:
    """Return a UTC datetime for compact test timestamps."""
    return datetime(*args, tzinfo=timezone.utc)
