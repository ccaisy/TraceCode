"""Composition root of the HTTP service (phase 5), the server-side counterpart of
`bootstrap.py`: it reads the environment, builds the shared adapters once and an
`AgentLoop` per turn, and hands everything to the FastAPI app.

    uv run python -m tracecode.server [--host 0.0.0.0 --port 8000]
    uv run python -m tracecode.server --workspace ~/proj    # local single-user mode

Local single-user mode (--workspace / TRACECODE_WORKSPACE): every turn works in that
directory (the user's own project) instead of a per-owner directory under the data
dir, and the shell runs on this machine by default. It needs exactly one user among
the API keys: sharing one directory between users would undo owner isolation.

Shared per process: the model client, the memory store, the session store, the
lock and rate limiter (Redis if TRACECODE_REDIS_URL is set), the approval broker.
Per owner (tenant, user): a workspace directory, a session directory, a memory
service, trace and audit files. Per session: the permission policy (so "allow
always" outlives the turn; in process memory, lost on restart). Per turn: the
loop, its tracer and its event stream.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
from collections.abc import Callable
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
    CompactionConfig,
    Compactor,
    ContextBuilder,
    ConversationService,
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
    RateLimiterPort,
    ReminderPort,
    SessionLockPort,
    SystemClock,
    ToolOutputOffloader,
    ToolRegistry,
    TraceExporterPort,
    Tracer,
    memory_system_note,
    workspace_note,
)
from .bootstrap import (
    DEFAULT_MODELS,
    MEMORY_ALLOW_RULES,
    Config,
    build_curator,
    build_embedder,
    build_llm,
    build_spawn_tool,
    context_window,
    load_agent_settings,
    load_context_settings,
    load_dotenv,
    load_memory_settings,
    load_permission_rules,
)
from .domain import Budget, PermissionPolicy, Principal, RetryPolicy

PROVIDERS = (*sorted(DEFAULT_MODELS), "loadtest")
SHELL_MODES = ("auto", "none", "docker", "host")  # auto: host in local mode, none otherwise


@dataclass(frozen=True)
class ServerConfig:
    data: Path = Path.home() / ".tracecode" / "server"
    provider: str = "deepseek"
    model: str | None = None
    effort: str = "high"
    max_steps: int = 50
    max_retries: int = 3
    api_keys: str = ""  # "key=tenant:user,..." (development)
    api_keys_file: Path | None = None  # {"keys": [{"sha256", "tenant", "user"}]}
    redis_url: str | None = None  # None = in-process locks and rate limits (one replica only)
    lock_ttl_ms: int = 30_000
    rate_capacity: float = 10.0  # burst of turns per user
    rate_per_minute: float = 30.0  # sustained turns per user
    approval_timeout_s: float = 300.0
    # Batch stream frames for this long (EventStream): +19% peak throughput for at most
    # this much extra latency per chunk (docs/reports/load.md). 0 = no wait.
    sse_coalesce_ms: float = 50.0
    # auto | none | docker | host. auto = host in local mode (your machine, your project;
    # every command still needs approval), none for a multi-user server: a host shell
    # would let any user run commands with the server's rights, across tenants.
    shell: str = "auto"
    local_workspace: Path | None = None  # local single-user mode: the one workspace
    sandbox_image: str = "python:3.12-slim"
    sandbox_host_dir: Path | None = None  # the data dir as the Docker host sees it
    memory: bool = True
    memory_extract: bool = False  # in-process background extraction per owner
    embedding: str = "none"
    trace: bool = True
    audit: bool = True
    compact: bool = True
    planning: bool = True
    offload: bool = True
    agents: bool = True  # spawn_agent / sub-agents (phase 6)
    # loadtest provider
    loadtest_ttft_s: float = 0.3
    loadtest_tokens_per_s: float = 50.0
    loadtest_reply_tokens: int = 60

    @property
    def local(self) -> bool:
        return self.local_workspace is not None

    @property
    def shell_mode(self) -> str:
        if self.shell == "auto":
            return "host" if self.local else "none"
        return self.shell

    @property
    def settings_files(self) -> tuple[Path, ...]:
        if self.local_workspace is not None:  # like the CLI: the project's own settings apply too
            return (self.data / "settings.json", self.local_workspace / ".tracecode" / "settings.json")
        return (self.data / "settings.json",)

    def workspace(self, owner: Principal) -> Path:
        if self.local_workspace is not None:
            return self.local_workspace
        return self.data / "workspaces" / owner.tenant_id / owner.user_id

    def cli_config(self) -> Config:
        """The single-user Config the shared builders take (provider, model, memory...)."""
        return Config(
            provider=self.provider if self.provider in DEFAULT_MODELS else "deepseek",
            model=self.model, effort=self.effort, max_steps=self.max_steps, max_retries=self.max_retries,
            workspace=self.data, home=self.data, memory=self.memory, memory_extract=self.memory_extract,
            embedding=self.embedding, compact=self.compact, planning=self.planning, offload=self.offload,
        )


def _flag(env: Any, name: str, default: bool) -> bool:
    value = env.get(name)
    return default if value is None else value.lower() not in ("off", "0", "false", "no")


def load_server_config(argv: list[str] | None = None) -> tuple[ServerConfig, str, int]:
    load_dotenv()
    env = os.environ
    p = argparse.ArgumentParser(prog="tracecode-server", description="TraceCode HTTP service")
    p.add_argument("--host", default=env.get("TRACECODE_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env.get("TRACECODE_PORT", "8000")))
    p.add_argument("--provider", choices=PROVIDERS, default=env.get("TRACECODE_PROVIDER", "deepseek"))
    p.add_argument("--shell", choices=SHELL_MODES, default=env.get("TRACECODE_SHELL", "auto"),
                   help="auto (default): host in local mode, none otherwise")
    p.add_argument("--workspace", type=Path, default=Path(env["TRACECODE_WORKSPACE"]) if env.get("TRACECODE_WORKSPACE")
                   else None, help="local single-user mode: work in this directory (env TRACECODE_WORKSPACE)")
    a = p.parse_args(argv)
    data = Path(env.get("TRACECODE_DATA") or Path.home() / ".tracecode" / "server")
    cfg = ServerConfig(
        data=data,
        provider=a.provider,
        model=env.get("TRACECODE_MODEL"),
        effort=env.get("TRACECODE_EFFORT", "high"),
        max_steps=int(env.get("TRACECODE_MAX_STEPS", "50")),
        max_retries=int(env.get("TRACECODE_MAX_RETRIES", "3")),
        api_keys=env.get("TRACECODE_API_KEYS", ""),
        api_keys_file=Path(env["TRACECODE_API_KEYS_FILE"]) if env.get("TRACECODE_API_KEYS_FILE") else None,
        redis_url=env.get("TRACECODE_REDIS_URL") or None,
        lock_ttl_ms=int(env.get("TRACECODE_LOCK_TTL_MS", "30000")),
        rate_capacity=float(env.get("TRACECODE_RATE_BURST", "10")),
        rate_per_minute=float(env.get("TRACECODE_RATE_PER_MIN", "30")),
        approval_timeout_s=float(env.get("TRACECODE_APPROVAL_TIMEOUT", "300")),
        sse_coalesce_ms=float(env.get("TRACECODE_SSE_COALESCE_MS", "50")),
        shell=a.shell,
        local_workspace=a.workspace.expanduser().resolve() if a.workspace else None,
        sandbox_image=env.get("TRACECODE_SANDBOX_IMAGE", "python:3.12-slim"),
        sandbox_host_dir=Path(env["TRACECODE_SANDBOX_HOST_DIR"]) if env.get("TRACECODE_SANDBOX_HOST_DIR") else None,
        memory=_flag(env, "TRACECODE_MEMORY", True),
        memory_extract=_flag(env, "TRACECODE_MEMORY_EXTRACT", False),
        embedding=env.get("TRACECODE_EMBEDDING", "none"),
        trace=_flag(env, "TRACECODE_TRACE", True),
        audit=_flag(env, "TRACECODE_AUDIT", True),
        compact=_flag(env, "TRACECODE_COMPACT", True),
        planning=_flag(env, "TRACECODE_PLANNING", True),
        offload=_flag(env, "TRACECODE_OFFLOAD", True),
        agents=_flag(env, "TRACECODE_AGENTS", True),
        loadtest_ttft_s=float(env.get("TRACECODE_LOADTEST_TTFT", "0.3")),
        loadtest_tokens_per_s=float(env.get("TRACECODE_LOADTEST_TPS", "50")),
        loadtest_reply_tokens=int(env.get("TRACECODE_LOADTEST_TOKENS", "60")),
    )
    return cfg, a.host, a.port


@dataclass
class Server:
    """Everything shared across requests, plus the per-turn agent factory."""

    cfg: ServerConfig
    llm: LLMPort
    sessions: Any  # OwnerScopedSessionStore
    locks: SessionLockPort
    limiter: RateLimiterPort | None
    memory_store: Any | None = None
    embedder: Any | None = None
    redis: Any | None = None
    _memories: dict[Principal, MemoryService] = field(default_factory=dict)
    _curators: dict[Principal, MemoryCurator] = field(default_factory=dict)
    _policies: dict[tuple[Principal, str], PermissionPolicy] = field(default_factory=dict)
    _trace_exporters: dict[Principal, list[TraceExporterPort]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        cfg = self.cfg
        self.rules = load_permission_rules(cfg.settings_files)
        self.context_settings = load_context_settings(cfg.settings_files)
        self.memory_settings = load_memory_settings(cfg.settings_files)
        self.agent_settings = load_agent_settings(cfg.settings_files)
        self.window = context_window(cfg.cli_config(), self.context_settings)
        self.compactor = Compactor(self.llm, CompactionConfig(
            threshold=self.context_settings.compact_at, keep_recent=self.context_settings.keep_recent,
        )) if cfg.compact else None

    # ----------------------------------------------------------- per owner

    def memory(self, owner: Principal) -> MemoryService | None:
        if self.memory_store is None:
            return None
        service = self._memories.get(owner)
        if service is None:
            service = MemoryService(
                self.memory_store, user_id=owner.key, workspace_id=f"{owner.tenant_id}.{owner.user_id}",
                clock=SystemClock(), embedder=self.embedder,
                config=MemoryConfig(episode_ttl_days=self.memory_settings.episode_ttl_days),
                privacy=self.memory_settings.privacy,
            )
            self._memories[owner] = service
        return service

    def curator(self, owner: Principal) -> MemoryCurator | None:
        memory = self.memory(owner)
        if memory is None or not self.cfg.memory_extract:
            return None
        curator = self._curators.get(owner)
        if curator is None:
            curator = build_curator(self.cfg.cli_config(), memory, None, llm=self._curator_llm())
            self._curators[owner] = curator
        return curator

    def _curator_llm(self) -> LLMPort:
        if self.cfg.provider == "loadtest":
            return self.llm
        from .bootstrap import DEFAULT_MEMORY_MODELS

        base = self.cfg.cli_config()
        return build_llm(dataclasses.replace(base, model=DEFAULT_MEMORY_MODELS[base.provider], effort="low"))

    def exporters(self, owner: Principal) -> list[TraceExporterPort]:
        if not self.cfg.trace:
            return []
        found = self._trace_exporters.get(owner)
        if found is None:
            from .adapters.observability import JsonlTraceStore

            found = [JsonlTraceStore(self.cfg.data / "traces" / owner.tenant_id / owner.user_id)]
            self._trace_exporters[owner] = found
        return found

    def policy(self, owner: Principal, session_id: str, memory_on: bool) -> PermissionPolicy:
        key = (owner, session_id)
        policy = self._policies.get(key)
        if policy is None:
            rules = (MEMORY_ALLOW_RULES + self.rules) if memory_on else self.rules
            policy = PermissionPolicy(rules=rules)
            self._policies[key] = policy
        return policy

    # ------------------------------------------------------------ per turn

    def build_agent(
        self, owner: Principal, session_id: str, events: EventSinkPort, approval: ApprovalPort,
    ) -> AgentLoop:
        from .adapters.observability import PermissionAuditLog
        from .adapters.tools import SandboxSettings, Workspace, WorkspaceOutputStore, default_tools, memory_tools

        cfg = self.cfg
        root = cfg.workspace(owner)
        root.mkdir(parents=True, exist_ok=True)
        workspace = Workspace(root)
        sandbox = SandboxSettings(
            image=cfg.sandbox_image,
            host_root=(cfg.data.resolve(), cfg.sandbox_host_dir) if cfg.sandbox_host_dir else None,
        )
        tools = default_tools(workspace, planning=cfg.planning, offload=cfg.offload, shell=cfg.shell_mode,
                              sandbox=sandbox)
        memory = self.memory(owner)
        curator = self.curator(owner)
        providers: list[MemoryContextProvider] = []
        if memory is not None:
            tools += memory_tools(memory)
            providers.append(MemoryContextProvider(memory))
        note = workspace_note(str(root) if cfg.local else None, cfg.shell_mode)
        system = DEFAULT_SYSTEM_PROMPT + note
        if cfg.planning:
            system += PLANNING_NOTE
        if cfg.compact:
            system += COMPACTION_NOTE
        if memory is not None:
            system += memory_system_note(automatic=curator is not None)
        hooks: list[Hook] = []
        if cfg.offload:
            hooks.append(ToolOutputOffloader(WorkspaceOutputStore(root),
                                             OffloadConfig(threshold_chars=self.context_settings.offload_chars)))
        if cfg.audit:
            hooks.append(PermissionAuditLog(cfg.data / "audit" / owner.tenant_id / f"{owner.user_id}.jsonl"))
        subagent_hooks = list(hooks)
        if curator is not None:
            hooks.append(curator)
        reminders: list[ReminderPort] = [BudgetReminder()]
        if cfg.planning:
            reminders.append(PlanReminder())
        clock = SystemClock()
        exporters = self.exporters(owner)
        if exporters:
            tracer = Tracer(exporters, clock=clock, attributes={
                "provider": self.llm.name, "tenant": owner.tenant_id, "user": owner.user_id,
            })
            events = FanoutSink(events, tracer)
        policy = self.policy(owner, session_id, memory is not None)
        budget = Budget(max_steps=cfg.max_steps)
        retry = RetryPolicy(max_retries=cfg.max_retries)
        if cfg.agents:
            spawn = build_spawn_tool(
                self.llm, tools, self.agent_settings, policy=policy, approval=approval, events=events,
                budget=budget, retry=retry, clock=clock,
                system_suffix=note + (COMPACTION_NOTE if cfg.compact else ""), hooks=subagent_hooks,
                compactor=self.compactor, context_window=self.window,
            )
            if spawn is not None:
                tools.append(spawn)
                system += DELEGATION_NOTE
        registry = ToolRegistry(tools)
        return AgentLoop(
            self.llm, registry,
            context=ContextBuilder(registry, system),
            policy=policy,
            approval=approval,
            events=events,
            budget=budget,
            retry=retry,
            store=self.sessions.for_owner(owner),
            clock=clock,
            context_providers=providers,
            hooks=hooks,
            reminders=reminders,
            compactor=self.compactor,
            context_window=self.window,
        )

    def info(self, owner: Principal) -> dict[str, Any]:
        """What `GET /info` tells a client: where its turns work and whether they can run commands.
        The workspace path is shown only in local mode (otherwise it is a server-internal path)."""
        cfg = self.cfg
        return {
            "mode": "local" if cfg.local else "multi-user",
            "workspace": str(cfg.workspace(owner)) if cfg.local else None,
            "shell": cfg.shell_mode,
            "provider": self.llm.name,
            "model": self.llm.model,
            "user": owner.user_id,
            "tenant": owner.tenant_id,
        }

    async def shutdown(self) -> None:
        for curator in self._curators.values():
            await curator.drain()
        close = getattr(self.memory_store, "close", None)
        if close is not None:
            close()
        if self.redis is not None:
            await self.redis.aclose()


def build_server_llm(cfg: ServerConfig) -> LLMPort:
    if cfg.provider == "loadtest":
        from .adapters.llm.fake_llm import LoadTestLLM

        return LoadTestLLM(cfg.loadtest_ttft_s, cfg.loadtest_tokens_per_s, cfg.loadtest_reply_tokens)
    return build_llm(cfg.cli_config())


def build_server(cfg: ServerConfig, llm: LLMPort | None = None) -> Server:
    from .adapters.coordination import LocalRateLimiter, LocalSessionLock, RedisRateLimiter, RedisSessionLock
    from .adapters.persistence import OwnerScopedSessionStore

    cfg.data.mkdir(parents=True, exist_ok=True)
    rate = cfg.rate_per_minute / 60.0
    redis = None
    if cfg.redis_url:
        from redis.asyncio import Redis

        redis = Redis.from_url(cfg.redis_url)
        locks: SessionLockPort = RedisSessionLock(redis, ttl_ms=cfg.lock_ttl_ms)
        limiter: RateLimiterPort | None = RedisRateLimiter(redis, cfg.rate_capacity, rate) if rate > 0 else None
    else:
        locks = LocalSessionLock()
        limiter = LocalRateLimiter(cfg.rate_capacity, rate) if rate > 0 else None
    memory_store = embedder = None
    if cfg.memory:
        from .adapters.memory import SqliteMemoryStore

        embedder = build_embedder(cfg.cli_config())
        memory_store = SqliteMemoryStore(cfg.data / "memory.db",
                                         embedding_model=embedder.name if embedder else None)
    return Server(cfg, llm or build_server_llm(cfg), OwnerScopedSessionStore(cfg.data / "sessions"), locks,
                  limiter, memory_store, embedder, redis)


def build_auth(cfg: ServerConfig) -> Any:
    from .adapters.http import ApiKeyAuth

    auth = ApiKeyAuth({})
    if cfg.api_keys_file is not None:
        auth = auth.merged(ApiKeyAuth.from_file(cfg.api_keys_file))
    if cfg.api_keys:
        auth = auth.merged(ApiKeyAuth.parse_spec(cfg.api_keys))
    if not len(auth):
        raise ValueError("no API keys: set TRACECODE_API_KEYS (key=tenant:user,...) or TRACECODE_API_KEYS_FILE")
    if cfg.local:
        users = auth.principals()
        if len(users) != 1:
            names = ", ".join(sorted(p.key for p in users))
            raise ValueError(f"local mode (--workspace) serves one user, but the API keys map to {len(users)}: "
                             f"{names}; use keys of a single tenant:user, or drop --workspace")
        if not cfg.local_workspace.is_dir():
            raise ValueError(f"workspace is not a directory: {cfg.local_workspace}")
    return auth


def create_server_app(cfg: ServerConfig, llm: LLMPort | None = None) -> Any:
    from .adapters.http import ApprovalBroker, HttpDeps, create_app

    auth = build_auth(cfg)
    server = build_server(cfg, llm)
    service = ConversationService(server.sessions, server.build_agent, locks=server.locks, limiter=server.limiter)
    app = create_app(HttpDeps(
        service, auth, ApprovalBroker(), memories=server.memory, info=server.info,
        approval_timeout_s=cfg.approval_timeout_s, sse_coalesce_s=cfg.sse_coalesce_ms / 1000,
        on_shutdown=server.shutdown,
    ))
    app.state.server = server
    return app


def main(argv: list[str] | None = None, run: Callable[..., Any] | None = None) -> int:
    import uvicorn

    cfg, host, port = load_server_config(argv)
    try:
        app = create_server_app(cfg)
    except (ValueError, LLMError) as e:
        print(f"[config error] {e}")
        return 2
    where = f"local workspace {cfg.local_workspace}" if cfg.local else "per-user workspaces"
    print(f"TraceCode server - {cfg.provider} - {where} - data {cfg.data} - shell {cfg.shell_mode} - "
          f"{'redis' if cfg.redis_url else 'in-process'} locks - http://{host}:{port}")
    (run or uvicorn.run)(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
