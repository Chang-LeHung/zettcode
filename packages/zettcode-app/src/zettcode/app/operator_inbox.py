"""Local operator notes and choices. This store has no authority over an agent or its permissions."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_SCHEMA = """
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


class InboxStore:
    """Independent of workspaces and sessions. Call on a worker thread from a running TUI."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            override = os.getenv("ZETTCODE_INBOX_DB")
            path = Path(override) if override else Path.home() / ".zettcode" / "inbox.sqlite3"
        self.path = path.expanduser().absolute()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        try:
            self.path.stat()
        except FileNotFoundError:
            yield None
            return
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            # A concurrent first post can have created the file but not committed the schema yet.
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'inbox'").fetchone()
            yield db if exists else None

    def pending_count(self) -> int:
        """Count pending items without creating an inbox."""
        with self._read() as db:
            return int(db.execute("SELECT count(*) FROM inbox WHERE status = 'pending'").fetchone()[0]) if db else 0

    def items(self) -> tuple[InboxItem, ...]:
        """Read pending first, newest first within each status."""
        with self._read() as db:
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
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute(_SCHEMA)
            result = db.execute(
                "INSERT INTO inbox (title, body, markdown, options) VALUES (?, ?, ?, ?)",
                (title, body, markdown, json.dumps(options)),
            )
            assert result.lastrowid is not None
            return result.lastrowid

    def handle(self, item_id: int, selection: int | None = None) -> bool:
        """Record a choice (or mark a note handled) once. False means no pending item was changed."""
        # mode=rw refuses a missing file instead of making an empty database during an answer.
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=1)) as db, db:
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
