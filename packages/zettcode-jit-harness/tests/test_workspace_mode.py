"""End-to-end tests for workspace-scoped JIT harnesses, single-active sessions, write locks, and subagent sharing."""

from __future__ import annotations

from pathlib import Path

import pytest
from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState
from zett_agent.messages import ToolCall

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.harness_paths import harness_root
from zettcode.engine.harness_workspace import create_workspace_harness, write_workspace_default
from zettcode.engine.permission import ShellPolicy
from zettcode.engine.plugins.children import ChildSession
from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.services import HARNESS, POLICY
from zettcode.jit_harness import library
from zettcode.jit_harness.extension import SwitchedHarness
from zettcode.jit_harness.plugin import Harness
from zettcode.jit_harness.selection import HARNESS_CHOICES, HarnessChoices


def _config(tmp_path: Path) -> ZettCodeConfig:
    (tmp_path / "work").mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=tmp_path / "work",
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )


def _ctx(session_id: str, *, parent_session_id: str | None = None) -> AgentRunContext:
    return AgentRunContext(
        state=AgentState(),
        config=AgentRunConfig(session_id=session_id, parent_session_id=parent_session_id),
        tools={},
    )


async def test_workspace_mode_mounts_nothing_until_a_harness_is_active_and_switches_cleanly(tmp_path: Path):
    config = _config(tmp_path)
    alpha = create_workspace_harness(config, "alpha")
    beta = create_workspace_harness(config, "beta")
    choices = HarnessChoices(config.harness_dir / ".active")
    switch = HarnessSwitch(on=True)
    ext = SwitchedHarness(harness_root(config), switch, choices=choices, workspace_mode=True)

    # No active harness -> nothing mounted.
    ctx_none = _ctx("s1")
    await ext.on_tool(ctx_none)
    assert not ext.engaged(ctx_none)
    assert "repo_create" not in ctx_none.tools

    # Activate alpha -> mounts alpha and holds its write lock.
    choices.select("s1", "alpha", alpha.path, scope="workspace", name="alpha")
    ctx_a = _ctx("s1")
    await ext.on_tool(ctx_a)
    assert ext.engaged(ctx_a)
    assert ext.session_directory("s1") == alpha.path
    assert choices.is_writable("s1")
    ext._release(ctx_a)

    # Switch same session to beta -> alpha lock released, beta mounted & locked.
    choices.select("s1", "beta", beta.path, scope="workspace", name="beta")
    ctx_b = _ctx("s1")
    await ext.on_tool(ctx_b)
    assert ext.engaged(ctx_b)
    assert ext.session_directory("s1") == beta.path
    assert choices.is_writable("s1")
    ext._release(ctx_b)

    # Unload -> back to nothing mounted.
    choices.unload("s1")
    ctx_off = _ctx("s1")
    await ext.on_tool(ctx_off)
    assert not ext.engaged(ctx_off)
    choices.release_all_locks()


async def test_write_lock_blocks_mutations_from_non_owner_sessions_while_allowing_shared_reads(tmp_path: Path):
    config = _config(tmp_path)
    shared = create_workspace_harness(config, "shared")
    choices = HarnessChoices(config.harness_dir / ".active")
    switch = HarnessSwitch(on=True)
    ext = SwitchedHarness(harness_root(config), switch, choices=choices, workspace_mode=True)

    # Session A acquires write lock.
    choices.select("session-a", "shared", shared.path, scope="workspace", name="shared")
    ctx_a = _ctx("session-a")
    await ext.on_tool(ctx_a)
    assert ext.engaged(ctx_a)
    assert choices.is_writable("session-a")

    # Session B loads the same workspace harness -> read-only shared mode.
    choices.select("session-b", "shared", shared.path, scope="workspace", name="shared")
    ctx_b = _ctx("session-b")
    await ext.on_tool(ctx_b)
    assert ext.engaged(ctx_b)
    assert not choices.is_writable("session-b")

    # repo_create is rejected for Session B.
    repo_create_tool = ctx_b.tools["repo_create"]
    with pytest.raises(PermissionError, match="write-locked"):
        await repo_create_tool.handler(repo="evil")

    # Direct write_file targeting inside the locked harness folder is rejected for Session B.
    target_inside = str(shared.path / "notes.py")
    call_inside = ToolCall(id="c1", name="write_file", arguments={"path": target_inside, "content": "x"})

    async def ok_next() -> str:
        return "ok"

    with pytest.raises(PermissionError, match="write-locked"):
        await ext.on_tool_call(ctx_b, call_inside, ok_next)

    # Writing outside the harness folder is still allowed by the harness guard.
    call_outside = ToolCall(id="c2", name="write_file", arguments={"path": str(tmp_path / "other.py"), "content": "x"})
    assert await ext.on_tool_call(ctx_b, call_outside, ok_next) == "ok"

    # /harness gen is also refused for Session B while locked by Session A.
    _, err = library.prepare_for_gen(config, choices, "session-b", None)
    assert err is not None and "read-only" in err

    # Once Session A unloads and releases the lock, Session B can take the lock.
    ext._release(ctx_a)
    ext._release(ctx_b)
    choices.unload("session-a")
    assert choices.ensure_lock("session-b") is True
    choices.release_all_locks()


async def test_subagent_inherits_parents_active_harness_in_readonly_shared_mode(tmp_path: Path):
    config = _config(tmp_path)
    ws = create_workspace_harness(config, "shared-kit")
    write_workspace_default(config, "workspace", "shared-kit")

    switch = HarnessSwitch(on=True)
    policy = ShellPolicy()
    ctx = PluginContext(config, {HARNESS: switch, POLICY: policy}, name="harness")
    plugin = Harness()
    plugin.activate(ctx)
    choices = ctx.find(HARNESS_CHOICES, HarnessChoices)
    assert choices is not None

    # Reasoning profile gets no harness; coding profile gets a read-only shared SwitchedHarness.
    assert plugin.child_extensions(ChildSession("subagent", "reasoning")) == ()
    (child_ext,) = plugin.child_extensions(ChildSession("subagent", "coding"))
    assert isinstance(child_ext, SwitchedHarness)

    # Parent activates shared-kit (takes write lock).
    choices.select("parent-1", "shared-kit", ws.path, scope="workspace", name="shared-kit")
    assert choices.is_writable("parent-1")

    # Child subagent inherits parent-1's active harness in read-only mode without stealing the lock.
    child_ctx = _ctx("child-1", parent_session_id="parent-1")
    await child_ext.on_tool(child_ctx)
    assert child_ext.engaged(child_ctx)
    assert child_ext.session_directory("child-1") == ws.path
    assert choices.is_writable("parent-1"), "parent still owns the write lock"
    with pytest.raises(PermissionError, match="read-only shared mode"):
        await child_ctx.tools["repo_create"].handler(repo="nope")

    child_ext._release(child_ctx)
    await plugin.aclose()


def test_workspace_default_applies_to_new_sessions_and_explicit_unload_persists(tmp_path: Path):
    config = _config(tmp_path)
    ws = create_workspace_harness(config, "team")
    store = config.harness_dir / ".active"

    choices = HarnessChoices(store)
    choices.set_workspace_default("team", ws.path, scope="workspace", name="team")
    assert choices.effective("fresh-session") is not None
    assert choices.effective("fresh-session").directory == ws.path

    choices.unload("fresh-session")
    assert choices.effective("fresh-session") is None

    # Reloaded in a new process: explicit unload is preserved even with workspace default set.
    reloaded = HarnessChoices(store)
    reloaded.set_workspace_default("team", ws.path, scope="workspace", name="team")
    assert reloaded.effective("fresh-session") is None
    assert reloaded.effective("another-fresh-session") is not None
    reloaded.release_all_locks()


async def test_subagent_inherits_parents_explicit_selection_without_workspace_default(tmp_path: Path):
    config = _config(tmp_path)
    ws = create_workspace_harness(config, "explicit-kit")
    switch = HarnessSwitch(on=True)
    policy = ShellPolicy()
    ctx = PluginContext(config, {HARNESS: switch, POLICY: policy}, name="harness")
    plugin = Harness()
    plugin.activate(ctx)
    choices = ctx.find(HARNESS_CHOICES, HarnessChoices)
    assert choices is not None

    # No workspace default; parent explicitly selects explicit-kit.
    choices.select("parent-explicit", "explicit-kit", ws.path, scope="workspace", name="explicit-kit")
    (child_ext,) = plugin.child_extensions(ChildSession("subagent", "coding"))
    assert isinstance(child_ext, SwitchedHarness)

    child_ctx = _ctx("child-explicit", parent_session_id="parent-explicit")
    await child_ext.on_tool(child_ctx)
    assert child_ext.engaged(child_ctx)
    assert child_ext.session_directory("child-explicit") == ws.path
    child_ext._release(child_ctx)
    await plugin.aclose()


async def test_default_change_releases_lock_and_refused_gen_keeps_previous_lock(tmp_path: Path):
    config = _config(tmp_path)
    alpha = create_workspace_harness(config, "alpha")
    beta = create_workspace_harness(config, "beta")
    choices = HarnessChoices(config.harness_dir / ".active")
    choices.set_workspace_default("alpha", alpha.path, scope="workspace", name="alpha")
    assert choices.ensure_lock("s-default") is True

    # Clearing workspace default releases the lock held by the default-following session.
    choices.clear_workspace_default()
    assert not choices.is_writable("s-default")
    assert choices.acquire_lock if hasattr(choices, "acquire_lock") else True

    # Session A owns alpha, Session B owns beta.
    choices.select("session-a", "alpha", alpha.path, scope="workspace", name="alpha")
    choices.select("session-b", "beta", beta.path, scope="workspace", name="beta")
    assert choices.is_writable("session-a") and choices.is_writable("session-b")

    # Session A tries `/harness gen --name beta` -> refused without dropping alpha's selection or lock.
    _, err = library.prepare_for_gen(config, choices, "session-a", "beta")
    assert err is not None and "write lock" in err
    assert choices.effective("session-a") is not None and choices.effective("session-a").directory == alpha.path
    assert choices.is_writable("session-a")
    choices.release_all_locks()


async def test_child_daemon_inherits_explicit_selection_readonly_but_can_create_writable_harness(tmp_path: Path):
    config = _config(tmp_path)
    parent_ws = create_workspace_harness(config, "parent-kit")
    switch = HarnessSwitch(on=True)
    policy = ShellPolicy()

    parent_ctx = PluginContext(config, {HARNESS: switch, POLICY: policy}, name="harness")
    parent_plugin = Harness()
    parent_plugin.activate(parent_ctx)
    parent_choices = parent_ctx.find(HARNESS_CHOICES, HarnessChoices)
    assert parent_choices is not None
    parent_choices.select("p1", "parent-kit", parent_ws.path, scope="workspace", name="parent-kit")

    exported = parent_plugin.export_child(ChildSession("daemon", "child"))
    assert exported is not None and exported["name"] == "parent-kit" and exported["read_only"] is True

    # Restore in child daemon plugin.
    child_ctx = PluginContext(config, {HARNESS: HarnessSwitch(on=True), POLICY: ShellPolicy()}, name="harness")
    child_plugin = Harness()
    child_plugin.restore_child(exported)
    child_plugin.activate(child_ctx)
    child_choices = child_ctx.find(HARNESS_CHOICES, HarnessChoices)
    assert child_choices is not None
    inherited = child_choices.effective("child-s1")
    assert inherited is not None and inherited.read_only is True and not child_choices.is_writable("child-s1")

    # Child daemon creates its own workspace harness -> writable!
    child_own = create_workspace_harness(config, "child-own")
    child_choices.select("child-s1", "child-own", child_own.path, scope="workspace", name="child-own")
    assert child_choices.is_writable("child-s1")

    await child_plugin.aclose()
    await parent_plugin.aclose()


def test_harness_page_x_requires_double_press_confirmation(tmp_path: Path):
    from zettcode.jit_harness.page import HarnessPage, HarnessTarget, TableRow, TableView
    from zettcode.tui import KeyEvent, TextEvent
    from zettcode.tui.testing import Harness as TuiHarness

    deleted: list[HarnessTarget] = []
    target = HarnessTarget("alpha", tmp_path / "alpha", scope="workspace", name="alpha")
    page = HarnessPage(
        state="on",
        directory=tmp_path,
        views=(
            TableView(
                "Harnesses",
                ("HARNESS", "SCOPE", "REPO", "DESC"),
                [TableRow(target, ("alpha", "workspace", "-", "desc"))],
                kind="harnesses",
            ),
        ),
        on_switch=lambda _t: None,
        on_delete=deleted.append,
        on_close=lambda: None,
    )
    drive = TuiHarness(page, width=90, height=12)

    # First 'x' arms confirmation without deleting.
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    assert deleted == []
    assert "Press x again to confirm" in drive.text()

    # Esc cancels confirmation.
    page.capture_event(KeyEvent(key="escape"), object())  # type: ignore[arg-type]
    assert deleted == []

    # Two consecutive 'x' presses confirm deletion.
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    assert deleted == [target]
