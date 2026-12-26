"""The git-status plugin: reading a workspace's branch and line changes, and drawing them in a shell row."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from zettcode.app.plugins import load_terminal_plugins
from zettcode.app.plugins.loader import terminal_context
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.git_status import (
    GitStatus,
    GitStatusCache,
    GitStatusError,
    GitStatusPlugin,
    parse_numstat,
    read_git_status,
)
from zettcode.git_status import status as status_module
from zettcode.plugin_api import (
    Activity,
    ActivityState,
    DisplayState,
    ModelState,
    PluginContext,
    SessionState,
    ShellContext,
)
from zettcode.sdk.types import Usage
from zettcode.tui import DARK

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BRANCH_MARK = "\uf418"


def _git(repo: Path, *arguments: str) -> str:
    """Run one git command in ``repo`` without relying on the machine's git identity."""
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *arguments,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


def _init_repo(repo: Path, *, commit: bool = True) -> None:
    """Create ``repo`` on branch ``main`` with one committed file."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, capture_output=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    if commit:
        (repo / "app.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-q", "-m", "initial")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit and a clean working tree."""
    path = tmp_path / "repo"
    _init_repo(path)
    return path


def _config(workspace: Path, settings: dict[str, object] | None = None) -> ZettCodeConfig:
    return ZettCodeConfig(
        workspace=workspace,
        models=(ModelConfig(model="m", token="t"),),
        plugin_settings={"git-status": dict(settings or {})},
    )


def _activate(workspace: Path, settings: dict[str, object] | None = None):
    config = _config(workspace, settings)
    ctx = terminal_context(config, name="git-status")
    plugin = GitStatusPlugin()
    plugin.activate(ctx)
    return plugin, ctx


def _segment(ctx, region: str = "header", side: str = "left"):
    row = next(row for row in ctx.tui.rows if row.region == region)
    segments = row.left if side == "left" else row.right
    return next(segment for segment in segments if segment.name == "git-status")


def _context(workspace: Path) -> ShellContext:
    return ShellContext(
        config=_config(workspace),
        session=SessionState(id="s", title="Title", name="Title", workspace=workspace),
        model=ModelState(config=None, name="", effort="", efforts=()),
        activity=ActivityState(
            busy=False,
            status=Activity.READY,
            note=None,
            auto_shell=False,
            usage=Usage(),
            tasks=(),
            frame=0,
        ),
        display=DisplayState(theme=DARK, width=100, height=30, screen="main", scrolled_up=False),
    )


# -- reading the repository -----------------------------------------------------------------------------------------


@needs_git
def test_reads_the_current_branch_and_staged_unstaged_and_untracked_line_changes(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)

    assert read_git_status(repo) == GitStatus("main", 0, 0)

    (repo / "app.py").write_text("one\nTWO\nnew line\nthree\n", encoding="utf-8")
    (repo / "staged.py").write_text("import os\nimport sys\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    (repo / "untracked.txt").write_text("a\nb\nc", encoding="utf-8")
    (repo / "image.png").write_bytes(b"\x89PNG\x00binary\n")

    status = read_git_status(repo)

    assert status == GitStatus("main", 7, 1), "4 tracked + 3 untracked lines; the binary is skipped"
    assert status is not None and status.changed

    _git(repo, "checkout", "-q", "-b", "feat/new")
    status = read_git_status(repo)
    assert status is not None and status.branch == "feat/new" and (status.added, status.removed) == (7, 1)


@needs_git
def test_a_detached_head_shows_the_short_commit(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "checkout", "-q", "--detach")

    expected = _git(repo, "rev-parse", "--short", "HEAD").strip()
    status = read_git_status(repo)

    assert status is not None and status.branch == expected


@needs_git
def test_an_unborn_branch_names_the_branch_and_counts_staged_lines(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo, commit=False)
    (repo / "first.py").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", "first.py")

    status = read_git_status(repo)

    assert status == GitStatus("main", 2, 0)


def test_a_missing_workspace_is_left_out(tmp_path: Path):
    assert read_git_status(tmp_path / "missing") is None


@needs_git
def test_a_workspace_outside_a_repository_is_left_out(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()

    assert read_git_status(plain) is None


@needs_git
def test_repository_variables_in_the_environment_do_not_redirect_the_reading(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    other = tmp_path / "other"
    _init_repo(other)
    _git(other, "checkout", "-q", "-b", "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    (repo / "app.py").write_text("one\nTWO\nthree\n", encoding="utf-8")

    status = read_git_status(repo)

    assert status == GitStatus("main", 1, 1)


@needs_git
def test_reads_are_scoped_to_the_workspace_directory(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / "app.py").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", "pkg/app.py")
    _git(repo, "commit", "-q", "-m", "pkg")

    (pkg / "app.py").write_text("one\nTWO\nthree\n", encoding="utf-8")
    (pkg / "new.py").write_text("a\nb\n", encoding="utf-8")
    (repo / "app.py").write_text("one\nTWO\nnew line\nthree\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("x\ny\nz", encoding="utf-8")

    status = read_git_status(pkg)

    assert status == GitStatus("main", 4, 1), "only the subdirectory's tracked and untracked changes count"


def test_numstat_sums_text_files_and_ignores_binaries():
    output = "10\t2\ta.py\n-\t-\timage.png\n\n3\t0\tb/c.py\nnot a row\n"

    assert parse_numstat(output) == (13, 2)
    assert parse_numstat("") == (0, 0)


@needs_git
def test_branch_only_mode_skips_the_line_changes(repo: Path, monkeypatch):
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("line changes must not be read when show_diff is false")

    monkeypatch.setattr(status_module, "_line_changes", fail)
    segment = _segment(_activate(repo, {"show_diff": False})[1])
    (repo / "app.py").write_text("one\nTWO\nnew line\nthree\n", encoding="utf-8")

    line = segment.builder(_context(repo))

    assert line is not None and line.text == f"{BRANCH_MARK} main"


@needs_git
def test_untracked_file_counting_obeys_the_file_and_byte_caps(repo: Path, monkeypatch):
    (repo / "a.txt").write_bytes(b"1\n2\n")
    (repo / "b.txt").write_bytes(b"3\n")
    monkeypatch.setattr(status_module, "MAX_UNTRACKED_FILES", 1)
    assert read_git_status(repo).added == 2

    monkeypatch.setattr(status_module, "MAX_UNTRACKED_FILES", 10)
    monkeypatch.setattr(status_module, "MAX_UNTRACKED_BYTES", 4)
    assert read_git_status(repo).added == 2


@needs_git
def test_binary_untracked_files_consume_the_byte_cap(repo: Path, monkeypatch):
    (repo / "a.bin").write_bytes(b"x\x00y\n")
    (repo / "b.txt").write_bytes(b"1\n2\n")
    monkeypatch.setattr(status_module, "MAX_UNTRACKED_BYTES", 4)

    assert read_git_status(repo).added == 0, "the binary used the whole byte cap, so b.txt is not counted"


@needs_git
def test_a_reading_that_runs_out_of_time_during_untracked_files_is_an_error(repo: Path):
    for index in range(10):
        (repo / f"untracked-{index}.txt").write_text("line\n", encoding="utf-8")
    ticks = iter(range(1, 1000))

    with pytest.raises(GitStatusError, match="ran out of time"):
        read_git_status(repo, timeout=20, clock=lambda: float(next(ticks)))


@needs_git
def test_a_failing_untracked_listing_is_an_error(repo: Path, monkeypatch):
    real = status_module._run_git

    def failing(workspace: Path, arguments: tuple[str, ...], **kwargs: object):
        if arguments and arguments[0] == "ls-files":
            return subprocess.CompletedProcess(arguments, 128, "", "fatal: index file corrupt")
        return real(workspace, arguments, **kwargs)

    monkeypatch.setattr(status_module, "_run_git", failing)

    with pytest.raises(GitStatusError, match="ls-files failed"):
        read_git_status(repo)


def test_a_reading_without_budget_reports_an_error(tmp_path: Path):
    with pytest.raises(GitStatusError, match="ran out of time"):
        read_git_status(tmp_path, timeout=0)


def test_cache_reuses_a_reading_until_the_clock_moves_or_it_is_invalidated(tmp_path: Path):
    now = [100.0]
    calls: list[Path] = []

    def reader(workspace: Path) -> GitStatus:
        calls.append(workspace)
        return GitStatus(f"v{len(calls)}", len(calls), 0)

    cache = GitStatusCache(refresh_seconds=2.0, clock=lambda: now[0], reader=reader)

    assert cache.get(tmp_path).branch == "v1"
    assert cache.get(tmp_path).branch == "v1"
    assert len(calls) == 1

    now[0] = 101.999
    assert cache.get(tmp_path).branch == "v1"
    assert len(calls) == 1

    now[0] = 102.0
    assert cache.get(tmp_path).branch == "v2"
    assert len(calls) == 2

    cache.invalidate()
    assert cache.get(tmp_path).branch == "v3"

    other = tmp_path / "other"
    assert cache.get(other).branch == "v4"
    assert cache.get(tmp_path).branch == "v5"
    assert len(calls) == 5


def test_cache_stamps_a_reading_when_the_reader_returns(tmp_path: Path):
    now = [0.0]
    calls: list[Path] = []

    def reader(workspace: Path) -> GitStatus:
        calls.append(workspace)
        now[0] += 5.0
        return GitStatus("main", 1, 0)

    cache = GitStatusCache(refresh_seconds=2.0, clock=lambda: now[0], reader=reader)

    assert cache.get(tmp_path).branch == "main"
    assert now[0] == 5.0
    assert cache.get(tmp_path).branch == "main"
    assert len(calls) == 1, "the reading is fresh from when it finished, not when it started"

    now[0] = 6.999
    assert cache.get(tmp_path).branch == "main" and len(calls) == 1

    now[0] = 7.0
    assert cache.get(tmp_path).branch == "main" and len(calls) == 2


def test_a_reader_that_raises_leaves_the_previous_cache_entry_alone(tmp_path: Path):
    now = [0.0]
    calls: list[Path] = []
    boom = [False]

    def reader(workspace: Path) -> GitStatus:
        calls.append(workspace)
        if boom[0]:
            raise RuntimeError("boom")
        return GitStatus(f"branch-{workspace.name}", 1, 0)

    cache = GitStatusCache(refresh_seconds=5.0, clock=lambda: now[0], reader=reader)
    first = cache.get(tmp_path)
    now[0] = 1.0
    boom[0] = True
    with pytest.raises(RuntimeError, match="boom"):
        cache.get(tmp_path / "other")
    boom[0] = False

    assert cache.get(tmp_path) == first
    assert calls == [tmp_path, tmp_path / "other"], "the failed reader did not replace the cached workspace"


def test_a_refresh_that_times_out_keeps_the_last_reading(tmp_path: Path):
    now = [0.0]
    calls: list[Path] = []
    fail = [False]

    def reader(workspace: Path) -> GitStatus:
        calls.append(workspace)
        if fail[0]:
            raise GitStatusError("timed out")
        return GitStatus("main", 2, 1)

    cache = GitStatusCache(refresh_seconds=2.0, clock=lambda: now[0], reader=reader)
    assert cache.get(tmp_path).added == 2
    now[0] = 10.0
    fail[0] = True

    assert cache.get(tmp_path) == GitStatus("main", 2, 1)
    assert cache.get(tmp_path) == GitStatus("main", 2, 1)
    assert len(calls) == 2, "the failed refresh waits for the next interval instead of retrying every paint"


# -- registering and drawing ----------------------------------------------------------------------------------------


def test_the_default_segment_is_on_the_left_of_the_header(tmp_path: Path):
    _plugin, ctx = _activate(tmp_path)

    row = next(row for row in ctx.tui.rows if row.region == "header")
    assert [segment.name for segment in row.left] == ["git-status"]
    assert row.right == ()


@pytest.mark.parametrize(
    ("position", "side", "region"),
    [
        ("header", "left", "header"),
        ("header", "right", "header"),
        ("status", "left", "status"),
        ("status", "right", "status"),
        ("statusline", "right", "status"),
    ],
)
def test_the_segment_lands_on_the_configured_row_and_side(tmp_path: Path, position: str, side: str, region: str):
    _plugin, ctx = _activate(tmp_path, {"position": position, "side": side})

    row = next(row for row in ctx.tui.rows if row.region == region)
    placed = row.left if side == "left" else row.right
    other = row.right if side == "left" else row.left

    assert [segment.name for segment in placed] == ["git-status"]
    assert other == ()


def test_a_process_with_no_screen_activates_without_validating_or_registering_a_row(tmp_path: Path):
    ctx = PluginContext(_config(tmp_path, {"position": "footer"}), name="git-status")
    plugin = GitStatusPlugin()

    plugin.activate(ctx)

    assert ctx.tui is None


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"position": "footer"}, "position must be"),
        ({"side": "up"}, "side must be"),
        ({"branch_width": 3}, "branch_width must be at least 4"),
        ({"refresh_seconds": 0}, "refresh_seconds must be greater than 0"),
        ({"refresh_seconds": float("nan")}, "refresh_seconds must be greater than 0"),
        ({"refresh_seconds": float("inf")}, "refresh_seconds must be greater than 0"),
        ({"timeout_seconds": 0}, "timeout_seconds must be greater than 0"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds must be greater than 0"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds must be greater than 0"),
        ({"refresh_second": 1.0}, "unknown setting"),
    ],
)
def test_the_plugin_refuses_settings_it_cannot_show(tmp_path: Path, settings: dict[str, object], message: str):
    ctx = terminal_context(_config(tmp_path, settings), name="git-status")

    with pytest.raises(ValueError, match=message):
        GitStatusPlugin().activate(ctx)


def test_the_loader_registers_the_plugin_through_its_entry_point(tmp_path: Path):
    class Point:
        name = "git-status"
        group = "zettcode.plugin"

        def load(self) -> object:
            return GitStatusPlugin()

    plugins = load_terminal_plugins(_config(tmp_path), builtins=(), entry_points=[Point()])

    rows = {row.region: row for row in plugins.rows}
    assert [segment.name for segment in rows["header"].left] == ["git-status"]
    assert plugins.failures == ()


@needs_git
def test_render_shows_the_branch_and_coloured_line_counts(repo: Path):
    (repo / "app.py").write_text("one\nTWO\nnew line\nthree\n", encoding="utf-8")
    _plugin, ctx = _activate(repo)
    segment = _segment(ctx)

    line = segment.builder(_context(repo))

    assert line is not None and line.text == f"{BRANCH_MARK} main  +2 -1"
    assert [(span.text, span.style.foreground) for span in line.spans] == [
        (f"{BRANCH_MARK} main", DARK.muted),
        ("  +2", DARK.addition),
        (" -1", DARK.deletion),
    ]


@needs_git
def test_render_shows_only_the_branch_when_clean_or_counts_are_hidden(repo: Path):
    segment = _segment(_activate(repo)[1])
    clean = segment.builder(_context(repo))
    assert clean is not None and clean.text == f"{BRANCH_MARK} main"

    (repo / "app.py").write_text("one\nTWO\nnew line\nthree\n", encoding="utf-8")
    segment = _segment(_activate(repo, {"show_diff": False})[1])
    hidden = segment.builder(_context(repo))
    assert hidden is not None and hidden.text == f"{BRANCH_MARK} main"


@needs_git
def test_render_shortens_a_long_branch_to_the_configured_width(repo: Path):
    name = "feature/a-very-long-branch-name"
    _git(repo, "checkout", "-q", "-b", name)
    segment = _segment(_activate(repo, {"branch_width": 12})[1])

    line = segment.builder(_context(repo))

    assert line is not None and line.text == f"{BRANCH_MARK} {name[:11]}\u2026"


@needs_git
def test_render_expands_long_branch_on_wide_terminals_when_not_explicitly_pinned(repo: Path):
    from dataclasses import replace

    name = "feat/ux-sidebar-tools-images-bot-commands"
    _git(repo, "checkout", "-q", "-b", name)
    segment = _segment(_activate(repo)[1])

    narrow_ctx = _context(repo)
    narrow_line = segment.builder(narrow_ctx)
    assert narrow_line is not None and narrow_line.text.endswith("\u2026")

    wide_ctx = replace(narrow_ctx, display=replace(narrow_ctx.display, width=180))
    wide_line = segment.builder(wide_ctx)
    assert wide_line is not None and wide_line.text == f"{BRANCH_MARK} {name}"


def test_the_default_branch_icon_is_the_nerd_font_git_branch():
    from zettcode.git_status.plugin import BRANCH_MARK as mark

    assert mark == "\uf418"


@needs_git
def test_the_branch_icon_can_be_changed_or_left_out(repo: Path):
    segment = _segment(_activate(repo, {"icon": "git:"})[1])
    changed = segment.builder(_context(repo))
    assert changed is not None and changed.text == "git: main"

    segment = _segment(_activate(repo, {"icon": ""})[1])
    bare = segment.builder(_context(repo))
    assert bare is not None and bare.text == "main"


@needs_git
def test_render_is_absent_outside_a_repository(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    segment = _segment(_activate(plain)[1])

    assert segment.builder(_context(plain)) is None


@needs_git
def test_a_finished_turn_or_focus_refreshes_the_reading(repo: Path):
    _plugin, ctx = _activate(repo, {"refresh_seconds": 60})
    builder = _segment(ctx).builder
    context = _context(repo)

    assert builder(context).text == f"{BRANCH_MARK} main"

    with (repo / "app.py").open("a", encoding="utf-8") as stream:
        stream.write("four\n")
    assert builder(context).text == f"{BRANCH_MARK} main", "a short-lived reading is reused between paints"

    ctx.tui.turn_end_handlers[0](True)
    assert builder(context).text == f"{BRANCH_MARK} main  +1 -0"

    with (repo / "app.py").open("a", encoding="utf-8") as stream:
        stream.write("five\n")
    ctx.tui.focus_handlers[0](True)
    assert builder(context).text == f"{BRANCH_MARK} main  +2 -0"


@needs_git
def test_untracked_cache_reuses_an_unchanged_file_without_reopening_it(repo: Path, monkeypatch):
    target = repo / "a.txt"
    target.write_bytes(b"1\n2\n")
    cache: dict[tuple[Path, int, int], tuple[int, int]] = {}

    assert read_git_status(repo, untracked_cache=cache).added == 2
    info = target.stat()
    assert cache[(target, info.st_mtime_ns, info.st_size)] == (2, 4)

    opens: list[Path] = []
    real_open = Path.open

    def counting_open(self: Path, *args: object, **kwargs: object):
        if self == target:
            opens.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert read_git_status(repo, untracked_cache=cache).added == 2
    assert opens == [], "an unchanged untracked file is served from the cache"

    target.write_bytes(b"1\n2\n3\n")
    opens.clear()
    assert read_git_status(repo, untracked_cache=cache).added == 3
    assert len(opens) == 1, "a changed file is read again"


@needs_git
def test_untracked_cache_rereads_a_same_size_file_whose_mtime_changed(repo: Path):
    target = repo / "a.txt"
    target.write_bytes(b"a\nb\n")
    cache: dict[tuple[Path, int, int], tuple[int, int]] = {}
    assert read_git_status(repo, untracked_cache=cache).added == 2

    info = target.stat()
    target.write_bytes(b"abcd")  # same 4 bytes, but one line now
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    assert target.stat().st_size == info.st_size
    assert read_git_status(repo, untracked_cache=cache).added == 1


@needs_git
def test_cached_untracked_readings_still_consume_the_byte_cap(repo: Path, monkeypatch):
    (repo / "a.bin").write_bytes(b"x\x00y\n")
    (repo / "b.txt").write_bytes(b"1\n2\n")
    monkeypatch.setattr(status_module, "MAX_UNTRACKED_BYTES", 4)
    cache: dict[tuple[Path, int, int], tuple[int, int]] = {}

    for _ in range(2):
        assert read_git_status(repo, untracked_cache=cache).added == 0
    assert any(reading == (0, 4) for reading in cache.values()), "the binary's reading is what cached"


@needs_git
def test_the_untracked_cache_clears_when_it_reaches_its_bound(repo: Path):
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    cache: dict[tuple[Path, int, int], tuple[int, int]] = {
        (repo / f"dummy-{index}", index, index): (0, 0) for index in range(status_module._UNTRACKED_CACHE_LIMIT)
    }

    assert read_git_status(repo, untracked_cache=cache).added == 1
    assert len(cache) == 1, "the full cache was cleared before storing the new reading"


@needs_git
def test_git_status_cache_keeps_its_untracked_cache_across_refreshes(repo: Path, monkeypatch):
    target = repo / "u.txt"
    target.write_text("a\nb\n", encoding="utf-8")
    now = [0.0]
    cache = GitStatusCache(refresh_seconds=1.0, clock=lambda: now[0])

    opens: list[Path] = []
    real_open = Path.open

    def counting_open(self: Path, *args: object, **kwargs: object):
        if self == target:
            opens.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert cache.get(repo) == GitStatus("main", 2, 0)
    assert len(opens) == 1, "the first reading opens the untracked file"
    now[0] = 2.0
    assert cache.get(repo) == GitStatus("main", 2, 0)
    assert len(opens) == 1, "refreshing the git reading reuses the unchanged untracked file"
    assert cache._untracked_cache, "the instance owns the cache it passes to read_git_status"


# -- packaging ------------------------------------------------------------------------------------------------------


def test_the_plugin_api_range_admits_the_release_the_plugin_runs_on():
    from importlib.metadata import version as installed

    from packaging.requirements import Requirement

    from zettcode._compat import tomllib

    project = Path(__file__).resolve().parent.parent / "pyproject.toml"
    settings = tomllib.loads(project.read_text(encoding="utf-8"))
    ranges = [Requirement(line) for line in settings["project"]["dependencies"]]
    assert {requirement.name for requirement in ranges} == {"zettcode-plugin-api"}
    (plugin,) = ranges

    current = installed("zettcode-plugin-api")
    assert plugin.specifier.contains(current, prereleases=True), (
        f"pyproject.toml requires {plugin}, which excludes zettcode-plugin-api {current}, the release this test runs on"
    )


def test_the_plugin_answers_to_its_entry_point_name():
    assert GitStatusPlugin.name == "git-status"


async def test_git_status_cache_refreshes_asynchronously_without_blocking_the_event_loop(tmp_path: Path):
    import asyncio
    from time import perf_counter, sleep

    ready = asyncio.Event()
    calls: list[Path] = []

    def slow_reader(workspace: Path) -> GitStatus:
        calls.append(workspace)
        sleep(0.08)
        return GitStatus("main", 3, 1)

    cache = GitStatusCache(refresh_seconds=2.0, reader=slow_reader)
    start = perf_counter()
    first = cache.get(tmp_path, on_ready=ready.set)
    elapsed = perf_counter() - start

    assert first is None, "cold async lookup returns immediately without blocking"
    assert elapsed < 0.04
    await asyncio.wait_for(ready.wait(), timeout=2.0)
    assert cache.get(tmp_path, on_ready=ready.set) == GitStatus("main", 3, 1)
    assert len(calls) == 1
    cache.close()


async def test_git_status_cache_discards_stale_workspace_and_invalidated_inflight_results(tmp_path: Path):
    import asyncio
    from threading import Event

    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    release_a = Event()
    started_a = Event()
    a_calls = 0

    def reader(workspace: Path) -> GitStatus:
        nonlocal a_calls
        if workspace == ws_a:
            a_calls += 1
            started_a.set()
            release_a.wait(timeout=2.0)
            return GitStatus(f"a-{a_calls}", 1, 0)
        return GitStatus("b-branch", 2, 0)

    ready_b = asyncio.Event()
    cache = GitStatusCache(refresh_seconds=60.0, reader=reader)
    assert cache.get(ws_a, on_ready=lambda: None) is None
    await asyncio.to_thread(started_a.wait, 2.0)

    # Switch to B while slow A is still running; B finishes first, then A completes and must NOT overwrite B.
    assert cache.get(ws_b, on_ready=ready_b.set) is None
    await asyncio.wait_for(ready_b.wait(), timeout=2.0)
    release_a.set()
    await asyncio.sleep(0.05)
    assert cache.get(ws_b, on_ready=lambda: None) == GitStatus("b-branch", 2, 0)
    assert cache._workspace == ws_b

    # A -> B -> A must keep the newest A task tracked rather than clearing it in the cancelled task's finally.
    ws_c = tmp_path / "c"
    release_a.clear()
    started_a.clear()
    assert cache.get(ws_a, on_ready=lambda: None) is None
    await asyncio.to_thread(started_a.wait, 2.0)
    first_task = cache._refresh_task
    cache.get(ws_c, on_ready=lambda: None)
    cache.get(ws_a, on_ready=lambda: None)
    newest_task = cache._refresh_task
    assert newest_task is not None and newest_task is not first_task
    release_a.set()
    await asyncio.sleep(0.05)
    assert cache._workspace == ws_a

    # invalidate() during an in-flight read must discard that stale result and leave _checked unset.
    release_inv = Event()
    started_inv = Event()

    def inv_reader(_ws: Path) -> GitStatus:
        started_inv.set()
        release_inv.wait(timeout=2.0)
        return GitStatus("stale", 9, 9)

    inv_cache = GitStatusCache(refresh_seconds=60.0, reader=inv_reader)
    inv_cache.get(ws_a, on_ready=lambda: None)
    await asyncio.to_thread(started_inv.wait, 2.0)
    inv_cache.invalidate()
    release_inv.set()
    await asyncio.sleep(0.05)
    assert inv_cache._checked is None
    assert inv_cache._value is None
    cache.close()
    inv_cache.close()


async def test_git_status_plugin_aclose_cancels_pending_refresh(tmp_path: Path):
    import asyncio
    from threading import Event

    release = Event()
    started = Event()
    plugin, ctx = _activate(tmp_path)
    plugin._cache = GitStatusCache(
        refresh_seconds=60.0,
        reader=lambda _ws: (started.set(), release.wait(timeout=2.0), GitStatus("main", 0, 0))[2],
    )
    segment = _segment(ctx)
    assert segment.builder(_context(tmp_path)) is None
    await asyncio.to_thread(started.wait, 2.0)
    task = plugin._cache._refresh_task
    assert task is not None and not task.done()
    await plugin.aclose()
    release.set()
    await asyncio.sleep(0.02)
    assert plugin._cache._refresh_task is None
    assert task.cancelled() or task.done()


def test_git_status_cache_concurrent_sync_get_never_returns_other_workspace_status(tmp_path: Path):
    from threading import Event, Thread

    ws_a = tmp_path / "a"
    ws_b = tmp_path / "b"
    started_a = Event()
    release_a = Event()

    def reader(workspace: Path) -> GitStatus:
        if workspace == ws_a:
            started_a.set()
            release_a.wait(timeout=2.0)
            return GitStatus("branch-A", 1, 0)
        return GitStatus("branch-B", 2, 0)

    cache = GitStatusCache(refresh_seconds=60.0, reader=reader)
    result_a: list[GitStatus | None] = []

    def worker() -> None:
        result_a.append(cache.get(ws_a))

    thread = Thread(target=worker)
    thread.start()
    assert started_a.wait(timeout=2.0)

    assert cache.get(ws_b) == GitStatus("branch-B", 2, 0)
    release_a.set()
    thread.join(timeout=2.0)
    assert result_a == [GitStatus("branch-A", 1, 0)]
    assert cache._workspace == ws_b
    assert cache._value == GitStatus("branch-B", 2, 0)
