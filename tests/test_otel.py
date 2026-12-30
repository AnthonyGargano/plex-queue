from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from plex_queue import config as config_mod
from plex_queue.events import emit
from plex_queue.otel_setup import (
    _otlp_insecure,
    setup_otel,
    shutdown_otel,
    validate_otel_endpoint,
)


def test_validate_otel_endpoint_loopback_only(monkeypatch):
    assert validate_otel_endpoint("http://127.0.0.1:4317").endswith(":4317")
    pinned_local = validate_otel_endpoint("http://localhost")
    assert pinned_local in {"http://127.0.0.1:4317", "http://[::1]:4317"}
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [
            (0, 0, 0, "", ("::1", 0)),
            (0, 0, 0, "", ("127.0.0.1", 0)),
        ],
    )
    assert validate_otel_endpoint("http://localhost") == "http://127.0.0.1:4317"
    assert validate_otel_endpoint("http://[::1]") == "http://[::1]:4317"
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("8.8.8.8", port))],
    )
    with pytest.raises(ValueError, match="private or Tailscale"):
        validate_otel_endpoint("http://example.com:4317")
    with pytest.raises(ValueError, match="credentials"):
        validate_otel_endpoint("http://user:pass@127.0.0.1:4317")


def test_private_otel_host_returns_pinned_ip(monkeypatch):
    from plex_queue.otel_setup import _private_otel_host

    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("192.168.50.133", port))],
    )
    from plex_queue import public_dns

    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], True))
    assert _private_otel_host("xtern") == "192.168.50.133"


def test_otlp_insecure_follows_url_scheme():
    assert _otlp_insecure("http://127.0.0.1:4317") is True
    assert _otlp_insecure("http://192.168.50.133:4317") is True
    assert _otlp_insecure("https://192.168.50.133:4317") is False


def test_validate_otel_endpoint_allows_private_collector(monkeypatch):
    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    assert validate_otel_endpoint("http://192.168.50.133:4317") == "http://192.168.50.133:4317"
    assert validate_otel_endpoint("https://192.168.50.133:4317") == "https://192.168.50.133:4317"
    assert validate_otel_endpoint("http://100.68.195.34:4317") == "http://100.68.195.34:4317"


def test_validate_otel_endpoint_rejects_vpn_rewritten_public_host(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("10.0.1.112", port))],
    )
    monkeypatch.setattr(
        public_dns, "_doh_public_addresses", lambda host: (["104.21.62.171"], True),
    )
    with pytest.raises(ValueError, match="private or Tailscale"):
        validate_otel_endpoint("http://example.com:4317")


def test_validate_otel_endpoint_keeps_lan_name_when_doh_is_down(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("192.168.50.133", port))],
    )
    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], False))
    assert validate_otel_endpoint("http://xtern:4317") == "http://192.168.50.133:4317"


def test_validate_otel_endpoint_rejects_vpn_range_when_doh_is_down(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("10.0.1.112", port))],
    )
    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], False))
    with pytest.raises(ValueError, match="did not resolve"):
        validate_otel_endpoint("http://example.com:4317")


def test_validate_otel_endpoint_allows_private_hostname(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: False,
    )
    monkeypatch.setattr("plex_queue.config._address_is_this_pc", lambda address, local=None: False)
    monkeypatch.setattr(
        "plex_queue.otel_setup.socket.getaddrinfo",
        lambda host, port, type=0: [(0, 0, 0, "", ("192.168.50.133", port))],
    )
    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], True))
    assert validate_otel_endpoint("https://xtern:4317") == "https://xtern:4317"
    assert validate_otel_endpoint("http://xtern:4317") == "http://192.168.50.133:4317"


def test_validate_otel_endpoint_rejects_public_and_this_pc(monkeypatch):
    with pytest.raises(ValueError, match="private or Tailscale"):
        validate_otel_endpoint("http://8.8.8.8:4317")
    monkeypatch.setattr(
        "plex_queue.config.download_host_is_this_pc",
        lambda host, unresolved_is_unsafe=False: True,
    )
    with pytest.raises(ValueError, match="not allowed"):
        validate_otel_endpoint("http://192.168.50.10:4317")


def test_emit_strips_sensitive_keys(caplog):
    import json
    import logging

    caplog.set_level(logging.INFO, logger="plex_queue.events")
    shutdown_otel()
    emit(
        "test.event",
        status="ok",
        token="SECRET",
        setup_secret="nope",
        auth_token="also-secret",
        action_id="a1",
        counts={"token": "nested-should-drop", "dupes": 2},
    )
    records = [r for r in caplog.records if r.name == "plex_queue.events"]
    payload = json.loads(records[-1].getMessage())
    assert payload["action_id"] == "a1"
    assert "token" not in payload
    assert "setup_secret" not in payload
    assert "auth_token" not in payload
    assert payload["counts"] == {"dupes": 2}


def test_otel_attrs_strips_sensitive_and_nested_dicts():
    from plex_queue.otel_setup import _otel_attrs

    attrs = _otel_attrs(
        "test.event",
        {
            "status": "ok",
            "token": "SECRET",
            "access_token": "x",
            "action_id": "a1",
            "nested": {"token": "hidden"},
        },
    )
    assert attrs["event"] == "test.event"
    assert attrs["action_id"] == "a1"
    assert attrs["status"] == "ok"
    assert "token" not in attrs
    assert "access_token" not in attrs
    assert "nested" not in attrs


def test_warning_handler_redacts_secrets_and_skips_events():
    import logging

    from plex_queue.otel_setup import _redacting_otel_handler

    captured: list[str] = []

    class FakeInner(logging.Handler):
        def __init__(self, level=logging.WARNING, logger_provider=None):
            super().__init__(level)
            self.logger_provider = logger_provider

        def emit(self, record):
            captured.append((record.getMessage(), record.pathname, record.filename))

    handler = _redacting_otel_handler(
        FakeInner, logger_provider=None, secrets=("super-secret-value",),
    )
    warn = logging.LogRecord(
        "plex_queue.search",
        logging.WARNING,
        __file__,
        1,
        "token super-secret-value failed at E:\\TV Shows\\Film.mkv",
        None,
        None,
    )
    event = logging.LogRecord(
        "plex_queue.events",
        logging.WARNING,
        __file__,
        1,
        '{"event":"request"}',
        None,
        None,
    )
    try:
        raise OSError(r"disk failed under E:\TV Shows\Film.mkv secret super-secret-value")
    except OSError:
        warn.exc_info = __import__("sys").exc_info()
    handler.handle(warn)
    handler.handle(event)
    assert len(captured) == 1
    message, pathname, filename = captured[0]
    assert message.startswith("WARNING plex_queue.search: token [redacted] failed at [path]")
    assert "E:\\TV Shows" not in message
    assert "Film.mkv" not in message
    assert "disk failed" in message
    assert "super-secret-value" not in message
    assert pathname == warn.filename
    assert filename == warn.filename
    assert "\\" not in pathname and "/" not in pathname


def test_setup_otel_disabled_is_noop():
    assert setup_otel(
        enabled=False,
        endpoint="http://127.0.0.1:4317",
        service_name="plex-queue",
    ) is False
    shutdown_otel()


def test_setup_otel_rejects_remote_endpoint():
    assert setup_otel(
        enabled=True,
        endpoint="http://8.8.8.8:4317",
        service_name="plex-queue",
    ) is False
    assert setup_otel(
        enabled=True,
        endpoint="http://example.com:4317",
        service_name="plex-queue",
    ) is False


def test_emit_still_json_when_otel_inactive(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="plex_queue.events")
    shutdown_otel()
    emit("tidy.apply", status="ok", action_id="abc")
    records = [r for r in caplog.records if r.name == "plex_queue.events"]
    assert records
    payload = records[-1].getMessage()
    assert '"event":"tidy.apply"' in payload
    assert '"action_id":"abc"' in payload


def test_load_config_otel_defaults(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {
                    "token": "PUT_BOT_TOKEN_HERE",
                    "setup_secret": "change-this-secret",
                },
                "deluge": {
                    "password": "x",
                    "ssh": {"host": "1.2.3.4", "user": "ttt", "key_path": str(tmp_path / "k")},
                },
                "library": {"roots": []},
                "search": {"endpoint": "https://example.test/q.php"},
            }
        ),
        encoding="utf-8",
    )
    # Avoid DNS resolve of example.test in this unit test.
    original = config_mod.validate_search_endpoint

    def _no_resolve(endpoint: str, *, resolve: bool = True) -> str:
        return original(endpoint, resolve=False)

    config_mod.validate_search_endpoint = _no_resolve  # type: ignore[assignment]
    try:
        cfg = config_mod.load_config(path)
    finally:
        config_mod.validate_search_endpoint = original  # type: ignore[assignment]
    assert cfg.otel_enabled is False
    assert cfg.otel_endpoint == "http://127.0.0.1:4317"
    assert cfg.otel_service_name == "plex-queue"


def test_load_config_otel_enabled(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "telegram": {
                    "token": "PUT_BOT_TOKEN_HERE",
                    "setup_secret": "change-this-secret",
                },
                "deluge": {
                    "password": "x",
                    "ssh": {"host": "1.2.3.4", "user": "ttt", "key_path": str(tmp_path / "k")},
                },
                "library": {"roots": []},
                "search": {"endpoint": "https://example.test/q.php"},
                "otel": {
                    "enabled": True,
                    "endpoint": "http://127.0.0.1:4317",
                    "service_name": "plex-queue-lab",
                },
            }
        ),
        encoding="utf-8",
    )
    original = config_mod.validate_search_endpoint

    def _no_resolve(endpoint: str, *, resolve: bool = True) -> str:
        return original(endpoint, resolve=False)

    config_mod.validate_search_endpoint = _no_resolve  # type: ignore[assignment]
    try:
        cfg = config_mod.load_config(path)
    finally:
        config_mod.validate_search_endpoint = original  # type: ignore[assignment]
    assert cfg.otel_enabled is True
    assert cfg.otel_service_name == "plex-queue-lab"
