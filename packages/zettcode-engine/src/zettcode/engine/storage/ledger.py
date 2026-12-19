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
``usage.json`` beside the session folders. A conversation file is append-only, so the index
records, for each one, how far it was read and a fingerprint of the bytes at its start and just
before that point; the next read checks the fingerprints and reads only what came after. A file
that no longer matches (replaced, or edited in the part already read) is read again from the
beginning, and a damaged, foreign, or older index is ignored whole. The index is never the
truth, only a way to avoid re-reading it: deleting it costs one slow read, and it is written
best-effort, so a read-only store or two processes writing at once cost nothing but a re-read.
A rewrite that keeps both fingerprinted ends is not noticed; nothing in this program makes one.

**Entries.** The same pass counts a session's message records (the system prompt, each user message,
each reply and each tool result is one), which is what the sessions panel shows as its size. A line is
recognised by its ``"kind": "message"`` field without being parsed, so counting costs a substring search.

**The summary.** ``usage.json`` keeps every reply of every session, so it grows with the work. The sessions
panel needs a handful of totals for each of twenty sessions, so :meth:`LedgerReader.stats` keeps those in a
second, small file, ``sessions.json``, next to it: for each session the size and modification time of its
conversation file, and the totals found at that size. A session whose file still has that size and time is
answered from the summary alone, without opening ``usage.json`` or a conversation; any other is answered by the
ordinary incremental read, which then rewrites the summary. It is a cache like the index and is treated the
same way: damaged, foreign or older files are ignored whole, and writing it is best-effort.
"""

from __future__ import annotations

import json
import os
import threading
import time
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import BinaryIO

from zett_agent.model import FIRST_CHUNK_LIMIT

from .layout import find_workspace, workspace_folders, workspace_owner
from .metadata import SESSION_METADATA_FILE
from .records import SAFE_SESSION_ID, STORE_FILE

#: The model a reply is filed under when its message does not say.
UNKNOWN_MODEL = "unknown"

#: The index, in the workspace's folder beside the session folders (which is where
#: ``metadata.jsonl`` already sits, so a session listing never mistakes it for a session).
INDEX_FILE = "usage.json"

#: Bumped when the index's shape changes; an index of another version is ignored. The fingerprint's width is part
#: of the shape: a stored tail that was taken over other bytes never matches, and re-reading the file is the whole cost.
INDEX_VERSION = 4

#: The per-session totals the sessions panel reads, beside the index, and the version of its shape.
SUMMARY_FILE = "sessions.json"
SUMMARY_VERSION = 2

#: The root-level cache of every workspace's aggregated usage, beside the workspace folders.
GLOBAL_INDEX_FILE = "global_usage.json"
GLOBAL_INDEX_VERSION = 3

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


def _row_of(line: str) -> Row | None:
    """Return the reply a stored line records, or ``None`` when it records none."""
    # Most lines carry no usage; this keeps them from being parsed at all. A serializer that
    # leaves out the space after the colon is read the same.
    if '"usage":' not in line or '"usage": null' in line or '"usage":null' in line:
        return None
    try:
        record = json.loads(line)
    except ValueError:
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


def _key_of(row: Row) -> tuple[str, str, str, int, int, int]:
    """Return what identifies a reply across sessions: a copy of it has the same key."""
    return (row[0], row[1], row[3], row[4], row[5], row[6])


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


def _fingerprint(handle: BinaryIO, start: int, end: int) -> int:
    """Return a checksum of the bytes from ``start`` to ``end``, clipped to the file's start."""
    start = max(0, start)
    handle.seek(start)
    return zlib.crc32(handle.read(max(0, end - start)))


def _header_of(first: bytes) -> tuple[str | None, bool]:
    """Return when a session began, as stored, and whether it is one the reader had."""
    try:
        header = json.loads(first.decode("utf-8", errors="replace"))
    except ValueError:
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
            else:
                handle.seek(0)
                first = handle.readline()
                # A header with no newline yet is a session still being born: read nothing of it.
                offset = len(first) if first.endswith(b"\n") else 0
                started, counted = _header_of(first)
                rows = []
                entries = 0
            if counted and offset:
                handle.seek(offset)
                for raw in handle:
                    # A line without its newline is still being written: leave it for next time.
                    if not raw.endswith(b"\n"):
                        break
                    offset += len(raw)
                    if any(mark in raw for mark in MESSAGE_MARKS):
                        entries += 1
                    row = _row_of(raw.decode("utf-8", errors="replace"))
                    if row is not None:
                        rows.append(row)
            tail = _fingerprint(handle, offset - TAIL_BYTES, offset)
    except OSError:
        return None
    return _File(stat.st_size, stat.st_mtime_ns, offset, head, tail, started, counted, tuple(rows), entries)


def _title_of(folder: Path) -> str | None:
    """Return the title a session's metadata file holds, if there is one."""
    try:
        data = json.loads((folder / SESSION_METADATA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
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


def _file_from_index(item: object) -> _File | None:
    """Rebuild one file's entry from the index, or ``None`` when it is not a well-formed one."""
    if not isinstance(item, dict):
        return None
    try:
        size, mtime_ns, offset, head, tail = (item[name] for name in ("size", "mtime_ns", "offset", "head", "tail"))
        started, counted = item["started"], item["counted"]
        entries = item["entries"]
        if not all(_whole(number) for number in (size, mtime_ns, offset, head, tail, entries)) or entries < 0:
            return None
        if not isinstance(counted, bool) or not (started is None or isinstance(started, str)):
            return None
        rows = tuple(_row_from_index(row) for row in item["rows"])
    except (KeyError, TypeError, ValueError):
        return None
    return _File(size, mtime_ns, offset, head, tail, started, counted, rows, entries)


class LedgerReader:
    """Reads a workspace's ledger, reading as little as it can.

    Two things are remembered. In memory, each file's result is kept while its size and
    modification time are as they were, so opening ``/usage`` again a minute later reads the
    session being worked in and nothing else. On disk, the index (see the module's notes) lets a
    program that has just started pick up where the last one stopped, and lets a file that has
    grown be read from where it was last read instead of from its first byte.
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
        self.summary_path = self.directory / SUMMARY_FILE
        self._use_index = index
        self._files: dict[str, _File] = {}
        self._loaded = False

    def read(self) -> Ledger:
        """Return the ledger of every session the workspace holds right now."""
        if not self._loaded:
            self._loaded = True
            if self._use_index:
                self._files = self._load_index()
        found: list[tuple[datetime, str, Path, _File]] = []
        kept: dict[str, _File] = {}
        changed = False
        for path in sorted(self.directory.glob(f"*/{STORE_FILE}")):
            session_id = path.parent.name
            if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
                continue
            cached = self._files.get(session_id)
            try:
                stat = path.stat()
            except OSError:
                continue
            if cached is not None and cached.size == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
                read: _File | None = cached
            else:
                read = _scan(path, cached)
                changed = True
            if read is None:
                continue
            kept[session_id] = read
            if read.counted:
                began = parse_time(read.started) or datetime.fromtimestamp(0, tz=timezone.utc)
                found.append((began, session_id, path, read))
        # A session folder deleted since the last read is forgotten with it.
        changed = changed or kept.keys() != self._files.keys()
        self._files = kept
        if changed and self._use_index and kept:
            self._save_index(kept)
        return _fold(found)

    # -- the index ------------------------------------------------------------
    def _load_index(self) -> dict[str, _File]:
        """Return the files the index on disk describes, or none when it cannot be trusted."""
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
            return {}
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        files: dict[str, _File] = {}
        for session_id, item in sessions.items():
            entry = _file_from_index(item)
            if entry is not None:
                files[session_id] = entry
        return files

    def _save_index(self, files: dict[str, _File]) -> None:
        """Write the index whole and atomically; a store that cannot be written is left alone."""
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
                    "rows": [list(row) for row in item.rows],
                }
                for session_id, item in files.items()
            },
        }
        self._write(self.index_path, payload)

    def _write(self, path: Path, payload: dict[str, object]) -> None:
        """Write a cache file whole and atomically; a store that cannot be written is left alone."""
        _write_json(path, payload)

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
        ledger = self.read()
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
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != SUMMARY_VERSION:
            return {}
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        found: dict[str, tuple[tuple[int, int], SessionStats]] = {}
        for session_id, item in sessions.items():
            if not isinstance(session_id, str) or not isinstance(item, list) or len(item) != 9:
                continue
            if not all(_whole(number) and number >= 0 for number in item):
                continue
            size, mtime_ns, *counters = item
            entries, requests, sent, received, cache, reasoning, reported = counters
            if reported not in (0, 1):
                continue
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
                ]
                for session_id, (stamp, stats) in fresh.items()
            },
        }
        self._write(self.summary_path, payload)


def _fold(found: Iterable[tuple[datetime, str, Path, _File]]) -> Ledger:
    """Fold sessions, oldest first, into a ledger that charges each reply once."""
    ledger = Ledger()
    seen: set[tuple[str, str, str, int, int, int]] = set()
    buckets: dict[int, tuple[date, int]] = {}
    for started, session_id, path, read in sorted(found, key=lambda item: (item[0], item[1])):
        tally = Tally()
        models: dict[str, None] = {}
        session_days: dict[date, Tally] = {}
        session_day_models: dict[date, dict[str, Tally]] = {}
        for row in read.rows:
            key = _key_of(row)
            if key in seen:
                continue
            seen.add(key)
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
            tally.add(reply)
            ledger.models.setdefault(row[3], Tally()).add(reply)
            bucket = row[2] // BUCKET_SECONDS
            if bucket not in buckets:
                local_dt = datetime.fromtimestamp(bucket * BUCKET_SECONDS, tz=timezone.utc).astimezone()
                buckets[bucket] = (local_dt.date(), local_dt.hour)
            day, hour = buckets[bucket]
            ledger.days.setdefault(day, Tally()).add(reply)
            ledger.day_models.setdefault(day, {}).setdefault(row[3], Tally()).add(reply)
            session_days.setdefault(day, Tally()).add(reply)
            session_day_models.setdefault(day, {}).setdefault(row[3], Tally()).add(reply)
            hour_map = ledger.day_hours.setdefault(day, {})
            hour_map[hour] = hour_map.get(hour, 0) + reply.total
            models[row[3]] = None
        ledger.total.add(tally)
        try:
            updated = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            updated = started
        title = _title_of(path.parent)
        ledger.sessions.append(
            SessionUsage(
                session_id,
                title,
                started,
                updated,
                tally,
                tuple(models),
                read.entries,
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
    )


def _write_json(path: Path, payload: dict[str, object]) -> None:
    """Write a cache file whole and atomically; a store that cannot be written is left alone."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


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


def _folder_stamps(folder: Path) -> dict[str, tuple[int, int, int]]:
    """Return ``session_id -> (size, mtime_ns, metadata_mtime_ns)`` for every valid session in ``folder``."""
    stamps: dict[str, tuple[int, int, int]] = {}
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
            meta_mtime_ns = (path.parent / SESSION_METADATA_FILE).stat().st_mtime_ns
        except OSError:
            meta_mtime_ns = 0
        stamps[session_id] = (stat.st_size, stat.st_mtime_ns, meta_mtime_ns)
    return stamps


@dataclass(frozen=True, slots=True)
class _CachedWorkspace:
    """One workspace folder's cached ledger and the file stamps that validate it."""

    owner: str
    stamps: dict[str, tuple[int, int, int]]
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
    stamps: dict[str, tuple[int, int, int]] = {}
    for session_id, stamp in raw_stamps.items():
        if (
            not isinstance(session_id, str)
            or not isinstance(stamp, list)
            or len(stamp) != 3
            or not all(_whole(n) and n >= 0 for n in stamp)
        ):
            return None
        stamps[session_id] = (stamp[0], stamp[1], stamp[2])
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
        "stamps": {sid: [stamp[0], stamp[1], stamp[2]] for sid, stamp in entry.stamps.items()},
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

    def __init__(self, root: str | Path, *, index: bool = True) -> None:
        self.root = Path(root).expanduser()
        self.index_path = self.root / GLOBAL_INDEX_FILE
        self._use_index = index
        self._lock = threading.Lock()
        self._workspaces: dict[str, _CachedWorkspace] = {}
        self._readers: dict[str, LedgerReader] = {}
        self._tz: str | None = None
        self._loaded = False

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
            reader = self._readers.get(folder.name)
            if reader is None:
                reader = LedgerReader.at(folder, index=self._use_index)
                self._readers[folder.name] = reader
            ledger = reader.read()
            kept[folder.name] = _CachedWorkspace(owner=owner, stamps=stamps, ledger=ledger)
            changed = True

        changed = changed or kept.keys() != self._workspaces.keys()
        self._workspaces = kept
        for stale in set(self._readers) - set(kept):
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
        except (OSError, ValueError):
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
            tagged = replace(row, workspace=owner)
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
