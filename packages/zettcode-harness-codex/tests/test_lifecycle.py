"""Exercise the actual adapter against a fake subprocess speaking the pinned SDK protocol."""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from zettcode.harness import (
    ApprovalDecision,
    AssistantText,
    HarnessUnavailable,
    Image,
    OpenOptions,
    Prompt,
    Tool,
    ToolCall,
    ToolOutcome,
    ToolResult,
    TurnEnd,
    TurnTelemetry,
)
from zettcode.harness_codex.lifecycle import CodexHarness


class _FakeServerHarness(CodexHarness):
    def __init__(self, mode: str) -> None:
        self.mode = mode

    def _client(self, workspace, mcp_override="mcp_servers={}"):
        # Exercise the real client construction and alter only the fake executable.
        client = super()._client(workspace, mcp_override)
        assert client.config.codex_bin is None
        assert set(client.config.config_overrides) >= {
            'sandbox_mode="read-only"',
            'approval_policy="never"',
            "features.hooks=false",
            "features.plugins=false",
            mcp_override,
        }
        client.config = replace(
            client.config,
            launch_args_override=(
                sys.executable,
                "-u",
                str(Path(__file__).with_name("_fake_codex_server.py")),
                self.mode,
                str(workspace),
                mcp_override,
            ),
        )
        self.client = client
        return client


@pytest.fixture
def opening(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for name in (
        "CODEX_EXEC_SERVER_URL",
        "CODEX_EXEC_SERVER_URLS",
        "CODEX_EXEC_SERVER_NOISE_REGISTRY_URL",
        "CODEX_EXEC_SERVER_NOISE_ENVIRONMENT_ID",
        "CODEX_EXEC_SERVER_NOISE_AUTH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    return OpenOptions("host-session", tmp_path, "opening-model", "extra instructions", vendor_managed_tools=True)


class _Clock:
    """A monotonic clock that advances one fixed step per notification the reader stamps."""

    def __init__(self, step: float = 0.25) -> None:
        self.now = 0.0
        self.step = step

    def monotonic(self) -> float:
        self.now += self.step
        return self.now


@pytest.fixture
def fake_clock(monkeypatch):
    from zettcode.harness_codex import _client

    clock = _Clock()
    monkeypatch.setattr(_client, "time", clock)
    return clock


async def test_effort_uses_selected_model_catalog_and_exact_same_thread_ack(opening):
    adapter = _FakeServerHarness("effort-probe")
    assert [option.id for option in (await adapter.effort_options(opening)).options] == ["low", "high"]
    other = replace(opening, model="other-model")
    assert [option.id for option in (await adapter.effort_options(other)).options] == ["max"]
    with pytest.raises(HarnessUnavailable, match="does not offer"):
        await adapter.effort_options(replace(opening, effort="max"))
    first = replace(opening, effort="low")
    assert (await adapter.effort_options(first)).current == "low"
    async with _FakeServerHarness("effort-initial").open(first) as conversation:
        assert conversation.confirmed_effort == "low"
        handle = conversation.resume_handle
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd(
            "mock answer",
            telemetry=TurnTelemetry("opening-model", conversation.confirmed_effort),
            stop_reason="completed",
        )
    resumed = replace(opening, resuming=True, has_turns=True, resume_handle=handle, effort="high")
    with pytest.raises(HarnessUnavailable, match="did not confirm"):
        await _FakeServerHarness("effort-coerced").effort_options(resumed)
    alternate = _FakeServerHarness("effort-alternate")
    with pytest.raises(HarnessUnavailable, match="does not offer reasoning effort 'high'"):
        await alternate.effort_options(resumed)
    adapter = _FakeServerHarness("effort-resume")
    assert (await adapter.effort_options(resumed)).current == "high"
    async with adapter.open(resumed) as conversation:
        assert conversation.resume_handle == handle and conversation.confirmed_effort == "high"
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd(
            "mock answer",
            telemetry=TurnTelemetry("opening-model", conversation.confirmed_effort),
            stop_reason="completed",
        )

    question = AsyncMock(return_value=((0,),))
    plan = replace(resumed, collaboration_mode="plan", request_question=question)
    adapter = _FakeServerHarness("plan-effort-resume")
    async with adapter.open(plan) as conversation:
        assert conversation.resume_handle == handle and conversation.confirmed_effort == "high"
        assert conversation.confirmed_model == "opening-model"

        async def read_turn():
            return [event async for event in conversation.turn(Prompt("mock prompt"))]

        try:
            end = (await asyncio.wait_for(read_turn(), 10))[-1]
        except asyncio.TimeoutError:
            pytest.fail(
                "Resumed Plan turn did not finish after the question: "
                f"callback awaits={question.await_count}, protocol error={adapter.client.protocol_error.is_set()}"
            )
        assert end == TurnEnd(
            "mock answer",
            # The first resumed snapshot includes spend but does not establish fresh context occupancy.
            telemetry=TurnTelemetry(
                "opening-model",
                "high",
                input_tokens=600,
                cached_input_tokens=0,
                output_tokens=100,
                thread_totals=True,
                reasoning_output_tokens=0,
            ),
            stop_reason="completed",
        )
    question.assert_awaited_once()


@pytest.mark.parametrize("source", ["environment", "file", "tilde-home", "empty-home", "non-utf8-codex-home"])
async def test_rejects_external_executor_before_launch(opening, source, monkeypatch):
    message = "built-in local executor"
    if source == "environment":
        monkeypatch.setenv("CODEX_EXEC_SERVER_URL", "http://127.0.0.1:1")
    elif source == "tilde-home":
        monkeypatch.setenv("CODEX_HOME", f"~/{opening.workspace.name}")
        message = "expanded path for CODEX_HOME"
    elif source == "empty-home":
        if sys.platform == "win32":
            pytest.skip("HOME is a POSIX home override")
        monkeypatch.setenv("HOME", "")
        monkeypatch.delenv("CODEX_HOME")
        message = "Set an absolute HOME"
    elif source == "non-utf8-codex-home":
        if sys.platform == "win32":
            pytest.skip("surrogate escapes represent non-UTF-8 POSIX environment bytes")
        monkeypatch.setenv("CODEX_HOME", f"{opening.workspace}/bad-\udcff")
        message = "Could not verify the Codex local executor"
    else:
        (opening.workspace / "environments.toml").touch()
    harness = CodexHarness()
    factory = Mock()
    monkeypatch.setattr(harness, "_client", factory)
    with pytest.raises(HarnessUnavailable, match=message):
        async with harness.open(opening):
            pytest.fail("unexpectedly opened a conversation")
    factory.assert_not_called()


pytestmark = pytest.mark.usefixtures("reap_fake_server_on_eof")
requires_workspace_write = pytest.mark.skipif(os.name != "posix", reason="Codex workspace-write requires POSIX")


@pytest.mark.parametrize("mode", ["start", "resume", "refusals", "mcp-start", "mcp-resume"])
async def test_lifecycle_uses_exact_policy_and_correlated_turns(opening, mode):
    async def exercise():
        options = (
            replace(opening, resuming=True, resume_handle="vendor-thread", has_turns=True)
            if mode in ("resume", "mcp-resume")
            else opening
        )
        harness = _FakeServerHarness(mode)
        async with harness.open(options) as conversation:
            assert conversation.resume_handle == "vendor-thread"
            for _ in range(2):
                events = []
                async for event in conversation.turn(Prompt("mock prompt")):
                    events.append(event)
                    if isinstance(event, AssistantText) and mode == "resume":
                        await asyncio.gather(conversation.interrupt(), conversation.interrupt())
                interrupted = mode == "resume"
                telemetry = None if interrupted else TurnTelemetry("opening-model")
                assert events == [
                    AssistantText("mock answer"),
                    TurnEnd(
                        "mock answer",
                        interrupted=interrupted,
                        telemetry=telemetry,
                        stop_reason="interrupted" if interrupted else "completed",
                    ),
                ]

    await asyncio.wait_for(exercise(), 10)


async def test_telemetry_uses_callback_for_the_exact_turn_and_keeps_totals_separate(opening):
    async with _FakeServerHarness("telemetry").open(opening) as conversation:
        assert conversation.confirmed_model == "opening-model"
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end.telemetry == TurnTelemetry(
            "opening-model",
            context_tokens=100,
            context_window=1000,
            input_tokens=600,
            cached_input_tokens=0,
            output_tokens=100,
            thread_totals=True,
            reasoning_output_tokens=0,
        )
        # Codex can attach the same occupied context to a new turn when the backend sent no usage.
        repeated = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert repeated.telemetry == replace(end.telemetry, context_tokens=None, context_window=None)


async def test_telemetry_measures_streamed_generation_time_not_turn_wall_time(opening, fake_clock):
    async with _FakeServerHarness("telemetry-timed").open(opening) as conversation:
        events = [event async for event in conversation.turn(Prompt("mock prompt"))]
        assert "".join(event.text for event in events if isinstance(event, AssistantText)) == "mock answer"
        end = events[-1]
        assert isinstance(end, TurnEnd) and end.text == "mock answer"
        telemetry = end.telemetry
        assert telemetry is not None
        assert (telemetry.model, telemetry.input_tokens, telemetry.cached_input_tokens, telemetry.output_tokens) == (
            "opening-model",
            600,
            0,
            100,
        )
        assert telemetry.thread_totals is True
        # Codex reports no model-call count. Each of the three streaming items spans two deltas one fake-clock
        # step (0.25 s) apart, so the window is 0.75 s: streamed receipt time, never the 60 s turn wall time.
        assert telemetry.requests is None
        assert telemetry.generation_seconds == 0.75


async def test_telemetry_keeps_the_turn_generation_window_across_a_model_reroute(opening, fake_clock):
    async with _FakeServerHarness("telemetry-rerouted").open(opening) as conversation:
        events = [event async for event in conversation.turn(Prompt("mock prompt"))]
        assert "".join(event.text for event in events if isinstance(event, AssistantText)) == "mock preanswer"
        end = events[-1]
        assert isinstance(end, TurnEnd) and end.text == "mock preanswer"
        telemetry = end.telemetry
        assert telemetry is not None
        assert telemetry.model == "rerouted-model" and telemetry.effort is None
        assert telemetry.context_tokens is None and telemetry.context_window is None
        assert (telemetry.input_tokens, telemetry.cached_input_tokens, telemetry.output_tokens) == (600, 0, 100)
        assert telemetry.thread_totals is True and telemetry.requests is None
        # The thread token totals still cover the whole turn, so the output delta spans both models and the
        # generation window keeps the pre-reroute streamed span instead of resetting it.
        assert telemetry.generation_seconds == 1.25


def test_generation_window_unions_overlapping_delta_spans_and_ignores_single_deltas():
    from zettcode.harness_codex.lifecycle import _GenerationWindow

    window = _GenerationWindow()
    window.delta(("agent", "message"), 1.0)
    window.delta(("reasoning", "item", "summary", 0), 1.2)
    window.delta(("agent", "message"), 1.5)
    window.delta(("reasoning", "item", "summary", 0), 1.7)
    assert window.seconds() == pytest.approx(0.7)
    single = _GenerationWindow()
    single.delta(("agent", "message"), 4.0)
    assert single.seconds() is None
    same_instant = _GenerationWindow()
    same_instant.delta(("agent", "message"), 2.0)
    same_instant.delta(("agent", "message"), 2.0)
    assert same_instant.seconds() is None


async def test_resumed_thread_uses_first_snapshot_as_baseline_not_fresh_context(opening):
    options = replace(opening, resuming=True, has_turns=True, resume_handle="vendor-thread")
    async with _FakeServerHarness("telemetry-resume").open(options) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))][-1].telemetry
        assert first.context_tokens is None and first.context_window is None
        assert first.input_tokens == 600
        spending_only = [event async for event in conversation.turn(Prompt("mock prompt"))][-1].telemetry
        assert spending_only.context_tokens is None and spending_only.context_window is None
        assert spending_only.input_tokens == 700 and spending_only.cached_input_tokens == 25
        subsequent = [event async for event in conversation.turn(Prompt("mock prompt"))][-1].telemetry
        assert (subsequent.context_tokens, subsequent.context_window) == (130, 1000)
        assert subsequent.cached_input_tokens == 40


async def test_failed_overflow_invalidates_an_existing_thread_snapshot(opening):
    async with _FakeServerHarness("telemetry-overflow").open(opening) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert first.telemetry.input_tokens == 1200
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd(
            error="overflow",
            error_kind="quota",
            conversation_closed=False,
            telemetry=TurnTelemetry(thread_totals=True),
            stop_reason="failed",
        )


@pytest.mark.parametrize(
    "mode, kind",
    [
        ("missing", "configuration"),
        ("wrong-id", "connection"),
        ("network", "permission"),
        ("approval-policy", "permission"),
        ("mcp-missing", "permission"),
        ("mcp-malformed", "permission"),
        ("mcp-unsafe-name", "permission"),
        ("mcp-still-enabled", "permission"),
        ("mcp-unexpected", "permission"),
        ("managed-feature", "permission"),
        ("managed-missing", "permission"),
    ],
)
async def test_open_fails_closed_without_fallback(opening, mode, kind):
    async def exercise():
        options = (
            replace(opening, resuming=True, resume_handle="vendor-thread")
            if mode in ("missing", "wrong-id")
            else opening
        )
        with pytest.raises(HarnessUnavailable) as error:
            async with _FakeServerHarness(mode).open(options):
                pytest.fail("unexpectedly opened a conversation")
        assert error.value.kind == kind

    await asyncio.wait_for(exercise(), 10)


@pytest.mark.parametrize(
    "mode",
    [
        "account/chatgptAuthTokens/refresh",
        "attestation/generate",
        "future/requestApproval",
        "malformed-request",
        "malformed-error",
        "idle-unsupported",
        "wrong-thread",
        "wrong-turn",
        "utf8",
        "eof",
    ],
)
async def test_invalid_requests_or_stream_poison_connection_without_success(opening, mode):
    async def exercise():
        harness = _FakeServerHarness(mode)
        async with harness.open(opening) as conversation:
            if mode == "idle-unsupported":
                proc = harness.client._proc
                (opening.workspace / "send-request").touch()
                assert await asyncio.to_thread(proc.wait, 5) == 0  # No turn or open() exit needed to reap.
            with pytest.raises(HarnessUnavailable) as error:
                async for event in conversation.turn(Prompt("mock prompt")):
                    assert not isinstance(event, TurnEnd)
            assert error.value.kind == "connection"
            with pytest.raises(HarnessUnavailable, match="closed"):
                await anext(conversation.turn(Prompt("mock prompt")))

    await asyncio.wait_for(exercise(), 10)


async def test_future_vendor_versions_unknown_notifications_and_additive_fields(opening):
    async def exercise():
        async with _FakeServerHarness("future-additive").open(opening) as conversation:
            assert [event async for event in conversation.turn(Prompt("mock prompt"))] == [
                AssistantText("mock answer"),
                TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
            ]

    await asyncio.wait_for(exercise(), 10)


@pytest.mark.parametrize("mode", ["failed", "turn-error"])
async def test_failed_turn_is_terminal_and_does_not_reuse_connection(opening, mode):
    async def exercise():
        async with _FakeServerHarness(mode).open(opening) as conversation:
            events = [event async for event in conversation.turn(Prompt("mock prompt"))]
            assert events == [
                AssistantText("mock answer"),
                TurnEnd(
                    error="synthetic failure" if mode == "turn-error" else "Codex reported a failed turn",
                    error_kind="unknown",
                    conversation_closed=True,
                    stop_reason="completed" if mode == "turn-error" else "failed",
                ),
            ]
            with pytest.raises(HarnessUnavailable, match="closed"):
                await anext(conversation.turn(Prompt("mock prompt")))

    await asyncio.wait_for(exercise(), 10)


@pytest.mark.parametrize(
    ("mode", "expected_error", "expected_kind", "closed"),
    [
        ("failed-rate-limit", "Rate limit exceeded; retry in 5s", "rate_limit", False),
        ("failed-bad-request", "Invalid request payload", "configuration", False),
        ("failed-stream-429", "Too many requests\nretry soon", "rate_limit", False),
        ("failed-empty-message", "Codex reported a failed turn", "permission", False),
        ("failed-auth", "Invalid API key", "authentication", True),
        ("failed-connection", "Upstream connection reset", "connection", True),
    ],
)
async def test_failed_turn_surfaces_sanitized_error_kind_and_reuses_connection_when_safe(
    opening, mode, expected_error, expected_kind, closed
):
    async def exercise():
        async with _FakeServerHarness(mode).open(opening) as conversation:
            events = [event async for event in conversation.turn(Prompt("mock prompt"))]
            assert events[-1] == TurnEnd(
                error=expected_error,
                error_kind=expected_kind,
                conversation_closed=closed,
                stop_reason="failed",
            )
            if closed:
                with pytest.raises(HarnessUnavailable, match="closed"):
                    await anext(conversation.turn(Prompt("mock prompt")))
            elif mode != "failed-empty-message":
                next_events = [event async for event in conversation.turn(Prompt("mock prompt"))]
                assert next_events == [
                    AssistantText("mock answer"),
                    TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
                ]

    await asyncio.wait_for(exercise(), 10)


def test_classify_turn_error_and_sanitize_error_message_cover_variants():
    from openai_codex.generated.v2_all import (
        ActiveTurnNotSteerable,
        ActiveTurnNotSteerableCodexErrorInfo,
        CodexErrorInfo,
        CodexErrorInfoValue,
        HttpConnectionFailed,
        HttpConnectionFailedCodexErrorInfo,
        NonSteerableTurnKind,
        ResponseStreamConnectionFailed,
        ResponseStreamConnectionFailedCodexErrorInfo,
        ResponseTooManyFailedAttempts,
        ResponseTooManyFailedAttemptsCodexErrorInfo,
        TurnError,
    )

    from zettcode.harness_codex.lifecycle import _classify_turn_error, _sanitize_error_message

    assert _classify_turn_error(None) == ("unknown", True)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.unauthorized)) == ("authentication", True)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.server_overloaded)) == ("rate_limit", False)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.flex_unavailable)) == ("rate_limit", False)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.usage_limit_exceeded)) == ("quota", False)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.context_window_exceeded)) == ("quota", False)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.model_not_found)) == ("configuration", False)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.thread_rollback_failed)) == ("configuration", True)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.internal_server_error)) == ("connection", True)
    assert _classify_turn_error(CodexErrorInfo(CodexErrorInfoValue.other)) == ("unknown", True)
    assert _classify_turn_error(CodexErrorInfo("inferenceHookDenied")) == ("permission", False)
    assert _classify_turn_error(
        CodexErrorInfo(
            ActiveTurnNotSteerableCodexErrorInfo(
                activeTurnNotSteerable=ActiveTurnNotSteerable(turnKind=NonSteerableTurnKind.review)
            )
        )
    ) == ("configuration", False)
    assert _classify_turn_error(
        CodexErrorInfo(
            HttpConnectionFailedCodexErrorInfo(httpConnectionFailed=HttpConnectionFailed(httpStatusCode=401))
        )
    ) == ("authentication", True)
    assert _classify_turn_error(
        CodexErrorInfo(
            ResponseStreamConnectionFailedCodexErrorInfo(
                responseStreamConnectionFailed=ResponseStreamConnectionFailed(httpStatusCode=None)
            )
        )
    ) == ("connection", True)
    assert _classify_turn_error(
        CodexErrorInfo(
            ResponseTooManyFailedAttemptsCodexErrorInfo(
                responseTooManyFailedAttempts=ResponseTooManyFailedAttempts(httpStatusCode=502)
            )
        )
    ) == ("connection", True)
    assert _classify_turn_error(CodexErrorInfo({"unknownFutureVariant": {"x": 1}})) == ("unknown", True)

    assert _sanitize_error_message(None) is None
    assert _sanitize_error_message(TurnError(message="  \x1b[31m\x00\x1b[0m  ")) is None
    assert _sanitize_error_message(TurnError(message="\x1b[31mhello\x1b[0m\r\nworld\x07")) == "hello\nworld"
    long_msg = _sanitize_error_message(TurnError(message="a" * 3000))
    assert long_msg is not None and len(long_msg) == 2048 and long_msg.endswith("...")


async def test_completed_items_supply_missing_text_without_repeating_deltas(opening):
    async def exercise():
        async with _FakeServerHarness("item-text").open(opening) as conversation:
            assert [event async for event in conversation.turn(Prompt("mock prompt"))] == [
                AssistantText("mock answer"),
                AssistantText("second message"),
                TurnEnd("mock answersecond message", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
            ]

    await asyncio.wait_for(exercise(), 10)


@pytest.mark.parametrize("mode", ["command-items", "command-failed-turn", "tools-commands"])
async def test_native_command_items_are_observed_once_without_dispatch(opening, mode):
    callback = AsyncMock(return_value=ToolResult("accepted"))
    if mode == "tools-commands":
        tools = tuple(Tool(name, "test", {}, callback) for name in ("list_sessions", "list_groups", "send_message"))
        opening = replace(opening, tools=tools)

    async def exercise():
        async with _FakeServerHarness(mode).open(opening) as conversation:
            return [event async for event in conversation.turn(Prompt("mock prompt"))]

    events = await asyncio.wait_for(exercise(), 10)
    prefix = "codex:commandExecution:"
    args = {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve() / "subdir")}

    def call(item_id):
        return ToolCall(prefix + item_id, "commandExecution", args)

    expected = [AssistantText("mock answer")]
    if mode == "tools-commands":
        host_args = {"to": "@peer", "message": "nonce"}
        callback.assert_awaited_once_with(host_args)
        host_id = "codex:host:" + prefix + "call-1"
        # Host events are drained independently of the queued notifications.
        host_events = [
            event for event in events if isinstance(event, (ToolCall, ToolOutcome)) and event.call_id == host_id
        ]
        assert host_events == [ToolCall(host_id, "send_message", host_args), ToolOutcome(host_id, "accepted")]
        events = [event for event in events if event not in host_events]
    else:
        callback.assert_not_awaited()
    expected.extend(
        [
            call("call-1"),
            call("late"),
            ToolOutcome(prefix + "call-1", "  sample\n"),
            call("failed"),
            ToolOutcome(prefix + "failed", "oops\n", error=True),
            call("declined"),
            ToolOutcome(prefix + "declined", "Codex command declined.", error=True),
            call("running"),
            ToolOutcome(prefix + "late", "Codex command failed.", error=True),
            call("quiet"),
            ToolOutcome(prefix + "quiet", None),
            call("nonzero"),
            ToolOutcome(prefix + "nonzero", "Codex command completed (exit code 9).", error=True),
        ]
    )
    if mode == "command-failed-turn":
        expected.append(
            TurnEnd(
                error="Codex reported a failed turn",
                error_kind="unknown",
                conversation_closed=True,
                stop_reason="failed",
            )
        )
    else:
        expected.append(TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"))
    assert events == expected


async def _turn_events(mode, opening):
    async def exercise():
        async with _FakeServerHarness(mode).open(opening) as conversation:
            return [event async for event in conversation.turn(Prompt("mock prompt"))]

    return await asyncio.wait_for(exercise(), 10)


async def test_raw_exec_command_only_projects_one_call_and_outcome(opening):
    events = await _turn_events("exec-command", opening)
    call_id = "codex:commandExecution:call-1"
    assert events == [
        AssistantText("mock answer"),
        ToolCall(call_id, "commandExecution", {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())}),
        ToolOutcome(
            call_id,
            "Chunk ID: 1\nWall time: 0.0 seconds\nProcess exited with code 0\n"
            "Original token count: 1\nOutput:\nsample\n",
        ),
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
    ]


async def test_raw_exec_command_preserves_output_and_exit_status(opening):
    events = await _turn_events("exec-command-output", opening)
    call_id = "codex:commandExecution:call-1"
    assert events[1] == ToolCall(
        call_id,
        "commandExecution",
        {"command": "printf sample", "cwd": str(opening.workspace.resolve() / "subdir")},
    )
    assert events[2] == ToolOutcome(
        call_id,
        "Chunk ID: abc\nWall time: 0.05 seconds\nProcess exited with code 7\nFinal output:\nsample\n",
        error=True,
    )
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_sandbox_refusal_is_a_failed_row(opening):
    events = await _turn_events("exec-command-refused", opening)
    call_id = "codex:commandExecution:call-1"
    assert events[1] == ToolCall(
        call_id, "commandExecution", {"command": "cat /root/secret", "cwd": str(opening.workspace.resolve())}
    )
    assert events[2] == ToolOutcome(
        call_id,
        "Chunk ID: abc\nWall time: 0.0 seconds\nProcess exited with code 1\n"
        "Original token count: 9\nOutput:\ncat: /root/secret: Operation not permitted\n",
        error=True,
    )
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_abort_without_exit_code_is_a_failed_row(opening):
    events = await _turn_events("exec-command-aborted", opening)
    call_id = "codex:commandExecution:call-1"
    assert events[2] == ToolOutcome(call_id, "Wall time: 5.5 seconds\naborted by user", error=True)
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_exit_lookalikes_never_raise(opening):
    events = await _turn_events("exec-command-long-number", opening)
    outcomes = [event for event in events if isinstance(event, ToolOutcome)]
    assert [outcome.call_id for outcome in outcomes] == [
        "codex:commandExecution:call-1",
        "codex:commandExecution:call-2",
    ]
    assert outcomes[0].error is False  # The header says 0; the long lookalike is stdout.
    assert outcomes[1].error is True  # A long nonzero header still classifies without int().
    assert "Exit code: " + "9" * 5000 in (outcomes[0].text or "")
    assert "Process exited with code " + "9" * 5000 in (outcomes[1].text or "")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_windows_exit_code_is_a_failed_row(opening):
    events = await _turn_events("exec-command-windows-exit", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is True
    assert "Process exited with code -1073741819" in (outcome.text or "")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_negative_zero_exit_is_success(opening):
    events = await _turn_events("exec-command-negative-zero", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_stdout_exit_lookalike_is_not_a_failure(opening):
    events = await _turn_events("exec-command-stdout-lookalike", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert "Exit code: 1" in (outcome.text or "")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_bare_stdout_is_not_a_status_header(opening):
    events = await _turn_events("exec-command-bare-stdout", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert (outcome.text or "").startswith("Process exited with code 1\nthis is stdout")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_output_before_call_is_buffered_by_exact_id(opening):
    events = await _turn_events("exec-command-output-before-call", opening)
    call_id = "codex:commandExecution:call-1"
    assert [type(event) for event in events] == [AssistantText, ToolCall, ToolOutcome, TurnEnd]
    assert events[1] == ToolCall(
        call_id, "commandExecution", {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())}
    )
    assert events[2] == ToolOutcome(
        call_id,
        "Chunk ID: abc\nWall time: 0.0 seconds\nProcess exited with code 0\nOutput:\nsample\n",
    )


async def test_raw_and_native_exact_ids_are_deduped(opening):
    events = await _turn_events("exec-command-dedupe", opening)
    call_id = "codex:commandExecution:call-1"
    assert events == [
        AssistantText("mock answer"),
        ToolCall(call_id, "commandExecution", {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())}),
        ToolOutcome(call_id, "sample\n"),
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
    ]


async def test_native_then_raw_exact_id_does_not_duplicate(opening):
    events = await _turn_events("exec-command-dedupe-native-first", opening)
    call_id = "codex:commandExecution:call-1"
    assert events == [
        AssistantText("mock answer"),
        ToolCall(
            call_id,
            "commandExecution",
            {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve() / "subdir")},
        ),
        ToolOutcome(call_id, "sample\n"),
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
    ]


async def test_distinct_command_ids_keep_distinct_rows(opening):
    events = await _turn_events("exec-command-dedupe-alias", opening)
    model_id = "codex:commandExecution:model-call-1"
    vendor_id = "codex:commandExecution:vendor-call-1"
    assert events == [
        AssistantText("mock answer"),
        ToolCall(
            model_id,
            "commandExecution",
            {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())},
        ),
        ToolCall(
            vendor_id,
            "commandExecution",
            {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve() / "subdir")},
        ),
        ToolOutcome(vendor_id, "sample\n"),
        ToolOutcome(
            model_id,
            "Chunk ID: 1\nWall time: 0.0 seconds\nProcess exited with code 0\n"
            "Original token count: 1\nOutput:\nsample\n",
        ),
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
    ]


async def test_exact_ids_never_cross_between_same_command_calls(opening):
    # Reviewer regression: raw A, native B, raw B must never attach B's failure to A.
    events = await _turn_events("exec-command-reviewer", opening)
    a_id = "codex:commandExecution:call-A"
    b_id = "codex:commandExecution:call-B"
    calls = [event for event in events if isinstance(event, ToolCall)]
    outcomes = {event.call_id: event for event in events if isinstance(event, ToolOutcome)}
    assert [call.call_id for call in calls] == [a_id, b_id]
    assert outcomes[a_id] == ToolOutcome(
        a_id,
        "Chunk ID: a\nWall time: 0.0 seconds\nProcess exited with code 0\nOriginal token count: 2\nOutput:\nA ok\n",
    )
    assert outcomes[b_id] == ToolOutcome(b_id, "B failed\n", error=True)
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_repeats_keep_distinct_rows(opening):
    events = await _turn_events("exec-command-repeated", opening)
    calls = [event for event in events if isinstance(event, ToolCall)]
    outcomes = [event for event in events if isinstance(event, ToolOutcome)]
    assert [call.call_id for call in calls] == [
        "codex:commandExecution:call-1",
        "codex:commandExecution:call-2",
    ]
    assert [outcome.call_id for outcome in outcomes] == [
        "codex:commandExecution:call-1",
        "codex:commandExecution:call-2",
    ]
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_rows_keep_assistant_text_order(opening):
    events = await _turn_events("exec-command-ordered", opening)
    call_id = "codex:commandExecution:call-1"
    assert [type(event) for event in events] == [AssistantText, ToolCall, ToolOutcome, AssistantText, TurnEnd]
    assert events[0] == AssistantText("mock answer")
    assert events[2] == ToolOutcome(
        call_id,
        "Chunk ID: 1\nWall time: 0.0 seconds\nProcess exited with code 0\nOutput:\nsample\n",
    )
    assert events[3] == AssistantText("after")
    assert events[-1] == TurnEnd("mock answerafter", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_raw_exec_call_before_interrupt_has_no_outcome(opening):
    async def exercise():
        async with _FakeServerHarness("exec-command-interrupt").open(opening) as conversation:
            events = []
            async for event in conversation.turn(Prompt("mock prompt")):
                events.append(event)
                if isinstance(event, AssistantText):
                    await conversation.interrupt()
            return events

    events = await asyncio.wait_for(exercise(), 10)
    assert events == [
        AssistantText("mock answer"),
        ToolCall(
            "codex:commandExecution:call-1",
            "commandExecution",
            {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())},
        ),
        TurnEnd("mock answer", interrupted=True, stop_reason="interrupted"),
    ]


async def test_raw_exec_rows_precede_a_failed_terminal(opening):
    events = await _turn_events("exec-command-failed-turn", opening)
    call_id = "codex:commandExecution:call-1"
    assert events[1:3] == [
        ToolCall(call_id, "commandExecution", {"command": "cat sample.txt", "cwd": str(opening.workspace.resolve())}),
        ToolOutcome(
            call_id,
            "Chunk ID: abc\nWall time: 0.0 seconds\nProcess exited with code 1\n"
            "Original token count: 1\nOutput:\noops\n",
            error=True,
        ),
    ]
    assert events[-1] == TurnEnd(
        error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True, stop_reason="failed"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"vendor_managed_tools": False},
        {"request_approval": Mock()},
        {"request_question": Mock()},
        {"tools": (Tool("test", "", {}, Mock()),)},
        {"resuming": True},
        {"has_turns": True},
        {"resume_handle": ""},
    ],
)
async def test_unsupported_options_fail_before_start(opening, changes, monkeypatch):
    harness = CodexHarness()
    factory = Mock()
    monkeypatch.setattr(harness, "_client", factory)
    with pytest.raises(HarnessUnavailable) as error:
        async with harness.open(replace(opening, **changes)):
            pytest.fail("unexpectedly opened a conversation")
    assert error.value.kind == "configuration"
    factory.assert_not_called()


@pytest.mark.parametrize("mode", ["tools-start", "tools-resume", "legacy-resume", "tools-terminal"])
async def test_daemon_tools_are_exactly_scoped_and_not_replayed(opening, mode):
    callback = AsyncMock(return_value=ToolResult("accepted"))
    tools = tuple(Tool(name, "test", {}, callback) for name in ("list_sessions", "list_groups", "send_message"))
    if mode.endswith("resume"):
        opening = replace(opening, resuming=True, has_turns=True, resume_handle="vendor-thread")
    if mode != "legacy-resume":
        opening = replace(opening, tools=tools)
    async with _FakeServerHarness(mode).open(opening) as conversation:
        assert conversation.resume_handle == "vendor-thread"
        events = [event async for event in conversation.turn(Prompt("mock prompt"))]
    if mode in ("legacy-resume", "tools-terminal"):
        callback.assert_not_awaited()
    else:
        args = {"to": "@peer", "message": "nonce"}
        callback.assert_awaited_once_with(args)
        assert [event for event in events if isinstance(event, (ToolCall, ToolOutcome))] == [
            ToolCall("call-1", "send_message", args),
            ToolOutcome("call-1", "accepted"),
        ]
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


async def test_malformed_tool_envelope_never_dispatches(opening):
    callback = AsyncMock(return_value=ToolResult("accepted"))
    tools = tuple(Tool(name, "test", {}, callback) for name in ("list_sessions", "list_groups", "send_message"))
    async with _FakeServerHarness("tools-malformed").open(replace(opening, tools=tools)) as conversation:
        with pytest.raises(HarnessUnavailable):
            _ = [event async for event in conversation.turn(Prompt("mock prompt"))]
    callback.assert_not_awaited()


async def test_interrupt_revokes_pending_host_tool(opening):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def callback(_args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    tools = tuple(Tool(name, "test", {}, callback) for name in ("list_sessions", "list_groups", "send_message"))
    async with _FakeServerHarness("tools-interrupt").open(replace(opening, tools=tools)) as conversation:

        async def read_turn():
            return [event async for event in conversation.turn(Prompt("mock prompt"))]

        turn = asyncio.create_task(read_turn())
        try:
            await asyncio.wait_for(started.wait(), 3)
            await asyncio.wait_for(conversation.interrupt(), 3)
            events = await asyncio.wait_for(turn, 3)
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        assert cancelled.is_set()
        assert any(isinstance(event, ToolCall) for event in events)
        assert not any(isinstance(event, ToolOutcome) for event in events)
        assert events[-1] == TurnEnd("mock answer", interrupted=True, stop_reason="interrupted")


@pytest.mark.skipif(os.name != "nt", reason="checks the production gate on Windows")
async def test_windows_workspace_write_is_refused_before_vendor_launch(opening, monkeypatch):
    callback = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    options = replace(opening, workspace_write=True, request_approval=callback)
    harness = CodexHarness()
    factory = Mock()
    monkeypatch.setattr(harness, "_client", factory)

    with pytest.raises(HarnessUnavailable, match="workspace-write requires the supported POSIX sandbox") as error:
        async with harness.open(options):
            pytest.fail("workspace-write must not start on Windows")

    assert error.value.kind == "configuration"
    factory.assert_not_called()
    callback.assert_not_awaited()


@requires_workspace_write
@pytest.mark.parametrize(
    ("case", "decision", "dispatch"),
    [
        ("accept", ApprovalDecision.ALLOW_ONCE, True),
        ("decline", ApprovalDecision.DENY, True),
        ("full", ApprovalDecision.FULL, True),
        ("network", ApprovalDecision.ALLOW_ONCE, True),
        ("network-deny", ApprovalDecision.DENY, True),
        ("network-invalid", ApprovalDecision.ALLOW_ONCE, False),
        ("additional-perms", ApprovalDecision.ALLOW_ONCE, True),
        ("additional-perms-deny", ApprovalDecision.DENY, True),
        ("additional-perms-invalid", ApprovalDecision.ALLOW_ONCE, False),
        ("network-and-perms", ApprovalDecision.ALLOW_ONCE, True),
        ("session", ApprovalDecision.ALLOW_ONCE, False),
        ("stale", ApprovalDecision.ALLOW_ONCE, False),
        ("scope", ApprovalDecision.ALLOW_ONCE, False),
        ("missing-item", ApprovalDecision.ALLOW_ONCE, False),
        ("file", ApprovalDecision.ALLOW_ONCE, False),
        ("permissions", ApprovalDecision.ALLOW_ONCE, False),
        ("extra-field", ApprovalDecision.ALLOW_ONCE, False),
    ],
)
async def test_workspace_write_reviews_only_one_literal_command(opening, case, decision, dispatch):
    callback = AsyncMock(return_value=decision)
    options = replace(opening, workspace_write=True, request_approval=callback)
    async with _FakeServerHarness(f"review-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    if dispatch:
        callback.assert_awaited_once()
        request = callback.await_args.args[0]
        assert request.request_id == "101" and request.session_id == "host-session"
        assert request.work_dir == str(opening.workspace)
        assert '"command": "/bin/echo nonce"' in request.details
        assert '"reason": "Isolated fixture"' in request.details
        if case in ("network", "network-deny"):
            assert "network" in request.action.lower()
            assert '"networkApprovalContext"' in request.details
            assert '"host": "localhost"' in request.details
            assert '"protocol": "https"' in request.details
        elif case in ("additional-perms", "additional-perms-deny"):
            assert "additional permissions" in request.action.lower()
            assert '"additionalPermissions"' in request.details
            assert '"/tmp/out"' in request.details
        elif case == "network-and-perms":
            assert "network" in request.action.lower() and "additional permissions" in request.action.lower()
            assert '"api.example.com"' in request.details
            assert '"additionalPermissions"' in request.details
    else:
        callback.assert_not_awaited()


@requires_workspace_write
@pytest.mark.parametrize("case", ["network-deny", "additional-perms-deny"])
async def test_network_and_additional_permissions_fail_closed_without_presenter(opening, case):
    options = replace(opening, workspace_write=True)
    async with _FakeServerHarness(f"review-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


@requires_workspace_write
@pytest.mark.parametrize(
    ("case", "decision", "dispatch"),
    [
        ("file-accept", ApprovalDecision.ALLOW_ONCE, True),
        ("file-decline", ApprovalDecision.DENY, True),
        ("file-grant-root", ApprovalDecision.ALLOW_ONCE, True),
        ("file-patch-updated", ApprovalDecision.ALLOW_ONCE, True),
        ("file-extra-field", ApprovalDecision.ALLOW_ONCE, False),
    ],
)
async def test_file_change_approval_prompts_operator_with_diff_details(opening, case, decision, dispatch):
    callback = AsyncMock(return_value=decision)
    options = replace(opening, workspace_write=True, request_approval=callback)
    async with _FakeServerHarness(f"review-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    if dispatch:
        callback.assert_awaited_once()
        request = callback.await_args.args[0]
        assert request.request_id == "101" and request.session_id == "host-session"
        assert request.work_dir is None
        assert request.reason == "Update hello.py"
        assert "hello.py" in request.details
        if case == "file-patch-updated":
            assert "+updated" in request.details
        else:
            assert "+new" in request.details
        if case == "file-grant-root":
            assert "root write grant" in request.action.lower()
            assert '"grantRoot"' in request.details
        else:
            assert request.action == "Apply one Codex file change"
    else:
        callback.assert_not_awaited()


@requires_workspace_write
async def test_file_change_approval_fails_closed_when_non_interactive_or_callback_times_out(opening):
    # Non-interactive (request_approval=None) declines automatically.
    options = replace(opening, workspace_write=True)
    async with _FakeServerHarness("review-file-decline").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")

    # Timed-out / failing approval callback also fails closed to decline.
    timeout_callback = AsyncMock(side_effect=asyncio.TimeoutError())
    options_timeout = replace(opening, workspace_write=True, request_approval=timeout_callback)
    async with _FakeServerHarness("review-file-decline").open(options_timeout) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    timeout_callback.assert_awaited_once()


@requires_workspace_write
async def test_file_change_full_access_widens_later_turns(opening):
    callback = AsyncMock(return_value=ApprovalDecision.FULL)
    options = replace(opening, workspace_write=True, request_approval=callback)
    harness = _FakeServerHarness("review-file-full")
    async with harness.open(options) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        second = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert first == second == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    callback.assert_awaited_once()
    assert harness.client.full_access is False


@requires_workspace_write
async def test_file_change_patch_update_withdraws_pending_approval(opening):
    cancelled = asyncio.Event()
    seen_details: list[str] = []

    async def callback(request):
        seen_details.append(request.details)
        if len(seen_details) == 1:
            (opening.workspace / "review-open").touch()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                return ApprovalDecision.ALLOW_ONCE
        return ApprovalDecision.ALLOW_ONCE

    async def exercise():
        options = replace(opening, workspace_write=True, request_approval=callback)
        async with _FakeServerHarness("review-file-patch-withdraw").open(options) as conversation:
            end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
            assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
            await cancelled.wait()
            assert len(seen_details) == 2
            assert "+new" in seen_details[0]
            assert "+changed" in seen_details[1]

    await asyncio.wait_for(exercise(), 8)


def test_interactions_edge_cases_for_file_change_and_additional_permissions(opening):
    import json

    from zettcode.harness_codex._interactions import COMMAND, FILE_CHANGE, _additional_permissions, interaction

    approve = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    opts = replace(opening, workspace_write=True, request_approval=approve)

    # File change with add, delete, and update+move_path surfaces all change metadata.
    changes = [
        {"path": str(opening.workspace / "added.py"), "kind": {"type": "add"}, "diff": "+x = 1\n"},
        {"path": str(opening.workspace / "old.py"), "kind": {"type": "delete"}, "diff": "-x = 0\n"},
        {
            "path": str(opening.workspace / "a.py"),
            "kind": {"type": "update", "move_path": str(opening.workspace / "b.py")},
            "diff": "@@ -1 +1 @@\n-a\n+b\n",
        },
    ]
    params = {"threadId": "t1", "turnId": "turn-1", "itemId": "fc-1", "startedAtMs": 1}
    assert interaction(opts, 1, FILE_CHANGE, params, file_changes=changes) is not None

    # Oversized diff (>4096 bytes even compact) fails closed.
    oversized = [{"path": str(opening.workspace / "big.py"), "kind": {"type": "add"}, "diff": "x" * 4097}]
    assert interaction(opts, 2, FILE_CHANGE, params, file_changes=oversized) is None

    # Compact fallback fits medium diffs whose indented JSON exceeds 4096 bytes without clipping.
    mid_path = str(opening.workspace / "mid.py")
    base_len = len(
        json.dumps(
            {"changes": [{"diff": "", "kind": "add", "path": mid_path}], "reason": None},
            ensure_ascii=True,
            separators=(",", ":"),
        )
    )
    medium = [{"path": mid_path, "kind": {"type": "add"}, "diff": "x" * (4090 - base_len)}]
    assert interaction(opts, 3, FILE_CHANGE, params, file_changes=medium) is not None

    # Empty additionalPermissions fails closed; entries-based additionalPermissions is accepted.
    assert _additional_permissions({}) is None
    entries_perm = {
        "fileSystem": {"entries": [{"access": "read", "path": {"type": "path", "path": "/tmp/a"}}]},
    }
    cmd_params = {
        "threadId": "t1",
        "turnId": "turn-1",
        "itemId": "cmd-1",
        "startedAtMs": 1,
        "command": "/bin/cat /tmp/a",
        "cwd": str(opening.workspace),
        "availableDecisions": ["accept", "decline"],
        "additionalPermissions": entries_perm,
    }
    assert interaction(opts, 4, COMMAND, cmd_params) is not None
    assert interaction(opts, 5, COMMAND, {**cmd_params, "additionalPermissions": {}}) is None


@requires_workspace_write
async def test_full_access_widens_later_turns_and_auto_accepts_requests(opening):
    callback = AsyncMock(return_value=ApprovalDecision.FULL)
    options = replace(opening, workspace_write=True, request_approval=callback)
    harness = _FakeServerHarness("review-full-turns")
    async with harness.open(options) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        second = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert first == second == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    callback.assert_awaited_once()
    assert harness.client.full_access is False

    # A new connection starts at the restricted approve-for-me defaults again.
    reopens = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    async with _FakeServerHarness("review-accept").open(
        replace(opening, workspace_write=True, request_approval=reopens)
    ) as conversation:
        assert [event async for event in conversation.turn(Prompt("mock prompt"))][-1] == TurnEnd(
            "mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"
        )
    reopens.assert_awaited_once()


async def test_operator_approval_runs_read_only_with_auto_review(opening):
    callback = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    options = replace(opening, operator_approval=True, request_approval=callback)
    async with _FakeServerHarness("auto-read-only").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    callback.assert_awaited_once()


@requires_workspace_write
async def test_workspace_write_denies_escalations_without_a_presenter(opening):
    options = replace(opening, workspace_write=True)
    async with _FakeServerHarness("review-decline").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
    assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")


@requires_workspace_write
async def test_revoked_full_access_never_widens_the_connection(opening):
    callback = AsyncMock(return_value=ApprovalDecision.FULL)

    def commit(send) -> bool:
        return False  # The host revoked the interaction before the vendor reply was committed.

    options = replace(opening, workspace_write=True, request_approval=callback, commit_interaction=commit)
    harness = _FakeServerHarness("review-decline")
    async with harness.open(options) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert not harness.client.full_access
        second = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert not harness.client.full_access
    expected = TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    assert first == second == expected
    callback.assert_awaited()

    # The following turn would have asserted no-approval/danger-full-access if Full had leaked.
    assert harness.client.full_access is False


@requires_workspace_write
async def test_auto_review_notifications_are_ignored_without_poisoning_the_connection(opening):
    callback = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    options = replace(opening, workspace_write=True, request_approval=callback)
    async with _FakeServerHarness("review-auto-notifications").open(options) as conversation:
        first = [event async for event in conversation.turn(Prompt("mock prompt"))]
        second = [event async for event in conversation.turn(Prompt("mock prompt"))]
    expected = TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    assert first[-1] == second[-1] == expected
    assert callback.await_count == 2


@requires_workspace_write
async def test_workspace_write_refuses_extra_roots(opening):
    options = replace(opening, workspace_write=True, request_approval=AsyncMock())
    with pytest.raises(HarnessUnavailable, match="restricted sandbox policy"):
        async with _FakeServerHarness("review-extra-root").open(options):
            pytest.fail("the sandbox was wider than requested")


@requires_workspace_write
@pytest.mark.parametrize("layer", ["codex", "system", ".codex", None])
async def test_workspace_write_refuses_rules_and_missing_layer_evidence(opening, layer):
    if layer is not None:
        directory = opening.workspace / layer / "rules"
        directory.mkdir(parents=True)
        (directory / "default.rules").write_text('prefix_rule(pattern=["/bin/echo"], decision="allow")')
    options = replace(opening, workspace_write=True, request_approval=AsyncMock())
    harness = _FakeServerHarness("review-accept" if layer is not None else "review-no-layers")
    with pytest.raises(HarnessUnavailable, match="rules"):
        async with harness.open(options):
            pytest.fail("workspace-write must not inherit rules or accept missing evidence")


@requires_workspace_write
async def test_reply_backpressure_closes_instead_of_blocking_revocation(opening, monkeypatch):
    write = os.write

    def backpressure(fd, data):
        if b'"decision": "accept"' in data:
            assert not os.get_blocking(fd)
            raise BlockingIOError("fixture pipe is full")
        return write(fd, data)

    monkeypatch.setattr(os, "write", backpressure)

    def commit(send):
        if send is not None:
            send()
        return True

    options = replace(
        opening,
        workspace_write=True,
        request_approval=AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE),
        commit_interaction=commit,
    )

    async def exercise():
        async with _FakeServerHarness("review-backpressure").open(options) as conversation:
            with pytest.raises(HarnessUnavailable):
                _ = [event async for event in conversation.turn(Prompt("mock prompt"))]

    await asyncio.wait_for(exercise(), 5)


@requires_workspace_write
async def test_host_can_deny_an_answer_at_transport_commit_time(opening):
    approve = AsyncMock(return_value=ApprovalDecision.ALLOW_ONCE)
    commit = Mock(return_value=False)
    options = replace(opening, workspace_write=True, effort="low", request_approval=approve, commit_interaction=commit)
    async with _FakeServerHarness("review-decline-effort").open(options) as conversation:
        assert conversation.confirmed_effort == "low"
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model", "low"), stop_reason="completed")
    approve.assert_awaited_once()
    commit.assert_called_once()


@pytest.mark.parametrize(
    ("case", "answer"),
    [("answer", ((0,),)), ("secret", ((0,),)), ("invalid", ("typed",)), ("extra-field", ((0,),))],
)
async def test_plan_routes_only_nonsecret_blocking_questions(opening, case, answer):
    callback = AsyncMock(return_value=answer)
    options = replace(opening, collaboration_mode="plan", request_question=callback)
    async with _FakeServerHarness(f"plan-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed")
    if case in {"secret", "extra-field"}:
        callback.assert_not_awaited()
    else:
        callback.assert_awaited_once()
        question = callback.await_args.args[0].questions[0]
        assert question.options[0].label == "Alpha" and not question.allow_text


async def test_interaction_request_budget_exhaustion_closes_before_presenting(opening):
    callback = AsyncMock(return_value=((0,),))
    options = replace(opening, collaboration_mode="plan", request_question=callback)

    async def exercise():
        async with _FakeServerHarness("plan-request-budget").open(options) as conversation:
            with pytest.raises(HarnessUnavailable) as failed:
                async for event in conversation.turn(Prompt("mock prompt")):
                    assert not isinstance(event, TurnEnd)
            assert failed.value.kind == "connection"
            with pytest.raises(HarnessUnavailable, match="closed"):
                await anext(conversation.turn(Prompt("mock prompt")))

    await asyncio.wait_for(exercise(), 10)
    callback.assert_not_awaited()


@pytest.mark.parametrize("case", ["withdraw", "terminal", "disconnect"])
async def test_plan_withdrawal_cancels_pending_review_without_stale_reply(opening, case):
    cancelled = asyncio.Event()
    calls = 0

    async def callback(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            (opening.workspace / "review-open").touch()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                # Even a callback that swallows cancellation must not send a stale response.
                return ((0,),)
        return ((0,),)

    async def exercise():
        options = replace(opening, collaboration_mode="plan", request_question=callback)
        async with _FakeServerHarness(f"plan-{case}").open(options) as conversation:

            async def read_turn():
                return [event async for event in conversation.turn(Prompt("mock prompt"))]

            if case == "disconnect":
                with pytest.raises(HarnessUnavailable, match="lost its stream"):
                    await read_turn()
            else:
                assert (await read_turn())[-1] == TurnEnd(
                    "mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"
                )
            await cancelled.wait()
            if case != "disconnect":
                assert (await read_turn())[-1] == TurnEnd(
                    "mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"
                )

    await asyncio.wait_for(exercise(), 8)


@requires_workspace_write
async def test_interrupt_declines_the_pending_command_before_next_turn(opening):
    shown, cancelled = asyncio.Event(), asyncio.Event()
    calls = 0

    async def callback(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            shown.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                return ApprovalDecision.ALLOW_ONCE
        return ApprovalDecision.DENY

    async def exercise():
        options = replace(opening, workspace_write=True, request_approval=callback)
        async with _FakeServerHarness("review-interrupt").open(options) as conversation:

            async def read_turn():
                return [event async for event in conversation.turn(Prompt("mock prompt"))]

            task = asyncio.create_task(read_turn())
            try:
                await shown.wait()
                await conversation.interrupt()
                assert (await task)[-1] == TurnEnd("mock answer", interrupted=True, stop_reason="interrupted")
                await cancelled.wait()
                assert (await read_turn())[-1] == TurnEnd(
                    "mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"
                )
                assert calls == 2
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    await asyncio.wait_for(exercise(), 8)


async def test_refuses_images_before_submitting_a_turn(opening):
    async def exercise():
        async with _FakeServerHarness("start").open(opening) as conversation:
            with pytest.raises(HarnessUnavailable, match="text prompts only"):
                await anext(conversation.turn(Prompt("mock prompt", (Image("image/png", ""),))))
            assert [event async for event in conversation.turn(Prompt("mock prompt"))] == [
                AssistantText("mock answer"),
                TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"), stop_reason="completed"),
            ]

    await asyncio.wait_for(exercise(), 10)
