"""What the daemons leave on disk: the folder each one records itself in, and the registry of those folders.

A daemon's conversation is stored by its harness: ZettCode uses the session store, while Claude Code keeps its
own transcript. This module owns the process record, not the conversation:

    ~/.zettcode/daemon/<workspace path, levels joined with ->/
    ├── workspace.txt                 <- the path the folder belongs to, as the session store writes it
    ├── .locks/<session-id>/state.lock <- protects the descriptor even across removal
    └── <session-id>/
        ├── state.json                <- pid, status, model, effort, when it started (see :class:`State`)
        ├── heartbeat                 <- touched every few seconds: a pid that lives but has stopped working
        └── log                       <- what the daemon had to say: a failed turn, a refused message

The folder is named after the session id, so the id is the one handle a reader needs: ``daemon kill``, ``list`` and
``send_message(to=...)`` all take it. A :class:`Record` is one such folder; :class:`Registry` is all of them, and
:meth:`Registry.record` is the only way to a folder, created or not.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal

from zettcode.filelock import SingletonLock
from zettcode.wire import HARNESS_ZETTCODE, BranchCache, SessionCache, cache_hit_fraction

from . import COLLABORATION_MODES, PERMISSIONS

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable, Iterator

#: Bumped when the meaning of a field changes, so a file written by another version is not trusted blindly.
PROTOCOL = 1

#: How long a start may take before a state file that never appeared counts as a failed spawn.
START_SECONDS = 10.0

#: What a daemon is doing, as ``list`` words it. ``starting`` is a spawn the broker has not answered yet;
#: ``stopping`` is a kill that has been asked for and not yet landed.
STATUSES = ("starting", "idle", "working", "stopping")

#: How stale a heartbeat may be and still count as alive: three times the tick the daemon writes it on.
STALE_SECONDS = 30.0

#: The names of the files one daemon's folder holds.
STATE_FILE = "state.json"
BEAT_FILE = "heartbeat"
LOG_FILE = "log"

#: The lock a write to ``state.json`` is taken on: a daemon refreshes it while a reader may be relabelling it, and
#: a read-modify-write must not overwrite what the other just wrote.
STATE_LOCK = "state.lock"

#: How long a state write may wait for the other writer. Both hold it for one small file, so a wait is a moment.
STATE_LOCK_WAIT = 2.0

#: The file in the daemon folder that says which workspace path the folder belongs to.
OWNER_FILE = "workspace.txt"


def pid_runs(pid: int) -> bool:
    """Return whether a process with this id exists on this machine.

    POSIX asks with signal zero. Windows cannot: ``os.kill(pid, 0)`` there *is* ``CTRL_C_EVENT``, so it would send a
    Ctrl+C rather than ask anything. It goes through the kernel's own handle instead.
    """
    if not 0 < pid <= (0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF):
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        return _windows_pid_runs(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # somebody else's process, so it is there
    except OSError:
        return False
    return True


def _windows_pid_runs(pid: int) -> bool:  # pragma: no cover - exercised on Windows only
    """Return whether a process with this id exists, by asking the kernel rather than signalling it."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True, slots=True)
class TitleUpdate:
    """A single local request, held until the caller reads its acknowledgement or its deadline passes."""

    id: str
    title: str
    # Shared monotonic clock of the local machine, in seconds. A restart never inherits this request.
    deadline: float
    done: bool = False
    error: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.id, str)
            or not self.id
            or not isinstance(self.title, str)
            or type(self.deadline) not in (int, float)
            or not math.isfinite(self.deadline)
            or type(self.done) is not bool
            or (self.error is not None and not isinstance(self.error, str))
        ):
            raise ValueError("invalid daemon title request")


@dataclass(frozen=True, slots=True)
class State:
    """What one daemon says about itself, as its ``state.json`` holds it.

    Attributes:
        session_id: The session the daemon runs; its folder name, and the id a reader passes to ``kill``.
        workspace: The directory it works in, absolute.
        pid: The process id, so a live one can be found and a dead one noticed.
        status: One of :data:`STATUSES`.
        token: The word the process that spawned it waits for, so a spawn can tell its own child from an old one.
        started_at: Seconds since the epoch, for the "for 8m" column.
        model: The model it was started on, as the entry is shown; ``None`` until it has one.
        effort: The reasoning level it was started on, or ``None`` for the model's own default.
        title: The session's name, once it has one: what a reader recognises it by.
        name: The label the reader gave this daemon when starting it, if any: what it is *for*.
        permission: Native shell level or external harness permission mode.
        collaboration_mode: Independent mode passed to an external adapter; defaults to ``default`` for old records.
        system_prompt: The role it was started with, or ``None`` when it was given none. Kept so a restart (a new
            shell level, a companion coming back) is the same agent, and shown so a reader can tell which daemon is
            which.
        requested_model: A model a reader asked for while it runs, to be used from the next turn.
        requested_effort: A reasoning level a reader asked for while it runs, likewise.
        requested_error: Why the last requested model or level could not be put in force, or ``None``.
        broker: Whether the session broker was reachable at the last check, or ``None`` before one.
        input_tokens: Everything the session has sent to the model so far, cache reads included.
        output_tokens: Everything the model has generated for it, reasoning included.
        context_tokens: How full the context was on the newest call, or ``None`` before one was made.
        context_window: The window of the model it runs on, or ``None`` when it recorded no model.
        output_rate: Generated tokens per second of generation time at the daemon's newest report, or ``None`` when
            the runtime has not measured one.
        requests: How many model calls the session has made, or ``None`` when the record reported none.
    """

    session_id: str
    workspace: str
    pid: int
    status: str
    token: str
    started_at: float
    model: str | None = None
    effort: str | None = None
    title: str | None = None
    name: str | None = None
    permission: str | None = None
    system_prompt: str | None = None
    requested_model: str | None = None
    requested_effort: str | None = None
    requested_error: str | None = None
    broker: bool | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    #: The values a plugin's command-line options parsed, by entry-point name, as the daemon was started with them.
    #: Kept so a restart (a new shell level, a companion coming back) starts the same agent, not one whose plugins
    #: fell back to their defaults.
    plugin_arguments: dict[str, dict[str, object]] | None = None
    #: Explicit inherited state, by Plugin.name; independent of command-line arguments and kept across restarts.
    plugin_state: dict[str, dict[str, object]] | None = None
    keep: bool = False
    #: Written by ``kill``, the one stop that wants the record gone (``delete`` refuses a live daemon, and removes the
    #: record of a dead one itself). Without it a daemon that is told to stop leaves
    #: its record as a dead one, whoever told it: a reboot or a Ctrl-C is nobody asking for the daemon to be forgotten.
    remove: bool = False
    protocol: int = PROTOCOL
    #: Current turn's start, not the process's birth or the record's last write. Absent in older records.
    work_started_at: float | None = None
    #: Explicit broker-session attachment, independent of the conversation's storage lineage.
    parent_session_id: str | None = None
    #: The harness that owns the conversation. Older records are ZettCode sessions.
    harness: str = "zettcode"
    cache_hit_rate: float | None = None
    #: Only a daemon that runs the title request handler advertises it.
    live_title: bool = False
    title_update: TitleUpdate | None = None
    #: Identifies the last permission write, even when two writes chose the same level.
    permission_revision: str = ""
    #: Native runtime's last reported automatic compaction threshold, in tokens. Absent in older records.
    compaction_max_tokens: int | None = None
    session_cache: SessionCache | None = None
    branch_cache: BranchCache | None = None
    collaboration_mode: Literal["default", "plan"] = "default"
    #: Native runtime's newest reported generation speed, in output tokens per second; absent in older records.
    output_rate: float | None = None
    #: Model calls the session has made, as the runtime reported them; absent in older records.
    requests: int | None = None

    def same_owner(self, other: State) -> bool:
        """Check the identity of a daemon launch, not the status or fields it last wrote."""
        return (self.session_id, self.token, self.pid) == (other.session_id, other.token, other.pid)

    @classmethod
    def load(cls, folder: Path) -> State | None:
        """Return the state recorded in ``folder``, or ``None`` when there is none to believe.

        A file that does not parse, or that names another protocol, is no answer: the folder is then reported by its
        name alone, which is enough to kill it and see it is not one of ours. A state file whose stamp has not changed
        is answered from the listing cache, so a folder read twice is parsed once.
        """
        path = folder / STATE_FILE
        try:
            info = path.stat()
        except OSError:
            return None
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns)
        with _STATE_CACHE_LOCK:
            cached = _STATE_CACHE.get(path)
            if cached is not None and cached[0] == stamp:
                _STATE_CACHE.move_to_end(path)
                return cached[1]
        state = cls._load_uncached(folder)
        with _STATE_CACHE_LOCK:
            _STATE_CACHE[path] = (stamp, state)
            _STATE_CACHE.move_to_end(path)
            if len(_STATE_CACHE) > _STATE_CACHE_SIZE:
                _STATE_CACHE.popitem(last=False)
        return state

    @classmethod
    def _load_uncached(cls, folder: Path) -> State | None:
        """Read and validate the state file itself, without consulting the listing cache."""
        from zettcode.engine.plugins.children import decode_json, validate_child_state

        try:
            data = decode_json((folder / STATE_FILE).read_text(encoding="utf-8"))
            if not isinstance(data, dict) or type(data.get("protocol")) is not int or data["protocol"] != PROTOCOL:
                return None
            known = {item.name for item in fields(cls)}
            if data.get("title_update") is not None:
                request = data["title_update"]
                if not isinstance(request, dict):
                    return None
                data["title_update"] = TitleUpdate(**request)
            cache = SessionCache.from_wire(data.get("session_cache"))
            native = data.get("harness", HARNESS_ZETTCODE) == HARNESS_ZETTCODE
            data["session_cache"] = cache if cache is not None and (cache.scope == "call") == native else None
            data["branch_cache"] = BranchCache.from_wire(data.get("branch_cache")) if native else None
            state = cls(**{key: value for key, value in data.items() if key in known})
            if type(state.live_title) is not bool or not isinstance(state.permission_revision, str):
                return None
            strings = ("session_id", "workspace", "status", "token")
            if any(not isinstance(getattr(state, key), str) or not getattr(state, key) for key in strings):
                return None
            if state.status not in STATUSES or type(state.pid) is not int or state.pid < 0:
                return None
            if type(state.started_at) not in (int, float) or not math.isfinite(state.started_at):
                return None
            clock = state.work_started_at
            if clock is not None and (type(clock) not in (int, float) or not math.isfinite(clock) or clock <= 0):
                return None
            optional_strings = (
                "model",
                "effort",
                "title",
                "name",
                "permission",
                "system_prompt",
                "requested_model",
                "requested_effort",
                "requested_error",
                "parent_session_id",
            )
            if any(
                getattr(state, key) is not None and not isinstance(getattr(state, key), str) for key in optional_strings
            ):
                return None
            if state.parent_session_id is not None:
                from zettcode.broker.protocol import SESSION_ID

                if state.parent_session_id == state.session_id or not SESSION_ID.fullmatch(state.parent_session_id):
                    return None
            # The adapter might not be installed anymore; a stored ID still identifies local history.
            if not isinstance(state.harness, str) or not state.harness.strip():
                return None
            if state.collaboration_mode not in COLLABORATION_MODES:
                return None
            levels = (
                PERMISSIONS
                if state.harness == HARNESS_ZETTCODE
                else ("deny", "safe", "full", "auto", "read-only", "workspace-write")
            )
            if state.permission not in (None, *levels):
                return None
            if type(state.keep) is not bool or type(state.remove) is not bool:
                return None
            if state.broker is not None and type(state.broker) is not bool:
                return None
            for key in ("input_tokens", "output_tokens", "context_tokens", "context_window"):
                value = getattr(state, key)
                if value is not None and (type(value) is not int or value < 0):
                    return None
            rate = state.output_rate
            if rate is not None and (type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0):
                return None
            if state.requests is not None and (type(state.requests) is not int or state.requests < 0):
                return None
            for key in ("plugin_arguments", "plugin_state"):
                value = getattr(state, key)
                if value is not None:
                    validate_child_state(value)
            threshold = state.compaction_max_tokens
            if state.harness != HARNESS_ZETTCODE or type(threshold) is not int or threshold <= 0:
                threshold = None
            return replace(
                state,
                cache_hit_rate=cache_hit_fraction(state.cache_hit_rate),
                compaction_max_tokens=threshold,
                output_rate=float(rate) if rate is not None else None,
            )
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            return None

    def save(self, folder: Path) -> None:
        """Write this state into ``folder`` atomically, so a reader never sees half of it."""
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / f".state.{os.getpid()}.tmp"
        data = asdict(self)
        if self.session_cache is not None:
            data["session_cache"] = self.session_cache.to_wire()
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        target = folder / STATE_FILE
        for attempt in range(10):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:
                # On Windows a concurrent reader or antivirus scan can hold the target open briefly.
                if os.name != "nt" or attempt == 9:
                    temporary.unlink(missing_ok=True)
                    raise
                time.sleep(0.01 * (attempt + 1))


#: Listing caches: a parsed state keyed by its file stamp, a directory's children keyed by the directory's own stamp,
#: and whether a daemon folder still holds any record file keyed by the folder's stamp. Stamps make a warm listing
#: avoid re-reading state JSONs and workspace folders while a new, removed or changed one is still noticed at once.
_STATE_CACHE: OrderedDict[Path, tuple[tuple[int, int, int, int], State | None]] = OrderedDict()
_STATE_CACHE_LOCK = Lock()
_STATE_CACHE_SIZE = 2048
_FOLDERS_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], tuple[Path, ...]]] = OrderedDict()
_FOLDERS_CACHE_LOCK = Lock()
_FOLDERS_CACHE_SIZE = 4096
_PRESENT_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], bool]] = OrderedDict()
_PRESENT_CACHE_LOCK = Lock()
_PRESENT_CACHE_SIZE = 2048


class Record:
    """One daemon's folder: what it said about itself, and the proofs of life around it.

    Reading a record reads its state once, at construction, and whether the process is there: a command that lists
    ten daemons asks the disk ten times, and nothing between two reads of one record can change the answer without
    the file changing too.

    **When a record reads as alive.** Only while its pid answers *and* its heartbeat is fresh; either alone is not
    proof (a pid is reused, and a zombie its parent has not reaped still answers signal zero). A record that is left
    behind on purpose (a stop that asked to keep it) has no folder going away to say the process has stopped, so the
    process says it itself: :meth:`end_beat` is the last thing it writes, and **nothing may beat after it** — which is
    why ``Daemon.mark`` refuses every state but ``stopping`` once the daemon is stopping, ``take`` and ``_answer``
    refuse work, and the stop paths in :mod:`.process` that find the process already gone take the beat away too.
    A new writer of this folder that touches the heartbeat has to respect that, or a stopped daemon reads as running
    for the thirty seconds a beat stays fresh (invariant H29).
    """

    def __init__(self, folder: Path) -> None:
        """Take the folder, read what is in it, and decide whether its process is still there."""
        self.folder = folder
        self.state: State | None = State.load(folder)
        self.alive = self._alive()
        self._legacy_lock: SingletonLock | None = None

    def __repr__(self) -> str:  # pragma: no cover - debugging only
        return f"Record({str(self.folder)!r}, {self.status})"

    @property
    def session_id(self) -> str:
        """Return the session the folder belongs to: the recorded one, or the folder's name."""
        return self.state.session_id if self.state is not None else self.folder.name

    @property
    def status(self) -> str:
        """Return what to show as its status: ``dead`` when the process is gone, else the state it wrote."""
        if not self.alive:
            return "dead"
        return self.state.status if self.state is not None else "unknown"

    @property
    def dead(self) -> bool:
        """Return whether this is an entry whose process is gone."""
        return not self.alive

    @property
    def log_path(self) -> Path:
        """Return the file the daemon writes its own account into."""
        return self.folder / LOG_FILE

    def seconds(self, now: float | None = None) -> float:
        """Return how long it has been running, or zero when it never said."""
        if self.state is None:
            return 0.0
        return max(0.0, (now if now is not None else time.time()) - self.state.started_at)

    def updated(self) -> float:
        """Return when this record's state was last written, or zero when it never was.

        That is the daemon's own last change — a status as a turn began or ended, a label a reader set, the counters
        while it works — and unlike the heartbeat, which says the process is alive every few seconds, it moves only
        when something about the daemon changed. A dead daemon keeps the time of its last write, which is what a list
        sorted by activity wants for it.
        """
        try:
            return (self.folder / STATE_FILE).stat().st_mtime
        except OSError:
            return 0.0

    def _alive(self) -> bool:
        """Return whether the process the state names is running and keeping its heartbeat.

        A pid alone is not enough: pids are reused, and a daemon that wedged now holds a file forever. The heartbeat
        is the part a wedged process stops writing, so both have to say yes.
        """
        return self.is_live(self.state)

    def is_live(self, state: State | None) -> bool:
        """Check the supplied state against the current heartbeat rather than the snapshot taken at construction."""
        if state is None or state.pid <= 0 or not pid_runs(state.pid):
            return False
        try:
            age = time.time() - (self.folder / BEAT_FILE).stat().st_mtime
        except OSError:
            return False
        return age <= STALE_SECONDS

    def save(self, state: State) -> None:
        """Write this record's state, and believe what was written."""
        state.save(self.folder)
        self.state = state

    def change(self, produce: Callable[[State | None], State], *, wait: float = STATE_LOCK_WAIT) -> State:
        """Read the state under a lock, let ``produce`` make the new one, write it, and believe it.

        A daemon writes its state as a turn begins and ends; a reader changes its label while the daemon runs. Both
        go through here, so the file is read *inside* the lock: a write cannot overwrite a field the other writer
        put there after this caller read the record.

        Args:
            produce: Makes the new state from the one on disk, or from ``None`` when there is none.
            wait: Seconds to wait for the lock. A caller on an event loop passes ``0`` and takes a failure for an
                answer, rather than blocking the loop on a lock another process holds for a moment.
        """
        with self.editing(wait=wait) as current:
            state = produce(current)
            self.save(state)
            return state

    @contextmanager
    def editing(self, *, wait: float = STATE_LOCK_WAIT, allow_malformed: bool = False) -> Iterator[State | None]:
        """Hold the state lock across an owner-only edit of both the session and its daemon record."""
        lock = self._state_lock()
        if not lock.acquire(wait=wait):
            raise OSError("another process is writing the daemon's state")
        legacy = SingletonLock(self.folder / STATE_LOCK)
        try:
            # Older processes take only the in-record lock. Always take it second, including on new records.
            if self.folder.exists() and not legacy.acquire(wait=wait):
                raise OSError("another process is writing the daemon's state")
            current = State.load(self.folder)
            if current is None and not allow_malformed:
                try:
                    (self.folder / STATE_FILE).stat()
                except FileNotFoundError:
                    pass
                else:
                    raise OSError("the daemon state is malformed; refusing to overwrite its saved descriptor")
            self._legacy_lock = legacy
            yield current
        finally:
            self._legacy_lock = None
            legacy.release()
            lock.release()

    def _state_lock(self) -> SingletonLock:
        # Unlike the record itself, this pathname is not removed at shutdown. Otherwise a concurrent claim
        # could open a new inode while a remover still holds the old inode (or fail to unlink it on Windows).
        return SingletonLock(self.folder.parent / ".locks" / self.folder.name / STATE_LOCK)

    def startup_backup(self, token: str) -> Path:
        """Locate this launch's rollback descriptor outside the record it may displace."""
        from hashlib import sha256

        return self.folder.parent / ".spawn" / sha256(token.encode()).hexdigest()

    def beat(self) -> None:
        """Write the heartbeat: proof that this process is still doing its rounds."""
        try:
            (self.folder / BEAT_FILE).write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    def end_beat(self) -> None:
        """Take the heartbeat away: the daemon's last word when it leaves its record behind.

        A record that stays has no folder going away to say the process has stopped, and a pid is no proof either —
        a zombie its parent has not reaped still answers signal zero. No heartbeat is: the record then reads as dead
        at once, instead of after the thirty seconds a stale beat takes.
        """
        try:
            (self.folder / BEAT_FILE).unlink()
        except OSError:
            pass

    def end_owned_beat(self, token: str) -> None:
        """Clear this process's heartbeat without racing a new owner of the record."""
        try:
            with self.editing() as current:
                if current is not None and current.token == token:
                    self.end_beat()
        except OSError:
            return

    def beating(self) -> bool:
        """Return whether a heartbeat file is there to be read, whatever its age."""
        return (self.folder / BEAT_FILE).exists()

    def log(self, text: str) -> None:
        """Append one line to the daemon's log; a log that cannot be written is not worth failing a daemon over."""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with self.log_path.open("a", encoding="utf-8") as log:
                log.write(f"{stamp} {text}\n")
        except OSError:
            pass

    def remove(self) -> None:
        """Remove this record and its folder; callers in production hold the stable lock."""
        if self._legacy_lock is not None:
            # Windows cannot remove an open lock file. The stable lock still excludes new writers;
            # only remove records whose owning legacy process has already stopped (or is itself removing).
            self._legacy_lock.release()
        shutil.rmtree(self.folder, ignore_errors=True)
        parent = self.folder.parent
        try:
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass


class Registry:
    """Every daemon recorded under one root: the folders, and the workspace each folder belongs to.

    The root is ``$ZETTCODE_DAEMON_DIR`` or ``~/.zettcode/daemon``. A workspace's folders sit under a name derived
    from its path by the session store's own helper, so the two trees say the same thing about the same project.
    """

    def __init__(self, root: Path | None = None) -> None:
        """Point at a root, or at the default one."""
        self.root = root if root is not None else _default_root()

    def workspace(self, workspace: str | Path, *, create: bool = False) -> Path:
        """Return the folder this workspace's daemons are recorded in.

        Args:
            workspace: The directory the daemons work in.
            create: Make the folder and write the note saying whose it is, when it is not there yet.
        """
        # Imported here, not at the top: `engine.storage` is the session store's package, and loading it would make
        # `daemon --help` pay for the whole store. Only two path helpers are wanted, and only when a folder is.
        from zettcode.engine.storage.layout import claim_workspace, open_workspace

        folder = open_workspace(self.root, workspace)
        if create:
            claim_workspace(folder, workspace)
        return folder

    def record(self, workspace: str | Path, session_id: str, *, create: bool = False) -> Record:
        """Return the record one daemon keeps itself in, made when ``create`` is set."""
        folder = self.workspace(workspace, create=create) / session_id
        if create:
            folder.mkdir(parents=True, exist_ok=True)
        return Record(folder)

    def all(self) -> tuple[Record, ...]:
        """Return every daemon recorded under the root, whichever workspace it works in, in no particular order.

        A folder with no readable state is still a record: its process may be there (a crash halfway through a
        start), and a reader who wants it gone can kill it by the name of the folder.
        """
        found: list[Record] = []
        for workspace in self._folders(self.root):
            for folder in self._folders(workspace):
                if _record_present(folder):
                    found.append(Record(folder))
        return tuple(found)

    def find(self, session_id: str) -> Record | None:
        """Return the daemon whose session is ``session_id``, whichever workspace it works in."""
        return next((record for record in self.all() if record.session_id == session_id), None)

    @staticmethod
    def _folders(path: Path) -> tuple[Path, ...]:
        """Return the directories directly under ``path``, or nothing when it cannot be read.

        The answer is kept while the directory's own stamp has not moved: a warm listing walks the root and its
        workspaces without reading the same folder names from the filesystem again, and a folder added or removed
        moves the stamp it is checked against.
        """
        try:
            info = path.stat()
        except OSError:
            return ()
        stamp = (info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        with _FOLDERS_CACHE_LOCK:
            cached = _FOLDERS_CACHE.get(path)
            if cached is not None and cached[0] == stamp:
                _FOLDERS_CACHE.move_to_end(path)
                return cached[1]
        try:
            found = tuple(sorted(item for item in path.iterdir() if item.is_dir()))
        except OSError:
            found = ()
        with _FOLDERS_CACHE_LOCK:
            _FOLDERS_CACHE[path] = (stamp, found)
            _FOLDERS_CACHE.move_to_end(path)
            if len(_FOLDERS_CACHE) > _FOLDERS_CACHE_SIZE:
                _FOLDERS_CACHE.popitem(last=False)
        return found


def _record_present(folder: Path) -> bool:
    """Return whether a daemon folder still holds a state, heartbeat or log, cached by the folder's own stamp."""
    try:
        info = folder.stat()
    except OSError:
        return False
    stamp = (info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    with _PRESENT_CACHE_LOCK:
        cached = _PRESENT_CACHE.get(folder)
        if cached is not None and cached[0] == stamp:
            _PRESENT_CACHE.move_to_end(folder)
            return cached[1]
    present = False
    for name in (STATE_FILE, BEAT_FILE, LOG_FILE):
        try:
            (folder / name).stat()
        except FileNotFoundError:
            continue
        except OSError:
            pass  # Denied access is not proof of absence; keep the record for explicit recovery.
        present = True
        break
    with _PRESENT_CACHE_LOCK:
        _PRESENT_CACHE[folder] = (stamp, present)
        _PRESENT_CACHE.move_to_end(folder)
        if len(_PRESENT_CACHE) > _PRESENT_CACHE_SIZE:
            _PRESENT_CACHE.popitem(last=False)
    return present


def _default_root() -> Path:
    """Return the folder the daemons are recorded under: ``$ZETTCODE_DAEMON_DIR``, or ``~/.zettcode/daemon``."""
    override = os.getenv("ZETTCODE_DAEMON_DIR")
    return Path(override).expanduser() if override else Path.home() / ".zettcode" / "daemon"
