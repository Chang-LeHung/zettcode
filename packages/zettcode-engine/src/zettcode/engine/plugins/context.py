"""What a plugin receives when it activates: ``ctx``, and the groups it registers into.

The context is the plugin's only channel to the application. It exposes the resolved configuration, and three groups:
``ctx.agent`` for what every front end has (extensions, providers, ``@`` providers, services), ``ctx.commands`` for
plain commands that say nothing about a UI, and ``ctx.tui`` for what only the terminal can hold — ``None`` everywhere
else. The context itself keeps the accumulated registrations; the groups are the stable names a plugin writes
against, so what is added later lands in a group rather than in another method on the context.

The terminal's own group is :class:`zettcode.app.plugins.groups.TuiGroups`; the engine cannot name it, since the
terminal is a layer above this one, which is why the attribute is untyped here and documented instead.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from zettcode.plugin_tui import TuiGroup
from zettcode.providers import ProvidedModel, Provider
from zettcode.session_mode import BotRole

from ..provided import model_from
from .commands import CommandGroups, PlainCommand, PlainHandler
from .groups import AgentGroups
from .services import (
    PLUGIN_AGENT,
    PLUGIN_COMMANDS,
    PLUGIN_CONFIG,
    PLUGIN_SETTINGS,
    PLUGIN_TUI,
    PLUGIN_WORKSPACE,
    lookup,
    require,
)
from .settings import PluginSettings
from .state import ChildSharedPolicy, Contribution, ExtensionFactory
from .triggers import Trigger, TriggerHandler, TriggerRegistration, check_name

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    from collections.abc import Iterable, Mapping

    from zett_agent.extensions.base import AgentExtension

    from zettcode.config import ZettCodeConfig
    from zettcode.mention import MentionProvider

_T = TypeVar("_T")

#: Names the context owns; a plugin may read them but not replace them.
_CONTEXT_SERVICES = frozenset(
    {PLUGIN_AGENT, PLUGIN_COMMANDS, PLUGIN_CONFIG, PLUGIN_SETTINGS, PLUGIN_TUI, PLUGIN_WORKSPACE}
)


class PluginContext:
    """What a plugin is handed when it activates, and the groups it registers into.

    The container is the plugin's only channel to the application: it exposes the resolved configuration, and
    collects what the plugin registers. They are accumulated here rather than returned, so a plugin can decide what
    to register from the configuration it is given.
    """

    def __init__(self, config: ZettCodeConfig, services: Mapping[str, object] | None = None, *, name: str = "") -> None:
        """Keep the resolved settings and open empty registries.

        Args:
            config: The resolved settings.
            services: What is already findable by name: the objects the runtime hands over, and what the
                plugins loaded before this one provided. Read with :meth:`service` and :meth:`find`.
            name: The plugin this context belongs to, which is the name its ``[plugins.<name>]`` table is written
                under. The loader passes it; a test that builds a context by hand may leave it out.
        """
        self._config = config
        self._workspace = config.workspace
        #: The keys this plugin reads from the configuration, and the defaults it gives them.
        plugin_tables = getattr(config, "plugin_settings", None)
        self._settings = PluginSettings(
            name,
            plugin_tables.get(name) if name and plugin_tables else None,
            tables=getattr(config, "config_tables", None),
            plugin_tables=plugin_tables,
        )
        #: What every front end has: extensions, providers, ``@`` providers and services.
        self._agent = AgentGroups(self)
        #: Plain commands: text and a toast, no widget and no shell.
        self._commands = CommandGroups()
        self._available: dict[str, object] = {
            **(services if services is not None else {}),
            PLUGIN_AGENT: self._agent,
            PLUGIN_COMMANDS: self._commands,
            PLUGIN_CONFIG: self._config,
            PLUGIN_WORKSPACE: self._workspace,
            PLUGIN_SETTINGS: self._settings,
        }
        self._mentions: list[MentionProvider] = []
        self._providers: list[Provider] = []
        #: Every name a model is shown by that is taken: the file's entries, and the provided models registered here.
        self._model_names: set[str] = {model.shown_name for model in config.models}
        self._extensions: list[Contribution] = []
        self._services: dict[str, object] = {}
        self._triggers: list[TriggerRegistration] = []
        self._bot_roles: list[BotRole] = []
        self._contributions: dict[str, dict[str, Any]] = {}

    @property
    def config(self) -> ZettCodeConfig:
        """Return the resolved settings, the same object as the ``PLUGIN_CONFIG`` service."""
        return self.service(PLUGIN_CONFIG, object)  # type: ignore[return-value]

    @property
    def workspace(self) -> Path:
        """Return the directory the session works in, the same object as the ``PLUGIN_WORKSPACE`` service."""
        return self.service(PLUGIN_WORKSPACE, Path)

    @property
    def settings(self) -> PluginSettings:
        """Return this plugin's settings, the same object as the ``PLUGIN_SETTINGS`` service."""
        return self.service(PLUGIN_SETTINGS, PluginSettings)

    @property
    def agent(self) -> AgentGroups:
        """Return the agent group, the same object as the ``PLUGIN_AGENT`` service."""
        return self.service(PLUGIN_AGENT, AgentGroups)

    @property
    def commands(self) -> CommandGroups:
        """Return the plain-command group, the same object as the ``PLUGIN_COMMANDS`` service."""
        return self.service(PLUGIN_COMMANDS, CommandGroups)

    @property
    def tui(self) -> TuiGroup | None:
        """Return the terminal's group, or ``None`` in a process without a screen.

        The loader attaches it once, before the plugin activates; a plugin reads it and never replaces it.
        :class:`zettcode.app.plugins.groups.TuiGroups` is the implementation.
        """
        group = self.find(PLUGIN_TUI, object)
        return group if isinstance(group, TuiGroup) else None

    def attach_tui(self, group: TuiGroup) -> None:
        """Give this context its terminal group; the terminal's loader is the caller."""
        self._available[PLUGIN_TUI] = group

    @property
    def extensions(self) -> tuple[Contribution, ...]:
        """Return the agent extensions registered so far, in registration order."""
        return tuple(self._extensions)

    @property
    def services(self) -> dict[str, object]:
        """Return a copy of the services provided so far, by name."""
        return dict(self._services)

    @property
    def mentions(self) -> tuple[MentionProvider, ...]:
        """Return the ``@`` resource providers registered so far."""
        return tuple(self._mentions)

    @property
    def providers(self) -> tuple[Provider, ...]:
        """Return the model providers registered so far, in registration order."""
        return tuple(self._providers)

    def register_provider(self, provider: Provider) -> Provider:
        """Describe a host and the models it serves, so ``/model`` offers them.

        The models are usable as soon as the plugin is accepted: the runtime turns each one into the entry a
        request is built from, with the token read from the variable the provider names. Nothing is called or
        connected to here.

        Args:
            provider: The host and its models. Its ``name`` must be unique across the application.

        Returns:
            The registered provider, in case the plugin wants to keep it.

        Raises:
            ValueError: When the name is registered already, a model cannot form an entry, or two models would be
                shown by one name.
        """
        if not isinstance(provider, Provider):
            raise ValueError("A provider must be a zettcode.providers.Provider")
        if provider.name in {existing.name for existing in self._providers}:
            raise ValueError(f"Provider already registered: {provider.name}")
        self._claim_models(provider, provider.models)
        self._providers.append(provider)
        return provider

    def register_model(self, provider: str | Provider, model: ProvidedModel) -> ProvidedModel:
        """Offer one more model at a provider this plugin has registered.

        This is the same as putting it in the provider's ``models`` when the provider is registered; it is for a
        plugin that learns about a model after describing its host.

        Args:
            provider: The provider, or the name of one this plugin registered.
            model: The model it serves.

        Returns:
            The model, in case the plugin wants to keep it.

        Raises:
            ValueError: When there is no such provider, the model cannot form an entry, or its name is taken.
        """
        if not isinstance(model, ProvidedModel):
            raise ValueError("A model must be a zettcode.providers.ProvidedModel")
        target = self._provider(provider)
        self._claim_models(target, (model,))
        self._providers[self._providers.index(target)] = replace(target, models=(*target.models, model))
        return model

    def register_models(self, provider: str | Provider, models: Iterable[ProvidedModel]) -> tuple[ProvidedModel, ...]:
        """Offer several more models at one provider; see :meth:`register_model`."""
        offered = tuple(models)
        if any(not isinstance(model, ProvidedModel) for model in offered):
            raise ValueError("A model must be a zettcode.providers.ProvidedModel")
        target = self._provider(provider)
        self._claim_models(target, offered)
        self._providers[self._providers.index(target)] = replace(target, models=(*target.models, *offered))
        return offered

    def _provider(self, provider: str | Provider) -> Provider:
        """Return a provider this plugin registered, by name or by a handle it was given.

        A handle is matched by name, not by value: every registration stores a copy with one more model, so the
        object a plugin kept from :meth:`register_provider` is equal to the stored one only until the first model
        is added. Its name is what stays true.
        """
        name = provider.name if isinstance(provider, Provider) else provider
        found = next((existing for existing in self._providers if existing.name == name), None)
        if found is None:
            raise ValueError(f"Provider is not registered by this plugin: {name}")
        return found

    def _claim_models(self, provider: Provider, models: Iterable[ProvidedModel]) -> None:
        """Refuse a model that cannot form an entry, or one whose shown name is taken.

        The entry is built only to be thrown away: it is the configuration's own rules that decide whether a model
        is usable, so this cannot drift from what a request would accept. Every model is checked before any name is
        claimed, so a refusal leaves nothing of the provider behind for the next plugin to trip over.
        """
        offered = tuple(models)
        for model in offered:
            model_from(provider, model)
        claimed = set(self._model_names)
        for model in offered:
            name = model.shown_name
            if name in claimed:
                raise ValueError(f"A model is already shown as {name!r}")
            claimed.add(name)
        self._model_names = claimed

    def register_extension(
        self,
        extension: AgentExtension,
        *,
        child_shared: ChildSharedPolicy = True,
    ) -> AgentExtension:
        """Hand the agent one ``zett-agent`` extension of the plugin's own.

        Use this when the plugin is, or wraps, a whole extension rather than a set of hooks: the
        agent receives it as a separate extension, ordered by the priority it declares and, among
        equals, by registration order, exactly as if the application had listed it itself. The hook
        methods on :class:`~zettcode.engine.plugins.Plugin` are the other route, for a plugin that only
        needs to watch a stage; they run inside the one host extension.

        Args:
            extension: The extension to add. Its ``name`` must be unique among the agent's
                extensions; a clash fails the plugin when it loads.
            child_shared: Whether a ``coding`` subagent inherits this extension from its parent
                (a boolean or a predicate over :class:`~zettcode.config.ZettCodeConfig`). Defaults to
                ``True`` so third-party capabilities reach children unless they opt out.

        Returns:
            The extension, in case the plugin wants to keep it.

        Raises:
            ValueError: When the name is blank or this plugin already registered it.
        """
        name = getattr(extension, "name", "")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("An extension must have a non-empty name")
        self._claim_extension(name)
        self._extensions.append(Contribution(name, extension=extension, child_shared=child_shared))
        return extension

    def register_extension_factory(
        self,
        name: str,
        factory: ExtensionFactory,
        *,
        child_shared: ChildSharedPolicy = True,
    ) -> None:
        """Hand the agent an extension that is built when the agent is, not when the plugin activates.

        Use it for an extension that needs something only a running agent has (the provider it starts
        on), or that is costly to import: a plugin activates while the shell is still being drawn, so
        importing a large module there delays the first frame. The factory is called with an
        :class:`~zettcode.engine.plugins.AgentBuild` after the imports the runtime warms up have finished,
        and may return ``None`` for a run that has nothing to add. Where the extension lands in the
        order is where it was registered, as for :meth:`register_extension`.

        Args:
            name: The name of the extension the factory builds, given up front so that a clash is
                caught when the plugin loads. A factory that builds it under another name fails the build.
            factory: Called once per agent build.
            child_shared: Whether a ``coding`` subagent inherits the built extension from its parent
                (a boolean or a predicate over :class:`~zettcode.config.ZettCodeConfig`). Defaults to ``True``.

        Raises:
            ValueError: When the name is blank or this plugin already registered it.
        """
        if not name.strip():
            raise ValueError("An extension must have a non-empty name")
        self._claim_extension(name)
        self._extensions.append(Contribution(name, factory=factory, child_shared=child_shared))

    def _claim_extension(self, name: str) -> None:
        """Refuse an extension name this plugin has already registered."""
        if any(existing.name == name for existing in self._extensions):
            raise ValueError(f"Extension already registered: {name}")

    def service(self, name: str, kind: type[_T]) -> _T:
        """Return an object another part of the application or an earlier plugin made available.

        This is how a plugin gets hold of the state it builds on: the session's permission policy, the
        session store, or a service a plugin loaded before it provided. Order matters, because only
        what is already there can be found.

        Raises:
            LookupError: When nothing is available under the name.
            TypeError: When what is there is not a ``kind``.
        """
        return require({**self._available, **self._services}, name, kind)

    def find(self, name: str, kind: type[_T]) -> _T | None:
        """Return the object available under ``name``, or ``None`` when there is none (see :meth:`service`)."""
        return lookup({**self._available, **self._services}, name, kind)

    def inject(self, name: str, service: object) -> object:
        """Make an object available to the other plugins under ``name``; the same as :meth:`provide`.

        A plugin that lists this one in ``deps`` is activated after it and finds the object with :meth:`service`.
        What the object is, and how it is used, is for the plugins to agree on: the loader only keeps the name
        unique and the order right.
        """
        return self.provide(name, service)

    def provide(self, name: str, service: object) -> object:
        """Register an object under a name, so other parts of the application can look it up.

        Use it when the plugin creates something that the shell or the runtime also needs to reach,
        for example the todo extension, whose plan the shell draws. The application looks it up with
        ``Plugins.service(name, kind)`` or ``Plugins.find(name, kind)``, so it needs no field of its
        own for it. This is separate from :meth:`register_extension`: that one gives the agent an
        extension to run, this one only makes an object findable. A plugin can provide an object
        it does not register with the agent, such as the todo extension while the tool is switched off.

        Args:
            name: Identity of the service; unique across the loaded plugins.
            service: The object itself.

        Returns:
            The service, in case the plugin wants to keep it.

        Raises:
            ValueError: When the name is blank or this plugin already provided it.
        """
        name = name.strip()
        if not name:
            raise ValueError("Service name cannot be empty")
        if name in self._services or name in _CONTEXT_SERVICES:
            raise ValueError(f"Service already provided: {name}")
        self._services[name] = service
        return service

    def register_mention(self, provider: MentionProvider) -> MentionProvider:
        """Register one kind of ``@`` resource the composer can offer.

        A provider lists candidates for the completion menu and expands a
        token into the text the model sees; the builtin provider offers skills,
        and a plugin adds its own kind the same way.

        Args:
            provider: Provider that owns one resource kind. Its ``kind`` must be
                unique across the application, because a token has no prefix to
                say which provider should resolve it.

        Returns:
            The registered provider, in case the plugin wants to keep it.

        Raises:
            ValueError: When the kind is blank or already registered.
        """
        kind = getattr(provider, "kind", "").strip()
        if not kind:
            raise ValueError("Mention provider kind cannot be empty")
        if kind in {existing.kind for existing in self._mentions}:
            raise ValueError(f"Mention provider already registered: {kind}")
        self._mentions.append(provider)
        return provider

    @property
    def triggers(self) -> tuple[TriggerRegistration, ...]:
        """Return the triggers registered so far, in registration order."""
        return tuple(self._triggers)

    def register_trigger(self, trigger: Trigger, handler: TriggerHandler) -> Trigger:
        """Register something that starts work when an event happens, and what to do when it does.

        The runtime starts the trigger with itself and stops it on close. Its
        :attr:`~zettcode.engine.plugins.triggers.Trigger.scope` decides how many run: one per process, or one on the
        whole machine (the process that holds a lock on a file; the others stand by and take over).

        Args:
            trigger: The watcher. Its ``name`` must be unique across the application.
            handler: Called with each :class:`~zettcode.engine.plugins.triggers.TriggerEvent`; plain or ``async``.
                What it raises costs only that event.

        Returns:
            The trigger, in case the plugin wants to keep it.

        Raises:
            ValueError: When the name is not a lowercase word, or this plugin already registered it.
        """
        name = check_name(trigger)
        if name in {existing.name for existing in self._triggers}:
            raise ValueError(f"Trigger already registered: {name}")
        self._triggers.append(TriggerRegistration(trigger, handler))
        return trigger

    @property
    def contributions(self) -> Mapping[str, Mapping[str, Any]]:
        """Return all generic contributions registered so far, grouped by contribution point."""
        return MappingProxyType(
            {point: MappingProxyType(dict(entries)) for point, entries in self._contributions.items()}
        )

    def contribute(self, point: str, key: str, value: Any) -> Any:
        """Register ``value`` under a named contribution ``(point, key)``.

        Allows plugins to declare extensible registry entries (role templates, panels, providers, hooks)
        without requiring a dedicated method on :class:`PluginContext` for every feature.

        Args:
            point: Non-empty contribution point identifier (e.g. ``"bot_roles"``).
            key: Non-empty unique key within ``point``.
            value: The contributed object.

        Returns:
            ``value``, in case the plugin wants to keep it.

        Raises:
            ValueError: When ``point`` or ``key`` is blank, or ``(point, key)`` is already registered
                by this plugin.
        """
        if not isinstance(point, str) or not point.strip():
            raise ValueError("Contribution point cannot be empty")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Contribution key cannot be empty")
        cleaned_point = point.strip()
        cleaned_key = key.strip()
        bucket = self._contributions.setdefault(cleaned_point, {})
        if cleaned_key in bucket:
            raise ValueError(f"Contribution already registered: {cleaned_point}:{cleaned_key}")
        bucket[cleaned_key] = value
        return value

    @property
    def bot_roles(self) -> tuple[BotRole, ...]:
        """Return the Bot role templates registered so far, in registration order."""
        return tuple(self._bot_roles)

    def register_bot_role(self, role: BotRole) -> BotRole:
        """Register a reusable Bot role template (prompt & worker defaults) by unique slug name."""
        if not isinstance(role, BotRole):
            raise ValueError("A Bot role must be a zettcode.session_mode.BotRole")
        if role.name in {existing.name for existing in self._bot_roles}:
            raise ValueError(f"Bot role already registered: {role.name}")
        self.contribute("bot_roles", role.name, role)
        self._bot_roles.append(role)
        return role

    def register_bot_command(
        self,
        name: str,
        summary: str,
        handler: PlainHandler,
        *,
        when_busy: str = "refuse",
        subcommands: tuple[object, ...] = (),
        external_visible: bool = False,
    ) -> PlainCommand:
        """Convenience shortcut to register a plain slash command scoped to ``mode="bot"`` sessions.

        Works across both terminal and headless front ends. Hidden from external harnesses unless
        ``external_visible=True`` is passed explicitly.
        """
        cleaned = name.strip()
        if cleaned and not cleaned.startswith("/"):
            cleaned = f"/{cleaned}"
        return self.commands.register_bot_command(
            cleaned,
            summary,
            handler,
            when_busy=when_busy,
            subcommands=subcommands,
            external_visible=external_visible,
        )
