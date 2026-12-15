"""Shared ``/harness`` command actions (workspace + library), used by both TUI and plain front ends."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.engine.harness_library import (
    LibraryError,
    keep,
    library_root,
    valid_name,
    write_use,
)
from zettcode.engine.harness_library import fork as fork_library_entry
from zettcode.engine.harness_library import (
    get as get_library,
)
from zettcode.engine.harness_workspace import (
    WorkspaceHarnessError,
    clear_workspace_default,
    create_workspace_harness,
    delete_workspace_harness,
    fork_to_workspace,
    get_workspace_harness,
    inspect_lock,
    next_workspace_harness_name,
    read_workspace_default,
    rename_workspace_harness,
    write_workspace_default,
)

from .brief import CACHE_MISS, NOT_MOUNTED

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.config import ZettCodeConfig

    from .selection import HarnessChoices


def _cost(harness_on: bool) -> str:
    return CACHE_MISS if harness_on else NOT_MOUNTED


def _lock_note(choices: HarnessChoices, session_id: str, directory: Path) -> str:
    if choices.is_writable(session_id):
        return " Write lock acquired."
    owner = inspect_lock(directory, prune_stale=True)
    if owner is not None and not owner.is_owner(session_id):
        return f" Loaded in **read-only shared mode** (write lock held by {owner.describe()})."
    return " Loaded in **read-only shared mode**."


def new_harness(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    session_id: str,
    rest: str,
    *,
    harness_on: bool,
) -> str:
    """Create a new workspace harness and switch ``session_id`` to it."""
    if choices is None:
        return "Workspace harnesses are unavailable in this window."
    parts = rest.strip().split(None, 1)
    if not parts:
        return "Name it: `/harness new <name> [description]` creates a workspace harness and loads it."
    name = parts[0]
    description = parts[1].strip() if len(parts) > 1 else ""
    try:
        entry = create_workspace_harness(config, name, description=description, created_by=session_id)
    except (WorkspaceHarnessError, OSError) as error:
        return f"Nothing was created: {error}"
    choices.select(session_id, entry.name, entry.path, scope="workspace", name=entry.name)
    note = _lock_note(choices, session_id, entry.path)
    return f"Created workspace harness `{entry.name}` and switched this session to it.{note} {_cost(harness_on)}"


def prepare_for_gen(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    session_id: str,
    requested_name: str | None,
) -> tuple[str | None, str | None]:
    """Ensure ``session_id`` has a writable workspace harness before ``/harness gen``.

    Returns ``(harness_name, error_message)``. When ``error_message`` is not ``None``, generation must not start.
    """
    if choices is None:
        return None, None
    if requested_name is not None:
        if not requested_name:
            return None, "Name it: `/harness gen --name <name> [description]`."
        try:
            entry = get_workspace_harness(config, requested_name)
        except WorkspaceHarnessError:
            try:
                entry = create_workspace_harness(config, requested_name, created_by=session_id)
            except (WorkspaceHarnessError, OSError) as error:
                return None, f"Nothing was created: {error}"
        else:
            existing_owner = inspect_lock(entry.path, prune_stale=True)
            if existing_owner is not None and not existing_owner.is_owner(session_id):
                return None, (
                    f"Cannot generate into `{entry.name}`: write lock is held by {existing_owner.describe()}. "
                    "Choose another name with `/harness gen --name <new-name> ...`."
                )
        choices.select(session_id, entry.name, entry.path, scope="workspace", name=entry.name)
        if not choices.ensure_lock(session_id):
            owner = inspect_lock(entry.path, prune_stale=True)
            who = owner.describe() if owner is not None else "another session"
            return None, (
                f"Cannot generate into `{entry.name}`: write lock is held by {who}. "
                "Choose another name with `/harness gen --name <new-name> ...`."
            )
        return entry.name, None

    effective = choices.effective(session_id)
    if effective is None:
        auto_name = next_workspace_harness_name(config, "default")
        try:
            entry = create_workspace_harness(config, auto_name, created_by=session_id)
        except (WorkspaceHarnessError, OSError) as error:
            return None, f"Could not create a workspace harness: {error}"
        choices.select(session_id, entry.name, entry.path, scope="workspace", name=entry.name)
        if not choices.ensure_lock(session_id):
            return None, f"Created `{entry.name}`, but could not acquire its write lock."
        return entry.name, None

    if effective.scope == "library":
        return None, (
            f"This session is currently using read-only library harness `{effective.display_name}`. "
            "Run `/harness new <name>` or `/harness gen --name <name> ...` to build in a workspace harness."
        )
    if not choices.ensure_lock(session_id):
        owner = inspect_lock(effective.directory, prune_stale=True)
        who = owner.describe() if owner is not None else "another session"
        return None, (
            f"Active workspace harness `{effective.display_name}` is read-only (write lock held by {who}). "
            "Run `/harness new <name>` or `/harness gen --name <name> ...` to create a writable harness."
        )
    return effective.display_name, None


def use(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    rest: str,
    *,
    harness_on: bool,
    session_id: str = "",
) -> str:
    """Switch the current session to a workspace or library harness, or manage global default when no session."""
    word = rest.strip()
    if choices is None:
        return "Choosing a harness is unavailable in this window."
    if not word:
        active = choices.effective(session_id) if session_id else choices.default
        if active is None:
            return (
                "No harness is currently loaded for this session. Use `/harness use <name>` or `/harness new <name>`."
            )
        scope_text = "library harness" if active.scope == "library" else "workspace harness"
        mode = "writable" if (session_id and choices.is_writable(session_id)) else "read-only shared"
        return f"Current session uses {scope_text} `{active.display_name}` ({mode})."

    if word == "--none":
        if session_id:
            changed = choices.unload(session_id)
            return f"Unloaded the harness for this session. {_cost(harness_on and changed)}"
        try:
            written = write_use("")
            had_default = choices.unuse()
        except (LibraryError, OSError, ValueError) as error:
            return f"Nothing was changed: {error}"
        return (
            f"Cleared global default harness. {_cost(harness_on and had_default)}\n\n"
            f"Written to `{written}`; other windows and the editor change at their next start "
            "(unless a server was started with `--config` naming another file)."
        )

    # Explicit library/<name>
    if word.startswith("library/"):
        lib_name = word.removeprefix("library/")
        try:
            entry = get_library(config, valid_name(lib_name))
        except (LibraryError, OSError, ValueError) as error:
            return f"Nothing was changed: {error}"
        if session_id:
            changed = choices.select(
                session_id,
                f"library/{entry.name}",
                entry.path,
                scope="library",
                name=entry.name,
                read_only=True,
            )
            head = (
                f"Switched this session to library harness `{entry.name}` (read-only shared). {_cost(harness_on)}"
                if changed
                else f"This session already uses library harness `{entry.name}`."
            )
            return head
        try:
            written = write_use(entry.name)
            changed = choices.use(f"library/{entry.name}", entry.path)
        except (LibraryError, OSError, ValueError) as error:
            return f"Nothing was changed: {error}"
        return f"Global default set to library harness `{entry.name}` (`{written}`). {_cost(harness_on and changed)}"

    # Prefer workspace harness first when a session is active.
    if session_id:
        try:
            ws_entry = get_workspace_harness(config, word)
        except WorkspaceHarnessError:
            ws_entry = None
        if ws_entry is not None:
            changed = choices.select(session_id, ws_entry.name, ws_entry.path, scope="workspace", name=ws_entry.name)
            note = _lock_note(choices, session_id, ws_entry.path)
            if changed:
                return f"Switched this session to workspace harness `{ws_entry.name}`.{note} {_cost(harness_on)}"
            return f"This session already uses workspace harness `{ws_entry.name}`.{note}"

    # Fallback: library harness by name.
    try:
        name = valid_name(word)
        entry = get_library(config, name)
    except (LibraryError, OSError, ValueError) as error:
        return f"Nothing was changed: {error}"

    if session_id:
        changed = choices.select(
            session_id,
            f"library/{entry.name}",
            entry.path,
            scope="library",
            name=entry.name,
            read_only=True,
        )
        if changed:
            return f"Switched this session to library harness `{entry.name}` (read-only shared). {_cost(harness_on)}"
        return f"This session already uses library harness `{entry.name}`."

    try:
        written = write_use(entry.name)
        changed = choices.use(f"library/{entry.name}", entry.path)
    except (LibraryError, OSError, ValueError) as error:
        return f"Nothing was changed: {error}"
    return (
        f"Global default set to library harness `{entry.name}`. {_cost(harness_on and changed)}\n\n"
        f"Written to `{written}`."
    )


def default_harness(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    rest: str,
    *,
    harness_on: bool,
) -> str:
    """View, set, or clear this workspace's default harness."""
    if choices is None:
        return "Workspace harness defaults are unavailable in this window."
    word = rest.strip()
    if not word:
        current = read_workspace_default(config)
        if current is None:
            return (
                "No workspace default harness is set. "
                "Use `/harness default <name>` (or `library/<name>`) to set one for new sessions in this workspace."
            )
        prefix = "library/" if current.scope == "library" else ""
        return f"Workspace default harness is `{prefix}{current.name}`."
    if word == "--none":
        clear_workspace_default(config)
        changed = choices.clear_workspace_default()
        return f"Cleared this workspace's default harness. {_cost(harness_on and changed)}"

    if word.startswith("library/"):
        lib_name = word.removeprefix("library/")
        try:
            entry = get_library(config, valid_name(lib_name))
        except (LibraryError, OSError, ValueError) as error:
            return f"Nothing was changed: {error}"
        write_workspace_default(config, "library", entry.name)
        changed = choices.set_workspace_default(f"library/{entry.name}", entry.path, scope="library", name=entry.name)
        return f"Workspace default harness set to library harness `{entry.name}`. {_cost(harness_on and changed)}"

    try:
        ws_entry = get_workspace_harness(config, word)
    except WorkspaceHarnessError:
        ws_entry = None
    if ws_entry is not None:
        write_workspace_default(config, "workspace", ws_entry.name)
        changed = choices.set_workspace_default(ws_entry.name, ws_entry.path, scope="workspace", name=ws_entry.name)
        return f"Workspace default harness set to `{ws_entry.name}`. {_cost(harness_on and changed)}"

    try:
        entry = get_library(config, valid_name(word))
    except (LibraryError, OSError, ValueError) as error:
        return f"Nothing was changed: {error}"
    write_workspace_default(config, "library", entry.name)
    changed = choices.set_workspace_default(f"library/{entry.name}", entry.path, scope="library", name=entry.name)
    return f"Workspace default harness set to library harness `{entry.name}`. {_cost(harness_on and changed)}"


def unload_harness(
    choices: HarnessChoices | None,
    session_id: str,
    *,
    harness_on: bool,
) -> str:
    """Unload the active harness for ``session_id`` and release its write lock."""
    if choices is None:
        return "Harness selection is unavailable in this window."
    active = choices.effective(session_id)
    changed = choices.unload(session_id)
    if active is None and not changed:
        return "No harness is currently loaded for this session."
    label = active.display_name if active is not None else "active harness"
    cost = f"\n\n{CACHE_MISS}" if (harness_on and changed) else ""
    return f"Unloaded `{label}` for this session and released its write lock. Nothing on disk was deleted.{cost}"


def rename_harness(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    session_id: str,
    rest: str,
) -> str:
    """Rename a workspace harness (guarded by its write lock)."""
    words = rest.split()
    if len(words) != 2:
        return "Usage: `/harness rename <old-name> <new-name>`."
    old_name, new_name = words
    try:
        old_entry = get_workspace_harness(config, old_name)
        renamed = rename_workspace_harness(config, old_name, new_name, session_id=session_id)
    except (WorkspaceHarnessError, OSError) as error:
        return f"Nothing was renamed: {error}"
    if choices is not None:
        choices.on_directory_renamed(old_entry.path, renamed.path, renamed.name)
    return f"Renamed workspace harness `{old_name}` to `{renamed.name}`."


def delete_harness(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    session_id: str,
    rest: str,
) -> str:
    """Delete a workspace harness (guarded by its write lock)."""
    name = rest.strip()
    if not name:
        return "Usage: `/harness delete <name>`."
    try:
        entry = get_workspace_harness(config, name)
        delete_workspace_harness(config, name, session_id=session_id)
    except (WorkspaceHarnessError, OSError) as error:
        return f"Nothing was deleted: {error}"
    if choices is not None:
        choices.on_directory_deleted(entry.path)
    return f"Deleted workspace harness `{name}`."


def save(config: ZettCodeConfig, choices: HarnessChoices | None, session_id: str, rest: str) -> str:
    """Save the active workspace harness into the global library under a name."""
    name = rest.strip()
    if not name:
        return "Name it: `/harness save <name>` keeps the active workspace harness in the global library."
    effective = choices.effective(session_id) if choices is not None else None
    if effective is None:
        return "No harness is currently loaded for this session. Load one with `/harness use <name>` first."
    if Path(effective.directory).parent == library_root(config) or effective.scope == "library":
        return (
            f"This session already uses library harness `{effective.display_name}`: "
            f"`/harness fork {effective.display_name} {name}` makes a workspace copy to edit."
        )
    origin = f"workspace harness {effective.display_name} (session {session_id})"
    try:
        entry = keep(config, effective.directory, name, origin=origin)
    except (LibraryError, OSError) as error:
        return f"Nothing was kept: {error}"
    return (
        f"Saved `{effective.display_name}` to global library as `{entry.name}` ({', '.join(entry.repositories)}). "
        f"`/harness use library/{entry.name}` loads it anywhere."
    )


def fork(
    config: ZettCodeConfig,
    choices: HarnessChoices | None,
    session_id: str,
    rest: str,
) -> str:
    """Copy a workspace or library harness into a new workspace harness (or library harness if ``--library``)."""
    words = rest.split()
    if len(words) == 3 and words[0] == "--library":
        try:
            copy = fork_library_entry(config, words[1], words[2])
        except (LibraryError, OSError) as error:
            return f"Nothing was copied: {error}"
        return f"Copied library harness `{words[1]}` as `{copy.name}` in the global library."
    if len(words) != 2:
        return "Usage: `/harness fork <source> <new-name>` (or `/harness fork --library <lib-name> <new-name>`)."
    source_name, new_name = words
    source_dir: Path | None = None
    if source_name.startswith("library/"):
        try:
            lib_entry = get_library(config, valid_name(source_name.removeprefix("library/")))
            source_dir = lib_entry.path
        except (LibraryError, OSError) as error:
            return f"Nothing was copied: {error}"
    else:
        try:
            source_dir = get_workspace_harness(config, source_name).path
        except WorkspaceHarnessError:
            try:
                source_dir = get_library(config, valid_name(source_name)).path
            except (LibraryError, OSError) as error:
                return f"Nothing was copied: {error}"
    try:
        copied = fork_to_workspace(
            config,
            source_dir,
            new_name,
            description=f"Forked from {source_name}",
            created_by=session_id,
        )
    except (WorkspaceHarnessError, OSError) as error:
        return f"Nothing was copied: {error}"
    if choices is not None and session_id:
        choices.select(session_id, copied.name, copied.path, scope="workspace", name=copied.name)
        note = _lock_note(choices, session_id, copied.path)
        return f"Forked `{source_name}` as workspace harness `{copied.name}` and switched to it.{note}"
    return f"Forked `{source_name}` as workspace harness `{copied.name}`."
