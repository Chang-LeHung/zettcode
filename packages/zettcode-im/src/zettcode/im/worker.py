"""Shared background process manager for ``zettcode-im`` workers and ``im-hub``."""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

#: How long a starting process has to take the lock, and how long it has to let go of it when told to stop.
READY_TIMEOUT = 40.0
STOP_TIMEOUT = 15.0

#: Seconds between looks at the lock while waiting for a start or a stop.
POLL = 0.1


@dataclass
class Worker:
    """The background process of one bridge or hub, in one directory."""

    directory: Path

    @property
    def lock(self) -> Path:
        """The file the running process holds."""
        return self.directory / "worker.lock"

    @property
    def pid_file(self) -> Path:
        """The file naming the process to signal."""
        return self.directory / "worker.pid"

    @property
    def log(self) -> Path:
        """Where the process writes what it prints."""
        return self.directory / "worker.log"

    # -- what a reader asks ---------------------------------------------------------------------------
    def running(self) -> bool:
        """Return whether a bridge process is alive now."""
        from zettcode.filelock import is_held

        return is_held(self.lock)

    def pid(self) -> int | None:
        """Return the pid of the running bridge, or ``None`` when there is none."""
        if not self.running():
            return None
        try:
            return int(self.pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def tail(self, lines: int = 40) -> str:
        """Return the end of the log, for a reader who asks why nothing happened."""
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])

    # -- what a reader does ---------------------------------------------------------------------------
    def start(self, argv: list[str], *, timeout: float = READY_TIMEOUT) -> int:
        """Start the process and return its pid once it has taken the lock."""
        if self.running():
            raise RuntimeError(f"a bridge is already running (pid {self.pid()}); stop it first")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.log, "a", encoding="utf-8") as log:
            with contextlib.suppress(OSError):
                os.chmod(self.log, stat.S_IRUSR | stat.S_IWUSR)
            log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} starting\n")
            log.flush()
            environment = {**os.environ, "PYTHONUNBUFFERED": "1"}
            if os.name == "nt":  # pragma: no cover
                process = subprocess.Popen(  # noqa: S603
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    env=environment,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            else:
                process = subprocess.Popen(  # noqa: S603
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    env=environment,
                    start_new_session=True,
                )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.running():
                # Only record our child's PID if it is still alive and the child did not already record the real owner.
                existing_pid = self.pid()
                if existing_pid is None and process.poll() is None:
                    self.write_pid(process.pid)
                    return process.pid
                return existing_pid if existing_pid is not None else process.pid
            code = process.poll()
            if code is not None:
                if self.running():
                    # Another concurrent starter won the lock; return the active owner's PID cleanly.
                    return self.pid() or process.pid
                reason = self.tail(20) or f"it exited with status {code} and said nothing"
                raise RuntimeError(f"the bridge exited before it was ready:\n{reason}")
            time.sleep(POLL)
        raise RuntimeError(f"the bridge did not start within {int(timeout)} seconds; see {self.log}")

    def write_pid(self, pid: int) -> None:
        """Record the lock-holding process's PID with owner-only permissions."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.pid_file.write_text(str(pid), encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(self.pid_file, stat.S_IRUSR | stat.S_IWUSR)

    def stop(self, *, timeout: float = STOP_TIMEOUT) -> str:
        """Stop the process and return a sentence saying what happened."""
        if not self.running():
            return "no bridge is running"
        pid = self.pid()
        if pid is None:
            return f"a bridge holds {self.lock} but left no pid to signal"
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as error:
            return f"could not signal the bridge (pid {pid}): {error}"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.running():
                with contextlib.suppress(OSError):
                    self.pid_file.unlink()
                return f"stopped the bridge (pid {pid})"
            time.sleep(POLL)
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            return f"the bridge (pid {pid}) did not stop and could not be killed"
        for _ in range(int(5 / POLL)):
            if not self.running():
                with contextlib.suppress(OSError):
                    self.pid_file.unlink()
                break
            time.sleep(POLL)
        return f"the bridge (pid {pid}) did not stop in {int(timeout)} seconds; it was killed"


def module_command(module: str, *args: str) -> list[str]:
    """Return the argv that runs ``python -m <module> <args...>``."""
    return [sys.executable, "-m", module, *args]


__all__ = ["POLL", "READY_TIMEOUT", "STOP_TIMEOUT", "Worker", "module_command"]
