"""Pin the Claude adapter's resume negotiation without starting the vendor process."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    CLIConnectionError,
    CLINotFoundError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from zettcode import harness_claude
from zettcode.harness import (
    AssistantText,
    EffortOption,
    EffortOptions,
    HarnessCommand,
    HarnessModel,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnTelemetry,
)


async def test_discovery_is_tool_free_and_keeps_the_selectable_alias(tmp_path, monkeypatch):
    client = AsyncMock()
    client.get_server_info.return_value = {
        "models": [
            {"value": "opus", "resolvedModel": "deepseek-v4-pro[1m]", "displayName": "Opus"},
            {"value": "sonnet", "resolvedModel": "deepseek-v4-pro[1m]", "description": "ignored"},
            {"value": "fable", "resolvedModel": "claude-fable-5-2"},
            {"value": "haiku", "resolvedModel": "deepseek-v4-flash"},
            {"value": "opus", "resolvedModel": "duplicate"},
            {"value": "custom", "resolvedModel": "\x1b[31m", "displayName": "Custom"},
            {"value": "invalid:alias"},
            {"value": " leading"},
            {"value": 2},
            None,
        ]
    }

    def make_client(*, options):
        assert options.cwd == tmp_path
        assert options.setting_sources == options.tools == options.allowed_tools == []
        assert options.mcp_servers == {}
        assert options.strict_mcp_config and options.permission_mode == "dontAsk"
        assert options.extra_args == {"no-session-persistence": None}
        assert options.model is options.session_id is options.resume is None
        return client

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", make_client)
    assert await harness_claude.discover_models(tmp_path) == (
        HarnessModel("opus", "deepseek-v4-pro[1m] (opus)"),
        HarnessModel("sonnet", "deepseek-v4-pro[1m] (sonnet)"),
        HarnessModel("fable", "claude-fable-5-2 (fable)"),
        HarnessModel("haiku", "deepseek-v4-flash (haiku)"),
        HarnessModel("custom", "Custom (custom, unresolved alias)"),
    )
    client.connect.assert_awaited_once_with()
    client.get_server_info.assert_awaited_once_with()
    client.query.assert_not_called()
    client.disconnect.assert_awaited_once_with()


async def test_discovery_tolerates_additive_model_and_server_fields(tmp_path, monkeypatch):
    client = AsyncMock()
    client.get_server_info.return_value = {
        "models": [
            {
                "value": "opus",
                "resolvedModel": "deepseek-v4-pro[1m]",
                "displayName": "Opus",
                "family": "opus",
                "futureField": {"nested": [1, 2]},
            },
            {
                "value": "new-model",
                "resolvedModel": "claude-new-model",
                "displayName": "New",
                "supportedEffortLevels": ["low", "high"],
            },
            {"value": "alias-only", "displayName": "Alias", "contextWindow": 200_000},
            {"value": 7, "unexpected": True},
            "not-a-row",
        ],
        "output_style": "default",
        "available_output_styles": ["default", "future"],
        "futureServerInfo": {"capabilities": ["x"]},
    }
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    assert await harness_claude.discover_models(tmp_path) == (
        HarnessModel("opus", "deepseek-v4-pro[1m] (opus)"),
        HarnessModel(
            "new-model",
            "claude-new-model (new-model)",
            efforts=(
                EffortOption("off", "Disable extended thinking"),
                EffortOption("low", "Minimal thinking, fastest responses"),
                EffortOption("high", "Deep reasoning (default)"),
            ),
            default_effort="high",
            supports_effort=True,
        ),
        HarnessModel("alias-only", "Alias (alias-only, unresolved alias)"),
    )


class _FutureBlock:
    pass


async def test_turns_tolerate_additive_init_fields_and_unknown_content_blocks():
    client = AsyncMock()
    prompt_id = None

    async def query(prompt):
        nonlocal prompt_id
        async for frame in prompt:
            prompt_id = frame["uuid"]

    async def events():
        yield SystemMessage(
            "init",
            {
                "session_id": VENDOR_ID,
                "model": "claude-current",
                "slash_commands": ["/compact"],
                "skills": [{"name": "my-skill", "description": "Skill", "futureField": True}],
                "plugins": [{"name": "future-plugin"}],
                "futureInitField": {"nested": [1]},
            },
        )
        yield AssistantMessage(
            [_FutureBlock(), TextBlock("answer")],
            "claude-current",
            session_id=VENDOR_ID,
            message_id="message-1",
            user_message_uuid=prompt_id,
        )
        yield StreamEvent("wire", VENDOR_ID, {"type": "future_event", "value": 1}, user_message_uuid=prompt_id)
        yield ResultMessage("success", 1, 1, False, 1, VENDOR_ID, result="answer", user_message_uuid=prompt_id)

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        AssistantText("answer"),
        TurnEnd("answer", telemetry=TurnTelemetry("claude-current", generation_total_seconds=0.001)),
    ]
    assert conversation.available_commands == (HarnessCommand("/compact"), HarnessCommand("/my-skill", "Skill", ""))


async def test_discovery_disconnects_on_cancelled_startup(tmp_path, monkeypatch):
    client = AsyncMock()
    started = asyncio.Event()

    async def connect():
        started.set()
        await asyncio.Future()

    client.connect.side_effect = connect
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    probe = asyncio.create_task(harness_claude.discover_models(tmp_path))
    await started.wait()
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    client.get_server_info.assert_not_called()
    client.disconnect.assert_awaited_once_with()


HOST_ID = "f10fbf61-3895-480d-90ad-663a0bedaa30"
VENDOR_ID = "1df081fc-c334-420e-ada9-98ad844ce553"


async def test_explicit_effort_is_not_sent_as_a_hidden_claude_command(tmp_path, monkeypatch):
    captured = []
    client = AsyncMock()
    client.get_server_info.return_value = {
        "models": [
            {
                "value": "sonnet",
                "resolvedModel": "claude-sonnet-4-6",
                "supportsEffort": True,
                "supportedEffortLevels": ["low", "medium", "high", "max"],
            },
            {
                "value": "haiku",
                "resolvedModel": "claude-haiku-4-5",
                "supportsEffort": False,
                "supportedEffortLevels": [],
            },
        ]
    }

    def make_client(*, options):
        captured.append(options)
        return client

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", make_client)
    adapter = harness_claude.ClaudeHarness()
    assert adapter.capabilities.select_effort and adapter.capabilities.open_effort

    # Explicit effort configures ClaudeAgentOptions (--effort / --thinking=disabled) without injecting a /effort prompt.
    async with adapter.open(OpenOptions(HOST_ID, tmp_path, "sonnet", effort="high", vendor_managed_tools=True)) as conv:
        assert conv.confirmed_model == "sonnet"
        assert conv.confirmed_effort == "high"
        client.query.assert_not_called()
        assert await conv.set_model("opus") is True
        assert conv.confirmed_model == "opus"
        client.set_model.assert_awaited_once_with("opus")
    assert captured[-1].effort == "high" and captured[-1].thinking is None

    async with adapter.open(OpenOptions(HOST_ID, tmp_path, "sonnet", effort="off", vendor_managed_tools=True)) as conv:
        assert conv.confirmed_effort == "off"
        client.query.assert_not_called()
    assert captured[-1].effort is None and captured[-1].thinking == {"type": "disabled"}

    assert await adapter.effort_options(OpenOptions(HOST_ID, tmp_path, "sonnet")) == EffortOptions(
        (
            EffortOption("off", "Disable extended thinking"),
            EffortOption("low", "Minimal thinking, fastest responses"),
            EffortOption("medium", "Moderate thinking depth"),
            EffortOption("high", "Deep reasoning (default)"),
            EffortOption("max", "Maximum thinking effort"),
        ),
        "high",
    )
    assert await adapter.effort_options(OpenOptions(HOST_ID, tmp_path, "haiku")) == EffortOptions()

    with pytest.raises(HarnessUnavailable, match="does not offer reasoning effort 'xhigh'"):
        async with adapter.open(OpenOptions(HOST_ID, tmp_path, "sonnet", effort="xhigh", vendor_managed_tools=True)):
            pytest.fail("opened with an unoffered effort level")
    with pytest.raises(HarnessUnavailable, match="does not offer reasoning effort 'high'"):
        async with adapter.open(OpenOptions(HOST_ID, tmp_path, "haiku", effort="high", vendor_managed_tools=True)):
            pytest.fail("opened effort on a non-reasoning model")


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
    ("code", "status", "kind", "closed"),
    [
        ("authentication_failed", None, "authentication", False),
        (None, 403, "permission", True),
        ("billing_error", None, "quota", False),
        (None, 429, "rate_limit", True),
        ("invalid_request", None, "configuration", False),
        (None, 503, "connection", True),
    ],
)
async def test_model_failure_keeps_its_category_and_details(code, status, kind, closed):
    client = AsyncMock()

    async def events():
        yield AssistantMessage([], "fake-model", error=code)
        yield ResultMessage(
            "success", 1, 1, True, 1, VENDOR_ID, errors=["provider explanation"], api_error_status=status
        )

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        TurnEnd(error="provider explanation", error_kind=kind, conversation_closed=closed)
    ]


async def test_turn_scoped_refusal_keeps_the_conversation_open_with_the_exact_text():
    client = AsyncMock()
    refusal = (
        "Auto mode is unavailable: its safety check does not run for this session, so Write was not run; "
        "retrying won't help"
    )

    async def events():
        yield ResultMessage("error_during_execution", 1, 1, True, 1, VENDOR_ID, result=refusal)

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("write it"))] == [
        TurnEnd(error=refusal, error_kind="unknown", conversation_closed=False)
    ]


@pytest.mark.parametrize(("status", "kind"), [(500, "connection"), (429, "rate_limit")])
async def test_api_failure_keeps_the_conversation_closed(status, kind):
    client = AsyncMock()

    async def events():
        yield ResultMessage(
            "success", 1, 1, True, 1, VENDOR_ID, result="API Error: overloaded", api_error_status=status
        )

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        TurnEnd(error="API Error: overloaded", error_kind=kind, conversation_closed=True)
    ]


@pytest.mark.parametrize("reason", ["aborted_streaming", "aborted_tools"])
async def test_aborted_error_result_is_still_an_interruption(reason):
    client = AsyncMock()

    async def events():
        yield ResultMessage(
            "success",
            9_000,
            2_500,
            True,
            3,
            VENDOR_ID,
            result="cancelled",
            terminal_reason=reason,
            usage={
                "input_tokens": 10,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 5,
            },
        )

    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        TurnEnd("cancelled", interrupted=True, stop_reason=reason)
    ]


class _TwoTurnClient:
    """A fake SDK client that stays connected; each receive_messages call serves one turn."""

    def __init__(self, turns):
        self._turns = [tuple(events) for events in turns]
        self.prompts = []

    async def query(self, prompt):
        async for frame in prompt:
            self.prompts.append(frame["message"]["content"])

    async def receive_messages(self):
        for event in self._turns.pop(0):
            yield event


async def test_refusal_turn_leaves_the_same_client_usable_for_the_next_turn():
    refusal = "Auto mode is unavailable: its safety check does not run for this session, so Write was not run"
    client = _TwoTurnClient(
        [
            [ResultMessage("error_during_execution", 1, 1, True, 1, VENDOR_ID, result=refusal)],
            [ResultMessage("success", 1, 1, False, 1, VENDOR_ID, result="written")],
        ]
    )
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("write"))] == [
        TurnEnd(error=refusal, error_kind="unknown", conversation_closed=False)
    ]
    assert [event async for event in conversation.turn(Prompt("continue"))] == [TurnEnd("written")]
    assert client.prompts == ["write", "continue"]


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


@pytest.mark.parametrize("scope", ["single", "merged", "injected"])
async def test_telemetry_uses_bound_main_agent_step_and_result_not_cumulative_model_totals(scope):
    client = AsyncMock()
    prompt_id = None
    step = {"input_tokens": 50, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 20}
    total = {"input_tokens": 100, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 0, "output_tokens": 42}

    async def submit(prompt):
        nonlocal prompt_id
        async for frame in prompt:
            assert frame["message"]["content"] == "hello"
            prompt_id = frame["uuid"]

    async def events():
        yield AssistantMessage(
            [TextBlock("unrelated")], "old", usage=step, message_id="old", session_id=VENDOR_ID, user_message_uuid="old"
        )
        yield ResultMessage("success", 1, 1, False, 1, VENDOR_ID, result="unrelated", user_message_uuid="old")
        yield AssistantMessage(
            [], "active", usage=step, message_id="new", session_id=VENDOR_ID, user_message_uuid=prompt_id
        )
        yield AssistantMessage([], "subagent", parent_tool_use_id="task", session_id=VENDOR_ID)
        yield ResultMessage(
            "success",
            999_000,
            2_500,
            False,
            3,
            VENDOR_ID,
            result="done",
            usage=total,
            model_usage={"active": {"contextWindow": 200, "inputTokens": 100_000}, "old": {"contextWindow": 500}},
            origin={"kind": "task-notification"} if scope == "injected" else None,
            user_message_uuids=["old", prompt_id] if scope == "merged" else [prompt_id],
        )

    client.query = submit
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    assert [event async for event in conversation.turn(Prompt("hello"))] == [
        TurnEnd(
            "done",
            telemetry=TurnTelemetry(
                "active",
                context_tokens=100,
                context_window=200,
                input_tokens=150 if scope == "single" else None,
                cached_input_tokens=0 if scope == "single" else None,
                output_tokens=42 if scope == "single" else None,
                requests=3 if scope == "single" else None,
                # duration_api_ms (2.5 s) is the conversation's cumulative API time, not duration_ms (999 s);
                # num_turns is this turn's main-loop round-trips and covers only the exact usage block.
                generation_total_seconds=2.5,
                cache_creation_input_tokens=50 if scope == "single" else None,
            ),
        )
    ]


@pytest.mark.parametrize(
    ("duration_api_ms", "num_turns", "total_seconds", "calls"),
    [
        (0, 3, None, 3),
        (-1, 3, None, 3),
        (True, 3, None, 3),
        (1.5, 3, None, 3),
        (2**53, 3, None, 3),
        (2_500, 0, 2.5, None),
        (2_500, -2, 2.5, None),
        (2_500, True, 2.5, None),
        (2_500, 2.5, 2.5, None),
        (2_500, 2**53, 2.5, None),
    ],
)
async def test_telemetry_ignores_bogus_api_time_and_turn_count(duration_api_ms, num_turns, total_seconds, calls):
    client = AsyncMock()
    prompt_id = None
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 5}

    async def query(prompt):
        nonlocal prompt_id
        async for frame in prompt:
            prompt_id = frame["uuid"]

    async def events():
        yield AssistantMessage([], "model", session_id=VENDOR_ID, message_id="new", user_message_uuid=prompt_id)
        yield ResultMessage(
            "success",
            9_999,
            duration_api_ms,
            False,
            num_turns,
            VENDOR_ID,
            result="done",
            usage=usage,
            user_message_uuids=[prompt_id],
        )

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    (end,) = [event async for event in conversation.turn(Prompt("hello"))]
    assert end.telemetry is not None
    assert end.telemetry.output_tokens == 5
    assert end.telemetry.generation_seconds is None
    assert end.telemetry.generation_total_seconds == total_seconds
    assert end.telemetry.requests == calls


@pytest.mark.parametrize("raw_is_current", [False, True])
async def test_raw_attribution_never_changes_committed_text_or_telemetry(raw_is_current):
    client = AsyncMock()
    prompt_id = None

    async def query(prompt):
        nonlocal prompt_id
        async for frame in prompt:
            prompt_id = frame["uuid"]

    async def events():
        yield AssistantMessage([], "model", user_message_uuid="other" if raw_is_current else prompt_id)
        yield StreamEvent(
            "wire",
            VENDOR_ID,
            {"type": "message_start", "message": {"id": "raw"}},
            user_message_uuid=prompt_id if raw_is_current else "other",
        )
        yield AssistantMessage(
            [TextBlock("committed")],
            "model",
            session_id=VENDOR_ID,
            message_id="typed",
            usage={"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        )
        yield ResultMessage("success", 1, 1, False, 1, VENDOR_ID, user_message_uuid=prompt_id)

    client.query = query
    client.receive_messages = events
    expected = (
        [TurnEnd(telemetry=TurnTelemetry(generation_total_seconds=0.001))]
        if raw_is_current
        else [
            AssistantText("committed"),
            TurnEnd(telemetry=TurnTelemetry("model", context_tokens=10, generation_total_seconds=0.001)),
        ]
    )
    for preview_text in (False, True):
        conversation = harness_claude.ClaudeConversation(client, VENDOR_ID, preview_text=preview_text)
        actual = [event async for event in conversation.turn(Prompt("hello"))]
        if preview_text and not raw_is_current:
            from zettcode.harness import UsageUpdated

            assert actual == [UsageUpdated(context_tokens=10), *expected]
        else:
            assert actual == expected


async def test_open_startup_timeout_raises_harness_unavailable_and_disconnects(tmp_path, monkeypatch):
    client = AsyncMock()

    async def slow_connect():
        await asyncio.sleep(5)

    client.connect.side_effect = slow_connect
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    monkeypatch.setattr(harness_claude, "get_session_info", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        harness_claude,
        "CLAUDE_CODE",
        type(
            "Stub",
            (),
            {
                "id": "claude-code",
                "title": "Claude Code",
                "capabilities": harness_claude.CLAUDE_CODE.capabilities,
                "startup_timeout": 0.01,
            },
        )(),
    )
    opening = OpenOptions(HOST_ID, tmp_path, resume_handle=VENDOR_ID)
    with pytest.raises(HarnessUnavailable, match="Timed out starting Claude Code") as exc_info:
        async with harness_claude.ClaudeHarness().open(opening):
            pytest.fail("timed-out startup should not yield a conversation")
    assert exc_info.value.kind == "connection"
    client.disconnect.assert_awaited_once_with()


async def test_prompt_message_omits_empty_text_block_for_image_only_prompt():
    from zettcode.harness import Image

    image = Image("image/png", "AAAA")
    frames = [frame async for frame in harness_claude._prompt_message(Prompt("", images=(image,)), "prompt-1")]
    assert len(frames) == 1
    assert frames[0]["message"]["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    ]

    frames_with_text = [
        frame async for frame in harness_claude._prompt_message(Prompt("describe", images=(image,)), "prompt-2")
    ]
    assert frames_with_text[0]["message"]["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
        {"type": "text", "text": "describe"},
    ]


async def test_discover_catalog_reads_models_and_commands_in_single_probe(tmp_path, monkeypatch):
    from zettcode.harness import HarnessCatalog, HarnessInputCatalog

    client = AsyncMock()
    client.get_server_info.return_value = {
        "models": [{"value": "opus", "resolvedModel": "claude-opus-4-6", "displayName": "Opus"}],
        "commands": [{"name": "review", "description": "Review diff", "argumentHint": "<branch>"}],
    }
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)
    catalog = await harness_claude.discover_catalog(tmp_path)
    assert catalog == HarnessCatalog(
        models=(HarnessModel("opus", "claude-opus-4-6 (opus)"),),
        input=HarnessInputCatalog(commands=(HarnessCommand("/review", "Review diff", "<branch>"),)),
    )
    client.connect.assert_awaited_once_with()
    client.get_server_info.assert_awaited_once_with()
    client.disconnect.assert_awaited_once_with()


async def test_claude_contract_v2_events_and_telemetry():
    from claude_agent_sdk import TaskNotificationMessage, TaskProgressMessage, TaskStartedMessage

    from zettcode.harness import Compaction, ReasoningPreview, SubagentActivity, UsageUpdated

    client = AsyncMock()
    prompt_id = None

    async def query(messages):
        nonlocal prompt_id
        prompt_id = [msg async for msg in messages][0]["uuid"]

    async def events():
        assert prompt_id is not None
        yield StreamEvent(
            uuid="u0",
            session_id=VENDOR_ID,
            event={"type": "message_start", "message": {"id": "m1"}},
            user_message_uuid=prompt_id,
        )
        yield StreamEvent(
            uuid="u1",
            session_id=VENDOR_ID,
            event={"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            user_message_uuid=prompt_id,
        )
        yield StreamEvent(
            uuid="u2",
            session_id=VENDOR_ID,
            event={"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "step"}},
            user_message_uuid=prompt_id,
        )
        yield StreamEvent(
            uuid="u3",
            session_id=VENDOR_ID,
            event={"type": "content_block_stop", "index": 0},
            user_message_uuid=prompt_id,
        )
        yield SystemMessage(
            subtype="compact_boundary",
            data={"session_id": VENDOR_ID, "compact_metadata": {"pre_tokens": 90_000, "post_tokens": 12_000}},
        )
        yield AssistantMessage(
            [ToolUseBlock("tool-1", "Task", {"subagent_type": "Explore", "description": "Inspect repo"})],
            "claude-opus",
            session_id=VENDOR_ID,
            message_id="m0",
            user_message_uuid=prompt_id,
        )
        yield TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="task-1",
            description="Inspect repo",
            uuid="u4",
            session_id=VENDOR_ID,
            tool_use_id="tool-1",
            task_type="Explore",
        )
        yield TaskProgressMessage(
            subtype="task_progress",
            data={},
            task_id="task-1",
            description="Reading files",
            usage={},  # type: ignore[arg-type]
            uuid="u5",
            session_id=VENDOR_ID,
            tool_use_id="tool-1",
            last_tool_name="Read",
        )
        yield TaskNotificationMessage(
            subtype="task_notification",
            data={},
            task_id="task-1",
            status="completed",
            output_file="",
            summary="Done",
            uuid="u6",
            session_id=VENDOR_ID,
            tool_use_id="tool-1",
        )
        yield AssistantMessage(
            [TextBlock("ok")],
            "claude-opus",
            session_id=VENDOR_ID,
            message_id="m1",
            user_message_uuid=prompt_id,
            usage={"input_tokens": 50, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30},
        )
        yield ResultMessage(
            "success",
            500,
            250,
            False,
            1,
            VENDOR_ID,
            stop_reason="end_turn",
            total_cost_usd=0.0125,
            result="ok",
            usage={
                "input_tokens": 50,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 30,
                "output_tokens": 15,
            },
            model_usage={"claude-opus": {"contextWindow": 200_000}},
            user_message_uuid=prompt_id,
        )

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID, preview_text=True)
    got = [event async for event in conversation.turn(Prompt("hi"))]
    assert ReasoningPreview("step") in got
    assert Compaction("Context compacted", tokens_before=90_000, tokens_after=12_000) in got
    assert SubagentActivity("task-1", "Explore", "started", "Inspect repo", "tool-1") in got
    assert SubagentActivity("task-1", "subagent", "progress", "Read: Reading files", "tool-1") in got
    assert SubagentActivity("task-1", "subagent", "completed", "Done", "tool-1") in got
    assert UsageUpdated(context_tokens=100) in got
    end = got[-1]
    assert isinstance(end, TurnEnd)
    assert end.stop_reason == "end_turn"
    assert end.telemetry is not None
    assert end.telemetry.cost_usd is None
    assert end.telemetry.cost_total_usd == pytest.approx(0.0125)
    assert end.telemetry.cache_creation_input_tokens == 30


async def test_claude_error_result_preserves_stop_reason_and_ignores_unattributed_task_events():
    from claude_agent_sdk import TaskStartedMessage

    from zettcode.harness import SubagentActivity

    client = AsyncMock()
    prompt_id = None

    async def query(messages):
        nonlocal prompt_id
        prompt_id = [msg async for msg in messages][0]["uuid"]

    async def events():
        assert prompt_id is not None
        # Arrives before prompt attribution on the connection: must not leak into this turn.
        yield TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="bg-1",
            description="Unrelated background task",
            uuid="u0",
            session_id=VENDOR_ID,
            tool_use_id="foreign-tool",
            task_type="Explore",
        )
        yield ResultMessage(
            "error_max_turns",
            500,
            250,
            True,
            3,
            VENDOR_ID,
            stop_reason="max_turns",
            result="hit turn limit",
            user_message_uuid=prompt_id,
        )

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID)
    got = [event async for event in conversation.turn(Prompt("hi"))]
    assert not any(isinstance(e, SubagentActivity) for e in got)
    assert got[-1] == TurnEnd(
        error="hit turn limit",
        error_kind="unknown",
        conversation_closed=False,
        stop_reason="max_turns",
    )


async def test_claude_rejects_foreign_task_after_bound_and_accepts_pure_compact_without_preview():
    from claude_agent_sdk import TaskStartedMessage

    from zettcode.harness import Compaction, SubagentActivity

    client = AsyncMock()
    prompt_id = None

    async def query(messages):
        nonlocal prompt_id
        prompt_id = [msg async for msg in messages][0]["uuid"]

    async def events():
        assert prompt_id is not None
        # Pure /compact boundary with preview_text=False before any AssistantMessage must be accepted.
        yield SystemMessage(
            subtype="compact_boundary",
            data={"session_id": VENDOR_ID, "compact_metadata": {"pre_tokens": 50_000, "post_tokens": 8_000}},
        )
        yield AssistantMessage(
            [TextBlock("hi")],
            "claude-opus",
            session_id=VENDOR_ID,
            message_id="m1",
            user_message_uuid=prompt_id,
        )
        # Foreign task with unknown tool_use_id arriving AFTER bound AssistantMessage must still be rejected.
        yield TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="bg-foreign",
            description="Foreign task",
            uuid="u2",
            session_id=VENDOR_ID,
            tool_use_id="unknown-tool-id",
            task_type="Explore",
        )
        yield ResultMessage("success", 100, 50, False, 1, VENDOR_ID, result="hi", user_message_uuid=prompt_id)

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID, preview_text=False)
    got = [event async for event in conversation.turn(Prompt("/compact"))]
    assert Compaction("Context compacted", tokens_before=50_000, tokens_after=8_000) in got
    assert not any(isinstance(e, SubagentActivity) for e in got)


async def test_claude_attribution_unlinked_tasks_early_tool_task_and_unrelated_compaction():
    from claude_agent_sdk import TaskNotificationMessage, TaskProgressMessage, TaskStartedMessage

    from zettcode.harness import Compaction, SubagentActivity, ToolCall

    client = AsyncMock()
    prompt_id = None

    async def query(messages):
        nonlocal prompt_id
        prompt_id = [msg async for msg in messages][0]["uuid"]

    async def events():
        assert prompt_id is not None
        # 1. Background/foreign turn compaction BEFORE an unrelated AssistantMessage -> must be dropped.
        yield SystemMessage(
            subtype="compact_boundary",
            data={"session_id": VENDOR_ID, "compact_metadata": {"pre_tokens": 99_000, "post_tokens": 11_000}},
        )
        yield AssistantMessage(
            [TextBlock("foreign")],
            "claude-opus",
            session_id=VENDOR_ID,
            message_id="m0",
            user_message_uuid="other-prompt",
        )
        # 2. Compaction AFTER unrelated AssistantMessage -> must also be dropped.
        yield SystemMessage(
            subtype="compact_boundary",
            data={"session_id": VENDOR_ID, "compact_metadata": {"pre_tokens": 88_000, "post_tokens": 9_000}},
        )
        yield ResultMessage("success", 50, 20, False, 1, VENDOR_ID, result="foreign", user_message_uuid="other-prompt")
        # 3. Legitimate TaskStarted arriving slightly before the typed AssistantMessage ToolUseBlock -> buffered & flushed.
        yield TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="early-task",
            description="Started early",
            uuid="u-early",
            session_id=VENDOR_ID,
            tool_use_id="call-early",
            task_type="Explore",
        )
        yield AssistantMessage(
            [ToolUseBlock("call-early", "Agent", {"prompt": "inspect"})],
            "claude-opus",
            session_id=VENDOR_ID,
            message_id="m1",
            user_message_uuid=prompt_id,
        )
        # 4. Foreign/background task progress/notification without tool_use_id arriving AFTER bound AssistantMessage
        #    must be rejected because its task_id was never started in this turn.
        yield TaskProgressMessage(
            subtype="task_progress",
            data={},
            task_id="old-bg-task",
            description="Stale background progress",
            usage={"total_tokens": 1, "tool_uses": 1, "duration_ms": 1},
            uuid="u-stale-p",
            session_id=VENDOR_ID,
            tool_use_id=None,
            last_tool_name="Read",
        )
        yield TaskNotificationMessage(
            subtype="task_notification",
            data={},
            task_id="old-bg-task",
            status="completed",
            output_file="",
            summary="Stale done",
            uuid="u-stale-n",
            session_id=VENDOR_ID,
            tool_use_id=None,
        )
        # 5. Unlinked task started during our bound turn -> its subsequent progress & completion ARE delivered.
        yield TaskStartedMessage(
            subtype="task_started",
            data={},
            task_id="our-unlinked",
            description="Bound standalone task",
            uuid="u-unlinked-s",
            session_id=VENDOR_ID,
            tool_use_id=None,
            task_type="Worker",
        )
        yield TaskNotificationMessage(
            subtype="task_notification",
            data={},
            task_id="our-unlinked",
            status="completed",
            output_file="",
            summary="Finished standalone",
            uuid="u-unlinked-n",
            session_id=VENDOR_ID,
            tool_use_id=None,
        )
        yield ResultMessage("success", 100, 50, False, 1, VENDOR_ID, result="ok", user_message_uuid=prompt_id)

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID, preview_text=False)
    got = [event async for event in conversation.turn(Prompt("hi"))]
    assert not any(isinstance(e, Compaction) for e in got)
    tool_idx = next(i for i, e in enumerate(got) if isinstance(e, ToolCall) and e.call_id == "call-early")
    sub_events = [(i, e) for i, e in enumerate(got) if isinstance(e, SubagentActivity)]
    # Early task flushed right after its ToolCall; old-bg-task rejected; our-unlinked started & completed.
    assert [e for _, e in sub_events] == [
        SubagentActivity("early-task", "Explore", "started", "Started early", "call-early"),
        SubagentActivity("our-unlinked", "Worker", "started", "Bound standalone task", None),
        SubagentActivity("our-unlinked", "subagent", "completed", "Finished standalone", None),
    ]
    assert sub_events[0][0] > tool_idx


async def test_claude_pure_compact_without_assistant_message_flushes_at_result():
    from zettcode.harness import Compaction

    client = AsyncMock()
    prompt_id = None

    async def query(messages):
        nonlocal prompt_id
        prompt_id = [msg async for msg in messages][0]["uuid"]

    async def events():
        assert prompt_id is not None
        yield SystemMessage(
            subtype="compact_boundary",
            data={"session_id": VENDOR_ID, "compact_metadata": {"pre_tokens": 60_000, "post_tokens": 7_000}},
        )
        yield ResultMessage("success", 100, 50, False, 1, VENDOR_ID, result="", user_message_uuid=prompt_id)

    client.query = query
    client.receive_messages = events
    conversation = harness_claude.ClaudeConversation(client, VENDOR_ID, preview_text=False)
    got = [event async for event in conversation.turn(Prompt("/compact"))]
    assert [e for e in got if isinstance(e, Compaction)] == [
        Compaction("Context compacted", tokens_before=60_000, tokens_after=7_000)
    ]
