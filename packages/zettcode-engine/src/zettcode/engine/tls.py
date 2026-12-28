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
2. Native OS trust store via ``truststore`` on macOS and Windows (so corporate
   and enterprise proxy roots installed in the OS keychain/cert store work).
3. OpenSSL's default verification paths, falling back to well-known Linux system
   CA bundle paths (including ``/etc/ssl/certs/ca-bundle.crt``) and ``certifi``
   when OpenSSL loads no CA certificates.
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

    # On macOS and Windows, truststore delegates verification to the native OS
    # trust store (Keychain / CryptoAPI), honoring enterprise proxy roots.
    if sys.platform in ("darwin", "win32"):
        try:
            import truststore
        except ImportError:
            pass
        else:
            return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    ctx = ssl.create_default_context()
    if _ca_count(ctx) > 0:
        return ctx

    # OpenSSL's compiled-in CA paths loaded nothing: probe common Linux system
    # bundles first (preserving local/corporate CAs), then ensure certifi roots
    # are also available.
    for candidate in _SYSTEM_CA_BUNDLES:
        if _try_load_cafile(ctx, candidate) and _ca_count(ctx) > 0:
            break

    certifi_path = _certifi_bundle()
    if certifi_path:
        _try_load_cafile(ctx, certifi_path)

    return ctx


def ws_ssl_kwargs(url: str) -> dict[str, Any]:
    """Return ``{"ssl": ctx}`` for ``wss://`` URLs and ``{}`` for plain ``ws://``."""
    if url.strip().lower().startswith("wss://"):
        return {"ssl": client_ssl_context()}
    return {}
