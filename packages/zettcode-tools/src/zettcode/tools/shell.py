"""The shell tool: run one command in a directory it names, bounded in time and in what comes back.

The command's two streams go to files and not into memory, so the volume of output costs nothing, and what is
returned is a preview of each (see :func:`~zettcode.tools.output.stream_preview`). When a preview had to cut
something, the files are kept and the result ends with a note naming them, which the model can read; otherwise they
are removed. A command that fails or runs out of time is reported as an error that carries its output.

At the ``safe`` permission level the command is rewritten to run inside the sandbox (see
:class:`~zettcode.tools.boundary.Boundary`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import tempfile
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated

from pydantic import Field
from zett_agent.tools.base import AgentTool, tool

from .boundary import Boundary
from .output import Preview, stream_preview
from .workspace import Located

#: The runtime a command is given unless the model asks for another, and the most it may ask for.
DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 1800

_ENVIRONMENT: ContextVar[Mapping[str, str | None] | None] = ContextVar("zettcode_shell_environment", default=None)
_OUTPUT_DIRECTORY: ContextVar[Path | None] = ContextVar("zettcode_shell_output_directory", default=None)
_OUTPUT_SINK: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar(
    "zettcode_shell_output_sink", default=None
)

#: Maximum bytes tailed from stdout/stderr for live streaming progress previews.
LIVE_TAIL_BYTES = 2048
#: Polling cadence for live stdout/stderr capture files while a shell command runs.
LIVE_POLL_SECONDS = 0.10

#: The exact native run this shell belongs to, for ``daemon spawn --parent-session-id self``. It is handed only to
#: subprocesses of one tool call; a process-level copy is what an outside launcher left behind and is not inherited.
SESSION_ENV = "ZETTCODE_SESSION_ID"


@contextmanager
def shell_output_sink(sink: Callable[[str], Awaitable[None]] | None) -> Iterator[None]:
    """Stream bounded stdout/stderr tail previews to ``sink`` while a shell command runs."""
    token = _OUTPUT_SINK.set(sink)
    try:
        yield
    finally:
        _OUTPUT_SINK.reset(token)


def _read_tail_text(path: Path, max_bytes: int = LIVE_TAIL_BYTES) -> str:
    """Read up to ``max_bytes`` from the end of ``path`` without blocking or growing memory."""
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size <= 0:
        return ""
    try:
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    if size > max_bytes and "\n" in text:
        # Drop the partial first line when seeking mid-file.
        text = text.split("\n", 1)[1]
    return text


async def _watch_live_output(
    stdout_file: Path,
    stderr_file: Path,
    sink: Callable[[str], Awaitable[None]],
) -> None:
    """Poll the capture files at a modest cadence and push changed tail snapshots to ``sink``."""
    last_sizes: tuple[int, int] = (0, 0)
    last_sent = ""
    while True:
        await asyncio.sleep(LIVE_POLL_SECONDS)
        try:
            out_size = stdout_file.stat().st_size if stdout_file.exists() else 0
            err_size = stderr_file.stat().st_size if stderr_file.exists() else 0
        except OSError:
            continue
        sizes = (out_size, err_size)
        if sizes == last_sizes:
            continue
        last_sizes = sizes
        out_text = _read_tail_text(stdout_file)
        err_text = _read_tail_text(stderr_file)
        parts: list[str] = []
        if out_text:
            parts.append(out_text.rstrip("\n"))
        if err_text:
            parts.append(f"[stderr]\n{err_text.rstrip(chr(10))}")
        combined = "\n".join(parts)
        if combined and combined != last_sent:
            last_sent = combined
            with contextlib.suppress(Exception):
                await sink(combined)


@contextmanager
def shell_output_directory(directory: Path | None) -> Iterator[None]:
    """Set the capture directory for this tool call only; ``None`` uses system temporary storage."""
    token = _OUTPUT_DIRECTORY.set(directory)
    try:
        yield
    finally:
        _OUTPUT_DIRECTORY.reset(token)


def _capture_folder() -> Path:
    directory = _OUTPUT_DIRECTORY.get()
    if directory is not None:
        try:
            # Python 3.10–3.12 raise RuntimeError, not OSError, for a symlink loop here.
            directory = directory.resolve()
        except (OSError, RuntimeError):
            directory = None
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                return Path(tempfile.mkdtemp(prefix="shell-", dir=directory))
            except OSError:
                pass  # An unavailable session store must not prevent the command from running.
    return Path(tempfile.mkdtemp(prefix="zett-shell-", dir=Path(tempfile.gettempdir()).resolve()))


@contextmanager
def shell_environment(values: Mapping[str, str | None]) -> Iterator[None]:
    """Overlay environment variables for this task's subprocesses only; ``None`` removes a variable.

    Nested scopes compose, parallel tool calls stay isolated, and cancellation restores the prior scope.
    The process environment is never changed. Tool backends that start their own subprocess may use
    :func:`subprocess_environment` to carry the same handoff.
    """
    token = _ENVIRONMENT.set({**(_ENVIRONMENT.get() or {}), **values})
    try:
        yield
    finally:
        _ENVIRONMENT.reset(token)


def shell_environment_values() -> dict[str, str | None]:
    """Return only the task overlay, without inheriting process credentials or stale handoffs."""
    return dict(_ENVIRONMENT.get() or {})


def subprocess_environment() -> dict[str, str] | None:
    """Return a fresh process environment with the current task's overlay, or ``None`` to inherit normally.

    An inherited :data:`SESSION_ENV` is removed unless this call's overlay sets it: a generic shell must not
    borrow the identity of whatever process launched ZettCode.
    """
    values = _ENVIRONMENT.get()
    if not values and SESSION_ENV not in os.environ:
        return None
    env = dict(os.environ)
    env.pop(SESSION_ENV, None)
    for key, value in (values or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


Command = Annotated[str, Field(min_length=1)]
WorkDir = Annotated[str, Field(min_length=1)]
TimeoutSeconds = Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SECONDS)]


class CommandFailed(RuntimeError):
    """A command that exited with a code other than 0, or ran out of time. The message carries what it printed."""


def _compose(stdout: Preview, stderr: Preview, kept: tuple[Path, Path] | None) -> str:
    """Join the two previews into the text a result carries, with the note that names the kept files if there are any."""
    sections: list[str] = []
    if stdout.text:
        sections.append(stdout.text)
    if stderr.text:
        sections.append(f"[stderr]\n{stderr.text}")
    composed = "\n".join(sections)
    if kept is not None:
        first, second = (path.as_posix() for path in kept)
        composed += f"\n... [output truncated; full streams kept at {first} and {second}]"
    return composed


async def _stop(process: asyncio.subprocess.Process) -> None:
    """Kill a command and every process it started, and wait for it to be gone."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    await process.wait()


async def run_command(command: str, timeout_seconds: int, directory: Path | None = None) -> str:
    """Run ``command`` in ``directory``, or in the working directory, and return what it printed.

    Raises:
        ValueError: The command is blank.
        CommandFailed: It exited with a code other than 0, or did not finish in ``timeout_seconds``; the message
            carries its output either way.
    """
    if not command.strip():
        raise ValueError("Shell command cannot be blank")
    cwd = Path.cwd().resolve() if directory is None else directory
    folder = _capture_folder()
    stdout_file, stderr_file = folder / "stdout.txt", folder / "stderr.txt"
    timed_out = keep = False
    try:
        # File descriptors rather than pipes keep memory bounded however much is printed. The two streams stay
        # separate: how they interleaved is not kept.
        with stdout_file.open("wb") as stdout_target, stderr_file.open("wb") as stderr_target:
            process = await asyncio.create_subprocess_shell(
                command,
                cwd=cwd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=stderr_target,
                start_new_session=os.name == "posix",
                env=subprocess_environment(),
            )
            sink = _OUTPUT_SINK.get()
            watcher: asyncio.Task[None] | None = (
                asyncio.create_task(_watch_live_output(stdout_file, stderr_file, sink)) if sink is not None else None
            )
            try:
                await asyncio.wait_for(process.wait(), timeout_seconds)
            # ``asyncio.TimeoutError`` is the builtin from 3.11 on and a class of its own before.
            except (TimeoutError, asyncio.TimeoutError):
                await _stop(process)
                timed_out = True
            except asyncio.CancelledError:
                await _stop(process)
                raise
            finally:
                if watcher is not None:
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher
        stdout, stderr = stream_preview(stdout_file), stream_preview(stderr_file)
        truncated = stdout.truncated or stderr.truncated
        composed = _compose(stdout, stderr, (stdout_file, stderr_file) if truncated else None)
        keep = truncated
    finally:
        if not keep:
            # Remove only this command's directory. Removing the shared parent can race another
            # process creating its own capture directory between mkdir and mkdtemp.
            shutil.rmtree(folder, ignore_errors=True)
    if timed_out:
        plural = "" if timeout_seconds == 1 else "s"
        raise CommandFailed(f"Command timed out after {timeout_seconds} second{plural}\n{composed}")
    code = process.returncode if process.returncode is not None else -1
    if code != 0:
        raise CommandFailed(f"Command exited with code {code}\n{composed}")
    return composed


def shell_tool(boundary: Boundary | None = None) -> AgentTool:
    """Return the ``bash`` tool.

    Args:
        boundary: What decides, at each command, whether it runs inside a sandbox. ``None`` runs every command
            as it was given. A command that fails inside a sandbox has a note appended that names the boundary,
            because "Operation not permitted" alone sends the model round the same wall again.
    """

    @tool
    async def bash(
        command: Command,
        description: str | None = None,
        work_dir: WorkDir | None = None,
        timeout_seconds: TimeoutSeconds = DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        """Run a shell command with captured output, in the workspace or in ``work_dir``.

        Args:
            command: Shell command to execute.
            description: Short summary (a few words) of what this command does, shown in the transcript.
            work_dir: Directory to run in: absolute, a `~` path, or relative to the workspace. Omit it to run in the workspace.
            timeout_seconds: Maximum command runtime in seconds; the default is 60.

        Returns:
            The command's captured output, with startup and final results kept within the byte and line limits; a
            truncation hint names the retained files.

        Snippet:
            bash(command="git status --short", description="Check working tree status", timeout_seconds=60)
            bash(command="npm test", description="Run VS Code client tests", work_dir="clients/vscode")

        Guidelines:
            - Pass a short description saying what the command does (e.g. "Run unit tests", "Check git status") so the transcript stays scannable.
            - Use for builds, tests, git, and searching the code: rg or grep for text, find or ls for paths. Prefer the read, write_file and edit tools for reading and changing a file.
            - Set work_dir instead of cd: every call starts a new shell, so a cd lasts only that one command.
            - Search with a narrow pattern and a path, and pipe through head when the result may be long.
            - Use only for bounded commands in a trusted working directory.
            - A non-zero exit code or a timeout is reported as an error carrying the output.
            - Output previews keep startup and final results within byte and line limits.
            - When output is truncated, read the retained files named in the hint.
        """
        _ = description
        if not command.strip():
            raise ValueError("Shell command cannot be blank")
        located = None if work_dir is None else Located.of(work_dir)
        if located is not None and not located.path.is_dir():
            raise ValueError(f"Not a directory: {work_dir}")
        directory = located.path if located is not None else None
        sandbox = boundary.sandbox_now() if boundary is not None else None
        if sandbox is None:
            return await run_command(command, timeout_seconds, directory)
        try:
            return await run_command(sandbox.wrap(command, directory), timeout_seconds, directory)
        except CommandFailed as error:
            raise CommandFailed(f"{error}\n{sandbox.hint()}") from error

    return bash


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "SESSION_ENV",
    "CommandFailed",
    "run_command",
    "shell_environment",
    "shell_environment_values",
    "shell_output_directory",
    "shell_output_sink",
    "subprocess_environment",
    "shell_tool",
]
