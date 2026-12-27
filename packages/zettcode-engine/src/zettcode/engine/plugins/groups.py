"""The group a plugin registers everything a front end shares into.

``ctx.agent`` is the one group every process has: an extension the model runs, a model provider, a kind of ``@``
resource, or an object other parts look up. The context keeps the registries; this is the name a plugin writes, and the
place a later addition lands — so the context does not grow a method per feature.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

from zettcode.engine.service_contracts import (
    CONTEXT_PAGE,
    CONTEXT_REPORT,
    SESSION_STORE,
    USAGE_LEDGER,
    ContextPageService,
    ContextReportService,
    SessionStoreService,
    UsageLedgerService,
)
from zettcode.providers import ProvidedModel, Provider
from zettcode.session_mode import BotRole

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Iterable

    from zett_agent.extensions.base import AgentExtension

    from .context import PluginContext
    from .state import ChildSharedPolicy, Contribution, ExtensionFactory
    from .triggers import Trigger, TriggerHandler, TriggerRegistration

_T = TypeVar("_T")


class AgentGroups:
    """What every front end has: the agent's own extensions, providers, ``@`` resources and services.

    Args:
        context: The context these registrations accumulate in.
    """

    def __init__(self, context: PluginContext) -> None:
        self._context = context

    @property
    def extensions(self) -> tuple[Contribution, ...]:
        """Return the extensions registered so far, in registration order."""
        return self._context.extensions

    @property
    def mentions(self) -> tuple[object, ...]:
        """Return the ``@`` resource providers registered so far."""
        return tuple(self._context.mentions)

    @property
    def providers(self) -> tuple[object, ...]:
        """Return the model providers registered so far, in registration order."""
        return tuple(self._context.providers)

    def register_extension(
        self,
        extension: AgentExtension,
        *,
        child_shared: ChildSharedPolicy = True,
    ) -> AgentExtension:
        """Hand the agent one extension of the plugin's own."""
        return self._context.register_extension(extension, child_shared=child_shared)

    def register_extension_factory(
        self,
        name: str,
        factory: ExtensionFactory,
        *,
        child_shared: ChildSharedPolicy = True,
    ) -> None:
        """Hand the agent an extension built when the agent is built, not when the plugin activates."""
        return self._context.register_extension_factory(name, factory, child_shared=child_shared)

    def contribute(self, point: str, key: str, value: Any) -> Any:
        """Register ``value`` under a generic contribution ``(point, key)``."""
        return self._context.contribute(point, key, value)

    def register_provider(self, provider: Provider) -> Provider:
        """Describe a host and the models it serves, so ``/model`` offers them."""
        return self._context.register_provider(provider)

    def register_model(self, provider: str | Provider, model: ProvidedModel) -> ProvidedModel:
        """Offer one more model at a provider this plugin registered."""
        return self._context.register_model(provider, model)

    def register_models(self, provider: str | Provider, models: Iterable[ProvidedModel]) -> tuple[ProvidedModel, ...]:
        """Offer several more models at one provider this plugin registered."""
        return self._context.register_models(provider, models)

    def register_mention(self, provider: object) -> object:
        """Register one kind of ``@`` resource the composer can offer."""
        return self._context.register_mention(provider)  # type: ignore[arg-type]

    @property
    def triggers(self) -> tuple[TriggerRegistration, ...]:
        """Return the triggers registered so far, in registration order."""
        return self._context.triggers

    def register_trigger(self, trigger: Trigger, handler: TriggerHandler) -> Trigger:
        """Register a watcher that starts work when its event happens, once per process or once per machine."""
        return self._context.register_trigger(trigger, handler)

    @property
    def bot_roles(self) -> tuple[BotRole, ...]:
        """Return the Bot role templates registered so far, in registration order."""
        return self._context.bot_roles

    def register_bot_role(self, role: BotRole) -> BotRole:
        """Register a reusable Bot role template (prompt and worker defaults)."""
        return self._context.register_bot_role(role)

    def provide(self, name: str, service: object) -> object:
        """Make an object findable by name, for other parts of the application."""
        return self._context.provide(name, service)

    def service(self, name: str, kind: type[_T]) -> _T:
        """Return the object available under ``name``, checked to be a ``kind``."""
        return self._context.service(name, kind)

    def find(self, name: str, kind: type[_T]) -> _T | None:
        """Return the object under ``name``, or ``None`` when there is none."""
        return self._context.find(name, kind)

    def session_store_service(self) -> SessionStoreService | None:
        """Return the runtime's session-store service, or ``None`` when it is not provided."""
        return self.find(SESSION_STORE, SessionStoreService)  # type: ignore[type-abstract]

    def usage_ledger_service(self) -> UsageLedgerService | None:
        """Return the runtime's usage-ledger service, or ``None`` when it is not provided."""
        return self.find(USAGE_LEDGER, UsageLedgerService)  # type: ignore[type-abstract]

    def context_page_service(self) -> ContextPageService | None:
        """Return the runtime's context-page service, or ``None`` when it is not provided."""
        return self.find(CONTEXT_PAGE, ContextPageService)  # type: ignore[type-abstract]

    def context_report_service(self) -> ContextReportService | None:
        """Return the runtime's context-report service, or ``None`` when it is not provided."""
        return self.find(CONTEXT_REPORT, ContextReportService)  # type: ignore[type-abstract]
