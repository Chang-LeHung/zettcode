"""Validate and adapt reasoning effort between ZettCode's canonical scale and external harnesses."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unicodedata import category

from zettcode.harness import Conversation, EffortOption, EffortOptions, Harness, HarnessUnavailable, OpenOptions

from .errors import ConfigurationError

#: ZettCode's canonical 8-tier reasoning effort scale, ordered cheapest to highest.
CANONICAL_EFFORTS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

#: Standard descriptions matching ZettCode's native ``EFFORT_NOTES`` when a vendor supplies no custom note.
CANONICAL_EFFORT_NOTES: dict[str, str] = {
    "off": "no deliberate reasoning",
    "minimal": "a token of thought, fastest",
    "low": "quick answers",
    "medium": "the default balance",
    "high": "more thought on hard problems",
    "xhigh": "a long think on hard problems",
    "max": "the highest budget the provider takes",
    "ultra": "above max; a provider maps it down when it must",
}

#: Vendor wire spellings normalized onto ZettCode's canonical effort names.
_VENDOR_TO_CANONICAL: dict[str, str] = {
    "off": "off",
    "none": "off",
    "disabled": "off",
    "minimal": "minimal",
    "min": "minimal",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "very_high": "xhigh",
    "very-high": "xhigh",
    "max": "max",
    "maximum": "max",
    "ultra": "ultra",
}


def canonical_effort_name(vendor_id: str) -> str:
    """Return ZettCode's canonical tier name for ``vendor_id``, or ``vendor_id`` unchanged if custom."""
    return _VENDOR_TO_CANONICAL.get(vendor_id.strip().lower(), vendor_id)


@dataclass(frozen=True, slots=True)
class AdaptedEffortOptions:
    """ZettCode-adapted effort tiers for one external model, with bidirectional vendor ID maps."""

    levels: tuple[str, ...]
    current: str | None
    notes: dict[str, str]
    to_vendor: dict[str, str]
    to_canonical: dict[str, str]


def adapt_effort_options(raw: EffortOptions) -> AdaptedEffortOptions:
    """Map provider ``EffortOptions`` onto ZettCode's canonical scale while preserving custom vendor tiers."""
    canonical_rank = {name: idx for idx, name in enumerate(CANONICAL_EFFORTS)}
    canonical_entries: list[tuple[int, str, str, str]] = []
    custom_entries: list[tuple[str, str, str]] = []
    to_vendor: dict[str, str] = {}
    to_canonical: dict[str, str] = {}
    notes: dict[str, str] = {}

    for opt in raw.options:
        mapped = canonical_effort_name(opt.id)
        # If two vendor IDs collide onto the same canonical bucket, keep the first in canonical and the second raw.
        ui_name = mapped if mapped not in to_vendor else opt.id
        to_vendor[ui_name] = opt.id
        to_canonical[opt.id] = ui_name
        note = opt.description.strip() or CANONICAL_EFFORT_NOTES.get(ui_name, "")
        notes[ui_name] = note
        rank = canonical_rank.get(ui_name)
        if rank is not None:
            canonical_entries.append((rank, ui_name, opt.id, note))
        else:
            custom_entries.append((ui_name, opt.id, note))

    canonical_entries.sort(key=lambda item: item[0])
    levels = tuple([*(item[1] for item in canonical_entries), *(item[0] for item in custom_entries)])
    current_ui = to_canonical.get(raw.current, canonical_effort_name(raw.current)) if raw.current is not None else None
    if current_ui is not None and current_ui not in to_vendor:
        current_ui = None
    return AdaptedEffortOptions(
        levels=levels,
        current=current_ui,
        notes=notes,
        to_vendor=to_vendor,
        to_canonical=to_canonical,
    )


def resolve_requested_effort(requested: str, adapted: AdaptedEffortOptions) -> tuple[str, str, bool]:
    """Resolve a user-requested effort string to ``(ui_level, vendor_id, was_clamped)``.

    * Exact UI level match (e.g. ``"off"``, ``"high"``, or custom ``"medium-high"``) -> exact ``vendor_id``.
    * Exact raw vendor wire ID match (e.g. ``"none"`` for Codex ``"off"``) -> mapped ``(ui_level, vendor_id)``.
    * Another canonical ZettCode tier (e.g. ``"ultra"`` or ``"xhigh"`` on a model supporting ``low..high``) ->
      clamped to the nearest canonical tier supported by this model (tie-breaking toward the lower tier).
    * Any unknown/non-canonical token not offered by the vendor -> raises :class:`ConfigurationError`.
    """
    cleaned = requested.strip()
    if not cleaned or not valid_effort_id(cleaned):
        raise ConfigurationError("Invalid reasoning effort ID")
    if not adapted.levels:
        raise ConfigurationError("This model does not support selecting reasoning effort")

    if cleaned in adapted.to_vendor:
        return cleaned, adapted.to_vendor[cleaned], False
    lowered = cleaned.lower()
    if lowered in adapted.to_vendor:
        return lowered, adapted.to_vendor[lowered], False
    if cleaned in adapted.to_canonical:
        ui = adapted.to_canonical[cleaned]
        return ui, cleaned, False
    if lowered in adapted.to_canonical:
        ui = adapted.to_canonical[lowered]
        return ui, lowered, False

    normalized = _VENDOR_TO_CANONICAL.get(lowered)
    if normalized is not None:
        if normalized in adapted.to_vendor:
            return normalized, adapted.to_vendor[normalized], False
        available_canonical = [lvl for lvl in adapted.levels if lvl in CANONICAL_EFFORTS]
        if available_canonical:
            target_idx = CANONICAL_EFFORTS.index(normalized)
            nearest = min(
                available_canonical,
                key=lambda lvl: (abs(CANONICAL_EFFORTS.index(lvl) - target_idx), CANONICAL_EFFORTS.index(lvl)),
            )
            return nearest, adapted.to_vendor[nearest], True

    choices = ", ".join(adapted.levels)
    raise ConfigurationError(f"Unsupported reasoning effort {cleaned!r}; supported levels: {choices}")


def clamp_effort_for_model(
    current_effort: str | None, adapted: AdaptedEffortOptions
) -> tuple[str | None, str | None, bool]:
    """Adapt an existing session effort to a newly selected model's ``AdaptedEffortOptions``.

    Returns ``(ui_level, vendor_id, changed)``. When the new model offers no efforts at all,
    clears the effort to ``(None, None, True)``.
    """
    if current_effort is None or not current_effort.strip():
        return None, None, False
    if not adapted.levels:
        return None, None, True
    try:
        ui_level, vendor_id, clamped = resolve_requested_effort(current_effort, adapted)
    except ConfigurationError:
        # Previous effort was a custom vendor-specific token not present on the new model; fall back to default.
        fallback_ui = adapted.current
        fallback_vendor = adapted.to_vendor.get(fallback_ui) if fallback_ui is not None else None
        return fallback_ui, fallback_vendor, True
    previous_ui = adapted.to_canonical.get(current_effort, canonical_effort_name(current_effort))
    return ui_level, vendor_id, clamped or (ui_level != previous_ui)


def valid_effort_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 64
        and not any(char.isspace() or category(char).startswith("C") for char in value)
    )


async def discover_effort(adapter: Harness, options: OpenOptions, timeout: float) -> EffortOptions:
    if not adapter.capabilities.select_effort:
        raise ConfigurationError(f"{adapter.title} does not support selecting reasoning effort")
    require_effort(adapter, options.effort)
    try:
        result = await asyncio.wait_for(adapter.effort_options(options), timeout)
    except asyncio.TimeoutError as error:
        raise ConfigurationError(f"{adapter.title} did not return reasoning effort options in time") from error
    except HarnessUnavailable as error:
        raise ConfigurationError(str(error)) from error
    return _validate(adapter, options, result)


async def open_bound_effort(adapter: Harness, options: OpenOptions, timeout: float) -> tuple[str, EffortOptions]:
    """Confirm on the actual vendor handle and require clean close before the host saves anything."""
    require_effort(adapter, options.effort)

    async def open_and_close() -> tuple[str, EffortOptions]:
        async with adapter.open(options) as conversation:
            handle = conversation.resume_handle
            if (
                not isinstance(handle, str)
                or not handle.strip()
                or (options.resuming and handle != options.resume_handle)
            ):
                raise ConfigurationError(f"{adapter.title} did not open the expected vendor conversation")
            if conversation.confirmed_model != options.model:
                raise ConfigurationError(f"{adapter.title} did not confirm model {options.model!r}")
            confirm_open_effort(adapter, conversation, options.effort)
            return handle, _validate(adapter, options, conversation.efforts)

    try:
        return await asyncio.wait_for(open_and_close(), timeout)
    except asyncio.TimeoutError as error:
        raise ConfigurationError(f"{adapter.title} did not return reasoning effort options in time") from error
    except HarnessUnavailable as error:
        raise ConfigurationError(str(error)) from error


def _validate(adapter: Harness, options: OpenOptions, result: EffortOptions) -> EffortOptions:
    if not isinstance(result, EffortOptions) or not isinstance(result.options, tuple):
        raise ConfigurationError(f"{adapter.title} returned invalid reasoning effort options")
    seen: set[str] = set()
    for item in result.options:
        if (
            not isinstance(item, EffortOption)
            or not valid_effort_id(item.id)
            or item.id in seen
            or not isinstance(item.description, str)
            or len(item.description) > 500
            or any(category(char).startswith("C") for char in item.description)
        ):
            raise ConfigurationError(f"{adapter.title} returned invalid reasoning effort options")
        seen.add(item.id)
    if result.current is not None and (not valid_effort_id(result.current) or result.current not in seen):
        raise ConfigurationError(f"{adapter.title} returned an invalid effective reasoning effort")
    if options.effort is not None and result.current != options.effort:
        raise ConfigurationError(f"{adapter.title} did not confirm reasoning effort {options.effort!r}")
    return result


def require_effort(adapter: Harness, effort: str | None) -> None:
    if effort is not None:
        if not (adapter.capabilities.select_effort or adapter.capabilities.open_effort):
            raise ConfigurationError(f"{adapter.title} does not support selecting reasoning effort")
        if not valid_effort_id(effort):
            raise ConfigurationError("Invalid reasoning effort ID")


def confirm_open_effort(adapter: Harness, conversation: Conversation, effort: str | None) -> None:
    if effort is not None and conversation.confirmed_effort != effort:
        raise ConfigurationError(f"{adapter.title} did not confirm reasoning effort {effort!r}")
