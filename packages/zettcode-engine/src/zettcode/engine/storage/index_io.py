"""Bounded reads for optional, read-only indexes."""

from __future__ import annotations

import os
import stat
from pathlib import Path

BINARY_READ_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)
_WINDOWS = os.name == "nt"


def file_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identity and freshness, comparable between two probes of the same kind."""
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def same_open_file(path_stat: os.stat_result, handle_stat: os.stat_result) -> bool:
    """Compare a pathname probe with the opened handle without mixing Windows clock meanings."""
    if not stat.S_ISREG(path_stat.st_mode) or not stat.S_ISREG(handle_stat.st_mode):
        return False
    # On Windows lstat's deprecated ctime is creation time, while fstat can return change time.
    # Callers also compare path-to-path and handle-to-handle after reading, where ctime is comparable.
    if not os.path.samestat(path_stat, handle_stat) or handle_stat.st_ino == 0:
        return False
    return (
        path_stat.st_size == handle_stat.st_size
        and path_stat.st_mtime_ns == handle_stat.st_mtime_ns
        and (_WINDOWS or path_stat.st_ctime_ns == handle_stat.st_ctime_ns)
    )


def read_small_file(path: Path, limit: int) -> tuple[bytes, os.stat_result]:
    """Read a regular file, refusing links and oversized or non-regular files."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError(f"Not a regular file: {path}")
    with os.fdopen(os.open(path, BINARY_READ_FLAGS), "rb") as source:
        stamp = os.fstat(source.fileno())
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > limit:
            raise OSError(f"Not a small regular file: {path}")
        text = source.read(limit + 1)
    if len(text) > limit:
        raise OSError(f"Index too large: {path}")
    return text, stamp
