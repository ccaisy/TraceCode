"""Permission audit log (phase 4): a `before_tool` hook that appends one JSON line
per tool call that needed a permission decision - who decided (rule / user /
session "always" / policy) and what the call touched.

    ~/.tracecode/audit/<workspace>-<hash>.jsonl
    {"ts": "...", "session_id": "...", "call_id": "...", "tool": "shell", "subject": "git push",
     "decision": "deny", "by": "rule", "rule": "shell(git push*)"}

Read-only calls allowed by their effect are skipped unless `include_auto`.
The hook never blocks; a write failure is reported once by the hook pipeline.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from ...application import Hook, ToolCheck

_SUBJECT_CHARS = 500


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class PermissionAuditLog(Hook):
    def __init__(self, path: Path, *, include_auto: bool = False, clock: Callable[[], str] = _now) -> None:
        self.path = Path(path)
        self.include_auto = include_auto
        self._clock = clock

    async def before_tool(self, check: ToolCheck) -> str | None:
        if check.decided_by == "auto" and not self.include_auto:
            return None
        key = check.spec.permission_key
        subject = check.call.input.get(key) if key else None
        record = {
            "ts": self._clock(), "session_id": check.session_id, "call_id": check.call.id,
            "tool": check.call.name, "effect": check.spec.effect.value,
            "subject": str(subject)[:_SUBJECT_CHARS] if subject is not None else None,
            "decision": check.decision.value, "by": check.decided_by, "rule": check.rule,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return None
