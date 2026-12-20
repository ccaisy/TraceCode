"""Run result files: `evals/results/<run_id>.jsonl`.

    {"type": "run", "run_id": "...", "provider": "deepseek", "model": "...", "effort": "high", ...}
    {"type": "attempt", "task_id": "...", "attempt": 0, "passed": true, "failure": null, ...}
    ...

Attempt lines are appended as attempts finish, so an interrupted run keeps what
it already measured. Sessions and traces of the run live next to the file, in
`evals/results/<run_id>/sessions/` and `.../traces/`.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from . import RESULTS_DIR


@dataclass
class RunHeader:
    run_id: str
    started_at: str
    provider: str
    model: str
    effort: str
    repeat: int = 1
    concurrency: int = 1
    max_retries: int = 3
    task_ids: list[str] = field(default_factory=list)
    filters: dict[str, Any] = field(default_factory=dict)
    judge: str | None = None
    git: dict[str, Any] = field(default_factory=dict)
    # Harness switches (phase 4): context_window (simulated, tokens), compact, planning, offload.
    variant: dict[str, Any] = field(default_factory=dict)

    @property
    def variant_label(self) -> str:
        v = self.variant
        parts = []
        if v.get("context_window"):
            parts.append(f"window {int(v['context_window']) // 1000}k")
        parts += [f"no {name}" for name in ("compact", "planning", "offload") if v.get(name) is False]
        return ", ".join(parts)

    @property
    def label(self) -> str:
        extra = self.variant_label
        return f"{self.provider}:{self.model}@{self.effort}" + (f" [{extra}]" if extra else "")


@dataclass
class AttemptRecord:
    task_id: str
    category: str
    attempt: int  # 0-based repetition index
    passed: bool
    failure: str | None  # failure category, None when passed
    outcome: str  # last turn's outcome, or timeout / error / setup_error
    tags: list[str] = field(default_factory=list)
    error: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)
    turns: int = 0
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: float | None = 0.0
    cost_without_cache: float | None = 0.0
    latency_ms: float = 0.0  # agent time: sum of turn durations
    wall_ms: float = 0.0  # setup + agent + checks
    ttft_ms: float | None = None
    model_ms: float = 0.0
    tool_ms: float = 0.0
    tool_calls: int = 0
    tool_errors: int = 0
    tool_denied: int = 0
    retries: int = 0
    compactions: int = 0  # phase 4
    reminders: int = 0
    offloaded: int = 0  # tool outputs moved to a file
    plan_writes: int = 0  # todo_write calls
    peak_input_tokens: int = 0  # largest prompt sent in one model call
    subagents: int = 0  # phase 6: sub-agents started (all depths); their usage is in the totals above
    subagent_input_tokens: int = 0
    subagent_output_tokens: int = 0
    subagent_cost: float | None = 0.0
    subagent_ms: float = 0.0  # wall time during which at least one sub-agent ran
    judge_input_tokens: int = 0
    judge_output_tokens: int = 0
    judge_cost: float | None = 0.0
    session_id: str = ""
    trace_ids: list[str] = field(default_factory=list)
    workspace: str | None = None  # kept workspace directory, if any
    started_at: str = ""

    @property
    def key(self) -> str:
        return f"{self.task_id}#{self.attempt + 1}"

    def failed_checks(self) -> list[dict[str, Any]]:
        return [c for c in self.checks if c.get("status") in ("fail", "error")]


@dataclass
class Run:
    header: RunHeader
    attempts: list[AttemptRecord]
    path: Path | None = None

    @property
    def artifacts(self) -> Path | None:
        return self.path.with_suffix("") if self.path else None


def _from_dict(cls: type, data: dict[str, Any]) -> Any:
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in names})  # tolerate newer/older fields


def _line(kind: str, obj: Any) -> str:
    return json.dumps({"type": kind, **asdict(obj)}, ensure_ascii=False, separators=(",", ":")) + "\n"


class ResultWriter:
    def __init__(self, path: Path, header: RunHeader) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_line("run", header), encoding="utf-8", newline="\n")

    def append(self, record: AttemptRecord) -> None:
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(_line("attempt", record))


def load_run(path: Path) -> Run:
    header: RunHeader | None = None
    attempts: list[AttemptRecord] = []
    text = path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as e:
            if lineno == len(text.splitlines()) and not text.endswith("\n"):
                break  # partial last line of an interrupted run
            raise ValueError(f"corrupt result file {path}:{lineno}: {e}") from e
        kind = data.pop("type", None)
        if kind == "run":
            header = _from_dict(RunHeader, data)
        elif kind == "attempt":
            attempts.append(_from_dict(AttemptRecord, data))
    if header is None:
        raise ValueError(f"{path}: no run header")
    return Run(header, attempts, path)


def run_files(results_dir: Path = RESULTS_DIR) -> list[Path]:
    """Result files, most recent first."""
    if not results_dir.is_dir():
        return []
    return sorted(results_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)


def resolve_run(ref: str | None, results_dir: Path = RESULTS_DIR) -> Path:
    """A path, a run id or unique prefix, or None / "latest" for the most recent run."""
    if ref and (path := Path(ref)).is_file():
        return path
    files = run_files(results_dir)
    if not files:
        raise FileNotFoundError(f"no eval runs in {results_dir}")
    if ref in (None, "latest"):
        return files[0]
    exact = [p for p in files if p.stem == ref]
    matches = exact or [p for p in files if p.stem.startswith(str(ref))]
    if not matches:
        raise FileNotFoundError(f"no eval run matches {ref!r} in {results_dir}")
    if len(matches) > 1:
        raise FileNotFoundError(f"{ref!r} is ambiguous: {', '.join(p.stem for p in matches[:5])}")
    return matches[0]
