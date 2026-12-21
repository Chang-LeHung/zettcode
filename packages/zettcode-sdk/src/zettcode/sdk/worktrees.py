"""Managed git worktrees for isolated Bot task execution.

Each Bot task runs in its own git worktree checked out under ``~/.zettcode/worktrees/<bot_id>/<task_id>`` on a
dedicated branch so concurrent worker daemons never interfere with the user's primary working tree or each other.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from pathlib import Path

from zettcode.paths import DEFAULT_BOT_WORKTREES_DIR
from zettcode.session_mode import normalize_bot_id

from .errors import WorktreeError

__all__ = [
    "WorktreeInfo",
    "WorktreeManager",
    "sanitize_branch_name",
]

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BAD_BRANCH_CHARS = re.compile(r"[^A-Za-z0-9._/-]+")


def sanitize_branch_name(raw: str) -> str:
    """Normalize a requested git branch name into a valid ref segment."""
    cleaned = _BAD_BRANCH_CHARS.sub("-", raw.strip()).strip("/.-")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    if not cleaned:
        raise WorktreeError(f"Invalid git branch name: {raw!r}")
    return cleaned


async def _run_git(cwd: Path, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(cwd),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise WorktreeError(f"Failed to execute git: {error}") from error
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as error:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        raise WorktreeError(f"git {' '.join(args)} timed out after {timeout:g}s") from error
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise
    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


@dataclass(frozen=True, slots=True)
class WorktreeInfo:
    """Metadata describing one created or discovered git worktree."""

    path: Path
    branch: str
    base_ref: str
    repo_root: Path
    head_commit: str = ""
    branch_created: bool = False


class WorktreeManager:
    """Create, inspect, and clean up managed git worktrees for Bot tasks."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return (self._root if self._root is not None else DEFAULT_BOT_WORKTREES_DIR).expanduser().resolve()

    def _task_dir(self, bot_id: str, task_id: str) -> Path:
        norm_bot = normalize_bot_id(bot_id)
        if not norm_bot:
            raise WorktreeError(f"Invalid bot id: {bot_id!r}")
        norm_task = task_id.strip()
        if not _SAFE_SEGMENT.fullmatch(norm_task):
            raise WorktreeError(f"Invalid task id: {task_id!r}")
        base = self.root
        target = (base / norm_bot / norm_task).resolve()
        try:
            target.relative_to(base)
        except ValueError as error:
            raise WorktreeError(f"Worktree path escaped root: {target}") from error
        return target

    async def repo_root(self, workspace: Path | str) -> Path:
        """Resolve the enclosing git repository root for ``workspace``."""
        ws = Path(workspace).expanduser().resolve()
        if not ws.is_dir():
            raise WorktreeError(f"Workspace does not exist or is not a directory: {ws}")
        code, stdout, stderr = await _run_git(ws, "rev-parse", "--show-toplevel")
        if code != 0 or not stdout:
            raise WorktreeError(f"{ws} is not inside a git repository: {stderr or 'git rev-parse failed'}")
        return Path(stdout).resolve()

    async def current_branch(self, workspace: Path | str) -> str:
        """Return the current branch name (or commit SHA if detached) for ``workspace``."""
        repo = await self.repo_root(workspace)
        code, stdout, stderr = await _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if code != 0 or not stdout:
            raise WorktreeError(f"Could not determine current branch for {repo}: {stderr}")
        if stdout == "HEAD":
            code2, sha, stderr2 = await _run_git(repo, "rev-parse", "HEAD")
            if code2 != 0 or not sha:
                raise WorktreeError(f"Could not resolve HEAD commit for {repo}: {stderr2}")
            return sha
        return stdout

    async def _branch_exists(self, repo: Path, branch: str) -> bool:
        code, _, _ = await _run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        return code == 0

    async def create(
        self,
        bot_id: str,
        task_id: str,
        workspace: Path | str,
        *,
        branch: str | None = None,
        base_ref: str | None = None,
    ) -> WorktreeInfo:
        """Create a dedicated git worktree for ``(bot_id, task_id)`` off ``base_ref`` (default ``HEAD``)."""
        repo = await self.repo_root(workspace)
        target = self._task_dir(bot_id, task_id)
        if target.exists():
            raise WorktreeError(f"Worktree path already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)

        resolved_branch = sanitize_branch_name(branch) if branch else sanitize_branch_name(f"bot/{bot_id}/{task_id}")
        resolved_base = (base_ref or "HEAD").strip() or "HEAD"

        branch_created = False
        if await self._branch_exists(repo, resolved_branch):
            code, _out, stderr = await _run_git(repo, "worktree", "add", str(target), resolved_branch)
        else:
            branch_created = True
            code, _out, stderr = await _run_git(
                repo,
                "worktree",
                "add",
                "-b",
                resolved_branch,
                str(target),
                resolved_base,
            )
        if code != 0:
            raise WorktreeError(f"git worktree add failed for {resolved_branch}: {stderr or 'unknown error'}")

        code_head, head_sha, _ = await _run_git(target, "rev-parse", "HEAD")
        return WorktreeInfo(
            path=target,
            branch=resolved_branch,
            base_ref=resolved_base,
            repo_root=repo,
            head_commit=head_sha if code_head == 0 else "",
            branch_created=branch_created,
        )

    async def remove(
        self,
        workspace: Path | str,
        worktree_path: Path | str,
        *,
        force: bool = True,
        delete_branch: str | None = None,
    ) -> None:
        """Remove a managed git worktree inside :attr:`root`, optionally deleting its branch."""
        repo = await self.repo_root(workspace)
        target = Path(worktree_path).expanduser().resolve()
        base = self.root
        try:
            rel = target.relative_to(base)
        except ValueError as error:
            raise WorktreeError(f"Refusing to remove worktree outside managed root {base}: {target}") from error
        if not rel.parts:
            raise WorktreeError(f"Refusing to remove managed worktree root itself: {target}")
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(target))
        code, _out, stderr = await _run_git(repo, *args)
        if code != 0 and target.exists():
            raise WorktreeError(f"git worktree remove failed for {target}: {stderr or 'unknown error'}")
        await _run_git(repo, "worktree", "prune")
        if delete_branch:
            branch_name = sanitize_branch_name(delete_branch)
            if await self._branch_exists(repo, branch_name):
                code_del, _o, err_del = await _run_git(repo, "branch", "-D", branch_name)
                if code_del != 0:
                    raise WorktreeError(f"git branch -D {branch_name} failed: {err_del}")

    async def list_worktrees(self, workspace: Path | str) -> list[WorktreeInfo]:
        """List all git worktrees registered for the repository containing ``workspace``."""
        repo = await self.repo_root(workspace)
        code, stdout, stderr = await _run_git(repo, "worktree", "list", "--porcelain")
        if code != 0:
            raise WorktreeError(f"git worktree list failed: {stderr}")
        items: list[WorktreeInfo] = []
        current_path: Path | None = None
        current_head = ""
        current_branch = ""
        for line in (*stdout.splitlines(), ""):
            if not line.strip():
                if current_path is not None:
                    items.append(
                        WorktreeInfo(
                            path=current_path,
                            branch=current_branch,
                            base_ref="",
                            repo_root=repo,
                            head_commit=current_head,
                        )
                    )
                current_path = None
                current_head = ""
                current_branch = ""
                continue
            if line.startswith("worktree "):
                current_path = Path(line[len("worktree ") :].strip()).resolve()
            elif line.startswith("HEAD "):
                current_head = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                current_branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        return items

    async def status_summary(self, worktree_path: Path | str) -> str:
        """Return a concise git status & diff summary for a worktree (empty string if unavailable)."""
        target = Path(worktree_path).expanduser().resolve()
        if not target.is_dir():
            return ""
        code_status, status_out, _ = await _run_git(target, "status", "--short")
        code_diff, diff_out, _ = await _run_git(target, "diff", "--stat", "HEAD")
        parts: list[str] = []
        if code_status == 0 and status_out:
            parts.append(f"Changed files:\n{status_out}")
        if code_diff == 0 and diff_out:
            parts.append(f"Diff stat:\n{diff_out}")
        return "\n".join(parts)
