"""Task-local shell settings exposed through the engine's plugin contract."""

from zettcode.tools.shell import (
    SESSION_ENV,
    shell_environment,
    shell_environment_values,
    shell_output_directory,
    subprocess_environment,
)

__all__ = [
    "SESSION_ENV",
    "shell_environment",
    "shell_environment_values",
    "shell_output_directory",
    "subprocess_environment",
]
