"""The optional ``pet-overlay`` terminal plugin: mounts :class:`PetView` via ``register_overlay`` and provides ``/pet``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.config_edit import ConfigEditError
from zettcode.plugin_api.commands import CommandContext, CommandResult
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.overlay import OverlayContext, OverlayProvider
from zettcode.plugin_api.pets import DEFAULT_PET_NAME
from zettcode.plugin_api.plugin import TuiPlugin

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext
    from zettcode.tui import Widget

    from ..ui.app import ZettCodeApp

__all__ = ["PetOverlayPlugin", "PetOverlayProvider"]


class PetOverlayProvider(OverlayProvider):
    """Floating overlay provider that mounts the draggable :class:`PetView` over the conversation."""

    name = "pet"
    priority = 50

    def build(self, context: OverlayContext) -> Widget | None:
        """Build the :class:`PetView` bound to the owning shell's pet catalog and saved position."""
        from ..ui.app import ZettCodeApp
        from ..ui.widgets.pet import PetView

        shell = context.host
        if not isinstance(shell, ZettCodeApp):
            return None
        return PetView(
            shell._starting_pet(),
            area=context.area,
            shown=lambda: "pet" not in shell.agent.statusline_hidden,
            busy=context.busy,
            forward=context.scroll_target,
            position=shell.agent.runtime.config.pet_position,
            on_moved=shell._remember_pet_position,
        )


def _resolve_shell(context: CommandContext, link: HostLink | None) -> ZettCodeApp:
    from ..ui.app import ZettCodeApp

    if isinstance(context.host, ZettCodeApp):
        return context.host
    if link is not None and isinstance(link.host, ZettCodeApp):
        return link.host
    raise RuntimeError("/pet requires the terminal shell")


def _pet_chosen(shell: ZettCodeApp, name: str) -> str:
    """Say which pet was chosen, and why nothing shows if the reader has switched the pet off."""
    if "pet" in shell.agent.statusline_hidden:
        return f"pet {name} \u2014 remembered, but the pet is hidden: /statusline show pet"
    return f"pet {name} \u2014 remembered for next time"


class PetOverlayPlugin(TuiPlugin):
    """Floating companion pet overlay and ``/pet`` picker command."""

    name = "pet-overlay"
    description = "Floating companion pet overlay and /pet picker"

    def activate(self, ctx: PluginContext) -> None:
        """Register the ``pet`` overlay and the ``/pet`` command when running in a terminal."""
        if ctx.tui is None:
            return
        link = ctx.find(HOST_LINK, HostLink)
        ctx.tui.register_overlay(PetOverlayProvider())

        async def pet(context: CommandContext) -> CommandResult:
            from ..ui.commands import report_unkept_config
            from ..ui.widgets import PetPage, bottom_panel, pet_rows

            shell = _resolve_shell(context, link)
            if not shell.agent.pets.names():
                if shell.agent.pets_switched_off:
                    return CommandResult(
                        message="The pets plugin is left out: remove `pets` from [plugins] disable, or set "
                        "[plugins] enabled = true, in the configuration file."
                    )
                return CommandResult(message="No pets are installed. They come with the program: reinstall zettcode.")
            if not context.argument:

                def choose(name: str) -> None:
                    shell.close_page()
                    try:
                        shell.apply_pet(name)
                        shell.agent.remember_pet(name)
                    except ConfigEditError as error:
                        report_unkept_config(shell, f"pet {name}", error, applied=True)
                        return
                    except ValueError as error:
                        shell.transcript.error(str(error))
                        return
                    shell.transcript.notice(_pet_chosen(shell, name))

                def cancel() -> None:
                    shell.preview_pet(None)
                    shell.close_page()

                catalog = shell.agent.pets
                current = shell.pet.pet.name if shell.pet is not None else DEFAULT_PET_NAME
                page = PetPage(catalog, current, on_move=shell.preview_pet, on_select=choose, on_cancel=cancel)
                return CommandResult(widget=bottom_panel(page, rows=pet_rows(len(catalog.names()), shell.app.height)))
            name = context.argument.strip()
            shell.apply_pet(name)
            try:
                shell.agent.remember_pet(name)
            except ConfigEditError as error:
                report_unkept_config(shell, f"pet {name}", error, applied=True)
                return CommandResult(relayout=True)
            return CommandResult(relayout=True, notification=_pet_chosen(shell, name))

        ctx.tui.register_command(
            "pet",
            "choose the pet: /pet opens a panel, /pet <name> picks one",
            pet,
            when_busy="now",
        )
