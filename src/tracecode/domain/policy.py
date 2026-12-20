"""Pure decision rules: permissions, budgets and retries."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase

from .tools import Effect, ToolCall, ToolSpec


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


# Shell control operators. An *allow* rule never matches a subject containing
# one, so `shell(git status*)` cannot be stretched to `git status; rm -rf x`.
_COMPOUND = re.compile(r"[;&|`\n<>]|\$\(")
_SEGMENT_SPLIT = re.compile(r"\s*(?:&&|\|\||[;|\n])\s*")
_RULE = re.compile(r"^\s*([A-Za-z0-9_.*-]+)\s*(?:\((.*)\))?\s*$", re.DOTALL)


@dataclass(frozen=True, slots=True)
class PermissionRule:
    """`tool` or `tool(pattern)`; the pattern is an fnmatch glob over the call's
    permission subject (see ToolSpec.permission_key). `*` matches any tool."""

    tool: str
    pattern: str | None
    decision: Decision

    @staticmethod
    def parse(text: str, decision: Decision) -> PermissionRule:
        m = _RULE.match(text)
        if not m:
            raise ValueError(f"invalid permission rule: {text!r} (expected 'tool' or 'tool(pattern)')")
        tool, pattern = m.group(1), m.group(2)
        if pattern is not None and not pattern.strip():
            raise ValueError(f"invalid permission rule: {text!r} (empty pattern)")
        return PermissionRule(tool, pattern.strip() if pattern is not None else None, decision)

    def matches(self, tool: str, subject: str | None) -> bool:
        if self.tool != "*" and self.tool != tool:
            return False
        if self.pattern is None:
            return True
        if subject is None:
            return False
        if self.decision is Decision.ALLOW:
            return not _COMPOUND.search(subject) and fnmatchcase(subject, self.pattern)
        # deny / ask are matched against the whole subject and every segment of a
        # compound command. This is best-effort; the workspace jail and the
        # approval prompt remain the real boundaries.
        candidates = [subject, *(s for s in _SEGMENT_SPLIT.split(subject) if s)]
        return any(fnmatchcase(c.strip(), self.pattern) for c in candidates)

    def __str__(self) -> str:
        return self.tool if self.pattern is None else f"{self.tool}({self.pattern})"


def _subject(spec: ToolSpec, call: ToolCall) -> str | None:
    if spec.permission_key is None:
        return None
    value = call.input.get(spec.permission_key)
    if not isinstance(value, str):
        return None
    if spec.permission_key == "path":
        value = posixpath.normpath(value.replace("\\", "/"))
    return value


@dataclass
class PermissionPolicy:
    """Precedence: deny rules > ask rules > (auto-allowed effect | always-allowed | allow rules) > ask.

    Read-only tools run freely unless a deny/ask rule says otherwise.
    """

    auto_allow: frozenset[Effect] = frozenset({Effect.READ_ONLY})
    denied_tools: frozenset[str] = frozenset()
    rules: tuple[PermissionRule, ...] = ()
    _always_allowed: set[str] = field(default_factory=set)
    # None = every tool; otherwise any other tool is denied (sub-agents, phase 6).
    allowed_tools: frozenset[str] | None = None

    def decide(self, spec: ToolSpec, call: ToolCall) -> Decision:
        return self.evaluate(spec, call)[0]

    def evaluate(self, spec: ToolSpec, call: ToolCall) -> tuple[Decision, PermissionRule | None]:
        """The decision plus the configured rule that produced it, if any."""
        if spec.name in self.denied_tools:
            return Decision.DENY, None
        if self.allowed_tools is not None and spec.name not in self.allowed_tools:
            return Decision.DENY, None
        subject = _subject(spec, call)
        for decision in (Decision.DENY, Decision.ASK):
            for rule in self.rules:
                if rule.decision is decision and rule.matches(spec.name, subject):
                    return decision, rule
        if spec.effect in self.auto_allow or spec.name in self._always_allowed:
            return Decision.ALLOW, None
        for rule in self.rules:
            if rule.decision is Decision.ALLOW and rule.matches(spec.name, subject):
                return Decision.ALLOW, rule
        return Decision.ASK, None

    def always_allow(self, tool_name: str) -> None:
        self._always_allowed.add(tool_name)

    def narrowed(self, tools: frozenset[str]) -> PermissionPolicy:
        """A policy for a sub-agent that may use only `tools` (phase 6).

        Never more permissive than this one: the same rules and auto-allowed effects,
        a snapshot of the tools the user allowed "always" (limited to `tools`), and a
        deny for every other tool. A later "always" answered inside the sub-agent
        stays in the sub-agent's copy."""
        allowed = tools if self.allowed_tools is None else tools & self.allowed_tools
        return PermissionPolicy(
            auto_allow=self.auto_allow,
            denied_tools=self.denied_tools,
            rules=self.rules,
            _always_allowed={t for t in self._always_allowed if t in allowed},
            allowed_tools=allowed,
        )


_STRICTNESS = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.DENY: 2}


def at_least_as_strict(a: Decision, b: Decision) -> bool:
    """Whether decision `a` grants no more than `b` (deny > ask > allow)."""
    return _STRICTNESS[a] >= _STRICTNESS[b]


@dataclass(frozen=True, slots=True)
class Usage:
    """Token usage. `input_tokens` is the *total* prompt size; the cache fields
    are the parts of it that were read from / written to the prompt cache."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
        )

    @property
    def uncached_input_tokens(self) -> int:
        return max(0, self.input_tokens - self.cache_read_tokens - self.cache_write_tokens)

    @property
    def cache_hit_rate(self) -> float:
        return self.cache_read_tokens / self.input_tokens if self.input_tokens else 0.0


@dataclass(frozen=True, slots=True)
class Budget:
    max_steps: int = 50
    max_output_tokens: int | None = None

    def exhausted(self, steps: int, usage: Usage) -> bool:
        if steps >= self.max_steps:
            return True
        return self.max_output_tokens is not None and usage.output_tokens >= self.max_output_tokens


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Exponential backoff with jitter for retryable model errors."""

    max_retries: int = 3
    base_delay_s: float = 1.0
    max_delay_s: float = 30.0
    jitter: float = 0.25  # +/- fraction of the backoff
    max_retry_after_s: float = 60.0  # cap on a server-provided Retry-After

    def delay(self, attempt: int, retry_after: float | None = None, rand: float = 0.5) -> float:
        """Delay before retry number `attempt` (1-based); `rand` is uniform in [0, 1)."""
        backoff = min(self.max_delay_s, self.base_delay_s * 2 ** (attempt - 1))
        backoff *= 1 + self.jitter * (2 * rand - 1)
        if retry_after is not None:
            backoff = max(backoff, min(retry_after, self.max_retry_after_s))
        return max(0.0, backoff)
