"""What the next request carries: its size, its breakdown, and shrinking it.

Counting a request and summarizing one are the same subject seen from two ends — one says
how full the window is, the other makes room in it — and both are answered from what the
runtime assembled or, before it has assembled one, from what the store holds.
"""

from __future__ import annotations

import asyncio

from zett_agent.agent import AgentRunConfig
from zett_agent.extensions.events import CompactionEvent
from zett_agent.messages import AnyMessage, SystemMessage
from zett_agent.model import ToolDefinition

from zettcode.config import ModelConfig
from zettcode.engine.core import ZettCodeEngine, build_system_prompt
from zettcode.engine.extensions.context import ContextReport
from zettcode.engine.extensions.usage import UsageSnapshot
from zettcode.engine.storage import Session
from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, read_session_metadata
from zettcode.engine.storage.records import LINES, CompactionLine, MessageLine
from zettcode.engine.storage.session_core import load_session_context

from .base import AgentBase


async def report_of(runtime: ZettCodeEngine, session_id: str) -> ContextReport | None:
    """Return what the next request carries, or ``None`` before it was assembled.

    The tokenizer is prepared first; the total is the provider's count of this request, clamped out when it reaches
    the window, because a window-sized figure is about something else. A rebuilt request is not counted locally:
    its list carries messages the live request no longer does, so the provider's count is the only honest total.
    ``window = 0`` means no model is configured; nothing is measured and no share is computed from it.
    """
    tokenizer = runtime.tokenizer
    await tokenizer.prepare()
    model = runtime.active_model
    window = 0 if model is None else model.context_window
    counted = runtime.usage.snapshot(session_id).context_tokens
    reported = counted if 0 < counted < window else None
    if runtime.context.needs_measure(session_id, window=window, tokenizer=tokenizer, reported=reported):
        return await asyncio.to_thread(
            runtime.context.report,
            session_id,
            window=window,
            tokenizer=tokenizer,
            reported=reported,
        )
    return runtime.context.report(session_id, window=window, tokenizer=tokenizer, reported=reported)


def _stored_context_lines(context_bytes: bytes) -> tuple[CompactionLine | None, list[AnyMessage]] | None:
    """Validate the stored context lines into the checkpoint and tail messages.

    The native core emits at most one checkpoint followed by message lines; anything else means the
    file is not what the fast path assumes, and ``None`` sends the caller back to the full read.
    """
    checkpoint: CompactionLine | None = None
    tail: list[AnyMessage] = []
    for raw in context_bytes.split(b"\n"):
        if not raw.strip():
            continue
        line = LINES.validate_json(raw)
        match line:
            case CompactionLine():
                if checkpoint is not None:
                    return None
                checkpoint = line
            case MessageLine():
                tail.append(line.message[0])
            case _:
                return None
    return checkpoint, tail


async def stored_context_report_of(runtime: ZettCodeEngine, session_id: str) -> ContextReport | None:
    """Return a context report measured from the stored session file, without opening the session.

    The file is read off the event loop through the optional native core, its system prompt and stored tail
    rebuilt in the same order :meth:`ContextMixin._stored_request` uses, and then restated so a write in flight
    turns into a fallback instead of a torn report — a cached report included. ``None`` is returned whenever the
    file, extension, record shape or stat is not certain — the caller then opens the session and reports the
    live request instead.

    Args:
        runtime: The engine whose model, tokenizer, context extension and persistence are used.
        session_id: The stored session to report on.
    """
    try:
        path = runtime.persistence.session_path(session_id)

        def _stat_and_load() -> tuple[tuple[int, int], tuple[bytes, int | None]] | None:
            before = path.stat()
            stamp = (before.st_size, before.st_mtime_ns)
            loaded = load_session_context(path)
            if loaded is None:
                return None
            return stamp, loaded

        result = await asyncio.to_thread(_stat_and_load)
    except Exception:
        return None
    if result is None:
        return None
    stamp, (context_bytes, context_tokens) = result
    try:
        metadata_path = runtime.persistence.session_dir(session_id) / SESSION_METADATA_FILE
        metadata = await asyncio.to_thread(read_session_metadata, metadata_path, session_id)
        model = runtime.find_model(metadata.model) if metadata is not None and metadata.model else None
        if model is None:
            model = runtime.active_model
        tokenizer = runtime.tokenizer
        await tokenizer.prepare()
        window = 0 if model is None else (model.context_window or 0)
        reported = context_tokens if context_tokens is not None and 0 < context_tokens < window else None
        extension = runtime.context
        tools = extension.tools
        prompt = build_system_prompt(runtime.config, model=model, role=runtime.system_prompt)
        cached = extension.cached_stored_report(
            session_id,
            stamp=stamp,
            tools=tools,
            window=window,
            tokenizer=tokenizer,
            reported=reported,
            prompt=prompt,
        )
        if cached is not None:
            # The native read and this stat may have seen different files if one was appended in
            # between; a stamp that moved means the cached report is no answer for this file.
            after = await asyncio.to_thread(path.stat)
            if (after.st_size, after.st_mtime_ns) != stamp:
                return None
            return cached

        def _parse_and_measure() -> ContextReport | None:
            parsed = _stored_context_lines(context_bytes)
            if parsed is None:
                return None
            checkpoint, tail = parsed
            messages: list[AnyMessage] = [SystemMessage(content=prompt)]
            if checkpoint is not None and checkpoint.message:
                messages.append(checkpoint.message[0])
            messages.extend(message for message in tail if message.include_in_messages)
            after = path.stat()
            if (after.st_size, after.st_mtime_ns) != stamp:
                return None
            return extension.stored_report(
                session_id,
                stamp=stamp,
                messages=messages,
                tools=tools,
                window=window,
                tokenizer=tokenizer,
                reported=reported,
                prompt=prompt,
            )

        return await asyncio.to_thread(_parse_and_measure)
    except Exception:
        return None


class ContextMixin(AgentBase):
    """Report the request the next turn would send, and compact the conversation behind it."""

    @property
    def usage(self) -> UsageSnapshot:
        """Return the active session's cumulative token counters.

        The numbers come from the usage extension's in-memory totals, so the
        status line can read them every frame; a session replayed from the store
        is seeded before this is asked.
        """
        return self.runtime.usage.snapshot(self.session_id)

    async def context_report(self) -> ContextReport | None:
        """Return what the next request carries, or ``None`` before it was assembled."""
        return await report_of(self.runtime, self.session_id)

    async def stored_context_report(self, session_id: str) -> ContextReport | None:
        """Return a report measured from a stored session without opening it.

        This is the fast path for a session another process or slot has not opened here: it reads the
        conversation file directly and returns ``None`` whenever anything is uncertain, so the caller
        falls back to opening the session and reporting the live request.
        """
        return await stored_context_report_of(self.runtime, session_id)

    async def ensure_compactable(self) -> None:
        """Refuse a compaction that would do nothing, before a row is put up for it.

        The command opens a working row before it starts; checking the
        checkpoint first keeps a refusal from leaving that row behind with no
        work and no text.

        Raises:
            SessionLocked: Another process has this session open.
            ValueError: The newest checkpoint already covers the branch.
        """
        self.require_session()
        if await self._compacted_at_the_head():
            raise ValueError("Already compacted; send a message before compacting again")

    async def compact(self) -> CompactionEvent | None:
        """Summarize the conversation now, without adding a turn to it.

        zett-agent runs one pass over the restored session and dispatches every
        event it emits, so the transcript animates the same ``Compacting`` row an
        automatic compaction shows. Nothing is appended to the conversation and
        no primary model call is made: the only work is the summary itself.

        Returns:
            The checkpoint that was stored, or ``None`` when there was nothing
            worth replacing.

        Raises:
            SessionLocked: Another process has this session open, and a checkpoint is a write.
            ValueError: When the newest checkpoint already covers the branch —
                a second pass would summarize nothing but the checkpoint.
        """
        await self.ensure_compactable()
        return await self._compact_pass()

    async def _compact_pass(self) -> CompactionEvent | None:
        """Run the pass after the caller has checked that there is something to compact."""
        await self.runtime.start()
        return await self.runtime.started.compact(
            config=AgentRunConfig(session_id=self.session_id),
            model=self.runtime.provider,
            metadata=self.runtime.run_metadata(self.session_id),
        )

    async def _compacted_at_the_head(self) -> bool:
        """Return whether nothing has been appended since the newest checkpoint.

        Messages and checkpoints both carry ``created_at``, so the last message
        being older than the last checkpoint is what says the branch has not
        moved since it was summarized — no matter which session is active or
        whether the transcript in this process ever showed that compaction.
        Reading the file is file work, so it runs on a worker: it must not hold
        the loop while a frame is waiting to be drawn.
        """
        try:
            session = await asyncio.to_thread(self.runtime.persistence.read, self.session_id)
        except ValueError:
            # A runtime without a store to read: no checkpoint can cover it.
            return False
        latest = session.latest_compaction
        if latest is None or session.head_id is None:
            return False
        head = session.message(session.head_id)
        return head is not None and head.created_at <= latest.created_at

    def _context_request(self, session: Session) -> tuple[tuple[AnyMessage, ...], tuple[ToolDefinition, ...]]:
        """Return the messages and tools the next turn would send.

        The request this process assembled is the honest answer; before one has
        run — a session restored into a fresh process — the instructions and the
        active branch stand in for it, which is all that can be known there.
        """
        assembled = self.runtime.context.assembled(self.session_id)
        if assembled is not None:
            messages, tools = assembled
            return tuple(messages), tuple(tools)
        return self._stored_request(session, self.runtime.active_model), self.runtime.context.tools

    def _stored_request(self, session: Session, model: ModelConfig | None) -> tuple[AnyMessage, ...]:
        """Reconstruct the base prompt and dialogue without borrowing another session's request.

        A lazy restore captures its selected model because the active one can change before a report is read.
        This estimate omits project and tool instructions: those can depend on the session or model, so reusing
        system messages captured from another request would put the wrong instructions in a report or export.
        """
        prompt = build_system_prompt(self.runtime.config, model=model, role=self.runtime.system_prompt)
        checkpoint, tail = session.active()
        stored: list[AnyMessage] = [checkpoint.message[0]] if checkpoint is not None else []
        stored.extend(line.message[0] for line in tail if line.message[0].include_in_messages)
        return (SystemMessage(content=prompt), *stored)
