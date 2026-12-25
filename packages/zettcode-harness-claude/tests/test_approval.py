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


def assert_vendor_capabilities_are_delegated(config, *, host_mcp):
    # Leaving these unset lets the CLI load the user's MCP servers, hooks, plugins, skills,
    # helper/subagent definitions and permission/sandbox rules through its normal sources.
    assert config.tools is config.setting_sources is config.skills is config.hooks is None
    assert config.agents is config.settings is config.sandbox is None
    assert config.disallowed_tools == config.plugins == []
    assert config.env == {} and not config.strict_mcp_config
    assert list(config.mcp_servers) == (["zettcode"] if host_mcp else [])
    config.cli_path = "unused-claude"
    flags = SubprocessCLITransport("", config)._build_command()[1:]
    flag_names = {flag.split("=")[0] for flag in flags}
    assert flag_names.isdisjoint(
        {
            "--agents",
            "--allow-dangerously-skip-permissions",
            "--dangerously-skip-permissions",
            "--disallowedTools",
            "--permission-prompts",
            "--plugin-dir",
            "--settings",
            "--setting-sources",
            "--strict-mcp-config",
            "--system-prompt",
            "--tools",
        }
    )
    assert ("--mcp-config" in flag_names) is host_mcp
    return flags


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
async def test_foreground_preserves_vendor_settings_and_reviews_escalations(tmp_path, capture_client, resume, broker):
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

    assert harness_claude.ClaudeHarness.capabilities.foreground_approval is ApprovalCapability.FULL
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        assert conversation.resume_handle == VENDOR_ID
        (config,) = configs
        assert config.permission_mode == "default"
        assert config.allowed_tools == (["mcp__zettcode__send_message"] if broker else [])
        flags = assert_vendor_capabilities_are_delegated(config, host_mcp=broker)
        assert "--permission-mode=default" in flags
        assert ("--allowedTools=mcp__zettcode__send_message" in flags) is broker
        assert not any(flag.startswith("--append-system-prompt") for flag in flags)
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
        flags = assert_vendor_capabilities_are_delegated(config, host_mcp=False)
        assert config.allowed_tools == []
        for name in ("Read", "Bash"):
            assert isinstance(await config.can_use_tool(name, {}, ToolPermissionContext()), PermissionResultDeny)
        question = await config.can_use_tool("AskUserQuestion", {}, ToolPermissionContext())
        assert isinstance(question, PermissionResultDeny)
        assert question.message == "AskUserQuestion is not supported in this ZettCode session."
        assert "--append-system-prompt=Host instructions." in flags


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
    assert config.allowed_tools == []
    flags = assert_vendor_capabilities_are_delegated(config, host_mcp=True)
    assert "--permission-mode=auto" in flags
    assert "--append-system-prompt=Additive instructions." in flags
    assert not any(flag.startswith("--allowedTools") for flag in flags)
    client.set_permission_mode.assert_not_called()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("info", "confirm"),
    [
        (
            {
                "current_permission_mode": "auto",
                "output_style": "default",
                "available_output_styles": ["default", "future"],
                "models": [{"value": "opus", "resolvedModel": "m", "futureField": {"x": 1}}],
                "futureServerInfo": {"capabilities": ["x"]},
            },
            True,
        ),
        ({"currentPermissionMode": "auto", "futureServerInfo": True}, True),
        ({"current_permission_mode": "default", "currentPermissionMode": "auto"}, False),
        ({"current_permission_mode": "auto", "currentPermissionMode": "default"}, True),
        ({"current_permission_mode": None, "futureServerInfo": True}, False),
    ],
)
async def test_auto_mode_confirmation_tolerates_extra_or_renamed_server_fields(tmp_path, capture_client, info, confirm):
    client, configs = capture_client
    client.get_server_info.return_value = info
    opening = OpenOptions(
        HOST_ID,
        tmp_path,
        request_approval=AsyncMock(),
        operator_approval=True,
        vendor_managed_tools=True,
    )
    if confirm:
        async with harness_claude.ClaudeHarness().open(opening):
            pass
        (config,) = configs
        assert config.permission_mode == "auto"
    else:
        with pytest.raises(HarnessUnavailable, match="did not confirm Auto mode"):
            async with harness_claude.ClaudeHarness().open(opening):
                pytest.fail("Auto silently fell back to another mode")
    client.disconnect.assert_awaited_once()


async def test_auto_safety_check_flag_is_visible_and_rechecked(tmp_path):
    arguments = {"command": "echo ok"}
    context = ToolPermissionContext(tool_use_id="toolu_unchecked", decision_reason="Auto check unavailable")
    context.auto_mode_unchecked = True
    context.future_context_field = {"nested": [1]}

    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present, operator=True)
    approvals.turn = object()
    assert isinstance(await approvals.can_use_tool("Bash", arguments, context), PermissionResultAllow)
    (request,) = present.call_args.args
    details = json.loads(request.details)
    assert details["input"] == arguments
    assert details["auto_mode_unchecked"] is True
    assert "future_context_field" not in details

    foreground = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    foreground.turn = object()
    foreground_context = ToolPermissionContext(tool_use_id="toolu_foreground_unchecked")
    foreground_context.auto_mode_unchecked = True
    assert isinstance(
        await foreground.can_use_tool("Bash", arguments, foreground_context),
        PermissionResultDeny,
    )

    changed = ToolPermissionContext(tool_use_id="toolu_auto_changed")
    changed_present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)

    async def approve_then_flag(request):
        details = json.loads(request.details)
        assert "auto_mode_unchecked" not in details
        changed.auto_mode_unchecked = True
        return ApprovalDecision.ALLOW_ONCE

    changed_present.side_effect = approve_then_flag
    operator = _approval.ClaudeApprovals(HOST_ID, tmp_path, changed_present, operator=True)
    operator.turn = object()
    assert isinstance(await operator.can_use_tool("Bash", arguments, changed), PermissionResultDeny)


async def test_foreground_auto_and_full_fail_closed_on_an_unchecked_safety_result(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    arguments = {"command": "echo ok"}
    for kwargs, full in (({"auto": True}, False), ({"auto": True}, True), ({}, True)):
        approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present, **kwargs)
        approvals.full = full
        approvals.turn = object()
        context = ToolPermissionContext(tool_use_id="toolu_foreground_unchecked")
        context.auto_mode_unchecked = True
        assert isinstance(await approvals.can_use_tool("Bash", arguments, context), PermissionResultDeny)
    present.assert_not_awaited()


async def test_hosted_full_access_allows_unchecked_residual_requests_after_the_flag_was_reviewed(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.FULL)
    arguments = {"command": "echo ok"}
    context = ToolPermissionContext(tool_use_id="toolu_full_unchecked", decision_reason="Auto check unavailable")
    context.auto_mode_unchecked = True
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present, operator=True)
    approvals.turn = object()
    first = await approvals.can_use_tool("Bash", arguments, context)
    assert isinstance(first, PermissionResultAllow)
    assert first.updated_permissions == [
        PermissionUpdate(type="setMode", mode="bypassPermissions", destination="session")
    ]
    (request,) = present.call_args.args
    assert json.loads(request.details)["auto_mode_unchecked"] is True
    assert approvals.full is True

    residual = ToolPermissionContext(tool_use_id="toolu_after_full", decision_reason="Auto check unavailable")
    residual.auto_mode_unchecked = True
    later = await approvals.can_use_tool("Edit", {"file_path": "/tmp/x"}, residual)
    assert isinstance(later, PermissionResultAllow)
    present.assert_awaited_once()


async def test_a_non_bool_unchecked_safety_flag_is_rejected_even_for_a_hosted_operator(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    context = ToolPermissionContext(tool_use_id="toolu_bad_unchecked")
    context.auto_mode_unchecked = "yes"
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present, operator=True)
    approvals.turn = object()
    assert isinstance(
        await approvals.can_use_tool("Bash", {"command": "echo ok"}, context),
        PermissionResultDeny,
    )
    present.assert_not_awaited()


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
        ({"operator_approval": True}, "Claude Auto requires vendor-managed tools"),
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


async def test_malformed_or_unsupported_scoped_requests_do_not_reach_the_presenter(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    args = {"file_path": str(tmp_path / "notes.txt")}
    for index, (name, arguments) in enumerate(
        [
            ("Bash", {"command": " "}),
            ("Bash", {"command": "mkdir fixture", "timeout": True}),
            ("Bash", {"command": "mkdir fixture", "cwd": str(tmp_path)}),
            ("Bash", {"command": "mkdir fixture", "dangerouslyDisableSandbox": True}),
            ("Bash", {"command": "mkdir fixture", "run_in_background": True}),
            ("Bash", {"command": "echo " + "x" * 4096}),
            ("Write", args),
            ("Write", {"file_path": str(tmp_path.parent / "outside.txt"), "content": "fixture"}),
            ("Write", {**args, "content": "fixture", "unexpected": "field"}),
            ("Write", {**args, "content": "x" * 4096}),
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
        ToolPermissionContext(tool_use_id="subagent-empty", agent_id=""),
        ToolPermissionContext(tool_use_id="subagent-blank", agent_id="   "),
        ToolPermissionContext(tool_use_id="subagent-nul", agent_id="child\x00"),
        ToolPermissionContext(tool_use_id="bad-reason", decision_reason={"reason": "not a string"}),
        ToolPermissionContext(tool_use_id="bad-suggestions", suggestions=[{}]),
        ToolPermissionContext(tool_use_id="outside", blocked_path=str(tmp_path.parent / "outside.txt")),
    ):
        assert isinstance(await approvals.can_use_tool("Read", args, context), PermissionResultDeny)
    present.assert_not_awaited()


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("Skill", {"skill": "fixture:example", "args": "café\nsecond line"}),
        ("mcp__fixtures__lookup", {"filters": [{"enabled": True}, {"count": 2}]}),
        ("Agent", {"prompt": "Summarize the fixture", "subagent_type": "Explore"}),
        ("EnterPlanMode", {}),
        ("ExitPlanMode", {"allowedPrompts": [{"tool": "Bash", "prompt": "run unit tests"}]}),
    ],
)
async def test_foreground_reviews_exact_top_level_vendor_requests(tmp_path, name, arguments):
    reason = "Fixture hook asks for permission"
    path = str(tmp_path.parent / "outside.txt")
    context = ToolPermissionContext(
        tool_use_id="toolu_exact",
        blocked_path=path,
        decision_reason=reason,
        title="Review fixture",
        suggestions=[PermissionUpdate(type="setMode", mode="acceptEdits", destination="projectSettings")],
    )
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    result = await approvals.can_use_tool(name, arguments, context)
    assert result == PermissionResultAllow(updated_input=arguments)
    assert result.updated_input is not arguments
    assert isinstance(await approvals.can_use_tool(name, arguments, context), PermissionResultDeny)
    present.assert_awaited_once()
    (request,) = present.call_args.args
    assert (request.session_id, request.request_id, request.action) == (HOST_ID, "toolu_exact", name)
    assert request.work_dir is None and request.reason == reason
    assert request.details.isascii() and request.details.isprintable()
    assert json.loads(request.details) == {
        "input": arguments,
        "blocked_path": path,
        "decision_reason": reason,
        "title": "Review fixture",
    }


@pytest.mark.parametrize(
    "name, arguments, context_fields",
    [
        ("Skill", {}, {"agent_id": "   "}),
        ("Agent", {}, {"agent_id": ""}),
        ("Skill", {}, {"agent_id": 123}),
        ("x" * 247, {}, {"agent_id": "child"}),
        ("ExitPlanMode", {}, {"tool_use_id": "confirm_1"}),
        ("Skill\n", {}, {}),
        ("Skill", [], {}),
        ("Skill", {"bad": (1,)}, {}),
        ("Skill", {"bad": {0: "no coercion"}}, {}),
        ("Skill", {"bad": float("nan")}, {}),
        ("Skill", {"long": "é" * 800}, {}),
        ("Skill", {}, {"blocked_path": "x" * 4097}),
        ("Skill", {}, {"decision_reason": {"bad": "expected text"}}),
    ],
)
async def test_unattributed_or_unrenderable_requests_deny_without_presenting(tmp_path, name, arguments, context_fields):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    context = ToolPermissionContext(**{"tool_use_id": "toolu_generic", **context_fields})
    assert isinstance(await approvals.can_use_tool(name, arguments, context), PermissionResultDeny)
    present.assert_not_awaited()


@pytest.mark.parametrize("changed", ["input", "blocked_path", "decision_reason", "agent_id", "tool_use_id", "signal"])
async def test_foreground_rechecks_generic_request_after_review(tmp_path, changed):
    arguments = {"filters": [{"enabled": True}]}
    context = ToolPermissionContext(tool_use_id="toolu_generic", decision_reason="ask", blocked_path="fixture")

    async def present(request):
        assert json.loads(request.details)["input"] == arguments
        if changed == "input":
            arguments["filters"][0]["enabled"] = 1  # Equal in Python but different JSON.
        else:
            setattr(context, changed, "changed during review")
        return ApprovalDecision.ALLOW_ONCE

    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    assert isinstance(await approvals.can_use_tool("mcp__fixtures__lookup", arguments, context), PermissionResultDeny)


@pytest.mark.parametrize(
    "name, make_args",
    [
        ("Bash", lambda tmp: {"command": "pytest -q"}),
        ("Write", lambda tmp: {"file_path": str(tmp / "note.txt"), "content": "hello"}),
        ("Read", lambda tmp: {"file_path": str(tmp / "note.txt")}),
        ("Edit", lambda tmp: {"file_path": str(tmp / "note.txt"), "old_string": "a", "new_string": "b"}),
        ("Skill", lambda _tmp: {"skill": "fixture:example"}),
        ("mcp__fixtures__lookup", lambda _tmp: {"query": "status"}),
    ],
)
@pytest.mark.parametrize("answer", [ApprovalDecision.ALLOW_ONCE, ApprovalDecision.DENY])
async def test_foreground_reviews_attributed_subagent_requests(tmp_path, name, make_args, answer):
    arguments = make_args(tmp_path)
    context = ToolPermissionContext(
        tool_use_id="toolu_subagent",
        agent_id="subagent-42",
        decision_reason="Subagent asks for permission",
        suggestions=[PermissionUpdate(type="setMode", mode="acceptEdits", destination="projectSettings")],
    )
    present = AsyncMock(return_value=answer)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    result = await approvals.can_use_tool(name, arguments, context)
    present.assert_awaited_once()
    (request,) = present.call_args.args
    assert request.action == f"Subagent: {name}"
    assert request.details.isascii() and request.details.isprintable()
    details = json.loads(request.details)
    assert details["agent_id"] == "subagent-42"
    assert details["input"] == arguments
    if answer is ApprovalDecision.ALLOW_ONCE:
        assert result == PermissionResultAllow(updated_input=arguments)
        assert result.updated_permissions is None
    else:
        assert isinstance(result, PermissionResultDeny)


@pytest.mark.parametrize("name, args", [("Bash", {"command": "echo ok"}), ("Skill", {"skill": "fixture:example"})])
@pytest.mark.parametrize("mutated", ["other-agent", None])
async def test_foreground_rechecks_subagent_agent_id_after_review(tmp_path, name, args, mutated):
    context = ToolPermissionContext(tool_use_id="toolu_sub_recheck", agent_id="subagent-42")

    async def present(request):
        assert request.action == f"Subagent: {name}"
        assert json.loads(request.details)["agent_id"] == "subagent-42"
        context.agent_id = mutated
        return ApprovalDecision.ALLOW_ONCE

    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    assert isinstance(await approvals.can_use_tool(name, args, context), PermissionResultDeny)


async def test_foreground_subagent_keeps_scoped_safety_boundaries(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    for index, (name, args) in enumerate(
        [
            ("Bash", {"command": "echo hi", "dangerouslyDisableSandbox": True}),
            ("Bash", {"command": "echo hi", "run_in_background": True}),
            ("Write", {"file_path": str(tmp_path.parent / "outside.txt"), "content": "x"}),
        ]
    ):
        context = ToolPermissionContext(tool_use_id=f"toolu_sub_deny_{index}", agent_id="subagent-42")
        assert isinstance(await approvals.can_use_tool(name, args, context), PermissionResultDeny)
    present.assert_not_awaited()


@pytest.mark.parametrize("action", ["Bash", "Write"])
@pytest.mark.parametrize("answer", [ApprovalDecision.DENY, ApprovalDecision.ALLOW_ONCE])
async def test_foreground_reviews_exact_bash_and_write_escalations(tmp_path, action, answer):
    if action == "Bash":
        original = {"command": "mktemp -d &&\nmkdir 'fixture dir'", "description": "Create fixtures", "timeout": 1000}
    else:
        original = {"file_path": str(tmp_path / "notes.txt"), "content": "first\nthen literal \\n and café\n"}
    supplied = original.copy()
    context = ToolPermissionContext(tool_use_id="toolu_ask", blocked_path=original.get("file_path"))

    async def present(request):
        assert request.action == action and request.request_id == "toolu_ask"
        assert request.details.isascii() and request.details.isprintable()
        scope = json.loads(request.details)
        assert scope["input"] == original
        if action == "Bash":
            assert request.work_dir is None
            assert scope["effective_cwd"] == scope["effective_sandbox"] == "not reported by Claude Code"
        else:
            assert request.work_dir == str(tmp_path.resolve())
            assert scope["blocked_path"] == original["file_path"]
        supplied.clear()
        return answer

    presenter = AsyncMock(side_effect=present)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, presenter)
    approvals.turn = object()
    result = await approvals.can_use_tool(action, supplied, context)
    if answer is ApprovalDecision.ALLOW_ONCE:
        assert result == PermissionResultAllow(updated_input=original)
    else:
        assert isinstance(result, PermissionResultDeny)
    assert isinstance(await approvals.can_use_tool(action, original, context), PermissionResultDeny)
    presenter.assert_awaited_once()


@pytest.mark.parametrize("alias_field", ["file_path", "blocked_path"])
@pytest.mark.parametrize("retarget", ["none", "before", "inside", "outside"])
async def test_foreground_file_approval_checks_resolved_paths(tmp_path, alias_field, retarget):
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    original = workspace / "original.txt"
    outside = workspace.parent / "outside.txt"
    alias = workspace / "alias.txt"
    try:
        alias.symlink_to(outside if retarget == "before" else original)
    except (NotImplementedError, OSError):
        pytest.skip("file symlinks are unavailable")
    args = {"file_path": str(alias if alias_field == "file_path" else original), "content": "fixture"}
    context = ToolPermissionContext(
        tool_use_id="write", blocked_path=str(alias) if alias_field == "blocked_path" else None
    )

    async def present(request):
        details = json.loads(request.details)
        assert details["input"] == args
        assert details["resolved_paths"] == {str(alias): str(original)}
        if retarget in {"inside", "outside"}:
            alias.unlink()
            alias.symlink_to(workspace / "another.txt" if retarget == "inside" else outside)
        return ApprovalDecision.ALLOW_ONCE

    presenter = AsyncMock(side_effect=present)
    approvals = _approval.ClaudeApprovals(HOST_ID, workspace, presenter)
    approvals.turn = object()
    result = await approvals.can_use_tool("Write", args, context)
    if retarget == "none":
        assert result == PermissionResultAllow(updated_input=args)
    else:
        assert isinstance(result, PermissionResultDeny)
    assert presenter.await_count == (0 if retarget == "before" else 1)


@pytest.mark.parametrize("answer", [ApprovalDecision.DENY, "allow_once", None, ValueError()])
async def test_only_allow_once_and_full_are_valid_positive_answers(tmp_path, answer):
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


async def test_full_access_switches_the_vendor_session_and_allows_later_requests(tmp_path):
    present = AsyncMock(return_value=ApprovalDecision.FULL)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    original = {"file_path": str(tmp_path / "notes.txt"), "content": "fixture"}
    result = await approvals.can_use_tool("Write", original, ToolPermissionContext(tool_use_id="toolu_full"))
    assert isinstance(result, PermissionResultAllow)
    assert result.updated_input == original and result.updated_input is not original
    assert result.updated_permissions == [
        PermissionUpdate(type="setMode", mode="bypassPermissions", destination="session")
    ]
    assert approvals.full is True
    later = await approvals.can_use_tool(
        "Bash", {"command": "echo ok"}, ToolPermissionContext(tool_use_id="toolu_after")
    )
    assert isinstance(later, PermissionResultAllow)
    present.assert_awaited_once()


@pytest.mark.parametrize("withdraw", ["timeout", "close", "interrupt"])
async def test_pending_request_denies_despite_late_yes(tmp_path, monkeypatch, withdraw):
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

    if withdraw == "timeout":
        monkeypatch.setattr(_approval, "_TIMEOUT", 0.01)
    approvals = _approval.ClaudeApprovals(HOST_ID, tmp_path, present)
    approvals.turn = object()
    args = {"skill": "fixture"}
    waiting = asyncio.create_task(approvals.can_use_tool("Skill", args, ToolPermissionContext(tool_use_id="waiting")))
    await started.wait()
    presenter = approvals.pending
    assert isinstance(
        await approvals.can_use_tool("Skill", args, ToolPermissionContext(tool_use_id="parallel")), PermissionResultDeny
    )
    if withdraw != "timeout":
        if withdraw == "interrupt":
            client = AsyncMock()
            await harness_claude.ClaudeConversation(client, VENDOR_ID, approvals).interrupt()
            client.interrupt.assert_awaited_once()
        else:
            approvals.end_turn()
        await cancelled.wait()
        release.set()
    assert isinstance(await waiting, PermissionResultDeny)
    release.set()
    assert await presenter is ApprovalDecision.ALLOW_ONCE


async def test_foreground_auto_uses_vendor_auto_and_keeps_foreground_review(tmp_path, capture_client):
    client, configs = capture_client
    client.get_server_info.return_value = {"current_permission_mode": "auto"}
    present = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    opening = OpenOptions(
        HOST_ID, tmp_path, request_approval=present, vendor_managed_tools=True, operator_approval=True
    )

    async def messages():
        callback = configs[0].can_use_tool
        result = await callback("Bash", {"command": "echo ok"}, ToolPermissionContext(tool_use_id="toolu_auto"))
        assert isinstance(result, PermissionResultAllow)
        yield ResultMessage("success", 1, 1, False, 1, HOST_ID)

    client.receive_messages = messages
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        events = [event async for event in conversation.turn(Prompt("hello"))]
    assert events[-1].text is None
    (config,) = configs
    assert config.permission_mode == "auto" and config.allowed_tools == []
    assert "--permission-mode=auto" in assert_vendor_capabilities_are_delegated(config, host_mcp=False)
    (request,) = present.await_args.args
    assert request.action == "Bash" and request.work_dir is None
    assert json.loads(request.details)["input"] == {"command": "echo ok"}
    client.set_permission_mode.assert_not_called()


async def test_full_access_returns_the_session_mode_update_and_allows_later_requests(tmp_path, capture_client):
    client, configs = capture_client
    client.get_server_info.return_value = {"current_permission_mode": "auto"}
    present = AsyncMock(return_value=ApprovalDecision.FULL)
    opening = OpenOptions(
        HOST_ID, tmp_path, request_approval=present, vendor_managed_tools=True, operator_approval=True
    )

    async def messages():
        callback = configs[0].can_use_tool
        first = await callback("Bash", {"command": "echo ok"}, ToolPermissionContext(tool_use_id="toolu_1"))
        assert isinstance(first, PermissionResultAllow)
        assert first.updated_permissions == [
            PermissionUpdate(type="setMode", mode="bypassPermissions", destination="session")
        ]
        later = await callback("Edit", {"file_path": "/tmp/x"}, ToolPermissionContext(tool_use_id="toolu_2"))
        assert isinstance(later, PermissionResultAllow)
        yield ResultMessage("success", 1, 1, False, 1, HOST_ID)

    client.receive_messages = messages
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        events = [event async for event in conversation.turn(Prompt("hello"))]
    assert events[-1].text is None
    client.set_permission_mode.assert_not_called()
    present.assert_awaited_once()


async def test_full_access_is_not_carried_to_a_new_connection(tmp_path, capture_client):
    client, configs = capture_client
    client.get_server_info.return_value = {"current_permission_mode": "auto"}
    present = AsyncMock(return_value=ApprovalDecision.FULL)
    opening = OpenOptions(
        HOST_ID, tmp_path, request_approval=present, vendor_managed_tools=True, operator_approval=True
    )

    async def first_messages():
        callback = configs[0].can_use_tool
        assert isinstance(
            await callback("Bash", {"command": "echo ok"}, ToolPermissionContext(tool_use_id="toolu_1")),
            PermissionResultAllow,
        )
        yield ResultMessage("success", 1, 1, False, 1, HOST_ID)

    client.receive_messages = first_messages
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        _ = [event async for event in conversation.turn(Prompt("one"))]
    present.reset_mock()
    present.return_value = ApprovalDecision.DENY

    async def second_messages():
        # A new connection asks the host again instead of inheriting Full access.
        assert isinstance(
            await configs[1].can_use_tool("Bash", {"command": "echo ok"}, ToolPermissionContext(tool_use_id="toolu_2")),
            PermissionResultDeny,
        )
        yield ResultMessage("success", 1, 1, False, 1, HOST_ID)

    client.receive_messages = second_messages
    async with harness_claude.ClaudeHarness().open(opening) as conversation:
        _ = [event async for event in conversation.turn(Prompt("two"))]
    assert configs[1].permission_mode == "auto"
    present.assert_awaited_once()
    client.set_permission_mode.assert_not_called()
