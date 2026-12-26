"""Optional Rust fast paths for reading stored sessions and scanning usage ledgers.

The extension is optional: when it is not built, :data:`RUST_SESSION_CORE_AVAILABLE` is
``False`` and every function here returns ``None``, so the caller keeps using the Python
implementation. A value that does not have the exact shape promised by the extension is
treated the same as a missing extension — the caller falls back, never trusting half an
answer.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, TypeGuard

#: Files below this size keep the Python path: parsing tiny files costs less than the trip across
#: the extension boundary, while everyday multi-turn conversations (>= 64 KiB) use the Rust parser.
MIN_RUST_BYTES = 64 * 1024

_USAGE_INT_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "requests",
    "context_tokens",
)
_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_reported",
    "reasoning_tokens",
    "seconds",
    "requests",
    "context_tokens",
)
_ROW_FIELDS = 13
_ROW_STR_FIELDS = frozenset({0, 1, 3})
_ROW_COUNT_FIELDS = frozenset({4, 5, 6, 7, 9, 10, 11, 12})


def _load_extension() -> Any | None:
    """Import the compiled extension, or return ``None`` when this checkout has not built it.

    The crate's source directory sits beside the compiled module and has no ``__init__.py``, so a
    source checkout without a build can import it as a namespace package; checking the entry
    points keeps that from looking like a usable extension.
    """
    try:
        module = importlib.import_module("zettcode.engine.storage._session_core")
    except (ImportError, AttributeError, OSError):
        return None
    required = ("load_session_window", "load_session_context", "scan_ledger")
    if not all(callable(getattr(module, name, None)) for name in required):
        return None
    return module


_EXTENSION = _load_extension()

#: Whether the native extension imported cleanly and its fast paths can be tried.
RUST_SESSION_CORE_AVAILABLE: bool = _EXTENSION is not None


def _extension() -> Any | None:
    """Return the extension module while the fast path is enabled."""
    if not RUST_SESSION_CORE_AVAILABLE:
        return None
    return _EXTENSION


def _path_text(path: str | os.PathLike[str]) -> str:
    """Return the filesystem path as the text the extension takes."""
    return os.fsdecode(os.fspath(path))


def _is_int(value: object) -> TypeGuard[int]:
    """Return whether ``value`` is an integer and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _usage_dict(usage: object) -> dict[str, object] | None:
    """Validate one usage dictionary and return a plain copy with its nine fields."""
    if not isinstance(usage, dict):
        return None
    for field in _USAGE_INT_FIELDS:
        value = usage.get(field)
        if not _is_int(value) or value < 0:
            return None
    if not isinstance(usage.get("cache_reported"), bool):
        return None
    seconds = usage.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return None
    return {field: usage[field] for field in _USAGE_FIELDS}


def _ledger_rows(rows: object) -> list[list[object]] | None:
    """Validate the row list returned by the ledger scanner."""
    if not isinstance(rows, list):
        return None
    checked: list[list[object]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != _ROW_FIELDS:
            return None
        for index, value in enumerate(row):
            if index in _ROW_STR_FIELDS:
                if not isinstance(value, str):
                    return None
            elif index in _ROW_COUNT_FIELDS:
                if not _is_int(value) or value < 0:
                    return None
            elif index == 2:
                if not _is_int(value):
                    return None
            elif index == 8:
                if not isinstance(value, bool):
                    return None
        checked.append(row)
    return checked


def load_session_window(
    path: str | os.PathLike[str], *, max_entries: int, window_slack: int
) -> tuple[bytes, dict[str, object]] | None:
    """Return ``(window_bytes, usage)`` for a large stored session, or ``None`` to fall back.

    Args:
        path: Conversation file (``data.jsonl``) to read.
        max_entries: Transcript entries the window has to hold.
        window_slack: Extra entries of margin past ``max_entries``.

    Returns:
        The raw lines of the active branch from the window start to the end joined with
        ``b"\\n"``, and the nine-field usage dictionary; ``None`` when the extension is absent,
        the file is smaller than :data:`MIN_RUST_BYTES`, the file cannot be read, or the native
        result has an unexpected shape.
    """
    extension = _extension()
    if extension is None:
        return None
    try:
        text = _path_text(path)
        stat = os.stat(text)
        if stat.st_size < MIN_RUST_BYTES:
            return None
        raw = extension.load_session_window(text, int(max_entries), int(window_slack))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    window = raw.get("window")
    if not isinstance(window, bytes):
        return None
    usage = _usage_dict(raw.get("usage"))
    if usage is None:
        return None
    return window, usage


def load_session_context(path: str | os.PathLike[str]) -> tuple[bytes, int] | None:
    """Return ``(context_bytes, context_tokens)`` for a stored session, or ``None`` to fall back.

    The bytes are the newest applicable checkpoint's raw line followed by the active branch's
    messages after it, joined with ``b"\\n"``; ``context_tokens`` is the last non-zero input
    count on that branch. ``None`` when the extension is absent, the file cannot be read, or
    the native result has an unexpected shape.
    """
    extension = _extension()
    if extension is None:
        return None
    try:
        raw = extension.load_session_context(_path_text(path))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    context = raw.get("context")
    tokens = raw.get("context_tokens")
    if not isinstance(context, bytes) or not _is_int(tokens) or tokens < 0:
        return None
    return context, tokens


def scan_ledger(path: str | os.PathLike[str], start_offset: int) -> tuple[list[list[object]], int, int] | None:
    """Return ``(rows, entries, offset)`` for a stored ledger file, or ``None`` to fall back.

    Args:
        path: Conversation file (``data.jsonl``) to scan.
        start_offset: Byte offset to resume from (normally just past the header line).

    Returns:
        The 13-field reply rows, the message-record entry count, and the byte offset of the last
        complete line consumed; ``None`` when the extension is absent, the file cannot be read,
        the offset is out of range, or the native result has an unexpected shape.
    """
    extension = _extension()
    if extension is None:
        return None
    offset = int(start_offset)
    if offset < 0:
        return None
    try:
        raw = extension.scan_ledger(_path_text(path), offset)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    rows = _ledger_rows(raw.get("rows"))
    entries = raw.get("entries")
    new_offset = raw.get("offset")
    if rows is None or not _is_int(entries) or entries < 0 or not _is_int(new_offset) or new_offset < 0:
        return None
    return rows, entries, new_offset


__all__ = [
    "MIN_RUST_BYTES",
    "RUST_SESSION_CORE_AVAILABLE",
    "load_session_context",
    "load_session_window",
    "scan_ledger",
]
