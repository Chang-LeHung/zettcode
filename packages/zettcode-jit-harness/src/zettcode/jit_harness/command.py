"""The ``/harness`` command: the just-in-time harness's state, the switch, and the tools a session keeps.

The command used to live with the shell's own commands, which meant the screen it opens belonged to one distribution
and the command to another. Both are here now: the part owns what it shows and the way to see it. It is written
against the plugin contract — the context and the result — so the panel is drawn without the
application, and the SDK is only what ``host.client`` is typed as.

``/harness`` with nothing after it opens the session picker: every session with a harness, the current one first and
selected; Enter borrows that session's harness for the current conversation, and the current row returns to its own.
``gen`` turns the harness on and asks the model, as one
ordinary turn, to build a small tool for this workspace — the rest of the line, if there is any, is what the reader
wants built and is handed on as a requirement rather than as advice; ``reset`` turns it off again so later requests
have none of its tools, and deletes nothing. Both words act on the switch and on the harness folder alone: the
workspace's own files are never touched, and the repositories live under ``config.harness_dir``, not in the project.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.engine.harness_paths import existing_session_path, session_directory
from zettcode.plugin_api.commands import BusyPolicy, CommandContext, CommandResult
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.tui.render import truncate

from .brief import (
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
    split_argument,
)
from .page import HarnessPage, HarnessTarget, TableRow, TableView
from .selection import HARNESS_CHOICES, HarnessChoice, HarnessChoices

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.engine.plugins.context import PluginContext
    from zettcode.plugin_api.commands import CommandHost, CommandUi

#: Said when a turn this reader asked for did not start and they had written something: the line never went out, and a
#: reader who pasted a paragraph has to be told that rather than find out by looking. The draft is in the composer's
#: history, so one Up brings it back.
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
    """Return this session's harness folder — the one the panel lists and ``reset`` names rather than empties."""
    return session_directory(host.client.config, host.client.session.id)


def shown_for(description: str) -> str:
    """Return what the transcript draws for the turn: the command, on one row, shortened when it is long.

    One line on purpose, not because a conversation row cannot hold more — a row with line breaks is drawn with them.
    A description pasted with its own breaks would otherwise fill the screen, and the model reads it verbatim further
    down anyway, so the breaks become single spaces here. The budget is columns, not characters: a row of 120 Chinese
    characters is 240 columns, and the framework's own `truncate` is what knows the difference.
    """
    asked = description.strip().replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    line = f"/harness gen {asked}" if asked else "/harness gen"
    return truncate(line, MAX_SHOWN)


class HarnessCommand(TuiPlugin):
    """``/harness``: what the harness is doing now, and the two words that change it."""

    name = "harness-command"
    description = (
        "the just-in-time harness: /harness (the panel), gen [what you want] (build tools), reset (switch back)"
    )

    def __init__(self) -> None:
        self.choices: HarnessChoices | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Register a browsable panel and subcommands that require an idle shell."""
        if ctx.tui is None:
            return
        self.choices = ctx.find(HARNESS_CHOICES, HarnessChoices)
        ctx.tui.register_command(
            "harness",
            "the just-in-time harness: the panel, and the words that turn it on or hand it back",
            self.harness,
            when_busy=self._busy_policy,
            subcommands=SUBCOMMANDS,
        )

    @staticmethod
    def _busy_policy(argument: str) -> BusyPolicy:
        word, _ = split_argument(argument)
        return "refuse" if word else "now"

    async def harness(self, context: CommandContext) -> CommandResult:
        """Dispatch on the word after the command.

        No word opens the read-only panel; ``gen`` and ``reset`` are the two things a reader may do here. Anything
        else — including the ``on`` and ``off`` this command used to take — is answered with the words it does take,
        rather than changing the harness behind a typo. ``gen`` takes the rest of the line as the reader's own
        description of what they want built; ``reset`` takes nothing after the word, because there is nothing to say
        about a switch.
        """
        host = context.require_host()
        word, rest = split_argument(context.argument)
        if not word:
            return await self._panel(host)
        if word == "gen":
            return await self._generate(host, rest, ui=context.ui)
        if word == "reset":
            if rest:
                return CommandResult(message=f"`/harness reset` takes nothing after it.\n\n{self._usage()}")
            return self._reset(host)
        if word in {"use", "save", "fork"}:
            return self._library_word(host, word, rest)
        return CommandResult(message=self._usage(tried=word))

    def _library_word(self, host: CommandHost, word: str, rest: str) -> CommandResult:
        """Run ``use``, ``save`` or ``fork``: they change which folder the next request works in, or copy one."""
        from . import library

        config = host.client.config
        if word == "use":
            message = library.use(config, self.choices, rest, harness_on=bool(host.client.harness))
        elif word == "save":
            message = library.save(config, self.choices, host.client.session.id, rest)
        else:
            message = library.fork(config, rest)
        return CommandResult(message=message)

    async def _panel(self, host: CommandHost) -> CommandResult:
        """Open the picker over every harness directory under the configured harness root.

        The current session is always a row, even before it has a folder; Enter on another row borrows that directory,
        and Enter on the current row returns to the session's own. Directories are grouped by workspace when they are
        one level down, and legacy session directories are still rows. The panel reads the tree, never imports a
        plugin, and never moves a folder.
        """
        current = host.client.session.id
        config = host.client.config
        current_directory = existing_session_path(config, current)
        root = config.harness_dir
        choice = self.choices.effective(current) if self.choices is not None else None
        effective_directory = choice.directory if choice is not None else current_directory
        current_title, rows, tools, files = await asyncio.gather(
            asyncio.to_thread(lambda: getattr(host.client.session, "title", None)),
            asyncio.to_thread(
                self._session_rows,
                current,
                None,
                current_directory,
                root,
                choice,
                config.store,
            ),
            asyncio.to_thread(self._tool_rows, host, current, effective_directory),
            asyncio.to_thread(self._file_rows, effective_directory),
        )
        if current_title:
            rows = self._apply_current_title(rows, current, current_title)
        state = "on" if host.client.harness else "off"
        page = HarnessPage(
            state=state,
            directory=root,
            active_label=choice.label if choice is not None else "",
            views=(
                TableView(
                    "Harnesses",
                    ("SESSION", "TITLE", "REPOSITORY", "DESCRIPTION"),
                    rows,
                    "accent = current session · enter borrow · esc close",
                    kind="harnesses",
                    empty_message="No session harnesses found yet.",
                ),
                TableView(
                    "Tools",
                    ("TOOL", "SOURCE", "STATUS", "DESCRIPTION"),
                    tools,
                    "accent = active · error colour = banned · esc close",
                    kind="tools",
                    empty_message="No tools available in this harness yet.",
                ),
                TableView(
                    "Files",
                    ("FILE", "DESCRIPTION", "SIZE", "PATH"),
                    files,
                    kind="files",
                    empty_message="No Markdown files in this harness folder yet.",
                ),
            ),
            on_switch=lambda target: host.run_operation("switch harness", lambda: self._switch(host, current, target)),
            on_close=host.close_page,
        )
        return CommandResult(widget=page)

    @staticmethod
    def _apply_current_title(rows: list[TableRow], current: str, title: str) -> list[TableRow]:
        """Fill in the live session's title on current-session rows when it was fetched in parallel."""
        updated: list[TableRow] = []
        for row in rows:
            if row.current and row.cells[0] == current and not row.cells[1]:
                target = (
                    HarnessTarget(HarnessCommand._session_label(current, title), row.target.directory)
                    if row.target is not None
                    else None
                )
                details = tuple(("Title", title) if k == "Title" and not v else (k, v) for k, v in row.details)
                updated.append(
                    TableRow(
                        target,
                        (row.cells[0], title, row.cells[2], row.cells[3]),
                        current=row.current,
                        danger=row.danger,
                        file_path=row.file_path,
                        details=details,
                    )
                )
            else:
                updated.append(row)
        return updated

    @classmethod
    def _session_rows(
        cls,
        current: str,
        current_title: str | None,
        current_directory: Path,
        root: Path,
        choice: HarnessChoice | None,
        store: Path,
    ) -> list[TableRow]:
        """Scan the harness tree off the event loop, one row per repository."""
        harnesses = cls._all_harnesses(root)
        hints = {directory.name: workspace for directory, workspace in harnesses if workspace}
        titles = cls._titles(store, {current, *(directory.name for directory, _ in harnesses)}, hints=hints)
        current_label = cls._session_label(current, current_title)
        current_target = HarnessTarget(current_label, current_directory)
        current_title = current_title or ""
        if choice is not None:
            rows = [
                TableRow(
                    current_target,
                    (current, current_title, "", f"using {choice.label}"),
                    True,
                    details=(
                        ("Session", current),
                        ("Title", current_title),
                        ("Status", f"Borrowing {choice.label}"),
                        ("Directory", str(current_directory)),
                    ),
                )
            ]
        else:
            rows = cls._repo_rows(current_directory, current_target, current, current_title, current=True)
            if not rows:
                rows = [
                    TableRow(
                        current_target,
                        (current, current_title, "", "No harness yet"),
                        True,
                        details=(
                            ("Session", current),
                            ("Title", current_title),
                            ("Directory", str(current_directory)),
                            ("Status", "No harness yet"),
                        ),
                    )
                ]
        seen = {current_directory.resolve()}
        for directory, workspace in harnesses:
            try:
                if directory.resolve() in seen:
                    continue
            except OSError:
                continue
            title = titles.get(directory.name, "")
            label = cls._session_label(directory.name, title)
            if workspace:
                label = f"{workspace}/{label}"
            target = HarnessTarget(label, directory)
            detail_prefix = "" if choice is None or choice.directory != directory else " · in use"
            found = cls._repo_rows(directory, target, directory.name, title)
            if not found:
                found = [
                    TableRow(
                        target,
                        (directory.name, title, "", f"No repositories yet{detail_prefix}"),
                        details=(
                            ("Session", directory.name),
                            ("Title", title),
                            ("Directory", str(directory)),
                            ("Status", f"No repositories yet{detail_prefix}"),
                        ),
                    )
                ]
            elif detail_prefix:
                found = [
                    TableRow(
                        row.target,
                        (*row.cells[:3], f"{row.cells[3]}{detail_prefix}"),
                        current=row.current,
                        danger=row.danger,
                        details=(*row.details, ("Borrowed", "In use by current session")),
                    )
                    for row in found
                ]
            rows.extend(found)
        return rows

    @classmethod
    def _repo_rows(
        cls, directory: Path, target: HarnessTarget, session: str, title: str, *, current: bool = False
    ) -> list[TableRow]:
        """Return one row per repository, with its manifest description when it has one."""
        from zett_agent.jit_harness import inspect_repository

        if not directory.is_dir():
            return []
        try:
            repositories = sorted(path for path in directory.iterdir() if (path / "__init__.py").is_file())
        except OSError as error:
            return [TableRow(target, (session, title, "", f"cannot be read: {error}"), current)]
        rows: list[TableRow] = []
        for repository in repositories:
            danger = False
            try:
                policy = inspect_repository(repository)
            except OSError as error:
                description = f"cannot be read: {error}"
                danger = True
            else:
                if policy.ok and policy.manifest is not None:
                    description = policy.manifest.description or "(no description)"
                else:
                    description = "cannot load: " + "; ".join(policy.problems)
                    danger = True
            rows.append(
                TableRow(
                    target,
                    (session, title, repository.name, description),
                    current=current,
                    danger=danger,
                    details=(
                        ("Session", session),
                        ("Title", title),
                        ("Repository", repository.name),
                        ("Directory", str(repository)),
                        ("Description", description),
                    ),
                )
            )
        return rows

    @classmethod
    def _tool_rows(cls, host: CommandHost, current: str, directory: Path) -> list[TableRow]:
        """Return request tools now, then the tools in the effective folder's JIT repositories."""
        from zett_agent.jit_harness import inspect_repository

        runtime = getattr(getattr(host, "agent", None), "runtime", None)
        context = getattr(runtime, "context", None)
        offered = tuple(getattr(context, "tools", ()) or ())
        active = {getattr(tool, "name", ""): tool for tool in offered if getattr(tool, "name", "")}
        try:
            repositories = sorted(path for path in directory.iterdir() if (path / "__init__.py").is_file())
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
    def _file_rows(cls, directory: Path) -> list[TableRow]:
        """List the Markdown files under the effective harness folder."""
        if not directory.is_dir():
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
        """Return the first heading, paragraph or front-matter description in a Markdown file."""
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
    def _titles(store: Path, names: set[str], *, hints: dict[str, str] | None = None) -> dict[str, str]:
        """Read titles only for listed sessions, preferring direct workspace hits before scanning."""
        from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, read_session_metadata

        titles: dict[str, str] = {}
        remaining = set(names)
        if hints:
            for session_id, workspace in hints.items():
                if session_id not in remaining:
                    continue
                meta_path = store / workspace / session_id / SESSION_METADATA_FILE
                if meta_path.is_file():
                    metadata = read_session_metadata(meta_path, session_id)
                    if metadata is not None and metadata.title:
                        titles[session_id] = metadata.title
                    remaining.discard(session_id)
        if not remaining:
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

    @staticmethod
    def _session_label(session_id: str, title: str | None) -> str:
        """Return the two facts a row needs: the session id and its title, when they differ."""
        return f"{session_id} · {title}" if title and title != session_id else session_id

    @classmethod
    def _all_harnesses(cls, root: Path) -> list[tuple[Path, str]]:
        """Return every listed session directory under ``root`` and its workspace name, if any.

        A session is recognised by a repository directly inside it. An empty legacy folder is not distinguishable
        from an empty workspace, so it is not a row until it has a repository.
        """
        if not root.is_dir():
            return []
        found: list[tuple[Path, str]] = []
        try:
            children = sorted(root.iterdir(), key=lambda path: path.name)
        except OSError:
            return []
        for child in children:
            if not child.is_dir():
                continue
            try:
                direct = [path for path in child.iterdir() if path.is_dir() and (path / "__init__.py").is_file()]
            except OSError:
                continue
            if direct:
                # A legacy session directory sits directly under the harness root.
                found.append((child, ""))
                continue
            try:
                sessions = [path for path in child.iterdir() if path.is_dir() and not path.name.startswith(".")]
            except OSError:
                continue
            for session in sessions:
                found.append((session, child.name))
        return found

    def _switch(self, host: CommandHost, current: str, target: HarnessTarget) -> None:
        """Borrow the selected harness or return it, only for the session that opened the panel."""
        if host.client.session.id != current:
            raise ValueError("The session changed. Reopen /harness to choose a harness for this session.")
        if target.directory == existing_session_path(host.client.config, current):
            if self.choices is not None and self.choices.clear(current):
                default = self.choices.default
                back = f"the harness every session uses ({default.label})" if default else "this session's own harness"
                lost = self.choices.store_error
                kept = (
                    f" The record could not be removed, so a resumed conversation borrows again ({lost})."
                    if lost
                    else ""
                )
                host.transcript.notice(f"Back to {back}. {self._cost(host)}{kept}")
            elif self.choices is not None and self.choices.default is not None:
                host.transcript.notice(
                    f"This session works in the shared harness `{self.choices.default.label}`, not its own. "
                    "`/harness use --none` gives every session its own back."
                )
            return
        if self.choices is None:
            host.transcript.notice("Harness borrowing is unavailable in this window.")
            return
        if not target.directory.is_dir():
            host.transcript.notice(f"That harness folder is gone: `{target.directory}`.")
            return
        if self.choices.select(current, target.label, target.directory):
            lost = self.choices.store_error
            kept = f" It will not be remembered when this conversation is resumed ({lost})." if lost else ""
            host.transcript.notice(f"Borrowed the harness of {target.label}. {self._cost(host)}{kept}")

    @staticmethod
    def _cost(host: CommandHost) -> str:
        """Return what a switch costs the next request: with the harness off, nothing is mounted yet."""
        if host.client.harness:
            return CACHE_MISS
        return NOT_MOUNTED

    async def _generate(self, host: CommandHost, description: str, *, ui: CommandUi) -> CommandResult:
        """Turn the harness on and hand the model the brief, as one ordinary turn of this conversation.

        The switch goes first: the turn mounts the harness's tools when it starts, so a prompt sent before the switch
        moved would be the one request that cannot build anything. The session is asked for before that: a turn cannot
        start in a session another process holds, and turning the switch on for a run that then does nothing is a
        change nobody asked for. The turn is awaited here, the way ``/code-review`` awaits its own, because the row it
        draws is the command's answer and the slot stays the command's until it ends.

        ``description`` is what the reader typed after ``gen``, kept as they typed it: it is handed to the model after
        the brief, marked as a requirement, and what the transcript shows is the command with it rather than the brief.
        """
        if host.client.session.locked:
            return CommandResult(message=f"{LOCKED}\n\n{NOT_KEPT}" if description.strip() else LOCKED)
        host.client.use_harness(True)
        asked = description.strip()
        if len(asked) > MAX_DESCRIPTION:
            # Said before the turn, not after it: a reader who pasted 6,000 characters has to know that the last 2,000
            # are not going out before the model builds anything, and the model is told the same in the brief.
            lost = len(asked) - MAX_DESCRIPTION
            ui.notice(
                f"Your description was cut at {MAX_DESCRIPTION} characters: the last {lost} "
                f"{'character was' if lost == 1 else 'characters were'} not sent."
            )
        if await host.prompt(brief_for(description), shown=shown_for(description)):
            return CommandResult()
        unsent = f" {NOT_KEPT}" if description.strip() else ""
        return CommandResult(
            message=(
                "**The harness is on**, but the turn did not start: the window said why, above the composer, for a "
                f"moment. Run `/harness gen` again when it is free.{unsent}"
            )
        )

    def _reset(self, host: CommandHost) -> CommandResult:
        """Turn the just-in-time harness off, and leave everything it wrote where it is.

        ``/harness reset`` means what the reader said when they asked for it: no more just-in-time harness — later
        requests have none of its tools, which is what the framework ships before a reader asks for one. Nothing is
        deleted: the folder this session's tools live in is the model's work, and a command whose job is to flip a
        switch does not get to throw it away. The path is named, and whether it is there at all, so a reader who does
        want it gone knows exactly what to remove.
        """
        was_on = bool(host.client.harness)
        host.client.use_harness(False)
        current = host.client.session.id
        choice = self.choices.effective(current) if self.choices is not None else None
        directory = choice.directory if choice is not None else directory_of(host)
        if choice is None:
            borrowed = ""
        elif self.choices is not None and self.choices.target(current) is None:
            borrowed = f" It is the harness every session uses (`{choice.label}`)."
        else:
            borrowed = f" It is borrowed from `{choice.label}`."
        if directory.is_dir():
            kept = (
                f"Nothing was deleted: the folder this session's tools live in is still there (`{directory}`).{borrowed} "
                "Remove it yourself if you want them gone — on Windows close ZettCode first, because the harness's "
                "child process works in there — or run `/harness gen` to build on them."
            )
        elif directory.exists() or directory.is_symlink():
            kept = (
                f"Nothing was deleted: `{directory}` is there but is not a folder, so it was left as it is.{borrowed} "
                "`/harness gen` cannot make the folder while that is in the way: move it aside first."
            )
        else:
            kept = (
                f"Nothing was deleted: there is no folder at `{directory}`, so there is nothing here to remove.{borrowed} "
                "`/harness gen` builds one when you want it."
            )
        cost = f"\n\n{CACHE_MISS}" if was_on else ""
        return CommandResult(
            message=f"**Harness is off for this run**: later requests have none of its tools.\n\n{kept}{cost}",
            notification="Harness reset",
        )

    @staticmethod
    def _usage(tried: str = "") -> str:
        """Return the words ``/harness`` takes, for a reader who typed another one.

        Two layers are named, because they are easy to confuse: the switch is this run's — every session in this
        window sees it — while the folder the panel and ``reset`` name belongs to one session, and neither word deletes
        it. ``/plugins`` is what a run starts with.
        """
        said = f"`/harness {tried}` is not a word `/harness` takes." if tried else ""
        return (
            f"{said}\n\n"
            "- `/harness` — every session's harness; Enter borrows the selected one, and the current row returns to its own\n"
            "- `/harness gen [description]` — turn it on (for this run) and have tools built; anything you write after\n"
            "  the word says what you want, and the model is told to treat it as a requirement\n"
            "- `/harness reset` — turn it off (for this run), so later requests have none of its tools; what this\n"
            "  session wrote stays where it is\n"
            "- `/harness use <name>` — share a library harness with every session (`--none`: each its own)\n"
            "- `/harness save <name>` — keep this session's harness in the library\n"
            "- `/harness fork <name> <new name>` — copy a library harness to change on its own\n"
            "- `/plugins` — whether a run starts with it on, from `harness.jit`"
        ).strip()
