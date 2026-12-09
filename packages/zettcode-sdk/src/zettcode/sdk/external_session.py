"""Foreground external sessions, independent of the daemon inbox and broker."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from zettcode.engine.storage.layout import claim_workspace
from zettcode.harness import AssistantText, HarnessUnavailable, OpenOptions, Prompt, ToolCall, ToolOutcome, TurnEnd

from .errors import ConfigurationError, SessionLockedError, SessionNotFoundError
from .external_history import ExternalHistory
from .external_turn import read_external_turn
from .harnesses import external_backends


def _journal(workspace: Path, session_id: str) -> ExternalHistory:
    from zettcode.daemon.external import history_for
    from zettcode.daemon.state import Registry

    return history_for(Registry(), str(workspace), session_id)


@dataclass(frozen=True, slots=True)
class ForegroundSession:
    """A handle to a local interactive session with a fixed harness and model."""

    workspace: Path
    id: str
    harness: str
    model: str

    @classmethod
    def create(cls, workspace: Path, harness: str, model: str) -> ForegroundSession:
        """Bind a fresh local session without asking the vendor to run anything."""
        backend = external_backends().get(harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {harness}")
        capabilities = backend.descriptor.capabilities
        if not (capabilities.resume and capabilities.select_model):
            raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
        model = model.strip()
        if not model:
            raise ConfigurationError("Select a model for the external session")
        workspace = workspace.expanduser().resolve()
        session = cls(workspace, str(uuid4()), harness, model)
        journal = _journal(workspace, session.id)
        claim_workspace(journal.path.parent.parent, workspace)
        lock = journal.writer_lock()
        if not lock.acquire():
            raise SessionLockedError(f"External session {session.id} already has a writer")
        try:
            journal.initialize(session.id, harness, model, foreground=True)
        finally:
            lock.release()
        return session

    @classmethod
    def read(cls, workspace: Path, session_id: str) -> ForegroundSession:
        """Read a binding by local ID; a daemon journal is not a foreground session."""
        workspace = workspace.expanduser().resolve()
        journal = _journal(workspace, session_id)
        if not journal.path.is_file() or (binding := journal.foreground_binding()) is None or binding[0] != session_id:
            raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
        _, harness, model = binding
        return cls(workspace, session_id, harness, model)

    async def prompt(
        self,
        prompt: Prompt,
        *,
        on_event: Callable[[AssistantText | ToolCall | ToolOutcome], None] | None = None,
    ) -> TurnEnd:
        """Run one turn using the saved binding. Cancellation leaves a started turn unconfirmed."""
        backend = external_backends().get(self.harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {self.harness}")
        journal = _journal(self.workspace, self.id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
        lock = journal.writer_lock()
        if not lock.acquire():
            raise SessionLockedError(f"External session {self.id} already has a turn running")
        try:
            if self.read(self.workspace, self.id) != self:
                raise ConfigurationError("The requested harness or model does not match the saved session")
            capabilities = backend.descriptor.capabilities
            if not (capabilities.resume and capabilities.select_model):
                raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
            try:
                adapter = backend.load()
            except HarnessUnavailable as error:
                raise ConfigurationError(str(error)) from error
            handle = journal.resume_handle()
            has_turns = journal.has_turns()
            if has_turns and handle is None:
                raise ConfigurationError("External session has history but no vendor resume handle")
            opening = OpenOptions(
                self.id, self.workspace, self.model, resuming=has_turns, resume_handle=handle, has_turns=has_turns
            )
            async with adapter.open(opening) as conversation:
                journal.set_resume_handle(conversation.resume_handle)
                number = journal.begin(prompt, sender="User", via="user", group=None)
                end = await read_external_turn(conversation, prompt, journal, number, on_event=on_event)
                journal.set_resume_handle(conversation.resume_handle)
                detail = {"error_kind": end.error_kind} if end.error_kind is not None else {}
                journal.append(number, "end", text=end.text, error=end.error, interrupted=end.interrupted, **detail)
            return end
        finally:
            lock.release()
