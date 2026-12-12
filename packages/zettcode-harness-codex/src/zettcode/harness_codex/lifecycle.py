"""Codex lifecycle adapter for explicit read-only, deny-escalation use."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

from openai_codex import CodexConfig, CodexError, CodexRpcError
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    ConfigReadResponse,
    ThreadResumeResponse,
    ThreadStartResponse,
    TurnStartResponse,
)
from openai_codex.models import AgentMessageDeltaNotification, ErrorNotification, ItemCompletedNotification
from openai_codex.types import JsonObject, TurnCompletedNotification, TurnStatus
from pydantic import ValidationError

from zettcode.harness import (
    AssistantText,
    Conversation,
    Harness,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnEvent,
)

from ._client import DenyClient
from .catalog import CODEX

# Ordinary sandboxed shell/read tools are still available. These settings suppress other integrations;
# they do not make the vendor process a tool-free or workspace-confined runtime.
_CONFIG = (
    'approval_policy="never"',
    'approvals_reviewer="user"',
    'sandbox_mode="read-only"',
    'web_search="disabled"',
    "features.hooks=false",
    "features.plugins=false",
    "features.apps=false",
    "features.browser_use=false",
    "features.computer_use=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.remote_plugin=false",
    "mcp_servers={}",
)
_DISABLED_FEATURES = tuple(
    setting.split(".", 1)[1].split("=", 1)[0] for setting in _CONFIG if setting.startswith("features.")
)
_T = TypeVar("_T")


async def _finish(task: asyncio.Task[_T]) -> _T:
    # A second cancellation must not leave the worker starting or closing a child in the background.
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break  # Retrieve the worker's result after giving caller cancellation priority.
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


class _Conversation(Conversation):
    def __init__(self, client: DenyClient, thread_id: str, workspace: Path) -> None:
        self._client = client
        self._thread_id = thread_id
        self._workspace = workspace
        self._starting: asyncio.Task[TurnStartResponse] | None = None
        self._interrupting: asyncio.Task[None] | None = None
        self._active = False
        self._finished = False
        self._closed = False

    @property
    def resume_handle(self) -> str:
        return self._thread_id

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        if self._closed:
            raise HarnessUnavailable("connection", "This Codex conversation is closed")
        if self._active or (self._interrupting is not None and not self._interrupting.done()):
            raise HarnessUnavailable("connection", "The previous Codex turn is still active")
        if prompt.images:
            raise HarnessUnavailable("configuration", "This Codex adapter supports text prompts only")
        params: JsonObject = {
            "cwd": str(self._workspace),
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        }
        self._active = True
        self._finished = False
        self._interrupting = None
        turn_id = None
        seen_items: set[str] = set()
        visible: list[str] = []
        failed = False
        self._client.expect_turn()
        self._starting = asyncio.create_task(
            asyncio.to_thread(self._client.turn_start, self._thread_id, prompt.text, params)
        )
        try:
            started = await asyncio.wait_for(asyncio.shield(self._starting), CODEX.startup_timeout)
            turn_id = started.turn.id
            self._client.confirm_turn(turn_id)
            while True:
                event = await asyncio.to_thread(self._client.next_turn_notification, turn_id)
                if self._client.protocol_error.is_set():
                    raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                payload = event.payload
                if event.method == "item/agentMessage/delta":
                    if (
                        not isinstance(payload, AgentMessageDeltaNotification)
                        or payload.thread_id != self._thread_id
                        or payload.turn_id != turn_id
                    ):
                        raise HarnessUnavailable("connection", "Codex returned text for another turn")
                    if payload.delta:
                        seen_items.add(payload.item_id)
                        visible.append(payload.delta)
                        yield AssistantText(payload.delta)
                elif isinstance(payload, ItemCompletedNotification) and isinstance(
                    item := payload.item.root, AgentMessageThreadItem
                ):
                    if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                        raise HarnessUnavailable("connection", "Codex returned a completed item for another turn")
                    if item.id not in seen_items and item.text:
                        seen_items.add(item.id)
                        visible.append(item.text)
                        yield AssistantText(item.text)
                elif event.method == "error":
                    if not isinstance(payload, ErrorNotification):
                        raise HarnessUnavailable("connection", "Codex returned an invalid error event")
                    failed |= not payload.will_retry
                elif event.method == "turn/completed":
                    if (
                        not isinstance(payload, TurnCompletedNotification)
                        or payload.thread_id != self._thread_id
                        or payload.turn.id != turn_id
                        or payload.turn.status not in (TurnStatus.completed, TurnStatus.interrupted, TurnStatus.failed)
                    ):
                        raise HarnessUnavailable("connection", "Codex returned an invalid terminal event")
                    self._finished = True
                    interrupted = payload.turn.status == TurnStatus.interrupted
                    if not interrupted and (failed or payload.turn.status == TurnStatus.failed or payload.turn.error):
                        self._closed = True
                        yield TurnEnd(
                            error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True
                        )
                    else:
                        for thread_item in payload.turn.items:
                            item = thread_item.root
                            if isinstance(item, AgentMessageThreadItem) and item.id not in seen_items and item.text:
                                seen_items.add(item.id)
                                visible.append(item.text)
                                yield AssistantText(item.text)
                        if self._client.protocol_error.is_set():
                            raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                        yield TurnEnd(text="".join(visible) or None, interrupted=interrupted)
                    return
        except (CodexError, OSError, ValidationError) as error:
            raise HarnessUnavailable("connection", "Codex lost its stream before completing the turn") from error
        finally:
            self._active = False
            if not self._finished:
                self._closed = True
            if turn_id is not None:
                self._client.unregister_turn_notifications(turn_id)
            # A cancelled caller waiting for turn/start leaves the worker to finish when open() closes.
            if self._finished:
                self._starting = None

    async def interrupt(self) -> None:
        if self._finished or self._closed or self._starting is None:
            return
        if self._interrupting is None:
            self._interrupting = asyncio.create_task(self._interrupt(self._starting))
        await asyncio.shield(self._interrupting)

    async def _interrupt(self, starting: asyncio.Task[TurnStartResponse]) -> None:
        try:
            turn_id = (await asyncio.shield(starting)).turn.id
            if not self._finished and not self._closed:
                await asyncio.to_thread(self._client.turn_interrupt, self._thread_id, turn_id)
        except (CodexError, OSError, ValidationError) as error:
            self._closed = True
            raise HarnessUnavailable("connection", "Codex did not acknowledge the interrupt") from error

    def _stop(self) -> None:
        self._closed = True
        for task in (self._starting, self._interrupting):
            if task is not None:
                task.add_done_callback(_retrieve_exception)


def _retrieve_exception(task: asyncio.Future[_T]) -> None:
    if not task.cancelled():
        task.exception()


class CodexHarness(Harness):
    """Open a Codex conversation with vendor-managed read-only tools and no escalation."""

    id = CODEX.id
    title = CODEX.title
    capabilities = CODEX.capabilities

    def _client(self, workspace: Path) -> DenyClient:
        return DenyClient(CodexConfig(cwd=str(workspace), config_overrides=_CONFIG, experimental_api=False))

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        if not options.vendor_managed_tools:
            raise HarnessUnavailable("configuration", "Codex read-only still requires opt-in to vendor-managed tools")
        if (
            options.tools
            or options.request_approval is not None
            or options.operator_approval
            or options.request_question is not None
        ):
            raise HarnessUnavailable("configuration", "This Codex adapter does not support host tools or interactions")
        if options.resuming or options.has_turns or options.resume_handle is not None:
            if not options.resume_handle or not options.resume_handle.strip():
                raise HarnessUnavailable("configuration", "No Codex resume handle; refusing to create a replacement")
            handle = options.resume_handle
        else:
            handle = None
        workspace = options.workspace.resolve()
        client = self._client(workspace)
        params: JsonObject = {
            "cwd": str(workspace),
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
        }
        if options.model is not None:
            params["model"] = options.model
        if options.instructions is not None:
            params["developerInstructions"] = options.instructions
        starting = asyncio.create_task(asyncio.to_thread(client.start))
        conversation = None
        closing: asyncio.Task[None] | None = None
        loop = asyncio.get_running_loop()

        async def close() -> None:
            if not starting.done():
                try:
                    await asyncio.shield(starting)
                except Exception:
                    pass  # A failed start can still have launched the subprocess.
            await asyncio.to_thread(client.close)

        def begin_close() -> asyncio.Task[None]:
            nonlocal closing
            if closing is None:
                closing = asyncio.create_task(close())
            return closing

        def on_protocol_error() -> None:
            loop.call_soon_threadsafe(begin_close)

        def initialize_thread() -> ThreadStartResponse | ThreadResumeResponse:
            client.initialize()
            config = client.request(
                "config/read", {"cwd": str(workspace)}, response_model=ConfigReadResponse
            ).config.model_dump(mode="json")
            features = config.get("features")
            if (
                config.get("mcp_servers") != {}
                or config.get("web_search") != "disabled"
                or not isinstance(features, dict)
                or any(features.get(feature) is not False for feature in _DISABLED_FEATURES)
            ):
                raise HarnessUnavailable("permission", "Codex did not confirm the required integration restrictions")
            return client.thread_start(params) if handle is None else client.thread_resume(handle, params)

        client.on_protocol_error = on_protocol_error
        try:
            try:
                await _finish(starting)
                opened = await asyncio.wait_for(asyncio.to_thread(initialize_thread), CODEX.startup_timeout - 5)
            except asyncio.TimeoutError as error:
                raise HarnessUnavailable("connection", "Codex App Server did not open a thread in time") from error
            except CodexRpcError as error:
                message = (
                    "Codex could not open a thread" if handle is None else "Codex could not resume the saved thread"
                )
                raise HarnessUnavailable("configuration", message) from error
            except (CodexError, OSError, ValidationError) as error:
                raise HarnessUnavailable("connection", "Could not open the Codex App Server connection") from error
            sandbox = opened.sandbox.root
            if (
                getattr(opened.approval_policy.root, "value", None) != "never"
                or opened.approvals_reviewer.value != "user"
                or sandbox.type != "readOnly"
                or sandbox.network_access is not False
            ):
                raise HarnessUnavailable("permission", "Codex did not confirm read-only, deny-escalation policy")
            thread = opened.thread
            if (
                not thread.id
                or (handle is not None and thread.id != handle)
                or Path(opened.cwd.root).resolve() != workspace
                or Path(thread.cwd.root).resolve() != workspace
                or thread.status.root.type != "idle"
            ):
                raise HarnessUnavailable("connection", "Codex did not return the expected idle thread and workspace")
            if client.protocol_error.is_set():
                raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
            client.thread_id = thread.id
            conversation = _Conversation(client, thread.id, workspace)
            yield conversation
        finally:
            if conversation is not None:
                conversation._stop()
            await _finish(begin_close())
            client.on_protocol_error = None
