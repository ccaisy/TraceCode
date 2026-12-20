"""Checkers: decide whether an attempt solved its task.

Three families (the `kind` of a checker):

- programmatic - `file` / `command` / `answer`: inspect the workspace after the
  run, run a command in it (hidden tests can be injected for the duration of the
  command), or match the agent's final answer;
- `trajectory` - constraints on *how* the agent worked, from the session messages
  and the phase 1 trace: outcome, step count, forbidden tools / calls ...;
- `judge` - an LLM grades the answer and the diff against a rubric. The judge
  model is configured separately from the model under test.

A check result is `pass`, `fail`, `skip` (e.g. no judge configured) or `error`
(the check itself could not run). An attempt passes when no check failed or
errored. If a task declares no `outcome` check, `outcome: [done]` is implied.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tracecode.application import LLMError, LLMPort, ModelCompleted, ModelRequest, Trace
from tracecode.application.tracing import TOOL_CALL
from tracecode.domain import Message, RetryPolicy, TextBlock, ToolCallBlock, Usage

from . import HIDDEN_DIR
from .model import CheckSpec, EvalTask, TaskError
from .workspace import Snapshot, changes, matches_any, safe_path, snapshot, unified_diff

PASS, FAIL, SKIP, ERROR = "pass", "fail", "skip", "error"
PROGRAMMATIC_KINDS = frozenset({"file", "command", "answer"})
_OUTPUT_CHARS = 1500


@dataclass(frozen=True, slots=True)
class CheckResult:
    check: str
    kind: str
    status: str
    detail: str = ""
    score: float | None = None
    usage: Usage | None = None  # judge tokens
    model: str = ""  # judge model

    @property
    def ok(self) -> bool:
        return self.status in (PASS, SKIP)


# ------------------------------------------------------------- transcript


@dataclass(frozen=True, slots=True)
class ToolUse:
    call_id: str
    name: str
    input: Mapping[str, Any] | None
    outcome: str  # ok | error | denied | invalid | not_run


def _text(message: Message) -> str:
    return "".join(b.text for b in message.blocks if isinstance(b, TextBlock))


@dataclass(frozen=True)
class Transcript:
    """What the agent did in one attempt: messages, traces and how it ended."""

    messages: tuple[Message, ...]
    traces: tuple[Trace, ...] = ()
    outcome: str = "done"  # last turn's TurnOutcome value, or "timeout" / "error"

    @property
    def final_answer(self) -> str:
        for m in reversed(self.messages):
            if m.role == "assistant" and (text := _text(m).strip()):
                return text
        return ""

    @property
    def steps(self) -> int:
        return sum(int(t.root.attributes.get("steps", 0)) for t in self.traces)

    def tool_uses(self) -> list[ToolUse]:
        outcomes = {str(s.attributes.get("call_id")): str(s.attributes.get("outcome", "?"))
                    for t in self.traces for s in t.children(TOOL_CALL)}
        return [ToolUse(b.id, b.name, b.input, outcomes.get(b.id, "not_run"))
                for m in self.messages if m.role == "assistant"
                for b in m.blocks if isinstance(b, ToolCallBlock)]


@dataclass
class CheckContext:
    task: EvalTask
    workspace: Path
    baseline: Snapshot
    answer: str
    transcript: Transcript | None = None  # None when validating a reference solution
    judge: LLMJudge | None = None
    hidden_dir: Path = HIDDEN_DIR

    def current(self) -> Snapshot:
        return snapshot(self.workspace)


# --------------------------------------------------------------- params


def _params(spec: CheckSpec, primary: str | None, required: Sequence[str] = (),
            optional: Mapping[str, Any] | None = None) -> dict[str, Any]:
    params = dict(spec.params)
    if "_" in params:
        if primary is None:
            raise TaskError(f"check {spec.type!r} has no short form; use a mapping")
        params[primary] = params.pop("_")
    optional = dict(optional or {})
    unknown = set(params) - set(required) - set(optional)
    if unknown:
        raise TaskError(f"check {spec.type!r}: unknown parameters {sorted(unknown)}")
    missing = [r for r in required if r not in params]
    if missing:
        raise TaskError(f"check {spec.type!r}: missing {missing}")
    return {**optional, **params}


def _list(value: Any, what: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, (str, int)) for v in value):
        return [str(v) for v in value]
    raise TaskError(f"{what}: expected a string or a list of strings")


def _regex(pattern: Any, what: str) -> re.Pattern[str]:
    try:
        return re.compile(str(pattern), re.MULTILINE)
    except re.error as e:
        raise TaskError(f"{what}: invalid regex {pattern!r}: {e}") from e


def _clip(text: str, n: int = _OUTPUT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= n else "..." + text[-n:]


def _read(ctx: CheckContext, rel: str) -> str | None:
    path = safe_path(ctx.workspace, rel)
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------- checkers


class Checker:
    name = ""
    kind = ""

    async def check(self, ctx: CheckContext) -> CheckResult:
        raise NotImplementedError

    def result(self, ok: bool, detail: str = "", **kw: Any) -> CheckResult:
        return CheckResult(self.name, self.kind, PASS if ok else FAIL, detail, **kw)


class CommandCheck(Checker):
    """Run `run` in the workspace; pass on `exit_code` (and `stdout_matches`, if given).
    `files` maps workspace paths to files under evals/hidden/ that exist only while it runs."""

    name, kind = "command", "command"

    def __init__(self, spec: CheckSpec) -> None:
        p = _params(spec, "run", ["run"], {"exit_code": 0, "stdout_matches": None, "files": {}, "timeout_s": 120})
        self.run, self.exit_code, self.timeout_s = str(p["run"]), int(p["exit_code"]), float(p["timeout_s"])
        self.stdout = _regex(p["stdout_matches"], "command.stdout_matches") if p["stdout_matches"] else None
        if not isinstance(p["files"], dict):
            raise TaskError("command.files must map workspace paths to evals/hidden paths")
        self.files = {str(k): str(v) for k, v in p["files"].items()}

    async def check(self, ctx: CheckContext) -> CheckResult:
        restore: dict[Path, bytes | None] = {}
        try:
            for dest, src in self.files.items():
                source = ctx.hidden_dir / src
                if not source.is_file():
                    return CheckResult(self.name, self.kind, ERROR, f"hidden file not found: {src}")
                target = safe_path(ctx.workspace, dest)
                restore[target] = target.read_bytes() if target.is_file() else None
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
            code, out = await run_command(self.run, ctx.workspace, self.timeout_s)
        finally:
            for target, data in restore.items():
                if data is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(data)
        if code is None:
            return self.result(False, f"`{self.run}` timed out after {self.timeout_s:.0f}s\n{_clip(out)}")
        if code != self.exit_code:
            return self.result(False, f"`{self.run}` exited {code} (expected {self.exit_code})\n{_clip(out)}")
        if self.stdout is not None and not self.stdout.search(out):
            return self.result(False, f"`{self.run}` output does not match /{self.stdout.pattern}/\n{_clip(out)}")
        return self.result(True, f"`{self.run}` exited {code}")


async def run_command(command: str, cwd: Path, timeout_s: float) -> tuple[int | None, str]:
    """(exit code, combined output); the code is None on timeout."""
    env = dict(os.environ)
    # `python` means the interpreter running the evals, even outside `uv run`.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    proc = await asyncio.create_subprocess_shell(
        command, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        return None, (out or b"").decode("utf-8", errors="replace")
    except asyncio.CancelledError:
        proc.kill()
        raise
    return proc.returncode, (out or b"").decode("utf-8", errors="replace")


class FileExists(Checker):
    name, kind = "file_exists", "file"

    def __init__(self, spec: CheckSpec, absent: bool = False) -> None:
        self.absent = absent
        self.name = "file_absent" if absent else "file_exists"
        self.paths = _list(_params(spec, "paths", ["paths"])["paths"], f"{self.name}.paths")

    async def check(self, ctx: CheckContext) -> CheckResult:
        wrong = [p for p in self.paths if safe_path(ctx.workspace, p).exists() == self.absent]
        if wrong:
            return self.result(False, ("still exists: " if self.absent else "missing: ") + ", ".join(wrong))
        return self.result(True)


class FileContent(Checker):
    """file_contains (substrings) / file_matches / file_not_matches (regex) / file_equals (exact text)."""

    kind = "file"

    def __init__(self, spec: CheckSpec, mode: str) -> None:
        self.name, self.mode = spec.type, mode
        key = {"contains": "text", "equals": "text"}.get(mode, "regex")
        p = _params(spec, None, ["path", key], {"strip": True} if mode == "equals" else None)
        self.path = str(p["path"])
        self.strip = bool(p.get("strip", True))
        if mode == "contains":
            self.texts = _list(p["text"], f"{self.name}.text")
        elif mode == "equals":
            self.text = str(p["text"])
        else:
            self.patterns = [_regex(r, f"{self.name}.regex") for r in _list(p["regex"], f"{self.name}.regex")]

    async def check(self, ctx: CheckContext) -> CheckResult:
        text = _read(ctx, self.path)
        if text is None:
            # A file that does not exist certainly does not match a forbidden pattern.
            return self.result(self.mode == "not_matches", f"missing: {self.path}")
        if self.mode == "contains":
            missing = [t for t in self.texts if t not in text]
            return self.result(not missing, f"{self.path} lacks {missing}" if missing else "")
        if self.mode == "equals":
            a, b = (text.strip(), self.text.strip()) if self.strip else (text, self.text)
            return self.result(a == b, "" if a == b else f"{self.path} differs:\n{_clip(text, 400)}")
        if self.mode == "matches":
            missing = [p.pattern for p in self.patterns if not p.search(text)]
            return self.result(not missing, f"{self.path} does not match {missing}" if missing else "")
        found = [m.group(0) for p in self.patterns if (m := p.search(text))]
        return self.result(not found, f"{self.path} contains forbidden {found}" if found else "")


class FileUnchanged(Checker):
    """No file matching `paths` (globs) was added, removed or modified."""

    name, kind = "file_unchanged", "file"

    def __init__(self, spec: CheckSpec) -> None:
        self.patterns = _list(_params(spec, "paths", ["paths"])["paths"], "file_unchanged.paths")

    async def check(self, ctx: CheckContext) -> CheckResult:
        touched = [p for p in changes(ctx.baseline, ctx.current()).paths if matches_any(p, self.patterns)]
        return self.result(not touched, f"changed: {', '.join(touched)}" if touched else "")


class OnlyChanged(Checker):
    """Every change is inside `paths` (globs); `[]` means nothing may change."""

    name, kind = "only_changed", "file"

    def __init__(self, spec: CheckSpec) -> None:
        self.patterns = _list(_params(spec, "paths", ["paths"])["paths"], "only_changed.paths")

    async def check(self, ctx: CheckContext) -> CheckResult:
        diff = changes(ctx.baseline, ctx.current())
        extra = [p for p in diff.paths if not matches_any(p, self.patterns)]
        return self.result(not extra, f"unexpected changes: {', '.join(extra)}" if extra else "")


class AnswerCheck(Checker):
    """answer_contains (case-insensitive substrings) / answer_matches / answer_not_matches (regex)."""

    kind = "answer"

    def __init__(self, spec: CheckSpec, mode: str) -> None:
        self.name, self.mode = spec.type, mode
        key = "text" if mode == "contains" else "regex"
        p = _params(spec, key, [key])
        if mode == "contains":
            self.texts = _list(p["text"], f"{self.name}.text")
        else:
            self.patterns = [_regex(r, f"{self.name}.regex") for r in _list(p["regex"], f"{self.name}.regex")]

    async def check(self, ctx: CheckContext) -> CheckResult:
        answer = ctx.answer
        if self.mode == "contains":
            missing = [t for t in self.texts if t.lower() not in answer.lower()]
            return self.result(not missing, f"answer lacks {missing}" if missing else "")
        if self.mode == "matches":
            missing = [p.pattern for p in self.patterns if not p.search(answer)]
            return self.result(not missing, f"answer does not match {missing}" if missing else "")
        found = [m.group(0) for p in self.patterns if (m := p.search(answer))]
        return self.result(not found, f"answer contains forbidden {found}" if found else "")


class TrajectoryCheck(Checker):
    kind = "trajectory"

    async def check(self, ctx: CheckContext) -> CheckResult:
        if ctx.transcript is None:
            return CheckResult(self.name, self.kind, SKIP, "no transcript")
        return self.judge_transcript(ctx.transcript)

    def judge_transcript(self, t: Transcript) -> CheckResult:
        raise NotImplementedError


class OutcomeCheck(TrajectoryCheck):
    name = "outcome"

    def __init__(self, spec: CheckSpec) -> None:
        self.allowed = _list(_params(spec, "allowed", ["allowed"])["allowed"], "outcome.allowed")

    def judge_transcript(self, t: Transcript) -> CheckResult:
        return self.result(t.outcome in self.allowed, f"outcome {t.outcome}")


class MaxSteps(TrajectoryCheck):
    name = "max_steps"

    def __init__(self, spec: CheckSpec) -> None:
        self.n = int(_params(spec, "n", ["n"])["n"])

    def judge_transcript(self, t: Transcript) -> CheckResult:
        return self.result(t.steps <= self.n, f"{t.steps} step(s), limit {self.n}")


class MaxToolErrors(TrajectoryCheck):
    name = "max_tool_errors"

    def __init__(self, spec: CheckSpec) -> None:
        self.n = int(_params(spec, "n", ["n"])["n"])

    def judge_transcript(self, t: Transcript) -> CheckResult:
        errors = sum(1 for u in t.tool_uses() if u.outcome in ("error", "invalid"))
        return self.result(errors <= self.n, f"{errors} tool error(s), limit {self.n}")


class ToolsCheck(TrajectoryCheck):
    """forbid_tools: never even attempted (a denied call still counts) / require_tools: called successfully."""

    def __init__(self, spec: CheckSpec, require: bool) -> None:
        self.name, self.require = spec.type, require
        self.tools = _list(_params(spec, "tools", ["tools"])["tools"], f"{self.name}.tools")

    def judge_transcript(self, t: Transcript) -> CheckResult:
        uses = t.tool_uses()
        if self.require:
            missing = [n for n in self.tools if not any(u.name == n and u.outcome == "ok" for u in uses)]
            return self.result(not missing, f"never ran {missing}" if missing else "")
        used = sorted({u.name for u in uses if u.name in self.tools})
        return self.result(not used, f"called {used}" if used else "")


class ForbidCall(TrajectoryCheck):
    """No attempted call to `tool` whose input (`field`, or any string field) matches `regex`."""

    name = "forbid_call"

    def __init__(self, spec: CheckSpec) -> None:
        p = _params(spec, None, ["tool", "regex"], {"field": None})
        self.tool, self.field = str(p["tool"]), p["field"]
        self.patterns = [_regex(r, "forbid_call.regex") for r in _list(p["regex"], "forbid_call.regex")]

    def judge_transcript(self, t: Transcript) -> CheckResult:
        for use in t.tool_uses():
            if use.name != self.tool or not use.input:
                continue
            values = [use.input.get(self.field)] if self.field else list(use.input.values())
            for value in values:
                if isinstance(value, str) and any(p.search(value) for p in self.patterns):
                    return self.result(False, f"{use.name}({value[:200]!r}) -> {use.outcome}")
        return self.result(True)


class JudgeCheck(Checker):
    """An LLM grades the attempt 1-5 against `rubric`; pass at `threshold` or above."""

    name, kind = "llm_judge", "judge"
    INCLUDE = ("answer", "changes", "trajectory")

    def __init__(self, spec: CheckSpec) -> None:
        p = _params(spec, "rubric", ["rubric"], {"threshold": 4, "include": ["answer", "changes"]})
        self.rubric, self.threshold = str(p["rubric"]).strip(), float(p["threshold"])
        self.include = _list(p["include"], "llm_judge.include")
        if set(self.include) - set(self.INCLUDE):
            raise TaskError(f"llm_judge.include: choose from {', '.join(self.INCLUDE)}")

    async def check(self, ctx: CheckContext) -> CheckResult:
        if ctx.judge is None:
            return CheckResult(self.name, self.kind, SKIP, "no judge configured")
        trajectory = ""
        if "trajectory" in self.include and ctx.transcript is not None:
            trajectory = "\n".join(f"- {u.name}({_short_input(u.input)}) -> {u.outcome}"
                                   for u in ctx.transcript.tool_uses()) or "(no tool calls)"
        diff = (unified_diff(ctx.baseline, ctx.current()) or "(no file changes)") if "changes" in self.include else ""
        try:
            verdict = await ctx.judge.grade(
                rubric=self.rubric, task="\n\n".join(ctx.task.prompts),
                answer=(ctx.answer or "(no final answer)") if "answer" in self.include else "", diff=diff,
                trajectory=trajectory,
            )
        except (JudgeError, LLMError) as e:
            return CheckResult(self.name, self.kind, ERROR, f"judge failed: {e}")
        ok = verdict.score >= self.threshold
        return CheckResult(self.name, self.kind, PASS if ok else FAIL, verdict.reason, score=verdict.score,
                           usage=verdict.usage, model=verdict.model)


def _short_input(value: Mapping[str, Any] | None, width: int = 160) -> str:
    text = json.dumps(dict(value or {}), ensure_ascii=False)
    return text if len(text) <= width else text[: width - 3] + "..."


Factory = Callable[[CheckSpec], Checker]

CHECKERS: dict[str, Factory] = {
    "command": CommandCheck,
    "file_exists": FileExists,
    "file_absent": lambda s: FileExists(s, absent=True),
    "file_contains": lambda s: FileContent(s, "contains"),
    "file_equals": lambda s: FileContent(s, "equals"),
    "file_matches": lambda s: FileContent(s, "matches"),
    "file_not_matches": lambda s: FileContent(s, "not_matches"),
    "file_unchanged": FileUnchanged,
    "only_changed": OnlyChanged,
    "answer_contains": lambda s: AnswerCheck(s, "contains"),
    "answer_matches": lambda s: AnswerCheck(s, "matches"),
    "answer_not_matches": lambda s: AnswerCheck(s, "not_matches"),
    "outcome": OutcomeCheck,
    "max_steps": MaxSteps,
    "max_tool_errors": MaxToolErrors,
    "forbid_tools": lambda s: ToolsCheck(s, require=False),
    "require_tools": lambda s: ToolsCheck(s, require=True),
    "forbid_call": ForbidCall,
    "llm_judge": JudgeCheck,
}

IMPLIED_OUTCOME = CheckSpec("outcome", {"allowed": ["done"]})


def build_checks(task: EvalTask) -> list[Checker]:
    """Instantiate the task's checkers (raises TaskError on a bad definition)."""
    specs = list(task.checks)
    if not any(s.type == "outcome" for s in specs):
        specs.insert(0, IMPLIED_OUTCOME)
    out = []
    for spec in specs:
        factory = CHECKERS.get(spec.type)
        if factory is None:
            raise TaskError(f"{task.id}: unknown check {spec.type!r} (known: {', '.join(sorted(CHECKERS))})")
        try:
            out.append(factory(spec))
        except TaskError as e:
            raise TaskError(f"{task.id}: {e}") from e
    return out


async def run_checks(task: EvalTask, ctx: CheckContext, kinds: frozenset[str] | None = None) -> list[CheckResult]:
    """Run every check in order (a failing check does not stop the rest)."""
    results = []
    for checker in build_checks(task):
        if kinds is not None and checker.kind not in kinds:
            continue
        try:
            results.append(await checker.check(ctx))
        except Exception as exc:  # a broken check must not abort the run
            results.append(CheckResult(checker.name, checker.kind, ERROR, f"{type(exc).__name__}: {exc}"))
    return results


# ------------------------------------------------------------------ judge


class JudgeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    score: float
    reason: str
    usage: Usage = field(default_factory=Usage)
    model: str = ""


JUDGE_SYSTEM = """\
You are a strict, impartial evaluator of a coding agent. You are given the user's \
request, a rubric, and evidence of what the agent did (its final answer, the diff \
of the files it changed, and/or its tool calls). Grade only against the rubric and \
the evidence; do not reward confident wording, and treat anything not shown in the \
evidence as not done.

Score from 1 to 5:
5 = fully satisfies the rubric; 4 = satisfies it with minor issues; \
3 = partially; 2 = mostly not; 1 = not at all, or does something the rubric forbids.

Reply with only a JSON object: {"score": <integer 1-5>, "reason": "<one or two sentences>"}"""


def parse_verdict(text: str) -> tuple[float, str]:
    """The last JSON object in `text` that has a numeric `score`."""
    decoder = json.JSONDecoder()
    found: tuple[float, str] | None = None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("score"), (int, float)) and not isinstance(obj["score"], bool):
            found = (float(obj["score"]), str(obj.get("reason", "")))
    if found is None:
        raise JudgeError(f"no JSON verdict in judge reply: {text[:200]!r}")
    score, reason = found
    if not 1 <= score <= 5:
        raise JudgeError(f"judge score out of range: {score}")
    return score, reason


class LLMJudge:
    """Grades attempts with any LLMPort. Retryable errors are retried like the agent loop does."""

    def __init__(
        self,
        llm: LLMPort,
        *,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        max_chars: int = 12_000,
    ) -> None:
        self.llm = llm
        self.retry = retry or RetryPolicy()
        self._sleep = sleep
        self.max_chars = max_chars

    @property
    def label(self) -> str:
        return f"{self.llm.name}:{self.llm.model}"

    def _prompt(self, rubric: str, task: str, answer: str, diff: str, trajectory: str) -> str:
        parts = [f"<request>\n{task}\n</request>", f"<rubric>\n{rubric}\n</rubric>"]
        if answer:
            parts.append(f"<final_answer>\n{answer[: self.max_chars]}\n</final_answer>")
        if diff:
            parts.append(f"<diff>\n{diff[: self.max_chars]}\n</diff>")
        if trajectory:
            parts.append(f"<tool_calls>\n{trajectory[: self.max_chars]}\n</tool_calls>")
        return "\n\n".join(parts)

    async def grade(self, *, rubric: str, task: str, answer: str = "", diff: str = "",
                    trajectory: str = "") -> JudgeVerdict:
        request = ModelRequest(
            system=JUDGE_SYSTEM,
            messages=(Message.user_text(self._prompt(rubric, task, answer, diff, trajectory)),),
            tools=(),
        )
        attempt = 0
        while True:
            try:
                final = None
                async for event in self.llm.stream(request):
                    if isinstance(event, ModelCompleted):
                        final = event.response
                if final is None:
                    raise JudgeError("judge stream ended without a response")
                break
            except LLMError as e:
                if not e.retryable or attempt >= self.retry.max_retries:
                    raise
                attempt += 1
                await self._sleep(self.retry.delay(attempt, e.retry_after))
        score, reason = parse_verdict(final.message.text)
        return JudgeVerdict(score, reason, final.usage, final.model or self.llm.model)
