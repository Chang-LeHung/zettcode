"""Exercise the actual adapter against a fake subprocess speaking the pinned SDK protocol."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from zettcode.harness import (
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

_SERVER = """
import json
import sys
import time
from pathlib import Path

mode, cwd, mcp_override = sys.argv[1:]
thread_id = "vendor-thread"
turn_number = 0


def emit(message):
    print(json.dumps(message), flush=True)


def reply(result):
    emit({"id": request["id"], "result": result})


def completed(status, *, wrong_thread=False, items=()):
    turn = {"id": turn_id, "items": items, "status": status}
    if status == "interrupted":
        turn["error"] = {"message": "synthetic interrupted-turn diagnostic"}
    emit({"method": "turn/completed", "params": {"threadId": "other" if wrong_thread else thread_id, "turn": turn}})


def check_host_tools():
    call_id = "codex:commandExecution:call-1" if mode == "tools-commands" else "call-1"
    params = {"threadId": thread_id, "turnId": turn_id, "tool": "send_message", "callId": call_id,
              "arguments": {"to": "@peer", "message": "nonce"}}
    if mode == "tools-malformed":
        emit({"id": None, "method": "item/tool/call", "params": params})
        assert not sys.stdin.readline()
        return
    if mode in ("tools-interrupt", "tools-terminal"):
        emit({"id": 1, "method": "item/tool/call", "params": params})
        response = json.loads(sys.stdin.readline())
        if mode == "tools-interrupt":
            # The interrupt RPC and revoked tool reply can arrive in either order.
            other = json.loads(sys.stdin.readline())
            interrupt, response = (response, other) if "method" in response else (other, response)
            assert interrupt["method"] == "turn/interrupt", interrupt
            emit({"id": interrupt["id"], "result": {}})
        assert response["id"] == 1 and response["result"]["success"] is False, response
        return
    cases = [
        ({"threadId": "wrong"}, False), ({"turnId": "wrong"}, False), ({"tool": "manage_group"}, False),
        ({"namespace": "other"}, False), ({"arguments": {"from": "wrong"}}, False), ({}, True), ({}, False),
    ]
    for ident, (change, success) in enumerate(cases):
        emit({"id": ident, "method": "item/tool/call", "params": {**params, **change}})
        result = json.loads(sys.stdin.readline())
        assert result["id"] == ident and result["result"]["success"] is success, result
        assert result["result"]["contentItems"] == [{"type": "inputText", "text": "accepted" if success else
            "Unknown, duplicate, invalid, or inactive host tool call."}], result


def command_items():
    command = "cat sample.txt"
    base = {"type": "commandExecution", "command": command, "cwd": str(Path(cwd) / "subdir"),
            "commandActions": [{"type": "read", "command": command, "name": "sample.txt", "path": "sample.txt"}]}
    started = {**base, "id": "call-1", "status": "inProgress"}
    succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "  sample\\n"}
    failed = {**base, "id": "failed", "status": "failed", "exitCode": 2, "aggregatedOutput": "oops\\n"}
    declined = {**base, "id": "declined", "status": "declined"}
    no_output = {**base, "id": "quiet", "status": "completed", "exitCode": 0}
    nonzero = {**base, "id": "nonzero", "status": "completed", "exitCode": 9}
    running = {**base, "id": "running", "status": "inProgress", "aggregatedOutput": "partial"}
    late = {**base, "id": "late", "status": "inProgress"}

    def notify(phase, item):
        emit({"method": "item/" + phase, "params": {"threadId": thread_id, "turnId": turn_id,
              phase + "AtMs": 0, "item": item}})

    for item in (started, started, late):
        notify("started", item)
    for item in (succeeded, succeeded, failed, declined, running):
        notify("completed", item)
    return [succeeded, failed, declined, {**late, "status": "failed"}, no_output, nonzero, running]


def check_refusals():
    # Response shapes from `codex app-server generate-json-schema --experimental` (0.174.0).
    cases = {
        "item/commandExecution/requestApproval": {"decision": "decline"},
        "item/fileChange/requestApproval": {"decision": "decline"},
        "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
        "execCommandApproval": {"decision": "abort"},
        "applyPatchApproval": {"decision": "abort"},
        "item/tool/requestUserInput": {"answers": {}},
        "mcpServer/elicitation/request": {"action": "decline"},
        "item/tool/call": {"success": False, "contentItems": [{"type": "inputText", "text":
            "This Codex connection does not support client-side requests of this type."}]},
    }
    for ident, (method, expected) in enumerate(cases.items()):
        emit({"id": ident, "method": method, "params": {"untrusted": "accept"}})
        response = json.loads(sys.stdin.readline())
        assert response == {"id": ident, "result": expected}, response


for line in sys.stdin:
    request = json.loads(line)
    params = request.get("params", {})
    method = request["method"]
    if method == "initialize":
        assert params["capabilities"] == {"experimentalApi": mode.startswith("tools-")}
        reply({"userAgent": "codex/0.174.0"})
    elif method == "initialized":
        pass
    elif method == "config/read":
        assert params in ({}, {"cwd": cwd}), request
        config = {"mcp_servers": {}, "web_search": "disabled", "orchestrator": {"mcp": {"enabled": False}},
            "features": dict.fromkeys(("hooks", "plugins", "apps", "browser_use", "computer_use", "multi_agent",
                                      "multi_agent_v2", "remote_plugin", "skill_mcp_dependency_install",
                                      "agent_message_board_mcp"), False)}
        if mode.startswith("mcp-"):
            fresh = mcp_override == "mcp_servers={}"
            config["mcp_servers"] = {"mcp.user": {"command": "mock", "enabled": fresh or mode == "mcp-still-enabled"}}
            if mode == "mcp-missing":
                del config["mcp_servers"]
            elif mode == "mcp-malformed":
                config["mcp_servers"]["mcp.user"]["enabled"] = 0
            elif mode == "mcp-unexpected" and not fresh:
                config["mcp_servers"]["unexpected"] = {"command": "mock", "enabled": False}
            elif mode == "mcp-unsafe-name":
                config["mcp_servers"]['inject"key'] = {"command": "mock", "enabled": True}
        reply({"config": config, "origins": {}})
    elif method == "configRequirements/read":
        assert not params
        if mode == "managed-missing":
            reply({})
        elif mode == "managed-feature":
            reply({"requirements": {"featureRequirements": {"connectors": True}}})
        else:
            reply({"requirements": None})
    elif method == "model/list":
        assert mode.startswith("effort-") and params in (
            {"includeHidden": False}, {"includeHidden": False, "modelProvider": "openai"},
            {"includeHidden": False, "modelProvider": "alternate"},
        )
        tiers_for_model = ("low",) if params.get("modelProvider") == "alternate" else ("low", "high")
        reply({"data": [
            {"id": model, "model": model, "displayName": model, "description": "", "hidden": False,
             "isDefault": False, "defaultReasoningEffort": "low",
             "supportedReasoningEfforts": [{"reasoningEffort": tier, "description": tier} for tier in tiers]}
            for model, tiers in [("opening-model", tiers_for_model), ("other-model", ("max",))]
        ]})
    elif method in ("thread/start", "thread/resume"):
        assert not mode.startswith("managed-"), request
        if mode.startswith("mcp-"):
            assert mode in ("mcp-start", "mcp-resume"), request
            assert mcp_override == 'mcp_servers={"mcp.user"={enabled=false}}', mcp_override
        resuming = mode in ("resume", "missing", "wrong-id", "mcp-resume", "tools-resume", "legacy-resume",
                            "effort-resume", "effort-coerced", "effort-alternate", "telemetry-resume")
        provider = "alternate" if mode == "effort-alternate" else "openai"
        assert method == ("thread/resume" if resuming else "thread/start"), request
        expected = {"cwd": cwd, "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
                    "model": "opening-model", "developerInstructions": "extra instructions"}
        if resuming:
            expected["threadId"] = thread_id
        elif mode.startswith("tools-"):
            expected["dynamicTools"] = [{"type": "function", "name": name, "description": "test",
                "inputSchema": {"type": "object", "additionalProperties": False}}
                for name in ("list_sessions", "list_groups", "send_message")]
        if mode.startswith("effort-"):
            expected["config"] = {"model_reasoning_effort": "high" if resuming else "low"}
            if mode == "effort-probe":
                expected["ephemeral"] = True
        assert params == expected, request
        if mode == "missing":
            emit({"id": request["id"], "error": {"code": -32600, "message": "no rollout found"}})
            continue
        reply({"approvalPolicy": "on-request" if mode == "approval-policy" else "never",
               "approvalsReviewer": "user", "cwd": cwd, "model": "opening-model", "modelProvider": provider,
               "sandbox": {"type": "readOnly", "networkAccess": mode == "network"},
               "reasoningEffort": "low" if mode == "effort-coerced" else expected.get("config", {}).get("model_reasoning_effort"),
               "thread": {"id": "other" if mode == "wrong-id" else thread_id, "sessionId": "vendor-session",
                          "createdAt": 0, "updatedAt": 0, "cliVersion": "0.174.0", "cwd": cwd,
                          "ephemeral": mode == "effort-probe", "modelProvider": provider, "preview": "", "source": "appServer",
                          "status": {"type": "idle"}, "turns": []}})
        if mode == "idle-unsupported":
            for _ in range(500):
                if Path(cwd, "send-request").exists():
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("test did not release the fake server")
            emit({"id": "server-request", "method": "future/requestApproval", "params": {}})
            assert not sys.stdin.readline(), "the client must disconnect without sending a result"
    elif method == "turn/start":
        assert mode not in ("effort-probe", "effort-coerced")
        expected = {"cwd": cwd, "approvalPolicy": "never", "approvalsReviewer": "user",
                    "sandboxPolicy": {"type": "readOnly", "networkAccess": False}, "threadId": thread_id,
                    "input": [{"type": "text", "text": "mock prompt"}]}
        if mode in ("effort-initial", "effort-resume"):
            expected["effort"] = "high" if mode == "effort-resume" else "low"
        assert params == expected, request
        turn_number += 1
        turn_id = "vendor-turn-" + str(turn_number)
        if mode == "refusals":
            check_refusals()
        if mode == "malformed-error":
            emit({"id": request["id"], "error": {"code": "not-a-number"}})
            assert not sys.stdin.readline(), "the client must disconnect, not make a second request"
            continue
        # Buffer a delta before the reply.
        emit({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id,
              "itemId": "message", "delta": "mock answer"}})
        status = "completed" if mode == "tools-terminal" else "inProgress"
        reply({"turn": {"id": turn_id, "items": [], "status": status}})
        if mode.startswith("tools-"):
            check_host_tools()
            if mode == "tools-malformed":
                break
            if mode == "tools-interrupt":
                completed("interrupted")
                continue
        elif mode == "legacy-resume":
            emit({"id": 123, "method": "item/tool/call", "params": {"threadId": thread_id,
                  "turnId": turn_id, "tool": "send_message", "callId": "legacy", "arguments": {}}})
            assert json.loads(sys.stdin.readline())["result"]["success"] is False
        if mode in ("account/chatgptAuthTokens/refresh", "attestation/generate", "future/requestApproval"):
            emit({"id": "server-request", "method": mode, "params": {}})
            assert not sys.stdin.readline(), "the client must disconnect, not send success"
        elif mode == "malformed-request":
            emit({"id": "server-request", "method": 42})
            assert not sys.stdin.readline(), "the client must disconnect, not send success"
        elif mode == "wrong-thread":
            completed("completed", wrong_thread=True)
        elif mode == "wrong-turn":
            turn_id = "wrong-id"
            completed("completed")
        elif mode == "utf8":
            sys.stdout.buffer.write(b"\\xff\\n")
            sys.stdout.buffer.flush()
            assert not sys.stdin.readline()
        elif mode == "failed":
            completed("failed")
        elif mode == "turn-error":
            emit({"method": "error", "params": {"threadId": thread_id, "turnId": turn_id, "willRetry": False,
                 "error": {"message": "synthetic failure"}}})
            completed("completed")
        elif mode in ("command-items", "command-failed-turn", "tools-commands"):
            completed("failed" if mode == "command-failed-turn" else "completed", items=command_items())
        elif mode in ("telemetry", "telemetry-overflow", "telemetry-resume"):
            def tokens(sent, cached, made):
                return {"inputTokens": sent, "cachedInputTokens": cached, "outputTokens": made,
                        "reasoningOutputTokens": 0, "totalTokens": sent + made}
            last, total = tokens(75, 0, 25), tokens(600, 0, 100)
            overflow = mode == "telemetry-overflow" and turn_number == 2
            if overflow:
                # Prior total can exceed the window; Codex then writes zero as the synthetic last delta.
                last, total = tokens(0, 0, 0), dict(tokens(0, 0, 0), totalTokens=1000)
            elif mode == "telemetry-overflow":
                total = tokens(1200, 0, 100)
            elif mode == "telemetry-resume" and turn_number == 2:
                total = tokens(700, 25, 125)  # Spending-only update, with the previous occupancy.
            elif mode == "telemetry-resume" and turn_number == 3:
                last, total = tokens(105, 15, 25), tokens(805, 40, 150)
            for tid, last, total, window in (
                ("wrong-turn", tokens(55, 55, 1), tokens(55, 55, 1), 10),
                (turn_id, last, total, 1000),
            ):
                emit({"method": "thread/tokenUsage/updated", "params": {"threadId": thread_id, "turnId": tid,
                      "tokenUsage": {"last": last, "total": total, "modelContextWindow": window}}})
            if overflow:
                emit({"method": "error", "params": {"threadId": thread_id, "turnId": turn_id, "willRetry": False,
                      "error": {"message": "overflow", "codexErrorInfo": "contextWindowExceeded"}}})
            completed("failed" if overflow else "completed")
        elif mode == "item-text":
            for item_id, text in (("message", "mock answer"), ("extra", "second message")):
                emit({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id,
                     "completedAtMs": 0, "item": {"id": item_id, "type": "agentMessage", "text": text}}})
            completed("completed")
        elif mode == "eof":
            break
        elif mode != "resume":
            completed("completed")
    elif method == "turn/interrupt":
        assert mode == "resume" and params == {"threadId": thread_id, "turnId": turn_id}, request
        completed("interrupted")
        reply({})
    else:
        raise AssertionError(request)
"""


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
            launch_args_override=(sys.executable, "-u", "-c", _SERVER, self.mode, str(workspace), mcp_override),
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
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model", conversation.confirmed_effort))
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
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model", conversation.confirmed_effort))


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
                    TurnEnd("mock answer", interrupted=interrupted, telemetry=telemetry),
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
        )
        # Codex can attach the same occupied context to a new turn when the backend sent no usage.
        repeated = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert repeated.telemetry == replace(end.telemetry, context_tokens=None, context_window=None)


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
            error="Codex reported a failed turn",
            error_kind="unknown",
            conversation_closed=True,
            telemetry=TurnTelemetry(thread_totals=True),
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


@pytest.mark.parametrize("mode", ["failed", "turn-error"])
async def test_failed_turn_is_terminal_and_does_not_reuse_connection(opening, mode):
    async def exercise():
        async with _FakeServerHarness(mode).open(opening) as conversation:
            events = [event async for event in conversation.turn(Prompt("mock prompt"))]
            assert events == [
                AssistantText("mock answer"),
                TurnEnd(error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True),
            ]
            with pytest.raises(HarnessUnavailable, match="closed"):
                await anext(conversation.turn(Prompt("mock prompt")))

    await asyncio.wait_for(exercise(), 10)


async def test_completed_items_supply_missing_text_without_repeating_deltas(opening):
    async def exercise():
        async with _FakeServerHarness("item-text").open(opening) as conversation:
            assert [event async for event in conversation.turn(Prompt("mock prompt"))] == [
                AssistantText("mock answer"),
                AssistantText("second message"),
                TurnEnd("mock answersecond message", telemetry=TurnTelemetry("opening-model")),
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
        expected.append(TurnEnd(error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True))
    else:
        expected.append(TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")))
    assert events == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"vendor_managed_tools": False},
        {"operator_approval": True},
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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
        assert events[-1] == TurnEnd("mock answer", interrupted=True)


async def test_refuses_images_before_submitting_a_turn(opening):
    async def exercise():
        async with _FakeServerHarness("start").open(opening) as conversation:
            with pytest.raises(HarnessUnavailable, match="text prompts only"):
                await anext(conversation.turn(Prompt("mock prompt", (Image("image/png", ""),))))
            assert [event async for event in conversation.turn(Prompt("mock prompt"))] == [
                AssistantText("mock answer"),
                TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
            ]

    await asyncio.wait_for(exercise(), 10)
