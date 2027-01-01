"""A command can list the words it takes first, and the menu offers them after the command and a space."""

from __future__ import annotations

import asyncio
import sys
from importlib.metadata import EntryPoint
from types import ModuleType

import pytest
from test_zettcode_app import FakeConfig, _harness, _presented_page, build_app, rows_and_commands

from zettcode.app.plugins.loader import terminal_context
from zettcode.app.ui import ZettCodeApp
from zettcode.app.ui import app as app_module
from zettcode.app.ui.foreground import ForegroundChoice, codex_workspace_write_supported, foreground_choices
from zettcode.app.ui.widgets.completer import CommandCompleter
from zettcode.config import ModelConfig
from zettcode.harness import Capabilities, HarnessDescriptor, HarnessModel, HarnessRegistration, TurnEnd
from zettcode.plugin_api.commands import Command, CommandContext, CommandResult, Subcommand
from zettcode.sdk import harnesses
from zettcode.sdk.external_session import ForegroundSession


async def nothing(context: CommandContext) -> CommandResult:
    return CommandResult()


def completer() -> CommandCompleter:
    return CommandCompleter(
        (
            Command(
                "/deploy", "ship it", "plugin", nothing, subcommands=("staging", Subcommand("prod", "the real one"))
            ),
            Command("/plain", "takes anything", "plugin", nothing),
            Command("/dynamic", "asked each time", "plugin", nothing, subcommands=lambda: [Subcommand("now")]),
        )
    )


def values(candidates: object) -> list[str]:
    return [item.value for item in candidates]  # type: ignore[attr-defined]


def test_the_words_after_a_command_and_a_space_are_offered():
    found = completer()("/deploy ", len("/deploy "))

    assert values(found) == ["staging", "prod"]
    assert [item.description for item in found] == ["", "the real one"]


def test_what_has_been_typed_of_the_word_filters_them():
    assert values(completer()("/deploy pr", len("/deploy pr"))) == ["prod"]
    assert values(completer()("/deploy x", len("/deploy x"))) == []


def test_a_command_with_no_subcommands_offers_nothing_after_it():
    assert values(completer()("/plain ", len("/plain "))) == []
    assert values(completer()("/nosuch ", len("/nosuch "))) == []


def test_only_the_word_right_after_the_command_is_filtered():
    assert values(completer()("/deploy prod ", len("/deploy prod "))) == []
    assert values(completer()("/deploy prod st", len("/deploy prod st"))) == []
    # Not a command at all: the first word is ordinary text.
    assert values(completer()("deploy ", len("deploy "))) == []


def test_a_function_is_asked_each_time():
    calls: list[int] = []
    command = Command("/n", "", "plugin", nothing, subcommands=lambda: calls.append(1) or ["a", "b"])
    menu = CommandCompleter((command,))

    assert values(menu("/n ", 3)) == ["a", "b"]
    assert values(menu("/n ", 3)) == ["a", "b"]
    assert len(calls) == 2


def test_the_commands_are_still_offered_by_their_first_word():
    assert values(completer()("/d", 2)) == ["/deploy", "/dynamic"]


def test_a_plugin_registers_the_words_with_its_command():
    ctx = terminal_context(FakeConfig())

    command = ctx.tui.register_command("deploy", "ship it", nothing, subcommands=["staging", "prod"])

    assert [option.name for option in command.options()] == ["staging", "prod"]
    assert ctx.tui.registered_commands[0] is command


async def test_the_shell_offers_config_words_and_tab_takes_one():
    app = build_app()
    harness = _harness(app)

    harness.write("/config ")

    assert values(app.completions.items) == ["add", "remove", "list"]
    assert "show the models in the file" in harness.text()

    harness.write("re")
    assert values(app.completions.items) == ["remove"]

    harness.press("tab")

    assert app.composer.text == "/config remove "
    assert app.completions.visible is False


async def test_enter_on_a_word_that_says_everything_switches_at_once_without_a_picker():
    app = build_app()
    harness = _harness(app)
    assert app.agent.active_model.model == "gpt-5-mini"

    harness.write("/model ")
    harness.press("down")
    assert app.completions.current.value == "GPT-4o"
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.active_model.model == "gpt-4o"
    assert app.app.screens.top.name == "main"
    assert app.composer.text == ""


async def test_enter_straight_after_the_space_takes_the_highlighted_word_not_the_picker():
    app = build_app()
    harness = _harness(app)
    other = "light" if app.app.theme.name == "dark" else "dark"

    harness.write("/theme ")
    harness.press("down" if app.completions.current.value != other else "up")
    assert app.completions.current.value == other
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.app.theme.name == other
    assert app.app.screens.top.name == "main"


async def test_enter_on_part_of_a_word_that_says_everything_picks_it_and_runs():
    app = build_app()
    harness = _harness(app)

    harness.write("/theme li")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.app.theme.name == "light"
    assert app.composer.text == ""


def deploy_app() -> tuple[ZettCodeApp, list[str]]:
    """A shell with one plugin command whose first word is either complete (staging) or only a start (add)."""
    heard: list[str] = []

    async def deploy(context: CommandContext) -> CommandResult:
        heard.append(context.argument)
        return CommandResult()

    command = Command(
        "/deploy",
        "ship it",
        "plugin",
        deploy,
        subcommands=[Subcommand("add", needs_more=True), Subcommand("staging"), Subcommand("status")],
    )
    return build_app(plugins=rows_and_commands(commands=(command,))), heard


async def test_enter_straight_after_the_space_on_a_word_that_needs_more_runs_the_command_bare():
    app, heard = deploy_app()
    harness = _harness(app)

    harness.write("/deploy ")
    assert app.completions.current.value == "add"
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert heard == [""]
    assert app.composer.text == ""


async def test_enter_on_part_of_a_word_that_needs_more_only_completes_it():
    app, heard = deploy_app()
    harness = _harness(app)

    harness.write("/deploy ad")
    harness.press("enter")

    assert app.composer.text == "/deploy add "
    assert app.completions.visible is False
    assert heard == []


async def test_enter_on_part_of_a_complete_word_runs_it_with_the_word():
    app, heard = deploy_app()
    harness = _harness(app)

    harness.write("/deploy stag")
    assert app.completions.current.final is True
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert heard == ["staging"]
    assert app.composer.text == ""


async def test_the_levels_the_menu_lists_are_the_words_of_permission_and_effort_has_none():
    app = build_app()
    harness = _harness(app)

    harness.write("/permission ")
    assert values(app.completions.items) == list(app.agent.permissions)
    assert app.completions.items[0].description

    app.composer.clear()
    harness.write("/effort ")

    assert values(app.completions.items) == [], "effort has a panel with arrow keys instead"


async def test_the_models_are_offered_by_the_name_model_accepts():
    app = build_app()
    harness = _harness(app)

    harness.write("/model ")

    assert values(app.completions.items) == ["gpt-5-mini", "GPT-4o"]
    assert [item.description for item in app.completions.items] == [
        "using ZettCode harness · file · chat · gpt-5-mini",
        "using ZettCode harness · file · chat · gpt-4o",
    ]
    assert all(app.agent.find_model(name) is not None for name in values(app.completions.items))

    app.composer.clear()
    harness.write("/model claude-code:opus")
    assert not app.completions.items
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert "bound to ZettCode" in app.transcript.entries[-1].text


async def test_model_enter_distinguishes_native_and_claude_and_keeps_the_bound_alias(monkeypatch):
    catalog = foreground_choices()
    calls = []

    def discover():
        calls.append(True)
        return catalog

    monkeypatch.setattr(app_module, "foreground_choices", discover)
    app = build_app(fresh_session=True)
    harness = _harness(app)
    app.agent.runtime.config.models += (ModelConfig(model="opus"), ModelConfig(model="local:latest"))
    created = []

    class External:
        async def prompt(self, prompt, *, on_event, on_preview=None, **_kwargs):
            return TurnEnd("external answer")

    def create(workspace, backend, model, *, workspace_write, collaboration_mode):
        assert (workspace_write, collaboration_mode) == (False, "default")
        created.append((backend, model))
        return External()

    monkeypatch.setattr(ForegroundSession, "create", create)

    async def enter(line):
        harness.write(line)
        harness.press("enter")
        await asyncio.wait_for(app.task, 2)

    await enter("/model")
    external = [item for item in _presented_page(app).list.items if isinstance(item.value, ForegroundChoice)]
    assert [item.label for item in external] == [
        "5. Claude Sonnet (fallback alias)",
        "6. Claude Opus (fallback alias)",
        "7. Claude Haiku (fallback alias)",
    ]
    assert all("Claude Code" in item.description for item in external)
    harness.press("escape")

    harness.write("/model ")
    assert values(app.completions.items) == [
        "gpt-5-mini",
        "GPT-4o",
        "opus",
        "local:latest",
        "claude-code:sonnet",
        "claude-code:opus",
        "claude-code:haiku",
    ]
    assert [item.display for item in app.completions.items[-3:]] == [
        "Claude Sonnet (fallback alias)",
        "Claude Opus (fallback alias)",
        "Claude Haiku (fallback alias)",
    ]
    assert all("Claude Code" in item.description for item in app.completions.items[-3:])
    app.composer.clear()
    harness.write("/model claude-code:o")
    assert app.completions.current.value == "claude-code:opus"
    assert "Claude Opus" in harness.text()
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert app._foreground_choice.model == "opus"
    assert app.agent.active_model.model == "gpt-5-mini"
    assert app.app.screens.top.name == "main"
    assert not created

    await enter("/model opus")
    assert app.agent.active_model.model == "opus"
    assert app._foreground_choice is None
    await enter("/model local:latest")
    assert app.agent.active_model.model == "local:latest"
    await enter("/model claude-code:unknown")
    assert any("Unknown or unavailable Claude Code model" in row.text for row in app.transcript.entries)
    assert app._foreground_choice is None
    await enter("/model claude-code:opus")
    await enter("first")
    assert created == [("claude-code", "opus")]
    session = app._foreground_session
    choice = app._foreground_choice

    harness.write("/model ")
    assert values(app.completions.items) == ["claude-code:sonnet", "claude-code:opus", "claude-code:haiku"]
    opus_item = next(item for item in app.completions.items if item.value == "claude-code:opus")
    assert opus_item.display == "Claude Opus (fallback alias)"
    assert opus_item.current
    assert "switch within Claude Code" in opus_item.description
    app.composer.clear()
    harness.write("/model claude-code:opus")
    count = len(app.transcript.entries)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert app._foreground_choice is choice and app._foreground_session is session
    assert len(app.transcript.entries) == count
    for rejected in ("opus", "GPT-4o"):
        await enter(f"/model {rejected}")
        assert "cannot switch models" in app.transcript.entries[-1].text
    assert app._foreground_choice is choice and app._foreground_session is session
    assert app.agent.active_model.model == "local:latest"
    # Same-harness switching is now allowed in-place on a bound external session.
    await enter("/model claude-code:haiku")
    assert app._foreground_choice.model == "haiku" and app._foreground_session is session
    await enter("/model")
    assert [item.label for item in _presented_page(app).list.items] == [
        "1. Claude Sonnet (fallback alias)",
        "2. Claude Opus (fallback alias)",
        "3. Claude Haiku (fallback alias) (current)",
    ]
    assert calls == [True]


@pytest.mark.parametrize("binding", ["picker", "removed", "bound", "inline"])
async def test_model_catalog_updates_once_without_changing_bound_sessions(
    monkeypatch, no_live_model_discovery, binding
):
    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    release = asyncio.Event()
    calls = []
    live = (
        ForegroundChoice("claude-code", "Claude Code", "fable", "claude-fable-5-2 (fable)"),
        ForegroundChoice("claude-code", "Claude Code", "opus", "deepseek-v4-pro[1m] (opus)"),
    )

    async def discover(workspace):
        calls.append(workspace)
        await release.wait()
        return live, False

    class External:
        async def prompt(self, prompt, *, on_event, on_preview=None, **_kwargs):
            return TurnEnd("external answer")

    opened = []

    def create(workspace, backend, model, *, workspace_write, collaboration_mode):
        assert (workspace_write, collaboration_mode) == (False, "default")
        opened.append((backend, model))
        return External()

    monkeypatch.setattr(app_module, "discover_foreground_choices", discover)
    monkeypatch.setattr(ForegroundSession, "create", create)
    app = build_app(fresh_session=True)
    terminal = _harness(app)
    if binding == "picker":
        assert app.submit("/model")
        await asyncio.wait_for(app.task, 2)
        page = _presented_page(app)
        page.list.select(
            next(i for i, row in enumerate(page.list.items) if getattr(row.value, "model", None) == "opus")
        )
        assert "fallback alias" in page.list.current.label
    elif binding == "inline":
        terminal.write("/model claude-code:o")
        assert app.completions.current.value == "claude-code:opus"
    else:
        assert app.submit("/model claude-code:haiku")
        await asyncio.wait_for(app.task, 2)
        if binding == "bound":
            assert app.submit("first")
            await asyncio.wait_for(app.task, 2)
    release.set()
    await asyncio.wait_for(app._foreground_catalog_task, 2)
    if binding == "picker":
        assert page.list.current.value == live[1]
        terminal.press("enter")
        assert app._foreground_choice == live[1]
        assert app.submit("first")
        await asyncio.wait_for(app.task, 2)
        assert opened == [("claude-code", "opus")]
    elif binding == "removed":
        assert app.submit("do not reroute this") is False
        assert "no longer offered" in app._flash_text()
        assert not opened
    elif binding == "bound":
        assert app._foreground_choice.model == "haiku"
        assert opened == [("claude-code", "haiku")]
    else:
        assert app.completions.current.display == live[1].label
        app.composer.clear()
    terminal.write("/model ")
    expected = (
        [app._foreground_choice.argument, *[c.argument for c in live]]
        if not app._harness_draft and all(c.argument != app._foreground_choice.argument for c in live)
        else [choice.argument for choice in live]
    )
    assert [item.value for item in app.completions.items if item.value.startswith("claude-code:")] == expected
    assert calls == [app.client.workspace]


async def test_a_direct_qualified_model_waits_for_the_dynamic_catalog(monkeypatch, no_live_model_discovery):
    from dataclasses import replace

    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    app = build_app(fresh_session=True)
    started, release = asyncio.Event(), asyncio.Event()
    actual = harnesses.external_backends()["codex"]

    async def discover(workspace):
        started.set()
        await release.wait()
        return (HarnessModel("fake-model", "Codex Test Model"),)

    descriptor = actual.descriptor
    backends = {"codex": replace(actual, descriptor=descriptor, model_discovery=discover, catalog_discovery=None)}
    for module in ("app.ui.app", "app.ui.foreground", "sdk.external_session"):
        monkeypatch.setattr(f"zettcode.{module}.external_backends", lambda: backends)
    assert app.submit("/model codex:fake-model")
    await asyncio.wait_for(started.wait(), 2)
    assert app.task is not None and not app.task.done(), "the command waits for the pending probe"
    release.set()
    await asyncio.wait_for(app.task, 2)
    assert app._foreground_choice == ForegroundChoice("codex", "Codex", "fake-model", "Codex Test Model")


async def test_cancelling_a_direct_model_wait_leaves_the_probe_running(monkeypatch, no_live_model_discovery):
    from dataclasses import replace

    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    app = build_app(fresh_session=True)
    started, release = asyncio.Event(), asyncio.Event()
    actual = harnesses.external_backends()["codex"]

    async def discover(workspace):
        started.set()
        await release.wait()
        return (HarnessModel("fake-model", "Codex Test Model"),)

    descriptor = actual.descriptor
    backends = {"codex": replace(actual, descriptor=descriptor, model_discovery=discover, catalog_discovery=None)}
    for module in ("app.ui.app", "app.ui.foreground", "sdk.external_session"):
        monkeypatch.setattr(f"zettcode.{module}.external_backends", lambda: backends)
    assert app.submit("/model codex:fake-model")
    await asyncio.wait_for(started.wait(), 2)
    probe = app._foreground_catalog_task
    assert probe is not None and not probe.done()
    assert app.task is not None
    app.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await app.task
    assert not probe.cancelled(), "cancelling the command must not cancel the shell's catalog probe"
    release.set()
    await asyncio.wait_for(probe, 2)

    terminal = _harness(app)
    terminal.write("/model ")
    assert any(item.value == "codex:fake-model" for item in app.completions.items)


async def test_failed_model_discovery_only_retries_on_explicit_picker_open(monkeypatch, no_live_model_discovery):
    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    app = build_app(fresh_session=True)
    terminal = _harness(app)
    calls = []
    live = (ForegroundChoice("claude-code", "Claude Code", "opus", "Reported model (opus)"),)

    async def discover(workspace):
        calls.append(workspace)
        return (app._foreground_catalog, True) if len(calls) == 1 else (live, False)

    monkeypatch.setattr(app_module, "discover_foreground_choices", discover)
    terminal.write("/model ")
    await asyncio.wait_for(app._foreground_catalog_task, 2)
    first = app._foreground_catalog_task
    terminal.write("claude-code:o")
    assert app._foreground_catalog_task is first
    assert len(calls) == 1
    app.composer.clear()
    assert app.submit("/model")
    await asyncio.wait_for(app.task, 2)
    await asyncio.wait_for(app._foreground_catalog_task, 2)
    assert app._foreground_catalog_task is not first
    assert calls == [app.client.workspace] * 2
    assert live[0] in [item.value for item in _presented_page(app).list.items]


@pytest.mark.parametrize("collaboration", ["default", "plan"])
async def test_codex_model_picker_stop_and_local_resume(tmp_path, monkeypatch, no_live_model_discovery, collaboration):
    from contextlib import asynccontextmanager
    from dataclasses import replace

    from zettcode.app.ui import foreground
    from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
    from zettcode.harness import AssistantText, Conversation, Harness, QuestionOption, QuestionRequest, UserQuestion
    from zettcode.tui import walk

    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    app = build_app(fresh_session=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(app.client, "workspace", workspace)
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    actual = harnesses.external_backends()["codex"]
    opened = []
    started = asyncio.Event()
    interrupted = asyncio.Event()
    answers = []
    replied = asyncio.Event()
    try_commit = asyncio.Event()
    committed = []

    class Turn(Conversation):
        resume_handle = "codex-vendor-thread"

        async def turn(self, prompt):
            yield AssistantText("mock answer")
            if prompt.text == "stop this":
                started.set()
                await interrupted.wait()
                yield TurnEnd(interrupted=True)
            else:
                opening = opened[-1]
                if opening.request_question is not None:
                    question = UserQuestion("Release", "Which release?", (QuestionOption("alpha"),), allow_text=False)
                    answers.append(
                        await opening.request_question(QuestionRequest(opening.session_id, "question", (question,)))
                    )
                    replied.set()
                    await try_commit.wait()
                    committed.append(opening.commit_interaction(lambda: committed.append("sent")))
                yield TurnEnd("mock answer")

        async def interrupt(self):
            interrupted.set()

    class MockHarness(Harness):
        id, title = actual.descriptor.id, actual.title
        capabilities = replace(actual.descriptor.capabilities, foreground_plan=True)

        @asynccontextmanager
        async def open(self, opts):
            opened.append(opts)
            yield Turn()

    async def discover(cwd):
        assert cwd == workspace
        return (HarnessModel("fake-model", "Codex Test Model"),)

    descriptor = replace(actual.descriptor, capabilities=MockHarness.capabilities)
    backends = {
        "codex": replace(
            actual, descriptor=descriptor, factory=MockHarness, model_discovery=discover, catalog_discovery=None
        )
    }
    for module in ("app.ui.app", "app.ui.foreground", "sdk.external_session"):
        monkeypatch.setattr(f"zettcode.{module}.external_backends", lambda: backends)
    terminal = _harness(app)

    async def command(line):
        assert app.submit(line)
        await asyncio.wait_for(app.task, 2)

    await command("/model")
    await asyncio.wait_for(app._foreground_catalog_task, 2)
    expected = ForegroundChoice("codex", "Codex", "fake-model", "Codex Test Model")
    assert expected in [item.value for item in _presented_page(app).list.items]
    assert not opened
    terminal.press("escape")
    monkeypatch.setattr(foreground, "os_name", "nt")
    await command("/model codex:fake-model")
    await command("/codex")
    assert app.transcript.entries[-1].text == "Codex: read-only · Default"
    cmd, _ = app._lookup("/codex")
    assert cmd is not None
    assert [word.name for word in cmd.options()] == ["read-only", "default", "plan"]
    await command("/codex workspace-write")
    assert any("requires a supported POSIX sandbox" in row.text for row in app.transcript.entries)
    await command(f"/codex {collaboration}")
    app.app.begin_painting()
    assert app.submit("stop this")
    await asyncio.wait_for(started.wait(), 2)
    terminal.press("ctrl_c")
    await asyncio.wait_for(app.task, 2)
    saved = app._foreground_session
    assert saved.id != Turn.resume_handle
    assert saved.history().events[-1].payload["interrupted"] is True
    assert saved.collaboration_mode == collaboration and not saved.workspace_write
    assert cmd.options() == ()
    await command("/codex read-only")
    assert any("fixed for this session" in row.text for row in app.transcript.entries)
    await command("/new")
    assert app._foreground_collaboration == "default" and not app._foreground_workspace_write
    await command(f"/resume {saved.id}")
    assert len(opened) == 1 and app._foreground_session == saved
    assert app._foreground_collaboration == collaboration
    assert collaboration.title() in terminal.render().text
    assert app.submit("next")
    if collaboration == "plan":

        async def visible_question():
            while True:
                for widget in walk(app.app.screens.top.widget):
                    if isinstance(widget, LiveQuestionPage):
                        return widget
                await asyncio.sleep(0)

        page = await asyncio.wait_for(visible_question(), 2)
        assert page.on_answer is None
        assert "Which release?" in terminal.render().text
        assert app.submit("/help") is False
        terminal.press("enter")
        await asyncio.wait_for(replied.wait(), 2)
        assert answers == [((0,),)]
        app.app.end_painting()
        try_commit.set()
    await asyncio.wait_for(app.task, 2)
    if collaboration == "plan":
        assert committed == [False]
    assert opened[-1].resume_handle == Turn.resume_handle
    assert opened[-1].model == "fake-model" and opened[-1].request_approval is None
    assert opened[-1].collaboration_mode == collaboration
    assert (opened[-1].request_question is not None) == (collaboration == "plan")


@pytest.mark.parametrize("harness", ["codex", "claude-code"])
def test_foreground_choice_change_drops_saved_retry_but_preserves_editor(harness):
    app = build_app(fresh_session=True)
    original = ForegroundChoice("codex", "Codex", "first-model", "First Model")
    app._use_foreground(original)
    app._foreground_retry_text = "saved prompt from first model"
    app.composer.set_text("new draft text")

    app._use_foreground(original)
    assert app._foreground_retry_text == "saved prompt from first model"

    app._use_foreground(ForegroundChoice(harness, harness, "second-model", "Second Model"))
    assert app._foreground_retry_text is None
    assert app.composer.text == "new draft text"


async def test_second_harness_model_picker_uses_entry_point_metadata_only(monkeypatch):
    descriptor = HarnessDescriptor(
        "second-harness",
        "Second Harness",
        Capabilities(resume=True, select_model=True),
        (HarnessModel("unusual-model", "Official Display Label"),),
    )
    module = ModuleType("synthetic_harness_catalog")
    module.registration = HarnessRegistration(descriptor, lambda: pytest.fail("the picker loaded the adapter"))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        harnesses,
        "entry_points",
        lambda *, group: [EntryPoint(descriptor.id, f"{module.__name__}:registration", group)],
    )
    harnesses.external_backends.cache_clear()
    try:
        app = build_app(fresh_session=True)
        terminal = _harness(app)
        terminal.write("/model")
        terminal.press("enter")
        await asyncio.wait_for(app.task, 2)
        external = [item for item in _presented_page(app).list.items if isinstance(item.value, ForegroundChoice)]
        assert [item.value for item in external] == [
            ForegroundChoice(descriptor.id, descriptor.title, "unusual-model", "Official Display Label")
        ]
        terminal.press("escape")
        terminal.write("/model second-harness:unusual-model")
        terminal.press("enter")
        await asyncio.wait_for(app.task, 2)
        assert app._foreground_choice == external[0].value
    finally:
        harnesses.external_backends.cache_clear()


LIVE_FOREGROUND = (
    ForegroundChoice("claude-code", "Claude Code", "opus", "Claude Opus (live)"),
    ForegroundChoice("codex", "Codex", "gpt-5.4", "GPT-5.4 (Codex)"),
    ForegroundChoice("agy", "Antigravity CLI (Auto)", "gemini-3", "Gemini 3 (AGY)"),
)


def _model_values(page: object) -> list[str]:
    values = []
    for item in page.list.items:  # type: ignore[attr-defined]
        value = item.value
        values.append(value.argument if isinstance(value, ForegroundChoice) else value.name)
    return values


def _choose_model(app: ZettCodeApp, harness: object, terminal: object, argument: str) -> None:
    page = _presented_page(app)
    values = [item.value.argument if isinstance(item.value, ForegroundChoice) else None for item in page.list.items]
    page.list.select(values.index(argument))
    terminal.press("enter")  # type: ignore[attr-defined]


async def test_new_session_paths_leave_foreground_and_offer_every_model(monkeypatch, no_live_model_discovery):
    from zettcode.harness import TurnEnd

    async def discover(workspace):
        return LIVE_FOREGROUND, False

    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    monkeypatch.setattr(app_module, "discover_foreground_choices", discover)

    class External:
        id = "11111111-1111-4111-8111-111111111111"

        async def prompt(self, prompt, **kwargs):
            if kwargs.get("on_ready") is not None:
                kwargs["on_ready"]()
            return TurnEnd("external answer")

    def create(workspace, backend, model, *, workspace_write, collaboration_mode):
        return External()

    monkeypatch.setattr(ForegroundSession, "create", create)

    for path in ("new", "workbench"):
        app = build_app(fresh_session=True)
        terminal = _harness(app)
        await _enter(app, terminal, "/model claude-code:opus")
        assert app._foreground_choice is not None and app._foreground_choice.model == "opus"
        assert app.submit("first")
        await asyncio.wait_for(app.task, 2)
        assert app._foreground_session is not None and not app._harness_draft

        if path == "new":
            assert app.submit("/new")
            await asyncio.wait_for(app.task, 2)
            if app._foreground_catalog_task is not None:
                await asyncio.wait_for(app._foreground_catalog_task, 2)
            assert app.submit("/model")
            await asyncio.wait_for(app.task, 2)
        else:
            app._workbench_new_session()
            if app._foreground_catalog_task is not None:
                await asyncio.wait_for(app._foreground_catalog_task, 2)
            assert app._foreground_choice is None and app._foreground_session is None and app._harness_draft
            assert app._foreground_workspace_write is False and app._foreground_collaboration == "default"
            assert app._foreground_model is None and app._foreground_effort is None
            assert app.submit("/model")

        page = _presented_page(app)
        values = _model_values(page)
        assert {"gpt-5-mini", "GPT-4o", "claude-code:opus", "codex:gpt-5.4", "agy:gemini-3"} <= set(values)

        _choose_model(app, None, terminal, "codex:gpt-5.4")
        if path == "new":
            assert app._foreground_choice == LIVE_FOREGROUND[1] and app._harness_draft
        else:
            draft = app._workbench.active_session()
            assert draft is not None and draft.runtime_kind == "external"
            assert (draft.harness_id, draft.model, draft.workspace_write) == (
                "codex",
                "gpt-5.4",
                codex_workspace_write_supported(),
            )

        if path == "new":
            await _enter(app, terminal, "/model GPT-4o")
            assert app._foreground_choice is None
            assert app.agent.active_model.model == "gpt-4o"
        else:
            assert app.submit("/model")
            _choose_model(app, None, terminal, "agy:gemini-3")
            draft = app._workbench.active_session()
            assert draft is not None and (draft.harness_id, draft.model) == ("agy", "gemini-3")
            assert app.submit("/model")
            page = _presented_page(app)
            native = next(i for i, item in enumerate(page.list.items) if item.value.name == "GPT-4o")
            page.list.select(native)
            terminal.press("enter")
            draft = app._workbench.active_session()
            assert draft is not None and draft.runtime_kind == "native" and draft.harness_id is None
            assert draft.model in ("GPT-4o", "gpt-4o")


async def test_failed_discovery_in_a_new_draft_still_offers_the_other_harnesses(monkeypatch, no_live_model_discovery):
    calls = []

    async def discover(workspace):
        calls.append(workspace)
        # Codex fell back while Claude and AGY were discovered: the picker keeps all successful catalogs.
        return LIVE_FOREGROUND, True

    monkeypatch.setattr(app_module.ZettCodeApp, "_start_model_discovery", no_live_model_discovery)
    monkeypatch.setattr(app_module, "discover_foreground_choices", discover)
    app = build_app(fresh_session=True)
    _harness(app)
    app._foreground_catalog = (ForegroundChoice("claude-code", "Claude Code", "opus", "Claude Opus"),)
    app._foreground_catalog_fallback = True
    assert app.submit("/model")
    await asyncio.wait_for(app.task, 2)
    if app._foreground_catalog_task is not None:
        await asyncio.wait_for(app._foreground_catalog_task, 2)
    page = _presented_page(app)
    values = _model_values(page)
    assert {"claude-code:opus", "codex:gpt-5.4", "agy:gemini-3"} <= set(values)
    assert calls == [app.client.workspace]


async def _enter(app: ZettCodeApp, terminal: object, line: str) -> None:
    terminal.write(line)  # type: ignore[attr-defined]
    terminal.press("enter")  # type: ignore[attr-defined]
    await asyncio.wait_for(app.task, 2)
