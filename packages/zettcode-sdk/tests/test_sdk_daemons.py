"""What the gateway needs of the SDK: peers, who sent a stored message, a conversation read by id, and the daemons."""

from __future__ import annotations

import dataclasses
import os
import time
from pathlib import Path

import pytest

from sdk_helpers import ScriptedModel, config_for, wire
from zettcode.broker.protocol import PeerInfo
from zettcode.daemon.process import Daemons, SpawnFailed
from zettcode.daemon.state import STATE_FILE, Registry, State
from zettcode.sdk import daemons
from zettcode.sdk.client import Client
from zettcode.sdk.errors import ConfigurationError, DaemonStartError, SessionNotFoundError
from zettcode.sdk.external_history import HistoryPage
from zettcode.sdk.history import HistorySource, NativeHistory
from zettcode.sdk.types import DaemonInfo, IncomingMessage, SendLimits
from zettcode.wire import SessionCache


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """Daemon records and a broker folder of this test's own."""
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    return tmp_path


async def run_relayed(client: Client, message: IncomingMessage) -> None:
    async with client.relay(message) as run:
        async for _ in run:
            pass


# -- who sent a stored message ---------------------------------------------------------------------------------
async def test_a_message_another_session_sent_is_stored_with_its_sender_and_a_typed_one_is_not(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("one", "two"))
    async with Client(config=config_for(tmp_path)) as client:
        await run_relayed(client, IncomingMessage("01peer", "reviewer", "please look", via="agent", hops=2))
        async with client.prompt("and I typed this") as run:
            async for _ in run:
                pass
        history = await client.session.history(full=True)

    relayed, typed = (message for message in history if message.role == "user")
    assert relayed.relay is not None
    assert (relayed.relay.sender_id, relayed.relay.sender, relayed.relay.via, relayed.relay.hops) == (
        "01peer",
        "reviewer",
        "agent",
        2,
    )
    assert relayed.text == "please look", "what the sender said, not the line that says where it came from"
    assert typed.relay is None


# -- a conversation by its id ----------------------------------------------------------------------------------
async def test_a_session_of_another_workspace_is_read_by_naming_the_workspace(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("reply"))
    config = config_for(tmp_path)
    async with Client(config=config) as writer:
        await run_relayed(writer, IncomingMessage("01peer", "peer", "hello"))
        session_id = writer.session.id
        project = config.workspace
    (tmp_path / "gateway").mkdir()
    async with Client(config=config_for(tmp_path, workspace=tmp_path / "gateway")) as reader:
        found = await reader.sessions.history_of(session_id, workspace=project)
        assert [message.role for message in found] == ["user", "assistant"]
        assert found[0].relay is not None and found[0].relay.sender_id == "01peer"
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.history_of(session_id)  # its own workspace has no such session
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.history_of("no-such-session", workspace=project)
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.history_of("../escape", workspace=project)


async def test_read_history_dispatches_by_source_without_switching_sessions(folders, monkeypatch):
    from uuid import uuid4

    from zettcode.daemon.external import history_for
    from zettcode.harness import Prompt, ToolCall, ToolOutcome

    wire(monkeypatch, ScriptedModel("reply"))
    config = config_for(folders)
    async with Client(config=config) as writer:
        await run_relayed(writer, IncomingMessage("peer-id", "reviewer", "native input"))
        native = HistorySource(writer.session.id, config.workspace)
        expected = tuple(await writer.session.history(full=True))
        default_source = HistorySource(native.session_id, harness="")
        assert await writer.sessions.read_history(default_source) == NativeHistory(expected)

    external = HistorySource(str(uuid4()), config.workspace, "claude-code")
    journal = history_for(Registry(), str(external.workspace), external.session_id)
    journal.initialize(external.session_id, external.harness, None)
    turn = journal.begin(Prompt("external input"), sender="reviewer", via="agent", group=None)
    journal.append_tool(turn, ToolCall("call", "read", {"path": "notes.md"}))
    for _ in range(48):
        journal.append(turn, "assistant", text="fragment")
    journal.append_tool(turn, ToolOutcome("call", "not found", error=True))
    journal.append(turn, "end", interrupted=True)
    journal.set_resume_handle("vendor-only")
    assert Registry().find(external.session_id) is None

    other = folders / "other"
    other.mkdir()
    async with Client(config=config_for(folders, workspace=other)) as reader:
        current = reader.session.id
        snapshot = await reader.sessions.read_history(native)
        assert snapshot == NativeHistory(expected)
        assert snapshot.messages[0].relay.sender_id == "peer-id"
        with pytest.raises(ValueError, match="cursor"):
            await reader.sessions.read_history(native, before=1)

        latest = await reader.sessions.read_history(external)
        assert isinstance(latest, HistoryPage) and latest.older is not None
        assert len(latest.events) == 50
        assert latest.events[-2].payload == {"call_id": "call", "text": "not found", "error": True}
        assert latest.events[-1].payload == {"interrupted": True}
        older = await reader.sessions.read_history(external, before=latest.older)
        assert isinstance(older, HistoryPage) and older.older is None
        assert [event.kind for event in older.events] == ["user", "tool_call"]
        assert older.events[0].payload["text"] == "external input"
        assert older.events[1].payload["arguments"] == {"path": "notes.md"}

        with pytest.raises(ValueError, match="another session or harness"):
            await reader.sessions.read_history(dataclasses.replace(external, harness="codex"))
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.read_history(dataclasses.replace(external, workspace=other))
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.read_history(dataclasses.replace(native, harness=external.harness))
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.read_history(dataclasses.replace(native, session_id="no-such-session"))
        with pytest.raises(SessionNotFoundError):
            await reader.sessions.read_history(dataclasses.replace(native, workspace=None))
        assert reader.session.id == current

    async with Client(config=config) as reader:
        monkeypatch.chdir(other)
        for workspace in (None, "", "  "):
            assert await reader.sessions.read_history(dataclasses.replace(external, workspace=workspace)) == latest


async def test_the_stamp_of_a_stored_session_moves_when_it_does_and_is_nothing_for_a_session_that_is_not_there(
    tmp_path, monkeypatch
):
    wire(monkeypatch, ScriptedModel("one", "two"))
    async with Client(config=config_for(tmp_path)) as client:
        assert client.sessions.stamp(client.session.id) is None, "nothing is written until something is said"
        await run_relayed(client, IncomingMessage("01peer", "peer", "first"))
        first = client.sessions.stamp(client.session.id)
        await run_relayed(client, IncomingMessage("01peer", "peer", "second"))
        second = client.sessions.stamp(client.session.id)
        assert first is not None and second is not None and first != second
        assert client.sessions.stamp("no-such-session") is None
        assert client.sessions.stamp("../escape") is None


def test_the_stamp_of_an_external_journal_moves_with_the_file_and_creates_nothing(folders):
    from uuid import uuid4

    from zettcode.daemon.external import history_for
    from zettcode.harness import Prompt

    workspace = folders / "project"
    workspace.mkdir()
    session_id = str(uuid4())
    root = Registry()
    assert daemons.daemon_history_stamp(workspace, session_id, "codex") is None
    assert not root.root.exists(), "asking for a stamp must not create the daemon folder"

    journal = history_for(root, str(workspace), session_id)
    journal.initialize(session_id, "claude-code", "sonnet")
    opened = journal.path.stat()
    assert daemons.daemon_history_stamp(workspace, session_id, "claude-code") == (opened.st_mtime_ns, opened.st_size)
    assert root.find(session_id) is None, "the journal is readable without a daemon record"

    turn = journal.begin(Prompt("hello"), sender="User", via="user", group=None)
    journal.append(turn, "assistant", text="hi")
    appended = journal.path.stat()
    assert appended.st_size > opened.st_size
    assert daemons.daemon_history_stamp(workspace, session_id, "claude-code") == (
        appended.st_mtime_ns,
        appended.st_size,
    )
    assert daemons.daemon_history_stamp(workspace, session_id, "codex") is None, (
        "another harness's journal is not this daemon's history"
    )
    assert daemons.daemon_history_stamp(workspace, "not-a-uuid", "codex") is None
    assert daemons.daemon_history_stamp(folders / "missing", session_id, "codex") is None

    metadata = journal.path.with_name("events.jsonl.meta.json")
    metadata.write_text("{not json", encoding="utf-8")
    assert daemons.daemon_history_stamp(workspace, session_id, "claude-code") is None
    metadata.unlink()
    assert daemons.daemon_history_stamp(workspace, session_id, "claude-code") is None, "no index, no stamp"


# -- peers -----------------------------------------------------------------------------------------------------
async def test_a_client_without_sessions_sees_nobody_and_is_not_reachable(tmp_path):
    async with Client(config=config_for(tmp_path)) as client:
        assert client.peers() == () and not client.reachable and client.handle == ""
        assert client.send_limits == SendLimits()
        client.watch_peers(lambda: None)  # nothing to watch, and nothing fails


async def test_peers_are_the_roster_in_the_sdks_words_and_a_change_reaches_the_watcher(tmp_path, folders):
    async with Client(config=config_for(tmp_path, sessions_enabled=True)) as client:
        calls: list[int] = []
        client.watch_peers(lambda: calls.append(1))
        messenger = client._link
        assert messenger is not None
        cache = SessionCache(25, 100, 1, 2, True)
        messenger.client._roster = (
            PeerInfo(
                "01a", "api", "Fix the API", "/w/api", "working", "zettcode", cache_hit_rate=0.0, session_cache=cache
            ),
            PeerInfo("01b", "nightly", "", "", "idle", "external"),
        )
        messenger.client._notify_roster()
        problem = messenger.client.on_problem
        assert problem is not None
        problem("the broker is out of reach")

        peers = client.peers()
        assert [(peer.session_id, peer.handle, peer.status, peer.kind) for peer in peers] == [
            ("01a", "api", "working", "zettcode"),
            ("01b", "nightly", "idle", "external"),
        ]
        assert peers[0].title == "Fix the API" and peers[0].workspace == "/w/api"
        assert peers[0].session_cache == cache and peers[0].cache_hit_rate == 0.0
        assert peers[1].session_cache is None
        assert len(calls) == 2, "a roster change and a broker problem both wake the watcher"

        client.watch_peers(None)
        messenger.client._notify_roster()
        assert len(calls) == 2


# -- daemons ---------------------------------------------------------------------------------------------------
def record(workspace: Path, session_id: str, **changes: object) -> None:
    """Write a daemon's state the way a running daemon would, with a heartbeat of its own process."""
    entry = Registry().record(workspace, session_id, create=True)
    values: dict[str, object] = {
        "session_id": session_id,
        "workspace": str(workspace),
        "pid": os.getpid(),
        "status": "idle",
        "token": "t",
        "started_at": time.time(),
        "model": "fast",
        "permission": "safe",
        "name": "reviewer",
    }
    values.update(changes)
    entry.save(State(**values))  # type: ignore[arg-type]
    entry.beat()


def test_the_daemons_are_listed_newest_first_with_what_each_recorded_and_a_gone_one_is_dead(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01old", started_at=1.0, pid=2**22 + 17, title="Old one")
    cache = SessionCache(50, 100, 1, 1, True)
    record(project, "01new", started_at=2_000_000_000.0, effort="high", cache_hit_rate=0.0, session_cache=cache)

    found = daemons.list_daemons()

    assert [item.session_id for item in found] == ["01new", "01old"]
    # `updated_at` is the state file's own time, which is this test's clock: it is asserted on its own below.
    assert dataclasses.replace(found[0], updated_at=0.0) == DaemonInfo(
        session_id="01new",
        workspace=str(project),
        status="idle",
        name="reviewer",
        title=None,
        model="fast",
        effort="high",
        permission="safe",
        pid=os.getpid(),
        started_at=2_000_000_000.0,
        harness="zettcode",
        cache_hit_rate=0.0,
        session_cache=cache,
    )
    assert found[1].status == "dead" and found[1].title == "Old one"


def test_a_listed_daemon_carries_its_measured_speed_and_model_call_count(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01rate", output_rate=62.5, requests=7)

    (found,) = daemons.list_daemons()

    assert found.output_rate == 62.5 and found.requests == 7


def test_a_record_says_when_its_state_was_last_written(folders):
    """The hub orders its daemons by this, so it has to be the record's own last change and not when it started."""
    project = folders / "project"
    project.mkdir()
    record(project, "01a", started_at=1.0)

    (found,) = daemons.list_daemons()
    entry = Registry().record(project, "01a")

    assert found.updated_at == (entry.folder / STATE_FILE).stat().st_mtime
    assert found.updated_at > found.started_at, "it was started in 1970 and its state was written just now"


def test_a_daemon_with_no_state_is_still_listed_by_the_name_of_its_folder(folders):
    entry = Registry().record(folders / "project", "01odd", create=True)
    entry.log("something")

    (found,) = daemons.list_daemons()

    assert found.session_id == "01odd" and found.status == "dead" and found.workspace == ""


def test_a_warm_daemon_listing_reuses_parsed_states_and_unchanged_folders(folders, monkeypatch):
    project = folders / "project"
    project.mkdir()
    record(project, "01a", started_at=1.0, name="old")

    parsed: list[str] = []
    original = State._load_uncached.__func__

    def parse(cls, folder):
        parsed.append(folder.name)
        return original(cls, folder)

    monkeypatch.setattr(State, "_load_uncached", classmethod(parse))
    walked: list[Path] = []
    original_iterdir = Path.iterdir

    def iterdir(self: Path):
        walked.append(self)
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    first = daemons.list_daemons()
    scans = len(walked)
    assert parsed == ["01a"] and first[0].name == "old"

    second = daemons.list_daemons()
    assert second == first
    assert parsed == ["01a"], "a warm listing did not re-read the state JSON"
    assert len(walked) == scans, "nor walk unchanged workspace folders again"

    entry = Registry().record(project, "01a")
    assert entry.state is not None
    entry.save(dataclasses.replace(entry.state, name="new"))
    changed = daemons.list_daemons()
    assert changed[0].name == "new" and parsed == ["01a", "01a"], "a changed state file is read again"

    entry.end_beat()
    dead = daemons.list_daemons()
    assert dead[0].status == "dead" and parsed == ["01a", "01a"], "liveness is still checked from the heartbeat"
    entry.beat()
    assert daemons.list_daemons()[0].status == "idle"

    record(project, "01b", started_at=2.0)
    assert {item.session_id for item in daemons.list_daemons()} == {"01a", "01b"}
    Registry().record(project, "01b").remove()
    assert {item.session_id for item in daemons.list_daemons()} == {"01a"}


@pytest.mark.skipif(
    os.name == "nt", reason="Windows keeps the creation time, so a restored directory mtime is not a change"
)
def test_a_daemon_added_under_a_restored_folder_mtime_is_still_noticed(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01a", started_at=1.0)
    assert {item.session_id for item in daemons.list_daemons()} == {"01a"}
    before = project.stat()
    record(project, "01b", started_at=2.0)
    os.utime(project, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert {item.session_id for item in daemons.list_daemons()} == {"01a", "01b"}


def test_the_levels_the_sdk_offers_are_the_daemons_own():
    """The SDK and the daemon spell the same native shell levels."""
    from zettcode.daemon import PERMISSIONS

    assert daemons.PERMISSIONS == PERMISSIONS


async def test_spawn_refuses_what_it_can_see_is_wrong_before_it_starts_anything(folders):
    with pytest.raises(ConfigurationError, match="deny, ask, safe, full"):
        await daemons.spawn_daemon(folders, permission="invalid")
    with pytest.raises(ConfigurationError, match="collaboration mode"):
        await daemons.spawn_daemon(folders, collaboration_mode="other")
    with pytest.raises(ConfigurationError, match="No such directory"):
        await daemons.spawn_daemon(folders / "absent")
    with pytest.raises(ConfigurationError, match="system prompt"):
        await daemons.spawn_daemon(folders, system_prompt=" \n\t ")


async def test_spawn_forwards_an_omitted_permission_to_the_process_layer(folders, monkeypatch):
    started: list[dict[str, object]] = []

    def start(self, workspace, **options):
        started.append({"workspace": workspace, **options})
        record(workspace, "01made", name=options["name"], permission=options["permission"])
        return Registry().find("01made")

    monkeypatch.setattr(Daemons, "start", start)
    project = folders / "project"
    project.mkdir()

    made = await daemons.spawn_daemon(project, name="review", model="deep", effort="low", title="Fix the parser")

    assert started == [
        {
            "workspace": project,
            "model": "deep",
            "effort": "low",
            "resume": None,
            "harness": None,
            "name": "review",
            "title": "Fix the parser",
            "permission": None,
            "collaboration_mode": None,
            "system_prompt": None,
            "plugin_state": None,
            "inherited_permission": None,
        }
    ]
    assert made.session_id == "01made" and made.name == "review"
    assert made.harness == "zettcode"


async def test_active_client_passes_external_modes_to_spawn(folders, monkeypatch):
    config = config_for(folders)

    def start(self, workspace, **options):
        assert options["harness"] == "codex"
        assert options["permission"] == "workspace-write"
        assert options["collaboration_mode"] == "plan"
        entry = Registry().record(workspace, "01made", create=True)
        entry.save(
            State(
                "01made",
                str(workspace),
                0,
                "idle",
                "token",
                1.0,
                harness=options["harness"],
                permission=options["permission"],
                collaboration_mode=options["collaboration_mode"],
            )
        )
        return entry

    monkeypatch.setattr(Daemons, "start", start)
    async with Client(config=config) as client:
        spawned = await client.spawn_daemon(harness="codex", permission="workspace-write", collaboration_mode="plan")
    assert (spawned.harness, spawned.permission, spawned.collaboration_mode) == ("codex", "workspace-write", "plan")
    assert daemons.list_daemons()[0].collaboration_mode == "plan"


async def test_active_client_resume_does_not_replace_saved_ask_with_full(folders, monkeypatch):
    config = config_for(folders)
    entry = Registry().record(config.workspace, "01saved", create=True)
    entry.save(State("01saved", str(config.workspace.resolve()), 0, "idle", "token", 1.0, permission="ask"))
    levels = []

    def child(argv, *_args, **_kwargs):
        levels.append(argv[argv.index("--permission") + 1])
        return object()

    monkeypatch.setattr("zettcode.daemon.process._Child", child)
    monkeypatch.setattr(Daemons, "_await", lambda *_args: entry)
    async with Client(config=config, permission="full") as client:
        await client.spawn_daemon(resume=" 01saved ")
        await client.spawn_daemon(resume="01saved", permission="deny")
        await client.spawn_daemon()
    assert levels == ["ask", "deny", "full"]


async def test_spawn_hands_the_role_to_the_daemon_and_a_record_lists_it_back(folders, monkeypatch):
    """The role is the daemon's own, so it travels to the child and comes back on the record ``list`` reads."""
    started: list[dict[str, object]] = []

    def start(self, workspace, **options):
        started.append({"workspace": workspace, **options})
        record(
            workspace,
            "01role",
            name=options["name"],
            permission=options["permission"],
            system_prompt=options["system_prompt"],
        )
        return Registry().find("01role")

    monkeypatch.setattr(Daemons, "start", start)
    project = folders / "project"
    project.mkdir()
    role = "You review changes. You never edit: you report what to change."

    made = await daemons.spawn_daemon(project, name="reviewer", system_prompt=f"  {role}\n")

    assert started[0]["system_prompt"] == role, "trimmed before it reaches the child"
    assert made.system_prompt == role
    assert daemons.list_daemons()[0].system_prompt == role


async def test_a_daemons_label_can_be_changed_and_one_that_is_not_there_says_so(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01d", name="old")

    changed = await daemons.update_daemon("01d", name="new")

    assert changed.name == "new"
    assert daemons.list_daemons()[0].name == "new"
    with pytest.raises(SessionNotFoundError):
        await daemons.update_daemon("01nope", name="x")


async def test_naming_a_running_daemons_session_through_the_sdk_is_refused(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01d")

    with pytest.raises(ConfigurationError, match="stop it"):
        await daemons.update_daemon("01d", title="Taken over")


async def test_a_daemon_that_never_became_reachable_says_what_it_said(folders, monkeypatch):
    def start(self, workspace, **options):
        raise SpawnFailed("no model is configured", folders / "spawn.log")

    monkeypatch.setattr(Daemons, "start", start)

    with pytest.raises(DaemonStartError, match="no model") as raised:
        await daemons.spawn_daemon(folders)

    assert raised.value.log == str(folders / "spawn.log")


async def test_stopping_a_daemon_removes_its_record_and_an_unknown_one_is_not_found(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01gone", pid=2**22 + 17)

    assert "gone" in await daemons.stop_daemon("01gone")
    assert daemons.list_daemons() == []
    with pytest.raises(SessionNotFoundError):
        await daemons.stop_daemon("01gone")


def test_a_daemons_log_is_read_from_its_end_and_an_unknown_daemon_has_none(folders):
    project = folders / "project"
    project.mkdir()
    record(project, "01log")
    entry = Registry().find("01log")
    assert entry is not None
    assert daemons.daemon_log("01log") == ""
    for number in range(5):
        entry.log(f"line {number}")

    tail = daemons.daemon_log("01log", lines=2).splitlines()

    assert [line.split(" ", 2)[2] for line in tail] == ["line 3", "line 4"]
    with pytest.raises(SessionNotFoundError):
        daemons.daemon_log("01none")


async def test_session_totals_reads_a_session_by_its_folder_or_finds_one_whose_folder_is_unknown(tmp_path):
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from zettcode.engine.storage import SessionStore

    work = tmp_path / "work"
    work.mkdir()
    store = SessionStore(tmp_path / "store", work)
    usage = ModelUsage(
        input_tokens=1000,
        output_tokens=100,
        cache_read_tokens=900,
        cache_write_tokens=0,
        reasoning_tokens=0,
        cache_reported=True,
    )
    await store.append("01s", "r1", UserMessage(content="q"))
    await store.append("01s", "r1", AssistantMessage(content="a", model="m"), usage=usage)

    named = daemons.session_totals({str(work): ["01s", "01missing"]}, store=tmp_path / "store")
    lost = daemons.session_totals({}, store=tmp_path / "store", unplaced=["01s", "../01s", "01missing"])

    assert set(named) == {"01s"} and named["01s"].requests == 1
    assert named["01s"].cache_share == 0.9
    assert set(lost) == {"01s"} and lost["01s"].input_tokens == 1000, "found in the store with no folder named"
    assert daemons.session_totals({"": ["01s"]}, store=tmp_path / "store") == {}, "no folder, no lookup"


async def test_kept_readers_are_reused_and_a_session_found_nowhere_is_not_searched_for_on_every_call(
    tmp_path, monkeypatch
):
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from zettcode.engine.storage import SessionStore
    from zettcode.engine.storage import ledger as ledger_module

    work = tmp_path / "work"
    work.mkdir()
    store = SessionStore(tmp_path / "store", work)
    usage = ModelUsage(
        input_tokens=10,
        output_tokens=1,
        cache_read_tokens=5,
        cache_write_tokens=0,
        reasoning_tokens=0,
        cache_reported=True,
    )
    await store.append("01s", "r1", UserMessage(content="q"))
    await store.append("01s", "r1", AssistantMessage(content="a", model="m"), usage=usage)
    made: list[object] = []
    real = ledger_module.LedgerReader.at

    def counting(folder, **kwargs):
        made.append(folder)
        return real(folder, **kwargs)

    monkeypatch.setattr(ledger_module.LedgerReader, "at", staticmethod(counting))
    now = [0.0]
    readers = daemons.UsageReaders(clock=lambda: now[0])
    ask = {"wanted": {str(work): ["01s"]}, "store": tmp_path / "store", "readers": readers}

    daemons.session_totals(**ask, unplaced=["01gone"])
    daemons.session_totals(**ask, unplaced=["01gone"])

    assert len(made) == 1, "the second call used the reader the first one made"
    assert not readers.worth_searching("01gone"), "a session found nowhere is left alone for a while"
    now[0] = readers.RETRY + 1
    assert readers.worth_searching("01gone"), "and looked for again later, in case it has appeared"

    lost = daemons.session_totals({}, store=tmp_path / "store", unplaced=["01s"], readers=readers)
    assert lost["01s"].input_tokens == 10 and readers.folder_of("01s") is not None
    again = daemons.session_totals({}, store=tmp_path / "store", unplaced=["01s"], readers=readers)
    assert again["01s"].input_tokens == 10, "a session found once is read from the folder that was remembered"


async def _one_reply(tmp_path, session="01s"):
    """A store holding one session with one counted reply, and the workspace it belongs to."""
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from zettcode.engine.storage import SessionStore

    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    store = SessionStore(tmp_path / "store", work)
    usage = ModelUsage(
        input_tokens=10,
        output_tokens=1,
        cache_read_tokens=5,
        cache_write_tokens=0,
        reasoning_tokens=0,
        cache_reported=True,
    )
    await store.append(session, "r1", UserMessage(content="q"))
    await store.append(session, "r1", AssistantMessage(content="a", model="m"), usage=usage)
    return work, store


async def test_a_workspace_folder_that_is_renamed_is_followed_not_read_as_empty(tmp_path):
    work, store = await _one_reply(tmp_path)
    readers = daemons.UsageReaders()
    ask = {"wanted": {str(work): ["01s"]}, "store": tmp_path / "store", "readers": readers}
    assert daemons.session_totals(**ask)["01s"].input_tokens == 10

    moved = store.workspace_dir.with_name("moved-by-an-opening-terminal")
    store.workspace_dir.rename(moved)
    # The workspace now resolves to a folder with nothing in it yet, as it does after a rename: the kept reader must not
    # keep answering from the old place.
    assert daemons.session_totals(**ask) == {}

    moved.rename(store.workspace_dir)
    assert daemons.session_totals(**ask)["01s"].input_tokens == 10, "back where the workspace names it, it reads again"


async def test_a_folder_is_one_reader_whether_it_was_reached_by_workspace_or_by_looking(tmp_path):
    work, store = await _one_reply(tmp_path)
    readers = daemons.UsageReaders()

    daemons.session_totals({str(work): ["01s"]}, store=tmp_path / "store", unplaced=["01other"], readers=readers)
    first = readers.reader(tmp_path / "store", work)

    assert first is readers.reader_at(store.workspace_dir)
    assert len(readers._readers) == 1


async def test_a_remembered_folder_that_disappears_is_searched_for_again(tmp_path):
    _, store = await _one_reply(tmp_path)
    readers = daemons.UsageReaders()
    ask = {"wanted": {}, "store": tmp_path / "store", "readers": readers, "unplaced": ["01s"]}
    assert daemons.session_totals(**ask)["01s"].input_tokens == 10
    assert readers.folder_of("01s") is not None

    moved = store.workspace_dir.with_name("elsewhere")
    store.workspace_dir.rename(moved)

    assert "01s" not in daemons.session_totals(**ask), "the call that finds the old place empty says so, and forgets it"
    assert readers.folder_of("01s") is None
    assert daemons.session_totals(**ask)["01s"].input_tokens == 10, "the next one searches and finds the new folder"
    assert readers.folder_of("01s") == moved


async def test_a_store_that_cannot_be_listed_does_not_mark_a_session_as_missed(tmp_path):
    readers = daemons.UsageReaders()

    assert daemons.session_totals({}, store=tmp_path / "no-such-store", unplaced=["01x"], readers=readers) == {}

    assert readers.worth_searching("01x"), "an unreadable store says nothing about the session"


async def test_what_a_call_did_not_use_is_dropped_from_the_kept_maps(tmp_path):
    work, _ = await _one_reply(tmp_path)
    readers = daemons.UsageReaders()
    daemons.session_totals({str(work): ["01s"]}, store=tmp_path / "store", unplaced=["01gone"], readers=readers)
    assert "01gone" in readers._missed and len(readers._readers) == 1

    daemons.session_totals({}, store=tmp_path / "store", readers=readers)

    assert not readers._missed and not readers._readers and not readers._folders
