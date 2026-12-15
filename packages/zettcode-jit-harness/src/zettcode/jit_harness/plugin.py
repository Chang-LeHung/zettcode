"""The plugin that hands the agent the workspace-scoped just-in-time harness."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.permission import ShellPolicy
from zettcode.engine.plugins.children import ChildSession
from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.plugin import Plugin, PluginSetting
from zettcode.engine.plugins.services import HARNESS, POLICY
from zettcode.engine.service_contracts import SESSION_STORE, SessionStoreService
from zettcode.plugin_api.host import HOST_LINK, HostLink

from .selection import HARNESS_CHOICES, HarnessChoices

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from collections.abc import Callable

    from zett_agent.extensions.base import AgentExtension
    from zett_agent.jit_harness import JITToolHost

    from zettcode.engine.plugins.state import AgentBuild


class Harness(Plugin[PluginContext]):
    """The just-in-time harness: workspace-scoped named toolboxes, one active per session.

    A workspace holds any number of named harnesses under ``<harness_dir>/<workspace-hash>/<name>/`` alongside
    the global library under ``<harness_dir>/library/<name>/``. Each session loads at most one harness at a time;
    subagents and spawned child daemons inherit the parent's active harness in read-only shared mode.
    """

    name = "harness"
    description = "The just-in-time tool harness, workspace-scoped"
    setting = PluginSetting("jit_harness", "harness", "jit")

    def __init__(self) -> None:
        self._choices: HarnessChoices | None = None
        self._build_extension: Callable[[bool], AgentExtension] | None = None
        self._inherited_child_state: dict[str, Any] | None = None

    def restore_child(self, state: dict[str, Any]) -> None:
        """Remember the harness inherited from a parent daemon before ``activate`` runs."""
        directory = state.get("directory")
        label = state.get("label")
        if isinstance(directory, str) and directory and isinstance(label, str) and label:
            self._inherited_child_state = dict(state)

    def export_child(self, child: ChildSession) -> dict[str, Any] | None:
        """Export the active selected or default harness for a spawned daemon in read-only shared mode."""
        if self._choices is None:
            return None
        choice = self._choices.single_explicit_choice() or self._choices.workspace_default or self._choices.default
        if choice is None:
            return None
        return {
            "label": choice.label,
            "directory": str(choice.directory),
            "scope": choice.scope,
            "name": choice.display_name,
            "read_only": True,
        }

    def child_extensions(self, child: ChildSession) -> tuple[AgentExtension, ...]:
        """Give in-process subagents read-only shared access to their parent session's active harness."""
        if self._build_extension is None or child.profile == "reasoning":
            return ()
        return (self._build_extension(True),)

    async def aclose(self) -> None:
        """Release every workspace harness write lock held by this process."""
        if self._choices is not None:
            self._choices.release_all_locks()

    def activate(self, ctx: PluginContext) -> None:
        """Register the switchable extension, defaults, and ``/harness`` command."""
        from zettcode.engine.harness_paths import harness_root

        switch = ctx.service(HARNESS, HarnessSwitch)
        root = harness_root(ctx.config)
        policy = ctx.service(POLICY, ShellPolicy)
        choices = HarnessChoices(
            ctx.config.harness_dir / ".active",
            legacy_store=ctx.config.harness_dir / ".borrowed",
        )
        self._choices = choices
        ctx.provide(HARNESS_CHOICES, choices)

        def host() -> JITToolHost:
            from zett_agent.jit_harness import SubprocessToolHost

            return SubprocessToolHost(sandbox=policy.jit_sandbox())

        def boundary() -> str:
            sandbox = policy.jit_sandbox()
            return "none" if sandbox is None else type(sandbox).__name__ + str(id(sandbox))

        def session_file(session_id: str) -> Path | None:
            store = ctx.find(SESSION_STORE, SessionStoreService)  # type: ignore[type-abstract]
            if store is None:
                return None
            try:
                return store.session_path(session_id)
            except ValueError:
                return None

        def load_defaults() -> None:
            from zettcode.engine.harness_library import used_entry
            from zettcode.engine.harness_workspace import resolve_workspace_default

            if self._inherited_child_state is not None:
                inherited_dir = Path(str(self._inherited_child_state["directory"]))
                if inherited_dir.is_dir():
                    choices.set_workspace_default(
                        str(self._inherited_child_state["label"]),
                        inherited_dir,
                        scope=str(self._inherited_child_state.get("scope") or "workspace"),
                        name=str(self._inherited_child_state.get("name") or inherited_dir.name),
                        read_only=bool(self._inherited_child_state.get("read_only", True)),
                    )
                    return

            ws_default = resolve_workspace_default(ctx.config)
            if ws_default is not None:
                scope, name, directory = ws_default
                label = f"library/{name}" if scope == "library" else name
                choices.set_workspace_default(label, directory, scope=scope, name=name)

            entry = used_entry(ctx.config)
            if entry is not None:
                choices.use(f"library/{entry.name}", entry.path)

        load_defaults()

        def make_extension(read_only: bool) -> AgentExtension:
            from .extension import SwitchedHarness

            return SwitchedHarness(
                root,
                switch,
                host_factory=host,
                boundary=boundary,
                unbounded=policy.sandbox_missing,
                legacy_root=ctx.config.harness_dir,
                choices=choices,
                session_file=session_file,
                workspace_mode=True,
                read_only=read_only,
            )

        self._build_extension = make_extension

        def build(_: AgentBuild) -> AgentExtension:
            return make_extension(False)

        ctx.agent.register_extension_factory("SwitchedHarness", build)

        if ctx.tui is None:
            from .plain import register_plain

            register_plain(ctx)
        elif ctx.find(HOST_LINK, HostLink) is not None:
            from .command import HarnessCommand

            HarnessCommand().activate(ctx)
