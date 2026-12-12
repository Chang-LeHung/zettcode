"""Negative replies for the bundled App Server 0.174.0 stdio protocol."""

from __future__ import annotations

from openai_codex.types import JsonObject

from ._tools import refused

_REFUSAL = "This Codex connection does not support client-side requests of this type."


def refusal(method: str) -> JsonObject | None:
    """Return a protocol-shaped denial, or None when no negative result exists."""
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"decision": "decline"}
    if method in ("applyPatchApproval", "execCommandApproval"):
        return {"decision": "abort"}
    if method == "item/permissions/requestApproval":
        return {"permissions": {}, "scope": "turn"}
    if method == "mcpServer/elicitation/request":
        return {"action": "decline"}
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    if method == "item/tool/call":
        return refused(_REFUSAL)
    # Includes account/chatgptAuthTokens/refresh and attestation/generate: no credentials or attestations.
    return None
