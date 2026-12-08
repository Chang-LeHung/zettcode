"""Run a broker daemon on the Claude Agent SDK's streaming client."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SdkMcpTool,
    create_sdk_mcp_server,
    get_session_info,
    tool,
)
from claude_agent_sdk.types import SystemPromptPreset

from zettcode.broker.external import ExternalError, ExternalSession
from zettcode.broker.models import Incoming, Receipt, SendError
from zettcode.broker.protocol import KIND_ZETTCODE, MAX_TEXT
from zettcode.messaging.relayed import Relayed
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER, MODES
from zettcode.sdk.types import DIRECT_EMPTY, DIRECT_FAILED, DIRECT_UNFINISHED
from zettcode.wire import HARNESS_CLAUDE_CODE

from .run import BEAT_SECONDS, EXIT_OK, MAX_WAITING, _failed, _stop_on_signals
from .state import Registry, State

if TYPE_CHECKING:
    from .run import Options

_TOOL_NAMES = ("list_sessions", "list_groups", "send_message")
_TOOL_PREFIX = "mcp__zettcode__"
_INTERRUPT_TIMEOUT = 15.0


def _tool_result(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": error}


class ClaudeDaemon:
    """One broker identity, a bounded priority inbox, and one reader of the SDK result stream."""

    def __init__(self, options: Options, session_id: str) -> None:
        self.options = options
        self.record = Registry().record(options.workspace, session_id, create=True)
        title = options.title or options.name or "Claude Code"
        self.broker = ExternalSession(
            session_id,
            title,
            workspace=str(options.workspace),
            kind=KIND_ZETTCODE,
            harness=HARNESS_CLAUDE_CODE,
            direct=True,
            on_message=self.take,
        )
        self.initial = State(
            session_id=session_id,
            workspace=str(options.workspace),
            pid=os.getpid(),
            status="starting",
            token=options.token,
            started_at=time.time(),
            model=options.model,
            title=title,
            name=options.name,
            permission="deny",
            system_prompt=options.system_prompt,
            parent_session_id=options.parent_session_id,
            harness=HARNESS_CLAUDE_CODE,
        )
        self.stopping = asyncio.Event()
        self.stream_failed = False
        self.accepting = False
        self.ready = asyncio.Event()
        self.steer = asyncio.Event()
        self.priority: deque[Incoming] = deque()
        self.followups: deque[Incoming] = deque()
        self.active: Incoming | None = None

    def take(self, message: Incoming) -> Receipt:
        """Accept a delivery without blocking the broker loop."""
        if self.stopping.is_set() or self.stream_failed:
            return Receipt(False, "this daemon is stopping")
        if not self.accepting:
            return Receipt(False, "this daemon is still starting", busy=True)
        if len(self.priority) + len(self.followups) >= MAX_WAITING:
            return Receipt(False, "this daemon's inbox is full", busy=True)
        busy = self.active is not None or self.ready.is_set()
        if message.mode == MODE_STEER and busy:
            self.priority.append(message)
            if self.active is not None:
                self.steer.set()
        else:
            self.followups.append(message)
        self.ready.set()
        # A steer is queued for a *new* turn, not injected into the current request.
        return Receipt(True, disposition="queued" if busy else "started")

    def tools(self) -> list[SdkMcpTool[Any]]:
        """Offer only the local broker's messaging tools, carrying forward the active message's hop count."""

        @tool("list_sessions", "List the sessions reachable through the local ZettCode broker.", {})
        async def list_sessions(_args: dict[str, Any]) -> dict[str, Any]:
            return _tool_result(json.dumps([peer.to_wire() for peer in self.broker.roster]))

        @tool("list_groups", "List the broker group chats you belong to.", {})
        async def list_groups(_args: dict[str, Any]) -> dict[str, Any]:
            return _tool_result(json.dumps([group.name for group in self.broker.groups]))

        @tool(
            "send_message",
            "Send a message to one session (to) or one group (group). Use mode=steer to change a busy agent's task.",
            {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "group": {"type": "string"},
                    "message": {"type": "string"},
                    "mode": {"enum": list(MODES)},
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        )
        async def send_message(args: dict[str, Any]) -> dict[str, Any]:
            target, group, text = args.get("to", ""), args.get("group", ""), args.get("message", "")
            mode = args.get("mode", MODE_FOLLOWUP)
            if (
                not all(isinstance(value, str) for value in (target, group, text, mode))
                or bool(target.strip()) == bool(group.strip())
                or not text.strip()
                or mode not in MODES
            ):
                return _tool_result(
                    "Provide exactly one of to/group, a nonblank message, and steer or followup.", error=True
                )
            if self.stopping.is_set() or self.active is None:
                return _tool_result("No active turn.", error=True)
            try:
                if group.strip():
                    sent = await self.broker.send_group(
                        group.strip().removeprefix("#"), text, mode=mode, hops=self.active.hops
                    )
                    return _tool_result(
                        json.dumps(
                            {
                                "delivered": [(peer.handle, disposition) for peer, disposition in sent.delivered],
                                "failed": sent.failed,
                            }
                        )
                    )
                delivery = await self.broker.send(target.strip(), text, mode=mode, hops=self.active.hops)
                return _tool_result(f"{delivery.to.handle}: {delivery.disposition}")
            except (ExternalError, SendError) as error:
                return _tool_result(str(error), error=True)

        return [list_sessions, list_groups, send_message]

    def mark(self, status: str, *, starting: bool = False) -> None:
        """Preserve live name/title edits and the stop request as the record is refreshed."""

        def update(current: State | None) -> State:
            if starting:
                if self.record.is_live(current):
                    raise RuntimeError("the Claude Code daemon is already running or starting")
                if current is not None and current.remove:
                    raise RuntimeError(
                        "a kill is removing this Claude Code daemon record; finish the kill before resuming"
                    )
                # Publish the claim and heartbeat under the same record lock. A second child must see both.
                self.record.beat()
                state = self.initial
            else:
                if current is None or current.token != self.options.token:
                    raise RuntimeError("the Claude Code daemon record was replaced")
                self.record.beat()
                state = current
            return replace(
                state,
                status=status,
                broker=self.broker.connected,
                work_started_at=(state.work_started_at or time.time()) if status == "working" else None,
            )

        self.record.change(update, wait=0)
        if self.record.state is not None and self.record.state.title:
            self.broker.title = self.record.state.title

    async def heartbeat(self) -> None:
        while not self.stopping.is_set():
            await asyncio.sleep(BEAT_SECONDS)
            if not self.stopping.is_set():
                await self.report("working" if self.active is not None else "idle")

    async def report(self, status: str) -> None:
        try:
            self.mark(status)
        except OSError as error:
            self.record.log(f"could not refresh daemon state: {error}")
        await self.broker.set_status(status)

    async def tell(self, message: Incoming, text: str) -> None:
        try:
            if message.sender.session_id.startswith("external:"):
                return
            await self.broker.reply(message, text[:MAX_TEXT])
        except (ExternalError, SendError) as error:
            self.record.log(f"could not reply to {message.sender.handle}: {error}")

    async def work(self, client: ClaudeSDKClient) -> None:
        """Never send the next query until the prior reader and its interrupt have both finished."""
        while not self.stopping.is_set():
            await self.ready.wait()
            self.active = message = (self.priority or self.followups).popleft()
            self.steer.clear()
            if not self.priority and not self.followups:
                self.ready.clear()
            await self.report("working")
            self.record.log(f"turn from {message.sender.handle} ({message.via})")
            try:
                result, interrupted = await self.turn(client, message)
                if interrupted:
                    self.record.log("turn interrupted by steering")
                    if message.direct:
                        await self.tell(message, DIRECT_UNFINISHED)
                elif result.is_error:
                    self.record.log(f"Claude Code turn failed: {result.subtype}")
                    await self.tell(message, f"{DIRECT_FAILED}{result.result or result.subtype}"[:500])
                elif message.direct:
                    await self.tell(message, result.result or DIRECT_EMPTY)
            except Exception as error:  # noqa: BLE001 - stream alignment is unknown; do not send another query
                self.stream_failed = True
                self.record.log(f"Claude Code stream failed: {type(error).__name__}: {error}")
                await self.tell(message, f"{DIRECT_FAILED}Claude Code connection lost; resume the daemon to retry.")
                for pending in (*self.priority, *self.followups):
                    await self.tell(pending, f"{DIRECT_FAILED}Claude Code connection lost before this message ran.")
                return
            finally:
                self.active = None
            if not self.ready.is_set():
                await self.report("idle")

    async def turn(self, client: ClaudeSDKClient, message: Incoming) -> tuple[ResultMessage, bool]:
        await client.query(_prompt(message))
        result = asyncio.create_task(_result(client))
        steer = asyncio.create_task(self.steer.wait())
        try:
            await asyncio.wait((steer, result), return_when=asyncio.FIRST_COMPLETED)
            if result.done():
                return result.result(), False
            # The control reply alone does not delimit the model response. Drain the old turn to its ResultMessage
            # as well; if either is missing we cannot safely send another prompt on this stream.
            await asyncio.wait_for(client.interrupt(), _INTERRUPT_TIMEOUT)
            return await asyncio.wait_for(result, _INTERRUPT_TIMEOUT), True
        finally:
            for task in (steer, result):
                if not task.done():
                    task.cancel()
            await asyncio.gather(steer, result, return_exceptions=True)


def _prompt(message: Incoming) -> str | AsyncIterator[dict[str, Any]]:
    if message.direct:
        return _image_prompt(message) if message.images else message.text
    return Relayed(
        message.sender.session_id, message.sender.handle, message.text, message.via, message.hops, group=message.group
    ).framed()


async def _image_prompt(message: Incoming) -> AsyncIterator[dict[str, Any]]:
    content = [{"type": "image", "source": {"type": "base64", **image.to_wire()}} for image in message.images]
    yield {
        "type": "user",
        "message": {"role": "user", "content": [*content, {"type": "text", "text": message.text}]},
        "parent_tool_use_id": None,
    }


async def _result(client: ClaudeSDKClient) -> ResultMessage:
    async for event in client.receive_messages():
        if isinstance(event, ResultMessage):
            return event
    raise RuntimeError("Claude Code closed its stream without a result")


def _claude_options(daemon: ClaudeDaemon, *, resume: bool) -> ClaudeAgentOptions:
    options = daemon.options
    session_id = daemon.initial.session_id
    instructions = (
        "Use the ZettCode broker tools for messages to other sessions. Do not send unsolicited acknowledgments."
    )
    if options.system_prompt:
        instructions += "\n\n" + options.system_prompt
    system_prompt: SystemPromptPreset = {"type": "preset", "preset": "claude_code", "append": instructions}
    return ClaudeAgentOptions(
        cwd=options.workspace,
        model=options.model,
        session_id=None if resume else session_id,
        resume=session_id if resume else None,
        setting_sources=[],
        tools=[],
        permission_mode="dontAsk",
        strict_mcp_config=True,
        system_prompt=system_prompt,
        mcp_servers={"zettcode": create_sdk_mcp_server("zettcode", tools=daemon.tools())},
        allowed_tools=[_TOOL_PREFIX + name for name in _TOOL_NAMES],
    )


async def serve_claude(options: Options) -> int:
    """Own the Claude streaming client and broker connection for one detached process."""
    session_id = str(uuid4()) if options.session is None else options.session
    try:
        if str(UUID(session_id)) != session_id or options.parent_session_id == session_id:
            return _failed("invalid Claude Code session or parent id")
    except ValueError:
        return _failed("Claude Code resume needs the daemon's exact UUID")
    if options.permission != "deny":
        return _failed("Claude Code daemons only support --permission deny")
    daemon = ClaudeDaemon(options, session_id)
    _stop_on_signals(daemon.stopping)
    try:
        daemon.mark("starting", starting=True)
        resume = (
            options.session is not None and get_session_info(session_id, directory=str(options.workspace)) is not None
        )
        client = ClaudeSDKClient(options=_claude_options(daemon, resume=resume))
        # The SDK connection owns AnyIO task groups: connect and disconnect in this same task.
        async with daemon.broker, contextlib.AsyncExitStack() as stack:
            stack.push_async_callback(client.disconnect)
            await client.connect()
            if daemon.stopping.is_set():
                return EXIT_OK
            daemon.mark("idle")
            daemon.accepting = True
            worker = asyncio.create_task(daemon.work(client))
            beat = asyncio.create_task(daemon.heartbeat())
            stop = asyncio.create_task(daemon.stopping.wait())
            try:
                await asyncio.wait((worker, beat, stop), return_when=asyncio.FIRST_COMPLETED)
                for task in (worker, beat):
                    if task.done():
                        task.result()
                if not daemon.stopping.is_set():
                    return _failed(
                        "Claude Code daemon stopped after losing its conversation stream; resume it to retry"
                    )
            finally:
                daemon.stopping.set()
                for pending_task in (worker, beat, stop):
                    pending_task.cancel()
                await asyncio.gather(worker, beat, stop, return_exceptions=True)
        return EXIT_OK
    except Exception as error:  # noqa: BLE001 - publish a startup or runtime failure where the daemon controller reads it
        daemon.record.log(f"Claude Code daemon: {type(error).__name__}: {error}")
        return _failed(str(error))
    finally:
        # The stop controller removes the record for `kill`; the child only releases its own heartbeat.
        daemon.record.end_owned_beat(options.token)
