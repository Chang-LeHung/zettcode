"""The keys one plugin reads from the configuration, and the defaults it supplies for them.

The configuration file cannot know which plugins are installed or what their keys mean, so it keeps each plugin's
table as it was written (``[plugins.recap] after_seconds = 180``). A plugin says what it reads and what the value is
when the reader has not written one; from then on the reader's value wins, checked against the default's type, and a
key the plugin never declared is an error rather than a silent default.

::

    given = ctx.settings.declare(after_seconds=180, cache_ttl_seconds=300)
    after = given["after_seconds"]      # 180, or what [plugins.recap] says

A type is the default's: a whole number for an ``int``, true or false for a ``bool``, text for a ``str``, and a number
for a ``float`` (a whole one is accepted and comes back as a float). Anything else — a list, a table, a string where a
number was declared — is refused when the plugin activates, naming the plugin, the key and the file it came from.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias, overload

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Mapping, Sequence

#: What a plugin's settings may hold: what TOML calls a scalar.
Value: TypeAlias = bool | int | float | str

__all__ = ["PluginSettingSpec", "PluginSettings", "SettingDescriptor", "Value"]


def _value_type_name(default: Value) -> str:
    """Return the canonical scalar type name for ``default``."""
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    return "str"


def _clean_table(table: object) -> str | None:
    """Validate and normalize an optional TOML table name.

    Accepts either a single-segment top-level table name (e.g. ``"skills"`` or ``"custom_ext"``) or a plugin
    subtable ``"plugins.<name>"``. Dotted non-``plugins.`` table paths and the reserved ``"plugins"`` / ``"models"``
    table names are rejected so reading, formatting, and atomic config editing stay consistent.
    """
    if table is None:
        return None
    if not isinstance(table, str) or not table.strip():
        raise ValueError("Config table name must be a non-empty string")
    cleaned = table.strip()
    if cleaned in ("plugins", "models"):
        raise ValueError(f"Config table name {cleaned!r} is reserved")
    if cleaned.startswith("plugins."):
        sub = cleaned.removeprefix("plugins.")
        if not sub or not sub.strip() or sub != sub.strip():
            raise ValueError(f"Config table name {cleaned!r} must name a plugin after 'plugins.'")
        return cleaned
    if "." in cleaned:
        raise ValueError(
            f"Config table name {cleaned!r} must be a single top-level table name or start with 'plugins.'"
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class SettingDescriptor:
    """Structured metadata for one declared configuration setting across loaded plugins.

    Consumed by dynamic configuration UIs such as ``/config`` so every plugin can self-describe its
    ``[table]`` section, key, default, summary, and scalar value type without hardcoded forms.
    """

    plugin: str
    table: str
    key: str
    default: Value
    summary: str = ""
    value_type: str = "str"
    label: str = ""
    choices: tuple[str, ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    exclusive_minimum: bool = False
    secret: bool = False


@dataclass(frozen=True, slots=True)
class PluginSettingSpec:
    """Declared metadata for one plugin setting key, consumed by configuration UIs.

    Every key declared through :meth:`PluginSettings.declare` has a spec even when the plugin never calls
    :meth:`PluginSettings.describe`; ``describe`` only enriches the default with human labels, hints, choices, or
    numeric bounds.
    """

    key: str
    default: Value
    label: str = ""
    hint: str = ""
    choices: tuple[str, ...] = ()
    aliases: tuple[tuple[str, str], ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    exclusive_minimum: bool = False
    secret: bool = False
    table: str | None = None

    @property
    def value_type(self) -> str:
        """Return the canonical scalar type name for :attr:`default`."""
        return _value_type_name(self.default)

    @property
    def summary(self) -> str:
        """Return a concise human description for this setting."""
        return self.hint or self.label

    def canonical_choice(self, value: str) -> str | None:
        """Resolve ``value`` (exact, case-insensitive, or declared alias) to one of :attr:`choices`, else ``None``."""
        if not self.choices:
            return None
        cleaned = value.strip()
        if cleaned in self.choices:
            return cleaned
        lowered = cleaned.lower()
        for alias, target in self.aliases:
            if lowered == alias.lower():
                return target
        for choice in self.choices:
            if lowered == choice.lower():
                return choice
        return None


def _matches(value: object, default: Value) -> bool:
    """Return whether a value from the file has the type its declared default has."""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, str)


#: How each type is described in a refusal, in the words a reader of the file would use.
_WORDS = {bool: "true or false", int: "a whole number", float: "a number", str: "text"}


def _as_written(value: object, default: Value) -> Value:
    """Return the reader's value as the default's type, or raise naming what was expected."""
    if not _matches(value, default):
        expected = _WORDS[type(default)]
        raise ValueError(f"must be {expected}, not {type(value).__name__}")
    if isinstance(default, float):
        out = float(value)  # type: ignore[arg-type]  # narrowed by `_matches`
        if not math.isfinite(out):
            raise ValueError("must be a finite number")
        return out
    return value  # type: ignore[return-value]  # narrowed by `_matches`


class PluginSettings:
    """The keys one plugin declares, with the reader's values in front of its defaults.

    Args:
        plugin: The plugin's name, which is the entry-point name a ``[plugins.<name>]`` table is written under.
        given: What the reader wrote in that table, checked as each key is declared.
    """

    def __init__(
        self,
        plugin: str = "",
        given: Mapping[str, object] | None = None,
        *,
        table: str | None = None,
        tables: Mapping[str, Mapping[str, object]] | None = None,
        plugin_tables: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        """Keep the plugin's name and the values the reader wrote, if any."""
        self.plugin = plugin
        self._table: str | None = _clean_table(table)
        self._given: dict[str, object] = dict(given or {})
        self._has_table_maps: bool = tables is not None or plugin_tables is not None
        self._tables_data: dict[str, dict[str, object]] = {k: dict(v) for k, v in (tables or {}).items()}
        self._plugin_tables: dict[str, dict[str, object]] = {k: dict(v) for k, v in (plugin_tables or {}).items()}
        self._overrides: dict[str, Value] = {}
        self._defaults: dict[str, Value] = {}
        self._tables: dict[str, str | None] = {}
        self._specs: dict[str, PluginSettingSpec] = {}
        self._validators: list[Callable[[Mapping[str, Value]], str | None]] = []
        self._on_change: list[Callable[[Mapping[str, Value]], bool | None]] = []

    @property
    def table(self) -> str | None:
        """Return the default TOML table for this plugin's settings, or ``None`` for ``[plugins.<name>]``."""
        return self._table

    @overload
    def declare(self, *, table: str | None = None, **defaults: object) -> dict[str, object]: ...

    @overload
    def declare(self, **defaults: object) -> dict[str, object]: ...

    def declare(self, *, table: object = None, **defaults: object) -> dict[str, object]:
        """Declare the keys the plugin reads and return the values in effect.

        Declaring the same key twice keeps the first default, so two call sites cannot disagree about what the
        value means; the reader's value is applied to whichever default was declared first.

        Args:
            table: Optional TOML ``[table]`` name where these keys live in ``config.toml``. When omitted,
                keys default to ``[plugins.<plugin>]``.
            **defaults: One default per key, whose type is the type the reader's value must have.

        Returns:
            Each declared key with the reader's value when there is one, else the default.

        Raises:
            ValueError: A default is not a scalar, ``table`` is blank, or the reader's value for a key is not
                the declared type.
        """
        cleaned_table = _clean_table(table) if table is not None else self._table
        for key, default in defaults.items():
            if not isinstance(default, (bool, int, float, str)):
                raise ValueError(
                    f"{self._where(key, table=cleaned_table)} declares a default that is not a string, a number or a boolean"
                )
            if isinstance(default, float) and not math.isfinite(default):
                raise ValueError(f"{self._where(key, table=cleaned_table)} declares a non-finite float default")
            if key not in self._defaults:
                self._defaults[key] = default
                self._tables[key] = cleaned_table
        return {key: self.get(key) for key in defaults}

    def describe(
        self,
        key: str,
        *,
        label: str = "",
        hint: str = "",
        choices: Sequence[str] = (),
        aliases: Mapping[str, str] | None = None,
        minimum: int | float | None = None,
        maximum: int | float | None = None,
        exclusive_minimum: bool = False,
        secret: bool = False,
        table: str | None = None,
    ) -> None:
        """Attach optional UI metadata and bounds to one already-declared setting key.

        Configuration panels such as ``/config`` use this metadata to render choice selectors, secret inputs,
        numeric range checks, and helpful hints; plugins that omit ``describe`` still get automatic controls
        inferred from the declared default's type.
        """
        if key not in self._defaults:
            raise ValueError(f"{self._where(key)} is not a setting this plugin declared")
        default = self._defaults[key]
        cleaned_choices = tuple(choices)
        cleaned_aliases: tuple[tuple[str, str], ...] = ()
        if cleaned_choices:
            if not isinstance(default, str):
                raise ValueError(f"{self._where(key)} declares choices for a non-string setting")
            if any(not isinstance(choice, str) or not choice for choice in cleaned_choices):
                raise ValueError(f"{self._where(key)} choices must be non-empty strings")
            if default not in cleaned_choices:
                raise ValueError(f"{self._where(key)} default {default!r} is not in choices {cleaned_choices!r}")
        if aliases:
            if not cleaned_choices:
                raise ValueError(f"{self._where(key)} aliases require declared choices")
            lowered_choices = {choice.lower() for choice in cleaned_choices}
            seen_aliases: set[str] = set()
            pairs: list[tuple[str, str]] = []
            for alias, target in aliases.items():
                if not isinstance(alias, str) or not alias.strip():
                    raise ValueError(f"{self._where(key)} alias names must be non-empty strings")
                cleaned_alias = alias.strip()
                lowered_alias = cleaned_alias.lower()
                if lowered_alias in lowered_choices:
                    raise ValueError(f"{self._where(key)} alias {alias!r} collides with a declared choice")
                if lowered_alias in seen_aliases:
                    raise ValueError(f"{self._where(key)} duplicate alias {alias!r}")
                if target not in cleaned_choices:
                    raise ValueError(f"{self._where(key)} alias {alias!r} maps to unknown choice {target!r}")
                seen_aliases.add(lowered_alias)
                pairs.append((cleaned_alias, target))
            cleaned_aliases = tuple(pairs)
        if minimum is not None or maximum is not None:
            if isinstance(default, bool) or not isinstance(default, (int, float)):
                raise ValueError(f"{self._where(key)} declares numeric bounds for a non-numeric setting")
            for bound_name, bound in (("minimum", minimum), ("maximum", maximum)):
                if bound is not None and (isinstance(bound, bool) or not math.isfinite(float(bound))):
                    raise ValueError(f"{self._where(key)} {bound_name} must be a finite number")
            if minimum is not None and maximum is not None and float(minimum) > float(maximum):
                raise ValueError(f"{self._where(key)} minimum cannot exceed maximum")
            default_num = float(default)
            if minimum is not None:
                too_low = default_num <= float(minimum) if exclusive_minimum else default_num < float(minimum)
                if too_low:
                    word = "greater than" if exclusive_minimum else "at least"
                    raise ValueError(f"{self._where(key)} default {default!r} must be {word} {minimum:g}")
            if maximum is not None and default_num > float(maximum):
                raise ValueError(f"{self._where(key)} default {default!r} must be at most {maximum:g}")
        if secret and not isinstance(default, str):
            raise ValueError(f"{self._where(key)} secret flag requires a string setting")
        resolved_table = _clean_table(table) if table is not None else self._tables.get(key, self._table)
        self._tables[key] = resolved_table
        self._specs[key] = PluginSettingSpec(
            key=key,
            default=default,
            label=label.strip(),
            hint=hint.strip(),
            choices=cleaned_choices,
            aliases=cleaned_aliases,
            minimum=minimum,
            maximum=maximum,
            exclusive_minimum=exclusive_minimum,
            secret=secret,
            table=resolved_table,
        )

    def validate(self, validator: Callable[[Mapping[str, Value]], str | None]) -> None:
        """Register an optional cross-field validator called before a configuration UI saves changes.

        The validator receives all declared settings with their candidate values and returns ``None`` when valid
        or a short human-readable refusal message when invalid.
        """
        self._validators.append(validator)

    def on_change(self, callback: Callable[[Mapping[str, Value]], bool | None]) -> None:
        """Register an optional callback invoked when a configuration UI updates this plugin's settings.

        Returning ``False`` signals that at least one changed setting still requires restarting ZettCode to take
        full effect; returning ``True`` or ``None`` indicates the change applied live. Put refusal checks in
        :meth:`validate` rather than raising here: if multiple callbacks are registered, an error in a later
        callback cannot roll back side effects already performed by an earlier one.
        """
        self._on_change.append(callback)

    def check(self, values: Mapping[str, Value]) -> str | None:
        """Run every registered cross-field validator against ``values``, returning the first refusal or ``None``."""
        for validator in self._validators:
            try:
                refusal = validator(values)
            except Exception as error:  # noqa: BLE001 - a buggy third-party validator must refuse cleanly, not crash UI
                return str(error).strip() or type(error).__name__
            if refusal:
                return refusal
        return None

    def defaults(self) -> dict[str, Value]:
        """Return every declared key mapped to its default value, in declaration order."""
        return dict(self._defaults)

    def specs(self) -> tuple[PluginSettingSpec, ...]:
        """Return one :class:`PluginSettingSpec` per declared key, in declaration order."""
        return tuple(
            self._specs.get(
                key,
                PluginSettingSpec(key=key, default=default, table=self._tables.get(key, self._table)),
            )
            for key, default in self._defaults.items()
        )

    def descriptors(self) -> tuple[SettingDescriptor, ...]:
        """Return structured :class:`SettingDescriptor` entries for every declared key, in declaration order."""
        default_table = f"plugins.{self.plugin}" if self.plugin else "plugins"
        return tuple(
            SettingDescriptor(
                plugin=self.plugin,
                table=spec.table or default_table,
                key=spec.key,
                default=spec.default,
                summary=spec.summary,
                value_type=spec.value_type,
                label=spec.label,
                choices=spec.choices,
                minimum=spec.minimum,
                maximum=spec.maximum,
                exclusive_minimum=spec.exclusive_minimum,
                secret=spec.secret,
            )
            for spec in self.specs()
        )

    def apply(self, updates: Mapping[str, Value]) -> bool:
        """Validate and apply updated values in memory, notifying registered ``on_change`` callbacks.

        Returns:
            ``True`` when at least one live-update callback ran and none asked for a restart; ``False`` otherwise.
        """
        validated: dict[str, Value] = {}
        for key, value in updates.items():
            if key not in self._defaults:
                raise ValueError(f"{self._where(key)} is not a setting this plugin declared")
            try:
                coerced = _as_written(value, self._defaults[key])
            except ValueError as error:
                raise ValueError(f"{self._where(key)} {error}") from None
            if isinstance(coerced, float) and not math.isfinite(coerced):
                raise ValueError(f"{self._where(key)} must be a finite number")
            spec = self._specs.get(key)
            if spec is not None:
                if spec.choices and isinstance(coerced, str):
                    canonical = spec.canonical_choice(coerced)
                    if canonical is None:
                        raise ValueError(f"{self._where(key)} must be one of {', '.join(spec.choices)}")
                    coerced = canonical
                if not isinstance(coerced, bool) and isinstance(coerced, (int, float)):
                    if spec.minimum is not None:
                        too_low = coerced <= spec.minimum if spec.exclusive_minimum else coerced < spec.minimum
                        if too_low:
                            word = "greater than" if spec.exclusive_minimum else "at least"
                            raise ValueError(f"{self._where(key)} must be {word} {spec.minimum:g}")
                    if spec.maximum is not None and coerced > spec.maximum:
                        raise ValueError(f"{self._where(key)} must be at most {spec.maximum:g}")
            validated[key] = coerced
        merged = {key: validated.get(key, self.get(key)) for key in self._defaults}
        refusal = self.check(merged)
        if refusal is not None:
            raise ValueError(refusal)
        if not self._on_change:
            self._overrides.update(validated)
            self._given.update(validated)
            return False
        live = True
        snapshot = dict(merged)
        for callback in self._on_change:
            if callback(snapshot) is False:
                live = False
        # Commit in-memory overrides only after every live hook succeeds so failed hooks leave state consistent.
        self._overrides.update(validated)
        self._given.update(validated)
        return live

    def _raw_source_for(self, key: str) -> Mapping[str, object]:
        """Return the raw TOML mapping that supplies ``key`` based on its declared table."""
        resolved = self._tables.get(key, self._table)
        if resolved is None or (self.plugin and resolved == f"plugins.{self.plugin}"):
            return self._given
        if resolved.startswith("plugins."):
            sub = resolved.removeprefix("plugins.")
            if sub in self._plugin_tables:
                return self._plugin_tables[sub]
            return {} if self._has_table_maps else self._given
        if resolved in self._tables_data:
            return self._tables_data[resolved]
        return {} if self._has_table_maps else self._given

    def get(self, key: str) -> Value:
        """Return the value in effect for one declared key.

        Raises:
            ValueError: The plugin never declared that key (reading it would always be a default it never chose),
                or the reader's value is not the type the default declares.
        """
        if key not in self._defaults:
            raise ValueError(f"{self._where(key)} is not a setting this plugin declared")
        default = self._defaults[key]
        if key in self._overrides:
            return self._overrides[key]
        source = self._raw_source_for(key)
        if key not in source:
            return default
        value = source[key]
        try:
            return _as_written(value, default)
        except ValueError as error:
            hint = f" (declared as {type(default).__name__})" if isinstance(default, float) else ""
            raise ValueError(f"{self._where(key)} {error}{hint}") from None

    def values(self) -> dict[str, object]:
        """Return every declared key with the value in effect, for a plugin that wants them all at once."""
        return {key: self.get(key) for key in self._defaults}

    def _where(self, key: str, *, table: str | None = None) -> str:
        """Return the place a problem is reported against: the explicit or plugin table when named."""
        resolved = table if table is not None else self._tables.get(key, self._table)
        if resolved:
            section = f"[{resolved}]"
        elif self.plugin:
            section = f"[plugins.{self.plugin}]"
        else:
            section = "the plugin settings"
        return f"Config key {key!r} in {section}"
