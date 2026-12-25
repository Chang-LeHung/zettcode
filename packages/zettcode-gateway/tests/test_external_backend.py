"""The gateway's external backend: register, receive, send, and read without owning a ZettCode session."""

from __future__ import annotations

import os
import pathlib
from uuid import uuid4

import pytest
from zett_agent.messages import AssistantMessage, UserMessage

from broker_helpers import Host, Inbox, RawPeer, client_for, eventually, reason, session
from zettcode.broker.choices import APPROVAL_OPTIONS
from zettcode.engine.storage.store import SessionStore
from zettcode.gateway.external_backend import ExternalBackend
from zettcode.gateway.service import GatewayError
from zettcode.sdk.errors import SendError, SessionNotFoundError
from zettcode.sdk.types import IncomingMessage, Receipt

A = "01a10b75-aaaa-7000-8000-000000000001"
B = "02b20c86-bbbb-7000-8000-000000000002"


@pytest.fixture
async def host(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    server = Host(tmp_path / "broker")
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def test_the_backend_registers_receives_and_replies(host, tmp_path):
    seen: list[IncomingMessage] = []

    def receive(message: IncomingMessage) -> Receipt:
        seen.append(message)
        return Receipt(True, disposition="delivered")

    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(receive, lambda: None)
    try:
        assert backend.reachable
        assert backend.gateway_id.startswith("web-")

        inbox = Inbox()
        sender = client_for(host.directory, on_message=inbox)
        sender.set_session(session(A, "Sender"))
        await sender.start()
        assert await sender.wait_connected(3)
        assert await sender.wait_registered(3)

        delivered = await sender.send(backend.gateway_id, "hello")
        assert delivered.disposition == "delivered"
        await eventually(lambda: seen)
        assert seen[0].text == "hello"
        assert backend.stamp(sender.session.session_id, "") is None
        assert [message.text for message in await backend.history(sender.session.session_id, "")] == ["hello"]
        assert [peer.session_id for peer in backend.peers()] == [sender.session.session_id]

        with pytest.raises(SendError):
            await backend.send(sender.session.session_id, "x", images=[object()])  # type: ignore[list-item]

        # The peer does not take direct prompts, so a raw ask arrives the ordinary way and says so.
        asked = await backend.send(sender.session.session_id, "raw", direct=True)
        assert asked.direct is False
        await eventually(lambda: inbox.messages)
        inbox.messages.clear()

        await backend.send(sender.session.session_id, "back")
        await eventually(lambda: inbox.messages)
        assert inbox.messages[0].text == "back"
        await sender.close()
    finally:
        await backend.close()


async def test_a_gateway_stream_watch_is_not_an_inbox_for_shell_approvals(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda _: Receipt(True), lambda: None)
    try:
        owner = await RawPeer.connect(host.broker.port, token=host.token)
        try:
            assert (await owner.register(A, "Native daemon"))["op"] == "done"
            backend.watch(A)
            await eventually(lambda: any(line["count"] == 1 for line in owner.pushes("watched")))

            answer = await owner.call(
                "choice_open",
                id=str(uuid4()),
                title="Shell approval",
                body="Command: echo hello",
                options=APPROVAL_OPTIONS,
                approval=True,
            )
            assert reason(answer) == "gone", answer
        finally:
            await owner.close()
    finally:
        await backend.close()


async def test_history_is_the_session_store_not_the_gateway_pair(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    root = tmp_path / "sessions"
    store = SessionStore(root, workspace)
    await store.append(B, "request", UserMessage(content="question"))
    await store.append(B, "request", AssistantMessage(content="answer", model="m"))

    backend = ExternalBackend(tmp_path / "gw", sessions_root=root)
    history = await backend.history(B, str(workspace))
    assert [message.text for message in history] == ["question", "answer"]
    assert backend.stamp(B, str(workspace)) == (
        store.session_path(B).stat().st_mtime_ns,
        store.session_path(B).stat().st_size,
    )


async def test_a_damaged_transcript_is_not_replaced_by_the_broker_pair(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    root = tmp_path / "sessions"
    store = SessionStore(root, workspace)
    await store.append(B, "request", UserMessage(content="question"))
    await store.append(B, "request", AssistantMessage(content="answer", model="m"))
    path = store.session_path(B)
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text(lines[0] + "\n{not json\n" + "\n".join(lines[1:]) + "\n", encoding="utf-8")

    backend = ExternalBackend(tmp_path / "gw", sessions_root=root)
    with pytest.raises(SessionNotFoundError):
        await backend.history(B, str(workspace))


async def test_owner_reads_and_writes_follow_a_broker_restart(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda _: Receipt(True), lambda: None)
    try:
        await backend.graph()
        token = host.token
        await host.stop()
        await host.start()
        assert host.token != token
        # Owner HTTP calls follow the new note independently of the gateway WebSocket's reconnect backoff.
        member = client_for(host.directory)
        member.set_session(session(A, "Member"))
        await member.start()
        try:
            assert await member.wait_connected(5)
            assert await member.wait_registered(5)
            await backend.create_group("after-restart", [A])
            graph = await backend.graph()
            assert any(group["name"] == "after-restart" for group in graph["groups"])
        finally:
            await member.close()
    finally:
        await backend.close()


async def test_owner_reads_report_a_closed_broker(tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    with pytest.raises(GatewayError):
        await backend.graph()


async def test_stopping_a_daemon_keeps_its_record_so_it_can_be_started_again(tmp_path, monkeypatch):
    """The page says a stopped daemon stays listed as offline and can be started again; that needs its record."""
    asked: list[dict[str, object]] = []

    async def stop_daemon(session_id: str, *, force: bool = False, keep: bool = False) -> str:
        asked.append({"session_id": session_id, "force": force, "keep": keep})
        return "stopped; its record was kept"

    from zettcode.sdk import daemons as sdk_daemons

    monkeypatch.setattr(sdk_daemons, "stop_daemon", stop_daemon)

    said = await ExternalBackend(tmp_path / "gw").stop("01d", force=True)

    assert said == "stopped; its record was kept"
    assert asked == [{"session_id": "01d", "force": True, "keep": True}]


async def test_a_watched_session_s_pieces_reach_the_gateway_as_stream_events(host, tmp_path):
    heard = []
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda message: Receipt(True, disposition="delivered"), lambda: None)
    try:
        backend.on_stream(heard.append)
        streamer = client_for(host.directory, on_message=Inbox())
        streamer.set_session(session(A, "Streamer"))
        await streamer.start()
        assert await streamer.wait_connected(3)
        assert await streamer.wait_registered(3)
        backend.watch(A)
        await eventually(lambda: streamer.watched)
        streamer.publish({"t": "text", "text": "hel"})
        streamer.publish({"t": "tool", "id": "c1", "name": "read", "brief": "a.py"})
        streamer.publish({"t": "tool_end", "id": "c1", "ok": True})
        await eventually(lambda: len(heard) == 3)
        assert [(item.kind, item.text, item.call_id, item.ok) for item in heard] == [
            ("text", "hel", "", None),
            ("tool", "", "c1", None),
            ("tool_end", "", "c1", True),
        ]
        await streamer.close()
    finally:
        await backend.close()


async def test_a_session_the_broker_has_never_heard_of_has_an_empty_conversation(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda message: Receipt(True, disposition="delivered"), lambda: None)
    try:
        assert await backend.history("01a1df6b-5f00-7596-8270-a5103e5ddf18", "") == []
    finally:
        await backend.close()


async def test_a_stopped_daemon_with_no_stored_conversation_has_nothing_to_resume(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw", tmp_path / "sessions")
    await backend.start(lambda message: Receipt(True, disposition="delivered"), lambda: None)
    try:
        with pytest.raises(SessionNotFoundError):
            await backend.history("01a1df6b-5f00-7596-8270-a5103e5ddf18", str(tmp_path))
    finally:
        await backend.close()


async def test_a_broker_refusal_that_is_not_about_the_session_still_raises(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda message: Receipt(True, disposition="delivered"), lambda: None)
    try:
        backend._owner = None  # the owner client is gone: the read is refused as "broker", not as an unknown session
        with pytest.raises(GatewayError) as refused:
            await backend.history("01a1df6b-5f00-7596-8270-a5103e5ddf18", "")
        assert refused.value.code == "broker"
    finally:
        await backend.close()


async def test_spawn_forwards_harness_and_collaboration_mode(tmp_path, monkeypatch):
    from zettcode.sdk import daemons as sdk_daemons
    from zettcode.sdk.types import DaemonInfo

    asked: list[dict[str, object]] = []

    async def spawn_daemon(workspace, **options):
        asked.append({"workspace": str(workspace), **options})
        return DaemonInfo(session_id="01d", workspace=str(workspace), harness=options.get("harness"))

    monkeypatch.setattr(sdk_daemons, "spawn_daemon", spawn_daemon)
    backend = ExternalBackend(tmp_path / "gw")

    info = await backend.spawn(
        tmp_path,
        model="gpt-5-codex",
        effort="high",
        resume=None,
        name="reviewer",
        permission="workspace-write",
        system_prompt="Review changes.",
        harness="codex",
        collaboration_mode="plan",
    )
    await backend.spawn(
        tmp_path, model=None, effort=None, resume=None, name=None, permission="safe", system_prompt=None
    )

    assert asked[0] == {
        "workspace": str(tmp_path),
        "model": "gpt-5-codex",
        "effort": "high",
        "resume": None,
        "name": "reviewer",
        "permission": "workspace-write",
        "system_prompt": "Review changes.",
        "harness": "codex",
        "collaboration_mode": "plan",
    }
    assert asked[1]["harness"] is None and asked[1]["collaboration_mode"] is None
    assert info.harness == "codex"


def test_the_harness_catalog_is_metadata_only_and_lists_known_harnesses_first(tmp_path, monkeypatch):
    from dataclasses import replace

    from zettcode.gateway.backend import SdkBackend
    from zettcode.harness import Capabilities, HarnessDescriptor
    from zettcode.sdk import harnesses as sdk_harnesses

    installed = sdk_harnesses.external_backends()
    backends = {
        name: replace(backend, factory=lambda: pytest.fail("the catalog loaded an adapter"))
        for name, backend in installed.items()
    }
    backends["aaa-custom"] = sdk_harnesses.ExternalBackend(
        HarnessDescriptor(
            "aaa-custom",
            "Custom",
            Capabilities(resume=True, daemon_workspace_write=True, daemon_plan=True, user_questions=True),
        ),
        lambda: pytest.fail("the catalog loaded an adapter"),
    )
    monkeypatch.setattr(sdk_harnesses, "external_backends", lambda: backends)

    for backend in (SdkBackend(tmp_path, tmp_path / "gw"), ExternalBackend(tmp_path / "gw")):
        catalog = backend.harnesses()
        ids = [entry["id"] for entry in catalog]
        known = [name for name in ("codex", "claude-code", "agy") if name in backends]
        assert ids[: len(known)] == known
        assert ids[len(known) :] == ["aaa-custom"]
        by_id = {entry["id"]: entry for entry in catalog}
        assert by_id["aaa-custom"] == {
            "id": "aaa-custom",
            "title": "Custom",
            "permissions": ["deny", "workspace-write"],
            "default_permission": "deny",
            "models": [],
            "collaboration_modes": ["default", "plan"],
        }
        if "codex" in by_id:
            supported = os.name == "posix"
            assert by_id["codex"]["permissions"] == (["read-only", "workspace-write"] if supported else [])
            assert by_id["codex"]["default_permission"] == ("workspace-write" if supported else None)
            assert by_id["codex"]["collaboration_modes"] == (["default", "plan"] if supported else [])
        if "claude-code" in by_id:
            assert by_id["claude-code"]["permissions"] == ["deny", "auto"]
            assert by_id["claude-code"]["default_permission"] == "auto"
            assert by_id["claude-code"]["models"] == [
                {"id": "sonnet", "label": "Claude Sonnet (fallback alias)"},
                {"id": "opus", "label": "Claude Opus (fallback alias)"},
                {"id": "haiku", "label": "Claude Haiku (fallback alias)"},
            ]
            assert by_id["claude-code"]["collaboration_modes"] == ["default"]
        if "agy" in by_id:
            supported = os.name == "posix"
            assert by_id["agy"]["permissions"] == (["auto"] if supported else [])
            assert by_id["agy"]["default_permission"] == ("auto" if supported else None)
            assert by_id["agy"]["collaboration_modes"] == (["default"] if supported else [])


def test_the_harness_catalog_reports_agy_daemons_unavailable_on_windows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from zettcode.gateway.backend import SdkBackend
    from zettcode.sdk import harnesses as sdk_harnesses

    if "agy" not in sdk_harnesses.external_backends():
        pytest.skip("the AGY harness is not installed")
    monkeypatch.setattr(sdk_harnesses, "os", SimpleNamespace(name="nt"))

    catalog = {entry["id"]: entry for entry in SdkBackend(tmp_path, tmp_path / "gw").harnesses()}

    assert catalog["agy"] == {
        "id": "agy",
        "title": "AGY",
        "permissions": [],
        "default_permission": None,
        "models": [],
        "collaboration_modes": [],
    }


async def test_harness_models_uses_the_installed_discovery_and_reports_unknown_harnesses(tmp_path, monkeypatch):
    from zettcode.gateway.backend import SdkBackend
    from zettcode.harness import Capabilities, HarnessDescriptor, HarnessModel
    from zettcode.sdk import harnesses as sdk_harnesses

    discovered: list[pathlib.Path] = []
    fallback: list[pathlib.Path] = []

    async def discover(workspace: pathlib.Path) -> tuple[HarnessModel, ...]:
        discovered.append(workspace)
        return (HarnessModel("gpt-5", "GPT-5"),)

    async def broken(workspace: pathlib.Path) -> tuple[HarnessModel, ...]:
        fallback.append(workspace)
        raise OSError("CLI failed")

    static = HarnessDescriptor(
        "probed",
        "Probed",
        Capabilities(resume=True, select_model=True),
        (HarnessModel("static", "Static"),),
    )
    failing = HarnessDescriptor(
        "fallback",
        "Fallback",
        Capabilities(resume=True, select_model=True),
        (HarnessModel("kept", "Kept"),),
    )
    backends = {
        "probed": sdk_harnesses.ExternalBackend(static, lambda: pytest.fail("loaded an adapter"), discover),
        "fallback": sdk_harnesses.ExternalBackend(failing, lambda: pytest.fail("loaded an adapter"), broken),
    }
    monkeypatch.setattr(sdk_harnesses, "external_backends", lambda: backends)
    work = tmp_path / "project"

    for backend in (SdkBackend(tmp_path, tmp_path / "gw"), ExternalBackend(tmp_path / "gw")):
        assert await backend.harness_models("probed", work) == ([("gpt-5", "GPT-5")], False)
        assert await backend.harness_models("fallback", work) == ([("kept", "Kept")], True)
        with pytest.raises(ValueError, match="no external harness called 'nope'"):
            await backend.harness_models("nope", work)
    assert discovered == [work, work] and fallback == [work, work]


def test_harnesses_report_whether_their_daemon_accepts_an_effort(tmp_path, monkeypatch):
    from zettcode.gateway.backend import SdkBackend
    from zettcode.harness import Capabilities, HarnessDescriptor
    from zettcode.sdk import harnesses as sdk_harnesses

    def descriptor(name: str, **capabilities: bool) -> HarnessDescriptor:
        return HarnessDescriptor(name, name.title(), Capabilities(resume=True, **capabilities))

    backends = {
        "select": sdk_harnesses.ExternalBackend(
            descriptor("select", select_effort=True), lambda: pytest.fail("loaded an adapter")
        ),
        "open": sdk_harnesses.ExternalBackend(
            descriptor("open", open_effort=True), lambda: pytest.fail("loaded an adapter")
        ),
        "none": sdk_harnesses.ExternalBackend(descriptor("none"), lambda: pytest.fail("loaded an adapter")),
    }
    monkeypatch.setattr(sdk_harnesses, "external_backends", lambda: backends)

    for backend in (SdkBackend(tmp_path, tmp_path / "gw"), ExternalBackend(tmp_path / "gw")):
        assert backend.harness_supports_effort("select") is True
        assert backend.harness_supports_effort("open") is True
        assert backend.harness_supports_effort("none") is False
        assert backend.harness_supports_effort("missing") is False


async def test_external_history_reports_an_unreadable_journal_as_not_found(tmp_path, monkeypatch):
    from zettcode.gateway.backend import SdkBackend
    from zettcode.sdk import daemons as sdk_daemons

    async def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(sdk_daemons, "daemon_history_page", broken)
    for backend in (SdkBackend(tmp_path, tmp_path / "gw"), ExternalBackend(tmp_path / "gw")):
        with pytest.raises(SessionNotFoundError):
            await backend.external_history("01d", "/w", "codex")
        with pytest.raises(ValueError, match="invalid external history page bounds"):
            await backend.external_history("01d", "/w", "codex", limit=0)


async def test_external_history_and_stamp_read_the_local_journal_without_a_daemon_record(tmp_path, monkeypatch):
    from zettcode.daemon.external import history_for
    from zettcode.daemon.state import Registry
    from zettcode.harness import Prompt

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = tmp_path / "project"
    workspace.mkdir()
    session_id = str(uuid4())
    backend = ExternalBackend(tmp_path / "gw")

    assert backend.external_stamp(session_id, str(workspace), "codex") is None
    assert not (tmp_path / "daemon").exists(), "asking for a stamp must not create the daemon folder"
    with pytest.raises(SessionNotFoundError):
        await backend.external_history(session_id, str(workspace), "codex")
    with pytest.raises(SessionNotFoundError):
        await backend.external_history("not-a-uuid", str(workspace), "codex")

    root = Registry()
    journal = history_for(root, str(workspace), session_id)
    journal.initialize(session_id, "codex", "gpt-5")
    turn = journal.begin(Prompt("hello"), sender="User", via="user", group=None)
    journal.append(turn, "assistant", text="hi")
    seen = journal.path.stat()
    assert root.find(session_id) is None, "the journal is readable without a daemon record"
    assert backend.external_stamp(session_id, str(workspace), "codex") == (seen.st_mtime_ns, seen.st_size)
    assert backend.external_stamp(session_id, str(workspace), "claude-code") is None

    page = await backend.external_history(session_id, str(workspace), "codex")
    assert [event.kind for event in page.events] == ["user", "assistant"]
    assert page.events[1].payload["text"] == "hi"
    with pytest.raises(SessionNotFoundError):
        await backend.external_history(session_id, str(workspace), "claude-code")

    metadata = journal.path.with_name("events.jsonl.meta.json")
    metadata.write_text("{not json", encoding="utf-8")
    assert backend.external_stamp(session_id, str(workspace), "codex") is None
    with pytest.raises(SessionNotFoundError):
        await backend.external_history(session_id, str(workspace), "codex")


def test_external_stamp_delegates_to_the_sdk(tmp_path, monkeypatch):
    from zettcode.sdk import daemons as sdk_daemons

    asked: list[tuple[str, str, str]] = []

    def stamp(workspace, session_id, harness):
        asked.append((workspace, session_id, harness))
        return (7, 9)

    monkeypatch.setattr(sdk_daemons, "daemon_history_stamp", stamp)

    assert ExternalBackend(tmp_path / "gw").external_stamp("01d", "/w", "codex") == (7, 9)
    assert asked == [("/w", "01d", "codex")]


async def test_peers_carry_the_harness_the_broker_reports(host, tmp_path):
    backend = ExternalBackend(tmp_path / "gw")
    await backend.start(lambda _: Receipt(True, disposition="delivered"), lambda: None)
    try:
        owner = await RawPeer.connect(host.broker.port, token=host.token)
        try:
            assert (await owner.register(A, "Codex daemon", harness="codex"))["op"] == "done"
            await eventually(lambda: backend.peers())
            peer = backend.peers()[0]
            assert (peer.session_id, peer.harness) == (A, "codex")
        finally:
            await owner.close()
    finally:
        await backend.close()
