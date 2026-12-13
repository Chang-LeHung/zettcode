"""Native daemon approval scopes remain literal in the inbox review widget."""

import json

import pytest

from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage
from zettcode.harness import ApprovalCapability, ApprovalRequest
from zettcode.tui.testing import Harness


def test_approval_scope_keeps_quoted_directory_and_distinguishes_newline_from_backslash_n():
    directory = json.dumps('  dir "with quotes"  ')
    command = json.dumps(' echo "literal\\n"\necho second line ')
    body = f"Working directory argument: {directory}\nCommand (JSON string): {command}"
    page = HarnessApprovalPage(
        "Tool approval",
        ApprovalRequest("daemon", "request", "ZettCode: shell command", body),
        ApprovalCapability.ONCE,
        on_answer=lambda _: None,
        formatted_details=True,
    )
    rendered = Harness(page, width=100, height=20).text()
    assert f"Working directory argument: {directory}" in rendered
    assert f"Command (JSON string): {command}" in rendered
    assert "Deny" in rendered and "Allow once" in rendered and "Full access" not in rendered


@pytest.mark.parametrize("prefix", ["", "AGY: ", "Antigravity CLI (Auto): "])
def test_agy_group_approval_leads_with_destination_and_exact_message(prefix):
    args = {"group": "qa-three", "message": "line one\nline two", "mode": "followup", "toolSummary": "Report"}
    call = {"name": "mcp_zettcode-4a9956b4901b685f_send_message", "args": args, "rawInput": args}
    details = (
        "Effective cwd: not provided by AGY\nEffective sandbox disposition: not provided by AGY\n"
        f"AGY permission request: {json.dumps({'toolCall': call})}"
    )
    page = HarnessApprovalPage(
        "Tool approval",
        ApprovalRequest("daemon", "request", prefix + call["name"], details),
        ApprovalCapability.ONCE,
        on_answer=lambda _: None,
        source_fields=("Session: matrix-agy",),
        formatted_details=True,
    )
    rendered = Harness(page, width=100, height=20).text()
    assert page.fields[:4] == [
        "Action: Send a ZettCode message",
        'Group: "qa-three"',
        r'Message: "line one\nline two"',
        "Session: matrix-agy",
    ]
    assert rendered.count(r"line one\nline two") == 1
    assert 'Mode: "followup"' in rendered
    assert "Allow once" in rendered and "Full access" not in rendered


@pytest.mark.parametrize("mismatch", ["action", "preamble", "name", "duplicate", "raw scope"])
def test_unrecognized_agy_scope_keeps_literal_review(mismatch):
    name = "mcp_zettcode-4a9956b4901b685f_send_message"
    if mismatch == "name":
        name = "mcp_zettcode-a_send_message"
    args = {"group": "one", "message": "hello"}
    raw = {**args, "group": "two"} if mismatch == "raw scope" else args
    payload = json.dumps({"toolCall": {"name": name, "args": args, "rawInput": raw}})
    if mismatch == "duplicate":
        payload = payload.replace('"group": "one"', '"group": "hidden", "group": "one"', 1)
    cwd = "\x1b[2Jfake" if mismatch == "preamble" else "Effective cwd: not provided by AGY"
    details = f"{cwd}\nEffective sandbox disposition: not provided by AGY\nAGY permission request: {payload}"
    action = "different_tool" if mismatch == "action" else name
    page = HarnessApprovalPage(
        "Tool approval",
        ApprovalRequest("daemon", "request", action, details),
        ApprovalCapability.ONCE,
        on_answer=lambda _: None,
        formatted_details=True,
    )
    assert page.fields[0] == f"Action: {action}"
    assert all("\x1b" not in field for field in page.fields)


def test_harness_approval_wrapped_styling_and_mouse_scroll_respects_review_gate():
    from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage
    from zettcode.harness import ApprovalCapability, ApprovalRequest
    from zettcode.tui.testing import Harness as Drive

    # Force a wrapped continuation line that begins with a known field prefix ("Directory: ").
    padded = "x" * 27 + "Directory: fake"
    request = ApprovalRequest("s1", "r1", "run", padded + " " + " ".join(f"line{i}" for i in range(40)))
    page = HarnessApprovalPage("codex", request, ApprovalCapability.FULL, on_answer=lambda _d: None)
    drive = Drive(page.panel(), width=40, height=12)
    drive.render()
    # First row of Details field has prefix_len == len("Details: "), continuation lines have 0.
    details_indices = [i for i, row in enumerate(page.rows) if row.startswith("Directory: fake")]
    assert details_indices and all(page._row_meta[i] == (False, 0) for i in details_indices)
    # Burst mouse scroll down cannot jump past _reviewed.
    before_reviewed = page._reviewed
    assert before_reviewed < len(page.rows)
    for _ in range(20):
        drive.scroll(page.rect.x + 2, page.rect.y + 2, up=False)
    assert page._offset <= before_reviewed and not page.ready

    # Confirming Full access wraps warning lines; every wrapped warning row keeps warning metadata.
    page.confirming = True
    rows, meta = page._scope_rows_with_meta(32)
    warning_rows = [row for row, (is_warn, _) in zip(rows, meta, strict=True) if is_warn]
    assert len(warning_rows) > 2 and all(m[0] for m in meta[: len(warning_rows)])
