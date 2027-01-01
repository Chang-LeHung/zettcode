"""Claude Code's advertised catalog, separate from the vendor SDK adapter."""

from __future__ import annotations

from pathlib import Path

from zettcode.harness import (
    ApprovalCapability,
    Capabilities,
    EffortOption,
    Harness,
    HarnessCatalog,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessModel,
    HarnessQuota,
    HarnessRegistration,
)

_FALLBACK_CLAUDE_EFFORTS: tuple[EffortOption, ...] = (
    EffortOption("off", "Disable extended thinking"),
    EffortOption("low", "Minimal thinking, fastest responses"),
    EffortOption("medium", "Moderate thinking depth"),
    EffortOption("high", "Deep reasoning (default)"),
    EffortOption("max", "Maximum thinking effort"),
)

CLAUDE_CODE = HarnessDescriptor(
    id="claude-code",
    title="Claude Code",
    capabilities=Capabilities(
        resume=True,
        select_model=True,
        select_effort=True,
        open_effort=True,
        interrupt_timeout=15.0,
        foreground_approval=ApprovalCapability.FULL,
        operator_approval=True,
        user_questions=True,
        foreground_interrupt=True,
        foreground_preview=True,
        foreground_broker=True,
    ),
    models=(
        HarnessModel("sonnet", "Claude Sonnet (fallback alias)", _FALLBACK_CLAUDE_EFFORTS, "high", True),
        HarnessModel("opus", "Claude Opus (fallback alias)", _FALLBACK_CLAUDE_EFFORTS, "high", True),
        HarnessModel("haiku", "Claude Haiku (fallback alias)", (), None, False),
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


async def _discover_quota(workspace: Path) -> HarnessQuota | None:
    from zettcode.harness_claude import discover_quota

    return await discover_quota(workspace)


registration = HarnessRegistration(
    CLAUDE_CODE, _create_adapter, _discover_models, _discover_input, _discover_catalog, _discover_quota
)
