"""Tests for Codex slash command catalog, ``discover_input``, and ``/compact`` turn routing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openai_codex import CodexRpcError, TransportClosedError
from pydantic import BaseModel

from zettcode.harness import AssistantText, HarnessCommand, HarnessInputCatalog, HarnessMention, Prompt, TurnEnd
from zettcode.harness_codex import discover_input
from zettcode.harness_codex.catalog import CODEX, registration
from zettcode.harness_codex.lifecycle import _Conversation


def test_codex_catalog_advertises_compact_and_input_discovery() -> None:
    assert HarnessCommand("/compact", "compact the Codex thread context") in CODEX.commands
    assert registration.discover_input is not None


@pytest.mark.asyncio
async def test_codex_conversation_routes_compact_to_thread_compact_and_resets_baseline(tmp_path: Path) -> None:
    compacted: list[str] = []

    class _FakeClient:
        def thread_compact(self, thread_id: str) -> object:
            compacted.append(thread_id)
            return SimpleNamespace()

    conv = _Conversation(
        client=_FakeClient(),  # type: ignore[arg-type]
        thread_id="thread-42",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
    )
    assert conv._usage_baseline is not None
    events = [event async for event in conv.turn(Prompt("/compact"))]
    assert compacted == ["thread-42"]
    assert conv._usage_baseline is None
    assert conv._closed is False
    assert events == [
        AssistantText("Compacted Codex thread context."),
        TurnEnd(text="Compacted Codex thread context."),
    ]


@pytest.mark.asyncio
async def test_codex_compact_closes_conversation_on_transport_error_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BrokenClient:
        def thread_compact(self, _thread_id: str) -> object:
            raise TransportClosedError("eof")

    conv = _Conversation(
        client=_BrokenClient(),  # type: ignore[arg-type]
        thread_id="thread-42",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
    )
    events = [event async for event in conv.turn(Prompt("/compact"))]
    assert conv._closed is True
    assert events == [TurnEnd(error="Codex compaction failed: eof", error_kind="connection", conversation_closed=True)]

    async def _raise_timeout(coro: Any, *_args: Any, **_kwargs: Any) -> Any:
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", _raise_timeout)
    conv2 = _Conversation(
        client=_BrokenClient(),  # type: ignore[arg-type]
        thread_id="thread-43",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
    )
    events2 = [event async for event in conv2.turn(Prompt("/compact"))]
    assert conv2._closed is True
    assert events2 == [TurnEnd(error="Codex compaction timed out", error_kind="connection", conversation_closed=True)]


@pytest.mark.asyncio
async def test_codex_compact_keeps_open_on_rpc_error_and_closes_on_validation_error(tmp_path: Path) -> None:
    class _RpcErrorClient:
        def thread_compact(self, _thread_id: str) -> object:
            raise CodexRpcError(-32000, "nothing to compact")

    conv = _Conversation(
        client=_RpcErrorClient(),  # type: ignore[arg-type]
        thread_id="thread-44",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
    )
    events = [event async for event in conv.turn(Prompt("/compact"))]
    assert conv._closed is False
    assert len(events) == 1 and isinstance(events[0], TurnEnd)
    assert events[0].error_kind == "connection" and events[0].conversation_closed is False

    class _Strict(BaseModel):
        value: int

    class _ValidationClient:
        def thread_compact(self, _thread_id: str) -> object:
            _Strict.model_validate({"value": "not-an-int"})
            return SimpleNamespace()

    conv2 = _Conversation(
        client=_ValidationClient(),  # type: ignore[arg-type]
        thread_id="thread-45",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
    )
    events2 = [event async for event in conv2.turn(Prompt("/compact"))]
    assert conv2._closed is True
    assert len(events2) == 1 and isinstance(events2[0], TurnEnd)
    assert events2[0].error_kind == "connection" and events2[0].conversation_closed is True


@pytest.mark.asyncio
async def test_codex_discover_input_reads_enabled_skills_in_read_only_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs: list[Any] = []
    closed: list[bool] = []

    class _FakeCodexClient:
        def __init__(self, config: Any, *, approval_handler: Any) -> None:
            configs.append(config)

        def start(self) -> None:
            return None

        def initialize(self) -> None:
            return None

        def request(self, method: str, params: Any, *, response_model: Any) -> Any:
            assert method == "skills/list"
            assert params == {"cwds": [str(tmp_path)]}
            return SimpleNamespace(
                data=[
                    SimpleNamespace(
                        skills=[
                            SimpleNamespace(
                                name="refactor",
                                enabled=True,
                                short_description="Refactor code",
                                description="Long desc",
                            ),
                            SimpleNamespace(
                                name="disabled-skill",
                                enabled=False,
                                short_description="Ignored",
                                description="",
                            ),
                        ]
                    )
                ]
            )

        def close(self) -> None:
            closed.append(True)

    import openai_codex.client as codex_client_module

    monkeypatch.setattr(codex_client_module, "CodexClient", _FakeCodexClient)
    catalog = await discover_input(tmp_path)
    assert closed == [True]
    assert catalog == HarnessInputCatalog(
        commands=(HarnessCommand("/compact", "compact the Codex thread context"),),
        mentions=(HarnessMention("@refactor", "Refactor code", kind="skill"),),
    )
    assert 'sandbox_mode="read-only"' in configs[0].config_overrides
    assert 'approval_policy="never"' in configs[0].config_overrides


@pytest.mark.asyncio
async def test_discover_catalog_reads_models_and_skills_in_single_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zettcode.harness import HarnessCatalog, HarnessModel
    from zettcode.harness_codex import discover_catalog

    created = 0

    class _FakeCodexClient:
        def __init__(self, _config: Any, **_kw: Any) -> None:
            nonlocal created
            created += 1

        def start(self) -> None:
            return None

        def initialize(self) -> None:
            return None

        def request(self, method: str, _params: Any, **_kw: Any) -> Any:
            if method == "model/list":
                return SimpleNamespace(
                    data=[SimpleNamespace(id="gpt-5-codex", display_name="GPT-5 Codex", hidden=False)],
                    next_cursor=None,
                )
            assert method == "skills/list"
            return SimpleNamespace(
                data=[
                    SimpleNamespace(
                        skills=[
                            SimpleNamespace(
                                name="audit",
                                enabled=True,
                                short_description="Audit repo",
                                description="",
                            )
                        ]
                    )
                ]
            )

        def close(self) -> None:
            return None

    import openai_codex.client as codex_client_module

    monkeypatch.setattr(codex_client_module, "CodexClient", _FakeCodexClient)
    catalog = await discover_catalog(tmp_path)
    assert created == 1
    assert catalog == HarnessCatalog(
        models=(HarnessModel("gpt-5-codex", "GPT-5 Codex"),),
        input=HarnessInputCatalog(
            commands=(HarnessCommand("/compact", "compact the Codex thread context"),),
            mentions=(HarnessMention("@audit", "Audit repo", kind="skill"),),
        ),
    )
