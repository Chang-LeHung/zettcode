"""Current-turn clocks survive roster updates and reconnect descriptions, never activity."""

from dataclasses import replace

import pytest

from zettcode.broker.client import BrokerClient, _describe
from zettcode.broker.hub import Hub
from zettcode.broker.models import SessionInfo
from zettcode.broker.protocol import PeerInfo, SessionUpdate
from zettcode.broker.roster import Roster
from zettcode.wire import BranchCache, SessionCache


def test_work_clock_starts_once_resets_on_idle_and_new_session(monkeypatch):
    import zettcode.broker.client as module

    clock = [100.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    client = BrokerClient()
    monkeypatch.setattr(client, "_schedule_push", lambda: None)
    client.set_session(SessionInfo("one", status="working"))
    assert client.session.work_started_at == 100
    assert client.session.started_at == 100
    clock[0] = 200
    client.set_session(SessionInfo("one", title="new title", status="working"))
    assert client.session.work_started_at == 100
    roster = Roster()
    entry = roster.set(1, SessionUpdate.parse(_describe(client.session)))
    parsed = PeerInfo.from_wire(entry.public().to_wire())
    assert parsed.work_started_at == 100
    assert parsed.started_at == 100
    client.set_session(replace(client.session, status="idle"))
    assert client.session.work_started_at is None
    client.set_session(SessionInfo("one", status="working"))
    assert client.session.work_started_at == 200
    clock[0] = 300
    client.set_session(SessionInfo("two", status="working"))
    assert client.session.work_started_at == 300
    assert client.session.started_at == 100, "changing sessions or reconnecting does not restart the client"


def test_model_and_context_round_trip_in_the_roster():
    roster = Roster()
    wire = _describe(SessionInfo("one", model="provider-model", context_tokens=16000, context_window=128000))
    entry = roster.set(1, SessionUpdate.parse(wire)).public()
    parsed = PeerInfo.from_wire(entry.to_wire())
    assert (parsed.model, parsed.context_tokens, parsed.context_window) == ("provider-model", 16000, 128000)
    wire = _describe(SessionInfo("one", model="provider-model", context_tokens=16000))
    parsed = PeerInfo.from_wire(roster.set(1, SessionUpdate.parse(wire)).public().to_wire())
    assert (parsed.model, parsed.context_tokens, parsed.context_window) == ("provider-model", 16000, None)


@pytest.mark.parametrize(
    ("harness", "cache"),
    [
        ("codex", SessionCache(31360, 32664, scope="thread")),
        ("claude-code", SessionCache(18688, 23514, 2, 2, True, "turn")),
        ("claude-code", SessionCache(0, 120, 1, 2, False, "turn")),
        ("agy", None),
    ],
)
def test_external_cache_and_zero_context_round_trip_in_the_graph(harness, cache):
    hub = Hub()
    for status, context in (("idle", 0), ("working", 0), ("idle", None)):
        wire = _describe(
            SessionInfo("one", harness=harness, status=status, context_tokens=context, session_cache=cache)
        )
        hub.roster.set(1, SessionUpdate.parse(wire))
        [row] = hub.graph(window=1)["sessions"]
        peer = PeerInfo.from_wire(row)
        assert (peer.status, peer.context_tokens, peer.session_cache) == (status, context, cache)


@pytest.mark.parametrize(
    ("field", "bad", "model", "tokens", "window"),
    [
        ("model", ["model"], None, 16000, 128000),
        *(("context_tokens", bad, "provider-model", None, 128000) for bad in (True, 0, -1, "16000", 10**400)),
        *(("context_window", bad, "provider-model", 16000, None) for bad in (True, 0, -1, "128000", 10**400)),
    ],
)
def test_bad_roster_fields_do_not_drop_valid_siblings(field, bad, model, tokens, window):
    wire = _describe(SessionInfo("one", model="provider-model", context_tokens=16000, context_window=128000))
    raw = {**wire, field: bad, "handle": "one"}
    for row in (SessionUpdate.parse(raw), PeerInfo.from_wire(raw)):
        assert (row.session_id, row.model, row.context_tokens, row.context_window) == ("one", model, tokens, window)


@pytest.mark.parametrize("rate", [None, 0.0, 0.75, 1.0])
def test_cache_hit_rate_round_trips_in_the_roster(rate):
    wire = _describe(SessionInfo("one", cache_hit_rate=rate))
    public = Roster().set(1, SessionUpdate.parse(wire)).public().to_wire()
    assert PeerInfo.from_wire(public).cache_hit_rate == rate
    assert ("cache_hit_rate" in public) == (rate is not None)


@pytest.mark.parametrize("rate", [True, "0.5", -0.1, 1.1, float("inf"), float("nan"), 10**400])
def test_bad_cache_hit_rates_do_not_drop_the_peer(rate):
    raw = dict(session_id="one", handle="one", cache_hit_rate=rate)
    assert SessionUpdate.parse(raw).cache_hit_rate is None
    assert PeerInfo.from_wire(raw).cache_hit_rate is None


@pytest.mark.parametrize("cache", [None, SessionCache(from_start=True), SessionCache(200, 800, 2, 3)])
def test_session_cache_round_trips_in_the_roster_and_graph_without_replacing_the_latest_rate(cache):
    hub = Hub()
    branch = BranchCache(600, 800, 3, False)
    wire = _describe(SessionInfo("one", cache_hit_rate=0.0, session_cache=cache, branch_cache=branch))
    assert ("session_cache" in wire) == (cache is not None)
    hub.roster.set(1, SessionUpdate.parse(wire))
    for result in (hub.listing(), hub.graph(), hub.graph(window=1)):
        [row] = result["sessions"]
        peer = PeerInfo.from_wire(row)
        assert peer.session_cache == cache and peer.cache_hit_rate == 0.0
        assert peer.branch_cache == branch and peer.branch_cache.rate is None
        assert SessionCache.from_wire(row["branch_cache"]) is None
        assert ("session_cache" in row) == (cache is not None)
        assert peer.to_wire(include_branch_cache=False) == {k: v for k, v in row.items() if k != "branch_cache"}


@pytest.mark.parametrize("cache", [{"read_tokens": -1}, {"from_start": True}, 0.5, True])
def test_bad_session_cache_does_not_drop_the_peer_or_latest_rate(cache):
    raw = dict(session_id="one", handle="one", cache_hit_rate=0.5, session_cache=cache)
    for row in (SessionUpdate.parse(raw), PeerInfo.from_wire(raw)):
        assert row.session_cache is None and row.cache_hit_rate == 0.5


@pytest.mark.parametrize("clock", [None, True, "100", -1, 0, float("inf"), float("nan"), 10**400])
def test_legacy_and_invalid_clocks_never_invent_a_start(clock):
    raw = dict(session_id="one", handle="one", status="working", work_started_at=clock)
    assert SessionUpdate.parse(raw).work_started_at is None
    assert PeerInfo.from_wire(raw).work_started_at is None
    assert SessionUpdate.parse(dict(session_id="one", status="working")).work_started_at is None
    raw.update(status="idle", work_started_at=100)
    assert PeerInfo.from_wire(raw).work_started_at is None
