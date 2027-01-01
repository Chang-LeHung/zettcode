"""Two-tier (in-memory + disk) stale-while-revalidate cache for external harness catalogs.

Probing external harnesses such as Claude Code, Codex, or AGY spawns a vendor CLI subprocess +
handshake (often 2-6 seconds). This module caches discovered models (including per-model effort
options), global slash commands, and workspace-scoped commands/mentions under
``~/.zettcode/cache/harness-catalogs.json``, keyed by a lightweight fingerprint of the adapter
distribution, CLI binary stat, and provider environment variables, with single-flight probe
deduplication and background stale-while-revalidate (SWR) refresh.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import Any
from unicodedata import category
from weakref import WeakKeyDictionary

from zettcode.filelock import SingletonLock
from zettcode.harness import (
    EffortOption,
    EffortOptions,
    HarnessCatalog,
    HarnessCommand,
    HarnessInputCatalog,
    HarnessMention,
    HarnessModel,
)
from zettcode.paths import HARNESS_CATALOG_CACHE_VARIABLE
from zettcode.version import __version__

_LOG = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1
#: Entries younger than this return immediately with no background refresh.
FRESH_TTL_SECONDS = 300.0
#: Entries younger than this (but older than FRESH_TTL_SECONDS) return immediately and refresh in background.
STALE_TTL_SECONDS = 86_400.0
#: Default freshness window for ``read_cached_catalog``.
CACHE_TTL_SECONDS = 900.0
#: Maximum per-harness workspace command/mention snapshots retained on disk (LRU).
MAX_CACHED_WORKSPACES = 16
#: Legacy/alias env override alongside ``ZETTCODE_HARNESS_CATALOG_CACHE``.
CACHE_ENV_VAR = "ZETTCODE_HARNESS_CACHE"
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


_LOCK = threading.Lock()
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
# Last disk cache mtime_ns/size + parsed model entries to avoid re-reading JSON on every lookup.
_DISK_SNAPSHOT: tuple[Path, int, int, dict[str, _ModelCacheEntry]] | None = None
# Last raw JSON payload mirror ``(cache_file_path_str, (mtime_ns, size), parsed_payload)`` for <0.05ms catalog reads.
_RAW_PAYLOAD_CACHE: tuple[str, tuple[int, int], dict[str, Any]] | None = None
# Short-TTL cache for slow fingerprint ingredients (dist version + CLI binary path/stat).
_META_FP_CACHE: dict[str, tuple[float, str]] = {}


def harness_catalog_cache_path(override: Path | None = None) -> Path:
    """Return the active disk cache path, honoring explicit overrides, env vars, and ``$HOME``."""
    if override is not None:
        return override.expanduser()
    env_primary = os.getenv(HARNESS_CATALOG_CACHE_VARIABLE)
    if env_primary:
        return Path(env_primary).expanduser()
    env_legacy = os.getenv(CACHE_ENV_VAR)
    if env_legacy:
        return Path(env_legacy).expanduser()
    return Path.home() / ".zettcode" / "cache" / "harness-catalogs.json"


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


def _caching_enabled(*, cache_path: Path | None = None) -> bool:
    """Disable L1/L2 caching under pytest unless the test opts in via env var or explicit ``cache_path``."""
    if cache_path is not None or os.getenv(HARNESS_CATALOG_CACHE_VARIABLE) or os.getenv(CACHE_ENV_VAR):
        return True
    return not bool(os.getenv("PYTEST_CURRENT_TEST"))


def clear_harness_catalog_cache() -> None:
    """Clear in-memory cache entries, metadata cache, and cached disk snapshots (primarily for tests)."""
    global _DISK_SNAPSHOT, _RAW_PAYLOAD_CACHE
    with _LOCK:
        _MEMORY_CACHE.clear()
        _INPUT_CACHE.clear()
        _META_FP_CACHE.clear()
        _DISK_SNAPSHOT = None
        _RAW_PAYLOAD_CACHE = None


def clear_memory_cache() -> None:
    """Alias for :func:`clear_harness_catalog_cache`."""
    clear_harness_catalog_cache()


def _disk_cache_path(override: Path | None = None) -> Path | None:
    """Return the disk cache path, or ``None`` during pytest unless explicitly opted in."""
    if not _caching_enabled(cache_path=override):
        return None
    return harness_catalog_cache_path(override)


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > _MAX_CACHE_BYTES:
        return None
    return (st.st_mtime_ns, st.st_size)


def _stat_token(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        st = path.stat()
    except OSError:
        return str(path)
    return f"{path}:{st.st_size}:{st.st_mtime_ns}"


def _detect_binary_stamp(harness_id: str, explicit_binary: Path | None = None) -> tuple[str, int, int] | None:
    """Locate the vendor CLI binary on PATH (or ``~/.local/bin``) and return ``(path, mtime_ns, size)``."""
    candidates: list[Path] = []
    if explicit_binary is not None:
        candidates.append(explicit_binary)
    else:
        bin_name = _HARNESS_BINS.get(harness_id, harness_id)
        found = shutil.which(bin_name)
        if found:
            candidates.append(Path(found))
        else:
            local_bin = Path.home() / ".local" / "bin" / bin_name
            if local_bin.is_file():
                candidates.append(local_bin)
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            st = resolved.stat()
        except OSError:
            continue
        return (str(resolved), st.st_mtime_ns, st.st_size)
    return None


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


def _has_control(text: str) -> bool:
    return any(category(ch).startswith("C") for ch in text)


def _is_valid_model_id(mid: str) -> bool:
    return bool(mid) and not any(ch.isspace() or ch == ":" or category(ch).startswith("C") for ch in mid)


def _valid_effort_option(opt: object) -> bool:
    return (
        isinstance(opt, EffortOption)
        and isinstance(opt.id, str)
        and 0 < len(opt.id) <= 64
        and not any(ch.isspace() or category(ch).startswith("C") for ch in opt.id)
        and isinstance(opt.description, str)
        and len(opt.description) <= 500
        and not _has_control(opt.description)
    )


def _valid_cached_models(models: tuple[HarnessModel, ...]) -> bool:
    if not models:
        return False
    seen: set[str] = set()
    for model in models:
        if not _is_valid_model_id(model.id) or not model.label.strip() or _has_control(model.label):
            return False
        if model.id in seen:
            return False
        seen.add(model.id)
    return True


def _deserialize_model(raw: object) -> HarnessModel | None:
    if not isinstance(raw, dict):
        return None
    mid = raw.get("id")
    label = raw.get("label")
    if (
        not isinstance(mid, str)
        or not _is_valid_model_id(mid)
        or not isinstance(label, str)
        or not label.strip()
        or _has_control(label)
    ):
        return None
    raw_efforts = raw.get("efforts", ())
    efforts: list[EffortOption] = []
    seen_efforts: set[str] = set()
    if isinstance(raw_efforts, list):
        for item in raw_efforts:
            if not isinstance(item, dict):
                continue
            eid = item.get("id")
            desc = item.get("description", "")
            opt = EffortOption(eid, desc) if isinstance(eid, str) and isinstance(desc, str) else None
            if opt is not None and _valid_effort_option(opt) and opt.id not in seen_efforts:
                seen_efforts.add(opt.id)
                efforts.append(opt)
    default_eff = raw.get("default_effort")
    if default_eff is not None and (not isinstance(default_eff, str) or default_eff not in seen_efforts):
        default_eff = None
    raw_supports = raw.get("supports_effort")
    supports_eff = raw_supports if type(raw_supports) is bool else None
    if supports_eff is False:
        efforts = []
        default_eff = None
    return HarnessModel(mid, label, tuple(efforts), default_eff, supports_eff)


def _parse_models(raw: object) -> tuple[HarnessModel, ...] | None:
    if not isinstance(raw, list) or not raw:
        return None
    models: list[HarnessModel] = []
    seen: set[str] = set()
    for item in raw:
        parsed = _deserialize_model(item)
        if parsed is None or parsed.id in seen:
            return None
        seen.add(parsed.id)
        models.append(parsed)
    return tuple(models)


def _serialize_model(model: HarnessModel) -> dict[str, Any]:
    out: dict[str, Any] = {"id": model.id, "label": model.label}
    if model.efforts:
        out["efforts"] = [{"id": opt.id, "description": opt.description} for opt in model.efforts]
    if model.default_effort is not None:
        out["default_effort"] = model.default_effort
    if model.supports_effort is not None:
        out["supports_effort"] = model.supports_effort
    return out


def _deserialize_commands(raw: object) -> tuple[HarnessCommand, ...]:
    if not isinstance(raw, list):
        return ()
    from .harnesses import sanitize_commands

    candidates: list[HarnessCommand] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        desc = item.get("description", "")
        hint = item.get("hint", "")
        if isinstance(name, str) and isinstance(desc, str) and isinstance(hint, str):
            candidates.append(HarnessCommand(name, desc, hint))
    return sanitize_commands(candidates)


def _serialize_commands(commands: tuple[HarnessCommand, ...]) -> list[dict[str, str]]:
    return [{"name": cmd.name, "description": cmd.description, "hint": cmd.hint} for cmd in commands]


def _deserialize_mentions(raw: object) -> tuple[HarnessMention, ...]:
    if not isinstance(raw, list):
        return ()
    from .harnesses import sanitize_mentions

    candidates: list[HarnessMention] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        token = item.get("token")
        desc = item.get("description", "")
        kind = item.get("kind", "file")
        if isinstance(token, str) and isinstance(desc, str) and isinstance(kind, str):
            candidates.append(HarnessMention(token, desc, kind))
    return sanitize_mentions(candidates)


def _serialize_mentions(mentions: tuple[HarnessMention, ...]) -> list[dict[str, str]]:
    return [{"token": m.token, "description": m.description, "kind": m.kind} for m in mentions]


def _workspace_key(workspace: Path | None) -> str | None:
    if workspace is None:
        return None
    try:
        return str(workspace.expanduser().resolve())
    except OSError:
        return str(workspace)


def _load_payload(target: Path, *, bypass_cache: bool = False) -> dict[str, Any]:
    global _RAW_PAYLOAD_CACHE
    target_key = str(target)
    stamp = _file_stamp(target)
    if stamp is None:
        return {}
    if not bypass_cache:
        with _LOCK:
            if (
                _RAW_PAYLOAD_CACHE is not None
                and _RAW_PAYLOAD_CACHE[0] == target_key
                and _RAW_PAYLOAD_CACHE[1] == stamp
            ):
                return _RAW_PAYLOAD_CACHE[2]
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}
    if not isinstance(parsed, dict) or parsed.get("version") != CACHE_SCHEMA_VERSION:
        return {}
    with _LOCK:
        _RAW_PAYLOAD_CACHE = (target_key, stamp, parsed)
    return parsed


def _atomic_write_payload(target: Path, payload: dict[str, Any]) -> None:
    global _DISK_SNAPSHOT, _RAW_PAYLOAD_CACHE
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".harness-catalogs-", suffix=".tmp", dir=str(target.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    stamp = _file_stamp(target)
    with _LOCK:
        _DISK_SNAPSHOT = None
        if stamp is not None:
            _RAW_PAYLOAD_CACHE = (str(target), stamp, payload)


def _read_disk_entries(*, bypass_snapshot: bool = False) -> dict[str, _ModelCacheEntry]:
    global _DISK_SNAPSHOT
    path = _disk_cache_path()
    if path is None:
        return {}
    stamp = _file_stamp(path)
    if stamp is None:
        return {}
    if not bypass_snapshot and _DISK_SNAPSHOT is not None and _DISK_SNAPSHOT[:3] == (path, stamp[0], stamp[1]):
        return _DISK_SNAPSHOT[3]
    payload = _load_payload(path, bypass_cache=bypass_snapshot)
    raw_harnesses = payload.get("harnesses")
    if not isinstance(raw_harnesses, dict):
        return {}
    entries: dict[str, _ModelCacheEntry] = {}
    for hid, raw_entry in raw_harnesses.items():
        if not isinstance(hid, str) or not isinstance(raw_entry, dict):
            continue
        fetched_at = raw_entry.get("fetched_at", raw_entry.get("updated_at"))
        fp = raw_entry.get("fingerprint")
        models = _parse_models(raw_entry.get("models"))
        if (
            isinstance(fetched_at, (int, float))
            and not isinstance(fetched_at, bool)
            and isinstance(fp, str)
            and models is not None
        ):
            entries[hid] = _ModelCacheEntry(models=models, fetched_at=float(fetched_at), fingerprint=fp)
    _DISK_SNAPSHOT = (path, stamp[0], stamp[1], entries)
    return entries


def _write_disk_entry(
    harness_id: str,
    entry: _ModelCacheEntry,
    *,
    workspace: Path | None = None,
    input_catalog: HarnessInputCatalog | None = None,
) -> None:
    path = _disk_cache_path()
    if path is None:
        return
    bin_stamp = _detect_binary_stamp(harness_id)
    ws_key = _workspace_key(workspace)
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock = SingletonLock(path.with_name(f".{path.name}.lock"))
        acquired = lock.acquire(wait=1.0)
        try:
            existing = _load_payload(path, bypass_cache=True)
            raw_harnesses = existing.get("harnesses")
            harnesses: dict[str, Any] = dict(raw_harnesses) if isinstance(raw_harnesses, dict) else {}
            prev_entry = harnesses.get(harness_id)
            prev_workspaces = prev_entry.get("workspaces") if isinstance(prev_entry, dict) else None
            workspaces: dict[str, Any] = dict(prev_workspaces) if isinstance(prev_workspaces, dict) else {}
            prev_commands = (
                prev_entry.get("commands")
                if isinstance(prev_entry, dict) and isinstance(prev_entry.get("commands"), list)
                else []
            )
            if input_catalog is not None:
                if ws_key is not None:
                    workspaces.pop(ws_key, None)
                    workspaces[ws_key] = {
                        "updated_at": entry.fetched_at,
                        "commands": _serialize_commands(input_catalog.commands),
                        "mentions": _serialize_mentions(input_catalog.mentions),
                    }
                    while len(workspaces) > MAX_CACHED_WORKSPACES:
                        oldest_key = next(iter(workspaces))
                        del workspaces[oldest_key]
                    top_commands = prev_commands
                else:
                    top_commands = _serialize_commands(input_catalog.commands)
            else:
                top_commands = prev_commands

            harnesses[harness_id] = {
                "adapter_version": __version__,
                "fetched_at": entry.fetched_at,
                "updated_at": entry.fetched_at,
                "fingerprint": entry.fingerprint,
                "binary": list(bin_stamp) if bin_stamp is not None else None,
                "models": [_serialize_model(m) for m in entry.models],
                "commands": top_commands,
                "workspaces": workspaces,
            }
            serialized = {
                "version": CACHE_SCHEMA_VERSION,
                "harnesses": harnesses,
            }
            _atomic_write_payload(path, serialized)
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
    for (hid, _cid, entry_fp), entry in list(_MEMORY_CACHE.items()):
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
    workspace: Path | None = None,
    input_catalog: HarnessInputCatalog | None = None,
) -> None:
    """Persist validated, non-fallback models (and optional workspace input catalog) into L1 and L2 caches."""
    if not _caching_enabled() or not _valid_cached_models(models):
        return
    token = _callable_token(probe_key)
    fp = harness_fingerprint(harness_id) if fingerprint is None else fingerprint
    entry = _ModelCacheEntry(models=models, fetched_at=time.time() if now is None else now, fingerprint=fp)
    if token is not None:
        _MEMORY_CACHE[(harness_id, token, fp)] = entry
    _write_disk_entry(harness_id, entry, workspace=workspace, input_catalog=input_catalog)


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


def has_fresh_input_cache(
    harness_id: str,
    probe_key: object,
    workspace: Path,
    *,
    fresh_ttl: float = FRESH_TTL_SECONDS,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    """Return True when live workspace input commands for ``(harness_id, workspace)`` are fresh in L1."""
    if not _caching_enabled():
        return True
    token = _callable_token(probe_key)
    if token is None:
        return False
    fp = harness_fingerprint(harness_id)
    try:
        ws_key = str(workspace.resolve())
    except OSError:
        ws_key = str(workspace)
    cached_input = _INPUT_CACHE.get((harness_id, token, ws_key, fp))
    if cached_input is None:
        return False
    return 0.0 <= (now_fn() - cached_input[0]) <= fresh_ttl


async def cached_discover_catalog(
    harness_id: str,
    probe_key: object,
    workspace: Path,
    static_input: HarnessInputCatalog,
    probe: Callable[[], Awaitable[tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]]],
    *,
    force_refresh: bool = False,
    await_input: bool = False,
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
            store_cached_models(
                harness_id,
                probe_key,
                models,
                fingerprint=fp,
                now=now,
                workspace=workspace,
                input_catalog=input_catalog,
            )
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
            if cached_input is not None:
                resolved_input = cached_input[1]
            else:
                disk_cat, _ = read_cached_catalog(harness_id, workspace)
                if disk_cat is not None and (disk_cat.input.commands or disk_cat.input.mentions):
                    from .harnesses import sanitize_commands

                    resolved_input = HarnessInputCatalog(
                        commands=sanitize_commands((*static_input.commands, *disk_cat.input.commands)),
                        mentions=disk_cat.input.mentions,
                    )
                else:
                    resolved_input = static_input
            if age <= fresh_ttl and cached_input is not None:
                return entry.models, False, resolved_input
            if not await_input and age <= stale_ttl:
                # Return cached models immediately (0ms wait) and refresh full catalog in background.
                bg = _start_single_flight()
                _BACKGROUND_TASKS.add(bg)
                return entry.models, False, resolved_input

    return await asyncio.shield(_start_single_flight())


def read_cached_catalog(
    harness_id: str,
    workspace: Path | None = None,
    *,
    cache_path: Path | None = None,
    now: float | None = None,
    ttl: float = CACHE_TTL_SECONDS,
) -> tuple[HarnessCatalog | None, bool]:
    """Read a cached :class:`HarnessCatalog` and whether it is still fresh (within TTL and binary stamp).

    Stale entries are still returned so callers can render models immediately on frame 1 (SWR)
    while refreshing in the background.
    """
    target = harness_catalog_cache_path(cache_path)
    payload = _load_payload(target)
    harnesses = payload.get("harnesses")
    if not isinstance(harnesses, dict):
        return None, False
    entry = harnesses.get(harness_id)
    if not isinstance(entry, dict):
        return None, False

    raw_models = entry.get("models")
    models: list[HarnessModel] = []
    seen_ids: set[str] = set()
    if isinstance(raw_models, list):
        for item in raw_models:
            parsed_model = _deserialize_model(item)
            if parsed_model is not None and parsed_model.id not in seen_ids:
                seen_ids.add(parsed_model.id)
                models.append(parsed_model)
    if not models:
        return None, False

    global_commands = _deserialize_commands(entry.get("commands"))
    ws_commands: tuple[HarnessCommand, ...] = ()
    ws_mentions: tuple[HarnessMention, ...] = ()
    ws_updated_at: float | None = None
    ws_key = _workspace_key(workspace)
    workspaces = entry.get("workspaces")
    if ws_key is not None and isinstance(workspaces, dict):
        ws_entry = workspaces.get(ws_key)
        if isinstance(ws_entry, dict):
            ws_commands = _deserialize_commands(ws_entry.get("commands"))
            ws_mentions = _deserialize_mentions(ws_entry.get("mentions"))
            raw_ws_ts = ws_entry.get("updated_at")
            if isinstance(raw_ws_ts, (int, float)) and not isinstance(raw_ws_ts, bool):
                ws_updated_at = float(raw_ws_ts)

    from .harnesses import sanitize_commands

    merged_commands = sanitize_commands((*global_commands, *ws_commands))
    catalog = HarnessCatalog(
        models=tuple(models),
        input=HarnessInputCatalog(commands=merged_commands, mentions=ws_mentions),
    )

    clock = time.time() if now is None else now
    updated_at = entry.get("updated_at", entry.get("fetched_at"))
    adapter_ver = entry.get("adapter_version")
    fresh = (
        isinstance(updated_at, (int, float))
        and not isinstance(updated_at, bool)
        and 0 <= (clock - float(updated_at)) <= ttl
        and (adapter_ver is None or adapter_ver == __version__)
    )
    if fresh and ws_key is not None and ws_updated_at is not None and (clock - ws_updated_at) > ttl:
        fresh = False
    if fresh and "fingerprint" in entry and cache_path is None:
        if entry.get("fingerprint") != harness_fingerprint(harness_id):
            fresh = False
    if fresh and "binary" in entry:
        saved_bin = entry.get("binary")
        if isinstance(saved_bin, list) and len(saved_bin) == 3 and isinstance(saved_bin[0], str):
            explicit_path = Path(saved_bin[0])
            current_bin = (
                _detect_binary_stamp(harness_id, explicit_path)
                if explicit_path.exists()
                else _detect_binary_stamp(harness_id)
            )
            if current_bin is None or list(current_bin) != saved_bin:
                fresh = False
        elif saved_bin is not None:
            fresh = False

    return catalog, fresh


def write_cached_catalog(
    harness_id: str,
    workspace: Path | None,
    catalog: HarnessCatalog,
    *,
    cache_path: Path | None = None,
    binary_path: Path | None = None,
    now: float | None = None,
) -> None:
    """Atomically persist discovered ``catalog`` for ``harness_id`` (and ``workspace`` when supplied)."""
    if not _valid_cached_models(catalog.models):
        return
    target = harness_catalog_cache_path(cache_path)
    clock = time.time() if now is None else now
    bin_stamp = _detect_binary_stamp(harness_id, binary_path)
    fp = harness_fingerprint(harness_id)
    ws_key = _workspace_key(workspace)

    try:
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock = SingletonLock(target.with_name(f".{target.name}.lock"))
        acquired = lock.acquire(wait=1.0)
        try:
            existing = _load_payload(target, bypass_cache=True)
            raw_harnesses = existing.get("harnesses")
            harnesses: dict[str, Any] = dict(raw_harnesses) if isinstance(raw_harnesses, dict) else {}
            prev_entry = harnesses.get(harness_id)
            prev_workspaces = prev_entry.get("workspaces") if isinstance(prev_entry, dict) else None
            workspaces: dict[str, Any] = dict(prev_workspaces) if isinstance(prev_workspaces, dict) else {}

            if ws_key is not None:
                workspaces.pop(ws_key, None)
                workspaces[ws_key] = {
                    "updated_at": clock,
                    "commands": _serialize_commands(catalog.input.commands),
                    "mentions": _serialize_mentions(catalog.input.mentions),
                }
                while len(workspaces) > MAX_CACHED_WORKSPACES:
                    oldest_key = next(iter(workspaces))
                    del workspaces[oldest_key]
                prev_global_commands = (
                    prev_entry.get("commands")
                    if isinstance(prev_entry, dict) and isinstance(prev_entry.get("commands"), list)
                    else []
                )
                top_commands = prev_global_commands
            else:
                top_commands = _serialize_commands(catalog.input.commands)

            harnesses[harness_id] = {
                "adapter_version": __version__,
                "fetched_at": clock,
                "updated_at": clock,
                "fingerprint": fp,
                "binary": list(bin_stamp) if bin_stamp is not None else None,
                "models": [_serialize_model(m) for m in catalog.models],
                "commands": top_commands,
                "workspaces": workspaces,
            }
            payload: dict[str, Any] = {
                "version": CACHE_SCHEMA_VERSION,
                "harnesses": harnesses,
            }
            _atomic_write_payload(target, payload)
        finally:
            if acquired:
                lock.release()
    except OSError:
        # Caching is best-effort acceleration; a read-only home must never fail discovery.
        pass


def update_cached_model_efforts(
    harness_id: str,
    model_id: str,
    efforts: EffortOptions,
    *,
    cache_path: Path | None = None,
) -> None:
    """Record confirmed ``EffortOptions`` onto an existing cached model entry for instant ``/effort`` opens."""
    target = harness_catalog_cache_path(cache_path)
    if not target.is_file():
        return
    try:
        lock = SingletonLock(target.with_name(f".{target.name}.lock"))
        acquired = lock.acquire(wait=1.0)
        try:
            payload = _load_payload(target, bypass_cache=True)
            if not payload:
                return
            harnesses = payload.get("harnesses")
            entry = harnesses.get(harness_id) if isinstance(harnesses, dict) else None
            raw_models = entry.get("models") if isinstance(entry, dict) else None
            if not isinstance(raw_models, list):
                return
            changed = False
            supports = bool(efforts.options)
            serialized_efforts = [{"id": opt.id, "description": opt.description} for opt in efforts.options]
            for row in raw_models:
                if isinstance(row, dict) and row.get("id") == model_id:
                    if supports:
                        if (
                            row.get("efforts") != serialized_efforts
                            or row.get("supports_effort") is not True
                            or (efforts.current is not None and row.get("default_effort") != efforts.current)
                        ):
                            row["efforts"] = serialized_efforts
                            row["supports_effort"] = True
                            if efforts.current is not None:
                                row["default_effort"] = efforts.current
                            changed = True
                    elif row.get("supports_effort") is not False or "efforts" in row:
                        row.pop("efforts", None)
                        row.pop("default_effort", None)
                        row["supports_effort"] = False
                        changed = True
                    break
            if not changed:
                return
            _atomic_write_payload(target, payload)
            # Refresh matching in-memory _MEMORY_CACHE entries so read_cached_models reflects updated efforts too.
            updated_models = _parse_models(raw_models)
            if updated_models is not None:
                for key, cached_item in list(_MEMORY_CACHE.items()):
                    if key[0] == harness_id:
                        _MEMORY_CACHE[key] = _ModelCacheEntry(
                            models=updated_models,
                            fetched_at=cached_item.fetched_at,
                            fingerprint=cached_item.fingerprint,
                        )
        finally:
            if acquired:
                lock.release()
    except OSError:
        pass


def _fallback_model_efforts(harness_id: str, model_id: str) -> EffortOptions | None:
    """Return static/descriptor effort options when ``harness-catalogs.json`` is cold."""
    from .harnesses import external_backends

    backend = external_backends().get(harness_id)
    if backend is not None:
        for model in backend.descriptor.models:
            if model.id == model_id:
                if model.efforts:
                    return EffortOptions(model.efforts, model.default_effort)
                if model.supports_effort is False:
                    return EffortOptions()
                break
    if harness_id == "claude-code":
        lowered = model_id.lower()
        if "haiku" in lowered:
            return EffortOptions()
        if "opus-4-7" in lowered or "opus-4.7" in lowered:
            return EffortOptions(
                (
                    EffortOption("off", "Disable extended thinking"),
                    EffortOption("low", "Minimal thinking, fastest responses"),
                    EffortOption("medium", "Moderate thinking depth"),
                    EffortOption("high", "Deep reasoning (default)"),
                    EffortOption("xhigh", "Extended reasoning depth"),
                    EffortOption("max", "Maximum thinking effort"),
                ),
                "high",
            )
        if "opus" in lowered or "sonnet" in lowered:
            return EffortOptions(
                (
                    EffortOption("off", "Disable extended thinking"),
                    EffortOption("low", "Minimal thinking, fastest responses"),
                    EffortOption("medium", "Moderate thinking depth"),
                    EffortOption("high", "Deep reasoning (default)"),
                    EffortOption("max", "Maximum thinking effort"),
                ),
                "high",
            )
    return None


def cached_model_efforts(
    harness_id: str,
    model_id: str,
    workspace: Path | None = None,
    *,
    cache_path: Path | None = None,
) -> EffortOptions | None:
    """Return cached ``EffortOptions`` for ``(harness_id, model_id)`` when known, else ``None``.

    Returns ``EffortOptions()`` when the cache or static descriptor explicitly recorded ``supports_effort=False``.
    """
    catalog, _ = read_cached_catalog(harness_id, workspace, cache_path=cache_path)
    if catalog is not None:
        for model in catalog.models:
            if model.id == model_id:
                if model.efforts:
                    return EffortOptions(model.efforts, model.default_effort)
                if model.supports_effort is False:
                    return EffortOptions()
                break
    return _fallback_model_efforts(harness_id, model_id)


def cached_model_supports_effort(
    harness_id: str,
    model_id: str,
    workspace: Path | None = None,
    *,
    cache_path: Path | None = None,
) -> bool | None:
    """Return whether ``(harness_id, model_id)`` is known to support effort (``None`` if unknown)."""
    catalog, _ = read_cached_catalog(harness_id, workspace, cache_path=cache_path)
    if catalog is not None:
        for model in catalog.models:
            if model.id == model_id:
                if model.efforts or model.supports_effort is True:
                    return True
                if model.supports_effort is False:
                    return False
                break
    fallback = _fallback_model_efforts(harness_id, model_id)
    if fallback is not None:
        return bool(fallback.options)
    return None
