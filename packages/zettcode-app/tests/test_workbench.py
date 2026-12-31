"""Tests for multi-workspace workbench ordering, anti-jitter, persistence, and discovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.app import Transcript
from zettcode.app.agent.workbench import (
    TIER4_DISPLAY_CAP,
    WORKSPACE_HALF_LIFE_DAYS,
    WORKSPACE_SCORE_FLOOR,
    BotEntry,
    TuiSessionState,
    WorkbenchState,
    discover_disk_sessions,
    external_session_bytes,
    external_session_key,
    load_workbench_prefs,
    native_session_bytes,
    native_session_key,
    normalize_workspace,
    save_workbench_prefs,
    workspace_activity_score,
)
from zettcode.engine.storage.store import SessionStore
from zettcode.sdk.external_session import ForegroundSession
from zettcode.session_mode import MODE_BOT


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


def test_workspace_score_uses_exponential_decay_and_ignores_untouched_drafts(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    repo = tmp_path / "repo"

    def sess(key: str, age_days: float) -> TuiSessionState:
        return TuiSessionState(key, repo, session_id=key, status="unloaded", last_activity_at=now - age_days * day)

    # Unknown size is tier 0 (weight 1); a fresh smallest session is the 1.0 base unit.
    assert workspace_activity_score([sess("fresh", 0.0)], now=now) == pytest.approx(1.0)
    assert workspace_activity_score([sess("future", -0.5)], now=now) == pytest.approx(1.0)
    # Two-day half-life: 1d retains 2^-0.5, 2d halves, 7d retains 2^-3.5.
    for age_days in (0.5, 1.0, 2.0, 4.0, 7.0, 23 / 24, 25 / 24):
        expected = 2.0 ** (-age_days / WORKSPACE_HALF_LIFE_DAYS)
        assert workspace_activity_score([sess("s", age_days)], now=now) == pytest.approx(expected)
    # The old band cutoffs are smooth: no jump at 24h, 48h or 7d.
    for cutoff_days in (1.0, 2.0, 7.0):
        below = workspace_activity_score([sess("a", cutoff_days - 1e-4)], now=now)
        above = workspace_activity_score([sess("b", cutoff_days + 1e-4)], now=now)
        assert above < below
        assert below - above < 1e-3

    # An unloaded discovered session whose file is still only a header (an opened draft) adds nothing.
    empty_disk = TuiSessionState(
        "native:draft", repo, session_id="draft", status="unloaded", has_messages=False, last_activity_at=now
    )
    assert workspace_activity_score([empty_disk], now=now) == 0
    empty_disk.has_messages = True
    assert workspace_activity_score([empty_disk], now=now) == pytest.approx(1.0)
    # A fresh, never-used [+] draft (even with its WELCOME banner) adds nothing.
    draft = TuiSessionState("draft:1", repo, last_activity_at=now - 10.0)
    draft.transcript.welcome("Welcome to ZettCode")
    assert workspace_activity_score([draft], now=now) == 0
    # Once the draft gets a real user turn (or starts running), it scores immediately.
    draft.transcript.user_message("hello")
    assert workspace_activity_score([draft], now=now) == pytest.approx(2.0 ** (-10 / (day * WORKSPACE_HALF_LIFE_DAYS)))
    # An untouched empty startup primary session also adds nothing until it has real activity.
    empty_primary = TuiSessionState("native:p1", repo, session_id="p1", last_activity_at=now, is_primary_local=True)
    empty_primary.transcript.welcome("Welcome")
    assert workspace_activity_score([empty_primary], now=now) == 0
    empty_primary.transcript.user_message("first prompt")
    assert workspace_activity_score([empty_primary], now=now) == pytest.approx(1.0)
    # Non-finite activity is ignored even with evidence of a conversation.
    bad = TuiSessionState("bad", repo, turn_started_at=now, last_activity_at=float("nan"))
    assert workspace_activity_score([bad], now=now) == 0


def test_workspace_score_size_tiers_sum_order_and_floor(tmp_path: Path):
    import math

    now = 10_000_000.0
    day = 86_400.0
    repo = tmp_path / "repo"
    kib = 1024
    mib = 1024 * 1024

    def recent(key: str, size: int | None, *, age_days: float = 0.0) -> TuiSessionState:
        return TuiSessionState(
            key,
            repo,
            session_id=key,
            status="unloaded",
            last_activity_at=now - age_days * day,
            conversation_bytes=size,
        )

    # Size tiers at age 0: multiplier 1 / 1.5 / 2 / 2.5.
    assert workspace_activity_score([recent("unknown", None)], now=now) == pytest.approx(1.0)
    assert workspace_activity_score([recent("zero", 0)], now=now) == pytest.approx(1.0)
    assert workspace_activity_score([recent("small", 64 * kib - 1)], now=now) == pytest.approx(1.0)
    assert workspace_activity_score([recent("medium", 64 * kib)], now=now) == pytest.approx(1.5)
    assert workspace_activity_score([recent("medium-top", 512 * kib - 1)], now=now) == pytest.approx(1.5)
    assert workspace_activity_score([recent("large", 512 * kib)], now=now) == pytest.approx(2.0)
    assert workspace_activity_score([recent("large-top", 4 * mib - 1)], now=now) == pytest.approx(2.0)
    assert workspace_activity_score([recent("huge", 4 * mib)], now=now) == pytest.approx(2.5)

    # Equal-age size comparisons: one huge beats two small, not three.
    small = [recent(f"small-{i}", 30 * kib) for i in range(3)]
    huge = recent("huge", 9 * mib)
    assert workspace_activity_score([huge], now=now) > workspace_activity_score(small[:2], now=now)
    assert workspace_activity_score([huge], now=now) < workspace_activity_score(small, now=now)

    # A max-size session stops beating a fresh tiny one after 2 * log2(2.5) days (~2.64).
    crossover = 2.0 * math.log2(2.5)
    before = recent("huge-before", 9 * mib, age_days=crossover - 0.01)
    after = recent("huge-after", 9 * mib, age_days=crossover + 0.01)
    assert workspace_activity_score([before], now=now) > 1.0
    assert workspace_activity_score([after], now=now) < 1.0
    old_huge = recent("old-huge", 9 * mib, age_days=5.0)
    assert workspace_activity_score([old_huge], now=now) < workspace_activity_score(
        [recent("fresh", 30 * kib)], now=now
    )

    # All eligible sessions sum with no top-N cap or order dependence; eight fresh small sessions score 8.
    eight = [recent(f"s-{i}", 30 * kib) for i in range(8)]
    assert workspace_activity_score(eight, now=now) == pytest.approx(8.0)
    assert workspace_activity_score(list(reversed(eight)), now=now) == pytest.approx(8.0)
    mixed = [
        recent("a", 9 * mib, age_days=0.0),
        recent("b", 1 * mib, age_days=1.0),
        recent("c", 200 * kib, age_days=3.0),
        recent("d", 30 * kib, age_days=7.0),
    ]
    expected_mixed = 2.5 + 2.0 * 2.0**-0.5 + 1.5 * 2.0**-1.5 + 1.0 * 2.0**-3.5
    assert workspace_activity_score(mixed, now=now) == pytest.approx(expected_mixed)

    # The floor is applied to the workspace sum: one small session is cold after 8 days, two at 8.5 days
    # are each individually below the floor yet their sum still qualifies.
    floor_age = 2.0 * math.log2(1.0 / WORKSPACE_SCORE_FLOOR)
    assert workspace_activity_score([recent("floor", 30 * kib, age_days=floor_age)], now=now) == pytest.approx(
        WORKSPACE_SCORE_FLOOR
    )
    assert workspace_activity_score([recent("below", 30 * kib, age_days=floor_age + 1e-4)], now=now) == 0.0
    individually_cold = recent("one", 30 * kib, age_days=8.5)
    two_below_floor = [recent("a", 30 * kib, age_days=8.5), recent("b", 30 * kib, age_days=8.5)]
    assert workspace_activity_score([individually_cold], now=now) == 0.0
    assert workspace_activity_score(two_below_floor, now=now) == pytest.approx(2.0 * 2.0**-4.25)

    # A lone max-weight session reaches the floor at 2 * log2(2.5 / floor) days (~10.64).
    huge_floor_age = 2.0 * math.log2(2.5 / WORKSPACE_SCORE_FLOOR)
    assert workspace_activity_score([recent("hf", 9 * mib, age_days=huge_floor_age - 0.01)], now=now) > 0
    assert workspace_activity_score([recent("hf", 9 * mib, age_days=huge_floor_age + 0.01)], now=now) == 0.0


def test_heavy_recent_workspace_outranks_small_prompt_workspace(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    kib = 1024
    mib = 1024 * 1024
    home = (tmp_path / "huchang").resolve()
    zettcode = (tmp_path / "zettcode").resolve()

    wb = WorkbenchState(home, now=1.0, clock=lambda: now)
    # The home workspace was added later, and has two small prompts today plus old history.
    wb.workspaces[home].added_at = 500.0
    wb.ensure_workspace(zettcode, added_at=1.0)
    for idx, size in enumerate((29 * kib, 30 * kib)):
        wb.add_session(
            TuiSessionState(
                f"home-{idx}",
                home,
                session_id=f"home-{idx}",
                status="unloaded",
                last_activity_at=now - 0.65 * day,
                conversation_bytes=size,
            )
        )
    wb.add_session(
        TuiSessionState(
            "home-old",
            home,
            session_id="home-old",
            status="unloaded",
            last_activity_at=now - 5.0 * day,
            conversation_bytes=634 * kib,
        )
    )
    zettcode_recent = (
        (9 * mib, 0.0),
        (10 * mib, 0.25),
        (4 * mib, 0.68),
        (349 * kib, 0.85),
        (132 * kib, 0.7),
        (32 * kib, 0.73),
    )
    for idx, (size, age_days) in enumerate(zettcode_recent):
        wb.add_session(
            TuiSessionState(
                f"zett-{idx}",
                zettcode,
                session_id=f"zett-{idx}",
                status="unloaded",
                last_activity_at=now - age_days * day,
                conversation_bytes=size,
            )
        )
    expected_home = 2 * 2.0**-0.325 + 2.0 * 2.0**-2.5
    expected_zettcode = sum(
        weight * 2.0 ** (-age_days / 2.0)
        for weight, age_days in (
            (2.5, 0.0),
            (2.5, 0.25),
            (2.5, 0.68),
            (1.5, 0.85),
            (1.5, 0.7),
            (1.0, 0.73),
        )
    )
    assert wb.workspace_score(home) == pytest.approx(expected_home)
    assert wb.workspace_score(zettcode) == pytest.approx(expected_zettcode)
    assert wb.ordered_workspaces() == [zettcode, home]


def test_workspace_tie_break_uses_recency_then_added_at_and_cold_fallback(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    kib = 1024
    repo_recent = (tmp_path / "recent").resolve()
    repo_many = (tmp_path / "many").resolve()
    repo_now = (tmp_path / "now").resolve()
    repo_future = (tmp_path / "future").resolve()
    wb = WorkbenchState(repo_recent, now=1.0, clock=lambda: now)
    wb.workspaces[repo_recent].added_at = 1.0
    wb.ensure_workspace(repo_many, added_at=500.0)
    wb.ensure_workspace(repo_now, added_at=900.0)
    wb.ensure_workspace(repo_future, added_at=400.0)

    def add(key: str, repo: Path, *, age_days: float, size: int = 30 * kib, future: bool = False) -> None:
        when = now + 1000.0 if future else now - age_days * day
        wb.add_session(
            TuiSessionState(
                key,
                repo,
                session_id=key,
                status="unloaded",
                last_activity_at=when,
                conversation_bytes=size,
            )
        )

    # Equal positive score: one fresh small session (1.0) ties four 4-day-old small sessions (4 * 0.25);
    # the newer activity wins even though repo_many has the newer added_at, including as the clock advances.
    add("recent", repo_recent, age_days=0.0)
    for idx in range(4):
        add(f"many-{idx}", repo_many, age_days=4.0)
    for offset in (0.0, 1.0, 60.0):
        moment = now + offset
        assert wb.workspace_score(repo_recent, now=moment) == wb.workspace_score(repo_many, now=moment)
        assert wb.workspace_score(repo_recent, now=moment) == pytest.approx(
            2.0 ** (-offset / (day * WORKSPACE_HALF_LIFE_DAYS))
        )
        ordered = wb.ordered_workspaces(now=moment)
        assert ordered.index(repo_recent) < ordered.index(repo_many)

    # Future timestamps clamp to one now, so they cannot beat a newer added_at when scores tie.
    add("now", repo_now, age_days=0.0)
    add("future", repo_future, age_days=0.0, future=True)
    assert wb.workspace_score(repo_now) == pytest.approx(wb.workspace_score(repo_future))
    assert wb.ordered_workspaces().index(repo_now) < wb.ordered_workspaces().index(repo_future)

    # A single small session older than 8 days is below the floor; its last use still orders it below
    # a newly added empty workspace whose addition is more recent.
    cold = (tmp_path / "cold").resolve()
    new_added = (tmp_path / "new-added").resolve()
    wb.ensure_workspace(cold, added_at=now - 40.0 * day)
    wb.ensure_workspace(new_added, added_at=now - 3600.0)
    add("cold", cold, age_days=12.0, size=100 * 1024 * 1024)
    assert wb.workspace_score(cold) == 0.0
    assert wb.ordered_workspaces().index(new_added) < wb.ordered_workspaces().index(cold)


def test_mixed_size_exact_ties_do_not_flip_with_the_clock(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    kib = 1024
    mib = 1024 * 1024
    repo_a = (tmp_path / "a").resolve()
    repo_b = (tmp_path / "b").resolve()
    wb = WorkbenchState(repo_a, now=now - 10.0 * day, clock=lambda: now)
    wb.workspaces[repo_a].added_at = now - 10.0 * day
    wb.ensure_workspace(repo_b, added_at=now - 5.0 * day)

    def add(key: str, repo: Path, *, age_days: float, size: int) -> None:
        wb.add_session(
            TuiSessionState(
                key,
                repo,
                session_id=key,
                status="unloaded",
                last_activity_at=now - age_days * day,
                conversation_bytes=size,
            )
        )

    # A = 1 * 1 + 1.5 * 0.5 = 1.75; B = (1 + 2.5) * 0.5 = 1.75.
    add("a-small", repo_a, age_days=0.0, size=30 * kib)
    add("a-medium", repo_a, age_days=2.0, size=100 * kib)
    add("b-small", repo_b, age_days=2.0, size=30 * kib)
    add("b-max", repo_b, age_days=2.0, size=4 * mib)
    for offset in (0.0, 60.0, 1234.0):
        moment = now + offset
        assert wb.workspace_score(repo_a, now=moment) == pytest.approx(wb.workspace_score(repo_b, now=moment))
        order = wb.ordered_workspaces(now=moment)
        assert order.index(repo_a) < order.index(repo_b)


def test_cold_workspaces_keep_last_used_order_added_priority_and_clock_stability(tmp_path: Path):
    now = 10_000_000.0
    day = 86_400.0
    kib = 1024
    clock = [now]
    cold_older_use = (tmp_path / "cold-older-use").resolve()
    cold_newer_use = (tmp_path / "cold-newer-use").resolve()
    empty_newer = (tmp_path / "empty-newer").resolve()
    empty_older = (tmp_path / "empty-older").resolve()
    wb = WorkbenchState(cold_older_use, now=now - 100.0 * day, clock=lambda: clock[0])

    def session(key: str, repo: Path, *, age_days: float, size: int = 30 * kib) -> TuiSessionState:
        return TuiSessionState(
            key,
            repo,
            session_id=key,
            status="unloaded",
            last_activity_at=clock[0] - age_days * day,
            conversation_bytes=size,
        )

    wb.workspaces[cold_older_use].added_at = now - 100.0 * day
    wb.ensure_workspace(cold_newer_use, added_at=now - 50.0 * day)
    wb.ensure_workspace(empty_newer, added_at=now - 2.0 * day)
    wb.ensure_workspace(empty_older, added_at=now - 14.0 * day)
    # Oversized history well past the floor still scores 0 and ranks solely by its last-use timestamp.
    wb.add_session(session("older", cold_older_use, age_days=20.0, size=100 * 1024 * 1024))
    wb.add_session(session("newer", cold_newer_use, age_days=12.0))
    # Untouched drafts never contribute an order timestamp.
    draft = TuiSessionState("draft", empty_older, last_activity_at=now - 10.0 * day)
    draft.transcript.welcome("Welcome")
    wb.add_session(draft)

    expected = [empty_newer, cold_newer_use, empty_older, cold_older_use]
    assert [ws for ws in wb.ordered_workspaces() if ws in expected] == expected
    assert all(wb.workspace_score(ws) == 0.0 for ws in expected)

    # Advancing the clock through inactivity keeps that cold order stable.
    clock[0] = now + 30.0 * day
    assert [ws for ws in wb.ordered_workspaces() if ws in expected] == expected

    # While active scores stay above the floor, advancing the clock decays both by the same factor
    # without reordering them.
    active_a = (tmp_path / "active-a").resolve()
    active_b = (tmp_path / "active-b").resolve()
    wb.ensure_workspace(active_a, added_at=now)
    wb.ensure_workspace(active_b, added_at=now)
    wb.add_session(
        TuiSessionState(
            "a", active_a, session_id="a", status="unloaded", last_activity_at=clock[0], conversation_bytes=30 * kib
        )
    )
    wb.add_session(
        TuiSessionState(
            "b",
            active_b,
            session_id="b",
            status="unloaded",
            last_activity_at=clock[0] - 1.0 * day,
            conversation_bytes=30 * kib,
        )
    )
    before = wb.ordered_workspaces()
    before_scores = (wb.workspace_score(active_a), wb.workspace_score(active_b))
    assert before.index(active_a) < before.index(active_b)
    assert before_scores[0] > before_scores[1] > WORKSPACE_SCORE_FLOOR
    clock[0] += 0.5 * day
    after = wb.ordered_workspaces()
    assert after.index(active_a) < after.index(active_b)
    assert wb.workspace_score(active_a) == pytest.approx(before_scores[0] * 2.0**-0.25)
    assert wb.workspace_score(active_b) == pytest.approx(before_scores[1] * 2.0**-0.25)

    # Any positive score still beats cold workspaces inside the same pin group.
    fresh = (tmp_path / "fresh").resolve()
    wb.ensure_workspace(fresh, added_at=now - 100.0 * day)
    wb.add_session(
        TuiSessionState(
            "fresh",
            fresh,
            session_id="fresh",
            status="unloaded",
            last_activity_at=clock[0] - 3600.0,
            conversation_bytes=30 * kib,
        )
    )
    assert wb.ordered_workspaces()[0] == fresh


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
    assert workspace_activity_score([renamed, bound], now=now) == pytest.approx(1.0)

    bound.turn_started_at = now
    assert workspace_activity_score([bound], now=now) == pytest.approx(1.0)


def test_workspace_score_keeps_idle_hydrated_conversations(tmp_path: Path):
    from zettcode.sdk.external_history import TURN_END, HistoryEvent
    from zettcode.sdk.types import Usage

    now = 10_000_000.0
    native = TuiSessionState("native:s1", tmp_path, session_id="s1", status="unloaded", last_activity_at=now)
    assert workspace_activity_score([native], now=now) == pytest.approx(1.0)
    native.status = "idle"
    native.transcript.append_answer("Restored answer")
    assert workspace_activity_score([native], now=now) == pytest.approx(1.0)
    native.transcript.clear()
    native.usage = Usage(requests=1)
    assert workspace_activity_score([native], now=now) == pytest.approx(1.0)

    external = TuiSessionState("ext:codex:s2", tmp_path, runtime_kind="external", session_id="s2", last_activity_at=now)
    assert workspace_activity_score([external], now=now) == 0
    external.external_events = (HistoryEvent(1, TURN_END, {"interrupted": True}),)
    external.transcript.notice("Interrupted")
    assert workspace_activity_score([external], now=now) == pytest.approx(1.0)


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
    assert wb.workspace_score(repo_hot) == pytest.approx(2.0 ** (-3600 / (day * WORKSPACE_HALF_LIFE_DAYS)))
    assert wb.workspace_score(repo_warm) == pytest.approx(2.0 ** (-5 / WORKSPACE_HALF_LIFE_DAYS))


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

    # Releasing the anchor sorts live again and the accumulated activity (two sessions vs one) moves the other
    # workspace ahead.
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

    # Anchor the oldest row at the bottom of the cap; a newer session overflows the cap, so the held row
    # stays visible by displacing the oldest unanchored Tier 4 row without expanding past the cap.
    wb.set_sort_anchor(repo, "s0")
    wb.add_session(TuiSessionState("s-new", repo, status="idle", last_activity_at=99.0))
    visible, hidden = wb.visible_sessions(repo)
    assert [s.key for s in visible] == ["s-new", "s4", "s3", "s2", "s0"]
    assert hidden == 1

    # Once released, the same overflow hides the oldest row again.
    wb.clear_sort_anchor()
    visible, hidden = wb.visible_sessions(repo)
    assert [s.key for s in visible] == ["s-new", "s4", "s3", "s2", "s1"]
    assert hidden == 1


def test_anchoring_visible_tier4_session_never_expands_displayed_count(tmp_path: Path):
    repo = tmp_path / "repo"
    wb = WorkbenchState(repo)
    for idx in range(TIER4_DISPLAY_CAP + 3):
        wb.add_session(TuiSessionState(f"s{idx}", repo, status="idle", last_activity_at=float(idx)))
    before_visible, before_hidden = wb.visible_sessions(repo)
    assert len(before_visible) == TIER4_DISPLAY_CAP
    assert before_hidden == 3

    # Focusing/hovering a visible Tier 4 session must not auto-reveal a 6th session; users expand via Show more.
    wb.set_sort_anchor(repo, before_visible[0].key)
    after_visible, after_hidden = wb.visible_sessions(repo)
    assert [s.key for s in after_visible] == [s.key for s in before_visible]
    assert after_hidden == before_hidden

    wb.expand_workspace_history(repo)
    expanded_visible, expanded_hidden = wb.visible_sessions(repo)
    assert len(expanded_visible) == TIER4_DISPLAY_CAP + 3
    assert expanded_hidden == 0


def test_switching_active_session_between_workspaces_keeps_visible_counts_stable(tmp_path: Path):
    repo_a = tmp_path / "alpha"
    repo_b = tmp_path / "beta"
    wb = WorkbenchState(repo_a)
    wb.ensure_workspace(repo_b)
    for idx in range(TIER4_DISPLAY_CAP + 3):
        wb.add_session(TuiSessionState(f"a{idx}", repo_a, status="idle", last_activity_at=float(idx)))
        wb.add_session(TuiSessionState(f"b{idx}", repo_b, status="idle", last_activity_at=float(idx)))

    wb.activate_session(f"a{TIER4_DISPLAY_CAP + 2}")
    vis_a_before, hid_a_before = wb.visible_sessions(repo_a)
    vis_b_before, hid_b_before = wb.visible_sessions(repo_b)
    assert len(vis_a_before) == TIER4_DISPLAY_CAP
    assert len(vis_b_before) == TIER4_DISPLAY_CAP
    assert hid_a_before == 3 and hid_b_before == 3

    # Switching to a session in another workspace must not collapse a row in the previous workspace
    # or expand a row in the target workspace.
    wb.activate_session(f"b{TIER4_DISPLAY_CAP + 2}")
    vis_a_after, hid_a_after = wb.visible_sessions(repo_a)
    vis_b_after, hid_b_after = wb.visible_sessions(repo_b)
    assert [s.key for s in vis_a_after] == [s.key for s in vis_a_before]
    assert [s.key for s in vis_b_after] == [s.key for s in vis_b_before]
    assert hid_a_after == 3 and hid_b_after == 3

    # Activating an older session beyond the display cap keeps it visible without inflating the cap.
    wb.activate_session("a0")
    vis_a_old, hid_a_old = wb.visible_sessions(repo_a)
    assert len(vis_a_old) == TIER4_DISPLAY_CAP
    assert hid_a_old == 3
    assert any(s.key == "a0" for s in vis_a_old)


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
    assert (
        by_key[native_session_key("native-1")].conversation_bytes
        == (ws_folder / "native-1" / STORE_FILE).stat().st_size
    )
    assert by_key[native_session_key("header-only-1")].has_messages is False
    assert by_key[native_session_key("header-only-1")].conversation_bytes == (header_only / STORE_FILE).stat().st_size
    assert by_key[native_session_key("long-header-1")].has_messages is True
    assert by_key[native_session_key("long-header-1")].conversation_bytes == (long_header / STORE_FILE).stat().st_size
    assert by_key[native_session_key("long-draft-1")].has_messages is False
    assert by_key[native_session_key("no-newline-1")].has_messages is False
    assert by_key[external_session_key("codex", ext.id)].has_messages is True
    assert (
        by_key[external_session_key("codex", ext.id)].conversation_bytes
        == (ext_folder / ext.id / "events.jsonl").stat().st_size
    )
    assert by_key[external_session_key("codex", broken.id)].has_messages is True
    assert (
        by_key[external_session_key("codex", broken.id)].conversation_bytes
        == (ext_folder / broken.id / "events.jsonl").stat().st_size
    )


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


async def test_session_bytes_helpers_match_files_without_creating_folders(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.layout import find_workspace

    store = tmp_path / "sessions"
    reg_root = tmp_path / "daemon"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(reg_root))
    repo = tmp_path / "project"
    repo.mkdir()

    # A missing store is answered without creating one.
    assert native_session_bytes(repo, "missing-1", store=store) is None
    assert not store.exists()
    assert native_session_bytes(repo, "../escape", store=store) is None
    assert native_session_bytes(repo, "", store=store) is None

    native_store = SessionStore(store, repo)
    await native_store.append("native-1", "req-1", UserMessage(content="hi"))
    data_path = native_store.session_path("native-1")
    assert native_session_bytes(repo, "native-1", store=store) == data_path.stat().st_size
    assert native_session_bytes(repo, "absent-1", store=store) is None

    ext = ForegroundSession.create(repo, "codex", "gpt-5")
    folder = find_workspace(reg_root / "external-history", repo)
    events_path = folder / ext.id / "events.jsonl"
    assert external_session_bytes(repo, ext.id, registry_root=reg_root) == events_path.stat().st_size
    with events_path.open("ab") as journal:
        journal.write(b'{"turn": 1, "kind": "user", "payload": {"text": "hi"}}\n')
    assert external_session_bytes(repo, ext.id, registry_root=reg_root) == events_path.stat().st_size
    assert external_session_bytes(repo, "00000000-0000-0000-0000-000000000000", registry_root=reg_root) is None
    assert external_session_bytes(repo, "../escape", registry_root=reg_root) is None
    assert external_session_bytes(repo, ext.id, registry_root=tmp_path / "absent-daemon") is None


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


async def test_discover_keeps_default_bot_roots_when_daemon_registry_is_overridden(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.workbench import discover_workspace_sessions
    from zettcode.daemon.state import Registry
    from zettcode.sdk.bot_tasks import BotTaskStore

    daemon_root = tmp_path / "daemon"
    tasks_dir = tmp_path / "bot-tasks"
    worktrees_root = tmp_path / "worktrees"
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(daemon_root))
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_BOT_TASKS_DIR", tasks_dir)
    monkeypatch.setattr("zettcode.app.agent.workbench.DEFAULT_BOT_WORKTREES_DIR", worktrees_root)

    repo = tmp_path / "repo"
    repo.mkdir()
    worktree = worktrees_root / "planner" / "task-1"
    worktree.mkdir(parents=True)
    store = tmp_path / "sessions"
    project_store = SessionStore(store, repo)
    await project_store.append("interactive", "r1", UserMessage(content="hello"))
    await project_store.append("worker", "r2", UserMessage(content="work"))
    await SessionStore(store, worktree).append("worktree-session", "r3", UserMessage(content="worktree"))
    ledger = BotTaskStore(tasks_dir)
    ledger.create_task(
        "planner", "Task", "Do it", task_id="task-1", worktree_path=worktree, branch="work", daemon_session_id="worker"
    )

    registry_root = Registry().root
    assert registry_root == daemon_root
    found = discover_disk_sessions(store=store, registry_root=registry_root)
    assert [item.session_id for item in found] == ["interactive"]
    paged, more = discover_workspace_sessions(repo, store=store, registry_root=registry_root)
    assert [item.session_id for item in paged] == ["interactive"]
    assert not more
    assert discover_workspace_sessions(worktree, store=store, registry_root=registry_root) == ([], False)


def test_bot_task_daemon_ids_reads_v2_and_legacy_list_ledgers(tmp_path: Path):
    import json

    from zettcode.app.agent.workbench import _bot_task_daemon_ids
    from zettcode.sdk.bot_tasks import BotTaskStore

    tasks_dir = tmp_path / "bot-tasks"
    store = BotTaskStore(tasks_dir)
    store.create_task("planner", "Task", "Prompt", task_id="t1", daemon_session_id="daemon-v2")
    (tasks_dir / "legacy.json").write_text(
        json.dumps({"tasks": [{"task_id": "old", "daemon_session_id": " daemon-legacy "}, {"bad": 1}]}),
        encoding="utf-8",
    )
    assert _bot_task_daemon_ids(tasks_dir) == {"daemon-v2", "daemon-legacy"}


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
    assert is_native_session_locked(repo, "../escape", store=store) is False, "an unsafe id has no lock to hold"
    missing_dir = native_store.session_dir("sess-missing")
    assert is_native_session_locked(repo, "sess-missing", store=store) is False
    assert not missing_dir.exists(), "a probe of a missing folder creates nothing in the store"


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
    assert snap.conversation_bytes == session_store.session_path("sess-cache").stat().st_size


def _assert_workspace_index_matches_scan(wb: WorkbenchState) -> None:
    """``sessions_in`` must equal a filtered scan over every session, whatever mutations came before."""
    owned = {session.key for session in wb.bot_sessions().values()}
    workspaces = [
        *wb.workspaces,
        *(session.workspace for session in wb.sessions.values()),
        Path("/tmp/not-a-workspace"),
    ]
    for workspace in workspaces:
        norm = normalize_workspace(workspace)
        expected = [
            session
            for session in wb.sessions.values()
            if session.workspace == norm and session.key not in wb.hidden_keys and session.key not in owned
        ]
        assert wb.sessions_in(workspace) == expected
    indexed = {session.key: session for bucket in wb._sessions_by_workspace.values() for session in bucket.values()}
    assert set(indexed) == set(wb.sessions)
    assert indexed == {key: wb.sessions[key] for key in indexed}


def test_sessions_in_index_matches_a_filtered_scan_after_every_mutation(tmp_path: Path):
    repo_a = (tmp_path / "a").resolve()
    repo_b = (tmp_path / "b").resolve()
    wb = WorkbenchState(repo_a, now=1.0)
    wb.ensure_workspace(repo_b, added_at=2.0)
    _assert_workspace_index_matches_scan(wb)

    wb.add_session(TuiSessionState("s1", repo_a, title="one", last_activity_at=10.0))
    wb.add_session(TuiSessionState("s2", repo_a, title="two", last_activity_at=20.0))
    wb.add_session(TuiSessionState("s3", repo_b, title="three", last_activity_at=30.0))
    _assert_workspace_index_matches_scan(wb)

    # Status, unread, pin and title writes never move a session between workspace buckets.
    wb.sessions["s1"].status = "working"
    wb.sessions["s2"].unread = True
    wb.sessions["s3"].pinned = True
    _assert_workspace_index_matches_scan(wb)

    # Hiding and showing through the workbench methods and through the set itself.
    wb.remove_session("s2", hide_only=True)
    _assert_workspace_index_matches_scan(wb)
    wb.hidden_keys.add("s1")
    _assert_workspace_index_matches_scan(wb)
    wb.hidden_keys.discard("s1")
    _assert_workspace_index_matches_scan(wb)

    # A draft rekeyed to its bound session id keeps its place in the workspace index.
    wb.add_session(TuiSessionState("draft:1", repo_b, title="draft", last_activity_at=40.0))
    _assert_workspace_index_matches_scan(wb)
    wb.rekey_session("draft:1", "native:bound", session_id="bound")
    _assert_workspace_index_matches_scan(wb)

    # A bot owns its bot-mode session out of the workspace list and gives it back when removed.
    wb.upsert_bot(BotEntry(bot_id="b1", name="Bot One", workspace=repo_b))
    wb.add_session(
        TuiSessionState("native:bot1", repo_b, mode=MODE_BOT, bot_id="b1", session_id="bot1", last_activity_at=50.0)
    )
    _assert_workspace_index_matches_scan(wb)
    wb.remove_bot("b1")
    _assert_workspace_index_matches_scan(wb)

    # Replacing a session under the same key with another workspace re-files it; so does a pop.
    wb.sessions["s3"] = TuiSessionState("s3", repo_a, title="moved", last_activity_at=60.0)
    _assert_workspace_index_matches_scan(wb)
    del wb.sessions["s3"]
    _assert_workspace_index_matches_scan(wb)
    wb.sessions.pop("s1", None)
    _assert_workspace_index_matches_scan(wb)

    # Re-adding an existing key after a workspace change files it under the new workspace.
    wb.add_session(TuiSessionState("native:bound", repo_a, title="re-added", last_activity_at=70.0))
    _assert_workspace_index_matches_scan(wb)
    assert [s.key for s in wb.sessions_in(repo_b)] == ["native:bot1"]
    assert [s.key for s in wb.sessions_in(repo_a)] == ["native:bound"]

    # Replacing a key in place preserves the filtered-scan order, and a direct workspace write re-files.
    wb.add_session(TuiSessionState("order-1", repo_a, title="o1", last_activity_at=80.0))
    wb.add_session(TuiSessionState("order-2", repo_a, title="o2", last_activity_at=81.0))
    wb.sessions["order-1"] = TuiSessionState("order-1", repo_a, title="o1-new", last_activity_at=82.0)
    _assert_workspace_index_matches_scan(wb)
    assert [s.key for s in wb.sessions_in(repo_a)] == ["native:bound", "order-1", "order-2"]
    wb.sessions["order-1"].workspace = repo_b
    _assert_workspace_index_matches_scan(wb)
    assert [s.key for s in wb.sessions_in(repo_a)] == ["native:bound", "order-2"]
    # Re-adding the very same object after its workspace attribute moved it cannot file it twice.
    moved = wb.sessions["order-2"]
    moved.workspace = repo_b
    wb.add_session(moved)
    _assert_workspace_index_matches_scan(wb)
    assert [s.key for s in wb.sessions_in(repo_a)] == ["native:bound"]
    assert [s.key for s in wb.sessions_in(repo_b)] == ["native:bot1", "order-1", "order-2"]

    # Every other map mutator keeps the index and registration order in step.
    wb.sessions.setdefault("set-default", TuiSessionState("set-default", repo_a, last_activity_at=90.0))
    _assert_workspace_index_matches_scan(wb)
    sessions = wb.sessions
    sessions |= {"union": TuiSessionState("union", repo_a, last_activity_at=91.0)}
    assert wb.sessions is sessions
    _assert_workspace_index_matches_scan(wb)
    key, popped = wb.sessions.popitem()
    assert (key, popped.key) == ("union", "union")
    _assert_workspace_index_matches_scan(wb)
    wb.sessions.clear()
    _assert_workspace_index_matches_scan(wb)
    assert not wb._sessions_by_workspace
    assert wb.sessions_in(repo_a) == [] and wb.sessions_in(repo_b) == []


def test_normalize_workspace_memoizes_resolution_by_raw_path(tmp_path: Path, monkeypatch):
    raw = str(tmp_path / "memoized-workspace")
    other = str(tmp_path / "other-workspace")
    resolves: list[str] = []
    real_resolve = Path.resolve

    def counting_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        resolves.append(str(self))
        return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    first = normalize_workspace(raw)
    second = normalize_workspace(raw)
    third = normalize_workspace(Path(raw))
    assert first == second == third
    assert resolves.count(raw) == 1

    # A new key still resolves once, then comes back from the memo.
    normalize_workspace(other)
    normalize_workspace(other)
    assert resolves.count(other) == 1


def test_normalize_workspace_expands_tilde_against_the_current_home_each_time(tmp_path: Path, monkeypatch):
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    home_a.mkdir()
    home_b.mkdir()

    monkeypatch.setenv("HOME", str(home_a))
    monkeypatch.setenv("USERPROFILE", str(home_a))
    first = normalize_workspace("~/zettcode-workspace")

    monkeypatch.setenv("HOME", str(home_b))
    monkeypatch.setenv("USERPROFILE", str(home_b))
    second = normalize_workspace("~/zettcode-workspace")

    assert first == (home_a / "zettcode-workspace").resolve()
    assert second == (home_b / "zettcode-workspace").resolve()
    assert first != second


def test_scoring_visits_each_session_once_per_pass(tmp_path: Path, monkeypatch):
    from zettcode.app.agent import workbench as workbench_module

    repo_a = (tmp_path / "a").resolve()
    repo_b = (tmp_path / "b").resolve()
    wb = WorkbenchState(repo_a, now=1.0, clock=lambda: 1_000.0)
    wb.ensure_workspace(repo_b, added_at=2.0)
    for idx in range(4):
        wb.add_session(TuiSessionState(f"a{idx}", repo_a, title=f"a{idx}", last_activity_at=1_000.0 - idx))
        wb.add_session(TuiSessionState(f"b{idx}", repo_b, title=f"b{idx}", last_activity_at=900.0 - idx))

    conversation_reads: list[int] = []
    real_has_conversation = workbench_module.has_conversation_entries

    def counting_has_conversation(transcript: Transcript) -> bool:
        conversation_reads.append(id(transcript))
        return real_has_conversation(transcript)

    scored_checks: list[str] = []
    real_is_scored = workbench_module._is_scored_session

    def counting_is_scored(session: TuiSessionState) -> bool:
        scored_checks.append(session.key)
        return real_is_scored(session)

    monkeypatch.setattr(workbench_module, "has_conversation_entries", counting_has_conversation)
    monkeypatch.setattr(workbench_module, "_is_scored_session", counting_is_scored)

    model = wb.sidebar_rows()
    assert len(model.workspaces) == 2
    # One eligibility test per session for the whole pass, and the transcript conversation check
    # reached at most once per session — never per workspace sort key, score or visible slice.
    assert sorted(scored_checks) == sorted(session.key for session in wb.sessions.values())
    assert len(conversation_reads) == len(wb.sessions)
    assert len(set(conversation_reads)) == len(wb.sessions)

    scored_checks.clear()
    conversation_reads.clear()
    wb.ordered_workspaces()
    assert sorted(scored_checks) == sorted(session.key for session in wb.sessions.values())
    assert len(conversation_reads) == len(wb.sessions)


def test_has_conversation_entries_is_cached_against_the_transcript_version():
    from zettcode.app.agent.workbench import has_conversation_entries

    class _CountingEntries(list):
        iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    transcript = Transcript(clock=lambda: 0.0)
    transcript.welcome("Welcome to ZettCode")
    transcript.entries = _CountingEntries(transcript.entries)
    counting = transcript.entries
    assert isinstance(counting, _CountingEntries)

    assert has_conversation_entries(transcript) is False
    scans = counting.iterations
    assert scans == 1
    assert has_conversation_entries(transcript) is False
    assert counting.iterations == scans

    # A transcript change moves its version, so the next read rescans and sees the new entry.
    transcript.user_message("hello")
    counting.iterations = 0
    assert has_conversation_entries(transcript) is True
    assert counting.iterations == 1
    assert has_conversation_entries(transcript) is True
    assert counting.iterations == 1


def test_sidebar_rows_matches_the_individual_queries(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    repo_a = (tmp_path / "alpha").resolve()
    repo_b = (tmp_path / "beta").resolve()
    repo_c = (tmp_path / "gamma").resolve()
    wb = WorkbenchState(repo_a, now=now - 1_000.0, clock=lambda: now)
    wb.ensure_workspace(repo_b, pinned=True, added_at=now - 5_000.0)
    wb.ensure_workspace(repo_c, added_at=now - 9_000.0)
    wb.workspaces[repo_c].show_all_history = True
    for idx in range(8):
        wb.add_session(
            TuiSessionState(
                f"a{idx}",
                repo_a,
                title=f"A {idx}",
                status="working" if idx == 0 else "idle",
                unread=idx == 1,
                pinned=idx == 2,
                last_activity_at=now - idx * 1_000.0,
                conversation_bytes=idx * 70_000,
            )
        )
    for idx in range(3):
        wb.add_session(
            TuiSessionState(
                f"b{idx}",
                repo_b,
                title=f"B {idx}",
                status="waiting_approval" if idx == 0 else "idle",
                last_activity_at=now - 50_000.0 - idx,
            )
        )
    wb.add_session(TuiSessionState("c0", repo_c, title="C 0", last_activity_at=now - 400_000.0))
    wb.activate_session("a1")
    wb.set_sort_anchor(repo_b, "b0")
    wb.upsert_bot(BotEntry(bot_id="b1", name="Bot", workspace=repo_b, running_tasks=1))
    wb.upsert_bot(BotEntry(bot_id="b2", name="Alpha Bot", workspace=repo_a, status="waiting_approval"))

    model = wb.sidebar_rows(now=now)
    assert [row.path for row in model.workspaces] == wb.ordered_workspaces(now=now)
    for row in model.workspaces:
        visible, hidden = wb.visible_sessions(row.path)
        assert list(row.visible) == visible and row.hidden == hidden
        assert row.can_collapse == wb.can_collapse_history(row.path)
        assert row.score == pytest.approx(wb.workspace_score(row.path, now=now))
        assert row.summary == wb.workspace_summary(row.path)
        assert model.summaries[row.path] == row.summary
        assert model.scores[row.path] == row.score
        assert model.counts[row.path] == len(wb.sessions_in(row.path))
    assert model.labels == wb.workspace_labels()
    assert list(model.bots) == wb.ordered_bots()
    assert model.bot_sessions == wb.bot_sessions()
    assert model.bots_summary == wb.bots_summary()
    assert model.workspaces_summary == wb.workspaces_summary()
    assert model.global_summary == wb.global_summary()
    assert model.spinning is True


def test_workspace_sidebar_focused_header_highlights_icon_without_vertical_bar(tmp_path: Path) -> None:
    from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar
    from zettcode.tui import DARK, TuiApp

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    wb = WorkbenchState(repo)

    def noop(*_args: object, **_kwargs: object) -> None:
        return None

    sidebar = WorkspaceSidebar(
        wb,
        on_activate=noop,
        on_new_session=noop,
        on_toggle_collapse=noop,
        on_toggle_show_all=noop,
        on_toggle_pin_workspace=noop,
        on_toggle_pin_session=noop,
        on_close_session=noop,
        on_add_workspace=noop,
        on_leave=noop,
    )
    app = TuiApp(sidebar, width=28, height=10, theme=DARK)
    app.mount()
    sidebar.on_focus()
    canvas = app.render()
    icon_cell = canvas.cells[0][1]
    assert icon_cell.style.foreground == DARK.accent_bright
    assert canvas.cells[0][0].character == " "


def test_scan_session_entries_preserves_file_mtime_and_deterministic_tie_order(tmp_path: Path) -> None:
    import os

    from zettcode.app.agent.workbench import _scan_session_entries

    folder = tmp_path / "ws"
    folder.mkdir()
    for name in ("sess-b", "sess-a"):
        d = folder / name
        d.mkdir()
        f = d / "events.jsonl"
        f.write_bytes(b"{}\n")
        # Give data file an older mtime than its directory, and identical mtimes across both sessions.
        os.utime(f, (1_700_000_100.0, 1_700_000_100.0))
        os.utime(d, (1_700_000_500.0, 1_700_000_500.0))

    scanned = _scan_session_entries(folder, "events.jsonl")
    assert [entry[3].name for entry in scanned] == ["sess-a", "sess-b"]
    for sort_mtime, file_mtime, data_size, _path in scanned:
        assert sort_mtime == pytest.approx(1_700_000_500.0)
        assert file_mtime == pytest.approx(1_700_000_100.0)
        assert data_size == 3


def test_pin_and_unpin_session_reorders_immediately_even_when_sort_anchored(tmp_path: Path) -> None:
    """Clearing the sort anchor on pin/unpin ensures rows reorder immediately without restart."""
    ws = tmp_path / "proj"
    ws.mkdir()
    now = 1_700_000_000.0
    wb = WorkbenchState(ws, now=now)
    newer = TuiSessionState(
        key="native:s1",
        workspace=ws,
        runtime_kind="native",
        session_id="s1",
        title="Newer",
        last_activity_at=now - 10,
    )
    older = TuiSessionState(
        key="native:s2",
        workspace=ws,
        runtime_kind="native",
        session_id="s2",
        title="Older",
        last_activity_at=now - 100,
    )
    wb.add_session(newer)
    wb.add_session(older)
    assert [s.key for s in wb.visible_sessions(ws)[0]] == ["native:s1", "native:s2"]

    # Anchor the older session at index 1 (as sidebar focus/hover does before pressing `p`).
    wb.set_sort_anchor(ws, "native:s2")
    older.pinned = True
    wb.pinned_session_keys.add("native:s2")
    # While the old anchor is held, it would stay stuck at index 1; clearing moves it immediately.
    wb.clear_sort_anchor()
    assert [s.key for s in wb.visible_sessions(ws)[0]] == ["native:s2", "native:s1"]

    # Unpinning with an active anchor also reorders back immediately once cleared.
    wb.set_sort_anchor(ws, "native:s2")
    older.pinned = False
    wb.pinned_session_keys.discard("native:s2")
    wb.clear_sort_anchor()
    assert [s.key for s in wb.visible_sessions(ws)[0]] == ["native:s1", "native:s2"]
