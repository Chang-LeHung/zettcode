"""ZettCode's copy of visible external conversation history, not the vendor's resume state."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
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
                json.dump(fields, target, ensure_ascii=False)
                target.write("\n")
                target.close()
                temporary.replace(self._metadata_path)
            finally:
                temporary.unlink(missing_ok=True)

    def daemon_resume(self, session_id: str, harness: str, *, require_existing: bool) -> _Metadata | None:
        """Validate the previous journal before opening the vendor, without writing anything."""
        try:
            metadata = self._metadata()
        except FileNotFoundError:
            if require_existing or self.path.exists():
                raise ValueError("external history metadata is missing; refusing to recreate it") from None
            return None
        if not self.path.is_file():
            raise ValueError("external history journal is missing; refusing to recreate it")
        if (metadata.session_id, metadata.harness, metadata.foreground) != (session_id, harness, False):
            raise ValueError("external history belongs to another session or harness")
        return metadata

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
    ) -> None:
        if foreground and not model:
            raise ValueError("an interactive external conversation needs a model")
        if not foreground and (workspace_write or collaboration_mode != "default"):
            raise ValueError("only foreground journals bind interactive modes")
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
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
            cleaned_title = title.strip() or None if isinstance(title, str) else None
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
            if foreground or metadata.foreground:
                raise ValueError("an interactive external conversation cannot be reinitialized")
            metadata = replace(
                metadata,
                model=model,
                # An observation belongs to the selection it was made under; a different request retires it.
                effective_model=metadata.effective_model if metadata.model == model else None,
                handle=handle or metadata.handle,
                effort=effort or metadata.effort,
                daemon_messaging=metadata.daemon_messaging if daemon_messaging is None else daemon_messaging,
                parent_session_id=parent_session_id or metadata.parent_session_id,
            )
        self._save_metadata(metadata)
        self._append(0, "open", {"model": model})

    def summary(self, session_id: str) -> _Metadata | None:
        """Read the journal's index, without opening the conversation or exposing its resume handle."""
        try:
            metadata = self._metadata()
            if (
                not self.path.is_file()
                or metadata.session_id != session_id
                or not isinstance(metadata.harness, str)
                or type(metadata.foreground) is not bool
                or (metadata.parent_session_id is not None and not isinstance(metadata.parent_session_id, str))
                or (metadata.title is not None and not isinstance(metadata.title, str))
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
        return self._latest_turn() > 0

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

    def set_title(self, title: str | None) -> None:
        metadata = self._metadata()
        cleaned = title.strip() if isinstance(title, str) else None
        normalized = cleaned or None
        if metadata.title != normalized:
            self._save_metadata(replace(metadata, title=normalized))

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

    def begin(self, prompt: Prompt, *, sender: str, via: str, group: str | None, sender_id: str | None = None) -> int:
        turn = self._latest_turn() + 1
        payload = {**asdict(prompt), "sender": sender, "via": via, "group": group}
        if sender_id is not None:
            payload["sender_id"] = sender_id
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
