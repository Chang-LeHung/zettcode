"""Claude Code's advertised catalog, separate from the vendor SDK adapter."""

from __future__ import annotations

from zettcode.harness import Capabilities, Harness, HarnessDescriptor, HarnessModel, HarnessRegistration

CLAUDE_CODE = HarnessDescriptor(
    id="claude-code",
    title="Claude Code",
    capabilities=Capabilities(resume=True, select_model=True, interrupt_timeout=15.0),
    models=(
        HarnessModel("sonnet", "Claude Sonnet"),
        HarnessModel("opus", "Claude Opus"),
        HarnessModel("haiku", "Claude Haiku"),
    ),
)


def _create_adapter() -> Harness:
    from zettcode.harness_claude import ClaudeHarness

    return ClaudeHarness()


registration = HarnessRegistration(CLAUDE_CODE, _create_adapter)
