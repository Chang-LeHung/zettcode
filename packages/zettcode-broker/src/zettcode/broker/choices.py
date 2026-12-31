"""Ephemeral structured choices on the broker inbox, separate from messages and history."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeAlias
from unicodedata import category
from uuid import UUID

from .protocol import SESSION_ID


def choice_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


ChoiceAnswer: TypeAlias = int | tuple[int, ...] | str
MAX_ANSWER_LENGTH = 4096
MAX_QUESTION_BODY = 4096
# An approval includes up to 4096 characters of literal scope plus a JSON-escaped working directory.
# Even 4096 non-BMP path characters (12 characters each) and the prefix fit without truncation.
MAX_APPROVAL_BODY = 56 * 1024
# Wire contract: index 0 denies; index 1 allows the exact call once;
# for HARNESS_APPROVAL_OPTIONS, index 2 is Full access for this connection;
# for SHELL_APPROVAL_OPTIONS, index 2 switches shell permission to Sandbox (safe) and index 3 to Full access.
APPROVAL_OPTIONS = ("Deny", "Allow once")
HARNESS_APPROVAL_OPTIONS = ("Deny", "Allow once", "Full access")
SHELL_APPROVAL_OPTIONS = ("Deny", "Allow once", "Sandbox (safe)", "Full access")


def valid_answer_text(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_ANSWER_LENGTH
        and bool(value.strip())
        and all(char in "\n\t" or category(char) not in {"Cc", "Cs"} for char in value)
    )


def answer_fields(answer: ChoiceAnswer | None) -> dict[str, int | list[int] | str | None]:
    if isinstance(answer, tuple):
        return {"selections": list(answer)}
    return {"text": answer} if isinstance(answer, str) else {"selection": answer}


@dataclass(frozen=True, slots=True)
class Choice:
    """Display data; only a request explicitly marked as an approval can carry an approval selection."""

    session_id: str
    id: str
    title: str
    body: str
    options: tuple[str, ...]
    allow_text: bool = False
    approval: bool = False
    multiple: bool = False

    def parse_answer(self, line: dict[str, Any]) -> ChoiceAnswer | None:
        fields = line.keys() & {"selection", "selections", "text"}
        if fields == {"selection"} and not self.multiple:
            selection = line["selection"]
            if type(selection) is int and 0 <= selection < len(self.options):
                return selection
        elif fields == {"selections"} and self.multiple and not self.approval:
            indices = line["selections"]
            if (
                isinstance(indices, list)
                and 1 <= len(indices) <= len(self.options)
                and all(type(index) is int and 0 <= index < len(self.options) for index in indices)
                and len(set(indices)) == len(indices)
            ):
                return tuple(indices)
        elif fields == {"text"} and self.allow_text:
            text = line["text"]
            if isinstance(text, str) and valid_answer_text(text):
                return text
        return None

    @classmethod
    def parse(cls, session_id: object, line: dict[str, Any]) -> Choice | None:
        id_ = choice_id(line.get("id"))
        title, body, options = line.get("title"), line.get("body"), line.get("options")
        allow_text = line.get("allow_text", False)
        approval = line.get("approval", False)
        multiple = line.get("multiple", False)
        if (
            id_ is None
            or not isinstance(session_id, str)
            or not SESSION_ID.fullmatch(session_id)
            or not isinstance(title, str)
            or not 1 <= len(title) <= 120
            or not title.isprintable()
            or not title.strip()
            or not isinstance(body, str)
            or not 1 <= len(body) <= (MAX_APPROVAL_BODY if approval is True else MAX_QUESTION_BODY)
            or not body.strip()
            or not isinstance(options, list)
            or type(allow_text) is not bool
            or type(approval) is not bool
            or type(multiple) is not bool
            or (
                approval
                and (
                    allow_text
                    or multiple
                    or tuple(options) not in (APPROVAL_OPTIONS, HARNESS_APPROVAL_OPTIONS, SHELL_APPROVAL_OPTIONS)
                )
            )
            or len(options) > 12
            or (not options and (multiple or not allow_text))
            or any(
                not isinstance(label, str) or not 1 <= len(label) <= 100 or not label.isprintable() or not label.strip()
                for label in options
            )
        ):
            return None
        return cls(session_id, id_, title, body, tuple(options), allow_text, approval, multiple)

    def line(self) -> dict[str, Any]:
        return {
            "op": "choice_open",
            "session_id": self.session_id,
            "id": self.id,
            "title": self.title,
            "body": self.body,
            "options": list(self.options),
            "allow_text": self.allow_text,
            **({"approval": True} if self.approval else {}),
            **({"multiple": True} if self.multiple else {}),
        }
