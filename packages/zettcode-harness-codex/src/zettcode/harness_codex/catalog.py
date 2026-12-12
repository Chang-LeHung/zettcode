"""Codex harness registration; loading the descriptor does not import the vendor SDK."""

from zettcode.harness import Capabilities, Harness, HarnessDescriptor, HarnessRegistration

from . import discover_models

CODEX = HarnessDescriptor(
    "codex",
    "Codex (read-only)",
    Capabilities(
        resume=True,
        select_model=True,
        interrupt_timeout=5.0,
        daemon_read_only=True,
        daemon_messaging=True,
        select_effort=True,
    ),
)


def _create_adapter() -> Harness:
    from .lifecycle import CodexHarness

    return CodexHarness()


registration = HarnessRegistration(CODEX, _create_adapter, discover_models)
