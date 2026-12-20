from openai.types.chat import ChatCompletionChunk

from tracecode.adapters.llm.deepseek_llm import (
    DeepSeekLLM,
    DeepSeekSettings,
    _Accumulator,
    to_deepseek_messages,
)
from tracecode.application import ModelRequest
from tracecode.domain import (
    Effect,
    Message,
    ReasoningBlock,
    ReasoningDelta,
    StopReason,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

SPEC = ToolSpec("shell", "run", {"type": "object", "properties": {}}, Effect.DESTRUCTIVE)


def chunk(delta=None, finish=None, usage=None):
    data = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "deepseek-v4-pro",
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage:
        data["usage"] = usage
    return ChatCompletionChunk.model_validate(data)


def test_build_params():
    llm = DeepSeekLLM(DeepSeekSettings(), client=object())
    p = llm.build_params(ModelRequest("sys", [Message.user_text("hi")], [SPEC]))
    assert p["model"] == "deepseek-flash" and p["stream"] is True
    assert p["extra_body"] == {"thinking": {"type": "enabled"}}
    assert p["reasoning_effort"] == "high"
    assert p["tools"][0]["function"]["name"] == "shell"
    assert p["messages"][0] == {"role": "system", "content": "sys"}


def test_stream_accumulation():
    acc = _Accumulator()
    events = []
    for c in [
        chunk({"role": "assistant", "reasoning_content": "think "}),
        chunk({"reasoning_content": "more"}),
        chunk({"content": "Let me run it."}),
        chunk({"tool_calls": [{"index": 0, "id": "call_0", "type": "function",
                                "function": {"name": "shell", "arguments": '{"comm'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'and": "dir"}'}}]}),
        chunk({"tool_calls": [{"index": 1, "id": "call_1", "type": "function",
                                "function": {"name": "shell", "arguments": "{bad"}}]}, finish="tool_calls"),
        chunk(usage={"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}),
    ]:
        events.extend(acc.feed(c))
    assert [type(e) for e in events] == [ReasoningDelta, ReasoningDelta, TextDelta]

    resp = acc.result()
    assert resp.stop_reason is StopReason.TOOL_USE
    assert resp.usage.input_tokens == 50 and resp.usage.output_tokens == 20
    reasoning, text, good, bad = resp.message.blocks
    assert isinstance(reasoning, ReasoningBlock) and reasoning.text == "think more"
    assert isinstance(text, TextBlock)
    assert isinstance(good, ToolCallBlock) and good.input == {"command": "dir"}
    assert bad.input is None and bad.parse_error


def test_serialization_echoes_reasoning_and_orders_tool_messages():
    assistant = Message(
        "assistant",
        (
            ReasoningBlock("why", "deepseek"),
            TextBlock(""),
            ToolCallBlock("call_0", "shell", {"command": "dir"}, raw={"arguments": '{"command":"dir"}'}),
        ),
        origin="deepseek",
    )
    results = Message("user", (ToolResultBlock("call_0", "boom", is_error=True), TextBlock("note")))
    final = Message("assistant", (TextBlock("done"),), origin="anthropic")
    wire = to_deepseek_messages("", [Message.user_text("go"), assistant, results, final])

    assert wire[0] == {"role": "user", "content": "go"}
    a = wire[1]
    assert a["reasoning_content"] == "why" and a["content"] == ""
    assert a["tool_calls"][0]["function"]["arguments"] == '{"command":"dir"}'  # raw echo
    assert wire[2] == {"role": "tool", "tool_call_id": "call_0", "content": "ERROR: boom"}
    assert wire[3] == {"role": "user", "content": "note"}
    assert wire[4]["reasoning_content"] == ""  # foreign turn still carries the field
