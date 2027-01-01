"""Discover installed external harness catalogs without loading their adapters."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib.metadata import EntryPoint, entry_points
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from unicodedata import category

from zettcode.daemon import HARNESS_AGY
from zettcode.harness import (
    HARNESS_ID_MAX,
    ApprovalCapability,
    Capabilities,
    EffortOption,
    Harness,
    HarnessCatalog,
    HarnessCommand,
    HarnessDescriptor,
    HarnessInputCatalog,
    HarnessMention,
    HarnessModel,
    HarnessQuota,
    HarnessRegistration,
    HarnessUnavailable,
    QuotaGroup,
    QuotaWindow,
)
from zettcode.wire import HARNESS_ZETTCODE

from .harness_cache import cached_discover_catalog, cached_discover_models

ENTRY_POINT_GROUP = "zettcode.harnesses"
_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_LOG = logging.getLogger(__name__)
_MODEL_DISCOVERY_TIMEOUT = 8.0
_INPUT_DISCOVERY_TIMEOUT = 8.0
_QUOTA_DISCOVERY_TIMEOUT = 7.0


@dataclass(frozen=True, slots=True)
class ExternalBackend:
    """Installed harness descriptor plus lazy adapter factory and optional discovery hooks.

    When ``catalog_discovery`` is set, :meth:`discover_catalog` (and foreground catalog discovery)
    prefer the single-probe ``catalog_discovery`` hook over separate ``model_discovery`` /
    ``input_discovery`` calls. Callers replacing only ``model_discovery`` on an installed backend
    (e.g. via ``dataclasses.replace``) should also pass ``catalog_discovery=None``.
    """

    descriptor: HarnessDescriptor
    factory: Callable[[], Harness]
    model_discovery: Callable[[Path], Awaitable[tuple[HarnessModel, ...]]] | None = None
    input_discovery: Callable[[Path], Awaitable[HarnessInputCatalog]] | None = None
    catalog_discovery: Callable[[Path], Awaitable[HarnessCatalog]] | None = None
    quota_discovery: Callable[[Path], Awaitable[HarnessQuota | None]] | None = None

    async def discover_catalog(
        self,
        workspace: Path,
        *,
        force_refresh: bool = False,
        await_input: bool = False,
    ) -> tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]:
        """Discover models and input catalog in a single probe when the adapter supports it."""
        static_input = HarnessInputCatalog(commands=self.descriptor.commands)
        if self.catalog_discovery is None:
            (models, fallback), discovered_input = await asyncio.gather(
                self.discover_models(workspace, force_refresh=force_refresh),
                self.discover_input(workspace),
            )
            return models, fallback, discovered_input
        discovery = self.catalog_discovery

        async def _probe() -> tuple[tuple[HarnessModel, ...], bool, HarnessInputCatalog]:
            try:
                timeout = max(_MODEL_DISCOVERY_TIMEOUT, _INPUT_DISCOVERY_TIMEOUT, self.descriptor.startup_timeout)
                catalog = await asyncio.wait_for(discovery(workspace), timeout)
                if isinstance(catalog, HarnessCatalog):
                    models = catalog.models
                    valid_models = bool(models) and _valid_models(models)
                    resolved_models = models if valid_models else self.descriptor.models
                    fallback = not valid_models
                    if isinstance(catalog.input, HarnessInputCatalog):
                        commands = sanitize_commands((*self.descriptor.commands, *catalog.input.commands))
                        mentions = sanitize_mentions(catalog.input.mentions)
                        resolved_input = HarnessInputCatalog(commands=commands, mentions=mentions)
                    else:
                        resolved_input = static_input
                    return resolved_models, fallback, resolved_input
                _LOG.debug("Catalog discovery returned unusable payload for harness %s", self.descriptor.id)
            except Exception:  # noqa: BLE001 - discovery is optional; never log vendor metadata or errors
                _LOG.debug("Catalog discovery failed for harness %s", self.descriptor.id)
            return self.descriptor.models, True, static_input

        return await cached_discover_catalog(
            self.descriptor.id,
            discovery,
            workspace,
            static_input,
            _probe,
            force_refresh=force_refresh,
            await_input=await_input,
        )

    async def discover_models(
        self, workspace: Path, *, force_refresh: bool = False
    ) -> tuple[tuple[HarnessModel, ...], bool]:
        """Return the catalog and whether an optional probe fell back to static models."""
        if self.model_discovery is None:
            return self.descriptor.models, False
        discovery = self.model_discovery

        async def _probe() -> tuple[tuple[HarnessModel, ...], bool]:
            try:
                timeout = max(_MODEL_DISCOVERY_TIMEOUT, self.descriptor.startup_timeout)
                models = await asyncio.wait_for(discovery(workspace), timeout)
                if models and _valid_models(models):
                    return models, False
                _LOG.debug("Model discovery returned no usable models for harness %s", self.descriptor.id)
            except Exception:  # noqa: BLE001 - discovery is optional; never log vendor metadata or errors
                _LOG.debug("Model discovery failed for harness %s", self.descriptor.id)
            return self.descriptor.models, True

        return await cached_discover_models(
            self.descriptor.id,
            discovery,
            _probe,
            force_refresh=force_refresh,
        )

    async def discover_input(self, workspace: Path) -> HarnessInputCatalog:
        """Return slash commands and ``@`` mentions for this harness, falling back to static commands."""
        static = HarnessInputCatalog(commands=self.descriptor.commands)
        if self.input_discovery is None:
            return static
        try:
            timeout = max(_INPUT_DISCOVERY_TIMEOUT, self.descriptor.startup_timeout)
            discovered = await asyncio.wait_for(self.input_discovery(workspace), timeout)
            if isinstance(discovered, HarnessInputCatalog):
                commands = sanitize_commands((*self.descriptor.commands, *discovered.commands))
                mentions = sanitize_mentions(discovered.mentions)
                return HarnessInputCatalog(commands=commands, mentions=mentions)
            _LOG.debug("Input discovery returned unusable catalog for harness %s", self.descriptor.id)
        except Exception:  # noqa: BLE001 - discovery is optional; never log vendor metadata or errors
            _LOG.debug("Input discovery failed for harness %s", self.descriptor.id)
        return static

    async def discover_quota(self, workspace: Path) -> HarnessQuota | None:
        """Return sanitized 5h/weekly account quota when logged in, or ``None`` when unavailable."""
        if self.quota_discovery is None:
            return None
        try:
            quota = await asyncio.wait_for(self.quota_discovery(workspace), _QUOTA_DISCOVERY_TIMEOUT)
            return sanitize_quota(quota, harness_id=self.descriptor.id, default_title=self.descriptor.title)
        except Exception:  # noqa: BLE001 - quota discovery is optional and never fatal
            _LOG.debug("Quota discovery failed for harness %s", self.descriptor.id)
            return None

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
        or _has_control(descriptor.title)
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
                capabilities.foreground_resume_tools,
                capabilities.foreground_preview,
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
    return _valid_models(descriptor.models) and _valid_commands(descriptor.commands)


def _has_control(text: str) -> bool:
    return any(category(character).startswith("C") for character in text)


def _valid_command(command: object) -> bool:
    return (
        isinstance(command, HarnessCommand)
        and isinstance(command.name, str)
        and len(command.name) >= 2
        and command.name.startswith("/")
        and not any(character.isspace() or category(character).startswith("C") for character in command.name)
        and isinstance(command.description, str)
        and not _has_control(command.description)
        and isinstance(command.hint, str)
        and not _has_control(command.hint)
    )


def _valid_commands(commands: object) -> bool:
    if not isinstance(commands, tuple):
        return False
    seen: set[str] = set()
    for command in commands:
        if not _valid_command(command) or command.name in seen:
            return False
        seen.add(command.name)
    return True


def sanitize_commands(commands: Iterable[object]) -> tuple[HarnessCommand, ...]:
    """Keep valid, deduplicated harness commands safe to render in a terminal."""
    found: dict[str, HarnessCommand] = {}
    for command in commands:
        if _valid_command(command):
            assert isinstance(command, HarnessCommand)
            found.setdefault(command.name, command)
    return tuple(found.values())


def _valid_mention(mention: object) -> bool:
    return (
        isinstance(mention, HarnessMention)
        and isinstance(mention.token, str)
        and len(mention.token) >= 2
        and mention.token.startswith("@")
        and not any(character.isspace() or category(character).startswith("C") for character in mention.token)
        and isinstance(mention.description, str)
        and not _has_control(mention.description)
        and isinstance(mention.kind, str)
        and bool(mention.kind.strip())
        and not _has_control(mention.kind)
    )


def sanitize_mentions(mentions: Iterable[object]) -> tuple[HarnessMention, ...]:
    """Keep valid, deduplicated harness mentions safe to render in a terminal."""
    found: dict[str, HarnessMention] = {}
    for mention in mentions:
        if _valid_mention(mention):
            assert isinstance(mention, HarnessMention)
            found.setdefault(mention.token, mention)
    return tuple(found.values())


def _sanitize_quota_window(window: object, *, expected_key: str, default_label: str) -> QuotaWindow | None:
    if not isinstance(window, QuotaWindow):
        return None
    if (
        not isinstance(window.used_percent, (int, float))
        or isinstance(window.used_percent, bool)
        or not isfinite(float(window.used_percent))
    ):
        return None
    used = max(0.0, min(100.0, float(window.used_percent)))
    label = (
        window.label.strip()
        if isinstance(window.label, str) and window.label.strip() and not _has_control(window.label)
        else default_label
    )
    resets_at = (
        float(window.resets_at)
        if isinstance(window.resets_at, (int, float))
        and not isinstance(window.resets_at, bool)
        and isfinite(float(window.resets_at))
        and float(window.resets_at) > 0
        else None
    )
    status = (
        window.status.strip()
        if isinstance(window.status, str) and window.status.strip() and not _has_control(window.status)
        else None
    )
    return QuotaWindow(expected_key, label[:16], used, resets_at=resets_at, status=status)


def sanitize_quota(quota: object, *, harness_id: str, default_title: str) -> HarnessQuota | None:
    """Keep only terminal-safe, finite quota windows for ``harness_id``."""
    if not isinstance(quota, HarnessQuota) or quota.harness != harness_id:
        return None
    title = (
        quota.title.strip()
        if isinstance(quota.title, str) and quota.title.strip() and not _has_control(quota.title)
        else default_title
    )
    plan = (
        quota.plan.strip()[:40]
        if isinstance(quota.plan, str) and quota.plan.strip() and not _has_control(quota.plan)
        else None
    )
    if not isinstance(quota.groups, tuple):
        return None
    groups: list[QuotaGroup] = []
    for group in quota.groups:
        if not isinstance(group, QuotaGroup):
            continue
        name = (
            group.name.strip()[:64]
            if isinstance(group.name, str) and group.name.strip() and not _has_control(group.name)
            else title
        )
        five_h = _sanitize_quota_window(group.five_hour, expected_key="5h", default_label="5h")
        weekly = _sanitize_quota_window(group.weekly, expected_key="weekly", default_label="7d")
        if five_h is not None or weekly is not None:
            groups.append(QuotaGroup(name=name, five_hour=five_h, weekly=weekly))
    return HarnessQuota(harness=harness_id, title=title, plan=plan, groups=tuple(groups))


def _valid_effort_options(efforts: object, default_effort: object) -> bool:
    if not isinstance(efforts, tuple):
        return False
    seen: set[str] = set()
    for item in efforts:
        if (
            not isinstance(item, EffortOption)
            or not isinstance(item.id, str)
            or not (0 < len(item.id) <= 64)
            or any(character.isspace() or category(character).startswith("C") for character in item.id)
            or item.id in seen
            or not isinstance(item.description, str)
            or len(item.description) > 500
            or _has_control(item.description)
        ):
            return False
        seen.add(item.id)
    return default_effort is None or (isinstance(default_effort, str) and default_effort in seen)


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
            or not _valid_effort_options(model.efforts, model.default_effort)
            or (model.supports_effort is not None and type(model.supports_effort) is not bool)
            or (model.supports_effort is False and bool(model.efforts))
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
                or (registration.discover_input is not None and not callable(registration.discover_input))
                or (
                    registration.discover_catalog is not None
                    and (
                        not callable(registration.discover_catalog)
                        or not registration.descriptor.capabilities.select_model
                    )
                )
                or (registration.discover_quota is not None and not callable(registration.discover_quota))
            ):
                raise TypeError("invalid harness registration")
            found[name] = ExternalBackend(
                registration.descriptor,
                registration.factory,
                registration.discover_models,
                registration.discover_input,
                registration.discover_catalog,
                registration.discover_quota,
            )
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


def _platform_name(platform: str | None) -> str:
    return os.name if platform is None else platform


def daemon_supported(capabilities: Capabilities, *, platform: str | None = None) -> bool:
    """Return whether this platform can host a daemon of a harness with these capabilities."""
    current = _platform_name(platform)
    return not (
        (capabilities.daemon_posix_only and current != "posix") or (capabilities.daemon_read_only and current == "nt")
    )


def daemon_modes(harness: str, capabilities: Capabilities) -> tuple[str, ...]:
    """Return the daemon permissions this adapter accepts, whatever the host platform."""
    read_only = capabilities.daemon_read_only
    supports_auto = capabilities.operator_approval and capabilities.interrupt_timeout is not None
    if harness == HARNESS_AGY:
        return ("auto",) if supports_auto and not read_only else ()
    modes: list[str] = ["read-only"] if read_only else ["deny"]
    if not read_only and supports_auto:
        modes.append("auto")
    if capabilities.daemon_workspace_write:
        modes.append("workspace-write")
    return tuple(modes)


def translate_external_permission(
    permission: str | None,
    *,
    harness: str,
    capabilities: Capabilities | None = None,
) -> tuple[str | None, bool]:
    """Translate a ZettCode permission level (``full``, ``safe``/``sandbox``, ``ask``, ``deny``) or vendor mode
    into ``(vendor_mode, auto_approve)`` for ``harness``.

    - ``full`` maps to the harness's interactive auto/sandbox mode (``auto`` or ``workspace-write``) with
      ``auto_approve=True``, so the host directly intercepts and approves vendor ``ApprovalRequest`` escalations.
    - ``safe`` / ``sandbox`` maps to ``auto`` (Claude Code / AGY) or ``workspace-write`` (Codex) with
      ``auto_approve=False`` so escalations still prompt the user.
    - ``ask`` maps to the harness's interactive mode (``auto`` / ``workspace-write``) with ``auto_approve=False``.
    - ``deny`` maps to ``deny`` (Claude Code) or ``read-only`` (Codex), or ``None`` when unsupported (AGY).
    - Vendor-native modes (``auto``, ``workspace-write``, ``read-only``) pass through unchanged.
    """
    if capabilities is None:
        installed = external_backends().get(harness)
        if installed is None:
            return None, False
        capabilities = installed.descriptor.capabilities
    modes = daemon_modes(harness, capabilities)
    if not modes:
        return None, False
    cleaned = (permission or "").strip().lower()
    if cleaned in modes:
        return cleaned, False
    interactive = "auto" if "auto" in modes else "workspace-write" if "workspace-write" in modes else None
    if cleaned == "full":
        return (interactive, True) if interactive is not None else (None, False)
    if cleaned in ("safe", "sandbox", "ask"):
        return (interactive, False) if interactive is not None else (None, False)
    if cleaned == "deny":
        if "deny" in modes:
            return "deny", False
        if "read-only" in modes:
            return "read-only", False
        return None, False
    return None, False


def daemon_permissions(
    harness: str, capabilities: Capabilities | None = None, *, platform: str | None = None
) -> tuple[str, ...]:
    """Return the daemon permissions an external harness accepts on this platform, in a stable order.

    ``capabilities`` defaults to the installed descriptor of ``harness``. A harness that is not installed, or
    that this platform cannot host a daemon for (a POSIX-only or read-only adapter on Windows), accepts none.
    """
    if capabilities is None:
        installed = external_backends().get(harness)
        if installed is None:
            return ()
        capabilities = installed.descriptor.capabilities
    if not daemon_supported(capabilities, platform=platform):
        return ()
    return daemon_modes(harness, capabilities)


def daemon_default_permission(
    harness: str, capabilities: Capabilities | None = None, *, platform: str | None = None
) -> str | None:
    """Return the permission a new daemon of this harness is offered here, or ``None`` when none can run here.

    Follows the daemon layer's default for a new daemon: Codex starts in ``workspace-write`` where POSIX can
    enforce it, an adapter that supports operator approval starts in ``auto`` (Claude Code Auto, AGY's only
    mode), and one with no ``auto`` mode starts in the first mode it accepts. That is what a new daemon is
    offered here and what the gateway's New bot form shows as its default.
    """
    if capabilities is None:
        installed = external_backends().get(harness)
        if installed is None:
            return None
        capabilities = installed.descriptor.capabilities
    current = _platform_name(platform)
    modes = daemon_permissions(harness, capabilities, platform=current)
    if not modes:
        return None
    if harness == "codex" and current == "posix" and "workspace-write" in modes:
        return "workspace-write"
    if "auto" in modes:
        return "auto"
    return modes[0]


def external_model_display(harness: str, model: str) -> tuple[str, str]:
    """Return ``(harness_title, model_label)`` for a saved external harness binding."""
    backend = external_backends().get(harness)
    if backend is None:
        return harness, model
    if backend.model_discovery is not None or backend.catalog_discovery is not None:
        from .harness_cache import read_cached_catalog, read_cached_models

        models = read_cached_models(harness)
        if models is None:
            cached, _ = read_cached_catalog(harness)
            models = cached.models if cached is not None else None
        if models is not None:
            for item in models:
                if item.id == model:
                    return backend.title, item.label
        return backend.title, model  # A fallback label is not a claim about a saved binding.
    label = next((item.label for item in backend.descriptor.models if item.id == model), model)
    return backend.title, label
