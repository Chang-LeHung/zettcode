"""The daemons as a broker restart sees them: only live ones, stopped and started again on their own sessions."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from zettcode.daemon import process
from zettcode.daemon.companions import DaemonCompanions
from zettcode.daemon.process import SpawnFailed
from zettcode.daemon.state import State


def state(session: str, **more) -> State:
    return State(
        session_id=session,
        workspace=f"/work/{session}",
        pid=1,
        status="idle",
        token="t",
        started_at=0.0,
        model=more.pop("model", "fast"),
        effort=more.pop("effort", "high"),
        name=more.pop("name", "review"),
        permission=more.pop("permission", "full"),
        **more,
    )


class FakeRecord:
    def __init__(self, st: State | None, *, dead: bool = False) -> None:
        self.state, self.dead = st, dead
        self.session_id = st.session_id if st else "?"


class FakeDaemons:
    def __init__(self, records: list[FakeRecord], fail: set[str] | None = None) -> None:
        self.registry = type("R", (), {"all": lambda _self: tuple(records)})()
        self.stopped: list[str] = []
        self.kept: list[bool] = []
        self.started: list[dict] = []
        self.fail = fail or set()

    def stop(self, record: FakeRecord, *, keep: bool = False) -> str:
        self.stopped.append(record.session_id)
        self.kept.append(keep)
        return "stopped"

    def start(self, workspace: Path, **options) -> None:
        if options["resume"] in self.fail:
            raise SpawnFailed("no model")
        self.started.append({"workspace": workspace, **options})


def companions(records, fail=None):
    made = DaemonCompanions()
    made.daemons = FakeDaemons(records, fail)  # type: ignore[assignment]
    return made, made.daemons


def test_only_daemons_that_are_running_are_listed():
    made, _ = companions([FakeRecord(state("a")), FakeRecord(state("b"), dead=True), FakeRecord(None)])

    assert made.listing() == ["a  review  /work/a"]


def test_stopped_daemons_are_started_again_on_the_same_session_with_the_same_settings():
    made, fake = companions(
        [
            FakeRecord(state("a", system_prompt="You are a reviewer.")),
            FakeRecord(state("c", name="docs", permission="safe")),
        ]
    )

    stopped = made.stop()
    result = made.start()

    assert fake.stopped == ["a", "c"] and len(stopped) == 2
    assert fake.kept == [True, True], (
        "the records stay, so a restart that dies half way leaves them listed and startable"
    )
    assert all(worked for worked, _ in result)
    assert [
        (s["resume"], s["name"], s["permission"], s["model"], s["effort"], s["system_prompt"]) for s in fake.started
    ] == [
        ("a", "review", "full", "fast", "high", "You are a reviewer."),
        ("c", "docs", "safe", "fast", "high", None),
    ]
    assert fake.started[0]["workspace"] == Path("/work/a")


def test_a_claude_companion_restarts_on_the_same_harness_with_deny():
    made, fake = companions([FakeRecord(state("c", harness="claude-code", permission="deny", effort=None))])

    made.stop()
    assert made.start() == [(True, "c  started again")]
    assert fake.started[0]["harness"] == "claude-code"
    assert fake.started[0]["permission"] == "deny"
    assert fake.started[0]["resume"] == "c"


def test_broker_restart_aborts_and_brings_back_only_companions_already_stopped(tmp_path, monkeypatch, capsys):
    from zettcode.broker import cli
    from zettcode.daemon.process import UpdateFailed

    made, fake = companions([FakeRecord(state("a")), FakeRecord(state("b"))])
    stop_one = fake.stop

    def stop(record, *, keep):
        if record.session_id == "b":
            raise UpdateFailed("record changed owners")
        return stop_one(record, keep=keep)

    monkeypatch.setattr(fake, "stop", stop)
    monkeypatch.setattr(cli, "running", lambda *_: (_ for _ in ()).throw(AssertionError("broker was touched")))
    assert cli.restart(tmp_path, made, assume_yes=True) == cli.EXIT_FAILED
    assert [s["resume"] for s in fake.started] == ["a"]
    captured = capsys.readouterr()
    assert "b was not stopped: record changed owners" in captured.err
    assert "a  started again" in captured.out


@pytest.mark.parametrize("remove", [False, True])
def test_companion_abort_does_not_restart_changed_or_removed_records(tmp_path, monkeypatch, capsys, remove):
    from zettcode.broker import cli
    from zettcode.daemon.state import Record, Registry

    registry = Registry(tmp_path / "daemons")
    made = DaemonCompanions(registry)
    for session in ("a", "b"):
        record = registry.record(tmp_path, session, create=True)
        record.save(replace(state(session), workspace=str(tmp_path), pid=os.getpid()))
        record.beat()
    original_stop = made.daemons.stop

    def stop(record, *, keep):
        if record.session_id == "a":
            record.end_beat()
            return "stopped"
        first = registry.find("a")
        if remove:
            original_stop(Record(first.folder))
        else:
            made.daemons.update(Record(first.folder), permission="deny")
        raise process.UpdateFailed("second daemon could not be stopped")

    monkeypatch.setattr(made.daemons, "stop", stop)
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("must not launch stale settings"))
    assert cli.restart(tmp_path, made, assume_yes=True) == cli.EXIT_FAILED
    assert "could not be started again" in capsys.readouterr().err
    first = registry.find("a")
    if remove:
        assert first is None
    else:
        assert first.state.permission == "deny" and first.dead


def test_companion_abort_waits_for_the_stopped_daemons_session_lock(tmp_path, monkeypatch, capsys):
    from zettcode.broker import cli
    from zettcode.daemon.state import Registry
    from zettcode.engine.storage import SessionLocks, SessionStore

    registry = Registry(tmp_path / "daemons")
    made = DaemonCompanions(registry)
    for session in ("a", "b"):
        record = registry.record(tmp_path, session, create=True)
        record.save(replace(state(session), workspace=str(tmp_path), pid=os.getpid()))
        record.beat()
    store = SessionStore(workspace=tmp_path)
    held = SessionLocks(store.session_dir)
    assert held.claim("a")
    started = []

    def stop(record, *, keep):
        if record.session_id == "b":
            assert held.holds("a")
            raise process.UpdateFailed("second daemon could not be stopped")
        record.end_beat()
        return "stopped"

    def launch(*args, **kwargs):
        assert not held.holds("a"), "the old client must release its lock before launch"
        started.append("a")

    monkeypatch.setattr(made.daemons, "stop", stop)
    monkeypatch.setattr(process.time, "sleep", lambda seconds: held.release())
    monkeypatch.setattr(process, "_Child", launch)
    monkeypatch.setattr(made.daemons, "_await", lambda *args: registry.find("a"))
    try:
        assert cli.restart(tmp_path, made, assume_yes=True) == cli.EXIT_FAILED
    finally:
        held.release()
    assert started == ["a"]
    assert "a  started again" in capsys.readouterr().out


def test_one_that_cannot_start_is_reported_and_the_others_still_start():
    made, fake = companions([FakeRecord(state("a")), FakeRecord(state("c"))], fail={"a"})

    made.stop()
    result = made.start()

    assert [worked for worked, _ in result] == [False, True]
    assert "no model" in result[0][1] and [s["resume"] for s in fake.started] == ["c"]
    assert made.start() == [], "what was started again is not started twice"
