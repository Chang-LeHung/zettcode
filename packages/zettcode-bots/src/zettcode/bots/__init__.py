"""Built-in Bot orchestration plugin: roles, mode-gated tools, right-hand tasks panel, and ``/bot`` management."""

from __future__ import annotations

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
