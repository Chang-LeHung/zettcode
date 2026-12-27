"""The plugin base class and the bundle of what the loaded plugins produced.

:class:`Plugin` is what an author subclasses: identity, one activation hook, and
the composed hook groups from :mod:`zettcode.engine.plugins.mixins`.
:class:`Plugins` is the other direction — the host extension, services, and
providers the loader hands the application, plus whatever failed to load.

A plugin is activated with one :class:`PluginContext`: the engine's own plugins take a
:class:`~zettcode.engine.plugins.container.PluginContext`, and the terminal's take its subclass, which also
registers commands, palettes, pets, presenters and rows.
"""

from __future__ import annotations

import logging
from abc import ABC
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypeVar

from .children import ChildSession, validate_child_state
from .context import PluginContext
from .mixins import PluginAgentMixin
from .services import lookup, require
from .settings import SettingDescriptor
from .state import AgentBuild, Contribution

logger = logging.getLogger("zettcode.plugins")

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    from collections.abc import Mapping

    from zett_agent.extensions.base import AgentExtension

    from zettcode.config import ZettCodeConfig
    from zettcode.mention import MentionProvider
    from zettcode.providers import Provider
    from zettcode.session_mode import BotRole

    from .cli import CliOption
    from .extension import PluginExtension
    from .settings import PluginSettings
    from .triggers import TriggerRegistration

_C = TypeVar("_C", bound=PluginContext)
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class PluginSetting:
    """The configuration key that decides whether a plugin does its work.

    A plugin with none is switched by `[plugins] disable` in the configuration. One that declares one is switched by
    that key instead: the panel writes the setting the reader already has, such as ``[skills] enabled``, and the
    plugin loads only when that key is on. A ``[plugins] disable`` line naming it also holds it back, because the
    loader decides before the plugin's class is imported — the setting is how the switch is written, not a promise
    that a hand-written disable line is ignored. The panel lists both, and the switch writes whichever belongs to
    the plugin.

    Attributes:
        field: The attribute of :class:`~zettcode.config.ZettCodeConfig` that holds it now, for the state a list
            shows and for a running process to keep up with.
        table: The configuration table it is written to.
        key: The key inside that table.
    """

    field: str
    table: str | None = None
    key: str = "enabled"
    summary: str = ""

    @property
    def path(self) -> str:
        """Return it the way the configuration file spells it, ``skills.enabled``."""
        return f"{self.table}.{self.key}" if self.table else self.key


class Plugin(PluginAgentMixin, Generic[_C], ABC):
    """Base class for one ZettCode plugin.

    It is generic over the container its hooks are handed — ``Plugin[PluginContext]`` for a plugin the runtime activates,
    which is every one this repository ships — so a subclass that names it gets its ``activate`` checked and an override
    that changes the signature is an error.

    The hooks are grouped into mixins, and :class:`Plugin` composes the agent flow group
    (:class:`PluginAgentMixin`). A subclass overrides only the stages it takes part in, and each default does
    nothing; the finer agent groups (setup, run, turn, model, tool, maintenance, events, middleware) mirror
    ``zett-agent``'s extension mixins one for one, so an author who knows the extension docs already knows where a
    hook belongs.

    Attributes:
        name: Unique registration identity. Defaults to the class name; set it
            when the entry-point name is not the label you want in
            diagnostics. When it is empty the entry-point name is used, and a
            plugin that declares neither falls back to the class name.
        description: One-line summary of what the plugin adds, shown beside its switch on ``/plugins`` and used in
            diagnostics. A plugin a reader can switch should say something here: a listed row with nothing to say
            costs the reader the one line that tells the two plugins called alike apart.
        tips: Short waiting-row hints, snapshotted after activation. Set the instance tuple to empty when the
            functionality is disabled; nested groups contribute through their loaded parent. Tips are display text,
            not model input, and changes after startup require a restart to refresh the deck.
        priority: Hook order against every other extension: lower runs first,
            and equal priorities keep registration order.
        setting: The configuration key that turns its work off; ``None`` when the plugin is switched by
            `[plugins] disable` instead.
    """

    #: Identity the loader may resolve and record; a plain attribute, so a
    #: nameless class can be given its entry-point name at load time.
    name: str = ""
    #: How the distribution that carries it is called — the entry-point name for an installed plugin, its own
    #: name for a builtin. `/plugins` shows it when it differs from :attr:`name`, because `[plugins] disable` and the
    #: switch file are matched against it.
    origin: str = ""
    description: ClassVar[str] = ""
    #: Short hints offered to the reader while a request runs. Only loaded plugins contribute; the terminal
    #: shuffles the combined deck once and rotates it across requests. Leave empty to offer none.
    tips: tuple[str, ...] = ()
    #: The names of the plugins this one needs. The loader activates a plugin after every plugin it lists, and
    #: leaves it out, reported, when one of them is absent, turned off, failed, or the lists go round in a circle.
    deps: ClassVar[tuple[str, ...]] = ()
    #: Where a plugin stands among the others when the loader has no ``deps`` to go by: plugins are activated by
    #: ``rank``, lowest first and in discovery (name) order among equals, so extensions that share a priority (and so keep their registration order) are
    #: activated in a stated order and not in the order entry points happen to sort. Most plugins have no preference.
    rank: ClassVar[int] = 0
    priority: ClassVar[int] = 100
    #: The configuration key that decides whether a plugin does its work, or ``None`` when `[plugins] disable` does:
    #: the panel lists the plugin either way, and the switch writes whichever belongs to it.
    setting: ClassVar[PluginSetting | None] = None

    @classmethod
    def default_enabled(cls) -> bool:
        """Return whether the loader activates this plugin when no configuration names it.

        Override and return ``False`` for a plugin that should be off until the reader asks for it; the name then
        belongs in ``[plugins] enable``. The default is on.
        """
        return True

    @classmethod
    def cli_arguments(cls) -> tuple[CliOption, ...]:
        """Return the command-line options this plugin adds to a start or a daemon spawn.

        The declarations are read from the class before the plugin is activated or a configuration exists, which is
        why this is a class method. The parsed values are handed back as the ``PLUGIN_CLI`` service under this
        plugin's entry-point name. The default adds nothing.
        """
        return ()

    def activate(self, container: _C) -> None:
        """Run once at startup, before any agent client is built.

        This is the place to register what the plugin contributes, and to read the
        configuration. It is synchronous on purpose: the shell must know the
        full command list before it paints, and a plugin that needs asynchronous
        setup can do it in the lifecycle hooks, which all run on the agent loop.

        Args:
            container: The resolved settings and the registration surface.
        """

    def export_child(self, child: ChildSession) -> dict[str, Any] | None:
        """Export JSON state for a daemon; ``None`` opts out of inheritance.

        Called on the active instance. Return only JSON values, never live connections or credentials that
        should not be recorded in the daemon's private state file.
        """
        return None

    def restore_child(self, state: dict[str, Any]) -> None:
        """Restore named inherited state BEFORE ``activate`` in a new interpreter; default is a no-op."""

    def child_extensions(self, child: ChildSession) -> tuple[AgentExtension, ...]:
        """Build fresh extensions for one subagent call, for every profile (including reasoning).

        The child gets no plugin host. Extensions returned here replace defaults and shared extensions of the
        same name. A plugin controls its own profile boundary; export/restore is not used for in-process children.
        """
        return ()

    def warm_modules(self, config: ZettCodeConfig) -> tuple[str, ...]:
        """Return module names to import on the background warm-up thread ahead of the first turn.

        A plugin that defers a costly import into an extension factory overrides this to list the module(s)
        needed under ``config`` so startup warms them off the event loop. The default warms nothing.
        """
        return ()

    async def aclose(self) -> None:
        """Release what the plugin holds beyond one turn, when the runtime closes.

        Called once per plugin, in reverse load order, after the runtime has stopped the plugins' triggers and before
        it releases the store. The default does nothing; a plugin that opened a connection, started a watcher or
        keeps a long-lived client overrides it. What it raises is logged and does not stop the other plugins closing.
        """


@dataclass(frozen=True, slots=True)
class Plugins:
    """Everything the installed plugins contributed to the agent, and what failed to load.

    Attributes:
        host: The single extension that drives every loaded plugin; ``None``
            when none loaded. The agent is handed one extension, not one per
            plugin, so plugin-wide behaviour has one place to live.
        mentions: ``@`` resource providers the plugins registered, in load and
            registration order; the shell merges them with the builtin skills.
        providers: Model providers the plugins described, in load and registration order; the
            shell offers them in ``/config`` after the built-in ones.
        contributed: The ``zett-agent`` extensions the plugins registered through ``register_extension`` and
            ``register_extension_factory``, in load and registration order. :meth:`agent_extensions` turns them
            into the extensions the agent is given, beside the host, so each keeps the priority it declares.
        services: Objects the runtime handed over and the plugins provided, by name; read them with
            :meth:`service` and :meth:`find`.
        tips: Validated startup hints from loaded plugins, deduplicated in activation and declaration order;
            the terminal draws them under the waiting row.
        plain_commands: Commands a plugin registered on ``ctx.commands``, in load and registration order, each
            typed ``"plugin"``. The terminal turns them into shell commands; another front end reads them here.
        failures: One message per plugin that could not be loaded or activated, ``origin: why``, read from
            :attr:`failed`. A plugin that cannot be loaded is reported rather than taking the whole application
            with it; the shell reports these where the user can see them.
        failed: The failures themselves, one ``(origin, why)`` pair each, for a list that groups them by the plugin
            they belong to. This is the one record; :attr:`failures` is written from it.
        required: The names the program cannot run without. A switch cannot leave one out, and a list shows its row
            without a switch.
        triggers: The triggers the plugins registered, in load and registration order; the runtime starts them with
            itself (see :class:`~zettcode.engine.plugins.triggers.TriggerHost`).
        taken: The plugins that lost a name to one loaded before them, each as ``(name, why)``; they are not failures
            of the plugin that kept it, and a list shows them without a switch.
        default_off: The origins of the plugins this process left out only because they say they are off by default
            (:meth:`Plugin.default_enabled`). A list draws each as off and says which line turns it on; it is not a
            failure, since the reader never asked for it.
    """

    host: PluginExtension | None = None
    mentions: tuple[MentionProvider, ...] = ()
    providers: tuple[Provider, ...] = ()
    contributed: tuple[Contribution, ...] = ()
    services: Mapping[str, object] = field(default_factory=dict)
    #: Unique hints from successfully loaded plugins, in activation and declaration order.
    tips: tuple[str, ...] = ()
    plain_commands: tuple[object, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    required: tuple[str, ...] = ()
    triggers: tuple[TriggerRegistration, ...] = ()
    bot_roles: tuple[BotRole, ...] = ()
    taken: tuple[tuple[str, str], ...] = ()
    default_off: tuple[str, ...] = ()
    plugin_settings: Mapping[str, PluginSettings] = field(default_factory=dict)
    _contributions: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def contributions(self, point: str) -> Mapping[str, Any]:
        """Return all generic contributions registered under ``point``, in load and registration order."""
        bucket = self._contributions.get(point)
        if not bucket:
            return MappingProxyType({})
        return bucket if isinstance(bucket, MappingProxyType) else MappingProxyType(dict(bucket))

    def warm_modules(self, config: ZettCodeConfig) -> tuple[str, ...]:
        """Return deduplicated warm-up module names declared by loaded plugins, required plugins first."""
        required = set(self.required)
        ordered = sorted(
            self.plugins,
            key=lambda plugin: 0 if (plugin.name in required or plugin.origin in required) else 1,
        )
        seen: dict[str, None] = {}
        for plugin in ordered:
            for module in plugin.warm_modules(config):
                if isinstance(module, str) and module.strip():
                    seen.setdefault(module.strip(), None)
        return tuple(seen)

    @property
    def settings_schema(self) -> tuple[SettingDescriptor, ...]:
        """Return structured :class:`SettingDescriptor` entries across all loaded plugins.

        Combines keys declared via ``ctx.settings.declare(...)`` (preserving any explicit ``table=``)
        and boolean feature switches declared on ``Plugin.setting``, deduplicated by ``(table, key)``
        so configuration UIs can discover every setting dynamically.
        """
        descriptors: list[SettingDescriptor] = []
        seen: set[tuple[str, str]] = set()
        visited_plugins: set[str] = set()
        for plugin in self.plugins:
            visited_plugins.add(plugin.name)
            ps = self.plugin_settings.get(plugin.name)
            if ps is not None:
                for desc in ps.descriptors():
                    key_id = (desc.table, desc.key)
                    if key_id not in seen:
                        seen.add(key_id)
                        descriptors.append(desc)
            if plugin.setting is not None:
                table = plugin.setting.table or (f"plugins.{plugin.name}" if plugin.name else "plugins")
                key_id = (table, plugin.setting.key)
                if key_id not in seen:
                    seen.add(key_id)
                    descriptors.append(
                        SettingDescriptor(
                            plugin=plugin.name,
                            table=table,
                            key=plugin.setting.key,
                            default=plugin.default_enabled(),
                            summary=plugin.setting.summary or plugin.description,
                            value_type="bool",
                            label=plugin.name,
                        )
                    )
        for plugin_name, ps in self.plugin_settings.items():
            if plugin_name in visited_plugins:
                continue
            for desc in ps.descriptors():
                key_id = (desc.table, desc.key)
                if key_id not in seen:
                    seen.add(key_id)
                    descriptors.append(desc)
        return tuple(descriptors)

    @property
    def failures(self) -> tuple[str, ...]:
        """Return each failure as the one line a transcript shows, ``origin: why``."""
        return tuple(f"{origin}: {why}" for origin, why in self.failed)

    def find(self, name: str, kind: type[_T]) -> _T | None:
        """Return the service under ``name``, or ``None`` when no loaded plugin provides it.

        For what the application can do without: the plan panel has nothing to show when nobody keeps a
        plan. A service that exists but is the wrong type is still an error, because that is a plugin
        bug and not an absence.
        """
        return lookup(self.services, name, kind)

    def service(self, name: str, kind: type[_T]) -> _T:
        """Return the service under ``name``, checked to be a ``kind``.

        Raises:
            LookupError: When nothing provides it; a plugin that failed to load provides nothing, and
                the message says which service is missing.
            TypeError: When the name is taken by an object of another type.
        """
        return require(self.services, name, kind)

    def agent_extensions(self, build: AgentBuild | None = None) -> tuple[AgentExtension, ...]:
        """Return the extensions the plugins hand the agent, in registration order.

        Args:
            build: What exists while the agent is being built. Factories are called with it; without it
                (outside a build) only the extensions registered whole are returned.
        """
        if build is not None and build.plugins is None:
            build = replace(build, plugins=self)
        built = (contribution.build(build) for contribution in self.contributed)
        return tuple(extension for extension in built if extension is not None)

    def export_child(self, child: ChildSession) -> dict[str, dict[str, Any]]:
        """Snapshot inheritable state under exact plugin identities, rejecting invalid JSON."""
        state = {}
        for plugin in self.plugins:
            exported = plugin.export_child(child)
            if exported is not None:
                state[plugin.name] = exported
        return validate_child_state(state)

    def child_extensions(self, child: ChildSession) -> tuple[AgentExtension, ...]:
        """Build one child's extensions, refusing duplicate names rather than picking a backend."""
        extensions = tuple(extension for plugin in self.plugins for extension in plugin.child_extensions(child))
        names = [extension.name for extension in extensions]
        if len(set(names)) != len(names):
            raise ValueError("Plugins supplied duplicate child extension names")
        return extensions

    @property
    def plugins(self) -> tuple[Plugin[Any], ...]:
        """Return the loaded plugins, in the order the host will call them."""
        return self.host.plugins if self.host is not None else ()

    async def aclose(self) -> None:
        """Release what each loaded plugin holds beyond a turn, newest first.

        Newest means the reverse of the order they were activated in, not the reverse of the hook order: priorities
        decide who sees a hook first, not who borrowed from whom. One that borrows from an earlier plugin closes
        before it. A plugin that raises is logged and the others still close, which is what keeps an installation
        with one broken plugin from leaving its other connections open at exit.
        """
        order = self.host.activation if self.host is not None else ()
        for plugin in reversed(order):
            try:
                await plugin.aclose()
            except Exception as error:  # noqa: BLE001 - one plugin must not stop the others closing
                logger.warning("plugins.close_failed", extra={"plugin": plugin.name, "error": repr(error)})

    @property
    def extensions(self) -> tuple[PluginExtension, ...]:
        """Return the one extension to register, or nothing when no plugin loaded."""
        return (self.host,) if self.host is not None else ()
