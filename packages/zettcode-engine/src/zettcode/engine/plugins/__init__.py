"""The engine's plugin support: the base class, the context, the loader, and the switches.

Uses PEP 562 lazy module attributes so lightweight submodules such as
:mod:`zettcode.engine.plugins.cli` can be imported before the boot frame without
eagerly loading ``config``, ``zett_agent``, or extension modules.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - static type checking only
    from .children import CHILD_STATE, ChildSession
    from .cli import CliOption, installed_options
    from .context import PluginContext
    from .extension import PluginExtension
    from .llm import ModelAccess
    from .loader import (
        PLUGIN_ENTRY_POINT_GROUP,
        TERMINAL_ENTRY_POINT_GROUP,
        Loader,
        installed_entry_points,
        load_plugins,
    )
    from .mixins import (
        PluginAgentMixin,
        PluginEventMixin,
        PluginMaintenanceMixin,
        PluginMiddlewareMixin,
        PluginModelMixin,
        PluginRunMixin,
        PluginSetupMixin,
        PluginToolMixin,
        PluginTurnMixin,
    )
    from .plugin import Plugin, Plugins, PluginSetting
    from .services import (
        LLM,
        PLUGIN_AGENT,
        PLUGIN_CLI,
        PLUGIN_COMMANDS,
        PLUGIN_CONFIG,
        PLUGIN_SETTINGS,
        PLUGIN_TUI,
        PLUGIN_WORKSPACE,
    )
    from .settings import PluginSettings, PluginSettingSpec, SettingDescriptor
    from .state import (
        AgentBuild,
        ChildSharedPolicy,
        Contribution,
        ExtensionFactory,
        child_shared_policy,
        tag_child_shared,
    )
    from .switches import PluginEntry, applied, catalog, off_names, set_enabled, set_many
    from .triggers import Trigger, TriggerEvent, TriggerHost, TriggerScope, TriggerState, TriggerStatus

_EXPORTS: dict[str, tuple[str, str]] = {
    "CHILD_STATE": (".children", "CHILD_STATE"),
    "ChildSession": (".children", "ChildSession"),
    "CliOption": (".cli", "CliOption"),
    "installed_options": (".cli", "installed_options"),
    "PluginContext": (".context", "PluginContext"),
    "PluginExtension": (".extension", "PluginExtension"),
    "ModelAccess": (".llm", "ModelAccess"),
    "PLUGIN_ENTRY_POINT_GROUP": (".loader", "PLUGIN_ENTRY_POINT_GROUP"),
    "TERMINAL_ENTRY_POINT_GROUP": (".loader", "TERMINAL_ENTRY_POINT_GROUP"),
    "Loader": (".loader", "Loader"),
    "installed_entry_points": (".loader", "installed_entry_points"),
    "load_plugins": (".loader", "load_plugins"),
    "PluginAgentMixin": (".mixins", "PluginAgentMixin"),
    "PluginEventMixin": (".mixins", "PluginEventMixin"),
    "PluginMaintenanceMixin": (".mixins", "PluginMaintenanceMixin"),
    "PluginMiddlewareMixin": (".mixins", "PluginMiddlewareMixin"),
    "PluginModelMixin": (".mixins", "PluginModelMixin"),
    "PluginRunMixin": (".mixins", "PluginRunMixin"),
    "PluginSetupMixin": (".mixins", "PluginSetupMixin"),
    "PluginToolMixin": (".mixins", "PluginToolMixin"),
    "PluginTurnMixin": (".mixins", "PluginTurnMixin"),
    "Plugin": (".plugin", "Plugin"),
    "Plugins": (".plugin", "Plugins"),
    "PluginSetting": (".plugin", "PluginSetting"),
    "LLM": (".services", "LLM"),
    "PLUGIN_AGENT": (".services", "PLUGIN_AGENT"),
    "PLUGIN_CLI": (".services", "PLUGIN_CLI"),
    "PLUGIN_COMMANDS": (".services", "PLUGIN_COMMANDS"),
    "PLUGIN_CONFIG": (".services", "PLUGIN_CONFIG"),
    "PLUGIN_SETTINGS": (".services", "PLUGIN_SETTINGS"),
    "PLUGIN_TUI": (".services", "PLUGIN_TUI"),
    "PLUGIN_WORKSPACE": (".services", "PLUGIN_WORKSPACE"),
    "PluginSettings": (".settings", "PluginSettings"),
    "PluginSettingSpec": (".settings", "PluginSettingSpec"),
    "SettingDescriptor": (".settings", "SettingDescriptor"),
    "AgentBuild": (".state", "AgentBuild"),
    "ChildSharedPolicy": (".state", "ChildSharedPolicy"),
    "Contribution": (".state", "Contribution"),
    "ExtensionFactory": (".state", "ExtensionFactory"),
    "child_shared_policy": (".state", "child_shared_policy"),
    "tag_child_shared": (".state", "tag_child_shared"),
    "PluginEntry": (".switches", "PluginEntry"),
    "applied": (".switches", "applied"),
    "catalog": (".switches", "catalog"),
    "off_names": (".switches", "off_names"),
    "set_enabled": (".switches", "set_enabled"),
    "set_many": (".switches", "set_many"),
    "Trigger": (".triggers", "Trigger"),
    "TriggerEvent": (".triggers", "TriggerEvent"),
    "TriggerHost": (".triggers", "TriggerHost"),
    "TriggerScope": (".triggers", "TriggerScope"),
    "TriggerState": (".triggers", "TriggerState"),
    "TriggerStatus": (".triggers", "TriggerStatus"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *__all__])


__all__ = [
    "CHILD_STATE",
    "ChildSession",
    "PLUGIN_ENTRY_POINT_GROUP",
    "TERMINAL_ENTRY_POINT_GROUP",
    "LLM",
    "ModelAccess",
    "CliOption",
    "PLUGIN_CLI",
    "installed_options",
    "PLUGIN_AGENT",
    "PLUGIN_COMMANDS",
    "PLUGIN_CONFIG",
    "PLUGIN_SETTINGS",
    "PLUGIN_TUI",
    "PLUGIN_WORKSPACE",
    "AgentBuild",
    "ChildSharedPolicy",
    "Plugin",
    "PluginContext",
    "Contribution",
    "ExtensionFactory",
    "Loader",
    "PluginAgentMixin",
    "PluginEventMixin",
    "PluginExtension",
    "PluginMaintenanceMixin",
    "PluginMiddlewareMixin",
    "PluginModelMixin",
    "PluginRunMixin",
    "PluginSetupMixin",
    "PluginToolMixin",
    "PluginTurnMixin",
    "Plugins",
    "PluginEntry",
    "PluginSetting",
    "PluginSettingSpec",
    "PluginSettings",
    "SettingDescriptor",
    "child_shared_policy",
    "tag_child_shared",
    "Trigger",
    "TriggerEvent",
    "TriggerHost",
    "TriggerScope",
    "TriggerState",
    "TriggerStatus",
    "applied",
    "catalog",
    "installed_entry_points",
    "load_plugins",
    "off_names",
    "set_enabled",
    "set_many",
]
