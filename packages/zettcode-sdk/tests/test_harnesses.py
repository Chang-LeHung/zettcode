"""Installed descriptors route execution but are not needed to read saved state or history."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from importlib.metadata import EntryPoint
from types import ModuleType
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

    assert harnesses.harness_ids() == ("zettcode", "claude-code", DESCRIPTOR.id)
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

    module = ModuleType("test_harness_probe")
    module.registration = HarnessRegistration(DESCRIPTOR, lambda: pytest.fail("loaded adapter"), discover)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(harnesses, "_MODEL_DISCOVERY_TIMEOUT", 0.05)
    backend = harnesses.discover_harnesses([point(DESCRIPTOR.id, "test_harness_probe:registration")])[DESCRIPTOR.id]
    assert backend.descriptor.models == DESCRIPTOR.models
    assert not calls
    assert await backend.discover_models(tmp_path) == ((live, False) if result == "live" else (DESCRIPTOR.models, True))
    assert calls == [tmp_path]
    assert cancelled.is_set() == (result == "timeout")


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
