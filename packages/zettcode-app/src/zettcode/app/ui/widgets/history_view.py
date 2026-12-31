"""Read-only Hub history, projected into the same transcript as live chat."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from zettcode.app.agent.conversation.external_replay import replay_external
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.widgets.transcript import MESSAGE_JUMP_HINT, MESSAGE_JUMP_KEYS, TranscriptView
from zettcode.plugin_api.commands import HistoryViewer
from zettcode.plugin_api.entries import EntryStatus, ToolEntry
from zettcode.sdk.history import NativeHistory
from zettcode.sdk.relay import relayed_of
from zettcode.sdk.types import IncomingMessage
from zettcode.tui import Canvas, Host, MouseAction, MouseEvent, Rect, Style, Widget
from zettcode.tui.render import truncate
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule
from zettcode.wire import HARNESS_ZETTCODE

_HISTORY_FOOTER: tuple[tuple[KeyHint, ...], ...] = (
    (("Esc", "back"), ("", MESSAGE_JUMP_HINT), ("Drag/Ctrl+C", "copy"), ("Click", "fold")),
    (("Esc", "back"), ("Drag/Ctrl+C", "copy"), ("Click", "fold")),
    (("Esc", "back"), ("Ctrl+C", "copy")),
    (("Esc", "back"),),
)

if TYPE_CHECKING:
    from zettcode.sdk.external_history import HistoryEvent
    from zettcode.sdk.history import HistoryRead
    from zettcode.sdk.types import Message


def _native(transcript: Transcript, messages: Sequence[Message]) -> None:
    from zettcode.app.agent.conversation.replay import legacy_im_relay

    for message in messages:
        pictures = tuple((picture.data, picture.media_type) for picture in message.pictures if picture.data)[:4]
        text = message.text + ("\n[Image attachments]" if message.images and not pictures else "")
        if message.role == "user":
            relay = message.relay
            if relay is None:
                legacy = legacy_im_relay(text)
                if legacy is not None:
                    transcript.relayed_message(legacy, images=pictures)
                else:
                    transcript.user_message(text, images=pictures)
            else:
                transcript.relayed_message(
                    relayed_of(
                        IncomingMessage(
                            relay.sender_id,
                            relay.sender,
                            text,
                            relay.via,
                            relay.hops,
                            group=relay.group,
                        )
                    ),
                    images=pictures,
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
            transcript.restore_compaction(text)


class HistoryView(HistoryViewer):
    """Read a snapshot into an isolated transcript; external pages load on demand."""

    def __init__(
        self,
        harness: str,
        label: str,
        repaint: Callable[[], None],
        read_history: Callable[[int | None], Awaitable[HistoryRead]],
    ) -> None:
        super().__init__()
        self.harness = harness
        self.label = label
        self.repaint = repaint
        self.read_history = read_history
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

    @property
    def focus_target(self) -> Widget:
        return self.view

    def handle_history_event(self, event: object, key: str | None, host: Host | None) -> bool:
        """Handle older-page loading and transcript navigation/copy keys."""
        wheel_up = (
            isinstance(event, MouseEvent)
            and event.action is MouseAction.SCROLL_UP
            and self.view.rect.contains(event.x, event.y)
        )
        if (key in ("up", "page_up") or wheel_up) and self.view.top == 0 and self.older is not None:
            self.load()
            return True
        return self.transcript_key(key, host)

    def transcript_key(self, key: str | None, host: Host | None) -> bool:
        """The snapshot walks and copies like chat without invoking live shell actions."""
        if key == "ctrl_c":
            if host is not None:
                self.view.copy_selection(host)
            return True
        if key is not None and (direction := MESSAGE_JUMP_KEYS.get(key)) is not None:
            self.view.jump_to_message(direction)
            return True
        return False

    def load(self) -> None:
        if self.task is None and (not self.ready or self.older is not None):
            self.error = ""
            self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            batch = await self.read_history(self.older)
            if isinstance(batch, NativeHistory):
                self.transcript.clear()
                _native(self.transcript, batch.messages)
                self.transcript.finish_running_rows("Result not recorded in this snapshot")
            else:
                expanded = {
                    entry.call_id
                    for entry in self.transcript.entries
                    if isinstance(entry, ToolEntry) and entry.expanded
                }
                self.events[:0] = batch.events
                self.older = batch.older
                self.view.clear_selection()
                self.transcript.clear()
                replay_external(self.transcript, self.events, harness=self.harness, has_older=self.older is not None)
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
        title = "ZettCode history" if self.harness == HARNESS_ZETTCODE else "External history"
        canvas.draw_text(
            x,
            rect.y,
            truncate(f"{title} \u00b7 {self.label}", width),
            Style(foreground=theme.text, background=theme.surface, bold=True),
            max_width=width,
        )
        if self.error:
            status = f"r retry \u00b7 {self.error}"
            status_style = Style(foreground=theme.error, background=theme.surface, bold=True)
        elif self.task is not None:
            status = "Loading history\u2026"
            status_style = muted
        elif not self.transcript.entries:
            status = "No recorded turns"
            status_style = muted
        elif self.older is not None:
            status = "Snapshot \u00b7 Scroll up at the top to load older events"
            status_style = muted
        else:
            status = "Read-only snapshot"
            status_style = muted
        canvas.draw_text(x, rect.y + 1, truncate(status, width), status_style, max_width=width)
        if rect.height >= 4:
            draw_rule(canvas, theme, x, rect.y + 2, width, background=theme.surface)
        self.view.render(canvas)
        draw_key_footer(canvas, theme, x, rect.bottom - 1, width, _HISTORY_FOOTER, background=theme.surface)
