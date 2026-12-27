"""Tests for SessionMetadataBag and ZettCodeEngine's extensible per-session metadata API."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.core import ZettCodeEngine
from zettcode.engine.dialogue.side import SideQuestions
from zettcode.engine.extensions.compaction import OnDemandCompaction
from zettcode.engine.extensions.context import ContextExtension
from zettcode.engine.extensions.usage import UsageExtension
from zettcode.engine.permission import Permission
from zettcode.engine.plugins import Plugin, PluginContext, load_plugins
from zettcode.engine.plugins.services import COMPACTION, CONTEXT, SIDES, USAGE
from zettcode.engine.session_metadata import SessionMetadataBag
from zettcode.session_mode import MODE_BOT, MODE_GENERAL


def _config(tmp_path: Path) -> ZettCodeConfig:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "store",
        models=(ModelConfig(model="fake-model", token="test-token"),),
    )


class _MinimalRuntimePlugin(Plugin[PluginContext]):
    name = "minimal-runtime"

    def activate(self, ctx: PluginContext) -> None:
        ctx.agent.provide(COMPACTION, OnDemandCompaction(None))
        ctx.agent.provide(CONTEXT, ContextExtension())
        ctx.agent.provide(USAGE, UsageExtension())
        ctx.agent.provide(SIDES, SideQuestions())


def _runtime(tmp_path: Path) -> ZettCodeEngine:
    return ZettCodeEngine.preview(
        _config(tmp_path),
        load=lambda cfg, shared: load_plugins(cfg, builtins=(_MinimalRuntimePlugin,), shared=shared, entry_points=()),
    )


def test_session_metadata_bag_crud_namespaces_and_none_values() -> None:
    bag = SessionMetadataBag()

    assert not bag.has("s1", "plugin-a", "flag")
    assert bag.get("s1", "plugin-a", "flag", "fallback") == "fallback"
    assert bag.attrs("s1", "plugin-a") == {}

    # Explicitly stored None is distinct from absent.
    bag.set("s1", "plugin-a", "flag", None)
    assert bag.has("s1", "plugin-a", "flag")
    assert bag.get("s1", "plugin-a", "flag", "fallback") is None

    bag.set("s1", "plugin-a", "count", 3)
    bag.set("s1", "plugin-b", "count", 99)
    bag.set("s2", "plugin-a", "count", 7)

    assert bag.attrs("s1", "plugin-a") == {"flag": None, "count": 3}
    assert bag.attrs("s1", "plugin-b") == {"count": 99}
    assert bag.attrs("s2", "plugin-a") == {"count": 7}

    # attrs() returns a defensive copy.
    snapshot = bag.attrs("s1", "plugin-a")
    snapshot["injected"] = True
    assert not bag.has("s1", "plugin-a", "injected")

    assert bag.delete("s1", "plugin-a", "flag") is True
    assert bag.delete("s1", "plugin-a", "flag") is False
    assert bag.attrs("s1", "plugin-a") == {"count": 3}

    # Scoped clear removes only one namespace; full clear removes all namespaces for that session.
    bag.clear("s1", namespace="plugin-a")
    assert bag.attrs("s1", "plugin-a") == {}
    assert bag.attrs("s1", "plugin-b") == {"count": 99}

    bag.clear("s1")
    assert bag.attrs("s1", "plugin-b") == {}
    assert bag.attrs("s2", "plugin-a") == {"count": 7}


def test_session_metadata_bag_validates_namespace_and_key() -> None:
    bag = SessionMetadataBag()
    for bad in ("", "   "):
        with pytest.raises(ValueError, match="namespace"):
            bag.set("s1", bad, "k", 1)
        with pytest.raises(ValueError, match="key"):
            bag.set("s1", "ns", bad, 1)
        with pytest.raises(ValueError, match="namespace"):
            bag.attrs("s1", bad)


def test_engine_session_attr_api_and_lazy_persistence_wrappers(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    sid = runtime.session_id

    # Plugin / caller custom namespace attributes live alongside core attributes without clashing.
    assert runtime.get_session_attr(sid, "recap", "last_summary", "none") == "none"
    runtime.set_session_attr(sid, "recap", "last_summary", "done")
    runtime.set_session_attr(sid, "recap", "turns", 4)
    assert runtime.get_session_attr(sid, "recap", "last_summary") == "done"
    assert runtime.session_attrs(sid, "recap") == {"last_summary": "done", "turns": 4}
    assert runtime.delete_session_attr(sid, "recap", "turns") is True
    assert runtime.delete_session_attr(sid, "recap", "turns") is False
    assert runtime.session_attrs(sid, "recap") == {"last_summary": "done"}

    # Lazy persistence caching preserves single-read semantics for permission, effort, self-compaction, mode, bot_id.
    perm_reads = 0
    orig_perm = runtime.persistence.session_permission

    def count_perm(session_id: str) -> str | None:
        nonlocal perm_reads
        perm_reads += 1
        return orig_perm(session_id)

    runtime.persistence.session_permission = count_perm  # type: ignore[method-assign]
    assert runtime.permission_choice(sid) is None
    assert runtime.permission_choice(sid) is None
    assert perm_reads == 1, "None must be cached so disk is not re-read on every call"

    runtime.use_permission(Permission.FULL)
    assert runtime.permission_choice(sid) == "full"
    runtime.choose_self_compaction(sid, True)
    assert runtime.self_compaction_choice(sid) is True
    runtime.use_effort("high")
    assert runtime.effort_choice(sid) == "high"
    runtime.use_mode(MODE_BOT, bot_id="bot-7")
    assert runtime.mode_of(sid) == MODE_BOT
    assert runtime.bot_id_of(sid) == "bot-7"

    # Compatibility views operate on the unified bag directly (used by server reconciliation).
    assert runtime._permissions[sid] == "full"
    assert runtime._efforts[sid] == "high"
    assert runtime._self_choices[sid] is True
    assert runtime._modes[sid] == MODE_BOT
    assert runtime._bot_ids[sid] == "bot-7"
    runtime._permissions.pop(sid, None)
    assert sid not in runtime._permissions
    assert runtime.permission_choice(sid) == "full"
    assert perm_reads == 2

    # clear_session_attrs wipes every namespace for a session cleanly.
    runtime.clear_session_attrs(sid)
    assert runtime.session_attrs(sid, "recap") == {}
    assert runtime.session_attrs(sid, "core") == {}

    # After clearing core cache, reads fall back cleanly to persisted values.
    assert runtime.mode_of(sid) == MODE_BOT
    assert runtime.bot_id_of(sid) == "bot-7"
    assert runtime.new_session() != sid
    assert runtime.session_mode == MODE_GENERAL
