"""Render and drive the Inbox question route without a network listener."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from test_zettcode_app import build_app

from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
from zettcode.broker.choices import Choice
from zettcode.tui.testing import Harness


async def test_inbox_question_panel_keeps_context_controls_and_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr("zettcode.app.ui.inbox.list_daemons", lambda: [])
    app = build_app()
    drive = Harness(app=app.app)
    app.app.begin_painting()
    drive.resize(58, 13)
    sent = []

    class Client:
        roster = ()

        async def answer_choice(self, item, answer):
            sent.append((item, answer))
            return True

    client = app._choice_client = Client()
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
    assert app.submit("/inbox")
    await app.task
    inbox = app.app.screens.top
    drive.press("enter")
    drive.press("enter")  # Opening the review must not also answer it.
    _, panel = app._choice_review
    assert isinstance(panel, LiveQuestionPage)
    frame = drive.render()
    assert app._choice_send is None and "Check an option" not in frame.text
    assert app.app.screens.top.modal and panel.rect.bottom == frame.height
    assert "Operator inbox" in "\n".join(frame.lines[: panel.rect.y])
    assert all(s in frame.text for s in ("1/2 · Pick two", "Session: owner", "**Literal**", "Enter", "Answer"))

    drive.write(" ")
    drive.paste("  unsent draft  ")
    drive.press("backtab")
    for _ in labels[1:]:
        drive.press("down")
    drive.press("space")
    assert "✓ 10. Choice 09" in drive.text()
    for _ in range(25):
        if " END" in drive.text():
            break
        drive.press("page_down")
    assert " END" in drive.text() and "✓ 10. Choice 09" in drive.text()
    assert drive.scroll(panel.prompt.rect.x, panel.prompt.rect.y, up=False)
    drive.press("tab")
    assert drive.focused_widget() is panel.answer and panel.answer.text == "  unsent draft  "
    drive.resize(39, 7)
    drive.press("enter")  # Resize must paint before accepting Enter again.
    assert app._choice_send is None
    assert "Answer" in drive.text() and "Enter Esc Tab" in drive.text()
    drive.press("backtab")
    assert "Enter Esc Space Tab" in drive.text()
    drive.resize(42, 8)
    assert "Enter Esc Space Tab" in drive.text()
    app.notify("Review still pending")
    drive.press("enter")
    await app._choice_send
    assert sent == [(item, (0, 9))] and app.app.screens.top is inbox

    # The next pending step is a fresh draft. Changing connection or revoking the
    # item while its panel is open cannot send old text to either owner.
    next_item = replace(item, id=str(uuid4()), title="2/2 · Pick two")
    app._receive_choices((next_item,))
    drive.press("enter")
    assert "unsent draft" not in drive.text()
    drive.paste("close without sending")
    drive.press("escape")
    assert app.app.screens.top is inbox and app._choices == (next_item,) and app._choice_send is None
    drive.press("enter")
    assert "close without sending" not in drive.text()
    drive.paste("stale text")
    app._choice_client = Client()
    drive.press("enter")
    assert app._choice_send is None
    app._receive_choices(())
    drive.resize(58, 13)
    assert "Choice no longer pending" in drive.text() and "stale text" not in drive.text()
    drive.press("enter")
    assert app._choice_send is None
    drive.press("ctrl_c")
    assert app.app.screens.top is inbox
    app._choice_client = client


def test_live_question_page_send_row_and_empty_labels():
    sent: list[tuple[int, ...]] = []
    page = LiveQuestionPage(
        "Pick items",
        ("Alpha", "Beta"),
        on_option=lambda _i: None,
        on_answer=None,
        on_cancel=lambda: None,
        on_multiple=sent.append,
    )
    drive = Harness(page.panel(), width=50, height=10)
    drive.render()
    drive.press("space")
    drive.press("down")
    drive.press("down")  # Land on "➤ send" row.
    drive.press("space")  # Space on send row must never add out-of-bounds index.
    assert page.checked == {0}
    drive.press("enter")
    assert sent == [(0,)]

    empty = LiveQuestionPage(
        "Type only",
        (),
        on_option=lambda _i: None,
        on_answer=lambda _text: None,
        on_cancel=lambda: None,
        on_multiple=lambda _items: None,
    )
    assert empty._rows() == []
