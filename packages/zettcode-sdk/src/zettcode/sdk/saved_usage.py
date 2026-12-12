"""Exact, read-only native usage lookups for daemon rows."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from .types import SavedSessionUsage


def full_session_id(session_id: str) -> bool:
    """Accept a canonical UUID, never a short ID or a path."""
    try:
        return str(UUID(session_id)) == session_id
    except ValueError:
        return False


def read_saved_usage(root: Path, targets: Sequence[tuple[str, str]]) -> dict[tuple[str, str], SavedSessionUsage]:
    """Return the existing index of each exact target, read without opening a conversation or writing anything.

    A target is ``(absolute workspace, full session UUID)``. A workspace folder is used only when its owner note
    names that exact path; a legacy folder with no note is the only one taken without it, because its name is the
    whole path. Nothing is created, migrated, or repaired, and only one small file per target is read.
    """
    from zettcode.engine.storage.layout import find_owned_workspace
    from zettcode.engine.storage.metadata import read_saved_metadata

    folders: dict[str, Path | None] = {}
    result: dict[tuple[str, str], SavedSessionUsage] = {}
    for workspace, session_id in dict.fromkeys(targets):
        path = Path(workspace)
        if not path.is_absolute() or not full_session_id(session_id):
            continue
        if workspace not in folders:
            try:
                folder = find_owned_workspace(root, path)
                folders[workspace] = folder if folder is not None and not folder.is_symlink() else None
            except (OSError, ValueError, RuntimeError):
                folders[workspace] = None
        folder = folders[workspace]
        if folder is None:
            continue
        found = read_saved_metadata(folder / session_id, session_id)
        if found is not None:
            metadata, context_outdated = found
            result[workspace, session_id] = SavedSessionUsage(
                metadata.model,
                metadata.context_tokens,
                metadata.context_window,
                context_outdated,
                context_verified=metadata.context_revision is not None and not context_outdated,
            )
    return result
