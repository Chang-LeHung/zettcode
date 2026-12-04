"""Task-local shell settings exposed through the engine's plugin contract."""

from zettcode.tools.shell import shell_environment, shell_output_directory, subprocess_environment

__all__ = ["shell_environment", "shell_output_directory", "subprocess_environment"]
