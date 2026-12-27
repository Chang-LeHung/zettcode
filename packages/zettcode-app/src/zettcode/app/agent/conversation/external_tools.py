"""Display-only translation of external tool calls, shared by live and saved transcripts.

A native family is an opt-in for a known (harness, name, argument shape), never a name alias for
execution. The vendor name and arguments remain on the row, and native result codecs are not used.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from itertools import islice

from zettcode.plugin_api.entries import DeleteEntry, EditEntry, ToolEntry, WriteEntry
from zettcode.presenters.text import limit_output, terminal_safe
from zettcode.tui import ELLIPSIS, SEPARATOR

from .rendering import DEFAULT_RENDERERS, MAX_DIFF_ROWS, DiffRow, argument, summarise

_AGY_BROKER_TOOL = re.compile(r"^mcp_zettcode-[a-f0-9]{16}_([a-z0-9_]+)$")
_CLAUDE_MCP_TOOL = re.compile(r"^mcp__([^_][^_]*(?:_[^_]+)*)__(.+)$")
_BROKER_FAMILIES = frozenset({"send_message", "list_sessions", "message_history", "manage_group"})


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


def _simple_question(args: Mapping[str, object]) -> str:
    rows = args.get("questions")
    if not isinstance(rows, list) or not rows:
        return ""
    first = rows[0]
    if not isinstance(first, dict) or not (question := argument(first, "question")):
        return ""
    return question if len(rows) == 1 else f"{question} (+{len(rows) - 1} more)"


def _broker_family(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if name not in _BROKER_FAMILIES:
        return None
    if name == "send_message" and not (argument(args, "to") or argument(args, "group")):
        return None
    return name, args


def _claude(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if (broker := _broker_family(name, args)) is not None:
        return broker
    # Claude Code's BashInput, File{Read,Edit,Write}Input, Search, Web, Task, Todo, Skill and AskUserQuestionInput.
    if name == "Bash" and argument(args, "command"):
        bash_args: dict[str, object] = {"command": args["command"]}
        if desc := argument(args, "description"):
            bash_args["description"] = desc
        return "bash", bash_args
    if name == "AskUserQuestion" and (question := _question(args)):
        return "ask_user", {"question": question}
    if name == "Glob" and argument(args, "pattern"):
        return "glob", {"pattern": args["pattern"]}
    if name == "Grep" and argument(args, "pattern"):
        normalized: dict[str, object] = {"pattern": args["pattern"]}
        if path := argument(args, "path"):
            normalized["path"] = path
        if glob := argument(args, "glob"):
            normalized["file_pattern"] = glob
        return "grep", normalized
    if name == "WebSearch" and argument(args, "query"):
        return "web_search", {"query": args["query"]}
    if name == "WebFetch" and argument(args, "url"):
        return "web_search", {"query": args["url"]}
    if name in ("Agent", "Task"):
        profile = argument(args, "subagent_type") or "agent"
        summary = argument(args, "description")
        return "task", {"subagent_type": profile, "description": summary}
    if name == "TodoWrite" and isinstance(args.get("todos"), list):
        return "todo_write", {"todos": args["todos"]}
    if name == "Skill" and (skill := argument(args, "skill") or argument(args, "name")):
        return "read_skill", {"name": skill}
    if name == "NotebookEdit" and argument(args, "notebook_path") and isinstance(args.get("new_source"), str):
        return "edit", {"file_path": args["notebook_path"], "old_string": "", "new_string": args["new_source"]}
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


def _agy_edits(args: Mapping[str, object]) -> list[dict[str, str]] | None:
    if _strings(args, "Target", "Replacement"):
        return [{"old_text": str(args["Target"]), "new_text": str(args["Replacement"])}]
    edits = args.get("Edits")
    if isinstance(edits, list) and edits:
        pairs: list[dict[str, str]] = []
        for item in edits:
            if not isinstance(item, Mapping) or not _strings(item, "Target", "Replacement"):
                return None
            pairs.append({"old_text": str(item["Target"]), "new_text": str(item["Replacement"])})
        return pairs
    return None


def _agy(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if (match := _AGY_BROKER_TOOL.fullmatch(name)) is not None:
        return _broker_family(match.group(1), args)
    if name == "run_command" and argument(args, "CommandLine"):
        # Cwd is the argument, not a claim about the effective directory (see the approval renderer).
        normalized_run: dict[str, object] = {"command": args["CommandLine"], "work_dir": args.get("Cwd")}
        if summary := argument(args, "toolSummary"):
            normalized_run["description"] = summary
        return "bash", normalized_run
    if name == "read_file" and argument(args, "Path"):
        return "read_file", {"file_path": args["Path"]}
    if name == "write_file" and argument(args, "Path") and _strings(args, "Content"):
        return "write_file", {"file_path": args["Path"], "content": args["Content"]}
    if name == "edit_file" and argument(args, "Path") and (edits := _agy_edits(args)) is not None:
        return "edit", {"file_path": args["Path"], "edits": edits}
    if name == "grep_search" and argument(args, "Query"):
        normalized: dict[str, object] = {"pattern": args["Query"]}
        if where := argument(args, "SearchPath"):
            normalized["path"] = where
        return "grep", normalized
    if name == "find_by_name" and (pattern := argument(args, "Pattern") or argument(args, "SearchDirectory")):
        return "glob", {"pattern": pattern}
    if name == "search_web" and argument(args, "query"):
        return "web_search", {"query": args["query"]}
    if name == "invoke_subagent" and (role := argument(args, "Role") or argument(args, "TypeName")):
        return "task", {"subagent_type": role, "description": argument(args, "Prompt")[:72]}
    if name == "update_steps" and isinstance(args.get("steps"), list):
        return "todo_write", {"todos": args["steps"]}
    if name == "ask_question" and (question := _simple_question(args)):
        return "ask_user", {"question": question}
    return None


def _codex(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]] | None:
    if (broker := _broker_family(name, args)) is not None:
        return broker
    if name == "commandExecution" and argument(args, "command") and _strings(args, "cwd"):
        return "bash", {"command": args["command"], "work_dir": args["cwd"]}
    if name == "webSearch" and argument(args, "query"):
        return "web_search", {"query": args["query"]}
    if name == "subagent":
        profile = argument(args, "subagent_type") or "subagent"
        summary = argument(args, "description")
        return "task", {"subagent_type": profile, "description": summary}
    return None


_MAPPERS = {"agy": _agy, "claude-code": _claude, "codex": _codex}


def _parse_unified_diff(diff: str, *, limit: int = MAX_DIFF_ROWS) -> tuple[int, int, tuple[DiffRow, ...]]:
    """Extract added/removed counts and DiffRows from a vendor unified diff string."""
    added = removed = 0
    truncated = False
    rows: list[DiffRow] = []
    for raw in diff.splitlines():
        if raw.startswith(("--- ", "+++ ", "diff --git ", "index ")):
            continue
        if raw.startswith("@@"):
            if len(rows) < limit:
                rows.append(("@", raw))
            else:
                truncated = True
            continue
        if raw.startswith("+"):
            added += 1
            if len(rows) < limit:
                rows.append(("+", raw[1:]))
            else:
                truncated = True
        elif raw.startswith("-"):
            removed += 1
            if len(rows) < limit:
                rows.append(("-", raw[1:]))
            else:
                truncated = True
        elif raw.startswith(" "):
            if len(rows) < limit:
                rows.append((" ", raw[1:]))
            else:
                truncated = True
    if truncated:
        rows.append(("@", f"{ELLIPSIS} diff truncated"))
    return added, removed, tuple(rows)


def _open_codex_file_change(args: Mapping[str, object], *, id: int, call_id: str, now: float) -> ToolEntry | None:
    """Build a native FileChangeEntry / DeleteEntry from a Codex fileChange item."""
    changes = args.get("changes")
    if not isinstance(changes, list) or not changes:
        return None
    valid: list[tuple[str, str, str]] = []
    for item in changes:
        if not isinstance(item, Mapping):
            return None
        path, kind, diff = item.get("path"), item.get("kind"), item.get("diff")
        if not isinstance(path, str) or not path.strip() or not isinstance(kind, str) or not isinstance(diff, str):
            return None
        valid.append((path.strip(), kind, diff))
    if len(valid) == 1:
        path, kind, diff = valid[0]
        if kind == "delete":
            entry: ToolEntry = DeleteEntry(
                id=id, call_id=call_id, tool="fileChange", title=f"Deleted {path}", path=path, started_at=now
            )
            entry.external_family = "delete_file"
            return entry
        added, removed, rows = _parse_unified_diff(diff)
        if kind == "add":
            entry = WriteEntry(
                id=id,
                call_id=call_id,
                tool="fileChange",
                title=f"Write {path}",
                path=path,
                added=added,
                diff=rows,
                started_at=now,
            )
            entry.external_family = "write_file"
            return entry
        entry = EditEntry(
            id=id,
            call_id=call_id,
            tool="fileChange",
            title=f"Edit {path}",
            path=path,
            added=added,
            removed=removed,
            diff=rows,
            started_at=now,
        )
        entry.external_family = "edit"
        return entry
    total_added = total_removed = 0
    combined: list[DiffRow] = []
    for path, kind, diff in valid:
        if len(combined) < MAX_DIFF_ROWS:
            combined.append(("@", f"{kind} {path}"))
        a, r, rows = _parse_unified_diff(diff, limit=max(1, MAX_DIFF_ROWS - len(combined)))
        total_added += a
        total_removed += r
        combined.extend(rows[: max(0, MAX_DIFF_ROWS - len(combined))])
    entry = EditEntry(
        id=id,
        call_id=call_id,
        tool="fileChange",
        title=f"Edit {len(valid)} files",
        path="",
        added=total_added,
        removed=total_removed,
        diff=tuple(combined),
        started_at=now,
    )
    entry.external_family = "edit"
    return entry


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


def _claude_line_range(args: Mapping[str, object]) -> str:
    """Describe Claude Code's optional Read offset/limit bounds."""
    offset, limit = args.get("offset"), args.get("limit")
    has_offset = type(offset) is int and offset >= 1
    has_limit = type(limit) is int and limit >= 1
    if has_offset and has_limit:
        assert isinstance(offset, int) and isinstance(limit, int)
        return f" {SEPARATOR} lines {offset}–{offset + limit - 1}"
    if has_offset:
        return f" {SEPARATOR} from line {offset}"
    if has_limit:
        return f" {SEPARATOR} {limit} lines"
    return ""


def _mcp_title(name: str, args: Mapping[str, object]) -> str | None:
    """Format an external MCP tool name (``mcp__server__tool``) cleanly for display."""
    match = _CLAUDE_MCP_TOOL.fullmatch(name)
    if match is None:
        return None
    server, tool = match.group(1), match.group(2)
    preview = summarise(dict(islice(args.items(), 3)))
    return f"MCP {server}/{tool}" + (f" {preview}" if preview else "")


def extract_external_plan(harness: str, name: str, arguments: object) -> tuple[tuple[str, str], ...] | None:
    """Extract normalized ``(status, content)`` task rows from known external plan tool calls."""
    if not isinstance(arguments, Mapping):
        return None
    raw_items: object = None
    if harness == "claude-code" and name == "TodoWrite":
        raw_items = arguments.get("todos")
    elif harness == "agy" and name == "update_steps":
        raw_items = arguments.get("steps")
    if not isinstance(raw_items, list):
        return None
    rows: list[tuple[str, str]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        text = argument(item, "content") or argument(item, "title")
        if not text:
            continue
        raw_status = str(item.get("status", "pending"))
        status = (
            "completed"
            if raw_status in ("completed", "done")
            else "in_progress"
            if raw_status in ("in_progress", "inProgress")
            else "pending"
        )
        rows.append((status, text))
    return tuple(rows)


def _literal(arguments: object) -> str:
    try:
        return limit_output(json.dumps(arguments, ensure_ascii=False, indent=2))
    except (TypeError, ValueError, RecursionError):
        return "(arguments not available as JSON)"


def open_external_tool(harness: str, name: str, arguments: object, *, id: int, call_id: str, now: float) -> ToolEntry:
    """Build the native row subclass when compatible, retaining the original external payload for disclosure."""
    args = arguments if isinstance(arguments, dict) else {}
    if harness == "codex" and name == "fileChange":
        changed = _open_codex_file_change(args, id=id, call_id=call_id, now=now)
        if changed is not None:
            changed.title = terminal_safe(changed.title).replace("\n", " ⏎ ")
            changed.external_arguments = _literal(arguments)
            return changed
    mapper = _MAPPERS.get(harness)
    shown = mapper(name, args) if mapper is not None else None
    detail: str | None = ""
    if harness == "agy" and name == "read_file":
        detail = _line_range(args)
    elif harness == "claude-code" and name == "Read":
        detail = _claude_line_range(args)
    if shown is None or detail is None:
        if (mcp := _mcp_title(name, args)) is not None:
            title = mcp
        else:
            preview = summarise(dict(islice(args.items(), 3)))
            title = f"{name or 'Tool'} {preview}".rstrip()
        entry = ToolEntry(id=id, call_id=call_id, tool=name, title=title, started_at=now)
    else:
        family, normalized = shown
        entry = DEFAULT_RENDERERS.open_tool(family, normalized, id=id, call_id=call_id, started_at=now)
        if harness == "claude-code" and name == "WebFetch":
            entry.title = f"Fetched {argument(args, 'url')}"
        entry.tool = name
        entry.external_family = family
        entry.title += detail
    entry.title = terminal_safe(entry.title).replace("\n", " ⏎ ")
    entry.external_arguments = _literal(arguments)
    return entry
