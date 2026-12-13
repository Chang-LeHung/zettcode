"""Discover installed external harness catalogs without loading their adapters."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib.metadata import EntryPoint, entry_points
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from unicodedata import category

from zettcode.harness import (
    HARNESS_ID_MAX,
    ApprovalCapability,
    Capabilities,
    Harness,
    HarnessDescriptor,
    HarnessModel,
    HarnessRegistration,
    HarnessUnavailable,
)
from zettcode.wire import HARNESS_ZETTCODE

ENTRY_POINT_GROUP = "zettcode.harnesses"
_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_LOG = logging.getLogger(__name__)
_MODEL_DISCOVERY_TIMEOUT = 8.0


@dataclass(frozen=True, slots=True)
class ExternalBackend:
    descriptor: HarnessDescriptor
    factory: Callable[[], Harness]
    model_discovery: Callable[[Path], Awaitable[tuple[HarnessModel, ...]]] | None = None

    async def discover_models(self, workspace: Path) -> tuple[tuple[HarnessModel, ...], bool]:
        """Return the catalog and whether an optional probe fell back to static models."""
        if self.model_discovery is None:
            return self.descriptor.models, False
        try:
            models = await asyncio.wait_for(self.model_discovery(workspace), _MODEL_DISCOVERY_TIMEOUT)
            if models and _valid_models(models):
                return models, False
            _LOG.debug("Model discovery returned no usable models for harness %s", self.descriptor.id)
        except Exception:  # noqa: BLE001 - discovery is optional; never log vendor metadata or errors
            _LOG.debug("Model discovery failed for harness %s", self.descriptor.id)
        return self.descriptor.models, True

    @property
    def title(self) -> str:
        return self.descriptor.title

    def load(self) -> Harness:
        """Load an adapter only for a session that is about to run."""
        try:
            adapter = self.factory()
            if not isinstance(adapter, Harness) or (adapter.id, adapter.title, adapter.capabilities) != (
                self.descriptor.id,
                self.title,
                self.descriptor.capabilities,
            ):
                raise TypeError("adapter does not match its harness descriptor")
            return adapter
        except HarnessUnavailable:
            raise
        except Exception as error:
            raise HarnessUnavailable("unavailable", f"{self.title} adapter could not load: {error}") from error


def _positive_timeout(value: object) -> bool:
    return type(value) in (int, float) and isinstance(value, (int, float)) and isfinite(value) and value > 0


def _descriptor_matches(descriptor: HarnessDescriptor, name: str) -> bool:
    if not isinstance(descriptor, HarnessDescriptor) or descriptor.id != name:
        return False
    capabilities = descriptor.capabilities
    if (
        not isinstance(descriptor.title, str)
        or not descriptor.title.strip()
        or not isinstance(capabilities, Capabilities)
        or type(capabilities.resume) is not bool
        or type(capabilities.select_model) is not bool
        or type(capabilities.operator_approval) is not bool
        or type(capabilities.user_questions) is not bool
        or any(
            type(flag) is not bool
            for flag in (
                capabilities.select_effort,
                capabilities.open_effort,
                capabilities.bound_effort,
                capabilities.daemon_read_only,
                capabilities.daemon_workspace_write,
                capabilities.daemon_plan,
                capabilities.daemon_messaging,
                capabilities.text_only,
                capabilities.daemon_posix_only,
                capabilities.resume_after_first_turn,
                capabilities.foreground_interrupt,
                capabilities.foreground_workspace_write,
                capabilities.foreground_plan,
                capabilities.foreground_broker,
            )
        )
        or (capabilities.interrupt_timeout is not None and not _positive_timeout(capabilities.interrupt_timeout))
        or (
            capabilities.foreground_approval is not None
            and not isinstance(capabilities.foreground_approval, ApprovalCapability)
        )
        or not _positive_timeout(descriptor.startup_timeout)
        or (capabilities.bound_effort and not (capabilities.open_effort and capabilities.resume))
        or (descriptor.models and not capabilities.select_model)
    ):
        return False
    return _valid_models(descriptor.models)


def _valid_models(models: object) -> bool:
    if not isinstance(models, tuple):
        return False
    # Catalog labels are drawn in the terminal; do not trust control or format characters.
    seen: set[str] = set()
    for model in models:
        if (
            not isinstance(model, HarnessModel)
            or not isinstance(model.id, str)
            or not model.id
            or ":" in model.id
            or any(character.isspace() or category(character).startswith("C") for character in model.id)
            or model.id in seen
            or not isinstance(model.label, str)
            or not model.label.strip()
            or any(category(character).startswith("C") for character in model.label)
        ):
            return False
        seen.add(model.id)
    return True


def discover_harnesses(points: Iterable[EntryPoint]) -> dict[str, ExternalBackend]:
    """Ignore unusable registrations. Reject all claimants to a duplicate ID, even if one is broken."""
    by_name: dict[str, list[EntryPoint]] = {}
    for point in points:
        if point.group == ENTRY_POINT_GROUP:
            by_name.setdefault(point.name, []).append(point)
    found: dict[str, ExternalBackend] = {}
    for name, candidates in sorted(by_name.items()):
        if name == HARNESS_ZETTCODE or len(name) > HARNESS_ID_MAX or not _ID.fullmatch(name) or len(candidates) != 1:
            _LOG.warning("Ignoring reserved, invalid or duplicate harness entry point: %r", name)
            continue
        try:
            registration = candidates[0].load()
            if (
                not isinstance(registration, HarnessRegistration)
                or not callable(registration.factory)
                or not _descriptor_matches(registration.descriptor, name)
                or (
                    registration.discover_models is not None
                    and (
                        not callable(registration.discover_models)
                        or not registration.descriptor.capabilities.select_model
                    )
                )
            ):
                raise TypeError("invalid harness registration")
            found[name] = ExternalBackend(registration.descriptor, registration.factory, registration.discover_models)
        except Exception as error:  # noqa: BLE001 - one broken package must not hide the other catalogs
            _LOG.warning("Ignoring unusable harness entry point %r: %s", name, error)
    return found


@cache
def external_backends() -> Mapping[str, ExternalBackend]:
    """Installed harnesses, in stable ID order, for the lifetime of this process."""
    return MappingProxyType(discover_harnesses(entry_points(group=ENTRY_POINT_GROUP)))


def harness_ids() -> tuple[str, ...]:
    """Actionable harness IDs for daemon spawn and run."""
    return (HARNESS_ZETTCODE, *external_backends())


def external_harness_title(value: object) -> str:
    """Display the catalog title, or the stored ID if the plugin is not installed."""
    if not isinstance(value, str) or not value or value == HARNESS_ZETTCODE:
        return ""
    backend = external_backends().get(value)
    return backend.title if backend else value
