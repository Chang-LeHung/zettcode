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
    assert 'sandbox_mode="read-only"' in config and 'approval_policy="never"' in config
    cwd = str(Path.cwd())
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
            assert not opened and params == {"includeHidden": False}
            reply(
                {
                    "data": [
                        {
                            "id": MODEL,
                            "model": MODEL,
                            "displayName": "Fake Codex model",
                            "description": "",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [],
                            "isDefault": True,
                            "hidden": False,
                        }
                    ]
                }
            )
        elif method == "config/read":
            assert not opened and params in ({}, {"cwd": cwd})
            reply(
                {
                    "config": {
                        "mcp_servers": {},
                        "web_search": "disabled",
                        "orchestrator": {"mcp": {"enabled": False}},
                        "features": dict.fromkeys(FEATURES, False),
                    },
                    "origins": {},
                }
            )
        elif method == "configRequirements/read":
            assert not opened and not params
            reply({"requirements": None})
        elif method in ("thread/start", "thread/resume"):
            assert not opened
            assert (params["cwd"], params["sandbox"], params["approvalPolicy"], params["approvalsReviewer"]) == (
                cwd,
                "read-only",
                "never",
                "user",
            )
            assert params.get("model") == MODEL
            if method == "thread/resume":
                assert params["threadId"] == THREAD and "dynamicTools" not in params
                if not rollout.is_file():
                    emit({"id": request["id"], "error": {"code": -32600, "message": "no rollout found"}})
                    continue
                tools = set(json.loads(registrations.read_text())) if registrations.exists() else set()
            else:
                tools = {tool["name"] for tool in params.get("dynamicTools", [])}
                registrations.write_text(json.dumps(sorted(tools)))
            opened = True
            reply(
                {
                    "approvalPolicy": "never",
                    "approvalsReviewer": "user",
                    "cwd": cwd,
                    "model": MODEL,
                    "modelProvider": "openai",
                    "sandbox": {"type": "readOnly", "networkAccess": False},
                    "thread": {
                        "id": THREAD,
                        "sessionId": "vendor-session",
                        "createdAt": 0,
                        "updatedAt": 0,
                        "cliVersion": "0.174.0",
                        "cwd": cwd,
                        "ephemeral": False,
                        "modelProvider": "openai",
                        "preview": "",
                        "source": "appServer",
                        "status": {"type": "idle"},
                        "turns": [],
                    },
                }
            )
        elif method == "turn/start":
            assert opened and not active
            assert (params["threadId"], params["cwd"], params["approvalPolicy"], params["approvalsReviewer"]) == (
                THREAD,
                cwd,
                "never",
                "user",
            )
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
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
