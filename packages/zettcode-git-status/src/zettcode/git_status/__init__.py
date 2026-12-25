"""Show the current git branch and uncommitted added and removed line counts in the header or status line."""

from .plugin import GitStatusPlugin
from .status import GitStatus, GitStatusCache, GitStatusError, parse_numstat, read_git_status

#: The one place the version is written; ``pyproject.toml`` reads it from here.
__version__ = "0.7.0"

__all__ = [
    "GitStatus",
    "GitStatusCache",
    "GitStatusError",
    "GitStatusPlugin",
    "__version__",
    "parse_numstat",
    "read_git_status",
]
