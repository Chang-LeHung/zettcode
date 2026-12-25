"""Background agents, from code: start one, list them, read what one logged, stop one.

A daemon is a session with nobody at the keyboard (see ``docs/guide/daemons.md``). ``zettcode daemon`` is its
command line; this module is the same thing for a program, so a front end that manages daemons does not parse the
output of a command or reach into the folders the daemons keep their records in::

    from zettcode.sdk.daemons import list_daemons, spawn_daemon, stop_daemon

    daemon = await spawn_daemon("~/project", name="reviewer", permission="safe")
    print(daemon.session_id)             # message it with ``Client.send`` or the ``send_message`` tool
    for item in list_daemons():
        print(item.session_id, item.status)
    await stop_daemon(daemon.session_id)

A daemon is a separate process, so none of this is bound by the one-workspace-per-process rule of a
:class:`~zettcode.sdk.client.Client`. Nothing here imports the daemon's own code until it is used.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from json import JSONDecodeError
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any, Literal

from .errors import ConfigurationError, DaemonStartError, SessionNotFoundError
from .external_history import HistoryPage
from .types import DaemonInfo, SessionStatsInfo

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.daemon.state import Record

__all__ = [
    "PERMISSIONS",
    "UsageReaders",
    "daemon_history_page",
    "daemon_history_stamp",
    "daemon_log",
    "default_effort",
    "delete_daemon",
    "list_daemons",
    "session_totals",
    "spawn_daemon",
    "stop_daemon",
    "update_daemon",
]

#: Native daemon shell levels. ``ask`` uses live approvals in the terminal inbox.
PERMISSIONS = ("deny", "ask", "safe", "full")


def default_effort(
    model: str | None = None, *, path: str | Path | None = None, workspace: str | Path | None = None
) -> str:
    """Return the reasoning level a daemon runs at when nobody names one: the middle of what its model accepts.

    Providers do not all take every level, and a model's own default is not always in the middle of them, so the
    middle is the one answer that means "as much as the model is willing to do by default" whatever it lists.
    A list with an even number of levels takes the higher of the two middles: of ``low, medium, high`` that is
    ``medium``, and of ``off … ultra`` (eight) it is ``high``.

    Args:
        model: The model by the name :func:`~zettcode.sdk.models.list_models` or
            :func:`~zettcode.sdk.models.available_models` gives, or ``None`` for the first one.
        path: The configuration file, or the default one.
        workspace: The directory the daemon will work in, or ``None`` for the current directory; a plugin's
            offered models are read for this workspace.

    Returns:
        The level's name, or an empty string when no model is available to ask.
    """
    from .models import available_models, list_models

    try:
        listed = list_models(path)
    except (OSError, ValueError):
        # No configuration to read is a daemon that runs on the model's own default, not a spawn that fails: the
        # same file is read again by the child, which says what it thinks of it.
        return ""
    chosen = None
    if listed:
        if model:
            matched = [info for info in listed if info.name == model or info.model == model]
            if len(matched) > 1:
                # A name this machine does not have, or one two entries answer to: no level is the honest answer, and
                # the start that follows says which models there are.
                return ""
            chosen = matched[0] if matched else None
        else:
            chosen = listed[0]
    if chosen is None:
        # The file lists none (or not the named one): a plugin may offer it.
        try:
            available = available_models(
                Path(workspace).expanduser() if workspace is not None else Path.cwd(), path=path
            )
        except (OSError, ValueError):
            return ""
        if model:
            matched = [info for info in available if info.name == model or info.model == model]
            chosen = matched[0] if len(matched) == 1 else None
        else:
            chosen = available[0] if available else None
    if chosen is None:
        return ""
    levels = [str(level) for level in chosen.efforts]
    return levels[len(levels) // 2] if levels else ""


def _info(record: Record) -> DaemonInfo:
    """Return the SDK's value for a daemon's record."""
    state = record.state
    if state is None:
        return DaemonInfo(session_id=record.session_id, status=record.status, updated_at=record.updated())
    return DaemonInfo(
        session_id=record.session_id,
        workspace=state.workspace,
        status=record.status,
        name=state.name,
        title=state.title,
        model=state.model,
        effort=state.effort,
        permission=state.permission,
        collaboration_mode=state.collaboration_mode,
        system_prompt=state.system_prompt,
        pid=state.pid,
        started_at=state.started_at,
        updated_at=record.updated(),
        work_started_at=state.work_started_at if record.status == "working" else None,
        input_tokens=state.input_tokens,
        output_tokens=state.output_tokens,
        output_rate=state.output_rate,
        requests=state.requests,
        context_tokens=state.context_tokens,
        context_window=state.context_window,
        requested_model=state.requested_model,
        requested_effort=state.requested_effort,
        requested_error=state.requested_error,
        broker=state.broker,
        parent_session_id=state.parent_session_id,
        harness=state.harness,
        cache_hit_rate=state.cache_hit_rate,
        session_cache=state.session_cache,
        branch_cache=state.branch_cache,
        compaction_max_tokens=state.compaction_max_tokens,
    )


def list_daemons() -> list[DaemonInfo]:
    """Return every daemon recorded on this machine, whichever workspace it works in, newest first.

    A daemon whose process is gone, however it went (a stop, a reboot, Ctrl-C), is listed with the status ``dead``
    until it is killed or deleted, which remove the record.
    This reads a few small files per daemon, so it is cheap to call often.
    """
    from zettcode.daemon.state import Registry

    found = sorted(Registry().all(), key=lambda record: record.state.started_at if record.state else 0.0, reverse=True)
    return [_info(record) for record in found]


class UsageReaders:
    """The ledger readers :func:`session_totals` works with, kept between calls.

    A :class:`~zettcode.engine.storage.ledger.LedgerReader` is made to be reused: it holds the index of what it read, so a
    second look parses only what was appended. A caller that asks often (a page that polls) keeps one of these. Readers
    are kept by the *folder* they read, and a workspace is resolved to its folder on every call, so a folder that was
    renamed (an older folder name is moved to the readable one when a terminal opens the project) is followed rather than
    read as empty. It also remembers where a session without a known folder was found, and when one was last looked for
    in vain, so a deleted daemon that is still a member of a group is not searched for in every folder on every call.

    The readers are not thread-safe on their own: :attr:`lock` is held by :func:`session_totals` for the whole of a call,
    so two pages polling at once take turns instead of rewriting the same index files together.
    """

    #: Seconds before a session that was not found anywhere is looked for again.
    RETRY = 300.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Start with nothing read; ``clock`` is for tests."""
        self._clock = clock
        self.lock = threading.Lock()
        self._readers: dict[str, Any] = {}
        self._folders: dict[str, Path] = {}
        self._missed: dict[str, float] = {}

    def reader(self, root: Path, workspace: str | Path) -> Any:
        """Return the reader of a workspace's folder as it is named now, made once per folder."""
        from zettcode.engine.storage.layout import find_workspace

        return self.reader_at(find_workspace(root, workspace))

    def reader_at(self, folder: Path) -> Any:
        """Return the reader of a folder, made once."""
        from zettcode.engine.storage.ledger import LedgerReader

        found = self._readers.get(str(folder))
        if found is None:
            found = self._readers[str(folder)] = LedgerReader.at(folder)
        return found

    def folder_of(self, session_id: str) -> Path | None:
        """Return the folder a session was found in, or ``None`` when it has not been."""
        return self._folders.get(session_id)

    def remember(self, session_id: str, folder: Path) -> None:
        """Note that a session lives in ``folder``."""
        self._folders[session_id] = folder
        self._missed.pop(session_id, None)

    def forget(self, session_id: str) -> None:
        """Drop where a session was found, because it is not there any more: the next call searches again."""
        self._folders.pop(session_id, None)

    def prune(self, folders: set[str], sessions: set[str]) -> None:
        """Drop what the call just made did not use: a reader of a folder it did not read, a session it did not ask for."""
        for key in [key for key in self._readers if key not in folders]:
            del self._readers[key]
        for session_id in [item for item in self._folders if item not in sessions]:
            del self._folders[session_id]
        for session_id in [item for item in self._missed if item not in sessions]:
            del self._missed[session_id]

    def worth_searching(self, session_id: str) -> bool:
        """Return whether a session that is in no known folder should be searched for now."""
        at = self._missed.get(session_id)
        return at is None or self._clock() - at >= self.RETRY

    def missed(self, session_id: str) -> None:
        """Note that a session was looked for in every folder and is in none."""
        self._missed[session_id] = self._clock()


def session_totals(
    wanted: Mapping[str, Sequence[str]],
    *,
    store: str | Path | None = None,
    unplaced: Sequence[str] = (),
    readers: UsageReaders | None = None,
) -> dict[str, SessionStatsInfo]:
    """Return what sessions have spent, whichever workspace each works in: requests, tokens and the cached share.

    Args:
        wanted: The session ids to look up, by the directory they work in. A daemon's ``workspace`` is that directory.
        store: The session store, or ``None`` for the user's own.
        unplaced: Ids whose directory is not known (a daemon that was deleted leaves its conversation behind). They are
            looked for in every workspace's folder of the store.
        readers: Readers kept from an earlier call, so this one reads only what changed. Without them every call reads
            from the index again.

    A session that is not counted (a subagent's) or cannot be read has no entry. Reading is incremental and kept in the
    store's own summary; it does file I/O, so call it off the event loop.
    """
    kept = readers if readers is not None else UsageReaders()
    with kept.lock:
        return _session_totals(kept, wanted, store, unplaced)


def _session_totals(
    kept: UsageReaders, wanted: Mapping[str, Sequence[str]], store: str | Path | None, unplaced: Sequence[str]
) -> dict[str, SessionStatsInfo]:
    from zettcode.engine.storage.records import SAFE_SESSION_ID, STORE_FILE
    from zettcode.paths import DEFAULT_STORE

    from .translation import stats_from

    root = Path(store).expanduser() if store is not None else DEFAULT_STORE
    found: dict[str, SessionStatsInfo] = {}
    used: set[str] = set()
    for workspace, ids in wanted.items():
        if not workspace or not ids:
            continue
        try:
            reader = kept.reader(root, workspace)
            used.add(str(reader.directory))
            stats = reader.stats(ids)
        except (OSError, RuntimeError):  # RuntimeError: a `~` workspace when no home directory can be found
            continue
        found.update({session_id: stats_from(item) for session_id, item in stats.items()})
    lost = [
        session_id
        for session_id in unplaced
        if session_id not in found and SAFE_SESSION_ID.match(session_id) and ".." not in session_id
    ]
    by_folder: dict[Path, list[str]] = {}
    searching: list[str] = []
    for session_id in lost:
        folder = kept.folder_of(session_id)
        if folder is not None:
            by_folder.setdefault(folder, []).append(session_id)
        elif kept.worth_searching(session_id):
            searching.append(session_id)
    if searching:
        try:
            folders = [item for item in root.iterdir() if item.is_dir()]
        except OSError:
            folders = None  # the store could not be listed: that says nothing about the sessions, so none is "missed"
        if folders is not None:
            for folder in folders:
                for session_id in [item for item in searching if (folder / item / STORE_FILE).is_file()]:
                    kept.remember(session_id, folder)
                    by_folder.setdefault(folder, []).append(session_id)
            for session_id in searching:
                if kept.folder_of(session_id) is None:
                    kept.missed(session_id)
    for folder, ids in by_folder.items():
        used.add(str(folder))
        try:
            stats = kept.reader_at(folder).stats(ids)
        except OSError:
            continue
        found.update({session_id: stats_from(item) for session_id, item in stats.items()})
        for session_id in ids:
            # No answer for one remembered here, and its file is gone: the folder moved or the session was deleted, so
            # the next call looks again instead of reading the old place as empty for good.
            if session_id not in stats and not (folder / session_id / STORE_FILE).is_file():
                kept.forget(session_id)
    kept.prune(used, {*unplaced, *(item for ids in wanted.values() for item in ids)})
    return found


async def spawn_daemon(
    workspace: str | Path,
    *,
    model: str | None = None,
    effort: str | None = None,
    resume: str | None = None,
    name: str | None = None,
    title: str | None = None,
    permission: str | None = None,
    system_prompt: str | None = None,
    plugin_state: dict[str, dict[str, object]] | None = None,
    parent_session_id: str | None = None,
    harness: str | None = None,
    collaboration_mode: Literal["default", "plan"] | None = None,
    result_file: str | Path | None = None,
    _inherited_permission: str | None = None,
) -> DaemonInfo:
    """Start a background agent and return it once it can be messaged.

    Args:
        workspace: The directory it works in; it has to exist.
        model: The model to run on, by the name :func:`~zettcode.sdk.models.available_models` gives, or ``None`` for
            the first one.
        effort: The reasoning level, or ``None`` for the model's own.
        resume: A stored session of that workspace to continue instead of starting an empty one.
        harness: The harness to run, defaulting to the saved harness on resume or ZettCode for a new daemon.
        name: A label saying what the daemon is for, recorded beside it.
        title: What to call the session. ``None`` lets it name itself from its first answer.
        permission: ZettCode shell level (``deny``, ``ask``, ``safe``, or ``full``), Claude Code mode
            (``auto`` or ``deny``; new daemons default to ``auto``), Codex mode (``read-only``, or
            ``workspace-write`` on POSIX with approve-for-me escalations before live inbox review), or Antigravity
            CLI mode (``auto``, the default for a new daemon). Resumes retain the saved level unless explicit.
        collaboration_mode: ``default`` or ``plan`` for harnesses that support collaboration modes. Independent of
            permission; when omitted, resumes keep the saved mode and new daemons use ``default``.
        system_prompt: A role, added to the system prompt of every request the daemon makes: how one background
            agent is a reviewer and another a builder. It belongs to the process, so ``resume`` by hand opens the
            conversation without it; every restart that stays on the session keeps it — :func:`update_daemon`, the
            broker restart, `/hub` and the gateway's Restart — and a blank role is refused.
        plugin_state: Explicit JSON inheritance, keyed by ``Plugin.name``. ``Client.spawn_daemon`` snapshots its
            active plugins for this; this module-level helper has no active client to inherit from. A remembered
            daemon resume preserves its saved state and refuses a conflicting nonempty snapshot.
        result_file: Where a direct turn's outcome is written, once per launch, as JSON. ``None`` writes no file.

    Raises:
        ConfigurationError: The permission is not one of :data:`PERMISSIONS`, the workspace is not a directory, or
            the role is blank (whitespace only), which would run as no role at all.
        DaemonStartError: The process exited, or never became reachable; the message is what it said.
    """
    from zettcode.daemon import COLLABORATION_MODES, SPAWN_PERMISSIONS

    if permission is not None and permission not in SPAWN_PERMISSIONS:
        raise ConfigurationError(f"A daemon's permission is one of {', '.join(SPAWN_PERMISSIONS)}, not {permission!r}")
    if collaboration_mode is not None and collaboration_mode not in COLLABORATION_MODES:
        raise ConfigurationError(f"A daemon's collaboration mode is default or plan, not {collaboration_mode!r}")
    if system_prompt is not None and not system_prompt.strip():
        # The same refusal the process makes, said as a configuration error so a caller is not told a start failed
        # when nothing was started: a blank role runs as none, and the reader would think it had one.
        raise ConfigurationError("A daemon's system prompt needs at least one character")
    folder = Path(workspace).expanduser()
    if not folder.is_dir():
        raise ConfigurationError(f"No such directory: {folder}")
    from zettcode.daemon.process import Daemons, SpawnFailed

    role = None if system_prompt is None else system_prompt.strip()

    def start() -> Record:
        extra: dict[str, Any] = {}
        if parent_session_id is not None:
            extra["parent_session_id"] = parent_session_id
        if result_file is not None:
            extra["result_file"] = str(result_file)
        return Daemons().start(
            folder,
            model=model,
            effort=effort,
            resume=resume,
            harness=harness,
            name=name or None,
            title=title or None,
            permission=permission,
            collaboration_mode=collaboration_mode,
            system_prompt=role,
            plugin_state=plugin_state,
            inherited_permission=_inherited_permission,
            **extra,
        )

    try:
        record = await asyncio.to_thread(start)
    except SpawnFailed as error:
        raise DaemonStartError(str(error), str(error.log) if error.log is not None else None) from error
    return _info(record)


async def stop_daemon(session_id: str, *, force: bool = False, keep: bool = False) -> str:
    """Stop a daemon and say in one sentence what happened.

    The session itself stays, with everything the daemon did, so it can be opened afterwards. By default the
    daemon's record is removed too; with ``keep`` it stays, listed as ``dead``, so the daemon can be started again
    (``spawn_daemon(..., resume=session_id)``) or removed for good with :func:`delete_daemon`. A daemon whose
    process was already gone only has its record removed (or kept).

    Args:
        session_id: The daemon, as :func:`list_daemons` gives it.
        force: Stop it even in the middle of a turn, which throws that turn away.
        keep: Leave the record, as a dead one, instead of removing it.

    Raises:
        SessionNotFoundError: No daemon has that session.
        ConfigurationError: It is working on a turn and ``force`` was not given.
    """
    from zettcode.daemon.process import Daemons, StillWorking, UpdateFailed
    from zettcode.daemon.state import Registry

    registry = Registry()
    record = registry.find(session_id)
    if record is None:
        raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
    try:
        return await asyncio.to_thread(lambda: Daemons(registry).stop(record, force=force, keep=keep))
    except (StillWorking, UpdateFailed) as error:
        raise ConfigurationError(str(error)) from error


async def delete_daemon(session_id: str) -> str:
    """Remove a daemon record and, for ZettCode only, its stored conversation. This cannot be undone.

    Raises:
        SessionNotFoundError: No daemon has that session.
        ConfigurationError: Its process is still running (stop it first), or its session is open in another process.
    """
    from zettcode.daemon.process import Daemons, StillRunning, UpdateFailed
    from zettcode.daemon.state import Registry

    registry = Registry()
    record = registry.find(session_id)
    if record is None:
        raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
    try:
        return await asyncio.to_thread(Daemons(registry).delete, record)
    except (StillRunning, UpdateFailed) as error:
        raise ConfigurationError(str(error)) from error


async def update_daemon(
    session_id: str,
    *,
    title: str | None = None,
    name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    permission: str | None = None,
    system_prompt: str | None = None,
) -> DaemonInfo:
    """Change what is recorded about a daemon: its session's name, its own label, or what it runs on.

    The label may be changed while the daemon runs. A live ZettCode daemon saves its own session title without
    interrupting a turn, and this call waits briefly for confirmation from that process. For a stopped external
    daemon, only the local display title changes; live title edits are not supported. A model or an effort is a
    request the running daemon puts in force before its next turn; a daemon that is not running cannot be moved
    to another model. A permission or system prompt is a restart, not a request: both are handed to the process
    when it starts, so a running native daemon is stopped and started again on the same session —
    the conversation survives, a turn in flight does not, and a daemon in the middle of one is refused.

    Args:
        session_id: The daemon, as :func:`list_daemons` gives it.
        title: The name to give its session, or ``None`` to leave it.
        name: The label to record, ``""`` to clear it, or ``None`` to leave it.
        model: The model it should run from the next turn on, by display name or id, or ``None`` to leave it.
        effort: The reasoning level it should run from the next turn on, or ``None`` to leave it.
        permission: Its native shell level — ``deny``, ``ask``, ``safe`` or ``full`` — or ``None`` to leave it.
        system_prompt: The role prompt to record, ``""`` to clear it, or ``None`` to leave it.

    Raises:
        SessionNotFoundError: No daemon has that session.
        ConfigurationError: The title update is unsupported, invalid or not confirmed, the session is open in
            another process, the model or effort is not configured, or the permission or role cannot be changed.
    """
    from zettcode.daemon.process import Daemons, UpdateFailed
    from zettcode.daemon.state import Registry

    registry = Registry()
    record = registry.find(session_id)
    if record is None:
        raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
    try:
        updated = await asyncio.to_thread(
            Daemons(registry).update,
            record,
            title=title,
            name=name,
            model=model,
            effort=effort,
            permission=permission,
            system_prompt=system_prompt,
        )
    except UpdateFailed as error:
        raise ConfigurationError(str(error)) from error
    return _info(updated)


async def daemon_history_page(
    workspace: str | Path, session_id: str, harness: str, *, before: int | None = None, limit: int = 50
) -> HistoryPage:
    """Read a page of the local external transcript without opening the vendor conversation.

    Pass the returned ``older`` cursor as ``before`` to read backwards. Events in each page are chronological;
    tool calls and results may span pages. The daemon record need not still exist.
    """
    from zettcode.daemon.external import history_for
    from zettcode.daemon.state import Registry

    def read() -> HistoryPage:
        history = history_for(Registry(), str(workspace), session_id)
        if not history.path.is_file():
            raise SessionNotFoundError("No local external history for this daemon; it may predate local recording")
        try:
            return history.page(session_id=session_id, harness=harness, before=before, limit=limit)
        except (JSONDecodeError, UnicodeError, TypeError, OSError) as error:
            raise SessionNotFoundError(f"Cannot read local external history: {error}") from error

    return await asyncio.to_thread(read)


def daemon_history_stamp(workspace: str | Path, session_id: str, harness: str) -> tuple[int, int] | None:
    """Return the modification time and size of a daemon's local external journal, or ``None`` when it has none.

    The journal is resolved the same way :func:`daemon_history_page` reads it, from the journal's index and its
    file metadata, without opening the journal, creating a folder or needing the daemon record to exist. A journal
    that is missing, damaged, or belongs to another harness or session is not this daemon's history, so it has no
    stamp.
    """
    try:
        from zettcode.daemon.external import history_for
        from zettcode.daemon.state import Registry

        history = history_for(Registry(), str(workspace), session_id)
        summary = history.summary(session_id)
        if summary is None or summary.harness != harness:
            return None
        seen = history.path.stat()
    except (ValueError, OSError, RuntimeError):
        return None
    if not S_ISREG(seen.st_mode):
        return None
    return (seen.st_mtime_ns, seen.st_size)


def daemon_log(session_id: str, *, lines: int = 200) -> str:
    """Return the last ``lines`` lines a daemon wrote about itself: the tools it ran and the turns that failed.

    Raises:
        SessionNotFoundError: No daemon has that session.
    """
    from zettcode.daemon.state import Registry

    record = Registry().find(session_id)
    if record is None:
        raise SessionNotFoundError(f"No daemon runs session {session_id!r}")
    wanted = max(1, lines)
    try:
        with record.log_path.open("rb") as handle:
            # The end of the file is enough: a log that has grown for weeks is not read whole for its last lines.
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - wanted * 400))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(tail.splitlines()[-wanted:])
