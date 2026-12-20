"""Domain events and messages -> JSON for clients (SSE frames, stdio lines).

The serializer is generic: a frame's name is the event's snake_case class name and
its body is the dataclass as JSON, so a new domain event needs no change here.
Vendor `raw` data is stripped everywhere: it is for the provider, not for clients.

Sub-agent events (phase 6) become one flat `subagent_event` frame:
`{"agent": "explorer-1" (or "worker-1/explorer-2" when nested), "role", "depth",
"call_id" (the main agent's spawn_agent call), "name": <inner event name>, "event": {...}}`.
Their text / reasoning deltas and approval requests are not forwarded: only the
report reaches the main agent, and a client only needs progress.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from enum import Enum
from typing import Any

from ..domain import ApprovalRequested, DomainEvent, ReasoningDelta, SubagentEvent, TextDelta

_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")
# The approval adapters send their own `approval_required` frame carrying the id the client must answer.
SKIPPED = (ApprovalRequested,)
SKIPPED_FROM_SUBAGENTS = (ApprovalRequested, TextDelta, ReasoningDelta)


def event_name(event: object) -> str:
    return _CAMEL.sub("_", type(event).__name__).lower()


def to_jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)
                if f.name != "raw"}  # vendor echo data is not for clients
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, float):
        return round(value, 3)
    return value


def strip_raw(value: Any) -> Any:
    """An encoded message (persistence codec format) without vendor `raw` data."""
    if isinstance(value, dict):
        return {k: strip_raw(v) for k, v in value.items() if k != "raw"}
    if isinstance(value, list):
        return [strip_raw(v) for v in value]
    return value


def subagent_frame(event: SubagentEvent) -> dict[str, Any] | None:
    """The flat payload of a sub-agent event, or None when it is not forwarded."""
    path, inner = event.innermost()
    if isinstance(inner, SKIPPED_FROM_SUBAGENTS):
        return None
    last = event
    while isinstance(last.event, SubagentEvent):
        last = last.event
    return {"agent": "/".join(path), "role": last.role, "depth": last.depth, "call_id": event.call_id,
            "name": event_name(inner), "event": to_jsonable(inner)}


def event_frame(event: DomainEvent) -> tuple[str, Any] | None:
    """(name, body) of the frame a client receives for `event`, or None when it is not forwarded."""
    if isinstance(event, SKIPPED):
        return None
    if isinstance(event, SubagentEvent):
        data = subagent_frame(event)
        return None if data is None else ("subagent_event", data)
    return event_name(event), to_jsonable(event)
