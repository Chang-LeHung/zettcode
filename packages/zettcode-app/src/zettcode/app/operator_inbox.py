"""Local operator notes and approval receipts. This store has no authority over an agent or its permissions."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator

ReplyKind = Literal["approval", "question", "choice", "note"]

_NOTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    markdown INTEGER NOT NULL,
    options TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'handled')),
    selection INTEGER CHECK (status = 'handled' OR selection IS NULL),
    handled_at TEXT
)
"""
APPROVAL_HISTORY_LIMIT = 200
REPLY_HISTORY_LIMIT = 200
_RECENT_RECEIPTS_INDEX = """
CREATE INDEX IF NOT EXISTS approval_receipts_recent ON approval_receipts (decided_at DESC, session_id, request_id)
"""
_RECEIPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS approval_receipts (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    full_access INTEGER NOT NULL DEFAULT 0 CHECK (full_access IN (0, 1)),
    PRIMARY KEY (session_id, request_id)
)
"""
_REPLY_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('approval', 'question', 'choice', 'note')),
    title TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'answered',
    session_id TEXT NOT NULL DEFAULT '',
    session_title TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT '',
    workspace TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL
)
"""
_RECENT_REPLIES_INDEX = """
CREATE INDEX IF NOT EXISTS reply_history_recent ON reply_history (decided_at DESC, id DESC)
"""


@dataclass(frozen=True, slots=True)
class InboxItem:
    """A note, optionally with a list of labels and a recorded choice index."""

    id: int
    title: str
    body: str
    markdown: bool
    options: tuple[str, ...]
    pending: bool
    selection: int | None
    handled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApprovalReceipt:
    """An acknowledged live inbox decision, not a pending request or a permission grant.

    ``allowed`` is the deny/allow outcome; ``full_access`` distinguishes a harness
    approval answered with Full access from a one-call approval. Older rows read
    as ``False`` because their schema only recorded the allow outcome.
    """

    session_id: str
    request_id: str
    decided_at: datetime
    allowed: bool
    full_access: bool = False


@dataclass(frozen=True, slots=True)
class ReplyHistoryEntry:
    """Read-only record of an operator reply (approval, question, live choice, or local note)."""

    dedup_key: str
    kind: ReplyKind
    title: str
    prompt: str
    answer: str
    outcome: str
    decided_at: datetime
    session_id: str = ""
    session_title: str = ""
    harness: str = ""
    workspace: str = ""
    id: int = 0


class InboxStore:
    """Per-user display data shared across workspaces. Call on a worker thread from a running TUI."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            override = os.getenv("ZETTCODE_INBOX_DB")
            path = Path(override) if override else Path.home() / ".zettcode" / "inbox.sqlite3"
        self.path = path.expanduser().absolute()
        self._pending_cache: tuple[tuple[int, int, int, int] | None, int] | None = None

    def _stat_key(self) -> tuple[int, int, int, int] | None:
        """Return ``(db_mtime_ns, db_size, wal_mtime_ns, wal_size)`` or ``None`` if absent."""
        try:
            db_st = self.path.stat()
        except FileNotFoundError:
            return None
        wal_path = Path(f"{self.path}-wal")
        try:
            wal_st = wal_path.stat()
            wal_key = (wal_st.st_mtime_ns, wal_st.st_size)
        except FileNotFoundError:
            wal_key = (0, 0)
        return (db_st.st_mtime_ns, db_st.st_size, wal_key[0], wal_key[1])

    @contextmanager
    def _read(self, table: str) -> Iterator[sqlite3.Connection | None]:
        try:
            self.path.stat()
        except FileNotFoundError:
            yield None
            return
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            # A concurrent first write can have created the file but not committed the schema yet.
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
            yield db if exists else None

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            else:
                if db.in_transaction:
                    db.execute("COMMIT")

    def pending_count(self) -> int:
        """Count pending items without creating an inbox or opening SQLite when files are unchanged."""
        key = self._stat_key()
        if key is None:
            self._pending_cache = (None, 0)
            return 0
        cached = self._pending_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        with self._read("inbox") as db:
            count = int(db.execute("SELECT count(*) FROM inbox WHERE status = 'pending'").fetchone()[0]) if db else 0
        self._pending_cache = (key, count)
        return count

    def items(self, *, handled_limit: int = REPLY_HISTORY_LIMIT + 1) -> tuple[InboxItem, ...]:
        """Read all pending items plus up to ``handled_limit`` handled notes (newest ID first within each status)."""
        with self._read("inbox") as db:
            if db is None:
                return ()
            columns = {column[1] for column in db.execute("PRAGMA table_info(inbox)")}
            handled_col = "handled_at" if "handled_at" in columns else "NULL AS handled_at"
            pending_rows = list(
                db.execute(
                    f"SELECT id, title, body, markdown, options, status, selection, {handled_col} "
                    "FROM inbox WHERE status = 'pending' ORDER BY id DESC"
                )
            )
            handled_rows = list(
                db.execute(
                    f"SELECT id, title, body, markdown, options, status, selection, {handled_col} "
                    "FROM inbox WHERE status != 'pending' ORDER BY id DESC LIMIT ?",
                    (handled_limit,),
                )
            )
            return tuple(
                InboxItem(
                    id_,
                    title,
                    body,
                    bool(markdown),
                    tuple(json.loads(options)),
                    status == "pending",
                    choice,
                    datetime.fromisoformat(handled_at) if handled_at else None,
                )
                for id_, title, body, markdown, options, status, choice, handled_at in (*pending_rows, *handled_rows)
            )

    def reply_history(self, limit: int = REPLY_HISTORY_LIMIT + 1) -> tuple[ReplyHistoryEntry, ...]:
        """Read up to ``limit`` recent replied messages without creating a table or database."""
        with self._read("reply_history") as db:
            if db is None:
                return ()
            rows = db.execute(
                "SELECT id, dedup_key, kind, title, prompt, answer, outcome, "
                "session_id, session_title, harness, workspace, decided_at "
                "FROM reply_history ORDER BY decided_at DESC, id DESC LIMIT ?",
                (limit,),
            )
            return tuple(
                ReplyHistoryEntry(
                    dedup_key=dedup_key or f"reply:{row_id}",
                    kind=kind,
                    title=title,
                    prompt=prompt,
                    answer=answer,
                    outcome=outcome,
                    decided_at=datetime.fromisoformat(decided_at),
                    session_id=session_id,
                    session_title=session_title,
                    harness=harness,
                    workspace=workspace,
                    id=row_id,
                )
                for (
                    row_id,
                    dedup_key,
                    kind,
                    title,
                    prompt,
                    answer,
                    outcome,
                    session_id,
                    session_title,
                    harness,
                    workspace,
                    decided_at,
                ) in rows
            )

    def record_reply(self, entry: ReplyHistoryEntry) -> None:
        """Persist one replied message record (deduplicated by ``dedup_key`` and bounded to recent rows)."""
        with self._write() as db:
            db.execute(_REPLY_HISTORY_SCHEMA)
            db.execute(_RECENT_REPLIES_INDEX)
            db.execute(
                "INSERT INTO reply_history "
                "(dedup_key, kind, title, prompt, answer, outcome, session_id, session_title, harness, workspace, decided_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dedup_key) DO NOTHING",
                (
                    entry.dedup_key,
                    entry.kind,
                    entry.title[:240],
                    entry.prompt[:8_000],
                    entry.answer[:2_000],
                    entry.outcome[:40],
                    entry.session_id[:160],
                    entry.session_title[:200],
                    entry.harness[:64],
                    entry.workspace[:240],
                    entry.decided_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                ),
            )
            db.execute(
                "DELETE FROM reply_history WHERE id NOT IN "
                "(SELECT id FROM reply_history ORDER BY decided_at DESC, id DESC LIMIT ?)",
                (REPLY_HISTORY_LIMIT * 2,),
            )

    def approval_receipts(self) -> tuple[ApprovalReceipt, ...]:
        """Read up to APPROVAL_HISTORY_LIMIT recent decisions without creating a table or an inbox."""
        with self._read("approval_receipts") as db:
            if db is None:
                return ()
            columns = {column[1] for column in db.execute("PRAGMA table_info(approval_receipts)")}
            full_access = "full_access" if "full_access" in columns else "0 AS full_access"
            rows = db.execute(
                f"SELECT session_id, request_id, decided_at, allowed, {full_access} FROM approval_receipts "
                "ORDER BY decided_at DESC, session_id, request_id LIMIT ?",
                (APPROVAL_HISTORY_LIMIT,),
            )
            return tuple(
                ApprovalReceipt(session_id, request_id, datetime.fromisoformat(decided_at), bool(allowed), bool(full))
                for session_id, request_id, decided_at, allowed, full in rows
            )

    def has_more_receipts(self, limit: int = APPROVAL_HISTORY_LIMIT) -> bool:
        """Return whether more than ``limit`` approval receipts exist on disk without reading them all."""
        with self._read("approval_receipts") as db:
            if db is None:
                return False
            return db.execute("SELECT 1 FROM approval_receipts LIMIT 1 OFFSET ?", (limit,)).fetchone() is not None

    def record_approval(self, receipt: ApprovalReceipt) -> None:
        """Keep the first receipt for an exact session/request pair across writers."""
        with self._write() as db:
            db.execute(_RECEIPTS_SCHEMA)
            columns = {column[1] for column in db.execute("PRAGMA table_info(approval_receipts)")}
            if "full_access" not in columns:
                # Keep a pre-Full-access inbox usable: earlier receipts were one-call approvals or denials.
                db.execute(
                    "ALTER TABLE approval_receipts ADD COLUMN full_access INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (full_access IN (0, 1))"
                )
            db.execute(_RECENT_RECEIPTS_INDEX)
            db.execute(
                "INSERT INTO approval_receipts (session_id, request_id, decided_at, allowed, full_access) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id, request_id) DO NOTHING",
                (
                    receipt.session_id,
                    receipt.request_id,
                    receipt.decided_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                    int(receipt.allowed),
                    int(receipt.allowed and receipt.full_access),
                ),
            )

    def post(self, title: str, body: str, *, markdown: bool = False, options: tuple[str, ...] = ()) -> int:
        """Post display data only. Arguments are never interpreted as commands or callbacks."""
        if not title.strip() or len(title) > 120 or not title.isprintable():
            raise ValueError("Give the inbox item a single-line title of 1–120 characters.")
        if not body.strip() or len(body) > 32_000:
            raise ValueError("Give the inbox item a body of 1–32,000 characters.")
        if len(options) > 12 or any(
            not label.strip() or len(label) > 100 or not label.isprintable() for label in options
        ):
            raise ValueError("Give at most 12 options, each a single-line label of 1–100 characters.")
        with self._write() as db:
            db.execute(_NOTES_SCHEMA)
            result = db.execute(
                "INSERT INTO inbox (title, body, markdown, options) VALUES (?, ?, ?, ?)",
                (title, body, markdown, json.dumps(options)),
            )
            assert result.lastrowid is not None
            return result.lastrowid

    def handle(self, item_id: int, selection: int | None = None) -> bool:
        """Record a choice (or mark a note handled) once. False means no pending item was changed."""
        # mode=rw refuses a missing file instead of making an empty database during an answer.
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=5)) as db, db:
            row = db.execute("SELECT options FROM inbox WHERE id = ? AND status = 'pending'", (item_id,)).fetchone()
            if row is None:
                return False
            options = json.loads(row[0])
            if selection is None and options or selection is not None and not 0 <= selection < len(options):
                raise ValueError("Choose one of the item's options, or mark a note without options handled.")
            columns = {column[1] for column in db.execute("PRAGMA table_info(inbox)")}
            if "handled_at" not in columns:
                db.execute("ALTER TABLE inbox ADD COLUMN handled_at TEXT")
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            updated = db.execute(
                "UPDATE inbox SET status = 'handled', selection = ?, handled_at = ? WHERE id = ? AND status = 'pending'",
                (selection, now, item_id),
            )
            return updated.rowcount == 1
