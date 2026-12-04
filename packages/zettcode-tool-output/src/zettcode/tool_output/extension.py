"""Capture a shell command's streams directly in the session's output directory."""

from __future__ import annotations

from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension, ToolCallNext
from zett_agent.messages import ToolCall
from zett_agent.tools.base import ToolResult

from zettcode.engine.storage import KEPT_OUTPUT, SessionStore


class ToolOutputExtension(AgentExtension):
    """Scope the shell's capture directory to the session that owns the call."""

    def __init__(self, store: SessionStore) -> None:
        self._store = store

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        if call.name != "bash":
            return await call_next()

        # Loading the plugin must not import the shell tool and its schema machinery at startup.
        from zettcode.engine.plugins.environment import shell_output_directory

        directory = None
        session_id = context.config.session_id
        if isinstance(session_id, str):
            try:
                directory = self._store.session_dir(session_id) / KEPT_OUTPUT
            except ValueError:
                pass  # With no usable session the shell falls back to system temporary storage.
        with shell_output_directory(directory):
            return await call_next()
