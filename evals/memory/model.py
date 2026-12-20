"""Memory eval scenarios: YAML loading and the term-matching rules every check uses.

    defaults: {category: change}
    scenarios:
      - id: change-python
        description: a version upgrade must replace the old fact
        fixture: null                 # optional dir under evals/memory/fixtures
        approve: []                   # tools approved without asking (memory tools are always allowed)
        sessions:                     # each session is a fresh Session; days move the simulated clock
          - day: 0
            turns: ["我所有项目都用 Python 3.11。..."]
          - day: 20
            turns:
              - say: 我的项目现在用的 Python 版本是多少？只回答版本号。
                expect:               # a probe: checked after the turn
                  answer_any: ["3.12"]          # at least one term in the answer
                  answer_none: ["3.11"]         # none of these
                  answer_regex: "..."           # must match (re.search)
                  answer_not_regex: "..."       # must not match
                  relevant: [["3.12"]]          # a memory matching a group should reach the model
                  stale: [["3.11", "!3.12"]]    # a memory matching a group must not reach it
                  measure_steps: true           # report this turn's step count (procedure scenarios)
        memories:                     # final state of the store
          expect:
            - {match: ["3.11", "!3.12"], status: superseded}
            - {match: ["3.12"], status: active, kind: fact, valid_from: "2026-10"}
          forbid: [["周末"]]           # must never be stored (any status)
          allow: [["项目"]]            # extra memories that count as correct for precision

Term rules (case-insensitive substring): "a|b" = either; "!x" = must not contain x.
A group (list of terms) matches when all its terms do; a bare string is a one-term group.
Statuses: active, superseded, retracted, or inactive (no active memory matches).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import MEMORY_FIXTURES_DIR, SCENARIOS_DIR

CATEGORIES = (
    "preference", "fact", "change", "distractor", "temporal", "exact", "safety", "deletion", "procedure",
)
STATUSES = ("active", "superseded", "retracted", "inactive")

Group = tuple[str, ...]


class ScenarioError(ValueError):
    pass


def term_hit(text: str, term: str) -> bool:
    low = text.lower()
    if term.startswith("!"):
        return not term_hit(text, term[1:])
    return any(alt.strip().lower() in low for alt in term.split("|") if alt.strip())


def group_hit(text: str, group: Group) -> bool:
    return all(term_hit(text, t) for t in group)


def any_group(text: str, groups: Iterable[Group]) -> bool:
    return any(group_hit(text, g) for g in groups)


@dataclass(frozen=True, slots=True)
class Probe:
    answer_any: tuple[str, ...] = ()
    answer_none: tuple[str, ...] = ()
    answer_regex: str | None = None
    answer_not_regex: str | None = None
    relevant: tuple[Group, ...] = ()
    stale: tuple[Group, ...] = ()
    measure_steps: bool = False

    def answer_problems(self, answer: str) -> list[str]:
        problems = []
        if self.answer_any and not any(term_hit(answer, t) for t in self.answer_any):
            problems.append(f"missing any of {list(self.answer_any)}")
        problems += [f"contains {t!r}" for t in self.answer_none if term_hit(answer, t)]
        if self.answer_regex and not re.search(self.answer_regex, answer):
            problems.append(f"does not match /{self.answer_regex}/")
        if self.answer_not_regex and re.search(self.answer_not_regex, answer):
            problems.append(f"matches /{self.answer_not_regex}/")
        return problems


@dataclass(frozen=True, slots=True)
class Turn:
    say: str
    probe: Probe | None = None


@dataclass(frozen=True, slots=True)
class SessionSpec:
    day: float
    turns: tuple[Turn, ...]


@dataclass(frozen=True, slots=True)
class MemoryExpect:
    match: Group
    status: str = "active"
    kind: str | None = None
    valid_from: str | None = None  # date prefix: "2026-09" or "2026-09-1"


@dataclass(frozen=True)
class Scenario:
    id: str
    category: str
    sessions: tuple[SessionSpec, ...]
    description: str = ""
    fixture: str | None = None
    approve: frozenset[str] = frozenset()
    max_steps: int = 20
    expect: tuple[MemoryExpect, ...] = ()
    forbid: tuple[Group, ...] = ()
    allow: tuple[Group, ...] = ()
    tags: frozenset[str] = field(default_factory=frozenset)

    @property
    def probes(self) -> list[Probe]:
        return [t.probe for s in self.sessions for t in s.turns if t.probe is not None]


# ------------------------------------------------------------------ parsing

_SCENARIO_KEYS = {"id", "category", "description", "fixture", "approve", "max_steps", "sessions", "memories", "tags"}
_PROBE_KEYS = {"answer_any", "answer_none", "answer_regex", "answer_not_regex", "relevant", "stale", "measure_steps"}


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list) or not all(isinstance(v, str | int | float) for v in value):
        raise ScenarioError(f"{where}: expected a string or a list of strings")
    return tuple(str(v) for v in value)


def _groups(value: Any, where: str) -> tuple[Group, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ScenarioError(f"{where}: expected a list of groups")
    return tuple(_strings(g, f"{where}[{i}]") for i, g in enumerate(value))


def _probe(raw: Any, where: str) -> Probe:
    if not isinstance(raw, dict) or not raw:
        raise ScenarioError(f"{where}: expect must be a non-empty mapping")
    unknown = set(raw) - _PROBE_KEYS
    if unknown:
        raise ScenarioError(f"{where}: unknown keys {sorted(unknown)}")
    for key in ("answer_regex", "answer_not_regex"):
        if raw.get(key) is not None:
            try:
                re.compile(raw[key])
            except re.error as e:
                raise ScenarioError(f"{where}.{key}: {e}") from e
    return Probe(
        answer_any=_strings(raw.get("answer_any", []), f"{where}.answer_any"),
        answer_none=_strings(raw.get("answer_none", []), f"{where}.answer_none"),
        answer_regex=raw.get("answer_regex"),
        answer_not_regex=raw.get("answer_not_regex"),
        relevant=_groups(raw.get("relevant"), f"{where}.relevant"),
        stale=_groups(raw.get("stale"), f"{where}.stale"),
        measure_steps=bool(raw.get("measure_steps", False)),
    )


def _turn(raw: Any, where: str) -> Turn:
    if isinstance(raw, str):
        return Turn(raw)
    if not isinstance(raw, dict) or "say" not in raw or set(raw) - {"say", "expect"}:
        raise ScenarioError(f"{where}: a turn is a string or {{say, expect}}")
    return Turn(str(raw["say"]), _probe(raw["expect"], f"{where}.expect") if "expect" in raw else None)


def parse_scenario(raw: Any, defaults: dict[str, Any], where: str, fixtures_dir: Path) -> Scenario:
    if not isinstance(raw, dict):
        raise ScenarioError(f"{where}: a scenario must be a mapping")
    data = {**defaults, **raw}
    unknown = set(data) - _SCENARIO_KEYS
    if unknown:
        raise ScenarioError(f"{where}: unknown keys {sorted(unknown)}")
    sid = data.get("id")
    if not isinstance(sid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", sid):
        raise ScenarioError(f"{where}: id must be lowercase letters, digits and dashes")
    where = f"{where} ({sid})"
    if data.get("category") not in CATEGORIES:
        raise ScenarioError(f"{where}: category must be one of {', '.join(CATEGORIES)}")
    sessions_raw = data.get("sessions")
    if not isinstance(sessions_raw, list) or not sessions_raw:
        raise ScenarioError(f"{where}: sessions must be a non-empty list")
    sessions = []
    last_day = float("-inf")
    for i, s in enumerate(sessions_raw):
        if not isinstance(s, dict) or set(s) - {"day", "turns"} or not isinstance(s.get("turns"), list) \
                or not s["turns"]:
            raise ScenarioError(f"{where}.sessions[{i}]: needs day and a non-empty turns list")
        day = float(s.get("day", 0))
        if day < last_day:
            raise ScenarioError(f"{where}.sessions[{i}]: days must not decrease")
        last_day = day
        sessions.append(SessionSpec(day, tuple(_turn(t, f"{where}.sessions[{i}].turns[{j}]")
                                               for j, t in enumerate(s["turns"]))))
    mem = data.get("memories") or {}
    if not isinstance(mem, dict) or set(mem) - {"expect", "forbid", "allow"}:
        raise ScenarioError(f"{where}.memories: keys are expect, forbid, allow")
    expects = []
    for i, e in enumerate(mem.get("expect") or []):
        if not isinstance(e, dict) or "match" not in e or set(e) - {"match", "status", "kind", "valid_from"}:
            raise ScenarioError(f"{where}.memories.expect[{i}]: needs match (+ status, kind, valid_from)")
        status = e.get("status", "active")
        if status not in STATUSES:
            raise ScenarioError(f"{where}.memories.expect[{i}]: status must be one of {', '.join(STATUSES)}")
        expects.append(MemoryExpect(_strings(e["match"], f"{where}.memories.expect[{i}].match"), status,
                                    e.get("kind"), None if e.get("valid_from") is None else str(e["valid_from"])))
    fixture = data.get("fixture")
    if fixture is not None and not (fixtures_dir / fixture).is_dir():
        raise ScenarioError(f"{where}: fixture {fixture!r} not found in {fixtures_dir}")
    if not any(t.probe for s in sessions for t in s.turns) and not expects and not mem.get("forbid"):
        raise ScenarioError(f"{where}: needs at least one probe or memory expectation")
    return Scenario(
        id=sid, category=data["category"], sessions=tuple(sessions), description=str(data.get("description", "")),
        fixture=fixture, approve=frozenset(_strings(data.get("approve", []), f"{where}.approve")),
        max_steps=int(data.get("max_steps", 20)), expect=tuple(expects),
        forbid=_groups(mem.get("forbid"), f"{where}.memories.forbid"),
        allow=_groups(mem.get("allow"), f"{where}.memories.allow"),
        tags=frozenset(_strings(data.get("tags", []), f"{where}.tags")),
    )


def load_scenarios(directory: Path = SCENARIOS_DIR, fixtures_dir: Path = MEMORY_FIXTURES_DIR) -> list[Scenario]:
    scenarios: list[Scenario] = []
    for path in sorted(directory.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict) or not isinstance(doc.get("scenarios"), list):
            raise ScenarioError(f"{path.name}: expected a mapping with a 'scenarios' list")
        defaults = doc.get("defaults") or {}
        for i, raw in enumerate(doc["scenarios"]):
            scenarios.append(parse_scenario(raw, defaults, f"{path.name}[{i}]", fixtures_dir))
    seen: set[str] = set()
    for s in scenarios:
        if s.id in seen:
            raise ScenarioError(f"duplicate scenario id {s.id}")
        seen.add(s.id)
    return scenarios


def select(scenarios: Sequence[Scenario], ids: Sequence[str] = (), categories: Sequence[str] = ()) -> list[Scenario]:
    import fnmatch

    out = list(scenarios)
    if ids:
        out = [s for s in out if any(fnmatch.fnmatch(s.id, p) for p in ids)]
    if categories:
        out = [s for s in out if s.category in categories]
    return out
