"""Terminal plugin registration group extending :class:`zettcode.plugin_tui.TuiGroup`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.plugin_tui import TuiGroup as _BaseTuiGroup

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from .sidebar import SidebarSectionProvider

__all__ = ["TuiGroup"]


class TuiGroup(_BaseTuiGroup):
    """Terminal plugin registration group supporting commands, themes, pets, panels, overlays, and sidebar sections."""

    @property
    def sidebar_sections(self) -> tuple[SidebarSectionProvider, ...]:
        """Return the left-sidebar section providers registered so far, in registration order."""
        return ()

    def register_sidebar_section(self, provider: SidebarSectionProvider) -> SidebarSectionProvider:
        """Register a left-sidebar section provider by unique lowercase slug id."""
        del provider
        raise NotImplementedError("This terminal group does not support sidebar sections")
