"""Starting a daemon and stopping one: the process behind a :class:`~.state.Record`.

A daemon outlives the terminal that started it, so it is started detached: its own session on POSIX, its own
process group on Windows, no inherited standard input, and its output in a file rather than in whatever window
happened to run the command. :class:`Daemons` is the whole of it — ``start`` waits for the daemon to say it is
ready, so a start that returns is a session another agent can message; ``stop`` is SIGTERM, then SIGKILL, then the
record goes.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal, NoReturn

from zettcode.sdk.harnesses import (
    daemon_modes,
    daemon_supported,
    external_backends,
    external_harness_title,
    harness_ids,
)
from zettcode.wire import HARNESS_ZETTCODE

from . import CHILD_STATE_ENV, COLLABORATION_MODES, HARNESS_AGY, PERMISSIONS, PLUGIN_ARGS_ENV, SPAWN_PERMISSIONS
from .state import START_SECONDS, Record, Registry, State, TitleUpdate, pid_runs

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Mapping

    from zettcode.harness import Capabilities
    from zettcode.sdk.external_history import ExternalHistory, _Metadata

    from .run import Options

#: How long a stop may take before the process is killed outright.
KILL_GRACE = 5.0

#: How often a caller looks for the state file its child or daemon writes.
POLL_SECONDS = 0.05

#: A live title request normally lands within one heartbeat (five seconds).
TITLE_SECONDS = 8.0

#: How long a caller that already read its acknowledgement keeps trying to clear the slot.
ACK_CLEAR_SECONDS = 2.0

__all__ = ["Daemons", "KILL_GRACE", "SpawnFailed", "StillRunning", "StillWorking", "UpdateFailed"]


class SpawnFailed(RuntimeError):
    """A daemon was started and never became reachable."""

    def __init__(self, said: str, log: Path | None = None) -> None:
        """Carry the reason, and the file the child's first words went to."""
        super().__init__(said)
        self.log = log


class UpdateFailed(RuntimeError):
    """What a reader asked to change about a daemon cannot be changed, and why."""


class StillWorking(RuntimeError):
    """A daemon was asked to stop in the middle of a turn without ``force``."""


class StillRunning(RuntimeError):
    """A daemon was asked to be deleted while its process still runs."""


class Daemons:
    """The running daemons of one registry: start one, stop one, and keep the directories between the two.

    The registry is all the state there is; this class is only what a process does to it, so a command holding one
    can start, stop and list without passing a folder around.
    """

    def __init__(self, registry: Registry | None = None) -> None:
        """Work on ``registry``, or on the machine's own."""
        self.registry = registry if registry is not None else Registry()

    # -- starting ----------------------------------------------------------------------------------
    def start(
        self,
        workspace: Path,
        *,
        model: str | None = None,
        effort: str | None = None,
        resume: str | None = None,
        name: str | None = None,
        title: str | None = None,
        permission: str | None = None,
        collaboration_mode: Literal["default", "plan"] | None = None,
        system_prompt: str | None = None,
        plugin_arguments: Mapping[str, Mapping[str, object]] | None = None,
        plugin_state: dict[str, dict[str, object]] | None = None,
        parent_session_id: str | None = None,
        compact_percent: float | None = None,
        harness: str | None = None,
        inherited_permission: str | None = None,
        expected_stopped_token: str | None = None,
        expected_permission_revision: str | None = None,
        result_file: str | None = None,
    ) -> Record:
        """Start one daemon in ``workspace`` and return the record it wrote once it was reachable.

        Args:
            workspace: The directory the session works in.
            model: The model to run on, or ``None`` for the first configured.
            effort: The reasoning level, or ``None`` for the model's own default.
            resume: A stored session to continue, or ``None`` for a fresh one.
            harness: The harness to run, defaulting to the saved harness on resume, or ZettCode when fresh.
            name: A label to record beside the session, so ``daemon list`` says what it is for.
            title: What to call the session. ``None`` lets it name itself from its first answer.
            permission: Defaults to ``full`` for ZettCode and ``auto`` for new Claude Code daemons.
                An omitted permission on resume retains the level in the daemon's record.
            collaboration_mode: An independent mode for capable harnesses, defaulting to the saved mode on resume.
            inherited_permission: An active client's default for a native session with no daemon record.
            expected_stopped_token: For a settings restart, require this stopped launch at the child's claim.
            expected_permission_revision: Require the same permission write at the child's claim.
            system_prompt: A role for the daemon, appended to the system prompt of every request it makes.
            plugin_arguments: Values the plugin options parsed, handed to the child as JSON.
            parent_session_id: Attach to this live broker session. ``self`` resolves the exact caller from the
                shell marker ``spawn`` was run in; a saved attachment survives resuming, even if its parent has
                gone offline, and cannot be changed.
            compact_percent: Override the automatic compaction threshold for this process only.

        Raises:
            SpawnFailed: The permission, workspace or parent is unusable, the compaction percentage is invalid,
                the process exited, or it never became reachable in :data:`~.state.START_SECONDS`.
        """
        if compact_percent is not None and not 0 < compact_percent <= 100:
            raise SpawnFailed("--compact must be greater than 0 and at most 100")
        workspace = workspace.expanduser().resolve()
        if permission is not None and permission not in SPAWN_PERMISSIONS:
            raise SpawnFailed(f"a daemon's permission is one of {', '.join(SPAWN_PERMISSIONS)}, not {permission!r}")
        if harness is not None and harness not in harness_ids():
            raise SpawnFailed(f"a daemon's harness is one of {', '.join(harness_ids())}, not {harness!r}")
        if not workspace.is_dir():
            # Popen's own refusal for a missing cwd is a FileNotFoundError that says nothing about the argument.
            raise SpawnFailed(f"{workspace} is not a directory, so a daemon has nowhere to work")
        parent_session_id = _resolve_parent_session_id(parent_session_id)
        if title is not None and not title.strip():
            # The daemon would be started and then fail to name itself; refusing here says which argument it was.
            raise SpawnFailed("a session's title needs at least one character")
        system_prompt = None if system_prompt is None else system_prompt.strip()
        if system_prompt is not None and not system_prompt:
            # A blank role is not a role: the daemon would run with the usual prompt and the reader would think it
            # had one. Refused here, like a blank title, and with the argument named.
            raise SpawnFailed("a system prompt needs at least one character")
        from zettcode.engine.plugins.children import MAX_HANDOFF_BYTES, encode_child_state, validate_child_state

        # The child opens the stripped id through the SDK, so look up that same record here.
        resume = resume.strip() if resume is not None else None
        previous = self.registry.find(resume) if resume is not None else None
        try:
            if plugin_state is not None:
                plugin_state = validate_child_state(plugin_state)
            # Snapshot before the child can replace the sole durable descriptor. Omitted arguments keep the
            # saved values centrally, so SDK, CLI and companion resumes all behave the same way.
            if previous is not None and previous.state is None:
                from .state import STATE_FILE

                try:
                    (previous.folder / STATE_FILE).stat()
                except FileNotFoundError:
                    previous = None  # An ordinary session with no saved daemon backend is safe to resume.
                except OSError as error:
                    raise SpawnFailed(
                        f"the saved daemon state cannot be read: {error}; recover access or run "
                        f"zettcode daemon kill {resume} before resuming"
                    ) from error
                else:
                    raise SpawnFailed(
                        "the saved daemon state is malformed or uses an unsupported protocol; "
                        f"refusing to resume without its backend. Run zettcode daemon kill {resume} "
                        "to remove the bad daemon record before resuming"
                    )
            saved_state = previous.state if previous is not None else None
            if expected_stopped_token is not None and (
                saved_state is None or saved_state.token != expected_stopped_token or saved_state.remove
            ):
                raise SpawnFailed("the stopped daemon record was removed or replaced; refusing to restart it")
            if expected_permission_revision is not None and (
                saved_state is None or saved_state.permission_revision != expected_permission_revision
            ):
                raise SpawnFailed("another permission update replaced this one; refusing to restart")
            fg_found = _find_foreground_external(self.registry, workspace, resume) if resume is not None else None
            fg_summary = fg_found[1] if fg_found is not None else None
            harness = _resume_harness(harness, resume, saved_state, fg_summary=fg_summary)
            if fg_found is not None:
                from zettcode.filelock import is_held

                if is_held(fg_found[0].path.with_suffix(".lock")):
                    raise SpawnFailed(
                        "the foreground external session is currently open or busy; close it before resuming as a daemon"
                    )
            backend = external_backends().get(harness)
            if harness != HARNESS_ZETTCODE and backend is None:
                raise SpawnFailed(f"the saved daemon's harness {harness!r} is not available")
            if backend is not None and resume is not None and not backend.descriptor.capabilities.resume:
                raise SpawnFailed(f"{backend.title} does not support resuming daemons")
            if permission is None:
                if (
                    saved_state is None
                    and harness == HARNESS_ZETTCODE
                    and inherited_permission is not None
                    and inherited_permission in PERMISSIONS
                ):
                    permission = inherited_permission
                elif saved_state is None and fg_summary is not None and backend is not None:
                    caps = backend.descriptor.capabilities
                    if fg_summary.foreground_workspace_write is True and "workspace-write" in _external_modes(
                        harness, caps
                    ):
                        permission = "workspace-write"
                    elif caps.daemon_read_only:
                        permission = "read-only"
                    else:
                        permission = _default_permission(harness, resuming=False, saved=None, capabilities=caps)
                else:
                    permission = _default_permission(
                        harness,
                        resuming=resume is not None,
                        saved=saved_state,
                        capabilities=backend.descriptor.capabilities if backend is not None else None,
                    )
            if collaboration_mode is not None and (backend is None or not backend.descriptor.capabilities.daemon_plan):
                raise SpawnFailed("--collaboration-mode requires an external harness that supports it")
            if collaboration_mode is None:
                if saved_state is not None:
                    collaboration_mode = saved_state.collaboration_mode
                elif (
                    fg_summary is not None
                    and fg_summary.foreground_collaboration_mode == "plan"
                    and backend is not None
                    and backend.descriptor.capabilities.daemon_plan
                ):
                    collaboration_mode = "plan"
                else:
                    collaboration_mode = "default"
            if backend is None and permission not in PERMISSIONS:
                if permission == "auto":
                    raise SpawnFailed("--permission auto is only available for external harnesses that support it")
                raise SpawnFailed(f"--permission {permission} requires an external harness that supports it")
            if backend is None and collaboration_mode != "default":
                raise SpawnFailed("--collaboration-mode requires an external harness that supports it")
            if previous is not None:
                assert saved_state is not None
                if previous.alive:
                    raise SpawnFailed("the daemon is already running; stop it before resuming")
                if Path(saved_state.workspace).resolve() != workspace:
                    raise SpawnFailed("the saved daemon belongs to another workspace")
                if backend is not None:
                    name = saved_state.name if name is None else name
                    if (
                        harness == HARNESS_AGY
                        and system_prompt is not None
                        and system_prompt != saved_state.system_prompt
                    ):
                        raise SpawnFailed("Antigravity CLI does not support changing --system on resume")
                    system_prompt = saved_state.system_prompt if system_prompt is None else system_prompt
                if plugin_arguments is None:
                    plugin_arguments = saved_state.plugin_arguments
                if saved_state.plugin_state is not None:
                    saved = validate_child_state(saved_state.plugin_state)
                    if saved and plugin_state and validate_child_state(plugin_state) != saved:
                        raise SpawnFailed("inherited plugin state conflicts with the daemon being resumed")
                    if saved:
                        plugin_state = saved
            inherited = validate_child_state(plugin_state if plugin_state is not None else {})
            arguments = validate_child_state(
                {key: dict(value) for key, value in plugin_arguments.items()} if plugin_arguments is not None else {}
            )
            state_json, arguments_json = encode_child_state(inherited), encode_child_state(arguments)
            if len(state_json.encode("utf-8")) + len(arguments_json.encode("utf-8")) > MAX_HANDOFF_BYTES:
                raise SpawnFailed("Combined plugin JSON handoff exceeds 16384 bytes (16 KiB)")
        except ValueError as error:
            raise SpawnFailed(str(error)) from error
        if backend is not None:
            _check_external_options(
                harness,
                backend.title,
                backend.descriptor.capabilities,
                permission,
                collaboration_mode,
                effort,
                compact_percent,
                arguments,
                inherited,
            )
        saved_parent = saved_state.parent_session_id if saved_state is not None else None
        if saved_parent is not None:
            if parent_session_id is not None and parent_session_id != saved_parent:
                raise SpawnFailed(f"the daemon being resumed already has parent session {saved_parent!r}")
            parent_session_id = saved_parent
        if parent_session_id is not None:
            if parent_session_id == resume:
                raise SpawnFailed("a daemon cannot be its own parent session")
            if saved_parent is None:
                _check_live_parent(parent_session_id)
        if expected_stopped_token is not None and saved_state is not None and harness == HARNESS_ZETTCODE:
            # A kept stop can report completion before the old client finishes closing. This also applies
            # when a broker restart aborts and immediately brings its already-stopped companions back.
            deadline = time.monotonic() + KILL_GRACE
            try:
                while self._session_is_locked(saved_state):
                    if time.monotonic() >= deadline:
                        raise SpawnFailed("the stopped daemon's session is still open; try resuming it later")
                    time.sleep(POLL_SECONDS)
            except UpdateFailed as error:
                raise SpawnFailed(str(error)) from error
        token = secrets.token_hex(8)
        try:
            early = self.registry.workspace(workspace, create=True) / ".spawn"
        except OSError as error:
            raise SpawnFailed(f"the daemon could not be launched: {error}") from error
        log_path = early / f"{token}.log"
        child: _Child | None = None
        try:
            early.mkdir(parents=True, exist_ok=True)
            with log_path.open("wb") as log:
                env = {
                    **os.environ,
                    CHILD_STATE_ENV: state_json,
                }
                # A daemon is a new session boundary: its own shells inject its own ID, never the caller's.
                from zettcode.engine.plugins.environment import SESSION_ENV

                env.pop(SESSION_ENV, None)
                # Never forward a stale argument handoff from the process that launched us.
                env.pop(PLUGIN_ARGS_ENV, None)
                if arguments:
                    env[PLUGIN_ARGS_ENV] = arguments_json
                child = _Child(
                    self._command(
                        _options(
                            workspace,
                            token,
                            model,
                            effort,
                            resume,
                            name,
                            title,
                            permission,
                            system_prompt,
                            arguments,
                            parent_session_id=parent_session_id,
                            compact_percent=compact_percent,
                            harness=harness,
                            collaboration_mode=collaboration_mode,
                            expected_stopped_token=expected_stopped_token,
                            expected_permission_revision=expected_permission_revision,
                            result_file=result_file,
                        )
                    ),
                    workspace,
                    log,
                    env=env,
                )
            timeout = backend.descriptor.startup_timeout if backend is not None else START_SECONDS
            record = self._await(child, token, timeout)
            if record is None:
                raise SpawnFailed(_tail(log_path), log_path)
        except BaseException as error:
            # Includes interrupted waits, launch errors, timeout, and a child that removed its starting record.
            # Never delete the descriptor that made this resume possible.
            try:
                if child is not None:
                    child.abandon()
                self._forget(token, previous)
            except (OSError, SpawnFailed) as cleanup_error:
                # Preserve the launch failure; cleanup may race another start or a record lock.
                if previous is not None:
                    previous.log(f"failed-start cleanup could not restore the record: {cleanup_error}")
            finally:
                _clear(early, log_path)
            if isinstance(error, OSError):
                raise SpawnFailed(f"the daemon could not be launched: {error}", log_path) from error
            raise
        shutil.rmtree(record.startup_backup(token), ignore_errors=True)
        _clear(early, log_path)
        return record

    def _command(self, options: Options) -> list[str]:
        """Return the argv that runs one daemon, as this interpreter would run it."""
        argv = [
            sys.executable,
            "-m",
            "zettcode.daemon",
            "run",
            "--token",
            options.token,
            "--workspace",
            str(options.workspace),
            "--harness",
            options.harness,
        ]
        if options.session is not None:
            argv += ["--session", options.session]
        if options.model is not None:
            argv += ["--model", options.model]
        if options.effort is not None:
            argv += ["--effort", options.effort]
        if options.compact_percent is not None:
            argv += ["--compact", str(options.compact_percent)]
        if options.name is not None:
            argv += ["--name", options.name]
        if options.title is not None:
            argv += ["--title", options.title]
        argv += ["--permission", options.permission]
        if options.collaboration_mode != "default":
            argv += ["--collaboration-mode", options.collaboration_mode]
        if options.system_prompt is not None:
            argv += ["--system", options.system_prompt]
        if options.parent_session_id is not None:
            argv += ["--parent-session-id", options.parent_session_id]
        if options.expected_stopped_token is not None:
            argv += ["--expected-stopped-token", options.expected_stopped_token]
        if options.expected_permission_revision is not None:
            argv += ["--expected-permission-revision", options.expected_permission_revision]
        if options.result_file is not None:
            argv += ["--result-file", options.result_file]
        return argv

    def _await(self, child: _Child, token: str, timeout: float) -> Record | None:
        """Poll the records until one says it is this start's, and reachable; ``None`` when it never did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = self._ours(token)
            if self._ready(record):
                return record
            if child.exited():
                # One last look: it may have said hello and then gone. A record that reads dead is not a start: it
                # stays listed, as any stopped daemon does, and the failure path reports what the log says.
                record = self._ours(token)
                return record if self._ready(record) else None
            time.sleep(POLL_SECONDS)
        return None

    @staticmethod
    def _ready(record: Record | None) -> bool:
        """Return whether ``record`` is live, out of startup, and not reporting the broker offline."""
        return (
            record is not None
            and record.status in ("idle", "working")
            and (record.state is None or record.state.broker is not False)
        )

    def _ours(self, token: str) -> Record | None:
        """Return the record of the daemon holding ``token``, if it has written one."""
        return next(
            (record for record in self.registry.all() if record.state is not None and record.state.token == token),
            None,
        )

    def _forget(self, token: str, previous: Record | None = None) -> None:
        """Undo a failed start, restoring a resumed daemon's descriptor instead of deleting it."""
        if previous is not None and previous.state is not None:
            backup = previous.startup_backup(token)
            saved = State.load(backup)
            if saved is not None:
                # The backup is written by the child under the state lock immediately before claiming it.
                # No backup means the child never displaced a record, so the caller's snapshot is not used.
                with previous.editing() as current:
                    if current is not None and current.token == token and not current.remove:
                        previous.end_beat()
                        previous.save(saved)
                shutil.rmtree(backup, ignore_errors=True)
            return
        record = self._ours(token)
        if record is not None:
            with record.editing() as current:
                if current is not None and current.token == token:
                    record.remove()

    # -- stopping ----------------------------------------------------------------------------------
    def stop(
        self,
        record: Record,
        *,
        grace: float = KILL_GRACE,
        force: bool = False,
        keep: bool = False,
        for_update: bool = False,
    ) -> str:
        """Stop the daemon ``record`` describes, and say what happened in one sentence.

        By default the record is removed too (``kill``); with ``keep`` it stays, as a dead one, so the daemon is
        still listed and can be started again or deleted. A dead record is only removed (or, with ``keep``, left):
        the process it described is gone already. The one record ``keep`` does not keep is a folder with no readable
        state: it names no session and no workspace, so there is nothing to start again, and it is removed. Whether
        it is ``working`` is read from the state file, which can be a
        moment old, so a daemon that has just changed turn may be judged by the one before; ``--force`` is the answer to
        that, not a retry. The session is never touched — it is a conversation like any
        other, and ``zettcode resume <id>`` opens it afterwards. By default a stop also removes the record, and that
        removal is its answer; a native record kept with ``keep`` that finishes within its grace is not reported
        stopped until the daemon has released the session lock, so resuming straight away cannot meet the old
        process's writer. A record that is already offline returns at once, and one that reaches its deadline
        reports what it did instead.

        Raises:
            StillWorking: The daemon is in the middle of a turn and ``force`` was not given; stopping it would throw
                that turn away.
            UpdateFailed: A stop for a settings update could not confirm the original owner, its idle state, or
                its exit. Unlike an explicit stop, it does not fall back to a forced kill.
        """
        state = record.state

        def stopping(current: State) -> State:
            request = current.title_update
            return dataclasses.replace(
                current,
                status="stopping",
                keep=keep,
                remove=not keep,
                title_update=request if request is not None and request.done else None,
            )

        try:
            with record.editing(allow_malformed=state is None) as current:
                if state is None:
                    if current is not None:
                        raise UpdateFailed("the daemon's record changed owners during the stop; try again")
                    record.remove()
                    return "removed: it never recorded what it was"
                current = self._update_target(current, state)
                pid = current.pid
                if not record.is_live(current):
                    if for_update:
                        raise UpdateFailed("the daemon stopped before the settings update; try again")
                    return self._gone(record, keep, "was already gone")
                if current.status == "working" and not force:
                    raise StillWorking("it is working on a turn; stop it anyway with --force, or wait until it is idle")
                if for_update:
                    if not current.live_title:
                        raise UpdateFailed(
                            "this daemon version cannot safely restart for a settings update; stop it first"
                        )
                    if current.status != "idle":
                        raise UpdateFailed(f"the daemon is {current.status}; try again once it is idle")
                record.save(stopping(current))
                if not _signal(pid, signal.SIGTERM):
                    if pid_runs(pid):
                        record.save(current)
                        raise UpdateFailed("could not signal the daemon; no settings were changed")
                    return self._gone(record, keep, "was already gone")
        except OSError as error:
            raise UpdateFailed(f"the daemon's record could not be written: {error}") from error
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            # The daemon removes its own record on the way out when this stop asked it to (``keep`` unset), so the
            # folder going is the proof it stopped — a pid can outlive the process it named, as a zombie its parent
            # has not reaped. A record that was asked to stay has no folder to go, and its first proof is the
            # heartbeat the daemon takes away.
            if not record.folder.exists():
                return "stopped; its record was removed" if keep else "stopped"
            if not pid_runs(pid) or ((keep or state.harness != HARNESS_ZETTCODE) and not record.beating()):
                # A native daemon's heartbeat goes before the client that holds the session lock is closed, so a
                # record kept by its heartbeat alone could be resumed into "this session is open in another
                # ZettCode process". Its lock is the proof that the next start may claim the session. An external
                # daemon holds the journal's own lock and releases it before it takes the heartbeat away, so
                # probing the native store here would only create a lock nobody holds.
                if state.harness != HARNESS_ZETTCODE or not self._session_is_locked(state):
                    return self._finish_stop(record, state, keep=keep)
            time.sleep(POLL_SECONDS)
        if for_update:
            raise UpdateFailed("the daemon did not stop in time; the new settings were not written")
        return self._finish_stop(record, state, keep=keep, force=True)

    @staticmethod
    def _session_is_locked(state: State) -> bool:
        """The daemon can drop its heartbeat before closing the client that holds the session."""
        from zettcode.engine.storage import LOCK_FILE, SessionStore
        from zettcode.filelock import is_held

        try:
            store = SessionStore(workspace=state.workspace)
            return is_held(store.session_dir(state.session_id) / LOCK_FILE)
        except (OSError, ValueError) as error:
            raise UpdateFailed(f"could not check whether the daemon released its session: {error}") from error

    def _finish_stop(self, record: Record, expected: State, *, keep: bool, force: bool = False) -> str:
        try:
            with record.editing() as current:
                if current is None:
                    return "stopped; its record was removed" if keep else "stopped"
                self._update_target(current, expected)
                if force and record.beating() and pid_runs(current.pid):
                    if not _signal(current.pid, getattr(signal, "SIGKILL", signal.SIGTERM)):
                        raise UpdateFailed("could not signal the daemon; its record was kept")
                    self._gone(record, keep, "stopped")
                    return "did not stop in time, so it was killed"
                if keep:
                    record.end_beat()
                    return "stopped; its record was kept"
                record.remove()
                return "stopped"
        except OSError as error:
            raise UpdateFailed(f"the daemon's stop could not be finalized: {error}") from error

    @staticmethod
    def _gone(record: Record, keep: bool, said: str) -> str:
        """Finish a verified stop while holding the descriptor lock."""
        if keep:
            record.end_beat()
            return f"{said}; its record was kept"
        record.remove()
        return f"{said}; its record was removed"

    def delete(self, record: Record) -> str:
        """Remove a daemon record and its stored conversation (native store or external daemon journal).

        Raises:
            StillRunning: The daemon's process is alive; stop it first.
            UpdateFailed: Another process has the session open, so it is not ours to remove.
        """
        expected = record.state
        try:
            with record.editing(allow_malformed=expected is None) as state:
                if record.is_live(state):
                    raise StillRunning("it is running; stop it before deleting it")
                if expected is not None:
                    self._update_target(state, expected)
                elif state is not None:
                    raise UpdateFailed("the daemon's record changed owners during delete; try again")
                removed = "its record was removed"
                if state is not None:
                    if state.harness == HARNESS_ZETTCODE and self._erase(state.session_id, state.workspace):
                        removed = "its record and its conversation were removed"
                    elif state.harness != HARNESS_ZETTCODE and self._erase_external(
                        self.registry, state.session_id, state.workspace
                    ):
                        removed = "its record and its conversation were removed"
                record.remove()
                return removed
        except OSError as error:
            raise UpdateFailed(f"the daemon's record could not be removed: {error}") from error

    @staticmethod
    def _erase(session_id: str, workspace: str) -> bool:
        """Remove the stored conversation of a session, holding its lock; return whether there was one."""
        from zettcode.engine.storage import SessionLocks, SessionStore

        store = SessionStore(workspace=workspace)
        try:
            folder = store.session_dir(session_id)
        except ValueError:
            return False
        if not folder.exists():
            return False
        locks = SessionLocks(store.session_dir)
        try:
            taken = locks.claim(session_id)
        except ValueError as error:
            raise UpdateFailed(str(error)) from error
        if not taken:
            raise UpdateFailed("the session is open in another process, so it is not ours to delete")
        try:
            shutil.rmtree(folder, ignore_errors=True)
        finally:
            locks.release()
        return True

    @staticmethod
    def _erase_external(registry: Registry, session_id: str, workspace: str) -> bool:
        """Remove a stopped external daemon's local history folder, never touching foreground or native stores."""
        from .external import history_for

        try:
            journal = history_for(registry, workspace, session_id)
        except ValueError:
            return False
        folder = journal.path.parent
        if folder.is_symlink() or not folder.is_dir():
            return False
        lifecycle = journal.lifecycle_lock()
        if not lifecycle.acquire():
            raise UpdateFailed("the external conversation is open in another process, so it is not ours to delete")
        try:
            summary = journal.summary(session_id)
            if summary is None or summary.foreground:
                return False
            lock = journal.writer_lock()
            if not lock.acquire():
                raise UpdateFailed("the external conversation is open in another process, so it is not ours to delete")
            released = False
            try:
                summary_locked = journal.summary(session_id)
                if summary_locked is None or summary_locked.foreground:
                    return False
                if os.name == "nt":
                    lock.release()
                    released = True
                try:
                    shutil.rmtree(folder)
                except OSError:
                    return False
            finally:
                if not released:
                    lock.release()
        finally:
            lifecycle.release()
        return not folder.exists()

    # -- what a reader may change afterwards --------------------------------------------------------
    def update(
        self,
        record: Record,
        *,
        title: str | None = None,
        name: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        system_prompt: str | None = None,
    ) -> Record:
        """Change what is recorded about one daemon: its label, its session's title, or what it runs on.

        The label is the daemon's and can change at any time. A live ZettCode daemon applies its own title as
        metadata while it holds the session lock, and this caller waits for its acknowledgement. For a stopped
        daemon, this caller takes the session lock itself. External harnesses only support a stopped daemon's local
        display title (and, except AGY, its stopped role prompt). A label given with a refused native title is still
        written.

        A model or an effort is a request for a daemon that is running: it is written into the record and the daemon
        puts it in force before its next turn (or within a beat), keeping the conversation. A daemon that is gone
        cannot be moved to another model — it has no process to move.

        A permission or role prompt is not a request but a restart: both are handed to the process when it starts, so
        a running native daemon is stopped and started again on the same session with the new settings. The
        conversation survives it; a turn in flight does not, which is why a daemon in the middle of one is refused
        rather than interrupted.

        This blocks while it writes the session's metadata, so it is called where no event loop runs — the CLI
        calls it directly and the SDK from a worker thread.

        Raises:
            UpdateFailed: There is no state to change, the session is open in another process, the live title
                change is unsupported or not acknowledged, the record or title cannot be written, the model or
                the effort is not one this machine has configured, or the permission or role cannot be changed.
        """
        if (
            title is None
            and name is None
            and model is None
            and effort is None
            and permission is None
            and system_prompt is None
        ):
            return record
        if permission is not None and permission not in PERMISSIONS:
            raise UpdateFailed(f"A daemon's permission is one of {', '.join(PERMISSIONS)}, not {permission!r}")
        state = record.state
        if state is None:
            raise UpdateFailed("this daemon never recorded what it was, so there is nothing to change")
        cleaned_role = None if system_prompt is None else (system_prompt.strip() or None)
        role_changed = system_prompt is not None and cleaned_role != state.system_prompt
        if state.harness != HARNESS_ZETTCODE:
            harness_title = external_harness_title(state.harness)
            if model is not None or effort is not None:
                raise UpdateFailed(
                    f"{harness_title} daemons do not support --model or --effort updates; stop it and spawn "
                    "--resume with the new setting"
                )
            if permission is not None and permission != state.permission:
                backend = external_backends().get(state.harness)
                if backend is not None:
                    modes = _external_modes(state.harness, backend.descriptor.capabilities)
                elif state.harness == HARNESS_AGY:
                    modes = ("auto",)
                elif state.permission == "workspace-write":
                    modes = ("workspace-write",)
                elif state.permission == "read-only":
                    modes = ("read-only",)
                else:
                    modes = ("deny",)
                if not modes:
                    raise UpdateFailed(f"{harness_title} daemons do not support changing permission through update")
                if modes == ("auto",):
                    raise UpdateFailed(
                        f"{harness_title} daemons only support --permission auto (or full/safe/sandbox/ask); "
                        "stop and resume to change mode"
                    )
                if "workspace-write" in modes:
                    raise UpdateFailed(
                        f"{harness_title} daemons cannot change permission through update; stop and resume with "
                        f"--permission {' or '.join(modes)} (or full/safe/sandbox/ask)"
                    )
                if len(modes) > 1:
                    raise UpdateFailed(
                        f"Stop and resume the {harness_title} daemon with --permission {' or '.join(modes)} "
                        "(or full/safe/sandbox/ask) to change mode"
                    )
                raise UpdateFailed(f"{harness_title} daemons only support --permission {modes[0]}")
            if role_changed and state.harness == HARNESS_AGY:
                raise UpdateFailed(f"{harness_title} daemons do not support changing --system on resume")
            if title is not None:
                from zettcode.engine.storage import MAX_TITLE

                cleaned_ext_title = title.strip()
                if not cleaned_ext_title:
                    raise UpdateFailed("a title needs at least one character")
                if len(cleaned_ext_title) > MAX_TITLE:
                    raise UpdateFailed(f"Session title must contain between 1 and {MAX_TITLE} characters")
            else:
                cleaned_ext_title = None
            if title is None and not role_changed:
                if name is None:
                    return record
                return self._write(
                    record,
                    lambda current: dataclasses.replace(
                        current or state, name=(name.strip() or None) if name is not None else (current or state).name
                    ),
                )
            ext_request: TitleUpdate | None = None
            try:
                with record.editing() as current:
                    current = self._update_target(current, state)
                    if record.beating() and pid_runs(current.pid):
                        if role_changed:
                            raise UpdateFailed(
                                f"{harness_title} daemons do not support live role updates; stop it first"
                            )
                        assert cleaned_ext_title is not None
                        if not current.live_title:
                            raise UpdateFailed(
                                f"{harness_title} daemons do not support live title updates; stop it first"
                            )
                        if current.status not in ("idle", "working"):
                            raise UpdateFailed(f"the daemon is {current.status}; try again once it is ready")
                        pending = current.title_update
                        now = time.monotonic()
                        if pending is not None and pending.deadline > now:
                            raise UpdateFailed("another title update is in progress; try again")
                        ext_request = TitleUpdate(secrets.token_hex(16), cleaned_ext_title, now + TITLE_SECONDS)
                        record.save(
                            dataclasses.replace(
                                current,
                                name=(name.strip() or None) if name is not None else current.name,
                                title_update=ext_request,
                            )
                        )
                    else:
                        if cleaned_ext_title is not None:
                            self._rename_external(
                                self.registry, current.session_id, current.workspace, cleaned_ext_title
                            )
                        record.save(
                            dataclasses.replace(
                                current,
                                title=cleaned_ext_title if cleaned_ext_title is not None else current.title,
                                name=(name.strip() or None) if name is not None else current.name,
                                system_prompt=cleaned_role if role_changed else current.system_prompt,
                            )
                        )
            except OSError as error:
                raise UpdateFailed(f"the daemon's record could not be written: {error}") from error
            if ext_request is not None:
                return self._await_title(record, state, ext_request)
            return record
        cleaned = None if title is None else title.strip()
        label = None if name is None else (name.strip() or None)
        wanted_model = None if model is None else model.strip()
        wanted_effort = None if effort is None else effort.strip()
        if model is not None and not wanted_model:
            raise UpdateFailed("a model needs a name")
        if effort is not None and not wanted_effort:
            raise UpdateFailed("an effort needs a name")
        needs_restart = permission is not None or role_changed
        restart_label = (
            "shell level and role prompt"
            if permission is not None and role_changed
            else ("shell level" if permission is not None else "role prompt")
        )
        if wanted_model is not None or wanted_effort is not None:
            # A level is checked against the model the daemon would end on: its own, a model a previous request
            # already asked for, or the one this command names.
            pending_effort = wanted_effort if wanted_effort is not None else state.requested_effort
            try:
                if not record.alive:
                    raise UpdateFailed("the daemon is not running, so it cannot be moved to another model")
                self._check_runnable(state, wanted_model, pending_effort)
            except UpdateFailed as error:
                said = str(error)
                if (
                    record.alive
                    and wanted_model is not None
                    and wanted_effort is None
                    and state.requested_effort is not None
                    and " takes " in said
                ):
                    # The level that blocked it is not the daemon's own but one an earlier command asked for.
                    said += f"; the level {state.requested_effort!r} was already requested, so set one it takes first"
                # A label or a title is allowed whatever the settings are; write them and say what happened,
                # rather than refusing the whole command for the one argument that could not be taken.
                if title is None and name is None:
                    raise UpdateFailed(said) from error
                try:
                    self.update(record, title=title, name=name)
                except UpdateFailed as secondary:
                    raise UpdateFailed(f"{said}; and {secondary}") from error
                skipped = f" ({restart_label} unchanged)" if needs_restart else ""
                raise UpdateFailed(f"{said}; the other changes were written{skipped}") from error
        other = name is not None or wanted_model is not None or wanted_effort is not None
        if not other and not needs_restart and cleaned is None:
            return record

        stopped = False
        revision = secrets.token_hex(16) if needs_restart else state.permission_revision

        def applied(current: State | None, *, title: str | None, level: bool = True) -> State:
            base = self._update_target(current, state) if needs_restart else (current or state)
            if name is not None:
                base = dataclasses.replace(base, name=label)
            if needs_restart and level:
                # Only where the command can finish what it started: a path that raises still has a daemon running
                # with the old settings, and a record that says otherwise is a lie `daemon list` repeats.
                if record.is_live(base) and not stopped:
                    raise UpdateFailed("the daemon became live during the settings update; try again")
                if stopped and base.permission_revision != state.permission_revision:
                    kind = "permission" if permission is not None else "role"
                    raise UpdateFailed(f"another {kind} update replaced this one; refusing to restart")
                base = dataclasses.replace(
                    base,
                    permission=permission if permission is not None else base.permission,
                    system_prompt=cleaned_role if role_changed else base.system_prompt,
                    permission_revision=revision,
                )
            if wanted_model is not None:
                base = dataclasses.replace(base, requested_model=wanted_model)
            if wanted_effort is not None:
                base = dataclasses.replace(base, requested_effort=wanted_effort)
            if wanted_model is not None or wanted_effort is not None:
                # A new request has not failed yet; an error left by an older one is about that one.
                base = dataclasses.replace(base, requested_error=None)
            if title is not None:
                base = dataclasses.replace(base, title=title)
            return base

        if title is not None:
            from zettcode.engine.storage import MAX_TITLE

            invalid_title = None
            if not cleaned:
                invalid_title = "a title needs at least one character"
            elif len(cleaned) > MAX_TITLE:
                invalid_title = f"Session title must contain between 1 and {MAX_TITLE} characters"
            if invalid_title is not None:
                if other:
                    self._write(record, lambda current: applied(current, title=None, level=False))
                    skipped = f" ({restart_label} unchanged)" if needs_restart else ""
                    invalid_title += f"; the other changes were written{skipped}"
                raise UpdateFailed(invalid_title)
        # A shell level or role prompt is a restart, and the stop happens before anything is written: a daemon that
        # started a turn between reading the state and this line is caught by `stop` itself, and the record never names
        # settings the running process was not started with. Stopping first also frees the session, so a title given
        # with it can be applied in the same command.
        if needs_restart and record.alive:
            try:
                self.stop(record, keep=True, for_update=True)
            except StillWorking as error:
                raise UpdateFailed(
                    f"the daemon is working on a turn; a new {restart_label} starts it again, so wait for the turn "
                    "to end or stop it first"
                ) from error
            stopped = True

        def refuse(said: str, *, expected_revision: str | None = None) -> NoReturn:
            """Raise, putting the daemon back only if this command still owns its settings."""
            if stopped:
                fresh = Record(record.folder)
                current = fresh.state
                if (
                    current is not None
                    and current.same_owner(state)
                    and current.permission_revision
                    == (state.permission_revision if expected_revision is None else expected_revision)
                    and not fresh.alive
                ):
                    said = self._put_back(fresh, state, said)
            raise UpdateFailed(said)

        def finish(updated: Record) -> Record:
            """Start the daemon this command stopped, or put everything back the way it was and say why not.

            The record already names the new settings at this point, so a start that fails is two things to undo: the
            settings in the record, and the stopped daemon. Both are, at what it actually had.
            """
            if not (stopped and needs_restart):
                return updated
            target_permission = permission if permission is not None else (state.permission or "safe")
            try:
                return self._start_again(updated, target_permission)
            except UpdateFailed as error:
                message = str(error)
                if restart_label != "shell level":
                    message = message.replace("new shell level", f"new {restart_label}", 1)

                def restore(current: State | None) -> State:
                    base = self._update_target(current, state)
                    if base.permission_revision != revision:
                        kind = "permission" if permission is not None else "role"
                        raise UpdateFailed(f"another {kind} update replaced this one; its settings were kept")
                    return dataclasses.replace(base, permission=state.permission, system_prompt=state.system_prompt)

                self._write(updated, restore)
                refuse(message, expected_revision=revision)

        if cleaned is None:
            try:
                updated = self._write(record, lambda current: applied(current, title=None))
            except UpdateFailed as error:
                refuse(f"{error}")
            return finish(updated)
        try:
            updated = self._update_title(
                record,
                state,
                cleaned,
                stopped=stopped,
                allow_live=not needs_restart,
                applied=lambda current, title: applied(current, title=title, level=title is not None),
                other=other,
                restart_label=restart_label if needs_restart else "",
            )
        except UpdateFailed as error:
            refuse(str(error))
        return finish(updated)

    @staticmethod
    def _update_target(current: State | None, expected: State) -> State:
        if current is None or not current.same_owner(expected) or current.harness != expected.harness:
            raise UpdateFailed("the daemon's record changed owners during the update; try again")
        return current

    def _update_title(
        self,
        record: Record,
        expected: State,
        title: str,
        *,
        stopped: bool,
        allow_live: bool,
        applied: Callable[[State, str | None], State],
        other: bool,
        restart_label: str = "",
    ) -> Record:
        request: TitleUpdate | None = None
        renamed = False
        skipped = f" ({restart_label} unchanged)" if restart_label else ""
        try:
            with record.editing() as current:
                current = self._update_target(current, expected)
                try:
                    if record.is_live(current):
                        if stopped or not allow_live:
                            what = restart_label or "shell level"
                            raise UpdateFailed(f"the daemon is running; the {what} and title were not changed")
                        if current.status not in ("idle", "working"):
                            raise UpdateFailed(f"the daemon is {current.status}; try again once it is ready")
                        if not current.live_title:
                            raise UpdateFailed("this daemon version does not support live title updates; stop it first")
                        pending = current.title_update
                        now = time.monotonic()
                        if pending is not None and pending.deadline > now:
                            raise UpdateFailed("another title update is in progress; try again")
                        request = TitleUpdate(secrets.token_hex(16), title, now + TITLE_SECONDS)
                    else:
                        if record.alive and not stopped:
                            raise UpdateFailed("the daemon stopped before it could apply the title; try again")
                except UpdateFailed as error:
                    if other:
                        record.save(applied(current, None))
                        raise UpdateFailed(f"{error}; the other changes were written{skipped}") from error
                    raise
                updated = dataclasses.replace(
                    applied(current, None if request is not None else title), title_update=request
                )
                if request is None:
                    # Check the entire descriptor update before touching the session. A newer permission
                    # write can supersede this operation while the daemon is shutting down.
                    try:
                        self._rename(current.session_id, current.workspace, title)
                    except UpdateFailed as error:
                        if other:
                            record.save(applied(current, None))
                            raise UpdateFailed(f"{error}; the other changes were written{skipped}") from error
                        raise
                    renamed = True
                record.save(updated)
        except OSError as error:
            detail = "; the session was renamed but its record could not be updated" if renamed else ""
            raise UpdateFailed(f"the daemon's record could not be written: {error}{detail}") from error
        if request is None:
            return record
        try:
            return self._await_title(record, expected, request)
        except UpdateFailed as error:
            if other:
                raise UpdateFailed(f"{error}; the other changes were written") from error
            raise

    @staticmethod
    def _await_title(record: Record, expected: State, request: TitleUpdate) -> Record:
        while time.monotonic() < request.deadline:
            fresh = Record(record.folder)
            state = Daemons._update_target(fresh.state, expected)
            reply = state.title_update
            if reply is not None and reply.id == request.id and reply.done:
                # Read the result before releasing the slot, so concurrent callers cannot consume each other's ack.
                Daemons._clear_acknowledgement(record, expected, reply)
                if reply.error is not None:
                    raise UpdateFailed(f"the daemon could not rename its session: {reply.error}")
                return fresh
            if not fresh.alive or state.status == "stopping" or reply is None or reply.id != request.id:
                raise UpdateFailed(
                    "the daemon stopped or withdrew the request before confirming the title; check daemon list"
                )
            time.sleep(POLL_SECONDS)
        raise UpdateFailed("the daemon did not confirm the title update in time; check daemon list before retrying")

    @staticmethod
    def _clear_acknowledgement(record: Record, expected: State, reply: TitleUpdate) -> None:
        """Take a read acknowledgement out of the slot, retrying while the daemon's own writes hold the lock.

        The caller already has the answer, so a slot that cannot be cleared yet must not turn its success
        into a failure. Retrying keeps the daemon's next title edit from finding a finished request and
        reporting it as one still in progress until its deadline passes.
        """
        until = min(reply.deadline, time.monotonic() + ACK_CLEAR_SECONDS)
        while True:
            wait = min(POLL_SECONDS, max(0.0, until - time.monotonic()))
            try:
                with record.editing(wait=wait) as current:
                    if current is not None and current.same_owner(expected) and current.title_update == reply:
                        record.save(dataclasses.replace(current, title_update=None))
                return
            except OSError:
                if time.monotonic() >= until:
                    return
                time.sleep(0.01)

    def _put_back(self, record: Record, state: State, said: str) -> str:
        """Start a daemon this command stopped back at the level it had, and return the sentence to raise.

        The command has already failed for its own reason; this only makes sure it did not also leave nothing
        running. Whatever the start says is added to that sentence rather than replacing it.

        A record with no level predates the ``full`` default — it was started at ``safe`` — so it comes back at
        ``safe``: a failure must not quietly hand a daemon more shell than it had.
        """
        level = state.permission or "safe"
        try:
            self.start(
                Path(state.workspace),
                model=state.model if state.harness == HARNESS_ZETTCODE else None,
                effort=state.effort if state.harness == HARNESS_ZETTCODE else None,
                resume=record.session_id,
                harness=state.harness,
                name=state.name,
                permission=level,
                system_prompt=state.system_prompt,
                plugin_arguments=state.plugin_arguments,
                plugin_state=state.plugin_state,
                expected_stopped_token=state.token,
                expected_permission_revision=record.state.permission_revision if record.state is not None else "",
            )
        except SpawnFailed as error:
            return f"{said}; and it could not be started again: {error}"
        return f"{said}; it was started again at {level}"

    def _start_again(self, record: Record, permission: str) -> Record:
        """Start a daemon that :meth:`update` stopped for its new settings, on the session it was running.

        The level and role are handed to the process when it starts, so nothing short of a restart changes them. The
        session is the one thing that must survive, and it does: the conversation is on disk and ``resume`` continues it.

        The values a plugin's options parsed, and the role the daemon was started with, are written into the record
        when it starts, so they are handed back here: the agent that comes back is the one that stopped, plugins and
        role both.
        """
        state = record.state
        if state is None:
            raise UpdateFailed("this daemon never recorded what it was, so it cannot be started again")
        try:
            return self.start(
                Path(state.workspace),
                # What the daemon is actually running, not what it was asked to move to: a pending model or level is
                # applied by the daemon after it starts, and restarting onto a pair that does not go together would
                # leave nothing running at all.
                model=state.model if state.harness == HARNESS_ZETTCODE else None,
                effort=state.effort if state.harness == HARNESS_ZETTCODE else None,
                resume=record.session_id,
                harness=state.harness,
                name=state.name,
                permission=permission,
                system_prompt=state.system_prompt,
                plugin_arguments=state.plugin_arguments,
                plugin_state=state.plugin_state,
                expected_stopped_token=state.token,
                expected_permission_revision=state.permission_revision,
            )
        except SpawnFailed as error:
            raise UpdateFailed(
                f"the daemon was stopped for its new shell level and did not start again: {error}"
            ) from error

    @staticmethod
    def _check_runnable(state: State, model: str | None, effort: str | None) -> None:
        """Refuse a model or a level this machine cannot run, naming the ones it can.

        A model is resolved the way every layer resolves one (H26): its display name first, its id only when no
        display name answers, and a name two entries share is refused rather than guessed. A level belongs to a
        model, so it is checked against the one the request would end on — the daemon's own when only a level is
        asked for, and that one must be findable, or there is nothing to check the level against.
        """
        from zettcode.sdk.models import available_models

        try:
            models = available_models(Path(state.workspace))
        except ValueError as error:
            raise UpdateFailed(str(error)) from error
        chosen = None
        if model is not None or effort is not None:
            wanted = model if model is not None else (state.requested_model or state.model or "")
            shown = [entry for entry in models if entry.name == wanted]
            matches = shown or [entry for entry in models if entry.model == wanted]
            if len(matches) > 1:
                raise UpdateFailed(f"Ambiguous model: {wanted}; give one a display_model")
            chosen = matches[0] if matches else None
        if model is not None and chosen is None:
            raise UpdateFailed(f"No model called {model!r}; configured: {', '.join(entry.name for entry in models)}")
        if effort is not None:
            if chosen is None:
                if state.requested_model is None and state.model is None:
                    raise UpdateFailed("this daemon has not recorded a model, so its levels cannot be checked")
                raise UpdateFailed(
                    f"the daemon's model {state.requested_model or state.model!r} is not in this configuration, "
                    "so its levels cannot be checked"
                )
            if effort not in chosen.efforts:
                raise UpdateFailed(f"{chosen.name} takes {', '.join(chosen.efforts)}, not {effort!r}")

    @staticmethod
    def _write(record: Record, produce: Callable[[State | None], State]) -> Record:
        """Write the record through the lock that keeps a daemon's refresh and a reader's change apart."""
        try:
            record.change(produce)
        except OSError as error:
            raise UpdateFailed(f"the daemon's record could not be written: {error}") from error
        return record

    @staticmethod
    def _rename_external(registry: Registry, session_id: str, workspace: str, title: str) -> None:
        """Persist a stopped external daemon's title to its ``ExternalHistory`` journal when present."""
        from .external import history_for

        try:
            journal = history_for(registry, workspace, session_id)
        except ValueError:
            return
        if not journal.path.is_file():
            return
        lifecycle = journal.lifecycle_lock()
        if not lifecycle.acquire(wait=2.0):
            raise UpdateFailed("the external session is open in another process, so its name is not ours to write")
        try:
            summary = journal.summary(session_id)
            if not journal.path.is_file() or summary is None or summary.foreground is True:
                return
            lock = journal.writer_lock()
            if not lock.acquire():
                raise UpdateFailed("the external session is open in another process, so its name is not ours to write")
            try:
                summary = journal.summary(session_id)
                if summary is not None and summary.foreground is not True:
                    journal.set_title(title)
            except (OSError, ValueError) as error:
                raise UpdateFailed(str(error)) from error
            finally:
                lock.release()
        finally:
            lifecycle.release()

    @staticmethod
    def _rename(session_id: str, workspace: str, title: str) -> None:
        """Write the session's title into its metadata, holding the session's lock while it is written.

        The lock is what S16/H27 mean by "written only by the process holding it": asking whether it is held and
        then writing without it is a check-then-act a terminal can slip into between the two steps.
        """
        from zettcode.engine.storage import SessionLocks, SessionStore

        store = SessionStore(workspace=workspace)
        locks = SessionLocks(store.session_dir)
        try:
            taken = locks.claim(session_id)
        except ValueError as error:
            raise UpdateFailed(str(error)) from error
        if not taken:
            raise UpdateFailed("the session is open in another process, so its name is not ours to write")
        try:
            asyncio.run(store.set_title(session_id, title))
        except (OSError, ValueError) as error:
            raise UpdateFailed(str(error)) from error
        finally:
            locks.release()


class _Child:
    """The process a start made, kept just long enough to know whether it worked."""

    def __init__(
        self, argv: list[str], workspace: Path, log: IO[bytes], *, env: Mapping[str, str] | None = None
    ) -> None:
        if os.name == "nt":  # pragma: no cover - exercised on Windows only
            self.process = subprocess.Popen(  # noqa: S603 - the argv is ours, not a caller's string
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=workspace,
                env=env,
                creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            )
        else:
            self.process = subprocess.Popen(  # noqa: S603 - the argv is ours, not a caller's string
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=workspace,
                env=env,
                start_new_session=True,
            )

    def exited(self) -> bool:
        """Return whether it has already ended."""
        return self.process.poll() is not None

    def abandon(self) -> None:
        """Stop a child that never became reachable, so a failed start leaves nothing running."""
        if self.process.poll() is None:
            self.process.terminate()
        deadline = time.monotonic() + KILL_GRACE
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                return
            time.sleep(POLL_SECONDS)
        with contextlib.suppress(OSError):
            self.process.kill()


def _options(
    workspace: Path,
    token: str,
    model: str | None,
    effort: str | None,
    resume: str | None,
    name: str | None,
    title: str | None,
    permission: str,
    system_prompt: str | None = None,
    plugin_arguments: Mapping[str, Mapping[str, object]] | None = None,
    *,
    parent_session_id: str | None = None,
    compact_percent: float | None = None,
    harness: str = "zettcode",
    expected_stopped_token: str | None = None,
    expected_permission_revision: str | None = None,
    collaboration_mode: Literal["default", "plan"] = "default",
    result_file: str | None = None,
) -> Options:
    """Build what ``daemon run`` should be told, without importing its module until it is needed."""
    from .run import Options

    return Options(
        workspace=workspace,
        token=token,
        session=resume,
        model=model,
        effort=effort,
        name=name,
        title=title,
        permission=permission,
        system_prompt=system_prompt,
        plugin_arguments=plugin_arguments or {},
        parent_session_id=parent_session_id,
        compact_percent=compact_percent,
        harness=harness,
        collaboration_mode=collaboration_mode,
        expected_stopped_token=expected_stopped_token,
        expected_permission_revision=expected_permission_revision,
        result_file=result_file,
    )


def _find_foreground_external(
    registry: Registry, workspace: Path, session_id: str
) -> tuple[ExternalHistory, _Metadata] | None:
    """Locate a saved foreground external journal for ``(workspace, session_id)``, or return ``None``."""
    from .external import history_for

    try:
        journal = history_for(registry, str(workspace), session_id)
    except ValueError:
        return None
    if not journal.path.is_file():
        return None
    summary = journal.summary(session_id)
    if summary is None or not summary.foreground:
        return None
    return journal, summary


def _resume_harness(
    harness: str | None,
    resume: str | None,
    saved: State | None,
    *,
    fg_summary: object | None = None,
    workspace: Path | None = None,
    registry: Registry | None = None,
) -> str:
    """Only a saved daemon record or a saved foreground external journal can authorize resuming an external conversation."""
    if saved is not None:
        if harness is not None and harness != saved.harness:
            raise SpawnFailed(f"cannot resume a {saved.harness} daemon with --harness {harness}")
        return saved.harness
    if fg_summary is None and resume is not None and workspace is not None:
        found = _find_foreground_external(registry or Registry(), workspace, resume)
        fg_summary = found[1] if found is not None else None
    if fg_summary is not None:
        fg_harness = getattr(fg_summary, "harness", None)
        if isinstance(fg_harness, str) and fg_harness:
            if harness is not None and harness != fg_harness:
                raise SpawnFailed(f"cannot resume a {fg_harness} session with --harness {harness}")
            return fg_harness
    if resume is not None and harness is not None and (backend := external_backends().get(harness)):
        raise SpawnFailed(f"{backend.title} --resume requires a saved {backend.title} daemon record")
    return harness if harness is not None else "zettcode"


def _external_modes(harness: str, capabilities: Capabilities) -> tuple[str, ...]:
    """Return the daemon permissions this external adapter accepts, in a stable order."""
    return daemon_modes(harness, capabilities)


def _default_permission(
    harness: str, *, resuming: bool, saved: State | None, capabilities: Capabilities | None = None
) -> str:
    if harness == HARNESS_ZETTCODE:
        # A legacy record with no level dates from the safe default. Resuming it must not widen access.
        return (saved.permission or "safe") if saved is not None else "full"
    if saved is not None and saved.permission is not None:
        return saved.permission
    if (
        harness == "codex"
        and not resuming
        and os.name == "posix"
        and capabilities is not None
        and capabilities.daemon_workspace_write
    ):
        return "workspace-write"
    if capabilities is not None and capabilities.daemon_read_only:
        return "read-only"
    if resuming:
        return "deny"
    # AGY runs only in vendor Auto; every other adapter that supports operator approval runs at auto
    # by default. Codex defaults to workspace-write above where POSIX can enforce it.
    if capabilities is not None and "auto" in _external_modes(harness, capabilities):
        return "auto"
    return "deny"


def _check_external_options(
    harness: str,
    title: str,
    capabilities: Capabilities,
    permission: str,
    collaboration_mode: Literal["default", "plan"],
    effort: str | None,
    compact_percent: float | None,
    plugin_arguments: Mapping[str, Mapping[str, object]],
    plugin_state: Mapping[str, Mapping[str, object]],
) -> None:
    """Fail closed on permissions and settings the external daemon host does not apply."""
    _check_external_modes(capabilities, harness, title, permission, collaboration_mode)
    if effort is not None:
        from zettcode.sdk.external_effort import valid_effort_id

        if not (capabilities.select_effort or capabilities.open_effort):
            raise SpawnFailed(f"{title} daemons do not support --effort")
        if not valid_effort_id(effort):
            raise SpawnFailed(f"--effort {effort!r} is not a valid reasoning effort ID")
    if compact_percent is not None:
        raise SpawnFailed(f"{title} daemons do not support --compact")
    if plugin_arguments or plugin_state:
        raise SpawnFailed(f"{title} daemons do not support ZettCode plugin arguments or inherited plugin state")


def _check_external_modes(
    capabilities: Capabilities,
    harness: str,
    title: str,
    permission: str,
    collaboration_mode: Literal["default", "plan"],
) -> None:
    from zettcode.sdk.harnesses import translate_external_permission

    if harness == HARNESS_AGY:
        if not _external_modes(harness, capabilities):
            raise SpawnFailed(f"{title} adapter does not support daemon Auto with operator approval")
        vendor_mode, _ = translate_external_permission(permission, harness=harness, capabilities=capabilities)
        if permission not in ("auto", "full", "safe", "sandbox", "ask") or vendor_mode != "auto":
            raise SpawnFailed(
                f"{title} daemons only support --permission auto (or full/safe/sandbox/ask); deny is not supported"
            )
    else:
        modes = _external_modes(harness, capabilities)
        vendor_mode, _ = translate_external_permission(permission, harness=harness, capabilities=capabilities)
        if permission not in modes and not (
            permission in ("full", "safe", "sandbox", "ask") and vendor_mode is not None and vendor_mode in modes
        ):
            raise SpawnFailed(f"{title} daemons only support --permission {' or '.join(modes)}")
    if collaboration_mode not in COLLABORATION_MODES:
        raise SpawnFailed("--collaboration-mode must be default or plan")
    if collaboration_mode == "plan" and not (capabilities.daemon_plan and capabilities.user_questions):
        raise SpawnFailed(f"{title} daemons do not support --collaboration-mode plan")
    if not daemon_supported(capabilities):
        raise SpawnFailed(
            f"{title} daemons are not supported on Windows: the daemon cannot guarantee App Server cleanup"
        )


def _resolve_parent_session_id(session_id: str | None) -> str | None:
    """Resolve the one literal ``self``, or leave an exact ID for the checks below.

    ``self`` is read only from the marker a native shell puts in its subprocess environment. A missing or
    malformed value is refused rather than guessed from the working directory, the broker, or another session.
    """
    if session_id != "self":
        return session_id
    from zettcode.broker.protocol import SESSION_ID
    from zettcode.engine.plugins.environment import SESSION_ENV

    candidate = os.environ.get(SESSION_ENV)
    if candidate is None:
        raise SpawnFailed("--parent-session-id self needs a session ID from a ZettCode shell")
    if candidate == "self" or not SESSION_ID.fullmatch(candidate):
        raise SpawnFailed("--parent-session-id self got an invalid session ID from its shell")
    return candidate


def _check_live_parent(session_id: str) -> None:
    """Require an exact session id on the already running broker's authenticated roster."""
    from zettcode.broker.protocol import SESSION_ID
    from zettcode.sdk.live_roster import RosterUnavailable, live_roster

    if not SESSION_ID.fullmatch(session_id):
        raise SpawnFailed(f"--parent-session-id needs an exact session id, not {session_id!r}")
    try:
        roster = live_roster()
    except RosterUnavailable as error:
        raise SpawnFailed(f"cannot check parent session {session_id!r}: {error}") from error
    if not any(peer.session_id == session_id for peer in roster):
        raise SpawnFailed(f"parent session {session_id!r} is not live on the broker; give its exact session id")


def _clear(early: Path, log_path: Path) -> None:
    """Remove the start's early log when it said nothing, and the folder when it is empty."""
    try:
        if log_path.exists() and log_path.stat().st_size == 0:
            log_path.unlink()
        if early.is_dir() and not any(early.iterdir()):
            early.rmdir()
    except OSError:
        pass


def _tail(path: Path, lines: int = 12) -> str:
    """Return the last lines the child wrote before it gave up."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "the daemon did not say why it could not start"
    if not text:
        return "the daemon stopped before it could say anything"
    return "\n".join(text.splitlines()[-lines:])


def _signal(pid: int, number: int) -> bool:
    """Send one signal; ``False`` when the process is not there to take it."""
    try:
        os.kill(pid, number)
    except OSError:
        return False
    return True
