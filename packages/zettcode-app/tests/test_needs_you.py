"""Comprehensive tests for the ``Needs you`` left-sidebar entry, inline right-sidebar review, and reply history."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.session_driver import PendingApproval, PendingQuestion
from zettcode.app.agent.workbench import TuiSessionState
from zettcode.app.operator_inbox import ApprovalReceipt, InboxStore, ReplyHistoryEntry
from zettcode.app.ui.inbox import NEEDS_YOU_PANEL_NAME
from zettcode.app.ui.widgets.approval_page import ApprovalChoice
from zettcode.app.ui.widgets.needs_you_panel import (
    HistoryRecord,
    InlineSubmission,
    NeedsYouItem,
    NeedsYouSnapshot,
    NeedsYouWidget,
    QuestionStep,
    _strip_simple_markdown,
)
from zettcode.broker.choices import HARNESS_APPROVAL_OPTIONS, SHELL_APPROVAL_OPTIONS, Choice
from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    QuestionOption,
    QuestionRequest,
    UserQuestion,
)
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.sdk.events import ApprovalRequested, QuestionAsked
from zettcode.session_mode import MODE_BOT
from zettcode.tui import MouseAction, MouseEvent, RichText, Widget
from zettcode.tui.testing import Harness


def test_slash_inbox_command_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    command_names = {cmd.name for cmd in app.commands}
    assert "/inbox" not in command_names
    assert not app._is_command("/inbox")


@pytest.mark.asyncio
async def test_sidebar_needs_you_row_opens_right_sidebar_and_inline_history_detail_without_modals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    store = InboxStore()
    store.record_reply(
        ReplyHistoryEntry(
            dedup_key="reply:demo-1",
            kind="question",
            title="Choose database engine",
            prompt="Which engine should store local history?",
            answer="SQLite WAL",
            outcome="answered",
            decided_at=datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc),
            session_id="sess-1",
            session_title="Architecture review",
            harness="claude-code",
            workspace="zettcode",
        )
    )

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    drive = Harness(app=app.app)
    drive.resize(128, 24)
    app._toggle_sidebar()
    snap = drive.render()
    assert "Needs you" in snap.text
    assert "History" in snap.text

    # Click the Needs you row in the left sidebar -> opens Right Sidebar on History tab!
    assert app._sidebar is not None
    ny_y = app._sidebar.row_screen_y(("needs_you", None, "needs_you"))
    assert ny_y is not None
    drive.dispatch(MouseEvent(x=app._sidebar.rect.x + 4, y=ny_y, action=MouseAction.DOWN, button=0))
    if (read := app._receipt_read) is not None:
        await asyncio.wait_for(read, 4)

    assert app._right_panel_visible is True
    assert app._right_panel_pinned_name == NEEDS_YOU_PANEL_NAME
    widget = app._right_panel_widget
    assert isinstance(widget, NeedsYouWidget)
    assert widget.active_tab == "history"
    assert widget.view_mode == "list"
    rendered = drive.render().text
    assert "Choose database engine" in rendered
    assert "SQLite WAL" in rendered

    # Enter opens History detail INLINE inside the right sidebar (zero extra modal!).
    drive.press("enter")
    assert app.app.screens.top is app.app.screens.base
    assert widget.view_mode == "history_detail"
    detail_text = drive.render().text
    assert "YOUR REPLY" in detail_text
    assert "SQLite WAL" in detail_text
    assert "Which engine" in detail_text and "local history?" in detail_text

    # Esc returns smoothly to the History list inside the right sidebar.
    drive.press("escape")
    assert widget.view_mode == "list"
    assert app._right_panel_visible is True

    # Clicking Needs you row again toggles the right sidebar closed cleanly.
    drive.dispatch(MouseEvent(x=app._sidebar.rect.x + 4, y=ny_y, action=MouseAction.DOWN, button=0))
    assert app._right_panel_visible is False
    assert app._right_panel_pinned_name is None


@pytest.mark.asyncio
async def test_inline_single_select_multi_select_text_and_approval_in_right_sidebar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(136, 28)

    sent: list[tuple[Choice, object]] = []

    class FakeClient:
        roster = ()

        async def answer_choice(self, choice: Choice, answer: object) -> bool:
            sent.append((choice, answer))
            return True

    app._choice_client = FakeClient()

    c_single = Choice("d1", str(uuid4()), "Pick release channel", "Choose one:", ("Stable", "Beta", "Nightly"))
    c_multi = Choice(
        "d2",
        str(uuid4()),
        "Pick modules",
        "Check all to include:",
        ("Sidebar", "History", "Keybinds"),
        multiple=True,
        allow_text=True,
    )
    c_appr = Choice(
        "d3", str(uuid4()), "Run migration", "alembic upgrade head", HARNESS_APPROVAL_OPTIONS, approval=True
    )
    app._receive_choices((c_single, c_multi, c_appr))
    app._open_needs_you(tab="pending")
    widget = app._right_panel_widget
    assert isinstance(widget, NeedsYouWidget)

    # List clearly distinguishes Approval, Single, and Multi without clutter.
    list_text = drive.render().text
    assert "Approval" in list_text
    assert "Single · 3" in list_text
    assert "Multi · 3" in list_text

    # 1. Approval (first by urgency): Deny-first, Full access requires Shift+F confirm, ZERO popup!
    drive.press("enter")
    assert app.app.screens.top is app.app.screens.base
    assert widget.view_mode == "pending_detail"
    appr_text = drive.render().text
    assert "APPROVAL" in appr_text
    assert "alembic upgrade head" in appr_text
    assert "Deny" in appr_text and "Allow once" in appr_text and "Full access" in appr_text
    drive.press("down")
    drive.press("down")
    drive.press("enter")
    assert "Confirm Full access (Shift+F)" in drive.render().text
    assert app._choice_send is None
    drive.write("F")
    assert app._choice_send is not None
    await asyncio.wait_for(app._choice_send, 2)
    assert sent[-1] == (c_appr, 2)
    assert widget.view_mode == "list"

    # Remove answered approval from broker state.
    app._receive_choices((c_single, c_multi))

    # 2. Single-select: open inline, press '2' -> picks Beta immediately!
    drive.render()
    drive.press("enter")
    single_text = drive.render().text
    assert app.app.screens.top is app.app.screens.base
    assert "SINGLE" in single_text
    assert "Stable" in single_text and "Beta" in single_text
    drive.write("2")
    assert app._choice_send is not None
    await asyncio.wait_for(app._choice_send, 2)
    assert sent[-1] == (c_single, 1)
    assert widget.view_mode == "list"

    app._receive_choices((c_multi,))

    # 3. Multi-select: checkboxes toggle with Space & number keys, Enter submits checked tuple!
    drive.render()
    drive.press("enter")
    multi_text = drive.render().text
    assert app.app.screens.top is app.app.screens.base
    assert "MULTI-SELECT" in multi_text
    assert "[ ] 1. Sidebar" in multi_text
    # Submitting with 0 checked shows gentle feedback without sending.
    drive.press("enter")
    assert "Check at least one option." in drive.render().text
    assert app._choice_send is None
    # Toggle option 1 with Space, option 3 with '3'.
    drive.press("space")
    assert "[✓] 1. Sidebar" in drive.render().text
    drive.write("3")
    checked_text = drive.render().text
    assert "[✓] 3. Keybinds" in checked_text
    assert "Submit (2 selected)" in checked_text
    drive.press("enter")
    assert app._choice_send is not None
    await asyncio.wait_for(app._choice_send, 2)
    assert sent[-1] == (c_multi, (0, 2))
    assert widget.view_mode == "list"

    if app._receipt_writes:
        await asyncio.gather(*app._receipt_writes)

    # All 3 replies now appear in History!
    app._receive_choices(())
    drive.press("tab")
    hist_text = drive.render().text
    assert "Full access" in hist_text
    assert "Beta" in hist_text
    assert "Sidebar, Keybinds" in hist_text


@pytest.mark.asyncio
async def test_workbench_background_approval_and_multiselect_question_resolve_inline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    wb = app._ensure_workbench()
    ws = app.client.workspace
    drive = Harness(app=app.app)
    drive.resize(136, 28)

    loop = asyncio.get_running_loop()
    appr_future: asyncio.Future[ApprovalDecision] = loop.create_future()
    q_future: asyncio.Future[object] = loop.create_future()

    bot_sess = TuiSessionState(
        "ext:claude-code:bot-s1",
        ws,
        runtime_kind="external",
        session_id="bot-s1",
        harness_id="claude-code",
        mode=MODE_BOT,
        bot_id="bot-alpha",
        title="Release Bot",
        status="waiting_approval",
        attention_since=100.0,
        pending_approval=PendingApproval(
            session_key="ext:claude-code:bot-s1",
            call_id="req-bot-1",
            command="git push origin main",
            remember_supported=True,
            kind="external",
            harness_id="claude-code",
            external_request=ApprovalRequest("bot-s1", "req-bot-1", "shell", "git push origin main"),
            external_capability=ApprovalCapability.FULL,
            external_future=appr_future,
        ),
    )
    wb.add_session(bot_sess)

    ext_q_req = QuestionRequest(
        "q-s2",
        "req-q2",
        (
            UserQuestion(
                "Target",
                "Pick environments",
                (QuestionOption("Dev"), QuestionOption("Staging"), QuestionOption("Prod")),
                multi_select=True,
            ),
            UserQuestion("Notes", "Any release note?", (), allow_text=True),
        ),
    )
    q_sess = TuiSessionState(
        "ext:codex:q-s2",
        ws,
        runtime_kind="external",
        session_id="q-s2",
        harness_id="codex",
        title="Deploy helper",
        status="waiting_question",
        attention_since=120.0,
        pending_question=PendingQuestion(
            session_key="ext:codex:q-s2",
            call_id="req-q2",
            question="Pick environments",
            options=("Dev", "Staging", "Prod"),
            allow_multiple=True,
            kind="external",
            harness_id="codex",
            external_request=ext_q_req,
            external_future=q_future,
        ),
    )
    wb.add_session(q_sess)

    active_before = wb.active_session_key
    app._open_needs_you(tab="pending")
    widget = app._right_panel_widget
    assert isinstance(widget, NeedsYouWidget)

    # Approve background Bot inline without switching away from active session!
    drive.render()
    drive.press("enter")
    drive.render()
    drive.press("down")  # Allow once
    drive.press("enter")
    assert appr_future.done() and appr_future.result() is ApprovalDecision.ALLOW_ONCE
    assert bot_sess.pending_approval is None
    assert wb.active_session_key == active_before

    # Answer 2-step external question batch (multi-select step 1 + text step 2) completely inline!
    drive.render()
    drive.press("enter")
    assert "Q 1/2" in drive.render().text
    drive.write("1")
    drive.write("2")
    drive.press("enter")
    assert "Q 2/2" in drive.render().text
    drive.paste("Ready for QA")
    drive.press("enter")
    assert q_future.done() and q_future.result() == ((0, 1), "Ready for QA")
    assert q_sess.pending_question is None
    assert wb.active_session_key == active_before


@pytest.mark.asyncio
async def test_primary_approval_and_ask_user_record_into_reply_history_and_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    drive = Harness(app=app.app)
    drive.resize(128, 24)

    approved: list[object] = []
    answered: list[object] = []

    class FakeApproval(ApprovalRequested):
        def approve(self, *, remember: bool = False) -> None:
            approved.append(remember)

        def deny(self) -> None:
            approved.append("denied")

    class FakeQuestion(QuestionAsked):
        def answer(self, value: str) -> None:
            answered.append(value)

        def decline(self) -> None:
            answered.append(None)

    ev = FakeApproval(session_id="primary-1", call_id="call-a1", command="pytest -q", work_dir="/tmp")
    app._approval_requested(ev)
    app._respond(ev, ApprovalChoice.RUN)

    q = FakeQuestion(session_id="primary-1", call_id="call-q1", question="Ship v0.8 now?", options=("Yes", "Later"))
    app._ask_requested(q)
    app._answer_ask(q, "Yes")

    if app._receipt_writes:
        await asyncio.gather(*app._receipt_writes)

    InboxStore().record_approval(
        ApprovalReceipt("legacy-daemon", "req-legacy", datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc), True, True)
    )

    app._open_needs_you(tab="history")
    if (read := app._receipt_read) is not None:
        await asyncio.wait_for(read, 4)

    widget = app._right_panel_widget
    assert isinstance(widget, NeedsYouWidget)
    text = drive.render().text
    assert "Allowed once" in text
    assert "pytest -q" in text
    assert "Ship v0.8 now?" in text
    assert "Full access" in text

    assert widget.history_filter == "all"
    drive.press("f")
    assert widget.history_filter == "approval"
    appr_text = drive.render().text
    assert "Allowed once" in appr_text
    assert "Ship v0.8 now?" not in appr_text

    drive.press("f")
    assert widget.history_filter == "question"
    q_text = drive.render().text
    assert "Ship v0.8 now?" in q_text
    assert "Allowed once" not in q_text

    drive.press("f")
    assert widget.history_filter == "note"
    assert "No notes in history" in drive.render().text

    drive.press("f")
    assert widget.history_filter == "all"


@pytest.mark.asyncio
async def test_needs_you_coexists_with_bot_right_panel_and_falls_back_to_modal_on_narrow_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))

    class DummyBotPanel(RightPanelProvider):
        name = "bot-tasks"
        title = "Bot Tasks"
        modes = (MODE_BOT,)
        auto_open = True
        priority = 10

        def build(self, context: RightPanelContext) -> Widget:
            del context
            return RichText("BOT TASKS BODY")

    app = build_app()
    app._workspaces_file = tmp_path / "workspaces.json"
    from dataclasses import replace

    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, right_panels=(DummyBotPanel(),))
    wb = app._ensure_workbench()
    bot_sess = TuiSessionState("native:b1", app.client.workspace, session_id="b1", mode=MODE_BOT, bot_id="b1")
    wb.add_session(bot_sess)
    wb.activate_session("native:b1")

    drive = Harness(app=app.app)
    drive.resize(128, 24)
    app._sync_right_panel()
    assert app._right_panel_provider is not None and app._right_panel_provider.name == "bot-tasks"
    assert "BOT TASKS BODY" in drive.render().text

    app._open_needs_you(tab="pending")
    assert app._right_panel_provider is not None and app._right_panel_provider.name == NEEDS_YOU_PANEL_NAME
    assert "All caught up" in drive.render().text

    # Closing Needs you when it was pinned over an auto-open BotTasksPanel restores BotTasksPanel!
    app._close_right_panel()
    assert app._right_panel_pinned_name is None
    assert app._right_panel_visible is True
    assert app._right_panel_provider is not None and app._right_panel_provider.name == "bot-tasks"
    assert "BOT TASKS BODY" in drive.render().text

    # Narrow terminal fallback + modal deduplication (opening twice does not stack two modals!)
    drive.resize(72, 18)
    app._open_needs_you(tab="pending")
    top_before = app.app.screens.top
    assert isinstance(top_before.widget, NeedsYouWidget)
    assert "All caught up" in drive.render().text
    app._open_needs_you(tab="history")
    assert app.app.screens.top is top_before
    assert top_before.widget.active_tab == "history"
    drive.press("escape")
    assert app.app.screens.top is app.app.screens.base


def test_ctrl_x_y_toggles_needs_you_and_ctrl_x_bang_opens_when_local_note_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    drive = Harness(app=app.app)
    drive.resize(128, 24)

    drive.press("ctrl_x")
    drive.write("y")
    assert app._right_panel_visible is True
    assert app._right_panel_pinned_name == NEEDS_YOU_PANEL_NAME

    drive.press("ctrl_x")
    drive.write("y")
    assert app._right_panel_visible is False

    app._operator_note_count = 1
    app._workbench_jump_attention()
    assert app._right_panel_visible is True
    assert app._right_panel_pinned_name == NEEDS_YOU_PANEL_NAME


def test_p0_approval_read_all_gate_is_non_sticky_and_blocks_bypass_vectors():
    """Verify OI5: pre-paint PgDn, scroll-back-up, resize-smaller, repeat-burst, and zero-row prompt all block allow."""
    submitted: list[InlineSubmission] = []
    long_scope = "\n".join(f"line-{i:03d}  exact   spaces" for i in range(60))
    item = NeedsYouItem(
        id="appr-long",
        kind="approval",
        source_kind="broker",
        title="Run long script",
        body=long_scope,
        source_label="daemon-1",
        source_meta=("Session: daemon-1",),
        can_run_safe=True,
        can_full_access=True,
    )
    snap = NeedsYouSnapshot(pending=(item,))
    widget = NeedsYouWidget(snapshot_provider=lambda: snap, on_submit_inline=lambda s: submitted.append(s) or True)
    drive = Harness(widget, width=44, height=18)

    # 1. Pre-paint PgDn MUST NOT unlock allow_once!
    widget.open_pending_item(item)
    drive.press("page_down")
    drive.render()
    drive.press("down")  # Allow once
    drive.press("enter")
    assert submitted == []

    # 2. Held repeat=True burst on approval must NOT skip unread rows!
    for _ in range(40):
        drive.press("page_down", repeat=True)
    drive.render()
    drive.press("enter")
    assert submitted == []

    # 3. Scroll legitimately to bottom -> render -> then scroll UP -> gate MUST re-lock (non-sticky)!
    for _ in range(40):
        if "line-059" in drive.render().text:
            break
        drive.press("page_down")
    assert "line-059" in drive.render().text
    drive.press("page_up")
    drive.render()
    drive.press("enter")
    assert submitted == []

    # 4. Scroll to bottom again -> resize smaller so scope overflows again -> gate MUST re-lock!
    for _ in range(40):
        if "line-059" in drive.render().text:
            break
        drive.press("page_down")
    assert "line-059" in drive.render().text
    drive.resize(22, 12)
    drive.render()
    drive.press("enter")
    assert submitted == []

    # 5. Tiny height where prompt paints zero rows -> cannot act on an unpainted frame!
    drive.resize(44, 4)
    drive.render()
    drive.press("enter")
    assert submitted == []

    # 6. Restore comfortable height, read all to bottom, then Allow once succeeds!
    drive.resize(44, 18)
    for _ in range(40):
        if "line-059" in drive.render().text:
            break
        drive.press("page_down")
    drive.render()
    drive.press("enter")
    assert len(submitted) == 1 and submitted[0].action == "allow_once"


def test_full_access_mouse_confirm_warnings_and_occlusion_guard():
    """Full access supports mouse confirm button + second click with warnings, and occlusion blocks positive answers."""
    submitted: list[InlineSubmission] = []
    occluded = {"now": False}
    item = NeedsYouItem(
        id="appr-full",
        kind="approval",
        source_kind="broker",
        title="Shell command",
        body="  echo   exact  spaces  ",
        source_label="daemon-1",
        source_meta=("Session: daemon-1",),
        can_run_safe=True,
        can_full_access=True,
    )
    snap = NeedsYouSnapshot(pending=(item,))
    widget = NeedsYouWidget(
        snapshot_provider=lambda: snap,
        on_submit_inline=lambda s: submitted.append(s) or True,
        occluded=lambda: occluded["now"],
    )
    drive = Harness(widget, width=48, height=22)
    widget.open_pending_item(item)
    rendered = drive.render().text
    # Literal whitespace in approval scope is preserved (never stripped or collapsed)!
    assert "    echo   exact  spaces" in rendered
    assert "Sandbox (safe)" in rendered and "Full access" in rendered

    # Occlusion blocks positive Allow once / Full access!
    occluded["now"] = True
    drive.render()
    drive.press("down")  # Allow once
    drive.press("enter")
    assert submitted == []
    occluded["now"] = False
    drive.render()

    # Click Full access row -> enters confirm state showing explicit warnings + clickable Confirm button!
    full_hitbox = widget._option_hitboxes[-1]
    drive.dispatch(MouseEvent(x=4, y=full_hitbox[0], action=MouseAction.DOWN, button=0))
    confirm_text = drive.render().text
    assert "Full access: allows all later actions" in confirm_text
    assert widget._confirm_full_hitbox is not None

    # Clicking the Confirm button completes Full access via mouse!
    cy, cx0, _ = widget._confirm_full_hitbox
    drive.dispatch(MouseEvent(x=cx0 + 2, y=cy, action=MouseAction.DOWN, button=0))
    assert len(submitted) == 1 and submitted[0].action == "full"


@pytest.mark.asyncio
async def test_shell_approval_permission_change_for_broker_and_native_workbench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Shell approvals in Needs you allow directly changing permission (Sandbox safe / Full access / Always)."""
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    app.app.begin_painting()
    drive = Harness(app=app.app)
    drive.resize(136, 28)

    sent: list[tuple[Choice, object]] = []

    class FakeClient:
        roster = ()

        async def answer_choice(self, choice: Choice, answer: object) -> bool:
            sent.append((choice, answer))
            return True

    app._choice_client = FakeClient()
    shell_choice = Choice(
        "daemon-sh",
        str(uuid4()),
        "ZettCode: shell command",
        'Command (JSON string): "git status"',
        SHELL_APPROVAL_OPTIONS,
        approval=True,
    )
    app._receive_choices((shell_choice,))
    app._open_needs_you(tab="pending")
    drive.render()
    drive.press("enter")
    detail = drive.render().text
    assert "Sandbox (safe)" in detail and "Full access" in detail
    drive.press("down")  # Allow once
    drive.press("down")  # Sandbox (safe)
    drive.press("enter")
    if app._choice_send is not None:
        await asyncio.wait_for(app._choice_send, 2)
    assert sent == [(shell_choice, 2)]

    # Verify native workbench shell approval can switch permission to "safe" AND "always" records allowed_remembered!
    wb = app._ensure_workbench()
    primary = wb.sessions[app._primary_session_key]
    primary.permission = "ask"
    approved_calls: list[bool] = []
    perm_changes: list[str] = []
    monkeypatch.setattr(app, "change_permission", lambda level, remember=True: perm_changes.append(level) or level)

    class FakeEvent(ApprovalRequested):
        def approve(self, *, remember: bool = False) -> None:
            approved_calls.append(remember)

        def deny(self) -> None:
            approved_calls.append(False)

    ev_safe = FakeEvent(session_id="p1", call_id="c-safe", command="pytest -q")
    primary.pending_approval = PendingApproval(
        session_key=primary.key,
        call_id="c-safe",
        command="pytest -q",
        remember_supported=True,
        kind="native",
        native_event=ev_safe,
    )
    primary.status = "waiting_approval"
    app._receive_choices(())

    # Header badge count and sidebar count stay unified (both include workbench pending approvals!).
    assert app._needs_you_badge_count() == 1
    assert app._needs_you_summary().total == 1

    drive.render()
    drive.press("enter")
    wb_detail = drive.render().text
    assert "Always this command" in wb_detail and "Sandbox (safe)" in wb_detail and "Full access" in wb_detail
    # Pick Always this command first to confirm it records "allowed_remembered" (NOT "full_access")!
    drive.press("down")  # Allow once
    drive.press("down")  # Always this command
    drive.press("enter")
    assert approved_calls == [True]
    assert any(rec.outcome == "allowed_remembered" for rec in app._reply_history)

    # Next pending approval: switch permission to Sandbox (safe)!
    ev_safe2 = FakeEvent(session_id="p1", call_id="c-safe-2", command="make test")
    primary.pending_approval = PendingApproval(
        session_key=primary.key,
        call_id="c-safe-2",
        command="make test",
        remember_supported=True,
        kind="native",
        native_event=ev_safe2,
    )
    primary.status = "waiting_approval"
    drive.render()
    drive.press("enter")
    drive.render()
    drive.press("down")  # Allow once
    drive.press("down")  # Always this command
    drive.press("down")  # Sandbox (safe)
    drive.press("enter")
    assert perm_changes == ["safe"]
    assert approved_calls == [True, False]
    assert any(rec.outcome == "allowed_safe" for rec in app._reply_history)


@pytest.mark.asyncio
async def test_inline_workbench_error_does_not_record_false_success_and_history_read_does_not_clobber_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    wb = app._ensure_workbench()
    primary = wb.sessions[app._primary_session_key]

    class RaisingEvent(ApprovalRequested):
        def approve(self, *, remember: bool = False) -> None:
            raise RuntimeError("boom")

        def deny(self) -> None:
            raise RuntimeError("boom")

    ev = RaisingEvent(session_id="p1", call_id="c-err", command="echo hi")
    pa = PendingApproval(session_key=primary.key, call_id="c-err", command="echo hi", kind="native", native_event=ev)
    primary.pending_approval = pa
    primary.status = "waiting_approval"

    item = app._needs_you_pending_items()[0]
    ok = app._handle_inline_submission(InlineSubmission(item=item, action="allow_once"))
    assert ok is False
    assert primary.pending_approval is pa  # Not falsely cleared!
    assert app._reply_history == ()  # No false history recorded!
    assert "boom" in app._choice_status

    # Reply history race: recording a reply must NOT flip _history_loaded=True, and an older DB read must keep it!
    assert app._history_loaded is False
    app._record_reply_history(
        dedup_key="race:1",
        kind="question",
        title="Race test",
        prompt="Keep me?",
        answer="Yes",
        outcome="answered",
    )
    assert app._history_loaded is False
    # Simulate DB read returning empty before the async write lands
    monkeypatch.setattr(app._operator_inbox, "reply_history", lambda: ())
    monkeypatch.setattr(app._operator_inbox, "approval_receipts", lambda: ())
    await app._read_approval_history()
    assert app._history_loaded is True
    assert any(e.dedup_key == "race:1" for e in app._reply_history)


def test_cjk_cursor_viewport_paste_sanitization_and_markdown_safety():
    """Verify CJK mid-string cursor editing, paste sanitization/cap, and markdown underscore preservation."""
    assert _strip_simple_markdown("Call `__init__` with **bold** and __emph__") == "Call `__init__` with bold and emph"

    submitted: list[InlineSubmission] = []
    item = NeedsYouItem(
        id="q-cjk",
        kind="question",
        source_kind="broker",
        title="中文输入测试",
        body="请输入内容",
        source_label="daemon-cjk",
        steps=(QuestionStep(title="中文输入测试", prompt="请输入内容", options=(), allow_text=True),),
    )
    snap = NeedsYouSnapshot(pending=(item,))
    widget = NeedsYouWidget(snapshot_provider=lambda: snap, on_submit_inline=lambda s: submitted.append(s) or True)
    drive = Harness(widget, width=30, height=16)
    widget.open_pending_item(item)
    drive.render()

    # Paste with disallowed control chars (\x1b, \x00) and CJK text
    drive.paste("你好世界\x1b[31m测试输入超长中文文本内容预览\x00结尾")
    assert "\x1b" not in widget._detail_text and "\x00" not in widget._detail_text
    # Move cursor left into the middle and insert text
    for _ in range(4):
        drive.press("left")
    drive.write("中")
    frame = drive.render()
    assert "中" in frame.text

    # Oversized paste (>4096 chars) is capped cleanly
    drive.paste("x" * 5000)
    assert len(widget._detail_text) == 4096
    assert "capped" in widget._detail_feedback


def test_history_detail_mouse_jump_and_filter_chips_when_empty():
    jumped: list[str] = []
    rec = HistoryRecord(
        id="h-jump",
        kind="approval",
        title="pytest",
        prompt="pytest -q",
        answer="Sandbox (safe)",
        outcome="allowed_safe",
        session_id="sess-42",
        session_title="Worker 42",
    )
    snap = NeedsYouSnapshot(pending=(), history=(rec,), history_loaded=True)
    widget = NeedsYouWidget(
        snapshot_provider=lambda: snap,
        on_submit_inline=lambda _: True,
        on_jump_session=jumped.append,
        initial_tab="history",
    )
    drive = Harness(widget, width=42, height=18)
    # Filter to "note" -> empty filtered view still renders clickable filter chips!
    widget.set_filter("note")
    drive.render()
    assert len(widget._filter_hitboxes) >= 2
    # Click "All" chip back
    fy, fx0, _, _ = widget._filter_hitboxes[0]
    drive.dispatch(MouseEvent(x=fx0 + 1, y=fy, action=MouseAction.DOWN, button=0))
    assert widget.history_filter == "all"

    # Open history detail and click the ↗ session pill!
    drive.render()
    drive.press("enter")
    detail_text = drive.render().text
    assert "SANDBOX" in detail_text
    assert widget._jump_hitbox is not None
    jy, jx0, _ = widget._jump_hitbox
    drive.dispatch(MouseEvent(x=jx0 + 2, y=jy, action=MouseAction.DOWN, button=0))
    assert jumped == ["sess-42"]


def test_p0_unpainted_options_and_batched_page_down_burst_cannot_submit():
    """Verify OI5/OI11: unpainted options (tiny height, quick keys, Down+Enter burst) and non-repeat PgDn bursts block."""
    submitted: list[InlineSubmission] = []
    # 1. Tiny height 4-choice shell approval: only first 2 options painted -> Down x2 + Enter without painting option 2 blocked!
    shell_item = NeedsYouItem(
        id="appr-tiny",
        kind="approval",
        source_kind="broker",
        title="Shell",
        body="echo ok",
        source_label="d1",
        can_run_safe=True,
        can_full_access=True,
        full_access_scope="daemon",
    )
    snap = NeedsYouSnapshot(pending=(shell_item,))
    widget = NeedsYouWidget(snapshot_provider=lambda: snap, on_submit_inline=lambda s: submitted.append(s) or True)
    drive = Harness(widget, width=32, height=11)
    widget.open_pending_item(shell_item)
    drive.render()
    assert 2 not in widget._detail_painted_options
    # Down x2 + Enter in one batch (without rendering option 2 into view) MUST NOT submit unpainted option 2!
    drive.press("down")
    drive.press("down")
    drive.press("enter")
    assert submitted == []

    # 2. 9-option single-select where only options 1-3 paint -> pressing '9' MUST NOT submit unpainted option 9!
    q_item = NeedsYouItem(
        id="q-nine",
        kind="question",
        source_kind="broker",
        title="Pick one",
        body="Line 1\nLine 2\nLine 3",
        source_label="d1",
        steps=(
            QuestionStep(
                title="Pick one",
                prompt="Line 1\nLine 2\nLine 3",
                options=tuple(f"Opt{i}" for i in range(1, 10)),
                multiple=False,
                allow_text=False,
            ),
        ),
    )
    snap_q = NeedsYouSnapshot(pending=(q_item,))
    wq = NeedsYouWidget(snapshot_provider=lambda: snap_q, on_submit_inline=lambda s: submitted.append(s) or True)
    dq = Harness(wq, width=34, height=14)
    wq.open_pending_item(q_item)
    dq.render()
    assert 8 not in wq._detail_painted_options
    dq.write("9")
    assert submitted == []

    # 3. Non-repeat PageDown burst (20x without intermediate render) MUST NOT skip unread rows on an approval!
    long_item = NeedsYouItem(
        id="appr-burst",
        kind="approval",
        source_kind="broker",
        title="Long",
        body="\n".join(f"row-{i:02d}" for i in range(60)),
        source_label="d1",
    )
    snap_l = NeedsYouSnapshot(pending=(long_item,))
    wl = NeedsYouWidget(snapshot_provider=lambda: snap_l, on_submit_inline=lambda s: submitted.append(s) or True)
    dl = Harness(wl, width=40, height=16)
    wl.open_pending_item(long_item)
    dl.render()
    for _ in range(20):
        dl.press("page_down", repeat=False)
    dl.render()
    dl.press("down")  # Allow once
    dl.press("enter")
    assert submitted == []
    assert "row-59" not in dl.render().text


def test_full_access_warnings_match_scope_and_rejected_submission_shows_inline_feedback():
    """Full access warning matches connection vs daemon vs session scope, and rejected inline action shows feedback."""
    for scope, expected_phrase in (
        ("connection", "Never carried on resume"),
        ("daemon", "persists to its daemon record"),
        ("session", "remembers it for this session"),
    ):
        item = NeedsYouItem(
            id=f"appr-{scope}",
            kind="approval",
            source_kind="broker",
            title="Run",
            body="echo hi",
            source_label="d1",
            can_full_access=True,
            full_access_scope=scope,  # type: ignore[arg-type]
        )
        snap = NeedsYouSnapshot(pending=(item,), status_message="Rejected by backend", status_tone="error")
        widget = NeedsYouWidget(snapshot_provider=lambda s=snap: s, on_submit_inline=lambda _: False)
        drive = Harness(widget, width=60, height=20)
        widget.open_pending_item(item)
        drive.render()
        # Trigger Full access confirmation
        drive.press("down")
        drive.press("down")
        drive.press("enter")
        assert expected_phrase in drive.render().text
        # Confirming when on_submit_inline returns False keeps detail open and shows inline feedback!
        drive.write("F")
        assert widget.view_mode == "pending_detail"
        assert "Rejected by backend" in drive.render().text


@pytest.mark.asyncio
async def test_async_driver_false_return_and_default_pending_tab_for_unloaded_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    wb = app._ensure_workbench()
    sess = TuiSessionState("native:d1", app.client.workspace, session_id="d1", title="BG Worker")
    perm_called: list[str] = []

    class FalseDriver:
        async def resolve_approval(self, pending, *, approve, remember=False, decision=None):
            return False

    sess.driver = FalseDriver()  # type: ignore[assignment]
    pa = PendingApproval(session_key=sess.key, call_id="call-f", command="rm -rf /tmp/x", kind="native")
    sess.pending_approval = pa
    sess.status = "waiting_approval"
    wb.add_session(sess)
    monkeypatch.setattr(app, "change_permission", lambda level, remember=True: perm_called.append(level) or level)

    item = app._needs_you_pending_items()[0]
    app._handle_inline_submission(InlineSubmission(item=item, action="full"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # Driver returned False -> MUST NOT record false success or escalate permission!
    assert app._reply_history == ()
    assert perm_called == []
    assert "no longer pending" in app._choice_status

    # Opening Needs you without explicit tab defaults to Pending when _operator_note_count > 0 even before load!
    drive = Harness(app=app.app)
    drive.resize(128, 24)
    app._operator_note_count = 1
    app._operator_notes = ()
    app._open_needs_you()
    assert isinstance(app._right_panel_widget, NeedsYouWidget)
    assert app._right_panel_widget.active_tab == "pending"


def test_combined_history_truncation_and_old_schema_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Combined history > 200 triggers receipt_limit_reached, while exact 200 does not; old schema without handled_at loads."""
    import sqlite3

    db_path = tmp_path / "inbox.sqlite3"
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(db_path))
    # Simulate legacy inbox table without handled_at column
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE inbox (id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, "
            "markdown INTEGER NOT NULL, options TEXT NOT NULL, status TEXT NOT NULL, selection INTEGER)"
        )
        db.execute("INSERT INTO inbox VALUES (1, 'Legacy note', 'body', 0, '[]', 'handled', NULL)")
    store = InboxStore(db_path)
    items = store.items()
    assert len(items) == 1 and items[0].title == "Legacy note" and items[0].handled_at is None

    # Dedup & combined-source truncation check
    app = build_app()
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    app._reply_history = tuple(
        ReplyHistoryEntry(
            dedup_key=f"q:{i}",
            kind="question",
            title=f"Q{i}",
            prompt="p",
            answer="a",
            outcome="answered",
            decided_at=now,
        )
        for i in range(120)
    )
    app._approval_receipts = tuple(ApprovalReceipt("d1", f"r-{i}", now, allowed=True) for i in range(80))
    recs, trunc = app._needs_you_history_and_truncated()
    assert len(recs) == 200 and trunc is False
    # Add 1 more receipt -> combined 201 > 200 -> truncated is True!
    app._approval_receipts = (*app._approval_receipts, ApprovalReceipt("d1", "r-extra", now, allowed=True))
    recs2, trunc2 = app._needs_you_history_and_truncated()
    assert len(recs2) == 200 and trunc2 is True


def test_round3_one_row_prompt_scroll_and_feedback_preservation():
    """1-row approval prompt advances row-by-row without deadlocking, and feedback banner is not clobbered."""
    submitted: list[InlineSubmission] = []
    item = NeedsYouItem(
        id="appr-1row",
        kind="approval",
        source_kind="broker",
        title="Run",
        body="line-a\nline-b\nline-c",
        source_label="d1",
    )
    snap = NeedsYouSnapshot(pending=(item,))
    widget = NeedsYouWidget(snapshot_provider=lambda: snap, on_submit_inline=lambda s: submitted.append(s) or True)
    # Compact height that gives prompt_h == 1
    drive = Harness(widget, width=48, height=11)
    widget.open_pending_item(item)
    drive.render()
    assert widget._detail_prompt_h == 1
    assert widget._detail_scope_seen_bottom is False

    # Attempting to allow before scrolling sets error feedback and it stays visible (not clobbered by PgDn hint)
    drive.press("down")  # Allow once
    drive.render()
    drive.press("enter")
    assert submitted == []
    assert "Scroll scope to bottom before" in drive.render().text

    # Stepping PageDown one frame at a time reaches the bottom even at prompt_h == 1
    for _ in range(widget._detail_prompt_total + 2):
        drive.press("page_down", repeat=False)
        drive.render()
        if widget._detail_scope_seen_bottom:
            break
    assert widget._detail_scope_seen_bottom is True
    drive.press("enter")
    assert len(submitted) == 1 and submitted[0].action == "allow_once"


def test_round3_batch_retry_no_duplicate_and_multiselect_unpainted_guard():
    """Retrying a rejected batch final step overwrites instead of appending; unpainted multi-select cannot be toggled."""
    # 1. Batch retry on rejected final step
    attempts: list[InlineSubmission] = []
    accept = False

    def _on_submit(sub: InlineSubmission) -> bool:
        attempts.append(sub)
        return accept

    batch_item = NeedsYouItem(
        id="batch-retry",
        kind="question",
        source_kind="local",
        title="Batch",
        body="",
        source_label="Session",
        steps=(
            QuestionStep(title="Q1", prompt="First?", options=("A", "B"), allow_text=False),
            QuestionStep(title="Q2", prompt="Second?", options=("X", "Y"), allow_text=False),
        ),
    )
    snap_b = NeedsYouSnapshot(pending=(batch_item,), status_message="Try again", status_tone="error")
    wb = NeedsYouWidget(snapshot_provider=lambda: snap_b, on_submit_inline=_on_submit)
    db = Harness(wb, width=48, height=18)
    wb.open_pending_item(batch_item)
    db.render()
    db.press("enter")  # Q1 -> (0,)
    db.render()
    db.press("enter")  # Q2 -> (0,) rejected
    assert len(attempts) == 1 and attempts[0].batch_answers == ((0,), (0,))
    assert wb.view_mode == "pending_detail"

    # Retry Q2 with option 1 -> must replace index 1, NOT append a 3rd entry!
    accept = True
    db.press("down")
    db.render()
    db.press("enter")
    assert len(attempts) == 2 and attempts[1].batch_answers == ((0,), (1,))
    assert wb.view_mode == "list"

    # 2. Multi-select batched navigation + submit-time seen-option guard
    multi_submitted: list[InlineSubmission] = []
    multi_item = NeedsYouItem(
        id="multi-tall",
        kind="question",
        source_kind="local",
        title="Pick many",
        body="Line 1\nLine 2",
        source_label="Session",
        steps=(
            QuestionStep(
                title="Pick many",
                prompt="Line 1\nLine 2",
                options=tuple(f"Choice{i}" for i in range(1, 10)),
                multiple=True,
                allow_text=False,
            ),
        ),
    )
    snap_m = NeedsYouSnapshot(pending=(multi_item,))
    wm = NeedsYouWidget(snapshot_provider=lambda: snap_m, on_submit_inline=lambda s: multi_submitted.append(s) or True)
    dm = Harness(wm, width=36, height=15)
    wm.open_pending_item(multi_item)
    dm.render()
    assert 8 not in wm._detail_painted_options
    # Quick-key '9' checks option 8 (supporting batched nav + Space), but Enter BEFORE option 8 paints is blocked!
    dm.write("9")
    assert wm._detail_option_idx == 8
    assert wm._detail_checked == {8}
    dm.press("enter")
    assert multi_submitted == []
    assert "Scroll to review" in wm._detail_feedback
    # Once rendered so option 8 is seen on screen, Enter submits cleanly!
    dm.render()
    assert 8 in wm._detail_seen_options
    dm.press("enter")
    assert len(multi_submitted) == 1 and multi_submitted[0].option_indices == (8,)


@pytest.mark.asyncio
async def test_round3_primary_permission_fallback_and_bg_driver_permission_order_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Primary session falls back to client.permission; bg worker updates permission before resolve and rolls back on False."""
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    wb = app._ensure_workbench()

    # 1. Primary local session with permission=None falls back to app.client.permission
    primary = wb.active_session()
    assert primary is not None and primary.is_primary_local
    primary.permission = None
    app.client.use_permission("safe", remember=False)
    primary.pending_approval = PendingApproval(
        session_key=primary.key, call_id="call-p", command="echo hi", kind="native"
    )
    primary.status = "waiting_approval"
    items_safe = app._needs_you_pending_items()
    assert len(items_safe) == 1
    assert items_safe[0].can_run_safe is False and items_safe[0].can_full_access is True
    app.client.use_permission("full", remember=False)
    items_full = app._needs_you_pending_items()
    assert items_full[0].can_run_safe is False and items_full[0].can_full_access is False
    primary.pending_approval = None
    primary.status = "idle"

    # 2. Background native worker applies permission BEFORE resolve_approval, and rolls back when resolve returns False
    bg = TuiSessionState("native:bg1", app.client.workspace, session_id="bg1", title="BG")
    bg.permission = "ask"
    events: list[str] = []

    class OrderDriver:
        async def resolve_approval(self, pending, *, approve, remember=False, decision=None):
            events.append(f"resolve:{bg.permission}")
            return False

    async def fake_patch(session, *, permission=None, **kwargs):
        events.append(f"patch:{permission}")
        if permission is not None:
            session.permission = permission
        return True

    bg.driver = OrderDriver()  # type: ignore[assignment]
    bg.pending_approval = PendingApproval(session_key=bg.key, call_id="call-bg", command="echo bg", kind="native")
    bg.status = "waiting_approval"
    wb.add_session(bg)
    app._background_started = True
    monkeypatch.setattr(app, "_workbench_patch_worker_settings", fake_patch)

    bg_item = app._needs_you_pending_items()[0]
    app._handle_inline_submission(InlineSubmission(item=bg_item, action="safe"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert events == ["patch:safe", "resolve:safe", "patch:ask"]
    assert bg.permission == "ask"
    assert app._reply_history == ()


@pytest.mark.asyncio
async def test_round3_exact_200_receipts_not_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Exactly 200 persisted approval receipts reports truncated=False; 201 reports truncated=True."""
    db_path = tmp_path / "inbox.sqlite3"
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(db_path))
    store = InboxStore(db_path)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    for i in range(200):
        store.record_approval(ApprovalReceipt("d1", f"c-{i}", now, allowed=True))
    assert store.has_more_receipts(200) is False

    app = build_app()
    await app._read_approval_history()
    recs, trunc = app._needs_you_history_and_truncated()
    assert len(recs) == 200 and trunc is False

    store.record_approval(ApprovalReceipt("d1", "c-200", now, allowed=True))
    assert store.has_more_receipts(200) is True
    await app._read_approval_history()
    recs2, trunc2 = app._needs_you_history_and_truncated()
    assert len(recs2) == 200 and trunc2 is True


@pytest.mark.asyncio
async def test_round4_driver_abort_keeps_pending_rollback_failure_surfaced_and_native_perm_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Driver perm failure keeps approval pending; rollback failure surfaces error; native perm failure preserves error banner."""
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    wb = app._ensure_workbench()
    app._background_started = True

    # 1. Background driver permission patch fails -> pending_approval MUST remain pending so user can retry/deny!
    bg = TuiSessionState("native:bg-abort", app.client.workspace, session_id="bg-abort", title="BG Abort")
    bg.permission = "ask"
    resolved_calls: list[bool] = []

    class RecordingDriver:
        async def resolve_approval(self, pending, *, approve, remember=False, decision=None):
            resolved_calls.append(approve)
            return False

    async def fail_patch(session, *, permission=None, **kwargs):
        return False

    bg.driver = RecordingDriver()  # type: ignore[assignment]
    pa = PendingApproval(session_key=bg.key, call_id="c-abort", command="echo abort", kind="native")
    bg.pending_approval = pa
    bg.status = "waiting_approval"
    wb.add_session(bg)
    monkeypatch.setattr(app, "_workbench_patch_worker_settings", fail_patch)

    item = app._needs_you_pending_items()[0]
    app._handle_inline_submission(InlineSubmission(item=item, action="safe"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert resolved_calls == []
    assert bg.pending_approval is pa
    assert bg.permission == "ask"
    assert app._choice_status_tone == "error"

    # 2. Driver patch succeeds on upgrade, resolve_approval returns False, rollback patch fails -> explicit rollback error!
    patch_results = iter([True, False])

    async def flaky_rollback_patch(session, *, permission=None, **kwargs):
        ok = next(patch_results)
        if ok and permission is not None:
            session.permission = permission
        return ok

    monkeypatch.setattr(app, "_workbench_patch_worker_settings", flaky_rollback_patch)
    app._handle_inline_submission(InlineSubmission(item=item, action="safe"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert app._choice_status_tone == "error"
    assert "rollback" in app._choice_status.lower()
    assert "safe" in app._choice_status

    # 3. Native event approval succeeds but change_permission fails -> error banner MUST NOT be overwritten with success!
    primary = wb.active_session()
    assert primary is not None and primary.is_primary_local
    approved_events: list[bool] = []

    class FakeEvent:
        def approve(self, *, remember: bool = False) -> None:
            approved_events.append(True)

        def deny(self) -> None:
            approved_events.append(False)

    primary.pending_approval = PendingApproval(
        session_key=primary.key,
        call_id="c-native-err",
        command="echo native",
        kind="native",
        native_event=FakeEvent(),  # type: ignore[arg-type]
    )
    primary.status = "waiting_approval"

    def boom_perm(_level: str) -> str:
        raise RuntimeError("disk full")

    monkeypatch.setattr(app, "change_permission", boom_perm)
    native_item = next(it for it in app._needs_you_pending_items() if it.session_key == primary.key)
    assert app._handle_inline_submission(InlineSubmission(item=native_item, action="safe")) is True
    assert approved_events == [True]
    assert app._choice_status_tone == "error"
    assert "disk full" in app._choice_status
    assert app._reply_history[0].answer == "Allowed once"
