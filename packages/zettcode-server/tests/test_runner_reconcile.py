"""Tests for Runner session-setting reconciliation via the Phase 4A SessionMetadataBag API."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from zettcode.server.runner import Runner
from zettcode.server.settings import Settings


def test_reconcile_session_settings_uses_delete_session_attr_without_private_caches(tmp_path: Path):
    """`_reconcile_session_settings` clears cached core session attrs via `runtime.delete_session_attr`."""
    deleted: list[tuple[str, str, str]] = []
    adopted: list[str] = []

    class FakeRuntime:
        session_id = "sess-1"
        default_permission = "ask"
        default_effort = "medium"

        def delete_session_attr(self, session_id: str, namespace: str, key: str) -> bool:
            deleted.append((session_id, namespace, key))
            return True

        def _adopt_mode(self) -> None:
            adopted.append("mode")

        def _adopt_permission(self) -> None:
            adopted.append("permission")

        def adopt_effort(self) -> None:
            adopted.append("effort")

        def permission_choice(self, session_id: str) -> str | None:
            del session_id
            return "safe"

        def effort_choice(self, session_id: str) -> str | None:
            del session_id
            return "high"

    fake_client = SimpleNamespace(
        _agent=SimpleNamespace(runtime=FakeRuntime()),
        permission="ask",
        effort="medium",
    )
    runner = Runner(Settings(workspace=tmp_path))

    # Without overrides, only mode and bot_id caches are invalidated.
    runner._reconcile_session_settings("sess-1", fake_client)  # type: ignore[arg-type]
    assert deleted == [("sess-1", "core", "mode"), ("sess-1", "core", "bot_id")]
    assert adopted == ["mode"]

    # With remembered overrides, permission and effort caches are also invalidated via delete_session_attr.
    deleted.clear()
    adopted.clear()
    runner.record_session_settings("sess-1", permission="full", effort="low")
    runner._reconcile_session_settings("sess-1", fake_client)  # type: ignore[arg-type]
    assert deleted == [
        ("sess-1", "core", "mode"),
        ("sess-1", "core", "bot_id"),
        ("sess-1", "core", "permission"),
        ("sess-1", "core", "effort"),
    ]
    assert adopted == ["mode", "permission", "effort"]
    assert runner._session_settings["sess-1"]["permission"] == "safe"
    assert runner._session_settings["sess-1"]["effort"] == "high"
