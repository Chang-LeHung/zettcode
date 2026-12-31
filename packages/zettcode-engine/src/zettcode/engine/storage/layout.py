"""Which folder under the store root holds one workspace's sessions.

A workspace's folder is named after its path, the levels joined with ``-``::

    /Users/me/projects/api   ->   ~/.zettcode/sessions/-Users-me-projects-api/

so ``ls ~/.zettcode/sessions`` says which folder is which project. Older versions named it with the
URL-safe base64 of the path (``L1VzZXJzL21l...``); a store written that way is **moved** to the new
name the first time it is opened, with one rename, which is atomic: a reader sees the folder under
the old name or under the new one and never half of each.

The move is a courtesy, not a requirement, and it is skipped whenever it is not safe:

* a session in the folder is open in another process (its ``session.lock`` is held), or the system
  refuses the rename because a file in the folder is open (Windows does), and
* the rename fails for any other reason.

In every one of those the workspace **keeps its old name** and is used from there, exactly as before;
the next start tries again. Nothing is copied, so there is never a second copy to reconcile.

Joining with ``-`` is not injective (``/a-b/c`` and ``/a/b-c`` both read ``-a-b-c``), so each folder
records the path it belongs to in :data:`OWNER_FILE`. A folder that names a different path is not
shared: the workspace that finds it taken falls back to its base64 name, which is unique.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from zettcode.filelock import is_held

from .index_io import read_small_file
from .locks import LOCK_FILE

#: Longest workspace folder name; a longer path keeps a hash instead of its tail.
MAX_KEY_CHARS = 120

#: The file in a workspace folder that says which path the folder belongs to.
OWNER_FILE = "workspace.txt"

#: Everything a folder name keeps as it is; any other character becomes ``-``.
_UNSAFE = re.compile(r"[^\w.-]")


def _resolve(workspace: str | Path) -> Path:
    return Path(workspace).expanduser().resolve()


def legacy_workspace_key(workspace: str | Path) -> str:
    """Return the name older versions gave the workspace's folder: the base64 of its path.

    The URL-safe base64 of the resolved absolute path without padding. A path too long for one file
    name keeps a short digest instead of its tail.
    """
    encoded = base64.urlsafe_b64encode(str(_resolve(workspace)).encode()).decode().rstrip("=")
    if len(encoded) <= MAX_KEY_CHARS:
        return encoded
    digest = hashlib.sha256(encoded.encode()).hexdigest()[:12]
    return f"{encoded[: MAX_KEY_CHARS - 13]}-{digest}"


def workspace_key(workspace: str | Path) -> str:
    """Return the folder name that groups one workspace's sessions: its path with ``-`` between the levels.

    Every character that is not a letter, a digit, ``_``, ``.`` or ``-`` becomes ``-`` (so the path
    separators, a drive's colon and a space all do), which keeps the name one folder and legal on every
    platform. A name too long for one file keeps a short digest of the whole instead of its tail.
    """
    text = _UNSAFE.sub("-", str(_resolve(workspace)))
    if len(text) <= MAX_KEY_CHARS:
        return text
    digest = hashlib.sha256(str(_resolve(workspace)).encode()).hexdigest()[:12]
    return f"{text[: MAX_KEY_CHARS - 13]}-{digest}"


def workspace_folders(root: Path) -> tuple[Path, ...]:
    """List the readable, non-hidden directories under a store root without opening or migrating them.

    A leading dot is never a session id or a workspace folder, so hidden cache directories such as
    ``.usage`` are left out of session listings and recency scans.
    """
    try:
        return tuple(sorted(item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")))
    except OSError:
        return ()


def read_workspace_owner(folder: Path) -> str | None:
    """Return the path a folder says it belongs to, or ``None`` when it does not say.

    This is the writable path's reader too (a folder is claimed or taken as ours by its answer), so it keeps the
    behavior every writer relies on. The read-only Hub path uses :func:`find_owned_workspace`, which reads the
    note bounded and without following a link instead.
    """
    try:
        return (folder / OWNER_FILE).read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def legacy_folder_owner(folder: Path) -> str | None:
    """Return the path an old base64-named folder stands for, or ``None`` when its name is not one.

    A workspace whose readable name is taken by another path is stored under its base64 key, and no note is
    written there (see :func:`claim_workspace`), so the name is the only record of whose it is. The name is
    taken as a key only when it decodes to an absolute path that encodes back to exactly the same name; a
    folder with any other name (a hand-made one, a truncated key whose path cannot be recovered) is nobody's.
    """
    name = folder.name
    try:
        text = base64.urlsafe_b64decode(name + "=" * (-len(name) % 4)).decode("utf-8")
    except (ValueError, UnicodeError):
        return None
    if not text or not os.path.isabs(text):
        return None
    if base64.urlsafe_b64encode(text.encode()).decode().rstrip("=") != name:
        return None
    return text


def workspace_owner(folder: Path) -> str | None:
    """Return the path a workspace folder holds the sessions of: its note, or else its base64 name's path."""
    return read_workspace_owner(folder) or legacy_folder_owner(folder)


def _is_ours(folder: Path, path: Path) -> bool:
    """Say whether a folder under the readable name may hold this workspace's sessions.

    A folder that records no owner is taken as ours: it was made by a run that stopped before it wrote
    the note, and only a path joined to the same name could be the other claimant.
    """
    owner = read_workspace_owner(folder)
    return owner is None or owner == str(path)


def _claim(folder: Path, path: Path) -> None:
    """Write the note that says the folder is this path's, if it has none. Never fails."""
    if read_workspace_owner(folder) is not None:
        return
    target = folder / OWNER_FILE
    temporary: str | None = None
    replaced = False
    try:
        payload = f"{path}\n".encode()
        handle = tempfile.NamedTemporaryFile("wb", dir=folder, prefix=f"{OWNER_FILE}.", suffix=".tmp", delete=False)
        temporary = handle.name
        with handle:
            handle.write(payload)
            handle.flush()
        os.replace(temporary, target)
        replaced = True
    except OSError:
        pass
    finally:
        if temporary is not None and not replaced:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def _in_use(folder: Path) -> bool:
    """Say whether a process has a session in the folder open (its lock is held)."""
    try:
        locks = sorted(folder.glob(f"*/{LOCK_FILE}"))
    except OSError:
        return True
    return any(is_held(lock) for lock in locks)


def _choose(root: Path, path: Path, *, move: bool) -> Path:
    """Return the folder to use, moving the old one to the new name first when ``move`` allows."""
    readable = root / workspace_key(path)
    legacy = root / legacy_workspace_key(path)
    if readable.is_dir():
        return readable if _is_ours(readable, path) else legacy
    if legacy == readable or not legacy.is_dir():
        return readable
    if not move or _in_use(legacy):
        return legacy
    try:
        os.rename(legacy, readable)
    except OSError:
        # Another process may have moved it a moment ago; otherwise the system said no (a file is
        # open), and the workspace stays where it was.
        return readable if readable.is_dir() and _is_ours(readable, path) else legacy
    _claim(readable, path)
    return readable


def find_workspace(root: str | Path, workspace: str | Path) -> Path:
    """Return the folder a workspace's sessions are in now, changing nothing on disk.

    For a reader that must not create anything: it names the readable folder, the old one when that
    is where the sessions still are, and the readable one when there are none yet.
    """
    return _choose(Path(root), _resolve(workspace), move=False)


def find_owned_workspace(root: Path, workspace: Path) -> Path | None:
    """Find storage without guessing ownership of an ambiguous readable key, or changing anything."""
    found = find_owned_workspace_with_stamp(root, workspace)
    return found[0] if found is not None else None


def find_owned_workspace_with_stamp(root: Path, workspace: Path) -> tuple[Path, os.stat_result] | None:
    """Return the directory's identity before checking its bounded, no-follow owner note."""
    path = _resolve(workspace)
    readable, legacy = root / workspace_key(path), root / legacy_workspace_key(path)
    for folder in dict.fromkeys((readable, legacy)):
        try:
            folder_stat = folder.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(folder_stat.st_mode):
            continue
        try:
            owner, _ = read_small_file(folder / OWNER_FILE, 64 * 1024)
            if owner.decode("utf-8").strip() == str(path):
                return folder, folder_stat
        except FileNotFoundError:
            if folder != readable:  # Only the older key identifies the whole path.
                return folder, folder_stat
        except (OSError, UnicodeError):
            continue
    return None


def open_workspace(root: str | Path, workspace: str | Path) -> Path:
    """Return the folder a workspace's sessions are written in, moving an old one to the readable name.

    An old base64 folder is renamed to the readable name when nothing has it open, and stays where it is
    when something does (see the module's notes). **Nothing is created**: the folder may not exist yet, and
    a project that is opened and never used leaves no trace in the store. :func:`claim_workspace` makes it
    when the first record is written.
    """
    return _choose(Path(root), _resolve(workspace), move=True)


def claim_workspace(folder: Path, workspace: str | Path) -> None:
    """Create a workspace's folder if it is not there, and write the note saying whose it is."""
    path = _resolve(workspace)
    folder.mkdir(parents=True, exist_ok=True)
    if folder.name == workspace_key(path):
        _claim(folder, path)
