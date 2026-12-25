"""A gateway backend that answers from memory, for the tests and for ``docs/scripts/gateway_demo.py``.

It stands in for the SDK and the broker and nothing else: the gateway's own logic, its web application and its page
run for real on top of it. With ``simulate`` set it also plays the part of the daemons -- a message sent to one makes
it work for a moment, run a tool or two and answer -- which is what makes the page worth looking at.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import itertools
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from zettcode.gateway.backend import Backend
from zettcode.gateway.chat import strip_reply_request
from zettcode.sdk.errors import ConfigurationError, SendError, SessionNotFoundError
from zettcode.sdk.external_history import HistoryEvent, HistoryPage
from zettcode.sdk.types import (
    DaemonInfo,
    Delivered,
    Image,
    IncomingMessage,
    Message,
    ModelInfo,
    Peer,
    Receipt,
    Relay,
    SendLimits,
    StreamEvent,
    ToolCallInfo,
)

GATEWAY_ID = "01gateway-0000-0000-0000-000000000000"

#: Bytes one event of a simulated local external journal takes, so byte-offset cursors follow ``HistoryPage``.
EXTERNAL_EVENT_BYTES = 100

#: What an installed harness catalog looks like without installing adapters: the three known harnesses.
HARNESS_CATALOG: list[dict[str, object]] = [
    {
        "id": "codex",
        "title": "Codex",
        "permissions": ["read-only", "workspace-write"],
        "default_permission": "workspace-write",
        "models": [],
        "collaboration_modes": ["default", "plan"],
    },
    {
        "id": "claude-code",
        "title": "Claude Code",
        "permissions": ["deny", "auto"],
        "default_permission": "auto",
        "models": [{"id": "sonnet", "label": "Claude Sonnet (fallback alias)"}],
        "collaboration_modes": ["default"],
    },
    {
        "id": "agy",
        "title": "AGY",
        "permissions": ["auto"],
        "default_permission": "auto",
        "models": [],
        "collaboration_modes": ["default"],
    },
]


def model(name: str, *efforts: str, window: int = 200_000, multimodal: bool = False) -> ModelInfo:
    """Return a configured model the way the SDK lists one."""
    return ModelInfo(
        name=name, model=name, context_window=window, multimodal=multimodal, efforts=tuple(efforts), api="chat"
    )


class FakeBackend(Backend):
    """Everything the gateway asks of the agent, kept in dictionaries a test can read and change."""

    def __init__(self, *, simulate: bool = False, workspace: Path | None = None) -> None:
        self.simulate = simulate
        self.workspace = workspace
        self._id = GATEWAY_ID
        self._handle = "web-gateway"
        self._reachable = True
        self._limits = SendLimits()
        self.model_list = [model("fast", "low", "high"), model("deep", "low", "medium", "high", multimodal=True)]
        self.model_edits: list[tuple[Any, ...]] = []
        #: The installed external harnesses the page is offered, and what each one's model discovery answers.
        self.harness_list: list[dict[str, object]] = copy.deepcopy(HARNESS_CATALOG)
        self.harness_model_answers: dict[str, tuple[list[tuple[str, str]], bool]] = {
            "codex": ([], False),
            "claude-code": ([("sonnet", "Claude Sonnet (fallback alias)")], True),
            "agy": ([], True),
        }
        #: The harnesses whose daemon accepts a reasoning effort, as the installed descriptors declare.
        self.harness_efforts: set[str] = {"codex", "agy"}
        self.harness_models_asked: list[tuple[str, Path]] = []
        #: The local journal pages and stamps of harness daemons, keyed by session id.
        self.external_pages: dict[str, HistoryPage] = {}
        self.external_stamps: dict[str, tuple[int, int]] = {}
        self.external_asked: list[tuple[str, str, str, int | None, int]] = []
        #: Journals made by :meth:`set_external_history`, and the most events one of their pages holds.
        self._external_events: dict[str, tuple[HistoryEvent, ...]] = {}
        self._external_page_sizes: dict[str, int] = {}
        self.daemon_list: dict[str, DaemonInfo] = {}
        #: What each session has spent, as the ledger would say, and the folders the last lookup was asked about.
        self.totals: dict[str, Any] = {}
        self.totals_asked: dict[str, list[str]] = {}
        self.unplaced_asked: list[str] = []
        self.peer_list: dict[str, Peer] = {}
        self.histories: dict[str, list[Message]] = {}
        self.stamps: dict[str, int] = {}
        self.sent: list[tuple[str, str]] = []
        #: For each send, whether it was run as the session's own prompt (the flag was set and the session can).
        self.direct_sent: list[bool] = []
        #: The pictures each send carried, parallel to ``sent``.
        self.pictures_sent: list[tuple[Image, ...]] = []
        #: The sessions whose turns the gateway asked to see, and who it told.
        self.watched: set[str] = set()
        self.stream_listener: Callable[[StreamEvent], None] | None = None
        self.traffic_listener: Callable[[dict[str, Any]], None] | None = None
        self.graph_data: dict[str, Any] = {"sessions": [], "groups": [], "edges": [], "recent": []}
        self.timeline_asked: list[tuple[float, float, int]] = []
        #: Sessions another process is taken to have open.
        self.locked_ids: set[str] = set()
        self.spawned: list[dict[str, object]] = []
        self.stopped: list[str] = []
        self.group_sent: list[tuple[str, str]] = []
        self.joined: list[str] = []
        self.invited: list[tuple[str, str]] = []
        self.removed_members: list[tuple[str, str]] = []
        self.created_groups: list[tuple[str, list[str]]] = []
        self.deleted_groups: list[str] = []
        self.deleted: list[str] = []
        self.logs: dict[str, str] = {}
        self.fail: SendError | None = None
        self.fail_spawn: Exception | None = None
        self.on_message: Callable[[IncomingMessage], Receipt] | None = None
        self.on_change: Callable[[], None] | None = None
        self.started = False
        self.closed = False
        self._numbers = itertools.count(1)
        self._tasks: set[asyncio.Task[None]] = set()

    # -- the session ------------------------------------------------------------------------------
    @property
    def gateway_id(self) -> str:
        return self._id

    @property
    def handle(self) -> str:
        return self._handle

    @property
    def reachable(self) -> bool:
        return self._reachable

    @property
    def limits(self) -> SendLimits:
        return self._limits

    async def start(self, on_message: Callable[[IncomingMessage], Receipt], on_change: Callable[[], None]) -> None:
        self.on_message, self.on_change, self.started = on_message, on_change, True

    async def close(self) -> None:
        self.closed = True
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def watch(self, session_id: str) -> None:
        self.watched.add(session_id)

    def unwatch(self, session_id: str) -> None:
        self.watched.discard(session_id)

    def on_stream(self, callback: Callable[[StreamEvent], None]) -> None:
        self.stream_listener = callback

    def stream(self, session_id: str, kind: str, **fields: Any) -> None:
        """Say what a turn running in a session just did, as the broker would have told the gateway."""
        assert self.stream_listener is not None
        self.stream_listener(StreamEvent(session_id, kind, **fields))

    def observe(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self.traffic_listener = callback

    def traffic(self, line: dict[str, Any]) -> None:
        """Say what the broker saw pass, as an observer is told."""
        assert self.traffic_listener is not None
        self.traffic_listener(line)

    async def graph(self) -> dict[str, Any]:
        if not self._reachable:
            raise SendError("offline", "There is no session broker")
        return self.graph_data

    @property
    def store_root(self) -> Path | None:
        return None

    async def older(self, before: int, limit: int, group: str = "") -> dict[str, Any]:
        pool = self.graph_data["recent"]
        if group:
            if not any(g["name"] == group for g in self.graph_data["groups"]):
                raise SendError("unknown", f"there is no group #{group}")
            pool = [m for m in pool if m["to"].get("kind") == "group" and m["to"].get("name") == group]
        found = [m for m in pool if not before or m["id"] < before][-limit:]
        return {"messages": found, "more": bool(found) and found[0]["id"] > 1}

    async def send_group(self, group: str, text: str) -> list[Delivered]:
        if self.fail is not None:
            raise self.fail
        found = next((g for g in self.graph_data["groups"] if g["name"] == group), None)
        if found is None:
            raise SendError("unknown", f"there is no group #{group}")
        if self._id not in found["members"]:
            raise SendError("denied", f"only a member of #{group} may write to it")
        self.group_sent.append((group, text))
        return [Delivered(sid[:4], "queued") for sid in found["members"] if sid != self._id]

    async def join_group(self, group: str) -> None:
        found = next((g for g in self.graph_data["groups"] if g["name"] == group), None)
        if found is None:
            raise SendError("unknown", f"there is no group #{group}")
        found["members"].append(self._id)
        self.joined.append(group)

    async def add_group_member(self, group: str, session_id: str) -> None:
        found = next((g for g in self.graph_data["groups"] if g["name"] == group), None)
        if found is None:
            raise SendError("unknown", f"there is no group #{group}")
        found["members"].append(session_id)
        self.invited.append((group, session_id))

    async def create_group(self, group: str, members: list[str]) -> None:
        if any(g["name"] == group for g in self.graph_data["groups"]):
            raise SendError("duplicate", f"#{group} already exists")
        self.graph_data["groups"].append({"name": group, "created": 1.0, "members": list(members), "last": None})
        self.created_groups.append((group, list(members)))

    async def delete_group(self, group: str) -> None:
        if not any(g["name"] == group for g in self.graph_data["groups"]):
            raise SendError("unknown", f"there is no group #{group}")
        self.graph_data["groups"] = [g for g in self.graph_data["groups"] if g["name"] != group]
        self.deleted_groups.append(group)

    async def remove_group_member(self, group: str, session_id: str) -> None:
        found = next((g for g in self.graph_data["groups"] if g["name"] == group), None)
        if found is None:
            raise SendError("unknown", f"there is no group #{group}")
        found["members"] = [member for member in found["members"] if member != session_id]
        self.removed_members.append((group, session_id))

    async def timeline(self, since: float, until: float, limit: int) -> dict[str, Any]:
        self.timeline_asked.append((since, until, limit))
        return {
            "messages": [m for m in self.graph_data["recent"] if since <= m["ts"] <= until],
            "span": None,
            "now": until,
        }

    def changed(self) -> None:
        """Tell the gateway something moved, as the broker client would."""
        if self.on_change is not None:
            self.on_change()

    def set_reachable(self, value: bool) -> None:
        self._reachable = value
        self.changed()

    def set_limits(self, limits: SendLimits) -> None:
        self._limits = limits

    # -- who is there -----------------------------------------------------------------------------
    def peers(self) -> tuple[Peer, ...]:
        return tuple(self.peer_list.values())

    def add_peer(
        self,
        session_id: str,
        handle: str,
        *,
        workspace: str = "",
        title: str = "",
        kind: str = "zettcode",
        status: str = "idle",
        direct: bool = False,
        harness: str | None = None,
    ) -> Peer:
        peer = Peer(session_id, handle, title, workspace, status, kind, direct, harness=harness or "zettcode")
        self.peer_list[session_id] = peer
        self.changed()
        return peer

    def set_status(self, session_id: str, status: str) -> None:
        self.peer_list[session_id] = dataclasses.replace(self.peer_list[session_id], status=status)
        self.changed()

    def add_daemon(
        self,
        session_id: str,
        workspace: str,
        *,
        name: str | None = None,
        status: str = "idle",
        model_name: str | None = "fast",
        permission: str = "safe",
        online: bool = True,
        started_at: float | None = None,
        title: str | None = None,
        direct: bool = False,
        system_prompt: str | None = None,
        harness: str | None = None,
        effort: str | None = None,
        collaboration_mode: Literal["default", "plan"] = "default",
    ) -> DaemonInfo:
        info = DaemonInfo(
            session_id=session_id,
            workspace=workspace,
            status=status,
            name=name,
            title=title,
            model=model_name,
            effort=effort,
            permission=permission,
            system_prompt=system_prompt,
            pid=4000 + next(self._numbers),
            started_at=started_at if started_at is not None else time.time(),
            harness=harness or "zettcode",
            collaboration_mode=collaboration_mode,
        )
        self.daemon_list[session_id] = info
        if online and status != "dead":
            handle = (name or title or session_id[:8]).lower().replace(" ", "-")
            self.peer_list[session_id] = Peer(
                session_id,
                handle,
                title or "",
                workspace,
                "idle",
                "zettcode",
                direct,
                harness=harness or "zettcode",
            )
        self.changed()
        return info

    def say(self, session_id: str, *messages: Message) -> None:
        """Append to a stored conversation and move its stamp, as a daemon writing a turn would."""
        self.histories.setdefault(session_id, []).extend(messages)
        self.stamps[session_id] = self.stamps.get(session_id, 0) + 1
        self.changed()

    # -- sending ----------------------------------------------------------------------------------
    def locked(self, session_id: str, workspace: str) -> bool:
        return session_id in self.locked_ids

    async def send(self, to: str, text: str, *, direct: bool = False, images: Sequence[Image] = ()) -> Delivered:
        if self.fail is not None:
            raise self.fail
        peer = self.peer_list.get(to)
        if peer is None:
            raise SendError("unknown", f"no active session is called '{to}'")
        self.sent.append((to, text))
        self.pictures_sent.append(tuple(images))
        directly = direct and peer.direct
        self.direct_sent.append(directly)
        # What a session that runs it as its own prompt stores is the text alone; any other keeps who sent it.
        relay = None if directly else Relay(self._id, self._handle, "user", 1)
        busy = peer.status == "working"
        if to in self.daemon_list and not busy:
            self.say(to, Message("user", text, relay=relay, pictures=tuple(images), images=len(images)))
        if self.simulate and to in self.daemon_list:
            self._spawn_task(self._work(to, text))
        return Delivered(peer.handle, "queued" if busy else "started", directly)

    def _spawn_task(self, coroutine: object) -> None:
        task = asyncio.ensure_future(coroutine)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _work(self, session_id: str, text: str) -> None:
        """Play a daemon: work for a moment, run two tools, and answer in words and with ``send_message``."""
        await asyncio.sleep(0.2)
        self.set_status(session_id, "working")
        await asyncio.sleep(1.0)
        asked = strip_reply_request(text)
        call = ToolCallInfo("c1", "grep", {"pattern": "TODO", "path": "src"})
        self.say(session_id, Message("assistant", "", tool_calls=(call,)))
        await asyncio.sleep(0.6)
        self.say(session_id, Message("tool", "src/api.py:42: TODO handle timeout", tool_call_id="c1", tool_name="grep"))
        await asyncio.sleep(0.6)
        note = (
            f'I looked into "{asked[:60]}".\n\nFound one open item in `src/api.py`:\n\n'
            "```python\ndef fetch(url):\n    # TODO handle timeout\n    return get(url)\n```\n"
        )
        reply = ToolCallInfo("c2", "send_message", {"to": self._id, "message": note})
        self.say(session_id, Message("assistant", "Done - reported back.", tool_calls=(reply,)))
        self.set_status(session_id, "idle")
        if self.on_message is not None:
            peer = self.peer_list[session_id]
            self.on_message(IncomingMessage(session_id, peer.handle, note, via="agent", hops=2))

    def inbound(self, session_id: str, handle: str, text: str, *, via: str = "agent", group: str = "") -> Receipt:
        """Deliver a message to the gateway, as the broker would."""
        assert self.on_message is not None
        return self.on_message(IncomingMessage(session_id, handle, text, via=via, group=group))

    # -- stored conversations ---------------------------------------------------------------------
    async def history(self, session_id: str, workspace: str) -> list[Message]:
        if session_id not in self.histories:
            raise SessionNotFoundError(f"Session {session_id} has no messages yet")
        return list(self.histories[session_id])

    def stamp(self, session_id: str, workspace: str) -> tuple[int, int] | None:
        if session_id not in self.stamps:
            return None
        return ((1_800_000_000 + self.stamps[session_id]) * 1_000_000_000, self.stamps[session_id])

    # -- daemons ----------------------------------------------------------------------------------
    def models(self) -> list[ModelInfo]:
        return list(self.model_list)

    def add_model(self, entry: dict[str, object]) -> list[ModelInfo]:
        self.model_edits.append(("add", entry))
        if any(item.name == (entry.get("display_model") or entry["model"]) for item in self.model_list):
            raise ValueError("That model is already configured")
        self.model_list.append(model(str(entry.get("display_model") or entry["model"])))
        return list(self.model_list)

    def update_model(self, name: str, changes: dict[str, object]) -> list[ModelInfo]:
        self.model_edits.append(("update", name, changes))
        if all(item.name != name for item in self.model_list):
            raise ValueError(f"No model called {name!r}")
        return list(self.model_list)

    def remove_model(self, name: str) -> list[ModelInfo]:
        self.model_edits.append(("remove", name))
        if len(self.model_list) < 2:
            raise ValueError("The last model cannot be removed")
        self.model_list = [item for item in self.model_list if item.name != name]
        return list(self.model_list)

    def daemons(self) -> list[DaemonInfo]:
        return sorted(self.daemon_list.values(), key=lambda item: -item.started_at)

    def harnesses(self) -> list[dict[str, object]]:
        return [dict(entry) for entry in self.harness_list]

    def harness_supports_effort(self, harness: str) -> bool:
        return harness in self.harness_efforts

    async def harness_models(self, harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
        self.harness_models_asked.append((harness, workspace))
        if harness not in self.harness_model_answers:
            raise ValueError(f"no external harness called {harness!r}")
        models, fallback = self.harness_model_answers[harness]
        return list(models), fallback

    def _external_source(self, session_id: str) -> tuple[str | None, str]:
        """Return the harness and folder of the daemon or peer the fake holds for a session, when it has them."""
        daemon = self.daemon_list.get(session_id)
        peer = self.peer_list.get(session_id)
        harness = daemon.harness if daemon is not None and daemon.harness else (peer.harness if peer else None)
        workspace = daemon.workspace if daemon is not None and daemon.workspace else (peer.workspace if peer else "")
        return (harness if harness else None), workspace

    def _check_external_source(self, session_id: str, workspace: str, harness: str) -> None:
        """Refuse a journal asked for under another harness or folder, as the SDK's metadata check does."""
        owner, place = self._external_source(session_id)
        if (owner is not None and owner != harness) or (place and workspace != place):
            raise SessionNotFoundError(f"No local external history for {session_id}")

    @staticmethod
    def _external_page(events: tuple[HistoryEvent, ...], page_size: int, before: int | None, limit: int) -> HistoryPage:
        """Return the newest events strictly before byte offset ``before``, at most one page at a time."""
        end = len(events) if before is None else min(len(events), before // EXTERNAL_EVENT_BYTES)
        start = max(0, end - min(page_size, limit))
        return HistoryPage(events[start:end], start * EXTERNAL_EVENT_BYTES if start > 0 else None)

    async def external_history(
        self, session_id: str, workspace: str, harness: str, *, before: int | None = None, limit: int = 200
    ) -> HistoryPage:
        self.external_asked.append((session_id, workspace, harness, before, limit))
        if not 1 <= limit <= 200 or (before is not None and before < 1):
            raise ValueError("invalid external history page bounds")
        self._check_external_source(session_id, workspace, harness)
        events = self._external_events.get(session_id)
        if events is not None:
            return self._external_page(events, self._external_page_sizes[session_id], before, limit)
        page = self.external_pages.get(session_id)
        if page is None:
            raise SessionNotFoundError(f"No local external history for {session_id}")
        return page

    def set_external_history(
        self,
        session_id: str,
        events: Sequence[HistoryEvent],
        *,
        page_size: int = 200,
        stamp: tuple[int, int] | None = None,
    ) -> None:
        """Give a harness daemon a journal of these events, read back the way the SDK's ``HistoryPage`` reads one.

        Each event is counted as :data:`EXTERNAL_EVENT_BYTES` bytes, so a page's ``older`` is the byte offset of its
        oldest event and asking for ``before=older`` reaches the events before it. A page holds at most ``page_size``
        events, never more than the SDK's own page limit of 200. The stamp moves with every call unless one is given,
        so a refresh sees that the journal changed and an unchanged journal is not read again.
        """
        if not 1 <= page_size <= 200:
            raise ValueError("page_size must be between 1 and 200")
        self.external_pages.pop(session_id, None)
        self._external_events[session_id] = tuple(events)
        self._external_page_sizes[session_id] = page_size
        if stamp is None:
            version = next(self._numbers)
            stamp = ((1_800_000_000 + version) * 1_000_000_000, version)
        self.external_stamps[session_id] = stamp

    def external_stamp(self, session_id: str, workspace: str, harness: str) -> tuple[int, int] | None:
        owner, place = self._external_source(session_id)
        if (owner is not None and owner != harness) or (place and workspace != place):
            return None
        return self.external_stamps.get(session_id)

    def session_totals(self, wanted: dict[str, list[str]], unplaced: Sequence[str] = ()) -> dict[str, Any]:
        self.totals_asked = wanted
        self.unplaced_asked = list(unplaced)
        asked = [session_id for ids in wanted.values() for session_id in ids] + list(unplaced)
        return {session_id: self.totals[session_id] for session_id in asked if session_id in self.totals}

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
        if self.fail_spawn is not None:
            raise self.fail_spawn
        self.spawned.append(
            {
                "workspace": str(workspace),
                "model": model,
                "effort": effort,
                "resume": resume,
                "name": name,
                "permission": permission,
                "system_prompt": system_prompt,
                "harness": harness,
                "collaboration_mode": collaboration_mode,
            }
        )
        session_id = resume or f"01spawned-{next(self._numbers):04d}-0000-0000-000000000000"
        info = self.add_daemon(
            session_id,
            str(workspace),
            name=name,
            model_name=model or (self.model_list[0].name if harness is None else None),
            permission=permission,
            system_prompt=system_prompt,
            harness=harness,
            effort=effort,
            collaboration_mode=collaboration_mode or "default",
            direct=True,
        )
        return info

    async def stop(self, session_id: str, *, force: bool = False) -> str:
        if session_id not in self.daemon_list:
            raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
        peer = self.peer_list.get(session_id)
        if peer is not None and peer.status == "working" and not force:
            raise ConfigurationError("it is working on a turn; stop it anyway with --force, or wait until it is idle")
        self.stopped.append(session_id)
        self.peer_list.pop(session_id, None)
        self.daemon_list[session_id] = dataclasses.replace(self.daemon_list[session_id], status="dead")
        self.changed()
        return "stopped; its record was kept"

    async def delete(self, session_id: str) -> str:
        if session_id not in self.daemon_list:
            raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
        if session_id in self.peer_list:
            raise ConfigurationError("it is running; stop it before deleting it")
        self.deleted.append(session_id)
        del self.daemon_list[session_id]
        self.changed()
        return "its record and its conversation were removed"

    def log(self, session_id: str, lines: int) -> str:
        if session_id not in self.daemon_list:
            raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
        return self.logs.get(session_id, "")
