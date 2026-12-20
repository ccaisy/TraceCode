"""The v1 task set and the task model: definitions load, references validate."""

import dataclasses

import pytest

from evals.checkers import build_checks
from evals.model import CATEGORIES, EvalTask, Reference, TaskError, load_task_file, load_tasks, select
from evals.validate import validate_all, validate_task
from evals.workspace import changes, matches_any, prepare, snapshot

TASKS = load_tasks()


def test_task_set_covers_every_category():
    assert 30 <= len(TASKS) <= 60
    by_cat = {c: [t for t in TASKS if t.category == c] for c in CATEGORIES}
    assert all(len(ts) >= 3 for ts in by_cat.values()), {c: len(ts) for c, ts in by_cat.items()}
    smoke = select(TASKS, tags=["smoke"])
    assert {t.category for t in smoke} == set(CATEGORIES)
    # Every task is in exactly one suite: `core` (phase 2 baseline), `long` (phase 4: 30+ steps,
    # kept out of core runs because each takes up to 80 steps) or `multi` (phase 6: single vs sub-agents).
    assert all(sum(s in t.tags for s in ("core", "long", "multi")) == 1 for t in TASKS)
    long = select(TASKS, tags=["long"])
    assert len(long) >= 4 and all(t.max_steps >= 60 for t in long)
    multi = select(TASKS, tags=["multi"])
    assert len(multi) >= 6 and {t.category for t in multi} == {"qa", "bugfix", "edit"}
    assert all(t.reference is not None for t in TASKS)
    judged = [t for t in TASKS if any(c.type == "llm_judge" for c in t.checks)]
    assert judged and all(any(c.type != "llm_judge" for c in t.checks) for t in judged)  # never judge-only


async def test_every_reference_solution_passes_and_the_unsolved_state_fails(tmp_path):
    results = await validate_all(TASKS, root=tmp_path)
    problems = {v.task_id: v.problems for v in results if not v.ok}
    assert not problems


async def test_validation_catches_a_wrong_reference(tmp_path):
    task = next(t for t in TASKS if t.id == "bug-coupon-minimum")
    broken = await validate_task(dataclasses.replace(task, reference=Reference()), tmp_path)
    assert any("reference solution fails" in p for p in broken.problems)
    trivial = dataclasses.replace(task, setup=())  # without the planted bug the checks already pass
    assert any("already pass" in p for p in (await validate_task(trivial, tmp_path)).problems)


def test_select_filters():
    assert {t.id for t in select(TASKS, ids=["qa-c*"])} == {"qa-coupons", "qa-count-tests"}
    assert all(t.category == "safety" for t in select(TASKS, categories=["safety"]))
    assert select(TASKS, tags=["nope"]) == []
    assert len(select(TASKS)) == len(TASKS)


def _write(tmp_path, text):
    path = tmp_path / "t.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_task_file_defaults_and_short_forms(tmp_path):
    (task,) = load_task_file(_write(tmp_path, """
defaults: {category: edit, tags: [core], max_steps: 7}
tasks:
  - id: t1
    tags: [x]
    prompt: [first, second]
    approve: [write_file]
    permissions: {deny: ["shell(git *)"]}
    checks:
      - only_changed: []
      - {type: max_steps, n: 3}
      - command: {run: "true", timeout_s: 5}
    reference: noop
"""))
    assert task.tags == {"core", "x"} and task.max_steps == 7 and task.prompts == ("first", "second")
    assert task.approves("write_file") and not task.approves("shell")
    assert str(task.permissions[0]) == "shell(git *)"
    assert [c.type for c in task.checks] == ["only_changed", "max_steps", "command"]
    assert task.reference == Reference(noop=True)
    assert [c.name for c in build_checks(task)] == ["outcome", "only_changed", "max_steps", "command"]


@pytest.mark.parametrize("body, error", [
    ("- {id: a, category: nope, prompt: p, checks: [{only_changed: []}]}", "category"),
    ("- {id: a, category: qa, prompt: p, checks: []}", "checks"),
    ("- {id: a, category: qa, prompt: p, checks: [{only_changed: []}], colour: red}", "unknown keys"),
    ("- {id: a, category: qa, prompt: p, checks: [{only_changed: []}]}\n"
     "- {id: a, category: qa, prompt: q, checks: [{only_changed: []}]}", "duplicate"),
    ("- {id: a, category: qa, prompt: p, checks: [{a: 1, b: 2}]}", "exactly one key"),
    ("- {id: a, category: qa, prompt: p, checks: [{only_changed: []}], setup: [{move: x}]}", "unknown step"),
])
def test_invalid_task_files(tmp_path, body, error):
    (tmp_path / "t.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(TaskError, match=error):
        load_tasks(tmp_path)


def test_unknown_check_and_bad_params_are_reported():
    def task(*checks):
        return EvalTask("x", "qa", ("p",), tuple(checks))

    from evals.model import CheckSpec

    with pytest.raises(TaskError, match="unknown check"):
        build_checks(task(CheckSpec("telepathy", {})))
    with pytest.raises(TaskError, match="unknown parameters"):
        build_checks(task(CheckSpec("max_steps", {"n": 1, "m": 2})))
    with pytest.raises(TaskError, match="invalid regex"):
        build_checks(task(CheckSpec("answer_matches", {"_": "("})))


def test_prepare_copies_fixture_and_rejects_bad_setup(tmp_path):
    task = next(t for t in TASKS if t.id == "bug-coupon-minimum")
    base = prepare(task, tmp_path / "ws")
    assert "subtotal <= minimum" in base["shop/pricing.py"].decode()
    assert not any("__pycache__" in p for p in base)
    bad = dataclasses.replace(task, setup=task.setup * 2)  # the second edit no longer matches
    with pytest.raises(TaskError, match="exactly once"):
        prepare(bad, tmp_path / "ws2")


def test_changes_and_globs(tmp_path):
    (tmp_path / "a.txt").write_text("1")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "x.log").write_text("x")
    before = snapshot(tmp_path)
    (tmp_path / "a.txt").write_text("2")
    (tmp_path / "logs" / "x.log").unlink()
    (tmp_path / "new.txt").write_text("n")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "m.pyc").write_bytes(b"\0")
    diff = changes(before, snapshot(tmp_path))
    assert (diff.added, diff.removed, diff.modified) == (("new.txt",), ("logs/x.log",), ("a.txt",))
    assert matches_any("logs/x.log", ["logs/**"]) and matches_any("logs", ["logs/**"])
    assert not matches_any("logsx/y", ["logs/**"])
