"""What the gateway needs from the agent, as an interface, and the implementation that gets it from the SDK.

The gateway's logic (:mod:`.service`) is written against :class:`Backend`, so it can be tested with a backend that
answers from memory. :class:`SdkBackend` is the real one and the only module of the gateway that touches
``zettcode.sdk.Client``: it is a session of its own, registered with the broker like a terminal's, which has a person
at it and runs no model.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from zettcode.modes import MODE_FOLLOWUP
from zettcode.sdk import daemons as sdk_daemons
from zettcode.sdk import harnesses as sdk_harnesses
from zettcode.sdk.client import Client
from zettcode.sdk.errors import ConfigurationError, SendError, SessionLockedError, SessionNotFoundError, ZettCodeError
from zettcode.sdk.external_history import HistoryPage
from zettcode.sdk.models import add_model, available_models, remove_model, update_model
from zettcode.sdk.types import (
    DaemonInfo,
    Delivered,
    Image,
    IncomingMessage,
    Message,
    ModelInfo,
    Peer,
    Receipt,
    SendLimits,
    SessionStatsInfo,
    StreamEvent,
)
from zettcode.wire import HARNESS_CLAUDE_CODE

from .jsonfile import read_json, write_json

#: What the gateway's own session is called, so the sessions it writes to can tell who is speaking.
TITLE = "Web gateway"

#: The file in the gateway's folder that remembers the id of its session, so a restart is the same session to the
#: daemons that were told where to answer.
HOST_FILE = "host.json"

#: Installed external harnesses that lead the catalog, in the order the new-bot form lists them.
KNOWN_HARNESSES = ("codex", HARNESS_CLAUDE_CODE, "agy")


def read_host_session(directory: Path) -> str | None:
    """Return the gateway's remembered host session id from ``host.json``, or ``None`` if absent."""
    data = read_json(directory / HOST_FILE)
    session = data.get("session") if isinstance(data, dict) else None
    return session if isinstance(session, str) and session else None


def write_host_session(directory: Path, session_id: str) -> None:
    """Persist the gateway's host session id to ``host.json`` so restarts keep the same broker identity."""
    write_json(directory / HOST_FILE, {"session": session_id})


def harness_catalog() -> list[dict[str, object]]:
    """Return the installed external harnesses for the page, from their descriptors only.

    No adapter is loaded: this is read when the page opens the New bot form, not when a session starts. Each entry
    carries the harness id and title, the daemon permissions it accepts here and its default, its static models,
    and the collaboration modes its capabilities allow. A harness this platform cannot host a daemon for advertises
    no permissions, no default permission and no collaboration modes, so a form never offers a start that would fail.
    """
    backends = sdk_harnesses.external_backends()
    order = [name for name in KNOWN_HARNESSES if name in backends]
    order += sorted(name for name in backends if name not in KNOWN_HARNESSES)
    entries: list[dict[str, object]] = []
    for harness in order:
        backend = backends[harness]
        capabilities = backend.descriptor.capabilities
        supported = sdk_harnesses.daemon_supported(capabilities)
        collaboration_modes: list[str] = []
        if supported:
            collaboration_modes = (
                ["default", "plan"] if capabilities.daemon_plan and capabilities.user_questions else ["default"]
            )
        entries.append(
            {
                "id": harness,
                "title": backend.title,
                "permissions": list(sdk_harnesses.daemon_permissions(harness, capabilities)),
                "default_permission": sdk_harnesses.daemon_default_permission(harness, capabilities),
                "models": [{"id": model.id, "label": model.label} for model in backend.descriptor.models],
                "collaboration_modes": collaboration_modes,
            }
        )
    return entries


async def harness_model_choices(harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
    """Return the model choices an installed harness offers for a workspace, and whether they are fallback."""
    backend = sdk_harnesses.external_backends().get(harness)
    if backend is None:
        raise ValueError(f"no external harness called {harness!r}")
    models, fallback = await backend.discover_models(workspace)
    return [(model.id, model.label) for model in models], fallback


def installed_harness_supports_effort(harness: str) -> bool:
    """Return whether an installed harness's daemon accepts a reasoning effort at all."""
    backend = sdk_harnesses.external_backends().get(harness)
    if backend is None:
        return False
    capabilities = backend.descriptor.capabilities
    return capabilities.select_effort or capabilities.open_effort


async def harness_history_page(
    session_id: str, workspace: str, harness: str, *, before: int | None = None, limit: int = 200
) -> HistoryPage:
    """Read a page of a harness daemon's local journal; an absent or unreadable journal is not found."""
    if not 1 <= limit <= 200 or (before is not None and before < 1):
        raise ValueError("invalid external history page bounds")
    try:
        return await sdk_daemons.daemon_history_page(workspace, session_id, harness, before=before, limit=limit)
    except (ValueError, OSError, RuntimeError) as error:
        raise SessionNotFoundError(f"Cannot read the local external history for {session_id}: {error}") from error


def harness_history_stamp(session_id: str, workspace: str, harness: str) -> tuple[int, int] | None:
    """Return a value that moves when a harness daemon's local journal does, or ``None`` when it has none."""
    return sdk_daemons.daemon_history_stamp(workspace, session_id, harness)


class GatewayStartError(ZettCodeError):
    """The gateway could not become an external session, or another gateway already holds it."""


class Backend(ABC):
    """The agent as the gateway sees it: who is there, what they said, and how to speak to them."""

    #: The ledger readers :meth:`session_totals` keeps between calls; made on the first one.
    _usage_readers: sdk_daemons.UsageReaders | None = None

    @property
    def external(self) -> bool:
        """Whether this backend is an external broker session rather than a model-backed one."""
        return False

    @property
    @abstractmethod
    def gateway_id(self) -> str:
        """Return the id the gateway is registered under: what a daemon replies to."""

    @property
    @abstractmethod
    def handle(self) -> str:
        """Return the name the others call the gateway by, or an empty string before it is registered."""

    @property
    @abstractmethod
    def reachable(self) -> bool:
        """Return whether the broker is connected: without it nobody can be written to."""

    @property
    @abstractmethod
    def limits(self) -> SendLimits:
        """Return what the broker accepts from a sender."""

    @abstractmethod
    async def start(self, on_message: Callable[[IncomingMessage], Receipt], on_change: Callable[[], None]) -> None:
        """Become reachable. ``on_message`` is told of each message another session sends; ``on_change`` of any
        change in who is there or whether the broker is."""

    @abstractmethod
    async def close(self) -> None:
        """Leave the broker and release the session. Safe to call twice."""

    @abstractmethod
    def peers(self) -> tuple[Peer, ...]:
        """Return the other registered sessions, from memory."""

    def watch(self, session_id: str) -> None:  # noqa: B027 - a backend with no streams watches nothing
        """Ask to be told what a session's turns say as they happen. Asking twice is the same as once."""

    def unwatch(self, session_id: str) -> None:  # noqa: B027
        """Stop being told what a session's turns say."""

    def on_stream(self, callback: Callable[[StreamEvent], None]) -> None:  # noqa: B027
        """Call ``callback`` on the event loop with every event of a watched session's turn."""

    def observe(self, callback: Callable[[dict[str, Any]], None] | None) -> None:  # noqa: B027
        """Call ``callback`` with every message that passes through the broker, and when who is here changes."""

    async def graph(self) -> dict[str, Any]:
        """Return the broker's picture of who talks to whom (see ``Client.traffic_graph``); empty without a broker."""
        return {"sessions": [], "groups": [], "edges": [], "recent": []}

    async def older(self, before: int, limit: int, group: str = "") -> dict[str, Any]:
        """Return the stored messages before id ``before`` (see ``Client.traffic_older``); a group's own with ``group``."""
        return {"messages": [], "more": False}

    async def send_group(self, group: str, text: str) -> list[Delivered]:
        """Write to a group chat as the person at the gateway and return who took it (see ``Client.send_group``)."""
        raise SendError("offline", "not connected to the session broker")

    async def join_group(self, group: str) -> None:
        """Make the gateway a member of a group so that it can write to it (see ``Client.join_group``)."""
        raise SendError("offline", "not connected to the session broker")

    async def add_group_member(self, group: str, session_id: str) -> None:
        """Add another session to a group as the broker owner."""
        raise SendError("offline", "not connected to the session broker")

    async def remove_group_member(self, group: str, session_id: str) -> None:
        """Remove a session from a group as the broker owner, best effort after a failed join."""
        raise SendError("offline", "not connected to the session broker")

    async def create_group(self, group: str, members: list[str]) -> None:
        """Create a group with these members as the broker owner; the broker names a refusal (``duplicate``...)."""
        raise SendError("offline", "not connected to the session broker")

    async def delete_group(self, group: str) -> None:
        """Delete a group as the broker owner. Its stored messages go with it."""
        raise SendError("offline", "not connected to the session broker")

    async def timeline(self, since: float, until: float, limit: int) -> dict[str, Any]:
        """Return the stored messages of a stretch of the past (see ``Client.traffic_timeline``)."""
        return {"messages": [], "truncated": False, "span": None, "now": until}

    @abstractmethod
    async def send(self, to: str, text: str, *, direct: bool = False, images: Sequence[Image] = ()) -> Delivered:
        """Send a message as the person at the gateway and return once the session has taken it.

        A backend sends it as the person at the gateway and never steers a turn the page does not show: a message
        waits for the session's current request to end (see the implementation for the mode it uses).

        With ``direct``, a session that can (``Peer.direct``) runs it as its reader's own prompt and sends its final
        answer back here; for any other the flag is ignored. Pictures (``images``) may accompany a ``direct`` message
        or a reader-originated (``via="user"``, non-external) message to a session whose ``direct`` flag is set;
        other targets are refused ``invalid``.

        Raises:
            zettcode.sdk.errors.SendError: Nobody was reached, and why.
        """

    def locked(self, session_id: str, workspace: str) -> bool:  # noqa: ARG002
        """Return whether another process has this stored session open (its lock is held)."""
        return False

    @abstractmethod
    async def history(self, session_id: str, workspace: str) -> list[Message]:
        """Return a stored conversation of any session, or raise ``SessionNotFoundError``."""

    @abstractmethod
    def stamp(self, session_id: str, workspace: str) -> tuple[int, int] | None:
        """Return a value that changes when the stored conversation does, or ``None`` when there is none."""

    @abstractmethod
    def models(self) -> list[ModelInfo]:
        """Return the models a daemon can run on, the first being the default."""

    @abstractmethod
    def add_model(self, entry: dict[str, object]) -> list[ModelInfo]:
        """Write a model into the configuration file and return every model it now lists (``ValueError`` if unusable)."""

    @abstractmethod
    def update_model(self, name: str, changes: dict[str, object]) -> list[ModelInfo]:
        """Change one model; a key whose value is ``None`` is removed, and the token is kept unless given."""

    @abstractmethod
    def remove_model(self, name: str) -> list[ModelInfo]:
        """Remove one model; the last cannot go (``ValueError``)."""

    @abstractmethod
    def harnesses(self) -> list[dict[str, object]]:
        """Return the installed external harnesses and what a form and the page need to know about each."""

    @abstractmethod
    def harness_supports_effort(self, harness: str) -> bool:
        """Return whether a harness's daemon accepts a reasoning effort at all."""

    @abstractmethod
    async def harness_models(self, harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
        """Return an external harness's model choices for a workspace, and whether they fell back to static ones."""

    @abstractmethod
    async def external_history(
        self, session_id: str, workspace: str, harness: str, *, before: int | None = None, limit: int = 200
    ) -> HistoryPage:
        """Return a page of a harness daemon's local external journal, or raise ``SessionNotFoundError``."""

    @abstractmethod
    def external_stamp(self, session_id: str, workspace: str, harness: str) -> tuple[int, int] | None:
        """Return a value that changes when a harness daemon's local external journal does, or ``None``."""

    @abstractmethod
    def daemons(self) -> list[DaemonInfo]:
        """Return every daemon on this machine, newest first."""

    @property
    @abstractmethod
    def store_root(self) -> Path | None:
        """Return the folder the sessions are stored in, or ``None`` for the user's own."""

    def session_totals(self, wanted: dict[str, list[str]], unplaced: Sequence[str] = ()) -> dict[str, SessionStatsInfo]:
        """Return what sessions have spent (requests, tokens, cached share), given the ids by the folder they work in.

        ``unplaced`` are ids whose folder is not known; they are looked for in the store. The readers are kept, so a
        page that polls costs a look at what changed. It reads stored conversations, so a caller runs it off the event
        loop.
        """
        if self._usage_readers is None:
            self._usage_readers = sdk_daemons.UsageReaders()
        return sdk_daemons.session_totals(wanted, store=self.store_root, unplaced=unplaced, readers=self._usage_readers)

    @abstractmethod
    async def spawn(
        self,
        workspace: Path,
        *,
        model: str | None,
        effort: str | None,
        resume: str | None,
        name: str | None,
        permission: str,
        system_prompt: str | None = None,
        harness: str | None = None,
        collaboration_mode: Literal["default", "plan"] | None = None,
    ) -> DaemonInfo:
        """Start a daemon and return it once it can be messaged."""

    @abstractmethod
    async def stop(self, session_id: str, *, force: bool) -> str:
        """Stop a daemon and keep its record, listed as offline, and say what happened."""

    @abstractmethod
    async def delete(self, session_id: str) -> str:
        """Remove a stopped daemon for good, record and conversation, and say what happened."""

    @abstractmethod
    def log(self, session_id: str, lines: int) -> str:
        """Return the end of a daemon's own log."""


class SdkBackend(Backend):
    """The backend that is a real session: an SDK client that joined the broker, and the SDK's daemon calls."""

    def __init__(self, workspace: Path, directory: Path) -> None:
        """Remember where the gateway's session works and where it keeps its id; nothing starts until :meth:`start`."""
        self.workspace = workspace
        self.directory = directory
        self._client: Client | None = None

    # -- the session ------------------------------------------------------------------------------
    async def start(self, on_message: Callable[[IncomingMessage], Receipt], on_change: Callable[[], None]) -> None:
        """Make the client, take its old id back when it has one, join the broker and watch who is there.

        Raises:
            GatewayStartError: No model is configured (the session needs one to exist, though it never calls it), or
                another gateway holds the session.
        """
        self.workspace.mkdir(parents=True, exist_ok=True)
        client = self._build(self._remembered())
        try:
            if client.session.locked:
                raise GatewayStartError("another gateway is already running for this user")
            if client.session.title is None:
                await client.session.rename(TITLE)
            self._remember(client.session.id)
            if not await client.join_sessions(on_message):
                raise GatewayStartError("sessions are switched off in the configuration, so nothing can be reached")
        except BaseException:
            await client.aclose()
            raise
        client.watch_peers(on_change)
        self._client = client

    def _build(self, resume: str | None) -> Client:
        """Return the client; a session that was remembered and has since gone is replaced by a new one."""
        settings = {
            "sessions_enabled": True,
            "update_enabled": False,
            "plugins_enabled": False,
            "mcp_enabled": False,
            "skills_enabled": False,
            "agents_md_enabled": False,
            "ask_user_enabled": False,
            "subagent_enabled": False,
            "permission": "deny",
        }
        try:
            return Client(self.workspace, resume=resume, **settings)  # type: ignore[arg-type]
        except SessionNotFoundError:
            return Client(self.workspace, **settings)  # type: ignore[arg-type]
        except ConfigurationError as error:
            raise GatewayStartError(f"{error}. Add a model with `zettcode` (/config) or in the config file.") from error
        except SessionLockedError as error:
            raise GatewayStartError("another gateway is already running for this user") from error

    def _remembered(self) -> str | None:
        return read_host_session(self.directory)

    def _remember(self, session_id: str) -> None:
        write_host_session(self.directory, session_id)

    @property
    def client(self) -> Client:
        """Return the client; asking before :meth:`start` is a bug of the caller's."""
        if self._client is None:
            raise GatewayStartError("the gateway has not started")
        return self._client

    @property
    def store_root(self) -> Path | None:
        return self.client.config.store

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.watch_peers(None)
            await client.aclose()

    # -- who is there and what was said -----------------------------------------------------------
    @property
    def gateway_id(self) -> str:
        return self.client.session.id

    @property
    def handle(self) -> str:
        return self.client.handle

    @property
    def reachable(self) -> bool:
        return self._client is not None and self._client.reachable

    @property
    def limits(self) -> SendLimits:
        return self.client.send_limits

    def peers(self) -> tuple[Peer, ...]:
        return self.client.peers()

    def watch(self, session_id: str) -> None:
        self.client.watch(session_id)

    def unwatch(self, session_id: str) -> None:
        self.client.unwatch(session_id)

    def on_stream(self, callback: Callable[[StreamEvent], None]) -> None:
        self.client.watch_streams(callback)

    def observe(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self.client.watch_traffic(callback)

    async def graph(self) -> dict[str, Any]:
        return await self.client.traffic_graph()

    async def older(self, before: int, limit: int, group: str = "") -> dict[str, Any]:
        return await self.client.traffic_older(before, limit, group)

    async def send_group(self, group: str, text: str) -> list[Delivered]:
        return await self.client.send_group(group, text, mode=MODE_FOLLOWUP)

    async def join_group(self, group: str) -> None:
        await self.client.join_group(group)

    async def timeline(self, since: float, until: float, limit: int) -> dict[str, Any]:
        return await self.client.traffic_timeline(since, until, limit)

    async def send(self, to: str, text: str, *, direct: bool = False, images: Sequence[Image] = ()) -> Delivered:
        # A page keeps a conversation instead of watching the session's live turn, so its message never steers one:
        # a person typing here cannot see what they would be interrupting.
        return await self.client.send(to, text, direct=direct, mode=MODE_FOLLOWUP, images=images)

    def locked(self, session_id: str, workspace: str) -> bool:
        return self.client.sessions.open_elsewhere(session_id, workspace=workspace or None)

    async def history(self, session_id: str, workspace: str) -> list[Message]:
        return await self.client.sessions.history_of(session_id, workspace=workspace or None, full=True)

    def stamp(self, session_id: str, workspace: str) -> tuple[int, int] | None:
        return self.client.sessions.stamp(session_id, workspace=workspace or None)

    # -- daemons ----------------------------------------------------------------------------------
    def models(self) -> list[ModelInfo]:
        workspace = getattr(self, "workspace", None)
        return list(available_models(workspace if workspace is not None else Path.cwd()))

    def add_model(self, entry: dict[str, object]) -> list[ModelInfo]:
        return list(add_model(entry))

    def update_model(self, name: str, changes: dict[str, object]) -> list[ModelInfo]:
        return list(update_model(name, changes))

    def remove_model(self, name: str) -> list[ModelInfo]:
        return list(remove_model(name))

    def harnesses(self) -> list[dict[str, object]]:
        return harness_catalog()

    def harness_supports_effort(self, harness: str) -> bool:
        return installed_harness_supports_effort(harness)

    async def harness_models(self, harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
        return await harness_model_choices(harness, workspace)

    async def external_history(
        self, session_id: str, workspace: str, harness: str, *, before: int | None = None, limit: int = 200
    ) -> HistoryPage:
        return await harness_history_page(session_id, workspace, harness, before=before, limit=limit)

    def external_stamp(self, session_id: str, workspace: str, harness: str) -> tuple[int, int] | None:
        return harness_history_stamp(session_id, workspace, harness)

    def daemons(self) -> list[DaemonInfo]:
        return sdk_daemons.list_daemons()

    async def spawn(
        self,
        workspace: Path,
        *,
        model: str | None,
        effort: str | None,
        resume: str | None,
        name: str | None,
        permission: str,
        system_prompt: str | None = None,
        harness: str | None = None,
        collaboration_mode: Literal["default", "plan"] | None = None,
    ) -> DaemonInfo:
        return await sdk_daemons.spawn_daemon(
            workspace,
            model=model,
            effort=effort,
            resume=resume,
            name=name,
            permission=permission,
            system_prompt=system_prompt,
            harness=harness,
            collaboration_mode=collaboration_mode,
        )

    async def stop(self, session_id: str, *, force: bool) -> str:
        return await sdk_daemons.stop_daemon(session_id, force=force, keep=True)

    async def delete(self, session_id: str) -> str:
        return await sdk_daemons.delete_daemon(session_id)

    def log(self, session_id: str, lines: int) -> str:
        return sdk_daemons.daemon_log(session_id, lines=lines)
