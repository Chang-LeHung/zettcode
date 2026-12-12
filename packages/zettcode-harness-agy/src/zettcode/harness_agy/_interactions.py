"""Codecs for AGY's native interactions. The caller owns session, tool and turn binding."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, TypeGuard
from unicodedata import category

from zettcode.harness import ApprovalRequest, QuestionAnswer, QuestionOption, QuestionRequest, UserQuestion

_LIMIT = 4096  # Host approval details, broker question body and literal answer bounds.
_CALL_FIELDS = {"toolCallId", "name", "args", "rawInput", "kind", "title", "status", "sessionUpdate"}
_OPTION_IDS = {"allow_once": "allow", "reject_once": "deny"}


def _text(value: object, limit: int = _LIMIT) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and bool(value.strip())
        and all(char in "\n\t" or category(char) not in {"Cc", "Cs"} for char in value)
    )


def _label(value: object, limit: int) -> bool:
    return isinstance(value, str) and value.isprintable() and _text(value, limit)


def _json_value(value: Any, depth: int = 0) -> bool:
    # Reject values json.dumps would coerce, and bound recursion on malformed inputs.
    if depth > 32:
        return False
    if type(value) is dict:
        return all(type(key) is str and _json_value(item, depth + 1) for key, item in value.items())
    if type(value) is list:
        return all(_json_value(item, depth + 1) for item in value)
    return value is None or type(value) in (str, bool, int, float)


def _literal(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=sort_keys)


def approval(request_id: str, host_session_id: str, params: dict[str, Any]) -> tuple[ApprovalRequest, str, str] | None:
    """Describe a residual escalation, returning the request and its allow/deny IDs, never a decision."""
    if params.keys() - {"sessionId", "toolCall", "options", "_meta"}:
        return None
    call, options = params.get("toolCall"), params.get("options")
    if (
        not isinstance(call, dict)
        or not _CALL_FIELDS <= call.keys() <= _CALL_FIELDS | {"locations", "_meta"}
        or not _label(call["toolCallId"], 256)
        or not _label(call["name"], 100)
        or not _label(call["kind"], 100)
        or not _text(call["title"])
        or call["status"] not in ("pending", "in_progress")
        or call["sessionUpdate"] not in ("tool_call", "tool_call_update")
        or not isinstance(call["args"], dict)
        or not isinstance(call["rawInput"], dict)
        or ("locations" in call and not isinstance(call["locations"], list))
        or ("_meta" in call and not isinstance(call["_meta"], dict))
        or ("_meta" in params and not isinstance(params["_meta"], dict))
        or not isinstance(options, list)
        or len(options) != 2
    ):
        return None
    seen: set[str] = set()
    for option in options:
        if not isinstance(option, dict) or option.keys() - {"kind", "optionId", "name"}:
            return None
        kind = option.get("kind")
        if (
            not isinstance(kind, str)
            or kind not in _OPTION_IDS
            or kind in seen
            or option.get("optionId") != _OPTION_IDS[kind]
            or ("name" in option and not _label(option["name"], 100))
        ):
            return None
        seen.add(kind)

    if not _json_value(params):
        return None
    try:
        # Compare JSON types as well as values (Python considers True and 1 equal). Keep both originals
        # and all reported scope in the display; key ordering isn't a disagreement.
        if _literal(call["args"], sort_keys=True) != _literal(call["rawInput"], sort_keys=True):
            return None
        details = (
            "Effective cwd: not provided by AGY\n"
            "Effective sandbox disposition: not provided by AGY\n"
            f"AGY permission request: {_literal(params)}"
        )
    except (ValueError, OverflowError):
        return None
    if len(details) > _LIMIT:
        return None
    # AGY does not report effective execution context in this shape. Neither a location nor the
    # workspace, launch flags, or tool arguments establish the effective cwd or sandbox disposition.
    return ApprovalRequest(host_session_id, request_id, call["name"], details), "allow", "deny"


@dataclass(frozen=True, slots=True)
class _Field:
    key: str
    values: tuple[str, ...]
    other: str | None
    multiple: bool


@dataclass(frozen=True, slots=True)
class Form:
    request: QuestionRequest
    _fields: tuple[_Field, ...]

    def answer(self, answers: tuple[QuestionAnswer, ...] | None) -> dict[str, Any]:
        """Encode only complete, explicitly supplied answers to this parsed form."""
        if not isinstance(answers, tuple) or len(answers) != len(self._fields):
            return {"action": "decline"}
        content: dict[str, str | list[str]] = {}
        for field, answer in zip(self._fields, answers, strict=True):
            if isinstance(answer, str):
                if field.other is None or not _text(answer):
                    return {"action": "decline"}
                content[field.other] = answer
            elif (
                isinstance(answer, tuple)
                and 1 <= len(answer) <= (len(field.values) if field.multiple else 1)
                and all(type(index) is int and 0 <= index < len(field.values) for index in answer)
                and len(set(answer)) == len(answer)
            ):
                content[field.key] = (
                    [field.values[index] for index in answer] if field.multiple else field.values[answer[0]]
                )
            else:
                return {"action": "decline"}
        return {"action": "accept", "content": content}


def _options(row: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    values: list[str] = []
    labels: list[str] = []
    common = {"type", "title", "description"}
    if row.get("type") == "string" and row.keys() <= common | {"oneOf"}:
        choices = row.get("oneOf")
        if not isinstance(choices, list) or not 1 <= len(choices) <= 12:
            return None
        for ordinal, item in enumerate(choices, 1):
            if not isinstance(item, dict) or item.keys() != {"const", "title"}:
                return None
            value, label = item["const"], item["title"]
            # Native AskUser reports one-based ordinals. The label alone must never conceal arbitrary submitted text.
            if value != str(ordinal) or not _label(label, 100):
                return None
            values.append(value)
            labels.append(label)
    elif row.get("type") == "array" and row.keys() <= common | {"items"}:
        items = row.get("items")
        if not isinstance(items, dict) or items.keys() != {"type", "enum"} or items["type"] != "string":
            return None
        values = items["enum"]
        if not isinstance(values, list) or not 1 <= len(values) <= 12 or not all(_label(v, 100) for v in values):
            return None
        labels = values
    if not values or len(set(values)) != len(values) or len(set(labels)) != len(labels):
        return None
    return tuple(values), tuple(labels)


def question(request_id: str, host_session_id: str, params: dict[str, Any]) -> Form | None:
    """Translate the native form subset, not auth URLs, arbitrary schemas or tool approvals."""
    if (
        params.keys() - {"sessionId", "toolCallId", "mode", "message", "requestedSchema"}
        or params.get("mode") != "form"
    ):
        return None
    message, schema = params.get("message"), params.get("requestedSchema")
    if (
        not _text(message)
        or not isinstance(schema, dict)
        or schema.keys() - {"type", "properties", "required", "additionalProperties"}
        or schema.get("type") != "object"
        or ("additionalProperties" in schema and schema["additionalProperties"] is not False)
    ):
        return None
    properties, required = schema.get("properties"), schema.get("required", [])
    if (
        not isinstance(properties, dict)
        or not properties
        or not all(_label(key, 100) and isinstance(row, dict) for key, row in properties.items())
        or not isinstance(required, list)
        or not all(isinstance(key, str) and key in properties and not key.endswith("_other") for key in required)
        or len(set(required)) != len(required)
    ):
        return None
    primary = {key: row for key, row in properties.items() if not key.endswith("_other")}
    if not primary or any(key.endswith("_other") and key[:-6] not in primary for key in properties):
        return None
    fields: list[_Field] = []
    questions: list[UserQuestion] = []
    total = len(primary)
    for number, (key, row) in enumerate(primary.items(), 1):
        choices = _options(row)
        title = row.get("title", key)
        prefix = len(f"{number}/{total} · ") if total > 1 else 0  # Broker batch title prefix.
        if choices is None or not _label(title, 120 - prefix):
            return None
        body = message
        if "description" in row:
            if not _text(row["description"]):
                return None
            body += f"\n\n{row['description']}"
        other = f"{key}_other"
        text_key = None
        if other in properties:
            companion = properties[other]
            if (
                companion.keys() - {"type", "title", "description"}
                or companion.get("type") != "string"
                or not _label(companion.get("title", other), 120)
                or ("description" in companion and not _text(companion["description"]))
            ):
                return None
            # A literal replaces the selection; it cannot satisfy a schema requiring the selection.
            if key not in required:
                text_key = other
                body += f"\n\nText alternative: {companion.get('title', other)}"
                if "description" in companion:
                    body += f"\n{companion['description']}"
        if len(body) > _LIMIT:
            return None
        values, labels = choices
        multiple = row["type"] == "array"
        fields.append(_Field(key, values, text_key, multiple))
        questions.append(
            UserQuestion(title, body, tuple(QuestionOption(label) for label in labels), multiple, text_key is not None)
        )
    return Form(QuestionRequest(host_session_id, request_id, tuple(questions)), tuple(fields))
