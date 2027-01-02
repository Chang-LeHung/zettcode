"""What the broker remembers: the messages that passed through it, and the groups sessions have formed.

SQLite from the standard library, one file beside the broker's note (``broker.db``), opened in write-ahead mode so that
a second process reading it (``sqlite3 broker.db``) does not block the broker. The hub calls it from the event loop.
Almost every statement is a single indexed lookup or insert, so it is not worth a thread. The exceptions are the reads
that cover a stretch of history — :meth:`~Store.window` (a replay, up to :data:`MAX_WINDOW` messages) and the first
:meth:`~Store.edges` — which take a fraction of a second to a couple of seconds on a full file and so hold up every
session's sends meanwhile; the first is counted when the file is opened, before any session is served, and the replay
is a request a person makes on purpose.

A message is stored once it has been handed over, with the names its sender and recipient had at that moment: the
roster only lists sessions that are connected, and a history that could not say who ``@parser`` was last week would be
of little use. Only the newest :data:`KEEP` messages are kept.

A store that cannot be opened or written must never stop messages from flowing, so the hub treats every failure here as
"nothing was remembered" (see :meth:`~.hub.Hub._remember`).
"""

from __future__ import annotations

import heapq
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from zettcode.wire import HARNESS_ZETTCODE

logger = logging.getLogger("zettcode.broker")

#: How many messages are kept; older ones are deleted as new ones arrive. Chat-sized messages fill a file of about 60 MB.
KEEP = 320_000

#: The most the file may hold, in bytes, whatever the number of messages: a message may be 32,000 characters, so the count
#: alone allows gigabytes. Past it the oldest quarter of the messages is deleted (see :meth:`Store.add_message`).
MAX_BYTES = 512 << 20

#: The most a single query returns.
MAX_ROWS = 2_000

#: The most messages a replay may read at once: the stretch it plays is read whole, not a page at a time.
MAX_WINDOW = 20_000

#: The incompatible shape of the file; changed when a layout change requires a rebuild (see :meth:`Store._versioned`).
SCHEMA_VERSION = 1

KIND_SESSION = "session"
KIND_GROUP = "group"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    from_id     TEXT NOT NULL,
    from_handle TEXT NOT NULL,
    from_title  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    to_id       TEXT NOT NULL,
    to_handle   TEXT NOT NULL,
    to_title    TEXT NOT NULL,
    recipients  TEXT NOT NULL,
    text        TEXT NOT NULL,
    via         TEXT NOT NULL,
    hops        INTEGER NOT NULL,
    mode        TEXT NOT NULL,
    status      TEXT NOT NULL,
    disposition TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (ts);
CREATE INDEX IF NOT EXISTS messages_pair ON messages (kind, from_id, to_id);
CREATE INDEX IF NOT EXISTS messages_group ON messages (kind, to_id, id);
CREATE TABLE IF NOT EXISTS groups (
    name       TEXT PRIMARY KEY,
    created    REAL NOT NULL,
    created_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    name       TEXT NOT NULL,
    session_id TEXT NOT NULL,
    joined     REAL NOT NULL,
    PRIMARY KEY (name, session_id)
);
CREATE INDEX IF NOT EXISTS members_session ON members (session_id);
CREATE TABLE IF NOT EXISTS held (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    session_id TEXT NOT NULL,
    message_id INTEGER,
    payload    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS held_session ON held (session_id, id);
"""


def _wire(row: sqlite3.Row) -> dict[str, Any]:
    """Return a stored message as it goes over the wire (the shape the gateway's page reads)."""
    to: dict[str, Any] = (
        {"kind": KIND_GROUP, "name": row["to_id"]}
        if row["kind"] == KIND_GROUP
        else {"kind": KIND_SESSION, "session_id": row["to_id"], "handle": row["to_handle"], "title": row["to_title"]}
    )
    sender = {"session_id": row["from_id"], "handle": row["from_handle"], "title": row["from_title"]}
    if row["from_harness"]:
        sender["harness"] = row["from_harness"]
    if row["to_harness"]:
        to["harness"] = row["to_harness"]
    try:
        recipients = json.loads(row["recipients"])
    except ValueError:
        recipients = []
    return {
        "id": row["id"],
        "ts": row["ts"],
        "from": sender,
        "to": to,
        "recipients": recipients if isinstance(recipients, list) else [],
        "text": row["text"],
        "via": row["via"],
        "hops": row["hops"],
        "mode": row["mode"],
        "status": row["status"],
        "disposition": row["disposition"],
    }


class TooNew(OSError):
    """The file was written by a newer ZettCode than this one; it is left as it is and nothing is remembered in it."""


class Store:
    """The broker's memory.

    Args:
        path: The database file, or ``":memory:"`` for one that lives and dies with the process (the default of a hub
            nobody gave a file, which is every test).
        clock: Wall-clock seconds, injectable for tests.
        keep: How many messages to keep.
        max_bytes: The most the file may hold; see :data:`MAX_BYTES`.
    """

    def __init__(
        self, path: Path | str = ":memory:", *, clock: Any = time.time, keep: int = KEEP, max_bytes: int = MAX_BYTES
    ) -> None:
        self.clock = clock
        self.keep = keep
        self.max_bytes = max_bytes
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._db = self._connect()
        self._versioned()
        self._db.executescript(_SCHEMA)
        # These optional columns are additive: older brokers can still read and write the same history.
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(messages)")}
        for name in ("from_harness", "to_harness"):
            if name not in columns:
                self._db.execute(f"ALTER TABLE messages ADD COLUMN {name} TEXT")  # noqa: S608 - fixed names
        self._added = 0
        #: The totals :meth:`edges` returns, by pair of session ids, as ``[count, last]``. Counted when the file is
        #: opened, which is before any session is served, so that no look at the graph has to read every message.
        self._pairs: dict[tuple[str, str], list[float]] | None = None
        self.edges()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self._path), isolation_level=None, check_same_thread=False)
        db.row_factory = sqlite3.Row
        if str(self._path) != ":memory:":
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
        return db

    def _versioned(self) -> None:
        """Make the file this version's, or refuse it.

        A file of an older shape is discarded and made again: without that a column added later would make every
        insert fail, and the hub treats a failed insert as "not remembered", so the history would stop being written
        while the broker looked healthy. A file of a newer shape is never touched, because it was written by a newer
        ZettCode and holds a transcript this one cannot read: that is :class:`TooNew`.
        """
        have = self._db.execute("PRAGMA user_version").fetchone()[0]
        if have > SCHEMA_VERSION:
            self._db.close()
            raise TooNew(
                f"{self._path} was written by a newer ZettCode (layout {have}, this one reads {SCHEMA_VERSION})"
            )
        if have not in (0, SCHEMA_VERSION):
            logger.warning("store.rebuilt", extra={"was": have, "now": SCHEMA_VERSION, "path": str(self._path)})
            self._db.close()
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self._path}{suffix}").unlink(missing_ok=True)
            self._db = self._connect()
        self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        """Close the file; safe to call twice."""
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    # -- messages ---------------------------------------------------------------------------------
    def add_message(
        self,
        *,
        sender: tuple[str, str, str],
        kind: str,
        to: tuple[str, str, str],
        recipients: list[str],
        text: str,
        via: str,
        hops: int,
        mode: str,
        status: str,
        disposition: str,
        from_harness: str = HARNESS_ZETTCODE,
        to_harness: str | None = None,
    ) -> dict[str, Any]:
        """Remember a message and return it as it goes over the wire.

        Args:
            sender: Its session id, handle and title.
            kind: :data:`KIND_SESSION` or :data:`KIND_GROUP`.
            to: The recipient's session id, handle and title; for a group its name twice and an empty title.
            recipients: The session ids that took it.
        """
        now = float(self.clock())
        cursor = self._db.execute(
            "INSERT INTO messages (ts, from_id, from_handle, from_title, kind, to_id, to_handle, to_title,"
            " recipients, text, via, hops, mode, status, disposition, from_harness, to_harness)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                now,
                *sender,
                kind,
                *to,
                json.dumps(recipients),
                text,
                via,
                hops,
                mode,
                status,
                disposition,
                from_harness if from_harness != HARNESS_ZETTCODE else None,
                to_harness if kind == KIND_SESSION and to_harness != HARNESS_ZETTCODE else None,
            ),
        )
        row_id = cursor.lastrowid
        self._added += 1
        if kind == KIND_SESSION and self._pairs is not None:
            pair = self._pairs.setdefault(tuple(sorted((sender[0], to[0]))), [0, now])  # type: ignore[arg-type]
            pair[0] += 1
            pair[1] = max(pair[1], now)
        if self._added % 200 == 0:
            self._db.execute("DELETE FROM messages WHERE id <= (SELECT MAX(id) FROM messages) - ?", (self.keep,))
            for _ in range(8):
                if self._size() <= self.max_bytes:
                    break
                # The count did not keep the file small (long messages): drop the oldest quarter of what is left, and
                # look again. Bounded, so a budget smaller than one message cannot loop.
                self._db.execute(
                    "DELETE FROM messages WHERE id <= (SELECT MAX(id) - (MAX(id) - MIN(id)) / 4 FROM messages)"
                )
        wire_to: dict[str, Any] = (
            {"kind": KIND_GROUP, "name": to[0]}
            if kind == KIND_GROUP
            else {"kind": KIND_SESSION, "session_id": to[0], "handle": to[1], "title": to[2]}
        )
        wire_sender: dict[str, Any] = {"session_id": sender[0], "handle": sender[1], "title": sender[2]}
        if from_harness != HARNESS_ZETTCODE and from_harness:
            wire_sender["harness"] = from_harness
        if kind == KIND_SESSION and to_harness and to_harness != HARNESS_ZETTCODE:
            wire_to["harness"] = to_harness
        return {
            "id": row_id,
            "ts": now,
            "from": wire_sender,
            "to": wire_to,
            "recipients": list(recipients),
            "text": text,
            "via": via,
            "hops": hops,
            "mode": mode,
            "status": status,
            "disposition": disposition,
        }

    def _size(self) -> int:
        """Return the bytes of the file that hold something: pages in use, not the pages deleted rows left free."""
        pages = self._db.execute("PRAGMA page_count").fetchone()[0]
        free = self._db.execute("PRAGMA freelist_count").fetchone()[0]
        size = self._db.execute("PRAGMA page_size").fetchone()[0]
        return int((pages - free) * size)

    def _one(self, row_id: int | None) -> dict[str, Any]:
        row = self._db.execute("SELECT * FROM messages WHERE id = ?", (row_id,)).fetchone()
        return _wire(row)

    # -- messages that are waiting for room ------------------------------------------------------
    def hold(self, session_id: str, payload: dict[str, Any]) -> int:
        """Keep a message for a session whose inbox is full, and return the id of the row that holds it."""
        cursor = self._db.execute(
            "INSERT INTO held (ts, session_id, message_id, payload) VALUES (?,?,NULL,?)",
            (float(self.clock()), session_id, json.dumps(payload)),
        )
        return int(cursor.lastrowid or 0)

    def link_held(self, held_id: int, message_id: int) -> None:
        """Say which history row a held message is, so that delivering it can update that row.

        Done after the history row is written, so a failure here leaves a held message that is delivered without its
        history row ever saying so: that row stays ``held`` until a broker starts and calls :meth:`expire_orphans`,
        which marks it ``unconfirmed``. The cost of the second write is that honest, if coarse, answer.
        """
        self._db.execute("UPDATE held SET message_id = ? WHERE id = ?", (message_id, held_id))

    def held_count(self, session_id: str | None = None) -> int:
        """Return how many messages are held, for one session or for all."""
        if session_id is None:
            return int(self._db.execute("SELECT COUNT(*) FROM held").fetchone()[0])
        return int(self._db.execute("SELECT COUNT(*) FROM held WHERE session_id = ?", (session_id,)).fetchone()[0])

    def next_held(self, session_id: str) -> dict[str, Any] | None:
        """Return the oldest message held for a session as ``{"id", "message_id", "message"}``, or ``None``."""
        row = self._db.execute(
            "SELECT id, message_id, payload FROM held WHERE session_id = ? ORDER BY id LIMIT 1", (session_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            message = json.loads(row["payload"])
        except ValueError:
            message = None
        return {"id": row["id"], "message_id": row["message_id"], "message": message}

    def release_held(self, held_id: int) -> None:
        """Forget a held message: it was delivered, or will never be."""
        self._db.execute("DELETE FROM held WHERE id = ?", (held_id,))

    def expire_held(self, before: float) -> list[tuple[int, int | None]]:
        """Delete the held messages written before ``before`` and return them as ``(row id, history id)``.

        A session that never returns would otherwise keep its rows, and count against the broker's total, for ever.
        """
        rows = self._db.execute("SELECT id, message_id FROM held WHERE ts < ?", (before,)).fetchall()
        self._db.execute("DELETE FROM held WHERE ts < ?", (before,))
        return [(row["id"], row["message_id"]) for row in rows]

    def expire_orphans(self) -> None:
        """Mark the stored messages that say ``held`` while nothing is held for them as ``unconfirmed``.

        Not ``expired``: a held row whose link to its history row was lost (``link_held`` failed) is still waiting and
        may yet be delivered, so all that is known of the history row is that how it ended was not written down.
        """
        self._db.execute(
            "UPDATE messages SET status = 'unconfirmed', disposition = 'unlinked' WHERE status = 'held'"
            " AND id NOT IN (SELECT message_id FROM held WHERE message_id IS NOT NULL)"
        )

    def set_delivery(self, message_id: int, status: str, disposition: str) -> dict[str, Any] | None:
        """Change how a stored message ended up (a held one is delivered later); return it, or ``None`` if it is gone."""
        self._db.execute(
            "UPDATE messages SET status = ?, disposition = ? WHERE id = ?", (status, disposition, message_id)
        )
        row = self._db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return None if row is None else _wire(row)

    def _page(self, where: str, args: tuple[Any, ...], limit: int, before: int | None) -> list[dict[str, Any]]:
        """Return the newest ``limit`` messages that match, oldest first; ``before`` is the id to page back from."""
        limit = max(1, min(int(limit), MAX_ROWS))
        clause = f"({where})" + (" AND id < ?" if before is not None else "")
        rows = self._db.execute(
            f"SELECT * FROM messages WHERE {clause} ORDER BY id DESC LIMIT ?",  # noqa: S608 - fixed fragments
            (*args, *(() if before is None else (before,)), limit),
        ).fetchall()
        return [_wire(row) for row in reversed(rows)]

    def between(self, a: str, b: str, *, limit: int = 20, before: int | None = None) -> list[dict[str, Any]]:
        """Return the one-to-one messages the two sessions exchanged."""
        return self._page(
            "kind = 'session' AND ((from_id = ? AND to_id = ?) OR (from_id = ? AND to_id = ?))",
            (a, b, b, a),
            limit,
            before,
        )

    def in_group(self, name: str, *, limit: int = 20, before: int | None = None) -> list[dict[str, Any]]:
        """Return what was said in a group."""
        return self._page("kind = 'group' AND to_id = ?", (name,), limit, before)

    def involving(self, session_id: str, *, limit: int = 20, before: int | None = None) -> list[dict[str, Any]]:
        """Return every one-to-one message a session sent or received."""
        return self._page("kind = 'session' AND (from_id = ? OR to_id = ?)", (session_id, session_id), limit, before)

    def recent(self, *, limit: int = 50, brief: bool = False) -> list[dict[str, Any]]:
        """Return the newest messages of any kind, oldest first.

        With ``brief``, the message body and delivery details are left out of each row: a graph of who talked to
        whom keeps the id, time, sender, target and recipients and not the transcript it would have to serialize.
        """
        entries = self._page("1", (), limit, None)
        if not brief:
            return entries
        return [{key: entry[key] for key in ("id", "ts", "from", "to", "recipients")} for entry in entries]

    def before(self, before: int, limit: int) -> list[dict[str, Any]]:
        """Return the newest ``limit`` messages with an id below ``before``, oldest first."""
        return self._page("1", (), limit, before)

    def has_before(self, row_id: int) -> bool:
        """Return whether any message is stored with an id below ``row_id``."""
        return self._db.execute("SELECT 1 FROM messages WHERE id < ? LIMIT 1", (row_id,)).fetchone() is not None

    def has_group_before(self, name: str, row_id: int) -> bool:
        """Return whether the group has a message stored with an id below ``row_id``."""
        found = self._db.execute(
            "SELECT 1 FROM messages WHERE kind = 'group' AND to_id = ? AND id < ? LIMIT 1", (name, row_id)
        )
        return found.fetchone() is not None

    def window(self, since: float, until: float, *, limit: int = MAX_ROWS) -> list[dict[str, Any]]:
        """Return the messages sent in ``[since, until]``, oldest first: what a replay of the past is drawn from.

        When more than ``limit`` fall in the window the newest ones are returned, and ``limit`` is at most
        :data:`MAX_WINDOW`: a replay is drawn from the whole stretch at once, so it may read far more than a page.
        """
        limit = max(1, min(int(limit), MAX_WINDOW))
        rows = self._db.execute(
            "SELECT * FROM messages WHERE ts >= ? AND ts <= ? ORDER BY id DESC LIMIT ?", (since, until, limit)
        ).fetchall()
        return [_wire(row) for row in reversed(rows)]

    def span(self) -> tuple[float, float] | None:
        """Return the times of the oldest and the newest message, or ``None`` when there are none."""
        row = self._db.execute("SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM messages").fetchone()
        return None if row["lo"] is None else (row["lo"], row["hi"])

    def session_by_handle(self, handle: str) -> str | None:
        """Return the id of the session that last went by a handle, or ``None``."""
        row = self._db.execute(
            "SELECT CASE WHEN from_handle = ?1 THEN from_id ELSE to_id END AS sid FROM messages"
            " WHERE from_handle = ?1 OR (kind = 'session' AND to_handle = ?1) ORDER BY id DESC LIMIT 1",
            (handle,),
        ).fetchone()
        return None if row is None else row["sid"]

    def _seed_pairs(self) -> dict[tuple[str, str], list[float]]:
        """Return the counted pairs, counting them from the file the first time."""
        if self._pairs is None:
            self._pairs = {
                (row["a"], row["b"]): [row["count"], row["last"]]
                for row in self._db.execute(
                    "SELECT MIN(from_id, to_id) AS a, MAX(from_id, to_id) AS b, COUNT(*) AS count, MAX(ts) AS last"
                    " FROM messages WHERE kind = 'session' GROUP BY 1, 2"
                )
            }
        return self._pairs

    def edges(self) -> list[dict[str, Any]]:
        """Return, for each pair of sessions that exchanged messages, how many and when last.

        The totals are counted once, from the messages the file holds, and then kept up to date as messages are added:
        counting them again for every look at the graph would read every message there is, which is most of a second
        for a full history. They are not taken back when old messages are deleted, so a total is what this broker has
        handled since it opened the file, plus what the file held then.

        A pair is one entry whichever way the messages went: the key is the two ids, lowest first.
        """
        newest = heapq.nlargest(500, self._seed_pairs().items(), key=lambda item: item[1][1])
        return [{"a": a, "b": b, "count": int(total[0]), "last": total[1]} for (a, b), total in newest]

    def recent_edges(self, window: int) -> tuple[list[dict[str, Any]], bool]:
        """Return the pairs of the newest ``window`` one-to-one messages, and whether older ones are stored.

        ``count`` is what the two said in that stretch of messages and ``total`` what they have said since the file
        was opened — one call, one answer: a page that widens its stretch must not be told two different things about
        the same moment, which is why the pairs and ``more`` come back from one call rather than from two a message
        could land between. A pair is one entry whichever way the messages went, and ``more`` is whether anything is
        stored before the stretch, so the page knows when widening has nothing left to find. The stretch is read from
        the file every time (it is a page or so of messages), while the totals come from the cache.

        ``window`` is a count of messages and is read as at least one: SQLite takes a negative ``LIMIT`` as no limit
        at all, which would answer with the whole history while claiming to be a stretch of it.
        """
        window = max(1, int(window))
        counted = self._db.execute(
            "SELECT MIN(from_id, to_id) AS a, MAX(from_id, to_id) AS b, COUNT(*) AS count, MAX(ts) AS last"
            " FROM (SELECT from_id, to_id, ts FROM messages WHERE kind = 'session' ORDER BY id DESC LIMIT ?)"
            " GROUP BY 1, 2",
            (window,),
        ).fetchall()
        pairs = self._seed_pairs()
        recent = [
            {
                "a": row["a"],
                "b": row["b"],
                "count": int(row["count"]),
                "total": int(pairs.get((row["a"], row["b"]), [row["count"]])[0]),
                "last": row["last"],
            }
            for row in counted
        ]
        recent.sort(key=lambda pair: -pair["last"])
        return recent, self._has_older_than(window)

    def _has_older_than(self, window: int) -> bool:
        """Return whether one-to-one messages older than the newest ``window`` ones are stored."""
        found = self._db.execute(
            "SELECT 1 FROM messages WHERE kind = 'session' ORDER BY id DESC LIMIT 1 OFFSET ?", (window,)
        ).fetchone()
        return found is not None

    def sessions_seen(self) -> int:
        """Return how many sessions this broker has recorded a one-to-one message for, either end counting once.

        It is the population a picture of the recent past is a slice of, so a page can say ``9 of 208 nodes`` instead
        of measuring that against the sessions connected at this moment — which a quiet session has long left. It is
        the cache's history, counted when the file was opened and kept up to date since, so it does not fall when old
        messages are trimmed out of the file: a session that once spoke here is still one of them.
        """
        return len({end for pair in self._seed_pairs() for end in pair})

    def last_seen(self) -> dict[str, float]:
        """Return, by session id, when it last took part in a one-to-one message: the whole history's own answer.

        A list of sessions dates a row by this, and the picture may be a slice of the recent past: a session that
        spoke an hour ago is not undated because that hour is outside the slice. Like :meth:`sessions_seen` it is the
        cache's history, so it survives the trimming of the oldest messages.
        """
        seen: dict[str, float] = {}
        for (a, b), (_count, last) in self._seed_pairs().items():
            seen[a] = max(seen.get(a, 0.0), last)
            seen[b] = max(seen.get(b, 0.0), last)
        return seen

    # -- groups -----------------------------------------------------------------------------------
    def group_names(self) -> list[str]:
        """Return the names of all groups."""
        return [row["name"] for row in self._db.execute("SELECT name FROM groups ORDER BY created, name")]

    def group(self, name: str) -> dict[str, Any] | None:
        """Return a group with its members, or ``None``."""
        row = self._db.execute("SELECT * FROM groups WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        members = [
            m["session_id"]
            for m in self._db.execute(
                "SELECT session_id FROM members WHERE name = ? ORDER BY joined, session_id", (name,)
            )
        ]
        return {"name": row["name"], "created": row["created"], "created_by": row["created_by"], "members": members}

    def groups(self) -> list[dict[str, Any]]:
        """Return every group with its members."""
        return [g for g in (self.group(name) for name in self.group_names()) if g is not None]

    def create_group(self, name: str, created_by: str, members: list[str]) -> None:
        """Create a group; the caller has checked that the name is free."""
        now = float(self.clock())
        self._db.execute("BEGIN")
        try:
            self._db.execute("INSERT INTO groups (name, created, created_by) VALUES (?,?,?)", (name, now, created_by))
            for member in members:
                self.add_member(name, member)
            self._db.execute("COMMIT")
        except BaseException:
            # A failed commit leaves the transaction open, and the next BEGIN on this connection would then fail.
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def add_member(self, name: str, session_id: str) -> None:
        """Add a session to a group; already being in it changes nothing."""
        self._db.execute(
            "INSERT OR IGNORE INTO members (name, session_id, joined) VALUES (?,?,?)",
            (name, session_id, float(self.clock())),
        )

    def remove_member(self, name: str, session_id: str) -> None:
        """Remove a session from a group, and delete the group when nobody is left."""
        self._db.execute("DELETE FROM members WHERE name = ? AND session_id = ?", (name, session_id))
        left = self._db.execute("SELECT COUNT(*) AS n FROM members WHERE name = ?", (name,)).fetchone()["n"]
        if left == 0:
            self.delete_group(name)

    def delete_group(self, name: str) -> None:
        """Delete a group and its membership; what was said in it stays in the history."""
        self._db.execute("DELETE FROM members WHERE name = ?", (name,))
        self._db.execute("DELETE FROM groups WHERE name = ?", (name,))

    def groups_of(self, session_id: str) -> list[dict[str, Any]]:
        """Return the groups a session is a member of."""
        names = [
            row["name"] for row in self._db.execute("SELECT name FROM members WHERE session_id = ?", (session_id,))
        ]
        found = (self.group(name) for name in sorted(names))
        return [g for g in found if g is not None]
