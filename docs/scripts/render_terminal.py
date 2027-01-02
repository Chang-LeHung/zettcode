"""Render a deterministic, offline conversation with the real TUI into SVG.

Run from the repository root with ``uv run python docs/scripts/render_terminal.py``.
The generated image is shared by the README and the documentation homepage.
No model is started, and all session files stay in a temporary directory.

The picture shows the workspace sidebar open with illustrative workspaces and sessions, and the
header loops the ``ultra`` effort show (with a static mid-show frame for readers who turn motion off).
"""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from html import escape
from pathlib import Path
from unittest.mock import patch

from zett_agent.model import ReasoningEffort

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.agent.conversation.shimmer import shimmer_seconds, shimmer_width
from zettcode.app.agent.workbench import BotEntry, TuiSessionState, WorkbenchState
from zettcode.app.plugins.loader import load_terminal_plugins, terminal_plugins
from zettcode.app.ui.app import ZettCodeApp
from zettcode.app.ui.widgets.needs_you_panel import NeedsYouSummary
from zettcode.app.ui.widgets.pet import FRAME_SECONDS
from zettcode.app.ui.widgets.right_sidebar import RightSidebarContainer
from zettcode.app.ui.widgets.workspace_sidebar import SidebarDivider
from zettcode.bots.panel import BotTasksPanel
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.core import ZettCodeEngine
from zettcode.engine.plugins.loader import screen_entry_points
from zettcode.im.adapter import PLATFORM_FEISHU, PLATFORM_TELEGRAM
from zettcode.im.bindings import (
    BindingRuntimeStatus,
    BindingsStore,
    ChannelBinding,
    HubStatusSnapshot,
    make_binding_id,
)
from zettcode.plugin_api.pets import WORKING
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.plugin_api.rows import Row
from zettcode.plugin_api.state import ShellContext
from zettcode.presenters.brand import LOGO_PALETTE, LOGO_PIXELS
from zettcode.presenters.rows import ShellRows
from zettcode.sdk.bot_tasks import BotTask
from zettcode.sdk.bots import BotRecord
from zettcode.sdk.types import Usage
from zettcode.tui import DARK, HEADER, SEPARATOR, Canvas
from zettcode.tui.render import display_width
from zettcode.tui.render.style import Cell

#: The preview is wide enough for both sidebars (Bots/Workspaces + Bot Tasks) and a readable conversation between them.
PREVIEW_WIDTH, PREVIEW_HEIGHT = 156, 41

#: Width of the open workspace sidebar and right Bot Tasks sidebar, in cells.
SIDEBAR_WIDTH = 32
RIGHT_SIDEBAR_WIDTH = 36

#: The fixed clock the illustrative sidebar counts its ages from, and the start of the effort show.
PREVIEW_CLOCK = 1_800_000_000.0

#: The fixed clock of the resting ``ultra`` breathing label, so the picture is the same on every render.
BREATHE_CLOCK = 1.0

#: The moment of the ``ultra`` show the static fallback header and the resting preview show.
STATIC_PROGRESS = 0.32

#: Frames the animated header takes from the start of the show to its resting state, and how long that
#: resting state is held before the show replays.
ANIMATION_FRAMES = 72
ANIMATION_REST_SECONDS = 2.4

#: The model the illustrative conversation runs on.
PREVIEW_MODEL = "DeepSeek-V4.1-Flash"

#: The colour the preview paints the terminal background and the base for an animated header row.
PREVIEW_BACKGROUND = "#232a2e"


def shimmer_span(app: ZettCodeApp) -> float:
    """Return how long the ``ultra`` show runs in the preview's open header, in seconds."""
    model = app.model
    lead = (display_width(model.name) if model is not None else 0) + len(f" {SEPARATOR} ")
    reach = max(app.app.width, shimmer_width(lead, len(app.client.efforts), "ultra"))
    return shimmer_seconds("ultra", reach)


class _PreviewBotCoordinator:
    """Offline in-memory Bot coordinator feeding illustrative tasks into the hero SVG's right sidebar."""

    def __init__(self, api: Path, web: Path) -> None:
        self._bots = {
            "release-bot": BotRecord(
                bot_id="release-bot",
                name="Release Bot",
                workspace=api,
                role="orchestrator",
                worker_permission="full",
                max_concurrency=5,
                pinned=True,
                created_at=PREVIEW_CLOCK - 7200,
                updated_at=PREVIEW_CLOCK - 30,
            ),
            "review-bot": BotRecord(
                bot_id="review-bot",
                name="Review Bot",
                workspace=web,
                role="reviewer",
                worker_permission="safe",
                max_concurrency=5,
                pinned=False,
                created_at=PREVIEW_CLOCK - 3600,
                updated_at=PREVIEW_CLOCK - 600,
            ),
        }
        self._tasks = {
            "release-bot": [
                BotTask(
                    task_id="t-a1b2c3",
                    bot_id="release-bot",
                    title="Add /users pagination",
                    prompt="Implement limit/offset pagination and tests.",
                    status="running",
                    note="Writing cursor-pagination tests on bot/release/page.",
                    branch="bot/release/page",
                    worktree_path=api,
                    daemon_session_id="daemon-release-1",
                    model="DeepSeek-V4.1-Flash",
                    effort="high",
                    permission="full",
                    created_at=PREVIEW_CLOCK - 120,
                    updated_at=PREVIEW_CLOCK - 10,
                ),
                BotTask(
                    task_id="t-90ab12",
                    bot_id="release-bot",
                    title="Audit query indexes",
                    prompt="Verify index coverage for /users ordering.",
                    status="completed",
                    note="Composite index on users(created_at, id) verified.",
                    branch="bot/release/indexes",
                    worktree_path=api,
                    model="DeepSeek-V4.1-Flash",
                    effort="medium",
                    permission="full",
                    created_at=PREVIEW_CLOCK - 900,
                    updated_at=PREVIEW_CLOCK - 600,
                ),
                BotTask(
                    task_id="t-d4e5f6",
                    bot_id="release-bot",
                    title="Update OpenAPI schema",
                    prompt="Regenerate OpenAPI spec for paginated /users.",
                    status="failed",
                    note="Schema check failed: missing 429 response.",
                    branch="bot/release/schema",
                    worktree_path=api,
                    model="DeepSeek-V4.1-Flash",
                    effort="low",
                    permission="safe",
                    created_at=PREVIEW_CLOCK - 300,
                    updated_at=PREVIEW_CLOCK - 240,
                ),
            ],
            "review-bot": [],
        }
        # The panel reads through the coordinator's registry and task store, as the real coordinator does.
        self.registry = self
        self.tasks = self

    def find(self, bot_id: str, *, include_deleting: bool = False) -> BotRecord | None:
        del include_deleting
        return self._bots.get(bot_id)

    def get_bot(self, bot_id: str) -> BotRecord:
        return self._bots[bot_id]

    def list_tasks(self, bot_id: str) -> list[BotTask]:
        return list(self._tasks.get(bot_id, ()))

    def subscribe(self, _listener: Callable[[str], None]) -> Callable[[], None]:
        return lambda: None


def _seed_preview_im_store(root: Path) -> BindingsStore:
    """Populate a deterministic offline IM store so the Bot panel shows live connected channels."""
    store = BindingsStore(root)
    fs_bid = make_binding_id("release-bot", PLATFORM_FEISHU)
    tg_bid = make_binding_id("release-bot", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=fs_bid,
            bot_id="release-bot",
            platform=PLATFORM_FEISHU,
            enabled=True,
            account_name="Release Bot (Feishu)",
        )
    )
    store.upsert(
        ChannelBinding(
            binding_id=tg_bid,
            bot_id="release-bot",
            platform=PLATFORM_TELEGRAM,
            enabled=True,
            account_name="@release_bot",
        )
    )
    store.write_status(
        HubStatusSnapshot(
            pid=4242,
            broker_connected=True,
            updated_at=PREVIEW_CLOCK,
            bindings={
                fs_bid: BindingRuntimeStatus(
                    binding_id=fs_bid,
                    state="connected",
                    account_name="Release Bot (Feishu)",
                    updated_at=PREVIEW_CLOCK,
                ),
                tg_bid: BindingRuntimeStatus(
                    binding_id=tg_bid,
                    state="connected",
                    account_name="@release_bot",
                    updated_at=PREVIEW_CLOCK,
                ),
            },
        )
    )
    return store


def seed_sidebar(app: ZettCodeApp, *, im_root: Path | None = None) -> None:
    """Open both the workspace/Bots sidebar and the right Bot Tasks panel with illustrative offline data.

    The workbench and Bot coordinator are built in memory instead of read from disk, and their clocks are
    fixed, so the picture never shows a real path or age and comes out the same on every machine. The left
    sidebar is focused so the selected row and its key hints are visible alongside the live Bot Tasks panel.
    """
    now = PREVIEW_CLOCK
    home = Path.home() / "projects"
    api, web, docs = home / "api", home / "web", home / "docs"
    workbench = WorkbenchState(api, now=now, clock=lambda: now)
    workbench.sidebar_width = SIDEBAR_WIDTH
    workbench.ensure_workspace(web, added_at=now - 1_000)
    workbench.ensure_workspace(docs, added_at=now - 2_000)
    workbench.upsert_bot(
        BotEntry(
            bot_id="release-bot",
            name="Release Bot",
            workspace=api,
            role="orchestrator",
            status="working",
            running_tasks=1,
            pending_tasks=0,
            pinned=True,
        )
    )
    workbench.upsert_bot(
        BotEntry(
            bot_id="review-bot",
            name="Review Bot",
            workspace=web,
            role="reviewer",
            status="idle",
            running_tasks=0,
            pending_tasks=0,
            pinned=False,
        )
    )
    for session in (
        TuiSessionState(
            key="native:active",
            workspace=api,
            session_id="active",
            title="Pagination for /users",
            effort="ultra",
            status="idle",
            last_activity_at=now - 120,
            pinned=True,
            is_primary_local=True,
        ),
        TuiSessionState(
            key="native:loader",
            workspace=api,
            session_id="loader",
            title="Refactor the config loader",
            status="working",
            last_activity_at=now - 10,
        ),
        TuiSessionState(
            key="native:parser",
            workspace=api,
            session_id="parser",
            title="Fix the parser crash",
            status="idle",
            last_activity_at=now - 3 * 3600,
        ),
        TuiSessionState(
            key="ext:codex:draft",
            workspace=web,
            runtime_kind="external",
            harness_id="codex",
            session_id="draft",
            title="Add the pricing page",
            status="idle",
            last_activity_at=now - 25 * 60,
        ),
        TuiSessionState(
            key="ext:claude-code:auth",
            workspace=web,
            runtime_kind="external",
            harness_id="claude-code",
            session_id="auth",
            title="Audit auth middleware",
            status="idle",
            last_activity_at=now - 2 * 86400,
        ),
        TuiSessionState(
            key="ext:agy:docs",
            workspace=docs,
            runtime_kind="external",
            harness_id="agy",
            session_id="docs",
            title="Rewrite the getting-started guide",
            status="idle",
            last_activity_at=now - 5 * 86400,
        ),
    ):
        workbench.add_session(session)
    workbench.activate_session("native:active")
    app._workbench = workbench
    app._primary_session_key = None
    app._session_title = "Pagination for /users"
    # Show the live Needs you indicator (1 pending approval) alongside the workbench tree.
    app._needs_you_badge_count = lambda: 1  # type: ignore[method-assign]
    app._needs_you_summary = lambda: NeedsYouSummary(  # type: ignore[method-assign]
        total=1,
        approvals=1,
        history_count=4,
    )
    sidebar = app._ensure_sidebar()
    app._sidebar_visible = True
    # Mount the real BotTasksPanel on the right sidebar using the deterministic offline coordinator.
    preview_coord = _PreviewBotCoordinator(api, web)
    resolved_im_root = im_root if im_root is not None else app.agent.runtime.config.workspace / "im"
    im_store = _seed_preview_im_store(resolved_im_root)
    panel = BotTasksPanel(
        coordinator_provider=lambda: preview_coord,  # type: ignore[arg-type]
        bindings_store=im_store,
    )
    app._right_panel_width = RIGHT_SIDEBAR_WIDTH
    app._right_panel_prefs_loaded = True
    app._right_panel_user_override = True
    bot_ctx = RightPanelContext(
        session_id="release-bot",
        mode="bot",
        bot_id="release-bot",
        workspace=api,
        open_modal=lambda _w: None,
        notify=lambda _msg: None,
        request_refresh=lambda: None,
    )
    with patch("zettcode.im.hub.hub_running", lambda _store=None: True):
        body = panel.build(bot_ctx)
    container = RightSidebarContainer(
        title=panel.title or "Bot Tasks",
        body=body,
        on_close=lambda: None,
        on_leave=lambda: None,
    )
    app._right_panel_provider = panel
    app._right_panel_widget = body
    app._right_panel_container = container
    app._right_panel_slot.set_child(container)
    app._right_vrule.set_child(
        SidebarDivider(on_drag=lambda _dx: None, on_drag_end=lambda: None, is_focused=app._right_panel_focused)
    )
    app._right_panel_visible = True
    app.app.focus(sidebar)


class PreviewRows(ShellRows):
    """Keep the real header presentation but never expose a temporary path."""

    def render_header_left(self, context: ShellContext) -> Row:
        """Show the illustrative workspace instead of its temporary directory."""
        row = Row(lead="  ")
        row.add("app", "", f"{HEADER} zettcode").gap()
        row.add("workspace", "", "~/projects/api")
        return row


def preview_plugins() -> tuple[object, ...]:
    """The built-in plugins, with the illustrative header rows in place of the shell's own.

    Everything else a run loads is kept: the presenters that draw the rows, and the palettes. Only the header
    changes, and it changes because the workspace in a documented picture is not the temporary directory the
    preview happens to run in.
    """
    return (PreviewRows(),)


def api_users_body() -> str:
    """The file the sample conversation reads: short enough to show, real enough to count lines for."""
    return "\n".join(
        [
            "from fastapi import APIRouter, HTTPException",
            "",
            "router = APIRouter()",
            '@router.get("/users")',
        ]
    )


@contextmanager
def preview_app(
    dress: Callable[[ZettCodeApp], None] | None = None, *, hero: bool = True
) -> Iterator[tuple[ZettCodeApp, list[float]]]:
    """Yield an offline shell after the scripted conversation, and the clock its effort show reads.

    With ``hero=True`` the shell is the 156-column README/homepage illustration: the workspace sidebar is open
    and the ``ultra`` effort show is playing. With ``hero=False`` it is the resting 100-column conversation
    other pictures overlay (the approval prompt), with no sidebar and no effort animation.

    The working directory is restored and the temporary session files are removed when the context exits,
    even if painting fails. ``now[0]`` is the value the effort animation reads as ``monotonic()``; callers
    set it to choose which instant of the ``ultra`` show is painted.
    """
    previous = Path.cwd()
    runtime: ZettCodeEngine | None = None
    with tempfile.TemporaryDirectory(prefix="zettcode-docs-") as directory:
        try:
            workspace = Path(directory)
            config = ZettCodeConfig(
                workspace=workspace,
                store=workspace / "sessions",
                models=(ModelConfig(model="deepseek-flash", display_model=PREVIEW_MODEL, token="example-token"),),
                reasoning_effort=ReasoningEffort.ULTRA if hero else ReasoningEffort.MEDIUM,
                # The picture shows the companion: it is off in a real start, and the penguin is the one the README wears.
                pet="penguin",
                # Web browsers rarely carry a Nerd Font, so render the published SVG with the 1-cell Unicode icon set.
                icons="unicode",
                statusline_hidden=(),
                skills_enabled=False,
                mcp_enabled=False,
            )
            runtime = ZettCodeEngine.preview(config, terminal_plugins)
            runtime.plugins = load_terminal_plugins(
                config, builtins=preview_plugins(), entry_points=screen_entry_points()
            )
            now = [PREVIEW_CLOCK, BREATHE_CLOCK]
            app = ZettCodeApp(TerminalAgent(runtime), theme=replace(DARK, background=PREVIEW_BACKGROUND))
            app.app.clock = lambda: now[1]
            clock = [0.0]
            app.transcript.clock = lambda: clock[0]
            transcript = app.transcript
            transcript.begin_turn("Add limit/offset pagination to GET /users, and cover it with a test.")
            transcript.start_thinking()
            transcript.append_thinking("I’ll check the route and tests, then add validated pagination.")
            clock[0] = 1.2
            transcript.complete_thinking()
            for call_id, tool, arguments, output in (
                ("read", "read_file", {"file_path": "src/api/users.py"}, api_users_body()),
                (
                    "edit",
                    "edit",
                    {
                        "file_path": "src/api/users.py",
                        "old_string": '@router.get("/users")',
                        "new_string": (
                            '@router.get("/users")\nasync def list_users(limit=Query(20, le=100), offset=0):'
                        ),
                    },
                    "",
                ),
                ("test", "bash", {"command": "pytest tests/test_users.py -q"}, "6 passed in 0.24s"),
            ):
                transcript.start_tool(call_id, tool, arguments)
                clock[0] += 1.0
                transcript.complete_tool(call_id, output, wait=False)
            transcript.append_answer(
                "Added pagination to **GET /users**.\n\n"
                "- `limit` defaults to 20, capped at 100; `offset` starts at 0 and both are validated.\n\n"
                "All six tests pass, including the new pagination checks."
            )
            transcript.settle_wait("Processed for 12s · 09:41")
            app._usage = Usage(
                input_tokens=48_200,
                output_tokens=1_860,
                cache_read_tokens=48_152,
                cache_write_tokens=48,
                reasoning_tokens=640,
                seconds=14.8,
                requests=4,
                context_tokens=49_400,
                cache_reported=True,
            )
            if hero:
                app.app.resize(PREVIEW_WIDTH, PREVIEW_HEIGHT)
            else:
                app.app.resize(100, 41)
                app._session_title = "Pagination for /users"
            app.app.mount()
            if hero:
                seed_sidebar(app, im_root=workspace / "im")
                app._effort_animation = ("high", "ultra", PREVIEW_CLOCK)
            if dress is not None:
                dress(app)
            app.app.request_layout()
            # The checked-in preview shows the Mac shortcut, regardless of the host that renders it.
            with (
                patch("zettcode.app.ui.app.monotonic", lambda: now[0]),
                patch("zettcode.presenters.labels.OPTION", "option"),
            ):
                yield app, now
        finally:
            os.chdir(previous)
            if runtime is not None:
                # The session's lock file is open until it is released, and Windows will not delete an open file.
                runtime.session_locks.release()


def preview(dress: Callable[[ZettCodeApp], None] | None = None, *, hero: bool = True) -> Canvas:
    """Paint one sample conversation without a terminal, network, or user store.

    Args:
        dress: Called with the shell once the conversation is scripted and before it is painted, for a picture
            that shows the same conversation with something open over it — the approval prompt, say.
        hero: Whether to paint the README/homepage illustration (sidebar open, ``ultra`` show mid-frame) rather
            than the resting conversation a picture is overlaid on.
    """
    with preview_app(dress, hero=hero) as (app, now):
        now[0] = PREVIEW_CLOCK + (STATIC_PROGRESS * shimmer_span(app) if hero else 0.0)
        return app.app.render()


#: What a screen reader announces for the home page's picture; the other pictures name themselves.
DEFAULT_TITLE = "ZettCode — illustrative conversation rendered with the actual terminal widgets"

#: Block characters drawn as rectangles, as ``(left, top, width, height)`` in a 10 × 20 cell. The left
#: eighths are what a bar's partial cell is drawn with.
BLOCKS = {
    "█": (0, 0, 10, 20),
    "▀": (0, 0, 10, 10),
    "▄": (0, 10, 10, 10),
    "▐": (5, 0, 5, 20),
    "▌": (0, 0, 5, 20),
    "▏": (0, 0, 1.25, 20),
    "▎": (0, 0, 2.5, 20),
    "▍": (0, 0, 3.75, 20),
    "▋": (0, 0, 6.25, 20),
    "▊": (0, 0, 7.5, 20),
    "▉": (0, 0, 8.75, 20),
}

#: Shade characters drawn as a whole cell at this much of the foreground; the empty track of a bar is the lightest.
SHADES = {"░": 0.25, "▒": 0.5, "▓": 0.75}

#: The size of one terminal cell in SVG units.
CELL_WIDTH, CELL_HEIGHT = 10, 20


def _append_cell(parts: list[str], cell: Cell, column: int, row_index: int) -> None:
    """Append the SVG elements one terminal cell paints, at its place in the grid."""
    if cell.continuation:
        return
    offset_x, offset_y = column * CELL_WIDTH, row_index * CELL_HEIGHT
    style = cell.style
    if style.background and style.background != PREVIEW_BACKGROUND:
        parts.append(
            f'<rect x="{offset_x}" y="{offset_y}" width="{CELL_WIDTH}" height="{CELL_HEIGHT}" '
            f'fill="{style.background}"/>'
        )
    if not cell.character.strip():
        return
    block = BLOCKS.get(cell.character)
    if block is not None:
        left, top, block_width, block_height = block
        parts.append(
            f'<rect x="{offset_x + left:g}" y="{offset_y + top}" width="{block_width:g}" '
            f'height="{block_height}" fill="{style.foreground or DARK.text}"/>'
        )
        return
    shade = SHADES.get(cell.character)
    if shade is not None:
        # A shade is the foreground over the background at a fixed strength, so it reads the same
        # in every font instead of as whatever dither the font's glyph happens to draw.
        parts.append(
            f'<rect x="{offset_x}" y="{offset_y}" width="{CELL_WIDTH}" height="{CELL_HEIGHT}" '
            f'fill="{style.foreground or DARK.text}" fill-opacity="{shade}"/>'
        )
        return
    weight = ' font-weight="700"' if style.bold else ""
    italic = ' font-style="italic"' if style.italic else ""
    parts.append(
        f'<text x="{offset_x}" y="{offset_y + 16}" fill="{style.foreground or DARK.text}"{weight}{italic}>'
        f"{escape(cell.character)}</text>"
    )


def svg(canvas: Canvas, title: str = DEFAULT_TITLE) -> str:
    """Serialize cell colours and glyphs without ANSI or external font assets."""
    width, height = canvas.width * CELL_WIDTH, canvas.height * CELL_HEIGHT
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" '
        'shape-rendering="crispEdges">',
        f"<title>{escape(title)}</title>",
        f'<rect width="{width}" height="{height}" fill="{PREVIEW_BACKGROUND}"/>',
        '<g font-family="SFMono-Regular,Consolas,Liberation Mono,monospace" font-size="16" xml:space="preserve">',
    ]
    for row_index, row in enumerate(canvas.cells):
        for column, cell in enumerate(row):
            _append_cell(parts, cell, column, row_index)
    parts.extend(("</g>", "</svg>"))
    return "\n".join(parts) + "\n"


def _region_svg(canvas: Canvas, x: int, y: int, width: int, height: int) -> str:
    """Return a rectangle of cells as SVG, over an opaque copy of its background so it covers what is beneath."""
    parts = [
        f'<rect x="{x * CELL_WIDTH}" y="{y * CELL_HEIGHT}" width="{width * CELL_WIDTH}" '
        f'height="{height * CELL_HEIGHT}" fill="{PREVIEW_BACKGROUND}"/>'
    ]
    for row_index in range(y, y + height):
        for column in range(x, x + width):
            _append_cell(parts, canvas.cells[row_index][column], column, row_index)
    return "\n".join(parts)


def animated_svg(
    static: Canvas,
    frames: Sequence[Canvas],
    rest: Canvas,
    *,
    seconds: float,
    hold: float,
    pet_frames: Sequence[Canvas] = (),
    pet_region: tuple[int, int, int, int] | None = None,
    pet_cycle: float = 0.0,
    title: str = DEFAULT_TITLE,
) -> str:
    """Serialize the preview with its header cycling through the ``ultra`` show and its penguin flapping.

    Only the animated regions are rebuilt per frame: every header frame paints the header row opaquely,
    and every pet frame paints the pet's rectangle. A static frame sits underneath so a reader who turns
    motion off (or whose viewer does not run CSS animation) still sees the finished picture. Each header
    frame is shown for an equal slice of ``seconds`` through one shared step-end animation whose start is
    the group's ``animation-delay``; after the show, ``rest`` holds for ``hold`` seconds. The pet loops
    independently at ``pet_cycle``.
    """
    if not frames:
        raise ValueError("an animated header needs at least one frame")
    if pet_frames and (pet_region is None or pet_cycle <= 0):
        raise ValueError("animated pet frames need their rectangle and a positive cycle")
    for canvas in (*frames, rest, static, *pet_frames):
        if (canvas.width, canvas.height) != (static.width, static.height):
            raise ValueError("every frame must have the preview's size")
    width, height = static.width * CELL_WIDTH, static.height * CELL_HEIGHT
    duration = seconds + hold
    step = seconds / len(frames)
    show_pct = step / duration * 100.0
    rest_pct = seconds / duration * 100.0
    styles = [
        "<style>",
        ".zc-animated > g { opacity: 0; }",
        f"@keyframes zc-show {{ 0% {{ opacity: 1; }} {show_pct:.4f}% {{ opacity: 0; }} 100% {{ opacity: 0; }} }}",
        f"@keyframes zc-rest {{ 0% {{ opacity: 0; }} {rest_pct:.4f}% {{ opacity: 1; }} 100% {{ opacity: 1; }} }}",
        f".zc-show {{ animation-name: zc-show; animation-duration: {duration:.4f}s; "
        "animation-timing-function: step-end; animation-iteration-count: infinite; }",
        f".zc-rest {{ animation-name: zc-rest; animation-duration: {duration:.4f}s; "
        "animation-timing-function: step-end; animation-iteration-count: infinite; }",
    ]
    if pet_frames:
        pet_step = pet_cycle / len(pet_frames)
        pet_pct = pet_step / pet_cycle * 100.0
        styles.extend(
            [
                f"@keyframes zc-pet {{ 0% {{ opacity: 1; }} {pet_pct:.4f}% {{ opacity: 0; }} 100% {{ opacity: 0; }} }}",
                f".zc-pet {{ animation-name: zc-pet; animation-duration: {pet_cycle:.4f}s; "
                "animation-timing-function: step-end; animation-iteration-count: infinite; }",
            ]
        )
    reduced = ".zc-show, .zc-rest, .zc-pet" if pet_frames else ".zc-show, .zc-rest"
    styles.append(f"@media (prefers-reduced-motion: reduce) {{ {reduced} {{ animation: none; }} }}")
    styles.append("</style>")
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" '
        'shape-rendering="crispEdges">',
        f"<title>{escape(title)}</title>",
        *styles,
        f'<rect width="{width}" height="{height}" fill="{PREVIEW_BACKGROUND}"/>',
        '<g font-family="SFMono-Regular,Consolas,Liberation Mono,monospace" font-size="16" xml:space="preserve">',
    ]
    for row_index in range(1, static.height):
        for column, cell in enumerate(static.cells[row_index]):
            _append_cell(parts, cell, column, row_index)
    parts.extend(
        (
            '<g class="zc-static">',
            _region_svg(static, 0, 0, static.width, 1),
            "</g>",
            '<g class="zc-animated">',
        )
    )
    for index, frame in enumerate(frames):
        delay = index * step
        parts.append(
            f'<g class="zc-show" style="animation-delay:{delay:.4f}s">\n'
            f"{_region_svg(frame, 0, 0, static.width, 1)}\n</g>"
        )
    parts.append(f'<g class="zc-rest">\n{_region_svg(rest, 0, 0, static.width, 1)}\n</g>')
    parts.append("</g>")
    if pet_frames and pet_region is not None:
        x, y, w, h = pet_region
        parts.append('<g class="zc-animated">')
        for index, frame in enumerate(pet_frames):
            delay = index * pet_step
            parts.append(
                f'<g class="zc-pet" style="animation-delay:{delay:.4f}s">\n{_region_svg(frame, x, y, w, h)}\n</g>'
            )
        parts.append("</g>")
    parts.extend(("</g>", "</svg>"))
    return "\n".join(parts) + "\n"


def terminal_svg(title: str = DEFAULT_TITLE) -> str:
    """Return the README and homepage preview, with the ``ultra`` show and the flapping penguin animated."""
    with preview_app() as (app, now):
        seconds = shimmer_span(app)
        frame_count = app.pet.pet.frames(WORKING)
        pet_cycle = FRAME_SECONDS * frame_count
        # The illustrative companion is drawn in its working mood so its awake and flapping poses animate; the
        # shell's own status stays ready because the conversation shown has already finished.
        app.pet._busy = lambda: True
        now[1] = FRAME_SECONDS if frame_count > 1 else 0.0
        frames: list[Canvas] = []
        for index in range(ANIMATION_FRAMES):
            now[0] = PREVIEW_CLOCK + seconds * index / ANIMATION_FRAMES
            frames.append(app.app.render())
        now[0] = PREVIEW_CLOCK + seconds + 1.0
        rest = app.app.render()
        static = frames[min(len(frames) - 1, round(STATIC_PROGRESS * len(frames)))]
        pet_frames: list[Canvas] = []
        pet_region: tuple[int, int, int, int] | None = None
        rect = app.pet.rect
        if not rect.empty:
            pet_region = (rect.x, rect.y, rect.width, rect.height)
            now[0] = PREVIEW_CLOCK + STATIC_PROGRESS * seconds
            for index in range(frame_count):
                now[1] = FRAME_SECONDS * index
                pet_frames.append(app.app.render())
        return animated_svg(
            static,
            frames,
            rest,
            seconds=seconds,
            hold=ANIMATION_REST_SECONDS,
            pet_frames=pet_frames,
            pet_region=pet_region,
            pet_cycle=pet_cycle,
            title=title,
        )


def logo_svg() -> str:
    """Export the optional pixel-art rider as an SVG with transparent margins."""
    pixel_size = 2
    canvas_size = max(len(LOGO_PIXELS[0]), len(LOGO_PIXELS)) * pixel_size + 4
    offset_x = (canvas_size - len(LOGO_PIXELS[0]) * pixel_size) // 2
    offset_y = (canvas_size - len(LOGO_PIXELS) * pixel_size) // 2
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_size} {canvas_size}" fill="none" '
        'shape-rendering="crispEdges">',
        "<title>ZettCode pixel robot</title>",
    ]
    for pixel, colour in LOGO_PALETTE.items():
        paths: list[str] = []
        for row, pixels in enumerate(LOGO_PIXELS):
            column = 0
            while column < len(pixels):
                if pixels[column] != pixel:
                    column += 1
                    continue
                start = column
                while column < len(pixels) and pixels[column] == pixel:
                    column += 1
                length = (column - start) * pixel_size
                paths.append(
                    f"M{offset_x + start * pixel_size} {offset_y + row * pixel_size}h{length}v{pixel_size}h-{length}Z"
                )
        parts.append(f'<path d="{"".join(paths)}" fill="{colour}"/>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def main() -> None:
    """Write the preview and optional logo only to the selected asset paths."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("docs/public/terminal.svg"))
    parser.add_argument("--logo-output", type=Path, help="also regenerate the optional pixel-art logo")
    args = parser.parse_args()
    args.output.write_text(terminal_svg(), encoding="utf-8")
    if args.logo_output is not None:
        args.logo_output.write_text(logo_svg(), encoding="utf-8")


if __name__ == "__main__":
    main()
