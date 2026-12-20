"""Tool specifications - what a tool *is*, not how it runs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # policy imports this module, so only for annotations
    from .policy import Usage


class Effect(StrEnum):
    READ_ONLY = "read_only"
    WRITES = "writes"
    NETWORK = "network"
    DESTRUCTIVE = "destructive"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    effect: Effect = Effect.READ_ONLY
    # Input field that permission rules match against, e.g. "path" or "command".
    permission_key: str | None = None
    # Whether a large result may be moved out of the context into a file (phase 4).
    # Off for tools that already page their output (read_file), or reading the
    # stored file back would be offloaded again.
    offload: bool = True


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    input: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ToolOutput:
    content: str
    is_error: bool = False
    # Model tokens the tool itself spent (a sub-agent, phase 6). The loop adds them to the
    # turn's usage, so the caller's budget covers them; never sent to the model or stored.
    usage: Usage | None = None

    @staticmethod
    def error(message: str) -> ToolOutput:
        return ToolOutput(content=message, is_error=True)


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def validate_input(schema: Mapping[str, Any], value: Any, path: str = "$") -> list[str]:
    """Validate `value` against a JSON Schema subset.

    Supported: type, properties, required, additionalProperties(false), items, enum.
    Returns a list of error strings (empty means valid).
    """
    errors: list[str] = []
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        ok = False
        for t in types:
            py = _JSON_TYPES.get(t)
            if py is None:
                continue
            # bool is a subclass of int in Python; JSON keeps them distinct.
            if t in ("integer", "number") and isinstance(value, bool):
                continue
            if isinstance(value, py):
                ok = True
                break
        if not ok:
            return [f"{path}: expected {expected}, got {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {list(schema['enum'])}")

    if isinstance(value, dict):
        props: Mapping[str, Any] = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required property '{key}'")
        for key, sub in value.items():
            if key in props:
                errors.extend(validate_input(props[key], sub, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property '{key}'")

    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errors.extend(validate_input(schema["items"], item, f"{path}[{i}]"))

    return errors
