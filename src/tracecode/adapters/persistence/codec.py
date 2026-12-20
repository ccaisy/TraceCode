"""Domain messages <-> JSON-safe dicts.

`raw` and `origin` are stored verbatim: providers require some blocks (signed
thinking, DeepSeek tool-call arguments) to be echoed back byte-for-byte, so a
resumed session must carry them exactly as they were received.
"""

from __future__ import annotations

from typing import Any

from ...domain import (
    Block,
    Checkpoint,
    Message,
    OpaqueBlock,
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)

FORMAT_VERSION = 1


def encode_message(message: Message) -> dict[str, Any]:
    data: dict[str, Any] = {"role": message.role, "blocks": [encode_block(b) for b in message.blocks]}
    if message.origin is not None:
        data["origin"] = message.origin
    return data


def decode_message(data: dict[str, Any]) -> Message:
    role = data["role"]
    if role not in ("user", "assistant"):
        raise ValueError(f"invalid role: {role!r}")
    return Message(role=role, blocks=tuple(decode_block(b) for b in data["blocks"]), origin=data.get("origin"))


def encode_block(block: Block) -> dict[str, Any]:
    match block:
        case TextBlock(text=text):
            data: dict[str, Any] = {"type": "text", "text": text}
        case ToolCallBlock(id=id_, name=name, input=inp, parse_error=err):
            data = {"type": "tool_call", "id": id_, "name": name, "input": None if inp is None else dict(inp)}
            if err is not None:
                data["parse_error"] = err
        case ToolResultBlock(call_id=call_id, content=content, is_error=is_error):
            data = {"type": "tool_result", "call_id": call_id, "content": content, "is_error": is_error}
        case ReasoningBlock(text=text, provider=provider):
            data = {"type": "reasoning", "text": text, "provider": provider}
        case OpaqueBlock(provider=provider, kind=kind):
            data = {"type": "opaque", "provider": provider, "kind": kind}
        case _:
            raise TypeError(f"unknown block type: {type(block).__name__}")
    if block.raw is not None:
        data["raw"] = dict(block.raw)
    return data


def decode_block(data: dict[str, Any]) -> Block:
    raw = data.get("raw")
    match data.get("type"):
        case "text":
            return TextBlock(data["text"], raw=raw)
        case "tool_call":
            return ToolCallBlock(data["id"], data["name"], data["input"], data.get("parse_error"), raw=raw)
        case "tool_result":
            return ToolResultBlock(data["call_id"], data["content"], bool(data["is_error"]), raw=raw)
        case "reasoning":
            return ReasoningBlock(data["text"], data["provider"], raw=raw)
        case "opaque":
            return OpaqueBlock(data["provider"], data["kind"], raw=raw)
        case other:
            raise ValueError(f"unknown block type: {other!r}")


def encode_checkpoint(checkpoint: Checkpoint) -> dict[str, Any]:
    return {
        "upto": checkpoint.upto, "summary": checkpoint.summary, "created_at": checkpoint.created_at,
        "reason": checkpoint.reason, "tokens_before": checkpoint.tokens_before,
    }


def decode_checkpoint(data: dict[str, Any]) -> Checkpoint:
    return Checkpoint(
        upto=int(data["upto"]), summary=str(data["summary"]), created_at=float(data.get("created_at", 0.0)),
        reason=str(data.get("reason", "auto")), tokens_before=int(data.get("tokens_before", 0)),
    )
