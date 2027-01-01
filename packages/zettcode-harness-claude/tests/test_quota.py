"""Claude Code 5h/weekly quota discovery and mid-turn RateLimitEvent capture."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from zettcode import harness_claude
from zettcode.harness import Prompt, QuotaGroup, QuotaWindow, TurnEnd


def test_parse_claude_quota_normalizes_percentage_windows_and_scoped_models():
    payload = {
        "subscription_type": "max",
        "rate_limits_available": True,
        "rate_limits": {
            "five_hour": {"utilization": 32.5, "resets_at": "2027-01-01T06:00:00Z"},
            "seven_day": {"utilization": 68.0, "resets_at": "2027-01-06T00:00:00Z"},
            "seven_day_sonnet": {"utilization": 15.0, "resets_at": "2027-01-06T00:00:00Z"},
            "model_scoped": [
                {"display_name": "Sonnet", "utilization": 15.0, "resets_at": "2027-01-06T00:00:00Z"},
                {"display_name": "Opus", "utilization": 92.0, "resets_at": "2027-01-06T00:00:00Z"},
            ],
        },
    }
    quota = harness_claude._parse_claude_quota(payload, logged_in=True)
    assert quota is not None
    assert quota.harness == "claude-code" and quota.plan == "Max"
    assert [g.name for g in quota.groups] == ["Claude Code", "Sonnet", "Opus"]
    assert quota.groups[0].five_hour == QuotaWindow("5h", "5h", 32.5, resets_at=1798783200.0, status="allowed")
    assert quota.groups[0].weekly == QuotaWindow("weekly", "7d", 68.0, resets_at=1799193600.0, status="allowed")
    assert quota.groups[2].weekly == QuotaWindow("weekly", "7d", 92.0, resets_at=1799193600.0, status="warning")


async def test_discover_quota_skips_sdk_launch_when_auth_status_is_logged_out(tmp_path: Path, monkeypatch):
    async def fake_auth(_ws: Path) -> bool:
        return False

    monkeypatch.setattr(harness_claude, "_claude_auth_logged_in", fake_auth)
    monkeypatch.setattr(
        harness_claude,
        "ClaudeSDKClient",
        lambda **_: (_ for _ in ()).throw(AssertionError("should not connect when logged out")),
    )
    assert await harness_claude.discover_quota(tmp_path) is None


async def test_discover_quota_queries_get_usage_control_request_when_logged_in(tmp_path: Path, monkeypatch):
    async def fake_auth(_ws: Path) -> bool:
        return True

    send_ctrl = AsyncMock(
        return_value={
            "subscription_type": "pro",
            "rate_limits_available": True,
            "rate_limits": {
                "five_hour": {"utilization": 12.0, "resets_at": "2027-01-01T06:00:00Z"},
                "seven_day": {"utilization": 45.0, "resets_at": "2027-01-06T00:00:00Z"},
            },
        }
    )
    client = AsyncMock()
    client._query = SimpleNamespace(_send_control_request=send_ctrl)

    monkeypatch.setattr(harness_claude, "_claude_auth_logged_in", fake_auth)
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", lambda **_: client)

    quota = await harness_claude.discover_quota(tmp_path)
    assert quota is not None
    assert quota.plan == "Pro"
    assert quota.groups == (
        QuotaGroup(
            name="Claude Code",
            five_hour=QuotaWindow("5h", "5h", 12.0, resets_at=1798783200.0, status="allowed"),
            weekly=QuotaWindow("weekly", "7d", 45.0, resets_at=1799193600.0, status="allowed"),
        ),
    )
    send_ctrl.assert_awaited_once_with({"subtype": "get_usage", "skip_behaviors": True}, timeout=4.5)
    client.disconnect.assert_awaited_once_with()

    # Python 3.10 asyncio.TimeoutError during get_usage preserves authenticated HarnessQuota(groups=()).
    send_ctrl.side_effect = asyncio.TimeoutError()
    fallback = await harness_claude.discover_quota(tmp_path)
    assert fallback is not None and fallback.harness == "claude-code" and fallback.groups == ()


async def test_claude_turn_captures_rate_limit_events_into_turn_telemetry():
    rate_cls = harness_claude._RATE_LIMIT_EVENT_CLS
    if rate_cls is None:
        return
    info_cls = getattr(harness_claude._claude_sdk_types, "RateLimitInfo", None)
    assert info_cls is not None

    sid = "11111111-1111-1111-1111-111111111111"
    prompt_uuid_box: list[str] = []

    class FakeClient:
        async def query(self, stream):
            async for item in stream:
                prompt_uuid_box.append(item["uuid"])

        async def receive_messages(self):
            pid = prompt_uuid_box[0]
            yield rate_cls(
                rate_limit_info=info_cls(
                    status="allowed",
                    resets_at=1800001800,
                    rate_limit_type="five_hour",
                    utilization=0.25,
                ),
                uuid="rl-1",
                session_id=sid,
            )
            yield rate_cls(
                rate_limit_info=info_cls(
                    status="allowed_warning",
                    resets_at=1800400000,
                    rate_limit_type="seven_day",
                    utilization=0.82,
                ),
                uuid="rl-2",
                session_id=sid,
            )
            # Foreign session RateLimitEvent must be ignored.
            yield rate_cls(
                rate_limit_info=info_cls(
                    status="rejected",
                    resets_at=1800400000,
                    rate_limit_type="five_hour",
                    utilization=1.0,
                ),
                uuid="rl-foreign",
                session_id="22222222-2222-2222-2222-222222222222",
            )
            yield AssistantMessage(
                content=[TextBlock(text="ok")],
                model="claude-sonnet-4-6",
                session_id=sid,
                user_message_uuid=pid,
                message_id="msg-1",
                usage={"input_tokens": 100, "cache_read_input_tokens": 400, "cache_creation_input_tokens": 0},
            )
            yield ResultMessage(
                subtype="success",
                duration_ms=500,
                duration_api_ms=400,
                is_error=False,
                num_turns=1,
                session_id=sid,
                total_cost_usd=0.01,
                usage={
                    "input_tokens": 100,
                    "cache_read_input_tokens": 400,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 50,
                },
                result="ok",
                user_message_uuid=pid,
            )

    conv = harness_claude.ClaudeConversation(FakeClient(), sid)  # type: ignore[arg-type]
    events = [ev async for ev in conv.turn(Prompt("hi"))]
    end = events[-1]
    assert isinstance(end, TurnEnd) and end.telemetry is not None
    assert end.telemetry.input_tokens == 500
    assert end.telemetry.cached_input_tokens == 400
    assert end.telemetry.quota_windows == (
        QuotaWindow("5h", "5h", 25.0, resets_at=1800001800.0, status="allowed"),
        QuotaWindow("weekly", "7d", 82.0, resets_at=1800400000.0, status="warning"),
    )

    # Rate-limit rejection (ResultMessage.is_error=True) still preserves observed RateLimitEvent windows!
    class RejectedClient:
        async def query(self, stream):
            prompt_uuid_box.clear()
            async for item in stream:
                prompt_uuid_box.append(item["uuid"])

        async def receive_messages(self):
            yield rate_cls(
                rate_limit_info=info_cls(
                    status="rejected",
                    resets_at=1800003600,
                    rate_limit_type="five_hour",
                    utilization=1.0,
                ),
                uuid="rl-rej",
                session_id=sid,
            )
            yield ResultMessage(
                subtype="error_during_execution",
                duration_ms=100,
                duration_api_ms=0,
                is_error=True,
                num_turns=1,
                session_id=sid,
                total_cost_usd=0.0,
                usage=None,
                result="5-hour rate limit reached",
                user_message_uuid=prompt_uuid_box[0],
            )

    rej_conv = harness_claude.ClaudeConversation(RejectedClient(), sid)  # type: ignore[arg-type]
    rej_events = [ev async for ev in rej_conv.turn(Prompt("hi"))]
    rej_end = rej_events[-1]
    assert isinstance(rej_end, TurnEnd) and rej_end.error == "5-hour rate limit reached"
    assert rej_end.telemetry is not None
    assert rej_end.telemetry.quota_windows == (
        QuotaWindow("5h", "5h", 100.0, resets_at=1800003600.0, status="rejected"),
    )
