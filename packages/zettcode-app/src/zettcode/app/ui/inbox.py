"""Unified ``Needs you`` coordinator, right-sidebar panel provider, and inline review/history actions."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import datetime, timezone
from time import time
from typing import TYPE_CHECKING, Any, Literal, cast

from zettcode.broker.choices import HARNESS_APPROVAL_OPTIONS, SHELL_APPROVAL_OPTIONS, Choice, ChoiceAnswer
from zettcode.harness import ApprovalCapability, ApprovalDecision
from zettcode.plugin_api.right_panel import RightPanelContext, RightPanelProvider
from zettcode.presenters.text import terminal_safe
from zettcode.sdk.daemons import list_daemons
from zettcode.session_mode import MODE_BOT
from zettcode.tui import Screen, Widget

from ..operator_inbox import (
    APPROVAL_HISTORY_LIMIT,
    ApprovalReceipt,
    InboxItem,
    ReplyHistoryEntry,
    ReplyKind,
)
from .notices import _format_approval_decision, _format_external_question_answers
from .shell import PAGE_SCREEN, ShellState
from .widgets.harness_approval_page import painted_over
from .widgets.needs_you_panel import (
    HistoryRecord,
    InlineSubmission,
    NeedsYouItem,
    NeedsYouSnapshot,
    NeedsYouSummary,
    NeedsYouWidget,
    QuestionStep,
)

if TYPE_CHECKING:
    from zettcode.broker.client import BrokerClient
    from zettcode.broker.protocol import PeerInfo
    from zettcode.sdk.types import DaemonInfo

    from ..agent.session_driver import PendingApproval, PendingQuestion
    from ..agent.workbench import TuiSessionState
    from ..operator_inbox import InboxStore
    from .widgets.right_sidebar import RightSidebarContainer

NEEDS_YOU_PANEL_NAME = "needs-you"


def _source_fields(session_id: str, peer: PeerInfo | None, daemon: DaemonInfo | None) -> tuple[str, ...]:
    fields = [
        f"Session: {_one_line(peer.handle)} ({_one_line(session_id)})"
        if peer and peer.handle
        else f"Session: {_one_line(session_id)}"
    ]
    if peer is not None:
        if title := peer.title or (daemon.title if daemon else None):
            fields.append(f"Title: {_one_line(title)}")
        if daemon and daemon.model:
            fields.append(f"Model: {_one_line(daemon.model)}")
        if peer.harness:
            fields.append(f"Harness: {_one_line(peer.harness)}")
    return tuple(fields)


def _one_line(text: str) -> str:
    return terminal_safe(text).replace("\n", "\ufffd")


def _decision(receipt: ApprovalReceipt) -> str:
    if not receipt.allowed:
        return "Denied"
    return "Full access" if receipt.full_access else "Allowed once"


def _format_choice_answer(item: Choice, answer: ChoiceAnswer) -> tuple[str, str]:
    """Return ``(answer_text, outcome)`` for one accepted broker choice answer."""
    if item.approval and type(answer) is int:
        if answer == 0:
            return "Denied", "denied"
        if item.options == SHELL_APPROVAL_OPTIONS:
            if answer == 2:
                return "Sandbox (safe)", "allowed_safe"
            if answer == 3:
                return "Full access", "full_access"
            return "Allowed once", "allowed"
        if answer == 2 and item.options == HARNESS_APPROVAL_OPTIONS:
            return "Full access", "full_access"
        return "Allowed once", "allowed"
    if isinstance(answer, int):
        label = item.options[answer] if 0 <= answer < len(item.options) else f"Option #{answer + 1}"
        return _one_line(label), "answered"
    if isinstance(answer, str):
        return terminal_safe(answer).strip() or "(empty reply)", "answered"
    if isinstance(answer, (list, tuple)):
        labels: list[str] = []
        for idx in answer:
            if isinstance(idx, int) and 0 <= idx < len(item.options):
                labels.append(_one_line(item.options[idx]))
            else:
                labels.append(str(idx))
        return ", ".join(labels) if labels else "(no selection)", "answered"
    return str(answer), "answered"


class NeedsYouRightPanelProvider(RightPanelProvider):
    """Built-in right-sidebar panel showing pending Needs you decisions and replied history."""

    name = NEEDS_YOU_PANEL_NAME
    title = "Needs you"
    modes = ()
    auto_open = False
    priority = 50

    def __init__(self, shell: OperatorInboxMixin) -> None:
        self._shell = shell

    def matches(self, context: RightPanelContext) -> bool:
        del context
        return getattr(self._shell, "_right_panel_pinned_name", None) == self.name

    def build(self, context: RightPanelContext) -> Widget:
        del context
        return self._shell._build_needs_you_widget(modal=False)

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        del context
        widget.invalidate()

    def on_unmount(self, widget: Widget) -> None:
        self._shell._on_needs_you_widget_unmounted(widget)


class OperatorInboxMixin(ShellState):
    """Unify pending approvals, questions, live choices, local notes, and replied history."""

    if TYPE_CHECKING:
        _right_panel_pinned_name: str | None
        _right_panel_user_override: bool | None
        _right_panel_failed_key: tuple[str, str, str, str | None] | None
        _right_panel_container: RightSidebarContainer | None
        _right_panel_provider: RightPanelProvider | None
        _worker_pool: Any

        def _close_right_panel(self) -> None: ...
        def _right_panel_shown_now(self) -> bool: ...
        def _sync_right_panel(self, *, reset_override: bool = False) -> None: ...
        def _present_pending_approval(self, pending: Any) -> None: ...
        def _present_pending_question(self, pending: Any) -> None: ...
        async def _workbench_patch_worker_settings(
            self,
            session: TuiSessionState,
            *,
            model: str | None = None,
            effort: str | None = None,
            permission: str | None = None,
            previous_model: str | None = None,
            previous_effort: str | None = None,
            previous_driver_model: str | None = None,
            previous_driver_effort: str | None = None,
        ) -> bool: ...
        @staticmethod
        def _min_sidebar_terminal_width() -> int: ...

    def _init_operator_inbox(self, store: InboxStore) -> None:
        self._operator_inbox = store
        self._operator_pending = 0
        self._operator_note_count = 0
        self._operator_notes: tuple[InboxItem, ...] = ()
        self._operator_notes_error = ""
        self._approval_receipts: tuple[ApprovalReceipt, ...] = ()
        self._receipts_has_more = False
        self._reply_history: tuple[ReplyHistoryEntry, ...] = ()
        self._pending_reply_writes: dict[str, ReplyHistoryEntry] = {}
        self._history_loaded = False
        self._history_loading = False
        self._history_error = ""
        self._operator_inbox_watch: asyncio.Task[None] | None = None
        self._operator_inbox_stopping = False
        self._operator_inbox_write: asyncio.Task[None] | None = None
        self._choice_client: BrokerClient | None = None
        self._choice_send: asyncio.Task[None] | None = None
        self._driver_approval_inflight: set[str] = set()
        self._receipt_read: asyncio.Task[None] | None = None
        self._receipt_writes: set[asyncio.Task[None]] = set()
        self._receipt_warning = ""
        self._choices: tuple[Choice, ...] = ()
        self._choice_seen_at: dict[tuple[str, str], float] = {}
        self._choice_daemons: dict[str, DaemonInfo] = {}
        self._choice_status = ""
        self._choice_status_tone: Literal["info", "success", "error"] = "info"
        self._needs_you_provider: NeedsYouRightPanelProvider | None = None
        self._needs_you_widgets: list[NeedsYouWidget] = []
        self._needs_you_initial_tab: Literal["pending", "history"] | None = None

    def _get_needs_you_provider(self) -> NeedsYouRightPanelProvider:
        if self._needs_you_provider is None:
            self._needs_you_provider = NeedsYouRightPanelProvider(self)
        return self._needs_you_provider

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
        active = items if self._choice_client is not None else ()
        now = time()
        active_keys = {(item.session_id, item.id) for item in active}
        self._choice_seen_at = {key: ts for key, ts in self._choice_seen_at.items() if key in active_keys}
        for key in active_keys:
            self._choice_seen_at.setdefault(key, now)
        self._choices = active
        self._refresh_operator_pages()

    def _refresh_operator_pages(self) -> None:
        self._show_inbox_count(self._operator_note_count)
        self._refresh_inbox_sources()

    def _needs_you_views_active(self) -> bool:
        if self._needs_you_widgets:
            return True
        return any(isinstance(screen.widget, NeedsYouWidget) for screen in self.app.screens)

    def _refresh_inbox_sources(self) -> None:
        for widget in list(self._needs_you_widgets):
            widget.invalidate()
        sidebar = getattr(self, "_sidebar", None)
        if sidebar is not None:
            sidebar.invalidate()
        self.app.request_layout()
        self.app.invalidate()

    def _choice_peer(self, session_id: str) -> PeerInfo | None:
        roster = self._choice_client.roster if self._choice_client is not None else ()
        return next((peer for peer in roster if peer.session_id == session_id), None)

    def _choice_source(self, session_id: str) -> tuple[str, ...]:
        peer = self._choice_peer(session_id)
        return _source_fields(session_id, peer, self._choice_daemons.get(session_id))

    def _choice_source_label(self, session_id: str) -> tuple[str, str]:
        peer = self._choice_peer(session_id)
        daemon = self._choice_daemons.get(session_id)
        if peer is not None:
            label = peer.title or (daemon.title if daemon else None) or peer.handle or session_id
            return label, peer.harness or ""
        return session_id, ""

    def _needs_you_pending_items(self) -> tuple[NeedsYouItem, ...]:
        """Aggregate every pending decision across workbench sessions, live broker choices, and local notes."""
        items: list[NeedsYouItem] = []
        seen_requests: set[tuple[str, str]] = set()

        # 1. In-process workbench sessions waiting on approvals or questions (primary + secondary + bots).
        workbench = getattr(self, "_workbench", None)
        if workbench is not None:
            active_key = workbench.active_session_key
            pending_delete = getattr(self, "_pending_delete_keys", ())
            labels = workbench.workspace_labels()
            for session in workbench.sessions.values():
                if session.key in pending_delete:
                    continue
                ws_label = labels.get(session.workspace, session.workspace.name or str(session.workspace))
                is_active = session.key == active_key
                is_bot = session.mode == MODE_BOT
                source_parts = [part for part in (session.title, ws_label) if part]
                source_label = " \u00b7 ".join(source_parts) or session.key

                if (pa := session.pending_approval) is not None:
                    ext_req = pa.external_request
                    raw_title = (
                        ext_req.action if ext_req is not None and ext_req.action else pa.command
                    ) or "Tool approval"
                    first_line = _one_line(raw_title.splitlines()[0] if raw_title.splitlines() else raw_title)
                    current_perm = (
                        session.permission
                        or session.effective_permission
                        or (self.client.permission if session.is_primary_local else None)
                        or "ask"
                    )
                    can_full = (pa.kind == "native" and current_perm != "full") or (
                        pa.kind == "external" and pa.external_capability is ApprovalCapability.FULL
                    )
                    can_run_safe = pa.kind == "native" and current_perm == "ask"
                    can_always = pa.kind == "native" and pa.remember_supported
                    body_lines = [pa.command] if pa.command else []
                    if pa.work_dir:
                        body_lines.append(f"dir: {pa.work_dir}")
                    if ext_req is not None and ext_req.reason:
                        body_lines.append(f"reason: {ext_req.reason}")
                    meta = [f"Session: {session.title}"]
                    if ws_label:
                        meta.append(f"Workspace: {ws_label}")
                    if pa.kind == "native":
                        meta.append(f"Permission: {current_perm}")
                    if session.harness_id or pa.harness_id:
                        meta.append(f"Harness: {session.harness_id or pa.harness_id}")
                    if session.session_id:
                        seen_requests.add((session.session_id, pa.call_id))
                    items.append(
                        NeedsYouItem(
                            id=f"wb-approval:{session.key}:{pa.call_id}",
                            kind="approval",
                            source_kind="workbench",
                            title=first_line,
                            body="\n".join(body_lines),
                            source_label=source_label,
                            source_meta=tuple(meta),
                            session_key=session.key,
                            session_id=session.session_id,
                            harness_id=session.harness_id or pa.harness_id,
                            workspace_label=ws_label,
                            waiting_since=session.attention_since,
                            urgency=0,
                            is_active_session=is_active,
                            is_bot=is_bot,
                            can_full_access=can_full,
                            full_access_scope="session" if pa.kind == "native" else "connection",
                            can_run_safe=can_run_safe,
                            can_always=can_always,
                            raw=pa,
                        )
                    )

                if (pq := session.pending_question) is not None:
                    first_line = _one_line(pq.question.splitlines()[0] if pq.question.splitlines() else pq.question)
                    ext_q = pq.external_request
                    steps: tuple[QuestionStep, ...] = ()
                    options = tuple(pq.options)
                    descriptions: tuple[str, ...] = ()
                    multiple = pq.allow_multiple
                    allow_text = True
                    if ext_q is not None and ext_q.questions:
                        steps = tuple(
                            QuestionStep(
                                title=_one_line(q.title) or first_line or "Question",
                                prompt=q.text,
                                options=tuple(opt.label for opt in q.options),
                                option_descriptions=tuple(opt.description for opt in q.options),
                                multiple=q.multi_select,
                                allow_text=q.allow_text,
                            )
                            for q in ext_q.questions
                        )
                        first_step = steps[0]
                        options = first_step.options
                        descriptions = first_step.option_descriptions
                        multiple = first_step.multiple
                        allow_text = first_step.allow_text
                    meta = [f"Session: {session.title}"]
                    if ws_label:
                        meta.append(f"Workspace: {ws_label}")
                    if session.harness_id or pq.harness_id:
                        meta.append(f"Harness: {session.harness_id or pq.harness_id}")
                    if session.session_id:
                        seen_requests.add((session.session_id, pq.call_id))
                    items.append(
                        NeedsYouItem(
                            id=f"wb-question:{session.key}:{pq.call_id}",
                            kind="question",
                            source_kind="workbench",
                            title=first_line or "Question",
                            body=pq.question,
                            source_label=source_label,
                            source_meta=tuple(meta),
                            session_key=session.key,
                            session_id=session.session_id,
                            harness_id=session.harness_id or pq.harness_id,
                            workspace_label=ws_label,
                            waiting_since=session.attention_since,
                            urgency=1,
                            is_active_session=is_active,
                            is_bot=is_bot,
                            options=options,
                            option_descriptions=descriptions,
                            multiple=multiple,
                            allow_text=allow_text,
                            steps=steps,
                            raw=pq,
                        )
                    )

        # 2. Live broker choices (background daemons, external workers, sibling sessions).
        for choice in self._choices:
            if (choice.session_id, choice.id) in seen_requests:
                continue
            source_label, harness_id = self._choice_source_label(choice.session_id)
            source_meta = self._choice_source(choice.session_id)
            seen_at = self._choice_seen_at.get((choice.session_id, choice.id))
            if choice.approval:
                items.append(
                    NeedsYouItem(
                        id=f"choice:{choice.session_id}:{choice.id}",
                        kind="approval",
                        source_kind="broker",
                        title=_one_line(choice.title) or "Tool approval",
                        body=choice.body,
                        source_label=source_label,
                        source_meta=source_meta,
                        session_id=choice.session_id,
                        harness_id=harness_id or None,
                        waiting_since=seen_at,
                        urgency=0,
                        can_full_access=choice.options in (HARNESS_APPROVAL_OPTIONS, SHELL_APPROVAL_OPTIONS),
                        full_access_scope="daemon" if choice.options == SHELL_APPROVAL_OPTIONS else "connection",
                        can_run_safe=choice.options == SHELL_APPROVAL_OPTIONS,
                        raw=choice,
                    )
                )
            else:
                items.append(
                    NeedsYouItem(
                        id=f"choice:{choice.session_id}:{choice.id}",
                        kind="question",
                        source_kind="broker",
                        title=_one_line(choice.title) or "Live choice",
                        body=choice.body,
                        source_label=source_label,
                        source_meta=source_meta,
                        session_id=choice.session_id,
                        harness_id=harness_id or None,
                        waiting_since=seen_at,
                        urgency=1,
                        options=tuple(choice.options),
                        multiple=choice.multiple,
                        allow_text=choice.allow_text,
                        raw=choice,
                    )
                )

        # 3. Local SQLite pending notes / choices (strictly inert display data).
        for note in self._operator_notes:
            if not note.pending:
                continue
            has_opts = bool(note.options)
            items.append(
                NeedsYouItem(
                    id=f"note:{note.id}",
                    kind="choice" if has_opts else "note",
                    source_kind="local",
                    title=_one_line(note.title),
                    body=note.body,
                    source_label="Local",
                    urgency=2 if has_opts else 3,
                    options=tuple(note.options),
                    markdown=note.markdown,
                    raw=note,
                )
            )

        items.sort(
            key=lambda it: (it.urgency, it.waiting_since if it.waiting_since is not None else float("inf"), it.id)
        )
        return tuple(items)

    def _needs_you_history_and_truncated(self) -> tuple[tuple[HistoryRecord, ...], bool]:
        """Merge rich reply history, legacy approval receipts, and handled local notes newest-first."""
        records: list[tuple[float, int, HistoryRecord]] = []
        seen_keys: set[str] = set()

        for entry in self._reply_history:
            seen_keys.add(entry.dedup_key)
            ts = entry.decided_at.astimezone(timezone.utc).timestamp()
            req_id = entry.dedup_key.rsplit(":", 1)[-1] if entry.dedup_key.startswith("approval:") else ""
            records.append(
                (
                    ts,
                    entry.id,
                    HistoryRecord(
                        id=f"reply:{entry.dedup_key}",
                        kind=entry.kind,
                        title=entry.title,
                        prompt=entry.prompt,
                        answer=entry.answer,
                        outcome=entry.outcome,
                        decided_at=entry.decided_at,
                        session_id=entry.session_id,
                        session_title=entry.session_title,
                        harness_id=entry.harness,
                        workspace=entry.workspace,
                        request_id=req_id,
                        raw=entry,
                    ),
                )
            )

        for receipt in self._approval_receipts:
            dedup_key = f"approval:{receipt.session_id}:{receipt.request_id}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            ts = receipt.decided_at.astimezone(timezone.utc).timestamp()
            outcome = ("full_access" if receipt.full_access else "allowed") if receipt.allowed else "denied"
            records.append(
                (
                    ts,
                    0,
                    HistoryRecord(
                        id=f"receipt:{receipt.session_id}:{receipt.request_id}",
                        kind="approval",
                        title="Tool approval",
                        prompt="",
                        answer=_decision(receipt),
                        outcome=outcome,
                        decided_at=receipt.decided_at,
                        session_id=receipt.session_id,
                        request_id=receipt.request_id,
                        raw=receipt,
                    ),
                )
            )

        for note in self._operator_notes:
            if note.pending:
                continue
            if note.selection is not None and 0 <= note.selection < len(note.options):
                answer = f"Selected: {_one_line(note.options[note.selection])}"
                kind: Literal["choice", "note"] = "choice"
            else:
                answer = "Marked handled"
                kind = "note"
            ts = note.handled_at.astimezone(timezone.utc).timestamp() if note.handled_at is not None else -1.0
            records.append(
                (
                    ts,
                    note.id,
                    HistoryRecord(
                        id=f"handled-note:{note.id}",
                        kind=kind,
                        title=note.title,
                        prompt=note.body,
                        answer=answer,
                        outcome="handled",
                        decided_at=note.handled_at,
                        raw=note,
                    ),
                )
            )

        records.sort(key=lambda item: (item[0], item[1]), reverse=True)
        truncated = (
            len(records) > APPROVAL_HISTORY_LIMIT
            or self._receipts_has_more
            or len(self._reply_history) > APPROVAL_HISTORY_LIMIT
            or sum(1 for n in self._operator_notes if not n.pending) > APPROVAL_HISTORY_LIMIT
        )
        return tuple(rec for _, _, rec in records[:APPROVAL_HISTORY_LIMIT]), truncated

    def _needs_you_history_records(self) -> tuple[HistoryRecord, ...]:
        return self._needs_you_history_and_truncated()[0]

    def _needs_you_modal_screen(self) -> Screen | None:
        for screen in reversed(self.app.screens):
            if screen.name == PAGE_SCREEN and isinstance(screen.widget, NeedsYouWidget):
                return screen
        return None

    def _needs_you_panel_is_open(self) -> bool:
        if self._needs_you_modal_screen() is not None:
            return True
        provider = getattr(self, "_right_panel_provider", None)
        return bool(self._right_panel_shown_now() and provider is not None and provider.name == NEEDS_YOU_PANEL_NAME)

    def _fast_pending_counts(self) -> tuple[int, int, int]:
        """Return ``(approvals, questions, notes)`` in O(sessions + choices) without allocating items or sorting history."""
        approvals = 0
        questions = 0
        seen_requests: set[tuple[str, str]] = set()
        workbench = getattr(self, "_workbench", None)
        if workbench is not None:
            pending_delete = getattr(self, "_pending_delete_keys", ())
            for session in workbench.sessions.values():
                if session.key in pending_delete:
                    continue
                if (pa := session.pending_approval) is not None:
                    approvals += 1
                    if session.session_id:
                        seen_requests.add((session.session_id, pa.call_id))
                if (pq := session.pending_question) is not None:
                    questions += 1
                    if session.session_id:
                        seen_requests.add((session.session_id, pq.call_id))
        for choice in self._choices:
            if (choice.session_id, choice.id) in seen_requests:
                continue
            if choice.approval:
                approvals += 1
            else:
                questions += 1
        return approvals, questions, self._operator_note_count

    def _needs_you_badge_count(self) -> int:
        approvals, questions, notes = self._fast_pending_counts()
        return approvals + questions + notes

    def _needs_you_summary(self) -> NeedsYouSummary:
        approvals, questions, note_count = self._fast_pending_counts()
        total = approvals + questions + note_count
        panel_open = self._needs_you_panel_is_open()
        active_tab = self._needs_you_widgets[-1].active_tab if (panel_open and self._needs_you_widgets) else None
        return NeedsYouSummary(
            total=total,
            approvals=approvals,
            questions=questions,
            notes=note_count,
            history_count=None,
            panel_open=panel_open,
            active_tab=active_tab,
        )

    def _needs_you_snapshot(self) -> NeedsYouSnapshot:
        history, truncated = self._needs_you_history_and_truncated()
        return NeedsYouSnapshot(
            pending=self._needs_you_pending_items(),
            history=history,
            history_loaded=self._history_loaded,
            history_loading=self._history_loading,
            status_message=self._choice_status,
            status_tone=self._choice_status_tone,
            warning_message=self._receipt_warning,
            notes_error=self._operator_notes_error,
            history_error=self._history_error,
            receipt_limit_reached=truncated,
            sending=(
                self._choice_send is not None
                or self._operator_inbox_write is not None
                or bool(self._driver_approval_inflight)
            ),
        )

    def _build_needs_you_widget(self, *, modal: bool, screen_ref: list[Screen | None] | None = None) -> NeedsYouWidget:
        initial_tab = self._needs_you_initial_tab
        self._needs_you_initial_tab = None
        if initial_tab is None:
            initial_tab = "pending" if self._needs_you_badge_count() > 0 else "history"

        def _is_occluded() -> bool:
            target = (screen_ref[0] if screen_ref else None) if modal else self.app.screens.base
            if target is None or target not in self.app.screens:
                return False
            return painted_over(self.app.screens, target, widget.rect)

        widget = NeedsYouWidget(
            snapshot_provider=self._needs_you_snapshot,
            on_submit_inline=self._handle_inline_submission,
            on_jump_session=self._needs_you_jump_session,
            on_refresh=self._refresh_needs_you_now,
            on_history_activated=self._request_needs_you_history,
            on_close=self.close_page if modal else None,
            on_unmount_cb=self._on_needs_you_widget_unmounted,
            occluded=_is_occluded,
            initial_tab=initial_tab,
        )
        self._needs_you_widgets.append(widget)
        if widget.active_tab == "history":
            self._request_needs_you_history()
        self._refresh_needs_you_now()
        return widget

    def _on_needs_you_widget_unmounted(self, widget: Widget) -> None:
        if isinstance(widget, NeedsYouWidget) and widget in self._needs_you_widgets:
            self._needs_you_widgets.remove(widget)

    def _open_needs_you(
        self,
        *,
        tab: Literal["pending", "history"] | None = None,
        toggle: bool = False,
    ) -> None:
        """Open (or toggle) the ``Needs you`` panel in the right sidebar, falling back to a modal on narrow screens."""
        existing_modal = self._needs_you_modal_screen()
        if toggle and self._needs_you_panel_is_open():
            if existing_modal is not None:
                self.close_page()
            else:
                self._close_right_panel()
            return
        if tab is not None:
            self._needs_you_initial_tab = tab
        if existing_modal is not None and isinstance(existing_modal.widget, NeedsYouWidget):
            if tab is not None:
                existing_modal.widget.set_tab(tab)
            self.app.focus(existing_modal.widget)
            self._refresh_needs_you_now()
            self.app.invalidate()
            return
        if self._needs_you_panel_is_open():
            if tab is not None:
                for widget in self._needs_you_widgets:
                    widget.set_tab(tab)
            if self._right_panel_container is not None:
                self.app.focus(self._right_panel_container.focus_target())
            self._refresh_needs_you_now()
            self.app.invalidate()
            return

        min_width = self._min_sidebar_terminal_width()
        if self.app.width >= min_width:
            self._right_panel_pinned_name = NEEDS_YOU_PANEL_NAME
            self._right_panel_failed_key = None
            self._right_panel_user_override = True
            self._sync_right_panel()
            provider = getattr(self, "_right_panel_provider", None)
            if (
                self._right_panel_shown_now()
                and self._right_panel_container is not None
                and provider is not None
                and provider.name == NEEDS_YOU_PANEL_NAME
            ):
                self.app.focus(self._right_panel_container.focus_target())
                self.app.invalidate()
                return
            self._right_panel_pinned_name = None
            self._right_panel_user_override = None

        screen_ref: list[Screen | None] = [None]
        widget = self._build_needs_you_widget(modal=True, screen_ref=screen_ref)
        screen = Screen(widget, name=PAGE_SCREEN, modal=True)
        screen_ref[0] = screen
        self.app.push_screen(screen)
        self.app.focus(widget)
        self.app.invalidate()

    def _request_needs_you_history(self) -> None:
        self._history_loading = True
        self._refresh_approval_history()
        self._refresh_inbox_sources()

    def _refresh_needs_you_now(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._refresh_needs_you_async())

    async def _refresh_needs_you_async(self) -> None:
        await self._read_inbox_notes()
        await self._read_inbox_sources()
        self._refresh_approval_history()
        self._refresh_inbox_sources()

    # ── INLINE SUBMISSION DISPATCH (ZERO EXTRA POPUPS) ────────────────────────

    def _handle_inline_submission(self, submission: InlineSubmission) -> bool:
        """Dispatch an inline approval, single/multi-select, text reply, or note acknowledgement."""
        raw = submission.item.raw
        if isinstance(raw, Choice):
            return self._submit_broker_choice_inline(raw, submission)
        if isinstance(raw, InboxItem):
            return self._submit_local_note_inline(raw, submission)
        if submission.item.source_kind == "workbench" and submission.item.session_key:
            return self._submit_workbench_inline(submission)
        return False

    def _submit_broker_choice_inline(self, choice: Choice, submission: InlineSubmission) -> bool:
        client = self._choice_client
        if client is None or not self.app.presenting or choice not in self._choices or self._choice_send is not None:
            return False
        answer: ChoiceAnswer
        if choice.approval:
            if submission.action == "deny":
                answer = 0
            elif submission.action == "allow_once":
                answer = 1
            elif submission.action == "safe" and choice.options == SHELL_APPROVAL_OPTIONS:
                answer = 2
            elif submission.action == "full" and choice.options == SHELL_APPROVAL_OPTIONS:
                answer = 3
            elif submission.action == "full" and choice.options == HARNESS_APPROVAL_OPTIONS:
                answer = 2
            else:
                return False
        elif submission.action == "option" and submission.option_index is not None:
            answer = submission.option_index
        elif submission.action == "multiple" and submission.option_indices and choice.multiple:
            answer = submission.option_indices
        elif submission.action == "text" and submission.text is not None and choice.allow_text:
            answer = submission.text
        else:
            return False
        self._choice_send = asyncio.create_task(self._send_choice(client, choice, answer))
        self._refresh_inbox_sources()
        return True

    def _submit_local_note_inline(self, note: InboxItem, submission: InlineSubmission) -> bool:
        if self._operator_inbox_write is not None or not note.pending:
            return False
        if submission.action == "option" and submission.option_index is not None:
            selection: int | None = submission.option_index
        elif submission.action == "handle" and not note.options:
            selection = None
        else:
            return False
        self._operator_inbox_write = asyncio.create_task(self._record_inbox_choice_inline(note, selection))
        self._refresh_inbox_sources()
        return True

    async def _record_inbox_choice_inline(self, item: InboxItem, choice: int | None) -> None:
        try:
            changed = await asyncio.to_thread(self._operator_inbox.handle, item.id, choice)
            items = await asyncio.to_thread(self._operator_inbox.items)
        except (OSError, sqlite3.Error, ValueError) as error:
            self._choice_status = f"Could not save note: {terminal_safe(str(error))}"
            self._choice_status_tone = "error"
        else:
            self._operator_notes = items
            self._operator_notes_error = ""
            self._show_inbox_count(sum(row.pending for row in items))
            self._choice_status = "Recorded in history." if changed else "That item was already handled."
            self._choice_status_tone = "success" if changed else "info"
        finally:
            self._operator_inbox_write = None
            self._refresh_inbox_sources()

    def _submit_workbench_inline(self, submission: InlineSubmission) -> bool:
        workbench = getattr(self, "_workbench", None)
        session_key = submission.item.session_key
        if workbench is None or not session_key:
            return False
        session = workbench.sessions.get(session_key)
        if session is None:
            self._choice_status = "Session is no longer open."
            self._choice_status_tone = "info"
            self._refresh_inbox_sources()
            return True

        if submission.item.kind == "approval":
            pa: PendingApproval | None = session.pending_approval
            if pa is None or pa is not submission.item.raw:
                return False
            if pa.external_future is not None and pa.external_future.done():
                self._choice_status = "Choice no longer pending."
                self._choice_status_tone = "info"
                self._refresh_inbox_sources()
                return False
            decision_map = {
                "deny": ApprovalDecision.DENY,
                "allow_once": ApprovalDecision.ALLOW_ONCE,
                "safe": ApprovalDecision.ALLOW_ONCE,
                "full": ApprovalDecision.FULL,
                "always": ApprovalDecision.ALLOW_ONCE,
            }
            decision = decision_map.get(submission.action)
            if decision is None:
                return False
            approve = submission.action != "deny"
            remember = submission.action == "always"
            if submission.action == "always":
                ans_text, outcome = "Always allow", "allowed_remembered"
            elif submission.action == "safe":
                ans_text, outcome = "Sandbox (safe)", "allowed_safe"
            else:
                ans_text, outcome = _format_approval_decision(decision)

            def _apply_perm_upgrade() -> bool:
                if pa.kind != "native" or submission.action not in ("safe", "full"):
                    return True
                target_perm = "safe" if submission.action == "safe" else "full"
                try:
                    if session.is_primary_local:
                        self.change_permission(target_perm)
                    else:
                        from .secondary_host import SecondaryCommandHost

                        SecondaryCommandHost(cast(Any, self), session).change_permission(target_perm)
                except Exception as error:  # noqa: BLE001
                    self._choice_status = f"Could not change permission: {terminal_safe(str(error))}"
                    self._choice_status_tone = "error"
                    self._refresh_inbox_sources()
                    return False
                return True

            ext_req = pa.external_request
            dedup_key = f"wb-approval:{session.session_id or session.key}:{pa.call_id}"
            title = (ext_req.action if ext_req is not None and ext_req.action else pa.command) or "Tool approval"
            workspace_name = session.workspace.name or str(session.workspace)

            def _record_success(final_ans: str = ans_text, final_outcome: str = outcome) -> None:
                self._record_reply_history(
                    dedup_key=dedup_key,
                    kind="approval",
                    title=title,
                    prompt=pa.command,
                    answer=final_ans,
                    outcome=final_outcome,
                    session_id=session.session_id or "",
                    session_title=session.title,
                    harness=pa.harness_id or session.harness_id or "",
                    workspace=workspace_name,
                )

            status_already_set = False
            if pa.native_event is not None:
                # Settle the tool call BEFORE changing session permission so a failing approval never escalates!
                try:
                    if approve:
                        pa.native_event.approve(remember=remember)
                    else:
                        pa.native_event.deny()
                except Exception as error:  # noqa: BLE001
                    self._choice_status = f"Approval failed: {terminal_safe(str(error))}"
                    self._choice_status_tone = "error"
                    self._refresh_inbox_sources()
                    return False
                if _apply_perm_upgrade():
                    _record_success()
                else:
                    _record_success("Allowed once", "allowed")
                    status_already_set = True
            elif session.driver is not None:
                driver = session.driver
                needs_perm = pa.kind == "native" and submission.action in ("safe", "full")
                if needs_perm and session.locked:
                    self._choice_status = "Session is open in another ZettCode process (read-only)."
                    self._choice_status_tone = "error"
                    self._refresh_inbox_sources()
                    return False
                if dedup_key in self._driver_approval_inflight:
                    return False
                target_perm = "safe" if submission.action == "safe" else "full"
                prev_perm = (
                    session.permission
                    or session.effective_permission
                    or (self.client.permission if session.is_primary_local else None)
                    or "ask"
                )

                async def _set_worker_perm(level: str) -> bool:
                    from zettcode.modes import approval_mode_for_permission

                    old_perm = session.permission
                    old_driver_perm = getattr(driver, "permission", None)
                    old_approvals_mode = getattr(driver, "approvals_mode", None)

                    def _restore_local() -> None:
                        session.permission = old_perm
                        if hasattr(driver, "permission"):
                            driver.permission = old_driver_perm
                        if hasattr(driver, "approvals_mode"):
                            driver.approvals_mode = old_approvals_mode
                        if hasattr(driver, "_synced_settings"):
                            driver._synced_settings = None

                    session.permission = level
                    if hasattr(driver, "permission"):
                        driver.permission = level
                    if hasattr(driver, "approvals_mode"):
                        driver.approvals_mode = approval_mode_for_permission(level)
                    if hasattr(driver, "_synced_settings"):
                        driver._synced_settings = None
                    if (
                        session.runtime_kind == "native"
                        and session.session_id
                        and (self._background_started or self._worker_pool is not None)
                    ):
                        try:
                            patched = await self._workbench_patch_worker_settings(session, permission=level)
                        except Exception:
                            _restore_local()
                            raise
                        if not patched:
                            _restore_local()
                            return False
                    return True

                async def _rollback_perm(reason: str, *, perm_upgraded: bool) -> None:
                    if not perm_upgraded:
                        self._choice_status = reason
                        self._choice_status_tone = "error"
                        return
                    try:
                        reverted = await _set_worker_perm(prev_perm)
                    except Exception as rb_error:  # noqa: BLE001
                        self._choice_status = (
                            f"{reason} Permission rollback to {prev_perm} failed: "
                            f"{terminal_safe(str(rb_error))} (session may remain at {target_perm})."
                        )
                        self._choice_status_tone = "error"
                        return
                    if not reverted:
                        self._choice_status = (
                            f"{reason} Permission rollback to {prev_perm} failed (session may remain at {target_perm})."
                        )
                        self._choice_status_tone = "error"
                        return
                    self._choice_status = reason
                    self._choice_status_tone = "error"

                async def _resolve_driver_approval() -> None:
                    perm_upgraded = False
                    try:
                        if needs_perm:
                            try:
                                # Apply and await worker permission BEFORE resolving so the current command
                                # runs under the upgraded policy (e.g. sandboxed under safe)!
                                if not await _set_worker_perm(target_perm):
                                    self._choice_status = "Could not change permission on background session."
                                    self._choice_status_tone = "error"
                                    self._invalidate_workbench()
                                    self._refresh_inbox_sources()
                                    return
                                perm_upgraded = True
                            except Exception as error:  # noqa: BLE001
                                self._choice_status = f"Could not change permission: {terminal_safe(str(error))}"
                                self._choice_status_tone = "error"
                                self._invalidate_workbench()
                                self._refresh_inbox_sources()
                                return

                        try:
                            ok = await driver.resolve_approval(
                                pa, approve=approve, remember=remember, decision=decision
                            )
                        except Exception as error:  # noqa: BLE001
                            await _rollback_perm(
                                f"Approval failed: {terminal_safe(str(error))}.", perm_upgraded=perm_upgraded
                            )
                            self._invalidate_workbench()
                            self._refresh_inbox_sources()
                            return

                        if ok is False:
                            await _rollback_perm("Choice no longer pending.", perm_upgraded=perm_upgraded)
                            if session.pending_approval is pa:
                                session.pending_approval = None
                                session.attention_since = None
                                if session.status == "waiting_approval":
                                    session.status = "working"
                            self._invalidate_workbench()
                            self._refresh_inbox_sources()
                            return

                        if session.pending_approval is pa:
                            session.pending_approval = None
                            session.attention_since = None
                            if session.status == "waiting_approval":
                                session.status = "working"
                        self._choice_status = f"{ans_text} \u00b7 {session.title}"
                        self._choice_status_tone = "success" if approve else "info"
                        _record_success()
                        self._invalidate_workbench()
                        self._refresh_inbox_sources()
                    finally:
                        self._driver_approval_inflight.discard(dedup_key)
                        self._refresh_inbox_sources()

                self._driver_approval_inflight.add(dedup_key)
                self._choice_status = "Applying decision\u2026"
                self._choice_status_tone = "info"
                asyncio.ensure_future(_resolve_driver_approval())
                self._refresh_inbox_sources()
                return True
            elif pa.external_future is not None:
                try:
                    pa.external_future.set_result(decision)
                except asyncio.InvalidStateError:
                    self._choice_status = "Choice no longer pending."
                    self._choice_status_tone = "info"
                    self._refresh_inbox_sources()
                    return False
                _record_success()
            else:
                return False

            session.pending_approval = None
            session.attention_since = None
            if session.status == "waiting_approval":
                session.status = "working"

            if not status_already_set:
                self._choice_status = f"{ans_text} \u00b7 {session.title}"
                self._choice_status_tone = "success" if approve else "info"
            self._invalidate_workbench()
            self._refresh_inbox_sources()
            return True

        # Workbench pending question (single-select, multi-select, free-text, or external batch!)
        pq: PendingQuestion | None = session.pending_question
        if pq is None or pq is not submission.item.raw:
            return False

        ext_q = pq.external_request
        if pq.kind == "external" and ext_q is not None:
            if pq.external_future is not None and pq.external_future.done():
                self._choice_status = "Choice no longer pending."
                self._choice_status_tone = "info"
                self._refresh_inbox_sources()
                return False
            if submission.action == "batch":
                ext_answers = submission.batch_answers
            elif submission.action == "option" and submission.option_index is not None:
                ext_answers = ((submission.option_index,),)
            elif submission.action == "multiple" and submission.option_indices:
                ext_answers = (submission.option_indices,)
            elif submission.action == "text" and submission.text is not None:
                ext_answers = (submission.text,)
            else:
                return False
            ans_text = _format_external_question_answers(ext_q, ext_answers)
            first_q = ext_q.questions[0] if ext_q.questions else None
            q_dedup = f"wb-question:{session.session_id or session.key}:{pq.call_id}"
            q_title = (first_q.title or first_q.text) if first_q is not None else "Question"
            q_prompt = "\n\n".join(f"{q.title}\n{q.text}".strip() for q in ext_q.questions)
            q_ws = session.workspace.name or str(session.workspace)

            def _record_ext_q() -> None:
                self._record_reply_history(
                    dedup_key=q_dedup,
                    kind="question",
                    title=q_title,
                    prompt=q_prompt,
                    answer=ans_text,
                    outcome="answered",
                    session_id=session.session_id or "",
                    session_title=session.title,
                    harness=pq.harness_id or session.harness_id or "",
                    workspace=q_ws,
                )

            if session.driver is not None:
                q_task = asyncio.ensure_future(
                    session.driver.resolve_question(pq, external_answers=ext_answers, answer=None)
                )

                def _on_ext_q_done(done_task: asyncio.Task[Any]) -> None:
                    if done_task.cancelled():
                        return
                    exc = done_task.exception()
                    if exc is not None:
                        self._choice_status = f"Reply failed: {terminal_safe(str(exc))}"
                        self._choice_status_tone = "error"
                        self._refresh_inbox_sources()
                        return
                    if done_task.result() is False:
                        self._choice_status = "Choice no longer pending."
                        self._choice_status_tone = "error"
                        self._refresh_inbox_sources()
                        return
                    _record_ext_q()

                q_task.add_done_callback(_on_ext_q_done)
            elif pq.external_future is not None:
                try:
                    pq.external_future.set_result(ext_answers)
                except asyncio.InvalidStateError:
                    self._choice_status = "Choice no longer pending."
                    self._choice_status_tone = "info"
                    self._refresh_inbox_sources()
                    return False
                _record_ext_q()
            else:
                return False

            session.pending_question = None
            session.attention_since = None
            if session.status == "waiting_question":
                session.status = "working"
            self._choice_status = f"Replied \u00b7 {session.title}"
            self._choice_status_tone = "success"
            self._invalidate_workbench()
            self._refresh_inbox_sources()
            return True

        # Native ask_user question
        if (
            submission.action == "option"
            and submission.option_index is not None
            and 0 <= submission.option_index < len(pq.options)
        ):
            reply_text = pq.options[submission.option_index]
        elif submission.action == "multiple" and submission.option_indices:
            reply_text = ", ".join(pq.options[i] for i in submission.option_indices if 0 <= i < len(pq.options))
        elif submission.action == "text" and submission.text is not None:
            reply_text = submission.text
        else:
            return False
        first_line = pq.question.strip().splitlines()[0] if pq.question.strip() else "Question"
        nq_dedup = f"wb-question:{session.session_id or session.key}:{pq.call_id}"
        nq_ws = session.workspace.name or str(session.workspace)

        def _record_native_q() -> None:
            self._record_reply_history(
                dedup_key=nq_dedup,
                kind="question",
                title=first_line,
                prompt=pq.question,
                answer=reply_text,
                outcome="answered",
                session_id=session.session_id or "",
                session_title=session.title,
                harness=session.harness_id or "",
                workspace=nq_ws,
            )

        if pq.native_event is not None:
            try:
                pq.native_event.answer(reply_text)
            except Exception as error:  # noqa: BLE001
                self._choice_status = f"Reply failed: {terminal_safe(str(error))}"
                self._choice_status_tone = "error"
                self._refresh_inbox_sources()
                return False
            _record_native_q()
        elif session.driver is not None:
            nq_task = asyncio.ensure_future(session.driver.resolve_question(pq, answer=reply_text))

            def _on_nq_done(done_task: asyncio.Task[Any]) -> None:
                if done_task.cancelled():
                    return
                exc = done_task.exception()
                if exc is not None:
                    self._choice_status = f"Reply failed: {terminal_safe(str(exc))}"
                    self._choice_status_tone = "error"
                    self._refresh_inbox_sources()
                    return
                if done_task.result() is False:
                    self._choice_status = "Choice no longer pending."
                    self._choice_status_tone = "error"
                    self._refresh_inbox_sources()
                    return
                _record_native_q()

            nq_task.add_done_callback(_on_nq_done)
        else:
            return False

        session.pending_question = None
        session.attention_since = None
        if session.status == "waiting_question":
            session.status = "working"
        self._choice_status = f"Replied \u00b7 {session.title}"
        self._choice_status_tone = "success"
        self._invalidate_workbench()
        self._refresh_inbox_sources()
        return True

    def _needs_you_jump_session(self, target: str) -> None:
        workbench = getattr(self, "_workbench", None)
        if workbench is None:
            self.flash("No open session found for this item.", level="info")
            return
        session = workbench.sessions.get(target)
        if session is None:
            session = next((s for s in workbench.sessions.values() if s.session_id == target), None)
        if session is None:
            self.flash(f"Session {target[:16]} is not loaded in the sidebar.", level="info")
            return
        if len(self.app.screens) > 1 and isinstance(self.app.screens.top.widget, NeedsYouWidget):
            self.close_page()
        self._request_activate(session.key)

    def _record_reply_history(
        self,
        *,
        dedup_key: str,
        kind: ReplyKind,
        title: str,
        prompt: str,
        answer: str,
        outcome: str,
        session_id: str = "",
        session_title: str = "",
        harness: str = "",
        workspace: str = "",
        decided_at: datetime | None = None,
    ) -> None:
        stamp = decided_at if decided_at is not None else datetime.now(timezone.utc)
        entry = ReplyHistoryEntry(
            dedup_key=dedup_key,
            kind=kind,
            title=_one_line(title) or kind.title(),
            prompt=prompt,
            answer=answer,
            outcome=outcome,
            decided_at=stamp,
            session_id=session_id,
            session_title=session_title,
            harness=harness,
            workspace=workspace,
        )
        self._pending_reply_writes[dedup_key] = entry
        if not any(existing.dedup_key == dedup_key for existing in self._reply_history):
            self._reply_history = (entry, *self._reply_history[: APPROVAL_HISTORY_LIMIT - 1])
            self._refresh_inbox_sources()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        write = loop.create_task(self._save_reply_history(entry))
        self._receipt_writes.add(write)
        write.add_done_callback(self._receipt_writes.discard)

    async def _save_reply_history(self, entry: ReplyHistoryEntry) -> None:
        try:
            await asyncio.to_thread(self._operator_inbox.record_reply, entry)
        except (OSError, sqlite3.Error):
            self._receipt_warning = "A reply history record could not be saved."
            self._refresh_inbox_sources()
        else:
            self._pending_reply_writes.pop(entry.dedup_key, None)

    async def _send_choice(self, client: BrokerClient, item: Choice, answer: ChoiceAnswer) -> None:
        try:
            accepted = await client.answer_choice(item, answer)
        except (OSError, asyncio.TimeoutError):
            self._choice_status = "Could not confirm the live choice."
            self._choice_status_tone = "error"
        else:
            if accepted:
                self._choice_status = "Live choice accepted."
                self._choice_status_tone = "success"
                decided_at = datetime.now(timezone.utc)
                source_label, harness_id = self._choice_source_label(item.session_id)
                answer_text, outcome = _format_choice_answer(item, answer)
                if item.approval and type(answer) is int and 0 <= answer < len(item.options):
                    is_full = (item.options == HARNESS_APPROVAL_OPTIONS and answer == 2) or (
                        item.options == SHELL_APPROVAL_OPTIONS and answer == 3
                    )
                    receipt = ApprovalReceipt(
                        item.session_id,
                        item.id,
                        decided_at,
                        answer != 0,
                        full_access=is_full,
                    )
                    write = asyncio.create_task(self._save_approval_receipt(receipt))
                    self._receipt_writes.add(write)
                    write.add_done_callback(self._receipt_writes.discard)
                    self._record_reply_history(
                        dedup_key=f"approval:{item.session_id}:{item.id}",
                        kind="approval",
                        title=item.title or "Tool approval",
                        prompt=item.body,
                        answer=answer_text,
                        outcome=outcome,
                        session_id=item.session_id,
                        session_title=source_label,
                        harness=harness_id,
                        decided_at=decided_at,
                    )
                elif not item.approval:
                    self._record_reply_history(
                        dedup_key=f"choice:{item.session_id}:{item.id}",
                        kind="question",
                        title=item.title or "Live choice",
                        prompt=item.body,
                        answer=answer_text,
                        outcome=outcome,
                        session_id=item.session_id,
                        session_title=source_label,
                        harness=harness_id,
                        decided_at=decided_at,
                    )
            else:
                self._choice_status = "Choice no longer pending."
                self._choice_status_tone = "info"
        finally:
            self._choice_send = None
            self._refresh_operator_pages()

    async def _save_approval_receipt(self, receipt: ApprovalReceipt) -> None:
        try:
            await asyncio.to_thread(self._operator_inbox.record_approval, receipt)
        except (OSError, sqlite3.Error):
            self._receipt_warning = "An approval receipt could not be saved."
            self._refresh_inbox_sources()

    async def _watch_operator_inbox(self) -> None:
        while not getattr(self, "_operator_inbox_stopping", False):
            if self._needs_you_views_active():
                self._refresh_approval_history()
                await self._read_inbox_notes()
                await self._read_inbox_sources()
                self._refresh_inbox_sources()
            else:
                try:
                    pending = await self._poll_pending_count()
                except (OSError, sqlite3.Error, asyncio.TimeoutError):
                    pass
                else:
                    if pending is not None:
                        changed = pending != self._operator_note_count
                        self._show_inbox_count(pending)
                        if changed and self._operator_notes:
                            await self._read_inbox_notes()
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

    async def _read_inbox_notes(self) -> None:
        try:
            notes = await asyncio.to_thread(self._operator_inbox.items)
        except (OSError, sqlite3.Error, ValueError):
            self._operator_notes_error = "Cannot read local notes."
        else:
            self._operator_notes = notes
            self._operator_notes_error = ""
            self._show_inbox_count(sum(item.pending for item in notes))

    def _history_views_active(self) -> bool:
        return any(widget.active_tab == "history" for widget in self._needs_you_widgets)

    def _refresh_approval_history(self) -> None:
        if self._receipt_read is None and self._history_views_active():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self._history_loading = False
                return
            self._history_loading = True
            self._receipt_read = loop.create_task(self._read_approval_history())

    async def _read_approval_history(self) -> None:
        try:
            receipts = await asyncio.to_thread(self._operator_inbox.approval_receipts)
            has_more_receipts = (
                await asyncio.to_thread(self._operator_inbox.has_more_receipts)
                if len(receipts) >= APPROVAL_HISTORY_LIMIT
                else False
            )
            replies = await asyncio.to_thread(self._operator_inbox.reply_history)
        except (OSError, sqlite3.Error, ValueError):
            self._history_error = "Cannot read reply history."
        else:
            self._approval_receipts = receipts
            self._receipts_has_more = has_more_receipts
            # Merge any unflushed in-memory reply writes so an in-flight read never clobbers a just-recorded reply.
            merged: dict[str, ReplyHistoryEntry] = {entry.dedup_key: entry for entry in replies}
            for key, entry in self._pending_reply_writes.items():
                merged.setdefault(key, entry)
            ordered = sorted(
                merged.values(),
                key=lambda item: (item.decided_at.astimezone(timezone.utc).timestamp(), item.id),
                reverse=True,
            )
            self._reply_history = tuple(ordered[: APPROVAL_HISTORY_LIMIT + 1])
            self._history_error = ""
            self._history_loaded = True
        finally:
            self._history_loading = False
            self._receipt_read = None
        self._refresh_inbox_sources()

    async def _read_inbox_sources(self) -> None:
        if self._choice_client is None:
            return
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
            sidebar = getattr(self, "_sidebar", None)
            if sidebar is not None:
                sidebar.invalidate()
            self.app.invalidate()
