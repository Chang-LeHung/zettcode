"""Fake Codex App Server spoken to by test_lifecycle.py, launched as a script so Windows never puts its source on the command line.

The script body is kept verbatim, so lint and the formatter opt out below.
"""

# ruff: noqa: B020
# fmt: off
import json
import sys
import time
from pathlib import Path

mode, cwd, mcp_override = sys.argv[1:]
thread_id = "vendor-thread"
turn_number = 0
workspace_write = mode.startswith("review-")
auto_read_only = mode == "auto-read-only"
plan = mode.startswith("plan-")
resuming = mode in ("resume", "missing", "wrong-id", "mcp-resume", "tools-resume", "legacy-resume",
                    "effort-resume", "effort-coerced", "effort-alternate", "plan-effort-resume", "telemetry-resume")
effort = ("high" if resuming else "low") if mode.startswith("effort-") or "-effort" in mode else None
review = workspace_write or auto_read_only
policy = "on-request" if review else "never"
reviewer = "auto_review" if review else "user"
sandbox = {"type": "workspaceWrite" if workspace_write else "readOnly", "networkAccess": False}
if workspace_write:
    sandbox.update({"writableRoots": [], "excludeTmpdirEnvVar": True, "excludeSlashTmp": True})


def emit(message):
    print(json.dumps(message), flush=True)


def reply(result):
    emit({"id": request["id"], "result": result})


def completed(status, *, wrong_thread=False, items=(), duration_ms=None, error=None):
    turn = {"id": turn_id, "items": items, "status": status}
    if duration_ms is not None:
        turn["durationMs"] = duration_ms
    if error is not None:
        turn["error"] = error
    elif status == "interrupted":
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
    succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "  sample\n"}
    failed = {**base, "id": "failed", "status": "failed", "exitCode": 2, "aggregatedOutput": "oops\n"}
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
        succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "sample\n"}
        notify_item("started", started)
        notify_item("completed", succeeded)
    raw_item({"type": "function_call_output", "call_id": call_id, "output": output})


def reviewer_pairing_case():
    # raw A, then a distinct native B with the same command, then raw B. Exact IDs must win.
    raw_item({"type": "function_call", "call_id": "call-A", "name": "exec_command",
              "arguments": json.dumps({"cmd": "cat sample.txt"})})
    b_started = command_item("call-B", "cat sample.txt", "inProgress")
    b_failed = {**b_started, "status": "failed", "exitCode": 1, "aggregatedOutput": "B failed\n"}
    notify_item("started", b_started)
    notify_item("completed", b_failed)
    raw_item({"type": "function_call", "call_id": "call-B", "name": "exec_command",
              "arguments": json.dumps({"cmd": "cat sample.txt"})})
    raw_item({"type": "function_call_output", "call_id": "call-B",
              "output": "Chunk ID: b\nWall time: 0.0 seconds\nProcess exited with code 1\n"
                        "Original token count: 2\nOutput:\nB failed\n"})
    raw_item({"type": "function_call_output", "call_id": "call-A",
              "output": "Chunk ID: a\nWall time: 0.0 seconds\nProcess exited with code 0\n"
                        "Original token count: 2\nOutput:\nA ok\n"})


def exec_command_items():
    if mode == "exec-command":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOriginal token count: 1\nOutput:\nsample\n")
    elif mode == "exec-command-output":
        raw_exec("call-1", "printf sample", "Chunk ID: abc\nWall time: 0.05 seconds\n"
                 "Process exited with code 7\nFinal output:\nsample\n", workdir=str(Path(cwd) / "subdir"))
    elif mode == "exec-command-dedupe":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOriginal token count: 1\nOutput:\nsample\n", item_id="call-1")
    elif mode == "exec-command-dedupe-native-first":
        started = command_item("call-1", "cat sample.txt", "inProgress")
        succeeded = {**started, "status": "completed", "exitCode": 0, "aggregatedOutput": "sample\n"}
        notify_item("started", started)
        notify_item("completed", succeeded)
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})
        raw_item({"type": "function_call_output", "call_id": "call-1",
                  "output": "Chunk ID: 1\nWall time: 0.0 seconds\nProcess exited with code 0\n"
                            "Original token count: 1\nOutput:\nsample\n"})
    elif mode == "exec-command-dedupe-alias":
        raw_exec("model-call-1", "cat sample.txt", "Chunk ID: 1\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOriginal token count: 1\nOutput:\nsample\n",
                 item_id="vendor-call-1")
    elif mode == "exec-command-refused":
        raw_exec("call-1", "cat /root/secret", "Chunk ID: abc\nWall time: 0.0 seconds\n"
                 "Process exited with code 1\nOriginal token count: 9\nOutput:\n"
                 "cat: /root/secret: Operation not permitted\n")
    elif mode == "exec-command-aborted":
        raw_exec("call-1", "sleep 30", "Wall time: 5.5 seconds\naborted by user")
    elif mode == "exec-command-repeated":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOutput:\nsample\n")
        raw_exec("call-2", "cat sample.txt", "Chunk ID: 2\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOutput:\nsample\n")
    elif mode == "exec-command-long-number":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: abc\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOriginal token count: 1\nOutput:\n"
                 "Exit code: " + "9" * 5000 + "\n")
        raw_exec("call-2", "cat sample.txt", "Chunk ID: def\nWall time: 0.0 seconds\n"
                 "Process exited with code " + "9" * 5000 + "\nOutput:\nok\n")
    elif mode == "exec-command-windows-exit":
        raw_exec("call-1", "crash", "Chunk ID: win\nWall time: 0.0 seconds\n"
                 "Process exited with code -1073741819\nOriginal token count: 1\nOutput:\ncrash\n")
    elif mode == "exec-command-negative-zero":
        raw_exec("call-1", "true", "Chunk ID: zero\nWall time: 0.0 seconds\n"
                 "Process exited with code -0\nOutput:\n")
    elif mode == "exec-command-stdout-lookalike":
        raw_exec("call-1", "poll", "Chunk ID: abc\nWall time: 0.1 seconds\n"
                 "Process running with session ID 7\nOutput:\nExit code: 1\n")
    elif mode == "exec-command-bare-stdout":
        raw_exec("call-1", "cat sample.txt", "Process exited with code 1\nthis is stdout\n")
    elif mode == "exec-command-output-before-call":
        raw_item({"type": "function_call_output", "call_id": "call-1",
                  "output": "Chunk ID: abc\nWall time: 0.0 seconds\nProcess exited with code 0\n"
                            "Output:\nsample\n"})
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})
    elif mode == "exec-command-reviewer":
        reviewer_pairing_case()
    elif mode == "exec-command-ordered":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: 1\nWall time: 0.0 seconds\n"
                 "Process exited with code 0\nOutput:\nsample\n")
        emit({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id,
              "completedAtMs": 0, "item": {"id": "message-2", "type": "agentMessage", "text": "after"}}})
    elif mode == "exec-command-failed-turn":
        raw_exec("call-1", "cat sample.txt", "Chunk ID: abc\nWall time: 0.0 seconds\n"
                 "Process exited with code 1\nOriginal token count: 1\nOutput:\noops\n")
    elif mode == "exec-command-interrupt":
        raw_item({"type": "function_call", "call_id": "call-1", "name": "exec_command",
                  "arguments": json.dumps({"cmd": "cat sample.txt"})})


def check_interaction():
    interaction_id = 100 + turn_number
    params = {"threadId": thread_id, "turnId": turn_id, "itemId": "interaction-item"}
    if review:
        method = "item/commandExecution/requestApproval"
        amendment = ["/bin/echo", "nonce"]
        decisions = ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": amendment}}, "cancel"]
        if mode == "review-full-turns":
            decisions.insert(1, "acceptForSession")
        params.update({"command": "/bin/echo nonce", "cwd": cwd, "reason": "Isolated fixture", "startedAtMs": 1,
            "kind": "command", "environmentId": "local", "proposedExecpolicyAmendment": amendment,
            "availableDecisions": decisions})
        if mode == "review-extra-field":
            params["futureApprovalField"] = {"kind": "unknown"}
        if mode != "review-missing-item":
            emit({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "startedAtMs": 1,
                "item": {"id": "interaction-item", "type": "commandExecution", "source": "agent", "cwd": cwd,
                         "status": "inProgress", "commandActions": [], "processId": None,
                         "command": "/bin/echo other" if mode == "review-scope" else params["command"]}}})
        if mode == "review-auto-notifications":
            action = {"type": "command", "command": "/bin/echo nonce", "cwd": cwd, "source": "shell"}
            emit({"method": "item/autoApprovalReview/started", "params": {"threadId": thread_id,
                "turnId": turn_id, "reviewId": "review-1", "targetItemId": "interaction-item", "startedAtMs": 1,
                "action": action, "review": {"status": "inProgress", "riskLevel": "low"}}})
            emit({"method": "item/autoApprovalReview/completed", "params": {"threadId": thread_id,
                "turnId": turn_id, "reviewId": "review-1", "targetItemId": "interaction-item", "startedAtMs": 1,
                "completedAtMs": 2, "decisionSource": "agent", "action": action,
                "review": {"status": "approved", "riskLevel": "low"}}})
            emit({"method": "autoApprovalReview/strictReviewRequired", "params": {"threadId": thread_id,
                "turnId": turn_id, "startedAtMs": 1}})
            emit({"method": "guardianWarning", "params": {"threadId": thread_id, "message": "fixture warning"}})
        if mode == "review-network" or mode == "review-network-deny":
            params["networkApprovalContext"] = {"host": "localhost", "protocol": "https"}
            params["proposedNetworkPolicyAmendments"] = [{"action": "allow", "host": "localhost"}]
        elif mode == "review-network-invalid":
            params["networkApprovalContext"] = {"host": "localhost", "protocol": "ftp"}
        elif mode in ("review-additional-perms", "review-additional-perms-deny"):
            params["additionalPermissions"] = {"fileSystem": {"write": ["/tmp/out"]}, "network": {"enabled": True}}
        elif mode == "review-additional-perms-invalid":
            params["additionalPermissions"] = {"unknownScope": True}
        elif mode == "review-network-and-perms":
            params["networkApprovalContext"] = {"host": "api.example.com", "protocol": "https"}
            params["additionalPermissions"] = {"network": {"enabled": True}}
        elif mode == "review-session":
            params["availableDecisions"] = ["acceptForSession", "decline"]
        elif mode == "review-stale":
            params["turnId"] = "previous-turn"
        elif mode == "review-file":
            method = "item/fileChange/requestApproval"
            params = {"threadId": thread_id, "turnId": turn_id, "itemId": "file", "startedAtMs": 1}
        elif mode in (
            "review-file-accept",
            "review-file-decline",
            "review-file-full",
            "review-file-grant-root",
            "review-file-extra-field",
            "review-file-patch-updated",
            "review-file-patch-withdraw",
        ):
            method = "item/fileChange/requestApproval"
            change = {
                "path": str(Path(cwd) / "hello.py"),
                "kind": {"type": "update", "move_path": None},
                "diff": "@@ -1 +1 @@\n-old\n+new\n",
            }
            emit({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "startedAtMs": 1,
                "item": {"id": "file-item", "type": "fileChange", "status": "inProgress", "changes": [change]}}})
            if mode == "review-file-patch-updated":
                updated = {**change, "diff": "@@ -1 +1 @@\n-old\n+updated\n"}
                emit({"method": "item/fileChange/patchUpdated", "params": {"threadId": thread_id, "turnId": turn_id,
                    "itemId": "file-item", "changes": [updated]}})
            params = {"threadId": thread_id, "turnId": turn_id, "itemId": "file-item", "startedAtMs": 1,
                      "reason": "Update hello.py"}
            if mode == "review-file-grant-root":
                params["grantRoot"] = str(Path(cwd) / "subdir")
            if mode == "review-file-extra-field":
                params["futureField"] = True
        elif mode == "review-permissions":
            method = "item/permissions/requestApproval"
    else:
        method = "item/tool/requestUserInput"
        params.update({"isBlocking": True, "questions": [{"id": "fixture", "header": "Pick",
            "question": "Which option?", "isSecret": mode == "plan-secret", "isOther": False,
            "options": [{"label": "Alpha", "description": "First option"}]}]})
        if mode == "plan-extra-field":
            params["futureQuestionField"] = {"kind": "unknown"}
    if mode == "plan-request-budget":
        # Even requests refused without opening a presenter count toward the connection budget.
        for ident in range(4096):
            emit({"method": method, "id": ident, "params": {**params, "isBlocking": False}})
            assert json.loads(sys.stdin.readline()) == {"id": ident, "result": {"answers": {}}}
        emit({"method": method, "id": 4096, "params": params})
        assert not sys.stdin.readline(), "budget exhaustion must close without accepting a new request"
        return
    emit({"method": method, "id": interaction_id, "params": params})
    if mode == "review-file-patch-withdraw" and turn_number == 1:
        for _ in range(400):
            if Path(cwd, "review-open").exists():
                break
            time.sleep(.01)
        else:
            raise AssertionError("fixture did not see a host interaction")
        emit({"method": "item/fileChange/patchUpdated", "params": {"threadId": thread_id, "turnId": turn_id,
            "itemId": "file-item", "changes": [{"path": str(Path(cwd) / "hello.py"),
            "kind": {"type": "update", "move_path": None}, "diff": "@@ -1 +1 @@\n-old\n+changed\n"}]}})
        # The superseded request must receive an explicit decline, and a fresh request for the updated patch must be reviewable.
        superseded = json.loads(sys.stdin.readline())
        assert superseded == {"id": interaction_id, "result": {"decision": "decline"}}, superseded
        re_id = interaction_id + 100
        emit({"method": method, "id": re_id, "params": params})
        re_response = json.loads(sys.stdin.readline())
        assert re_response == {"id": re_id, "result": {"decision": "accept"}}, re_response
        return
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
    if review:
        if mode == "review-permissions":
            result = {"permissions": {}, "scope": "turn"}
        elif mode in ("review-full-turns", "review-file-full"):
            result = {"decision": "acceptForSession" if turn_number == 1 else "accept"}
        elif mode == "auto-read-only":
            result = {"decision": "accept"}
        else:
            accepted_modes = (
                "review-accept",
                "review-full",
                "review-auto-notifications",
                "review-network",
                "review-additional-perms",
                "review-network-and-perms",
                "review-file-accept",
                "review-file-grant-root",
                "review-file-patch-updated",
            )
            result = {"decision": "accept" if mode in accepted_modes else "decline"}
    else:
        result = {"answers": {"fixture": {"answers": ["Alpha"]}}} if mode in (
            "plan-answer", "plan-withdraw", "plan-terminal", "plan-effort-resume"
        ) else {"answers": {}}
    assert response == {"id": interaction_id, "result": result}, response
    emit({"method": "serverRequest/resolved", "params": {"threadId": thread_id, "requestId": interaction_id}})


def check_refusals():
    # Response shapes from `codex app-server generate-json-schema --experimental` (0.174+).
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
        if mode == "future-additive":
            reply({"userAgent": "codex/0.999.0",
                   "serverInfo": {"name": "codex-app-server", "version": "0.999.0", "futureServerField": True},
                   "platformFamily": "future", "platformOs": "future-os",
                   "futureInitializeField": {"nested": [1, 2]}})
        else:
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
                    "approvalPolicy": policy, "approvalsReviewer": reviewer,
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
        future = mode == "future-additive"
        thread = {"id": "other" if mode == "wrong-id" else thread_id, "sessionId": "vendor-session",
                  "createdAt": 0, "updatedAt": 0, "cliVersion": "0.999.0" if future else "0.174.0", "cwd": cwd,
                  "ephemeral": mode == "effort-probe", "modelProvider": provider, "preview": "", "source": "appServer",
                  "status": {"type": "idle"}, "turns": []}
        response = {"approvalPolicy": "on-request" if mode == "approval-policy" else policy,
                    "approvalsReviewer": reviewer, "cwd": cwd, "model": "opening-model", "modelProvider": provider,
                    "sandbox": effective,
                    "reasoningEffort": "low" if mode == "effort-coerced" else expected.get("config", {}).get("model_reasoning_effort"),
                    "thread": thread}
        if future:
            thread["futureThreadField"] = {"nested": True}
            response["futureThreadResponseField"] = True
        reply(response)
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
        full = mode in ("review-full-turns", "review-file-full") and turn_number >= 1
        expected = {"cwd": cwd,
                    "approvalPolicy": "never" if full else policy,
                    "approvalsReviewer": "user" if full else reviewer,
                    "sandboxPolicy": {"type": "dangerFullAccess"} if full else sandbox,
                    "threadId": thread_id,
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
        delta = {"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id,
                 "itemId": "message", "delta": "mock " if mode in ("telemetry-timed", "telemetry-rerouted")
                 else "mock answer"}}
        if mode == "future-additive":
            delta["params"]["futureDeltaField"] = {"nested": [1, 2]}
        emit(delta)
        status = "completed" if mode == "tools-terminal" else "inProgress"
        turn_payload = {"id": turn_id, "items": [], "status": status}
        start_response = {"turn": turn_payload}
        if mode == "future-additive":
            turn_payload["futureTurnField"] = {"nested": True}
            start_response["futureTurnStartResponseField"] = True
        reply(start_response)
        if mode.startswith("tools-"):
            check_host_tools()
            if mode == "tools-malformed":
                break
            if mode == "tools-interrupt":
                completed("interrupted")
                continue
        elif review or plan:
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
            sys.stdout.buffer.write(b"\xff\n")
            sys.stdout.buffer.flush()
            assert not sys.stdin.readline()
        elif mode == "failed":
            completed("failed")
        elif mode == "failed-rate-limit":
            if turn_number == 1:
                completed("failed", error={"message": "Rate limit exceeded; retry in 5s",
                                           "codexErrorInfo": "rateLimitExceeded"})
            else:
                completed("completed")
        elif mode == "failed-bad-request":
            if turn_number == 1:
                completed("failed", error={"message": "Invalid request payload",
                                           "codexErrorInfo": "badRequest"})
            else:
                completed("completed")
        elif mode == "failed-auth":
            completed("failed", error={"message": "Invalid API key", "codexErrorInfo": "unauthorized"})
        elif mode == "failed-connection":
            completed("failed", error={"message": "Upstream connection reset",
                                       "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}})
        elif mode == "failed-stream-429":
            if turn_number == 1:
                completed("failed", error={"message": "\x1b[31mToo many\x00 requests\x1b[0m\r\nretry soon",
                                           "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 429}}})
            else:
                completed("completed")
        elif mode == "failed-empty-message":
            completed("failed", error={"message": "   \x1b[0m\t  ", "codexErrorInfo": "sandboxError"})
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
        elif mode == "future-additive":
            # Future vendor versions may add notifications, item types and fields; none of these
            # require host action or approval.
            emit({"method": "future/telemetry", "params": {"threadId": thread_id, "turnId": turn_id,
                  "futureField": [1, 2, 3]}})
            emit({"method": "future/otherThread", "params": {"threadId": "other-thread", "turnId": turn_id,
                  "futureField": True}})
            emit({"method": "future/global", "params": {"value": 1}})
            emit({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id,
                  "startedAtMs": 0, "item": {"id": "future-item", "type": "futureItemType",
                  "payload": {"x": 1}}}})
            emit({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id,
                  "completedAtMs": 0, "futurePhaseField": True,
                  "item": {"id": "message", "type": "agentMessage", "text": "mock answer",
                           "futureItemField": {"nested": [1]}}}})
            emit({"method": "turn/completed", "params": {"threadId": thread_id, "futureCompletedField": True,
                  "turn": {"id": turn_id, "items": [{"id": "message", "type": "agentMessage",
                                                      "text": "mock answer",
                                                      "futureItemField": {"nested": True}}],
                           "status": "completed", "durationMs": 505,
                           "futureTurnField": {"nested": True}}}})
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
# fmt: on
