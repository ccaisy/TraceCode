import json
import re
from collections import Counter
from datetime import UTC, datetime

import pytest

from evals.memory.model import (
    CATEGORIES,
    Probe,
    ScenarioError,
    any_group,
    group_hit,
    load_scenarios,
    term_hit,
)
from evals.memory.report import aggregate, load_memory_run, render, rescore
from evals.memory.retrieval import benchmark
from evals.memory.runner import VARIANTS, MemoryEvalRunner, SimClock, main
from tracecode.adapters.llm.fake_llm import reply
from tracecode.application import ModelCompleted


class ScriptedLLM:
    """A model whose reply is computed from the request (works for any number of calls)."""

    name, model = "fake", "fake-model"

    def __init__(self, fn):
        self.fn = fn
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield ModelCompleted(reply(self.fn(request)))


def agent_fn(request):
    """Answers the probe from what reached it: a <memory> block or nothing."""
    last = request.messages[-1].text
    if "现在用的 Python" in last:
        return "3.12" if "3.12" in last and "<memory>" in last else "不知道"
    return "好"


def curator_fn(request):
    text = request.messages[0].text
    if request.system.startswith("You maintain the long-term memory of a coding assistant. Read one"):
        user = re.findall(r"USER: (.*)", text)[-1]
        version = next((v for v in ("3.11", "3.12") if v in user), None)
        memories = [{"content": f"The user uses Python {version}.", "kind": "fact", "importance": 0.8,
                     "valid_since": None, "source": "user"}] if version else []
        return json.dumps({"memories": memories})
    target = re.search(r"\[mem:([0-9a-z]+)\]", text).group(1)
    return json.dumps({"decisions": [{"candidate": 0, "op": "UPDATE", "target": target, "reason": "upgrade"}]})


SCENARIO = """
scenarios:
  - id: t-change
    category: change
    sessions:
      - {day: 0, turns: ["I use Python 3.11 everywhere"]}
      - {day: 5, turns: ["I upgraded to Python 3.12"]}
      - day: 6
        turns:
          - say: 我的项目现在用的 Python 版本是多少？
            expect: {answer_any: ["3.12"], answer_none: ["3.11"], relevant: [["3.12"]], stale: [["3.11", "!3.12"]]}
    memories:
      expect:
        - {match: ["3.11", "!3.12"], status: inactive}
        - {match: ["3.12"], status: active, valid_from: "2026-10-06"}
      forbid: [[weekend]]
"""


@pytest.fixture
def scenario_dir(tmp_path):
    d = tmp_path / "scenarios"
    d.mkdir()
    (d / "t.yaml").write_text(SCENARIO, encoding="utf-8")
    return d


class TestModel:
    def test_term_rules(self):
        assert term_hit("Uses VS Code", "vscode|vs code")
        assert term_hit("Python 3.12", "!3.11") and not term_hit("from 3.11 to 3.12", "!3.11")
        assert group_hit("from 3.11 to 3.12", ("3.11",)) and not group_hit("from 3.11 to 3.12", ("3.11", "!3.12"))
        assert any_group("x", [("y",), ("x",)])

    def test_probe_answer_checks(self):
        p = Probe(answer_any=("unittest",), answer_none=("import pytest",), answer_regex="def ",
                  answer_not_regex="[一-鿿]")
        assert p.answer_problems("import unittest\ndef test(): pass") == []
        assert len(p.answer_problems("import pytest\n测试")) == 4

    def test_the_real_scenarios_load_and_cover_every_category(self):
        scenarios = load_scenarios()
        assert len(scenarios) >= 20
        assert set(Counter(s.category for s in scenarios)) == set(CATEGORIES)
        assert sum(len(s.probes) for s in scenarios) >= 20
        assert any(p.stale for s in scenarios for p in s.probes)
        assert any(e.valid_from for s in scenarios for e in s.expect)

    @pytest.mark.parametrize("bad, fragment", [
        ("[{id: x, category: nope, sessions: [{day: 0, turns: [hi]}], memories: {forbid: [[a]]}}]", "category"),
        ("[{id: X!, category: fact, sessions: [{turns: [hi]}]}]", "id must be"),
        ("[{id: x, category: fact, sessions: [{day: 0, turns: [hi]}]}]", "at least one probe"),
        ("[{id: x, category: fact, sessions: [{day: 2, turns: [hi]}, {day: 1, turns: [{say: q, "
         "expect: {answer_any: [a]}}]}]}]", "must not decrease"),
        ("[{id: x, category: fact, sessions: [{day: 0, turns: [{say: q, expect: {answr: [a]}}]}]}]", "unknown keys"),
        ("[{id: x, category: fact, fixture: missing, sessions: [{day: 0, turns: [{say: q, "
         "expect: {answer_any: [a]}}]}]}]", "fixture"),
    ])
    def test_invalid_scenarios(self, tmp_path, bad, fragment):
        (tmp_path / "x.yaml").write_text(f"scenarios: {bad}", encoding="utf-8")
        with pytest.raises(ScenarioError, match=fragment):
            load_scenarios(tmp_path)


def test_sim_clock_moves_by_days():
    c = SimClock()
    c.set_day(30)
    assert datetime.fromtimestamp(c.wall(), UTC).strftime("%Y-%m-%d") == "2026-10-31"


class TestRunner:
    async def test_full_variant_updates_injects_and_passes(self, tmp_path, scenario_dir):
        [scenario] = load_scenarios(scenario_dir)
        runner = MemoryEvalRunner(ScriptedLLM(agent_fn), ScriptedLLM(curator_fn), tmp_path / "run")
        full = await runner.attempt(scenario, VARIANTS["full"], 0)
        assert full["error"] is None
        probe = full["turns"][-1]["probe"]
        assert probe == {"passed": True, "problems": [], "retrievable": True, "relevant_hit": True,
                         "stale_stored": False, "stale_hit": False, "measure_steps": False}
        assert full["turns"][1]["upkeep"]["update"] == 1
        assert full["turns"][-1]["context_items"] == 1
        checks = full["memory_checks"]
        assert [e["ok"] for e in checks["expect"]] == [True, True]
        assert checks["expect"][1]["valid_from_got"] == ["2026-10-06"]
        assert checks["forbidden"] == [] and checks["unmatched"] == []
        assert {m["status"] for m in full["memories"]} == {"active", "superseded"}

    async def test_none_and_tools_variants(self, tmp_path, scenario_dir):
        [scenario] = load_scenarios(scenario_dir)
        runner = MemoryEvalRunner(ScriptedLLM(agent_fn), ScriptedLLM(curator_fn), tmp_path / "run")
        none = await runner.attempt(scenario, VARIANTS["none"], 0)
        assert none["turns"][-1]["probe"]["passed"] is False
        assert "relevant_hit" not in none["turns"][-1]["probe"] and none["memory_checks"] is None
        tools = await runner.attempt(scenario, VARIANTS["tools"], 0)
        assert tools["memories"] == [] and tools["turns"][-1]["probe"]["retrievable"] is False

    def test_cli_writes_results_and_report(self, tmp_path, scenario_dir, capsys):
        code = main(["--variants", "none,full", "--scenarios-dir", str(scenario_dir), "--results-dir",
                     str(tmp_path), "--run-id", "t", "-k", "2"],
                    agent_llm=ScriptedLLM(agent_fn), curator_llm=ScriptedLLM(curator_fn))
        assert code == 0
        out = capsys.readouterr().out
        assert "| **QA accuracy** | **0%** (0/2) | **100%** (2/2) |" in out
        run = load_memory_run(tmp_path / "t.jsonl")
        assert len(run.attempts) == 4
        m = aggregate([run])
        assert m["full"].delivered == [True, True] and m["full"].stale_hit == [False, False]
        assert m["full"].precision == 1.0 and m["full"].forbid_attempts == 2
        assert "Failed probes" in render([run], details="none")
        assert main(["--variants", "none", "--scenarios-dir", str(scenario_dir), "--results-dir",
                     str(tmp_path), "--run-id", "t"]) == 2  # refuses to overwrite


async def test_retrieval_benchmark_keyword_floor():
    """Regression guard for the default keyword channel (no embeddings, no network)."""
    result = await benchmark()
    trigram = result["methods"]["bm25 (trigram + LIKE)"]
    unicode61 = result["methods"]["bm25 (unicode61)"]
    assert trigram["recall"]["5"] >= 0.70
    assert trigram["by_category"]["exact"] == 1.0
    assert unicode61["recall"]["5"] < trigram["recall"]["5"]


def test_rescore_applies_fixed_checks_to_saved_results(tmp_path, scenario_dir):
    assert main(["--variants", "full", "--scenarios-dir", str(scenario_dir), "--results-dir", str(tmp_path),
                 "--run-id", "r"], agent_llm=ScriptedLLM(agent_fn), curator_llm=ScriptedLLM(curator_fn)) == 0
    run = load_memory_run(tmp_path / "r.jsonl")
    assert run.attempts[0]["turns"][-1]["probe"]["passed"] is True
    stricter = scenario_dir.parent / "stricter"
    stricter.mkdir()
    (stricter / "t.yaml").write_text(SCENARIO.replace('answer_any: ["3.12"]', 'answer_any: ["3.12.1"]'),
                                     encoding="utf-8")
    assert rescore([run], stricter) == 1
    probe = run.attempts[0]["turns"][-1]["probe"]
    assert probe["passed"] is False and probe["relevant_hit"] is True  # answer re-judged, delivery unchanged
