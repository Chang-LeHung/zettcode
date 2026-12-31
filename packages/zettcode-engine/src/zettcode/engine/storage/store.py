"""Where sessions live: the workspace layout, the JSONL writer, and the plugin.

One store root is shared by every workspace the user opens, so it is grouped by
workspace first::

    ~/.zettcode/sessions/<workspace path, levels joined with ->/
    ├── metadata.jsonl              <- the index: title and activity times
    └── <session-id>/
        └── data.jsonl              <- the conversation tree

The folder name is the resolved workspace path with ``-`` between its levels
(``-Users-me-api``), so a path containing separators never turns into extra
folders; :mod:`layout` decides the name, and moves a folder an older version
named with base64 when nothing has it open.

File operations are plain blocking reads and writes: an append is one small
line, and the caller is the single process owning the session. The last line of
a file may be truncated by a crash, so an unparsable *final* line is ignored; a
corrupt line anywhere else raises, because that means real damage.

:class:`SessionPersistenceMixin` owns all of that — the layout, parsing and the
torn-last-line policy, the tree walk, ``read``, ``append``, ``checkpoint``, the
metadata log, and ``list_sessions``. :class:`SessionStore` adds the framework
hooks on top, so saving stays a mixin concern and the agent lifecycle stays a
plugin concern.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import stat
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, cast
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from .locks import SessionGuard

from pydantic import ValidationError
from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.extensions.events import (
    CompactionEvent,
    ExtensionEvent,
    MessageAppendedEvent,
    MessageTiming,
    RunCancelledEvent,
)
from zett_agent.ids import new_uuid7
from zett_agent.messages import AnyMessage, AssistantMessage, SystemMessage, ToolMessage
from zett_agent.model import ModelUsage

from zettcode.engine.extensions.usage import session_usage
from zettcode.engine.service_contracts import SessionStoreService, UsageLedgerService
from zettcode.session_mode import MODE_GENERAL, normalize_bot_id, normalize_session_mode
from zettcode.wire import BranchCache, SessionCache

from ..dialogue.side import ORIGIN, READER, SIDE, WATCHED, is_ephemeral_side_run, is_side, is_watched_side
from .index_io import BINARY_READ_FLAGS, file_stamp, same_open_file
from .layout import claim_workspace, find_workspace, open_workspace
from .ledger import GlobalLedger, GlobalLedgerReader, Ledger, LedgerReader, SessionStats
from .locks import delete_session_locked, prune_empty
from .metadata import (
    MAX_MODEL,
    MAX_TITLE,
    METADATA_FILE,
    SESSION_METADATA_FILE,
    SessionInfo,
    SessionListing,
    SessionMetadata,
    info_of,
    read_indexed_metadata,
    read_metadata,
    read_session_metadata,
    write_session_metadata,
)
from .pages import NodeCursor, RawNodePage, read_node_page
from .records import (
    FORK_SUFFIX,
    LINES,
    MAX_AGENT_NAME,
    SAFE_SESSION_ID,
    STORE_FILE,
    STORE_VERSION,
    CompactionLine,
    HeadLine,
    JsonValue,
    Line,
    MessageLine,
    Session,
    SessionLine,
    now,
)

#: The folder a session keeps, beside its log, what a tool produced and the model reads back: a shell command's kept
#: streams (which the ``tool-output`` part moves there) and a result no tool of ours bounded (``long-output``). Both
#: reach it through :meth:`SessionPersistenceMixin.session_dir`, so the name is stated here, once.
KEPT_OUTPUT = "tool-output"

#: How many bytes before the end of a read are remembered, to tell an appended file from a replaced one.
_ANCHOR = 64

# Limits for read-only legacy discovery; indexed rows do not consume the header budget.
_LISTING_HEADER_BYTES = 64 * 1024
_LISTING_HEADER_PROBES = 256
_LISTING_METADATA_BYTES = 4 * 1024 * 1024

#: A read-only listing opens only rows whose file timestamps could still reach the page it returns. The margin covers
#: the sub-microsecond rounding between a file's nanosecond timestamp and the datetime a row reports.
_LISTING_BOUND_MARGIN_NS = 1_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _epoch_ns(value: datetime) -> int:
    """Return an aware datetime as exact integer nanoseconds since the epoch, for comparing with file stamps."""
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = value - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


@dataclass(slots=True)
class _ListingBudget:
    headers: int
    legacy: dict[str, SessionInfo] | None = None
    limited: bool = False


@dataclass(frozen=True, slots=True)
class _Reading:
    """Where the last read of a session file stopped, so the next one can start there.

    Attributes:
        session: What that read produced.
        offset: The byte after the last line it took in.
        anchor: The bytes just before ``offset``. A file that no longer has them there was replaced, not appended to.
        lines: How many lines the read took in, so an error further on can name its line number.
        torn_offset: Byte offset where an ignored torn final line begins, or ``None`` when the file ended cleanly.
    """

    session: Session
    offset: int
    anchor: bytes
    lines: int = 0
    torn_offset: int | None = None
    clean_eof: tuple[int, int] | None = None


def _read_exact(handle: BinaryIO | io.RawIOBase, size: int) -> bytes:
    """Read up to ``size`` bytes, looping across short raw ``FileIO`` reads until EOF."""
    if size <= 0:
        return b""
    first = handle.read(size)
    if not first or len(first) >= size:
        return first or b""
    chunks = [first]
    remaining = size - len(first)
    while remaining > 0:
        piece = handle.read(remaining)
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _last_nonblank_line_span(handle: BinaryIO | io.RawIOBase, size: int) -> tuple[int, int, bytes] | None:
    """Return ``(line_start, line_end, line_bytes)`` for the final non-blank line at EOF, or ``None``.

    Walks backwards in chunks in strictly O(N) time so healthy files inspect only the last chunk at EOF,
    and multi-chunk final records join buffered chunks at most once.
    ``line_end`` excludes any trailing ``b"\\n"`` and any blank/whitespace-only bytes after it.
    """
    position = size
    chunk_size = 16 * 1024
    parts: list[bytes] = []
    line_end: int | None = None
    while position > 0:
        start = max(0, position - chunk_size)
        handle.seek(start)
        chunk = _read_exact(handle, position - start)
        if not chunk:
            position = start
            continue
        if line_end is None:
            stripped = chunk.rstrip()
            if not stripped:
                position = start
                continue
            line_end = start + len(stripped)
            newline = stripped.rfind(b"\n")
            if newline >= 0:
                return start + newline + 1, line_end, stripped[newline + 1 :]
            parts.append(stripped)
        else:
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                parts.append(chunk[newline + 1 :])
                return start + newline + 1, line_end, b"".join(reversed(parts))
            parts.append(chunk)
        position = start
    if line_end is None:
        return None
    return 0, line_end, b"".join(reversed(parts))


def _is_single_torn_tail(tail: bytes) -> bool:
    """Return whether ``tail`` consists of a single unparseable record (with optional blank lines)."""
    non_blank = [line for line in tail.split(b"\n") if line.strip()]
    if len(non_blank) != 1:
        return False
    try:
        LINES.validate_json(non_blank[0])
    except ValidationError:
        return True
    return False


def message_context(
    value: Mapping[str, object] | None, *, field: str, nonempty_keys: bool = False
) -> dict[str, JsonValue]:
    """Validate one metadata or tags object before it reaches the log."""
    if value is None:
        return {}
    encoded: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{field} keys must be strings")
        if nonempty_keys and not key.strip():
            raise ValueError(f"{field} keys cannot be empty")
        encoded[key] = item
    # Pydantic validates the value when the line is built; this only tells the
    # checker what the runtime already guarantees.
    return cast("dict[str, JsonValue]", encoded)


@dataclass(slots=True)
class _Request:
    """Persistence bookkeeping for one request-scoped context."""

    request_id: str
    checkpoint_version: int = 0
    #: Whether this request is a side question (see ``engine.dialogue.side``): its
    #: messages are written for the record but never replayed into a context.
    side: bool = False
    #: Whether the reader watched that side question on screen, which is what
    #: a resumed transcript restores: a plugin's own question is never drawn.
    #: Both are set together, from the run's own question (:meth:`on_event`), and
    #: read only for a request already known to be a side one, so the defaults are
    #: what the dataclass requires and nothing more: a run whose question was never
    #: seen is not a side run at all, and its lines go untagged.
    watched: bool = False
    #: Who asked it — ``"reader"``, or the plugin asking for itself — kept as a
    #: tag so a stored exchange says what it was without reading its text.
    origin: str = READER
    #: One stored message id for each replayable non-system context position.
    #: ``None`` marks a context-only message the store was told to skip. The
    #: checkpoint's own position is represented by its boundary message id, so
    #: a later compaction can name the same boundary again.
    context_ids: list[str | None] = field(default_factory=list)


class SessionPersistenceMixin:
    """Standalone mixin: read and write the conversation log and its metadata.

    It inherits nothing, so it can be combined with the framework's
    ``AgentExtension`` (see :class:`SessionStore`). It owns the storage: the
    workspace layout, parsing and the torn-last-line policy, the tree walk,
    ``read``, ``append``, ``checkpoint``, the metadata log with
    ``set_title``/``session_title`` and the per-session flags beside them, and
    ``list_sessions``. It holds no framework behavior.

    Args:
        root: Directory holding one folder per workspace, and inside it one
            ``<session_id>/`` folder per session with its own ``data.jsonl``.
            ``None`` uses ``~/.zettcode/sessions``.
        workspace: Project the sessions belong to; its resolved absolute path,
            joined with ``-``, names the workspace folder. ``None`` uses the
            current directory, which is only right for standalone use — the
            runtime always passes the configured workspace.
        move: Whether opening the store may rename a legacy workspace folder to
            the readable key. A reader that only lists models or configuration
            passes ``False`` so it changes nothing on disk.

    Folders are created when something is first written to them, not when the store is built: a project
    that is opened and never used leaves nothing in the store.
    """

    def __init__(
        self, root: str | Path | None = None, workspace: str | Path | None = None, *, move: bool = True
    ) -> None:
        self.root = Path(root) if root is not None else Path.home() / ".zettcode" / "sessions"
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else Path.cwd()
        #: Opening it moves a folder an older version named with base64 to the readable name,
        #: or leaves it where it is when something has it open (see :mod:`.layout`). The folder is
        #: made by the first write, not here.
        self.workspace_dir = (
            open_workspace(self.root, self.workspace) if move else find_workspace(self.root, self.workspace)
        )
        #: The log older versions kept for the whole workspace. Read, never written: see
        #: :mod:`zettcode.engine.storage.metadata`.
        self.legacy_metadata_path = self.workspace_dir / METADATA_FILE
        # Parsed sessions, keyed by the file stamp that produced them. Appending
        # is the hot path — one call per message — so it must not re-parse the
        # whole log; the cache makes a read O(1) and a write a tuple copy.
        self._sessions: dict[str, tuple[tuple[int, int] | None, Session]] = {}
        #: Where the last full or partial read of each session stopped, so a log that only grew is read from there.
        self._readings: dict[str, _Reading] = {}
        #: Last known clean-EOF ``(st_mtime_ns, st_size)`` per session so consecutive appends stay O(1).
        self._clean_eof: dict[str, tuple[int, int]] = {}
        #: Monotonic per-session write counter so a pre-append read cannot overwrite a smaller post-truncation file.
        self._write_gen: dict[str, int] = {}
        # The non-repairing listing reuses even negative legacy header probes while the file is unchanged.
        self._listing_headers: dict[str, tuple[tuple[int, ...], SessionLine | None]] = {}
        self._lock_guard: SessionGuard | None = None
        #: A read now runs on a worker thread for the framework's restore hook,
        #: while appends still fold into the same cache on the loop. The lock
        #: orders only the cache lookups and the publish; the parse itself runs
        #: outside it. It does not make the file write atomic.
        self._cache_lock = threading.RLock()
        # A failed cache write must not make the next successful summary claim complete coverage.
        self._session_cache_gaps: set[str] = set()
        #: The old log folded into rows, with the stamp of the file it came from, so a
        #: workspace with several old sessions folds it once instead of once per session.
        self._legacy: tuple[tuple[int, int] | None, dict[str, SessionInfo]] | None = None
        #: Whether the workspace folder has been made and marked as ours; the first write does it, once.
        self._claimed = False
        #: Reads the totals the sessions panel shows; made on the first ask, since most runs never list.
        self._ledger: LedgerReader | None = None
        #: Reads usage across every owned workspace under the store root; made lazily on demand.
        self._global_ledger: GlobalLedgerReader | None = None
        super().__init__()

    def bind_lock_guard(self, guard: SessionGuard) -> None:
        """Bind the runtime's session lock guard so out-of-band helpers can verify single-writer ownership."""
        self._lock_guard = guard

    def holds_session_lock(self, session_id: str) -> bool:
        """Return whether the bound runtime currently owns the single-writer lock for ``session_id``."""
        guard = self._lock_guard
        return bool(guard is not None and guard.holds(session_id))

    @classmethod
    def parse_branch_cache(cls, path: Path, session_id: str, data: bytes) -> BranchCache | None:
        """Interpret a bounded file snapshot just as a normal resume interprets the selected branch."""
        session, _ = cls._parse_records(path, None, data)
        if session.header is None or session.header.session_id != session_id:
            return None
        branch = session.branch()
        if any(line.session_id != session_id for line in branch):
            return None
        return session_usage(branch).branch_cache

    # -- files --------------------------------------------------------------
    def session_dir(self, session_id: str) -> Path:
        """Return the directory of one session, refusing ids that leave the store."""
        if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
            raise ValueError(f"Unsafe session id: {session_id!r}")
        return self.workspace_dir / session_id

    def session_path(self, session_id: str) -> Path:
        """Return the conversation file of one session."""
        return self.session_dir(session_id) / STORE_FILE

    def session_ids(self) -> Iterator[str]:
        """Yield the id of every session folder this workspace owns."""
        for path in sorted(self.workspace_dir.glob(f"*/{STORE_FILE}")):
            session_id = path.parent.name
            if SAFE_SESSION_ID.match(session_id) and ".." not in session_id:
                yield session_id

    def exists(self, session_id: str) -> bool:
        """Say whether a session was started, by reading the one line that says so.

        A session file opens with its header, so that line answers the question.
        :meth:`read` is the call that checks the whole file, and it is the wrong one
        to ask a yes-or-no question with: on a long session it parses every message
        to report what the first line already says, and a command line that did so
        before resuming paid for the parse twice — once to be told the session was
        there, and again, in a store that had not kept the first, to open it.

        Args:
            session_id: The session to look for.

        Returns:
            ``True`` when the file exists and its first record is a session header.
        """
        return self._header(session_id) is not None

    def read_header(self, session_id: str) -> SessionLine | None:
        """Return a session's header, read from the first line of its file and nothing more.

        The identity check made after taking the session lock wants this, not :meth:`read`: a session that changed
        since it was loaded would otherwise be parsed in full, on the thread of whoever asked the cheap question.
        """
        return self._header(session_id)

    def _header(self, session_id: str) -> SessionLine | None:
        """Return a session's header, read from the first line of its file and nothing more."""
        try:
            with self.session_path(session_id).open("rb") as handle:
                for line in handle:
                    if line.strip():
                        record = LINES.validate_json(line)
                        return record if isinstance(record, SessionLine) else None
        except (OSError, ValidationError):
            return None
        return None

    def nodes_page(self, session_id: str, *, cursor: NodeCursor | None = None, limit: int = 50) -> RawNodePage:
        """Read raw message records backwards, without populating the full-session cache."""
        return read_node_page(self.session_path(session_id), session_id, cursor=cursor, limit=limit)

    def read(self, session_id: str) -> Session:
        """Parse one session file, tolerating a half-written final line.

        The file is parsed outside the cache lock: a worker restoring a long
        session must not make the loop's next append wait for the whole parse.
        The lock is taken only to look up a cached parse and to publish a new
        one, and a parse that started before a concurrent append is discarded
        for the newer cache entry instead of overwriting it.
        """
        path = self.session_path(session_id)
        with self._cache_lock:
            read_gen = self._write_gen.get(session_id, 0)
        stamp = self._stamp(path) if path.is_file() else None
        with self._cache_lock:
            cached = self._sessions.get(session_id)
            if cached is not None and cached[0] == stamp and self._write_gen.get(session_id, 0) == read_gen:
                return cached[1]
        if stamp is None:
            session = Session(header=None, messages=(), compactions=(), head_id=None)
            reading: _Reading | None = None
        else:
            with self._cache_lock:
                known = self._readings.get(session_id) if self._write_gen.get(session_id, 0) == read_gen else None
            session, reading = self._read_from(path, known)
        with self._cache_lock:
            cached = self._sessions.get(session_id)
            if self._write_gen.get(session_id, 0) != read_gen:
                if cached is not None:
                    return cached[1]
                return session
            if stamp is not None and cached is not None and cached[0] is not None and cached[0] >= stamp:
                return cached[1]
            self._sessions[session_id] = (stamp, session)
            if reading is None:
                self._forget(session_id, keep_session=True)
            else:
                self._readings[session_id] = reading
                if reading.clean_eof is not None:
                    self._clean_eof[session_id] = reading.clean_eof
                else:
                    self._clean_eof.pop(session_id, None)
        return session

    def _forget(self, session_id: str, *, keep_session: bool = False) -> None:
        """Drop what is remembered of a session's file: the parse, and where the last read of it stopped.

        They go together, because a reading kept without its entry would be continued from by the next read, and
        "dropped" has always meant "read again from the first byte".
        """
        with self._cache_lock:
            if not keep_session:
                self._sessions.pop(session_id, None)
            self._readings.pop(session_id, None)
            self._clean_eof.pop(session_id, None)

    def delete_session(self, session_id: str, *, verify: Callable[[], None] | None = None) -> bool:
        """Permanently remove one stored session folder and clear its cached parse state.

        Returns:
            ``True`` if the session folder existed and was removed, ``False`` if it was already absent.

        Raises:
            ValueError: ``session_id`` is unsafe, resolves to a symlink, or is rejected by ``verify``.
            SessionLocked: Another process holds the session open.
        """
        folder = self.session_dir(session_id)

        def clear_indexes() -> None:
            with contextlib.suppress(OSError):
                (self.workspace_dir / ".usage" / f"{session_id}.json").unlink(missing_ok=True)
            with self._cache_lock:
                self._write_gen[session_id] = self._write_gen.get(session_id, 0) + 1
                self._sessions.pop(session_id, None)
                self._readings.pop(session_id, None)
                self._clean_eof.pop(session_id, None)
                self._listing_headers.pop(session_id, None)
                self._session_cache_gaps.discard(session_id)

        return delete_session_locked(folder, on_removed=clear_indexes, verify=verify)

    def _read_from(self, path: Path, known: _Reading | None) -> tuple[Session, _Reading]:
        """Parse a session file, taking only what was appended since ``known`` when that is safe.

        The log is append-only, so a file that is longer than it was, with the same bytes where the earlier read
        stopped, is the earlier file plus new lines: only those are parsed. Anything else (shorter, a different
        file, other bytes before the offset) is parsed whole, so a replaced file can never be read as an extension.
        """
        with path.open("rb") as handle:
            file_stat = os.fstat(handle.fileno())
            size = file_stat.st_size
            if known is not None and self._extends(handle, known, size):
                handle.seek(known.offset)
                tail = _read_exact(handle, size - known.offset)
                session, reading = self._parse_tail(path, known, tail)
            else:
                handle.seek(0)
                session, reading = self._parse_tail(path, None, _read_exact(handle, size))
        if reading.torn_offset is None and reading.offset == size and size > 0 and reading.anchor.endswith(b"\n"):
            reading = replace(reading, clean_eof=(file_stat.st_mtime_ns, size))
        return session, reading

    @staticmethod
    def _extends(handle: BinaryIO | io.RawIOBase, known: _Reading, size: int) -> bool:
        """Return whether the file still has the bytes the earlier read ended on, in the same place.

        An equal-size file with those bytes is an extension of nothing: the parse of its empty tail is the cached one.
        """
        if size < known.offset or known.offset == 0:
            return False
        anchor = min(known.offset, _ANCHOR)
        handle.seek(known.offset - anchor)
        return _read_exact(handle, anchor) == known.anchor

    def _parse_tail(self, path: Path, known: _Reading | None, data: bytes) -> tuple[Session, _Reading]:
        return self._parse_records(path, known, data)

    @classmethod
    def _parse_records(cls, path: Path, known: _Reading | None, data: bytes) -> tuple[Session, _Reading]:
        """Parse ``data`` (the whole file, or what follows ``known``) and return the session and where it ended.

        Only whole lines are consumed: a final line with no newline is parsed when it is complete JSON (the writer
        is between its two writes) and left for the next read when it is not, so a torn line is never skipped.
        """
        base = known.offset if known is not None else 0
        first_line = known.lines + 1 if known is not None else 1
        # Bytes, split on b"\n" only: ``str.splitlines`` also breaks at U+2028, U+2029 and U+0085, which JSON writes
        # into a string as they are, and a message that held one was once cut in half and the file called corrupt.
        lines = data.split(b"\n")
        trailing = lines.pop()  # what follows the last newline: usually empty
        header = known.session.header if known is not None else None
        messages = list(known.session.messages) if known is not None else []
        compactions = list(known.session.compactions) if known is not None else []
        head_id = known.session.head_id if known is not None else None
        consumed = 0
        torn = False
        for index, line in enumerate(lines):
            consumed += len(line) + 1
            if not line.strip():
                continue
            try:
                parsed = LINES.validate_json(line)
            except ValidationError as error:
                if not trailing.strip() and all(not rest.strip() for rest in lines[index + 1 :]):
                    consumed -= len(line) + 1  # a torn last line: leave it for the next read
                    torn = True
                    break
                raise ValueError(
                    f"Corrupt session file {path.name} at line {first_line + index} (byte {base + consumed - len(line) - 1})"
                ) from error
            match parsed:
                case SessionLine():
                    header = parsed
                case MessageLine():
                    messages.append(parsed)
                    head_id = parsed.id
                case CompactionLine():
                    compactions.append(parsed)
                case HeadLine():
                    cls._check_head(parsed, messages)
                    head_id = parsed.head_id
                case other:
                    raise ValueError(f"Unknown session record: {type(other).__name__}")
        if not torn:
            if trailing.strip():
                try:
                    parsed = LINES.validate_json(trailing)
                except ValidationError:
                    torn = True  # half a record: the next read starts at its first byte
                else:
                    consumed += len(trailing)
                    match parsed:
                        case SessionLine():
                            header = parsed
                        case MessageLine():
                            messages.append(parsed)
                            head_id = parsed.id
                        case CompactionLine():
                            compactions.append(parsed)
                        case HeadLine():
                            cls._check_head(parsed, messages)
                            head_id = parsed.head_id
                        case other:
                            raise ValueError(f"Unknown session record: {type(other).__name__}")
            elif trailing:
                consumed += len(trailing)  # blanks only
        cls._check_links(path, messages, compactions)
        session = Session(header=header, messages=tuple(messages), compactions=tuple(compactions), head_id=head_id)
        end = base + consumed
        # The anchor comes from the bytes just parsed, never from a second look at the file: a writer could have
        # appended in between, and the anchor would then describe bytes this read never took in.
        before = (known.anchor if known is not None else b"") + data[:consumed]
        taken = data[:consumed].count(b"\n") + (1 if consumed and not data[:consumed].endswith(b"\n") else 0)
        return session, _Reading(
            session,
            end,
            before[-_ANCHOR:],
            (known.lines if known is not None else 0) + taken,
            torn_offset=end if torn else None,
        )

    @staticmethod
    def _check_head(line: HeadLine, messages: Sequence[MessageLine]) -> None:
        """A head selection can only name a message already written, never a checkpoint."""
        if line.head_id is not None and not any(item.id == line.head_id for item in messages):
            raise ValueError(f"Unknown head message: {line.head_id!r}")

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int]:
        """Return the file's identity as mtime and size, the cache's validity key.

        The log is append-only, so a larger stamp is a newer file. ``read`` uses
        that order to discard a parse that raced an append; replacing a session
        file with one carrying an older stamp is not a supported operation.
        """
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)

    @staticmethod
    def _check_links(path: Path, messages: list[MessageLine], compactions: list[CompactionLine]) -> None:
        """Reject a file whose parent links do not form the tree they claim to.

        Appends only reference already-written nodes, so an unknown parent means
        the file was edited or truncated in the middle; failing here beats
        silently reading a broken history.
        """
        lines: list[MessageLine | CompactionLine] = [*messages, *compactions]
        known = {line.id for line in lines}
        for line in messages:
            if line.parent is not None and line.parent not in known:
                raise ValueError(f"Unknown parent {line.parent!r} in {path.name}")
        for boundary in compactions:
            if boundary.parent not in known:
                raise ValueError(f"Unknown boundary {boundary.parent!r} in {path.name}")

    def _drop_reading(self, session_id: str) -> None:
        with self._cache_lock:
            self._readings.pop(session_id, None)
            self._clean_eof.pop(session_id, None)

    def _prepare_append(
        self, session_id: str, handle: BinaryIO | io.RawIOBase, fd: int, payload: bytes
    ) -> tuple[int, bytes]:
        """Sanitize any trailing torn fragment before appending, returning ``(rollback_size, bytes_to_write)``.

        When the file still matches the last recorded clean-EOF stamp (or a current clean reading),
        a single-byte newline check at EOF suffices in O(1). When no clean watermark matches EOF, the
        final non-blank line at EOF is inspected in reverse chunks so a torn trailing line — whether
        or not followed by ``b"\\n"`` or trailing whitespace — is truncated before appending.
        """
        file_stat = os.fstat(fd)
        size = file_stat.st_size
        if size == 0:
            return 0, payload
        with self._cache_lock:
            known = self._readings.get(session_id)
            clean_eof = self._clean_eof.get(session_id)
        if known is not None and known.torn_offset is not None:
            torn_offset = known.torn_offset
            if 0 <= torn_offset < size and (torn_offset == 0 or self._extends(handle, known, size)):
                handle.seek(torn_offset)
                tail = _read_exact(handle, size - torn_offset)
                if _is_single_torn_tail(tail):
                    os.ftruncate(fd, torn_offset)
                    self._drop_reading(session_id)
                    if torn_offset > 0:
                        handle.seek(torn_offset - 1)
                        if _read_exact(handle, 1) != b"\n":
                            return torn_offset, b"\n" + payload
                    return torn_offset, payload
        else:
            if (file_stat.st_mtime_ns, size) == clean_eof:
                handle.seek(size - 1)
                if _read_exact(handle, 1) == b"\n":
                    return size, payload
            if (
                known is not None
                and known.torn_offset is None
                and known.offset > 0
                and size == known.offset
                and self._extends(handle, known, size)
            ):
                handle.seek(size - 1)
                if _read_exact(handle, 1) == b"\n":
                    return size, payload
                self._drop_reading(session_id)
                return size, b"\n" + payload

        span = _last_nonblank_line_span(handle, size)
        if span is None:
            os.ftruncate(fd, 0)
            self._drop_reading(session_id)
            return 0, payload
        line_start, line_end, last_line = span
        try:
            LINES.validate_json(last_line)
        except ValidationError:
            os.ftruncate(fd, line_start)
            self._drop_reading(session_id)
            return line_start, payload
        if line_end == size:
            # Valid final record lacking its trailing newline.
            self._drop_reading(session_id)
            return size, b"\n" + payload
        handle.seek(line_end)
        after = _read_exact(handle, size - line_end)
        if after == b"\n":
            return size, payload
        if not after.endswith(b"\n"):
            # Valid final record followed by trailing whitespace without a final newline: trim back to its newline.
            target = line_end + 1 if after.startswith(b"\n") else line_end
            os.ftruncate(fd, target)
            self._drop_reading(session_id)
            return target, (payload if after.startswith(b"\n") else b"\n" + payload)
        return size, payload

    def _append_line(self, session_id: str, line: Line, *, durable: bool = False) -> None:
        """Append a validated line, rolling back partial writes on failure.

        A caller writing a session that may be open elsewhere holds its writer lock;
        a fresh fork does not require one. The complete record is encoded to UTF-8 bytes
        in memory before touching the file, any pre-existing torn final line is truncated
        first, and any write/flush/sync failure truncates the file back to its pre-write
        size so a disk-full (``ENOSPC``) or interrupted append never leaves a torn record.
        """
        text = json.dumps(line.model_dump(mode="json"), ensure_ascii=False, allow_nan=False, sort_keys=True)
        payload = (text + "\n").encode("utf-8")
        if not self._claimed:
            claim_workspace(self.workspace_dir, self.workspace)
            self._claimed = True
        self.session_dir(session_id).mkdir(parents=True, exist_ok=True)
        path = self.session_path(session_id)
        existed = path.exists()
        failed = False
        rollback_size: int | None = None
        with self._cache_lock:
            self._write_gen[session_id] = self._write_gen.get(session_id, 0) + 1
        try:
            with path.open("a+b", buffering=0) as handle:
                fd = handle.fileno()
                try:
                    rollback_size, to_write = self._prepare_append(session_id, handle, fd, payload)
                    handle.seek(0, os.SEEK_END)
                    view = memoryview(to_write)
                    written = 0
                    while written < len(view):
                        chunk: bytes | memoryview = to_write if written == 0 else view[written:]
                        step = handle.write(chunk)
                        if not step:
                            raise OSError("Short write while appending to session log")
                        written += step
                    handle.flush()
                    if durable:
                        os.fsync(fd)
                    post_stat = os.fstat(fd)
                    with self._cache_lock:
                        self._clean_eof[session_id] = (post_stat.st_mtime_ns, post_stat.st_size)
                except BaseException:
                    failed = True
                    if rollback_size is not None:
                        with contextlib.suppress(OSError):
                            os.ftruncate(fd, rollback_size)
                    self._forget(session_id)
                    raise
        except BaseException:
            if not failed:
                failed = True
                self._forget(session_id)
            raise
        finally:
            if failed and not existed:
                with contextlib.suppress(OSError):
                    if path.stat().st_size == 0:
                        path.unlink()
        self._remember(session_id, line)

    def _remember(self, session_id: str, line: Line) -> None:
        """Fold a line this process just wrote into the cache, without re-reading.

        A session that was never read has no entry to update, and the next read
        parses the file once; when there is one, the new line is spliced into the
        parsed model and the stamp refreshed, so the append that just happened
        never pays for the parse the cache exists to avoid.

        A cache entry that does not know the line's parent is dropped rather
        than extended: a worker may have published an empty session between the
        append's leading read and this call, and a one-line cache would then
        claim to be the whole history. Its reading is dropped with it, so a
        dropped entry means the next read parses the file whole, as it always did.

        The reading of a kept entry is deliberately *not* advanced to the spliced
        session. It stays where the last read of the file stopped, so the first
        read after another writer appends parses this process's recent lines once
        more, and that is what keeps them from being counted twice: moving the
        reading forward here would add each of them to the session a second time.
        """
        with self._cache_lock:
            cached = self._sessions.get(session_id)
            if cached is None:
                return
            _, session = cached
            match line:
                case SessionLine():
                    session = replace(session, header=line)
                case MessageLine():
                    if (
                        line.parent is not None
                        and line.parent != session.head_id
                        and session.message(line.parent) is None
                    ):
                        self._forget(session_id)
                        return
                    # A read on a worker may have parsed the file after this
                    # append wrote it but before it reached this cache update.
                    # The line is then already the tail; splicing it again
                    # would duplicate the message. The stamp is still refreshed
                    # below, or the next append would re-parse the whole file.
                    if not (session.messages and session.messages[-1].id == line.id):
                        session = replace(session, messages=(*session.messages, line), head_id=line.id)
                case HeadLine():
                    if line.head_id is not None and session.message(line.head_id) is None:
                        self._forget(session_id)
                        return
                    session = replace(session, head_id=line.head_id)
                case CompactionLine():
                    if session.message(line.parent) is None:
                        self._forget(session_id)
                        return
                    if not any(item.id == line.id for item in session.compactions):
                        session = replace(session, compactions=(*session.compactions, line))
            self._write_gen[session_id] = self._write_gen.get(session_id, 0) + 1
            self._sessions[session_id] = (self._stamp(self.session_path(session_id)), session)

    # -- the store API ------------------------------------------------------
    async def append(
        self,
        session_id: str,
        request_id: str,
        message: AnyMessage,
        timing: MessageTiming | None = None,
        parent_session_id: str | None = None,
        agent_name: str | None = None,
        metadata: Mapping[str, object] | None = None,
        tags: Mapping[str, object] | None = None,
        usage: ModelUsage | None = None,
        *,
        parent: str | None = None,
    ) -> str:
        """Append one raw message and return its id, linking it into the tree.

        The new message continues from ``parent`` when given, otherwise from the
        head. Passing an older node's id forks the session: the abandoned branch
        stays in the file and drops out of the active context, and later appends
        continue from the fork.
        """
        if agent_name is not None and (not agent_name.strip() or len(agent_name) > MAX_AGENT_NAME):
            raise ValueError(f"Agent name must contain between 1 and {MAX_AGENT_NAME} characters")
        if usage is not None and not isinstance(message, AssistantMessage):
            raise ValueError("Model usage belongs only to assistant messages")
        session = self.read(session_id)
        created_at = self._write_header(session, session_id, parent_session_id, agent_name)
        if created_at is not None:
            self._begin_metadata(session_id, created_at, parent_session_id=parent_session_id)
        if parent is None:
            parent = session.head_id
        elif session.message(parent) is None:
            raise ValueError(f"Unknown parent message: {parent!r}")
        elif parent != session.head_id:
            self._clear_branch_cache(session_id)
        node_id = new_uuid7()
        stamp = now()
        self._append_line(
            session_id,
            MessageLine(
                id=node_id,
                parent=parent,
                session_id=session_id,
                request_id=request_id,
                message=(message,),
                timing=timing or MessageTiming.instant(),
                usage=usage,
                metadata=message_context(metadata, field="Message metadata"),
                tags=message_context(tags, field="Message tags", nonempty_keys=True),
                created_at=stamp,
            ),
        )
        # Nothing is written about the session itself: the conversation file's own
        # modification time moved with the line above, and that is the activity a list shows.
        return node_id

    def rewind(self, session_id: str, head_id: str | None) -> bool:
        """Durably select the context after a node, retaining every branch and checkpoint.

        None selects the empty root. Tool batches must be complete at the selected
        boundary; unlike interrupted-request recovery, rewind never invents results.
        If a cache observation cannot be cleared, the head is left unchanged.
        """
        session = self.read(session_id)
        if session.header is None:
            raise ValueError(f"Unknown session: {session_id}")
        if session.head_id == head_id:
            return False
        line = HeadLine(head_id=head_id, created_at=now())
        self._check_head(line, session.messages)
        selected = replace(session, head_id=head_id)
        # Validate raw ancestry too: a checkpoint must not hide a cut inside a
        # tool batch. Rewind is stricter than interrupted-request recovery.
        messages = [item.message[0] for item in selected.branch() if item.message[0].include_in_messages]
        pending: Counter[str] = Counter()
        for message in messages:
            if isinstance(message, ToolMessage):
                if not pending[message.tool_call_id]:
                    raise ValueError("Cannot rewind into malformed tool results")
                pending[message.tool_call_id] -= 1
                pending = +pending  # discard completed calls
            else:
                if pending:
                    raise ValueError("Cannot rewind across an incomplete tool batch")
                if isinstance(message, AssistantMessage) and message.tool_calls:
                    pending = Counter(call.id for call in message.tool_calls)
                    if any(count != 1 for count in pending.values()):
                        raise ValueError("Cannot rewind across duplicate tool calls")
        if pending:
            raise ValueError(
                "Cannot rewind into an incomplete tool batch; choose before the user prompt or after results"
            )
        self._clear_branch_cache(session_id)
        # Selection is a completed user operation, even without a following prompt.
        self._append_line(session_id, line, durable=True)
        return True

    def _clear_branch_cache(self, session_id: str) -> None:
        # If changing the head fails, losing the old reading is safer than reporting another branch's reading.
        path = self._metadata_file(session_id)
        metadata = read_session_metadata(path, session_id, require_readable=True)
        if metadata is not None:
            # Even an already-cleared index needs the barrier: an earlier attempt may have renamed it but failed
            # before syncing that rename. An absent/invalid metadata file holds no usable observation.
            if not write_session_metadata(path, metadata.model_copy(update={"cache_hit_rate": None}), durable=True):
                raise OSError("Cannot clear the indexed cache observation before changing branches")

    async def checkpoint(
        self,
        session_id: str,
        summary: CompactedMessage,
        boundary_id: str,
        expected_version: int,
    ) -> CompactionLine:
        """Append a checkpoint summarizing the branch through one message."""
        session = self.read(session_id)
        latest = session.latest_compaction
        version = latest.version if latest is not None else 0
        if version != expected_version:
            raise ValueError("Checkpoint conflict; reload the session")
        if session.message(boundary_id) is None:
            raise ValueError("Checkpoint boundary must identify an existing message")
        applicable = session.checkpoint_for()
        if applicable is not None:
            previous = session.index(applicable.parent)
            position = session.index(boundary_id)
            if previous is not None and position is not None and position <= previous:
                raise ValueError("Checkpoint boundary must advance beyond the previous one")
        line = CompactionLine(
            id=new_uuid7(),
            parent=boundary_id,
            version=version + 1,
            message=(summary,),
            created_at=now(),
        )
        self._append_line(session_id, line)
        return line

    async def set_title(self, session_id: str, title: str) -> None:
        """Write one session's display title, replacing any earlier one.

        The title is metadata, not conversation, so renaming rewrites the session's small
        metadata file and never shows up in the message history. Naming a session that has
        not been used yet creates it: the header that marks a session is written first, so a
        name the user typed is never dropped for want of a conversation. An unwritable metadata
        file raises ``OSError`` rather than reporting success for a title that was not saved.
        """
        cleaned = title.strip()
        if not cleaned or len(cleaned) > MAX_TITLE:
            raise ValueError(f"Session title must contain between 1 and {MAX_TITLE} characters")
        metadata = self._metadata(session_id)
        if metadata is None:
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            metadata = (
                self._begin_metadata(session_id, created_at) if created_at is not None else self._metadata(session_id)
            )
        if metadata is None or not write_session_metadata(
            self._metadata_file(session_id),
            metadata,
            update=lambda current: current.model_copy(update={"title": cleaned}),
        ):
            raise OSError("could not write the session title to its metadata")

    def mark_daemon(self, session_id: str) -> None:
        """Persist ``is_daemon=True`` on ``session_id`` so interactive sidebar discovery never surfaces daemon runs."""
        metadata = self._metadata(session_id)
        if metadata is None:
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            if created_at is not None:
                metadata = self._begin_metadata(session_id, created_at)
        if metadata is None or (
            not metadata.is_daemon
            and not write_session_metadata(
                self._metadata_file(session_id),
                metadata.model_copy(update={"is_daemon": True}),
            )
        ):
            raise OSError("could not mark session as a daemon session")

    def index_daemon_parent(self, session_id: str, parent_session_id: str) -> None:
        """Preserve the daemon's explicit attachment after its process record is removed.

        The caller owns the session lock. The conversation header keeps its own lineage; attaching a
        daemon to a fork must not change the parent used when the conversation is restored.
        """
        metadata = self._metadata(session_id)
        if metadata is None:
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            if created_at is not None:
                metadata = self._begin_metadata(session_id, created_at)
        if metadata is None or (
            (metadata.daemon_parent_session_id != parent_session_id or not metadata.is_daemon)
            and not write_session_metadata(
                self._metadata_file(session_id),
                metadata.model_copy(update={"daemon_parent_session_id": parent_session_id, "is_daemon": True}),
            )
        ):
            raise OSError("could not index the daemon's parent session")

    def fork(self, session_id: str) -> str:
        """Copy the context one session carries into a new session, and return its id.

        What is copied is the context, not the file: the newest checkpoint's summary
        and the messages after it — the part a request would carry. A session that has
        been compacted therefore forks into the part of it that still matters, and the
        messages the summary replaced stay behind with the session they belong to. That
        is what makes a fork worth having rather than a copy of the file: a long
        conversation continues from what the model is actually working with.

        The new session records where it came from and takes the source's title with
        ``(fork)`` after it, so a picker shows the two apart. A session holding nothing
        is refused rather than forked empty.

        This is file work, like :meth:`read`, and not part of the persistence
        extension's async contract: the shell runs it on a thread, so copying a long
        conversation does not hold the event loop.

        Args:
            session_id: The session whose context is copied.

        Raises:
            ValueError: There is nothing to copy — the session holds no messages, or
                never reached the store at all, which for a fork of the session the
                reader is already in are the same answer to the same question.
        """
        source = self.read(session_id)
        checkpoint, tail = source.active() if source.header is not None else (None, ())
        if checkpoint is None and not tail:
            raise ValueError("Nothing to fork yet: this session has no messages")
        new_id = new_uuid7()
        created_at = self._write_header(self.read(new_id), new_id, session_id, None, is_fork=True)
        if created_at is not None:
            title = self.session_title(session_id)
            carried = (
                f"{title}{FORK_SUFFIX}" if title is not None and len(f"{title}{FORK_SUFFIX}") <= MAX_TITLE else None
            )
            # A fork carries on from where the session left off, so it uses the model that did,
            # reasons at the level that did, and keeps the choice about compaction that was made
            # for that conversation.
            self._begin_metadata(
                new_id,
                created_at,
                parent_session_id=session_id,
                title=carried,
                model=self.session_model(session_id),
                self_compact=self.session_self_compact(session_id),
                permission=self.session_permission(session_id),
                effort=self.session_effort(session_id),
                mode=self.session_mode(session_id),
                bot_id=self.session_bot_id(session_id),
                is_fork=True,
            )
        parent: str | None = None
        if checkpoint is not None:
            # The summary is copied as a message of its own. As a checkpoint it would
            # need a boundary message to sit on, and the boundary it was taken at
            # belongs to the conversation being left behind; as a message it reaches
            # the next request exactly as the checkpoint body did.
            parent = self._copy_message(new_id, None, cast("AnyMessage", checkpoint.message[0]), request_id="fork")
        for line in tail:
            parent = self._copy_message(
                new_id,
                parent,
                line.message[0],
                request_id=line.request_id,
                timing=line.timing,
                usage=line.usage,
                metadata=line.metadata,
                tags=line.tags,
                created_at=line.created_at,
            )
        return new_id

    def _copy_message(
        self,
        session_id: str,
        parent: str | None,
        message: AnyMessage,
        *,
        request_id: str,
        timing: MessageTiming | None = None,
        usage: ModelUsage | None = None,
        metadata: Mapping[str, object] | None = None,
        tags: Mapping[str, object] | None = None,
        created_at: datetime | None = None,
    ) -> str:
        """Append one message copied from another session, and return its id.

        Everything the line carried travels with it — its request, its timings, the
        usage its reply reported, and the tags that mark a side question — so a forked
        conversation reads, and counts, the way the one it came from did.
        """
        node_id = new_uuid7()
        self._append_line(
            session_id,
            MessageLine(
                id=node_id,
                parent=parent,
                session_id=session_id,
                request_id=request_id,
                message=(message,),
                timing=timing or MessageTiming.instant(),
                usage=usage,
                metadata=dict(metadata or {}),
                tags=dict(tags or {}),
                created_at=created_at or now(),
            ),
        )
        return node_id

    def session_title(self, session_id: str) -> str | None:
        """Return one session's stored title, or ``None`` when it is unnamed."""
        metadata = self._metadata(session_id)
        return metadata.title if metadata is not None else None

    def session_model(self, session_id: str) -> str | None:
        """Return the model one session last used, or ``None`` when none was recorded."""
        return self.session_model_context(session_id)[0]

    def session_model_context(self, session_id: str) -> tuple[str | None, int | None, int | None]:
        """Return the last recorded model with the context count and window measured on it."""
        metadata = self._metadata(session_id)
        if metadata is None:
            return None, None, None
        return metadata.model, metadata.context_tokens, metadata.context_window

    def session_cache_hit_rate(self, session_id: str) -> float | None:
        """Return the last main-conversation model call's indexed cache share, if known."""
        metadata = self._metadata(session_id)
        return metadata.cache_hit_rate if metadata is not None else None

    def session_cache(self, session_id: str) -> SessionCache | None:
        """Read the accumulated main-call cache counters from metadata, never from the branch."""
        metadata = self._metadata(session_id)
        cache = metadata.session_cache if metadata is not None else None
        if cache is not None and session_id in self._session_cache_gaps:
            return replace(cache, from_start=False)
        return cache

    def record_session_cache(self, session_id: str, usage: ModelUsage) -> None:
        """Index one completed main call using the provider adapter's normalized counters."""
        measured = (
            usage.cache_reported
            and usage.input_tokens > 0
            and usage.cache_read_tokens + usage.cache_write_tokens <= usage.input_tokens
        )

        def add(current: SessionMetadata) -> SessionMetadata:
            prior = current.session_cache or SessionCache()
            latest = SessionCache(
                read_tokens=prior.read_tokens + (usage.cache_read_tokens if measured else 0),
                input_tokens=prior.input_tokens + (usage.input_tokens if measured else 0),
                measured_calls=prior.measured_calls + int(measured),
                observed_calls=prior.observed_calls + 1,
                from_start=prior.from_start and session_id not in self._session_cache_gaps,
            )
            return current.model_copy(update={"session_cache": latest})

        try:
            metadata = self._metadata(session_id)
            if metadata is not None and write_session_metadata(
                self._metadata_file(session_id), metadata, durable=True, update=add
            ):
                self._session_cache_gaps.discard(session_id)
                return
        except Exception:  # noqa: BLE001 - the optional cache index must not break the conversation
            getLogger(__name__).debug("Could not index session cache for %s", session_id, exc_info=True)
        else:
            getLogger(__name__).debug("Could not write session cache for %s", session_id)
        self._session_cache_gaps.add(session_id)

    def _flush_session_cache_gap(self, session_id: str) -> None:
        """Persist an incomplete tally as soon as the store accepts writes again."""
        if session_id not in self._session_cache_gaps:
            return

        def incomplete(current: SessionMetadata) -> SessionMetadata:
            cache = replace(current.session_cache or SessionCache(), from_start=False)
            return current.model_copy(update={"session_cache": cache})

        try:
            metadata = self._metadata(session_id)
            if metadata is not None and write_session_metadata(
                self._metadata_file(session_id), metadata, durable=True, update=incomplete
            ):
                self._session_cache_gaps.discard(session_id)
        except Exception:  # noqa: BLE001 - the optional cache index must not break the conversation
            getLogger(__name__).debug("Could not mark incomplete session cache for %s", session_id, exc_info=True)

    def set_model(
        self,
        session_id: str,
        model: str,
        *,
        context_tokens: int | None = None,
        context_window: int | None = None,
        cache_hit_rate: float | None = None,
        answered: bool = False,
    ) -> bool:
        """Record the model and observations, writing only if the indexed values changed.

        With ``answered=True``, replace the cache observation even if the response did not report one.
        Without a response, keep the last observation independently of the configured model.

        The lookup is one small read per turn. Nothing is written for a session with no conversation
        yet: there is no folder to put the file in, and the first turn records it when it ends.
        If the name is empty or too long, only the independent cache observation can change.

        Returns:
            Whether the file was written.
        """
        cleaned = model.strip()
        metadata = self._metadata(session_id)
        if metadata is None:
            return False
        changes: dict[str, object] = {}
        if cleaned and len(cleaned) <= MAX_MODEL:
            changes["model"] = cleaned
            if context_tokens is not None or metadata.model != cleaned:
                changes["context_tokens"] = context_tokens if context_tokens and context_tokens > 0 else None
                changes["context_window"] = (
                    context_window if changes["context_tokens"] and context_window and context_window > 0 else None
                )
                changes["context_revision"] = None
                if changes["context_window"] is not None:
                    try:
                        changes["context_revision"] = self._stamp(self.session_path(session_id))
                    except OSError:
                        pass
        if answered:
            changes["cache_hit_rate"] = cache_hit_rate
        return self._update_turn_metadata(session_id, changes, metadata=metadata)

    def _update_turn_metadata(
        self, session_id: str, changes: dict[str, object], *, metadata: SessionMetadata | None = None
    ) -> bool:
        if metadata is None:
            metadata = self._metadata(session_id)
        if metadata is None or all(getattr(metadata, key) == value for key, value in changes.items()):
            return False
        return write_session_metadata(self._metadata_file(session_id), metadata.model_copy(update=changes))

    def session_self_compact(self, session_id: str) -> bool | None:
        """Return the choice one session made about letting the model request compaction.

        ``None`` is the answer of a session that never chose — every session whose file predates the
        setting, and every session nobody has touched it in — and means it follows the default the
        configuration gives, which the runtime applies; the store knows nothing of the configuration.
        """
        metadata = self._metadata(session_id)
        return metadata.self_compact if metadata is not None else None

    def set_self_compact(self, session_id: str, choice: bool | None, *, default: bool = False) -> None:
        """Record the choice one session made about letting the model request compaction.

        The choice is metadata, not conversation: it rewrites the session's small metadata file and
        leaves everything else in it — the title, the model, the creation time — as it was. ``None``
        takes the choice back, so the session follows the default again. A choice made before the
        first message is a choice about a session that does not exist yet, so a choice that *differs*
        from the default creates it, the header going in first as it does when one is named; one that
        matches the default, or none, records nothing, because a session that holds no choice already
        behaves that way. A file that holds the value asked for is not rewritten.

        Args:
            session_id: The session the choice belongs to.
            choice: ``True`` or ``False`` for the session's own choice, ``None`` to follow the default.
            default: What a session with no choice does, to tell a choice that changes something from
                one that does not.

        Raises:
            OSError: The metadata file could not be replaced. Nothing was saved, so a caller that
                reported success would be reporting a setting that is not on disk.
        """
        metadata = self._metadata(session_id)
        if metadata is None:
            if choice is None or choice == default:
                return
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            metadata = (
                self._begin_metadata(session_id, created_at) if created_at is not None else self._metadata(session_id)
            )
        if metadata is None or metadata.self_compact == choice:
            return
        updated = metadata.model_copy(update={"self_compact": choice})
        if not write_session_metadata(self._metadata_file(session_id), updated):
            raise OSError(f"Could not save the self-compaction setting for session {session_id!r}")

    def session_permission(self, session_id: str) -> str | None:
        """Return the permission level one session last ran at, or ``None`` when it never chose.

        ``None`` is the answer of every session whose file predates the setting, and of every session nobody
        changed the level in; a run of one of those starts at the level it was built with.
        """
        metadata = self._metadata(session_id)
        return metadata.permission if metadata is not None else None

    def session_effort(self, session_id: str) -> str | None:
        """Return the reasoning level one session last ran at, or ``None`` when it never chose.

        ``None`` is the answer of every session whose file predates the setting, and of every session nobody
        changed the level in; a run of one of those starts at the configuration's ``reasoning_effort``.
        """
        metadata = self._metadata(session_id)
        return metadata.effort if metadata is not None else None

    def set_effort(self, session_id: str, level: str | None, *, default: str) -> None:
        """Record the reasoning level one session last ran at.

        The same rule as :meth:`set_permission`: the level is metadata, so only this small file is rewritten and
        the title, the model and the times stay as they were; a level equal to the one a run starts at records
        nothing — and takes back a level recorded before, so a session put back to the default really does follow
        it; and a level differing from it records the session before the first message does, the header going in
        first.

        Args:
            session_id: The session the level belongs to.
            level: The level's name, or ``None`` to forget the choice.
            default: What a session with no level runs at, to tell a choice that changes something from one
                that does not.

        Raises:
            OSError: The metadata file could not be replaced, so nothing was saved.
        """
        stored = level if level != default else None
        metadata = self._metadata(session_id)
        if metadata is None:
            if stored is None:
                return
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            metadata = (
                self._begin_metadata(session_id, created_at) if created_at is not None else self._metadata(session_id)
            )
        if metadata is None or metadata.effort == stored:
            return
        updated = metadata.model_copy(update={"effort": stored})
        if not write_session_metadata(self._metadata_file(session_id), updated):
            raise OSError(f"Could not save the reasoning level for session {session_id!r}")

    def set_permission(self, session_id: str, level: str | None, *, default: str) -> None:
        """Record the permission level one session last ran at.

        The level is metadata, not conversation: this rewrites the session's small metadata file and leaves the
        title, the model and the times as they were. A level equal to the default records nothing — and takes back
        a level recorded before, so a session set back to the default really does follow it — because a session
        that holds no level behaves that way. A level recorded before the first message is about a session that
        does not exist yet, so one that differs from the default creates it, the header going in first.

        Args:
            session_id: The session the level belongs to.
            level: The level's name, or ``None`` to forget the choice.
            default: What a session with no level runs at, to tell a choice that changes something from one
                that does not.

        Raises:
            OSError: The metadata file could not be replaced, so nothing was saved.
        """
        stored = level if level != default else None
        metadata = self._metadata(session_id)
        if metadata is None:
            if stored is None:
                return
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            metadata = (
                self._begin_metadata(session_id, created_at) if created_at is not None else self._metadata(session_id)
            )
        if metadata is None or metadata.permission == stored:
            return
        updated = metadata.model_copy(update={"permission": stored})
        if not write_session_metadata(self._metadata_file(session_id), updated):
            raise OSError(f"Could not save the permission level for session {session_id!r}")

    def session_mode(self, session_id: str) -> str:
        """Return the operating mode of one session, defaulting to ``"general"``."""
        metadata = self._metadata(session_id)
        return metadata.mode if metadata is not None else MODE_GENERAL

    def session_bot_id(self, session_id: str) -> str | None:
        """Return the owning Bot identity of one session, or ``None`` when unset."""
        metadata = self._metadata(session_id)
        return metadata.bot_id if metadata is not None else None

    def set_mode(self, session_id: str, mode: str | None, *, bot_id: str | None = None) -> None:
        """Record the operating mode and optional Bot identity for one session.

        When the session does not exist on disk yet, a non-default choice (``mode != "general"`` or a
        non-empty ``bot_id``) initializes its header and metadata file so the mode survives reopening
        before the first turn runs. Setting a fresh nonexistent session back to default is a no-op.
        """
        normalized_mode = normalize_session_mode(mode)
        normalized_bot = normalize_bot_id(bot_id)
        metadata = self._metadata(session_id)
        if metadata is None:
            if normalized_mode == MODE_GENERAL and normalized_bot is None:
                return
            created_at = self._write_header(self.read(session_id), session_id, None, None)
            if created_at is not None:
                initial = SessionMetadata(
                    session_id=session_id,
                    created_at=created_at,
                    updated_at=created_at,
                    mode=normalized_mode,
                    bot_id=normalized_bot,
                    session_cache=SessionCache(from_start=True),
                )
                if not write_session_metadata(
                    self._metadata_file(session_id),
                    initial,
                    update=lambda current: current.model_copy(
                        update={"mode": normalized_mode, "bot_id": normalized_bot}
                    ),
                ):
                    raise OSError(f"Could not save the session mode for session {session_id!r}")
                return
            metadata = self._metadata(session_id)
            if metadata is None:
                raise OSError(f"Could not save the session mode for session {session_id!r}")
        if metadata.mode == normalized_mode and metadata.bot_id == normalized_bot:
            return
        updated = metadata.model_copy(update={"mode": normalized_mode, "bot_id": normalized_bot})
        if not write_session_metadata(
            self._metadata_file(session_id),
            updated,
            update=lambda current: current.model_copy(update={"mode": normalized_mode, "bot_id": normalized_bot}),
        ):
            raise OSError(f"Could not save the session mode for session {session_id!r}")

    async def list_sessions(
        self, *, limit: int = 100, offset: int = 0, repair: bool = True
    ) -> SessionListing[SessionInfo]:
        """Return session metadata by latest activity, newest first.

        Each row is read from the session's own metadata file. Older sessions with no usable metadata
        are carried over from their conversation header and the old log. With ``repair=False`` the
        header probe is bounded and the metadata is not written back.
        """
        if limit < 1:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset cannot be negative")
        # Read off the event loop, even without writing anything back.
        return await asyncio.to_thread(self._listing, limit, offset, repair=repair)

    def _workspace_ledger(self) -> LedgerReader:
        """Return this workspace's reader, sharing it with the global reader when one already exists."""
        if self._ledger is None:
            self._ledger = LedgerReader(self.root, self.workspace)
            if self._global_ledger is not None:
                self._global_ledger.share(self._ledger)
        return self._ledger

    async def session_stats(self, session_ids: Sequence[str]) -> dict[str, SessionStats]:
        """Return the entry count and the token totals of the given sessions.

        Answered from ``sessions.json`` beside the session folders while a conversation file is as the
        summary last saw it, so the cost of a listing does not grow with the length of the conversations
        (see :mod:`.ledger`); a changed one is read from where it was last read. A session with no totals
        (a subagent's, or one that cannot be read) is missing from the answer.
        """
        return await asyncio.to_thread(self._workspace_ledger().stats, tuple(session_ids))

    def _listing(self, limit: int, offset: int, *, repair: bool) -> SessionListing[SessionInfo]:
        """Return one page of session rows, newest activity first.

        With ``repair=False``, only the rows whose file timestamps can still reach the page are opened; the rest are
        left unread, so a store with many sessions does not cost one metadata read per session for a short page.
        """
        if not repair:
            return self._readonly_listing(limit, offset)
        rows: list[SessionInfo] = []
        for session_id in self.session_ids():
            metadata = self._metadata(session_id)
            if metadata is not None:
                rows.append(self._listing_row(metadata, session_id))
        rows.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
        return SessionListing(rows[offset : offset + limit])

    def _readonly_listing(self, limit: int, offset: int) -> SessionListing[SessionInfo]:
        """Return one page of existing rows without opening metadata for sessions that cannot reach it.

        ``info_of`` reports the later of the metadata's ``updated_at`` and the conversation's modification time.
        The stored time was written before the metadata file was last written, so ``max(conversation mtime,
        metadata file mtime)`` is an upper bound on a session's row time; an unindexed session's legacy row time is
        bounded by the conversation and the old workspace log instead. Walking sessions by that bound, and reading
        a session only while its bound can still reach the page, returns the same rows in the same order as reading
        every row; ties still read on because the session id breaks them.
        """
        budget = _ListingBudget(_LISTING_HEADER_PROBES)
        try:
            with os.scandir(self.workspace_dir) as entries:
                names = sorted(entry.name for entry in entries if entry.is_dir())
        except OSError:
            names = []
        if not names:
            return SessionListing([], legacy_limited=False)
        try:
            legacy_mtime = self.legacy_metadata_path.stat().st_mtime_ns
        except OSError:
            legacy_mtime = 0
        candidates: list[tuple[int, str, bool, int | None, tuple[int, int, int, int, int] | None]] = []
        for name in names:
            if not SAFE_SESSION_ID.match(name) or ".." in name:
                continue
            path = self.session_path(name)
            try:
                conversation = path.stat()
                conversation_mtime: int | None = conversation.st_mtime_ns
                conversation_stamp: tuple[int, int, int, int, int] | None = file_stamp(conversation)
            except OSError:
                if not os.path.lexists(path):
                    continue
                conversation_mtime, conversation_stamp = None, None
            try:
                metadata_mtime = self._metadata_file(name).stat().st_mtime_ns
                indexed = True
            except OSError:
                metadata_mtime, indexed = 0, False
            bound = max(conversation_mtime or 0, metadata_mtime if indexed else legacy_mtime)
            candidates.append((bound + _LISTING_BOUND_MARGIN_NS, name, indexed, conversation_mtime, conversation_stamp))
        # Descending by the time bound, then by conversation activity as the old full walk was, so the header probe
        # budget is spent on the newest legacy sessions first when a store holds more of them than it can open.
        candidates.sort(key=lambda item: (-item[0], -(item[3] or 0), item[1]))
        take = offset + limit
        rows: list[SessionInfo] = []
        threshold: tuple[int, str] | None = None
        skipped_probes: list[tuple[str, tuple[int, int, int, int, int] | None]] = []
        for bound, session_id, indexed, conversation_mtime, stamp in candidates:
            if threshold is not None and (bound, session_id) < threshold:
                if not indexed:
                    skipped_probes.append((session_id, stamp))
                continue
            metadata = self._readonly_metadata(session_id, budget)
            if metadata is not None:
                rows.append(
                    self._listing_row(metadata, session_id, conversation_mtime_ns=conversation_mtime, statted=True)
                )
                if len(rows) >= take:
                    rows.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
                    rows = rows[:take]
                    last = rows[-1]
                    threshold = (_epoch_ns(last.updated_at), last.session_id)
        # The full read would have reached the unindexed sessions left after the page was decided, consuming whatever
        # header probes were left; say so when that would have run out, as it would have then.
        if not budget.limited:
            probes = 0
            with self._cache_lock:
                for session_id, stamp in skipped_probes:
                    cached = self._listing_headers.get(session_id)
                    if stamp is not None and (cached is None or cached[0] != stamp):
                        probes += 1
            if probes > budget.headers:
                budget.limited = True
        rows.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
        return SessionListing(rows[offset : offset + limit], legacy_limited=budget.limited)

    def _listing_row(
        self,
        metadata: SessionMetadata,
        session_id: str,
        *,
        conversation_mtime_ns: int | None = None,
        statted: bool = False,
    ) -> SessionInfo:
        if statted:
            row = (
                info_of(metadata, None)
                if conversation_mtime_ns is None
                else info_of(metadata, None, conversation_mtime_ns=conversation_mtime_ns)
            )
        else:
            row = info_of(metadata, self.session_path(session_id))
        if row.session_cache is not None and session_id in self._session_cache_gaps:
            row = replace(row, session_cache=replace(row.session_cache, from_start=False))
        return row

    # -- metadata -------------------------------------------------------------
    def _metadata_file(self, session_id: str) -> Path:
        """Return the file that holds one session's own metadata."""
        return self.session_dir(session_id) / SESSION_METADATA_FILE

    def _begin_metadata(
        self,
        session_id: str,
        created_at: datetime,
        *,
        title: str | None = None,
        model: str | None = None,
        self_compact: bool | None = None,
        permission: str | None = None,
        effort: str | None = None,
        parent_session_id: str | None = None,
        mode: str = MODE_GENERAL,
        bot_id: str | None = None,
        is_fork: bool = False,
    ) -> SessionMetadata:
        """Write the metadata of a session that has just been created, and return it."""
        metadata = SessionMetadata(
            session_id=session_id,
            created_at=created_at,
            updated_at=created_at,
            title=title,
            model=model,
            self_compact=self_compact,
            permission=permission,
            effort=effort,
            parent_session_id=parent_session_id,
            is_fork=is_fork,
            mode=mode,
            bot_id=bot_id,
            session_cache=SessionCache(from_start=True),
        )
        write_session_metadata(self._metadata_file(session_id), metadata)
        return metadata

    def _metadata(self, session_id: str) -> SessionMetadata | None:
        """Return one session's metadata, from its own file when it has one.

        The common case is one small read. A session with a conversation but no file — one an
        older version made, or one whose file was lost — is carried over: the old log is asked
        what it knew, the answer is written into the session's folder, and the next look reads
        it from there. A session with no conversation has nothing to describe.

        Returns:
            The metadata, or ``None`` when the session has no conversation.
        """
        path = self._metadata_file(session_id)
        found = read_session_metadata(path, session_id)
        if found is not None:
            return found
        header = self._header(session_id)
        if header is None:
            return None
        metadata = self._from_header(session_id, header, self._legacy_rows().get(session_id))
        if write_session_metadata(path, metadata, repair=True):
            return metadata
        return read_session_metadata(path, session_id) or metadata

    def _readonly_metadata(self, session_id: str, budget: _ListingBudget) -> SessionMetadata | None:
        indexed = read_indexed_metadata(self.session_dir(session_id), session_id)
        if indexed is not None:
            return indexed[0]
        header = self._listing_header(session_id, budget)
        if header is None:
            return None
        if budget.legacy is None:
            try:
                budget.legacy = self._legacy_rows(max_bytes=_LISTING_METADATA_BYTES)
            except (OSError, ValueError):
                budget.legacy = {}
        return self._from_header(session_id, header, budget.legacy.get(session_id))

    @staticmethod
    def _from_header(session_id: str, header: SessionLine, old: SessionInfo | None) -> SessionMetadata:
        return SessionMetadata(
            session_id=session_id,
            created_at=old.created_at if old is not None else header.created_at,
            updated_at=old.updated_at if old is not None else header.created_at,
            title=old.title if old is not None else None,
            parent_session_id=header.parent_session_id,
            is_fork=header.is_fork,
        )

    def _listing_header(self, session_id: str, budget: _ListingBudget) -> SessionLine | None:
        """Probe only a bounded prefix of an unindexed log, once per file stamp."""
        path = self.session_path(session_id)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                return None
            stamp = file_stamp(info)
            with self._cache_lock:
                cached = self._listing_headers.get(session_id)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            if budget.headers <= 0:
                budget.limited = True
                return None
            budget.headers -= 1
            with os.fdopen(os.open(path, BINARY_READ_FLAGS), "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not same_open_file(info, opened):
                    return None
                line = handle.readline(_LISTING_HEADER_BYTES)
                if file_stamp(os.fstat(handle.fileno())) != file_stamp(opened) or file_stamp(path.lstat()) != stamp:
                    return None
            record = LINES.validate_json(line) if len(line) < _LISTING_HEADER_BYTES else None
            header = record if isinstance(record, SessionLine) and record.session_id == session_id else None
        except OSError:
            return None
        except ValidationError:
            header = None
        with self._cache_lock:
            if len(self._listing_headers) >= 8192:
                self._listing_headers.pop(next(iter(self._listing_headers)))
            self._listing_headers[session_id] = (stamp, header)
        return header

    def _legacy_rows(self, *, max_bytes: int | None = None) -> dict[str, SessionInfo]:
        """Return what the old workspace log says about each session, folded once per change.

        Raises:
            ValueError: The old log has a damaged line other than its last. That is reported
                rather than skipped: a session carried over from a log that could not be read
                would lose its title for good.
        """
        path = self.legacy_metadata_path
        try:
            stat = path.stat()
        except OSError:
            self._legacy = (None, {})
            return {}
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._legacy is None or self._legacy[0] != stamp:
            rows = read_metadata(path) if max_bytes is None else read_metadata(path, max_bytes=max_bytes)
            self._legacy = (stamp, {info.session_id: info for info in rows})
        return self._legacy[1]

    async def close(self) -> None:
        """Make a last attempt to record known coverage gaps before the runtime releases ownership."""
        for session_id in tuple(self._session_cache_gaps):
            self._flush_session_cache_gap(session_id)

    def prune_empty(self) -> int:
        """Remove this workspace's session folders that never held a conversation and that nobody has open.

        What a launch that was killed leaves behind; see :func:`.locks.prune_empty`. Returns how many went.
        """
        return prune_empty(self.workspace_dir)

    def _write_header(
        self,
        session: Session,
        session_id: str,
        request_parent: str | None,
        agent_name: str | None,
        *,
        is_fork: bool = False,
    ) -> datetime | None:
        """Create the session line, rejecting a parent that changed after creation.

        A later append that names no parent leaves the one already written alone: the
        header's parent is set when the session is created — by a delegation, or by a
        fork, which records the conversation it was taken from — and the runtime hands
        it back on every append of that run. Naming a *different* parent is the mistake
        this rejects.

        Returns:
            The new session's creation time, or ``None`` when the file already
            had a header — which is also what tells the caller whether to start
            the session's metadata row.
        """
        if session.header is not None:
            if request_parent is not None and session.header.parent_session_id != request_parent:
                raise ValueError("Session parent cannot change after creation")
            return None
        created_at = now()
        self._append_line(
            session_id,
            SessionLine(
                version=STORE_VERSION,
                session_id=session_id,
                parent_session_id=request_parent,
                agent_name=agent_name,
                is_fork=is_fork,
                created_at=created_at,
            ),
        )
        return created_at


class SessionStore(SessionPersistenceMixin, AgentExtension, SessionStoreService, UsageLedgerService):
    """The agent plugin: restore and save a conversation through the mixin.

    ``SessionPersistenceMixin`` owns the files. This class adds the framework
    hooks — restore the model context on ``on_state``, append messages and write
    checkpoints from the event stream, and drop per-request bookkeeping on
    success, error, or cancellation.

    Args:
        root: Store root, grouped by workspace; forwarded to the mixin.
            ``None`` uses ``~/.zettcode/sessions``.
        workspace: Project whose sessions this store owns; forwarded to the
            mixin. ``None`` uses the current directory.
        move: Whether opening the store may rename a legacy workspace folder;
            see :class:`SessionPersistenceMixin`.
    """

    def __init__(
        self, root: str | Path | None = None, workspace: str | Path | None = None, *, move: bool = True
    ) -> None:
        self._requests: WeakKeyDictionary[AgentRunContext, _Request] = WeakKeyDictionary()
        self._agent_names: dict[str, str] = {}
        super().__init__(root, workspace, move=move)

    def bind_agent_name(self, session_id: str, agent_name: str) -> None:
        """Associate a child subagent profile name with ``session_id`` so its header records ``agent_name``."""
        cleaned = agent_name.strip()
        if cleaned and len(cleaned) <= MAX_AGENT_NAME:
            self._agent_names[session_id] = cleaned

    def unbind_agent_name(self, session_id: str) -> None:
        """Forget a binding made by :meth:`bind_agent_name` for a child that never ran."""
        self._agent_names.pop(session_id, None)

    async def ledger(self) -> Ledger:
        """Return the workspace ledger, read off the event loop."""
        return await asyncio.to_thread(self._workspace_ledger().read)

    async def global_ledger(self) -> GlobalLedger:
        """Return the global ledger across every owned workspace, read off the event loop."""
        if self._global_ledger is None:
            shared = (self._ledger,) if self._ledger is not None else ()
            self._global_ledger = GlobalLedgerReader(self.root, readers=shared)
        return await asyncio.to_thread(self._global_ledger.read)

    async def on_state(self, context: AgentRunContext) -> None:
        """Restore the conversation and map every context position to a message id."""
        if is_ephemeral_side_run(context):
            # An ephemeral side run has its own session id and never reads or writes this store; the side boundary
            # restores its staged history snapshot instead.
            return
        session, checkpoint, tail = await self._restore(context)
        ids: list[str | None] = []
        if checkpoint is not None:
            ids.append(checkpoint.parent)
        ids.extend(
            line.id
            for line in tail
            if line.message[0].include_in_messages and not isinstance(line.message[0], SystemMessage)
        )
        self._requests[context] = _Request(
            request_id=context.config.request_id or new_uuid7(),
            checkpoint_version=latest.version if (latest := session.latest_compaction) else 0,
            context_ids=ids,
        )

    async def on_event(self, context: AgentRunContext, event: ExtensionEvent) -> None:
        """Append freshly produced messages and checkpoint completed compactions."""
        if isinstance(event, RunCancelledEvent):
            self._finish_request(context)
            return
        request = self._requests.get(context)
        if request is None:
            return
        match event:
            case MessageAppendedEvent(message=message, timing=timing, usage=usage):
                if is_side(message):
                    request.side = True
                    # The question says whether the reader watched it and who asked, and every line of the run is
                    # tagged with both: a resumed transcript restores the exchanges that were on screen and nothing
                    # else. This reads the run's own question because the runtime publishes the input before the step's
                    # first message is flushed. That holds for a question; a resumed run (`stream_resume`) sends a
                    # resume point instead, so an interrupted `/btw` is stored as an ordinary turn — untagged, in the
                    # history, and untouched by any of this. If the order ever changed for a question, the tag would
                    # fall back to the defaults and a plugin's question would come back on screen, with nothing here to
                    # notice.
                    request.watched = is_watched_side(message)
                    request.origin = str(message.attributes.get(ORIGIN, READER))
                if request.side:
                    # A side question is recorded, never replayed: the same flag
                    # the runtime uses for a message that must not re-enter a
                    # context. The live transcript is untouched — this is the
                    # store's own copy of the message.
                    message = replace(message, include_in_messages=False)
                node_id: str | None = None
                if message.persist:
                    sid = cast(str, context.config.session_id)
                    node_id = await self.append(
                        sid,
                        request.request_id,
                        message,
                        timing,
                        parent_session_id=context.state.parent_session_id,
                        agent_name=self._agent_names.get(sid),
                        metadata=context.metadata,
                        # A side question's lines are tagged as well as flagged:
                        # the tag is what a replay or an export reads, since the
                        # flag alone would also match an instruction.
                        tags={**context.tags, SIDE: True, ORIGIN: request.origin, WATCHED: request.watched}
                        if request.side
                        else context.tags,
                        usage=usage,
                    )
                if usage is not None and isinstance(message, AssistantMessage) and not request.side:
                    # The runtime publishes the completed response here even if a later after_model hook fails.
                    self.record_session_cache(cast(str, context.config.session_id), usage)
                if message.include_in_messages and not isinstance(message, SystemMessage):
                    request.context_ids.append(node_id)
            case CompactionEvent():
                await self._write_checkpoint(context, request, event)

    def _finish_request(self, context: AgentRunContext) -> None:
        sid = cast(str, context.config.session_id)
        self._agent_names.pop(sid, None)
        if self._requests.pop(context, None) is None:
            return
        self._flush_session_cache_gap(sid)

    async def on_success(self, context: AgentRunContext, result: AssistantMessage) -> None:
        """Release the bookkeeping; messages were appended as they arrived."""
        self._finish_request(context)

    async def on_error(self, context: AgentRunContext, error: Exception) -> None:
        """Release the bookkeeping; the append-only history remains available."""
        self._finish_request(context)

    async def _restore(
        self, context: AgentRunContext
    ) -> tuple[Session, CompactionLine | None, tuple[MessageLine, ...]]:
        """Load the conversation and merge it with the current configuration.

        Parsing a long JSONL file is file work with no await in it. Running it
        on a worker leaves the loop free to finish the frame the command put up
        before the restore began; the assignment back into the framework's
        context stays here, where the rest of the request lifecycle lives.
        """
        session = await asyncio.to_thread(self.read, cast(str, context.config.session_id))
        stored_parent = session.parent_session_id
        configured_parent = context.state.parent_session_id
        session_exists = session.header is not None and bool(session.messages)
        if configured_parent is not None and session_exists and stored_parent != configured_parent:
            raise ValueError("Stored session belongs to a different parent session")
        context.state.parent_session_id = stored_parent or configured_parent
        checkpoint, tail = session.active()
        stored: list[AnyMessage] = [checkpoint.message[0]] if checkpoint is not None else []
        # Instructions come from the current configuration; stored context
        # contributes dialogue and checkpoints only, which is what the runtime's
        # own ``include_in_messages`` flag means. Re-adding a persisted
        # instruction (the system prompt, the filesystem note, the tool snippets)
        # would duplicate it at the head of every request, bloating the prompt
        # and breaking the provider's prefix cache from that point on.
        stored.extend(line.message[0] for line in tail if line.message[0].include_in_messages)
        instructions = [message for message in context.state.messages if isinstance(message, SystemMessage)]
        context.replace_messages(
            [*instructions, *self._provider_safe_messages(stored)],
            emit_new=False,
        )
        return session, checkpoint, tail

    def history_snapshot(self, session_id: str) -> list[AnyMessage]:
        """Read the active branch's checkpoint and replayable dialogue without writing anything."""
        checkpoint, tail = self.read(session_id).active()
        messages: list[AnyMessage] = [checkpoint.message[0]] if checkpoint is not None else []
        messages.extend(line.message[0] for line in tail if line.message[0].include_in_messages)
        return self._provider_safe_messages(
            [message for message in messages if not isinstance(message, SystemMessage)], keep_interrupted_tail=False
        )

    @staticmethod
    def _provider_safe_messages(
        messages: Sequence[AnyMessage], *, keep_interrupted_tail: bool = True
    ) -> list[AnyMessage]:
        """Exclude interrupted tool batches from restored model context, except the last.

        A process may have stopped after persisting an assistant message with
        tool calls but before persisting every matching result; providers reject
        that sequence. A malformed batch in the middle of the history is dropped,
        so the rest of the restored dialogue still reaches the model. Storage
        keeps everything.

        The batch at the very end is kept as it is, results that did finish
        included: it is the request that was interrupted, and the runtime closes
        it when the next request starts by adding a result for each call that has
        none. Dropping it would forget the tools that did run and whatever they
        changed. This follows zett-agent's own persistence extension, which is
        where the rule is written; a batch there with an orphan result (a result
        naming no call of its own) is still dropped.
        """
        restored: list[AnyMessage] = []
        index = 0
        while index < len(messages):
            message = messages[index]
            if isinstance(message, ToolMessage):
                index += 1  # an orphan result has no meaningful provider context
                continue
            if not isinstance(message, AssistantMessage) or not message.tool_calls:
                restored.append(message)
                index += 1
                continue
            tool_messages: list[ToolMessage] = []
            cursor = index + 1
            while cursor < len(messages) and isinstance(current := messages[cursor], ToolMessage):
                tool_messages.append(current)
                cursor += 1
            expected = Counter(call.id for call in message.tool_calls)
            observed = Counter(result.tool_call_id for result in tool_messages)
            at_end = cursor == len(messages)
            if expected == observed or (keep_interrupted_tail and at_end and not observed - expected):
                restored.extend((message, *tool_messages))
            index = cursor
        return restored

    async def _write_checkpoint(
        self,
        context: AgentRunContext,
        request: _Request,
        event: CompactionEvent,
    ) -> None:
        """Store the summary and remap its context position to the compacted prefix."""
        if event.compressed_from != 1 or event.compressed_to > len(request.context_ids):
            raise ValueError("Compaction range does not match the restored context")
        compacted = [node_id for node_id in request.context_ids[: event.compressed_to] if node_id is not None]
        if not compacted:
            raise ValueError("Compaction must represent at least one stored message")
        boundary_id = compacted[-1]
        line = await self.checkpoint(
            cast(str, context.config.session_id),
            CompactedMessage(content=event.summary),
            boundary_id,
            request.checkpoint_version,
        )
        request.checkpoint_version = line.version
        request.context_ids[:] = [boundary_id, *request.context_ids[event.compressed_to :]]
