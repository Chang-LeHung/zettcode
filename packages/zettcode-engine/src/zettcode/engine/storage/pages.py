"""Backward, demand-driven reads of raw message records; no branch walk or replay."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from .records import MessageLine

CHUNK_BYTES = 16 * 1024


@dataclass(frozen=True, slots=True)
class NodeCursor:
    """Exclusive byte boundary in one append-only session file."""

    session_id: str
    offset: int


@dataclass(frozen=True, slots=True)
class RawNodePage:
    """Raw messages in chronological file order and the boundary for earlier ones."""

    nodes: tuple[MessageLine, ...]
    cursor: NodeCursor | None


def _backwards(handle: BinaryIO, end: int) -> Iterator[tuple[int, bytes]]:
    """Yield lines with their start offsets, reading at most one chunk ahead."""
    position = end
    fragments: list[bytes] = []
    while position:
        start = max(0, position - CHUNK_BYTES)
        handle.seek(start)
        data = handle.read(position - start)
        stop = len(data)
        while (newline := data.rfind(b"\n", 0, stop)) >= 0:
            fragments.append(data[newline + 1 : stop])
            yield start + newline + 1, b"".join(reversed(fragments))
            fragments.clear()
            stop = newline
        if stop:
            fragments.append(data[:stop])
        position = start
    if fragments:
        yield 0, b"".join(reversed(fragments))


def read_node_page(path: Path, session_id: str, *, cursor: NodeCursor | None = None, limit: int = 50) -> RawNodePage:
    """Read only as far backwards as the requested messages require.

    Blank/header/head/compaction records are skipped without runtime decoding.
    An invalid final nonblank record is tolerated like the store's full reader.
    A single JSON record must fit in memory; large payloads are not runtime-decoded.
    Cursors exclude newer appends and are never mutated by a read.
    """
    from .records import MessageLine

    if isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if cursor is not None and (cursor.session_id != session_id or cursor.offset < 0):
        raise ValueError("Cursor belongs to another session or has an invalid offset")
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        if cursor is not None:
            raise ValueError("Session file disappeared; reopen the picker") from None
        return RawNodePage((), None)
    with handle:
        size = os.fstat(handle.fileno()).st_size
        end = size if cursor is None else cursor.offset
        if end > size:
            raise ValueError("Session file was shortened; reopen the picker")
        nodes = []
        final = cursor is None
        for offset, raw in _backwards(handle, end):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
                if not isinstance(record, dict):
                    raise ValueError("Expected a JSON object")
                kind = record.get("kind")
                if kind not in {"message", "session", "head", "compaction"}:
                    raise ValueError("Unknown session record kind")
                if kind == "message":
                    nodes.append(MessageLine.model_validate_json(raw))
            except ValueError as error:
                if final:
                    final = False
                    continue
                raise ValueError(f"Invalid session record at byte {offset}: {error}") from error
            final = False
            if len(nodes) == limit:
                return RawNodePage(tuple(reversed(nodes)), NodeCursor(session_id, offset) if offset else None)
        return RawNodePage(tuple(reversed(nodes)), None)
