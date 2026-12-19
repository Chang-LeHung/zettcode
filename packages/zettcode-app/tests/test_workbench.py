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
    workspace_activity_score,
)
from zettcode.engine.storage.store import SessionStore
from zettcode.sdk.external_session import ForegroundSession


def test_sessions_sort_by_last_activity_with_pinned_first_and_status_never_reorders(tmp_path: Path):
    wb = WorkbenchState(tmp_path / "repo")
    ws = wb.ensure_workspace(tmp_path / "repo")

    def make(key: str, activity: float, **fields) -> TuiSessionState:
        return TuiSessionState(key, ws.path, title=key, last_activity_at=activity, **fields)

    for item in (
        make("s-idle-old", 10.0, status="idle"),
        make("s-idle-new", 50.0, status="idle"),
        make("s-pinned", 5.0, status="idle", pinned=True),
        make("s-unread", 20.0, status="idle", unread=True),
        make("s-work", 40.0, status="working", turn_started_at=1.0),
        make("s-wait", 30.0, status="waiting_approval", attention_since=1.0),
    ):
        wb.add_session(item)

    # Pinned stays on top; everything else is purely by last activity, regardless of live status.
    assert [s.key for s in wb.ordered_sessions(ws.path)] == [
        "s-pinned",
        "s-idle-new",
        "s-work",
        "s-wait",
        "s-unread",
        "s-idle-old",
    ]

    # A background status change does not move a row.
    wb.sessions["s-idle-old"].status = "waiting_question"
    assert wb.ordered_sessions(ws.path)[-1].key == "s-idle-old"


def test_workspace_score_uses_capped_recency_tiers_and_ignores_untouched_drafts(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    repo = tmp_path / "repo"

    def sess(key: str, age_days: float) -> TuiSessionState:
        return TuiSessionState(key, repo, session_id=key, status="unloaded", last_activity_at=now - age_days * day)

    assert workspace_activity_score([sess("a", 0.5), sess("b", 0.9)], now=now) == 6  # 3 + 3, at the 24h cap
    assert workspace_activity_score([sess(f"a{i}", 0.5) for i in range(3)], now=now) == 6  # capped at 6
    assert workspace_activity_score([sess("a", 1.5)], now=now) == 2
    assert workspace_activity_score([sess(f"a{i}", 1.5) for i in range(5)], now=now) == 4  # capped
    assert workspace_activity_score([sess("a", 5.0)], now=now) == 1
    assert workspace_activity_score([sess(f"a{i}", 5.0) for i in range(6)], now=now) == 2  # capped
    assert workspace_activity_score([sess("a", 8.0), sess("b", 90.0)], now=now) == 0
    # An unloaded discovered session whose file is still only a header (an opened draft) adds nothing.
    empty_disk = TuiSessionState(
        "native:draft", repo, session_id="draft", status="unloaded", has_messages=False, last_activity_at=now
    )
    assert workspace_activity_score([empty_disk], now=now) == 0
    empty_disk.has_messages = True
    assert workspace_activity_score([empty_disk], now=now) == 3
    # A fresh, never-used [+] draft (even with its WELCOME banner) adds nothing.
    draft = TuiSessionState("draft:1", repo, last_activity_at=now - 10.0)
    draft.transcript.welcome("Welcome to ZettCode")
    assert workspace_activity_score([draft], now=now) == 0
    # Once the draft gets a real user turn (or starts running), it scores immediately.
    draft.transcript.user_message("hello")
    assert workspace_activity_score([draft], now=now) == 3
    # An untouched empty startup primary session also adds nothing until it has real activity.
    empty_primary = TuiSessionState("native:p1", repo, session_id="p1", last_activity_at=now, is_primary_local=True)
    empty_primary.transcript.welcome("Welcome")
    assert workspace_activity_score([empty_primary], now=now) == 0
    empty_primary.transcript.user_message("first prompt")
    assert workspace_activity_score([empty_primary], now=now) == 3
    # Non-finite activity is ignored even with evidence of a conversation.
    bad = TuiSessionState("bad", repo, turn_started_at=now, last_activity_at=float("nan"))
    assert workspace_activity_score([bad], now=now) == 0


def test_workspace_score_recency_boundaries_are_inclusive(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    session = TuiSessionState("native:history", tmp_path, session_id="history", status="unloaded", has_messages=True)
    for cutoff, at_cutoff, past_cutoff in ((day, 3, 2), (2 * day, 2, 1), (7 * day, 1, 0)):
        session.last_activity_at = now - cutoff
        assert workspace_activity_score([session], now=now) == at_cutoff
        session.last_activity_at -= 1
        assert workspace_activity_score([session], now=now) == past_cutoff


def test_workspace_score_excludes_empty_renamed_bound_and_command_only_sessions(tmp_path: Path):
    now = 10_000_000.0
    renamed = TuiSessionState("native:p1", tmp_path, title="Renamed", last_activity_at=now, is_primary_local=True)
    bound = TuiSessionState("native:s1", tmp_path, session_id="s1", last_activity_at=now, unread=True)
    assert workspace_activity_score([renamed, bound], now=now) == 0

    for session in (renamed, bound):
        session.status = "working"
        session.transcript.notice("Command started")
        session.transcript.markdown("Command output")
        session.transcript.wait_for_model("Command running", tips=False)
    assert workspace_activity_score([renamed, bound], now=now) == 0
    renamed.transcript.settle_wait("Command done")
    renamed.transcript.start_compaction()
    assert workspace_activity_score([renamed], now=now) == 0
    renamed.turn_started_at = now  # Now a real turn starts, even before its first transcript entry.
    assert workspace_activity_score([renamed, bound], now=now) == 3

    bound.turn_started_at = now
    assert workspace_activity_score([bound], now=now) == 3


def test_workspace_score_keeps_idle_hydrated_conversations(tmp_path: Path):
    from zettcode.sdk.external_history import TURN_END, HistoryEvent
    from zettcode.sdk.types import Usage

    now = 10_000_000.0
    native = TuiSessionState("native:s1", tmp_path, session_id="s1", status="unloaded", last_activity_at=now)
    assert workspace_activity_score([native], now=now) == 3
    native.status = "idle"
    native.transcript.append_answer("Restored answer")
    assert workspace_activity_score([native], now=now) == 3
    native.transcript.clear()
    native.usage = Usage(requests=1)
    assert workspace_activity_score([native], now=now) == 3

    external = TuiSessionState("ext:codex:s2", tmp_path, runtime_kind="external", session_id="s2", last_activity_at=now)
    assert workspace_activity_score([external], now=now) == 0
    external.external_events = (HistoryEvent(1, TURN_END, {"interrupted": True}),)
    external.transcript.notice("Interrupted")
    assert workspace_activity_score([external], now=now) == 3


def test_workspaces_sort_by_pin_then_score_then_added_at_not_live_status(tmp_path: Path):
    now = 1_000_000.0
    day = 86_400.0
    repo_pin = tmp_path / "pinned"
    repo_hot = tmp_path / "hot"
    repo_warm = tmp_path / "warm"
    repo_cold_new = tmp_path / "cold-new"
    repo_cold_old = tmp_path / "cold-old"

    wb = WorkbenchState(repo_cold_old, now=1.0, clock=lambda: now)
    wb.ensure_workspace(repo_pin, pinned=True, added_at=1.0)
    wb.ensure_workspace(repo_hot, added_at=2.0)
    wb.ensure_workspace(repo_warm, added_at=3.0)
    wb.ensure_workspace(repo_cold_new, added_at=500.0)

    for key, repo, age in (
        ("p", repo_pin, 30 * day),
        ("h", repo_hot, 3600),
        ("w", repo_warm, 5 * day),
        ("c", repo_cold_old, 40 * day),
    ):
        wb.add_session(
            TuiSessionState(key, repo, session_id=key, status="unloaded", has_messages=True, last_activity_at=now - age)
        )
    # A live status without conversation evidence does not hoist a cold workspace above warmer ones.
    wb.add_session(TuiSessionState("b", repo_cold_new, status="waiting_approval", last_activity_at=now))

    assert wb.ordered_workspaces() == [
        repo_pin.resolve(),
        repo_hot.resolve(),
        repo_warm.resolve(),
        repo_cold_new.resolve(),  # equal score (0): newer added_at first
        repo_cold_old.resolve(),
    ]
    assert wb.workspace_score(repo_hot) == 3 and wb.workspace_score(repo_warm) == 1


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


def test_sort_anchor_holds_the_selected_row_while_the_rest_keeps_sorting_live(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    unread = TuiSessionState("s1", repo, status="idle", unread=True, last_activity_at=10.0)
    s2 = TuiSessionState("s2", repo, status="idle", last_activity_at=50.0)
    s3 = TuiSessionState("s3", repo, status="idle", last_activity_at=30.0)
    wb.add_session(unread)
    wb.add_session(s2)
    wb.add_session(s3)

    # Strictly by last activity: unread/status are badges, not ordering inputs.
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s2", "s3", "s1"]

    # Anchor the selected row (s3, second visible session): it stays at its place while the other rows
    # keep sorting live around it.
    wb.set_sort_anchor(repo, "s3")
    assert wb.sort_frozen is True
    unread.last_activity_at = 100.0
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s1", "s3", "s2"]
    s4 = TuiSessionState("s4", repo, status="idle", last_activity_at=200.0)
    wb.add_session(s4)
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s4", "s3", "s1", "s2"]

    # Moving the highlight re-anchors the newly selected row where it is displayed (third); the others
    # keep sorting live around it.
    wb.set_sort_anchor(repo, "s1")
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s4", "s2", "s1", "s3"]
    s2.last_activity_at = 300.0
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s2", "s4", "s1", "s3"]

    # Releasing the anchor sorts the whole list live again.
    wb.clear_sort_anchor()
    assert wb.sort_frozen is False
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s2", "s4", "s1", "s3"]
    s2.last_activity_at = 1.0
    assert [s.key for s in wb.visible_sessions(repo)[0]] == ["s4", "s1", "s3", "s2"]

    # Reading an unread session clears its badge without moving it.
    wb.activate_session("s1")
    assert unread.unread is False
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s4", "s1", "s3", "s2"]
    wb.activate_session("s2")
    assert [s.key for s in wb.ordered_sessions(repo)] == ["s4", "s1", "s3", "s2"]


def test_sort_anchor_holds_a_workspace_row_while_other_workspaces_sort_live(tmp_path: Path):
    now = 10_000_000.0
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    repo_c = tmp_path / "c"
    wb = WorkbenchState(repo_a, now=1.0, clock=lambda: now)
    wb.ensure_workspace(repo_b, added_at=2.0)
    wb.ensure_workspace(repo_c, added_at=3.0)
    # Every score is 0: newer added_at first.
    assert wb.ordered_workspaces() == [repo_c.resolve(), repo_b.resolve(), repo_a.resolve()]

    # The reader's workspace row (b, middle) stays put; the others re-sort live around it.
    wb.set_sort_anchor(repo_b)
    a1 = TuiSessionState("a1", repo_a, status="idle", last_activity_at=now)
    a1.transcript.user_message("work")
    wb.add_session(a1)
    assert wb.ordered_workspaces() == [repo_a.resolve(), repo_b.resolve(), repo_c.resolve()]
    c1 = TuiSessionState("c1", repo_c, status="idle", last_activity_at=now)
    c1.transcript.user_message("work")
    wb.add_session(c1)
    assert wb.ordered_workspaces() == [repo_c.resolve(), repo_b.resolve(), repo_a.resolve()]
    # Even becoming the busiest workspace does not move the anchored row.
    for key in ("b1", "b2"):
        busy = TuiSessionState(key, repo_b, status="idle", last_activity_at=now)
        busy.transcript.user_message("work")
        wb.add_session(busy)
    assert wb.ordered_workspaces() == [repo_c.resolve(), repo_b.resolve(), repo_a.resolve()]

    wb.clear_sort_anchor()
    assert wb.ordered_workspaces() == [repo_b.resolve(), repo_c.resolve(), repo_a.resolve()]


def test_anchor_waits_for_discovery_and_reanchors_after_merge(tmp_path: Path):
    now = 10_000_000.0
    repo_recent = tmp_path / "recent"
    repo_later_added = tmp_path / "later-added"
    wb = WorkbenchState(repo_recent, now=1.0, clock=lambda: now)
    wb.ensure_workspace(repo_later_added, added_at=500.0)
    wb.discovery_pending = True

    # The sidebar is focused while the disk scan is still running: pre-discovery every workspace scores 0,
    # so the live order is added_at only, and the anchor must not pin that order (nor report itself in force).
    wb.set_sort_anchor(repo_recent)
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [repo_later_added.resolve(), repo_recent.resolve()]

    # Discovery merges while the sidebar stays anchored: the held row is put back where the discovered
    # order places it (top), then held there.
    wb.add_session(TuiSessionState("native:s1", repo_recent, session_id="s1", status="unloaded", last_activity_at=now))
    assert wb.ordered_workspaces() == [repo_recent.resolve(), repo_later_added.resolve()]
    wb.finish_discovery()
    assert wb.sort_frozen is True
    assert wb.ordered_workspaces() == [repo_recent.resolve(), repo_later_added.resolve()]

    # Held from discovery on: newer activity in the other workspace does not move the anchored row.
    wb.add_session(
        TuiSessionState("native:s2", repo_later_added, session_id="s2", status="unloaded", last_activity_at=now)
    )
    wb.add_session(
        TuiSessionState("native:s3", repo_later_added, session_id="s3", status="unloaded", last_activity_at=now)
    )
    assert wb.ordered_workspaces() == [repo_recent.resolve(), repo_later_added.resolve()]

    # Releasing the anchor sorts live again and the accumulated activity (6 vs 3) moves the other workspace ahead.
    wb.clear_sort_anchor()
    assert wb.ordered_workspaces() == [repo_later_added.resolve(), repo_recent.resolve()]


def test_anchored_tier4_session_stays_visible_when_the_display_cap_overflows(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    for idx in range(TIER4_DISPLAY_CAP):
        wb.add_session(TuiSessionState(f"s{idx}", repo, status="idle", last_activity_at=float(idx)))
    visible, hidden = wb.visible_sessions(repo)
    assert [s.key for s in visible] == ["s4", "s3", "s2", "s1", "s0"]
    assert hidden == 0

    # Anchor the oldest row at the bottom of the cap; a newer session overflows the cap, but the held row
    # must not vanish from the list.
    wb.set_sort_anchor(repo, "s0")
    wb.add_session(TuiSessionState("s-new", repo, status="idle", last_activity_at=99.0))
    visible, hidden = wb.visible_sessions(repo)
    assert [s.key for s in visible] == ["s-new", "s4", "s3", "s2", "s0", "s1"]
    assert hidden == 0

    # Once released, the same overflow hides the oldest row again.
    wb.clear_sort_anchor()
    visible, hidden = wb.visible_sessions(repo)
    assert [s.key for s in visible] == ["s-new", "s4", "s3", "s2", "s1"]
    assert hidden == 1


def test_sort_anchor_clears_when_the_anchored_workspace_is_removed(tmp_path: Path):
    now = 10_000_000.0
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    wb = WorkbenchState(repo_a, now=1.0, clock=lambda: now)
    wb.ensure_workspace(repo_b, added_at=2.0)
    wb.set_sort_anchor(repo_a)
    assert wb.sort_frozen is True

    del wb.workspaces[repo_a.resolve()]
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [repo_b.resolve()]

    # Re-adding the workspace does not revive the stale anchor at its old index.
    wb.ensure_workspace(repo_a, added_at=3.0)
    assert wb.sort_frozen is False
    assert wb.ordered_workspaces() == [repo_a.resolve(), repo_b.resolve()]


def test_next_attention_prefers_oldest_blocked_then_newest_unread(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    wb.add_session(TuiSessionState("cur", repo))
    wb.activate_session("cur")
    wb.add_session(TuiSessionState("u-old", repo, unread=True, last_activity_at=10.0))
    wb.add_session(TuiSessionState("u-new", repo, unread=True, last_activity_at=20.0))
    assert wb.next_attention_or_unread().key == "u-new"
    wb.add_session(TuiSessionState("w2", repo, status="waiting_approval", attention_since=40.0))
    wb.add_session(TuiSessionState("w1", repo, status="waiting_question", attention_since=30.0))
    assert wb.next_attention_or_unread().key == "w1"


def test_tier4_display_cap_and_show_all_history_toggle(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    for idx in range(TIER4_DISPLAY_CAP + 8):
        wb.add_session(TuiSessionState(f"s{idx}", repo, status="unloaded", last_activity_at=float(idx)))
    wb.add_session(TuiSessionState("live", repo, status="working", turn_started_at=1.0, last_activity_at=10_000.0))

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
    from datetime import datetime, timezone

    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.records import STORE_FILE, STORE_VERSION, SessionLine

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))

    repo = tmp_path / "project"
    repo.mkdir()
    native_store = SessionStore(store, repo)
    await native_store.append("native-1", "req-1", UserMessage(content="hi"))
    await native_store.set_title("native-1", "Fix layout")

    # A session folder holding only its header line was opened and never prompted; a header longer than the
    # old 8 KiB probe still finds the message behind it.
    ws_folder = next(p for p in store.iterdir() if p.is_dir())
    header_only = ws_folder / "header-only-1"
    header_only.mkdir()
    (header_only / STORE_FILE).write_text(
        SessionLine(
            version=STORE_VERSION, session_id="header-only-1", created_at=datetime.now(timezone.utc)
        ).model_dump_json()
        + "\n",
        encoding="utf-8",
    )
    long_header = ws_folder / "long-header-1"
    long_header.mkdir()
    (long_header / STORE_FILE).write_text("x" * 9000 + "\n" + '{"kind":"user"}\n', encoding="utf-8")
    long_draft = ws_folder / "long-draft-1"
    long_draft.mkdir()
    (long_draft / STORE_FILE).write_text("x" * 9000 + "\n", encoding="utf-8")
    no_newline = ws_folder / "no-newline-1"
    no_newline.mkdir()
    (no_newline / STORE_FILE).write_text("x" * 20_000, encoding="utf-8")

    ext = ForegroundSession.create(repo, "codex", "gpt-5")
    from zettcode.engine.storage.layout import find_workspace

    ext_folder = find_workspace(reg_root / "external-history", repo)
    with (ext_folder / ext.id / "events.jsonl").open("ab") as journal:
        journal.write(b'{"turn": 1, "kind": "user", "payload": {"text": "hi"}}\n')
    broken = ForegroundSession.create(repo, "codex", "gpt-5")
    with (ext_folder / broken.id / "events.jsonl").open("ab") as journal:
        journal.write(b"{not json}\n")

    found = discover_disk_sessions(store=store, registry_root=reg_root)
    by_key = {item.key: item for item in found}
    assert native_session_key("native-1") in by_key
    assert by_key[native_session_key("native-1")].has_messages is True
    assert by_key[native_session_key("header-only-1")].has_messages is False
    assert by_key[native_session_key("long-header-1")].has_messages is True
    assert by_key[native_session_key("long-draft-1")].has_messages is False
    assert by_key[native_session_key("no-newline-1")].has_messages is False
    assert by_key[external_session_key("codex", ext.id)].has_messages is True
    assert by_key[external_session_key("codex", broken.id)].has_messages is True


async def test_session_has_messages_helpers_match_discovery_without_creating_folders(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import external_session_has_messages, native_session_has_messages
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import STORE_FILE

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))
    repo = tmp_path / "project"
    repo.mkdir()

    # A missing store is answered without creating one.
    assert native_session_has_messages(repo, "missing-1", store=store) is False
    assert not store.exists()

    native_store = SessionStore(store, repo)
    await native_store.append("native-1", "req-1", UserMessage(content="hi"))
    ws_folder = next(p for p in store.iterdir() if p.is_dir())
    header_only = ws_folder / "header-only-1"
    header_only.mkdir()
    (header_only / STORE_FILE).write_text("header\n", encoding="utf-8")
    assert native_session_has_messages(repo, "native-1", store=store) is True
    assert native_session_has_messages(repo, "header-only-1", store=store) is False

    ext = ForegroundSession.create(repo, "codex", "gpt-5")
    assert external_session_has_messages(repo, ext.id, registry_root=reg_root) is False
    assert external_session_has_messages(repo, "00000000-0000-0000-0000-000000000000", registry_root=reg_root) is False
    assert external_session_has_messages(repo, "missing-1", registry_root=tmp_path / "absent-daemon") is False
    folder = find_workspace(reg_root / "external-history", repo)
    with (folder / ext.id / "events.jsonl").open("ab") as journal:
        journal.write(b'{"turn": 1, "kind": "user", "payload": {"text": "hi"}}\n')
    assert external_session_has_messages(repo, ext.id, registry_root=reg_root) is True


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


async def test_discover_disk_sessions_ignores_usage_cache_directories_when_ranking_workspaces(
    tmp_path: Path, monkeypatch
):
    import os
    from time import time

    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.ledger import LedgerReader

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))
    old_repo = tmp_path / "old-repo"
    new_repo = tmp_path / "new-repo"
    old_repo.mkdir()
    new_repo.mkdir()
    old_store = SessionStore(store, old_repo)
    new_store = SessionStore(store, new_repo)
    await old_store.append("old-session", "r1", UserMessage(content="old"))
    await new_store.append("new-session", "r2", UserMessage(content="new"))

    LedgerReader(store, old_repo).read()
    cache_dir = old_store.workspace_dir / ".usage"
    assert cache_dir.is_dir()
    old_data = old_store.session_path("old-session")
    os.utime(old_data, (1000.0, 1000.0))
    os.utime(old_data.parent, (1000.0, 1000.0))
    future = time() + 600.0
    os.utime(cache_dir, (future, future))

    found = discover_disk_sessions(store=store, registry_root=reg_root, max_workspaces=1)

    assert {item.session_id for item in found} == {"new-session"}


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
