"""Stateful fake bundled Codex App Server for public-entry-point tests.

It runs in a separate process and accepts only the expected App Server stdio calls. The only durable fake
vendor state is a rollout marker in the isolated CODEX_HOME. A transcript or ZettCode session ID cannot substitute
for this marker or for the vendor thread ID.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

MODEL = "fake-codex-model"
THREAD = "mock-vendor-thread"
REVIEW_COMMAND = "/bin/echo 'local review nonce'"
REVIEW_PROMPT = "test foreground local interactions"
FEATURES = (
    "hooks",
    "plugins",
    "apps",
    "browser_use",
    "computer_use",
    "multi_agent",
    "multi_agent_v2",
    "remote_plugin",
    "skill_mcp_dependency_install",
    "agent_message_board_mcp",
    "default_mode_request_user_input",
)
REFUSALS = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "mcpServer/elicitation/request": {"action": "decline"},
}


def make_bundle(directory: Path) -> None:
    """Override only the SDK's bundled executable lookup, including in descendant interpreters."""
    executable = directory / "fake-codex"
    command = shlex.join([sys.executable, "-u", __file__])
    executable.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
    executable.chmod(0o700)
    (directory / "codex_cli_bin.py").write_text(
        "from pathlib import Path\n\n"
        "def bundled_codex_path():\n    return Path(__file__).with_name('fake-codex')\n\n"
        "def bundled_path_dir():\n    return None\n",
        encoding="utf-8",
    )


def serve() -> None:
    config = sys.argv[1:]
    assert config[-3:] == ["app-server", "--listen", "stdio://"], config
    workspace_write = 'sandbox_mode="workspace-write"' in config
    sandbox_mode = "workspace-write" if workspace_write else "read-only"
    policy = "on-request" if workspace_write else "never"
    reviewer = "auto_review" if workspace_write else "user"
    assert [option for option in config if option.startswith("sandbox_mode=")] == [f'sandbox_mode="{sandbox_mode}"']
    assert [option for option in config if option.startswith("approval_policy=")] == [f'approval_policy="{policy}"']
    sandbox = {"type": "workspaceWrite" if workspace_write else "readOnly", "networkAccess": False}
    if workspace_write:
        sandbox.update(writableRoots=[], excludeTmpdirEnvVar=True, excludeSlashTmp=True)
    cwd = str(Path.cwd().resolve())
    home = Path(os.environ["CODEX_HOME"])
    rollout = home / "rollout"
    trace = home / "wire.jsonl"
    registrations = home / "dynamic-tools.json"
    tools: set[str] = set()
    opened = False
    active = ""
    next_turn = 0

    def record(**value: object) -> None:
        with trace.open("a", encoding="utf-8") as file:
            print(json.dumps({"pid": os.getpid(), **value}), file=file)

    def emit(value: dict) -> None:
        print(json.dumps(value), flush=True)

    def reply(value: dict) -> None:
        emit({"id": request["id"], "result": value})

    def complete(status: str) -> None:
        nonlocal active
        turn = {"id": active, "items": [], "status": status}
        if status == "interrupted":
            turn["error"] = {"message": "simulated interruption diagnostic"}
        emit({"method": "turn/completed", "params": {"threadId": THREAD, "turn": turn}})
        active = ""

    def interaction(ident: str, method: str, params: dict, expected: dict) -> None:
        emit({"id": ident, "method": method, "params": {"threadId": THREAD, "turnId": active, **params}})
        response = json.loads(sys.stdin.readline())
        assert response == {"id": ident, "result": expected}, response
        record(interaction=ident, result=response["result"])
        emit({"method": "serverRequest/resolved", "params": {"threadId": THREAD, "requestId": ident}})

    def local_interactions() -> None:
        for ident in ("allow-once", "deny", "dismiss", "dismiss-burst"):
            item = {
                "id": ident,
                "type": "commandExecution",
                "source": "agent",
                "cwd": cwd,
                "status": "inProgress",
                "commandActions": [],
                "processId": None,
                "command": REVIEW_COMMAND,
            }
            emit(
                {
                    "method": "item/started",
                    "params": {"threadId": THREAD, "turnId": active, "startedAtMs": 1, "item": item},
                }
            )
            allowed = ident == "allow-once"
            interaction(
                ident,
                "item/commandExecution/requestApproval",
                {
                    "itemId": ident,
                    "command": REVIEW_COMMAND,
                    "cwd": cwd,
                    "reason": "Isolated local review fixture",
                    "startedAtMs": 1,
                    "kind": "command",
                    "environmentId": "local",
                    "availableDecisions": ["accept", "acceptForSession", "decline"],
                },
                {"decision": "accept" if allowed else "decline"},
            )
            emit(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": THREAD,
                        "turnId": active,
                        "completedAtMs": 2,
                        "item": {**item, "status": "completed" if allowed else "declined"},
                    },
                }
            )
        interaction(
            "plan-choice",
            "item/tool/requestUserInput",
            {
                "itemId": "plan-question",
                "isBlocking": True,
                "questions": [
                    {
                        "id": "approach",
                        "header": "Approach",
                        "question": "Which approach should the plan use?",
                        "isSecret": False,
                        "isOther": False,
                        "options": [
                            {"label": "Alpha", "description": "First approach"},
                            {"label": "Beta", "description": "Second approach"},
                        ],
                    }
                ],
            },
            {"answers": {"approach": {"answers": ["Beta"]}}},
        )
        interaction(
            "no-host-tool",
            "item/tool/call",
            {"callId": "no-host-tool", "tool": "send_message", "arguments": {"to": "unused", "message": "nonce"}},
            {
                "success": False,
                "contentItems": [
                    {
                        "type": "inputText",
                        "text": "This Codex connection does not support client-side requests of this type.",
                    }
                ],
            },
        )

    effort = None
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        params = request.get("params", {})
        record(method=method, params=params)
        if method == "initialize":
            reply({"userAgent": "codex/0.174.0"})
        elif method == "initialized":
            pass
        elif method == "model/list":
            if opened:
                assert effort is not None and params == {"includeHidden": False, "modelProvider": "openai"}
            else:
                assert params == {"includeHidden": False}
            reply(
                {
                    "data": [
                        {
                            "id": MODEL,
                            "model": MODEL,
                            "displayName": "Fake Codex model",
                            "description": "",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [{"reasoningEffort": "high", "description": "High"}],
                            "isDefault": True,
                            "hidden": False,
                        }
                    ]
                }
            )
        elif method == "config/read":
            base = {"includeLayers": True} if workspace_write else {}
            assert not opened and params in (base, {**base, "cwd": cwd}, {"cwd": cwd})
            result = {
                "config": {
                    "mcp_servers": {},
                    "web_search": "disabled",
                    "orchestrator": {"mcp": {"enabled": False}},
                    "features": dict.fromkeys(FEATURES, False),
                },
                "origins": {},
            }
            if params.get("includeLayers"):
                layers = [
                    {"type": "user", "file": str(home / "config.toml")},
                    {"type": "system", "file": str(home / "system" / "config.toml")},
                ]
                if "cwd" in params:
                    layers.append({"type": "project", "dotCodexFolder": str(Path(cwd) / ".codex")})
                result["layers"] = [{"name": name, "version": "1", "config": {}} for name in layers]
            reply(result)
        elif method == "configRequirements/read":
            assert not opened and not params
            reply({"requirements": None})
        elif method in ("thread/start", "thread/resume"):
            assert not opened
            assert (params["cwd"], params["sandbox"], params["approvalPolicy"], params["approvalsReviewer"]) == (
                cwd,
                sandbox_mode,
                policy,
                reviewer,
            )
            assert params.get("model") == MODEL
            effort = "high" if "config" in params else None
            if effort is not None:
                assert params["config"] == {"model_reasoning_effort": effort}
            ephemeral = params.get("ephemeral", False)
            if method == "thread/resume":
                assert params["threadId"] == THREAD and "dynamicTools" not in params and not ephemeral
                if not rollout.is_file():
                    emit({"id": request["id"], "error": {"code": -32600, "message": "no rollout found"}})
                    continue
                tools = set(json.loads(registrations.read_text())) if registrations.exists() else set()
            else:
                tools = {tool["name"] for tool in params.get("dynamicTools", [])}
                if not ephemeral:
                    registrations.write_text(json.dumps(sorted(tools)))
            opened = True
            reply(
                {
                    "approvalPolicy": policy,
                    "approvalsReviewer": reviewer,
                    "cwd": cwd,
                    "model": MODEL,
                    "modelProvider": "openai",
                    "reasoningEffort": effort,
                    "sandbox": sandbox,
                    "thread": {
                        "id": THREAD,
                        "sessionId": "vendor-session",
                        "createdAt": 0,
                        "updatedAt": 0,
                        "cliVersion": "0.174.0",
                        "cwd": cwd,
                        "ephemeral": ephemeral,
                        "modelProvider": "openai",
                        "preview": "",
                        "source": "appServer",
                        "status": {"type": "idle"},
                        "turns": [],
                    },
                }
            )
        elif method == "turn/start":
            assert opened and not active and not ephemeral
            assert (params["threadId"], params["cwd"], params["approvalPolicy"], params["approvalsReviewer"]) == (
                THREAD,
                cwd,
                policy,
                reviewer,
            )
            assert params["sandboxPolicy"] == sandbox
            assert params.get("effort") == effort
            assert len(params["input"]) == 1 and params["input"][0]["type"] == "text"
            prompt = params["input"][0]["text"]
            rollout.touch()
            next_turn += 1
            active = f"vendor-turn-{next_turn}"
            reply({"turn": {"id": active, "items": [], "status": "inProgress"}})
            if prompt == "unsupported request":
                emit({"id": "unsupported", "method": "future/requestApproval", "params": {}})
                # Record any response (including a fabricated success); a closed stdin or SIGTERM is acceptable.
                if received := sys.stdin.readline():
                    record(unsupported_reply=json.loads(received))
                return
            if "send-nonce:" in prompt:
                assert tools == {"list_sessions", "list_groups", "send_message"}, tools
                destination, target, message = prompt.split("send-nonce:", 1)[1].strip().split(" ", 2)
                emit(
                    {
                        "id": "outbound-tool",
                        "method": "item/tool/call",
                        "params": {
                            "threadId": THREAD,
                            "turnId": active,
                            "callId": "outbound-tool",
                            "tool": "send_message",
                            "arguments": {destination: target, "message": message, "mode": "followup"},
                        },
                    }
                )
                result = json.loads(sys.stdin.readline())
                assert result["id"] == "outbound-tool" and result["result"]["success"] is True, result
                record(proactive_tool=result["result"])
            if prompt == REVIEW_PROMPT:
                assert not tools, tools
                local_interactions()
            if prompt == "test denials":
                for index, (approval, expected) in enumerate(REFUSALS.items()):
                    ident = f"approval-{index}"
                    emit({"id": ident, "method": approval, "params": {"threadId": THREAD, "turnId": active}})
                    response = json.loads(sys.stdin.readline())
                    assert response == {"id": ident, "result": expected}, response
                    record(denied=approval)
            emit(
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": THREAD,
                        "turnId": active,
                        "itemId": "assistant",
                        "delta": f"Fake reply: {prompt}",
                    },
                }
            )
            if prompt != "wait for interrupt":
                complete("completed")
        elif method == "turn/interrupt":
            assert active and params == {"threadId": THREAD, "turnId": active}
            complete("interrupted")  # completion and RPC acknowledgement are distinct messages
            reply({})
        else:
            raise AssertionError(request)


if __name__ == "__main__":
    serve()
