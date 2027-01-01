"""AGY ACP prompt-cache telemetry and ``agy usage --json`` 5h/weekly quota discovery."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from zettcode.harness import QuotaGroup, QuotaWindow, TurnEnd, UsageUpdated
from zettcode.harness_agy.lifecycle import (
    _parse_agy_quota,
    _parse_agy_usage,
    _Turn,
    discover_quota,
)


def test_parse_agy_usage_computes_full_input_denominator_and_cache_reads():
    # Antigravity CLI usageFromModelUsageStats: inputTokens is uncached prompt tokens,
    # totalTokens == inputTokens + cachedReadTokens + cachedWriteTokens + outputTokens.
    raw = {
        "inputTokens": 200,
        "outputTokens": 150,
        "cachedReadTokens": 5000,
        "cachedWriteTokens": 300,
        "thoughtTokens": 40,
        "totalTokens": 5650,
    }
    parsed = _parse_agy_usage(raw)
    assert parsed == (5500, 150, 5000, 300, 40)


def test_parse_agy_usage_detects_pre_summed_input_tokens_without_double_counting():
    # If an ACP server ever reports OpenAI-style totalTokens == inputTokens + outputTokens
    # where cachedReadTokens is already inside inputTokens, preserve inputTokens as sent.
    raw = {
        "inputTokens": 5500,
        "outputTokens": 150,
        "cachedReadTokens": 5000,
        "cachedWriteTokens": 300,
        "thoughtTokens": 40,
        "totalTokens": 5650,
    }
    parsed = _parse_agy_usage(raw)
    assert parsed == (5500, 150, 5000, 300, 40)
    # Also handles pre-summed inputTokens when cachedReadTokens is omitted but cachedWriteTokens > 0.
    assert _parse_agy_usage(
        {"inputTokens": 500, "outputTokens": 100, "cachedWriteTokens": 200, "totalTokens": 600}
    ) == (
        500,
        100,
        None,
        200,
        None,
    )


def test_agy_turn_accumulates_multi_step_turn_usage_and_streams_preview():
    turn = _Turn(preview_text=True)
    turn.update(
        {
            "sessionUpdate": "usage_update",
            "used": 12_000,
            "size": 200_000,
            "_meta": {
                "antigravity": {
                    "turnUsage": {
                        "inputTokens": 1000,
                        "outputTokens": 200,
                        "cachedReadTokens": 3000,
                        "cachedWriteTokens": 0,
                        "thoughtTokens": 50,
                        "totalTokens": 4200,
                    }
                }
            },
        }
    )
    turn.update(
        {
            "sessionUpdate": "usage_update",
            "used": 14_500,
            "size": 200_000,
            "_meta": {
                "antigravity": {
                    "turnUsage": {
                        "inputTokens": 500,
                        "outputTokens": 300,
                        "cachedReadTokens": 4500,
                        "cachedWriteTokens": 100,
                        "thoughtTokens": 80,
                        "totalTokens": 5400,
                    }
                }
            },
        }
    )

    assert turn.context_tokens == 14_500
    assert turn.context_window == 200_000
    assert turn.input_tokens == 9100  # (1000+3000) + (500+4500+100)
    assert turn.cached_input_tokens == 7500  # 3000 + 4500
    assert turn.cache_creation_tokens == 100
    assert turn.output_tokens == 500
    assert turn.thought_tokens == 130
    assert turn.requests == 2

    # Coalesced live UsageUpdated preview carries both context and cache counters.
    live = turn.events.get_nowait()
    assert live == UsageUpdated(
        context_tokens=14_500,
        context_window=200_000,
        input_tokens=9100,
        output_tokens=500,
        cached_input_tokens=7500,
    )


def test_agy_turn_drops_partial_cache_coverage_when_a_step_omits_cached_reads():
    turn = _Turn(preview_text=False)
    turn.update(
        {
            "sessionUpdate": "usage_update",
            "_meta": {"antigravity": {"turnUsage": {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 400}}},
        }
    )
    turn.update(
        {
            "sessionUpdate": "usage_update",
            "_meta": {"antigravity": {"turnUsage": {"inputTokens": 100, "outputTokens": 20}}},
        }
    )
    assert turn.input_tokens == 600
    assert turn.output_tokens == 40
    assert turn.cached_input_tokens is None
    assert turn.requests == 2


def test_parse_agy_quota_extracts_5h_and_weekly_groups_and_omits_empty_plans():
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.56,
                                "reset_time": "2027-01-03T14:14:26Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.94,
                                "reset_time": "2027-01-01T05:14:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ]
            },
        },
    }
    quota = _parse_agy_quota(payload)
    assert quota is not None
    assert quota.harness == "agy" and quota.title == "AGY"
    assert len(quota.groups) == 2
    g0, g1 = quota.groups
    assert g0.name == "Gemini Models"
    assert g0.five_hour is not None and abs(g0.five_hour.used_percent - 6.0) < 1e-6
    assert g0.five_hour.resets_at is not None and g0.five_hour.resets_at > 1_700_000_000
    assert g0.weekly is not None and abs(g0.weekly.used_percent - 44.0) < 1e-6
    assert g1.name == "Claude and GPT models"
    assert g1.five_hour == QuotaWindow("5h", "5h", 0.0, resets_at=None, status="allowed")
    assert g1.weekly == QuotaWindow("weekly", "7d", 0.0, resets_at=None, status="allowed")

    # Logged out or consumption-only PAYG with no 5h/weekly buckets returns None.
    assert _parse_agy_quota({"status": "ERROR"}) is None
    assert _parse_agy_quota({"status": "SUCCESS", "command": {"data": {"groups": []}}}) is None


async def test_discover_quota_invokes_agy_usage_json_and_handles_signed_out(tmp_path: Path, monkeypatch):
    import os

    script = tmp_path / "fake-agy"
    if os.name == "posix":
        script.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "usage" ] && [ "$2" = "--json" ]; then\n'
            '  echo \'{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"5h","remaining_fraction":0.75,"reset_time":"2027-01-01T05:00:00Z"},{"window":"weekly","remaining_fraction":0.50,"reset_time":"2027-01-05T00:00:00Z"}]}]}}}\'\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        monkeypatch.setattr("zettcode.harness_agy.lifecycle._launch", lambda: (str(script), {"PATH": "/usr/bin:/bin"}))

        quota = await discover_quota(tmp_path)
        assert quota is not None
        assert quota.groups == (
            QuotaGroup(
                name="Gemini Models",
                five_hour=QuotaWindow("5h", "5h", 25.0, resets_at=1798779600.0, status="allowed"),
                weekly=QuotaWindow("weekly", "7d", 50.0, resets_at=1799107200.0, status="allowed"),
            ),
        )

        # Signed out (exit code 1) returns None cleanly.
        script.write_text("#!/bin/sh\necho 'Not currently signed in.' >&2\nexit 1\n", encoding="utf-8")
        script.chmod(0o755)
        assert await discover_quota(tmp_path) is None
    else:
        monkeypatch.setattr("zettcode.harness_agy.lifecycle._launch", lambda: (str(script), {"PATH": ""}))
        state = ["signed_in"]

        class _FakeProc:
            def __init__(self, rc: int, out: bytes) -> None:
                self.returncode = rc
                self._out = out

            async def communicate(self) -> tuple[bytes, bytes]:
                return self._out, b""

        orig_exec = asyncio.create_subprocess_exec

        async def _fake_exec(*cmd, **kwargs):
            assert cmd == (str(script), "usage", "--json")
            assert kwargs.get("cwd") == str(tmp_path)
            if state[0] == "signed_in":
                body = (
                    b'{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models",'
                    b'"buckets":[{"window":"5h","remaining_fraction":0.75,"reset_time":"2027-01-01T05:00:00Z"},'
                    b'{"window":"weekly","remaining_fraction":0.50,"reset_time":"2027-01-05T00:00:00Z"}]}]}}}'
                )
                return _FakeProc(0, body)
            return _FakeProc(1, b"")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        quota = await discover_quota(tmp_path)
        assert quota is not None
        assert quota.groups == (
            QuotaGroup(
                name="Gemini Models",
                five_hour=QuotaWindow("5h", "5h", 25.0, resets_at=1798779600.0, status="allowed"),
                weekly=QuotaWindow("weekly", "7d", 50.0, resets_at=1799107200.0, status="allowed"),
            ),
        )
        state[0] = "signed_out"
        assert await discover_quota(tmp_path) is None
        monkeypatch.setattr(asyncio, "create_subprocess_exec", orig_exec)

    # Missing executable returns None cleanly without raising FileNotFoundError on all platforms.
    monkeypatch.setattr(
        "zettcode.harness_agy.lifecycle._launch",
        lambda: (str(tmp_path / "does-not-exist"), {"PATH": "/usr/bin:/bin"}),
    )
    assert await discover_quota(tmp_path) is None
    _ = TurnEnd, json, asyncio
