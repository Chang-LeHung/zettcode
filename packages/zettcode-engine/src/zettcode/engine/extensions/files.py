"""The extensions that give an agent its file tools and its shell.

The tools themselves are in :mod:`zettcode.tools`; these register them for each request and tell the model
where it is working:

* :class:`FileTools` registers ``read``, ``glob`` and ``grep``, and with ``read_only`` off ``write_file`` and
  ``edit``. It is what a read-only subagent, or one that may edit, is given. A subagent has no shell, so searching
  is a tool of its own there.
* :class:`CodingBundle` is the main agent's: ``read``, ``write_file`` and ``edit``, followed by ``bash``. It has no
  ``glob`` or ``grep``, because it has a shell: ``rg``, ``grep`` and ``find`` do that work, and run through the same
  permission level as any other command.

Neither offers ``read_file``: that is the text-only reader
:class:`~zettcode.engine.extensions.capabilities.ModelCapabilities` puts in the place of ``read`` for a model that
does not take images.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from zett_agent.agent import AgentRunContext
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.base import AgentExtension
from zett_agent.messages import SystemMessage
from zett_agent.tools.base import AgentTool

from zettcode.tools.boundary import Boundary
from zettcode.tools.files import edit, glob, grep, read, write_file
from zettcode.tools.shell import SESSION_ENV, shell_environment, shell_output_sink, shell_tool

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zett_agent.extensions.base import ToolCallNext
    from zett_agent.messages import ToolCall
    from zett_agent.tools.base import ToolResult

#: Custom event name for bounded live tool output previews while a shell command runs.
TOOL_PROGRESS = "zettcode.tool_progress"
#: Upper bound on one live tool-progress payload in characters.
MAX_TOOL_PROGRESS = 2048

__all__ = ["CodingBundle", "FileTools", "MAX_TOOL_PROGRESS", "TOOL_PROGRESS", "file_tools"]


def file_tools(*, read_only: bool, search: bool = True) -> tuple[AgentTool, ...]:
    """Return the file tools for one mode.

    Args:
        read_only: Offer only the tools that read; otherwise ``write_file`` and ``edit`` too.
        search: Offer ``glob`` and ``grep``. An agent with a shell leaves them out and searches with it.
    """
    reading: tuple[AgentTool, ...] = (read, glob, grep) if search else (read,)
    return reading if read_only else (*reading, write_file, edit)


class FileTools(AgentExtension):
    """Register the file tools, and say which directory their relative paths start from.

    The directory is looked up at every request, since the shell can change it between two of them.
    """

    def __init__(self, *, read_only: bool = False, search: bool = True) -> None:
        """Choose the mode: ``read_only`` keeps the tools that change a file out of the agent's hands."""
        self.read_only = read_only
        self.search = search

    @property
    def tools(self) -> tuple[AgentTool, ...]:
        """Return the tools of the configured mode."""
        return file_tools(read_only=self.read_only, search=self.search)

    async def on_tool(self, context: AgentRunContext) -> None:
        """Register this extension's tools for the request."""
        for registered in self.tools:
            context.register_tool(registered)

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        """Hand ``bash``'s subprocess this run's exact ID, without changing the process environment.

        The overlay belongs to this tool task, so a parent and a child working at once each give their own
        command the right answer. A shell that starts a daemon hands the marker on until that daemon starts,
        where the marker is cleared so the daemon's own shell supplies the daemon's ID.
        """
        if call.name != "bash":
            return await call_next()

        async def emit_progress(output: str) -> None:
            bounded = output[-MAX_TOOL_PROGRESS:] if len(output) > MAX_TOOL_PROGRESS else output
            if bounded:
                await context.emit(
                    AgentEvent(
                        AgentEventType.CUSTOM,
                        context.session_id,
                        name=TOOL_PROGRESS,
                        payload={"call_id": call.id, "output": bounded},
                    )
                )

        with shell_environment({SESSION_ENV: context.session_id}), shell_output_sink(emit_progress):
            return await call_next()

    def _environment(self, directory: Path) -> str:
        """Describe the directory every relative path is taken from."""
        return (
            "# Filesystem environment\n"
            f"Current working directory: {json.dumps(str(directory), ensure_ascii=False)}.\n"
            "Relative filesystem paths are resolved from this directory. Absolute paths are also allowed."
        )

    async def on_state(self, context: AgentRunContext) -> None:
        """Put the request's working directory among the system messages."""
        instructions = [item for item in context.state.messages if isinstance(item, SystemMessage)]
        environment = self._environment(Path.cwd().resolve())
        context.add_message(SystemMessage(content=environment), index=len(instructions))


class CodingBundle(FileTools):
    """The main agent's tools: read, write and edit, then the shell, in the working directory the shell starts in.

    There is no ``glob`` or ``grep``: the shell searches. With a ``boundary`` the shell tool runs each command inside
    the sandbox whenever the boundary says so; without one every command runs as it was given.
    """

    def __init__(self, boundary: Boundary | None = None) -> None:
        """Build the shell tool once, over the boundary that decides how it runs."""
        super().__init__(read_only=False, search=False)
        self._shell = shell_tool(boundary)

    @property
    def tools(self) -> tuple[AgentTool, ...]:
        """Return ``read``, ``write_file`` and ``edit``, followed by ``bash``."""
        return (*file_tools(read_only=False, search=False), self._shell)

    def _environment(self, directory: Path) -> str:
        """Add that commands start in the same directory and where their session ID comes from."""
        return (
            f"{super()._environment(directory)}\n"
            "Shell commands run from this directory. Their environment carries this session's exact ID as "
            "`ZETTCODE_SESSION_ID`, so `daemon spawn --parent-session-id self` and "
            "`message send --to self` target this session."
        )
