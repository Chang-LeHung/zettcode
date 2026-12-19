"""Tests for updating daemon role prompts (`system_prompt`) via `Daemons.update`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from zettcode.daemon import HARNESS_AGY
from zettcode.daemon.process import Daemons, UpdateFailed
from zettcode.daemon.state import Registry, State
from zettcode.wire import HARNESS_CLAUDE_CODE, HARNESS_ZETTCODE

SESSION = "10203040-5060-7080-90a0-b0c0d0e0f111"


def _make_record(
    tmp_path: Path,
    *,
    harness: str = HARNESS_ZETTCODE,
    permission: str = "safe",
    role: str | None = None,
    live: bool = False,
):
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    registry = Registry(tmp_path / "daemon")
    record = registry.record(workspace, SESSION, create=True)
    record.save(
        State(
            session_id=SESSION,
            workspace=str(workspace),
            pid=os.getpid() if live else 999_999,
            token="tok",
            started_at=1.0,
            status="idle",
            harness=harness,
            permission=permission,
            system_prompt=role,
            live_title=True,
        )
    )
    from zettcode.daemon.state import Record

    if live:
        record.beat()
    return registry, Record(record.folder)


def test_stopped_native_daemon_updates_and_clears_role_prompt(tmp_path: Path) -> None:
    registry, record = _make_record(tmp_path, role="Old role")
    daemons = Daemons(registry)

    updated = daemons.update(record, system_prompt="  Focus on tests.  ")
    assert updated.state is not None
    assert updated.state.system_prompt == "Focus on tests."

    cleared = daemons.update(updated, system_prompt="")
    assert cleared.state is not None
    assert cleared.state.system_prompt is None


def test_stopped_claude_daemon_updates_role_prompt(tmp_path: Path) -> None:
    registry, record = _make_record(tmp_path, harness=HARNESS_CLAUDE_CODE, permission="deny", role=None)
    daemons = Daemons(registry)

    updated = daemons.update(record, system_prompt="Reviewer")
    assert updated.state is not None
    assert updated.state.system_prompt == "Reviewer"


def test_agy_daemon_refuses_changing_role_prompt(tmp_path: Path) -> None:
    registry, record = _make_record(tmp_path, harness=HARNESS_AGY, permission="auto", role="Initial")
    daemons = Daemons(registry)

    with pytest.raises(UpdateFailed, match="--system on resume"):
        daemons.update(record, system_prompt="Different")


def test_unchanged_role_prompt_is_a_noop_without_restart_or_error(tmp_path: Path, monkeypatch) -> None:
    registry, record = _make_record(tmp_path, role="Keep me", live=True)
    daemons = Daemons(registry)
    monkeypatch.setattr(daemons, "stop", lambda *_a, **_k: pytest.fail("must not stop on unchanged role"))

    updated = daemons.update(record, name="labeled", system_prompt="  Keep me  ")
    assert updated.state is not None
    assert updated.state.name == "labeled"
    assert updated.state.system_prompt == "Keep me"


def test_live_idle_native_daemon_restarts_for_role_change_and_rolls_back_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from zettcode.daemon.process import SpawnFailed

    registry, record = _make_record(tmp_path, role="Old role", live=True)
    daemons = Daemons(registry)

    stopped: list[bool] = []
    started_roles: list[str | None] = []

    def fake_stop(target, *, keep: bool = False, for_update: bool = False):
        assert keep and for_update
        stopped.append(True)
        target.end_beat()
        return "stopped"

    def fake_start(workspace, **kwargs):
        started_roles.append(kwargs.get("system_prompt"))
        if kwargs.get("system_prompt") == "Broken role":
            raise SpawnFailed("launch boom")
        record.beat()
        return record

    monkeypatch.setattr(daemons, "stop", fake_stop)
    monkeypatch.setattr(daemons, "start", fake_start)

    updated = daemons.update(record, system_prompt="New role")
    assert stopped == [True]
    assert started_roles == ["New role"]
    assert updated.state is not None and updated.state.system_prompt == "New role"

    # Restart failure rolls back system_prompt and restarts at the old role.
    from zettcode.daemon.state import Record

    with pytest.raises(UpdateFailed, match="role prompt"):
        daemons.update(Record(record.folder), system_prompt="Broken role")
    assert started_roles == ["New role", "Broken role", "New role"]
    reloaded = Record(record.folder)
    assert reloaded.state is not None and reloaded.state.system_prompt == "New role"


def test_live_working_native_and_running_claude_refuse_role_change(tmp_path: Path, monkeypatch) -> None:
    from zettcode.daemon.process import StillWorking

    registry, record = _make_record(tmp_path, role="Old", live=True)
    daemons = Daemons(registry)
    monkeypatch.setattr(daemons, "stop", lambda *_a, **_k: (_ for _ in ()).throw(StillWorking("busy")))
    with pytest.raises(UpdateFailed, match="role prompt"):
        daemons.update(record, system_prompt="New")

    ext_reg, ext_rec = _make_record(
        tmp_path / "ext", harness=HARNESS_CLAUDE_CODE, permission="deny", role="Old", live=True
    )
    ext_daemons = Daemons(ext_reg)
    with pytest.raises(UpdateFailed, match="live role updates"):
        ext_daemons.update(ext_rec, system_prompt="New")
    # Unchanged role with name edit still works on a running external daemon.
    same = ext_daemons.update(ext_rec, name="renamed", system_prompt="Old")
    assert same.state is not None and same.state.name == "renamed"
