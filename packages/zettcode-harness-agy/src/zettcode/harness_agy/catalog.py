"""Antigravity CLI capability catalog; importing it does not launch the CLI."""

from pathlib import Path

from zettcode.harness import (
    ApprovalCapability,
    Capabilities,
    Harness,
    HarnessCatalog,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessModel,
    HarnessQuota,
    HarnessRegistration,
)

AGY = HarnessDescriptor(
    "agy",
    "AGY",
    Capabilities(
        resume=True,
        select_model=True,
        open_effort=True,
        bound_effort=True,
        interrupt_timeout=8.0,
        foreground_approval=ApprovalCapability.FULL,
        operator_approval=True,
        user_questions=True,
        foreground_interrupt=True,
        foreground_broker=True,
        daemon_posix_only=True,
    ),
    startup_timeout=45.0,
)


def _create() -> Harness:
    from .lifecycle import AgyHarness

    return AgyHarness()


async def _discover(workspace: Path) -> tuple[HarnessModel, ...]:
    from .lifecycle import discover_models

    return await discover_models(workspace)


async def _discover_input(workspace: Path) -> HarnessInputCatalog:
    from .lifecycle import discover_input

    return await discover_input(workspace)


async def _discover_catalog(workspace: Path) -> HarnessCatalog:
    from .lifecycle import discover_catalog

    return await discover_catalog(workspace)


async def _discover_quota(workspace: Path) -> HarnessQuota | None:
    from .lifecycle import discover_quota

    return await discover_quota(workspace)


registration = HarnessRegistration(AGY, _create, _discover, _discover_input, _discover_catalog, _discover_quota)
