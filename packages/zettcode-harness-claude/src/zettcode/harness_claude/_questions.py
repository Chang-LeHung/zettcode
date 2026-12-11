"""Claude SDK's question callback, isolated from tool approvals."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any
from unicodedata import category

from claude_agent_sdk.types import PermissionResult, PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from zettcode.harness import QuestionAnswer, QuestionHandler, QuestionOption, QuestionRequest, UserQuestion

QUESTION_TOOL = "AskUserQuestion"
_RESERVED_ANSWERS = {"[No preference]", "(notes only)"}


def _text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and bool(value.strip())
        and all(char in "\n\t" or category(char) not in {"Cc", "Cs"} for char in value)
    )


def _parse_questions(arguments: dict[str, Any]) -> tuple[UserQuestion, ...] | None:
    # Internal confirmations come through the same SDK hook, but carry metadata/source and a confirm_ ID.
    # Accept only the plain question tool's input. Rich previews and text/number widgets are not rendered here.
    if arguments.keys() - {"questions", "title"}:
        return None
    title = arguments.get("title")
    if "title" in arguments and (not isinstance(title, str) or not _text(title, 120) or not title.isprintable()):
        return None
    rows = arguments.get("questions")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        return None
    questions: list[UserQuestion] = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"question", "header", "options", "multiSelect", "kind"}:
            return None
        text, header, options = row.get("question"), row.get("header"), row.get("options")
        multi = row.get("multiSelect", False)
        if (
            not isinstance(text, str)
            or not _text(text, 4096)
            or text in {question.text for question in questions}
            or not isinstance(header, str)
            or not _text(header, 120)
            or not header.isprintable()
            or not isinstance(options, list)
            or not 2 <= len(options) <= 4
            or type(multi) is not bool
            or row.get("kind", "choice") != "choice"
        ):
            return None
        items: list[QuestionOption] = []
        for option in options:
            if not isinstance(option, dict) or option.keys() - {"label", "description"}:
                return None
            label, description = option.get("label"), option.get("description", "")
            if (
                not isinstance(label, str)
                or not _text(label, 100)
                or not label.isprintable()
                or label.strip() in _RESERVED_ANSWERS
                or (multi and "," in label)
                or label in {item.label for item in items}
                or not isinstance(description, str)
                or (description != "" and not _text(description, 4096))
            ):
                return None
            items.append(QuestionOption(label, description))
        heading = f"{title} — {header}" if title else header
        questions.append(UserQuestion(heading, text, tuple(items), multi))
    return tuple(questions)


def _answer(question: UserQuestion, answer: QuestionAnswer) -> str | None:
    if isinstance(answer, str):
        return answer if _text(answer, 4096) and answer.strip() not in _RESERVED_ANSWERS else None
    if (
        not isinstance(answer, tuple)
        or not 1 <= len(answer) <= (len(question.options) if question.multi_select else 1)
        or any(type(index) is not int or not 0 <= index < len(question.options) for index in answer)
        or len(set(answer)) != len(answer)
    ):
        return None
    return ", ".join(question.options[index].label for index in answer)


class ClaudeQuestions:
    def __init__(self, session_id: str, present: QuestionHandler) -> None:
        self.session_id = session_id
        self.present = present
        self.turn: object | None = None
        self.seen: set[str] = set()
        self.pending: asyncio.Task[tuple[QuestionAnswer, ...] | None] | None = None

    def end_turn(self) -> None:
        self.turn = None
        if self.pending is not None:
            self.pending.cancel()

    async def can_use_tool(
        self, name: str, arguments: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        denial = PermissionResultDeny(message="No user answer recorded. Only plain AskUserQuestion is supported.")
        turn = self.turn
        request_id = context.tool_use_id
        if (
            turn is None
            or self.pending is not None
            or name != QUESTION_TOOL
            or not isinstance(request_id, str)
            or not _text(request_id, 256)
            or not request_id.isprintable()
            or request_id.startswith("confirm_")
            or request_id in self.seen
            or context.agent_id is not None
            or context.blocked_path is not None
            or context.decision_reason is not None
            or context.suggestions
            or not isinstance(arguments, dict)
            or (questions := _parse_questions(arguments)) is None
        ):
            return denial
        self.seen.add(request_id)
        original = deepcopy(arguments)
        task = self.pending = asyncio.create_task(
            self._present(QuestionRequest(self.session_id, request_id, questions))
        )
        try:
            # SDK cancellation must propagate: it sends no reply for a vendor-withdrawn request.
            await asyncio.wait((task,))
            if task.cancelled() or self.turn is not turn:
                return denial
            answers = task.result()
            if not isinstance(answers, tuple) or len(answers) != len(questions):
                return denial
            encoded: dict[str, str] = {}
            for question, answer in zip(questions, answers, strict=True):
                value = _answer(question, answer)
                if value is None:
                    return denial
                encoded[question.text] = value
            # The SDK uses the same envelope as permission prompts, but this delivers only question answers.
            return PermissionResultAllow(updated_input={**original, "answers": encoded})
        except Exception:  # noqa: BLE001 - a failed presenter never supplies an answer
            return denial
        finally:
            try:
                if not task.done():
                    task.cancel()
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            finally:
                self.pending = None

    async def _present(self, request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
        return await self.present(request)
