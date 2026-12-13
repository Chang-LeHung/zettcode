"""Exercise the actual adapter against a fake subprocess speaking the pinned SDK protocol."""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import replace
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

_SERVER = """
import json
import sys
import time
from pathlib import Path

mode, cwd, mcp_override = sys.argv[1:]
thread_id = "vendor-thread"
turn_number = 0
workspace_write = mode.startswith("review-")
plan = mode.startswith("plan-")
resuming = mode in ("resume", "missing", "wrong-id", "mcp-resume", "tools-resume", "legacy-resume",
                    "effort-resume", "effort-coerced", "effort-alternate", "plan-effort-resume", "telemetry-resume")
effort = ("high" if resuming else "low") if mode.startswith("effort-") or "-effort" in mode else None
policy = "on-request" if workspace_write else "never"
sandbox = {"type": "workspaceWrite" if workspace_write else "readOnly", "networkAccess": False}
if workspace_write:
    sandbox.update({"writableRoots": [], "excludeTmpdirEnvVar": True, "excludeSlashTmp": True})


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


def check_interaction():
    interaction_id = 100 + turn_number
    params = {"threadId": thread_id, "turnId": turn_id, "itemId": "interaction-item"}
    if workspace_write:
        method = "item/commandExecution/requestApproval"
        amendment = ["/bin/echo", "nonce"]
        params.update({"command": "/bin/echo nonce", "cwd": cwd, "reason": "Isolated fixture", "startedAtMs": 1,
            "kind": "command", "environmentId": "local", "proposedExecpolicyAmendment": amendment,
            "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": amendment}},
                                   "cancel"]})
        if mode != "review-missing-item":
            emit({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "startedAtMs": 1,
                "item": {"id": "interaction-item", "type": "commandExecution", "source": "agent", "cwd": cwd,
                         "status": "inProgress", "commandActions": [], "processId": None,
                         "command": "/bin/echo other" if mode == "review-scope" else params["command"]}}})
        if mode == "review-network":
            params["networkApprovalContext"] = {"host": "localhost", "protocol": "https"}
        elif mode == "review-session":
            params["availableDecisions"] = ["acceptForSession", "decline"]
        elif mode == "review-stale":
            params["turnId"] = "previous-turn"
        elif mode == "review-file":
            method = "item/fileChange/requestApproval"
            params = {"threadId": thread_id, "turnId": turn_id, "itemId": "file", "startedAtMs": 1}
        elif mode == "review-permissions":
            method = "item/permissions/requestApproval"
    else:
        method = "item/tool/requestUserInput"
        params.update({"isBlocking": True, "questions": [{"id": "fixture", "header": "Pick",
            "question": "Which option?", "isSecret": mode == "plan-secret", "isOther": False,
            "options": [{"label": "Alpha", "description": "First option"}]}]})
    if mode == "plan-request-budget":
        # Even requests refused without opening a presenter count toward the connection budget.
        for ident in range(4096):
            emit({"method": method, "id": ident, "params": {**params, "isBlocking": False}})
            assert json.loads(sys.stdin.readline()) == {"id": ident, "result": {"answers": {}}}
        emit({"method": method, "id": 4096, "params": params})
        assert not sys.stdin.readline(), "budget exhaustion must close without accepting a new request"
        return
    emit({"method": method, "id": interaction_id, "params": params})
    if mode in ("plan-withdraw", "plan-terminal", "plan-disconnect") and turn_number == 1:
        # Wait until the callback is visible before withdrawing it (no response required to proceed).
        for _ in range(400):
            if Path(cwd, "review-open").exists():
                break
            time.sleep(.01)
        else:
            raise AssertionError("fixture did not see a host interaction")
        if mode == "plan-disconnect":
            return
        if mode == "plan-withdraw":
            emit({"method": "serverRequest/resolved", "params": {"threadId": thread_id, "requestId": interaction_id}})
        return
    line = sys.stdin.readline()
    if mode == "review-backpressure":
        assert not line, line
        return
    response = json.loads(line)
    if workspace_write:
        result = {"decision": "accept" if mode == "review-accept" else "decline"}
        if mode == "review-permissions":
            result = {"permissions": {}, "scope": "turn"}
    else:
        result = {"answers": {"fixture": {"answers": ["Alpha"]}}} if mode in (
            "plan-answer", "plan-withdraw", "plan-terminal", "plan-effort-resume"
        ) else {"answers": {}}
    assert response == {"id": interaction_id, "result": result}, response
    emit({"method": "serverRequest/resolved", "params": {"threadId": thread_id, "requestId": interaction_id}})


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
        assert params["capabilities"] == {"experimentalApi": mode.startswith("tools-") or plan or resuming}
        reply({"userAgent": "codex/0.174.0"})
    elif method == "initialized":
        pass
    elif method == "config/read":
        base = {"includeLayers": True} if workspace_write else {}
        assert params in (base, {**base, "cwd": cwd}) or (effort is not None and params == {"cwd": cwd}), request
        config = {"mcp_servers": {}, "web_search": "disabled", "orchestrator": {"mcp": {"enabled": False}},
            "features": dict.fromkeys(("hooks", "plugins", "apps", "browser_use", "computer_use", "multi_agent",
                                      "multi_agent_v2", "remote_plugin", "skill_mcp_dependency_install",
                                      "agent_message_board_mcp", "default_mode_request_user_input"), False)}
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
        response = {"config": config, "origins": {}}
        if workspace_write and mode != "review-no-layers":
            names = [{"type": "user", "file": str(Path(cwd, "codex", "config.toml"))},
                     {"type": "system", "file": str(Path(cwd, "system", "config.toml"))}]
            if "cwd" in params:
                names.append({"type": "project", "dotCodexFolder": str(Path(cwd, ".codex"))})
            response["layers"] = [{"name": name, "version": "1", "config": {}} for name in names]
        reply(response)
    elif method == "configRequirements/read":
        assert not params
        if mode == "managed-missing":
            reply({})
        elif mode == "managed-feature":
            reply({"requirements": {"featureRequirements": {"connectors": True}}})
        else:
            reply({"requirements": None})
    elif method == "model/list":
        assert effort is not None and params in (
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
        provider = "alternate" if mode == "effort-alternate" else "openai"
        assert method == ("thread/resume" if resuming else "thread/start"), request
        expected = {"cwd": cwd, "sandbox": "workspace-write" if workspace_write else "read-only",
                    "approvalPolicy": policy, "approvalsReviewer": "user",
                    "model": "opening-model", "developerInstructions": "extra instructions"}
        if resuming:
            expected["threadId"] = thread_id
        elif mode.startswith("tools-"):
            expected["dynamicTools"] = [{"type": "function", "name": name, "description": "test",
                "inputSchema": {"type": "object", "additionalProperties": False}}
                for name in ("list_sessions", "list_groups", "send_message")]
        if effort is not None:
            expected["config"] = {"model_reasoning_effort": effort}
            if mode == "effort-probe":
                expected["ephemeral"] = True
        assert params == expected, request
        if mode == "missing":
            emit({"id": request["id"], "error": {"code": -32600, "message": "no rollout found"}})
            continue
        effective = {**sandbox, "networkAccess": mode == "network"}
        if mode == "review-extra-root":
            effective["writableRoots"] = [cwd]
        reply({"approvalPolicy": "on-request" if mode == "approval-policy" else policy,
               "approvalsReviewer": "user", "cwd": cwd, "model": "opening-model", "modelProvider": provider,
               "sandbox": effective,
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
        expected = {"cwd": cwd, "approvalPolicy": policy, "approvalsReviewer": "user",
                    "sandboxPolicy": sandbox, "threadId": thread_id,
                    "input": [{"type": "text", "text": "mock prompt"}]}
        if effort is not None:
            expected["effort"] = effort
        if plan or resuming:
            settings = {"model": "opening-model"}
            if effort is not None:
                settings["reasoning_effort"] = effort
            expected["collaborationMode"] = {"mode": "plan" if plan else "default", "settings": settings}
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
        elif workspace_write or plan:
            check_interaction()
            if mode == "plan-disconnect":
                break
            if mode == "review-interrupt" and turn_number == 1:
                continue  # Wait for the client's explicit interrupt RPC after its denial.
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
        elif mode in ("telemetry", "telemetry-overflow", "telemetry-resume", "plan-effort-resume"):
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
        assert mode in ("resume", "review-interrupt") and params == {"threadId": thread_id, "turnId": turn_id}, request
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
                "opening-model", "high", input_tokens=600, cached_input_tokens=0, output_tokens=100, thread_totals=True
            ),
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
        {"workspace_write": True},
        {"workspace_write": True, "request_approval": Mock(), "operator_approval": True},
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
        ("network", ApprovalDecision.ALLOW_ONCE, False),
        ("session", ApprovalDecision.ALLOW_ONCE, False),
        ("stale", ApprovalDecision.ALLOW_ONCE, False),
        ("scope", ApprovalDecision.ALLOW_ONCE, False),
        ("missing-item", ApprovalDecision.ALLOW_ONCE, False),
        ("file", ApprovalDecision.ALLOW_ONCE, False),
        ("permissions", ApprovalDecision.ALLOW_ONCE, False),
    ],
)
async def test_workspace_write_reviews_only_one_literal_command(opening, case, decision, dispatch):
    callback = AsyncMock(return_value=decision)
    options = replace(opening, workspace_write=True, request_approval=callback)
    async with _FakeServerHarness(f"review-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))
    if dispatch:
        callback.assert_awaited_once()
        request = callback.await_args.args[0]
        assert request.request_id == "101" and request.session_id == "host-session"
        assert request.work_dir == str(opening.workspace)
        assert '"command": "/bin/echo nonce"' in request.details
        assert '"reason": "Isolated fixture"' in request.details
    else:
        callback.assert_not_awaited()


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
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model", "low"))
    approve.assert_awaited_once()
    commit.assert_called_once()


@pytest.mark.parametrize(("case", "answer"), [("answer", ((0,),)), ("secret", ((0,),)), ("invalid", ("typed",))])
async def test_plan_routes_only_nonsecret_blocking_questions(opening, case, answer):
    callback = AsyncMock(return_value=answer)
    options = replace(opening, collaboration_mode="plan", request_question=callback)
    async with _FakeServerHarness(f"plan-{case}").open(options) as conversation:
        end = [event async for event in conversation.turn(Prompt("mock prompt"))][-1]
        assert end == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))
    if case == "secret":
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
                assert (await read_turn())[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))
            await cancelled.wait()
            if case != "disconnect":
                assert (await read_turn())[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))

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
                assert (await task)[-1] == TurnEnd("mock answer", interrupted=True)
                await cancelled.wait()
                assert (await read_turn())[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))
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
                TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
            ]

    await asyncio.wait_for(exercise(), 10)
