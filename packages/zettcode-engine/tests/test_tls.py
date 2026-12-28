"""Tests for shared client TLS trust-store resolution."""

from __future__ import annotations

import ssl
from pathlib import Path
from unittest.mock import patch

import certifi

from zettcode.engine import tls


def test_ws_ssl_kwargs_only_sets_ssl_for_wss():
    assert tls.ws_ssl_kwargs("ws://127.0.0.1:8765/inbox") == {}
    kwargs = tls.ws_ssl_kwargs("wss://openws.work.weixin.qq.com")
    assert set(kwargs) == {"ssl"}
    assert isinstance(kwargs["ssl"], ssl.SSLContext)


def test_client_ssl_context_falls_back_to_system_bundle_and_certifi_on_empty_linux_store(
    monkeypatch,
    tmp_path: Path,
):
    import truststore

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(tls.sys, "platform", "linux")

    probe_loaded: list[str] = []
    ts_loaded: list[str] = []

    class FakeContext(ssl.SSLContext):
        def __new__(cls):
            return super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)

        def cert_store_stats(self):  # type: ignore[override]
            return {"x509_ca": len(probe_loaded)}

        def load_verify_locations(self, cafile=None, capath=None, cadata=None):  # type: ignore[override]
            if cafile is not None:
                probe_loaded.append(str(cafile))

    class FakeTruststoreContext(truststore.SSLContext):
        def load_verify_locations(self, cafile=None, capath=None, cadata=None):  # type: ignore[override]
            if cafile is not None:
                ts_loaded.append(str(cafile))

    fake_bundle = tmp_path / "ca-bundle.crt"
    fake_bundle.write_text("dummy", encoding="utf-8")

    with (
        patch.object(tls.ssl, "create_default_context", return_value=FakeContext()),
        patch.object(truststore, "SSLContext", FakeTruststoreContext),
        patch.object(tls, "_SYSTEM_CA_BUNDLES", (str(fake_bundle),)),
    ):
        ctx = tls.client_ssl_context()

    assert isinstance(ctx, ssl.SSLContext)
    assert isinstance(ctx, truststore.SSLContext)
    assert probe_loaded == [str(fake_bundle), certifi.where()]
    assert ts_loaded == [str(fake_bundle), certifi.where()]


def test_client_ssl_context_falls_back_without_truststore_on_empty_linux_store(
    monkeypatch,
    tmp_path: Path,
):
    import sys

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(tls.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "truststore", None)

    loaded: list[str] = []

    class FakeContext(ssl.SSLContext):
        def __new__(cls):
            return super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)

        def cert_store_stats(self):  # type: ignore[override]
            return {"x509_ca": len(loaded)}

        def load_verify_locations(self, cafile=None, capath=None, cadata=None):  # type: ignore[override]
            if cafile is not None:
                loaded.append(str(cafile))

    fake_bundle = tmp_path / "ca-bundle.crt"
    fake_bundle.write_text("dummy", encoding="utf-8")

    with (
        patch.object(tls.ssl, "create_default_context", return_value=FakeContext()),
        patch.object(tls, "_SYSTEM_CA_BUNDLES", (str(fake_bundle),)),
    ):
        ctx = tls.client_ssl_context()

    assert isinstance(ctx, ssl.SSLContext)
    assert loaded == [str(fake_bundle), certifi.where()]


def test_client_ssl_context_respects_ssl_cert_file_env(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ctx = tls.client_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.cert_store_stats()["x509_ca"] > 0


def test_client_ssl_context_respects_ssl_cert_dir_even_when_x509_ca_is_zero(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    monkeypatch.setattr(tls.sys, "platform", "darwin")

    sentinel = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with patch.object(tls.ssl, "create_default_context", return_value=sentinel):
        ctx = tls.client_ssl_context()
    assert ctx is sentinel
