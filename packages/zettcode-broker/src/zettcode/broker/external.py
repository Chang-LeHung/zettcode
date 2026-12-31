"""A small, high-level surface for programs that join the broker as an external session.

The protocol has two kinds of outside participant: an HTTP sender, which has no inbox and can only put a message
into the broker, and a registered session, which has a WebSocket, a handle in the roster, and can receive and
answer. :class:`ExternalSession` is the second one, written for a program that is not ZettCode itself; it wraps
:class:`~.client.BrokerClient`, so reconnection, registration, acknowledgements and the limits stay in one place.

:class:`ExternalPublisher` is for the first kind: a one-way script that only needs ``send``.

A registered session (an :class:`ExternalSession` of either kind) can also show what its running turn is doing to
sessions that watch it: :attr:`ExternalSession.watched` says whether anybody is, and :meth:`ExternalSession.stream`
publishes one piece of the turn (:data:`~.protocol.STREAM_TYPES`) through the client's existing ``op="stream"``
line. Text is batched and chunked here as it is for the native session, and nothing is stored: the stream is a view,
and a piece nobody watches is dropped.

The broker's token is the owner credential, not a per-session password: any local program holding it may claim any
``session_id``. A handle is a claimed name in the roster, not an authentication.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, TypeAlias

from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.wire import HARNESS_ZETTCODE, SessionCache

from .choices import Choice, ChoiceAnswer
from .client import BrokerClient
from .files import broker_dir, read_note
from .models import Delivered, GroupDelivered, GroupInfo, Incoming, Receipt, SendError, SessionInfo
from .protocol import KIND_EXTERNAL, KIND_ZETTCODE, MAX_STREAM, PROTOCOL_VERSION, VIA_AGENT, VIA_EXTERNAL, PeerInfo

logger = logging.getLogger("zettcode.broker")

#: How long pieces of text are gathered before they are sent as one, so a stream is a few lines a second and not one
#: per token; the same cadence the native session streams at.
STREAM_BATCH = 0.06

#: The most characters of text sent in one stream line, which is also cut to the escaped JSON weight the broker passes
#: (see ``MAX_STREAM``): a non-ASCII character takes up to twelve characters there, so a line is cut sooner.
STREAM_CHUNK = 4000

#: The most escaped JSON characters one text event may weigh at the broker, with room for the event's own fields.
_STREAM_BUDGET = MAX_STREAM - 256


def _escaped_weight(char: str) -> int:
    """Return how many characters ``char`` takes in the broker's ASCII-escaped JSON line."""
    code = ord(char)
    if 0x20 <= code <= 0x7E:
        return 2 if char in '"\\' else 1
    if char in "\b\f\n\r\t":
        return 2
    return 6 if code <= 0xFFFF else 12


def _stream_chunks(text: str) -> Iterator[str]:
    """Return the lines a burst of text goes in: at most :data:`STREAM_CHUNK` characters, each within the broker's
    line limit once it is JSON-escaped."""
    chunk: list[str] = []
    weight = 0
    for char in text:
        size = _escaped_weight(char)
        if chunk and (len(chunk) >= STREAM_CHUNK or weight + size > _STREAM_BUDGET):
            yield "".join(chunk)
            chunk, weight = [], 0
        chunk.append(char)
        weight += size
    if chunk:
        yield "".join(chunk)


#: What an external session does with a delivered message. ``None`` accepts it without a reply; a string is sent
#: back to the sender; a :class:`Receipt` is the exact answer. An awaitable is acked ``queued`` before it runs, so
#: it can no longer refuse the message; return a Receipt first if the answer must be a refusal.
#:
#: A plain (non-async) handler runs on the WebSocket receive loop. It must return promptly: use an async handler for
#: work that waits on a process, a network call or a lock.
Handler: TypeAlias = Callable[[Incoming], Receipt | str | None | Awaitable[Receipt | str | None]]


class ExternalError(Exception):
    """The base of the errors a high-level external client reports."""


class ExternalNotConnected(ExternalError):
    """No broker answered, the session was closed, or it speaks a protocol this client does not."""


class ExternalConflict(ExternalError):
    """Another process already has this ``session_id`` in the broker's roster."""


class ExternalSession:
    """One external program's identity in the broker.

    Subclass it and override :meth:`on_message`, or pass ``on_message``; each instance is a separate WebSocket and a
    separate entry in the broker's roster. The broker gives it a handle derived from ``title``, which other sessions
    address with ``@handle``.

    The program is an ``external`` session by default: it can exchange one-to-one messages and, when the broker's
    owner adds it, receive and write to groups. It cannot create or manage groups with its own key, read a group's
    history, or send pictures. It may ask for ``raw`` delivery (see :meth:`send`), which is what the web gateway does.
    It may also say it takes a reader's text as its own prompt (``direct``, which a program wrapping a CLI does): the
    gateway then sends what the reader typed, untouched and with no request to answer by tool.

    Args:
        session_id: The stable id this program registers with. It must be a broker session id (letters, digits,
            ``.``, ``_`` and ``-``). This is a claimed name: the broker does not verify who made it.
        title: What the roster shows. A handle is derived from it.
        workspace: An optional path shown in the roster.
        kind: ``external`` for an ordinary outside program, or ``zettcode`` for a trusted gateway plugin that also
            needs group chats and history. The broker treats the kind as the program's claim.
        direct: Whether the program runs a reader's text as its own prompt and answers it, so that a sender may ask
            for ``raw`` delivery of it. Only set it for a handler that does answer every message it is given.
        on_message: How to answer a message; :meth:`on_message` is used when this is ``None``. A sync handler must
            not block the event loop.
        directory: The broker's directory; :func:`~.files.broker_dir` by default.
        spawner: How to start a broker when none answers; the broker's own default when ``None``.
        on_roster: Called whenever the roster changes.
        on_problem: Called once when the broker has been out of reach for a while, and again when it is back.
        on_conflict: Called when another process claims this ``session_id``, and with ``None`` when it is free.
        inbox_size: Messages the default handler may queue before it refuses with ``busy``; ``0`` is unbounded.
        connect_timeout: Seconds to wait for the connection and registration.
        request_timeout: Seconds to wait for an answer from the broker.
        harness: The program running the session (for example, ``claude-code``); does not grant permissions.
    """

    #: Defaults for a subclass that does not pass them to ``__init__``.
    session_id: str = ""
    title: str = ""

    def __init__(
        self,
        session_id: str = "",
        title: str = "",
        *,
        workspace: str = "",
        kind: str = KIND_EXTERNAL,
        direct: bool = False,
        on_message: Handler | None = None,
        directory: Path | None = None,
        spawner: Callable[[Path], None] | None = None,
        on_roster: Callable[[tuple[PeerInfo, ...]], None] | None = None,
        on_problem: Callable[[str | None], None] | None = None,
        on_conflict: Callable[[str | None], None] | None = None,
        inbox_size: int = 1000,
        connect_timeout: float = 5.0,
        request_timeout: float = 5.0,
        harness: str = HARNESS_ZETTCODE,
        model: str | None = None,
    ) -> None:
        if inbox_size < 0:
            raise ValueError("inbox_size is 0 (unbounded) or a positive count")
        self.session_id = session_id or type(self).session_id
        if not self.session_id:
            raise ValueError("an external session needs a session_id")
        self.title = title or type(self).title or self.session_id
        if kind not in (KIND_EXTERNAL, KIND_ZETTCODE):
            raise ValueError("kind is 'external' or 'zettcode'")
        self.workspace = workspace
        self.kind = kind
        self.direct = direct
        self.harness = harness
        self.model = model
        self.inbox: asyncio.Queue[Incoming] = asyncio.Queue(maxsize=inbox_size)
        self._handler = on_message
        self._on_roster = on_roster
        self._connect_timeout = connect_timeout
        self._connect_started = False
        self._tasks: set[asyncio.Future[None]] = set()
        self._closed = False
        # The pending batched piece of the turn's stream view: its kind and the pieces gathered so far, and its timer.
        self._piece: tuple[str, list[str]] | None = None
        self._flush: asyncio.TimerHandle | None = None
        self._client = BrokerClient(
            on_message=self._dispatch,
            on_roster=self._changed,
            on_problem=on_problem,
            on_conflict=on_conflict,
            directory=directory or broker_dir(),
            spawner=spawner,
            request_timeout=request_timeout,
            connect_timeout=connect_timeout,
        )
        self._client.set_session(
            SessionInfo(
                session_id=self.session_id,
                title=self.title,
                workspace=workspace,
                status="idle",
                kind=kind,
                direct=direct,
                harness=harness,
                model=model,
            )
        )

    async def __aenter__(self) -> ExternalSession:
        """Connect and register; leave with ``async with`` to close the connection."""
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Connect, register, and wait until the broker lists this session.

        A closed session cannot be reused; make a new one.

        Raises:
            ExternalNotConnected: The broker is absent, does not answer, speaks another protocol, or this session
                was closed.
            ExternalConflict: Another process already holds ``session_id``.
        """
        if self._closed:
            raise ExternalNotConnected("this external session was closed; make a new one")
        self._connect_started = True
        await self._client.start()
        if not await self._client.wait_connected(self._connect_timeout):
            self._closed = True
            await self._client.close()
            raise ExternalNotConnected(self._client.last_error or "no broker answered")
        if not await self._client.wait_registered(self._connect_timeout):
            conflict = self._client.conflict
            self._closed = True
            await self._client.close()
            if conflict:
                raise ExternalConflict(conflict)
            raise ExternalNotConnected("the broker did not register this session")

    async def close(self) -> None:
        """Disconnect, stop reconnecting, and cancel handler tasks. Safe to call more than once."""
        self._closed = True
        self._drop_piece()
        await self._client.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    @property
    def connected(self) -> bool:
        """Whether the WebSocket is up right now."""
        return self._client.connected

    @property
    def conflict(self) -> str | None:
        """Why registration was refused, or ``None``."""
        return self._client.conflict

    @property
    def last_error(self) -> str | None:
        """The last reason a connection attempt failed, if any."""
        return self._client.last_error

    async def ensure_registered(self, timeout: float | None = None) -> bool:
        """Wait until this session is currently connected and registered on the broker.

        Useful after a slow startup step (such as opening an external harness) during which the broker may have
        restarted or dropped the initial connection. Returns ``True`` immediately when ``connect()`` was stubbed
        without starting the underlying broker client.
        """
        if self._closed:
            return False
        if not self._connect_started:
            return True
        limit = self._connect_timeout if timeout is None else max(0.0, timeout)
        deadline = asyncio.get_running_loop().time() + limit
        while not self._closed:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            if not self._client.connected:
                if not await self._client.wait_connected(remaining):
                    return False
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return False
            if await self._client.wait_registered(remaining):
                return True
            if self._client.conflict is not None:
                return False
            await asyncio.sleep(min(0.05, max(0.0, deadline - asyncio.get_running_loop().time())))
        return False

    @property
    def watched(self) -> bool:
        """Whether anybody is watching this session's turns right now; until they do, :meth:`stream` sends nothing."""
        return self._client.watched

    @property
    def roster(self) -> tuple[PeerInfo, ...]:
        """Every registered session, this one included, as of the last update."""
        return self._client.roster

    @property
    def limits(self) -> Any:
        """What the broker accepts from a sender, as announced at connection."""
        return self._client.limits

    def watch(self, session_id: str) -> None:
        """Ask the broker to stream another session's turn."""
        self._client.watch(session_id)

    def unwatch(self, session_id: str) -> None:
        """Stop streaming another session's turn."""
        self._client.unwatch(session_id)

    def on_stream(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        """Receive the stream lines of watched sessions."""
        self._client.on_stream = callback

    def stream(self, kind: str, **fields: object) -> None:
        """Say one thing about the running turn to whoever watches it; a view of the turn, nothing is stored.

        A no-op when this session is closed, not connected or not watched. Pieces of ``text`` are gathered for
        :data:`STREAM_BATCH` seconds and go as one; a run of ``thinking`` pieces goes as one ``thinking`` line without
        its words; anything else sends what was gathered first, so the order is the order they happened in. Long text
        is cut into lines of at most :data:`STREAM_CHUNK` characters that also fit within ``MAX_STREAM`` once escaped
        as JSON. Never raises into the caller.
        """
        try:
            if self._closed or not self._client.watched:
                self._drop_piece()
                return
            if kind in ("text", "thinking"):
                text = fields.get("text", "")
                if self._piece is not None and self._piece[0] != kind:
                    self._send_piece()
                if self._piece is None:
                    self._flush = asyncio.get_running_loop().call_later(STREAM_BATCH, self._send_piece)
                    self._piece = (kind, [])
                self._piece[1].append(text if isinstance(text, str) else "")
                return
            self._send_piece()
            self._client.publish({"t": kind, **fields})
        except Exception:  # noqa: BLE001 - a view of the turn must never fail the turn
            logger.exception("external.stream")

    def _send_piece(self) -> None:
        if self._flush is not None:
            self._flush.cancel()
            self._flush = None
        piece, self._piece = self._piece, None
        if piece is None:
            return
        try:
            kind, parts = piece
            if kind != "text":
                self._client.publish({"t": kind})
                return
            text = "".join(parts)
            for chunk in _stream_chunks(text):
                self._client.publish({"t": "text", "text": chunk})
        except Exception:  # noqa: BLE001 - a timer callback's bug must not reach the loop's handler
            logger.exception("external.stream")

    def _drop_piece(self) -> None:
        if self._flush is not None:
            self._flush.cancel()
            self._flush = None
        self._piece = None

    def observe(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        """Receive every message that passes through the broker."""
        self._client.observe(callback)

    @property
    def groups(self) -> tuple[GroupInfo, ...]:
        """The group chats this session is in, as of the last broker update."""
        return self._client.groups

    @property
    def handle(self) -> str:
        """The handle the broker gave this session, or an empty string before registration."""
        for entry in self._client.roster:
            if entry.session_id == self.session_id:
                return entry.handle
        return ""

    async def request_choice(self, choice: Choice) -> ChoiceAnswer | None:
        """Ask subscribed inboxes a structured question on this session's connection."""
        return await self._client.request_choice(choice)

    async def receive(self) -> Incoming:
        """Wait for the next message; useful when no handler was passed.

        A closed session with an empty inbox raises instead of waiting for a message that cannot arrive.
        """
        if self._closed and self.inbox.empty():
            raise ExternalNotConnected("this external session was closed; make a new one")
        return await self.inbox.get()

    async def send(
        self, to: str, text: str, *, mode: str = MODE_FOLLOWUP, raw: bool = False, hops: int = 0, exact: bool = False
    ) -> Delivered:
        """Send one message to a session, by handle, id, or a prefix of its id.

        Args:
            to: The session's handle or id.
            text: What to say.
            mode: What a busy recipient does with it.
            raw: Give the text to the recipient untouched, as its own prompt (no "message from …" frame). It only
                takes effect for a recipient that runs direct prompts; ``Delivered.direct`` says whether it did.
            hops: How many sessions this message has already passed through; zero starts a new chain.
            exact: Treat ``to`` only as a registered session ID, not a handle or prefix.

        Raises:
            ExternalNotConnected: This session is not connected.
            SendError: The broker or the recipient refused, or the connection was lost.
        """
        if mode not in (MODE_STEER, MODE_FOLLOWUP):
            raise ValueError("mode is 'steer' or 'followup'")
        if self._closed:
            raise ExternalNotConnected("this external session was closed; make a new one")
        if not self._client.connected:
            raise ExternalNotConnected("the external session is not connected")
        via = VIA_EXTERNAL if self.kind == KIND_EXTERNAL else VIA_AGENT
        if exact:
            return await self._client.send(to, text, via=via, mode=mode, raw=raw, hops=hops, exact=True)
        return await self._client.send(to, text, via=via, mode=mode, raw=raw, hops=hops)

    async def reply(self, message: Incoming, text: str, *, mode: str = MODE_FOLLOWUP) -> Delivered:
        """Answer the stable sender id of ``message``, carrying forward its hop count."""
        return await self.send(message.sender.session_id, text, mode=mode, hops=message.hops)

    async def send_group(self, group: str, text: str, *, mode: str = MODE_FOLLOWUP, hops: int = 0) -> GroupDelivered:
        """Write to a group this session is in, carrying forward ``hops`` as in :meth:`send`."""
        if self._closed or not self._client.connected:
            raise ExternalNotConnected("the external session is not connected")
        via = VIA_EXTERNAL if self.kind == KIND_EXTERNAL else VIA_AGENT
        return await self._client.send_group(group, text, via=via, mode=mode, hops=hops)

    async def manage_group(self, action: str, name: str, members: list[str] | None = None) -> GroupInfo | None:
        """Manage a group using this session's membership, not the broker owner's authority."""
        if self._closed or not self._client.connected:
            raise ExternalNotConnected("the external session is not connected")
        return await self._client.manage_group(action, name, members)

    async def history(self, *, with_: str = "", group: str = "", limit: int = 20) -> tuple[list[dict[str, Any]], str]:
        """Read broker history visible to this session."""
        if self._closed or not self._client.connected:
            raise ExternalNotConnected("the external session is not connected")
        return await self._client.history(with_=with_, group=group, limit=limit)

    async def join_group(self, group: str) -> GroupInfo | None:
        """Join a group as the broker's owner; a gateway-managed session uses this, and the broker decides."""
        if self._closed or not self._client.connected:
            raise ExternalNotConnected("the external session is not connected")
        return await self._client.join_group(group)

    async def set_status(
        self,
        status: str,
        *,
        context_tokens: int | None = None,
        context_window: int | None = None,
        session_cache: SessionCache | None = None,
        work_started_at: float | None = None,
    ) -> None:
        """Publish status with an optional work clock and same-session usage snapshot."""
        if self._closed:
            raise ExternalNotConnected("this external session was closed; make a new one")
        if status not in ("idle", "working"):
            raise ValueError("status is 'idle' or 'working'")
        self._client.set_session(
            SessionInfo(
                session_id=self.session_id,
                title=self.title,
                workspace=self.workspace,
                status=status,
                kind=self.kind,
                direct=self.direct,
                harness=self.harness,
                model=self.model,
                context_tokens=context_tokens,
                context_window=context_window,
                session_cache=session_cache,
                work_started_at=work_started_at,
            )
        )

    async def on_message(self, message: Incoming) -> Receipt | str | None:
        """Default handler: put the message on :attr:`inbox` and accept it.

        The ack means the message is in this process's queue, not that it was handled. When the queue is full the
        broker is told ``busy`` so it holds the message and offers it again.
        """
        try:
            self.inbox.put_nowait(message)
        except asyncio.QueueFull:
            return Receipt(False, reason="this external session's inbox is full", busy=True)
        return Receipt(True, disposition="delivered")

    def _changed(self, roster: tuple[PeerInfo, ...]) -> None:
        if self._on_roster is not None:
            self._on_roster(roster)

    def _dispatch(self, message: Incoming) -> Receipt:
        """Turn a handler's answer into the ack the broker wants, scheduling an awaitable for later."""
        handler = self._handler or self.on_message
        try:
            result = handler(message)
        except Exception as error:  # noqa: BLE001 - a bad handler is a refusal, not a dead session
            logger.exception("external.handler")
            return Receipt(False, f"the handler failed ({type(error).__name__})")
        if inspect.isawaitable(result):
            self._spawn(self._later(message, result))
            return Receipt(True, disposition="queued")
        return self._receipt(message, result)

    def _receipt(self, message: Incoming, result: Receipt | str | None) -> Receipt:
        if result is None:
            return Receipt(True, disposition="delivered")
        if isinstance(result, Receipt):
            return result
        if isinstance(result, str):
            self._spawn(self._say_later(message, result))
            return Receipt(True, disposition="queued")
        logger.warning("external.handler", extra={"result": type(result).__name__})
        return Receipt(False, "the handler returned something that is not Receipt, str or None")

    def _spawn(self, work: Awaitable[None]) -> None:
        """Keep a handler task alive until it finishes, so ``close`` can cancel and collect it."""
        task = asyncio.ensure_future(work)
        if self._closed:
            task.cancel()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _later(self, message: Incoming, result: Awaitable[Receipt | str | None]) -> None:
        try:
            answer = await result
        except Exception:  # noqa: BLE001 - the ack already went; keep the session alive
            logger.exception("external.handler")
            return
        if isinstance(answer, str):
            await self._say_later(message, answer)
        elif isinstance(answer, Receipt):
            # The broker already has its ack; a late Receipt cannot change it.
            logger.warning("external.late_receipt", extra={"accepted": answer.accepted})

    async def _say_later(self, message: Incoming, text: str) -> None:
        try:
            await self.reply(message, text)
        except (SendError, ExternalNotConnected) as error:
            logger.warning("external.reply_failed", extra={"reason": str(error)})


class ExternalPublisher:
    """A one-way external sender: no WebSocket, no roster, no replies.

    It is the high-level form of ``POST /messages`` without a session key. The broker names the sender from
    ``name`` and marks the message ``via="external"``. It keeps one broker address and token: after a broker
    restart, call :meth:`connect` again before sending.
    """

    def __init__(
        self,
        name: str = "external",
        *,
        directory: Path | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.name = name
        self.directory = directory or broker_dir()
        self.timeout = timeout
        self._version: int | None = None
        self._http: Any = None

    async def __aenter__(self) -> ExternalPublisher:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Read the broker's note and open its HTTP client.

        Raises:
            ExternalNotConnected: There is no broker note, or it cannot be read.
        """
        note = read_note(self.directory)
        if note is None:
            raise ExternalNotConnected(f"there is no broker note in {self.directory}")
        import httpx

        await self.close()
        self._version = note.version
        self._http = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{note.port}",
            headers={"Authorization": f"Bearer {note.token}"},
            trust_env=False,
            timeout=self.timeout,
        )

    async def close(self) -> None:
        """Close the HTTP client; safe to call twice."""
        http, self._http = self._http, None
        if http is not None:
            await http.aclose()

    async def send(self, to: str, text: str, *, mode: str = MODE_FOLLOWUP, exact: bool = False) -> Delivered:
        """Put one message into the broker as an external source.

        With ``exact=True``, ``to`` must be the exact registered session ID (never a handle, prefix or title).

        Raises:
            ExternalNotConnected: :meth:`connect` has not run.
            SendError: The broker refused, or the connection failed. A connection that never opened is ``offline``;
                one that ended while the message was being written is ``lost`` or ``timeout``.
        """
        if mode not in (MODE_STEER, MODE_FOLLOWUP):
            raise ValueError("mode is 'steer' or 'followup'")
        path = "/messages/exact" if exact else "/messages"
        body = await self._post(path, {"to": to, "text": text, "from": {"name": self.name}, "mode": mode})
        return BrokerClient._delivered(body)

    def require_current_protocol(self) -> None:
        """Refuse version-sensitive owner operations against a broker from another release."""
        if self._http is None:
            raise ExternalNotConnected("ExternalPublisher is not connected")
        if self._version != PROTOCOL_VERSION:
            raise SendError(
                "protocol", f"the broker speaks protocol {self._version}, not {PROTOCOL_VERSION}; restart it"
            )

    async def remove_group_member(self, group: str, session_id: str) -> None:
        """Remove an exact member ID as the owner, even if its WebSocket has disconnected."""
        self.require_current_protocol()
        await self._post("/groups", {"action": "remove", "name": group, "members": [session_id], "exact": True})

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        http = self._http
        if http is None:
            raise ExternalNotConnected("ExternalPublisher is not connected")
        try:
            response = await http.post(path, json=payload)
        except Exception as error:  # noqa: BLE001 - httpx's exception hierarchy is wide; map the useful ones
            import httpx

            is_message = path in ("/messages", "/messages/exact")
            if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
                raise SendError("offline", "no broker answered") from None
            if isinstance(error, httpx.TimeoutException):
                suffix = "; the message may have arrived" if is_message else ""
                raise SendError("timeout", f"the broker did not answer in time{suffix}") from None
            suffix = "; delivery was not confirmed" if is_message else ""
            raise SendError("lost", f"the connection to the broker failed ({type(error).__name__}){suffix}") from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code == 404 and path == "/messages/exact" and not isinstance(body, dict):
            raise SendError("protocol", "this broker does not support exact-ID sends; no message was sent")
        if response.status_code != 200 or not isinstance(body, dict):
            refusal = body.get("error") if isinstance(body, dict) else None
            if isinstance(refusal, dict) and isinstance(refusal.get("reason"), str):
                raise SendError(refusal["reason"], str(refusal.get("message", "")))
            raise SendError("internal", f"the broker answered {response.status_code}")
        return body


__all__ = [
    "STREAM_BATCH",
    "STREAM_CHUNK",
    "ExternalConflict",
    "ExternalError",
    "ExternalNotConnected",
    "ExternalPublisher",
    "ExternalSession",
    "Handler",
]
