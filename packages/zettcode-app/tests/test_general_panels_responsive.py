"""Multi-width, CJK, and complete-detail regressions for shared app pages, overlays, and inbox."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from zettcode.app.ui.widgets.approval_page import ApprovalChoice, ApprovalPage
from zettcode.app.ui.widgets.ask_page import AskUserPage
from zettcode.app.ui.widgets.chrome import DetailPage
from zettcode.app.ui.widgets.document_page import DocumentPage
from zettcode.app.ui.widgets.form_page import Field, FormPage, LineArea, SecretLine
from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage
from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
from zettcode.app.ui.widgets.needs_you_panel import (
    HistoryRecord,
    NeedsYouItem,
    NeedsYouSnapshot,
    NeedsYouWidget,
)
from zettcode.app.ui.widgets.pet_page import PetPage
from zettcode.app.ui.widgets.search_field import draw_search
from zettcode.app.ui.widgets.side_answer import SideAnswer, SideAnswerPanel
from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.pets import PetCatalog, PetSource, bundled_pets
from zettcode.sdk.events import QuestionAsked
from zettcode.tui import DARK, Canvas, Rect
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness


def _assert_wide_cells_clean(canvas: Canvas) -> None:
    for y, row in enumerate(canvas.cells):
        x = 0
        while x < len(row):
            cell = row[x]
            assert not cell.continuation, f"orphan continuation cell at ({x}, {y})"
            span = 0
            while x + span + 1 < len(row) and row[x + span + 1].continuation:
                span += 1
            width = display_width(cell.character)
            assert span == (width - 1 if width > 1 else 0), f"broken wide glyph {cell.character!r} at ({x}, {y})"
            x += span + 1


@pytest.mark.parametrize("width", [200, 140, 80, 40])
def test_detail_page_uses_full_width_rules_and_word_wrapping(width: int):
    page = DetailPage(
        [
            (
                "Session",
                [
                    ("ID", "sess-0192837465"),
                    ("Workspace", "/Users/dev/projects/zettcode/packages/zettcode-tui/src/zettcode/tui/widgets"),
                    (
                        "Summary",
                        "This description should wrap cleanly between words across narrow and wide viewports.",
                    ),
                ],
            )
        ],
        title="Hub · Very Long Session Details Title For Narrow Truncation Verification",
    )
    harness = Harness(page, width=width, height=16)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)
    lines = harness.render().text.splitlines()

    # Section rule spans the full inner content width (width - 4), never a stubby 24-cell line.
    rule_line = next(line.strip() for line in lines[3:] if line.strip() and set(line.strip()) == {"─"})
    assert display_width(rule_line) == width - 4

    # Word wrapping keeps whole words intact at >= 40 columns (no mid-word splits).
    joined = "\n".join(lines)
    assert "viewports." in joined or "viewports" in joined
    if width <= 60:
        assert "…" in lines[1]


def test_document_page_shows_scroll_position_badge_and_truncates_long_title():
    body = "\n\n".join(f"Paragraph {i}: details about section {i}" for i in range(30))
    page = DocumentPage(body, title="A Very Long Document Page Title That Exceeds Narrow Terminals")
    harness = Harness(page, width=44, height=12)
    lines = harness.render().text.splitlines()

    assert "1–" in lines[1] and "/" in lines[1]
    assert "…" in lines[1]
    assert set(lines[2].strip()) == {"─"}
    assert set(lines[-2].strip()) == {"─"}


def test_search_field_keeps_tail_of_long_query_next_to_caret():
    canvas = Canvas(30, 3)
    draw_search(
        canvas,
        DARK,
        0,
        0,
        30,
        "packages/zettcode-tui/src/zettcode/tui/widgets/table.py",
        hint="search",
        active=True,
    )
    _assert_wide_cells_clean(canvas)
    middle = "".join(cell.character for cell in canvas.cells[1] if not cell.continuation)
    assert "table.py█" in middle
    assert "…" in middle


def test_form_page_bare_mode_preserves_editor_values_at_narrow_widths():
    fields = [
        Field(
            "model",
            "Model identifier",
            initial="claude-opus-4-6",
            required=True,
            hint="Exact model ID expected by the remote API endpoint, including version suffix.",
        ),
        Field(
            "url",
            "API Base Endpoint URL",
            initial="https://api.example.com/v1/chat/completions",
            hint="Must start with http:// or https://",
        ),
        Field("token", "Access Token Secret", initial="sk-secret-value-12345", secret=True),
    ]
    form = FormPage("Add a custom provider model", fields, on_submit=lambda _: None, on_cancel=lambda: None)
    harness = Harness(form, width=40, height=10)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)
    text = harness.render().text

    assert form.boxed is False
    assert form.column <= 20
    # Value must remain visible instead of scrolling onto a hidden wrap row.
    assert "claude-opus-4-6" in text
    assert "completions" in text
    assert "sk-secret-value-12345" not in text
    # Hint wraps at word boundaries without splitting "including" mid-word.
    assert "includin\n" not in text


@pytest.mark.parametrize("width", [140, 80, 40])
def test_approval_page_scrolls_long_commands_and_preserves_work_dir_leaf(width: int):
    long_cmd = "\n".join(f"echo step_{i:02d} --arg=/long/path/segment/{i}" for i in range(16))
    chosen: list[ApprovalChoice] = []
    page = ApprovalPage(
        long_cmd,
        on_choice=chosen.append,
        work_dir="/Users/dev/projects/zettcode/packages/zettcode-tui/src/zettcode/tui/widgets",
    )
    harness = Harness(page, width=width, height=20)
    first = harness.render().text
    _assert_wide_cells_clean(harness.app.render())

    assert "step_00" in first
    assert "PgUp/PgDn" in first
    # Leaf directory name is never lost even at 40 columns.
    assert "widgets" in first
    if width == 40:
        assert "Run this command?" in first

    # Paging reveals the tail of the command so nothing is hidden before approving.
    for _ in range(10):
        harness.press("page_down")
    tail = harness.render().text
    assert "step_15" in tail


def test_harness_approval_page_remains_reviewable_at_narrow_34_columns():
    answers: list[ApprovalDecision] = []
    page = HarnessApprovalPage(
        "Antigravity CLI",
        ApprovalRequest("s1", "r1", "Run shell command", "cmd " * 20),
        ApprovalCapability.FULL,
        on_answer=answers.append,
        deny_on_unmount=False,
    )
    page.confirming = True
    harness = Harness(page, width=34, height=14)
    text = harness.render().text
    assert page._visible > 0
    assert "Resize to review" not in text
    assert "Shift-F" in page.footer


@pytest.mark.parametrize("width", [120, 80, 60, 40])
def test_ask_user_page_wraps_long_options_completely_with_full_width_selection_band(width: int):
    question = QuestionAsked(
        session_id="s1",
        call_id="c1",
        question="Which migration strategy should we apply to production?",
        options=(
            "Blue-green deployment with zero-downtime schema compatibility checks and automated rollback",
            "Rolling restart across canary nodes first while validating p99 latency",
        ),
        allow_multiple=False,
    )
    page = AskUserPage(question, on_answer=lambda _: None, on_cancel=lambda: None)
    harness = Harness(page, width=width, height=18)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)
    text = harness.render().text

    # Full text of both options is visible (never cut off with ellipsis).
    assert "automated" in text and "rollback" in text
    assert "validating" in text and "latency" in text
    # Highlighted option's band spans the full widget width.
    first_choice_y = page._choices.rect.y
    assert {cell.style.background for cell in canvas.cells[first_choice_y]} == {DARK.selection}


def test_ask_user_page_clicking_option_syncs_state_and_submits_or_toggles():
    answers: list[str] = []
    single = AskUserPage(
        QuestionAsked(
            session_id="s1",
            call_id="c1",
            question="Pick one?",
            options=("Alpha", "Beta"),
            allow_multiple=False,
        ),
        on_answer=answers.append,
        on_cancel=lambda: None,
    )
    drive = Harness(single, width=60, height=12)
    drive.render()
    # Even if user was typing, clicking option 2 clears typing, syncs input, and submits "Beta".
    single._set_typing(True)
    drive.click(4, single._choices.rect.y + 1)
    assert single._typing is False
    assert answers == ["Beta"]

    multi_answers: list[str] = []
    multi = AskUserPage(
        QuestionAsked(
            session_id="s1",
            call_id="c2",
            question="Pick many?",
            options=("One", "Two"),
            allow_multiple=True,
        ),
        on_answer=multi_answers.append,
        on_cancel=lambda: None,
    )
    drive2 = Harness(multi, width=60, height=14)
    drive2.render()
    multi._set_typing(True)
    drive2.click(4, multi._choices.rect.y + 1)
    assert multi._typing is False
    assert multi.chosen == ["Two"]
    assert multi_answers == []


def test_live_question_page_scales_up_on_tall_terminals_and_shows_scroll_badge():
    long_prompt = "\n".join(f"Prompt line {i:02d}: context details for review" for i in range(16))
    options = tuple(f"Option {i:02d} description" for i in range(10))

    tall = LiveQuestionPage(
        long_prompt,
        options,
        on_option=lambda _: None,
        on_answer=lambda _: None,
        on_cancel=lambda: None,
    )
    Harness(tall.panel(), width=140, height=50).render()
    assert tall.prompt.rect.height == 16
    assert tall.options.rect.height == 10
    assert tall.rect.y > 0  # Parent view remains visible above the panel.

    compact = LiveQuestionPage(
        long_prompt,
        options,
        on_option=lambda _: None,
        on_answer=lambda _: None,
        on_cancel=lambda: None,
    )
    text = Harness(compact.panel(), width=80, height=20).render().text
    assert "1–8/16" in text


def test_side_answer_panel_shows_resolved_scroll_badge_and_narrow_close_hint():
    panel = SideAnswerPanel()
    panel.set_answer(
        SideAnswer(
            question="How does the differential renderer handle wide CJK characters?",
            body="\n".join(f"Line {i:02d}: explanation" for i in range(20)),
            state="answered",
            started=0.0,
            ended=1.5,
        )
    )
    wide = Harness(panel, width=80, height=panel.preferred_height(80)).render().text
    assert "13–20/20 · scroll" in wide
    assert "Esc to close" in wide

    narrow = Harness(panel, width=24, height=panel.preferred_height(24)).render().text
    assert "Esc" in narrow.splitlines()[1]
    assert "How does" in narrow.splitlines()[1]


@pytest.mark.parametrize("width", [120, 80, 40])
def test_pet_page_shows_long_plugin_pet_name_without_dot_collision(width: int):
    base = PetCatalog(bundled_pets())
    catalog = PetCatalog(
        [
            *bundled_pets(),
            PetSource("super-long-dragon", lambda: base.load("tiger"), "guards the terminal session"),
        ]
    )
    page = PetPage(
        catalog, "super-long-dragon", on_move=lambda _: None, on_select=lambda _: None, on_cancel=lambda: None
    )
    harness = Harness(page, width=width, height=20)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)
    text = harness.render().text
    row = next(line for line in text.splitlines() if "super-long" in line and "◈" not in line)

    assert "●  " in row  # Current dot never collides with note text.
    if width >= 80:
        assert "super-long-dragon" in row


@pytest.mark.parametrize("width", [64, 48, 34, 24])
def test_needs_you_panel_renders_balanced_cards_warnings_and_history_across_widths(width: int):
    pending_items = (
        NeedsYouItem(
            id="choice:daemon-01:req-1",
            kind="approval",
            source_kind="broker",
            title="Run pytest packages/zettcode-tui/tests/test_widgets.py -k responsive",
            body="body",
            source_label="daemon-01",
            harness_id="claude-code",
            waiting_since=100.0,
            urgency=0,
            badge="full",
        ),
        *(
            NeedsYouItem(
                id=f"note:{i}",
                kind="choice",
                source_kind="local",
                title=f"中文审批事项 {i}：确认部署" if i % 2 else f"Pending note {i}",
                body="details",
                source_label="Local note",
                urgency=2,
                badge="2 opts",
            )
            for i in range(6)
        ),
    )
    history_items = tuple(
        HistoryRecord(
            id=f"receipt:session-{i:03d}:req-id-{i:04d}",
            kind="approval",
            title="Tool approval",
            prompt="pytest -q",
            answer="Full access" if i == 0 else "Allowed once",
            outcome="full_access" if i == 0 else "allowed",
            decided_at=datetime(2026, 12, 26, 1, 30, i % 60, tzinfo=timezone.utc),
            session_id=f"session-{i:03d}",
            session_title=f"session-{i:03d}",
            harness_id="claude-code" if i == 0 else "",
            request_id=f"req-id-{i:04d}",
        )
        for i in range(12)
    )
    snapshot = NeedsYouSnapshot(
        pending=pending_items,
        history=history_items,
        history_loaded=True,
        warning_message="An approval receipt could not be saved due to a database lock timeout.",
    )
    panel = NeedsYouWidget(
        snapshot_provider=lambda: snapshot,
        on_submit_inline=lambda _: True,
        initial_tab="pending",
        clock=lambda: 160.0,
    )

    harness = Harness(panel, width=width, height=20)
    canvas = harness.app.render()
    _assert_wide_cells_clean(canvas)
    pending_text = harness.render().text
    assert "Run pytest" in pending_text
    assert "Approval" in pending_text

    panel.set_tab("history")
    history_canvas = harness.app.render()
    _assert_wide_cells_clean(history_canvas)
    history_text = harness.render().text
    assert "Full access" in history_text
    assert "session-000" in history_text


def test_form_page_windows_many_fields_so_focused_field_and_keys_stay_visible():
    fields = [Field(f"f{i}", f"Field {i} Label", initial=f"value-{i}", hint=f"Hint {i}") for i in range(8)]
    form = FormPage("Configure provider", fields, on_submit=lambda _: None, on_cancel=lambda: None)
    harness = Harness(form, width=40, height=10)
    harness.render()
    for _ in range(7):
        harness.press("tab")
    text = harness.render().text
    _assert_wide_cells_clean(harness.app.render())

    assert form.focus_key() == "f7"
    assert "value-7" in text
    assert "8/8" in text
    assert "esc back" in text


def test_ask_user_page_preserves_wrapped_question_and_compact_keys_on_short_narrow_screens():
    question = QuestionAsked(
        session_id="s1",
        call_id="c1",
        question="Which component should we optimize first?",
        options=tuple(f"Option {i:02d}: Detailed explanation of trade-offs for item {i:02d}" for i in range(12)),
        allow_multiple=True,
    )
    page = AskUserPage(question, on_answer=lambda _: None, on_cancel=lambda: None)
    harness = Harness(page, width=40, height=12)
    text = harness.render().text
    _assert_wide_cells_clean(harness.app.render())

    assert "optimize" in text and "first?" in text
    assert "esc" in text.splitlines()[-1]


def test_live_question_page_previews_full_highlighted_option_when_truncated():
    long_opt = "Blue-green deployment with full schema validation and automated rollback on latency regression"
    page = LiveQuestionPage(
        "Choose a deployment strategy",
        (long_opt, "Canary rollout"),
        on_option=lambda _: None,
        on_answer=lambda _: None,
        on_cancel=lambda: None,
    )
    for width in (80, 60, 40):
        harness = Harness(page.panel(), width=width, height=16)
        text = harness.render().text
        _assert_wide_cells_clean(harness.app.render())
        assert "rollback" in text and "regression" in text


def test_short_approval_document_and_inbox_empty_loading_states():
    # Very short ApprovalPage still shows the command and options.
    ap = ApprovalPage("rm -rf build && make dist", on_choice=lambda _: None, work_dir="/Users/dev/project")
    ap_text = Harness(ap, width=60, height=11).render().text
    assert "rm -rf build" in ap_text and "Yes, proceed (y)" in ap_text

    # Very short DocumentPage keeps body lines visible with word wrapping.
    doc = DocumentPage("Line one with words that wrap cleanly.\nLine two.\nLine three.", title="Notes", plain=True)
    doc_text = Harness(doc, width=40, height=5).render().text
    assert "Line one with words" in doc_text and "1–3/" in doc_text

    # Empty NeedsYou drops Enter open from footer; loading History suppresses contradictory empty message.
    snap_state = [NeedsYouSnapshot(pending=(), history=(), history_loaded=True, history_loading=False)]
    panel = NeedsYouWidget(
        snapshot_provider=lambda: snap_state[0],
        on_submit_inline=lambda _: True,
        initial_tab="pending",
    )
    empty_text = Harness(panel, width=60, height=10).render().text
    assert "All caught up" in empty_text
    assert "Enter open" not in empty_text

    snap_state[0] = NeedsYouSnapshot(pending=(), history=(), history_loaded=False, history_loading=True)
    panel.set_tab("history")
    loading_text = Harness(panel, width=60, height=10).render().text
    assert "Loading reply history…" in loading_text
    assert "No reply history yet" not in loading_text


@pytest.mark.parametrize("height", [8, 9])
def test_approval_page_keeps_command_visible_and_scrollable_on_tight_heights(height: int):
    command = "\n".join(f"echo step_{i:02d} --arg=/long/path/segment/{i}" for i in range(16))
    page = ApprovalPage(
        command,
        on_choice=lambda _: None,
        work_dir="/Users/dev/projects/zettcode/packages/zettcode-tui/src/zettcode/tui/widgets",
    )
    harness = Harness(page, width=60, height=height)
    first = harness.render().text
    assert "step_00" in first, "the command itself is shown, never replaced by a broken line-range row"
    assert "1–0" not in first
    assert "No, and say what to do differently" in first, "every numbered option still owns a row"
    assert ("Would you like to run the following command?" in first) == (height >= 9)

    harness.press("page_down")
    assert page._command_offset == 1
    assert "step_01" in harness.render().text
    _assert_wide_cells_clean(harness.app.render())


def test_form_page_windowed_layout_keeps_refusal_and_counter_clear_of_the_title():
    fields = [
        Field(
            f"f{i}",
            f"Field {i} Label",
            initial="" if i == 0 else f"value-{i}",
            required=i == 0,
            hint=f"Hint {i}",
        )
        for i in range(8)
    ]
    form = FormPage(
        "A very long form title that wraps across a narrow forty column terminal width",
        fields,
        on_submit=lambda _: None,
        on_cancel=lambda: None,
        note="Fill in every required field before saving this form.",
    )
    harness = Harness(form, width=40, height=10)
    harness.render()
    first = harness.render().text.splitlines()
    assert "… 1/8" in first[0], "the counter never overwrites the wrapped title"
    assert "value-1" in "\n".join(first)

    harness.press("enter")
    text = harness.render().text
    assert form.refusal == "field 0 label is required"
    assert form.refusal in text, "the refusal stays visible on a short terminal"
    assert "esc back" in text
    _assert_wide_cells_clean(harness.app.render())


def test_line_area_scrolls_horizontally_keeping_midline_cursor_and_masked_wide_text_aligned():
    secret = SecretLine(prompt="", max_height=1)
    secret.set_text("秘密令牌一二三四五六七八九十")
    secret.layout(Rect(0, 0, 10, 1))
    secret.focused = True
    canvas = Canvas(10, 1)
    secret.render(canvas)
    row = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation)
    assert row == "••••••••• ", "wide secret characters each paint one bullet with the cursor cell reserved"
    assert secret.cursor() is not None and secret.cursor().x == 9

    line = LineArea(prompt="", max_height=1)
    line.set_text("abcdefghijklmno")
    line.position = 12
    line.layout(Rect(0, 0, 10, 1))
    line.focused = True
    canvas = Canvas(10, 1)
    line.render(canvas)
    row = "".join(cell.character for cell in canvas.cells[0] if not cell.continuation)
    assert row == "defghijklm"
    assert line.cursor() is not None and line.cursor().x == 9, "the cursor sits on the character it precedes"


def test_ask_user_page_wrapped_options_fill_the_allocated_choices_rows():
    question = QuestionAsked(
        session_id="s1",
        call_id="c1",
        question="Which components should we optimize first?",
        options=tuple(f"Option {i:02d}: Detailed explanation of trade-offs for item {i:02d}" for i in range(12)),
        allow_multiple=True,
    )
    page = AskUserPage(question, on_answer=lambda _: None, on_cancel=lambda _: None)
    harness = Harness(page, width=40, height=24)
    lines = harness.render().text.splitlines()
    choices = page._choices.rect
    block = lines[choices.y : choices.y + choices.height]
    assert block and all(line.strip() for line in block), "wrapping never leaves a blank allocatable row in the choices"
