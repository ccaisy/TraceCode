"""Composition root: the only module that knows every concrete class."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .application import (
    COMPACTION_NOTE,
    DEFAULT_SYSTEM_PROMPT,
    DELEGATION_NOTE,
    PLANNING_NOTE,
    AgentLoop,
    ApprovalPort,
    BudgetReminder,
    ClockPort,
    CompactionConfig,
    Compactor,
    ContextBuilder,
    CuratorConfig,
    EmbeddingPort,
    EventSinkPort,
    FanoutSink,
    Hook,
    LLMError,
    LLMPort,
    MemoryConfig,
    MemoryContextProvider,
    MemoryCurator,
    MemoryService,
    OffloadConfig,
    PlanReminder,
    ReminderPort,
    SessionNotFoundError,
    SessionRepositoryPort,
    SubagentRunner,
    SystemClock,
    ToolOutputOffloader,
    ToolPort,
    ToolRegistry,
    TraceExporterPort,
    Tracer,
    TraceStorePort,
    memory_system_note,
    summarize,
    workspace_note,
)
from .domain import (
    DEFAULT_PRIVACY_RULES,
    DEFAULT_ROLES,
    AgentRole,
    Budget,
    Decision,
    DelegationLimits,
    Effect,
    ModelPrice,
    Notice,
    PermissionPolicy,
    PermissionRule,
    PrivacyAction,
    PrivacyRule,
    RetryPolicy,
    Session,
    effective_rules,
)

DEFAULT_PROVIDER = "deepseek"
DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "deepseek": "deepseek-flash"}
# Background memory extraction runs after every turn, so it defaults to a cheap model.
DEFAULT_MEMORY_MODELS = {"anthropic": "claude-haiku-5-5", "deepseek": "deepseek-flash"}
SETTINGS_FILE = "settings.json"
LATEST = "latest"
EMBEDDINGS = ("none", "api", "local")
# Context windows (tokens) assumed when neither --context-window nor settings say otherwise.
# Conservative: compaction triggers on a share of this, so too small only means compacting early.
DEFAULT_CONTEXT_WINDOWS = {"anthropic": 200_000, "deepseek": 128_000}
# Memory writes only touch the memory store and can be undone, so they need no approval.
# User deny / ask rules still take precedence over these.
MEMORY_ALLOW_RULES = tuple(PermissionRule.parse(name, Decision.ALLOW) for name in ("remember", "forget"))


def load_dotenv(path: Path = Path(".env")) -> None:
    """Load KEY=VALUE lines from a .env file. Existing environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


@dataclass(frozen=True)
class Config:
    provider: str = DEFAULT_PROVIDER
    model: str | None = None
    effort: str = "high"
    max_steps: int = 50
    max_retries: int = 3
    workspace: Path = Path(".")
    home: Path = Path.home() / ".tracecode"
    show_thinking: bool = False
    anthropic_fallbacks: bool = True
    deepseek_base_url: str | None = None
    save_sessions: bool = True
    resume: str | None = None  # session id / prefix, or LATEST
    trace: bool = True
    otel: bool = False
    otel_endpoint: str | None = None
    memory: bool = True
    memory_inject: bool = True  # automatic <memory> injection; the tools work either way
    user_id: str = "local"
    embedding: str = "none"  # none (keyword-only recall) | api | local
    embedding_model: str | None = None
    embedding_base_url: str | None = None
    memory_extract: bool = True  # automatic extraction after each turn (phase 3b)
    memory_model: str | None = None  # model for extraction / consolidation; None = cheap default
    context_window: int | None = None  # tokens; None = settings `context.window`, else the provider default
    compact: bool = True  # automatic compaction (phase 4)
    planning: bool = True  # todo_write + plan reminders (phase 4)
    offload: bool = True  # large tool outputs go to .tracecode/outputs/ (phase 4)
    audit: bool = True  # permission audit log under <home>/audit/ (phase 4)
    agents: bool = True  # spawn_agent: delegate subtasks to sub-agents (phase 6)
    stdio: bool = False  # serve the local TUI over stdin/stdout instead of the REPL

    @property
    def resolved_model(self) -> str:
        return self.model or DEFAULT_MODELS[self.provider]

    @property
    def trace_dir(self) -> Path:
        """Per-workspace trace directory, next to (not inside) the session directory."""
        from .adapters.persistence import session_dir_for

        return self.home / "traces" / session_dir_for(self.home, self.workspace).name

    @property
    def memory_db(self) -> Path:
        """One memory database per user home, shared by all workspaces (scope decides visibility)."""
        return self.home / "memory.db"

    @property
    def workspace_id(self) -> str:
        from .adapters.persistence import session_dir_for

        return session_dir_for(self.home, self.workspace).name

    @property
    def audit_file(self) -> Path:
        return self.home / "audit" / f"{self.workspace_id}.jsonl"

    @property
    def settings_files(self) -> tuple[Path, ...]:
        """User-level first, then workspace-level; rules from both apply."""
        return (self.home / SETTINGS_FILE, self.workspace / ".tracecode" / SETTINGS_FILE)


def load_config(argv: list[str] | None = None) -> tuple[Config, str | None]:
    load_dotenv()
    env = os.environ
    p = argparse.ArgumentParser(prog="tracecode", description="TraceCode agent harness")
    p.add_argument("--provider", choices=sorted(DEFAULT_MODELS),
                   default=env.get("TRACECODE_PROVIDER", DEFAULT_PROVIDER))
    p.add_argument("--model", default=env.get("TRACECODE_MODEL"))
    p.add_argument("--effort", default=env.get("TRACECODE_EFFORT", "high"))
    p.add_argument("--max-steps", type=int, default=int(env.get("TRACECODE_MAX_STEPS", "50")))
    p.add_argument("--max-retries", type=int, default=int(env.get("TRACECODE_MAX_RETRIES", "3")))
    p.add_argument("--workspace", type=Path, default=Path(env.get("TRACECODE_WORKSPACE", ".")))
    p.add_argument("--show-thinking", action="store_true")
    p.add_argument(
        "--resume", nargs="?", const=LATEST, metavar="ID",
        help="continue a saved session (id or prefix; the most recent one if omitted)",
    )
    p.add_argument("--no-save", action="store_true", help="do not save this session")
    p.add_argument("--no-trace", action="store_true", help="do not write trace files")
    p.add_argument("--otel", action="store_true", help="also export traces over OTLP/HTTP (needs the 'otel' extra)")
    p.add_argument("--no-memory", action="store_true", help="disable long-term memory for this run")
    p.add_argument(
        "--embedding", choices=EMBEDDINGS, default=env.get("TRACECODE_EMBEDDING", "none"),
        help="memory embeddings: none (keyword-only), api (OpenAI-compatible), local (fastembed)",
    )
    p.add_argument("--context-window", type=int, default=_int_env(env, "TRACECODE_CONTEXT_WINDOW"), metavar="TOKENS",
                   help="the model's context window; compaction triggers on a share of it "
                        f"(default: settings, else {DEFAULT_CONTEXT_WINDOWS})")
    p.add_argument("--no-compact", action="store_true", help="disable automatic context compaction")
    p.add_argument("--no-plan", action="store_true", help="disable the todo_write planning tool and plan reminders")
    p.add_argument("--no-agents", action="store_true", help="disable sub-agents (the spawn_agent tool)")
    p.add_argument("-p", "--prompt", help="run a single prompt and exit")
    p.add_argument("--stdio", action="store_true",
                   help="serve a local terminal UI over stdin/stdout (JSON lines; started by tui/)")
    a = p.parse_args(argv)
    if a.stdio and a.prompt:
        p.error("--stdio and --prompt are mutually exclusive")
    cfg = Config(
        provider=a.provider,
        model=a.model,
        effort=a.effort,
        max_steps=a.max_steps,
        max_retries=max(0, a.max_retries),
        workspace=a.workspace,
        home=Path(env["TRACECODE_HOME"]) if env.get("TRACECODE_HOME") else Path.home() / ".tracecode",
        show_thinking=a.show_thinking,
        anthropic_fallbacks=env.get("TRACECODE_ANTHROPIC_FALLBACKS", "default") != "off",
        deepseek_base_url=env.get("DEEPSEEK_BASE_URL"),
        save_sessions=not a.no_save and env.get("TRACECODE_SAVE_SESSIONS", "on") != "off",
        resume=a.resume,
        trace=not a.no_trace and env.get("TRACECODE_TRACE", "on") != "off",
        otel=a.otel or env.get("TRACECODE_OTEL", "off") == "on",
        otel_endpoint=_otel_endpoint(env),
        memory=not a.no_memory and env.get("TRACECODE_MEMORY", "on") != "off",
        memory_inject=env.get("TRACECODE_MEMORY_INJECT", "on") != "off",
        user_id=env.get("TRACECODE_USER", "local"),
        embedding=a.embedding,
        embedding_model=env.get("TRACECODE_EMBEDDING_MODEL"),
        embedding_base_url=env.get("TRACECODE_EMBEDDING_BASE_URL"),
        memory_extract=env.get("TRACECODE_MEMORY_EXTRACT", "on") != "off",
        memory_model=env.get("TRACECODE_MEMORY_MODEL"),
        context_window=a.context_window,
        compact=not a.no_compact and env.get("TRACECODE_COMPACT", "on") != "off",
        planning=not a.no_plan and env.get("TRACECODE_PLANNING", "on") != "off",
        offload=env.get("TRACECODE_OFFLOAD", "on") != "off",
        audit=env.get("TRACECODE_AUDIT", "on") != "off",
        agents=not a.no_agents and env.get("TRACECODE_AGENTS", "on") != "off",
        stdio=a.stdio,
    )
    return cfg, a.prompt


def _int_env(env: os._Environ[str] | dict[str, str], name: str) -> int | None:
    value = env.get(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise SystemExit(f"[config error] {name} must be an integer, got {value!r}") from None


def _otel_endpoint(env: os._Environ[str] | dict[str, str]) -> str | None:
    """Standard OTel variables; the generic endpoint gets the traces path appended."""
    if env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        return env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
    if env.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/") + "/v1/traces"
    return None


def _read_settings(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: invalid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: settings must be a JSON object")
    return data


def load_permission_rules(paths: Iterable[Path]) -> tuple[PermissionRule, ...]:
    """Read `permissions.{allow,ask,deny}` rule lists from each existing settings file.

    {"permissions": {"allow": ["shell(git status*)"], "ask": [], "deny": ["shell(rm *)"]}}
    """
    rules: list[PermissionRule] = []
    for path in paths:
        data = _read_settings(path)
        if data is None:
            continue
        perms = data.get("permissions", {})
        if not isinstance(perms, dict):
            raise ValueError(f"{path}: 'permissions' must be an object")
        for key in perms:
            if key not in ("allow", "ask", "deny"):
                raise ValueError(f"{path}: unknown permissions key {key!r} (expected allow / ask / deny)")
        for decision in (Decision.ALLOW, Decision.ASK, Decision.DENY):
            entries = perms.get(decision.value, [])
            if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
                raise ValueError(f"{path}: permissions.{decision.value} must be a list of strings")
            try:
                rules.extend(PermissionRule.parse(e, decision) for e in entries)
            except ValueError as e:
                raise ValueError(f"{path}: {e}") from e
    return tuple(rules)


def load_prices(paths: Iterable[Path]) -> dict[str, ModelPrice]:
    """Default price table, overridden by `pricing` in each settings file (later files win)."""
    from .adapters.observability import DEFAULT_PRICES, parse_prices

    prices = dict(DEFAULT_PRICES)
    for path in paths:
        data = _read_settings(path)
        if data is not None and "pricing" in data:
            prices.update(parse_prices(data["pricing"], str(path)))
    return prices


@dataclass
class Tracing:
    tracer: Tracer
    store: TraceStorePort | None
    prices: dict[str, ModelPrice]
    exporters: list[TraceExporterPort] = field(default_factory=list)

    def stats(self, session: Session, per_step: bool = False) -> str:
        from .adapters.cli import format_report

        if self.store is None:
            return "(trace files are disabled)"
        return format_report(summarize(self.store.load(session.id), self.prices), per_step=per_step)

    def close(self) -> None:
        for exporter in self.exporters:
            shutdown = getattr(exporter, "shutdown", None)
            if shutdown is not None:
                shutdown()


def build_tracing(cfg: Config) -> Tracing | None:
    if not cfg.trace and not cfg.otel:
        return None
    from .adapters.observability import JsonlTraceStore

    exporters: list[TraceExporterPort] = []
    store = JsonlTraceStore(cfg.trace_dir) if cfg.trace else None
    if store is not None:
        exporters.append(store)
    if cfg.otel:
        from .adapters.observability.otel_tracer import OtelTraceExporter

        exporters.append(OtelTraceExporter(endpoint=cfg.otel_endpoint))
    attributes = {"provider": cfg.provider, "workspace": str(cfg.workspace.resolve())}
    tracer = Tracer(exporters, clock=SystemClock(), attributes=attributes)
    return Tracing(tracer, store, load_prices(cfg.settings_files), exporters)


def build_llm(cfg: Config) -> LLMPort:
    # Lazy imports: an unused provider's SDK is never loaded.
    if cfg.provider == "anthropic":
        from .adapters.llm.anthropic_llm import AnthropicLLM, AnthropicSettings

        return AnthropicLLM(
            AnthropicSettings(
                model=cfg.resolved_model,
                effort=cfg.effort,
                show_thinking=cfg.show_thinking,
                fallbacks=cfg.anthropic_fallbacks,
            )
        )
    if cfg.provider == "deepseek":
        from .adapters.llm.deepseek_llm import DEFAULT_BASE_URL, DeepSeekLLM, DeepSeekSettings

        return DeepSeekLLM(
            DeepSeekSettings(
                model=cfg.resolved_model,
                effort=cfg.effort,
                base_url=cfg.deepseek_base_url or DEFAULT_BASE_URL,
            )
        )
    raise ValueError(f"unknown provider: {cfg.provider}")


@dataclass(frozen=True)
class MemorySettings:
    """The `memory` section of settings.json (later files override earlier keys):

    {"memory": {"min_importance": 0.3, "episode_ttl_days": 30, "consolidate_every": 20,
                "privacy": [{"name": "project", "pattern": "project-x", "action": "reject"},
                            {"name": "email", "action": "off"}]}}
    """

    min_importance: float = 0.3
    episode_ttl_days: float | None = 30.0
    consolidate_every: int = 20
    privacy: tuple[PrivacyRule, ...] = DEFAULT_PRIVACY_RULES


def load_memory_settings(paths: Iterable[Path]) -> MemorySettings:
    result = MemorySettings()
    overrides: list[PrivacyRule] = []
    for path in paths:
        data = _read_settings(path)
        if data is None or "memory" not in data:
            continue
        section = data["memory"]
        if not isinstance(section, dict):
            raise ValueError(f"{path}: 'memory' must be an object")
        unknown = set(section) - {"min_importance", "episode_ttl_days", "consolidate_every", "privacy"}
        if unknown:
            raise ValueError(f"{path}: unknown memory settings {sorted(unknown)}")
        try:
            if "min_importance" in section:
                result = dataclasses.replace(result, min_importance=float(section["min_importance"]))
            if "episode_ttl_days" in section:
                ttl = section["episode_ttl_days"]
                result = dataclasses.replace(result, episode_ttl_days=None if ttl is None else float(ttl))
            if "consolidate_every" in section:
                result = dataclasses.replace(result, consolidate_every=int(section["consolidate_every"]))
            for rule in section.get("privacy", []):
                if not isinstance(rule, dict) or "name" not in rule or "action" not in rule:
                    raise ValueError("each privacy rule needs 'name' and 'action'")
                overrides.append(PrivacyRule(str(rule["name"]), str(rule.get("pattern", "")),
                                             PrivacyAction(rule["action"])))
        except (TypeError, ValueError) as e:
            raise ValueError(f"{path}: memory: {e}") from e
    return dataclasses.replace(result, privacy=effective_rules(DEFAULT_PRIVACY_RULES, overrides))


@dataclass(frozen=True)
class ContextSettings:
    """The `context` section of settings.json (later files override earlier keys):

    {"context": {"window": 128000, "compact_at": 0.75, "keep_recent": 0.15, "offload_chars": 12000}}
    """

    window: int | None = None
    compact_at: float = 0.75
    keep_recent: float = 0.15
    offload_chars: int = 12_000


_CONTEXT_KEYS = {"window": int, "compact_at": float, "keep_recent": float, "offload_chars": int}


def load_context_settings(paths: Iterable[Path]) -> ContextSettings:
    result = ContextSettings()
    for path in paths:
        data = _read_settings(path)
        if data is None or "context" not in data:
            continue
        section = data["context"]
        if not isinstance(section, dict):
            raise ValueError(f"{path}: 'context' must be an object")
        unknown = set(section) - set(_CONTEXT_KEYS)
        if unknown:
            raise ValueError(f"{path}: unknown context settings {sorted(unknown)}")
        try:
            values = {k: _CONTEXT_KEYS[k](v) for k, v in section.items()}
        except (TypeError, ValueError) as e:
            raise ValueError(f"{path}: context: {e}") from e
        result = dataclasses.replace(result, **values)
    if not 0 < result.compact_at < 1 or not 0 <= result.keep_recent < result.compact_at:
        raise ValueError("context: need 0 < compact_at < 1 and 0 <= keep_recent < compact_at")
    if result.window is not None and result.window <= 0:
        raise ValueError("context: window must be positive")
    return result


def context_window(cfg: Config, settings: ContextSettings) -> int:
    """CLI flag / env > settings.json > provider default."""
    return cfg.context_window or settings.window or DEFAULT_CONTEXT_WINDOWS[cfg.provider]


@dataclass(frozen=True)
class AgentSettings:
    """The `agents` section of settings.json (later files override earlier keys; a role
    set to null is removed):

    {"agents": {"max_depth": 1, "max_concurrent": 4, "max_steps": 30,
                "roles": {"tester": {"description": "runs the test suite and reports failures",
                                     "prompt": "Role: tester. ...", "tools": ["read_file", "grep", "shell"],
                                     "max_steps": 15},
                          "worker": null}}}

    A role takes `description` and `prompt` (required for a new role), and optionally
    `tools` (names), `effects` (read_only / writes / network / destructive) and `max_steps`.
    """

    limits: DelegationLimits = field(default_factory=DelegationLimits)
    roles: dict[str, AgentRole] = field(default_factory=lambda: dict(DEFAULT_ROLES))


_AGENT_KEYS = {"max_depth", "max_concurrent", "max_steps", "roles"}
_ROLE_KEYS = {"description", "prompt", "tools", "effects", "max_steps"}


def _parse_role(name: str, spec: Any, base: AgentRole | None) -> AgentRole:
    if not isinstance(spec, dict):
        raise ValueError(f"role {name!r} must be an object or null")
    unknown = set(spec) - _ROLE_KEYS
    if unknown:
        raise ValueError(f"role {name!r}: unknown keys {sorted(unknown)}")
    if base is None and not ("description" in spec and "prompt" in spec):
        raise ValueError(f"role {name!r}: a new role needs 'description' and 'prompt'")
    values: dict[str, Any] = {}
    for key in ("description", "prompt"):
        if key in spec:
            if not isinstance(spec[key], str) or not spec[key].strip():
                raise ValueError(f"role {name!r}: {key} must be a non-empty string")
            values[key] = spec[key]
    if "tools" in spec:
        tools = spec["tools"]
        if tools is not None and (not isinstance(tools, list) or not all(isinstance(t, str) for t in tools)):
            raise ValueError(f"role {name!r}: tools must be a list of tool names or null")
        values["tools"] = None if tools is None else frozenset(tools)
    if "effects" in spec:
        effects = spec["effects"]
        if effects is not None and not isinstance(effects, list):
            raise ValueError(f"role {name!r}: effects must be a list or null")
        values["effects"] = None if effects is None else frozenset(Effect(e) for e in effects)
    if "max_steps" in spec:
        values["max_steps"] = int(spec["max_steps"])
        if values["max_steps"] < 1:
            raise ValueError(f"role {name!r}: max_steps must be at least 1")
    if base is None:
        return AgentRole(name=name, **values)
    return dataclasses.replace(base, **values)


def load_agent_settings(paths: Iterable[Path]) -> AgentSettings:
    limits: dict[str, int] = {}
    roles = dict(DEFAULT_ROLES)
    for path in paths:
        data = _read_settings(path)
        if data is None or "agents" not in data:
            continue
        section = data["agents"]
        if not isinstance(section, dict):
            raise ValueError(f"{path}: 'agents' must be an object")
        unknown = set(section) - _AGENT_KEYS
        if unknown:
            raise ValueError(f"{path}: unknown agents settings {sorted(unknown)}")
        try:
            for key in ("max_depth", "max_concurrent", "max_steps"):
                if key in section:
                    limits[key] = int(section[key])
            for name, spec in (section.get("roles") or {}).items():
                if spec is None:
                    roles.pop(name, None)
                else:
                    roles[name] = _parse_role(name, spec, roles.get(name))
        except (TypeError, ValueError) as e:
            raise ValueError(f"{path}: agents: {e}") from e
    try:
        return AgentSettings(DelegationLimits(**limits), roles)
    except ValueError as e:
        raise ValueError(f"agents: {e}") from e


def build_spawn_tool(
    llm: LLMPort,
    tools: Iterable[ToolPort],
    settings: AgentSettings,
    *,
    policy: PermissionPolicy,
    approval: Any,
    events: Any,
    budget: Budget,
    retry: RetryPolicy,
    clock: ClockPort,
    system_suffix: str = "",
    hooks: Iterable[Hook] = (),
    compactor: Compactor | None = None,
    context_window: int | None = None,
    simulate_window: bool = False,
    sleep: Any = asyncio.sleep,
) -> ToolPort | None:
    """The main agent's spawn_agent tool over its other `tools` (shared by the CLI, the
    server and the evals). None when no role is left or `max_depth` is 0."""
    from .adapters.tools import SpawnAgentTool

    if not settings.roles or settings.limits.max_depth < 1:
        return None
    runner = SubagentRunner(
        llm, list(tools), policy=policy, approval=approval, events=events, budget=budget, roles=settings.roles,
        limits=settings.limits, system_suffix=system_suffix, hooks=list(hooks), reminders=[BudgetReminder()],
        compactor=compactor, context_window=context_window, simulate_window=simulate_window, retry=retry,
        clock=clock, sleep=sleep, make_tool=SpawnAgentTool,
    )
    return SpawnAgentTool(runner)


def build_embedder(cfg: Config) -> EmbeddingPort | None:
    if cfg.embedding == "none":
        return None
    if cfg.embedding == "api":
        from .adapters.embedding import OpenAICompatibleEmbedding, OpenAIEmbeddingSettings
        from .adapters.embedding.openai_compat import DEFAULT_BASE_URL, DEFAULT_MODEL

        key = os.environ.get("TRACECODE_EMBEDDING_API_KEY")
        if not key:
            raise ValueError("--embedding api needs TRACECODE_EMBEDDING_API_KEY (in the environment or .env)")
        return OpenAICompatibleEmbedding(OpenAIEmbeddingSettings(
            api_key=key,
            model=cfg.embedding_model or DEFAULT_MODEL,
            base_url=cfg.embedding_base_url or DEFAULT_BASE_URL,
        ))
    if cfg.embedding == "local":
        from .adapters.embedding.local import DEFAULT_LOCAL_MODEL, FastEmbedEmbedding

        try:
            return FastEmbedEmbedding(cfg.embedding_model or DEFAULT_LOCAL_MODEL, cache_dir=cfg.home / "models")
        except RuntimeError as e:
            raise ValueError(str(e)) from e
    raise ValueError(f"unknown embedding backend: {cfg.embedding}")


def build_memory(cfg: Config, clock: ClockPort | None = None) -> MemoryService | None:
    if not cfg.memory:
        return None
    from .adapters.memory import SqliteMemoryStore

    settings = load_memory_settings(cfg.settings_files)
    embedder = build_embedder(cfg)
    store = SqliteMemoryStore(cfg.memory_db, embedding_model=embedder.name if embedder else None)
    return MemoryService(
        store,
        user_id=cfg.user_id,
        workspace_id=cfg.workspace_id,
        clock=clock or SystemClock(),
        embedder=embedder,
        config=MemoryConfig(inject=cfg.memory_inject, episode_ttl_days=settings.episode_ttl_days),
        privacy=settings.privacy,
    )


def build_curator(
    cfg: Config, memory: MemoryService | None, tracing: Tracing | None = None, llm: LLMPort | None = None
) -> MemoryCurator | None:
    """Automatic extraction / consolidation, on a cheap model at low effort."""
    if memory is None or not cfg.memory_extract:
        return None
    settings = load_memory_settings(cfg.settings_files)
    if llm is None:
        model = cfg.memory_model or DEFAULT_MEMORY_MODELS[cfg.provider]
        llm = build_llm(dataclasses.replace(cfg, model=model, effort="low", show_thinking=False))
    return MemoryCurator(
        memory,
        llm,
        config=CuratorConfig(min_importance=settings.min_importance, consolidate_every=settings.consolidate_every),
        tracer=tracing.tracer if tracing else None,
    )


def close_memory(memory: MemoryService | None) -> None:
    close = getattr(memory.store, "close", None) if memory is not None else None
    if close is not None:
        close()


def build_store(cfg: Config) -> SessionRepositoryPort | None:
    if not cfg.save_sessions:
        return None
    from .adapters.persistence import JsonlSessionRepository, session_dir_for

    return JsonlSessionRepository(session_dir_for(cfg.home, cfg.workspace), workspace=cfg.workspace)


def build_agent(
    cfg: Config,
    llm: LLMPort | None = None,
    store: SessionRepositoryPort | None = None,
    tracing: Tracing | None = None,
    memory: MemoryService | None = None,
    curator: MemoryCurator | None = None,
    *,
    sink: EventSinkPort | None = None,
    approval: ApprovalPort | None = None,
    system_suffix: str = "",
) -> AgentLoop:
    """The CLI's agent. `sink` / `approval` replace the console ones (the stdio UI);
    `system_suffix` is appended to the system prompt (config-dependent only)."""
    from .adapters.cli import ConsoleApproval, ConsoleEventSink
    from .adapters.observability import PermissionAuditLog
    from .adapters.tools import Workspace, WorkspaceOutputStore, default_tools, memory_tools

    settings = load_context_settings(cfg.settings_files)
    workspace = Workspace(cfg.workspace)
    tools = default_tools(workspace, planning=cfg.planning, offload=cfg.offload)
    rules = load_permission_rules(cfg.settings_files)
    providers: list[MemoryContextProvider] = []
    if memory is not None:
        tools += memory_tools(memory)
        rules = MEMORY_ALLOW_RULES + rules
        providers.append(MemoryContextProvider(memory))
    system_prompt = DEFAULT_SYSTEM_PROMPT + system_suffix
    if cfg.planning:
        system_prompt += PLANNING_NOTE
    if cfg.compact:
        system_prompt += COMPACTION_NOTE
    if memory is not None:
        system_prompt += memory_system_note(automatic=curator is not None)
    # Hook order: offloading first, so the audit log and the rest see what the model sees.
    hooks: list[Hook] = []
    if cfg.offload:
        hooks.append(ToolOutputOffloader(WorkspaceOutputStore(workspace.root),
                                         OffloadConfig(threshold_chars=settings.offload_chars)))
    if cfg.audit:
        hooks.append(PermissionAuditLog(cfg.audit_file))
    subagent_hooks = list(hooks)  # sub-agents: offloading and audit, never the memory curator
    if curator is not None:
        hooks.append(curator)
    reminders: list[ReminderPort] = [BudgetReminder()]
    if cfg.planning:
        reminders.append(PlanReminder())
    llm = llm or build_llm(cfg)
    compactor = Compactor(llm, CompactionConfig(threshold=settings.compact_at, keep_recent=settings.keep_recent)) \
        if cfg.compact else None
    console = sink or ConsoleEventSink()
    clock = tracing.tracer.clock if tracing else SystemClock()
    events = FanoutSink(console, tracing.tracer) if tracing else console
    if memory is not None:
        memory.notify = lambda message: events.publish(Notice(message))
    if curator is not None:
        curator.notify = lambda message: events.publish(Notice(message))
    policy = PermissionPolicy(rules=rules)
    approval = approval or ConsoleApproval()
    budget = Budget(max_steps=cfg.max_steps)
    retry = RetryPolicy(max_retries=cfg.max_retries)
    window = context_window(cfg, settings)
    if cfg.agents:
        spawn = build_spawn_tool(
            llm, tools, load_agent_settings(cfg.settings_files), policy=policy, approval=approval, events=events,
            budget=budget, retry=retry, clock=clock, system_suffix=COMPACTION_NOTE if cfg.compact else "",
            hooks=subagent_hooks, compactor=compactor, context_window=window,
        )
        if spawn is not None:
            tools.append(spawn)
            system_prompt += DELEGATION_NOTE
    registry = ToolRegistry(tools)
    return AgentLoop(
        llm,
        registry,
        context=ContextBuilder(registry, system_prompt),
        policy=policy,
        approval=approval,
        events=events,
        budget=budget,
        retry=retry,
        store=store,
        clock=clock,
        context_providers=providers,
        hooks=hooks,
        reminders=reminders,
        compactor=compactor,
        context_window=window,
    )


def resume_session(cfg: Config, store: SessionRepositoryPort | None) -> Session:
    if cfg.resume is None:
        return Session()
    if store is None:
        raise SessionNotFoundError("cannot resume with session saving disabled")
    if cfg.resume == LATEST:
        recent = store.list_sessions(limit=1)
        if not recent:
            raise SessionNotFoundError("no saved sessions for this workspace")
        return store.load(recent[0].id)
    return store.load(cfg.resume)


async def _one_shot(agent: AgentLoop, session: Session, prompt: str) -> bool:
    from .adapters.cli import run_once

    try:
        return await run_once(agent, session, prompt)
    finally:
        await agent.drain()  # finish the background memory update before the process exits


def _serve_stdio(cfg: Config) -> int:
    """`--stdio`: the agent behind the local TUI. stdout carries only protocol lines,
    so file descriptor 1 is pointed at stderr first: a stray print (or a C library)
    can never corrupt the stream. Ctrl+C belongs to the UI (it sends `cancel`)."""
    import signal

    from .adapters.stdio import LineWriter, StdioApproval, StdioEventSink, StdioOptions, StdioServer, read_lines

    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    with contextlib.suppress(ValueError, OSError):  # not the main thread / no SIGINT
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    out = LineWriter(protocol)
    tracing: Tracing | None = None
    memory: MemoryService | None = None

    async def serve() -> None:
        approval = StdioApproval(out)
        curator = build_curator(cfg, memory, tracing)
        store = build_store(cfg)
        agent = build_agent(cfg, store=store, tracing=tracing, memory=memory, curator=curator,
                            sink=StdioEventSink(out), approval=approval,
                            system_suffix=workspace_note(str(cfg.workspace.resolve()), "host"))
        session = resume_session(cfg, store)
        spawn = agent.registry.get("spawn_agent")
        info = {
            "workspace": str(cfg.workspace.resolve()), "shell": "host", "provider": cfg.provider,
            "model": cfg.resolved_model, "context_window": agent.context_window,
            "compact_at": agent.compactor.config.threshold if agent.compactor else None,
            "memory": memory is not None, "saving": store is not None,
            "agents": sorted(spawn.runner.roles) if spawn is not None else [],  # type: ignore[attr-defined]
        }
        server = StdioServer(agent, session, out, approval, StdioOptions(info, tracing.stats if tracing else None),
                             store=store, memory=memory, curator=curator)
        if memory is not None:
            with contextlib.suppress(Exception):  # never block startup on maintenance
                swept = await memory.sweep_sensitive()
                if swept.purged:
                    out.event("notice", {"message": f"privacy rules: purged {swept.purged} memory rows, "
                                                    f"re-stored {swept.rewritten} redacted"})
        await server.serve(read_lines(sys.stdin.buffer))

    try:
        tracing = build_tracing(cfg)
        memory = build_memory(cfg)
        asyncio.run(serve())
    except (LLMError, ValueError, SessionNotFoundError) as e:
        out.send({"type": "fatal", "error": {"type": type(e).__name__, "message": str(e)}})
        print(f"[config error] {e}", file=sys.stderr)
        return 2
    finally:
        if tracing is not None:
            tracing.close()
        close_memory(memory)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    from .adapters.cli import run_repl

    cfg, prompt = load_config(argv)
    if cfg.stdio:
        return _serve_stdio(cfg)
    tracing: Tracing | None = None
    memory: MemoryService | None = None
    curator: MemoryCurator | None = None
    try:
        store = build_store(cfg)
        tracing = build_tracing(cfg)
        memory = build_memory(cfg)
        curator = build_curator(cfg, memory, tracing)
        agent = build_agent(cfg, store=store, tracing=tracing, memory=memory, curator=curator)
        session = resume_session(cfg, store)
    except (LLMError, ValueError, SessionNotFoundError) as e:
        print(f"[config error] {e}", file=sys.stderr)
        if tracing is not None:
            tracing.close()
        close_memory(memory)
        return 2

    banner = f"TraceCode - {cfg.provider}:{cfg.resolved_model} - workspace {cfg.workspace.resolve()}"
    window = agent.context_window or 0
    banner += f" - context {window // 1000}k" + (
        f", compaction at {agent.compactor.config.threshold:.0%}" if agent.compactor else ", compaction off")
    spawn = agent.registry.get("spawn_agent")
    if spawn is not None:
        runner = spawn.runner  # type: ignore[attr-defined]
        banner += (f" - sub-agents on ({', '.join(sorted(runner.roles))}; up to {runner.limits.max_concurrent} "
                   "in parallel)")
    if memory is not None:
        recall = memory.embedder.name if memory.embedder else "keyword-only"
        auto = f", auto-update via {curator.llm.model}" if curator is not None else ""
        banner += f" - memory on ({recall}{auto})"
        try:  # privacy rules may have changed since the last run
            swept = asyncio.run(memory.sweep_sensitive())
        except Exception as e:  # never block startup on maintenance
            print(f"(memory privacy sweep skipped: {type(e).__name__}: {e})", file=sys.stderr)
        else:
            if swept.purged:
                print(f"(privacy rules: purged {swept.purged} memory rows, re-stored {swept.rewritten} redacted)")
    try:
        if prompt:
            ok = asyncio.run(_one_shot(agent, session, prompt))
            return 0 if ok else 1
        asyncio.run(run_repl(agent, banner, session, store, tracing.stats if tracing else None, memory, curator))
    except KeyboardInterrupt:
        print("\n(interrupted)")
        return 130
    finally:
        if tracing is not None:
            tracing.close()
        close_memory(memory)
    return 0
