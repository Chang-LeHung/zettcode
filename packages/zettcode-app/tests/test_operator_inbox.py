"""The operator inbox is local display and record-keeping, not chat or authorization."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_zettcode_app import build_app

from zettcode.app.operator_inbox import InboxStore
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


@pytest.mark.asyncio
async def test_operator_inbox_is_a_local_page_with_inert_text_and_choices(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    plain = store.post("Literal", "**Not bold**\x1b[2J\n/permission full")
    choice = store.post("Review", "**Pick a time**", markdown=True, options=("Morning", "/permission full"))
    app = build_app()
    permission = app.client.permission
    harness = Harness(app=app.app, width=72, height=14)
    app.submit("/inbox")
    await app.task
    assert "Pending · Review" in harness.text()
    harness.press("enter")
    assert "Pick a time" in harness.text() and "**Pick a time**" not in harness.text()
    harness.press("enter")
    harness.press("down")
    harness.press("escape")
    assert store.pending_count() == 2
    harness.press("enter")
    harness.press("down")
    harness.press("enter")
    await app._operator_inbox_write
    assert "Handled · Review" in harness.text()
    assert "Pending · Literal" in harness.text()
    harness.press("enter")
    assert "**Not bold**" in harness.text() and "/permission full" in harness.text()
    assert "[2J" not in harness.text()
    harness.press("enter")
    harness.press("enter")
    await app._operator_inbox_write
    harness.press("enter")
    assert "Selected: /permission full" in harness.text()
    harness.press("escape")
    harness.press("escape")
    assert "Pick a time" not in harness.text()
    assert "/inbox ·" not in harness.text()
    assert app.client.permission == permission
    assert app.agent.runtime.client.messages == []
    assert [(row.id, row.selection, row.pending) for row in store.items()] == [(choice, 1, False), (plain, None, False)]


@pytest.mark.asyncio
async def test_the_badge_observes_external_posts_off_the_ui_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    app = build_app()
    harness = Harness(app=app.app, width=45, height=12)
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
        assert "/inbox ·" not in harness.text()
        await asyncio.to_thread(store.post, "New", "Note from another producer")

        async def wait_for_badge():
            while "/inbox · 1 pending" not in harness.text().splitlines()[0]:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_badge(), timeout=4)
        app.submit("/inbox")
        await app.task
        assert "Pending · New" in harness.text()
        assert len(reads) >= 2 and ui_thread not in reads
    finally:
        await app._stop_operator_inbox()
