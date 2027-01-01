"""The agent a server process owns: who may run, and how a run's events reach a client.

A server serves one workspace. The conversation a prompt continues is the *current* one, and one run goes at a time
in it: a prompt that arrives while another runs there is refused with ``busy`` instead of queued, so the caller can see
that nothing happened and a long run is never silently joined by a second.

A run does not stop being there when the reader looks at something else. Opening or starting another session while the
current one is running puts the running one aside as a *slot* of its own — its own SDK client, run, lock, pending answer
and inbox — and goes on in a new one; opening the running session again brings its slot back. A slot that is not the
current one and has nothing running is closed, because everything it held is stored.

A run started over HTTP has no terminal to answer it, so the answers travel with the request or over the endpoints
that post back into the run: :class:`~zettcode.server.schemas.ApprovalPolicy` decides shell commands up front
(``deny``, ``auto``, ``commands``) or defers each one to the client (``ask``); questions are declined unless the
request says ``questions: ask``. A deferred approval waits for ``POST /runs/approvals`` for ``answer_timeout``
seconds and then takes the safe default, so a client that went away cannot leave a command suspended. A question has
no deadline: it waits for ``POST /runs/questions`` as long as the reader takes, and the run can still be cancelled.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from zettcode.modes import MODE_STEER
from zettcode.sdk.commands import PlainCommandHost
from zettcode.sdk.errors import ConfigurationError, RunError, SessionBusyError
from zettcode.sdk.events import AnyEvent, ApprovalRequested, QuestionAsked, Steered
from zettcode.sdk.handlers import ApprovalHandler, approve_all, approve_commands, deny_all
from zettcode.sdk.types import Receipt
from zettcode.session_mode import MODE_BOT, MODE_GENERAL, normalize_bot_id, normalize_session_mode

from .schemas import (
    ApprovalPolicy,
    CommandOut,
    ContextOut,
    PendingOut,
    PromptRequest,
    ResumeRequest,
    SessionStateOut,
    SteerIn,
)
from .serialize import context_out, event_payload, result_out, usage_out

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.config import ZettCodeConfig
    from zettcode.sdk.bot_runner import BotCoordinator
    from zettcode.sdk.client import Client, RunStream
    from zettcode.sdk.harness_library import HarnessLibrary
    from zettcode.sdk.session import Session
    from zettcode.sdk.types import (
        GlobalUsage,
        Image,
        IncomingMessage,
        MentionInfo,
        ModelCheck,
        ModelInfo,
        ResumeInfo,
        RunResult,
        SessionStatsInfo,
        WorkspaceUsage,
    )

    from .settings import Settings

#: What a run may be asked to do, whether it starts a prompt or continues one.
Request = PromptRequest | ResumeRequest

#: Builds the client the server runs on; the tests pass one that answers without a model.
ClientFactory = Callable[[], "Client"]

#: One frame of a run: its SSE event name, and the JSON payload under it.
Frame = tuple[str, dict[str, object]]

#: Messages another session may leave waiting for this chat; beyond it the broker keeps them and offers them again
#: when there is room, as for the terminal.
MAX_INBOX = 64

#: Maximum number of idle unstarted draft slots kept aside concurrently so rapid ``POST /sessions`` calls stay bounded.
_MAX_IDLE_DRAFTS = 16


@dataclass(frozen=True, slots=True)
class Waiting:
    """A message another session sent, waiting for this chat to answer it."""

    id: str
    message: IncomingMessage


@dataclass(eq=False)
class Slot:
    """One open conversation: the client that holds it, and what is going on in it.

    Attributes:
        client: The SDK client, which holds one conversation at a time and one run at a time.
        lock: Held for as long as a run, a resumed request or a side question is going.
        run: The run in progress, so it can be stopped.
        pending: The approval or question the run is suspended on.
        messages: What other sessions sent here that has not been answered yet.
        steered: Messages handed to the run in progress, in the order they were handed over, each with the text the
            run will report it by.
        side: Whether the run in progress is a side question, which a message is never steered into.
    """

    client: Client
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    settings_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    run: RunStream | None = None
    ask_task: asyncio.Task[str] | None = None
    ask_cancelled: bool = False
    pending: Pending | None = None
    messages: list[Waiting] = field(default_factory=list)
    steered: list[tuple[str, IncomingMessage]] = field(default_factory=list)
    side: bool = False
    draft: bool = False
    pinned: bool = False
    reserved_by: object | None = None
    in_use: int = 0
    catalog_stale: bool = False
    deleting: bool = False

    @property
    def reserved(self) -> bool:
        """Return whether a request holds a pre-stream reservation on this slot."""
        return self.reserved_by is not None

    @property
    def session_id(self) -> str:
        """Return the conversation this slot holds now."""
        return self.client.session.id

    @property
    def busy(self) -> bool:
        """Return whether something is running here or awaits streaming."""
        return self.lock.locked() or self.run is not None or self.reserved


def approval_handler(policy: ApprovalPolicy) -> ApprovalHandler | None:
    """Return the handler a run answers shell commands with, or ``None`` when the client is asked instead.

    Raises:
        ValueError: ``commands`` names a command that is blank or holds a shell character, which the SDK refuses
            because ``git status; rm -rf ~`` begins with an approved command too.
    """
    if policy.mode == "auto":
        return approve_all
    if policy.mode == "commands":
        return approve_commands(*policy.commands)
    if policy.mode == "ask":
        return None
    return deny_all


def images_of(request: Request | SteerIn) -> tuple[Image, ...]:
    """Return the pictures a prompt carries, decoded.

    Raises:
        ValueError: The base64 is not base64, or a picture is of a type no model takes.
    """
    from zettcode.sdk.types import Image

    images = getattr(request, "images", ())
    decoded: list[Image] = []
    for entry in images:
        try:
            data = base64.b64decode(entry.data, validate=True)
        except Exception as error:  # noqa: BLE001 - any decoding failure is the same client mistake
            raise ValueError(f"The image data is not valid base64: {error}") from error
        decoded.append(Image(data, entry.media_type))
    return tuple(decoded)


def prepare(request: Request) -> None:
    """Refuse a request that cannot run before its stream opens, where a status code still reaches the client."""
    approval_handler(request.approvals)
    images_of(request)


@dataclass
class Pending:
    """An approval or a question the run is suspended on, and the slot its answer settles.

    Attributes:
        kind: What is waiting.
        call_id: The tool call it belongs to, as the client saw it in the stream.
        event: The SDK event to answer.
        answered: Set once an answer arrived; the run stops waiting on it.
    """

    kind: Literal["approval", "question"]
    call_id: str
    event: ApprovalRequested | QuestionAsked
    answered: asyncio.Event = field(default_factory=asyncio.Event)

    def describe(self) -> PendingOut:
        """Return what a reconnecting client needs to show the request again."""
        if isinstance(self.event, ApprovalRequested):
            return PendingOut(
                kind="approval",
                call_id=self.call_id,
                command=self.event.command,
                work_dir=self.event.work_dir,
                timeout_seconds=self.event.timeout_seconds,
                remember_supported=self.event.remember_supported,
            )
        return PendingOut(
            kind="question",
            call_id=self.call_id,
            question=self.event.question,
            options=list(self.event.options),
            allow_multiple=self.event.allow_multiple,
        )


#: What a request that needs an agent is refused with. The server opens its client from the configuration file, so
#: the first entry is what makes it ready; models a plugin offers appear afterwards.
NO_MODEL_MESSAGE = "No model is configured; add one with POST /models"


class NoModelError(RuntimeError):
    """No model is configured, so there is nothing to run a prompt with.

    A fresh machine has no ``[[models]]`` entry; the server still starts, lists and edits the configuration, and
    answers this on what needs an agent. ``POST /models`` adds the file entry that makes the client, which is what
    loads the plugins: the models they offer appear in ``GET /models`` after that and are chosen with
    ``PATCH /settings``.
    """


class _SessionHost(PlainCommandHost):
    """What the session commands do here: the same things the terminal's own versions do, without a screen.

    The session actions catch nothing: a busy or locked session, a blank title and a file that cannot be written keep
    the status the rest of the API gives them, and a command that could do nothing answers with the line the session
    gave it. The one exception is :meth:`hub`, which keeps a graph it could not read as a sentence in the snapshot:
    the sessions and daemons are still worth listing, and a page is not a reason to fail the request.
    """

    def __init__(self, client: Client) -> None:
        self._client = client

    @property
    def _session(self) -> Session:
        return self._client.session

    @property
    def locked(self) -> bool:
        return self._session.locked

    @property
    def session_id(self) -> str:
        return self._session.id

    @property
    def workspace(self) -> Path:
        return self._client.workspace

    async def hub(self) -> dict[str, object]:
        from zettcode.sdk.daemons import list_daemons
        from zettcode.sdk.errors import ConfigurationError

        me = self._session.id
        error = ""
        try:
            graph = await self._client.traffic_graph()
        except ConfigurationError:
            graph, error = {}, "Sessions are switched off."
        except Exception as failure:  # noqa: BLE001 - a page still lists sessions and daemons without the graph
            graph, error = {}, f"The message graph could not be read: {failure}"
        if error:
            sessions = [
                {
                    "session_id": peer.session_id,
                    "handle": peer.handle,
                    "title": peer.title,
                    "workspace": peer.workspace,
                    "status": peer.status,
                    "kind": peer.kind,
                    "harness": peer.harness,
                }
                for peer in self._client.peers()
            ]
        else:
            # The graph is the live roster: a peer the client cached may have disconnected already.
            sessions = [
                {
                    "session_id": str(entry.get("session_id", "")),
                    "handle": str(entry.get("handle", "")),
                    "title": str(entry.get("title", "")),
                    "workspace": str(entry.get("workspace", "")),
                    "status": str(entry.get("status", "")),
                    "kind": str(entry.get("kind", "")),
                    "harness": str(entry.get("harness", "zettcode")),
                }
                for entry in graph.get("sessions", ())
                if isinstance(entry, dict) and str(entry.get("session_id", "")) != me
            ]
        daemons = [
            {
                "session_id": daemon.session_id,
                "name": daemon.name,
                "title": daemon.title,
                "workspace": daemon.workspace,
                "status": daemon.status,
                "harness": getattr(daemon, "harness", "zettcode"),
            }
            for daemon in await asyncio.to_thread(list_daemons)
        ]
        return {
            "you": me,
            "sessions": sessions,
            "daemons": daemons,
            "edges": list(graph.get("edges", ())),
            "error": error,
        }

    async def compact(self) -> str:
        done = await self._session.compact()
        return "Compacted." if done is not None else "Nothing to compact: the conversation is already short."

    async def title(self, name: str | None) -> str:
        if name:
            return f"Session named {await self._session.rename(name)!r}."
        current = self._session.title
        return f"This session is called {current!r}." if current else "This session has no name yet: /title <name>."

    async def export(self, path: str | None) -> str:
        return f"Wrote this session to {await self._session.export(path)}."


class Runner:
    """The agent, one run at a time, and the events and answers of the run that is going.

    The client is optional: a workspace with no configured model has none, and the server still serves the
    configuration endpoints so one can be set up from the editor that is using it. Everything that needs the agent
    raises :class:`NoModelError`, which the API maps to ``409 no_model``.

    Args:
        settings: The workspace and the level a run starts at.
        factory: Builds the client; by default an SDK :class:`~zettcode.sdk.Client` on the settings' workspace.
            ``None`` from it means "no model configured", which is how the tests cover the setup path.
    """

    def __init__(
        self,
        settings: Settings,
        factory: ClientFactory | None = None,
        *,
        bot_coordinator: BotCoordinator | None = None,
    ) -> None:
        self.settings = settings
        self._factory = factory
        #: The conversation a prompt continues, and what is going on in it; ``None`` before a model is configured.
        self._slot: Slot | None = None
        #: Conversations put aside while they run, so the reader can look at another one meanwhile.
        self._aside: list[Slot] = []
        #: Detached aside slots whose clients are currently closing; tracked so shutdown closes them even on cancel.
        self._closing_slots: set[Slot] = set()
        self._sequence = 0
        #: Runner-wide lock serializing current-slot switches, spawns, and reservations.
        self._switch_lock = asyncio.Lock()
        #: Lock serializing configuration-file writes across slots so concurrent edits do not lose one another.
        self.config_lock = asyncio.Lock()
        self._closing = False
        #: The one harness library of this process, made when first asked for.
        self._harnesses: HarnessLibrary | None = None
        #: The Bot coordinator serving `/bots` and `/bots/{bot_id}/tasks`. An injected one keeps its own host
        #: hooks; the one this runner creates is bound to the conversations this server holds open.
        self._bots: BotCoordinator | None = bot_coordinator
        #: Shielded delete finalizers so caller cancellation still tidies slots, settings, and Bot links.
        self._delete_tasks: set[asyncio.Task[object]] = set()
        #: Subscribers waiting for incoming broker messages across open slots.
        self._inbox_subscribers: set[asyncio.Queue[tuple[str, Waiting]]] = set()
        #: Per-session setting overrides recorded by PATCH /settings so they survive idle slot tidying.
        self._session_settings: dict[str, dict[str, Any]] = {}

    def record_session_settings(
        self,
        session_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        harness: bool | None = None,
        client: Client | None = None,
    ) -> None:
        """Remember per-session runtime overrides so a later slot open for ``session_id`` restores them.

        When ``client`` is given and the model changed, an effort already remembered is refreshed from the client's
        effective effort: switching to a model that caps effort clamps it, and replaying the uncapped value against
        that model later would fail. With no effort remembered, none is recorded — the clamp is not a choice, and
        switching back to a wider model should not stay capped.
        """
        stored = self._session_settings.setdefault(session_id, {})
        if model is not None:
            stored["model"] = model
            if client is not None and "effort" in stored and effort is None:
                effective = getattr(client, "effort", None)
                if effective:
                    stored["effort"] = str(effective)
        if effort is not None:
            stored["effort"] = effort
        if permission is not None:
            stored["permission"] = permission
        if harness is not None:
            stored["harness"] = harness

    def _reconcile_session_settings(self, session_id: str, client: Client) -> None:
        """Make the remembered permission and effort follow what ``client`` just loaded from disk.

        Both are written to the session's metadata; another owner may have changed them while this process did not
        hold the session, so the disk value, which the client has just read, outranks the cached one. A session that
        had a remembered grant keeps having one (the value is what the disk says), so the startup policy is not
        applied over it.
        """
        runtime = getattr(getattr(client, "_agent", None), "runtime", None)
        delete_attr = getattr(runtime, "delete_session_attr", None)
        # Always refresh mode/bot_id caches from disk on lock acquisition, even when no per-session
        # permission/effort overrides exist, because another owner may have updated the session mode.
        if callable(delete_attr):
            for key in ("mode", "bot_id"):
                delete_attr(session_id, "core", key)
        adopt_mode = getattr(runtime, "_adopt_mode", None)
        if callable(adopt_mode) and getattr(runtime, "session_id", session_id) == session_id:
            with suppress(Exception):
                adopt_mode()
        overrides = self._session_settings.get(session_id)
        if not overrides:
            return
        # The runtime keeps what it read for a session until told otherwise, and taking another session's lock does
        # not tell it; the file may have changed since, so read it again.
        if callable(delete_attr):
            for key in ("permission", "effort"):
                delete_attr(session_id, "core", key)
        for adopt in ("_adopt_permission", "adopt_effort"):
            # The level now in force may be the cache's; put the file's in force.
            hook = getattr(runtime, adopt, None)
            if callable(hook) and getattr(runtime, "session_id", session_id) == session_id:
                with suppress(Exception):
                    hook()
        if "permission" in overrides:
            # What the file holds, read apart from the effective level: with a startup policy the client's level is
            # that policy, which says nothing of the file.
            choice = getattr(runtime, "permission_choice", None)
            if callable(choice):
                stored = choice(session_id)
                if stored is None:
                    # Nothing is written for the workspace default, so a remembered choice that equals it is still
                    # the reader's; any other remembered level was changed elsewhere to the default.
                    default = getattr(runtime, "default_permission", None)
                    if str(getattr(default, "value", default)) != str(overrides["permission"]):
                        overrides.pop("permission", None)
                else:
                    overrides["permission"] = str(stored)
            elif self.settings.permission is None:
                overrides["permission"] = client.permission
        if "effort" in overrides:
            effort_choice = getattr(runtime, "effort_choice", None)
            stored_effort = effort_choice(session_id) if callable(effort_choice) else client.effort
            if stored_effort is None:
                default_effort = getattr(runtime, "default_effort", None)
                if str(getattr(default_effort, "value", default_effort)) != str(overrides["effort"]):
                    overrides.pop("effort", None)
            else:
                overrides["effort"] = str(stored_effort)

    def _refresh_stale_catalog(self, slot: Slot) -> None:
        """Adopt the file's model list into a slot that was busy when it last changed."""
        if slot.catalog_stale and not slot.busy and not getattr(slot.client, "busy", False):
            slot.catalog_stale = False
            refresh = getattr(slot.client, "_refresh_models", None)
            if callable(refresh):
                with suppress(Exception):
                    refresh()

    def refresh_model_catalogs(self, *, exclude: Client | None = None) -> None:
        """Refresh every other open slot's model list after a model add/edit/remove."""
        seen: set[int] = set()
        for slot in self.slots:
            client = slot.client
            if client is exclude or id(client) in seen:
                continue
            seen.add(id(client))
            if slot.busy or getattr(client, "busy", False):
                # Adopting a new threshold now would change the turn in flight; it is read when the slot is next used.
                slot.catalog_stale = True
                continue
            refresh = getattr(client, "_refresh_models", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception:  # noqa: BLE001 - one stale catalog must not fail the successful file edit
                    logging.getLogger(__name__).warning("slot model catalog refresh failed", exc_info=True)

    def _adopt_session_settings(self, slot: Slot, session_id: str) -> None:
        """Apply remembered overrides to a slot that has just opened ``session_id`` from disk.

        What the fresh client loaded is what the last owner wrote; a cached permission or effort from an earlier
        slot of this process must not be replayed over it. A read-only slot keeps the cache, as it cannot persist.
        """
        if not getattr(slot.client.session, "locked", False):
            self._reconcile_session_settings(session_id, slot.client)
        self._apply_session_settings(slot, session_id)

    def _apply_session_settings(self, slot: Slot, session_id: str) -> None:
        """Apply any remembered per-session overrides onto ``slot.client``.

        A read-only (locked) session cannot write effort or permission metadata to disk, so disk-persisting
        overrides are skipped while locked and re-applied if the lock is later retaken.
        """
        overrides = self._session_settings.get(session_id)
        client = slot.client
        locked = bool(getattr(client.session, "locked", False))
        if overrides:
            if (model := overrides.get("model")) is not None:
                try:
                    client.use_model(str(model))
                except (ConfigurationError, ValueError):
                    # The remembered model was removed from the configuration; fall back to the current one
                    # rather than making the session unreachable. The effort belonged to that model too.
                    overrides.pop("model", None)
                    overrides.pop("effort", None)
            if not locked:
                if (effort := overrides.get("effort")) is not None:
                    try:
                        client.use_effort(str(effort))
                    except (ConfigurationError, ValueError):
                        overrides.pop("effort", None)
                if (permission := overrides.get("permission")) is not None:
                    client.use_permission(str(permission))
            if (harness := overrides.get("harness")) is not None:
                client.use_harness(bool(harness))
        if self.settings.permission is not None and not (overrides and overrides.get("permission") is not None):
            # A PATCH that remembered a permission cleared the process override the server started the client
            # with; a session switched onto that same client without its own grant must get the startup policy
            # again, not the policy of whichever session happened to be open before it.
            client.use_permission(self.settings.permission, remember=False)

    # -- the slots ------------------------------------------------------------
    @property
    def _client(self) -> Client | None:
        return None if self._slot is None else self._slot.client

    @_client.setter
    def _client(self, client: Client | None) -> None:
        # Only ever set while nothing runs: the first start, and a test that takes the client away.
        self._slot = None if client is None else Slot(client)

    @property
    def slot(self) -> Slot:
        """Return the current conversation's slot.

        Raises:
            NoModelError: No model is configured yet, so there is no agent to drive.
        """
        if self._slot is None:
            raise NoModelError(NO_MODEL_MESSAGE)
        return self._slot

    @property
    def slots(self) -> tuple[Slot, ...]:
        """Return every open conversation: the current one first, then the ones running aside."""
        return (*([self._slot] if self._slot is not None else []), *self._aside)

    def _slot_for(self, session_id: str | None = None) -> Slot | None:
        """Return the open slot for ``session_id``, or the current slot when ``session_id`` is ``None``."""
        if session_id is None:
            return self._slot
        return next((slot for slot in self.slots if slot.session_id == session_id), None)

    def slot_busy(self, session_id: str | None = None) -> bool:
        """Return whether ``session_id`` (or the current slot) currently has a run in progress."""
        slot = self._slot_for(session_id)
        return slot is not None and slot.busy

    def slot_pending(self, session_id: str | None = None) -> PendingOut | None:
        """Return the pending approval or question on ``session_id`` (or the current slot)."""
        slot = self._slot_for(session_id)
        return None if slot is None or slot.pending is None else slot.pending.describe()

    async def _switch_slot_session(
        self,
        slot: Slot,
        session_id: str | None,
        *,
        mode: str = "general",
        bot_id: str | None = None,
    ) -> Session:
        """Switch an idle slot to ``session_id`` (or a fresh session when ``None``), clearing mail only on success."""
        if session_id is None:
            session = (
                slot.client.sessions.new()
                if mode == "general" and bot_id is None
                else slot.client.sessions.new(mode=mode, bot_id=bot_id)
            )
            slot.draft = True
            self._apply_session_settings(slot, session.id)
            slot.messages.clear()
            slot.steered.clear()
            return session
        if slot.session_id == session_id:
            was_locked = bool(slot.client.session.locked)
            if was_locked:
                slot.client.session.retake()
                if not slot.client.session.locked:
                    self._reconcile_session_settings(session_id, slot.client)
                    self._apply_session_settings(slot, session_id)
            slot.draft = False
            return slot.client.session
        session = await slot.client.sessions.open(session_id)
        if slot.client.session.id != session_id:
            raise SessionBusyError("Session switched concurrently; retry the request")
        slot.draft = False
        self._adopt_session_settings(slot, session_id)
        slot.messages.clear()
        slot.steered.clear()
        return session

    def try_reserve_slot(self, slot: Slot) -> object:
        """Reserve ``slot`` atomically before starting a run or side question, returning its owner token."""
        if slot.busy:
            raise SessionBusyError("A run is already in progress; wait for it or cancel it")
        token = object()
        slot.reserved_by = token
        return token

    @asynccontextmanager
    async def session_slot(self, session_id: str | None = None) -> AsyncIterator[Slot]:
        """Yield the slot for ``session_id`` (or the current slot) pinned against concurrent tidying.

        When ``session_id`` names an unopened session, an aside slot is spawned and opened without disturbing
        the mutable ``current`` slot, then tidied once the request completes.
        """
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            if session_id is None:
                slot = self.slot
                self._refresh_stale_catalog(slot)
            else:
                found = self._slot_for(session_id)
                if found is None:
                    fresh = await self._spawn(self.slot.client, stored=True)
                    try:
                        await fresh.client.sessions.open(session_id)
                        if self._closing:
                            raise SessionBusyError("Server is shutting down")
                        if fresh.client.session.id != session_id:
                            raise SessionBusyError("Session switched concurrently; retry the request")
                        self._adopt_session_settings(fresh, session_id)
                    except BaseException:
                        await fresh.client.aclose()
                        raise
                    self._aside.append(fresh)
                    slot = fresh
                else:
                    slot = found
                    self._refresh_stale_catalog(slot)
            slot.in_use += 1
        try:
            yield slot
        finally:
            slot.in_use -= 1
            await self._tidy()

    async def reserve_slot_for_run(self, session_id: str | None = None) -> tuple[Slot, object]:
        """Return ``(slot, owner_token)`` for ``session_id`` without mutating ``current`` or clearing its mail."""
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            if session_id is None:
                target = self.slot
                self._refresh_stale_catalog(target)
                token = self.try_reserve_slot(target)
                return target, token
            if (existing := self._slot_for(session_id)) is not None:
                self._refresh_stale_catalog(existing)
                token = self.try_reserve_slot(existing)
                return existing, token
            fresh = await self._spawn(self.slot.client, stored=True)
            try:
                await fresh.client.sessions.open(session_id)
                if self._closing:
                    raise SessionBusyError("Server is shutting down")
                if fresh.client.session.id != session_id:
                    raise SessionBusyError("Session switched concurrently; retry the request")
                self._adopt_session_settings(fresh, session_id)
                token = self.try_reserve_slot(fresh)
            except BaseException:
                await fresh.client.aclose()
                raise
            self._aside.append(fresh)
            return fresh, token

    async def slot_for_run(self, session_id: str | None = None) -> Slot:
        """Return the slot a run for ``session_id`` should execute on, reserving it exclusively for this run."""
        slot, _ = await self.reserve_slot_for_run(session_id)
        return slot

    async def release_slot(self, slot: Slot, token: object | None = None) -> None:
        """Release a reserved slot owned by ``token`` (or unconditionally when ``token`` is ``None``) and tidy."""
        if token is None or slot.reserved_by is token:
            slot.reserved_by = None
        await self._tidy()

    def running_sessions(self) -> frozenset[str]:
        """Return the ids of the conversations something is running in, the current one included."""
        return frozenset(slot.session_id for slot in self.slots if slot.busy)

    async def context_of(self, session_id: str | None = None) -> ContextOut | None:
        """Return how full the context window is, or ``null`` before a request has been measured.

        A conversation this process already holds a slot for reports its live request, so a running or current
        session is never answered from a stored file that may lag behind it. One with no slot is measured through
        the SDK's stored fast path, which opens nothing, takes no lock and leaves the current slot alone; when that
        read is not certain, or the id names no stored conversation, the old slot path opens it and reports live.
        The id is trimmed before it is matched, as the SDK's ``open`` and stored read trim it.
        """
        target = session_id.strip() if isinstance(session_id, str) else None
        if (
            target
            and not self._closing
            and self._slot_for(target) is None
            and (client := self.maybe_client) is not None
        ):
            context_of = getattr(getattr(client, "sessions", None), "context_of", None)
            if callable(context_of):
                try:
                    stored = await context_of(target)
                except Exception:  # noqa: BLE001 - any failure is answered by opening the slot below
                    stored = None
                # A slot opened while the file was read reports live; closing falls through to the old refusal.
                if stored is not None and not self._closing and self._slot_for(target) is None:
                    return context_out(stored)
        async with self.session_slot(target) as slot:
            report = await slot.client.session.context()
            return None if report is None else context_out(report)

    # -- life -----------------------------------------------------------------
    async def start(self, *, model: str | None = None) -> None:
        """Open the client, or start without one when no model is configured yet.

        The SDK refuses a configuration with no models, and that is the state of every fresh machine. Rather than
        refuse to serve, the server keeps the configuration endpoints open and answers what needs a model with
        ``no_model``. ``model`` is the entry just written by ``POST /models``; the rest come from the settings.

        A client starts on a configuration that was already read, so a broken file and a file with no models are
        told apart by that read rather than by matching the text of an error.
        """
        if self._client is not None:
            return
        from zettcode.sdk.errors import ConfigurationError

        try:
            client = await self._open_client(
                model=self.settings.model if model is None else model,
                effort=self.settings.effort,
                permission=self.settings.permission,
                harness=self.settings.harness,
            )
        except ConfigurationError:
            raise
        except ValueError as error:
            # Reading the file is what a client used to do on its way in; a file that cannot be read is a
            # configuration error there too, so a start fails the same way whichever read noticed it.
            raise ConfigurationError(str(error)) from error
        if client is None:
            return
        self._client = client
        self._warm_client(self.slot.client)
        await self._join(self.slot)

    @property
    def ready(self) -> bool:
        """Return whether a model is configured, so a prompt can run."""
        return self._client is not None

    async def close(self) -> None:
        """Stop everything still running and close every client, which releases the session locks."""
        self._closing = True
        if self._delete_tasks:
            _, pending = await asyncio.wait(tuple(self._delete_tasks), timeout=5.0)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._delete_tasks.clear()
        extra = tuple(self._closing_slots)
        self._closing_slots.clear()
        slots, self._slot, self._aside = tuple(dict.fromkeys((*self.slots, *extra))), None, []
        for slot in slots:
            run = slot.run
            if run is not None:
                await run.aclose()
            ask_task = slot.ask_task
            if ask_task is not None and not ask_task.done():
                slot.ask_cancelled = True
                ask_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await ask_task
        for slot in slots:
            await slot.client.aclose()

    @property
    def client(self) -> Client:
        """Return the open client of the current conversation.

        Raises:
            NoModelError: No model is configured yet, so there is no agent to drive.
        """
        return self.slot.client

    @property
    def maybe_client(self) -> Client | None:
        """Return the client, or ``None`` before a model is configured."""
        return self._client

    @property
    def busy(self) -> bool:
        """Return whether a prompt is running in the current conversation."""
        return self._slot is not None and self._slot.busy

    @property
    def pending(self) -> PendingOut | None:
        """Return the approval or question the current run waits on, if it is waiting on one."""
        slot = self._slot
        return None if slot is None or slot.pending is None else slot.pending.describe()

    # -- running --------------------------------------------------------------
    async def stream(
        self,
        request: Request,
        *,
        resume: bool = False,
        slot: Slot | None = None,
        reservation: object | None = None,
    ) -> AsyncGenerator[Frame, None]:
        """Run one prompt, or continue an interrupted one, and yield its events and then its result.

        The stream ends with ``result`` when the model finished, ``error`` when the run failed, and ``cancelled`` when
        it was stopped from outside — a closed connection included, which is what stops a run whose reader is gone.
        The run belongs to the conversation that was current when it began and goes on there, whichever one is
        current later.
        """
        owned = slot is None
        if slot is None:
            target, token = await self.reserve_slot_for_run(request.session_id)
        else:
            target, token = slot, reservation
        try:
            handler = approval_handler(request.approvals)
            images = images_of(request)
            async with aclosing(
                self._drive(
                    target,
                    lambda: self._start(target, request, handler, images, resume),
                    request,
                    reservation=token,
                )
            ) as driven:
                async for frame in driven:
                    yield frame
        finally:
            if owned:
                await self.release_slot(target, token)

    def _persisted_session_mode(self, session_id: str) -> str:
        """Read ``session_id``'s persisted operating mode without opening a slot or falling back to another slot."""
        from zettcode.sdk.session import persisted_session_mode

        persistence = getattr(getattr(getattr(self._client, "_agent", None), "runtime", None), "persistence", None)
        return persisted_session_mode(
            self.settings.workspace,
            session_id,
            persistence=persistence,
            store_root=getattr(self.settings, "store", None),
            config_path=self.settings.config_path,
        )

    def commands(self, *, session_id: str | None = None) -> list[dict[str, object]]:
        """Return every command the plugins registered for the target session's mode, as the endpoint lists them."""
        if session_id is None:
            target_slot = self._slot
            if target_slot is not None:
                mode = target_slot.client.session.mode
            elif self._client is not None:
                mode = self._client.session.mode
            else:
                mode = MODE_GENERAL
        else:
            target_slot = self._slot_for(session_id)
            if target_slot is not None:
                mode = target_slot.client.session.mode
            else:
                mode = self._persisted_session_mode(session_id)
        return [
            {
                "name": command.name,
                "summary": command.summary,
                # Clients without the terminal's picker already know how to queue a command preset.
                "when_busy": "queue" if command.when_busy == "prompt" else command.when_busy,
                "subcommands": [
                    getattr(word, "name", str(word))
                    for word in command.subcommands
                    if getattr(word, "matches_mode", lambda _m: True)(mode)
                ],
                "needs_more": [
                    getattr(word, "name", str(word))
                    for word in command.subcommands
                    if getattr(word, "needs_more", False) and getattr(word, "matches_mode", lambda _m: True)(mode)
                ],
            }
            for command in self.client.plugins.plain_commands
            if command.matches_mode(mode)
        ]

    async def run_command(self, name: str, argument: str, *, session_id: str | None = None) -> CommandOut:
        """Run one of those commands and return what it answered with.

        The level it is handed is the session's own, so a command that asks the model for something decides in the
        same terms the terminal's does.

        Raises:
            KeyError: No plugin registered that name.
            ConfigurationError: The command is restricted to another session mode.
            SessionBusyError: The command refuses to run while a request is in flight, as the shell refuses it.
        """
        from zettcode.sdk.commands import PlainCommandContext, TextCommandResult, TurnCommandResult

        async with self.session_slot(session_id) as slot:
            client = slot.client
            wanted = name if name.startswith("/") else f"/{name}"
            commands = list(client.plugins.plain_commands)
            command = next((item for item in commands if item.name == wanted), None)
            if command is None:
                raise KeyError(wanted)
            session_mode = client.session.mode
            if not command.matches_mode(session_mode):
                allowed = "/".join(command.modes)
                raise ConfigurationError(f"{command.name} is only available in {allowed} sessions.")
            if command.when_busy == "refuse" and slot.busy:
                raise SessionBusyError("A run is already in progress; wait for it or cancel it")
            context = PlainCommandContext(
                argument=argument,
                level=client.permission,
                host=_SessionHost(client),
                mode=session_mode,
                bot_id=client.session.bot_id,
            )
            result = command.handler(context)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, TurnCommandResult):
                return CommandOut(
                    notification=result.notification, prompt=result.prompt, shown=result.shown, cache=result.cache
                )
            if isinstance(result, TextCommandResult):
                return CommandOut(message=result.message, notification=result.notification, markdown=result.markdown)
            raise TypeError(f"{wanted} answered with {type(result).__name__}")

    async def reserve_message_slot(self, message_id: str, *, session_id: str | None = None) -> tuple[Slot, object]:
        """Verify ``message_id`` is waiting on the target slot and reserve that slot under ``_switch_lock``.

        Raises:
            KeyError: No such message is waiting; it was answered, or never arrived.
            SessionBusyError: A run is already in progress or the server is closing.
        """
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            slot = self.slot if session_id is None else self._slot_for(session_id)
            if slot is None or not any(waiting.id == message_id for waiting in slot.messages):
                raise KeyError(message_id)
            token = self.try_reserve_slot(slot)
            return slot, token

    async def stream_reserved_message(
        self, slot: Slot, message_id: str, *, reservation: object | None = None
    ) -> AsyncGenerator[Frame, None]:
        """Pop ``message_id`` from a reserved ``slot`` once streaming starts and drive the relay or direct turn."""
        try:
            waiting = self._take(slot, message_id)
        except BaseException:
            if reservation is None or slot.reserved_by is reservation:
                slot.reserved_by = None
            raise
        incoming = waiting.message
        if incoming.direct:
            from zettcode.sdk.types import DIRECT_EMPTY, DIRECT_FAILED, DIRECT_UNFINISHED

            direct_request = ResumeRequest(approvals=ApprovalPolicy(mode="ask"), questions="ask")
            handler = approval_handler(direct_request.approvals)
            answer: str | None = None
            failure_reason: str | None = None
            try:
                async with aclosing(
                    self._drive(
                        slot,
                        lambda: slot.client.prompt(
                            incoming.text, images=incoming.images, on_approval=handler, relay=incoming
                        ),
                        request=direct_request,
                        reservation=reservation,
                    )
                ) as driven:
                    async for frame in driven:
                        if frame[0] == "result" and isinstance(frame[1], dict):
                            text = frame[1].get("text")
                            answer = str(text) if isinstance(text, str) else ""
                        yield frame
            except Exception as error:
                failure_reason = str(error) or type(error).__name__
                raise
            finally:
                send_back = getattr(slot.client, "send_back", None)
                if callable(send_back):
                    if failure_reason is not None:
                        reply = f"{DIRECT_FAILED}{failure_reason}"[:500]
                    elif answer is None:
                        reply = DIRECT_UNFINISHED
                    else:
                        reply = answer if answer.strip() else DIRECT_EMPTY
                    with suppress(Exception):
                        await send_back(incoming, reply)
            return
        async with aclosing(self._drive(slot, lambda: slot.client.relay(incoming), reservation=reservation)) as driven:
            async for frame in driven:
                yield frame

    async def stream_message(self, message_id: str, *, session_id: str | None = None) -> AsyncGenerator[Frame, None]:
        """Answer one message another session sent, in the frames a prompt's stream uses.

        The turn is the terminal's: the message is what the model reads, framed with where it came from, and the
        answer belongs to this chat's own reader. The sender hears back only if the model sends it something with
        ``send_message``.

        Raises:
            KeyError: No such message is waiting; it was answered, or never arrived.
            SessionBusyError: A run is already in progress.
        """
        slot, token = await self.reserve_message_slot(message_id, session_id=session_id)
        try:
            async with aclosing(self.stream_reserved_message(slot, message_id, reservation=token)) as driven:
                async for frame in driven:
                    yield frame
        finally:
            await self.release_slot(slot, token)

    def _take(self, slot: Slot, message_id: str) -> Waiting:
        """Remove and return a waiting message.

        Raises:
            KeyError: Nothing with that id is waiting.
        """
        for index, waiting in enumerate(slot.messages):
            if waiting.id == message_id:
                return slot.messages.pop(index)
        raise KeyError(message_id)

    async def ask(
        self,
        question: str,
        *,
        timeout: float | None = None,
        cache: str | None = None,
        origin: str | None = None,
        session_id: str | None = None,
    ) -> str:
        """Answer a non-streaming side question while holding the target slot's lock."""
        async with self.session_slot(session_id) as slot:
            token = self.try_reserve_slot(slot)
            try:
                if slot.lock.locked():
                    raise SessionBusyError("A run is already in progress; ask again when it ends")
                await slot.lock.acquire()
            finally:
                if slot.reserved_by is token:
                    slot.reserved_by = None
            slot.side = True
            slot.ask_cancelled = False
            kwargs: dict[str, Any] = {"timeout": timeout}
            if cache is not None:
                kwargs["cache"] = cache
            if origin is not None:
                kwargs["origin"] = origin
            task = asyncio.create_task(slot.client.session.ask(question, **kwargs))
            slot.ask_task = task
            try:
                return await task
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task
                if slot.ask_cancelled:
                    raise RunError("Side question cancelled") from None
                raise
            finally:
                if slot.ask_task is task:
                    slot.ask_task = None
                slot.ask_cancelled = False
                slot.side = False
                slot.lock.release()

    async def ask_ephemeral(self, question: str, *, timeout: float | None = None) -> str:
        """Answer an isolated ephemeral side question in this workspace without locking any native session slot."""
        from zettcode.sdk.external_title import ask_external_side

        if not self.ready:
            raise NoModelError(NO_MODEL_MESSAGE)
        async with self.session_slot() as slot:
            return await ask_external_side(slot.client, question, timeout=timeout)

    async def ask_ephemeral_stream(
        self,
        question: str,
        *,
        timeout: float | None = None,
    ) -> AsyncGenerator[Frame, None]:
        """Stream an isolated ephemeral side question in this workspace without locking any native session slot."""
        from zettcode.sdk.events import Finished, ModelStopped, TextDelta
        from zettcode.sdk.external_title import stream_external_side

        if not self.ready:
            raise NoModelError(NO_MODEL_MESSAGE)
        chunks: list[str] = []
        finished_text: str | None = None
        stopped = False
        async with self.session_slot() as slot:
            async with aclosing(stream_external_side(slot.client, question, timeout=timeout)) as stream:
                async for event in stream:
                    if isinstance(event, TextDelta):
                        chunks.append(event.text)
                    elif isinstance(event, Finished) and event.text:
                        finished_text = event.text
                    elif isinstance(event, ModelStopped):
                        stopped = True
                    yield "event", event_payload(event)
        if not stopped:
            yield "result", {"type": "result", "text": finished_text or "".join(chunks)}

    def ask_stream(
        self,
        question: str,
        timeout: float | None,
        *,
        cache: str | None = None,
        origin: str | None = None,
        slot: Slot | None = None,
        reservation: object | None = None,
    ) -> AsyncGenerator[Frame, None]:
        """Answer a side question and yield the answer as it is written, in the frames a prompt uses.

        The question holds the run lock while it is answered, so a prompt cannot start under it and
        ``/runs/cancel`` stops it like any other run; it ends in ``result``, ``error`` or ``cancelled``.
        """
        if slot is None:
            target = self.slot
            token: object | None = self.try_reserve_slot(target)
        else:
            target = slot
            token = reservation
        kwargs: dict[str, Any] = {"timeout": timeout}
        if cache is not None:
            kwargs["cache"] = cache
        if origin is not None:
            kwargs["origin"] = origin
        return self._drive(
            target,
            lambda: target.client.session.ask_stream(question, **kwargs),
            side=True,
            reservation=token,
        )

    async def _drive(
        self,
        slot: Slot,
        start: Callable[[], RunStream],
        request: Request | None = None,
        *,
        side: bool = False,
        reservation: object | None = None,
    ) -> AsyncGenerator[Frame, None]:
        """Hold a slot's lock for the length of one run and yield its frames.

        Args:
            slot: The conversation the run belongs to; it keeps the lock, the run and any pending answer, so a run
                that is no longer the one the reader looks at is neither lost nor mixed up with the one that is.
            start: Makes the SDK's run; called with the lock held, so a failure to start releases it.
            request: The request, when it may ask the client to answer approvals and questions.
            side: The run is a side question; a message that asks to steer is held for the next answer instead,
                because a side question neither joins the conversation nor takes one.
            reservation: Owner token returned by :meth:`try_reserve_slot`, cleared only if still owned by this run.
        """
        if slot.lock.locked():
            if reservation is None or slot.reserved_by is reservation:
                slot.reserved_by = None
            raise SessionBusyError("A run is already in progress; wait for it or cancel it")
        await slot.lock.acquire()
        if reservation is None or slot.reserved_by is reservation:
            slot.reserved_by = None
        slot.side = side
        before_usage = slot.client.usage
        try:
            run = start()
            # Only now is the draft consumed: if the SDK rejects the prompt before starting, the slot is still
            # an unwritten draft and must survive so a corrected retry can find it.
            slot.draft = False
            slot.run = run
            async for event in run:
                steered_msg = self._settle_steered(slot, event)
                payload = event_payload(event)
                if steered_msg is not None and payload.get("type") == "steered":
                    relay_payload: dict[str, object] = {
                        "sender_id": steered_msg.sender_id,
                        "sender": steered_msg.sender,
                        "text": steered_msg.text,
                        "via": steered_msg.via,
                        "hops": steered_msg.hops,
                        "group": getattr(steered_msg, "group", ""),
                    }
                    steered_images = getattr(steered_msg, "images", ())
                    if steered_images:
                        relay_payload["images"] = [
                            {"data": base64.b64encode(pic.data).decode("ascii"), "media_type": pic.media_type}
                            for pic in steered_images[:4]
                        ]
                    payload = {**payload, "relay": relay_payload}
                yield "event", payload
                if request is not None:
                    note = await self._settle(slot, event, request)
                    if note:
                        yield "event", {"type": "notice", "text": note, "level": "warn"}
            result = run.result
            if result is None:
                cancelled_usage = slot.client.usage.since(before_usage)
                yield "cancelled", {"type": "cancelled", "usage": usage_out(cancelled_usage).model_dump()}
            else:
                yield "result", result_payload(result)
        finally:
            slot.pending = None
            current, slot.run = slot.run, None
            slot.side = False
            try:
                if current is not None:
                    await current.aclose()
            finally:
                slot.lock.release()
            self._recover_steered(slot)
            await self._tidy()

    def _start(
        self, slot: Slot, request: Request, handler: ApprovalHandler | None, images: tuple[Image, ...], resume: bool
    ) -> RunStream:
        """Start the SDK's run; kept apart so a failure to start does not look like a failure mid-stream."""
        client = slot.client
        if resume:
            return client.session.resume_stream(
                on_approval=handler, timeout=request.timeout, keep_events=request.keep_events
            )
        prompt = cast(PromptRequest, request)
        return client.prompt(
            prompt.text,
            images=images,
            mentions=prompt.mentions,
            instructions=prompt.instructions,
            cache=prompt.cache,
            on_approval=handler,
            timeout=request.timeout,
            keep_events=request.keep_events,
        )

    async def _settle(self, slot: Slot, event: object, request: Request) -> str | None:
        """Wait for the client's answer when the request asked for one; return a note when none came.

        Called after the event has gone down the stream and before the next one is asked for, which is exactly the
        window in which the SDK leaves a request unanswered and has not yet applied its own default.
        """
        if isinstance(event, ApprovalRequested) and request.approvals.mode == "ask":
            note = await self._hold(slot, Pending("approval", event.call_id, event), request.answer_timeout)
            if note and not event.answered:
                event.deny()
            return note
        if isinstance(event, QuestionAsked) and request.questions == "ask":
            # A question waits for the reader, not for a clock: a decline guessed on their behalf would end the
            # one thing the model asked them. Closing the stream still cancels the run.
            return await self._hold(slot, Pending("question", event.call_id, event), None)
        return None

    async def _hold(self, slot: Slot, pending: Pending, seconds: float | None) -> str | None:
        """Publish a pending request and wait for its answer; return why it gave up, or ``None``.

        An approval passes a deadline so a client that vanished cannot leave a command suspended forever. A
        question passes ``None`` and waits until it is answered or the run is cancelled.
        """
        slot.pending = pending
        try:
            if seconds is None:
                await pending.answered.wait()
                return None
            try:
                await asyncio.wait_for(pending.answered.wait(), seconds)
                return None
            except asyncio.TimeoutError:
                return f"No answer within {seconds:g}s; the command was denied."
        finally:
            slot.pending = None

    async def resolve_approval(
        self, call_id: str, approve: bool, remember: bool = False, *, session_id: str | None = None
    ) -> bool:
        """Answer the approval the target run waits on; ``False`` when it names one that is not waiting."""
        slot = self._slot_for(session_id)
        pending = None if slot is None else slot.pending
        if pending is None or pending.kind != "approval" or pending.call_id != call_id:
            return False
        event = cast(ApprovalRequested, pending.event)
        if event.answered:
            return False
        event.approve(remember=remember) if approve else event.deny()
        pending.answered.set()
        return True

    async def resolve_question(self, call_id: str, answer: str | None, *, session_id: str | None = None) -> bool:
        """Answer, or decline with ``None``, the question the target run waits on."""
        slot = self._slot_for(session_id)
        pending = None if slot is None else slot.pending
        if pending is None or pending.kind != "question" or pending.call_id != call_id:
            return False
        event = cast(QuestionAsked, pending.event)
        if event.answered:
            return False
        event.answer(answer) if answer is not None else event.decline()
        pending.answered.set()
        return True

    async def cancel(self, *, session_id: str | None = None) -> bool:
        """Stop the run or non-streaming side question in progress in ``session_id`` (or current)."""
        slot = self._slot_for(session_id)
        if slot is None:
            return False
        if (run := slot.run) is not None:
            try:
                await run.aclose()
            finally:
                # Closing the SDK stream cannot wake a transport-side wait for an answer.
                if slot.run is run and (pending := slot.pending) is not None:
                    pending.answered.set()
            return True
        if (ask_task := slot.ask_task) is not None and not ask_task.done():
            slot.ask_cancelled = True
            ask_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await ask_task
            return True
        return False

    # -- looking at another conversation -------------------------------------
    async def session_state(self, session_id: str) -> SessionStateOut:
        """Return whether ``session_id`` is open in this process, and its live state when it is.

        A slot this process already holds answers from itself, retaking a read-only lock first as opening does, under
        the switch lock so a probe cannot retake or apply settings while that slot is being switched away. A session
        without a slot is only probed for its lock through ``open_elsewhere``: nothing is spawned and no stored
        conversation is opened, which is what makes checking a lock cheap.
        """
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            slot = self._slot_for(session_id)
            if slot is not None:
                was_locked = bool(slot.client.session.locked)
                if was_locked:
                    slot.client.session.retake()
                    if not slot.client.session.locked:
                        self._reconcile_session_settings(session_id, slot.client)
                        self._apply_session_settings(slot, session_id)
                session = slot.client.session
                return SessionStateOut(
                    id=session.id,
                    open=True,
                    locked=bool(session.locked),
                    usage=usage_out(session.usage),
                    mode=session.mode,
                    bot_id=session.bot_id,
                )
        client = self.maybe_client
        locked = False
        if client is not None:
            locked = await asyncio.to_thread(client.sessions.open_elsewhere, session_id)
        return SessionStateOut(id=session_id, open=False, locked=bool(locked))

    async def open_session(self, session_id: str, *, pin: bool = False) -> Session:
        """Make a stored conversation the current one, whatever the current one is doing.

        Idle, the client simply moves to it. Running, holding unread mail, or holding an unstarted draft, the client
        stays aside and a new one takes the reader to the other conversation; and a conversation that is aside is
        brought back as it is, run and all. ``pin`` keeps the opened slot open under the same switch lock, so a
        concurrent open cannot reuse or tidy it before the caller records that it holds it.

        Raises:
            SessionNotFoundError: No such session is stored.
            SessionLockedError: Another process has it open.
        """
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            slot = self.slot
            if slot.session_id == session_id:
                was_locked = bool(slot.client.session.locked)
                if was_locked:
                    slot.client.session.retake()
                    if not slot.client.session.locked:
                        self._reconcile_session_settings(session_id, slot.client)
                        self._apply_session_settings(slot, session_id)
                if pin:
                    slot.pinned = True
                return slot.client.session
            aside = next((other for other in self._aside if other.session_id == session_id), None)
            if aside is not None:
                was_locked = bool(aside.client.session.locked)
                if was_locked:
                    aside.client.session.retake()
                    if not aside.client.session.locked:
                        self._reconcile_session_settings(session_id, aside.client)
                        self._apply_session_settings(aside, session_id)
                await self._make_current(aside)
                if pin:
                    aside.pinned = True
                return aside.client.session
            if not slot.busy and slot.in_use == 0 and not slot.messages and not slot.draft and not slot.pinned:
                session = await self._switch_slot_session(slot, session_id)
                if pin:
                    slot.pinned = True
                return session
            fresh = await self._spawn(slot.client, stored=True)
            try:
                session = await fresh.client.sessions.open(session_id)
                if self._closing:
                    raise SessionBusyError("Server is shutting down")
                if fresh.client.session.id != session_id:
                    raise SessionBusyError("Session switched concurrently; retry the request")
                fresh.draft = False
                self._adopt_session_settings(fresh, session_id)
            except BaseException:
                await fresh.client.aclose()
                raise
            await self._make_current(fresh)
            if pin:
                fresh.pinned = True
            return session

    async def new_session(self, *, pin: bool = False, mode: str = MODE_GENERAL, bot_id: str | None = None) -> Session:
        """Start an empty conversation and make it the current one, preserving runs, unread mail, and open drafts."""
        normalized_mode = normalize_session_mode(mode)
        normalized_bot = normalize_bot_id(bot_id)
        async with self._switch_lock:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            slot = self.slot
            if not slot.busy and slot.in_use == 0 and not slot.messages and not slot.draft and not slot.pinned:
                session = await self._switch_slot_session(slot, None, mode=normalized_mode, bot_id=normalized_bot)
                if pin:
                    slot.pinned = True
                return session
            fresh = await self._spawn(slot.client)
            try:
                if self._closing:
                    raise SessionBusyError("Server is shutting down")
                if normalized_mode != MODE_GENERAL or normalized_bot is not None:
                    fresh.client.session.set_mode(normalized_mode, bot_id=normalized_bot)
                fresh.draft = True
            except BaseException:
                await fresh.client.aclose()
                raise
            await self._make_current(fresh)
            if pin:
                fresh.pinned = True
            return fresh.client.session

    async def set_session_mode(self, session_id: str, mode: str, *, bot_id: str | None = None) -> Session:
        """Update a conversation's operating mode and Bot link."""
        async with self.session_slot(session_id) as slot:
            session = slot.client.session
            session.set_mode(mode, bot_id=bot_id)
            return session

    async def pin_session(self, session_id: str) -> bool:
        """Keep ``session_id``'s slot open while a front end holds it, even when it is idle and aside."""
        async with self._switch_lock:
            if self._closing:
                return False
            slot = self._slot_for(session_id)
            if slot is None:
                return False
            slot.pinned = True
            return True

    async def unpin_session(self, session_id: str) -> bool:
        """Let ``session_id``'s slot be tidied once idle, releasing it if nothing else needs it."""
        async with self._switch_lock:
            if self._closing:
                return False
            slot = self._slot_for(session_id)
            if slot is None:
                return False
            slot.pinned = False
            await self._tidy()
            return True

    async def close_session(self, session_id: str) -> bool:
        """Release the open slot (and OS session lock) for ``session_id`` when idle."""
        async with self._switch_lock:
            if self._closing:
                return False
            slot = self._slot_for(session_id)
            if slot is None or slot.busy or slot.in_use > 0:
                return False
            slot.draft = False
            slot.pinned = False
            slot.messages.clear()
            slot.steered.clear()
            if slot is self._slot:
                session = slot.client.sessions.new()
                self._apply_session_settings(slot, session.id)
                return True
            if slot in self._aside:
                self._aside.remove(slot)
                self._closing_slots.add(slot)
                try:
                    await slot.client.aclose()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._closing_slots.discard(slot)
                    raise
                else:
                    self._closing_slots.discard(slot)
                return True
            return False

    async def delete_session(self, session_id: str) -> bool:
        """Close any idle slot holding ``session_id`` and permanently delete the session from disk."""
        from zettcode.sdk.errors import SessionNotFoundError
        from zettcode.sdk.session import session_lock_filename

        LOCK_FILE = session_lock_filename()

        started = False

        async def _delete_locked() -> bool:
            nonlocal started
            async with self._switch_lock:
                started = True
                return await _delete()

        async def _delete() -> bool:
            if self._closing:
                raise SessionBusyError("Server is shutting down")
            slot = self._slot_for(session_id)
            if slot is not None and (slot.busy or slot.in_use > 0):
                raise SessionBusyError("Session is busy; wait for it or cancel before deleting")
            # Check disk persistence BEFORE disturbing any live slot so a 404 never switches/clears active state.
            persistence = getattr(getattr(getattr(self.client, "_agent", None), "runtime", None), "persistence", None)
            if persistence is not None:
                try:
                    folder = persistence.session_dir(session_id)
                except ValueError as error:
                    raise SessionNotFoundError(str(error)) from error
                if folder.is_symlink() or not folder.is_dir():
                    raise SessionNotFoundError(f"Unknown session: {session_id}")
                if not any(entry.name != LOCK_FILE for entry in folder.iterdir()):
                    raise SessionNotFoundError(f"Unknown session: {session_id}")

            async def _unbind_bot() -> None:
                from zettcode.sdk.bot_runner import get_default_coordinator

                coordinator = self._bots if self._bots is not None else get_default_coordinator()
                try:
                    await asyncio.to_thread(coordinator.unbind_session, self.settings.workspace, session_id)
                except Exception as error:  # noqa: BLE001 - session is already deleted; surface unbind failure in logs
                    logging.getLogger(__name__).warning(
                        "runner.delete_session.unbind_bot_failed",
                        extra={"session_id": session_id, "reason": str(error)},
                    )

            async def _cleanup_after_delete(*, close_aside: bool) -> None:
                if close_aside and slot is not None:
                    slot.draft = False
                    slot.pinned = False
                    slot.messages.clear()
                    slot.steered.clear()
                    if slot in self._aside:
                        self._aside.remove(slot)
                    self._closing_slots.add(slot)
                    try:
                        await slot.client.aclose()
                    finally:
                        self._closing_slots.discard(slot)
                elif slot is not None and slot is self._slot:
                    slot.draft = False
                    slot.pinned = False
                    slot.messages.clear()
                    slot.steered.clear()
                    if slot.client.session.id != session_id:
                        self._apply_session_settings(slot, slot.client.session.id)
                self._session_settings.pop(session_id, None)
                await _unbind_bot()

            is_aside = slot is not None and slot is not self._slot and slot in self._aside
            if slot is not None:
                slot.in_use += 1
                slot.deleting = True

            try:
                try:
                    if is_aside and slot is not None:
                        await slot.client.sessions.delete(session_id)
                    else:
                        await self.client.sessions.delete(session_id)
                except SessionNotFoundError:
                    # Session disappeared concurrently (e.g. deleted=False); close/tidy any vanished slot,
                    # cached settings, and stale Bot links so nothing stays pointed at a gone session.
                    if slot is not None and slot is self._slot and slot.client.session.id == session_id:
                        try:
                            slot.client.sessions.new()
                        except Exception as switch_err:  # noqa: BLE001
                            logging.getLogger(__name__).warning(
                                "runner.delete_session.reset_vanished_slot_failed",
                                extra={"session_id": session_id, "reason": str(switch_err)},
                            )
                    await _cleanup_after_delete(close_aside=is_aside)
                    raise
                await _cleanup_after_delete(close_aside=is_aside)
                return True
            finally:
                if slot is not None:
                    slot.deleting = False
                    slot.in_use = max(0, slot.in_use - 1)

        # The finalizer itself owns the slot lock, even after the request awaiting it goes away.
        delete_task = asyncio.create_task(_delete_locked())
        self._delete_tasks.add(delete_task)
        caller_cancelled = False

        def _track_done(done: asyncio.Task[bool]) -> None:
            self._delete_tasks.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None and caller_cancelled:
                logging.getLogger(__name__).warning(
                    "runner.delete_session.background_failed",
                    extra={"session_id": session_id, "reason": str(exc)},
                )

        delete_task.add_done_callback(_track_done)
        try:
            return await asyncio.shield(delete_task)
        except asyncio.CancelledError:
            caller_cancelled = True
            if not started:
                delete_task.cancel()
            raise

    async def _make_current(self, slot: Slot) -> None:
        """Look at ``slot``: what was current is put aside while it runs, and closed when it does not."""
        self._refresh_stale_catalog(slot)
        previous = self._slot
        if slot in self._aside:
            self._aside.remove(slot)
        self._slot = slot
        if previous is not None and previous is not slot:
            self._aside.append(previous)
        await self._tidy()

    async def _tidy(self) -> None:
        """Close aside conversations that are idle, unpinned, hold no unread mail, and are not active drafts."""
        to_close: list[Slot] = []
        keep: list[Slot] = []
        idle_drafts: list[Slot] = []
        for slot in self._aside:
            if slot is self._slot or slot.busy or slot.in_use > 0 or slot.messages or slot.pinned:
                keep.append(slot)
            elif slot.draft:
                idle_drafts.append(slot)
            else:
                to_close.append(slot)
        if len(idle_drafts) > _MAX_IDLE_DRAFTS:
            overflow = len(idle_drafts) - _MAX_IDLE_DRAFTS
            to_close.extend(idle_drafts[:overflow])
            keep.extend(idle_drafts[overflow:])
        else:
            keep.extend(idle_drafts)
        self._aside = keep
        self._closing_slots.update(to_close)
        for slot in to_close:
            try:
                await slot.client.aclose()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._closing_slots.discard(slot)
                raise
            else:
                self._closing_slots.discard(slot)

    def _startup_effort_for(self, like: Client) -> str | None:
        """Return the server's startup effort when ``like``'s model takes it, else ``None`` (the session's own)."""
        wanted = self.settings.effort
        if wanted is None:
            return None
        wanted = wanted.strip().lower()
        efforts = getattr(like.model, "efforts", None)
        return wanted if not efforts or wanted in efforts else None

    async def _spawn(self, like: Client, *, stored: bool = False) -> Slot:
        """Open another client, with its own fresh session, working the way ``like`` does.

        The model, effort and harness are copied from ``like``; the permission level comes from the server's
        startup policy, never from a session that merely happens to be ahead of it, so one session's grant
        cannot leak into a new one via a reused client.
        """
        client = await self._open_client(
            model=like.model.name,
            # A stored session reads its own level from its file; another slot's is not a process-wide choice.
            effort=self._startup_effort_for(like) if stored else like.effort,
            permission=None if self.settings.permission is None else self.settings.permission,
            harness=like.harness,
        )
        if client is None:
            raise NoModelError(NO_MODEL_MESSAGE)
        slot = Slot(client)
        try:
            self._warm_client(client)
            await self._join(slot)
        except BaseException:
            await client.aclose()
            raise
        return slot

    @staticmethod
    def _warm_client(client: Client) -> None:
        warm = getattr(client, "warm", None)
        if callable(warm):
            try:
                warm()
            except Exception:  # noqa: BLE001 - pre-warming is best effort
                logging.getLogger(__name__).debug("client pre-warm skipped", exc_info=True)

    # -- the conversation, without running it --------------------------------
    def steer(self, message: str, request: SteerIn | None = None, *, session_id: str | None = None) -> str | None:
        """Send a message into the run in progress; the text the run reports it by, or ``None`` when nothing took it.

        ``request`` carries the pictures and the ``mentions`` switch, as a prompt's does.
        """
        target = self.slot if session_id is None else self._slot_for(session_id)
        if target is None:
            return None
        images = images_of(request) if request is not None else ()
        mentions = bool(getattr(request, "mentions", False))
        return target.client.session.steer(message, images=images, mentions=mentions)

    async def resumable(self) -> ResumeInfo | None:
        """Return where the conversation was interrupted, or ``None`` when it was not."""
        return await self.client.session.resumable()

    # -- the models the config file lists ------------------------------------
    async def models_now(self) -> tuple[ModelInfo, ...]:
        """Return the configured models, from the client when there is one and from the file when there is not."""
        if self._client is not None:
            if self._slot is not None:
                self._refresh_stale_catalog(self._slot)
            return tuple(self._client.models)
        from zettcode.sdk.models import available_models

        return await asyncio.to_thread(available_models, self.settings.workspace, path=self.settings.config_path)

    @property
    def bots(self) -> BotCoordinator:
        """Return the server's Bot coordinator (shared process singleton unless overridden)."""
        if self._bots is None:
            from zettcode.sdk.bot_runner import get_default_coordinator

            self._bots = self._bind_bot_host(get_default_coordinator())
        return self._bots

    def _bind_bot_host(self, coordinator: BotCoordinator) -> BotCoordinator:
        """Let the coordinator dispatch through the Bot conversations this server holds open."""
        coordinator.bind_host(bot_client=lambda bot: self._bot_session_client(bot.session_id, bot.bot_id))
        return coordinator

    def _bot_slot(self, session_id: str | None, bot_id: str | None) -> Slot | None:
        """Return the open slot of the Bot's own conversation, or ``None`` when this server does not host it."""
        if not session_id or not bot_id:
            return None
        slot = self._slot_for(session_id)
        if slot is None or getattr(slot.client.session, "locked", False):
            return None
        if getattr(slot.client.session, "mode", None) != MODE_BOT:
            return None
        if getattr(slot.client.session, "bot_id", None) != bot_id:
            return None
        return slot

    def _bot_session_client(self, session_id: str | None, bot_id: str | None) -> Client | None:
        """Return the client of the Bot's own conversation when this server holds it open."""
        slot = self._bot_slot(session_id, bot_id)
        return None if slot is None else slot.client

    @property
    def harnesses(self) -> HarnessLibrary:
        """Return the server's one library of named harnesses, whatever conversation is current.

        It takes the client's configuration when there is a client and reads the file when there is not, so a reader
        who has not configured a model yet can still install a harness. There is one for the whole process, so its
        downloads are one at a time for every conversation, and ``[harness] use`` is read from the file the server was
        given (``--config``), not the default one.
        """
        if self._harnesses is None:
            from zettcode.sdk.harness_library import HarnessLibrary

            def config() -> ZettCodeConfig:
                from zettcode.sdk.session import config_for

                client = self._client
                if client is not None:
                    return client.config
                return config_for(self.settings.workspace, path=self.settings.config_path, require_models=False)

            self._harnesses = HarnessLibrary(config, settings_file=lambda: self.settings.config_path)
        return self._harnesses

    def ensure_idle(self, what: str) -> None:
        """Refuse ``what`` while a run is going in any conversation, the ones running aside included.

        Raises:
            SessionBusyError: A conversation is running; it imports from the harness folders, and what changes under
                it is not what it was started with.
        """
        if self.running_sessions():
            raise SessionBusyError(f"A run is in progress; {what} when it ends")

    @property
    def current_model(self) -> str | None:
        """Return the model a run would use, or ``None`` before one is configured."""
        return None if self._client is None else self._client.model.name

    async def _open_client(
        self,
        *,
        model: str | None,
        effort: str | None,
        permission: str | None,
        harness: bool | None,
        resume: str | None = None,
    ) -> Client | None:
        """Make a client for this workspace that works the way the arguments say; ``None`` when no model is configured.

        A model is named the way every other layer names one — its display name first, its id only when no display
        name answers — so a client started with ``--model <id>`` is not quietly moved to the first entry. ``harness``
        is named only when it is not ``None``: the SDK takes a missing keyword as "the configured value", and a
        keyword it was given as a value.
        """
        from zettcode.sdk.bot_runner import use_bot_coordinator

        # Resolve ``bots`` here, before the client builds its plugins: the property creates the process-shared
        # coordinator on first use and binds this runner's Bot-session host hook to it, and the Bot orchestrator
        # extension captures the coordinator while it activates. Using the raw ``_bots`` would leave a coordinator
        # this runner created unbound whenever no request has reached ``/bots`` yet, so every dispatch from the
        # server-hosted Bot session would report that the session is not open in this process.
        coordinator = self.bots
        with use_bot_coordinator(coordinator):
            return await self._build_client(
                model=model, effort=effort, permission=permission, harness=harness, resume=resume
            )

    async def _build_client(
        self,
        *,
        model: str | None,
        effort: str | None,
        permission: str | None,
        harness: bool | None,
        resume: str | None,
    ) -> Client | None:
        if self._factory is not None:
            return self._factory()
        from zettcode.sdk import Client
        from zettcode.sdk.models import available_models

        models = await asyncio.to_thread(available_models, self.settings.workspace, path=self.settings.config_path)
        if not models:
            return None
        # A name is resolved by the client, which resolves it as every layer does (the display name first, the
        # model id only when no display name answers). This only decides whether to name one at all: a name that is
        # none of them leaves the model in use at the first entry, as a start with no name does.
        chosen = model
        if model is not None and not any(entry.name == model or entry.model == model for entry in models):
            chosen = None
        # Left out when nobody named one, so the client keeps what the configuration says; the SDK takes a missing
        # keyword as "the configured value" and a keyword it is given as a value.
        if harness is None:
            return await asyncio.to_thread(
                lambda: Client(
                    self.settings.workspace,
                    config_path=self.settings.config_path,
                    model=chosen,
                    effort=effort,
                    permission=permission,
                    resume=resume,
                    sessions_enabled=True,
                )
            )
        return await asyncio.to_thread(
            lambda: Client(
                self.settings.workspace,
                config_path=self.settings.config_path,
                model=chosen,
                effort=effort,
                permission=permission,
                jit_harness=harness,
                resume=resume,
                sessions_enabled=True,
            )
        )

    async def _join(self, slot: Slot) -> None:
        """Become a session the others can address, including direct prompts for hosted Bot sessions."""
        if self._factory is not None:
            return  # a stand-in client has no line to the broker
        await slot.client.join_sessions(lambda message: self._received(slot, message), direct=True)

    def received(self, message: IncomingMessage) -> Receipt:
        """Take a message another session sent to the current conversation; see :meth:`_received`."""
        return self._received(self.slot, message)

    def _received(self, slot: Slot, message: IncomingMessage) -> Receipt:
        """Take a message another session sent to ``slot``: steer the run, or hold it for the next poll.

        Called by the SDK on the event loop with the sender waiting for the answer, so it must not block. A
        ``steer`` message is handed to the run in progress when there is one; the chat sees it in that run's
        stream rather than in its inbox. Everything else is held, and the chat answers it when its next poll asks
        for one — holding is what lets the editor draw the turn as one of its own, with the sender's name on it.
        """
        if self._closing or slot.deleting:
            return Receipt(False, "this session is closing", busy=True)
        if getattr(slot.client.session, "locked", False):
            return Receipt(False, "this session is open read-only in another process", busy=False)
        if message.direct:
            if getattr(slot.client.session, "mode", None) != MODE_BOT:
                return Receipt(False, "direct external messages are only accepted by Bot sessions")
            if not self._inbox_subscribers:
                return Receipt(False, "this Bot session has no active ZettCode host attached")
        if message.mode == MODE_STEER and not message.direct and slot.busy and not slot.side:
            key = self._steer(slot, message)
            if key is not None:
                slot.steered.append((key, message))
                return Receipt(True, disposition="steered")
        if len(slot.messages) >= MAX_INBOX:
            return Receipt(False, f"this chat already has {len(slot.messages)} messages waiting", busy=True)
        self._hold_message(slot, message)
        return Receipt(True, disposition="queued")

    @staticmethod
    def _steer(slot: Slot, message: IncomingMessage) -> str | None:
        """Hand a message to the run in progress, framed for the model; the text it will report it by, or ``None``."""
        return slot.client.session._steer_incoming(message)

    def _hold_message(self, slot: Slot, message: IncomingMessage) -> None:
        """Put a message in the chat's inbox, with the id its client answers it by."""
        self._sequence += 1
        waiting = Waiting(f"message-{self._sequence}", message)
        slot.messages.append(waiting)
        for subscriber in self._inbox_subscribers:
            subscriber.put_nowait((slot.session_id, waiting))

    @staticmethod
    def _message_frame(session_id: str, waiting: Waiting) -> Frame:
        payload: dict[str, object] = {
            "id": waiting.id,
            "session_id": session_id,
            "sender_id": waiting.message.sender_id,
            "sender": waiting.message.sender,
            "text": waiting.message.text,
            "via": waiting.message.via,
            "hops": waiting.message.hops,
        }
        if waiting.message.group:
            payload["group"] = waiting.message.group
        if waiting.message.images:
            payload["images"] = [
                {"data": base64.b64encode(pic.data).decode("ascii"), "media_type": pic.media_type}
                for pic in waiting.message.images[:4]
            ]
        return ("message", payload)

    async def inbox_events(self) -> AsyncIterator[Frame]:
        """Yield ``message`` frames as incoming broker messages wait in any open slot's inbox."""
        queue: asyncio.Queue[tuple[str, Waiting]] = asyncio.Queue()
        self._inbox_subscribers.add(queue)
        try:
            for session_id, waiting in self.waiting_entries(all_slots=True):
                yield self._message_frame(session_id, waiting)
            while True:
                session_id, waiting = await queue.get()
                yield self._message_frame(session_id, waiting)
        finally:
            self._inbox_subscribers.discard(queue)

    def _settle_steered(self, slot: Slot, event: AnyEvent) -> IncomingMessage | None:
        """Forget the message the run just adopted and return it when it came from another session.

        The run reports an adoption as ``Steered``, and only then has the model read it; a message it reports as
        interrupted was adopted first, so there is nothing left here for that event. What no event took is recovered
        when the run ends.
        """
        if isinstance(event, Steered):
            for index, (key, message) in enumerate(slot.steered):
                if key == event.text:
                    del slot.steered[index]
                    return message
        return None

    def _recover_steered(self, slot: Slot) -> None:
        """A run that ended without reading a message leaves it for the next answer instead of losing it."""
        if not slot.steered:
            return
        waiting = [message for _key, message in slot.steered]
        slot.steered.clear()
        for message in waiting:
            self._hold_message(slot, message)

    def waiting(self, *, session_id: str | None = None) -> tuple[Waiting, ...]:
        """Return the messages the target conversation has not answered yet, oldest first."""
        slot = self._slot_for(session_id)
        return () if slot is None else tuple(slot.messages)

    def waiting_entries(
        self, *, session_id: str | None = None, all_slots: bool = False
    ) -> tuple[tuple[str, Waiting], ...]:
        """Return ``(session_id, waiting)`` pairs across the requested slot(s)."""
        targets = self.slots if all_slots else ([slot] if (slot := self._slot_for(session_id)) is not None else [])
        return tuple((slot.session_id, item) for slot in targets for item in slot.messages)

    # -- what a terminal shows around the conversation -----------------------
    async def mentions(self, query: str, limit: int) -> tuple[MentionInfo, ...]:
        """Return the ``@`` resources matching ``query``; the workspace walk runs off the event loop."""
        return await asyncio.to_thread(self.client.mentions, query, limit=limit)

    async def usage_ledger(self) -> WorkspaceUsage:
        """Return what every stored session of the workspace spent."""
        return await self.client.usage_ledger()

    async def global_usage(self) -> GlobalUsage:
        """Return what every owned workspace under the store root spent."""
        return await self.client.global_usage()

    async def session_stats(self, session_ids: list[str] | None) -> tuple[SessionStatsInfo, ...]:
        """Return the stored totals of some sessions, or of the current one."""
        return await self.client.session_stats(session_ids)

    def self_compaction(self) -> tuple[bool | None, bool]:
        """Return the session's own choice and whether self-compaction is in force."""
        return self.client.self_compaction_choice, self.client.self_compaction

    async def use_self_compaction(self, choice: bool | None) -> bool:
        """Save the session's choice; the write runs off the event loop."""
        return await asyncio.to_thread(self.client.use_self_compaction, choice)

    async def check_models(self, timeout: float) -> tuple[ModelCheck, ...]:
        """Ask every configured model one short question."""
        return await self.client.check_models(timeout=timeout)

    async def send(self, to: str, text: str, *, mode: str = MODE_STEER) -> tuple[str, str]:
        """Send a message to another session; return the handle that took it and what it will do with it."""
        delivered = await self.client.send(to, text, mode=mode)
        return delivered.to, delivered.disposition


def result_payload(result: RunResult) -> dict[str, object]:
    """Return a finished run as JSON: its answer, its usage and its tool calls."""
    return result_out(result).model_dump(mode="json")
