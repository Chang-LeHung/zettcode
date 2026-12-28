"""The rewind command's demand-loaded prompt picker, owned by the commands plugin."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone

from zettcode.plugin_api.commands import CommandHost
from zettcode.sdk.session import NodeCursor, NodePage, Session, TreeNode
from zettcode.tui import (
    SEPARATOR,
    AnyEvent,
    Canvas,
    Host,
    KeyEvent,
    ListItem,
    ListPage,
    MouseAction,
    MouseEvent,
    Rect,
    Style,
    Theme,
)
from zettcode.tui.render import display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import EMPTY_VALUE as NONE
from zettcode.tui.widgets.chrome import KeyHint, draw_key_footer, draw_rule, format_ago
from zettcode.tui.widgets.list import Part


def is_rewind_prompt(node: TreeNode) -> bool:
    """Return whether a stored node is an editable conversation user prompt."""
    return node.in_context and node.message is not None and node.message.role == "user"


async def select_prompt(host: CommandHost, session: Session, message_id: str) -> None:
    """Validate and edit one prompt using only public SDK and shell contracts."""
    if host.client.session.id != session.id:
        raise ValueError("The session changed; reopen /rewind.")
    node = await session.node(message_id)
    if node is None:
        raise ValueError("That message is no longer available; reopen /rewind.")
    if not is_rewind_prompt(node):
        raise ValueError("Only conversation user prompts can be rewound; reopen /rewind.")
    assert node.message is not None
    if not await session.rewind(node.parent_id):
        host.transcript.notice("Already at this message; conversation unchanged.")
        return
    draft = node.message.text
    existing = host.draft
    if existing.strip() and existing != draft:
        draft = f"{draft}\n\n{existing}"
    host.set_draft(draft)
    # Resume hands held follow-ups back after the recalled text, rather than overwriting them.
    await host.resume_session(session.id)
    host.transcript.notice("Rewound; previous branches retained, files unchanged.")


class RewindPage(ListPage):
    """Display only historical user prompts, fetching older records on demand."""

    def __init__(
        self,
        nodes: Sequence[TreeNode],
        *,
        on_select: Callable[[str], None],
        on_cancel: Callable[[], None],
        now: datetime | None = None,
        cursor: NodeCursor | None = None,
        load_more: Callable[[NodeCursor], Awaitable[NodePage]] | None = None,
    ) -> None:
        self._now = now or datetime.now(timezone.utc)
        self._cursor = cursor
        self._loader = load_more
        self._load_task: asyncio.Task[None] | None = None
        self._closed = False
        self._fill_paused = False
        self._load_error: str | None = None
        self._latest_id = next((node.id for node in reversed(nodes) if is_rewind_prompt(node)), None)
        self._nodes = [node for node in nodes if is_rewind_prompt(node)]
        items = self._items(self._nodes)
        super().__init__(
            items,
            title="Rewind conversation",
            subtitle="Older ↑ · newer ↓ · Enter edits · files not rolled back",
            footer=f"↑/↓ prompts {SEPARATOR} enter edit {SEPARATOR} esc cancel",
            selected=len(items) - 1,
            on_select=lambda item: on_select(str(item.value)),
            on_cancel=on_cancel,
        )
        self.list.wrap = False
        self._initial_layout = True
        self.footer = self._hint()

    def _hint(self) -> str:
        if self.list.selected < 0:
            return "↑ load older · esc cancel" if self._cursor is not None else "No user prompts · esc cancel"
        return f"↑/↓ prompts {SEPARATOR} enter edit {SEPARATOR} esc cancel"

    def _items(self, nodes: Sequence[TreeNode]) -> list[ListItem]:
        prompts = [node for node in nodes if is_rewind_prompt(node)]
        show_stamp = self.list_width >= 60
        ages = [NONE if node.created_at is None else format_ago(node.created_at, now=self._now) for node in prompts]
        age_w = max(4, max((display_width(a) for a in ages), default=4))
        items = []
        preview_cap = max(320, self.list_width * 2)
        for node, age in zip(prompts, ages, strict=True):
            assert node.message is not None
            preview = " ".join(node.message.text[:preview_cap].split()) or "[no text]"
            is_latest = node.id == self._latest_id
            age_padded = " " * (age_w - display_width(age)) + age
            stamp = node.created_at.astimezone().strftime("%Y-%m-%d %H:%M") if show_stamp and node.created_at else ""
            meta = f"{stamp}  " if stamp else ""
            badge = "\u25cf latest  " if is_latest else ""
            description = f"{meta}{badge}{preview}"

            def parts(
                theme: Theme,
                meta: str = meta,
                badge: str = badge,
                preview: str = preview,
            ) -> tuple[Part, ...]:
                out: list[Part] = []
                if meta:
                    out.append((meta, theme.muted))
                if badge:
                    out.append((badge, theme.accent_bright))
                out.append((preview, theme.text))
                return tuple(out)

            items.append(ListItem(node.id, age_padded, description, parts=parts, current=is_latest))
        return items

    def _footer_candidates(self) -> list[list[KeyHint]]:
        if self._load_task is not None:
            return [[("", "Loading earlier messages\u2026"), ("Esc", "cancel")]]
        if self._load_error is not None:
            return [[("", self._load_error)]]
        if self.list.selected < 0:
            if self._cursor is not None:
                return [[("\u2191", "load older"), ("Esc", "cancel")]]
            return [[("", "No user prompts"), ("Esc", "cancel")]]
        return [
            [("\u2191/\u2193", "prompts"), ("Enter", "edit"), ("Esc", "cancel")],
            [("Enter", "edit"), ("Esc", "cancel")],
        ]

    def _preview_slot(self, rect: Rect) -> int:
        """Return a fixed preview band height derived solely from panel geometry.

        Keeping the preview band height independent of which prompt is selected
        prevents ``self.list.rect.height`` from bouncing between rows as the user
        moves between short and long prompts (eliminating vertical list jitter).
        """
        room = max(0, rect.width - 4)
        if room < 20 or rect.height < 11:
            return 0
        if rect.height >= 17:
            return 3
        if rect.height >= 13:
            return 2
        return 1

    def _preview_lines(self, room: int, max_lines: int) -> list[str]:
        """Return wrapped full-prompt preview lines fitting inside the fixed preview band."""
        if max_lines <= 0 or room < 20 or not 0 <= self.list.selected < len(self._nodes):
            return []
        node = self._nodes[self.list.selected]
        if node.message is None:
            return []
        full_text = " ".join(node.message.text.split()) or "[no text]"
        item = self.list.items[self.list.selected]
        col = max((display_width(it.label) for it in self.list.items), default=0)
        desc_room = max(0, room - (2 + col + 2))
        if display_width(item.description) <= desc_room and len(full_text) <= len(item.description):
            return []
        stamp = node.created_at.astimezone().strftime("%Y-%m-%d %H:%M") + "  " if node.created_at else ""
        text = f"{stamp}{full_text}"
        wrapped = wrap_words(text, room)
        if len(wrapped) > max_lines:
            return [*wrapped[: max_lines - 1], truncate(" ".join(wrapped[max_lines - 1 :]), room)]
        return wrapped

    def _list_geometry(self, rect: Rect) -> tuple[int, int, bool]:
        """Return ``(list_rows, preview_slot, has_bottom_rule)`` consistently for layout and render."""
        footer_y = rect.bottom - 1
        has_bottom_rule = rect.height >= 7 and footer_y - 1 > rect.y + 3
        list_avail = (footer_y - (1 if has_bottom_rule else 0)) - (rect.y + 4)
        preview_slot = self._preview_slot(rect)
        if preview_slot and list_avail <= preview_slot + 1:
            preview_slot = 0
        list_rows = max(0, list_avail - preview_slot)
        return list_rows, preview_slot, has_bottom_rule

    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        surface = theme.surface_alt
        rect = self.rect
        canvas.fill(rect.x, rect.y, rect.width, rect.height, Style(background=surface))
        x, room = rect.x + 2, max(0, rect.width - 4)
        title_style = Style(foreground=theme.text, background=surface, bold=True)
        sub_style = Style(foreground=theme.subtle, background=surface)
        muted_style = Style(foreground=theme.muted, background=surface)
        if rect.height > 2:
            canvas.draw_text(x, rect.y + 1, self.title, title_style, max_width=room)
            suffix = "+" if self._cursor is not None else ""
            count = f"{len(self._nodes)}{suffix} {'prompt' if len(self._nodes) == 1 and not suffix else 'prompts'}"
            if display_width(self.title) + 2 + display_width(count) <= room:
                canvas.draw_text(x + room - display_width(count), rect.y + 1, count, muted_style)
        if rect.height > 3 and self.subtitle:
            canvas.draw_text(x, rect.y + 2, truncate(self.subtitle, room), sub_style, max_width=room)
        footer_y = rect.bottom - 1
        list_rows, preview_slot, has_bottom_rule = self._list_geometry(rect)
        if list_rows > 0:
            draw_rule(canvas, theme, x, rect.y + 3, room, background=surface)
            expected_rect = Rect(x, rect.y + 4, room, list_rows)
            if self.list.rect != expected_rect:
                self.list.layout(expected_rect)
            self.list.render(canvas)
        if preview_slot > 0:
            preview_lines = self._preview_lines(room, preview_slot)
            if preview_lines:
                preview_y = footer_y - (1 if has_bottom_rule else 0) - preview_slot
                for idx, line in enumerate(preview_lines):
                    canvas.draw_text(x, preview_y + idx, truncate(line, room), sub_style, max_width=room)
        if has_bottom_rule:
            draw_rule(canvas, theme, x, footer_y - 1, room, background=surface)
            if len(self.list.items) > list_rows > 0:
                shown_end = min(len(self.list.items), self.list.top + list_rows)
                pos_tag = f" {self.list.top + 1}-{shown_end}/{len(self.list.items)} "
                tag_w = display_width(pos_tag)
                if tag_w < room:
                    canvas.draw_text(
                        x + room - tag_w,
                        footer_y - 1,
                        pos_tag,
                        muted_style,
                        max_width=tag_w,
                    )
        draw_key_footer(canvas, theme, x, footer_y, room, self._footer_candidates(), background=surface)

    @property
    def list_width(self) -> int:
        """Use compact labels until the panel has a measured width."""
        return self.list.rect.width if hasattr(self, "list") else 0

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, KeyEvent) and event.key == "escape":
            self._stop_loading()
        if isinstance(event, KeyEvent) and event.key in ("up", "down", "enter"):
            self._fill_paused = True
        if isinstance(event, KeyEvent) and event.key in ("up", "down"):
            step = -1 if event.key == "up" else 1
            if step < 0 and self.list.selected <= 0:
                if self._cursor is not None and self._loader is not None and self._load_task is None:
                    self._load_task = asyncio.create_task(self._earlier(self._cursor))
            else:
                self.list.select(self.list.selected + step)
            self.invalidate()
            return True
        if (
            isinstance(event, MouseEvent)
            and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN)
            and self.rect.contains(event.x, event.y)
        ):
            self._fill_paused = True
            if event.action is MouseAction.SCROLL_UP and self.list.selected <= 0:
                if self._cursor is not None and self._loader is not None and self._load_task is None:
                    self._load_task = asyncio.create_task(self._earlier(self._cursor))
            else:
                self.list.scroll_by(-1 if event.action is MouseAction.SCROLL_UP else 1)
            self.invalidate()
            return True
        return super().capture_event(event, host)

    async def _earlier(self, cursor: NodeCursor) -> None:
        self._load_error = None
        self.footer = "Loading earlier messages…"
        self.invalidate()
        try:
            assert self._loader is not None
            page = await self._loader(cursor)
            if self._closed:
                return
            nodes = [node for node in page.nodes if is_rewind_prompt(node)]
            if self._latest_id is None:
                self._latest_id = next((node.id for node in reversed(nodes)), None)
            prev_count = len(self._nodes)
            self._nodes[0:0] = nodes
            selected, top = self.list.selected, self.list.top
            self.list.set_items(self._items(self._nodes))
            self.list.selected = selected + len(nodes) if selected >= 0 else len(self._nodes) - 1
            visible = max(1, self.list.rect.height)
            if selected < 0 and self.list.selected >= 0:
                self.list.top = max(0, self.list.selected - visible + 1)
            elif top == 0 and prev_count < visible:
                # During initial demand-fill when fewer items than the viewport were shown,
                # anchor the bottom without overshooting top past max_top and snapping back.
                self.list.top = max(0, min(len(self._nodes) - visible, top + len(nodes)))
            else:
                self.list.top = top + len(nodes)
            self._cursor = page.cursor
            self._load_error = None
            self.footer = self._hint()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - preserve existing choices and allow retry
            self._fill_paused = True
            self._load_error = f"Earlier messages unavailable: {error}; ↑ retry, esc cancel"
            self.footer = self._load_error
        finally:
            self._load_task = None
            if not self._closed:
                if not self._fill_paused and self.app is not None:
                    # A repaint alone does not re-layout: explicitly schedule the next fill.
                    self.app.request_layout()
                self.invalidate()

    def invalidate(self) -> None:
        if not self._closed and self.app is not None:
            self.app.invalidate()

    def _stop_loading(self) -> None:
        self._closed = True
        if self._load_task is not None:
            self._load_task.cancel()

    def on_unmount(self) -> None:
        self._stop_loading()
        super().on_unmount()

    def layout(self, rect: Rect) -> None:
        old_width = self.list.rect.width
        super().layout(rect)
        room = max(0, rect.width - 4)
        bottom_chrome = 2 if rect.height >= 7 else 1
        self.list.layout(Rect(rect.x + 2, rect.y + 4, room, max(0, rect.height - 4 - bottom_chrome)))
        if old_width != self.list.rect.width:
            selected, top = self.list.selected, self.list.top
            self.list.set_items(self._items(self._nodes))
            self.list.selected, self.list.top = selected, top
        list_rows, _, _ = self._list_geometry(rect)
        self.list.layout(Rect(rect.x + 2, rect.y + 4, room, list_rows))
        if self._initial_layout and self.list.rect.height > 0:
            bottom = max(0, len(self.list.items) - self.list.rect.height)
            self.list.top = min(bottom, self.list.selected) if self.list.selected >= 0 else bottom
            self._initial_layout = False
        if (
            not self._closed
            and not self._fill_paused
            and self._load_task is None
            and self._cursor is not None
            and self._loader is not None
            and len(self.list.items) < self.list.rect.height
        ):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._load_task = loop.create_task(self._earlier(self._cursor))
