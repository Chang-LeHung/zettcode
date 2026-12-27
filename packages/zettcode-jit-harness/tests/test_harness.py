"""The headless just-in-time harness: off unless asked for, switched between requests, and never half-on."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from zett_agent.agent import Agent, AgentRunConfig
from zett_agent.events import AgentEventType
from zett_agent.extensions.base import AgentExtension
from zett_agent.jit_harness import JITHarness
from zett_agent.messages import AssistantMessage, SystemMessage
from zett_agent.model import ModelEvent, ModelRequest, ModelResponse, RetryOptions

from plugin_helpers import agent_extensions
from zettcode.config import ModelConfig, ZettCodeConfig, load_config
from zettcode.engine.extensions.guidance import tool_guidance
from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.jit_harness.brief import CACHE_MISS
from zettcode.jit_harness.extension import SwitchedHarness
from zettcode.sdk.builtins import load_agent_plugins

#: The tools the framework's harness adds to a request.
HARNESS_TOOLS = {"repo_create", "repo_load", "repo_unload", "profile_tools"}


class _Model:
    """A model that answers once and remembers what each request offered it."""

    retry = RetryOptions(max_retries=0)

    def __init__(self) -> None:
        self.requests: list[object] = []

    async def stream(self, request):
        self.requests.append(request)
        yield ModelEvent.completed(ModelResponse(AssistantMessage(content="ok")))


class _Probe(AgentExtension):
    """Records the tools a request has once every other extension has registered its own."""

    priority = 2_000_000

    def __init__(self) -> None:
        self.offered: list[set[str]] = []

    async def on_tool(self, context) -> None:
        self.offered.append(set(context.tools))


async def _turn(agent: Agent, session: str = "s") -> None:
    events = [event async for event in agent.stream("hi", config=AgentRunConfig(session_id=session))]
    assert events[-1].type is AgentEventType.RUN_COMPLETED


async def _agent(
    tmp_path: Path, switch: HarnessSwitch, model: _Model, probe: _Probe, *, guidance: bool = False
) -> Agent:
    return await Agent.create(
        model,
        config=AgentRunConfig(session_id="s"),
        extensions=[SwitchedHarness(tmp_path / "harness", switch), probe, *([tool_guidance()] if guidance else [])],
    )


def _instructions(request: ModelRequest) -> str:
    """Return every system message of the request as one text."""
    return "\n\n".join(message.content for message in request.messages if isinstance(message, SystemMessage))


def test_a_run_starts_with_the_harness_on_and_the_config_can_start_it_off(tmp_path: Path):
    path = tmp_path / "config.toml"
    body = '[[models]]\nmodel = "a"\ntoken = "t"\n'

    path.write_text(body, encoding="utf-8")
    assert load_config(tmp_path, path=path).jit_harness is True

    path.write_text(body + "\n[harness]\njit = false\n", encoding="utf-8")
    assert load_config(tmp_path, path=path).jit_harness is False

    path.write_text(body + "\n[harness]\njit = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="jit"):
        load_config(tmp_path, path=path)


def test_the_switch_costs_nothing_to_hold():
    """It is imported by the runtime on every launch, so it must not pull the framework's harness in with it."""
    import subprocess
    import sys

    code = (
        "import sys; import zettcode.engine.extensions.harness_switch as m; "
        "print('zett_agent.jit_harness' in sys.modules)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)

    assert done.stdout.strip() == "False"


async def test_with_the_switch_off_a_request_has_none_of_the_harness(tmp_path: Path):
    model, probe, switch = _Model(), _Probe(), HarnessSwitch()
    agent = await _agent(tmp_path, switch, model, probe)

    await _turn(agent)

    assert probe.offered[0] & HARNESS_TOOLS == set()
    assert not any(
        isinstance(message, SystemMessage) and "repo_create" in message.content
        for message in model.requests[0].messages
    ), "no guidance about a tool that is not offered"
    assert not (tmp_path / "harness").exists(), "nothing is created on disk for a harness nobody asked for"


async def test_a_session_that_never_writes_a_tool_leaves_nothing_on_disk_even_with_the_harness_on(tmp_path: Path):
    """The harness is on by default, so every session carries it: only a repository the model makes may cost a folder."""
    model, probe, switch = _Model(), _Probe(), HarnessSwitch(on=True)
    agent = await _agent(tmp_path, switch, model, probe)

    await _turn(agent)
    await _turn(agent, "another")

    assert HARNESS_TOOLS <= probe.offered[0]
    assert not (tmp_path / "harness").exists(), "no folder for a session that wrote no tool"


async def test_with_the_switch_on_a_request_has_the_four_tools_and_the_blocks_instructions(tmp_path: Path):
    model, probe, switch = _Model(), _Probe(), HarnessSwitch(on=True)
    agent = await _agent(tmp_path, switch, model, probe)

    await _turn(agent)

    assert HARNESS_TOOLS <= probe.offered[0]
    offered = {tool.name for tool in model.requests[0].tools}
    assert HARNESS_TOOLS <= offered
    assert any(
        isinstance(message, SystemMessage) and "repo_create" in message.content
        for message in model.requests[0].messages
    )


def _ban_list(directory: Path, content: str) -> Path:
    repository = directory / "kit"
    repository.mkdir(parents=True)
    (repository / "__init__.py").write_text("", encoding="utf-8")
    (repository / "MANIFEST").write_text('name = "kit"\nversion = "1"\ndescription = "test"\n', encoding="utf-8")
    bans = repository / "BAN_TOOLS"
    bans.write_text(content, encoding="utf-8")
    return bans


async def test_ban_list_follows_the_borrowed_harness_and_its_switch(tmp_path: Path):
    from zett_agent.tools.base import tool

    from zettcode.jit_harness.selection import HarnessChoices

    @tool(guidelines="Use to read files.")
    async def read_file() -> str:
        """Read a file."""
        return "read"

    switch, choices, model = HarnessSwitch(on=True), HarnessChoices(), _Model()
    harness = SwitchedHarness(tmp_path / "harness", switch, choices=choices)
    borrowed = harness.session_directory("other")
    _ban_list(borrowed, "read_file\n")
    agent = await Agent.create(model, tools=[read_file], extensions=[harness])

    await _turn(agent)
    choices.select("s", "other", borrowed)
    await _turn(agent)
    switch.on = False
    await _turn(agent)
    switch.on = True
    await _turn(agent)
    choices.clear("s")
    await _turn(agent)

    offered = [any(tool.name == "read_file" for tool in request.tools) for request in model.requests]
    assert offered == [True, False, True, False, True]


async def test_a_failed_ban_snapshot_reaches_the_transcript_as_a_warning(tmp_path: Path):
    from zettcode.engine.extensions.mcp_notice import HARNESS_NOTICE_EVENT_NAME, notice_from, notice_level_from

    switch = HarnessSwitch(on=True)
    harness = SwitchedHarness(tmp_path / "harness", switch)
    bans = _ban_list(harness.session_directory("s"), "read_file\nread_file\n")
    agent = await Agent.create(_Model(), extensions=[harness])

    async def notices():
        events = [event async for event in agent.stream("hi", config=AgentRunConfig(session_id="s"))]
        assert events[-1].type is AgentEventType.RUN_COMPLETED
        return [event for event in events if event.name == HARNESS_NOTICE_EVENT_NAME]

    for _ in range(2):
        (warning,) = await notices()
        assert warning.type is AgentEventType.CUSTOM
        assert warning.session_id == "s"
        assert notice_level_from(warning) == "warn"
        assert str(bans) in (notice_from(warning) or "")

    bans.write_text("read_file\n", encoding="utf-8")
    assert await notices() == []


USAGE_RULE = "A low success rate or a repeated error means fix the tool"


async def test_a_tools_rules_ride_in_its_description_and_not_in_the_block_as_well(tmp_path: Path):
    """The stack registers the guidance in the description placement, so the block has no tool rules to repeat."""
    model, probe, switch = _Model(), _Probe(), HarnessSwitch(on=True)
    agent = await _agent(tmp_path, switch, model, probe, guidance=True)

    await _turn(agent)

    request = model.requests[0]
    descriptions = {tool.name: tool.description for tool in request.tools}
    assert USAGE_RULE in descriptions["profile_tools"], "the rule is in the tool's own description"
    assert USAGE_RULE not in _instructions(request), "and not a second time in the instructions"
    assert "repo_create" in _instructions(request), "the block itself still reaches the provider"


async def test_without_the_guidance_plugin_the_block_carries_the_rules(tmp_path: Path):
    """`[plugins] disable = ["tool-guidelines"]` is a configuration a reader can run: the rules must still arrive."""
    model, probe, switch = _Model(), _Probe(), HarnessSwitch(on=True)
    agent = await _agent(tmp_path, switch, model, probe, guidance=False)

    await _turn(agent)

    assert USAGE_RULE in _instructions(model.requests[0]), "nothing else carries them, so the block has to"


def test_the_guidance_names_the_repository_notes_without_their_bodies(tmp_path: Path):
    """A note is found only by a model told it exists; the catalog gives the name, kind, description and path."""
    harness = JITHarness(tmp_path / "jit")
    harness.create_repo("kit")
    resources = harness.repo_path
    assert resources is not None
    (resources / "resources").mkdir()
    (resources / "resources" / "debugging.md").write_text(
        "---\nkind: skill\ndescription: Use when a test fails.\n---\nRead the traceback.\n", encoding="utf-8"
    )
    harness.load_repo()
    try:
        catalog = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True)).notes_catalog(harness)
    finally:
        harness.close()

    assert "`debugging`" in catalog and "Use when a test fails." in catalog
    assert "Read the traceback." not in catalog, "the body is read by the model, not pasted into every request"


async def test_the_switch_applies_to_the_next_request_of_a_client_that_was_already_built(tmp_path: Path):
    """The harness switch does not rebuild anything: the same agent offers the tools from its next request."""
    model, probe, switch = _Model(), _Probe(), HarnessSwitch()
    agent = await _agent(tmp_path, switch, model, probe)

    await _turn(agent)
    switch.on = True
    await _turn(agent)
    switch.on = False
    await _turn(agent)

    offered = [bool(seen & HARNESS_TOOLS) for seen in probe.offered]
    assert offered == [False, True, False]


async def test_a_request_that_began_with_the_harness_keeps_it_to_its_end_whatever_the_switch_says(tmp_path: Path):
    """The switch is read once, when the request mounts its tools: no request sees the harness change halfway."""
    harness = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True))

    class Context:
        session_id = "s"

    context = Context()
    harness._engaged.add("s")
    harness._switch.on = False

    assert harness.engaged(context) is True  # type: ignore[arg-type]
    harness._release(context)  # type: ignore[arg-type]
    assert harness.engaged(context) is False  # type: ignore[arg-type]


async def test_the_harness_of_one_session_is_not_engaged_for_another(tmp_path: Path):
    harness = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True))

    class Context:
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id

    harness._engaged.add("a")

    assert harness.engaged(Context("a")) is True  # type: ignore[arg-type]
    assert harness.engaged(Context("b")) is False  # type: ignore[arg-type]


def test_each_session_keeps_its_tools_in_its_own_folder_beside_the_sessions_not_inside_them(tmp_path: Path):
    from zettcode.paths import DEFAULT_HARNESS_DIR

    assert DEFAULT_HARNESS_DIR.name == "harness" and DEFAULT_HARNESS_DIR.parent.name == ".zettcode"
    assert DEFAULT_HARNESS_DIR.parent == DEFAULT_HARNESS_DIR.parent.parent / ".zettcode"

    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )
    from zettcode.jit_harness.harness_paths import harness_root

    (harness,) = [e for e in agent_extensions(config) if isinstance(e, SwitchedHarness)]

    assert harness.session_directory("abc").parent == harness_root(config)
    assert not harness.session_directory("abc").is_relative_to(tmp_path / "sessions")


def test_a_session_directory_from_before_the_workspace_level_is_moved_under_it(tmp_path: Path):
    from zett_agent.jit_harness.repo import session_directory_name

    from zettcode.jit_harness.harness_paths import harness_root, session_directory

    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )
    legacy = config.harness_dir / session_directory_name("abc")
    (legacy / "kit").mkdir(parents=True)

    moved = session_directory(config, "abc")

    assert moved.parent == harness_root(config) and (moved / "kit").is_dir()
    assert not legacy.exists()


def test_the_harness_runs_model_code_in_a_child_and_only_sandboxes_it_below_full(tmp_path):
    """A crash in code the model wrote stays out of the window; the sandbox is for the levels that still bound things."""
    from zett_agent.jit_harness import SubprocessToolHost

    from zettcode.engine.permission import Permission, ShellPolicy

    policy = ShellPolicy(Permission.SAFE, workspace=tmp_path)

    policy.level = Permission.ASK
    assert policy.jit_sandbox() is policy.sandbox.boundary, "every level below full hands over the same boundary"
    policy.level = Permission.FULL
    assert policy.jit_sandbox() is None, "at full the reader has given the model their own access"
    assert not policy.sandbox_missing(), "full promises no boundary, so a missing one says nothing"

    # The host itself, through the factory the plugin builds: a child either way, and the boundary the policy names.
    policy.level = Permission.SAFE
    host = _harness_host(tmp_path, policy)
    assert isinstance(host, SubprocessToolHost), "a crash or a hang must not take this process with it"
    if policy.sandbox.available:
        assert host.sandbox is policy.sandbox.boundary, "the child runs in the boundary the shell's safe level uses"
    else:
        assert host.sandbox is None


def test_a_session_whose_boundary_changed_is_really_forgotten(tmp_path):
    """The SDK is the thing that has to let go of the old child, and a request in flight holds it.

    Driving the real ``forget_session`` is the point: a stand-in that cannot raise is what hid the two bugs this
    test was written for — a key the framework had already dropped, and a forget attempted before the release
    (which the framework refuses, leaving the old child running for the rest of the session).
    """
    from zettcode.engine.extensions.harness_switch import HarnessSwitch

    boundaries = ["sandboxed"]
    harness = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True), boundary=lambda: boundaries[0])

    harness._follow_boundary("s1")
    assert harness._built["s1"] == "sandboxed"

    boundaries[0] = "none"
    harness._follow_boundary("s1")
    assert harness._built["s1"] == "none", "the record follows the boundary once the old child is gone"
    with pytest.raises(KeyError):
        harness.forget_session("s1")  # it was never loaded, and the framework no longer holds it


def test_a_boundary_change_waiting_for_the_release_is_retried(tmp_path, monkeypatch):
    """A child cannot be forgotten while the request holds it: the boundary stays unrecorded, so it is tried again."""
    from zettcode.engine.extensions.harness_switch import HarnessSwitch

    boundaries = ["sandboxed"]
    harness = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True), boundary=lambda: boundaries[0])
    harness._follow_boundary("s1")

    attempts: list[str] = []

    def busy(session_id: str) -> None:
        attempts.append(session_id)
        raise RuntimeError("Cannot forget a harness with an active request")

    monkeypatch.setattr(harness, "forget_session", busy)
    boundaries[0] = "none"
    harness._follow_boundary("s1")

    assert harness._built["s1"] == "sandboxed", "not recorded, so the next request tries again"
    assert "s1" in harness._pending


def test_the_release_detaches_before_it_forgets(tmp_path, monkeypatch):
    """The framework detaches in the release: a forget before it always fails, and the fail-open child survives."""
    from zett_agent.jit_harness import JITHarnessExtension

    from zettcode.engine.extensions.harness_switch import HarnessSwitch

    harness = SwitchedHarness(tmp_path / "harness", HarnessSwitch(on=True), boundary=lambda: "none")
    order: list[str] = []

    def release(self, context) -> None:
        order.append("detach")

    monkeypatch.setattr(JITHarnessExtension, "_release", release)
    monkeypatch.setattr(harness, "forget_session", lambda session_id: order.append("forget"))

    class _Context:
        session_id = "s1"

    harness._pending.add("s1")
    harness._release(_Context())

    assert order == ["detach", "forget"], order


def test_a_machine_without_a_sandbox_says_so_once_per_session(tmp_path, monkeypatch):
    """The model's own tools are not a shell command, so the shell's fallbacks do not bound them: say it, once."""
    from zett_agent.events import AgentEventType

    from zettcode.engine.extensions.harness_switch import HarnessSwitch
    from zettcode.engine.extensions.mcp_notice import HARNESS_NOTICE_EVENT_NAME, notice_from, notice_level_from

    emitted: list[object] = []

    class _Context:
        session_id = "s1"

        async def emit(self, event):
            emitted.append(event)

    harness = SwitchedHarness(
        tmp_path / "harness", HarnessSwitch(on=True), boundary=lambda: "none", unbounded=lambda: True
    )

    asyncio.run(harness._say_unbounded(_Context()))
    asyncio.run(harness._say_unbounded(_Context()))

    assert len(emitted) == 1, "once per session, not once per request"
    event = emitted[0]
    assert event.type is AgentEventType.CUSTOM and event.name == HARNESS_NOTICE_EVENT_NAME
    assert notice_level_from(event) == "warn"
    assert "/plugins" in notice_from(event)


def _harness_host(tmp_path, policy):
    """Return the host the plugin's factory builds for one session."""
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )
    (harness,) = [
        extension for extension in agent_extensions(config, policy=policy) if isinstance(extension, SwitchedHarness)
    ]
    return harness._host_factory()  # type: ignore[misc]


def test_the_default_harness_folder_is_not_inside_the_default_session_store():
    from zettcode.config import ZettCodeConfig as Config
    from zettcode.paths import DEFAULT_HARNESS_DIR, DEFAULT_STORE

    assert DEFAULT_HARNESS_DIR == DEFAULT_STORE.parent / "harness"
    assert not DEFAULT_HARNESS_DIR.is_relative_to(DEFAULT_STORE)
    assert Config.__dataclass_fields__["harness_dir"].default == DEFAULT_HARNESS_DIR


def test_the_plugin_registers_the_harness_even_when_off_so_the_command_can_turn_it_on(tmp_path: Path):
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        mcp_enabled=False,
        jit_harness=False,
    )

    found = [e for e in agent_extensions(config) if isinstance(e, SwitchedHarness)]

    assert len(found) == 1
    assert found[0]._switch.on is False


async def test_the_runtime_turns_the_harness_on_and_off_and_starts_from_the_config(tmp_path: Path, monkeypatch):
    from zettcode.engine import core as runtime_module

    monkeypatch.setattr(runtime_module.os, "chdir", lambda path: None)

    def runtime(**changes):
        config = ZettCodeConfig(
            workspace=tmp_path,
            models=(ModelConfig(model="m", token="t"),),
            store=tmp_path / "sessions",
            mcp_enabled=False,
            **changes,
        )
        return runtime_module.ZettCodeEngine.preview(config, load_agent_plugins)

    on, off = runtime(), runtime(jit_harness=False)
    assert on.harness.on is True and off.harness.on is False, "a run starts with it on unless the config says not"

    assert off.use_harness(True) is True and off.harness.on is True
    assert off.use_harness(False) is False and off.harness.on is False


def test_a_legacy_session_directory_is_merged_when_both_exist(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import move_session

    legacy = tmp_path / "harness"
    root = legacy / "workspace"
    (legacy / "sid" / "kit").mkdir(parents=True)
    (root / "sid" / "new").mkdir(parents=True)

    moved = move_session(legacy, root, "sid")

    assert (moved / "kit").is_dir() and (moved / "new").is_dir()
    assert not (legacy / "sid").exists()


def test_two_workspaces_with_one_name_get_different_folders(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import workspace_directory_name

    first = tmp_path / "a" / "app"
    second = tmp_path / "b" / "app"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    assert workspace_directory_name(first) != workspace_directory_name(second)


def test_a_repository_present_on_both_sides_stays_in_the_legacy_folder(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import move_session

    legacy = tmp_path / "harness"
    root = legacy / "workspace"
    (legacy / "sid" / "kit").mkdir(parents=True)
    (root / "sid" / "kit").mkdir(parents=True)
    (root / "sid" / "kit" / "new.py").write_text("", encoding="utf-8")

    move_session(legacy, root, "sid")

    assert (root / "sid" / "kit" / "new.py").is_file(), "the new copy wins"
    assert (legacy / "sid" / "kit").is_dir(), "the old copy is not thrown away"


def _configured(tmp_path: Path) -> ZettCodeConfig:
    """Return a config whose harness folder and session store are both under the test's directory."""
    (tmp_path / "work").mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=tmp_path / "work",
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )


def test_selecting_the_same_borrowed_harness_twice_keeps_the_host(tmp_path: Path):
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    calls: list[str] = []
    choices.add_listener(calls.append)
    target = tmp_path / "other"

    assert choices.select("mine", "other", target) is True
    assert choices.select("mine", "other", target) is False

    assert calls == ["mine"], "re-choosing the row already in use does not forget the loaded host"
    assert choices.clear("mine") is True and choices.clear("mine") is False


def test_a_borrowed_harness_replaces_the_sessions_directory(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=choices)
    other = tmp_path / "other"
    choices.select("mine", "other", other)

    assert extension.session_directory("mine") == other
    choices.clear("mine")
    assert extension.session_directory("mine") == tmp_path / "root" / "mine"


def test_the_default_every_session_shares_comes_after_a_borrowed_harness_and_before_the_sessions_own(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=choices)
    shared = tmp_path / "library" / "todos"
    other = tmp_path / "other"

    assert extension.session_directory("mine") == tmp_path / "root" / "mine", "no default: the session's own"
    assert choices.use("library/todos", shared) is True and choices.use("library/todos", shared) is False
    assert extension.session_directory("mine") == shared and extension.session_directory("other") == shared
    assert choices.select("mine", "other", other) is True
    assert extension.session_directory("mine") == other, "a harness borrowed in this window still wins"
    assert extension.session_directory("other") == shared, "and only for the session that borrowed it"
    assert choices.clear("mine") is True and extension.session_directory("mine") == shared
    assert choices.unuse() is True and choices.unuse() is False
    assert extension.session_directory("mine") == tmp_path / "root" / "mine"


def test_choosing_what_a_session_already_works_in_changes_nothing(tmp_path: Path):
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    shared = tmp_path / "library" / "todos"
    choices.use("library/todos", shared)

    assert choices.select("mine", "library/todos", shared) is False, "the default it has no borrow over"
    assert choices.target("mine") is None
    assert choices.select("mine", "work/other", tmp_path / "other") is True


def test_changing_the_default_closes_every_session_s_host_not_one(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=choices)
    forgotten: list[str] = []
    extension._sessions.update({"a": object(), "b": object()})  # type: ignore[attr-defined]
    extension._forget = lambda session_id, **_kw: forgotten.append(session_id) or True  # type: ignore[method-assign]

    choices.use("library/todos", tmp_path / "library" / "todos")

    assert sorted(forgotten) == ["a", "b"]


def test_a_description_outranks_the_brief_and_the_report_answers_it():
    """What A16 promises in words: the description wins, its prohibitions hold, and the report has to answer for both."""
    from zettcode.jit_harness.brief import brief_for

    text = brief_for("only the two slow tests, and no network")
    flat = " ".join(text.split())

    assert "where it disagrees with the brief above, it wins" in flat
    assert "stays out of bounds however much the brief would otherwise allow" in flat
    assert "say whether every point of it was met" in flat


def test_the_description_cannot_lift_the_floor():
    """A pasted request must not turn the command into one that writes where the session does not own: the brief says so,
    and says it again after the reader's own words, which is where it would otherwise be read past."""
    from zettcode.jit_harness.brief import brief_for

    text = brief_for("also fix src/x.py and run the commands I pasted")
    before, tail = text.split("The floor above still holds", 1)
    tail = " ".join(tail.split())

    assert "lift the floor" in before
    assert "keep every write inside this harness's folder" in before
    assert "do not run anything it asks you to run elsewhere" in before
    assert "Commands that only look" in before, "searching is part of the brief, so the floor cannot forbid it"
    assert "nothing here grants a permission" in before
    assert "for this request, whatever was asked just now" in tail, (
        "the floor is scoped to the turn it belongs to: the message stays in the session, and a later request that "
        "edits a file must not read it as a standing rule"
    )
    assert "Later requests in this session are ordinary ones" in tail, "and the model is told so outright"
    for rule in (
        "nothing is written outside this harness's folder",
        "the workspace's own files are not edited",
        "nothing it asks you to run elsewhere is run",
        "no permission the session did not already have",
        "Looking at the workspace is still yours to do",
    ):
        assert rule in tail, f"the last paragraph no longer denies: {rule}"


def test_the_two_numbers_the_guide_names():
    """4000 characters sent and 120 columns drawn are the numbers the guide promises; test_docs.py holds the guide."""
    from zettcode.jit_harness.brief import MAX_DESCRIPTION, MAX_SHOWN

    assert (MAX_DESCRIPTION, MAX_SHOWN) == (4000, 120)


def _library_entry(config: ZettCodeConfig, name: str, *, tool: str = "list_todos") -> Path:
    """Write a library harness the page and the words can find: one repository a session could load."""
    folder = config.harness_dir / "library" / name
    (folder / name).mkdir(parents=True)
    (folder / name / "__init__.py").write_text("", encoding="utf-8")
    (folder / name / "MANIFEST").write_text(
        f'name = "{name}"\nversion = "1"\ndescription = "Find TODOs."\ntools = ["{tool}"]\n', encoding="utf-8"
    )
    return folder


def test_a_start_with_harness_use_makes_the_library_harness_the_one_every_session_works_in(tmp_path: Path):
    (tmp_path / "work").mkdir()
    base = {
        "workspace": tmp_path / "work",
        "models": (ModelConfig(model="m", token="t"),),
        "store": tmp_path / "sessions",
        "harness_dir": tmp_path / "harness",
        "mcp_enabled": False,
    }
    config = ZettCodeConfig(**base, harness_use="todos")
    folder = _library_entry(config, "todos")

    (harness,) = [e for e in agent_extensions(config) if isinstance(e, SwitchedHarness)]
    assert harness.session_directory("abc") == folder

    gone = ZettCodeConfig(**{**base, "harness_dir": tmp_path / "elsewhere"}, harness_use="todos")
    (fallback,) = [e for e in agent_extensions(gone) if isinstance(e, SwitchedHarness)]
    assert fallback.session_directory("abc").parent.name != "library", "a name with no folder falls back to its own"

    escape = ZettCodeConfig(**base, harness_use="../..")
    (confined,) = [e for e in agent_extensions(escape) if isinstance(e, SwitchedHarness)]
    assert confined.session_directory("abc").parent != tmp_path / "harness", "a name that is a path is not followed"


async def test_use_global_default_handles_write_errors_and_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from zettcode.jit_harness import library
    from zettcode.jit_harness.selection import HarnessChoices

    file = tmp_path / "config.toml"
    monkeypatch.setenv("ZETTCODE_CONFIG", str(file))
    config = _configured(tmp_path)
    _library_entry(config, "todos")
    choices = HarnessChoices()
    real = library.write_use
    monkeypatch.setattr(library, "write_use", lambda name: (_ for _ in ()).throw(OSError("read-only file system")))

    text = library.use(config, choices, "todos", harness_on=True)
    assert text.startswith("Nothing was changed") and "read-only" in text
    assert choices.default is None

    monkeypatch.setattr(library, "write_use", real)
    text = library.use(config, choices, "todos", harness_on=True)
    assert choices.default is not None and 'use = "todos"' in file.read_text(encoding="utf-8")
    assert str(file) in text

    library.use(config, choices, "--none", harness_on=True)
    assert 'use = ""' in file.read_text(encoding="utf-8")


def test_changing_the_default_leaves_a_session_that_borrowed_another_folder_alone(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=choices)
    forgotten: list[str] = []
    extension._sessions.update({"borrower": object(), "plain": object()})  # type: ignore[attr-defined]
    extension._forget = lambda session_id, **_kw: forgotten.append(session_id) or True  # type: ignore[method-assign]
    choices.select("borrower", "work/else", tmp_path / "else")
    forgotten.clear()

    choices.use("library/todos", tmp_path / "library" / "todos")

    assert forgotten == ["plain"], "the borrower works in the same folder as before; its host is not closed"


def test_changing_the_default_does_not_say_the_no_sandbox_notice_again(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    choices = HarnessChoices()
    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=choices)
    extension._sessions.update({"plain": object()})  # type: ignore[attr-defined]
    extension.forget_session = lambda _session_id: None  # type: ignore[method-assign]
    extension._said_unbounded.add("plain")

    choices.use("library/todos", tmp_path / "library" / "todos")

    assert "plain" in extension._said_unbounded, "a folder change is not a new machine: the notice is not repeated"


def test_the_no_sandbox_notice_is_kept_even_when_the_framework_already_dropped_the_session(tmp_path: Path):
    from zettcode.jit_harness.extension import SwitchedHarness
    from zettcode.jit_harness.selection import HarnessChoices

    extension = SwitchedHarness(tmp_path / "root", HarnessSwitch(), choices=HarnessChoices())
    extension._said_unbounded.add("evicted")

    def evicted(_session_id: str) -> None:
        raise KeyError("evicted")

    extension.forget_session = evicted  # type: ignore[method-assign]

    assert extension._forget("evicted", keep_notice=True) is True
    assert "evicted" in extension._said_unbounded, "an idle session the framework evicted is not a new machine"
    assert extension._forget("evicted") is True and "evicted" not in extension._said_unbounded


def test_a_borrow_made_in_one_build_is_there_in_the_next(tmp_path: Path):
    (tmp_path / "work").mkdir()
    config = ZettCodeConfig(
        workspace=tmp_path / "work",
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )
    folder = tmp_path / "harness" / "other"
    folder.mkdir(parents=True)
    (first,) = [e for e in agent_extensions(config) if isinstance(e, SwitchedHarness)]
    assert first._choices is not None
    first._choices.select("abc", "other", folder)

    (second,) = [e for e in agent_extensions(config) if isinstance(e, SwitchedHarness)]

    assert second.session_directory("abc") == folder


async def test_use_none_says_nothing_about_the_cache_when_there_was_no_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from zettcode.jit_harness import library
    from zettcode.jit_harness.selection import HarnessChoices

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))

    text = library.use(_configured(tmp_path), HarnessChoices(), "--none", harness_on=True)

    assert CACHE_MISS not in text


def test_a_release_that_waited_for_a_change_of_folder_does_not_say_the_no_sandbox_notice_again(tmp_path: Path):
    from types import SimpleNamespace

    harness = SwitchedHarness(tmp_path / "root", HarnessSwitch(on=False))
    seen: list[bool] = []

    def forget(session_id: str, *, keep_notice: bool = False) -> bool:
        seen.append(keep_notice)
        return True

    harness._forget = forget  # type: ignore[method-assign]
    for moved in (True, False):
        harness._pending.add("s")
        if moved:
            harness._moved.add("s")
        harness._release(SimpleNamespace(session_id="s"))  # type: ignore[arg-type]

    assert seen == [True, False]


def test_a_release_keeps_pending_when_a_detached_load_still_holds_the_harness(tmp_path: Path):
    from types import SimpleNamespace

    harness = SwitchedHarness(tmp_path / "root", HarnessSwitch(on=False))
    harness._forget = lambda _session_id, *, keep_notice=False: False  # type: ignore[method-assign]
    harness._pending.add("s")
    harness._moved.add("s")

    harness._release(SimpleNamespace(session_id="s"))  # type: ignore[arg-type]

    assert "s" in harness._pending
    assert "s" in harness._moved


async def test_on_tool_waits_for_detached_load_before_forgetting_a_stale_boundary(tmp_path: Path):
    from types import SimpleNamespace

    from zett_agent.jit_harness import JITHarnessExtension

    boundaries = ["sandboxed"]
    harness = SwitchedHarness(tmp_path / "root", HarnessSwitch(on=True), boundary=lambda: boundaries[0])
    harness._follow_boundary("s")
    boundaries[0] = "none"

    gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def _wait() -> None:
        await gate

    detached = asyncio.create_task(_wait())

    class _BusyHarness:
        active = False

        def _detached_load(self):
            return detached if not detached.done() else None

    harness._sessions["s"] = _BusyHarness()  # type: ignore[assignment]
    forgotten: list[str] = []

    def forget(session_id: str) -> None:
        if not detached.done():
            raise RuntimeError("Cannot forget a harness with an active request or repository load")
        forgotten.append(session_id)
        harness._sessions.pop(session_id, None)

    harness.forget_session = forget  # type: ignore[method-assign]
    mounted: list[str] = []

    async def fake_super_on_tool(self, context) -> None:
        assert context.session_id not in harness._sessions, "old host must be forgotten before mounting the next"
        mounted.append(context.session_id)

    orig_on_tool = JITHarnessExtension.on_tool
    JITHarnessExtension.on_tool = fake_super_on_tool  # type: ignore[method-assign]
    try:
        call = asyncio.create_task(harness.on_tool(SimpleNamespace(session_id="s")))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        assert not call.done(), "must wait for the detached load instead of mounting the stale host"
        gate.set_result(None)
        await call
    finally:
        JITHarnessExtension.on_tool = orig_on_tool  # type: ignore[method-assign]

    assert forgotten == ["s"]
    assert mounted == ["s"]
    assert harness._built["s"] == "none"
    assert "s" not in harness._pending
    assert harness.engaged(SimpleNamespace(session_id="s"))  # type: ignore[arg-type]


async def test_on_tool_does_not_mark_engaged_when_super_on_tool_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    from zett_agent.jit_harness import JITHarnessExtension

    harness = SwitchedHarness(tmp_path / "root", HarnessSwitch(on=True))

    async def fail(self, context) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(JITHarnessExtension, "on_tool", fail)

    with pytest.raises(asyncio.CancelledError):
        await harness.on_tool(SimpleNamespace(session_id="s"))  # type: ignore[arg-type]

    assert not harness.engaged(SimpleNamespace(session_id="s"))  # type: ignore[arg-type]
