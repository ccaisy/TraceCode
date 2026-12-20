# TraceCode 结构框图（现状）

> 本图覆盖**阶段 0–6 完成后的实际代码**（CLI 单体 → 观测 → 评测 → 记忆 → 上下文管理 → 服务化 → 多 Agent）。
> 模块级细节见 [modules.md](modules.md)，设计理由与 ADR 见 [design.md](design.md)。
> 手工验证步骤见 [testing-guide.md](testing-guide.md)，按阶段的技术总结见 [technical-report.md](technical-report.md)。
>
> 旧版本文只画到 M1 骨架（2 个工具、1 个 CLI 入口）。现在适配层有 9 个子包、运行入口有 5 个，
> 所以改成"仓库 → 分层 → 模块 → 端口 → 一次回合 → 子 agent → 组装根 → 部署"几张图。

## 0. 一页总览

```text
                ┌────────────── 入口（进程） ───────────────┐
                │ tracecode (CLI)   tracecode-server (HTTP) │   tracecode-client / tracecode-web 只说 HTTP+SSE
                └──────┬───────────────────┬────────────────┘
                       │ bootstrap.py      │ server.py          ← 组装根：唯一 new 具体类的地方
                       ▼                   ▼
   ┌─────────────────────────────────────────────────────────────────────────────┐
   │ ③ adapters/  cli · http │ llm · tools · persistence · memory · embedding ·  │
   │                         │ observability · coordination                       │
   ├─────────────────────────┼───────────────────────────────────────────────────┤
   │ ② application/  AgentLoop.run_turn ◄─ ConversationService（服务化外壳）     │
   │                 Compactor · HookPipeline · Reminders · Tracer               │
   │                 MemoryService · MemoryCurator · SubagentRunner · ports.py   │
   ├─────────────────────────────────────────────────────────────────────────────┤
   │ ① domain/  Message/Block · Session/Checkpoint · ToolSpec · PermissionPolicy │
   │            Budget · Event · MemoryItem · PlanState · Principal · AgentRole  │
   └─────────────────────────────────────────────────────────────────────────────┘
        横切：evals/（评测，包外组装代码）· loadtest/（压测）· tests/（567 个离线测试）
```

## 1. 仓库全景

| 路径 | 职责 | 是否受分层约束 |
|---|---|---|
| `src/tracecode/domain/` | ① 纯领域模型：消息、会话、工具规格、权限、事件、记忆、计划、身份、委派规则 | 是（不许 import 上层和第三方） |
| `src/tracecode/application/` | ② 用例编排 + 端口定义：`AgentLoop`、`ConversationService`、`SubagentRunner`、`ports.py` | 是（只许 import `domain`） |
| `src/tracecode/adapters/` | ③ 端口实现：LLM、工具、存储、观测、HTTP、CLI、锁/限流、记忆、Embedding | 是（可 import 内层 + 第三方 SDK） |
| `src/tracecode/bootstrap.py` | CLI 单体的组装根：读配置 → 建实例 → 注入 `AgentLoop`；也提供共用构建函数 | 层外，可 import 任何层 |
| `src/tracecode/server.py` | HTTP 服务的组装根：同上，但按 owner / turn 建实例 | 层外，可 import 任何层 |
| `src/tracecode/trace_cli.py`、`scripts/` | 观测命令行：`trace_report.py`、`replay.py` 的薄壳 | 层外 |
| `src/tracecode/client/` | HTTP 客户端层：异步 SDK `TraceCodeClient` + 终端客户端 `tracecode-client` | 独立层，只许 httpx / httpx-sse |
| `src/tracecode/web/` | Web UI 层（NiceGUI）：服务端的另一个客户端，独立进程 | 独立层，只许 `tracecode.client` + NiceGUI |
| `evals/` | 评测框架（顶层包，不在 `src/` 下）：fixture、任务、打分器、报告；`evals/memory/` 记忆评测 | 组装代码，`src` 不许反向 import |
| `loadtest/` | 压测：多进程驱动真实 HTTP 客户端 | 组装代码 |
| `tests/` | 离线测试：`domain/`、`application/`、`adapters/`、`service/`、`web/`、`evals/`、`test_architecture.py` | — |
| `docs/` | 设计文档与量化报告 `docs/reports/` | — |
| `pyproject.toml` / `uv.lock` | 依赖、可选依赖（`otel`、`local-embed`、`web`）与脚本入口（`tracecode`、`tracecode-server`、`tracecode-client`、`tracecode-web`） | — |

规模（阶段 6 结束时）：`src/` 约 1.4 万行，`tests/` 约 7.7 千行，567 个离线测试；评测任务 37 个 core + 5 个 long + 6 个 multi，记忆评测 26 个场景。

## 2. 分层与依赖方向

依赖只能**朝内**，由 `tests/test_architecture.py`（AST 扫描 import）强制：

```text
   组装根（层外）        bootstrap.py · server.py · trace_cli.py · evals/ · loadtest/
                                  │ 装配：唯一 new 具体类的地方
                                  ▼
   ③ 适配层 adapters/    入站：cli/ · http/          出站：llm/ · tools/ · persistence/ · memory/
                                  │                          embedding/ · observability/ · coordination/
                                  │ implements（依赖倒置：源码 import 指向内层端口）
                                  ▼
   ② 应用层 application/ ports.py（Protocol）+ 用例：agent_loop · conversation · subagent · memory_service …
                                  │ 使用领域类型
                                  ▼
   ① 领域层 domain/       messages · session · tools · policy · events · pricing · memory · privacy · plan
                         identity · delegation（纯 Python，无 IO、无第三方依赖）
```

**客户端两条边**与内层完全解耦——它们只说 HTTP 协议：

```text
   client/（httpx） ─┐
                     ├─ HTTP + SSE ─► server.py ─► application/ ─► domain/
   web/（NiceGUI） ──┘   （只经 client.api）
```

`test_architecture.py` 里的 `FORBIDDEN` 是硬约束：

| 层 | 禁止 import |
|---|---|
| `domain` | `application`、`adapters`、`bootstrap`、`server`、`trace_cli`、`evals`、全部 `VENDOR` |
| `application` | `adapters`、`bootstrap`、`server`、`trace_cli`、`evals`、全部 `VENDOR` |
| `client` | 内层全部、`web`、`evals` + 除 `httpx`、`httpx_sse` 外的 `VENDOR` |
| `web` | 内层全部、`evals` + 除 `httpx`、`httpx_sse`、`nicegui` 外的 `VENDOR` |

`VENDOR` 目前是：`anthropic`、`openai`、`opentelemetry`、`yaml`、`sqlite_vec`、`fastembed`、`sqlite3`、`fastapi`、`starlette`、`pydantic`、`uvicorn`、`anyio`、`redis`、`httpx`、`httpx_sse`、`fakeredis`、`nicegui`。
新增第三方依赖只能落在 `adapters/`、`bootstrap.py`、`server.py`、`client/`、`web/`，并登记进 `VENDOR`。

## 3. 每层有哪些模块

### ① 领域层 `domain/`（agent 是什么）

| 模块 | 内容 |
|---|---|
| `messages.py` | `Message` + `TextBlock` / `ToolCallBlock` / `ToolResultBlock` / `ReasoningBlock` / `OpaqueBlock`（厂商原文放 `raw`，消息带 `origin`） |
| `session.py` | `Session` 聚合根（只追加、工具配对不变量、`close_pending`）、`Checkpoint`（压缩摘要 + 切点，`can_cut_at` 校验） |
| `tools.py` | `ToolSpec`（`effect`、`permission_key`、`offload`）、`ToolCall`、`ToolOutput`（可带 `usage`）、`Effect`、`validate_input` |
| `policy.py` | `PermissionPolicy`（`evaluate`、`narrowed`）/ `PermissionRule` / `Decision` / `Budget` / `RetryPolicy` / `Usage` |
| `events.py` | `StopReason`、`TurnOutcome`、`DomainEvent` 家族（`TextDelta`、`ModelCallStarted`、`ToolCallStarted`、`TurnFinished` …）、`SubagentEvent`（包装子 agent 的事件） |
| `memory.py` | `MemoryItem` 与纯函数：`supersede` / `retract` / `restore`、`lineage`、`query_terms`、`rrf_fuse`、`rerank`、`decay` |
| `privacy.py` | 隐私规则 `screen` / `PrivacyRule`（所有记忆写入路径统一过滤） |
| `plan.py` | 计划模型 `PlanState`、`latest_plan`（= 最后一次成功 `todo_write` 的输入）、`render_plan` |
| `delegation.py` | 阶段 6：`AgentRole`、`DEFAULT_ROLES`（explorer / worker / reviewer）、`DelegationLimits`、`NEVER_DELEGATED`、`child_tools`、`child_budget` |
| `pricing.py`、`identity.py` | 单价 `ModelPrice`；多租户身份 `Principal(tenant_id, user_id)` |

### ② 应用层 `application/`（agent 怎么跑）

| 模块 | 内容 |
|---|---|
| `agent_loop.py` | **核心用例 `AgentLoop.run_turn`**：预算循环、模型调用/重试、工具审批执行、事件发布、持久化、压缩、注入、提醒、子 agent 用量入账 |
| `ports.py` | 全部端口与 DTO（见第 4 节），`FanoutSink`、`SystemClock` |
| `registry.py` / `context.py` | 工具注册表（`specs()` 按名排序，保证前缀字节稳定）/ system prompt 组装、token 估算、`context_messages`、`workspace_note` |
| `compactor.py` | 上下文压缩：生成 `Checkpoint` 追加到会话（历史永不改写），同前缀 / 转写两种总结模式 |
| `hooks.py` / `reminders.py` | `Hook` 基类 + `HookPipeline` + `ToolOutputOffloader` / `<system-reminder>` 注入（`BudgetReminder`、`PlanReminder`） |
| `tracing.py` / `trace_analysis.py` | `Tracer`（事件 → Trace/Span 的 `EventSinkPort`，含嵌套子 agent）/ 纯函数统计 `summarize`、`turn_stats` 与回放 `build_timeline` |
| `memory_service.py` / `memory_curator.py` | 记忆用例（召回、写入、版本、隐私、档案注入 `MemoryContextProvider`）/ 后台自动提取-判定-合并（`Hook` + 单 worker） |
| `conversation.py` | **服务化用例**：`ConversationService.open_turn`（鉴权后：限流 → 会话锁 → 按 owner 加载）与 `TurnSlot` |
| `subagent.py` | **阶段 6**：`SubagentRunner`（用父 agent 的零件新建 `AgentLoop`）、`SerialApproval`、子 agent 提示词与 `DELEGATION_NOTE` |

### ③ 适配层 `adapters/`（agent 跟谁打交道）

| 子包 | 实现 |
|---|---|
| `cli/` | 入站：`repl.py`（交互循环、`--resume`、Ctrl+C 取消）、`console.py`（终端渲染 + 审批提示 + `LineReader`）、`memory_cmd.py`（`/memory`）、`trace_view.py`（`/stats`、时间线） |
| `http/` | 入站：`app.py`（FastAPI 路由）、`sse.py`（事件流 + 合批窗口）、`auth.py`（API key → `Principal`）、`approval.py`（`ApprovalBroker` + `HttpApproval`，超时 DENY） |
| `llm/` | `anthropic_llm.py`、`deepseek_llm.py`、`fake_llm.py`（脚本化测试 `FakeLLM` + 压测 `LoadTestLLM`）、`_errors.py`（错误分类：可重试 / 上下文溢出） |
| `tools/` | `_workspace.py`（路径围栏）、`fs.py`、`search.py`（glob/grep）、`shell.py`、`sandbox.py`（`DockerShellTool`）、`todo.py`、`outputs.py`（大输出落盘）、`memory_tools.py`（`recall`/`remember`/`forget`）、`spawn.py`（`spawn_agent`） |
| `persistence/` | `jsonl_repo.py`（`JsonlSessionRepository`、`OwnerScopedSessionStore`）、`codec.py`（`raw`/`origin` 落盘，保证恢复后请求字节一致） |
| `memory/` | `sqlite_store.py`（FTS5 trigram + sqlite-vec）、`in_memory.py`（参考实现） |
| `embedding/` | `openai_compat.py`、`local.py`（fastembed）、`fake.py`（`HashingEmbedding`） |
| `observability/` | `jsonl_tracer.py`、`otel_tracer.py`（可选 extra）、`audit.py`（`PermissionAuditLog`）、`pricing.py`（默认价目表） |
| `coordination/` | `local.py`（进程内锁/令牌桶）、`redis.py`（`SET NX PX` + Lua 续租 / 释放、Lua 令牌桶） |

## 4. 端口 ↔ 实现对照

端口大多在 `application/ports.py` 定义（`Hook`、`ReminderPort`、`TraceExporterPort`/`TraceStorePort` 分别在 `hooks.py`、`reminders.py`、`tracing.py`），适配层实现。

| 端口 | 职责 | 实现 |
|---|---|---|
| `LLMPort` | 流式模型调用，最后一个事件必须是 `ModelCompleted` | `AnthropicLLM`、`DeepSeekLLM`、`FakeLLM`、`LoadTestLLM` |
| `ToolPort` | 执行一次工具调用；`ToolContext` 带 `call_id`、本回合已用量 `turn_usage`、同步并发数 `parallel` | `adapters/tools/*` 下全部工具，含 `SpawnAgentTool` |
| `ApprovalPort` | 危险操作问用户 | `ConsoleApproval`、`HttpApproval`、`StdioApproval`（终端界面）、`SerialApproval`（子 agent 树共用一把锁）、测试用自动应答 |
| `EventSinkPort` | 回合事件出口（`FanoutSink` 组合、异常被吞并只报一次） | `ConsoleEventSink`、`EventStream`（SSE）、`StdioEventSink`（终端界面的 JSON 行）、`Tracer`、子 agent 的 `_ChildSink` |
| `ContextProviderPort` | 每回合往 user message 追加内容（记忆召回） | `MemoryContextProvider` |
| `OutputStorePort` | 大输出落盘、上下文只留头尾 + 路径 | `WorkspaceOutputStore` |
| `ClockPort` | 全部耗时测量（模型、TTFT、工具、审批、回合） | `SystemClock`、测试 `ManualClock` |
| `SessionRepositoryPort` / `OwnedSessionRepositoryPort` / `SessionStorePort` | 追加式会话存储；多租户只能经 `for_owner(principal)` 获取 | `JsonlSessionRepository`、`OwnerScopedSessionStore` |
| `SessionLockPort` / `LeasePort` | 会话互斥（第二个回合直接拒绝，不排队）；租约丢失即取消 | `coordination/local.py`、`coordination/redis.py` |
| `RateLimiterPort` | 每 owner 令牌桶 | 同上 |
| `MemoryStorePort` | 版本化记忆存储，返回**未融合**的分通道排名 | `SqliteMemoryStore`、`InMemoryMemoryStore` |
| `EmbeddingPort` | 文本 → 向量（不同模型不可比） | `OpenAICompatibleEmbedding`、`FastEmbedEmbedding`、`HashingEmbedding` |
| `TraceExporterPort` / `TraceStorePort` | Trace 落盘 / 回读 | `JsonlTraceStore`、`OtelTraceExporter` |
| `Hook`（`hooks.py`） | `before_model` / `before_tool` / `after_tool` / `turn_end` / `drain` | `ToolOutputOffloader`（应用层）、`PermissionAuditLog`（适配层）、`MemoryCurator`（应用层） |
| `ReminderPort`（`reminders.py`） | 纯函数式提醒文本 | `BudgetReminder`、`PlanReminder` |

## 5. 一次回合的调用链

```text
 用户输入（REPL 一行 / POST /sessions/{id}/turns 的 prompt）
   │
   ├─ CLI：cli/repl.py  ──────────────────────────────┐
   │                                                  ├─► AgentLoop.run_turn(session, text)
   └─ HTTP：ConversationService.open_turn(owner, id) ─┘    （HTTP 路径先做 id 校验 → 限流 → 会话锁 → 按 owner 加载）
         └─ TurnSlot.run → AgentFactory(...) 每回合新建 AgentLoop → 事件转 SSE

 run_turn 内部（顺序即代码顺序）：

 1. TurnStarted  ── 发布事件，Tracer 开 turn span
 2. 本轮输入    ── context providers（记忆召回 / 常驻档案）+ reminders 拼成本轮 user message 的额外 TextBlock，
                   然后 append 到 Session（存下来，后续请求前缀字节稳定）
 3. 循环（Budget.max_steps）：
      上下文预检                  → estimate_next_request：上次上报的 input+output + 新增内容的字符估算，
                                    超过 compact_at × context_window → Compactor 追加 Checkpoint（不改历史）
      ContextBuilder.build()      → system prompt（冻结，只随配置变化）+ context_messages（摘要 + 切点之后）+ tools（按名排序）
      HookPipeline.before_model   → 可改写请求（抛异常的 Hook 只报一次 Notice，不中断）
      LLMPort.stream()            → TextDelta / ReasoningDelta … ModelCompleted
                                    LLMError(retryable) → 指数退避重试（ModelRetrying）；context_overflow → 压缩后重做本步一次
      工具调用（同一步内并发）：validate_input → PermissionPolicy.evaluate（deny > ask > allow）
                → ApprovalPort.ask（需要时） → HookPipeline.before_tool（能看到判定来源，可拦截放行的调用）
                → ToolPort.run → HookPipeline.after_tool（大输出 offload 到 .tracecode/outputs/）
                → ToolOutput.usage（子 agent 的花费）计入本回合 usage
                任何失败都变成 is_error 的工具结果：未知工具 / 参数非法 / 审批拒绝 / 策略拒绝 / 抛异常
      本步全部工具结果合成**一条** user message 追加（工具配对不变量；任何退出路径都补齐悬空调用）
 4. 事件出口    ── FanoutSink(Console 或 SSE + Tracer)；Tracer 汇聚成 turn 树，TurnFinished 时导出
 5. 收尾        ── store.sync(session) 落 JSONL（每步也会 sync）→ HookPipeline.turn_end（MemoryCurator 入队）
                → 返回 TurnFinished（outcome / steps / usage / latency）
 6. drain()     ── 退出前等待后台记忆维护（REPL 与一次性模式都会调用）
```

`TurnOutcome` 的取值：`DONE`、`BUDGET_EXHAUSTED`、`MAX_TOKENS`、`REFUSAL`、`CONTEXT_OVERFLOW`、`CANCELLED`、`ERROR`——每一种都保证 Session 合法、trace 写出。

## 6. 子 agent（阶段 6）

`spawn_agent` 只是一个普通工具：主 agent 在同一步里发出多个 `spawn_agent` 调用，loop 本来就并发执行同一步的工具，所以并行是"免费"的。

```text
 主 AgentLoop（depth 0）
   │ step N：模型输出 3 个 spawn_agent(task, role)
   ▼
 SpawnAgentTool.run ──► SubagentRunner.run(task, role, ctx)            ← adapters/tools/spawn.py → application/subagent.py
      │  child_tools(role, 父工具, 请求的工具)    工具 = 角色过滤 ∩ 父工具（NEVER_DELEGATED：todo_write、记忆工具、spawn_agent）
      │  child_budget(父预算, ctx.turn_usage, …)  步数 ≤ max_steps；输出 token = 父回合剩余 / 同步兄弟数
      │  Semaphore(max_concurrent)                并发上限，多余的排队
      ▼
 新 AgentLoop（depth 1）
      Session()                     只有任务文本，不共享父历史，也不落盘
      ToolRegistry(裁剪后的工具)    depth < max_depth 时才再给一个 spawn_agent（默认 max_depth=1：子 agent 不能再委派）
      policy.narrowed(工具名)       同一套规则 + 工具白名单；"总是允许"是快照，不回流父 agent
      SerialApproval(父审批端口)    整棵树共用一把锁，审批提示不交错
      _ChildSink(父 sink)           每个事件包成 SubagentEvent 冒泡
      同一套 hooks（外置、审计；不含 MemoryCurator）、压缩器、重试策略
      │
      ▼ run_turn 结束
 ToolOutput("[sub-agent explorer-1: done, 4 step(s), 12.3k input / 0.8k output tokens]\n<最后一条助手文本>",
            usage=子回合用量)                    ← 只有报告回到父上下文；失败是 is_error 结果，取消向下传播
```

观测上，一个回合（包括整棵 agent 树）只有**一条 trace**：

```text
 turn ─┬─ model_call (step 1..N)
       ├─ tool_call spawn_agent ── subagent explorer-1 ─┬─ model_call …
       │                                                 └─ tool_call read_file …
       ├─ tool_call spawn_agent ── subagent explorer-2 ─ …
       └─ model_call (汇总)
```

`Tracer` 收到 `SubagentEvent` 时路由给嵌套 tracer，子回合结束时把 span 并入父 trace（同一 trace id、`parent_span_id` 指向 `spawn_agent` 的 `tool_call`）。`Trace.children()` 只返回本 agent 的 span，`descendants()` / `subagents()` / `subtree(span)` 看整棵树；`turn_stats` 的步数等是主 agent 自己的，`cost` 含子 agent，`subagents` 列出每个子 agent 的 `TurnStats`。控制台和 SSE 只转发子 agent 的里程碑（开始 / 工具调用 / 出错 / 结束），不转发它的流式文本和审批请求。

## 7. 两个组装根

| 关注点 | `bootstrap.build_agent`（CLI 单体，单用户） | `server.Server.build_agent`（HTTP 服务，多租户） |
|---|---|---|
| 生命周期 | 进程级一份 `AgentLoop` | **每回合**新建 `AgentLoop` / `Tracer` / `EventStream` / `HttpApproval`（都有回合状态，不可共享） |
| 事件出口 | `FanoutSink(ConsoleEventSink, Tracer)` | `FanoutSink(EventStream, Tracer)` |
| 审批 | `ConsoleApproval` | `HttpApproval` + `ApprovalBroker`（只有 owner 能答，超时 DENY） |
| 会话存储 | `JsonlSessionRepository`（按工作区目录） | `OwnerScopedSessionStore.for_owner(principal)`（别人的 id 等于不存在 → 404） |
| 权限策略 | 一份 `PermissionPolicy` | 每个 `(owner, session)` 一份（"总是允许"按会话记忆） |
| 工作区 | `cfg.workspace` | `<data>/workspaces/<tenant>/<user>/`；`--workspace` 时退化为单用户目录 |
| shell | `host` | `auto`：多用户解析为 `none`，本地模式为 `host`；可选 `docker` |
| 记忆 | `~/.tracecode/memory.db`，单用户 | `<data>/memory.db`，按 owner 缓存 `MemoryService`；自动提取默认关闭 |
| 追踪 | `build_tracing(cfg)`（JSONL + 可选 OTel） | 每 owner 一个 `JsonlTraceStore` `<data>/traces/<tenant>/<user>/` |
| 子 agent | `build_spawn_tool(...)`，hooks = 外置 + 审计 | 同一个 `build_spawn_tool`，审批走 `HttpApproval` |
| 系统提示 | 基础 prompt + 规划/压缩/记忆/委派说明 | 再加 `workspace_note(path, shell)`：告诉模型在哪工作、能不能执行命令 |

两者共用同一批构建函数（`build_llm`、`build_memory`、`build_curator`、`build_spawn_tool`、`load_permission_rules`、`load_context_settings`、`load_agent_settings`…），
所以行为差异只集中在"用哪个实现 + 按什么范围缓存"。

## 8. 运行入口与拓扑

```text
 python -m tracecode ────────► bootstrap.main ──► AgentLoop（进程内 REPL / -p 一次性）
 python -m tracecode.server ─► server.main ──► uvicorn ──► create_app(HttpDeps) ──► ConversationService
                                                                                   └─► AgentLoop（每回合）
 tracecode-client ───────────► client/cli.py ──► TraceCodeClient ──HTTP/SSE──┐
 tracecode-web ──────────────► web/__main__ ──► NiceGUI + TraceCodeClient ───┴─► 上面那个 server
 evals.runner ───────────────► 自建 AgentLoop + 临时 fixture 工作区 ──► checks（命令/文件/答案/轨迹/LLM 裁判）
 evals.memory.* ─────────────► 记忆端到端场景 + 离线检索基准
 loadtest.run ───────────────► 多进程 TraceCodeClient ──► loadtest 专用 server（LoadTestLLM）
 scripts/trace_report.py · scripts/replay.py ──► trace_cli ──► 读 ~/.tracecode/traces/*
```

HTTP 接口（`adapters/http/app.py`，除 `/healthz` 外都要 API key）：

```text
 POST   /sessions                       新建会话 → 201 {"id"}
 GET    /sessions · /sessions/{id}      列表 / 消息（剥掉厂商 raw）
 POST   /sessions/{id}/turns            {"prompt"} → text/event-stream（子 agent 事件展平为 subagent_event 帧）
 GET    /approvals · POST /approvals/{id}   待审批 / 回答（allow_once|allow_always|deny）
 GET    /users/{uid}/memories           记忆列表（?all=true 含历史）
 DELETE /users/{uid}/memories/{mid} · /users/{uid}/memories   物理删除单条（含谱系）/ 全部
 GET    /info                           mode / workspace（仅本地模式给路径）/ shell / provider / model / user / tenant
 GET    /healthz
```

`docker-compose.yml`：redis + api（`TRACECODE_REDIS_URL` 指向 redis）+ 预拉取沙箱镜像；尚未在 Docker 环境实测。

## 9. 磁盘布局

```text
 CLI 单体（TRACECODE_HOME，默认 ~/.tracecode）:
   settings.json                         用户级权限/记忆/上下文/agents 配置
   sessions/<工作区slug>-<hash>/<sid>.jsonl   会话（只追加；含 checkpoint 记录）
   traces/<工作区slug>-<hash>/<sid>.jsonl     turn / model_call / tool_call / approval / subagent span
   memory.db                             长期记忆（FTS5 + 可选向量）
   audit/<工作区slug>-<hash>.jsonl       权限审计（allow / ask / deny 的判定与规则）
   <workspace>/.tracecode/settings.json    项目级配置（与用户级合并）
   <workspace>/.tracecode/outputs/<call_id>.txt  被 offload 的大工具输出

 HTTP 服务（TRACECODE_DATA，默认 ~/.tracecode/server）:
   settings.json
   memory.db
   workspaces/<tenant>/<user>/           每个 owner 一个工作区（本地模式用 --workspace）
   sessions/…                            经 OwnerScopedSessionStore 做 owner 隔离
   traces/<tenant>/<user>/<sid>.jsonl
   audit/<tenant>/<user>.jsonl           权限审计
```

子 agent 的会话只在内存里，不落盘；它做过什么从父 trace 的 `subagent` 子树里看。

## 10. 横切能力地图

| 能力 | 领域 | 应用 | 适配 | 开关 |
|---|---|---|---|---|
| 权限与审批 | `policy.py` | `agent_loop._prepare` | `cli/console`、`http/approval`、`observability/audit` | `settings.json` 的 `permissions` |
| 链路观测 | `events.py` | `tracing.py`、`trace_analysis.py` | `observability/*`、`cli/trace_view` | `--no-trace`、`--otel` |
| 长期记忆 | `memory.py`、`privacy.py` | `memory_service`、`memory_curator` | `memory/`、`embedding/`、`tools/memory_tools`、`cli/memory_cmd` | `--no-memory`、`--embedding`、`TRACECODE_MEMORY_EXTRACT` |
| 上下文管理 | `session.Checkpoint` | `compactor.py`、`context.py`、`hooks.ToolOutputOffloader` | `tools/outputs.py`（落盘） | `--context-window`、`--no-compact`、settings `context.*`（评测另有 `--no-offload`） |
| 任务规划 | `plan.py` | `reminders.py`、`agent_loop` | `tools/todo.py` | `--no-plan` |
| 钩子 | — | `hooks.py` | `PermissionAuditLog` | 由组装根按配置装配，顺序固定：外置 → 审计 → 记忆提取 |
| 会话锁 / 限流 | `identity.Principal` | `conversation.py` | `coordination/local`、`coordination/redis` | `TRACECODE_REDIS_URL`（不设则进程内锁，仅单副本） |
| 沙箱执行 | — | — | `tools/sandbox.py` | `--shell auto\|host\|docker\|none`（服务端） |
| 多 Agent | `delegation.py`、`events.SubagentEvent` | `subagent.py`、`tracing.py`（嵌套） | `tools/spawn.py`、控制台 / SSE / Web 渲染 | `--no-agents`、`TRACECODE_AGENTS=off`、settings `agents.*` |

## 11. 测试与评测骨架

```text
 tests/domain/       纯模型与不变量（消息、会话、策略、记忆、计划、隐私、委派 + narrowed 穷举）
 tests/application/  AgentLoop：FakeLLM 脚本化回合、重试、压缩、钩子、记忆、追踪、子 agent
 tests/adapters/     厂商映射（构造 SDK 对象，不联网）、工具、存储、记忆库、Embedding、CLI 渲染、子 agent 渲染
 tests/service/      真实 uvicorn（端口 0）：HTTP/SSE、锁与限流（fakeredis）、沙箱、client、web
 tests/web/          与 NiceGUI 无关的 transcript 逻辑
 tests/evals/        评测框架自身（FakeLLM 驱动）与全部任务的参考解自检
 tests/test_architecture.py   AST 扫描，守住第 2 节的依赖规则
 evals/              tasks/*.yaml + fixtures/ + hidden/ + 打分器；--validate 离线自检
 evals/memory/       多会话记忆场景 + retrieval.yaml 离线检索基准
```

## 12. 扩展点速查

| 想加什么 | 改哪里 |
|---|---|
| 新模型厂商 | `adapters/llm/xxx_llm.py` 实现 `LLMPort`，在 `bootstrap.build_llm` 注册 provider 名 |
| 新工具 | `adapters/tools/xxx.py`（`ToolSpec` + `run`），加入 `default_tools` 或 `memory_tools`；需要新的匹配字段就设 `permission_key` |
| 新端口 | 先在 `application/ports.py` 定义 Protocol，再在适配层实现，最后在组装根注入 |
| 新上下文来源 | 实现 `ContextProviderPort`，注入 `AgentLoop(context_providers=[...])`（内容进本轮 user message，别动 system prompt） |
| 新观测指标 | 领域事件 → `Tracer` span 属性 → `trace_analysis` 统计 → `adapters/cli/trace_view` 渲染 |
| 新存储后端 | 实现 `MemoryStorePort` / `SessionRepositoryPort`，并跑 `tests/adapters/test_memory_store.py`、`test_persistence.py` |
| 新锁 / 限流后端 | 实现 `SessionLockPort` / `RateLimiterPort`，加进 `tests/service/test_coordination.py` 的 fixture 参数 |
| 新子 agent 角色 | settings.json 的 `agents.roles`（新增 / 覆盖 / `null` 删除），或改 `domain/delegation.py` 的 `DEFAULT_ROLES` |
