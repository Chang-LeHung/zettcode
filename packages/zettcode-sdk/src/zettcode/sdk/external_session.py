"""Foreground external sessions and their local conversation journals."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from heapq import nlargest
from os import name as os_name
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from zettcode.daemon.external_usage import ExternalUsage, effort_id, model_id, tokens
from zettcode.engine.storage.layout import claim_workspace, find_workspace
from zettcode.filelock import SingletonLock
from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    Capabilities,
    EffortOptions,
    EphemeralEvent,
    HarnessCommand,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    QuestionAnswer,
    QuestionHandler,
    QuestionRequest,
    Tool,
    ToolResult,
    TurnEnd,
    TurnTelemetry,
    VisibleEvent,
)
from zettcode.messaging.relayed import REPLY_TOOL, Relayed

from .errors import ConfigurationError, SessionLockedError, SessionNotFoundError
from .external_effort import confirm_open_effort, discover_effort, open_bound_effort, require_effort, valid_effort_id
from .external_history import ExternalHistory, HistoryPage, concise_external_title, render_external_markdown
from .external_turn import interruptible_external_turn, read_external_turn
from .harness_cache import cached_model_efforts, update_cached_model_efforts
from .harnesses import ExternalBackend, external_backends, sanitize_commands
from .types import SessionInfo

ForegroundApproval = Callable[[ApprovalRequest, ApprovalCapability], Awaitable[ApprovalDecision]]
_APPROVAL_TIMEOUT = 300.0
_QUESTION_TIMEOUT = 300.0


class _UnsetType:
    """Sentinel distinguishing an omitted timeout from ``None`` (wait without deadline)."""


_UNSET = _UnsetType()


class _TurnQuestions:
    """One local batch at a time, on a callback owned by this turn only."""

    def __init__(
        self, session_id: str, present: QuestionHandler, *, timeout: float | None | _UnsetType = _UNSET
    ) -> None:
        self.session_id = session_id
        self.present = present
        self.timeout = _QUESTION_TIMEOUT if isinstance(timeout, _UnsetType) else timeout
        self.active = False
        self.pending: asyncio.Future[tuple[QuestionAnswer, ...] | None] | None = None
        self.seen: set[str] = set()

    async def request(self, request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
        if not (
            self.active
            and isinstance(request, QuestionRequest)
            and request.session_id == self.session_id
            and isinstance(request.request_id, str)
            and 0 < len(request.request_id) <= 256
            and request.request_id.isprintable()
            and request.request_id.strip()
            and request.request_id not in self.seen
            and request.questions
        ):
            return None
        self.seen.add(request.request_id)
        if self.pending is not None:
            return None
        loop = asyncio.get_running_loop()
        deadline = None if self.timeout is None else loop.time() + self.timeout
        try:
            task = self.pending = asyncio.ensure_future(self.present(request))
            task.add_done_callback(self._settled)
            done, _ = await asyncio.wait((task,), timeout=self.timeout)
            in_time = deadline is None or loop.time() < deadline
            if self.active and in_time and done and not task.cancelled():
                # The adapter checks each answer against the original, parsed vendor input.
                answers = task.result()
                if isinstance(answers, tuple) and len(answers) == len(request.questions):
                    return answers
        except Exception:  # noqa: BLE001 - a failed presenter never supplies an answer
            pass
        finally:
            try:
                await self.dismiss()
            finally:
                self.pending = None
        return None

    def close(self) -> None:
        self.active = False
        if self.pending is not None and not self.pending.done():
            self.pending.cancel()

    async def dismiss(self) -> None:
        if (task := self.pending) is not None and not task.done():
            task.cancel()
            # Give the panel's finally block a chance to run, without extending the deadline
            # for a presenter that does not cooperate with cancellation.
            await asyncio.wait((task,), timeout=0)

    @staticmethod
    def _settled(task: asyncio.Future[tuple[QuestionAnswer, ...] | None]) -> None:
        if not task.cancelled():
            task.exception()


class _TurnApprovals:
    """One opt-in route, active only while the vendor turn is being read."""

    def __init__(
        self,
        session_id: str,
        capability: ApprovalCapability,
        present: ForegroundApproval,
        *,
        timeout: float | None | _UnsetType = _UNSET,
    ) -> None:
        self.session_id = session_id
        self.capability = capability
        self.present = present
        self.timeout = _APPROVAL_TIMEOUT if isinstance(timeout, _UnsetType) else timeout
        self.active = False
        self.pending: asyncio.Future[ApprovalDecision] | None = None
        self.seen: set[str] = set()

    async def request(self, request: ApprovalRequest) -> ApprovalDecision:
        if not (
            self.active
            and isinstance(request, ApprovalRequest)
            and request.session_id == self.session_id
            and _approval_text(request.request_id, 256)
            and request.request_id not in self.seen
            and _approval_text(request.action, 256)
            and _approval_text(request.details, 4096)
            and (request.work_dir is None or _approval_text(request.work_dir, 4096))
            and (request.reason is None or _approval_text(request.reason, 4096))
        ):
            return ApprovalDecision.DENY
        self.seen.add(request.request_id)
        if self.pending is not None:
            return ApprovalDecision.DENY
        loop = asyncio.get_running_loop()
        deadline = None if self.timeout is None else loop.time() + self.timeout
        try:
            self.pending = asyncio.ensure_future(self.present(request, self.capability))
            done, _ = await asyncio.wait((self.pending,), timeout=self.timeout)
            in_time = deadline is None or loop.time() < deadline
            if self.active and in_time and done and not self.pending.cancelled():
                decision = self.pending.result()
                if decision is ApprovalDecision.ALLOW_ONCE or (
                    decision is ApprovalDecision.FULL and self.capability is ApprovalCapability.FULL
                ):
                    return decision
        except Exception:  # noqa: BLE001 - no presenter failure is permission
            pass
        finally:
            if self.pending is not None and not self.pending.done():
                self.pending.cancel()
            self.pending = None
        return ApprovalDecision.DENY

    def close(self) -> None:
        self.active = False
        if self.pending is not None:
            self.pending.cancel()


class ForegroundStop(asyncio.Event):
    """Stop a foreground turn and serialize revocation with its nonblocking transport writes."""

    def __init__(self) -> None:
        super().__init__()
        self._guard = Lock()
        self._revoked = False

    def revoke(self) -> None:
        """Permanently bar reply commits without interrupting the turn."""
        with self._guard:
            self._revoked = True

    def set(self) -> None:
        self.revoke()
        super().set()

    def commit(self, send: Callable[[], None]) -> bool:
        with self._guard:
            if self._revoked:
                return False
            send()
            return True


class _InteractionCommit:
    """A turn-local gate for the adapter's nonblocking transport write."""

    def __init__(self, stop: ForegroundStop | None) -> None:
        self._guard = Lock()
        self._closed = False
        self._stop = stop

    def close(self) -> None:
        with self._guard:
            self._closed = True

    def commit(self, send: Callable[[], None] | None) -> bool:
        with self._guard:
            if send is None or self._closed:
                return False
            if self._stop is not None:
                return self._stop.commit(send)
            send()
            return True


def _check_modes(capabilities: Capabilities, workspace_write: bool, collaboration_mode: str) -> None:
    if type(workspace_write) is not bool or collaboration_mode not in ("default", "plan"):
        raise ConfigurationError("Invalid foreground sandbox or collaboration mode")
    if workspace_write and (
        not capabilities.foreground_workspace_write
        or capabilities.foreground_approval not in (ApprovalCapability.ONCE, ApprovalCapability.FULL)
    ):
        raise ConfigurationError("This harness does not support foreground workspace-write with an approval presenter")
    if workspace_write and os_name != "posix":
        raise ConfigurationError("Foreground workspace-write requires a supported POSIX sandbox")
    if collaboration_mode == "plan" and not (capabilities.foreground_plan and capabilities.user_questions):
        raise ConfigurationError("This harness does not support foreground Plan mode")


async def _deny_probe_approval(_request: ApprovalRequest) -> ApprovalDecision:
    # An effort probe can verify a workspace-write binding, but it never submits a turn or approves anything.
    return ApprovalDecision.DENY


def _approval_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and bool(value.strip())


def _workspace_folder(workspace: Path) -> Path:
    from zettcode.daemon.state import Registry

    return find_workspace(Registry().root / "external-history", workspace)


def _journal(workspace: Path, session_id: str) -> ExternalHistory:
    if not _is_uuid(session_id):
        raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
    return ExternalHistory((_workspace_folder(workspace) / session_id / "events.jsonl").absolute())


def _is_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True, slots=True, kw_only=True)
class ForegroundSessionInfo(SessionInfo):
    """A local interactive session in a picker; ``harness`` is its saved harness ID."""

    harness: str


def list_foreground_sessions(workspace: Path, *, limit: int = 20) -> list[ForegroundSessionInfo]:
    """List the newest interactive journals in this workspace without reading turns or loading adapters."""
    folder = _workspace_folder(workspace)
    if not folder.is_dir():
        return []

    def summaries() -> Iterator[ForegroundSessionInfo]:
        for directory in folder.iterdir():
            session_id = directory.name
            if not _is_uuid(session_id):
                continue
            journal = ExternalHistory(directory / "events.jsonl")
            try:
                session = ForegroundSession._read_journal(workspace, session_id, journal)
                stat = journal.path.stat()
                yield ForegroundSessionInfo(
                    session.id,
                    journal.title(),
                    # On platforms without birth time, creation is only a best-effort estimate.
                    datetime.fromtimestamp(getattr(stat, "st_birthtime", stat.st_ctime), timezone.utc),
                    datetime.fromtimestamp(stat.st_mtime, timezone.utc),
                    harness=session.harness,
                    model=session.model,
                )
            except (OSError, ValueError, TypeError, ConfigurationError, SessionNotFoundError):
                continue  # missing or invalid metadata must not hide the other sessions

    return nlargest(limit, summaries(), key=lambda info: (info.updated_at, info.id))


def _acquire_external_writer(journal: ExternalHistory, *, busy_message: str) -> SingletonLock:
    """Acquire ``journal.writer_lock()`` coordinated by the sibling lifecycle lock so delete cannot race open."""
    lifecycle = journal.lifecycle_lock()
    if not lifecycle.acquire(wait=2.0):
        raise SessionLockedError(busy_message)
    try:
        lock = journal.writer_lock()
        if not lock.acquire():
            raise SessionLockedError(busy_message)
        return lock
    finally:
        lifecycle.release()


async def _acquire_external_writer_async(journal: ExternalHistory, *, busy_message: str) -> SingletonLock:
    # The lifecycle lock can wait up to two seconds. If we stop waiting first, release any lock the thread acquires.
    acquire = asyncio.create_task(asyncio.to_thread(_acquire_external_writer, journal, busy_message=busy_message))
    try:
        return await asyncio.shield(acquire)
    except asyncio.CancelledError:

        def _release_abandoned_lock(done: asyncio.Task[SingletonLock]) -> None:
            if not done.cancelled() and done.exception() is None:
                done.result().release()

        acquire.add_done_callback(_release_abandoned_lock)
        raise


def delete_foreground_session(workspace: Path, session_id: str) -> None:
    """Permanently delete a local interactive external session journal when no writer holds its lock.

    Refuses daemon external-history directories (``foreground=False``) so background daemons are never corrupted.

    Raises:
        SessionNotFoundError: No interactive foreground external session with ``session_id`` exists in ``workspace``.
        SessionLockedError: A turn or another process holds the session's writer lock.
    """
    workspace = workspace.expanduser().resolve()
    journal = _journal(workspace, session_id)
    folder = journal.path.parent
    if folder.is_symlink():
        raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
    lifecycle = journal.lifecycle_lock()
    if not lifecycle.acquire():
        raise SessionLockedError(f"External session {session_id} already has a writer")
    try:
        if folder.is_symlink() or not folder.is_dir():
            raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
        summary = journal.summary(session_id)
        if summary is None or not summary.foreground:
            raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
        lock = journal.writer_lock()
        if not lock.acquire():
            raise SessionLockedError(f"External session {session_id} already has a writer")
        released = False
        try:
            # Re-verify under lock so a concurrent replacement cannot delete a non-foreground journal.
            summary_locked = journal.summary(session_id)
            if summary_locked is None or not summary_locked.foreground:
                raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
            if os_name == "nt":
                # Windows cannot unlink an open lock file; keep the sibling lifecycle lock held across release + rmtree.
                lock.release()
                released = True
                shutil.rmtree(folder)
                return
            shutil.rmtree(folder)
        finally:
            if not released:
                lock.release()
    finally:
        lifecycle.release()


def rename_foreground_session(
    workspace: Path,
    session_id: str,
    title: str,
    *,
    auto: bool = False,
    only_if_auto: bool = False,
) -> bool:
    """Persist a user-visible title on a local interactive external session journal.

    When ``only_if_auto=True``, refuses to overwrite a manual user-assigned title and returns ``False``.
    """
    workspace = workspace.expanduser().resolve()
    journal = _journal(workspace, session_id)
    cleaned = title.strip()
    if not cleaned:
        raise ValueError("Session title must not be empty")
    folder = journal.path.parent
    if folder.is_symlink() or not folder.is_dir():
        raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
    lifecycle = journal.lifecycle_lock()
    if not lifecycle.acquire(wait=2.0):
        raise SessionLockedError(f"External session {session_id} already has a writer")
    try:
        if folder.is_symlink() or not folder.is_dir() or not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {session_id} in this workspace")
        ForegroundSession._read_journal(workspace, session_id, journal)
        lock = journal.writer_lock()
        if not lock.acquire():
            raise SessionLockedError(f"External session {session_id} already has a writer")
        try:
            ForegroundSession._read_journal(workspace, session_id, journal)
            if only_if_auto and journal.title() is not None and not journal.is_title_auto():
                return False
            journal.set_title(cleaned, auto=auto)
            return True
        finally:
            lock.release()
    finally:
        lifecycle.release()


def _foreground_status(
    raw: object, unfinished: bool, saved_effort: str | None
) -> tuple[ExternalUsage, str | None, str | None]:
    data = raw if isinstance(raw, dict) else {}
    # A journal without a committed usage snapshot belongs to a session that has not completed a turn yet:
    # its usage is complete from the start, exactly as the first prompt treats it.
    usage = ExternalUsage(complete=True) if raw is None else ExternalUsage.from_wire(raw)
    usage = replace(usage, context=tokens(data.get("context")), window=tokens(data.get("window")))
    if unfinished:
        usage = usage.observe(None)
    effort = saved_effort or effort_id(data.get("effort"))
    return usage, model_id(data.get("model")), effort


@dataclass(frozen=True, slots=True)
class ForegroundSession:
    """A handle to a local interactive session with a fixed harness, model and modes."""

    workspace: Path
    id: str
    harness: str
    model: str
    workspace_write: bool = False
    collaboration_mode: Literal["default", "plan"] = "default"

    @classmethod
    def create(
        cls,
        workspace: Path,
        harness: str,
        model: str,
        *,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
        title: str | None = None,
    ) -> ForegroundSession:
        """Bind a fresh local session without asking the vendor to run anything."""
        return cls._create(
            workspace, harness, model, str(uuid4()), None, workspace_write, collaboration_mode, title=title
        )

    @classmethod
    async def create_with_effort(
        cls,
        workspace: Path,
        harness: str,
        model: str,
        effort: str,
        *,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
        title: str | None = None,
    ) -> ForegroundSession:
        """Confirm a fresh model's effort before writing its local binding; do not submit a turn."""
        backend = cls._effort_backend(harness)
        _check_modes(backend.descriptor.capabilities, workspace_write, collaboration_mode)
        session_id = str(uuid4())
        workspace = workspace.expanduser().resolve()
        handle = None
        if backend.descriptor.capabilities.bound_effort:
            opening = OpenOptions(
                session_id,
                workspace,
                model,
                vendor_managed_tools=True,
                effort=effort,
                workspace_write=workspace_write,
                collaboration_mode=collaboration_mode,
                request_approval=_deny_probe_approval if workspace_write else None,
            )
            handle, levels = await open_bound_effort(backend.load(), opening, backend.descriptor.startup_timeout)
            update_cached_model_efforts(harness, model, levels)
        else:
            opening = OpenOptions(
                session_id,
                workspace,
                model,
                vendor_managed_tools=True,
                effort=effort,
                workspace_write=workspace_write,
                collaboration_mode=collaboration_mode,
                request_approval=_deny_probe_approval if workspace_write else None,
            )
            levels = await discover_effort(backend.load(), opening, backend.descriptor.startup_timeout)
            update_cached_model_efforts(harness, model, levels)
        return await asyncio.to_thread(
            cls._create,
            workspace,
            harness,
            model,
            session_id,
            effort,
            workspace_write,
            collaboration_mode,
            handle=handle,
            title=title,
        )

    @classmethod
    def _create(
        cls,
        workspace: Path,
        harness: str,
        model: str,
        session_id: str,
        effort: str | None,
        workspace_write: bool,
        collaboration_mode: Literal["default", "plan"],
        *,
        handle: str | None = None,
        title: str | None = None,
    ) -> ForegroundSession:
        backend = external_backends().get(harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {harness}")
        capabilities = backend.descriptor.capabilities
        if not (capabilities.resume and capabilities.select_model):
            raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
        model = model.strip()
        if not model:
            raise ConfigurationError("Select a model for the external session")
        _check_modes(capabilities, workspace_write, collaboration_mode)
        workspace = workspace.expanduser().resolve()
        session = cls(workspace, session_id, harness, model, workspace_write, collaboration_mode)
        journal = _journal(workspace, session.id)
        claim_workspace(journal.path.parent.parent, workspace)
        lock = _acquire_external_writer(journal, busy_message=f"External session {session.id} already has a writer")
        try:
            journal.initialize(
                session.id,
                harness,
                model,
                foreground=True,
                effort=effort,
                handle=handle,
                workspace_write=workspace_write,
                collaboration_mode=collaboration_mode,
                title=title,
            )
        finally:
            lock.release()
        return session

    @classmethod
    def read(cls, workspace: Path, session_id: str) -> ForegroundSession:
        """Read a binding by local ID; a daemon journal is not a foreground session."""
        workspace = workspace.expanduser().resolve()
        return cls._read_journal(workspace, session_id, _journal(workspace, session_id))

    @classmethod
    def adopt_daemon(
        cls,
        workspace: Path,
        session_id: str,
        *,
        model: str | None = None,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
    ) -> ForegroundSession:
        """Cold-handoff a stopped external daemon journal to foreground interactive ownership.

        Refuses any session whose daemon record is currently live or whose journal writer lock is held.
        If the journal is already a foreground session, returns its binding unchanged.
        """
        from zettcode.daemon.state import Registry

        workspace = workspace.expanduser().resolve()
        journal = _journal(workspace, session_id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No external session {session_id} in this workspace")
        registry = Registry()
        record = registry.find(session_id)
        if record is not None and record.alive:
            raise SessionLockedError(
                f"External daemon {session_id} is currently running; stop it before resuming in foreground"
            )
        lock = _acquire_external_writer(
            journal,
            busy_message=f"External session {session_id} is currently open in another process",
        )
        try:
            if not journal.path.is_file():
                raise SessionNotFoundError(f"No external session {session_id} in this workspace")
            record = registry.find(session_id)
            if record is not None and record.alive:
                raise SessionLockedError(
                    f"External daemon {session_id} is currently running; stop it before resuming in foreground"
                )
            summary = journal.summary(session_id)
            if summary is None:
                raise SessionNotFoundError(f"No external session {session_id} in this workspace")
            if summary.foreground:
                return cls._read_journal(workspace, session_id, journal)
            backend = external_backends().get(summary.harness)
            if backend is None:
                raise ConfigurationError(f"Unknown external harness: {summary.harness}")
            capabilities = backend.descriptor.capabilities
            if not (capabilities.resume and capabilities.select_model):
                raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
            _check_modes(capabilities, workspace_write, collaboration_mode)
            daemon_model = (
                record.state.model
                if record is not None and record.state is not None and record.state.harness == summary.harness
                else None
            )
            resolved_model = (
                (model.strip() if isinstance(model, str) else "")
                or (summary.model or "").strip()
                or (summary.effective_model or "").strip()
                or (daemon_model or "").strip()
            )
            if not resolved_model:
                raise ConfigurationError(
                    f"External daemon {session_id} has no recorded model; specify a model to adopt it in foreground"
                )
            journal.adopt_foreground(
                session_id,
                model=resolved_model,
                workspace_write=workspace_write,
                collaboration_mode=collaboration_mode,
            )
            if (
                journal.title() is None
                and record is not None
                and record.state is not None
                and record.state.title
                and record.state.title != backend.title
            ):
                journal.set_title(record.state.title)
            return cls._read_journal(workspace, session_id, journal)
        finally:
            lock.release()

    @property
    def journal_path(self) -> Path:
        """Return the local journal file path for this foreground external session."""
        return _journal(self.workspace, self.id).path

    def export_markdown(self, path: str | Path | None = None) -> Path:
        """Export this foreground external session's local history turns to a Markdown file."""
        if self.read(self.workspace, self.id) != self:
            raise ConfigurationError("The requested harness, model or modes do not match the saved session")
        journal = _journal(self.workspace, self.id)
        markdown = render_external_markdown(journal, workspace=self.workspace)
        if path is None:
            target = self.workspace / f"zettcode-{self.id[:8]}.md"
        else:
            candidate = Path(path).expanduser()
            target = candidate if candidate.is_absolute() else self.workspace / candidate
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
        return target.resolve()

    @classmethod
    def _read_journal(cls, workspace: Path, session_id: str, journal: ExternalHistory) -> ForegroundSession:
        missing = f"No interactive external session {session_id} in this workspace"
        try:
            binding = journal.foreground_binding()
        except FileNotFoundError as error:
            if journal.path.exists():
                raise ConfigurationError(f"Missing metadata for external session {session_id}") from error
            raise SessionNotFoundError(missing) from error
        except (ValueError, TypeError, OSError) as error:
            raise ConfigurationError(f"Cannot read metadata for external session {session_id}: {error}") from error
        if binding is None:
            raise SessionNotFoundError(missing)
        if binding[0] != session_id:
            raise ConfigurationError(f"Metadata for external session {session_id} names a different session")
        if not journal.path.is_file():
            raise ConfigurationError(f"Missing journal for external session {session_id}")
        _, harness, model, workspace_write, collaboration_mode = binding
        return cls(workspace, session_id, harness, model, workspace_write, collaboration_mode)

    def history(self, *, before: int | None = None, limit: int = 50) -> HistoryPage:
        """Read a page of local visible events without opening the harness or taking a writer lock."""
        if self.read(self.workspace, self.id) != self:
            raise ConfigurationError("The requested harness, model or modes do not match the saved session")
        try:
            return _journal(self.workspace, self.id).page(
                session_id=self.id, harness=self.harness, before=before, limit=limit
            )
        except (ValueError, TypeError, OSError) as error:
            raise ConfigurationError(f"Cannot read history for external session {self.id}: {error}") from error

    def saved_status(self) -> tuple[ExternalUsage, str | None, str | None]:
        """Read the last foreground measurement without opening the vendor conversation."""
        journal = _journal(self.workspace, self.id)
        raw, unfinished = journal.latest_daemon_usage()
        return _foreground_status(raw, unfinished, journal.effort())

    def saved_effort(self) -> str | None:
        """Read the last confirmed selection without loading the vendor adapter."""
        return _journal(self.workspace, self.id).effort()

    def saved_title(self) -> str | None:
        """Read the persisted user-visible title without loading the vendor adapter."""
        summary = _journal(self.workspace, self.id).summary(self.id)
        return summary.title if summary is not None else None

    def has_turns(self) -> bool:
        """Return whether at least one user turn has been recorded in this local journal."""
        return _journal(self.workspace, self.id).has_turns()

    def is_title_auto(self) -> bool:
        """Return whether the saved title is an auto-derived Turn-1 provisional title."""
        return _journal(self.workspace, self.id).is_title_auto()

    async def use_model(
        self,
        model: str,
        *,
        effort: str | None | _UnsetType = _UNSET,
    ) -> ForegroundSession:
        """Switch the active model within this session's bound harness while idle."""
        backend = external_backends().get(self.harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {self.harness}")
        capabilities = backend.descriptor.capabilities
        if not (capabilities.resume and capabilities.select_model):
            raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
        cleaned = model.strip()
        if not cleaned or ":" in cleaned or any(ch.isspace() for ch in cleaned):
            raise ConfigurationError("Select a valid model for the external session")
        if not isinstance(effort, _UnsetType) and effort is not None:
            if not (capabilities.select_effort or capabilities.open_effort or capabilities.bound_effort):
                raise ConfigurationError(f"{backend.title} does not support selecting reasoning effort")
            if not valid_effort_id(effort):
                raise ConfigurationError("Invalid reasoning effort ID")
        from zettcode.daemon.state import Registry

        journal = _journal(self.workspace, self.id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
        registry = Registry()
        record = registry.find(self.id)
        if record is not None and record.alive:
            raise SessionLockedError(
                f"External daemon {self.id} is currently running; stop it before modifying in foreground"
            )
        lock = await _acquire_external_writer_async(
            journal, busy_message=f"External session {self.id} is busy; wait for the current operation to finish"
        )
        try:
            if not journal.path.is_file():
                raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
            record = registry.find(self.id)
            if record is not None and record.alive:
                raise SessionLockedError(
                    f"External daemon {self.id} is currently running; stop it before modifying in foreground"
                )
            if self.read(self.workspace, self.id) != self:
                raise ConfigurationError("The requested harness, model or modes do not match the saved session")
            if isinstance(effort, _UnsetType):
                journal.set_model(cleaned)
            else:
                journal.set_model(cleaned, effort=effort)
            return self.read(self.workspace, self.id)
        finally:
            lock.release()

    async def use_modes(
        self,
        *,
        workspace_write: bool | None = None,
        collaboration_mode: Literal["default", "plan"] | None = None,
    ) -> ForegroundSession:
        """Update foreground sandbox and collaboration modes between turns while idle."""
        backend = external_backends().get(self.harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {self.harness}")
        next_write = self.workspace_write if workspace_write is None else workspace_write
        next_collab = self.collaboration_mode if collaboration_mode is None else collaboration_mode
        journal = _journal(self.workspace, self.id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
        if journal.has_turns():
            raise ConfigurationError("Foreground modes are fixed for this session.")
        _check_modes(backend.descriptor.capabilities, next_write, next_collab)
        lock = await _acquire_external_writer_async(
            journal, busy_message=f"External session {self.id} is busy; wait for the current operation to finish"
        )
        try:
            if not journal.path.is_file():
                raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
            if journal.has_turns():
                raise ConfigurationError("Foreground modes are fixed for this session.")
            if self.read(self.workspace, self.id) != self:
                raise ConfigurationError("The requested harness, model or modes do not match the saved session")
            journal.set_foreground_modes(workspace_write=next_write, collaboration_mode=next_collab)
            return self.read(self.workspace, self.id)
        finally:
            lock.release()

    def can_bind_broker_tools(self, *, allow_unbound: bool = False) -> bool:
        """Whether this binding can host broker tools, independently of the caller's trust decision."""
        backend = external_backends().get(self.harness)
        if backend is None:
            return False
        if backend.descriptor.capabilities.foreground_resume_tools:
            return True
        journal = _journal(self.workspace, self.id)
        try:
            if not journal.has_turns():
                return allow_unbound
            return journal.has_foreground_messaging()
        except (OSError, TypeError, ValueError):
            return False

    @staticmethod
    def _effort_backend(harness: str) -> ExternalBackend:
        backend = external_backends().get(harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {harness}")
        capabilities = backend.descriptor.capabilities
        if not (capabilities.select_effort or capabilities.bound_effort):
            raise ConfigurationError(f"{backend.title} does not support selecting reasoning effort")
        return backend

    @classmethod
    async def bind_efforts(
        cls,
        workspace: Path,
        harness: str,
        model: str,
        *,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
        title: str | None = None,
    ) -> tuple[ForegroundSession, EffortOptions]:
        """Bind a vendor that needs a real, resumable conversation for its model-specific catalog."""
        backend = cls._effort_backend(harness)
        if not backend.descriptor.capabilities.bound_effort:
            raise ConfigurationError(f"{backend.title} does not require a conversation for reasoning effort discovery")
        _check_modes(backend.descriptor.capabilities, workspace_write, collaboration_mode)
        workspace = workspace.expanduser().resolve()
        session_id = str(uuid4())
        opening = OpenOptions(
            session_id,
            workspace,
            model,
            vendor_managed_tools=True,
            workspace_write=workspace_write,
            collaboration_mode=collaboration_mode,
            request_approval=_deny_probe_approval if workspace_write else None,
        )
        handle, levels = await open_bound_effort(backend.load(), opening, backend.descriptor.startup_timeout)
        update_cached_model_efforts(harness, model, levels)
        session = await asyncio.to_thread(
            cls._create,
            workspace,
            harness,
            model,
            session_id,
            None,
            workspace_write,
            collaboration_mode,
            handle=handle,
            title=title,
        )
        return session, levels

    @classmethod
    async def draft_efforts(
        cls,
        workspace: Path,
        harness: str,
        model: str,
        *,
        workspace_write: bool = False,
        collaboration_mode: Literal["default", "plan"] = "default",
    ) -> EffortOptions:
        """Discover an unbound model's choices without opening persistent vendor state."""
        backend = cls._effort_backend(harness)
        _check_modes(backend.descriptor.capabilities, workspace_write, collaboration_mode)
        cached = cached_model_efforts(harness, model, workspace)
        if cached is not None:
            return cached
        opening = OpenOptions(
            str(uuid4()),
            workspace,
            model,
            vendor_managed_tools=True,
            workspace_write=workspace_write,
            collaboration_mode=collaboration_mode,
            request_approval=_deny_probe_approval if workspace_write else None,
        )
        result = await discover_effort(backend.load(), opening, backend.descriptor.startup_timeout)
        update_cached_model_efforts(harness, model, result)
        return result

    async def efforts(self) -> EffortOptions:
        """Refresh the provider's choices for the exact saved binding, without writing history."""
        return await self._effort_options(None)

    async def use_effort(self, effort: str) -> None:
        """Confirm and save an exact provider choice for future turns, only while idle."""
        await self._effort_options(effort)

    async def _effort_options(self, effort: str | None) -> EffortOptions:
        backend = self._effort_backend(self.harness)
        from zettcode.daemon.state import Registry

        journal = _journal(self.workspace, self.id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
        registry = Registry()
        record = registry.find(self.id)
        if record is not None and record.alive:
            raise SessionLockedError(
                f"External daemon {self.id} is currently running; stop it before modifying in foreground"
            )
        lock = await _acquire_external_writer_async(
            journal, busy_message=f"External session {self.id} is busy; wait for the current operation to finish"
        )
        try:
            if not journal.path.is_file():
                raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
            record = registry.find(self.id)
            if record is not None and record.alive:
                raise SessionLockedError(
                    f"External daemon {self.id} is currently running; stop it before modifying in foreground"
                )
            if self.read(self.workspace, self.id) != self:
                raise ConfigurationError("The requested harness, model or modes do not match the saved session")
            _check_modes(backend.descriptor.capabilities, self.workspace_write, self.collaboration_mode)
            handle, has_turns = journal.resume_handle(), journal.has_turns()
            if has_turns and not handle:
                raise ConfigurationError("External session has history but no vendor resume handle")
            bound = backend.descriptor.capabilities.bound_effort
            cached = cached_model_efforts(self.harness, self.model, self.workspace)
            if effort is None and cached is not None and cached.options:
                saved = journal.effort()
                effective = (
                    saved if (saved is not None and any(o.id == saved for o in cached.options)) else cached.current
                )
                return EffortOptions(cached.options, effective)
            resuming = has_turns or (bound and handle is not None)
            opening = OpenOptions(
                self.id,
                self.workspace,
                self.model,
                resuming=resuming,
                resume_handle=handle if resuming else None,
                has_turns=has_turns,
                vendor_managed_tools=True,
                effort=effort,
                workspace_write=self.workspace_write,
                collaboration_mode=self.collaboration_mode,
                request_approval=_deny_probe_approval if self.workspace_write else None,
            )
            if bound:
                opened_handle, result = await open_bound_effort(
                    backend.load(), opening, backend.descriptor.startup_timeout
                )
                if effort is not None or not resuming:
                    journal.set_effort(effort if effort is not None else journal.effort(), handle=opened_handle)
            else:
                result = await discover_effort(backend.load(), opening, backend.descriptor.startup_timeout)
                if effort is not None:
                    journal.set_effort(effort)
            update_cached_model_efforts(self.harness, self.model, result)
            return result
        finally:
            lock.release()

    async def prompt(
        self,
        prompt: Prompt,
        *,
        on_event: Callable[[VisibleEvent], None] | None = None,
        on_preview: Callable[[str | None], None] | None = None,
        on_ephemeral: Callable[[EphemeralEvent], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        on_commands: Callable[[tuple[HarnessCommand, ...]], None] | None = None,
        on_approval: ForegroundApproval | None = None,
        on_question: QuestionHandler | None = None,
        approval_timeout: float | None | _UnsetType = _UNSET,
        question_timeout: float | None | _UnsetType = _UNSET,
        stop: asyncio.Event | None = None,
        tools: tuple[Tool, ...] = (),
        is_current: Callable[[], bool] | None = None,
        relayed: Relayed | None = None,
    ) -> TurnEnd:
        """Run a bound turn with optional local presenters and turn-scoped host tools.

        ``on_preview`` receives transient text deltas (or None to discard them), not journal events.
        The presenter must also discard its preview when a visible event commits or this call exits.
        ``on_ready`` runs after the exact vendor conversation opens and its binding and prompt are journaled.

        For workspace-write or Plan, a caller providing ``is_current`` must pass a
        ``ForegroundStop`` and call its ``revoke()`` (or ``set()`` to also interrupt)
        before giving up ownership. The predicate is only checked on the event loop;
        revocation is serialized with the adapter's actual transport write.

        A caller submitting relayed text must authorize broker-initiated turns with normal vendor permissions.
        """
        backend = external_backends().get(self.harness)
        if backend is None:
            raise ConfigurationError(f"Unknown external harness: {self.harness}")
        capabilities = backend.descriptor.capabilities
        if relayed is not None and (
            not capabilities.foreground_broker
            or relayed.direct
            or relayed.images
            or relayed.batch
            or not relayed.text.strip()
        ):
            raise ValueError("Foreground relay requires one ordinary text message and a broker-capable harness")
        journal = _journal(self.workspace, self.id)
        if not journal.path.is_file():
            raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
        lock = await _acquire_external_writer_async(
            journal, busy_message=f"External session {self.id} already has a turn running"
        )
        try:
            if not journal.path.is_file():
                raise SessionNotFoundError(f"No interactive external session {self.id} in this workspace")
            if self.read(self.workspace, self.id) != self:
                raise ConfigurationError("The requested harness, model or modes do not match the saved session")
            if not (capabilities.resume and capabilities.select_model):
                raise ConfigurationError(f"{backend.title} does not support resumable model-bound sessions")
            _check_modes(capabilities, self.workspace_write, self.collaboration_mode)
            explicit_review = self.workspace_write or self.collaboration_mode == "plan"
            review_stop = stop if isinstance(stop, ForegroundStop) else None
            if explicit_review and review_stop is None:
                if is_current is not None:
                    raise ConfigurationError("Interactive foreground ownership requires ForegroundStop")
                if stop is not None:
                    raise ConfigurationError("Stopping an interactive foreground turn requires ForegroundStop")
            if self.workspace_write and on_approval is None:
                raise ConfigurationError("Foreground workspace-write requires a live approval presenter")
            try:
                adapter = backend.load()
            except HarnessUnavailable as error:
                raise ConfigurationError(str(error)) from error
            handle = journal.resume_handle()
            has_turns = journal.has_turns()
            if has_turns and not handle:
                raise ConfigurationError("External session has history but no vendor resume handle")
            resuming = has_turns or (capabilities.bound_effort and handle is not None)
            track_messaging = not capabilities.foreground_resume_tools
            if track_messaging and resuming and not journal.has_foreground_messaging():
                # The vendor's saved conversation cannot acquire tools on resume.
                tools = ()
            can_reply = any(tool.name == REPLY_TOOL for tool in tools)
            if track_messaging and relayed is not None and not can_reply:
                raise ConfigurationError(f"This {backend.title} session has no active broker reply tools")
            effort = journal.effort()
            require_effort(adapter, effort)
            active = False
            tool_tasks: set[asyncio.Task[ToolResult]] = set()

            def current() -> bool:
                return active and (stop is None or not stop.is_set()) and (is_current is None or is_current())

            def scoped(tool: Tool) -> Tool:
                async def call(arguments: Mapping[str, object]) -> ToolResult:
                    if not current():
                        return ToolResult("No active foreground turn.", True)

                    async def invoke() -> ToolResult:
                        if not current():
                            return ToolResult("No active foreground turn.", True)
                        return await tool.call(arguments)

                    task = asyncio.create_task(invoke())
                    tool_tasks.add(task)
                    try:
                        result = await task
                        return result if current() else ToolResult("No active foreground turn.", True)
                    finally:
                        tool_tasks.discard(task)

                return replace(tool, call=call)

            capability = capabilities.foreground_approval
            approvals = (
                _TurnApprovals(self.id, capability, on_approval, timeout=approval_timeout)
                if isinstance(capability, ApprovalCapability)
                and on_approval is not None
                and (self.workspace_write or not capabilities.foreground_workspace_write)
                else None
            )
            questions = (
                _TurnQuestions(self.id, on_question, timeout=question_timeout)
                if capabilities.user_questions
                and (
                    self.collaboration_mode == "plan" or not (capabilities.foreground_plan or capabilities.daemon_plan)
                )
                and on_question is not None
                else None
            )
            commit = _InteractionCommit(review_stop) if explicit_review else None

            def close_interactions() -> None:
                nonlocal active
                if commit is not None:
                    commit.close()
                if not active:
                    return
                active = False
                for task in tool_tasks:
                    if not task.done():
                        task.cancel()
                if approvals is not None:
                    approvals.close()
                if questions is not None:
                    questions.close()

            async def approve_current(request: ApprovalRequest) -> ApprovalDecision:
                if approvals is None or not current():
                    return ApprovalDecision.DENY
                answer = await approvals.request(request)
                return answer if current() else ApprovalDecision.DENY

            async def question_current(request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
                if questions is None or not current():
                    return None
                answer = await questions.request(request)
                return answer if current() else None

            if stop is not None and stop.is_set():
                return TurnEnd(interrupted=True)
            opening = OpenOptions(
                self.id,
                self.workspace,
                self.model,
                resuming=resuming,
                resume_handle=handle if resuming else None,
                has_turns=has_turns,
                tools=tuple(scoped(tool) for tool in tools),
                request_approval=approve_current if approvals is not None else None,
                request_question=question_current if questions is not None else None,
                vendor_managed_tools=True,
                operator_approval=capabilities.operator_approval,
                effort=effort,
                workspace_write=self.workspace_write,
                collaboration_mode=self.collaboration_mode,
                commit_interaction=commit.commit if commit is not None else None,
                preview_text=on_preview is not None or on_ephemeral is not None,
            )
            async with AsyncExitStack() as stack:
                if stop is None:
                    conversation = await stack.enter_async_context(adapter.open(opening))
                else:
                    owner = asyncio.current_task()
                    assert owner is not None
                    stopping_open = False

                    async def cancel_open() -> None:
                        nonlocal stopping_open
                        await stop.wait()
                        stopping_open = True
                        owner.cancel()

                    watcher = asyncio.create_task(cancel_open())
                    try:
                        conversation = await stack.enter_async_context(adapter.open(opening))
                    except asyncio.CancelledError:
                        if not stopping_open:
                            raise
                        return TurnEnd(interrupted=True)
                    finally:
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)
                    if stop.is_set():
                        return TurnEnd(interrupted=True)
                if relayed is not None and is_current is not None and not is_current():
                    return TurnEnd(interrupted=True)
                confirm_open_effort(adapter, conversation, effort)
                if resuming and conversation.resume_handle != handle:
                    raise ConfigurationError("External harness did not reopen the saved vendor conversation")
                journal.set_resume_handle(
                    conversation.resume_handle,
                    foreground_messaging=can_reply if track_messaging and not resuming else None,
                )
                if relayed is None and not has_turns and journal.title() is None:
                    if (auto_title := concise_external_title(prompt.text)) is not None:
                        journal.set_title(auto_title, auto=True)
                raw, unfinished = journal.latest_daemon_usage()
                previous, previous_model, previous_effort = _foreground_status(raw, unfinished, effort)
                if relayed is None:
                    number = journal.begin(prompt, sender="User", via="user", group=None)
                    vendor_prompt = prompt
                else:
                    number = journal.begin(
                        Prompt(relayed.text),
                        sender=relayed.sender,
                        via=relayed.via,
                        group=relayed.group,
                        sender_id=relayed.sender_id,
                    )
                    vendor_prompt = Prompt(relayed.framed())
                if on_ready is not None:
                    on_ready()
                if on_commands is not None:
                    available = sanitize_commands(conversation.available_commands)
                    if available:
                        on_commands(available)
                active = True
                if approvals is not None:
                    approvals.active = True
                if questions is not None:
                    questions.active = True

                async def revoke_on_stop(signal: asyncio.Event) -> None:
                    await signal.wait()
                    close_interactions()

                revoker = asyncio.create_task(revoke_on_stop(stop)) if stop is not None else None
                try:
                    stream = read_external_turn(
                        conversation,
                        vendor_prompt,
                        journal,
                        number,
                        on_event=on_event,
                        on_preview=on_preview,
                        on_ephemeral=on_ephemeral,
                        on_terminal=close_interactions,
                    )
                    if stop is None or capabilities.interrupt_timeout is None:
                        end = await stream
                    else:
                        end = await interruptible_external_turn(
                            conversation,
                            stream,
                            stop,
                            capabilities.interrupt_timeout,
                            revoke=close_interactions if commit is not None else None,
                        )
                finally:
                    if revoker is not None:
                        revoker.cancel()
                    close_interactions()
                    if questions is not None:
                        await questions.dismiss()
                journal.set_resume_handle(conversation.resume_handle)
                if on_commands is not None:
                    available = sanitize_commands(conversation.available_commands)
                    if available:
                        on_commands(available)
                telemetry = end.telemetry or TurnTelemetry()
                if telemetry.quota_windows:
                    from zettcode.daemon.state import Registry

                    from .external_quotas import record_turn_quota_windows

                    record_turn_quota_windows(self.harness, telemetry.quota_windows, store=Registry().root)
                measured_model = model_id(telemetry.model) or model_id(conversation.confirmed_model)
                measured_effort = effort_id(telemetry.effort) or effort_id(conversation.confirmed_effort)
                end = replace(end, telemetry=replace(telemetry, model=measured_model, effort=measured_effort))
                usage = previous.observe(end.telemetry)
                end_extra: dict[str, object] = {}
                if end.stop_reason is not None:
                    end_extra["stop_reason"] = end.stop_reason
                journal.append(
                    number,
                    "end",
                    text=end.text,
                    error=end.error,
                    error_kind=end.error_kind,
                    interrupted=end.interrupted,
                    usage={
                        **usage.to_wire(),
                        "context": usage.context,
                        "window": usage.window,
                        "model": measured_model or previous_model,
                        "effort": measured_effort or previous_effort,
                    },
                    **end_extra,
                )
            return end
        finally:
            lock.release()
