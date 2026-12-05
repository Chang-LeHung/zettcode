"""ACP v1 stdio adapter for editor clients. The SDK owns execution and storage."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from acp import PROTOCOL_VERSION, Agent, RequestError, run_agent
from acp.interfaces import Client as Editor
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    ContentToolCallContent,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PermissionOption,
    PromptResponse,
    ResourceContentBlock,
    StopReason,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)

from zettcode.sdk import Client, Session
from zettcode.sdk.errors import ZettCodeError
from zettcode.sdk.events import (
    AnyEvent,
    ApprovalRequested,
    ModelStopped,
    QuestionAsked,
    ReasoningDelta,
    ServerToolFinished,
    ServerToolStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from zettcode.version import __version__

_LOG = logging.getLogger(__name__)


@dataclass
class _Turn:
    session_id: str
    task: asyncio.Task[PromptResponse]
    cancelled: bool = False
    #: Set by the prompt handler once it has released the connection, so the next request can wait for it.
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Updates:
    editor: Editor
    session_id: str
    active_tools: set[str] = field(default_factory=set)
    stop: StopReason = "end_turn"

    async def send(self, update: AgentMessageChunk | AgentThoughtChunk | ToolCallStart | ToolCallProgress) -> None:
        await self.editor.session_update(self.session_id, update)

    async def start(self, call_id: str, title: str, arguments: dict[str, object]) -> None:
        self.active_tools.add(call_id)
        await self.send(ToolCallStart(tool_call_id=call_id, title=title, status="in_progress", raw_input=arguments))

    async def finish(self, call_id: str, output: str, *, ok: bool) -> None:
        content = [ContentToolCallContent(content=TextContentBlock(text=output))]
        await self.send(ToolCallProgress(tool_call_id=call_id, status="completed" if ok else "failed", content=content))
        self.active_tools.discard(call_id)

    async def approve(self, event: ApprovalRequested) -> None:
        title = event.command if event.work_dir is None else f"{event.command} (in {event.work_dir})"
        try:
            response = await self.editor.request_permission(
                self.session_id,
                ToolCallUpdate(tool_call_id=event.call_id, title=title, kind="execute"),
                [
                    PermissionOption(option_id="allow", name="Allow once", kind="allow_once"),
                    PermissionOption(option_id="reject", name="Reject", kind="reject_once"),
                ],
            )
            if response.outcome.outcome == "selected" and response.outcome.option_id == "allow":
                event.approve()
        except Exception as exc:  # noqa: BLE001 - a malformed answer is a denial, not a failed turn
            # ``CancelledError`` is a ``BaseException``, so a cancelled request still unwinds the turn.
            _LOG.warning("The ACP client could not answer a permission request; denying it: %s", exc)
        finally:
            if not event.answered:
                event.deny()

    async def event(self, event: AnyEvent) -> None:
        match event:
            case TextDelta(text=text):
                await self.send(AgentMessageChunk(content=TextContentBlock(text=text)))
            case ReasoningDelta(text=text):
                await self.send(AgentThoughtChunk(content=TextContentBlock(text=text)))
            case ToolStarted() | ServerToolStarted():
                await self.start(event.call_id, event.name, event.arguments)
            case ToolFinished() | ServerToolFinished():
                if event.call_id not in self.active_tools:
                    await self.start(event.call_id, event.name, {})
                await self.finish(event.call_id, event.output, ok=event.ok)
            case ApprovalRequested():
                if event.call_id not in self.active_tools:
                    await self.start(event.call_id, "bash", {"command": event.command})
                await self.approve(event)
            case QuestionAsked():
                if not event.answered:
                    event.decline()
            case ModelStopped(reason="max_output" | "context_full"):
                self.stop = "max_tokens"
            case ModelStopped(reason="refusal"):
                self.stop = "refusal"


class ZettCodeAgent:
    """A single ACP connection with one workspace and one SDK turn at a time."""

    def __init__(self) -> None:
        self._editor: Editor
        self._initialized = False
        self._client: Client | None = None
        self._sessions: dict[str, Session] = {}
        self._turn: _Turn | None = None

    def on_connect(self, conn: Editor) -> None:
        self._editor = conn

    async def initialize(self, protocol_version: int, **kwargs: Any) -> InitializeResponse:
        self._initialized = True
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_info=Implementation(name="zettcode", title="ZettCode", version=__version__),
            agent_capabilities=AgentCapabilities(load_session=False),
        )

    async def new_session(self, cwd: str, **kwargs: Any) -> NewSessionResponse:
        if not self._initialized:
            raise RequestError(-32600, "Initialize the ACP connection first")
        if kwargs.get("mcp_servers"):
            raise RequestError(
                -32602,
                "This ACP preview does not connect editor-provided MCP servers; remove them from this agent in the "
                "editor (ZettCode's own MCP configuration still applies)",
            )
        if kwargs.get("additional_directories"):
            raise RequestError(
                -32602, "This ACP preview works in one workspace; additional directories are not supported"
            )
        if any(kwargs.get(key) for key in ("system_prompt", "config_options")):
            raise RequestError(-32602, "This ACP preview does not accept a system prompt or config options")
        path = Path(cwd)
        if not path.is_absolute() or not path.is_dir():
            raise RequestError(-32602, "cwd must be an existing absolute directory")
        path = path.resolve()
        if self._client is not None and self._client.workspace != path:
            raise RequestError(-32602, "ZettCode uses one workspace per ACP connection; start a new agent process")
        if await self._turn_running():
            raise RequestError(-32001, "A ZettCode turn is already running")
        try:
            if self._client is None:
                self._client = Client(path, ask_user_enabled=False)
            session = self._client.sessions.new()
        except ZettCodeError as exc:
            raise RequestError(-32001, str(exc)) from exc
        self._sessions[session.id] = session
        return NewSessionResponse(session_id=session.id)

    async def _turn_running(self) -> bool:
        """Whether a turn owns the connection; a cancelled one is awaited until it has let go of it."""
        while (turn := self._turn) is not None:
            if not turn.cancelled:
                return True
            await turn.finished.wait()
        return False

    async def prompt(self, session_id: str, prompt: list[object], **kwargs: Any) -> PromptResponse:
        session = self._sessions.get(session_id)
        if session is None:
            raise RequestError(-32602, "Unknown ACP session")
        if await self._turn_running():
            raise RequestError(-32001, "A ZettCode turn is already running")
        parts: list[str] = []
        for block in prompt:
            if isinstance(block, TextContentBlock):
                parts.append(block.text)
            elif isinstance(block, ResourceContentBlock):
                # Keep the URI intact, including for remote or non-file resources. Nothing is fetched implicitly.
                parts.append(f"Resource: {block.name} ({block.uri})")
            else:
                raise RequestError(-32602, "This ACP preview accepts text and resource links only")
        text = "\n\n".join(parts)
        if not text.strip():
            raise RequestError(-32602, "Prompt must contain text")
        updates = _Updates(self._editor, session_id)
        task = asyncio.create_task(self._run(session, text, updates))
        turn = self._turn = _Turn(session_id, task)
        try:
            return await task
        except asyncio.CancelledError:
            if not turn.cancelled:
                raise
            for call_id in sorted(updates.active_tools):
                await updates.finish(call_id, "Cancelled", ok=False)
            return PromptResponse(stop_reason="cancelled")
        except ZettCodeError as exc:
            for call_id in sorted(updates.active_tools):
                await updates.finish(call_id, "Turn failed", ok=False)
            raise RequestError(-32001, str(exc)) from exc
        finally:
            turn.finished.set()
            if self._turn is turn:
                self._turn = None

    @staticmethod
    async def _run(session: Session, text: str, updates: _Updates) -> PromptResponse:
        async with session.prompt(text, defer_answers=True) as run:
            async for event in run:
                await updates.event(event)
        return PromptResponse(stop_reason=updates.stop)

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        turn = self._turn
        if turn is not None and turn.session_id == session_id and not turn.cancelled and not turn.task.done():
            turn.cancelled = True
            turn.task.cancel()

    async def aclose(self) -> None:
        if (turn := self._turn) is not None:
            await self.cancel(turn.session_id)
            await asyncio.gather(turn.task, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()


async def _serve() -> None:
    agent = ZettCodeAgent()
    try:
        # The SDK router discovers only implemented handlers; its Protocol also names every optional handler.
        await run_agent(cast(Agent, agent))
    finally:
        await agent.aclose()


def _stdio_is_wrappable() -> bool:
    """Whether stdin and stdout are streams the POSIX stdio transport can wrap (a Windows console has its own readers)."""
    if sys.platform == "win32":
        return True
    try:
        modes = [os.fstat(fd).st_mode for fd in (0, 1)]
    except OSError:
        return False
    return all(stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode) for mode in modes)


def acp_program(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="zettcode acp", description="Serve ACP v1 over stdio (preview)").parse_args(argv)
    if not _stdio_is_wrappable():
        print(
            "zettcode acp speaks ACP over stdin and stdout pipes; start it from an ACP editor such as Zed",
            file=sys.stderr,
        )
        return 2
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        return 130
    return 0
