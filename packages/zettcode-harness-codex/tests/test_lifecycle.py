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


def completed(status, *, wrong_thread=False, items=(), duration_ms=None):
    turn = {"id": turn_id, "items": items, "status": status}
    if duration_ms is not None:
        turn["durationMs"] = duration_ms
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


def command_item(item_id, command, status, *, exit_code=None, output=None):
    item = {"type": "commandExecution", "id": item_id, "command": command,
            "cwd": str(Path(cwd) / "subdir"), "commandActions": []}
    if status is not None:
        item["status"] = status
    if exit_code is not None:
        item["exitCode"] = exit_code
    if output is not None:
        item["aggregatedOutput"] = output
    return item


def notify_item(phase, item):
    emit({"method": "item/" + phase, "params": {"threadId": thread_id, "turnId": turn_id,
          phase + "AtMs": 0, "item": item}})


def raw_item(item):
    emit({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": item}})


def raw_exec(call_id, command, output, *, item_id=None, workdir=None):
    arguments = {"cmd": command}
    if workdir is not None:
        arguments["workdir"] = workdir
    raw_item({"type": "function_call", "call_id": call_id, "name": "exec_command",
              "arguments": json.dumps(arguments)})
    if item_id is not None:
        started = command_item(item_id, command, "inProgress")
        succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "sample\\n"}
        notify_item("started", started)
        notify_item("completed", succeeded)
    raw_item({"type": "function_call_output", "call_id": call_id, "output": output})


def reviewer_pairing_case():
    # raw A, then a distinct native B with the same command, then raw B. Exact IDs must win.
    raw_item({"type": "function_call", "call_id": "call-A", "name": "exec_command",
              "arguments": json.dumps({"cmd": "cat sample.txt"})})
    b_started = command_item("call-B", "cat sample.txt", "inProgress")
    b_failed = {**b_started, "status": "failed", "exitCode": 1, "aggregatedOutput": "B failed\\n"}
    notify_item("started", b_started)
    notify_item("completed", b_failed)
    raw_item({"type": "function_call", "call_id": "call-B", "name": "exec_command",
              "arguments": json.dumps({"cmd": "cat sample.txt"})})
    raw_item({"type": "function_call_output", "call_id": "call-B",
              "output": "Chunk ID: b\\nWall time: 0.0 seconds\\nProcess exited with code 1\\n"
                        "Original token count: 2\\nOutput:\\nB failed\\n"})
    raw_item({"type": "function_call_output", "call_id": "call-A",
              "output": "Chunk ID: a\\nWall time: 0.0 seconds\\nProcess exited with code 0\\n"
                        "Original token count: 2\\nOutput:\\nA ok\\n"})


def exec_command_items():
    if mode == "exec-command":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOriginal token count: 1\\nOutput:\\nsample\\n")
    elif mode == "exec-command-output":
        raw_exec("call-1", "printf sample", "Chunk ID: abc\\nWall time: 0.05 seconds\\n"
                 "Process exited with code 7\\nFinal output:\\nsample\\n", workdir=str(Path(cwd) / "subdir"))
    elif mode == "exec-command-dedupe":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOriginal token count: 1\\nOutput:\\nsample\\n", item_id="call-1")
    elif mode == "exec-command-dedupe-native-first":
        started = command_item("call-1", "cat sample.txt", "inProgress")
        succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "sample\\n"}
        notify_item("started", started)
        notify_item("completed", succeeded)
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})
        raw_item({"type": "function_call_output", "call_id": "call-1",
                  "output": "Chunk ID: 1\\nWall time: 0.0 seconds\\nProcess exited with code 0\\n"
                            "Original token count: 1\\nOutput:\\nsample\\n"})
    elif mode == "exec-command-dedupe-alias":
        raw_exec("model-call-1", "cat sample.txt", "Chunk ID: 1\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOriginal token count: 1\\nOutput:\\nsample\\n",
                 item_id="vendor-call-1")
    elif mode == "exec-command-refused":
        raw_exec("call-1", "cat /root/secret", "Chunk ID: abc\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 1\\nOriginal token count: 9\\nOutput:\\n"
                 "cat: /root/secret: Operation not permitted\\n")
    elif mode == "exec-command-aborted":
        raw_exec("call-1", "sleep 30", "Wall time: 5.5 seconds\\naborted by user")
    elif mode == "exec-command-repeated":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOutput:\\nsample\\n")
        raw_exec("call-2", "cat sample.txt", "Chunk ID: 2\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOutput:\\nsample\\n")
    elif mode == "exec-command-long-number":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: abc\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOriginal token count: 1\\nOutput:\\n"
                 "Exit code: " + "9" * 5000 + "\\n")
        raw_exec("call-2", "cat sample.txt", "Chunk ID: def\\nWall time: 0.0 seconds\\n"
                 "Process exited with code " + "9" * 5000 + "\\nOutput:\\nok\\n")
    elif mode == "exec-command-windows-exit":
        raw_exec("call-1", "crash", "Chunk ID: win\\nWall time: 0.0 seconds\\n"
                 "Process exited with code -1073741819\\nOriginal token count: 1\\nOutput:\\ncrash\\n")
    elif mode == "exec-command-negative-zero":
        raw_exec("call-1", "true", "Chunk ID: zero\\nWall time: 0.0 seconds\\n"
                 "Process exited with code -0\\nOutput:\\n")
    elif mode == "exec-command-stdout-lookalike":
        raw_exec("call-1", "poll", "Chunk ID: abc\\nWall time: 0.1 seconds\\n"
                 "Process running with session ID 7\\nOutput:\\nExit code: 1\\n")
    elif mode == "exec-command-bare-stdout":
        raw_exec("call-1", "cat sample.txt", "Process exited with code 1\\nthis is stdout\\n")
    elif mode == "exec-command-output-before-call":
        raw_item({"type": "function_call_output", "call_id": "call-1",
                  "output": "Chunk ID: abc\\nWall time: 0.0 seconds\\nProcess exited with code 0\\n"
                            "Output:\\nsample\\n"})
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})
    elif mode == "exec-command-reviewer":
        reviewer_pairing_case()
    elif mode == "exec-command-ordered":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 0\\nOutput:\\nsample\\n")
        emit({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id,
              "completedAtMs": 0, "item": {"id": "message-2", "type": "agentMessage", "text": "after"}}})
    elif mode == "exec-command-failed-turn":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: abc\\nWall time: 0.0 seconds\\n"
                 "Process exited with code 1\\nOriginal token count: 1\\nOutput:\\noops\\n")
    elif mode == "exec-command-interrupt":
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})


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
        assert params["capabilities"] == {"experimentalApi": True}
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
        else:
            expected["experimentalRawEvents"] = True
        if mode.startswith("tools-") and not resuming:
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
              "itemId": "message", "delta": "mock " if mode in ("telemetry-timed", "telemetry-rerouted")
              else "mock answer"}})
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
        elif mode in ("exec-command", "exec-command-output", "exec-command-dedupe", "exec-command-dedupe-alias",
                      "exec-command-dedupe-native-first", "exec-command-refused", "exec-command-aborted",
                      "exec-command-repeated", "exec-command-long-number", "exec-command-windows-exit",
                      "exec-command-negative-zero", "exec-command-stdout-lookalike",
                      "exec-command-bare-stdout", "exec-command-output-before-call", "exec-command-reviewer",
                      "exec-command-ordered", "exec-command-failed-turn", "exec-command-interrupt"):
            exec_command_items()
            if mode == "exec-command-failed-turn":
                completed("failed")
            elif mode != "exec-command-interrupt":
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
        elif mode == "telemetry-timed":
            def tokens(sent, cached, made):
                return {"inputTokens": sent, "cachedInputTokens": cached, "outputTokens": made,
                        "reasoningOutputTokens": 0, "totalTokens": sent + made}
            emit({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id,
                  "itemId": "message", "delta": "answer"}})
            # Reasoning delta streams measure generation time without adding visible text.
            for method, index, delta in (
                ("item/reasoning/summaryTextDelta", "summaryIndex", "think "),
                ("item/reasoning/summaryTextDelta", "summaryIndex", "more"),
                ("item/reasoning/textDelta", "contentIndex", "raw "),
                ("item/reasoning/textDelta", "contentIndex", "text"),
            ):
                emit({"method": method, "params": {"threadId": thread_id, "turnId": turn_id,
                      "itemId": "reasoning", index: 0, "delta": delta}})
            emit({"method": "thread/tokenUsage/updated", "params": {"threadId": thread_id, "turnId": turn_id,
                  "tokenUsage": {"last": tokens(75, 0, 25), "total": tokens(600, 0, 100),
                                 "modelContextWindow": 1000}}})
            # Wall time covers tool execution (there is none here) and must never become generation time.
            completed("completed", duration_ms=60000)
        elif mode == "telemetry-rerouted":
            def tokens(sent, cached, made):
                return {"inputTokens": sent, "cachedInputTokens": cached, "outputTokens": made,
                        "reasoningOutputTokens": 0, "totalTokens": sent + made}
            emit({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id,
                  "itemId": "message", "delta": "pre"}})
            emit({"method": "model/rerouted", "params": {"threadId": thread_id, "turnId": turn_id,
                  "fromModel": "opening-model", "toModel": "rerouted-model", "reason": "highRiskCyberActivity"}})
            emit({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id,
                  "itemId": "message", "delta": "answer"}})
            for method, index, delta in (
                ("item/reasoning/summaryTextDelta", "summaryIndex", "think "),
                ("item/reasoning/summaryTextDelta", "summaryIndex", "more"),
                ("item/reasoning/textDelta", "contentIndex", "raw "),
                ("item/reasoning/textDelta", "contentIndex", "text"),
            ):
                emit({"method": method, "params": {"threadId": thread_id, "turnId": turn_id,
                      "itemId": "reasoning", index: 0, "delta": delta}})
            emit({"method": "thread/tokenUsage/updated", "params": {"threadId": thread_id, "turnId": turn_id,
                  "tokenUsage": {"last": tokens(75, 0, 25), "total": tokens(600, 0, 100),
                                 "modelContextWindow": 1000}}})
            completed("completed", duration_ms=60000)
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
        assert mode in ("resume", "review-interrupt", "exec-command-interrupt") and params == {"threadId": thread_id, "turnId": turn_id}, request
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
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


async def test_raw_exec_abort_without_exit_code_is_a_failed_row(opening):
    events = await _turn_events("exec-command-aborted", opening)
    call_id = "codex:commandExecution:call-1"
    assert events[2] == ToolOutcome(call_id, "Wall time: 5.5 seconds\naborted by user", error=True)
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


async def test_raw_exec_windows_exit_code_is_a_failed_row(opening):
    events = await _turn_events("exec-command-windows-exit", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is True
    assert "Process exited with code -1073741819" in (outcome.text or "")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


async def test_raw_exec_negative_zero_exit_is_success(opening):
    events = await _turn_events("exec-command-negative-zero", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


async def test_raw_exec_stdout_exit_lookalike_is_not_a_failure(opening):
    events = await _turn_events("exec-command-stdout-lookalike", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert "Exit code: 1" in (outcome.text or "")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


async def test_raw_exec_bare_stdout_is_not_a_status_header(opening):
    events = await _turn_events("exec-command-bare-stdout", opening)
    outcome = events[2]
    assert isinstance(outcome, ToolOutcome)
    assert outcome.error is False
    assert (outcome.text or "").startswith("Process exited with code 1\nthis is stdout")
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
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
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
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
        TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model")),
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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
    assert events[-1] == TurnEnd("mock answer", telemetry=TurnTelemetry("opening-model"))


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
    assert events[-1] == TurnEnd("mock answerafter", telemetry=TurnTelemetry("opening-model"))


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
        TurnEnd("mock answer", interrupted=True),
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
    assert events[-1] == TurnEnd(error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True)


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
