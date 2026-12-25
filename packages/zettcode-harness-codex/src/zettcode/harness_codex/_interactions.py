"""Strict projections of Codex 0.174+ App Server requests into host interactions."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TypeAlias

from openai_codex.models import JsonObject, JsonValue

from zettcode.harness import (
    ApprovalDecision,
    ApprovalRequest,
    OpenOptions,
    QuestionOption,
    QuestionRequest,
    UserQuestion,
)

COMMAND = "item/commandExecution/requestApproval"
QUESTION = "item/tool/requestUserInput"
RequestId: TypeAlias = str | int


@dataclass(frozen=True, slots=True)
class _CommandReview:
    request: ApprovalRequest
    session_decision: bool  # The vendor offered acceptForSession alongside the literal accept.


@dataclass(frozen=True, slots=True)
class CommandReply:
    """A review reply plus a widening that may run only after the reply reaches the vendor."""

    result: JsonObject
    on_sent: Callable[[], None] | None = None


def request_id(value: JsonValue) -> RequestId | None:
    if isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable():
        return value
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


def _text(value: JsonValue, limit: int, *, multiline: bool = False) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.strip()
        and all(char.isprintable() or (multiline and char in "\n\t") for char in value)
    ):
        return value
    return None


def interaction(
    options: OpenOptions,
    ident: RequestId,
    method: str,
    params: JsonObject,
    *,
    full: bool = False,
    on_full: Callable[[], None] | None = None,
) -> Callable[[], Awaitable[JsonObject | CommandReply]] | None:
    # Type-tag the wire request ID so that e.g. 1 and "1" cannot denote the same host request.
    host_id = json.dumps(ident, ensure_ascii=True)
    if (
        method == COMMAND
        and (options.workspace_write or options.operator_approval)
        and options.request_approval is not None
        and not full
    ):
        if (review := _command(options.session_id, host_id, params)) is not None:
            return partial(_approve, options, review, on_full)
    if method == QUESTION and options.collaboration_mode == "plan" and options.request_question is not None:
        if (parsed := _questions(params)) is not None:
            ids, questions = parsed
            return partial(_answer, options, QuestionRequest(options.session_id, host_id, questions), ids)
    return None


def _command(session_id: str, ident: str, params: JsonObject) -> _CommandReview | None:
    # This endpoint also handles stdin, subcommands, network grants and persistent rules. Only
    # the vendor's plain command callback with an exact command and directory can be reviewed.
    if (
        params.keys()
        - {
            "threadId",
            "turnId",
            "itemId",
            "startedAtMs",
            "command",
            "cwd",
            "reason",
            "commandActions",
            "kind",
            "approvalId",
            "environmentId",
            "networkApprovalContext",
            "additionalPermissions",
            "proposedExecpolicyAmendment",
            "proposedNetworkPolicyAmendments",
            "availableDecisions",
        }
        or params.get("kind", "command") != "command"
        or params.get("environmentId") not in (None, "local")
    ):
        return None
    if any(
        params.get(key) is not None
        for key in ("approvalId", "networkApprovalContext", "additionalPermissions", "proposedNetworkPolicyAmendments")
    ):
        return None
    # An offered persistent execpolicy amendment is a separate vendor decision, never sent here.
    decisions = params.get("availableDecisions")
    if not isinstance(decisions, list) or "accept" not in decisions:
        return None
    command = _text(params.get("command"), 4096, multiline=True)
    cwd = _text(params.get("cwd"), 4096)
    reason = params.get("reason")
    if (
        command is None
        or cwd is None
        or not Path(cwd).is_absolute()
        or (reason is not None and _text(reason, 1024, multiline=True) is None)
    ):
        return None
    # Keep the scope literal and unabridged, not the server's best-effort commandActions summary.
    details = json.dumps({"command": command, "reason": reason}, ensure_ascii=True, indent=2)
    if len(details) > 4096:
        return None
    request = ApprovalRequest(session_id, ident, "Run one Codex command outside its normal sandbox", details, cwd)
    return _CommandReview(request, "acceptForSession" in decisions)


async def _approve(
    options: OpenOptions, review: _CommandReview, on_full: Callable[[], None] | None
) -> JsonObject | CommandReply:
    handler = options.request_approval
    assert handler is not None
    answer = await handler(review.request)
    if answer is ApprovalDecision.FULL:
        # The host confirmed Full access for this connection: accept this call and widen only after
        # the reply is committed and sent, never when the host revoked it before that write.
        return CommandReply(
            {"decision": "acceptForSession" if review.session_decision else "accept"},
            on_sent=on_full,
        )
    return {"decision": "accept" if answer is ApprovalDecision.ALLOW_ONCE else "decline"}


def _questions(params: JsonObject) -> tuple[tuple[str, ...], tuple[UserQuestion, ...]] | None:
    questions = params.get("questions")
    if (
        params.keys() - {"threadId", "turnId", "itemId", "isBlocking", "autoResolutionMs", "questions"}
        or params.get("isBlocking") is not True
        or params.get("autoResolutionMs") is not None
        or not isinstance(questions, list)
        or not 1 <= len(questions) <= 3
    ):
        return None
    ids: list[str] = []
    output: list[UserQuestion] = []
    for question in questions:
        if (
            not isinstance(question, dict)
            or question.keys() - {"id", "header", "question", "options", "isSecret", "isOther"}
            or question.get("isSecret", False) is not False
            or type(question.get("isOther", False)) is not bool
        ):
            return None
        id_ = _text(question.get("id"), 256)
        title = _text(question.get("header"), 100)
        text = _text(question.get("question"), 2048, multiline=True)
        if id_ is None or id_ in ids or title is None or text is None:
            return None
        raw = question.get("options")
        if raw is not None and (not isinstance(raw, list) or len(raw) > 12):
            return None
        options: list[QuestionOption] = []
        labels: set[str] = set()
        for option in raw or []:
            if not isinstance(option, dict) or option.keys() != {"label", "description"}:
                return None
            label = _text(option["label"], 100)
            description = option["description"]
            if (
                label is None
                or label in labels
                or not isinstance(description, str)
                or (description and _text(description, 1024, multiline=True) is None)
            ):
                return None
            options.append(QuestionOption(label, description))
            labels.add(label)
        ids.append(id_)
        output.append(
            UserQuestion(title, text, tuple(options), allow_text=not options or question.get("isOther") is True)
        )
    return tuple(ids), tuple(output)


async def _answer(options: OpenOptions, request: QuestionRequest, ids: tuple[str, ...]) -> JsonObject:
    handler = options.request_question
    assert handler is not None
    answers = await handler(request)
    if not isinstance(answers, tuple) or len(answers) != len(ids):
        return {"answers": {}}
    result: JsonObject = {}
    for id_, question, answer in zip(ids, request.questions, answers, strict=True):
        if isinstance(answer, str):
            if not question.allow_text or _text(answer, 4096, multiline=True) is None:
                return {"answers": {}}
            text = answer
        elif (
            isinstance(answer, tuple)
            and len(answer) == 1
            and type(answer[0]) is int
            and 0 <= answer[0] < len(question.options)
        ):
            text = question.options[answer[0]].label
        else:
            return {"answers": {}}
        result[id_] = {"answers": [text]}
    return {"answers": result}
