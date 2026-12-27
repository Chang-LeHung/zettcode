"""Terminal plugin registration group extending :class:`zettcode.plugin_tui.TuiGroup`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from zettcode.plugin_tui import TuiGroup as _BaseTuiGroup

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable

    from .composer_slot import ComposerSlotProvider
    from .sidebar import SidebarSectionProvider

__all__ = ["TuiGroup"]


class TuiGroup(_BaseTuiGroup):
    """Terminal plugin registration group supporting commands, themes, pets, panels, overlays, slots, and sidebar sections."""

    @property
    def sidebar_sections(self) -> tuple[SidebarSectionProvider, ...]:
        """Return the left-sidebar section providers registered so far, in registration order."""
        return ()

    def register_sidebar_section(self, provider: SidebarSectionProvider) -> SidebarSectionProvider:
        """Register a left-sidebar section provider by unique lowercase slug id."""
        del provider
        raise NotImplementedError("This terminal group does not support sidebar sections")

    @property
    def composer_slots(self) -> tuple[ComposerSlotProvider, ...]:
        """Return the composer-slot providers registered so far, in registration order."""
        return ()

    def register_composer_slot(
        self,
        name_or_provider: ComposerSlotProvider | str,
        factory: Callable[..., Any] | None = None,
        *,
        priority: int = 100,
    ) -> ComposerSlotProvider:
        """Register a widget mounted above the composer in the main pane."""
        del name_or_provider, factory, priority
        raise NotImplementedError("This terminal group does not support composer slots")
