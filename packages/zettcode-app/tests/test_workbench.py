"""Tests for multi-workspace workbench ordering, anti-jitter, persistence, and discovery."""

from __future__ import annotations

from pathlib import Path

from zettcode.app.agent.workbench import (
    TIER4_DISPLAY_CAP,
    TuiSessionState,
    WorkbenchState,
    discover_disk_sessions,
    external_session_key,
    load_workbench_prefs,
    native_session_key,
    save_workbench_prefs,
)
from zettcode.engine.storage.store import SessionStore
from zettcode.sdk.external_session import ForegroundSession


def test_session_priority_tiers_put_live_attention_above_pinned(tmp_path: Path):
    wb = WorkbenchState(tmp_path / "repo")
    ws = wb.ensure_workspace(tmp_path / "repo")

    idle_new = TuiSessionState("s-idle-new", ws.path, title="idle new", status="idle", last_activity_at=50.0)
    idle_old = TuiSessionState("s-idle-old", ws.path, title="idle old", status="idle", last_activity_at=10.0)
    pinned = TuiSessionState("s-pinned", ws.path, title="pinned", status="idle", pinned=True, last_activity_at=5.0)
    unread = TuiSessionState("s-unread", ws.path, title="unread", status="idle", unread=True, last_activity_at=20.0)
    work_old = TuiSessionState("s-work-old", ws.path, title="work old", status="working", turn_started_at=100.0)
    work_new = TuiSessionState("s-work-new", ws.path, title="work new", status="working", turn_started_at=200.0)
    wait_first = TuiSessionState("s-wait-1", ws.path, title="wait 1", status="waiting_approval", attention_since=30.0)
    wait_second = TuiSessionState("s-wait-2", ws.path, title="wait 2", status="waiting_question", attention_since=40.0)

    for item in (idle_old, idle_new, pinned, unread, work_old, work_new, wait_second, wait_first):
        wb.add_session(item)

    order = [s.key for s in wb.ordered_sessions(ws.path)]
    assert order == [
        "s-wait-1",
        "s-wait-2",
        "s-work-new",
        "s-work-old",
        "s-unread",
        "s-pinned",
        "s-idle-new",
        "s-idle-old",
    ]


def test_workspace_ordering_surfaces_attention_and_working_above_pinned(tmp_path: Path):
    repo_pin = tmp_path / "pinned"
    repo_work = tmp_path / "working"
    repo_wait = tmp_path / "waiting"
    repo_idle = tmp_path / "idle"

    wb = WorkbenchState(repo_idle, now=100.0)
    wb.ensure_workspace(repo_pin, pinned=True, added_at=1.0)
    wb.ensure_workspace(repo_work, added_at=2.0)
    wb.ensure_workspace(repo_wait, added_at=3.0)

    wb.add_session(TuiSessionState("a", repo_pin, status="idle", last_activity_at=10.0))
    wb.add_session(TuiSessionState("b", repo_work, status="working", turn_started_at=20.0))
    wb.add_session(TuiSessionState("c", repo_wait, status="waiting_approval", attention_since=15.0))
    wb.add_session(TuiSessionState("d", repo_idle, status="idle", last_activity_at=999.0))

    assert wb.ordered_workspaces() == [
        repo_wait.resolve(),
        repo_work.resolve(),
        repo_pin.resolve(),
        repo_idle.resolve(),
    ]


def test_newly_added_workspace_is_prioritized_without_being_pinned(tmp_path: Path):
    """A newly added unpinned workspace sorts ahead of older unpinned ones even with older live activity."""
    repo_old = tmp_path / "old"
    repo_new = tmp_path / "new"
    wb = WorkbenchState(repo_old, now=10.0)
    wb.add_session(TuiSessionState("old", repo_old, status="idle", last_activity_at=20.0))
    wb.ensure_workspace(repo_new, added_at=500.0)

    assert wb.workspaces[repo_new.resolve()].pinned is False
    assert wb.ordered_workspaces()[0] == repo_new.resolve()


def test_session_activity_does_not_make_an_older_workspace_newer(tmp_path: Path):
    """Creating a session or touching history must not bump a workspace's added_at order."""
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    wb = WorkbenchState(repo_a, now=1.0)
    wb.ensure_workspace(repo_b, added_at=2.0)
    wb.add_session(TuiSessionState("later-session", repo_a, status="idle", last_activity_at=999.0))

    assert wb.workspaces[repo_a.resolve()].added_at == 1.0
    assert wb.ordered_workspaces()[0] == repo_b.resolve()


def test_restart_restores_the_primary_workspace_added_order(tmp_path: Path):
    primary = tmp_path / "primary"
    added_later = tmp_path / "later"
    primary.mkdir()
    added_later.mkdir()
    prefs = tmp_path / "workspaces.json"
    wb = WorkbenchState(primary, now=10.0)
    wb.workspaces[primary.resolve()].added_at = 1.0
    wb.ensure_workspace(added_later, added_at=5.0)
    save_workbench_prefs(wb, prefs)

    restored = WorkbenchState(primary, now=999.0)
    load_workbench_prefs(restored, prefs)

    assert restored.workspaces[primary.resolve()].added_at == 1.0
    assert restored.ordered_workspaces()[0] == added_later.resolve()


def test_sort_freeze_and_sticky_reading_prevent_jitter(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    unread = TuiSessionState("s1", repo, status="idle", unread=True, last_activity_at=10.0)
    other = TuiSessionState("s2", repo, status="idle", last_activity_at=50.0)
    wb.add_session(unread)
    wb.add_session(other)

    assert [s.key for s in wb.ordered_sessions(repo)] == ["s1", "s2"]

    # Freeze ordering while user navigates sidebar; changing status does not jump rows.
    wb.set_sort_frozen(True)
    other.status = "working"
    other.turn_started_at = 200.0
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s1", "s2"]

    wb.set_sort_frozen(False)
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s2", "s1"]

    # Sticky reading: clicking unread clears the badge visually without dropping it until switch away.
    other.status = "idle"
    wb.activate_session("s1")
    assert unread.unread is False
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s1", "s2"]

    wb.activate_session("s2")
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s2", "s1"]


def test_tier4_display_cap_and_show_all_history_toggle(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    for idx in range(TIER4_DISPLAY_CAP + 8):
        wb.add_session(TuiSessionState(f"s{idx}", repo, status="unloaded", last_activity_at=float(idx)))
    wb.add_session(TuiSessionState("live", repo, status="working", turn_started_at=1.0))

    visible, hidden = wb.visible_sessions(repo)
    assert hidden == 8
    assert len(visible) == TIER4_DISPLAY_CAP + 1
    assert visible[0].key == "live"
    assert wb.can_collapse_history(repo) is False

    # Incremental +5 paging avoids expanding all history at once.
    wb.expand_workspace_history(repo, step=5)
    visible_page2, hidden_page2 = wb.visible_sessions(repo)
    assert hidden_page2 == 3
    assert len(visible_page2) == TIER4_DISPLAY_CAP + 6
    assert wb.can_collapse_history(repo) is True

    # Show less collapses back cleanly to the compact initial page.
    wb.collapse_workspace_history(repo)
    visible_collapsed, hidden_collapsed = wb.visible_sessions(repo)
    assert hidden_collapsed == 8
    assert len(visible_collapsed) == TIER4_DISPLAY_CAP + 1
    assert wb.can_collapse_history(repo) is False

    wb.workspaces[repo.resolve()].show_all_history = True
    visible_all, hidden_all = wb.visible_sessions(repo)
    assert hidden_all == 0
    assert len(visible_all) == TIER4_DISPLAY_CAP + 9


def test_workspaces_json_round_trip(tmp_path: Path):
    prefs_file = tmp_path / "workspaces.json"
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    repo_deleted = tmp_path / "deleted-wt"
    repo_a.mkdir()
    repo_b.mkdir()
    repo_deleted.mkdir()
    wb = WorkbenchState(repo_a, now=12.0)
    wb.sidebar_width = 32
    wb.ensure_workspace(repo_a, pinned=True, collapsed=False, default_harness="codex")
    wb.ensure_workspace(repo_b, collapsed=True, show_all_history=True)
    wb.ensure_workspace(repo_deleted)
    save_workbench_prefs(wb, prefs_file)
    repo_deleted.rmdir()

    restored = WorkbenchState(repo_a)
    load_workbench_prefs(restored, prefs_file)
    assert restored.sidebar_width == 32
    assert restored.workspaces[repo_a.resolve()].pinned is True
    assert restored.workspaces[repo_a.resolve()].default_harness == "codex"
    assert restored.workspaces[repo_b.resolve()].collapsed is True
    assert restored.workspaces[repo_b.resolve()].show_all_history is True
    assert repo_deleted.resolve() not in restored.workspaces


async def test_discover_disk_sessions_mixes_native_and_external(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))

    repo = tmp_path / "project"
    repo.mkdir()
    native_store = SessionStore(store, repo)
    await native_store.append("native-1", "req-1", UserMessage(content="hi"))
    await native_store.set_title("native-1", "Fix layout")

    ext = ForegroundSession.create(repo, "codex", "gpt-5")

    found = discover_disk_sessions(store=store, registry_root=reg_root)
    keys = {item.key for item in found}
    assert native_session_key("native-1") in keys
    assert external_session_key("codex", ext.id) in keys


async def test_discover_excludes_daemons_and_deleted_worktrees(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.daemon.state import BEAT_FILE, Registry

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))

    live_ws = tmp_path / "live-wt"
    deleted_ws = tmp_path / "deleted-wt"
    live_ws.mkdir()
    deleted_ws.mkdir()

    live_store = SessionStore(store, live_ws)
    await live_store.append("user-sess", "r1", UserMessage(content="user"))
    await live_store.append("daemon-by-parent", "r2", UserMessage(content="bg"))
    live_store.index_daemon_parent("daemon-by-parent", "user-sess")
    await live_store.append("daemon-by-registry", "r3", UserMessage(content="bg2"))
    rec = Registry(reg_root).record(live_ws, "daemon-by-registry", create=True)
    (rec.folder / BEAT_FILE).write_text("1", encoding="utf-8")

    deleted_store = SessionStore(store, deleted_ws)
    await deleted_store.append("stale-sess", "r4", UserMessage(content="old"))
    for child in deleted_ws.iterdir():
        child.unlink()
    deleted_ws.rmdir()

    found = discover_disk_sessions(store=store, registry_root=reg_root)
    keys = {item.key for item in found}
    assert keys == {native_session_key("user-sess")}


async def test_discover_uses_effective_updated_at_and_sorts_latest_session_first(tmp_path: Path, monkeypatch):
    import os
    from time import time

    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.records import STORE_FILE

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))

    repo = tmp_path / "repo"
    repo.mkdir()
    native_store = SessionStore(store, repo)
    await native_store.append("older-created-active-now", "r1", UserMessage(content="first"))
    await native_store.append("newer-created-idle", "r2", UserMessage(content="second"))

    ws_folder = next(p for p in store.iterdir() if p.is_dir())
    old_data = ws_folder / "older-created-active-now" / STORE_FILE
    new_data = ws_folder / "newer-created-idle" / STORE_FILE
    future = time() + 600.0
    os.utime(new_data, (1000.0, 1000.0))
    os.utime(old_data, (future, future))

    found = discover_disk_sessions(store=store, registry_root=reg_root)
    wb = WorkbenchState(repo)
    for item in found:
        wb.add_session(
            TuiSessionState(
                key=item.key,
                workspace=item.workspace,
                session_id=item.session_id,
                last_activity_at=item.updated_at,
                status="unloaded",
            )
        )
    ordered = [s.session_id for s in wb.ordered_sessions(repo)]
    assert ordered[0] == "older-created-active-now"


async def test_discover_workspace_sessions_pages_on_demand_and_detects_os_lock(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import discover_workspace_sessions, is_native_session_locked
    from zettcode.engine.storage import LOCK_FILE
    from zettcode.filelock import SingletonLock

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))

    repo = tmp_path / "repo"
    repo.mkdir()
    native_store = SessionStore(store, repo)
    for idx in range(14):
        await native_store.append(f"sess-{idx:02d}", "r1", UserMessage(content=f"msg {idx}"))

    initial = discover_disk_sessions(store=store, registry_root=reg_root, max_per_workspace=5)
    assert len(initial) == 5
    assert any(item.has_more_on_disk for item in initial)

    page2, more2 = discover_workspace_sessions(repo, limit=10, store=store, registry_root=reg_root)
    assert len(page2) == 10 and more2 is True

    all_items, more_all = discover_workspace_sessions(repo, limit=20, store=store, registry_root=reg_root)
    assert len(all_items) == 14 and more_all is False

    # OS session.lock held by another process is detected cleanly.
    target_dir = native_store.session_dir("sess-00")
    assert is_native_session_locked(repo, "sess-00", store=store) is False
    lock = SingletonLock(target_dir / LOCK_FILE)
    assert lock.acquire() is True
    try:
        assert is_native_session_locked(repo, "sess-00", store=store) is True
    finally:
        lock.release()
    assert is_native_session_locked(repo, "sess-00", store=store) is False


async def test_load_native_session_snapshot_restores_usage_and_cache_hit(tmp_path: Path) -> None:
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from zettcode.app.agent.workbench import load_native_session_snapshot
    from zettcode.engine.storage.store import SessionStore

    repo = tmp_path / "repo"
    repo.mkdir()
    store = tmp_path / "store"
    session_store = SessionStore(store, repo)
    await session_store.append("sess-cache", "r1", UserMessage(content="hello"))
    await session_store.append(
        "sess-cache",
        "r1",
        AssistantMessage(content="world"),
        usage=ModelUsage(input_tokens=10_000, output_tokens=500, cache_read_tokens=8_000),
    )
    await session_store.set_title("sess-cache", "Cached conversation")

    snap = load_native_session_snapshot(repo, "sess-cache", store=store)

    assert snap.title == "Cached conversation"
    assert snap.usage.requests == 1
    assert snap.usage.input_tokens == 10_000
    assert snap.usage.cache_read_tokens == 8_000
    assert snap.usage.context_tokens == 10_000
    assert snap.usage.cache_hit_rate == 0.8
