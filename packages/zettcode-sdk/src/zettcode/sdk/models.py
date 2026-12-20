"""The models a config file holds: list them, add one, change one, remove one.

An editor that hosts ZettCode has to be able to set a model up before there is any client: a fresh machine has no
``~/.zettcode/config.toml``, and a client cannot be made without a model. These functions work on the file itself, so
they answer with no client, no provider, and no network — the terminal's ``/config`` edits the same file with the same
helpers, so a model added here reads there, and the other way round. ``available_models`` adds the models installed
plugins offer, without building a client or a session.

Nothing is believed until it is read back: the new file is parsed and every entry validated before the call returns,
and a write that would not parse is undone.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

from zettcode import config as _config
from zettcode.config_edit import add_model as insert_model
from zettcode.config_edit import file_entries, replace_model, write_text_atomically
from zettcode.paths import config_path

from .types import ModelInfo

__all__ = ["add_model", "available_models", "list_models", "remove_model", "update_model"]

#: How many distinct plugin provider configurations one process keeps. A shell, server or gateway asks often
#: (health, model lists, picture checks) and activation is not free.
_PLUGIN_CACHE_LIMIT = 16
#: Cached plugin providers and their failure sentences, keyed by everything activation can read.
_PLUGIN_CACHE: OrderedDict[tuple[object, ...], tuple[tuple[_config.ModelConfig, ...], tuple[str, ...]]] = OrderedDict()
_PLUGIN_CACHE_LOCK = threading.Lock()
#: Process-lifetime entry-point snapshot (source function, points), refreshed when a test swaps the function.
_ENTRY_POINTS: tuple[tuple[str, str], ...] | None = None
_ENTRY_POINTS_SOURCE: object | None = None
_ENTRY_POINTS_LOCK = threading.Lock()
#: Cleanup tasks scheduled when a provider bundle is read from inside a running event loop.
_CLOSE_TASKS: set[asyncio.Task[None]] = set()


def model_info(model: _config.ModelConfig, *, active: bool = False) -> ModelInfo:
    """Return one configured model as an SDK value; ``active`` is for a client to say, a file cannot."""
    return ModelInfo(
        name=model.shown_name,
        model=model.model,
        context_window=model.context_window,
        multimodal=model.multimodal,
        efforts=tuple(level.value for level in model.efforts),
        active=active,
        compact_percent=model.compact_percent,
        web_search=model.web_search,
        web_search_name=model.web_search_name,
        display_model=model.display_model,
        base_url=model.base_url,
        api=model.api.value,
        temperature=model.temperature,
        can_search=model.can_search,
        search_name=model.search_name,
        provider=model.provider,
        token_env=model.token_env,
        max_tokens=model.max_tokens,
    )


def _infos(models: tuple[_config.ModelConfig, ...]) -> tuple[ModelInfo, ...]:
    """Return the configured models as SDK values; none is marked active, which only a client knows."""
    return tuple(model_info(model) for model in models)


def _path(path: str | Path | None) -> Path:
    """Return the config file an edit goes to."""
    return config_path(path)


def _read_text(target: Path) -> str:
    """Return the file's text, or nothing when it does not exist yet."""
    return target.read_text(encoding="utf-8") if target.is_file() else ""


def _write(target: Path, before: str | None, text: str) -> tuple[_config.ModelConfig, ...]:
    """Write ``text``, read it back, and undo the write when what came back cannot be used."""
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomically(target, text)
    try:
        return _config.read_models(target)
    except ValueError:
        if before is None:
            target.unlink(missing_ok=True)
        else:
            write_text_atomically(target, before)
        raise


def list_models(path: str | Path | None = None) -> tuple[ModelInfo, ...]:
    """Return the models the config file lists, or nothing when it lists none.

    Raises:
        ValueError: The file does not parse, or an entry is not usable as one.
    """
    return _infos(_config.read_models(_path(path)))


def _path_stamp(path: Path) -> tuple[int, int] | None:
    """Return the modification stamp of a file, or ``None`` when it is not there."""
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _installed_points() -> tuple[tuple[str, str], ...]:
    """Return the installed plugin entry points once for the process; tests swapping the function get a fresh read."""
    global _ENTRY_POINTS, _ENTRY_POINTS_SOURCE
    from zettcode.engine.plugins import loader as plugin_loader

    source = plugin_loader.installed_entry_points
    with _ENTRY_POINTS_LOCK:
        if _ENTRY_POINTS is None or _ENTRY_POINTS_SOURCE is not source:
            _ENTRY_POINTS = tuple((point.name, point.value) for point in source())
            _ENTRY_POINTS_SOURCE = source
        return _ENTRY_POINTS


def _config_fingerprint(config: _config.ZettCodeConfig) -> tuple[tuple[str, str], ...]:
    """Return a hashable description of the config with model tokens left out."""
    parts: list[tuple[str, str]] = []
    for field in dataclasses.fields(config):
        if field.name == "models":
            models = tuple(
                tuple(
                    (model_field.name, repr(getattr(model, model_field.name)))
                    for model_field in dataclasses.fields(model)
                    if model_field.name != "token"
                )
                for model in config.models
            )
            parts.append((field.name, repr(models)))
        else:
            parts.append((field.name, repr(getattr(config, field.name))))
    return tuple(parts)


def _digest(value: object) -> str:
    """Return a cryptographic digest so a cache key never retains a secret it was built from."""
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()


def _plugin_cache_key(config: _config.ZettCodeConfig, target: Path) -> tuple[object, ...]:
    """Return what decides a plugin provider bundle: workspace, config, environment and plugin files."""
    from zettcode.engine.plugins import loader as plugin_loader

    plugin_files = tuple(
        (path.name, stamp)
        for path in plugin_loader.installed_files(config.plugins_dir)
        if (stamp := _path_stamp(path)) is not None
    )
    return (
        str(config.workspace.resolve()),
        str(target),
        _path_stamp(target),
        _digest(_config_fingerprint(config)),
        _digest(tuple(sorted(os.environ.items()))),
        _installed_points(),
        _path_stamp(config.plugins_file),
        plugin_files,
    )


def _close_done(task: asyncio.Task[None]) -> None:
    """Drop a cleanup task from the live set and consume its exception."""
    _CLOSE_TASKS.discard(task)
    if not task.cancelled():
        task.exception()


def _close_plugins(plugins: object) -> None:
    """Close a provider-discovery plugin bundle without failing a listing when cleanup does."""
    close = getattr(plugins, "aclose", None)
    if close is None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(close())
        except Exception:  # noqa: BLE001 - closing must not hide a model list
            pass
    else:
        task = asyncio.get_running_loop().create_task(close())
        _CLOSE_TASKS.add(task)
        task.add_done_callback(_close_done)


def _discover_plugin_models(
    config: _config.ZettCodeConfig,
) -> tuple[tuple[_config.ModelConfig, ...], tuple[str, ...]]:
    """Activate the same agent plugins a client does, collect their providers, and close them again."""
    from zettcode.engine.extensions.compaction import CompactionCounter
    from zettcode.engine.extensions.harness_switch import HarnessSwitch
    from zettcode.engine.permission import ShellPolicy
    from zettcode.engine.permission.sandbox import ShellSandbox
    from zettcode.engine.plugins import load_plugins
    from zettcode.engine.plugins.services import (
        COMPACTION_COUNTER,
        HARNESS,
        MODELS,
        PERSISTENCE,
        PLUGIN_CLI,
        POLICY,
        SESSION_STORE,
        USAGE_LEDGER,
    )
    from zettcode.engine.provided import entries
    from zettcode.engine.storage import SessionStore

    from .builtins import AGENT_PLUGINS

    policy = ShellPolicy.from_mode(
        config.shell_approval, config.workspace, ShellSandbox(config.workspace, network=config.shell_network)
    )
    persistence = SessionStore(config.store, config.workspace, move=False)
    shared: dict[str, object] = {
        POLICY: policy,
        HARNESS: HarnessSwitch(on=config.jit_harness),
        PERSISTENCE: persistence,
        SESSION_STORE: persistence,
        USAGE_LEDGER: persistence,
        MODELS: {},
        COMPACTION_COUNTER: CompactionCounter(),
        PLUGIN_CLI: {},
    }
    try:
        # No required list: a bundle that returned is closed even when a core plugin failed activation.
        plugins = load_plugins(config, builtins=AGENT_PLUGINS, shared=shared)
    except Exception as error:  # noqa: BLE001 - a broken installed plugin must not hide the configured models
        return (), (f"plugin loading failed: {error}",)
    try:
        failures = list(plugins.failures)
        provided_list: list[_config.ModelConfig] = []
        for provider in plugins.providers:
            try:
                provided_list.extend(dataclasses.replace(model, token="") for model in entries((provider,)))
            except ValueError as error:
                failures.append(f"provider {provider.name}: {error}")
        return tuple(provided_list), tuple(failures)
    finally:
        _close_plugins(plugins)


def available_models(
    workspace: str | Path | None = None, *, path: str | Path | None = None, failures: list[str] | None = None
) -> tuple[ModelInfo, ...]:
    """Return the models a client would offer: the file's first, then the ones installed plugins provide.

    A plugin-provided model is not stored in the file, so it is only found by loading the plugins the way a client
    does. The provider bundle is cached per workspace, configuration, environment, installed entry points, legacy
    switch file and single-file plugin folder, and is closed after reading, so repeated reads do not reactivate the
    plugin stack or touch the session store. A provider plugin that reads other files during activation keeps its
    cached result until the entry is evicted or the process restarts. Nothing here builds a client or opens a
    session. When ``failures`` is given, each plugin loading failure is appended to it.

    Args:
        workspace: Directory the provider plugins are activated for; ``None`` uses the current directory.
        path: Configuration file to read, or the default one.
        failures: Optional list that receives plugin loading failure sentences.

    Raises:
        ValueError: The file does not parse, an entry is not usable, or ``workspace`` is not a directory.
    """
    from zettcode.engine.provided import merged

    target = _path(path)
    config = _config.load_config(Path.cwd() if workspace is None else workspace, path=target, require_models=False)
    if not config.plugins_enabled:
        return _infos(tuple(config.models))
    key = _plugin_cache_key(config, target)
    with _PLUGIN_CACHE_LOCK:
        cached = _PLUGIN_CACHE.get(key)
        if cached is not None:
            _PLUGIN_CACHE.move_to_end(key)
    if cached is None:
        provided, plugin_failures = _discover_plugin_models(config)
        with _PLUGIN_CACHE_LOCK:
            _PLUGIN_CACHE[key] = (provided, plugin_failures)
            _PLUGIN_CACHE.move_to_end(key)
            while len(_PLUGIN_CACHE) > _PLUGIN_CACHE_LIMIT:
                _PLUGIN_CACHE.popitem(last=False)
    else:
        provided, plugin_failures = cached
    if failures is not None:
        failures.extend(plugin_failures)
    return _infos(merged(tuple(config.models), provided))


def add_model(entry: Mapping[str, object], *, path: str | Path | None = None) -> tuple[ModelInfo, ...]:
    """Add one model to the config file and return every model it now lists.

    The entry uses the file's own keys — ``model``, ``token``, and optionally ``display_model``, ``base_url``,
    ``anthropic``, ``responses_api``, ``multimodal``, ``web_search``, ``web_search_name``, ``context_window``,
    ``compact_percent``, ``reasoning_efforts``, ``system_prompt`` — and is validated by reading the file back before
    returning. The first model is written
    by hand (the file has no block to insert after); later ones go through the same editor the terminal's ``/config``
    uses, so the rest of the file, comments included, is left as it was.

    Raises:
        ValueError: The entry is not a usable model, or the file would not parse.
    """
    target = _path(path)
    # Unconditionally: `read_models` answers () for a file that is not there yet and refuses one that is not a
    # file, which is what a caller naming a directory has to hear rather than an IsADirectoryError from the write.
    _config.read_models(target)
    before = target.read_text(encoding="utf-8") if target.is_file() else None
    text = insert_model(before or "", entry, where=target)
    return _infos(_write(target, before, text))


def _find(models: tuple[_config.ModelConfig, ...], name: str) -> int:
    """Return the place of the model called ``name`` (its display name, or its id), as the runtime resolves it."""
    index = _config.model_index(models, name)
    if index is None:
        raise ValueError(f"No model called {name!r}; configured: {', '.join(model.shown_name for model in models)}")
    return index


def update_model(name: str, changes: Mapping[str, object], *, path: str | Path | None = None) -> tuple[ModelInfo, ...]:
    """Change the model called ``name``, leaving every key not named as it is, and return the new list.

    ``changes`` holds the file's keys. The token is kept unless a new one is given, so a window or a display name can
    be changed without repeating a secret. A key whose value is ``None`` is removed from the entry, which is how a
    temperature is cleared and how one protocol flag gives way to another without being left behind as ``false``.

    Raises:
        ValueError: No model is called ``name``, or the result is not usable.
    """
    target = _path(path)
    models = _config.read_models(target)
    index = _find(models, name)
    before = _read_text(target)
    # The file's own keys, not the model's: a token the environment supplied belongs to the configuration, and
    # writing it here would copy a secret into the file this dialog shows.
    entry = dict(file_entries(before, where=target)[index])
    for key, value in changes.items():
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value
    if changes.get("chat") is True and "defer_loading" not in changes:
        entry.pop("defer_loading", None)
    text = replace_model(before, index, entry, where=target)
    return _infos(_write(target, before, text))


def remove_model(name: str, *, path: str | Path | None = None) -> tuple[ModelInfo, ...]:
    """Remove the model called ``name`` and return the rest.

    Raises:
        ValueError: No model is called ``name``, or it is the last one: a configuration with no models is one no
            client can be made from, so another has to be added first.
    """
    from zettcode.config_edit import remove_model as drop_model

    target = _path(path)
    models = _config.read_models(target)
    index = _find(models, name)
    before = _read_text(target)
    text = drop_model(before, index, where=target)
    return _infos(_write(target, before, text))
