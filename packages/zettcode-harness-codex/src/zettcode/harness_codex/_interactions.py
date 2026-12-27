"""Strict projections of Codex 0.174+ App Server requests into host interactions."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TypeAlias

from openai_codex.generated.v2_all import RequestPermissionProfile
from openai_codex.models import JsonObject, JsonValue
from pydantic import ValidationError

from zettcode.harness import (
    ApprovalDecision,
    ApprovalRequest,
    OpenOptions,
    QuestionOption,
    QuestionRequest,
    UserQuestion,
)

COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"
QUESTION = "item/tool/requestUserInput"
RequestId: TypeAlias = str | int

_NETWORK_PROTOCOLS = frozenset({"http", "https", "socks5Tcp", "socks5Udp"})
_DETAILS_LIMIT = 4096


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


def _format_details(payload: dict[str, object]) -> str | None:
    details = json.dumps(payload, ensure_ascii=True, indent=2)
    if len(details) <= _DETAILS_LIMIT:
        return details
    compact = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return compact if len(compact) <= _DETAILS_LIMIT else None


def _network_context(value: JsonValue) -> dict[str, str] | None:
    if not isinstance(value, dict) or value.keys() != {"host", "protocol"}:
        return None
    host = _text(value.get("host"), 1024)
    protocol = value.get("protocol")
    if host is None or not isinstance(protocol, str) or protocol not in _NETWORK_PROTOCOLS:
        return None
    return {"host": host, "protocol": protocol}


def _additional_permissions(value: JsonValue) -> dict[str, object] | None:
    if not isinstance(value, dict) or value.keys() - {"fileSystem", "network"}:
        return None
    fs = value.get("fileSystem")
    if fs is not None and (not isinstance(fs, dict) or fs.keys() - {"entries", "globScanMaxDepth", "read", "write"}):
        return None
    net = value.get("network")
    if net is not None and (not isinstance(net, dict) or net.keys() - {"enabled"}):
        return None
    try:
        profile = RequestPermissionProfile.model_validate(value)
    except ValidationError:
        return None
    dumped = profile.model_dump(mode="json", by_alias=True, exclude_none=True)
    return dumped if dumped else None


def _normalize_file_changes(raw: list[JsonObject] | None) -> list[dict[str, object]] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= 64:
        return None
    normalized: list[dict[str, object]] = []
    for entry in raw:
        if not isinstance(entry, dict) or entry.keys() != {"path", "kind", "diff"}:
            return None
        path = _text(entry.get("path"), 4096)
        diff = entry.get("diff")
        kind = entry.get("kind")
        if path is None or not isinstance(diff, str) or len(diff) > _DETAILS_LIMIT or not isinstance(kind, dict):
            return None
        kind_type = kind.get("type")
        move_path: str | None = None
        if kind_type in ("add", "delete"):
            if kind.keys() != {"type"}:
                return None
        elif kind_type == "update":
            if kind.keys() - {"type", "move_path"}:
                return None
            raw_move = kind.get("move_path")
            if raw_move is not None:
                move_path = _text(raw_move, 4096)
                if move_path is None:
                    return None
        else:
            return None
        item: dict[str, object] = {"path": path, "kind": kind_type, "diff": diff}
        if move_path is not None:
            item["move_path"] = move_path
        normalized.append(item)
    return normalized


def interaction(
    options: OpenOptions,
    ident: RequestId,
    method: str,
    params: JsonObject,
    *,
    full: bool = False,
    on_full: Callable[[], None] | None = None,
    file_changes: list[JsonObject] | None = None,
) -> Callable[[], Awaitable[JsonObject | CommandReply]] | None:
    # Type-tag the wire request ID so that e.g. 1 and "1" cannot denote the same host request.
    host_id = json.dumps(ident, ensure_ascii=True)
    if (
        method in (COMMAND, FILE_CHANGE)
        and (options.workspace_write or options.operator_approval)
        and options.request_approval is not None
        and not full
    ):
        review = (
            _command(options.session_id, host_id, params)
            if method == COMMAND
            else _file_change(options.session_id, host_id, params, file_changes)
        )
        if review is not None:
            return partial(_approve, options, review, on_full)
    if method == QUESTION and options.collaboration_mode == "plan" and options.request_question is not None:
        if (parsed := _questions(params)) is not None:
            ids, questions = parsed
            return partial(_answer, options, QuestionRequest(options.session_id, host_id, questions), ids)
    return None


def _command(session_id: str, ident: str, params: JsonObject) -> _CommandReview | None:
    # This endpoint also handles stdin and subcommand callbacks. Only local command callbacks
    # with an exact command, directory, and validated optional network/permission scope can be reviewed.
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
        or params.get("approvalId") is not None
    ):
        return None
    # Offered persistent execpolicy or network-policy amendments are separate vendor decisions, never sent here.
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
    network_raw = params.get("networkApprovalContext")
    network_ctx = None if network_raw is None else _network_context(network_raw)
    if network_raw is not None and network_ctx is None:
        return None
    perms_raw = params.get("additionalPermissions")
    extra_perms = None if perms_raw is None else _additional_permissions(perms_raw)
    if perms_raw is not None and extra_perms is None:
        return None
    # Keep the scope literal and unabridged, not the server's best-effort commandActions summary.
    payload: dict[str, object] = {"command": command, "reason": reason}
    if network_ctx is not None:
        payload["networkApprovalContext"] = network_ctx
    if extra_perms is not None:
        payload["additionalPermissions"] = extra_perms
    details = _format_details(payload)
    if details is None:
        return None
    if network_ctx is not None and extra_perms is not None:
        action = "Run one Codex command with network and additional permissions"
    elif network_ctx is not None:
        action = "Run one Codex command with network access"
    elif extra_perms is not None:
        action = "Run one Codex command with additional permissions"
    else:
        action = "Run one Codex command outside its normal sandbox"
    request = ApprovalRequest(
        session_id,
        ident,
        action,
        details,
        cwd,
        reason=reason if isinstance(reason, str) else None,
    )
    return _CommandReview(request, "acceptForSession" in decisions)


def _file_change(
    session_id: str,
    ident: str,
    params: JsonObject,
    file_changes: list[JsonObject] | None,
) -> _CommandReview | None:
    if params.keys() - {"threadId", "turnId", "itemId", "startedAtMs", "reason", "grantRoot"}:
        return None
    reason = params.get("reason")
    if reason is not None and _text(reason, 1024, multiline=True) is None:
        return None
    grant_root = params.get("grantRoot")
    if grant_root is not None and _text(grant_root, 4096) is None:
        return None
    changes = _normalize_file_changes(file_changes)
    if changes is None:
        return None
    payload: dict[str, object] = {"changes": changes, "reason": reason}
    if grant_root is not None:
        payload["grantRoot"] = grant_root
    details = _format_details(payload)
    if details is None:
        return None
    action = (
        "Apply one Codex file change with root write grant" if grant_root is not None else "Apply one Codex file change"
    )
    request = ApprovalRequest(
        session_id,
        ident,
        action,
        details,
        work_dir=None,
        reason=reason if isinstance(reason, str) else None,
    )
    return _CommandReview(request, session_decision=True)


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
