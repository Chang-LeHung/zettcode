"""Local operator notes and approval receipts. This store has no authority over an agent or its permissions."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_NOTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    markdown INTEGER NOT NULL,
    options TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'handled')),
    selection INTEGER CHECK (status = 'handled' OR selection IS NULL)
)
"""
APPROVAL_HISTORY_LIMIT = 200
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

    def items(self) -> tuple[InboxItem, ...]:
        """Read pending first, newest first within each status."""
        with self._read("inbox") as db:
            if db is None:
                return ()
            rows = db.execute(
                "SELECT id, title, body, markdown, options, status, selection "
                "FROM inbox ORDER BY status = 'pending' DESC, id DESC"
            )
            return tuple(
                InboxItem(id_, title, body, bool(markdown), tuple(json.loads(options)), status == "pending", choice)
                for id_, title, body, markdown, options, status, choice in rows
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
            updated = db.execute(
                "UPDATE inbox SET status = 'handled', selection = ? WHERE id = ? AND status = 'pending'",
                (selection, item_id),
            )
            return updated.rowcount == 1
