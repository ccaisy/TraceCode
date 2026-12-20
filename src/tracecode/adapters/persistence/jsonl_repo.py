"""Append-only JSONL session storage: one file per session.

    {"type": "session", "version": 1, "id": "...", "created_at": "...", "workspace": "..."}
    {"type": "message", "ts": "...", "message": {...}}
    {"type": "checkpoint", "ts": "...", "checkpoint": {"upto": 42, "summary": "...", ...}}   (phase 4)
    ...

The file mirrors the Session invariant: lines are only ever appended. A line
cut short by a crash is dropped (and truncated away) on the next load.
Checkpoints index into the message list, so on load all messages are restored
first and the checkpoints applied after them; readers that predate phase 4 skip
the unknown record type and see the full history.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...application.ports import SessionNotFoundError, SessionSummary
from ...domain import Message, Principal, Session, TextBlock
from .codec import FORMAT_VERSION, decode_checkpoint, decode_message, encode_checkpoint, encode_message

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_TITLE_CHARS = 60


def session_dir_for(home: Path, workspace: Path) -> Path:
    """Per-workspace session directory under `home`, e.g. ~/.tracecode/sessions/TraceCode-1a2b3c4d5e."""
    resolved = workspace.resolve()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", resolved.name).strip("-")[:40] or "root"
    digest = hashlib.sha256(os.path.normcase(str(resolved)).encode("utf-8")).hexdigest()[:10]
    return home / "sessions" / f"{slug}-{digest}"


def _now() -> datetime:
    return datetime.now(UTC)


class JsonlSessionRepository:
    def __init__(
        self,
        directory: Path,
        *,
        workspace: Path | None = None,
        clock: Callable[[], datetime] = _now,
        prefix_match: bool = True,
    ) -> None:
        """`prefix_match=False` (the service) accepts exact session ids only."""
        self.directory = Path(directory)
        self._prefix_match = prefix_match
        self._workspace = str(workspace.resolve()) if workspace else None
        self._clock = clock
        self._persisted: dict[str, tuple[int, int]] = {}  # session id -> (messages, checkpoints) on disk

    # -------------------------------------------------------------- writes

    def create(self, session: Session) -> None:
        """Write the header of a new, empty session so it can be loaded and listed."""
        path = self._path(session.id)
        if path.exists():
            raise ValueError(f"session {session.id} already exists")
        self.directory.mkdir(parents=True, exist_ok=True)
        header = {"type": "session", "version": FORMAT_VERSION, "id": session.id,
                  "created_at": self._clock().isoformat()}
        if self._workspace:
            header["workspace"] = self._workspace
        with path.open("x", encoding="utf-8", newline="\n") as f:
            f.write(_dumps(header) + "\n")
        self._persisted[session.id] = (0, 0)

    def sync(self, session: Session) -> None:
        path = self._path(session.id)
        stored = self._persisted.get(session.id)
        if stored is None:
            stored = self._count_records(path) if path.exists() else (0, 0)
        done, cp_done = stored
        messages, checkpoints = session.messages, session.checkpoints
        if len(messages) < done or len(checkpoints) < cp_done:
            raise RuntimeError(f"session {session.id} is shorter than its stored history")
        if len(messages) > done or len(checkpoints) > cp_done:
            now = self._clock().isoformat()
            lines: list[str] = []
            if not path.exists():
                self.directory.mkdir(parents=True, exist_ok=True)
                header = {"type": "session", "version": FORMAT_VERSION, "id": session.id, "created_at": now}
                if self._workspace:
                    header["workspace"] = self._workspace
                lines.append(_dumps(header))
            lines.extend(_dumps({"type": "message", "ts": now, "message": encode_message(m)}) for m in messages[done:])
            lines.extend(_dumps({"type": "checkpoint", "ts": now, "checkpoint": encode_checkpoint(c)})
                         for c in checkpoints[cp_done:])
            # One write call per sync keeps a crash from interleaving half-records.
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(lines) + "\n")
        self._persisted[session.id] = (len(messages), len(checkpoints))

    # --------------------------------------------------------------- reads

    def load(self, session_id: str) -> Session:
        path = self._find(session_id)
        records = _read_records(path, repair=True)
        header = next((r for r in records if r.get("type") == "session"), {})
        messages = [decode_message(r["message"]) for r in records if r.get("type") == "message"]
        checkpoints = [decode_checkpoint(r["checkpoint"]) for r in records if r.get("type") == "checkpoint"]
        sid = header.get("id") or path.stem
        session = Session.restore(sid, messages, checkpoints)
        self._persisted[sid] = (len(messages), len(checkpoints))
        # A crash between a tool call and its result leaves the call dangling;
        # answer it so the next turn starts from a valid history.
        session.close_pending("Not executed: the session was interrupted before this tool ran.")
        return session

    def read_messages(self, session_id: str) -> tuple[str, list[Message]]:
        """Full id and stored messages, read-only (no crash repair, no backfill)."""
        path = self._find(session_id)
        records = _read_records(path, repair=False)
        header = next((r for r in records if r.get("type") == "session"), {})
        return header.get("id") or path.stem, [decode_message(r["message"]) for r in records
                                               if r.get("type") == "message"]

    def list_sessions(self, limit: int = 20) -> list[SessionSummary]:
        if not self.directory.is_dir():
            return []
        files = sorted(self.directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        out: list[SessionSummary] = []
        for path in files[:limit]:
            try:
                out.append(self._summary(path))
            except (OSError, ValueError, KeyError):
                continue  # unreadable file: skip it in the listing
        return out

    # ------------------------------------------------------------- helpers

    def _path(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise ValueError(f"invalid session id: {session_id!r}")
        return self.directory / f"{session_id}.jsonl"

    def _find(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise SessionNotFoundError(f"invalid session id: {session_id!r}")
        exact = self.directory / f"{session_id}.jsonl"
        if exact.is_file():
            return exact
        if not self._prefix_match:
            raise SessionNotFoundError(f"no session {session_id!r}")
        matches = sorted(self.directory.glob(f"{session_id}*.jsonl")) if self.directory.is_dir() else []
        if not matches:
            raise SessionNotFoundError(f"no session matches {session_id!r}")
        if len(matches) > 1:
            raise SessionNotFoundError(f"{session_id!r} is ambiguous ({len(matches)} sessions match)")
        return matches[0]

    def _count_records(self, path: Path) -> tuple[int, int]:
        records = _read_records(path, repair=True)
        return (sum(1 for r in records if r.get("type") == "message"),
                sum(1 for r in records if r.get("type") == "checkpoint"))

    def _summary(self, path: Path) -> SessionSummary:
        records = _read_records(path, repair=False)
        header = next((r for r in records if r.get("type") == "session"), {})
        title = ""
        count = 0
        for r in records:
            if r.get("type") != "message":
                continue
            count += 1
            if not title and r["message"]["role"] == "user":
                message = decode_message(r["message"])
                # First text block only: context providers append <memory> etc. as later blocks.
                text = next((b.text for b in message.blocks if isinstance(b, TextBlock) and b.text.strip()), "")
                title = " ".join(text.split())[:_TITLE_CHARS]
        updated = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        return SessionSummary(
            id=header.get("id") or path.stem,
            created_at=header.get("created_at", updated),
            updated_at=updated,
            message_count=count,
            title=title,
        )


def _dumps(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _read_records(path: Path, *, repair: bool) -> list[dict[str, Any]]:
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        # Trailing partial line from an interrupted write: drop it.
        cut = data.rfind(b"\n") + 1
        if repair:
            with path.open("r+b") as f:
                f.truncate(cut)
        data = data[:cut]
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(data.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise ValueError(f"corrupt session file {path}:{lineno}: {e}") from e
    return records


class OwnerScopedSessionStore:
    """SessionStorePort over JSONL: one directory per owner,
    `<root>/<tenant>/<user>/`. Principal ids are validated, so the path cannot
    escape the root, and an id from another owner's directory is simply not found."""

    def __init__(self, root: Path, clock: Callable[[], datetime] = _now) -> None:
        self.root = Path(root)
        self._clock = clock
        self._repos: dict[Principal, JsonlSessionRepository] = {}

    def directory_for(self, owner: Principal) -> Path:
        return self.root / owner.tenant_id / owner.user_id

    def for_owner(self, owner: Principal) -> JsonlSessionRepository:
        repo = self._repos.get(owner)
        if repo is None:
            repo = JsonlSessionRepository(self.directory_for(owner), clock=self._clock, prefix_match=False)
            self._repos[owner] = repo
        return repo

    def purge_owner(self, owner: Principal) -> int:
        """Delete every session of `owner` ("delete my data"). Returns files removed."""
        self._repos.pop(owner, None)
        directory = self.directory_for(owner)
        if not directory.is_dir():
            return 0
        removed = 0
        for path in directory.glob("*.jsonl"):
            path.unlink()
            removed += 1
        return removed
