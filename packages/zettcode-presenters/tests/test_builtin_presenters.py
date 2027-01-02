"""The rows the program draws are complete, and they are drawn through the contract and not around it."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from zettcode.plugin_api.entries import EntryKind, TextEntry
from zettcode.plugin_api.presenters import Presenter, Presenters
from zettcode.presenters.presenters import BUILTIN_PRESENTERS, DEFAULT_PRESENTERS, render_entry
from zettcode.tui import DARK, LIGHT
from zettcode.tui.render import display_width


def test_every_kind_of_row_has_a_builtin_presenter():
    """A transcript with a kind nobody draws raises at the first row of it; that is how a new kind is caught."""
    from zettcode.plugin_api.entries import (
        ChangesEntry,
        MarkdownEntry,
        RelayEntry,
        TextEntry,
        ThinkingEntry,
        ToolEntry,
        WaitEntry,
    )

    entries = (
        TextEntry(id=1, kind=EntryKind.WELCOME, text="hello"),
        TextEntry(id=2, kind=EntryKind.USER, text="hello"),
        TextEntry(id=3, kind=EntryKind.NOTICE, text="saved"),
        TextEntry(id=4, kind=EntryKind.ANNOUNCEMENT, text="changed"),
        MarkdownEntry(id=5, kind=EntryKind.ANSWER),
        MarkdownEntry(id=6, kind=EntryKind.MESSAGE),
        WaitEntry(id=7, started_at=0.0),
        ThinkingEntry(id=8, text="reasoning"),
        ToolEntry(id=9, call_id="c", tool="a-tool", title="Ran a-tool"),
        ChangesEntry(id=10),
        RelayEntry(id=11, peer="peer", text="hello"),
    )

    assert {entry.kind for entry in entries} == set(EntryKind)
    assert all(DEFAULT_PRESENTERS.for_entry(entry) is not None for entry in entries)


def test_the_builtin_presenters_are_ordinary_presenters_at_the_lowest_priority():
    """Which is the whole of why a plugin's claim on a row wins without having to outrank anything."""
    assert BUILTIN_PRESENTERS and all(isinstance(presenter, Presenter) for presenter in BUILTIN_PRESENTERS)
    assert {presenter.priority for presenter in BUILTIN_PRESENTERS} == {0}


def test_the_default_registry_is_the_builtins_and_a_plugin_can_replace_one_of_them():
    class Louder(Presenter[TextEntry]):
        priority = 1

        def handle(self, entry, next):
            return self if entry.kind is EntryKind.NOTICE else next(entry)

        def lines(self, entry, width, theme, frame):
            return render_entry(entry, width, theme, frame)[:0]

    registry = Presenters(BUILTIN_PRESENTERS)
    louder = Louder()
    entry = TextEntry(id=1, kind=EntryKind.NOTICE, text="x")

    assert registry.for_entry(entry) is not louder
    assert registry.replacing(louder).for_entry(entry) is louder
    assert DEFAULT_PRESENTERS.for_entry(entry).__class__.__name__ == "NoticePresenter"


@pytest.mark.parametrize("kind", [EntryKind.NOTICE, EntryKind.USER, EntryKind.ANNOUNCEMENT])
@pytest.mark.parametrize("width", [1, 2, 7, 40, 120])
@pytest.mark.parametrize("theme", [DARK, LIGHT], ids=["dark", "light"])
def test_a_text_row_never_draws_wider_than_the_room_it_is_given(kind: EntryKind, width: int, theme):
    entry = TextEntry(id=1, kind=kind, text="a long enough line to wrap more than once, with 幅広 characters in it")

    lines = render_entry(entry, width, theme, 0)

    assert lines, "a row with text draws something"
    for line in lines:
        assert sum(display_width(span.text) for span in line.spans) <= width, (width, line)


def _long_entries():
    """One entry per built-in presenter, carrying long English and wide text that must fit the margin."""
    from zettcode.plugin_api.entries import (
        ChangesEntry,
        EditEntry,
        EntryStatus,
        FileSummary,
        MarkdownEntry,
        ReadEntry,
        RelayEntry,
        ShellEntry,
        TaskEntry,
        ThinkingEntry,
        ToolEntry,
        WaitEntry,
        WriteEntry,
    )

    answer = MarkdownEntry(id=1, kind=EntryKind.ANSWER)
    markdown = (
        "# Heading 中文\n\n"
        + "A long English sentence with many words that must wrap and 中文宽字符 continuing. " * 3
        + "\n\n| a | b |\n| --- | --- |\n| longer cell text | 中文单元格 |\n\n```python\n"
        + "x = '"
        + "word " * 30
        + "'\n```\n\n---\n"
    )
    answer.markdown.append(markdown)
    answer.text = markdown
    return (
        TextEntry(id=2, kind=EntryKind.WELCOME, text="Welcome 中文 " + "sentence " * 20),
        TextEntry(id=3, kind=EntryKind.NOTICE, text="Notice " + "English " * 20 + "中文" * 10),
        TextEntry(id=4, kind=EntryKind.ANNOUNCEMENT, text="Model changed " + "very " * 30 + "中文"),
        TextEntry(id=5, kind=EntryKind.USER, text="User " + "prompt " * 30 + "中文" * 10),
        TextEntry(id=6, kind=EntryKind.USER, text="Side " + "question " * 20, side=True),
        WaitEntry(id=7, started_at=0.0, duration=12.3, tips=("tip " * 30,)),
        WaitEntry(
            id=8, started_at=0.0, duration=8.0, status=EntryStatus.COMPLETED, text="Processed for 8s " + "中文" * 20
        ),
        ThinkingEntry(id=9, text="reasoning " * 40 + "中文", expanded=True, duration=1.5, status=EntryStatus.COMPLETED),
        ReadEntry(
            id=10,
            call_id="c1",
            tool="read_file",
            title="Read " + "a/" * 40 + "f.py",
            language="python",
            text="def f():\n" + "x" * 200 + "\n" + "中文" * 40,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        ShellEntry(
            id=11,
            call_id="c2",
            tool="bash",
            title="Bash long title " * 5,
            command="echo " + "a" * 150,
            description="Run " + "long " * 30,
            text="output " * 60 + "中文" * 20,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        EditEntry(
            id=12,
            call_id="c3",
            tool="edit",
            title="Edit a.py",
            path="a.py",
            added=2,
            removed=1,
            diff=(("+", "plus " * 50), ("-", "minus " * 50), (" ", "中文" * 60)),
            text="ok",
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        WriteEntry(
            id=13,
            call_id="c4",
            tool="write_file",
            title="Write b.py",
            path="b.py",
            added=2,
            diff=(("+", "content " * 40),),
            text="ok",
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        ToolEntry(
            id=14,
            call_id="c5",
            tool="custom",
            title="Ran " + "long title " * 20,
            text="output " * 50,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        TaskEntry(
            id=15,
            call_id="c6",
            tool="task",
            title="Subagent",
            activity="subagent " * 30,
            status=EntryStatus.RUNNING,
            started_at=0.0,
            duration=1.2,
        ),
        ChangesEntry(id=16, files=(FileSummary("some/very/long/path/" * 10 + "x.py", added=2, removed=1),)),
        RelayEntry(id=17, peer="other-session-name", text="Relayed " * 40 + "中文" * 20, by_agent=True),
        answer,
    )


@pytest.mark.parametrize("theme", [DARK, LIGHT], ids=["dark", "light"])
@pytest.mark.parametrize("width", [120, 60, 32, 12, 5, 1])
def test_every_builtin_block_keeps_the_right_margin_clear(width: int, theme):
    from zettcode.plugin_api.presenters import CONTENT_INDENT, right_margin
    from zettcode.presenters.presenters import DEFAULT_PRESENTERS

    for entry in _long_entries():
        presenter = DEFAULT_PRESENTERS.for_entry(entry)
        left = 0 if presenter.gutter else min(CONTENT_INDENT, max(0, width - 1))
        limit = width if presenter.full_width else width - right_margin(width, left=left)
        block = DEFAULT_PRESENTERS.block(entry, width, theme, 0)
        for index in range(block.count(width)):
            row = block.line(index, width)
            assert row.width <= limit, (type(presenter).__name__, width, index, row.text)
            assert row.width >= 0


def test_status_left_renders_external_speed_only_when_reported():
    from zettcode.plugin_api.state import (
        Activity,
        ActivityState,
        DisplayState,
        ModelState,
        SessionState,
        ShellContext,
    )
    from zettcode.presenters.rows import ShellRows
    from zettcode.sdk.types import Usage

    activity = ActivityState(
        busy=False,
        status=Activity.READY,
        note=None,
        auto_shell=False,
        usage=Usage(),
        tasks=(),
        frame=0,
        external_usage=(18_000, 100_000, 0.5),
        external_mode="codex",
        external_tokens=(100, 40),
        external_speed=4.25,
    )
    context = ShellContext(
        config=None,
        session=SessionState(id="s", title=None, name="n", workspace=Path("."), harness="codex"),
        model=ModelState(config=None, name="", effort="", efforts=()),
        activity=activity,
        display=DisplayState(theme=DARK, width=120, height=24, screen="main", scrolled_up=False),
    )
    rows = ShellRows()
    slow = rows.render_status_left(context).text()
    assert "↑100 ↓40" in slow and "50.0% cached" in slow and "4.2 tok/s" in slow and "ctx 18.0%" in slow
    fast = rows.render_status_left(replace(context, activity=replace(activity, external_speed=20.0))).text()
    assert "20 tok/s" in fast
    unreported = rows.render_status_left(replace(context, activity=replace(activity, external_speed=None))).text()
    assert "tok/s" not in unreported
    assert "↑100 ↓40" in unreported and "50.0% cached" in unreported and "ctx 18.0%" in unreported


def test_status_left_omits_running_word_while_busy_unless_a_note_is_present():
    from zettcode.plugin_api.state import Activity
    from zettcode.presenters.rows import ShellRows

    rows = ShellRows()
    base = _shell_context()
    assert "ready" in rows.render_status_left(base).text()

    busy_ctx = replace(base, activity=replace(base.activity, busy=True, status=Activity.RUNNING, note=None))
    busy_text = rows.render_status_left(busy_ctx).text()
    assert "running" not in busy_text
    assert busy_text.strip() != ""

    note_ctx = replace(base, activity=replace(base.activity, busy=True, status=Activity.RUNNING, note="/model …"))
    assert "/model …" in rows.render_status_left(note_ctx).text()


def _shell_context(**overrides):
    from zettcode.plugin_api.state import Activity, ActivityState, DisplayState, ModelState, SessionState, ShellContext
    from zettcode.sdk.types import Usage

    values = {
        "config": None,
        "session": SessionState(id="s", title=None, name="n", workspace=Path("/tmp/ws"), handle="h", harness="codex"),
        "model": ModelState(config=None, name="model-a", effort="high", efforts=("high",)),
        "activity": ActivityState(
            busy=False,
            status=Activity.READY,
            note=None,
            auto_shell=False,
            usage=Usage(),
            tasks=(),
            frame=0,
        ),
        "display": DisplayState(theme=DARK, width=120, height=24, screen="main", scrolled_up=False),
    }
    values.update(overrides)
    return ShellContext(**values)


def test_shell_rows_reuses_unchanged_header_and_status_right_rows():
    from zettcode.presenters.rows import ShellRows

    rows = ShellRows()
    context = _shell_context()

    left = rows.render_header_left(context)
    assert rows.render_header_left(context) is left
    assert (
        rows.render_header_left(replace(context, session=replace(context.session, harness="claude-code"))) is not left
    )
    for field in ("workspace", "name", "handle"):
        changed = replace(
            context,
            session=replace(context.session, **{field: Path("/tmp/other") if field == "workspace" else "other"}),
        )
        assert rows.render_header_left(changed) is not left

    right = rows.render_header_right(context)
    assert rows.render_header_right(context) is right
    assert rows.render_header_right(replace(context, model=replace(context.model, name="model-b"))) is not right
    assert rows.render_header_right(replace(context, model=replace(context.model, effort="low"))) is not right

    status = rows.render_status_right(context)
    assert rows.render_status_right(replace(context, session=replace(context.session, id="other"))) is status


def test_terminal_safe_fast_path_matches_full_cleaning_for_clean_and_unsafe_text():
    from zettcode.presenters.text import terminal_safe

    assert terminal_safe("plain ascii\nsecond line") == "plain ascii\nsecond line"
    assert terminal_safe("") == ""
    assert terminal_safe("x\ty") == "x   y"
    assert terminal_safe("a\r\nb\rc") == "a\nb\nc"
    assert terminal_safe("coloured \x1b[31mred\x1b[0m") == "coloured red"
    assert terminal_safe("bell\x07") == "bell\ufffd"
    assert terminal_safe("del\x7f") == "del\ufffd"
    assert terminal_safe("中文 幅広") == "中文 幅広"
    assert terminal_safe("nul\x00byte") == "nul\ufffdbyte"


def test_a_running_tool_body_is_cached_while_only_its_duration_changes():
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.presenters.presenters import _RUNNING_BODY_CACHE, ToolPresenter

    class CountingToolPresenter(ToolPresenter):
        calls = 0

        def body_lines(self, entry, width, theme, muted):
            type(self).calls += 1
            return super().body_lines(entry, width, theme, muted)

    _RUNNING_BODY_CACHE.clear()
    try:
        presenter = CountingToolPresenter()
        entry = ToolEntry(
            id=424242,
            call_id="c",
            tool="an-unlisted-tool",
            title="Ran thing",
            text="one\ntwo\n",
            duration=0.1,
        )
        first = presenter.lines(entry, 40, DARK, 0)
        assert CountingToolPresenter.calls == 1
        entry.duration = 1.25
        second = presenter.lines(entry, 40, DARK, 0)
        assert CountingToolPresenter.calls == 1, "a duration change only redraws the heading"
        assert first[1].text.endswith("0.1 s")
        assert second[1].text.endswith("1.2 s")
        assert [line.text for line in first[2:]] == [line.text for line in second[2:]]

        entry.status = EntryStatus.COMPLETED
        presenter.lines(entry, 40, DARK, 0)
        assert CountingToolPresenter.calls == 2, "finishing a row leaves the running-body cache path"
    finally:
        _RUNNING_BODY_CACHE.clear()


def test_running_body_cache_returns_the_same_fitted_rows_as_a_fresh_render():
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.presenters.presenters import _RUNNING_BODY_CACHE, ToolPresenter

    payload = "{" + ", ".join(f'"key{i}": "中' + "x" * 20 + '"' for i in range(8)) + "}"
    entry = ToolEntry(
        id=424243,
        call_id="c",
        tool="mcp_live",
        title="Ran live tool",
        external_arguments=payload,
        expanded=True,
        status=EntryStatus.RUNNING,
    )
    presenter = ToolPresenter()
    _RUNNING_BODY_CACHE.clear()
    try:
        first = presenter.lines(entry, 24, DARK, 0)
        entry.duration = 2.0
        cached = presenter.lines(entry, 24, DARK, 0)
        assert [line.text for line in cached[2:]] == [line.text for line in first[2:]]
        assert all(line.width <= 24 for line in cached[2:])

        _RUNNING_BODY_CACHE.clear()
        fresh = presenter.lines(entry, 24, DARK, 0)
        assert cached == fresh, "cached rows are exactly what a fresh render builds"

        narrow = presenter.lines(entry, 12, DARK, 0)
        wide = presenter.lines(entry, 60, DARK, 0)
        assert all(line.width <= 12 for line in narrow[2:])
        assert all(line.width <= 60 for line in wide[2:])
        assert max(line.width for line in wide[2:]) > 12, "widths are not shared across cache keys"
        _RUNNING_BODY_CACHE.clear()
        assert narrow == presenter.lines(entry, 12, DARK, 0)
    finally:
        _RUNNING_BODY_CACHE.clear()


def test_running_body_cache_is_bounded():
    from zettcode.plugin_api.entries import ToolEntry
    from zettcode.presenters.presenters import _RUNNING_BODY_CACHE, _RUNNING_BODY_CACHE_LIMIT, ToolPresenter

    _RUNNING_BODY_CACHE.clear()
    try:
        presenter = ToolPresenter()
        for index in range(_RUNNING_BODY_CACHE_LIMIT + 5):
            entry = ToolEntry(id=900000 + index, call_id="c", tool="t", title="Ran t")
            presenter.lines(entry, 40, DARK, 0)
        assert len(_RUNNING_BODY_CACHE) <= _RUNNING_BODY_CACHE_LIMIT
    finally:
        _RUNNING_BODY_CACHE.clear()


def test_running_body_cache_keys_every_non_timing_entry_field():
    from zettcode.plugin_api.entries import ToolEntry
    from zettcode.presenters.presenters import _RUNNING_BODY_CACHE, ToolPresenter

    class CountingToolPresenter(ToolPresenter):
        calls = 0

        def body_lines(self, entry, width, theme, muted):
            type(self).calls += 1
            return super().body_lines(entry, width, theme, muted)

    _RUNNING_BODY_CACHE.clear()
    try:
        presenter = CountingToolPresenter()
        entry = ToolEntry(id=777001, call_id="c", tool="t", title="Ran t", text="one\n")
        presenter.lines(entry, 40, DARK, 0)
        assert CountingToolPresenter.calls == 1

        entry.started_at = 10.0
        entry.duration = 99.0
        entry.block = object()
        entry.block_key = ("x",)
        presenter.lines(entry, 40, DARK, 0)
        assert CountingToolPresenter.calls == 1, "the clock and the block cache slots do not change the body"

        for change in (
            lambda: setattr(entry, "text", "two\nthree\n"),
            lambda: setattr(entry, "expanded", True),
            lambda: setattr(entry, "tool", "other"),
            lambda: setattr(entry, "external_arguments", "{}"),
        ):
            before = CountingToolPresenter.calls
            change()
            presenter.lines(entry, 40, DARK, 0)
            assert CountingToolPresenter.calls == before + 1

        before = CountingToolPresenter.calls
        presenter.lines(entry, 41, DARK, 0)
        assert CountingToolPresenter.calls == before + 1, "width is part of the key"
        presenter.lines(entry, 41, LIGHT, 0)
        assert CountingToolPresenter.calls == before + 2, "theme is part of the key"
    finally:
        _RUNNING_BODY_CACHE.clear()


def test_running_body_cache_draws_fresh_for_an_unhashable_plugin_field():
    from dataclasses import dataclass, field

    from zettcode.plugin_api.entries import ToolEntry
    from zettcode.presenters.presenters import _RUNNING_BODY_CACHE, ToolPresenter

    @dataclass(slots=True, kw_only=True)
    class TaggedEntry(ToolEntry):
        tags: dict[str, str] = field(default_factory=dict)

    _RUNNING_BODY_CACHE.clear()
    try:
        entry = TaggedEntry(id=777002, call_id="c", tool="t", title="Ran t", text="x", tags={"a": "b"})
        assert ToolPresenter().lines(entry, 40, DARK, 0)
        assert _RUNNING_BODY_CACHE == {}, "a row whose fields cannot be hashed is still drawn, just not cached"
    finally:
        _RUNNING_BODY_CACHE.clear()


def test_shell_rows_rebuilds_the_header_when_home_changes(tmp_path, monkeypatch):
    from zettcode.presenters import labels
    from zettcode.presenters.rows import ShellRows

    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    current = [home_a]
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: current[0]))

    def compact(path, *, limit=38):
        return f"{current[0].name}:{path.name}"

    monkeypatch.setattr(labels, "compact_path", compact)
    base = _shell_context()
    context = replace(base, session=replace(base.session, workspace=home_a / "project"))
    rows = ShellRows()

    first = rows.render_header_left(context)
    assert "home-a:project" in first.text()
    current[0] = home_b
    second = rows.render_header_left(context)
    assert second is not first
    assert "home-b:project" in second.text()


def test_shell_rows_rebuilds_the_header_for_workspaces_that_differ_only_in_case():
    from pathlib import PureWindowsPath

    from zettcode.presenters.rows import ShellRows

    rows = ShellRows()
    base = _shell_context()
    # PureWindowsPath equality is case-insensitive on every platform, as Path is on
    # Windows, while the header shows the path's own string: the cache must key the text.
    upper = replace(base, session=replace(base.session, workspace=PureWindowsPath("Q:/ZettCase/Alpha")))
    lower = replace(base, session=replace(base.session, workspace=PureWindowsPath("q:/zettcase/alpha")))
    first = rows.render_header_left(upper)
    second = rows.render_header_left(lower)
    assert first.text().endswith("Q:\\ZettCase\\Alpha")
    assert second is not first
    assert second.text().endswith("q:\\zettcase\\alpha")


def test_shell_rows_rebuilds_the_status_shortcut_when_the_modifier_changes(monkeypatch):
    from zettcode.presenters import labels
    from zettcode.presenters.rows import ShellRows

    rows = ShellRows()
    context = _shell_context()
    monkeypatch.setattr(labels, "OPTION", "Alt")
    alt = rows.render_status_right(context)
    assert rows.render_status_right(context) is alt
    assert "Alt+↑/↓ jump to message" in alt.text()

    monkeypatch.setattr(labels, "OPTION", "Option")
    option = rows.render_status_right(context)
    assert option is not alt
    assert "Option+↑/↓ jump to message" in option.text()


def test_shell_rows_rebuilds_when_a_label_constant_changes(monkeypatch):
    from zettcode.presenters import labels
    from zettcode.presenters.rows import ShellRows

    rows = ShellRows()
    base = _shell_context()
    context = replace(
        base,
        session=replace(base.session, name="a session title long enough to be cut at four columns"),
    )
    left = rows.render_header_left(context)
    monkeypatch.setattr(labels, "TITLE_COLUMNS", 4)
    cut = rows.render_header_left(context)
    assert cut is not left and "\u2026" in cut.text()
    monkeypatch.setattr(labels, "ELLIPSIS", "...")
    narrow = rows.render_header_left(context)
    assert narrow is not cut

    workspace_text = str(context.session.workspace)

    class FakePath:
        @staticmethod
        def home() -> str:
            return workspace_text

    monkeypatch.setattr(labels, "Path", FakePath)
    collapsed = rows.render_header_left(context)
    assert collapsed.text().endswith("~")

    monkeypatch.setattr(labels, "compact_path", lambda path, **_kwargs: "patched-workspace")
    patched = rows.render_header_left(context)
    assert patched is not collapsed and "patched-workspace" in patched.text()

    empty_model = replace(base, model=replace(base.model, name="", effort=""))
    right = rows.render_header_right(empty_model)
    monkeypatch.setattr(labels, "NO_MODEL", "nothing configured")
    newer = rows.render_header_right(empty_model)
    assert newer is not right and "nothing configured" in newer.text()

    status = rows.render_status_right(context)
    original_row = labels.Row
    monkeypatch.setattr(labels, "Row", lambda **kwargs: original_row(**{**kwargs, "lead": ">>"}))
    marked = rows.render_header_left(context)
    assert marked is not patched and marked.text().startswith(">>")
    marked_right = rows.render_header_right(empty_model)
    assert marked_right is not newer and marked_right.text().startswith(">>")
    marked_status = rows.render_status_right(context)
    assert marked_status is not status and marked_status.text().startswith(">>")

    sentinel = original_row(lead=" ")
    monkeypatch.setattr(labels, "header_right", lambda model, effort: sentinel)
    assert rows.render_header_right(empty_model) is sentinel


def test_output_lines_keeps_the_preview_and_expanded_row_limits():
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.presenters.presenters import ToolPresenter
    from zettcode.presenters.text import TOOL_EXPANDED_ROWS, TOOL_PREVIEW_ROWS
    from zettcode.tui import Style

    entry = ToolEntry(
        id=7,
        call_id="c",
        tool="t",
        title="Ran t",
        text="\n".join(f"row {index}" for index in range(TOOL_EXPANDED_ROWS + 20)),
        status=EntryStatus.COMPLETED,
    )
    muted = Style(foreground=DARK.muted)

    preview = ToolPresenter.output_lines(entry, 80, DARK, muted, language=None)
    assert len(preview) == TOOL_PREVIEW_ROWS + 1, "five rows plus the omitted-rows marker"

    entry.expanded = True
    expanded = ToolPresenter.output_lines(entry, 80, DARK, muted, language=None)
    assert len(expanded) == TOOL_EXPANDED_ROWS + 1


def test_shell_command_wrap_keeps_argument_colour_across_wrapped_rows():
    from zettcode.plugin_api.entries import EntryStatus, ShellEntry
    from zettcode.presenters.presenters import ShellPresenter
    from zettcode.tui import Style

    command = (
        'grep -rn "ImportPipeline" '
        "packages/zettcode-engine/src/zettcode/engine/core.py "
        "packages/zettcode-engine/src/zettcode/engine/pipeline.py | head -20"
    )
    entry = ShellEntry(
        id=9,
        call_id="c9",
        tool="bash",
        title="Check call sites",
        description="Check call sites",
        command=command,
        text="1: match",
        status=EntryStatus.COMPLETED,
    )
    muted = Style(foreground=DARK.muted)
    lines = ShellPresenter().body_lines(entry, 96, DARK, muted)
    # The command wraps onto row 2 right inside the second file path; that continuation must stay
    # argument text colour rather than flipping to command/function colour at column 0.
    assert len(lines) >= 2
    row2_spans = [span for span in lines[1].spans[2:] if span.text.strip()]
    first_wrapped = row2_spans[0]
    assert first_wrapped.style.foreground == DARK.code.text
    assert first_wrapped.style.foreground != DARK.code.function
    # The command after the pipe on row 2 must still be highlighted as a shell command.
    head_span = next(span for span in row2_spans if "head" in span.text)
    assert head_span.style.foreground == DARK.code.function


def test_detail_lines_wrap_keeps_string_colour_across_wrapped_rows():
    from zettcode.presenters.presenters import ToolPresenter
    from zettcode.tui import Style

    code = 'message = "' + ("alpha_beta_" * 8) + '"'
    muted = Style(foreground=DARK.muted)
    lines = ToolPresenter.detail_lines(code, 50, DARK, muted, limit=10, language="python")
    assert len(lines) >= 2
    continuation_spans = [span for span in lines[1].spans[1:] if span.text.strip()]
    assert continuation_spans
    assert all(span.style.foreground == DARK.code.string for span in continuation_spans)


def test_read_and_user_presenters_render_inline_terminal_images(tmp_path):
    import struct
    import zlib

    from zettcode.plugin_api.entries import EntryKind, EntryStatus, ReadEntry, TextEntry
    from zettcode.presenters.presenters import ReadPresenter, UserPresenter
    from zettcode.tui import Style
    from zettcode.tui.render import image_rendering_available

    if not image_rendering_available():
        return

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 6, 4, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes([20, 140, 220, 255] * 6) for _ in range(4))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    img_path = tmp_path / "screen.png"
    img_path.write_bytes(png)

    read_entry = ReadEntry(
        id=11,
        call_id="c11",
        tool="read",
        title="Read screen.png",
        picture=True,
        path=str(img_path),
        text="Image screen.png: image/png",
        status=EntryStatus.COMPLETED,
    )
    read_lines = ReadPresenter().body_lines(read_entry, 80, DARK, Style(foreground=DARK.muted))
    assert any("6×4" in line.text for line in read_lines)
    assert any("█" in line.text or "▀" in line.text for line in read_lines)

    user_entry = TextEntry(id=12, kind=EntryKind.USER, text="See attached", images=((png, "image/png"),))
    user_lines = UserPresenter().lines(user_entry, 80, DARK, 0)
    assert any("image #1" in line.text and "6×4" in line.text for line in user_lines)
    assert any("█" in line.text or "▀" in line.text for line in user_lines)


def test_tool_viewport_edge_highlight_marks_boundary_row_scrollbar_and_footer():
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.presenters.presenters import ToolPresenter
    from zettcode.presenters.text import TOOL_EXPANDED_VIEWPORT

    body = "\n".join(f"row-{i:02d}" for i in range(40))
    entry = ToolEntry(
        id=99,
        call_id="c99",
        tool="bash",
        title="Run seq",
        text=body,
        expanded=True,
        status=EntryStatus.COMPLETED,
    )
    presenter = ToolPresenter()

    # Resting at top: calm footer notes "top" without warning highlight.
    resting = presenter.lines(entry, 72, DARK, 0)
    assert "top" in resting[-1].text
    assert "At top" not in resting[-1].text
    assert all(span.style.background is None for span in resting[2].spans)

    # Top edge hit: first viewport row highlighted, scrollbar capped with ▲, footer announces At top.
    entry.scroll_edge = "top"
    at_top = presenter.lines(entry, 72, DARK, 0)
    assert "At top" in at_top[-1].text
    assert any(span.style.foreground == DARK.warning for span in at_top[-1].spans)
    assert at_top[2].spans[-1].text == "\u25b2"
    assert at_top[2].spans[-1].style.foreground == DARK.warning
    assert any(span.style.background is not None for span in at_top[2].spans[:-2])

    # Stale "top" edge while scrolled into the middle must not misreport "At top".
    entry.scroll_offset = 6
    mid = presenter.lines(entry, 72, DARK, 0)
    assert "At top" not in mid[-1].text

    # Bottom edge hit: last viewport row highlighted, scrollbar capped with ▼, footer announces At bottom.
    entry.scroll_offset = 40 - TOOL_EXPANDED_VIEWPORT
    entry.scroll_edge = "bottom"
    at_bottom = presenter.lines(entry, 72, DARK, 0)
    assert "At bottom" in at_bottom[-1].text
    last_body = at_bottom[-2]
    assert last_body.spans[-1].text == "\u25bc"
    assert last_body.spans[-1].style.foreground == DARK.warning
    assert any(span.style.background is not None for span in last_body.spans[:-2])

    # Narrow widths truncate cleanly without overflowing.
    narrow = presenter.lines(entry, 20, DARK, 0)
    assert all(line.width <= 20 for line in narrow)


def test_task_presenter_renders_sanitized_external_live_activity_and_omits_empty_external():
    from zettcode.plugin_api.entries import TaskEntry
    from zettcode.presenters.presenters import TaskPresenter

    presenter = TaskPresenter()
    empty_ext = TaskEntry(
        id=901,
        call_id="c1",
        tool="Task",
        title="Explore",
        external_arguments='{"subagent_type": "Explore"}',
        external_family="task",
        activity="",
    )
    assert presenter.live_lines(empty_ext, 80, DARK.muted) == []

    active_ext = TaskEntry(
        id=902,
        call_id="c2",
        tool="Task",
        title="Explore",
        external_arguments='{"subagent_type": "Explore"}',
        external_family="task",
        activity="\x1b[31mReading app.py\nline2",
    )
    lines = presenter.live_lines(active_ext, 80, DARK.muted)
    assert len(lines) == 1
    assert "\x1b" not in lines[0].text
    assert "\n" not in lines[0].text
    assert "Reading app.py line2" in lines[0].text


def test_web_search_presenter_animates_spinner_while_running_and_stops_when_settled():
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.presenters.presenters import DEFAULT_PRESENTERS, WebSearchPresenter, block_for, tool_color
    from zettcode.presenters.pulse import SPINNER_GLYPHS, SPINNER_STEP_FRAMES
    from zettcode.tui import DONE, FAILED

    for tool_name in ("web_search", "web_search_preview", "web_search_20250305"):
        entry = ToolEntry(
            id=950,
            call_id="ws-1",
            tool=tool_name,
            title="Searched the web",
            status=EntryStatus.RUNNING,
            started_at=0.0,
        )
        presenter = DEFAULT_PRESENTERS.for_entry(entry)
        assert isinstance(presenter, WebSearchPresenter), tool_name
        assert tool_color(tool_name, DARK) == DARK.tools.web_search

        seen_glyphs: list[str] = []
        for step in range(len(SPINNER_GLYPHS)):
            frame = step * SPINNER_STEP_FRAMES
            block = block_for(entry, 60, DARK, frame)
            heading = block.line(1, 60).text
            assert heading.startswith(f"{SPINNER_GLYPHS[step]} Searched the web")
            seen_glyphs.append(heading[0])
        assert seen_glyphs == list(SPINNER_GLYPHS)

        entry.status = EntryStatus.COMPLETED
        settled_a = block_for(entry, 60, DARK, 0).line(1, 60).text
        settled_b = block_for(entry, 60, DARK, SPINNER_STEP_FRAMES * 3).line(1, 60).text
        assert settled_a.startswith(f"{DONE} Searched the web")
        assert settled_a == settled_b
        assert presenter.look(entry, 0) == presenter.look(entry, SPINNER_STEP_FRAMES * 3)

        entry.status = EntryStatus.FAILED
        failed = block_for(entry, 60, DARK, SPINNER_STEP_FRAMES * 5).line(1, 60).text
        assert failed.startswith(f"{FAILED} Searched the web")


def test_presenter_subclass_overriding_handle_disables_pure_dispatch_by_default():
    from zettcode.plugin_api.entries import Entry, EntryKind, TextEntry
    from zettcode.plugin_api.presenters import NextPresenter
    from zettcode.presenters.presenters import DEFAULT_PRESENTERS, NoticePresenter

    class TextDependentNotice(NoticePresenter):
        def handle(self, entry: Entry, next: NextPresenter) -> Presenter:
            if isinstance(entry, TextEntry) and entry.kind is EntryKind.NOTICE and "special" in entry.text:
                return self
            return next(entry)

    assert DEFAULT_PRESENTERS._pure_dispatch is True
    assert TextDependentNotice.pure_dispatch is False
    custom = DEFAULT_PRESENTERS.replacing(TextDependentNotice())
    assert custom._pure_dispatch is False
    special = TextEntry(id=1, kind=EntryKind.NOTICE, text="special alert")
    plain = TextEntry(id=2, kind=EntryKind.NOTICE, text="ordinary alert")
    assert isinstance(custom.for_entry(special), TextDependentNotice)
    assert type(custom.for_entry(plain)) is NoticePresenter
