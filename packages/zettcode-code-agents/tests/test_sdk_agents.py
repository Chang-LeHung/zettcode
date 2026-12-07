"""Vendor SDK wiring and the messaging contract, without contacting a model."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import pytest
from claude_agent_sdk import CLIConnectionError, ResultMessage, SystemMessage
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from httpx2 import AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from openai_codex import ApprovalMode, InvalidParamsError, Sandbox
from openai_codex.client import CodexClient
from openai_codex.types import TurnStatus

from zettcode.broker.files import Note, write_note
from zettcode.broker.models import Delivered, GroupDelivered, GroupInfo, Incoming, SendError
from zettcode.broker.protocol import PROTOCOL_VERSION, PeerInfo
from zettcode.broker.server import Broker
from zettcode.code_agents import (
    CLAUDE,
    CODEX,
    ClaudeCodeAgent,
    CliAgent,
    CodexAgent,
    Command,
    ConfigError,
    messaging,
    sdk,
)
from zettcode.code_agents.config import problem, resolve
from zettcode.gateway.agents import AgentError, AgentManager, BotSpec
from zettcode.gateway.bots import VendorBots
from zettcode.gateway.external_backend import ExternalBackend
from zettcode.gateway.roles import Roles
from zettcode.gateway.service import Gateway
from zettcode.gateway.settings import Settings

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


async def test_codex_model_discovery_uses_the_list_response(tmp_path, monkeypatch):
    from openai_codex.types import ModelListResponse

    response = ModelListResponse.model_validate(
        {
            "data": [
                {
                    "id": "catalog-id",
                    "model": "model-slug",
                    "displayName": "Codex model",
                    "description": "",
                    "defaultReasoningEffort": "medium",
                    "supportedReasoningEfforts": [],
                    "hidden": False,
                    "isDefault": True,
                }
            ]
        }
    )
    client = SimpleNamespace(models=AsyncMock(return_value=response), close=AsyncMock())
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(sdk, "AsyncCodex", constructor)
    assert await CodexAgent().models() == [("catalog-id", "Codex model")]
    assert constructor.call_args.args[0].cwd == str(tmp_path.resolve())
    client.models.assert_awaited_once_with()
    client.close.assert_awaited_once()


async def test_claude_discovery_returns_aliases_except_the_default(tmp_path, monkeypatch):
    client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
    client.get_server_info = AsyncMock(
        return_value={
            "models": [
                {"value": "default", "displayName": "Default"},
                {"value": "sonnet", "displayName": "Sonnet", "resolvedModel": "claude-sonnet-version"},
                {"value": "haiku", "displayName": "Haiku"},
                {"value": "invalid"},
            ]
        }
    )
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(sdk, "ClaudeSDKClient", constructor)
    assert await ClaudeCodeAgent().models() == [("sonnet", "Sonnet"), ("haiku", "Haiku")]
    options = constructor.call_args.kwargs["options"]
    assert options.cwd == str(tmp_path.resolve())
    assert options.setting_sources == ["user"]
    assert options.tools == [] and options.strict_mcp_config
    client.connect.assert_awaited_once()
    client.get_server_info.assert_awaited_once_with()
    client.disconnect.assert_awaited_once()


async def test_claude_discovery_disconnects_when_connect_fails(monkeypatch):
    client = SimpleNamespace(connect=AsyncMock(side_effect=RuntimeError("connect failed")), disconnect=AsyncMock())
    monkeypatch.setattr(sdk, "ClaudeSDKClient", lambda **_: client)
    with pytest.raises(AgentError, match="Could not list Claude Code models"):
        await ClaudeCodeAgent().models()
    client.disconnect.assert_awaited_once()


async def test_discovery_explains_a_missing_sdk_executable(monkeypatch):
    monkeypatch.setattr(sdk, "codex_models", AsyncMock(side_effect=sdk.LocalRuntimeError("Not on the gateway PATH")))
    with pytest.raises(AgentError, match="Not on the gateway PATH"):
        await CodexAgent().models()


@pytest.mark.parametrize("provider, discover", [(CodexAgent, "codex_models"), (ClaudeCodeAgent, "claude_models")])
async def test_models_do_not_expose_runtime_errors_or_use_cli_templates(provider, discover, monkeypatch):
    listing = AsyncMock(side_effect=RuntimeError("secret from SDK stderr"))
    monkeypatch.setattr(sdk, discover, listing)
    with pytest.raises(
        AgentError, match=rf"^Could not list {provider.title} models\. Check the runtime and login on the gateway\.$"
    ) as error:
        await provider().models()
    assert error.value.__suppress_context__
    monkeypatch.setenv(f"{provider.source.env}_ARGS", "exec {prompt}")
    assert await provider().models() == []
    listing.assert_awaited_once()


@pytest.mark.parametrize("provider, vendor", [(CodexAgent, "codex"), (ClaudeCodeAgent, "claude")])
async def test_owned_bot_uses_its_saved_settings_and_never_falls_back_to_cli(tmp_path, monkeypatch, provider, vendor):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "config.json"
    config.write_text('{"permission":"full"}', encoding="utf-8")
    spec = BotSpec(workspace.resolve(), "read", model="chosen-model", system_prompt="Review only.")
    factory = provider()
    agent = factory.create_bot("owned", "Reviewer", spec)
    run = AsyncMock(return_value=("answer", "vendor-session"))
    monkeypatch.setattr(sdk, vendor, run)
    assert await agent._run("hello") == "answer"
    settings = run.await_args.args[0]
    assert (settings.cwd, settings.permission) == (spec.workspace, "read")
    assert run.await_args.kwargs["overrides"] == sdk.Overrides("chosen-model", "Review only.")

    config.write_text(json.dumps({vendor: {"args": "exec {prompt}"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="require the vendor SDK"):
        await agent._run("do not run")
    with pytest.raises(AgentError, match="require the vendor SDK"):
        factory.create_bot("restarted", "Reviewer", spec)
    run.assert_awaited_once()


@pytest.mark.parametrize("provider", [CodexAgent, ClaudeCodeAgent])
async def test_owned_group_bot_only_starts_turns_for_the_gateway_user(provider, tmp_path, monkeypatch):
    spec = BotSpec(tmp_path.resolve(), "read", gateway_id=PEER.session_id)
    agent = provider().create_bot("owned", "Reviewer", spec)
    execute = AsyncMock(return_value="final text")
    broadcast = AsyncMock()
    reply = AsyncMock()
    monkeypatch.setattr(agent, "_execute", execute)
    monkeypatch.setattr(agent, "set_status", AsyncMock())
    monkeypatch.setattr(agent, "send_group", broadcast)
    monkeypatch.setattr(agent, "reply", reply)
    human = Incoming(replace(PEER, kind="external"), "review this", 1, "external", group="review")
    other = replace(PEER, session_id="another-session")
    for message in (replace(human, sender=other), replace(human, sender=replace(other, kind="external"))):
        receipt = agent._start_turn(message)
        assert not receipt.accepted and not receipt.busy
    assert not agent._turns
    assert agent._start_turn(human).accepted
    await asyncio.gather(*agent._turns)
    execute.assert_awaited_once()
    assert execute.await_args.args[2] == human
    broadcast.assert_not_awaited()
    reply.assert_not_awaited()


async def test_gateway_group_send_starts_a_vendor_turn_over_the_real_broker(tmp_path, monkeypatch):
    directory = tmp_path / "broker"
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(directory))
    monkeypatch.setattr(sdk, "_binary", lambda _: "codex")
    turned = asyncio.Event()
    turns = []

    async def execute(agent, prompt, _plan, message):
        assert message.group == "review" and message.via == "external"
        assert message.sender.session_id == gateway.backend.gateway_id
        turns.append((agent.session_id, prompt))
        if len(turns) == 2:
            turned.set()
        return "final text"

    monkeypatch.setattr(CliAgent, "_execute", execute)
    settings = Settings(directory=tmp_path / "gateway", roots=(tmp_path,), allow_full=True)
    roles = Roles(settings.directory)
    agents = AgentManager(settings.directory, [CodexAgent()])
    gateway = Gateway(ExternalBackend(settings.directory), settings, agents=agents, roles=roles)
    broker = Broker("test-secret", idle_exit=60)
    try:
        port = await broker.start()
        write_note(directory, Note(pid=os.getpid(), port=port, token="test-secret", version=PROTOCOL_VERSION))
        await gateway.start(watch=False)
        try:
            bots = VendorBots(gateway, roles)
            bot_ids = []
            for name in ("Reviewer", "Second reviewer"):
                bot = await bots.create({"provider": "codex", "name": name, "workspace": str(tmp_path)})
                bot_ids.append(bot["bot"]["id"])

            first, second = (agents.running()[session_id] for session_id in bot_ids)

            # Registration replies and roster broadcasts travel separately. Both the gateway and each bot
            # must have received the bot's assigned handle before group membership can be checked.
            def roster_ready():
                peers = {peer.session_id: peer for peer in gateway.backend.peers()}
                return all(
                    agent.connected
                    and (peer := peers.get(agent.session_id)) is not None
                    and peer.kind == "external"
                    and peer.direct
                    and bool(peer.handle)
                    and peer.handle == agent.handle
                    for agent in (first, second)
                )

            async def wait_for_rosters():
                while not roster_ready():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_rosters(), timeout=5)
            await gateway.create_group("review", bot_ids)
            # A vendor post still reaches the gateway, but cannot start the other vendor's turn.
            delivery = await first.send_group("review", "bot update")
            assert delivery.failed == ((second.handle, "rejected"),)
            assert not turns
            sent = await gateway.send_group("review", "review this")
            assert {item["to"] for item in sent["delivered"]} == {first.handle, second.handle}
            await asyncio.wait_for(turned.wait(), timeout=3)
            assert sorted(turns) == sorted((session_id, "review this") for session_id in bot_ids)
        finally:
            await gateway.close()
    finally:
        await broker.aclose()


def test_owned_bot_reports_invalid_permission_as_a_bot_setting(tmp_path):
    with pytest.raises(AgentError, match="bot permission must be full, workspace or read"):
        CodexAgent().create_bot("owned", "Reviewer", BotSpec(tmp_path.resolve(), "invalid"))


async def test_owned_bot_rejects_a_workspace_redirected_after_creation(tmp_path, monkeypatch):
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    agent = CodexAgent().create_bot("owned", "Reviewer", BotSpec(workspace, "read"))
    workspace.rmdir()
    try:
        workspace.symlink_to(other, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlinks are unavailable")

    run = AsyncMock()
    monkeypatch.setattr(sdk, "codex", run)
    with pytest.raises(ConfigError, match="no longer resolves to its approved path"):
        await agent._run("do not run")
    run.assert_not_awaited()


@pytest.mark.parametrize("overrides", [sdk.Overrides(), sdk.Overrides("gpt-5", "Review only.")])
async def test_codex_starts_and_resumes_with_the_same_sandbox_and_mcp_url(tmp_path, monkeypatch, overrides):
    (tmp_path / "config.json").write_text('{"permission":"read"}', encoding="utf-8")
    result = SimpleNamespace(final_response="answer", status=TurnStatus.completed, error=None)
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
    agent = CliAgent("a", "Codex", CODEX, overrides=overrides)
    assert await agent._run("hello") == "answer"
    assert await agent._run("again") == "answer"
    options = {"cwd": str(tmp_path.resolve()), "sandbox": Sandbox.read_only, "approval_mode": ApprovalMode.deny_all}
    if overrides.model is not None:
        options["model"] = overrides.model
    instructions = {"developer_instructions": overrides.system_prompt} if overrides.system_prompt else {}
    runtime.thread_start.assert_awaited_once_with(**options, **instructions)
    runtime.thread_resume.assert_awaited_once_with("thread-id", **options, **instructions)
    thread.run.assert_awaited_with("again", **options)
    assert configs[0].codex_bin is None
    assert configs[0].config_overrides[0].startswith('mcp_servers.zettcode.url="http://127.0.0.1:')
    assert configs[0].config_overrides[0].endswith('/mcp"')
    assert configs[0].env != configs[1].env

    # Run the real SDK's argv/env assembly, but intercept before any process starts.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "vendor-config"))
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_MCP_TOKEN", "not-the-turn-token")
    config = replace(configs[0], codex_bin=sys.executable)
    token = config.env["ZETTCODE_CODE_AGENTS_MCP_TOKEN"]
    captured = {}

    def popen(args, **kwargs):
        captured.update(args=args, **kwargs)
        raise StopIteration

    monkeypatch.setattr("openai_codex.client.subprocess.Popen", popen)
    with pytest.raises(StopIteration):
        CodexClient(config).start()
    assert captured["env"]["CODEX_HOME"] == str(tmp_path / "vendor-config")
    assert captured["env"]["ZETTCODE_CODE_AGENTS_MCP_TOKEN"] == token
    assert os.environ["ZETTCODE_CODE_AGENTS_MCP_TOKEN"] == "not-the-turn-token"
    argv = captured["args"]
    assert argv[1:5] == [
        "--config",
        config.config_overrides[0],
        "--config",
        'mcp_servers.zettcode.bearer_token_env_var="ZETTCODE_CODE_AGENTS_MCP_TOKEN"',
    ]
    assert argv[5:] == [
        "--config",
        'mcp_servers.zettcode.tools.list_sessions.approval_mode="approve"',
        "--config",
        'mcp_servers.zettcode.tools.list_groups.approval_mode="approve"',
        "--config",
        'mcp_servers.zettcode.tools.send_message.approval_mode="approve"',
        "app-server",
        "--listen",
        "stdio://",
    ]
    assert all(token not in arg for arg in argv)


@pytest.mark.parametrize("overrides", [sdk.Overrides(), sdk.Overrides("sonnet", "Review only.")])
async def test_claude_loads_the_sdk_tools_and_resumes_its_session(monkeypatch, overrides):
    calls = []
    monkeypatch.setenv("ZETTCODE_CLAUDE_BIN", sys.executable)

    async def query(*, prompt, options):
        path = Path(options.mcp_servers)
        if os.name != "nt":
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        config = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["zettcode"]
        assert config["type"] == "http" and urlsplit(config["url"]).path == "/mcp"
        auth = config["headers"]["Authorization"]
        assert auth.startswith("Bearer ")
        argv = SubprocessCLITransport(prompt, options)._build_command()
        assert argv[argv.index("--mcp-config") + 1] == str(path)
        assert all(auth[7:] not in arg for arg in argv)
        assert not any(arg.startswith("--system-prompt") for arg in argv)
        append = [arg for arg in argv if arg.startswith("--append-system-prompt")]
        assert append == ([f"--append-system-prompt={overrides.system_prompt}"] if overrides.system_prompt else [])
        calls.append((options, path, auth))
        yield ResultMessage("success", 0, 0, False, 1, "claude-id", result="answer")

    monkeypatch.setattr(sdk, "query", query)
    agent = CliAgent("b", "Claude", CLAUDE, overrides=overrides)
    assert await agent._run("one") == "answer"
    assert await agent._run("two") == "answer"
    assert calls[0][0].resume is None and calls[1][0].resume == "claude-id"
    assert calls[0][2] != calls[1][2]
    for options, path, _ in calls:
        assert not path.parent.exists()
        assert "mcp__zettcode__send_message" in options.allowed_tools
        assert options.permission_mode == "bypassPermissions"
        assert options.model == overrides.model
        assert options.setting_sources == ["user"]
        assert options.system_prompt["preset"] == "claude_code"


@pytest.mark.parametrize("direct,group", [(True, ""), (False, ""), (False, "review"), (True, "review")])
async def test_only_direct_chats_auto_reply(monkeypatch, direct, group):
    agent = CliAgent("a", "Codex", CODEX)
    run = AsyncMock(return_value=("answer", "thread-id"))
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


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("direct,group", [(True, ""), (False, ""), (False, "review")])
async def test_turn_failures_are_private(monkeypatch, legacy, direct, group):
    agent = CliAgent("a", "Codex", Command("codex", "{prompt}", "{prompt}") if legacy else CODEX)
    monkeypatch.setattr(agent, "_execute", AsyncMock(side_effect=RuntimeError("runtime detail")))
    reply, send_group = AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent, "reply", reply)
    monkeypatch.setattr(agent, "send_group", send_group)
    message = Incoming(PEER, "hello", 3, "external", direct=direct, group=group)

    await agent._turn(message)

    expected = "Codex failed: runtime detail" if direct else "Codex could not process the message"
    reply.assert_awaited_once_with(message, expected)
    send_group.assert_not_awaited()


@pytest.mark.parametrize("tool", [CODEX, CLAUDE])
async def test_direct_peer_and_each_group_resume_only_their_own_conversation(tool, monkeypatch):
    calls = []

    async def run(settings, prompt, session, endpoint, *, overrides):
        calls.append(session)
        return "answer", session or f"new-{len(calls)}"

    monkeypatch.setattr(sdk, "codex" if tool is CODEX else "claude", run)
    agent = CliAgent("a", "Agent", tool)
    agent.state.write_text('{"session":"legacy-direct"}', encoding="utf-8")
    direct = Incoming(PEER, "hello", 1, "external", direct=True)
    peer = Incoming(PEER, "hello", 1, "external")
    other_peer = replace(peer, sender=replace(PEER, session_id="different"))
    review = Incoming(PEER, "hello", 1, "external", group="review")
    other = Incoming(PEER, "hello", 1, "external", group=PEER.session_id)
    for incoming in (direct, review, other, peer, other_peer):
        await agent._run(incoming.text, incoming=incoming)
    # A fresh agent object, as after a gateway restart, must resolve the same IDs.
    agent = CliAgent("a", "Agent", tool)
    for incoming in (replace(review, sender=other_peer.sender), direct, peer, other, other_peer):
        await agent._run(incoming.text, incoming=incoming)
    assert calls == ["legacy-direct", "", "", "", "", "new-2", "legacy-direct", "new-4", "new-3", "new-5"]


@pytest.mark.parametrize("session", ["", "saved"])
async def test_sdk_timeout_tears_down_the_turn_without_recovery_advice(monkeypatch, tmp_path, session):
    (tmp_path / "config.json").write_text('{"timeout": 0.2}', encoding="utf-8")
    exited = asyncio.Event()
    calls = []

    async def run(settings, prompt, saved, endpoint, *, overrides):
        calls.append(saved)
        try:
            await asyncio.Future()
        finally:
            exited.set()

    monkeypatch.setattr(sdk, "codex", run)
    agent = CliAgent("a", "Codex", CODEX)
    if session:
        agent._save(agent.state, session)
    with pytest.raises(RuntimeError, match=r"^the Codex turn did not finish in 0\.2 seconds$"):
        await agent._run("hello")
    assert exited.is_set() and calls == [session]
    assert agent._session(agent.state) == session


@pytest.mark.parametrize("failure", ["mcp", "binary", "codex", "claude"])
async def test_resumed_local_startup_failure_does_not_suggest_conversation_recovery(monkeypatch, failure):
    vendor = CLAUDE if failure == "claude" else CODEX
    agent = CliAgent("a", "Bot", vendor)
    agent._save(agent.state, "saved")
    codex = AsyncMock(side_effect=RuntimeError("could not initialize runtime"))

    class FakeCodex:
        def __init__(self, config):
            pass

        async def __aenter__(self):
            return await codex()

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(sdk, "AsyncCodex", FakeCodex)
    calls = []

    async def query(*, prompt, options):
        calls.append(options.resume)
        raise CLIConnectionError("could not launch Claude Code")
        yield  # query is an async generator

    async def stop_before_start(self, *, sockets):
        return None

    monkeypatch.setattr(sdk, "query", query)
    if failure == "mcp":
        monkeypatch.setattr(messaging._TurnServer, "serve", stop_before_start)
        reason = "the code agent's messaging tools could not start"
    elif failure == "binary":
        monkeypatch.setenv("ZETTCODE_CODEX_BIN", "missing-codex-runtime")
        monkeypatch.setattr(sdk, "which", lambda binary: None)
        reason = "'missing-codex-runtime' is not an executable on the gateway's PATH"
    elif failure == "codex":
        reason = "could not initialize runtime"
    else:
        reason = "could not launch Claude Code"

    with pytest.raises(RuntimeError) as error:
        await agent._run("hello")
    assert str(error.value) == reason
    assert agent._session(agent.state) == "saved"
    assert codex.await_count == (1 if failure == "codex" else 0)
    assert calls == (["saved"] if failure == "claude" else [])


async def test_mcp_tools_use_the_existing_broker_session(monkeypatch):
    agent = CliAgent("a", "Codex", CODEX)
    monkeypatch.setattr(CliAgent, "roster", property(lambda self: (PEER,)))
    monkeypatch.setattr(CliAgent, "groups", property(lambda self: (GroupInfo("review", 0, ("a", "helper")),)))
    dm = AsyncMock(return_value=Delivered(PEER, "started"))
    group = AsyncMock(return_value=GroupDelivered("review", ((PEER, "queued"),)))
    monkeypatch.setattr(agent, "send", dm)
    monkeypatch.setattr(agent, "send_group", group)
    async with (
        messaging.endpoint(agent, hops=3) as endpoint,
        AsyncClient(headers={"Authorization": endpoint.authorization}, trust_env=False) as http,
        streamable_http_client(endpoint.url, http_client=http) as (reader, writer),
    ):
        async with ClientSession(reader, writer) as client:
            init = await client.initialize()
            assert "Not every message needs a reply" in init.instructions
            listed = await client.list_tools()
            assert {item.name for item in listed.tools} == {"list_sessions", "list_groups", "send_message"}
            assert set(sdk._MESSAGING_TOOLS) == {item.name for item in listed.tools}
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


async def test_mcp_bearer_expires_when_the_turn_ends():
    def post(url, **headers):
        parsed = urlsplit(url)
        connection = HTTPConnection(parsed.hostname, parsed.port, timeout=2)
        try:
            connection.request("POST", parsed.path, b"{}", {"Content-Type": "application/json", **headers})
            with connection.getresponse() as response:
                response.read()
                return response.status
        finally:
            connection.close()

    agent = CliAgent("a", "Codex", CODEX)
    async with messaging.endpoint(agent) as first:
        assert urlsplit(first.url).hostname == "127.0.0.1"
        assert urlsplit(first.url).path == "/mcp"
        assert await asyncio.to_thread(post, first.url) == 401
        assert await asyncio.to_thread(post, first.url, Authorization="Bearer wrong") == 401
        assert await asyncio.to_thread(post, first.url, Authorization=f"Basic {first.token}") == 401
        assert await asyncio.to_thread(post, first.url, Authorization=first.authorization, Host="bad.invalid") == 421
    closed = urlsplit(first.url)
    # Check the connect itself: Windows can time out instead of immediately refusing it.
    connection = HTTPConnection(closed.hostname, closed.port, timeout=2)
    try:
        with pytest.raises((ConnectionRefusedError, TimeoutError)):
            await asyncio.to_thread(connection.connect)
    finally:
        connection.close()
    async with messaging.endpoint(agent) as second:
        assert await asyncio.to_thread(post, second.url, Authorization=first.authorization) == 401


@pytest.mark.parametrize("overrides", [{"model": " "}, {"model": 42}, {"system_prompt": ""}])
def test_overrides_reject_invalid_values(overrides):
    with pytest.raises(ValueError, match="must be a non-empty string"):
        sdk.Overrides(**overrides)


async def test_the_legacy_cli_does_not_silently_ignore_bot_overrides(monkeypatch):
    monkeypatch.setenv("ZETTCODE_CODEX_ARGS", "exec {prompt}")
    agent = CliAgent("a", "Codex", CODEX, overrides=sdk.Overrides(model="gpt-5"))
    with pytest.raises(ConfigError, match="require the vendor SDK"):
        await agent._run("hello")


@pytest.mark.parametrize("resume", [False, True])
async def test_claude_failure_closes_query_without_saving_init_or_replaying(monkeypatch, resume):
    paths = []
    closed = asyncio.Event()

    async def query(*, prompt, options):
        assert options.resume == ("saved" if resume else None)
        paths.append(Path(options.mcp_servers))
        try:
            yield SystemMessage("init", {"session_id": "premature-id"})
            yield ResultMessage("error", 0, 0, True, 1, "claude-id", result="vendor error")
        finally:
            closed.set()

    monkeypatch.setattr(sdk, "query", query)
    agent = CliAgent("b", "Claude", CLAUDE)
    incoming = Incoming(PEER, "hello", 1, "external", group="review")
    state = agent._conversation_state(incoming)
    if resume:
        agent._save(state, "saved")
    with pytest.raises(RuntimeError, match="vendor error") as error:
        await agent._run("hello", incoming=incoming)
    assert len(paths) == 1 and not paths[0].exists() and closed.is_set()
    if resume:
        assert str(state) in str(error.value) and "No turn was replayed" in str(error.value)
        assert agent._session(state) == "saved"
    else:
        assert not state.exists()


@pytest.mark.parametrize("failed_at", ["resume", "turn", "new-turn", "interrupted"])
async def test_codex_never_falls_back_to_a_fresh_turn_on_failure(monkeypatch, failed_at):
    launch = AsyncMock()
    resume = AsyncMock()
    run = AsyncMock(side_effect=RuntimeError("vendor failure after dispatch"))
    thread = SimpleNamespace(id="unsaved-id", run=run)
    launch.return_value = resume.return_value = thread
    if failed_at == "resume":
        resume.side_effect = InvalidParamsError(-32602, "no rollout found for thread id")
    if failed_at == "interrupted":
        run.side_effect = None
        run.return_value = SimpleNamespace(
            status=TurnStatus.interrupted, final_response=None, error=SimpleNamespace(message="vendor interruption")
        )

    class FakeCodex:
        def __init__(self, config):
            pass

        async def __aenter__(self):
            return SimpleNamespace(thread_start=launch, thread_resume=resume)

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(sdk, "AsyncCodex", FakeCodex)
    agent = CliAgent("a", "Codex", CODEX)
    agent._save(agent.state, "unrelated-direct-state")
    incoming = Incoming(PEER, "hello", 1, "external")
    state = agent._conversation_state(incoming)
    if failed_at != "new-turn":
        agent._save(state, "saved")
    reason = {
        "resume": "no rollout found for thread id",
        "interrupted": "vendor interruption",
    }.get(failed_at, "vendor failure after dispatch")
    with pytest.raises(RuntimeError, match=reason) as error:
        await agent._run("hello", incoming=incoming)
    assert agent._session(agent.state) == "unrelated-direct-state"
    if failed_at == "new-turn":
        launch.assert_awaited_once()
        resume.assert_not_awaited()
        assert not state.exists()
    else:
        launch.assert_not_awaited()
        resume.assert_awaited_once()
        assert str(state) in str(error.value) and "No turn was replayed" in str(error.value)
        assert agent._session(state) == "saved"
    assert run.await_count == (0 if failed_at == "resume" else 1)


@pytest.mark.parametrize("tool", [CODEX, CLAUDE])
def test_probe_rejects_missing_explicit_sdk_binary_but_does_not_require_path_default(tool, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert problem(tool) == ""  # resolving/installing the default runtime is the SDK's job
    monkeypatch.setenv(f"{tool.env}_BIN", str(tmp_path / "missing"))
    assert not resolve(tool).use_cli
    reason = problem(tool)
    assert "missing" in reason and "PATH" in reason and f"{tool.env}_BIN" in reason


def test_only_explicit_command_templates_select_the_legacy_cli(monkeypatch):
    assert not resolve(CODEX).use_cli
    monkeypatch.setenv("ZETTCODE_CODEX_BIN", "other-codex")
    assert not resolve(CODEX).use_cli
    monkeypatch.setenv("ZETTCODE_CODEX_RESUME_ARGS", "exec resume {session} {prompt}")
    assert resolve(CODEX).use_cli
