"""The FastAPI application: the endpoints, the error shapes, and the one run in progress.

Every endpoint is a thin move on the SDK. What this module owns is the contract: which status a failure becomes, what
a stream frame looks like, and that a second prompt while one runs is refused rather than queued.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import tempfile
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from zettcode.sdk.errors import (
    BotNotFoundError,
    BotTaskNotFoundError,
    ConfigurationError,
    NothingToDoError,
    RunError,
    RunTimeoutError,
    SendError,
    SessionBusyError,
    SessionLockedError,
    SessionNotFoundError,
    WorktreeError,
    ZettCodeError,
)
from zettcode.sdk.models import add_model as add_model_entry
from zettcode.sdk.models import remove_model as remove_model_entry
from zettcode.sdk.models import update_model as update_model_entry
from zettcode.version import __version__

from .runner import NO_MODEL_MESSAGE, NoModelError, Runner, Slot, prepare, result_payload
from .runner import Request as RunRequest
from .schemas import (
    AnswerOut,
    ApprovalAnswer,
    ApprovalPolicy,
    BotCreate,
    BotOut,
    BotRolesOut,
    BotsOut,
    BotTaskCancelIn,
    BotTaskCreate,
    BotTaskOut,
    BotTasksOut,
    BotTaskStatusName,
    BotTaskUpdate,
    BotUpdate,
    CancelledOut,
    ClosedOut,
    CommandIn,
    CommandOut,
    CommandsOut,
    CompactionOut,
    ContextOut,
    CurrentSessionOut,
    DeletedOut,
    DoctorOut,
    DoctorRequest,
    ErrorOut,
    GlobalUsageOut,
    HarnessAddIn,
    HarnessAddPreviewIn,
    HarnessesOut,
    HarnessForkIn,
    HarnessOut,
    HarnessPreviewOut,
    HarnessUpdateIn,
    HarnessUpdatePreviewIn,
    HealthOut,
    HistoryOut,
    ImageIn,
    InboxMessageOut,
    InboxOut,
    MentionsOut,
    ModelCreate,
    ModelsOut,
    ModelUpdate,
    NodeCursorOut,
    NodesPageOut,
    PinnedOut,
    PluginOut,
    PluginsOut,
    PluginSwitchIn,
    PromptRequest,
    QuestionAnswer,
    RenameRequest,
    ResolvedOut,
    ResumableOut,
    ResumeRequest,
    RewindOut,
    RewindRequest,
    RunStateOut,
    SelfCompactionOut,
    SelfCompactionUpdate,
    SendIn,
    SentOut,
    SessionCreate,
    SessionModeUpdate,
    SessionOpen,
    SessionOut,
    SessionsOut,
    SessionStateOut,
    SessionStatsListOut,
    SessionStatsOut,
    SettingsOut,
    SettingsUpdate,
    SideQuestionRequest,
    SteeredOut,
    SteerIn,
    TreeNodeOut,
    TriggerOut,
    UsageOut,
    WorkspaceUsageOut,
)
from .serialize import (
    bot_out,
    bot_role_out,
    bot_task_counts_out,
    bot_task_out,
    check_out,
    compaction_out,
    current_session_out,
    global_ledger_out,
    harness_out,
    ledger_out,
    mention_out,
    message_out,
    model_out,
    preview_out,
    session_out,
    stats_out,
    usage_out,
)
from .settings import Settings
from .sse import sse_frame

#: Builds the client a server runs on; a test passes a stand-in that answers without a model.
ClientFactory = Callable[[], Any]

#: The exceptions that become a client error, and the code and status each one gets.
FAILURES: tuple[tuple[type[BaseException], int, str], ...] = (
    (SessionNotFoundError, 404, "not_found"),
    (BotNotFoundError, 404, "not_found"),
    (BotTaskNotFoundError, 404, "not_found"),
    (WorktreeError, 409, "worktree_error"),
    (SessionLockedError, 409, "locked"),
    (SessionBusyError, 409, "busy"),
    (NothingToDoError, 409, "nothing_to_do"),
    (NoModelError, 409, "no_model"),
    (ConfigurationError, 400, "invalid"),
    (SendError, 404, "unreachable"),
    (RunTimeoutError, 504, "timeout"),
    (RunError, 502, "run"),
    (ZettCodeError, 500, "internal"),
    (ValueError, 400, "invalid"),
)


def failure_of(error: BaseException) -> tuple[int, str]:
    """Return the status and the error code for an exception raised by an endpoint."""
    for kind, status, code in FAILURES:
        if isinstance(error, kind):
            return status, code
    return 500, "internal"


async def _config_write(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run one configuration-file write in a thread, keeping its caller's lock held through cancellation.

    A cancelled endpoint must not release the shared config lock while the worker thread is still between its
    read and its atomic replace: the next writer could complete first and then be overwritten by the stale
    snapshot. Wait for the thread to finish before letting cancellation propagate.
    """
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, partial(func, *args, **kwargs))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 - the caller is already cancelled; wait for the write to settle
                break
        if future.done():
            try:
                future.result()
            except Exception:  # noqa: BLE001 - preserve cancellation as the outcome the caller asked for
                pass
        raise


def error_body(code: str, message: str) -> dict[str, str]:
    """Return the one shape a failure is written in."""
    return ErrorOut(error=code, message=message).model_dump()


def _release_reserved_sync(slot: Slot, token: object) -> None:
    """Clear a pre-reserved slot token only if it is still owned by this dropped response."""
    if slot.reserved_by is token:
        slot.reserved_by = None


class _SlotStreamingResponse(StreamingResponse):
    """StreamingResponse that closes its generator and releases only its own slot reservation."""

    def __init__(
        self,
        runner: Runner,
        slot: Slot,
        token: object,
        content: AsyncIterator[bytes],
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._runner = runner
        self._slot = slot
        self._token = token
        self._finalizer = weakref.finalize(self, _release_reserved_sync, slot, token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._finalizer.detach()
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                await aclose()
            await self._runner.release_slot(self._slot, self._token)


async def stream_of(runner: Runner, request: RunRequest, *, resume: bool = False) -> StreamingResponse:
    """Start a run and return the SSE response; the checks that deserve a status code happen before it opens.

    A body that cannot run (a command the approval rule refuses to match, an image that is not base64) is refused with
    a 4xx here, while a status line is still possible. What fails once the stream is open becomes an ``error`` frame,
    because by then the 200 has gone out.
    """
    if not runner.ready:
        raise NoModelError(NO_MODEL_MESSAGE)
    prepare(request)
    slot, token = await runner.reserve_slot_for_run(request.session_id)

    async def frames() -> AsyncIterator[bytes]:
        try:
            async with aclosing(runner.stream(request, resume=resume, slot=slot, reservation=token)) as stream:
                async for name, payload in stream:
                    yield sse_frame(name, payload)
        except Exception as error:  # noqa: BLE001 - the status line is gone; the failure goes down the stream
            _, code = failure_of(error)
            yield sse_frame("error", error_body(code, str(error)))
        finally:
            await runner.release_slot(slot, token)

    return _SlotStreamingResponse(
        runner,
        slot,
        token,
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


async def message_stream_of(runner: Runner, message_id: str, *, session_id: str | None = None) -> StreamingResponse:
    """Answer one message another session sent, and stream the turn as ``/prompts`` streams one.

    A message that is not waiting any more — answered already, or never arrived — is a 404, decided here, while a
    status line is still possible; what fails once the stream is open becomes an ``error`` frame.
    """
    if not runner.ready:
        raise NoModelError(NO_MODEL_MESSAGE)
    try:
        slot, token = await runner.reserve_message_slot(message_id, session_id=session_id)
    except KeyError:
        raise StarletteHTTPException(status_code=404, detail="No message with that id is waiting") from None

    async def body() -> AsyncIterator[bytes]:
        try:
            async with aclosing(runner.stream_reserved_message(slot, message_id, reservation=token)) as stream:
                async for name, payload in stream:
                    yield sse_frame(name, payload)
        except Exception as error:  # noqa: BLE001 - the status line is gone; the failure goes down the stream
            _, code = failure_of(error)
            yield sse_frame("error", error_body(code, str(error)))
        finally:
            await runner.release_slot(slot, token)

    return _SlotStreamingResponse(
        runner,
        slot,
        token,
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def runner_of(request: Request) -> Runner:
    """Return the runner the server's lifespan put on the application."""
    return request.app.state.runner


#: The runner, as the dependency of every endpoint that needs the agent. It is written at module level because
#: the endpoint signatures are strings (``from __future__ import annotations``) and FastAPI resolves them there.
RunnerDep = Annotated[Runner, Depends(runner_of)]


def create_app(
    settings: Settings,
    *,
    client_factory: ClientFactory | None = None,
    bot_coordinator: Any | None = None,
) -> FastAPI:
    """Build the application for one workspace.

    Args:
        settings: The workspace, the socket it will be served on, the token and how a run starts.
        client_factory: Builds the client; the real SDK client on the workspace unless a test supplies one.
        bot_coordinator: Optional :class:`~zettcode.sdk.bot_runner.BotCoordinator` override for Bot endpoints and plugins.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runner = Runner(settings, client_factory, bot_coordinator=bot_coordinator)
        await runner.start()
        app.state.runner = runner
        try:
            yield
        finally:
            await runner.close()

    app = FastAPI(
        title="ZettCode server",
        version=__version__,
        summary="The ZettCode coding agent over HTTP: prompts streamed as they run, sessions, models, usage.",
        lifespan=lifespan,
    )
    app.state.settings = settings

    async def authorize(authorization: Annotated[str | None, Header()] = None) -> None:
        """Require the bearer token, when one was configured, on everything but ``/health``."""
        if settings.token is None:
            return
        scheme, _, given = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip(), settings.token):
            raise StarletteHTTPException(
                status_code=401, detail="A bearer token is required", headers={"WWW-Authenticate": "Bearer"}
            )

    protected = APIRouter(dependencies=[Depends(authorize)])

    @app.get("/", include_in_schema=False)
    async def index() -> dict[str, str]:
        """Say what this is and where the rest is, for a browser pointed at the port."""
        return {
            "name": "ZettCode server",
            "version": __version__,
            "docs": "/docs",
            "health": "/health",
        }

    @app.get("/health", response_model=HealthOut, tags=["health"])
    async def health(runner: RunnerDep) -> HealthOut:
        """Say that the server is up, whether it has a model to work with, and which session it serves."""
        client = runner.maybe_client
        models = client.models if client is not None else await runner.models_now()
        return HealthOut(
            version=__version__,
            workspace=str(settings.workspace),
            ready=client is not None,
            session=None if client is None else client.session.id,
            models=len(models),
            busy=runner.busy,
        )

    @protected.get("/models", response_model=ModelsOut, tags=["models"])
    async def models(runner: RunnerDep) -> ModelsOut:
        """List the configured models and say which one the next prompt would use.

        This works before a model is configured: the list then comes from the configuration file, and ``current`` is
        null until one is added.
        """
        return ModelsOut(models=[model_out(model) for model in await runner.models_now()], current=runner.current_model)

    @protected.post("/models", response_model=ModelsOut, status_code=201, tags=["models"])
    async def add_model(body: ModelCreate, runner: RunnerDep) -> ModelsOut:
        """Add a model to the configuration file, and use it when the server had none.

        The first model is what turns a fresh server into a working one: the client is built as soon as the file
        holds it. A model added while another is in use is available for ``PATCH /settings``, and the conversation
        carries on with the one it was using.
        """
        if runner.busy:
            raise SessionBusyError("A run is in progress; change the models when it ends")
        entry = body.entry()
        async with runner.config_lock:
            if runner.ready:
                # The client the runs use changes with the file, so the model it lists and the one the next prompt can
                # choose are the file's at once; a rebuild would drop the conversation in progress and its settings.
                # The slot stays in use through the write and the refresh, so opening another session cannot
                # tidy this client away under the file edit.
                async with runner.session_slot() as held:
                    edited = held.client
                    try:
                        await _config_write(edited.add_model, entry)
                    finally:
                        runner.refresh_model_catalogs(exclude=edited)
            else:
                added = await _config_write(add_model_entry, entry, path=settings.config_path)
                await runner.start(model=added[-1].name)
            return ModelsOut(
                models=[model_out(model) for model in await runner.models_now()], current=runner.current_model
            )

    @protected.patch("/models/{name}", response_model=ModelsOut, tags=["models"])
    async def change_model(name: str, body: ModelUpdate, runner: RunnerDep) -> ModelsOut:
        """Change one model in the configuration file; the token is kept unless a new one is given."""
        if runner.busy:
            raise SessionBusyError("A run is in progress; change the models when it ends")
        changes = body.changes()
        if not changes:
            raise ValueError("Name at least one field to change")
        async with runner.config_lock:
            if runner.ready:
                # The slot stays in use through the write and the refresh, so opening another session cannot
                # tidy this client away under the file edit.
                async with runner.session_slot() as held:
                    edited = held.client
                    try:
                        await _config_write(edited.update_model, name, changes)
                    finally:
                        runner.refresh_model_catalogs(exclude=edited)
            else:
                await _config_write(update_model_entry, name, changes, path=settings.config_path)
            return ModelsOut(
                models=[model_out(model) for model in await runner.models_now()], current=runner.current_model
            )

    @protected.delete("/models/{name}", response_model=ModelsOut, tags=["models"])
    async def delete_model(name: str, runner: RunnerDep) -> ModelsOut:
        """Remove one model from the configuration file; the last one cannot go, since a client needs one."""
        if runner.busy:
            raise SessionBusyError("A run is in progress; change the models when it ends")
        async with runner.config_lock:
            if runner.ready:
                # The slot stays in use through the write and the refresh, so opening another session cannot
                # tidy this client away under the file edit.
                async with runner.session_slot() as held:
                    edited = held.client
                    try:
                        await _config_write(edited.remove_model, name)
                    finally:
                        runner.refresh_model_catalogs(exclude=edited)
            else:
                await _config_write(remove_model_entry, name, path=settings.config_path)
            return ModelsOut(
                models=[model_out(model) for model in await runner.models_now()], current=runner.current_model
            )

    @protected.get("/settings", response_model=SettingsOut, tags=["models"])
    async def settings_out(runner: RunnerDep, session_id: str | None = None) -> SettingsOut:
        """Return the model, effort, permission and harness a run starts with (for the current or target session)."""
        if not runner.ready:
            raise NoModelError(NO_MODEL_MESSAGE)
        async with runner.session_slot(session_id) as slot:
            client = slot.client
            return SettingsOut(
                model=model_out(client.model),
                effort=client.effort,
                efforts=list(client.efforts),
                permission=client.permission,
                permissions=list(client.permissions),
                harness=client.harness,
            )

    @protected.patch("/settings", response_model=SettingsOut, tags=["models"])
    async def change_settings(update: SettingsUpdate, runner: RunnerDep) -> SettingsOut:
        """Change the model, effort, permission level, harness or compaction point for the prompts that follow."""
        if (
            update.model is None
            and update.effort is None
            and update.permission is None
            and update.harness is None
            and update.compact_percent is None
        ):
            raise ValueError("Name at least one of model, effort, permission, harness or compact_percent")
        async with runner.session_slot(update.session_id) as slot:
            async with slot.settings_lock, runner.config_lock:
                client = slot.client
                if update.model is not None:
                    wanted = update.model
                    if not any(wanted in (model.name, model.model) for model in client.models):
                        # The model may have been added by another process (the terminal's /config) since this
                        # client was built; read the file's list before refusing it.
                        refresh = getattr(client, "_refresh_models", None)
                        if callable(refresh):
                            with suppress(Exception):
                                refresh()
                    client.use_model(update.model)
                if update.effort is not None:
                    client.use_effort(update.effort)
                if update.permission is not None:
                    client.use_permission(update.permission)
                if update.harness is not None:
                    client.use_harness(update.harness)
                unsaved: str | None = None
                compact_model: Any = None
                if update.compact_percent is not None:
                    compact_model, unsaved = await _config_write(client.use_compact_percent, update.compact_percent)
                runner.record_session_settings(
                    slot.session_id,
                    model=update.model,
                    effort=update.effort,
                    permission=update.permission,
                    harness=update.harness,
                    client=client,
                )
                current = SettingsOut(
                    model=model_out(compact_model or client.model),
                    effort=client.effort,
                    efforts=list(client.efforts),
                    permission=client.permission,
                    permissions=list(client.permissions),
                    harness=client.harness,
                )
                return current.model_copy(update={"unsaved": unsaved}) if unsaved else current

    @protected.get("/sessions", response_model=SessionsOut, tags=["sessions"])
    async def list_sessions(runner: RunnerDep, limit: Annotated[int, Query(ge=1, le=200)] = 20) -> SessionsOut:
        """List the stored sessions of this workspace, most recently active first, and which of them are running."""
        client = runner.client
        stored = await client.sessions.list(limit=limit)
        running = runner.running_sessions()
        return SessionsOut(sessions=[session_out(item, client.session.id, item.id in running) for item in stored])

    @protected.post("/sessions", response_model=SessionOut, status_code=201, tags=["sessions"])
    async def new_session(runner: RunnerDep, body: SessionCreate | None = None) -> SessionOut:
        """Start an empty conversation and make it the one the next prompt continues.

        A run in the conversation being left goes on there, and shows as running in the list.
        """
        session = await runner.new_session(
            pin=body.pin if body is not None else False,
            mode=body.mode if body is not None else "general",
            bot_id=body.bot_id if body is not None else None,
        )
        if body is not None and body.title:
            await session.rename(body.title)
        return SessionOut(
            id=session.id,
            title=session.title,
            current=True,
            mode=session.mode,
            bot_id=session.bot_id,
        )

    @protected.get("/sessions/current", response_model=CurrentSessionOut, tags=["sessions"])
    async def current_session(runner: RunnerDep, session_id: str | None = None) -> CurrentSessionOut:
        """Return the conversation the next prompt continues (or a targeted session), and what it has spent."""
        if session_id is None:
            return current_session_out(runner.client.session)
        async with runner.session_slot(session_id) as slot:
            was_locked = bool(slot.client.session.locked)
            if was_locked:
                slot.client.session.retake()
                if not slot.client.session.locked:
                    runner._reconcile_session_settings(session_id, slot.client)
                    runner._apply_session_settings(slot, session_id)
            return current_session_out(slot.client.session)

    @protected.get("/sessions/{session_id}/state", response_model=SessionStateOut, tags=["sessions"])
    async def session_state(session_id: str, runner: RunnerDep) -> SessionStateOut:
        """Return whether this server has ``session_id`` open, and its live state when it does.

        A stored session this process holds no slot for is only probed for its lock: nothing is opened or parsed, so a
        front end can check whether another process has the session before loading it.
        """
        return await runner.session_state(session_id)

    @protected.post("/sessions/{session_id}/open", response_model=CurrentSessionOut, tags=["sessions"])
    async def open_session(session_id: str, runner: RunnerDep, body: SessionOpen | None = None) -> CurrentSessionOut:
        """Continue a stored conversation: the next prompt goes to it.

        A run in the conversation being left goes on there. Opening a conversation that is running brings it back as
        it is, run and all. ``pin`` keeps the opened slot from being reused or tidied before the caller records it.
        """
        session = await runner.open_session(session_id, pin=body.pin if body is not None else False)
        return current_session_out(session)

    @protected.post("/sessions/{session_id}/close", response_model=ClosedOut, tags=["sessions"])
    async def close_session(session_id: str, runner: RunnerDep) -> ClosedOut:
        """Release an idle open slot for ``session_id`` so its session lock is freed."""
        return ClosedOut(closed=await runner.close_session(session_id))

    @protected.delete("/sessions/{session_id}", response_model=DeletedOut, tags=["sessions"])
    async def delete_session(session_id: str, runner: RunnerDep) -> DeletedOut:
        """Permanently delete a stored session from disk after releasing its idle slot."""
        return DeletedOut(deleted=await runner.delete_session(session_id))

    @protected.post("/sessions/{session_id}/mode", response_model=CurrentSessionOut, tags=["sessions"])
    async def set_session_mode(session_id: str, body: SessionModeUpdate, runner: RunnerDep) -> CurrentSessionOut:
        """Update the operating mode (``general``/``bot``) and optional ``bot_id`` of a stored session."""
        session = await runner.set_session_mode(session_id, body.mode, bot_id=body.bot_id)
        return current_session_out(session)

    @protected.post("/sessions/{session_id}/pin", response_model=PinnedOut, tags=["sessions"])
    async def pin_session(session_id: str, runner: RunnerDep) -> PinnedOut:
        """Keep ``session_id``'s slot open while a front end holds it, even when idle and aside."""
        return PinnedOut(pinned=await runner.pin_session(session_id))

    @protected.post("/sessions/{session_id}/unpin", response_model=PinnedOut, tags=["sessions"])
    async def unpin_session(session_id: str, runner: RunnerDep) -> PinnedOut:
        """Let an idle ``session_id`` slot be tidied, releasing it when nothing else needs it."""
        await runner.unpin_session(session_id)
        return PinnedOut(pinned=False)

    @protected.post("/sessions/current/rename", response_model=SessionOut, tags=["sessions"])
    async def rename_session(body: RenameRequest, runner: RunnerDep, session_id: str | None = None) -> SessionOut:
        """Name the current (or targeted) conversation."""
        target_id = body.session_id or session_id
        async with runner.session_slot(target_id) as slot:
            session = slot.client.session
            title = await session.rename(body.title)
            return SessionOut(
                id=session.id,
                title=title,
                current=slot is runner._slot,
                mode=session.mode,
                bot_id=session.bot_id,
            )

    @protected.post("/sessions/current/fork", response_model=CurrentSessionOut, tags=["sessions"])
    async def fork_session(runner: RunnerDep, session_id: str | None = None) -> CurrentSessionOut:
        """Carry this conversation into a new session and continue there."""
        async with runner.session_slot(session_id) as slot:
            return current_session_out(await slot.client.session.fork())

    @protected.post("/sessions/current/compact", response_model=CompactionOut, tags=["sessions"])
    async def compact_session(runner: RunnerDep, session_id: str | None = None) -> CompactionOut:
        """Summarize the conversation now, instead of waiting for the window to fill."""
        async with runner.session_slot(session_id) as slot:
            return compaction_out(await slot.client.session.compact())

    @protected.get("/sessions/current/context", response_model=ContextOut | None, tags=["sessions"])
    async def context_of_session(runner: RunnerDep, session_id: str | None = None) -> ContextOut | None:
        """Return how full the context window is, or ``null`` before a request has been measured."""
        return await runner.context_of(session_id)

    @protected.get("/sessions/current/history", response_model=HistoryOut, tags=["sessions"])
    async def history_of_session(runner: RunnerDep, full: bool = False, session_id: str | None = None) -> HistoryOut:
        """Return the conversation of the current (or targeted) session, oldest message first.

        By default these are the messages the model is working with. `full=true` returns the whole conversation as it was
        written, with each compaction's summary (role `summary`) where it was made.
        """
        async with runner.session_slot(session_id) as slot:
            messages = await slot.client.session.history(full=full)
            return HistoryOut(messages=[message_out(message) for message in messages])

    @protected.get("/sessions/current/nodes", response_model=NodesPageOut, tags=["sessions"])
    async def nodes_page_of_session(
        runner: RunnerDep,
        cursor_session_id: str | None = None,
        cursor_offset: int | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        session_id: str | None = None,
    ) -> NodesPageOut:
        """Return one demand-loaded page of stored conversation nodes for ``/rewind``."""
        from zettcode.sdk.session import NodeCursor

        cursor = (
            NodeCursor(cursor_session_id, cursor_offset)
            if cursor_session_id is not None and cursor_offset is not None
            else None
        )
        async with runner.session_slot(session_id) as slot:
            page = await slot.client.session.nodes_page(cursor=cursor, limit=limit)
            return NodesPageOut(
                nodes=[
                    TreeNodeOut(
                        id=node.id,
                        parent_id=node.parent_id,
                        message=None if node.message is None else message_out(node.message),
                        active=node.active,
                        in_context=node.in_context,
                        created_at=node.created_at,
                    )
                    for node in page.nodes
                ],
                cursor=None
                if page.cursor is None
                else NodeCursorOut(session_id=page.cursor.session_id, offset=page.cursor.offset),
            )

    @protected.get("/sessions/current/nodes/{message_id}", response_model=TreeNodeOut, tags=["sessions"])
    async def node_of_session(message_id: str, runner: RunnerDep, session_id: str | None = None) -> TreeNodeOut:
        """Return one full stored node by id so ``/rewind`` can confirm and recall its text."""
        async with runner.session_slot(session_id) as slot:
            node = await slot.client.session.node(message_id)
            if node is None:
                raise StarletteHTTPException(status_code=404, detail=f"Message not found: {message_id}")
            return TreeNodeOut(
                id=node.id,
                parent_id=node.parent_id,
                message=None if node.message is None else message_out(node.message),
                active=node.active,
                in_context=node.in_context,
                created_at=node.created_at,
            )

    @protected.post("/sessions/current/rewind", response_model=RewindOut, tags=["sessions"])
    async def rewind_session(body: RewindRequest, runner: RunnerDep, session_id: str | None = None) -> RewindOut:
        """Rewind the current (or targeted) session's active head to ``body.message_id`` (or ``null`` for empty root)."""
        target_id = body.session_id or session_id
        async with runner.session_slot(target_id) as slot:
            if slot.busy:
                raise SessionBusyError("A run is already in progress; rewind when it ends")
            changed = await slot.client.session.rewind(body.message_id)
            return RewindOut(changed=changed)

    @protected.get("/usage", response_model=UsageOut, tags=["usage"])
    async def usage_of_session(runner: RunnerDep) -> UsageOut:
        """Return what this session has spent, in this process and before it was resumed."""
        return usage_out(runner.client.usage)

    @protected.get("/usage/ledger", response_model=WorkspaceUsageOut, tags=["usage"])
    async def usage_ledger(runner: RunnerDep) -> WorkspaceUsageOut:
        """Return what the workspace's stored sessions have spent: by session, model and day.

        This is the ``/usage`` page's data, read back from the conversations, so it covers every session of the
        workspace and not only this one.
        """
        return ledger_out(await runner.usage_ledger())

    @protected.get("/usage/global", response_model=GlobalUsageOut, tags=["usage"])
    async def global_usage(runner: RunnerDep) -> GlobalUsageOut:
        """Return what every owned workspace under the store root has spent: by workspace, session, model and day."""
        return global_ledger_out(await runner.global_usage())

    @protected.get("/sessions/current/stats", response_model=SessionStatsOut | None, tags=["sessions"])
    async def stats_of_session(runner: RunnerDep) -> SessionStatsOut | None:
        """Return the stored totals of the current session: entries, replies, tokens and the cached share."""
        found = await runner.session_stats(None)
        return stats_out(found[0]) if found else None

    @protected.get("/sessions/stats", response_model=SessionStatsListOut, tags=["sessions"])
    async def stats_of_sessions(
        runner: RunnerDep, ids: Annotated[str, Query(description="The session ids, comma separated")] = ""
    ) -> SessionStatsListOut:
        """Return the stored totals of named sessions, as the terminal's ``/resume`` panel lists its columns."""
        wanted = [part.strip() for part in ids.split(",") if part.strip()][:200]
        return SessionStatsListOut(stats=[stats_out(item) for item in await runner.session_stats(wanted)])

    @protected.get("/sessions/current/self-compaction", response_model=SelfCompactionOut, tags=["sessions"])
    async def self_compaction(runner: RunnerDep) -> SelfCompactionOut:
        """Whether the model may compact this session itself, and the session's own choice."""
        choice, effective = runner.self_compaction()
        return SelfCompactionOut(choice=choice, effective=effective)

    @protected.put("/sessions/current/self-compaction", response_model=SelfCompactionOut, tags=["sessions"])
    async def set_self_compaction(body: SelfCompactionUpdate, runner: RunnerDep) -> SelfCompactionOut:
        """Let the model compact this session itself (``true``), stop it (``false``), or follow the default (``null``)."""
        effective = await runner.use_self_compaction(body.choice)
        return SelfCompactionOut(choice=body.choice, effective=effective)

    @protected.post("/prompts", tags=["prompts"], responses={200: {"content": {"text/event-stream": {}}}})
    async def prompts(request: PromptRequest, runner: RunnerDep) -> StreamingResponse:
        """Run one prompt and stream it as server-sent events; see the guide for the frames.

        The stream ends with ``result`` when the model finished, ``error`` when the run failed, and ``cancelled`` when
        it was stopped; closing the connection stops the run. An approval or question the request defers arrives as a
        frame and is answered through ``/runs/approvals`` or ``/runs/questions``.
        """
        return await stream_of(runner, request)

    @protected.get("/commands", response_model=CommandsOut, tags=["prompts"])
    async def commands(runner: RunnerDep, session_id: str | None = None) -> CommandsOut:
        """List the commands every front end may run: a name, a summary, and what the run takes.

        These are what the plugins registered on ``ctx.commands`` — text and a toast, or a preset for a turn — so a
        client with no terminal can offer them without reimplementing any of them.
        """
        return CommandsOut(commands=list(runner.commands(session_id=session_id)))

    @protected.post("/commands/{name}", response_model=CommandOut, tags=["prompts"])
    async def run_command(name: str, body: CommandIn, runner: RunnerDep, session_id: str | None = None) -> CommandOut:
        """Run one command by name and return what it answered with.

        A command that answers with a prompt is not run as a turn here: the client sends ``POST /prompts`` with that
        text and the ``shown`` line, so the turn belongs to the conversation the client is looking at, like every
        other prompt.

        ``404 not_found`` when no plugin registered that name.
        """
        try:
            return await runner.run_command(name, body.argument, session_id=body.session_id or session_id)
        except KeyError:
            raise StarletteHTTPException(status_code=404, detail=f"No plugin registered the command {name!r}") from None

    @protected.post("/runs/resume", tags=["prompts"], responses={200: {"content": {"text/event-stream": {}}}})
    async def resume_run(request: ResumeRequest, runner: RunnerDep) -> StreamingResponse:
        """Continue the interrupted request where it stopped, streaming it like ``/prompts``.

        ``409 nothing_to_do`` (as an ``error`` frame) when there is nothing to pick up.
        """
        return await stream_of(runner, request, resume=True)

    @protected.get("/runs/current", response_model=RunStateOut, tags=["prompts"])
    async def run_state(runner: RunnerDep, session_id: str | None = None) -> RunStateOut:
        """Say whether a run is going and what it waits on, so a reconnecting client can pick it up."""
        return RunStateOut(running=runner.slot_busy(session_id), pending=runner.slot_pending(session_id))

    @protected.get("/runs/resumable", response_model=ResumableOut, tags=["prompts"])
    async def resumable(runner: RunnerDep) -> ResumableOut:
        """Say where the conversation was interrupted, or that it was not."""
        info = await runner.resumable()
        if info is None:
            return ResumableOut(resumable=False)
        return ResumableOut(resumable=True, kind=info.kind, description=info.description)

    @protected.post("/runs/approvals", response_model=ResolvedOut, tags=["prompts"])
    async def answer_approval(body: ApprovalAnswer, runner: RunnerDep) -> ResolvedOut:
        """Approve or deny the shell command the run waits on."""
        resolved = await runner.resolve_approval(body.call_id, body.approve, body.remember, session_id=body.session_id)
        return ResolvedOut(resolved=resolved)

    @protected.post("/runs/questions", response_model=ResolvedOut, tags=["prompts"])
    async def answer_question(body: QuestionAnswer, runner: RunnerDep) -> ResolvedOut:
        """Answer the question the model asked, or decline it with ``null``."""
        return ResolvedOut(
            resolved=await runner.resolve_question(body.call_id, body.answer, session_id=body.session_id)
        )

    @protected.post("/runs/steer", response_model=SteeredOut, tags=["prompts"])
    async def steer(body: SteerIn, runner: RunnerDep) -> SteeredOut:
        """Send a message into the run in progress; it drops what it was doing to take it into account."""
        taken = runner.steer(body.text, body, session_id=body.session_id)
        return SteeredOut(steered=taken is not None, text=taken)

    @protected.post("/runs/cancel", response_model=CancelledOut, tags=["prompts"])
    async def cancel_run(runner: RunnerDep, session_id: str | None = None) -> CancelledOut:
        """Stop the run in progress, if there is one; its stream ends with ``cancelled``."""
        return CancelledOut(cancelled=await runner.cancel(session_id=session_id))

    @protected.post("/sessions/current/ask", response_model=AnswerOut, tags=["sessions"])
    async def ask_side_question(
        body: SideQuestionRequest, runner: RunnerDep, session_id: str | None = None
    ) -> AnswerOut:
        """Ask something answered from the conversation but kept out of it, as ``/btw`` does.

        The client that asked is the reader, so the run is stored with the reader's origin and a reopen may restore it;
        nothing has to be passed for that. Only the terminal restores one on resume — ``/history`` leaves every side
        exchange out — and what is drawn live is the front end's own decision, as for the streamed sibling.
        """
        if body.ephemeral:
            return AnswerOut(answer=await runner.ask_ephemeral(body.question, timeout=body.timeout))
        answer = await runner.ask(
            body.question,
            timeout=body.timeout,
            cache=body.cache,
            origin=body.origin,
            session_id=body.session_id or session_id,
        )
        return AnswerOut(answer=answer)

    @protected.post(
        "/sessions/current/ask/stream", tags=["sessions"], responses={200: {"content": {"text/event-stream": {}}}}
    )
    async def ask_side_question_stream(
        body: SideQuestionRequest, runner: RunnerDep, session_id: str | None = None
    ) -> StreamingResponse:
        """Ask a side question and stream the answer as it is written, in the frames ``/prompts`` uses.

        The answer arrives as ``text_delta`` events and the stream ends with ``result``, ``error`` or ``cancelled``;
        ``/runs/cancel`` stops it. Like the plain endpoint, nothing of it joins the conversation.
        """
        if not runner.ready:
            raise NoModelError(NO_MODEL_MESSAGE)
        if body.ephemeral:

            async def ephemeral_frames() -> AsyncIterator[bytes]:
                try:
                    async with aclosing(runner.ask_ephemeral_stream(body.question, timeout=body.timeout)) as stream:
                        async for name, payload in stream:
                            yield sse_frame(name, payload)
                except asyncio.CancelledError:
                    yield sse_frame("cancelled", {"type": "cancelled"})
                except Exception as error:  # noqa: BLE001
                    _, code = failure_of(error)
                    yield sse_frame("error", error_body(code, str(error)))

            return StreamingResponse(
                ephemeral_frames(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
            )
        target_id = body.session_id or session_id
        slot, token = await runner.reserve_slot_for_run(target_id)

        async def frames() -> AsyncIterator[bytes]:
            try:
                async with aclosing(
                    runner.ask_stream(
                        body.question,
                        body.timeout,
                        cache=body.cache,
                        origin=body.origin,
                        slot=slot,
                        reservation=token,
                    )
                ) as stream:
                    async for name, payload in stream:
                        yield sse_frame(name, payload)
            except Exception as error:  # noqa: BLE001 - the status line is gone; the failure goes down the stream
                _, code = failure_of(error)
                yield sse_frame("error", error_body(code, str(error)))
            finally:
                await runner.release_slot(slot, token)

        return _SlotStreamingResponse(
            runner,
            slot,
            token,
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    @protected.post("/sessions/current/name", response_model=SessionOut, tags=["sessions"])
    async def name_session(runner: RunnerDep, session_id: str | None = None, question: str | None = None) -> SessionOut:
        """Ask the model for a name for this conversation, and give it one."""
        async with runner.session_slot(session_id) as slot:
            session = slot.client.session
            title = await session.name_it(question=question)
            return SessionOut(
                id=session.id,
                title=title,
                current=slot is runner._slot,
                mode=session.mode,
                bot_id=session.bot_id,
            )

    @protected.get("/sessions/current/export", tags=["sessions"], response_class=Response)
    async def export_session(runner: RunnerDep, session_id: str | None = None) -> Response:
        """Return the conversation as a standalone HTML page, to show or download."""
        async with runner.session_slot(session_id) as slot:
            session = slot.client.session
            with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as file:
                path = Path(file.name)
            try:
                await session.export(path)
                page = path.read_text(encoding="utf-8")
            finally:
                path.unlink(missing_ok=True)
            return Response(
                content=page,
                media_type="text/html; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="zettcode-{session.id[:8]}.html"'},
            )

    @protected.post("/sessions/current/send", response_model=SentOut, tags=["sessions"])
    async def send_message(body: SendIn, runner: RunnerDep) -> SentOut:
        """Send a message to another ZettCode session explicitly, without a model turn."""
        to, disposition = await runner.send(body.to, body.text, mode=body.mode)
        return SentOut(to=to, disposition=disposition)

    @protected.get("/plugins", response_model=PluginsOut, tags=["models"])
    async def plugins(runner: RunnerDep) -> PluginsOut:
        """List the plugins this server loaded, what failed, every one a switch can reach, and their triggers."""
        report = runner.client.plugins
        return PluginsOut(
            loaded=list(report.loaded),
            failures=list(report.failures),
            entries=[
                PluginOut(
                    name=entry.name,
                    origin=entry.origin,
                    required=entry.required,
                    enabled=entry.enabled,
                    failure=entry.failure,
                    setting=entry.setting,
                    switchable=entry.switchable,
                    why=entry.why,
                    note=entry.note,
                    description=entry.description,
                )
                for entry in report.entries
            ],
            triggers=[
                TriggerOut(name=trigger.name, scope=trigger.scope, state=trigger.state, detail=trigger.detail)
                for trigger in report.triggers
            ],
        )

    @protected.put("/plugins/{name}", response_model=PluginOut, tags=["models"])
    async def switch_plugin(name: str, body: PluginSwitchIn, runner: RunnerDep) -> PluginOut:
        """Turn one plugin's work on or off for the next start, and return it as the list now shows it.

        Nothing is loaded or unloaded here: a switch is read once, when a process starts. A plugin with a setting is
        switched by that key in the server's configuration file, any other by [plugins] disable there;
        a client that wants the change now restarts the server, which is what the extension does.
        """
        entry = await asyncio.to_thread(runner.client.set_plugin_enabled, name, body.enabled)
        return PluginOut(
            name=entry.name,
            origin=entry.origin,
            required=entry.required,
            enabled=entry.enabled,
            failure=entry.failure,
            setting=entry.setting,
            switchable=entry.switchable,
            why=entry.why,
        )

    @protected.get("/harnesses", response_model=HarnessesOut, tags=["harnesses"])
    async def harnesses(runner: RunnerDep) -> HarnessesOut:
        """List the harnesses of the user-level library; a repository carries ``file_count``, not its ``files``.

        The library needs no model: it answers before one is configured.
        """
        return HarnessesOut(harnesses=[harness_out(item) for item in await runner.harnesses.entries()])

    @protected.get("/harnesses/{name}", response_model=HarnessOut, tags=["harnesses"])
    async def harness(name: str, runner: RunnerDep) -> HarnessOut:
        """Return one library harness with its files; ``400 invalid`` names the ones there are when it is not one."""
        return harness_out(await runner.harnesses.entry(name))

    @protected.post("/harnesses/preview", response_model=HarnessPreviewOut, tags=["harnesses"])
    async def preview_harness_add(body: HarnessAddPreviewIn, runner: RunnerDep) -> HarnessPreviewOut:
        """Download a GitHub repository and inspect it, keeping nothing: what a reader must see before saying yes.

        Nothing in it is imported. The answer carries the ``commit`` and ``digest`` inspected; ``POST /harnesses``
        sends them back and keeps the download only when it is still what was shown. A preview is a network call
        that can take minutes, and downloads run one at a time.
        """
        shown = await runner.harnesses.preview_add(body.source, name=body.name or None)
        return preview_out(shown)

    @protected.post("/harnesses", response_model=HarnessOut, tags=["harnesses"], status_code=201)
    async def add_harness(body: HarnessAddIn, runner: RunnerDep) -> HarnessOut:
        """Keep a previewed download, pinned to its commit; refused when it is no longer what was shown."""
        kept = await runner.harnesses.add(body.source, commit=body.commit, digest=body.digest, name=body.name or None)
        return harness_out(kept)

    @protected.post("/harnesses/{name}/preview", response_model=HarnessPreviewOut, tags=["harnesses"])
    async def preview_harness_update(name: str, body: HarnessUpdatePreviewIn, runner: RunnerDep) -> HarnessPreviewOut:
        """Download a harness's source again and say what an update would change, keeping nothing."""
        return preview_out(await runner.harnesses.preview_update(name, force=body.force))

    @protected.put("/harnesses/{name}", response_model=HarnessOut, tags=["harnesses"])
    async def update_harness(name: str, body: HarnessUpdateIn, runner: RunnerDep) -> HarnessOut:
        """Replace a harness with a previewed update.

        ``409 busy`` while a run is going in any conversation: it imports from these files, and a new version under it
        is not what that run was started with. Checked before the download and again just before the files change.
        """
        runner.ensure_idle("update the harness")
        updated = await runner.harnesses.update(
            name,
            commit=body.commit,
            digest=body.digest,
            force=body.force,
            guard=lambda: runner.ensure_idle("update the harness"),
        )
        return harness_out(updated)

    @protected.post("/harnesses/{name}/fork", response_model=HarnessOut, tags=["harnesses"], status_code=201)
    async def fork_harness(name: str, body: HarnessForkIn, runner: RunnerDep) -> HarnessOut:
        """Copy a harness under a new name, with no upstream."""
        return harness_out(await runner.harnesses.fork(name, body.name))

    @protected.delete("/harnesses/{name}", response_model=HarnessesOut, tags=["harnesses"])
    async def delete_harness(name: str, runner: RunnerDep) -> HarnessesOut:
        """Delete a harness; refused while it is the one every session works in or while an update runs, and ``409
        busy`` while a run is going."""
        runner.ensure_idle("remove the harness")
        await runner.harnesses.remove(name, guard=lambda: runner.ensure_idle("remove the harness"))
        return HarnessesOut(harnesses=[harness_out(item) for item in await runner.harnesses.entries()])

    @protected.get("/mentions", response_model=MentionsOut, tags=["models"])
    async def mentions(
        runner: RunnerDep,
        query: Annotated[str, Query(description="What was typed after the @, without it")] = "",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> MentionsOut:
        """List the files, skills, sessions and plugin resources an ``@`` in the prompt can reference."""
        return MentionsOut(mentions=[mention_out(item) for item in await runner.mentions(query, limit)])

    @protected.get("/messages", response_model=InboxOut, response_model_exclude_none=True, tags=["prompts"])
    async def messages(runner: RunnerDep, session_id: str | None = None, all_slots: bool = False) -> InboxOut:
        """List the messages other sessions sent that have not been answered yet, oldest first."""
        entries = runner.waiting_entries(session_id=session_id, all_slots=all_slots)
        include_session = all_slots or session_id is not None
        return InboxOut(
            messages=[
                InboxMessageOut(
                    id=waiting.id,
                    sender_id=waiting.message.sender_id,
                    sender=waiting.message.sender,
                    text=waiting.message.text,
                    via=waiting.message.via,
                    hops=waiting.message.hops,
                    session_id=owner_id if include_session else None,
                    group=waiting.message.group or None,
                    images=(
                        [
                            ImageIn(data=base64.b64encode(pic.data).decode("ascii"), media_type=pic.media_type)
                            for pic in waiting.message.images[:4]
                        ]
                        if waiting.message.images
                        else None
                    ),
                )
                for owner_id, waiting in entries
            ]
        )

    @protected.get("/messages/stream", tags=["prompts"], responses={200: {"content": {"text/event-stream": {}}}})
    async def message_events(runner: RunnerDep) -> StreamingResponse:
        """Stream incoming broker messages across open slots as SSE ``message`` frames."""

        async def frames() -> AsyncIterator[bytes]:
            async for name, payload in runner.inbox_events():
                yield sse_frame(name, payload)

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    @protected.post("/messages/{message_id}", tags=["prompts"], responses={200: {"content": {"text/event-stream": {}}}})
    async def answer_message(message_id: str, runner: RunnerDep, session_id: str | None = None) -> StreamingResponse:
        """Answer one message another session sent, streaming the turn exactly as ``/prompts`` does."""
        return await message_stream_of(runner, message_id, session_id=session_id)

    @protected.get("/bot-roles", response_model=BotRolesOut, tags=["bots"])
    async def list_bot_roles(runner: RunnerDep) -> BotRolesOut:
        """List Bot role templates registered by installed plugins."""
        roles = getattr(runner.client, "bot_roles", ()) if runner.ready else ()
        return BotRolesOut(roles=[bot_role_out(role) for role in roles])

    @protected.get("/bots", response_model=BotsOut, tags=["bots"])
    async def list_bots(runner: RunnerDep) -> BotsOut:
        """List all registered Bots along with their task status counts."""
        coordinator = runner.bots
        bots = await asyncio.to_thread(coordinator.list_bots, include_deleting=True)
        ledgers = await asyncio.to_thread(lambda: [coordinator.tasks.list_tasks(bot.bot_id) for bot in bots])
        return BotsOut(bots=[bot_out(bot, tasks) for bot, tasks in zip(bots, ledgers, strict=True)])

    def _runner_store_root(runner: Runner, workspace: Path) -> Path | None:
        from zettcode.sdk.session import store_root_for

        is_local = workspace.expanduser().resolve() == runner.settings.workspace.expanduser().resolve()
        if is_local and runner.maybe_client is not None:
            with suppress(Exception):
                store_root = getattr(runner.maybe_client, "_store_root", None)
                if isinstance(store_root, Path):
                    return store_root
                persistence = getattr(
                    getattr(getattr(runner.maybe_client, "_agent", None), "runtime", None),
                    "persistence",
                    None,
                )
                root = getattr(persistence, "root", None)
                if isinstance(root, Path):
                    return root
        with suppress(Exception):
            return store_root_for(workspace, config_path=runner.settings.config_path if is_local else None)
        return None

    def _validate_bot_session_binding(
        runner: Runner,
        *,
        workspace: Path,
        session_id: str | None,
        bot_id: str | None,
    ) -> None:
        if not session_id:
            return
        from zettcode.sdk.bots import verify_bot_session_ownership
        from zettcode.sdk.errors import ConfigurationError
        from zettcode.session_mode import MODE_BOT, normalize_bot_id

        cleaned_sid = session_id.strip()
        norm_bot = normalize_bot_id(bot_id) if bot_id else None
        if not norm_bot:
            raise ConfigurationError("Binding a session_id requires a valid Bot id")
        norm_ws = workspace.expanduser().resolve()
        # Accept a live open slot in the same workspace whose in-memory mode/bot_id already matches.
        if norm_ws == runner.settings.workspace.expanduser().resolve():
            for slot in runner.slots:
                if slot.client.session.id == cleaned_sid:
                    if slot.client.session.mode == MODE_BOT and slot.client.session.bot_id == norm_bot:
                        return
                    raise ConfigurationError(f"Session {cleaned_sid!r} is not a Bot session owned by {norm_bot!r}")
        store_root = _runner_store_root(runner, norm_ws)
        if not verify_bot_session_ownership(norm_ws, cleaned_sid, norm_bot, root=store_root):
            raise ConfigurationError(f"Session {cleaned_sid!r} is not a Bot session owned by {norm_bot!r} in {norm_ws}")

    @protected.post("/bots", response_model=BotOut, tags=["bots"], status_code=201)
    async def create_bot(body: BotCreate, runner: RunnerDep) -> BotOut:
        """Register a new Bot targeting a workspace directory."""
        coordinator = runner.bots
        workspace = Path(body.workspace) if body.workspace is not None else runner.settings.workspace
        if body.session_id is not None and body.session_id.strip():
            await asyncio.to_thread(
                partial(
                    _validate_bot_session_binding,
                    runner,
                    workspace=workspace,
                    session_id=body.session_id,
                    bot_id=body.bot_id,
                )
            )
        created = await asyncio.to_thread(
            partial(
                coordinator.create_bot,
                body.name,
                workspace,
                bot_id=body.bot_id,
                role=body.role,
                session_id=body.session_id,
                worker_permission=body.worker_permission,
                max_concurrency=body.max_concurrency,
                model=body.model,
                effort=body.effort,
                custom_prompt=body.custom_prompt,
                base_branch=body.base_branch,
                pinned=body.pinned,
            )
        )
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, created.bot_id)
        return bot_out(created, tasks)

    @protected.get("/bots/{bot_id}", response_model=BotOut, tags=["bots"])
    async def get_bot(bot_id: str, runner: RunnerDep) -> BotOut:
        """Fetch one registered Bot and its task status counts."""
        coordinator = runner.bots
        record = await asyncio.to_thread(coordinator.registry.get, bot_id, include_deleting=True)
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, record.bot_id)
        return bot_out(record, tasks)

    @protected.patch("/bots/{bot_id}", response_model=BotOut, tags=["bots"])
    async def update_bot(bot_id: str, body: BotUpdate, runner: RunnerDep) -> BotOut:
        """Update fields on an existing Bot."""
        coordinator = runner.bots
        fields = body.model_dump(exclude_unset=True)
        existing = await asyncio.to_thread(coordinator.get_bot, bot_id)
        raw_sid = fields.get("session_id")
        if isinstance(raw_sid, str) and raw_sid.strip():
            target_ws = Path(fields["workspace"]) if "workspace" in fields else existing.workspace
            await asyncio.to_thread(
                partial(
                    _validate_bot_session_binding,
                    runner,
                    workspace=target_ws,
                    session_id=raw_sid,
                    bot_id=existing.bot_id,
                )
            )
        store_root = await asyncio.to_thread(_runner_store_root, runner, existing.workspace)
        updated = await asyncio.to_thread(partial(coordinator.update_bot, bot_id, store_root=store_root, **fields))
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, updated.bot_id)
        return bot_out(updated, tasks)

    @protected.delete("/bots/{bot_id}", response_model=BotOut, tags=["bots"])
    async def delete_bot(bot_id: str, runner: RunnerDep, cleanup_worktrees: bool = False) -> BotOut:
        """Stop the Bot's workers, optionally remove its worktrees, remove its ledger, and delete it from the registry."""
        coordinator = runner.bots
        tasks = await asyncio.to_thread(coordinator.tasks.list_tasks, bot_id)
        deleted = await coordinator.delete_bot(bot_id, cleanup_worktrees=cleanup_worktrees)
        return bot_out(deleted, tasks)

    @protected.get("/bots/{bot_id}/tasks", response_model=BotTasksOut, tags=["bots"])
    async def list_bot_tasks(
        bot_id: str,
        runner: RunnerDep,
        status: BotTaskStatusName | None = None,
    ) -> BotTasksOut:
        """List tasks tracked in one Bot's ledger, optionally filtered by status."""
        coordinator = runner.bots
        tasks = await asyncio.to_thread(coordinator.list_tasks, bot_id)
        filtered = [task for task in tasks if status is None or task.status == status]
        return BotTasksOut(
            bot_id=bot_id,
            counts=bot_task_counts_out(tasks),
            tasks=[bot_task_out(task) for task in filtered],
        )

    @protected.post("/bots/{bot_id}/tasks", response_model=BotTaskOut, tags=["bots"], status_code=201)
    async def dispatch_bot_task(bot_id: str, body: BotTaskCreate, runner: RunnerDep) -> BotTaskOut:
        """Dispatch a worktree task for a Bot: create its worktree and worker daemon, record it, and send the brief."""
        task = await runner.bots.dispatch_task(
            bot_id,
            body.title,
            body.prompt,
            branch=body.branch,
            base_ref=body.base_ref,
            permission=body.permission,
            model=body.model,
            effort=body.effort,
        )
        return bot_task_out(task)

    @protected.get("/bots/{bot_id}/tasks/{task_id}", response_model=BotTaskOut, tags=["bots"])
    async def get_bot_task(bot_id: str, task_id: str, runner: RunnerDep) -> BotTaskOut:
        """Fetch one task from a Bot's ledger."""
        task = await asyncio.to_thread(runner.bots.get_task, bot_id, task_id)
        return bot_task_out(task)

    @protected.patch("/bots/{bot_id}/tasks/{task_id}", response_model=BotTaskOut, tags=["bots"])
    async def update_bot_task(bot_id: str, task_id: str, body: BotTaskUpdate, runner: RunnerDep) -> BotTaskOut:
        """Update the Bot-managed status and/or note of one task."""
        fields = body.model_dump(exclude_unset=True)
        if not fields:
            raise ConfigurationError("Name at least one of status or note to change")
        task = await runner.bots.update_task(
            bot_id,
            task_id,
            status=fields.get("status"),
            note=fields.get("note"),
        )
        return bot_task_out(task)

    @protected.delete("/bots/{bot_id}/tasks/{task_id}", response_model=BotTaskOut, tags=["bots"])
    async def delete_bot_task(
        bot_id: str,
        task_id: str,
        runner: RunnerDep,
        remove_worktree: bool = False,
    ) -> BotTaskOut:
        """Stop a task's worker daemon, delete its record, and optionally remove its worktree."""
        deleted = await runner.bots.delete_task(bot_id, task_id, remove_worktree=remove_worktree)
        return bot_task_out(deleted)

    @protected.post("/bots/{bot_id}/tasks/{task_id}/cancel", response_model=BotTaskOut, tags=["bots"])
    async def cancel_bot_task(
        bot_id: str,
        task_id: str,
        runner: RunnerDep,
        body: BotTaskCancelIn | None = None,
    ) -> BotTaskOut:
        """Stop a task's worker daemon, mark its record cancelled, and optionally remove its worktree."""
        cleanup = body.cleanup_worktree if body is not None else False
        task = await runner.bots.cancel_task(bot_id, task_id, cleanup_worktree=cleanup)
        return bot_task_out(task)

    @protected.post("/doctor", response_model=DoctorOut, tags=["models"])
    async def doctor(runner: RunnerDep, body: DoctorRequest | None = None) -> DoctorOut:
        """Ask every configured model one short question and report which of them answer, as ``zettcode doctor``."""
        timeout = 30.0 if body is None else body.timeout
        return DoctorOut(checks=[check_out(item) for item in await runner.check_models(timeout)])

    app.include_router(protected)

    @app.exception_handler(StarletteHTTPException)
    async def http_failure(request: Request, error: StarletteHTTPException) -> JSONResponse:
        """Write an HTTP failure in the same shape as every other one."""
        code = "unauthorized" if error.status_code == 401 else "not_found" if error.status_code == 404 else "invalid"
        return JSONResponse(
            error_body(code, str(error.detail)), status_code=error.status_code, headers=dict(error.headers or {})
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, error: RequestValidationError) -> JSONResponse:
        """Report a body the schema refused, with the field that was wrong."""
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'][1:])}: {item['msg']}" for item in error.errors()
        )
        return JSONResponse(error_body("invalid", problems or "The request is not valid"), status_code=422)

    @app.middleware("http")
    async def failures(request: Request, call_next):
        """Turn an SDK failure into a status a client can branch on.

        A middleware rather than an exception handler for ``Exception``: Starlette's handler for it answers and then
        re-raises, which every in-process client (and the tests) sees instead of the response.
        """
        try:
            return await call_next(request)
        except Exception as error:  # noqa: BLE001 - this is the one place a failure becomes a response
            status, code = failure_of(error)
            return JSONResponse(error_body(code, str(error) or type(error).__name__), status_code=status)

    return app


__all__ = ["ApprovalPolicy", "ClientFactory", "create_app", "error_body", "failure_of", "result_payload", "sse_frame"]
