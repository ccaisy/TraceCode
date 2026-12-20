"""OpenTelemetry exporter: replays each finished Trace as OTel spans.

Optional dependency: `uv sync --extra otel`. Spans keep their recorded start and
end times, so a backend such as Jaeger shows the real waterfall:

    docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one
    TRACECODE_OTEL=on uv run python -m tracecode      # then open http://localhost:16686
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...application.tracing import Span, Trace

DEFAULT_ENDPOINT = "http://localhost:4318/v1/traces"
_NS = 1_000_000_000


def _attributes(attrs: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in attrs.items():
        if value is None:
            continue
        out[f"tracecode.{key}"] = value if isinstance(value, (str, bool, int, float)) else str(value)
    return out


class OtelTraceExporter:
    def __init__(self, tracer_provider: Any | None = None, *, endpoint: str | None = None,
                 service_name: str = "tracecode") -> None:
        try:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as e:  # pragma: no cover - depends on the optional extra
            raise ValueError("OpenTelemetry export needs the 'otel' extra: uv sync --extra otel") from e
        if tracer_provider is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            tracer_provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
            exporter = OTLPSpanExporter(endpoint=endpoint or DEFAULT_ENDPOINT)
            tracer_provider.add_span_processor(BatchSpanProcessor(exporter))
        self._provider = tracer_provider
        self._tracer = tracer_provider.get_tracer("tracecode")

    def export(self, trace: Trace) -> None:
        from opentelemetry import trace as otel
        from opentelemetry.trace import Status, StatusCode

        def start(span: Span, context: Any) -> Any:
            attrs = _attributes({**span.attributes, "trace_id": span.trace_id, "span_id": span.span_id})
            o = self._tracer.start_span(span.name, context=context, attributes=attrs,
                                        start_time=int(span.start_time * _NS))
            for event in span.events:
                o.add_event(event.name, _attributes(event.attributes), timestamp=int(event.time * _NS))
            if span.status == "error":
                o.set_status(Status(StatusCode.ERROR, str(span.attributes.get("error", ""))))
            return o

        root = start(trace.root, None)
        contexts = {trace.root.span_id: otel.set_span_in_context(root)}
        # Parents first (sub-agent spans nest under a tool_call span, phase 6); a span whose
        # parent is not in the trace hangs off the root.
        parents = {s.span_id: s.parent_span_id for s in trace.spans}

        def depth(span: Span) -> int:
            d, current, seen = 0, span.parent_span_id, set()
            while current in parents and current not in seen:
                seen.add(current)
                d, current = d + 1, parents[current]
            return d

        for child in sorted(trace.spans[1:], key=lambda s: (depth(s), s.start_time)):
            o = start(child, contexts.get(child.parent_span_id or "", contexts[trace.root.span_id]))
            contexts[child.span_id] = otel.set_span_in_context(o)
            o.end(end_time=int(child.end_time * _NS))
        root.end(end_time=int(trace.root.end_time * _NS))

    def shutdown(self) -> None:
        """Flush pending spans; call once at exit."""
        self._provider.shutdown()
