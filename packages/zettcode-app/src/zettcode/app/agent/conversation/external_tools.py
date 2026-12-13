"""Display-only translation of external tool calls, shared by live and saved transcripts.

A native family is an opt-in for a known (harness, name, argument shape), never a name alias for
execution. The vendor name and arguments remain on the row, and native result codecs are not used.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from itertools import islice

from zettcode.plugin_api.entries import ToolEntry
from zettcode.presenters.text import limit_output, terminal_safe
from zettcode.tui import SEPARATOR

from .rendering import DEFAULT_RENDERERS, argument, summarise


def _strings(args: Mapping[str, object], *keys: str) -> bool:
    return all(isinstance(args.get(key), str) for key in keys)


def _question(args: Mapping[str, object]) -> str:
    rows = args.get("questions")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        return ""
    questions: list[str] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not (question := argument(row, "question"))
            or not argument(row, "header")
            or type(row.get("multiSelect")) is not bool
            or row.get("kind", "choice") != "choice"
            or not isinstance(options := row.get("options"), list)
            or not 2 <= len(options) <= 4
            or any(
                not isinstance(option, dict)
                or not argument(option, "label")
                or not isinstance(option.get("description"), str)
                or ("preview" in option and not isinstance(option["preview"], str))
                for option in options
            )
        ):
            return ""
        questions.append(question)
    return questions[0] if len(questions) == 1 else f"{questions[0]} (+{len(questions) - 1} more)"


def _claude(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    # Claude Code's BashInput, File{Read,Edit,Write}Input and AskUserQuestionInput (sdk-tools.d.ts).
    if name == "Bash" and argument(args, "command"):
        return "bash", {"command": args["command"]}
    if name == "AskUserQuestion" and (question := _question(args)):
        return "ask_user", {"question": question}
    if not argument(args, "file_path"):
        return None
    if name == "Read":
        return "read_file", args
    if name == "Write" and _strings(args, "content"):
        return "write_file", args
    if name == "Edit" and _strings(args, "old_string", "new_string"):
        # Only the two vendor strings, not a native legacy `edits` field, can describe this edit.
        return "edit", {key: args[key] for key in ("file_path", "old_string", "new_string")}
    return None


def _agy(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if name == "run_command" and argument(args, "CommandLine"):
        # Cwd is the argument, not a claim about the effective directory (see the approval renderer).
        return "bash", {"command": args["CommandLine"], "work_dir": args.get("Cwd")}
    if name == "read_file" and argument(args, "Path"):
        return "read_file", {"file_path": args["Path"]}
    # Other ACP tools, including question elicitation, have no verified call payload here.
    return None


def _codex(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if name == "commandExecution" and argument(args, "command") and _strings(args, "cwd"):
        return "bash", {"command": args["command"], "work_dir": args["cwd"]}
    return None


_MAPPERS = {"agy": _agy, "claude-code": _claude, "codex": _codex}


def _line_range(args: Mapping[str, object]) -> str | None:
    """Describe the requested AGY range, or return None for a malformed bound."""
    start, end = args.get("StartLine"), args.get("EndLine")
    if ("StartLine" in args and (type(start) is not int or start < 1)) or (
        "EndLine" in args and (type(end) is not int or end < 1)
    ):
        return None
    if type(start) is int and type(end) is int:
        return f" {SEPARATOR} lines {start}–{end}" if start <= end else None
    if type(start) is int:
        return f" {SEPARATOR} from line {start}"
    if type(end) is int:
        return f" {SEPARATOR} through line {end}"
    return ""


def _literal(arguments: object) -> str:
    try:
        return limit_output(json.dumps(arguments, ensure_ascii=False, indent=2))
    except (TypeError, ValueError, RecursionError):
        return "(arguments not available as JSON)"


def open_external_tool(harness: str, name: str, arguments: object, *, id: int, call_id: str, now: float) -> ToolEntry:
    """Build the native row subclass when compatible, retaining the original external payload for disclosure."""
    args = arguments if isinstance(arguments, dict) else {}
    mapper = _MAPPERS.get(harness)
    shown = mapper(name, args) if mapper is not None else None
    detail = _line_range(args) if harness == "agy" and name == "read_file" else ""
    if shown is None or detail is None:
        preview = summarise(dict(islice(args.items(), 3)))
        entry = ToolEntry(
            id=id, call_id=call_id, tool=name, title=f"{name or 'Tool'} {preview}".rstrip(), started_at=now
        )
    else:
        family, normalized = shown
        entry = DEFAULT_RENDERERS.open_tool(family, normalized, id=id, call_id=call_id, started_at=now)
        entry.tool = name
        entry.external_family = family
        entry.title += detail
    entry.title = terminal_safe(entry.title).replace("\n", " ⏎ ")
    entry.external_arguments = _literal(arguments)
    return entry
