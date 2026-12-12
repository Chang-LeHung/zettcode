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
from typing import IO, TYPE_CHECKING, NoReturn

from zettcode.sdk.harnesses import external_backends, external_harness_title, harness_ids
from zettcode.wire import HARNESS_CLAUDE_CODE, HARNESS_ZETTCODE

from . import CHILD_STATE_ENV, PERMISSIONS, PLUGIN_ARGS_ENV, SPAWN_PERMISSIONS
from .state import START_SECONDS, Record, Registry, pid_runs

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Mapping

    from .run import Options
    from .state import State

#: How long a stop may take before the process is killed outright.
KILL_GRACE = 5.0

#: How often a start looks for the state file its child writes.
POLL_SECONDS = 0.05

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
        system_prompt: str | None = None,
        plugin_arguments: Mapping[str, Mapping[str, object]] | None = None,
        plugin_state: dict[str, dict[str, object]] | None = None,
        parent_session_id: str | None = None,
        compact_percent: float | None = None,
        harness: str | None = None,
        inherited_permission: str | None = None,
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
            inherited_permission: An active client's default for a native session with no daemon record.
            system_prompt: A role for the daemon, appended to the system prompt of every request it makes.
            plugin_arguments: Values the plugin options parsed, handed to the child as JSON.
            parent_session_id: Attach to this live broker session. A saved attachment survives resuming, even if
                its parent has gone offline, and cannot be changed.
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
            harness = _resume_harness(harness, resume, saved_state)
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
                else:
                    permission = _default_permission(
                        harness,
                        resuming=resume is not None,
                        saved=saved_state,
                        read_only=backend is not None and backend.descriptor.capabilities.daemon_read_only,
                    )
            if backend is None and permission not in PERMISSIONS:
                if permission == "auto":
                    raise SpawnFailed("--permission auto is only available for Claude Code daemons")
                raise SpawnFailed("--permission read-only requires an external harness that supports it")
            if previous is not None:
                assert saved_state is not None
                if previous.alive:
                    raise SpawnFailed("the daemon is already running; stop it before resuming")
                if Path(saved_state.workspace).resolve() != workspace:
                    raise SpawnFailed("the saved daemon belongs to another workspace")
                if backend is not None:
                    name = saved_state.name if name is None else name
                    title = saved_state.title if title is None else title
                    model = saved_state.model if model is None else model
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
                backend.title,
                permission,
                effort,
                compact_percent,
                arguments,
                inherited,
                supports_auto=harness == HARNESS_CLAUDE_CODE and backend.descriptor.capabilities.operator_approval,
                read_only=backend.descriptor.capabilities.daemon_read_only,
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
        if options.system_prompt is not None:
            argv += ["--system", options.system_prompt]
        if options.parent_session_id is not None:
            argv += ["--parent-session-id", options.parent_session_id]
        return argv

    def _await(self, child: _Child, token: str, timeout: float) -> Record | None:
        """Poll the records until one says it is this start's, and reachable; ``None`` when it never did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = self._ours(token)
            if record is not None and record.status in ("idle", "working"):
                return record
            if child.exited():
                # One last look: it may have said hello and then gone. A record that reads dead is not a start: it
                # stays listed, as any stopped daemon does, and the failure path reports what the log says.
                record = self._ours(token)
                return record if record is not None and record.status in ("idle", "working") else None
            time.sleep(POLL_SECONDS)
        return None

    def _ours(self, token: str) -> Record | None:
        """Return the record of the daemon holding ``token``, if it has written one."""
        return next(
            (record for record in self.registry.all() if record.state is not None and record.state.token == token),
            None,
        )

    def _forget(self, token: str, previous: Record | None = None) -> None:
        """Undo a failed start, restoring a resumed daemon's descriptor instead of deleting it."""
        if previous is not None and previous.state is not None:
            saved = previous.state
            if saved.harness == HARNESS_ZETTCODE:
                previous.folder.mkdir(parents=True, exist_ok=True)

            def restore(current: State | None) -> State:
                if saved.harness != HARNESS_ZETTCODE and (current is None or current.token != token or current.remove):
                    raise SpawnFailed("the failed launch no longer owns the record or a kill is removing it")
                if current is not None and current.token not in (token, saved.token):
                    raise SpawnFailed("another start replaced this daemon's record; refusing to overwrite it")
                previous.end_beat()
                return saved

            previous.change(restore)
            return
        record = self._ours(token)
        if record is not None:
            record.remove()

    # -- stopping ----------------------------------------------------------------------------------
    def stop(self, record: Record, *, grace: float = KILL_GRACE, force: bool = False, keep: bool = False) -> str:
        """Stop the daemon ``record`` describes, and say what happened in one sentence.

        By default the record is removed too (``kill``); with ``keep`` it stays, as a dead one, so the daemon is
        still listed and can be started again or deleted. A dead record is only removed (or, with ``keep``, left):
        the process it described is gone already. The one record ``keep`` does not keep is a folder with no readable
        state: it names no session and no workspace, so there is nothing to start again, and it is removed. Whether
        it is ``working`` is read from the state file, which can be a
        moment old, so a daemon that has just changed turn may be judged by the one before; ``--force`` is the answer to
        that, not a retry. The session is never touched — it is a conversation like any
        other, and ``zettcode resume <id>`` opens it afterwards.

        Raises:
            StillWorking: The daemon is in the middle of a turn and ``force`` was not given; stopping it would throw
                that turn away.
        """
        state = record.state
        if state is None:
            record.remove()
            return "removed: it never recorded what it was"
        if not record.alive:
            if keep:
                record.end_owned_beat(state.token)
                return "was already gone; its record was kept"
            record.remove()
            return "was already gone; its record was removed"
        if state.status == "working" and not force:
            raise StillWorking("it is working on a turn; stop it anyway with --force, or wait until it is idle")
        pid = state.pid
        try:
            record.change(
                lambda current: dataclasses.replace(current or state, status="stopping", keep=keep, remove=not keep)
            )
        except OSError as error:
            # The status is a courtesy to a reader looking while the signal lands; a state another writer holds
            # must not keep `kill` from sending it.
            record.log(f"the state file could not be written: {error}")
        if not _signal(pid, signal.SIGTERM):
            return self._gone(record, keep, "was already gone")
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            # The daemon removes its own record on the way out when this stop asked it to (``keep`` unset), so the
            # folder going is the proof it stopped — a pid can outlive the process it named, as a zombie its parent has not reaped. A
            # record that was asked to stay has no folder to go, and its proof is the heartbeat the daemon takes away.
            gone = not record.folder.exists()
            if gone or not pid_runs(pid) or ((keep or state.harness != HARNESS_ZETTCODE) and not record.beating()):
                if not keep:
                    record.remove()
                    return "stopped"
                if gone:
                    return "stopped; its record was removed"
                # The process may have left without reaching its own last act (killed from elsewhere, an error while
                # the client closed), and then the heartbeat is still fresh: take it away, so the record reads dead by
                # the rule and not by a pid the system can hand to another process within the beat's thirty seconds.
                record.end_owned_beat(state.token)
                return "stopped; its record was kept"
            time.sleep(POLL_SECONDS)
        _signal(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        if keep:
            record.end_owned_beat(state.token)  # killed, it cannot take its own heartbeat away
        else:
            record.remove()
        return "did not stop in time, so it was killed"

    @staticmethod
    def _gone(record: Record, keep: bool, said: str) -> str:
        """Finish a stop whose process was already gone: keep the record or remove it.

        A kept record loses its heartbeat like on the other two ways out, so it reads as dead by the same rule and not
        by the pid alone, which a busy machine can reuse before the beat has gone stale.
        """
        if keep:
            if record.state is not None:
                record.end_owned_beat(record.state.token)
            return f"{said}; its record was kept"
        record.remove()
        return f"{said}; its record was removed"

    def delete(self, record: Record) -> str:
        """Remove a daemon record and, for ZettCode only, its stored conversation.

        Raises:
            StillRunning: The daemon's process is alive; stop it first.
            UpdateFailed: Another process has the session open, so it is not ours to remove.
        """
        if record.alive:
            raise StillRunning("it is running; stop it before deleting it")
        state = record.state
        removed = "its record was removed"
        if state is not None and state.harness == "zettcode" and self._erase(state.session_id, state.workspace):
            removed = "its record and its conversation were removed"
        record.remove()
        return removed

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
    ) -> Record:
        """Change what is recorded about one daemon: its label, its session's title, or what it runs on.

        The label is the daemon's, so it may be changed while it runs; the daemon keeps a name a reader put there
        (see ``Daemon._label``). The title is the *session's*, and a session is written to only by the process that
        holds its lock: while the daemon runs it holds it, and when it is gone the session is free. A blank title is
        refused here rather than written as one. Given together, a label is written even when the title cannot be,
        and the error says so.

        A model or an effort is a request for a daemon that is running: it is written into the record and the daemon
        puts it in force before its next turn (or within a beat), keeping the conversation. A daemon that is gone
        cannot be moved to another model — it has no process to move.

        A permission is not a request but a restart: the shell level is handed to the process when it starts, so the
        daemon is stopped and started again on the same session with the new level. The conversation survives it; a
        turn in flight does not, which is why a daemon in the middle of one is refused rather than interrupted.

        This blocks while it writes the session's metadata, so it is called where no event loop runs — the CLI
        calls it directly and the SDK from a worker thread.

        Raises:
            UpdateFailed: There is no state to change, the daemon still runs, its session is open in another
                process, its record cannot be written, the title is not one a session can carry, the model or
                the effort is not one this machine has configured, or the permission is not one of
                :data:`~zettcode.daemon.PERMISSIONS` (or could not be put in force by restarting).
        """
        if title is None and name is None and model is None and effort is None and permission is None:
            return record
        if permission is not None and permission not in PERMISSIONS:
            raise UpdateFailed(f"A daemon's permission is one of {', '.join(PERMISSIONS)}, not {permission!r}")
        state = record.state
        if state is None:
            raise UpdateFailed("this daemon never recorded what it was, so there is nothing to change")
        if state.harness != HARNESS_ZETTCODE:
            harness_title = external_harness_title(state.harness)
            if model is not None or effort is not None:
                raise UpdateFailed(f"{harness_title} daemons do not support --model or --effort updates")
            if permission is not None and permission != state.permission:
                if state.harness == HARNESS_CLAUDE_CODE:
                    raise UpdateFailed(
                        "Stop and resume the Claude Code daemon with --permission deny or auto to change mode"
                    )
                backend = external_backends().get(state.harness)
                if (backend is not None and backend.descriptor.capabilities.daemon_read_only) or (
                    state.permission == "read-only"
                ):
                    raise UpdateFailed(f"{harness_title} daemons only support --permission read-only")
                raise UpdateFailed(f"{harness_title} daemons only support --permission deny")
            if title is not None and not title.strip():
                raise UpdateFailed("a title needs at least one character")
            return self._write(
                record,
                lambda current: dataclasses.replace(
                    current or state,
                    name=(name.strip() or None) if name is not None else (current or state).name,
                    title=title.strip() if title is not None else (current or state).title,
                ),
            )
        cleaned = None if title is None else title.strip()
        label = None if name is None else (name.strip() or None)
        wanted_model = None if model is None else model.strip()
        wanted_effort = None if effort is None else effort.strip()
        if model is not None and not wanted_model:
            raise UpdateFailed("a model needs a name")
        if effort is not None and not wanted_effort:
            raise UpdateFailed("an effort needs a name")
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
                raise UpdateFailed(f"{said}; the other changes were written") from error
        other = name is not None or wanted_model is not None or wanted_effort is not None or permission is not None

        def applied(current: State | None, *, title: str | None, level: bool = True) -> State:
            base = current or state
            if name is not None:
                base = dataclasses.replace(base, name=label)
            if permission is not None and level:
                # Only where the command can finish what it started: a path that raises still has a daemon running
                # with the old level, and a record that says otherwise is a lie `daemon list` repeats.
                base = dataclasses.replace(base, permission=permission)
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

        if title is not None and not cleaned:
            # Before the stop: a title that cannot be written must not leave a daemon stopped and a level that was
            # never put in force.
            if other:
                self._write(record, lambda current: applied(current, title=None, level=False))
                raise UpdateFailed("a title needs at least one character; the other changes were written")
            raise UpdateFailed("a title needs at least one character")
        # A shell level is a restart, and the stop happens before anything is written: a daemon that started a turn
        # between reading the state and this line is caught by `stop` itself, and the record never names a level the
        # running process was not started with. Stopping first also frees the session, so a title given with a level
        # can be applied in the same command.
        stopped = False
        if permission is not None and record.alive:
            try:
                self.stop(record, keep=True)
            except StillWorking as error:
                raise UpdateFailed(
                    "the daemon is working on a turn; a new shell level starts it again, so wait for the turn to end "
                    "or stop it first"
                ) from error
            stopped = True

        def refuse(said: str) -> NoReturn:
            """Raise, putting the daemon back first when this command already stopped it."""
            if stopped:
                said = self._put_back(record, state, said)
            raise UpdateFailed(said)

        def finish(updated: Record) -> Record:
            """Start the daemon this command stopped, or put everything back the way it was and say why not.

            The record already names the new level at this point, so a start that fails is two things to undo: the
            level in the record, and the stopped daemon. Both are, at the level it actually had.
            """
            if not (stopped and permission):
                return updated
            try:
                return self._start_again(updated, permission)
            except UpdateFailed as error:

                def restore(current: State | None) -> State:
                    return dataclasses.replace(current or state, permission=state.permission)

                self._write(updated, restore)
                refuse(f"{error}")

        if cleaned is None:
            try:
                updated = self._write(record, lambda current: applied(current, title=None))
            except UpdateFailed as error:
                refuse(f"{error}")
            return finish(updated)
        if record.alive and not stopped:
            message = "the daemon is running, and its session is its own; stop it before naming it"
            if other:
                self._write(record, lambda current: applied(current, title=None, level=False))
                message += "; the other changes were written"
                if permission is not None:
                    # Not written either: this path never restarts, and a record naming a level the running
                    # process was not started with is what `daemon list` would report wrongly.
                    message += ", and the shell level was not changed"
            raise UpdateFailed(message)
        try:
            self._rename(record.session_id, state.workspace, cleaned)
        except UpdateFailed as error:
            if other:
                self._write(record, lambda current: applied(current, title=None, level=False))
                refuse(f"{error}; the other changes were written")
            refuse(f"{error}")
        try:
            updated = self._write(record, lambda current: applied(current, title=cleaned))
        except UpdateFailed as error:
            refuse(f"{error}; the session was renamed, so its record still says the old title")
        return finish(updated)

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
                model=state.model,
                effort=state.effort,
                resume=record.session_id,
                harness=state.harness,
                name=state.name,
                permission=level,
                system_prompt=state.system_prompt,
                plugin_arguments=state.plugin_arguments,
                plugin_state=state.plugin_state,
            )
        except SpawnFailed as error:
            return f"{said}; and it could not be started again: {error}"
        return f"{said}; it was started again at {level}"

    def _start_again(self, record: Record, permission: str) -> Record:
        """Start a daemon that :meth:`update` stopped for its new shell level, on the session it was running.

        The level is handed to the process when it starts, so nothing short of a restart changes it. The session
        is the one thing that must survive, and it does: the conversation is on disk and ``resume`` continues it.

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
                model=state.model,
                effort=state.effort,
                resume=record.session_id,
                harness=state.harness,
                name=state.name,
                permission=permission,
                system_prompt=state.system_prompt,
                plugin_arguments=state.plugin_arguments,
                plugin_state=state.plugin_state,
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
        from zettcode.sdk import list_models

        try:
            models = list_models()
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
    )


def _resume_harness(harness: str | None, resume: str | None, saved: State | None) -> str:
    """Only a saved daemon can authorize resuming its external conversation."""
    if saved is not None:
        if harness is not None and harness != saved.harness:
            raise SpawnFailed(f"cannot resume a {saved.harness} daemon with --harness {harness}")
        return saved.harness
    if resume is not None and harness is not None and (backend := external_backends().get(harness)):
        raise SpawnFailed(f"{backend.title} --resume requires a saved {backend.title} daemon record")
    return harness if harness is not None else "zettcode"


def _default_permission(harness: str, *, resuming: bool, saved: State | None, read_only: bool = False) -> str:
    if harness == HARNESS_ZETTCODE:
        # A legacy record with no level dates from the safe default. Resuming it must not widen access.
        return (saved.permission or "safe") if saved is not None else "full"
    if resuming:
        return saved.permission if saved is not None and saved.permission is not None else "deny"
    if read_only:
        return "read-only"
    return "auto" if harness == HARNESS_CLAUDE_CODE else "deny"


def _check_external_options(
    title: str,
    permission: str,
    effort: str | None,
    compact_percent: float | None,
    plugin_arguments: Mapping[str, Mapping[str, object]],
    plugin_state: Mapping[str, Mapping[str, object]],
    *,
    supports_auto: bool = False,
    read_only: bool = False,
) -> None:
    """Fail closed on permissions and settings the external daemon host does not apply."""
    _check_external_permission(title, permission, supports_auto=supports_auto, read_only=read_only)
    if effort is not None:
        raise SpawnFailed(f"{title} daemons do not support --effort")
    if compact_percent is not None:
        raise SpawnFailed(f"{title} daemons do not support --compact")
    if plugin_arguments or plugin_state:
        raise SpawnFailed(f"{title} daemons do not support ZettCode plugin arguments or inherited plugin state")


def _check_external_permission(title: str, permission: str, *, supports_auto: bool, read_only: bool) -> None:
    modes = ("read-only",) if read_only else ("deny", "auto") if supports_auto else ("deny",)
    if permission not in modes:
        raise SpawnFailed(f"{title} daemons only support --permission {' or '.join(modes)}")
    if read_only and os.name == "nt":
        raise SpawnFailed(
            f"{title} daemons are not supported on Windows: the daemon cannot guarantee App Server cleanup"
        )


def _check_live_parent(session_id: str) -> None:
    """Require an exact session id on the already running broker's authenticated roster."""
    import httpx

    from zettcode.broker.files import broker_dir, read_note
    from zettcode.broker.protocol import PROTOCOL_VERSION, SESSION_ID, roster_from_wire

    if not SESSION_ID.fullmatch(session_id):
        raise SpawnFailed(f"--parent-session-id needs an exact session id, not {session_id!r}")
    note = read_note(broker_dir())
    if note is None:
        raise SpawnFailed("no session broker is running, so the parent session cannot be checked")
    if note.version != PROTOCOL_VERSION:
        raise SpawnFailed(f"the session broker speaks protocol {note.version}, not {PROTOCOL_VERSION}; restart it")
    try:
        response = httpx.get(
            f"http://127.0.0.1:{note.port}/sessions",
            headers={"Authorization": f"Bearer {note.token}"},
            timeout=2.0,
            trust_env=False,
        )
    except (httpx.HTTPError, ValueError) as error:
        raise SpawnFailed(f"the session broker could not be reached to check parent session {session_id!r}") from error
    if response.status_code != 200:
        raise SpawnFailed(f"the session broker could not list live sessions (HTTP {response.status_code})")
    try:
        body = response.json()
    except ValueError as error:
        raise SpawnFailed("the session broker returned an invalid roster") from error
    if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
        raise SpawnFailed("the session broker returned an invalid roster")
    if not any(peer.session_id == session_id for peer in roster_from_wire(body["sessions"])):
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
