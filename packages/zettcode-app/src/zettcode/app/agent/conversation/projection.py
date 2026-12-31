"""Project agent events into transcript entries.

The agent's events are translated once, by :func:`zettcode.sdk.translation.translate`, into the SDK's typed events,
and this module draws those. A program that drives the agent through the SDK reads the same events, so what the
terminal shows and what the SDK reports cannot drift apart.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from zett_agent.dispatcher import AgentEventDispatcher
from zett_agent.events import AgentEvent

from zettcode.engine.dialogue.ask import declined_answer
from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.entries import EntryStatus
from zettcode.sdk.events import (
    AnyEvent,
    ApprovalRequested,
    CompactionDelta,
    CompactionFinished,
    CompactionStarted,
    Finished,
    ModelStopped,
    Notice,
    QuestionAsked,
    ReasoningDelta,
    ReasoningFinished,
    ReasoningStarted,
    ServerToolFinished,
    ServerToolStarted,
    Steered,
    SteeringFinished,
    SteeringInterrupted,
    SubagentActivity,
    TextDelta,
    ToolFinished,
    ToolProgress,
    ToolStarted,
    UsageUpdated,
)
from zettcode.sdk.translation import Bridge, translate
from zettcode.sdk.types import Usage

from .pacer import StreamPacer
from .stops import stop_text
from .transcript import Transcript


class _NobodyAnswers(Bridge):
    """The bridge of a projector that was given nobody to answer for: an answer sent through it goes nowhere."""

    def approve(self, session_id: str, call_id: str, approve: bool, remember: bool) -> None:
        raise RuntimeError("This projector has no agent to carry an approval to")

    def answer(self, question: object, text: str | None) -> None:
        raise RuntimeError("This projector has no agent to carry an answer to")


logger = logging.getLogger("zettcode.terminal")


def usage_from_payload(raw: dict[str, Any]) -> Usage:
    """Build a :class:`Usage` snapshot from a server JSON payload dictionary."""
    return Usage(
        input_tokens=int(raw.get("input_tokens", 0)),
        output_tokens=int(raw.get("output_tokens", 0)),
        cache_read_tokens=int(raw.get("cache_read_tokens", 0)),
        cache_write_tokens=int(raw.get("cache_write_tokens", 0)),
        reasoning_tokens=int(raw.get("reasoning_tokens", 0)),
        seconds=float(raw.get("seconds", 0.0)),
        requests=int(raw.get("requests", 0)),
        context_tokens=int(raw.get("context_tokens", 0)),
        cache_reported=bool(raw.get("cache_reported", True)),
    )


def event_from_server_payload(
    event_name: str,
    payload: dict[str, Any],
    *,
    default_session_id: str = "",
) -> AnyEvent | None:
    """Translate one ``zettcode-server`` SSE JSON payload into a typed SDK event.

    Returns ``None`` for non-SDK transport frames (such as ``error`` or ``raw``), already-settled
    approval/question frames, or unknown event types.
    """
    kind = str(payload.get("type", event_name))
    raw_sid = payload.get("session_id")
    session_id = str(raw_sid) if raw_sid is not None else default_session_id

    if kind == "text_delta":
        return TextDelta(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "reasoning_started":
        return ReasoningStarted(session_id=session_id)
    if kind == "reasoning_delta":
        return ReasoningDelta(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "reasoning_finished":
        return ReasoningFinished(session_id=session_id)
    if kind == "tool_started":
        args = payload.get("arguments")
        return ToolStarted(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            name=str(payload.get("name", "")),
            arguments=dict(args) if isinstance(args, dict) else {},
        )
    if kind == "subagent_activity":
        return SubagentActivity(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            activity=str(payload.get("activity", "")),
        )
    if kind == "tool_progress":
        return ToolProgress(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            output=str(payload.get("output", "")),
        )
    if kind == "tool_finished":
        return ToolFinished(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            name=str(payload.get("name", "")),
            output=str(payload.get("output", "")),
            ok=bool(payload.get("ok", True)),
            skipped=bool(payload.get("skipped", False)),
        )
    if kind == "server_tool_started":
        args = payload.get("arguments")
        return ServerToolStarted(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            name=str(payload.get("name", "")),
            arguments=dict(args) if isinstance(args, dict) else {},
        )
    if kind == "server_tool_finished":
        args = payload.get("arguments")
        return ServerToolFinished(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            name=str(payload.get("name", "")),
            arguments=dict(args) if isinstance(args, dict) else {},
            output=str(payload.get("output", "")),
            ok=bool(payload.get("ok", True)),
        )
    if kind == "compaction_started":
        return CompactionStarted(session_id=session_id)
    if kind == "compaction_delta":
        return CompactionDelta(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "compaction_finished":
        return CompactionFinished(session_id=session_id, applied=bool(payload.get("applied", False)))
    if kind == "model_stopped":
        raw_message = payload.get("message")
        return ModelStopped(
            session_id=session_id,
            reason=str(payload.get("reason", "other")),
            message=str(raw_message) if raw_message else None,
        )
    if kind == "steered":
        return Steered(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "steering_finished":
        return SteeringFinished(session_id=session_id)
    if kind == "steering_interrupted":
        return SteeringInterrupted(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "finished":
        return Finished(session_id=session_id, text=str(payload.get("text", "")))
    if kind == "usage_updated":
        raw_usage = payload.get("usage")
        if isinstance(raw_usage, dict):
            return UsageUpdated(session_id=session_id, usage=usage_from_payload(raw_usage))
        return None
    if kind == "notice":
        return Notice(
            session_id=session_id,
            text=str(payload.get("text", "")),
            level=str(payload.get("level", "info")),
        )
    if kind == "approval_requested" and not payload.get("approved"):
        raw_timeout = payload.get("timeout_seconds")
        timeout = int(raw_timeout) if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) else None
        raw_work_dir = payload.get("work_dir")
        return ApprovalRequested(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            command=str(payload.get("command", "")),
            timeout_seconds=timeout,
            remember_supported=bool(payload.get("remember_supported", False)),
            work_dir=str(raw_work_dir) if raw_work_dir else None,
        )
    if kind == "question_asked" and not payload.get("answered"):
        raw_options = payload.get("options")
        options = tuple(str(item) for item in raw_options) if isinstance(raw_options, list) else ()
        return QuestionAsked(
            session_id=session_id,
            call_id=str(payload.get("call_id", "")),
            question=str(payload.get("question", "")),
            options=options,
            allow_multiple=bool(payload.get("allow_multiple", False)),
        )
    return None


class TranscriptProjector(AgentEventDispatcher):
    """Turn AgentClient callbacks into transcript blocks.

    Every callback returns immediately. The approval callback in particular must
    not await the user: the agent is already suspended waiting for the response
    that the UI will emit later.
    """

    def __init__(
        self,
        transcript: Transcript,
        *,
        bridge: Bridge | None = None,
        on_approval: Callable[[ApprovalRequested], None] | None = None,
        on_ask: Callable[[QuestionAsked], None] | None = None,
        on_usage: Callable[[Usage, str], None] | None = None,
        on_steering_started: Callable[[str], Relayed | str | None] | None = None,
        on_steering_interrupted: Callable[[str], None] | None = None,
        side_running: Callable[[], bool] | None = None,
        pacer: StreamPacer | None = None,
    ) -> None:
        """Send projected events to ``transcript``; approvals go to ``on_approval``.

        Args:
            transcript: Model that receives the projected entries.
            bridge: How an answer to an approval or a question reaches the suspended agent
                (:class:`zettcode.sdk.translation.AgentBridge` over the shell's agent).
            on_approval: Called synchronously for a shell approval request; the
                callback must not await, because the agent is suspended until the
                UI answers it later.
            on_ask: Called synchronously with each question the model asks; the
                callback must not await, for the same reason.
            on_usage: Called synchronously with each cumulative usage update and the session it is for, so
                the shell can refresh the status line without polling the store.
            on_steering_started: Called with the text of a queued steering
                message the agent just adopted, so the shell can drop it from
                the pending queue before the row is echoed. What it returns, when
                it is a :class:`~zettcode.messaging.relayed.Relayed`, is drawn as that session's
                message — what its sender wrote, not the line the model reads; a
                string is drawn as the row's text.
            on_steering_interrupted: Called with the text of a steering message
                a newer one superseded, so the shell can drop it too.
            side_running: Asked whether the run in flight is a side question — a question the model answers without
                the exchange joining the conversation. Such a run is drawn only when the shell began it, so a
                plugin that asks one for itself (a recap) is not also drawn as an answer of its own. ``None``
                treats every run as one the shell began. Two plain flags are enough here because the SDK runs one
                request at a time: a second run is refused while one is in flight, so a plugin's ask cannot
                overlap a turn the shell began and a stale answer cannot be drawn as a turn's.
        """
        self.transcript = transcript
        self.bridge: Bridge = bridge if bridge is not None else _NobodyAnswers()
        self.on_approval = on_approval
        self.on_ask = on_ask
        self.on_usage = on_usage
        self.on_steering_started = on_steering_started
        self.on_steering_interrupted = on_steering_interrupted
        #: What a hosted tool's input has streamed so far, by call. The translation fills it as fragments arrive
        #: and reads the query out of it when the call reports back.
        self._hosted: dict[str, str] = {}
        #: Whether the shell began the run in flight, and so draws it.
        self._begun = False
        #: Whether a run nobody began has been reported as left out, so dropping one is a line and not one per
        #: token; it is cleared when a turn is begun, so it reports the next run that way too.
        self._reported_side = False
        self._side_running = side_running
        self._steering_interruption_reported = False
        self.pacer = pacer

    def begin_turn(
        self,
        prompt: str,
        *,
        side: bool = False,
        relayed: Relayed | None = None,
        images: tuple[tuple[bytes, str], ...] = (),
    ) -> None:
        """Begin drawing one run into the transcript, echoing the prompt that asked for it.

        The shell begins a turn before every run it shows on screen, which is also how a side question it asked
        is told apart from one a plugin asked for itself: see ``side_running``.

        Args:
            prompt: What the reader asked, echoed as the turn's first row.
            side: The question is a side one, which the transcript shows as such.
            relayed: The turn answers a message another session sent, which the transcript shows as that.
            images: Attached image payloads ``(bytes, media_type)`` to preview inline.
        """
        # The row first, the flag second: an echo that raises leaves no run to draw, and a flag set before it would
        # stay set, drawing every later side question as an answer of its own.
        if relayed is None:
            self.transcript.begin_turn(prompt, side=side, images=images)
        else:
            self.transcript.begin_turn(prompt, side=side, relayed=relayed, images=images)
        self._begun = True
        self._reported_side = False

    def reset_pacer(self) -> None:
        """Reset stream pacer rate state for a new/resumed turn without adding a prompt row."""
        if self.pacer is not None:
            self.pacer.flush()
            self.pacer.reset()

    def flush_pacer(self) -> None:
        """Immediately drain any buffered paced stream text (barrier before terminal notices/errors)."""
        if self.pacer is not None:
            self.pacer.flush()

    def end_turn(self) -> None:
        """Stop drawing, once the run the shell began has ended.

        Nothing of whatever runs next is drawn until a turn is begun for it, which is what keeps a plugin's own
        side question out of the transcript between turns.
        """
        if self.pacer is not None:
            self.pacer.flush()
            self.pacer.reset()
        self._begun = False

    async def dispatch(self, event: AgentEvent) -> None:
        """Note that the agent spoke, then draw what the event stands for.

        Every event ends a silence, whichever it is: the waiting row counts how long it has been since the model
        last said anything, and has to be told each time it does.

        A side question the shell did not begin is left out: its answer would land under the last turn's line as a
        reply nobody asked for, and whoever asked for it — a plugin's recap — draws the part it wants itself. The
        drop is logged, a line rather than one per token, so an answer that is missing from the transcript can be
        explained from the log.
        """
        self.transcript.heard()
        if not self._begun and self._side_running is not None and self._side_running():
            if not self._reported_side:
                self._reported_side = True
                logger.debug("projector.side_not_drawn", extra={"session": event.session_id})
            # Hidden transcript, not hidden spend: the cumulative snapshot still feeds the status line and Hub.
            for translated in translate(event, self.bridge):
                if isinstance(translated, UsageUpdated):
                    self.project(translated, event)
            return
        for translated in translate(event, self.bridge, self._hosted):
            self.project(translated, event)
        if event.server_tool_input_delta is not None:
            self._restate_hosted_input(event.server_tool_input_delta.call_id)

    def _restate_hosted_input(self, call_id: str) -> None:
        """Update a running hosted tool row as soon as its streamed JSON input parses cleanly."""
        raw = self._hosted.get(call_id)
        if not raw or not raw.rstrip().endswith("}"):
            return
        try:
            parsed = json.loads(raw)
        except ValueError:
            return
        if isinstance(parsed, dict) and parsed:
            self.transcript.restate_tool(call_id, parsed)

    def project_server_payload(self, event_name: str, payload: dict[str, Any]) -> None:
        """Project one SSE JSON payload from ``zettcode-server`` through :meth:`project`."""
        self.transcript.heard()
        kind = str(payload.get("type", event_name))
        if kind == "error":
            if self.pacer is not None:
                self.pacer.flush()
            self.transcript.complete_thinking()
            self.transcript.error(str(payload.get("message", "Run failed")))
            return
        event = event_from_server_payload(event_name, payload)
        if event is not None:
            self.project(event)

    def project(self, event: AnyEvent, source: AgentEvent | None = None) -> None:
        """Draw one SDK event.

        Args:
            event: The event, as the SDK reports it.
            source: The agent event it came from, for the few details the SDK's event leaves out.
        """
        transcript = self.transcript
        if not isinstance(event, SteeringInterrupted):
            self._steering_interruption_reported = False
        match event:
            case TextDelta(text=text):
                # Closes reasoning before the first answer token lands in the transcript.
                if self.pacer is not None:
                    self.pacer.flush("thinking")
                    transcript.complete_thinking()
                    self.pacer.push("answer", text)
                else:
                    transcript.complete_thinking()
                    transcript.append_answer(text)
            case ReasoningStarted():
                transcript.start_thinking()
            case ReasoningDelta(text=text):
                if self.pacer is not None:
                    self.pacer.push("thinking", text)
                else:
                    transcript.append_thinking(text)
            case ReasoningFinished():
                if self.pacer is not None:
                    self.pacer.flush("thinking")
                transcript.complete_thinking()
            case ToolStarted(call_id=call_id, name=name, arguments=arguments):
                if self.pacer is not None:
                    self.pacer.flush()
                logger.debug("tool.start", extra={"tool": name, "call": call_id})
                transcript.start_tool(call_id, name, arguments)
            case SubagentActivity(call_id=call_id, activity=activity):
                transcript.update_task_activity(call_id, activity)
            case ToolProgress(call_id=call_id, output=output):
                transcript.update_tool_progress(call_id, output)
            case ToolFinished(call_id=call_id, name=name, output=output, ok=ok, skipped=skipped):
                if self.pacer is not None:
                    self.pacer.flush()
                logger.debug("tool.finish", extra={"tool": name, "call": call_id, "ok": ok, "skipped": skipped})
                self._tool_finished(call_id, name, output, ok, skipped)
            case ServerToolStarted(call_id=call_id, name=name, arguments=arguments):
                if self.pacer is not None:
                    self.pacer.flush()
                transcript.start_tool(call_id, name, arguments)
            case ServerToolFinished(call_id=call_id, arguments=arguments, output=output, ok=ok):
                if arguments:
                    # The row opened before its input had streamed in; now it knows what was searched for.
                    transcript.restate_tool(call_id, arguments)
                status = EntryStatus.COMPLETED if ok else EntryStatus.FAILED
                transcript.complete_tool(call_id, output or "Completed", status=status)
            case CompactionStarted():
                if self.pacer is not None:
                    self.pacer.flush()
                transcript.start_compaction()
            case CompactionDelta(text=text):
                transcript.append_compaction(text)
            case CompactionFinished(applied=applied):
                transcript.complete_compaction()
                transcript.notice(f"Context compaction {'applied' if applied else 'skipped'}")
            case ModelStopped(message=message):
                # The event follows the step's completion and is sent only for an abnormal ending, so the reply
                # above it is whatever the model managed to write, and this line is what stands between it and
                # being taken for an answer.
                if self.pacer is not None:
                    self.pacer.flush()
                transcript.complete_thinking()
                stop = source.stop if source is not None else None
                if stop is not None and not stop.ok:
                    transcript.error(stop_text(stop))
                elif source is None and message:
                    transcript.error(message)
            case Steered(text=text):
                if self.pacer is not None:
                    self.pacer.flush()
                adopted = self.on_steering_started(text) if self.on_steering_started is not None else None
                if isinstance(adopted, Relayed):
                    transcript.begin_turn(adopted.text, relayed=adopted)
                else:
                    transcript.begin_turn(adopted or text)
            case SteeringFinished():
                if self.pacer is not None:
                    self.pacer.flush()
                transcript.complete_thinking()
            case SteeringInterrupted(text=text):
                if self.pacer is not None:
                    self.pacer.flush()
                if self.on_steering_interrupted is not None:
                    self.on_steering_interrupted(text)
                transcript.complete_thinking()
                if not self._steering_interruption_reported:
                    transcript.notice("steering superseded by a newer message")
                    self._steering_interruption_reported = True
            case Finished():
                if self.pacer is not None:
                    self.pacer.flush()
                transcript.complete_thinking()
            case ApprovalRequested() if self.on_approval is not None:
                self.on_approval(event)
            case QuestionAsked() if self.on_ask is not None:
                self.on_ask(event)
            case UsageUpdated(session_id=session_id, usage=usage) if self.on_usage is not None:
                self.on_usage(usage, session_id)
            case Notice(text=text):
                # News about an MCP server or its configuration. It is a remark in the conversation,
                # not an error: the request goes on without whatever could not be reached.
                transcript.notice(text)
            case _:
                pass

    def _tool_finished(self, call_id: str, name: str, output: str, ok: bool, skipped: bool) -> None:
        """Attach a tool's ending to its row: skipped, failed, or done.

        A question the reader cancelled comes back as a result, not a failure: the model reads that it was declined
        and carries on. The row is marked skipped so it does not look like a question that was answered.
        """
        if skipped:
            self.transcript.complete_tool(call_id, output or "Skipped", status=EntryStatus.SKIPPED)
        elif not ok:
            self.transcript.complete_tool(call_id, output or "Tool failed", status=EntryStatus.FAILED)
        else:
            declined = name == "ask_user" and declined_answer(output)
            self.transcript.complete_tool(
                call_id, output or "Completed", status=EntryStatus.SKIPPED if declined else EntryStatus.COMPLETED
            )
