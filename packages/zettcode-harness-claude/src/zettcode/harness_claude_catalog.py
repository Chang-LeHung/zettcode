"""Claude Code's advertised catalog, separate from the vendor SDK adapter."""

from __future__ import annotations

from pathlib import Path

from zettcode.harness import (
    ApprovalCapability,
    Capabilities,
    Harness,
    HarnessCatalog,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessModel,
    HarnessRegistration,
)

CLAUDE_CODE = HarnessDescriptor(
    id="claude-code",
    title="Claude Code",
    capabilities=Capabilities(
        resume=True,
        select_model=True,
        interrupt_timeout=15.0,
        foreground_approval=ApprovalCapability.FULL,
        operator_approval=True,
        user_questions=True,
        foreground_interrupt=True,
        foreground_preview=True,
        foreground_broker=True,
    ),
    models=(
        HarnessModel("sonnet", "Claude Sonnet (fallback alias)"),
        HarnessModel("opus", "Claude Opus (fallback alias)"),
        HarnessModel("haiku", "Claude Haiku (fallback alias)"),
    ),
)


def _create_adapter() -> Harness:
    from zettcode.harness_claude import ClaudeHarness

    return ClaudeHarness()


async def _discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    from zettcode.harness_claude import discover_models

    return await discover_models(workspace)


async def _discover_input(workspace: Path) -> HarnessInputCatalog:
    from zettcode.harness_claude import discover_input

    return await discover_input(workspace)


async def _discover_catalog(workspace: Path) -> HarnessCatalog:
    from zettcode.harness_claude import discover_catalog

    return await discover_catalog(workspace)


registration = HarnessRegistration(CLAUDE_CODE, _create_adapter, _discover_models, _discover_input, _discover_catalog)
