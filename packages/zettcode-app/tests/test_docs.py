"""Guard bilingual page coverage and the offline terminal asset generator."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from zett_agent.extensions.base import AgentExtension

from zettcode.app.plugins import HOST_LINK, HostLink
from zettcode.app.plugins.loader import terminal_context
from zettcode.app.ui.widgets.welcome import WELCOME
from zettcode.config import ModelConfig, ZettCodeConfig, load_config
from zettcode.engine.plugins.commands import PlainCommandContext
from zettcode.plugin_api.commands import CommandContext, CommandUi
from zettcode.plugin_api.entries import TextEntry
from zettcode.presenters.brand import LOGO_PALETTE, LOGO_PIXELS
from zettcode.presenters.presenters import WelcomePresenter
from zettcode.tui import DARK, Canvas, Style
from zettcode.tui.theme_file import theme_from_toml

#: The repository root: the workspace around this package (``zettcode/``), which holds ``docs/``.
ROOT = Path(__file__).resolve().parents[3]

#: Where the generated palettes live, next to the code that reads them.
THEMES = Path(__file__).resolve().parents[3] / "packages/zettcode-tui/src/zettcode/tui/themes"


def code_blocks(path: str, language: str) -> list[str]:
    text = (ROOT / path).read_text(encoding="utf-8")
    return re.findall(rf"^```{language}[^\n]*\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "README.zh-CN.md",
        "docs/guide/getting-started.md",
        "docs/zh/guide/getting-started.md",
        "docs/guide/config/models.md",
        "docs/zh/guide/config/models.md",
        "docs/guide/config/themes-and-ui.md",
        "docs/zh/guide/config/themes-and-ui.md",
        "docs/guide/config/reference.md",
        "docs/zh/guide/config/reference.md",
    ],
)
def test_documented_config_examples_load_with_the_real_parser(path, tmp_path, monkeypatch):
    from zettcode import config as config_module
    from zettcode._compat import tomllib

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(config_module, "_default_theme_file", lambda: None)
    examples = code_blocks(path, "toml")
    assert examples, f"No config examples found in {path}"

    for example in examples:
        payload = tomllib.loads(example)
        if "base" in payload:
            theme = theme_from_toml(example)
            assert theme.background is None, "Theme examples must preserve the terminal background by default"
            continue
        if "models" not in payload:
            example = '[[models]]\nmodel = "example-model"\ntoken = "example-key"\n\n' + example
        target = tmp_path / "config.toml"
        target.write_text(example, encoding="utf-8")
        config = load_config(tmp_path, path=target)
        assert config.workspace == tmp_path.resolve()
        for model in config.models:
            if model.model.startswith("deepseek") and model.anthropic:
                # The web-search example: DeepSeek's Anthropic-compatible endpoint, the only one it is searched on.
                assert model.base_url == "https://api.deepseek.com/anthropic"
                assert model.web_search is True and model.can_search is True
                assert model.search_name == "web_search_20250305"
            elif model.model.startswith("deepseek"):
                assert model.base_url == "https://api.deepseek.com"
                assert model.responses_api is False
                assert model.compaction_max_tokens == 800_000
                assert model.multimodal is (model.model == "deepseek-flash")


@pytest.mark.parametrize("path", ["docs/guide/extend/skills-and-mcp.md", "docs/zh/guide/extend/skills-and-mcp.md"])
def test_documented_mcp_examples_parse_without_starting_servers(path):
    import json

    from zett_agent.extensions.mcp import McpConfiguration

    examples = code_blocks(path, "json")
    assert len(examples) == 2
    local, remote = [McpConfiguration.from_mapping(json.loads(example)) for example in examples]
    assert local.servers[0].command == "npx"
    assert local.servers[0].args == ("-y", "chrome-devtools-mcp@latest")
    assert remote.servers[0].url == "http://127.0.0.1:9000/mcp"


class ExampleCommandUi(CommandUi):
    def __init__(self):
        self.events = []

    def markdown(self, text):
        self.events.append(("markdown", text))

    def notice(self, text):
        self.events.append(("notice", text))

    def error(self, text):
        self.events.append(("error", text))

    def notify(self, text, *, level="info"):
        self.events.append((level, text))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paths",
    [
        ("docs/guide/extend/plugin-quickstart.md", "docs/guide/extend/plugin-guides.md"),
        ("docs/zh/guide/extend/plugin-quickstart.md", "docs/zh/guide/extend/plugin-guides.md"),
    ],
)
async def test_documented_plugin_registers_and_runs_its_command(paths, tmp_path):
    examples = [block for path in paths for block in code_blocks(path, "python")]
    # The original examples plus child hooks, rendering aliases, plugin tips and help notes.
    assert len(examples) == 20
    namespace = {}
    for example in examples:
        exec(compile(example, paths[0], "exec"), namespace)
    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="example-model", token="example-key"),),
        plugins_dir=tmp_path / "plugins",
        plugins_file=tmp_path / "off.json",
    )
    from zettcode.engine.plugins import load_plugins

    helpful = namespace["HelpfulTips"]
    bundle = load_plugins(config, builtins=(helpful,), entry_points=[])
    assert bundle.failures == () and bundle.tips == helpful.tips != ()

    ctx = terminal_context(config)
    plugin = namespace["Greeter"]()
    plugin.activate(ctx)
    assert [command.name for command in ctx.tui.registered_commands] == ["/greet"]
    ui = ExampleCommandUi()
    result = await ctx.tui.registered_commands[0].handler(CommandContext(argument="Ada", ui=ui))
    assert result.notification == "hello Ada"
    assert ui.events == []

    progress_handler = namespace["greet"]
    result = await progress_handler(plugin, CommandContext(argument="", ui=ui))
    assert ui.events == [("error", "Usage: /greet <name>")]
    assert result.message == ""
    ui.events.clear()
    result = await progress_handler(plugin, CommandContext(argument="Ada", ui=ui))
    assert ui.events == [("notice", "Preparing a greeting…")]
    assert result.message == "## Hello\n\nWelcome, Ada."

    # The window hooks are told, not routed to: both handlers exist on the class the page declares.
    away = namespace["Away"]()
    assert callable(away.focused) and callable(away.ended)
    away.focused(False)
    away.ended(True)

    # The slow-command example runs too: the work is what the shell awaits, and the answer is a quote.
    class _Ask:
        asked: list[str] = []

        async def ask(self, question, *, cache="read", timeout=None, origin="reader", watched=None):
            _Ask.asked.append(origin)
            return "All green."

    link = HostLink()
    recap = namespace["Recap"]()
    recap.activate(terminal_context(config, {HOST_LINK: link}))
    link.attach(SimpleNamespace(client=SimpleNamespace(session=_Ask())))  # type: ignore[arg-type]
    pending = await recap.recap(None)
    assert pending.intro and pending.run is not None
    assert (await pending.run).message == "> All green."
    # The example asks as the plugin, which is what keeps the exchange out of a resumed transcript.
    assert _Ask.asked == ["recap"]

    # A plugin's settings are declared with their defaults, and the values in effect come back.
    declared = terminal_context(config).settings.declare(after_seconds=180, quiet=False)
    assert declared == {"after_seconds": 180, "quiet": False}

    # The document example answers with the field beside the old ones, so a client that predates it still shows text.
    result = namespace["notes"](PlainCommandContext(argument=""))
    assert result.markdown.startswith("# ") and "- " in result.markdown and result.message == ""

    # The provider example is run as written: what the page says a plugin can offer is what loads.
    described = terminal_context(config)
    namespace["Acme"]().activate(described)
    (provider,) = described.providers
    assert (provider.name, provider.label, provider.api) == ("acme", "Acme AI", "chat")
    assert provider.base_url == "https://api.acme.example/v1" and provider.token_env == "ACME_API_KEY"
    assert [model.model for model in provider.models] == ["acme-large", "acme-small"]
    assert provider.models[0].shown_name == "Acme Large" and provider.models[0].context_window == 200_000

    # The extension example is run as written too, with a stand-in for the extension it names.
    class AuditExtension(AgentExtension):
        name = "audit"

    namespace["AuditExtension"] = AuditExtension
    handed = terminal_context(config)
    namespace["Audit"]().activate(handed)
    assert [type(contribution.extension) for contribution in handed.extensions] == [AuditExtension]

    # The trigger example is run as written: one machine-wide trigger, registered with its handler.
    watching = terminal_context(config)
    namespace["Heartbeat"]().activate(watching)
    (registration,) = watching.agent.triggers
    assert (registration.name, registration.trigger.scope.value) == ("every-minute", "machine")


@pytest.fixture
def render_terminal():
    path = ROOT / "docs/scripts/render_terminal.py"
    spec = importlib.util.spec_from_file_location("render_terminal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _guide_slug(root: Path, path: Path) -> str:
    """Return the URL slug relative to ``docs/guide/`` (or ``docs/zh/guide/``) for a markdown file."""
    rel = path.relative_to(root).as_posix().removesuffix(".md")
    if rel == "index":
        return ""
    if rel.endswith("/index"):
        return rel.removesuffix("index")
    return rel


def test_every_english_guide_page_has_a_chinese_counterpart():
    en_root = ROOT / "docs/guide"
    zh_root = ROOT / "docs/zh/guide"
    english = {path.relative_to(en_root).as_posix() for path in en_root.rglob("*.md")}
    chinese = {path.relative_to(zh_root).as_posix() for path in zh_root.rglob("*.md")}

    assert english == chinese
    assert "index.md" in english


@pytest.mark.parametrize("path", ["docs/guide/terminal/commands.md", "docs/zh/guide/terminal/commands.md"])
def test_the_harness_row_promises_the_limits_the_command_uses(path):
    """The two numbers a reader is told about are the command's own constants, not a second copy of them."""
    from zettcode.jit_harness.brief import MAX_DESCRIPTION, MAX_SHOWN

    (row,) = [
        line for line in (ROOT / path).read_text(encoding="utf-8").splitlines() if line.startswith("| `/harness` |")
    ]
    for number in (MAX_DESCRIPTION, MAX_SHOWN):
        assert re.search(rf"(?<!\d){number}(?!\d)", row), row


def test_the_terminal_preview_is_offline_deterministic_and_leaves_no_workspace(render_terminal, monkeypatch):
    def refuse_start(*args, **kwargs):
        raise AssertionError("Documentation assets must never start a model or contact an API")

    monkeypatch.setattr(render_terminal.ZettCodeEngine, "start", refuse_start)
    before = Path.cwd()
    real_cleanup = render_terminal.tempfile.TemporaryDirectory.cleanup

    def cleanup(directory):
        assert Path.cwd() == before, "Windows cannot remove a temporary directory while it is the current directory"
        real_cleanup(directory)

    monkeypatch.setattr(render_terminal.tempfile.TemporaryDirectory, "cleanup", cleanup)
    first = render_terminal.preview()
    second = render_terminal.preview()

    assert Path.cwd() == before
    assert render_terminal.svg(first) == render_terminal.svg(second)
    first_terminal = render_terminal.terminal_svg()
    assert first_terminal == render_terminal.terminal_svg()
    text = "\n".join("".join(cell.character for cell in row) for row in first.cells)
    assert "~/projects/api" in text
    assert "ZettCode" in text
    assert "Finish tasks faster with a token-saving JIT harness" in text
    assert "/help  ·  Shift+Tab sidebar  ·  Ctrl+\\ toggle  ·  Ctrl+X k switch" in text
    assert "Workspaces" in text
    assert "Pagination for /users" in text
    assert "DeepSeek-V4.1-Flash" in text
    assert "ctx 38.6%" in text
    assert "49.4k/128.0k" in text
    assert "Your model" not in text
    assert "ultra" in text
    assert "example-token" not in text
    assert "zettcode-docs-" not in text
    assert "zettcode-docs-" not in first_terminal


def test_published_brand_assets_match_the_terminal_preview(render_terminal):
    # The site and extension share an SVG; the terminal preview uses the compact text banner.
    assert (ROOT / "docs/public/logo.svg").read_text(encoding="utf-8").replace("<title>ZettCode</title>\n  ", "") == (
        ROOT / "clients/vscode/media/logo.svg"
    ).read_text(encoding="utf-8").replace("<title>ZettCode</title>\n  ", "")
    canvas = render_terminal.preview()
    animated = render_terminal.terminal_svg()
    assert (ROOT / "docs/public/terminal.svg").read_text(encoding="utf-8") == animated
    for marker in ("@keyframes zc-show", "@keyframes zc-rest", "@keyframes zc-pet", "prefers-reduced-motion"):
        assert marker in animated, f"the terminal preview lost its animation marker {marker!r}"
    lines = WelcomePresenter().lines(TextEntry(id=0, kind="welcome", text=WELCOME), canvas.width - 4, DARK, 0)
    # The conversation follows the tail, so the top of the welcome can scroll out of the preview.
    title = next(line.text for line in lines if "ZettCode" in line.text)
    assert any(("  " + title) in "".join(cell.character for cell in row) for row in canvas.cells)


def test_the_terminal_svg_animates_only_the_header_and_the_flapping_pet(render_terminal):
    root = ElementTree.fromstring(render_terminal.terminal_svg())
    ns = "{http://www.w3.org/2000/svg}"
    groups = list(root.iter(f"{ns}g"))
    animated_classes = {"zc-show", "zc-rest", "zc-pet"}
    sequence = [group.get("class") for group in groups if group.get("class") in animated_classes | {"zc-static"}]
    assert sequence[0] == "zc-static", "the static fallback must sit under every animated group"
    assert {"zc-show", "zc-rest", "zc-pet"} <= set(sequence)

    view_box = tuple(float(value) for value in root.attrib["viewBox"].split())
    bounds: dict[str, set[tuple[float, float, float, float]]] = {}
    for group in groups:
        if group.get("class") not in animated_classes:
            continue
        background = group[0]
        assert background.tag == f"{ns}rect"
        x, y, width, height = (float(background.get(name)) for name in ("x", "y", "width", "height"))
        assert 0 < width <= view_box[2] and 0 < height <= view_box[3]
        for node in list(group)[1:]:
            if node.tag == f"{ns}rect":
                nx, ny, nw, nh = (float(node.get(name)) for name in ("x", "y", "width", "height"))
                assert x <= nx and nx + nw <= x + width and y <= ny and ny + nh <= y + height
            elif node.tag == f"{ns}text":
                nx, ny = float(node.get("x")), float(node.get("y"))
                assert x <= nx <= x + width and y < ny <= y + height
        bounds.setdefault(group.get("class"), set()).add((x, y, width, height))

    header = bounds["zc-show"] | bounds["zc-rest"]
    assert len(header) == 1
    header_x, header_y, header_width, header_height = next(iter(header))
    assert (header_x, header_y, header_width, header_height) == (0.0, 0.0, view_box[2], 20.0)
    static_group = next(group for group in groups if group.get("class") == "zc-static")
    static_rect = static_group[0]
    assert static_rect.tag == f"{ns}rect"
    assert tuple(float(static_rect.get(name)) for name in ("x", "y", "width", "height")) == (
        0.0,
        0.0,
        view_box[2],
        20.0,
    )
    assert len(bounds["zc-pet"]) == 1
    pet_x, pet_y, pet_width, pet_height = next(iter(bounds["zc-pet"]))
    assert 0 <= pet_x and pet_x + pet_width <= view_box[2]
    assert header_height <= pet_y and pet_y + pet_height <= view_box[3]
    assert 0 < pet_width < view_box[2] and header_height < pet_height < view_box[3]

    pet_groups = [group for group in groups if group.get("class") == "zc-pet"]
    assert len(pet_groups) >= 2
    frames = {tuple(ElementTree.tostring(child) for child in group) for group in pet_groups}
    assert len(frames) == len(pet_groups), "every pet frame must differ in its rendered cells"
    style = next(node.text or "" for node in root.iter(f"{ns}style"))
    assert ".zc-animated > g { opacity: 0; }" in style
    reduced = style.split("@media (prefers-reduced-motion: reduce)", 1)[1]
    assert ".zc-show, .zc-rest, .zc-pet { animation: none; }" in reduced


def test_logo_svg_preserves_every_shared_pixel(render_terminal):
    root = ElementTree.fromstring(render_terminal.logo_svg())
    canvas_size = max(len(LOGO_PIXELS[0]), len(LOGO_PIXELS)) * 2 + 4
    assert root.attrib["viewBox"] == f"0 0 {canvas_size} {canvas_size}"
    assert root.attrib["shape-rendering"] == "crispEdges"
    pixels = [["."] * canvas_size for _ in range(canvas_size)]
    palette = {colour: pixel for pixel, colour in LOGO_PALETTE.items()}
    for path in root.findall("{http://www.w3.org/2000/svg}path"):
        commands = re.findall(r"M(\d+) (\d+)h(\d+)v(\d+)h-(\d+)Z", path.attrib["d"])
        assert (
            "".join(f"M{left} {top}h{width}v{height}h-{back}Z" for left, top, width, height, back in commands)
            == path.attrib["d"]
        )
        for left, top, width, height, back in commands:
            assert width == back
            for row in range(int(top), int(top) + int(height)):
                for column in range(int(left), int(left) + int(width)):
                    assert pixels[row][column] == ".", "Brand pixels must never overlap or hide another colour"
                    pixels[row][column] = palette[path.attrib["fill"]]
    pad_x = (canvas_size - len(LOGO_PIXELS[0]) * 2) // 2
    pad_y = (canvas_size - len(LOGO_PIXELS) * 2) // 2
    expected = ["." * canvas_size] * pad_y
    for row in LOGO_PIXELS:
        expected.extend(["." * pad_x + "".join(pixel * 2 for pixel in row) + "." * pad_x] * 2)
    expected.extend(["." * canvas_size] * pad_y)
    assert ["".join(row) for row in pixels] == expected


def test_a_failed_preview_restores_the_working_directory(render_terminal, monkeypatch):
    def fail_to_paint(self):
        raise RuntimeError("paint failed")

    monkeypatch.setattr(render_terminal.Canvas, "__post_init__", fail_to_paint)
    before = Path.cwd()

    with pytest.raises(RuntimeError, match="paint failed"):
        render_terminal.preview()

    assert Path.cwd() == before


def test_the_terminal_svg_escapes_text_and_does_not_duplicate_wide_glyphs(render_terminal):
    canvas = Canvas(12, 1)
    canvas.draw_text(0, 0, '<script>&"中', Style(foreground="#123456"))

    source = render_terminal.svg(canvas)
    root = ElementTree.fromstring(source)
    text = "".join(node.text or "" for node in root.iter("{http://www.w3.org/2000/svg}text"))

    assert text == '<script>&"中'
    assert "<script>" not in source
    assert source.count("中") == 1
    assert "\x1b" not in source


# -- the guide's contents, its links, and the screens it shows ---------------------------------------------------


def _node_slug(text: str) -> str:
    """Return the anchor VitePress gives a heading: lower-cased, punctuation dropped, spaces to dashes."""
    return re.sub(r"[^\w\u4e00-\u9fff\- ]", "", text.strip().lower()).replace(" ", "-")


def _headings(path: Path) -> set[str]:
    """Return the anchors a page answers to: an explicit ``{#id}``, or the one its heading text gets."""
    found: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#{1,6}\s+(.*)$", line)
        if match is None:
            continue
        text = match.group(1).strip()
        explicit = re.search(r"\{#([^}]+)\}\s*$", text)
        found.add(explicit.group(1) if explicit else _node_slug(re.sub(r"\{#([^}]+)\}\s*$", "", text)))
    return found


def _navigation(language: str) -> dict:
    """Read the sidebar and menus the site really builds, by running its own ``navigation.ts``."""
    script = (
        "import { navigation } from "
        f'"{ROOT}/docs/.vitepress/navigation.ts";'
        f"console.log(JSON.stringify(navigation({language!r})));"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"node cannot run the site's navigation: {result.stderr[-300:]}")
    return json.loads(result.stdout)


def _linked_slugs(navigation: dict, prefix: str, *, menus: bool = True) -> list[str]:
    """Return every page the sidebar links to, in order and subgroups included; optionally the menus too."""
    found: list[str] = []

    def visit(item: dict) -> None:
        link = item.get("link")
        if link and link.startswith(prefix):
            found.append(link[len(prefix) :])
        for child in item.get("items", ()):
            visit(child)

    for group in navigation["sidebar"][prefix]:
        visit(group)
    if menus:
        for menu in navigation["nav"]:
            for item in menu.get("items", ()):
                visit(item)
    return found


@pytest.mark.parametrize(
    "language,prefix,directory", [("en", "/guide/", "docs/guide"), ("zh", "/zh/guide/", "docs/zh/guide")]
)
def test_every_guide_page_is_reachable_from_the_sidebar(language, prefix, directory):
    """A page that exists but is not in the sidebar can only be found by guessing its address."""
    navigation = _navigation(language)
    linked = _linked_slugs(navigation, prefix, menus=False)
    root = ROOT / directory
    pages = {_guide_slug(root, path) for path in root.rglob("*.md")}

    assert pages - set(linked) == set(), "every page is listed"
    assert set(linked) <= pages, "and nothing listed is missing"
    assert len(linked) == len(set(linked)), "no page listed twice"
    if prefix in ("/guide/", "/zh/guide/"):
        assert "config/context-and-usage" in linked and "external-harnesses/foreground" in linked

    menu_links = [
        link for menu in navigation["nav"] for link in _linked_slugs({"sidebar": {prefix: []}, "nav": [menu]}, prefix)
    ]
    assert set(menu_links) <= pages


def test_guide_sidebar_groups_core_topics():
    """Major topic areas are grouped into collapsible sections rather than flattened."""
    navigation = _navigation("en")
    groups = {
        section["text"]: [item["link"] for item in section["items"]] for section in navigation["sidebar"]["/guide/"]
    }

    assert "/guide/config/models" in groups["Configuration & Models"]
    assert "/guide/config/context-and-usage" in groups["Configuration & Models"]
    assert "/guide/external-harnesses/foreground" in groups["External Harnesses"]
    assert "/guide/extend/plugin-quickstart" in groups["Extend & Plugins"]


def test_every_guide_link_points_at_a_page_and_an_anchor_that_exists():
    """A guide link is checked against the files themselves: a renamed heading must not leave a dead anchor."""
    en_root = ROOT / "docs/guide"
    zh_root = ROOT / "docs/zh/guide"
    anchors = {_guide_slug(en_root, path): _headings(path) for path in en_root.rglob("*.md")}
    anchors |= {f"zh/{_guide_slug(zh_root, path)}": _headings(path) for path in zh_root.rglob("*.md")}
    broken: list[str] = []
    for path in sorted(en_root.rglob("*.md")) + sorted(zh_root.rglob("*.md")):
        # An image is checked by the picture test; strip it here so its path is not read as a link.
        text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", path.read_text(encoding="utf-8"))
        for link in re.findall(r"\]\((/[^)\s]+)\)", text):
            if link.startswith(
                (
                    "#",
                    "/sdk/",
                    "/zh/sdk/",
                    "/server/",
                    "/zh/server/",
                    "/vscode/",
                    "/zh/vscode/",
                    "/typescript/",
                    "/zh/typescript/",
                )
            ):
                continue
            target, _, anchor = link.partition("#")
            page = target.removeprefix("/zh/guide/") if target.startswith("/zh/") else target.removeprefix("/guide/")
            page = f"zh/{page}" if target.startswith("/zh/") else page
            if page not in anchors:
                broken.append(f"{path.relative_to(ROOT)}: {link} names no page")
            elif anchor and anchor not in anchors[page]:
                broken.append(f"{path.relative_to(ROOT)}: {link} names no heading")

    assert broken == []


def test_every_picture_the_guide_shows_is_published():
    """The clips below the pictures are the page's own words; the files they name must be in ``docs/public``."""
    broken: list[str] = []
    for path in sorted((ROOT / "docs/guide").rglob("*.md")) + sorted((ROOT / "docs/zh/guide").rglob("*.md")):
        for source in re.findall(r"!\[[^\]]*\]\((/[^)\s]+)\)", path.read_text(encoding="utf-8")):
            if not (ROOT / "docs/public" / source.removeprefix("/")).is_file():
                broken.append(f"{path.relative_to(ROOT)}: {source}")

    assert broken == []


def test_published_screens_match_the_widgets_that_paint_them():
    """The pictures are generated, not drawn: this fails when a widget changes and they were not regenerated."""
    module = _render_screens()

    for name, text in module.render_all().items():
        published = ROOT / "docs/public/screens" / name
        assert published.is_file(), f"{name} was never written"
        assert published.read_text(encoding="utf-8") == text, (
            f"{name} is out of date: run docs/scripts/render_screens.py"
        )


def test_the_screens_agree_with_what_the_guide_says_about_them():
    """Every figure the pages quote is on the picture they quote it from, so the prose cannot drift from the sample."""
    module = _render_screens()
    pictures = {
        name: "".join("".join(cell.character for cell in row) for row in paint().cells)
        for name, paint, _ in module.SCREENS
    }
    quoted = {
        "usage-models": ("3.14M tokens", "43 req · 3 sessions", "61.07%", "2.40M", "55.6/s decode", "Cache"),
        "usage-sessions": ("Fix the parser crash", "76.51%", "1.45M", "Pagination for /use", "43 req · 3 sessions"),
        "usage-calendar": (
            "Sat 17 Oct 2026",
            "16 active days · longest streak 4",
            "168K tokens",
            "43 req · 3 sessions",
        ),
        "usage": (
            "4.71B tokens",
            "25,373 req · 236 sessions",
            "98.61%",
            "deepseek-flash",
            "7 models in this workspace",
            "t range:30d",
        ),
        "context": (
            "103,241 / 200,000",
            "51.6%",
            "compacts at 160,000 tokens (80.0%)",
            "62,069",
            "60.1%",
            "Workspace",
            "~/projects/api",
            "Session",
        ),
        "context-near": ("158,900 / 200,000", "1,100", "Compaction summary", "93,654"),
        "context-resumed": ("84,000 / 200,000", "pending", "42.0%"),
        "hub": (
            "UPTIME",
            "LAST",
            "TITLE",
            "HARNESS",
            "WORKSPACE",
            "Review word-level diff emphasis",
            "/work/zett-agent",
        ),
    }
    for name, figures in quoted.items():
        for figure in figures:
            assert figure in pictures[name], f"{name} does not show {figure!r}"


def test_the_usage_snapshot_is_offline_consistent_and_anonymous(monkeypatch):
    module = _render_screens()
    snapshot = sys.modules["usage_snapshot"]

    def refuse(*args, **kwargs):
        raise AssertionError("The usage snapshot must never read a user's ledger")

    monkeypatch.setattr("zettcode.engine.storage.ledger.LedgerReader.read", refuse)
    monkeypatch.setattr("zettcode.engine.storage.ledger.GlobalLedgerReader.read", refuse)
    usage = module.snapshot_usage()
    assert len(usage.sessions) == snapshot.SESSION_COUNT == 236
    assert all(session.title is None for session in usage.sessions)

    from zettcode.sdk.translation import slice_workspace_usage

    sliced = slice_workspace_usage(usage, module.USAGE_WINDOW, module.USAGE_TODAY)
    assert len(sliced.sessions) == 236
    assert len(sliced.models) == 7
    assert len(sliced.days) == 28
    assert sliced.total.requests == 25_373
    assert sliced.total.cache_reported and all(model.tokens.cache_reported for model in sliced.models)
    assert sliced.total.total_tokens == sum(day.tokens.total_tokens for day in sliced.days)
    assert sliced.total.requests == sum(model.tokens.requests for model in sliced.models)
    for day in sliced.days:
        assert day.tokens.requests == sum(model.tokens.requests for model in day.models)
        assert day.tokens.total_tokens == sum(model.tokens.total_tokens for model in day.models)
        assert day.tokens.cache_reported
        assert sum(tokens for _, tokens in day.hours) == day.tokens.total_tokens


def test_every_shipped_theme_is_the_one_the_generator_writes():
    """The 16 files are generated, and nothing else notices when one is edited by hand.

    ``palette_data.py`` writes the same text ``--export-themes`` writes; a theme that drifted from it — a hand edit,
    or a generator change that was never exported — is a palette no test would otherwise see.
    """
    sys.path.insert(0, str(ROOT / "docs/scripts"))
    try:
        import palette_data
        import palette_gallery
    finally:
        sys.path.remove(str(ROOT / "docs/scripts"))

    written = {palette.key: palette_gallery.toml_of(palette) for palette in palette_data.palettes()}
    shipped = {path.stem: path.read_text(encoding="utf-8") for path in THEMES.glob("*.toml")}
    # Hand-crafted optional studio palettes live outside palette_data.py.
    hand_crafted = {"studio-dark", "studio-light"}
    shipped = {name: text for name, text in shipped.items() if name not in hand_crafted}
    # The two built-in palettes are the code's own defaults, not files: they are what a first start runs on.
    written = {name: text for name, text in written.items() if name in shipped or name not in {"dark", "light"}}

    assert set(shipped) <= set(written), "a theme file names a palette the generator does not write"
    drifted = sorted(name for name, text in written.items() if name in shipped and shipped[name] != text)
    assert drifted == [], drifted


def test_a_read_row_is_measurably_not_a_write_row_in_every_palette():
    """The generator's separation is the promise, so it is asserted in colour space, not as two different strings.

    A read row and a write row sit next to each other often enough that "a different hex" is not enough — rose-pine-dawn
    landed on `#9e6b29` beside `#9e6a23`, ΔE 2.4, which is the just-noticeable difference. The built-in palettes are
    in the check too, since the program starts on one of them.
    """
    sys.path.insert(0, str(ROOT / "docs/scripts"))
    try:
        import palette_data
    finally:
        sys.path.remove(str(ROOT / "docs/scripts"))

    from zettcode.tui import DARK, LIGHT
    from zettcode.tui.theme_file import ThemeCatalog, bundled_themes

    pairs = [(palette.key, palette.theme.tools.read, palette.theme.tools.write) for palette in palette_data.palettes()]
    pairs += [("dark", DARK.tools.read, DARK.tools.write), ("light", LIGHT.tools.read, LIGHT.tools.write)]
    catalog = ThemeCatalog(bundled_themes())
    for extra in ("studio-dark", "studio-light"):
        loaded = catalog.load(extra)
        pairs.append((extra, loaded.tools.read, loaded.tools.write))
    # The number, not the constant: a generator that lowered it would keep this test green while the guide keeps
    # promising ten.
    close = [
        (name, round(palette_data.distance(read, write), 1))
        for name, read, write in pairs
        if palette_data.distance(read, write) < 10
    ]

    assert close == [], close


def _render_screens():
    """Load ``docs/scripts/render_screens.py`` the way the guide's generator is run."""
    sys.path.insert(0, str(ROOT / "docs/scripts"))
    try:
        # `render_screens` imports `render_terminal` by name, and a dataclass in the module needs the module itself
        # registered while its body runs: `module_from_spec` alone leaves that lookup empty.
        spec = importlib.util.spec_from_file_location("render_screens", ROOT / "docs/scripts/render_screens.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["render_screens"] = module
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(ROOT / "docs/scripts"))
    return module
