"""Pin the Claude adapter's resume negotiation without starting the vendor process."""

from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    CLIConnectionError,
    CLINotFoundError,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from zettcode import harness_claude
from zettcode.harness import AssistantText, HarnessUnavailable, OpenOptions, Prompt, ToolCall, ToolOutcome, TurnEnd

HOST_ID = "f10fbf61-3895-480d-90ad-663a0bedaa30"
VENDOR_ID = "1df081fc-c334-420e-ada9-98ad844ce553"


@pytest.mark.parametrize("resuming,exists", [(False, False), (True, False), (True, True)])
async def test_open_keeps_the_vendor_handle_separate(tmp_path, monkeypatch, resuming, exists):
    client = AsyncMock()
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_a, **_kw: object() if exists else None)

    def make_client(*, options):
        assert (options.session_id, options.resume) == ((None, VENDOR_ID) if exists else (VENDOR_ID, None))
        return client

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", make_client)
    opening = OpenOptions(HOST_ID, tmp_path, resuming=resuming, resume_handle=VENDOR_ID)
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        assert conversation.resume_handle == VENDOR_ID
        client.connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (CLINotFoundError(), "unavailable"),
        (FileNotFoundError(), "unavailable"),
        (PermissionError(), "permission"),
        (CLIConnectionError(), "connection"),
        (harness_claude.ResultError("quota exhausted", {"api_error_status": 402}), "quota"),
    ],
)
async def test_open_maps_start_failures_and_disconnects(tmp_path, monkeypatch, reason, kind):
    client = AsyncMock()
    client.connect.side_effect = reason
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    with pytest.raises(HarnessUnavailable) as failure:
        async with harness_claude.ClaudeHarness().open(OpenOptions(HOST_ID, tmp_path)):
            pytest.fail("a broken startup opened a conversation")
    assert failure.value.kind == kind
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("code", "status", "kind"),
    [
        ("authentication_failed", None, "authentication"),
        (None, 403, "permission"),
        ("billing_error", None, "quota"),
        (None, 429, "rate_limit"),
        ("invalid_request", None, "configuration"),
        (None, 503, "connection"),
    ],
)
async def test_terminal_model_failure_keeps_its_category_and_details(code, status, kind):
    client = AsyncMock()

    async def events():
        yield AssistantMessage([], "fake-model", error=code)
        yield ResultMessage(
            "success", 1, 1, True, 1, VENDOR_ID, errors=["provider explanation"], api_error_status=status
        )

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        TurnEnd(error="provider explanation", error_kind=kind, conversation_closed=True)
    ]


async def test_tool_events_pair_by_id_and_keep_only_visible_results():
    client = AsyncMock()
    first = ToolUseBlock("1", "mcp__zettcode__list_sessions", {"filter": ["quiet", None]})
    second = ToolUseBlock("2", "mcp__zettcode__send_message", {"text": "hi"})

    async def events():
        yield UserMessage([TextBlock("echoed prompt"), ToolResultBlock("old", "stale result")])
        yield AssistantMessage([first, second], "fake-model")
        yield UserMessage([ToolResultBlock("2", "not delivered", True)])
        yield AssistantMessage([first, ToolResultBlock("2", "duplicate")], "fake-model")
        yield UserMessage(
            [
                ToolResultBlock(
                    "1",
                    [
                        {"type": "text", "text": "one"},
                        {"type": "image", "source": "private"},
                        {"type": "text", "text": "two"},
                    ],
                )
            ],
            tool_use_result={"private": "metadata"},
        )
        yield AssistantMessage([TextBlock("done")], "fake-model")
        yield ResultMessage("success", 1, 1, False, 1, VENDOR_ID, result="done")

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        ToolCall("1", "list_sessions", {"filter": ["quiet", None]}),
        ToolCall("2", "send_message", {"text": "hi"}),
        ToolOutcome("2", "not delivered", error=True),
        ToolOutcome("1", "one\ntwo"),
        AssistantText("done"),
        TurnEnd("done"),
    ]
