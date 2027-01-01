"""ZettCode's copy of visible external conversation history, not the vendor's resume state."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Literal

from zettcode.filelock import SingletonLock
from zettcode.harness import Prompt, ToolCall, ToolOutcome

USER = "user"
ASSISTANT = "assistant"
REASONING = "reasoning"
PLAN = "plan"
COMPACTION = "compaction"
TOOL_CALL = "tool_call"
TOOL_UPDATE = "tool_update"
TOOL_RESULT = "tool_result"
SUBAGENT_ACTIVITY = "subagent_activity"
TURN_END = "end"
LEGACY_TOOL = "tool"


def concise_external_title(text: str, *, limit: int = 64) -> str | None:
    """Derive a concise single-line printable title from a prompt, or ``None`` if blank."""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:limit].strip()
    return cleaned or None


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """A visible journal event. ``payload`` depends on ``kind``:

    * ``user``: ``text``, ``images``, ``sender``, ``via``, ``group``.
    * ``assistant``: ``text``.
    * ``reasoning``: ``text``.
    * ``plan``: ``items`` (``[[status, content], ...]``).
    * ``compaction``: ``text``, optional ``tokens_before``, ``tokens_after``.
    * ``tool_call``: ``call_id``, ``name``, ``arguments``.
    * ``tool_update``: ``call_id``, optional ``title``, ``status``, ``arguments`` (merged over the call's arguments).
    * ``tool_result``: ``call_id``, ``text`` (possibly ``None``), ``error``, optional ``cancelled``; pair with a call in the same turn.
    * ``subagent_activity``: ``agent_id``, ``name``, ``status``, ``detail``, optional ``call_id``.
    * ``end``: turn outcome (``text``, ``error``, ``interrupted``, optional ``stop_reason``, ``usage``). No end means unconfirmed.
    * ``tool``: legacy entry; only the ``name`` is available.

    Older records can omit fields. Readers should tolerate additional kinds and payload keys.
    """

    turn: int
    kind: str
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """Chronological events; pass ``older`` back for the preceding page if it is not ``None``."""

    events: tuple[HistoryEvent, ...]
    older: int | None


class _KeepType:
    """Sentinel preserving an existing metadata field when omitted."""


_KEEP = _KeepType()


@dataclass(frozen=True, slots=True)
class _Metadata:
    session_id: str
    harness: str
    model: str | None
    foreground: bool
    handle: str | None = None
    daemon_messaging: bool = False
    effort: str | None = None
    parent_session_id: str | None = None
    foreground_workspace_write: bool = False
    foreground_collaboration_mode: Literal["default", "plan"] = "default"
    foreground_messaging: bool = False
    # The last model a daemon turn confirmed, for display only. It never opens the vendor conversation.
    effective_model: str | None = None
    # User-visible session title, independent of the vendor resume handle.
    title: str | None = None
    # True while ``title`` is only a Turn-1 provisional prompt excerpt awaiting LLM summarization.
    title_auto: bool = False


_CHUNK_SIZE = 64 * 1024


def _tail_chunks(journal: BinaryIO, end: int) -> Iterator[tuple[int, bytes]]:
    while end:
        start = max(0, end - _CHUNK_SIZE)
        journal.seek(start)
        yield start, journal.read(end - start)
        end = start


def _complete_end(journal: BinaryIO, end: int) -> int:
    for start, chunk in _tail_chunks(journal, end):
        if (newline := chunk.rfind(b"\n")) != -1:
            return start + newline + 1
    return 0


def _reverse_events(journal: BinaryIO, end: int) -> Iterator[tuple[int, HistoryEvent]]:
    # Collect fragments only after seeing a terminator, so a torn tail is never decoded.
    parts: list[bytes] = []
    terminated = False
    for start, chunk in _tail_chunks(journal, end):
        right = len(chunk)
        while (newline := chunk.rfind(b"\n", 0, right)) != -1:
            if terminated:
                parts.append(chunk[newline + 1 : right])
                yield start + newline + 1, HistoryEvent(**json.loads(b"".join(reversed(parts))))
                parts.clear()
            terminated = True
            right = newline
        if terminated:
            parts.append(chunk[:right])
    if terminated:
        yield 0, HistoryEvent(**json.loads(b"".join(reversed(parts))))


class ExternalHistory:
    """A journal whose writers must hold ``writer_lock()`` for all mutations.

    Readers need no lock. A prompt without an end was not confirmed complete.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._metadata_path = path.with_name(path.name + ".meta.json")
        self._active_writer: BinaryIO | None = None

    @contextmanager
    def open_writer(self) -> Iterator[None]:
        """Keep one append file handle open across a streaming turn while flushing every record immediately."""
        if self._active_writer is not None:
            yield
            return
        with self.path.open("r+b") as journal:
            end = journal.seek(0, os.SEEK_END)
            if end:
                journal.seek(end - 1)
                if journal.read(1) != b"\n":
                    complete = _complete_end(journal, end)
                    journal.truncate(complete)
                    journal.seek(complete)
            self._active_writer = journal
            try:
                yield
            finally:
                self._active_writer = None

    def writer_lock(self) -> SingletonLock:
        """Both daemon and foreground writers hold this lock while changing the journal or its metadata."""
        return SingletonLock(self.path.with_suffix(".lock"))

    def lifecycle_lock(self) -> SingletonLock:
        """Stable fixed-shard lock outside the session folder coordinating open/write and delete."""
        from zettcode.engine.storage.locks import session_lifecycle_lock

        return session_lifecycle_lock(self.path.parent)

    def _metadata(self) -> _Metadata:
        with self._metadata_path.open(encoding="utf-8") as source:
            return _Metadata(**json.load(source))

    def _save_metadata(self, metadata: _Metadata) -> None:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as target:
            temporary = Path(target.name)
            try:
                fields = asdict(metadata)
                if not metadata.foreground_workspace_write:
                    fields.pop("foreground_workspace_write")
                if metadata.foreground_collaboration_mode == "default":
                    fields.pop("foreground_collaboration_mode")
                if not metadata.foreground_messaging:
                    fields.pop("foreground_messaging")
                if metadata.title is None:
                    fields.pop("title")
                if not metadata.title_auto:
                    fields.pop("title_auto")
                json.dump(fields, target, ensure_ascii=False)
                target.write("\n")
                target.close()
                temporary.replace(self._metadata_path)
            finally:
                temporary.unlink(missing_ok=True)

    def daemon_resume(
        self, session_id: str, harness: str, *, require_existing: bool, allow_foreground: bool = False
    ) -> _Metadata | None:
        """Validate the previous journal before opening the vendor, without writing anything."""
        try:
            metadata = self._metadata()
        except FileNotFoundError:
            if require_existing or self.path.exists():
                raise ValueError("external history metadata is missing; refusing to recreate it") from None
            return None
        if not self.path.is_file():
            raise ValueError("external history journal is missing; refusing to recreate it")
        if (metadata.session_id, metadata.harness) != (session_id, harness):
            raise ValueError("external history belongs to another session or harness")
        if metadata.foreground and not allow_foreground:
            raise ValueError("external history belongs to another session or harness")
        return metadata

    def adopt_foreground(
        self,
        session_id: str,
        *,
        model: str | None = None,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
    ) -> _Metadata:
        """Hand a stopped daemon journal over to foreground interactive ownership (caller holds ``writer_lock``)."""
        if not self.path.is_file():
            raise ValueError("external history journal is missing; refusing to recreate it")
        metadata = self._metadata()
        if metadata.session_id != session_id:
            raise ValueError("external history belongs to another session or harness")
        if metadata.foreground is True:
            return metadata
        explicit = model.strip() if isinstance(model, str) else ""
        stored_model = metadata.model.strip() if isinstance(metadata.model, str) else ""
        stored_effective = metadata.effective_model.strip() if isinstance(metadata.effective_model, str) else ""
        resolved_model = explicit or stored_model or stored_effective
        if not resolved_model:
            raise ValueError("an interactive external conversation needs a model")
        updated = replace(
            metadata,
            model=resolved_model,
            foreground=True,
            effective_model=None,
            foreground_workspace_write=workspace_write,
            foreground_collaboration_mode=collaboration_mode,
        )
        self._save_metadata(updated)
        self._append(0, "open", {"model": resolved_model, "handoff": "foreground"})
        return updated

    def initialize(
        self,
        session_id: str,
        harness: str,
        model: str | None,
        *,
        foreground: bool = False,
        require_existing: bool = False,
        effort: str | None = None,
        handle: str | None = None,
        daemon_messaging: bool | None = None,
        parent_session_id: str | None = None,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
        title: str | None = None,
        allow_handoff: bool = False,
    ) -> None:
        if foreground and not model:
            raise ValueError("an interactive external conversation needs a model")
        if not foreground and (workspace_write or collaboration_mode != "default"):
            raise ValueError("only foreground journals bind interactive modes")
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        cleaned_title = title.strip() or None if isinstance(title, str) else None
        handoff_record: dict[str, object] = {"model": model}
        try:
            metadata = self._metadata()
        except FileNotFoundError:
            if require_existing:
                raise ValueError("external history metadata is missing; refusing to recreate it") from None
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                if os.fstat(fd).st_size:
                    raise ValueError("external history has no session metadata") from None
            finally:
                os.close(fd)
            metadata = _Metadata(
                session_id,
                harness,
                model,
                foreground,
                handle=handle,
                daemon_messaging=bool(daemon_messaging),
                effort=effort,
                parent_session_id=parent_session_id,
                foreground_workspace_write=workspace_write,
                foreground_collaboration_mode=collaboration_mode,
                title=cleaned_title,
            )
        else:
            if not self.path.is_file():
                raise ValueError("external history journal is missing; refusing to recreate it")
            if (metadata.session_id, metadata.harness) != (session_id, harness):
                raise ValueError("external history belongs to another session or harness")
            if foreground or (metadata.foreground and not allow_handoff):
                raise ValueError("an interactive external conversation cannot be reinitialized")
            handed_off = metadata.foreground and not foreground
            if handed_off:
                handoff_record["handoff"] = "daemon"
            metadata = replace(
                metadata,
                model=model,
                foreground=False,
                foreground_workspace_write=False,
                foreground_collaboration_mode="default",
                # An observation belongs to the selection it was made under; a different request retires it.
                effective_model=(metadata.effective_model if (not handed_off and metadata.model == model) else None),
                handle=handle or metadata.handle,
                effort=effort or metadata.effort,
                daemon_messaging=metadata.daemon_messaging if daemon_messaging is None else daemon_messaging,
                parent_session_id=parent_session_id or metadata.parent_session_id,
                title=cleaned_title if cleaned_title is not None else metadata.title,
            )
        self._save_metadata(metadata)
        self._append(0, "open", handoff_record)

    def summary(self, session_id: str) -> _Metadata | None:
        """Read the journal's index, without opening the conversation or exposing its resume handle."""
        try:
            metadata = self._metadata()
            if (
                not self.path.is_file()
                or metadata.session_id != session_id
                or not isinstance(metadata.harness, str)
                or type(metadata.foreground) is not bool
                or (metadata.model is not None and not isinstance(metadata.model, str))
                or (metadata.effective_model is not None and not isinstance(metadata.effective_model, str))
                or (metadata.effort is not None and not isinstance(metadata.effort, str))
                or type(metadata.daemon_messaging) is not bool
                or type(metadata.foreground_workspace_write) is not bool
                or metadata.foreground_collaboration_mode not in ("default", "plan")
                or type(metadata.foreground_messaging) is not bool
                or (metadata.parent_session_id is not None and not isinstance(metadata.parent_session_id, str))
                or (metadata.title is not None and not isinstance(metadata.title, str))
                or type(metadata.title_auto) is not bool
            ):
                return None
        except (OSError, TypeError, ValueError, RecursionError):
            return None
        clean_title = metadata.title.strip() if isinstance(metadata.title, str) else None
        return replace(metadata, handle=None, title=clean_title or None)

    def foreground_binding(self) -> tuple[str, str, str, bool, Literal["default", "plan"]] | None:
        """Return the fixed foreground binding, or None for a daemon journal."""
        metadata = self._metadata()
        if metadata.foreground is False:
            return None
        binding = (metadata.session_id, metadata.harness, metadata.model)
        if (
            metadata.foreground is not True
            or not all(isinstance(item, str) and item.strip() for item in binding)
            or type(metadata.foreground_workspace_write) is not bool
            or metadata.foreground_collaboration_mode not in ("default", "plan")
        ):
            raise ValueError("invalid interactive external session binding")
        assert metadata.model is not None
        return (
            metadata.session_id,
            metadata.harness,
            metadata.model,
            metadata.foreground_workspace_write,
            metadata.foreground_collaboration_mode,
        )

    def has_turns(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            return self._latest_turn() > 0
        except OSError:
            return False

    def effort(self) -> str | None:
        effort = self._metadata().effort
        if effort is not None and (not isinstance(effort, str) or not effort):
            raise ValueError("invalid saved external effort")
        return effort

    def set_effort(self, effort: str | None, *, handle: str | None = None) -> None:
        metadata = self._metadata()
        self._save_metadata(replace(metadata, effort=effort, handle=handle or metadata.handle))

    def title(self) -> str | None:
        raw = self._metadata().title
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError("invalid saved external title")
        cleaned = raw.strip()
        return cleaned or None

    def is_title_auto(self) -> bool:
        return self._metadata().title_auto is True

    def set_title(self, title: str | None, *, auto: bool = False) -> None:
        metadata = self._metadata()
        cleaned = title.strip() if isinstance(title, str) else None
        normalized = cleaned or None
        effective_auto = bool(auto and normalized is not None)
        if metadata.title != normalized or metadata.title_auto != effective_auto:
            self._save_metadata(replace(metadata, title=normalized, title_auto=effective_auto))

    def set_model(self, model: str, *, effort: str | None | _KeepType = _KEEP) -> None:
        """Switch the bound model of an interactive foreground session within its same harness."""
        metadata = self._metadata()
        if not metadata.foreground:
            raise ValueError("only a foreground journal switches its interactive model binding")
        cleaned = model.strip() if isinstance(model, str) else ""
        if not cleaned:
            raise ValueError("an interactive external conversation needs a model")
        next_effort = metadata.effort if isinstance(effort, _KeepType) else effort
        if metadata.model == cleaned and metadata.effort == next_effort:
            return
        model_changed = metadata.model != cleaned
        self._save_metadata(replace(metadata, model=cleaned, effort=next_effort))
        if model_changed:
            self._append(0, "open", {"model": cleaned})

    def set_foreground_modes(
        self,
        *,
        workspace_write: bool,
        collaboration_mode: Literal["default", "plan"],
    ) -> None:
        """Update foreground sandbox and collaboration modes between turns (caller holds ``writer_lock``)."""
        metadata = self._metadata()
        if not metadata.foreground:
            raise ValueError("only foreground journals bind interactive modes")
        if type(workspace_write) is not bool or collaboration_mode not in ("default", "plan"):
            raise ValueError("invalid foreground sandbox or collaboration mode")
        if (
            metadata.foreground_workspace_write == workspace_write
            and metadata.foreground_collaboration_mode == collaboration_mode
        ):
            return
        self._save_metadata(
            replace(
                metadata,
                foreground_workspace_write=workspace_write,
                foreground_collaboration_mode=collaboration_mode,
            )
        )

    def effective_model(self) -> str | None:
        effective = self._metadata().effective_model
        if effective is not None and (not isinstance(effective, str) or not effective):
            raise ValueError("invalid saved external effective model")
        return effective

    def set_effective_model(self, model: str) -> None:
        """Record a model a daemon turn reported, as an observation for display only.

        This is not the reopen selection: ``model`` keeps saying what the daemon was asked to run, and only that
        opens the vendor conversation again. Only a turn that reported a model calls this, so an unidentified turn
        leaves the observation alone and nothing here clears it; an equal observation is not a second write. The
        interactive binding stays out of this path, because a display value is not its bound model.
        """
        metadata = self._metadata()
        if metadata.foreground:
            raise ValueError("only a daemon journal records an effective model")
        if metadata.effective_model != model:
            self._save_metadata(replace(metadata, effective_model=model))

    def resume_handle(self) -> str | None:
        return self._metadata().handle

    def has_daemon_messaging(self) -> bool:
        return self._metadata().daemon_messaging is True

    def has_foreground_messaging(self) -> bool:
        return self._metadata().foreground_messaging is True

    def set_resume_handle(
        self, handle: str | None, *, daemon_messaging: bool | None = None, foreground_messaging: bool | None = None
    ) -> None:
        metadata = self._metadata()
        self._save_metadata(
            replace(
                metadata,
                handle=handle,
                daemon_messaging=metadata.daemon_messaging if daemon_messaging is None else daemon_messaging,
                foreground_messaging=(
                    metadata.foreground_messaging if foreground_messaging is None else foreground_messaging
                ),
            )
        )

    def _latest_turn(self) -> int:
        with self.path.open("rb") as journal:
            end = journal.seek(0, os.SEEK_END)
            # The owner serializes turns; reopen events (turn zero) can occur between them.
            return next((event.turn for _, event in _reverse_events(journal, end) if event.turn > 0), 0)

    def latest_daemon_usage(self) -> tuple[object, bool]:
        """Read the last committed usage snapshot and whether newer unmeasured turns follow it."""
        unfinished = False
        with self.path.open("rb") as journal:
            end = journal.seek(0, os.SEEK_END)
            for _, event in _reverse_events(journal, end):
                if event.kind == TURN_END and isinstance(usage := event.payload.get("usage"), dict):
                    return usage, unfinished
                if event.kind in (USER, TURN_END):
                    unfinished = True
        return None, unfinished

    def begin(
        self,
        prompt: Prompt,
        *,
        sender: str,
        via: str,
        group: str | None,
        sender_id: str | None = None,
        batch: Sequence[Mapping[str, object]] | None = None,
    ) -> int:
        turn = self._latest_turn() + 1
        payload: dict[str, object] = {**asdict(prompt), "sender": sender, "via": via, "group": group}
        if sender_id is not None:
            payload["sender_id"] = sender_id
        if batch:
            payload["batch"] = [dict(item) for item in batch]
        self._append(turn, USER, payload)
        return turn

    def append(
        self,
        turn: int,
        kind: Literal["assistant", "reasoning", "plan", "compaction", "tool_update", "subagent_activity", "end"],
        **payload: object,
    ) -> None:
        self._append(turn, kind, payload)

    def append_tool(self, turn: int, event: ToolCall | ToolOutcome) -> None:
        payload = asdict(event)
        if isinstance(event, ToolOutcome) and not event.cancelled:
            payload.pop("cancelled", None)
        self._append(turn, TOOL_CALL if isinstance(event, ToolCall) else TOOL_RESULT, payload)

    def events(self) -> Iterator[HistoryEvent]:
        with self.path.open("rb") as journal:
            remaining = journal.seek(0, os.SEEK_END)
            journal.seek(0)
            while remaining and (line := journal.readline(remaining)).endswith(b"\n"):
                remaining -= len(line)
                yield HistoryEvent(**json.loads(line))

    def page(self, *, session_id: str, harness: str, before: int | None = None, limit: int = 50) -> HistoryPage:
        """Read visible events strictly before a byte offset, or the newest events without a cursor."""
        if not 1 <= limit <= 200 or (before is not None and before < 1):
            raise ValueError("invalid external history page bounds")
        metadata = self._metadata()
        if (metadata.session_id, metadata.harness) != (session_id, harness):
            raise ValueError("external history belongs to another session or harness")
        events: list[HistoryEvent] = []
        older = None
        with self.path.open("rb") as journal:
            end = journal.seek(0, os.SEEK_END)
            for offset, event in _reverse_events(journal, min(before, end) if before is not None else end):
                if (
                    not isinstance(event.turn, int)
                    or not isinstance(event.kind, str)
                    or not isinstance(event.payload, dict)
                ):
                    raise ValueError("invalid external history event")
                if event.turn <= 0:
                    continue
                if len(events) == limit:
                    return HistoryPage(tuple(reversed(events)), older)
                events.append(event)
                older = offset
        return HistoryPage(tuple(reversed(events)), None)

    def _append(self, turn: int, kind: str, payload: dict[str, object]) -> None:
        try:
            record = {"turn": turn, "kind": kind, "payload": payload}
            encoded = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        except (TypeError, ValueError) as error:
            raise ValueError(f"Cannot encode external history event {kind!r} for turn {turn}") from error
        if self._active_writer is not None:
            self._active_writer.write(encoded)
            self._active_writer.flush()
            return
        with self.path.open("r+b") as journal:
            end = journal.seek(0, os.SEEK_END)
            if end:
                journal.seek(end - 1)
                if journal.read(1) != b"\n":
                    complete = _complete_end(journal, end)
                    journal.truncate(complete)
                    journal.seek(complete)
            journal.write(encoded)


def _markdown_fence(text: str) -> str:
    """Return a backtick fence longer than any run of backticks inside ``text``."""
    longest = 0
    current = 0
    for ch in text:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    return "`" * max(3, longest + 1)


def _format_code_block(text: str, language: str = "") -> str:
    fence = _markdown_fence(text)
    body = text.rstrip("\n")
    return f"{fence}{language}\n{body}\n{fence}" if body else f"{fence}{language}\n{fence}"


def render_external_markdown(history: ExternalHistory, *, workspace: Path | None = None) -> str:
    """Render an :class:`ExternalHistory` journal's visible turns into clean Markdown."""
    metadata = history._metadata()
    events = [event for event in history.events() if event.turn > 0]
    if not events:
        raise ValueError("Nothing to export yet — send a message first.")

    title = (metadata.title or "").strip() or f"External Session {metadata.session_id[:8]}"
    lines: list[str] = [f"# {title}", ""]
    lines.append(f"- **Session**: `{metadata.session_id}`")
    lines.append(f"- **Harness**: `{metadata.harness}`")
    if metadata.model:
        lines.append(f"- **Model**: `{metadata.model}`")
    if metadata.effort:
        lines.append(f"- **Effort**: `{metadata.effort}`")
    if workspace is not None:
        lines.append(f"- **Workspace**: `{workspace}`")
    lines.append("")

    # Group chronological events by turn number while preserving turn encounter order.
    turns: list[tuple[int, list[HistoryEvent]]] = []
    turn_index: dict[int, int] = {}
    for event in events:
        idx = turn_index.get(event.turn)
        if idx is None:
            turn_index[event.turn] = len(turns)
            turns.append((event.turn, [event]))
        else:
            turns[idx][1].append(event)

    for turn_num, turn_events in turns:
        # Pre-merge TOOL_UPDATE refinements and pair TOOL_RESULT outcomes by call_id within this turn.
        merged_calls: dict[str, dict[str, object]] = {}
        outcomes_by_call: dict[str, dict[str, object]] = {}
        rendered_outcomes: set[str] = set()
        for ev in turn_events:
            if ev.kind == TOOL_CALL and isinstance(call_id := ev.payload.get("call_id"), str):
                args = ev.payload.get("arguments")
                merged_calls[call_id] = {
                    "name": str(ev.payload.get("name", "tool")),
                    "title": None,
                    "status": None,
                    "arguments": dict(args) if isinstance(args, dict) else {},
                }
            elif ev.kind == TOOL_UPDATE and isinstance(call_id := ev.payload.get("call_id"), str):
                entry = merged_calls.get(call_id)
                if entry is not None:
                    if isinstance(ev.payload.get("title"), str):
                        entry["title"] = ev.payload["title"]
                    if isinstance(ev.payload.get("status"), str):
                        entry["status"] = ev.payload["status"]
                    if isinstance(raw_args := ev.payload.get("arguments"), dict):
                        current_args = entry["arguments"]
                        if isinstance(current_args, dict):
                            current_args.update(raw_args)
            elif ev.kind == TOOL_RESULT and isinstance(call_id := ev.payload.get("call_id"), str):
                outcomes_by_call[call_id] = ev.payload

        saw_assistant = False
        user_event = next((ev for ev in turn_events if ev.kind == USER), None)
        if user_event is not None:
            sender = str(user_event.payload.get("sender") or "User")
            group = user_event.payload.get("group")
            group_tag = f" (#{group})" if isinstance(group, str) and group else ""
            lines.append(f"## Turn {turn_num} — {sender}{group_tag}")
            lines.append("")
            user_text = str(user_event.payload.get("text") or "").strip()
            if user_text:
                lines.append(user_text)
                lines.append("")
            raw_images = user_event.payload.get("images")
            if isinstance(raw_images, list) and raw_images:
                noun = "image attachment" if len(raw_images) == 1 else "image attachments"
                lines.append(f"*[{len(raw_images)} {noun}]*")
                lines.append("")
        else:
            lines.append(f"## Turn {turn_num}")
            lines.append("")

        for ev in turn_events:
            if ev.kind in (USER, TOOL_UPDATE):
                continue
            if ev.kind == REASONING:
                text = str(ev.payload.get("text") or "").strip()
                if text:
                    lines.extend(["<details>", "<summary>Thinking</summary>", "", text, "", "</details>", ""])
            elif ev.kind == PLAN:
                items = ev.payload.get("items")
                if isinstance(items, list) and items:
                    lines.append("### Plan")
                    lines.append("")
                    for item in items:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            status, content = str(item[0]), str(item[1])
                            mark = "x" if status == "completed" else ("~" if status == "in_progress" else " ")
                            lines.append(f"- [{mark}] {content}")
                    lines.append("")
            elif ev.kind == TOOL_CALL:
                call_id = str(ev.payload.get("call_id") or "")
                call = merged_calls.get(call_id)
                name = str(call["name"] if call is not None else ev.payload.get("name", "tool"))
                custom_title = call["title"] if call is not None and isinstance(call.get("title"), str) else None
                heading = f"### Tool: `{name}`" + (f" — {custom_title}" if custom_title else "")
                lines.append(heading)
                lines.append("")
                args = call["arguments"] if call is not None else ev.payload.get("arguments")
                if isinstance(args, dict) and args:
                    lines.append(_format_code_block(json.dumps(args, indent=2, ensure_ascii=False), "json"))
                    lines.append("")
                outcome = outcomes_by_call.get(call_id)
                if outcome is not None:
                    rendered_outcomes.add(call_id)
                    status_label = (
                        "Cancelled" if outcome.get("cancelled") else ("Failed" if outcome.get("error") else "Completed")
                    )
                    lines.append(f"**Result ({status_label}):**")
                    lines.append("")
                    out_text = outcome.get("text")
                    if isinstance(out_text, str) and out_text.strip():
                        lines.append(_format_code_block(out_text))
                        lines.append("")
            elif ev.kind == TOOL_RESULT:
                call_id = str(ev.payload.get("call_id") or "")
                if call_id in rendered_outcomes:
                    continue
                status_label = (
                    "Cancelled"
                    if ev.payload.get("cancelled")
                    else ("Failed" if ev.payload.get("error") else "Completed")
                )
                lines.append(f"### Tool Result (`{call_id}`) — {status_label}")
                lines.append("")
                out_text = ev.payload.get("text")
                if isinstance(out_text, str) and out_text.strip():
                    lines.append(_format_code_block(out_text))
                    lines.append("")
            elif ev.kind == LEGACY_TOOL:
                lines.append(f"### Tool: `{ev.payload.get('name', 'tool')}`")
                lines.append("")
            elif ev.kind == SUBAGENT_ACTIVITY:
                agent_name = str(ev.payload.get("name") or ev.payload.get("agent_id") or "subagent")
                status = str(ev.payload.get("status") or "")
                detail = str(ev.payload.get("detail") or "").strip()
                suffix = f": {detail}" if detail else ""
                lines.append(f"> **Subagent** `{agent_name}` ({status}){suffix}")
                lines.append("")
            elif ev.kind == COMPACTION:
                comp_text = str(ev.payload.get("text") or "Context compacted").strip()
                before = ev.payload.get("tokens_before")
                after = ev.payload.get("tokens_after")
                bounds = (
                    f" ({before:,} \u2192 {after:,} tokens)"
                    if isinstance(before, int) and isinstance(after, int)
                    else ""
                )
                lines.append(f"> **Compaction**: {comp_text}{bounds}")
                lines.append("")
            elif ev.kind == ASSISTANT:
                text = str(ev.payload.get("text") or "").strip()
                if text:
                    if not saw_assistant:
                        lines.append("### Assistant")
                        lines.append("")
                        saw_assistant = True
                    lines.append(text)
                    lines.append("")
            elif ev.kind == TURN_END:
                end_text = ev.payload.get("text")
                if not saw_assistant and isinstance(end_text, str) and end_text.strip():
                    lines.append("### Assistant")
                    lines.append("")
                    lines.append(end_text.strip())
                    lines.append("")
                if ev.payload.get("interrupted"):
                    lines.append("> *Turn interrupted.*")
                    lines.append("")
                if isinstance(err := ev.payload.get("error"), str) and err.strip():
                    lines.append(f"> **Error**: {err.strip()}")
                    lines.append("")

    return "\n".join(lines).rstrip() + "\n"
