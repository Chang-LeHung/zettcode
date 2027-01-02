"""What a session uses to reach the broker: stay connected, say what this session is, send and receive.

It opens the session's WebSocket (which is what registers it), tells the broker what the session is now (and again
after every reconnection, so the broker always hears the latest and never an old value), keeps the roster the broker
pushes, hands each message that arrives to the shell, and sends the shell's messages with a plain ``POST /messages``
(see :mod:`.protocol`). Finding the broker, and starting it, is :mod:`.finder`'s.

The client lives on the shell's event loop and never blocks it. Nothing it does can fail the session: every error
ends as an unconnected client, or as a :class:`~.models.SendError` the caller reports. Delivery is at most once: a send
that was in flight when the connection ended fails with a reason that says the message may or may not have arrived,
and nothing is retried behind the caller's back.

When the connection ends it is made again: at once when the broker closed it with code 1012 (its way of saying it is
going away), after a growing delay otherwise, and slowly while the broker speaks a newer protocol than this client.

``httpx`` and ``websockets`` are imported where they are first used, because the shell imports this module with the
rest of the application and they are only wanted once there is a broker to talk to.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from zettcode.modes import MODE_FOLLOWUP, MODE_STEER, MODES
from zettcode.wire import HARNESS_ZETTCODE

from .choices import Choice, ChoiceAnswer, answer_fields, choice_id
from .finder import Finder
from .models import Delivered, GroupDelivered, GroupInfo, Incoming, Receipt, RosterEntry, SendError, SessionInfo
from .protocol import (
    ACK_TIMEOUT,
    PROTOCOL_VERSION,
    VIA_AGENT,
    VIA_USER,
    VIAS,
    ImageData,
    Limits,
    PeerInfo,
    Refused,
    parse_images,
    roster_from_wire,
)
from .text import clean_text

#: What the broker closes a connection with when it is going away (WebSocket's "service restart").
GOODBYE = 1012

#: Seconds to wait for the broker's answer to anything but a send: the greeting, and the description of this session.
REQUEST_TIMEOUT = 5.0

#: Seconds between attempts to reach the broker, growing to the last one.
BACKOFF = (0.2, 0.5, 1.0, 2.0, 5.0)

#: Seconds between attempts while the broker speaks a newer protocol than this client can, which is the only case
#: that is waited out: an older one is ended and replaced. Looking costs one file read, so this is short.
INCOMPATIBLE_DELAY = 5.0

#: Seconds the broker may have been out of reach before the client says so.
PROBLEM_AFTER = 8.0


class _Outage:
    """Says, once, that the broker has been out of reach for a while, and once that it is back.

    Args:
        tell: Told the sentence, or ``None`` when the broker is back.
        after: Seconds out of reach before it speaks, unless the broker is there but cannot be spoken to.
    """

    def __init__(self, tell: Callable[[str | None], None] | None, after: float) -> None:
        self.tell = tell
        self._after = after
        self._since: float | None = None
        self._said: str | None = None

    def failed(self, reason: str, *, at_once: bool) -> None:
        now = time.monotonic()
        if self._since is None:
            self._since = now
        if now - self._since < self._after and not at_once:
            return
        if reason != self._said:
            self._said = reason
            self._speak(reason)

    def recovered(self) -> None:
        self._since = None
        if self._said is not None:
            self._said = None
            self._speak(None)

    def _speak(self, message: str | None) -> None:
        if self.tell is not None:
            with contextlib.suppress(Exception):
                self.tell(message)


class BrokerClient:
    """A session's connection to the broker.

    Args:
        on_message: Called, on the event loop, with each :class:`~.models.Incoming`; returns the
            :class:`~.models.Receipt` that is sent back. It must not block. An exception becomes a refusal.
        on_roster: Called with the roster each time it changes, and with an empty one when the connection is lost.
        on_conflict: Called with a sentence when the broker refuses this session's registration because another
            process holds it, and with ``None`` when that is no longer so.
        on_problem: Called once with a sentence when the broker has been out of reach for ``problem_after``
            seconds (or speaks another protocol), and with ``None`` when the connection is back.
        directory: The broker's directory; :func:`~.files.broker_dir` by default.
        spawner: Starts a broker when none answers; see :class:`~.finder.Finder`.
        reply_timeout: Seconds to wait for the answer to a send.
        request_timeout: Seconds to wait for the broker's answer to anything else.
        connect_timeout: Seconds to wait for a connection.
        spawn_wait: Seconds to wait for a broker that has just been started.
        backoff: Seconds to wait between attempts, growing.
        problem_after: Seconds out of reach before ``on_problem`` is told.
        incompatible_delay: Seconds between attempts while the broker speaks a newer protocol.
    """

    def __init__(
        self,
        *,
        on_message: Callable[[Incoming], Receipt] | None = None,
        on_roster: Callable[[tuple[PeerInfo, ...]], None] | None = None,
        on_conflict: Callable[[str | None], None] | None = None,
        on_problem: Callable[[str | None], None] | None = None,
        directory: Path | None = None,
        spawner: Callable[[Path], None] | None = None,
        reply_timeout: float = ACK_TIMEOUT + 5.0,
        request_timeout: float = REQUEST_TIMEOUT,
        connect_timeout: float = 2.0,
        spawn_wait: float = 5.0,
        backoff: tuple[float, ...] = BACKOFF,
        problem_after: float = PROBLEM_AFTER,
        incompatible_delay: float = INCOMPATIBLE_DELAY,
    ) -> None:
        self.on_message = on_message
        self.on_roster = on_roster
        #: Called, on the loop, with the id of a watched session and one thing its turn said (see ``STREAM_TYPES``).
        self.on_stream: Callable[[str, dict[str, Any]], None] | None = None
        self.on_conflict = on_conflict
        self.reply_timeout = reply_timeout
        self.request_timeout = request_timeout
        self.backoff = backoff
        self.incompatible_delay = incompatible_delay
        #: What the broker said it accepts, once connected.
        self.limits = Limits()
        self._finder = Finder(
            directory=directory, spawner=spawner, connect_timeout=connect_timeout, spawn_wait=spawn_wait
        )
        self._outage = _Outage(on_problem, problem_after)
        self._started_at = time.time()
        self._session: SessionInfo | None = None
        self._roster: tuple[PeerInfo, ...] = ()
        self._roster_listeners: set[Callable[[tuple[PeerInfo, ...]], None]] = set()
        self._groups: tuple[GroupInfo, ...] = ()
        #: Called, on the loop, with each line an observer is told: ``{"kind": "message", "message": {...}}`` for a
        #: message that passed, ``{"kind": "graph"}`` when who is here or which groups exist changed.
        self.on_traffic: Callable[[dict[str, Any]], None] | None = None
        self._observing = False
        self._choice_listener: Callable[[tuple[Choice, ...]], None] | None = None
        self._choices: dict[tuple[str, str], Choice] = {}
        self._choice_result: tuple[Choice, asyncio.Future[ChoiceAnswer | None]] | None = None
        self._conflict: str | None = None
        # The connection that is up, if any.
        self._ws: Any = None
        self._http: Any = None
        self._connected = False
        #: Whether anybody watches this session's turns: the broker says so, and until it does nothing is streamed.
        self._watched = False
        self._watching: set[str] = set()
        self._outbox: deque[str] = deque(maxlen=512)
        self._asks: deque[tuple[str, str]] = deque()
        self._asker: asyncio.Task[None] | None = None
        self._streamer: asyncio.Task[None] | None = None
        self._goodbye = False
        self._came_up = asyncio.Event()
        # Asking the broker something over the WebSocket and waiting for its answer.
        self._replies: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._numbers = itertools.count(1)
        # Telling the broker what this session is.
        self._dirty = False
        self._registered_session: str | None = None
        self._pusher: asyncio.Task[None] | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._closing = False

    # -- what the shell asks ----------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        """Return whether this session is connected to a broker right now."""
        return self._connected

    @property
    def on_problem(self) -> Callable[[str | None], None] | None:
        """Told once when the broker has been out of reach for a while, and again when it is back."""
        return self._outage.tell

    @on_problem.setter
    def on_problem(self, tell: Callable[[str | None], None] | None) -> None:
        self._outage.tell = tell

    @property
    def last_error(self) -> str | None:
        """Return the last reason a connection attempt failed, for a person trying to find out why."""
        return self._finder.last_error

    @property
    def roster(self) -> tuple[PeerInfo, ...]:
        """Return every registered session, this one included, as of the last update."""
        return self._roster

    @property
    def groups(self) -> tuple[GroupInfo, ...]:
        """Return the group chats this session may write to, as of the last update."""
        return self._groups

    @property
    def session(self) -> SessionInfo | None:
        """Return what this session has told the broker, or will when it connects."""
        return self._session

    @property
    def conflict(self) -> str | None:
        """Return why registration was refused, or ``None``."""
        return self._conflict

    def observe(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        """Ask to be told of every message that passes through the broker (``None`` stops).

        This is a view of the whole broker, not of this session's own mail, and is for a front end that draws who talks
        to whom. Kept across a lost connection.
        """
        self.on_traffic = callback
        wanted = callback is not None
        if wanted != self._observing:
            self._observing = wanted
            self._say({"op": "observe" if wanted else "unobserve"})

    def subscribe_roster(self, listener: Callable[[tuple[PeerInfo, ...]], None]) -> Callable[[], None]:
        """Register an extra roster listener alongside ``on_roster``; returns a callback that removes it."""
        self._roster_listeners.add(listener)

        def unsubscribe() -> None:
            self._roster_listeners.discard(listener)

        return unsubscribe

    def subscribe_choices(self, listener: Callable[[tuple[Choice, ...]], None]) -> None:
        """Follow live choices on this connection, including after reconnect. Never replay answers."""
        self._choice_listener = listener
        self._say({"op": "choice_subscribe"})
        self._notify_choices()

    def _notify_choices(self) -> None:
        if self._choice_listener is not None:
            with contextlib.suppress(Exception):  # a view's bug is not a connection failure
                self._choice_listener(tuple(self._choices.values()))

    async def answer_choice(self, choice: Choice, answer: ChoiceAnswer) -> bool:
        """Submit an option index, multiple indices, or literal text on the live subscription."""
        fields = answer_fields(answer)
        if self._choices.get((choice.session_id, choice.id)) != choice or choice.parse_answer(fields) is None:
            return False
        try:
            await self._tell({"op": "choice_answer", "session_id": choice.session_id, "id": choice.id, **fields})
        except Refused:
            return False
        return True

    async def request_choice(self, choice: Choice) -> ChoiceAnswer | None:
        """Request one structured choice with no answer deadline. Loss/refusal returns no choice."""
        ws = self._ws
        if ws is None or self._choice_result is not None or self._session is None:
            return None
        if choice.session_id != self._session.session_id or Choice.parse(choice.session_id, choice.line()) != choice:
            raise ValueError("invalid choice for this session")
        result: asyncio.Future[ChoiceAnswer | None] = asyncio.get_running_loop().create_future()
        self._choice_result = (choice, result)
        withdraw = True
        try:
            await self._tell(choice.line())
            selection = await result
            withdraw = False  # The broker already closed it.
            return selection
        except Refused:
            withdraw = False  # The broker did not open it.
            return None
        except (OSError, asyncio.TimeoutError):
            return None
        finally:
            try:
                # Withdrawal stays on this socket and ID; a reconnect never replays it.
                if withdraw and self._ws is ws:
                    with contextlib.suppress(OSError, asyncio.TimeoutError):
                        await self._tell({"op": "choice_cancel", "id": choice.id})
            finally:
                self._choice_result = None

    def _heard_choice(self, line: dict[str, Any]) -> None:
        session_id, id_ = line.get("session_id"), choice_id(line.get("id"))
        if not isinstance(session_id, str) or id_ is None:
            return
        if line["op"] == "choice_open" and self._choice_listener is not None:
            choice = Choice.parse(session_id, line)
            if choice is not None:
                self._choices[(session_id, id_)] = choice
                self._notify_choices()
        elif line["op"] == "choice_close":
            self._choices.pop((session_id, id_), None)
            self._notify_choices()
        elif self._choice_result is not None and line["op"] == "choice_result":
            request, result = self._choice_result
            if not result.done() and (request.session_id, request.id) == (session_id, id_):
                result.set_result(request.parse_answer(line))

    def others(self) -> tuple[PeerInfo, ...]:
        """Return the sessions that are not this one."""
        mine = self._session.session_id if self._session is not None else None
        return tuple(entry for entry in self._roster if entry.session_id != mine)

    # -- watching a turn --------------------------------------------------------------------------
    @property
    def watched(self) -> bool:
        """Return whether anybody is watching this session's turns right now."""
        return self._watched and self._connected

    def watch(self, session_id: str) -> None:
        """Ask to be told what a session's turns say, as they happen. Kept across a lost connection."""
        if session_id in self._watching:
            return
        self._watching.add(session_id)
        self._ask("watch", session_id)

    def unwatch(self, session_id: str) -> None:
        """Stop watching a session."""
        if session_id in self._watching:
            self._watching.discard(session_id)
            self._ask("unwatch", session_id)

    def _ask(self, op: str, session_id: str) -> None:
        """Ask the broker to ``watch`` or ``unwatch`` a session, one request after another in the order they were made.

        A ``watch`` the broker refuses (it caps what a connection watches) is forgotten rather than kept, so what this
        client believes it watches is what the broker does. Nothing is sent while disconnected: the connection that
        follows asks for every session still wanted.
        """
        if not self._connected:
            return
        self._asks.append((op, session_id))
        if self._asker is None or self._asker.done():
            self._asker = asyncio.ensure_future(self._ask_all())

    async def _ask_all(self) -> None:
        while self._asks:
            op, session_id = self._asks.popleft()
            try:
                await self._tell({"op": op, "session_id": session_id})
            except Refused:
                if op == "watch":
                    self._watching.discard(session_id)
            except Exception:  # noqa: BLE001 - a lost connection: what is still wanted is asked for on the next one
                self._asks.clear()
                return

    def publish(self, event: dict[str, Any]) -> None:
        """Say one thing about this session's turn to whoever watches it; nothing is sent when nobody does."""
        if self.watched:
            self._say({"op": "stream", "event": event})

    def _say(self, line: dict[str, Any]) -> None:
        """Send a line that expects no answer, in the order given. A connection that is down loses it."""
        if not self._connected:
            return
        self._outbox.append(json.dumps(line))
        if self._streamer is None or self._streamer.done():
            self._streamer = asyncio.ensure_future(self._pump())

    async def _pump(self) -> None:
        """Send what is queued, one line after another, until there is nothing."""
        while self._outbox and (ws := self._ws) is not None:
            try:
                await ws.send(self._outbox.popleft())
            except Exception:  # noqa: BLE001 - a lost connection: what was watched is asked for again on the next
                return

    def set_session(self, info: SessionInfo | None) -> None:
        """Say what this session is now: a new id, a new title, a new status.

        Safe to call at any time and from the loop only. While disconnected it is remembered and sent on
        connecting, so the broker always hears the latest and never an old value.
        """
        if info is not None:
            previous = self._session
            started = None
            if info.status == "working":
                if info.work_started_at is not None:
                    started = info.work_started_at
                elif previous is not None and previous.session_id == info.session_id and previous.status == "working":
                    started = previous.work_started_at
                else:
                    started = time.time()
            info = replace(info, work_started_at=started, started_at=info.started_at or self._started_at)
        self._session = info
        self._schedule_push()

    @property
    def started(self) -> bool:
        """Return whether the background connection supervisor or registration pusher is active."""
        return self._supervisor is not None or self._connected or self._pusher is not None

    @property
    def closing(self) -> bool:
        """Return whether this client has begun shutting down."""
        return self._closing

    @property
    def incompatible(self) -> bool:
        """Return whether the broker finder reported an incompatible protocol version."""
        return bool(getattr(self._finder, "incompatible", False))

    async def start(self) -> None:
        """Begin connecting in the background; returns at once."""
        if self._supervisor is None and not self._closing:
            self._supervisor = asyncio.ensure_future(self._supervise())

    async def wait_connected(self, timeout: float) -> bool:
        """Wait until connected, for at most ``timeout`` seconds; used by tests and by callers that must know."""
        if not self._connected:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._came_up.wait(), timeout)
        return self._connected

    async def wait_registered(self, timeout: float) -> bool:
        """Wait until the broker has this session's description, and say whether registration succeeded.

        A connection is greeted before the session is described to the broker; a caller that wants the handle in
        the roster waits here. ``False`` also covers a refusal such as ``duplicate``, which is then in
        :attr:`conflict`.
        """
        if not self._connected or self._session is None:
            return False
        if (
            self._connected
            and self._conflict is None
            and self._session is not None
            and self._registered_session == self._session.session_id
            and not self._dirty
            and (self._pusher is None or self._pusher.done())
        ):
            return True
        target_id = self._session.session_id
        if (self._registered_session != target_id or self._dirty) and (self._pusher is None or self._pusher.done()):
            self._schedule_push()
        try:
            await asyncio.wait_for(self._registered(), timeout)
        except Exception:  # noqa: BLE001 - a lost connection is a failed wait, not a raise
            return False
        return (
            self._connected
            and self._conflict is None
            and self._session is not None
            and self._registered_session == self._session.session_id
        )

    async def close(self) -> None:
        """Disconnect and stop trying. Quick, idempotent, and never raises."""
        self._closing = True
        tasks = [task for task in (self._pusher, self._supervisor, self._asker, self._streamer) if task is not None]
        self._pusher = self._supervisor = self._asker = self._streamer = None
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=0.25)
        ws, http = self._ws, self._http
        self._drop()
        if http is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(http.aclose(), timeout=0.15)
        if ws is not None:
            # Closing is waited for, briefly: it is what makes the broker see the connection end now and not
            # whenever the loop next turns, which at exit is never.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), timeout=0.15)

    # -- sending ----------------------------------------------------------------------------------
    async def send(
        self,
        to: str,
        text: str,
        *,
        hops: int = 0,
        via: str = VIA_AGENT,
        direct: bool = False,
        mode: str = MODE_STEER,
        images: Sequence[ImageData] = (),
        raw: bool = False,
        exact: bool = False,
    ) -> Delivered:
        """Send a message to another session and return once it has taken it.

        Args:
            to: The session's handle or id.
            text: What to say; it may be empty when ``images`` is not.
            hops: How many sessions it has passed through already.
            via: How it came: the reader, the agent, or an external program.
            direct: Ask a session that can to run it as its own reader's prompt and answer the sender.
            mode: What a busy recipient does with it: ``"steer"`` (the default) hands it to the running request,
                ``"followup"`` waits until that request ends.
            images: Pictures to send with it. Allowed on a ``direct`` message or on a reader-originated
                (``via="user"``, non-external) message to a session that accepts direct prompts; a group, an agent's
                message, an external sender or a non-direct target is refused ``invalid``.
            raw: Hand the text over untouched as the recipient's own prompt, answered by its final message. Only
                a registered session may ask, and only of a recipient that takes direct prompts; otherwise the
                message arrives the ordinary way and the returned ``direct`` is ``False``.
            exact: Treat ``to`` only as a registered session ID. Never fall back to ordinary sends.

        Raises:
            SendError: There is no broker, or the broker or the recipient refused, or nobody answered in time, or
                the connection was lost with the message in flight.
        """
        if mode not in MODES:
            raise SendError("invalid", "mode is 'steer' or 'followup'")
        cleaned = self._checked(text, silent=bool(images))
        body: dict[str, Any] = {"to": to, "text": cleaned, "via": via, "hops": hops, "mode": mode}
        if direct:
            body["direct"] = True
        if raw:
            body["raw"] = True
        if images:
            body["images"] = [picture.to_wire() for picture in images]
        # An older HTTP broker must reject the route, not ignore a body flag and resolve an alias.
        path = "/messages/exact" if exact else "/messages"
        return self._delivered(await self._request("POST", path, json=body, send=True))

    async def send_group(
        self, group: str, text: str, *, hops: int = 0, via: str = VIA_AGENT, mode: str = MODE_STEER
    ) -> GroupDelivered:
        """Write to a group chat: every other member that is connected is handed the message.

        Raises:
            SendError: As for :meth:`send`; ``denied`` when this session is not in the group, ``unknown`` when there
                is no such group, ``gone`` when no other member is connected, ``rejected`` etc. when nobody took it.
        """
        if mode not in MODES:
            raise SendError("invalid", "mode is 'steer' or 'followup'")
        body = {"group": group, "text": self._checked(text), "via": via, "hops": hops, "mode": mode}
        reply = await self._request("POST", "/messages", json=body, send=True)
        name = reply.get("group")
        delivered = []
        for item in reply.get("delivered", []) if isinstance(reply.get("delivered"), list) else []:
            peer = PeerInfo.from_wire(item.get("to")) if isinstance(item, dict) else None
            if peer is not None:
                disposition = item.get("disposition")
                delivered.append((peer, disposition if isinstance(disposition, str) else ""))
        failed = tuple(
            (str(item.get("handle", "")), str(item.get("reason", "")))
            for item in reply.get("failed", [])
            if isinstance(item, dict)
        )
        return GroupDelivered(name if isinstance(name, str) else group, tuple(delivered), failed)

    def _checked(self, text: str, *, silent: bool = False) -> str:
        cleaned = clean_text(text)
        if not cleaned.strip() and not silent:
            raise SendError("empty", "a message needs some text")
        if len(cleaned) > self.limits.max_text:
            raise SendError("too_long", f"a message is limited to {self.limits.max_text} characters")
        return cleaned

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        send: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Ask the broker over HTTP and return its JSON object; a refusal, or a connection lost, is a ``SendError``."""
        import httpx

        http = self._http if self._connected else None
        if http is None:
            raise SendError("offline", "not connected to the session broker")
        await self._registered()
        try:
            response = await http.request(
                method, path, json=json, params=params, headers=headers, timeout=self.reply_timeout
            )
        except httpx.TimeoutException:
            raise SendError(
                "timeout",
                "the session broker did not answer in time"
                + ("; the message may or may not have been delivered" if send else ""),
            ) from None
        except httpx.HTTPError:
            raise SendError(
                "lost",
                "the connection to the session broker was lost"
                + ("; the message may or may not have been delivered" if send else ""),
            ) from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code == 404 and path == "/messages/exact" and not isinstance(body, dict):
            raise SendError("protocol", "this broker does not support exact-ID sends; no message was sent")
        if response.status_code != 200 or not isinstance(body, dict):
            refused = Refused.from_wire(body.get("error") if isinstance(body, dict) else None)
            raise SendError(refused.reason, str(refused))
        return body

    async def manage_group(self, action: str, name: str, members: list[str] | None = None) -> GroupInfo | None:
        """Create a group, add or remove members, leave it or delete it; returns the group after, or ``None`` if gone.

        Raises:
            SendError: ``denied`` for a group this session is not in, ``duplicate``, ``unknown``, ``invalid``, ``busy``.
        """
        body = await self._request("POST", "/groups", json={"action": action, "name": name, "members": members or []})
        return GroupInfo.from_wire(body.get("group"))

    async def join_group(self, name: str) -> GroupInfo | None:
        """Put this session in a group, as the owner of the broker (whoever holds its token) may.

        A session can only add to a group it is already in, which a person at a front end who wants to write to a
        group that is not theirs cannot be; the owner can, and does it without a session key.

        Raises:
            SendError: ``unknown`` for a group that is not there, ``busy`` when it is full.
        """
        mine = self._session.session_id if self._session is not None else None
        if mine is None:
            raise SendError("not_registered", "this session has not said who it is")
        body = await self._request(
            "POST",
            "/groups",
            json={"action": "add", "name": name, "members": [mine]},
            headers={"X-Session-Key": ""},
        )
        return GroupInfo.from_wire(body.get("group"))

    async def history(
        self, *, with_: str = "", group: str = "", limit: int = 20, before: int | None = None
    ) -> tuple[list[dict[str, Any]], str]:
        """Return stored messages, oldest first, and the id of the peer when one was asked for.

        With ``with_`` it is the conversation between this session and that one, with ``group`` what was said in a
        group this session is in, and with neither all of this session's own messages.

        Raises:
            SendError: ``unknown`` or ``ambiguous`` for a name, ``denied`` for a group this session is not in.
        """
        params: dict[str, Any] = {"limit": limit}
        if with_:
            params["with"] = with_
        if group:
            params["group"] = group
        if before:
            params["before"] = before
        body = await self._request("GET", "/history", params=params)
        messages = body.get("messages")
        peer = body.get("peer")
        return ([m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []), (
            peer if isinstance(peer, str) else ""
        )

    async def graph(self, window: int = 0, *, brief: bool = False) -> dict[str, Any]:
        """Return the broker's whole picture: sessions, groups, how much each pair has said, the latest messages.

        With ``window``, only the newest that many one-to-one messages are counted, and the answer also says what the
        stretch is (``window``) and when each session last spoke in all (``last``); :mod:`.protocol` has the shape.
        With ``brief``, the latest messages carry routing fields and no message text.
        """
        params: dict[str, Any] = {}
        if window:
            params["window"] = window
        if brief:
            params["brief"] = 1
        return await self._request("GET", "/graph", params=params or None)

    async def older(self, before: int, limit: int = 50, group: str = "") -> dict[str, Any]:
        """Return the messages stored before the message with id ``before``, oldest first, and ``more``.

        With ``group`` they are that group's messages, and ``before`` of ``0`` asks for its newest.
        """
        params: dict[str, Any] = {"before": before, "limit": limit}
        if group:
            params["group"] = group
        return await self._request("GET", "/older", params=params)

    async def timeline(self, since: float, until: float, limit: int = 500) -> dict[str, Any]:
        """Return the messages stored between two times (epoch seconds), oldest first, to replay on screen."""
        return await self._request("GET", "/timeline", params={"since": since, "until": until, "limit": limit})

    @staticmethod
    def _delivered(body: dict[str, Any]) -> Delivered:
        """Read the broker's answer to a send: who took the message."""
        recipient = PeerInfo.from_wire(body.get("to"))
        if recipient is None:
            raise SendError("internal", "the broker's answer did not say who took the message")
        disposition = body.get("disposition")
        return Delivered(recipient, disposition if isinstance(disposition, str) else "", body.get("direct") is True)

    async def _registered(self) -> None:
        """Wait, for a moment, until the broker has been told about this session.

        A connection is usable the moment the broker has greeted it, which is before the session has been described
        to it; a send in that gap would be refused for having no session. The wait is bounded and a failure of it is
        not this call's to report: the send that follows gets the broker's own answer.
        """
        if self._connected and self._dirty and (self._pusher is None or self._pusher.done()):
            self._schedule_push()
        pusher = self._pusher
        if pusher is not None and not pusher.done():
            with contextlib.suppress(Exception):  # the send that follows gets the broker's own answer
                await asyncio.wait_for(asyncio.shield(pusher), self.request_timeout)

    # -- staying connected ------------------------------------------------------------------------
    async def _supervise(self) -> None:
        """Stay connected: connect, serve until the connection ends, wait a little, again."""
        failures = 0
        while not self._closing:
            self._goodbye = False
            try:
                served = await self._serve_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - a broker problem must never become its session's
                served = False
                self._finder.last_error = (
                    str(error) if isinstance(error, ConnectionError) else f"{type(error).__name__}: {error}"
                )
            self._drop()
            if self._closing:
                return
            failures = 0 if served else failures + 1
            if not served:
                self._outage.failed(
                    self._finder.last_error or "the session broker cannot be reached", at_once=self._finder.incompatible
                )
            await asyncio.sleep(self._delay(failures))

    def _delay(self, failures: int) -> float:
        """Return how long to wait before the next attempt."""
        if self._goodbye:
            return 0.05  # the broker said it was leaving: look for the next one at once
        if self._finder.incompatible:
            return self.incompatible_delay
        return self.backoff[min(failures, len(self.backoff) - 1)] if failures else self.backoff[0]

    def _drop(self) -> None:
        """Forget the connection: nothing can be sent now, and whatever was waiting on it has failed."""
        was, self._connected = self._connected, False
        self._registered_session = None
        self._watched = False
        self._groups = ()
        self._outbox.clear()
        self._asks.clear()
        self._came_up.clear()
        self._ws = self._http = None
        if self._choice_result is not None and not self._choice_result[1].done():
            self._choice_result[1].set_result(None)
        if self._choices:
            self._choices.clear()
            self._notify_choices()
        for reply in self._replies.values():
            if not reply.done():
                reply.set_exception(ConnectionError("the connection ended"))
        if was and self._roster:
            self._roster = ()
            self._notify_roster()

    async def _serve_once(self) -> bool:
        """Connect once and serve it to the end; return whether it ever got as far as being greeted."""
        from websockets.exceptions import ConnectionClosed

        ws, note = await self._finder.open(lambda: self._closing)
        http = None
        greeted = False
        try:
            hello = await self._greeting(ws, note.pid)
            http = self._http_client(note.port, note.token, str(hello.get("key")))
            greeted = True
            self.limits = Limits.from_wire(hello.get("limits"))
            self._ws, self._http, self._connected = ws, http, True
            self._finder.incompatible = False
            self._finder.last_error = None
            self._outage.recovered()
            self._schedule_push()
            self._came_up.set()
            for watching in list(self._watching):
                self._ask("watch", watching)
            if self._observing:
                self._say({"op": "observe"})
            if self._choice_listener is not None:
                self._say({"op": "choice_subscribe"})
            try:
                async for raw in ws:
                    await self._heard(ws, raw)
            except ConnectionClosed:
                pass
            self._goodbye = ws.close_code == GOODBYE
        finally:
            if http is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(http.aclose(), timeout=0.15)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), timeout=0.15)
        return greeted

    async def _greeting(self, ws: Any, pid: int) -> dict[str, Any]:
        """Read the broker's greeting, turning what can go wrong into a sentence."""
        from websockets.exceptions import ConnectionClosed

        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), self.request_timeout))
        except asyncio.TimeoutError:
            raise ConnectionError(f"the session broker (pid {pid}) is running but does not answer") from None
        except (ConnectionClosed, ValueError):
            raise ConnectionError("the session broker closed the connection while greeting") from None
        if not isinstance(hello, dict) or hello.get("op") != "hello" or hello.get("protocol") != PROTOCOL_VERSION:
            self._finder.incompatible = True
            raise ConnectionError(f"the session broker (pid {pid}) speaks another protocol")
        return hello

    @staticmethod
    def _http_client(port: int, token: str, key: str) -> Any:
        import httpx

        return httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {token}", "X-Session-Key": key},
            trust_env=False,  # the broker is on this machine; a proxy named in the environment is not for it
        )

    # -- what the broker says ---------------------------------------------------------------------
    async def _heard(self, ws: Any, raw: str | bytes) -> None:
        """Act on one line from the broker; one that makes no sense is ignored."""
        try:
            line = json.loads(raw)
        except ValueError:
            return
        if not isinstance(line, dict):
            return
        match line.get("op"):
            case "roster":
                self._roster = roster_from_wire(line.get("sessions"))
                self._notify_roster()
            case "groups":
                listed = line.get("groups")
                groups = tuple(
                    g for g in (GroupInfo.from_wire(item) for item in (listed if isinstance(listed, list) else [])) if g
                )
                if groups != self._groups:
                    self._groups = groups
                    self._notify_roster()
            case "traffic":
                if self.on_traffic is not None:
                    with contextlib.suppress(Exception):  # a listener's bug must not end the connection
                        self.on_traffic({k: v for k, v in line.items() if k != "op"})
            case "watched":
                count = line.get("count")
                self._watched = isinstance(count, int) and not isinstance(count, bool) and count > 0
            case "stream":
                session_id, event = line.get("session_id"), line.get("event")
                if self.on_stream is not None and isinstance(session_id, str) and isinstance(event, dict):
                    with contextlib.suppress(Exception):  # a listener's bug must not end the connection
                        self.on_stream(session_id, event)
            case "choice_open" | "choice_close" | "choice_result":
                self._heard_choice(line)
            case "deliver":
                await ws.send(json.dumps({"op": "ack", "id": line.get("id"), **self._deliver(line)}))
            case "done" | "refused":
                reply = self._replies.get(line["n"]) if isinstance(line.get("n"), int) else None
                if reply is not None and not reply.done():
                    reply.set_result(line)

    def _deliver(self, line: dict[str, Any]) -> dict[str, Any]:
        """Hand a message to the session and return what the session said, as the fields of an ack."""
        if self._session is None or line.get("recipient_session_id") != self._session.session_id:
            return _ack(Receipt(False, "the addressed session is no longer active"))
        sender, text, hops, via = (
            PeerInfo.from_wire(line.get("from")),
            line.get("text"),
            line.get("hops"),
            line.get("via"),
        )
        if sender is None or not isinstance(text, str) or not isinstance(hops, int) or isinstance(hops, bool):
            return _ack(Receipt(False, "the message was malformed"))
        if self.on_message is None:
            return _ack(Receipt(False, "this session is not taking messages"))
        mode = line.get("mode")
        if not isinstance(mode, str):
            mode = MODE_STEER  # a peer that does not say: the protocol's default
        elif mode not in MODES:
            mode = MODE_FOLLOWUP  # one this version does not know: the safe half, not the disruptive one
        # ``raw`` is a registered session's own prompt for the recipient, which the hub already checked.
        direct = line.get("direct") is True and (via == VIA_USER or line.get("raw") is True)
        takes_user_pictures = via == VIA_USER and self._session is not None and self._session.direct
        try:
            pictures = parse_images(line.get("images")) if (direct or takes_user_pictures) else ()
        except Refused:
            return _ack(Receipt(False, "the message's pictures were malformed"))
        incoming = Incoming(
            sender,
            clean_text(text),
            hops,
            via if via in VIAS else VIA_AGENT,
            direct,
            mode,
            line["group"] if isinstance(line.get("group"), str) else "",
            pictures,
        )
        try:
            return _ack(self.on_message(incoming))
        except Exception as error:  # noqa: BLE001 - the sender is told, the session carries on
            return _ack(Receipt(False, f"the session could not take it ({type(error).__name__})"))

    def _notify_roster(self) -> None:
        if self.on_roster is not None:
            with contextlib.suppress(Exception):  # a listener's bug must not end the connection
                self.on_roster(self._roster)
        for listener in tuple(self._roster_listeners):
            with contextlib.suppress(Exception):  # a listener's bug must not end the connection
                listener(self._roster)

    # -- telling the broker what this session is --------------------------------------------------
    def _schedule_push(self) -> None:
        self._dirty = True
        if self._connected and (self._pusher is None or self._pusher.done()):
            self._pusher = asyncio.ensure_future(self._push())

    async def _push(self) -> None:
        """Send the session's latest description, and again if it changed while that was in flight."""
        while self._dirty and self._connected:
            self._dirty = False
            info = self._session
            ws = self._ws
            try:
                await self._tell({"op": "leave"} if info is None else _describe(info))
                if not self._connected or self._ws is not ws:
                    self._dirty = True
                    continue
                self._registered_session = None if info is None else info.session_id
                self._set_conflict(None)
            except Refused as error:
                if not self._connected or self._ws is not ws:
                    self._dirty = True
                    continue
                if error.reason == "duplicate":
                    self._registered_session = None
                    self._set_conflict(str(error))
                elif info is not None and self._registered_session != info.session_id:
                    self._registered_session = None
            except Exception:  # noqa: BLE001 - a lost connection or timeout: keep dirty so a retry can push
                self._dirty = True
                if self._connected and self._ws is not ws:
                    continue
                return

    async def _tell(self, line: dict[str, Any]) -> dict[str, Any]:
        """Say something to the broker and return its ``done``; its refusal is raised.

        Raises:
            Refused: The broker refused.
        """
        from websockets.exceptions import ConnectionClosed

        ws = self._ws
        if ws is None:
            raise ConnectionError("not connected")
        number = next(self._numbers)
        reply: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._replies[number] = reply
        try:
            await ws.send(json.dumps({**line, "n": number}))
            # On Python 3.10 wait_for can swallow cancellation if the reply arrives at the same time.
            # A withdrawn choice must not then enter its unbounded wait for an operator's answer.
            if not reply.done() and self.request_timeout > 0:
                await asyncio.wait((reply,), timeout=self.request_timeout)
            if not reply.done():
                raise asyncio.TimeoutError
            answer = reply.result()
        except ConnectionClosed as error:
            raise ConnectionError("the connection ended") from error
        finally:
            self._replies.pop(number, None)
            if not reply.cancel() and not reply.cancelled():
                reply.exception()  # A concurrent disconnect may have set an error before cancellation won.
        if answer.get("op") == "refused":
            raise Refused.from_wire(answer.get("error"))
        return answer

    def _set_conflict(self, message: str | None) -> None:
        if message == self._conflict:
            return
        self._conflict = message
        if self.on_conflict is not None:
            with contextlib.suppress(Exception):
                self.on_conflict(message)


def _describe(info: SessionInfo) -> dict[str, Any]:
    """Return a session as the line that tells the broker what it is."""
    return {
        "op": "session",
        "session_id": info.session_id,
        "title": info.title,
        "workspace": info.workspace,
        "status": info.status,
        "kind": info.kind,
        "direct": info.direct,
        "work_started_at": info.work_started_at,
        "started_at": info.started_at,
        **({"harness": info.harness} if info.harness != HARNESS_ZETTCODE else {}),
        **({"model": info.model} if info.model else {}),
        **({"context_tokens": info.context_tokens} if info.context_tokens is not None else {}),
        **({"context_window": info.context_window} if info.context_window is not None else {}),
        **({"cache_hit_rate": info.cache_hit_rate} if info.cache_hit_rate is not None else {}),
        **({"session_cache": info.session_cache.to_wire()} if info.session_cache is not None else {}),
        **({"branch_cache": info.branch_cache.to_wire()} if info.branch_cache is not None else {}),
        **({"input_tokens": info.input_tokens} if info.input_tokens is not None else {}),
        **({"output_tokens": info.output_tokens} if info.output_tokens is not None else {}),
        **({"output_rate": info.output_rate} if info.output_rate is not None else {}),
        **({"requests": info.requests} if info.requests is not None else {}),
    }


def _ack(receipt: Receipt) -> dict[str, Any]:
    """Return a receipt as the fields of an ``ack``."""
    answer: dict[str, Any] = {
        "accepted": receipt.accepted,
        "reason": receipt.reason,
        "disposition": receipt.disposition,
    }
    if receipt.busy:
        answer["busy"] = True
    return answer


__all__ = [
    "BACKOFF",
    "BrokerClient",
    "Delivered",
    "INCOMPATIBLE_DELAY",
    "Incoming",
    "PROBLEM_AFTER",
    "REQUEST_TIMEOUT",
    "Receipt",
    "RosterEntry",
    "SendError",
    "SessionInfo",
]
