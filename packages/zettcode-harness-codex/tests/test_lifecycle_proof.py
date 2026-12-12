"""Exercise the pinned SDK against a fake app-server, not an exposed harness."""

from __future__ import annotations

import asyncio
import sys

import pytest
from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, InvalidParamsError, Sandbox
from openai_codex.models import AgentMessageDeltaNotification
from openai_codex.types import TurnCompletedNotification, TurnStatus

from zettcode.harness import AssistantText, TurnEnd

# Fail if a lifecycle request omits the explicit restriction (or if resume falls back to start).
_SERVER = """
import json
import sys

mode, cwd = sys.argv[1:]
thread_id = "vendor-thread"
turn_id = "vendor-turn"


def reply(result):
    print(json.dumps({"id": request["id"], "result": result}), flush=True)


def notify(method, params):
    print(json.dumps({"method": method, "params": params}), flush=True)


def turn(status):
    return {"id": turn_id, "items": [], "status": status}


for line in sys.stdin:
    request = json.loads(line)
    params = request.get("params", {})
    method = request["method"]
    if method == "initialize":
        reply({"userAgent": "codex/0.174.0"})
    elif method == "initialized":
        pass
    elif method in ("thread/start", "thread/resume"):
        assert method == ("thread/start" if mode == "start" else "thread/resume")
        assert params["approvalPolicy"] == "never" and params["sandbox"] == "read-only", params
        assert params["cwd"] == cwd and params["model"] == "opening-model", params
        if mode != "start":
            assert params["threadId"] == ("missing-thread" if mode == "missing" else thread_id)
        if mode == "missing":
            print(json.dumps({"id": request["id"], "error": {"code": -32602, "message": "thread not found"}}),
                  flush=True)
            continue
        reply({"approvalPolicy": "never", "approvalsReviewer": "user", "cwd": cwd,
               "model": "opening-model", "modelProvider": "openai",
               "sandbox": {"type": "readOnly", "networkAccess": False},
               "thread": {"id": thread_id, "sessionId": "vendor-session", "createdAt": 0, "updatedAt": 0,
                          "cliVersion": "0.174.0", "cwd": cwd, "ephemeral": False, "modelProvider": "openai",
                          "preview": "", "source": "appServer", "status": {"type": "idle"}, "turns": []}})
    elif method == "turn/start":
        assert params["approvalPolicy"] == "never", params
        assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}, params
        assert params["cwd"] == cwd and params["threadId"] == thread_id, params
        assert params["input"][0]["text"] == "mock prompt", params
        reply({"turn": turn("inProgress")})
        notify("item/agentMessage/delta", {"threadId": thread_id, "turnId": turn_id,
                                         "itemId": "message", "delta": "mock answer"})
        if mode == "start":
            notify("turn/completed", {"threadId": thread_id, "turn": turn("completed")})
    elif method == "turn/interrupt":
        assert mode == "resume" and params == {"threadId": thread_id, "turnId": turn_id}, params
        reply({})
        notify("turn/completed", {"threadId": thread_id, "turn": turn("interrupted")})
    else:
        raise AssertionError(request)
"""


@pytest.mark.usefixtures("reap_fake_server_on_eof")
@pytest.mark.parametrize("mode", ["start", "resume", "missing"])
async def test_sdk_lifecycle_only_against_fake_app_server(tmp_path, mode):
    async def exercise():
        client = AsyncCodex(
            CodexConfig(launch_args_override=(sys.executable, "-u", "-c", _SERVER, mode, str(tmp_path)))
        )
        try:
            opening = dict(
                cwd=str(tmp_path), model="opening-model", sandbox=Sandbox.read_only, approval_mode=ApprovalMode.deny_all
            )
            if mode == "missing":
                with pytest.raises(InvalidParamsError, match="thread not found"):
                    await client.thread_resume("missing-thread", **opening)
                return
            if mode == "start":
                thread = await client.thread_start(**opening)
            else:
                thread = await client.thread_resume("vendor-thread", **opening)
            assert thread.id == "vendor-thread"
            handle = await thread.turn(
                "mock prompt", cwd=str(tmp_path), sandbox=Sandbox.read_only, approval_mode=ApprovalMode.deny_all
            )
            events = []
            async for event in handle.stream():
                payload = event.payload
                if isinstance(payload, AgentMessageDeltaNotification):
                    assert payload.thread_id == thread.id and payload.turn_id == handle.id
                    events.append(AssistantText(payload.delta))
                    if mode == "resume":
                        await handle.interrupt()
                elif isinstance(payload, TurnCompletedNotification):
                    assert payload.thread_id == thread.id and payload.turn.id == handle.id
                    assert payload.turn.status in (TurnStatus.completed, TurnStatus.interrupted)
                    events.append(TurnEnd(interrupted=payload.turn.status == TurnStatus.interrupted))
            assert events == [AssistantText("mock answer"), TurnEnd(interrupted=mode == "resume")]
        finally:
            await client.close()

    await asyncio.wait_for(exercise(), timeout=10)
