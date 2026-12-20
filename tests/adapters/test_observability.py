import io
import json

import pytest

from tracecode.adapters.cli import ConsoleEventSink, format_report, format_timeline
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, Slow, call_tools, reply
from tracecode.adapters.observability import DEFAULT_PRICES, JsonlTraceStore, parse_prices, read_trace_file
from tracecode.adapters.persistence import JsonlSessionRepository
from tracecode.application import AgentLoop, FanoutSink, ToolRegistry, Tracer, build_timeline, find_price, summarize
from tracecode.domain import ModelPrice, Session, ToolOutput, ToolSpec, TurnFinished, TurnOutcome, Usage


class Echo:
    spec = ToolSpec("echo", "echo", {"type": "object"})

    async def run(self, input, ctx):
        return ToolOutput("ok")


async def run_turns(tmp_path, *scripts, store=None):
    clock = ManualClock()
    traces = JsonlTraceStore(tmp_path / "traces")
    tracer = Tracer([traces], clock=clock)
    session = Session()
    for script in scripts:
        loop = AgentLoop(FakeLLM(script, clock=clock), ToolRegistry([Echo()]), events=tracer, clock=clock,
                         store=store)
        await loop.run_turn(session, "go")
    return traces, session, tracer


async def test_jsonl_store_round_trips_traces(tmp_path):
    traces, session, tracer = await run_turns(
        tmp_path, [Slow(call_tools(("echo", {})), total_s=0.5), Slow(reply("done"), ttft_s=0.1, total_s=0.3)],
        [reply("again")],
    )
    loaded = traces.load(session.id)
    assert len(loaded) == 2
    assert loaded[-1] == tracer.last_trace  # every field survives the file, including times
    assert [s.name for s in loaded[0].spans] == ["turn", "model_call", "tool_call", "model_call"]
    assert loaded[0].session_id == session.id
    assert traces.session_ids() == [session.id]
    lines = (tmp_path / "traces" / f"{session.id}.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["name"] == "turn" and len(lines) == 6


async def test_partial_line_and_incomplete_trace_are_ignored(tmp_path):
    traces, session, _ = await run_turns(tmp_path, [reply("a")], [reply("b")])
    path = traces.path_for(session.id)
    lines = path.read_text().splitlines(keepends=True)
    # drop the root of the second trace (orphaned children) and cut the last line short
    second_root = next(i for i, line in enumerate(lines) if i > 0 and json.loads(line)["name"] == "turn")
    del lines[second_root]
    path.write_text("".join(lines)[:-10])
    assert len(read_trace_file(path)) == 1


def test_store_rejects_unsafe_session_ids(tmp_path):
    with pytest.raises(ValueError):
        JsonlTraceStore(tmp_path).path_for("../x")


def test_parse_prices():
    prices = parse_prices({"m": {"input": 1, "output": "2"}})
    assert prices["m"] == ModelPrice(1.0, 2.0, cache_read=1.0, cache_write=1.0)
    for bad in ([], {"m": {"input": 1}}, {"m": {"input": 1, "output": 2, "x": 3}}, {"m": {"input": "a", "output": 1}}):
        with pytest.raises(ValueError):
            parse_prices(bad)


def test_default_prices_and_lookup():
    opus = find_price(DEFAULT_PRICES, "claude-opus-5-5")
    assert opus is not None and opus.cache_write == pytest.approx(opus.input * 1.25)
    assert find_price(DEFAULT_PRICES, "DeepSeek-Flash") is DEFAULT_PRICES["deepseek-flash"]
    assert find_price(DEFAULT_PRICES, "claude-opus-5-5-fast") is opus
    assert find_price(DEFAULT_PRICES, "gpt-x") is None
    # cache reads cost less than misses everywhere; writes never less than input
    assert all(p.cache_read < p.input and p.cache_write >= p.input for p in DEFAULT_PRICES.values() if p.input)
    # 1M uncached + 1M output on opus = $24
    assert opus.cost(Usage(1_000_000, 1_000_000)) == pytest.approx(24.0)


async def test_report_and_timeline_render(tmp_path):
    traces, session, _ = await run_turns(
        tmp_path, [Slow(call_tools(("echo", {})), total_s=0.5), Slow(reply("done"), ttft_s=0.1, total_s=1.5)],
    )
    text = format_report(summarize(traces.load(session.id), DEFAULT_PRICES), per_step=True)
    assert "estimated cost $0.0000" in text and "cache hit by step" in text and "step 2" in text
    assert "2.00s" in text  # total turn time
    timeline = format_timeline(build_timeline(traces.load(session.id)[0], session.messages))
    assert "tool_call echo -> ok" in timeline and "result: ok" in timeline and "turn done" in timeline
    assert format_report(summarize([], {})) == "(no traced turns yet)"


def test_console_prints_turn_duration():
    out = io.StringIO()
    ConsoleEventSink(out).publish(TurnFinished(TurnOutcome.DONE, 2, Usage(10, 5), latency_ms=1234))
    assert "2 step(s), 1.2s" in out.getvalue()


async def test_otel_exporter_preserves_tree_and_times(tmp_path):
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from tracecode.adapters.observability.otel_tracer import OtelTraceExporter

    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    otel = OtelTraceExporter(provider)
    clock = ManualClock()
    tracer = Tracer([otel], clock=clock)
    loop = AgentLoop(FakeLLM([Slow(call_tools(("echo", {})), total_s=0.5), reply("x")], clock=clock),
                     ToolRegistry([Echo()]), events=FanoutSink(tracer), clock=clock)
    await loop.run_turn(Session(), "go")

    spans = {s.name: s for s in memory.get_finished_spans()}
    assert set(spans) == {"turn", "model_call", "tool_call"}
    root = spans["turn"]
    assert all(s.parent.span_id == root.context.span_id for n, s in spans.items() if n != "turn")
    assert len({s.context.trace_id for s in memory.get_finished_spans()}) == 1
    model = next(s for s in memory.get_finished_spans() if s.name == "model_call")
    assert model.end_time - model.start_time == 500_000_000
    assert model.attributes["tracecode.step"] == 1 and model.attributes["tracecode.input_tokens"] == 10
    assert root.attributes["tracecode.outcome"] == "done"


async def test_cli_report_and_replay_end_to_end(tmp_path, capsys, monkeypatch):
    from tracecode.adapters.persistence import session_dir_for
    from tracecode.bootstrap import Config
    from tracecode.trace_cli import replay_main, report_main

    monkeypatch.delenv("TRACECODE_HOME", raising=False)
    home, ws = tmp_path / "home", tmp_path / "ws"
    ws.mkdir()
    cfg = Config(home=home, workspace=ws)
    clock = ManualClock()
    store = JsonlSessionRepository(session_dir_for(home, ws), workspace=ws)
    tracer = Tracer([JsonlTraceStore(cfg.trace_dir)], clock=clock)
    loop = AgentLoop(FakeLLM([Slow(call_tools(("echo", {"q": 1})), total_s=0.4), reply("finished")], clock=clock),
                     ToolRegistry([Echo()]), events=tracer, clock=clock, store=store)
    session = Session()
    await loop.run_turn(session, "do the thing")

    base = ["--home", str(home), "--workspace", str(ws)]
    assert report_main(base + ["--steps"]) == 0
    out = capsys.readouterr().out
    assert "turns 1" in out and "step 1" in out

    assert replay_main(base + [session.id[:6]]) == 0
    out = capsys.readouterr().out
    assert "do the thing" in out and "input: {'q': 1}" in out and "text: finished" in out

    assert replay_main(base + ["--list"]) == 0
    assert "done" in capsys.readouterr().out
    assert replay_main(base + ["--turn", "5"]) == 2
    assert replay_main(base + ["zzz"]) == 2


async def test_memory_upkeep_in_report_and_replay(tmp_path, capsys, monkeypatch):
    import json

    from tracecode.adapters.memory import InMemoryMemoryStore
    from tracecode.adapters.persistence import session_dir_for
    from tracecode.application import MemoryCurator, MemoryService
    from tracecode.bootstrap import Config
    from tracecode.trace_cli import replay_main, report_main

    monkeypatch.delenv("TRACECODE_HOME", raising=False)
    home, ws = tmp_path / "home", tmp_path / "ws"
    ws.mkdir()
    cfg = Config(home=home, workspace=ws)
    clock = ManualClock()
    tracer = Tracer([JsonlTraceStore(cfg.trace_dir)], clock=clock)
    memory = MemoryService(InMemoryMemoryStore(), user_id="u", workspace_id="w", clock=clock)
    await memory.remember("The user uses Python 3.11.")
    extraction = reply(json.dumps({"memories": [
        {"content": "The user uses Python 3.12.", "kind": "fact", "importance": 0.8, "source": "user"},
        {"content": "The user is debugging.", "kind": "episode", "importance": 0.1, "source": "user"},
    ]}))
    old_id = (await memory.list())[0].id
    decision = reply(json.dumps({"decisions": [
        {"candidate": 0, "op": "UPDATE", "target": old_id, "content": None, "reason": "upgraded"}]}))
    curator = MemoryCurator(memory, FakeLLM([extraction, decision]), tracer=tracer)
    store = JsonlSessionRepository(session_dir_for(home, ws), workspace=ws)
    loop = AgentLoop(FakeLLM([reply("noted")], clock=clock), ToolRegistry(), events=tracer, clock=clock,
                     store=store, hooks=[curator])
    session = Session()
    await loop.run_turn(session, "I upgraded to Python 3.12")
    await loop.drain()

    base = ["--home", str(home), "--workspace", str(ws)]
    assert report_main(base) == 0
    out = capsys.readouterr().out
    assert "turns 1" in out  # the upkeep trace is not counted as a turn
    assert "memory upkeep   1 update(s): 2 candidate(s), dropped 1, add 0, update 1" in out

    assert replay_main(base + ["--list"]) == 0
    assert len([line for line in capsys.readouterr().out.splitlines() if line.strip()]) == 1
    assert replay_main(base) == 0
    out = capsys.readouterr().out
    assert "memory update after this turn" in out
    assert f"UPDATE candidate 0  [{old_id} -> " in out and "reason: upgraded" in out
    assert "dropped candidate 1" in out and "importance 0.10 below 0.30" in out


async def test_console_approval_denies_when_stdin_is_closed(monkeypatch, capsys):
    from tracecode.adapters.cli import ConsoleApproval
    from tracecode.application import ApprovalAnswer
    from tracecode.domain import Effect, ToolCall, ToolSpec

    def eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    answer = await ConsoleApproval().ask(ToolCall("c", "shell", {"command": "ls"}), ToolSpec("shell", "", {},
                                                                                            Effect.DESTRUCTIVE))
    assert answer is ApprovalAnswer.DENY and "denied" in capsys.readouterr().out
