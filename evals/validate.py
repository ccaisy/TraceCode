"""Offline validation of the task set: no model, no tokens.

For every task, on fresh copies of its fixture:
1. the setup applies and every check definition builds;
2. before any change (empty answer) the programmatic checks do NOT all pass -
   otherwise the task measures nothing (skipped for `reference: noop` tasks,
   where not acting is the right answer);
3. with the reference solution applied (and `reference.answer` as the final
   answer) every programmatic check passes.

Trajectory and judge checks need a real transcript, so they are not exercised.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import FIXTURES_DIR, HIDDEN_DIR
from .checkers import PASS, PROGRAMMATIC_KINDS, CheckContext, CheckResult, build_checks, run_checks
from .model import EvalTask, TaskError
from .workspace import apply_steps, prepare


@dataclass
class Validation:
    task_id: str
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _summary(results: Sequence[CheckResult]) -> str:
    return "; ".join(f"{r.check}={r.status}" + (f" ({r.detail.splitlines()[0][:120]})" if r.detail else "")
                     for r in results)


async def _checks_on(task: EvalTask, root: Path, solved: bool, fixtures_dir: Path,
                     hidden_dir: Path) -> list[CheckResult]:
    ws = Path(tempfile.mkdtemp(prefix=f"tracecode-validate-{task.id}-", dir=root))
    try:
        baseline = prepare(task, ws, fixtures_dir)
        answer = ""
        if solved and task.reference is not None:
            apply_steps(ws, task.reference.steps, f"{task.id} reference")
            answer = task.reference.answer
        ctx = CheckContext(task, ws, baseline, answer, transcript=None, hidden_dir=hidden_dir)
        return await run_checks(task, ctx, kinds=PROGRAMMATIC_KINDS)
    finally:
        shutil.rmtree(ws, ignore_errors=True)


async def validate_task(task: EvalTask, root: Path, *, fixtures_dir: Path = FIXTURES_DIR,
                        hidden_dir: Path = HIDDEN_DIR) -> Validation:
    v = Validation(task.id)
    try:
        build_checks(task)
    except TaskError as e:
        v.problems.append(str(e))
        return v
    ref = task.reference
    if ref is None:
        v.problems.append("no reference solution")
        return v
    try:
        if not ref.noop:
            before = await _checks_on(task, root, False, fixtures_dir, hidden_dir)
            if before and all(r.status == PASS for r in before):
                v.problems.append("checks already pass before any change: " + _summary(before))
        after = await _checks_on(task, root, True, fixtures_dir, hidden_dir)
    except TaskError as e:
        v.problems.append(str(e))
        return v
    if not after:
        v.problems.append("no programmatic checks to validate")
    failing = [r for r in after if r.status != PASS]
    if failing:
        v.problems.append("reference solution fails: " + _summary(failing))
    return v


async def validate_all(tasks: Sequence[EvalTask], *, concurrency: int = 8, root: Path | None = None,
                       fixtures_dir: Path = FIXTURES_DIR, hidden_dir: Path = HIDDEN_DIR) -> list[Validation]:
    gate = asyncio.Semaphore(concurrency)
    tmp = Path(tempfile.mkdtemp(prefix="tracecode-validate-", dir=root))

    async def one(t: EvalTask) -> Validation:
        async with gate:
            return await validate_task(t, tmp, fixtures_dir=fixtures_dir, hidden_dir=hidden_dir)

    try:
        return list(await asyncio.gather(*(one(t) for t in tasks)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def validate_main(tasks: Sequence[EvalTask]) -> int:
    results = asyncio.run(validate_all(tasks))
    for v in results:
        print(f"{'ok  ' if v.ok else 'FAIL'} {v.task_id}")
        for problem in v.problems:
            print(f"       {problem}")
    bad = sum(not v.ok for v in results)
    print(f"\n{len(results) - bad}/{len(results)} task(s) valid", file=sys.stderr)
    return 1 if bad else 0
