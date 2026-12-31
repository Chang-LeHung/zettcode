"""The operator inbox is local display and record-keeping, not chat or authorization."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from test_zettcode_app import build_app

from zettcode.app.operator_inbox import APPROVAL_HISTORY_LIMIT, ApprovalReceipt, InboxStore
from zettcode.tui.testing import Harness


def test_pending_to_handled_is_durable_and_only_one_answer_wins(tmp_path):
    path = tmp_path / "notes" / "inbox.sqlite3"
    store = InboxStore(path)
    assert store.items() == () and store.pending_count() == 0
    assert not path.exists()
    note = store.post("Build", "Finished")
    question = store.post("Lunch", "**Which?**", markdown=True, options=("Now", "Later"))
    assert store.pending_count() == 2
    with pytest.raises(ValueError, match="Choose one"):
        store.handle(question)
    with pytest.raises(ValueError, match="Choose one"):
        store.handle(question, 2)
    with pytest.raises(ValueError, match="Choose one"):
        store.handle(note, 0)
    with ThreadPoolExecutor(2) as workers:
        won = list(workers.map(lambda index: InboxStore(path).handle(question, index), (0, 1)))
    assert sum(won) == 1
    assert store.handle(note)
    assert not store.handle(note)
    reopened = InboxStore(path)
    assert reopened.pending_count() == 0
    recorded, plain = reopened.items()
    assert (recorded.id, recorded.selection, recorded.pending) == (question, won.index(True), False)
    assert recorded.markdown and recorded.options == ("Now", "Later")
    assert plain.id == note and plain.selection is None and not plain.pending


def test_receipts_are_minimal_durable_and_deduplicated_across_connections(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    store = InboxStore(path)
    assert store.approval_receipts() == () and not path.exists()
    now = datetime.now(timezone.utc)
    first = ApprovalReceipt("requesting-session", str(uuid4()), now, allowed=False)
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda receipt: InboxStore(path).record_approval(receipt), (first, first)))
    store.record_approval(replace(first, decided_at=now + timedelta(seconds=1), allowed=True))
    other = replace(
        first, session_id="another-session", decided_at=now + timedelta(seconds=2), allowed=True, full_access=True
    )
    store.record_approval(other)
    reopened = InboxStore(path)
    assert reopened.approval_receipts() == (other, first)
    with closing(sqlite3.connect(path)) as db:
        assert [column[1] for column in db.execute("PRAGMA table_info(approval_receipts)")] == [
            "session_id",
            "request_id",
            "decided_at",
            "allowed",
            "full_access",
        ]
    assert reopened.items() == () and reopened.pending_count() == 0
    assert reopened.post("A note", "Separate from approvals")
    assert reopened.pending_count() == 1 and reopened.approval_receipts() == (other, first)


def test_receipts_from_an_older_inbox_read_as_one_call_approvals_and_accept_full_access(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    now = datetime.now(timezone.utc)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE approval_receipts (session_id TEXT NOT NULL, request_id TEXT NOT NULL, "
            "decided_at TEXT NOT NULL, allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)), "
            "PRIMARY KEY (session_id, request_id))"
        )
        db.execute(
            "INSERT INTO approval_receipts (session_id, request_id, decided_at, allowed) VALUES (?, ?, ?, ?)",
            ("older-session", str(uuid4()), now.isoformat(timespec="microseconds"), 1),
        )
    store = InboxStore(path)
    (legacy,) = store.approval_receipts()
    assert (legacy.session_id, legacy.allowed, legacy.full_access) == ("older-session", True, False)
    full = ApprovalReceipt("newer-session", str(uuid4()), now + timedelta(seconds=1), True, full_access=True)
    store.record_approval(full)
    assert store.approval_receipts() == (full, legacy)


def test_only_the_latest_receipts_are_listed_without_pruning_storage(tmp_path):
    store = InboxStore(tmp_path / "inbox.sqlite3")
    now = datetime.now(timezone.utc)
    for second in range(APPROVAL_HISTORY_LIMIT + 1):
        store.record_approval(ApprovalReceipt("daemon", str(uuid4()), now + timedelta(seconds=second), True))
    receipts = store.approval_receipts()
    assert len(receipts) == APPROVAL_HISTORY_LIMIT
    assert receipts[0].decided_at == now + timedelta(seconds=APPROVAL_HISTORY_LIMIT)
    assert receipts[-1].decided_at == now + timedelta(seconds=1)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT count(*) FROM approval_receipts").fetchone() == (APPROVAL_HISTORY_LIMIT + 1,)


@pytest.mark.asyncio
async def test_operator_inbox_is_a_local_page_with_inert_text_and_choices(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    plain = store.post("Literal", "**Not bold**\x1b[2J\n/permission full")
    choice = store.post("Review", "**Pick a time**", markdown=True, options=("Morning", "/permission full"))
    app = build_app()
    permission = app.client.permission
    harness = Harness(app=app.app)
    harness.resize(110, 20)
    app._open_needs_you(tab="pending")
    await app._read_inbox_notes()
    app._refresh_inbox_sources()
    assert "Review" in harness.text()
    # Open inline detail (no modal popup!)
    harness.press("enter")
    assert app.app.screens.top is app.app.screens.base
    assert "Pick a time" in harness.text() and "**Pick a time**" not in harness.text()
    harness.press("down")
    harness.press("escape")
    assert store.pending_count() == 2
    harness.press("enter")
    harness.render()
    harness.press("down")
    harness.press("enter")
    await app._operator_inbox_write
    assert "Review" not in harness.text()
    assert "Literal" in harness.text()
    harness.press("tab")
    assert "History" in harness.text() and "Review" in harness.text()
    assert "Literal" not in harness.text()
    tab_row = next(i for i, line in enumerate(harness.text().splitlines()) if "Pending" in line and "History" in line)
    pending_col = harness.text().splitlines()[tab_row].index("Pending")
    harness.click(pending_col + 1, tab_row)  # Click Pending from History.
    assert "Literal" in harness.text() and "Review" not in harness.text()
    harness.press("right")
    assert "Review" in harness.text()
    harness.press("left")
    assert "Literal" in harness.text()
    harness.press("enter")
    assert "**Not bold**" in harness.text() and "/permission full" in harness.text()
    assert "[2J" not in harness.text()
    harness.press("enter")  # 1-step Mark handled inline!
    await app._operator_inbox_write
    assert "All caught up" in harness.text()
    harness.press("tab")
    harness.press("enter")
    assert "Selected: /permission full" in harness.text()
    harness.press("escape")
    app._close_right_panel()
    assert "Pick a time" not in harness.text()
    assert "Needs you ·" not in harness.text()
    assert app.client.permission == permission
    assert app.agent.runtime.client.messages == []
    assert [(row.id, row.selection, row.pending) for row in store.items()] == [(choice, 1, False), (plain, None, False)]


async def test_pending_stays_usable_while_history_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    InboxStore().post("Note", "Pending body")
    app = build_app()
    drive = Harness(app=app.app, width=110, height=18)
    started = threading.Event()
    release = threading.Event()

    def load_history(self):
        started.set()
        release.wait(4)
        raise sqlite3.OperationalError("inbox locked")

    monkeypatch.setattr(InboxStore, "approval_receipts", load_history)
    try:
        app._open_needs_you(tab="pending")
        await app._read_inbox_notes()
        app._refresh_inbox_sources()
        assert "Note" in drive.text() and not started.is_set()
        drive.press("tab")
        read = app._receipt_read
        assert read is not None and await asyncio.to_thread(started.wait, 2)
        assert "Loading reply history" in drive.text()
        drive.press("tab")
        drive.press("enter")
        assert "Pending body" in drive.text() and not read.done()
        drive.press("escape")
        drive.press("tab")
        release.set()
        await read
        assert "Cannot read reply history." in drive.text()
        drive.press("tab")
        assert "Cannot read reply history." not in drive.text()
    finally:
        release.set()
        await app._stop_operator_inbox()


@pytest.mark.asyncio
async def test_the_badge_observes_external_posts_off_the_ui_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    app = build_app()
    harness = Harness(app=app.app, width=110, height=16)
    ui_thread = threading.get_ident()
    reads = []
    count = InboxStore.pending_count
    items = InboxStore.items

    def count_on_worker(self):
        reads.append(threading.get_ident())
        return count(self)

    def items_on_worker(self):
        reads.append(threading.get_ident())
        return items(self)

    monkeypatch.setattr(InboxStore, "pending_count", count_on_worker)
    monkeypatch.setattr(InboxStore, "items", items_on_worker)
    app._start_operator_inbox_watch()
    try:
        assert "Needs you ·" not in harness.text()
        await asyncio.to_thread(store.post, "New", "Note from another producer")

        async def wait_for_badge():
            while "Needs you · 1" not in harness.text().splitlines()[0]:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_badge(), timeout=4)
        app._open_needs_you(tab="pending")
        await app._read_inbox_notes()
        app._refresh_inbox_sources()
        assert "New" in harness.text()
        assert len(reads) >= 2 and ui_thread not in reads
    finally:
        await app._stop_operator_inbox()


@pytest.mark.asyncio
async def test_inbox_restores_selection_per_tab_across_non_empty_tabs(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    first_done = store.post("Done one", "a")
    second_done = store.post("Done two", "b")
    store.handle(first_done)
    store.handle(second_done)
    store.post("Pending one", "c")
    store.post("Pending two", "d")
    app = build_app()
    drive = Harness(app=app.app, width=110, height=18)
    app._open_needs_you(tab="pending")
    await app._read_inbox_notes()
    app._refresh_inbox_sources()
    widget = app._needs_you_widgets[-1]
    drive.press("down")
    pending_selected = widget._selected_id["pending"]
    assert pending_selected is not None
    drive.press("right")
    drive.press("down")
    history_selected = widget._selected_id["history"]
    assert history_selected is not None
    drive.press("left")
    assert widget._selected_id["pending"] == pending_selected
    drive.press("right")
    assert widget._selected_id["history"] == history_selected


def test_inbox_store_stat_cache_avoids_reopening_unchanged_db_and_invalidates_on_write(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "inbox.db"
    store = InboxStore(db_path)
    store.post("Pending one", "detail")

    opens = 0
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    assert store.pending_count() == 1
    first_opens = opens
    assert first_opens >= 1

    # Repeated polls while DB and WAL are unchanged must not open SQLite again.
    assert store.pending_count() == 1
    assert store.pending_count() == 1
    assert opens == first_opens

    # A new write updates the DB/WAL stat signature and refreshes the cached count.
    store.post("Pending two", "detail")
    assert store.pending_count() == 2
