"""What a workspace's sessions have spent: tokens by model, by session, and by day.

Every model reply is stored with the usage its provider reported, so the totals ``/usage``
shows are read back from the conversation files rather than kept in a second place that could
disagree with them. A reader never builds a :class:`~zettcode.engine.storage.records.Session`
for this: it looks at one line at a time, parses only the lines that carry usage, and takes from
them the counters and the model's name.

**What is counted.** The sessions the reader works in. A subagent's session names an agent
(``agent_name`` in its header) and is left out: its tokens are real, but they are not part of
any conversation the reader had.

**A fork is not counted twice.** ``/fork`` copies the conversation into a new session together
with the usage of each reply, so adding every session up would charge the same answer to both.
A reply is identified by the request it answered, when it was written, the model that wrote it
and what it reported; the first session to hold it, in the order the sessions began, keeps it,
and a copy of it elsewhere is not counted. A fork therefore shows only what it spent after the
fork.

**Days** are the reader's own: a reply written at 23:30 UTC belongs to the day it was in the
reader's time zone, which is the day a calendar on their screen should put it on. The index
below keeps the moment, not the day, so changing time zone changes nothing it stored.

**The index.** Reading is a pass over every byte of every conversation, which is a fraction of a
second for tens of megabytes and many seconds for gigabytes, so what a pass finds is kept in
``usage.json`` beside the session folders, with each session's replies in its own file under a
hidden ``.usage`` folder. A conversation file is append-only, so the index records, for each one,
how far it was read and a fingerprint of the bytes at its start and just before that point; the
next read checks the fingerprints and reads only what came after. A file that no longer matches
(replaced, or edited in the part already read) is read again from the beginning. When one
conversation grows, only its cache file and the small ``usage.json`` that names it are rewritten;
a damaged entry or cache file is dropped and only that conversation is read again, while a
damaged, foreign, or unsupported index is ignored whole. An older single-file ``usage.json``,
with the replies inline, is still read so upgrading does not rescan the conversations, and is
rewritten in the split shape on the first change. The index is never the truth, only a way to
avoid re-reading it: deleting it costs one slow read, and it is written best-effort, so a
read-only store or two processes writing at once cost nothing but a re-read. A rewrite that
keeps both fingerprinted ends is not noticed; nothing in this program makes one.

**The fold cache.** ``.usage/.fold`` keeps each session's folded totals, the reply-key fingerprints of what
was charged, the metadata stamps and the size and modification time of each session's cache file. A new
process answers from it without opening unchanged session cache files, and folds only replies appended since;
it is trusted only while the metadata, offsets, reply counts and cache-file stamps still agree, and a mismatch,
a reply key seen before, a gone or rewritten session, or a new time zone falls back to folding the sessions
from their cache files. Writing the fold cache is best-effort like the rest of the index.

**Entries.** The same pass counts a session's message records (the system prompt, each user message,
each reply and each tool result is one), which is what the sessions panel shows as its size. A line is
recognised by its ``"kind": "message"`` field without being parsed, so counting costs a substring search.

**The summary.** The per-session cache files keep every reply of every session, so they grow with the
work. The sessions panel needs a handful of totals for each of twenty sessions, so
:meth:`LedgerReader.stats` keeps those in a second, small file, ``sessions.json``, next to the index:
for each session the size and modification time of its conversation file, and the totals found at that
size. A session whose file still has that size and time is answered from the summary alone, without
opening the index or a conversation; any other is answered by the ordinary incremental read, which
then rewrites the summary. It is a cache like the index and is treated the same way: damaged, foreign
or older files are ignored whole, and writing it is best-effort.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import sys
import threading
import time
import zlib
from array import array
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import BinaryIO

from zett_agent.model import FIRST_CHUNK_LIMIT

from .layout import find_workspace, workspace_folders, workspace_owner
from .metadata import SESSION_METADATA_FILE
from .records import SAFE_SESSION_ID, STORE_FILE
from .session_core import scan_ledger

#: The model a reply is filed under when its message does not say.
UNKNOWN_MODEL = "unknown"

#: The index, in the workspace's folder beside the session folders (which is where
#: ``metadata.jsonl`` already sits, so a session listing never mistakes it for a session).
INDEX_FILE = "usage.json"

#: Each session's replies, in a hidden directory beside ``usage.json``; a dot keeps it from ever being a session folder.
INDEX_DIR = ".usage"

#: The folded totals of every session, beside the per-session reply caches, so a new process can add to them without
#: loading all replies again. The dot keeps its name apart from any session id's cache file.
FOLD_FILE = ".fold"
FOLD_VERSION = 1

#: Bumped when the index's shape changes; an index of another version is ignored and rewritten. The fingerprint's
#: width is part of the shape: a stored tail that was taken over other bytes never matches, and re-reading the file
#: is the whole cost.
INDEX_VERSION = 5

#: The older single-file index, with each session's replies inline in ``usage.json``; still read so upgrading does
#: not re-read a store's conversations, and rewritten in the current shape on the first change.
LEGACY_INDEX_VERSION = 4

#: The per-session totals the sessions panel reads, beside the index, and the version of its shape.
SUMMARY_FILE = "sessions.json"
SUMMARY_VERSION = 3

#: The root-level cache of every workspace's aggregated usage, beside the workspace folders.
GLOBAL_INDEX_FILE = "global_usage.json"
GLOBAL_INDEX_VERSION = 4

#: What marks a stored line as a message record, with and without the space after the colon. Keys are written
#: in sorted order and a message's own text is escaped, so the pair never appears inside a message.
MESSAGE_MARKS = (b'"kind": "message"', b'"kind":"message"')

#: Bytes at the start of a file, and bytes before the read point, that fingerprint a file. The tail has to reach back
#: over one whole record, because an edit to a count inside the newest one has to be noticed: a store writes each line
#: with sorted keys, so the usage block is the last thing on it, and it carries two excerpts of the reply clipped at
#: ``FIRST_CHUNK_LIMIT`` characters each, a character taking up to four bytes. Raised from 64 when the runtime began
#: recording the first token's arrival and the block doubled; written as arithmetic, with room to spare, so that raising
#: the limit cannot silently outgrow it.
HEAD_BYTES = 256
TAIL_BYTES = 2 * FIRST_CHUNK_LIMIT * 4 + 1024

#: A quarter of an hour: every time zone's midnight falls on one, so a day is worked out once
#: for each and not once for each reply.
BUCKET_SECONDS = 900

#: One reply as the index keeps it: request id, stored timestamp, UTC seconds, model, then
#: input, output, cache-read, reasoning, cache_reported, cache-write, duration_ns,
#: reasoning_duration_ns, and ttft_ns.
Row = tuple[str, str, int, str, int, int, int, int, bool, int, int, int, int]


@dataclass(slots=True)
class Tally:
    """Token and timing counters added up over some replies.

    ``input_tokens`` already contains what came from the provider's cache and
    ``output_tokens`` already contains reasoning, as the provider reports them, so
    :attr:`total` is their sum and nothing is counted twice.
    """

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    #: Whether every reply here reported its cache reads; a reply that did not leaves the share unknown.
    cache_reported: bool = True
    cache_write_tokens: int = 0
    duration_ns: int = 0
    reasoning_duration_ns: int = 0
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0
    ttft_ns_sum: int = 0
    ttft_count: int = 0

    @property
    def total(self) -> int:
        """Return everything sent plus everything generated."""
        return self.input_tokens + self.output_tokens

    @property
    def cache_share(self) -> float | None:
        """Return the cached share of all input, or ``None`` before any input or when it was not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_read_tokens / self.input_tokens

    @property
    def cache_write_share(self) -> float | None:
        """Return the cache-write share of all input, or ``None`` when cache was not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_write_tokens / self.input_tokens

    @property
    def avg_ttft_s(self) -> float | None:
        """Return mean time-to-first-token in seconds across replies that reported it."""
        if not self.ttft_count:
            return None
        return (self.ttft_ns_sum / self.ttft_count) / 1_000_000_000

    @property
    def tokens_per_second(self) -> float | None:
        """Return decode output throughput in tokens/sec across timed replies."""
        if self.timed_duration_ns <= 0 or self.timed_output_tokens <= 0:
            return None
        return self.timed_output_tokens / (self.timed_duration_ns / 1_000_000_000)

    def add(self, other: Tally) -> None:
        """Add another tally's counters into this one."""
        self.requests += other.requests
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cache_reported = self.cache_reported and other.cache_reported
        self.cache_write_tokens += other.cache_write_tokens
        self.duration_ns += other.duration_ns
        self.reasoning_duration_ns += other.reasoning_duration_ns
        self.timed_output_tokens += other.timed_output_tokens
        self.timed_duration_ns += other.timed_duration_ns
        self.ttft_ns_sum += other.ttft_ns_sum
        self.ttft_count += other.ttft_count


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """What one session spent, how long it is, and when it began and last changed."""

    session_id: str
    title: str | None
    started: datetime
    updated: datetime
    tally: Tally
    models: tuple[str, ...]
    entries: int = 0
    workspace: str | None = None
    #: What this session spent on each local calendar day, for time-windowed views.
    days: dict[date, Tally] = field(default_factory=dict)
    day_models: dict[date, dict[str, Tally]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkspaceEntry:
    """What one workspace spent across its sessions, for the global ledger."""

    workspace: str
    folder: str
    sessions: int
    started: datetime | None
    updated: datetime | None
    tally: Tally
    models: tuple[str, ...]
    model_tallies: dict[str, Tally] = field(default_factory=dict)
    days: dict[date, Tally] = field(default_factory=dict)
    day_models: dict[date, dict[str, Tally]] = field(default_factory=dict)
    day_hours: dict[date, dict[int, int]] = field(default_factory=dict)


@dataclass(slots=True)
class GlobalLedger:
    """Usage aggregated across every owned workspace under the store root.

    Attributes:
        workspaces: Active workspaces (at least one recorded reply), busiest first.
        sessions: Sessions from active workspaces, most recently updated first, each carrying its workspace path.
        models: Totals by model name across all active workspaces.
        days: Totals by local calendar day across all active workspaces.
        total: Everything combined.
        day_models: Per-day breakdown by model name.
        day_workspaces: Per-day breakdown by workspace path.
        day_hours: Per-day sparse local hour (0..23) -> total tokens map.
    """

    workspaces: list[WorkspaceEntry] = field(default_factory=list)
    sessions: list[SessionUsage] = field(default_factory=list)
    models: dict[str, Tally] = field(default_factory=dict)
    days: dict[date, Tally] = field(default_factory=dict)
    total: Tally = field(default_factory=Tally)
    day_models: dict[date, dict[str, Tally]] = field(default_factory=dict)
    day_workspaces: dict[date, dict[str, Tally]] = field(default_factory=dict)
    day_hours: dict[date, dict[int, int]] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        """Return whether no reply has been counted across any workspace."""
        return self.total.requests == 0


@dataclass(frozen=True, slots=True)
class SessionStats:
    """The totals one row of the sessions panel shows.

    Attributes:
        session_id: The session.
        entries: Message records its conversation file holds.
        requests: Model replies it was charged for (a fork is not charged for the replies it copied).
        input_tokens: Everything sent to the model, cache reads included.
        output_tokens: Everything generated, reasoning included.
        cache_read_tokens: The part of the input the provider served from its cache.
        reasoning_tokens: The reasoning part of the output.
    """

    session_id: str
    entries: int = 0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    #: Whether every reply it was charged for reported its cache reads.
    cache_reported: bool = True
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0

    @property
    def tokens_per_second(self) -> float | None:
        """Return decode output throughput in tokens/sec across timed replies."""
        if self.timed_duration_ns <= 0 or self.timed_output_tokens <= 0:
            return None
        return self.timed_output_tokens / (self.timed_duration_ns / 1_000_000_000)

    @property
    def total(self) -> int:
        """Return everything sent plus everything generated."""
        return self.input_tokens + self.output_tokens

    @property
    def cache_share(self) -> float | None:
        """Return the cached share of all input, or ``None`` before any input or when it was not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_read_tokens / self.input_tokens


@dataclass(slots=True)
class Ledger:
    """A workspace's usage three ways: by model, by session, and by day.

    Attributes:
        sessions: One row per counted session, last changed first. A session that has not
            spent anything is a row of zeros, so the list is the list ``/resume`` shows.
        models: Totals by model name.
        days: Totals by calendar day, only for days something was spent.
        total: Everything, which is also the sum of any one of the three.
    """

    sessions: list[SessionUsage] = field(default_factory=list)
    models: dict[str, Tally] = field(default_factory=dict)
    days: dict[date, Tally] = field(default_factory=dict)
    total: Tally = field(default_factory=Tally)
    day_models: dict[date, dict[str, Tally]] = field(default_factory=dict)
    day_hours: dict[date, dict[int, int]] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        """Return whether no reply has been counted at all."""
        return self.total.requests == 0


def parse_time(text: object) -> datetime | None:
    """Return a stored UTC timestamp as an aware datetime, or ``None`` when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        # ``fromisoformat`` only learned the trailing ``Z`` in 3.11.
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _count(value: object) -> int:
    """Return a stored counter, reading anything that is not a whole number as zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _model_of(message: object) -> str:
    """Return the model a stored message names, which sits inside its first envelope."""
    try:
        name = message[0]["data"]["model"]  # type: ignore[index]
    except (IndexError, KeyError, TypeError):
        return UNKNOWN_MODEL
    return name if isinstance(name, str) and name else UNKNOWN_MODEL


def _row_of(line: str | bytes) -> Row | None:
    """Return the reply a stored line records, or ``None`` when it records none.

    A ``bytes`` line is filtered with byte searches first so a line without a usage block is
    skipped without decoding it to text or parsing JSON.
    """
    # Most lines carry no usage; this keeps them from being parsed at all. A serializer that
    # leaves out the space after the colon is read the same.
    if isinstance(line, bytes):
        if b'"usage":' not in line or b'"usage": null' in line or b'"usage":null' in line:
            return None
        line = line.decode("utf-8", errors="replace")
    elif '"usage":' not in line or '"usage": null' in line or '"usage":null' in line:
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("kind") != "message":
        return None
    usage = record.get("usage")
    moment = parse_time(record.get("created_at"))
    if not isinstance(usage, dict) or moment is None:
        return None
    timing = record.get("timing")
    duration_ns = _count(timing.get("duration_ns")) if isinstance(timing, dict) else 0
    reasoning_duration_ns = _count(timing.get("reasoning_duration_ns")) if isinstance(timing, dict) else 0
    ttft_ns = _count(usage.get("ttft_any_ns")) or _count(usage.get("ttft_content_ns"))
    return (
        str(record.get("request_id")),
        str(record.get("created_at")),
        int(moment.timestamp()),
        _model_of(record.get("message")),
        _count(usage.get("input_tokens")),
        _count(usage.get("output_tokens")),
        _count(usage.get("cache_read_tokens")),
        _count(usage.get("reasoning_tokens")),
        # A line written before the flag existed said what the provider said, so it keeps counting
        # as reported; only an explicit false leaves the share unknown.
        usage.get("cache_reported") is not False,
        _count(usage.get("cache_write_tokens")),
        duration_ns,
        reasoning_duration_ns,
        ttft_ns,
    )


RowKey = tuple[str, str, str, int, int, int]


def _key_of(row: Row) -> RowKey:
    """Return what identifies a reply across sessions: a copy of it has the same key."""
    return (row[0], row[1], row[3], row[4], row[5], row[6])


def _hash_key(key: RowKey) -> int:
    """Return a stable 64-bit fingerprint of a reply key, for the fold cache's ownership set.

    Equal keys always hash equal; a collision only costs a full fold, never a wrong total.
    """
    return int.from_bytes(hashlib.blake2b(repr(key).encode("utf-8"), digest_size=8).digest(), "little")


def _hashes_to_text(hashes: set[int]) -> str:
    """Pack reply-key hashes into text the fold cache can carry."""
    values = array("Q", hashes)
    if sys.byteorder != "little":
        values.byteswap()
    return base64.b64encode(values.tobytes()).decode("ascii")


def _hashes_from_text(text: object) -> set[int] | None:
    """Read packed reply-key hashes back, or return ``None`` when the text is not one."""
    if not isinstance(text, str):
        return None
    try:
        raw = base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(raw) % 8:
        return None
    values = array("Q")
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    return set(values)


@dataclass(frozen=True, slots=True)
class _File:
    """What is known of one conversation file: its replies, and how far they were read.

    Attributes:
        size: Bytes the file had when it was looked at; with ``mtime_ns``, "nothing changed".
        mtime_ns: Its modification time then.
        offset: Bytes consumed, which stops before a final line that has no newline yet.
        head: Fingerprint of the first bytes, so another file under the same name is noticed.
        tail: Fingerprint of the bytes just before ``offset``, so an edit in what was read is.
        started: The header's ``created_at``, as stored.
        counted: False for a subagent's session, whose replies are never read.
        rows: The replies found so far.
        entries: The message records found so far.
        replies: How many replies the session's cache file holds; ``rows`` also has this length when loaded.
        rows_loaded: False while only the fold cache was read and this session's reply cache is still unopened.
    """

    size: int
    mtime_ns: int
    offset: int
    head: int
    tail: int
    started: str | None
    counted: bool
    rows: tuple[Row, ...]
    entries: int = 0
    replies: int = 0
    rows_loaded: bool = True


def _fingerprint(handle: BinaryIO, start: int, end: int) -> int:
    """Return a checksum of the bytes from ``start`` to ``end``, clipped to the file's start."""
    start = max(0, start)
    handle.seek(start)
    return zlib.crc32(handle.read(max(0, end - start)))


def _header_of(first: bytes) -> tuple[str | None, bool]:
    """Return when a session began, as stored, and whether it is one the reader had."""
    try:
        header = json.loads(first.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None, True
    if not isinstance(header, dict):
        return None, True
    created = header.get("created_at")
    return (created if isinstance(created, str) else None), header.get("agent_name") is None


def _scan(path: Path, previous: _File | None) -> _File | None:
    """Read one conversation file, continuing from ``previous`` when the file only grew.

    Returns ``None`` when the file cannot be read at all.
    """
    try:
        stat = path.stat()
        with path.open("rb") as handle:
            head = _fingerprint(handle, 0, HEAD_BYTES)
            if (
                previous is not None
                and previous.head == head
                and 0 < previous.offset <= stat.st_size
                and _fingerprint(handle, previous.offset - TAIL_BYTES, previous.offset) == previous.tail
            ):
                if not previous.counted:
                    return replace(previous, size=stat.st_size, mtime_ns=stat.st_mtime_ns)
                offset, started, counted, rows = previous.offset, previous.started, True, list(previous.rows)
                entries = previous.entries
                continued = True
            else:
                handle.seek(0)
                first = handle.readline()
                # A header with no newline yet is a session still being born: read nothing of it.
                offset = len(first) if first.endswith(b"\n") else 0
                started, counted = _header_of(first)
                rows = []
                entries = 0
                continued = False
            if counted and offset:
                scanned = False
                if not continued:
                    # A full rescan is what the native scanner replaces; an append keeps the
                    # incremental read so only the bytes that changed are looked at.
                    fast = scan_ledger(path, offset)
                    if fast is not None:
                        fast_rows, fast_entries, fast_offset = fast
                        try:
                            rows = [_row_from_index(row) for row in fast_rows]
                        except ValueError:
                            pass
                        else:
                            entries = fast_entries
                            offset = fast_offset
                            scanned = True
                if not scanned:
                    handle.seek(offset)
                    for raw in handle:
                        # A line without its newline is still being written: leave it for next time.
                        if not raw.endswith(b"\n"):
                            break
                        offset += len(raw)
                        if any(mark in raw for mark in MESSAGE_MARKS):
                            entries += 1
                        row = _row_of(raw)
                        if row is not None:
                            rows.append(row)
            tail = _fingerprint(handle, offset - TAIL_BYTES, offset)
    except OSError:
        return None
    return _File(
        stat.st_size, stat.st_mtime_ns, offset, head, tail, started, counted, tuple(rows), entries, len(rows), True
    )


def _title_of(folder: Path) -> str | None:
    """Return the title a session's metadata file holds, if there is one."""
    try:
        data = json.loads((folder / SESSION_METADATA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    title = data.get("title") if isinstance(data, dict) else None
    return title if isinstance(title, str) and title.strip() else None


def _whole(value: object) -> bool:
    """Say whether a stored value is an integer (a boolean is not one here)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _row_from_index(row: object) -> Row:
    """Check one stored row's shape and return it as a tuple; raise ``ValueError`` if it is odd."""
    if not isinstance(row, list) or len(row) != 13:
        raise ValueError("a row has thirteen fields")
    request, created, seconds, model, sent, received, cache_read, reasoning, reported, cache_write, dur, r_dur, ttft = (
        row
    )
    if not (isinstance(request, str) and isinstance(created, str) and isinstance(model, str)):
        raise ValueError("a row's text fields are text")
    if not all(
        _whole(number) for number in (seconds, sent, received, cache_read, reasoning, cache_write, dur, r_dur, ttft)
    ):
        raise ValueError("a row's counters are whole numbers")
    if not isinstance(reported, bool):
        raise ValueError("a row's cache flag is a boolean")
    return (
        request,
        created,
        seconds,
        model,
        sent,
        received,
        cache_read,
        reasoning,
        reported,
        cache_write,
        dur,
        r_dur,
        ttft,
    )


@dataclass(frozen=True, slots=True)
class _IndexMeta:
    """The fields one session keeps in ``usage.json``, apart from the replies in its own cache file."""

    size: int
    mtime_ns: int
    offset: int
    head: int
    tail: int
    started: str | None
    counted: bool
    entries: int


def _meta_from_index(item: object) -> _IndexMeta | None:
    """Check one session's metadata entry from the index, or return ``None`` when it is malformed."""
    if not isinstance(item, dict):
        return None
    try:
        size, mtime_ns, offset, head, tail = (item[name] for name in ("size", "mtime_ns", "offset", "head", "tail"))
        started, counted = item["started"], item["counted"]
        entries = item["entries"]
    except (KeyError, TypeError):
        return None
    if not all(_whole(number) for number in (size, mtime_ns, offset, head, tail, entries)) or entries < 0:
        return None
    if not isinstance(counted, bool) or not (started is None or isinstance(started, str)):
        return None
    return _IndexMeta(size, mtime_ns, offset, head, tail, started, counted, entries)


def _file_from_legacy_index(item: object) -> _File | None:
    """Rebuild one file's entry from an old single-file index, with its replies inline."""
    if not isinstance(item, dict):
        return None
    meta = _meta_from_index(item)
    if meta is None:
        return None
    try:
        rows = tuple(_row_from_index(row) for row in item["rows"])
    except (KeyError, TypeError, ValueError):
        return None
    return _File(
        meta.size,
        meta.mtime_ns,
        meta.offset,
        meta.head,
        meta.tail,
        meta.started,
        meta.counted,
        rows,
        meta.entries,
        len(rows),
        True,
    )


def _split_entries_from_index(
    sessions: dict[object, object],
) -> tuple[dict[str, tuple[_IndexMeta, int]], bool]:
    """Check the metadata entries of a split index before any session cache file is opened."""
    entries: dict[str, tuple[_IndexMeta, int]] = {}
    dropped = False
    for session_id, item in sessions.items():
        if not isinstance(session_id, str) or not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
            dropped = True
            continue
        if not isinstance(item, dict):
            dropped = True
            continue
        meta = _meta_from_index(item)
        if meta is None:
            dropped = True
            continue
        replies = item.get("replies")
        if not isinstance(replies, int) or isinstance(replies, bool) or replies < 0:
            dropped = True
            continue
        if not meta.counted and replies:
            dropped = True
            continue
        entries[session_id] = (meta, replies)
    return entries, dropped


@dataclass(slots=True)
class _SessionFold:
    """What one session was charged for, kept so a later read folds only the replies appended since.

    It holds live tallies, which :func:`_assemble` copies into a ledger; a ledger returned to a caller
    therefore never shares a tally with the cache.
    """

    started: datetime
    updated: datetime
    title: str | None
    entries: int
    rows: tuple[Row, ...]
    offset: int = 0
    replies: int = 0
    tally: Tally = field(default_factory=Tally)
    models: dict[str, None] = field(default_factory=dict)
    model_tallies: dict[str, Tally] = field(default_factory=dict)
    days: dict[date, Tally] = field(default_factory=dict)
    day_models: dict[date, dict[str, Tally]] = field(default_factory=dict)
    day_hours: dict[date, dict[int, int]] = field(default_factory=dict)


@dataclass(slots=True)
class _Fold:
    """The per-session fold and who owns each reply, so a grown conversation costs only its new replies."""

    tz: str
    order: list[str] = field(default_factory=list)
    sessions: dict[str, _SessionFold] = field(default_factory=dict)
    owners: dict[RowKey, str] = field(default_factory=dict)
    buckets: dict[int, tuple[date, int]] = field(default_factory=dict)
    key_hashes: set[int] = field(default_factory=set)


#: What ``read`` knows of one counted session: when it began, its id, folder, file state, and when it last changed.
_Found = tuple[datetime, str, Path, _File, datetime]


class LedgerReader:
    """Reads a workspace's ledger, reading as little as it can.

    Three things are remembered. In memory, each file's result is kept while its size and
    modification time are as they were, and the folded totals of each session are kept while its
    replies only grow by appending, so opening ``/usage`` again a minute later folds the new
    replies and nothing else. On disk, the index (see the module's notes) lets a program that has
    just started pick up where the last one stopped, and lets a file that has grown be read from
    where it was last read instead of from its first byte.
    """

    def __init__(self, root: str | Path, workspace: str | Path, *, index: bool = True) -> None:
        """Name the store and the workspace; nothing is read or created yet.

        Args:
            root: The directory holding one folder per workspace.
            workspace: The project whose sessions are counted.
            index: Keep the index on disk. ``False`` is the in-memory behaviour alone.
        """
        self._place(find_workspace(Path(root).expanduser(), workspace), index)

    @classmethod
    def at(cls, folder: str | Path, *, index: bool = True) -> LedgerReader:
        """Return the reader of one workspace's folder, named directly.

        For a caller that found the folder by looking (a session whose project is not known) and so has no workspace to
        resolve. The folder is used as it is; nothing is read or created yet.
        """
        reader = cls.__new__(cls)
        reader._place(Path(folder), index)
        return reader

    def _place(self, directory: Path, index: bool) -> None:
        self.directory = directory
        self.index_path = self.directory / INDEX_FILE
        self.rows_dir = self.directory / INDEX_DIR
        self.fold_path = self.rows_dir / FOLD_FILE
        self.summary_path = self.directory / SUMMARY_FILE
        self._use_index = index
        self._files: dict[str, _File] = {}
        self._saved: dict[str, _File] = {}
        self._index_dirty = False
        self._fold_cache_dirty = False
        self._fold_lazy_rows = False
        self._skip_fold_cache = False
        self._meta: dict[str, tuple[int, int] | None] = {}
        self._fold: _Fold | None = None
        self._locked = threading.Lock()
        self._loaded = False

    def read(self) -> Ledger:
        """Return the ledger of every session the workspace holds right now."""
        with self._locked:
            return self._read()

    def _read(self) -> Ledger:
        if not self._loaded:
            self._loaded = True
            if self._use_index:
                self._files = self._load_index()
        old_files = self._files
        old_fold = self._fold
        lazy = old_fold is not None and self._fold_lazy_rows
        found: list[_Found] = []
        kept: dict[str, _File] = {}
        meta: dict[str, tuple[int, int] | None] = {}
        previous_rows: dict[str, tuple[Row, ...]] = {}
        changed = False
        retitled: set[str] = set()
        lazy_failed = False
        for path in sorted(self.directory.glob(f"*/{STORE_FILE}")):
            session_id = path.parent.name
            if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
                continue
            cached = old_files.get(session_id)
            try:
                stat = path.stat()
            except OSError:
                continue
            if cached is not None and cached.size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
                read: _File | None = cached
            else:
                if cached is not None and not cached.rows_loaded:
                    rows = self._load_rows(session_id, cached.offset, cached.replies)
                    if rows is None:
                        lazy_failed = True
                        previous: _File | None = None
                    else:
                        previous = replace(cached, rows=rows, rows_loaded=True, replies=len(rows))
                else:
                    previous = cached
                if lazy and cached is not None and previous is not None and cached.counted:
                    previous_rows[session_id] = previous.rows
                read = _scan(path, previous)
                changed = True
            if read is None:
                continue
            kept[session_id] = read
            if not read.counted:
                continue
            try:
                meta_stat = (path.parent / SESSION_METADATA_FILE).stat()
                stamp: tuple[int, int] | None = (meta_stat.st_mtime_ns, meta_stat.st_size)
            except OSError:
                stamp = None
            meta[session_id] = stamp
            if stamp != self._meta.get(session_id):
                retitled.add(session_id)
            began = parse_time(read.started) or datetime.fromtimestamp(0, tz=timezone.utc)
            updated = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            found.append((began, session_id, path, read, updated))
        # A session folder deleted since the last read is forgotten with it.
        changed = changed or kept.keys() != old_files.keys()
        if self._index_dirty:
            changed = True
        tz = _tz_key()
        if lazy and old_fold is not None:
            if lazy_failed or old_fold.tz != tz:
                lazy_failed = True
            elif not changed and not retitled:
                self._files = kept
                self._meta = meta
                self._maybe_save_fold_cache(old_fold)
                return _assemble(old_fold)
            else:
                advanced = _advance_lazy_fold(old_fold, found, previous_rows, retitled, tz)
                if advanced is not None:
                    self._files = kept
                    self._meta = meta
                    if changed and self._use_index:
                        self._index_dirty = not self._save_index(kept)
                    if changed or retitled:
                        self._fold_cache_dirty = True
                    self._fold = advanced
                    self._maybe_save_fold_cache(advanced)
                    return _assemble(advanced)
                lazy_failed = True
        if lazy_failed:
            self._skip_fold_cache = True
            self._loaded = False
            self._files = {}
            self._meta = {}
            self._fold = None
            self._fold_lazy_rows = False
            self._fold_cache_dirty = True
            self._index_dirty = False
            return self._read()
        self._files = kept
        self._meta = meta
        if changed and self._use_index:
            self._index_dirty = not self._save_index(kept)
        if old_fold is not None and old_fold.tz == tz and not self._fold_lazy_rows:
            if not changed and not retitled:
                self._maybe_save_fold_cache(old_fold)
                return _assemble(old_fold)
            fold = _advance_fold(old_fold, found, retitled)
        else:
            fold = None
        if fold is None:
            fold = _fold_all(found, tz)
        self._fold = fold
        if changed or retitled or fold is not old_fold:
            self._fold_cache_dirty = True
        self._maybe_save_fold_cache(fold)
        return _assemble(fold)

    # -- the index ------------------------------------------------------------
    def _rows_path(self, session_id: str) -> Path:
        """Return the cache file holding one session's replies."""
        return self.rows_dir / f"{session_id}.json"

    def _load_index(self) -> dict[str, _File]:
        """Return the files the index on disk describes, or none when it cannot be trusted."""
        self._fold = None
        self._fold_lazy_rows = False
        self._fold_cache_dirty = True
        self._saved = {}
        skip_fold_cache = self._skip_fold_cache
        self._skip_fold_cache = False
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # A missing index costs nothing; a cache directory left behind without it is swept on read.
            self._index_dirty = self.rows_dir.exists()
            return {}
        except (OSError, ValueError, RecursionError):
            self._index_dirty = True
            return {}
        if not isinstance(data, dict):
            self._index_dirty = True
            return {}
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            self._index_dirty = True
            return {}
        version = data.get("version")
        if version == INDEX_VERSION:
            entries, dropped = _split_entries_from_index(sessions)
            self._index_dirty = dropped
            if not dropped and not skip_fold_cache:
                folded = self._load_fold_cache(entries)
                if folded is not None:
                    files: dict[str, _File] = {}
                    for session_id, (meta, replies) in entries.items():
                        if meta.counted:
                            files[session_id] = _File(
                                meta.size,
                                meta.mtime_ns,
                                meta.offset,
                                meta.head,
                                meta.tail,
                                meta.started,
                                True,
                                (),
                                meta.entries,
                                replies,
                                False,
                            )
                        else:
                            files[session_id] = _File(
                                meta.size,
                                meta.mtime_ns,
                                meta.offset,
                                meta.head,
                                meta.tail,
                                meta.started,
                                False,
                                (),
                                meta.entries,
                                0,
                                True,
                            )
                    self._saved = dict(files)
                    self._fold = folded
                    self._fold_lazy_rows = True
                    self._fold_cache_dirty = False
                    return files
            files = self._load_split_index(entries)
            self._saved = dict(files)
            self._fold_cache_dirty = True
            return files
        if version == LEGACY_INDEX_VERSION:
            files, dropped = self._load_legacy_index(sessions)
            # No per-session files exist yet; the first change writes the current shape whole.
            self._saved = {}
            self._index_dirty = dropped
            return files
        self._index_dirty = True
        return {}

    def _load_split_index(self, entries: dict[str, tuple[_IndexMeta, int]]) -> dict[str, _File]:
        files: dict[str, _File] = {}
        for session_id, (meta, replies) in entries.items():
            if not meta.counted:
                files[session_id] = _File(
                    meta.size,
                    meta.mtime_ns,
                    meta.offset,
                    meta.head,
                    meta.tail,
                    meta.started,
                    False,
                    (),
                    meta.entries,
                    0,
                    True,
                )
                continue
            rows = self._load_rows(session_id, meta.offset, replies)
            if rows is None:
                self._index_dirty = True
                continue
            files[session_id] = _File(
                meta.size,
                meta.mtime_ns,
                meta.offset,
                meta.head,
                meta.tail,
                meta.started,
                True,
                rows,
                meta.entries,
                len(rows),
                True,
            )
        return files

    def _load_rows(self, session_id: str, offset: int, replies: int) -> tuple[Row, ...] | None:
        """Return the replies one session's cache file holds for this read point, or ``None`` when it is unusable."""
        try:
            data = json.loads(self._rows_path(session_id).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        if (
            not isinstance(data, dict)
            or data.get("version") != INDEX_VERSION
            or data.get("session") != session_id
            or data.get("offset") != offset
        ):
            return None
        raw_rows = data.get("rows")
        if not isinstance(raw_rows, list) or len(raw_rows) != replies:
            return None
        try:
            return tuple(_row_from_index(row) for row in raw_rows)
        except (TypeError, ValueError):
            return None

    def _load_legacy_index(self, sessions: dict[object, object]) -> tuple[dict[str, _File], bool]:
        files: dict[str, _File] = {}
        dropped = False
        for session_id, item in sessions.items():
            if not isinstance(session_id, str) or not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
                dropped = True
                continue
            entry = _file_from_legacy_index(item)
            if entry is None:
                dropped = True
                continue
            files[session_id] = entry
        return files, dropped

    def _load_fold_cache(self, entries: dict[str, tuple[_IndexMeta, int]]) -> _Fold | None:
        """Return the fold cache when it still matches the metadata and cache files, or ``None``."""
        try:
            data = json.loads(self.fold_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or data.get("version") != FOLD_VERSION:
            return None
        tz = _tz_key()
        order = data.get("order")
        raw_sessions = data.get("sessions")
        raw_sidecars = data.get("sidecars")
        raw_meta = data.get("meta")
        hash_count = data.get("hash_count")
        if (
            data.get("tz") != tz
            or not isinstance(order, list)
            or not all(isinstance(session_id, str) for session_id in order)
            or not isinstance(raw_sessions, dict)
            or not isinstance(raw_sidecars, dict)
            or not isinstance(raw_meta, dict)
            or not isinstance(hash_count, int)
            or isinstance(hash_count, bool)
            or hash_count < 0
        ):
            return None
        sessions: dict[str, _SessionFold] = {}
        for session_id, raw in raw_sessions.items():
            if not isinstance(session_id, str) or not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
                return None
            state = _fold_session_from_index(raw)
            if state is None:
                return None
            sessions[session_id] = state
        counted = {session_id for session_id, (meta, _replies) in entries.items() if meta.counted}
        if set(sessions) != counted or len(order) != len(sessions) or set(order) != counted:
            return None
        if sorted(sessions, key=lambda session_id: (sessions[session_id].started, session_id)) != order:
            return None
        if set(raw_sidecars) != counted:
            return None
        for session_id, (meta, replies) in entries.items():
            if not meta.counted:
                continue
            state = sessions[session_id]
            began = parse_time(meta.started) or datetime.fromtimestamp(0, tz=timezone.utc)
            if (
                state.started != began
                or state.entries != meta.entries
                or state.offset != meta.offset
                or state.replies != replies
            ):
                return None
            raw_stamp = raw_sidecars.get(session_id)
            if (
                not isinstance(raw_stamp, list)
                or len(raw_stamp) != 2
                or not all(_whole(number) and number >= 0 for number in raw_stamp)
            ):
                return None
            try:
                actual = self._rows_path(session_id).stat()
            except OSError:
                return None
            if (raw_stamp[0], raw_stamp[1]) != (actual.st_size, actual.st_mtime_ns):
                return None
        hashes = _hashes_from_text(data.get("hashes"))
        if hashes is None or len(hashes) != hash_count:
            return None
        if set(raw_meta) != counted:
            return None
        meta_stamps: dict[str, tuple[int, int] | None] = {}
        for session_id in counted:
            raw_stamp = raw_meta.get(session_id)
            if raw_stamp is None:
                meta_stamps[session_id] = None
            elif (
                isinstance(raw_stamp, list)
                and len(raw_stamp) == 2
                and all(_whole(number) and number >= 0 for number in raw_stamp)
            ):
                meta_stamps[session_id] = (raw_stamp[0], raw_stamp[1])
            else:
                return None
        self._meta = meta_stamps
        return _Fold(tz=tz, order=list(order), sessions=sessions, owners={}, buckets={}, key_hashes=hashes)

    def _save_fold_cache(self, fold: _Fold, files: dict[str, _File]) -> bool:
        """Write the folded totals and ownership fingerprints; answer whether they were written."""
        counted = {session_id for session_id, item in files.items() if item.counted}
        if set(fold.sessions) != counted:
            return False
        sidecars: dict[str, list[int]] = {}
        for session_id in counted:
            try:
                stamp = self._rows_path(session_id).stat()
            except OSError:
                return False
            sidecars[session_id] = [stamp.st_size, stamp.st_mtime_ns]
        sessions: dict[str, dict[str, object]] = {}
        for session_id in fold.order:
            state = fold.sessions[session_id]
            sessions[session_id] = {
                "started": state.started.isoformat(),
                "updated": state.updated.isoformat(),
                "title": state.title,
                "entries": state.entries,
                "offset": state.offset,
                "replies": state.replies,
                "tally": _tally_to_list(state.tally),
                "models": list(state.models),
                "model_tallies": {name: _tally_to_list(tally) for name, tally in state.model_tallies.items()},
                "days": {day.isoformat(): _tally_to_list(tally) for day, tally in state.days.items()},
                "day_models": {
                    day.isoformat(): {name: _tally_to_list(tally) for name, tally in model_map.items()}
                    for day, model_map in state.day_models.items()
                },
                "day_hours": {
                    day.isoformat(): {str(hour): tokens for hour, tokens in hour_map.items()}
                    for day, hour_map in state.day_hours.items()
                },
            }
        meta_payload: dict[str, list[int] | None] = {}
        for session_id in counted:
            meta_stamp = self._meta.get(session_id)
            meta_payload[session_id] = None if meta_stamp is None else [meta_stamp[0], meta_stamp[1]]
        payload: dict[str, object] = {
            "version": FOLD_VERSION,
            "tz": fold.tz,
            "order": list(fold.order),
            "hash_count": len(fold.key_hashes),
            "hashes": _hashes_to_text(fold.key_hashes),
            "sidecars": sidecars,
            "meta": meta_payload,
            "sessions": sessions,
        }
        return self._write(self.fold_path, payload)

    def _maybe_save_fold_cache(self, fold: _Fold) -> None:
        """Write the fold cache when it is dirty and the index it describes is on disk."""
        if not self._use_index:
            return
        if not fold.sessions:
            self._fold_cache_dirty = False
            try:
                self.fold_path.unlink()
            except OSError:
                pass
            return
        if not self._fold_cache_dirty or self._index_dirty:
            return
        if not self.rows_dir.is_dir():
            return
        if self._save_fold_cache(fold, self._files):
            self._fold_cache_dirty = False

    def _save_index(self, files: dict[str, _File]) -> bool:
        """Write the session caches that changed and the small index naming them; answer whether the index was written."""
        desired_counted = {session_id for session_id, item in files.items() if item.counted}
        write: list[str] = []
        for session_id in desired_counted:
            item = files[session_id]
            previous = self._saved.get(session_id)
            if previous is item:
                continue
            if (
                previous is None
                or not previous.counted
                or not previous.rows_loaded
                or previous.offset != item.offset
                or (previous.rows is not item.rows and previous.rows != item.rows)
            ):
                write.append(session_id)
        if write:
            try:
                self.rows_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                return False
        written: set[str] = set()
        failed = False
        for session_id in write:
            item = files[session_id]
            if not item.rows_loaded:
                failed = True
                continue
            payload: dict[str, object] = {
                "version": INDEX_VERSION,
                "session": session_id,
                "offset": item.offset,
                "rows": [list(row) for row in item.rows],
            }
            if self._write(self._rows_path(session_id), payload):
                written.add(session_id)
            else:
                failed = True
        # Remove every cache file no counted session in ``files`` names, including stale ones and
        # orphans left by a damaged or deleted index.
        leftover: set[str] = set()
        wanted = {f"{session_id}.json" for session_id in desired_counted}
        try:
            cache_files = list(self.rows_dir.glob("*.json"))
        except OSError:
            cache_files = []
        for path in cache_files:
            if path.name in wanted:
                continue
            session_id = path.name[: -len(".json")]
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                leftover.add(session_id)
        saved = dict(self._saved)
        for session_id, item in files.items():
            previous = self._saved.get(session_id)
            if item.counted:
                if session_id in written or session_id not in write:
                    saved[session_id] = item
            elif previous is not None and previous.counted and session_id in leftover:
                # Keep the counted entry so the next save retries removing its leftover cache file.
                pass
            else:
                saved[session_id] = item
        for session_id in list(saved):
            if session_id not in files and (not saved[session_id].counted or session_id not in leftover):
                del saved[session_id]
        self._saved = saved
        if not desired_counted:
            try:
                self.fold_path.unlink()
            except OSError:
                pass
            try:
                self.rows_dir.rmdir()
            except OSError:
                pass
        if failed:
            return False
        payload = {
            "version": INDEX_VERSION,
            "sessions": {
                session_id: {
                    "size": item.size,
                    "mtime_ns": item.mtime_ns,
                    "offset": item.offset,
                    "head": item.head,
                    "tail": item.tail,
                    "started": item.started,
                    "counted": item.counted,
                    "entries": item.entries,
                    "replies": item.replies if item.counted else 0,
                }
                for session_id, item in files.items()
            },
        }
        return self._write(self.index_path, payload)

    def _write(self, path: Path, payload: dict[str, object]) -> bool:
        """Write a cache file whole and atomically; return whether it was written."""
        return _write_json(path, payload)

    # -- the summary ----------------------------------------------------------
    def stats(self, session_ids: Iterable[str]) -> dict[str, SessionStats]:
        """Return the totals of the given sessions, reading as little as it can.

        A session whose conversation file still has the size and modification time the summary recorded
        is answered from the summary, so listing twenty sessions costs twenty ``stat`` calls however long
        their conversations are. If any asked-for session has changed, or was never summarised, or a summarised
        session has gone (which can move a reply from a fork back to the session that held it first), the
        incremental read runs once and the summary is rewritten whole.

        A session that is not counted (a subagent's) or cannot be read has no entry in the answer.
        """
        with self._locked:
            return self._stats(session_ids)

    def _stats(self, session_ids: Iterable[str]) -> dict[str, SessionStats]:
        wanted = [
            session_id for session_id in session_ids if SAFE_SESSION_ID.match(session_id) and ".." not in session_id
        ]
        summary = self._load_summary()
        answer: dict[str, SessionStats] = {}
        if summary and self._summary_is_current(summary):
            for session_id in wanted:
                entry = summary.get(session_id)
                if entry is None:
                    break
                if self._unchanged(session_id, entry):
                    answer[session_id] = entry[1]
                    continue
                break
            else:
                return answer
        ledger = self._read()
        counted = {row.session_id: row for row in ledger.sessions}
        fresh: dict[str, tuple[tuple[int, int], SessionStats]] = {}
        for session_id, row in counted.items():
            # The stamp is the one the read itself took, before it read: a file that grew since is then seen to
            # differ, where a stamp taken now would pair the new size with the old totals.
            scanned = self._files.get(session_id)
            if scanned is not None:
                fresh[session_id] = ((scanned.size, scanned.mtime_ns), _stats_of(row))
        if self._use_index and fresh:
            self._save_summary(fresh)
        return {session_id: fresh[session_id][1] for session_id in wanted if session_id in fresh}

    def _stamp(self, session_id: str) -> tuple[int, int] | None:
        """Return a conversation file's size and modification time, or ``None`` when it cannot be seen."""
        try:
            stat = (self.directory / session_id / STORE_FILE).stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    def _unchanged(self, session_id: str, entry: tuple[tuple[int, int], SessionStats]) -> bool:
        return self._stamp(session_id) == entry[0]

    def _summary_is_current(self, summary: dict[str, tuple[tuple[int, int], SessionStats]]) -> bool:
        """Say whether every session the summary names still has a conversation file."""
        present = {path.parent.name for path in self.directory.glob(f"*/{STORE_FILE}")}
        return summary.keys() <= present

    def _load_summary(self) -> dict[str, tuple[tuple[int, int], SessionStats]]:
        """Return what the summary file holds, or nothing when it cannot be trusted."""
        if not self._use_index:
            return {}
        try:
            data = json.loads(self.summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(data, dict) or data.get("version") != SUMMARY_VERSION:
            return {}
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        found: dict[str, tuple[tuple[int, int], SessionStats]] = {}
        for session_id, item in sessions.items():
            if not isinstance(session_id, str) or not isinstance(item, list) or len(item) not in (9, 11):
                continue
            if not all(_whole(number) and number >= 0 for number in item):
                continue
            size, mtime_ns, entries, requests, sent, received, cache, reasoning, reported, *timed = item
            if reported not in (0, 1):
                continue
            timed_out, timed_dur = (timed[0], timed[1]) if len(timed) == 2 else (0, 0)
            found[session_id] = (
                (size, mtime_ns),
                SessionStats(
                    session_id,
                    entries=entries,
                    requests=requests,
                    input_tokens=sent,
                    output_tokens=received,
                    cache_read_tokens=cache,
                    reasoning_tokens=reasoning,
                    cache_reported=bool(reported),
                    timed_output_tokens=timed_out,
                    timed_duration_ns=timed_dur,
                ),
            )
        return found

    def _save_summary(self, fresh: dict[str, tuple[tuple[int, int], SessionStats]]) -> None:
        """Write the summary: for each session its stamp, then the numbers a row shows."""
        payload = {
            "version": SUMMARY_VERSION,
            "sessions": {
                session_id: [
                    stamp[0],
                    stamp[1],
                    stats.entries,
                    stats.requests,
                    stats.input_tokens,
                    stats.output_tokens,
                    stats.cache_read_tokens,
                    stats.reasoning_tokens,
                    int(stats.cache_reported),
                    stats.timed_output_tokens,
                    stats.timed_duration_ns,
                ]
                for session_id, (stamp, stats) in fresh.items()
            },
        }
        self._write(self.summary_path, payload)


def _charge(state: _SessionFold, row: Row, fold: _Fold) -> None:
    """Add one reply that a session owns to that session's totals."""
    duration_ns, reasoning_duration_ns, ttft_ns = row[10], row[11], row[12]
    gen_ns = (duration_ns - ttft_ns) if (0 < ttft_ns < duration_ns) else duration_ns
    timed_out = row[5] if duration_ns > 0 and row[5] > 0 else 0
    timed_dur = gen_ns if timed_out > 0 else 0
    reply = Tally(
        requests=1,
        input_tokens=row[4],
        output_tokens=row[5],
        cache_read_tokens=row[6],
        reasoning_tokens=row[7],
        cache_reported=row[8],
        cache_write_tokens=row[9],
        duration_ns=duration_ns,
        reasoning_duration_ns=reasoning_duration_ns,
        timed_output_tokens=timed_out,
        timed_duration_ns=timed_dur,
        ttft_ns_sum=ttft_ns,
        ttft_count=1 if ttft_ns > 0 else 0,
    )
    state.tally.add(reply)
    model = row[3]
    state.models[model] = None
    state.model_tallies.setdefault(model, Tally()).add(reply)
    bucket = row[2] // BUCKET_SECONDS
    local = fold.buckets.get(bucket)
    if local is None:
        local_dt = datetime.fromtimestamp(bucket * BUCKET_SECONDS, tz=timezone.utc).astimezone()
        local = (local_dt.date(), local_dt.hour)
        fold.buckets[bucket] = local
    day, hour = local
    state.days.setdefault(day, Tally()).add(reply)
    state.day_models.setdefault(day, {}).setdefault(model, Tally()).add(reply)
    hours = state.day_hours.setdefault(day, {})
    hours[hour] = hours.get(hour, 0) + reply.total


def _fold_all(found: Iterable[_Found], tz: str) -> _Fold:
    """Fold sessions, oldest first, into per-session totals that charge each reply once."""
    fold = _Fold(tz=tz)
    for started, session_id, path, read, updated in sorted(found, key=lambda item: (item[0], item[1])):
        state = _SessionFold(
            started,
            updated,
            _title_of(path.parent),
            read.entries,
            read.rows,
            offset=read.offset,
            replies=len(read.rows),
        )
        for row in read.rows:
            key = _key_of(row)
            if key in fold.owners:
                continue
            fold.owners[key] = session_id
            fold.key_hashes.add(_hash_key(key))
            _charge(state, row, fold)
        fold.sessions[session_id] = state
        fold.order.append(session_id)
    return fold


def _advance_fold(fold: _Fold, found: list[_Found], retitled: set[str]) -> _Fold | None:
    """Fold only the replies appended since the last read; return ``None`` when a full fold is needed.

    A full fold is needed when a session is gone, changed its start, or lost replies; when an
    appended reply belongs to a session that began later (so the earliest holder changes); or when
    the time zone moved the local days.
    """
    ordered = sorted(found, key=lambda item: (item[0], item[1]))
    order = [item[1] for item in ordered]
    position = {session_id: number for number, session_id in enumerate(order)}
    for began, session_id, _path, _read, _updated in ordered:
        state = fold.sessions.get(session_id)
        if state is not None and state.started != began:
            return None
    if any(session_id not in position for session_id in fold.sessions):
        return None
    plans: list[tuple[datetime, str, Path, _File, datetime, tuple[Row, ...]]] = []
    for began, session_id, path, read, updated in ordered:
        state = fold.sessions.get(session_id)
        if state is None:
            appended = read.rows
        elif read.rows is state.rows:
            appended = ()
        else:
            done = len(state.rows)
            if len(read.rows) < done or read.rows[:done] != state.rows:
                return None
            appended = read.rows[done:]
        here = position[session_id]
        for row in appended:
            key = _key_of(row)
            owner = fold.owners.get(key)
            if owner is not None and owner != session_id and position[owner] > here:
                return None
        plans.append((began, session_id, path, read, updated, appended))
    # Everything checked: only now change the cached fold, so a refused advance leaves it as it was.
    for began, session_id, path, read, updated, appended in plans:
        state = fold.sessions.get(session_id)
        if state is None:
            state = _SessionFold(
                began, updated, _title_of(path.parent), read.entries, (), offset=read.offset, replies=len(read.rows)
            )
            fold.sessions[session_id] = state
        elif session_id in retitled:
            state.title = _title_of(path.parent)
        for row in appended:
            key = _key_of(row)
            if key in fold.owners:
                continue
            fold.owners[key] = session_id
            fold.key_hashes.add(_hash_key(key))
            _charge(state, row, fold)
        state.rows = read.rows
        state.entries = read.entries
        state.updated = updated
        state.offset = read.offset
        state.replies = len(read.rows)
    fold.order = order
    return fold


def _advance_lazy_fold(
    fold: _Fold,
    found: list[_Found],
    previous_rows: dict[str, tuple[Row, ...]],
    retitled: set[str],
    tz: str,
) -> _Fold | None:
    """Add to a restored fold without opening the cache files of unchanged sessions.

    Returns ``None`` when the change needs the full path; a new reply whose key was seen before
    (a copy that could change who owns it), a gone session, changed history, or a moved time zone
    falls back to folding every session again.
    """
    if fold.tz != tz:
        return None
    current = {item[1]: item for item in found}
    if not set(fold.sessions) <= set(current):
        return None
    appended: dict[str, tuple[Row, ...]] = {}
    new_hashes: set[int] = set()
    for began, session_id, _path, read, _updated in found:
        state = fold.sessions.get(session_id)
        if state is None:
            if not read.rows_loaded:
                return None
            added = read.rows
        else:
            if state.started != began:
                return None
            if not read.rows_loaded:
                if read.offset != state.offset or read.replies != state.replies or read.entries != state.entries:
                    return None
                added = ()
            else:
                old_rows = previous_rows.get(session_id)
                if old_rows is None:
                    if read.offset == state.offset and read.replies == state.replies and read.entries == state.entries:
                        added = ()
                    else:
                        return None
                else:
                    if len(read.rows) < len(old_rows) or read.rows[: len(old_rows)] != old_rows:
                        return None
                    added = read.rows[len(old_rows) :]
        for row in added:
            key_hash = _hash_key(_key_of(row))
            if key_hash in fold.key_hashes or key_hash in new_hashes:
                return None
            new_hashes.add(key_hash)
        appended[session_id] = added
    for began, session_id, path, read, updated in found:
        state = fold.sessions.get(session_id)
        if state is None:
            state = _SessionFold(
                began, updated, _title_of(path.parent), read.entries, (), offset=read.offset, replies=read.replies
            )
            fold.sessions[session_id] = state
        else:
            if session_id in retitled:
                state.title = _title_of(path.parent)
            state.entries = read.entries
            state.offset = read.offset
            state.replies = read.replies
        state.updated = updated
        for row in appended.get(session_id, ()):
            _charge(state, row, fold)
            fold.key_hashes.add(_hash_key(_key_of(row)))
    fold.order = sorted(fold.sessions, key=lambda session_id: (fold.sessions[session_id].started, session_id))
    return fold


def _assemble(fold: _Fold) -> Ledger:
    """Return a fresh ledger from the folded sessions, copying the tallies the cache will keep changing."""
    ledger = Ledger()
    for session_id in fold.order:
        state = fold.sessions[session_id]
        ledger.total.add(state.tally)
        for name, tally in state.model_tallies.items():
            ledger.models.setdefault(name, Tally()).add(tally)
        session_tally = Tally()
        session_tally.add(state.tally)
        session_days: dict[date, Tally] = {}
        for day, day_tally in state.days.items():
            ledger.days.setdefault(day, Tally()).add(day_tally)
            copied = Tally()
            copied.add(day_tally)
            session_days[day] = copied
        session_day_models: dict[date, dict[str, Tally]] = {}
        for day, model_map in state.day_models.items():
            target = ledger.day_models.setdefault(day, {})
            copied_models: dict[str, Tally] = {}
            for name, model_tally in model_map.items():
                target.setdefault(name, Tally()).add(model_tally)
                copied = Tally()
                copied.add(model_tally)
                copied_models[name] = copied
            session_day_models[day] = copied_models
        for day, hours in state.day_hours.items():
            target_hours = ledger.day_hours.setdefault(day, {})
            for hour, tokens in hours.items():
                target_hours[hour] = target_hours.get(hour, 0) + tokens
        ledger.sessions.append(
            SessionUsage(
                session_id,
                state.title,
                state.started,
                state.updated,
                session_tally,
                tuple(state.models),
                state.entries,
                days=session_days,
                day_models=session_day_models,
            )
        )
    # The list answers "what was I working on", so it is ordered by the last change, not by the first word.
    ledger.sessions.sort(key=lambda row: (row.updated, row.started, row.session_id), reverse=True)
    return ledger


def _stats_of(row: SessionUsage) -> SessionStats:
    """Return the totals of one session's row of the ledger."""
    tally = row.tally
    return SessionStats(
        row.session_id,
        row.entries,
        tally.requests,
        tally.input_tokens,
        tally.output_tokens,
        tally.cache_read_tokens,
        tally.reasoning_tokens,
        tally.cache_reported,
        tally.timed_output_tokens,
        tally.timed_duration_ns,
    )


def _write_json(path: Path, payload: dict[str, object]) -> bool:
    """Write a cache file whole and atomically; return whether it was written."""
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    replaced = False
    try:
        with temporary.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
        os.replace(temporary, path)
        replaced = True
    except OSError:
        return False
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                temporary.unlink()
    return True


def _tz_key() -> str:
    """Return a fingerprint of the current local time zone for cached day buckets."""
    now = datetime.now().astimezone()
    return f"{os.environ.get('TZ', '')}|{time.tzname}|{time.timezone}|{time.altzone}|{now.utcoffset()}"


def _tally_to_list(tally: Tally) -> list[int]:
    return [
        tally.requests,
        tally.input_tokens,
        tally.output_tokens,
        tally.cache_read_tokens,
        tally.reasoning_tokens,
        int(tally.cache_reported),
        tally.cache_write_tokens,
        tally.duration_ns,
        tally.reasoning_duration_ns,
        tally.timed_output_tokens,
        tally.timed_duration_ns,
        tally.ttft_ns_sum,
        tally.ttft_count,
    ]


def _tally_from_list(raw: object) -> Tally | None:
    if not isinstance(raw, list) or len(raw) != 13:
        return None
    if not all(_whole(number) and number >= 0 for number in raw):
        return None
    (
        requests,
        sent,
        received,
        cache,
        reasoning,
        reported,
        cache_write,
        dur,
        r_dur,
        t_out,
        t_dur,
        ttft_sum,
        ttft_n,
    ) = raw
    if reported not in (0, 1):
        return None
    return Tally(
        requests,
        sent,
        received,
        cache,
        reasoning,
        bool(reported),
        cache_write,
        dur,
        r_dur,
        t_out,
        t_dur,
        ttft_sum,
        ttft_n,
    )


def _day_tallies_from_index(raw: object) -> dict[date, Tally] | None:
    """Parse a ``day -> tally`` map stored in the global index, or ``None`` when malformed."""
    if not isinstance(raw, dict):
        return None
    found: dict[date, Tally] = {}
    for day_str, raw_tally in raw.items():
        if not isinstance(day_str, str):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        tally = _tally_from_list(raw_tally)
        if tally is None:
            return None
        found[day] = tally
    return found


def _day_model_tallies_from_index(raw: object) -> dict[date, dict[str, Tally]] | None:
    """Parse a ``day -> model -> tally`` map stored in the global index, or ``None`` when malformed."""
    if not isinstance(raw, dict):
        return None
    found: dict[date, dict[str, Tally]] = {}
    for day_str, model_map in raw.items():
        if not isinstance(day_str, str) or not isinstance(model_map, dict):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        parsed: dict[str, Tally] = {}
        for name, raw_tally in model_map.items():
            if not isinstance(name, str):
                return None
            tally = _tally_from_list(raw_tally)
            if tally is None:
                return None
            parsed[name] = tally
        found[day] = parsed
    return found


def _day_hours_from_index(raw: object) -> dict[date, dict[int, int]] | None:
    """Parse a ``day -> hour -> tokens`` map from the fold cache, or ``None`` when malformed."""
    if not isinstance(raw, dict):
        return None
    found: dict[date, dict[int, int]] = {}
    for day_str, hour_map in raw.items():
        if not isinstance(day_str, str) or not isinstance(hour_map, dict):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        parsed: dict[int, int] = {}
        for hour_str, tokens in hour_map.items():
            if not isinstance(hour_str, str) or not _whole(tokens) or tokens < 0:
                return None
            try:
                hour = int(hour_str)
            except ValueError:
                return None
            if not 0 <= hour <= 23:
                return None
            parsed[hour] = tokens
        found[day] = parsed
    return found


def _fold_session_from_index(raw: object) -> _SessionFold | None:
    """Parse one session's folded totals from the fold cache, or ``None`` when malformed."""
    if not isinstance(raw, dict):
        return None
    started = parse_time(raw.get("started"))
    updated = parse_time(raw.get("updated"))
    if "title" not in raw:
        return None
    title = raw["title"]
    entries = raw.get("entries")
    offset = raw.get("offset")
    replies = raw.get("replies")
    if started is None or updated is None or not (title is None or isinstance(title, str)):
        return None
    if (
        not isinstance(entries, int)
        or isinstance(entries, bool)
        or entries < 0
        or not isinstance(offset, int)
        or isinstance(offset, bool)
        or offset < 0
        or not isinstance(replies, int)
        or isinstance(replies, bool)
        or replies < 0
    ):
        return None
    tally = _tally_from_list(raw.get("tally"))
    models = raw.get("models")
    raw_model_tallies = raw.get("model_tallies")
    if (
        tally is None
        or not isinstance(models, list)
        or not all(isinstance(name, str) for name in models)
        or len(models) != len(set(models))
        or not isinstance(raw_model_tallies, dict)
    ):
        return None
    model_tallies: dict[str, Tally] = {}
    for name, raw_tally in raw_model_tallies.items():
        if not isinstance(name, str):
            return None
        parsed_tally = _tally_from_list(raw_tally)
        if parsed_tally is None:
            return None
        model_tallies[name] = parsed_tally
    if set(models) != set(model_tallies):
        return None
    days = _day_tallies_from_index(raw.get("days"))
    day_models = _day_model_tallies_from_index(raw.get("day_models"))
    day_hours = _day_hours_from_index(raw.get("day_hours"))
    if days is None or day_models is None or day_hours is None:
        return None
    return _SessionFold(
        started,
        updated,
        title,
        entries,
        (),
        offset=offset,
        replies=replies,
        tally=tally,
        models={name: None for name in models},
        model_tallies=model_tallies,
        days=days,
        day_models=day_models,
        day_hours=day_hours,
    )


def _folder_stamps(folder: Path) -> dict[str, tuple[int, int, int, int]]:
    """Return ``session_id -> (size, mtime_ns, metadata_mtime_ns, metadata_size)`` for every valid session."""
    stamps: dict[str, tuple[int, int, int, int]] = {}
    try:
        paths = sorted(folder.glob(f"*/{STORE_FILE}"))
    except OSError:
        return stamps
    for path in paths:
        session_id = path.parent.name
        if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        try:
            meta_stat = (path.parent / SESSION_METADATA_FILE).stat()
            meta_mtime_ns, meta_size = meta_stat.st_mtime_ns, meta_stat.st_size
        except OSError:
            meta_mtime_ns, meta_size = 0, 0
        stamps[session_id] = (stat.st_size, stat.st_mtime_ns, meta_mtime_ns, meta_size)
    return stamps


@dataclass(frozen=True, slots=True)
class _CachedWorkspace:
    """One workspace folder's cached ledger and the file stamps that validate it."""

    owner: str
    stamps: dict[str, tuple[int, int, int, int]]
    ledger: Ledger


def _cached_workspace_from_index(item: object) -> _CachedWorkspace | None:
    if not isinstance(item, dict):
        return None
    owner = item.get("owner")
    raw_stamps = item.get("stamps")
    raw_total = item.get("total")
    raw_models = item.get("models")
    raw_days = item.get("days")
    raw_day_models = item.get("day_models")
    raw_day_hours = item.get("day_hours")
    raw_sessions = item.get("sessions")
    if (
        not isinstance(owner, str)
        or not owner
        or not isinstance(raw_stamps, dict)
        or not isinstance(raw_models, dict)
        or not isinstance(raw_days, dict)
        or not isinstance(raw_day_models, dict)
        or not isinstance(raw_day_hours, dict)
        or not isinstance(raw_sessions, list)
    ):
        return None
    total = _tally_from_list(raw_total)
    if total is None:
        return None
    stamps: dict[str, tuple[int, int, int, int]] = {}
    for session_id, stamp in raw_stamps.items():
        if (
            not isinstance(session_id, str)
            or not isinstance(stamp, list)
            or len(stamp) != 4
            or not all(_whole(n) and n >= 0 for n in stamp)
        ):
            return None
        stamps[session_id] = (stamp[0], stamp[1], stamp[2], stamp[3])
    models: dict[str, Tally] = {}
    for name, raw_tally in raw_models.items():
        if not isinstance(name, str):
            return None
        parsed_tally = _tally_from_list(raw_tally)
        if parsed_tally is None:
            return None
        models[name] = parsed_tally
    days: dict[date, Tally] = {}
    for day_str, raw_tally in raw_days.items():
        if not isinstance(day_str, str):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        parsed_tally = _tally_from_list(raw_tally)
        if parsed_tally is None:
            return None
        days[day] = parsed_tally
    day_models: dict[date, dict[str, Tally]] = {}
    for day_str, model_map in raw_day_models.items():
        if not isinstance(day_str, str) or not isinstance(model_map, dict):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        parsed_map: dict[str, Tally] = {}
        for m_name, raw_tally in model_map.items():
            if not isinstance(m_name, str):
                return None
            parsed_tally = _tally_from_list(raw_tally)
            if parsed_tally is None:
                return None
            parsed_map[m_name] = parsed_tally
        day_models[day] = parsed_map
    day_hours: dict[date, dict[int, int]] = {}
    for day_str, hour_map in raw_day_hours.items():
        if not isinstance(day_str, str) or not isinstance(hour_map, dict):
            return None
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            return None
        parsed_hours: dict[int, int] = {}
        for h_str, tokens in hour_map.items():
            if not isinstance(h_str, str) or not _whole(tokens) or tokens < 0:
                return None
            try:
                hour = int(h_str)
            except ValueError:
                return None
            if not 0 <= hour <= 23:
                return None
            parsed_hours[hour] = tokens
        day_hours[day] = parsed_hours
    sessions: list[SessionUsage] = []
    for entry in raw_sessions:
        if not isinstance(entry, list) or len(entry) != 9:
            return None
        session_id, title, started_raw, updated_raw, entries_count, model_names, tally_raw, days_raw, day_models_raw = (
            entry
        )
        if not isinstance(session_id, str) or not (title is None or isinstance(title, str)):
            return None
        if not _whole(entries_count) or entries_count < 0:
            return None
        if not isinstance(model_names, list) or not all(isinstance(m, str) for m in model_names):
            return None
        started = parse_time(started_raw)
        updated = parse_time(updated_raw)
        row_tally = _tally_from_list(tally_raw)
        session_days = _day_tallies_from_index(days_raw)
        session_day_models = _day_model_tallies_from_index(day_models_raw)
        if started is None or updated is None or row_tally is None:
            return None
        if session_days is None or session_day_models is None:
            return None
        sessions.append(
            SessionUsage(
                session_id=session_id,
                title=title,
                started=started,
                updated=updated,
                tally=row_tally,
                models=tuple(model_names),
                entries=entries_count,
                days=session_days,
                day_models=session_day_models,
            )
        )
    return _CachedWorkspace(
        owner=owner,
        stamps=stamps,
        ledger=Ledger(
            sessions=sessions,
            models=models,
            days=days,
            total=total,
            day_models=day_models,
            day_hours=day_hours,
        ),
    )


def _cached_workspace_to_index(entry: _CachedWorkspace) -> dict[str, object]:
    ledger = entry.ledger
    return {
        "owner": entry.owner,
        "stamps": {sid: [stamp[0], stamp[1], stamp[2], stamp[3]] for sid, stamp in entry.stamps.items()},
        "total": _tally_to_list(ledger.total),
        "models": {name: _tally_to_list(tally) for name, tally in ledger.models.items()},
        "days": {day.isoformat(): _tally_to_list(tally) for day, tally in ledger.days.items()},
        "day_models": {
            day.isoformat(): {name: _tally_to_list(tally) for name, tally in m_map.items()}
            for day, m_map in ledger.day_models.items()
        },
        "day_hours": {
            day.isoformat(): {str(hour): tokens for hour, tokens in h_map.items()}
            for day, h_map in ledger.day_hours.items()
        },
        "sessions": [
            [
                row.session_id,
                row.title,
                row.started.isoformat(),
                row.updated.isoformat(),
                row.entries,
                list(row.models),
                _tally_to_list(row.tally),
                {day.isoformat(): _tally_to_list(tally) for day, tally in row.days.items()},
                {
                    day.isoformat(): {name: _tally_to_list(tally) for name, tally in m_map.items()}
                    for day, m_map in row.day_models.items()
                },
            ]
            for row in ledger.sessions
        ],
    }


class GlobalLedgerReader:
    """Reads usage aggregated across every owned workspace under the store root.

    Uses a root-level cache (``global_usage.json``) keyed by each workspace's session file sizes and
    modification times. Unchanged workspaces are answered from the cache with only ``stat`` calls;
    a changed workspace is refreshed incrementally through its own :class:`LedgerReader` and
    ``usage.json``. Folders without a ``workspace.txt`` owner note are ignored, and workspaces with
    no recorded replies are omitted from the returned :class:`GlobalLedger`.
    """

    def __init__(self, root: str | Path, *, index: bool = True, readers: Iterable[LedgerReader] = ()) -> None:
        self.root = Path(root).expanduser()
        self.index_path = self.root / GLOBAL_INDEX_FILE
        self._use_index = index
        self._lock = threading.Lock()
        self._share_lock = threading.Lock()
        self._workspaces: dict[str, _CachedWorkspace] = {}
        #: Readers by folder name; one the caller already keeps (see :meth:`share`) is used here too, so a
        #: command that opens both the workspace and the global ledger reads and folds the current workspace once.
        self._readers: dict[str, LedgerReader] = {}
        self._shared: set[str] = set()
        for reader in readers:
            self.share(reader)
        self._tz: str | None = None
        self._loaded = False

    def share(self, reader: LedgerReader) -> None:
        """Use ``reader`` for its workspace folder here too, when it belongs to this store root."""
        if reader.directory.parent != self.root:
            return
        with self._share_lock:
            name = reader.directory.name
            self._readers[name] = reader
            self._shared.add(name)

    def read(self) -> GlobalLedger:
        """Return the aggregated ledger across all owned workspaces right now."""
        with self._lock:
            return self._read_locked()

    def _read_locked(self) -> GlobalLedger:
        if not self.root.is_dir():
            return GlobalLedger()
        tz = _tz_key()
        tz_changed = self._tz is not None and self._tz != tz
        index_dirty = False
        if not self._loaded:
            self._loaded = True
            if self._use_index:
                self._workspaces, loaded_tz, index_dirty = self._load_index(tz)
                tz_changed = loaded_tz != tz
        elif tz_changed:
            self._workspaces = {}
        self._tz = tz

        kept: dict[str, _CachedWorkspace] = {}
        changed = tz_changed or index_dirty
        for folder in workspace_folders(self.root):
            owner = workspace_owner(folder)
            if owner is None:
                continue
            stamps = _folder_stamps(folder)
            cached = self._workspaces.get(folder.name)
            if cached is not None and cached.owner == owner and cached.stamps == stamps:
                kept[folder.name] = cached
                continue
            with self._share_lock:
                reader = self._readers.get(folder.name)
            if reader is None:
                made = LedgerReader.at(folder, index=self._use_index)
                with self._share_lock:
                    reader = self._readers.setdefault(folder.name, made)
            ledger = reader.read()
            kept[folder.name] = _CachedWorkspace(owner=owner, stamps=stamps, ledger=ledger)
            changed = True

        changed = changed or kept.keys() != self._workspaces.keys()
        self._workspaces = kept
        with self._share_lock:
            for stale in set(self._readers) - set(kept) - self._shared:
                del self._readers[stale]
        if changed and self._use_index:
            if kept:
                self._save_index(tz, kept)
            elif self.index_path.exists():
                try:
                    self.index_path.unlink()
                except OSError:
                    pass
        return _fold_global(kept)

    def _load_index(self, expected_tz: str) -> tuple[dict[str, _CachedWorkspace], str | None, bool]:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}, None, False
        if not isinstance(data, dict) or data.get("version") != GLOBAL_INDEX_VERSION:
            return {}, None, True
        saved_tz = data.get("tz")
        if not isinstance(saved_tz, str) or saved_tz != expected_tz:
            return {}, saved_tz if isinstance(saved_tz, str) else None, True
        raw_workspaces = data.get("workspaces")
        if not isinstance(raw_workspaces, dict):
            return {}, saved_tz, True
        found: dict[str, _CachedWorkspace] = {}
        dirty = False
        for folder_name, item in raw_workspaces.items():
            if not isinstance(folder_name, str):
                dirty = True
                continue
            entry = _cached_workspace_from_index(item)
            if entry is not None:
                found[folder_name] = entry
            else:
                dirty = True
        return found, saved_tz, dirty

    def _save_index(self, tz: str, entries: dict[str, _CachedWorkspace]) -> None:
        payload: dict[str, object] = {
            "version": GLOBAL_INDEX_VERSION,
            "tz": tz,
            "workspaces": {name: _cached_workspace_to_index(entry) for name, entry in entries.items()},
        }
        _write_json(self.index_path, payload)


def _copy_session_usage(row: SessionUsage, workspace: str) -> SessionUsage:
    """Return a row tagged with its workspace whose tallies do not alias the cached workspace ledger."""
    tally = Tally()
    tally.add(row.tally)
    days: dict[date, Tally] = {}
    for day, day_tally in row.days.items():
        copied = Tally()
        copied.add(day_tally)
        days[day] = copied
    day_models: dict[date, dict[str, Tally]] = {}
    for day, model_map in row.day_models.items():
        copied_models: dict[str, Tally] = {}
        for name, model_tally in model_map.items():
            copied = Tally()
            copied.add(model_tally)
            copied_models[name] = copied
        day_models[day] = copied_models
    return SessionUsage(
        row.session_id,
        row.title,
        row.started,
        row.updated,
        tally,
        row.models,
        row.entries,
        workspace=workspace,
        days=days,
        day_models=day_models,
    )


def _fold_global(entries: dict[str, _CachedWorkspace]) -> GlobalLedger:
    """Fold per-workspace ledgers into one global ledger, omitting zero-request workspaces."""
    result = GlobalLedger()
    by_owner: dict[
        str,
        tuple[
            str,
            list[SessionUsage],
            dict[str, Tally],
            dict[date, Tally],
            dict[date, dict[str, Tally]],
            dict[date, dict[int, int]],
            Tally,
        ],
    ] = {}
    for folder_name, cached in sorted(entries.items()):
        ledger = cached.ledger
        if ledger.total.requests == 0:
            continue
        owner = cached.owner
        bucket = by_owner.get(owner)
        if bucket is None:
            bucket = (folder_name, [], {}, {}, {}, {}, Tally())
            by_owner[owner] = bucket
        _, ws_sessions, ws_models, ws_days, ws_day_models, ws_day_hours, ws_total = bucket
        ws_total.add(ledger.total)
        result.total.add(ledger.total)
        for name, tally in ledger.models.items():
            ws_models.setdefault(name, Tally()).add(tally)
            result.models.setdefault(name, Tally()).add(tally)
        for day, tally in ledger.days.items():
            ws_days.setdefault(day, Tally()).add(tally)
            result.days.setdefault(day, Tally()).add(tally)
            result.day_workspaces.setdefault(day, {}).setdefault(owner, Tally()).add(tally)
        for day, m_map in ledger.day_models.items():
            target_ws_m = ws_day_models.setdefault(day, {})
            target_global_m = result.day_models.setdefault(day, {})
            for name, tally in m_map.items():
                target_ws_m.setdefault(name, Tally()).add(tally)
                target_global_m.setdefault(name, Tally()).add(tally)
        for day, h_map in ledger.day_hours.items():
            target_ws_h = ws_day_hours.setdefault(day, {})
            target_global_h = result.day_hours.setdefault(day, {})
            for hour, tokens in h_map.items():
                target_ws_h[hour] = target_ws_h.get(hour, 0) + tokens
                target_global_h[hour] = target_global_h.get(hour, 0) + tokens
        for row in ledger.sessions:
            tagged = _copy_session_usage(row, owner)
            ws_sessions.append(tagged)
            result.sessions.append(tagged)

    for owner, (
        folder_name,
        ws_sessions,
        ws_models,
        ws_days,
        ws_day_models,
        ws_day_hours,
        ws_total,
    ) in by_owner.items():
        started = min((row.started for row in ws_sessions), default=None)
        updated = max((row.updated for row in ws_sessions), default=None)
        ordered_models = tuple(
            name for name, _ in sorted(ws_models.items(), key=lambda pair: (-pair[1].total, pair[0]))
        )
        result.workspaces.append(
            WorkspaceEntry(
                workspace=owner,
                folder=folder_name,
                sessions=len(ws_sessions),
                started=started,
                updated=updated,
                tally=ws_total,
                models=ordered_models,
                model_tallies=ws_models,
                days=ws_days,
                day_models=ws_day_models,
                day_hours=ws_day_hours,
            )
        )
    result.workspaces.sort(key=lambda entry: (-entry.tally.total, entry.workspace))
    result.sessions.sort(key=lambda row: (row.updated, row.started, row.session_id), reverse=True)
    return result
