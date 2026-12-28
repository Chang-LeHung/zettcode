"""Read the git branch and uncommitted line counts for a workspace.

The shell asks for a workspace's status on every paint, so readings are cached for a short time and refreshed when a
turn ends or the terminal regains focus. The line counts cover the workspace directory: tracked changes against
``HEAD`` — staged and unstaged alike — plus the lines of untracked non-ignored text files, which git's diff leaves out.
One reading shares a deadline across every git command and its file reads, so a slow repository cannot hold a paint
for longer than :data:`GIT_TIMEOUT`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

__all__ = [
    "GIT_TIMEOUT",
    "MAX_UNTRACKED_BYTES",
    "MAX_UNTRACKED_FILES",
    "REFRESH_SECONDS",
    "GitStatus",
    "GitStatusCache",
    "GitStatusError",
    "parse_numstat",
    "read_git_status",
]

#: Seconds one whole reading may take before it is given up on.
GIT_TIMEOUT = 1.5

#: Seconds one reading is reused before git is asked again.
REFRESH_SECONDS = 2.0

#: Bounds on the untracked files one reading reads in Python.
MAX_UNTRACKED_FILES = 2000
MAX_UNTRACKED_BYTES = 4 * 1024 * 1024

#: Most ``(path, mtime_ns, size)`` untracked readings one cache keeps before it is cleared.
_UNTRACKED_CACHE_LIMIT = 4096

_UntrackedKey = tuple[Path, int, int]
_UntrackedReadings = dict[_UntrackedKey, tuple[int, int]]

#: Variables that point git at another repository than the workspace's own.
_REPOSITORY_VARIABLES = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


class GitStatusError(RuntimeError):
    """git could not be run, or did not finish a reading before its deadline."""


@dataclass(frozen=True, slots=True)
class GitStatus:
    """The branch and working-tree line changes of one workspace.

    Attributes:
        branch: Current branch name, or the short commit hash on a detached ``HEAD``.
        added: Lines added in tracked files relative to ``HEAD`` (staged and unstaged), plus lines in untracked files.
        removed: Lines removed in tracked files relative to ``HEAD``, staged and unstaged.
    """

    branch: str
    added: int = 0
    removed: int = 0

    @property
    def changed(self) -> bool:
        """Return whether there is at least one added or removed line to show."""
        return bool(self.added or self.removed)


class _Budget:
    """One wall-clock deadline shared by every command and file read of a single reading."""

    __slots__ = ("_deadline", "_clock")

    def __init__(self, seconds: float, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._deadline = self._clock() + max(0.0, seconds)

    def remaining(self) -> float:
        """Return seconds left in the budget, never below zero."""
        return max(0.0, self._deadline - self._clock())

    @property
    def expired(self) -> bool:
        """Return whether the budget is spent."""
        return self._clock() >= self._deadline


def _environment() -> dict[str, str]:
    """Return the environment for a git read: the workspace decides the repository, and no optional lock is taken."""
    environment = {key: value for key, value in os.environ.items() if key not in _REPOSITORY_VARIABLES}
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return environment


def _run_git(
    workspace: Path,
    arguments: tuple[str, ...],
    *,
    budget: _Budget,
    environment: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run one git command in ``workspace`` within ``budget``.

    Raises:
        GitStatusError: git is missing, cannot start, or the budget ran out.
    """
    remaining = budget.remaining()
    if remaining <= 0:
        raise GitStatusError(f"git {arguments[0]} ran out of time")
    try:
        return subprocess.run(
            ["git", "-C", str(workspace), *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
            env=dict(environment),
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise GitStatusError(f"git {arguments[0]} timed out") from error
    except OSError as error:
        raise GitStatusError(f"git could not be run: {error}") from error


def _current_branch(workspace: Path, *, budget: _Budget, environment: Mapping[str, str]) -> str:
    """Return the branch name, or the short commit hash on a detached head; empty outside a repository."""
    symbolic = _run_git(workspace, ("symbolic-ref", "--short", "-q", "HEAD"), budget=budget, environment=environment)
    if symbolic.returncode == 0:
        branch = symbolic.stdout.strip()
        if branch:
            return branch
    head = _run_git(workspace, ("rev-parse", "--short", "HEAD"), budget=budget, environment=environment)
    if head.returncode == 0:
        return head.stdout.strip()
    return ""


def parse_numstat(output: str) -> tuple[int, int]:
    """Return the ``(added, removed)`` totals of ``git diff --numstat`` output.

    Binary files are listed with ``-`` in both numeric columns and count as zero; paths are not needed.
    """
    added = 0
    removed = 0
    for line in output.splitlines():
        columns = line.split("\t")
        if len(columns) < 2:
            continue
        add, delete = columns[0].strip(), columns[1].strip()
        if add.isdigit() and delete.isdigit():
            added += int(add)
            removed += int(delete)
    return added, removed


def _remember_untracked(
    cache: _UntrackedReadings | None,
    key: _UntrackedKey,
    reading: tuple[int, int],
) -> None:
    """Store one completed untracked-file reading, clearing the bounded cache when full."""
    if cache is None:
        return
    if len(cache) >= _UNTRACKED_CACHE_LIMIT:
        cache.clear()
    cache[key] = reading


def _count_lines(
    path: Path,
    *,
    budget: _Budget,
    byte_limit: int,
    untracked_cache: _UntrackedReadings | None = None,
) -> tuple[int, int]:
    """Return ``(lines, bytes)`` for a regular text file, charging the bytes read against the byte cap.

    A path over ``byte_limit``, a link or an unreadable path counts as ``(0, 0)``; a binary counts as
    ``(0, bytes_read)`` so binaries still consume the cap. When ``untracked_cache`` is given, an
    unchanged ``(path, st_mtime_ns, st_size)`` reuses its completed reading without reopening the
    file, while ``bytes_read`` still counts against the caller's cap exactly as a fresh read would.

    Raises:
        GitStatusError: The reading's deadline expired while this file was being read.
    """
    used = 0
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > byte_limit:
            return 0, 0
        key = (path, info.st_mtime_ns, info.st_size)
        if untracked_cache is not None:
            cached = untracked_cache.get(key)
            if cached is not None:
                return cached
        lines = 0
        last = b""
        with path.open("rb") as stream:
            while chunk := stream.read(65536):
                used += len(chunk)
                if budget.expired:
                    raise GitStatusError("reading untracked files ran out of time")
                if b"\0" in chunk:
                    reading = (0, used)
                    _remember_untracked(untracked_cache, key, reading)
                    return reading
                lines += chunk.count(b"\n")
                last = chunk[-1:]
        if budget.expired:
            raise GitStatusError("reading untracked files ran out of time")
        reading = (lines + (1 if last and last != b"\n" else 0), used)
        _remember_untracked(untracked_cache, key, reading)
        return reading
    except OSError:
        return 0, used


def _untracked_added(
    workspace: Path,
    *,
    budget: _Budget,
    environment: Mapping[str, str],
    untracked_cache: _UntrackedReadings | None = None,
) -> int:
    """Return the lines of the workspace's untracked, non-ignored files, within the reading's bounds.

    Raises:
        GitStatusError: ``git ls-files`` failed or the reading's deadline expired during the scan.
    """
    listing = _run_git(
        workspace,
        ("ls-files", "--others", "--exclude-standard", "-z", "--", "."),
        budget=budget,
        environment=environment,
    )
    if listing.returncode != 0:
        raise GitStatusError(f"git ls-files failed: {listing.stderr.strip() or 'unknown error'}")
    names = [name for name in listing.stdout.split("\0") if name]
    added = 0
    bytes_left = MAX_UNTRACKED_BYTES
    for name in names[:MAX_UNTRACKED_FILES]:
        if budget.expired:
            raise GitStatusError("reading untracked files ran out of time")
        if bytes_left <= 0:
            break
        lines, used = _count_lines(
            workspace / name,
            budget=budget,
            byte_limit=bytes_left,
            untracked_cache=untracked_cache,
        )
        added += lines
        bytes_left -= used
    if budget.expired:
        raise GitStatusError("reading untracked files ran out of time")
    return added


def _line_changes(
    workspace: Path,
    *,
    budget: _Budget,
    environment: Mapping[str, str],
    untracked_cache: _UntrackedReadings | None = None,
) -> tuple[int, int]:
    """Return added and removed line totals for tracked changes in ``workspace`` plus untracked files."""
    common = ("--numstat", "--no-ext-diff", "--no-color")
    whole = _run_git(workspace, ("diff", "HEAD", *common, "--", "."), budget=budget, environment=environment)
    if whole.returncode == 0:
        added, removed = parse_numstat(whole.stdout)
    else:
        head = _run_git(workspace, ("rev-parse", "--verify", "--quiet", "HEAD"), budget=budget, environment=environment)
        if head.returncode == 0:
            raise GitStatusError(f"git diff HEAD failed: {whole.stderr.strip() or 'unknown error'}")
        # An unborn branch has no HEAD yet: staged files count against the empty tree, and unstaged changes add to them.
        added = 0
        removed = 0
        for arguments in (("diff", "--cached", *common, "--", "."), ("diff", *common, "--", ".")):
            result = _run_git(workspace, arguments, budget=budget, environment=environment)
            if result.returncode != 0:
                raise GitStatusError(f"git {arguments[0]} failed: {result.stderr.strip() or 'unknown error'}")
            part_added, part_removed = parse_numstat(result.stdout)
            added += part_added
            removed += part_removed
    return (
        added
        + _untracked_added(
            workspace,
            budget=budget,
            environment=environment,
            untracked_cache=untracked_cache,
        ),
        removed,
    )


def read_git_status(
    workspace: Path | str,
    *,
    timeout: float = GIT_TIMEOUT,
    show_diff: bool = True,
    clock: Callable[[], float] = monotonic,
    untracked_cache: _UntrackedReadings | None = None,
) -> GitStatus | None:
    """Return the branch and line changes at ``workspace``, or ``None`` outside a git checkout.

    Args:
        workspace: Directory the session works in; changes outside it are not counted.
        timeout: Wall-clock budget for the whole reading, shared by every command and file read.
        show_diff: When ``False`` only the branch is read and the line counts stay zero.
        clock: Monotonic clock for the budget; tests inject one.
        untracked_cache: Optional cache of ``(path, mtime_ns, size) -> (lines, bytes)`` for
            untracked files; ``None`` reads every file fresh.

    Raises:
        GitStatusError: git could not run or did not finish before ``timeout``.
    """
    root = Path(workspace)
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    environment = _environment()
    budget = _Budget(timeout, clock=clock)
    branch = _current_branch(root, budget=budget, environment=environment)
    if not branch:
        return None
    if not show_diff:
        return GitStatus(branch)
    added, removed = _line_changes(
        root,
        budget=budget,
        environment=environment,
        untracked_cache=untracked_cache,
    )
    return GitStatus(branch, added, removed)


class GitStatusCache:
    """One workspace reading, reused for at most ``refresh_seconds``.

    A segment builder runs on every paint, so git must not run on every paint. A turn ending or the terminal regaining
    focus calls :meth:`invalidate`, so changes the reader just made show on the next paint; the timeout covers changes
    made outside ZettCode while the screen is simply being redrawn. A refresh that cannot complete keeps the last
    reading for the same workspace instead of blanking the segment.
    """

    def __init__(
        self,
        *,
        refresh_seconds: float = REFRESH_SECONDS,
        timeout: float = GIT_TIMEOUT,
        show_diff: bool = True,
        clock: Callable[[], float] = monotonic,
        reader: Callable[[Path], GitStatus | None] | None = None,
    ) -> None:
        """Start empty; ``reader`` is the git call, replaceable in tests."""
        self._refresh_seconds = refresh_seconds
        self._timeout = timeout
        self._show_diff = show_diff
        self._clock = clock
        self._reader = reader if reader is not None else self._read
        self._lock = Lock()
        self._workspace: Path | None = None
        self._value: GitStatus | None = None
        self._checked: float | None = None
        self._generation = 0
        self._untracked_cache: _UntrackedReadings = {}
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_workspace: Path | None = None
        self._refresh_generation = 0

    def _read(self, workspace: Path) -> GitStatus | None:
        return read_git_status(
            workspace,
            timeout=self._timeout,
            show_diff=self._show_diff,
            untracked_cache=self._untracked_cache,
        )

    def _refresh_sync(self, workspace: Path, generation: int) -> tuple[bool, GitStatus | None]:
        """Run ``self._reader(workspace)`` and commit only if ``generation`` is still current."""
        local_untracked: _UntrackedReadings | None = None
        if self._reader == self._read:
            with self._lock:
                local_untracked = dict(self._untracked_cache)
        try:
            if local_untracked is not None:
                value = read_git_status(
                    workspace,
                    timeout=self._timeout,
                    show_diff=self._show_diff,
                    untracked_cache=local_untracked,
                )
            else:
                value = self._reader(workspace)
        except GitStatusError:
            with self._lock:
                if self._generation != generation:
                    return False, (self._value if self._workspace == workspace else None)
                self._checked = self._clock()
                if self._workspace == workspace:
                    return False, self._value
                prev = self._value
                self._workspace = workspace
                self._value = None
                return prev is not None, None
        checked = self._clock()
        with self._lock:
            if self._generation != generation:
                return False, value
            if local_untracked is not None:
                self._untracked_cache = local_untracked
            changed = self._workspace != workspace or self._value != value
            self._workspace = workspace
            self._value = value
            self._checked = checked
            return changed, value

    def get(
        self,
        workspace: Path,
        *,
        on_ready: Callable[[], None] | None = None,
    ) -> GitStatus | None:
        """Return the status for ``workspace``, refreshing asynchronously when an event loop is active.

        When ``on_ready`` is provided and an asyncio event loop is running, stale or cold reads never
        block the UI thread: the last known status for ``workspace`` (or ``None`` on cold start) is
        returned immediately while a single coalesced background thread refresh runs and invokes
        ``on_ready()`` once updated. When no event loop is running (or ``on_ready`` is omitted),
        reads synchronously.
        """
        stale_task: asyncio.Task[None] | None = None
        with self._lock:
            now = self._clock()
            fresh = (
                self._checked is not None
                and self._workspace == workspace
                and now - self._checked < self._refresh_seconds
            )
            if fresh:
                if (
                    self._refresh_task is not None
                    and not self._refresh_task.done()
                    and self._refresh_workspace != workspace
                ):
                    self._generation += 1
                    stale_task = self._refresh_task
                    self._refresh_task = None
                    self._refresh_workspace = None
                fresh_value = self._value
            else:
                cached = self._value if self._workspace == workspace else None
        if stale_task is not None:
            stale_task.cancel()
        if fresh:
            return fresh_value

        if on_ready is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._schedule_refresh(loop, workspace, on_ready)
                return cached

        with self._lock:
            self._generation += 1
            generation = self._generation
        _, value = self._refresh_sync(workspace, generation)
        return value

    def _schedule_refresh(
        self,
        loop: asyncio.AbstractEventLoop,
        workspace: Path,
        on_ready: Callable[[], None],
    ) -> None:
        with self._lock:
            if (
                self._refresh_task is not None
                and not self._refresh_task.done()
                and self._refresh_workspace == workspace
                and self._refresh_generation == self._generation
            ):
                return
            previous = self._refresh_task
            self._generation += 1
            generation = self._generation
            self._refresh_workspace = workspace
            self._refresh_generation = generation
        if previous is not None and not previous.done():
            previous.cancel()

        async def _run() -> None:
            current = asyncio.current_task()
            future: asyncio.Future[tuple[bool, GitStatus | None]] = loop.create_future()

            def _set_result(res: tuple[bool, GitStatus | None]) -> None:
                if not future.done():
                    future.set_result(res)

            def _set_error(err: BaseException) -> None:
                if not future.done():
                    future.set_exception(err)

            def _worker() -> None:
                try:
                    result = self._refresh_sync(workspace, generation)
                except BaseException as error:  # noqa: BLE001 - forward failure to the loop
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_set_error, error)
                    return
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result, result)

            # Daemon thread: an in-flight `git status` subprocess must never hold
            # `asyncio.run()`'s default executor open when the user exits the TUI.
            Thread(target=_worker, name="zettcode-git-status", daemon=True).start()
            try:
                changed, _ = await future
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - background refresh must never crash the loop
                return
            finally:
                with self._lock:
                    if self._refresh_task is current:
                        self._refresh_task = None
                        self._refresh_workspace = None
            with self._lock:
                still_current = self._generation == generation
            if changed and still_current:
                with contextlib.suppress(Exception):
                    on_ready()

        task = loop.create_task(_run())
        with self._lock:
            if self._generation == generation:
                self._refresh_task = task
            else:
                task.cancel()

    def close(self) -> None:
        """Cancel any pending background git refresh and discard any in-flight worker result."""
        with self._lock:
            self._generation += 1
            task = self._refresh_task
            self._refresh_task = None
            self._refresh_workspace = None
        if task is not None and not task.done():
            task.cancel()

    def invalidate(self) -> None:
        """Make the next :meth:`get` ask git again and discard any in-flight refresh."""
        with self._lock:
            self._checked = None
            self._generation += 1
            task = self._refresh_task
            self._refresh_task = None
            self._refresh_workspace = None
        if task is not None and not task.done():
            task.cancel()
