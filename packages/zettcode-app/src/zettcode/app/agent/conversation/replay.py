"""Rebuild a transcript from a stored branch, the way ``/resume`` restores one.

The walk lives here, apart from the shell, so that how a stored turn, a tool result,
or the reasoning that came with an answer becomes a row is written down once and is
the same whoever asks.

The transcript keeps only its newest ``max_entries`` entries, so a long branch is
not replayed from its beginning: the walk starts where the entries that will be kept
begin, and the rest of the branch contributes only what is recorded beside its
messages — the usage of each reply — which needs no message decoded at all.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from zett_agent.messages import (
    AnyMessage,
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    SystemMessage,
    ToolMessage,
    UserMessage,
)

from zettcode.config import DEFAULT_TRANSCRIPT_MAX_ENTRIES
from zettcode.engine.dialogue.ask import declined_answer
from zettcode.engine.dialogue.side import is_side_line, is_watched_side_line
from zettcode.engine.extensions.usage import UsageSnapshot, session_usage
from zettcode.engine.server_tools import ServerToolRun, answer_after_tools, describe_output, runs_in_blocks
from zettcode.engine.storage import MessageLine, Session
from zettcode.messaging.relayed import Relayed, relay_of
from zettcode.plugin_api.entries import EntryStatus
from zettcode.presenters.presenters import DEFAULT_PRESENTERS, Presenters
from zettcode.wire import VIA_USER

from .rendering import DEFAULT_RENDERERS, Renderers
from .stops import stop_text
from .transcript import Transcript

#: Entries of margin past the ones a window has to hold. Counting what a message will
#: add is an upper bound — consecutive replies with no row between them share one
#: answer, and a result whose call is before the window adds nothing — so the window
#: starts a little earlier than the count says it needs to.
WINDOW_SLACK = 64

#: Matches the envelope line ``im-hub`` prepends to external IM messages so legacy Bot transcripts
#: stored before ``RELAY`` was persisted on direct turns still render with their external highlight.
_IM_ENVELOPE_RE = re.compile(
    r"^\[[^\[\]\r\n]+ from [^\r\n\]]+\|\s*route=(?:weixin|wecom|feishu|dingtalk|telegram|slack|discord):[^\r\n\]]+\]"
)


def legacy_im_relay(text: str) -> Relayed | None:
    """Return a synthetic ``im-hub`` ``Relayed`` marker for legacy IM envelopes lacking stored ``RELAY`` metadata."""
    if not text or not _IM_ENVELOPE_RE.match(text):
        return None
    return Relayed(sender_id="im-hub", sender="im-hub", text=text, via=VIA_USER, hops=1)


_legacy_im_relay = legacy_im_relay


@dataclass(frozen=True, slots=True)
class Replayed:
    """What one stored branch replays into.

    Attributes:
        transcript: The newest entries of the branch, ready to render or install.
        usage: Totals accumulated from the usage every stored reply recorded, the
            ones before the transcript's window included.
        lines: The whole active branch, oldest first.
    """

    transcript: Transcript
    usage: UsageSnapshot
    lines: Sequence[MessageLine]

    @property
    def history(self) -> tuple[AnyMessage, ...]:
        """Return the messages a request would carry, oldest first.

        Everything on the branch that is not an instruction or a side question. It is
        worked out when asked for, because it needs every message on the branch
        decoded, which restoring a session into the shell never wants.
        """
        return tuple(
            line.message[0]
            for line in self.lines
            if not is_side_line(line)
            and line.message[0].include_in_messages
            and not isinstance(line.message[0], SystemMessage)
        )


def entries_added_by(message: AnyMessage) -> int:
    """Return the most rows replaying one message adds to the transcript."""
    match message:
        case UserMessage():
            return 1
        case AssistantMessage():
            stopped = message.stop is not None and not message.stop.ok
            return (
                bool(message.reasoning)
                + bool(message.content)
                + len(message.tool_calls)
                + len(runs_in_blocks(message.replay_blocks))
                + stopped
            )
        case _:
            return 0


def window_start(lines: Sequence[MessageLine], entries: int, *, compactions: Sequence[Any] = ()) -> int:
    """Return the index of the line to start replaying from to end with ``entries`` rows.

    The branch is walked from its newest line, so the only messages looked inside are
    the ones the window will replay anyway; a short branch returns 0 and is replayed
    whole. A side run nobody watched is skipped here as it is skipped below, or the
    count would reach its target on rows the window then drops and the restored
    transcript would hold fewer rows than it was asked for.

    Args:
        lines: The active branch, oldest first.
        entries: Rows the window has to hold.
        compactions: Compaction checkpoints attached to lines on the branch.
    """
    compaction_rows: dict[str, int] = {}
    for compaction in compactions:
        if getattr(compaction, "message", None):
            compaction_rows[compaction.parent] = compaction_rows.get(compaction.parent, 0) + 2
    wanted = entries + WINDOW_SLACK
    seen = 0
    for index in range(len(lines) - 1, -1, -1):
        if is_side_line(lines[index]) and not is_watched_side_line(lines[index]):
            continue
        seen += entries_added_by(lines[index].message[0]) + compaction_rows.get(lines[index].id, 0)
        if seen >= wanted:
            return index
    return 0


def replay(
    session: object,
    *,
    renderers: Renderers = DEFAULT_RENDERERS,
    presenters: Presenters = DEFAULT_PRESENTERS,
    frame: int = 0,
    max_entries: int = DEFAULT_TRANSCRIPT_MAX_ENTRIES,
    workspace: Path | None = None,
) -> Replayed:
    """Rebuild a session's active branch into entries, totals, and messages.

    Args:
        session: The parsed session (the ``records`` of an SDK ``StoredSession``; typed ``object`` because its type is
            the engine's, which the views do not import).
        renderers: Chain that phrases tool rows.
        presenters: How each row is drawn.
        frame: The animation step the rebuilt rows start at.
        max_entries: How many entries the transcript keeps. Only the lines that
            produce them are decoded and walked; the older ones add their usage to
            the totals and nothing else.
    """
    lines = cast("Session", session).branch()
    compactions = cast("Session", session).compactions
    start = (
        window_start(lines, max_entries, compactions=compactions) if compactions else window_start(lines, max_entries)
    )
    transcript = replay_window(
        lines[start:],
        compactions=compactions,
        renderers=renderers,
        presenters=presenters,
        frame=frame,
        max_entries=max_entries,
        workspace=workspace,
    )
    return Replayed(transcript=transcript, usage=session_usage(lines), lines=lines)


def replay_window(
    window: Sequence[MessageLine],
    *,
    compactions: Sequence[Any] = (),
    renderers: Renderers = DEFAULT_RENDERERS,
    presenters: Presenters = DEFAULT_PRESENTERS,
    frame: int = 0,
    max_entries: int = DEFAULT_TRANSCRIPT_MAX_ENTRIES,
    workspace: Path | None = None,
) -> Transcript:
    """Rebuild a transcript from the lines one replay window holds.

    The lines are already selected — by :func:`window_start` for the Python full
    path, or handed over by the native session core — so this walks exactly what
    it is given, oldest first. It sums no usage: the lines outside the window
    still count towards the session's totals, and only a caller holding the whole
    active branch can add those up.

    Args:
        window: The branch lines to replay, oldest first.
        renderers: Chain that phrases tool rows.
        presenters: How each row is drawn.
        frame: The animation step the rebuilt rows start at.
        max_entries: How many entries the transcript keeps; the oldest overflow
            is dropped as the rows are added.
    """
    transcript = Transcript(renderers=renderers, presenters=presenters, max_entries=max_entries, workspace=workspace)
    transcript.frame = frame
    by_parent: dict[str, list[Any]] = {}
    for compaction in sorted(compactions, key=lambda item: item.version):
        by_parent.setdefault(compaction.parent, []).append(compaction)
    for line in window:
        # A side question the reader watched is shown again — restoring the session restores the transcript they were
        # looking at — while staying out of ``history``, which is what the next request would carry. One nobody watched
        # is left out whole, question and answer: a plugin's recap is asked with nothing on screen, so restoring it
        # would put words in the conversation that were never said there.
        side = is_side_line(line)
        if side and not is_watched_side_line(line):
            continue
        message = line.message[0]
        match message:
            case UserMessage():
                # A message whose ``@`` references expanded carries the text the
                # reader typed as an attribute; the row restores that, while
                # ``history`` keeps the text the model was given. An empty
                # attribute is a real prompt too (an image-only turn, or a Bot
                # turn whose task snapshot was attached): it must not fall back
                # to the model's text, which carries that attached context.
                original = message.attributes.get("prompt")
                shown = original if isinstance(original, str) else message.text
                attached = tuple(
                    (part.source.data, part.source.media_type)
                    for part in message.parts
                    if isinstance(part, ImageContent) and isinstance(part.source, ImageBytesSource) and part.source.data
                )[:4]
                relayed = relay_of(message.attributes, shown)
                if relayed is None and not side:
                    relayed = _legacy_im_relay(shown)
                if relayed is not None and not side:
                    transcript.relayed_message(relayed, images=attached)
                else:
                    transcript.user_message(shown, side=side, images=attached)
            case AssistantMessage():
                if message.reasoning:
                    transcript.restore_thinking(message.reasoning, line.timing.reasoning_duration_ns)
                runs = runs_in_blocks(message.replay_blocks)

                def hosted(rows: Sequence[ServerToolRun] = runs) -> None:
                    """Add the rows of the tools the endpoint ran, each closed by its own result."""
                    for run in rows:
                        transcript.start_tool(run.call_id, run.name, run.arguments)
                        transcript.complete_tool(
                            run.call_id,
                            describe_output(run),
                            status=EntryStatus.FAILED if run.error else EntryStatus.COMPLETED,
                            wait=False,
                        )

                # A hosted tool has no message of its own: its call and result are both in the answer's blocks, kept
                # because the provider needs them back. Where the answer's text sits in those blocks is where the row
                # goes relative to it, so a reopened session reads in the order the run did.
                if not answer_after_tools(message.replay_blocks) and message.content:
                    transcript.append_answer(message.content)
                hosted()
                if answer_after_tools(message.replay_blocks) and message.content:
                    transcript.append_answer(message.content)
                for call in message.tool_calls:
                    transcript.start_tool(call.id, call.name, call.arguments)
                if message.stop is not None and not message.stop.ok:
                    transcript.error(stop_text(message.stop))
            case ToolMessage():
                status = EntryStatus.COMPLETED if message.success else EntryStatus.FAILED
                if message.name == "ask_user" and declined_answer(message.text):
                    # A cancelled question is an answer of its own, not a failure.
                    status = EntryStatus.SKIPPED
                transcript.complete_tool(message.tool_call_id, message.text, status=status, wait=False)
            case _:
                continue
        for compaction in by_parent.get(line.id, ()):
            if compaction.message:
                transcript.restore_compaction(compaction.message[0].text)
    transcript.finish_restored_tools()
    return transcript
