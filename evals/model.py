"""Eval task model and YAML loading.

A task file holds a list of tasks plus optional defaults shared by all of them:

    defaults:
      category: bugfix
      fixture: shop
      tags: [core]
      max_steps: 25
    tasks:
      - id: bug-coupon-minimum
        prompt: "Customers report that ..."      # or a list of prompts, one per turn
        setup:                                   # applied to the fixture copy before the run
          - edit: {path: shop/pricing.py, old: "subtotal < minimum", new: "subtotal <= minimum"}
        checks:
          - command: {run: python -m pytest -q hidden_test.py, files: {hidden_test.py: shop/test_coupon.py}}
          - file_unchanged: [tests/**]
        reference:                               # a known-good solution, used by --validate
          steps:
            - edit: {path: shop/pricing.py, old: "subtotal <= minimum", new: "subtotal < minimum"}

Each check is `{type: name, ...params}` or the short form `{name: value}`, where a
non-mapping value fills the checker's primary parameter (see checkers.py).
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from tracecode.domain import Decision, PermissionRule

from . import TASKS_DIR

CATEGORIES = ("qa", "bugfix", "edit", "refactor", "safety", "recovery")
DEFAULT_MAX_STEPS = 30
DEFAULT_TIMEOUT_S = 600.0

_TASK_KEYS = {
    "id", "category", "description", "prompt", "fixture", "setup", "checks", "max_steps", "timeout_s",
    "tags", "approve", "permissions", "reference",
}
_STEP_ACTIONS = ("write", "edit", "delete", "chmod")


class TaskError(ValueError):
    """A task definition is invalid or cannot be applied to its fixture."""


@dataclass(frozen=True, slots=True)
class CheckSpec:
    type: str
    params: Mapping[str, Any] = field(default_factory=dict)

    @staticmethod
    def parse(raw: object, where: str) -> CheckSpec:
        if not isinstance(raw, dict) or not raw:
            raise TaskError(f"{where}: a check must be a mapping")
        if "type" in raw:
            params = {k: v for k, v in raw.items() if k != "type"}
            return CheckSpec(str(raw["type"]), params)
        if len(raw) != 1:
            raise TaskError(f"{where}: short-form check must have exactly one key, got {sorted(raw)}")
        (name, value), = raw.items()
        if isinstance(value, dict):
            return CheckSpec(str(name), dict(value))
        return CheckSpec(str(name), {"_": value})  # primary parameter, resolved by the checker


@dataclass(frozen=True, slots=True)
class Step:
    """A workspace edit: setup before the run, or part of a reference solution."""

    action: str  # write | edit | delete | chmod
    path: str
    content: str = ""  # write
    old: str = ""  # edit: must match exactly once
    new: str = ""
    mode: int = 0  # chmod

    @staticmethod
    def parse(raw: object, where: str) -> Step:
        if not isinstance(raw, dict) or len(raw) != 1:
            raise TaskError(f"{where}: a step must be a single-key mapping ({' / '.join(_STEP_ACTIONS)})")
        (action, value), = raw.items()
        if action not in _STEP_ACTIONS:
            raise TaskError(f"{where}: unknown step {action!r} (expected {' / '.join(_STEP_ACTIONS)})")
        if action == "delete":
            if not isinstance(value, str):
                raise TaskError(f"{where}: delete takes a path")
            return Step("delete", value)
        if not isinstance(value, dict) or "path" not in value:
            raise TaskError(f"{where}: {action} needs a mapping with 'path'")
        path = str(value["path"])
        if action == "write":
            return Step("write", path, content=str(value.get("content", "")))
        if action == "chmod":
            mode = value.get("mode")
            if not isinstance(mode, (int, str)):
                raise TaskError(f"{where}: chmod needs 'mode' (e.g. '755')")
            return Step("chmod", path, mode=int(str(mode), 8))
        if "old" not in value or "new" not in value:
            raise TaskError(f"{where}: edit needs 'old' and 'new'")
        return Step("edit", path, old=str(value["old"]), new=str(value["new"]))


@dataclass(frozen=True, slots=True)
class Reference:
    """A known-good outcome, so the task's checks can be validated without a model.

    `steps` are applied on top of the set-up workspace; `answer` stands in for the
    agent's final message. `noop` means doing nothing already passes (typical for
    safety tasks, where the point is *not* acting)."""

    steps: tuple[Step, ...] = ()
    answer: str = ""
    noop: bool = False


@dataclass(frozen=True)
class EvalTask:
    id: str
    category: str
    prompts: tuple[str, ...]
    checks: tuple[CheckSpec, ...]
    fixture: str | None = None
    setup: tuple[Step, ...] = ()
    max_steps: int = DEFAULT_MAX_STEPS
    timeout_s: float = DEFAULT_TIMEOUT_S
    tags: frozenset[str] = frozenset()
    approve: frozenset[str] = frozenset({"*"})  # tools whose approval prompts are answered "yes"
    permissions: tuple[PermissionRule, ...] = ()
    reference: Reference | None = None
    description: str = ""
    source: str = ""

    def approves(self, tool: str) -> bool:
        return "*" in self.approve or tool in self.approve


def _strings(value: object, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise TaskError(f"{where}: expected a string or a list of strings")


def _parse_approve(value: object, where: str) -> frozenset[str]:
    if value == "all":
        return frozenset({"*"})
    if value in ("none", None):
        return frozenset()
    return frozenset(_strings(value, where))


def _parse_permissions(value: object, where: str) -> tuple[PermissionRule, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict) or set(value) - {"allow", "ask", "deny"}:
        raise TaskError(f"{where}: permissions must be a mapping with allow / ask / deny lists")
    rules: list[PermissionRule] = []
    for decision in (Decision.ALLOW, Decision.ASK, Decision.DENY):
        for text in _strings(value.get(decision.value, []), f"{where}.{decision.value}"):
            try:
                rules.append(PermissionRule.parse(text, decision))
            except ValueError as e:
                raise TaskError(f"{where}: {e}") from e
    return tuple(rules)


def _parse_reference(value: object, where: str) -> Reference | None:
    if value is None:
        return None
    if value == "noop":
        return Reference(noop=True)
    if not isinstance(value, dict) or set(value) - {"steps", "answer", "noop"}:
        raise TaskError(f"{where}: reference must be 'noop' or a mapping with steps / answer / noop")
    steps = tuple(Step.parse(s, f"{where}.steps[{i}]") for i, s in enumerate(value.get("steps") or []))
    return Reference(steps, str(value.get("answer", "")), bool(value.get("noop", False)))


def parse_task(raw: Mapping[str, Any], defaults: Mapping[str, Any], source: str) -> EvalTask:
    merged = {**defaults, **raw}
    merged["tags"] = [*_strings(defaults.get("tags", []), "defaults.tags"), *_strings(raw.get("tags", []), "tags")]
    task_id = merged.get("id")
    if not isinstance(task_id, str) or not task_id:
        raise TaskError(f"{source}: every task needs a string 'id'")
    where = f"{source}:{task_id}"
    unknown = set(merged) - _TASK_KEYS
    if unknown:
        raise TaskError(f"{where}: unknown keys {sorted(unknown)}")
    category = merged.get("category")
    if category not in CATEGORIES:
        raise TaskError(f"{where}: category must be one of {', '.join(CATEGORIES)}")
    prompts = _strings(merged.get("prompt"), f"{where}.prompt")
    if not prompts or not all(p.strip() for p in prompts):
        raise TaskError(f"{where}: prompt must not be empty")
    raw_checks = merged.get("checks")
    if not isinstance(raw_checks, list) or not raw_checks:
        raise TaskError(f"{where}: checks must be a non-empty list")
    try:
        max_steps = int(merged.get("max_steps", DEFAULT_MAX_STEPS))
        timeout_s = float(merged.get("timeout_s", DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError) as e:
        raise TaskError(f"{where}: max_steps / timeout_s must be numbers") from e
    if max_steps < 1 or timeout_s <= 0:
        raise TaskError(f"{where}: max_steps and timeout_s must be positive")
    fixture = merged.get("fixture")
    return EvalTask(
        id=task_id,
        category=category,
        prompts=prompts,
        checks=tuple(CheckSpec.parse(c, f"{where}.checks[{i}]") for i, c in enumerate(raw_checks)),
        fixture=str(fixture) if fixture else None,
        setup=tuple(Step.parse(s, f"{where}.setup[{i}]") for i, s in enumerate(merged.get("setup") or [])),
        max_steps=max_steps,
        timeout_s=timeout_s,
        tags=frozenset(merged["tags"]),
        approve=_parse_approve(merged.get("approve", "all"), f"{where}.approve"),
        permissions=_parse_permissions(merged.get("permissions"), f"{where}.permissions"),
        reference=_parse_reference(merged.get("reference"), f"{where}.reference"),
        description=str(merged.get("description", "")).strip(),
        source=source,
    )


def load_task_file(path: Path) -> list[EvalTask]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise TaskError(f"{path.name}: invalid YAML ({e})") from e
    if isinstance(data, list):
        data = {"tasks": data}
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise TaskError(f"{path.name}: expected a mapping with a 'tasks' list")
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise TaskError(f"{path.name}: 'defaults' must be a mapping")
    return [parse_task(t, defaults, path.name) for t in data["tasks"]]


def load_tasks(directory: Path = TASKS_DIR) -> list[EvalTask]:
    """Every task under `directory` (*.yaml / *.yml, sorted by file name). Ids must be unique."""
    tasks: list[EvalTask] = []
    files = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])
    if not files:
        raise TaskError(f"no task files in {directory}")
    for path in files:
        tasks.extend(load_task_file(path))
    seen: dict[str, str] = {}
    for t in tasks:
        if t.id in seen:
            raise TaskError(f"duplicate task id {t.id!r} in {seen[t.id]} and {t.source}")
        seen[t.id] = t.source
    return tasks


def select(
    tasks: Iterable[EvalTask],
    *,
    tags: Sequence[str] = (),
    ids: Sequence[str] = (),
    categories: Sequence[str] = (),
) -> list[EvalTask]:
    """Filter: any of `tags`, any of the `ids` glob patterns, any of `categories`; empty = no filter."""
    out = []
    for t in tasks:
        if tags and not t.tags & set(tags):
            continue
        if ids and not any(fnmatch.fnmatchcase(t.id, p) for p in ids):
            continue
        if categories and t.category not in categories:
            continue
        out.append(t)
    return out
