"""Gemini SDK calls, bounded context, and loop-free replies through the broker."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import errors, types

from zettcode.broker.external import ExternalSession
from zettcode.broker.files import Note, write_note
from zettcode.broker.models import GroupInfo, Incoming, SendError
from zettcode.broker.protocol import PROTOCOL_VERSION, PeerInfo
from zettcode.broker.server import Broker
from zettcode.code_agents import gemini
from zettcode.gateway.agents import AgentError, BotSpec

PEER = PeerInfo("web-1", "web", "Web", "", "idle", "external", False)
PROMPT = Incoming(PEER, "hello", 1, "external", direct=True)


def _response(text: str) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]))]
    )


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_TIMEOUT", raising=False)
    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_QUEUE", raising=False)


@pytest.fixture
def sdk_client(monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.aio.__aenter__.return_value = client.aio
    client.aio.models.generate_content = AsyncMock(return_value=_response("answer"))
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(gemini.genai, "Client", constructor)
    return constructor, client.aio.models.generate_content


def test_key_probe_and_creation_need_a_server_key(tmp_path, monkeypatch):
    provider = gemini.GeminiProvider()
    monkeypatch.setenv("GEMINI_API_KEY", " ")
    spec = BotSpec(tmp_path, "read", gateway_id=PEER.session_id)
    assert provider.gateway_groups
    assert "GEMINI_API_KEY or GOOGLE_API_KEY" in provider.probe()
    with pytest.raises(AgentError, match="GEMINI_API_KEY or GOOGLE_API_KEY"):
        provider.create_bot("owned", "Gemini", spec)
    monkeypatch.setenv("GOOGLE_API_KEY", "fallback")
    assert provider.probe() == ""


def test_the_provider_carries_its_name_and_logo():
    provider = gemini.GeminiProvider()
    assert provider.name == "gemini" and provider.title == "Gemini"
    assert provider.avatar.startswith("data:image/svg+xml;base64,")
    assert gemini._logo("missing.svg") == ""


def test_a_bad_timeout_is_refused_when_the_bot_starts(monkeypatch, tmp_path):
    spec = BotSpec(tmp_path, "read")
    provider = gemini.GeminiProvider()
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_TIMEOUT", "nine")
    with pytest.raises(AgentError, match="number of seconds"):
        provider.create_bot("owned", "Gemini", spec)

    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_TIMEOUT", "0")
    with pytest.raises(AgentError, match="positive"):
        provider.create_bot("owned", "Gemini", spec)

    monkeypatch.delenv("ZETTCODE_CODE_AGENTS_TIMEOUT")
    assert gemini._timeout() == 900.0


def test_the_timeout_is_read_from_the_environment_when_the_bot_starts(monkeypatch, tmp_path):
    spec = BotSpec(tmp_path, "read")
    provider = gemini.GeminiProvider()
    default = provider.create_bot("default", "Gemini", spec)
    assert isinstance(default, gemini.GeminiSession) and default._timeout == 900.0

    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_TIMEOUT", "2.5")
    configured = provider.create_bot("configured", "Gemini", spec)
    assert isinstance(configured, gemini.GeminiSession) and configured._timeout == 2.5


@pytest.mark.parametrize("overrides", [{"model": " "}, {"model": 42}, {"system_prompt": ""}])
def test_overrides_reject_invalid_values(overrides):
    with pytest.raises(ValueError, match="must be a non-empty string"):
        gemini.Overrides(**overrides)


async def test_model_catalog_prefers_current_text_models_and_keeps_stable_default(sdk_client):
    factory, _ = sdk_client

    async def pages():
        for name, actions, description in [
            ("gemini-2.5-pro", ["generateContent"], "A retired chat model still in the catalog"),
            ("gemini-2.5-flash-lite", ["generateContent"], "Catalog entry that returns 404 on this gateway"),
            ("gemini-3.8-flash", ["generateContent"], "A current previous-generation model"),
            ("gemini-pro-latest", ["generateContent"], "Current Pro alias"),
            (gemini.DEFAULT_MODEL, ["generateContent"], "Stable chat model"),
            ("gemini-4-neon", ["generateContent"], "Text model"),
            ("gemini-4-hydrogen", ["generateContent"], "Text model"),
            ("gemini-4-pro-image", ["generateContent"], "Image model"),
            ("gemini-4-flash-tts", ["generateContent"], "Speech model"),
            ("gemini-4-live", ["bidiGenerateContent"], "Audio model"),
            ("gemini-4-old", ["generateContent"], "Deprecated; use Neon"),
            ("gemini-5-preview", ["embedContent"], "Embedding model"),
            ("gemma-4-instruct", ["generateContent"], "Different family"),
        ]:
            yield types.Model(
                name=f"models/{name}", display_name=name.title(), supported_actions=actions, description=description
            )

    listing = AsyncMock(return_value=pages())
    factory.return_value.aio.models.list = listing
    assert await gemini.GeminiProvider().models() == [
        ("gemini-4-hydrogen", "Gemini-4-Hydrogen"),
        ("gemini-4-neon", "Gemini-4-Neon"),
        (gemini.DEFAULT_MODEL, gemini.DEFAULT_MODEL.title()),
        ("gemini-3.8-flash", "Gemini-3.8-Flash"),
        ("gemini-pro-latest", "Gemini-Pro-Latest"),
    ]
    listing.assert_awaited_once_with()
    factory.return_value.aio.__aexit__.assert_awaited_once()
    factory.return_value.__exit__.assert_called_once()


async def test_model_catalog_errors_are_safe(sdk_client):
    factory, _ = sdk_client
    factory.return_value.aio.models.list = AsyncMock(side_effect=RuntimeError("secret in transport error"))
    with pytest.raises(AgentError, match=r"^Could not list Gemini models\.$") as error:
        await gemini.GeminiProvider().models()
    assert error.value.__suppress_context__
    factory.return_value.aio.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("model", [None, "gemini-custom"])
async def test_uses_the_official_sdk_without_tools_and_with_model_and_instructions(
    tmp_path, monkeypatch, sdk_client, model
):
    factory, generate = sdk_client
    if model:
        monkeypatch.setenv("GOOGLE_API_KEY", "google-test-key")
    spec = BotSpec(tmp_path / "nonexistent", "full", model, "Speak briefly.", PEER.session_id)
    bot = gemini.GeminiProvider().create_bot("owned", "Gemini", spec)
    factory.assert_not_called()  # Creation does not start the SDK, resolve the workspace or check the key over HTTP.

    assert await bot._answer(PROMPT) == "answer"

    factory.assert_called_once_with(api_key="google-test-key" if model else "gemini-test-key", vertexai=False)
    options = generate.await_args.kwargs
    assert options["model"] == (model or gemini.DEFAULT_MODEL)
    assert options["contents"] == [types.Content(role="user", parts=[types.Part(text="hello")])]
    assert options["config"].system_instruction == "Speak briefly."
    assert options["config"].tools is None
    assert options["config"].automatic_function_calling.disable is True
    factory.return_value.aio.__aexit__.assert_awaited_once()
    factory.return_value.__exit__.assert_called_once()


async def test_create_for_the_legacy_roster_uses_the_default_model_and_no_instructions(sdk_client):
    _, generate = sdk_client
    bot = gemini.GeminiProvider().create("legacy", "Gemini")
    assert isinstance(bot, gemini.GeminiSession)

    assert await bot._answer(PROMPT) == "answer"
    options = generate.await_args.kwargs
    assert options["model"] == gemini.DEFAULT_MODEL
    assert options["config"].system_instruction is None
    assert options["config"].tools is None


async def test_history_is_chat_local_lru_bounded_and_does_not_survive_close(tmp_path, monkeypatch, sdk_client):
    _, generate = sdk_client
    monkeypatch.setattr(gemini, "_HISTORY_CHATS", 2)
    monkeypatch.setattr(gemini, "_HISTORY_TURNS", 2)
    monkeypatch.setattr(gemini, "_HISTORY_TEXT", 5)
    bot = gemini.GeminiSession("owned", "Gemini", BotSpec(tmp_path, "read", gateway_id=PEER.session_id))
    groups = [GroupInfo("review", 1, ()), GroupInfo("other", 2, ())]
    monkeypatch.setattr(gemini.GeminiSession, "groups", property(lambda _: tuple(groups)))

    async def answer(text, group=""):
        assert await bot._answer(replace(PROMPT, text=text, group=group)) == "answer"
        return [(item.role, item.parts[0].text) for item in generate.await_args.kwargs["contents"]]

    await answer("first prompt")
    assert await answer("in review", "review") == [("user", "in review")]
    assert await answer("second") == [("user", "first"), ("model", "answe"), ("user", "second")]
    await answer("third")
    assert await answer("fourth") == [
        ("user", "secon"),
        ("model", "answe"),
        ("user", "third"),
        ("model", "answe"),
        ("user", "fourth"),
    ]
    await answer("in other", "other")
    assert await answer("back in review", "review") == [("user", "back in review")]
    groups[0] = replace(groups[0], created=3)
    assert await answer("recreated", "review") == [("user", "recreated")]
    await bot.close()
    assert not bot._history


async def test_errors_are_safe_and_not_remembered(tmp_path, sdk_client):
    _, generate = sdk_client
    generate.side_effect = [
        errors.ClientError(403, {"error": {"message": "sensitive key and prompt"}}),
        RuntimeError("sensitive transport detail"),
        _response("  "),
        _response("ok"),
    ]
    bot = gemini.GeminiProvider().create_bot("owned", "Gemini", BotSpec(tmp_path, "read"))
    assert (
        await bot._answer(PROMPT)
        == "Gemini denied the request. Check the gateway's API key and its access to the model."
    )
    assert (
        await bot._answer(PROMPT) == "The Gemini request failed. Check the gateway's network connection and try again."
    )
    assert await bot._answer(PROMPT) == "Gemini returned no text."
    assert await bot._answer(PROMPT) == "ok"
    assert len(generate.await_args.kwargs["contents"]) == 1


@pytest.mark.parametrize(
    "status, error_type, hint",
    [(404, errors.ClientError, "Create a new bot"), (503, errors.ServerError, "Try again later")],
)
async def test_model_retirement_and_outages_offer_different_next_steps(tmp_path, sdk_client, status, error_type, hint):
    _, generate = sdk_client
    generate.side_effect = error_type(status, {"error": {"message": "sensitive provider detail"}})
    bot = gemini.GeminiProvider().create_bot("owned", "Gemini", BotSpec(tmp_path, "read"))
    answer = await bot._answer(PROMPT)
    assert hint in answer
    assert "sensitive" not in answer


async def test_bound_queue_and_close_cancel_the_sdk_turn(tmp_path, monkeypatch, sdk_client):
    factory, generate = sdk_client
    monkeypatch.setenv("ZETTCODE_CODE_AGENTS_QUEUE", "1")
    running = asyncio.Event()

    async def block(**_):
        running.set()
        await asyncio.Future()

    generate.side_effect = block
    bot = gemini.GeminiSession("owned", "Gemini", BotSpec(tmp_path, "read", gateway_id=PEER.session_id))
    reply = AsyncMock()
    monkeypatch.setattr(bot, "reply", reply)
    assert bot._start_turn(PROMPT).disposition == "queued"
    await asyncio.wait_for(running.wait(), timeout=3)
    assert bot._start_turn(PROMPT).busy
    await bot.close()
    factory.return_value.aio.__aexit__.assert_awaited_once()
    reply.assert_not_awaited()
    assert not bot._turns


async def test_private_and_group_replies_over_the_real_broker_without_starting_another_bot(tmp_path, sdk_client):
    _, generate = sdk_client
    broker = Broker("test-secret", idle_exit=60)
    directory = tmp_path / "broker"
    port = await broker.start()
    try:
        write_note(directory, Note(pid=os.getpid(), port=port, token="test-secret", version=PROTOCOL_VERSION))
        spec = BotSpec(tmp_path, "read", gateway_id=PEER.session_id)
        provider = gemini.GeminiProvider()
        gateway = ExternalSession(PEER.session_id, "Web", directory=directory)
        first = provider.create_bot("first", "First", spec)
        second = provider.create_bot("second", "Second", spec)
        async with gateway, first, second:
            broker.hub.manage_group(
                None, {"action": "create", "name": "review", "members": ["web-1", "first", "second"]}
            )
            with pytest.raises(SendError) as refused:
                await second.send("first", "no peer prompt", raw=True)
            assert refused.value.reason == "rejected"

            assert (await gateway.send("first", "private prompt", raw=True)).direct
            private = await asyncio.wait_for(gateway.receive(), timeout=3)
            assert (private.sender.session_id, private.group, private.text, private.hops) == ("first", "", "answer", 2)

            delivery = await gateway.send_group("review", "group prompt")
            assert {peer.session_id for peer, _ in delivery.delivered} == {"first", "second"}
            answers = [await asyncio.wait_for(gateway.receive(), timeout=3) for _ in range(2)]
            assert {(item.sender.session_id, item.group, item.text, item.hops) for item in answers} == {
                ("first", "review", "answer", 2),
                ("second", "review", "answer", 2),
            }

            # A message from a bot is ordinary group traffic, never a prompt for another Gemini bot.
            delivery = await second.send_group("review", "bot update")
            assert {peer.session_id for peer, _ in delivery.delivered} == {"web-1"}
            assert delivery.failed == (("first", "rejected"),)
            assert generate.await_count == 3
    finally:
        await broker.aclose()
