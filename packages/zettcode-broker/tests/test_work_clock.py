"""Current-turn clocks survive roster updates and reconnect descriptions, never activity."""

from dataclasses import replace

import pytest

from zettcode.broker.client import BrokerClient, _describe
from zettcode.broker.models import SessionInfo
from zettcode.broker.protocol import PeerInfo, SessionUpdate
from zettcode.broker.roster import Roster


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


@pytest.mark.parametrize("clock", [None, True, "100", -1, 0, float("inf"), float("nan"), 10**400])
def test_legacy_and_invalid_clocks_never_invent_a_start(clock):
    raw = dict(session_id="one", handle="one", status="working", work_started_at=clock)
    assert SessionUpdate.parse(raw).work_started_at is None
    assert PeerInfo.from_wire(raw).work_started_at is None
    assert SessionUpdate.parse(dict(session_id="one", status="working")).work_started_at is None
    raw.update(status="idle", work_started_at=100)
    assert PeerInfo.from_wire(raw).work_started_at is None
