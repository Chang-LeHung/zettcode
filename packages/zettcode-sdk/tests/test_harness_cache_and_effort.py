"""Tests for SWR harness catalog cache, canonical effort adaptation, model switching, auto-title, and usage ledger."""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from zettcode.daemon import external, state
from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    EffortOption,
    EffortOptions,
    Harness,
    HarnessCatalog,
    HarnessCommand,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessMention,
    HarnessModel,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnTelemetry,
)
from zettcode.sdk.errors import ConfigurationError, SessionLockedError
from zettcode.sdk.external_effort import (
    CANONICAL_EFFORTS,
    adapt_effort_options,
    canonical_effort_name,
    clamp_effort_for_model,
    resolve_requested_effort,
)
from zettcode.sdk.external_session import ForegroundSession, rename_foreground_session
from zettcode.sdk.external_title import summarize_external_session_title
from zettcode.sdk.external_usage_ledger import merge_external_global_usage, merge_external_workspace_usage
from zettcode.sdk.harness_cache import (
    MAX_CACHED_WORKSPACES,
    cached_model_efforts,
    cached_model_supports_effort,
    clear_memory_cache,
    read_cached_catalog,
    update_cached_model_efforts,
    write_cached_catalog,
)
from zettcode.sdk.harnesses import ExternalBackend
from zettcode.sdk.types import GlobalUsage, Totals, WorkspaceUsage


def test_harness_catalog_cache_roundtrip_swr_freshness_binary_stamp_and_speed(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache" / "harness-catalogs.json"
    fake_bin = tmp_path / "bin" / "codex"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ws = tmp_path / "project"
    ws.mkdir()

    catalog = HarnessCatalog(
        models=(
            HarnessModel(
                "gpt-5.4",
                "GPT-5.4",
                efforts=(
                    EffortOption("none", "No reasoning"),
                    EffortOption("low", "Fast"),
                    EffortOption("medium", "Balanced"),
                    EffortOption("high", "Deep"),
                    EffortOption("xhigh", "Maximum"),
                ),
                default_effort="medium",
                supports_effort=True,
            ),
            HarnessModel("gpt-5-instant", "GPT-5 Instant", supports_effort=False),
        ),
        input=HarnessInputCatalog(
            commands=(HarnessCommand("/review", "Review changes", "<branch>"),),
            mentions=(HarnessMention("@checks", "Run checks", "skill"),),
        ),
    )

    t0 = 1_700_000_000.0
    write_cached_catalog("codex", ws, catalog, cache_path=cache_file, binary_path=fake_bin, now=t0)
    assert cache_file.is_file()

    # Cold disk read (after clearing memory mirror) completes in well under 5ms and preserves all fields.
    clear_memory_cache()
    start_cold = time.perf_counter()
    loaded, fresh = read_cached_catalog("codex", ws, cache_path=cache_file, now=t0 + 10.0)
    cold_ms = (time.perf_counter() - start_cold) * 1000.0
    assert loaded is not None
    assert cold_ms < (150.0 if os.name == "nt" else 30.0)
    assert loaded.models[0].id == "gpt-5.4"
    assert loaded.models[0].default_effort == "medium"
    assert loaded.models[0].supports_effort is True
    assert [opt.id for opt in loaded.models[0].efforts] == ["none", "low", "medium", "high", "xhigh"]
    assert loaded.models[1].id == "gpt-5-instant"
    assert loaded.models[1].supports_effort is False
    assert loaded.models[1].efforts == ()
    assert [c.name for c in loaded.input.commands] == ["/review"]
    assert [m.token for m in loaded.input.mentions] == ["@checks"]

    # Warm memory-stamp read takes < 2ms (typically < 0.05ms — >1000x faster than cold subprocesses).
    loaded_warm, _ = read_cached_catalog("codex", ws, cache_path=cache_file, now=t0 + 10.0)
    start_warm = time.perf_counter()
    for _ in range(20):
        loaded_warm, _ = read_cached_catalog("codex", ws, cache_path=cache_file, now=t0 + 10.0)
    warm_ms = (time.perf_counter() - start_warm) * 1000.0 / 20.0
    assert loaded_warm == loaded
    assert warm_ms < (10.0 if os.name == "nt" else 2.0)

    # Past TTL: still returns the cached catalog for SWR frame-1 rendering, with fresh=False.
    stale_catalog, is_fresh = read_cached_catalog("codex", ws, cache_path=cache_file, now=t0 + 9_999.0)
    assert stale_catalog == loaded
    assert is_fresh is False

    # Updating model efforts updates both disk and memory mirror atomically.
    update_cached_model_efforts(
        "codex",
        "gpt-5.4",
        EffortOptions((EffortOption("low", "Fast"), EffortOption("high", "Deep")), "high"),
        cache_path=cache_file,
    )
    eff = cached_model_efforts("codex", "gpt-5.4", ws, cache_path=cache_file)
    assert eff is not None
    assert [o.id for o in eff.options] == ["low", "high"]
    assert eff.current == "high"
    assert cached_model_supports_effort("codex", "gpt-5.4", ws, cache_path=cache_file) is True
    assert cached_model_supports_effort("codex", "gpt-5-instant", ws, cache_path=cache_file) is False
    assert cached_model_efforts("codex", "gpt-5-instant", ws, cache_path=cache_file) == EffortOptions()
    assert cached_model_supports_effort("claude-code", "haiku", ws, cache_path=cache_file) is False

    # Workspace LRU cap bounds stored workspaces to MAX_CACHED_WORKSPACES.
    for idx in range(MAX_CACHED_WORKSPACES + 5):
        other_ws = tmp_path / f"ws-{idx}"
        other_ws.mkdir()
        write_cached_catalog("codex", other_ws, catalog, cache_path=cache_file, binary_path=fake_bin, now=t0 + idx)
    raw_text = cache_file.read_text(encoding="utf-8")
    import json

    parsed = json.loads(raw_text)
    assert len(parsed["harnesses"]["codex"]["workspaces"]) == MAX_CACHED_WORKSPACES

    # Corrupt cache file degrades gracefully to (None, False) without raising.
    cache_file.write_text("{corrupt json", encoding="utf-8")
    assert read_cached_catalog("codex", ws, cache_path=cache_file) == (None, False)


def test_canonical_effort_adaptation_and_nearest_tier_clamping() -> None:
    assert CANONICAL_EFFORTS == ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    assert canonical_effort_name("none") == "off"
    assert canonical_effort_name("disabled") == "off"
    assert canonical_effort_name("very_high") == "xhigh"
    assert canonical_effort_name("custom-tier") == "custom-tier"

    # Codex effort options: "none" maps cleanly to ZettCode's "off" while preserving wire "none".
    codex_raw = EffortOptions(
        (
            EffortOption("high", ""),
            EffortOption("none", "Disable reasoning"),
            EffortOption("minimal", ""),
            EffortOption("low", ""),
            EffortOption("medium", ""),
            EffortOption("xhigh", ""),
        ),
        "medium",
    )
    adapted = adapt_effort_options(codex_raw)
    assert adapted.levels == ("off", "minimal", "low", "medium", "high", "xhigh")
    assert adapted.current == "medium"
    assert adapted.to_vendor["off"] == "none"
    assert adapted.to_canonical["none"] == "off"
    assert adapted.notes["off"] == "Disable reasoning"
    assert adapted.notes["high"] == "more thought on hard problems"

    # Exact canonical, exact vendor wire, and nearest-tier clamped lookups.
    assert resolve_requested_effort("off", adapted) == ("off", "none", False)
    assert resolve_requested_effort("none", adapted) == ("off", "none", False)
    assert resolve_requested_effort("ultra", adapted) == ("xhigh", "xhigh", True)
    assert resolve_requested_effort("max", adapted) == ("xhigh", "xhigh", True)
    with pytest.raises(ConfigurationError, match="Unsupported reasoning effort"):
        resolve_requested_effort("nonexistent-level", adapted)

    # Claude Sonnet 4.6 (off, low, medium, high, max): "xhigh" clamps to lower tie-breaker "high".
    sonnet_adapted = adapt_effort_options(
        EffortOptions(
            (
                EffortOption("off", ""),
                EffortOption("low", ""),
                EffortOption("medium", ""),
                EffortOption("high", ""),
                EffortOption("max", ""),
            ),
            "high",
        )
    )
    assert clamp_effort_for_model("xhigh", sonnet_adapted) == ("high", "high", True)
    assert clamp_effort_for_model("ultra", sonnet_adapted) == ("max", "max", True)
    assert clamp_effort_for_model("medium", sonnet_adapted) == ("medium", "medium", False)
    assert clamp_effort_for_model("high", adapt_effort_options(EffortOptions())) == (None, None, True)


class _SwitchableConv(Conversation):
    def __init__(self, options: OpenOptions) -> None:
        self._options = options

    @property
    def resume_handle(self) -> str | None:
        return self._options.resume_handle or "vendor:session-1"

    @property
    def confirmed_model(self) -> str | None:
        return self._options.model

    @property
    def confirmed_effort(self) -> str | None:
        return self._options.effort

    async def turn(self, prompt: Prompt):
        yield AssistantText(f"[{self._options.model}:{self._options.effort}] {prompt.text}")
        yield TurnEnd(
            text=f"[{self._options.model}:{self._options.effort}] {prompt.text}",
            telemetry=TurnTelemetry(
                model=self._options.model,
                effort=self._options.effort,
                input_tokens=400,
                cached_input_tokens=100,
                output_tokens=80,
                generation_seconds=1.5,
                requests=1,
            ),
        )


class _SwitchableHarness(Harness):
    id = "claude-code"
    title = "Claude Code"
    capabilities = Capabilities(
        resume=True,
        select_model=True,
        select_effort=True,
        open_effort=True,
        operator_approval=True,
        user_questions=True,
        foreground_preview=True,
        foreground_plan=True,
    )

    def __init__(self) -> None:
        self.opened: list[OpenOptions] = []

    async def effort_options(self, options: OpenOptions) -> EffortOptions:
        if options.model == "haiku":
            if options.effort is not None:
                raise ConfigurationError("haiku does not support reasoning effort")
            return EffortOptions()
        opts = (
            EffortOption("off", "Off"),
            EffortOption("low", "Low"),
            EffortOption("medium", "Medium"),
            EffortOption("high", "High"),
            EffortOption("max", "Max"),
        )
        return EffortOptions(opts, options.effort or "high")

    @asynccontextmanager
    async def open(self, options: OpenOptions):
        self.opened.append(options)
        yield _SwitchableConv(options)


async def test_foreground_session_in_place_model_switch_auto_title_and_usage_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir()

    adapter = _SwitchableHarness()
    descriptor = HarnessDescriptor(
        adapter.id,
        adapter.title,
        adapter.capabilities,
        models=(
            HarnessModel("opus", "Claude Opus"),
            HarnessModel("sonnet", "Claude Sonnet"),
            HarnessModel("haiku", "Claude Haiku", supports_effort=False),
        ),
    )
    backend = ExternalBackend(descriptor, lambda: adapter)
    mapping = {adapter.id: backend}
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)

    # 1. Create with effort before Turn 1: has_turns() is False so modes/models remain mutable.
    session = await ForegroundSession.create_with_effort(ws, "claude-code", "opus", "max")
    assert session.has_turns() is False
    assert session.saved_effort() == "max"
    session = await session.use_modes(collaboration_mode="default")
    assert session.collaboration_mode == "default"

    # 2. Turn 1 records provisional auto-title with title_auto=True.
    end1 = await session.prompt(Prompt("Refactor external harness switching"))
    assert "[opus:max]" in (end1.text or "")
    assert session.has_turns() is True
    assert session.saved_title() == "Refactor external harness switching"
    assert session.is_title_auto() is True

    # Modes are locked after Turn 1.
    with pytest.raises(ConfigurationError, match="fixed for this session"):
        await session.use_modes(collaboration_mode="plan")

    # 3. Stage-2 LLM auto-title upgrades the provisional title and flips title_auto=False.
    async def fake_native_summary(_client, *, question: str, answer: str) -> str:
        assert "Refactor" in question and "[opus:max]" in answer
        return "External Harness Model Switching"

    monkeypatch.setattr("zettcode.sdk.external_title._summarize_via_native_provider", fake_native_summary)
    fake_client = SimpleNamespace(_agent=SimpleNamespace(runtime=SimpleNamespace()))
    summarized = await summarize_external_session_title(
        fake_client,  # type: ignore[arg-type]
        workspace=ws,
        session_id=session.id,
        harness_id="claude-code",
        model="opus",
        question="Refactor external harness switching",
        answer=end1.text or "",
    )
    assert summarized == "External Harness Model Switching"
    assert session.saved_title() == "External Harness Model Switching"
    assert session.is_title_auto() is False

    # Manual /title rename is never overwritten by a late background auto-title task.
    assert rename_foreground_session(ws, session.id, "Custom User Title") is True
    late = await summarize_external_session_title(
        fake_client,  # type: ignore[arg-type]
        workspace=ws,
        session_id=session.id,
        harness_id="claude-code",
        model="opus",
        question="Refactor external harness switching",
        answer="anything",
    )
    assert late is None
    assert session.saved_title() == "Custom User Title"

    # 4. In-session same-harness model switch preserves vendor resume_handle and updates model + effort.
    switched = await session.use_model("sonnet", effort="medium")
    assert switched.model == "sonnet"
    assert switched.saved_effort() == "medium"
    end2 = await switched.prompt(Prompt("Now run on sonnet"))
    assert "[sonnet:medium]" in (end2.text or "")
    assert adapter.opened[-1].resuming is True
    assert adapter.opened[-1].resume_handle == "vendor:session-1"
    assert adapter.opened[-1].model == "sonnet"
    assert adapter.opened[-1].effort == "medium"

    # 5. ForegroundSession.use_model(..., effort=None) clears effort when switching to a 0-effort model.
    cleared = await switched.use_model("haiku", effort=None)
    assert cleared.model == "haiku"
    assert cleared.saved_effort() is None
    reloaded = ForegroundSession.read(ws, switched.id)
    assert reloaded.model == "haiku"
    assert reloaded.saved_effort() is None

    # 6. External usage ledger folds the session's spend into WorkspaceUsage and GlobalUsage.
    empty_ws = WorkspaceUsage(sessions=(), models=(), days=(), total=Totals())
    merged_ws = merge_external_workspace_usage(ws, empty_ws)
    assert len(merged_ws.sessions) == 1
    assert merged_ws.sessions[0].id == switched.id
    assert merged_ws.sessions[0].title == "Custom User Title"
    assert merged_ws.total.input_tokens == 800
    assert merged_ws.total.output_tokens == 160
    assert merged_ws.total.cache_read_tokens == 200
    assert any(m.model.startswith("claude-code:") for m in merged_ws.models)
    # Idempotent when session ID is already present.
    assert merge_external_workspace_usage(ws, merged_ws) == merged_ws

    empty_global = GlobalUsage(workspaces=(), sessions=(), models=(), days=(), total=Totals())
    merged_global = merge_external_global_usage(empty_global)
    assert len(merged_global.sessions) == 1
    assert merged_global.total.input_tokens == 800
    assert merged_global.total.output_tokens == 160
    assert len(merged_global.workspaces) == 1

    # 7. Cross-process lock safety: use_model refuses when claimed by a live daemon.
    reg = state.Registry()
    rec = reg.record(ws, switched.id, create=True)
    rec.save(
        state.State(
            session_id=switched.id,
            workspace=str(ws),
            pid=os.getpid(),
            status="idle",
            token="tok",
            started_at=time.time(),
            model="haiku",
            permission="auto",
            harness="claude-code",
        )
    )
    rec.beat()
    journal = external.history_for(reg, str(ws), str(uuid4()))
    assert not journal.has_turns()
    with pytest.raises(SessionLockedError, match="currently running"):
        await reloaded.use_model("sonnet")


def test_workspace_scoped_cached_commands_do_not_leak_and_cold_fallback_efforts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zettcode.sdk.harness_cache import (
        CACHE_ENV_VAR,
        cached_model_efforts,
        cached_model_supports_effort,
        clear_memory_cache,
        read_cached_catalog,
        write_cached_catalog,
    )

    cache_file = tmp_path / "cache" / "harness-catalogs.json"
    monkeypatch.setenv(CACHE_ENV_VAR, str(cache_file))
    clear_memory_cache()

    # Cold cache still provides Claude Code per-family effort fallbacks.
    assert cached_model_supports_effort("claude-code", "haiku") is False
    assert cached_model_efforts("claude-code", "haiku") == EffortOptions()
    assert cached_model_supports_effort("claude-code", "claude-opus-4-7") is True
    opus47 = cached_model_efforts("claude-code", "claude-opus-4-7")
    assert opus47 is not None and any(o.id == "xhigh" for o in opus47.options)
    sonnet_fb = cached_model_efforts("claude-code", "sonnet")
    assert sonnet_fb is not None and [o.id for o in sonnet_fb.options] == ["off", "low", "medium", "high", "max"]

    # Workspace A's project slash commands must never leak into Workspace B.
    ws_a = (tmp_path / "ws-a").resolve()
    ws_b = (tmp_path / "ws-b").resolve()
    ws_a.mkdir()
    ws_b.mkdir()
    write_cached_catalog(
        "claude-code",
        ws_a,
        HarnessCatalog(
            models=(HarnessModel("sonnet", "Claude Sonnet"),),
            input=HarnessInputCatalog(
                commands=(HarnessCommand("/deploy-ws-a", "Private deploy command"),),
                mentions=(),
            ),
        ),
    )
    clear_memory_cache()
    cat_a, _ = read_cached_catalog("claude-code", ws_a)
    cat_b, _ = read_cached_catalog("claude-code", ws_b)
    assert cat_a is not None and [c.name for c in cat_a.input.commands] == ["/deploy-ws-a"]
    assert cat_b is not None and cat_b.input.commands == ()


async def test_external_title_plugin_provided_model_and_agy_reconfigure_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from zettcode.harness_agy.lifecycle import AgyConversation
    from zettcode.sdk.external_title import _summarize_via_native_provider, ask_external_side

    # 1. Plugin-provided active_model (with empty config.models) still runs Stage-2 native summarization.
    started_called = False

    class _FakeRuntime:
        active_model = SimpleNamespace(name="plugin-model")
        model = None
        config = SimpleNamespace(models=())
        required_model = SimpleNamespace(accepted_effort=lambda eff: eff)
        provider = object()
        effort = None

        async def start(self) -> None:
            nonlocal started_called
            started_called = True

    async def fake_summarize_title(_provider, *, question: str, answer: str, effort) -> str:
        return "Plugin Model Summary"

    monkeypatch.setattr("zettcode.engine.dialogue.title.summarize_title", fake_summarize_title)
    fake_client = SimpleNamespace(_agent=SimpleNamespace(runtime=_FakeRuntime()))
    got = await _summarize_via_native_provider(fake_client, question="Hello", answer="World")  # type: ignore[arg-type]
    assert started_called is True
    assert got == "Plugin Model Summary"

    # 2. Isolated ask_external_side stages & discards ephemeral side_id on runtime.sides without touching session.ask.
    staged_ids: list[str] = []
    discarded_ids: list[str] = []

    class _Sides:
        pending = False

        def stage(self, sid: str, history: list) -> None:
            staged_ids.append(sid)

        def discard(self, sid: str) -> None:
            discarded_ids.append(sid)

        def begin(self) -> None:
            raise AssertionError("ask_external_side must never toggle global sides.begin()")

        def end(self) -> None:
            raise AssertionError("ask_external_side must never toggle global sides.end()")

    class _StreamAgent:
        def stream(self, *_args, **_kwargs):
            async def _gen():
                if False:
                    yield None

            return _gen()

    side_runtime = _FakeRuntime()
    side_runtime.sides = _Sides()  # type: ignore[attr-defined]
    side_runtime.started = SimpleNamespace(agent=_StreamAgent())  # type: ignore[attr-defined]
    side_client = SimpleNamespace(
        _agent=SimpleNamespace(runtime=side_runtime),
        _bridge=SimpleNamespace(),
        session=SimpleNamespace(
            ask=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call session.ask"))
        ),
    )
    ans = await ask_external_side(side_client, "Quick side question")  # type: ignore[arg-type]
    assert ans == ""
    assert len(staged_ids) == 1 and discarded_ids == staged_ids

    # 3. AgyConversation.reconfigure must re-raise CancelledError after poisoning/stopping.
    class _CancellingRpc:
        async def request(self, *_args, **_kwargs):
            raise asyncio.CancelledError

        async def close(self) -> None:
            return None

    conv = AgyConversation(OpenOptions("s-1", Path("."), "gemini-3-pro", effort="low"), "agy", {})
    conv.rpc = _CancellingRpc()  # type: ignore[assignment]
    conv.vendor_id = "v-1"
    conv._confirmed_model = "gemini-3-pro"
    conv._efforts = EffortOptions((EffortOption("low", ""),), "low")
    conv._configured = True
    conv._needs_reconnect = lambda: False  # type: ignore[method-assign]

    async def _noop_stop() -> None:
        return None

    conv.stop = _noop_stop  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await conv.reconfigure(model="gemini-3-flash", effort="high")
    assert conv._poisoned is True


async def test_ask_external_side_runs_end_to_end_on_real_zettcode_engine_with_safe_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin Round-3 CRITICAL-1: real ZettCodeEngine + SessionStore with SAFE_SESSION_ID never rejects colon side_id."""
    from zett_agent.events import AgentEvent, AgentEventType

    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.sdk.external_title import ask_external_side

    ws = (tmp_path / "real-ws").resolve()
    ws.mkdir()
    cfg = ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "store",
        models=(ModelConfig(model="gpt-4o-mini", token="sk-test", display_model="test-m"),),
    )
    client = Client(config=cfg)
    try:
        # Put the host native session into Bot mode to ensure ask_external_side forces MODE_GENERAL metadata
        # and never queries SessionStore.session_dir("ext-...:side") (which would raise ValueError: Unsafe session id).
        client.session.set_mode("bot", bot_id="test-bot")
        await client._agent.runtime.start()
        captured_kwargs: list[dict] = []

        def _fake_stream(_msg, **kwargs):
            captured_kwargs.append(kwargs)
            sid = kwargs["config"].session_id

            async def _gen():
                yield AgentEvent(AgentEventType.TEXT_DELTA, sid, delta="Real ")
                yield AgentEvent(AgentEventType.TEXT_DELTA, sid, delta="engine answer")

            return _gen()

        monkeypatch.setattr(client._agent.runtime.started.agent, "stream", _fake_stream)
        deltas: list[str] = []
        reply = await ask_external_side(client, "Check real engine side lane", on_delta=deltas.append)
        assert reply == "Real engine answer"
        assert "".join(deltas) == "Real engine answer"
        assert len(captured_kwargs) == 1
        assert captured_kwargs[0]["config"].session_id.endswith(":side")
        assert captured_kwargs[0]["metadata"] == {"mode": "general"}
        assert client._agent.runtime.sides.pending is False
    finally:
        await client.aclose()
