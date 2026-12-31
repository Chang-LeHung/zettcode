"""Terminal ``/harness`` command and tabbed browser page tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.jit_harness.brief import CACHE_MISS, NOT_MOUNTED
from zettcode.plugin_api.commands import CommandResult


class _Switch:
    """The bit of the SDK client ``/harness`` reads: the config, the session, the switch and one turn's worth of SDK."""

    def __init__(
        self, config: ZettCodeConfig, *, harness: bool = False, started: bool = True, locked: bool = False
    ) -> None:
        self.config = config
        self.session = type("Session", (), {"id": "mine", "locked": locked})()
        self.sessions = type(
            "Sessions",
            (),
            {
                "list": lambda _self, *, limit=1000: _stored(),
            },
        )()
        self.harness = harness
        self.started = started
        #: What happened, in the order the command made it happen: the switch, the notice it wrote, or the turn.
        self.events: list[str] = []
        self.switched: list[bool] = []

    def use_harness(self, on: bool) -> bool:
        self.switched.append(on)
        self.events.append(f"switch:{bool(on)}")
        self.harness = bool(on)
        return self.harness


async def _stored():
    """The session store the picker reads: the current session and one other with a harness."""
    return [
        type("Info", (), {"id": "mine", "title": "Mine"})(),
        type("Info", (), {"id": "other", "title": "Other"})(),
    ]


class _Shell:
    """The shell a command runs against: the client, the turn it may start, and the page it may close."""

    def __init__(self, client: _Switch) -> None:
        self.client = client
        self.ui = _Ui(client.events)
        self.transcript = self.ui
        self.prompts: list[tuple[str, str | None]] = []
        self.closed = 0
        self.busy = False
        self.selected: list[str] = []

    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        self.client.events.append("prompt")
        self.prompts.append((text, shown))
        return self.client.started

    def close_page(self) -> None:
        self.closed += 1

    def select_session(self, session_id: str) -> None:
        self.selected.append(session_id)

    def run_operation(self, label, operation) -> None:
        if self.busy:
            return
        self.close_page()
        assert operation() is None, "harness switching is synchronous"


class _Ui:
    """The surfaces a command may write to, recording what reached them — and when, next to the turns."""

    def __init__(self, events: list[str] | None = None) -> None:
        self.notices: list[str] = []
        self.messages: list[str] = []
        #: Shared with the fake client, so a notice and a turn are ordered against each other.
        self.events = events if events is not None else []

    def markdown(self, text: str) -> None:
        self.messages.append(text)

    def notice(self, text: str) -> None:
        self.notices.append(text)
        self.events.append("notice")

    def error(self, text: str) -> None: ...

    def notify(self, text: str, *, level: str = "info") -> None: ...


def _configured(tmp_path: Path) -> ZettCodeConfig:
    """Return a config whose harness folder and session store are both under the test's directory."""
    (tmp_path / "work").mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=tmp_path / "work",
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )


def _page(result: CommandResult):
    """Return the page from either a full-screen result or an overlay-wrapped one."""
    widget = result.widget
    return widget.slots[0].widget if hasattr(widget, "slots") else widget


async def _run(argument: str, client: _Switch, choices: object | None = None) -> tuple[CommandResult, _Shell]:
    """Run ``/harness`` with ``argument`` and return what it answered, beside the shell it answered through.

    What the command wrote to the reader's surfaces is on ``shell.ui``, so a test can read a notice as well as a result.
    """
    from zettcode.jit_harness_tui.command import HarnessCommand
    from zettcode.plugin_api.commands import CommandContext

    shell = _Shell(client)
    context = CommandContext(argument=argument, ui=shell.ui, host=shell)  # type: ignore[arg-type]
    command = HarnessCommand()
    command.choices = choices  # type: ignore[assignment]
    return await command.harness(context), shell


async def test_the_command_is_offered_with_the_two_words_it_takes():
    """The menu offers ``gen`` and ``reset`` behind an extra Enter, and the policy for a running request is ``refuse``."""
    from types import SimpleNamespace

    from zettcode.jit_harness_tui.command import HarnessCommand

    class Tui:
        def __init__(self) -> None:
            self.registered: list[SimpleNamespace] = []

        def register_command(self, name, description, handler, *, when_busy="refuse", subcommands=()):
            self.registered.append(
                SimpleNamespace(name=name, handler=handler, when_busy=when_busy, subcommands=tuple(subcommands))
            )

    class Context:
        def __init__(self, *, with_choices: bool = True) -> None:
            self.tui = Tui()
            self._with_choices = with_choices

        def find(self, name, _kind):
            from zettcode.jit_harness.selection import HARNESS_CHOICES, HarnessChoices
            from zettcode.plugin_api.host import HOST_LINK, HostLink

            if name == HOST_LINK:
                return HostLink()
            if name == HARNESS_CHOICES and self._with_choices:
                return HarnessChoices(Path("."))
            return None

    # When the headless `harness` plugin is disabled (HARNESS_CHOICES absent), /harness must not register.
    disabled_context = Context(with_choices=False)
    HarnessCommand().activate(disabled_context)  # type: ignore[arg-type]
    assert disabled_context.tui.registered == []

    context = Context(with_choices=True)
    HarnessCommand().activate(context)  # type: ignore[arg-type]

    (command,) = context.tui.registered
    assert command.name == "harness"
    assert command.when_busy("") == "now"
    for argument in ("gen a tool", "reset", "use notes", "save notes", "fork notes mine"):
        assert command.when_busy(argument) == "refuse"
    assert [word.name for word in command.subcommands] == [
        "new",
        "gen",
        "use",
        "unload",
        "reset",
        "default",
        "rename",
        "delete",
        "save",
        "fork",
    ]
    assert all(word.needs_more for word in command.subcommands), (
        "a menu Enter on the word must not spend a turn or flip the switch by itself"
    )


async def test_every_word_the_menu_offers_is_one_the_command_runs(tmp_path: Path):
    """A word added to the menu but not to the dispatch would be offered and then answered with the usage."""
    from zettcode.jit_harness_tui.command import SUBCOMMANDS

    for word in SUBCOMMANDS:
        result, _ = await _run(word.name, _Switch(_configured(tmp_path)))
        assert "is not a word" not in result.message, f"the menu offers {word.name} but the command does not run it"


def test_the_page_tabs_to_tools_and_marks_banned_and_active_rows(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView
    from zettcode.tui import KeyEvent

    target = HarnessTarget("mine", tmp_path / "mine")
    page = HarnessPage(
        state="on",
        directory=tmp_path / "harness",
        views=(
            TableView("Harnesses", ("SESSION", "TITLE", "REPOSITORY", "DESCRIPTION"), []),
            TableView(
                "Tools",
                ("TOOL", "SOURCE", "STATUS", "DESCRIPTION"),
                [
                    TableRow(target, ("bad_tool", "jit/kit", "banned", "not allowed"), danger=True),
                    TableRow(target, ("read", "base", "active", "read a file"), current=True),
                    TableRow(target, ("later", "jit/kit", "available", "not loaded")),
                ],
            ),
        ),
        on_switch=lambda _target: None,
        on_close=lambda: None,
    )

    page.capture_event(KeyEvent(key="tab"), object())  # type: ignore[arg-type]

    assert page.title.startswith("Tools")
    assert [item.danger for item in page.list.items] == [True, False, False]
    assert [item.current for item in page.list.items] == [False, True, False]
    from zettcode.tui import DARK, Canvas, Rect

    canvas = Canvas(80, 14)
    page.layout(Rect(0, 0, 80, 14))
    page.render(canvas)
    header_line = "".join(cell.character for cell in canvas.cells[1])
    assert "Harness" in header_line and "Harnesses 0" in header_line and "Tools 3" in header_line
    assert "● on" in header_line
    tools_col = header_line.index("Tools 3")
    assert canvas.cells[1][tools_col].style.background == DARK.selection
    assert canvas.cells[1][tools_col].style.foreground == DARK.text
    assert canvas.cells[1][tools_col].style.bold is True


def test_harness_page_supports_arrows_mouse_tabs_filter_and_previews(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView
    from zettcode.tui.testing import Harness

    doc = tmp_path / "notes.md"
    doc.write_text("# Guide\n\nHelpful **notes** for the harness.\n", encoding="utf-8")
    target = HarnessTarget("mine", tmp_path / "mine")
    closed: list[int] = []
    page = HarnessPage(
        state="on",
        directory=tmp_path / "harness",
        active_label="other-session",
        views=(
            TableView(
                "Harnesses",
                ("SESSION", "TITLE", "REPOSITORY", "DESCRIPTION"),
                [
                    TableRow(
                        target,
                        ("mine", "My Session", "kit", "small helpers"),
                        current=True,
                        details=(("Session", "mine"), ("Directory", str(tmp_path / "mine"))),
                    ),
                    TableRow(
                        HarnessTarget("other", tmp_path / "other"),
                        ("other", "Other Session", "ops", "ops tools"),
                    ),
                ],
                kind="harnesses",
            ),
            TableView(
                "Tools",
                ("TOOL", "SOURCE", "STATUS", "DESCRIPTION"),
                [
                    TableRow(
                        None,
                        ("search_docs", "jit/kit", "active", "Search project docs quickly"),
                        current=True,
                    ),
                ],
                kind="tools",
            ),
            TableView(
                "Files",
                ("FILE", "DESCRIPTION", "SIZE", "PATH"),
                [TableRow(None, ("notes.md", "Guide", "39 B", "."), file_path=doc)],
                kind="files",
            ),
        ),
        on_switch=lambda _target: None,
        on_close=lambda: closed.append(1),
    )

    drive = Harness(page, width=90, height=16)
    text = drive.text()
    assert "active other-session" in text
    assert "Harnesses 2" in text and "Tools 1" in text and "Files 1" in text

    # Filter the Harnesses tab with '/', confirm with Enter, clear with Esc before closing.
    drive.write("/ops")
    drive.press("enter")
    assert len(page.list.items) == 1 and "ops tools" in drive.text()
    drive.press("escape")
    assert len(page.list.items) == 2 and closed == []

    # Open inline details on Harnesses with 'i' and return with Esc.
    drive.write("i")
    detail_text = drive.text()
    assert "Directory" in detail_text and "mine" in detail_text
    drive.press("escape")
    assert "Harnesses 2" in drive.text()

    # Arrow right switches to Tools; Enter previews tool details without borrowing.
    drive.press("right")
    assert page.index == 1
    drive.press("enter")
    assert "Search project docs quickly" in drive.text()
    drive.press("escape")

    # Click the Files tab pill; Enter renders the Markdown file content.
    header_line = drive.text().splitlines()[1]
    files_col = header_line.index("Files 1")
    drive.click(files_col + 1, 1)
    assert page.index == 2
    drive.press("enter")
    preview = drive.text()
    assert "Guide" in preview and "Helpful notes for the harness." in preview
    drive.press("escape")
    assert "Files 1" in drive.text()

    # Escape with no filter or preview closes the page.
    drive.press("escape")
    assert closed == [1]


def test_harness_page_preview_scroll_ansi_sanitization_and_search_edges(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView
    from zettcode.tui.testing import Harness

    long_lines = "\n".join(f"Line {i:02d} \x1b[31mred\x1b[0m" for i in range(40))
    doc = tmp_path / "long.md"
    doc.write_text(f"# Heading\n\n{long_lines}\n", encoding="utf-8")
    page = HarnessPage(
        state="on",
        directory=tmp_path / "harness",
        views=(
            TableView(
                "Harnesses",
                ("SESSION", "TITLE", "REPOSITORY", "DESCRIPTION"),
                [
                    TableRow(HarnessTarget("a", tmp_path / "a"), ("alpha", "First\nRow", "kit", "\x1b[2Jone two")),
                    TableRow(HarnessTarget("b", tmp_path / "b"), ("beta", "Second", "ops", "alpha beta")),
                ],
                kind="harnesses",
            ),
            TableView(
                "Files",
                ("FILE", "DESCRIPTION", "SIZE", "PATH"),
                [TableRow(None, ("long.md", "Heading", "500 B", "."), file_path=doc)],
                kind="files",
            ),
        ),
        on_switch=lambda _target: None,
        on_close=lambda: None,
    )

    drive = Harness(page, width=80, height=12)
    assert "[2J" not in drive.text()

    # Search with KeyEvent(space) for multi-word matching, arrow move while searching, and tab click exit.
    drive.write("/alpha")
    drive.press("space")
    drive.write("beta")
    assert len(page.list.items) == 1 and "beta" in drive.text()
    drive.press("escape")
    drive.write("/")
    drive.press("down")
    assert page.list.selected == 1
    header_line = drive.text().splitlines()[1]
    files_col = header_line.index("Files 1")
    drive.click(files_col + 1, 1)
    assert page.index == 1 and not page._searching

    # Open Markdown preview: ANSI is stripped and keyboard scroll (down/page_down/end/home) works.
    drive.press("enter")
    first_view = drive.text()
    assert "[31m" not in first_view and "Line 00 red" in first_view
    assert page._preview is not None and page._preview.widget.parent is page
    drive.press("down")
    drive.press("page_down")
    assert "Line 00 red" not in drive.text()
    drive.press("end")
    assert "Line 39 red" in drive.text()
    drive.press("home")
    assert "Line 00 red" in drive.text()
    drive.press("escape")

    # Short & narrow terminal sizes render cleanly without colliding rows.
    for w, h in ((22, 4), (24, 5), (40, 6)):
        drive.resize(w, h)
        assert drive.text()


async def test_harness_file_preview_async_load_requests_app_repaint(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, TableRow, TableView
    from zettcode.tui.testing import Harness

    doc = tmp_path / "guide.md"
    doc.write_text("# Async Guide\n\nLoaded cleanly.\n", encoding="utf-8")
    page = HarnessPage(
        state="on",
        directory=tmp_path,
        views=(
            TableView(
                "Files",
                ("FILE", "DESCRIPTION", "SIZE", "PATH"),
                [TableRow(None, ("guide.md", "Async Guide", "32 B", "."), file_path=doc)],
                kind="files",
            ),
        ),
        on_switch=lambda _target: None,
        on_close=lambda: None,
    )
    drive = Harness(page, width=80, height=12)
    repaints = 0
    original_invalidate = drive.app.invalidate

    def count_repaint() -> None:
        nonlocal repaints
        repaints += 1
        original_invalidate()

    drive.app.invalidate = count_repaint  # type: ignore[method-assign]
    drive.press("enter")
    task = page._preview_load
    assert task is not None
    await task
    assert repaints >= 1
    assert "Loaded cleanly." in drive.text() and "Loading" not in drive.text()


def test_tools_from_the_request_and_the_jit_manifest_are_classified(tmp_path: Path):
    from zettcode.jit_harness_tui.command import HarnessCommand

    repository = tmp_path / "kit"
    repository.mkdir()
    (repository / "__init__.py").write_text("", encoding="utf-8")
    (repository / "MANIFEST").write_text(
        'name = "kit"\nversion = "1"\ndescription = "helpers"\ntools = ["read", "delete"]\n',
        encoding="utf-8",
    )
    (repository / "BAN_TOOLS").write_text("delete\n", encoding="utf-8")
    offered = type("Tool", (), {"name": "read", "description": "read a file"})()
    context = type("Context", (), {"tools": (offered,)})()
    runtime = type("Runtime", (), {"context": context})()
    host = type("Host", (), {"agent": type("Agent", (), {"runtime": runtime})()})()

    rows = HarnessCommand._tool_rows(host, tmp_path)

    assert any(row.cells == ("read", "jit/kit", "active", "helpers") and row.current for row in rows)
    assert not any(row.cells[0] == "read" and row.cells[1] == "request" for row in rows), "no duplicate base row"
    assert any(row.cells[:3] == ("delete", "jit/kit", "banned") and row.danger for row in rows)
    assert all(row.target is None for row in rows), "tool rows are not harness targets"


def test_enter_on_a_tool_or_file_row_keeps_the_page(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView

    switched: list[HarnessTarget] = []
    target = HarnessTarget("mine", tmp_path / "mine")
    page = HarnessPage(
        state="on",
        directory=tmp_path / "harness",
        views=(
            TableView("Harnesses", ("A", "B", "C", "D"), [TableRow(target, ("mine", "", "", ""))]),
            TableView("Tools", ("A", "B", "C", "D"), [TableRow(None, ("read", "request", "active", ""))]),
            TableView("Files", ("A", "B", "C", "D"), [TableRow(None, ("README.md", "markdown", "1 B", ""))]),
        ),
        on_switch=switched.append,
        on_close=lambda: None,
    )

    page._show(1)
    page.list.activate()
    page._show(2)
    page.list.activate()
    page._show(3)

    assert switched == [] and page.index == 0, "only harness rows act, and Tab wraps"


def test_markdown_files_are_listed_with_their_size(tmp_path: Path):
    from zettcode.jit_harness_tui.command import HarnessCommand

    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "README.md").write_text("hello\n", encoding="utf-8")

    (row,) = HarnessCommand._file_rows(tmp_path)

    assert row.cells[:2] == ("README.md", "hello")
    assert row.cells[2] == f"{(tmp_path / 'notes' / 'README.md').stat().st_size:,} B" and row.cells[3] == "notes"
    assert row.target is None


def test_the_harness_page_lists_sessions_and_switches_to_the_selected_one(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView

    switched: list[HarnessTarget] = []
    closed: list[int] = []
    mine = HarnessTarget("mine", tmp_path / "mine")
    other = HarnessTarget("other", tmp_path / "other")
    page = HarnessPage(
        state="on",
        directory=tmp_path / "harness",
        views=(
            TableView(
                "Harnesses",
                ("SESSION", "TITLE", "REPOSITORY", "DESCRIPTION"),
                [
                    TableRow(mine, ("mine", "Mine", "kit", "small helpers")),
                    TableRow(other, ("other", "Other", "notes", "project notes")),
                ],
            ),
        ),
        on_switch=switched.append,
        on_close=lambda: closed.append(1),
    )

    assert [item.value for item in page.list.items] == [mine, other]
    assert page.list.current is not None and page.list.current.value == mine, "the current session is selected first"
    page.list.activate()
    assert switched == [mine] and closed == [], "Enter on the current row is the page's own switch"

    page.list.select(1)
    page.list.activate()
    assert switched == [mine, other], "Enter on another row borrows that harness"


async def test_the_panel_lists_workspace_harnesses_and_loads_on_enter(tmp_path: Path):
    from zettcode.jit_harness.harness_workspace import create_workspace_harness
    from zettcode.jit_harness.selection import HarnessChoices

    config = _configured(tmp_path)
    alpha = create_workspace_harness(config, "alpha", description="Alpha tools")
    beta = create_workspace_harness(config, "beta", description="Beta tools")
    for entry, repository in ((alpha, "kit"), (beta, "notes")):
        (entry.path / repository).mkdir(parents=True)
        (entry.path / repository / "__init__.py").write_text("", encoding="utf-8")
    client = _Switch(config)
    choices = HarnessChoices()

    result, shell = await _run("", client, choices)
    page = _page(result)
    assert [item.value.name for item in page.list.items] == ["alpha", "beta"]

    page.list.activate()
    assert shell.closed == 1
    assert choices.effective("mine") is not None and choices.effective("mine").directory == alpha.path
    assert "Loaded harness `alpha`" in shell.ui.notices[-1]
    assert shell.ui.notices[-1].endswith(NOT_MOUNTED)

    page.list.activate()
    assert "already uses `alpha`" in shell.ui.notices[-1]

    page.list.select(1)
    shell.busy = True
    page.list.activate()
    assert choices.effective("mine").directory == alpha.path

    shell.busy = False
    client.harness = True
    page.list.activate()
    assert choices.effective("mine").directory == beta.path
    assert shell.ui.notices[-1].endswith(CACHE_MISS)
    choices.release_all_locks()


async def test_the_panel_says_when_the_chosen_folder_is_gone(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import harness_root
    from zettcode.jit_harness.selection import HarnessChoices

    config = _configured(tmp_path)
    other = harness_root(config) / "other"
    (other / "notes").mkdir(parents=True)
    (other / "notes" / "__init__.py").write_text("", encoding="utf-8")
    client = _Switch(config)
    result, shell = await _run("", client, HarnessChoices())
    page = _page(result)
    other.joinpath("notes", "__init__.py").unlink()
    other.joinpath("notes").rmdir()
    other.rmdir()

    page.list.select(
        next(
            index
            for index, item in enumerate(page.list.items)
            if item.value is not None and item.value.directory == other
        )
    )
    page.list.activate()

    assert shell.closed == 1 and any("folder is gone" in notice for notice in shell.ui.notices)


async def test_harness_alone_opens_the_panel_and_changes_nothing(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage

    client = _Switch(_configured(tmp_path))

    result, shell = await _run("", client)

    assert isinstance(result.widget, HarnessPage), "the picker takes the whole screen"
    page = _page(result)
    assert page.list.items == (), "no workspace or library harnesses exist yet"
    assert result.message == ""
    assert client.switched == [] and shell.prompts == [], "looking at the harness is not touching it"


async def test_the_panel_lists_workspace_and_library_harnesses_scoped_to_workspace(tmp_path: Path):
    from zettcode.jit_harness.harness_workspace import create_workspace_harness

    config = _configured(tmp_path)
    ws_entry = create_workspace_harness(config, "ws-kit")
    lib_dir = _library_entry(config, "todos")
    other_ws = config.harness_dir / "other-workspace-1234abcd" / "someone" / "kit"
    other_ws.mkdir(parents=True)
    (other_ws / "__init__.py").write_text("", encoding="utf-8")

    result, _ = await _run("", _Switch(config))
    page = _page(result)
    dirs = [item.value.directory for item in page.list.items if item.value is not None]
    assert ws_entry.path in dirs
    assert lib_dir in dirs
    assert other_ws.parent not in dirs


async def test_a_legacy_session_row_shows_its_original_title(tmp_path: Path):
    from datetime import datetime, timezone

    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, SessionMetadata, write_session_metadata
    from zettcode.jit_harness.harness_paths import harness_root

    config = _configured(tmp_path)
    legacy_id = "s-deadbeef1234"
    other = harness_root(config) / legacy_id
    (other / "notes").mkdir(parents=True)
    (other / "notes" / "__init__.py").write_text("", encoding="utf-8")
    stored = config.store / "workspace" / legacy_id
    stored.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    write_session_metadata(
        stored / SESSION_METADATA_FILE,
        SessionMetadata(session_id=legacy_id, created_at=now, updated_at=now, title="Write docs"),
    )

    result, _ = await _run("", _Switch(config))
    page = _page(result)
    row = next(item for item in page.list.items if item.value is not None and item.value.directory == other)
    assert legacy_id in row.label and "notes" in row.label and "Write docs" in row.description


async def test_a_harness_folder_without_a_stored_session_is_still_listed(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import harness_root

    config = _configured(tmp_path)
    gone = harness_root(config) / "gone"
    (gone / "old").mkdir(parents=True)
    (gone / "old" / "__init__.py").write_text("", encoding="utf-8")
    result, _ = await _run("", _Switch(config))
    page = _page(result)
    row = next(item for item in page.list.items if item.value is not None and item.value.directory == gone)
    assert row.value.directory == gone, "the folder is a harness whether or not its session is in the store"


async def test_the_panel_does_not_list_sessions_through_sessions_list(tmp_path: Path):
    client = _Switch(_configured(tmp_path))

    async def broken(*_args, **_kwargs):
        raise RuntimeError

    client.sessions = type("Sessions", (), {"list": broken})()

    result, _ = await _run("", client)
    assert result.widget is not None, "scanning the harness tree does not depend on a session-store call"


async def test_the_panel_loads_workspace_harness_and_unloads_with_u(tmp_path: Path):
    from zettcode.jit_harness.harness_paths import harness_root
    from zettcode.jit_harness.selection import HarnessChoices
    from zettcode.tui import TextEvent

    config = _configured(tmp_path)
    other_dir = harness_root(config) / "other"
    (other_dir / "notes").mkdir(parents=True)
    (other_dir / "notes" / "__init__.py").write_text("", encoding="utf-8")
    choices = HarnessChoices()

    result, shell = await _run("", _Switch(config), choices)
    page = _page(result)
    page.list.activate()

    assert choices.effective("mine") is not None and choices.effective("mine").directory == other_dir
    assert shell.closed == 1

    result2, _ = await _run("", _Switch(config), choices)
    page2 = _page(result2)
    page2.capture_event(TextEvent(text="u"), object())  # type: ignore[arg-type]
    assert choices.effective("mine") is None
    choices.release_all_locks()


def test_a_library_harness_is_listed_alongside_workspace_harnesses(tmp_path: Path):
    from zettcode.jit_harness_tui.command import HarnessCommand

    config = _configured(tmp_path)
    entry = _library_entry(config, "todos")

    rows = HarnessCommand._harness_rows(config, "mine", None)

    assert any(
        row.target is not None and row.target.directory == entry and row.target.scope == "library" for row in rows
    )


async def test_unload_and_reset_release_active_harness_without_deleting_files(tmp_path: Path):
    from zettcode.jit_harness.harness_workspace import create_workspace_harness
    from zettcode.jit_harness.selection import HarnessChoices

    config = _configured(tmp_path)
    entry = create_workspace_harness(config, "kit-ws")
    (entry.path / "kit").mkdir(parents=True)
    (entry.path / "kit" / "__init__.py").write_text("print(1)\n", encoding="utf-8")
    choices = HarnessChoices()
    choices.select("mine", "kit-ws", entry.path, scope="workspace", name="kit-ws")
    assert choices.is_writable("mine")

    on, _ = await _run("reset", _Switch(config, harness=True), choices)
    assert choices.effective("mine") is None
    assert not choices.is_writable("mine")
    assert "Unloaded `kit-ws`" in on.message and CACHE_MISS in on.message
    assert (entry.path / "kit" / "__init__.py").read_text(encoding="utf-8") == "print(1)\n"

    again, _ = await _run("unload", _Switch(config, harness=True), choices)
    assert CACHE_MISS not in again.message and "No harness is currently loaded" in again.message


async def test_gen_turns_the_harness_on_first_and_asks_for_one_tool_as_one_turn(tmp_path: Path):
    client = _Switch(_configured(tmp_path))

    result, shell = await _run("gen", client)

    assert client.events == ["switch:True", "prompt"], "the turn mounts the tools, so the switch has to move first"
    (text, shown) = shell.prompts[0]
    assert shown == "/harness gen", "the reader sees the command, not the brief"
    assert "repo_create" in text and "repo_load" in text, (
        "the brief names the tools that build and check the repository"
    )
    assert "Do not change the workspace" in text, "a tool is built in the harness's folder, never in the project"
    assert result.message == "" and result.widget is None, "the turn is the answer"


async def test_gen_says_so_when_no_turn_could_be_started(tmp_path: Path):
    """Nothing else refuses a prompt here, but a turn that did not start is said: the switch stays on, the reader knows."""
    client = _Switch(_configured(tmp_path), started=False)

    result, _ = await _run("gen", client)
    assert client.harness is True, "the switch moved before the turn was refused"
    assert "turn did not start" in result.message and "/harness gen" in result.message
    assert "not sent" not in result.message, "a reader who wrote nothing is not told their nothing went nowhere"

    with_description, _ = await _run("gen fix the  parser", _Switch(_configured(tmp_path), started=False))

    assert "not sent" in with_description.message and "press Up" in with_description.message, (
        "the line never went out, and the message says Up brings it back (test_composer_lock holds the recall)"
    )


async def test_gen_asks_for_the_session_before_it_turns_anything_on(tmp_path: Path):
    """A turn cannot start in a session another process holds, so the switch does not move for one that cannot, and a
    description that went with the draft is said not to have been sent rather than silently dropped."""
    client = _Switch(_configured(tmp_path), locked=True)

    result, shell = await _run("gen", client)
    assert client.switched == [], "no switch for a run that would do nothing"
    assert shell.prompts == []
    assert "another ZettCode process" in result.message
    assert "not sent" not in result.message, "a reader who wrote nothing sent nothing"

    with_description, _ = await _run("gen fix the  parser", _Switch(_configured(tmp_path), locked=True))

    assert "not sent" in with_description.message


async def test_a_word_the_command_does_not_take_lists_the_ones_it_does(tmp_path: Path):
    client = _Switch(_configured(tmp_path))

    result, shell = await _run("on", client)

    assert "not a word" in result.message
    bullets = [line for line in result.message.split("\n") if line.startswith("- ")]
    commands = [bullet.split(" — ")[0] for bullet in bullets]
    for expected in (
        "- `/harness`",
        "- `/harness new <name> [description]`",
        "- `/harness gen [--name <name>] [description]`",
        "- `/harness use <name>`",
        "- `/harness unload` (or `/harness reset`)",
        "- `/harness default [<name>|--none]`",
        "- `/harness rename <old> <new>`",
        "- `/harness delete <name>`",
        "- `/harness save <name>`",
        "- `/harness fork <source> <new-name>`",
        "- `/plugins`",
    ):
        assert expected in commands, commands
    assert client.switched == [] and shell.prompts == [], "a typo changes nothing"
    assert shell.ui.messages == []


async def test_reset_takes_nothing_after_it(tmp_path: Path):
    """`gen` takes a description; there is nothing to say about a switch, so a word after `reset` is a usage error."""
    client = _Switch(_configured(tmp_path))

    result, shell = await _run("reset now", client)

    assert "takes nothing after it" in result.message
    assert client.switched == [] and shell.prompts == [], "nothing runs on a usage error"


async def test_gen_passes_what_the_reader_wrote_after_the_word(tmp_path: Path):
    """The rest of the line is the reader's requirement, not the command's advice: it goes in verbatim, and the floor
    is restated after it, because the last paragraph of a message is the one that is acted on."""
    from zettcode.jit_harness_tui.command import GEN_ASKED, GEN_BRIEF, GEN_FLOOR_LAST

    client = _Switch(_configured(tmp_path))

    result, shell = await _run("gen a tool that lists the TODO markers in docs/", client)

    assert client.events == ["switch:True", "prompt"], "the switch still goes first"
    (text, shown) = shell.prompts[0]
    assert text.startswith(GEN_BRIEF) and GEN_ASKED in text, "the brief is the base, the reader's words follow it"
    assert "a tool that lists the TODO markers in docs/" in text, "verbatim"
    assert text.index(GEN_ASKED) < text.index("TODO markers"), "nothing of the brief can be read as the newer word"
    assert text.rstrip().endswith(GEN_FLOOR_LAST.strip()), "and the floor is the last thing said"
    assert shown == "/harness gen a tool that lists the TODO markers in docs/"
    assert result.message == "" and result.widget is None, "the turn is the answer"


async def test_gen_without_a_description_reads_the_brief_alone(tmp_path: Path):
    """The one-word command is what it was: the default brief, and `/harness gen` in the transcript."""
    from zettcode.jit_harness_tui.command import GEN_BRIEF

    client = _Switch(_configured(tmp_path))

    _, shell = await _run("gen", client)

    assert shell.prompts == [(GEN_BRIEF, "/harness gen")]


async def test_a_description_of_only_whitespace_is_no_description(tmp_path: Path):
    from zettcode.jit_harness_tui.command import GEN_BRIEF

    client = _Switch(_configured(tmp_path))

    _, shell = await _run("gen \t  ", client)

    assert shell.prompts == [(GEN_BRIEF, "/harness gen")], "spaces after the word ask for nothing in particular"


async def test_a_chinese_description_with_quotes_and_a_line_break_arrives_verbatim(tmp_path: Path):
    """The reader's own words are not re-tokenised, so quotes, spacing and a pasted line break all survive."""
    from zettcode.jit_harness_tui.command import GEN_BRIEF

    asked = '修复  "解析器" 的空指针:\n只读,\t不要联网，也不要写  docs/'
    client = _Switch(_configured(tmp_path))

    _, shell = await _run(f"gen  {asked}", client)

    (text, shown) = shell.prompts[0]
    assert asked in text, text[-400:]
    assert text.startswith(GEN_BRIEF)
    assert shown == '/harness gen 修复  "解析器" 的空指针: 只读, 不要联网，也不要写  docs/', (
        "the row is one line, and the reader's own spacing is still theirs"
    )
    assert "\t" not in shown and "\n" not in shown, "a control character would be drawn into the row"


async def test_a_description_too_long_to_send_is_cut_and_says_so(tmp_path: Path):
    from zettcode.jit_harness_tui.command import GEN_ASKED, GEN_BRIEF, GEN_FLOOR_LAST, MAX_DESCRIPTION, MAX_SHOWN
    from zettcode.tui.render import display_width

    asked = "x" * (MAX_DESCRIPTION + 500)
    client = _Switch(_configured(tmp_path))

    _, shell = await _run(f"gen {asked}", client)

    (text, shown) = shell.prompts[0]
    assert asked[:MAX_DESCRIPTION] in text, "everything up to the limit is sent"
    assert asked[: MAX_DESCRIPTION + 1] not in text, "and not one character more"
    assert f"cut at {MAX_DESCRIPTION} characters" in text, "a cut is said, not left looking like a short request"
    allowed = len(GEN_BRIEF) + len(GEN_ASKED) + len(GEN_FLOOR_LAST) + MAX_DESCRIPTION + 120
    assert len(text) <= allowed, "the brief does not grow with a paste"
    assert display_width(shown) == MAX_SHOWN and shown.endswith("\u2026"), "the transcript row stays one row wide"


async def test_a_description_exactly_at_the_limit_is_sent_whole(tmp_path: Path):
    """`>` is the boundary A16 promises: at the limit nothing is cut, one character past it is."""
    from zettcode.jit_harness_tui.command import MAX_DESCRIPTION

    asked = "x" * MAX_DESCRIPTION
    client = _Switch(_configured(tmp_path))

    _, shell = await _run(f"gen {asked}", client)

    (text, _) = shell.prompts[0]
    assert shell.ui.notices == [], "a description that fits is not said to be cut"
    assert "cut at" not in text, "and the brief does not carry a cut marker"
    assert asked in text, "all of it was sent"


async def test_the_row_is_clamped_by_columns_so_a_wide_description_fits(tmp_path: Path):
    """120 Chinese characters are 240 columns: the budget is the row's width, not the string's length."""
    from zettcode.jit_harness_tui.command import MAX_SHOWN
    from zettcode.tui.render import display_width

    asked = "修" * 200
    client = _Switch(_configured(tmp_path))

    _, shell = await _run(f"gen {asked}", client)

    (_, shown) = shell.prompts[0]
    assert shown.endswith("\u2026"), "a cut row says it was cut"
    assert display_width(shown) <= MAX_SHOWN, "the row fits the budget in columns"
    assert len(shown) < MAX_SHOWN, "so it holds fewer characters than the budget: this is what columns means"


async def test_a_description_that_was_cut_says_so_to_the_reader_before_the_turn(tmp_path: Path):
    """The model is told where its brief was cut, and the reader is told before the turn goes out, not after."""
    from zettcode.jit_harness_tui.command import MAX_DESCRIPTION

    result, shell = await _run(f"gen {'x' * (MAX_DESCRIPTION + 500)}", _Switch(_configured(tmp_path)))
    (notice,) = shell.ui.notices
    assert f"cut at {MAX_DESCRIPTION} characters" in notice and "500 characters were not sent" in notice
    assert result.message == "", "the turn is still the answer"
    assert shell.client.events == ["switch:True", "notice", "prompt"], (
        "the reader learns before the turn goes out, not after the model has built from what was left"
    )

    _, one = await _run(f"gen {'x' * (MAX_DESCRIPTION + 1)}", _Switch(_configured(tmp_path)))
    assert "1 character was not sent" in one.ui.notices[0], one.ui.notices


async def test_a_description_short_enough_to_send_adds_no_note(tmp_path: Path):
    client = _Switch(_configured(tmp_path))

    result, shell = await _run("gen fix the  parser", client)

    assert result.message == "", "a turn that ran with all of the description is its own answer"
    assert shell.ui.notices == []


def _library_entry(config: ZettCodeConfig, name: str, *, tool: str = "list_todos") -> Path:
    """Write a library harness the page and the words can find: one repository a session could load."""
    folder = config.harness_dir / "library" / name
    (folder / name).mkdir(parents=True)
    (folder / name / "__init__.py").write_text("", encoding="utf-8")
    (folder / name / "MANIFEST").write_text(
        f'name = "{name}"\nversion = "1"\ndescription = "Find TODOs."\ntools = ["{tool}"]\n', encoding="utf-8"
    )
    return folder


async def test_use_switches_session_to_workspace_or_library_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from zettcode.jit_harness.selection import HarnessChoices

    file = tmp_path / "config.toml"
    monkeypatch.setenv("ZETTCODE_CONFIG", str(file))
    config = _configured(tmp_path)
    folder = _library_entry(config, "todos")
    choices = HarnessChoices()
    client = _Switch(config, harness=True)

    result, _ = await _run("use todos", client, choices)
    assert choices.effective("mine") is not None and choices.effective("mine").directory == folder
    assert choices.effective("other") is None, "switching in one session does not affect other sessions"
    assert "`todos`" in result.message and CACHE_MISS in result.message

    result, _ = await _run("use todos", client, choices)
    assert "already uses library harness `todos`" in result.message

    result, _ = await _run("use", client, choices)
    assert "library harness `todos`" in result.message

    result, _ = await _run("use --none", client, choices)
    assert choices.effective("mine") is None
    assert "Unloaded" in result.message


async def test_use_with_a_name_that_is_not_in_the_library_changes_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from zettcode.jit_harness.selection import HarnessChoices

    file = tmp_path / "config.toml"
    monkeypatch.setenv("ZETTCODE_CONFIG", str(file))
    choices = HarnessChoices()

    for argument in ("use nope", "use ../escape"):
        result, _ = await _run(argument, _Switch(_configured(tmp_path)), choices)
        assert result.message.startswith("Nothing was changed"), result.message

    assert choices.default is None and not file.exists()


async def test_the_page_marks_active_library_harness_and_supports_default_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from zettcode.jit_harness.selection import HarnessChoices
    from zettcode.tui import TextEvent

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    config = _configured(tmp_path)
    folder = _library_entry(config, "todos")
    choices = HarnessChoices()
    choices.use("library/todos", folder)
    client = _Switch(config)

    result, shell = await _run("", client, choices)
    page = _page(result)
    assert any(item.current and "active" in item.description for item in page.list.items)
    page.capture_event(TextEvent(text="d"), object())  # type: ignore[arg-type]
    assert choices.workspace_default is not None and choices.workspace_default.directory == folder


async def test_save_keeps_active_workspace_harness_and_fork_copies_to_workspace_or_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from zettcode.jit_harness.harness_workspace import create_workspace_harness
    from zettcode.jit_harness.selection import HarnessChoices

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    config = _configured(tmp_path)
    ws = create_workspace_harness(config, "my-kit", created_by="mine")
    own = ws.path / "kit"
    own.mkdir(parents=True)
    (own / "__init__.py").write_text("", encoding="utf-8")
    (own / "MANIFEST").write_text('name = "kit"\nversion = "1"\ndescription = "Kit."\n', encoding="utf-8")
    choices = HarnessChoices()
    choices.select("mine", "my-kit", ws.path, scope="workspace", name="my-kit")
    client = _Switch(config)

    result, _ = await _run("save", client, choices)
    assert "Name it" in result.message

    result, _ = await _run("save mine-kit", client, choices)
    assert "Saved `my-kit` to global library as `mine-kit`" in result.message
    assert (config.harness_dir / "library" / "mine-kit" / "kit" / "MANIFEST").is_file()

    result, _ = await _run("fork --library mine-kit mine-kit-2", client, choices)
    assert "Copied library harness `mine-kit` as `mine-kit-2`" in result.message
    result, _ = await _run("fork --library mine-kit mine-kit-2", client, choices)
    assert result.message.startswith("Nothing was copied") and "already in the library" in result.message

    choices.select(
        "mine",
        "library/mine-kit",
        config.harness_dir / "library" / "mine-kit",
        scope="library",
        name="mine-kit",
    )
    result, _ = await _run("save again", client, choices)
    assert "already uses library harness `mine-kit`" in result.message and "fork mine-kit again" in result.message
    choices.release_all_locks()


async def test_save_of_workspace_harness_records_workspace_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from zettcode.jit_harness import harness_library as engine_library
    from zettcode.jit_harness.harness_workspace import create_workspace_harness
    from zettcode.jit_harness.selection import HarnessChoices

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    config = _configured(tmp_path)
    ws = create_workspace_harness(config, "else")
    (ws.path / "kit").mkdir(parents=True)
    (ws.path / "kit" / "__init__.py").write_text("", encoding="utf-8")
    (ws.path / "kit" / "MANIFEST").write_text('name = "kit"\nversion = "1"\ndescription = "d"\n', encoding="utf-8")
    choices = HarnessChoices()
    choices.select("mine", "else", ws.path, scope="workspace", name="else")

    await _run("save theirs", _Switch(config), choices)

    entry = engine_library.get(config, "theirs")
    assert "else" in entry.origin
    choices.release_all_locks()


def test_a_leftover_staging_folder_is_not_a_row_of_the_page(tmp_path: Path):
    from zettcode.jit_harness_tui.command import HarnessCommand

    config = _configured(tmp_path)
    entry = _library_entry(config, "todos")
    leftover = config.harness_dir / "library" / ".update-abc123" / "todos"
    leftover.mkdir(parents=True)
    (leftover / "__init__.py").write_text("", encoding="utf-8")

    rows = HarnessCommand._harness_rows(config, "mine", None)

    assert [r for r in rows if r.target is not None and r.target.directory.name.startswith(".")] == []
    assert any(r.target is not None and r.target.directory == entry for r in rows)


async def test_a_selection_that_cannot_be_kept_for_a_resume_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from zettcode.jit_harness.harness_workspace import create_workspace_harness
    from zettcode.jit_harness.selection import HarnessChoices

    monkeypatch.setenv("ZETTCODE_CONFIG", str(tmp_path / "config.toml"))
    config = _configured(tmp_path)
    ws = create_workspace_harness(config, "other")
    (ws.path / "pkg").mkdir(parents=True)
    (ws.path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    blocker = tmp_path / "harness" / ".active"
    blocker.write_text("in the way", encoding="utf-8")
    choices = HarnessChoices(blocker)

    result, shell = await _run("", _Switch(config), choices)
    page = _page(result)
    page.list.activate()

    assert "Loaded harness `other`" in shell.ui.notices[-1]
    assert "Not persisted" in shell.ui.notices[-1]
    choices.release_all_locks()


def test_harness_page_x_requires_double_press_confirmation(tmp_path: Path):
    from zettcode.jit_harness_tui.page import HarnessPage, HarnessTarget, TableRow, TableView
    from zettcode.tui import KeyEvent, TextEvent
    from zettcode.tui.testing import Harness as TuiHarness

    deleted: list[HarnessTarget] = []
    target = HarnessTarget("alpha", tmp_path / "alpha", scope="workspace", name="alpha")
    page = HarnessPage(
        state="on",
        directory=tmp_path,
        views=(
            TableView(
                "Harnesses",
                ("HARNESS", "SCOPE", "REPO", "DESC"),
                [TableRow(target, ("alpha", "workspace", "-", "desc"))],
                kind="harnesses",
            ),
        ),
        on_switch=lambda _t: None,
        on_delete=deleted.append,
        on_close=lambda: None,
    )
    drive = TuiHarness(page, width=90, height=12)

    # First 'x' arms confirmation without deleting.
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    assert deleted == []
    assert "Press x again to confirm" in drive.text()

    # Esc cancels confirmation.
    page.capture_event(KeyEvent(key="escape"), object())  # type: ignore[arg-type]
    assert deleted == []

    # Two consecutive 'x' presses confirm deletion.
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    page.capture_event(TextEvent(text="x"), object())  # type: ignore[arg-type]
    assert deleted == [target]
