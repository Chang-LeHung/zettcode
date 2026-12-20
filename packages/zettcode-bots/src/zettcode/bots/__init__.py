"""Built-in Bot orchestration plugin: roles, mode-gated tools, right-hand tasks panel, and ``/bot`` management."""

from __future__ import annotations

from .extension import BotOrchestratorExtension
from .panel import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
from .plugin import BotsAgentPlugin
from .roles import BUILTIN_BOT_ROLES, ORCHESTRATOR_ROLE, REVIEWER_ROLE, find_builtin_role
from .runtime import get_bot_coordinator, reset_bot_coordinator, set_bot_coordinator
from .tui_plugin import BotsTuiPlugin

__all__ = [
    "BUILTIN_BOT_ROLES",
    "ORCHESTRATOR_ROLE",
    "REVIEWER_ROLE",
    "BotOrchestratorExtension",
    "BotTaskDetailWidget",
    "BotTasksPanel",
    "BotTasksWidget",
    "BotsAgentPlugin",
    "BotsTuiPlugin",
    "find_builtin_role",
    "get_bot_coordinator",
    "reset_bot_coordinator",
    "set_bot_coordinator",
]
