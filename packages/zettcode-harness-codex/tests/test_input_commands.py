"""Tests for Codex slash command catalog, ``discover_input``, and ``/compact`` turn routing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openai_codex import CodexRpcError, TransportClosedError
from pydantic import BaseModel

from zettcode.harness import Compaction, HarnessCommand, HarnessInputCatalog, HarnessMention, Prompt, TurnEnd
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
        Compaction("Compacted Codex thread context."),
        TurnEnd(text=None, stop_reason="completed"),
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


@pytest.mark.asyncio
async def test_codex_contract_v2_streaming_events_and_reasoning_tokens(tmp_path: Path) -> None:
    from threading import Event

    from openai_codex.generated.v2_all import (
        ContextCompactionThreadItem,
        SubAgentActivityKind,
        SubAgentActivityThreadItem,
        ThreadItem,
        ThreadTokenUsage,
        ThreadTokenUsageUpdatedNotification,
        TokenUsageBreakdown,
        Turn,
    )
    from openai_codex.models import (
        CommandExecutionOutputDeltaNotification,
        ContextCompactedNotification,
        ItemCompletedNotification,
        ItemStartedNotification,
        Notification,
        ReasoningTextDeltaNotification,
        TurnCompletedNotification,
    )
    from openai_codex.types import TurnStatus

    from zettcode.harness import ReasoningPreview, SubagentActivity, ToolProgress, UsageUpdated

    usage_payload = ThreadTokenUsage(
        last=TokenUsageBreakdown(
            input_tokens=400, cached_input_tokens=100, output_tokens=50, reasoning_output_tokens=20, total_tokens=450
        ),
        total=TokenUsageBreakdown(
            input_tokens=400, cached_input_tokens=100, output_tokens=50, reasoning_output_tokens=20, total_tokens=450
        ),
        model_context_window=128_000,
    )
    notifications = iter(
        [
            Notification(
                method="item/reasoning/textDelta",
                payload=ReasoningTextDeltaNotification(
                    threadId="t1", turnId="turn-1", itemId="r1", contentIndex=0, delta="thinking..."
                ),
            ),
            Notification(
                method="item/commandExecution/outputDelta",
                payload=CommandExecutionOutputDeltaNotification(
                    threadId="t1", turnId="turn-1", itemId="cmd-1", delta="line 1\n"
                ),
            ),
            Notification(
                method="thread/tokenUsage/updated",
                payload=ThreadTokenUsageUpdatedNotification(threadId="t1", turnId="turn-1", tokenUsage=usage_payload),
            ),
            # Both ContextCompactedNotification and ContextCompactionThreadItem arrive for one compaction:
            # must emit exactly one Compaction and keep _usage_baseline cleared at turn/completed.
            Notification(
                method="thread/compacted",
                payload=ContextCompactedNotification(threadId="t1", turnId="turn-1"),
            ),
            Notification(
                method="item/completed",
                payload=ItemCompletedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    completedAtMs=1,
                    item=ThreadItem(ContextCompactionThreadItem(id="cmp-1", type="contextCompaction")),
                ),
            ),
            Notification(
                method="item/started",
                payload=ItemStartedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    startedAtMs=0,
                    item=ThreadItem(
                        SubAgentActivityThreadItem(
                            id="sa-0",
                            type="subAgentActivity",
                            agentPath="explorer",
                            agentThreadId="sub-1",
                            kind=SubAgentActivityKind.started,
                        )
                    ),
                ),
            ),
            # Paired ItemCompletedNotification for the same kind=started item must NOT flip it to completed.
            Notification(
                method="item/completed",
                payload=ItemCompletedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    completedAtMs=0,
                    item=ThreadItem(
                        SubAgentActivityThreadItem(
                            id="sa-0",
                            type="subAgentActivity",
                            agentPath="explorer",
                            agentThreadId="sub-1",
                            kind=SubAgentActivityKind.started,
                        )
                    ),
                ),
            ),
            Notification(
                method="item/started",
                payload=ItemStartedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    startedAtMs=1,
                    item=ThreadItem(
                        SubAgentActivityThreadItem(
                            id="sa-1",
                            type="subAgentActivity",
                            agentPath="explorer",
                            agentThreadId="sub-1",
                            kind=SubAgentActivityKind.interacted,
                        )
                    ),
                ),
            ),
            Notification(
                method="item/completed",
                payload=ItemCompletedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    completedAtMs=1,
                    item=ThreadItem(
                        SubAgentActivityThreadItem(
                            id="sa-1",
                            type="subAgentActivity",
                            agentPath="explorer",
                            agentThreadId="sub-1",
                            kind=SubAgentActivityKind.interacted,
                        )
                    ),
                ),
            ),
            Notification(
                method="item/completed",
                payload=ItemCompletedNotification(
                    threadId="t1",
                    turnId="turn-1",
                    completedAtMs=2,
                    item=ThreadItem(
                        SubAgentActivityThreadItem(
                            id="sa-2",
                            type="subAgentActivity",
                            agentPath="explorer",
                            agentThreadId="sub-1",
                            kind=SubAgentActivityKind.interrupted,
                        )
                    ),
                ),
            ),
            Notification(
                method="turn/completed",
                payload=TurnCompletedNotification(
                    threadId="t1", turn=Turn(id="turn-1", items=[], status=TurnStatus.completed, error=None)
                ),
            ),
        ]
    )

    class _FakeStreamingClient:
        protocol_error = Event()

        def expect_turn(self) -> None:
            return None

        def turn_start(self, _thread: str, _prompt: str, _params: Any) -> Any:
            return SimpleNamespace(turn=SimpleNamespace(id="turn-1"))

        def confirm_turn(self, _turn_id: str) -> None:
            return None

        def next_turn_notification(self, _turn_id: str) -> Any:
            return next(notifications)

        def tool_events(self) -> tuple[Any, ...]:
            return ()

        def revoke_turn(self) -> None:
            return None

        def unregister_turn_notifications(self, _turn_id: str) -> None:
            return None

    conv = _Conversation(
        client=_FakeStreamingClient(),  # type: ignore[arg-type]
        thread_id="t1",
        turn_params={"cwd": str(tmp_path)},
        model="gpt-5.4",
        effort=None,
        resumed=False,
        preview_text=True,
    )
    events = [event async for event in conv.turn(Prompt("run"))]
    assert ReasoningPreview("thinking...") in events
    assert ToolProgress("codex:commandExecution:cmd-1", "line 1\n") in events
    assert (
        UsageUpdated(
            context_tokens=450,
            context_window=128_000,
            input_tokens=400,
            output_tokens=50,
            cached_input_tokens=100,
        )
        in events
    )
    # Deduplicated: only one Compaction emitted despite both notification and thread item.
    assert [e for e in events if isinstance(e, Compaction)] == [Compaction("Context compacted")]
    # Pre-compaction usage was NOT re-seeded as baseline, while accounted turn spend is still preserved.
    assert conv._usage_baseline is None
    # SubagentActivity uses enum .value, deduplicates paired item/started+item/completed notifications,
    # and never overrides kind=started/interacted with status=completed on ItemCompletedNotification.
    sub_events = [e for e in events if isinstance(e, SubagentActivity)]
    assert sub_events == [
        SubagentActivity("sub-1", "explorer", "started", "started"),
        SubagentActivity("sub-1", "explorer", "progress", "interacted"),
        SubagentActivity("sub-1", "explorer", "failed", "interrupted"),
    ]
    end = events[-1]
    assert isinstance(end, TurnEnd)
    assert end.stop_reason == "completed"
    assert end.telemetry is not None
    assert end.telemetry.context_tokens is None
    assert end.telemetry.reasoning_output_tokens == 20
