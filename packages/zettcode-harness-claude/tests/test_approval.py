"""Exercise permission callbacks without invoking any Claude subprocess or file tool."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ResultMessage
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny, PermissionUpdate, ToolPermissionContext

from zettcode import harness_claude
from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    Tool,
)
from zettcode.harness_claude import _approval

HOST_ID = "f10fbf61-3895-480d-90ad-663a0bedaa30"
VENDOR_ID = "1df081fc-c334-420e-ada9-98ad844ce553"


@pytest.fixture
def capture_client(monkeypatch):
    client = AsyncMock()
    configs = []

    def make_client(*, options):
        configs.append(options)
        return client

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", make_client)
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_a, **_kw: object())
    return client, configs


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("broker", [False, True])
async def test_foreground_preserves_vendor_tools_and_reviews_only_supported_escalations(
    tmp_path, capture_client, resume, broker
):
    client, configs = capture_client
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    ask = AsyncMock(return_value=((0,),))
    opening = OpenOptions(
        HOST_ID,
        tmp_path,
        resuming=resume,
        resume_handle=VENDOR_ID,
        tools=(Tool("send_message", "Host broker tool", {}, AsyncMock()),) if broker else (),
        request_approval=present,
        request_question=ask if broker else None,
        vendor_managed_tools=True,
    )
    candidate = {"file_path": str(tmp_path / "notes.txt"), "old_string": "before", "new_string": "after"}
    context = ToolPermissionContext(
        tool_use_id="toolu_1",
        decision_reason="Claude requires permission to edit this file",
        suggestions=[PermissionUpdate(type="setMode", mode="acceptEdits", destination="projectSettings")],
    )

    assert harness_claude.ClaudeHarness.capabilities.foreground_approval is ApprovalCapability.ONCE
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        assert conversation.resume_handle == VENDOR_ID
        (config,) = configs
        assert config.permission_mode == "default"
        assert config.tools is config.setting_sources is config.skills is config.hooks is None
        assert config.allowed_tools == (["mcp__zettcode__send_message"] if broker else [])
        assert list(config.mcp_servers) == (["zettcode"] if broker else [])
        assert config.plugins == [] and not config.strict_mcp_config
        # Use the vendor SDK's actual flag builder, without starting Claude or sending a turn.
        config.cli_path = "unused-claude"
        flags = SubprocessCLITransport("", config)._build_command()[1:]
        assert "--permission-mode=default" in flags
        assert ("--allowedTools=mcp__zettcode__send_message" in flags) is broker
        assert {arg.split("=")[0] for arg in flags}.isdisjoint(
            {
                "--tools",
                "--setting-sources",
                "--strict-mcp-config",
                "--system-prompt",
                "--append-system-prompt",
                "--dangerously-skip-permissions",
                "--allow-dangerously-skip-permissions",
            }
        )
        assert config.extra_args == {"replay-user-messages": None}
        assert (config.session_id, config.resume) == ((None, VENDOR_ID) if resume else (VENDOR_ID, None))
        callback = config.can_use_tool
        assert isinstance(await callback("Edit", candidate, context), PermissionResultDeny)
        present.assert_not_awaited()

        async def messages():
            result = await callback("Edit", candidate, context)
            assert isinstance(result, PermissionResultAllow)
            assert result.updated_input == candidate and result.updated_input is not candidate
            assert result.updated_permissions is None
            assert isinstance(await callback("Edit", candidate, context), PermissionResultDeny)
            if broker:
                questions = {
                    "questions": [
                        {"header": "Pick", "question": "Which?", "options": [{"label": "One"}, {"label": "Two"}]}
                    ]
                }
                result = await callback("AskUserQuestion", questions, ToolPermissionContext(tool_use_id="toolu_ask"))
                assert result == PermissionResultAllow(updated_input={**questions, "answers": {"Which?": "One"}})
                ask.assert_awaited_once()
            yield ResultMessage("success", 1, 1, False, 1, VENDOR_ID)

        client.receive_messages = messages
        stream = conversation.turn(Prompt("hello"))
        await anext(stream)
        assert isinstance(
            await callback("Edit", candidate, ToolPermissionContext(tool_use_id="late")), PermissionResultDeny
        )
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    present.assert_awaited_once_with(
        ApprovalRequest(
            HOST_ID,
            "toolu_1",
            "Edit",
            json.dumps(candidate, sort_keys=True),
            str(tmp_path.resolve()),
            context.decision_reason,
        )
    )
    client.set_permission_mode.assert_not_called()


async def test_vendor_managed_without_presenter_denies_unresolved_requests_and_appends_instructions(
    tmp_path, capture_client
):
    _client, configs = capture_client
    opening = OpenOptions(HOST_ID, tmp_path, instructions="Host instructions.", vendor_managed_tools=True)
    async with harness_claude.ClaudeHarness().open(opening):
        (config,) = configs
        assert config.permission_mode == "default"
        assert config.tools is config.setting_sources is config.skills is None
        for name in ("Read", "Bash"):
            assert isinstance(await config.can_use_tool(name, {}, ToolPermissionContext()), PermissionResultDeny)
        question = await config.can_use_tool("AskUserQuestion", {}, ToolPermissionContext())
        assert isinstance(question, PermissionResultDeny)
        assert question.message == "AskUserQuestion is not supported in this ZettCode session."
        config.cli_path = "unused-claude"
        flags = SubprocessCLITransport("", config)._build_command()[1:]
        assert "--append-system-prompt=Host instructions." in flags
        assert not any(flag.startswith("--system-prompt") for flag in flags)


@pytest.mark.parametrize("mode", ["auto", "default", None])
async def test_daemon_auto_uses_vendor_defaults_and_requires_vendor_confirmation(tmp_path, capture_client, mode):
    client, configs = capture_client
    client.get_server_info.return_value = {"current_permission_mode": mode}
    opening = OpenOptions(
        HOST_ID,
        tmp_path,
        instructions="Additive instructions.",
        tools=(Tool("send", "One broker tool", {}, AsyncMock()),),
        request_approval=AsyncMock(),
        request_question=AsyncMock(),
        operator_approval=True,
        vendor_managed_tools=True,
    )
    if mode == "auto":
        async with harness_claude.ClaudeHarness().open(opening):
            pass
    else:
        with pytest.raises(HarnessUnavailable, match="did not confirm Auto mode"):
            async with harness_claude.ClaudeHarness().open(opening):
                pytest.fail("Auto silently fell back to another mode")
    (config,) = configs
    assert config.permission_mode == "auto" and config.can_use_tool is not None
    assert config.tools is config.setting_sources is config.skills is config.hooks is None
    assert not config.strict_mcp_config and config.allowed_tools == config.plugins == []
    assert list(config.mcp_servers) == ["zettcode"]
    config.cli_path = "unused-claude"
    flags = SubprocessCLITransport("", config)._build_command()[1:]
    assert "--permission-mode=auto" in flags
    assert "--append-system-prompt=Additive instructions." in flags
    assert {flag.split("=")[0] for flag in flags}.isdisjoint(
        {"--tools", "--allowedTools", "--setting-sources", "--strict-mcp-config", "--system-prompt"}
    )
    client.set_permission_mode.assert_not_called()
    client.disconnect.assert_awaited_once()


async def test_auto_denies_internal_confirmations_and_unrenderable_inputs(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    gate = _approval.ClaudeApprovals(HOST_ID, tmp_path, present, operator=True)
    gate.turn = object()
    for n, input_ in enumerate(({"long": "x" * 4096}, {"bad": float("nan")}, {"bad": (1,)}, {"bad": {0: 1}})):
        assert isinstance(
            await gate.can_use_tool("McpTool", input_, ToolPermissionContext(tool_use_id=f"toolu_{n}")),
            PermissionResultDeny,
        )
    assert isinstance(
        await gate.can_use_tool("McpTool", {}, ToolPermissionContext(tool_use_id="confirm_internal")),
        PermissionResultDeny,
    )
    assert isinstance(
        await gate.can_use_tool("ExitPlanMode", {}, ToolPermissionContext(tool_use_id="toolu_plan")),
        PermissionResultDeny,
    )
    present.assert_not_awaited()


async def test_restricted_default_keeps_sdk_tool_free(tmp_path, capture_client):
    _client, configs = capture_client
    async with harness_claude.ClaudeHarness().open(OpenOptions(HOST_ID, tmp_path)):
        (config,) = configs
        assert config.permission_mode == "dontAsk"
        assert config.can_use_tool is None
        assert config.tools == config.allowed_tools == config.setting_sources == []
        assert config.strict_mcp_config and config.mcp_servers == {}
        assert config.extra_args == {"replay-user-messages": None}


@pytest.mark.parametrize(
    "mode, message",
    [
        ({}, "Restricted Claude sessions do not support tool approvals"),
        ({"operator_approval": True}, "Claude Auto requires vendor-managed tools and an approval handler"),
    ],
)
async def test_unsupported_permission_combinations_do_not_open(tmp_path, capture_client, mode, message):
    _client, configs = capture_client
    opening = OpenOptions(
        HOST_ID, tmp_path, tools=(Tool("send", "send", {}, AsyncMock()),), request_approval=AsyncMock(), **mode
    )
    with pytest.raises(HarnessUnavailable, match=message):
        async with harness_claude.ClaudeHarness().open(opening):
            pytest.fail("unsupported tool setup opened a conversation")
    assert configs == []


async def test_unknown_and_malformed_vendor_requests_do_not_reach_the_presenter(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    args = {"file_path": str(tmp_path / "notes.txt")}
    for index, (name, arguments) in enumerate(
        [
            ("Bash", {"command": "fixture only"}),
            ("Agent", args),
            ("mcp__server__read", args),
            ("Write", args),
            ("Read", {"file_path": "relative.txt"}),
            ("Read", {"file_path": str(tmp_path.parent / "outside.txt")}),
            ("Read", {**args, "offset": True}),
            ("Read", {**args, "unexpected": "field"}),
            ("Edit", {**args, "new_string": "not shown as a complete edit"}),
            ("Edit", {**args, "old_string": "a", "new_string": "x" * 4096}),
        ]
    ):
        assert isinstance(
            await approvals.can_use_tool(name, arguments, ToolPermissionContext(tool_use_id=str(index))),
            PermissionResultDeny,
        )
    for context in (
        None,
        ToolPermissionContext(),
        ToolPermissionContext(tool_use_id="\x00"),
        ToolPermissionContext(tool_use_id="subagent", agent_id="child"),
        ToolPermissionContext(tool_use_id="bad-reason", decision_reason={"reason": "not a string"}),
        ToolPermissionContext(tool_use_id="bad-suggestions", suggestions=[{}]),
        ToolPermissionContext(tool_use_id="outside", blocked_path=str(tmp_path.parent / "outside.txt")),
    ):
        assert isinstance(await approvals.can_use_tool("Read", args, context), PermissionResultDeny)
    present.assert_not_awaited()


@pytest.mark.parametrize("answer", [ApprovalDecision.DENY, ApprovalDecision.FULL, "allow_once", None, ValueError()])
async def test_only_allow_once_is_a_valid_positive_answer(tmp_path, answer):
    present = AsyncMock(return_value=answer, side_effect=answer if isinstance(answer, Exception) else None)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    assert isinstance(
        await approvals.can_use_tool(
            "Read", {"file_path": str(tmp_path / "notes.txt")}, ToolPermissionContext(tool_use_id="valid")
        ),
        PermissionResultDeny,
    )
    present.assert_awaited_once()


@pytest.mark.parametrize("end_turn", [False, True])
async def test_pending_request_denies_on_timeout_or_close_despite_late_yes(tmp_path, monkeypatch, end_turn):
    started, cancelled = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()

    async def present(_request):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            return ApprovalDecision.ALLOW_ONCE

    if not end_turn:
        monkeypatch.setattr(_approval, "_TIMEOUT", 0.01)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    args = {"file_path": str(tmp_path / "notes.txt")}
    waiting = asyncio.create_task(approvals.can_use_tool("Read", args, ToolPermissionContext(tool_use_id="waiting")))
    await started.wait()
    presenter = approvals.pending
    assert isinstance(
        await approvals.can_use_tool("Read", args, ToolPermissionContext(tool_use_id="parallel")), PermissionResultDeny
    )
    if end_turn:
        approvals.end_turn()
        await cancelled.wait()
        release.set()
    assert isinstance(await waiting, PermissionResultDeny)
    release.set()
    assert await presenter is ApprovalDecision.ALLOW_ONCE
