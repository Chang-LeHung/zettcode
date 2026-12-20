"""Setting models up from code: the config file's `[[models]]` entries, with no client needed."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from zettcode import config
from zettcode.sdk import add_model, list_models, remove_model, update_model
from zettcode.sdk.models import add_model as add
from zettcode.sdk.models import available_models


def _install_demo_provider(monkeypatch):
    from importlib.metadata import EntryPoint
    from types import ModuleType

    from zettcode.engine.plugins import loader
    from zettcode.plugin_api import Plugin, PluginContext, ProvidedModel, Provider

    class DemoPlugin(Plugin[PluginContext]):
        name = "demo-provider"
        # Reads a core plugin's output, as a provider that depends on runtime capabilities does.
        deps = ("capabilities",)

        def activate(self, ctx):
            ctx.agent.register_provider(
                Provider(
                    "demo",
                    "Demo",
                    api="chat",
                    base_url="https://demo.invalid/v1",
                    token_env="DEMO_KEY",
                    models=(
                        ProvidedModel(
                            "demo-model",
                            display_model="Demo Model",
                            context_window=64_000,
                            reasoning_efforts=("low", "medium", "high"),
                        ),
                    ),
                )
            )

    module = ModuleType("test_demo_provider_plugin")
    module.plugin = DemoPlugin
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        loader,
        "installed_entry_points",
        lambda *, terminal=False: (EntryPoint("demo-provider", "test_demo_provider_plugin:plugin", "zettcode.plugin"),),
    )


def config_file(tmp_path: Path) -> Path:
    return tmp_path / "config.toml"


def test_a_machine_with_no_config_lists_no_models_and_nothing_is_created(tmp_path: Path):
    path = config_file(tmp_path)

    assert list_models(path) == ()
    assert not path.exists()


def test_the_first_model_is_written_into_a_file_that_did_not_exist(tmp_path: Path):
    path = config_file(tmp_path)

    models = add({"model": "gpt-5", "token": "sk-1", "display_model": "Fast"}, path=path)

    assert [(model.name, model.model) for model in models] == [("Fast", "gpt-5")]
    assert models[0].active is False, "only a client knows which model is in use"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("[[models]]") and 'model = "gpt-5"' in text and 'token = "sk-1"' in text
    assert config.read_models(path)[0].shown_name == "Fast"


def test_a_second_model_is_added_after_the_last_and_the_rest_of_the_file_is_kept(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('# my models\n[[models]]\nmodel = "a"\ntoken = "t"\n\n[ui]\npet = "penguin"\n', encoding="utf-8")

    models = add({"model": "b", "token": "t2"}, path=path)

    text = path.read_text(encoding="utf-8")
    assert [model.model for model in models] == ["a", "b"]
    assert text.startswith("# my models") and '[ui]\npet = "penguin"' in text
    assert text.index('model = "b"') < text.index("[ui]")


def test_an_entry_that_is_not_a_usable_model_writes_nothing(tmp_path: Path):
    path = config_file(tmp_path)

    with pytest.raises(ValueError):
        add({"model": "", "token": "t"}, path=path)

    assert not path.exists(), "a refused write leaves no half-made file"


def test_an_entry_that_is_not_a_usable_model_leaves_the_existing_file_as_it_was(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\n', encoding="utf-8")
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        add({"model": "", "token": "t"}, path=path)  # no model id

    assert path.read_text(encoding="utf-8") == before


def test_adding_to_a_path_that_is_not_a_file_is_refused_not_written_into(tmp_path: Path):
    """The server's first `POST /models` is one of these: a directory there must answer, not raise IsADirectoryError."""
    folder = tmp_path / "config.toml"
    folder.mkdir()

    with pytest.raises(ValueError, match="is not a file"):
        add({"model": "gpt-5", "token": "sk-1"}, path=folder)

    assert folder.is_dir(), "nothing was written where the reader's path is"


def test_updating_a_model_keeps_every_key_it_did_not_name_and_the_token(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text(
        '[[models]]\nmodel = "a"\ntoken = "secret"\ndisplay_model = "A"\ncontext_window = 100000\n', encoding="utf-8"
    )

    models = update_model("A", {"context_window": 200000, "multimodal": True}, path=path)

    assert models[0].context_window == 200_000 and models[0].multimodal is True
    text = path.read_text(encoding="utf-8")
    assert 'token = "secret"' in text and 'display_model = "A"' in text


def test_updating_a_model_never_writes_the_token_the_environment_supplied(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-secret")
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\n', encoding="utf-8")

    models = update_model("a", {"context_window": 100000}, path=path)

    assert models[0].context_window == 100_000
    text = path.read_text(encoding="utf-8")
    assert "token" not in text and "sk-env-secret" not in text, "a secret from the environment is not the file's"


def test_a_model_with_only_an_id_is_a_model_and_its_token_is_not_written(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    path = config_file(tmp_path)

    models = add({"model": "llama3", "base_url": "http://localhost:11434/v1", "chat": True}, path=path)

    assert [model.model for model in models] == ["llama3"]
    text = path.read_text(encoding="utf-8")
    assert "token" not in text and "chat = true" in text


def test_chat_and_temperature_are_written_and_read_back(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\n', encoding="utf-8")

    update_model("a", {"chat": True, "temperature": 0.2}, path=path)

    text = path.read_text(encoding="utf-8")
    assert "chat = true" in text and "temperature = 0.2" in text
    read = config.read_models(path)[0]
    assert read.chat is True and read.temperature == 0.2


def test_a_key_changed_to_none_is_taken_out_of_the_entry(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text(
        '[[models]]\nmodel = "a"\ntoken = "secret"\nanthropic = true\ntemperature = 0.5\ndefer_loading = true\n',
        encoding="utf-8",
    )

    update_model("a", {"anthropic": None, "temperature": None, "chat": True}, path=path)

    text = path.read_text(encoding="utf-8")
    assert "anthropic" not in text and "temperature" not in text, "removed, not left as false"
    assert "defer_loading" not in text, "switching to Chat clears dependent settings"
    assert 'token = "secret"' in text and "chat = true" in text
    assert config.read_models(path)[0].api == "chat"


def test_a_temperature_of_zero_is_kept_and_is_not_the_same_as_none(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\n', encoding="utf-8")

    update_model("a", {"temperature": 0}, path=path)

    assert config.read_models(path)[0].temperature == 0.0


def test_a_model_can_be_named_by_its_id_when_it_has_a_display_name(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "gpt-5"\ntoken = "t"\ndisplay_model = "Fast"\n', encoding="utf-8")

    assert update_model("gpt-5", {"display_model": "Quick"}, path=path)[0].name == "Quick"


def test_updating_something_that_is_not_configured_says_what_is(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="No model called 'nope'.*a"):
        update_model("nope", {"multimodal": True}, path=path)
    with pytest.raises(ValueError, match="No model called 'nope'.*a"):
        remove_model("nope", path=path)


def test_removing_a_model_keeps_the_others_and_the_last_one_cannot_go(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\n\n[[models]]\nmodel = "b"\ntoken = "t"\n', encoding="utf-8")

    left = remove_model("a", path=path)

    assert [model.model for model in left] == ["b"]
    with pytest.raises(ValueError, match="only model"):
        remove_model("b", path=path)
    assert "b" in path.read_text(encoding="utf-8")


def test_a_file_that_does_not_parse_is_reported_and_untouched(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text("[[models]\nmodel = ", encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid config"):
        add_model({"model": "a", "token": "t"}, path=path)
    assert path.read_text(encoding="utf-8") == "[[models]\nmodel = "


def test_a_second_model_shown_by_a_name_already_taken_is_refused_and_nothing_is_written(tmp_path: Path):
    path = config_file(tmp_path)
    add({"model": "a", "token": "t"}, path=path)
    add({"model": "b", "token": "t"}, path=path)
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="share one name"):
        add({"model": "c", "token": "t", "display_model": "a"}, path=path)
    assert path.read_text(encoding="utf-8") == before, "the file was put back"

    # The same through an edit: a display name already another entry's is a name two models answer to.
    with pytest.raises(ValueError, match="share one name"):
        update_model("a", {"display_model": "b"}, path=path)
    assert path.read_text(encoding="utf-8") == before


def test_a_name_is_found_by_its_display_name_before_an_entries_id(tmp_path: Path):
    path = config_file(tmp_path)
    add({"model": "a", "token": "t", "display_model": "b"}, path=path)
    add({"model": "b", "token": "t", "display_model": "c"}, path=path)

    models = update_model("b", {"temperature": 0.2}, path=path)

    assert models[0].temperature == 0.2 and models[1].temperature is None, "the display name won over the id"


def test_a_missing_token_falls_back_to_the_environment_like_the_configuration_does(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    path = config_file(tmp_path)

    # The file's entry may leave the token out; the configuration resolves it from the environment.
    models = add({"model": "a"}, path=path)

    assert models[0].model == "a" and config.read_models(path)[0].token == "sk-env"


# -- how long one reply may be --------------------------------------------------------------------


def test_every_model_gets_the_default_output_budget_without_saying_so(tmp_path: Path):
    path = config_file(tmp_path)

    add({"model": "a", "token": "t"}, path=path)

    assert config.read_models(path)[0].max_tokens == config.DEFAULT_MAX_TOKENS == 64_000


def test_a_budget_in_the_file_is_read_and_written_back(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\nmax_tokens = 32000\n', encoding="utf-8")

    assert config.read_models(path)[0].max_tokens == 32_000

    models = update_model("a", {"max_tokens": 64_000}, path=path)

    assert models[0].max_tokens == 64_000
    assert "max_tokens = 64000" in path.read_text(encoding="utf-8")


def test_a_budget_of_zero_means_the_endpoints_own_and_is_not_the_default(tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "a"\ntoken = "t"\nmax_tokens = 0\n', encoding="utf-8")

    assert config.read_models(path)[0].max_tokens == 0


@pytest.mark.parametrize("bad", ["-1", '"20000"', "true"])
def test_a_budget_that_is_not_a_number_of_tokens_is_refused(bad, tmp_path: Path):
    path = config_file(tmp_path)
    path.write_text(f'[[models]]\nmodel = "a"\ntoken = "t"\nmax_tokens = {bad}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="max_tokens"):
        config.read_models(path)


# -- models plugins offer, without building a client ------------------------------------------------


def test_available_models_appends_plugin_providers_after_the_files_entries(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "file-model"\ntoken = "t"\ndisplay_model = "File Model"\n', encoding="utf-8")

    found = available_models(tmp_path, path=path)

    assert [(model.name, model.model, model.provider) for model in found] == [
        ("File Model", "file-model", None),
        ("Demo Model", "demo-model", "demo"),
    ]
    assert found[1].efforts == ("low", "medium", "high")


def test_available_models_is_empty_when_neither_the_file_nor_a_plugin_offers_one(tmp_path: Path):
    assert available_models(tmp_path, path=config_file(tmp_path)) == ()


def test_available_models_honours_a_disabled_plugin(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    path = config_file(tmp_path)
    path.write_text('[plugins]\ndisable = ["demo-provider"]\n', encoding="utf-8")

    assert available_models(tmp_path, path=path) == ()


def test_available_models_lists_nothing_when_plugins_are_disabled_globally(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    path = config_file(tmp_path)
    path.write_text("[plugins]\nenabled = false\n", encoding="utf-8")

    assert available_models(tmp_path, path=path) == ()


def test_available_models_reports_a_plugin_activation_failure(tmp_path: Path, monkeypatch):
    from importlib.metadata import EntryPoint
    from types import ModuleType

    from zettcode.engine.plugins import loader
    from zettcode.plugin_api import Plugin, PluginContext

    class BrokenPlugin(Plugin[PluginContext]):
        name = "broken-provider"

        def activate(self, ctx):
            raise RuntimeError("provider activation failed")

    module = ModuleType("test_broken_provider_plugin")
    module.plugin = BrokenPlugin
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        loader,
        "installed_entry_points",
        lambda *, terminal=False: (
            EntryPoint("broken-provider", "test_broken_provider_plugin:plugin", "zettcode.plugin"),
        ),
    )
    failures: list[str] = []

    assert available_models(tmp_path, path=config_file(tmp_path), failures=failures) == ()
    assert any("broken-provider" in failure and "provider activation failed" in failure for failure in failures)


def test_available_models_caches_activation_and_closes_the_provider_bundle(tmp_path: Path, monkeypatch):
    from importlib.metadata import EntryPoint
    from types import ModuleType

    from zettcode.engine.plugins import loader
    from zettcode.plugin_api import Plugin, PluginContext, ProvidedModel, Provider

    activations: list[str] = []
    closed: list[str] = []

    class CountingPlugin(Plugin[PluginContext]):
        name = "counting-provider"

        def activate(self, ctx):
            activations.append(self.name)
            ctx.agent.register_provider(
                Provider(
                    "counting",
                    "Counting",
                    api="chat",
                    base_url="https://counting.invalid/v1",
                    models=(ProvidedModel("counting-model", display_model="Counting Model"),),
                )
            )

        async def aclose(self):
            closed.append(self.name)

    module = ModuleType("test_counting_provider_plugin")
    module.plugin = CountingPlugin
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        loader,
        "installed_entry_points",
        lambda *, terminal=False: (
            EntryPoint("counting-provider", "test_counting_provider_plugin:plugin", "zettcode.plugin"),
        ),
    )
    path = config_file(tmp_path)

    first = available_models(tmp_path, path=path)
    second = available_models(tmp_path, path=path)

    assert [(model.name, model.model) for model in first] == [("Counting Model", "counting-model")]
    assert [(model.name, model.model) for model in second] == [("Counting Model", "counting-model")]
    assert activations == ["counting-provider"], "the second read reuses the cached provider bundle"
    assert closed == ["counting-provider"], "the bundle is closed after its providers are collected"


def test_available_models_reports_a_provider_conversion_failure(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    from zettcode.engine import provided as provided_module

    def fail(_providers):
        raise ValueError("conversion failed")

    monkeypatch.setattr(provided_module, "entries", fail)
    failures: list[str] = []

    assert available_models(tmp_path, path=config_file(tmp_path), failures=failures) == ()
    assert any("provider demo: conversion failed" in failure for failure in failures)


def test_available_models_refreshes_when_the_legacy_switch_file_changes(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    from zettcode.paths import DEFAULT_PLUGINS_FILE

    plugins_file = DEFAULT_PLUGINS_FILE
    plugins_file.parent.mkdir(parents=True, exist_ok=True)
    before = plugins_file.read_bytes() if plugins_file.exists() else None
    path = config_file(tmp_path)
    try:
        plugins_file.write_text('{"disabled": ["demo-provider"]}', encoding="utf-8")
        assert available_models(tmp_path, path=path) == ()
        plugins_file.write_text('{"disabled": []}', encoding="utf-8")
        found = available_models(tmp_path, path=path)
        assert [(model.name, model.model) for model in found] == [("Demo Model", "demo-model")]
    finally:
        if before is None:
            plugins_file.unlink(missing_ok=True)
        else:
            plugins_file.write_bytes(before)


def test_available_models_refreshes_when_a_single_file_plugin_changes(tmp_path: Path, monkeypatch):
    folder = tmp_path / "file-plugins"
    folder.mkdir()
    monkeypatch.setenv("ZETTCODE_PLUGINS_DIR", str(folder))
    path = config_file(tmp_path)
    plugin_text = """from zettcode.plugin_api import Plugin, PluginContext, ProvidedModel, Provider
class FileProvider(Plugin[PluginContext]):
    name = "file-provider"
    def activate(self, ctx):
        ctx.agent.register_provider(Provider(
            "filehost", "File Host", api="chat", base_url="https://file.invalid/v1",
            models=(ProvidedModel("file-model", display_model="File Model"),),
        ))
"""
    target = folder / "file_provider.py"
    assert available_models(tmp_path, path=path) == ()

    target.write_text(plugin_text, encoding="utf-8")
    first = available_models(tmp_path, path=path)
    assert [(model.name, model.model, model.provider) for model in first] == [("File Model", "file-model", "filehost")]

    target.write_text(plugin_text.replace("File Model", "File Model Two"), encoding="utf-8")
    second = available_models(tmp_path, path=path)
    assert [(model.name, model.model) for model in second] == [("File Model Two", "file-model")]


async def test_available_models_closes_the_plugin_bundle_on_a_running_loop(tmp_path: Path, monkeypatch):
    from importlib.metadata import EntryPoint
    from types import ModuleType

    from zettcode.engine.plugins import loader
    from zettcode.plugin_api import Plugin, PluginContext, ProvidedModel, Provider

    closed = asyncio.Event()

    class AsyncClosePlugin(Plugin[PluginContext]):
        name = "async-close-provider"

        def activate(self, ctx):
            ctx.agent.register_provider(
                Provider(
                    "async-close",
                    "Async Close",
                    api="chat",
                    base_url="https://async-close.invalid/v1",
                    models=(ProvidedModel("async-close-model", display_model="Async Close Model"),),
                )
            )

        async def aclose(self):
            await asyncio.sleep(0)
            closed.set()

    module = ModuleType("test_async_close_provider_plugin")
    module.plugin = AsyncClosePlugin
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        loader,
        "installed_entry_points",
        lambda *, terminal=False: (
            EntryPoint("async-close-provider", "test_async_close_provider_plugin:plugin", "zettcode.plugin"),
        ),
    )

    found = available_models(tmp_path, path=config_file(tmp_path))

    assert [(model.name, model.model) for model in found] == [("Async Close Model", "async-close-model")]
    await asyncio.wait_for(closed.wait(), 2)


def test_available_models_keeps_config_tokens_out_of_cache_keys(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    from zettcode.sdk import models as models_module

    path = config_file(tmp_path)
    path.write_text('[[models]]\nmodel = "file-model"\ntoken = "sk-config-secret"\n', encoding="utf-8")

    found = available_models(tmp_path, path=path)

    assert [model.model for model in found] == ["file-model", "demo-model"]
    assert "sk-config-secret" not in repr(list(models_module._PLUGIN_CACHE.keys()))


def test_available_models_keeps_environment_and_plugin_setting_secrets_out_of_cache_keys(tmp_path: Path, monkeypatch):
    _install_demo_provider(monkeypatch)
    from zettcode.sdk import models as models_module

    monkeypatch.setenv("DEMO_KEY", "sk-env-secret")
    path = config_file(tmp_path)
    path.write_text('[plugins.demo-provider]\nsecret = "sk-plugin-secret"\n', encoding="utf-8")

    found = available_models(tmp_path, path=path)

    assert [model.model for model in found] == ["demo-model"]
    keys = repr(list(models_module._PLUGIN_CACHE.keys()))
    values = repr(list(models_module._PLUGIN_CACHE.values()))
    assert "sk-env-secret" not in keys and "sk-plugin-secret" not in keys
    assert "sk-env-secret" not in values and "sk-plugin-secret" not in values


def test_available_models_scans_entry_points_once_per_process(tmp_path: Path, monkeypatch):
    from zettcode.engine.plugins import loader
    from zettcode.sdk import models as models_module

    original = loader.installed_entry_points
    calls: list[int] = []

    def counted(*, terminal=False):
        calls.append(1)
        return original(terminal=terminal)

    monkeypatch.setattr(loader, "installed_entry_points", counted)
    path = config_file(tmp_path)

    assert available_models(tmp_path, path=path) == ()
    after_first = len(calls)
    assert available_models(tmp_path, path=path) == ()
    assert len(calls) == after_first, "a cache hit does not rescan entry points"

    models_module._PLUGIN_CACHE.clear()
    assert available_models(tmp_path, path=path) == ()
    assert len(calls) == after_first + 1, "only the loader reads entry points on a miss"


def test_available_models_caches_again_after_a_token_only_env_change(tmp_path: Path, monkeypatch):
    from importlib.metadata import EntryPoint
    from types import ModuleType

    from zettcode.engine.plugins import loader
    from zettcode.plugin_api import Plugin, PluginContext, ProvidedModel, Provider

    activations: list[str] = []

    class TokenPlugin(Plugin[PluginContext]):
        name = "token-provider"

        def activate(self, ctx):
            activations.append(self.name)
            ctx.agent.register_provider(
                Provider(
                    "tokenhost",
                    "Token Host",
                    api="chat",
                    base_url="https://token.invalid/v1",
                    token_env="DEMO_TOKEN",
                    models=(ProvidedModel("token-model", display_model="Token Model"),),
                )
            )

    module = ModuleType("test_token_provider_plugin")
    module.plugin = TokenPlugin
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(
        loader,
        "installed_entry_points",
        lambda *, terminal=False: (
            EntryPoint("token-provider", "test_token_provider_plugin:plugin", "zettcode.plugin"),
        ),
    )
    path = config_file(tmp_path)

    monkeypatch.setenv("DEMO_TOKEN", "sk-one")
    assert available_models(tmp_path, path=path)[0].model == "token-model"
    assert available_models(tmp_path, path=path)[0].model == "token-model"
    assert activations == ["token-provider"]

    monkeypatch.setenv("DEMO_TOKEN", "sk-two")
    assert available_models(tmp_path, path=path)[0].model == "token-model"
    assert available_models(tmp_path, path=path)[0].model == "token-model"
    assert activations == ["token-provider", "token-provider"]
