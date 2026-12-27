"""The ``/harness`` command: workspace-scoped JIT harnesses, single active per session, and TUI browser."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.jit_harness import library
from zettcode.jit_harness.brief import (
    CACHE_MISS,
    GEN_ASKED,
    GEN_BRIEF,
    GEN_FLOOR_LAST,
    LOCKED,
    MAX_DESCRIPTION,
    MAX_SHOWN,
    NOT_MOUNTED,
    SUBCOMMANDS,
    brief_for,
    parse_gen_argument,
    split_argument,
)
from zettcode.jit_harness.harness_library import entries as library_entries
from zettcode.jit_harness.harness_paths import harness_root, session_directory
from zettcode.jit_harness.harness_workspace import (
    HarnessScope,
    WorkspaceHarnessEntry,
    WorkspaceHarnessError,
    clear_workspace_default,
    delete_workspace_harness,
    inspect_lock,
    list_workspace_harnesses,
    read_workspace_default,
    write_workspace_default,
)
from zettcode.jit_harness.selection import HARNESS_CHOICES, HarnessChoice, HarnessChoices
from zettcode.plugin_api.commands import BusyPolicy, CommandContext, CommandResult
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.tui.render import truncate

from .page import HarnessPage, HarnessTarget, TableRow, TableView

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.config import ZettCodeConfig
    from zettcode.engine.plugins.context import PluginContext
    from zettcode.plugin_api.commands import CommandHost, CommandUi

NOT_KEPT = "What you wrote after the word was not sent — press Up to bring the line back."

__all__ = [
    "CACHE_MISS",
    "GEN_ASKED",
    "GEN_BRIEF",
    "GEN_FLOOR_LAST",
    "LOCKED",
    "MAX_DESCRIPTION",
    "MAX_SHOWN",
    "NOT_KEPT",
    "NOT_MOUNTED",
    "SUBCOMMANDS",
    "HarnessCommand",
    "brief_for",
    "directory_of",
    "shown_for",
    "split_argument",
]


def directory_of(host: CommandHost) -> Path:
    """Return this session's legacy folder path (retained for backward compatibility)."""
    return session_directory(host.client.config, host.client.session.id)


def shown_for(description: str) -> str:
    """Return what the transcript draws for a ``/harness gen`` turn, truncated to terminal columns."""
    asked = description.strip().replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    line = f"/harness gen {asked}" if asked else "/harness gen"
    return truncate(line, MAX_SHOWN)


class HarnessCommand(TuiPlugin):
    """``/harness``: browse workspace & library harnesses, switch/create/unload, and generate tools."""

    name = "harness-command"
    description = (
        "workspace JIT harnesses: /harness (browser), new, gen, use, unload, default, rename, delete, save, fork"
    )
    #: Activate after ``Harness`` (rank 0) so ``HARNESS_CHOICES`` is already provided in the container.
    rank = 1

    def __init__(self) -> None:
        self.choices: HarnessChoices | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Register the browsable panel and subcommands when attached to a terminal shell with harness active."""
        if ctx.tui is None or ctx.find(HOST_LINK, HostLink) is None:
            return
        choices = ctx.find(HARNESS_CHOICES, HarnessChoices)
        if choices is None:
            return
        self.choices = choices
        ctx.tui.register_command(
            "harness",
            "workspace JIT harnesses: /harness opens a panel, or /harness <subcommand>",
            self.harness,
            when_busy=self._busy_policy,
            subcommands=SUBCOMMANDS,
        )

    @staticmethod
    def _busy_policy(argument: str) -> BusyPolicy:
        word, _ = split_argument(argument)
        return "refuse" if word else "now"

    async def harness(self, context: CommandContext) -> CommandResult:
        """Dispatch ``/harness`` subcommands or open the full-screen browser."""
        host = context.require_host()
        word, rest = split_argument(context.argument)
        if not word:
            return await self._panel(host)
        if word == "gen":
            return await self._generate(host, rest, ui=context.ui)
        if word == "new":
            return CommandResult(
                message=library.new_harness(
                    host.client.config,
                    self.choices,
                    host.client.session.id,
                    rest,
                    harness_on=bool(host.client.harness),
                )
            )
        if word in {"unload", "reset"}:
            if rest:
                return CommandResult(message=f"`/harness {word}` takes nothing after it.\n\n{self._usage()}")
            return self._unload(host)
        if word == "use":
            return CommandResult(
                message=library.use(
                    host.client.config,
                    self.choices,
                    rest,
                    harness_on=bool(host.client.harness),
                    session_id=host.client.session.id,
                )
            )
        if word == "default":
            return CommandResult(
                message=library.default_harness(
                    host.client.config,
                    self.choices,
                    rest,
                    harness_on=bool(host.client.harness),
                )
            )
        if word == "rename":
            return CommandResult(
                message=library.rename_harness(host.client.config, self.choices, host.client.session.id, rest)
            )
        if word == "delete":
            return CommandResult(
                message=library.delete_harness(host.client.config, self.choices, host.client.session.id, rest)
            )
        if word == "save":
            return CommandResult(message=library.save(host.client.config, self.choices, host.client.session.id, rest))
        if word == "fork":
            return CommandResult(message=library.fork(host.client.config, self.choices, host.client.session.id, rest))
        return CommandResult(message=self._usage(tried=word))

    async def _panel(self, host: CommandHost) -> CommandResult:
        """Open the tabbed browser for workspace harnesses, library harnesses, active tools, and files."""
        current = host.client.session.id
        config = host.client.config
        ws_root = harness_root(config)
        choice = self.choices.effective(current) if self.choices is not None else None
        effective_directory = choice.directory if choice is not None else None
        rows, tools, files = await asyncio.gather(
            asyncio.to_thread(self._harness_rows, config, current, choice),
            asyncio.to_thread(self._tool_rows, host, effective_directory),
            asyncio.to_thread(self._file_rows, effective_directory),
        )
        state = "on" if host.client.harness else "off"
        active_label = ""
        if choice is not None:
            is_ro = choice.scope == "library" or choice.read_only
            if not is_ro:
                owner = inspect_lock(choice.directory, prune_stale=True)
                is_ro = owner is not None and not owner.is_owner(current)
            mode = "ro" if is_ro else "rw"
            active_label = f"{choice.label} ({mode})"
        page = HarnessPage(
            state=state,
            directory=ws_root,
            active_label=active_label,
            views=(
                TableView(
                    "Harnesses",
                    ("HARNESS", "SCOPE", "REPOSITORY", "DESCRIPTION"),
                    rows,
                    "accent = active · enter load · u unload · d default · x delete · esc close",
                    kind="harnesses",
                    empty_message="No workspace or library harnesses yet. Run `/harness new <name>` or `/harness gen`.",
                ),
                TableView(
                    "Tools",
                    ("TOOL", "SOURCE", "STATUS", "DESCRIPTION"),
                    tools,
                    "accent = active · error colour = banned · esc close",
                    kind="tools",
                    empty_message="No harness loaded for this session yet."
                    if effective_directory is None
                    else "No tools available in this harness yet.",
                ),
                TableView(
                    "Files",
                    ("FILE", "DESCRIPTION", "SIZE", "PATH"),
                    files,
                    kind="files",
                    empty_message="No harness loaded for this session yet."
                    if effective_directory is None
                    else "No Markdown files in this harness folder yet.",
                ),
            ),
            on_switch=lambda target: host.run_operation("switch harness", lambda: self._switch(host, current, target)),
            on_unload=lambda: host.run_operation("unload harness", lambda: self._unload_from_panel(host, current)),
            on_default=lambda target: host.run_operation(
                "set workspace default", lambda: self._toggle_default(host, target)
            ),
            on_delete=lambda target: host.run_operation(
                "delete workspace harness", lambda: self._delete_from_panel(host, current, target)
            ),
            on_close=host.close_page,
        )
        return CommandResult(widget=page)

    @classmethod
    def _harness_rows(
        cls,
        config: ZettCodeConfig,
        current_session: str,
        active_choice: HarnessChoice | None,
    ) -> list[TableRow]:
        """Build table rows for workspace harnesses first, then global library harnesses."""
        ws_entries = list_workspace_harnesses(config)
        ws_default = read_workspace_default(config)
        lib_entries = library_entries(config)
        legacy_ids = {entry.name for entry in ws_entries if entry.legacy_session}
        titles = cls._titles(config.store, legacy_ids) if legacy_ids else {}

        active_dir = active_choice.directory.resolve() if active_choice is not None else None
        rows: list[TableRow] = []

        def is_active_dir(path: Path) -> bool:
            if active_dir is None:
                return False
            try:
                return path.resolve() == active_dir
            except OSError:
                return path == active_dir

        # Sort workspace harnesses: active first, then workspace default, then alphabetical.
        def ws_sort_key(entry: WorkspaceHarnessEntry) -> tuple[int, int, str]:
            return (
                0 if is_active_dir(entry.path) else 1,
                0
                if (ws_default is not None and ws_default.scope == "workspace" and ws_default.name == entry.name)
                else 1,
                entry.name,
            )

        for entry in sorted(ws_entries, key=ws_sort_key):
            active = is_active_dir(entry.path)
            is_def = ws_default is not None and ws_default.scope == "workspace" and ws_default.name == entry.name
            target = HarnessTarget(entry.name, entry.path, scope="workspace", name=entry.name)
            scope_tags = ["workspace"]
            if is_def:
                scope_tags.append("default")
            scope_cell = " · ".join(scope_tags)

            lock_text = "unlocked"
            if entry.lock is not None:
                lock_text = (
                    "you (writable)" if entry.lock.is_owner(current_session) else f"locked by {entry.lock.describe()}"
                )
            status_tags: list[str] = []
            if active:
                active_ro = (active_choice is not None and active_choice.read_only) or (
                    entry.lock is not None and not entry.lock.is_owner(current_session)
                )
                status_tags.append("active · ro" if active_ro else "active")
            elif entry.lock is not None and not entry.lock.is_owner(current_session):
                status_tags.append("locked")
            if entry.legacy_session:
                legacy_title = titles.get(entry.name, "")
                if legacy_title:
                    status_tags.append(f"from {legacy_title}")
                else:
                    status_tags.append("legacy")

            repo_rows = cls._repo_rows(
                entry.path,
                target,
                name=entry.name,
                scope_cell=scope_cell,
                extra_tags=status_tags,
                lock_text=lock_text,
                fallback_description=entry.description,
                created_by=entry.created_by,
                active=active,
            )
            rows.extend(repo_rows)

        for lib in lib_entries:
            active = is_active_dir(lib.path)
            is_def = ws_default is not None and ws_default.scope == "library" and ws_default.name == lib.name
            label = f"library/{lib.name}"
            target = HarnessTarget(label, lib.path, scope="library", name=lib.name)
            scope_tags = ["library"]
            if is_def:
                scope_tags.append("default")
            scope_cell = " · ".join(scope_tags)
            status_tags = ["active · ro"] if active else ["ro"]
            repo_rows = cls._repo_rows(
                lib.path,
                target,
                name=lib.name,
                scope_cell=scope_cell,
                extra_tags=status_tags,
                lock_text="read-only (library)",
                fallback_description=lib.origin,
                created_by=lib.origin,
                active=active,
            )
            rows.extend(repo_rows)

        return rows

    @classmethod
    def _repo_rows(
        cls,
        directory: Path,
        target: HarnessTarget,
        *,
        name: str,
        scope_cell: str,
        extra_tags: list[str],
        lock_text: str,
        fallback_description: str,
        created_by: str,
        active: bool,
    ) -> list[TableRow]:
        """Return one row per repository in ``directory`` (or one placeholder row when empty)."""
        from zett_agent.jit_harness import inspect_repository

        tag_suffix = f" [{' · '.join(extra_tags)}]" if extra_tags else ""
        try:
            repositories = sorted(
                path for path in directory.iterdir() if path.is_dir() and (path / "__init__.py").is_file()
            )
        except OSError as error:
            return [
                TableRow(
                    target,
                    (name, scope_cell, "", f"cannot be read: {error}{tag_suffix}"),
                    current=active,
                    danger=True,
                )
            ]

        if not repositories:
            desc = fallback_description or "No repositories yet"
            return [
                TableRow(
                    target,
                    (name, scope_cell, "-", f"{desc}{tag_suffix}"),
                    current=active,
                    details=(
                        ("Harness", name),
                        ("Scope", scope_cell),
                        ("Write Lock", lock_text),
                        ("Directory", str(directory)),
                        ("Created By", created_by or "-"),
                        ("Description", desc),
                    ),
                )
            ]

        rows: list[TableRow] = []
        for repository in repositories:
            danger = False
            tool_count = ""
            try:
                policy = inspect_repository(repository)
            except OSError as error:
                description = f"cannot be read: {error}"
                danger = True
            else:
                if policy.ok and policy.manifest is not None:
                    description = policy.manifest.description or fallback_description or "(no description)"
                    count = len(policy.manifest.tools)
                    tool_count = f"{count} tool" if count == 1 else f"{count} tools"
                else:
                    description = "cannot load: " + "; ".join(policy.problems)
                    danger = True
            repo_label = f"{repository.name} ({tool_count})" if tool_count else repository.name
            rows.append(
                TableRow(
                    target,
                    (name, scope_cell, repo_label, f"{description}{tag_suffix}"),
                    current=active,
                    danger=danger,
                    details=(
                        ("Harness", name),
                        ("Scope", scope_cell),
                        ("Write Lock", lock_text),
                        ("Repository", repository.name),
                        ("Tools", tool_count or "-"),
                        ("Directory", str(repository)),
                        ("Created By", created_by or "-"),
                        ("Description", description),
                    ),
                )
            )
        return rows

    @classmethod
    def _tool_rows(cls, host: CommandHost, directory: Path | None) -> list[TableRow]:
        """Return active request tools and JIT tools in ``directory``."""
        from zett_agent.jit_harness import inspect_repository

        runtime = getattr(getattr(host, "agent", None), "runtime", None)
        context = getattr(runtime, "context", None)
        offered = tuple(getattr(context, "tools", ()) or ())
        active = {getattr(tool, "name", ""): tool for tool in offered if getattr(tool, "name", "")}

        repositories: list[Path] = []
        if directory is not None and directory.is_dir():
            try:
                repositories = sorted(
                    path for path in directory.iterdir() if path.is_dir() and (path / "__init__.py").is_file()
                )
            except OSError:
                repositories = []

        jit: list[tuple[str, Path, str, set[str]]] = []
        for repository in repositories:
            try:
                policy = inspect_repository(repository)
            except OSError:
                continue
            if policy.manifest is None:
                continue
            banned = set(policy.banned)
            for name in policy.manifest.tools:
                jit.append((name, repository, policy.manifest.description, banned))
        jit_names = {name for name, _repository, _description, _banned in jit}
        rows = [
            TableRow(
                None,
                (name, "request", "active", getattr(tool, "description", "")),
                current=True,
                details=(
                    ("Tool", name),
                    ("Source", "request"),
                    ("Status", "active"),
                    ("Description", getattr(tool, "description", "")),
                ),
            )
            for name, tool in sorted(active.items())
            if name not in jit_names
        ]
        for name, repository, description, banned in jit:
            status = "banned" if name in banned else "active" if name in active else "available"
            source = f"jit/{repository.name}"
            rows.append(
                TableRow(
                    None,
                    (name, source, status, description),
                    current=status == "active",
                    danger=status == "banned",
                    details=(
                        ("Tool", name),
                        ("Source", source),
                        ("Status", status),
                        ("Repository", str(repository)),
                        ("Description", description),
                    ),
                )
            )
        return rows

    _SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache", ".pytest_cache"})

    @classmethod
    def _file_rows(cls, directory: Path | None) -> list[TableRow]:
        """List Markdown files under the active harness folder."""
        if directory is None or not directory.is_dir():
            return []
        files: list[Path] = []
        try:
            for root_str, dirs, filenames in os.walk(directory):
                dirs[:] = sorted(d for d in dirs if d not in cls._SKIP_DIRS)
                for name in sorted(filenames):
                    if name.endswith(".md"):
                        files.append(Path(root_str) / name)
        except OSError:
            return []
        rows: list[TableRow] = []
        for path in files:
            try:
                relative = path.relative_to(directory)
                size = path.stat().st_size
            except OSError:
                continue
            summary = HarnessCommand._markdown_description(path)
            size_text = f"{size:,} B"
            rows.append(
                TableRow(
                    None,
                    (relative.name, summary, size_text, str(relative.parent)),
                    file_path=path,
                    details=(
                        ("File", relative.name),
                        ("Path", str(path)),
                        ("Size", size_text),
                        ("Summary", summary),
                    ),
                )
            )
        return rows

    @staticmethod
    def _markdown_description(path: Path) -> str:
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                lines = [handle.readline() for _ in range(30)]
        except OSError as error:
            return f"cannot be read: {error}"
        title = ""
        for line in lines:
            text = line.strip()
            if text.startswith("description:"):
                return text.partition(":")[2].strip().strip("\"'") or "(no description)"
            if text.startswith("title:") and not title:
                title = text.partition(":")[2].strip().strip("\"'")
                continue
            if not text or text in {"---", "..."} or text.startswith(("```", "<!--")):
                continue
            text = text.lstrip("#").lstrip(">*- ").strip()
            if text:
                return text[:120]
        return title or "(no description)"

    @staticmethod
    def _titles(store: Path, names: set[str]) -> dict[str, str]:
        """Read titles for legacy session directories so users can recognise them."""
        from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, read_session_metadata

        titles: dict[str, str] = {}
        remaining = set(names)
        if not remaining or not store.is_dir():
            return titles
        try:
            workspaces = [entry for entry in os.scandir(store) if entry.is_dir()]
        except OSError:
            return titles
        for ws_entry in workspaces:
            if not remaining:
                break
            for session_id in tuple(remaining):
                meta_path = Path(ws_entry.path) / session_id / SESSION_METADATA_FILE
                if meta_path.is_file():
                    metadata = read_session_metadata(meta_path, session_id)
                    if metadata is not None and metadata.title:
                        titles[session_id] = metadata.title
                    remaining.discard(session_id)
        return titles

    def _switch(self, host: CommandHost, current: str, target: HarnessTarget) -> None:
        """Load the selected workspace or library harness for ``current``."""
        if host.client.session.id != current:
            raise ValueError("The session changed. Reopen /harness to choose a harness for this session.")
        if self.choices is None:
            host.transcript.notice("Harness selection is unavailable in this window.")
            return
        if not target.directory.is_dir():
            host.transcript.notice(f"That harness folder is gone: `{target.directory}`.")
            return
        changed = self.choices.select(
            current,
            target.label,
            target.directory,
            scope=target.scope,
            name=target.name or target.directory.name,
            read_only=(target.scope == "library"),
        )
        if not changed:
            host.transcript.notice(f"This session already uses `{target.label}`.")
            return
        if target.scope == "library":
            mode = "read-only shared (library)"
        elif self.choices.is_writable(current):
            mode = "writable (lock acquired)"
        else:
            owner = inspect_lock(target.directory, prune_stale=True)
            who = owner.describe() if owner is not None else "another session"
            mode = f"read-only shared (locked by {who})"
        lost = self.choices.store_error
        kept = f" Not persisted ({lost})." if lost else ""
        host.transcript.notice(f"Loaded harness `{target.label}` ({mode}). {self._cost(host)}{kept}")

    def _unload_from_panel(self, host: CommandHost, current: str) -> None:
        if host.client.session.id != current:
            raise ValueError("The session changed. Reopen /harness first.")
        msg = library.unload_harness(self.choices, current, harness_on=bool(host.client.harness))
        host.transcript.notice(msg.replace("\n\n", " "))

    def _toggle_default(self, host: CommandHost, target: HarnessTarget) -> None:
        config = host.client.config
        current_default = read_workspace_default(config)
        scope: HarnessScope = "library" if target.scope == "library" else "workspace"
        name = target.name or target.directory.name
        if current_default is not None and current_default.scope == scope and current_default.name == name:
            clear_workspace_default(config)
            if self.choices is not None:
                self.choices.clear_workspace_default()
            host.transcript.notice(f"Cleared workspace default harness (`{target.label}`).")
            return
        write_workspace_default(config, scope, name)
        if self.choices is not None:
            self.choices.set_workspace_default(target.label, target.directory, scope=scope, name=name)
        host.transcript.notice(f"Set workspace default harness to `{target.label}`.")

    def _delete_from_panel(self, host: CommandHost, current: str, target: HarnessTarget) -> None:
        if target.scope != "workspace":
            host.transcript.notice("Only workspace harnesses can be deleted from `/harness`.")
            return
        name = target.name or target.directory.name
        try:
            delete_workspace_harness(host.client.config, name, session_id=current)
        except (WorkspaceHarnessError, OSError) as error:
            host.transcript.notice(f"Could not delete `{name}`: {error}")
            return
        if self.choices is not None:
            self.choices.on_directory_deleted(target.directory)
        host.transcript.notice(f"Deleted workspace harness `{name}`.")

    @staticmethod
    def _cost(host: CommandHost) -> str:
        if host.client.harness:
            return CACHE_MISS
        return NOT_MOUNTED

    async def _generate(self, host: CommandHost, rest: str, *, ui: CommandUi) -> CommandResult:
        """Prepare a writable workspace harness and ask the model to build tools in it."""
        if host.client.session.locked:
            return CommandResult(message=f"{LOCKED}\n\n{NOT_KEPT}" if rest.strip() else LOCKED)
        requested_name, description = parse_gen_argument(rest)
        _, error = library.prepare_for_gen(host.client.config, self.choices, host.client.session.id, requested_name)
        if error is not None:
            return CommandResult(message=error)
        host.client.use_harness(True)
        asked = description.strip()
        if len(asked) > MAX_DESCRIPTION:
            lost = len(asked) - MAX_DESCRIPTION
            ui.notice(
                f"Your description was cut at {MAX_DESCRIPTION} characters: the last {lost} "
                f"{'character was' if lost == 1 else 'characters were'} not sent."
            )
        if await host.prompt(brief_for(description), shown=shown_for(rest)):
            return CommandResult()
        unsent = f" {NOT_KEPT}" if rest.strip() else ""
        return CommandResult(
            message=(
                "**The harness is on**, but the turn did not start: the window said why, above the composer, for a "
                f"moment. Run `/harness gen` again when it is free.{unsent}"
            )
        )

    def _unload(self, host: CommandHost) -> CommandResult:
        """Unload the active harness for this session and release its write lock."""
        msg = library.unload_harness(
            self.choices,
            host.client.session.id,
            harness_on=bool(host.client.harness),
        )
        return CommandResult(message=msg, notification="Harness unloaded")

    @staticmethod
    def _usage(tried: str = "") -> str:
        said = f"`/harness {tried}` is not a word `/harness` takes." if tried else ""
        return (
            f"{said}\n\n"
            "- `/harness` — browse workspace & library harnesses (Enter load, u unload, d default, x delete)\n"
            "- `/harness new <name> [description]` — create a workspace harness and load it in this session\n"
            "- `/harness gen [--name <name>] [description]` — build tools in the active (or new) workspace harness\n"
            "- `/harness use <name>` — switch this session to a workspace or library harness (`--none`: unload)\n"
            "- `/harness unload` (or `/harness reset`) — unload this session's harness and release its write lock\n"
            "- `/harness default [<name>|--none]` — view, set, or clear this workspace's default harness\n"
            "- `/harness rename <old> <new>` — rename a workspace harness\n"
            "- `/harness delete <name>` — delete a workspace harness\n"
            "- `/harness save <name>` — save the active workspace harness into the global library\n"
            "- `/harness fork <source> <new-name>` — copy a workspace or library harness into this workspace\n"
            "- `/plugins` — enable or disable the harness plugin (`harness.jit`)"
        ).strip()
