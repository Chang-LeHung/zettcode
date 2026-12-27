"""Where a session's just-in-time tools live: one workspace folder, then the session, then the repository.

The layout is ``<harness_dir>/<workspace>/<session id>/<repository>``. The framework underneath takes a root and
appends the session id, so the plugin passes it the workspace folder; the command that lists repositories asks this
module for the same path. An installation from before the workspace level has ``<harness_dir>/<session id>/``; that
directory is moved under the workspace the first time the session asks for it, so the model keeps its tools.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.paths import workspace_directory_name

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.config import ZettCodeConfig

__all__ = [
    "existing_session_path",
    "harness_root",
    "move_session",
    "session_directory",
    "session_path",
    "workspace_directory_name",
    "workspace_harness_path",
]


def harness_root(config: ZettCodeConfig) -> Path:
    """Return the workspace root under ``harness_dir``: ``<harness_dir>/<workspace>``."""
    return config.harness_dir / workspace_directory_name(config.workspace)


def workspace_harness_path(config: ZettCodeConfig, name: str) -> Path:
    """Return the canonical folder for one named workspace harness: ``<harness_dir>/<workspace>/<name>``."""
    return harness_root(config) / name


def session_path(config: ZettCodeConfig, session_id: str) -> Path:
    """Return a session's canonical harness folder without moving or creating anything."""
    from zett_agent.jit_harness.repo import session_directory_name

    return harness_root(config) / session_directory_name(session_id)


def existing_session_path(config: ZettCodeConfig, session_id: str) -> Path:
    """Return the canonical folder when it exists, else a pre-workspace one, without moving either."""
    current = session_path(config, session_id)
    if current.is_dir():
        return current
    legacy = config.harness_dir / current.name
    return legacy if legacy.is_dir() else current


def move_session(legacy_root: Path, root: Path, session_id: str) -> Path:
    """Return this session's directory under ``root``, moving ``legacy_root``'s copy into it first.

    A move this cannot make leaves the old directory where it is and returns that path, so nothing is lost and a
    reader still sees the repositories.
    """
    from zett_agent.jit_harness.repo import session_directory_name

    name = session_directory_name(session_id)
    current = root / name
    legacy = legacy_root / name
    if not legacy.is_dir():
        return current
    try:
        current.parent.mkdir(parents=True, exist_ok=True)
        if not current.exists():
            os.replace(legacy, current)
            return current
        # Both exist: keep what the new folder already has, move over only what it lacks, then drop the empty old one.
        for child in legacy.iterdir():
            target = current / child.name
            if not target.exists():
                try:
                    os.replace(child, target)
                except OSError:
                    pass
        try:
            legacy.rmdir()
        except OSError:
            pass
    except OSError:
        return legacy
    return current


def session_directory(config: ZettCodeConfig, session_id: str) -> Path:
    """Return this session's directory under the workspace root, moving a pre-workspace one into it first."""
    return move_session(config.harness_dir, harness_root(config), session_id)
