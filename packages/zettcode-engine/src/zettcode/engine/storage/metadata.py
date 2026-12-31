"""Session metadata: one small file per session, and the old per-workspace log it replaced.

**The file.** Each session folder holds a ``metadata.json`` beside its ``data.jsonl``::

    {"version": 1, "session_id": "01a1...", "created_at": "...", "updated_at": "...",
     "title": "Fix the parser", "model": "gpt-5-mini"}

It is written when a session begins, when it is renamed, after each completed main-conversation model call
for its cache tally, when the turn's model or last-call observations change, or when the session changes a
setting it keeps for itself. The file stays small whatever the conversation does.
A file written before one of those was recorded simply has none, and a reader that does not know the
field ignores it, so the layout version is unchanged. What a list needs besides that is when the
conversation last changed, and the conversation file already says so: its modification time moves
with every message it is given, so the age a list shows is read from there instead of being
written down again on every append. The folder is also the unit a person copies, moves or
deletes, so the metadata that describes a session now travels with it.

Writes replace the file whole (a temporary file, then a rename), so a reader sees the old file or
the new one and never half of either. A file that is missing, damaged, or names another session
is not an error: it is rebuilt from what the store still knows, which is how a session survives
losing it.

**The log it replaced.** ``metadata.jsonl`` sat beside the session folders and took one line per
write — and one write per *message*, so it grew without bound: thousands of lines for a
workspace, a few hundred bytes for every message ever sent, folded in full on every read::

    {"created_at": "...", "kind": "session",  "session_id": "01a1..."}
    {"kind": "activity", "session_id": "01a1...", "updated_at": "..."}
    {"kind": "title",    "session_id": "01a1...", "title": "Fix the parser"}

Nothing writes it any more. It is still *read*, for a session that has no file of its own: that is
a session an older version made, and the store copies what the log says about it into the
session's folder the first time it is looked at, so the log is consulted once per old session and
never again. A torn final line is ignored, as in a conversation file, because a crash can cut the
line being written.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias, TypeVar, cast

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator

from zettcode._compat import StrEnum
from zettcode.filelock import SingletonLock
from zettcode.session_mode import MODE_GENERAL, normalize_bot_id, normalize_session_mode
from zettcode.wire import SessionCache, cache_hit_fraction

from .index_io import read_small_file
from .layout import read_workspace_owner, workspace_folders
from .records import SAFE_SESSION_ID, STORE_FILE

#: The old per-workspace log, inside the workspace folder. Read, never written.
METADATA_FILE = "metadata.jsonl"

#: One session's own metadata, inside its folder.
SESSION_METADATA_FILE = "metadata.json"

#: Layout of :class:`SessionMetadata` on disk. A reader that finds a number it does not know
#: treats the file as missing and rebuilds it, so a newer layout is never half-understood.
SESSION_METADATA_VERSION = 1

MAX_TITLE = 200
MAX_MODEL = 200


class SessionMetadata(BaseModel):
    """What a session says about itself, in its own folder.

    Attributes:
        version: Layout of this file.
        session_id: The session it describes; a file that names another session — a folder
            copied under a new name — is not trusted.
        created_at: When the session's first record was written.
        updated_at: The newest conversation activity this file knows of. Not the whole answer:
            the conversation file's own modification time is newer after any later message, and
            :func:`effective_updated_at` takes the later of the two.
        title: The display title, or ``None`` while the session is unnamed.
        model: The model the session last used, by the name the model picker shows, or ``None``
            before any turn has run. It is what resuming the session switches back to. It is
            written when it *changes*, not on every turn, so it costs the file no more writes
            than a rename does.
    """

    version: int = SESSION_METADATA_VERSION
    session_id: str
    created_at: datetime
    updated_at: datetime
    title: str | None = None
    model: str | None = None
    #: Context reported by the last measured main turn; older metadata has neither field.
    context_tokens: int | None = Field(default=None, strict=True, gt=0)
    context_window: int | None = Field(default=None, strict=True, gt=0)
    #: Conversation revision at the turn that saved context, untouched by unrelated metadata writes.
    context_revision: tuple[int, int] | None = None
    #: Cache-read share of input on the last answered main-conversation model call.
    cache_hit_rate: float | None = None
    #: Session-scoped counter, independent of the last call and selected branch.
    session_cache: SessionCache | None = None
    #: This session's own choice about letting the model request compaction: ``True`` or ``False``, or
    #: ``None`` when it never chose and follows the configuration's default. Older files hold no choice.
    self_compact: bool | None = Field(default=None, strict=True)
    #: The permission level this session last ran at — ``ask``, ``safe``, ``full`` or ``deny`` — or ``None`` when
    #: it never chose one and a run starts at the level it was built with. Resuming the session puts it back in
    #: force, so a reader who chose ``full`` for a job does not answer the question again on the next start.
    permission: str | None = None
    #: The reasoning level this session last ran at — ``low``, ``high``, ... — or ``None`` when it never chose one
    #: and a run starts at the configuration's ``reasoning_effort``. It travels with the model, which is why it is
    #: recorded at all: a conversation that reasoned at ``high`` and is resumed at the level a *new* session starts
    #: at would answer the same question with less care, and nothing on screen would say why.
    effort: str | None = None
    #: The immutable parent in the conversation header, copied here for history browsers.
    parent_session_id: str | None = None
    #: A daemon's explicit broker attachment, independent of a fork or delegation parent.
    daemon_parent_session_id: str | None = None
    #: Whether this session was created by a background daemon process (excluded from interactive workspace lists).
    is_daemon: bool = False
    #: Whether this session was created by an explicit user ``/fork`` (always kept in interactive workspace lists).
    is_fork: bool = False
    #: Operating mode for this session (``"general"`` by default, ``"bot"`` for a Bot session).
    mode: str = MODE_GENERAL
    #: Optional owning Bot identity when ``mode == "bot"``.
    bot_id: str | None = None

    @field_validator("parent_session_id", "daemon_parent_session_id", mode="before")
    @classmethod
    def _optional_parent(cls, value: object) -> str | None:
        return value if isinstance(value, str) else None

    @field_validator("is_daemon", "is_fork", mode="before")
    @classmethod
    def _optional_flag(cls, value: object) -> bool:
        return value if isinstance(value, bool) else False

    @field_validator("mode", mode="before")
    @classmethod
    def _optional_mode(cls, value: object) -> str:
        if not isinstance(value, str):
            return MODE_GENERAL
        try:
            return normalize_session_mode(value)
        except ValueError:
            return MODE_GENERAL

    @field_validator("bot_id", mode="before")
    @classmethod
    def _optional_bot_id(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        try:
            return normalize_bot_id(value)
        except ValueError:
            return None

    @field_validator("context_tokens", "context_window", mode="before")
    @classmethod
    def _optional_context(cls, value: object) -> int | None:
        """Ignore a bad index entry without losing the session's durable settings."""
        return value if type(value) is int and 0 < value <= 2**53 - 1 else None

    @field_validator("cache_hit_rate", mode="before")
    @classmethod
    def _optional_cache_hit_rate(cls, value: object) -> float | None:
        return cache_hit_fraction(value)

    @field_validator("session_cache", mode="before")
    @classmethod
    def _optional_session_cache(cls, value: object) -> SessionCache | None:
        return value if isinstance(value, SessionCache) else SessionCache.from_wire(value)


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """What a session list needs about one session.

    Attributes:
        session_id: Session identity.
        title: Display title written by the application, or ``None`` when the
            session is unnamed.
        created_at: When the session's first record was written.
        updated_at: When its conversation last changed; a title write does not move it,
            so the age a list shows is conversation activity.
    """

    session_id: str
    title: str | None
    created_at: datetime
    updated_at: datetime
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    cache_hit_rate: float | None = None
    session_cache: SessionCache | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None


_Row = TypeVar("_Row")


class SessionListing(list[_Row]):
    """A list that also says whether bounded legacy discovery left out rows."""

    def __init__(self, rows: Iterator[_Row] | list[_Row], *, legacy_limited: bool = False) -> None:
        super().__init__(rows)
        self.legacy_limited = legacy_limited


def info_of(
    metadata: SessionMetadata,
    conversation: Path | None = None,
    *,
    conversation_mtime_ns: int | None = None,
) -> SessionInfo:
    """Return the list row a session's metadata makes, with its real last-activity time.

    Args:
        metadata: The session's own file.
        conversation: The conversation file, whose modification time is when the session last
            changed; ``None`` leaves the stored time as it is.
        conversation_mtime_ns: The conversation file's already-read modification time, for a
            caller that statted it; ``None`` reads ``conversation``.
    """
    updated = (
        effective_updated_at(metadata, conversation)
        if conversation_mtime_ns is None
        else _effective_updated_at_ns(metadata, conversation_mtime_ns)
    )
    return SessionInfo(
        metadata.session_id,
        metadata.title,
        metadata.created_at,
        updated,
        metadata.model,
        metadata.context_tokens,
        metadata.context_window,
        metadata.cache_hit_rate,
        metadata.session_cache,
        metadata.mode,
        metadata.bot_id,
    )


def _aware_saved_time(value: datetime) -> datetime:
    """Return a timezone-aware datetime, quoting a timezone-less saved value as UTC."""
    try:
        if value.tzinfo is not None and value.utcoffset() is not None:
            return value
    except (TypeError, ValueError, OverflowError):
        pass
    return value.replace(tzinfo=timezone.utc)


def effective_updated_at(metadata: SessionMetadata, conversation: Path | None) -> datetime:
    """Return when the session last changed: the later of the stored time and the file's.

    The file's time wins for every session written since this layout began, because every
    message moves it. The stored time wins when a copy of the folder has an older one — and is
    what carries the right order across for a session an older version recorded. A timezone-less
    or otherwise unusable stored timestamp falls back to the file's modification time; when the
    file cannot be statted, a timezone-less saved value is interpreted as UTC so mixed rows stay
    mutually comparable.
    """
    saved = metadata.updated_at
    if conversation is None:
        return _aware_saved_time(saved)
    try:
        modified_ns = conversation.stat().st_mtime_ns
    except (OSError, OverflowError, ValueError):
        return _aware_saved_time(saved)
    return _effective_updated_at_ns(metadata, modified_ns)


def _effective_updated_at_ns(metadata: SessionMetadata, modified_ns: int) -> datetime:
    """Return the later of the saved time and a conversation modification time in nanoseconds."""
    saved = metadata.updated_at
    try:
        modified = datetime.fromtimestamp(modified_ns / 1e9, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return _aware_saved_time(saved)
    try:
        if saved.tzinfo is None or saved.utcoffset() is None:
            return modified
        return max(saved, modified)
    except (TypeError, ValueError, OverflowError):
        return modified


def read_session_metadata(path: Path, session_id: str, *, require_readable: bool = False) -> SessionMetadata | None:
    """Return a session's own metadata, or ``None`` when it has to be rebuilt.

    ``None`` is the answer for a missing file, one that does not parse, one in a layout this
    version does not know, and one that names another session. None of those is an error the
    reader can do anything about, and each has the same remedy.

    Args:
        path: The session's ``metadata.json``.
        session_id: The session the folder belongs to.
        require_readable: Propagate read errors other than an absent file before changing the selected branch.
    """
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        if require_readable:
            raise
        return None
    return _parse_session_metadata(text, session_id)


def read_indexed_metadata(folder: Path, session_id: str) -> tuple[SessionMetadata, int] | None:
    """Read a bounded existing index without following links or attempting repair."""
    if folder.is_symlink():
        return None
    try:
        text, stamp = read_small_file(folder / SESSION_METADATA_FILE, 64 * 1024)
    except OSError:
        return None
    found = _parse_session_metadata(text, session_id)
    return None if found is None else (found, stamp.st_mtime_ns)


def read_saved_metadata(folder: Path, session_id: str) -> tuple[SessionMetadata, bool] | None:
    """Read a saved observation; stat the conversation for freshness, never open it.

    A metadata file written with a measured context records the conversation revision it was measured at
    (:attr:`SessionMetadata.context_revision`), so an unrelated rewrite of the index — a rename, a permission
    change, the cache tally — cannot make an observation of another branch look current. A context saved
    before that revision existed can only be checked for being older than its conversation: it is reported as
    ``outdated`` when it is, and otherwise trusted as a historical observation whose freshness cannot be proven
    (see :class:`~zettcode.sdk.types.SavedSessionUsage`).
    """
    indexed = read_indexed_metadata(folder, session_id)
    if indexed is None:
        return None
    metadata, written = indexed
    try:
        stamp = (folder / STORE_FILE).lstat()
    except OSError:
        return None
    if not stat.S_ISREG(stamp.st_mode):
        return None
    revision = metadata.context_revision
    outdated = stamp.st_mtime_ns > written if revision is None else revision != (stamp.st_mtime_ns, stamp.st_size)
    return metadata, outdated


def _parse_session_metadata(text: bytes, session_id: str) -> SessionMetadata | None:
    try:
        found = SessionMetadata.model_validate_json(text)
    except ValidationError:
        return None
    if found.version != SESSION_METADATA_VERSION or found.session_id != session_id:
        return None
    return found


def _replace_and_sync(source: str, target: Path) -> None:
    if sys.platform == "win32":
        # os.replace uses MoveFileExW without WRITE_THROUGH. The new head is not allowed to reach
        # disk before this replacement, so explicitly wait for the Windows filesystem as well.
        import ctypes
        from ctypes import wintypes

        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        replace_existing, write_through = 0x1, 0x8
        if not move(source, os.fspath(target), replace_existing | write_through):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    os.replace(source, target)
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_session_metadata(
    path: Path,
    metadata: SessionMetadata,
    *,
    durable: bool = False,
    repair: bool = False,
    update: Callable[[SessionMetadata], SessionMetadata] | None = None,
) -> bool:
    """Replace a session's metadata file whole, and report whether it was written.

    The new text goes to a temporary file in the same folder and is renamed over the old one,
    so a reader never sees half of a write and two writers cannot interleave their bytes. A
    failure — a read-only store, a full disk — returns ``False``. When ``durable`` is set,
    success also means the replacement reached the filesystem. An update reads the current row
    under the lock before changing fields, with ``metadata`` as the fallback if the row is missing.
    A repair checks for a valid row under that same lock so it cannot overwrite a newer row.
    """
    temporary: str | None = None
    replaced = False
    lock = SingletonLock(path.with_suffix(".lock"))
    try:
        if not lock.acquire(wait=2.0):
            return False
        if repair or update is not None:
            current = read_session_metadata(path, metadata.session_id, require_readable=True)
            if repair and current is not None:
                return False
            if update is not None:
                metadata = update(current or metadata)
        text = json.dumps(metadata.model_dump(mode="json"), ensure_ascii=False, allow_nan=False, sort_keys=True)
        payload = (text + "\n").encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False)
        temporary = handle.name
        with handle:
            handle.write(payload)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        if durable:
            _replace_and_sync(temporary, path)
        else:
            os.replace(temporary, path)
        replaced = True
    except OSError:
        return False
    finally:
        if temporary is not None and not replaced:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
        lock.release()
    return True


# -- the log this replaced: read, to carry old sessions over ---------------------------------


class MetadataKind(StrEnum):
    """Discriminator values of the old log's records, written as ``kind``."""

    SESSION = "session"
    ACTIVITY = "activity"
    TITLE = "title"


class SessionStarted(BaseModel):
    """A session's first record in the old log: when its conversation began."""

    kind: Literal[MetadataKind.SESSION] = MetadataKind.SESSION
    session_id: str
    created_at: datetime


class SessionActivity(BaseModel):
    """One activity stamp in the old log: the newest one is the session's last change."""

    kind: Literal[MetadataKind.ACTIVITY] = MetadataKind.ACTIVITY
    session_id: str
    updated_at: datetime


class SessionTitle(BaseModel):
    """One display title in the old log; the newest line for a session replaces the earlier ones."""

    kind: Literal[MetadataKind.TITLE] = MetadataKind.TITLE
    session_id: str
    title: str


MetadataRecord: TypeAlias = Annotated[SessionStarted | SessionActivity | SessionTitle, Field(discriminator="kind")]
# The alias is a ``TypeForm`` pydantic accepts; mypy 1.20 does not read an ``Annotated`` union as one.
METADATA: TypeAdapter[SessionStarted | SessionActivity | SessionTitle] = TypeAdapter(cast(Any, MetadataRecord))


def read_metadata(path: Path, *, max_bytes: int | None = None) -> list[SessionInfo]:
    """Fold the old log into one row per session, newest activity first.

    Args:
        path: The log; a missing file is an empty log, not an error.
        max_bytes: If set, read only a regular log no larger than this bound.

    Returns:
        Every session the log describes. Activity and title lines whose session
        line is absent are ignored, so a truncated or edited file can never
        invent a session.

    Raises:
        ValueError: A line other than the last is damaged.
    """
    rows: dict[str, SessionInfo] = {}
    if max_bytes is None:
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
    else:
        try:
            text, _ = read_small_file(path, max_bytes)
        except FileNotFoundError:
            return []
        lines = text.decode("utf-8").splitlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = METADATA.validate_json(line)
        except ValidationError as error:
            if all(not rest.strip() for rest in lines[index + 1 :]):
                break  # A crash can tear the line being appended; the rest is intact.
            raise ValueError(f"Corrupt metadata file {path.name} at line {index + 1}") from error
        match record:
            case SessionStarted():
                rows[record.session_id] = SessionInfo(record.session_id, None, record.created_at, record.created_at)
            case SessionActivity() if (row := rows.get(record.session_id)) is not None:
                rows[record.session_id] = replace(row, updated_at=max(row.updated_at, record.updated_at))
            case SessionTitle() if (row := rows.get(record.session_id)) is not None:
                rows[record.session_id] = replace(row, title=record.title)
    sessions = list(rows.values())
    sessions.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
    return sessions


def _epoch_seconds(moment: datetime) -> float | None:
    """Convert a stored datetime to UTC epoch seconds, tolerating naive or out-of-range values."""
    aware = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
    try:
        return aware.timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def indexed_session_entries(
    root: Path,
) -> Iterator[tuple[str | None, str, str | None, SessionMetadata | None, float | None]]:
    """Yield workspace, ID, title, metadata and last-activity epoch seconds without opening transcripts.

    The old workspace log can supply a title and activity timestamp but never a parent. Do not use the regular
    session listing here: it repairs missing metadata as a side effect.
    """
    for folder in workspace_folders(root):
        workspace = read_workspace_owner(folder)
        legacy: dict[str, tuple[str | None, float | None]] | None = None
        for session in workspace_folders(folder):
            session_id = session.name
            if not SAFE_SESSION_ID.fullmatch(session_id) or ".." in session_id:
                continue
            conversation = session / STORE_FILE
            try:
                stamp = conversation.lstat()
                if not stat.S_ISREG(stamp.st_mode):
                    continue
            except OSError:
                continue
            file_mtime = stamp.st_mtime_ns / 1e9
            metadata = read_session_metadata(session / SESSION_METADATA_FILE, session_id)
            if metadata is not None:
                recorded = _epoch_seconds(metadata.updated_at)
                updated_at = max(recorded, file_mtime) if recorded is not None else file_mtime
                yield workspace, session_id, metadata.title, metadata, updated_at
                continue
            if legacy is None:
                try:
                    legacy = {
                        row.session_id: (row.title, _epoch_seconds(row.updated_at))
                        for row in read_metadata(folder / METADATA_FILE)
                    }
                except (OSError, OverflowError, ValueError):
                    legacy = {}
            if session_id in legacy:
                title, legacy_updated = legacy[session_id]
                updated_at = max(legacy_updated, file_mtime) if legacy_updated is not None else file_mtime
                yield workspace, session_id, title, None, updated_at


def indexed_sessions(root: Path) -> Iterator[tuple[str | None, str, str | None, SessionMetadata | None]]:
    """Yield workspace, ID, title and any current-format metadata without opening transcripts.

    The old workspace log can supply a title but never a parent. Do not use the regular session
    listing here: it repairs missing metadata as a side effect.
    """
    for workspace, session_id, title, metadata, _ in indexed_session_entries(root):
        yield workspace, session_id, title, metadata
