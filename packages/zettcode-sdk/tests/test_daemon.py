"""The daemons a machine is running: their records, the process around them, and the command that lists them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from zettcode.daemon import process
from zettcode.daemon.cli import daemon_program
from zettcode.daemon.run import Inbox, Options, _client
from zettcode.daemon.state import Record, Registry, State, TitleUpdate
from zettcode.engine.plugins.environment import SESSION_ENV
from zettcode.sdk.types import IncomingMessage
from zettcode.wire import SessionCache

MODEL = '[[models]]\nmodel = "fake"\ntoken = "t"\n'


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A config, a daemon folder and a broker folder of this test's own; nothing touches the reader's."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(MODEL, encoding="utf-8")
    monkeypatch.setenv("ZETTCODE_CONFIG", str(config))
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setenv("ZETTCODE_BROKER_IDLE", "1")
    return workspace


def message(text: str = "hello") -> IncomingMessage:
    return IncomingMessage(sender_id="sender", sender="someone", text=text)


def state_for(home, *, pid: int | None = None, status: str = "idle", system_prompt: str | None = None) -> State:
    return State(
        session_id="01a1",
        workspace=str(home),
        pid=pid if pid is not None else os.getpid(),
        status=status,
        token="t",
        started_at=1.0,
        system_prompt=system_prompt,
    )


@pytest.mark.parametrize("multiple", [False, True])
async def test_native_question_uses_registered_broker_for_answer_and_decline(home, multiple, monkeypatch):
    from types import SimpleNamespace

    from broker_helpers import Host, client_for, eventually, session
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.events import QuestionAsked, _Reply

    host = Host(home / "broker")
    await host.start()
    owner = client_for(host.directory)
    reader = client_for(host.directory)
    owner.set_session(session("native"))
    client = SimpleNamespace(session=SimpleNamespace(id="native"), _link=SimpleNamespace(client=owner))
    daemon = Daemon(client, Options(workspace=home, token="test"))
    daemon.record.save(replace(state_for(home), session_id="native", token="test"))
    replies = []
    seen = []
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        question = QuestionAsked("native", "lost", "No listener?", _reply=_Reply(replies.append))
        await daemon._question(question)
        assert replies == [("answer", None)]

        reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
        await reader.start()
        await eventually(lambda: any(peer.choosing for peer in host.broker.hub.sessions.values()))
        question = QuestionAsked("native", "answered", "Which?", ("red", "blue"), _reply=_Reply(replies.append))
        turn = asyncio.create_task(daemon._question(question))
        await eventually(lambda: seen)
        assert await reader.answer_choice(seen[0], 1)
        await asyncio.wait_for(turn, 2)
        assert replies[-1] == ("answer", "blue")

        question = QuestionAsked("native", "many", "Which two?", ("red", "blue"), True, _reply=_Reply(replies.append))
        turn = asyncio.create_task(daemon._question(question))
        await eventually(lambda: seen and seen[0].multiple)
        assert seen[0].options == ("red", "blue")
        assert await reader.answer_choice(seen[0], (0, 1))
        await asyncio.wait_for(turn, 2)
        assert replies[-1] == ("answer", "red, blue")

        long_label = "long " * 25 + "label"
        question = QuestionAsked(
            "native", "long", "Which long label?", (long_label,), multiple, _reply=_Reply(replies.append)
        )
        turn = asyncio.create_task(daemon._question(question))
        await eventually(lambda: seen and long_label in seen[0].body)
        assert not seen[0].multiple and not seen[0].options
        assert await reader.answer_choice(seen[0], long_label)
        await asyncio.wait_for(turn, 2)
        assert replies[-1] == ("answer", long_label)

        await eventually(lambda: not seen)
        oversized = QuestionAsked("native", "large", "x" * 4097, (long_label,), multiple, _reply=_Reply(replies.append))
        await daemon._question(oversized)
        assert replies[-1] == ("answer", None) and not seen

        async def refuse(_choice):
            raise ValueError("invalid choice for this session")

        with monkeypatch.context() as patch:
            patch.setattr(owner, "request_choice", refuse)
            question = QuestionAsked("native", "invalid", "Which?", _reply=_Reply(replies.append))
            await daemon._question(question)
            assert replies[-1] == ("answer", None) and daemon._choice_task is None
            assert "native question declined" in daemon.record.log_path.read_text(encoding="utf-8")

        question = QuestionAsked("native", "written", "Which?", _reply=_Reply(replies.append))
        turn = asyncio.create_task(daemon._question(question))
        await eventually(lambda: seen and not seen[0].options)
        assert await reader.answer_choice(seen[0], "  one of my own  ")
        await asyncio.wait_for(turn, 2)
        assert replies[-1] == ("answer", "  one of my own  ")

        question = QuestionAsked("native", "withdrawn", "Still there?", _reply=_Reply(replies.append))
        turn = asyncio.create_task(daemon._question(question))
        await eventually(lambda: seen and seen[0].body == "Still there?")
        daemon.inbox._start = lambda _message: None  # Inspect withdrawal without starting another model turn.
        assert daemon.take(message()).accepted
        await asyncio.wait_for(turn, 2)
        assert replies[-1] == ("answer", None)
        await eventually(lambda: not seen)
    finally:
        await reader.close()
        await owner.close()
        await host.stop()


async def test_live_title_keeps_the_active_turn_and_updates_record_storage_and_roster(home, monkeypatch, capsys):
    from broker_helpers import eventually
    from sdk_helpers import ScriptedModel, wire
    from zettcode.broker.protocol import SessionUpdate
    from zettcode.broker.roster import Roster
    from zettcode.daemon import run
    from zettcode.engine.storage import SessionLocks, SessionStore
    from zettcode.sdk.daemons import list_daemons, update_daemon

    roster = Roster()
    entered, release = asyncio.Event(), asyncio.Event()

    async def reply(_request):
        entered.set()
        await release.wait()
        return "first answer"

    model = wire(monkeypatch, ScriptedModel(reply, "queued answer"))
    monkeypatch.setattr(run, "BEAT_SECONDS", 0.02)
    monkeypatch.setattr(run, "_stop_on_signals", lambda event: None)
    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        daemon = run.Daemon(client, options)
        session_id = client.session.id
        link = client._link.client

        async def tell(line):
            if line["op"] == "session":
                roster.set(1, SessionUpdate.parse(line))
            return {}

        async def start():
            link._connected = True
            link._schedule_push()

        monkeypatch.setattr(link, "start", start)
        monkeypatch.setattr(link, "_tell", tell)
        worker = asyncio.create_task(daemon.serve())
        try:
            await eventually(lambda: roster.owner_of(session_id) is not None)
            # Visible in the roster is not yet ready: a daemon answers "still starting" until its record says otherwise.
            await eventually(lambda: Record(daemon.record.folder).state.status != "starting")
            assert daemon.take(replace(message("first prompt"), direct=True)).accepted
            await asyncio.wait_for(entered.wait(), 2)
            before = Record(daemon.record.folder).state
            assert before.status == "working"
            assert daemon.take(replace(message("queued prompt"), direct=True)).disposition == "queued"

            assert (
                await asyncio.to_thread(
                    daemon_program, ["update", session_id, "--title", "  Parser review  ", "--json"]
                )
                == 0
            )
            shown = json.loads(capsys.readouterr().out)
            assert shown["title"] == "Parser review" and shown["status"] == "working"
            after = Record(daemon.record.folder).state
            assert after.same_owner(before) and after.started_at == before.started_at
            assert after.work_started_at == before.work_started_at and after.permission == "deny"
            assert any(entry.title == "Parser review" for entry in list_daemons())
            store = SessionStore(workspace=home)
            assert store.session_title(session_id) == "Parser review"
            assert not SessionLocks(store.session_dir).claim(session_id), "the original owner still holds the lock"
            peer = await eventually(lambda: next((p for p in roster.snapshot() if p.title == "Parser review"), None))
            assert (peer.session_id, peer.handle, peer.status) == (session_id, "parser-review", "working")

            link._drop()
            updated = await update_daemon(session_id, title="Offline edit")
            assert updated.title == "Offline edit" and updated.status == "working"
            assert link.session.title == "Offline edit" and roster.of(1).title == "Parser review"
            await start()  # Reconnect sends the description queued while offline.
            await eventually(lambda: roster.of(1).title == "Offline edit")
            assert client.busy and daemon.inbox.waiting == 1 and len(model.requests) == 1
        finally:
            release.set()
            try:
                await eventually(lambda: not daemon.inbox.busy)
            finally:
                daemon.stopping.set()
                await asyncio.wait_for(worker, 2)
        assert [item.text for item in await client.session.history() if item.role == "assistant"] == [
            "first answer",
            "queued answer",
        ]
        assert client.session.title == "Offline edit"
        assert Record(daemon.record.folder).state.title == "Offline edit"


async def test_live_title_reports_a_storage_failure_and_does_not_replace_the_title(home, monkeypatch):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon
    from zettcode.engine.storage import store
    from zettcode.sdk.daemons import update_daemon
    from zettcode.sdk.errors import ConfigurationError

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        await client.session.rename("Original")
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        monkeypatch.setattr(store, "write_session_metadata", lambda *args, **kwargs: False)

        caller = asyncio.create_task(update_daemon(client.session.id, title="Cannot save", name="Reader"))
        await eventually(lambda: State.load(daemon.record.folder).title_update is not None)
        await daemon._apply_title()
        with pytest.raises(ConfigurationError, match="could not write the session title.*other changes were written"):
            await caller
        saved = State.load(daemon.record.folder)
        assert saved.title == client.session.title == "Original"
        assert saved.name == "Reader" and saved.title_update is None


async def test_live_title_retries_a_failed_acknowledgement_without_renaming_twice(home, monkeypatch):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.daemons import update_daemon

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        caller = asyncio.create_task(update_daemon(client.session.id, title="New title"))
        await eventually(lambda: State.load(daemon.record.folder).title_update is not None)
        with monkeypatch.context() as patch:

            def unwritable(state):
                raise OSError("record is unwritable")

            patch.setattr(daemon.record, "save", unwritable)
            await daemon._apply_title()
        assert client.session.title == "New title" and not caller.done()

        async def unexpected_rename(title):
            pytest.fail("the acknowledgement retry repeated the rename")

        monkeypatch.setattr(client.session, "rename", unexpected_rename)
        await daemon._apply_title()
        assert (await caller).title == "New title"


async def test_live_title_rejects_a_concurrent_edit_and_never_applies_an_expired_request(home, monkeypatch):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.daemons import update_daemon
    from zettcode.sdk.errors import ConfigurationError

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        await client.session.rename("Original")
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        session_id = client.session.id
        monkeypatch.setattr(process, "TITLE_SECONDS", 0.5)
        caller = asyncio.create_task(update_daemon(session_id, title="Expires"))
        await eventually(lambda: State.load(daemon.record.folder).title_update is not None)
        with pytest.raises(ConfigurationError, match="another title update is in progress"):
            await update_daemon(session_id, title="Competing")
        with pytest.raises(ConfigurationError, match="did not confirm the title update in time"):
            await caller
        await daemon._apply_title()
        assert client.session.title == "Original"

        monkeypatch.setattr(process, "TITLE_SECONDS", 5)
        caller = asyncio.create_task(update_daemon(session_id, title="Fresh edit"))
        await eventually(lambda: State.load(daemon.record.folder).title_update.title == "Fresh edit")
        await daemon.mark("working")  # A status write retains the pending request.
        await daemon._apply_title()
        await daemon.mark("idle")  # And another retains its acknowledgement.
        assert (await caller).title == client.session.title == "Fresh edit"


async def test_a_read_acknowledgement_is_cleared_even_while_the_lock_is_busy(home, monkeypatch):
    """The caller already has its answer, so it retries clearing instead of leaving a finished slot behind."""

    from zettcode.daemon.process import Daemons
    from zettcode.daemon.run import Daemon

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        reply = TitleUpdate("answered", "Original", time.monotonic() + 60, done=True)
        with daemon.record.editing() as current:
            assert current is not None
            daemon.record.save(replace(current, title_update=reply))
        expected = State.load(daemon.record.folder)
        assert expected is not None and expected.title_update == reply
        attempts, original = 0, daemon.record.editing

        @contextlib.contextmanager
        def busy(*, wait=0.0, allow_malformed=False):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise OSError("another process is writing the daemon's state")
            with original(wait=wait, allow_malformed=allow_malformed) as current:
                yield current

        monkeypatch.setattr(daemon.record, "editing", busy)
        result = Daemons._await_title(daemon.record, expected, reply)
        assert result.state is not None and result.state.title_update == reply
        assert attempts == 3
        cleared = State.load(daemon.record.folder)
        assert cleared is not None and cleared.title_update is None


async def test_stop_withdraws_a_live_title_even_if_a_turn_is_marking_its_status(home, monkeypatch):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.daemons import update_daemon
    from zettcode.sdk.errors import ConfigurationError

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        await client.session.rename("Original")
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        caller = asyncio.create_task(update_daemon(client.session.id, title="Too late"))
        await eventually(lambda: State.load(daemon.record.folder).title_update is not None)
        # Stage the stop and let the owner reach a status mark before it sees the signal.
        monkeypatch.setattr(process, "_signal", lambda pid, sig: True)
        running = Record(daemon.record.folder)
        with pytest.raises(process.UpdateFailed, match="did not stop in time"):
            process.Daemons().stop(running, grace=0, keep=True, for_update=True)
        await daemon.mark("working")
        await daemon._apply_title()
        with pytest.raises(ConfigurationError, match="stopped or withdrew"):
            await caller
        saved = State.load(daemon.record.folder)
        assert saved.status == "stopping" and saved.title_update is None
        assert client.session.title == "Original"


async def test_live_title_is_bound_to_the_original_daemon_launch(home):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.daemons import update_daemon
    from zettcode.sdk.errors import ConfigurationError

    options = Options(workspace=home, token="test-owner", permission="deny")
    async with _client(options) as client:
        await client.session.rename("Original")
        daemon = Daemon(client, options)
        await daemon.mark("starting")
        await daemon.mark("idle")
        caller = asyncio.create_task(update_daemon(client.session.id, title="Old owner's update"))
        await eventually(lambda: State.load(daemon.record.folder).title_update is not None)
        daemon.record.change(lambda current: replace(current, token="replacement"))
        await daemon._apply_title()
        with pytest.raises(ConfigurationError, match="changed owners"):
            await caller
        assert client.session.title == "Original"
        assert State.load(daemon.record.folder).title == "Original"


# -- the record ----------------------------------------------------------------------------------------------------
def test_a_state_round_trips_and_names_the_folder_it_is_in(tmp_path):
    folder = tmp_path / "daemon" / "ws" / "01a1"
    state = state_for(tmp_path)

    state.save(folder)

    assert State.load(folder) == state
    assert (folder / "state.json").read_text(encoding="utf-8").startswith("{")


def test_measured_speed_and_model_calls_round_trip_and_invalid_values_are_not_believed(tmp_path):
    state = replace(state_for(tmp_path), output_rate=62.5, requests=7)
    state.save(tmp_path)
    assert State.load(tmp_path) == state

    path = tmp_path / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (data["output_rate"], data["requests"]) == (62.5, 7)
    for legacy in ({}, {"output_rate": None, "requests": None}):
        written = {key: value for key, value in data.items() if key not in ("output_rate", "requests")}
        path.write_text(json.dumps({**written, **legacy}), encoding="utf-8")
        loaded = State.load(tmp_path)
        assert loaded is not None and loaded.output_rate is None and loaded.requests is None

    for recorded in (
        {"output_rate": -1.0},
        {"output_rate": True},
        {"output_rate": "fast"},
        {"output_rate": float("inf")},
        {"output_rate": float("nan")},
        {"requests": -1},
        {"requests": True},
        {"requests": 7.5},
        {"requests": "7"},
    ):
        path.write_text(json.dumps({**data, **recorded}), encoding="utf-8")
        assert State.load(tmp_path) is None, f"should refuse {recorded}"


def test_state_without_a_harness_is_legacy_zettcode(tmp_path):
    data = asdict(state_for(tmp_path))
    del data["harness"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert State.load(tmp_path).harness == "zettcode"

    path.write_text(json.dumps({**data, "harness": "unknown"}), encoding="utf-8")
    assert State.load(tmp_path).harness == "unknown"
    for invalid in (None, 1, "", " "):
        path.write_text(json.dumps({**data, "harness": invalid}), encoding="utf-8")
        assert State.load(tmp_path) is None


@pytest.mark.parametrize(
    "recorded",
    [
        {},
        {"compaction_max_tokens": 0},
        {"compaction_max_tokens": True},
        {"compaction_max_tokens": "80000"},
        {"harness": "codex", "compaction_max_tokens": 80000},
    ],
)
def test_optional_compaction_threshold_does_not_invalidate_the_daemon_record(tmp_path, recorded):
    data = asdict(state_for(tmp_path))
    del data["compaction_max_tokens"]
    (tmp_path / "state.json").write_text(json.dumps({**data, **recorded}), encoding="utf-8")
    state = State.load(tmp_path)
    assert state is not None
    assert state.compaction_max_tokens is None


def test_session_cache_round_trips_in_state_and_is_lenient_when_missing_or_invalid(tmp_path):
    cache = SessionCache(25, 100, 1, 2, True)
    state = replace(state_for(tmp_path), cache_hit_rate=0.0, session_cache=cache)
    state.save(tmp_path)
    assert State.load(tmp_path) == state

    path = tmp_path / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.pop("session_cache") == cache.to_wire()
    for extra in ({}, {"session_cache": True}, {"harness": "claude-code", "session_cache": cache.to_wire()}):
        path.write_text(json.dumps({**data, **extra}), encoding="utf-8")
        loaded = State.load(tmp_path)
        assert loaded is not None and loaded.session_cache is None and loaded.cache_hit_rate == 0.0


def test_a_state_from_another_protocol_or_nonsense_is_not_believed(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "state.json").write_text('{"session_id": "x", "protocol": 999}', encoding="utf-8")

    assert State.load(folder) is None
    (folder / "state.json").write_text("not json", encoding="utf-8")
    assert State.load(folder) is None


def test_state_save_retries_transient_windows_permission_error(tmp_path, monkeypatch):
    from zettcode.daemon import state as state_mod

    state = state_for(tmp_path)
    real_replace = os.replace
    calls = 0

    def flaky_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(state_mod.os, "name", "nt")
    monkeypatch.setattr(state_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)

    state.save(tmp_path)
    assert calls == 3
    assert State.load(tmp_path) == state


def test_a_record_is_alive_only_while_its_process_and_its_heartbeat_are(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))

    assert not record.alive, "a pid with no heartbeat is not proof of anything"

    record.beat()
    assert Registry().record(home, "01a1").alive

    long_ago = time.time() - 3600
    os.utime(record.folder / "heartbeat", (long_ago, long_ago))
    assert not Registry().record(home, "01a1").alive, "a heartbeat that stopped long ago is a wedged process"

    record.save(state_for(home, pid=2**22 + 7))
    assert not Registry().record(home, "01a1").alive, "a pid nobody has is not a daemon"


def test_the_registry_finds_every_workspace_and_stopping_a_dead_one_removes_its_record(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=2**22 + 7))
    record.beat()

    found = Registry().all()

    assert [one.session_id for one in found] == ["01a1"]
    assert found[0].dead and found[0].status == "dead"
    assert process.Daemons().stop(found[0]) == "was already gone; its record was removed"


def test_stopping_a_dead_daemon_can_keep_its_record_listed(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=2**22 + 7))

    assert process.Daemons().stop(record, keep=True) == "was already gone; its record was kept"
    assert [one.session_id for one in Registry().all()] == ["01a1"]


def test_a_kept_stop_waits_for_the_session_lock_before_it_returns(home, monkeypatch):
    from zettcode.engine.storage import SessionLocks, SessionStore

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    locks = SessionLocks(SessionStore(workspace=home).session_dir)
    assert locks.claim("01a1")
    waited: list[float] = []

    def signal(pid, number):
        # The daemon drops its heartbeat first and closes the client holding the session afterwards.
        record.end_beat()
        return True

    def sleep(seconds):
        waited.append(seconds)
        locks.release()

    monkeypatch.setattr(process, "_signal", signal)
    monkeypatch.setattr(process, "pid_runs", lambda pid: True)
    monkeypatch.setattr(process.time, "sleep", sleep)
    try:
        assert process.Daemons().stop(record, keep=True) == "stopped; its record was kept"
        assert waited, "the lock, not the heartbeat, says when the session may be resumed"
    finally:
        locks.release()


def test_a_working_daemon_is_not_stopped_without_force_and_nothing_is_signalled(home, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, status="working"))
    record.beat()
    sent: list[int] = []
    monkeypatch.setattr(process, "_signal", lambda pid, number: sent.append(pid) or False)
    monkeypatch.setattr(process, "pid_runs", lambda pid: False)

    with pytest.raises(process.StillWorking, match="--force"):
        process.Daemons().stop(Registry().record(home, "01a1"))

    assert sent == [] and Registry().record(home, "01a1").state.status == "working"
    assert process.Daemons().stop(Registry().record(home, "01a1"), force=True, keep=True) == (
        "was already gone; its record was kept"
    )
    assert sent == [os.getpid()], "with force the signal goes out"


def test_the_kill_command_refuses_a_working_daemon_and_says_force(home, capsys, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, status="working"))
    record.beat()
    monkeypatch.setattr(process, "_signal", lambda pid, number: False)
    monkeypatch.setattr(process, "pid_runs", lambda pid: False)

    assert daemon_program(["stop", "01a1"]) == 1
    assert "--force" in capsys.readouterr().out
    assert daemon_program(["stop", "01a1", "--force"]) == 0
    assert Registry().find("01a1") is not None, "stop keeps the record"
    assert daemon_program(["kill", "01a1"]) == 0
    assert Registry().find("01a1") is None, "kill removes it"


def _stored_session(home: Path, session_id: str) -> Path:
    from zettcode.engine.storage import SessionStore

    folder = SessionStore(workspace=str(home)).session_dir(session_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "conversation.jsonl").write_text("{}\n", encoding="utf-8")
    return folder


def test_delete_removes_a_stopped_daemon_and_its_conversation_but_refuses_a_running_one(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    folder = _stored_session(home, "01a1")

    assert daemon_program(["delete", "01a1"]) == 1
    assert "stop it before deleting" in capsys.readouterr().out
    assert folder.exists() and Registry().find("01a1") is not None

    record.save(state_for(home, pid=2**22 + 7))
    assert daemon_program(["delete", "01a1"]) == 0
    assert not folder.exists() and Registry().find("01a1") is None
    assert daemon_program(["delete", "01a1"]) == 1, "it is gone for good"
    assert Registry().all() == ()


def test_a_folder_that_never_wrote_its_state_is_still_listed_and_removable(home):
    folder = Registry().workspace(home, create=True) / "01a1"
    folder.mkdir()
    (folder / "log").write_text("died", encoding="utf-8")

    found = Registry().all()

    assert [one.session_id for one in found] == ["01a1"] and found[0].state is None
    assert found[0].status == "dead"


def test_a_record_leaves_the_workspace_folder_and_its_note(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=1))

    record.remove()

    assert not record.folder.exists()
    assert (Registry().workspace(home) / "workspace.txt").is_file()


# -- the inbox -----------------------------------------------------------------------------------------------------
def test_the_inbox_starts_one_message_and_queues_the_rest_up_to_its_limit_and_says_when_it_is_only_full():
    started: list[IncomingMessage] = []
    inbox = Inbox(started.append, limit=4)

    assert inbox.offer(message("one")).disposition == "started"
    for index in range(2, 6):
        receipt = inbox.offer(message(str(index)))
        assert receipt.accepted and receipt.disposition == "queued"

    refused = inbox.offer(message("six"))
    assert not refused.accepted and "4 messages waiting" in refused.reason
    assert refused.busy, "full is a state that passes, so the broker keeps the message"
    assert [item.text for item in started] == ["one"]
    assert inbox.waiting == 4


def test_the_inbox_hands_back_what_waited_as_one_message_in_order_and_is_idle_only_when_empty():
    started: list[IncomingMessage] = []
    inbox = Inbox(started.append)
    inbox.offer(message("one"))
    inbox.offer(message("two"))
    inbox.offer(message("three"))

    merged = inbox.done()
    assert merged is not None and [item.text for item in merged.batch] == ["two", "three"]
    assert inbox.busy and inbox.waiting == 0, "and the daemon stays busy while it does"
    assert inbox.done() is None
    assert not inbox.busy


def test_a_chat_windows_message_is_never_merged_with_the_ones_around_it():
    started: list[IncomingMessage] = []
    inbox = Inbox(started.append)
    inbox.offer(message("running"))
    inbox.offer(message("before"))
    inbox.offer(replace(message("window"), direct=True))
    inbox.offer(message("after"))

    first, second, third = inbox.done(), inbox.done(), inbox.done()

    assert first is not None and first.text == "before" and not first.batch
    assert second is not None and second.direct and second.text == "window"
    assert third is not None and third.text == "after"
    assert inbox.done() is None


# -- the role it was started with ----------------------------------------------------------------------------------
def test_the_command_a_start_runs_carries_a_system_prompt_only_when_it_has_one(home):
    """`--system` reaches the child, and a daemon given no role is started with the prompt every session has."""
    daemons = process.Daemons()
    plain = daemons._command(Options(workspace=home, token="t"))
    role = daemons._command(Options(workspace=home, token="t", system_prompt="You are a reviewer."))

    assert "--system" not in plain
    assert role[role.index("--system") + 1] == "You are a reviewer."


def test_a_blank_system_prompt_is_refused_before_a_process_is_started(home):
    """A role of spaces would run as no role at all, and the reader would think it had one."""
    with pytest.raises(process.SpawnFailed, match="system prompt"):
        process.Daemons().start(home, system_prompt="   ")


def test_the_spawn_command_passes_the_system_prompt_and_says_the_role_it_got(home, monkeypatch, capsys):
    seen: dict[str, object] = {}

    def start(self, workspace, **options):
        seen.update(options)
        entry = Registry().record(workspace, "01role", create=True)
        entry.save(state_for(home, system_prompt=options["system_prompt"]))
        return entry

    monkeypatch.setattr(process.Daemons, "start", start)

    assert daemon_program(["spawn", "-w", str(home), "--system", "You are a reviewer."]) == 0

    assert seen["system_prompt"] == "You are a reviewer."
    assert "role     You are a reviewer." in capsys.readouterr().out


def test_a_daemon_started_with_a_role_records_it(home):
    """The record is the only durable copy of what a daemon was started with, so restarts start from it."""
    record = process.Daemons().start(home, system_prompt="You are a reviewer.")
    try:
        found = Registry().find(record.session_id)
        assert found is not None and found.state is not None
        assert found.state.system_prompt == "You are a reviewer."
    finally:
        left = Registry().find(record.session_id)
        if left is not None:
            process.Daemons().stop(left)


# -- explicit parent sessions --------------------------------------------------------------------------------------
async def test_cli_attaches_to_a_live_broker_session_and_keeps_it_after_the_parent_leaves(home, capsys):
    from broker_helpers import Host, RawPeer, eventually
    from zettcode.broker.files import broker_dir
    from zettcode.sdk.daemons import list_daemons

    host = Host(broker_dir())
    broker = await host.start()
    parent_id = "parent-session"
    daemons = process.Daemons()
    child_id = None
    try:
        parent = await RawPeer.connect(broker.port, token=host.token)
        try:
            assert "error" not in await parent.register(parent_id, "My parent")
            spawn = ["spawn", "-w", str(home), "--parent-session-id", parent_id, "--title", "Child", "--json"]
            assert await asyncio.to_thread(daemon_program, spawn) == 0
            spawned = json.loads(capsys.readouterr().out)
            child_id = spawned["session"]
            assert spawned["parent_session_id"] == parent_id
        finally:
            await parent.close()

        assert daemon_program(["list"]) == 0
        assert "parent" in (shown := capsys.readouterr().out) and parent_id in shown
        assert list_daemons()[0].parent_session_id == parent_id

        updated = await asyncio.to_thread(daemons.update, daemons.registry.find(child_id), permission="deny")
        assert updated.state is not None and updated.state.parent_session_id == parent_id
        assert updated.state.permission == "deny"
        await asyncio.to_thread(daemons.stop, updated, keep=True)
        with pytest.raises(process.SpawnFailed, match="already has parent session"):
            daemons.start(home, resume=child_id, parent_session_id="another-session")
        resume = ["spawn", "-w", str(home), "--resume", f" {child_id} ", "--json"]
        assert await asyncio.to_thread(daemon_program, resume) == 0
        resumed = json.loads(capsys.readouterr().out)
        assert resumed["session"] == child_id and resumed["parent_session_id"] == parent_id
        assert daemon_program(["list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)[0]["parent_session_id"] == parent_id
        assert await asyncio.to_thread(daemon_program, ["tree", "--json"]) == 0
        rows = json.loads(capsys.readouterr().out)["rows"]
        child = next(row for row in rows if row["session"]["session_id"] == child_id)
        assert child["session"]["active"] and child["tree_parent_id"] == parent_id
        assert any(row["session"]["session_id"] == parent_id and row["issue"] == "unknown parent" for row in rows)
        await eventually(lambda: broker.roster.owner_of(child_id) is not None)
        assert await asyncio.to_thread(daemon_program, ["kill", child_id]) == 0
        capsys.readouterr()
        assert daemons.registry.find(child_id) is None
        # Kill waits for local teardown, not for the broker to observe the socket close.
        await eventually(lambda: broker.roster.owner_of(child_id) is None)
        assert await asyncio.to_thread(daemon_program, ["tree", "--all", "--json"]) == 0
        snapshot = json.loads(capsys.readouterr().out)
        assert snapshot["broker_error"] is None
        rows = snapshot["rows"]
        child = next(row for row in rows if row["session"]["session_id"] == child_id)
        assert not child["session"]["active"] and child["tree_parent_id"] == parent_id
    finally:
        if child_id is not None and (record := daemons.registry.find(child_id)) is not None:
            await asyncio.to_thread(daemons.stop, record)
        await host.stop()


@pytest.mark.parametrize("not_an_exact_id", ["parent", "friendly-name", "Parent-Session", " parent-session"])
def test_a_parent_must_be_an_exact_live_session_id(home, monkeypatch, not_an_exact_id):
    import httpx

    from zettcode.broker.files import Note, broker_dir, write_note
    from zettcode.broker.protocol import PROTOCOL_VERSION

    directory = broker_dir()
    write_note(directory, Note(1, 1234, "tok", PROTOCOL_VERSION))

    def get(url, **options):
        assert url == "http://127.0.0.1:1234/sessions"
        assert options["headers"] == {"Authorization": "Bearer tok"}
        assert options["trust_env"] is False
        return httpx.Response(200, json={"sessions": [{"session_id": "parent-session", "handle": "friendly-name"}]})

    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(process.SpawnFailed, match="exact session id"):
        process.Daemons().start(home, parent_session_id=not_an_exact_id)
    assert Registry().all() == ()


def test_parent_self_uses_only_the_callers_exact_session(home, monkeypatch):
    parent = "01a1fd6a-c197-74e2-9580-c78e004d1fbc"
    monkeypatch.setenv(SESSION_ENV, parent)
    checked: list[str] = []
    seen: dict[str, object] = {}
    monkeypatch.setattr(process, "_check_live_parent", checked.append)
    entry = Registry().record(home, "01child", create=True)
    entry.save(replace(state_for(home), session_id="01child", parent_session_id=parent))

    def child(argv, workspace, log, *, env):
        seen["argv"] = argv
        seen["env"] = env
        return object()

    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(process.Daemons, "_await", lambda *_: entry)

    record = process.Daemons().start(home, parent_session_id="self")

    assert checked == [parent]
    assert record.state is not None and record.state.parent_session_id == parent
    argv = seen["argv"]
    assert isinstance(argv, list) and argv[argv.index("--parent-session-id") + 1] == parent
    assert SESSION_ENV not in seen["env"], "the daemon is a new boundary, so the caller's marker is removed"


@pytest.mark.parametrize("value", [None, "", "self", "not an id", "01a1\n"])
def test_parent_self_refuses_a_missing_or_malformed_caller_marker(home, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(SESSION_ENV, raising=False)
    else:
        monkeypatch.setenv(SESSION_ENV, value)
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("launched without an exact parent"))

    with pytest.raises(process.SpawnFailed, match="parent-session-id self"):
        process.Daemons().start(home, parent_session_id="self")
    assert Registry().all() == ()


def test_a_resume_keeps_its_saved_parent_and_refuses_a_different_self(home, monkeypatch):
    parent = "01a1fd6a-c197-74e2-9580-c78e004d1fbc"
    other = "01a1fd6a-c197-74e2-9580-c78e004d1fbd"
    entry = Registry().record(home, "01child", create=True)
    entry.save(replace(state_for(home, pid=0), session_id="01child", parent_session_id=parent))
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("launched a parent change"))
    monkeypatch.setenv(SESSION_ENV, other)

    with pytest.raises(process.SpawnFailed, match="already has parent session"):
        process.Daemons().start(home, resume="01child", parent_session_id="self")

    def child(argv, workspace, log, *, env):
        return object()

    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(process.Daemons, "_await", lambda *_: entry)
    monkeypatch.setenv(SESSION_ENV, parent)
    record = process.Daemons().start(home, resume="01child", parent_session_id="self")

    assert record.state is not None and record.state.parent_session_id == parent


def test_private_run_does_not_resolve_the_spawn_literal(home, capsys, monkeypatch):
    monkeypatch.setenv(SESSION_ENV, "01a1fd6a-c197-74e2-9580-c78e004d1fbc")
    spawn = ["run", "--token", "t", "--workspace", str(home), "--permission", "deny"]
    assert daemon_program([*spawn, "--parent-session-id", "self"]) == 2
    assert "exact session id" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="drives the bash tool with POSIX shell syntax")
async def test_a_child_shell_resolves_the_child_not_the_inherited_process_marker(home, monkeypatch):
    from types import SimpleNamespace

    from zett_agent.messages import ToolCall

    from zettcode.engine.extensions.files import CodingBundle

    monkeypatch.setenv(SESSION_ENV, "outside-the-agent")
    bundle = CodingBundle()
    script = "from zettcode.daemon.process import _resolve_parent_session_id; print(_resolve_parent_session_id('self'))"
    command = shlex.join([sys.executable, "-c", script])

    async def run(session_id: str) -> str:
        context = SimpleNamespace(session_id=session_id)
        call = ToolCall(id="c", name="bash", arguments={})
        return await bundle.on_tool_call(context, call, lambda: bundle.tools[-1].handler(command=command))

    assert (await run("parent-session")).strip() == "parent-session"
    assert (await run("child-session")).strip() == "child-session"
    assert os.environ[SESSION_ENV] == "outside-the-agent"


def test_private_run_scrubs_the_callers_marker_before_starting_anything(home, monkeypatch):
    from zettcode.daemon import run

    seen: list[str | None] = []

    async def serve(options):
        seen.append(os.environ.get(SESSION_ENV))
        return 0

    monkeypatch.setenv(SESSION_ENV, "01a1fd6a-c197-74e2-9580-c78e004d1fbc")
    monkeypatch.setattr(run, "serve", serve)
    spawn = ["run", "--token", "t", "--workspace", str(home), "--permission", "deny"]
    assert daemon_program(spawn) == 0
    assert seen == [None]


def test_a_parent_cannot_be_the_daemon_itself_or_use_a_broker_that_is_not_running(home, capsys):
    assert daemon_program(["spawn", "-w", str(home), "--resume", "01a1", "--parent-session-id", "01a1"]) == 1
    assert "cannot be its own parent session" in capsys.readouterr().err
    assert daemon_program(["spawn", "-w", str(home), "--parent-session-id", "01a1"]) == 1
    assert "no session broker is running" in capsys.readouterr().err
    assert Registry().all() == ()
    assert not (home.parent / "broker").exists()


async def test_private_run_rejects_an_invalid_parent_before_opening_a_session(home, capsys):
    from zettcode.daemon.run import EXIT_UNUSABLE, serve

    options = Options(workspace=home, token="t", parent_session_id="not an id")
    assert await serve(options) == EXIT_UNUSABLE
    assert "--parent-session-id needs an exact session id" in capsys.readouterr().err
    assert Registry().all() == ()


def test_a_record_from_before_explicit_parent_sessions_is_still_read(home, capsys):
    from zettcode.sdk.daemons import list_daemons

    record = Registry().record(home, "01a1", create=True)
    data = asdict(state_for(home))
    data.pop("parent_session_id")
    (record.folder / "state.json").write_text(json.dumps(data), encoding="utf-8")

    assert list_daemons()[0].parent_session_id is None
    assert daemon_program(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["parent_session_id"] is None


# -- the process ---------------------------------------------------------------------------------------------------
def test_a_started_daemon_is_listed_alive_and_stopping_it_removes_the_record(home, capsys):
    record = process.Daemons().start(home)
    try:
        assert record.status == "idle" and record.state is not None
        assert record.state.workspace == str(home.resolve())
        listed = Registry().all()
        assert [one.session_id for one in listed] == [record.session_id]
        assert listed[0].alive and listed[0].status == "idle"

        assert daemon_program(["list", "--json"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown[0]["session"] == record.session_id and shown[0]["status"] == "idle"
    finally:
        found = Registry().find(record.session_id)
        assert found is not None
        assert process.Daemons().stop(found) == "stopped"

    assert Registry().all() == (), "the record goes"
    # The stable lock is deliberately kept outside the record to serialize removal with a new claim.
    assert not record.folder.exists()


def test_stopping_a_running_daemon_with_keep_leaves_its_record_listed_as_dead(home):
    """The record is the one thing that lets a stopped daemon be started again from a list.

    The daemon removes its own record on the way out unless the stop asked to keep it, and the ask is a field the stop
    writes before it signals. The daemon's last write of its state, on the way out, used to build the state afresh and
    so wrote the field back as unset: the record went, the stop said "its record was kept", and nothing listed the
    daemon any more. This runs a real process, because a stop with the signal stubbed never reaches that write.
    """
    record = process.Daemons().start(home)
    try:
        found = Registry().find(record.session_id)
        assert found is not None and found.alive

        said = process.Daemons().stop(found, keep=True)

        assert said == "stopped; its record was kept"
        kept = Registry().find(record.session_id)
        assert kept is not None, "the record is still there"
        assert not kept.alive and kept.status == "dead", "listed as a daemon whose process is gone"
        assert kept.state is not None and kept.state.session_id == record.session_id
    finally:
        left = Registry().find(record.session_id)
        if left is not None:
            process.Daemons().stop(left)

    assert Registry().all() == (), "and a stop without keep removes it as before"


@pytest.mark.skipif(os.name == "nt", reason="a SIGTERM there is TerminateProcess: the daemon runs no handler")
def test_a_daemon_that_is_sent_a_bare_sigterm_leaves_its_record_listed_as_dead(home):
    """What the system sends when the machine shuts down, or a person at `kill <pid>`: nobody asked for the record to
    go, so it stays, and the daemon is there to be started again after the reboot."""
    import signal

    record = process.Daemons().start(home)
    try:
        found = Registry().find(record.session_id)
        assert found is not None and found.state is not None and found.alive
        os.kill(found.state.pid, signal.SIGTERM)

        deadline = time.monotonic() + 15
        kept = found
        while time.monotonic() < deadline:
            kept = Registry().find(record.session_id)
            if kept is None or not kept.alive:
                break
            time.sleep(0.1)

        assert kept is not None, "the record survived the signal"
        assert not kept.alive and kept.status == "dead"
        assert not kept.beating(), "and the daemon took its heartbeat away, so a reused pid cannot make it alive again"
    finally:
        left = Registry().find(record.session_id)
        if left is not None:
            process.Daemons().stop(left)


def test_a_start_whose_daemon_was_killed_after_its_first_write_is_a_failure_not_a_start(home):
    """The record a killed daemon leaves is dead and listed, so the last look of a start that ended must not take it for
    the start's own success: it used to be removed on the way out, and `_ours` found nothing."""

    class Gone:
        def exited(self) -> bool:
            return True

    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=2**22 + 17, status="starting"), token="mine"))

    assert process.Daemons()._await(Gone(), "mine", 5) is None


def test_a_record_with_no_heartbeat_reads_as_dead_even_while_its_pid_still_answers(home):
    """A zombie its parent has not reaped answers signal zero, so the pid alone cannot say a daemon has stopped."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, status="idle"))
    record.beat()
    found = Registry().find("01a1")
    assert found is not None and found.alive and record.beating()

    record.end_beat()

    gone = Registry().find("01a1")
    assert gone is not None and not gone.alive and gone.status == "dead"
    assert not record.beating()
    record.end_beat()  # taking it away twice is not an error


def test_a_kept_stop_of_a_process_that_was_already_gone_also_takes_the_heartbeat_away(home, monkeypatch):
    """All four ways out of a kept stop leave a record that reads dead by the heartbeat, not by the pid alone."""
    # the process vanished between the liveness check and the signal
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))  # this process's pid: alive
    record.beat()
    monkeypatch.setattr(process, "_signal", lambda pid, number: False)
    monkeypatch.setattr(process, "pid_runs", lambda pid: False)

    assert process.Daemons().stop(record, keep=True) == "was already gone; its record was kept"
    assert not record.beating()

    # the record was already dead when the stop came, with a fresh beat left behind by a pid that is not there
    other = Registry().record(home, "01a2", create=True)
    other.save(replace(state_for(home, pid=2**22 + 17), session_id="01a2"))
    other.beat()

    assert process.Daemons().stop(other, keep=True) == "was already gone; its record was kept"
    assert not other.beating()


async def test_a_daemon_that_is_stopping_takes_no_message_runs_no_turn_and_writes_no_state_that_would_beat_again(home):
    from zettcode.daemon.run import Daemon

    client = _Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    daemon.record.save(state_for(home))
    daemon.record.beat()
    daemon.record.end_beat()  # what a kept stop does as the daemon's last act
    daemon.stopping.set()

    receipt = daemon.take(IncomingMessage("peer", "peer", "late"))
    await daemon._answer(IncomingMessage("peer", "peer", "queued before the stop"))
    await daemon.mark("working")  # a task that was already running, saying so after the stop
    await daemon.mark("idle")

    assert not receipt.accepted and "stopping" in receipt.reason
    assert client.session.calls == [], "no turn ran while the client was being closed"
    assert not daemon.record.beating(), "and nothing put the heartbeat back"
    assert daemon.record.state is not None and daemon.record.state.status == "idle"


@pytest.mark.parametrize("shutdown", [False, True])
async def test_an_idle_mark_retry_preserves_new_work_or_shutdown(home, shutdown):
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="t"))
    await daemon.mark("starting")
    await daemon.mark("idle")
    with daemon.record.editing():
        old_mark = asyncio.create_task(daemon.mark("idle"))
        await asyncio.sleep(0)  # The mark could not take the lock and will retry.
        assert not old_mark.done()
    if shutdown:
        daemon.stopping.set()
        await daemon.mark("stopping")
        daemon.record.end_beat()
    else:
        daemon.inbox._start = lambda incoming: None
        assert daemon.take(message()).accepted
        await daemon.mark("working")
    expected = State.load(daemon.record.folder)
    await old_mark
    assert State.load(daemon.record.folder) == expected
    assert daemon.record.beating() is not shutdown
    if not shutdown:
        assert expected.work_started_at is not None


async def test_heartbeat_recovers_an_idle_mark_that_exhausted_its_retries(home):
    from broker_helpers import eventually
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="t"))
    await daemon.mark("starting")
    await daemon.mark("working")
    with daemon.record.editing():
        await daemon.mark("idle")
    assert State.load(daemon.record.folder).status == "working"
    beat = asyncio.create_task(daemon._beat())
    try:
        await eventually(lambda: State.load(daemon.record.folder).status == "idle")
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat


@pytest.mark.parametrize("broken", [False, True])
async def test_failed_start_rolls_back_without_masking_failure_or_overwriting_corruption(home, monkeypatch, broken):
    from zettcode.daemon import run

    client = _Client()
    daemon = run.Daemon(client, Options(workspace=home, token="new"))
    previous = state_for(home)
    daemon.record.save(previous)
    descriptor = daemon.record.folder / "state.json"
    failure = RuntimeError("original broker failure")

    async def join(*args, **kwargs):
        if broken:
            descriptor.write_text("corrupted descriptor", encoding="utf-8")
        raise failure

    monkeypatch.setattr(run, "_stop_on_signals", lambda stopping: None)
    monkeypatch.setattr(client, "join_sessions", join, raising=False)
    updated = replace(previous, name="Updated after the reader's snapshot", title="New title")
    updated.save(daemon.record.folder)
    with pytest.raises(RuntimeError) as stopped:
        await daemon.serve()
    assert stopped.value is failure
    if broken:
        assert descriptor.read_text(encoding="utf-8") == "corrupted descriptor"
    else:
        assert not daemon.record.beating()
        assert State.load(daemon.record.folder) == updated


async def test_only_the_stop_that_this_process_was_sent_decides_that_its_record_stays(home):
    from zettcode.daemon.run import Daemon

    class Client(_Client):
        usage = type("Usage", (), {"input_tokens": 0, "output_tokens": 0, "context_tokens": 0})()

    daemon = Daemon(Client(), Options(workspace=home, token="t"))

    # a daemon started again on a kept record finds the old stopping state and its field in the folder
    daemon.record.save(replace(state_for(home, pid=2**22 + 17, status="stopping"), keep=True))
    await daemon.mark("starting")
    assert daemon.record.state is not None and daemon.record.state.keep is False, "it does not inherit the field"

    # the same, when the system gave the stopped daemon's pid to this one: only the token tells the two starts apart
    daemon.record.save(replace(state_for(home, status="stopping"), keep=True, token="an earlier start"))
    daemon.stopping.set()
    await daemon.mark("stopping")
    assert daemon.record.state.token == "an earlier start", "a reused pid cannot authorize a write"

    # the stop this process was sent writes the field under its own pid and token, and the last write carries it
    daemon.record.save(replace(state_for(home, status="stopping"), keep=True))
    await daemon.mark("stopping")
    assert daemon.record.state is not None and daemon.record.state.keep is True


async def test_a_status_written_between_the_stop_and_its_signal_does_not_lose_the_kept_record(home):
    """A turn that was already marking `working` when the stop wrote `keep` writes its status over the stop's, keeping
    the field; the daemon's own last write used to read `working`, not `stopping`, and put the field back to False, so
    the record the reader asked to keep was removed and the stop said it had been."""
    from zettcode.daemon.run import Daemon

    class Client(_Client):
        usage = type("Usage", (), {"input_tokens": 0, "output_tokens": 0, "context_tokens": 0})()

    daemon = Daemon(Client(), Options(workspace=home, token="t"))
    daemon.record.save(replace(state_for(home, status="idle"), keep=False))
    # what `Daemons.stop` writes before it signals
    daemon.record.change(lambda current: replace(current, status="stopping", keep=True))
    await daemon.mark("working")  # a turn that was already starting, writing over the stop's status
    assert daemon.record.state is not None and daemon.record.state.keep is True, "this write carries the field"
    daemon.stopping.set()

    await daemon.mark("stopping")  # the daemon's last write

    assert daemon.record.state is not None and daemon.record.state.keep is True
    assert daemon._asked_to_remove(daemon.record.state) is False, (
        "so the daemon leaves the record it was asked to leave"
    )


async def test_a_kill_that_asks_for_removal_is_the_only_stop_that_makes_the_daemon_remove_its_own_record(home):
    """The ask is a field the stop writes before it signals, and the daemon's own later writes carry it. A signal nobody
    wrote an ask for (a reboot, Ctrl-C) leaves the record: a daemon set up on purpose must still be listed afterwards."""
    from zettcode.daemon.run import Daemon

    class Client(_Client):
        usage = type("Usage", (), {"input_tokens": 0, "output_tokens": 0, "context_tokens": 0})()

    daemon = Daemon(Client(), Options(workspace=home, token="t"))
    daemon.record.save(replace(state_for(home, status="idle")))
    assert daemon._asked_to_remove(daemon.record.state) is False, "no ask: the record stays"

    daemon.record.change(lambda current: replace(current, status="stopping", remove=True))  # what `kill` writes
    await daemon.mark("working")  # a turn that was already starting, writing over the stop's status
    daemon.stopping.set()
    await daemon.mark("stopping")  # the daemon's last write

    assert daemon.record.state is not None and daemon.record.state.remove is True
    assert daemon._asked_to_remove(daemon.record.state) is True


async def test_a_start_whose_first_state_write_missed_the_lock_does_not_inherit_an_old_keep(home):
    """The asks are read from the file without the guard `mark` has: a start that never got its own state written
    would find an earlier start's `keep` or `remove` there and act on it as if it were its own stop's."""
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="a new start"))
    daemon.record.save(replace(state_for(home, pid=2**22 + 17, status="stopping"), keep=True, token="an earlier start"))
    assert daemon._asked_to_keep(daemon.record.state) is False, "an earlier start's keep is not this one's"

    daemon.record.save(
        replace(state_for(home, pid=os.getpid(), status="stopping"), remove=True, token="an earlier start")
    )

    assert daemon._asked_to_remove(daemon.record.state) is False, "an earlier start's ask is not this one's"


@pytest.mark.parametrize("ask", ["keep", "remove"])
async def test_an_ask_is_this_processs_only_when_both_its_token_and_its_pid_say_so(home, ask):
    """Each half of the guard on its own: the token alone is not enough (an earlier start's field, written by a process
    the system gave this one's pid), and neither is the pid (the same pid in the state of an earlier start)."""
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="mine"))
    decide = daemon._asked_to_keep if ask == "keep" else daemon._asked_to_remove

    def written(*, token: str, pid: int) -> State:
        return replace(state_for(home, pid=pid, status="stopping"), token=token, **{ask: True})

    assert decide(written(token="mine", pid=os.getpid())) is True, "both say so: the ask is this process's"
    assert decide(written(token="mine", pid=2**22 + 17)) is False, "a foreign pid: not this process's"
    assert decide(written(token="an earlier start", pid=os.getpid())) is False, "a foreign token: not this start's"
    assert decide(None) is False


class _OpeningClient:
    """The slice of a client `serve` uses to open a session: whether another process holds it is the one variable."""

    def __init__(self, locked: bool) -> None:
        self.session = type("Session", (), {"locked": locked, "id": "01a1"})()
        self.sessions = self
        self.opened: list[str] = []

    async def __aenter__(self) -> _OpeningClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def open(self, session_id: str) -> None:
        self.opened.append(session_id)


async def test_a_daemon_asked_to_resume_a_session_another_process_holds_refuses_instead_of_running_read_only(
    home, monkeypatch, capsys
):
    """`sessions.open` does not refuse a held session, it selects it to be read; a daemon would then sit idle in the
    list while every turn failed at its first write, and the page that started it said "started"."""
    from zettcode.daemon import run

    held = _OpeningClient(locked=True)
    monkeypatch.setattr(run, "_client", lambda options: held)
    served: list[bool] = []

    async def never(self) -> int:
        served.append(True)
        return run.EXIT_OK

    monkeypatch.setattr(run.Daemon, "serve", never)

    status = await run.serve(Options(workspace=home, token="t", session="01a1"))

    assert status == run.EXIT_UNUSABLE and held.opened == ["01a1"] and served == []
    assert "open in another ZettCode process" in capsys.readouterr().err


async def test_a_daemon_asked_to_resume_a_free_session_serves_it(home, monkeypatch):
    from zettcode.daemon import run

    free = _OpeningClient(locked=False)
    monkeypatch.setattr(run, "_client", lambda options: free)
    served: list[bool] = []

    async def serving(self) -> int:
        served.append(True)
        return run.EXIT_OK

    monkeypatch.setattr(run.Daemon, "serve", serving)

    assert await run.serve(Options(workspace=home, token="t", session="01a1")) == run.EXIT_OK
    assert served == [True]


def test_a_daemon_that_cannot_start_says_why_and_leaves_no_record(home, monkeypatch, tmp_path):
    broken = tmp_path / "broken.toml"
    broken.write_text("[[models]]\nmodel = 3\n", encoding="utf-8")
    monkeypatch.setenv("ZETTCODE_CONFIG", str(broken))

    with pytest.raises(process.SpawnFailed) as raised:
        process.Daemons().start(home)

    assert "zettcode daemon:" in str(raised.value)
    assert Registry().all() == (), "a start that failed leaves nothing to clean up"


def test_kill_reports_a_session_no_daemon_has(home, capsys):
    assert daemon_program(["kill", "nope"]) == 1
    assert "no daemon with that session" in capsys.readouterr().out


def test_list_says_so_when_nothing_runs(home, capsys):
    assert daemon_program(["list"]) == 0
    assert "No daemons" in capsys.readouterr().out


def test_a_daemon_runs_at_the_shell_level_it_was_started_with(home, monkeypatch):
    """The level is a choice: `full` unless the daemon was told otherwise."""
    seen: list[dict[str, object]] = []

    class Recorder:
        def __init__(self, workspace, **settings):
            seen.append({"workspace": workspace, **settings})

    monkeypatch.setattr("zettcode.sdk.client.Client", Recorder)

    _client(Options(workspace=home, token="t"))
    _client(Options(workspace=home, token="t", permission="safe"))
    _client(Options(workspace=home, token="t", permission="ask", system_prompt="You are a reviewer."))

    assert [entry["permission"] for entry in seen] == ["full", "safe", "ask"]
    assert all(entry["sessions_enabled"] is True for entry in seen), "being messaged is what a daemon is for"
    assert all(entry["ask_user_enabled"] is True for entry in seen), "daemon questions can reach the terminal inbox"
    assert [entry.get("system_prompt") for entry in seen] == [None, None, "You are a reviewer."], (
        "the role reaches the request head, and no role stays no role"
    )


def test_native_ask_survives_spawn_and_resume_without_an_explicit_level(home, monkeypatch, capsys):
    from zettcode.daemon import run

    entry = Registry().record(home, "01a1", create=True)
    seen = []

    async def serve(options):
        seen.append((options.session, options.permission))
        entry.save(replace(state_for(home, pid=0), permission=options.permission))
        return 0

    def child(argv, workspace, log, *, env):
        assert daemon_program(argv[3:]) == 0
        return object()

    monkeypatch.setattr(run, "serve", serve)
    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(process.Daemons, "_await", lambda *_: entry)
    spawn = ["spawn", "-w", str(home), "--json"]
    assert daemon_program([*spawn, "--permission", "ask"]) == 0
    assert json.loads(capsys.readouterr().out)["permission"] == "ask"
    assert daemon_program([*spawn, "--resume", "01a1"]) == 0
    assert json.loads(capsys.readouterr().out)["permission"] == "ask"
    assert daemon_program([*spawn, "--resume", "01a1", "--permission", "deny"]) == 0
    assert seen == [(None, "ask"), ("01a1", "ask"), ("01a1", "deny")]


def test_daemon_worker_cannot_default_a_resume_to_full(home, monkeypatch):
    from zettcode.daemon import run

    monkeypatch.setattr(run, "serve", lambda *_: pytest.fail("started without a resolved permission"))
    with pytest.raises(SystemExit) as raised:
        daemon_program(["run", "--token", "t", "--workspace", str(home), "--session", " 01a1 "])
    assert raised.value.code == 2


def test_a_start_at_a_level_nobody_can_give_is_refused_before_a_process_is_made(home):
    with pytest.raises(process.SpawnFailed, match="one of deny, ask, safe, full"):
        process.Daemons().start(home, permission="invalid")

    assert Registry().all() == ()


def test_a_start_in_a_directory_that_is_not_there_says_so_rather_than_raising(home, tmp_path):
    """Popen's own refusal for a missing cwd is a FileNotFoundError, which says nothing about the argument."""
    missing = tmp_path / "nowhere"

    with pytest.raises(process.SpawnFailed) as raised:
        process.Daemons().start(missing)

    assert "is not a directory" in str(raised.value)
    assert Registry().all() == ()


@pytest.mark.parametrize("flag, expected", [((), None), (("--compact", "99.99999%"), 99.99999)])
def test_daemon_compact_round_trips_from_spawn_to_run(home, monkeypatch, capsys, flag, expected):
    from zettcode.daemon import run

    expected_session = None

    def child(argv, workspace, log, *, env):
        assert ("--compact" in argv) == (expected is not None)
        assert daemon_program(argv[3:]) == 0
        return object()

    def await_child(self, child, token, timeout):
        entry = Registry().record(home, "01compact", create=True)
        entry.save(state_for(home))
        return entry

    async def serve(options):
        assert options.compact_percent == expected
        assert options.session == expected_session
        return 0

    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(process.Daemons, "_await", await_child)
    monkeypatch.setattr(run, "serve", serve)
    assert daemon_program(["spawn", "-w", str(home), *flag]) == 0
    output = capsys.readouterr().out
    compact_lines = [line.split() for line in output.splitlines() if line.startswith("compact ")]
    if expected is None:
        assert not compact_lines
    else:
        assert compact_lines == [["compact", "99.99999%"]]
        expected = None
        expected_session = "01compact"
        assert daemon_program(["spawn", "-w", str(home), "--resume", expected_session]) == 0


@pytest.mark.parametrize(
    "harness, flags, permission, collaboration_mode, legacy",
    [
        ("claude-code", [], "auto", "default", False),
        ("claude-code", ["--permission", "deny"], "deny", "default", False),
        ("codex", [], "workspace-write", "default", False),
        ("codex", ["--collaboration-mode", "plan"], "workspace-write", "plan", False),
        ("codex", ["--permission", "read-only"], "read-only", "default", False),
        ("codex", ["--permission", "read-only"], "read-only", "default", True),
        ("codex", ["--permission", "workspace-write"], "workspace-write", "default", False),
        (
            "codex",
            ["--permission", "workspace-write", "--collaboration-mode", "plan"],
            "workspace-write",
            "plan",
            False,
        ),
    ],
)
def test_external_spawn_and_resume_keep_the_harness_and_mode(
    home, monkeypatch, capsys, harness, flags, permission, collaboration_mode, legacy
):
    from uuid import uuid4

    if harness == "codex" and os.name == "nt":
        pytest.skip("Codex daemon process cleanup is not supported on Windows")

    from zettcode.daemon import run
    from zettcode.engine.plugins.cli import CliOption

    session = str(uuid4())
    seen = []

    def child(argv, workspace, log, *, env):
        assert daemon_program(argv[3:]) == 0
        return object()

    async def serve(options):
        seen.append(options)
        record = Registry().record(home, session, create=True)
        title = options.title if options.session is None else record.state.title
        record.save(
            replace(
                state_for(home, pid=0),
                session_id=session,
                harness=options.harness,
                permission=options.permission,
                collaboration_mode=options.collaboration_mode,
                name=options.name,
                title=title,
            )
        )
        return 0

    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(process.Daemons, "_await", lambda *_: Registry().find(session))
    monkeypatch.setattr(run, "serve", serve)
    monkeypatch.setattr(
        "zettcode.engine.plugins.cli.load_cached_options",
        lambda **_: (("origin", CliOption(("--target",), "target", default="local")),),
    )
    spawn = ["spawn", "-w", str(home), "--json"]
    assert daemon_program([*spawn, "--harness", harness, *flags, "--name", "Review", "--title", "Parser"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["harness"] == harness
    assert started["collaboration_mode"] == collaboration_mode
    assert started["permission"] == permission
    if legacy:
        old_path = Registry().find(session).folder / "state.json"
        old = json.loads(old_path.read_text())
        del old["collaboration_mode"], old["permission"]
        old_path.write_text(json.dumps(old))
    assert daemon_program([*spawn, "--resume", session]) == 0
    assert [options.session for options in seen] == [None, session]
    assert [options.title for options in seen] == ["Parser", None], "the owner inherits the title at claim"
    assert json.loads(capsys.readouterr().out)["title"] == "Parser"
    for options in seen:
        assert options.harness == harness and options.permission == permission
        assert options.collaboration_mode == collaboration_mode
        assert options.name == "Review"
        assert options.effort is None and not options.plugin_arguments

    assert daemon_program([*spawn, "--resume", session, "--harness", "zettcode"]) == 1
    assert "cannot resume" in capsys.readouterr().err
    assert daemon_program([*spawn, "--harness", harness, "--target", "local"]) == 1
    assert "plugin arguments" in capsys.readouterr().err
    if harness == "codex":
        for mode in ("deny", "auto"):
            assert daemon_program([*spawn, "--harness", harness, "--permission", mode]) == 1
            assert "only support --permission read-only" in capsys.readouterr().err
        assert len(seen) == 2
    assert daemon_program(["list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)[0]
    assert listed["harness"] == harness
    assert listed["collaboration_mode"] == collaboration_mode
    assert listed["permission"] == permission
    if harness == "codex":
        assert daemon_program(["update", session, "--permission", "full"]) == 1
        assert "cannot change permission through update" in capsys.readouterr().err
        assert daemon_program([*spawn, "--resume", session, "--collaboration-mode", "default"]) == 0
        reset = json.loads(capsys.readouterr().out)
        assert reset["collaboration_mode"] == "default" and reset["permission"] == permission


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"permission": "read-only"}, "--permission deny"),
        ({"permission": "workspace-write"}, "--permission deny"),
        ({"collaboration_mode": "plan"}, "--collaboration-mode"),
        ({"collaboration_mode": "default"}, "--collaboration-mode"),
        ({"effort": "bad token"}, "--effort"),
        ({"compact_percent": 80}, "--compact"),
        ({"plugin_state": {"example": {"value": 1}}}, "plugin"),
        ({"resume": "01a1"}, "cannot resume a zettcode daemon"),
        ({"resume": "unrecorded"}, "requires a saved Claude Code daemon"),
    ],
)
def test_claude_rejects_unsupported_spawn_options_before_launch(home, monkeypatch, options, reason):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=0))
    monkeypatch.setattr(process, "_Child", lambda *a, **k: pytest.fail("launched an invalid daemon"))

    with pytest.raises(process.SpawnFailed, match=reason):
        process.Daemons().start(home, harness="claude-code", **options)


async def test_claude_run_dispatches_before_constructing_a_zettcode_client(home, monkeypatch):
    from zettcode.daemon import external, run

    options = Options(workspace=home, token="t", harness="claude-code", permission="deny")

    async def serve_external(got, harness):
        assert got is options and harness.id == options.harness
        return 42

    monkeypatch.setattr(external, "serve_external", serve_external)
    monkeypatch.setattr(run, "_client", lambda _: pytest.fail("constructed a ZettCode client"))
    assert await run.serve(replace(options, parent_session_id="invalid parent")) == run.EXIT_UNUSABLE
    assert await run.serve(replace(options, permission="workspace-write")) == run.EXIT_UNUSABLE
    assert await run.serve(options) == 42


async def test_missing_external_dependency_is_reported_as_a_start_error(home, monkeypatch, capsys):
    from zettcode.daemon import run
    from zettcode.sdk.harnesses import external_backends

    def unavailable():
        raise ModuleNotFoundError("No module named 'claude_agent_sdk'")

    from zettcode.sdk import harnesses

    backends = dict(external_backends())
    backends["claude-code"] = replace(backends["claude-code"], factory=unavailable)
    monkeypatch.setattr(harnesses, "external_backends", lambda: backends)
    options = Options(workspace=home, token="t", harness="claude-code", permission="deny")
    assert await run.serve(options) == run.EXIT_UNUSABLE
    assert "Claude Code adapter could not load: No module named 'claude_agent_sdk'" in capsys.readouterr().err


def test_claude_record_update_and_delete_do_not_touch_zettcode_storage(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=0), harness="claude-code", permission="deny"))
    folder = _stored_session(home, "01a1")
    daemons = process.Daemons()

    with pytest.raises(process.UpdateFailed, match="--model or --effort"):
        daemons.update(record, model="other")
    with pytest.raises(process.UpdateFailed, match="--permission deny or auto"):
        daemons.update(record, permission="full")
    changed = daemons.update(record, name=" reviewer ", title=" Review the parser ")
    assert changed.state.name == "reviewer" and changed.state.title == "Review the parser"
    assert daemons.delete(changed) == "its record was removed"
    assert folder.exists() and Registry().find("01a1") is None


def test_updating_permission_for_an_external_adapter_without_auto_fails_cleanly(home, monkeypatch):
    from zettcode.harness import Capabilities
    from zettcode.sdk import harnesses

    original = harnesses.external_backends()["agy"]
    descriptor = replace(original.descriptor, capabilities=Capabilities(resume=True, select_model=True))
    monkeypatch.setattr(process, "external_backends", lambda: {"agy": replace(original, descriptor=descriptor)})
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=0), harness="agy", permission="auto"))
    record.beat()

    with pytest.raises(process.UpdateFailed, match="do not support changing permission"):
        process.Daemons().update(record, permission="deny")


@pytest.mark.parametrize("harness", ["claude-code", "another-external-harness"])
def test_live_title_refuses_external_harnesses_without_changing_the_record(home, harness):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), harness=harness, title="Original", permission="deny"))
    record.beat()
    running = Record(record.folder)
    with pytest.raises(process.UpdateFailed, match="do not support live title updates"):
        process.Daemons().update(running, title="Pretend rename")
    assert State.load(record.folder) == running.state


def test_daemon_start_rejects_an_invalid_compact_percentage(home):
    with pytest.raises(process.SpawnFailed, match="--compact"):
        process.Daemons().start(home, compact_percent=0)
    assert Registry().all() == ()


@pytest.mark.parametrize("value", ["0", "101", "nan", "inf", "abc"])
def test_daemon_rejects_an_invalid_compact_percentage(value):
    with pytest.raises(SystemExit) as raised:
        daemon_program(["spawn", "--compact", value])
    assert raised.value.code == 2


@pytest.mark.parametrize("override", [None, 45.5])
async def test_daemon_compaction_override_is_process_local_and_follows_model_switches(home, override):
    from zettcode.daemon.run import Daemon
    from zettcode.engine.service_contracts import CONTEXT_PAGE, ContextPageService
    from zettcode.sdk.daemons import list_daemons
    from zettcode.sdk.errors import ConfigurationError

    config = home.parent / "config.toml"
    text = (
        MODEL + "context_window = 10000\ncompact_percent = 60\n"
        '\n[[models]]\nmodel = "other"\ntoken = "t"\ncontext_window = 20000\ncompact_percent = 70\n'
    )
    config.write_text(text, encoding="utf-8")

    async with _client(Options(workspace=home, token="t", compact_percent=override)) as client:
        daemon = Daemon(client, Options(workspace=home, token="t"))
        policy = client._agent.runtime.compaction
        assert policy.max_tokens == (6000 if override is None else 4550)
        await daemon.mark("starting")
        [info] = list_daemons()
        assert (info.context_window, info.compaction_max_tokens) == (10_000, policy.max_tokens)
        assert info.context_tokens is None, "the policy is known before a request reports usage"

        daemon.record.change(lambda state: replace(state, requested_model="other"))
        await daemon._apply_requests()
        assert policy.max_tokens == (14000 if override is None else 9100)
        [info] = list_daemons()
        assert (info.model, info.context_window, info.compaction_max_tokens) == ("other", 20_000, policy.max_tokens)
        assert policy.keep_recent_tokens == (3500 if override is None else 2275)
        assert client.model.compact_percent == (70 if override is None else override)
        assert next(model for model in client.models if model.active) == client.model
        context = await client.service(CONTEXT_PAGE, ContextPageService).snapshot(client.session.id)
        assert context.compaction_max_tokens == client.model.compaction_max_tokens == policy.max_tokens
        if override is not None:
            with pytest.raises(ConfigurationError, match="compaction override"):
                client.use_compact_percent(50)
    assert config.read_text(encoding="utf-8") == text


async def test_failed_provider_switch_keeps_the_daemons_window_and_threshold_together(home, monkeypatch):
    from zettcode.daemon.run import Daemon
    from zettcode.engine import core
    from zettcode.sdk.daemons import list_daemons

    config = home.parent / "config.toml"
    config.write_text(
        MODEL + "context_window = 200000\ncompact_percent = 80\n"
        '\n[[models]]\nmodel = "other"\ntoken = "t"\ncontext_window = 20000\n',
        encoding="utf-8",
    )
    async with _client(Options(workspace=home, token="t")) as client:
        runtime = client._agent.runtime
        await runtime.start()
        daemon = Daemon(client, Options(workspace=home, token="t"))
        await daemon.mark("starting")
        [before] = list_daemons()

        def refuse(selected):
            raise ValueError("provider construction failed")

        monkeypatch.setattr(core, "_build_provider", refuse)
        daemon.record.change(lambda state: replace(state, requested_model="other"))
        await daemon._apply_requests()
        [after] = list_daemons()
        assert after.requested_error == "ConfigurationError: provider construction failed. Configured: fake, other"
        assert (after.model, after.context_window, after.compaction_max_tokens) == (before.model, 200_000, 160_000)
        assert client.model.name == before.model and runtime.compaction.max_tokens == 160_000


def test_a_title_given_at_the_start_is_put_on_the_command_line(home):
    """`spawn --title` reaches the process that names the session, without the parent knowing how it does it."""
    from zettcode.daemon.process import Daemons, _options

    argv = Daemons()._command(_options(home, "t", None, None, None, None, "Fix the parser", "safe"))

    assert argv[argv.index("--title") + 1] == "Fix the parser"


def test_the_label_of_a_daemon_can_be_changed_while_it_runs(home):
    """The label is the daemon's own, not the session's, so a reader may relabel it without stopping it."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()

    updated = process.Daemons().update(record, name="now a reviewer")

    assert updated.state is not None
    assert updated.state.name == "now a reviewer"
    assert updated.state.status == "idle", "nothing else the daemon said is touched"


def test_live_title_is_refused_when_a_daemon_does_not_support_it(home):
    """Older daemons do not advertise the title handler; never try writing their session directly."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed) as raised:
        process.Daemons().update(running, title="Taken over")

    assert "does not support live title updates; stop it first" in str(raised.value)
    assert running.state is not None and running.state.title is None


def test_a_stopped_daemons_session_can_be_named(home, tmp_path, monkeypatch):
    """With the process gone the session is free, and its title is written where `list` and `resume` read it."""
    import zettcode.engine.storage as storage

    named: list[tuple[str, str]] = []

    class Store:
        def __init__(self, *, workspace: str) -> None:
            self.workspace = workspace

        def session_dir(self, session_id: str) -> Path:
            return tmp_path / session_id

        async def set_title(self, session_id: str, title: str) -> None:
            named.append((session_id, title))

    monkeypatch.setattr(storage, "SessionStore", Store)
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=2**22 + 17), name="reviewer"))
    record.beat()

    updated = process.Daemons().update(record, title="Fix the parser")

    assert named == [("01a1", "Fix the parser")]
    assert updated.state is not None and updated.state.title == "Fix the parser"
    assert updated.state.name == "reviewer", "naming a session does not clear the daemon's own label"


def test_updating_nothing_leaves_the_record_as_it_was(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), name="reviewer", title="Old title"))

    same = process.Daemons().update(record)

    assert same.state is not None
    assert (same.state.name, same.state.title) == ("reviewer", "Old title")


def test_a_blank_title_still_writes_the_label_it_was_given_with(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=2**22 + 17))
    record.beat()

    with pytest.raises(process.UpdateFailed, match="other changes were written"):
        process.Daemons().update(record, title="   ", name="reader")

    assert record.state is not None and record.state.name == "reader"


def test_a_blank_title_is_refused_before_anything_is_written(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=2**22 + 17))
    record.beat()

    with pytest.raises(process.UpdateFailed) as raised:
        process.Daemons().update(record, title="   ")

    assert "at least one character" in str(raised.value)
    assert record.state is not None and record.state.title is None


def test_update_says_what_it_changed_and_refuses_a_record_with_nothing_in_it(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))

    assert daemon_program(["update", "01a1", "--name", "reader"]) == 0
    shown = capsys.readouterr().out
    assert "01a1" in shown and "reader" in shown

    assert daemon_program(["update", "01a1"]) == 2
    assert "nothing to change" in capsys.readouterr().err
    assert daemon_program(["update", "nope", "--name", "x"]) == 1
    assert "no daemon with that session" in capsys.readouterr().err


def test_a_daemon_names_its_own_session_and_keeps_a_label_a_reader_put_there(home):
    """After its first answer a daemon asks for a title; the record follows the session, and a reader's label stays."""
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Session:
        id = "01a1"
        title: str | None = None
        asked = 0

        async def name_it(self) -> str | None:
            self.asked += 1
            self.title = "Fix the parser"
            return self.title

    usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)
    model = SimpleNamespace(name="fast", context_window=200_000)
    client = SimpleNamespace(
        session=Session(), model=model, effort="medium", usage=usage, _export_daemon_state=lambda: {}
    )
    daemon = Daemon(client, Options(workspace=home, token="t", name="spawned"))
    asyncio.run(daemon.mark("starting"))
    asyncio.run(daemon.mark("idle"))
    assert daemon.record.state is not None and daemon.record.state.name == "spawned"

    process.Daemons().update(daemon.record, name="reader")
    asyncio.run(daemon.mark("idle"))
    asyncio.run(daemon._name_it())
    asyncio.run(daemon._name_it())
    asyncio.run(daemon.mark("idle"))

    state = daemon.record.state
    assert state is not None
    assert client.session.asked == 1, "a session that has a title is not named again"
    assert state.title == "Fix the parser", "the title is the session's, and the record follows it"
    assert state.name == "reader", "the label is the daemon's, and a reader's lasts"


def test_list_says_how_much_a_daemon_has_spent_and_how_full_its_context_is(home, capsys):
    """The counters are what a reader checks when a daemon is working: how full it is, and what it has cost."""
    record = Registry().record(home, "01a1", create=True)
    record.save(
        replace(
            state_for(home),
            input_tokens=12_345,
            output_tokens=678,
            context_tokens=34_000,
            context_window=200_000,
        )
    )
    record.beat()

    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out

    assert "context" in shown and "34k of 200k · 17%" in shown
    assert "input" in shown and "12.3k" in shown
    assert "output" in shown and "678" in shown


def test_a_record_from_before_the_counters_were_kept_says_nothing_rather_than_zero(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()

    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out

    cells = [line.split() for line in shown.splitlines()]
    values = [row[-1] for row in cells if row[:1] in (["context"], ["input"], ["output"])]
    assert values == ["-", "-", "-"], "a daemon that never counted anything is not a daemon that spent nothing"


def test_a_token_count_never_rounds_up_into_the_next_unit():
    from zettcode.daemon.cli import _tokens_cell

    assert _tokens_cell(999) == "999"
    assert _tokens_cell(1_000) == "1k"
    assert _tokens_cell(999_949) == "999.9k"
    assert _tokens_cell(999_950) == "1M", "rounded, this is a million tokens, not a thousand k"
    assert _tokens_cell(1_200_000) == "1.2M"


def test_a_label_is_written_even_when_the_running_daemon_refuses_its_title(home):
    """The two are allowed differently: the label may change now, the title may not, and the error says which landed."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed, match="other changes were written"):
        process.Daemons().update(running, title="Taken over", name="reader")

    assert running.state is not None
    assert running.state.name == "reader" and running.state.title is None


def test_naming_a_session_another_process_holds_is_refused_and_nothing_is_written(home, tmp_path, monkeypatch):
    """The lock is the authority: a session a terminal resumed is not ours to name, however the record looks."""
    import zettcode.engine.storage as storage
    from zettcode.filelock import SingletonLock

    named: list[str] = []

    class Store:
        def __init__(self, *, workspace: str) -> None:
            self.workspace = workspace

        def session_dir(self, session_id: str) -> Path:
            return tmp_path / session_id

        async def set_title(self, session_id: str, title: str) -> None:
            named.append(title)

    monkeypatch.setattr(storage, "SessionStore", Store)
    holder = SingletonLock(tmp_path / "01a1" / "session.lock")
    assert holder.acquire()
    try:
        record = Registry().record(home, "01a1", create=True)
        record.save(state_for(home, pid=2**22 + 17))
        record.beat()
        stopped = Registry().find("01a1")
        assert stopped is not None and not stopped.alive

        with pytest.raises(process.UpdateFailed, match="open in another process"):
            process.Daemons().update(stopped, title="New")
    finally:
        holder.release()

    assert named == []


def test_a_start_with_a_blank_title_is_refused_before_anything_runs(home):
    with pytest.raises(process.SpawnFailed, match="at least one character"):
        process.Daemons().start(home, title="   ")

    assert Registry().all() == ()


def test_a_context_at_or_past_its_window_is_shown_as_a_count_not_a_share(home, capsys):
    """A billed count at or past the window is not a share of it; the shell refuses such a figure too."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), context_tokens=240_000, context_window=200_000))
    record.beat()

    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out

    assert "240k" in shown and "120%" not in shown


def test_a_running_daemon_can_be_moved_to_another_model_and_effort(home):
    """The request is written into the record; the daemon puts it in force before its next turn."""
    from zettcode.sdk import list_models

    offered = list_models()
    assert offered, "the fixture config lists one model"
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    updated = process.Daemons().update(running, model=offered[0].name, effort=offered[0].efforts[0])

    assert updated.state is not None
    assert updated.state.requested_model == offered[0].name
    assert updated.state.requested_effort == offered[0].efforts[0]


def test_a_model_this_machine_does_not_have_is_refused_and_nothing_is_written(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed, match="No model called"):
        process.Daemons().update(running, model="not-configured")

    assert running.state is not None and running.state.requested_model is None


def test_a_daemon_that_is_gone_cannot_be_moved_to_another_model(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=2**22 + 17))
    record.beat()

    with pytest.raises(process.UpdateFailed, match="not running"):
        process.Daemons().update(record, model="fake")


def test_the_daemon_puts_a_requested_model_and_effort_in_force_and_clears_the_request(home):
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Client:
        def __init__(self) -> None:
            self.session = SimpleNamespace(id="01a1", title=None)
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)
            self.calls: list[tuple[str, str]] = []

        def use_model(self, name: str) -> None:
            self.calls.append(("model", name))
            self.model = SimpleNamespace(name=name, context_window=200_000)

        def use_effort(self, name: str) -> None:
            self.calls.append(("effort", name))
            self.effort = name

    client = Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    daemon.record.save(replace(state_for(home), requested_model="other", requested_effort="high"))

    asyncio.run(daemon._apply_requests())

    assert client.calls == [("model", "other"), ("effort", "high")]
    assert daemon.record.state is not None
    assert daemon.record.state.requested_model is None and daemon.record.state.requested_effort is None
    assert daemon.record.state.model == "other", "the record shows what it now runs on, not only at the next turn"


def test_a_request_that_cannot_be_applied_is_cleared_but_its_reason_is_kept(home):
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Client:
        def __init__(self) -> None:
            self.session = SimpleNamespace(id="01a1", title=None)
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)

        def use_model(self, name: str) -> None:
            raise ValueError(f"No model called {name!r}")

        def use_effort(self, name: str) -> None:
            self.effort = name

    daemon = Daemon(Client(), Options(workspace=home, token="t"))
    daemon.record.save(replace(state_for(home), requested_model="gone"))

    asyncio.run(daemon._apply_requests())

    assert daemon.record.state is not None
    assert daemon.record.state.requested_model is None, "a name that cannot work is not tried at every turn"
    assert daemon.record.state.requested_error is not None
    assert "No model called" in daemon.record.state.requested_error


def test_a_request_replaced_while_it_is_applied_is_kept(home):
    """The daemon clears the request it applied by value, so a reader's newer request is not lost."""
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Client:
        def __init__(self) -> None:
            self.session = SimpleNamespace(id="01a1", title=None)
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)
            self.daemon: Daemon | None = None

        def use_model(self, name: str) -> None:
            assert self.daemon is not None
            self.daemon.record.change(lambda current: replace(current, requested_model="newer"), wait=0)

        def use_effort(self, name: str) -> None:
            self.effort = name

    client = Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    client.daemon = daemon
    daemon.record.save(replace(state_for(home), requested_model="first"))

    asyncio.run(daemon._apply_requests())

    assert daemon.record.state is not None
    assert daemon.record.state.model == "fake"
    assert daemon.record.state.requested_model == "newer", "the request written during the change is next"


def test_a_level_the_model_does_not_take_is_refused(home):
    import os

    config = Path(os.environ["ZETTCODE_CONFIG"])
    config.write_text('[[models]]\nmodel = "fake"\ntoken = "t"\nreasoning_efforts = ["low"]\n', encoding="utf-8")
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), model="fake"))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed, match="takes low"):
        process.Daemons().update(running, effort="high")


def test_an_effort_cannot_be_checked_when_the_daemons_model_is_not_configured(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), model="a model this file lost"))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed, match="not in this configuration"):
        process.Daemons().update(running, effort="low")


def test_an_effort_is_checked_against_the_model_already_requested(home):
    import os

    config = Path(os.environ["ZETTCODE_CONFIG"])
    config.write_text(
        '[[models]]\nmodel = "fake"\ntoken = "t"\nreasoning_efforts = ["low", "high"]\n\n'
        '[[models]]\nmodel = "other"\ntoken = "t"\nreasoning_efforts = ["low"]\n',
        encoding="utf-8",
    )
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), model="fake"))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    process.Daemons().update(running, model="other")

    with pytest.raises(process.UpdateFailed, match="other takes low"):
        process.Daemons().update(running, effort="high")


def test_a_model_is_checked_against_the_level_already_requested(home):
    import os

    config = Path(os.environ["ZETTCODE_CONFIG"])
    config.write_text(
        '[[models]]\nmodel = "fake"\ntoken = "t"\nreasoning_efforts = ["low", "high"]\n\n'
        '[[models]]\nmodel = "other"\ntoken = "t"\nreasoning_efforts = ["low"]\n',
        encoding="utf-8",
    )
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), model="fake"))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    process.Daemons().update(running, effort="high")

    with pytest.raises(process.UpdateFailed) as raised:
        process.Daemons().update(running, model="other")

    assert "other takes low" in str(raised.value)
    assert "already requested" in str(raised.value) and "set one it takes first" in str(raised.value)


def test_a_label_is_written_when_the_model_asked_for_is_refused(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), model="fake"))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None and running.alive

    with pytest.raises(process.UpdateFailed, match="other changes were written"):
        process.Daemons().update(running, name="reader", model="not-configured")

    assert running.state is not None and running.state.name == "reader"


def test_a_title_is_written_when_the_model_asked_for_is_refused(home, tmp_path, monkeypatch):
    import zettcode.engine.storage as storage

    class Store:
        def __init__(self, *, workspace: str) -> None:
            self.workspace = workspace

        def session_dir(self, session_id: str) -> Path:
            return tmp_path / session_id

        async def set_title(self, session_id: str, title: str) -> None:
            self.title = title

    monkeypatch.setattr(storage, "SessionStore", Store)
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=2**22 + 17), model="fake"))
    record.beat()
    stopped = Registry().find("01a1")
    assert stopped is not None and not stopped.alive

    with pytest.raises(process.UpdateFailed, match="other changes were written"):
        process.Daemons().update(stopped, title="Named anyway", model="not-configured")

    assert stopped.state is not None and stopped.state.title == "Named anyway"


def test_list_shows_a_pending_request_and_why_the_last_one_failed(home, capsys):
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Client:
        def _export_daemon_state(self):
            return {}

        def __init__(self) -> None:
            self.session = SimpleNamespace(id="01a1", title=None)
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)

    daemon = Daemon(Client(), Options(workspace=home, token="t"))
    daemon.record.save(replace(state_for(home), requested_model="next-model", requested_error="No model called 'gone'"))

    asyncio.run(daemon.mark("idle"))

    assert daemon.record.state is not None and daemon.record.state.requested_error == "No model called 'gone'"
    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out
    assert "next" in shown and "next-model" in shown
    assert "error" in shown and "No model called 'gone'" in shown


def test_update_asks_for_another_model_and_says_what_comes_next(home, capsys):
    from zettcode.sdk import list_models

    offered = list_models()
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()

    assert daemon_program(["update", "01a1", "--model", offered[0].name]) == 0
    shown = capsys.readouterr().out

    assert "next" in shown and offered[0].name in shown


def test_prompt_sends_the_text_through_the_broker(home, monkeypatch, capsys):
    """The command line is a sender like any other: the broker delivers, the daemon runs a turn, and no answer
    comes back here — the sender is a name, not a session, so the conversation is read with `resume`."""
    import httpx

    from zettcode.broker.files import Note
    from zettcode.broker.protocol import PROTOCOL_VERSION

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    monkeypatch.setattr("zettcode.broker.files.read_note", lambda directory: Note(1, 1234, "tok", PROTOCOL_VERSION))
    calls: list[tuple[str, dict[str, object]]] = []

    class Response:
        status_code = 200

        def json(self) -> dict[str, object]:
            return {"disposition": "started"}

    def post(url: str, **options: object) -> Response:
        calls.append((url, options))
        return Response()

    monkeypatch.setattr(httpx, "post", post)

    assert daemon_program(["prompt", "01a1", "review", "the", "diff"]) == 0

    assert calls[0][0] == "http://127.0.0.1:1234/messages"
    body = calls[0][1]["json"]
    assert isinstance(body, dict)
    assert body["to"] == "01a1" and body["text"] == "review the diff"
    assert body["via"] == "external" and body["from"] == {"name": "zettcode daemon prompt"}
    assert calls[0][1]["headers"] == {"Authorization": "Bearer tok"}
    assert calls[0][1]["timeout"] == 15.0, "past the broker's own ack wait, or a timeout reads as unreachable"
    assert calls[0][1]["trust_env"] is False, "the broker is on this machine; a proxy in the environment is not for it"
    assert "started" in capsys.readouterr().out


def test_prompt_refuses_a_broker_of_another_protocol(home, monkeypatch, capsys):
    from zettcode.broker.files import Note

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    monkeypatch.setattr("zettcode.broker.files.read_note", lambda directory: Note(1, 1234, "tok", 6))

    assert daemon_program(["prompt", "01a1", "hi"]) == 1
    assert "speaks protocol 6" in capsys.readouterr().err


def test_prompt_needs_a_session_that_is_a_daemon_and_some_text(home, monkeypatch, capsys):
    from zettcode.broker.files import Note
    from zettcode.broker.protocol import PROTOCOL_VERSION

    assert daemon_program(["prompt", "nope", "hi"]) == 1
    assert "no daemon with that session" in capsys.readouterr().err

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    monkeypatch.setattr("zettcode.broker.files.read_note", lambda directory: Note(1, 1234, "tok", PROTOCOL_VERSION))

    assert daemon_program(["prompt", "01a1", "  "]) == 2
    assert "needs some text" in capsys.readouterr().err


def test_prompt_says_why_the_broker_refused_it(home, monkeypatch, capsys):
    import httpx

    from zettcode.broker.files import Note
    from zettcode.broker.protocol import PROTOCOL_VERSION

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    monkeypatch.setattr("zettcode.broker.files.read_note", lambda directory: Note(1, 1234, "tok", PROTOCOL_VERSION))

    class Response:
        status_code = 409

        def json(self) -> dict[str, object]:
            return {"error": {"reason": "gone", "message": "@01a1 is no longer connected"}}

    monkeypatch.setattr(httpx, "post", lambda url, **options: Response())

    assert daemon_program(["prompt", "01a1", "hi"]) == 1
    assert "no longer connected" in capsys.readouterr().err


def test_prompt_without_a_broker_says_so(home, monkeypatch, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    monkeypatch.setattr("zettcode.broker.files.read_note", lambda directory: None)

    assert daemon_program(["prompt", "01a1", "hi"]) == 1
    assert "no session broker" in capsys.readouterr().err


def test_list_says_when_a_daemon_cannot_reach_the_broker(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), broker=False))
    record.beat()

    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out
    assert "broker" in shown and "offline" in shown

    assert daemon_program(["list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["broker"] is False


def test_a_change_in_reachability_is_recorded(home):
    import asyncio
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Client:
        def __init__(self) -> None:
            self.session = SimpleNamespace(id="01a1", title=None)
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)
            self.reachable = True

    client = Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    daemon.record.save(state_for(home))

    asyncio.run(daemon._note_connection())

    assert daemon.record.state is not None and daemon.record.state.broker is True

    client.reachable = False
    asyncio.run(daemon._note_connection())

    assert daemon.record.state is not None and daemon.record.state.broker is False


def test_log_prints_the_last_lines_a_daemon_wrote(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.log("first thing")
    record.log("second thing")

    assert daemon_program(["log", "01a1", "-n", "1"]) == 0
    shown = capsys.readouterr().out
    assert "second thing" in shown and "first thing" not in shown

    assert daemon_program(["log", "nope"]) == 1
    assert "no daemon with that session" in capsys.readouterr().err


def _daemon_with(
    home,
    outcomes,
    *,
    resumable: bool = True,
    resumable_raises: BaseException | None = None,
    delivers: bool = True,
):
    """A daemon whose session runs the given outcomes: an exception is raised, a string is the answer, ``None`` is
    a clean turn with no text."""
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon

    class Run:
        def __init__(self, outcome: BaseException | str | None) -> None:
            self.outcome = outcome
            self.result = SimpleNamespace(text=outcome) if isinstance(outcome, str) else None

        async def __aenter__(self):
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self

        async def __aexit__(self, *exc_info: object) -> bool:
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class Session:
        id = "01a1"
        title = None

        def __init__(self) -> None:
            self.outcomes = list(outcomes)
            self.relays = 0
            self.resumes = 0
            self.prompts = 0

        async def resumable(self):
            if resumable_raises is not None:
                raise resumable_raises
            return SimpleNamespace(description="continuing") if resumable else None

        def _next(self) -> Run:
            return Run(self.outcomes.pop(0))

        def relay(self, message, *, on_approval=None):
            self.relays += 1
            return self._next()

        def resume_stream(self, *, on_approval=None):
            self.resumes += 1
            return self._next()

        def prompt(self, text, images=(), *, on_approval=None, relay=None):
            self.prompts += 1
            return self._next()

    class Client:
        def __init__(self) -> None:
            self.session = Session()
            self.model = SimpleNamespace(name="fake", context_window=200_000)
            self.effort = "low"
            self.usage = SimpleNamespace(input_tokens=0, output_tokens=0, context_tokens=0)
            self.reachable = True
            self.sent: list[tuple[str, str]] = []

        @property
        def measured_context_tokens(self) -> int:
            return self.usage.context_tokens

        async def send_back(self, message, text: str):
            self.sent.append((message.sender_id, text))
            return True if delivers else None

    client = Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    return daemon, client


def test_a_turn_that_may_pass_is_continued_rather_than_sent_again(home, monkeypatch):
    from zettcode.sdk.errors import RunError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(home, [RunError("timed out", retryable=True), None])

    asyncio.run(daemon._turn(message()))

    assert client.session.relays == 1, "the prompt is not sent a second time"
    assert client.session.resumes == 1, "the interrupted request is continued instead"
    assert client.sent == []


def test_a_turn_that_keeps_failing_is_tried_three_times_and_the_sender_is_told(home, monkeypatch):
    from zettcode.sdk.errors import RunError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(home, [RunError("timed out", retryable=True)] * 4)

    asyncio.run(daemon._turn(message()))

    assert (client.session.relays, client.session.resumes) == (1, 3)
    assert client.sent and client.sent[0][0] == "sender"
    assert "timed out" in client.sent[0][1]


def test_a_failure_that_would_fail_again_is_not_retried_and_the_sender_is_told(home):
    from zettcode.sdk.errors import RunError

    daemon, client = _daemon_with(home, [RunError("bad key")])

    asyncio.run(daemon._turn(message()))

    assert (client.session.relays, client.session.resumes) == (1, 0)
    assert client.sent and "bad key" in client.sent[0][1]


def test_a_failure_with_nothing_stored_to_continue_is_reported_without_a_second_try(home, monkeypatch):
    from zettcode.sdk.errors import RunError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(home, [RunError("rate limited", retryable=True)], resumable=False)

    asyncio.run(daemon._turn(message()))

    assert (client.session.relays, client.session.resumes) == (1, 0)
    assert client.sent and "rate limited" in client.sent[0][1]


def test_a_direct_turn_answered_after_a_retry_is_sent_back(home, monkeypatch):
    from zettcode.sdk.errors import RunError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(home, [RunError("timed out", retryable=True), "the answer"])
    direct = IncomingMessage(sender_id="01chat", sender="window", text="hello", direct=True)

    asyncio.run(daemon._turn(direct))

    assert (client.session.prompts, client.session.resumes) == (1, 1)
    assert client.sent == [("01chat", "the answer")], "the continued answer is what the window gets"


def test_a_direct_turn_that_fails_tells_its_window(home):
    from zettcode.sdk.errors import RunError

    daemon, client = _daemon_with(home, [RunError("bad key")])
    direct = IncomingMessage(sender_id="01chat", sender="window", text="hello", direct=True)

    asyncio.run(daemon._turn(direct))

    assert client.session.prompts == 1
    assert client.sent and client.sent[0][0] == "01chat" and client.sent[0][1].startswith("The turn failed: ")


def test_a_plain_network_error_is_retried_too(home, monkeypatch):
    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(home, [OSError("connection reset"), None])

    asyncio.run(daemon._turn(message()))

    assert (client.session.relays, client.session.resumes) == (1, 1)
    assert client.sent == []


def test_a_continuation_that_cannot_run_reports_the_turns_own_failure(home, monkeypatch):
    from zettcode.sdk.errors import RunError, SessionLockedError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(
        home, [RunError("timed out", retryable=True)], resumable_raises=SessionLockedError("locked elsewhere")
    )

    asyncio.run(daemon._turn(message()))

    assert client.session.resumes == 0
    assert client.sent and "timed out" in client.sent[0][1], "the sender hears the turn's failure, not the lock"
    assert "could not be continued" in daemon.record.log_path.read_text(encoding="utf-8")


def test_a_continuation_with_nothing_to_do_keeps_the_turns_own_failure(home, monkeypatch):
    from zettcode.sdk.errors import NothingToDoError, RunError

    monkeypatch.setattr("zettcode.daemon.run.RETRY_DELAYS", (0.0, 0.0, 0.0))
    daemon, client = _daemon_with(
        home, [RunError("timed out", retryable=True), NothingToDoError("nothing to continue")]
    )

    asyncio.run(daemon._turn(message()))

    assert client.session.resumes == 1
    assert client.sent and "timed out" in client.sent[0][1]
    assert "nothing to continue" in daemon.record.log_path.read_text(encoding="utf-8")


def test_a_window_that_cannot_be_reached_leaves_the_answer_in_the_log(home):
    daemon, client = _daemon_with(home, ["the answer"], delivers=False)
    direct = IncomingMessage(sender_id="01chat", sender="window", text="hello", direct=True)

    asyncio.run(daemon._turn(direct))

    assert "could not be told how the turn ended" in daemon.record.log_path.read_text(encoding="utf-8")


def test_a_sender_that_cannot_be_reached_leaves_the_reason_in_the_log(home):
    from zettcode.sdk.errors import RunError

    daemon, client = _daemon_with(home, [RunError("bad key")], delivers=False)

    asyncio.run(daemon._turn(message()))

    assert "the sender could not be told the turn failed" in daemon.record.log_path.read_text(encoding="utf-8")


def test_a_dead_record_does_not_claim_to_keep_trying(home, capsys):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=2**22 + 17), broker=False))
    record.beat()

    assert daemon_program(["list"]) == 0
    shown = capsys.readouterr().out
    assert "dead" in shown and "offline" not in shown


def test_a_record_written_before_the_broker_field_is_still_read(home):
    record = Registry().record(home, "01a1", create=True)
    data = {key: value for key, value in asdict(state_for(home)).items() if key != "broker"}
    (record.folder / "state.json").write_text(json.dumps(data), encoding="utf-8")

    loaded = State.load(record.folder)

    assert loaded is not None and loaded.broker is None


def test_log_refuses_a_number_of_lines_below_one(home):
    with pytest.raises(SystemExit) as raised:
        daemon_program(["log", "01a1", "-n", "0"])

    assert raised.value.code == 2


def test_an_unchanged_connection_is_not_written_again(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(state_for(home))
    asyncio.run(daemon._note_connection())

    def must_not_write(*args: object, **options: object) -> None:
        raise AssertionError("an unchanged connection rewrote the record")

    monkeypatch.setattr("zettcode.daemon.state.Record.change", must_not_write)
    asyncio.run(daemon._note_connection())


def test_a_mark_writes_the_measured_speed_and_model_call_count(home):
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon
    from zettcode.sdk.types import Usage

    usage = Usage(input_tokens=12_300, output_tokens=4_500, seconds=90.0, requests=7)
    client = SimpleNamespace(
        session=SimpleNamespace(id="01a1", title=None),
        model=SimpleNamespace(name="fake", context_window=200_000),
        effort=None,
        usage=usage,
        measured_context_tokens=usage.context_tokens,
        _export_daemon_state=lambda: {},
    )
    daemon = Daemon(client, Options(workspace=home, token="t"))

    asyncio.run(daemon.mark("starting"))
    asyncio.run(daemon.mark("idle"))

    state = daemon.record.state
    assert state is not None and state.status == "idle"
    assert (state.input_tokens, state.output_tokens) == (12_300, 4_500)
    assert state.output_rate == 50.0 and state.requests == 7


def test_counters_are_refreshed_while_a_turn_runs(home):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(replace(state_for(home), status="working", name="reviewer", requested_model="v2"))
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    client.usage = type(
        "Usage",
        (),
        {
            "input_tokens": 12_000,
            "output_tokens": 400,
            "context_tokens": 34_000,
            "output_rate": 50.0,
            "requests": 7,
        },
    )()
    client.last_cache_hit_rate = 0.0
    client.session_cache = SessionCache(50, 100, 1, 1, True)

    daemon._refresh_counters()

    assert daemon.record.state is not None
    assert (daemon.record.state.input_tokens, daemon.record.state.output_tokens) == (12_000, 400)
    assert daemon.record.state.context_tokens == 34_000
    assert (daemon.record.state.output_rate, daemon.record.state.requests) == (50.0, 7)
    assert daemon.record.state.cache_hit_rate == 0.0
    assert daemon.record.state.session_cache == client.session_cache
    assert daemon.record.state.status == "working", "the status is the turn's to end, not the counter's"
    assert daemon.record.state.name == "reviewer" and daemon.record.state.requested_model == "v2"

    # An unmeasured call can change coverage without moving any token totals or latest rate.
    client.session_cache = replace(client.session_cache, observed_calls=2)
    daemon._refresh_counters()
    assert daemon.record.state.session_cache == client.session_cache


def test_counters_that_cannot_be_read_do_not_erase_the_record(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    stored = dict(input_tokens=1_000, output_tokens=10, context_tokens=2_000, context_window=200_000)
    daemon.record.save(replace(state_for(home), **stored))
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    monkeypatch.setattr(daemon, "_spend", lambda: (None, None, None, None, None, None, None, None))

    def must_not_write(*args: object, **options: object) -> None:
        raise AssertionError("counters that could not be read rewrote the record")

    monkeypatch.setattr("zettcode.daemon.state.Record.change", must_not_write)
    daemon._refresh_counters()


def _usage_with_rate(rate: float, requests: int) -> object:
    return type(
        "Usage",
        (),
        {
            "input_tokens": 12_000,
            "output_tokens": 400,
            "context_tokens": 34_000,
            "output_rate": rate,
            "requests": requests,
        },
    )()


def test_counters_rewrite_when_only_the_speed_or_call_count_moved(home):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(
        replace(
            state_for(home),
            status="working",
            input_tokens=12_000,
            output_tokens=400,
            context_tokens=34_000,
            context_window=200_000,
            output_rate=10.0,
            requests=1,
        )
    )
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    client.usage = _usage_with_rate(50.0, 7)

    daemon._refresh_counters()

    state = daemon.record.state
    assert state is not None
    assert (state.output_rate, state.requests) == (50.0, 7)
    assert (state.input_tokens, state.output_tokens, state.context_tokens) == (12_000, 400, 34_000)


def test_counters_that_did_not_move_do_not_rewrite_the_record(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(
        replace(
            state_for(home),
            status="working",
            input_tokens=12_000,
            output_tokens=400,
            context_tokens=34_000,
            context_window=200_000,
            output_rate=50.0,
            requests=7,
        )
    )
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    client.usage = _usage_with_rate(50.0, 7)

    def must_not_write(*args: object, **options: object) -> None:
        raise AssertionError("unchanged counters rewrote the record")

    monkeypatch.setattr("zettcode.daemon.state.Record.change", must_not_write)
    daemon._refresh_counters()


def test_the_beat_refreshes_counters_only_while_a_turn_runs(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(state_for(home))
    calls: list[str] = []
    monkeypatch.setattr(daemon, "_refresh_counters", lambda: calls.append("refresh"))

    async def no_requests() -> None:
        calls.append("apply")

    monkeypatch.setattr(daemon, "_apply_requests", no_requests)

    async def one_beat() -> list[str]:
        task = asyncio.ensure_future(daemon._beat())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return list(calls)

    idle = asyncio.run(one_beat())
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    calls.clear()
    busy = asyncio.run(one_beat())

    assert idle == ["apply"] and busy == ["refresh"]


def test_counters_are_not_refreshed_when_nothing_is_running(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    daemon.record.save(state_for(home))
    client.usage = type("Usage", (), {"input_tokens": 12_000, "output_tokens": 400, "context_tokens": 34_000})()

    def must_not_write(*args: object, **options: object) -> None:
        raise AssertionError("a daemon with nothing running rewrote the record")

    monkeypatch.setattr("zettcode.daemon.state.Record.change", must_not_write)
    daemon._refresh_counters()


def test_an_unchanged_counter_does_not_rewrite_the_record(home, monkeypatch):
    daemon, client = _daemon_with(home, [])
    zeros = dict(input_tokens=0, output_tokens=0, context_tokens=0, context_window=200_000)
    daemon.record.save(replace(state_for(home), **zeros))
    daemon.inbox = Inbox(lambda waiting: None)
    daemon.inbox.offer(message())
    client.usage = type("Usage", (), {"input_tokens": 0, "output_tokens": 0, "context_tokens": 0})()

    def must_not_write(*args: object, **options: object) -> None:
        raise AssertionError("an unchanged counter rewrote the record")

    monkeypatch.setattr("zettcode.daemon.state.Record.change", must_not_write)
    daemon._refresh_counters()


def test_a_label_given_at_the_start_is_recorded_and_listed(home, capsys):
    """A spawn says what the daemon is for; `list` shows it beside the session, so a machine with several is legible."""
    record = process.Daemons().start(home, name="reviewer")
    try:
        assert record.state is not None and record.state.name == "reviewer"
        assert Registry().find(record.session_id).state.name == "reviewer"

        assert daemon_program(["list"]) == 0
        shown = capsys.readouterr().out
        assert "name" in shown and "reviewer" in shown, "the label is with the daemon, not in a table heading"

        assert daemon_program(["list", "--json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed[0]["name"] == "reviewer"
    finally:
        found = Registry().find(record.session_id)
        assert found is not None
        assert process.Daemons().stop(found) == "stopped"


def test_model_lists_what_a_spawn_can_be_given(home, capsys):
    """`daemon model` shows the names `spawn --model` takes, and which one a daemon would use by itself."""
    assert daemon_program(["model", "-w", str(home)]) == 0

    shown = capsys.readouterr().out
    assert "fake (default)" in shown and "128,000" in shown
    assert "spawn --model" in shown, "the reader is told what to do with the names"


def test_model_lists_a_plugin_provided_model(home, monkeypatch, capsys):
    from zettcode.sdk import models as models_module
    from zettcode.sdk.types import ModelInfo

    offered = ModelInfo(
        "Demo Model", "demo-model", 64_000, False, ("low", "medium", "high"), provider="demo", token_env="DEMO_KEY"
    )
    monkeypatch.setattr(models_module, "available_models", lambda workspace, **options: (offered,))
    assert daemon_program(["model", "-w", str(home)]) == 0

    shown = capsys.readouterr().out
    assert "Demo Model" in shown and "demo-model" in shown and "64,000" in shown
    assert "Demo Model (default)" in shown
    assert "plugin demo" in shown and "needs $DEMO_KEY" in shown

    assert daemon_program(["model", "-w", str(home), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["provider"] == "demo" and listed[0]["token_env"] == "DEMO_KEY"


def test_a_plugin_provided_model_can_be_requested_for_a_running_daemon(home, monkeypatch):
    from zettcode.sdk import models as models_module
    from zettcode.sdk.types import ModelInfo

    offered = ModelInfo("Demo Model", "demo-model", 64_000, False, ("low", "medium", "high"), provider="demo")
    monkeypatch.setattr(models_module, "available_models", lambda *args, **options: (offered,))
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    running = Registry().find("01a1")
    assert running is not None

    updated = process.Daemons().update(running, model="Demo Model", effort="medium")

    assert updated.state is not None
    assert (updated.state.requested_model, updated.state.requested_effort) == ("Demo Model", "medium")


def test_model_json_is_what_a_program_reads(home, capsys):
    assert daemon_program(["model", "-w", str(home), "--json"]) == 0

    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["name"] == "fake" and listed[0]["default"] is True
    assert listed[0]["efforts"][0] == "off"


def test_model_without_a_configuration_says_why(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "absent.toml"))

    assert daemon_program(["model", "-w", str(tmp_path)]) == 1

    assert "zettcode daemon:" in capsys.readouterr().err


def _demo_backend(discover, *, models=()):
    from zettcode.harness import Capabilities, HarnessDescriptor
    from zettcode.sdk.harnesses import ExternalBackend

    descriptor = HarnessDescriptor("demo", "Demo Harness", Capabilities(resume=True, select_model=True), tuple(models))
    return ExternalBackend(
        descriptor,
        lambda: pytest.fail("listing models must not load the adapter"),
        model_discovery=discover,
    )


def test_model_lists_the_external_harness_catalog_for_the_workspace(home, monkeypatch, capsys):
    from zettcode.harness import HarnessModel
    from zettcode.sdk import harnesses

    seen = []

    async def discover(workspace):
        seen.append(workspace)
        return HarnessModel("vendor-one", "Vendor One"), HarnessModel("vendor-two", "Vendor Two")

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "demo", "-w", str(home)]) == 0

    shown = capsys.readouterr().out
    assert "vendor-one" in shown and "Vendor One" in shown
    assert "vendor-two" in shown and "Vendor Two" in shown
    assert "(default)" not in shown, "an external harness uses its own default when --model is omitted"
    assert "spawn --harness demo --model <id>" in shown
    assert seen == [home.resolve()]


def test_model_json_for_an_external_harness_names_the_harness_and_catalog(home, monkeypatch, capsys):
    from zettcode.harness import HarnessModel
    from zettcode.sdk import harnesses

    async def discover(workspace):
        return (HarnessModel("vendor-one", "Vendor One"),)

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "demo", "-w", str(home), "--json"]) == 0

    listed = json.loads(capsys.readouterr().out)
    assert listed == {
        "harness": "demo",
        "title": "Demo Harness",
        "fallback": False,
        "models": [{"id": "vendor-one", "label": "Vendor One"}],
    }


def test_model_external_harness_does_not_need_a_native_configuration(tmp_path, monkeypatch, capsys):
    from zettcode.harness import HarnessModel
    from zettcode.sdk import harnesses

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "absent.toml"))
    workspace = tmp_path / "ws"
    workspace.mkdir()

    async def discover(path):
        return (HarnessModel("vendor-one", "Vendor One"),)

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "demo", "-w", str(workspace)]) == 0
    assert "vendor-one" in capsys.readouterr().out


def test_model_external_harness_reports_an_empty_or_failed_catalog(tmp_path, monkeypatch, capsys):
    from zettcode.sdk import harnesses

    workspace = tmp_path / "ws"
    workspace.mkdir()

    async def discover(_workspace):
        raise OSError("vendor CLI is not installed")

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "demo", "-w", str(workspace)]) == 1
    error = capsys.readouterr().err
    assert "Demo Harness lists no models" in error and "could not be read" in error


def test_model_external_harness_falls_back_to_its_static_catalog(tmp_path, monkeypatch, capsys):
    from zettcode.harness import HarnessModel
    from zettcode.sdk import harnesses

    workspace = tmp_path / "ws"
    workspace.mkdir()

    async def discover(_workspace):
        return ()

    backend = _demo_backend(discover, models=(HarnessModel("static-one", "Static One"),))
    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": backend})
    assert daemon_program(["model", "--harness", "demo", "-w", str(workspace), "--json"]) == 0
    captured = capsys.readouterr()
    listed = json.loads(captured.out)
    assert listed["fallback"] is True
    assert listed["models"] == [{"id": "static-one", "label": "Static One"}]
    assert "live model discovery for Demo Harness failed" in captured.err


def test_model_external_harness_refuses_a_workspace_that_is_not_a_directory(tmp_path, monkeypatch, capsys):
    from zettcode.sdk import harnesses

    async def discover(_workspace):
        raise AssertionError("the probe must not run without a workspace")

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "demo", "-w", str(tmp_path / "missing")]) == 1
    assert "is not a directory" in capsys.readouterr().err


def test_model_external_harness_names_the_installed_harnesses_when_unknown(monkeypatch, capsys):
    from zettcode.sdk import harnesses

    async def discover(_workspace):
        raise AssertionError("an unknown harness has no probe")

    monkeypatch.setattr(harnesses, "external_backends", lambda: {"demo": _demo_backend(discover)})
    assert daemon_program(["model", "--harness", "missing"]) == 1
    assert "no harness called 'missing'; installed: zettcode, demo" in capsys.readouterr().err


def test_a_record_points_at_its_own_log(home):
    record: Record = Registry().record(home, "01a1", create=True)

    record.log("something happened")

    assert "something happened" in record.log_path.read_text(encoding="utf-8")


# -- a reader's chat window ------------------------------------------------------------------------------------
class _Stream:
    """What ``session.prompt`` and ``session.relay`` return: iterable, an async context, and a result at the end."""

    def __init__(self, text: str) -> None:
        self.result = type("Result", (), {"text": text})()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _Session:
    id = "01a1"
    title = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def prompt(self, text, images=(), *, on_approval=None, relay=None):
        self.calls.append(("prompt", text))
        self.last_relay = relay
        return _Stream("final answer")

    def relay(self, incoming, *, on_approval=None):
        self.calls.append(("relay", incoming.text))
        return _Stream("ignored")


class _Client:
    def _export_daemon_state(self):
        return {}

    def __init__(self) -> None:
        self.session = _Session()
        self.model = type("Model", (), {"name": "fake"})()
        self.effort = None
        self.returned: list[tuple[str, str]] = []

    async def send_back(self, incoming, text):
        self.returned.append((incoming.sender_id, text))


async def test_a_direct_message_is_run_as_the_readers_own_prompt_and_its_final_answer_goes_back(home):
    from zettcode.daemon.run import Daemon

    client = _Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))

    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))
    await daemon._turn(IncomingMessage("peer", "peer", "from a colleague"))

    assert client.session.calls == [("prompt", "run it"), ("relay", "from a colleague")]
    assert client.returned == [("web", "final answer")], "only a direct turn is answered by the daemon itself"


async def test_a_direct_turn_that_fails_or_writes_nothing_is_still_answered_so_the_window_is_not_left_waiting(home):
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.errors import RunError

    client = _Client()
    daemon = Daemon(client, Options(workspace=home, token="t"))

    def failing(text, images=(), *, on_approval=None, relay=None):
        raise RunError("the model stopped")

    client.session.prompt = failing  # type: ignore[method-assign]
    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))
    client.session.prompt = lambda text, images=(), *, on_approval=None, relay=None: _Stream("   ")  # type: ignore[method-assign]
    await daemon._turn(IncomingMessage("web", "web-gateway", "again", via="user", direct=True))
    await daemon._turn(IncomingMessage("peer", "peer", "not direct"))

    sent = [text for _, text in client.returned]
    assert sent[0].startswith("The turn failed: the model stopped")
    assert "without a written answer" in sent[1] and len(sent) == 2, "a message that is not direct is not answered here"


def test_a_tool_line_says_what_the_call_was_for():
    from zettcode.daemon.run import tool_detail

    assert tool_detail({"command": "git  status\n-s"}) == "git status -s"
    assert tool_detail({"file_path": "src/a.py", "offset": 3}) == "src/a.py"
    assert tool_detail({"to": "dawn", "message": "hi"}) == "dawn → hi"
    assert tool_detail({"group": "review", "message": "ready"}) == "#review → ready"
    assert tool_detail({"unknown": "x"}) == ""
    long = tool_detail({"command": "x" * 500})
    assert len(long) == 160 and long.endswith("…")


def test_tools_are_logged_with_their_detail_failures_and_slow_calls(home, monkeypatch):
    # The gateway's log page parses these exact lines (clients/gateway/src/lib/logs.ts, test/logs.test.ts).
    from types import SimpleNamespace

    from zettcode.daemon import run as run_module
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.events import ToolFinished, ToolStarted

    client = SimpleNamespace(session=SimpleNamespace(id="01a1", title=None))
    daemon = Daemon(client, Options(workspace=home, token="t"))  # type: ignore[arg-type]
    clock = iter([100.0, 100.5, 200.0, 207.0, 300.0, 301.0])
    monkeypatch.setattr(run_module.time, "monotonic", lambda: next(clock))

    daemon._see(ToolStarted("s", "c1", "bash", {"command": "ls"}))
    daemon._see(ToolFinished("s", "c1", "bash", "ok", True))
    daemon._see(ToolStarted("s", "c2", "read", {"file_path": "a.py"}))
    daemon._see(ToolFinished("s", "c2", "read", "ok", True))
    daemon._see(ToolStarted("s", "c3", "bash", {"command": "false"}))
    daemon._see(ToolFinished("s", "c3", "bash", "exit 1\n  boom", False))

    lines = daemon.record.log_path.read_text(encoding="utf-8").splitlines()
    assert [line[20:] for line in lines] == [
        "tool bash · ls",
        "tool read · a.py",
        "tool read finished in 7.0s",
        "tool bash · false",
        "tool bash failed after 1.0s: exit 1 boom",
    ]


async def test_a_daemon_refuses_pictures_for_a_model_that_cannot_read_them_and_passes_them_to_one_that_can(home):
    from types import SimpleNamespace

    from zettcode.daemon.run import Daemon
    from zettcode.sdk.types import Image

    client = _Client()
    client.model = SimpleNamespace(name="fast", multimodal=False)
    daemon = Daemon(client, Options(workspace=home, token="t"))
    taken: list[IncomingMessage] = []
    daemon.record.save(state_for(home))
    daemon.inbox = Inbox(taken.append)
    picture = Image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, "image/png")
    with_picture = IncomingMessage("web", "web-gateway", "look", via="user", direct=True, images=(picture,))

    refused = daemon.take(with_picture)
    assert refused.accepted is False and "fast does not accept pictures" in refused.reason and taken == []
    assert daemon.take(IncomingMessage("web", "web-gateway", "just words", via="user", direct=True)).accepted is True
    daemon.inbox.done()

    client.model = SimpleNamespace(name="deep", multimodal=True)
    assert daemon.take(with_picture).accepted is True and taken[-1] is with_picture

    class NoModel:
        session = client.session

        @property
        def model(self):
            raise RuntimeError("no model is configured")

    daemon.client = NoModel()  # type: ignore[assignment]
    assert daemon.take(with_picture).accepted is False, "no model to ask is no model that reads pictures"


async def test_the_pictures_of_a_chat_message_go_into_the_prompt_with_its_text(home):
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.types import Image

    class Session(_Session):
        def prompt(self, text, images=(), *, on_approval=None, relay=None):
            self.calls.append(("prompt", text))
            self.images = tuple(images)
            return super().prompt(text, images, on_approval=on_approval, relay=relay)

    client = _Client()
    client.session = Session()
    daemon = Daemon(client, Options(workspace=home, token="t"))
    picture = Image(b"GIF89a" + b"\x00" * 8, "image/gif")
    incoming = IncomingMessage("web", "web-gateway", "", via="user", direct=True, images=(picture,))

    await daemon._turn(incoming)

    assert client.session.images == (picture,) and client.session.calls[0] == ("prompt", "")
    assert client.session.last_relay is incoming


def test_a_kept_stop_of_a_daemon_that_left_without_taking_its_own_heartbeat_takes_it_away(home, monkeypatch):
    """The process is gone by the time the stop looks (killed elsewhere, or an error while its client closed), so the
    daemon never reached its last act and the beat is still fresh."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))  # this process's pid: alive when `stop` starts
    record.beat()
    record = Registry().find("01a1")  # read afresh: a record reads whether its process is there once, when it is made
    assert record is not None and record.alive
    seen = iter([True, False])  # alive for the check that decides to signal, gone for the wait that follows
    monkeypatch.setattr(process, "_signal", lambda pid, number: True)
    monkeypatch.setattr(process, "pid_runs", lambda pid: next(seen, False))

    said = process.Daemons().stop(record, keep=True)

    assert said == "stopped; its record was kept"
    assert not record.beating(), "the record reads dead by the rule, not by a pid that can be reused"
    gone = Registry().find("01a1")
    assert gone is not None and gone.status == "dead"


# -- the shell level a daemon runs at -------------------------------------------------------------------------------
def test_a_new_shell_level_is_recorded_and_put_in_force_by_a_restart_on_the_same_session(home, monkeypatch):
    """The level is handed to the process at start, so the daemon is stopped and started again — same session."""
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    record = Registry().find("01a1")  # read afresh: aliveness is decided when the record is made
    assert record is not None and record.alive
    calls: list[tuple[str, dict]] = []

    def stop(self, target, **kwargs):
        calls.append(("stop", {"keep": kwargs.get("keep")}))
        return "stopped; its record was kept"

    def start(self, workspace, **kwargs):
        calls.append(("start", {"permission": kwargs.get("permission"), "resume": kwargs.get("resume")}))
        again = Registry().record(workspace, "01a1", create=True)
        # The real start writes the level it was given into the state it makes.
        again.save(replace(state_for(workspace), permission=kwargs.get("permission")))
        return again

    monkeypatch.setattr(process.Daemons, "stop", stop)
    monkeypatch.setattr(process.Daemons, "start", start)

    updated = process.Daemons().update(record, permission="ask")

    assert [name for name, _ in calls] == ["stop", "start"], "a restart, in that order"
    assert calls[0][1] == {"keep": True}, "the record stays, so the session can be resumed"
    assert calls[1][1] == {"permission": "ask", "resume": "01a1"}, "the same conversation, the new level"
    assert updated.state is not None and updated.state.permission == "ask", "and the record says so"


def test_a_shell_level_for_a_daemon_that_is_gone_is_only_recorded(home, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home, pid=0, status="idle"))
    called: list[str] = []
    monkeypatch.setattr(process.Daemons, "start", lambda *a, **k: called.append("start"))

    updated = process.Daemons().update(record, permission="safe")

    assert called == [], "nothing to restart"
    assert updated.state is not None and updated.state.permission == "safe"


def test_a_shell_level_this_program_does_not_have_is_refused(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))

    with pytest.raises(process.UpdateFailed, match="permission is one of"):
        process.Daemons().update(record, permission="root")


def test_the_default_level_of_a_model_is_the_middle_of_the_ones_it_takes(home):
    from zettcode.sdk.daemons import default_effort

    assert default_effort() == "high", "the model here lists all eight levels"


def test_the_default_level_of_a_plugin_model_comes_from_its_offered_levels(tmp_path, monkeypatch):
    from zettcode.sdk import models as models_module
    from zettcode.sdk.daemons import default_effort
    from zettcode.sdk.types import ModelInfo

    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    offered = ModelInfo("Demo Model", "demo-model", 64_000, False, ("low", "medium", "high"), provider="demo")
    seen = []

    def offered_models(workspace, **options):
        seen.append(workspace)
        return (offered,)

    monkeypatch.setattr(models_module, "available_models", offered_models)

    assert default_effort("Demo Model", path=path, workspace=tmp_path) == "medium"
    assert default_effort("demo-model", path=path, workspace=tmp_path) == "medium"
    assert seen == [tmp_path, tmp_path]


def test_a_shell_level_is_refused_while_the_daemon_is_working_and_nothing_is_written(home):
    """The record must never name a level the running process was not started with."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, status="working"), permission="safe"))
    record.beat()
    before = Registry().find("01a1")

    with pytest.raises(process.UpdateFailed, match="working on a turn"):
        process.Daemons().update(before, permission="full")

    assert before is not None and before.state is not None
    assert Registry().find("01a1").state.permission == "safe", "the record still says what the process runs at"


@pytest.mark.parametrize("changed", [{"token": "replacement"}, {"status": "working"}], ids=["new owner", "busy"])
def test_title_and_level_never_signal_after_the_launch_or_turn_changes(home, monkeypatch, changed):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe"))
    record.beat()
    before = Record(record.folder)
    newer = replace(before.state, **changed)
    record.save(newer)
    monkeypatch.setattr(process, "_signal", lambda *_: pytest.fail("must not signal"))

    with pytest.raises(process.UpdateFailed, match="changed owners|working on a turn"):
        process.Daemons().update(before, title="New title", permission="full")
    assert State.load(record.folder) == newer


async def test_turn_admission_and_idle_stop_use_the_same_state_lock(home, monkeypatch):
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="t"))
    await daemon.mark("starting")
    await daemon.mark("idle")
    daemon.inbox._start = lambda incoming: None  # Hold the turn before its asynchronous working mark.
    assert daemon.take(message()).accepted
    monkeypatch.setattr(process, "_signal", lambda *_: pytest.fail("must not signal an accepted turn"))
    with pytest.raises(process.StillWorking):
        process.Daemons().stop(Record(daemon.record.folder), keep=True, for_update=True)

    daemon.inbox.done()
    await daemon.mark("idle")
    late = []

    def signal(_pid, _sig):
        late.append(daemon.take(message("during stop")))
        daemon.record.end_beat()
        return True

    monkeypatch.setattr(process, "_signal", signal)
    process.Daemons().stop(Record(daemon.record.folder), keep=True, for_update=True)
    assert late and not late[0].accepted
    assert not daemon.take(message("after handoff")).accepted


def test_state_changes_wait_for_a_legacy_lock_holder(home):
    from zettcode.filelock import SingletonLock

    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    lock = SingletonLock(record.folder / "state.lock")  # The pathname used by older workers.
    assert lock.acquire()
    try:
        with pytest.raises(OSError, match="another process is writing"):
            record.change(lambda current: replace(current, name="new"), wait=0)
    finally:
        lock.release()
    record.change(lambda current: replace(current, name="new"), wait=0)
    assert record.state.name == "new"


def test_stale_delete_does_not_remove_a_resumed_external_daemon(home):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=0), harness="claude-code", permission="deny"))
    old = Record(record.folder)
    record.save(replace(record.state, token="replacement", pid=os.getpid()))
    record.beat()
    with pytest.raises(process.StillRunning):
        process.Daemons().delete(old)
    assert State.load(record.folder).token == "replacement"


def test_permission_restart_waits_for_the_stopped_owners_conversation_lock(home, monkeypatch):
    from zettcode.engine.storage import SessionLocks, SessionStore

    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe", live_title=True))
    record.beat()
    store = SessionStore(workspace=home)
    held = SessionLocks(store.session_dir)
    assert held.claim("01a1")

    def signal(_pid, _sig):
        record.end_beat()
        return True

    def finish_closing(_seconds):
        held.release()

    monkeypatch.setattr(process, "_signal", signal)
    monkeypatch.setattr(process.time, "sleep", finish_closing)
    monkeypatch.setattr(process.Daemons, "_start_again", lambda self, target, permission: target)
    try:
        changed = process.Daemons().update(Record(record.folder), permission="full", title="Saved after close")
    finally:
        held.release()
    assert changed.state.title == store.session_title("01a1") == "Saved after close"


def test_stale_stop_does_not_remove_or_signal_a_replacement_owner(home, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(state_for(home))
    record.beat()
    old = Record(record.folder)
    record.save(replace(old.state, token="new launch", title="New owner's title"))
    monkeypatch.setattr(process, "_signal", lambda *_: pytest.fail("must not signal a stale target"))

    with pytest.raises(process.UpdateFailed, match="changed owners"):
        process.Daemons().stop(old)
    assert State.load(record.folder) == record.state and record.beating()


@pytest.mark.parametrize("title", [None, "New title"])
def test_a_live_legacy_daemon_cannot_be_restarted_for_settings(home, monkeypatch, title):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe"))
    record.beat()
    monkeypatch.setattr(process, "_signal", lambda *_: pytest.fail("a legacy inbox is not synchronized"))
    with pytest.raises(process.UpdateFailed, match="cannot safely restart.*stop it first"):
        process.Daemons().update(Record(record.folder), permission="full", title=title)
    assert State.load(record.folder).permission == "safe"


def test_permission_only_update_refuses_if_the_same_launch_has_become_live(home, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe", live_title=True))
    dead = Record(record.folder)
    record.beat()
    monkeypatch.setattr(process, "_signal", lambda *_: pytest.fail("must not signal from the dead path"))
    with pytest.raises(process.UpdateFailed, match="became live"):
        process.Daemons().update(dead, permission="full")
    assert State.load(record.folder).permission == "safe"


@pytest.mark.parametrize("replacement", [False, True])
async def test_displaced_owner_cannot_take_work_or_write_a_mark_or_heartbeat(home, replacement):
    from zettcode.daemon.run import Daemon

    daemon = Daemon(_Client(), Options(workspace=home, token="old"))
    await daemon.mark("starting")
    await daemon.mark("idle")
    daemon.record.end_beat()
    if replacement:
        daemon.record.save(replace(state_for(home), token="replacement"))
    else:
        with daemon.record.editing():
            daemon.record.remove()
    before = State.load(daemon.record.folder)
    assert not daemon.take(message()).accepted
    await daemon._beat()
    await daemon.mark("working")
    assert State.load(daemon.record.folder) == before and not daemon.record.beating()


def test_permission_restart_does_not_recreate_a_record_removed_after_settings_commit(home, monkeypatch):
    daemons = process.Daemons()
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe", live_title=True))
    record.beat()
    stop = daemons.stop
    start_again = daemons._start_again

    def stop_for_update(record, **kwargs):
        record.end_beat()
        return "stopped"

    def remove_before_restart(record, permission):
        assert stop(Record(record.folder)) == "was already gone; its record was removed"
        return start_again(record, permission)

    monkeypatch.setattr(daemons, "stop", stop_for_update)
    monkeypatch.setattr(daemons, "_start_again", remove_before_restart)
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("must not launch a removed daemon"))
    with pytest.raises(process.UpdateFailed, match="changed owners"):
        daemons.update(Record(record.folder), permission="full")
    assert not record.folder.exists()


async def test_permission_restart_child_refuses_a_record_removed_after_launch_snapshot(home):
    from zettcode.daemon.run import Daemon

    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=0), permission="full"))
    options = Options(workspace=home, token="child", session="01a1", expected_stopped_token="t")
    argv = process.Daemons()._command(options)
    assert argv[argv.index("--expected-stopped-token") + 1] == "t"
    child = Daemon(_Client(), options)
    process.Daemons().stop(record)
    with pytest.raises(RuntimeError, match="removed or replaced"):
        await child.mark("starting")
    assert Registry().find("01a1") is None and not child.record.beating()


def test_newer_permission_write_survives_a_superseded_restart_and_rollback(home, monkeypatch):
    daemons = process.Daemons()
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe", live_title=True))
    record.beat()
    start_again = daemons._start_again

    def restart_after_competing_write(staged, permission):
        newer = daemons.update(Record(staged.folder), permission="deny")
        assert newer.state.permission == "deny"
        assert newer.state.permission_revision != staged.state.permission_revision
        return start_again(staged, permission)

    monkeypatch.setattr(daemons, "stop", lambda target, **_: target.end_beat())
    monkeypatch.setattr(daemons, "_start_again", restart_after_competing_write)
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("must not launch superseded settings"))
    with pytest.raises(process.UpdateFailed, match="another permission update.*settings were kept"):
        daemons.update(Record(record.folder), permission="full")
    assert State.load(record.folder).permission == "deny"


def test_permission_supersession_before_combined_commit_leaves_both_titles_unchanged(home, monkeypatch):
    from zettcode.engine.storage import SessionStore

    daemons = process.Daemons()
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe", live_title=True, title="Original title"))
    daemons._rename("01a1", str(home), "Original title")
    record.beat()

    def stop_then_write_new_permission(target, **kwargs):
        target.end_beat()
        assert daemons.update(Record(target.folder), permission="deny").state.permission == "deny"
        return "stopped"

    monkeypatch.setattr(daemons, "stop", stop_then_write_new_permission)
    monkeypatch.setattr(process, "_Child", lambda *_a, **_k: pytest.fail("must not launch superseded settings"))
    with pytest.raises(process.UpdateFailed, match="another permission update"):
        daemons.update(Record(record.folder), title="Superseded title", permission="full")
    saved = State.load(record.folder)
    assert saved.permission == "deny" and saved.title == "Original title"
    assert SessionStore(workspace=home).session_title("01a1") == "Original title"


async def test_permission_restart_child_refuses_a_newer_permission_revision(home):
    from zettcode.daemon.run import Daemon

    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, pid=0), permission="full", permission_revision="first"))
    options = Options(
        workspace=home, token="child", session="01a1", expected_stopped_token="t", expected_permission_revision="first"
    )
    argv = process.Daemons()._command(options)
    assert argv[argv.index("--expected-permission-revision") + 1] == "first"
    child = Daemon(_Client(), options)
    process.Daemons().update(record, permission="deny")
    with pytest.raises(RuntimeError, match="another permission update"):
        await child.mark("starting")
    assert State.load(record.folder).permission == "deny" and not child.record.beating()


def test_invalid_title_with_a_permission_change_never_stops_the_daemon(home, monkeypatch):
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe"))
    record.beat()
    monkeypatch.setattr(process.Daemons, "stop", lambda *_a, **_kw: pytest.fail("must not stop for invalid input"))

    with pytest.raises(process.UpdateFailed, match="Session title must contain.*other changes were written"):
        process.Daemons().update(Record(record.folder), title="T" * 500, permission="full", name="New label")
    saved = State.load(record.folder)
    assert saved.permission == "safe" and saved.name == "New label" and saved.title is None


def test_a_level_and_a_title_together_are_applied_together(home, monkeypatch):
    """Stopping for the level frees the session, so the name can be written in the same command."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe"))
    record.beat()
    running = Registry().find("01a1")
    order: list[str] = []

    def stop(self, target, **_kwargs):
        order.append("stop")
        target.end_beat()
        return "stopped"

    monkeypatch.setattr(process.Daemons, "stop", stop)
    monkeypatch.setattr(process.Daemons, "_rename", lambda self, *a: order.append("rename"))
    monkeypatch.setattr(
        process.Daemons,
        "start",
        lambda self, workspace, **k: order.append("start") or running,
    )

    process.Daemons().update(running, title="Taken over", permission="full")

    assert order == ["stop", "rename", "start"], "stopped first so the session can be named"
    assert running.state.title == "Taken over" and running.state.permission == "full"


def test_a_turn_that_starts_after_the_check_leaves_the_record_as_it_was(home, monkeypatch):
    """`stop` is what decides: a daemon that began a turn in between is refused, and nothing is recorded."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission="safe"))
    record.beat()
    running = Registry().find("01a1")

    def busy(self, target, **kwargs):
        raise process.StillWorking("it is working on a turn")

    monkeypatch.setattr(process.Daemons, "stop", busy)

    with pytest.raises(process.UpdateFailed, match="working on a turn"):
        process.Daemons().update(running, permission="full")

    assert Registry().find("01a1").state.permission == "safe", "the record still says what the process runs at"


def test_a_restart_for_a_level_keeps_the_plugin_values_and_the_role_it_was_started_with(home, monkeypatch):
    """A restart must not quietly change what the agent is made of, or which part it plays."""
    record = Registry().record(home, "01a1", create=True)
    level = {"journal-limit": 5}
    record.save(
        replace(
            state_for(home),
            permission="safe",
            plugin_arguments={"journal": level},
            system_prompt="You are a reviewer.",
        )
    )
    record.beat()
    running = Registry().find("01a1")
    started: list[dict] = []

    monkeypatch.setattr(process.Daemons, "stop", lambda self, target, **k: "stopped")
    monkeypatch.setattr(process.Daemons, "start", lambda self, workspace, **k: started.append(k) or running)

    process.Daemons().update(running, permission="full")

    assert started[0]["plugin_arguments"] == {"journal": level}
    assert started[0]["system_prompt"] == "You are a reviewer."


def test_a_restart_that_fails_puts_the_daemon_back_and_the_record_with_it(home, monkeypatch):
    """The record must not keep the level the failed restart was for, and nothing is left stopped."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home, system_prompt="You are a reviewer."), permission="safe"))
    record.beat()
    running = Registry().find("01a1")
    starts: list[str | None] = []
    roles: list[str | None] = []

    monkeypatch.setattr(process.Daemons, "stop", lambda self, target, **k: target.end_beat() or "stopped")

    def start(self, workspace, **kwargs):
        starts.append(kwargs.get("permission"))
        roles.append(kwargs.get("system_prompt"))
        if kwargs.get("permission") == "full":
            raise process.SpawnFailed("the model rejected the key")
        return running

    monkeypatch.setattr(process.Daemons, "start", start)

    with pytest.raises(process.UpdateFailed, match="started again at safe"):
        process.Daemons().update(running, permission="full")

    assert starts == ["full", "safe"], "the failed attempt, then the level it had"
    assert roles == ["You are a reviewer.", "You are a reviewer."], "put back as the agent it was, role and all"
    assert Registry().find("01a1").state.permission == "safe", "and the record says what runs"


def test_a_failed_restart_of_a_daemon_with_no_recorded_level_does_not_raise_its_shell(home, monkeypatch):
    """`permission is None` is a record from before the full default: it was started at safe."""
    record = Registry().record(home, "01a1", create=True)
    record.save(replace(state_for(home), permission=None))
    record.beat()
    running = Registry().find("01a1")
    starts: list[str | None] = []

    monkeypatch.setattr(process.Daemons, "stop", lambda self, target, **k: target.end_beat() or "stopped")

    def start(self, workspace, **kwargs):
        starts.append(kwargs.get("permission"))
        if kwargs.get("permission") == "full":
            raise process.SpawnFailed("the model rejected the key")
        return running

    monkeypatch.setattr(process.Daemons, "start", start)

    with pytest.raises(process.UpdateFailed, match="started again at safe"):
        process.Daemons().update(running, permission="full")

    assert starts == ["full", "safe"], "never full for a daemon that had no level"


async def test_work_clock_is_persisted_reported_and_reset_per_turn(home, monkeypatch):
    from zettcode.daemon.run import Daemon
    from zettcode.sdk.daemons import _info

    clock = [100.0]
    monkeypatch.setattr("zettcode.daemon.run.time.time", lambda: clock[0])
    client = _Client()
    reported = []
    client.report_work = reported.append
    daemon = Daemon(client, Options(workspace=home, token="t"))
    daemon.record.save(state_for(home))
    await daemon.mark("working")
    assert daemon.record.state.work_started_at == 100
    assert _info(Record(daemon.record.folder)).work_started_at == 100
    clock[0] = 200
    await daemon.mark("working")
    assert daemon.record.state.work_started_at == 100
    await daemon.mark("idle")
    assert daemon.record.state.work_started_at is None
    await daemon.mark("working")
    assert daemon.record.state.work_started_at == 200
    await daemon.mark("stopping")
    assert daemon.record.state.work_started_at is None
    assert reported == [100, 100, None, 200, None]


def test_legacy_working_record_does_not_infer_a_turn_from_process_birth(home):
    from zettcode.sdk.daemons import _info

    record = Registry().record(home, "01a1", create=True)
    saved = asdict(state_for(home, status="working"))
    saved.pop("work_started_at")
    (record.folder / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    record = Record(record.folder)
    assert record.state is not None and record.state.work_started_at is None
    assert _info(record).work_started_at is None


async def test_native_daemon_waits_for_broker_registration_before_marking_idle(home, monkeypatch):
    """Regression for ``no active session is called '<uuid>'``: a native daemon stays ``starting`` until registered."""
    from broker_helpers import eventually
    from zettcode.daemon import run

    monkeypatch.setattr(run, "_stop_on_signals", lambda _event: None)
    options = Options(workspace=home, token="reg-wait", permission="deny")
    gate = asyncio.Event()
    registered = asyncio.Event()
    async with _client(options) as client:
        daemon = run.Daemon(client, options)
        link = client._link.client
        assert link is not None

        async def blocked_tell(line):
            if line.get("op") == "session":
                await gate.wait()
                registered.set()
            return {"op": "done", "handle": "worker"}

        async def fake_start():
            link._connected = True
            link._schedule_push()

        monkeypatch.setattr(link, "start", fake_start)
        monkeypatch.setattr(link, "_tell", blocked_tell)
        worker = asyncio.create_task(daemon.serve())
        try:
            await eventually(lambda: State.load(daemon.record.folder) is not None)
            # Even after yielding several loop ticks, status MUST remain "starting" while broker ack is blocked.
            for _ in range(5):
                await asyncio.sleep(0.02)
            assert State.load(daemon.record.folder).status == "starting"
            assert not registered.is_set()

            gate.set()
            await eventually(lambda: State.load(daemon.record.folder).status == "idle")
            assert registered.is_set()
            assert State.load(daemon.record.folder).broker is True
        finally:
            gate.set()
            daemon.stopping.set()
            await asyncio.wait_for(worker, 2)


async def test_native_daemon_fails_startup_when_broker_registration_conflicts_or_times_out(home, monkeypatch):
    """A daemon that cannot register on the broker fails startup cleanly instead of marking ``idle`` with broker=False."""
    from zettcode.broker.protocol import Refused
    from zettcode.daemon import run

    monkeypatch.setattr(run, "_stop_on_signals", lambda _event: None)
    monkeypatch.setattr(run, "BROKER_READY_SECONDS", 0.3)

    # 1. Duplicate conflict fails startup immediately and removes the starting record.
    options = Options(workspace=home, token="dup-token", permission="deny")
    async with _client(options) as client:
        daemon = run.Daemon(client, options)
        link = client._link.client
        assert link is not None

        async def conflict_tell(_line):
            raise Refused("duplicate", "this session is already registered by another process")

        async def fake_start():
            link._connected = True
            link._schedule_push()

        monkeypatch.setattr(link, "start", fake_start)
        monkeypatch.setattr(link, "_tell", conflict_tell)
        code = await daemon.serve()
        assert code == run.EXIT_UNUSABLE
        assert Registry().find(client.session.id) is None

    # 2. Unreachable broker times out startup cleanly without leaving an idle daemon behind.
    options2 = Options(workspace=home, token="timeout-token", permission="deny")
    async with _client(options2) as client2:
        daemon2 = run.Daemon(client2, options2)
        link2 = client2._link.client
        assert link2 is not None

        async def never_connect():
            link2._finder.last_error = "no session broker answered"
            link2._supervisor = asyncio.create_task(asyncio.sleep(10))

        monkeypatch.setattr(link2, "start", never_connect)
        try:
            code2 = await daemon2.serve()
            assert code2 == run.EXIT_UNUSABLE
            assert Registry().find(client2.session.id) is None
        finally:
            if link2._supervisor is not None and not link2._supervisor.done():
                link2._supervisor.cancel()
                await asyncio.gather(link2._supervisor, return_exceptions=True)


def test_daemons_await_ignores_idle_record_while_broker_is_explicitly_false(home):
    """``Daemons._await`` waits past ``status='idle'`` if ``broker=False`` and accepts once ``broker=True``."""

    class Running:
        def exited(self) -> bool:
            return False

    record = Registry().record(home, "01broker-wait", create=True)
    record.save(replace(state_for(home, status="idle"), session_id="01broker-wait", token="tok-wait", broker=False))
    record.beat()
    assert process.Daemons()._await(Running(), "tok-wait", 0.15) is None

    record.save(replace(state_for(home, status="idle"), session_id="01broker-wait", token="tok-wait", broker=True))
    record.beat()
    found = process.Daemons()._await(Running(), "tok-wait", 0.5)
    assert found is not None and found.session_id == "01broker-wait"


async def test_spawned_native_daemon_is_immediately_messageable_on_broker_without_race(home):
    """End-to-end: once ``Daemons().start()`` returns, sending to its UUID succeeds on the very first attempt."""
    from broker_helpers import Host, client_for, session
    from zettcode.broker.files import broker_dir

    host = Host(broker_dir())
    await host.start()
    sender = client_for(broker_dir())
    sender.set_session(session("bot-caller", "Bot Caller"))
    record = None
    try:
        await sender.start()
        assert await sender.wait_connected(3) and await sender.wait_registered(3)

        record = await asyncio.to_thread(process.Daemons().start, home, parent_session_id="bot-caller")
        assert record.state is not None and record.state.broker is True
        # No sleep or polling: the worker MUST already be on the broker roster and accepting immediately.
        from zettcode.broker.protocol import VIA_USER

        delivered = await sender.send(record.session_id, "ping", via=VIA_USER, direct=True, mode="followup", exact=True)
        assert delivered.to.session_id == record.session_id
        assert delivered.disposition == "started"
        assert delivered.direct is True
    finally:
        if record is not None:
            found = Registry().find(record.session_id)
            if found is not None:
                await asyncio.to_thread(process.Daemons().stop, found, force=True)
        await sender.close()
        await host.stop()
