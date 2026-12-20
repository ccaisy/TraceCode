"""Append-only JSONL trace store: one file per session, one line per span.

    {"type": "span", "trace_id": "...", "span_id": "...", "parent_span_id": null,
     "name": "turn", "start": "2026-11-29T07:02:00.123456+00:00", "duration_ms": 812.4,
     "status": "ok", "attributes": {...}, "events": [{"name": "retry", "time": "...", "attributes": {...}}]}

A finished turn is written with a single `write` call, root span first. A line
cut short by a crash is ignored on read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...application.tracing import Span, SpanEvent, Trace

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _epoch(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def span_to_record(span: Span) -> dict[str, Any]:
    return {
        "type": "span",
        "trace_id": span.trace_id,
        "span_id": span.span_id,
        "parent_span_id": span.parent_span_id,
        "name": span.name,
        "start": _iso(span.start_time),
        "duration_ms": round(span.duration_ms, 3),
        "status": span.status,
        "attributes": span.attributes,
        "events": [{"name": e.name, "time": _iso(e.time), "attributes": dict(e.attributes)} for e in span.events],
    }


def span_from_record(r: dict[str, Any]) -> Span:
    return Span(
        trace_id=r["trace_id"],
        span_id=r["span_id"],
        parent_span_id=r.get("parent_span_id"),
        name=r["name"],
        start_time=_epoch(r["start"]),
        duration_ms=float(r.get("duration_ms", 0.0)),
        status=r.get("status", "ok"),
        attributes=dict(r.get("attributes") or {}),
        events=[SpanEvent(e["name"], _epoch(e["time"]), dict(e.get("attributes") or {})) for e in r.get("events", [])],
    )


def traces_from_spans(spans: Iterable[Span], session_id: str = "") -> list[Trace]:
    """Group spans into traces (root = the span whose parent is not in the trace), oldest first."""
    by_trace: dict[str, list[Span]] = {}
    for s in spans:
        by_trace.setdefault(s.trace_id, []).append(s)
    traces: list[Trace] = []
    for trace_id, group in by_trace.items():
        ids = {s.span_id for s in group}
        roots = [s for s in group if s.parent_span_id not in ids]
        if len(roots) != 1:
            continue  # incomplete trace: skip rather than guess
        root = roots[0]
        rest = sorted((s for s in group if s is not root), key=lambda s: s.start_time)
        sid = session_id or str(root.attributes.get("session_id", ""))
        traces.append(Trace(trace_id, sid, (root, *rest)))
    return sorted(traces, key=lambda t: t.root.start_time)


def read_trace_file(path: Path) -> list[Trace]:
    spans: list[Span] = []
    data = path.read_text(encoding="utf-8")
    lines = data.split("\n")
    if lines and not data.endswith("\n"):
        lines = lines[:-1]  # trailing partial line from an interrupted write
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"corrupt trace file {path}:{lineno}: {e}") from e
        if record.get("type") == "span":
            spans.append(span_from_record(record))
    return traces_from_spans(spans, session_id=path.stem)


class JsonlTraceStore:
    """TraceStorePort over `<directory>/<session_id>.jsonl`."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def path_for(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise ValueError(f"invalid session id: {session_id!r}")
        return self.directory / f"{session_id}.jsonl"

    def export(self, trace: Trace) -> None:
        path = self.path_for(trace.session_id)
        self.directory.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(span_to_record(s), ensure_ascii=False, separators=(",", ":")) + "\n"
                       for s in trace.spans)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def load(self, session_id: str) -> list[Trace]:
        path = self.path_for(session_id)
        return read_trace_file(path) if path.is_file() else []

    def session_ids(self) -> list[str]:
        """Sessions with traces, most recently written first."""
        if not self.directory.is_dir():
            return []
        files = sorted(self.directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [p.stem for p in files]
