"""Tests for session operating modes, BotRole registration, and AgentRunContext.metadata propagation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from zett_agent.agent import AgentRunContext
from zett_agent.messages import SystemMessage, UserMessage
from zett_agent.tools import tool

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.agent import ZettCodeAgent
from zettcode.engine.core import ZettCodeEngine
from zettcode.engine.dialogue.side import SideQuestions
from zettcode.engine.extensions.compaction import OnDemandCompaction
from zettcode.engine.extensions.context import ContextExtension
from zettcode.engine.extensions.usage import UsageExtension
from zettcode.engine.plugins import Plugin, PluginContext, load_plugins
from zettcode.engine.plugins.services import COMPACTION, CONTEXT, SIDES, USAGE
from zettcode.engine.storage import SessionLocked, SessionStore
from zettcode.engine.storage.metadata import SessionMetadata
from zettcode.session_mode import (
    BOT_ID_KEY,
    BOT_ROLE_KEY,
    MODE_BOT,
    MODE_GENERAL,
    SESSION_MODE_KEY,
    BotRole,
    is_bot_mode,
    normalize_bot_id,
    normalize_session_mode,
    session_bot_id,
    session_bot_role,
    session_mode,
)


def _config(tmp_path: Path) -> ZettCodeConfig:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "store",
        models=(ModelConfig(model="fake-model", token="test-token"),),
    )


def test_session_mode_helpers_and_validation() -> None:
    assert normalize_session_mode(None) == MODE_GENERAL
    assert normalize_session_mode("  ") == MODE_GENERAL
    assert normalize_session_mode("BOT") == MODE_BOT
    assert normalize_session_mode("custom_mode-1") == "custom_mode-1"

    with pytest.raises(ValueError, match="Invalid session mode"):
        normalize_session_mode("123-bad")
    with pytest.raises(ValueError, match="Invalid session mode"):
        normalize_session_mode("bad mode")

    assert normalize_bot_id(None) is None
    assert normalize_bot_id("   ") is None
    assert normalize_bot_id(" bot-1.alpha_2 ") == "bot-1.alpha_2"
    with pytest.raises(ValueError, match="Invalid bot id"):
        normalize_bot_id("bad/id")

    ctx_general = SimpleNamespace(metadata={})
    assert session_mode(ctx_general) == MODE_GENERAL
    assert not is_bot_mode(ctx_general)
    assert session_bot_id(ctx_general) is None
    assert session_bot_role(ctx_general) is None

    ctx_bot = SimpleNamespace(metadata={SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: "bot-42", BOT_ROLE_KEY: "orchestrator"})
    assert session_mode(ctx_bot) == MODE_BOT
    assert is_bot_mode(ctx_bot)
    assert session_bot_id(ctx_bot) == "bot-42"
    assert session_bot_role(ctx_bot) == "orchestrator"

    assert session_mode({SESSION_MODE_KEY: "invalid mode!"}) == MODE_GENERAL


def test_bot_role_validation_and_plugin_loader_registration(tmp_path: Path) -> None:
    role = BotRole(
        name="orchestrator",
        title="Orchestrator",
        description="Coordinates worktree daemon tasks.",
        system_prompt="Delegate implementation work to worktree daemons.",
    )
    assert role.default_worker_permission == "full"
    assert role.default_max_concurrency == 5

    with pytest.raises(ValueError, match="Invalid BotRole name"):
        BotRole(name="Bad Name", title="Bad", description="", system_prompt="")
    with pytest.raises(ValueError, match="default_worker_permission"):
        BotRole(name="bad-perm", title="Bad", description="", system_prompt="", default_worker_permission="root")
    with pytest.raises(ValueError, match="default_worker_permission"):
        BotRole(name="bad-perm-list", title="Bad", description="", system_prompt="", default_worker_permission=[])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="default_max_concurrency"):
        BotRole(name="bad-conc", title="Bad", description="", system_prompt="", default_max_concurrency=0)
    with pytest.raises(ValueError, match="default_max_concurrency"):
        BotRole(name="bad-conc-float", title="Bad", description="", system_prompt="", default_max_concurrency=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="default_max_concurrency"):
        BotRole(name="bad-conc-str", title="Bad", description="", system_prompt="", default_max_concurrency="3")  # type: ignore[arg-type]

    class _RoleA(Plugin[PluginContext]):
        name = "role-a"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_bot_role(role)

    class _RoleDuplicate(Plugin[PluginContext]):
        name = "role-dup"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_bot_role(
                BotRole(
                    name="orchestrator",
                    title="Duplicate",
                    description="Should clash.",
                    system_prompt="Duplicate prompt.",
                )
            )

    bundle = load_plugins(_config(tmp_path), builtins=(_RoleA, _RoleDuplicate), entry_points=())
    assert bundle.bot_roles == (role,)
    assert any("bot role orchestrator is already registered" in reason for _, reason in bundle.failed)


async def test_session_metadata_and_store_persist_mode_and_fork(tmp_path: Path) -> None:
    # Legacy metadata.json without mode/bot_id still parses cleanly as general.
    now = datetime.now(timezone.utc)
    legacy = json.dumps(
        {
            "version": 1,
            "session_id": "legacy-1",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
    )
    parsed = SessionMetadata.model_validate_json(legacy)
    assert parsed.mode == MODE_GENERAL
    assert parsed.bot_id is None

    store = SessionStore(tmp_path / "store", tmp_path / "ws")
    store.set_mode("s-bot", MODE_BOT, bot_id="bot-alpha")
    assert store.session_mode("s-bot") == MODE_BOT
    assert store.session_bot_id("s-bot") == "bot-alpha"

    # Append a message so listing and forking exercise the stored conversation.
    await store.append("s-bot", "req-1", UserMessage(content="plan tasks"))
    listed = await store.list_sessions(limit=10)
    by_id = {item.session_id: item for item in listed}
    assert by_id["s-bot"].mode == MODE_BOT
    assert by_id["s-bot"].bot_id == "bot-alpha"

    forked_id = store.fork("s-bot")
    assert store.session_mode(forked_id) == MODE_BOT
    assert store.session_bot_id(forked_id) == "bot-alpha"


class _MinimalRuntimePlugin(Plugin[PluginContext]):
    name = "minimal-runtime"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.provide(COMPACTION, OnDemandCompaction(None))
        ctx.agent.provide(CONTEXT, ContextExtension())
        ctx.agent.provide(USAGE, UsageExtension())
        ctx.agent.provide(SIDES, SideQuestions())


def test_engine_session_mode_lifecycle_and_lock_check(tmp_path: Path) -> None:
    runtime = ZettCodeEngine.preview(
        _config(tmp_path),
        load=lambda cfg, shared: load_plugins(cfg, builtins=(_MinimalRuntimePlugin,), shared=shared, entry_points=()),
    )
    assert runtime.session_mode == MODE_GENERAL
    assert runtime.bot_id is None
    assert runtime.run_metadata() == {SESSION_MODE_KEY: MODE_GENERAL}

    bot_sid = runtime.new_session(mode=MODE_BOT, bot_id="bot-main")
    assert runtime.session_mode == MODE_BOT
    assert runtime.bot_id == "bot-main"
    assert runtime.run_metadata() == {SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: "bot-main"}

    general_sid = runtime.new_session()
    assert runtime.session_mode == MODE_GENERAL
    assert runtime.bot_id is None
    assert runtime.run_metadata() == {SESSION_MODE_KEY: MODE_GENERAL}

    # Switching back restores persisted mode & bot_id.
    runtime.use_session(bot_sid)
    assert runtime.session_mode == MODE_BOT
    assert runtime.bot_id == "bot-main"
    assert runtime.run_metadata(general_sid) == {SESSION_MODE_KEY: MODE_GENERAL}

    # Locked session cannot mutate mode (even remember=False), and run_metadata reflects fresh disk state.
    runtime.session_locks.release()
    with pytest.raises(SessionLocked):
        runtime.use_mode(MODE_GENERAL)
    with pytest.raises(SessionLocked):
        runtime.use_mode(MODE_GENERAL, remember=False)
    runtime.persistence.set_mode(bot_sid, MODE_BOT, bot_id="bot-while-locked")
    assert runtime.run_metadata() == {SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: "bot-while-locked"}
    runtime.persistence.set_mode(bot_sid, MODE_BOT, bot_id="bot-main")

    # remember=False applies only in-memory for the active session and does not overwrite persisted mode.
    runtime.session_locks.claim(bot_sid)
    runtime.use_mode(MODE_GENERAL, remember=False)
    assert runtime.session_mode == MODE_GENERAL
    assert runtime.bot_id is None
    assert runtime.run_metadata(bot_sid) == {SESSION_MODE_KEY: MODE_GENERAL}
    assert runtime.run_metadata(general_sid) == {SESSION_MODE_KEY: MODE_GENERAL}
    runtime.use_session(general_sid)
    runtime.use_session(bot_sid)
    assert runtime.session_mode == MODE_BOT
    assert runtime.bot_id == "bot-main"

    # Switching away, mutating externally on disk, and switching back picks up the fresh disk mode.
    runtime.use_session(general_sid)
    runtime.persistence.set_mode(bot_sid, MODE_BOT, bot_id="bot-updated")
    runtime.use_session(bot_sid)
    assert runtime.bot_id == "bot-updated"

    # If new_session fails while persisting the requested mode, previous session mode must not leak onto it.
    def _fail_set_mode(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    orig_set_mode = runtime.persistence.set_mode
    runtime.persistence.set_mode = _fail_set_mode  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError, match="disk full"):
            runtime.new_session(mode=MODE_BOT, bot_id="bot-fail")
        assert runtime.session_mode == MODE_GENERAL
        assert runtime.bot_id is None

        # Off-current set_session_mode rejects bad ids and prunes empty lock folder on write failure.
        with pytest.raises(ValueError):
            runtime.set_session_mode("../bad", MODE_BOT, bot_id="bot-x")
        with pytest.raises(OSError, match="disk full"):
            runtime.set_session_mode("orphan-check", MODE_BOT, bot_id="bot-x")
        assert not runtime.persistence.session_dir("orphan-check").exists()
    finally:
        runtime.persistence.set_mode = orig_set_mode  # type: ignore[method-assign]


@pytest.mark.parametrize("replaced", [False, True])
async def test_install_session_checks_the_live_header_without_reparsing(tmp_path: Path, monkeypatch, replaced):
    agent = ZettCodeAgent.preview(
        _config(tmp_path),
        load=lambda cfg, shared: load_plugins(cfg, builtins=(_MinimalRuntimePlugin,), shared=shared, entry_points=()),
    )
    try:
        store = agent.runtime.persistence
        previous_id = agent.session_id
        session_id = "stored"
        await store.append(session_id, "req", UserMessage(content="first"))
        stored = agent.load_session(session_id)
        # Another store instance writes a new message without updating the first store's parse cache.
        writer = SessionStore(store.root, store.workspace)
        await writer.append(session_id, "req", UserMessage(content="second"))
        if replaced:
            path = store.session_path(session_id)
            header, tail = path.read_bytes().split(b"\n", 1)
            record = json.loads(header)
            record["session_id"] = "different"
            path.write_bytes(json.dumps(record).encode("utf-8") + b"\n" + tail)

        def no_full_read(_session_id):
            pytest.fail("install_session must not read the whole conversation")

        monkeypatch.setattr(store, "read", no_full_read)
        if replaced:
            with pytest.raises(ValueError, match="Unknown session: stored"):
                agent.install_session(stored)
            assert agent.session_id == previous_id
        else:
            agent.install_session(stored)
            assert agent.session_id == session_id
    finally:
        await agent.aclose()


def test_store_set_mode_checks_write_failure_on_fresh_session_and_preserves_concurrent_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "store", tmp_path / "ws")

    # Fresh session write failure must raise OSError rather than silently returning.
    monkeypatch.setattr("zettcode.engine.storage.store.write_session_metadata", lambda *_args, **_kwargs: False)
    with pytest.raises(OSError, match="Could not save the session mode"):
        store.set_mode("s-fail", MODE_BOT, bot_id="bot-1")
    monkeypatch.undo()

    # Existing session update passes update= callback so concurrent title edits survive.
    write_calls: list[str] = []
    from zettcode.engine.storage.metadata import write_session_metadata as real_write

    def _counting_write(path: Path, metadata: SessionMetadata, *, update=None) -> bool:
        write_calls.append(metadata.mode)
        return real_write(path, metadata, update=update)

    monkeypatch.setattr("zettcode.engine.storage.store.write_session_metadata", _counting_write)
    store.set_mode("s-concurrent", MODE_BOT, bot_id="bot-1")
    monkeypatch.undo()
    assert write_calls == [MODE_BOT]

    def _racing_write(path: Path, metadata: SessionMetadata, *, update=None) -> bool:
        # Simulate another metadata update landing before our atomic replace runs.
        current = SessionMetadata.model_validate_json(path.read_bytes())
        real_write(path, current.model_copy(update={"title": "Concurrent Title"}))
        return real_write(path, metadata, update=update)

    monkeypatch.setattr("zettcode.engine.storage.store.write_session_metadata", _racing_write)
    store.set_mode("s-concurrent", MODE_BOT, bot_id="bot-2")
    monkeypatch.undo()

    assert store.session_bot_id("s-concurrent") == "bot-2"
    assert store.session_title("s-concurrent") == "Concurrent Title"


def test_session_locks_temporary_reentrant_and_preserves_nonempty_folder(tmp_path: Path) -> None:
    from zettcode.engine.storage.locks import LOCK_FILE, SessionGuard, SessionLocks

    with pytest.raises(TypeError):

        class _IncompleteGuard(SessionGuard):
            def claim(self, session_id: str) -> bool:
                return True

            def holds(self, session_id: str) -> bool:
                return True

            def release(self) -> None:
                return None

        _IncompleteGuard()  # type: ignore[abstract]

    store = SessionStore(tmp_path / "store", tmp_path / "ws")
    locks = SessionLocks(store.session_dir)
    locks.claim("primary-sid")
    try:
        # Re-entrant temporary lock on an off-current session reports holds() == True and keeps primary lock.
        with locks.temporary("other-sid"):
            assert locks.holds("other-sid") is True
            assert locks.holds("primary-sid") is True
            with locks.temporary("other-sid"):
                assert locks.holds("other-sid") is True
            assert locks.holds("other-sid") is True
        assert locks.holds("other-sid") is False
        assert not store.session_dir("other-sid").exists()

        # Non-empty folder without data.jsonl must NOT lose its lock file.
        nonempty = store.session_dir("nonempty-sid")
        nonempty.mkdir(parents=True, exist_ok=True)
        (nonempty / "marker.txt").write_text("keep", encoding="utf-8")
        with locks.temporary("nonempty-sid"):
            assert (nonempty / LOCK_FILE).exists()
        assert (nonempty / "marker.txt").exists()
        assert (nonempty / LOCK_FILE).exists()
    finally:
        locks.release()


async def test_plugin_dynamically_reacts_to_context_mode_without_stripping_normal_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sdk_helpers import ScriptedModel, wire
    from zettcode.engine.extensions.files import CodingBundle

    seen_tools_by_mode: dict[str, set[str]] = {}
    seen_system_by_mode: dict[str, list[str]] = {}

    @tool(guidelines="Dispatch coding tasks to isolated worktree daemons.")
    async def bot_dispatch_task(title: str) -> str:
        """Dispatch a task to a worktree daemon.

        Args:
            title: Short task summary.
        """
        return f"dispatched:{title}"

    class _BotAwarePlugin(Plugin[PluginContext]):
        name = "bot-aware"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_extension(CodingBundle())

        async def on_tool(self, context: AgentRunContext) -> None:
            if is_bot_mode(context):
                context.register_tool(bot_dispatch_task)

        async def on_state(self, context: AgentRunContext) -> None:
            mode = session_mode(context)
            if mode == MODE_BOT:
                context.add_message(
                    SystemMessage(content=f"Bot role active for {session_bot_id(context)}"),
                )
            seen_tools_by_mode[mode] = set(context.tools.keys())
            seen_system_by_mode[mode] = [
                msg.content
                for msg in context.state.messages
                if isinstance(msg, SystemMessage) and isinstance(msg.content, str)
            ]

    wire(monkeypatch, ScriptedModel("ok", "ok", "side ok", "compacted"))

    runtime = ZettCodeEngine.preview(
        _config(tmp_path),
        load=lambda cfg, shared: load_plugins(
            cfg, builtins=(_MinimalRuntimePlugin, _BotAwarePlugin), shared=shared, entry_points=()
        ),
    )
    agent = ZettCodeAgent(runtime)
    try:
        # General session: normal tools present, bot tool absent.
        async for _ in agent.stream(["hello"]):
            pass
        assert "bash" in seen_tools_by_mode[MODE_GENERAL]
        assert "write_file" in seen_tools_by_mode[MODE_GENERAL]
        assert "bot_dispatch_task" not in seen_tools_by_mode[MODE_GENERAL]
        assert not any("Bot role active" in text for text in seen_system_by_mode[MODE_GENERAL])

        # Bot session: normal tools STILL present, plus dynamic bot tool & role prompt!
        bot_sid = agent.new_session(mode=MODE_BOT, bot_id="bot-orca")
        async for _ in agent.stream(["plan work"]):
            pass
        assert "bash" in seen_tools_by_mode[MODE_BOT]
        assert "write_file" in seen_tools_by_mode[MODE_BOT]
        assert "bot_dispatch_task" in seen_tools_by_mode[MODE_BOT]
        assert any("Bot role active for bot-orca" in text for text in seen_system_by_mode[MODE_BOT])

        # side_stream, stream_resume, and compact also propagate mode & bot_id metadata.
        seen_side_meta: list[dict[str, object]] = []
        seen_resume_meta: list[dict[str, object]] = []
        seen_compact_meta: list[dict[str, object]] = []
        orig_agent_stream = runtime.started.agent.stream
        orig_compact = runtime.started.compact

        async def _capture_side(*args: object, **kwargs: object):
            seen_side_meta.append(dict(kwargs.get("metadata") or {}))  # type: ignore[arg-type]
            async for event in orig_agent_stream(*args, **kwargs):  # type: ignore[misc]
                yield event

        async def _capture_resume(*_args: object, **kwargs: object):
            seen_resume_meta.append(dict(kwargs.get("metadata") or {}))  # type: ignore[arg-type]
            if False:  # pragma: no cover - empty async generator
                yield

        async def _capture_compact(*args: object, **kwargs: object):
            seen_compact_meta.append(dict(kwargs.get("metadata") or {}))  # type: ignore[arg-type]
            return await orig_compact(*args, **kwargs)  # type: ignore[misc]

        monkeypatch.setattr(runtime.started.agent, "stream", _capture_side)
        monkeypatch.setattr(runtime.started, "stream_resume", _capture_resume)
        monkeypatch.setattr(runtime.started, "compact", _capture_compact)

        async for _ in agent.side_stream(bot_sid, "quick check"):
            pass
        async for _ in agent.stream_resume():
            pass
        await agent._compact_pass()
        expected_meta = [{SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: "bot-orca"}]
        assert seen_side_meta == expected_meta
        assert seen_resume_meta == expected_meta
        assert seen_compact_meta == expected_meta
    finally:
        await runtime.aclose()
