"""Installed descriptors route execution but are not needed to read saved state or history."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from importlib.metadata import EntryPoint
from types import ModuleType
from unittest.mock import AsyncMock, PropertyMock
from uuid import uuid4

import pytest

from zettcode.daemon import external, run
from zettcode.daemon.cli import _build_parser
from zettcode.daemon.process import Daemons, SpawnFailed
from zettcode.daemon.state import Registry, State
from zettcode.harness import Capabilities, Harness, HarnessDescriptor, HarnessModel, HarnessRegistration, Prompt
from zettcode.sdk import harnesses
from zettcode.sdk.daemons import daemon_history_page, list_daemons
from zettcode.sdk.hub import hub_markdown

DESCRIPTOR = HarnessDescriptor(
    "second-harness", "Second Harness", Capabilities(resume=True, select_model=True), (HarnessModel("m", "Second M"),)
)


def point(name, target):
    return EntryPoint(name, target, harnesses.ENTRY_POINT_GROUP)


@pytest.fixture
def installed(monkeypatch):
    # Keep the normal process cache intact for tests that use installed Claude metadata.
    points = list(harnesses.entry_points(group=harnesses.ENTRY_POINT_GROUP))
    monkeypatch.setattr(
        harnesses, "entry_points", lambda *, group: points if group == harnesses.ENTRY_POINT_GROUP else []
    )
    harnesses.external_backends.cache_clear()
    yield points
    harnesses.external_backends.cache_clear()


async def test_a_second_installed_harness_routes_only_execution_to_its_factory(tmp_path, monkeypatch, installed):
    class Adapter(Harness):
        id = DESCRIPTOR.id
        title = DESCRIPTOR.title
        capabilities = DESCRIPTOR.capabilities

        @asynccontextmanager
        async def open(self, options):
            pytest.fail("the daemon router should delegate opening")
            yield

    adapter = Adapter()
    loaded = []

    def build():
        loaded.append(adapter)
        return adapter

    catalog = ModuleType("test_harness_metadata")
    catalog.registration = HarnessRegistration(DESCRIPTOR, build)
    monkeypatch.setitem(sys.modules, catalog.__name__, catalog)
    installed.append(point(DESCRIPTOR.id, "test_harness_metadata:registration"))

    assert harnesses.harness_ids() == ("zettcode", "agy", "claude-code", "codex", DESCRIPTOR.id)
    assert harnesses.external_backends()[DESCRIPTOR.id].descriptor.models == (HarnessModel("m", "Second M"),)
    parser, _ = _build_parser(with_plugins=False)
    args = parser.parse_args(["spawn", "--harness", DESCRIPTOR.id, "--model", "m"])
    assert (args.harness, args.model) == (DESCRIPTOR.id, "m")
    assert not loaded

    async def serve(options, actual):
        assert (options.harness, options.model, options.permission) == (DESCRIPTOR.id, "m", "deny")
        assert actual is adapter
        return 42

    monkeypatch.setattr(external, "serve_external", serve)
    monkeypatch.setattr(run, "_client", lambda *_: pytest.fail("fell back to the native runtime"))
    options = run.Options(tmp_path, "token", harness=DESCRIPTOR.id, model="m", permission="deny")
    assert await run.serve(options) == 42
    assert loaded == [adapter]


@pytest.mark.parametrize("result", ["live", "empty", "invalid", "error", "timeout"])
async def test_optional_workspace_model_discovery(tmp_path, monkeypatch, result):
    live = (HarnessModel("fable", "claude-fable-5-2 (fable)"),)
    calls = []
    cancelled = asyncio.Event()

    async def discover(workspace):
        calls.append(workspace)
        if result == "live":
            return live
        if result == "invalid":
            return (HarnessModel("bad:id", "Bad"),)
        if result == "error":
            raise OSError("CLI failed")
        if result == "timeout":
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return ()

    from dataclasses import replace

    module = ModuleType("test_harness_probe")
    probe_descriptor = replace(DESCRIPTOR, startup_timeout=0.05) if result == "timeout" else DESCRIPTOR
    module.registration = HarnessRegistration(probe_descriptor, lambda: pytest.fail("loaded adapter"), discover)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(harnesses, "_MODEL_DISCOVERY_TIMEOUT", 0.05)
    backend = harnesses.discover_harnesses([point(DESCRIPTOR.id, "test_harness_probe:registration")])[DESCRIPTOR.id]
    assert backend.descriptor.models == DESCRIPTOR.models
    assert not calls
    assert await backend.discover_models(tmp_path) == ((live, False) if result == "live" else (DESCRIPTOR.models, True))
    assert calls == [tmp_path]
    assert cancelled.is_set() == (result == "timeout")


def test_a_descriptor_title_with_control_characters_is_ignored(monkeypatch, caplog):
    bad = HarnessDescriptor("bad-title", "Bad\x1b[0m", Capabilities(resume=True, select_model=True))
    module = ModuleType("test_harness_bad_title")
    module.registration = HarnessRegistration(bad, lambda: pytest.fail("loaded an adapter during discovery"))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert harnesses.discover_harnesses([point("bad-title", "test_harness_bad_title:registration")]) == {}
    assert "bad-title" in caplog.text


def test_explicit_auto_follows_operator_approval_rather_than_the_harness_id():
    from zettcode.daemon.process import _check_external_options

    capabilities = Capabilities(operator_approval=True, interrupt_timeout=1.0)
    _check_external_options("third-party", "Third Party", capabilities, "auto", "default", None, None, {}, {})


def test_daemon_permission_modes_come_from_adapter_capabilities_and_the_platform():
    from zettcode.sdk.harnesses import daemon_default_permission, daemon_permissions

    claude = Capabilities(resume=True, operator_approval=True, interrupt_timeout=1.0)
    assert daemon_permissions("claude-code", claude) == ("deny", "auto")
    assert daemon_default_permission("claude-code", claude) == "auto"

    codex = Capabilities(resume=True, daemon_read_only=True, daemon_workspace_write=True)
    assert daemon_permissions("codex", codex, platform="posix") == ("read-only", "workspace-write")
    assert daemon_default_permission("codex", codex, platform="posix") == "workspace-write"
    assert daemon_permissions("codex", codex, platform="nt") == ()
    assert daemon_default_permission("codex", codex, platform="nt") is None

    agy = Capabilities(
        resume=True, operator_approval=True, interrupt_timeout=1.0, daemon_plan=True, user_questions=True
    )
    assert daemon_permissions("agy", agy) == ("auto",)
    assert daemon_default_permission("agy", agy) == "auto"
    assert daemon_permissions("deny-only", Capabilities(resume=True)) == ("deny",)
    assert daemon_default_permission("deny-only", Capabilities(resume=True)) == "deny"
    read_only = Capabilities(resume=True, daemon_read_only=True)
    assert daemon_permissions("read-only", read_only, platform="posix") == ("read-only",)
    assert daemon_default_permission("read-only", read_only, platform="posix") == "read-only"
    assert daemon_permissions("read-only", read_only, platform="nt") == ()
    assert daemon_default_permission("read-only", read_only, platform="nt") is None
    assert daemon_permissions("posix-only", Capabilities(resume=True, daemon_posix_only=True), platform="nt") == ()
    assert (
        daemon_default_permission("posix-only", Capabilities(resume=True, daemon_posix_only=True), platform="nt")
        is None
    )


def test_new_external_daemons_default_to_auto_approve_or_workspace_write():
    from zettcode.daemon.process import _default_permission

    claude = Capabilities(resume=True, operator_approval=True, interrupt_timeout=1.0)
    assert _default_permission("claude-code", resuming=False, saved=None, capabilities=claude) == "auto"
    agy = Capabilities(resume=True, operator_approval=True, interrupt_timeout=1.0)
    assert _default_permission("agy", resuming=False, saved=None, capabilities=agy) == "auto"
    assert _default_permission("agy", resuming=True, saved=None, capabilities=agy) == "deny"
    codex = Capabilities(resume=True, daemon_read_only=True, daemon_workspace_write=True)
    assert _default_permission("codex", resuming=False, saved=None, capabilities=codex) == (
        "workspace-write" if os.name == "posix" else "read-only"
    )
    assert _default_permission("claude-code", resuming=True, saved=None, capabilities=claude) == "deny"


def test_the_platform_default_is_read_when_called_and_the_daemon_layer_keeps_its_check_order(monkeypatch):
    from types import SimpleNamespace

    from zettcode.daemon.process import SpawnFailed, _check_external_modes
    from zettcode.sdk.harnesses import daemon_default_permission, daemon_permissions, daemon_supported

    codex = Capabilities(resume=True, daemon_read_only=True, daemon_workspace_write=True, daemon_posix_only=True)
    monkeypatch.setattr(harnesses, "os", SimpleNamespace(name="nt"))
    assert not daemon_supported(codex)
    assert daemon_permissions("codex", codex) == ()
    assert daemon_default_permission("codex", codex) is None
    with pytest.raises(SpawnFailed, match="only support --permission read-only or workspace-write"):
        _check_external_modes(codex, "codex", "Codex", "deny", "default")
    planless = Capabilities(
        resume=True, daemon_read_only=True, daemon_posix_only=True, daemon_plan=False, user_questions=True
    )
    with pytest.raises(SpawnFailed, match="do not support --collaboration-mode plan"):
        _check_external_modes(planless, "codex", "Codex", "read-only", "plan")
    with pytest.raises(SpawnFailed, match="not supported on Windows"):
        _check_external_modes(codex, "codex", "Codex", "read-only", "default")


def test_installed_harnesses_report_the_modes_their_daemons_accept(installed):
    from zettcode.sdk.harnesses import daemon_default_permission, daemon_permissions

    assert daemon_permissions("claude-code") == ("deny", "auto")
    assert daemon_default_permission("claude-code") == "auto"
    agy = ("auto",) if os.name == "posix" else ()
    assert daemon_permissions("agy") == agy
    assert daemon_default_permission("agy") == ("auto" if os.name == "posix" else None)
    codex = ("read-only", "workspace-write") if os.name == "posix" else ()
    assert daemon_permissions("codex") == codex
    assert daemon_default_permission("codex") == ("workspace-write" if os.name == "posix" else None)
    assert daemon_permissions("not-installed") == ()
    assert daemon_default_permission("not-installed") is None


def test_the_installed_agy_descriptor_marks_its_daemons_posix_only(installed):
    from zettcode.sdk.harnesses import daemon_default_permission, daemon_permissions, daemon_supported

    capabilities = harnesses.external_backends()["agy"].descriptor.capabilities
    assert capabilities.daemon_posix_only
    assert daemon_supported(capabilities, platform="posix")
    assert not daemon_supported(capabilities, platform="nt")
    assert daemon_permissions("agy", platform="posix") == ("auto",)
    assert daemon_default_permission("agy", platform="posix") == "auto"
    assert daemon_permissions("agy", platform="nt") == ()
    assert daemon_default_permission("agy", platform="nt") is None


def test_a_saved_external_daemon_accepts_auto_for_any_harness(tmp_path):
    from dataclasses import replace

    state = State("s", str(tmp_path), 1, "idle", "t", 1.0, harness="third-party", permission="auto")
    state.save(tmp_path)
    loaded = State.load(tmp_path)
    assert loaded is not None and loaded.permission == "auto"
    state = replace(state, permission="nonsense")
    state.save(tmp_path)
    assert State.load(tmp_path) is None


def test_duplicate_reserved_and_unusable_entries_do_not_hide_other_catalogs(monkeypatch, caplog):
    catalog = ModuleType("test_harness_metadata")
    catalog.valid = HarnessRegistration(DESCRIPTOR, lambda: pytest.fail("loaded an adapter during discovery"))
    catalog.unusable = object()
    monkeypatch.setitem(sys.modules, catalog.__name__, catalog)
    points = [
        point("zettcode", "missing_catalog:registration"),
        point("duplicated", "missing_catalog:registration"),
        point("duplicated", "test_harness_metadata:valid"),
        point("missing", "missing_catalog:registration"),
        point("mismatch", "test_harness_metadata:valid"),
        point("malformed", "test_harness_metadata:unusable"),
        point(DESCRIPTOR.id, "test_harness_metadata:valid"),
    ]
    for ordered in (points, reversed(points)):
        assert tuple(harnesses.discover_harnesses(ordered)) == (DESCRIPTOR.id,)
    for rejected in ("zettcode", "duplicated", "missing", "mismatch", "malformed"):
        assert repr(rejected) in caplog.text


@pytest.mark.parametrize(("permission", "mode"), [("read-only", "default"), ("workspace-write", "plan")])
async def test_codex_daemon_restores_effort_on_exact_resume_with_local_history(tmp_path, monkeypatch, permission, mode):
    from zettcode.broker.models import Incoming
    from zettcode.broker.protocol import VIA_AGENT, VIA_USER, PeerInfo
    from zettcode.harness import AssistantText, Conversation, TurnEnd
    from zettcode.harness_codex._tools import tool_specs

    if sys.platform == "win32":
        pytest.skip("Codex daemon process cleanup is not supported on Windows")
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    options = run.Options(
        tmp_path,
        "token",
        harness="codex",
        model="test-model",
        effort="low",
        permission=permission,
        collaboration_mode=mode,
        parent_session_id="some-parent",
    )
    opened = []
    prompts: asyncio.Queue[Prompt] = asyncio.Queue()
    replies: asyncio.Queue[str] = asyncio.Queue()
    online: asyncio.Queue[external.ExternalDaemon] = asyncio.Queue()
    descriptor = harnesses.external_backends()["codex"].descriptor

    class Thread(Conversation):
        resume_handle = "codex-vendor-thread"

        def __init__(self, effort):
            self._effort = effort

        @property
        def confirmed_effort(self):
            return self._effort

        async def turn(self, prompt):
            prompts.put_nowait(prompt)
            yield AssistantText("reply to " + prompt.text)
            yield TurnEnd("reply to " + prompt.text)

    class Adapter(Harness):
        id, title, capabilities = descriptor.id, descriptor.title, descriptor.capabilities

        @asynccontextmanager
        async def open(self, opts):
            opened.append(opts)
            assert opts.vendor_managed_tools
            specs = tool_specs(opts.tools)
            assert [spec["name"] for spec in specs] == ["list_sessions", "list_groups", "send_message"]
            assert "exact session ID with mode=followup" in specs[-1]["description"]
            assert specs[-1]["inputSchema"]["properties"]["mode"]["enum"] == ["steer", "followup"]
            assert (opts.request_approval is not None) is (permission == "workspace-write")
            assert (opts.request_question is not None) is (mode == "plan")
            assert (opts.commit_interaction is not None) is (mode == "plan" or permission == "workspace-write")
            assert not opts.operator_approval and opts.collaboration_mode == mode
            yield Thread(opts.effort)

    class Broker:
        title = "Codex"
        connected = True
        watched = False

        def __init__(self, _id, _title, *, on_message, model, **_kwargs):
            self.host = on_message.__self__
            self.model = model

        def stream(self, kind, **fields):
            pass

        async def __aenter__(self):
            online.put_nowait(self.host)
            return self

        async def __aexit__(self, *_):
            pass

        async def set_status(self, status, *, context_tokens, context_window, session_cache, work_started_at):
            assert (context_tokens, context_window, session_cache) == (None, None, None)
            assert (work_started_at is not None) == (status == "working")

        async def reply(self, _message, text):
            replies.put_nowait(text)

    adapter = Adapter()
    monkeypatch.setattr(external, "ExternalSession", Broker)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    backends = {"codex": harnesses.ExternalBackend(descriptor, lambda: adapter)}
    monkeypatch.setattr(harnesses, "external_backends", lambda: backends)

    async def exercise(options, text):
        task = asyncio.create_task(run.serve(options))
        try:
            daemon = await asyncio.wait_for(online.get(), 2)
            while not daemon.accepting and not task.done():
                await asyncio.sleep(0.001)
            message = Incoming(PeerInfo("synthetic", "User", "User", "", "idle"), text, 1, VIA_USER, direct=True)
            assert daemon.take(message).accepted
            assert await asyncio.wait_for(replies.get(), 2) == "reply to " + text
            assert await asyncio.wait_for(prompts.get(), 2) == Prompt(text)
            delegated = replace(message, via=VIA_AGENT, direct=False, text="Calculate the total and send it back.")
            assert daemon.take(delegated).accepted
            relayed = await asyncio.wait_for(prompts.get(), 2)
            assert 'send_message(to="synthetic", message=..., mode="followup")' in relayed.text
            assert "Delegation alone is not a request for a reply" in relayed.text
            assert relayed.text.endswith(delegated.text)
            daemon.stopping.set()
            assert await asyncio.wait_for(task, 2) == run.EXIT_OK
            return daemon.initial.session_id
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    from dataclasses import replace

    session_id = await exercise(options, "first")
    page = await daemon_history_page(tmp_path, session_id, "codex")
    assert any(event.kind == "end" and event.payload["text"] == "reply to first" for event in page.events)
    assert session_id != Thread.resume_handle
    resumed = replace(options, session=session_id, model=None, effort="high")
    assert await exercise(resumed, "second") == session_id
    assert await exercise(replace(resumed, effort=None), "third") == session_id
    assert [(o.resuming, o.resume_handle, o.model, o.effort) for o in opened] == [
        (False, None, "test-model", "low"),
        (True, Thread.resume_handle, "test-model", "high"),
        (True, Thread.resume_handle, "test-model", "high"),
    ]
    journal = external.history_for(Registry(), str(tmp_path), session_id)
    assert journal.has_daemon_messaging() and journal.effort() == "high"
    assert journal.summary(session_id).parent_session_id == "some-parent"
    journal.path.unlink()
    assert await run.serve(replace(options, session=session_id)) == run.EXIT_UNUSABLE
    assert len(opened) == 3 and not journal.path.exists()


async def test_legacy_codex_resume_does_not_advertise_an_unregistered_reply_tool(tmp_path, monkeypatch):
    from zettcode.broker.models import Incoming
    from zettcode.broker.protocol import VIA_AGENT, PeerInfo
    from zettcode.harness import Conversation, TurnEnd

    if sys.platform == "win32":
        pytest.skip("Codex daemon process cleanup is not supported on Windows")
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    session_id = str(uuid4())
    descriptor = harnesses.external_backends()["codex"].descriptor
    options = run.Options(tmp_path, "token", session=session_id, harness=descriptor.id, permission="read-only")
    received = asyncio.Queue()

    class Thread(Conversation):
        resume_handle = "old-codex-thread"

        async def turn(self, prompt):
            received.put_nowait(prompt)
            yield TurnEnd("kept locally")

    class Adapter(Harness):
        id, title, capabilities = descriptor.id, descriptor.title, descriptor.capabilities

        @asynccontextmanager
        async def open(self, opening):
            assert opening.resuming and opening.resume_handle == Thread.resume_handle
            assert not opening.tools and "broker tools" not in opening.instructions
            yield Thread()

    adapter = Adapter()
    daemon = external.ExternalDaemon(options, session_id, adapter)
    daemon.history.initialize(session_id, adapter.id, None, handle=Thread.resume_handle)
    daemon.history.begin(Prompt("earlier turn"), sender="User", via="user", group=None)
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(external.ExternalSession, "connected", PropertyMock(return_value=True))
    for name in ("connect", "close", "set_status"):
        monkeypatch.setattr(daemon.broker, name, AsyncMock())

    async def exercise():
        while not daemon.accepting and not worker.done():
            await asyncio.sleep(0.001)
        assert daemon.accepting
        peer = PeerInfo(str(uuid4()), "sender", "Sender", "", "idle")
        assert daemon.take(Incoming(peer, "Find the total and report it.", 1, VIA_AGENT)).accepted
        return await received.get()

    worker = asyncio.create_task(external.serve_external(options, adapter))
    try:
        prompt = await asyncio.wait_for(exercise(), 2)
        assert "No broker messaging tool is available" in prompt.text
        assert "send_message" not in prompt.text
    finally:
        daemon.stopping.set()
        assert await asyncio.wait_for(worker, 2) == run.EXIT_OK


async def test_uninstalled_harness_stays_listed_and_readable_but_cannot_resume(tmp_path, monkeypatch, installed):
    installed.clear()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    session = str(uuid4())
    root = Registry()
    state = State(session, str(workspace), 0, "idle", "old", 1.0, harness=DESCRIPTOR.id, permission="deny")
    root.record(workspace, session, create=True).save(state)
    journal = external.history_for(root, str(workspace), session)
    journal.initialize(session, DESCRIPTOR.id, "m")
    turn = journal.begin(Prompt("saved question"), sender="User", via="user", group=None)
    journal.append(turn, "assistant", text="saved answer")

    assert list_daemons()[0].harness == DESCRIPTOR.id
    assert DESCRIPTOR.id in hub_markdown({"daemons": [{"session_id": session, "harness": DESCRIPTOR.id}]})
    page = await daemon_history_page(workspace, session, DESCRIPTOR.id)
    assert page.events[-1].payload["text"] == "saved answer"
    with pytest.raises(SpawnFailed, match="second-harness.*not available"):
        Daemons(root).start(workspace, resume=session)
    assert root.find(session).state == state


async def test_discovery_timeout_respects_descriptor_startup_timeout(tmp_path, monkeypatch):
    from dataclasses import replace

    from zettcode.harness import HarnessCommand, HarnessInputCatalog

    monkeypatch.setattr(harnesses, "_MODEL_DISCOVERY_TIMEOUT", 0.005)
    monkeypatch.setattr(harnesses, "_INPUT_DISCOVERY_TIMEOUT", 0.005)
    slow_descriptor = replace(DESCRIPTOR, startup_timeout=0.5)

    async def fake_models(_workspace):
        await asyncio.sleep(0.03)
        return (HarnessModel("m1", "Model One"),)

    async def fake_input(_workspace):
        await asyncio.sleep(0.03)
        return HarnessInputCatalog(commands=(HarnessCommand("/review", "Review diff"),))

    backend = harnesses.ExternalBackend(
        slow_descriptor,
        lambda: (_ for _ in ()).throw(AssertionError("factory must not be called during discovery")),
        model_discovery=fake_models,
        input_discovery=fake_input,
    )
    models, fell_back = await backend.discover_models(tmp_path)
    assert not fell_back
    assert models == (HarnessModel("m1", "Model One"),)
    catalog = await backend.discover_input(tmp_path)
    assert any(cmd.name == "/review" for cmd in catalog.commands)


def test_rename_foreground_session_persists_title_in_listing(tmp_path, monkeypatch):
    from zettcode.sdk.errors import SessionNotFoundError
    from zettcode.sdk.external_session import (
        ForegroundSession,
        _journal,
        list_foreground_sessions,
        rename_foreground_session,
    )

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = tmp_path / "work"
    workspace.mkdir()

    missing_id = str(uuid4())
    with pytest.raises(SessionNotFoundError):
        rename_foreground_session(workspace, missing_id, "Ghost")
    assert not _journal(workspace, missing_id).path.parent.exists()

    session = ForegroundSession.create(workspace, "claude-code", "sonnet")
    assert list_foreground_sessions(workspace)[0].title is None

    rename_foreground_session(workspace, session.id, "Investigate parser bug")
    listed = list_foreground_sessions(workspace)
    assert len(listed) == 1
    assert listed[0].id == session.id
    assert listed[0].title == "Investigate parser bug"
    assert ForegroundSession.read(workspace, session.id) == session


def test_daemons_delete_removes_stopped_external_daemon_history_and_writes_result_file(tmp_path, monkeypatch):
    import json

    from zettcode.broker.models import Incoming
    from zettcode.broker.protocol import VIA_USER, PeerInfo

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    root = Registry()
    sid = str(uuid4())
    record = root.record(workspace, sid, create=True)
    record.save(State(sid, str(workspace), 0, "idle", "tok", 1.0, harness="claude-code", permission="deny"))
    journal = external.history_for(root, str(workspace), sid)
    journal.initialize(sid, "claude-code", "sonnet", foreground=False)
    assert journal.path.parent.is_dir()

    result = Daemons(root).delete(record)
    assert result == "its record and its conversation were removed"
    assert not journal.path.parent.exists()
    assert root.find(sid) is None

    # ExternalDaemon._write_result honors parent_session_id filter and writes JSON payload.
    result_file = tmp_path / "out.json"
    opts = run.Options(workspace, "tok2", harness="claude-code", parent_session_id="parent-1", result_file=result_file)
    daemon = external.ExternalDaemon(opts, str(uuid4()), harnesses.external_backends()["claude-code"].load())
    other_msg = Incoming(PeerInfo("other-peer", "other", "Other", "", "idle"), "hi", 1, VIA_USER, direct=True)
    daemon._write_result("completed", "ignored", other_msg)
    assert not result_file.exists()
    parent_msg = Incoming(PeerInfo("parent-1", "parent", "Parent", "", "idle"), "hi", 1, VIA_USER, direct=True)
    daemon._write_result("completed", "done!", parent_msg)
    assert json.loads(result_file.read_text(encoding="utf-8"))["status"] == "completed"
    assert json.loads(result_file.read_text(encoding="utf-8"))["text"] == "done!"

    empty_result_file = tmp_path / "empty.json"
    empty_opts = run.Options(
        workspace, "tok3", harness="claude-code", parent_session_id="parent-1", result_file=empty_result_file
    )
    empty_daemon = external.ExternalDaemon(
        empty_opts, str(uuid4()), harnesses.external_backends()["claude-code"].load()
    )
    empty_daemon._write_result("completed", "   ", parent_msg)
    assert json.loads(empty_result_file.read_text(encoding="utf-8"))["text"] == external.DIRECT_EMPTY

    failed_result_file = tmp_path / "failed.json"
    failed_opts = run.Options(
        workspace, "tok4", harness="claude-code", parent_session_id="parent-1", result_file=failed_result_file
    )
    failed_daemon = external.ExternalDaemon(
        failed_opts, str(uuid4()), harnesses.external_backends()["claude-code"].load()
    )
    failed_daemon._write_result("failed", external.DIRECT_UNFINISHED, parent_msg)
    assert json.loads(failed_result_file.read_text(encoding="utf-8"))["status"] == "failed"
    assert json.loads(failed_result_file.read_text(encoding="utf-8"))["text"] == external.DIRECT_UNFINISHED

    # Foreground journals are never erased by daemon deletion, and rmtree errors return False cleanly.
    fg_sid = str(uuid4())
    fg_journal = external.history_for(root, str(workspace), fg_sid)
    fg_journal.initialize(fg_sid, "claude-code", "sonnet", foreground=True)
    assert Daemons._erase_external(root, fg_sid, str(workspace)) is False
    assert fg_journal.path.parent.is_dir()

    fail_sid = str(uuid4())
    fail_journal = external.history_for(root, str(workspace), fail_sid)
    fail_journal.initialize(fail_sid, "claude-code", "sonnet", foreground=False)
    monkeypatch.setattr("shutil.rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("busy")))
    assert Daemons._erase_external(root, fail_sid, str(workspace)) is False
    assert fail_journal.path.parent.is_dir()


def test_foreground_session_create_persists_initial_title(tmp_path, monkeypatch):
    from zettcode.sdk.external_session import ForegroundSession, list_foreground_sessions

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    session = ForegroundSession.create(workspace, "claude-code", "sonnet", title="  Initial Draft Title  ")
    listed = list_foreground_sessions(workspace)
    assert len(listed) == 1
    assert listed[0].id == session.id
    assert listed[0].title == "Initial Draft Title"


async def test_discover_catalog_uses_single_probe_and_falls_back_cleanly(tmp_path):
    from zettcode.harness import HarnessCatalog, HarnessCommand, HarnessInputCatalog

    calls = 0

    async def probe(_ws):
        nonlocal calls
        calls += 1
        return HarnessCatalog(
            models=(HarnessModel("live-m", "Live M"),),
            input=HarnessInputCatalog(commands=(HarnessCommand("/review", "Review"),)),
        )

    backend = harnesses.ExternalBackend(
        DESCRIPTOR,
        lambda: pytest.fail("adapter should not load"),
        model_discovery=lambda _ws: pytest.fail("discover_models should not run when discover_catalog exists"),
        input_discovery=lambda _ws: pytest.fail("discover_input should not run when discover_catalog exists"),
        catalog_discovery=probe,
    )
    models, fallback, input_catalog = await backend.discover_catalog(tmp_path)
    assert calls == 1
    assert fallback is False
    assert models == (HarnessModel("live-m", "Live M"),)
    assert input_catalog.commands == (HarnessCommand("/review", "Review"),)

    async def broken(_ws):
        raise OSError("boom")

    failing = harnesses.ExternalBackend(DESCRIPTOR, lambda: pytest.fail("no load"), catalog_discovery=broken)
    models2, fallback2, input2 = await failing.discover_catalog(tmp_path)
    assert fallback2 is True
    assert models2 == DESCRIPTOR.models
    assert input2 == HarnessInputCatalog(commands=DESCRIPTOR.commands)


async def test_translate_external_permission_and_daemon_full_auto_approve(tmp_path, monkeypatch):
    from zettcode.broker.models import Incoming
    from zettcode.broker.protocol import VIA_USER, PeerInfo
    from zettcode.harness import ApprovalDecision, ApprovalRequest

    backends = harnesses.external_backends()
    # Claude Code: full -> (auto, True), safe/sandbox -> (auto, False), deny -> (deny, False)
    claude_caps = backends["claude-code"].descriptor.capabilities
    assert harnesses.translate_external_permission("full", harness="claude-code", capabilities=claude_caps) == (
        "auto",
        True,
    )
    assert harnesses.translate_external_permission("safe", harness="claude-code", capabilities=claude_caps) == (
        "auto",
        False,
    )
    assert harnesses.translate_external_permission("sandbox", harness="claude-code", capabilities=claude_caps) == (
        "auto",
        False,
    )
    assert harnesses.translate_external_permission("deny", harness="claude-code", capabilities=claude_caps) == (
        "deny",
        False,
    )

    # Codex: full -> (workspace-write, True), safe/sandbox -> (workspace-write, False), deny -> (read-only, False)
    codex_caps = backends["codex"].descriptor.capabilities
    assert harnesses.translate_external_permission("full", harness="codex", capabilities=codex_caps) == (
        "workspace-write",
        True,
    )
    assert harnesses.translate_external_permission("safe", harness="codex", capabilities=codex_caps) == (
        "workspace-write",
        False,
    )
    assert harnesses.translate_external_permission("deny", harness="codex", capabilities=codex_caps) == (
        "read-only",
        False,
    )

    # AGY: full -> (auto, True), safe -> (auto, False), deny -> (None, False)
    agy_caps = backends["agy"].descriptor.capabilities
    assert harnesses.translate_external_permission("full", harness="agy", capabilities=agy_caps) == ("auto", True)
    assert harnesses.translate_external_permission("safe", harness="agy", capabilities=agy_caps) == ("auto", False)
    assert harnesses.translate_external_permission("deny", harness="agy", capabilities=agy_caps) == (None, False)

    # ExternalDaemon.approve_tool directly intercepts and approves when permission="full" without broker choice.
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    session_id = str(uuid4())

    class _Adapter(Harness):
        id = "claude-code"
        title = "Claude Code"
        capabilities = claude_caps

        @asynccontextmanager
        async def open(self, opening):  # pragma: no cover
            yield None  # type: ignore[misc]

    options = run.Options(tmp_path, "token", session=session_id, harness="claude-code", permission="full")
    daemon = external.ExternalDaemon(options, session_id, _Adapter())
    daemon.active = Incoming(PeerInfo("u", "User", "User", "", "idle"), "hi", 1, VIA_USER, direct=True)
    daemon._request_choice = AsyncMock(side_effect=AssertionError("broker choice must not be sent under full"))  # type: ignore[method-assign]
    req = ApprovalRequest(
        request_id="req-1", session_id=session_id, action="bash", details="rm -rf tmp", work_dir=str(tmp_path)
    )
    decision = await daemon.approve_tool(req)
    assert decision is ApprovalDecision.FULL
