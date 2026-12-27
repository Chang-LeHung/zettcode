"""Names of the core plugins the program cannot run without.

Keeping these tuples in a zero-dependency leaf module lets the CLI inspect
required plugins (for ``zettcode plugin list`` / ``disable``) without importing
the agent runtime or ``zettcode.sdk.builtins``.
"""

from __future__ import annotations

#: Agent plugins that compose the core runtime and cannot be disabled.
REQUIRED_AGENT_NAMES: tuple[str, ...] = (
    "coding",
    "commandline",
    "capabilities",
    "subagents",
    "shell-permission",
    "session-log",
    "usage-tracking",
    "context-tracking",
    "side-questions",
    "self-compaction",
    "compaction",
)

#: Terminal-only plugins the shell cannot run without.
REQUIRED_TUI_PLUGINS: tuple[str, ...] = ("shell", "turn-line", "presenters", "help", "commands")

#: Every plugin name the program refuses to disable via ``[plugins] disable``.
REQUIRED_NAMES: tuple[str, ...] = (*REQUIRED_AGENT_NAMES, *REQUIRED_TUI_PLUGINS)
