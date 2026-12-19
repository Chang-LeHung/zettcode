from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from zett_agent.messages import UserMessage

from zettcode.broker.files import Note, write_note
from zettcode.broker.protocol import MAX_WORKSPACE, PROTOCOL_VERSION
from zettcode.daemon import cli
from zettcode.daemon.state import BEAT_FILE, Registry, State
from zettcode.engine.storage import SessionStore
from zettcode.engine.storage.layout import claim_workspace, find_workspace
from zettcode.sdk.external_history import ExternalHistory
from zettcode.sdk.session_tree import TreeSession, TreeTelemetry, project_tree, read_session_tree


def _id(value: int) -> str:
    return str(UUID(int=value))


def _session(value: int, parent: int | None = None, *, active: bool = False) -> TreeSession:
    return TreeSession(
        session_id=_id(value), parent_session_id=_id(parent) if parent is not None else None, active=active
    )


def test_active_keeps_offline_ancestors_and_never_guesses_unknown_parents():
    tree = project_tree(
        [
            _session(1),
            _session(2, 1),
            _session(3, 2, active=True),
            _session(4, 2),
            _session(5, 9, active=True),
            TreeSession(session_id=_id(6), name=_id(9)),
            TreeSession(session_id=_id(7), parent_session_id="handle", active=True),
            TreeSession(session_id=_id(3), title="same ID from broker"),
        ],
        current_id=_id(3),
    )
    assert [row.session.session_id for row in tree.active] == [_id(i) for i in (1, 2, 3, 7, 9, 5)]
    assert [row.depth for row in tree.active] == [0, 1, 2, 0, 0, 1]
    assert [row.session.active for row in tree.active] == [False, False, True, True, False, True]
    assert [row.issue for row in tree.active] == [None, None, None, "invalid parent link", "unknown parent", None]
    assert [row.session.title for row in tree.active if row.current] == ["same ID from broker"]
    assert _id(4) in {row.session.session_id for row in tree.all}
    assert len({row.session.session_id for row in tree.all}) == len(tree.all) == 8
    assert [row.session.session_id for row in tree.rows(collapsed={_id(2)})] == [_id(i) for i in (1, 2, 7, 9, 5)]


def test_cycles_conflicting_copies_and_deep_chains_are_bounded():
    sessions = [
        _session(1, 2),
        _session(2, 1, active=True),
        _session(3, 2),
        _session(3, 5, active=True),
        _session(4, 4, active=True),
        *(_session(i, i - 1, active=i == 2500) for i in range(100, 2501)),
    ]
    tree = project_tree(reversed(sessions))
    assert tree == project_tree(sessions)
    assert [(row.session.session_id, row.issue) for row in tree.active if row.issue] == [
        (_id(1), "parent cycle"),
        (_id(3), "conflicting parents"),
        (_id(4), "parent cycle"),
        (_id(99), "unknown parent"),
    ]
    assert tree.active[-1].depth == 2401
    assert tree.active[-1].session.session_id == _id(2500)


def test_lossy_broker_workspace_does_not_look_like_a_second_copy():
    workspace = "/" + "dir/" * MAX_WORKSPACE
    tree = project_tree(
        [
            _session(1),
            TreeSession(session_id=_id(2), workspace=workspace[:MAX_WORKSPACE], workspace_is_display=True, active=True),
            TreeSession(session_id=_id(2), workspace=workspace, daemon_parent_session_id=_id(1)),
        ]
    )
    child = tree.active[-1]
    assert child.tree_parent_id == _id(1) and child.issue is None
    assert child.session.workspace == workspace


def test_attachment_uses_exact_broker_id_and_workspace_copies_do_not_supply_parents():
    tree = project_tree(
        [
            TreeSession(session_id="parent-session", workspace="/other"),
            TreeSession(
                session_id=_id(1),
                workspace="/work",
                active=True,
                parent_session_id=_id(7),
                daemon_parent_session_id="parent-session",
            ),
            TreeSession(session_id=_id(2), workspace="/work", active=True),
            TreeSession(session_id=_id(2), workspace="/copy", parent_session_id=_id(8)),
            TreeSession(session_id=_id(3), active=True, daemon_parent_session_id=_id(2)),
        ]
    )
    rows = {row.session.session_id: row for row in tree.active}
    assert rows[_id(1)].tree_parent_id == "parent-session"
    assert rows[_id(2)].tree_parent_id is None and rows[_id(2)].issue == "conflicting workspaces"
    assert rows[_id(3)].tree_parent_id is None and rows[_id(3)].issue == "ambiguous parent workspace"
    assert _id(7) not in rows and _id(8) not in rows


async def test_tree_reads_live_and_local_indexes_across_workspaces_without_transcripts(tmp_path, monkeypatch, capsys):
    native_root = tmp_path / "sessions"
    workspace = tmp_path / "native"
    external_workspace = tmp_path / "other"
    registry = Registry(tmp_path / "daemon")
    store = SessionStore(native_root, workspace)
    await store.append(_id(1), "task", UserMessage(content="not read"))
    await store.set_title(_id(1), "Offline root")
    assert store.set_model(_id(1), "native-saved", context_tokens=100, context_window=1_000, answered=True)
    store.set_effort(_id(1), "high", default="medium")
    await store.append(_id(2), "task", UserMessage(content="not read"), parent_session_id=_id(1))
    await store.set_title(_id(2), "Offline worker")
    record = registry.record(external_workspace, _id(3), create=True)
    record.save(
        State(
            _id(3),
            str(external_workspace),
            os.getpid(),
            "idle",
            "private",
            1,
            parent_session_id=_id(2),
            model="live-model",
            effort="high",
            context_tokens=12,
            context_window=1_000,
        )
    )
    (record.folder / BEAT_FILE).touch()
    history_root = registry.root / "external-history"
    folder = find_workspace(history_root, external_workspace)
    claim_workspace(folder, external_workspace)
    journal = ExternalHistory(folder / _id(4) / "events.jsonl")
    journal.initialize(
        _id(4), "codex", "saved-model", effort="low", handle="private vendor handle", parent_session_id=_id(3)
    )
    note = tmp_path / "broker"
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(note))
    write_note(note, Note(1, 1234, "test", PROTOCOL_VERSION))

    def get(url, **options):
        assert url == "http://127.0.0.1:1234/sessions"
        assert options["headers"] == {"Authorization": "Bearer test"}
        assert not options["trust_env"]
        return httpx.Response(
            200,
            json={
                "sessions": [
                    {
                        "session_id": _id(3),
                        "handle": "worker",
                        "status": "working",
                        "workspace": str(external_workspace),
                        "model": "live-model",
                        "context_tokens": 43,
                        "context_window": 1_000,
                    },
                    {"session_id": _id(5), "handle": "other", "workspace": str(tmp_path / "third")},
                ]
            },
        )

    monkeypatch.setattr(httpx, "get", get)
    real_open = Path.open

    def open_index_only(path, *args, **kwargs):
        assert path.name not in ("data.jsonl", "events.jsonl")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_index_only)
    tree = read_session_tree(store=native_root, registry=registry)
    assert [row.session.session_id for row in tree.active] == [_id(i) for i in (1, 2, 3, 5)]
    assert [row.session.status for row in tree.active][:3] == [None, None, "working"]
    assert tree.active[2].session.kind == "daemon"
    assert [row.session.session_id for row in tree.all] == [_id(i) for i in (1, 2, 3, 4, 5)]
    assert tree.all[3].tree_parent_id == _id(3)
    assert tree.active[2].session.telemetry == TreeTelemetry(
        model="live-model", effort="high", context_tokens=43, context_window=1_000
    )
    saved = tree.all[0].session.telemetry
    assert (saved.model, saved.effort) == ("native-saved", "high")
    assert saved.context_tokens is None and saved.context_window is None
    assert saved.session_cache is not None and saved.session_cache.from_start
    assert tree.all[3].session.telemetry == TreeTelemetry(model="saved-model", effort="low")
    assert not any(row.current for row in tree.active)

    from zettcode.sdk import session_tree

    monkeypatch.setattr(
        session_tree,
        "read_session_tree",
        lambda **kwargs: read_session_tree(store=native_root, registry=registry, **kwargs),
    )
    assert cli.daemon_program(["tree"]) == 0
    output = capsys.readouterr().out
    assert _id(4) not in output and "[offline] Offline root" in output and "[working, daemon]" in output
    assert cli.daemon_program(["tree", "--all", "--json", "--current", _id(4)]) == 0
    output = capsys.readouterr().out
    assert '"private"' not in output and "private vendor handle" not in output
    data = json.loads(output)
    assert data["broker_error"] is None
    assert [row["session"]["session_id"] for row in data["rows"] if row["current"]] == [_id(4)]
    assert data["rows"][3]["depth"] == 3
    assert set(data["rows"][3]["session"]) == {
        "session_id",
        "title",
        "name",
        "workspace",
        "harness",
        "kind",
        "status",
        "active",
        "parent_session_id",
        "daemon_parent_session_id",
        "workspace_is_display",
    }


def test_unreachable_broker_is_reported_without_discarding_local_records(tmp_path, monkeypatch, capsys):
    registry = Registry(tmp_path / "daemon")
    broken = registry.record(tmp_path, _id(3), create=True)
    broken.save(State(_id(3), str(tmp_path), 2**50, "idle", "private", 1))
    (broken.folder / BEAT_FILE).touch()
    record = registry.record(tmp_path, _id(2), create=True)
    record.save(State(_id(2), str(tmp_path), os.getpid(), "idle", "private", 1, parent_session_id=_id(1)))
    (record.folder / BEAT_FILE).touch()
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "no-broker"))
    tree = read_session_tree(store=tmp_path / "empty", registry=registry)
    assert tree.broker_error == "no session broker is running"
    assert [(row.session.session_id, row.issue) for row in tree.active] == [(_id(1), "unknown parent"), (_id(2), None)]
    assert not (tmp_path / "no-broker").exists()


@pytest.mark.parametrize("offset, advice", [(-1, "zettcode broker restart"), (1, "update this ZettCode client")])
def test_tree_reports_both_directions_of_protocol_mismatch_without_connecting(tmp_path, monkeypatch, offset, advice):
    version = PROTOCOL_VERSION + offset
    note = tmp_path / "note"
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(note))
    write_note(note, Note(1, 1234, "test", version))
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: pytest.fail("incompatible broker was contacted"))
    tree = read_session_tree(store=tmp_path / "empty", registry=Registry(tmp_path / "daemons"))
    assert f"Broker protocol {version} ≠ client {PROTOCOL_VERSION}" in tree.broker_error
    assert advice in tree.broker_error


def test_current_foreground_binding_can_use_its_confirmed_effort(tmp_path, monkeypatch):
    registry = Registry(tmp_path / "daemon")
    workspace = tmp_path / "work"
    folder = find_workspace(registry.root / "external-history", workspace)
    claim_workspace(folder, workspace)
    sid = _id(1)
    ExternalHistory(folder / sid / "events.jsonl").initialize(sid, "codex", "model", foreground=True, effort="high")
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "no-broker"))
    for model, effort in (("model", "high"), ("different-model", None)):
        local = TreeSession(
            session_id=sid, workspace=str(workspace), harness="codex", active=True, telemetry=TreeTelemetry(model=model)
        )
        tree = read_session_tree(store=tmp_path / "empty", registry=registry, current_id=sid, local=local)
        assert tree.active[0].session.telemetry == TreeTelemetry(model=model, effort=effort)


def test_a_daemon_row_shows_the_observed_model_and_a_bound_row_keeps_its_own(tmp_path, monkeypatch):
    registry = Registry(tmp_path / "daemon")
    workspace = tmp_path / "work"
    folder = find_workspace(registry.root / "external-history", workspace)
    claim_workspace(folder, workspace)
    daemon_id, bound_id = _id(1), _id(2)
    daemon = ExternalHistory(folder / daemon_id / "events.jsonl")
    daemon.initialize(daemon_id, "codex", "requested", handle="vendor-handle")
    daemon.set_effective_model("observed")
    bound = ExternalHistory(folder / bound_id / "events.jsonl")
    bound.initialize(bound_id, "codex", "bound", foreground=True, effort="high")

    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "no-broker"))
    tree = read_session_tree(store=tmp_path / "empty", registry=registry)
    # An observation is what a daemon row shows; the interactive binding still shows the model it opens with.
    assert {row.session.session_id: row.session.telemetry.model for row in tree.all} == {
        daemon_id: "observed",
        bound_id: "bound",
    }
    assert daemon.summary(daemon_id).model == "requested", "the request is still what a resume would open"


def test_live_telemetry_does_not_borrow_stale_or_different_model_measurements():
    roster = TreeTelemetry(model="live", context_tokens=0)
    other_model = TreeTelemetry(model="old", effort="high", context_tokens=20, context_window=100)
    saved = TreeTelemetry(model="live", effort="high", context_tokens=20, context_window=100)
    tree = project_tree(
        [
            TreeSession(session_id=_id(1), active=True, telemetry=roster),
            TreeSession(session_id=_id(1), active=True, telemetry=other_model),
            TreeSession(session_id=_id(2), telemetry=saved),
            TreeSession(session_id=_id(2), active=True, telemetry=roster),
        ]
    )
    assert [row.session.telemetry for row in tree.active] == [roster, roster]


def test_tree_orders_siblings_by_latest_subtree_activity_and_supports_alternate_sorts():
    sessions = [
        # Root 1 is oldest itself, but has the newest descendant (t=500), so its subtree bubbles first.
        TreeSession(session_id=_id(1), title="Beta root", active=True, updated_at=100.0),
        TreeSession(session_id=_id(2), parent_session_id=_id(1), title="Older child", active=True, updated_at=200.0),
        TreeSession(session_id=_id(3), parent_session_id=_id(1), title="Newest child", active=True, updated_at=500.0),
        # Root 4 has newer own time than Root 1 (t=300), so it sits second behind Root 1's active subtree.
        TreeSession(session_id=_id(4), title="Alpha root", active=True, updated_at=300.0),
        # Root 5 has no timestamp and sorts after timestamped roots by ID.
        TreeSession(session_id=_id(5), title="Zeta root", active=True),
    ]
    tree = project_tree(sessions)
    assert tree == project_tree(reversed(sessions))
    assert [row.session.session_id for row in tree.active] == [_id(1), _id(3), _id(2), _id(4), _id(5)]
    assert [row.session.session_id for row in tree.ordered(order="oldest")] == [_id(4), _id(1), _id(2), _id(3), _id(5)]
    assert [row.session.session_id for row in tree.ordered(order="title")] == [_id(4), _id(1), _id(3), _id(2), _id(5)]
    assert [row.session.session_id for row in tree.rows(collapsed={_id(1)}, order="title")] == [_id(4), _id(1), _id(5)]


def test_tree_normalizes_non_finite_timestamps_whitespace_titles_and_ignores_heartbeat_mtime(tmp_path, monkeypatch):
    # Non-finite updated_at values are sanitized even on single observations; whitespace title falls back to name.
    tree = project_tree(
        [
            TreeSession(session_id=_id(1), title="   ", name="alpha", active=True, updated_at=float("-inf")),
            TreeSession(session_id=_id(2), title="beta", active=True, updated_at=float("nan")),
            TreeSession(session_id=_id(3), title="gamma", active=True, updated_at=100.0),
        ]
    )
    by_id = {row.session.session_id: row.session for row in tree.active}
    assert by_id[_id(1)].updated_at is None
    assert by_id[_id(2)].updated_at is None
    assert by_id[_id(3)].updated_at == 100.0
    assert [row.session.session_id for row in tree.ordered(order="title")] == [_id(1), _id(2), _id(3)]

    # Heartbeat keepalive mtime must not make an idle daemon look freshly updated.
    registry = Registry(tmp_path / "daemon")
    record = registry.record(tmp_path / "work", _id(10), create=True)
    record.save(State(_id(10), str(tmp_path / "work"), os.getpid(), "idle", "private", 1000.0))
    state_file = record.folder / "state.json"
    beat_file = record.folder / BEAT_FILE
    beat_file.touch()
    os.utime(state_file, (1000.0, 1000.0))
    os.utime(beat_file, (9_999_999_999.0, 9_999_999_999.0))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "no-broker"))
    snapshot = read_session_tree(store=tmp_path / "empty", registry=registry)
    assert snapshot.active[0].session.updated_at == 1000.0
