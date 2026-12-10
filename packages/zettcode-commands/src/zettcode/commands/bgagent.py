"""A plain slash-command plugin that asks the agent to hand a task to a daemon."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

from zettcode.plugin_api import PlainCommandContext, Plugin, PluginContext, TextCommandResult, TurnCommandResult


class BackgroundAgent(Plugin[PluginContext]):
    """Register a turn preset, without owning process startup or the agent's run loop."""

    name = "bgagent"
    description = "Delegate tasks to background daemons"
    LEVELS = {"full": "full", "safe": "safe", "ask": "safe"}

    def activate(self, ctx: PluginContext) -> None:
        """Offer the same command in terminal and headless clients."""
        for name, usage in (("/bgagent", "prompt"), ("/daemon", "task")):
            alias = " (alias for /bgagent)" if name == "/daemon" else ""
            ctx.commands.register(
                name,
                f"delegate a task to a background daemon{alias}: {name} <{usage}>",
                self.delegate,
                when_busy="queue",
            )

    def delegate(self, context: PlainCommandContext) -> TextCommandResult | TurnCommandResult:
        """Return only words; the ordinary agent turn owns all process and messaging work."""
        task = context.argument.strip()
        if not task:
            raise ValueError("Usage: /bgagent <prompt>")
        level = self.LEVELS.get(context.level)
        if level is None:
            return TextCommandResult(notification="/bgagent needs shell access to start a daemon; no task was sent.")
        command = self.command()
        prompt = (
            "Delegate the task below to a background daemon, rather than doing it in this conversation or using "
            "a coding subagent. This is a request to start background work, not just to describe how.\n\n"
            "Choose a short, unique name that says what the daemon will do. Start one in this session's workspace "
            "with the following command, replacing BG_NAME with that name (quote shell arguments as needed):\n\n"
            f"    {command} spawn --name BG_NAME --permission {level}\n\n"
            'Take the session id it prints. Send the task with `send_message(to="<session id>", message=...)`. '
            "The daemon cannot see this conversation: include the original task below, the workspace, relevant "
            "context, constraints and acceptance checks. Tell it to implement the task, run appropriate checks, "
            "preserve unrelated work, and send its result or concrete blocker back to this session with "
            "`send_message`. Do not grant permissions beyond this session or add commits, pushes, releases or "
            "destructive actions the task did not request.\n\n"
            "After the handoff, tell the user the daemon's name, session id and assigned task. Leave it running "
            "and return without waiting for the task to finish. If starting or messaging fails, report the "
            "concrete failure; do not claim the task was sent or silently do it here.\n\n"
            f"Task (preserve the user's requirements):\n{task}"
        )
        return TurnCommandResult(prompt=prompt, shown=f"/bgagent {task}")

    @staticmethod
    def command() -> str:
        """Name this installation's interpreter, with platform-appropriate shell quoting."""
        argv = [sys.executable, "-m", "zettcode.daemon"]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
