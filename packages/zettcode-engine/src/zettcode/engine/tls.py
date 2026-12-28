"""Shared client TLS trust-store resolution for outbound HTTPS and WSS connections.

Standard-library ``ssl.create_default_context()`` relies solely on OpenSSL's
compiled-in default CA paths (and ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``). On
some Linux distributions and standalone Python builds (such as uv-managed
CPython on RHEL/CentOS/custom hosts where ``/etc/ssl/cert.pem`` does not exist
and only ``/etc/ssl/certs/ca-bundle.crt`` or the virtualenv's ``certifi`` bundle
is present), ``create_default_context()`` loads zero CA certificates and every
``wss://`` or ``urllib`` TLS handshake fails with
``CERTIFICATE_VERIFY_FAILED``.

``client_ssl_context()`` resolves CA roots in priority order:

1. Explicit ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` environment overrides.
2. System trust store via ``truststore`` when available (native Keychain /
   CryptoAPI on macOS and Windows; OpenSSL system store on Linux, augmented
   with well-known Linux CA bundle paths such as ``/etc/ssl/certs/ca-bundle.crt``
   and ``certifi`` when OpenSSL's compiled-in defaults load no CA certificates).
3. Fallback to ``ssl.create_default_context()`` with the same Linux system CA
   bundle + ``certifi`` probes when ``truststore`` is not installed.
"""

from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path
from typing import Any

#: Well-known Linux system CA bundle locations probed when OpenSSL's default
#: compiled-in path is missing or empty.
_SYSTEM_CA_BUNDLES: tuple[str, ...] = (
    "/etc/ssl/certs/ca-bundle.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/pki/tls/cert.pem",
    "/etc/ssl/cert.pem",
)


def _ca_count(ctx: ssl.SSLContext) -> int:
    """Return the number of loaded X.509 CA certificates in ``ctx``."""
    try:
        return int(ctx.cert_store_stats().get("x509_ca", 0))
    except (AttributeError, ssl.SSLError, ValueError):
        return 0


def _try_load_cafile(ctx: ssl.SSLContext, path: str) -> bool:
    """Load CA certificates from ``path`` if it exists and is readable."""
    if not path or not Path(path).is_file():
        return False
    try:
        ctx.load_verify_locations(cafile=path)
    except (OSError, ssl.SSLError):
        return False
    return True


def _certifi_bundle() -> str | None:
    """Return ``certifi.where()`` when ``certifi`` is installed, else ``None``."""
    try:
        import certifi
    except ImportError:
        return None
    try:
        where = certifi.where()
    except Exception:  # noqa: BLE001
        return None
    return where if isinstance(where, str) and where else None


def _fallback_ca_bundles(probe: ssl.SSLContext) -> list[str]:
    """Return usable Linux system CA bundle and ``certifi`` paths when ``probe`` has no CAs."""
    bundles: list[str] = []
    for candidate in _SYSTEM_CA_BUNDLES:
        if _try_load_cafile(probe, candidate) and _ca_count(probe) > 0:
            bundles.append(candidate)
            break
    certifi_path = _certifi_bundle()
    if certifi_path and _try_load_cafile(probe, certifi_path):
        bundles.append(certifi_path)
    return bundles


def client_ssl_context() -> ssl.SSLContext:
    """Return an ``SSLContext`` for outbound TLS clients with reliable CA roots."""
    env_file = os.environ.get("SSL_CERT_FILE", "").strip()
    env_dir = os.environ.get("SSL_CERT_DIR", "").strip()
    if env_file or env_dir:
        ctx = ssl.create_default_context()
        # OpenSSL loads capath/SSL_CERT_DIR lazily on demand and reports x509_ca == 0,
        # so honor SSL_CERT_DIR whenever at least one configured directory exists.
        has_cert_dir = bool(env_dir) and any(Path(part).is_dir() for part in env_dir.split(os.pathsep) if part)
        if _ca_count(ctx) > 0 or has_cert_dir:
            return ctx

    try:
        import truststore
    except ImportError:
        truststore_mod = None
    else:
        truststore_mod = truststore

    # On macOS and Windows, truststore delegates verification directly to the
    # native OS trust store (Keychain / CryptoAPI), honoring enterprise roots.
    if truststore_mod is not None and sys.platform in ("darwin", "win32"):
        return truststore_mod.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    ctx = ssl.create_default_context()
    bundles = [] if _ca_count(ctx) > 0 else _fallback_ca_bundles(ctx)

    if truststore_mod is not None:
        ts_ctx = truststore_mod.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        for bundle in bundles:
            _try_load_cafile(ts_ctx, bundle)
        return ts_ctx

    return ctx


def ws_ssl_kwargs(url: str) -> dict[str, Any]:
    """Return ``{"ssl": ctx}`` for ``wss://`` URLs and ``{}`` for plain ``ws://``."""
    if url.strip().lower().startswith("wss://"):
        return {"ssl": client_ssl_context()}
    return {}
