"""Tests for ACP stdio transport, bounded stderr capture, and RPC error diagnostics."""

from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest

from zettcode.harness import AssistantText, HarnessUnavailable, OpenOptions, Prompt, TurnEnd, TurnTelemetry
from zettcode.harness_agy import lifecycle
from zettcode.harness_agy._rpc import RpcError, connect, sanitize_diagnostic

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX subprocess transport")


def _write_fake_agy(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-agy"
    script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_sanitize_diagnostic_strips_ansi_and_controls_and_bounds():
    raw = "\x1b[31mError:\x1b[0m bad\tinput\n\rnext\x07line"
    assert sanitize_diagnostic(raw) == "Error: bad input next line"
    assert sanitize_diagnostic(None) == ""
    assert sanitize_diagnostic(123) == ""
    assert sanitize_diagnostic("   \n\t  ") == ""
    bounded = sanitize_diagnostic("a" * 300, limit=20)
    assert len(bounded) <= 20 and bounded.endswith("…")


def test_rpc_error_preserves_sanitized_message():
    err = RpcError(-32000, "\x1b[31mAuth expired\x1b[0m\nplease login")
    assert err.code == -32000
    assert err.message == "Auth expired please login"
    assert "Auth expired please login" in str(err)
    assert "\x1b" not in str(err)

    bare = RpcError(-32603, None)
    assert bare.message == ""
    assert str(bare) == "AGY ACP request failed (-32603)"


async def test_stderr_capture_surfaces_tail_without_deadlock_on_large_output(tmp_path: Path) -> None:
    binary = _write_fake_agy(
        tmp_path,
        """
import sys
for i in range(400):
    sys.stderr.write(f"noise-line-{i:04d} " + ("x" * 600) + "\\n")
sys.stderr.write("\\x1b[31mFATAL: quota exhausted\\x1b[0m\\n")
sys.stderr.flush()
sys.exit(2)
""",
    )
    async with connect(str(binary), tmp_path, {}, lambda *_a: None) as rpc:
        with pytest.raises(HarnessUnavailable) as exc_info:
            await asyncio.wait_for(rpc.request("initialize", {"protocolVersion": 1}), timeout=5)
    message = str(exc_info.value)
    assert exc_info.value.kind == "connection"
    assert "stream closed" in message
    assert "exit 2" in message
    assert "FATAL: quota exhausted" in message
    assert "noise-line-0000" not in message
    assert "\x1b" not in message
    assert len(message) < 700


async def test_stderr_without_newlines_does_not_deadlock_and_keeps_tail(tmp_path: Path) -> None:
    binary = _write_fake_agy(
        tmp_path,
        """
import sys
sys.stderr.write("A" * 200_000 + "TAIL_SENTINEL")
sys.stderr.flush()
sys.exit(3)
""",
    )
    async with connect(str(binary), tmp_path, {}, lambda *_a: None) as rpc:
        with pytest.raises(HarnessUnavailable) as exc_info:
            await asyncio.wait_for(rpc.request("initialize", {"protocolVersion": 1}), timeout=5)
    message = str(exc_info.value)
    assert "exit 3" in message
    assert "TAIL_SENTINEL" in message
    assert len(message) < 700


async def test_large_stderr_during_live_multi_turn_subprocess_does_not_deadlock_and_reuses_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_log = tmp_path / "pids.log"
    binary = _write_fake_agy(
        tmp_path,
        f"""
import json, os, sys

with open({str(pid_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")

controls = {{"model": "picked", "thought_level": "low", "mode": "default"}}
def settings():
    return {{
        "configOptions": [
            {{
                "id": k,
                "type": "select",
                "currentValue": v,
                "options": [{{"name": opt, "value": opt}} for opt in opts],
            }}
            for k, v, opts in (
                ("model", controls["model"], ("picked",)),
                ("thought_level", controls["thought_level"], ("low",)),
                ("mode", controls["mode"], ("default", "auto")),
            )
        ]
    }}

def send(row):
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", **row}}) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    req = json.loads(raw)
    method = req.get("method")
    params = req.get("params", {{}})
    if method == "initialize":
        send({{
            "id": req["id"],
            "result": {{
                "protocolVersion": 1,
                "agentInfo": {{"name": "Fake AGY", "version": "1.6.4"}},
                "agentCapabilities": {{"sessionCapabilities": {{"resume": {{}}}}}},
            }},
        }})
    elif method == "session/new":
        send({{"id": req["id"], "result": {{"sessionId": "sid-real", **settings()}}}})
    elif method == "session/set_config_option":
        controls[params["configId"]] = params["value"]
        send({{"id": req["id"], "result": settings()}})
    elif method == "session/prompt":
        # Emit >128KB of stderr on every turn to ensure async draining prevents pipe deadlock.
        sys.stderr.write(("warn " * 30_000) + "\\n")
        sys.stderr.flush()
        text = params["prompt"][0]["text"]
        send({{
            "method": "session/update",
            "params": {{
                "sessionId": "sid-real",
                "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": f"echo:{{text}}"}}}},
            }},
        }})
        send({{"id": req["id"], "result": {{"stopReason": "end_turn"}}}})
    elif method == "session/close":
        send({{"id": req["id"], "result": {{}}}})
        break
""",
    )
    monkeypatch.setattr(lifecycle, "_launch", lambda: (str(binary), {}))
    async with lifecycle.AgyHarness().open(OpenOptions("host", tmp_path, vendor_managed_tools=True)) as conv:
        turn1 = [e async for e in conv.turn(Prompt("one"))]
        turn2 = [e async for e in conv.turn(Prompt("two"))]
    assert turn1 == [
        AssistantText("echo:one"),
        TurnEnd(text="echo:one", telemetry=TurnTelemetry("picked", "low"), stop_reason="end_turn"),
    ]
    assert turn2 == [
        AssistantText("echo:two"),
        TurnEnd(text="echo:two", telemetry=TurnTelemetry("picked", "low"), stop_reason="end_turn"),
    ]
    pids = pid_log.read_text(encoding="utf-8").splitlines()
    assert len(pids) == 1
