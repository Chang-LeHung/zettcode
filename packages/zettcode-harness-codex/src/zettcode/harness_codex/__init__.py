"""Read the installed Codex runtime's model catalog without opening a thread."""

from __future__ import annotations

import asyncio
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING
from unicodedata import category

from zettcode.harness import (
    EffortOption,
    HarnessCatalog,
    HarnessCommand,
    HarnessInputCatalog,
    HarnessMention,
    HarnessModel,
    HarnessQuota,
    QuotaGroup,
    QuotaWindow,
)

if TYPE_CHECKING:
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import Model


async def _model_pages(client: CodexClient, provider: str | None = None) -> tuple[Model, ...]:
    from openai_codex import CodexError
    from openai_codex.types import JsonObject, ModelListResponse

    models: list[Model] = []
    cursors: set[str] = set()
    params: JsonObject = {"includeHidden": False}
    if provider is not None:
        params["modelProvider"] = provider
    while True:
        page = await asyncio.to_thread(client.request, "model/list", params, response_model=ModelListResponse)
        models.extend(page.data)
        cursor = page.next_cursor
        if cursor is None:
            return tuple(models)
        if cursor in cursors:
            raise CodexError("Codex model discovery repeated a pagination cursor")
        cursors.add(cursor)
        params = {**params, "cursor": cursor}


_CODEX_COMMANDS: tuple[HarnessCommand, ...] = (HarnessCommand("/compact", "compact the Codex thread context"),)


def _clean_text(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(category(char).startswith("C") for char in text):
        return ""
    return text


def _filter_models(raw_models: tuple[Model, ...]) -> tuple[HarnessModel, ...]:
    models: dict[str, HarnessModel] = {}
    for model in raw_models:
        if (
            model.hidden
            or not model.id
            or ":" in model.id
            or any(char.isspace() or category(char).startswith("C") for char in model.id)
            or model.id in models
        ):
            continue
        label = model.display_name.strip()
        if not label or any(category(char).startswith("C") for char in model.display_name):
            label = model.id
        efforts: list[EffortOption] = []
        seen_efforts: set[str] = set()
        for level in getattr(model, "supported_reasoning_efforts", ()) or ():
            raw_effort = getattr(level, "reasoning_effort", None)
            eid = getattr(raw_effort, "value", raw_effort)
            raw_desc = getattr(level, "description", "")
            desc = " ".join(raw_desc.split()) if isinstance(raw_desc, str) else ""
            if (
                isinstance(eid, str)
                and eid
                and not any(ch.isspace() or category(ch).startswith("C") for ch in eid)
                and eid not in seen_efforts
            ):
                seen_efforts.add(eid)
                clean_desc = "" if any(category(ch).startswith("C") for ch in desc) else desc
                efforts.append(EffortOption(eid, clean_desc))
        default_eff: str | None = None
        raw_default = getattr(model, "default_reasoning_effort", None)
        if efforts and raw_default is not None:
            cand = getattr(raw_default, "value", raw_default)
            if isinstance(cand, str) and cand in seen_efforts:
                default_eff = cand
        supports_eff = True if efforts else None
        models[model.id] = HarnessModel(model.id, label, tuple(efforts), default_eff, supports_eff)
    return tuple(models.values())


def _parse_skills(response: object) -> tuple[HarnessMention, ...]:
    mentions: dict[str, HarnessMention] = {}
    for entry in getattr(response, "data", ()):
        for skill in getattr(entry, "skills", ()):
            if not skill.enabled:
                continue
            name = _clean_text(skill.name)
            if not name or any(char.isspace() for char in name):
                continue
            description = _clean_text(skill.short_description) or _clean_text(skill.description)
            token = f"@{name}"
            mentions.setdefault(token, HarnessMention(token, description, kind="skill"))
    return tuple(mentions.values())


async def _probe_codex(
    workspace: Path,
    *,
    read_models: bool,
    read_skills: bool,
    error_context: str,
) -> HarnessCatalog:
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import SkillsListResponse
    from openai_codex.types import JsonObject

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        # No server-initiated interaction is expected during catalog discovery.
        # Raising aborts the SDK's reader and unblocks the outstanding request.
        raise CodexError(f"Unexpected server request during {error_context}")

    client = CodexClient(
        CodexConfig(
            cwd=str(workspace),
            config_overrides=(
                'approval_policy="never"',
                'sandbox_mode="read-only"',
                "features.hooks=false",
                "features.plugins=false",
                "mcp_servers={}",
            ),
        ),
        approval_handler=refuse_request,
    )
    start = asyncio.create_task(asyncio.to_thread(client.start))
    try:
        # Closing before the launch worker finishes can miss the process it spawns.
        await asyncio.shield(start)
        await asyncio.to_thread(client.initialize)
        models = _filter_models(await _model_pages(client)) if read_models else ()
        mentions: tuple[HarnessMention, ...] = ()
        if read_skills:
            params: JsonObject = {"cwds": [str(workspace)]}
            if read_models:
                try:
                    response = await asyncio.to_thread(
                        client.request, "skills/list", params, response_model=SkillsListResponse
                    )
                    mentions = _parse_skills(response)
                except Exception:  # noqa: BLE001 - optional skills probe must not discard discovered models
                    pass
            else:
                response = await asyncio.to_thread(
                    client.request, "skills/list", params, response_model=SkillsListResponse
                )
                mentions = _parse_skills(response)
        return HarnessCatalog(
            models=models,
            input=HarnessInputCatalog(commands=_CODEX_COMMANDS, mentions=mentions),
        )
    finally:
        # If cancelled during startup, reap the launched runtime rather than racing start().
        try:
            await start
        finally:
            await asyncio.to_thread(client.close)


async def discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    """Query Codex's model/list using its normal provider configuration and credentials."""
    return (
        await _probe_codex(workspace, read_models=True, read_skills=False, error_context="Codex model discovery")
    ).models


async def discover_input(workspace: Path) -> HarnessInputCatalog:
    """Query Codex's workspace skills via ``skills/list`` in read-only mode."""
    return (
        await _probe_codex(workspace, read_models=False, read_skills=True, error_context="Codex input discovery")
    ).input


async def discover_catalog(workspace: Path) -> HarnessCatalog:
    """Query Codex's models and workspace skills in a single read-only probe."""
    return await _probe_codex(workspace, read_models=True, read_skills=True, error_context="Codex catalog discovery")


def _format_codex_plan(raw_plan: object) -> str | None:
    val = getattr(raw_plan, "value", raw_plan)
    text = _clean_text(val if isinstance(val, str) else None)
    if not text:
        return None
    known = {
        "free": "Free",
        "plus": "Plus",
        "pro": "Pro",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
    }
    return known.get(text.lower(), text.replace("_", " ").title())


def _codex_window_kind(window: object, *, slot: str) -> str | None:
    mins = getattr(window, "window_duration_mins", None)
    if mins is None and isinstance(window, dict):
        mins = window.get("windowDurationMins", window.get("window_duration_mins"))
    if isinstance(mins, int) and not isinstance(mins, bool):
        if 200 <= mins <= 420:
            return "5h"
        if 8640 <= mins <= 12000:
            return "weekly"
        return None
    return "5h" if slot == "primary" else "weekly"


def _codex_quota_window(window: object, *, slot: str, ordinary_allowed: bool | None) -> tuple[str, QuotaWindow] | None:
    if window is None:
        return None
    kind = _codex_window_kind(window, slot=slot)
    if kind is None:
        return None
    raw_used = getattr(window, "used_percent", None)
    if raw_used is None and isinstance(window, dict):
        raw_used = window.get("usedPercent", window.get("used_percent"))
    if not isinstance(raw_used, (int, float)) or isinstance(raw_used, bool) or not isfinite(float(raw_used)):
        return None
    used = max(0.0, min(100.0, float(raw_used)))
    raw_resets = getattr(window, "resets_at", None)
    if raw_resets is None and isinstance(window, dict):
        raw_resets = window.get("resetsAt", window.get("resets_at"))
    resets_at = (
        float(raw_resets)
        if isinstance(raw_resets, (int, float))
        and not isinstance(raw_resets, bool)
        and isfinite(float(raw_resets))
        and float(raw_resets) > 0
        else None
    )
    status = (
        "rejected"
        if used >= 100.0 or (ordinary_allowed is False and used >= 99.0)
        else ("warning" if used >= 80.0 else "allowed")
    )
    label = "5h" if kind == "5h" else "7d"
    return kind, QuotaWindow(kind, label, used, resets_at=resets_at, status=status)


def _unwrap_root(value: object) -> object:
    return getattr(value, "root", value)


def _codex_snapshot_group(snapshot: object, *, default_name: str, ordinary_allowed: bool | None) -> QuotaGroup | None:
    snapshot = _unwrap_root(snapshot)
    if snapshot is None:
        return None
    raw_name = getattr(snapshot, "limit_name", None)
    if raw_name is None and isinstance(snapshot, dict):
        raw_name = snapshot.get("limitName", snapshot.get("limit_name"))
    name = _clean_text(raw_name if isinstance(raw_name, str) else None) or default_name
    primary = getattr(snapshot, "primary", None)
    if primary is None and isinstance(snapshot, dict):
        primary = snapshot.get("primary")
    secondary = getattr(snapshot, "secondary", None)
    if secondary is None and isinstance(snapshot, dict):
        secondary = snapshot.get("secondary")
    five_hour: QuotaWindow | None = None
    weekly: QuotaWindow | None = None
    for slot_name, win_obj in (("primary", primary), ("secondary", secondary)):
        parsed = _codex_quota_window(win_obj, slot=slot_name, ordinary_allowed=ordinary_allowed)
        if parsed is None:
            continue
        kind, quota_win = parsed
        if kind == "5h" and five_hour is None:
            five_hour = quota_win
        elif kind == "weekly" and weekly is None:
            weekly = quota_win
    if five_hour is None and weekly is None:
        return None
    return QuotaGroup(name=name, five_hour=five_hour, weekly=weekly)


def _parse_codex_quota(account_response: object, rate_limits_response: object) -> HarnessQuota | None:
    account = getattr(account_response, "account", None)
    if account is None and isinstance(account_response, dict):
        account = account_response.get("account")
    account = _unwrap_root(account)
    acc_type = getattr(account, "type", None)
    if acc_type is None and isinstance(account, dict):
        acc_type = account.get("type")
    if acc_type != "chatgpt":
        return None
    raw_plan = getattr(account, "plan_type", None)
    if raw_plan is None and isinstance(account, dict):
        raw_plan = account.get("planType", account.get("plan_type"))
    ordinary_allowed = getattr(rate_limits_response, "ordinary_usage_allowed", None)
    if ordinary_allowed is None and isinstance(rate_limits_response, dict):
        ordinary_allowed = rate_limits_response.get(
            "ordinaryUsageAllowed", rate_limits_response.get("ordinary_usage_allowed")
        )
    if type(ordinary_allowed) is not bool:
        ordinary_allowed = None

    rate_limits = getattr(rate_limits_response, "rate_limits", None)
    if rate_limits is None and isinstance(rate_limits_response, dict):
        rate_limits = rate_limits_response.get("rateLimits", rate_limits_response.get("rate_limits"))
    if raw_plan is None and rate_limits is not None:
        raw_plan = getattr(rate_limits, "plan_type", None)
    plan = _format_codex_plan(raw_plan)

    groups: list[QuotaGroup] = []
    seen_signatures: set[tuple[str, float | None, float | None, float | None, float | None]] = set()

    def _add_group(grp: QuotaGroup | None) -> None:
        if grp is None:
            return
        sig = (
            grp.name.lower(),
            round(grp.five_hour.used_percent, 2) if grp.five_hour else None,
            grp.five_hour.resets_at if grp.five_hour else None,
            round(grp.weekly.used_percent, 2) if grp.weekly else None,
            grp.weekly.resets_at if grp.weekly else None,
        )
        if sig not in seen_signatures:
            seen_signatures.add(sig)
            groups.append(grp)

    _add_group(_codex_snapshot_group(rate_limits, default_name="Codex", ordinary_allowed=ordinary_allowed))
    by_id = getattr(rate_limits_response, "rate_limits_by_limit_id", None)
    if by_id is None and isinstance(rate_limits_response, dict):
        by_id = rate_limits_response.get("rateLimitsByLimitId", rate_limits_response.get("rate_limits_by_limit_id"))
    if isinstance(by_id, dict):
        for limit_id, snap in by_id.items():
            fallback = _clean_text(limit_id if isinstance(limit_id, str) else None) or "Codex"
            _add_group(_codex_snapshot_group(snap, default_name=fallback, ordinary_allowed=ordinary_allowed))
    if not groups:
        return None
    return HarnessQuota(harness="codex", title="Codex", plan=plan, groups=tuple(groups))


async def discover_quota(workspace: Path) -> HarnessQuota | None:
    """Query Codex's ChatGPT account rate-limit windows when signed in via OAuth."""
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import GetAccountRateLimitsResponse, GetAccountResponse
    from openai_codex.types import JsonObject
    from pydantic import ValidationError

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        raise CodexError("Unexpected server request during Codex quota discovery")

    client = CodexClient(
        CodexConfig(
            cwd=str(workspace) if workspace.is_dir() else str(Path.cwd()),
            config_overrides=(
                'approval_policy="never"',
                'sandbox_mode="read-only"',
                "features.hooks=false",
                "features.plugins=false",
                "mcp_servers={}",
            ),
        ),
        approval_handler=refuse_request,
    )
    start = asyncio.create_task(asyncio.to_thread(client.start))
    try:
        await asyncio.shield(start)
        await asyncio.to_thread(client.initialize)
        account_params: JsonObject = {"refreshToken": False}
        account_resp = await asyncio.to_thread(
            client.request,
            "account/read",
            account_params,
            response_model=GetAccountResponse,
        )
        unwrapped_account = _unwrap_root(account_resp.account)
        acc_type = (
            unwrapped_account.get("type")
            if isinstance(unwrapped_account, dict)
            else getattr(unwrapped_account, "type", None)
        )
        if acc_type != "chatgpt":
            return None
        plan_raw = (
            unwrapped_account.get("planType", unwrapped_account.get("plan_type"))
            if isinstance(unwrapped_account, dict)
            else (getattr(unwrapped_account, "plan_type", None) or getattr(unwrapped_account, "planType", None))
        )
        plan_val = getattr(plan_raw, "value", plan_raw)
        plan = _format_codex_plan(plan_val)
        try:
            rate_limits_resp = await asyncio.to_thread(
                client.request,
                "account/rateLimits/read",
                None,
                response_model=GetAccountRateLimitsResponse,
            )
        except (CodexError, ValidationError, OSError, TimeoutError, asyncio.TimeoutError):
            return HarnessQuota(harness="codex", title="Codex", plan=plan, groups=())
        parsed = _parse_codex_quota(account_resp, rate_limits_resp)
        return parsed if parsed is not None else HarnessQuota(harness="codex", title="Codex", plan=plan, groups=())
    except (TimeoutError, asyncio.TimeoutError):
        return HarnessQuota(harness="codex", title="Codex", groups=())
    except (CodexError, ValidationError, OSError):
        return None
    finally:
        try:
            await asyncio.gather(start, return_exceptions=True)
        finally:
            await asyncio.to_thread(client.close)
