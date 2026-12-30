"""The ``git-status`` plugin: the branch and uncommitted line counts in a shell row."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import cast

from zettcode.plugin_api import (
    HOST_LINK,
    HostLink,
    PluginContext,
    ShellContext,
    Span,
    Style,
    TextLine,
    TuiPlugin,
    truncate,
)

from .status import GIT_TIMEOUT, GitStatusCache

__all__ = ["BRANCH_MARK", "GitStatusPlugin"]

#: The mark in front of the branch name: "\uf418" (Nerd Font git-branch).
BRANCH_MARK = "\uf418"

#: The rows a segment may be placed on, and the sides of one row.
POSITIONS = ("header", "status")
SIDES = ("left", "right")

#: The least columns a branch name is shortened to.
MIN_BRANCH_WIDTH = 4


def _choice(value: object, key: str, allowed: tuple[str, ...]) -> str:
    """Return one configured word after checking it against ``allowed``."""
    word = str(value).strip().lower()
    if word == "statusline" and "status" in allowed:
        word = "status"
    if word not in allowed:
        options = " or ".join(f"{option!r}" for option in allowed)
        raise ValueError(f"[plugins.git-status] {key} must be {options}, not {value!r}")
    return word


class GitStatusPlugin(TuiPlugin):
    """Show the git branch and uncommitted added and removed lines in the header or status line."""

    name = "git-status"
    description = "Show the git branch and uncommitted added/removed lines in the header or status line"

    def __init__(self) -> None:
        """Start at the default placement with an empty status cache."""
        self._position = "header"
        self._side = "left"
        self._branch_width = 20
        self._explicit_branch_width = False
        self._icon = BRANCH_MARK
        self._show_diff = True
        self._refresh_seconds = 2.0
        self._timeout_seconds = GIT_TIMEOUT
        self._cache = GitStatusCache()
        self._host_link: HostLink | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Read the placement settings and register the row segment when a screen is attached."""
        if ctx.tui is None:
            return
        given = ctx.settings.declare(
            position="header",
            side="left",
            branch_width=20,
            icon=BRANCH_MARK,
            refresh_seconds=2.0,
            timeout_seconds=GIT_TIMEOUT,
            show_diff=True,
        )
        ctx.settings.describe(
            "position",
            label="Position",
            choices=POSITIONS,
            aliases={"statusline": "status"},
            hint="Row where git status appears (header or status; restart to move rows).",
        )
        ctx.settings.describe(
            "side",
            label="Side",
            choices=SIDES,
            hint="Side of the row for git status (left or right; restart to move rows).",
        )
        ctx.settings.describe(
            "branch_width",
            label="Branch width",
            minimum=MIN_BRANCH_WIDTH,
            hint=f"Maximum columns shown for the branch name (at least {MIN_BRANCH_WIDTH}).",
        )
        ctx.settings.describe(
            "icon",
            label="Branch icon",
            hint="Prefix glyph shown before the branch name.",
        )
        ctx.settings.describe(
            "refresh_seconds",
            label="Refresh (s)",
            minimum=0,
            exclusive_minimum=True,
            hint="Seconds between background git status refreshes (greater than 0).",
        )
        ctx.settings.describe(
            "timeout_seconds",
            label="Timeout (s)",
            minimum=0,
            exclusive_minimum=True,
            hint="Maximum seconds to wait for a git command (greater than 0).",
        )
        ctx.settings.describe(
            "show_diff",
            label="Show diff",
            hint="Show uncommitted +added/-removed line counts beside the branch.",
        )
        ctx.settings.on_change(self._apply_settings)
        unknown = sorted(set(ctx.config.plugin_settings.get(ctx.settings.plugin, {})) - set(given))
        if unknown:
            raise ValueError(
                f"[plugins.git-status] unknown setting {', '.join(unknown)}; accepts only {', '.join(sorted(given))}"
            )
        position = _choice(given["position"], "position", POSITIONS)
        side = _choice(given["side"], "side", SIDES)
        branch_width = cast(int, given["branch_width"])
        if branch_width < MIN_BRANCH_WIDTH:
            raise ValueError(
                f"[plugins.git-status] branch_width must be at least {MIN_BRANCH_WIDTH}, not {branch_width}"
            )
        refresh_seconds = cast(float, given["refresh_seconds"])
        if not math.isfinite(refresh_seconds) or refresh_seconds <= 0:
            raise ValueError(
                f"[plugins.git-status] refresh_seconds must be greater than 0 and finite, not {refresh_seconds:g}"
            )
        timeout_seconds = cast(float, given["timeout_seconds"])
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError(
                f"[plugins.git-status] timeout_seconds must be greater than 0 and finite, not {timeout_seconds:g}"
            )
        self._position = position
        self._side = side
        self._branch_width = branch_width
        self._explicit_branch_width = "branch_width" in ctx.config.plugin_settings.get(ctx.settings.plugin, {})
        self._icon = str(given["icon"]).strip()
        self._show_diff = bool(given["show_diff"])
        self._refresh_seconds = refresh_seconds
        self._timeout_seconds = timeout_seconds
        self._cache.close()
        self._cache = GitStatusCache(
            refresh_seconds=refresh_seconds, timeout=timeout_seconds, show_diff=self._show_diff
        )
        try:
            self._host_link = ctx.service(HOST_LINK, HostLink)
        except LookupError:
            self._host_link = None
        ctx.tui.register_turn_end_handler(lambda _completed: self._cache.invalidate())
        ctx.tui.register_focus_handler(self._focus)
        register = {
            ("header", "left"): ctx.tui.register_header_left,
            ("header", "right"): ctx.tui.register_header_right,
            ("status", "left"): ctx.tui.register_status_left,
            ("status", "right"): ctx.tui.register_status_right,
        }[(self._position, self._side)]
        register(self.render, name="git-status", cache_key=self._cache_key)

    def _apply_settings(self, values: Mapping[str, object]) -> bool:
        """Apply updated settings live when changed from ``/config``; placement changes take effect on restart."""
        position = _choice(values["position"], "position", POSITIONS)
        side = _choice(values["side"], "side", SIDES)
        branch_width = cast(int, values["branch_width"])
        refresh_seconds = float(cast(float, values["refresh_seconds"]))
        timeout_seconds = float(cast(float, values["timeout_seconds"]))
        show_diff = bool(values["show_diff"])
        if branch_width != self._branch_width:
            self._branch_width = branch_width
            self._explicit_branch_width = True
        self._icon = str(values["icon"]).strip()
        cache_changed = (
            refresh_seconds != self._refresh_seconds
            or timeout_seconds != self._timeout_seconds
            or show_diff != self._show_diff
        )
        self._show_diff = show_diff
        self._refresh_seconds = refresh_seconds
        self._timeout_seconds = timeout_seconds
        if cache_changed:
            self._cache.close()
            self._cache = GitStatusCache(
                refresh_seconds=refresh_seconds, timeout=timeout_seconds, show_diff=self._show_diff
            )
        self._notify_ready()
        return position == self._position and side == self._side

    async def aclose(self) -> None:
        """Cancel any pending background git refresh when the runtime closes."""
        self._cache.close()
        self._host_link = None

    def _focus(self, focused: bool) -> None:
        """Refresh the reading when the terminal window comes back into focus."""
        if focused:
            self._cache.invalidate()

    def _notify_ready(self) -> None:
        """Request a shell repaint once a background git refresh finishes."""
        link = self._host_link
        if link is not None and link.host is not None:
            link.host.request_layout()

    def _effective_branch_width(self, display_width: int) -> int:
        """Dynamically expand the branch column into spare terminal width unless explicitly pinned."""
        if self._explicit_branch_width or display_width <= 100:
            return self._branch_width
        # Grow smoothly with extra viewport columns so long branch names render untruncated on wide screens.
        return max(self._branch_width, min(80, self._branch_width + (display_width - 100) // 2))

    def _cache_key(self, context: ShellContext) -> object:
        """Return every displayed input of :meth:`render` so unchanged frames reuse the header side."""
        status = self._cache.get(context.session.workspace, on_ready=self._notify_ready)
        return (
            status,
            self._icon,
            self._show_diff,
            self._effective_branch_width(context.display.width),
        )

    def render(self, context: ShellContext) -> TextLine | None:
        """Return the branch and line counts for the session's workspace, or nothing outside a repository."""
        status = self._cache.get(context.session.workspace, on_ready=self._notify_ready)
        if status is None:
            return None
        theme = context.display.theme
        branch = truncate(status.branch, self._effective_branch_width(context.display.width))
        label = f"{self._icon} {branch}" if self._icon else branch
        spans = [Span(label, Style(foreground=theme.muted))]
        if self._show_diff and status.changed:
            spans.append(Span(f"  +{status.added}", Style(foreground=theme.addition)))
            spans.append(Span(f" -{status.removed}", Style(foreground=theme.deletion)))
        return TextLine(tuple(spans))
