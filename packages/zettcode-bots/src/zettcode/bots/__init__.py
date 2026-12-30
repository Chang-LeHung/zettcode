"""Built-in Bot orchestration plugin: roles, mode-gated tools, right-hand tasks panel, and ``/bot`` management."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - static type checking only
    from .connections_page import BotConnectionsPage
    from .extension import BotOrchestratorExtension
    from .panel import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
    from .plugin import BotsAgentPlugin
    from .presenters import BotToolsPresenter
    from .roles import (
        BUILTIN_BOT_ROLES,
        CUSTOM_ROLE_NAME,
        DEBUGGER_ROLE,
        IMPLEMENTER_ROLE,
        MAINTAINER_ROLE,
        ORCHESTRATOR_ROLE,
        REVIEWER_ROLE,
        find_builtin_role,
    )
    from .runtime import get_bot_coordinator, reset_bot_coordinator, set_bot_coordinator
    from .tui_plugin import BotsSidebarSectionProvider, BotsTuiPlugin

_EXPORTS: dict[str, tuple[str, str]] = {
    "BotConnectionsPage": (".connections_page", "BotConnectionsPage"),
    "BotOrchestratorExtension": (".extension", "BotOrchestratorExtension"),
    "BotTaskDetailWidget": (".panel", "BotTaskDetailWidget"),
    "BotTasksPanel": (".panel", "BotTasksPanel"),
    "BotTasksWidget": (".panel", "BotTasksWidget"),
    "BotsAgentPlugin": (".plugin", "BotsAgentPlugin"),
    "BotToolsPresenter": (".presenters", "BotToolsPresenter"),
    "BUILTIN_BOT_ROLES": (".roles", "BUILTIN_BOT_ROLES"),
    "CUSTOM_ROLE_NAME": (".roles", "CUSTOM_ROLE_NAME"),
    "DEBUGGER_ROLE": (".roles", "DEBUGGER_ROLE"),
    "IMPLEMENTER_ROLE": (".roles", "IMPLEMENTER_ROLE"),
    "MAINTAINER_ROLE": (".roles", "MAINTAINER_ROLE"),
    "ORCHESTRATOR_ROLE": (".roles", "ORCHESTRATOR_ROLE"),
    "REVIEWER_ROLE": (".roles", "REVIEWER_ROLE"),
    "find_builtin_role": (".roles", "find_builtin_role"),
    "get_bot_coordinator": (".runtime", "get_bot_coordinator"),
    "reset_bot_coordinator": (".runtime", "reset_bot_coordinator"),
    "set_bot_coordinator": (".runtime", "set_bot_coordinator"),
    "BotsSidebarSectionProvider": (".tui_plugin", "BotsSidebarSectionProvider"),
    "BotsTuiPlugin": (".tui_plugin", "BotsTuiPlugin"),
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
    "BUILTIN_BOT_ROLES",
    "CUSTOM_ROLE_NAME",
    "DEBUGGER_ROLE",
    "IMPLEMENTER_ROLE",
    "MAINTAINER_ROLE",
    "ORCHESTRATOR_ROLE",
    "REVIEWER_ROLE",
    "BotConnectionsPage",
    "BotOrchestratorExtension",
    "BotTaskDetailWidget",
    "BotTasksPanel",
    "BotTasksWidget",
    "BotToolsPresenter",
    "BotsAgentPlugin",
    "BotsSidebarSectionProvider",
    "BotsTuiPlugin",
    "find_builtin_role",
    "get_bot_coordinator",
    "reset_bot_coordinator",
    "set_bot_coordinator",
]
