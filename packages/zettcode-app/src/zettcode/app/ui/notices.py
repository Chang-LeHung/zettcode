"""The shell's notices: approvals, toasts, and the usage mirror.

These are the small things shown beside the conversation — a suspended shell
command waiting for a decision, a one-line confirmation, the token counters the
status line reads. They live together because they write to the same places: a
screen, the status line, and the transcript.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest, QuestionAnswer, QuestionRequest
from zettcode.plugin_api.commands import CommandUi
from zettcode.presenters.text import terminal_safe
from zettcode.sdk.types import Usage
from zettcode.tui import Anchor, Overlay, OverlaySlot, Rect, Screen, Toast, walk
from zettcode.tui.core.geometry import Constraints

from .shell import APPROVAL_ROWS, ASK_SCREEN, PAGE_SCREEN, TOAST_SCREEN, ShellState
from .widgets import ApprovalChoice, ApprovalPage, AskUserPage, bottom_panel

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.events import ApprovalRequested, QuestionAsked


class _Notice(Overlay):
    """A toast that keeps clear of an open approval panel, on every layout.

    The panel's top edge moves with the terminal size, so the anchor is resolved
    when this layer is laid out rather than once when the toast was pushed: an
    offset remembered from the old size lands the toast inside the scope after a
    resize, over rows the reader has not read. A panel that starts higher than
    the toast is tall has nowhere to put it, and it stays on the bottom corner —
    where the panel credits no scope row and takes no positive answer until the
    toast is gone.
    """

    def __init__(self, toast: Toast, panel_top: Callable[[], int | None]) -> None:
        """Keep the toast and the reader the panel's current top row."""
        super().__init__([OverlaySlot(toast, _corner())])
        self.toast = toast
        self.panel_top = panel_top

    def layout(self, rect: Rect) -> None:
        """Resolve the anchor against the panel as it is now, then place the toast."""
        top = self.panel_top()
        rows = self.toast.measure(Constraints.unbounded()).height
        clear = top - rect.height if top is not None and top >= rows else None
        self.slots = (OverlaySlot(self.toast, _corner(clear)),)
        super().layout(rect)


def _corner(offset_y: int | None = None) -> Anchor:
    """Return the bottom-right anchor a notice sits at, or the one that clears a panel."""
    return Anchor(horizontal="end", vertical="end", offset_x=-1, offset_y=-1 if offset_y is None else offset_y)


def _format_approval_choice(choice: ApprovalChoice) -> tuple[str, str]:
    """Return ``(answer_text, outcome)`` for one native shell approval choice."""
    if choice is ApprovalChoice.ABORT:
        return "Denied", "denied"
    if choice is ApprovalChoice.ALWAYS:
        return "Always allow", "allowed_remembered"
    if choice is ApprovalChoice.RUN_SAFE:
        return "Sandbox (safe)", "allowed_safe"
    if choice is ApprovalChoice.RUN_AUTO:
        return "Full access", "full_access"
    return "Allowed once", "allowed"


def _format_approval_decision(decision: ApprovalDecision) -> tuple[str, str]:
    """Return ``(answer_text, outcome)`` for one external harness approval decision."""
    if decision is ApprovalDecision.DENY:
        return "Denied", "denied"
    if decision is ApprovalDecision.FULL:
        return "Full access", "full_access"
    return "Allowed once", "allowed"


def _format_external_question_answers(request: QuestionRequest, answers: tuple[QuestionAnswer, ...]) -> str:
    """Render one or more external harness question answers into a readable summary string."""
    parts: list[str] = []
    for question, ans in zip(request.questions, answers, strict=False):
        if isinstance(ans, str):
            text = terminal_safe(ans).strip() or "(empty)"
        else:
            labels = [
                terminal_safe(question.options[idx].label).strip()
                if 0 <= idx < len(question.options)
                else f"#{idx + 1}"
                for idx in ans
            ]
            text = ", ".join(labels) if labels else "(no selection)"
        if len(request.questions) > 1 and question.title:
            parts.append(f"{terminal_safe(question.title).strip()}: {text}")
        else:
            parts.append(text)
    return " · ".join(parts) if parts else "(answered)"


class NoticesMixin(CommandUi, ShellState):
    """Show approvals, toasts, and the usage counters."""

    #: The primary session's ask screen, so a finished run closes only its own panel.
    _ask_screen: Screen | None

    def _usage_updated(self, snapshot: Usage, session_id: str) -> None:
        """Mirror the usage extension's cumulative counters into the status line.

        Only this session's: a subagent works in a session of its own, and its
        totals describe a conversation this shell never sent. Painting them here
        would show another context's size as this one's.
        """
        if session_id != self.client.session.id:
            return
        model = self.model
        if model is not None and snapshot.context_tokens >= model.context_window:
            snapshot = replace(snapshot, context_tokens=self._usage.context_tokens)
            self._remeasure_context_later()
        if not self._visible_is_primary():
            if self._workbench is not None and self._primary_session_key is not None:
                if (primary := self._workbench.sessions.get(self._primary_session_key)) is not None:
                    primary.usage = snapshot
            return
        self._usage = snapshot
        self._sync_messaging()  # update the roster after each model call, not only at the end of the turn
        self.app.invalidate()

    def _approval_requested(self, event: ApprovalRequested) -> None:
        """Show the approval panel for one pending shell command.

        The panel is an :class:`ApprovalPage` in a bottom strip: the question,
        the command with its shell highlighting, and the numbered choices, so
        the transcript above stays readable while the command is reviewed.
        """
        if not self._visible_is_primary():
            self._park_primary_approval(event)
            return
        page = ApprovalPage(
            event.command,
            on_choice=lambda choice: self._respond(event, choice),
            remember_supported=event.remember_supported,
            permission=self.client.permission,
            work_dir=event.work_dir,
        )
        panel = bottom_panel(page, rows=APPROVAL_ROWS)
        self.app.push_screen(Screen(panel, name=PAGE_SCREEN, modal=True))

    def _respond(self, event: ApprovalRequested, choice: ApprovalChoice) -> None:
        """Dismiss the panel and answer the suspended agent run.

        Args:
            event: The request the decision answers.
            choice: What the user picked; ``safe`` and ``auto`` also move the
                permission level up a rung, which is the same change ``/permission``
                makes — including that the session remembers it.
        """
        self.close_page()
        try:
            if choice is ApprovalChoice.ABORT:
                event.deny()
            else:
                event.approve(remember=choice is ApprovalChoice.ALWAYS)
        except Exception as error:
            self.transcript.error(f"approval failed: {error}")
        else:
            if choice is ApprovalChoice.RUN_SAFE:
                self.change_permission("safe")
            elif choice is ApprovalChoice.RUN_AUTO:
                self.change_permission("full")
            answer_text, outcome = _format_approval_choice(choice)
            first_line = event.command.strip().splitlines()[0] if event.command.strip() else "Shell command"
            self._record_reply_history(
                dedup_key=f"wb-approval:{event.session_id}:{event.call_id}",
                kind="approval",
                title=first_line,
                prompt=event.command,
                answer=answer_text,
                outcome=outcome,
                session_id=event.session_id,
                session_title=self._session_title or "",
                workspace=self.client.workspace.name or str(self.client.workspace),
            )
        self.app.invalidate()

    async def _foreground_approval(
        self,
        harness: str,
        request: ApprovalRequest,
        capability: ApprovalCapability,
        *,
        is_current: Callable[[], bool],
        codex: bool,
    ) -> ApprovalDecision:
        """Suspend one vendor escalation without emitting a native permission answer."""
        from .widgets.harness_approval_page import HarnessApprovalPage, painted_over

        tui = self.app

        def live() -> bool:
            return self.app is tui and tui.presenting and is_current() and self._visible_is_primary()

        def top_interactive() -> Screen:
            return next(screen for screen in reversed(tui.screens) if screen.interactive)

        if self.app is not tui or not tui.presenting or not is_current():
            return ApprovalDecision.DENY
        if not self._visible_is_primary():
            park = getattr(self, "_park_primary_external_approval", None)
            if callable(park):
                return await park(harness, request, capability, is_current=is_current)
            return ApprovalDecision.DENY
        if top_interactive() is not tui.screens.base:
            self.transcript.notice("External approval denied because another panel is open.")
            return ApprovalDecision.DENY
        answer: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        dismissed = False

        def respond(decision: ApprovalDecision) -> None:
            nonlocal dismissed
            # While the panel is still visible, a dismissal wins over Enter.
            if codex and decision is ApprovalDecision.DENY:
                dismissed = True
            if not answer.done():
                answer.set_result(decision if live() and top_interactive() is screen else ApprovalDecision.DENY)

        page = HarnessApprovalPage(
            harness,
            request,
            capability,
            on_answer=respond,
            formatted_details=codex,
            # A toast lets keys through to what it covers, so the page has to
            # know when something is painted over it: `screen` is bound before
            # any key can arrive, and `notify` keeps its toast above the panel.
            occluded=lambda: painted_over(tui.screens, screen, page.rect),
        )
        # The same compact panel the question route uses: the scope scrolls
        # inside it, so the conversation it interrupts stays readable above.
        screen = Screen(page.panel(), name=PAGE_SCREEN, modal=True)
        try:
            tui.push_screen(screen)
            decision = await answer
            resolved = decision if not dismissed and live() and top_interactive() is screen else ApprovalDecision.DENY
            answer_text, outcome = _format_approval_decision(resolved)
            self._record_reply_history(
                dedup_key=f"wb-approval:{request.session_id}:{request.request_id}",
                kind="approval",
                title=request.action or (request.details.splitlines()[0] if request.details else "Tool approval"),
                prompt=request.details,
                answer=answer_text,
                outcome=outcome,
                session_id=request.session_id,
                session_title=self._session_title or "",
                harness=harness,
                workspace=self.client.workspace.name or str(self.client.workspace),
            )
            return resolved
        finally:
            answer.cancel()
            if top_interactive() is screen:
                while tui.screens.top is not screen and tui.screens.top.name == TOAST_SCREEN:
                    tui.pop_screen()
                if tui.screens.top is screen:
                    tui.pop_screen()

    async def _foreground_question(
        self, harness: str, request: QuestionRequest, *, is_current: Callable[[], bool], codex: bool
    ) -> tuple[QuestionAnswer, ...] | None:
        """Read a local batch in order; return nothing unless all pages are answered."""
        from .widgets.live_question_page import LiveQuestionPage

        tui = self.app

        def live() -> bool:
            return self.app is tui and tui.presenting and is_current() and self._visible_is_primary()

        def top_interactive() -> Screen:
            return next(screen for screen in reversed(tui.screens) if screen.interactive)

        if self.app is not tui or not tui.presenting or not is_current():
            return None
        if not self._visible_is_primary():
            park = getattr(self, "_park_primary_external_question", None)
            if callable(park):
                return await park(harness, request, is_current=is_current)
            return None
        if top_interactive() is not tui.screens.base:
            self.transcript.notice("External question declined because another panel is open.")
            tui.invalidate()
            return None

        async def show(index: int) -> QuestionAnswer | None:
            question = request.questions[index]
            answer: asyncio.Future[QuestionAnswer | None] = asyncio.get_running_loop().create_future()
            dismissed = False

            def respond(value: QuestionAnswer | None) -> None:
                nonlocal dismissed
                if codex and value is None:
                    dismissed = True
                if not answer.done():
                    answer.set_result(value if live() and top_interactive() is screen else None)

            labels = tuple(terminal_safe(option.label).replace("\n", "�") for option in question.options)
            prompt = [
                f"{terminal_safe(harness)} · Question {index + 1}/{len(request.questions)}",
                terminal_safe(question.title),
                terminal_safe(question.text),
            ]
            if labels:
                prompt.extend(("", "Options:"))
            for number, (label, option) in enumerate(zip(labels, question.options, strict=True), 1):
                description = terminal_safe(option.description)
                prompt.append(f"{number}. {label}" + (f" — {description}" if description else ""))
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
                value = await answer
                return value if not dismissed and live() and top_interactive() is screen else None
            finally:
                answer.cancel()
                if top_interactive() is screen:
                    while tui.screens.top is not screen and tui.screens.top.name == TOAST_SCREEN:
                        tui.pop_screen()
                    if tui.screens.top is screen:
                        tui.pop_screen()

        answers: list[QuestionAnswer] = []
        for index in range(len(request.questions)):
            if not live() or top_interactive() is not tui.screens.base:
                return None
            answer = await show(index)
            if answer is None:
                first_q = request.questions[0] if request.questions else None
                self._record_reply_history(
                    dedup_key=f"wb-question:{request.session_id}:{request.request_id}",
                    kind="question",
                    title=(first_q.title or first_q.text) if first_q is not None else "Question",
                    prompt="\n\n".join(f"{q.title}\n{q.text}".strip() for q in request.questions),
                    answer="Declined",
                    outcome="cancelled",
                    session_id=request.session_id,
                    session_title=self._session_title or "",
                    harness=harness,
                    workspace=self.client.workspace.name or str(self.client.workspace),
                )
                return None
            answers.append(answer)
        result = tuple(answers)
        first_q = request.questions[0] if request.questions else None
        self._record_reply_history(
            dedup_key=f"wb-question:{request.session_id}:{request.request_id}",
            kind="question",
            title=(first_q.title or first_q.text) if first_q is not None else "Question",
            prompt="\n\n".join(f"{q.title}\n{q.text}".strip() for q in request.questions),
            answer=_format_external_question_answers(request, result),
            outcome="answered",
            session_id=request.session_id,
            session_title=self._session_title or "",
            harness=harness,
            workspace=self.client.workspace.name or str(self.client.workspace),
        )
        return result

    # -- questions from the model -------------------------------------------
    def _ask_requested(self, question: QuestionAsked) -> None:
        """Show the panel for one question the model is waiting on.

        The run is suspended until the panel answers, so this is a modal layer
        like the approval prompt: the question, its options, and the answer line
        stay on screen while the conversation above them is read. One response
        may carry several questions; they queue behind the one on screen and are
        asked in turn, because each suspends the same run.
        """
        if not self._visible_is_primary():
            self._park_primary_question(question)
            return
        if not self._asks:
            self._ask_total = 0
        self._asks.append(question)
        self._ask_total += 1
        if len(self._asks) == 1:
            self._dismiss_completions()
            self._show_ask()
        else:
            self.transcript.notice(f"the model asked another question; {len(self._asks) - 1} waiting behind this one")

    def _show_ask(self) -> None:
        """Put the question at the head of the queue on screen."""
        question = self._asks[0]
        page = AskUserPage(
            question,
            on_answer=lambda answer: self._answer_ask(question, answer),
            on_cancel=lambda: self._cancel_ask(question),
            position=lambda: (self._ask_total - len(self._asks) + 1, self._ask_total),
        )
        # Re-measure on edits and terminal resizes instead of pinning the opening height.
        panel = Overlay([OverlaySlot(page, Anchor(horizontal="stretch", vertical="end"))])
        screen = Screen(panel, name=ASK_SCREEN, modal=True)
        self._ask_screen = screen
        self.app.push_screen(screen)
        self.app.invalidate()

    def _answer_ask(self, question: QuestionAsked, answer: str) -> None:
        """Send the reader's answer to the suspended tool call, then ask the next."""
        self._forget_ask(question)
        self.close_page()
        self._ask_screen = None
        try:
            question.answer(answer)
        except Exception as error:
            self.transcript.error(f"answer failed: {error}")
        else:
            first_line = question.question.strip().splitlines()[0] if question.question.strip() else "Question"
            self._record_reply_history(
                dedup_key=f"wb-question:{question.session_id}:{question.call_id}",
                kind="question",
                title=first_line,
                prompt=question.question,
                answer=answer,
                outcome="answered",
                session_id=question.session_id,
                session_title=self._session_title or "",
                workspace=self.client.workspace.name or str(self.client.workspace),
            )
        self._next_ask()

    def _cancel_ask(self, question: QuestionAsked) -> None:
        """Decline the question, closing the panel that asked it."""
        self._forget_ask(question)
        self.close_page()
        self._ask_screen = None
        try:
            question.decline()
        except Exception as error:
            self.transcript.error(f"cancel failed: {error}")
        else:
            self.transcript.notice("question declined; the model was told")
            first_line = question.question.strip().splitlines()[0] if question.question.strip() else "Question"
            self._record_reply_history(
                dedup_key=f"wb-question:{question.session_id}:{question.call_id}",
                kind="question",
                title=first_line,
                prompt=question.question,
                answer="Declined",
                outcome="cancelled",
                session_id=question.session_id,
                session_title=self._session_title or "",
                workspace=self.client.workspace.name or str(self.client.workspace),
            )
        self._next_ask()

    def _forget_ask(self, question: QuestionAsked) -> None:
        """Drop one question from the pending list, if it is still in it."""
        if question in self._asks:
            self._asks.remove(question)

    def _next_ask(self) -> None:
        """Show the question that was waiting behind the one just answered."""
        if self._asks:
            self._show_ask()
        else:
            self._ask_total = 0

    def _drop_ask(self) -> None:
        """Close the question panels a finished run left behind, with no answer.

        Nothing is emitted: the request that asked is already over, and the
        runtime has dropped its pending route, so an answer would go nowhere.
        Only the primary session's own ask screen is closed; a secondary
        session's question panel belongs to its own driver.
        """
        self._asks.clear()
        self._ask_total = 0
        screen = self._ask_screen
        self._ask_screen = None
        if screen is not None:
            while (
                self.app.screens.top is not screen
                and self.app.screens.top.name == TOAST_SCREEN
                and len(self.app.screens) > 1
            ):
                self.app.pop_screen()
            if self.app.screens.top is screen:
                self.app.pop_screen()

    def notify(self, message: str, *, level: str = "info") -> None:
        """Show a toast, replacing any toast that is still on screen.

        A notice never covers an approval panel: the rows a decision is made on
        are the panel's last ones, so while one is open the toast rests on the
        panel's top edge — and it is placed again on every layout, because a
        resize moves that edge. A panel with no room above itself leaves the
        toast where it is, and the panel then credits no row of its scope and
        takes no positive answer while it is covered (H53).

        Args:
            message: Text shown in the toast.
            level: Colour key understood by ``Toast``.
        """
        while len(self.app.screens) > 1 and self.app.screens.top.name == TOAST_SCREEN:
            self.app.pop_screen()
        toast = Toast(message, level=level, duration=2)
        # A paint-only layer: the toast shows over the shell but must not take
        # input, or scrolling the transcript under it would stop working.
        self.app.push_screen(Screen(_Notice(toast, self._approval_top), name=TOAST_SCREEN, interactive=False))

    def _approval_top(self) -> int | None:
        """Return the row an open approval panel starts on, or ``None`` when none is open."""
        from .widgets.harness_approval_page import HarnessApprovalPage

        page = next((layer for layer in reversed(self.app.screens) if layer.interactive), None)
        approval = (
            next((widget for widget in walk(page.widget) if isinstance(widget, HarnessApprovalPage)), None)
            if page is not None
            else None
        )
        return None if approval is None or approval.rect.empty else approval.rect.y

    def markdown(self, text: str) -> None:
        """Append Markdown to the primary transcript, parsed like an answer."""
        getattr(self, "_primary_transcript", self.transcript).markdown(text)

    def notice(self, text: str) -> None:
        """Append a muted one-line remark to the primary transcript."""
        getattr(self, "_primary_transcript", self.transcript).notice(text)

    def warning(self, text: str) -> None:
        """Append a one-line warning to the primary transcript."""
        getattr(self, "_primary_transcript", self.transcript).warning(text)

    def error(self, text: str) -> None:
        """Append a one-line failure, painted as an error, to the primary transcript."""
        getattr(self, "_primary_transcript", self.transcript).error(text)
