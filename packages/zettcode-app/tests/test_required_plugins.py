"""The plugins the program cannot run without are named by the loader's caller, and nothing else is special.

A `disable` line or `[plugins] enabled = false` does not reach a required plugin, no switch writes one off, and the
program does not start when one is missing — a transcript with no presenters draws nothing. Every other plugin,
the pets and the palettes included, is an ordinary one: it has a row and a switch.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from zettcode.app.plugins import load_terminal_plugins
from zettcode.app.plugins.builtins import BuiltinThemes
from zettcode.app.plugins.inbox import InboxPlugin
from zettcode.app.plugins.loader import REQUIRED_NAMES, REQUIRED_PLUGINS
from zettcode.app.plugins.pet_overlay import PetOverlayPlugin
from zettcode.app.plugins.task_panel import TaskPanelPlugin
from zettcode.app.plugins.tree import TreePlugin
from zettcode.app.plugins.updater import UpdaterPlugin
from zettcode.commands.context import ContextPagePlugin
from zettcode.commands.help import HelpCommand
from zettcode.commands.hub_plugin import HubPlugin
from zettcode.commands.plugin import CommandsPlugin
from zettcode.commands.usage import UsageCommand
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.plugins import catalog, set_many
from zettcode.engine.plugins.loader import RequiredPluginError
from zettcode.pets.plugin import PetsPlugin
from zettcode.presenters.plugin import PresentersPlugin
from zettcode.presenters.rows import ShellRows, TurnLine


class Point:
    """The slice of an entry point the loader touches."""

    def __init__(self, name: str, target: object) -> None:
        self.name = name
        self._target = target

    def load(self) -> object:
        return self._target


#: The required plugins that are found through an entry point.
REQUIRED_POINTS = [
    Point("commands", CommandsPlugin),
    Point("help", HelpCommand),
    Point("presenters", PresentersPlugin),
    Point("shell", ShellRows),
    Point("turn-line", TurnLine),
]

#: Every part found through an entry point: the required ones, and the ones a reader may switch off.
POINTS = [
    *REQUIRED_POINTS,
    Point("hub", HubPlugin),
    Point("inbox", InboxPlugin),
    Point("pet-overlay", PetOverlayPlugin),
    Point("pets", PetsPlugin),
    Point("task-panel", TaskPanelPlugin),
    Point("themes", BuiltinThemes),
    Point("tree", TreePlugin),
    Point("updater", UpdaterPlugin),
    Point("usage", UsageCommand),
    Point("context", ContextPagePlugin),
]


def _config(tmp_path: Path, **overrides: object) -> ZettCodeConfig:
    return ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        plugins_dir=tmp_path / "plugins",
        plugins_file=tmp_path / "plugins.json",
        **overrides,  # type: ignore[arg-type]
    )


#: The program's required parts, the same list the loader names.
REQUIRED = REQUIRED_PLUGINS


def _load(tmp_path: Path, **overrides: object):
    return load_terminal_plugins(_config(tmp_path, **overrides), entry_points=POINTS, required=REQUIRED)


def test_the_required_plugins_are_the_rows_and_the_presenters():
    assert set(REQUIRED_PLUGINS) == {"shell", "turn-line", "presenters", "help", "commands"}


def test_a_disable_line_that_names_a_part_of_the_program_does_nothing(tmp_path: Path):
    plugins = _load(tmp_path, disabled_plugins=REQUIRED)

    assert set(REQUIRED) <= set(plugins.required)
    assert plugins.presenters, "the transcript still has the rows the program draws"
    # The agent's own plugins fail here for want of the services a runtime hands over; the required parts do not.
    assert {origin for origin, _why in plugins.failed}.isdisjoint(REQUIRED)


def test_plugins_disabled_as_a_whole_still_loads_what_the_program_requires(tmp_path: Path):
    plugins = _load(tmp_path, plugins_enabled=False)

    assert plugins.presenters
    assert "presenters" in [plugin.name for plugin in plugins.plugins]


def test_the_disable_file_does_not_reach_a_part_of_the_program_either(tmp_path: Path):
    (tmp_path / "plugins.json").write_text('{"disabled": ["presenters"]}', encoding="utf-8")

    plugins = _load(tmp_path)

    assert "presenters" in plugins.required and plugins.presenters


def test_the_reader_is_told_in_the_log_when_a_disable_line_names_a_part(tmp_path: Path, caplog):
    with caplog.at_level(logging.WARNING, logger="zettcode.plugins"):
        _load(tmp_path, disabled_plugins=("presenters", "turn-line"))

    assert sorted(record.plugin for record in caplog.records if record.message == "plugins.required") == [
        "presenters",
        "turn-line",
    ]


def test_a_name_that_is_not_a_part_of_the_program_is_not_warned_about(tmp_path: Path, caplog):
    with caplog.at_level(logging.WARNING, logger="zettcode.plugins"):
        _load(tmp_path, disabled_plugins=("a-distribution",))

    assert caplog.records == []


def test_the_program_does_not_start_without_its_presenters(tmp_path: Path):
    with pytest.raises(RequiredPluginError) as raised:
        load_terminal_plugins(_config(tmp_path), entry_points=[], required=REQUIRED_PLUGINS)

    assert raised.value.missing == {
        "shell": "not installed",
        "turn-line": "not installed",
        "presenters": "not installed",
        "help": "not installed",
        "commands": "not installed",
    }


@pytest.mark.parametrize("name", REQUIRED)
def test_no_switch_writes_a_required_part_off(tmp_path: Path, name: str):
    config = _config(tmp_path)
    bundle = _load(tmp_path)

    written, keys, problems = set_many(config, {name: False}, bundle=bundle, entry_points=POINTS)

    assert (written, keys) == ({}, [])
    assert len(problems) == 1 and "cannot be switched" in problems[0], problems
    assert not (tmp_path / "plugins.json").exists(), "nothing was written anywhere"


def test_the_plugins_page_lists_a_required_part_without_a_switch(tmp_path: Path):
    config = _config(tmp_path)
    bundle = _load(tmp_path)

    rows = {entry.origin: entry for entry in catalog(config, bundle, entry_points=POINTS)}

    assert set(REQUIRED) <= set(rows), "every plugin has a row, the required ones too"
    assert all(not rows[name].switchable and rows[name].required for name in REQUIRED), "but none to press"
    assert all(
        rows[name].switchable
        for name in (
            "hub",
            "inbox",
            "pet-overlay",
            "pets",
            "task-panel",
            "themes",
            "tree",
            "updater",
            "usage",
            "context",
        )
    ), "the others have one"


def test_disabling_hub_removes_slash_hub_while_keeping_required_commands_active(tmp_path: Path):
    """`/hub` is optional: `[plugins] disable = ["hub"]` omits `/hub` without disturbing core `commands`."""
    enabled = _load(tmp_path)
    disabled = _load(tmp_path, disabled_plugins=("hub",))

    assert "/hub" in {command.name for command in enabled.commands}
    assert "/hub" not in {command.name for command in disabled.commands}
    assert {"/plugins", "/model", "/resume", "/clear"} <= {command.name for command in disabled.commands}
    assert "hub" not in REQUIRED_PLUGINS


def test_disabling_extracted_tui_feature_plugins_leaves_core_shell_intact(tmp_path: Path):
    """`pet-overlay`, `task-panel`, `tree`, `inbox`, and `updater` are all optional TUI plugins."""
    plugins = _load(tmp_path, disabled_plugins=("pet-overlay", "task-panel", "tree", "inbox", "updater"))
    command_names = {command.name for command in plugins.commands}

    assert {"/pet", "/tree", "/inbox"}.isdisjoint(command_names)
    assert plugins.overlays == ()
    assert plugins.composer_slots == ()
    assert {"/plugins", "/model", "/help"} <= command_names
    assert plugins.presenters


def test_the_pets_and_the_palettes_are_parts_a_reader_may_switch_off(tmp_path: Path):
    """Only what the terminal cannot run without is protected: a pet is not worth a refusal to run."""
    plugins = _load(tmp_path, disabled_plugins=("pets", "themes"))

    assert plugins.pets == () and plugins.themes == ()
    assert plugins.presenters, "while the required parts are still there"
    assert {origin for origin, _why in plugins.failed}.isdisjoint(REQUIRED), "the agent's own plugins lack a runtime"


def test_the_terminal_hands_the_loader_every_name_it_cannot_run_without(tmp_path: Path, monkeypatch):
    import zettcode.app.plugins.loader as module
    from zettcode.plugin_api import TuiPlugins

    seen: dict[str, object] = {}

    def fake_run(loader: object, config: object, **kwargs: object) -> TuiPlugins:
        seen.update(kwargs)
        return TuiPlugins()

    monkeypatch.setattr(module, "run", fake_run)

    module.terminal_plugins(_config(tmp_path), {})

    assert tuple(seen["required"]) == REQUIRED_NAMES  # type: ignore[arg-type]


def test_a_process_with_no_screen_still_lists_every_plugin_so_none_is_hidden(tmp_path: Path):
    from zettcode.engine.plugins import load_plugins

    config = _config(tmp_path)
    headless = load_plugins(config, builtins=(), entry_points=[])
    terminal_points = [Point(name, target) for name, target in (("pets", PetsPlugin), ("themes", BuiltinThemes))]

    assert {row.origin for row in catalog(config, headless, entry_points=terminal_points)} == {"pets", "themes"}
