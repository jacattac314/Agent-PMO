"""Lightweight local tracing and metrics (latency, exit codes, quota failovers) with optional OpenTelemetry bridge."""

from __future__ import annotations

import contextlib
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator

from hermes.redaction import redact_structure
from hermes.storage import HermesStore, utc_now_iso

try:
    from opentelemetry import trace as _otel_trace  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional dependency
    _otel_trace = None

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def format_traceparent(trace_id: str, span_id: str) -> str:
    """Format a W3C `traceparent` header for hub-to-worker trace correlation."""
    tid = re.sub(r"[^0-9a-f]", "", (trace_id or "").lower()).ljust(32, "0")[:32]
    sid = re.sub(r"[^0-9a-f]", "", (span_id or "").lower()).ljust(16, "0")[:16]
    return f"00-{tid}-{sid}-01"


def parse_traceparent(header_value: str | None) -> tuple[str | None, str]:
    """Parse a W3C `traceparent` header into `(trace_id, parent_span_id)`."""
    raw = (header_value or "").strip().lower()
    m = _TRACEPARENT_RE.match(raw)
    if not m:
        return None, ""
    return m.group(1), m.group(2)


def configure_local_otlp_exporter(
    *,
    service_name: str = "hermes-control-plane",
    endpoint: str = "http://127.0.0.1:4318/v1/traces",
) -> dict[str, Any]:
    """Attach a strictly local loopback OTLP HTTP exporter (e.g. `otel-desktop-viewer` or `otel-tui`).

    Refuses non-loopback URLs so trace metadata never leaves the operator's host by accident.
    """
    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Local OTLP exporter refuses non-loopback host '{host}'")
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # type: ignore[import-not-found]
        from opentelemetry.sdk.resources import Resource  # type: ignore[import-not-found]
        from opentelemetry.sdk.trace import TracerProvider  # type: ignore[import-not-found]
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # type: ignore[import-not-found]
    except Exception:
        return {"configured": False, "reason": "opentelemetry OTLP exporter packages not installed", "endpoint": endpoint}

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    if _otel_trace is not None:
        _otel_trace.set_tracer_provider(provider)
    return {"configured": True, "service_name": service_name, "endpoint": endpoint}


@dataclass
class SpanHandle:
    span_id: str
    trace_id: str
    operation: str
    parent_span_id: str = ""
    agent: str = ""
    node_id: str = ""
    project: str = ""
    status: str = "ok"
    exit_code: int | None = None
    failover_from: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


class HermesTracer:
    """Records redacted local spans in SQLite and optionally forwards to OpenTelemetry."""

    def __init__(self, store: HermesStore, *, service_name: str = "hermes-control-plane") -> None:
        self.store = store
        self._otel = _otel_trace.get_tracer(service_name) if _otel_trace is not None else None

    @contextlib.contextmanager
    def span(
        self,
        operation: str,
        *,
        trace_id: str | None = None,
        parent_span_id: str = "",
        agent: str = "",
        node_id: str = "",
        project: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[SpanHandle]:
        handle = SpanHandle(
            span_id=uuid.uuid4().hex[:16],
            trace_id=trace_id or uuid.uuid4().hex,
            parent_span_id=parent_span_id,
            operation=operation,
            agent=agent,
            node_id=node_id,
            project=project,
            attributes=dict(attributes or {}),
        )
        started_at = utc_now_iso()
        t0 = time.perf_counter()
        otel_cm = self._otel.start_as_current_span(operation) if self._otel is not None else contextlib.nullcontext()
        with otel_cm as otel_span:
            try:
                yield handle
            except Exception as exc:
                handle.status = "error"
                handle.attributes["error_type"] = type(exc).__name__
                raise
            finally:
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                ended_at = utc_now_iso()
                safe_attrs = redact_structure(handle.attributes, strip_sensitive_keys=True, max_str_chars=400)
                if otel_span is not None:
                    for key, val in safe_attrs.items():
                        if isinstance(val, (str, int, float, bool)):
                            otel_span.set_attribute(f"hermes.{key}", val)
                    otel_span.set_attribute("hermes.status", handle.status)
                    if handle.exit_code is not None:
                        otel_span.set_attribute("hermes.exit_code", handle.exit_code)
                self.store.record_span(
                    {
                        "span_id": handle.span_id,
                        "trace_id": handle.trace_id,
                        "parent_span_id": handle.parent_span_id,
                        "operation": handle.operation,
                        "agent": handle.agent,
                        "node_id": handle.node_id,
                        "project": handle.project,
                        "status": handle.status,
                        "exit_code": handle.exit_code,
                        "failover_from": handle.failover_from,
                        "duration_ms": duration_ms,
                        "attributes": safe_attrs,
                        "started_at": started_at,
                        "ended_at": ended_at,
                    }
                )

    def summarize_metrics(self, limit: int = 200) -> dict[str, Any]:
        """Compute latency percentiles, exit code counts, and quota failover totals."""
        spans = self.store.list_traces(limit=limit)
        if not spans:
            return {
                "span_count": 0,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "exit_codes": {},
                "failovers": 0,
                "errors": 0,
            }
        durations = sorted(float(s["duration_ms"]) for s in spans)
        exit_codes: dict[str, int] = {}
        failovers = 0
        errors = 0
        for s in spans:
            if s["exit_code"] is not None:
                key = str(s["exit_code"])
                exit_codes[key] = exit_codes.get(key, 0) + 1
            if s["failover_from"]:
                failovers += 1
            if s["status"] != "ok":
                errors += 1

        def pct(p: float) -> float:
            idx = min(len(durations) - 1, max(0, int(round((p / 100.0) * (len(durations) - 1)))))
            return round(durations[idx], 3)

        return {
            "span_count": len(spans),
            "p50_ms": pct(50),
            "p95_ms": pct(95),
            "exit_codes": exit_codes,
            "failovers": failovers,
            "errors": errors,
        }
