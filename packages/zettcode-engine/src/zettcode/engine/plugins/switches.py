"""Which plugins load, and which the next start leaves out.

Every plugin has a row, and there is one rule for what a switch does:

* A plugin that declares a setting (:attr:`~zettcode.engine.plugins.plugin.Plugin.setting`) is switched by that key of
  the configuration, such as ``[skills] enabled``: the key decides whether it does its work, and is what a switch
  writes. A ``[plugins] disable`` line naming it, or ``[plugins] enabled = false``, holds it back before its class is
  imported, so its row is off then; turning it on also clears the line.
* Any other plugin is switched by `[plugins] disable` in the configuration file (an older file of names beside the
  session store is still read and merged). One that says it is off by default
  (:meth:`~zettcode.engine.plugins.plugin.Plugin.default_enabled`) is the other way round: it stays off until
  `[plugins] enable` names it, and that is the line a switch turning one on writes.
* A plugin the program cannot run without (what the loader's caller passed as ``required``) is never left out by a
  ``disable`` line or the global switch, so its row has no switch of that kind; one that declares a setting is still
  switched by it.

The terminal's ``/plugins`` page, the server's panel and the SDK all come through this module, so they cannot disagree
about which names exist, which may be switched, or where the answer is kept.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.config import read_disabled_plugins
from zettcode.config_edit import ConfigEditError, set_boolean, set_string_list, write_text_atomically
from zettcode.paths import config_path

from . import loader

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Iterable, Iterator, Mapping
    from contextlib import AbstractContextManager
    from importlib.metadata import EntryPoint

    from zettcode.config import ZettCodeConfig

    from .plugin import Plugins, PluginSetting


@dataclass(frozen=True, slots=True)
class PluginEntry:
    """One plugin as a list of them shows it: what it is, where it came from, and whether the next start loads it.

    Attributes:
        name: What the plugin calls itself.
        origin: The entry-point name (or file stem) it is published under. This is the name a switch is written with,
            because it is the one the loader matches.
        required: Whether the program cannot run without it, so no ``disable`` line or global switch reaches it (its row has a switch only if it declares a setting).
        enabled: Whether the next start does its work.
        failure: Why it could not load in this process, or ``""`` when it did.
        setting: The configuration key that decides the plugin (``"skills.enabled"``); empty for one that
            ``[plugins] disable`` holds.
        switchable: Whether there is anything a reader can do about it *here*. A required plugin has no switch, and
            neither has one whose switch belongs to a line the reader wrote; a list draws those rows without one, and
            says why in ``why``.
        why: Why it cannot be switched, when it cannot; empty otherwise.
        note: What else a list should say about the row — a plugin that lost its name to one loaded before it has no
            switch and is not a failure, and this says so.
        description: What the plugin adds, in one line. It is derived, not stored: the plugin's own
            :attr:`~zettcode.engine.plugins.plugin.Plugin.description` once it has loaded, and otherwise the summary
            its distribution declares — which is a sentence about the distribution the row's second column names,
            not about one plugin inside it. Empty when neither says anything.
    """

    name: str
    origin: str
    required: bool = False
    enabled: bool = True
    failure: str = ""
    setting: str = ""
    switchable: bool = True
    why: str = ""
    note: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class SwitchState:
    """What writing an installed plugin's switch needs, for a caller that did not build the whole settings object."""

    plugins_file: Path
    plugins_enabled: bool = True
    disabled_plugins: tuple[str, ...] = ()
    enabled_plugins: tuple[str, ...] = ()


def off_names(config: ZettCodeConfig) -> tuple[str, ...]:
    """Return every name the next start will leave out, sorted: the configuration's own and the legacy switch file's."""
    return tuple(sorted(set(config.disabled_plugins) | set(read_disabled_plugins(config.plugins_file))))


def catalog(
    config: ZettCodeConfig,
    bundle: Plugins,
    *,
    entry_points: Iterable[EntryPoint] | None = None,
) -> tuple[PluginEntry, ...]:
    """Return every plugin a list can show, in the order it shows them.

    A plugin is a row whether it loaded, is switched off, is off by default, or failed: that is the one rule, and it
    is what keeps a plugin the reader cannot see from being a plugin the reader cannot switch. The rows are the
    plugins that loaded (in load order), then the ones the next start leaves out, then a plugin that lost its name to
    one loaded before it (a note, no switch), then the ones that could not load, each with the reason.

    Args:
        config: Settings the switches are read from.
        bundle: What the loader produced, whose ``required`` says which rows have no switch.
        entry_points: The installed entry points; ``None`` reads the ones this environment has, so a test can pass
            its own instead of installing a distribution.
    """
    required = set(bundle.required)
    off = set(off_names(config))
    # The two lists a reader wrote, and the plugins the loader left out only because they ask to be: a row is on when
    # it was named, or when nothing holds it back and it wants to be on.
    turned_on = set(config.enabled_plugins)
    by_default = set(bundle.default_off)
    rows: list[PluginEntry] = []
    for plugin in bundle.plugins:
        origin = plugin.origin or plugin.name
        rows.append(
            _row(
                plugin.name,
                origin,
                config,
                required=origin in required or plugin.name in required,
                off=off,
                turned_on=turned_on,
                by_default=by_default,
                setting=plugin.setting,
                description=plugin.description,
            )
        )
    points = tuple(entry_points) if entry_points is not None else loader.installed_entry_points(terminal=True)
    seen = {entry.origin for entry in rows} | {origin for origin, _why in bundle.failed}
    for point in points:
        if point.name in seen:
            continue
        # This one never loaded, so there is no object to ask: its distribution's summary is what it has to say. The
        # metadata is read here and not for every entry point, because a row that loaded speaks for itself.
        seen.add(point.name)
        rows.append(
            _row(
                point.name,
                point.name,
                config,
                required=point.name in required,
                off=off,
                turned_on=turned_on,
                by_default=by_default,
                description=_summary(point),
            )
        )
    # A single-file plugin that is switched off is not in the bundle (the loader never imported it), so the folder is
    # what says it exists: it stays on the page, off, where it can be switched back on.
    for path in loader.installed_files(config.plugins_dir):
        if path.stem not in seen:
            seen.add(path.stem)
            rows.append(_row(path.stem, path.stem, config, off=off, turned_on=turned_on, by_default=by_default))
    # A file can load some of its classes and fail others: every reason belongs on each of the file's rows (one per class
    # that loaded), not on a row named after the class, which no switch could ever write.
    reasons: dict[str, list[str]] = {}
    for origin, why in bundle.failed:
        reasons.setdefault(origin, []).append(why)
    shown = {entry.origin for entry in rows}
    by_name = {point.name: point for point in points}
    failed: list[PluginEntry] = []
    for origin, whys in reasons.items():
        joined = "; ".join(whys)
        if origin in shown:
            # Every row this origin has (a file may load several classes), so none reads as fine.
            rows = [replace(entry, failure=joined) if entry.origin == origin else entry for entry in rows]
            continue
        failed.append(
            replace(
                _row(
                    origin,
                    origin,
                    config,
                    required=origin in required,
                    off=off,
                    turned_on=turned_on,
                    by_default=by_default,
                    # A row that failed has no object either: the summary of the point it came from is all there is.
                    description=_summary(by_name[origin]) if origin in by_name else "",
                ),
                failure=joined,
            )
        )
    lost = [PluginEntry(name, name, enabled=False, switchable=False, note=note) for name, note in bundle.taken]
    return tuple([*rows, *lost, *failed])


def _row(
    name: str,
    origin: str,
    config: ZettCodeConfig,
    *,
    off: set[str],
    turned_on: set[str] | frozenset[str] = frozenset(),
    by_default: set[str] | frozenset[str] = frozenset(),
    required: bool = False,
    setting: PluginSetting | None = None,
    description: str = "",
) -> PluginEntry:
    """Return one plugin's row: whether the next start loads it, and whether its switch can move.

    A plugin with a setting is on when the configuration says so and nothing holds it back (a ``disable`` line, or
    ``[plugins] enabled = false``; neither reaches a required plugin), and its switch is that key. A required plugin
    without one is on and has no switch. Any other plugin is off when it is in ``[plugins] disable``, or when it asks to be off until
    ``[plugins] enable`` names it and nothing does; a switch turning it on writes that line.
    """
    if setting is not None:
        global_off = not required and not config.plugins_enabled
        line = not required and origin in off
        return PluginEntry(
            name,
            origin,
            required=required,
            enabled=bool(getattr(config, setting.field)) and not global_off and not line,
            setting=setting.path,
            switchable=not global_off,
            why="plugins are off entirely: [plugins] enabled = false in the configuration file" if global_off else "",
            note="held back by [plugins] disable; switching it on clears that" if line and not global_off else "",
            description=description,
        )
    if required:
        return PluginEntry(
            name,
            origin,
            required=True,
            switchable=False,
            why="the program cannot run without it",
            description=description,
        )
    why = (
        "plugins are off entirely: [plugins] enabled = false in the configuration file"
        if not config.plugins_enabled
        else ""
    )
    off_by_default = origin in by_default and origin not in turned_on and origin not in off
    return PluginEntry(
        name,
        origin,
        enabled=config.plugins_enabled and origin not in off and not off_by_default,
        switchable=why == "",
        why=why,
        note="off by default; [plugins] enable turns it on" if off_by_default and config.plugins_enabled else "",
        description=description,
    )


#: Process-local cache of distribution summaries keyed by ``dist._path`` so repeat
#: ``/plugins`` opens avoid re-reading and email-parsing ``.dist-info/METADATA`` files.
_DIST_SUMMARY_CACHE: dict[str, str] = {}


def _summary(point: EntryPoint) -> str:
    """Return the one-line summary the distribution behind an entry point declares, or ``""`` when it declares none.

    The plugin says what it does itself once it loads (:attr:`~zettcode.engine.plugins.plugin.Plugin.description`);
    this is for the rows where it never got that far — the distribution switched off, or a part this process does not
    load — and for those the package metadata is all there is. The summary describes the *distribution*, which is what
    the row's second column names; for a distribution carrying several plugins it is one sentence about all of them.
    A stand-in entry point that has no distribution beside it (a test's own) says nothing rather than failing the page,
    and so does a metadata file that cannot be opened or parsed: a nicety costs its cell, never the page.
    """
    try:
        # `getattr` for the same reason the loader asks a point for its distribution that way: a stand-in that has
        # none is a point with nothing to say, not a page that cannot open.
        dist = getattr(point, "dist", None)
        if dist is None:
            return ""
        # Key by ``_path`` without reading ``dist.name`` (``dist.name`` parses METADATA on every access).
        dist_path = getattr(dist, "_path", None)
        cache_key = str(dist_path) if dist_path else None
        if cache_key is not None and cache_key in _DIST_SUMMARY_CACHE:
            return _DIST_SUMMARY_CACHE[cache_key]
        metadata = getattr(dist, "metadata", None)
        summary = metadata["Summary"] if metadata is not None else ""
    except (OSError, TypeError, ValueError):
        return ""
    cleaned = " ".join(str(summary or "").split())
    if cache_key is not None:
        _DIST_SUMMARY_CACHE[cache_key] = cleaned
    return cleaned


def _config_disabled(path: Path) -> list[str]:
    """Return the names ``[plugins] disable`` holds in the configuration file, validating the shape."""
    from zettcode._compat import tomllib

    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    data = tomllib.loads(text) if text.strip() else {}
    plugins = data.get("plugins", {})
    if not isinstance(plugins, dict):
        raise ValueError(f"{path} writes [plugins] in a way /plugins cannot edit; edit the file by hand")
    values = plugins.get("disable", [])
    if not isinstance(values, list) or any(not isinstance(name, str) or not name.strip() for name in values):
        raise ValueError(f"{path} has a [plugins] disable that is not an array of names; edit the file by hand")
    return [name.strip() for name in values]


def _drop_legacy_names(path: Path, names: set[str]) -> bool:
    """Remove names this switch wrote from the old switch file; False when it could not."""
    if not names:
        return True
    try:
        with _lock(path):
            current = set(read_disabled_plugins(path))
            if not current & names:
                return True
            _write(path, current - names)
    except (OSError, ValueError):
        return False
    return True


def _config_enabled(path: Path) -> list[str]:
    """Return the names ``[plugins] enable`` holds in the configuration file, validating the shape."""
    from zettcode._compat import tomllib

    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    data = tomllib.loads(text) if text.strip() else {}
    plugins = data.get("plugins", {})
    if not isinstance(plugins, dict):
        raise ValueError(f"{path} writes [plugins] in a way /plugins cannot edit; edit the file by hand")
    values = plugins.get("enable", [])
    if not isinstance(values, list) or any(not isinstance(name, str) or not name.strip() for name in values):
        raise ValueError(f"{path} has a [plugins] enable that is not an array of names; edit the file by hand")
    return [name.strip() for name in values]


def _write_switches(
    config: ZettCodeConfig | SwitchState,
    *,
    turn_on: set[str] | frozenset[str] = frozenset(),
    turn_off: set[str] | frozenset[str] = frozenset(),
    by_default: set[str] | frozenset[str] = frozenset(),
    forget: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Write a switch into ``[plugins] disable`` and, for a plugin that asks to be off, ``[plugins] enable``.

    ``by_default`` names the plugins that are off until they are named
    (:meth:`~zettcode.engine.plugins.plugin.Plugin.default_enabled`); turning one on is what writes `[plugins]
    enable`, and turning it off takes the name out again. A plugin that is on unless it is dropped needs no line
    when it is turned on, so a switch that changes nothing still writes nothing. ``forget`` takes a name out of both
    lists — an uninstall retires it rather than switching it.

    The configuration file is the one the reader edits and the one ``load_config`` reads, so the switch is written
    there; a file that does not exist yet gets one with the table, and the models are added when the reader sets one.
    The read and the replace are held under a lock, so two plugin switches (or two plugin-settings edits) cannot
    lose one another.
    """
    target = config_path()
    if target.exists() and not target.is_file():
        raise ValueError(f"{target} is not a file; edit the plugin switches by hand")
    on, off, named_for, gone = set(turn_on), set(turn_off), set(by_default), set(forget)
    changed = False
    try:
        with _lock(target):
            text = target.read_text(encoding="utf-8") if target.is_file() else ""
            current = set(_config_disabled(target))
            names = (current | (off - named_for)) - on - gone
            if names != current:
                text = set_string_list(text, "plugins", "disable", sorted(names), where=target, command="/plugins")
                changed = True
            asked = set(_config_enabled(target))
            wanted = (asked | (on & named_for)) - off - gone
            if wanted != asked:
                text = set_string_list(text, "plugins", "enable", sorted(wanted), where=target, command="/plugins")
                changed = True
            if changed:
                write_text_atomically(target, text)
    except (OSError, ValueError) as error:
        raise ValueError(f"the plugin switch could not be written: {error}") from error
    if not _drop_legacy_names(config.plugins_file, on | off | gone) and on:
        if changed:
            raise ValueError(f"the configuration was changed, but {_still_in_legacy(on)}")
        raise ValueError(_still_in_legacy(on))


def _still_in_legacy(enable: set[str]) -> str:
    """Return the message for a switch the old file would keep off even though the configuration says otherwise."""
    names = ", ".join(sorted(enable))
    one = len(enable) == 1
    return (
        f"{names} {'is' if one else 'are'} still switched off in the old switch file; "
        f"{'it' if one else 'they'} will not load until that file is writable or the "
        f"{'name is' if one else 'names are'} removed there"
    )


def set_many(
    config: ZettCodeConfig,
    changes: Mapping[str, bool],
    *,
    bundle: Plugins,
    entry_points: Iterable[EntryPoint] | None = None,
) -> tuple[dict[str, bool], list[tuple[PluginSetting, bool]], list[str]]:
    """Write every switch down, each file once, and say what was written and what was refused.

    A plugin compiled into the program is one key of the configuration file; an installed one is a name in
    ``[plugins] disable`` in that same file. Every such change goes into one edit of the configuration, and the names
    this writes are dropped from the older switch file so it cannot go on overriding the config. A name that cannot be
    written is reported and the rest still are, so a panel's Enter is not undone by one refusal.

    Everything the rules need comes from the bundle and the configuration — which names exist, which are compiled in,
    which declare a setting, which group is off — so a front end that has those two cannot apply a different rule
    from another one.

    Nothing loads or unloads here: the configuration is read once, at startup, so this only decides what that start
    finds.

    Args:
        config: Settings the configuration's own lists and the legacy switch file's location come from.
        changes: The plugin's name or origin to the state to write for it.
        bundle: What the loader produced: the names, the origins and the settings.
        entry_points: The installed entry points; ``None`` reads the ones this environment has.

    Returns:
        The origins written and their state, the configuration keys written (for a caller keeping one in memory), and
        one message per name that could not be written.
    """
    written: dict[str, bool] = {}
    keys: list[tuple[PluginSetting, bool]] = []
    problems: list[str] = []
    settings, required, known = _rules(config, bundle, entry_points)
    key_changes: list[tuple[str, PluginSetting, bool]] = []
    off_changes: dict[str, bool] = {}
    off = set(config.disabled_plugins) | set(read_disabled_plugins(config.plugins_file))
    for asked, enabled in changes.items():
        asked = asked.strip()
        if not asked:
            problems.append("A switch needs the name of a plugin")
            continue
        # A switch is written with the distribution's name; a plugin that calls itself something else is reached by
        # either, and written with the one the loader matches.
        name = known.get(asked, asked)
        setting = settings.get(name)
        if setting is not None:
            if name not in required and not config.plugins_enabled:
                problems.append(
                    f"{name} is switched by [plugins] enabled = false in the configuration file, which turns every "
                    "plugin off; edit that line to load them again"
                )
                continue
            key_changes.append((name, setting, enabled))
            if enabled and name in off and name not in required:
                # Held by a disable line: the key alone would not bring it back, so the line goes too.
                off_changes[name] = True
            continue
        if name in required:
            problems.append(f"{name} is one the program cannot run without, so it cannot be switched")
            continue
        if name not in known and name not in off:
            problems.append(f"No plugin is called {asked!r}; ask for the list to see the ones there are")
            continue
        if not config.plugins_enabled:
            problems.append(
                f"{name} is switched by [plugins] enabled = false in the configuration file, which turns every "
                "installed plugin off; edit that line to load them again"
            )
            continue
        off_changes[name] = enabled
        written[name] = enabled
    if off_changes:
        try:
            _write_switches(
                config,
                turn_on={name for name, enabled in off_changes.items() if enabled},
                turn_off={name for name, enabled in off_changes.items() if not enabled},
                by_default=set(bundle.default_off),
            )
        except ValueError as error:
            # Nothing of this batch was written, so the refusals above are still worth reporting with it.
            return {}, [], [*problems, str(error)]
        written.update(off_changes)
    if key_changes:
        keys = [(setting, enabled) for _name, setting, enabled in key_changes]
        try:
            _write_settings(config, keys)
        except ValueError as error:
            # The installed names are already in the configuration; say which, so a reader is not left guessing.
            landed = ", ".join(f"{name} {'on' if enabled else 'off'}" for name, enabled in written.items())
            note = str(error) if not written else f"{error} (already written to the configuration: {landed})"
            return written, [], [*problems, note]
        written.update({name: enabled for name, _setting, enabled in key_changes})
    return written, keys, problems


def _rules(
    config: ZettCodeConfig, bundle: Plugins, entry_points: Iterable[EntryPoint] | None = None
) -> tuple[dict[str, PluginSetting], set[str], dict[str, str]]:
    """Return what a switch needs: the settings by origin, the required names, and every name to its origin.

    A plugin may call itself something other than the distribution's name; both reach it, and both are written with the
    origin, because that is the name the loader matches.
    """
    required = set(bundle.required)
    settings = {plugin.origin or plugin.name: plugin.setting for plugin in bundle.plugins if plugin.setting is not None}
    points = tuple(entry_points) if entry_points is not None else loader.installed_entry_points(terminal=True)
    known: dict[str, str] = {}
    # Every origin first — a distribution's, a compiled-in plugin's, a switched-off name's — because a plugin that
    # calls itself one of those must not take it over: the page's switch for that name would write the plugin's
    # origin instead, and leave the distribution it meant switched off.
    for plugin in bundle.plugins:
        origin = plugin.origin or plugin.name
        known[origin] = origin
    for name in (*required, *(point.name for point in points)):
        known[name] = name
    for path in loader.installed_files(config.plugins_dir):
        known[path.stem] = path.stem
    for name in (*read_disabled_plugins(config.plugins_file), *config.disabled_plugins):
        known[name] = name
    for plugin in bundle.plugins:
        known.setdefault(plugin.name, plugin.origin or plugin.name)
    return settings, required, known


def set_enabled(
    config: ZettCodeConfig,
    name: str,
    *,
    enabled: bool,
    bundle: Plugins,
    entry_points: Iterable[EntryPoint] | None = None,
) -> PluginSetting | None:
    """Write one switch down, and return the configuration key it went to when that is where it went.

    The rules are :func:`set_many`'s; this one raises instead of collecting, because a caller that asked for a single
    name wants to hear why it could not be written.

    Raises:
        ValueError: When the name cannot be written, or its file cannot.
    """
    _, keys, problems = set_many(config, {name: enabled}, bundle=bundle, entry_points=entry_points)
    if problems:
        raise ValueError(problems[0])
    return keys[0][0] if keys else None


def applied(config: ZettCodeConfig, setting: PluginSetting, enabled: bool) -> ZettCodeConfig:
    """Return ``config`` with the field a switch wrote updated, so this process shows what it decided."""
    # The field name is a string the plugin declared, and its type is a bool, which no signature can say.
    return replace(config, **{setting.field: enabled})  # type: ignore[arg-type]


def applied_installed(
    config: ZettCodeConfig, changes: Mapping[str, bool], *, by_default: set[str] | frozenset[str] = frozenset()
) -> ZettCodeConfig:
    """Return ``config`` with the installed names a switch wrote reflected in the two lists a row reads.

    A name turned off is taken out of ``[plugins] enable`` and put in ``disable``, except that a plugin which is off
    by default rests there unnamed. A name turned on is taken out of ``disable`` and named in ``enable`` only when it
    asks to be off — a plugin that is on unless dropped gains no line, so this must not invent one in memory either.
    ``by_default`` says which names those are.
    """
    off = set(config.disabled_plugins)
    on = set(config.enabled_plugins)
    named_for = set(by_default)
    for name, enabled in changes.items():
        if enabled:
            off.discard(name)
            if name in named_for:
                on.add(name)
        else:
            on.discard(name)
            if name not in named_for:
                off.add(name)
    return replace(config, disabled_plugins=tuple(sorted(off)), enabled_plugins=tuple(sorted(on)))


def set_installed(config: ZettCodeConfig | SwitchState, name: str, *, enabled: bool, by_default: bool = False) -> None:
    """Write one installed plugin's switch, without loading any plugin.

    A management command asks this for a name it has already checked exists (an entry point, a single file in
    :attr:`ZettCodeConfig.plugins_dir`, or a name the file already holds). ``by_default`` says the plugin is off
    until ``[plugins] enable`` names it, which is the line turning it on writes. Nothing is written while
    ``[plugins] enabled`` is off; a name in ``[plugins] disable`` is an ordinary switch and can be turned on.

    Raises:
        ValueError: When the name cannot be written there, or the file cannot be.
    """
    name = name.strip()
    if not name:
        raise ValueError("A switch needs the name of a plugin")
    if not config.plugins_enabled:
        raise ValueError(
            "[plugins] enabled = false in the configuration file turns every installed plugin off; edit that line "
            "to load them again"
        )
    _write_switches(
        config,
        turn_on={name} if enabled else set(),
        turn_off=set() if enabled else {name},
        by_default={name} if by_default else set(),
    )


def forget_installed(config: ZettCodeConfig | SwitchState, name: str) -> bool:
    """Drop ``name`` from ``[plugins] disable`` and the legacy switch file, and say whether it was.

    An uninstall calls this: a name left behind by a plugin that is gone would make a later install of the same name
    start switched off, with nothing left to explain why. The list is read to find the name, but its rules are not
    applied — the name is being retired, not switched.
    """
    name = name.strip()
    if not name:
        return False
    try:
        in_config = name in _config_disabled(config_path())
    except (OSError, ValueError):
        in_config = name in config.disabled_plugins
    found = in_config or name in read_disabled_plugins(config.plugins_file)
    if not found:
        return False
    try:
        _write_switches(config, forget={name})
    except ValueError:
        return False
    return True


def _write_settings(config: ZettCodeConfig, keys: list[tuple[PluginSetting, bool]]) -> None:
    """Write every configuration key in one pass over one file.

    The file is the one the other settings are written to (:func:`zettcode.paths.config_path`); a file that is not
    there yet is created with the key.

    Raises:
        ValueError: When one of the keys cannot be edited, or the file cannot be written.
    """
    target = config_path()
    if target.exists() and not target.is_file():
        raise ValueError(f"{target} is not a file; edit the plugin switches by hand")
    try:
        with _lock(target):
            text = target.read_text(encoding="utf-8") if target.is_file() else ""
            for setting, enabled in keys:
                if not setting.table:
                    raise ValueError(f"Setting {setting.path!r} declares no TOML table")
                text = set_boolean(text, setting.table, setting.key, enabled, where=target, command="/plugins")
            write_text_atomically(target, text)
    except (ConfigEditError, OSError) as error:
        raise ValueError(str(error)) from error


def _lock(path: Path) -> AbstractContextManager[object]:
    """Serialise a read-modify-write of one configuration file between two sessions running at once."""
    from contextlib import contextmanager

    from zettcode.filelock import SingletonLock

    @contextmanager
    def held() -> Iterator[None]:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = SingletonLock(path.with_suffix(".lock"))
        if not lock.acquire(wait=2.0):
            raise ValueError("another session is changing the plugin switches; try again in a moment")
        try:
            yield None
        finally:
            lock.release()

    return held()


def _write(path: Path, names: Iterable[str]) -> None:
    """Write the switch file in one replace, owner-only, so a crash cannot leave half a list."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".plugins-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"disabled": sorted(names)}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
