"""What a plugin context accepts, and what a refusal leaves behind."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.plugins import PluginContext
from zettcode.providers import ProvidedModel, Provider


def _context(tmp_path: Path, *models: ModelConfig) -> PluginContext:
    return PluginContext(
        ZettCodeConfig(
            workspace=tmp_path,
            store=tmp_path / "sessions",
            models=models or (ModelConfig(model="file", token="t"),),
            harness_dir=tmp_path / "harness",
        )
    )


def test_a_refused_host_leaves_no_model_name_claimed(tmp_path: Path):
    """A name that cannot be had refuses the whole host, and the names it would have used stay free."""
    context = _context(tmp_path, ModelConfig(model="file", token="t", display_model="Taken"))

    with pytest.raises(ValueError, match="already shown as 'Taken'"):
        context.register_provider(
            Provider(
                "acme",
                "Acme",
                base_url="https://a.example/v1",
                models=(ProvidedModel("a", display_model="Astra"), ProvidedModel("b", display_model="Taken")),
            )
        )

    context.register_provider(
        Provider(
            "other",
            "Other",
            base_url="https://o.example/v1",
            models=(ProvidedModel("x", display_model="Astra"),),
        )
    )

    assert [host.name for host in context.providers] == ["other"]


def test_one_host_cannot_offer_two_models_shown_by_one_name(tmp_path: Path):
    context = _context(tmp_path)

    with pytest.raises(ValueError, match="already shown as 'Same'"):
        context.register_provider(
            Provider(
                "acme",
                "Acme",
                base_url="https://a.example/v1",
                models=(ProvidedModel("a", display_model="Same"), ProvidedModel("b", display_model="Same")),
            )
        )

    # The name the refused host would have used is free, so a second host may still take it.
    context.register_provider(
        Provider(
            "other",
            "Other",
            base_url="https://o.example/v1",
            models=(ProvidedModel("x", display_model="Same"),),
        )
    )

    assert [host.name for host in context.providers] == ["other"]


def test_plugin_settings_describe_validate_apply_and_loader_collection(tmp_path: Path):
    """Loader exposes declared plugin settings schemas, and PluginSettings validates and notifies live hooks."""
    from zettcode.engine.plugins import Plugin, load_plugins

    observed: list[dict[str, object]] = []

    class SamplePlugin(Plugin[PluginContext]):
        name = "sample-cfg"

        def activate(self, ctx: PluginContext) -> None:
            ctx.settings.declare(enabled=True, limit=10, mode="fast", api_key="")
            ctx.settings.describe("limit", label="Limit", minimum=1, maximum=100, hint="Max items.")
            ctx.settings.describe("mode", label="Mode", choices=("fast", "accurate"))
            ctx.settings.describe("api_key", label="API key", secret=True)
            ctx.settings.validate(
                lambda vals: (
                    "fast mode needs limit <= 50" if vals["mode"] == "fast" and int(vals["limit"]) > 50 else None
                )
            )
            ctx.settings.on_change(lambda vals: observed.append(dict(vals)) or True)

    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="file", token="t"),),
        harness_dir=tmp_path / "harness",
        plugin_settings={"sample-cfg": {"limit": 25}},
    )
    bundle = load_plugins(config, entry_points=(), builtins=(SamplePlugin,))

    assert "sample-cfg" in bundle.plugin_settings
    schema = bundle.plugin_settings["sample-cfg"]
    assert schema.defaults() == {"enabled": True, "limit": 10, "mode": "fast", "api_key": ""}
    assert [spec.key for spec in schema.specs()] == ["enabled", "limit", "mode", "api_key"]
    assert schema.get("limit") == 25

    with pytest.raises(ValueError, match="at least 1"):
        schema.apply({"limit": 0})
    with pytest.raises(ValueError, match="fast mode needs limit <= 50"):
        schema.apply({"limit": 80, "mode": "fast"})

    assert schema.apply({"limit": 80, "mode": "accurate", "enabled": False}) is True
    assert observed[-1] == {"enabled": False, "limit": 80, "mode": "accurate", "api_key": ""}
    assert schema.get("limit") == 80 and schema.get("mode") == "accurate" and schema.get("enabled") is False


def test_plugin_settings_rejects_non_finite_out_of_bounds_default_and_callback_rollback():
    """Verify finite float enforcement on get(), default bounds check on describe(), safe check(), and atomic apply()."""
    from zettcode.engine.plugins.settings import PluginSettings

    bad_float = PluginSettings("demo", {"ratio": float("nan")})
    with pytest.raises(ValueError, match="finite number"):
        bad_float.declare(ratio=1.0)

    s = PluginSettings("demo")
    s.declare(count=0, pos="header")
    with pytest.raises(ValueError, match="default 0 must be at least 1"):
        s.describe("count", minimum=1)
    s.describe("pos", choices=("header", "status"), aliases={"statusline": "status"})
    assert s.specs()[1].canonical_choice("statusline") == "status"
    assert s.specs()[1].canonical_choice("STATUS") == "status"
    with pytest.raises(ValueError, match="collides with a declared choice"):
        s.describe("pos", choices=("header", "status"), aliases={"Header": "status"})

    # Non-ValueError exception in validator turns into an inline refusal string.
    s.validate(lambda _vals: (_ for _ in ()).throw(RuntimeError("boom")))
    assert s.check({"count": 0, "pos": "header"}) == "boom"

    # Failing on_change callback does not mutate stored _given values.
    s2 = PluginSettings("demo", {"count": 2})
    s2.declare(count=1)
    s2.on_change(lambda _vals: (_ for _ in ()).throw(RuntimeError("hook failed")))
    with pytest.raises(RuntimeError, match="hook failed"):
        s2.apply({"count": 5})
    assert s2.get("count") == 2


def test_generic_contribution_registry_merging_and_clash_rejection(tmp_path: Path):
    """ctx.contribute validates point/key, merges across plugins in order, and rejects clashes."""
    from zettcode.engine.plugins import Plugin, load_plugins
    from zettcode.session_mode import BotRole

    role = BotRole(name="worker", title="Worker", description="Runs tasks", system_prompt="Work.")

    class PluginA(Plugin[PluginContext]):
        name = "alpha"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.contribute("widgets", "clock", {"refresh": 1}) == {"refresh": 1}
            ctx.agent.contribute("widgets", "meter", {"refresh": 5})
            ctx.agent.register_bot_role(role)

    class PluginB(Plugin[PluginContext]):
        name = "beta"

        def activate(self, ctx: PluginContext) -> None:
            ctx.contribute("widgets", "status", {"refresh": 2})

    class PluginClash(Plugin[PluginContext]):
        name = "gamma"

        def activate(self, ctx: PluginContext) -> None:
            ctx.contribute("widgets", "clock", {"refresh": 99})

    class PluginSelfDup(Plugin[PluginContext]):
        name = "delta"

        def activate(self, ctx: PluginContext) -> None:
            ctx.contribute("panels", "one", 1)
            ctx.contribute("panels", "one", 2)

    class PluginBlank(Plugin[PluginContext]):
        name = "epsilon"

        def activate(self, ctx: PluginContext) -> None:
            ctx.contribute("   ", "k", 1)

    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="file", token="t"),),
        harness_dir=tmp_path / "harness",
    )
    bundle = load_plugins(
        config,
        entry_points=(),
        builtins=(PluginA, PluginB, PluginClash, PluginSelfDup, PluginBlank),
    )

    assert dict(bundle.contributions("widgets")) == {
        "clock": {"refresh": 1},
        "meter": {"refresh": 5},
        "status": {"refresh": 2},
    }
    assert list(bundle.contributions("widgets")) == ["clock", "meter", "status"]
    assert dict(bundle.contributions("bot_roles")) == {"worker": role}
    assert bundle.bot_roles == (role,)
    assert dict(bundle.contributions("unknown-point")) == {}

    failures = dict(bundle.failed)
    assert "contribution widgets:clock is already registered" in failures["gamma"]
    assert "Contribution already registered: panels:one" in failures["delta"]
    assert "Contribution point cannot be empty" in failures["epsilon"]


def test_declarative_plugin_warm_modules_and_engine_aggregation(tmp_path: Path):
    """Plugins declare warm_modules(config) and ZettCodeEngine aggregates them without WARM_MODULES_WHEN."""
    from zettcode.engine import core as core_module
    from zettcode.engine.dialogue.side import SideQuestions
    from zettcode.engine.extensions.compaction import OnDemandCompaction
    from zettcode.engine.extensions.context import ContextExtension
    from zettcode.engine.extensions.usage import UsageExtension
    from zettcode.engine.plugins import Plugin, load_plugins
    from zettcode.engine.plugins.services import COMPACTION, CONTEXT, SIDES, USAGE

    assert not hasattr(core_module, "WARM_MODULES_WHEN")

    class CorePlugin(Plugin[PluginContext]):
        name = "core-part"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.provide(COMPACTION, OnDemandCompaction(None))
            ctx.agent.provide(CONTEXT, ContextExtension())
            ctx.agent.provide(USAGE, UsageExtension())
            ctx.agent.provide(SIDES, SideQuestions())

        def warm_modules(self, config: ZettCodeConfig) -> tuple[str, ...]:
            return ("mod.required", "mod.shared")

    class OptionalPlugin(Plugin[PluginContext]):
        name = "opt-part"

        def warm_modules(self, config: ZettCodeConfig) -> tuple[str, ...]:
            return ("mod.shared", "mod.optional") if config.mcp_enabled else ()

    ws = tmp_path / "ws"
    ws.mkdir()
    config = ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="gpt-5", token="t"),),
        mcp_enabled=True,
    )
    runtime = core_module.ZettCodeEngine.preview(
        config,
        load=lambda cfg, shared: load_plugins(
            cfg,
            entry_points=(),
            builtins=(OptionalPlugin, CorePlugin),
            shared=shared,
            required=("core-part",),
        ),
    )
    warm = runtime.warm_modules()
    # Required plugin modules precede optional ones, and duplicates are removed preserving order.
    assert warm[-3:] == ("mod.required", "mod.shared", "mod.optional")

    config_off = ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="gpt-5", token="t"),),
        mcp_enabled=False,
    )
    runtime_off = core_module.ZettCodeEngine.preview(
        config_off,
        load=lambda cfg, shared: load_plugins(
            cfg,
            entry_points=(),
            builtins=(OptionalPlugin, CorePlugin),
            shared=shared,
            required=("core-part",),
        ),
    )
    assert runtime_off.warm_modules()[-2:] == ("mod.required", "mod.shared")


def test_plugin_settings_table_declaration_and_settings_schema(tmp_path: Path):
    """Plugins can declare an explicit [table] and expose structured SettingDescriptor schema on Plugins."""
    from zettcode.engine.plugins import Plugin, PluginSetting, SettingDescriptor, load_plugins

    class CustomTablePlugin(Plugin[PluginContext]):
        name = "custom-tbl"
        description = "Plugin with custom table settings"
        setting = PluginSetting("mcp_enabled", "mcp", "enabled", summary="Enable MCP")

        def activate(self, ctx: PluginContext) -> None:
            ctx.settings.declare(table="custom", retries=3, ratio=0.5)
            ctx.settings.describe("retries", label="Retries", hint="Retry attempts", minimum=0)
            ctx.settings.declare(quiet=False)

    class SwitchOnlyPlugin(Plugin[PluginContext]):
        name = "switch-only"
        description = "Toggleable feature"
        setting = PluginSetting("skills_enabled", "skills")

    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="file", token="t"),),
        harness_dir=tmp_path / "harness",
    )
    bundle = load_plugins(config, entry_points=(), builtins=(CustomTablePlugin, SwitchOnlyPlugin))

    schema = bundle.settings_schema
    by_pair = {(item.table, item.key): item for item in schema}

    assert by_pair[("custom", "retries")] == SettingDescriptor(
        plugin="custom-tbl",
        table="custom",
        key="retries",
        default=3,
        summary="Retry attempts",
        value_type="int",
        label="Retries",
        minimum=0,
    )
    assert by_pair[("custom", "ratio")].value_type == "float"
    assert by_pair[("plugins.custom-tbl", "quiet")].value_type == "bool"
    assert by_pair[("mcp", "enabled")].summary == "Enable MCP"
    assert by_pair[("mcp", "enabled")].value_type == "bool"
    assert by_pair[("skills", "enabled")].summary == "Toggleable feature"

    # Blank table names are rejected.
    with pytest.raises(ValueError, match="Config table name"):
        _context(tmp_path).settings.declare(table="   ", flag=True)


def test_register_extension_child_shared_metadata_and_tagging(tmp_path: Path):
    """register_extension / register_extension_factory attach declarative child_shared policies."""
    from zett_agent.extensions.base import AgentExtension

    from zettcode.engine.plugins import AgentBuild, Plugin, child_shared_policy, load_plugins

    class ExtA(AgentExtension):
        name = "ExtA"

    class ExtB(AgentExtension):
        name = "ExtB"

    class ExtC(AgentExtension):
        name = "ExtC"

    predicate = lambda cfg: cfg.subagent_messaging  # noqa: E731

    class Sample(Plugin[PluginContext]):
        name = "sample-ext"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_extension(ExtA())  # defaults to True
            ctx.agent.register_extension(ExtB(), child_shared=False)
            ctx.agent.register_extension_factory("ExtC", lambda _build: ExtC(), child_shared=predicate)

    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="file", token="t"),),
        harness_dir=tmp_path / "harness",
    )
    bundle = load_plugins(config, entry_points=(), builtins=(Sample,))
    built = {ext.name: ext for ext in bundle.agent_extensions(AgentBuild(model=object()))}  # type: ignore[arg-type]

    assert child_shared_policy(built["ExtA"]) is True
    assert child_shared_policy(built["ExtB"]) is False
    assert child_shared_policy(built["ExtC"]) is predicate
