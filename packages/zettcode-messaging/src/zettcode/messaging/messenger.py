"""This session's line to the others: who is active, a message sent, a message received.

The broker client (:mod:`zettcode.broker.client`) knows the wire; this is the part the rest of the
application holds. The shell tells it what the session is now and gives it a place to hand a received
message to, and the ``send_message`` tool and the ``@`` completion ask it who else is there.

It owns one fact the client cannot know: which message the running turn is answering. An agent that
is answering another agent carries that message's hop count on, which is what stops two sessions
that keep replying to each other; a turn that began with the reader's own words starts at none.

Nothing here blocks or raises into the shell. Without a broker every method answers as if nobody
else were running, and a send says so.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from zettcode.broker.client import BrokerClient, Delivered, Incoming, Receipt, RosterEntry, SessionInfo
from zettcode.broker.models import GroupDelivered, GroupInfo
from zettcode.broker.protocol import MAX_STREAM, VIA_AGENT, ImageData
from zettcode.config import ZettCodeConfig
from zettcode.modes import MODE_STEER
from zettcode.wire import HARNESS_ZETTCODE

from .relayed import Relayed

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from pathlib import Path

    from zettcode.wire import BranchCache, SessionCache


#: The service name the line to the other sessions is provided under. A front end that wants its own hands it over
#: through ``ZettCodeEngine.preview(shared=...)``; when it does not, the plugin builds one from the configuration and
#: provides it here. The engine does not know the name: it only passes the caller's mapping through.
SESSION_LINK = "session-link"

#: How long pieces of text are gathered before they are sent as one, so a stream is a few lines a second and not one per token.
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
    line limit once it is JSON-escaped.

    This mirrors the escaped-JSON cut the broker's external-session streaming makes (see ``zettcode.broker.external``);
    the two small helpers should be unified once that path is shared.
    """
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


class Messenger:
    """The shell's and the agent's one handle on the other sessions."""

    def __init__(self, client: BrokerClient | None = None, *, workspace: str | Path = "") -> None:
        """Wrap a client; one is built for the default broker when none is given.

        Args:
            client: The connection to use. Its callbacks are taken over, so give a client that nothing
                else is listening to.
            workspace: The directory this session works in, which other sessions are shown.
        """
        self.workspace = str(workspace)
        self.client = client if client is not None else BrokerClient()
        self.client.on_message = self._received
        self.client.on_roster = self._roster_changed
        self.client.on_conflict = self._conflicted
        self.client.on_problem = self._troubled
        #: Where a received message goes; the shell sets it. It returns what this session says to the
        #: sender: whether it took the message, and what will become of it.
        self.receiver: Callable[[Relayed], Receipt] | None = None
        #: Called, on the loop, whenever the roster or the connection changes, so a view can repaint.
        self.on_change: Callable[[], None] | None = None
        #: Called with a sentence when another process holds this session's id, and with ``None`` after.
        self.on_conflict: Callable[[str | None], None] | None = None
        #: Called with a sentence when the broker has been out of reach for a while, and with ``None`` when it is back.
        self.on_problem: Callable[[str | None], None] | None = None
        #: The message the running turn answers, if it answers one.
        self.answering: Relayed | None = None
        #: Whether a message the sender marked ``direct`` is run as this session's own prompt; said in the roster.
        self.direct = False
        self._started = False
        self._piece: tuple[str, list[str]] | None = None
        self._flush: asyncio.TimerHandle | None = None

    @classmethod
    def create(cls, config: ZettCodeConfig) -> Messenger | None:
        """Return the messenger this configuration asks for, or ``None`` when sessions are switched off."""
        if not config.sessions_enabled:
            return None
        return cls(workspace=config.workspace)

    # -- the life of the connection ---------------------------------------------------------------
    @property
    def started(self) -> bool:
        """Return whether :meth:`start` has run, which is when it is safe to tell it about the session."""
        return self._started

    async def start(self) -> None:
        """Begin connecting in the background. Returns at once, whether or not a broker exists."""
        self._started = True
        await self.client.start()

    async def close(self) -> None:
        """Leave the broker. Quick, and safe to call twice."""
        self._started = False
        self.receiver = None
        await self.client.close()

    # -- what this session is ---------------------------------------------------------------------
    def describe(
        self,
        session_id: str,
        title: str | None,
        *,
        busy: bool,
        work_started_at: float | None = None,
        model: str | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
        cache_hit_rate: float | None = None,
        session_cache: SessionCache | None = None,
        branch_cache: BranchCache | None = None,
        harness: str = HARNESS_ZETTCODE,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        output_rate: float | None = None,
        requests: int | None = None,
    ) -> None:
        """Say what this session is now. Cheap when nothing changed, so callers need not check.

        Args:
            session_id: The active session.
            title: Its title, or ``None`` while it has none.
            busy: Whether a request or command is running.
        """
        info = SessionInfo(
            session_id=session_id,
            title=title or "",
            workspace=self.workspace,
            status="working" if busy else "idle",
            direct=self.direct,
            work_started_at=work_started_at,
            model=model,
            context_tokens=context_tokens,
            context_window=context_window,
            cache_hit_rate=cache_hit_rate,
            session_cache=session_cache,
            branch_cache=branch_cache,
            harness=harness,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            output_rate=output_rate,
            requests=requests,
        )
        current = self.client.session
        if (
            current is not None
            and (current.session_id, current.title, current.status, current.direct)
            == (
                info.session_id,
                info.title,
                info.status,
                info.direct,
            )
            and (work_started_at is None or current.work_started_at == work_started_at)
            and (current.model, current.context_tokens, current.context_window)
            == (model, context_tokens, context_window)
            and current.cache_hit_rate == cache_hit_rate
            and current.session_cache == session_cache
            and current.branch_cache == branch_cache
            and current.harness == harness
            and (current.input_tokens, current.output_tokens, current.output_rate, current.requests)
            == (input_tokens, output_tokens, output_rate, requests)
        ):
            return
        self.client.set_session(info)

    def retire(self) -> None:
        """Say that this process has no session to be reached at: it only shows one that another process has open."""
        if self.client.session is not None:
            self.client.set_session(None)

    # -- the others -------------------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        """Return whether the broker is reachable right now."""
        return self.client.connected

    @property
    def conflict(self) -> str | None:
        """Return why this session is not registered, or ``None``."""
        return self.client.conflict

    @property
    def handle(self) -> str:
        """Return the name the others call this session by, or ``""`` before it is registered."""
        mine = self.client.session
        if mine is None:
            return ""
        return next((entry.handle for entry in self.client.roster if entry.session_id == mine.session_id), "")

    def peers(self) -> tuple[RosterEntry, ...]:
        """Return the other active sessions, from memory: this is called as a draft is typed."""
        return self.client.others()

    def groups(self) -> tuple[GroupInfo, ...]:
        """Return the group chats this session may write to, from memory."""
        return self.client.groups

    async def manage_group(self, action: str, name: str, members: list[str] | None = None) -> GroupInfo | None:
        """Create a group, change who is in it, leave it or delete it (see :meth:`BrokerClient.manage_group`)."""
        return await self.client.manage_group(action, name, members)

    async def join_group(self, name: str) -> GroupInfo | None:
        """Put this session in a group as the broker's owner may (see :meth:`BrokerClient.join_group`)."""
        return await self.client.join_group(name)

    async def history(self, *, with_: str = "", group: str = "", limit: int = 20) -> tuple[list[dict[str, Any]], str]:
        """Return stored messages with one session, in a group, or all this session's own (see the client)."""
        return await self.client.history(with_=with_, group=group, limit=limit)

    # -- watching a turn --------------------------------------------------------------------------
    @property
    def on_stream(self) -> Callable[[str, dict[str, Any]], None] | None:
        """Called with a watched session's id and one thing its turn said."""
        return self.client.on_stream

    @on_stream.setter
    def on_stream(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        self.client.on_stream = callback

    def watch(self, session_id: str) -> None:
        """Ask to be told what a session's turns say as they happen."""
        self.client.watch(session_id)

    def unwatch(self, session_id: str) -> None:
        """Stop being told."""
        self.client.unwatch(session_id)

    def stream(self, kind: str, **fields: Any) -> None:
        """Say one thing about the running turn to whoever watches it; a no-op when nobody does.

        Pieces of text are gathered for :data:`STREAM_BATCH` seconds and go as one; anything else sends what was
        gathered first, so the order is the order they happened in.
        """
        if not self.client.watched:
            self._piece = None
            if self._flush is not None:
                self._flush.cancel()
                self._flush = None
            return
        if kind in ("text", "thinking"):
            text = fields.get("text", "")
            if self._piece is not None and self._piece[0] != kind:
                self._send_piece()
            if self._piece is None:
                self._piece = (kind, [])
            self._piece[1].append(text)
            if self._flush is None:
                self._flush = asyncio.get_running_loop().call_later(STREAM_BATCH, self._send_piece)
            return
        self._send_piece()
        self.client.publish({"t": kind, **fields})

    def _send_piece(self) -> None:
        if self._flush is not None:
            self._flush.cancel()
            self._flush = None
        piece, self._piece = self._piece, None
        if piece is None:
            return
        kind, parts = piece
        if kind != "text":
            self.client.publish({"t": kind})
            return
        # A burst of text is cut into lines the broker will pass: a line weighs more than its characters once JSON
        # escapes non-ASCII text, and one over the broker's limit is dropped there, whole.
        text = "".join(parts)
        for chunk in _stream_chunks(text):
            self.client.publish({"t": "text", "text": chunk})

    # -- sending ----------------------------------------------------------------------------------
    async def send(
        self,
        to: str,
        text: str,
        *,
        via: str = VIA_AGENT,
        direct: bool = False,
        mode: str = MODE_STEER,
        images: Sequence[ImageData] = (),
        hops: int | None = None,
        exact: bool = False,
    ) -> Delivered:
        """Send a message and return once the other session has taken it.

        A message sent by this session's agent while it is answering another one carries that message's
        hop count on; a message the reader sent starts again at none.

        Args:
            to: The session's handle or id.
            text: What to say.
            via: How it came: the agent's tool, or the reader.
            direct: Ask a session that can to run it as its own reader's prompt and answer the sender.
            mode: What a busy recipient does with it: ``"steer"`` (the default) hands it to the running request,
                ``"followup"`` waits until that request ends.
            images: Pictures to send with a ``direct`` message, or with a reader-originated (``via="user"``)
                message to a session that accepts direct prompts.
            hops: How many sessions this answer has passed through. ``None`` reads the message the running turn
                answers (see :attr:`answering`); a tool that knows the request it belongs to passes it explicitly.
                Only an agent's message carries a count: a reader's starts again at none whatever this says.
            exact: Require a registered session ID, without falling back to a handle or title.

        Raises:
            SendError: Nobody was reached, and why.
        """
        count = self._counted(via, hops, to=to)
        return await self.client.send(
            to, text, hops=count, via=via, direct=direct, mode=mode, images=images, exact=exact
        )

    async def send_group(
        self,
        group: str,
        text: str,
        *,
        via: str = VIA_AGENT,
        mode: str = MODE_STEER,
        hops: int | None = None,
    ) -> GroupDelivered:
        """Write to a group chat this session is in; the hop count is carried on as for :meth:`send`.

        Raises:
            SendError: Nobody was reached, and why (``denied`` when this session is not in the group).
        """
        count = self._counted(via, hops, group=group)
        return await self.client.send_group(group, text, hops=count, via=via, mode=mode)

    def _counted(self, via: str, hops: int | None, *, to: str = "", group: str = "") -> int:
        """Return the hops this send carries: the answer's count for an agent, and none for a reader."""
        if via != VIA_AGENT:
            return 0
        return hops if hops is not None else self._carried(via, to=to, group=group)

    def _carried(self, via: str, *, to: str = "", group: str = "") -> int:
        """Return the hops a message sent by this turn carries: the answered message's, or none."""
        if self.answering is None or via != VIA_AGENT:
            return 0
        return self.answering.hops_for(to=to, group=group)

    # -- what the client reports ------------------------------------------------------------------
    def _received(self, incoming: Incoming) -> Receipt:
        """Turn the client's message into the shell's and ask the shell to take it."""
        receiver = self.receiver
        if receiver is None:
            return Receipt(False, "this session is not taking messages yet")
        sender = incoming.sender
        return receiver(
            Relayed(
                sender_id=sender.session_id,
                sender=sender.handle,
                text=incoming.text,
                via=incoming.via,
                hops=incoming.hops,
                direct=incoming.direct,
                mode=incoming.mode,
                group=incoming.group,
                images=incoming.images,
            )
        )

    def _roster_changed(self, roster: tuple[RosterEntry, ...]) -> None:
        if self.on_change is not None:
            self.on_change()

    def _conflicted(self, message: str | None) -> None:
        if self.on_conflict is not None:
            self.on_conflict(message)

    def _troubled(self, message: str | None) -> None:
        if self.on_problem is not None:
            self.on_problem(message)
