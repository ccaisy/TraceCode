from __future__ import annotations

from collections.abc import Iterable

from ..domain import ToolSpec
from .ports import ToolPort


class ToolRegistry:
    def __init__(self, tools: Iterable[ToolPort] = ()) -> None:
        self._tools: dict[str, ToolPort] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: ToolPort) -> None:
        name = tool.spec.name
        if name in self._tools:
            raise ValueError(f"duplicate tool name: {name}")
        self._tools[name] = tool

    def get(self, name: str) -> ToolPort | None:
        return self._tools.get(name)

    def specs(self) -> tuple[ToolSpec, ...]:
        # Sorted so the tool list is byte-stable across requests (prompt caching).
        return tuple(self._tools[n].spec for n in sorted(self._tools))
