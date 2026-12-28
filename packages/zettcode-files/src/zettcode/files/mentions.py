"""The ``@`` provider for the files of the workspace."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable, Sequence
from heapq import nsmallest
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import TypeAlias

from zettcode.mention import Mention, MentionProvider

__all__ = ["LISTING_SECONDS", "MAX_CANDIDATES", "MAX_FILES", "SKIP_DIRECTORIES", "FileMentions"]

#: Directories ``@`` never offers files from: version control, the dependency
#: trees, and the caches. They are where a repository keeps things nobody wants
#: to reference in a message, and walking them is most of what a listing costs.
SKIP_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "site-packages",
        "dist",
        "build",
        "target",
    }
)

#: Files offered in one listing. A repository larger than this is listed up to
#: here rather than not at all, and the walk stops as soon as the cap is reached.
MAX_FILES = 4000

#: Candidates returned for one query. The menu shows a handful; the rest would be
#: scrolled past, and building them on every keystroke is the cost this bounds.
MAX_CANDIDATES = 40

#: How long a listing is reused. Long enough that typing a path walks the tree
#: once instead of once a keystroke, short enough that a file made in the
#: meantime shows up in the menu.
LISTING_SECONDS = 15.0

#: One listed file: its path, the path lowercased, and its name lowercased. Built
#: once per walk, because the menu is filtered again on every keystroke and a
#: listing of thousands would otherwise be lowercased and split every time.
ListedFile: TypeAlias = tuple[str, str, str]


class FileMentions(MentionProvider):
    """Files in the workspace, so a draft can point at one by path.

    The listing is not the completeness of ``ls``: it is what a reader is likely to
    type after an ``@``, so the version control and dependency directories are
    skipped and there is a cap. What a token expands to is a sentence naming the
    path, not the file's contents: the model has ``read_file``, and inlining a
    file nobody needs would spend context on it.
    """

    kind = "file"

    def __init__(self, workspace: Path, *, clock: Callable[[], float] = monotonic) -> None:
        """List ``workspace`` when something first asks, and remember it for a while.

        Args:
            workspace: Directory to walk; the paths offered are relative to it.
            clock: Time source, injectable so a test can age the listing.
        """
        self.workspace = workspace
        self._clock = clock
        self._files: tuple[ListedFile, ...] = ()
        self._listed_at: float | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._on_ready: Callable[[], None] | None = None

    def _scan(self) -> tuple[ListedFile, ...]:
        """Walk ``workspace`` up to :data:`MAX_FILES`, skipping ignored directories."""
        found: list[ListedFile] = []
        root_str = os.fspath(self.workspace)
        for root, directories, names in os.walk(root_str):
            directories[:] = sorted(
                name for name in directories if name not in SKIP_DIRECTORIES and not name.startswith(".")
            )
            rel = os.path.relpath(root, root_str)
            prefix = "" if rel == "." else f"{rel.replace(os.sep, '/')}/"
            for name in sorted(names):
                path = f"{prefix}{name}"
                found.append((path, path.lower(), name.lower()))
                if len(found) >= MAX_FILES:
                    break
            if len(found) >= MAX_FILES:
                break
        return tuple(found)

    def warm(self, *, on_ready: Callable[[], None] | None = None) -> None:
        """Pre-warm or refresh the file listing in a background thread when an event loop is running."""
        if on_ready is not None:
            self._on_ready = on_ready
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _run() -> None:
            future: asyncio.Future[tuple[ListedFile, ...]] = loop.create_future()

            def _set_result(res: tuple[ListedFile, ...]) -> None:
                if not future.done():
                    future.set_result(res)

            def _set_error(err: BaseException) -> None:
                if not future.done():
                    future.set_exception(err)

            def _worker() -> None:
                try:
                    scanned = self._scan()
                except BaseException as error:  # noqa: BLE001
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_set_error, error)
                    return
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result, scanned)

            # Daemon thread so an in-flight workspace walk never stalls process exit.
            Thread(target=_worker, name="zettcode-file-mentions", daemon=True).start()
            try:
                files = await future
            except Exception:  # noqa: BLE001 - background refresh must never leave an unretrieved exception
                return
            finally:
                self._refresh_task = None
            self._files = files
            self._listed_at = self._clock()
            callback = self._on_ready
            if callback is not None:
                callback()

        self._refresh_task = loop.create_task(_run())

    def _listing(self) -> tuple[ListedFile, ...]:
        """Return the workspace's files, refreshing asynchronously once warmed on a running loop.

        Synchronous callers (tests, CLI scripts) and un-warmed first calls walk
        immediately so every result is available right away. Once :meth:`warm` has been
        called (or after a first listing on a running loop), subsequent TTL refreshes
        serve the last cached snapshot immediately (0 ms) and refresh on a worker thread
        so typing ``@`` never stalls the frame loop.
        """
        now = self._clock()
        if self._listed_at is not None and now - self._listed_at < LISTING_SECONDS:
            return self._files
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._files = self._scan()
            self._listed_at = now
            return self._files
        if self._refresh_task is not None and not self._refresh_task.done():
            return self._files
        if self._listed_at is not None:
            self.warm()
            return self._files
        self._files = self._scan()
        self._listed_at = now
        return self._files

    def candidates(self, query: str) -> Sequence[Mention]:
        """Offer the files whose path matches ``query``, the likeliest ones first.

        A path that starts with what was typed, or whose file name does, comes
        before one that merely contains it: ``@cli`` should offer
        ``cli.py`` before ``src/zettcode/tui/render/cli_helper.py``.
        """
        lowered = query.lower()
        ranked: list[tuple[int, int, str]] = []
        for path, path_lower, name_lower in self._listing():
            if path_lower.startswith(lowered) or name_lower.startswith(lowered):
                rank = 0
            elif lowered in path_lower:
                rank = 1
            else:
                continue
            ranked.append((rank, len(path), path))
        # Only the rows that will be shown are ordered: a one-letter query can match a
        # listing of thousands in hundreds of places, and sorting all of those is work
        # the menu never shows.
        return tuple(
            Mention(token=f"@{path}", kind=self.kind, name=path, description=described)
            for _, _, path in nsmallest(MAX_CANDIDATES, ranked)
            if (described := self._describe(path)) is not None
        )

    def _describe(self, path: str) -> str | None:
        """Return the menu's one line for a file: how big it is, or ``None`` if it is gone.

        Asking the file also drops one that was deleted since the listing, which is
        the one way a cached listing goes wrong while it is being typed into.
        """
        try:
            size = (self.workspace / path).stat().st_size
        except OSError:
            return None
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} kB"
        return f"{size / (1024 * 1024):.1f} MB"

    def expand(self, name: str) -> str | None:
        """Name the path for the model, which reads it with a tool if it matters.

        A directory is named as one, because the tool to reach for is not
        ``read_file`` and saying so is cheaper than the model finding out.
        """
        target = self.workspace / name
        if target.is_dir():
            return (
                f'The reader pointed at the directory "{name}" in the workspace; '
                "list or search it with the file tools when it matters."
            )
        if not target.is_file():
            return None
        return (
            f'The reader pointed at the file "{name}" in the workspace; '
            "read it before answering when its contents matter."
        )
