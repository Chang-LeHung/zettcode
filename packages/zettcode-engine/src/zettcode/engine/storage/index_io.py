"""Bounded reads for optional, read-only indexes."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def read_small_file(path: Path, limit: int) -> tuple[bytes, os.stat_result]:
    """Read a regular file, refusing links and oversized or non-regular files."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise OSError(f"Not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        stamp = os.fstat(source.fileno())
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > limit:
            raise OSError(f"Not a small regular file: {path}")
        text = source.read(limit + 1)
    if len(text) > limit:
        raise OSError(f"Index too large: {path}")
    return text, stamp
