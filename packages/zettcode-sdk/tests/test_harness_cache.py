"""Tests for two-tier external harness model catalog caching (memory + disk + SWR + single-flight)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from zettcode.harness import Capabilities, Harness, HarnessDescriptor, HarnessModel
from zettcode.paths import HARNESS_CATALOG_CACHE_VARIABLE
from zettcode.sdk.harness_cache import (
    cached_discover_models,
    clear_harness_catalog_cache,
    read_cached_models,
)
from zettcode.sdk.harnesses import ExternalBackend


def _backend(harness_id: str, probe) -> ExternalBackend:
    descriptor = HarnessDescriptor(
        id=harness_id,
        title=harness_id.title(),
        capabilities=Capabilities(resume=True, select_model=True),
        models=(HarnessModel("static", "Static Fallback"),),
    )

    def _unused_factory() -> Harness:  # pragma: no cover - discovery never instantiates adapters
        raise AssertionError("adapter factory must not be called")

    return ExternalBackend(descriptor=descriptor, factory=_unused_factory, model_discovery=probe)


@pytest.fixture(autouse=True)
def _clean_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(HARNESS_CATALOG_CACHE_VARIABLE, str(tmp_path / "harness-catalogs.json"))
    clear_harness_catalog_cache()
    yield
    clear_harness_catalog_cache()


async def test_discover_models_caches_in_memory_and_on_disk_across_restarts(tmp_path: Path):
    calls = 0

    async def probe(_ws: Path) -> tuple[HarnessModel, ...]:
        nonlocal calls
        calls += 1
        return (HarnessModel("claude-sonnet-4-6", "Claude Sonnet 4.6"),)

    backend = _backend("claude", probe)
    first, fb1 = await backend.discover_models(tmp_path)
    assert not fb1 and first == (HarnessModel("claude-sonnet-4-6", "Claude Sonnet 4.6"),)
    assert calls == 1

    # L1 memory hit avoids re-probing.
    second, fb2 = await backend.discover_models(tmp_path)
    assert not fb2 and second == first
    assert calls == 1

    # Simulate fresh process restart: clear memory cache, verify L2 disk hit + sync read_cached_models.
    clear_harness_catalog_cache()
    assert read_cached_models("claude") == first
    third, fb3 = await backend.discover_models(tmp_path)
    assert not fb3 and third == first
    assert calls == 1

    # Explicit force_refresh bypasses cache and re-probes.
    fourth, fb4 = await backend.discover_models(tmp_path, force_refresh=True)
    assert not fb4 and fourth == first
    assert calls == 2


async def test_stale_while_revalidate_returns_cached_immediately_and_refreshes_in_background():
    now = [1000.0]
    calls = 0
    refreshed = asyncio.Event()

    async def probe() -> tuple[tuple[HarnessModel, ...], bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return (HarnessModel("v1", "Model V1"),), False
        refreshed.set()
        return (HarnessModel("v2", "Model V2"),), False

    first, fb1 = await cached_discover_models(
        "claude", probe, probe, fresh_ttl=10.0, stale_ttl=100.0, now_fn=lambda: now[0]
    )
    assert not fb1 and first == (HarnessModel("v1", "Model V1"),)
    assert calls == 1

    # Advance into stale window: returns v1 immediately while kicking off background refresh to v2.
    now[0] = 1020.0
    stale_res, fb2 = await cached_discover_models(
        "claude", probe, probe, fresh_ttl=10.0, stale_ttl=100.0, now_fn=lambda: now[0]
    )
    assert not fb2 and stale_res == (HarnessModel("v1", "Model V1"),)
    await asyncio.wait_for(refreshed.wait(), 2.0)
    await asyncio.sleep(0)

    # Subsequent call sees refreshed v2 from cache with no third probe.
    fresh_res, fb3 = await cached_discover_models(
        "claude", probe, probe, fresh_ttl=10.0, stale_ttl=100.0, now_fn=lambda: now[0]
    )
    assert not fb3 and fresh_res == (HarnessModel("v2", "Model V2"),)
    assert calls == 2


async def test_single_flight_deduplicates_concurrent_probes_and_never_caches_fallback(tmp_path: Path):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_probe(_ws: Path) -> tuple[HarnessModel, ...]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return (HarnessModel("claude-opus-4-6", "Claude Opus 4.6"),)

    backend = _backend("claude", slow_probe)
    t1 = asyncio.create_task(backend.discover_models(tmp_path))
    t2 = asyncio.create_task(backend.discover_models(tmp_path))
    await asyncio.wait_for(started.wait(), 2.0)
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == r2 and calls == 1

    # Fallback probe results are never cached.
    clear_harness_catalog_cache()
    fail_calls = 0

    async def failing_probe(_ws: Path) -> tuple[HarnessModel, ...]:
        nonlocal fail_calls
        fail_calls += 1
        raise RuntimeError("cli unavailable")

    bad = _backend("codex", failing_probe)
    m1, fb1 = await bad.discover_models(tmp_path)
    m2, fb2 = await bad.discover_models(tmp_path)
    assert fb1 and fb2 and m1 == m2 == (HarnessModel("static", "Static Fallback"),)
    assert fail_calls == 2
    assert read_cached_models("codex") is None


async def test_fingerprint_invalidates_cache_when_provider_env_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls = 0

    async def probe(_ws: Path) -> tuple[HarnessModel, ...]:
        nonlocal calls
        calls += 1
        return (HarnessModel(f"model-{calls}", f"Model {calls}"),)

    backend = _backend("claude-code", probe)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api-a.example")
    first, _ = await backend.discover_models(tmp_path)
    assert first == (HarnessModel("model-1", "Model 1"),)

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api-b.example")
    assert read_cached_models("claude-code") is None
    second, _ = await backend.discover_models(tmp_path)
    assert second == (HarnessModel("model-2", "Model 2"),)
    assert calls == 2


async def test_corrupt_or_malformed_disk_cache_is_rejected_and_pytest_default_is_hermetic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import json
    import time

    from zettcode.sdk.harness_cache import CACHE_SCHEMA_VERSION, harness_fingerprint

    cache_file = tmp_path / "harness-catalogs.json"
    # Malformed model id (contains colon / whitespace) must be rejected on load.
    cache_file.write_text(
        json.dumps(
            {
                "version": CACHE_SCHEMA_VERSION,
                "harnesses": {
                    "claude-code": {
                        "fetched_at": time.time(),
                        "fingerprint": harness_fingerprint("claude-code"),
                        "models": [{"id": "bad:model id", "label": "Bad"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    clear_harness_catalog_cache()
    assert read_cached_models("claude-code") is None

    # Without HARNESS_CATALOG_CACHE_VARIABLE during pytest, memory & disk caching stay disabled.
    monkeypatch.delenv(HARNESS_CATALOG_CACHE_VARIABLE, raising=False)
    calls = 0

    async def probe(_ws: Path) -> tuple[HarnessModel, ...]:
        nonlocal calls
        calls += 1
        return (HarnessModel(f"m-{calls}", f"M {calls}"),)

    backend = _backend("codex", probe)
    m1, _ = await backend.discover_models(tmp_path)
    m2, _ = await backend.discover_models(tmp_path)
    assert m1 != m2 and calls == 2
    assert read_cached_models("codex") is None


async def test_discover_catalog_caches_models_and_input_catalog_for_claude_code(tmp_path: Path):
    from zettcode.harness import HarnessCatalog, HarnessCommand, HarnessInputCatalog

    calls = 0

    async def probe_catalog(_ws: Path) -> HarnessCatalog:
        nonlocal calls
        calls += 1
        return HarnessCatalog(
            models=(HarnessModel("claude-sonnet-4-6", "Claude Sonnet 4.6"),),
            input=HarnessInputCatalog(commands=(HarnessCommand("/review", "Review code"),)),
        )

    descriptor = HarnessDescriptor(
        id="claude-code",
        title="Claude Code",
        capabilities=Capabilities(resume=True, select_model=True),
        models=(HarnessModel("static", "Static"),),
    )
    backend = ExternalBackend(
        descriptor=descriptor,
        factory=lambda: (_ for _ in ()).throw(AssertionError("factory must not be called")),
        catalog_discovery=probe_catalog,
    )
    models1, fb1, inp1 = await backend.discover_catalog(tmp_path)
    assert not fb1 and models1 == (HarnessModel("claude-sonnet-4-6", "Claude Sonnet 4.6"),)
    assert [c.name for c in inp1.commands] == ["/review"]
    assert calls == 1

    # Fresh L1 hit returns immediately without re-probing.
    models2, fb2, inp2 = await backend.discover_catalog(tmp_path)
    assert not fb2 and models2 == models1 and inp2 == inp1
    assert calls == 1

    # After restart (memory cleared), returns cached models immediately from disk (SWR) without blocking!
    clear_harness_catalog_cache()
    assert read_cached_models("claude-code") == models1
    models3, fb3, _ = await backend.discover_catalog(tmp_path)
    assert not fb3 and models3 == models1
    for _ in range(100):
        if calls == 2:
            break
        await asyncio.sleep(0.01)
    assert calls == 2  # background SWR refresh ran once to repopulate workspace input catalog


async def test_discover_catalog_await_input_joins_inflight_swr_refresh_without_second_probe(tmp_path: Path):
    from zettcode.harness import HarnessCatalog, HarnessCommand, HarnessInputCatalog
    from zettcode.sdk.harness_cache import has_fresh_input_cache

    calls = 0
    release = asyncio.Event()
    current_cmd = ["/old-cmd"]

    async def probe_catalog(_ws: Path) -> HarnessCatalog:
        nonlocal calls
        calls += 1
        if calls == 2:
            await release.wait()
        return HarnessCatalog(
            models=(HarnessModel("claude-sonnet-4-6", "Claude Sonnet 4.6"),),
            input=HarnessInputCatalog(commands=(HarnessCommand(current_cmd[0], "Cmd"),)),
        )

    descriptor = HarnessDescriptor(
        id="claude-code",
        title="Claude Code",
        capabilities=Capabilities(resume=True, select_model=True),
        models=(HarnessModel("static", "Static"),),
    )
    backend = ExternalBackend(
        descriptor=descriptor,
        factory=lambda: (_ for _ in ()).throw(AssertionError("factory must not be called")),
        catalog_discovery=probe_catalog,
    )
    await backend.discover_catalog(tmp_path)
    assert calls == 1
    assert has_fresh_input_cache("claude-code", probe_catalog, tmp_path) is True

    # Simulate new ZettCode process after user added /new-cmd to workspace.
    clear_harness_catalog_cache()
    current_cmd[0] = "/new-cmd"
    assert has_fresh_input_cache("claude-code", probe_catalog, tmp_path) is False

    # SWR fast-return serves disk snapshot immediately while starting background refresh.
    _, fb_swr, swr_inp = await backend.discover_catalog(tmp_path)
    assert not fb_swr
    assert [c.name for c in swr_inp.commands] == ["/old-cmd"]
    assert has_fresh_input_cache("claude-code", probe_catalog, tmp_path) is False

    # Explicit await_input=True joins the already-running single-flight refresh (no 3rd probe) and returns /new-cmd!
    waiter = asyncio.create_task(backend.discover_catalog(tmp_path, await_input=True))
    await asyncio.sleep(0)
    release.set()
    _, fb_live, live_inp = await asyncio.wait_for(waiter, 2.0)
    assert not fb_live
    assert [c.name for c in live_inp.commands] == ["/new-cmd"]
    assert calls == 2
    assert has_fresh_input_cache("claude-code", probe_catalog, tmp_path) is True
