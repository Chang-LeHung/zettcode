"""Validate effort at the external harness boundary, without interpreting vendor IDs."""

from __future__ import annotations

import asyncio
from unicodedata import category

from zettcode.harness import Conversation, EffortOption, EffortOptions, Harness, HarnessUnavailable, OpenOptions

from .errors import ConfigurationError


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
