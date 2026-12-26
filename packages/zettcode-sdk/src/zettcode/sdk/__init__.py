"""The ZettCode SDK: the coding agent, driven from code.

Everything the terminal application does with the agent is available here without a terminal: send a prompt and read
the result, stream the events of a run, answer shell approvals and questions the model asks, switch model, reasoning
effort and permission level, keep several conversations, resume an interrupted request, compact, measure the
context, export, and read the history. It runs the same agent, tools, plugins, MCP servers, skills, project
instructions and session store as the terminal.

One prompt, no ceremony::

    import zettcode.sdk as zc

    result = await zc.prompt("summarize the README", workspace=".", permission="deny")
    print(result.text)

A conversation, with progress and a rule for shell commands::

    async with zc.Client(".", permission="safe") as client:
        async with client.prompt("make the tests pass", on_approval=zc.approve_commands("pytest")) as run:
            async for event in run:
                match event:
                    case zc.TextDelta(text=text):
                        print(text, end="")
                    case zc.ToolStarted(name=name):
                        print(f"\\n[{name}]")
        print(run.result.usage.total_tokens, "tokens")
        followup = await client.prompt("and explain what you changed")     # awaiting it gives the result

Importing this package costs nothing: the names below load their module the first time they are used, and the
agent itself is loaded when a :class:`Client` is made. Only what a program reaches for every day is listed here; the
rest is in the submodules, which are just as light to import:

* :mod:`zettcode.sdk.events` — the other events (``Steered``, ``ModelStopped``, ``Notice``, ``UsageUpdated``,
  ``CompactionStarted``/``CompactionFinished``, ``RawEvent``) and ``AnyEvent`` for annotations.
* :mod:`zettcode.sdk.types` — ``ModelInfo``, ``SessionInfo``, ``Message``, ``ToolRecord``, ``ContextReport``,
  ``Compaction``, ``ResumeInfo`` and the other values the methods return.
* :mod:`zettcode.sdk.history` — ``HistorySource``, ``NativeHistory`` and ``HistoryPage`` for reading local history.
* :mod:`zettcode.sdk.errors` — every error; they all derive from :class:`ZettCodeError`.
* :mod:`zettcode.sdk.handlers` — ``ApprovalHandler``/``QuestionHandler`` for annotations.

Nothing here starts a terminal, joins the broker that lets terminal sessions message each other, or checks for a
release.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - for type checkers and editors; at runtime the names load on first use
    from .bot_runner import BotCoordinator
    from .bot_tasks import BotTask, BotTaskStore
    from .bots import BotRecord, BotRegistry
    from .client import Client, prompt, prompt_sync
    from .errors import (
        BotNotFoundError,
        BotTaskNotFoundError,
        ConfigurationError,
        RunError,
        WorktreeError,
        ZettCodeError,
    )
    from .events import (
        ApprovalRequested,
        Finished,
        QuestionAsked,
        ReasoningDelta,
        SubagentActivity,
        TextDelta,
        ToolFinished,
        ToolProgress,
        ToolStarted,
    )
    from .handlers import approve_all, approve_commands, deny_all
    from .models import add_model, available_models, list_models, remove_model, update_model
    from .session import NodeCursor, NodePage, RunStream, Session, TreeNode
    from .types import (
        CacheMode,
        DayTotals,
        HarnessEntry,
        HarnessPreview,
        HarnessRepository,
        Image,
        IncomingMessage,
        MentionInfo,
        ModelCheck,
        ModelTotals,
        PluginEntry,
        Receipt,
        RunResult,
        SessionStatsInfo,
        SessionTotals,
        StoredSession,
        TaskInfo,
        Totals,
        Usage,
        WorkspaceUsage,
    )
    from .worktrees import WorktreeInfo, WorktreeManager

#: Where each public name lives. The package resolves a name by importing only that module.
_EXPORTS: dict[str, str] = {
    "Client": ".client",
    "prompt": ".client",
    "prompt_sync": ".client",
    "Session": ".session",
    "TreeNode": ".session",
    "NodeCursor": ".session",
    "NodePage": ".session",
    "RunStream": ".session",
    "RunResult": ".types",
    "TurnCommandResult": ".commands",
    "TextCommandResult": ".commands",
    "PlainCommandContext": ".commands",
    "PlainCommand": ".commands",
    "Usage": ".types",
    "Image": ".types",
    "IncomingMessage": ".types",
    "Receipt": ".types",
    "MentionInfo": ".types",
    "PluginEntry": ".types",
    "HarnessEntry": ".types",
    "HarnessPreview": ".types",
    "HarnessRepository": ".types",
    "CacheMode": ".types",
    "DayTotals": ".types",
    "ModelCheck": ".types",
    "ModelTotals": ".types",
    "SessionStatsInfo": ".types",
    "SessionTotals": ".types",
    "StoredSession": ".types",
    "TaskInfo": ".types",
    "Totals": ".types",
    "WorkspaceUsage": ".types",
    "TextDelta": ".events",
    "ReasoningDelta": ".events",
    "SubagentActivity": ".events",
    "ToolProgress": ".events",
    "ToolStarted": ".events",
    "ServerToolStarted": ".events",
    "ServerToolFinished": ".events",
    "ToolFinished": ".events",
    "ApprovalRequested": ".events",
    "QuestionAsked": ".events",
    "Finished": ".events",
    "approve_all": ".handlers",
    "approve_commands": ".handlers",
    "deny_all": ".handlers",
    "ZettCodeError": ".errors",
    "BotNotFoundError": ".errors",
    "BotTaskNotFoundError": ".errors",
    "WorktreeError": ".errors",
    "ConfigurationError": ".errors",
    "RunError": ".errors",
    "BotRecord": ".bots",
    "BotRegistry": ".bots",
    "BotTask": ".bot_tasks",
    "BotTaskStore": ".bot_tasks",
    "BotCoordinator": ".bot_runner",
    "WorktreeInfo": ".worktrees",
    "WorktreeManager": ".worktrees",
    "add_model": ".models",
    "available_models": ".models",
    "list_models": ".models",
    "remove_model": ".models",
    "update_model": ".models",
}

#: Kept literal so linters and editors can read it; a test checks it names exactly the keys of ``_EXPORTS``.
__all__ = [
    "ApprovalRequested",
    "BotCoordinator",
    "BotNotFoundError",
    "BotRecord",
    "BotRegistry",
    "BotTask",
    "BotTaskNotFoundError",
    "BotTaskStore",
    "CacheMode",
    "Client",
    "ConfigurationError",
    "DayTotals",
    "Finished",
    "Image",
    "IncomingMessage",
    "HarnessEntry",
    "HarnessPreview",
    "HarnessRepository",
    "MentionInfo",
    "PluginEntry",
    "ModelCheck",
    "ModelTotals",
    "QuestionAsked",
    "ReasoningDelta",
    "Receipt",
    "RunError",
    "RunResult",
    "TurnCommandResult",
    "TextCommandResult",
    "PlainCommandContext",
    "PlainCommand",
    "RunStream",
    "ServerToolFinished",
    "ServerToolStarted",
    "Session",
    "SessionStatsInfo",
    "SessionTotals",
    "StoredSession",
    "SubagentActivity",
    "TaskInfo",
    "TextDelta",
    "ToolFinished",
    "ToolProgress",
    "ToolStarted",
    "Totals",
    "TreeNode",
    "NodeCursor",
    "NodePage",
    "Usage",
    "WorkspaceUsage",
    "WorktreeError",
    "WorktreeInfo",
    "WorktreeManager",
    "ZettCodeError",
    "add_model",
    "approve_all",
    "approve_commands",
    "available_models",
    "deny_all",
    "list_models",
    "prompt",
    "prompt_sync",
    "remove_model",
    "update_model",
]


def __getattr__(name: str) -> Any:
    """Load a public name's module on first use, and keep the name so the lookup happens once."""
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the public names, so completion shows them without loading anything."""
    return sorted({*globals(), *_EXPORTS})
