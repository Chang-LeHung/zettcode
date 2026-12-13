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
