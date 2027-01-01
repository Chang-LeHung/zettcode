"""Merge external-harness local journal usage into ``/usage`` workspace and global ledgers."""

from __future__ import annotations

import threading
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import UUID

from zettcode.daemon.external_usage import ExternalUsage
from zettcode.daemon.state import Registry
from zettcode.engine.storage.layout import find_workspace, workspace_folders, workspace_owner

from .external_history import ExternalHistory
from .translation import sum_totals
from .types import DayTotals, GlobalUsage, ModelTotals, SessionTotals, Totals, WorkspaceTotals, WorkspaceUsage

_STAMP_LOCK = threading.Lock()
#: Memoized per-session parses keyed by ``(events_path_str, workspace_str)`` ->
#: ``(meta_stamp, events_stamp, parsed_row_or_none)``.
_SESSION_STAMP_CACHE: dict[
    tuple[str, str],
    tuple[tuple[int, int] | None, tuple[int, int], tuple[SessionTotals, str, date, int] | None],
] = {}


def _is_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _external_root() -> Path:
    return Registry().root / "external-history"


def has_external_usage() -> bool:
    """Return whether any external-history directory exists on disk."""
    return _external_root().is_dir()


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def clear_external_usage_cache() -> None:
    """Clear memoized external journal usage stamps (for tests)."""
    with _STAMP_LOCK:
        _SESSION_STAMP_CACHE.clear()


def _read_folder_sessions(folder: Path, workspace_str: str) -> list[tuple[SessionTotals, str, date, int]]:
    """Read committed external sessions with token spend from one external-history workspace folder."""
    if not folder.is_dir() or folder.is_symlink():
        return []
    found: list[tuple[SessionTotals, str, date, int]] = []
    for entry in folder.iterdir():
        session_id = entry.name
        if not _is_uuid(session_id) or entry.is_symlink() or not entry.is_dir():
            continue
        events_path = entry / "events.jsonl"
        meta_path = entry / "events.jsonl.meta.json"
        events_stamp = _file_stamp(events_path)
        if events_stamp is None:
            continue
        meta_stamp = _file_stamp(meta_path)
        cache_key = (str(events_path), workspace_str)
        with _STAMP_LOCK:
            cached_row = _SESSION_STAMP_CACHE.get(cache_key)
        if cached_row is not None and cached_row[0] == meta_stamp and cached_row[1] == events_stamp:
            if cached_row[2] is not None:
                found.append(cached_row[2])
            continue
        journal = ExternalHistory(events_path)
        parsed_item: tuple[SessionTotals, str, date, int] | None = None
        try:
            summary = journal.summary(session_id)
            if summary is not None:
                raw_usage, _ = journal.latest_daemon_usage()
                if isinstance(raw_usage, dict):
                    parsed = ExternalUsage.from_wire(raw_usage)
                    inp = parsed.sent or 0
                    out = parsed.made or 0
                    if inp > 0 or out > 0:
                        cache_complete = (
                            parsed.cache is not None
                            and (parsed.cache.scope == "thread" or parsed.cache.from_start)
                            and parsed.cache.input_tokens == inp
                            and 0 <= parsed.cache.read_tokens <= inp
                        )
                        raw_write = parsed.cache_creation_tokens or 0
                        cache_read = parsed.cache.read_tokens if cache_complete and parsed.cache is not None else 0
                        cache_write = raw_write if cache_complete and cache_read + raw_write <= inp else 0
                        reasoning = parsed.reasoning_tokens or 0
                        requests = parsed.requests if parsed.requests is not None and parsed.requests > 0 else 1
                        duration_ns = int((parsed.seconds or 0.0) * 1_000_000_000)
                        timed_out = parsed.timed_output or 0
                        totals = Totals(
                            requests=requests,
                            input_tokens=inp,
                            output_tokens=out,
                            cache_read_tokens=cache_read,
                            reasoning_tokens=reasoning,
                            cache_reported=cache_complete,
                            cache_write_tokens=cache_write,
                            duration_ns=duration_ns,
                            timed_output_tokens=timed_out,
                            timed_duration_ns=duration_ns if timed_out > 0 else 0,
                        )
                        raw_model = raw_usage.get("model")
                        model_slug = (
                            raw_model.strip()
                            if isinstance(raw_model, str) and raw_model.strip()
                            else (summary.effective_model or summary.model or "unknown")
                        )
                        qualified_model = f"{summary.harness}:{model_slug}"
                        st = journal.path.stat()
                        created = datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_ctime), timezone.utc)
                        updated = datetime.fromtimestamp(st.st_mtime, timezone.utc)
                        local_dt = updated.astimezone()
                        local_day = local_dt.date()
                        local_hour = local_dt.hour
                        entries = sum(
                            1
                            for ev in journal.events()
                            if ev.turn > 0 and ev.kind in ("user", "assistant", "tool_call")
                        )
                        day_row = DayTotals(
                            day=local_day,
                            tokens=totals,
                            models=(ModelTotals(qualified_model, totals),),
                            workspaces=((workspace_str, totals),),
                            hours=((local_hour, totals.total_tokens),),
                        )
                        sess = SessionTotals(
                            id=session_id,
                            title=summary.title,
                            started=created,
                            updated=updated,
                            tokens=totals,
                            models=(qualified_model,),
                            entries=entries,
                            workspace=workspace_str,
                            days=(day_row,),
                        )
                        parsed_item = (sess, qualified_model, local_day, local_hour)
        except (OSError, TypeError, ValueError, RecursionError):
            continue
        with _STAMP_LOCK:
            if len(_SESSION_STAMP_CACHE) > 2048:
                _SESSION_STAMP_CACHE.clear()
            _SESSION_STAMP_CACHE[cache_key] = (meta_stamp, events_stamp, parsed_item)
        if parsed_item is not None:
            found.append(parsed_item)
    return found


def read_all_external_sessions() -> list[tuple[str, SessionTotals, str, date, int]]:
    """Return ``(workspace_str, SessionTotals, qualified_model, local_day, local_hour)`` across owned workspaces."""
    root = _external_root()
    if not root.is_dir():
        return []
    rows: list[tuple[str, SessionTotals, str, date, int]] = []
    for folder in workspace_folders(root):
        owner = workspace_owner(folder)
        ws_str = str(owner) if owner is not None else folder.name
        for sess, model_name, local_day, local_hour in _read_folder_sessions(folder, ws_str):
            rows.append((ws_str, sess, model_name, local_day, local_hour))
    return rows


def _merge_days(
    existing_days: tuple[DayTotals, ...],
    extra: list[tuple[SessionTotals, str, date, int]],
    *,
    include_workspaces: bool,
) -> tuple[DayTotals, ...]:
    by_day_tokens: dict[date, list[Totals]] = defaultdict(list)
    by_day_models: dict[date, dict[str, list[Totals]]] = defaultdict(lambda: defaultdict(list))
    by_day_ws: dict[date, dict[str, list[Totals]]] = defaultdict(lambda: defaultdict(list))
    by_day_hours: dict[date, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    for d in existing_days:
        by_day_tokens[d.day].append(d.tokens)
        for mt in d.models:
            by_day_models[d.day][mt.model].append(mt.tokens)
        for ws_name, ws_tot in d.workspaces:
            by_day_ws[d.day][ws_name].append(ws_tot)
        for hr, tok in d.hours:
            by_day_hours[d.day][hr] += tok

    for sess, model_name, local_day, local_hour in extra:
        by_day_tokens[local_day].append(sess.tokens)
        by_day_models[local_day][model_name].append(sess.tokens)
        if include_workspaces and sess.workspace:
            by_day_ws[local_day][sess.workspace].append(sess.tokens)
        by_day_hours[local_day][local_hour] += sess.tokens.total_tokens

    merged: list[DayTotals] = []
    for day in sorted(by_day_tokens):
        day_tot = sum_totals(by_day_tokens[day])
        m_list = [ModelTotals(m_name, sum_totals(items)) for m_name, items in by_day_models[day].items()]
        m_list.sort(key=lambda item: (-item.tokens.total_tokens, item.model))
        ws_list: list[tuple[str, Totals]] = []
        if include_workspaces:
            ws_list = [(w_name, sum_totals(items)) for w_name, items in by_day_ws[day].items()]
            ws_list.sort(key=lambda pair: (-pair[1].total_tokens, pair[0]))
        h_list = sorted(by_day_hours[day].items())
        merged.append(
            DayTotals(
                day=day,
                tokens=day_tot,
                models=tuple(m_list),
                workspaces=tuple(ws_list),
                hours=tuple(h_list),
            )
        )
    return tuple(merged)


def merge_external_workspace_usage(workspace: Path, base: WorkspaceUsage) -> WorkspaceUsage:
    """Fold external-history token usage for ``workspace`` into ``base``."""
    root = _external_root()
    if not root.is_dir():
        return base
    ws_resolved = workspace.expanduser().resolve()
    folder = find_workspace(root, ws_resolved)
    extra = _read_folder_sessions(folder, str(ws_resolved))
    if not extra:
        return base

    existing_ids = {s.id for s in base.sessions}
    kept_extra = [item for item in extra if item[0].id not in existing_ids]
    if not kept_extra:
        return base

    sessions = sorted((*base.sessions, *(item[0] for item in kept_extra)), key=lambda s: s.updated, reverse=True)
    model_buckets: dict[str, list[Totals]] = defaultdict(list)
    for mt in base.models:
        model_buckets[mt.model].append(mt.tokens)
    for sess, model_name, _, _ in kept_extra:
        model_buckets[model_name].append(sess.tokens)
    models = sorted(
        (ModelTotals(name, sum_totals(items)) for name, items in model_buckets.items()),
        key=lambda item: (-item.tokens.total_tokens, item.model),
    )
    days = _merge_days(base.days, kept_extra, include_workspaces=False)
    total = sum_totals([base.total, *(item[0].tokens for item in kept_extra)])
    return WorkspaceUsage(
        sessions=tuple(sessions),
        models=tuple(models),
        days=days,
        total=total,
    )


def merge_external_global_usage(base: GlobalUsage) -> GlobalUsage:
    """Fold external-history token usage across all owned workspaces into ``base``."""
    root = _external_root()
    if not root.is_dir():
        return base

    existing_ids = {s.id for s in base.sessions}
    all_extra: list[tuple[SessionTotals, str, date, int]] = []
    extra_by_ws: dict[str, list[tuple[SessionTotals, str, date, int]]] = defaultdict(list)

    for folder in workspace_folders(root):
        owner = workspace_owner(folder)
        ws_str = str(owner) if owner is not None else folder.name
        for item in _read_folder_sessions(folder, ws_str):
            if item[0].id not in existing_ids:
                existing_ids.add(item[0].id)
                all_extra.append(item)
                extra_by_ws[ws_str].append(item)

    if not all_extra:
        return base

    ws_by_name: dict[str, WorkspaceTotals] = {w.workspace: w for w in base.workspaces}
    for ws_str, items in extra_by_ws.items():
        prev = ws_by_name.get(ws_str)
        m_buckets: dict[str, list[Totals]] = defaultdict(list)
        if prev is not None:
            for mt in prev.model_totals:
                m_buckets[mt.model].append(mt.tokens)
        for sess, m_name, _, _ in items:
            m_buckets[m_name].append(sess.tokens)
        m_totals = tuple(
            sorted(
                (ModelTotals(name, sum_totals(vals)) for name, vals in m_buckets.items()),
                key=lambda item: (-item.tokens.total_tokens, item.model),
            )
        )
        m_names = tuple(mt.model for mt in m_totals)
        started_candidates = [*(item[0].started for item in items)]
        updated_candidates = [*(item[0].updated for item in items)]
        if prev is not None and prev.started is not None:
            started_candidates.append(prev.started)
        if prev is not None and prev.updated is not None:
            updated_candidates.append(prev.updated)
        ws_days = _merge_days(prev.days if prev is not None else (), items, include_workspaces=False)
        ws_tokens = sum_totals([*([prev.tokens] if prev is not None else []), *(item[0].tokens for item in items)])
        ws_by_name[ws_str] = WorkspaceTotals(
            workspace=ws_str,
            sessions=(prev.sessions if prev is not None else 0) + len(items),
            started=min(started_candidates) if started_candidates else None,
            updated=max(updated_candidates) if updated_candidates else None,
            tokens=ws_tokens,
            models=m_names,
            model_totals=m_totals,
            days=ws_days,
        )

    workspaces = tuple(sorted(ws_by_name.values(), key=lambda w: (-w.tokens.total_tokens, w.workspace)))
    sessions = tuple(
        sorted(
            (*base.sessions, *(item[0] for item in all_extra)),
            key=lambda s: (s.updated, s.started, s.id),
            reverse=True,
        )
    )
    model_buckets: dict[str, list[Totals]] = defaultdict(list)
    for mt in base.models:
        model_buckets[mt.model].append(mt.tokens)
    for sess, m_name, _, _ in all_extra:
        model_buckets[m_name].append(sess.tokens)
    models = tuple(
        sorted(
            (ModelTotals(name, sum_totals(vals)) for name, vals in model_buckets.items()),
            key=lambda item: (-item.tokens.total_tokens, item.model),
        )
    )
    days = _merge_days(base.days, all_extra, include_workspaces=True)
    total = sum_totals([base.total, *(item[0].tokens for item in all_extra)])
    return GlobalUsage(
        workspaces=workspaces,
        sessions=sessions,
        models=models,
        days=days,
        total=total,
    )
