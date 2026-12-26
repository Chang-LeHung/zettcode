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
