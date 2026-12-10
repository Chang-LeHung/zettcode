"""The full-screen model picker opened by ``/model``."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from zettcode.sdk.client import Client
from zettcode.sdk.types import ModelInfo
from zettcode.tui import SEPARATOR, ListItem, ListPage

from ..foreground import ForegroundChoice


class ModelPage(ListPage):
    """The configured models as a selectable :class:`ListPage`.

    Shape::

        Select Model · using ZettCode harness
          >  1. GPT-4o (current)    file \u00b7 chat \u00b7 multimodal
             2. Acme Large         plugin acme \u00b7 chat \u00b7 text
            10. Claude Sonnet 4.5   file \u00b7 anthropic \u00b7 text
        enter select \u00b7 esc back

    The page only maps models to rows; the title, background, bounded scrolling,
    and Escape handling come from the base class. Row numbers are right-aligned to
    the widest of them, as the session picker's are, so a name starts in the same
    column on the tenth row as on the first. Each row carries the
    :class:`ModelInfo` itself, because the same model id can be configured
    twice against different endpoints and the chosen entry, not its name, is
    what the shell applies. A row names where the entry came from and the API it speaks — ``file`` or
    ``plugin <host>`` — which a name cannot tell the reader.
    The command wraps it in a bottom panel, so the conversation stays visible
    while the model is chosen.
    """

    def __init__(
        self,
        client: Client,
        *,
        on_select: Callable[[ModelInfo], None],
        on_cancel: Callable[[], None],
        external: tuple[ForegroundChoice, ...] = (),
        on_external: Callable[[ForegroundChoice], None] | None = None,
        current: ForegroundChoice | None = None,
        bound: bool = False,
    ) -> None:
        """List every configured model, starting on the active one.

        Args:
            client: Supplies the models and marks which one is active.
            on_select: Receives the chosen entry; the same model id can appear
                twice with different endpoints, so the whole entry is passed.
            on_cancel: Called when the user presses Escape.
        """

        def select(item: ListItem) -> None:
            if isinstance(item.value, ForegroundChoice):
                if on_external is not None:
                    on_external(item.value)
            else:
                on_select(cast(ModelInfo, item.value))

        super().__init__((), title="", on_select=select, on_cancel=on_cancel)
        self.update_choices(client, external, current=current, bound=bound)

    def update_choices(
        self,
        client: Client,
        external: tuple[ForegroundChoice, ...],
        *,
        current: ForegroundChoice | None,
        bound: bool,
    ) -> None:
        """Replace the catalog, preserving the highlighted ID if it still exists."""
        previous = self.list.current
        models = () if bound else client.models
        if current not in external:
            current = None
        digits = len(str(len(models) + len(external)))
        rows = [
            ListItem(
                entry,
                f"{index:>{digits}}. {entry.name}{' (current)' if entry.active and current is None else ''}",
                f"ZettCode {SEPARATOR} {_subtitle(entry)}" if external else _subtitle(entry),
            )
            for index, entry in enumerate(models, start=1)
        ]
        rows.extend(
            ListItem(
                choice,
                f"{index:>{digits}}. {choice.label}{' (current)' if choice == current else ''}",
                f"{choice.title} {SEPARATOR} session model" + (f" {SEPARATOR} fixed for this session" if bound else ""),
            )
            for index, choice in enumerate(external, start=len(models) + 1)
        )
        self.title = "Select Model · using ZettCode harness"
        if external:
            self.title = f"Model · bound to {external[0].title}" if bound else "Select Model · choose a harness"
        selected = (
            len(models) + external.index(current)
            if current is not None and current in external
            else next((i for i, entry in enumerate(models) if entry.active), 0)
        )

        if previous is not None:
            value = previous.value
            if isinstance(value, ForegroundChoice):
                selected = next(
                    (i for i, choice in enumerate(external, start=len(models)) if choice.argument == value.argument),
                    selected,
                )
            else:
                selected = next((i for i, entry in enumerate(models) if entry == value), selected)
        self.list.set_items(rows)
        self.list.select(selected, notify=False)


def _subtitle(entry: ModelInfo) -> str:
    """Return the line under a model's name: where it came from, then what it is and what it still needs."""
    source = f"plugin {entry.provider}" if entry.provider is not None else "file"
    parts = [source]
    if entry.token_env is not None:
        parts.append(f"needs ${entry.token_env}")
    parts.extend([entry.api, "multimodal" if entry.multimodal else "text"])
    return f" {SEPARATOR} ".join(parts)
