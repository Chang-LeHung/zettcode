"""Running a turn: building the message, streaming the agent's events, and steering one in flight."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import replace
from logging import getLogger
from typing import cast

from zett_agent.agent import AgentRunConfig
from zett_agent.dispatcher import AgentEventDispatcher
from zett_agent.events import AgentEvent
from zett_agent.exceptions import AgentResumeError
from zett_agent.extensions.external import ExternalEvent
from zett_agent.extensions.steering import STEERING_MESSAGE_EVENT_NAME
from zett_agent.messages import ImageBytesSource, ImageContent, TextContent, UserMessage
from zett_agent.model import CacheMode
from zett_agent.resume import ResumePoint

from zettcode.config import ModelConfig
from zettcode.engine.dialogue.side import (
    ORIGIN,
    READER,
    SIDE,
    WATCHED,
    ephemeral_session_id,
    question,
    watched_by,
)
from zettcode.engine.storage.locks import LOCK_FILE, SessionLocked
from zettcode.filelock import is_held
from zettcode.prompt import MentionPart, PromptPart, carries_image, model_text_part, plain_text

from .base import AgentBase


def cache_mode_of(value: CacheMode | str | None, *, side: bool) -> CacheMode:
    """Return the cache mode one run carries, checking a word the caller wrote.

    A turn of the conversation may extend the provider's cached prefix: the next turn reads it, which is what
    caching is for. A side question is not replayed, so its own content is not worth writing into the cache; it
    starts at ``READ``, which still reuses the conversation's warm prefix and marks only the stable parts.

    Raises:
        ValueError: ``value`` is not one of ``off``, ``read`` and ``read_write``.
    """
    if value is None:
        return CacheMode.READ if side else CacheMode.READ_WRITE
    try:
        return CacheMode(value)
    except ValueError:
        raise ValueError(f"cache must be off, read or read_write, not {value!r}") from None


class TurnsMixin(AgentBase):
    """Turn the reader's parts into a request, stream what comes back, and steer it."""

    def set_event_dispatcher(self, dispatcher: AgentEventDispatcher) -> None:
        """Send streamed agent events to the application's transcript projector."""
        self.runtime.set_event_dispatcher(dispatcher)

    async def stream(
        self,
        parts: Sequence[PromptPart],
        *,
        hint: str | None = None,
        side: bool = False,
        origin: str = READER,
        watched: bool | None = None,
        incoming: UserMessage | None = None,
        attributes: Mapping[str, object] | None = None,
        cache: CacheMode | str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Run one turn, counting it as a running request for as long as its events are read.

        The count is what tells an external event whether it can steer this request or has to wait for the next turn
        (see :mod:`zettcode.engine.delivery`). A side question is not a request of the conversation: nothing steers
        into it, and it does not keep a follow-up waiting.
        """
        if side:
            async with aclosing(
                self._stream(
                    parts,
                    hint=hint,
                    side=True,
                    origin=origin,
                    watched=watched,
                    incoming=incoming,
                    attributes=attributes,
                    cache=cache,
                )
            ) as events:
                async for event in events:
                    yield event
            return
        self.runtime.run_started()
        try:
            async with aclosing(
                self._stream(
                    parts,
                    hint=hint,
                    side=False,
                    origin=origin,
                    watched=watched,
                    incoming=incoming,
                    attributes=attributes,
                    cache=cache,
                )
            ) as events:
                async for event in events:
                    yield event
        finally:
            self.runtime.run_finished()

    async def _stream(
        self,
        parts: Sequence[PromptPart],
        *,
        hint: str | None = None,
        side: bool = False,
        origin: str = READER,
        watched: bool | None = None,
        incoming: UserMessage | None = None,
        attributes: Mapping[str, object] | None = None,
        cache: CacheMode | str | None = None,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Run one turn with the selected session, model, and reasoning effort.

        Args:
            parts: The user turn in the order it was written: text runs and the
                images the composer interleaved with them. A turn without
                images is simply one text part.
            hint: Text appended after the turn: the instructions a ``@``
                reference contributes, then anything the caller added (the SDK
                merges them). The text the user typed then rides along as the
                message's ``prompt`` attribute, so the stored message is what
                was typed and a restored session shows it.
            side: Ask without letting the exchange join the conversation; see
                :mod:`zettcode.engine.dialogue.side`.
            incoming: The turn is a message another session sent, already framed by the part that owns the
                conversation with it. It is what the model reads, and ``parts`` and ``hint`` are not used.
            cache: How this request may use the provider's prompt cache: ``"read_write"`` (the default) extends
                it, ``"read"`` reuses a warm prefix without marking this request's new content for caching, and
                ``"off"`` sends no cache directive at all. A side question starts at ``"read"`` unless told
                otherwise, because its answer is never replayed.
            origin: Who asked a side question — ``"reader"`` for the reader's ``/btw``, or the name of the plugin
                asking for itself. It is stored with the exchange, and only a reader's own is restored into a transcript
                by default.
            watched: Whether a reopened transcript restores this exchange, overriding what ``origin`` implies. It does
                not make a front end draw it now. Ignored when ``side`` is false.

        Raises:
            SessionLocked: Another process has the session open. Checked before anything else, and a side
                question is no exception: the store records it even though it never replays it.
        """
        self.require_session()
        await self.runtime.start()
        client = self.runtime.started
        used = self.runtime.required_model
        session_id = self.session_id
        requests = self._requests_before_turn(session_id)
        try:
            # Closed here, not left to the garbage collector: a consumer that stops early (a `break`, `aclose()`)
            # throws GeneratorExit in at the `yield`, and the library's stream must unwind then, or the agent is
            # left in its "generating" phase and refuses the next request.
            async with aclosing(
                cast(
                    "AsyncGenerator[AgentEvent]",
                    client.stream(
                        self.request(parts, hint=hint, side=side, origin=origin, watched=watched, attributes=attributes)
                        if incoming is None
                        else incoming,
                        config=AgentRunConfig(
                            session_id=session_id,
                            cache_mode=cache_mode_of(cache, side=side),
                            steering_mode="all",
                        ),
                        model=self.runtime.provider,
                        reasoning_effort=self.runtime.effort,
                        metadata=self.runtime.run_metadata(session_id),
                    ),
                )
            ) as events:
                async for event in events:
                    yield event
        finally:
            if not side:
                self._remember_model(session_id, used, requests)

    async def side_stream(
        self, session_id: str, text: str, *, cache: CacheMode | str | None = None
    ) -> AsyncGenerator[AgentEvent, None]:
        """Run a read-only question in isolation, over the durable history of the named conversation."""
        runtime = self.runtime
        if session_id == self.session_id:
            self.require_session()
        elif is_held(runtime.persistence.session_dir(session_id) / LOCK_FILE):
            raise SessionLocked()
        await runtime.start()
        provider, effort = runtime.provider, runtime.effort
        snapshot = await asyncio.to_thread(runtime.persistence.history_snapshot, session_id)
        side_id = ephemeral_session_id(session_id)
        runtime.sides.stage(side_id, snapshot)
        try:
            async with aclosing(
                cast(
                    "AsyncGenerator[AgentEvent]",
                    runtime.started.agent.stream(
                        question(text, watched=False, ephemeral=True),
                        config=AgentRunConfig(session_id=side_id, cache_mode=cache_mode_of(cache, side=True)),
                        model=provider,
                        reasoning_effort=effort,
                        metadata=runtime.run_metadata(session_id),
                    ),
                )
            ) as events:
                async for event in events:
                    yield event
        finally:
            runtime.sides.discard(side_id)

    async def resume_point(self) -> ResumePoint | None:
        """Report where the active session was interrupted, or ``None`` when there is nothing to pick up.

        Nothing is written and no model is called. A session another process has open is refused, as a turn is.

        Raises:
            SessionLocked: Another process has the session open.
        """
        self.require_session()
        await self.runtime.start()
        return await self.runtime.started.resume_point(
            config=AgentRunConfig(session_id=self.session_id, steering_mode="all"), model=self.runtime.provider
        )

    async def resume_blocker(self) -> str | None:
        """Say why the active session cannot be picked up, in the library's own words; ``None`` when it can.

        :meth:`resume_point` answers only that there is none. The reason is one the reader can act on — a finished
        request, a refusal that would be declined again, a context window that is full — and the library says it when
        a resume is asked for, so it is asked for here and stopped before it starts.
        """
        self.require_session()
        await self.runtime.start()
        stream = self.runtime.started.stream_resume(
            config=AgentRunConfig(session_id=self.session_id, steering_mode="all"),
            model=self.runtime.provider,
            metadata=self.runtime.run_metadata(self.session_id),
        )
        try:
            async for _event in stream:
                return None  # it can be resumed after all; the first event is as far as this looks
        except AgentResumeError as error:
            return str(error)
        finally:
            await stream.aclose()  # type: ignore[attr-defined]
        return None

    async def stream_resume(self) -> AsyncIterator[AgentEvent]:
        """Pick the interrupted request up where it stopped, with the model and effort the next turn would use.

        The library takes none of these from the session, so the same ones a turn would carry are given.

        Raises:
            SessionLocked: Another process has the session open.
            AgentResumeError: There is nothing to pick up; :meth:`resume_point` says whether there is.
        """
        self.require_session()
        await self.runtime.start()
        client = self.runtime.started
        used = self.runtime.required_model
        session_id = self.session_id
        requests = self._requests_before_turn(session_id)
        try:
            async with aclosing(
                cast(
                    "AsyncGenerator[AgentEvent]",
                    client.stream_resume(
                        config=AgentRunConfig(session_id=session_id, steering_mode="all"),
                        model=self.runtime.provider,
                        reasoning_effort=self.runtime.effort,
                        metadata=self.runtime.run_metadata(session_id),
                    ),
                )
            ) as events:
                async for event in events:
                    yield event
        finally:
            self._remember_model(session_id, used, requests, resumed=True)

    def _requests_before_turn(self, session_id: str) -> int | None:
        """Read the baseline for optional indexing without making it a prerequisite for a turn."""
        try:
            return self.runtime.usage.snapshot(session_id).requests
        except Exception:  # noqa: BLE001 - failure to index must not prevent the turn
            getLogger(__name__).debug("Could not read the usage baseline for %s", session_id, exc_info=True)
            return None

    def _remember_model(
        self, session_id: str, model: ModelConfig, requests: int | None, *, resumed: bool = False
    ) -> None:
        """Index the turn's model, context and cache observation for later listings.

        A new turn records its model even if it stops or fails. A resume only replaces the index
        once a model response reached the usage hook; an interrupted or refused resume may not
        have received an answer at all. A side question records nothing. Metadata is
        never worth failing a conversation for, so a store that cannot be written or read here is
        passed over; the next turn tries again.
        """
        try:
            usage = self.runtime.usage
            answered = requests is not None and usage.snapshot(session_id).requests > requests
            tokens = usage.measured_context_tokens(session_id, model) if answered else None
            if not resumed or answered:
                self.runtime.persistence.set_model(
                    session_id,
                    model.shown_name,
                    context_tokens=tokens,
                    context_window=model.context_window,
                    cache_hit_rate=usage.last_cache_hit_rate(session_id) if answered else None,
                    answered=answered,
                )
        except Exception:  # noqa: BLE001 - optional indexing must not mask a turn's original exception
            getLogger(__name__).debug("Could not index the turn for %s", session_id, exc_info=True)

    @staticmethod
    def request(
        parts: Sequence[PromptPart],
        *,
        hint: str | None = None,
        side: bool = False,
        origin: str = READER,
        watched: bool | None = None,
        attributes: Mapping[str, object] | None = None,
    ) -> str | UserMessage:
        """Return the user turn those ordered parts make up.

        Text and images keep the order they were written in inside one
        ``UserMessage``, so a picture is read where its writer placed it rather
        than after the whole prompt. A turn with no image stays a plain string.
        ``hint`` is appended last — as a trailing part when an image is in the
        turn — and the typed text then rides along as the message's ``prompt``
        attribute, so storage and a restored session keep it.

        Args:
            parts: The turn in the order it was written.
            hint: Instructions the model reads after the turn: what a ``@``
                reference contributed, then what the caller added.
            side: Mark the turn as a side question, which the store records but
                never replays.
            origin: Who asked it: ``"reader"``, or the name of the plugin asking for itself. The store keeps it beside
                the side mark.
            watched: Whether a reopened transcript restores it, overriding what ``origin`` implies. Left out, a
                reader's question is restored and a plugin's is not; it does not make a front end draw it now.
        """
        message = TurnsMixin.turn(parts, hint=hint)
        if attributes:
            if isinstance(message, UserMessage):
                message = replace(message, attributes={**message.attributes, **attributes})
            else:
                message = UserMessage(content=message, attributes=dict(attributes))
        if not side:
            return message
        if isinstance(message, UserMessage):
            return replace(
                message,
                attributes={
                    **message.attributes,
                    SIDE: True,
                    ORIGIN: origin,
                    WATCHED: watched_by(origin, watched),
                },
                include_in_messages=False,
            )
        return question(message, origin=origin, watched=watched)

    @staticmethod
    def turn(parts: Sequence[PromptPart], *, hint: str | None = None) -> str | UserMessage:
        """Return the message those parts make up, before any side marking."""
        if not carries_image(parts):
            text = plain_text(parts)
            if hint is None:
                return text
            said = "".join(model_text_part(part) for part in parts)
            return UserMessage(content=f"{said}\n\n{hint}", attributes={"prompt": text})
        content: list[TextContent | ImageContent] = []
        for part in parts:
            if isinstance(part, (str, MentionPart)):
                text = model_text_part(part)
                if text:
                    content.append(TextContent(text))
                continue
            data, media_type = part
            content.append(ImageContent(source=ImageBytesSource(data=data, media_type=media_type)))
        if hint is not None:
            content.append(TextContent(hint))
        message = UserMessage(content=content)
        if hint is not None:
            message.attributes["prompt"] = plain_text(parts)
        return message

    def tasks(self) -> tuple[tuple[str, str], ...]:
        """Return the current session's plan as display-ready status/content pairs."""
        todos = self.runtime.todos
        progress = todos.todos(self.session_id) if todos is not None else None
        return tuple((item.status.value, item.content) for item in progress.todos) if progress else ()

    def steer(self, message: str | UserMessage) -> bool:
        """Queue an urgent user message for the request that is running.

        The agent adopts it at the next model or tool boundary and drops the
        rest of the current task, so the shell offers this only while a turn is
        in flight. Returns whether a running request accepted the message, which
        is what tells the shell it may show the message as queued.

        Args:
            message: What the user typed, as text, or as a message when it carries
                pictures (see :meth:`turn`): zett-agent's steering inbox takes either.
                An empty one is refused without asking the agent, and a request that
                is not running refuses it here.
        """
        if isinstance(message, str):
            if not message.strip():
                return False
            payload: dict[str, object] = {"content": message}
        else:
            if not message.text.strip() and not message.parts:
                return False
            payload = {"message": message}
        return steer_in_flight(self.runtime, self.session_id, payload)


def steer_in_flight(runtime: object, session_id: str, payload: dict[str, object]) -> bool:
    """Emit the steering event for one message, and say whether the running request took it.

    The engine's own delivery (:class:`zettcode.engine.delivery.Delivery`) and the agent's ``steer`` both come through
    here, so the one rule for what a request accepts has one home.
    """
    try:
        agent = runtime.started.agent  # type: ignore[attr-defined]
    except RuntimeError:
        return False
    accepted = agent.emit_external_event(
        ExternalEvent(name=STEERING_MESSAGE_EVENT_NAME, payload=payload),
        config=AgentRunConfig(session_id=session_id),
    )
    return bool(accepted)
