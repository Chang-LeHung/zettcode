"""Drive two painting terminals over their usual broker clients, without a vendor process."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from test_zettcode_app import build_app

from broker_helpers import Host, client_for, eventually, session
from zettcode.app.operator_inbox import InboxStore
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.app.ui.inbox import _source_fields
from zettcode.app.ui.terminal import TerminalApp
from zettcode.broker.choices import APPROVAL_OPTIONS, Choice
from zettcode.messaging.messenger import Messenger
from zettcode.messaging.relayed import Relayed
from zettcode.sdk.types import DaemonInfo
from zettcode.tui.testing import Harness
from zettcode.wire import HARNESS_CLAUDE_CODE


async def test_receipt_write_is_off_dispatch_path_and_unconfirmed_answers_do_not_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    item = Choice("daemon", str(uuid4()), "Review", "Do not save scope", APPROVAL_OPTIONS, approval=True)
    newer = replace(item, id=str(uuid4()))
    drive = Harness(app=app.app, width=110, height=14)
    assert app.submit("/inbox")
    await app.task
    ui_thread = threading.get_ident()
    writing = threading.Event()
    release = threading.Event()
    writes = []

    def stalled_write(self, receipt):
        writes.append((threading.get_ident(), receipt))
        writing.set()
        release.wait(4)
        raise sqlite3.OperationalError("inbox locked")

    monkeypatch.setattr(InboxStore, "record_approval", stalled_write)

    class TestClient:
        async def answer_choice(self, choice, answer):
            assert choice is (item if answer == 0 else newer)
            if answer == 1:
                raise TimeoutError
            return answer == 0

    client = TestClient()
    try:
        await app._send_choice(client, item, 0)
        assert await asyncio.to_thread(writing.wait, 2)
        assert app._choice_send is None and app._receipt_writes
        await app._send_choice(client, newer, 1)
        assert app._choice_status == "Could not confirm the live choice."
        await app._send_choice(client, newer, "invalid")
        assert app._choice_status == "Choice no longer pending."
        [(thread, receipt)] = writes
        assert thread != ui_thread
        assert (receipt.session_id, receipt.request_id, receipt.allowed) == (item.session_id, item.id, False)
    finally:
        release.set()
        await app._stop_operator_inbox()
    assert "Choice no longer pending." in drive.text()
    assert "An approval receipt could not be saved." in drive.text()
    assert InboxStore().approval_receipts() == ()


async def test_shutdown_drains_acknowledged_approval_before_receipt_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    item = Choice("daemon", str(uuid4()), "Review", "Scope", APPROVAL_OPTIONS, approval=True)
    ready = asyncio.Event()
    acknowledged = asyncio.get_running_loop().create_future()

    class TestClient:
        async def answer_choice(self, choice, answer):
            ready.set()
            return await acknowledged

    app._choice_send = asyncio.create_task(app._send_choice(TestClient(), item, 0))
    await ready.wait()
    app._messaging_live = True
    stopping = asyncio.create_task(app.stop_background())
    await asyncio.sleep(0)  # Shutdown has begun, but the broker reply is still outstanding.
    try:
        incoming = app._relay_received(Relayed("other", "other", "late chat"))
        assert not incoming.accepted and "closing" in incoming.reason
        assert not stopping.done()
    finally:
        if not acknowledged.done():
            acknowledged.set_result(True)
        await stopping
    [receipt] = InboxStore().approval_receipts()
    assert (receipt.session_id, receipt.request_id, receipt.allowed) == (item.session_id, item.id, False)


def test_source_falls_back_to_session_id_without_a_roster_match():
    stale_record = DaemonInfo("daemon", status="working", title="Old daemon", model="Old model")
    assert _source_fields("daemon", None, stale_record) == ("Session: daemon",)


async def test_live_choices_share_one_broker_and_only_acknowledged_approvals_leave_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "notes.sqlite3"))
    store = InboxStore()
    note = store.post("Review time", "When?", options=("Morning", "Afternoon"))
    writes = []
    record = InboxStore.record_approval

    def track_write(writer, receipt):
        writes.append((writer, receipt))
        record(writer, receipt)

    monkeypatch.setattr(InboxStore, "record_approval", track_write)
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(replace(session("daemon", "Review daemon"), harness=HARNESS_CLAUDE_CODE))
    started_at = datetime.now(timezone.utc)
    monkeypatch.setattr(
        "zettcode.app.ui.inbox.list_daemons",
        lambda: [DaemonInfo("daemon", status="working", model="example\x1b[2J\nmodel")],
    )
    await owner.start()
    apps = []
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        choice = Choice("daemon", str(uuid4()), "Review time", "**literal** When?", ("Morning", "Afternoon"))
        assert await owner.request_choice(choice) is None  # No live subscribers.
        for external in (False, True):
            client = client_for(host.directory)
            app = build_app()
            app.messenger = Messenger(client)
            if external:
                app._foreground_choice = ForegroundChoice(HARNESS_CLAUDE_CODE, "Claude Code", "test", "Test")
                app.adopt(TerminalApp(app.root))
            drive = Harness(app=app.app)
            drive.resize(115, 20)
            app.app.begin_painting()
            app._start_operator_inbox_watch()
            app._start_messaging()
            apps.append((app, drive, client))

        def has_badge(drive, count):
            return f"● /inbox · {count} pending" in "".join(cell.character for cell in drive.app.render().cells[0])

        def badge(drive, count):
            assert has_badge(drive, count)
            row = drive.app.render().cells[0]
            assert any(cell.character == "●" and cell.style.foreground == drive.app.theme.error for cell in row)

        await eventually(lambda: all(has_badge(drive, 1) for _, drive, _ in apps))
        for _, drive, _ in apps:
            badge(drive, 1)

        await eventually(lambda: len([x for x in broker.hub.sessions.values() if x.choosing]) == 2)
        choice = Choice("daemon", str(uuid4()), "Review time", "**literal** When?", ("Morning", "Afternoon"))
        pending = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: all("/inbox · 2 pending" in drive.text() for _, drive, _ in apps))
        for app, drive, _ in apps:
            badge(drive, 2)
            assert app.submit("/inbox")
            await asyncio.wait_for(app.task, 2)
            assert "Live choice · Review time" in drive.text()
            badge(drive, 2)  # This full-page panel paints over the conversation header.
            drive.press("enter")
            rendered = drive.text()
            assert "**literal** When?" in rendered
            _, question = app._choice_review
            frame = drive.render()
            assert app.app.screens.top.modal and question.rect.bottom == frame.height
            assert "Operator inbox" in "\n".join(frame.lines[: question.rect.y])
            assert "Session: review-daemon (daemon)" in rendered
            assert "Title: Review daemon" in rendered
            assert "Model: example�model" in rendered and "Harness: claude-code" in rendered
            assert "Morning" in rendered and "Afternoon" in rendered
        _, first, _ = apps[0]
        _, second, _ = apps[1]

        async def answered(pending):
            result = await asyncio.wait_for(pending, 2)
            # The owner can receive the answer before the sending terminal receives its acknowledgement.
            await eventually(lambda: apps[0][0]._choice_send is None)
            return result

        first.press("down")
        first.press("enter")
        assert await answered(pending) == 1
        await eventually(lambda: "Choice no longer pending" in second.text())
        second.press("enter")  # A stale choice must not submit again.
        second.press("escape")
        await eventually(lambda: all(has_badge(drive, 1) for _, drive, _ in apps))
        for _, drive, _ in apps:
            badge(drive, 1)
        assert [(row.id, row.pending) for row in store.items()] == [(note, True)]

        body = "What should we call it?\n" + "Long explanation\n" * 30 + "End of prompt"
        choice = Choice("daemon", str(uuid4()), "Name", body, ("First", "Second"), allow_text=True)
        pending = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: "Live choice · Name" in first.text())
        first.press("up")
        first.resize(63, 12)
        first.press("enter")
        assert "What should we call it?" in first.text()
        assert "Answer" in first.text() and "First" in first.text()
        for _ in range(15):
            if "End of prompt" in first.text():
                break
            first.press("page_down")
        assert "End of prompt" in first.text() and "Second" in first.text()
        first.paste("not sent")
        first.press("escape")
        assert "Live choice · Name" in first.text() and not pending.done()
        first.press("enter")
        assert "not sent" not in first.text()
        first.press("tab")
        first.press("enter")
        assert "nonblank" in first.text() and not pending.done()
        first.press("tab")
        first.paste("  My literal answer\n\tsecond line  ")
        first.press("enter")
        assert await answered(pending) == "  My literal answer\n\tsecond line  "
        first.resize(115, 20)

        multiple = Choice(
            "daemon", str(uuid4()), "Pick many", body, ("One", "Two", "Three"), allow_text=True, multiple=True
        )
        pending = asyncio.create_task(owner.request_choice(multiple))
        await eventually(
            lambda: "Live choice · Pick many" in first.text() and "Live choice · Pick many" in second.text()
        )
        for drive in (first, second):
            drive.press("up")
            drive.press("enter")
            assert "1. One" in drive.text() and "Space toggle" in drive.text()
        first.press("enter")
        assert "Check an option" in first.text() and not pending.done()
        first.write(" ")  # Plain terminals send Space as a printable event.
        assert "✓ 1. One" in first.text()
        first.press("down")
        first.press("space")
        assert "✓ 2. Two" in first.text()
        first.press("space")
        assert "✓ 2. Two" not in first.text() and "2. Two" in first.text()
        first.press("down")
        first.press("space")
        first.press("tab")
        first.press("tab")
        for _ in range(15):
            if "End of prompt" in first.text():
                break
            first.press("page_down")
        assert "End of prompt" in first.text() and "✓ 3. Three" in first.text()
        first.press("enter")
        assert await answered(pending) == (0, 2)
        await eventually(lambda: "Choice no longer pending" in second.text())
        second.press("space")
        second.press("enter")
        second.press("escape")

        pending = asyncio.create_task(owner.request_choice(replace(multiple, id=str(uuid4()))))
        await eventually(lambda: "Live choice · Pick many" in first.text())
        first.press("up")
        first.press("enter")
        assert (
            "1. One" in first.text() and "✓ 1. One" not in first.text()
        )  # Paint the new question before interacting with it.
        first.press("space")
        first.press("tab")
        first.paste("  1, 2 (my own answer)  ")
        first.press("enter")
        assert await answered(pending) == "  1, 2 (my own answer)  "
        assert store.approval_receipts() == ()
        for approval in (False, True):
            # The owner can receive the answer before this terminal receives its acknowledgement.
            await eventually(lambda: apps[0][0]._choice_send is None)
            item = Choice(
                "daemon",
                str(uuid4()),
                "Review",
                'Exact input: {"value":"literal"}',
                APPROVAL_OPTIONS,
                approval=approval,
            )
            pending = asyncio.create_task(owner.request_choice(item))
            label = "Tool approval" if approval else "Live choice"
            await eventually(lambda label=label: f"{label} · Review" in first.text())
            first.press("up")
            first.press("enter")
            rendered = first.text()
            assert item.body in rendered
            assert ("Approve escalation?" in rendered) is approval
            if approval:
                assert "Session: review-daemon (daemon)" in rendered and "Harness: claude-code" in rendered
                assert "Esc back" in rendered
                for key in ("escape", "ctrl_c"):
                    first.press(key)
                    assert "Operator inbox" in first.text() and "Tool approval · Review" in first.text()
                    assert not pending.done()
                    first.press("enter")
                    first.press("enter")  # A second Enter before the first frame must not submit Deny.
                    assert apps[0][0]._choice_send is None
                    assert "Approve escalation?" in first.text()
            first.press("down")
            first.press("enter")
            assert await answered(pending) == 1
        oversized = Choice("daemon", str(uuid4()), "Review", "scope " * 100, APPROVAL_OPTIONS, approval=True)
        pending = asyncio.create_task(owner.request_choice(oversized))
        await eventually(lambda: "Tool approval · Review" in first.text())
        first.press("up")
        first.press("enter")
        first.resize(55, 14)
        assert "Read all to allow" in first.text()
        first.press("down")
        for _ in range(10):
            if "Read all to allow" not in first.text():
                break
            first.press("page_down")
        assert "Read all to allow" not in first.text()
        first.press("enter")
        assert await answered(pending) == 1

        denied = replace(item, id=str(uuid4()), title="Another call")
        pending = asyncio.create_task(owner.request_choice(denied))
        first.resize(115, 20)
        for drive in (first, second):
            await eventually(lambda drive=drive: "Tool approval · Another call" in drive.text())
            drive.press("up")
            drive.press("enter")
            assert "Approve escalation?" in drive.text()
        second.press("down")  # Allow once vs. Deny on the first terminal.
        first.press("enter")
        second.press("enter")  # Both sends are queued before either can see choice_close.
        assert all(app._choice_send is not None for app, _, _ in apps)
        result = await asyncio.wait_for(pending, 2)
        assert result in (0, 1)
        await eventually(lambda: all(app._choice_send is None for app, _, _ in apps))
        assert apps[result][0]._choice_status == "Live choice accepted."
        assert apps[1 - result][0]._choice_status == "Choice no longer pending."

        withdrawn = replace(oversized, id=str(uuid4()))
        pending = asyncio.create_task(owner.request_choice(withdrawn))
        await eventually(lambda: "Tool approval · Review" in first.text())
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await eventually(lambda: all("Tool approval · Review" not in drive.text() for _, drive, _ in apps))

        # Both terminals saw each close, but only the acknowledged answers left rows.
        await eventually(lambda: len(store.approval_receipts()) == 3)
        receipts = store.approval_receipts()
        assert [(row.session_id, row.request_id, row.allowed) for row in receipts] == [
            ("daemon", denied.id, result == 1),
            ("daemon", oversized.id, True),
            ("daemon", item.id, True),
        ]
        assert all(started_at <= row.decided_at <= datetime.now(timezone.utc) for row in receipts)
        assert len(writes) == 3
        by_request = {receipt.request_id: writer for writer, receipt in writes}
        assert by_request == {
            denied.id: apps[result][0]._operator_inbox,
            oversized.id: apps[0][0]._operator_inbox,
            item.id: apps[0][0]._operator_inbox,
        }
        decision = "Denied" if result == 0 else "Allowed once"
        for _, drive, _ in apps:
            drive.resize(115, 20)
            drive.press("tab")
            await eventually(lambda drive=drive: f"Tool approval · {decision}" in drive.text(), timeout=4)
            badge(drive, 1)
            assert "History" in drive.text() and "Tool approval · Allowed once" in drive.text()
            assert "Exact input" not in drive.text() and "My literal answer" not in drive.text()
            drive.press("enter")
            receipt_text = drive.text()
            assert "Decision" in receipt_text and decision in receipt_text
            assert "Session" in receipt_text and "daemon" in receipt_text
            assert "Time" in receipt_text and "UTC" in receipt_text
            drive.press("enter")  # Read-only receipt, never an authority to act.
            assert "Tool approval receipt" in drive.text()
            drive.press("escape")
            drive.press("tab")
        assert [(row.id, row.pending) for row in store.items()] == [(note, True)]

        second.press("enter")
        second.press("enter")
        second.press("enter")
        await asyncio.wait_for(apps[1][0]._operator_inbox_write, 2)
        await eventually(lambda: all("/inbox ·" not in drive.text() for _, drive, _ in apps), timeout=4)
        for _, drive, _ in apps:
            assert "Handled · Review time" not in drive.text()
            drive.press("tab")
            assert "Handled · Review time" in drive.text()
    finally:
        for app, _, client in apps:
            await app._stop_operator_inbox()
            await client.close()
        await owner.close()
        await host.stop()
