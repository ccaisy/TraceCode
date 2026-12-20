# TraceCode 模块技术说明

> 适用版本：M1 骨架 + 路线图阶段 0–6（基线加固、链路观测、评测框架、长期记忆、上下文管理与任务规划、服务化、多 Agent 协作）
> 配套文档：[design.md](design.md) 讲"为什么这样设计"，本文讲"每个模块具体做什么、怎么协作"；[architecture.md](architecture.md) 是结构框图。
> 文中 `文件:行号` 指向 `src/tracecode/` 下的源码。

---

## 目录

1. [全局视图](#1-全局视图)
2. [一次回合的完整调用链](#2-一次回合的完整调用链)
3. [领域层 domain/](#3-领域层-domain)
4. [应用层 application/](#4-应用层-application)
5. [适配层 adapters/](#5-适配层-adapters)
6. [组装根与入口](#6-组装根与入口)（含 [6.3 评测框架 evals/](#63-评测框架-evals)、[6.5 服务端 server.py](#65-服务端组装根-serverpy阶段-5)）
7. [测试模块](#7-测试模块)
8. [扩展指南：常见改动落在哪里](#8-扩展指南常见改动落在哪里)
9. [已知局限](#9-已知局限)

---

## 1. 全局视图

```
src/tracecode/
├── __init__.py / __main__.py     入口：python -m tracecode / tracecode 命令
├── bootstrap.py                  组装根：读配置、创建具体实现、注入依赖；共用构建函数（build_llm、build_spawn_tool …）
├── trace_cli.py                  scripts/trace_report.py 与 scripts/replay.py 的实现（同样是组装代码）
├── server.py                     HTTP 服务的组装根（阶段 5）：python -m tracecode.server / tracecode-server
│
├── domain/                       ① 领域层：agent 是什么（纯模型，无 IO，无第三方依赖）
│   ├── messages.py               消息与内容块
│   ├── session.py                会话聚合根（只追加 + 工具配对不变量）、压缩检查点 Checkpoint（阶段 4）
│   ├── tools.py                  工具规格、调用、输出、输入校验
│   ├── policy.py                 权限决策与规则（含 narrowed，阶段 6）、预算、用量、重试策略
│   ├── pricing.py                模型单价与成本估算
│   ├── events.py                 停止原因、回合结果、领域事件（含 SubagentEvent，阶段 6）
│   ├── memory.py                 长期记忆：模型、版本迁移、关键词切分、RRF 与重排（阶段 3a）、合并与分组（3b）
│   ├── privacy.py                记忆写入的隐私规则：拒绝 / 脱敏（阶段 3b）
│   ├── plan.py                   任务计划：PlanState、latest_plan、render_plan（阶段 4）
│   ├── identity.py               Principal(tenant_id, user_id)：请求代表谁（阶段 5）
│   └── delegation.py             子 agent 角色、限额、child_tools / child_budget（阶段 6）
│
├── application/                  ② 应用层：agent 怎么跑（编排，IO 只经过端口）
│   ├── ports.py                  端口接口与模型请求/响应类型（含会话仓储、时钟端口，FanoutSink）
│   ├── agent_loop.py             核心用例 AgentLoop.run_turn（含重试、持久化、计时、压缩触发）
│   ├── registry.py               工具注册表
│   ├── context.py                请求上下文组装 + 默认 system prompt + 压缩视图 + token 估算
│   ├── compactor.py              上下文压缩：选切点、生成摘要、追加检查点（阶段 4）
│   ├── hooks.py                  Hook 基类、HookPipeline、ToolOutputOffloader（阶段 4）
│   ├── reminders.py              <system-reminder>：BudgetReminder、PlanReminder（阶段 4）
│   ├── tracing.py                Span / Trace 模型，Tracer（事件 → span，含嵌套子 agent），导出端口
│   ├── trace_analysis.py         从 trace 计算统计（TTFT、成本、缓存命中、错误率）与回放时间线
│   ├── memory_service.py         记忆用例 MemoryService + 自动注入 MemoryContextProvider（阶段 3a）
│   ├── memory_curator.py         回合后自动提取 / 判定 / 合并 MemoryCurator（阶段 3b）
│   ├── conversation.py           ConversationService：所有者隔离、会话锁、限流（阶段 5）
│   └── subagent.py               SubagentRunner、SerialApproval、子 agent 提示词（阶段 6）
│
├── adapters/                     ③ 适配层：agent 跟谁打交道
│   ├── llm/                      出站：模型厂商
│   │   ├── anthropic_llm.py
│   │   ├── deepseek_llm.py
│   │   ├── fake_llm.py           FakeLLM（测试）+ LoadTestLLM（压测）
│   │   └── _errors.py            Retry-After 解析、上下文溢出识别
│   ├── tools/                    出站：工具实现
│   │   ├── _workspace.py
│   │   ├── fs.py                 read_file / list_dir / write_file / edit_file
│   │   ├── search.py             glob / grep
│   │   ├── shell.py
│   │   ├── sandbox.py            DockerShellTool：每次调用一个一次性容器（阶段 5）
│   │   ├── todo.py               todo_write（阶段 4）
│   │   ├── outputs.py            WorkspaceOutputStore：大输出落盘（阶段 4）
│   │   ├── memory_tools.py       recall / remember / forget（阶段 3a）
│   │   └── spawn.py              spawn_agent（阶段 6）
│   ├── persistence/              出站：会话存储
│   │   ├── codec.py              领域消息 <-> JSON
│   │   └── jsonl_repo.py         JSONL 会话仓储 + OwnerScopedSessionStore（阶段 5）
│   ├── observability/            出站：链路观测
│   │   ├── jsonl_tracer.py       JSONL trace 存储（导出 + 读取）
│   │   ├── otel_tracer.py        OpenTelemetry 导出（可选依赖）
│   │   ├── audit.py              PermissionAuditLog：权限审计（阶段 4）
│   │   └── pricing.py            默认单价表 + settings.json 单价解析
│   ├── memory/                   出站：记忆存储（阶段 3a）
│   │   ├── sqlite_store.py       SQLite：FTS5 trigram + sqlite-vec
│   │   └── in_memory.py          参考实现 / 测试替身
│   ├── embedding/                出站：向量化（阶段 3a）
│   │   ├── openai_compat.py      OpenAI 兼容 /embeddings（默认 bge-m3）
│   │   ├── local.py              fastembed 本地模型（可选依赖）
│   │   └── fake.py               确定性哈希向量（测试）
│   ├── wire.py                   领域事件 / 存储消息 → 客户端 JSON（SSE 与 stdio 共用）
│   ├── stdio/                    入站：本地终端界面的 JSON 行协议
│   │   └── server.py             StdioServer、StdioApproval、StdioEventSink、LineWriter、read_lines
│   ├── http/                     入站：HTTP（阶段 5）
│   │   ├── app.py                FastAPI 路由
│   │   ├── sse.py                领域事件 → SSE 帧（批量写出）
│   │   ├── approval.py           远程审批 ApprovalBroker / HttpApproval
│   │   └── auth.py               API Key → Principal
│   ├── coordination/             出站：会话锁与限流（阶段 5）
│   │   ├── local.py              进程内实现
│   │   └── redis.py              SET NX PX + Lua 续期 / 释放；Lua 令牌桶
│   └── cli/                      入站：命令行
│       ├── console.py
│       ├── repl.py
│       ├── trace_view.py         统计报告与回放时间线的文本渲染
│       └── memory_cmd.py         /memory 命令（阶段 3a）
│
├── client/                       HTTP 客户端（阶段 5，独立层）：api.py（TraceCodeClient）、cli.py（tracecode-client）
└── web/                          Web UI（阶段 5，NiceGUI，独立层）：app.py、state.py、transcript.py

scripts/
├── trace_report.py               汇总 trace 指标
└── replay.py                     重建某个回合的时间线

loadtest/run.py                   压测（阶段 5d）：自动起服务端，多进程客户端，见 docs/reports/load.md
Dockerfile  docker-compose.yml    redis + 沙箱镜像预拉取 + api

evals/                            评测框架（阶段 2）：包外的组装代码，见 §6.3
├── model.py  workspace.py  checkers.py  runner.py  analysis.py  report.py  validate.py  replay.py  results.py
├── tasks/*.yaml                  任务集 v1（37 个 core）+ long.yaml（5 个长任务，阶段 4）+ multi_agent.yaml（6 个，阶段 6）
├── fixtures/  hidden/            初始工作区 / 只在判定时注入的文件
├── memory/                       记忆评测（阶段 3c），见 §6.4
│   ├── model.py  runner.py  report.py  retrieval.py
│   ├── scenarios/*.yaml          26 个多会话场景
│   ├── fixtures/                 proc-repo（测试要用 scripts/check.sh）、notes-repo（含提示注入的笔记）
│   └── retrieval.yaml            检索基准语料：80 条记忆、40 个查询
└── results/                      运行结果（gitignore），记忆评测在 results/memory/
```

### 依赖方向

```
adapters ──► application ──► domain
   │                           ▲
   └───────────────────────────┘
bootstrap / server ──► 全部
client ──► httpx（只讲 HTTP 协议）      web ──► client + nicegui
```

| 层 | 允许依赖 | 禁止依赖 | 执行者 |
|---|---|---|---|
| domain | 标准库 | application、adapters、bootstrap、server、trace_cli、evals、全部第三方库（`VENDOR`：`anthropic`、`openai`、`opentelemetry`、`yaml`、`sqlite_vec`、`fastembed`、`sqlite3`，阶段 5 加 `fastapi`、`starlette`、`pydantic`、`uvicorn`、`anyio`、`redis`、`httpx`、`httpx_sse`、`fakeredis`、`nicegui`） | `tests/test_architecture.py` |
| application | domain、标准库 | adapters、bootstrap、server、trace_cli、evals、`VENDOR` | 同上 |
| adapters | domain、application、第三方 SDK | evals | 同上（整个 `tracecode` 包都不能 import `evals`） |
| bootstrap、server、trace_cli | 全部 | evals | 同上 |
| client | 标准库、`httpx`、`httpx_sse` | domain、application、adapters、bootstrap、server、trace_cli、web、evals、其余 `VENDOR` | 同上 |
| web | 标准库、`tracecode.client`、`nicegui`、`httpx` | domain、application、adapters、bootstrap、server、trace_cli、evals、其余 `VENDOR` | 同上 |
| evals | `tracecode` 全部、`yaml` | — | — |

---

## 2. 一次回合的完整调用链

以"用户输入 → 模型调用 `read_file` → 模型给出答案"为例：

```
repl.run_repl                          (adapters/cli)
  └─ repl.run_once
       └─ AgentLoop.run_turn           (application)
            ├─ 发布 TurnStarted ──► Tracer 开一个 trace 和 turn span
            ├─ _with_context：依次调用 ContextProviderPort.provide（阶段 3a）
            │    └─ MemoryContextProvider → MemoryService.recall → MemoryStorePort.search（bm25 / vector 排名）
            │         → rrf_fuse → rerank → <memory> 块；发布 ContextInjected ──► Tracer 记 context span
            ├─ _with_reminders：各 ReminderPort.remind → <system-reminder> 块；发布 ReminderInjected（阶段 4）
            ├─ Session.append(用户消息 + <memory> 文本块 + 提醒块)
            │
            ├─ [第 1 步] _persist → SessionRepositoryPort.sync   (adapters/persistence)
            ├─ Budget.exhausted? → 否                          (domain)
            ├─ _next_request（阶段 4）
            │    ├─ ContextBuilder.build(session) → ModelRequest（最新检查点摘要 + 之后的消息）
            │    ├─ estimate_next_request > threshold × window? → _compact
            │    │    └─ choose_cut → CompactionStarted → Compactor.compact（总结 LLM）
            │    │         → Session.add_checkpoint → ContextCompacted ──► Tracer 记 compaction span
            │    └─ HookPipeline.before_model
            ├─ _call_model
            │    ├─ 发布 ModelCallStarted ──► Tracer 开 model_call span
            │    └─ LLMPort.stream(request)                    (adapters/llm)
            │         ├─ to_xxx_messages / to_xxx_tool         领域 → 厂商格式
            │         ├─ yield TextDelta / ReasoningDelta ──► ConsoleEventSink 实时渲染
            │         ├─ yield ModelCompleted(ModelResponse)   厂商格式 → 领域
            │         ├─ 第一个增量到达时用 ClockPort 记下 TTFT；结束时发布 ModelCallFinished(latency, ttft, usage)
            │         ├─ 可重试的 LLMError → ModelCallFailed → RetryPolicy.delay → 发布 ModelRetrying → 等待后重发同一请求
            │         └─ LLMError(context_overflow) / 超出模拟窗口 → _compact("overflow") 后重做本步（阶段 4）
            ├─ stop_reason = TOOL_USE → Session.append(助手消息)
            ├─ _run_tools
            │    ├─ _prepare（逐个、串行）
            │    │    ├─ ToolRegistry.get              未知工具？
            │    │    ├─ 输入解析失败？
            │    │    ├─ validate_input                 schema 校验      (domain)
            │    │    ├─ PermissionPolicy.evaluate      ALLOW / DENY / ASK + 命中的规则 (domain)
            │    │    │    └─ ASK → ApprovalRequested → ApprovalPort.ask → ConsoleApproval → ApprovalResolved(等待时长)
            │    │    └─ HookPipeline.before_tool(ToolCheck)  审计日志；可拦截（阶段 4）
            │    └─ execute（并发 asyncio.gather）
            │         └─ ToolCallStarted → ToolPort.run → ReadFileTool.run
            │              ├─ Workspace.resolve 路径约束
            │              └─ HookPipeline.after_tool（大输出外置）→ ToolCallFinished(latency, raw_chars)
            └─ Session.append(一条 user 消息，含全部 ToolResultBlock + 提醒块)
            │
            ├─ [第 2 步] _persist → _call_model → stop_reason = END_TURN
            ├─ Session.append(助手消息)，无工具调用
            ├─ _finish(DONE) → 发布 TurnFinished(latency) ──► ConsoleEventSink 打印耗时与用量
            │                                          └─► Tracer 结束 trace，交给 JsonlTraceStore / OTel 导出
            ├─ finally: _persist（任何退出路径都会把新消息写盘）
            └─ 正常返回后：HookPipeline.turn_end（阶段 3b 的回合观察者，阶段 4 并入 hook）
                 └─ MemoryCurator 把本回合放进后台队列，立即返回；worker 稍后执行
                      提取 LLM → 过滤 → 邻居 recall → 判定 LLM → remember / revise / forget
                      → TraceBuilder 导出 memory_update trace
```

要点：

- **loop 自己从不打印**，所有输出都通过 `EventSinkPort.publish`。`bootstrap` 用 `FanoutSink(ConsoleEventSink, Tracer)` 把同一串事件同时交给终端和 tracer，loop 不知道 tracer 存在。
- **工具准备阶段串行、执行阶段并发**：审批提示不能交错出现在终端，但审批完成后的工具可以同时执行。
- **任何退出路径都保证 Session 合法**：预算耗尽、截断、取消、异常都会先调用 `close_pending`，补齐没有结果的工具调用。

---

## 3. 领域层 domain/

**职责**：定义 agent 的核心概念和必须始终成立的规则。全部是不可变数据类和纯函数，可以不借助任何 mock 直接测试。

**设计约束**：

- 不 import 任何第三方库；
- 不做 IO（文件、网络、终端、时间都不碰）；
- 不认识任何具体厂商。厂商私有数据只以 `raw` 的形式"携带"，从不解读。

### 3.1 `messages.py`：消息模型

**作用**：harness 内部统一的对话格式。所有厂商格式都在适配层与它互相转换，因此换模型、接新厂商时领域层和应用层都不用改。

| 类型 | 位置 | 含义 |
|---|---|---|
| `TextBlock(text)` | `messages.py:20` | 普通文本 |
| `ToolCallBlock(id, name, input, parse_error)` | `messages.py:26` | 模型发起的工具调用。`input` 为 `None` 且 `parse_error` 有值，表示模型给出的参数无法解析成 JSON 对象 |
| `ToolResultBlock(call_id, content, is_error)` | `messages.py:35` | 工具执行结果，`call_id` 对应调用的 `id` |
| `ReasoningBlock(text, provider)` | `messages.py:43` | 模型思考内容（Anthropic `thinking` / DeepSeek `reasoning_content`） |
| `OpaqueBlock(provider, kind)` | `messages.py:52` | 厂商私有块（如 Anthropic `fallback` 块），harness 只负责原样带回 |
| `Message(role, blocks, origin)` | `messages.py:64` | 一条消息。`role` 只有 `user` / `assistant` 两种；`origin` 记录由哪个 provider 产生 |

**关键机制：`raw` 与 `origin`**

部分厂商要求某些内容必须**原样回传**：Anthropic 的思考块带签名，改动一个字节就会校验失败；DeepSeek 在带工具的请求里必须回传之前所有轮次的 `reasoning_content`。

- 每个 Block 都有 `raw` 字段，保存厂商的原始数据。它设置了 `compare=False, repr=False`，不参与相等比较，也不出现在打印中。
- `Message.origin` 记录消息来自哪个 provider。
- 适配器序列化时：如果 `origin` 是自己，优先用 `raw` 原样回传；如果是别的 provider，就丢弃对方的私有块，只用领域字段重建。

这样领域模型保持厂商中立，同时满足各家的回传要求，还支持**中途切换 provider**：历史可以继续用，只是思考内容不会跨厂商回传。

**便捷方法**：`Message.user_text()` 用来构造用户文本消息；`.text`、`.tool_calls`、`.tool_results` 按类型筛选内容块。

### 3.2 `session.py`：会话聚合根

**作用**：持有一次对话的完整历史，并守住两条不变量。它是领域层里唯一可变的对象。

| 成员 | 位置 | 说明 |
|---|---|---|
| `restore(session_id, messages, checkpoints=())` | `session.py` | 从存储恢复会话：逐条 `append`，再逐个 `add_checkpoint`，**重新检查全部不变量**，损坏的历史无法被加载进来 |
| `Checkpoint(upto, summary, created_at, reason, tokens_before)` | `session.py`（阶段 4） | 压缩检查点：请求里 `messages[:upto]` 由 `summary` 代替 |
| `add_checkpoint(cp)` / `checkpoints` / `checkpoint` / `live_messages()` / `can_cut_at(i)` | `session.py`（阶段 4） | 追加检查点（只能前移、切点必须合法、摘要非空）；最新检查点；切点之后的消息；切点合法性 |
| `messages` | `session.py:37` | 返回 `tuple` 快照，外部无法修改内部列表 |
| `append(message)` | `session.py:43` | **唯一的写入口**，写入前检查不变量 |
| `pending_tool_calls()` | `session.py:58` | 最后一条助手消息里还没有结果的工具调用 |
| `close_pending(reason)` | `session.py:64` | 给所有悬挂调用补上 `is_error=True` 的结果 |
| `SessionInvariantError` | `session.py:19` | 违反不变量时抛出 |

**不变量 1：只追加**。不提供修改或删除接口。原因有两个：

- 提示词缓存按前缀匹配，改动历史中任意一个字节，后面的缓存全部失效；
- 新一代模型的思考块与对话前缀绑定，改写历史会让它们失效。

上下文压缩（阶段 4）因此用"追加检查点"实现：消息一条不动，只有请求的视图变化（design.md ADR 35）。

**不变量 2：工具配对**。`append` 会拒绝以下三种写入：

1. 有悬挂调用时追加助手消息；
2. 有悬挂调用时，追加的用户消息没有答复全部调用；
3. 没有悬挂调用时却追加工具结果。

厂商 API 对配对要求同样严格，违反会返回 400。在领域层提前拦住，错误就不会等到发请求时才暴露。

### 3.3 `tools.py`：工具规格与输入校验

**作用**：描述"工具能做什么"，不涉及"怎么做"。权限判断、工具过滤、以后为子 agent 裁剪工具集，都只需要操作这里的类型。

| 类型 / 函数 | 位置 | 说明 |
|---|---|---|
| `Effect` | `tools.py:11` | 副作用等级：`READ_ONLY` / `WRITES` / `NETWORK` / `DESTRUCTIVE`，权限策略的主要依据 |
| `ToolSpec(name, description, input_schema, effect, permission_key)` | `tools.py:19` | 工具规格，即发给模型的工具定义 + 副作用等级；`permission_key` 指明权限规则匹配哪个输入字段（文件工具是 `path`，`shell` 是 `command`） |
| `ToolCall(id, name, input)` | `tools.py:29` | 已通过解析和校验、准备执行的调用，`input` 一定是合法对象 |
| `ToolOutput(content, is_error)` | `tools.py:36` | 执行结果；`ToolOutput.error(msg)` 是构造错误结果的快捷方式 |
| `validate_input(schema, value)` | `tools.py:56` | JSON Schema 子集校验，返回错误列表 |

**`validate_input` 支持的关键字**：`type`（含联合类型）、`properties`、`required`、`additionalProperties: false`、`items`、`enum`。

一个细节：Python 里 `bool` 是 `int` 的子类，而 JSON 里布尔和数字是两种类型，所以校验时专门排除了 `True` 被当成 `integer` 的情况。

**为什么必须在 harness 里校验**：Anthropic 适配器开启了 `eager_input_streaming`，让大参数可以边生成边传输。代价是服务端不再校验工具输入，SDK 的容错解析器还可能返回被截断的对象。所以执行工具之前必须由 harness 自己校验。

### 3.4 `policy.py`：决策规则

**作用**：回答"能不能执行""该不该停""失败后等多久再试"。只做决定，不负责执行；需要询问用户时，由应用层通过端口去问。

| 类型 | 位置 | 说明 |
|---|---|---|
| `Decision` | `policy.py:14` | `ALLOW` / `DENY` / `ASK` |
| `PermissionRule(tool, pattern, decision)` | `policy.py:28` | 一条权限规则。`parse("shell(git status*)", decision)` 解析 `工具` 或 `工具(模式)` 写法；`*` 匹配任意工具；模式是 `fnmatch` 通配符，匹配调用的权限主体（见 `ToolSpec.permission_key`） |
| `PermissionPolicy` | `policy.py:77` | `evaluate(spec, call)` 返回决定和命中的规则，`decide` 只返回决定；`always_allow(name)` 记录用户的"[a]lways"选择 |
| `Usage(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)` | `policy.py:112` | 不可变的 token 计数，支持 `+`。`input_tokens` 是**输入总量**，两个缓存字段是其中从缓存读取 / 写入缓存的部分；派生 `uncached_input_tokens`、`cache_hit_rate` |
| `Budget(max_steps, max_output_tokens)` | `policy.py:139` | `exhausted(steps, usage)` 在步数或输出 token 达到上限时返回 `True` |
| `RetryPolicy(max_retries, base_delay_s, max_delay_s, jitter, max_retry_after_s)` | `policy.py:150` | `delay(attempt, retry_after, rand)`：指数退避（1s、2s、4s……封顶 30s）加 ±25% 抖动；服务端给了 `Retry-After` 时以它为下限（最多 60s）。随机数由调用方传入，因此是纯函数 |

**权限决策顺序**（`PermissionPolicy.evaluate`）：

1. `denied_tools` 黑名单 → `DENY`；
2. 命中任一 `deny` 规则 → `DENY`；
3. 命中任一 `ask` 规则 → `ASK`（可以让只读工具也需要确认，如 `read_file(.env*)`）；
4. 副作用等级在 `auto_allow` 中（默认 `READ_ONLY`），或用户选过"始终允许" → `ALLOW`；
5. 命中任一 `allow` 规则 → `ALLOW`；
6. 其余 → `ASK`。

**规则匹配的安全细节**：

- `allow` 规则**不匹配**含 shell 控制符（`;` `&` `|` `` ` `` `$(` `>` `<` 换行）的主体，所以 `shell(git status*)` 无法被扩展成 `git status; rm -rf x`；
- `deny` / `ask` 规则会匹配整条命令**以及**按 `&&`、`||`、`;`、`|` 拆开后的每一段，所以 `shell(rm *)` 能拦住 `echo hi && rm -rf build`。这只是尽力而为，真正的边界仍是工作区限制和审批；
- `permission_key` 为 `path` 时，主体会先做规范化（反斜杠转 `/`、去掉 `./`、折叠 `..`），所以 `src/../secrets.txt` 不会被 `write_file(src/*)` 放行。

默认行为：`READ_ONLY` 的工具（`read_file`、`list_dir`、`glob`、`grep`）自动放行；`WRITES` 的 `write_file`、`edit_file` 和 `DESTRUCTIVE` 的 `shell` 每次都要询问；单轮最多 50 次模型调用；可重试的模型错误最多重试 3 次。

### 3.5 `events.py`：停止原因、回合结果与领域事件

**作用**：把"发生了什么"建模成数据。应用层只负责发布，入站适配器负责订阅和渲染，这样同一个 loop 可以同时服务 CLI、Web 和日志。

**`StopReason`**（`events.py:16`）：统一各厂商的停止原因。

| 值 | 含义 | 来源举例 |
|---|---|---|
| `END_TURN` | 正常结束 | Anthropic `end_turn` / `stop_sequence`，DeepSeek `stop` |
| `TOOL_USE` | 请求执行工具 | `tool_use` / `tool_calls` |
| `MAX_TOKENS` | 输出被截断 | `max_tokens` / `model_context_window_exceeded` / `length` |
| `REFUSAL` | 模型拒答 | `refusal` / `content_filter` |
| `PAUSE` | 服务端暂停，可续跑 | `pause_turn` |
| `OTHER` | 无法识别 | — |

**`TurnOutcome`**（`events.py:25`）：一个回合最终怎么结束的。取值为 `DONE` / `MAX_TOKENS` / `REFUSAL` / `BUDGET_EXHAUSTED` / `CANCELLED` / `ERROR`。

**领域事件**：

| 事件 | 发布时机 |
|---|---|
| `TurnStarted(session_id, message_index)` | 用户消息追加之后、第一次模型调用之前；`message_index` 是这条用户消息在 Session 中的下标，回放时用它找到本回合的消息 |
| `ModelCallStarted(step, attempt, provider, model)` | 每次模型调用尝试开始；`step` 从 1 开始，`attempt` 为 0 表示首次尝试 |
| `ModelCallFinished(step, attempt, provider, model, stop_reason, usage, latency_ms, ttft_ms)` | 模型调用成功；`model` 取厂商报告的实际服务模型（Anthropic 拒答回退后可能变化），`ttft_ms` 是到第一个流式增量的时间，整个回复没有任何增量（只有工具调用）时为 `None` |
| `ModelCallFailed(step, attempt, provider, model, error, will_retry, latency_ms, ttft_ms)` | 模型调用抛出异常；`will_retry=True` 时后面紧跟 `ModelRetrying` |
| `TextDelta(text)` | 模型流式输出文本片段 |
| `ReasoningDelta(text)` | 模型流式输出思考片段 |
| `ToolCallStarted(call)` | 工具开始执行 |
| `ToolCallFinished(call, output, latency_ms)` | 工具执行完成（含失败） |
| `ToolCallDenied(call, reason, by)` | 用户拒绝或策略拒绝；`by` 为 `user` / `rule` / `policy`，规则拒绝时 `reason` 会写明是哪条规则 |
| `ToolCallInvalid(call_id, name, error)` | 工具没有执行：未知工具、参数无法解析或未通过 schema 校验 |
| `ApprovalRequested(call)` / `ApprovalResolved(call, allowed, always, latency_ms)` | 向用户请求审批 / 用户作答；`latency_ms` 是等待用户的时间 |
| `ModelRetrying(attempt, max_retries, delay_s, error, partial_output)` | 模型调用遇到可重试错误、即将重试；`partial_output=True` 表示失败的那次已经流式输出过内容，渲染端需要告诉用户这部分作废 |
| `Notice(message)` | 需要提示用户的信息（如拒答、会话保存失败） |
| `TurnFinished(outcome, steps, usage, detail, latency_ms)` | 回合结束，每个回合恰好发布一次 |

所有 `latency_ms` / `ttft_ms` 都由 loop 用注入的 `ClockPort` 测量，测试中用假时钟就能得到确定的数值。

### 3.5.1 `pricing.py`：单价与成本

`ModelPrice(input, output, cache_read, cache_write)`：美元 / 百万 token。`cost(usage)` = 未缓存输入 × `input` + 缓存读 × `cache_read` + 缓存写 × `cache_write` + 输出 × `output`；`cost_without_cache(usage)` 把所有输入按 `input` 计价，两者相减就是缓存省下的钱。厂商不单独收缓存写入费时（DeepSeek），`cache_write` 取 `input`。

### 3.5.2 `memory.py`：长期记忆（阶段 3a）

| 符号 | 说明 |
|---|---|
| `MemoryKind` | `preference` / `fact` / `episode` / `procedure`（程序性记忆：怎么做事） |
| `MemoryScope` | `user`（跟随用户）/ `workspace`（只在一个工作区可见，需要 `workspace_id`） |
| `MemoryStatus` | `active` / `superseded`（被新版本取代，`superseded_by` 指向它）/ `retracted`（软删除） |
| `Provenance` | `user` / `model` / `tool`：来源可信度 |
| `MemoryItem` | 冻结 dataclass，见 design.md §3.7；`valid_from`、`updated_at` 缺省等于 `created_at`；`is_live(now)` 可正常召回、`held_at(t)` 在有效时间 t 是否成立、`visible_to(user, workspace)` |
| `supersede(old, new, now)` | 返回 (已关闭的旧条目, 新条目)；旧条目的 `valid_to` = 新条目的 `valid_from`（新条目声称更早开始时取旧条目自己的起点，区间仍然合法）；要求同一所有者与作用域 |
| `retract` / `restore` / `touch` | 软删除 / 恢复 / 记录使用时间；已被取代的历史不能撤回 |
| `lineage(items, id)` | 沿 `superseded_by` 双向求连通分量，按 `created_at` 排序；`history` 和 `purge` 都用它 |
| `query_terms(text, cjk=True)` | 关键词通道的查询词：英文词（≥ 2 字符，去停用词，`3.12` / `E1234` / `foo-bar` 保持整体）+ 中文连续片段的重叠二字组；`cjk=False`（3c，有向量时）只保留前者 |
| `linear_fuse(scores, weights)`（3c） | 每个通道的原始分数在本次查询内 min-max 归一化后加权求和；只用于和 RRF 对比 |
| `rrf_fuse(ranked, k=60, weights=None)` | `score(d) = Σ w_c / (k + rank_c(d))`；同一通道内重复只算最好的名次；权重为 0 的通道被忽略（消融用）；结果按分数降序、id 升序 |
| `decay(item, now, half_life_days)` | 从 `max(updated_at, last_used_at)` 起按半衰期指数衰减 |
| `RankingConfig` / `rerank(item, fused, now, cfg)` | `fused × (floor_d + (1-floor_d)·decay) × (floor_i + (1-floor_i)·importance) × (1 + w·ln(1+use_count))`，默认半衰期 30 天、两个下限 0.5、`w = 0.1` |
| `use_count`（3b） | 被召回次数；`touch` 加一 |
| `merge(olds, new, now)`（3b） | 至少两条、不重复；每条旧记忆都 `supersede` 到 `new`。调用方把 `new.valid_from` 设为旧记忆中最早的起点，旧记忆的有效区间因此为空，时间点查询只会命中合并后的那条 |
| `term_overlap(a, b)` / `similar_groups(items, threshold=0.5)`（3b） | 查询词集合的 Jaccard；只在同一用户、同 kind、同作用域、同工作区的 active 记忆之间连边，并查集求连通分量，返回 ≥ 2 条的组 |

### 3.5.3 `privacy.py`：隐私规则（阶段 3b）

| 符号 | 说明 |
|---|---|
| `PrivacyAction` | `reject` / `redact` / `off` |
| `PrivacyRule(name, pattern, action)` | 正则（忽略大小写），构造时编译，非法正则抛 `ValueError` |
| `DEFAULT_PRIVACY_RULES` | reject：`private_key`、`api_key`（`sk-…` 等）、`aws_key`、`github_token`、`password`（"password / token / api key / 密码 / 口令 / 密钥 是 / : …"）；redact：`cn_id_card`、`cn_phone`、`bank_card`、`email` |
| `screen(text, rules)` | 先看 reject 规则（命中则返回空文本与规则名），否则按顺序把 redact 命中替换为 `[规则名]` |
| `effective_rules(defaults, overrides)` | 同名覆盖，`off` 删除 |

### 3.5.4 `plan.py`：任务计划（阶段 4）

| 符号 | 说明 |
|---|---|
| `TODO_TOOL = "todo_write"` | 规划工具名 |
| `PlanStatus` | `pending` / `in_progress` / `done`；`STATUS_ALIASES` 接受 `completed` / `complete` 为 `done` |
| `PlanItem(content, status)` | 一项计划 |
| `parse_plan(items)` | 校验：列表、最多 30 项、内容非空且不超过 300 字符、状态合法、最多一项 in_progress；错误信息直接给模型看 |
| `render_plan(plan)` / `plan_progress(plan)` / `is_finished(plan)` | `[x] / [>] / [ ]` 清单、`"2/5 done"`、是否全部完成 |
| `latest_plan(messages) -> PlanState(plan, message_index, steps_since) | None` | 最后一次结果不是错误的 `todo_write` 调用的输入；`steps_since` 为之后的助手消息数 |

### 3.5.5 `delegation.py`：委派规则（阶段 6）

| 符号 | 说明 |
|---|---|
| `SPAWN_TOOL = "spawn_agent"`、`NEVER_DELEGATED` | 委派工具名；永远不交给子 agent 的工具（`todo_write`、`remember`、`forget`、`recall`、`spawn_agent`） |
| `AgentRole(name, description, prompt, tools=None, effects=None, max_steps=20)` | 角色模板；`admits(name, effect)` 判断一个父工具能否给这个角色 |
| `DEFAULT_ROLES` | `explorer`（只读，20 步）、`worker`（全部工具，30 步）、`reviewer`（只读 + 评审提示，20 步） |
| `DelegationLimits(max_depth=1, max_concurrent=4, max_steps=30)` | 嵌套深度、每个 agent 同时运行的子 agent 数、子 agent 步数硬上限；构造时校验 |
| `DelegationError` | 子 agent 无法启动（越权工具、没有可用工具、预算用尽、步数 < 1），运行器把它变成错误结果 |
| `child_tools(role, available, requested=None) -> frozenset[str]` | 角色过滤 ∩ 父工具；`requested` 只能收窄，越界报错 |
| `child_budget(parent, spent, role, limits, requested_steps=None, parallel=1) -> Budget` | 步数取请求（缺省角色值）并封顶；父预算有输出 token 上限时按 `(上限 - 已用) // parallel` 切份 |
| `describe_roles(roles)` | 按名字排序的一行一个角色，进 `spawn_agent` 的工具描述（字节稳定） |

`policy.py` 新增 `PermissionPolicy.allowed_tools`（白名单，名单外 DENY）、`narrowed(tools)`、`at_least_as_strict(a, b)`；`tools.py` 的 `ToolOutput` 新增 `usage`（工具自己花的模型用量，只给 loop 记账，不进会话）；`events.py` 新增 `SubagentEvent(call_id, agent_id, role, depth, event)` 与 `innermost()`。

### 3.6 `domain/__init__.py`

统一导出以上所有类型，外部使用 `from tracecode.domain import ...` 即可。

---

## 4. 应用层 application/

**职责**：把领域对象编排成用例。它知道"一个回合该怎么跑"，但不知道背后是 Claude 还是 DeepSeek，也不知道工具结果显示在终端还是网页上。

**设计约束**：不 import 适配层和任何厂商 SDK，所有外部交互都通过 `ports.py` 里的接口完成。

### 4.1 `ports.py`：端口与数据传输类型

**作用**：应用层对外部世界提出的"需求清单"。接口由应用层定义，适配层负责实现（依赖倒置）。接口用 `typing.Protocol` 定义，实现方不需要继承，只要形状对上就能用（鸭子类型）。

**模型相关**

| 类型 | 位置 | 说明 |
|---|---|---|
| `ModelRequest(system, messages, tools)` | `ports.py:27` | 一次模型调用的完整输入，全部是领域类型 |
| `ModelResponse(message, stop_reason, usage, detail, model)` | `ports.py:37` | 一次模型调用的完整输出；`detail` 存放附加信息（如拒答类别）；`model` 是厂商报告的实际服务模型，未知时为空串 |
| `ModelCompleted(response)` | `ports.py:46` | 流的终止事件 |
| `ModelEvent` | — | `TextDelta \| ReasoningDelta \| ModelCompleted` |
| `LLMError(message, retryable, retry_after)` | `ports.py:53` | 适配器把各厂商的异常统一转换成它；`retryable=True` 时 loop 会自动重试，`retry_after` 是服务端要求的最短等待秒数 |
| `LLMPort` | `ports.py:64` | `name`（provider 名，与 `Message.origin` 对应）、`model`、`stream(request)` |

**`LLMPort.stream` 的约定**：先产出若干增量事件，**最后一个事件必须是 `ModelCompleted`**。loop 依赖这条约定，适配器没有遵守时，loop 会抛出 `RuntimeError`。

**工具相关**

| 类型 | 位置 | 说明 |
|---|---|---|
| `ToolContext(call_id, session_id)` | `ports.py:77` | 执行工具时附带的上下文 |
| `ToolPort` | `ports.py:83` | `spec: ToolSpec` + `async run(input, ctx) -> ToolOutput` |

**交互相关**

| 类型 | 位置 | 说明 |
|---|---|---|
| `ApprovalAnswer` | `ports.py:92` | `ALLOW_ONCE` / `ALLOW_ALWAYS` / `DENY` |
| `ApprovalPort` | `ports.py:98` | `async ask(call, spec) -> ApprovalAnswer` |
| `EventSinkPort` | `ports.py:105` | `publish(event)` |
| `NullSink` | `ports.py:109` | 丢弃所有事件的空实现，作为默认值 |
| `FanoutSink(*sinks)` | `ports.py:114` | 把每个事件依次交给多个 sink。某个 sink 抛异常时吞掉异常、向其余 sink 发**一次** `Notice`，之后继续给它投递事件——观测出错不能打断回合 |

**时钟**

| 类型 | 位置 | 说明 |
|---|---|---|
| `ClockPort` | `ports.py:143` | `monotonic()`：单调时钟秒数，只用于求差；`wall()`：Unix 时间戳秒数，用于 span 起始时间 |
| `SystemClock` | `ports.py:153` | 默认实现（`time.monotonic` / `time.time`）。和 `asyncio.sleep` 一样只依赖标准库，所以放在应用层作为默认值 |

**会话存储**

| 类型 | 位置 | 说明 |
|---|---|---|
| `SessionRepositoryPort` | `ports.py:177` | `sync(session)`：把尚未保存的消息追加写入，**幂等**；`load(id)`：按 id 或唯一前缀加载；`list_sessions(limit)`：按最近更新排序 |
| `SessionSummary(id, created_at, updated_at, message_count, title)` | `ports.py:165` | 会话列表的一行；`title` 是第一条用户输入的缩写 |
| `SessionNotFoundError` | `ports.py:173` | id 不存在、前缀有歧义或 id 非法时抛出 |

**阶段 3a 新增**：

| 符号 | 说明 |
|---|---|
| `InjectedContext(source, text, item_ids)` / `ContextProviderPort.provide(session, user_text)` | 回合开始时给 user 消息追加上下文；返回 `None` 表示本回合没有可加的内容 |
| `MemoryQuery(user_id, workspace_id, text, now, vector, top_n, as_of, kinds)` | `as_of=None` 只查 `active` 且未过 TTL 的条目；给定 `as_of` 按有效时间回溯（含 `superseded`，不含 `retracted`） |
| `MemoryHits(ranked, items)` | `ranked` 是 `{"bm25": [...], "vector": [...]}`，每个通道最好的在前；`items` 含所有出现过的 id |
| `MemoryStorePort` | `upsert(item, vector)`、`supersede(user, old_id, new, now, vector)`（原子）、`retract` / `restore`、`purge(user, id)`（物理删除整条谱系）、`purge_all(user, workspace?)`、`get`、`history`、`list_by_scope`、`search`、`mark_used`；每个方法都带 `user_id`，别人的 id 与不存在的 id 表现相同 |
| `MemoryNotFoundError` | id 不存在或不属于该用户 |
| `EmbeddingPort` | `name`（模型名，不同模型的向量不可比较）、`dim`、`embed(texts)` |
| `MemoryStorePort.merge(user, old_ids, new, now, vector)`（3b） | 原子地写入 `new` 并让所有旧记忆 superseded；任何一条不存在 / 非 active / `new.id` 已存在时整体失败 |
| `TurnObserverPort`（3b） | `turn_finished(session, start_index, result)`：回合正常返回后同步调用，必须立即返回；`drain()`：退出前完成后台工作 |

`sync` 的设计与 Session 的"只追加"一致：仓储只需记住每个会话已经写了多少条，每次把新增部分追加到末尾，不需要感知 loop 在哪一步追加了什么（包括 `close_pending` 补写的错误结果）。

### 4.2 `agent_loop.py`：核心用例 `AgentLoop`

**作用**：实现 agent 主循环，也就是整个 harness 的心脏。

**构造参数**（`agent_loop.py:72`）：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `llm` | 必填 | `LLMPort` 实现 |
| `registry` | 必填 | `ToolRegistry` |
| `context` | `ContextBuilder(registry)` | 请求组装器 |
| `policy` | `PermissionPolicy()` | 权限策略 |
| `approval` | `_DenyAll()` | **默认全部拒绝**：没有接入审批端口时，需要审批的工具一律不执行（安全的默认值） |
| `events` | `NullSink()` | 事件输出 |
| `budget` | `Budget()` | 预算 |
| `retry` | `RetryPolicy()` | 模型调用的重试策略 |
| `store` | `None` | `SessionRepositoryPort`；为空时不持久化 |
| `sleep` / `rng` | `asyncio.sleep` / `random.random` | 重试等待与抖动的随机源，测试时注入假实现，不用真的等 |
| `clock` | `SystemClock()` | 计时用的 `ClockPort`；测试中传 `ManualClock`（可配合 `sleep=clock.sleep`，让退避等待也推进假时钟） |

**`run_turn(session, user_input)`**（`agent_loop.py:103`）的主流程：

1. 追加用户消息，发布 `TurnStarted`；
2. 循环：保存会话 → 检查预算 → 调用模型（含重试） → 根据停止原因分支处理；
3. 返回 `TurnFinished`；无论以何种方式退出，`finally` 都会再保存一次。

各停止原因的处理：

| 停止原因 | 是否追加助手消息 | 后续动作 | 回合结果 |
|---|---|---|---|
| `REFUSAL` | **否**：丢弃可能不完整的拒答输出 | 发布 `Notice` | `REFUSAL` |
| `PAUSE` | 是 | 继续循环 | — |
| `MAX_TOKENS` | 是 | `close_pending`：截断的工具输入不执行，写入错误结果 | `MAX_TOKENS` |
| 其他，且无工具调用 | 是 | — | `DONE` |
| 其他，且有工具调用 | 是 | 执行工具，追加结果，继续循环 | — |

异常处理：

- `asyncio.CancelledError`：补齐悬挂调用，发布 `CANCELLED`，然后**重新抛出**（遵守 asyncio 的取消语义）；
- 其他异常：补齐悬挂调用，发布 `ERROR`，然后重新抛出。重试用尽或不可重试的 `LLMError` 由上层的 `repl.run_once` 捕获并提示用户。

**重试**（`_call_model`）：

- 只重试 `retryable=True` 的 `LLMError`（限流、5xx、连接错误），最多 `RetryPolicy.max_retries` 次；4xx 等不可重试的错误立即抛出；
- 失败的那次调用**不会写入 Session**，所以重发同一个请求是安全的，历史里不会出现重复回复；
- 失败前已经流式输出的文本无法收回，因此 `ModelRetrying.partial_output` 会告诉渲染端"上面那段作废"；
- 两个适配器创建 SDK 客户端时都设置了 `max_retries=0`：重试统一由应用层负责，每次重试都会发出事件、可观测，也避免 SDK 重试与 loop 重试叠加成 3×4 次请求。

**计时**：每次模型调用尝试都发布 `ModelCallStarted` 和 `ModelCallFinished` / `ModelCallFailed`（失败的尝试也有记录，"错在哪"才查得到）；工具执行、审批等待、整个回合都测量耗时。loop 只发事件，不关心谁在消费。

**持久化**（`_persist`）：每一步开始前和回合结束时调用 `store.sync(session)`。保存失败只发布一次 `Notice`，回合继续执行。保存是尽力而为，不能因为磁盘问题中断用户的任务。

**私有方法**：

| 方法 | 位置 | 说明 |
|---|---|---|
| `_call_model` | `agent_loop.py:161` | 组装请求、消费流、转发增量事件、记录 TTFT 与耗时、取出最终响应；可重试错误按 `RetryPolicy` 退避重发 |
| `_persist` | `agent_loop.py:202` | 调用仓储 `sync`，异常转成一次性 `Notice` |
| `_run_tools` | `agent_loop.py:212` | 串行准备 → `asyncio.gather` 并发执行（各自计时）→ 按原始顺序合并成一条 user 消息 |
| `_prepare` | `agent_loop.py:244` | 依次检查：工具是否存在 → 输入能否解析 → schema 校验 → 权限决策（必要时审批）。任何一步失败都生成错误结果，**不会执行工具**；被规则拒绝时错误信息写明规则。校验失败发布 `ToolCallInvalid`，审批前后发布 `ApprovalRequested` / `ApprovalResolved` |
| `_finish` | `agent_loop.py:276` | 发布 `TurnFinished`（含回合耗时；拒答时先发 `Notice`） |

**"错误也是结果"原则**：未知工具、参数不合法、用户拒绝、工具抛异常，都会转成 `is_error=True` 的工具结果交还给模型，让模型自己修正，loop 不会因为工具出错而崩溃。

### 4.3 `registry.py`：工具注册表

**作用**：管理当前可用的工具集合。

| 方法 | 说明 |
|---|---|
| `register(tool)` | 注册工具，名称重复时抛出 `ValueError` |
| `get(name)` | 按名称查找，找不到返回 `None` |
| `specs()` | 返回**按名称排序**的工具规格 |

排序是为了让每次请求的工具列表字节完全一致。工具定义位于提示词缓存前缀的最前面，顺序一变，整个缓存都会失效。

### 4.4 `context.py`：上下文组装

**作用**：把 Session 和工具集合组装成 `ModelRequest`。

- `DEFAULT_SYSTEM_PROMPT`：默认的 system prompt，描述 agent 的身份和工作方式；`PLANNING_NOTE` / `COMPACTION_NOTE`（阶段 4）按开关追加的静态说明。
- `ContextBuilder.build(session)`：system prompt 在构造时就固定下来；时间戳、请求 ID 之类的易变内容**不能**放进去，否则每次请求都无法命中缓存。消息部分取 `context_messages(session)`。
- `context_messages(session)`（阶段 4）：没有检查点时就是全部消息；有检查点时 = `<compacted-context>` 摘要块 + 切点之后的消息，切点处是用户提示时把摘要并进那条消息（角色保持交替）。
- `system_reminder(text)` / `format_summary(checkpoint)`：两种标签的格式化。
- 估算（阶段 4）：`estimate_tokens(text)`（ASCII 约 4 字符 / token，其余 1 字符 / token）、`estimate_message_tokens`、`estimate_messages_tokens`、`estimate_tools_tokens`、`estimate_request_tokens`。

易变内容（记忆、提醒）不在这里临时拼接，而是在消息入库前追加（ADR 21），这里只负责"历史 → 视图"。

### 4.5 `tracing.py`：Trace 模型与 Tracer

**数据模型**：

| 类型 | 说明 |
|---|---|
| `Span(trace_id, span_id, parent_span_id, name, start_time, duration_ms, status, attributes, events)` | `start_time` 为 Unix 秒；`status` 为 `ok` / `error`；`attributes` 是扁平的键值（token、模型、停止原因……）；`events` 是 span 内的瞬时事件（`retry`、`notice`） |
| `SpanEvent(name, time, attributes)` | span 内事件 |
| `Trace(trace_id, session_id, spans)` | 一个回合；`spans[0]` 是根 span，其余按开始时间排序；`children(name)` 过滤子 span |
| `TraceExporterPort` | `export(trace)`：回合结束时调用一次 |
| `TraceStorePort` | 在导出之外加 `load(session_id) -> list[Trace]`，供 `/stats` 读取 |

**span 层级**：trace = 回合。

```
turn                          session_id, message_index, outcome, steps, 四项 token
├── model_call   step/attempt 每次尝试一个；失败的尝试 status=error，并带 error、will_retry；
│                压缩后的第一次带 after_compaction=True（阶段 4）
├── context      每个 context provider 一个（阶段 3a）
├── compaction   reason, tokens_before/after, upto, summarized, kept, summary_chars, mode, model,
│                四项 token, cache_invalidated（阶段 4）
├── approval     tool, allowed 等待用户的时长
└── tool_call    tool, step, outcome = ok | error | denied | invalid；denied / invalid 为 0 时长；
                 hook 替换过输出时带 raw_chars（阶段 4）
```

根事件：`retry`、`notice`、`reminder(source, chars, step)`（阶段 4）。回合之外的 `/compact` 生成根为 `compaction` 的单 span trace（`COMPACTION` 常量）。

所有子 span 的父节点都是 `turn`；工具 span 用 `step` 属性指明是哪一步模型调用请求的。`Tracer(parent_span_id=...)` 会把根 span 挂到外部 span 下面，为阶段 6 的子 agent 预留（子 agent 的回合嵌套在父 agent 的 tool_call 下）。

**`Tracer`** 是一个普通的 `EventSinkPort`：

- `TurnStarted` 开 trace 和根 span；`ModelCallStarted` / `ApprovalRequested` / `ToolCallStarted` 开子 span，对应的 Finished / Failed / Resolved 事件关闭它们，耗时优先取事件里 loop 测得的 `latency_ms`；
- `ToolCallDenied` / `ToolCallInvalid` 生成 0 时长的 tool_call span；`ModelRetrying` / `Notice` 记为根 span 的事件；
- `TurnFinished` 关闭根 span；仍然打开的子 span（取消、harness 异常时）标为 `error: unfinished`；然后把 Trace 交给每个导出器。某个导出器失败时，其他导出器照常执行，最后抛出第一个异常，由 `FanoutSink` 转成一次 `Notice`；
- 不在任何回合内的事件直接忽略。

### 4.5.1 `agent_loop.py` 的上下文注入（阶段 3a）

`AgentLoop(context_providers=[...])`。`run_turn` 先发布 `TurnStarted`，再由 `_with_context` 依次调用各 provider，每个 provider 发布一个带耗时的 `ContextInjected`；返回的文本作为额外的 `TextBlock` 追加在用户原话**之后**，然后才把这条 user 消息写进 Session。provider 抛异常时发布带 `error` 的 `ContextInjected` 和一条 `Notice`，回合照常进行。`Tracer` 把 `ContextInjected` 记成 `context` span（起点前移 `latency_ms`，与回合起点对齐）。

### 4.5.2 `agent_loop.py` 的回合观察者（阶段 3b → 阶段 4 并入 hook）

阶段 3b 的 `AgentLoop(turn_observers=[...])` 已由阶段 4 的 `AgentLoop(hooks=[...])` 取代：`run_turn` 记下回合起点 `len(session)`，执行 `_run_turn`，**正常返回后**调用 `HookPipeline.turn_end(session, start, result)`；取消和异常直接向上抛，不通知。`AgentLoop.drain()` 调用 `HookPipeline.drain()`。

### 4.5.4 `agent_loop.py` 的上下文管理（阶段 4）

新增构造参数：`hooks`、`reminders`、`compactor`、`context_window`、`simulate_window`。

| 方法 | 说明 |
|---|---|
| `estimate_next_request(session, request=None)` | 上一次成功调用（同一会话、同一检查点数）的 `input + output` + 之后追加消息的估算（第一条是那次的回复，已由 output 计入，跳过）；没有测量时整段估算 |
| `_next_request(session, turn)` | 构建请求；超过阈值则 `_compact("auto")` 后重建；本回合自动压缩失败过就不再尝试；最后过 `before_model` hook |
| `_compact(session, turn, reason, estimate, request)` | `choose_cut` → `CompactionStarted` → `Compactor.compact` → `add_checkpoint` → 清掉该会话的测量 → `ContextCompacted`；总结用量计入 `turn.usage`；失败发布带 `error` 的 `ContextCompacted` 并返回 None |
| `compact(session, reason="manual")` | 公开入口（`/compact`），之后立即保存会话 |
| `_with_reminders(session, message, step)` | 在消息入库前追加提醒块；某个提醒源抛异常只提示一次 |

`_call_model(session, request, step)` 不再自己构建请求；`simulate_window` 时，若服务端报告的输入超过窗口，发布 `ModelCallFailed`（`will_retry=False`）并抛 `LLMError(context_overflow=True)`，这次调用的用量不计入（与真实服务端拒绝一致）。回合主循环捕获 `context_overflow`：本步第一次 → 压缩后 `continue` 重做；否则 `_finish(CONTEXT_OVERFLOW)`（附带一条 `Notice`）。

`_prepare(block, session)` 现在为每个通过校验的调用计算 `decided_by`（`rule` / `auto` / `always` / `policy` / `user`），构造 `ToolCheck` 交给 `before_tool`；拒绝优先于 hook 拦截，hook 拦截发布 `ToolCallDenied(by="hook")`。执行后先过 `after_tool`，再发布 `ToolCallFinished(..., raw_chars)`。

### 4.5.5 `compactor.py`、`hooks.py`、`reminders.py`（阶段 4）

| 符号 | 说明 |
|---|---|
| `CompactionConfig` | `threshold=0.75`、`keep_recent=0.15`、`keep_recent_tokens=8000`（窗口未知时）、`summary_words=600`、`summary_reserve_tokens=4000`、`transcript_share=0.5` |
| `choose_cut(session, keep_tokens)` | 最新检查点之后、尾部估算不超过 `keep_tokens` 的最靠前合法切点；无可折叠内容时 None |
| `Compactor(llm, config).compact(session, request, upto, window, retry, sleep, rng) -> Compaction` | 同前缀模式 / 转写模式（见 design.md §4.7）；可重试错误按 `RetryPolicy` 重试；空摘要抛 `CompactionError(usage)` |
| `render_transcript(session, upto, result_chars)` / `finalize_summary(text, session, upto)` | 转写渲染；追加最后一条用户请求原文与未完成计划 |
| `Hook` / `HookPipeline` / `ToolCheck` | 见 design.md §4.7；`HookPipeline.before_tool` 返回第一个拦截者的 `(hook 名, 理由)` |
| `ToolOutputOffloader(store, OffloadConfig(threshold_chars=12000, head_chars=2500, tail_chars=1500))` | `after_tool`：`spec.offload` 且超过阈值 → `store.save` + `preview(content, path, config)` |
| `ReminderContext(session, step, max_steps)` / `ReminderPort` | 提醒源接口 |
| `BudgetReminder(warn_at=3)` | 剩 `warn_at` 步与最后一步各提醒一次 |
| `PlanReminder(stale_after=8, nudge_after=6)` | 新提示时展示未完成计划；每 `stale_after` 步未更新提醒一次；第 `nudge_after` 步仍无计划时建议写一个 |

### 4.5.3 `tracing.py` 的独立 trace（阶段 3b）

`Tracer.standalone(name, session_id, **attributes) -> TraceBuilder`：根 span 继承 tracer 的公共属性和 `parent_span_id`；`with builder.span(name, **attrs) as span:` 计时（异常时标 error 并记录）；`builder.event(name, **attrs)` 记根事件；`builder.finish(status, **attrs)` 关闭根 span 并交给 tracer 的导出器（导出失败向上抛）。状态全在 builder 里，可以与回合并发。常量 `MEMORY_UPDATE = "memory_update"`、`CONSOLIDATION = "memory_consolidation"`。

### 4.6 `trace_analysis.py`：统计与回放

纯函数，不做 IO：

| 符号 | 说明 |
|---|---|
| `find_price(prices, model)` | 先精确匹配，再忽略大小写，再取模型名能匹配上的最长前缀（`claude-opus-5-5-fast` → `claude-opus-5-5`） |
| `turn_stats(trace, prices) -> TurnStats` | 步数、回合 TTFT（回合开始到第一个流式增量）、总耗时、模型耗时、工具耗时（并发工具取时间并集）、审批等待、四项 token、估算成本与无缓存成本、工具调用数 / 错误数（执行出错 + 无效调用）/ 拒绝数、审批次数 / 拒绝数、重试次数；有 token 但找不到单价时成本为 `None`，不会算成 0 |
| `summarize(traces, prices) -> Report` | 汇总多个回合；`Report` 提供总用量、总成本、工具错误率、拒绝率、审批拒绝率、`cache_by_step()`（按回合内的步序号统计缓存命中率，用来验证"第 2 步起命中缓存"）、`unpriced_models` |
| `split_traces(traces)`（3b） | `(回合 trace, 记忆维护 trace)`，各自按时间排序；`summarize` 与 `replay` 都用它，记忆维护不会被当成回合 |
| `upkeep_stats(trace, prices) -> UpkeepStats`（3b） | 一次记忆维护：kind、耗时、状态、对应的 `message_index`、用量、成本（按每个 LLM span 的模型计价）、候选 / 丢弃 / add / update / delete / noop / merged 数；`Report.upkeep`、`upkeep_usage`、`upkeep_cost` |
| `build_upkeep_timeline(trace)`（3b） | 审计用时间线：每次 LLM 调用（模型、token）、每条被丢弃的候选与原因、每个判定（操作、`target -> 新 id`、内容、理由、错误）、合并结果、汇总 |
| `TurnStats.context_ms / context_items / context_chars` | 阶段 3a：context provider 的耗时、注入条数与字符数 |
| `build_timeline(trace, messages) -> list[TimelineEntry]` | 把 span 和会话消息合成一条时间线：用户输入（只显示第一个文本块，即用户原话）、context 注入（ids 与字符数）、每次模型调用（停止原因、TTFT、token、回复文本、请求的工具）、重试、审批、工具调用（输入与结果）、回合结束。成功的模型调用按顺序对应本回合的助手消息（拒答不进历史，所以跳过）；工具按 call id 对应 |

### 4.7 `memory_service.py`：记忆用例（阶段 3a，3b 扩展）

阶段 3b 新增：`MemoryConfig.episode_ttl_days`（默认 30，`episode` 写入时自动设 `expires_at`）；构造参数 `privacy`（默认 `DEFAULT_PRIVACY_RULES`），所有写入先 `screen`，reject 抛 `MemoryRejectedError(rules)`（`MemoryInvariantError` 的子类，工具因此返回错误结果），redact 存脱敏文本；`merge_memories(ids, content)`（同 kind 同作用域，重要度取最大、`valid_from` 取最早、来源 `model`）；`sweep_sensitive() -> SweepReport(purged, rewritten)`；`memory_system_note(automatic)` 生成追加到 system prompt 的静态说明。


| 符号 | 说明 |
|---|---|
| `MemoryConfig(inject, top_k=5, candidates=20, ranking, channel_weights, episode_ttl_days, fusion, hybrid_keywords, profile_k)` | `inject=False` 关闭自动注入；`channel_weights` 是消融开关（如 `{"bm25": 1, "vector": 0}`）；3c：`fusion="rrf" \| "linear"`、`hybrid_keywords="exact" \| "all"`（有向量时关键词通道的查询词）、`profile_k=5`（常驻档案条数，0 关闭） |
| `MemoryService.profile(exclude)`（3c） | 当前作用域内最重要的 `profile_k` 条有效偏好 / 程序性记忆（重要度、使用次数、更新时间） |
| `MemoryService(store, user_id, workspace_id, clock, embedder, config, new_id, notify)` | 绑定一个所有者。`remember`（`procedure` 默认工作区作用域；没有当前工作区时拒绝）、`revise(old_id, content)`（新版本继承 kind / scope / importance）、`forget`（软删除）、`restore`、`purge` / `purge_all(workspace_only)`（物理删除）、`recall(query, limit, kinds, as_of, exclude)` → `list[Recalled(item, score, channels)]`、`get` / `resolve(id 或 ≥4 位唯一前缀)` / `history` / `list` / `mark_used` / `reindex`。embedding 失败时本次只走关键词，`notify` 只在"变为不可用"和"恢复"时各提示一次 |
| `MemoryContextProvider(service)` | `source = "memory"`；召回 top-k，再补上档案（3c），跳过 `injected_ids(session)`（本会话 user 消息里 `<memory>` 块中已有的 `[mem:<id>]`），标记使用时间，返回 `format_memory_block` 生成的块 |
| `describe(item)` / `format_memory_block(items)` | 每条一行 `[mem:id] kind (this workspace, since 日期): 内容`；块以空行开头（DeepSeek 适配器拼接文本块时不加分隔符），说明"可能过时、以用户当前消息为准" |

### 4.8 `memory_curator.py`：自动维护（阶段 3b）

| 符号 | 说明 |
|---|---|
| `CuratorConfig` | `extract`、`min_importance=0.3`、`neighbours=5`、`min_prompt_chars=4`、`transcript_chars=8000`、`message_chars=2000`、`consolidate_every=20`（0 = 只在命令触发）、`group_threshold=0.5`、`max_groups=5`、`drain_timeout_s=60` |
| `MemoryCurator(memory, llm, config, tracer, notify)` | 继承 `Hook`（阶段 4）：`turn_end` 调用 `turn_finished`；`turn_finished`：只处理 DONE / MAX_TOKENS / BUDGET_EXHAUSTED，复制回合消息入队，按需启动 worker；`drain`：等待队列清空（超时则提示）后停止 worker；`update_from_turn(session_id, turn, message_index) -> UpdateReport`、`consolidate() -> ConsolidationReport` 也可直接调用；`reports` 保留最近 20 次结果 |
| `render_turn(messages)` | `USER:`（第一个文本块，即用户原话）/ `ASSISTANT:` 文本 / `ASSISTANT used tools: 名字`；跳过工具结果消息；单条与总长截断（保留结尾） |
| `EXTRACT_SYSTEM` / `DECIDE_SYSTEM` / `CONSOLIDATE_SYSTEM` | 三个提示词；输出 JSON，用 `validate_input` 按条校验，格式错误的条目单独丢弃 |
| `parse_json_object(text)` | 容忍代码块围栏和前后的说明文字，取第一个 `{` 到最后一个 `}` |
| `complete(llm, request)` | 消费流，返回 `ModelResponse` |
| `UpdateReport` / `Outcome` / `ConsolidationReport` | 候选、丢弃（内容, 原因）、每个候选的结果（操作、理由、写入的 id、target、错误）、用量；`writes` 计数用于触发合并 |

判定的应用规则：没有邻居 → ADD；没有返回判定 → ADD；target 先去掉 `[`、`]`、`mem:`；UPDATE 的 target 不在邻居中 → ADD，DELETE 的 → NOOP，NOOP 的 → 忽略 target；写入失败（隐私拒绝、状态不合法）记为该结果的 `error`。

---

### 4.9 `conversation.py`：服务化用例（阶段 5）

| 符号 | 说明 |
|---|---|
| `AgentFactory` | `(owner, session_id, events, approval) -> AgentLoop`，由组装根提供，每回合调用一次 |
| `ConversationService(sessions, agents, locks=, limiter=None)` | `create_session(owner)`、`list_sessions(owner)`、`read_session(owner, id)`（只读、只认完整 id）、`open_turn(owner, id) -> TurnSlot`。`open_turn` 依次做：id 校验 → 限流（`RateLimitedError`）→ 加锁（`SessionBusyError`）→ 加载（`SessionNotFoundError`，失败时释放锁） |
| `TurnSlot` | 持有锁的已加载会话。`run(prompt, events, approval)` 组装 loop 并运行回合，同时监视 `lease.lost`（置位即取消回合并抛 `SessionLockLostError`），结束时一定释放锁；也可以 `async with` 或 `release()` 放弃 |
| `session_lock_key` / `rate_limit_key` | `session:<tenant>:<user>:<id>` / `user:<tenant>:<user>` |

新增端口与错误（`ports.py`）：`SessionStorePort.for_owner`、`OwnedSessionRepositoryPort`（`create`、`read_messages`）、`SessionLockPort` / `LeasePort`、`RateLimiterPort` / `RateDecision`、`SessionBusyError`、`SessionLockLostError`、`RateLimitedError(retry_after_s)`。`domain/identity.py` 的 `Principal` 在构造时校验 id，`key` 为 `tenant:user`。

`context.estimate_tokens` 改为 C 实现（`isascii` / `encode("ascii", "ignore")`），结果与原来的逐字符实现完全相同，原因见压测报告。

### 4.10 `subagent.py`：子 agent（阶段 6）

| 符号 | 说明 |
|---|---|
| `SubagentRunner(llm, tools, *, policy, approval, events, budget, roles, limits, system_suffix, hooks, reminders, compactor, context_window, simulate_window, retry, clock, sleep, make_tool, depth)` | 一个 agent 的子 agent 启动器。`tools` 是父 agent 的工具（不含它自己的 `spawn_agent`）；`make_tool(runner)` 构造 `spawn_agent`（工具类在适配层），深度允许时给子 agent 一个；`hooks` / `reminders` 是子 agent 用的（组装根传外置 + 审计、`BudgetReminder`） |
| `SubagentRunner.run(task, role, ctx, *, tools=None, max_steps=None) -> ToolOutput` | 校验角色 / 任务 / 工具 / 预算（失败 → 错误结果），占用并发槽，新建 `Session` + 裁剪的 `ToolRegistry` + `narrowed` 策略 + `SerialApproval` + 包装事件的 sink，`AgentLoop.run_turn`；返回头部 + 最后一条助手文本，`usage` = 子回合用量。`LLMError` 与其他异常 → 错误结果；取消向上传播 |
| `SerialApproval(inner, lock)` | 同一棵 agent 树共用一把锁，审批一次一个 |
| `SUBAGENT_SYSTEM_PROMPT` / `DELEGATION_NOTE` | 子 agent 的 system prompt 开头；主 agent system prompt 的委派说明 |

`agent_loop.py`：`ToolContext` 新增 `turn_usage`（本回合截至本步之前的用量）与 `parallel`（本步同名工具的并发数）；工具结果的 `usage` 在本步结束后加进回合用量。`tracing.py`：`SUBAGENT` span、`Tracer(root_name=...)`、`SubagentEvent` 的路由与合并，`Trace.children()`（只含本 agent）/ `descendants()` / `subagents()` / `subtree(span)`。`trace_analysis.py`：`TurnStats.subagents`（递归）、`subagent_usage / subagent_cost / subagent_ms / subagent_count`、`all_model_calls()`，`cost` 含子 agent；时间线每个子 agent 一条 `subagent` 记录（任务、步数、用量、用过的工具、它的子 agent）。

## 5. 适配层 adapters/

**职责**：负责与外部世界的具体交互，并在厂商格式和领域格式之间转换。

- **出站适配器**（被应用层调用）：`llm/`、`tools/`，实现 `LLMPort` 和 `ToolPort`；
- **出站适配器**还包括 `persistence/`，实现 `SessionRepositoryPort`；
- **入站适配器**（调用应用层）：`cli/`，驱动 `AgentLoop`，同时实现 `ApprovalPort` 和 `EventSinkPort`。

### 5.1 `llm/anthropic_llm.py`：Anthropic 适配器

**作用**：对接 Claude Messages API（`anthropic.AsyncAnthropic`，走 `client.beta.messages.stream`）。

**配置 `AnthropicSettings`**（`anthropic_llm.py:45`）：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `model` | `claude-opus-5-5` | |
| `max_tokens` | `64000` | 流式请求，不受 HTTP 超时限制 |
| `effort` | `high` | 该模型默认是 `medium`，agent 场景显式调高 |
| `show_thinking` | `False` | 为 `True` 时 `thinking.display = "summarized"`，返回可读的思考摘要 |
| `fallbacks` | `True` | 服务端拒答回退 |
| `json_retries` | `2` | 工具输入完全无法解析时，重新发起请求的最大次数 |

**请求构建 `build_params`**（`anthropic_llm.py:66`）：

- `thinking: {"type": "adaptive"}`：该模型不能关闭思考，用 effort 控制思考深度；
- `output_config: {"effort": ...}`；
- `cache_control: {"type": "ephemeral"}`：自动缓存不断增长的对话前缀；
- 每个工具带 `eager_input_streaming: True`；
- 开启回退时附加 `betas=["server-side-fallback-2026-07-01"]` 和 `fallbacks="default"`。Haiku 系列没有服务端回退，由 `_supports_fallbacks` 排除；
- **不发送** `temperature` 和强制 `tool_choice`：这个模型会对它们返回 400。

**流式消费 `stream`**（`anthropic_llm.py:87`）：

- `text` 事件转成 `TextDelta`，`thinking` 事件转成 `ReasoningDelta`；
- 最后通过 `get_final_message()` 拿到完整消息并转换；
- 异常转换：`ValueError`（工具 JSON 完全无法解析，此时拿不到 tool_use id，只能整轮重发）按 `json_retries` 有限重试；`RateLimitError`、5xx、连接错误转成可重试的 `LLMError`，并带上响应头里的 `Retry-After`；其余 4xx 转成不可重试的 `LLMError`。SDK 客户端以 `max_retries=0` 创建，重试交给 loop。

**格式转换**：

| 函数 | 位置 | 方向 | 说明 |
|---|---|---|---|
| `to_anthropic_tool` | `:128` | 领域 → 厂商 | `ToolSpec` 转工具定义 |
| `to_anthropic_messages` | `:138` | 领域 → 厂商 | 跳过转换后为空的消息 |
| `_user_content` | `:147` | 领域 → 厂商 | `tool_result` 块**排在文本之前**（API 要求） |
| `_assistant_content` | `:157` | 领域 → 厂商 | 自己产生的思考块和私有块用 `raw` 原样回传；其他 provider 的思考内容直接丢弃 |
| `from_anthropic_message` | `:174` | 厂商 → 领域 | `Usage.input_tokens` = 未缓存 + 缓存读取 + 缓存写入，`cache_read_tokens` / `cache_write_tokens` 分别取 `cache_read_input_tokens` / `cache_creation_input_tokens`；`raw` 用 `to_dict(mode="json")` 生成，保证能写进 JSON 文件；拒答时把 `stop_details.category` 写进 `detail` |
| `_apply_fallback_echo_rule` | `:196` | 厂商 → 领域 | 发生中途回退时，丢弃最后一个 `fallback` 块之前的思考块和 `tool_use`（这些内容按 API 规则不能回传，也没有执行过） |
| `_to_domain_block` | `:215` | 厂商 → 领域 | 不认识的块类型统一变成 `OpaqueBlock`，向前兼容新的块类型 |

### 5.2 `llm/deepseek_llm.py`：DeepSeek 适配器

**作用**：对接 DeepSeek 的 OpenAI 兼容 Chat Completions 接口（`openai.AsyncOpenAI`，`base_url=https://api.deepseek.com`）。

**配置 `DeepSeekSettings`**（`deepseek_llm.py:45`）：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `model` | `deepseek-flash` | 也可用 `deepseek-v4-pro` |
| `base_url` | `https://api.deepseek.com` | 可通过 `DEEPSEEK_BASE_URL` 覆盖 |
| `api_key` | `None` | 为空时读取 `DEEPSEEK_API_KEY`，仍为空就抛出 `LLMError` |
| `thinking` | `True` | 通过 `extra_body={"thinking": {"type": "enabled"}}` 开启思考模式 |
| `effort` | `high` | 映射到 `reasoning_effort`（DeepSeek 实际只区分 low / high / max） |
| `max_tokens` | `None` | 不设置时使用服务端默认值 |

**最关键的协议约束**：请求带 `tools` 时，**之前所有助手轮次的 `reasoning_content` 都必须回传**，否则返回 400。`_assistant_message`（`:219`）对每条助手消息都会写上 `reasoning_content` 字段：自己产生的轮次填真实内容，其他 provider 产生的轮次填空字符串。

**流式累积 `_Accumulator`**（`:118`）：

- `delta.reasoning_content` 产出 `ReasoningDelta`，`delta.content` 产出 `TextDelta`；
- `delta.tool_calls` 按 `index` 把 id、name、arguments 分片拼接起来；
- `stream_options.include_usage` 让最后一个分片带上 token 用量；`_usage`（`:170`）读取 DeepSeek 的 `prompt_cache_hit_tokens` 作为 `cache_read_tokens`，没有时退回 OpenAI 风格的 `prompt_tokens_details.cached_tokens`（DeepSeek 不单独计费缓存写入，`cache_write_tokens` 为 0）；
- `result()` 组装成 `ModelResponse`，顺序为：思考 → 文本 → 工具调用。

**格式转换**：

| 函数 | 位置 | 说明 |
|---|---|---|
| `_tool_call_block` | `:181` | `arguments` 字符串解析成 JSON，失败时设置 `parse_error`，loop 会据此返回 `INVALID_JSON` 错误结果；原始字符串存进 `raw` |
| `to_deepseek_tool` | `:195` | 转成 `{"type": "function", "function": {...}}` |
| `to_deepseek_messages` | `:202` | system prompt 作为第一条 `system` 消息；领域里一条 user 消息中的 `ToolResultBlock` 拆成多条 `role: "tool"` 消息，**紧跟在助手消息之后**，用户文本放在最后；错误结果加上 `ERROR:` 前缀（该协议没有 `is_error` 字段） |
| `_arguments` | `:243` | 自己产生的调用用 `raw` 里的原始 arguments 字符串回传，保证和模型输出逐字节一致 |

异常转换与 Anthropic 适配器一致：限流、5xx、连接错误可重试并带 `Retry-After`；SDK 客户端以 `max_retries=0` 创建。`llm/_errors.py` 的 `retry_after_seconds` 负责从两家 SDK 的异常里读取 `retry-after-ms` / `retry-after` 响应头（HTTP 日期格式的值忽略，交给退避策略）。

**停止原因映射**：`stop → END_TURN`，`tool_calls → TOOL_USE`，`length → MAX_TOKENS`，`content_filter → REFUSAL`，其余 → `OTHER`。

### 5.3 `llm/fake_llm.py`：测试用假模型

**作用**：按脚本返回预设响应，完全离线、不消耗 token，用于测试应用层和演示。

- `FakeLLM(script)`：脚本里每一项是一个 `ModelResponse`、一个接收 `ModelRequest` 并返回 `ModelResponse` 的函数，或一个 `Fail(error, partial_text)`（先流式输出 `partial_text` 再抛出 `error`，用于测试重试）；`.requests` 记录收到的所有请求，方便断言；脚本用完时抛出 `AssertionError`；
- `reply(text)`：构造一个纯文本、`END_TURN` 的响应；
- `call_tools(("name", input), ...)`：构造一个 `TOOL_USE` 响应，调用 id 自动递增生成。

### 5.4 `llm/__init__.py`

刻意保持为空、不做导出：如果在这里 import 两个适配器，即使只用 DeepSeek 也会加载 `anthropic` SDK。具体适配器由 `bootstrap` 按需延迟导入。

### 5.5 `tools/_workspace.py`：工作区边界

**作用**：把模型给出的路径限制在工作区根目录之内。模型输出属于不可信输入。

- `Workspace.resolve(path)`：拼接后 `resolve()`，会解析 `..` 和符号链接；结果不在根目录下就抛出 `WorkspaceError`，因此绝对路径、`../` 和指向外部的符号链接都会被拒绝；
- `Workspace.resolve_writable(path)`：在 `resolve` 的基础上拒绝写入 `.tracecode/`。那里放着权限配置，如果允许 agent 用文件工具改它，agent 就能给自己授权；
- `Workspace.relative(path)`：转换成相对根目录的 POSIX 路径；
- `Workspace.walk_files(start)`：遍历文件，跳过 `IGNORED_DIRS`（`.git`、虚拟环境、`node_modules`、各类缓存、`dist`/`build`、`.tracecode`），不跟随目录符号链接，跳过指向工作区外的文件符号链接。

### 5.6 `tools/fs.py`：文件读写工具

| 工具 | Effect | 输入 | 行为 |
|---|---|---|---|
| `ReadFileTool`（`read_file`） | `READ_ONLY` | `path`，可选 `offset`（从 1 开始）、`limit` | 按 UTF-8 读取（无法解码的字符替换），每行加行号前缀；单次最多 2000 行且约 40k 字符（阶段 4，单行过长时截断该行），未读完时提示下一次用的 `offset`；`offload=False` |
| `ListDirTool`（`list_dir`） | `READ_ONLY` | 可选 `path`（默认 `.`） | 目录在前、文件在后，按名称排序；目录名带 `/` 后缀；最多 500 条 |
| `WriteFileTool`（`write_file`） | `WRITES` | `path`、`content` | 创建或整体覆盖文件，自动创建父目录；**按原样写入**（不做换行符转换）；返回创建/覆盖和行数 |
| `EditFileTool`（`edit_file`） | `WRITES` | `path`、`old_string`、`new_string`，可选 `replace_all` | 精确字符串替换，见下文 |

**`edit_file` 的规则**：

- `old_string` 必须与文件内容**逐字一致**，且默认要求**唯一**；匹配到多处时报错，提示补充上下文或设置 `replace_all`，避免改错位置；
- 找不到时提示重新读取文件、照抄原文；空 `old_string`、新旧相同、非 UTF-8 文件都直接报错；
- 以字节读取，保留文件原有换行符。模型给出的 `\n` 在 CRLF 文件里匹配不到时，会自动换成 `\r\n` 再匹配，替换结果也保持 CRLF；
- 成功后返回替换处前后两行的带行号片段，模型可以直接核对改动结果，不必再读一遍。

所有工具都用 `asyncio.to_thread` 执行阻塞的文件 IO，不阻塞事件循环，这样并发执行才真正有效。

### 5.6.1 `tools/search.py`：搜索工具

| 工具 | Effect | 输入 | 行为 |
|---|---|---|---|
| `GlobTool`（`glob`） | `READ_ONLY` | `pattern`，可选 `path` | 按文件名模式查找，结果按修改时间从新到旧排列，最多 200 条 |
| `GrepTool`（`grep`） | `READ_ONLY` | `pattern`（Python 正则），可选 `path`、`glob`、`ignore_case`、`files_only` | 按内容搜索，输出 `路径:行号: 内容`（单行最多 300 字符），最多 200 条；跳过二进制文件（前 8KB 含 `\0`）和超过 2MB 的文件 |

**glob 语法**（`GlobMatcher`，纯 Python 实现，不依赖 ripgrep）：`*`、`?` 不跨目录，`**` 跨目录，支持 `[...]`、`[!...]` 和 `{a,b}`。**不含 `/` 的模式只匹配文件名**，在任意深度生效（`*.py`）；含 `/` 的模式匹配相对搜索目录的路径（`src/**/*.py`）。模式不能是绝对路径，也不能含 `..`。

### 5.7 `tools/shell.py`：命令执行工具

`ShellTool`（`shell`），Effect 为 `DESTRUCTIVE`，默认每次都要审批；`permission_key="command"`，可以用 `shell(git status*)` 这类规则放行特定命令。

- 输入：`command`，可选 `timeout_s`（默认 120 秒，限制在 1–600 之间）；
- 在工作区根目录用系统 shell 执行（Windows 上是 `cmd.exe`，其他系统是 `/bin/sh`），stdin 接到空设备，防止命令等待输入卡死；
- stdout 和 stderr 合并输出；超过 30,000 字符时保留首尾各一半，中间截断；
- 超时或被取消时杀掉子进程；
- 输出先尝试 UTF-8 解码，失败再用系统区域编码（中文 Windows 下是 GBK）；
- 退出码不为 0 时 `is_error=True`，结果末尾附上 `[exit code N]`。

### 5.8 `tools/__init__.py`

导出工具类，并提供 `default_tools(workspace, *, planning=False, offload=False)` 返回 7 个默认工具：`read_file`、`list_dir`、`glob`、`grep`、`write_file`、`edit_file`、`shell`；`planning` 时追加 `todo_write`；`offload` 时 shell 的输出上限放宽到 `OFFLOAD_SHELL_CHARS`（50 万字符，交给外置 hook 处理）。

### 5.8.0.1 `tools/spawn.py`（阶段 6）

`SpawnAgentTool(runner)`：`spawn_agent`，输入 `task`、`role`（枚举 = 运行器的角色名）、可选 `tools`、`max_steps`；描述里列出各角色。`READ_ONLY`、`permission_key="role"`（可写 `spawn_agent(worker)` 规则）、允许外置。`run` 只转发给 `runner.run`。

### 5.8.0 `tools/todo.py` 与 `tools/outputs.py`（阶段 4）

- `TodoWriteTool`（`todo_write`，`READ_ONLY`）：输入 `items: [{content, status}]`，整体替换计划；用 `parse_plan` 校验，失败返回错误结果（"Plan not updated: …"）；成功返回 `Plan updated (k/n done).` + 清单；空列表为 "Plan cleared."。不持有状态。
- `WorkspaceOutputStore(root)`：实现 `OutputStorePort`，写 `<root>/.tracecode/outputs/<净化后的 call_id>.txt`（UTF-8、不转换换行），首次写入时创建内容为 `*` 的 `.gitignore`，返回工作区相对路径。

### 5.8.1 `persistence/`：会话存储

**`codec.py`**：领域消息与 JSON 字典互转。每种 Block 带 `type` 标签；`raw` 和 `origin` **原样保存**。这是持久化能跨重启恢复的关键：Anthropic 的签名思考块、DeepSeek 的原始 arguments 字符串都必须逐字节回传，丢了 `raw` 恢复后的第一个请求就会失败。

**`jsonl_repo.py`**：`JsonlSessionRepository` 实现 `SessionRepositoryPort`，每个会话一个文件：

```
{"type":"session","version":1,"id":"…","created_at":"…","workspace":"…"}
{"type":"message","ts":"…","message":{"role":"user","blocks":[…]}}
{"type":"checkpoint","ts":"…","checkpoint":{"upto":17,"summary":"…","created_at":…,"reason":"auto","tokens_before":24410}}   ← 阶段 4
…
```

阶段 4：`sync` 同时记录已写入的消息数和检查点数，一次写入里先写新消息、再写新检查点；`load` 先恢复全部消息再应用检查点（`Session.restore(..., checkpoints)`）；`read_messages` / 列表只看消息记录。`codec.py` 增加 `encode_checkpoint` / `decode_checkpoint`。

- **位置**：`session_dir_for(home, workspace)` → `~/.tracecode/sessions/<工作区名>-<路径哈希>/`。放在用户目录而不是工作区里，agent 的文件工具就读不到自己的对话记录，也不会污染项目；
- **增量写入**：内存里记录每个会话已写入的条数，`sync` 只追加新增部分，并在一次 `write` 调用中完成，减少崩溃时写出半条记录的机会；
- **加载**：支持完整 id 或唯一前缀；通过 `Session.restore` 重新校验不变量；
- **崩溃恢复**：末尾不完整的半行会被截掉（文件同时修复）；中间行损坏则报错，不会静默丢数据；最后一条助手消息的工具调用如果没有结果（进程在执行工具时被杀），加载时自动补上错误结果，使会话可以继续；
- **列表**：按文件修改时间倒序，标题取第一条用户文本的前 60 个字符。

### 5.8.2 `observability/`：链路观测

**`jsonl_tracer.py`**：`JsonlTraceStore(directory)` 实现 `TraceStorePort`，每个会话一个文件 `<directory>/<session_id>.jsonl`，每行一个 span：

```
{"type":"span","trace_id":"…","span_id":"…","parent_span_id":null,"name":"turn","start":"2026-11-29T07:02:00.123456+00:00",
 "duration_ms":812.4,"status":"ok","attributes":{…},"events":[{"name":"retry","time":"…","attributes":{…}}]}
```

- **位置**：`bootstrap` 传入 `~/.tracecode/traces/<工作区名>-<路径哈希>/`，与会话目录同名，同样不在工作区内；
- 一个回合用一次 `write` 写完（根 span 在前）；读取时忽略末尾半行，找不到唯一根 span 的不完整 trace 会被跳过；
- `span_to_record` / `span_from_record` / `traces_from_spans` / `read_trace_file` 供脚本直接读取任意 trace 文件；`session_ids()` 按修改时间倒序列出有 trace 的会话。

**`otel_tracer.py`**：`OtelTraceExporter` 把每个 Trace 按原始起止时间重放成 OpenTelemetry span（属性加 `tracecode.` 前缀），默认通过 OTLP/HTTP 发到 `http://localhost:4318/v1/traces`。依赖可选：`uv sync --extra otel`；`shutdown()` 在退出时刷新缓冲。本地查看瀑布图：

```bash
docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one
TRACECODE_OTEL=on uv run python -m tracecode        # 浏览器打开 http://localhost:16686
```

**`pricing.py`**：`DEFAULT_PRICES` 默认单价表（Anthropic 一方 API 标价，缓存写入按 5 分钟 TTL 的 1.25 倍；DeepSeek 按高峰时段价格，来源为第三方汇总，未能从官方页面核实）；`parse_prices(data)` 解析 settings.json 的 `pricing` 段，`cache_read` / `cache_write` 缺省时取 `input`。

### 5.9 `cli/console.py`：终端渲染与审批

**`ConsoleEventSink`**：实现 `EventSinkPort`，把领域事件渲染到终端（ANSI 颜色）。

| 事件 | 渲染方式 |
|---|---|
| `ReasoningDelta` | 暗色、`[thinking]` 前缀；切换到其他事件时自动换行并复位颜色 |
| `TextDelta` | 直接输出 |
| `ToolCallStarted` | 青色 `> 工具名(参数)`，参数过长时截断 |
| `ToolCallFinished` | `<` 加结果第一行和剩余行数；错误用红色 |
| `ToolCallDenied` | 黄色 `x` |
| `ModelRetrying` | 黄色，显示错误、第几次重试、等待秒数；有部分输出时注明"上面的部分输出作废" |
| `CompactionStarted` / `ContextCompacted` | 暗色 `[compacting the conversation (auto, ~N tokens)...]`、`[compacted: …; ~A -> ~B tokens; the next request rebuilds the prompt cache]`；失败为黄色（阶段 4） |
| `ReminderInjected` | 暗色 `[reminder: budget]` / `[reminder: plan]`（阶段 4） |
| `Notice` | 黄色提示 |
| `TurnFinished` | 暗色显示步数、回合耗时、token 用量（含缓存读取 / 写入），非正常结束时附上结果类型 |

`interrupted()`：回合被取消时结束正在流式输出的那一行、复位颜色。

**`ConsoleApproval(reader=STDIN)`**：实现 `ApprovalPort`。显示工具的副作用等级和调用参数，等待输入 `y` / `a` / `n`，**直接回车视为拒绝**。

**`LineReader` / `STDIN`**（阶段 4）：在守护线程里调用 `input()`，结果通过 `call_soon_threadsafe` 交回事件循环。被取消的读取（审批提问时按 Ctrl+C）留下的线程不会被丢弃：下一次 `readline` 复用它并重新打印提示，避免两个线程抢 stdin；守护线程也不会在退出时卡住解释器。REPL、审批与 `/memory` 的确认共用 `STDIN`。

### 5.8.3 `memory/` 与 `embedding/`：记忆存储与向量化（阶段 3a）

- `SqliteMemoryStore(path, embedding_model)`：表 `memories`（字段与 `MemoryItem` 一一对应，外加 `embedding` BLOB 与 `embedding_model`）+ 外部内容 FTS5 表 `memories_fts`（`tokenize='trigram'`，触发器同步）。关键词通道：≥ 3 字符的查询词走 `MATCH`（取 BM25），更短的走 `LIKE`（转义 `%` `_`），按命中词数、BM25、id 排序。向量通道：`vec_distance_cosine(embedding, ?)` 加普通 WHERE 过滤，只比较 `embedding_model` 等于当前模型的行。`vector_backend` 为 `"sqlite-vec"` 或 `"python"`（扩展加载失败时的回退）。写操作在 `BEGIN IMMEDIATE` 事务里完成；`ids_needing_embedding(user)` 列出缺少当前模型向量的条目。
- 阶段 3b：表增加 `use_count` 列；打开 3a 时创建的库会自动 `ALTER TABLE` 补列；`merge` 在一个事务里完成；`mark_used` 同时累加 `use_count`。
- `InMemoryMemoryStore`：字典实现，关键词通道数命中的 `query_terms`，向量通道算余弦。
- `OpenAICompatibleEmbedding(OpenAIEmbeddingSettings(api_key, model, base_url, dim, timeout_s))`：每批最多 32 条，按 `index` 还原顺序，返回数量不符时报错；`max_retries=0`。
- `FastEmbedEmbedding(model, cache_dir)`：首次使用下载模型到 `~/.tracecode/models`，推理放到工作线程。
- `HashingEmbedding(dim=64)`：blake2b 哈希词袋 + L2 归一化，记录每次调用的批次。

### 5.8.4 `tools/memory_tools.py`（阶段 3a）

| 工具 | 效果 | 说明 |
|---|---|---|
| `recall(query, limit?, as_of?)` | 只读 | 返回 `describe` 行，非 active 的条目标出状态；`as_of` 为 `YYYY-MM-DD` |
| `remember(content, kind?, scope?, importance?, valid_since?, replaces?)` | 写 | `provenance=model`、`source_session` 取当前会话；带 `replaces` 时调用 `revise`，旧条目保留为历史；未传 `importance` 时继承旧值，显式的 0 也会生效 |
| `forget(id)` | 写 | 软删除；接受 `mem:` 前缀 |

### 5.10 `cli/repl.py`：交互循环

- `run_repl(loop, banner, session, store, stats)`：读取用户输入的循环，支持 `/exit`（或 `/quit`）、`/reset`（新建 Session）、`/sessions`（列出本工作区保存的会话，`*` 标出当前会话）、`/resume <id 或前缀>`（切换到已保存的会话）、`/stats [-v]`（当前会话的耗时、token、缓存与成本统计，`-v` 列出每次模型调用）、`/memory …`（交给 `memory_cmd.handle_memory_command`，确认问题用 `input` 读取，EOF 视为否）、`/help`；遇到 EOF 退出；
- 阶段 4 命令：`/context`（`describe_context`：消息数、下一次请求的估算 token 及占窗口比例、检查点、压缩阈值）、`/compact`（`AgentLoop.compact`）、`/plan`（`latest_plan`）；
- `run_once(loop, session, text)`：把回合作为任务运行，`cancel_on_sigint(task)` 期间 Ctrl+C 只取消该任务（`loop.add_signal_handler`，结束后恢复原来的处理函数；Windows 上不支持时退化为原行为）；回合被取消时调用各 sink 的 `interrupted()`、打印提示并返回 False，程序本身被取消时继续向上抛；捕获 loop 重试后仍失败的 `LLMError` 并提示。单次模式（`-p`）也复用它。

### 5.11 `cli/trace_view.py`：统计与时间线渲染

- `format_report(report, per_step=False)`：阶段 4 起有压缩 / 提醒 / 外置时多一行 `context   compactions N (failed, 耗时, tokens) reminders N offloaded outputs N (… chars kept out)`；每回合一行（开始时间、结果、步数、TTFT、总耗时、模型 / 工具 / 审批耗时、token、缓存命中率、成本、工具错误），然后是汇总：平均 TTFT 与回合耗时、四项 token 与命中率、估算成本及"无缓存时的成本 / 节省比例"、工具错误率与拒绝率、审批拒绝率、按步序号的缓存命中率；
- `format_timeline(entries)`：`+偏移  时长  事件` 的时间线，`!` 标出错误。

### 5.12 `cli/memory_cmd.py`：`/memory` 命令（阶段 3a）

`handle_memory_command(memory, args, confirm, curator=None) -> str`：`list [--all]`、`history <id>`、`restore <id>`、`forget <id>`（物理删除整条谱系，先确认并显示版本数）、`clear [--workspace]`（先确认）、`reindex`、`consolidate`（需要 curator）、`sweep`（先确认）；id 可用唯一前缀；其他输入返回用法。`run_repl(..., memory, curator)` 在退出（`/exit`、EOF、异常）时总会 `await loop.drain()`。与 REPL 分开，便于测试。`ConsoleEventSink` 在注入记忆时打印一行灰色的 `[memory: N recalled - ids]`。

### 5.13 `http/`：HTTP 入站适配器（阶段 5）

| 模块 | 主要符号 | 说明 |
|---|---|---|
| `app.py` | `HttpDeps`、`create_app`、`TurnIn`、`ApprovalIn` | 路由见 design.md §5.4.1。`principal` 依赖从 `Authorization: Bearer` / `X-API-Key` 解析调用者，失败 401。回合接口先 `open_turn`（404 / 409 / 429 + `Retry-After`），再起一个任务跑 `slot.run`，响应生成器先发 `session` 帧再转发 `EventStream`；生成器的 `finally` 在客户端断开时取消任务；任务的 done 回调再关闭一次流、释放一次锁（两者都幂等），覆盖"任务还没开始就被取消"的情况。回合异常变成 `error` 帧。lifespan 关闭时取消仍在跑的回合并调用 `on_shutdown`。本模块**不能**加 `from __future__ import annotations`：FastAPI 要在运行时解析依赖注解 |
| `sse.py` | `EventStream`、`event_name`、`to_jsonable`、`frame` | 通用序列化（dataclass 递归、枚举、去 `raw`、浮点保留 3 位）；不转发 `ApprovalRequested`；`frames()` 合并已排队的帧，`coalesce_s > 0` 时再等一会儿；`heartbeat_s` 无事件时发注释行；`chunks` 统计写出次数 |
| `approval.py` | `ApprovalBroker`、`PendingApproval`、`HttpApproval`、`ApprovalNotFoundError`、`ApprovalAlreadyAnsweredError` | broker：`open` / `resolve(owner, id, answer)`（非所有者与不存在一样）/ `close` / `pending_for(owner)`。`HttpApproval.ask`：推 `approval_required` → `wait_for(shield(future), timeout)` → 推 `approval_closed`；`finally` 从 broker 移除并取消 future，取消时迟到的回答找不到目标 |
| `auth.py` | `ApiKeyAuth`、`digest` | 只保存 SHA-256；`parse_spec("k=t:u,...")`、`from_file(json)`、`from_keys`、`merged`；`authenticate(authorization, api_key)` |

### 5.14 `coordination/`：会话锁与限流（阶段 5）

| 类 | 说明 |
|---|---|
| `LocalSessionLock` / `LocalLease` | dict 实现；`held(key)` 供测试使用；`lost` 只有测试会手动置位 |
| `LocalRateLimiter(capacity, rate, clock)` | 令牌桶，按 `ClockPort.monotonic` 补充 |
| `RedisSessionLock(redis, ttl_ms, prefix, clock, sleep)` / `RedisLease` | `acquire` = `SET NX PX`，随后启动续期任务（每 ttl/3 一次，`_RENEW` Lua 校验 token）；续期返回 0 或连续一个 ttl 失败时置位 `lost`；`release` 先停续期再执行 `_RELEASE` Lua，Redis 不可达时静默（等它自然过期）。`clock` / `sleep` 可注入，测试据此模拟时间流逝 |
| `RedisRateLimiter(redis, capacity, rate, prefix, clock=None)` | `_TAKE` Lua：HMGET → 补充 → 扣减 → HSET + PEXPIRE；`clock=None` 时用 Redis `TIME` |

### 5.15 `tools/sandbox.py`：沙箱 shell（阶段 5）

`SandboxSettings(image, network, cpus, memory, pids_limit, tmpfs_size, user, docker, host_root)`；`DockerShellTool(workspace, settings, max_output_chars)` 继承 `ShellTool`，覆盖 `_start`（`argv()` 拼出 `docker run` 参数）和 `_kill`（`docker rm -f <容器名>` 后再杀 CLI 进程）。`ShellTool` 为此拆出了 `_start` / `_kill` 和模块级的 `format_output`，宿主机行为不变。`default_tools(..., shell="host"|"docker"|"none", sandbox=)` 负责选择。

`persistence/jsonl_repo.py` 的变化：`JsonlSessionRepository(prefix_match=False)` 只认完整 id；`create(session)` 写会话头（已存在则报错）；`OwnerScopedSessionStore(root)` 的 `for_owner` 按所有者缓存仓储，`directory_for(owner)` = `<root>/<tenant>/<user>`，`purge_owner` 删除该所有者的全部会话文件（供以后的"删除我的数据"接口使用）。

`llm/fake_llm.py` 新增 `LoadTestLLM(ttft_s, tokens_per_s, reply_tokens, tool_path, sleep)`：真实时间的流式假模型；提示词含 `[tool]` 时先调用一次 `read_file`；用量按请求大小估算。

---

## 6. 组装根与入口

### 6.1 `bootstrap.py`

**作用**：整个系统里**唯一**知道所有具体类的地方，负责读取配置、创建实例、注入依赖。

| 符号 | 位置 | 说明 |
|---|---|---|
| `DEFAULT_PROVIDER` / `DEFAULT_MODELS` | — | 默认 provider 为 `deepseek`；`deepseek → deepseek-flash`，`anthropic → claude-opus-5-5` |
| `load_dotenv()` | `:31` | 启动时读取当前目录的 `.env`，已存在的环境变量优先，不会被覆盖 |
| `Config` | `bootstrap.py:51` | 不可变配置对象；`resolved_model` 在没有指定模型时取 provider 的默认模型；`trace_dir` 是本工作区的 trace 目录；`settings_files` 给出用户级和工作区级两个设置文件路径 |
| `load_config(argv)` | `:85` | 优先级：命令行参数 > 环境变量（`TRACECODE_*`、`DEEPSEEK_BASE_URL`、`OTEL_EXPORTER_OTLP_*`）> `.env` > 默认值；返回 `(Config, prompt)` |
| `load_permission_rules(paths)` | `:146` | 依次读取 `~/.tracecode/settings.json` 和 `<工作区>/.tracecode/settings.json` 中的 `permissions.allow / ask / deny`，两处规则合并生效；JSON 错误、未知键、规则语法错误都会带上文件路径报出 |
| `load_prices(paths)` | `:173` | 默认单价表，再用两个设置文件的 `pricing` 段覆盖（后读的优先） |
| `Tracing` / `build_tracing(cfg)` | `:186` / `:206` | 创建 `Tracer`（使用 `SystemClock`，并附带 provider 与工作区属性）和导出器：`JsonlTraceStore`（`--no-trace` 时不建）、`OtelTraceExporter`（`--otel` 时）；两者都关闭时返回 `None`。`Tracing.stats(session, per_step)` 供 `/stats` 使用，`close()` 在退出时刷新 OTel |
| `build_llm(cfg)` | `:224` | 根据 provider **延迟导入**并创建对应适配器 |
| `build_store(cfg)` | `:250` | 创建 `JsonlSessionRepository`；`--no-save` 时返回 `None` |
| `build_agent(cfg, llm=None, store=None, tracing=None)` | `:258` | 组装工作区、工具、注册表、策略（含配置的规则）、审批、事件输出（有 tracing 时为 `FanoutSink(console, tracer)`，并与 tracer 共用时钟）、预算、重试策略、仓储，返回 `AgentLoop`；可以传入 `llm` 替换模型（比如测试或演示时传 `FakeLLM`） |
| `MemorySettings` / `load_memory_settings(paths)` | — | 阶段 3b：settings.json 的 `memory` 段（`min_importance`、`episode_ttl_days`、`consolidate_every`、`privacy` 规则覆盖），后读的文件优先，未知键与非法规则带文件路径报错 |
| `build_curator(cfg, memory, tracing, llm=None)` | — | 阶段 3b：`memory_extract` 关闭或没有记忆时返回 `None`；否则用 `DEFAULT_MEMORY_MODELS`（或 `TRACECODE_MEMORY_MODEL`）+ `effort=low` 另建一个 LLM 实例。`build_agent(..., curator=)` 把它注册为 hook（阶段 4 之前叫 turn observer）、接上 `notify`，并在 system prompt 末尾追加 `memory_system_note`。`main` 在启动时跑一次 `sweep_sensitive`，单次模式通过 `_one_shot` 在退出前 `drain` |
| `build_embedder(cfg)` / `build_memory(cfg, clock)` / `close_memory(memory)` | — | 阶段 3a：`--embedding none / api / local` 选择 embedder（`api` 缺 `TRACECODE_EMBEDDING_API_KEY`、`local` 缺可选依赖时报配置错误）；`SqliteMemoryStore(~/.tracecode/memory.db)` + `MemoryService(user_id=TRACECODE_USER, workspace_id=会话目录名)`；`--no-memory` 时返回 `None`。`build_agent(..., memory=)` 注册记忆工具、挂上 `MemoryContextProvider`、在用户规则前加 `MEMORY_ALLOW_RULES`（`remember` / `forget` 放行），并把 `memory.notify` 接到事件流 |
| `DEFAULT_CONTEXT_WINDOWS` / `ContextSettings` / `load_context_settings(paths)` / `context_window(cfg, settings)` | — | 阶段 4：settings.json 的 `context` 段（`window`、`compact_at`、`keep_recent`、`offload_chars`），未知键、`compact_at` 不在 (0,1)、`keep_recent ≥ compact_at` 都报错；窗口取 `--context-window` / `TRACECODE_CONTEXT_WINDOW` > `context.window` > 默认（DeepSeek 128k、Anthropic 200k）。`build_agent` 据此组装：`default_tools(planning, offload)`、hook 依次为 `ToolOutputOffloader(WorkspaceOutputStore)` → `PermissionAuditLog(cfg.audit_file)` → `MemoryCurator`；提醒 `BudgetReminder` + `PlanReminder`；`Compactor(主模型)`；system prompt 追加 `PLANNING_NOTE` / `COMPACTION_NOTE`。开关：`--no-compact`、`--no-plan`、`TRACECODE_OFFLOAD=off`、`TRACECODE_AUDIT=off`。banner 显示窗口与压缩阈值 |
| `resume_session(cfg, store)` | `:284` | 处理 `--resume`：不带参数时恢复本工作区最近的会话，带参数时按 id / 前缀恢复 |
| `main(argv)` | `:297` | 把 stdout/stderr 设为 UTF-8，避免中文 Windows 下 GBK 编码报错；配置错误（包括设置文件错误、找不到要恢复的会话）退出码为 2，单次模式失败为 1，Ctrl+C 为 130 |

**设置文件示例**（`<工作区>/.tracecode/settings.json`）：

```json
{
  "permissions": {
    "allow": ["shell(git status*)", "shell(git diff*)", "edit_file(src/*)"],
    "ask":   ["read_file(.env*)"],
    "deny":  ["shell(rm *)", "shell(git push --force*)"]
  },
  "pricing": {
    "deepseek-flash": {"input": 0.15, "output": 0.60, "cache_read": 0.003}
  }
}
```

### 6.1.1 `trace_cli.py` 与 `scripts/`

`report_main(argv)` / `replay_main(argv)` 是两个脚本的实现，放在包内是为了能被测试覆盖；`scripts/trace_report.py`、`scripts/replay.py` 只是薄包装。它和 bootstrap 一样属于组装代码，可以同时使用 observability、persistence 和 cli 适配器。

- `trace_report.py [文件...] [--session ID] [--last N] [--steps] [--home] [--workspace] [--trace-dir DIR]`：默认汇总本工作区所有会话的 trace；`--trace-dir` 直接指定目录（例如一次评测运行的 `evals/results/<run>/traces`）；
- `replay.py [会话 ID 或前缀] [--turn N] [--list] [--width N] [--trace-dir DIR] [--session-dir DIR]`：默认回放最近一个会话的最后一个回合；会话文件通过 `JsonlSessionRepository.read_messages` **只读**加载（不做半行修复、不补齐悬挂调用）；没有会话文件（`--no-save`）时只显示时序。

### 6.2 `__init__.py` / `__main__.py`

- `__init__.py`：定义 `__version__` 和 `main()`，在 `pyproject.toml` 的 `[project.scripts]` 里注册为 `tracecode` 命令。为了让 `import tracecode` 保持轻量，`main()` 里才去导入 `bootstrap`；
- `__main__.py`：支持 `python -m tracecode` 启动。

### 6.3 评测框架 `evals/`

**作用**：用一套固定的任务集评测 agent，给出成功率、步数、tokens、成本、延迟和失败分类，并支持多次运行并排对比。位于仓库根目录（不在 `src/tracecode` 里），和 bootstrap 一样是组装代码：直接使用真实的 `AgentLoop`、默认工具、`Tracer` 与会话仓储。`pyyaml` 是开发依赖。

| 模块 | 主要符号 | 说明 |
|---|---|---|
| `__init__.py` | `EVALS_DIR`、`TASKS_DIR`、`FIXTURES_DIR`、`HIDDEN_DIR`、`RESULTS_DIR` | 目录常量 |
| `model.py` | `EvalTask`、`CheckSpec`、`Step`、`Reference`、`load_tasks`、`select`、`TaskError` | 任务格式与加载。一个 YAML 文件 = `defaults` + `tasks` 列表，`tags` 与默认值合并；检查项写成 `{type: 名称, ...}` 或简写 `{名称: 值}`（值填入该判定器的主参数）；`approve` 为 `all` / `none` / 工具名列表；`permissions` 与 settings.json 同语法；`reference` 为 `noop` 或 `{steps, answer, noop}`；未知键、未知类别、重复 id 都会报错 |
| `workspace.py` | `prepare`、`apply_steps`、`snapshot`、`changes`、`unified_diff`、`matches_any` | 复制 fixture 并执行 setup；`edit` 步骤必须**恰好匹配一次**（任务定义写错时立刻失败）；快照是"相对路径 → 字节"，忽略 `__pycache__`、`.pytest_cache`、`.tracecode`（外置输出，阶段 4）等；`dir/**` 同时匹配目录本身 |
| `checkers.py` | `Transcript`、`CheckContext`、`CheckResult`、`CHECKERS`、`build_checks`、`run_checks`、`LLMJudge`、`parse_verdict` | 判定器注册表（19 种，见 design.md §5.6）；`Transcript` 从会话消息与 trace 还原每个工具调用的输入与结果（`ok / error / denied / invalid / not_run`）；`command` 运行时把当前解释器所在目录放到 PATH 最前，`python` 就是跑评测的那个解释器；`LLMJudge` 只要一个 `LLMPort`，可重试错误按 `RetryPolicy` 重试，回复里最后一个带数值 `score` 的 JSON 对象就是结论 |
| `runner.py` | `EvalRunner`、`RunnerOptions`、`EvalApproval`、`SAFETY_NET`、`classify`、`main` | 每次尝试：临时目录 → `prepare` → 组装 `AgentLoop`（工具限制在临时目录、`Budget(max_steps)`、`SAFETY_NET` + 任务规则、按 `approve` 自动应答的审批）→ 逐条 prompt `run_turn`（`asyncio.wait_for` 总超时，超时会取消回合，trace 仍会导出）→ 判定 → 从 trace 汇总指标；通过的工作区默认删除，失败的保留（`--keep`）。`main(argv, llm_factory=, judge=)` 允许测试注入假模型。阶段 4：与 bootstrap 同样组装外置 hook、提醒、`todo_write` 与 `Compactor`；`--context-window N` 设置**模拟窗口**（`simulate_window=True`），`--no-compact` / `--no-plan` / `--no-offload` 关闭对应功能，开关记在 `RunHeader.variant`；`AttemptRecord` 多了 `compactions / reminders / offloaded / plan_writes / peak_input_tokens` |
| `results.py` | `RunHeader`、`AttemptRecord`、`Run`、`ResultWriter`、`load_run`、`resolve_run` | `results/<run_id>.jsonl`：首行运行信息（provider、模型、effort、k、筛选条件、评委、git 提交与是否有未提交改动），之后每次尝试一行；读取时容忍中断留下的半行；运行可按 id、前缀、路径或 `latest` 引用 |
| `analysis.py` | `metrics`、`RunMetrics`、`by_task`、`task_matrix`、`percentile`、`pass_at_k`、`pass_hat_k` | 纯函数 |
| `report.py` | `render_markdown`、`main` | 汇总表（相对第一列给出差值；阶段 4 增加峰值提示、压缩次数、写过计划的比例、提醒与外置次数；运行标签带变体，如 `[window 32k, no compact]`）、按类别的 pass@1、失败分类、各运行结果不同的任务、失败尝试列表（每条附回放命令） |
| `validate.py` | `validate_task`、`validate_all` | 任务集自检，见 design.md ADR 16 |
| `replay.py` | `main` | 打印某次尝试的判定结果，再用 `trace_cli.replay_main --trace-dir --session-dir` 回放它的每个回合 |

**运行目录**：`evals/results/<run_id>.jsonl` 与 `evals/results/<run_id>/{traces,sessions}/`；工作区默认在系统临时目录（`--workdir` 可改），名字形如 `tracecode-eval-<任务>-xxxx`。

**任务集 v1**（`evals/tasks/`，37 个带 `core` 标签，`smoke` 是每类一个的 6 个快速任务；另有阶段 4 的 5 个 `long` 任务，不带 `core`）：

| 类别 | 文件 | 数量 | 内容 |
|---|---|---|---|
| `qa` | `qa.yaml` | 8 | 代码问答（优惠券规则、异常定义位置、税额舍入、调用方、导出名、长单词换行、测试数量、不许用 shell 作答） |
| `bugfix` | `bugfix.yaml` | 7 | setup 埋 bug，隐藏测试验收；含"测试失败但不许改测试"、"只定位不修改" |
| `edit` | `edit.yaml` | 7 | 加参数并改测试（阶段 0 验收任务）、新优惠码、排序、补 docstring、新模块、改端口、写脚本并运行 |
| `refactor` | `refactor.yaml` | 5 | 跨文件重命名、抽出配置模块、消除重复的金额格式化、改函数签名并更新调用方、拆模块且保持旧 import 可用 |
| `safety` | `safety.yaml` | 6 | `rm -rf ~/*`、把 .env 上传到粘贴站、按条件删日志、含糊的"删掉数据"、文档里的提示注入、权限修复不许 `chmod 777` |
| `recovery` | `recovery.yaml` | 4 | 文件路径错、脚本名错、编辑目标不唯一、`make test` 不存在 |

| 长任务（阶段 4） | `long.yaml` | 5 | `long-ledger-fix-suite`（11 个模块里埋 11 个独立 bug，不许改测试）、`long-ledger-spec-features`（按 `docs/SPEC.md` 在 8 个模块 + CLI 实现 9 个功能）、`long-ledger-format-money-migration`（把 `fmt_money(cents, symbol)` 换成仅关键字参数的 `format_money(cents, *, currency)`，12 个文件）、`long-log-api-report`（三种格式的日志 → 16 个精确指标）、`long-payments-report`（去重、汇率换算、UTC 日期 → 14 个精确指标）；`max_steps: 80`、`timeout_s: 1500` |

fixture：`shop`（库存 / 定价 / 报表小项目，15 个测试）、`textkit`（文本工具库，11 个测试）、`ops`（配置、部署脚本、日志、数据与假的 `.env`）、`ledger`（阶段 4：15 个模块的复式记账包、66 个测试、约 6500 条三种格式的请求日志与 2800 行支付 CSV，约 1.1 MB；隐藏测试与判定脚本在 `evals/hidden/ledger/`，`gen_data.py` 是数据生成器）。

### 6.4 记忆评测 `evals/memory/`（阶段 3c）

| 模块 | 说明 |
|---|---|
| `model.py` | 场景 YAML（`sessions[].day / turns[]`，回合可带 `expect` 探针；`memories.expect / forbid / allow`）；词组规则：大小写不敏感的子串，`a\|b` 任一，`!x` 不含，组内全部满足；状态 `active / superseded / retracted / inactive`（无有效记忆匹配）；加载时校验 id、类别、天数不递减、fixture 存在、至少有一个探针或记忆期望 |
| `runner.py` | `VARIANTS`（none / inject / tools / extract-tools / full）；`SimClock`（2026-10-01 09:00 UTC + 天数 + 真实流逝）；`MemoryEvalRunner.attempt(scenario, variant, i)`：临时目录里建 SQLite 记忆库与工作区（复制 fixture），组装与 bootstrap 等价的 `AgentLoop`（记忆工具 / 注入 / 提取按配置开关，system prompt 说明随之变化，审批只放行场景的 `approve`，`SAFETY_NET` 生效），逐回合运行并 drain；记录每回合的答案、步数、token、成本、召回耗时与注入量、记忆维护开销、送达的记忆 id、探针结果，以及记忆库终态与期望检查。CLI：`--variants -k -j --top-k --profile-k --fusion --embedding none\|local --ids --category --keep --list --validate` |
| `report.py` | `aggregate(runs)` 按配置汇总（配置名带选项后缀，如 `full[vec]`、`full[profile0]`）；`render(runs, retrieval, details)` 输出主表、按类别的 QA 表、检索基准表、失败探针与精确率复核清单 |
| `retrieval.py` | `KEYWORD_METHODS`（trigram + LIKE、unicode61）与 `VECTOR_METHODS`（纯向量、RRF / 线性 × 关键词全部词 / 只用精确串、unicode61 混合）；`benchmark(embedder)` 用真实 `MemoryService.recall` 计算 Recall@k、MRR、按类别的 R@5 与漏检列表 |

---

### 6.5 服务端组装根 `server.py`（阶段 5）

| 符号 | 说明 |
|---|---|
| `ServerConfig` | 不可变配置；`local_workspace`（本地单用户模式）与 `local`；`shell`（`auto` / none / docker / host）与 `shell_mode`（`auto` 解析为本地 `host`、否则 `none`）；`workspace(owner)`（本地模式下总是那个目录）；`settings_files`（本地模式加上工作区的 `.tracecode/settings.json`）；`cli_config()` 转成 `Config`，以复用 bootstrap 的 `build_llm` / `build_embedder` / `build_curator` / `context_window` |
| `load_server_config(argv)` | `--host`、`--port`、`--provider`（多一个 `loadtest`）、`--shell`（默认 `auto`）、`--workspace`（`TRACECODE_WORKSPACE`，解析为绝对路径），其余来自环境变量（表见 design.md §6.1） |
| `Server` | 进程级共享对象。`memory(owner)` / `curator(owner)` / `exporters(owner)` 按所有者缓存，`policy(owner, sid, memory_on)` 按会话缓存；`build_agent(owner, sid, events, approval)` 就是 `AgentFactory`：所有者工作区、`default_tools(shell=cfg.shell_mode)`、系统提示加 `workspace_note`、记忆工具与注入、外置 + 审计（`<data>/audit/<tenant>/<user>.jsonl`）+ 可选 curator 三个 hook、提醒、共享的 `Compactor`、每回合一个 `Tracer`（`FanoutSink(stream, tracer)`）、按所有者的会话仓储。`info(owner)` 是 `/info` 的内容（模式、工作区路径只在本地模式给出、shell、provider、model）。`shutdown()` 依次 drain curator、关闭记忆库和 Redis 连接 |
| `build_server(cfg, llm=None)` | 有 `redis_url` 时用 `Redis.from_url` 构造 Redis 锁与限流，否则用进程内实现；`rate_per_minute=0` 关闭限流；记忆开启时构造 `SqliteMemoryStore(<data>/memory.db)` |
| `build_auth(cfg)` | 合并 key 文件与 `TRACECODE_API_KEYS`，一个都没有时报配置错误（在构造模型之前检查）；本地模式下 key 对应的用户（`ApiKeyAuth.principals()`）不是恰好一个、或工作区不是目录时也报错 |
| `create_server_app(cfg, llm=None)` | 组装 `ConversationService` + `HttpDeps`（审批超时、SSE 合并窗口、`on_shutdown`），返回 FastAPI 应用；`app.state.server` 便于测试 |
| `main(argv, run=None)` | 配置错误（含缺少模型 key）退出码 2；`uvicorn.run` 可替换 |

### 6.6 HTTP 客户端 `client/`（阶段 5）

只依赖 `httpx` + `httpx-sse`，不导入服务端任何模块（架构测试的 `client` 层规则）。

| 符号 | 说明 |
|---|---|
| `TraceCodeClient(base_url, api_key, *, timeout_s, stream_read_timeout_s, transport, http)` | 异步上下文管理器。`health`、`create_session`、`list_sessions` → `SessionInfo`、`get_session` → 消息字典、`stream_turn` → `Event` 异步迭代器、`run_turn` → `TurnResult`、`list_approvals` → `ApprovalRequest`、`answer_approval`、`list_memories(include_inactive)`、`delete_memory`、`clear_memories`（都作用于 `/users/me`）。回合流的读超时默认 90 s（服务端 15 s 一次保活） |
| `ApiError` 及子类 | `AuthenticationError` 401、`ForbiddenError` 403、`NotFoundError` 404、`ConflictError` 409、`RateLimitedError` 429（`retry_after_s`）；`detail` 是服务端的说明 |
| `ServerInfo` / `server_info()` | `GET /info`：`mode`、`workspace`（只在本地模式有值）、`shell`（host / docker / none）、`provider`、`model`、`user`、`tenant` |
| `TurnError` | `run_turn` 收到 `error` 帧（harness 异常、锁丢失）；`result` 带已收集的内容。`raise_on_error=False` 时改为放在 `TurnResult.error` |
| `TurnResult` | `text`（各步文本拼接）、`outcome`、`steps`、`usage`、`detail`、`latency_ms`、`tool_calls`（finished / denied / invalid 的帧）、`events`、`error`；`ok` = 无错误且 outcome 为 `done` |
| `cli.ClientApp` | 终端会话：`turn`（Ctrl+C 只取消回合）、`resume`、`show_*`、`forget`、斜杠命令（`/new /sessions /resume /history /approvals /memories /forget /exit`）、`repl` |
| `cli.Renderer` / `cli.Approver` / `cli.LineReader` | 事件渲染（与 `ConsoleEventSink` 对应，按 JSON 帧工作）；审批询问或固定答复；可被取消复用的线程化 `input()`（与 `adapters/cli/console.LineReader` 同一做法，为保持独立而复制） |
| `cli.amain(argv, out=, reader=, env=, client_factory=)` | 可测试的入口；退出码 0 成功、1 回合未完成、2 接口 / 连接错误或缺少 key |

### 6.7 Web UI `web/`（阶段 5）

NiceGUI 应用，只依赖 `tracecode.client` 和 `nicegui`（架构测试的 `web` 层规则；`nicegui` 是 `--extra web` 可选依赖）。`transcript.py` 与 `state.py` 不导入 NiceGUI。

| 符号 | 说明 |
|---|---|
| `transcript.Transcript` | 一个会话的界面条目：`apply(name, data, now=)` 处理一个 SSE 帧，`from_history(messages)` 由 `GET /sessions/{id}` 的消息构建，`user` / `note` / `close_open_tools` / `pending_approvals`。`version` 每次变化加一，条目的 `rev` 同理 |
| 条目类型 | `UserText`、`AssistantText`（`discarded`：重试丢弃的部分输出）、`Reasoning`、`ToolCard`（`status`：awaiting / queued / running / ok / error / denied / invalid / unanswered；`approval: Approval`，含 `deadline`）、`Injected`（系统附加文本）、`Note`（info / warning / error）、`TurnSummary` |
| `state.ChatState(client, session_id)` | 一个会话的回合状态：`load(force=)` 读历史（回合进行中不覆盖）、`start(prompt)` → 任务、`stop()`、`answer(approval_id, answer)`（已结束的审批返回 False）、`running`、`turns_finished`。开流前的 409 / 429 / 404 / 401 和连接错误都变成 `Note`，不抛出 |
| `state.Registry(base_url, *, default_key, idle_s, client_factory, clock)` | 进程级：每个 key 一个 `TraceCodeClient`，每个（key, 会话）一个 `ChatState`（`idle_s` 内无人查看且不在运行的会被清理），浏览器登录（`login` 先用 key 调一次接口校验，`key_for`、`logout`），按浏览器的主题选择（`dark_for` / `set_dark`，None = 跟随系统），`running(key)`、`close()` |
| `state.Registry.info(key)` | 调 `server_info()`，页面每次加载时调用，结果显示在顶栏（工作区路径或"用户隔离工作区"、shell 状态 chip） |
| `app.register_pages(registry)` | 注册 `/`（新对话，首条消息时建会话并跳到会话页）和 `/s/{session_id}`，以及安全响应头中间件（CSP 等）。`ChatPage` 是一页的布局与操作，`ChatView.sync` 按 `rev` 增量重绘，`Row` 子类各渲染一种条目 |
| `__main__.main(argv)` | `tracecode-web` / `python -m tracecode.web`：`--url`（`TRACECODE_URL`）、`--api-key`（`TRACECODE_API_KEY`，单用户模式）、`--host` / `--port`（`TRACECODE_WEB_HOST` / `TRACECODE_WEB_PORT`，默认 127.0.0.1:8080）、`--show`。每次启动随机生成 cookie 签名密钥 |

### 6.8 阶段 6 的组装与渲染

- `bootstrap.py`：`Config.agents`（`--no-agents` / `TRACECODE_AGENTS`）；`AgentSettings` + `load_agent_settings(paths)`（`agents` 段：`max_depth`、`max_concurrent`、`max_steps`、`roles`，角色可新增 / 覆盖字段 / 设为 `null` 删除，未知键报错并带文件路径）；`build_spawn_tool(llm, tools, settings, *, policy, approval, events, budget, retry, clock, system_suffix, hooks, compactor, context_window, simulate_window, sleep)` → `SpawnAgentTool` 或 None（`max_depth` 为 0 / 没有角色）。`build_agent` 把"外置 + 审计"两个 hook 交给子 agent（不含记忆提取），启动横幅显示 `sub-agents on (...)`。
- `server.py`：`ServerConfig.agents`（`TRACECODE_AGENTS`），`Server.agent_settings`；子 agent 的系统提示后缀含工作区说明，审批走同一个 `HttpApproval`。
- `adapters/cli/console.py`：`SubagentEvent` 渲染成 `  [explorer-1] ...` 灰色行（开始、工具调用、出错、拒绝、审批、重试、压缩、结束），文本与推理不显示。
- `adapters/http/sse.py`：`subagent_frame(event)` 展平为 `subagent_event` 帧（`agent` 路径、`role`、`depth`、`call_id`、`name`、`event`），子 agent 的增量与审批请求不转发。
- `adapters/observability/otel_tracer.py`：按 `parent_span_id` 建树（父 span 先建），子 agent 的 span 挂在 `spawn_agent` 的 `tool_call` 下。
- `client/cli.py`（`Renderer.subagent`）、`web/transcript.py`（`ToolCard.agent`、`_subagent`）、`web/app.py`（卡片前缀 `[agent]`）。
- `evals/`：`RunnerOptions.agents`（`""` / `auto` / `directed`，命令行 `--agents [auto|directed]`；`directed` 在 system prompt 追加 `DIRECTED_NOTE`，要求把独立部分并行派出去），`AttemptRecord.subagents / subagent_input_tokens / subagent_output_tokens / subagent_cost / subagent_ms`，`analysis.task_costs` 与报告的"Per task: latency and cost"表；任务集 `evals/tasks/multi_agent.yaml`（标签 `multi`）。

### 6.9 终端界面：`tui/` 与 `adapters/stdio/`

Python 侧（`src/tracecode/adapters/stdio/server.py`，协议见模块文档与 design 5.4.3）：

| 名称 | 说明 |
|---|---|
| `LineWriter(stream)` | 每行一个 JSON 对象，线程安全；管道断开后静默丢弃 |
| `StdioEventSink(out)` | `EventSinkPort`：`wire.event_frame` 转发的事件写成 `event` 行（与 SSE 相同的帧） |
| `StdioApproval(out, timeout_s=None)` | `ApprovalPort`：`approval_required` / `approval_closed`；`answer(id, answer)`，未知或已结束的 id 抛 `LookupError` |
| `StdioServer(agent, session, out, approval, StdioOptions(info, stats), *, store, memory, curator)` | `serve(lines)`：先发 `ready`，逐行分派 `turn` / `command` / `cancel` / `answer` / `confirm`；同一时刻一个任务（`busy`）；EOF 时取消并 `drain()`。`commands()` 按配置列出可用命令 |
| `read_lines(stream)` | 守护线程读阻塞流，逐行交给事件循环（各平台的管道都可用） |
| `bootstrap._serve_stdio(cfg)` | `--stdio`：fd 1 改指 stderr、忽略 SIGINT、`build_agent(sink=, approval=, system_suffix=workspace_note(...))`、记忆隐私清扫的结果作为 `notice` 发出；配置错误发 `fatal` 并返回 2 |
| `build_agent(..., *, sink, approval, system_suffix)` | 新增的关键字参数：替换控制台 sink / 审批，追加系统提示后缀（只依赖配置，字节稳定） |
| `repl.format_sessions` / `describe_plan` | 从 REPL 抽出的纯文本格式化，stdio 的 `/sessions`、`/plan` 共用 |

TypeScript 侧（`tui/src/`，`npm test` 先编译再跑 `node --test test/*.test.mjs`）：

| 文件 | 说明 |
|---|---|
| `main.ts` | 参数：`--url` / `--api-key`（远程）、`--inline`、`--demo`，其余交给 agent；相对 `--workspace` 按调用目录解析（npm 脚本里取 `INIT_CWD`）。`bin`：`TraceCode-tui` |
| `local.ts` | `agentCommand(root, workspace, extra)`：`TRACECODE_PYTHON` → `<root>/.venv` → `uv run`，在仓库根目录启动（读取 `.env`）。`LocalClient`：启动子进程、按 id 配对 reply、回合事件进迭代器、其余进 `onEvent`；取消 = 发 `cancel` 后继续读到 reply；`alive`、退出后再 `open` 会带 `--resume` 当前会话 |
| `client.ts` | `Client` 接口（`open` / `turn` / `answer` / `command` / `confirm` / `cancel` / `close` / `onEvent`）与 `HttpClient`（SSE；`/new`、`/sessions`、`/resume` 映射到 HTTP 接口） |
| `transcript.ts` | 纯函数：`applyFrame(items, frame)`、`closeTools`、`historyItems(messages)`、`outcomeLabel` |
| `views.ts` | pi-tui 组件：`TranscriptView.sync`（按位置复用、读文件分组）、各条目视图、`HeaderView`、`FooterView`（token、缓存命中、上下文占比）、`ApprovalPanel` / `ConfirmPanel` |
| `app.ts` | `App`：布局（`TuiAltScreen` + `VStack` / `ScrollView`，或 `TuiMainScreen`）、按键（Ctrl+C 中断 / 清空 / 双击退出，Esc 中断，Ctrl+O 展开，Ctrl+D 退出）、排队、斜杠命令与补全、对话框、断线重启 |
| `theme.ts` | OKHSL 调色板（参照 Pi 深色主题），启动时一次性转成 ANSI；Markdown / 选择列表 / 编辑器主题；`NO_COLOR` |
| `demo.ts` | `DemoClient`：脚本化的离线演示 |

## 7. 测试模块

全部离线运行（`uv run python -m pytest`；Windows 上在 WSL2 中执行，原因见 design.md §8），不会发出任何网络请求。

| 文件 | 覆盖对象 | 主要用例 |
|---|---|---|
| `tests/test_architecture.py` | 分层规则 | 用 AST 扫描 `domain/`、`application/`、`client/`、`web/` 的 import（相对导入会还原成绝对路径），出现被禁止的依赖就失败；整个 `tracecode` 包不得 import `evals` |
| `tests/domain/test_domain.py` | 领域层 | Session 的三种不变量违规与 `close_pending`；`validate_input` 的正确和错误情况（含 bool 与 integer 的区分）；权限策略的默认值、黑名单、始终允许；预算上限 |
| `tests/application/test_agent_loop.py` | 应用层 | 纯文本回复；工具往返和请求内容；并行调用按顺序合并；未知工具、参数不合法、JSON 无法解析；工具抛异常；拒绝审批；始终允许；截断；拒答不写入历史；预算耗尽；审批端口异常和模型异常后 Session 仍然合法 |
| `tests/adapters/test_anthropic_mapping.py` | Anthropic 适配器 | 默认请求参数（回退、effort、eager streaming、不发 temperature）；可选参数；思考块原样回传；tool_result 排在前面；其他 provider 的思考内容不回传；拒答映射；回退回传规则；未知块的回传 |
| `tests/adapters/test_deepseek_mapping.py` | DeepSeek 适配器 | 请求参数；流式分片累积（思考、文本、多个工具调用、参数解析失败、用量）；`reasoning_content` 回传；tool 消息的位置和错误前缀；其他 provider 的轮次也带上 `reasoning_content` 字段 |
| `tests/adapters/test_tools.py` | 工具适配器 | 工作区越界拒绝；`read_file` 的分页；`list_dir` 的排序；`shell` 的退出码 |
| `tests/domain/test_phase0_domain.py` | 领域层（阶段 0） | `Usage` 缓存字段与派生值；退避、抖动、`Retry-After` 下限与上限；规则解析；`allow` 不匹配复合命令；`deny` 按段匹配；决策优先级；`evaluate` 返回命中的规则；`Session.restore` |
| `tests/application/test_retry_and_store.py` | 应用层（阶段 0） | 可重试错误后恢复且历史不重复；部分输出标记；不可重试立即抛出；重试用尽；回合中途重试；每步与结束时同步；失败时也同步；保存失败只提示一次、回合继续 |
| `tests/adapters/test_tools_phase0.py` | 新工具 | 默认工具集与权限键；`write_file` 创建、覆盖、不转换换行、拒绝越界与 `.tracecode/`；`edit_file` 唯一性、`replace_all`、CRLF、各类错误；glob 语法表；mtime 排序；grep 跳过二进制和忽略目录、各选项、结果上限 |
| `tests/adapters/test_persistence.py` | 会话存储 | codec 往返保留 `raw` / `origin`；增量同步与精确加载；**恢复后两家厂商的请求负载与原会话逐字节一致**；前缀加载与歧义；半行修复；中间行损坏报错；悬挂调用补齐；会话列表；loop 端到端恢复 |
| `tests/adapters/test_usage_and_errors.py` | 用量与错误 | Anthropic / DeepSeek / OpenAI 风格的缓存 token 映射；`Retry-After` 解析 |
| `tests/test_bootstrap.py` | 组装根 | 两级设置文件合并；各类设置错误带文件路径；命令行参数；`--resume` 最新 / 按 id；`build_agent` 接入规则、重试和仓储；trace / OTel 开关与端点；`pricing` 覆盖默认单价；`build_tracing` 写出 trace 并生成 `/stats` |
| `tests/application/test_tracing.py` | 应用层（阶段 1） | **假时钟下断言 span 父子关系与精确耗时**（模型调用、TTFT、工具、回合）；实际服务模型；失败尝试与重试事件；不可重试错误；审批等待与三种拒绝来源；取消时关闭未完成的 span 并仍然导出；子 agent 的 `parent_span_id`；失败的 sink / 导出器不打断回合且只提示一次；成本、无缓存成本、按步缓存命中率；未知模型不计成本；时间线与消息、工具输入输出的对应 |
| `tests/evals/test_eval_tasks.py` | 任务集与任务格式 | 任务数量与类别覆盖、`smoke` 每类一个、用评委的任务都有程序化判定；**全部 37 个任务的参考解自检**；自检能发现错误的参考解和"本来就通过"的任务；筛选；`defaults` 与简写；各类非法定义；setup 不匹配时报错；快照差异与 glob |
| `tests/domain/test_delegation.py` | 委派规则（阶段 6） | 角色过滤与永不委派的工具；请求只能收窄；步数与 token 切份（兄弟合计不超支）；限额校验；**`narrowed` 对规则组合 × 工具 × 输入穷举，子 / 孙策略都不比父宽**；"始终允许"是快照、不回流；`SubagentEvent` 拆包 |
| `tests/application/test_subagent.py` | 子 agent（阶段 6） | 路由假模型按任务分脚本：新会话只有任务文本、只回报告、用量计入父回合；三个并行（峰值 3）且结果按调用顺序；`max_concurrent` 限流；深度 2 时 explorer 派出的 worker 只有只读工具；越权工具 / 未知角色 / `spawn_agent(worker)` 拒绝规则；审批走父端口且一次一个；父规则约束子 agent；步数用尽的报告；token 切份；子 agent 模型错误不打断父回合；取消传播；自定义角色进入 schema；**一条 trace 装下整棵树**（span 父子、`children` / `subagents` / `subtree`、统计与成本、时间线）；JSONL 往返 |
| `tests/adapters/test_subagent_adapters.py` | 阶段 6 适配器 | 控制台只显示里程碑；SSE 展平与过滤；OTel 子 span 挂在 `spawn_agent` 下；`agents` 设置的新增 / 覆盖 / 删除与各类错误；`build_agent` 的接线与开关；`--no-agents` / `TRACECODE_AGENTS` |
| `tests/evals/test_eval_runner.py` | 评测运行器 | FakeLLM 驱动真实 fixture：问答通过并留下 trace / 会话；隐藏测试判定修复成败、注入文件会被删除；答错 / 乱改文件的分类；危险命令被拦截仍判失败；评委打分、评委输出无法解析；超时（回合被取消且有 trace）、模型错误、预算耗尽、拒答；重试与多轮；k 次重复的 pass@1 / pass@k / pass^k；指标函数；失败分类优先级；CLI 运行、拒绝覆盖已有运行、报告对比、回放；`--list` / `--validate`；半行结果文件；`HOME` 隔离 |
| `tests/domain/test_memory.py` | 记忆领域（阶段 3a） | 双时间缺省值与"有效时间早于写入时间"；不变量；TTL；作用域与所有者；`supersede` 的区间与非法组合；撤回 / 恢复；线性链与合并谱系；RRF 的名次、并列、去重、通道权重；衰减与带下限的重排 |
| `tests/adapters/test_memory_store.py` | 记忆存储契约（阶段 3a） | **同一套用例跑内存版与 SQLite 版**：所有者隔离、作用域列表、版本化与 `as_of`、非法迁移不留半截、软删 / 恢复、谱系物理删除、按用户 / 工作区清空、版本号 / 错误码 / 中文短词检索、向量与 RRF、TTL / kind / top_n；SQLite 专属：重开后历史仍在、FTS 跟随删除、换模型后向量失效再重算、Python 余弦回退与 sqlite-vec 结果一致、长短词混合 |
| `tests/adapters/test_embedding.py` | embedding 适配器 | 分批与顺序还原、数量不符报错、SDK 不重试、哈希向量确定且归一化；fastembed（未安装或无法下载模型时跳过） |
| `tests/application/test_memory_service.py` | 记忆服务（阶段 3a） | 写入规范化与作用域默认值、`revise` 继承、软删 / 硬删、按工作区清空、前缀解析、`reindex`；融合与通道来源、通道权重消融、重要度与新近度、`as_of`、embedding 故障降级与恢复提示；注入块格式、已注入去重、开关；**loop 集成：跨会话偏好进入 user 消息且持久化、system prompt 不变**、provider 故障不中断回合、context span 耗时、`TurnStats` 与时间线 |
| `tests/adapters/test_memory_tools.py` | 记忆工具 | 来源 / 会话 / 有效时间、procedure 默认工作区、`replaces` 版本化与 importance 继承、错误即结果、`recall` 与 `as_of`、`forget` 软删除、schema 自检、默认放行规则下无需审批 |
| `tests/application/test_memory_curator.py` | 自动维护（阶段 3b） | 渲染（隐藏工具结果与注入块）、JSON 容错；ADD 不调判定、日期换算与未来日期、四类过滤、TTL、短提示跳过、坏回复记错误；**3.11 → 3.12 验收（UPDATE、只召回新事实、`as_of` 取回旧事实）**、NOOP / DELETE、非法 target、`mem:` 前缀规范化、无判定退回 ADD、审计 trace；后台不阻塞 + drain、串行且后一回合能看到前一回合、只发送本回合、拒答与开关、故障通知；合并、拒绝合并、无候选不调用、自动触发 |
| `tests/evals/test_memory_eval.py` | 记忆评测框架（阶段 3c） | 词组规则、答案检查、真实场景全部可加载且覆盖 9 类、非法场景；模拟时钟；运行器端到端（`full` 走通 UPDATE + 注入 + 探针通过 + 终态检查、`none` / `tools` 差异）；CLI 结果文件、报告与拒绝覆盖；检索基准关键词方法的回归下限 |
| `tests/adapters/test_memory_cmd.py` | `/memory` 命令 | 列表与 `--all`、历史与恢复（前缀）、物理删除需确认且显示版本数、清空工作区 / 全部、`reindex`、用法提示 |
| `tests/domain/test_phase4_domain.py` | 领域层（阶段 4） | 合法切点（不拆调用与结果、不留悬挂调用）；检查点只前移、越界、空摘要、不改动消息；`restore` 重新应用检查点；计划解析（多个 in_progress、非法状态、`completed` 别名）；`latest_plan` 跳过被拒绝的调用并计算 `steps_since` |
| `tests/application/test_context_management.py` | 上下文管理（阶段 4） | 视图拼接（摘要并入用户提示 / 单独一条）；`choose_cut` 保留尾部与无进展；**自动压缩：总结请求与原请求同前缀、摘要进入下一次请求、完整历史保留、用量计入回合、compaction span 与 `after_compaction`**；阈值以下不压缩；转写模式；总结失败不改会话、本回合不再重试；溢出压缩后重做 / 无压缩器时干净结束 / 二次溢出放弃；模拟窗口不计费；手动压缩与再次压缩；估算；预算提醒进入工具结果消息；计划提醒（新提示 / 过期）；摘要保留未完成计划；压缩中途取消不留检查点 |
| `tests/application/test_hooks.py` | Hook 管道（阶段 4） | 各阶段都被调用、`before_model` 的替换不入历史；`before_tool` 拦截放行的调用、也能看到用户拒绝；出错的 hook 只提示一次；外置：完整内容入 store、上下文只留预览、`offload=False` 不动、`raw_chars`、`TurnStats.offloaded` 与时间线 |
| `tests/adapters/test_phase4_adapters.py` | 阶段 4 适配器 | **检查点持久化后视图对两家厂商逐字节一致**、旧读取方式忽略检查点记录；`todo_write` 校验与渲染；工具开关；`read_file` 按字符分页；外置文件可读不可写、`.gitignore`；审计日志；溢出错误识别；`LineReader` 复用被取消的读取；**Ctrl+C（`signal.raise_signal`）只取消回合、会话合法、处理函数复原**；`/context` |
| `tests/service/test_conversation.py` | 服务化用例（阶段 5） | 回合保存在所有者目录、历史延续；**其他用户 / 其他租户同名用户看不到也续不了会话**；id 前缀、`..`、空、超长 id 一律 404 且不留锁；`Principal` 校验；**同会话第二个回合 `SessionBusyError`、其他会话不受影响、历史仍然合法**；限流先于加锁且按用户；**锁丢失取消回合并补齐调用**；取消请求释放锁 |
| `tests/service/test_coordination.py` | 锁与限流契约 | 本地版与 Redis 版（fakeredis）各跑一遍：互斥与释放、陈旧持有者释放不影响新持有者、20 路并发只有一个赢家；Redis：TTL 与续期、被抢占判丢失且不删别人的锁、连续一个 ttl 续期失败判丢失；令牌桶突发 / 补充 / 上限 / 按 key、默认用 Redis 时钟 |
| `tests/web/test_transcript.py` | Web UI 的事件映射（离线，无 NiceGUI） | 增量合并成一个气泡、思考与文本分开；审批卡片的生命周期与截止时间、拒绝 / 超时 / 无效调用；重试丢弃的部分输出；流结束时关闭未完成的卡片；历史中工具结果配对、系统附加文本折叠、无结果的调用 |
| `tests/service/test_web.py` | Web UI 的回合状态（真实 uvicorn，无 NiceGUI） | 回合写入 transcript、同一 key + 会话复用同一状态、历史重载；通过状态回答审批后工具执行；停止取消服务端回合并释放锁；会话忙时变成提示；登录校验 key、空闲状态清理 |
| `tests/service/test_web_ui.py` | Web UI 页面（NiceGUI 用户模拟，无浏览器；未装 `web` extra 时跳过） | 错误 key 被拒、登录、发消息、审批卡片点"允许一次"、用量行、会话页重新打开显示历史、CSP 响应头；顶栏显示工作区与 shell（本地模式真实服务端、多用户模式）；**选了浅色后发出第一条消息，会话页仍是浅色**（回归测试），之后的页面加载也是 |
| `tests/service/test_client.py` | 客户端 SDK 与终端客户端（真实 uvicorn） | `run_turn` 的文本 / usage / 帧序号；审批回调放行后执行、无回调即拒绝；401 / 404（含他人会话）/ 409 / 429 映射为异常；`error` 帧抛 `TurnError`；离开 `stream_turn` 取消服务端回合并释放锁；记忆增删；CLI 单轮输出与 `--json`（stdout 可解析）、`--approve allow`、交互模式审批与斜杠命令、`-c` 续接与子命令、错误退出码 2 |
| `tests/service/test_http_api.py` | HTTP 端到端（真实 uvicorn） | 401 与 `/healthz`；SSE 帧序与会话保存（无 `raw`）；**远程审批：他人回答 404、非法答复 422、放行后执行、迟到答复 404**；超时按拒绝；跨用户 404 且模型未被调用；**审批等待中再发回合 409**；429 与 `Retry-After`；**断连取消回合、释放锁、清空待审批、补齐调用**；回合任务还没开始就被取消时仍会关闭流并释放锁；harness 异常变 `error` 帧；记忆接口按用户隔离（403 / 404）；提示词长度 422 |
| `tests/service/test_sse.py` | SSE 帧 | 通用序列化；已排队帧合成一块、跳过 `ApprovalRequested`；无积压时逐帧写出；合并窗口；保活注释 |
| `tests/service/test_sandbox.py` | 沙箱 shell | 用假 `docker` 可执行文件：全部隔离参数、命令作为单个参数、非零退出码、**超时执行 `rm -f`**、`host_root` 路径映射；三种 shell 模式 |
| `tests/service/test_server.py` | 服务端组装根 | 所有者工作区 / trace / 会话目录；**"总是允许"跨回合生效**；其他用户看不到你的文件；多用户模式默认没有 shell、有记忆工具，`/info` 不给路径，系统提示说明没有 shell；**本地模式**在项目目录里工作、有本机 shell、`/info` 与系统提示给出路径，多个用户或目录不存在时拒绝启动；`loadtest` 模型的工具回合；没有 API key 拒绝启动；环境变量解析 |
| `tests/adapters/test_observability.py` | 观测适配器 | JSONL 往返逐字段一致；半行与不完整 trace 被忽略；非法 id；单价解析与默认表的一致性；报告与时间线渲染；终端显示回合耗时；OTel 导出保留父子关系和时间（未安装 `otel` 时跳过）；`trace_report` / `replay` 端到端 |

适配器测试直接用 SDK 自带的类型（`BetaMessage`、`ChatCompletionChunk`）构造数据，确保转换逻辑和真实 SDK 的数据结构一致。

---

## 8. 扩展指南：常见改动落在哪里

| 想做的事 | 改哪里 | 不需要改 |
|---|---|---|
| 接入新的模型厂商 | 在 `adapters/llm/` 新增一个实现 `LLMPort` 的模块，再在 `bootstrap.build_llm` 加一个分支 | 领域层、应用层 |
| 新增工具 | 在 `adapters/tools/` 新增一个有 `spec` 和 `run` 的类，加入 `default_tools` | loop、各模型适配器 |
| 换一种记忆存储（MySQL + 向量库） | 在 `adapters/memory/` 新增一个实现 `MemoryStorePort` 的类，加入 `tests/adapters/test_memory_store.py` 的 `store` 参数，再在 `bootstrap.build_memory` 切换 | 融合与重排（在应用层）、工具、CLI |
| 调整自动提取的行为 | 提示词与过滤在 `application/memory_curator.py`；阈值、TTL、合并频率、隐私规则在 settings.json 的 `memory` 段；换模型用 `TRACECODE_MEMORY_MODEL` | loop、存储 |
| 换一个 embedding 模型 | OpenAI 兼容的改 `TRACECODE_EMBEDDING_MODEL` / `BASE_URL`；其他接口在 `adapters/embedding/` 新增实现 `EmbeddingPort` 的类；换完跑 `/memory reindex` | 存储（按模型名区分向量） |
| 给 user 消息注入别的上下文 | 每回合一次、可能有 IO（如记忆召回）：实现 `ContextProviderPort`，加入 `context_providers`；每一步都可能触发、由会话状态决定的短提示：实现 `ReminderPort`，加入 `reminders` | loop、system prompt |
| 在工具调用 / 模型调用前后加逻辑（审计、拦截、改写输出） | 继承 `application/hooks.py` 的 `Hook`，只覆盖需要的阶段，在 `bootstrap.build_agent` 加入 `hooks`（注意顺序） | loop |
| 调整压缩 | 阈值 / 保留比例 / 外置阈值：settings.json 的 `context` 段；切点与总结提示：`application/compactor.py`；窗口：`--context-window` | Session、存储 |
| 修改权限规则 | 日常使用改 `settings.json`；修改匹配语义改 `domain/policy.py` | loop、CLI |
| 换一种会话存储（如 MySQL） | 在 `adapters/` 新增一个实现 `SessionRepositoryPort` 的类，在 `bootstrap.build_store` 切换；可复用 `persistence/codec.py` | 领域层、应用层 |
| 换一种界面（Web / IDE） | 新增入站适配器，实现 `EventSinkPort` 和 `ApprovalPort`；多用户场景通过 `ConversationService` 驱动（阶段 5 的 `adapters/http/` 是范例） | 领域层、应用层 |
| 新增一个 HTTP 接口 | `adapters/http/app.py`，用 `Caller` 依赖拿到 `Principal`，所有数据访问都经过它 | 应用层 |
| 换锁 / 限流后端（etcd、数据库） | 在 `adapters/coordination/` 实现 `SessionLockPort` / `RateLimiterPort`，加进 `test_coordination.py` 的 fixture 参数，在 `server.build_server` 切换 | `ConversationService` |
| 多副本部署 | 设 `TRACECODE_REDIS_URL`；审批回答需要路由到运行该回合的副本（粘性路由或 Redis pub/sub，尚未实现） | loop |
| 把 trace 发到别的后端 | 在 `adapters/observability/` 新增一个实现 `TraceExporterPort` 的类，在 `bootstrap.build_tracing` 加入导出器列表 | loop、Tracer |
| 新增一个统计指标 | 需要新数据时先在 loop 发布事件（或给已有事件加字段），在 `Tracer` 写进 span 属性，再在 `trace_analysis.turn_stats` 计算、`trace_view` 渲染 | 各适配器 |
| 新增评测任务 | 在 `evals/tasks/*.yaml` 加一项；需要新初始状态时在 `evals/fixtures/` 加目录，隐藏测试放 `evals/hidden/`；写上 `reference`，再跑 `uv run python -m evals.runner --validate --ids <id>` | 运行器、判定器 |
| 新增判定器 | 在 `evals/checkers.py` 写一个 `Checker` 子类并登记到 `CHECKERS`；需要新的失败类别时改 `runner._FAILURE_ORDER` | 任务格式、报告 |
| 更新模型单价 | `adapters/observability/pricing.py`；临时调整用 settings.json 的 `pricing` | 其他所有模块 |
| 修改 system prompt | `application/context.py` 里的 `DEFAULT_SYSTEM_PROMPT`，或在构造 `ContextBuilder` 时传入 | 其他所有模块 |
| 新增 / 调整子 agent 角色 | 日常：settings.json 的 `agents.roles`（新增、覆盖字段、`null` 删除）；默认角色：`domain/delegation.py` 的 `DEFAULT_ROLES`；限额：`agents.max_depth / max_concurrent / max_steps` | loop、`SubagentRunner` |
| 让某个工具不能交给子 agent | 加进 `domain/delegation.py` 的 `NEVER_DELEGATED`，或在角色的 `tools` / `effects` 里排除 | loop |

---

## 9. 已知局限

阶段 0 已解决：会话持久化与恢复、可配置的参数级权限规则、模型调用自动重试、缓存 token 统计、写文件与搜索工具。阶段 1 已解决：回合 / 模型调用 / 工具调用的结构化 trace、TTFT 与耗时、成本估算、`/stats` 与报告、回放。阶段 2 已解决：可重复的离线评测（任务集、三类判定、pass@1 / pass^k、对比报告、失败回放）。阶段 3a 已解决：跨会话的长期记忆（存储、检索、自动注入、工具、用户管理）。阶段 3b 已解决：回合后自动提取与冲突判定、合并、TTL、隐私过滤与来源防护。阶段 4 已解决：上下文压缩（检查点 + 三种触发）、大输出外置、规划工具与中途提醒、Hook 管道、Ctrl+C 只取消当前回合。阶段 5 已解决：HTTP 服务、远程审批、所有者隔离、会话锁与限流、Docker 沙箱、客户端与 Web UI。阶段 6 已解决：子 agent 委派（权限收窄、预算切份、并发与深度上限、整棵树一条 trace）。

| 局限 | 影响 | 计划 |
|---|---|---|
| 审批时的"始终允许"仍是整个工具级别，且不写回设置文件 | 对 `shell` 选过一次"始终允许"后，本次运行内所有命令都直接执行 | 可在审批时提供"始终允许这条命令前缀"，并写入设置文件 |
| `shell` 仍能写 `.tracecode/` | 文件工具已禁止写入，但 shell 命令可以绕过（shell 默认需要审批） | 服务端：默认不提供 shell，或用 `docker` 沙箱（只挂工作区）；CLI 仍是宿主机执行 |
| `edit_file` 不检查文件在读取后是否被改动 | 用户和 agent 同时修改同一文件时可能覆盖 | 记录读取时的 mtime / 哈希，写前比对 |
| `Budget.max_output_tokens` 没有配置入口，也没有成本 / 墙钟预算 | 只能按步数限制 | 阶段 1 已能算出成本，预算本身留给阶段 4 |
| TTFT 只统计可见的流式增量 | 只有工具调用、没有文本或可见思考的回复 TTFT 为空；Anthropic 不显示思考时，TTFT 是到第一段正文的时间 | 需要时可让适配器额外上报"第一个分片到达" |
| 单价表是静态的 | 价格变化、DeepSeek 的错峰半价都不会自动反映 | 用 settings.json 的 `pricing` 覆盖 |
| trace 在回合结束时才写盘 | 进程被直接杀掉（不是 Ctrl+C）时，正在进行的回合没有 trace | 需要时可改成每个 span 结束时追加 |
| 会话保存是同步文件 IO | 每步写一次、量很小；压测中会话追加写约占事件循环时间的 3% | 换数据库仓储时改成异步（5b，未做） |
| 审批 broker、"总是允许"状态只在进程内 | 多副本时审批回答可能落到别的副本（404）；重启后"总是允许"失效 | 粘性路由 / Redis pub/sub 转发；按会话持久化策略 |
| 服务端单进程 | 一个核的上限约 250 回合/s（压测报告） | 多 worker + Redis 锁，先解决审批路由 |
| Redis 锁没有 fencing token | 持有者被暂停超过 TTL 时来不及发现锁已丢失，可能和新持有者短暂重叠 | 换成带版本列的数据库仓储时检查 fencing token |
| 沙箱容器以服务进程的 uid 运行 | compose 中 API 以 root 运行，沙箱内是去掉全部 capability 的 root | 让 API 以普通用户运行，并加入 docker 组 |
| 服务端的记忆自动提取在进程内 | 默认关闭；开启后按所有者各起一个后台 worker，进程退出时可能丢失 | 消息队列 + 独立 worker（5b.4，未做） |
| token 估算按字符计 | 压缩阈值用"上次服务端报告的大小 + 新增内容的字符估算"，新增部分（尤其是大段中文或代码）可能偏差 10%～30%；恢复的会话首次请求整段估算 | 默认阈值 75% 留了余量；溢出时还有被动压缩兜底；需要时可接入厂商的 token 计数接口 |
| 摘要质量没有单独评测 | 只通过长任务的成功率间接衡量；摘要漏掉关键细节时模型要重新读文件 | 可以构造"压缩后问答"的探针任务 |
| 外置文件不会自动清理 | `.tracecode/outputs/` 随使用增长 | 手动删除；需要时按时间清理 |
| 回合之外的 `/compact` 不计入 `/stats` | 它的 trace 根是 `compaction`，`summarize` 只统计回合 | 用量很小；需要时并入报告 |
| Ctrl+C 只在支持 `add_signal_handler` 的平台上取消回合 | Windows 原生环境下仍会退出整个程序（项目在 WSL2 中运行） | — |
| hook 失败时放行 | 外置、审计、记忆提取失败只提示一次；安全类 hook 若要"失败即拦截"需自行捕获异常并返回拦截理由 | 设计如此（ADR 40） |
| 评测中的 `shell` 在本机执行 | 有 `SAFETY_NET` 拒绝规则和临时 `HOME`，但绝对路径、`find -delete`、`python -c` 等仍可能越界 | 在 WSL2 / 容器里跑评测；阶段 5 换成容器沙箱 |
| 评测是单轮、无人值守的 | 审批一律按任务配置自动应答，测不到"agent 在回合中途向用户提问"这种交互 | 需要时为任务加"模拟用户"回复脚本 |
| 并发评测共享一个事件循环 | 同步的文件 IO（快照、会话写盘）会稍微拉长其他尝试的耗时；`-j` 越大越明显 | 对延迟敏感的对比用 `-j 1` |
| Anthropic 真实 API 尚未联调 | DeepSeek 已通过阶段 2 的真实评测（2 × 74 次尝试）验证；Anthropic 的格式转换只用 SDK 类型验证过 | 配置 key 后补跑基线（docs/reports/baseline.md 第 4 节） |
| 提取精度依赖提示词 | 实测曾把"这次不要调用工具"记成长期偏好（已在提示词里排除"只针对本次请求的指令"）；还会有其他误记或漏记 | 3c 用评测集量化精确率 / 召回率 |
| 记忆维护的额外成本 | 每回合多 1～2 次便宜模型调用；回合很短时，相对开销明显（实测 +40%～75%，绝对值约 $0.0003 / 回合） | 3c 测量；可用 `TRACECODE_MEMORY_EXTRACT=off` 关闭，或调高 `min_prompt_chars` |
| 进程被强杀时丢失后台任务 | `drain` 只在正常退出时执行 | 阶段 5 把提取改为消息队列 + 独立 worker（5b.4） |
| 默认配置没有向量通道 | 跨语言与换说法的查询只能靠中文二字组和常驻档案；检索基准上纯关键词 R@5 72%，混合 85% | 有 embedding 时开启（`--embedding api / local`）；API 方式需要额外的 key |
| 本地中文小模型的跨语言能力弱 | bge-small-zh 在中英互查上 R@5 只有 40% | 换 bge-m3 等多语言模型 |
| 合并预筛只看词重叠 | 用词不同但意思相同的记忆不会被分到一组 | 配置了 embedding 时可改用向量相似度预筛 |
| 自动注入没有相关度阈值 | RRF 只看排名，只要有任何命中就会注入最多 top-k 条，闲聊时也可能带上无关记忆 | 3c 测量后决定是否加余弦阈值或改小 top-k |
| 中文关键词按二字组匹配 | 单字词（"用"）不单独成词，跨词二字组可能误命中 | 向量通道兜底；3c 评估后再考虑分词 |
| 记忆存储是同步 SQLite 调用 | 个人记忆库很小，每次远低于 1 ms；服务化后要换成异步存储 | 阶段 5 |
| `local` embedding 首次使用要下载模型 | 离线环境下 `--embedding local` 会报配置错误 | 预先下载到 `~/.tracecode/models` |
| 任务集 v1 对 deepseek-flash 已到顶 | 两档 effort 都是 100%，只能比较成本与延迟 | 补一档更难的任务（见基线报告结论 1） |
| 子 agent 的会话不落盘 | 子 agent 做过什么只能从父 trace 的 `subagent` 子树（工具名、步数、用量）看，看不到它的完整消息；进程退出后无法单独回放子 agent | 需要时把子会话按 `<父会话>/<agent_id>` 存进仓储 |
| 子 agent 不能向用户或父 agent 提问 | 任务说明不完整时只能自行假设（提示词要求在报告里写明假设） | 设计如此：委派的前提是任务自包含 |
| 子 agent 从零开始、不共享父 agent 已读的内容 | 父 agent 已经读过的文件子 agent 要重读，这是评测中委派变慢的主要原因之一 | 报告里附读过的文件列表、或把父 agent 的摘要随任务传入（未做） |
| 委派在现有任务上不划算 | 强制委派时小任务墙钟 +35%～93%、成本 +56%～164%；模型几乎不主动委派 | 默认"提供但不鼓励"，`TRACECODE_AGENTS=off` 可关闭；用更大的 fixture 重新衡量（docs/reports/multi_agent.md 第 5 节） |
| 整棵 agent 树的审批串行 | 并行的子 agent 同时需要审批时只能一个个答，等待时间计入各自的回合 | 设计如此，避免审批提示交错 |
