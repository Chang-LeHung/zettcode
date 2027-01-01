"""Account quota (5-hour and weekly) discovery and SWR cache for logged-in external harnesses."""

from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unicodedata import category

from zettcode.harness import HarnessQuota, QuotaGroup, QuotaWindow

from .harnesses import _QUOTA_DISCOVERY_TIMEOUT, external_backends, external_harness_title, sanitize_quota

__all__ = [
    "HarnessQuota",
    "QUOTA_CACHE_ENV_VAR",
    "QUOTA_FRESH_TTL_SECONDS",
    "QUOTA_STALE_TTL_SECONDS",
    "QuotaGroup",
    "QuotaWindow",
    "clear_external_quota_cache",
    "quota_cache_path",
    "read_cached_quotas",
    "record_turn_quota_windows",
    "refresh_external_quotas",
    "serialize_quotas",
]

QUOTA_CACHE_SCHEMA_VERSION = 1
QUOTA_FRESH_TTL_SECONDS = 60.0
QUOTA_STALE_TTL_SECONDS = 900.0
TURN_WINDOW_MAX_AGE_SECONDS = 7 * 86_400.0
QUOTA_CACHE_ENV_VAR = "ZETTCODE_QUOTA_CACHE"

_HARNESS_ORDER: dict[str, int] = {
    "agy": 0,
    "claude-code": 1,
    "codex": 2,
}

_LOCK = threading.Lock()
#: In-memory mirror keyed by cache path string -> ``(disk_stamp_or_none, payload_dict)``.
_MEMORY_QUOTAS: dict[str, tuple[tuple[int, int] | None, dict[str, Any]]] = {}


def quota_cache_path(*, store: Path | None = None, override: Path | None = None) -> Path:
    """Return the quota cache file path, derived from ``store`` when supplied so tests stay isolated."""
    if override is not None:
        return override.expanduser()
    env_override = os.getenv(QUOTA_CACHE_ENV_VAR)
    if env_override:
        return Path(env_override).expanduser()
    if store is not None:
        return store.expanduser().parent / "cache" / "harness-quotas.json"
    return Path.home() / ".zettcode" / "cache" / "harness-quotas.json"


def _can_persist_to_disk(*, store: Path | None, override: Path | None) -> bool:
    if override is not None or os.getenv(QUOTA_CACHE_ENV_VAR):
        return True
    target = quota_cache_path(store=store, override=override)
    if target.is_file() or target.parent.is_dir():
        return True
    default_home = Path.home() / ".zettcode"
    if store is not None:
        expanded = store.expanduser()
        return expanded.exists() or (expanded.parent == default_home and default_home.is_dir())
    return default_home.is_dir()


def clear_external_quota_cache() -> None:
    """Clear in-memory quota snapshots (used by tests)."""
    with _LOCK:
        _MEMORY_QUOTAS.clear()


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _has_control(text: str) -> bool:
    return any(category(ch).startswith("C") for ch in text)


def _serialize_window(window: QuotaWindow) -> dict[str, Any]:
    out: dict[str, Any] = {
        "key": window.key,
        "label": window.label,
        "used_percent": round(float(window.used_percent), 3),
    }
    if window.resets_at is not None and math.isfinite(window.resets_at) and window.resets_at > 0:
        out["resets_at"] = float(window.resets_at)
    if window.status:
        out["status"] = window.status
    return out


def _deserialize_window(raw: object, *, default_key: str, default_label: str) -> QuotaWindow | None:
    if not isinstance(raw, Mapping):
        return None
    used = raw.get("used_percent")
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(float(used)):
        return None
    key_raw = raw.get("key")
    key = key_raw.strip() if isinstance(key_raw, str) and key_raw.strip() and not _has_control(key_raw) else default_key
    lbl_raw = raw.get("label")
    label = (
        lbl_raw.strip()[:16]
        if isinstance(lbl_raw, str) and lbl_raw.strip() and not _has_control(lbl_raw)
        else default_label
    )
    resets_raw = raw.get("resets_at")
    resets_at = (
        float(resets_raw)
        if isinstance(resets_raw, (int, float))
        and not isinstance(resets_raw, bool)
        and math.isfinite(float(resets_raw))
        and float(resets_raw) > 0
        else None
    )
    status_raw = raw.get("status")
    status = (
        status_raw.strip()[:24]
        if isinstance(status_raw, str) and status_raw.strip() and not _has_control(status_raw)
        else None
    )
    return QuotaWindow(
        key=key,
        label=label,
        used_percent=max(0.0, min(100.0, float(used))),
        resets_at=resets_at,
        status=status,
    )


def _serialize_quota(quota: HarnessQuota) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    for grp in quota.groups:
        if grp.five_hour is None and grp.weekly is None:
            continue
        item: dict[str, Any] = {"name": grp.name}
        if grp.five_hour is not None:
            item["five_hour"] = _serialize_window(grp.five_hour)
        if grp.weekly is not None:
            item["weekly"] = _serialize_window(grp.weekly)
        groups.append(item)
    out: dict[str, Any] = {
        "harness": quota.harness,
        "title": quota.title,
        "groups": groups,
    }
    if quota.plan:
        out["plan"] = quota.plan
    return out


def _deserialize_quota(harness_id: str, raw: object) -> HarnessQuota | None:
    if not isinstance(raw, Mapping):
        return None
    raw_title = raw.get("title")
    default_title = external_harness_title(harness_id) or harness_id
    title = (
        raw_title.strip()[:48]
        if isinstance(raw_title, str) and raw_title.strip() and not _has_control(raw_title)
        else default_title
    )
    raw_plan = raw.get("plan")
    plan = (
        raw_plan.strip()[:40] if isinstance(raw_plan, str) and raw_plan.strip() and not _has_control(raw_plan) else None
    )
    raw_groups = raw.get("groups")
    if not isinstance(raw_groups, list):
        return None
    groups: list[QuotaGroup] = []
    for item in raw_groups:
        if not isinstance(item, Mapping):
            continue
        gname_raw = item.get("name")
        gname = (
            gname_raw.strip()[:64]
            if isinstance(gname_raw, str) and gname_raw.strip() and not _has_control(gname_raw)
            else title
        )
        five_h = _deserialize_window(item.get("five_hour"), default_key="5h", default_label="5h")
        weekly = _deserialize_window(item.get("weekly"), default_key="weekly", default_label="7d")
        if five_h is not None or weekly is not None:
            groups.append(QuotaGroup(name=gname, five_hour=five_h, weekly=weekly))
    if not groups:
        return None
    return sanitize_quota(
        HarnessQuota(harness=harness_id, title=title, plan=plan, groups=tuple(groups)),
        harness_id=harness_id,
        default_title=default_title,
    )


def serialize_quotas(quotas: Sequence[HarnessQuota]) -> list[dict[str, Any]]:
    """Serialize normalized :class:`HarnessQuota` items to JSON-ready dicts."""
    return [_serialize_quota(item) for item in quotas if item.groups]


def _load_payload(target: Path) -> dict[str, Any]:
    key = str(target)
    stamp = _file_stamp(target)
    with _LOCK:
        mem = _MEMORY_QUOTAS.get(key)
        if mem is not None and mem[0] == stamp:
            return json.loads(json.dumps(mem[1]))
    if stamp is None:
        return {"version": QUOTA_CACHE_SCHEMA_VERSION}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {"version": QUOTA_CACHE_SCHEMA_VERSION}
    if not isinstance(parsed, dict) or parsed.get("version") != QUOTA_CACHE_SCHEMA_VERSION:
        return {"version": QUOTA_CACHE_SCHEMA_VERSION}
    with _LOCK:
        _MEMORY_QUOTAS[key] = (stamp, parsed)
    return json.loads(json.dumps(parsed))


def _save_payload(target: Path, payload: dict[str, Any], *, persist_disk: bool) -> None:
    payload["version"] = QUOTA_CACHE_SCHEMA_VERSION
    key = str(target)
    snapshot = json.loads(json.dumps(payload))
    if not persist_disk:
        with _LOCK:
            _MEMORY_QUOTAS[key] = (None, snapshot)
        return
    encoded = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    stamp: tuple[int, int] | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".harness-quotas-", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(encoded)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            stamp = _file_stamp(target)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError:
        stamp = None
    with _LOCK:
        _MEMORY_QUOTAS[key] = (stamp, snapshot)


def _groups_from_turn_windows(
    harness_title: str,
    raw_entry: object,
    *,
    current_time: float,
) -> tuple[QuotaGroup, ...]:
    if not isinstance(raw_entry, Mapping):
        return ()
    updated_at = raw_entry.get("updated_at")
    if (
        not isinstance(updated_at, (int, float))
        or isinstance(updated_at, bool)
        or current_time - float(updated_at) > TURN_WINDOW_MAX_AGE_SECONDS
    ):
        return ()
    raw_windows = raw_entry.get("windows")
    if not isinstance(raw_windows, Mapping):
        return ()
    five_h: QuotaWindow | None = None
    weekly: QuotaWindow | None = None
    scoped_weekly: list[tuple[str, QuotaWindow]] = []
    for raw_key, item in raw_windows.items():
        if not isinstance(raw_key, str):
            continue
        win = _deserialize_window(item, default_key=raw_key, default_label="5h" if raw_key == "5h" else "7d")
        if win is None:
            continue
        if win.resets_at is not None and win.resets_at <= current_time:
            continue
        if raw_key == "5h":
            five_h = QuotaWindow("5h", "5h", win.used_percent, resets_at=win.resets_at, status=win.status)
        elif raw_key == "weekly":
            weekly = QuotaWindow("weekly", "7d", win.used_percent, resets_at=win.resets_at, status=win.status)
        elif raw_key.startswith("weekly:"):
            model_label = raw_key.partition(":")[2].strip()
            if model_label and not _has_control(model_label):
                scoped_weekly.append(
                    (
                        model_label[:48],
                        QuotaWindow("weekly", "7d", win.used_percent, resets_at=win.resets_at, status=win.status),
                    )
                )
    groups: list[QuotaGroup] = []
    if five_h is not None or weekly is not None:
        groups.append(QuotaGroup(name=harness_title, five_hour=five_h, weekly=weekly))
    for model_label, model_win in scoped_weekly:
        groups.append(QuotaGroup(name=model_label, weekly=model_win))
    return tuple(groups)


def record_turn_quota_windows(
    harness_id: str,
    windows: Sequence[QuotaWindow],
    *,
    store: Path | None = None,
    cache_path: Path | None = None,
    now: float | None = None,
) -> None:
    """Persist live rate-limit windows observed during an authenticated external turn."""
    if not windows or not harness_id:
        return
    current_time = time.time() if now is None else now
    target = quota_cache_path(store=store, override=cache_path)
    payload = _load_payload(target)
    turn_map = payload.get("turn_windows")
    if not isinstance(turn_map, dict):
        turn_map = {}
        payload["turn_windows"] = turn_map
    entry = turn_map.get(harness_id)
    if not isinstance(entry, dict):
        entry = {}
        turn_map[harness_id] = entry
    win_dict = entry.get("windows")
    if not isinstance(win_dict, dict):
        win_dict = {}
        entry["windows"] = win_dict
    wrote = False
    for win in windows:
        if not isinstance(win, QuotaWindow):
            continue
        if not isinstance(win.used_percent, (int, float)) or isinstance(win.used_percent, bool):
            continue
        if not math.isfinite(float(win.used_percent)):
            continue
        win_dict[win.key] = _serialize_window(win)
        wrote = True
    if not wrote:
        return
    entry["updated_at"] = current_time
    _save_payload(target, payload, persist_disk=_can_persist_to_disk(store=store, override=cache_path))


def _sort_quotas(items: Sequence[HarnessQuota]) -> tuple[HarnessQuota, ...]:
    return tuple(sorted((q for q in items if q.groups), key=lambda q: (_HARNESS_ORDER.get(q.harness, 99), q.harness)))


def read_cached_quotas(
    *,
    store: Path | None = None,
    cache_path: Path | None = None,
    now: float | None = None,
    fresh_ttl: float = QUOTA_FRESH_TTL_SECONDS,
    stale_ttl: float = QUOTA_STALE_TTL_SECONDS,
) -> tuple[tuple[HarnessQuota, ...], bool]:
    """Read cached 5h/weekly quotas without starting subprocesses or creating directories.

    Returns ``(quotas, is_fresh)`` where ``is_fresh`` is ``True`` only when a complete probe ran
    within ``fresh_ttl`` seconds.
    """
    current_time = time.time() if now is None else now
    target = quota_cache_path(store=store, override=cache_path)
    payload = _load_payload(target)
    checked_at = payload.get("checked_at")
    if isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool):
        has_timestamp = True
        age = current_time - float(checked_at)
    else:
        has_timestamp = False
        age = float("inf")
    is_fresh = has_timestamp and 0.0 <= age <= fresh_ttl

    by_harness: dict[str, HarnessQuota] = {}
    if has_timestamp:
        raw_quotas = payload.get("quotas")
        if isinstance(raw_quotas, Mapping):
            for hid, item in raw_quotas.items():
                if not isinstance(hid, str) or not isinstance(item, Mapping):
                    continue
                entry_ts = item.get("fetched_at", checked_at)
                if not isinstance(entry_ts, (int, float)) or isinstance(entry_ts, bool):
                    continue
                if current_time - float(entry_ts) > stale_ttl:
                    continue
                parsed = _deserialize_quota(hid, item)
                if parsed is not None and parsed.groups:
                    by_harness[hid] = parsed

    logged_out_set: set[str] = set()
    raw_logged_out = payload.get("logged_out")
    if isinstance(raw_logged_out, list):
        logged_out_set.update(item for item in raw_logged_out if isinstance(item, str))

    raw_turn_map = payload.get("turn_windows")
    if isinstance(raw_turn_map, Mapping):
        for hid, raw_entry in raw_turn_map.items():
            if not isinstance(hid, str) or hid in by_harness or hid in logged_out_set:
                continue
            title = external_harness_title(hid) or hid
            groups = _groups_from_turn_windows(title, raw_entry, current_time=current_time)
            if groups:
                sanitized = sanitize_quota(
                    HarnessQuota(harness=hid, title=title, groups=groups),
                    harness_id=hid,
                    default_title=title,
                )
                if sanitized is not None and sanitized.groups:
                    by_harness[hid] = sanitized

    return _sort_quotas(tuple(by_harness.values())), is_fresh


_PROBE_FAILED = object()


async def _probe_installed_quotas(workspace: Path) -> dict[str, HarnessQuota | None | object]:
    backends = external_backends()
    items = [(hid, backend) for hid, backend in backends.items() if backend.quota_discovery is not None]
    if not items:
        return {}

    async def _run_one(backend: Any) -> HarnessQuota | None | object:
        assert backend.quota_discovery is not None
        try:
            raw = await asyncio.wait_for(backend.quota_discovery(workspace), _QUOTA_DISCOVERY_TIMEOUT)
            return sanitize_quota(raw, harness_id=backend.descriptor.id, default_title=backend.descriptor.title)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - transient timeout or transport failure
            return _PROBE_FAILED

    results = await asyncio.gather(*(_run_one(backend) for _, backend in items))
    return {hid: result for (hid, _), result in zip(items, results, strict=True)}


async def refresh_external_quotas(
    workspace: Path,
    *,
    store: Path | None = None,
    cache_path: Path | None = None,
    now: float | None = None,
    stale_ttl: float = QUOTA_STALE_TTL_SECONDS,
) -> tuple[HarnessQuota, ...]:
    """Query all installed external harnesses in parallel for logged-in 5h/weekly quotas and update cache."""
    probed = await _probe_installed_quotas(workspace)
    current_time = time.time() if now is None else now
    target = quota_cache_path(store=store, override=cache_path)
    payload = _load_payload(target)
    prev_checked_at = payload.get("checked_at")
    prev_quotas = payload.get("quotas")
    prev_quotas_map = prev_quotas if isinstance(prev_quotas, Mapping) else {}
    turn_map = payload.get("turn_windows")
    if not isinstance(turn_map, dict):
        turn_map = {}

    prev_logged_out: set[str] = set()
    raw_prev_lo = payload.get("logged_out")
    if isinstance(raw_prev_lo, list):
        prev_logged_out.update(item for item in raw_prev_lo if isinstance(item, str))

    quotas_payload: dict[str, Any] = {}
    logged_out: list[str] = []
    resolved: dict[str, HarnessQuota] = {}

    def _preserve_cached_quota(hid: str) -> bool:
        prev_item = prev_quotas_map.get(hid)
        if not isinstance(prev_item, Mapping):
            return False
        entry_ts = prev_item.get("fetched_at", prev_checked_at)
        if not isinstance(entry_ts, (int, float)) or isinstance(entry_ts, bool):
            return False
        if current_time - float(entry_ts) > stale_ttl:
            return False
        parsed = _deserialize_quota(hid, prev_item)
        if parsed is None or not parsed.groups:
            return False
        serialized = _serialize_quota(parsed)
        serialized["fetched_at"] = float(entry_ts)
        quotas_payload[hid] = serialized
        resolved[hid] = parsed
        return True

    for hid, quota in probed.items():
        if quota is _PROBE_FAILED:
            if hid in prev_logged_out:
                logged_out.append(hid)
                continue
            if _preserve_cached_quota(hid):
                continue
            title = external_harness_title(hid) or hid
            turn_groups = _groups_from_turn_windows(title, turn_map.get(hid), current_time=current_time)
            if turn_groups:
                merged = sanitize_quota(
                    HarnessQuota(harness=hid, title=title, groups=turn_groups),
                    harness_id=hid,
                    default_title=title,
                )
                if merged is not None and merged.groups:
                    resolved[hid] = merged
            continue
        if quota is None:
            logged_out.append(hid)
            turn_map.pop(hid, None)
            continue
        assert isinstance(quota, HarnessQuota)
        if quota.groups:
            serialized = _serialize_quota(quota)
            serialized["fetched_at"] = current_time
            quotas_payload[hid] = serialized
            resolved[hid] = quota
            continue
        # Authenticated session or transient inner timeout without fresh groups:
        # prefer unexpired live turn windows, or preserve unexpired SWR cached quota.
        turn_groups = _groups_from_turn_windows(quota.title, turn_map.get(hid), current_time=current_time)
        if turn_groups:
            merged = sanitize_quota(
                HarnessQuota(harness=hid, title=quota.title, plan=quota.plan, groups=turn_groups),
                harness_id=hid,
                default_title=quota.title,
            )
            if merged is not None and merged.groups:
                resolved[hid] = merged
                continue
        _preserve_cached_quota(hid)

    # Preserve unexpired turn windows from any harness that had no quota_discovery hook or wasn't marked logged_out.
    for hid, raw_entry in list(turn_map.items()):
        if not isinstance(hid, str) or hid in resolved or hid in logged_out:
            continue
        title = external_harness_title(hid) or hid
        turn_groups = _groups_from_turn_windows(title, raw_entry, current_time=current_time)
        if turn_groups:
            merged = sanitize_quota(
                HarnessQuota(harness=hid, title=title, groups=turn_groups),
                harness_id=hid,
                default_title=title,
            )
            if merged is not None and merged.groups:
                resolved[hid] = merged

    payload["checked_at"] = current_time
    payload["quotas"] = quotas_payload
    payload["logged_out"] = sorted(set(logged_out))
    payload["turn_windows"] = turn_map
    _save_payload(target, payload, persist_disk=_can_persist_to_disk(store=store, override=cache_path))
    return _sort_quotas(tuple(resolved.values()))
