"""Pending local notes and live choices, with a read-only history of approvals."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from zettcode.broker.choices import HARNESS_APPROVAL_OPTIONS, Choice, ChoiceAnswer
from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.presenters.text import terminal_safe
from zettcode.sdk.daemons import list_daemons
from zettcode.tui import (
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    MouseAction,
    MouseEvent,
    Rect,
    Screen,
    Span,
    Style,
    Theme,
)
from zettcode.tui.render import truncate, wrap_words

from ..operator_inbox import APPROVAL_HISTORY_LIMIT, ApprovalReceipt, InboxItem
from .shell import PAGE_SCREEN, TOAST_SCREEN, ShellState
from .widgets.chrome import DetailPage, KeyHint, TabHitbox, TabItem, draw_key_footer, draw_rule, draw_tab_bar
from .widgets.document_page import DocumentPage
from .widgets.harness_approval_page import HarnessApprovalPage, painted_over
from .widgets.live_question_page import LiveQuestionPage

if TYPE_CHECKING:
    from collections.abc import Callable

    from zettcode.broker.client import BrokerClient
    from zettcode.broker.protocol import PeerInfo
    from zettcode.sdk.types import DaemonInfo

    from ..operator_inbox import InboxStore


def _source_fields(session_id: str, peer: PeerInfo | None, daemon: DaemonInfo | None) -> tuple[str, ...]:
    fields = [f"Session: {peer.handle} ({session_id})" if peer and peer.handle else f"Session: {session_id}"]
    if peer is not None:
        if title := peer.title or (daemon.title if daemon else None):
            fields.append(f"Title: {title}")
        if daemon and daemon.model:
            fields.append(f"Model: {daemon.model}")
        if peer.harness:
            fields.append(f"Harness: {peer.harness}")
    return tuple(fields)


def _one_line(text: str) -> str:
    return terminal_safe(text).replace("\n", "�")


def _decision(receipt: ApprovalReceipt) -> str:
    if not receipt.allowed:
        return "Denied"
    return "Full access" if receipt.full_access else "Allowed once"


def _choice_row(item: Choice, source_text: str) -> ListItem:
    title = _one_line(item.title)
    if item.approval:
        glyph, kind = "\u25cf", "Tool approval"

        def parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
            return ((f"{glyph} ", theme.warning), (kind, theme.warning), (" \u00b7 ", theme.muted), (title, None))
    else:
        glyph, kind = "\u25c6", "Live choice"

        def parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
            return (
                (f"{glyph} ", theme.accent_bright),
                (kind, theme.accent_bright),
                (" \u00b7 ", theme.muted),
                (title, None),
            )

    return ListItem(item, f"{glyph} {kind} \u00b7 {title}", source_text, label_parts=parts)


def _note_row(item: InboxItem) -> ListItem:
    title = _one_line(item.title)
    if item.pending:
        glyph, kind = "\u25cb", "Pending"
        detail = f"{len(item.options)} options" if item.options else "Local note"

        def parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
            return ((f"{glyph} ", theme.accent), (kind, theme.accent), (" \u00b7 ", theme.muted), (title, None))
    else:
        glyph, kind = "\u2713", "Handled"
        detail = (
            f"Selected: {_one_line(item.options[item.selection])}"
            if item.selection is not None and 0 <= item.selection < len(item.options)
            else "Marked handled"
        )

        def parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
            return ((f"{glyph} ", theme.muted), (kind, theme.muted), (" \u00b7 ", theme.muted), (title, None))

    return ListItem(item, f"{glyph} {kind} \u00b7 {title}", detail, label_parts=parts)


def _receipt_row(receipt: ApprovalReceipt) -> ListItem:
    decision = _decision(receipt)
    glyph = "\u2713" if receipt.allowed else "\u2715"
    detail = (
        f"{receipt.decided_at:%Y-%m-%d %H:%M:%S} UTC \u00b7 Session: {_one_line(receipt.session_id)}"
        f" \u00b7 Request: {_one_line(receipt.request_id)}"
    )

    def parts(theme: Theme) -> tuple[tuple[str, str | None], ...]:
        colour = theme.addition if receipt.allowed else theme.error
        return (
            (f"{glyph} ", colour),
            ("Tool approval", theme.subtle),
            (" \u00b7 ", theme.muted),
            (decision, colour),
        )

    return ListItem(receipt, f"{glyph} Tool approval \u00b7 {decision}", detail, label_parts=parts)


class _InboxPage(ListPage):
    _FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
        (("Tab/\u2190\u2192", "switch"), ("\u2191\u2193", "move"), ("Enter", "open"), ("Esc", "back")),
        (("Tab", "switch"), ("Enter", "open"), ("Esc", "back")),
        (("Enter", "open"), ("Esc", "back")),
    )
    _EMPTY_FOOTER_CANDIDATES: tuple[tuple[KeyHint, ...], ...] = (
        (("Tab/\u2190\u2192", "switch"), ("Esc", "back")),
        (("Tab", "switch"), ("Esc", "back")),
        (("Esc", "back"),),
    )

    def __init__(
        self,
        source: Callable[[str], tuple[str, ...]],
        on_select: Callable[[ListItem], None],
        on_cancel: Callable[[], None],
        on_history: Callable[[], None],
    ) -> None:
        super().__init__(
            [],
            title="Operator inbox",
            footer="Tab switch · Enter open · Esc back",
            on_select=on_select,
            on_cancel=on_cancel,
        )
        self.source = source
        self.on_history = on_history
        self.notes: tuple[InboxItem, ...] = ()
        self.receipts: tuple[ApprovalReceipt, ...] = ()
        self.notes_error = ""
        self.history_status = ""
        self.receipt_warning = ""
        self.history_active = False
        self._history_loaded = False
        self._choices: tuple[Choice, ...] = ()
        self._status = ""
        self._status_line = ""
        self._tab_hitboxes: list[TabHitbox] = []
        self._tab_row = -1
        self._saved_selection: dict[bool, int] = {}

    def _banner_message(self) -> str:
        messages = tuple(
            filter(
                None,
                (
                    self._status if not self.history_active else "",
                    self.notes_error,
                    self.history_status if self.history_active else "",
                ),
            )
        )
        return " \u00b7 ".join(messages)

    def show(self, choices: tuple[Choice, ...], status: str) -> None:
        self._choices = choices
        self._status = status
        if self.history_active:
            rows = [_receipt_row(receipt) for receipt in self.receipts]
        else:
            rows = [
                _choice_row(item, " \u00b7 ".join(map(_one_line, self.source(item.session_id)))) for item in choices
            ]
        rows.extend(_note_row(item) for item in self.notes if item.pending != self.history_active)
        current = self.list.current
        if tuple(rows) != self.list.items:
            self.list.set_items(rows)
            index = next((i for i, row in enumerate(rows) if row.value == current.value), None) if current else None
            if index is not None:
                self.list.select(index, notify=False)
            elif (saved := self._saved_selection.pop(self.history_active, None)) is not None and rows:
                self.list.select(min(saved, len(rows) - 1), notify=False)
        self._status_line = self._banner_message()
        self.title = f"Operator inbox \u00b7 {self.receipt_warning}" if self.receipt_warning else "Operator inbox"
        if not self.rect.empty:
            self.layout(self.rect)
        self.invalidate()

    def _banner_rows(self, room: int) -> tuple[list[str], list[str]]:
        """Wrap warning and status banner strings to ``room`` columns (capped to keep list usable)."""
        if room <= 0:
            return [], []
        warn = wrap_words(self.receipt_warning, room)[:2] if self.receipt_warning else []
        status = wrap_words(self._status_line, room)[:2] if self._status_line else []
        return warn, status

    def layout(self, rect: Rect) -> None:
        Widget_layout = super(ListPage, self).layout
        Widget_layout(rect)
        if rect.empty:
            self.list.layout(Rect(rect.x, rect.y, 0, 0))
            return
        room = max(0, rect.width - 4)
        warn_rows, status_rows = self._banner_rows(room)
        extra = len(warn_rows) + len(status_rows)
        top = rect.y + 3 + extra
        footer_rows = 2 if rect.height >= 6 else 1
        height = max(0, rect.bottom - footer_rows - top)
        self.list.layout(Rect(rect.x + 2, top, room, height))

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            self._tab_hitboxes.clear()
            self._tab_row = -1
            return
        theme = self.theme
        bg = theme.surface_alt
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=bg))
        x = self.rect.x + 2
        room = max(0, self.rect.width - 4)
        pending_count = len(self._choices) + sum(1 for item in self.notes if item.pending)
        handled_count = len(self.receipts) + sum(1 for item in self.notes if not item.pending)
        tabs = (
            TabItem("Pending", pending_count),
            TabItem("History", handled_count if self._history_loaded else None),
        )
        right_spans: list[Span] = []
        if self.history_active and not self.history_status and len(self.receipts) == APPROVAL_HISTORY_LIMIT:
            right_spans.append(
                Span(f"Latest {APPROVAL_HISTORY_LIMIT} approvals", Style(foreground=theme.muted, background=bg))
            )
        total_rows = len(self.list.items)
        if total_rows > self.list.rect.height > 0 and self.list.selected >= 0:
            if right_spans:
                right_spans.append(Span(" \u00b7 ", Style(foreground=theme.muted, background=bg)))
            right_spans.append(
                Span(f"{self.list.selected + 1}/{total_rows}", Style(foreground=theme.muted, background=bg))
            )

        footer_rows = 2 if self.rect.height >= 6 else (1 if self.rect.height >= 4 else 0)
        footer_top = self.rect.bottom - footer_rows

        if self.rect.height >= 2:
            self._tab_row = self.rect.y + 1
            draw_tab_bar(
                canvas,
                theme,
                x,
                self._tab_row,
                room,
                title="Operator inbox",
                short_title="Inbox",
                tabs=tabs,
                active=1 if self.history_active else 0,
                right_spans=right_spans,
                background=bg,
                hitboxes=self._tab_hitboxes,
            )
        else:
            self._tab_hitboxes.clear()
            self._tab_row = -1
        if self.rect.y + 2 < footer_top:
            draw_rule(canvas, theme, x, self.rect.y + 2, room, background=bg)
        banner_y = self.rect.y + 3
        warn_rows, status_rows = self._banner_rows(room)
        for line in warn_rows:
            if banner_y >= footer_top:
                break
            canvas.draw_text(
                x,
                banner_y,
                truncate(line, room),
                Style(foreground=theme.error, background=bg, bold=True),
                max_width=room,
            )
            banner_y += 1
        if status_rows:
            is_error = "Cannot " in self._status_line or "Could not " in self._status_line
            status_colour = theme.error if is_error else theme.subtle
            for line in status_rows:
                if banner_y >= footer_top:
                    break
                canvas.draw_text(
                    x,
                    banner_y,
                    truncate(line, room),
                    Style(foreground=status_colour, background=bg),
                    max_width=room,
                )
                banner_y += 1

        if self.list.items:
            self.list.render(canvas)
        elif self.list.rect.height > 0 and room > 0 and not (self.history_active and self.history_status):
            empty = (
                "No approval receipts or handled notes yet." if self.history_active else "Nothing pending right now."
            )
            canvas.draw_text(
                x,
                self.list.rect.y,
                truncate(empty, room),
                Style(foreground=theme.muted, background=bg),
                max_width=room,
            )

        if self.rect.height >= 6:
            draw_rule(canvas, theme, x, self.rect.bottom - 2, room, background=bg)
        if self.rect.height >= 4:
            footer = self._FOOTER_CANDIDATES if self.list.items else self._EMPTY_FOOTER_CANDIDATES
            draw_key_footer(canvas, theme, x, self.rect.bottom - 1, room, footer, background=bg)

    def _switch_tab(self, history: bool) -> None:
        if history == self.history_active:
            return
        self._saved_selection[self.history_active] = self.list.selected
        self.history_active = history
        if history:
            self.on_history()
        self.show(self._choices, self._status)

    def capture_event(self, event: object, host: Host) -> bool:
        if isinstance(event, KeyEvent) and not (event.alt or event.control or event.meta):
            if event.key in ("tab", "backtab"):
                self._switch_tab(not self.history_active)
                return True
            if event.key == "left":
                self._switch_tab(False)
                return True
            if event.key == "right":
                self._switch_tab(True)
                return True
        elif isinstance(event, MouseEvent) and event.action is MouseAction.DOWN and event.button == 0:
            if event.y == self._tab_row:
                for start, end, index in self._tab_hitboxes:
                    if start <= event.x < end:
                        self._switch_tab(bool(index))
                        return True
        return super().capture_event(event, host)


class _InboxDocument(DocumentPage):
    def __init__(
        self, body: str, title: str, *, plain: bool, on_cancel: Callable[[], None], action: Callable[[], None] | None
    ) -> None:
        self.action = action
        super().__init__(
            terminal_safe(body),
            plain=plain,
            title=title,
            on_cancel=on_cancel,
            action_hint="Enter to choose" if action else "",
        )

    def handle(self, event: object, host: Host) -> bool:
        if self.action is not None and isinstance(event, KeyEvent) and event.key == "enter":
            self.action()
            return True
        return super().handle(event, host)


class OperatorInboxMixin(ShellState):
    """Follow ephemeral choices and read local notes on a worker."""

    def _init_operator_inbox(self, store: InboxStore) -> None:
        self._operator_inbox = store
        self._operator_pending = 0
        self._operator_note_count = 0
        self._operator_inbox_watch: asyncio.Task[None] | None = None
        self._operator_inbox_stopping = False
        self._operator_inbox_write: asyncio.Task[None] | None = None
        self._choice_client: BrokerClient | None = None
        self._choice_send: asyncio.Task[None] | None = None
        self._receipt_read: asyncio.Task[None] | None = None
        self._receipt_writes: set[asyncio.Task[None]] = set()
        self._receipt_warning = ""
        self._choices: tuple[Choice, ...] = ()
        self._choice_review: tuple[Choice, LiveQuestionPage | HarnessApprovalPage] | None = None
        self._choice_daemons: dict[str, DaemonInfo] = {}
        self._choice_status = ""

    def _start_operator_inbox_watch(self) -> None:
        self._operator_inbox_stopping = False
        if self._operator_inbox_watch is None:
            self._operator_inbox_watch = asyncio.create_task(self._watch_operator_inbox())
        if self.app.presenting and self.messenger is not None:
            self._choice_client = self.messenger.client
            self._choice_client.subscribe_choices(self._receive_choices)

    async def _stop_operator_inbox(self) -> None:
        self._operator_inbox_stopping = True
        self._choice_client = None
        self._receive_choices(())
        watches = (self._operator_inbox_watch, self._receipt_read)
        tasks = tuple(watch for watch in watches if watch is not None)
        for watch in tasks:
            watch.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._operator_inbox_watch = self._receipt_read = None
        if (send := self._choice_send) is not None:
            # Let the broker's correlated reply reach the sender briefly before cancelling at shutdown.
            _, unfinished = await asyncio.wait((send,), timeout=0.35)
            for task in unfinished:
                task.cancel()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(send, return_exceptions=True), timeout=0.15)
        writes: list[Any] = []
        if (write := self._operator_inbox_write) is not None:
            writes.append(write)
        if self._receipt_writes:
            writes.extend(self._receipt_writes)
        if writes:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*writes, return_exceptions=True), timeout=0.35)

    def _receive_choices(self, items: tuple[Choice, ...]) -> None:
        self._choices = items if self._choice_client is not None else ()
        self._refresh_operator_pages()

    def _refresh_operator_pages(self) -> None:
        self._show_inbox_count(self._operator_note_count)
        if self._choice_review is not None:
            item, review = self._choice_review
            if item not in self._choices:
                self._choice_review = None
                review.expire()
        self._refresh_inbox_sources()

    def _refresh_inbox_sources(self) -> None:
        for screen in self.app.screens:
            if isinstance(page := screen.widget, _InboxPage):
                page.receipt_warning = self._receipt_warning
                page.show(self._choices, self._choice_status)
        self.app.request_layout()

    def _choice_source(self, session_id: str) -> tuple[str, ...]:
        roster = self._choice_client.roster if self._choice_client is not None else ()
        peer = next((peer for peer in roster if peer.session_id == session_id), None)
        return _source_fields(session_id, peer, self._choice_daemons.get(session_id))

    async def _send_choice(self, client: BrokerClient, item: Choice, answer: ChoiceAnswer) -> None:
        try:
            accepted = await client.answer_choice(item, answer)
        except (OSError, asyncio.TimeoutError):
            self._choice_status = "Could not confirm the live choice."
        else:
            self._choice_status = "Live choice accepted." if accepted else "Choice no longer pending."
            if accepted and item.approval and type(answer) is int and answer in (0, 1, 2):
                # Only this answering connection receives the correlated acceptance. A choice_close by
                # itself could be a withdrawal, disconnect, or someone else's answer.
                receipt = ApprovalReceipt(
                    item.session_id,
                    item.id,
                    datetime.now(timezone.utc),
                    answer in (1, 2),
                    full_access=answer == 2,
                )
                write = asyncio.create_task(self._save_approval_receipt(receipt))
                self._receipt_writes.add(write)
                write.add_done_callback(self._receipt_writes.discard)
        finally:
            self._choice_send = None
            self._refresh_operator_pages()

    async def _save_approval_receipt(self, receipt: ApprovalReceipt) -> None:
        # Neither dispatching the next choice nor applying this decision waits for SQLite.
        try:
            await asyncio.to_thread(self._operator_inbox.record_approval, receipt)
        except (OSError, sqlite3.Error):
            self._receipt_warning = "An approval receipt could not be saved."
            self._refresh_inbox_sources()
        # The History tab reads committed receipts, including writes by other terminals.

    async def _watch_operator_inbox(self) -> None:
        while not getattr(self, "_operator_inbox_stopping", False):
            pages = tuple(s.widget for s in self.app.screens if isinstance(s.widget, _InboxPage))
            if pages:
                self._refresh_approval_history()
                await self._read_inbox_notes(pages)
                await self._read_inbox_sources()
                self._refresh_inbox_sources()
            else:
                try:
                    pending = await self._poll_pending_count()
                except (OSError, sqlite3.Error, asyncio.TimeoutError):
                    pass  # Report read errors on the inbox page, not in the conversation.
                else:
                    if pending is not None:
                        self._show_inbox_count(pending)
            if getattr(self, "_operator_inbox_stopping", False):
                break
            await asyncio.sleep(2)

    async def _poll_pending_count(self) -> int | None:
        """Read pending inbox count on a single-flight daemon thread so exit never stalls on SQLite locks."""
        if getattr(self, "_pending_poll_inflight", False):
            return None
        import threading

        self._pending_poll_inflight = True
        loop = asyncio.get_running_loop()
        future: asyncio.Future[int] = loop.create_future()

        def _set_pending(value: int) -> None:
            self._pending_poll_inflight = False
            if not future.done():
                future.set_result(value)

        def _set_error(err: BaseException) -> None:
            self._pending_poll_inflight = False
            if not future.done():
                future.set_exception(err)

        def _worker() -> None:
            try:
                count = self._operator_inbox.pending_count()
            except BaseException as err:  # noqa: BLE001
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_error, err)
                return
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_set_pending, count)

        def _on_timeout() -> None:
            if not future.done():
                future.set_exception(asyncio.TimeoutError())

        threading.Thread(target=_worker, name="zettcode-inbox-poll", daemon=True).start()
        timer = loop.call_later(2.0, _on_timeout)
        try:
            return await future
        finally:
            timer.cancel()
            if not future.done():
                future.cancel()

    async def _read_inbox_notes(self, pages: tuple[_InboxPage, ...]) -> None:
        try:
            notes = await asyncio.to_thread(self._operator_inbox.items)
        except (OSError, sqlite3.Error, ValueError):
            for page in pages:
                page.notes_error = "Cannot read local notes."
        else:
            self._show_inbox_count(sum(item.pending for item in notes))
            for page in pages:
                page.notes = notes
                page.notes_error = ""

    def _history_pages(self) -> tuple[_InboxPage, ...]:
        return tuple(
            page for screen in self.app.screens if isinstance(page := screen.widget, _InboxPage) and page.history_active
        )

    def _refresh_approval_history(self) -> None:
        if self._receipt_read is None and self._history_pages():
            self._receipt_read = asyncio.create_task(self._read_approval_history())

    async def _read_approval_history(self) -> None:
        try:
            receipts = await asyncio.to_thread(self._operator_inbox.approval_receipts)
        except (OSError, sqlite3.Error, ValueError):
            for page in self._history_pages():
                page.history_status = "Cannot read approval history."
        else:
            for page in self._history_pages():
                page.receipts = receipts
                page.history_status = ""
                page._history_loaded = True
        finally:
            self._receipt_read = None
        self._refresh_inbox_sources()

    async def _read_inbox_sources(self) -> None:
        if self._choice_client is None:
            return
        # The roster identifies the live source but does not carry model names.
        # Use existing local daemon records to enrich matching roster entries only.
        try:
            daemons = await asyncio.to_thread(list_daemons)
        except OSError:
            daemons = []
        self._choice_daemons = {daemon.session_id: daemon for daemon in daemons if daemon.status in ("idle", "working")}

    def _show_inbox_count(self, pending: int) -> None:
        self._operator_note_count = pending
        total = pending + len(self._choices)
        if total != self._operator_pending:
            self._operator_pending = total
            self.app.invalidate()

    async def operator_inbox_page(self) -> ListPage:
        """Open the two inbox tabs without matching notes or history to live choices."""

        def open_item(row: ListItem) -> None:
            item = row.value
            if isinstance(item, InboxItem):
                self._open_inbox_item(item, page)
            elif isinstance(item, Choice):
                self._open_live_choice(item)
            elif isinstance(item, ApprovalReceipt):
                detail = DetailPage(
                    (
                        (
                            "Approval receipt",
                            (
                                ("Decision", _decision(item)),
                                ("Time", f"{item.decided_at:%Y-%m-%d %H:%M:%S} UTC"),
                                ("Session", _one_line(item.session_id)),
                                ("Request", _one_line(item.request_id)),
                            ),
                        ),
                    ),
                    title="Tool approval receipt",
                    on_cancel=self.close_page,
                )
                self.app.push_screen(Screen(detail, name=PAGE_SCREEN, modal=True))

        def open_history() -> None:
            page.history_status = "Loading approval history…"
            self._refresh_approval_history()

        page = _InboxPage(self._choice_source, open_item, self.close_page, open_history)
        await self._read_inbox_notes((page,))
        await self._read_inbox_sources()
        page.receipt_warning = self._receipt_warning
        page.show(self._choices, self._choice_status)
        return page

    def _open_live_choice(self, item: Choice) -> None:
        client = self._choice_client
        if client is None or not self.app.presenting or item not in self._choices:
            return

        tui = self.app

        def owns_screen() -> bool:
            """Return whether this review is the layer a cancel would close.

            A toast is paint-only and sits above the review without taking input,
            so the top *interactive* layer is what a cancel belongs to; the
            physical top is the toast's, which is nobody's to close.
            """
            if self.app is not tui:
                return False
            return next((layer for layer in reversed(tui.screens) if layer.interactive), None) is screen

        def is_reviewing() -> bool:
            if self.app is not tui:
                return False
            if item.approval:
                return tui.screens.top is screen
            return next(layer for layer in reversed(tui.screens) if layer.name != TOAST_SCREEN) is screen

        def back() -> None:
            # Backing out sends nothing, so a paint-only layer above must not hold
            # it: Esc, and Ctrl-C through the panel's interrupt, still close the
            # review. Answering keeps the stricter `is_reviewing`.
            if owns_screen():
                self._choice_review = None
                self.close_page()

        def submit(answer: ChoiceAnswer) -> None:
            if (
                tui.presenting
                and self._choice_client is client
                and is_reviewing()
                and item in self._choices
                and self._choice_send is None
            ):
                self._choice_send = asyncio.create_task(self._send_choice(client, item, answer))
                back()

        source = self._choice_source(item.session_id)
        review: LiveQuestionPage | HarnessApprovalPage
        if item.approval:
            capability = (
                ApprovalCapability.FULL if item.options == HARNESS_APPROVAL_OPTIONS else ApprovalCapability.ONCE
            )

            def decide(decision: ApprovalDecision) -> None:
                if item not in self._choices:
                    back()
                elif decision is ApprovalDecision.DENY:
                    submit(0)
                elif decision is ApprovalDecision.ALLOW_ONCE:
                    submit(1)
                elif decision is ApprovalDecision.FULL and capability is ApprovalCapability.FULL:
                    submit(2)

            review = HarnessApprovalPage(
                "Tool approval",
                ApprovalRequest(item.session_id, item.id, item.title, item.body),
                capability,
                on_answer=decide,
                deny_on_unmount=False,
                source_fields=source,
                on_back=back,
                formatted_details=True,
                # A toast lets keys through to what it covers, and this review
                # already refuses an answer from below the top of the stack.
                occluded=lambda: painted_over(tui.screens, screen, review.rect),
            )
        else:
            options = tuple(map(_one_line, item.options))
            # Long labels may be shortened in the picker; leave their full text in the scrollable prompt.
            prompt = [_one_line(item.title), *map(_one_line, source), terminal_safe(item.body)]
            if options:
                prompt.extend(("", "Options:", *(f"{i}. {label}" for i, label in enumerate(options, 1))))
            review = LiveQuestionPage(
                "\n".join(prompt),
                options,
                on_option=submit,
                on_answer=submit if item.allow_text else None,
                on_cancel=back,
                on_multiple=submit if item.multiple else None,
            )
        # Both reviews are anchored to the bottom, so the list behind them stays
        # readable while one of them is answered.
        screen = Screen(review.panel(), name=PAGE_SCREEN, modal=True)
        self._choice_review = item, review
        tui.push_screen(screen)

    def _open_inbox_item(self, item: InboxItem, inbox: _InboxPage) -> None:
        def choose() -> None:
            def commit(row: ListItem) -> None:
                choice = row.value
                if self._operator_inbox_write is None and (choice is None or isinstance(choice, int)):
                    picker.subtitle = "Saving…"
                    self._operator_inbox_write = asyncio.create_task(
                        self._record_inbox_choice(item, choice, inbox, detail, picker)
                    )

            picker = ListPage(
                [ListItem(index, terminal_safe(label)) for index, label in enumerate(item.options)]
                or [ListItem(None, "Mark handled")],
                title="Operator inbox · Record a choice" if item.options else "Operator inbox · Mark handled",
                subtitle="Records a note only · does not run or authorize anything.",
                footer="Enter record · Esc back",
                on_select=commit,
                on_cancel=self.close_page,
            )
            self.app.push_screen(Screen(picker, name=PAGE_SCREEN, modal=True))

        title = f"Inbox · {terminal_safe(item.title)}"
        body = item.body
        if not item.pending:
            status = "Handled" if item.selection is None else f"Selected: {terminal_safe(item.options[item.selection])}"
            title = f"Inbox · {status} · {terminal_safe(item.title)}"
        elif item.options:
            choices_block = "\n".join(f"{index}. {opt}" for index, opt in enumerate(item.options, 1))
            body = f"{body}\n\nOptions:\n{choices_block}" if body else f"Options:\n{choices_block}"
        detail = _InboxDocument(
            body,
            title,
            plain=not item.markdown,
            on_cancel=self.close_page,
            action=choose if item.pending else None,
        )
        self.app.push_screen(Screen(detail, name=PAGE_SCREEN, modal=True))

    async def _record_inbox_choice(
        self, item: InboxItem, choice: int | None, inbox: _InboxPage, detail: DocumentPage, picker: ListPage
    ) -> None:
        try:
            changed = await asyncio.to_thread(self._operator_inbox.handle, item.id, choice)
            items = await asyncio.to_thread(self._operator_inbox.items)
        except (OSError, sqlite3.Error, ValueError) as error:
            picker.subtitle = f"Could not refresh the inbox: {terminal_safe(str(error))}"
        else:
            inbox.notes = items
            self._show_inbox_count(sum(row.pending for row in items))
            status = "Recorded in the inbox." if changed else "That item was already handled."
            inbox.show(self._choices, status)
            if self.app.screens.top.widget is picker:
                self.close_page()
                if self.app.screens.top.widget is detail:
                    self.close_page()
        finally:
            self._operator_inbox_write = None
            self.app.invalidate()
