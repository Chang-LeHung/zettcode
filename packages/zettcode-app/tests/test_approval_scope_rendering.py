"""Native daemon approval scopes remain literal in the inbox review widget."""

import json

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
