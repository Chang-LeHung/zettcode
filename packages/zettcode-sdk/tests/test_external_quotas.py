"""External account quota SWR cache, turn-window fallback, and AGY cache-hit ledger folding."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from zettcode.daemon.external_usage import ExternalUsage
from zettcode.engine.storage.layout import claim_workspace, find_workspace
from zettcode.harness import HarnessQuota, QuotaGroup, QuotaWindow, TurnTelemetry
from zettcode.sdk import external_quotas
from zettcode.sdk.external_history import ExternalHistory
from zettcode.sdk.external_quotas import (
    clear_external_quota_cache,
    read_cached_quotas,
    record_turn_quota_windows,
    refresh_external_quotas,
)
from zettcode.sdk.external_usage_ledger import clear_external_usage_cache, merge_external_workspace_usage
from zettcode.sdk.types import Totals, WorkspaceUsage


async def test_refresh_and_read_cached_quotas_orders_logged_in_and_omits_logged_out(tmp_path: Path, monkeypatch):
    clear_external_quota_cache()
    store = tmp_path / "sessions"
    store.mkdir()

    agy_quota = HarnessQuota(
        harness="agy",
        title="AGY",
        groups=(
            QuotaGroup(
                name="Gemini Models",
                five_hour=QuotaWindow("5h", "5h", 6.0, resets_at=2_000_003_600.0),
                weekly=QuotaWindow("weekly", "7d", 44.0, resets_at=2_000_200_000.0),
            ),
        ),
    )

    async def fake_probe(_ws: Path) -> dict[str, HarnessQuota | None]:
        return {
            "codex": None,  # API-key / logged out -> omitted
            "agy": agy_quota,
            "claude-code": HarnessQuota("claude-code", "Claude Code", plan="Max", groups=()),
        }

    monkeypatch.setattr(external_quotas, "_probe_installed_quotas", fake_probe)

    # Record live turn windows for claude-code (setup-token mode where get_usage lacks profile scope).
    record_turn_quota_windows(
        "claude-code",
        (
            QuotaWindow("5h", "5h", 31.0, resets_at=2_000_005_000.0, status="allowed"),
            QuotaWindow("weekly", "7d", 64.0, resets_at=2_000_300_000.0, status="allowed"),
        ),
        store=store,
        now=2_000_000_000.0,
    )
    # Also record stale turn windows for codex — refresh must purge them because codex returned None (logged out).
    record_turn_quota_windows(
        "codex",
        (QuotaWindow("5h", "5h", 10.0, resets_at=2_000_005_000.0),),
        store=store,
        now=2_000_000_000.0,
    )

    quotas = await refresh_external_quotas(tmp_path, store=store, now=2_000_000_010.0)
    assert [q.harness for q in quotas] == ["agy", "claude-code"]
    assert quotas[0].groups[0].five_hour is not None and quotas[0].groups[0].five_hour.used_percent == 6.0
    assert quotas[1].plan == "Max"
    assert quotas[1].groups[0].five_hour is not None and quotas[1].groups[0].five_hour.used_percent == 31.0
    assert quotas[1].groups[0].weekly is not None and quotas[1].groups[0].weekly.used_percent == 64.0

    # Disk SWR cache reloads cleanly after clearing memory cache.
    clear_external_quota_cache()
    cached, fresh = read_cached_quotas(store=store, now=2_000_000_030.0)
    assert fresh is True
    assert [q.harness for q in cached] == ["agy", "claude-code"]

    # Past fresh_ttl (60s) but within stale_ttl (900s): still returns SWR snapshot with fresh=False.
    stale, fresh_after = read_cached_quotas(store=store, now=2_000_000_120.0)
    assert fresh_after is False
    assert [q.harness for q in stale] == ["agy", "claude-code"]


async def test_quota_cache_never_creates_directories_for_nonexistent_store(tmp_path: Path, monkeypatch):
    clear_external_quota_cache()
    uncreated_store = tmp_path / "missing" / "sessions"

    async def fake_probe(_ws: Path) -> dict[str, HarnessQuota | None]:
        return {
            "agy": HarnessQuota(
                "agy",
                "AGY",
                groups=(QuotaGroup("Gemini Models", five_hour=QuotaWindow("5h", "5h", 12.0)),),
            )
        }

    monkeypatch.setattr(external_quotas, "_probe_installed_quotas", fake_probe)
    cached_before, fresh_before = read_cached_quotas(store=uncreated_store)
    assert cached_before == () and fresh_before is False
    assert not (tmp_path / "missing").exists()

    loaded = await refresh_external_quotas(tmp_path, store=uncreated_store)
    assert len(loaded) == 1
    assert not (tmp_path / "missing").exists(), "must keep memory snapshot only when store directory does not exist"


def test_agy_turn_telemetry_produces_accurate_cache_hit_rate_in_usage_ledger(tmp_path: Path, monkeypatch):
    clear_external_usage_cache()
    fake_ext_root = tmp_path / "daemons" / "external-history"
    monkeypatch.setattr("zettcode.sdk.external_usage_ledger._external_root", lambda: fake_ext_root)
    ws = tmp_path / "project"
    ws.mkdir()

    sid = str(uuid4())
    folder = find_workspace(fake_ext_root, ws)
    claim_workspace(folder, ws)
    journal = ExternalHistory(folder / sid / "events.jsonl")
    journal.initialize(sid, "agy", "gemini-neon", foreground=True, title="AGY cache test")

    # Simulate an AGY turn reporting TurnTelemetry populated from _meta.antigravity.turnUsage.
    usage = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            model="gemini-neon",
            effort="high",
            context_tokens=18_000,
            context_window=1_000_000,
            input_tokens=10_000,
            cached_input_tokens=8_500,
            cache_creation_input_tokens=500,
            output_tokens=1_200,
            reasoning_output_tokens=300,
            requests=2,
        )
    )
    assert usage.cache is not None and usage.cache.read_tokens == 8_500 and usage.cache.input_tokens == 10_000
    journal.append(
        1,
        "end",
        text="done",
        error=None,
        interrupted=False,
        usage={**usage.to_wire(), "model": "gemini-neon", "effort": "high"},
    )

    merged = merge_external_workspace_usage(ws, WorkspaceUsage(sessions=(), models=(), days=(), total=Totals()))
    assert len(merged.models) == 1
    assert merged.models[0].model == "agy:gemini-neon"
    assert merged.total.input_tokens == 10_000
    assert merged.total.cache_read_tokens == 8_500
    assert merged.total.cache_write_tokens == 500
    assert merged.total.reasoning_tokens == 300
    assert merged.total.cache_reported is True
    assert merged.total.cache_share == 0.85

    # Partial or unmeasured cache coverage (cached_input_tokens=None -> from_start=False)
    # must set cache_reported=False and never fabricate 0.0% or diluted cache_share (W22/W32).
    sid_partial = str(uuid4())
    journal_partial = ExternalHistory(folder / sid_partial / "events.jsonl")
    journal_partial.initialize(sid_partial, "agy", "gemini-neon", foreground=True, title="Partial cache")
    partial_usage = ExternalUsage(complete=True).observe(
        TurnTelemetry(model="gemini-neon", input_tokens=600, output_tokens=40, cached_input_tokens=None)
    )
    journal_partial.append(
        1,
        "end",
        text="done",
        error=None,
        interrupted=False,
        usage={**partial_usage.to_wire(), "model": "gemini-neon"},
    )
    clear_external_usage_cache()
    ws_partial_only = tmp_path / "partial-ws"
    ws_partial_only.mkdir()
    p_folder = find_workspace(fake_ext_root, ws_partial_only)
    claim_workspace(p_folder, ws_partial_only)
    j2 = ExternalHistory(p_folder / sid_partial / "events.jsonl")
    j2.initialize(sid_partial, "agy", "gemini-neon", foreground=True, title="Partial cache")
    j2.append(1, "end", text="done", error=None, interrupted=False, usage=partial_usage.to_wire())
    merged_partial = merge_external_workspace_usage(
        ws_partial_only, WorkspaceUsage(sessions=(), models=(), days=(), total=Totals())
    )
    assert merged_partial.total.input_tokens == 600
    assert merged_partial.total.cache_reported is False
    assert merged_partial.total.cache_share is None


async def test_transient_probe_failure_preserves_swr_cache_and_turn_windows_and_disk_unlink_invalidates(
    tmp_path: Path, monkeypatch
):
    clear_external_quota_cache()
    cache_file = tmp_path / "cache" / "harness-quotas.json"
    agy_quota = HarnessQuota(
        harness="agy",
        title="AGY",
        groups=(QuotaGroup("Gemini Models", five_hour=QuotaWindow("5h", "5h", 14.0)),),
    )

    state_mode = ["ok"]

    async def fake_probe(_ws: Path):
        if state_mode[0] == "ok":
            return {"agy": agy_quota, "claude-code": HarnessQuota("claude-code", "Claude Code", groups=())}
        return {"agy": external_quotas._PROBE_FAILED, "claude-code": external_quotas._PROBE_FAILED}

    monkeypatch.setattr(external_quotas, "_probe_installed_quotas", fake_probe)
    record_turn_quota_windows(
        "claude-code",
        (QuotaWindow("5h", "5h", 42.0, resets_at=2_000_010_000.0),),
        cache_path=cache_file,
        now=2_000_000_000.0,
    )
    first = await refresh_external_quotas(tmp_path, cache_path=cache_file, now=2_000_000_010.0)
    assert [q.harness for q in first] == ["agy", "claude-code"]

    # Transient timeout/error must NOT treat harnesses as logged out or wipe turn_windows.
    state_mode[0] = "fail"
    second = await refresh_external_quotas(tmp_path, cache_path=cache_file, now=2_000_000_050.0)
    assert [q.harness for q in second] == ["agy", "claude-code"]
    assert second[0].groups[0].five_hour is not None and second[0].groups[0].five_hour.used_percent == 14.0
    assert second[1].groups[0].five_hour is not None and second[1].groups[0].five_hour.used_percent == 42.0

    # Deleting the disk file invalidates the in-memory stamp mirror instead of serving deleted data forever.
    cache_file.unlink()
    after_unlink, fresh_after_unlink = read_cached_quotas(cache_path=cache_file, now=2_000_000_055.0)
    assert after_unlink == () and fresh_after_unlink is False
