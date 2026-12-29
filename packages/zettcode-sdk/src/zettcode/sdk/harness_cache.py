"""Two-tier (in-memory + disk) stale-while-revalidate cache for external harness model catalogs.

Probing external harnesses such as Claude Code spawns a full vendor CLI subprocess + handshake
(often 2-6 seconds). Caching the discovered model catalog keyed by a lightweight fingerprint of
the adapter package, CLI binary stat, and relevant provider env vars makes ``/model``, startup
drafts, secondary workbench sessions, Gateway, and CLI instant while refreshing stale entries
in the background.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from zettcode.filelock import SingletonLock
from zettcode.harness import HarnessCommand, HarnessInputCatalog, HarnessMention, HarnessModel
from zettcode.paths import HARNESS_CATALOG_CACHE_VARIABLE, harness_catalog_cache_path

_LOG = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1
#: Entries younger than this return immediately with no background refresh.
FRESH_TTL_SECONDS = 300.0
#: Entries younger than this (but older than FRESH_TTL_SECONDS) return immediately and refresh in background.
STALE_TTL_SECONDS = 86_400.0
#: Hard cap on disk cache file size so corrupted/giant files are ignored safely.
_MAX_CACHE_BYTES = 1024 * 1024
#: Short in-process TTL for slow fingerprint ingredients (package metadata + CLI binary stat).
_PROBE_META_TTL_SECONDS = 5.0

_CLAUDE_ENV_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)
_CODEX_ENV_KEYS = ("CODEX_HOME", "OPENAI_BASE_URL")
_AGY_ENV_KEYS = ("AGY_BIN", "AGY_HOME")

_HARNESS_DISTS = {
    "claude-code": "zettcode-harness-claude",
    "claude": "zettcode-harness-claude",
    "codex": "zettcode-harness-codex",
    "agy": "zettcode-harness-agy",
}
_HARNESS_BINS = {
    "claude-code": "claude",
    "claude": "claude",
    "codex": "codex",
    "agy": "agy",
}


@dataclass(frozen=True, slots=True)
class _ModelCacheEntry:
    models: tuple[HarnessModel, ...]
    fetched_at: float
    fingerprint: str
    input_catalog: HarnessInputCatalog | None = None


# Monotonic weak-referenced token table so GC'd probe closures can never collide via recycled id().
_CALLABLE_TOKENS: WeakKeyDictionary[object, int] = WeakKeyDictionary()
_NEXT_CALLABLE_TOKEN = 1

# L1 in-memory cache keyed by (harness_id, callable_token, fingerprint).
_MEMORY_CACHE: dict[tuple[str, int, str], _ModelCacheEntry] = {}
# Single-flight in-flight model probe tasks keyed by (loop_id, harness_id, callable_token, fingerprint).
_INFLIGHT: dict[tuple[int, str, int, str], asyncio.Task[tuple[tuple[HarnessModel, ...], bool]]] = {}
# Single-flight in-flight full catalog probe tasks keyed by (loop_id, harness_id, callable_token, ws_key, fp).
_INFLIGHT_CATALOG: dict[
    tuple[int, str, int, str, str],
    asyncio.Task[tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]],
] = {}
# Per-workspace cached input catalogs keyed by (harness_id, callable_token, workspace_key, fp).
_INPUT_CACHE: dict[tuple[str, int, str, str], tuple[float, HarnessInputCatalog]] = {}
# Keep references to background SWR refresh tasks so they are not garbage-collected mid-flight.
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
# Last disk cache mtime_ns/size + parsed payload to avoid re-reading JSON on every lookup.
_DISK_SNAPSHOT: tuple[Path, int, int, dict[str, _ModelCacheEntry]] | None = None
# Short-TTL cache for slow fingerprint ingredients (dist version + CLI binary path/stat).
_META_FP_CACHE: dict[str, tuple[float, str]] = {}


def _callable_token(probe_key: object) -> int | None:
    """Return a monotonic, non-reusable token for ``probe_key`` (or ``None`` if not weakrefable)."""
    global _NEXT_CALLABLE_TOKEN
    if isinstance(probe_key, int):
        return probe_key
    try:
        existing = _CALLABLE_TOKENS.get(probe_key)
    except TypeError:
        return None
    if existing is not None:
        return existing
    token = _NEXT_CALLABLE_TOKEN
    _NEXT_CALLABLE_TOKEN += 1
    try:
        _CALLABLE_TOKENS[probe_key] = token
    except TypeError:
        return None
    return token


def _caching_enabled() -> bool:
    """Disable L1/L2 caching under pytest unless the test opts in via ``ZETTCODE_HARNESS_CATALOG_CACHE``."""
    return not (os.getenv("PYTEST_CURRENT_TEST") and not os.getenv(HARNESS_CATALOG_CACHE_VARIABLE))


def clear_harness_catalog_cache() -> None:
    """Clear in-memory cache entries, metadata cache, and cached disk snapshot (primarily for tests)."""
    global _DISK_SNAPSHOT
    _MEMORY_CACHE.clear()
    _INPUT_CACHE.clear()
    _META_FP_CACHE.clear()
    _DISK_SNAPSHOT = None


def _disk_cache_path() -> Path | None:
    """Return the disk cache path, or ``None`` during pytest unless explicitly overridden."""
    if not _caching_enabled():
        return None
    return harness_catalog_cache_path()


def _stat_token(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        st = path.stat()
    except OSError:
        return str(path)
    return f"{path}:{st.st_size}:{st.st_mtime_ns}"


def _slow_meta_token(harness_id: str) -> str:
    """Return cached ``dist_version`` + ``shutil.which`` stat token (refreshed every few seconds)."""
    now = time.monotonic()
    cached = _META_FP_CACHE.get(harness_id)
    if cached is not None and (now - cached[0]) < _PROBE_META_TTL_SECONDS:
        return cached[1]
    dist_name = _HARNESS_DISTS.get(harness_id, f"zettcode-harness-{harness_id}")
    try:
        ver = dist_version(dist_name)
    except PackageNotFoundError:
        ver = ""
    bin_name = _HARNESS_BINS.get(harness_id)
    bin_tok = ""
    if bin_name:
        resolved = shutil.which(bin_name)
        bin_tok = _stat_token(Path(resolved) if resolved else None)
    token = f"{ver}\x00{bin_tok}"
    _META_FP_CACHE[harness_id] = (now, token)
    return token


def harness_fingerprint(harness_id: str) -> str:
    """Compute a fast, deterministic fingerprint for ``harness_id`` without importing vendor SDKs."""
    hasher = hashlib.sha256()
    hasher.update(harness_id.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(_slow_meta_token(harness_id).encode("utf-8"))
    hasher.update(b"\x00")

    if harness_id in ("claude-code", "claude"):
        for key in _CLAUDE_ENV_KEYS:
            val = os.getenv(key)
            if val is not None:
                hasher.update(f"{key}={val}\x00".encode())
    elif harness_id == "codex":
        for key in _CODEX_ENV_KEYS:
            val = os.getenv(key)
            if val is not None:
                hasher.update(f"{key}={val}\x00".encode())
        codex_home = Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
        hasher.update(_stat_token(codex_home / "config.toml").encode("utf-8"))
    elif harness_id == "agy":
        for key in _AGY_ENV_KEYS:
            val = os.getenv(key)
            if val is not None:
                hasher.update(f"{key}={val}\x00".encode())

    return hasher.hexdigest()[:32]


def _is_valid_model_id(mid: str) -> bool:
    return bool(mid) and not any(ch.isspace() or ch == ":" for ch in mid)


def _valid_cached_models(models: tuple[HarnessModel, ...]) -> bool:
    if not models:
        return False
    seen: set[str] = set()
    for model in models:
        if not _is_valid_model_id(model.id) or not model.label.strip():
            return False
        if model.id in seen:
            return False
        seen.add(model.id)
    return True


def _parse_models(raw: object) -> tuple[HarnessModel, ...] | None:
    if not isinstance(raw, list) or not raw:
        return None
    models: list[HarnessModel] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            return None
        mid = item.get("id")
        label = item.get("label")
        if not isinstance(mid, str) or not _is_valid_model_id(mid):
            return None
        if not isinstance(label, str) or not label.strip():
            return None
        if mid in seen:
            return None
        seen.add(mid)
        models.append(HarnessModel(id=mid, label=label))
    return tuple(models)


def _read_disk_entries(*, bypass_snapshot: bool = False) -> dict[str, _ModelCacheEntry]:
    global _DISK_SNAPSHOT
    path = _disk_cache_path()
    if path is None:
        return {}
    try:
        st = path.stat()
    except OSError:
        return {}
    if st.st_size > _MAX_CACHE_BYTES:
        return {}
    if not bypass_snapshot and _DISK_SNAPSHOT is not None and _DISK_SNAPSHOT[:3] == (path, st.st_mtime_ns, st.st_size):
        return _DISK_SNAPSHOT[3]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != CACHE_SCHEMA_VERSION:
        return {}
    raw_harnesses = payload.get("harnesses")
    if not isinstance(raw_harnesses, dict):
        return {}
    entries: dict[str, _ModelCacheEntry] = {}
    for hid, raw_entry in raw_harnesses.items():
        if not isinstance(hid, str) or not isinstance(raw_entry, dict):
            continue
        fetched_at = raw_entry.get("fetched_at")
        fp = raw_entry.get("fingerprint")
        models = _parse_models(raw_entry.get("models"))
        if (
            isinstance(fetched_at, (int, float))
            and not isinstance(fetched_at, bool)
            and isinstance(fp, str)
            and models is not None
        ):
            entries[hid] = _ModelCacheEntry(models=models, fetched_at=float(fetched_at), fingerprint=fp)
    _DISK_SNAPSHOT = (path, st.st_mtime_ns, st.st_size, entries)
    return entries


def _write_disk_entry(harness_id: str, entry: _ModelCacheEntry) -> None:
    global _DISK_SNAPSHOT
    path = _disk_cache_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = SingletonLock(path.with_name(f".{path.name}.lock"))
        acquired = lock.acquire(wait=1.0)
        try:
            existing = dict(_read_disk_entries(bypass_snapshot=True))
            existing[harness_id] = entry
            serialized = {
                "version": CACHE_SCHEMA_VERSION,
                "harnesses": {
                    hid: {
                        "fetched_at": item.fetched_at,
                        "fingerprint": item.fingerprint,
                        "models": [{"id": m.id, "label": m.label} for m in item.models],
                    }
                    for hid, item in existing.items()
                },
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".harness-catalogs-", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(serialized, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                if os.name == "posix":
                    os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            st = path.stat()
            _DISK_SNAPSHOT = (path, st.st_mtime_ns, st.st_size, existing)
        finally:
            if acquired:
                lock.release()
    except OSError:
        _LOG.debug("Could not persist harness catalog cache for %s", harness_id)


def read_cached_models(
    harness_id: str,
    *,
    now: float | None = None,
    stale_ttl: float = STALE_TTL_SECONDS,
) -> tuple[HarnessModel, ...] | None:
    """Synchronously return cached models for ``harness_id`` if valid within ``stale_ttl``, else ``None``.

    Safe to call during startup: performs at most one stat + small JSON read and never imports vendor SDKs.
    """
    if not _caching_enabled():
        return None
    current = time.time() if now is None else now
    fp = harness_fingerprint(harness_id)
    for (hid, _cid, entry_fp), entry in _MEMORY_CACHE.items():
        if hid == harness_id and entry_fp == fp and (current - entry.fetched_at) <= stale_ttl:
            return entry.models
    disk = _read_disk_entries().get(harness_id)
    if disk is not None and disk.fingerprint == fp and (current - disk.fetched_at) <= stale_ttl:
        return disk.models
    return None


def store_cached_models(
    harness_id: str,
    probe_key: object,
    models: tuple[HarnessModel, ...],
    *,
    fingerprint: str | None = None,
    now: float | None = None,
) -> None:
    """Persist validated, non-fallback models into L1 memory and L2 disk caches."""
    if not _caching_enabled() or not _valid_cached_models(models):
        return
    token = _callable_token(probe_key)
    fp = harness_fingerprint(harness_id) if fingerprint is None else fingerprint
    entry = _ModelCacheEntry(models=models, fetched_at=time.time() if now is None else now, fingerprint=fp)
    if token is not None:
        _MEMORY_CACHE[(harness_id, token, fp)] = entry
    _write_disk_entry(harness_id, entry)


def _lookup_entry(harness_id: str, token: int | None, fp: str) -> _ModelCacheEntry | None:
    if token is not None:
        key = (harness_id, token, fp)
        entry = _MEMORY_CACHE.get(key)
        if entry is not None:
            return entry
    disk = _read_disk_entries().get(harness_id)
    if disk is not None and disk.fingerprint == fp:
        if token is not None:
            _MEMORY_CACHE[(harness_id, token, fp)] = disk
        return disk
    return None


async def cached_discover_models(
    harness_id: str,
    probe_key: object,
    probe: Callable[[], Awaitable[tuple[tuple[HarnessModel, ...], bool]]],
    *,
    force_refresh: bool = False,
    fresh_ttl: float = FRESH_TTL_SECONDS,
    stale_ttl: float = STALE_TTL_SECONDS,
    now_fn: Callable[[], float] = time.time,
) -> tuple[tuple[HarnessModel, ...], bool]:
    """Run ``probe`` through L1/L2 cache with single-flight deduplication and stale-while-revalidate."""
    if not _caching_enabled():
        return await probe()
    token = _callable_token(probe_key)
    fp = harness_fingerprint(harness_id)
    loop = asyncio.get_running_loop()
    flight_key = (id(loop), harness_id, -1 if token is None else token, fp)

    async def _run_probe() -> tuple[tuple[HarnessModel, ...], bool]:
        models, fallback = await probe()
        if models and not fallback:
            store_cached_models(harness_id, probe_key, models, fingerprint=fp, now=now_fn())
        return models, fallback

    def _start_single_flight() -> asyncio.Task[tuple[tuple[HarnessModel, ...], bool]]:
        existing = _INFLIGHT.get(flight_key)
        if existing is not None and not existing.done() and existing.get_loop() is loop:
            return existing
        task = asyncio.create_task(_run_probe())
        _INFLIGHT[flight_key] = task

        def _cleanup(done_task: asyncio.Task[tuple[tuple[HarnessModel, ...], bool]]) -> None:
            if _INFLIGHT.get(flight_key) is done_task:
                _INFLIGHT.pop(flight_key, None)
            _BACKGROUND_TASKS.discard(done_task)
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:  # noqa: BLE001
                    pass

        task.add_done_callback(_cleanup)
        return task

    if not force_refresh:
        entry = _lookup_entry(harness_id, token, fp)
        if entry is not None:
            age = now_fn() - entry.fetched_at
            if age <= fresh_ttl:
                return entry.models, False
            if age <= stale_ttl:
                bg = _start_single_flight()
                _BACKGROUND_TASKS.add(bg)
                return entry.models, False

    return await asyncio.shield(_start_single_flight())


def _parse_input_catalog(raw: object) -> HarnessInputCatalog | None:
    if not isinstance(raw, dict):
        return None
    commands: list[HarnessCommand] = []
    for item in raw.get("commands") or ():
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].startswith("/"):
            commands.append(
                HarnessCommand(
                    name=item["name"],
                    description=str(item.get("description", "")),
                    hint=str(item.get("hint", "")),
                )
            )
    mentions: list[HarnessMention] = []
    for item in raw.get("mentions") or ():
        if isinstance(item, dict) and isinstance(item.get("token"), str) and item["token"]:
            mentions.append(
                HarnessMention(
                    token=item["token"],
                    description=str(item.get("description", "")),
                    kind=str(item.get("kind", "file")),
                )
            )
    return HarnessInputCatalog(commands=tuple(commands), mentions=tuple(mentions))


async def cached_discover_catalog(
    harness_id: str,
    probe_key: object,
    workspace: Path,
    static_input: HarnessInputCatalog,
    probe: Callable[[], Awaitable[tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]]],
    *,
    force_refresh: bool = False,
    fresh_ttl: float = FRESH_TTL_SECONDS,
    stale_ttl: float = STALE_TTL_SECONDS,
    now_fn: Callable[[], float] = time.time,
) -> tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]:
    """Run full catalog ``probe`` through L1/L2 cache with single-flight deduplication and SWR."""
    if not _caching_enabled():
        return await probe()
    token = _callable_token(probe_key)
    fp = harness_fingerprint(harness_id)
    try:
        ws_key = str(workspace.resolve())
    except OSError:
        ws_key = str(workspace)
    cat_key = (harness_id, -1 if token is None else token, ws_key, fp)
    loop = asyncio.get_running_loop()
    flight_key = (id(loop), *cat_key)

    async def _run_probe() -> tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]:
        models, fallback, input_catalog = await probe()
        now = now_fn()
        if models and not fallback:
            store_cached_models(harness_id, probe_key, models, fingerprint=fp, now=now)
            if token is not None:
                _INPUT_CACHE[cat_key] = (now, input_catalog)
        return models, fallback, input_catalog

    def _start_single_flight() -> asyncio.Task[tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]]:
        existing = _INFLIGHT_CATALOG.get(flight_key)
        if existing is not None and not existing.done() and existing.get_loop() is loop:
            return existing
        task = asyncio.create_task(_run_probe())
        _INFLIGHT_CATALOG[flight_key] = task

        def _cleanup(done_task: asyncio.Task[tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]]) -> None:
            if _INFLIGHT_CATALOG.get(flight_key) is done_task:
                _INFLIGHT_CATALOG.pop(flight_key, None)
            _BACKGROUND_TASKS.discard(done_task)
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:  # noqa: BLE001
                    pass

        task.add_done_callback(_cleanup)
        return task

    if not force_refresh:
        entry = _lookup_entry(harness_id, token, fp)
        if entry is not None:
            age = now_fn() - entry.fetched_at
            cached_input = _INPUT_CACHE.get(cat_key) if token is not None else None
            resolved_input = cached_input[1] if cached_input is not None else static_input
            if age <= fresh_ttl and cached_input is not None:
                return entry.models, False, resolved_input
            if age <= stale_ttl:
                # Return cached models immediately (0ms wait) and refresh full catalog in background.
                bg = _start_single_flight()
                _BACKGROUND_TASKS.add(bg)
                return entry.models, False, resolved_input

    return await asyncio.shield(_start_single_flight())
