"""Background approval and question parking/presentation mixin for :class:`WorkbenchMixin`."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from zettcode.harness import ApprovalDecision, QuestionAnswer
from zettcode.presenters.text import terminal_safe
from zettcode.sdk.events import ApprovalRequested, QuestionAsked
from zettcode.tui import Anchor, Overlay, OverlaySlot, Screen

from .notices import _format_approval_choice, _format_approval_decision, _format_external_question_answers
from .shell import APPROVAL_ROWS, ASK_SCREEN, PAGE_SCREEN, TOAST_SCREEN
from .widgets import ApprovalChoice, ApprovalPage, AskUserPage, bottom_panel
from .workbench_state import WorkbenchStateBase

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from ..agent.session_driver import PendingApproval, PendingQuestion
    from ..agent.workbench import TuiSessionState


class WorkbenchApprovalsMixin(WorkbenchStateBase):
    """Owns primary/secondary approval & question parking, cleanup, and modal presentation."""

    def _clear_primary_pending(self) -> None:
        workbench = self._workbench
        if workbench is None or self._primary_session_key is None:
            return
        if (primary := workbench.sessions.get(self._primary_session_key)) is not None:
            if primary.pending_approval is not None or primary.pending_question is not None:
                if (
                    primary.pending_approval is not None
                    and primary.pending_approval.external_future is not None
                    and not primary.pending_approval.external_future.done()
                ):
                    from zettcode.harness import ApprovalDecision

                    primary.pending_approval.external_future.set_result(ApprovalDecision.DENY)
                if (
                    primary.pending_question is not None
                    and primary.pending_question.external_future is not None
                    and not primary.pending_question.external_future.done()
                ):
                    primary.pending_question.external_future.set_result(None)
                primary.pending_approval = None
                primary.pending_question = None
                primary.attention_since = None
                if not self._primary_running:
                    primary.status = "idle"
                self._invalidate_workbench()

    def _park_primary_approval(self, event: ApprovalRequested) -> None:
        workbench = self._ensure_workbench()
        if self._primary_session_key is None:
            return
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return
        from ..agent.session_driver import PendingApproval

        session.pending_approval = PendingApproval(
            session_key=session.key,
            call_id=event.call_id,
            command=event.command,
            work_dir=event.work_dir,
            remember_supported=event.remember_supported,
            kind="native",
            native_event=event,
        )
        session.status = "waiting_approval"
        session.attention_since = self._now()
        self.flash(f"Approval needed in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()

    def _park_primary_question(self, event: QuestionAsked) -> None:
        workbench = self._ensure_workbench()
        if self._primary_session_key is None:
            return
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return
        from ..agent.session_driver import PendingQuestion

        session.pending_question = PendingQuestion(
            session_key=session.key,
            call_id=event.call_id,
            question=event.question,
            options=event.options,
            allow_multiple=event.allow_multiple,
            kind="native",
            native_event=event,
        )
        session.status = "waiting_question"
        session.attention_since = self._now()
        self.flash(f"Question waiting in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()

    async def _park_primary_external_approval(
        self,
        harness: str,
        request: Any,
        capability: Any,
        *,
        is_current: Callable[[], bool],
    ) -> Any:
        from zettcode.harness import ApprovalCapability, ApprovalDecision

        from ..agent.session_driver import PendingApproval

        workbench = self._ensure_workbench()
        if self._primary_session_key is None or not is_current():
            return ApprovalDecision.DENY
        session = workbench.sessions.get(self._primary_session_key)
        if session is None:
            return ApprovalDecision.DENY
        future: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        pending = PendingApproval(
            session_key=session.key,
            call_id=request.request_id,
            command=request.details,
            work_dir=request.work_dir,
            remember_supported=capability is ApprovalCapability.FULL,
            kind="external",
            harness_id=harness,
            external_request=request,
            external_capability=capability,
            external_future=future,
        )
        session.pending_approval = pending
        session.status = "waiting_approval"
        session.attention_since = self._now()
        self.flash(f"Approval needed in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()
        try:
            decision = await future
            return decision if is_current() else ApprovalDecision.DENY
        finally:
            targets = [session]
            if self._workbench is not None and self._primary_session_key is not None:
                live_primary = self._workbench.sessions.get(self._primary_session_key)
                if live_primary is not None and live_primary is not session:
                    targets.append(live_primary)
            cleared = False
            for item in targets:
                if item.pending_approval is pending:
                    item.pending_approval = None
                    item.attention_since = None
                    if self._primary_running:
                        item.status = "working"
                    cleared = True
            if cleared:
                self._invalidate_workbench()

    async def _park_primary_external_question(
        self,
        harness: str,
        request: Any,
        *,
        is_current: Callable[[], bool],
    ) -> Any:
        from ..agent.session_driver import PendingQuestion

        workbench = self._ensure_workbench()
        if self._primary_session_key is None or not is_current():
            return None
        session = workbench.sessions.get(self._primary_session_key)
        if session is None or not request.questions:
            return None
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        first_q = request.questions[0]
        pending = PendingQuestion(
            session_key=session.key,
            call_id=request.request_id,
            question=f"{first_q.title}\n{first_q.text}".strip(),
            options=tuple(opt.label for opt in first_q.options),
            allow_multiple=first_q.multi_select,
            kind="external",
            harness_id=harness,
            external_request=request,
            external_future=future,
        )
        session.pending_question = pending
        session.status = "waiting_question"
        session.attention_since = self._now()
        self.flash(f"Question waiting in {session.title} (Ctrl+X ! to jump)", level="info")
        self._invalidate_workbench()
        try:
            answers = await future
            return answers if is_current() else None
        finally:
            targets = [session]
            if self._workbench is not None and self._primary_session_key is not None:
                live_primary = self._workbench.sessions.get(self._primary_session_key)
                if live_primary is not None and live_primary is not session:
                    targets.append(live_primary)
            cleared = False
            for item in targets:
                if item.pending_question is pending:
                    item.pending_question = None
                    item.attention_since = None
                    if self._primary_running:
                        item.status = "working"
                    cleared = True
            if cleared:
                self._invalidate_workbench()

    def _present_pending_approval(self, pending: PendingApproval) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(pending.session_key)
        if session is None or (session.driver is None and pending.external_future is None):
            return

        if (
            pending.kind == "external"
            and pending.external_request is not None
            and pending.external_capability is not None
        ):
            from .widgets.harness_approval_page import HarnessApprovalPage, painted_over

            tui = self.app
            codex = pending.harness_id == "codex"
            answered = False

            def _external_answer(decision: ApprovalDecision) -> None:
                nonlocal answered
                if answered:
                    return
                answered = True
                self.close_page()
                ans_text, outcome = _format_approval_decision(decision)
                ext_req = pending.external_request
                self._record_reply_history(
                    dedup_key=f"wb-approval:{session.session_id or session.key}:{pending.call_id}",
                    kind="approval",
                    title=(ext_req.action if ext_req is not None and ext_req.action else pending.command)
                    or "Tool approval",
                    prompt=pending.command,
                    answer=ans_text,
                    outcome=outcome,
                    session_id=session.session_id or "",
                    session_title=session.title,
                    harness=pending.harness_id or session.harness_id or "",
                    workspace=session.workspace.name or str(session.workspace),
                )
                if session.driver is not None:
                    asyncio.ensure_future(
                        session.driver.resolve_approval(
                            pending, approve=(decision is not ApprovalDecision.DENY), decision=decision
                        )
                    )
                elif pending.external_future is not None and not pending.external_future.done():
                    pending.external_future.set_result(decision)

            page = HarnessApprovalPage(
                pending.harness_id or "external",
                pending.external_request,
                pending.external_capability,
                on_answer=_external_answer,
                formatted_details=codex,
                occluded=lambda: painted_over(tui.screens, screen, page.rect),
            )
            screen = Screen(page.panel(), name=PAGE_SCREEN, modal=True)
            self.app.push_screen(screen)
            return

        def _choose(choice: ApprovalChoice) -> None:
            self.close_page()
            approve = choice is not ApprovalChoice.ABORT
            remember = choice is ApprovalChoice.ALWAYS
            if choice is ApprovalChoice.RUN_SAFE:
                from .secondary_host import SecondaryCommandHost

                with contextlib.suppress(Exception):
                    SecondaryCommandHost(cast(Any, self), session).change_permission("safe")
            elif choice is ApprovalChoice.RUN_AUTO:
                from .secondary_host import SecondaryCommandHost

                with contextlib.suppress(Exception):
                    SecondaryCommandHost(cast(Any, self), session).change_permission("full")
            decision = (
                ApprovalDecision.DENY
                if choice is ApprovalChoice.ABORT
                else (ApprovalDecision.FULL if choice is ApprovalChoice.ALWAYS else ApprovalDecision.ALLOW_ONCE)
            )
            ans_text, outcome = _format_approval_choice(choice)
            first_line = pending.command.strip().splitlines()[0] if pending.command.strip() else "Shell command"
            self._record_reply_history(
                dedup_key=f"wb-approval:{session.session_id or session.key}:{pending.call_id}",
                kind="approval",
                title=first_line,
                prompt=pending.command,
                answer=ans_text,
                outcome=outcome,
                session_id=session.session_id or "",
                session_title=session.title,
                harness=session.harness_id or "",
                workspace=session.workspace.name or str(session.workspace),
            )
            asyncio.ensure_future(
                session.driver.resolve_approval(pending, approve=approve, remember=remember, decision=decision)  # type: ignore[union-attr]
            )

        native_page = ApprovalPage(
            pending.command,
            on_choice=_choose,
            remember_supported=pending.remember_supported,
            permission=session.permission or session.effective_permission or "ask",
            work_dir=pending.work_dir,
        )
        self.app.push_screen(Screen(bottom_panel(native_page, rows=APPROVAL_ROWS), name=PAGE_SCREEN, modal=True))

    def _present_pending_question(self, pending: PendingQuestion) -> None:
        workbench = self._workbench
        if workbench is None:
            return
        session = workbench.sessions.get(pending.session_key)
        if session is None or (session.driver is None and pending.external_future is None):
            return

        if pending.kind == "external" and pending.external_request is not None:
            asyncio.ensure_future(self._present_external_question_batch(session, pending))
            return

        def _answer(text: str | None) -> None:
            self.close_page()
            first_line = pending.question.strip().splitlines()[0] if pending.question.strip() else "Question"
            self._record_reply_history(
                dedup_key=f"wb-question:{session.session_id or session.key}:{pending.call_id}",
                kind="question",
                title=first_line,
                prompt=pending.question,
                answer=text if text is not None else "Declined",
                outcome="answered" if text is not None else "cancelled",
                session_id=session.session_id or "",
                session_title=session.title,
                harness=session.harness_id or "",
                workspace=session.workspace.name or str(session.workspace),
            )
            asyncio.ensure_future(session.driver.resolve_question(pending, answer=text))  # type: ignore[union-attr]

        sdk_event = pending.as_sdk_event(session.session_id or session.key)
        page = AskUserPage(sdk_event, on_answer=lambda answer: _answer(answer), on_cancel=lambda: _answer(None))
        panel = Overlay([OverlaySlot(page, Anchor(horizontal="stretch", vertical="end"))])
        self.app.push_screen(Screen(panel, name=ASK_SCREEN, modal=True))

    async def _present_external_question_batch(self, session: TuiSessionState, pending: PendingQuestion) -> None:
        """Present every question of an external harness batch sequentially, preserving option-index answers."""
        from .widgets.live_question_page import LiveQuestionPage

        request = pending.external_request
        driver = session.driver

        async def finish(result: tuple[QuestionAnswer, ...] | None) -> None:
            if driver is not None:
                await driver.resolve_question(pending, external_answers=result, answer=None)
            if pending.external_future is not None and not pending.external_future.done():
                pending.external_future.set_result(result)

        if request is None or (driver is None and pending.external_future is None):
            await finish(None)
            return
        tui = self.app
        harness = pending.harness_id or "external"

        def top_interactive() -> Screen:
            return next(screen for screen in reversed(tui.screens) if screen.interactive)

        async def show(index: int) -> QuestionAnswer | None:
            question = request.questions[index]
            answer: asyncio.Future[QuestionAnswer | None] = asyncio.get_running_loop().create_future()

            def respond(value: QuestionAnswer | None) -> None:
                if not answer.done():
                    answer.set_result(value)

            labels = tuple(terminal_safe(option.label).replace("\n", "\ufffd") for option in question.options)
            prompt = [
                f"{terminal_safe(harness)} \u00b7 Question {index + 1}/{len(request.questions)}",
                terminal_safe(question.title),
                terminal_safe(question.text),
            ]
            if labels:
                prompt.extend(("", "Options:"))
            for number, (label, option) in enumerate(zip(labels, question.options, strict=True), 1):
                description = terminal_safe(option.description)
                prompt.append(f"{number}. {label}" + (f" \u2014 {description}" if description else ""))
            page = LiveQuestionPage(
                "\n".join(prompt),
                labels,
                on_option=lambda option: respond((option,)),
                on_answer=respond if question.allow_text else None,
                on_cancel=lambda: respond(None),
                on_multiple=respond if question.multi_select else None,
                foreground=True,
            )
            screen = Screen(page.panel(), name=PAGE_SCREEN, modal=True)
            try:
                tui.push_screen(screen)
                return await answer
            finally:
                answer.cancel()
                if top_interactive() is screen:
                    while tui.screens.top is not screen and tui.screens.top.name == TOAST_SCREEN:
                        tui.pop_screen()
                    if tui.screens.top is screen:
                        tui.pop_screen()

        answers: list[QuestionAnswer] = []
        for index in range(len(request.questions)):
            if session.pending_question is not pending or self._workbench is None:
                await finish(None)
                return
            if self._workbench.active_session_key != session.key:
                await finish(None)
                return
            if top_interactive() is not tui.screens.base:
                await finish(None)
                return
            picked = await show(index)
            if picked is None:
                first_q = request.questions[0] if request.questions else None
                self._record_reply_history(
                    dedup_key=f"wb-question:{session.session_id or session.key}:{pending.call_id}",
                    kind="question",
                    title=(first_q.title or first_q.text) if first_q is not None else "Question",
                    prompt="\n\n".join(f"{q.title}\n{q.text}".strip() for q in request.questions),
                    answer="Declined",
                    outcome="cancelled",
                    session_id=session.session_id or "",
                    session_title=session.title,
                    harness=harness,
                    workspace=session.workspace.name or str(session.workspace),
                )
                await finish(None)
                return
            answers.append(picked)
        result = tuple(answers)
        first_q = request.questions[0] if request.questions else None
        self._record_reply_history(
            dedup_key=f"wb-question:{session.session_id or session.key}:{pending.call_id}",
            kind="question",
            title=(first_q.title or first_q.text) if first_q is not None else "Question",
            prompt="\n\n".join(f"{q.title}\n{q.text}".strip() for q in request.questions),
            answer=_format_external_question_answers(request, result),
            outcome="answered",
            session_id=session.session_id or "",
            session_title=session.title,
            harness=harness,
            workspace=session.workspace.name or str(session.workspace),
        )
        await finish(result)
