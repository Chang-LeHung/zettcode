"""Tests for harness input catalog discovery and sanitization in the SDK."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.harness import (
    Capabilities,
    HarnessCommand,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessMention,
    HarnessRegistration,
)
from zettcode.sdk.harnesses import ExternalBackend, discover_harnesses, sanitize_commands, sanitize_mentions


def test_sanitize_commands_and_mentions_drop_invalid_and_deduplicate() -> None:
    commands = sanitize_commands(
        [
            HarnessCommand("/review", "Review code", "<ref>"),
            HarnessCommand("/review", "duplicate"),
            HarnessCommand("no-slash", "invalid"),
            HarnessCommand("/has space", "invalid"),
            HarnessCommand("/ctrl", "bad\x00desc"),
        ]
    )
    assert commands == (HarnessCommand("/review", "Review code", "<ref>"),)

    mentions = sanitize_mentions(
        [
            HarnessMention("@skill-a", "A skill", kind="skill"),
            HarnessMention("@skill-a", "duplicate", kind="skill"),
            HarnessMention("no-at", "invalid"),
            HarnessMention("@bad space", "invalid"),
            HarnessMention("@ctrl", "bad", kind="ok\x00"),
        ]
    )
    assert mentions == (HarnessMention("@skill-a", "A skill", kind="skill"),)


@pytest.mark.asyncio
async def test_discover_input_merges_static_and_discovered_and_falls_back_on_error(tmp_path: Path) -> None:
    descriptor = HarnessDescriptor(
        id="vendor",
        title="Vendor",
        capabilities=Capabilities(),
        commands=(HarnessCommand("/compact", "Compact"),),
    )

    async def ok_probe(_workspace: Path) -> HarnessInputCatalog:
        return HarnessInputCatalog(
            commands=(HarnessCommand("/compact", "dup"), HarnessCommand("/plan", "Plan")),
            mentions=(HarnessMention("@refactor", "Refactor", kind="skill"),),
        )

    backend = ExternalBackend(descriptor, lambda: None, input_discovery=ok_probe)  # type: ignore[arg-type, return-value]
    catalog = await backend.discover_input(tmp_path)
    assert catalog.commands == (
        HarnessCommand("/compact", "Compact"),
        HarnessCommand("/plan", "Plan"),
    )
    assert catalog.mentions == (HarnessMention("@refactor", "Refactor", kind="skill"),)

    async def failing_probe(_workspace: Path) -> HarnessInputCatalog:
        raise RuntimeError("boom")

    fallback_backend = ExternalBackend(descriptor, lambda: None, input_discovery=failing_probe)  # type: ignore[arg-type, return-value]
    fallback = await fallback_backend.discover_input(tmp_path)
    assert fallback == HarnessInputCatalog(commands=(HarnessCommand("/compact", "Compact"),))


def test_discover_harnesses_rejects_invalid_static_command() -> None:
    bad = HarnessDescriptor(
        id="bad-vendor",
        title="Bad",
        capabilities=Capabilities(),
        commands=(HarnessCommand("not-a-slash"),),
    )

    class _EP:
        group = "zettcode.harnesses"
        name = "bad-vendor"

        def load(self) -> HarnessRegistration:
            return HarnessRegistration(bad, lambda: None)  # type: ignore[arg-type, return-value]

    assert discover_harnesses([_EP()]) == {}  # type: ignore[list-item]
