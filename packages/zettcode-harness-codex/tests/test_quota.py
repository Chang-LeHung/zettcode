"""Codex ChatGPT OAuth 5h/weekly quota discovery and API-key omission."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from openai_codex import CodexError
from openai_codex.generated.v2_all import GetAccountRateLimitsResponse, GetAccountResponse

from zettcode.harness import QuotaGroup, QuotaWindow
from zettcode.harness_codex import _parse_codex_quota, discover_quota


@pytest.fixture
def codex_client(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr("openai_codex.client.CodexClient", constructor)
    return constructor, constructor.return_value


async def test_discover_quota_returns_5h_and_weekly_for_chatgpt_login(codex_client, tmp_path: Path):
    _, instance = codex_client
    account = GetAccountResponse.model_validate(
        {
            "account": {"type": "chatgpt", "email": "dev@example.com", "planType": "plus"},
            "requiresOpenaiAuth": True,
        }
    )
    limits = GetAccountRateLimitsResponse.model_validate(
        {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "limitName": "Codex",
                "planType": "plus",
                "primary": {"usedPercent": 18, "windowDurationMins": 300, "resetsAt": 1800003600},
                "secondary": {"usedPercent": 84, "windowDurationMins": 10080, "resetsAt": 1800500000},
            },
        }
    )
    instance.request.side_effect = [account, limits]

    quota = await discover_quota(tmp_path)
    assert quota is not None
    assert quota.harness == "codex"
    assert quota.title == "Codex"
    assert quota.plan == "Plus"
    assert quota.groups == (
        QuotaGroup(
            name="Codex",
            five_hour=QuotaWindow("5h", "5h", 18.0, resets_at=1800003600.0, status="allowed"),
            weekly=QuotaWindow("weekly", "7d", 84.0, resets_at=1800500000.0, status="warning"),
        ),
    )
    instance.close.assert_called_once_with()


async def test_discover_quota_omits_api_key_or_signed_out_accounts_without_reading_rate_limits(
    codex_client, tmp_path: Path
):
    _, instance = codex_client
    instance.request.return_value = GetAccountResponse.model_validate(
        {"account": {"type": "apiKey"}, "requiresOpenaiAuth": False}
    )

    assert await discover_quota(tmp_path) is None
    assert [call.args[0] for call in instance.request.call_args_list] == ["account/read"]
    instance.close.assert_called_once_with()

    # Signed-out (account=None) or RPC error also returns None cleanly.
    assert _parse_codex_quota({"account": None}, {}) is None
    instance.request.side_effect = CodexError("unauthenticated")
    assert await discover_quota(tmp_path) is None

    # client.start() failure (e.g. missing binary FileNotFoundError) must not re-raise from finally.
    instance.start.side_effect = FileNotFoundError("codex not installed")
    assert await discover_quota(tmp_path) is None

    # Transient rateLimits/read failure after confirmed chatgpt login preserves authenticated state (empty groups).
    instance.start.side_effect = None
    chatgpt_acc = GetAccountResponse.model_validate(
        {"account": {"type": "chatgpt", "email": "dev@example.com", "planType": "pro"}, "requiresOpenaiAuth": True}
    )
    instance.request.side_effect = [chatgpt_acc, CodexError("rate limit endpoint timeout")]
    transient = await discover_quota(tmp_path)
    assert transient is not None and transient.plan == "Pro" and transient.groups == ()
