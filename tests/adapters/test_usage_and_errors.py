from types import SimpleNamespace

from anthropic.types.beta import BetaMessage
from openai.types.chat import ChatCompletionChunk

from tracecode.adapters.llm._errors import retry_after_seconds
from tracecode.adapters.llm.anthropic_llm import from_anthropic_message
from tracecode.adapters.llm.deepseek_llm import _Accumulator
from tracecode.domain import Usage


def test_anthropic_usage_breaks_out_cache_tokens():
    msg = BetaMessage.model_validate(
        {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {
                "input_tokens": 10, "output_tokens": 5,
                "cache_read_input_tokens": 100, "cache_creation_input_tokens": 40,
            },
        }
    )
    usage = from_anthropic_message(msg).usage
    # Anthropic's input_tokens is the uncached part; the domain total includes the cache.
    assert usage == Usage(150, 5, cache_read_tokens=100, cache_write_tokens=40)
    assert usage.uncached_input_tokens == 10


def _usage_chunk(usage):
    return ChatCompletionChunk.model_validate(
        {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [], "usage": usage}
    )


def test_deepseek_cache_hit_tokens():
    acc = _Accumulator()
    acc.feed(_usage_chunk({
        "prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020,
        "prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200,
    }))
    assert acc.usage == Usage(1000, 20, cache_read_tokens=800)


def test_openai_style_cached_tokens_fallback():
    acc = _Accumulator()
    acc.feed(_usage_chunk({
        "prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55,
        "prompt_tokens_details": {"cached_tokens": 30},
    }))
    assert acc.usage.cache_read_tokens == 30


def test_retry_after_parsing():
    def err(headers):
        return SimpleNamespace(response=SimpleNamespace(headers=headers))

    assert retry_after_seconds(err({"retry-after": "7"})) == 7.0
    assert retry_after_seconds(err({"retry-after-ms": "1500", "retry-after": "9"})) == 1.5
    assert retry_after_seconds(err({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"})) is None
    assert retry_after_seconds(err({})) is None
    assert retry_after_seconds(Exception("no response")) is None


def test_served_model_is_reported():
    msg = BetaMessage.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })
    assert from_anthropic_message(msg).model == "claude-opus-5-5"
    acc = _Accumulator()
    acc.feed(_usage_chunk({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}))
    assert acc.result().model == "m"
