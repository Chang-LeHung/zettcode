"""The stored-session context report fast path and its cache."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
import session_core_support as support
from zett_agent.agent import AgentRunConfig
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.messages import AssistantMessage, UserMessage
from zett_agent.model import ModelRequest, ToolDefinition

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.agent import context as context_module
from zettcode.engine.agent.context import ContextMixin
from zettcode.engine.extensions.context import (
    ContextExtension,
    ContextReport,
    Counted,
    SessionCounts,
    Tokenizer,
    measure,
)
from zettcode.engine.extensions.usage import session_usage
from zettcode.engine.storage import session_core
from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, SessionMetadata, write_session_metadata
from zettcode.engine.storage.records import CompactionLine, now
from zettcode.engine.storage.store import SessionStore

MODEL_1 = ModelConfig(model="m1", token="t", context_window=1000)
MODEL_2 = ModelConfig(model="m2", token="t", context_window=500)
TOOL = ToolDefinition(name="read", description="read a file", parameters={"type": "object"})


@pytest.fixture(autouse=True)
def _python_context_when_native_is_absent(monkeypatch):
    """Exercise the engine logic even in checkouts where the optional extension was not built."""
    if session_core.RUST_SESSION_CORE_AVAILABLE:
        yield
        return

    def load(path: object) -> tuple[bytes, int]:
        return support.reference_context(Path(os.fsdecode(os.fspath(path))))

    monkeypatch.setattr(context_module, "load_session_context", load)
    yield


class _Encoder:
    """An encoder that records each text it was asked to count."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def encode(self, text: str) -> list[int]:
        self.texts.append(text)
        return list(range(len(text) // 4))


class _Runtime:
    """The runtime surface ``stored_context_report_of`` reads."""

    def __init__(
        self,
        *,
        config: ZettCodeConfig,
        persistence: SessionStore,
        active_model: ModelConfig | None,
        tokenizer: Tokenizer,
        models: tuple[ModelConfig, ...],
    ) -> None:
        self.config = config
        self.persistence = persistence
        self.active_model = active_model
        self.tokenizer = tokenizer
        self.models = models
        self.system_prompt: str | None = None
        self.context = ContextExtension()

    def find_model(self, name: str) -> ModelConfig | None:
        for model in self.models:
            if model.model == name or (model.display_model or model.model) == name:
                return model
        return None


class _Agent(ContextMixin):
    """A minimal ContextMixin holder for the stored-report call."""

    def __init__(self, runtime: _Runtime) -> None:
        self.runtime = runtime


def make_runtime(tmp_path, *, active_model: ModelConfig | None = MODEL_1, encoding: str = "cl100k_base"):
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    models = (MODEL_1, MODEL_2)
    config = ZettCodeConfig(
        workspace=workspace,
        store=tmp_path / "store",
        models=models,
        harness_dir=tmp_path / "harness",
    )
    persistence = SessionStore(tmp_path / "store", workspace)
    encoder = _Encoder()
    tokenizer = Tokenizer(encoding=encoding, loader=lambda _name: encoder.encode)
    runtime = _Runtime(
        config=config,
        persistence=persistence,
        active_model=active_model,
        tokenizer=tokenizer,
        models=models,
    )
    return runtime, _Agent(runtime), encoder


def stored_session(
    runtime: _Runtime,
    tmp_path,
    session_id: str = "s1",
    *,
    with_checkpoint: bool = True,
    checkpoint_message: tuple[CompactedMessage, ...] | None = None,
    with_metadata_model: str | None = None,
):
    """Write a stored session file (and optionally metadata) and return its path."""
    lines: list[object] = [
        support.header(session_id),
        support.message(
            "m1",
            None,
            [UserMessage(content="question one " * 10)],
            session_id=session_id,
        ),
        support.message(
            "m2",
            "m1",
            [AssistantMessage(content="answer one " * 10)],
            session_id=session_id,
            usage_value=support.usage(120, 30, cache_read=20, ttft_any_ns=200_000),
            timing_value=support.timing(1_000_000),
        ),
    ]
    if with_checkpoint:
        compaction = support.compaction("c1", "m2", 1, session_id=session_id, summary="checkpoint summary")
        if checkpoint_message is not None:
            compaction = CompactionLine(
                id="c1",
                parent="m2",
                version=1,
                message=checkpoint_message,
                created_at=now(),
            )
        lines.append(compaction)
        lines.append(
            support.message(
                "m3",
                "m2",
                [AssistantMessage(content="answer two " * 5)],
                session_id=session_id,
                usage_value=support.usage(200, 40),
                timing_value=support.timing(1_000_000),
            )
        )
        lines.append(
            support.message(
                "m4",
                "m3",
                [UserMessage(content="a side question", include_in_messages=False)],
                session_id=session_id,
                tags={"side": True},
            )
        )
    path = runtime.persistence.session_path(session_id)
    support.write_session(path, lines)
    if with_metadata_model is not None:
        folder = runtime.persistence.session_dir(session_id)
        metadata = SessionMetadata(
            session_id=session_id,
            created_at=now(),
            updated_at=now(),
            model=with_metadata_model,
        )
        assert write_session_metadata(folder / SESSION_METADATA_FILE, metadata)
    return path


def expected_report(
    agent: _Agent,
    runtime: _Runtime,
    session_id: str,
    *,
    model: ModelConfig | None,
    tokenizer: Tokenizer | None = None,
    messages: Sequence[object] | None = None,
    tools: Sequence[ToolDefinition] | None = None,
) -> ContextReport:
    """Compute the report the full-open path would return for this stored session."""
    path = runtime.persistence.session_path(session_id)
    session = support.parse_session(path)
    if messages is None:
        messages = agent._stored_request(session, model)
    assert tokenizer is not None
    window = 0 if model is None else (model.context_window or 0)
    counted = session_usage(session.branch()).context_tokens
    reported = counted if 0 < counted < window else None
    offered = tuple(runtime.context.tools if tools is None else tools)
    return measure(tuple(messages), offered, window=window, tokenizer=tokenizer, reported=reported)  # type: ignore[arg-type]


async def test_stored_context_report_equals_the_full_open_report(tmp_path):
    runtime, agent, _encoder = make_runtime(tmp_path)
    stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()

    report = await agent.stored_context_report("s1")

    expected = expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer)
    assert report == expected
    assert report is not None and report.window == MODEL_1.context_window
    assert report.reported == 200  # the last non-zero input on the branch
    assert not any(share.name == "Tool schemas" for share in report.shares)

    # The method on the mixin delegates to the module-level fast path.
    again = await agent.stored_context_report("s1")
    assert again is report


async def test_the_context_report_service_falls_back_to_the_stored_report_when_nothing_is_assembled(tmp_path):
    from zettcode.engine.core import _ContextReportAdapter
    from zettcode.engine.extensions.usage import UsageExtension

    runtime, agent, _encoder = make_runtime(tmp_path)
    runtime.usage = UsageExtension()
    stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()
    service = _ContextReportAdapter()
    service.bind(runtime)

    report = await service.report("s1")

    expected = await agent.stored_context_report("s1")
    assert expected is not None
    assert report == expected

    # A live assembled request is the honest answer and is returned without reading the stored file.
    side_context = SimpleNamespace(config=AgentRunConfig(session_id="s1"))
    await runtime.context.before_model(
        side_context,
        ModelRequest(messages=(UserMessage(content="the live question"),), tools=(TOOL,)),
    )
    live = await service.report("s1")

    assert live is not None and live is not report
    assert any(share.name == "Tool schemas" for share in live.shares)


async def test_stored_context_report_uses_metadata_model_then_active_model(tmp_path):
    runtime, agent, _encoder = make_runtime(tmp_path, active_model=MODEL_1)
    stored_session(runtime, tmp_path, with_metadata_model="m2")
    await runtime.tokenizer.prepare()

    report = await agent.stored_context_report("s1")

    assert report is not None and report.window == MODEL_2.context_window
    expected = expected_report(agent, runtime, "s1", model=MODEL_2, tokenizer=runtime.tokenizer)
    assert report == expected

    # Without metadata, or with a model the runtime no longer knows, the active model is used.
    runtime, agent, _encoder = make_runtime(tmp_path / "active")
    stored_session(runtime, tmp_path / "active")
    await runtime.tokenizer.prepare()
    report = await agent.stored_context_report("s1")
    assert report is not None and report.window == MODEL_1.context_window

    runtime2, agent2, _encoder2 = make_runtime(tmp_path / "unknown")
    stored_session(runtime2, tmp_path / "unknown", with_metadata_model="gone")
    await runtime2.tokenizer.prepare()
    report2 = await agent2.stored_context_report("s1")
    assert report2 is not None and report2.window == MODEL_1.context_window


async def test_stored_context_report_treats_a_window_sized_count_as_unreported(tmp_path):
    runtime, agent, _encoder = make_runtime(tmp_path, active_model=MODEL_2)
    # Build a session whose last input is 500: equal to the window, so it is not a usable total.
    path = runtime.persistence.session_path("s1")
    support.write_session(
        path,
        [
            support.header("s1"),
            support.message("m1", None, [UserMessage(content="question")], session_id="s1"),
            support.message(
                "m2",
                "m1",
                [AssistantMessage(content="answer")],
                session_id="s1",
                usage_value=support.usage(500, 10),
                timing_value=support.timing(1_000_000),
            ),
        ],
    )
    await runtime.tokenizer.prepare()

    report = await agent.stored_context_report("s1")

    assert report is not None
    assert report.window == MODEL_2.context_window
    assert report.reported is None
    assert report == expected_report(agent, runtime, "s1", model=MODEL_2, tokenizer=runtime.tokenizer)


async def test_stored_context_report_cache_hits_before_parsing(tmp_path, monkeypatch):
    runtime, agent, _encoder = make_runtime(tmp_path)
    stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()
    first = await agent.stored_context_report("s1")
    assert first is not None

    class _NoParse:
        def validate_json(self, _raw: bytes) -> object:
            raise AssertionError("the cached path must not parse stored lines")

    monkeypatch.setattr(context_module, "LINES", _NoParse())
    second = await agent.stored_context_report("s1")
    assert second is first

    # The cache holds the measured messages and tools so id-keyed count caches cannot be reused wrongly.
    stored = runtime.context._stored["s1"]
    assert stored[0][0] == (
        runtime.persistence.session_path("s1").stat().st_size,
        runtime.persistence.session_path("s1").stat().st_mtime_ns,
    )
    assert stored[1] and stored[2] == ()


async def test_stored_context_report_cache_invalidates_on_file_model_tokenizer_and_tools(tmp_path, monkeypatch):
    runtime, agent, encoder = make_runtime(tmp_path)
    path = stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()
    first = await agent.stored_context_report("s1")
    assert first is not None

    # File stamp change (append a new assistant line with usage).
    with path.open("ab") as handle:
        line = support.message(
            "m5",
            "m4",
            [AssistantMessage(content="fresh answer")],
            session_id="s1",
            usage_value=support.usage(77, 7),
            timing_value=support.timing(1_000_000),
        )
        handle.write(support.line_json(line).encode() + b"\n")
    second = await agent.stored_context_report("s1")
    assert second is not None and second is not first
    assert second.reported == 77
    assert second == expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer)

    # Window change: metadata is absent, so switching the active model changes the key.
    runtime.active_model = MODEL_2
    third = await agent.stored_context_report("s1")
    assert third is not None and third is not second and third.window == MODEL_2.context_window
    assert third == expected_report(agent, runtime, "s1", model=MODEL_2, tokenizer=runtime.tokenizer)
    runtime.active_model = MODEL_1

    # Tokenizer label change.
    other_encoder = _Encoder()
    runtime.tokenizer = Tokenizer(encoding="o200k_base", loader=lambda _name: other_encoder.encode)
    await runtime.tokenizer.prepare()
    fourth = await agent.stored_context_report("s1")
    assert fourth is not None and fourth is not third
    assert fourth.measured_by == runtime.tokenizer.label
    assert fourth == expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer)

    # Tools change: remember a template request with one tool schema.
    side_context = SimpleNamespace(config=AgentRunConfig(session_id="s1"))
    await runtime.context.before_model(side_context, ModelRequest(messages=(), tools=(TOOL,)))
    fifth = await agent.stored_context_report("s1")
    assert fifth is not None and fifth is not fourth
    assert any(share.name == "Tool schemas" for share in fifth.shares)
    assert fifth == expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer, tools=(TOOL,))

    # Repeating with everything unchanged hits the cache again.
    monkeypatch.setattr(context_module, "LINES", object())
    assert await agent.stored_context_report("s1") is fifth


async def test_stored_context_report_returns_none_when_file_changes_while_reading(tmp_path, monkeypatch):
    runtime, agent, _encoder = make_runtime(tmp_path)
    path = stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()
    real = context_module.load_session_context

    def racing(target):
        loaded = real(target)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        return loaded

    monkeypatch.setattr(context_module, "load_session_context", racing)
    assert await agent.stored_context_report("s1") is None


async def test_stored_context_report_cache_hit_restats_the_file(tmp_path, monkeypatch):
    """A cached report is returned only while the file still has the stamp it was measured at."""
    runtime, agent, _encoder = make_runtime(tmp_path)
    path = stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()
    first = await agent.stored_context_report("s1")
    assert first is not None

    real = context_module.load_session_context
    calls = {"count": 0}

    def touched(target):
        loaded = real(target)
        if calls["count"] == 0:
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        calls["count"] += 1
        return loaded

    monkeypatch.setattr(context_module, "load_session_context", touched)
    # The stamp read before the load is the cached one, so the lookup hits; the restat that follows
    # notices the file moved and refuses the stale report instead of returning it.
    assert await agent.stored_context_report("s1") is None
    assert calls["count"] == 1


async def test_stored_context_report_cache_invalidates_when_the_model_prompt_changes(tmp_path):
    """Models sharing a window must not share a cached report: the prompt names the model."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    model_a = ModelConfig(
        model="model-a", token="t", context_window=1000, system_prompt="Prompt A {model} " + "a" * 400
    )
    model_b = ModelConfig(model="model-b", token="t", context_window=1000, system_prompt="Prompt B {model}")
    models = (model_a, model_b)
    config = ZettCodeConfig(workspace=workspace, store=tmp_path / "store", models=models, harness_dir=tmp_path / "h")
    persistence = SessionStore(tmp_path / "store", workspace)
    encoder = _Encoder()
    tokenizer = Tokenizer(encoding="cl100k_base", loader=lambda _name: encoder.encode)
    runtime = _Runtime(config=config, persistence=persistence, active_model=model_a, tokenizer=tokenizer, models=models)
    agent = _Agent(runtime)
    stored_session(runtime, tmp_path, with_metadata_model="model-a")
    await tokenizer.prepare()

    first = await agent.stored_context_report("s1")
    assert first is not None
    assert first == expected_report(agent, runtime, "s1", model=model_a, tokenizer=tokenizer)

    # A /model switch rewrites the metadata only; the conversation file keeps its stamp.
    metadata = SessionMetadata(session_id="s1", created_at=now(), updated_at=now(), model="model-b")
    assert write_session_metadata(persistence.session_dir("s1") / SESSION_METADATA_FILE, metadata)

    second = await agent.stored_context_report("s1")
    assert second is not None and second is not first
    assert second.window == model_b.context_window
    assert second == expected_report(agent, runtime, "s1", model=model_b, tokenizer=tokenizer)
    assert second.measured != first.measured, "the shorter prompt is counted again, not reused"


async def test_stored_context_report_returns_none_for_missing_extension_or_odd_lines(tmp_path, monkeypatch):
    runtime, agent, _encoder = make_runtime(tmp_path)
    stored_session(runtime, tmp_path)
    await runtime.tokenizer.prepare()

    # The extension being unavailable makes the wrapper refuse; call it through the module directly.
    available = session_core.RUST_SESSION_CORE_AVAILABLE
    monkeypatch.setattr(context_module, "load_session_context", session_core.load_session_context)
    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
    assert await agent.stored_context_report("s1") is None
    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", available)

    # A line that is neither a compaction nor a message (the native context should never produce one).
    monkeypatch.setattr(
        context_module,
        "load_session_context",
        lambda _path: (support.line_json(support.header("s1")).encode(), 0),
    )
    assert await agent.stored_context_report("s1") is None

    monkeypatch.setattr(
        context_module,
        "load_session_context",
        lambda _path: (b'{"kind": "unknown"}\n', 0),
    )
    assert await agent.stored_context_report("s1") is None

    monkeypatch.setattr(context_module, "load_session_context", lambda _path: (b"", 0))
    empty_report = await agent.stored_context_report("s1")
    assert empty_report is not None
    assert empty_report.shares and empty_report.shares[0].name == "System prompt"

    # Missing path and unsafe session id both fall through to None.
    assert await agent.stored_context_report("missing") is None
    assert await agent.stored_context_report("../escape") is None


async def test_stored_context_report_skips_an_empty_checkpoint_message(tmp_path):
    runtime, agent, _encoder = make_runtime(tmp_path)
    stored_session(runtime, tmp_path, with_checkpoint=True, checkpoint_message=())
    await runtime.tokenizer.prepare()

    report = await agent.stored_context_report("s1")

    session = support.parse_session(runtime.persistence.session_path("s1"))
    _checkpoint, tail = session.active()
    stored = [line.message[0] for line in tail if line.message[0].include_in_messages]
    prompt = context_module.build_system_prompt(runtime.config, model=MODEL_1, role=runtime.system_prompt)
    messages = (context_module.SystemMessage(content=prompt), *stored)
    expected = expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer, messages=messages)
    assert report == expected


async def test_stored_context_report_keeps_a_checkpoint_even_when_it_is_not_replayed(tmp_path):
    runtime, agent, _encoder = make_runtime(tmp_path)
    checkpoint_message = (CompactedMessage(content="summary kept", include_in_messages=False),)
    stored_session(runtime, tmp_path, with_checkpoint=True, checkpoint_message=checkpoint_message)
    await runtime.tokenizer.prepare()

    report = await agent.stored_context_report("s1")

    session = support.parse_session(runtime.persistence.session_path("s1"))
    _checkpoint, tail = session.active()
    prompt = context_module.build_system_prompt(runtime.config, model=MODEL_1, role=runtime.system_prompt)
    messages = (
        context_module.SystemMessage(content=prompt),
        checkpoint_message[0],
        *(line.message[0] for line in tail if line.message[0].include_in_messages),
    )
    expected = expected_report(agent, runtime, "s1", model=MODEL_1, tokenizer=runtime.tokenizer, messages=messages)
    assert report == expected


async def test_stored_report_cache_key_and_live_count_cleanup():
    extension = ContextExtension()
    encoder = _Encoder()
    tokenizer = Tokenizer(loader=lambda _name: encoder.encode)
    await tokenizer.prepare()
    messages = (UserMessage(content="hello"),)
    tools = (TOOL,)
    stamp = (10, 20)
    prompt = "system prompt"

    # Seed an obsolete id in the shared count cache: a stored report must clean it.
    extension._counts["s1"] = SessionCounts(measured_by=tokenizer.label)
    dead = object()
    extension._counts["s1"].counts[id(dead)] = Counted(dead, 9)

    report = extension.stored_report(
        "s1",
        stamp=stamp,
        messages=messages,
        tools=tools,
        window=100,
        tokenizer=tokenizer,
        reported=None,
        prompt=prompt,
    )
    assert id(dead) not in extension._counts["s1"].counts
    assert (
        extension.cached_stored_report(
            "s1", stamp=stamp, tools=tools, window=100, tokenizer=tokenizer, reported=None, prompt=prompt
        )
        is report
    )
    counted_first = len(encoder.texts)
    assert counted_first == len(messages) + len(tools)

    # A hit doesn't recount and its stored messages/tools stay referenced.
    encoder.texts.clear()
    again = extension.stored_report(
        "s1",
        stamp=stamp,
        messages=messages,
        tools=tools,
        window=100,
        tokenizer=tokenizer,
        reported=None,
        prompt=prompt,
    )
    assert again is report and encoder.texts == []
    _key, kept_messages, kept_tools, _stored_report = extension._stored["s1"]
    assert kept_messages == messages and kept_tools == tools

    # Every component of the key changes the lookup.
    assert (
        extension.cached_stored_report(
            "s1", stamp=(10, 21), tools=tools, window=100, tokenizer=tokenizer, reported=None, prompt=prompt
        )
        is None
    )
    assert (
        extension.cached_stored_report(
            "s1",
            stamp=stamp,
            tools=(ToolDefinition(name="other", description="d", parameters={}),),
            window=100,
            tokenizer=tokenizer,
            reported=None,
            prompt=prompt,
        )
        is None
    )
    assert (
        extension.cached_stored_report(
            "s1", stamp=stamp, tools=tools, window=101, tokenizer=tokenizer, reported=None, prompt=prompt
        )
        is None
    )
    assert (
        extension.cached_stored_report(
            "s1", stamp=stamp, tools=tools, window=100, tokenizer=tokenizer, reported=5, prompt=prompt
        )
        is None
    )
    assert (
        extension.cached_stored_report(
            "s1", stamp=stamp, tools=tools, window=100, tokenizer=tokenizer, reported=None, prompt="other prompt"
        )
        is None
    )
    other_tokenizer = Tokenizer(encoding="o200k_base", loader=lambda _name: encoder.encode)
    assert (
        extension.cached_stored_report(
            "s1", stamp=stamp, tools=tools, window=100, tokenizer=other_tokenizer, reported=None, prompt=prompt
        )
        is None
    )
    assert (
        extension.cached_stored_report(
            "missing", stamp=stamp, tools=tools, window=100, tokenizer=tokenizer, reported=None, prompt=prompt
        )
        is None
    )

    # A different window recomputes the report from cached per-item counts (no encoder calls).
    encoder.texts.clear()
    wider = extension.stored_report(
        "s1",
        stamp=stamp,
        messages=messages,
        tools=tools,
        window=101,
        tokenizer=tokenizer,
        reported=None,
        prompt=prompt,
    )
    assert wider is not report and wider.window == 101 and encoder.texts == []

    # A different counter label recounts with the new tokenizer.
    other_encoder = _Encoder()
    new_tokenizer = Tokenizer(encoding="o200k_base", loader=lambda _name: other_encoder.encode)
    await new_tokenizer.prepare()
    recounted = extension.stored_report(
        "s1",
        stamp=stamp,
        messages=messages,
        tools=tools,
        window=101,
        tokenizer=new_tokenizer,
        reported=None,
        prompt=prompt,
    )
    assert recounted.measured_by == new_tokenizer.label
    assert len(other_encoder.texts) == len(messages) + len(tools)


def test_context_mixin_stored_context_report_api():
    """The SDK/server wiring can call ``ContextMixin.stored_context_report(session_id)``."""
    import inspect

    assert inspect.iscoroutinefunction(ContextMixin.stored_context_report)
    signature = inspect.signature(ContextMixin.stored_context_report)
    assert list(signature.parameters) == ["self", "session_id"]
