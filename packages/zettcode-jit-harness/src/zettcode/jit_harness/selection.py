"""Session-to-harness activation, workspace/global defaults, and cross-process write-lock coordination.

Each session loads at most one harness at a time (either a workspace harness under
``<harness_dir>/<workspace-hash>/<name>/`` or a global library harness under ``<harness_dir>/library/<name>/``),
or none when unloaded. Resolution order for a session is:

1. Explicit unload (``unloaded=True``) -> ``None`` (no harness loaded).
2. Explicit session selection -> that harness.
3. Workspace default (``.default`` under the workspace harness root).
4. Global default (``[harness] use`` in config).
5. ``None`` (no harness loaded until the user creates or selects one).

When a session activates a workspace harness in writable mode, :class:`HarnessChoices` attempts to acquire its
cross-process lock under ``<workspace-root>/.locks/<name>.lock``. If another live process or session already holds
the lock, the session still loads the harness in read-only shared mode so tools remain callable without conflicts.
"""

from __future__ import annotations

import json
import os
import stat
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zettcode.engine.harness_workspace import (
    HarnessLockInfo,
    acquire_lock,
    holds_lock,
    inspect_lock,
    release_lock,
)

#: Service name under which the plugin provides the choices.
HARNESS_CHOICES = "harness-choices"

#: What a listener is told when a default changed: every session without an explicit selection is affected.
ALL_SESSIONS = "*"


@dataclass(frozen=True, slots=True)
class HarnessChoice:
    """One harness a session works in: display label, directory, scope, name, and read-only flag."""

    label: str
    directory: Path
    scope: str = "workspace"
    name: str = ""
    read_only: bool = False

    @property
    def display_name(self) -> str:
        """Return the short name of the harness."""
        if self.name:
            return self.name
        if self.label.startswith("library/"):
            return self.label.removeprefix("library/")
        return self.directory.name


class HarnessChoices:
    """Map each session to its single active harness (or unloaded) and coordinate write locks."""

    def __init__(self, store: Path | None = None, *, legacy_store: Path | None = None) -> None:
        """Keep active selections in memory and persist per-session state under ``store`` when given.

        Args:
            store: Directory storing one JSON record per session.
            legacy_store: Optional previous ``.borrowed`` store read as fallback when ``store`` has no record.
        """
        self._store = store
        self._legacy_store = legacy_store
        self._store_error: str | None = None
        self._recalled: set[str] = set()
        self._choices: dict[str, HarnessChoice] = {}
        self._unloaded: set[str] = set()
        self._workspace_default: HarnessChoice | None = None
        self._default: HarnessChoice | None = None
        self._locks: dict[str, Path] = {}
        self._listeners: list[Callable[[str], None] | weakref.WeakMethod[Any]] = []

    @property
    def default(self) -> HarnessChoice | None:
        """Return the global default harness (``[harness] use``), or ``None``."""
        return self._default

    @property
    def workspace_default(self) -> HarnessChoice | None:
        """Return the workspace default harness, or ``None``."""
        return self._workspace_default

    def single_explicit_choice(self) -> HarnessChoice | None:
        """Return the active explicit session choice when there is an unambiguous one in this process."""
        active = [choice for sid, choice in self._choices.items() if sid not in self._unloaded]
        if len(active) == 1:
            return active[0]
        return None

    def is_unloaded(self, session_id: str) -> bool:
        """Return whether ``session_id`` explicitly unloaded its harness."""
        self._recall(session_id)
        return session_id in self._unloaded

    def target(self, session_id: str) -> HarnessChoice | None:
        """Return the harness explicitly selected by ``session_id``, or ``None``."""
        return self._borrowed(session_id)

    def effective(self, session_id: str) -> HarnessChoice | None:
        """Return the active harness for ``session_id``: explicit -> workspace default -> global default -> None."""
        self._recall(session_id)
        if session_id in self._unloaded:
            return None
        explicit = self._choices.get(session_id)
        if explicit is not None:
            return explicit
        if self._workspace_default is not None:
            return self._workspace_default
        return self._default

    def _file_in(self, base: Path | None, session_id: str) -> Path | None:
        if base is None or session_id == ALL_SESSIONS or not session_id:
            return None
        from zett_agent.jit_harness.repo import session_directory_name

        return base / f"{session_directory_name(session_id)}.json"

    def _file(self, session_id: str) -> Path | None:
        return self._file_in(self._store, session_id)

    def _inside(self, directory: Path) -> bool:
        """Whether a folder is strictly under the harness root directory."""
        if self._store is None or not directory.is_absolute():
            return False
        root = self._store.parent
        try:
            resolved = directory.resolve()
            return resolved != root.resolve() and resolved.is_relative_to(root.resolve())
        except (OSError, RuntimeError, ValueError):
            return False

    def _verdict(self, choice: HarnessChoice | None) -> str:
        """Judge a stored choice: ``ok``, ``bad`` (delete the record), or ``unknown``."""
        if choice is None or not self._inside(choice.directory):
            return "bad"
        try:
            return "ok" if stat.S_ISDIR(os.stat(choice.directory).st_mode) else "bad"
        except (FileNotFoundError, NotADirectoryError):
            return "bad"
        except OSError:
            return "unknown"

    def _recall(self, session_id: str) -> None:
        """Load persisted selection/unload state for ``session_id`` once."""
        if session_id in self._recalled:
            return
        self._recalled.add(session_id)
        if session_id in self._choices or session_id in self._unloaded:
            return
        path = self._file(session_id)
        source_path = path if (path is not None and path.is_file()) else self._file_in(self._legacy_store, session_id)
        if source_path is None or not source_path.is_file():
            return
        try:
            data = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            if source_path == path:
                self._remember(session_id, None)
            return
        if isinstance(data, dict) and data.get("unloaded") is True:
            self._unloaded.add(session_id)
            return
        try:
            label = str(data["label"])
            directory = Path(str(data["directory"]))
            scope = str(data.get("scope") or ("library" if label.startswith("library/") else "workspace"))
            name = str(data.get("name") or directory.name)
            read_only = bool(data.get("read_only", scope == "library"))
            choice: HarnessChoice | None = HarnessChoice(
                label=label, directory=directory, scope=scope, name=name, read_only=read_only
            )
        except (KeyError, TypeError, ValueError):
            choice = None
        verdict = self._verdict(choice)
        if verdict == "ok" and choice is not None:
            self._choices[session_id] = choice
        elif verdict == "bad" and source_path == path:
            self._remember(session_id, None)

    def _borrowed(self, session_id: str) -> HarnessChoice | None:
        self._recall(session_id)
        return self._choices.get(session_id)

    @property
    def store_error(self) -> str | None:
        """Why the last selection could not be written down, or ``None``."""
        return self._store_error

    def _remember(self, session_id: str, choice: HarnessChoice | None, *, unloaded: bool = False) -> None:
        from zettcode.config_edit import write_text_atomically

        path = self._file(session_id)
        if path is None:
            return
        self._store_error = None
        try:
            if unloaded:
                path.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomically(path, json.dumps({"unloaded": True}))
            elif choice is None:
                path.unlink(missing_ok=True)
            elif not self._inside(choice.directory):
                path.unlink(missing_ok=True)
                self._store_error = "that folder is not one a session can use"
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "label": choice.label,
                    "directory": str(choice.directory),
                    "scope": choice.scope,
                    "name": choice.name or choice.directory.name,
                    "read_only": choice.read_only,
                }
                write_text_atomically(path, json.dumps(payload))
        except OSError as exc:
            self._store_error = str(exc)

    def directory(self, session_id: str) -> Path | None:
        """Return the directory this session works in, or ``None`` when unloaded."""
        choice = self.effective(session_id)
        return None if choice is None else choice.directory

    def _release_lock_for(self, session_id: str) -> None:
        held = self._locks.pop(session_id, None)
        if held is not None:
            release_lock(held, session_id)

    def _reconcile_locks(self) -> None:
        """Release any held write locks whose session no longer resolves to that writable directory."""
        for session_id, held_dir in list(self._locks.items()):
            choice = self.effective(session_id)
            if choice is None or choice.scope != "workspace" or choice.read_only or choice.directory != held_dir:
                self._release_lock_for(session_id)

    def ensure_lock(self, session_id: str) -> bool:
        """Attempt to hold the write lock for ``session_id``'s effective workspace harness."""
        if not session_id:
            return False
        choice = self.effective(session_id)
        if choice is None or choice.scope != "workspace" or choice.read_only:
            self._release_lock_for(session_id)
            return False
        previous = self._locks.get(session_id)
        if previous is not None and previous != choice.directory:
            release_lock(previous, session_id)
            self._locks.pop(session_id, None)
        if holds_lock(choice.directory, session_id):
            self._locks[session_id] = choice.directory
            return True
        if acquire_lock(choice.directory, session_id) is not None:
            self._locks[session_id] = choice.directory
            return True
        return False

    def is_writable(self, session_id: str) -> bool:
        """Return whether ``session_id`` currently holds the write lock for its active harness."""
        if not session_id:
            return False
        choice = self.effective(session_id)
        if choice is None or choice.scope != "workspace" or choice.read_only:
            return False
        return holds_lock(choice.directory, session_id)

    def lock_owner(self, session_id: str) -> HarnessLockInfo | None:
        """Return the write-lock owner of ``session_id``'s active harness, or ``None``."""
        choice = self.effective(session_id)
        if choice is None:
            return None
        return inspect_lock(choice.directory, prune_stale=True)

    def release_session_lock(self, session_id: str) -> None:
        """Release any write lock held by ``session_id``."""
        self._release_lock_for(session_id)

    def release_all_locks(self) -> None:
        """Release all write locks acquired through this instance."""
        for session_id in list(self._locks):
            self._release_lock_for(session_id)

    def select(
        self,
        session_id: str,
        label: str,
        directory: Path,
        *,
        scope: str | None = None,
        name: str = "",
        read_only: bool = False,
    ) -> bool:
        """Activate a harness for ``session_id`` (replacing any previous one); return whether the folder changed."""
        resolved_scope = scope or ("library" if label.startswith("library/") else "workspace")
        resolved_name = name or (label.removeprefix("library/") if resolved_scope == "library" else directory.name)
        effective_ro = read_only or resolved_scope == "library"
        new_choice = HarnessChoice(
            label=label,
            directory=directory,
            scope=resolved_scope,
            name=resolved_name,
            read_only=effective_ro,
        )
        was_unloaded = session_id in self._unloaded
        current = self.effective(session_id)
        if not was_unloaded and current is not None and current.directory == directory:
            borrowed = self._borrowed(session_id)
            if borrowed is None:
                if not effective_ro and resolved_scope == "workspace":
                    self._choices[session_id] = new_choice
                    self._remember(session_id, new_choice)
                    self.ensure_lock(session_id)
                return False
            if borrowed != new_choice:
                mode_changed = borrowed.read_only != new_choice.read_only
                self._choices[session_id] = new_choice
                self._remember(session_id, new_choice)
                if effective_ro or resolved_scope != "workspace":
                    self._release_lock_for(session_id)
                else:
                    self.ensure_lock(session_id)
                if mode_changed:
                    self._changed(session_id)
            return False

        self._release_lock_for(session_id)
        self._unloaded.discard(session_id)
        self._choices[session_id] = new_choice
        self._remember(session_id, new_choice)
        if not effective_ro and resolved_scope == "workspace":
            self.ensure_lock(session_id)
        self._changed(session_id)
        return True

    def unload(self, session_id: str) -> bool:
        """Explicitly unload ``session_id``'s harness (even if a default is configured)."""
        self._recall(session_id)
        had_effective = self.effective(session_id) is not None
        already_unloaded = session_id in self._unloaded
        self._release_lock_for(session_id)
        self._choices.pop(session_id, None)
        self._unloaded.add(session_id)
        self._remember(session_id, None, unloaded=True)
        if had_effective or not already_unloaded:
            self._changed(session_id)
            return had_effective
        return False

    def clear(self, session_id: str) -> bool:
        """Drop ``session_id``'s explicit selection or unload flag so it falls back to defaults (or none)."""
        self._recall(session_id)
        had_choice = self._choices.pop(session_id, None) is not None
        had_unload = session_id in self._unloaded
        self._unloaded.discard(session_id)
        self._release_lock_for(session_id)
        if not had_choice and not had_unload:
            return False
        self._remember(session_id, None)
        self._changed(session_id)
        return True

    def on_directory_renamed(self, old_dir: Path, new_dir: Path, new_name: str) -> None:
        """Update all in-process selections, locks, and workspace default referencing ``old_dir``."""
        affected: list[str] = []
        for sid, choice in list(self._choices.items()):
            if choice.directory == old_dir:
                updated = HarnessChoice(
                    label=new_name,
                    directory=new_dir,
                    scope=choice.scope,
                    name=new_name,
                    read_only=choice.read_only,
                )
                self._choices[sid] = updated
                self._remember(sid, updated)
                affected.append(sid)
        for sid, locked_dir in list(self._locks.items()):
            if locked_dir == old_dir:
                self._locks[sid] = new_dir
        if self._workspace_default is not None and self._workspace_default.directory == old_dir:
            self._workspace_default = HarnessChoice(
                label=new_name,
                directory=new_dir,
                scope=self._workspace_default.scope,
                name=new_name,
                read_only=self._workspace_default.read_only,
            )
            self._changed(ALL_SESSIONS)
        for sid in affected:
            self._changed(sid)

    def on_directory_deleted(self, directory: Path) -> None:
        """Clear all in-process explicit selections, locks, and workspace default referencing ``directory``."""
        affected: list[str] = []
        for sid, choice in list(self._choices.items()):
            if choice.directory == directory:
                self._choices.pop(sid, None)
                self._remember(sid, None)
                self._release_lock_for(sid)
                affected.append(sid)
        for sid, locked_dir in list(self._locks.items()):
            if locked_dir == directory:
                self._release_lock_for(sid)
        if self._workspace_default is not None and self._workspace_default.directory == directory:
            self._workspace_default = None
            self._reconcile_locks()
            self._changed(ALL_SESSIONS)
        for sid in affected:
            self._changed(sid)

    def set_workspace_default(
        self,
        label: str,
        directory: Path,
        *,
        scope: str = "workspace",
        name: str = "",
        read_only: bool | None = None,
    ) -> bool:
        """Set the workspace-level default harness; return whether it changed."""
        effective_ro = (scope == "library") if read_only is None else read_only
        chosen = HarnessChoice(
            label=label,
            directory=directory,
            scope=scope,
            name=name or directory.name,
            read_only=effective_ro,
        )
        if self._workspace_default == chosen:
            return False
        self._workspace_default = chosen
        self._reconcile_locks()
        self._changed(ALL_SESSIONS)
        return True

    def clear_workspace_default(self) -> bool:
        """Clear the workspace-level default harness; return whether one was set."""
        if self._workspace_default is None:
            return False
        self._workspace_default = None
        self._reconcile_locks()
        self._changed(ALL_SESSIONS)
        return True

    def use(self, label: str, directory: Path) -> bool:
        """Make a library harness the global default; return whether that changed anything."""
        chosen = HarnessChoice(
            label=label,
            directory=directory,
            scope="library",
            name=label.removeprefix("library/"),
            read_only=True,
        )
        if self._default == chosen:
            return False
        self._default = chosen
        self._reconcile_locks()
        self._changed(ALL_SESSIONS)
        return True

    def unuse(self) -> bool:
        """Clear the global default harness; return whether there was one."""
        if self._default is None:
            return False
        self._default = None
        self._reconcile_locks()
        self._changed(ALL_SESSIONS)
        return True

    def add_listener(self, listener: Callable[[str], None]) -> None:
        """Call ``listener`` after a choice changes (bound methods are stored weakly to prevent leaks)."""
        if getattr(listener, "__self__", None) is not None and hasattr(listener, "__func__"):
            self._listeners.append(weakref.WeakMethod(listener))
        else:
            self._listeners.append(listener)

    def _changed(self, session_id: str) -> None:
        alive: list[Callable[[str], None] | weakref.WeakMethod[Any]] = []
        callbacks: list[Callable[[str], None]] = []
        for entry in self._listeners:
            if isinstance(entry, weakref.WeakMethod):
                cb = entry()
                if cb is not None:
                    alive.append(entry)
                    callbacks.append(cb)
            else:
                alive.append(entry)
                callbacks.append(entry)
        self._listeners = alive
        for cb in callbacks:
            cb(session_id)
