from anthropic.types.beta import BetaMessage

from tracecode.adapters.llm.anthropic_llm import (
    FALLBACK_BETA,
    AnthropicLLM,
    AnthropicSettings,
    from_anthropic_message,
    to_anthropic_messages,
)
from tracecode.application import ModelRequest
from tracecode.domain import (
    Effect,
    Message,
    OpaqueBlock,
    ReasoningBlock,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

SPEC = ToolSpec("read_file", "read", {"type": "object", "properties": {}}, Effect.READ_ONLY)


def _msg(content, stop="end_turn", **extra):
    return BetaMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100},
            **extra,
        }
    )


def _llm(**kw):
    return AnthropicLLM(AnthropicSettings(**kw), client=object())


def test_build_params_defaults():
    params = _llm().build_params(ModelRequest("sys", [Message.user_text("hi")], [SPEC]))
    assert params["model"] == "claude-opus-5-5"
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "high"}
    assert params["betas"] == [FALLBACK_BETA] and params["fallbacks"] == "default"
    assert params["tools"][0]["eager_input_streaming"] is True
    assert "temperature" not in params and "tool_choice" not in params


def test_build_params_options():
    params = _llm(fallbacks=False, show_thinking=True).build_params(ModelRequest("s", [], []))
    assert "fallbacks" not in params and "betas" not in params
    assert params["thinking"]["display"] == "summarized"
    assert "fallbacks" not in _llm(model="claude-haiku-5-5").build_params(ModelRequest("s", [], []))


def test_response_mapping_and_thinking_echo():
    thinking = {"type": "thinking", "thinking": "hmm", "signature": "sig123"}
    resp = from_anthropic_message(
        _msg(
            [
                thinking,
                {"type": "text", "text": "Reading."},
                {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a"}},
            ],
            stop="tool_use",
        )
    )
    assert resp.stop_reason is StopReason.TOOL_USE
    assert resp.usage.input_tokens == 110
    kinds = [type(b) for b in resp.message.blocks]
    assert kinds == [ReasoningBlock, TextBlock, ToolCallBlock]

    history = [
        Message.user_text("go"),
        resp.message,
        Message("user", (TextBlock("also"), ToolResultBlock("toolu_1", "data"))),
    ]
    wire = to_anthropic_messages(history)
    assert wire[1]["content"][0] == thinking  # echoed verbatim, signature intact
    assert wire[1]["content"][2] == {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a"}}
    assert [b["type"] for b in wire[2]["content"]] == ["tool_result", "text"]  # results first


def test_foreign_reasoning_not_echoed():
    foreign = Message("assistant", (ReasoningBlock("r", "deepseek"), TextBlock("hi")), origin="deepseek")
    wire = to_anthropic_messages([Message.user_text("x"), foreign])
    assert wire[1]["content"] == [{"type": "text", "text": "hi"}]


def test_refusal_mapping():
    resp = from_anthropic_message(
        _msg([], stop="refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": None})
    )
    assert resp.stop_reason is StopReason.REFUSAL and "cyber" in resp.detail


def test_fallback_echo_rule_drops_pre_boundary_internal_blocks():
    from tracecode.adapters.llm.anthropic_llm import _apply_fallback_echo_rule

    blocks = [
        {"type": "thinking", "thinking": "", "signature": "s"},
        {"type": "text", "text": "partial"},
        {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        {"type": "thinking", "thinking": "", "signature": "s2"},
        {"type": "text", "text": "rest"},
    ]
    kept = [b["type"] for b in _apply_fallback_echo_rule(blocks)]
    assert kept == ["text", "fallback", "thinking", "text"]


def test_unknown_blocks_become_opaque_and_echo():
    block = {"type": "future_block", "data": 1}
    msg = Message("assistant", (OpaqueBlock("anthropic", "future_block", raw=block),), origin="anthropic")
    assert to_anthropic_messages([Message.user_text("x"), msg])[1]["content"] == [block]
