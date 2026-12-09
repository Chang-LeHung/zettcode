"""Read-only Hub history, projected into the same transcript as live chat."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.widgets.transcript import TranscriptView
from zettcode.plugin_api.entries import EntryStatus, ToolEntry
from zettcode.sdk.daemons import daemon_history_page
from zettcode.sdk.external_history import ASSISTANT, LEGACY_TOOL, TOOL_CALL, TOOL_RESULT, TURN_END, USER
from zettcode.sdk.relay import relayed_of
from zettcode.sdk.types import IncomingMessage
from zettcode.tui import SEPARATOR, Canvas, Rect, Style, Widget

if TYPE_CHECKING:
    from zettcode.sdk.external_history import HistoryEvent
    from zettcode.sdk.types import Message


def _native(transcript: Transcript, messages: Sequence[Message]) -> None:
    for message in messages:
        text = message.text + ("\n[Image attachments]" if message.images else "")
        if message.role == "user":
            relay = message.relay
            if relay is None:
                transcript.user_message(text)
            else:
                transcript.relayed_message(
                    relayed_of(IncomingMessage(relay.sender_id, relay.sender, text, relay.via, relay.hops))
                )
        elif message.role == "assistant":
            if text:
                transcript.append_answer(text)
            for call in message.tool_calls:
                transcript.start_tool(call.id, call.name, call.arguments)
        elif message.role == "tool" and message.tool_call_id is not None:
            status = EntryStatus.COMPLETED if message.ok else EntryStatus.FAILED
            transcript.complete_tool(message.tool_call_id, text, status=status, wait=False)
        elif message.role == "summary":
            transcript.notice(f"Compaction summary: {text}")


def _external(transcript: Transcript, events: Sequence[HistoryEvent], *, has_older: bool) -> None:
    def call_key(event: HistoryEvent) -> str:
        return f"{event.turn}:{event.payload.get('call_id')}"

    calls = {call_key(event) for event in events if event.kind == TOOL_CALL}
    assistant_turns = {event.turn for event in events if event.kind == ASSISTANT}
    arguments: dict[str, str] = {}
    for event in events:
        data = event.payload
        call = call_key(event)
        if event.kind == USER:
            text = str(data.get("text", "")) + ("\n[Image attachments]" if data.get("images") else "")
            transcript.user_message(f"{data.get('sender') or 'User'}: {text}")
        elif event.kind == ASSISTANT:
            transcript.append_answer(str(data.get("text", "")))
        elif event.kind == TOOL_CALL:
            args = data.get("arguments")
            arguments[call] = json.dumps(args, ensure_ascii=False, indent=2)
            transcript.start_tool(call, str(data.get("name", "Tool")), {})
        elif event.kind == TOOL_RESULT:
            status = EntryStatus.FAILED if data.get("error") else EntryStatus.COMPLETED
            text = str(data.get("text") or "(no text)")
            if call not in calls:
                transcript.start_tool(call, "Tool result", {})  # the call may be on an older page
            body = f"Arguments: {arguments.pop(call)}\n\n{text}" if call in arguments else text
            transcript.complete_tool(call, body, status=status, wait=False)
        elif event.kind == LEGACY_TOOL:
            transcript.notice(f"{data.get('name')} (older record; no details)")
        elif event.kind == TURN_END:
            if data.get("interrupted"):
                transcript.notice("Interrupted")
            elif error := data.get("error"):
                transcript.error(str(error))
            # At a partial turn boundary an older page may already contain the answer text.
            elif event.turn not in assistant_turns and not (has_older and event.turn == events[0].turn):
                if answer := data.get("text"):
                    transcript.append_answer(str(answer))
    for call, args in arguments.items():
        transcript.complete_tool(
            call, f"Result not confirmed\nArguments: {args}", status=EntryStatus.SKIPPED, wait=False
        )


class HistoryView(Widget):
    """Read a snapshot into an isolated transcript; external pages load on demand."""

    def __init__(
        self,
        workspace: str,
        session_id: str,
        harness: str,
        label: str,
        repaint: Callable[[], None],
        read_native: Callable[[], Awaitable[list[Message]]] | None = None,
    ) -> None:
        super().__init__()
        self.workspace = workspace
        self.session_id = session_id
        self.harness = harness
        self.label = label
        self.repaint = repaint
        self.read_native = read_native
        self.events: list[HistoryEvent] = []
        self.older: int | None = None
        self.task: asyncio.Task[None] | None = None
        self.ready = False
        self.error = ""
        # Unlike live chat, the snapshot keeps older entries the reader explicitly loaded.
        self.transcript = Transcript(max_entries=1_000_000, clock=lambda: 0.0)
        self.view = TranscriptView(self.transcript, theme=self.theme, back_badge=False)
        self.load()

    @property
    def children(self) -> tuple[Widget, ...]:
        return (self.view,)

    def load(self) -> None:
        if self.task is None and (not self.ready or self.older is not None):
            self.error = ""
            self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            if self.read_native is not None:
                messages = await self.read_native()
                _native(self.transcript, messages)
                self.transcript.finish_running_rows("Result not recorded in this snapshot")
            else:
                batch = await daemon_history_page(self.workspace, self.session_id, self.harness, before=self.older)
                expanded = {
                    entry.call_id
                    for entry in self.transcript.entries
                    if isinstance(entry, ToolEntry) and entry.expanded
                }
                self.events[:0] = batch.events
                self.older = batch.older
                self.view.clear_selection()
                self.transcript.clear()
                _external(self.transcript, self.events, has_older=self.older is not None)
                for entry in self.transcript.entries:
                    if isinstance(entry, ToolEntry) and entry.call_id in expanded:
                        self.transcript.toggle(entry.id)
            if not self.ready:
                self.view.scroll_end()
            else:
                # An explicit request for an older page starts at its first newly loaded row.
                self.view.scroll_to(0)
            self.ready = True
        except Exception as error:  # noqa: BLE001 - report failures in the viewer
            self.error = str(error)
        finally:
            self.task = None
            self.repaint()

    def on_unmount(self) -> None:
        self.close()

    def close(self) -> None:
        if self.task is not None:
            self.task.cancel()

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        self.view.layout(Rect(rect.x, rect.y + 3, rect.width, max(0, rect.height - 4)))

    def render(self, canvas: Canvas) -> None:
        rect = self.rect
        if rect.empty:
            return
        theme = self.theme
        normal = Style(foreground=theme.text, background=theme.surface)
        muted = Style(foreground=theme.muted, background=theme.surface)
        canvas.fill(rect.x, rect.y, rect.width, rect.height, normal)
        x, width = rect.x + 2, max(0, rect.width - 4)
        title = "ZettCode history" if self.read_native is not None else "External history"
        canvas.draw_text(x, rect.y, f"{title} · {self.label}", normal, max_width=width)
        if self.error:
            status = f"r retry · {self.error}"
        elif self.task is not None:
            status = "Loading history…"
        elif not self.transcript.entries:
            status = "No recorded turns"
        elif self.older is not None:
            status = "Snapshot · Scroll up at the top to load older events"
        else:
            status = "Read-only snapshot"
        canvas.draw_text(x, rect.y + 1, status, muted, max_width=width)
        self.view.render(canvas)
        canvas.draw_text(
            x, rect.bottom - 1, f"esc back {SEPARATOR} scroll {SEPARATOR} click to fold", muted, max_width=width
        )
