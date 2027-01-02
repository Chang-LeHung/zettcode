"""The approval panels sit over the conversation, and their scope gate holds at any size.

The foreground escalation is the compact bottom panel the question route uses,
not a page of its own: what H53 asks for — a positive answer only after every
scope row has been painted — is asserted here on the rendered frame, because a
panel too small for its scope is exactly the case where the gate has to hold.
The layout assertions count *conversation* rows left uncovered, above the shell's
header and rule, and read them against a seeded transcript rather than blank
space. The choices sit at the bottom of the panel, so anything paint-only above
it — a toast — must not let a row be confirmed unseen, and Ctrl-C must still
deny through the panel under it.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from test_zettcode_app import _approval_vendor, _review_scope, _vendor_page, build_app

from zettcode.app.operator_inbox import InboxStore
from zettcode.app.ui.shell import TOAST_SCREEN
from zettcode.app.ui.widgets.approval_page import ApprovalPage
from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage, painted_over
from zettcode.broker.choices import APPROVAL_OPTIONS, HARNESS_APPROVAL_OPTIONS, Choice
from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.tui import MARKER, Anchor, ListPage, Overlay, OverlaySlot, Screen, Toast, walk
from zettcode.tui.testing import Harness

#: Longer than any of the panels below: at 80x24 the wrapped scope takes more
#: than three pages, so the reader pages through it at both sizes.
LONG_SCOPE = "scope " * 300 + "end of scope"
#: A scope the panel shows whole, so its choices are live on the first frame.
SHORT_SCOPE = "Exact scope"
#: Long enough that the toast spans the full width, over the choice rows.
WIDE_NOTICE = "a pending notification wide enough to cover the rows the choices moved to"
#: The last row of the panel, drawn only when the review has reached the end.
TAIL = "Reason: requested"
#: Conversation rows the panel must never cover, chrome aside.
KEPT_TRANSCRIPT_ROWS = 3


async def _settle() -> None:
    """Let a key that was consumed reach the vendor waiting on the answer.

    A press is dispatched synchronously, but the suspended vendor resumes on a
    later turn of the loop: without this, "nothing was decided" would also pass
    for an answer that was in fact taken.
    """
    for _ in range(4):
        await asyncio.sleep(0)


async def _open_approval(
    app, tmp_path, monkeypatch, scope: str = LONG_SCOPE, capability: ApprovalCapability = ApprovalCapability.ONCE
) -> tuple[ListPage, list]:
    """Start one foreground turn whose only escalation is ``scope``, and show it."""
    decisions = []

    async def script(opening):
        request = ApprovalRequest(opening.session_id, "review", "Review", scope, reason="requested")
        decisions.append(await opening.request_approval(request))

    await _approval_vendor(app, tmp_path, monkeypatch, capability, script)
    assert app.submit("request a synthetic action")
    return await _vendor_page(app), decisions


def _seeded(app) -> None:
    """Fill the transcript with lines a reader can recognise above the panel."""
    for index in range(20):
        app.transcript.notice(f"earlier note {index:02}")


@pytest.mark.parametrize(("width", "height"), [(80, 24), (38, 12)])
async def test_foreground_approval_is_a_bottom_panel_over_the_conversation(tmp_path, monkeypatch, width, height):
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(width, height)
    _seeded(app)
    page, _ = await _open_approval(app, tmp_path, monkeypatch)
    frame = drive.render()
    assert page.rect.bottom == frame.height  # anchored to the bottom edge
    assert page.rect.height < frame.height  # and not the whole screen
    # The rows it leaves go to the shell's header and rule first, and the rest to
    # the conversation: a panel that reserved screen rows instead would leave the
    # transcript nothing at 38x12.
    uncovered = frame.lines[app.view.rect.y : page.rect.y]
    assert len(uncovered) >= KEPT_TRANSCRIPT_ROWS
    # The transcript is scrolled to its newest entry, so the rows left uncovered
    # are the tail of the conversation: seeded notes at 80x24, this turn's prompt
    # at 38x12 — conversation either way, not the shell's own chrome.
    assert any("earlier note" in line or "synthetic action" in line for line in uncovered)
    assert not any("earlier note" in line for line in frame.lines[page.rect.y :])  # the panel paints its own surface
    assert "Approve escalation?" in frame.text and "Deny" in frame.text


async def test_a_full_row_costs_one_conversation_row_at_38x12(tmp_path, monkeypatch):
    """The documented trade-off: the third choice is paid for out of the transcript."""
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(38, 12)
    page, _ = await _open_approval(app, tmp_path, monkeypatch, capability=ApprovalCapability.FULL)
    frame = drive.render()
    assert "Full access" in frame.text  # the row that costs it is really on screen
    assert page.rect.y - app.view.rect.y == KEPT_TRANSCRIPT_ROWS - 1  # two rows of conversation, not three


@pytest.mark.parametrize(("width", "height"), [(80, 24), (38, 12)])
async def test_the_scope_gate_holds_in_a_compact_panel(tmp_path, monkeypatch, width, height):
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(width, height)
    page, decisions = await _open_approval(app, tmp_path, monkeypatch)
    frame = drive.render()
    assert page.rect.bottom == frame.height and page.rect.height < frame.height
    # The end of the scope is off screen, so no positive answer is allowed yet.
    assert not page.ready and "Read all" in frame.text and TAIL not in frame.text
    drive.press("down")  # The positive answer, and the one the gate guards.
    drive.press("enter")
    for _ in range(20):
        drive.press("page_down", repeat=True)  # A burst cannot run ahead of the painted rows.
    drive.press("enter")
    await _settle()
    assert not decisions and not app.task.done()
    assert TAIL not in drive.text()  # the burst reviewed one page, not the whole scope
    _review_scope(drive, page)
    assert page.ready and "Read all" not in drive.text() and TAIL in drive.text()
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.ALLOW_ONCE]


async def test_the_inbox_review_is_the_same_bottom_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr("zettcode.app.ui.inbox.list_daemons", lambda: [])
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(80, 24)

    class Client:
        roster = ()

        async def answer_choice(self, item, answer):
            sent.append((item, answer))
            return True

    sent = []
    app._choice_client = Client()
    item = Choice("daemon", str(uuid4()), "Review", "Exact scope", APPROVAL_OPTIONS, approval=True)
    app._receive_choices((item,))
    app._open_needs_you(tab="pending")
    await asyncio.sleep(0)
    drive.render()
    drive.press("enter")  # open inline approval detail without stacking another modal
    widget = app._needs_you_widgets[-1]
    assert widget.view_mode == "pending_detail"
    frame = drive.render()
    assert "APPROVAL" in frame.text and "Deny" in frame.text and "Allow once" in frame.text and "Esc" in frame.text
    drive.press("down")
    drive.press("enter")
    assert app._choice_send is not None
    await asyncio.wait_for(app._choice_send, 2)
    assert sent == [(item, 1)]  # Allow once, answered through the same route as before
    assert widget.view_mode == "list" and "Pending" in drive.text()


async def test_the_inbox_review_offers_full_access_for_harness_choices(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr("zettcode.app.ui.inbox.list_daemons", lambda: [])
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(80, 24)
    sent = []

    class Client:
        roster = ()

        async def answer_choice(self, item, answer):
            sent.append((item, answer))
            return True

    app._choice_client = Client()
    item = Choice("daemon", str(uuid4()), "Review", SHORT_SCOPE, HARNESS_APPROVAL_OPTIONS, approval=True)
    app._receive_choices((item,))
    app._open_needs_you(tab="pending")
    await asyncio.sleep(0)
    drive.render()
    drive.press("enter")
    widget = app._needs_you_widgets[-1]
    assert widget.view_mode == "pending_detail"
    frame = drive.render()
    assert "Deny" in frame.text and "Allow once" in frame.text and "Full access" in frame.text
    drive.press("down")
    drive.press("down")
    drive.press("enter")
    assert "Confirm Full access (Shift+F)" in drive.render().text
    drive.write("F")
    assert app._choice_send is not None
    await asyncio.wait_for(app._choice_send, 2)
    assert sent == [(item, 2)]
    assert widget.view_mode == "list" and "Pending" in drive.text()
    if app._receipt_writes:
        await asyncio.gather(*app._receipt_writes)
    [receipt] = InboxStore().approval_receipts()
    assert (receipt.session_id, receipt.request_id, receipt.allowed, receipt.full_access) == (
        item.session_id,
        item.id,
        True,
        True,
    )
    drive.press("tab")
    if (read := app._receipt_read) is not None:
        await asyncio.wait_for(read, 4)
    assert "History" in drive.text() and "Full access" in drive.text()


async def test_the_inbox_review_backs_out_under_a_notification(tmp_path, monkeypatch):
    """Ctrl-C and Esc send nothing, so a paint-only layer above must not hold them."""
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr("zettcode.app.ui.inbox.list_daemons", lambda: [])
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(80, 24)
    sent = []

    class Client:
        roster = ()

        async def answer_choice(self, item, answer):
            sent.append((item, answer))
            return True

    app._choice_client = Client()
    item = Choice("daemon", str(uuid4()), "Review", SHORT_SCOPE, APPROVAL_OPTIONS, approval=True)
    app._receive_choices((item,))
    app._open_needs_you(tab="pending")
    await asyncio.sleep(0)
    widget = app._needs_you_widgets[-1]
    for key in ("ctrl_c", "escape"):
        drive.render()
        drive.press("enter")  # open inline approval detail
        assert widget.view_mode == "pending_detail"
        drive.render()
        app.notify(WIDE_NOTICE)
        assert app.app.screens.top.name == TOAST_SCREEN
        drive.press(key)
        assert widget.view_mode == "list" and app._choice_send is None  # backed out, nothing sent
        assert "Pending" in drive.text() and "APPROVAL" not in drive.text()
    assert sent == []


async def test_a_notification_follows_the_panel_and_credits_no_scope_it_covers(tmp_path, monkeypatch):
    """A toast placed once lands inside the scope when the terminal grows under it."""
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(38, 12)
    page, decisions = await _open_approval(app, tmp_path, monkeypatch)
    page_screen = app.app.screens.top
    drive.render()
    app.notify(WIDE_NOTICE)
    drive.resize(38, 24)  # a remembered row offset would put the toast inside the scope here
    drive.render()
    notice = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, Toast))
    assert notice.rect.bottom <= page.rect.y  # placed from the live layout, not from a remembered row
    assert not painted_over(app.app.screens, page_screen, page.rect)
    # A paint-only layer that does cover the panel — a stale one, or one the shell
    # did not place — credits nothing while it is there.
    cover = Screen(
        Overlay(
            [OverlaySlot(Toast(WIDE_NOTICE, duration=60), Anchor(horizontal="end", vertical="start", offset_y=14))]
        ),
        name=TOAST_SCREEN,
        interactive=False,
    )
    app.app.push_screen(cover)
    drive.render()  # the layer is placed on the next layout, as any pushed screen is
    assert painted_over(app.app.screens, page_screen, page.rect)
    for _ in range(5):
        drive.press("page_down")  # a page at a time, under the cover: these rows are not read
        drive.render()
    assert not page.ready and TAIL not in drive.text()  # the gate holds while the scope is covered
    app.app.pop_screen()  # the cover goes; the rows it hid are on screen again
    drive.render()
    _review_scope(drive, page)
    drive.press("down")
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.ALLOW_ONCE]


async def test_a_notification_stands_above_the_approval_choices(tmp_path, monkeypatch):
    """The choices sit at the bottom of the panel, on the corner a toast uses."""
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(80, 24)
    page, decisions = await _open_approval(app, tmp_path, monkeypatch, scope=SHORT_SCOPE)
    drive.render()
    assert page.ready  # the whole scope fits, so its choices are live at once
    assert "Deny" in drive.text() and "Allow once" in drive.text()
    app.notify(WIDE_NOTICE)
    frame = drive.text()
    assert app.app.screens.top.name == TOAST_SCREEN  # paint-only, and the layer above the panel
    assert WIDE_NOTICE[:40] in frame  # the notice is shown
    assert "Deny" in frame and "Allow once" in frame  # and both choices are still on screen
    assert not painted_over(app.app.screens, list(app.app.screens)[-2], page.rect)  # nothing covers the panel
    drive.press("down")
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.ALLOW_ONCE]


async def test_ctrl_c_denies_through_a_notification_over_the_approval(tmp_path, monkeypatch):
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(80, 24)
    page, decisions = await _open_approval(app, tmp_path, monkeypatch, scope=SHORT_SCOPE)
    drive.render()
    assert page.ready
    app.notify(WIDE_NOTICE)
    assert app.app.screens.top.name == TOAST_SCREEN
    drive.press("ctrl_c")  # the shell must find the panel under the paint-only layer
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.DENY]
    assert app.app.screens.top.name == "main" and app.app.screens.base is app.app.screens.top


def test_a_covered_approval_takes_no_positive_answer_but_still_denies():
    """The panel's own rule, for a cover the toast's placement could not avoid."""
    answers: list[ApprovalDecision] = []
    covered = {"now": False}
    page = HarnessApprovalPage(
        "AGY",
        ApprovalRequest("session", "request", "Review", SHORT_SCOPE),
        ApprovalCapability.ONCE,
        on_answer=answers.append,
        deny_on_unmount=False,
        occluded=lambda: covered["now"],
    )
    drive = Harness(page, width=80, height=24)
    drive.render()
    assert page.ready  # reviewed in full while nothing painted over it
    covered["now"] = True
    drive.render()  # the panel repaints under the cover: the gate closes again
    assert not page.ready
    drive.press("down")
    drive.press("enter")
    assert answers == []  # the row it would confirm is not on screen
    covered["now"] = False
    drive.render()
    assert page.ready
    drive.press("escape")
    assert answers == [ApprovalDecision.DENY]  # denying needs no such wait


def _prompt_rows(width: int) -> list[str]:
    """Return the numbered rows of the native prompt, without the selection marker."""
    page = ApprovalPage("rm -rf build", on_choice=lambda choice: None, permission="ask")
    lines = (line.strip().lstrip(MARKER).strip() for line in Harness(page, width=width, height=24).text().splitlines())
    return [line for line in lines if line[:1].isdigit() and line[1:3] == ". "]


def test_the_native_prompt_keeps_what_separates_its_rows_when_they_do_not_fit():
    """34 columns is narrow enough that even the brief form no longer fits."""
    rows = _prompt_rows(34)
    assert "3. Run sandboxed (s)" in rows
    assert "4. Full access (a)" in rows
    assert sum("sandbox" in row for row in rows) == 1 and sum("full access" in row.lower() for row in rows) == 1
    # The set abbreviates together: four sentences and one clipped row would read as odd.
    assert not any("stop asking" in row for row in rows)
    for key in ("(y)", "(p)", "(s)", "(a)", "(esc)"):
        assert any(row.endswith(key) for row in rows), key


def test_the_native_prompt_keeps_that_s_and_a_stop_asking_when_there_is_room():
    """56 columns fits the brief form, which says what the two rows do to later commands."""
    rows = _prompt_rows(56)
    assert "3. Sandbox; no more asks (s)" in rows
    assert "4. Full access; no more asks (a)" in rows
    assert not any("stop asking" in row for row in rows)  # still the brief form, not the sentence


def test_the_native_prompt_spells_its_rows_out_when_there_is_room():
    rows = _prompt_rows(72)
    assert "3. Yes, and stop asking; run commands sandboxed (s)" in rows
    assert "4. Yes, and stop asking; full access, no sandbox (a)" in rows


def test_approval_page_non_compact_command_card_wraps_inside_rail_without_clipping():
    from zettcode.app.ui.widgets.approval_page import ApprovalChoice

    # Width=40 => room=36, non-compact card leaves cmd_room=34 after ``▎ `` rail.
    cmd = "echo " + "a" * 29 + "XY"  # 36 chars total -> must wrap so 'XY' is never clipped.
    answers: list[ApprovalChoice] = []
    page = ApprovalPage(cmd, on_choice=answers.append, permission="ask")
    drive = Harness(page, width=40, height=24)
    text = drive.text()
    assert "XY" in text
    # Clicking the first option row still hits option 0 cleanly when command wrapped to 2 lines.
    opt_y = next(idx for idx, line in enumerate(text.splitlines()) if "1. " in line)
    drive.click(4, opt_y)
    assert answers == [ApprovalChoice.RUN]
