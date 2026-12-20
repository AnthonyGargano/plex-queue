"""Optional OpenTelemetry wiring (OTLP → collector → Kafka / Grafana).

Fail-open: missing packages, disabled config, or exporter errors must not
stop the Telegram bot. Endpoint is restricted to loopback or a private
LAN/Tailscale collector that is not this PC.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import urllib.parse
from contextlib import contextmanager
from typing import Any, Iterator

from plex_queue.errors import public_error
from plex_queue.sensitive import is_sensitive_key

log = logging.getLogger(__name__)

_active = False
_tracer = None
_event_counter = None
_import_counter = None
_tidy_counter = None
_request_counter = None
_backlog_gauge = None
_duration_hist = None
_providers: list[Any] = []
_log_handler: logging.Handler | None = None

# Bot replies are seconds. A download can take hours before it is on disk and in Plex.
_DURATION_BUCKETS_MS = (
    100,
    500,
    1_000,
    5_000,
    15_000,
    60_000,
    300_000,
    900_000,
    3_600_000,
    10_800_000,
    86_400_000,
)


def setup_otel(
    *,
    enabled: bool,
    endpoint: str,
    service_name: str,
    service_version: str = "0.1.0",
) -> bool:
    """Initialize OTEL providers. Returns True when export is active."""
    global _active, _tracer, _event_counter, _import_counter, _tidy_counter
    global _request_counter, _backlog_gauge, _duration_hist, _providers, _log_handler

    shutdown_otel()
    if not enabled:
        return False
    try:
        endpoint = validate_otel_endpoint(endpoint)
    except ValueError as exc:
        log.warning("otel disabled: %s", exc)
        return False

    try:
        from opentelemetry import metrics, trace
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
            OTLPLogExporter,
        )
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.metrics.view import (
            ExplicitBucketHistogramAggregation,
            View,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning(
            "otel.enabled but OpenTelemetry packages missing; "
            'install with: pip install -e ".[otel]"'
        )
        return False

    created: list[Any] = []
    handler: logging.Handler | None = None
    try:
        resource = Resource.create(
            {
                "service.name": service_name,
                "service.version": service_version,
            }
        )
        tracer_provider = TracerProvider(resource=resource)
        created.append(tracer_provider)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
        )
        trace.set_tracer_provider(tracer_provider)

        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint, insecure=True),
            export_interval_millis=15000,
        )
        meter_provider = MeterProvider(
            resource=resource,
            metric_readers=[metric_reader],
            views=[
                View(
                    instrument_name="plex_queue.operation.duration",
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=_DURATION_BUCKETS_MS
                    ),
                )
            ],
        )
        created.append(meter_provider)
        metrics.set_meter_provider(meter_provider)

        logger_provider = LoggerProvider(resource=resource)
        created.append(logger_provider)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, insecure=True))
        )
        set_logger_provider(logger_provider)

        # Bridge plex_queue.events JSON lines into the OTEL logs pipeline.
        handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        events_log = logging.getLogger("plex_queue.events")
        events_log.addHandler(handler)

        meter = metrics.get_meter("plex_queue")
        _tracer = trace.get_tracer("plex_queue")
        _event_counter = meter.create_counter(
            "plex_queue.events",
            description="Domain events emitted by plex-queue",
        )
        _import_counter = meter.create_counter(
            "plex_queue.import.cycles",
            description="Import cycle completions",
        )
        _tidy_counter = meter.create_counter(
            "plex_queue.tidy.applies",
            description="Tidy apply outcomes",
        )
        _request_counter = meter.create_counter(
            "plex_queue.requests",
            description="Telegram title lookups, by outcome and person",
        )
        _backlog_gauge = meter.create_gauge(
            "plex_queue.requests.backlog",
            description="Requested torrents still downloading or not yet in Plex",
        )
        _duration_hist = meter.create_histogram(
            "plex_queue.operation.duration",
            unit="ms",
            description="Handler time, or elapsed time from request to a later stage",
        )
        _providers = list(created)
        _log_handler = handler
        _active = True
        record_backlog(downloading=0, awaiting_plex=0)
        log.info("otel export enabled → %s", endpoint)
        return True
    except Exception as exc:  # fail-open
        log.warning("otel setup failed; continuing without export: %s", exc)
        if handler is not None:
            logging.getLogger("plex_queue.events").removeHandler(handler)
            try:
                handler.close()
            except Exception:
                log.debug("otel_setup.setup_otel: handled Exception", exc_info=True)
                pass
        for provider in created:
            try:
                provider.shutdown()
            except Exception:
                log.debug("otel_setup.setup_otel: handled Exception", exc_info=True)
                pass
        _active = False
        _tracer = None
        _event_counter = None
        _import_counter = None
        _tidy_counter = None
        _request_counter = None
        _backlog_gauge = None
        _duration_hist = None
        _providers = []
        _log_handler = None
        return False


def shutdown_otel() -> None:
    global _active, _tracer, _event_counter, _import_counter, _tidy_counter
    global _request_counter, _backlog_gauge, _duration_hist, _providers, _log_handler

    if _log_handler is not None:
        logging.getLogger("plex_queue.events").removeHandler(_log_handler)
        try:
            _log_handler.close()
        except Exception:
            log.debug("otel_setup.shutdown_otel: handled Exception", exc_info=True)
            pass
        _log_handler = None

    providers = list(_providers)
    _active = False
    _tracer = None
    _event_counter = None
    _import_counter = None
    _tidy_counter = None
    _request_counter = None
    _backlog_gauge = None
    _duration_hist = None
    _providers = []
    for provider in providers:
        try:
            provider.shutdown()
        except Exception as exc:
            log.debug("otel provider shutdown: %s", exc)


def is_active() -> bool:
    return _active


def validate_otel_endpoint(endpoint: str) -> str:
    """Require http(s) to loopback or a private remote collector."""
    text = str(endpoint or "").strip()
    if not text:
        raise ValueError("otel.endpoint is empty")
    parsed = urllib.parse.urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError("otel.endpoint must use http:// or https://")
    if parsed.username or parsed.password:
        raise ValueError("otel.endpoint must not include credentials")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("otel.endpoint host is empty")
    port = parsed.port or 4317
    if host in {"127.0.0.1", "localhost", "::1"}:
        if host == "localhost":
            host = _assert_localhost_loopback()
        host_part = f"[{host}]" if ":" in host else host
        return f"{scheme}://{host_part}:{port}"
    pinned = _private_otel_host(host)
    return f"{scheme}://{pinned}:{port}"


def _private_otel_host(host: str) -> str:
    """Resolve once and pin a private/Tailscale collector that is not this PC."""
    from plex_queue.config import (
        _CGNAT,
        _address_is_this_pc,
        _download_ip_blocked,
        download_host_is_this_pc,
    )

    if download_host_is_this_pc(host, unresolved_is_unsafe=True):
        raise ValueError("otel.endpoint host is not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version != 4 or _download_ip_blocked(ip) or _address_is_this_pc(str(ip)):
            raise ValueError("otel.endpoint host is not allowed")
        if not (ip.is_private or ip in _CGNAT):
            raise ValueError("otel.endpoint host must be a private or Tailscale address")
        return str(ip)
    try:
        answers = socket.getaddrinfo(host, 4317, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("otel.endpoint host did not resolve") from exc
    chosen = ""
    for entry in answers:
        address = entry[4][0].split("%", 1)[0]
        if _address_is_this_pc(address):
            raise ValueError("otel.endpoint host is not allowed")
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version != 4 or _download_ip_blocked(parsed):
            continue
        if not (parsed.is_private or parsed in _CGNAT):
            raise ValueError("otel.endpoint host must be a private or Tailscale address")
        if not chosen:
            chosen = address
    if not chosen:
        raise ValueError("otel.endpoint host did not resolve")
    return chosen


def _assert_localhost_loopback() -> str:
    """Refuse localhost if DNS/hosts maps it off loopback, then pin the address."""
    try:
        answers = socket.getaddrinfo("localhost", None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("otel.endpoint localhost could not be resolved") from exc
    if not answers:
        raise ValueError("otel.endpoint localhost could not be resolved")
    pinned_v4 = ""
    pinned_v6 = ""
    for entry in answers:
        address = entry[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            log.debug("otel_setup._assert_localhost_loopback: handled ValueError", exc_info=True)
            continue
        if not ip.is_loopback:
            raise ValueError(
                f"otel.endpoint localhost resolves to non-loopback address: {address}"
            )
        if ip.version == 4 and not pinned_v4:
            pinned_v4 = str(ip)
        elif ip.version == 6 and not pinned_v6:
            pinned_v6 = str(ip)
    pinned = pinned_v4 or pinned_v6
    if not pinned:
        raise ValueError("otel.endpoint localhost did not resolve to an IP address")
    return pinned


def record_backlog(*, downloading: int, awaiting_plex: int) -> None:
    """Publish how many requested torrents are still in flight."""
    if not _active or _backlog_gauge is None:
        return
    try:
        _backlog_gauge.set(max(0, int(downloading)), {"stage": "downloading"})
        _backlog_gauge.set(max(0, int(awaiting_plex)), {"stage": "awaiting_plex"})
    except Exception as exc:
        log.debug("otel backlog gauge failed: %s", exc)


def _metric_label(value: object, *, fallback: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return fallback
    if len(text) > 32:
        return text[:31] + "…"
    return text


def _metric_requester(fields: dict[str, Any]) -> str:
    name = " ".join(str(fields.get("requester") or "").split())
    if not name:
        user_id = fields.get("user_id")
        name = f"id {user_id}" if user_id else "unknown"
    if len(name) > 80:
        return name[:79] + "…"
    return name


def record_event(event: str, fields: dict[str, Any]) -> None:
    """Record metrics and a span event for a domain emit() payload."""
    if not _active:
        return
    status = str(fields.get("status") or "")
    attrs = _otel_attrs(event, fields)
    try:
        if _event_counter is not None:
            _event_counter.add(1, {"event": event, "status": status or "unknown"})
        if event == "import.cycle" and _import_counter is not None:
            _import_counter.add(1, {"status": status or "unknown"})
        if event in {"tidy.apply", "tidy.apply_batch"} and _tidy_counter is not None:
            _tidy_counter.add(1, {"status": status or "unknown"})
        if event == "request" and _request_counter is not None:
            _request_counter.add(
                1,
                {
                    "outcome": status or "unknown",
                    "kind": _metric_label(fields.get("kind"), fallback="unknown"),
                    "requester": _metric_requester(fields),
                },
            )
        duration = fields.get("duration_ms")
        if isinstance(duration, (int, float)) and _duration_hist is not None:
            _duration_hist.record(
                float(duration),
                {"operation": event, "status": status or "unknown"},
            )
        from opentelemetry import trace

        current = trace.get_current_span()
        if current is not None and current.is_recording():
            current.add_event(event, attributes=attrs)
            if status in {"fail", "failed", "error"}:
                from opentelemetry.trace import Status, StatusCode

                current.set_status(Status(StatusCode.ERROR, status))
    except Exception as exc:
        log.debug("otel record_event failed: %s", exc)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """Start a trace span when OTEL is active; otherwise a no-op."""
    if not _active or _tracer is None:
        yield None
        return
    attrs = {
        key: value
        for key, value in attributes.items()
        if value is not None
        and isinstance(value, (str, int, float, bool))
        and not is_sensitive_key(key)
    }
    with _tracer.start_as_current_span(
        name,
        attributes=attrs,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as exc:
            from opentelemetry.trace import Status, StatusCode

            # Manual status only — avoid exporting raw exception message/stack.
            current.set_status(Status(StatusCode.ERROR, public_error(exc)))
            raise


def _otel_attrs(event: str, fields: dict[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {"event": event}
    for key, value in fields.items():
        if key in {"event", "ts", "service"} or value is None:
            continue
        if is_sensitive_key(key):
            continue
        if isinstance(value, (str, int, float, bool)):
            attrs[key] = value
        elif isinstance(value, (list, tuple)):
            attrs[key] = ",".join(str(item) for item in value[:20])
        elif isinstance(value, dict):
            # Refuse nested objects in OTEL attrs (could hide secret keys).
            continue
        else:
            attrs[key] = str(value)[:200]
    return attrs
