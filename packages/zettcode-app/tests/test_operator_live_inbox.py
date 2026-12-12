"""Drive two painting terminals over their usual broker clients, without a vendor process."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

from test_zettcode_app import build_app

from broker_helpers import Host, client_for, eventually, session
from zettcode.app.operator_inbox import InboxStore
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.app.ui.inbox import _source_fields
from zettcode.app.ui.terminal import TerminalApp
from zettcode.broker.choices import APPROVAL_OPTIONS, Choice
from zettcode.messaging.messenger import Messenger
from zettcode.sdk.types import DaemonInfo
from zettcode.tui.testing import Harness
from zettcode.wire import HARNESS_CLAUDE_CODE


def test_source_falls_back_to_session_id_without_a_roster_match():
    stale_record = DaemonInfo("daemon", status="working", title="Old daemon", model="Old model")
    assert _source_fields("daemon", None, stale_record) == ("Session: daemon",)


async def test_live_choices_share_one_broker_and_do_not_touch_sqlite(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "notes.sqlite3"))
    store = InboxStore()
    note = store.post("Review time", "When?", options=("Morning", "Afternoon"))
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(replace(session("daemon", "Review daemon"), harness=HARNESS_CLAUDE_CODE))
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
            assert "[ ] One" in drive.text() and "Space toggle" in drive.text()
        first.press("enter")
        assert "Check an option" in first.text() and not pending.done()
        first.write(" ")  # Plain terminals send Space as a printable event.
        assert "[x] One" in first.text()
        first.press("down")
        first.press("space")
        assert "[x] Two" in first.text()
        first.press("space")
        assert "[ ] Two" in first.text()
        first.press("down")
        first.press("space")
        first.press("tab")
        first.press("tab")
        for _ in range(15):
            if "End of prompt" in first.text():
                break
            first.press("page_down")
        assert "End of prompt" in first.text() and "[x] Three" in first.text()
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
        first.press("space")
        first.press("tab")
        first.paste("  1, 2 (my own answer)  ")
        first.press("enter")
        assert await answered(pending) == "  1, 2 (my own answer)  "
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
        assert [(row.id, row.pending) for row in store.items()] == [(note, True)]

        second.press("enter")
        second.press("enter")
        second.press("enter")
        await asyncio.wait_for(apps[1][0]._operator_inbox_write, 2)
        await eventually(
            lambda: all(
                "Handled · Review time" in drive.text() and "/inbox ·" not in drive.text() for _, drive, _ in apps
            ),
            timeout=4,
        )
    finally:
        for app, _, client in apps:
            await app._stop_operator_inbox()
            await client.close()
        await owner.close()
        await host.stop()
