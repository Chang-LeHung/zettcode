"""Lifecycle for gateway-owned vendor bots, independent of the legacy roster and harness daemons.

External-harness bots (Codex, Claude Code, AGY, etc.) run as ZettCode daemons via ``zettcode-harness`` and
``zettcode.sdk.daemons`` (managed by :class:`~.service.Gateway`). This module owns only gateway-hosted in-process
:class:`~.agents.BotProvider` bots (such as ``zettcode-code-agents``'s text-only Gemini provider) that register on
the broker directly through ``ExternalSession``.
"""

from __future__ import annotations

import asyncio
import builtins
import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from .agents import AgentError, BotSpec, new_bot_id
from .roles import (
    PROVIDERS,
    VENDOR_PERMISSIONS,
    ExternalRole,
    Provider,
    Roles,
    default_vendor_permission,
    provider_uses_workspace,
)
from .service import Gateway, GatewayError

logger = logging.getLogger("zettcode.gateway")


def _text(form: Mapping[str, Any], field: str) -> str | None:
    value = form.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise GatewayError(400, "invalid", f"{field} must be text")
    return value.strip() or None


class VendorBots:
    """Serialize mutations across ownership writes and runtime awaits."""

    def __init__(self, gateway: Gateway, roles: Roles) -> None:
        self.gateway = gateway
        self.roles = roles
        self._lifecycle = asyncio.Lock()

    def _owned(self, session_id: str) -> ExternalRole:
        role = self.roles.external(session_id)
        if role is None:
            raise GatewayError(404, "not_found", "No such external bot is listed")
        return role

    def _policy(self) -> None:
        if not self.gateway.settings.allow_full:
            raise GatewayError(
                403,
                "forbidden",
                "This gateway disables vendor bots with --no-full: their permission modes do not "
                "provide the same sandbox guarantees as a ZettCode daemon. Use a ZettCode bot instead.",
            )

    def _workspace(self, value: str) -> Path:
        try:
            return self.gateway.workspace(value)
        except (OSError, ValueError, RuntimeError) as error:
            raise GatewayError(400, "invalid", "The workspace path cannot be resolved") from error

    def _view(self, role: ExternalRole) -> dict[str, str | bool]:
        session = self.gateway.agents.running().get(role.session_id)
        return {
            "id": role.session_id,
            "provider": role.provider,
            "name": role.name,
            "online": session is not None and session.connected,
        }

    def list(self) -> dict[str, list[dict[str, str | bool]]]:
        return {"bots": [self._view(role) for role in self.roles.external_roles()]}

    def providers(self) -> builtins.list[Provider]:
        return [provider for provider in PROVIDERS if self.gateway.agents.has_bot_provider(provider)]

    async def models(self, provider: str) -> dict[str, builtins.list[dict[str, str]]]:
        self._policy()
        if provider not in PROVIDERS:
            raise GatewayError(404, "not_found", "Unknown bot provider")
        if not self.gateway.agents.has_bot_provider(provider):
            raise GatewayError(503, "provider_unavailable", "This bot provider is not installed on the gateway.")
        try:
            rows = await asyncio.wait_for(self.gateway.agents.bot_models(provider), timeout=15)
        except AgentError as error:
            raise GatewayError(502, "model_catalog", str(error)) from None
        except asyncio.TimeoutError:
            raise GatewayError(504, "model_catalog", "The provider's model list took too long.") from None
        except Exception:  # noqa: BLE001 - SDK errors can contain credentials or local configuration
            raise GatewayError(502, "model_catalog", "Could not load the provider's model list.") from None
        return {"models": [{"id": model_id, "label": label} for model_id, label in rows]}

    def _check_launch(self, role: ExternalRole) -> None:
        self._policy()
        if provider_uses_workspace(role.provider) and self._workspace(str(role.spec.workspace)) != role.spec.workspace:
            raise GatewayError(
                400,
                "invalid",
                "The bot's workspace no longer resolves to its approved path. "
                "Restore the original directory, or create a new bot for the new path.",
            )

    async def _start(self, role: ExternalRole) -> None:
        self._check_launch(role)
        try:
            spec = replace(role.spec, gateway_id=self.gateway.backend.gateway_id)
            await self.gateway.agents.start_bot(role.provider, role.name, role.session_id, spec)
        except AgentError as error:
            raise GatewayError(
                502,
                "start_failed",
                f"{error}. The saved bot is offline; you can restart or delete it.",
                bot_id=role.session_id,
            ) from error

    async def _stop(self, session_id: str) -> None:
        # Finish teardown under the lifecycle lock even if the request disappears mid-close.
        stopping = asyncio.create_task(self.gateway.agents.stop_bot(session_id))
        cancelled = False
        while not stopping.done():
            try:
                await asyncio.wait({stopping})
            except asyncio.CancelledError:
                cancelled = True
        stopping.result()
        if cancelled:
            raise asyncio.CancelledError

    async def restore(self) -> None:
        """Try each desired runtime once after the gateway has joined the broker."""
        if not self.gateway.settings.allow_full:
            return
        candidates = [role.session_id for role in self.roles.external_roles() if role.running]
        restored = False
        for session_id in candidates:
            async with self._lifecycle:
                role = self.roles.external(session_id)
                if role is None or not role.running:
                    continue
                try:
                    self.roles.check_writable()
                    await self._start(role)
                    restored = True
                except (GatewayError, OSError) as error:
                    logger.warning("vendor_bot.restore_failed: %s", error, extra={"session": session_id})
        if restored:
            try:
                await self.gateway.refresh()
            except Exception:  # noqa: BLE001 - the gateway watcher will refresh again
                logger.exception("vendor_bot.restore_refresh_failed")

    async def _start_and_remember(self, role: ExternalRole) -> None:
        await self._start(role)
        try:
            self.roles.set_external_running(role.session_id, True)
        except OSError as error:
            await self._stop(role.session_id)
            raise GatewayError(
                500,
                "role_save_failed",
                "Could not save the bot's running state. The runtime was stopped.",
                bot_id=role.session_id,
            ) from error

    async def create(self, form: Mapping[str, Any]) -> dict[str, dict[str, str | bool]]:
        value = form.get("provider")
        if value not in PROVIDERS:
            raise GatewayError(400, "invalid", "The provider must be codex, claude or gemini")
        provider = cast(Provider, value)
        if form.keys() - {"provider", "name", "workspace", "permission", "model", "system_prompt"}:
            raise GatewayError(400, "invalid", "New external bots accept only a new launch configuration")
        name = _text(form, "name")
        if not name or len(name) > 40 or not name.isprintable():
            raise GatewayError(400, "invalid", "A bot needs a single-line name of at most 40 characters")
        uses_workspace = provider_uses_workspace(provider)
        permission = _text(form, "permission") or default_vendor_permission(provider)
        if permission not in VENDOR_PERMISSIONS:
            raise GatewayError(400, "invalid", "External bot permission must be read, workspace or full")
        if not uses_workspace and permission != "read":
            raise GatewayError(400, "invalid", "Gemini is text-only and does not support workspace or full permissions")
        workspace = _text(form, "workspace")
        if workspace is None and uses_workspace:
            raise GatewayError(400, "invalid", "A bot needs a workspace")
        self._policy()
        if not self.gateway.agents.has_bot_provider(provider):
            raise GatewayError(503, "provider_unavailable", "This bot provider is not installed on the gateway.")
        spec = BotSpec(
            self._workspace(workspace or "") if uses_workspace else self.gateway.settings.directory.absolute(),
            permission,
            _text(form, "model"),
            _text(form, "system_prompt"),
        )
        role = ExternalRole(new_bot_id(), provider, name, spec)
        async with self._lifecycle:
            try:
                self.roles.add_external(role)
            except OSError as error:
                raise GatewayError(
                    500, "role_save_failed", "Could not save the bot. No runtime was started."
                ) from error
            # If startup fails, the persisted bot remains offline and can be retried or deleted by ID.
            await self._start_and_remember(role)
            return {"bot": self._view(role)}

    async def restart(self, session_id: str) -> dict[str, dict[str, str | bool]]:
        async with self._lifecycle:
            role = self._owned(session_id)
            self._check_launch(role)
            await self._stop(session_id)
            await self._start_and_remember(role)
            return {"bot": self._view(role)}

    async def stop(self, session_id: str) -> dict[str, dict[str, str | bool]]:
        async with self._lifecycle:
            role = self._owned(session_id)
            try:
                self.roles.set_external_running(session_id, False)
            except OSError as error:
                raise GatewayError(
                    500, "role_save_failed", "Could not save the stop. The runtime was not stopped."
                ) from error
            await self._stop(session_id)
            return {"bot": self._view(role)}

    async def delete(self, session_id: str) -> dict[str, bool]:
        async with self._lifecycle:
            self._owned(session_id)
            try:
                self.roles.remove_external(session_id)
            except OSError as error:
                raise GatewayError(
                    500, "role_save_failed", "Could not remove the bot. Ownership is unchanged."
                ) from error
            await self._stop(session_id)
            return {"deleted": True}
