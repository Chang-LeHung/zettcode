"""Render and drive the inline Needs you multi-select and text question flow without a network listener."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from test_zettcode_app import build_app

from zettcode.app.ui.widgets.needs_you_panel import NeedsYouWidget
from zettcode.broker.choices import Choice
from zettcode.tui.testing import Harness


async def test_inbox_question_panel_keeps_context_controls_and_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr("zettcode.app.ui.inbox.list_daemons", lambda: [])
    app = build_app()
    drive = Harness(app=app.app)
    app.app.begin_painting()
    drive.resize(120, 22)
    sent = []

    class Client:
        roster = ()

        async def answer_choice(self, item, answer):
            sent.append((item, answer))
            return True

    app._choice_client = Client()
    labels = ("First " + "x" * 78 + " END", *(f"Choice {i:02}" for i in range(1, 10)))
    item = Choice(
        "owner",
        str(uuid4()),
        "1/2 · Pick two",
        "**Literal** prompt.\n" * 18 + "End of prompt",
        labels,
        allow_text=True,
        multiple=True,
    )
    app._receive_choices((item,))
    app._open_needs_you(tab="pending")
    widget = app._right_panel_widget
    assert isinstance(widget, NeedsYouWidget)

    drive.press("enter")
    drive.press("enter")  # Opening the inline review must not also submit before paint.
    assert app.app.screens.top is app.app.screens.base
    assert widget.view_mode == "pending_detail"
    frame = drive.render()
    assert app._choice_send is None
    assert all(s in frame.text for s in ("1/2 · Pick two", "Session: owner", "**Literal**", "MULTI-SELECT"))

    # Toggle option 1 with Space, switch to text input and paste unsent draft, then switch back to options.
    drive.write(" ")
    assert "[✓] 1. First" in drive.text()
    drive.press("tab")
    drive.paste("  unsent draft  ")
    drive.press("tab")
    for _ in labels[1:]:
        drive.press("down")
    drive.press("space")
    assert "[✓] Choice 09" in drive.text()
    for _ in range(10):
        if "End of prompt" in drive.text():
            break
        drive.press("page_down")
    assert "End of prompt" in drive.text()
    drive.press("enter")
    await app._choice_send
    assert sent == [(item, (0, 9))]
    assert widget.view_mode == "list"

    # Next pending step starts with a fresh draft; backing out leaves owner pending; expiring disables sending.
    next_item = replace(item, id=str(uuid4()), title="2/2 · Pick two")
    app._receive_choices((next_item,))
    drive.render()
    drive.press("enter")
    assert "unsent draft" not in drive.text()
    drive.paste("close without sending")
    drive.press("escape")
    drive.press("escape")
    assert widget.view_mode == "list" and app._choices == (next_item,) and app._choice_send is None
    drive.press("enter")
    assert "close without sending" not in drive.text()
    drive.paste("stale text")
    app._receive_choices(())
    drive.render()
    assert "Choice no longer pending" in drive.text()
    drive.press("enter")
    assert app._choice_send is None
