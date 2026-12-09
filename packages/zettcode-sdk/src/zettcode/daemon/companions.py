"""What ``zettcode broker restart`` does about the background agents: stop them, and start them again afterwards.

A daemon is a session running headless on the broker. When the broker is replaced by one that speaks another protocol
it cannot reconnect and waits for ever, so a restart ends each daemon and, once the new broker is up, starts it again
on the same stored session, model, reasoning level, name, shell level and role. The conversation is not touched: a
daemon is only the process that runs it.
"""

from __future__ import annotations

from pathlib import Path

from zettcode.broker.cli import Companions
from zettcode.wire import HARNESS_ZETTCODE

from .process import Daemons, SpawnFailed
from .state import Registry, State


class DaemonCompanions(Companions):
    """The daemons on this machine, as the broker command sees them."""

    def __init__(self, registry: Registry | None = None) -> None:
        """Work on ``registry``, or on the machine's own."""
        self.daemons = Daemons(registry)
        self._stopped: list[State] = []

    def _alive(self) -> list[State]:
        return [r.state for r in self.daemons.registry.all() if r.state is not None and not r.dead]

    def listing(self) -> list[str]:
        """Return one line for each daemon whose process is running."""
        lines = []
        for state in self._alive():
            what = state.name or state.title or "-"
            lines.append(f"{state.session_id}  {what}  {state.workspace}")
        return lines

    def stop(self) -> list[str]:
        """Stop every running daemon, keeping what is needed to start it again."""
        records = [r for r in self.daemons.registry.all() if r.state is not None and not r.dead]
        # What is started again is exactly what was stopped here, not what a second look at the folder finds.
        self._stopped = [r.state for r in records if r.state is not None]
        # The record stays: it is the only durable copy of what a daemon was started with, so a restart that fails
        # halfway (a "no" at the prompt, a failed start, Ctrl-C) leaves each daemon listed, offline and startable.
        return [f"{record.session_id}  {self.daemons.stop(record, keep=True)}" for record in records]

    def start(self) -> list[tuple[bool, str]]:
        """Start each stopped daemon again on its own session."""
        results: list[tuple[bool, str]] = []
        for state in self._stopped:
            try:
                self.daemons.start(
                    Path(state.workspace),
                    model=state.model,
                    effort=state.effort,
                    resume=state.session_id,
                    harness=state.harness,
                    name=state.name,
                    # Legacy ZettCode records without a level predate the full default.
                    permission=state.permission or ("safe" if state.harness == HARNESS_ZETTCODE else "deny"),
                    # The role it was started with, so the agent that comes back is the one that stopped, and not
                    # the same conversation in another part.
                    system_prompt=state.system_prompt,
                    # The values its plugin options parsed, so the agent that comes back is the one that stopped.
                    plugin_arguments=state.plugin_arguments,
                    plugin_state=state.plugin_state,
                )
            except SpawnFailed as error:
                results.append((False, f"{state.session_id}  could not be started again: {error}"))
            else:
                results.append((True, f"{state.session_id}  started again"))
        self._stopped = []
        return results
