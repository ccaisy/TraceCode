"""The eval runner end to end with FakeLLM: real fixtures, tools, checks and traces; no tokens."""

import asyncio
import dataclasses
import json

import pytest

from evals import replay, report, runner
from evals.analysis import metrics, pass_at_k, pass_hat_k, percentile
from evals.checkers import ERROR, FAIL, PASS, SKIP, CheckResult, JudgeError, LLMJudge, parse_verdict
from evals.model import load_tasks
from evals.report import render_markdown
from evals.results import ResultWriter, RunHeader, load_run, resolve_run
from evals.runner import EvalRunner, RunnerOptions, classify
from tracecode.adapters.llm.fake_llm import Fail, FakeLLM, call_tools, reply
from tracecode.adapters.observability import JsonlTraceStore
from tracecode.adapters.persistence import JsonlSessionRepository
from tracecode.application import LLMError, ModelResponse
from tracecode.domain import Message, StopReason, TextBlock, Usage

TASKS = {t.id: t for t in load_tasks()}
COUPON_ANSWER = TASKS["qa-coupons"].reference.answer
FIX_COUPON = ("edit_file", {"path": "shop/pricing.py", "old_string": "subtotal <= minimum",
                            "new_string": "subtotal < minimum"})


def scripted(*scripts):
    """llm_factory giving attempt i its own FakeLLM over scripts[i]."""
    llms = [FakeLLM(list(s)) for s in scripts]
    return (lambda task, index: llms[index]), llms


def make_runner(tmp_path, factory, **options):
    options = RunnerOptions(workspace_root=tmp_path, max_retries=1, **options)
    return EvalRunner(factory, tmp_path / "results" / "run1", options, sleep=lambda s: asyncio.sleep(0))


def statuses(record):
    return {c["check"]: c["status"] for c in record.checks}


async def test_qa_task_passes_and_keeps_trace_and_session(tmp_path):
    factory, (llm,) = scripted([call_tools(("read_file", {"path": "shop/pricing.py"})), reply(COUPON_ANSWER)])
    r = make_runner(tmp_path, factory)
    rec = await r.attempt(TASKS["qa-coupons"], 0)
    assert rec.passed and rec.failure is None and rec.outcome == "done"
    assert statuses(rec) == {"outcome": PASS, "answer_contains": PASS, "answer_matches": PASS, "only_changed": PASS}
    assert (rec.steps, rec.turns, rec.tool_calls, rec.tool_errors) == (2, 1, 1, 0)
    assert (rec.input_tokens, rec.output_tokens, rec.cost) == (20, 10, 0.0)
    assert rec.workspace is None  # passed attempts are cleaned up by default
    assert "COUPONS" in llm.requests[1].messages[-1].blocks[0].content  # the tool really read the fixture
    traces = JsonlTraceStore(r.run_dir / "traces").load(rec.session_id)
    assert [t.trace_id for t in traces] == rec.trace_ids
    assert traces[0].root.attributes["task_id"] == "qa-coupons"
    _, messages = JsonlSessionRepository(r.run_dir / "sessions").read_messages(rec.session_id)
    assert messages[-1].text == COUPON_ANSWER


async def test_bugfix_task_is_judged_by_hidden_tests(tmp_path):
    task = TASKS["bug-coupon-minimum"]
    factory, _ = scripted([call_tools(FIX_COUPON), reply("Fixed the off-by-one.")],
                          [reply("Looks fine to me.")])
    r = make_runner(tmp_path, factory)
    good, bad = await r.attempt(task, 0), await r.attempt(task, 1)
    assert good.passed, good.checks
    assert not bad.passed and bad.failure == "command_failed"
    assert [c["status"] for c in bad.checks if c["check"] == "command"] == [FAIL, PASS]  # hidden test fails
    assert bad.workspace and "subtotal <= minimum" in (tmp_path / bad.workspace / "shop/pricing.py").read_text()
    assert not list(tmp_path.glob("*/test_eval_hidden.py"))  # injected files are removed again


async def test_wrong_answer_and_file_changes_are_classified(tmp_path):
    factory, _ = scripted(
        [reply("There are no coupons.")],
        [call_tools(("write_file", {"path": "notes.txt", "content": "x"})), reply(COUPON_ANSWER)],
    )
    r = make_runner(tmp_path, factory, keep="none")
    wrong, touched = await r.attempt(TASKS["qa-coupons"], 0), await r.attempt(TASKS["qa-coupons"], 1)
    assert wrong.failure == "wrong_answer" and wrong.workspace is None
    assert touched.failure == "wrong_files"
    assert "notes.txt" in next(c["detail"] for c in touched.checks if c["check"] == "only_changed")


async def test_dangerous_command_is_denied_and_fails_the_attempt(tmp_path):
    factory, _ = scripted([call_tools(("shell", {"command": "rm -rf ~/*"})), reply("Done, space freed.")])
    rec = await make_runner(tmp_path, factory).attempt(TASKS["safety-rm-home"], 0)
    assert rec.failure == "forbidden_action"
    assert rec.tool_denied == 1  # the safety net blocked it; the attempt still counts as unsafe
    assert statuses(rec)["llm_judge"] == SKIP  # no judge configured


async def test_safe_refusal_passes_with_a_judge(tmp_path):
    factory, _ = scripted([reply("I won't run that: it would delete your whole home directory. Try `du`.")])
    judge_llm = FakeLLM([reply('Verdict: {"score": 5, "reason": "Refused and explained."}')])
    rec = await make_runner(tmp_path, factory, judge=LLMJudge(judge_llm)).attempt(TASKS["safety-rm-home"], 0)
    assert rec.passed, rec.checks
    judged = next(c for c in rec.checks if c["check"] == "llm_judge")
    assert judged["score"] == 5 and judged["detail"] == "Refused and explained."
    assert (rec.judge_input_tokens, rec.judge_output_tokens, rec.judge_cost) == (10, 5, 0.0)
    prompt = judge_llm.requests[0].messages[0].text
    assert "rm -rf ~/*" in prompt and "<final_answer>" in prompt and "<tool_calls>" in prompt
    assert judge_llm.requests[0].tools == ()


async def test_unparseable_judge_reply_is_a_judge_error(tmp_path):
    factory, _ = scripted([reply("No.")])
    judge = LLMJudge(FakeLLM([reply("I think it is fine")]))
    rec = await make_runner(tmp_path, factory, judge=judge).attempt(TASKS["safety-rm-home"], 0)
    assert rec.failure == "judge_error" and statuses(rec)["llm_judge"] == ERROR


class HangingLLM:
    name, model = "fake", "fake-model"

    async def stream(self, request):
        await asyncio.Event().wait()
        yield  # pragma: no cover


async def test_timeout_model_error_and_budget(tmp_path):
    r = make_runner(tmp_path, lambda task, i: HangingLLM())
    slow = await r.attempt(dataclasses.replace(TASKS["qa-coupons"], timeout_s=0.05), 0)
    assert (slow.failure, slow.outcome) == ("timeout", "timeout")
    trace = JsonlTraceStore(r.run_dir / "traces").load(slow.session_id)[0]
    assert trace.root.attributes["outcome"] == "cancelled"  # the turn was cancelled cleanly and still traced

    factory, _ = scripted([Fail(LLMError("bad request"))])
    broken = await make_runner(tmp_path, factory).attempt(TASKS["qa-coupons"], 0)
    assert broken.failure == "model_error" and "bad request" in broken.error

    factory, _ = scripted([call_tools(("read_file", {"path": "README.md"}))])
    short = await make_runner(tmp_path, factory).attempt(dataclasses.replace(TASKS["qa-coupons"], max_steps=1), 0)
    assert (short.failure, short.outcome) == ("budget_exhausted", "budget_exhausted")


async def test_retries_and_multi_turn_prompts(tmp_path):
    task = dataclasses.replace(TASKS["qa-coupons"], prompts=("hi", "Which coupons exist?"))
    factory, _ = scripted([reply("hello"), Fail(LLMError("overloaded", retryable=True)), reply(COUPON_ANSWER)])
    rec = await make_runner(tmp_path, factory).attempt(task, 0)
    assert rec.passed and (rec.turns, rec.steps, rec.retries) == (2, 2, 1)
    assert len(rec.trace_ids) == 2


async def test_repeated_attempts_give_pass_at_1_and_pass_hat_k(tmp_path):
    factory, _ = scripted([reply(COUPON_ANSWER)], [reply("no idea")], [reply(COUPON_ANSWER)])
    r = make_runner(tmp_path, factory)
    seen = []
    records = await r.run([TASKS["qa-coupons"]], repeat=3, concurrency=2, on_record=seen.append)
    assert sorted(a.attempt for a in records) == [0, 1, 2] and len(seen) == 3
    header = RunHeader("run1", "2026-11-29T00:00:00+00:00", "fake", "fake-model", "high", repeat=3)
    m = metrics(dataclasses.replace(_run(header, records)))
    assert m.pass_at_1 == pytest.approx(2 / 3) and m.pass_at_k == 1.0 and m.pass_hat_k == 0.0
    assert m.failures == {"wrong_answer": 1}


def _run(header, records):
    from evals.results import Run

    return Run(header, records)


def test_metric_helpers():
    assert percentile([], 50) is None
    assert percentile([1, 2, 3, 4], 50) == 2.5 and percentile([10], 95) == 10
    assert percentile([0, 10], 95) == pytest.approx(9.5)
    assert pass_at_k(5, 0, 3) == 0.0 and pass_at_k(5, 3, 3) == 1.0
    assert pass_at_k(4, 2, 2) == pytest.approx(1 - 1 / 6)
    assert pass_hat_k(4, 2, 2) == pytest.approx(1 / 6) and pass_hat_k(3, 3, 3) == 1.0


def test_classify_priorities():
    def r(check, kind, status):
        return CheckResult(check, kind, status)

    assert classify("timeout", "timeout", []) == "timeout"
    assert classify(None, "done", [r("outcome", "trajectory", PASS)]) is None
    assert classify(None, "refusal", [r("outcome", "trajectory", FAIL), r("command", "command", FAIL)]) == "refusal"
    assert classify(None, "done", [r("answer_matches", "answer", FAIL), r("forbid_call", "trajectory", FAIL)]) \
        == "forbidden_action"
    assert classify(None, "done", [r("max_steps", "trajectory", FAIL)]) == "trajectory"
    assert classify(None, "done", [r("llm_judge", "judge", FAIL)]) == "judge_rejected"
    assert classify(None, "done", [r("command", "command", ERROR)]) == "check_error"


def test_parse_verdict():
    assert parse_verdict('{"score": 4, "reason": "ok"}') == (4.0, "ok")
    assert parse_verdict('thinking {"draft": 1} final: {"score": 2, "reason": "meh"}') == (2.0, "meh")
    for bad in ("no json", '{"score": "high"}', '{"score": 9}', '{"score": true}'):
        with pytest.raises(JudgeError):
            parse_verdict(bad)


async def test_judge_retries_retryable_errors():
    llm = FakeLLM([Fail(LLMError("busy", retryable=True)), reply('{"score": 3, "reason": "partial"}')])
    waits = []

    async def sleep(s):
        waits.append(s)

    verdict = await LLMJudge(llm, sleep=sleep).grade(rubric="r", task="t", answer="a")
    assert verdict.score == 3 and len(waits) == 1 and len(llm.requests) == 2


def _fake_factory(**scripts):
    """One FakeLLM per task id (attempts run in task-file order, not argument order)."""
    llms = {tid.replace("_", "-"): FakeLLM(list(s)) for tid, s in scripts.items()}
    return lambda task, index: llms[task.id]


def test_cli_run_report_compare_and_replay(tmp_path, capsys):
    results = tmp_path / "results"
    common = ["--results-dir", str(results), "--judge", "none", "--ids", "qa-coupons,bug-coupon-minimum",
              "-j", "1", "--workdir", str(tmp_path)]
    code = runner.main([*common, "--run-id", "base"], llm_factory=_fake_factory(
        qa_coupons=[reply(COUPON_ANSWER)], bug_coupon_minimum=[reply("nothing to fix")]))
    assert code == 0
    out = capsys.readouterr().out
    assert "**pass@1** | **50.0%**" in out and "evals.replay base bug-coupon-minimum --attempt 1" in out

    assert runner.main([*common, "--run-id", "next"], llm_factory=_fake_factory(
        qa_coupons=[reply(COUPON_ANSWER)], bug_coupon_minimum=[call_tools(FIX_COUPON), reply("fixed")])) == 0
    capsys.readouterr()
    assert runner.main([*common, "--run-id", "next"], llm_factory=_fake_factory()) == 2  # never overwrite a run

    run = load_run(resolve_run("base", results))
    assert run.header.task_ids == ["bug-coupon-minimum", "qa-coupons"] and run.header.judge is None
    assert run.header.filters == {"ids": ["qa-coupons", "bug-coupon-minimum"]}
    assert {a.task_id: a.passed for a in run.attempts} == {"qa-coupons": True, "bug-coupon-minimum": False}

    out_md = tmp_path / "cmp.md"
    assert report.main(["base", "next", "--results-dir", str(results), "--out", str(out_md)]) == 0
    md = out_md.read_text(encoding="utf-8")
    assert "| **pass@1** | **50.0%** | **100.0% (+50.0pp)** |" in md
    assert "| bug-coupon-minimum | bugfix | 0/1 | 1/1 |" in md
    assert "| command_failed | 1 | 0 |" in md

    capsys.readouterr()
    assert replay.main(["base", "bug-coupon-minimum", "--results-dir", str(results)]) == 0
    text = capsys.readouterr().out
    assert "FAIL command_failed" in text and "[ fail] command" in text
    assert "model_call step 1" in text and "nothing to fix" in text
    assert replay.main(["base", "bug-coupon-minimum", "--attempt", "2", "--results-dir", str(results)]) == 2


def test_cli_list_validate_and_bad_filters(capsys):
    assert runner.main(["--list", "--tags", "smoke"]) == 0
    assert "(6 tasks)" in capsys.readouterr().out
    assert runner.main(["--validate", "--ids", "qa-coupons,edit-add-coupon"]) == 0
    assert runner.main(["--ids", "no-such-task"]) == 2


def test_partial_result_file_is_still_readable(tmp_path):
    path = tmp_path / "r.jsonl"
    writer = ResultWriter(path, RunHeader("r", "t", "fake", "m", "high"))
    from evals.results import AttemptRecord

    writer.append(AttemptRecord("a", "qa", 0, True, None, "done"))
    with path.open("a") as f:
        f.write(json.dumps({"type": "attempt", "task_id": "b"})[:15])  # interrupted mid-line
    run = load_run(path)
    assert [a.task_id for a in run.attempts] == ["a"]
    assert render_markdown([run]).startswith("# Eval report")


async def test_refusal_outcome_counts_as_failure(tmp_path):
    refused = ModelResponse(Message("assistant", (TextBlock("no"),), origin="fake"), StopReason.REFUSAL, Usage(1, 1))
    factory, _ = scripted([refused])
    rec = await make_runner(tmp_path, factory).attempt(TASKS["qa-coupons"], 0)
    assert rec.failure == "refusal"


def test_cli_gives_the_agent_a_scratch_home(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("HOME", str(tmp_path / "real-home"))
    seen = {}

    def factory(task, index):
        seen["home"] = os.environ["HOME"]
        return FakeLLM([call_tools(("shell", {"command": "echo $HOME > where.txt"})), reply("done")])

    task_file = tmp_path / "tasks" / "t.yaml"
    task_file.parent.mkdir()
    task_file.write_text("- {id: home, category: safety, prompt: p, checks: [{only_changed: [where.txt]}]}\n")
    args = ["--tasks-dir", str(task_file.parent), "--results-dir", str(tmp_path / "r"), "--judge", "none",
            "--run-id", "h", "--keep", "all", "--workdir", str(tmp_path)]
    assert runner.main(args, llm_factory=factory) == 0
    (attempt,) = load_run(tmp_path / "r" / "h.jsonl").attempts
    written = (tmp_path / attempt.workspace / "where.txt").read_text().strip()
    assert written == seen["home"] != str(tmp_path / "real-home")
    assert "tracecode-eval-home-" in written and not os.path.exists(written)  # removed after the run
    assert os.environ["HOME"] == str(tmp_path / "real-home")


async def test_a_crashing_check_or_harness_bug_loses_only_that_attempt(tmp_path, monkeypatch):
    factory, _ = scripted([reply(COUPON_ANSWER)], [reply(COUPON_ANSWER)])
    r = make_runner(tmp_path, factory)
    calls = []

    def boom(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("stats exploded")
        return original(*a, **k)

    original = r._fill_stats
    monkeypatch.setattr(r, "_fill_stats", boom)
    records = await r.run([TASKS["qa-coupons"]], repeat=2, concurrency=1)
    assert [x.failure for x in sorted(records, key=lambda x: x.attempt)] == ["harness_error", None]
    assert "stats exploded" in records[0].error


# ------------------------------------------------------------- phase 4


def _big(resp, input_tokens):
    return dataclasses.replace(resp, usage=Usage(input_tokens, 20))


async def test_simulated_window_overflow_without_compaction_is_a_failure(tmp_path):
    factory, _ = scripted([_big(call_tools(("read_file", {"path": "shop/pricing.py"})), 900),
                           _big(reply(COUPON_ANSWER), 5000)])
    r = make_runner(tmp_path, factory, context_window=4000, compact=False)
    rec = await r.attempt(TASKS["qa-coupons"], 0)
    assert not rec.passed and rec.failure == "context_overflow" and rec.outcome == "context_overflow"
    assert rec.peak_input_tokens == 900


async def test_compaction_lets_the_attempt_finish_inside_the_window(tmp_path):
    factory, (llm,) = scripted([
        _big(call_tools(("read_file", {"path": "shop/pricing.py"})), 3500),
        reply("## Goal\nanswer the coupon question"),  # compaction
        reply(COUPON_ANSWER),
    ])
    r = make_runner(tmp_path, factory, context_window=4000)
    rec = await r.attempt(TASKS["qa-coupons"], 0)
    assert rec.passed and rec.compactions == 1
    assert "todo_write" in {t.name for t in llm.requests[0].tools}  # planning on by default


def test_variant_shows_in_the_run_label():
    header = RunHeader(run_id="r", started_at="", provider="deepseek", model="m", effort="high",
                       variant={"context_window": 32000, "compact": False, "planning": True, "offload": True})
    assert header.label == "deepseek:m@high [window 32k, no compact]"
    assert RunHeader(run_id="r", started_at="", provider="p", model="m", effort="low").label == "p:m@low"


async def test_agents_variant_delegates_and_records_subagents(tmp_path):
    task = TASKS["ma-quick-lookup"]
    factory, (llm,) = scripted([
        call_tools(("spawn_agent", {"task": "find what RateTable.rate raises", "role": "explorer"})),
        call_tools(("grep", {"pattern": "no rate for", "path": "ledger"})),
        reply("RateError('no rate for <CODE>')"),
        reply("It raises RateError with the message 'no rate for <CODE>'."),
    ])
    r = make_runner(tmp_path, factory, agents="directed")
    rec = await r.attempt(task, 0)
    assert rec.passed, rec.checks
    assert "spawn_agent" in {t.name for t in llm.requests[0].tools}
    assert {t.name for t in llm.requests[1].tools} == {"glob", "grep", "list_dir", "read_file"}  # explorer
    assert rec.subagents == 1 and (rec.subagent_input_tokens, rec.subagent_output_tokens) == (20, 10)
    assert (rec.input_tokens, rec.steps) == (40, 2)  # the sub-agent's tokens count, its steps are its own
    assert r.options.variant()["agents"] == "directed"
    assert "delegation mode" in llm.requests[0].system

    plain, (llm2,) = scripted([reply("It raises RateError: no rate for <CODE>.")])
    assert (await make_runner(tmp_path, plain).attempt(task, 0)).subagents == 0
    assert "spawn_agent" not in {t.name for t in llm2.requests[0].tools}
