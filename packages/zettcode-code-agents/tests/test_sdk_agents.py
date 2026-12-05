"""Vendor SDK wiring and the messaging contract, without contacting a model."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ResultMessage
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from openai_codex import ApprovalMode, Sandbox

from zettcode.broker.models import Delivered, GroupDelivered, GroupInfo, Incoming, SendError
from zettcode.broker.protocol import PeerInfo
from zettcode.code_agents import CLAUDE, CODEX, CliAgent, CodexAgent, messaging, sdk
from zettcode.code_agents.config import resolve

PEER = PeerInfo("helper", "helper", "Helper", "", "idle", "zettcode", False)


@pytest.fixture(autouse=True)
def local_settings(tmp_path, monkeypatch):
    for prefix in ("ZETTCODE_CODEX", "ZETTCODE_CLAUDE"):
        for suffix in ("BIN", "ARGS", "RESUME_ARGS"):
            monkeypatch.delenv(f"{prefix}_{suffix}", raising=False)
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_DIR", str(tmp_path))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_CWD", str(tmp_path))
    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_TIMEOUT", raising=False)


async def test_codex_starts_and_resumes_with_the_same_sandbox_and_mcp_url(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text('{"permission":"read"}', encoding="utf-8")
    result = SimpleNamespace(final_response="answer")
    thread = SimpleNamespace(id="thread-id", run=AsyncMock(return_value=result))
    runtime = SimpleNamespace(thread_start=AsyncMock(return_value=thread), thread_resume=AsyncMock(return_value=thread))
    configs = []

    class FakeCodex:
        def __init__(self, config):
            configs.append(config)

        async def __aenter__(self):
            return runtime

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(sdk, "AsyncCodex", FakeCodex)
    agent = CliAgent("a", "Codex", CODEX)
    assert await agent._run("hello") == "answer"
    assert await agent._run("again") == "answer"
    options = {"cwd": str(tmp_path.resolve()), "sandbox": Sandbox.read_only, "approval_mode": ApprovalMode.deny_all}
    runtime.thread_start.assert_awaited_once_with(**options)
    runtime.thread_resume.assert_awaited_once_with("thread-id", **options)
    thread.run.assert_awaited_with("again", **options)
    assert configs[0].codex_bin is None
    assert configs[0].config_overrides[0].startswith('mcp_servers.zettcode.url="http://127.0.0.1:')
    assert configs[0].config_overrides != configs[1].config_overrides


async def test_claude_loads_the_sdk_tools_and_resumes_its_session(monkeypatch):
    calls = []

    async def query(*, prompt, options):
        calls.append((prompt, options))
        yield ResultMessage("success", 0, 0, False, 1, "claude-id", result="answer")

    monkeypatch.setattr(sdk, "query", query)
    agent = CliAgent("b", "Claude", CLAUDE)
    assert await agent._run("one") == "answer"
    assert await agent._run("two") == "answer"
    assert calls[0][1].resume is None and calls[1][1].resume == "claude-id"
    assert calls[0][1].mcp_servers["zettcode"]["url"].startswith("http://127.0.0.1:")
    assert "mcp__zettcode__send_message" in calls[1][1].allowed_tools


@pytest.mark.parametrize("missing", [True, False])
async def test_codex_restarts_only_when_the_saved_conversation_is_missing(monkeypatch, missing):
    detail = "no rollout found" if missing else "authorization failed"
    thread = SimpleNamespace(id="new-id", run=AsyncMock(return_value=SimpleNamespace(final_response="answer")))
    runtime = SimpleNamespace(
        thread_resume=AsyncMock(side_effect=sdk.JsonRpcError(-32600, detail)),
        thread_start=AsyncMock(return_value=thread),
    )

    @asynccontextmanager
    async def connect(config):
        yield runtime

    monkeypatch.setattr(sdk, "AsyncCodex", connect)
    saved = []
    if missing:
        assert await sdk.codex(resolve(CODEX), "hello", "old", "http://localhost", saved.append) == "answer"
        runtime.thread_start.assert_awaited_once()
        assert saved == ["new-id"]
    else:
        with pytest.raises(sdk.JsonRpcError, match=detail):
            await sdk.codex(resolve(CODEX), "hello", "old", "http://localhost", saved.append)
        runtime.thread_start.assert_not_awaited()
        assert saved == []


@pytest.mark.parametrize("missing", [True, False])
async def test_claude_restarts_only_when_the_saved_conversation_is_missing(monkeypatch, missing):
    attempts = []
    detail = "No conversation found" if missing else "authorization failed"

    async def query(*, prompt, options):
        attempts.append(options.resume)
        if options.resume:
            yield ResultMessage("error", 0, 0, True, 0, options.resume, result=detail)
        else:
            yield ResultMessage("success", 0, 0, False, 1, "new-id", result="answer")

    monkeypatch.setattr(sdk, "query", query)
    saved = []
    if missing:
        assert await sdk.claude(resolve(CLAUDE), "hello", "old", "http://localhost", saved.append) == "answer"
        assert attempts == ["old", None] and saved == ["new-id"]
    else:
        with pytest.raises(RuntimeError, match=detail):
            await sdk.claude(resolve(CLAUDE), "hello", "old", "http://localhost", saved.append)
        assert attempts == ["old"] and saved == []


@pytest.mark.parametrize("direct,group", [(True, ""), (False, ""), (False, "review"), (True, "review")])
async def test_only_direct_chats_auto_reply(monkeypatch, direct, group):
    agent = CliAgent("a", "Codex", CODEX)
    run = AsyncMock(return_value="answer")
    reply, send_group = AsyncMock(), AsyncMock()
    monkeypatch.setattr(sdk, "codex", run)
    monkeypatch.setattr(agent, "reply", reply)
    monkeypatch.setattr(agent, "send_group", send_group)
    message = Incoming(PEER, "hello", 1, "external", direct=direct, group=group)
    await agent._turn(message)
    prompt = run.await_args.args[1]
    if direct and not group:
        assert prompt == "hello"
        reply.assert_awaited_once_with(message, "answer")
    else:
        assert "Not every message needs a reply" in prompt and "@helper" in prompt
        reply.assert_not_awaited()
    send_group.assert_not_awaited()


@pytest.mark.parametrize("tool", [CODEX, CLAUDE])
async def test_direct_peer_and_each_group_resume_only_their_own_conversation(tool, monkeypatch):
    calls = []

    async def run(settings, prompt, session, url, save):
        calls.append(session)
        save(session or f"new-{len(calls)}")
        return "answer"

    monkeypatch.setattr(sdk, "codex" if tool is CODEX else "claude", run)
    agent = CliAgent("a", "Agent", tool)
    agent.state.write_text('{"session":"legacy-direct"}', encoding="utf-8")
    direct = Incoming(PEER, "hello", 1, "external", direct=True)
    peer = Incoming(PEER, "hello", 1, "external")
    review = Incoming(PEER, "hello", 1, "external", group="review")
    other = Incoming(PEER, "hello", 1, "external", group="other")
    for incoming in (direct, review, other, peer):
        await agent._run(incoming.text, incoming=incoming)
    # A fresh agent object, as after a gateway restart, must resolve the same IDs.
    agent = CliAgent("a", "Agent", tool)
    for incoming in (review, direct, peer, other):
        await agent._run(incoming.text, incoming=incoming)
    assert calls == ["legacy-direct", "", "", "", "new-2", "legacy-direct", "new-4", "new-3"]


async def test_group_turn_failure_is_reported_privately_with_the_same_hop_budget(monkeypatch):
    agent = CliAgent("a", "Codex", CODEX)
    forwarded = []

    @asynccontextmanager
    async def endpoint(session, *, hops):
        assert session is agent
        forwarded.append(hops)
        yield "http://localhost"

    monkeypatch.setattr(messaging, "endpoint", endpoint)
    monkeypatch.setattr(sdk, "codex", AsyncMock(side_effect=RuntimeError("private runtime details")))
    send = AsyncMock()
    monkeypatch.setattr(agent, "send", send)
    await agent._turn(Incoming(PEER, "hello", 2, "external", group="review"))
    assert forwarded == [2]
    send.assert_awaited_once_with("helper", "Codex could not process the message", hops=2)


async def test_sdk_timeout_tears_down_the_turn(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text('{"timeout": 0.2}', encoding="utf-8")
    exited = asyncio.Event()

    async def run(*args):
        try:
            await asyncio.Future()
        finally:
            exited.set()

    monkeypatch.setattr(sdk, "codex", run)
    with pytest.raises(RuntimeError, match="did not finish"):
        await CliAgent("a", "Codex", CODEX)._run("hello")
    assert exited.is_set()


async def test_mcp_tools_use_the_existing_broker_session(monkeypatch):
    agent = CliAgent("a", "Codex", CODEX)
    monkeypatch.setattr(CliAgent, "roster", property(lambda self: (PEER,)))
    monkeypatch.setattr(CliAgent, "groups", property(lambda self: (GroupInfo("review", 0, ("a", "helper")),)))
    dm = AsyncMock(return_value=Delivered(PEER, "started"))
    group = AsyncMock(return_value=GroupDelivered("review", ((PEER, "queued"),)))
    monkeypatch.setattr(agent, "send", dm)
    monkeypatch.setattr(agent, "send_group", group)
    async with messaging.endpoint(agent, hops=3) as url, streamable_http_client(url) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            init = await client.initialize()
            assert "Not every message needs a reply" in init.instructions
            listed = await client.list_tools()
            assert {item.name for item in listed.tools} == {"list_sessions", "list_groups", "send_message"}
            assert (await client.call_tool("list_sessions", {})).structured_content["self"] == "a"
            assert (await client.call_tool("list_groups", {})).structured_content["groups"][0]["name"] == "review"
            assert (await client.call_tool("send_message", {"message": "hi"})).is_error
            assert (
                await client.call_tool("send_message", {"message": "hi", "to": "helper", "group": "review"})
            ).is_error
            assert not (await client.call_tool("send_message", {"message": "hi", "to": "helper"})).is_error
            assert not (await client.call_tool("send_message", {"message": "hi", "group": "review"})).is_error
            dm.assert_awaited_once_with("helper", "hi", mode="followup", hops=3)
            group.assert_awaited_once_with("review", "hi", mode="followup", hops=3)
            group.side_effect = SendError("denied", "only members can write")
            assert (await client.call_tool("send_message", {"message": "hi", "group": "other"})).is_error


@pytest.mark.parametrize("group", ["", "review"])
async def test_only_explicit_command_templates_select_the_legacy_cli(monkeypatch, group):
    assert not resolve(CODEX).use_cli
    assert CodexAgent().group_ready()
    monkeypatch.setenv("ZETTCODE_CODEX_BIN", "other-codex")
    assert not resolve(CODEX).use_cli
    monkeypatch.setenv("ZETTCODE_CODEX_RESUME_ARGS", "exec resume {session} {prompt}")
    assert resolve(CODEX).use_cli
    assert not CodexAgent().group_ready()
    agent = CliAgent("a", "Codex", CODEX)
    run = AsyncMock()
    monkeypatch.setattr(agent, "_run_cli", run)
    send = AsyncMock()
    monkeypatch.setattr(agent, "send", send)
    await agent._turn(Incoming(PEER, "hello", 1, "external", group=group))
    run.assert_not_awaited()
    send.assert_awaited_once_with(
        "helper", "Codex only accepts messages from its gateway chat when custom command templates are set", hops=1
    )
