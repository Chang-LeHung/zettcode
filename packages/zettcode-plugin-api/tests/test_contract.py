"""The plugin contract is the bottom of the graph it defines, and says only what it can keep.

Three things hold the design up, and each is checked where it can be broken: the facade names exactly what it
resolves, importing a contract module pulls nothing of the program in with it, and the registry the presenters are
registered into obeys the priority rule the guide promises.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import zettcode.plugin_api as api
from zettcode.plugin_api.entries import EntryKind, TextEntry
from zettcode.plugin_api.presenters import Presenter, Presenters
from zettcode.tui import DARK, Span, Style, TextLine


def test_the_facade_publishes_what_it_maps_and_every_name_resolves():
    assert sorted(api._EXPORTS) == sorted(api.__all__)
    for name in api.__all__:
        assert getattr(api, name) is not None, name


def test_an_unknown_name_is_an_attribute_error_and_not_a_silent_none():
    with pytest.raises(AttributeError, match="no attribute 'Nothing'"):
        api.Nothing  # noqa: B018


#: The one module that needs the agent framework by its nature: `TuiPlugin` subclasses the engine's `Plugin`, whose
#: hooks are the framework's. Every other module is about rows, commands and widgets and must not drag the runtime in.
NEEDS_THE_AGENT_FRAMEWORK = {"plugin"}

#: What the boot frame must not have loaded: it is drawn before any of these exist.
HEAVY = (
    "zett_agent",
    "pydantic",
    "httpx",
    "zettcode.config",
    "zettcode.engine.core",
    "zettcode.app",
    "zettcode.presenters",
)


def _contract_modules() -> list[str]:
    files = sorted(Path(api.__file__).parent.glob("*.py"))
    return [file.stem for file in files if file.stem != "__init__"]


@pytest.mark.parametrize("module", [name for name in _contract_modules() if name not in NEEDS_THE_AGENT_FRAMEWORK])
def test_importing_a_contract_module_pulls_nothing_of_the_program_in(module: str):
    """The boot frame is drawn before the settings, the runtime or a provider SDK exist, and it imports these.

    Every module is checked, so a new one is held to this without anyone adding it to a list; the one that is the
    agent side of the contract is named above, with the reason.
    """
    script = (
        f"import sys, zettcode.plugin_api.{module}\n"
        f"heavy = {HEAVY!r}\n"
        "print(sorted(name for name in sys.modules if name.split('.')[0] in heavy or any(name.startswith(h) for h in heavy)))\n"
    )

    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)

    assert result.stdout.strip() == "[]", result.stdout


def test_the_modules_that_need_the_agent_framework_are_the_ones_named_and_no_more():
    """Guards the exception list: it can only shrink, because a module that stops needing the framework should say so."""
    needs = []
    for module in _contract_modules():
        script = f"import sys, zettcode.plugin_api.{module}; print('zett_agent' in sys.modules)"
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
        if result.stdout.strip() == "True":
            needs.append(module)
    assert set(needs) == NEEDS_THE_AGENT_FRAMEWORK, needs


def test_the_contract_names_no_implementation_of_itself():
    """The built-in rows, the shell and the loader are written against these modules, never the other way round."""
    files = sorted(Path(api.__file__).parent.glob("*.py"))
    assert len(files) > 8, files
    for file in files:
        body = file.read_text(encoding="utf-8")
        for implementation in ("zettcode.app", "zettcode.presenters"):
            assert f"from {implementation}" not in body and f"import {implementation}" not in body, (
                file.name,
                implementation,
            )


class _Notice(Presenter[TextEntry]):
    def __init__(self, label: str, priority: int = 0) -> None:
        self.label = label
        self.priority = priority  # type: ignore[misc]

    def handle(self, entry, next):
        return self if entry.kind is EntryKind.NOTICE else next(entry)

    def lines(self, entry: TextEntry, width: int, theme, frame: int) -> list[TextLine]:
        return [TextLine((Span(self.label, Style()),))]


def _entry() -> TextEntry:
    return TextEntry(id=1, kind=EntryKind.NOTICE, text="hello")


def test_the_stronger_claim_on_a_row_wins_and_an_equal_one_goes_to_the_later():
    first, second, strong = _Notice("first"), _Notice("second"), _Notice("strong", priority=5)

    assert Presenters([first, second]).for_entry(_entry()) is second
    assert Presenters([strong, first, second]).for_entry(_entry()) is strong


def test_replacing_appends_so_a_plugin_that_registers_last_draws_the_row():
    registry = Presenters([_Notice("built in")])
    mine = _Notice("mine")

    assert registry.replacing(mine).for_entry(_entry()) is mine
    assert registry.replacing(mine).lines(_entry(), 20, DARK, 0)[0].spans[0].text == "mine"


def test_a_presenter_decides_for_itself_and_hands_on_what_it_does_not_claim():
    """The chain asks ``handle``, not a lookup table: a presenter may claim something its kind cannot say."""
    builtin = _Notice("built in")

    class Tagged(Presenter[TextEntry]):
        def handle(self, entry, next):
            return self if entry.text == "tagged" else next(entry)

        def lines(self, entry: TextEntry, width: int, theme, frame: int) -> list[TextLine]:
            return [TextLine((Span("tagged", Style()),))]

    registry = Presenters([builtin, Tagged()])
    tagged = TextEntry(id=2, kind=EntryKind.NOTICE, text="tagged")

    assert registry.for_entry(tagged).__class__ is Tagged
    assert registry.for_entry(_entry()) is builtin, "the next presenter was asked when Tagged passed"
    assert registry.lines(tagged, 20, DARK, 0)[0].spans[0].text == "tagged"


#: What evaluates an annotation, which turns a name that only exists for the type checker into a failure at run time.
#: This is the set of tools this repository uses, not every tool that could: a library that introspects annotations in
#: its own way (`attrs.resolve_types`, `typeguard`, `beartype`) is a new name, added here with its first use.
EVALUATES_ANNOTATIONS = {"get_type_hints", "TypeAdapter", "BaseModel", "create_model", "ConfigDict"}


def test_nothing_in_the_contract_evaluates_an_annotation():
    """The `types` extra is safe only because no annotation here is ever evaluated.

    The contract names the SDK's `Client`, `ModelInfo` and `Usage` in annotations and imports them for the type checker
    alone, so a plugin that does not install the extra still imports every name. That holds while the annotations stay
    strings: the day a contract class is a pydantic model, or something calls `typing.get_type_hints` on one, a name that
    exists only under `TYPE_CHECKING` is a `NameError` for the plugin author. (Today `get_type_hints` already fails on
    nine of these classes, for `Path` and `Theme` as much as for the SDK — which is the same fact seen from the other
    side, and why the guard is on the cause and not on that call succeeding.)

    This reads the contract's own modules. The accident that is likelier is in a *consumer* -- a `TypeAdapter` over a
    contract class in the server, a page resolving hints on one -- and that is
    `packages/zettcode/tests/test_structure.py::test_no_annotation_of_the_plugin_contract_is_evaluated_anywhere`, which
    scans every distribution and allows only the engine's own types to be evaluated.
    """
    offenders: list[str] = []
    for file in sorted(Path(api.__file__).parent.glob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: set[str] = set()
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.keyword) and node.arg == "eval_str":
                names.add("eval_str")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(alias.name.split(".")[-1] for alias in node.names)
                if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "pydantic":
                    names.add("pydantic")
            for name in names & (EVALUATES_ANNOTATIONS | {"eval_str", "pydantic"}):
                offenders.append(f"{file.name}:{node.lineno} uses {name}")

    assert offenders == []


def test_every_facade_name_is_imported_for_the_type_checker():
    """A name only in the lazy map is ``Any`` to mypy; the TYPE_CHECKING block is what types it."""
    tree = ast.parse(Path(api.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.ImportFrom):
                imported.update(alias.asname or alias.name for alias in child.names)
    assert set(api._EXPORTS) <= imported, sorted(set(api._EXPORTS) - imported)


def test_a_switch_drawn_on_a_selected_row_keeps_that_rows_background():
    from zettcode.plugin_api.switch import SWITCH_WIDTH, draw_switch
    from zettcode.tui import Canvas

    canvas = Canvas(20, 1)
    draw_switch(canvas, DARK, 0, 2, 1.0, "#000000", background=DARK.selection)

    cells = canvas.cells[0][2 : 2 + SWITCH_WIDTH]
    assert [cell.style.background for cell in cells] == [DARK.selection] * SWITCH_WIDTH
    rail = "\u2501" * (SWITCH_WIDTH - 1) + "\u25cf"
    assert "".join(cell.character for cell in cells) == rail


def test_modes_are_normalized_when_a_command_or_subcommand_is_made_and_a_bare_string_is_refused():
    from zettcode.plugin_api.commands import Command
    from zettcode.plugin_api.subcommand import Subcommand

    async def handler(_context):  # pragma: no cover - never run here
        return None

    command = Command(name="/tasks", description="", type="plugin", handler=handler, modes=("BOT",))
    assert command.modes == ("bot",)
    assert command.matches_mode("bot") is True
    assert command.matches_mode("general") is False

    subcommand = Subcommand("cancel", modes=["Bot"])
    assert subcommand.modes == ("bot",)
    assert subcommand.matches_mode("bot") is True

    assert Command(name="/all", description="", type="plugin", handler=handler).modes == ()

    with pytest.raises(ValueError, match="not a string"):
        Command(name="/x", description="", type="plugin", handler=handler, modes="bot")
    with pytest.raises(ValueError, match="not a string"):
        Subcommand("x", modes="bot")
    with pytest.raises(ValueError):
        Subcommand("x", modes=("not a mode",))


def test_presenters_cache_tool_aliases_including_none_per_registry():
    from zettcode.plugin_api.presenters import ToolDisplayMode, ToolRenderingAlias

    class Aliases(Presenter):
        def __init__(self) -> None:
            self.calls: list[str] = []

        def tool_rendering_alias(self, name: str) -> ToolRenderingAlias | None:
            self.calls.append(name)
            return ToolRenderingAlias("read", "ssh/") if name == "ssh__read" else None

        def handle(self, entry, next):
            return next(entry)

        def lines(self, entry, width, theme, frame):
            raise AssertionError("alias provider does not draw")

    provider = Aliases()
    registry = Presenters([provider])

    alias = registry.tool_rendering_alias("ssh__read")
    assert alias == ToolRenderingAlias("read", "ssh/")
    assert registry.tool_rendering_alias("ssh__read") == alias
    assert registry.tool_rendering_alias("unknown") is None
    assert registry.tool_rendering_alias("unknown") is None
    assert provider.calls == ["ssh__read", "unknown"], "both hits and misses are cached"

    rebuilt = registry.replacing()
    assert rebuilt.tool_rendering_alias("ssh__read") == alias
    assert provider.calls == ["ssh__read", "unknown", "ssh__read"], "a new registry has its own cache"

    assert registry.with_tool_display(ToolDisplayMode.DETAILED) is registry
    assert registry.with_tool_display(ToolDisplayMode.COMPACT) is not registry
    assert registry.tool_rendering_alias("ssh__read") == alias
    assert provider.calls == ["ssh__read", "unknown", "ssh__read"], "the original registry keeps its own cache"
    display = registry.with_tool_display(ToolDisplayMode.COMPACT)
    assert display.tool_rendering_alias("ssh__read") == alias
    assert provider.calls == ["ssh__read", "unknown", "ssh__read", "ssh__read"]


def test_the_right_margin_mirrors_the_left_and_clamps_to_leave_one_content_column():
    from zettcode.plugin_api.presenters import (
        CONTENT_INDENT,
        CONTENT_RIGHT_MARGIN,
        ReservedRight,
        content_width,
        right_margin,
    )
    from zettcode.tui import LineSource, Span, Style, TextLine

    assert CONTENT_RIGHT_MARGIN == CONTENT_INDENT == 2
    assert [right_margin(width) for width in (1, 2, 3, 4, 5, 20)] == [0, 1, 2, 2, 2, 2]
    assert [right_margin(width, left=2) for width in (1, 2, 3, 4, 5, 20)] == [0, 0, 0, 1, 2, 2]
    assert [content_width(width) for width in (1, 2, 3, 4, 5, 20)] == [1, 1, 1, 2, 3, 18]
    assert [content_width(width, left=2) for width in (1, 2, 3, 4, 5, 20)] == [1, 1, 1, 1, 1, 16]

    laid_out: list[int] = []

    class Recorder(LineSource):
        def count(self, width: int) -> int:
            laid_out.append(width)
            return 1

        def line(self, index: int, width: int) -> TextLine:
            return TextLine((Span("x" * width, Style()),))

    for width in (1, 2, 3, 4, 5, 20):
        wrapped = ReservedRight(Recorder())
        assert wrapped.count(width) == 1
        row = wrapped.line(0, width)
        assert row.width == content_width(width)
        assert row.width <= width - right_margin(width)
    assert laid_out == [content_width(width) for width in (1, 2, 3, 4, 5, 20)]


def test_a_presenter_block_keeps_the_right_margin_and_clamps_on_narrow_widths():
    from zettcode.plugin_api.entries import ToolEntry
    from zettcode.plugin_api.presenters import Presenter, Presenters, content_width, right_margin
    from zettcode.tui import Span, Style, TextLine

    seen: list[tuple[bool, int]] = []

    class GutterFill(Presenter[TextEntry]):
        gutter = True

        def handle(self, entry, next):
            return self

        def lines(self, entry: TextEntry, width: int, theme, frame: int) -> list[TextLine]:
            seen.append((True, width))
            return [TextLine((Span("g" * width, Style()),))]

    class IndentFill(Presenter[TextEntry]):
        def handle(self, entry, next):
            return self

        def lines(self, entry: TextEntry, width: int, theme, frame: int) -> list[TextLine]:
            seen.append((False, width))
            return [TextLine((Span("i" * width, Style()),))]

    registries = {True: Presenters([GutterFill()]), False: Presenters([IndentFill()])}
    entries = {
        False: TextEntry(id=1, kind=EntryKind.NOTICE, text="x"),
        True: ToolEntry(id=2, call_id="c", tool="t", title="Ran t"),
    }
    for width in (1, 2, 3, 4, 5, 6, 12, 40):
        for gutter, entry in entries.items():
            left = 0 if gutter else min(2, max(0, width - 1))
            block = registries[gutter].block(entry, width, DARK, 0)
            row = block.line(0, width)
            assert row.width == width - right_margin(width, left=left), (width, gutter, row.text)
            assert seen[-1] == (gutter, content_width(width, left=left)), (width, gutter)
            assert row.width >= 1


def test_overlay_provider_is_an_abc_and_callable_adapter_handles_zero_and_one_arg_factories():
    from zettcode.plugin_api import CallableOverlayProvider, OverlayContext, OverlayProvider
    from zettcode.tui import Rect, Widget

    class DummyWidget(Widget):
        pass

    with pytest.raises(TypeError):
        OverlayProvider()  # type: ignore[abstract]

    ctx = OverlayContext(area=lambda: Rect(0, 0, 80, 24), busy=lambda: False)
    seen: list[OverlayContext] = []

    zero_arg = CallableOverlayProvider("zero", lambda: DummyWidget(), priority=10)
    one_arg = CallableOverlayProvider("one", lambda c: (seen.append(c), DummyWidget())[1], priority=20)

    assert isinstance(zero_arg, OverlayProvider)
    assert isinstance(zero_arg.build(ctx), DummyWidget)
    assert isinstance(one_arg.build(ctx), DummyWidget)
    assert seen == [ctx]


def test_sidebar_section_provider_is_an_abc_with_safe_default_hooks():
    from zettcode.plugin_api import (
        RESERVED_SIDEBAR_SECTIONS,
        SIDEBAR_SECTION_ID,
        SidebarSectionContext,
        SidebarSectionItem,
        SidebarSectionProvider,
        TuiPlugins,
    )

    with pytest.raises(TypeError):
        SidebarSectionProvider()  # type: ignore[abstract]

    class BookmarksSection(SidebarSectionProvider):
        id = "bookmarks"
        title = "BOOKMARKS"
        priority = 40

        def items(self):
            return (SidebarSectionItem(id="b1", label="README.md", badge="1", pinned=True),)

    provider = BookmarksSection()
    assert SIDEBAR_SECTION_ID.fullmatch(provider.id)
    assert "workspaces" in RESERVED_SIDEBAR_SECTIONS
    assert provider.can_create is False
    assert provider.can_edit is False
    assert provider.can_delete is False
    assert provider.can_pin is False
    ctx = SidebarSectionContext()
    provider.on_activate("b1", ctx)
    provider.on_new(ctx)
    provider.on_edit("b1", ctx)
    provider.on_delete("b1", ctx)
    provider.on_toggle_pin("b1", ctx)
    provider.on_refresh(ctx)
    assert TuiPlugins(sidebar_sections=(provider,)).sidebar_sections == (provider,)


async def test_command_host_provides_safe_defaults_for_workbench_and_bot_hooks(tmp_path: Path):
    from types import SimpleNamespace

    from zettcode.plugin_api import CommandHost

    closed: list[bool] = []

    class MinimalHost(CommandHost):
        @property
        def client(self):
            return SimpleNamespace(
                workspace=tmp_path,
                config=SimpleNamespace(store=tmp_path / "sessions"),
                bot_roles=(),
                session=SimpleNamespace(title="stub"),
            )

        @property
        def commands(self):
            return ()

        @property
        def agent(self):
            return SimpleNamespace()

        @property
        def transcript(self):
            return SimpleNamespace()

        def close_page(self) -> None:
            closed.append(True)

        def request_layout(self) -> None:
            pass

        async def wait_for_frame(self) -> None:
            pass

        def offer(self, command: str) -> None:
            del command

        def quit(self) -> None:
            pass

        def select_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
            del session_id, allow_foreground

        async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
            del session_id, allow_foreground

        async def fork_session(self) -> str:
            return "f"

        def run_operation(self, label: str, operation) -> None:
            del label, operation

        @property
        def draft(self) -> str:
            return ""

        def set_draft(self, text: str) -> None:
            del text

        async def rename_session(self, title: str) -> str:
            return title

        async def run_continue(self) -> None:
            pass

        async def run_side_question(self, question: str, *, draft: str | None = None) -> None:
            del question, draft

        async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
            del text, shown, cache
            return False

        def change_model(self, name):
            return name

        def select_model(self, name) -> None:
            del name

        def change_effort(self, name: str) -> str:
            return name

        def change_permission(self, name: str) -> str:
            return name

    host = MinimalHost()
    assert host.screen_height == 0
    assert host.top_modal is None
    assert host.session_store_root == tmp_path / "sessions"
    assert host.bot_roles == ()
    assert host.is_bot_session_busy("b1") is False
    assert host.bot_session_client("b1") is None
    assert await host.open_bot_session("b1") is None
    assert await host.leave_deleted_bot_session("b1") is None
    host.add_workbench_startup(lambda: None)
    host.add_workbench_cleanup(lambda: None)
    host.add_workbench_async_cleanup(lambda: None)
    host.set_on_session_deleted(None)
    host.set_on_bot_session_bound(None)
    host.set_on_new_bot(None)
    host.set_on_edit_bot(None)
    host.set_on_delete_bot(None)
    host.set_on_activate_bot(None)
    host.set_on_toggle_pin_bot(None)
    host.sync_bot_entries(())
    host.close_modal(None)
    assert closed == [True]
    host.close_modal(object())
    assert closed == [True], "mismatched modal token must not close the current screen"


def test_composer_slot_provider_is_an_abc_and_callable_adapter_handles_zero_and_one_arg_factories():
    from zettcode.plugin_api import (
        COMPOSER_SLOT_NAME,
        CallableComposerSlotProvider,
        ComposerSlotContext,
        ComposerSlotProvider,
        TuiPlugins,
        UiSegment,
    )
    from zettcode.tui import Widget

    class DummySlotWidget(Widget):
        pass

    with pytest.raises(TypeError):
        ComposerSlotProvider()  # type: ignore[abstract]

    ctx = ComposerSlotContext()
    seen: list[ComposerSlotContext] = []
    zero_arg = CallableComposerSlotProvider("zero", lambda: DummySlotWidget(), priority=10)
    one_arg = CallableComposerSlotProvider("one", lambda c: (seen.append(c), DummySlotWidget())[1], priority=20)

    assert COMPOSER_SLOT_NAME.fullmatch(zero_arg.name)
    assert isinstance(zero_arg, ComposerSlotProvider)
    assert isinstance(zero_arg.build(ctx), DummySlotWidget)
    assert isinstance(one_arg.build(ctx), DummySlotWidget)
    assert seen == [ctx]
    assert TuiPlugins(composer_slots=(zero_arg, one_arg)).composer_slots == (zero_arg, one_arg)

    seg = UiSegment("custom", lambda _ctx: "hi", cache_key=lambda _ctx: "k")
    assert seg.cache_key is not None


def test_engine_tui_group_declares_sidebar_section_and_composer_slot_stubs():
    from zettcode.plugin_tui import TuiGroup

    assert isinstance(TuiGroup.sidebar_sections, property)
    assert hasattr(TuiGroup, "register_sidebar_section")
    assert isinstance(TuiGroup.composer_slots, property)
    assert hasattr(TuiGroup, "register_composer_slot")


def test_indented_preserves_line_identity_when_source_row_is_unchanged():
    from zettcode.plugin_api.presenters import Indented
    from zettcode.tui import LineSource, Span, TextLine

    class MutableSource(LineSource):
        def __init__(self) -> None:
            self.row = TextLine((Span("hello"),))

        def count(self, width: int) -> int:
            return 1

        def line(self, index: int, width: int) -> TextLine:
            return self.row

    src = MutableSource()
    indented = Indented(src, columns=2)
    first = indented.line(0, 40)
    second = indented.line(0, 40)
    assert first is second
    assert first.text == "  hello"

    # Mutating the underlying row invalidates the cached indented line immediately.
    src.row = TextLine((Span("world"),))
    third = indented.line(0, 40)
    assert third is not first
    assert third.text == "  world"
