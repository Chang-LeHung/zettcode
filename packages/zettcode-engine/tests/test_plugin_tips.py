"""Only successfully activated plugins contribute validated waiting-row tips."""

from dataclasses import replace
from pathlib import Path

import pytest

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.plugins import Plugin, PluginContext, Plugins
from zettcode.engine.plugins.loader import load_plugins


class Point:
    def __init__(self, plugin: Plugin[PluginContext]) -> None:
        self.name = plugin.name
        self.plugin = plugin

    def load(self) -> Plugin[PluginContext]:
        return self.plugin


def config(tmp_path: Path, **changes: object) -> ZettCodeConfig:
    return replace(
        ZettCodeConfig(
            workspace=tmp_path,
            store=tmp_path / "sessions",
            models=(ModelConfig(model="test", token="test"),),
            plugins_dir=tmp_path / "plugins",
            plugins_file=tmp_path / "off.json",
        ),
        **changes,
    )


def test_tips_default_to_an_empty_tuple(tmp_path: Path):
    class Silent(Plugin[PluginContext]):
        name = "silent"

    bundle = load_plugins(config(tmp_path), entry_points=(), builtins=(Silent,))

    assert Plugin.tips == ()
    assert Plugins().tips == ()
    assert bundle.tips == ()
    assert bundle.failed == ()
    assert [plugin.name for plugin in bundle.plugins] == ["silent"]


def test_tips_are_unique_in_activation_order_not_hook_priority(tmp_path: Path):
    class Later(Plugin[PluginContext]):
        name = "later"
        deps = ("first",)
        priority = 100
        tips = ("Shared hint.", "Later hint.", "Later hint.")

    class First(Plugin[PluginContext]):
        name = "first"
        priority = 0
        tips = ("First hint.", "Shared hint.")

    bundle = load_plugins(config(tmp_path), entry_points=(Point(Later()), Point(First())))

    assert [plugin.name for plugin in bundle.plugins] == ["first", "later"]
    assert bundle.tips == ("First hint.", "Shared hint.", "Later hint.")
    assert bundle.failed == ()


def test_disabled_default_off_failed_and_clashing_plugins_contribute_no_tips(tmp_path: Path):
    class Kept(Plugin[PluginContext]):
        name = "kept"
        tips = ("Kept hint.",)

        def activate(self, ctx: PluginContext) -> None:
            ctx.provide("unique-service", object())

    class Disabled(Plugin[PluginContext]):
        name = "disabled"
        tips = ("Disabled hint.",)

        def activate(self, ctx: PluginContext) -> None:
            pytest.fail("a disabled plugin must not activate")

    class DefaultOff(Plugin[PluginContext]):
        name = "default-off"
        tips = ("Default-off hint.",)

        @classmethod
        def default_enabled(cls) -> bool:
            return False

    class Failed(Plugin[PluginContext]):
        name = "failed"
        tips = ("Failed hint.",)

        def activate(self, ctx: PluginContext) -> None:
            ctx.provide("discarded-service", object())
            raise RuntimeError("activation broke")

    class Clashing(Kept):
        name = "clashing"
        tips = ("Clashing hint.",)

    points = tuple(Point(cls()) for cls in (Kept, Disabled, DefaultOff, Failed, Clashing))
    settings = config(tmp_path, disabled_plugins=("disabled",))
    bundle = load_plugins(settings, entry_points=points)

    assert bundle.tips == ("Kept hint.",)
    assert [plugin.name for plugin in bundle.plugins] == ["kept"]
    assert bundle.default_off == ("default-off",)
    assert {origin for origin, _ in bundle.failed} == {"failed", "clashing"}
    assert "discarded-service" not in bundle.services

    enabled = load_plugins(replace(settings, enabled_plugins=("default-off",)), entry_points=points)
    assert enabled.tips == ("Kept hint.", "Default-off hint.")


@pytest.mark.parametrize(
    "malformed",
    [
        None,
        "not a tuple",
        ["List hint."],
        (1,),
        ("",),
        (" ",),
        (" leading",),
        ("trailing ",),
        ("two\nlines",),
        ("two\rlines",),
        ("Valid hint.", None),
    ],
)
def test_malformed_tips_fail_only_their_plugin(tmp_path: Path, malformed: object):
    class Malformed(Plugin[PluginContext]):
        name = "malformed"

        def activate(self, ctx: PluginContext) -> None:
            ctx.provide("discarded-service", object())
            self.tips = malformed

    class Healthy(Plugin[PluginContext]):
        name = "healthy"
        tips = ("Healthy hint.",)

    bundle = load_plugins(config(tmp_path), entry_points=(), builtins=(Malformed, Healthy))

    assert bundle.tips == ("Healthy hint.",)
    assert [plugin.name for plugin in bundle.plugins] == ["healthy"]
    assert len(bundle.failed) == 1
    assert bundle.failed[0][0] == "malformed"
    assert "tips must be a tuple" in bundle.failed[0][1]
    assert "discarded-service" not in bundle.services


def test_tips_are_read_after_activation(tmp_path: Path):
    class Dynamic(Plugin[PluginContext]):
        name = "dynamic"
        tips = ("Before activation.",)

        def activate(self, ctx: PluginContext) -> None:
            self.tips = (f"Workspace: {ctx.workspace.name}",)

    bundle = load_plugins(config(tmp_path), entry_points=(), builtins=(Dynamic,))

    assert bundle.tips == (f"Workspace: {tmp_path.name}",)
    assert bundle.failed == ()


def test_validated_tips_are_snapshots_not_reread_from_plugins(tmp_path: Path):
    from zettcode.engine.plugins.loader import Loader

    class Hint(Plugin[PluginContext]):
        name = "hint"
        tips = ("Validated hint.",)

    loader = Loader(config(tmp_path))
    hint = Hint()
    assert loader.accept(hint, origin=hint.name)
    hint.tips = None  # type: ignore[assignment]  # a later plugin may accidentally corrupt this instance

    assert loader.bundle().tips == ("Validated hint.",)
    assert loader.bundle().failed == ()


def test_tips_are_validated_after_the_loaders_activation_hook(tmp_path: Path):
    from zettcode.engine.plugins.loader import Loader

    class Hint(Plugin[PluginContext]):
        name = "hint"
        tips = ("Before the loader hook.",)

    class ChangingLoader(Loader):
        def activated(self, plugin, context):
            plugin.tips = ("After the loader hook.",)

    loader = ChangingLoader(config(tmp_path))
    assert loader.accept(Hint(), origin="hint")
    assert loader.bundle().tips == ("After the loader hook.",)


def test_a_tips_property_is_read_only_once_inside_failure_isolation(tmp_path: Path):
    class Hint(Plugin[PluginContext]):
        name = "hint"

        def __init__(self):
            self.reads = 0

        @property
        def tips(self):
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("must not be reread outside activation")
            return ("A checked hint.",)

    hint = Hint()
    bundle = load_plugins(config(tmp_path), entry_points=(), builtins=(hint,))
    assert hint.reads == 1
    assert bundle.tips == ("A checked hint.",)
    assert bundle.failed == ()
