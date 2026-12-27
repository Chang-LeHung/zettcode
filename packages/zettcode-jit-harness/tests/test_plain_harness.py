"""The plain ``/harness`` the server and the editor run: workspace harnesses, gen, use, unload, default, fork."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.plugins.commands import PlainCommandContext, TextCommandResult, TurnCommandResult
from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.services import HARNESS
from zettcode.jit_harness.brief import CACHE_MISS, GEN_BRIEF, LOCKED, SUBCOMMANDS
from zettcode.jit_harness.harness_paths import workspace_harness_path
from zettcode.jit_harness.plain import register_plain
from zettcode.jit_harness.selection import HARNESS_CHOICES, HarnessChoices


def _context(tmp_path: Path, *, on: bool = False) -> tuple[HarnessSwitch, HarnessChoices, PluginContext]:
    switch = HarnessSwitch(on=on)
    choices = HarnessChoices()
    context = PluginContext(
        ZettCodeConfig(
            workspace=tmp_path,
            models=(ModelConfig(model="m", token="t"),),
            harness_dir=tmp_path / "harness",
        ),
        {HARNESS: switch, HARNESS_CHOICES: choices},
        name="harness",
    )
    return switch, choices, context


def test_the_plain_command_has_the_terminal_name_and_words(tmp_path: Path):
    _, _, context = _context(tmp_path)

    register_plain(context)

    (command,) = context.commands.commands
    assert command.name == "/harness"
    assert command.when_busy == "refuse"
    assert [getattr(word, "name", word) for word in command.subcommands] == [s.name for s in SUBCOMMANDS]


def test_no_word_reports_the_switch_without_a_panel(tmp_path: Path):
    _, _, context = _context(tmp_path, on=True)
    register_plain(context)
    (command,) = context.commands.commands

    result = command.handler(PlainCommandContext())

    assert isinstance(result, TextCommandResult)
    assert "**on**" in result.message and "/harness gen" in result.message


def test_gen_creates_a_workspace_harness_turns_switch_on_and_returns_turn(tmp_path: Path):
    switch, choices, context = _context(tmp_path)
    register_plain(context)
    (command,) = context.commands.commands
    host = SimpleNamespace(locked=False, session_id="s1")

    result = command.handler(PlainCommandContext(argument="gen a tool for TODOs", host=host))  # type: ignore[arg-type]

    assert isinstance(result, TurnCommandResult)
    assert switch.on is True
    assert choices.effective("s1") is not None
    assert choices.is_writable("s1") is True
    assert result.prompt.startswith(GEN_BRIEF)
    assert "a tool for TODOs" in result.prompt
    assert result.shown == "/harness gen a tool for TODOs"
    choices.release_all_locks()


def test_unload_and_reset_release_session_harness_without_affecting_other_sessions(tmp_path: Path):
    switch, choices, context = _context(tmp_path, on=True)
    register_plain(context)
    (command,) = context.commands.commands
    host_a = SimpleNamespace(locked=False, session_id="s-a")
    host_b = SimpleNamespace(locked=False, session_id="s-b")

    command.handler(PlainCommandContext(argument="new alpha", host=host_a))  # type: ignore[arg-type]
    command.handler(PlainCommandContext(argument="new beta", host=host_b))  # type: ignore[arg-type]

    result = command.handler(PlainCommandContext(argument="reset", host=host_a))  # type: ignore[arg-type]

    assert isinstance(result, TextCommandResult)
    assert switch.on is True, "unloading one session does not turn off the plugin for other sessions"
    assert choices.effective("s-a") is None
    assert choices.effective("s-b") is not None and choices.effective("s-b").name == "beta"
    assert "Nothing on disk was deleted" in result.message
    assert CACHE_MISS in result.message
    assert result.notification == ""
    choices.release_all_locks()


def test_reset_when_nothing_loaded_does_not_claim_a_cache_miss(tmp_path: Path):
    _, _, context = _context(tmp_path, on=False)
    register_plain(context)
    (command,) = context.commands.commands
    host = SimpleNamespace(locked=False, session_id="s1")

    result = command.handler(PlainCommandContext(argument="reset", host=host))  # type: ignore[arg-type]

    assert isinstance(result, TextCommandResult) and CACHE_MISS not in result.message


def test_a_held_session_refuses_gen_without_moving_the_switch(tmp_path: Path):
    switch, _, context = _context(tmp_path)
    register_plain(context)
    (command,) = context.commands.commands
    host = SimpleNamespace(locked=True)

    result = command.handler(PlainCommandContext(argument="gen", host=host))  # type: ignore[arg-type]

    assert isinstance(result, TextCommandResult)
    assert result.message == LOCKED
    assert switch.on is False


def test_another_word_lists_the_ones_it_takes(tmp_path: Path):
    _, _, context = _context(tmp_path)
    register_plain(context)
    (command,) = context.commands.commands

    result = command.handler(PlainCommandContext(argument="on"))

    assert isinstance(result, TextCommandResult)
    assert "not a word" in result.message
    assert "/harness gen" in result.message and "/harness unload" in result.message


def test_reset_takes_nothing_after_it(tmp_path: Path):
    switch, _, context = _context(tmp_path, on=True)
    register_plain(context)
    (command,) = context.commands.commands

    result = command.handler(PlainCommandContext(argument="reset now"))

    assert isinstance(result, TextCommandResult)
    assert "takes nothing after it" in result.message
    assert "not a word" not in result.message
    assert switch.on is True


def test_importing_the_plain_command_does_not_import_the_widgets():
    """The split exists so the server never loads the terminal; prove it in a process of its own."""
    script = (
        "import sys\n"
        "import zettcode.jit_harness.plain\n"
        "loaded = sorted(name for name in sys.modules if name == 'zettcode.tui' or name.startswith('zettcode.tui.'))\n"
        "assert not loaded, loaded\n"
    )

    subprocess.run([sys.executable, "-c", script], check=True)


def _library_context(tmp_path: Path):
    switch = HarnessSwitch(on=True)
    choices = HarnessChoices()
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        harness_dir=tmp_path / "harness",
    )
    context = PluginContext(config, {HARNESS: switch, HARNESS_CHOICES: choices}, name="harness")
    register_plain(context)
    (command,) = context.commands.commands
    entry = config.harness_dir / "library" / "todos" / "todos"
    entry.mkdir(parents=True)
    (entry / "__init__.py").write_text("", encoding="utf-8")
    (entry / "MANIFEST").write_text(
        'name = "todos"\nversion = "1"\ndescription = "d"\ntools = ["t"]\n', encoding="utf-8"
    )
    return command, choices, config


def test_the_editor_can_use_library_harness_and_fork_to_workspace_or_library(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    command, choices, config = _library_context(tmp_path)

    shared = command.handler(PlainCommandContext(argument="use todos"))
    assert isinstance(shared, TextCommandResult) and "`todos`" in shared.message and CACHE_MISS in shared.message
    assert choices.default is not None and choices.default.directory == config.harness_dir / "library" / "todos"

    ws_fork = command.handler(PlainCommandContext(argument="fork todos mine"))
    assert "Forked `todos` as workspace harness `mine`" in ws_fork.message
    assert (workspace_harness_path(config, "mine") / "todos" / "MANIFEST").is_file()

    lib_fork = command.handler(PlainCommandContext(argument="fork --library todos mine-lib"))
    assert "Copied library harness `todos` as `mine-lib`" in lib_fork.message
    assert (config.harness_dir / "library" / "mine-lib" / "todos" / "MANIFEST").is_file()

    assert "Nothing was changed" in command.handler(PlainCommandContext(argument="use nope")).message


def test_save_in_the_editor_needs_a_session_to_name(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    command, _, _ = _library_context(tmp_path)

    result = command.handler(PlainCommandContext(argument="save x"))

    assert "needs a session" in result.message
