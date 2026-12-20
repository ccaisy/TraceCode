"""Observability adapters: trace exporters and the default price table.

The OpenTelemetry exporter is imported lazily (`.otel_tracer`) because it needs
the optional `otel` extra.
"""

from .audit import PermissionAuditLog
from .jsonl_tracer import JsonlTraceStore, read_trace_file, traces_from_spans
from .pricing import DEFAULT_PRICES, parse_prices

__all__ = [
    "PermissionAuditLog", "DEFAULT_PRICES", "JsonlTraceStore", "parse_prices", "read_trace_file", "traces_from_spans",
]
