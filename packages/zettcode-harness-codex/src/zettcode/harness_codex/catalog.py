"""Codex harness registration; loading the descriptor does not import the vendor SDK."""

from zettcode.harness import (
    ApprovalCapability,
    Capabilities,
    Harness,
    HarnessCommand,
    HarnessDescriptor,
    HarnessRegistration,
)

from . import discover_catalog, discover_input, discover_models, discover_quota

CODEX = HarnessDescriptor(
    "codex",
    "Codex",
    Capabilities(
        resume=True,
        select_model=True,
        interrupt_timeout=5.0,
        select_effort=True,
        user_questions=True,
        daemon_read_only=True,
        daemon_workspace_write=True,
        daemon_plan=True,
        daemon_messaging=True,
        text_only=True,
        daemon_posix_only=True,
        resume_after_first_turn=True,
        foreground_interrupt=True,
        foreground_approval=ApprovalCapability.FULL,
        foreground_workspace_write=True,
        foreground_plan=True,
        foreground_broker=True,
        foreground_resume_tools=False,
    ),
    commands=(HarnessCommand("/compact", "compact the Codex thread context"),),
)


def _create_adapter() -> Harness:
    from .lifecycle import CodexHarness

    return CodexHarness()


registration = HarnessRegistration(
    CODEX, _create_adapter, discover_models, discover_input, discover_catalog, discover_quota
)
