"""Local notes and a separate in-memory view of broker choices."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING

from zettcode.broker.choices import MAX_ANSWER_LENGTH, Choice, ChoiceAnswer, valid_answer_text
from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
from zettcode.presenters.text import terminal_safe
from zettcode.sdk.daemons import list_daemons
from zettcode.tui import Host, KeyEvent, ListItem, ListPage, Screen

from ..operator_inbox import InboxItem
from .shell import PAGE_SCREEN, ShellState
from .widgets.document_page import DocumentPage
from .widgets.harness_approval_page import HarnessApprovalPage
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


class _InboxPage(ListPage):
    notes: tuple[InboxItem, ...] = ()

    def show(self, items: tuple[Choice, ...], status: str, source: Callable[[str], tuple[str, ...]]) -> None:
        rows = [
            ListItem(
                item,
                f"{'Tool approval' if item.approval else 'Live choice'} · {terminal_safe(item.title)}",
                " · ".join(map(_one_line, source(item.session_id))),
            )
            for item in items
        ]
        rows.extend(
            ListItem(item, f"{'Pending' if item.pending else 'Handled'} · {terminal_safe(item.title)}")
            for item in self.notes
        )
        current = self.list.current
        if tuple(rows) != self.list.items:
            self.list.set_items(rows)
            if current is not None:
                index = next((i for i, row in enumerate(rows) if row.value == current.value), None)
                if index is not None:
                    self.list.select(index, notify=False)
        self.subtitle = status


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
        self._operator_inbox_write: asyncio.Task[None] | None = None
        self._choice_client: BrokerClient | None = None
        self._choice_send: asyncio.Task[None] | None = None
        self._choices: tuple[Choice, ...] = ()
        self._choice_review: tuple[Choice, LiveQuestionPage | HarnessApprovalPage] | None = None
        self._choice_daemons: dict[str, DaemonInfo] = {}
        self._choice_status = ""

    def _start_operator_inbox_watch(self) -> None:
        if self._operator_inbox_watch is None:
            self._operator_inbox_watch = asyncio.create_task(self._watch_operator_inbox())
        if self.app.presenting and self.messenger is not None:
            self._choice_client = self.messenger.client
            self._choice_client.subscribe_choices(self._receive_choices)

    async def _stop_operator_inbox(self) -> None:
        self._choice_client = None
        self._receive_choices(())
        for watch in (self._choice_send, self._operator_inbox_watch):
            if watch is not None:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
        self._operator_inbox_watch = None
        if (write := self._operator_inbox_write) is not None:
            await write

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
                page.show(self._choices, self._choice_status or self._notes_status(page.notes), self._choice_source)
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
            self._choice_status = "Live choice recorded." if accepted else "Choice no longer pending."
        finally:
            self._choice_send = None
            self._refresh_operator_pages()

    async def _watch_operator_inbox(self) -> None:
        while True:
            pages = tuple(s.widget for s in self.app.screens if isinstance(s.widget, _InboxPage))
            notes_changed = False
            try:
                if pages:
                    # This read also supplies the count; never poll both queries in one tick.
                    notes = await asyncio.to_thread(self._operator_inbox.items)
                    pending = sum(note.pending for note in notes)
                    for page in pages:
                        if page.notes != notes:
                            page.notes = notes
                            notes_changed = True
                else:
                    pending = await asyncio.to_thread(self._operator_inbox.pending_count)
            except (OSError, sqlite3.Error):
                pass  # Opening /inbox reports the error; do not interrupt the conversation periodically.
            else:
                self._show_inbox_count(pending)
            if self._choice_client is not None and pages:
                await self._read_inbox_sources()
            if notes_changed or (self._choice_client is not None and pages):
                self._refresh_inbox_sources()
            await asyncio.sleep(2)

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

    @staticmethod
    def _notes_status(items: tuple[InboxItem, ...]) -> str:
        return "Local notes and choices never grant permissions" if items else "No local notes posted yet."

    async def operator_inbox_page(self) -> ListPage:
        """Open local notes alongside live choices, without matching across the two sources."""
        status = ""
        try:
            items = await asyncio.to_thread(self._operator_inbox.items)
        except (OSError, sqlite3.Error) as error:
            if self._choice_client is None:
                raise ValueError(f"Cannot read the inbox: {error}") from error
            items = ()  # A broken notes database must not suppress live choices.
            status = "Cannot read local notes."
        else:
            self._show_inbox_count(sum(item.pending for item in items))

        await self._read_inbox_sources()

        def open_item(row: ListItem) -> None:
            item = row.value
            if isinstance(item, InboxItem):
                self._open_inbox_item(item, page)
            elif isinstance(item, Choice):
                self._open_live_choice(item)

        page = _InboxPage(
            [],
            title="Operator inbox",
            footer="Enter read · Esc back",
            on_select=open_item,
            on_cancel=self.close_page,
        )
        page.notes = items
        page.show(self._choices, status or self._choice_status or self._notes_status(items), self._choice_source)
        return page

    def _open_live_choice(self, item: Choice) -> None:
        client = self._choice_client
        if client is None or not self.app.presenting or item not in self._choices:
            return

        def back() -> None:
            if self.app.screens.top.widget is review:
                self._choice_review = None
                self.close_page()

        def submit(answer: ChoiceAnswer) -> None:
            if (
                self.app.presenting
                and self._choice_client is client
                and self.app.screens.top.widget is review
                and item in self._choices
                and self._choice_send is None
            ):
                self._choice_send = asyncio.create_task(self._send_choice(client, item, answer))
                back()

        source = self._choice_source(item.session_id)
        review: LiveQuestionPage | HarnessApprovalPage
        if item.approval:

            def decide(decision: ApprovalDecision) -> None:
                if item not in self._choices:
                    back()
                elif decision in (ApprovalDecision.DENY, ApprovalDecision.ALLOW_ONCE):
                    submit(int(decision is ApprovalDecision.ALLOW_ONCE))

            review = HarnessApprovalPage(
                "Tool approval",
                ApprovalRequest(item.session_id, item.id, item.title, item.body),
                ApprovalCapability.ONCE,
                on_answer=decide,
                deny_on_unmount=False,
                source_fields=source,
                on_back=back,
            )
        else:

            def submit_text(text: str) -> None:
                if valid_answer_text(text):
                    submit(text)
                else:
                    question.notice = f"Enter 1–{MAX_ANSWER_LENGTH} characters of nonblank text (no control codes)."
                    self.app.invalidate()

            options = tuple(map(_one_line, item.options))
            # Long labels may be shortened in the picker; leave their full text in the scrollable prompt.
            prompt = [_one_line(item.title), _one_line(source[0]), terminal_safe(item.body), ""]
            prompt.extend(map(_one_line, source[1:]))
            if options:
                prompt.extend(("", "Options:", *(f"{i}. {label}" for i, label in enumerate(options, 1))))
            question = LiveQuestionPage(
                "\n".join(prompt),
                options,
                on_option=submit,
                on_answer=submit_text if item.allow_text else None,
                on_cancel=back,
                on_multiple=submit if item.multiple else None,
            )
            review = question
        self._choice_review = item, review
        self.app.push_screen(Screen(review, name=PAGE_SCREEN, modal=True))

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
        if not item.pending:
            status = "Handled" if item.selection is None else f"Selected: {terminal_safe(item.options[item.selection])}"
            title = f"Inbox · {status} · {terminal_safe(item.title)}"
        detail = _InboxDocument(
            item.body,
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
            inbox.show(self._choices, status, self._choice_source)
            if self.app.screens.top.widget is picker:
                self.close_page()
                if self.app.screens.top.widget is detail:
                    self.close_page()
        finally:
            self._operator_inbox_write = None
            self.app.invalidate()
