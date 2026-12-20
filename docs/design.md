# TraceCode Agent Harness 设计文档

> 版本：v0.6（M1 骨架 + 阶段 0–4 + 阶段 5 服务化：HTTP / SSE、远程审批、鉴权、会话锁与限流、数据隔离、沙箱、压测 + 阶段 6 多 Agent 协作） · 语言：Python ≥ 3.12 · 包管理：uv
> 结构图见 [architecture.md](architecture.md)，按阶段的技术总结见 [technical-report.md](technical-report.md)
> 模型适配：Anthropic（Claude）、DeepSeek

---

## 1. 目标与非目标

**目标**

- 自建、可测试、可替换模型的 agent harness：agent loop、工具调用、权限、会话都由自己掌控。
- 用 **领域层 / 应用层 / 适配层** 分层，使"agent 是什么""agent 怎么跑""agent 跟谁打交道"三件事彼此隔离。
- 同一套 loop 可接入多个模型厂商（M1：Anthropic、DeepSeek），切换模型只需改配置。
- 整个 agent loop 可用 `FakeLLM` 离线测试，不消耗 token。

**非目标（M1 阶段）**

- 不做 UI 框架、不做 Web 服务、不做多 agent、不做上下文压缩（见 §9 路线图）。

---

## 2. 分层总览

```
┌───────────────────────────────────────────────────────────────┐
│ 适配层 adapters/                                               │
│  入站: cli/, http/     出站: llm/anthropic, deepseek, fake      │
│                              tools/fs, search, shell, sandbox,  │
│                                    todo, outputs, memory_tools, │
│                                    spawn（阶段 6）               │
│                              persistence/jsonl                  │
│                              memory/sqlite, in_memory           │
│                              embedding/openai, local, fake      │
│                              observability/jsonl, otel, audit   │
│                              coordination/local, redis（阶段 5） │
│        │ 调用用例                         ▲ 实现端口            │
├────────▼──────────────────────────────────┼───────────────────┤
│ 应用层 application/                                             │
│  用例: AgentLoop.run_turn · ConversationService.open_turn       │
│  支撑: ToolRegistry · ContextBuilder · Compactor · HookPipeline │
│        Reminders · MemoryService · MemoryCurator               │
│        SubagentRunner · SerialApproval（阶段 6）                │
│  观测: Tracer, FanoutSink, summarize, build_timeline           │
│  端口: LLMPort · ToolPort · ApprovalPort · EventSinkPort       │
│        ContextProviderPort · OutputStorePort · ClockPort       │
│        SessionRepositoryPort · SessionLockPort · RateLimiterPort│
│        MemoryStorePort · EmbeddingPort · TraceExporterPort     │
├────────┬──────────────────────────────────────────────────────┤
│        ▼ 使用                                                  │
│ 领域层 domain/（纯 Python，零第三方依赖，无 IO）                  │
│  Message/Block · Session/Checkpoint · ToolSpec/校验 · Policy   │
│  Budget · RetryPolicy · Usage · ModelPrice · Event             │
│  MemoryItem/Ranking · PrivacyRule · PlanState · Principal      │
│  AgentRole · DelegationLimits · SubagentEvent（阶段 6）         │
└───────────────────────────────────────────────────────────────┘
     bootstrap.py（CLI）/ server.py（HTTP 服务）= 组装根（唯一 new 具体实现的地方）
     client/（httpx）与 web/（NiceGUI）= 客户端，只经 HTTP + SSE 与服务端交互
```

> 完整的分层图、端口↔实现对照、一次回合的调用链和两个组装根的差异见 [architecture.md](architecture.md)。

### 依赖规则（强制）

| 层 | 可以 import | 禁止 import |
|---|---|---|
| `domain` | 标准库 | `application`、`adapters`、任何第三方 SDK |
| `application` | `domain`、标准库 | `adapters`、任何第三方 SDK（`anthropic`、`openai`、`fastapi`、`redis`、`nicegui` …） |
| `adapters` | `domain`、`application.ports`、第三方 SDK | 其他适配器的内部实现 |
| `client` | 标准库、`httpx`、`httpx-sse` | `domain` / `application` / `adapters` 及其它第三方包（只认 HTTP 协议） |
| `web` | 标准库、`tracecode.client`、`nicegui` | `domain` / `application` / `adapters` 及其它第三方包 |
| `bootstrap` / `server` / `trace_cli` | 全部 | — |

由 `tests/test_architecture.py` 用 AST 扫描 import 强制执行，违反即测试失败。

---

## 3. 领域层（domain）

> 原则：只描述概念与不变量，全部是纯数据 + 纯函数，可以直接单元测试。

### 3.1 消息模型 `domain/messages.py`

harness 自己的、厂商无关的消息格式。适配器负责与厂商格式双向翻译。

```python
Role = Literal["user", "assistant"]

TextBlock(text)
ToolCallBlock(id, name, input: dict | None, parse_error: str | None)
ToolResultBlock(call_id, content: str, is_error: bool)
ReasoningBlock(text, provider)          # 模型思考内容（Anthropic thinking / DeepSeek reasoning_content）
OpaqueBlock(provider, kind)             # 厂商私有块（如 Anthropic fallback 块），harness 不解读只回传

Message(role, blocks: tuple[Block, ...], origin: str | None)
```

**关键设计：厂商回传数据（echo）**

部分厂商要求把模型产出的某些内容**原样回传**：

- Anthropic：`thinking` 块（含签名）、`fallback` 块必须原样回传，否则缓存/思考校验失效；
- DeepSeek：带 `tools` 的请求必须回传之前所有轮次的 `reasoning_content`，否则 400。

因此每个 Block 有一个 `raw: Mapping | None` 字段，Message 有 `origin`（产出它的 provider 名）。
**领域层只携带、不解读** `raw`；适配器在序列化时：若 `message.origin == 自己`，优先回传 `raw`，否则按领域字段重建。这让领域模型保持厂商无关，同时满足各家回传要求。

### 3.2 会话聚合 `domain/session.py`

`Session` 是聚合根，维护以下 **不变量**：

1. **只追加（append-only）**：历史只能 `append`，不提供修改/删除接口。
   *理由*：提示词缓存是前缀匹配；新一代模型的思考块也与对话前缀绑定，改写历史会让两者失效。
2. **工具配对**：每个 `ToolCallBlock` 必须在下一条 `user` 消息中有对应 `ToolResultBlock`。
   `Session.pending_tool_calls()` 返回尚未配对的调用；loop 在任何退出路径上都会补齐（失败也写 `is_error=True` 的结果）。
3. **并行结果合并**：同一轮所有工具结果放在**同一条** user 消息里。
4. **压缩检查点（阶段 4）**：压缩同样只追加——`add_checkpoint(Checkpoint(upto, summary, created_at, reason, tokens_before))`，消息本身一条不动。检查点只能前移；切点必须让保留部分仍是合法对话：`messages[upto]` 不能是工具结果（结果必须紧跟它的调用），`upto == len` 时不能有悬挂调用（`can_cut_at`）。`live_messages()` 返回最新检查点之后的消息；请求怎么拼由 `ContextBuilder` 决定（§4.7）。

### 3.3 工具规格 `domain/tools.py`

```python
class Effect(StrEnum): READ_ONLY, WRITES, NETWORK, DESTRUCTIVE

ToolSpec(name, description, input_schema: dict, effect: Effect,
         permission_key: str | None,   # 权限规则匹配的输入字段："path" / "command"
         offload: bool = True)         # 阶段 4：大输出能否外置到文件（read_file 自己分页，为 False）
ToolCall(id, name, input)     # 从 ToolCallBlock 派生
ToolOutput(content: str, is_error: bool)
validate_input(schema, value) -> list[str]   # 纯函数，JSON Schema 子集校验
```

"工具能做什么"（spec）属于领域；"工具怎么做"（执行）属于适配层。权限、过滤、子 agent 裁剪都只针对 spec 操作。

**计划 `domain/plan.py`（阶段 4）**：`PlanItem(content, status: pending | in_progress | done)`、`parse_plan`（最多 30 项、同时只能有一项 in_progress；`completed` 作为 `done` 的别名接受，见 §4.7）、`render_plan`（`[x]` / `[>]` / `[ ]`）、`latest_plan(messages)`。计划**没有单独的存储**：它就是会话里最后一次成功的 `todo_write` 调用的输入，因此随会话一起恢复、压缩、回放，天然只追加。

### 3.4 策略 `domain/policy.py`

- `PermissionPolicy.evaluate(spec, call) -> (Decision(ALLOW | DENY | ASK), 命中的 PermissionRule | None)`
  - 规则写法 `工具` 或 `工具(通配模式)`，如 `shell(git status*)`、`edit_file(src/*)`，模式匹配 `permission_key` 指向的输入字段；
  - 优先级：`deny` 规则 > `ask` 规则 > 自动放行的副作用等级（默认 `READ_ONLY`）/ 会话内"始终允许" / `allow` 规则 > 默认 `ASK`；
  - `allow` 规则不匹配含 shell 控制符（`;` `&&` `|` `` ` `` `$(` 重定向、换行）的命令，防止 `git status; rm -rf x` 借道放行；`deny` / `ask` 规则会匹配复合命令拆开后的每一段；
  - 路径型主体先规范化（`\` → `/`、折叠 `..`），`src/../secrets` 不会被 `src/*` 放行。
- `PermissionPolicy.narrowed(tools)`（阶段 6）：给子 agent 用的策略——同一份规则与自动放行等级、父策略"始终允许"集合的快照（只保留 `tools` 内的），另加 `allowed_tools` 白名单（名单外的工具一律 DENY）。由此任意调用在子策略下的决定都**不比父策略宽**（`at_least_as_strict`，测试对规则组合穷举验证）；子 agent 里答"始终允许"只写进它自己的副本。
- `Budget(max_steps, max_output_tokens)`，`exhausted(steps, usage)` 判断。
- `Usage(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)`：`input_tokens` 为输入总量，缓存字段是其中的组成部分，派生 `cache_hit_rate`。
- `RetryPolicy(max_retries=3, base_delay_s=1, max_delay_s=30, jitter=0.25)`：`delay(attempt, retry_after, rand)` 为纯函数（随机数由调用方注入），服务端 `Retry-After` 作为下限（封顶 60s）。

### 3.5 停止原因与事件 `domain/events.py`

```python
class StopReason(StrEnum):
    END_TURN, TOOL_USE, MAX_TOKENS, REFUSAL, PAUSE, OTHER

class TurnOutcome(StrEnum):
    DONE, MAX_TOKENS, REFUSAL, BUDGET_EXHAUSTED, CANCELLED, ERROR,
    CONTEXT_OVERFLOW   # 阶段 4：提示超出上下文窗口且无法（再）压缩
```

领域事件（loop 只发事件、不直接打印）：

| 类别 | 事件 |
|---|---|
| 回合 | `TurnStarted(session_id, message_index)`、`TurnFinished(outcome, steps, usage, detail, latency_ms)` |
| 模型调用（每次尝试一组） | `ModelCallStarted(step, attempt, provider, model)`、`ModelCallFinished(…, stop_reason, usage, latency_ms, ttft_ms)`、`ModelCallFailed(…, error, will_retry, latency_ms, ttft_ms)`、`ModelRetrying` |
| 流式输出 | `TextDelta`、`ReasoningDelta` |
| 工具 | `ToolCallStarted`、`ToolCallFinished(call, output, latency_ms)`、`ToolCallDenied(call, reason, by)`、`ToolCallInvalid(call_id, name, error)` |
| 审批 | `ApprovalRequested(call)`、`ApprovalResolved(call, allowed, always, latency_ms)` |
| 上下文注入（阶段 3a） | `ContextInjected(source, item_ids, chars, latency_ms, error)` |
| 子 agent（阶段 6） | `SubagentEvent(call_id, agent_id, role, depth, event)`：子 agent 回合里的每个事件包一层转给父 sink（孙 agent 包两层），`innermost()` 拆包 |
| 上下文管理（阶段 4） | `CompactionStarted(session_id, reason, tokens_before)`、`ContextCompacted(…, tokens_after, upto, summarized, kept, summary_chars, mode, model, usage, latency_ms, error)`、`ReminderInjected(source, chars, step)`；`ToolCallFinished.raw_chars`（hook 替换输出前的大小） |
| 其他 | `Notice` |

耗时由 loop 用注入的 `ClockPort` 测量（阶段 1），事件本身只是数据。

### 3.6 单价 `domain/pricing.py`

`ModelPrice(input, output, cache_read, cache_write)`（美元 / 百万 token），`cost(usage)` 按"未缓存输入 / 缓存读 / 缓存写 / 输出"四项分别计价，`cost_without_cache(usage)` 给出不用缓存时的对照成本。

### 3.6.1 委派规则 `domain/delegation.py`（阶段 6）

纯函数与值对象，决定"子 agent 能拿到什么"，全部不超过父 agent：

- `AgentRole(name, description, prompt, tools, effects, max_steps)`：角色模板，`tools`（名字）与 `effects`（副作用等级）两个维度过滤父 agent 的工具，`None` 表示该维度不过滤。默认三个（`DEFAULT_ROLES`）：`explorer`（只读，调研与回答问题）、`worker`（全部工具，改代码并验证）、`reviewer`（只读 + 评审提示词）。
- `NEVER_DELEGATED = {todo_write, remember, forget, recall, spawn_agent}`：计划属于父 agent 与用户的对话、记忆属于用户，角色过滤永远不放行它们；子 agent 的 `spawn_agent` 由运行器按深度单独添加。
- `child_tools(role, available, requested)` = 角色过滤 ∩ 父 agent 的工具；调用方指定的 `tools` 只能再收窄，指定了角色之外的工具直接报错（不静默扩大、也不静默丢弃）。
- `child_budget(parent, spent, role, limits, requested_steps, parallel)`：步数 = 请求值（缺省为角色值），再以 `limits.max_steps` 封顶；父预算有输出 token 上限时，子 agent 得到"父回合剩余额度 ÷ 本步并行启动的子 agent 数"，同一步的兄弟合起来不会超支。
- `DelegationLimits(max_depth=1, max_concurrent=4, max_steps=30)`：`max_depth=1` 表示主 agent 能委派、子 agent 不能。

### 3.7 长期记忆 `domain/memory.py`（阶段 3a）

`MemoryItem(id, user_id, kind, content, created_at, scope, workspace_id, importance, provenance, source_session, status, superseded_by, valid_from, valid_to, updated_at, last_used_at, expires_at)`，构造时校验不变量（内容非空、重要度在 [0, 1]、`workspace` 作用域必须带 `workspace_id`、`superseded` 当且仅当有 `superseded_by`、`valid_to ≥ valid_from`）。

| 维度 | 取值 | 说明 |
|---|---|---|
| `kind` | `preference` / `fact` / `episode` / `procedure` | 前三类是陈述性记忆（用户是谁、喜欢什么）；`procedure` 是程序性记忆（这个仓库怎么测试、某类报错怎么修） |
| `scope` | `user` / `workspace` | 用户级记忆跟随用户到所有工作区；工作区级（`procedure` 默认）只在对应工作区可见 |
| `status` | `active` / `superseded` / `retracted` | 版本化：更新 = 新建一条 + 旧条目置 `superseded` 并指向新条目；`retracted` 是软删除，可恢复 |
| `provenance` | `user` / `model` / `tool` | 来源可信度，3b 的注入防护按它过滤 |

**双时间（最小版）**：`created_at / updated_at` 是事务时间（系统写入时间，来自 `ClockPort.wall()`）；`valid_from / valid_to` 是有效时间（事实在现实中成立的区间），`valid_from` 缺省等于 `created_at`。11 月 30 日说"我上个月换了 3.12"，记录为 `created_at = 11-30`、`valid_from = 10-01`。

`use_count`（阶段 3b）：被召回的次数，`touch` / `mark_used` 累加，重排时按 `1 + w·ln(1 + use_count)` 加权（默认 w = 0.1）。

纯函数：`supersede / retract / restore / touch / merge`（状态迁移，返回新对象；`merge` 把多条旧记忆一起指向同一条新记忆）；`lineage(items, id)` 按 `superseded_by` 求连通分量（合并会让多条旧记忆指向同一条新记忆，所以不是线性链）；`query_terms(text)` 关键词切分（英文词保留 `3.12`、`E1234` 这类整体，中文按重叠二字组）；`rrf_fuse(ranked, k, weights)` 倒数排名融合；`decay` / `rerank` 在融合分上乘以带下限的时间衰减与重要度；`term_overlap` / `similar_groups`（阶段 3b）按查询词的 Jaccard 相似度把同一所有者、同类、同作用域的记忆分组，作为合并的廉价预筛。

### 3.8 隐私规则 `domain/privacy.py`（阶段 3b）

`PrivacyRule(name, pattern, action)`，`action` 为 `reject`（整条不存：私钥、API key、AWS key、GitHub token、"密码是 …"）、`redact`（替换为 `[规则名]` 后存储：身份证号、手机号、银行卡号、邮箱）或 `off`（在设置里关闭某条默认规则）。`screen(text, rules)` 返回 `Screened(text, rejected_by, redacted_by)`；`effective_rules(defaults, overrides)` 按名称覆盖默认规则。

---

## 4. 应用层（application）

> 原则：编排用例；**所有 IO 通过端口**；不知道任何具体厂商。

### 4.1 端口 `application/ports.py`

```python
class LLMPort(Protocol):
    name: str
    def stream(self, req: ModelRequest) -> AsyncIterator[ModelEvent]: ...
    # 事件序列：TextDelta / ReasoningDelta / ... 最后一个必定是 ModelCompleted(response)

ModelRequest(system: str, messages: Sequence[Message], tools: Sequence[ToolSpec])
ModelResponse(message: Message, stop_reason: StopReason, usage: Usage)

class ToolPort(Protocol):           # 单个工具的执行器
    spec: ToolSpec
    async def run(self, input: dict, ctx: ToolContext) -> ToolOutput: ...

class ApprovalPort(Protocol):
    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer  # ALLOW_ONCE / ALLOW_ALWAYS / DENY

class EventSinkPort(Protocol):
    def publish(self, event: DomainEvent) -> None

class SessionRepositoryPort(Protocol):   # 只追加的会话存储
    def sync(self, session: Session) -> None          # 写入尚未保存的消息，幂等
    def load(self, session_id: str) -> Session        # id 或唯一前缀
    def list_sessions(self, limit: int) -> list[SessionSummary]

class ClockPort(Protocol):              # 阶段 1：loop 不直接读系统时钟
    def monotonic(self) -> float        # 求耗时
    def wall(self) -> float             # Unix 时间戳，用于 span 起始时间

LLMError(message, retryable: bool, retry_after: float | None,
         context_overflow: bool = False)   # 适配器统一抛出；阶段 4：提示过长 → loop 压缩后重试

class ContextProviderPort(Protocol):     # 阶段 3a：给当轮 user 消息追加上下文（记忆召回等）
    async def provide(self, session, user_text) -> InjectedContext | None   # (source, text, item_ids)

class MemoryStorePort(Protocol):         # 阶段 3a：版本化记忆存储，每个方法都要求 user_id
    async def upsert / supersede / merge / retract / restore / purge / purge_all / mark_used
    async def get / history / list_by_scope
    async def search(MemoryQuery) -> MemoryHits   # 按通道分别排名（bm25 / vector），不融合

class OutputStorePort(Protocol):         # 阶段 4：大工具输出外置
    def save(self, call_id, content) -> str   # 返回 agent 可以用 read_file 读的工作区相对路径

class ReminderPort(Protocol):            # 阶段 4（application/reminders.py）
    source: str
    def remind(self, ctx: ReminderContext) -> str | None   # ctx = (session, step, max_steps)

class Hook:                              # 阶段 4（application/hooks.py），基类而非 Protocol：只覆盖需要的阶段
    async def before_model(session, request, step) -> ModelRequest | None
    async def before_tool(check: ToolCheck) -> str | None      # 返回理由即拦截（只对已放行的调用生效）
    async def after_tool(call, spec, output) -> ToolOutput | None
    async def turn_end(session, start_index, result) -> None    # 取代阶段 3b 的 TurnObserverPort
    async def drain() -> None

class EmbeddingPort(Protocol):           # 阶段 3a
    name: str; dim: int
    async def embed(self, texts) -> list[list[float]]

# ---- 阶段 5：服务化
class SessionStorePort(Protocol):        # 多个所有者的会话；唯一入口是 for_owner，拿不到"不带所有者"的仓储
    def for_owner(self, owner: Principal) -> OwnedSessionRepositoryPort   # + create / read_messages，只认完整 id

class SessionLockPort(Protocol):         # 同一会话同时只跑一个回合
    async def acquire(self, key) -> LeasePort | None    # 不等待；None = 别人持有
class LeasePort(Protocol):
    lost: asyncio.Event                  # 续期失败 / 锁被他人持有时置位，服务据此取消回合
    async def release(self) -> None      # 只释放自己的锁，幂等

class RateLimiterPort(Protocol):         # 令牌桶
    async def take(self, key, cost=1.0) -> RateDecision   # (allowed, retry_after_s)
```

`Principal(tenant_id, user_id)`（`domain/identity.py`）是值对象，构造时校验 id（`[A-Za-z0-9_-]{1,64}`）。这些 id 会变成目录名、Redis key 和记忆的所有者 id，校验之后才不可能拼出越界路径或串号的 key。

### 4.2 核心用例 `AgentLoop.run_turn`（`application/agent_loop.py`）

```
发布 TurnStarted
依次运行 context providers（阶段 3a；失败只发 Notice，不中断回合）
session.append(user 消息 + 各 provider 的文本块 + <system-reminder> 块（阶段 4）)
loop:
  store.sync(session)       （失败只提示一次，不中断回合）
  if budget 耗尽           → 补齐悬挂调用，结束(BUDGET_EXHAUSTED)
  req  = ContextBuilder.build(session)          （最新检查点摘要 + 之后的消息，阶段 4）
  if 估算的 req 大小 > threshold × context_window → 压缩（追加检查点），重建 req（阶段 4）
  req  = hooks.before_model(req)                （阶段 4；替换只作用于本次请求，不入历史）
  resp = 消费 llm.stream(req)：转发 delta 事件；拿到 ModelCompleted
         可重试的 LLMError → 发布 ModelRetrying，按 RetryPolicy 等待后重发同一 req
                             （失败的尝试不进入 Session，重发安全）
         LLMError(context_overflow) / 超出模拟窗口 → 本步第一次：压缩后重做这一步；
                             否则结束(CONTEXT_OVERFLOW)（阶段 4）
  switch resp.stop_reason:
    REFUSAL    → 不追加该回复（部分输出丢弃），结束(REFUSAL)
    PAUSE      → 追加回复，continue
    MAX_TOKENS → 追加回复；若含工具调用，写入 is_error 结果"输出被截断，未执行"；结束(MAX_TOKENS)
    其他       → 追加回复
                 无工具调用 → 结束(DONE)
                 有工具调用 → 并发执行：
                    1. 未注册工具 / 输入解析失败 / schema 校验失败 → is_error 结果
                    2. PermissionPolicy → ASK 时走 ApprovalPort；DENY → is_error 结果（注明命中的规则）
                    3. hooks.before_tool（看到判定结果；可拦截已放行的调用 → is_error，by="hook"）
                    4. ToolPort.run（异常 → is_error 结果，loop 不崩）
                    5. hooks.after_tool（如大输出外置）
                 所有结果合并为一条 user 消息，追加 <system-reminder> 块后 append，continue
异常/取消 → 补齐悬挂调用后再抛出 / 结束(CANCELLED)
finally  → store.sync(session)
正常返回后 → hooks.turn_end（如 MemoryCurator 排入后台任务）
AgentLoop.drain() → hooks.drain()，等待后台工作（CLI 退出前调用）
```

### 4.3 服务

| 组件 | 职责 |
|---|---|
| `ToolRegistry` | 注册/查找 `ToolPort`；对外提供 `specs()`（**按名称排序**，保证请求前缀稳定可缓存） |
| `ContextBuilder` | 组装 `ModelRequest`：冻结的 system prompt + 工具 + 历史。易变信息不得进 system prompt |
| `FanoutSink` | 把事件同时交给多个 sink；单个 sink 出错只提示一次，不影响回合和其他 sink |
| `MemoryService`（阶段 3a） | 绑定一个所有者（用户 + 当前工作区）的记忆用例：`remember / revise / forget / restore / purge / purge_all / recall / history / list / reindex` |
| `MemoryCurator`（阶段 3b） | `TurnObserverPort` 实现：回合结束后在后台提取、判定并写入记忆；按需或定期合并相似记忆。见 §4.6 |
| `MemoryContextProvider`（阶段 3a） | `ContextProviderPort` 实现：按用户消息召回 top-k，生成 `<memory>` 块；本会话已注入过的记忆不重复注入（阶段 4 起只看检查点之后的消息：被压缩进摘要的记忆可以再次注入） |
| `Compactor`（阶段 4） | 选切点、生成结构化摘要（同前缀模式 / 转写模式），见 §4.7 |
| `HookPipeline`（阶段 4） | 按注册顺序调用各 hook，单个 hook 出错只提示一次并跳过 |
| `ToolOutputOffloader`（阶段 4） | `after_tool` hook：超过阈值的输出存到 `OutputStorePort`，上下文只留头尾 + 路径 |
| `BudgetReminder` / `PlanReminder`（阶段 4） | 步数预算将尽、计划长时间未更新 / 新请求时计划未完成、长任务没有计划时，生成 `<system-reminder>` |

### 4.4 链路观测（阶段 1，`application/tracing.py`、`application/trace_analysis.py`）

**事件驱动**：`Tracer` 只是另一个 `EventSinkPort`，与 `ConsoleEventSink` 一起挂在 `FanoutSink` 上。loop 不感知观测，加 tracer 没有改 loop 的控制流，只是多发了几个带耗时的事件。

**Trace 模型**：trace = 一个回合；span 层级为

```
turn ─┬─ context[c]      每个 context provider 一个（阶段 3a，如记忆召回），在第 1 步之前
      ├─ model_call[i]   每次尝试一个，失败的尝试 status=error
      ├─ approval[k]     等待用户的时长
      └─ tool_call[j]    outcome = ok | error | denied | invalid
```

span 带 `trace_id / span_id / parent_span_id / start_time / duration_ms / status / attributes / events`。`Tracer(parent_span_id=…)` 让根 span 挂到外部 span 下，为阶段 6 子 agent 的嵌套 trace 预留。回合结束（含取消、异常）时，Trace 交给所有 `TraceExporterPort`；仍然打开的 span 标记为 unfinished。

**分析**：`summarize(traces, prices)` 计算每回合的步数、TTFT、总耗时（拆成模型 / 工具 / 审批等待）、四项 token、缓存命中率、估算成本与无缓存成本、工具错误率、审批拒绝率，以及**按步序号统计的缓存命中率**（验证 ADR 6 的前缀设计：第 2 步起应当命中）。`build_timeline(trace, messages)` 把 span 与会话消息对齐，重建一次回合的完整时间线。两者都是纯函数，可以离线测试。

**回合之外的 trace**（阶段 3b）：后台的记忆维护不属于任何回合，而且可能与下一回合并发，所以不经过 `Tracer` 的回合状态机，而是用 `Tracer.standalone(name, session_id, …)` 得到一个独立的 `TraceBuilder`（`span()` 上下文管理器、`event()`、`finish()` 导出），根 span 名为 `memory_update` 或 `memory_consolidation`，与回合 trace 存在同一个文件里。`split_traces` 把两类分开：`summarize` 只把回合算作 turn，记忆维护单独汇总为 `Report.upkeep`（候选数、各操作数、token 与成本）；`build_upkeep_timeline` 用于回放审计。

`TurnStats` 另有 `context_ms / context_items / context_chars`（阶段 3a），即每回合记忆召回增加的延迟与注入量，供 3c 评测使用。

**时间戳**：根 span 的起始时间读一次墙钟，子 span 与事件的时间 = 根起始时间 + 单调时钟的偏移。阶段 2 第一次真实评测时发现，WSL2 的时钟同步会让墙钟跳变（实测 +2.3 s），逐个读墙钟会在同一个 trace 里凭空出现空档；耗时本来就用单调时钟，现在偏移也不受墙钟跳变影响。

---

### 4.5 长期记忆（阶段 3a，`application/memory_service.py`）

**检索流水线**：

```
query ──► EmbeddingPort.embed（失败则本回合只走关键词，通知一次）
      ──► MemoryStorePort.search(MemoryQuery)   → {"bm25": [ids…], "vector": [ids…]}  （候选，每通道 top_n）
      ──► rrf_fuse(ranked, k=60, weights)        → 按排名融合，无需归一化分数
      ──► rerank(item, fused, now)               → × 时间衰减（下限 0.5）× 重要度（下限 0.5）
      ──► top_k
```

**有向量时关键词通道只用"精确串"**（阶段 3c）：没有向量时，关键词通道用全部查询词（英文词 + 中文二字组）；有向量时只保留英文词、数字、版本号、错误码、主机名（`MemoryQuery.cjk_terms=False`），中文语义交给向量通道。原因是按字切的二字组会产生跨词边界的噪声（"户用""的是"），在 RRF 里把几乎所有记忆都排进关键词名次，反而压过向量通道（检索基准：R@5 72% → 85%）。可用 `MemoryConfig.hybrid_keywords="all"` 恢复。`MemoryConfig.fusion="linear"` 提供归一化加权求和作为对照。

**档案注入**（阶段 3c）：偏好和程序性记忆是"常驻指令"，与用户这一句在说什么无关（"写个测试"需要的是"测试用 unittest"）。所以每个会话第一次注入时，除了按相关度召回的 top-k，还附上当前作用域里最重要的 `profile_k`（默认 5）条偏好 / 程序性记忆（按重要度、使用次数、更新时间排序），同一会话不重复。评测里关掉它，偏好与程序类场景的召回明显下降（见 docs/reports/memory.md）。

过滤在存储层完成：只看本人的记忆；`workspace` 作用域只匹配当前工作区；默认只返回 `active` 且未过 TTL 的条目；`as_of` 按有效时间回溯（包含已被取代的历史版本，不含已撤回的）。

**两种应用方式**：

- **A 自动注入**：`MemoryContextProvider` 在回合开始时召回，把 `<memory>` 块作为当轮 user 消息的**第二个文本块**（用户原话在前），随消息一起写进会话。每条记忆带 `[mem:<id>]` 标记，模型可以据此 `forget` 或 `replaces`；扫描会话里已有的标记即可跳过已注入过的记忆，恢复会话后同样有效。
- **B 工具**：`recall(query, limit?, as_of?)`、`remember(content, kind?, scope?, importance?, valid_since?, replaces?)`、`forget(id)`，由模型自主决定何时读写。

**system prompt 说明**：记忆开启时，bootstrap 在 system prompt 末尾追加一段**静态**说明（有 `<memory>` 块、可能过时、可用三个工具；开启自动提取时再加一句"会自动保存，不要问用户要不要记"）。内容只取决于配置，每次请求字节相同，不影响缓存。

**删除的两种语义**：模型的 `forget` 和 3b 的 LLM 判定只做软删除（`retracted`），误判可以恢复；用户的 `/memory forget` / `/memory clear` 物理删除记忆及其全部历史版本（隐私合规，与 5c.4 一致）。

### 4.6 自动提取、更新与遗忘（阶段 3b，`application/memory_curator.py`）

```
回合正常结束 ─► MemoryCurator.turn_finished：复制本回合消息，放进 asyncio.Queue，立即返回
后台 worker（同一时间只处理一个任务，相邻回合不会对同一批记忆竞争）：
  render_turn     用户原话（不含 <memory> 块）+ 助手文本 + 调用过的工具名；不含工具结果
  EXTRACT (LLM)   → {"memories": [{content, kind, importance, valid_since, source}]}
                   提示里给出今天的日期，相对时间（"上个月"）由模型换算成日期；未来日期丢弃
  过滤            source ≠ user（3b.6）· importance < 阈值（3b.5）· 命中 reject 隐私规则（3b.4）· 格式错误
  邻居            每条候选本地 recall top-5（不调 LLM）
  DECIDE (LLM)    只对有邻居的候选、一次批量：ADD | UPDATE(target, content) | DELETE(target) | NOOP + reason
  应用            ADD → remember；UPDATE → revise（新版本，旧版本 superseded）；DELETE → forget（软删除）；NOOP
  每累计 N 次写入 → consolidate()
```

- **LLM 只提议**：target 必须是本次展示给它的邻居 id（先去掉模型照抄的 `[mem:…]` 前缀，这是实测中出现的格式）；UPDATE 的 target 不合法时退回 ADD，DELETE 的 target 不合法时忽略；没有返回判定的候选按 ADD 处理。任何判定都不会物理删除。
- **合并（3b.3）**：`similar_groups` 按词重叠预筛出候选组（最多 5 组），一次 LLM 调用决定哪些组真的是同一件事并给出合并后的表述；`MemoryService.merge_memories` 生成新记忆（重要度取最大、`valid_from` 取最早），旧记忆全部 superseded，谱系保留。自动触发（每 20 次写入）或 `/memory consolidate`。
- **遗忘（3b.3）**：时间衰减 + 使用频率加权只影响排序；`episode` 默认 30 天 TTL，到期不再被召回。
- **隐私（3b.4）**：所有写入路径（工具、自动提取、合并）都经过 `screen`，reject 抛 `MemoryRejectedError`（工具得到错误结果，提取记为丢弃），redact 存脱敏后的文本。启动时与 `/memory sweep` 对已存记忆重新筛查：命中的整条谱系物理删除（历史版本里也有原文），当前版本只需脱敏的，再存一条脱敏副本。
- **成本**：提取 / 合并默认用便宜模型、effort=low（DeepSeek → `deepseek-flash`，Anthropic → `claude-haiku-5-5`），每回合 1 次调用，有邻居时 2 次；短的提示（少于 4 个字符）、拒答 / 出错 / 取消的回合不提取。
- **退出**：`-p` 单次模式和 REPL 退出前 `await AgentLoop.drain()`（默认最多等 60 s），否则最后一个回合的记忆会丢失。worker 中任何异常只记入 trace 并通知一次，恢复后再通知一次。阶段 4 起 `MemoryCurator` 是一个 `Hook`（`turn_end` + `drain`），不再有单独的 `TurnObserverPort`。

### 4.7 上下文管理与任务规划（阶段 4）

**存储与视图分离**。会话只追加；压缩追加一个检查点。`ContextBuilder.build()` 发出的是视图：

```
无检查点：  [m0, m1, …, mN]
有检查点：  [user: <compacted-context>摘要</compacted-context> (+ m_upto 若它是用户提示，合并成一条)] + [m_upto+1 …]
```

摘要块放在 user 消息里，system prompt 不动；切点保证保留部分以 assistant 消息或用户提示开头，所以角色仍然交替、工具调用与结果不会被拆开。同一检查点之后，每一步的视图前缀逐字节相同，缓存照常命中；只有压缩后的第一次请求换了前缀（trace 中该 `model_call` 带 `after_compaction=True`）。

**何时压缩**（`AgentLoop._next_request`）：每次模型调用前估算请求大小 = 上一次调用服务端报告的 `input + output` + 之后追加的消息的字符估算（`estimate_tokens`：ASCII 约 4 字符 / token，其他字符 1 token，偏高估）；没有可用测量时（恢复的会话、刚压缩过）整段估算。超过 `threshold × context_window`（默认 0.75）就压缩。另有两种触发：服务端返回"提示过长"（适配器把 400 映射为 `LLMError(context_overflow=True)`）时压缩一次并重做这一步；`/compact` 手动压缩。自动压缩失败（总结调用出错）后本回合不再自动尝试，避免每一步都付一次失败的钱。

**在哪里切**（`choose_cut`）：从末尾往前累加估算 token，在不超过 `keep_recent × window`（默认 15%）的前提下找最靠前的合法切点；放不下任何尾部时整段折叠（`upto = len`）；没有新内容可折叠时不压缩。

**怎么总结**（`Compactor.compact`）：
- *同前缀模式*（默认）：与即将发出的请求相同的 system、工具和消息，只在最后一条 user 消息末尾追加一段 `<system-reminder>` 总结指令。总结调用本身复用缓存前缀，代价接近"再多一步"。
- *转写模式*：同前缀请求估算超过窗口（溢出触发时通常如此，或者窗口很小时）就把要折叠的部分渲染成纯文本（工具结果截到 2000 / 600 / 200 字符逐级尝试，仍过长则保留首尾），用专门的小 system prompt、不带工具。同前缀模式意外溢出时也退到转写模式。
- 摘要固定五节：目标（含所有明确要求）/ 已完成 / 关键文件 / 未决问题 / 下一步。之后**机械地**追加两段：被折叠的最后一条用户请求原文（最多 3000 字符），以及当前未完成的计划——这两样不能交给模型转述，多次压缩后也必须不变。
- 总结调用的用量计入当轮 usage 与成本；trace 记为 `compaction` span（`tokens_before / tokens_after / summarized / kept / mode / cache_invalidated`），`/compact` 在回合之外时单独成一个根为 `compaction` 的 trace。

**大输出外置**（`ToolOutputOffloader`，`after_tool` hook）：超过 `offload_chars`（默认 12000 字符）的输出写到 `<工作区>/.tracecode/outputs/<call_id>.txt`，上下文里只留前 2500 / 后 1500 字符（按行切）和一行说明（总大小、路径、用 `read_file` 的 offset/limit 或 `grep` 查看）。`is_error` 状态保留。`read_file` 自己按 2000 行 / 40k 字符分页，`offload=False`，否则读外置文件又会被外置。开启外置时 shell 的输出上限从 3 万字符放宽到 50 万字符，让文件里是完整输出。`.tracecode/` 本来就禁止写工具修改、被搜索跳过，目录里自动放一个 `*` 的 `.gitignore`。

**中途提醒**（`ReminderPort`）：在 user 消息（回合提示或工具结果消息）**入库之前**追加 `<system-reminder>` 文本块，入库后就是普通历史，前缀稳定。`BudgetReminder`：剩 3 步时提示收尾，最后一步提示"工具不会再执行，直接总结"。`PlanReminder`：新提示时若计划未完成就展示计划；回合中每 8 步没有更新计划就提醒一次；第 6 步仍没有计划时建议写一个（每回合一次）。提醒是会话状态的纯函数，不存额外状态。

**规划工具** `todo_write(items)`：每次传完整列表、整体替换；状态 pending / in_progress / done，最多一项 in_progress；结果就是渲染后的清单，所以计划每次变化都以一段短清单出现在下一条 user 消息里。工具不持有状态（计划由 `latest_plan` 从会话推出）。首次真实运行时模型按其他 harness 的习惯写了 `completed`，被 schema 拒绝、白白多走一步，现在 `completed` 作为别名接受。规划开启时 system prompt 末尾追加一段静态说明（只取决于配置）。

**Hook 管道**：`before_model / before_tool / after_tool / turn_end / drain`，基类 `Hook`，按注册顺序执行，后一个看到前一个的结果；出错的 hook 只提示一次并跳过（降级为"该功能失效"，不中断回合）。`before_tool` 拿到的是权限判定之后的 `ToolCheck(call, spec, session_id, decision, decided_by, rule)`，`decided_by ∈ auto / always / rule / user / policy`；被拒绝的调用也会经过（审计需要），返回值只对放行的调用生效。现有挂载：`ToolOutputOffloader`（after_tool）→ `PermissionAuditLog`（before_tool，`adapters/observability/audit.py`，把非自动放行的判定写入 `~/.tracecode/audit/<工作区>.jsonl`）→ `MemoryCurator`（turn_end + drain）。

**取消**：REPL 在回合运行期间用 `loop.add_signal_handler(SIGINT, task.cancel)` 只取消回合任务；loop 已有的取消路径补齐悬挂调用、写出 trace（`CANCELLED`）、保存会话，REPL 回到提示符，之后恢复 `asyncio.run` 原来的 SIGINT 处理。终端输入改由 `LineReader` 在守护线程里读：`input()` 不能被打断，审批提问时按 Ctrl+C 留下的那次读取会被下一次读取复用，不会出现两个线程抢 stdin。

---

### 4.8 服务化用例 `ConversationService`（阶段 5，`application/conversation.py`）

HTTP 适配器调用的是它，而不是直接调 `AgentLoop`。它在**完全不变的** `run_turn` 外面补上单用户 CLI 不需要的几件事：

```
open_turn(owner, session_id)                      # 失败时抛错，由适配器映射为 HTTP 404 / 409 / 429
  ├─ 校验 id（只认完整 id，不做前缀匹配）
  ├─ RateLimiterPort.take("user:<tenant>:<user>")   → RateLimitedError(retry_after)
  ├─ SessionLockPort.acquire("session:<tenant>:<user>:<id>") → SessionBusyError（拒绝，不排队）
  └─ sessions.for_owner(owner).load(id)             → SessionNotFoundError（其他所有者的 id 同样是"不存在"）
TurnSlot.run(prompt, events, approval)
  ├─ agent = AgentFactory(owner, session_id, events, approval)   # 每回合组装一个 loop
  ├─ 同时等待 run_turn 与 lease.lost：锁丢了就取消回合（loop 自己补齐悬挂调用并保存）
  └─ finally 释放锁（正常结束、异常、取消都会走到）
```

- **先加锁再读历史**：读到的历史就是本回合要追加的那一份；加载失败时立刻释放锁。
- **拒绝而不排队**：同一会话的第二个请求直接返回 409。排队需要超时、公平性和"客户端已经走了"的处理，而聊天场景下第二个请求通常就是重复点击。
- **锁丢失即取消**：一旦锁过期，其他进程就可以合法地写这个会话；继续跑会出现两个写者，所以宁可取消。
- `AgentFactory` 拿到 session id，组装根据此按会话保存 `PermissionPolicy`，"总是允许"的答复才能跨回合生效（CLI 里整个进程只有一个 loop，天然如此）。

### 4.9 多 Agent 协作（阶段 6，`application/subagent.py`）

主 agent 通过工具 `spawn_agent(task, role, tools?, max_steps?)` 把子任务交给子 agent。`SubagentRunner.run` 为每个子 agent 用父 agent 自己的零件**新建**一个 `AgentLoop`，递归调用 `run_turn`：

```
spawn_agent 调用（父 loop 的 _run_tools 里，与同一步的其他调用并发）
  └─ SubagentRunner.run(task, role, ctx)
       ├─ child_tools / child_budget        # 失败 → is_error 结果（未知角色、越权工具、预算用尽）
       ├─ Semaphore(max_concurrent)         # 每个 agent 自己的并发上限，超出的排队
       ├─ 新 Session（只有 task 一条消息）+ 裁剪后的 ToolRegistry（深度允许时再加一个子 spawn_agent）
       ├─ policy.narrowed(...)、SerialApproval(父审批端口, 整棵树一把锁)、_ChildSink(父 sink)
       ├─ AgentLoop(...).run_turn(session, task)   # 子 agent 的 hook：外置 + 审计，不含记忆提取
       └─ ToolOutput(头部 + 最终报告, is_error=失败时, usage=子回合用量)
```

- **只有报告回到父 agent**：子 agent 的工具输出、推理都留在它自己的会话里；结果头部写明 `[sub-agent explorer-1: done, 8 step(s), 36.7k input / 5.5k output tokens]`。预算用尽、`max_tokens` 时把最后一条文本当作"可能不完整的报告"返回；模型错误、拒答、溢出、harness 异常都变成 `is_error` 结果，父回合照常继续（ADR 4 的延伸）。取消父回合会取消子回合（`gather` 传播），子 loop 照常补齐悬挂调用。
- **预算包含关系**：父 loop 在 `ToolContext` 里带上本回合已用量 `turn_usage` 与同名工具本步并发数 `parallel`，子预算按 3.6.1 切份；子回合的用量通过 `ToolOutput.usage` 回传，父 loop 把它加进本回合 `usage`，所以父预算检查、trace 根 span 的用量和成本都包含子 agent。
- **权限包含关系**：子 agent 的工具 ⊆ 父 agent 的工具（孙 agent ⊆ 子 agent：explorer 派出的 worker 也只有只读工具），策略是 `narrowed`；`spawn_agent` 的 `permission_key` 是 `role`，可以写 `spawn_agent(worker)` 之类的规则。`spawn_agent` 自身标为 `READ_ONLY`（启动子 agent 不改任何东西，子 agent 的每次调用都单独过策略）。
- **审批**：子 agent 需要审批时走父 agent 的审批端口（CLI 终端提示、HTTP 远程审批），整棵树共用一把锁，所以并行的子 agent 不会交错弹出提示。
- **观测**：子 loop 的事件经 `_ChildSink` 包成 `SubagentEvent` 进入父 sink。`Tracer` 收到后按 `agent_id` 把事件喂给一个嵌套的 `Tracer`（根 span 名为 `subagent`、trace id 沿用父回合、`parent_span_id` = 发起它的 `spawn_agent` 的 `tool_call` span），子回合结束时把整棵子树并入父 trace——**一个回合一条 trace，导出一次**，JSONL 与 OTel（按 `parent_span_id` 建树）里都是完整的树。`Trace.children()` 只返回本 agent 自己的 span，`descendants()` 返回全部，`subagents()` / `subtree(span)` 用来逐层分析；`turn_stats` 的 `model_calls`、`cache_by_step` 只算本 agent，`cost` 包含所有子 agent，另有 `subagents`（每个子 agent 一份 `TurnStats`）、`subagent_usage / cost / ms`。
- **渲染**：控制台只给每个子 agent 的里程碑一行灰字（开始、工具调用、出错、审批、结束），不显示它的流式文本；SSE 把子 agent 事件展平成一个 `subagent_event` 帧（`agent` 路径如 `worker-1/explorer-2`、`role`、`depth`、`name`、`event`），文本 / 推理增量与审批请求不转发；Web UI 把子 agent 的工具调用画成带 `[explorer-1]` 前缀的卡片，开始 / 结束是提示条。
- **系统提示**：子 agent 用 `SUBAGENT_SYSTEM_PROMPT`（不能提问、做完给出自包含的报告）+ 角色提示 + 组装根给的后缀（工作区说明、压缩说明）；主 agent 的 system prompt 追加 `DELEGATION_NOTE`（什么时候该派、并行派、任务要写全、报告要核对）。两者都只依赖配置，字节稳定。

## 5. 适配层（adapters）

### 5.1 LLM 适配器

#### Anthropic（`adapters/llm/anthropic_llm.py`）

- SDK：`anthropic.AsyncAnthropic`，`client.beta.messages.stream(...)` + `get_final_message()`。
- 默认模型 `claude-opus-5-5`；`thinking={"type":"adaptive"}`；`output_config.effort` 默认 `high`（该模型默认是 `medium`，agent 场景显式调高）。
- **拒答回退**：默认开启服务端 `fallbacks="default"`（beta `server-side-fallback-2026-07-01`），模型拒答时 API 在同一次调用内用推荐模型重跑；可在配置里关闭。
- 工具定义带 `eager_input_streaming: True`（大参数流式到达），因此输入**必须在应用层校验**后才执行——已由 loop 第 1 步保证。
- 消息映射：`text`/`tool_use` 映射为领域块；`thinking`/`redacted_thinking` → `ReasoningBlock`；其余（如 `fallback`）→ `OpaqueBlock`。所有块保存 `raw` 以便原样回传。
- 中途回退的回传规则：最后一个 `fallback` 块之前的 `thinking`/`redacted_thinking`/`tool_use` 不回传，因此解析时直接丢弃（它们不会执行，也不进入历史）。
- 停止原因映射：`end_turn/stop_sequence→END_TURN`，`tool_use→TOOL_USE`，`max_tokens/model_context_window_exceeded→MAX_TOKENS`，`refusal→REFUSAL`，`pause_turn→PAUSE`。
- 用量：`input_tokens` 取 未缓存 + `cache_read_input_tokens` + `cache_creation_input_tokens` 的总和，后两者分别记入 `cache_read_tokens` / `cache_write_tokens`。
- 错误：限流、5xx、连接错误 → 可重试 `LLMError`（带 `Retry-After`）；SDK 客户端 `max_retries=0`，重试只发生在应用层（见 ADR 7）。
- 凭据：SDK 默认解析链（`ANTHROPIC_API_KEY` → `ANTHROPIC_AUTH_TOKEN` → `ant auth login` 配置）。

#### DeepSeek（`adapters/llm/deepseek_llm.py`）

- 协议：OpenAI Chat Completions 兼容，使用 `openai.AsyncOpenAI(base_url="https://api.deepseek.com")`。
- 默认模型 `deepseek-flash`（可选 `deepseek-v4-pro`）；思考模式 `extra_body={"thinking":{"type":"enabled"}}`，`reasoning_effort` 默认 `high`。
- **reasoning_content 回传**：请求带 `tools` 时，之前所有轮次的 `reasoning_content` 必须完整回传，否则 400。适配器把它存为 `ReasoningBlock(provider="deepseek")`，序列化 assistant 消息时总是带上。
- 消息映射：
  - assistant：`content` + `reasoning_content` + `tool_calls[{id, type:function, function{name, arguments(JSON 字符串)}}]`
  - user 中的 `ToolResultBlock` → 若干 `{"role":"tool","tool_call_id",...}` 消息（紧跟 assistant），其余文本 → `{"role":"user"}`
  - 流式累积：`delta.content`、`delta.reasoning_content`、`delta.tool_calls[index]` 分片拼接
  - `arguments` 解析失败 → `ToolCallBlock(parse_error=...)`，由 loop 返回 is_error 结果让模型自我修正
- 停止原因：`stop→END_TURN`，`tool_calls→TOOL_USE`，`length→MAX_TOKENS`，`content_filter→REFUSAL`，其他→`OTHER`。
- 用量：`prompt_cache_hit_tokens` → `cache_read_tokens`（兼容 OpenAI 风格的 `prompt_tokens_details.cached_tokens`）；错误与重试处理同 Anthropic。
- 凭据：`DEEPSEEK_API_KEY`。

#### Fake（`adapters/llm/fake_llm.py`）

按脚本返回预设 `ModelResponse` 序列（或 `Fail(error, partial_text)` 模拟流到一半出错），并记录收到的请求。用于应用层测试。

> **跨厂商切换说明**：会话历史可以跨 provider 继续，但思考内容只会回传给产生它的 provider（按 `origin` 判断），对其他 provider 跳过。

### 5.2 工具适配器（`adapters/tools/`）

| 工具 | Effect | 说明 |
|---|---|---|
| `read_file` | READ_ONLY | 读取工作区内文件，支持 offset/limit，路径必须在工作区根内（防 `..`/绝对路径/符号链接逃逸） |
| `list_dir` | READ_ONLY | 列目录，同样限制在工作区内 |
| `glob` | READ_ONLY | 按文件名模式查找（`*.py`、`src/**/*.py`、`*.{md,txt}`），按修改时间倒序 |
| `grep` | READ_ONLY | 按正则搜索内容，可按 glob 过滤文件、忽略大小写、只列文件；跳过二进制与忽略目录 |
| `write_file` | WRITES | 创建或覆盖文件，原样写入（不转换换行） |
| `edit_file` | WRITES | 精确字符串替换，默认要求唯一匹配；保留 CRLF；返回改动处片段 |
| `shell` | DESTRUCTIVE | 在工作区执行 shell 命令，带超时与输出截断；默认需审批。阶段 5：`default_tools(shell="host" \| "docker" \| "none")`，服务端默认 `auto`：本地单用户模式为 `host`，多用户为 `none`；docker 模式见 §5.9 |
| `todo_write`（阶段 4） | READ_ONLY | 维护任务计划（整体替换），只影响对话，不碰工作区 |

阶段 4：`read_file` 每次最多返回约 40k 字符（按行截断，提示下一个 offset）；`outputs.py` 的 `WorkspaceOutputStore` 实现 `OutputStorePort`。

所有路径限制在工作区内；写工具额外禁止写入 `.tracecode/`（权限配置所在目录），防止 agent 给自己授权。

### 5.3 会话存储（`adapters/persistence/`）

- `codec.py`：领域消息 ↔ JSON，**`raw` 与 `origin` 原样保存**，恢复后发给厂商的请求与原会话逐字节一致。
- `jsonl_repo.py`：每个会话一个 JSONL 文件（首行会话头，之后每行一条消息），位于 `~/.tracecode/sessions/<工作区名>-<路径哈希>/`。只追加写；加载时截掉崩溃留下的半行、补齐悬挂的工具调用；支持 id 前缀查找（服务端用 `prefix_match=False` 关闭）。阶段 5：`create()` 先写会话头，空会话就能被加载和列出；`OwnerScopedSessionStore` 实现 `SessionStorePort`，每个所有者一个目录 `<data>/sessions/<tenant>/<user>/`。阶段 4 增加 `{"type": "checkpoint", ...}` 记录：加载时先恢复全部消息再依次应用检查点；旧版本读取时会跳过这种记录，看到的是完整历史。

### 5.4 入站适配器：CLI（`adapters/cli/`）

- `ConsoleEventSink`：订阅领域事件渲染到终端（文本流式输出、思考显示为暗色、工具调用摘要、重试提示、回合耗时与含缓存的用量）。
- `ConsoleApproval`：实现 `ApprovalPort`，终端询问 `[y]es / [a]lways / [n]o`；stdin 已关闭（如 `-p … </dev/null`）时按拒绝处理。
- `repl.py`：读取用户输入 → `AgentLoop.run_turn`；支持 `/exit`、`/reset`、`/sessions`、`/resume <id>`、`/stats [-v]`、`/memory …`、`/context`、`/compact`、`/plan`、`/help`；回合运行中按 Ctrl+C 只取消该回合（阶段 4）。
- `memory_cmd.py`（阶段 3a / 3b）：`/memory [list] [--all] | history <id> | restore <id> | forget <id> | clear [--workspace] | reindex | consolidate | sweep`，id 可以用唯一前缀；不可逆操作先确认。
- `trace_view.py`：统计报告与回放时间线的文本渲染，`/stats` 和两个脚本共用。

### 5.4.1 入站适配器：HTTP（`adapters/http/`，阶段 5）

FastAPI 应用，`create_app(HttpDeps)` 只依赖 `ConversationService`、`ApiKeyAuth`、`ApprovalBroker` 和按用户取 `MemoryService` 的函数：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions` | 新建会话 → 201 `{"id"}` |
| GET | `/sessions`、`/sessions/{id}` | 调用者自己的会话列表；消息（去掉厂商 `raw`） |
| POST | `/sessions/{id}/turns` | `{"prompt"}` → `text/event-stream`，404 / 409 / 429（带 `Retry-After`）在开流之前返回 |
| GET / POST | `/approvals`、`/approvals/{id}` | 待审批列表；`{"answer": "allow_once" \| "allow_always" \| "deny"}` → 204 / 404 / 409 |
| GET / DELETE | `/users/{uid}/memories[/{mid}]` | `uid` 必须是调用者自己（或 `me`），否则 403；删除是物理删除（连同历史版本） |
| GET | `/info` | 调用者的回合在哪里工作：`mode`（local / multi-user）、`workspace`（只在本地模式给出路径）、`shell`（host / docker / none）、`provider`、`model` |
| GET | `/healthz` | 唯一不需要鉴权的接口 |

- **SSE（`sse.py`）**：`EventStream` 就是这个回合的 `EventSinkPort`。每帧格式为 `id: 序号` + `event: 事件类名的 snake_case` + `data: JSON`，序列化是通用的（dataclass 递归、枚举取值、去掉 `raw`，实现在 `adapters/wire.py`，与 stdio 适配器共用），新增领域事件不需要改这里。另有 `session`、`approval_required`、`approval_closed`、`error` 几种适配器自己的帧；空闲时每 15 s 发一行注释保活。帧按批写出：队列里已有的帧合成一块，并可再等 `coalesce_s` 收集（服务端默认 50 ms，见压测报告）。
- **回合与连接**：回合在独立任务里运行，响应生成器只负责转发帧。客户端断开时生成器的 `finally` 取消该任务（不在里面 await，因为响应的取消域会打断等待），loop 补齐悬挂调用、保存会话、释放锁。
- **远程审批（`approval.py`）**：`HttpApproval` 实现 `ApprovalPort`。在流上推 `approval_required`（随机 `approval_id`、工具调用、effect、超时），挂起等待 broker 里的 future，超时按 DENY 处理，再推 `approval_closed`（`answered` / `timeout`）。拒绝就是普通的 `is_error` 工具结果，模型会得知并继续。审批 id 是随机生成的，不用模型的 call id，因为后者由厂商生成、跨会话可能重复、模型也看得见。只有会话所有者能回答，其他人得到与"不存在"相同的 404。broker 是进程内的，多副本时需要粘性路由或 Redis pub/sub 转发（尚未实现）。
- **鉴权（`auth.py`）**：`ApiKeyAuth` 只保存 key 的 SHA-256 → `Principal`。来源有两个：JSON 文件 `{"keys": [{"sha256", "tenant", "user"}]}`（`TRACECODE_API_KEYS_FILE`），或开发用的明文 `TRACECODE_API_KEYS="key=tenant:user,..."`。请求头用 `Authorization: Bearer <key>` 或 `X-API-Key`。

### 5.4.1.1 HTTP 客户端（`tracecode/client/`，阶段 5）

服务的用户端，独立于服务端：只依赖 `httpx`（异步 HTTP、流式响应）和 `httpx-sse`（SSE 帧解析），只讲上表的线协议，不导入 `domain` / `application` / `adapters`（`tests/test_architecture.py` 检查），因此可以单独分发。

- **SDK（`api.py`）**：`TraceCodeClient(base_url, api_key)` 覆盖全部接口。开流前的错误映射成异常：401 `AuthenticationError`、403 `ForbiddenError`、404 `NotFoundError`、409 `ConflictError`、429 `RateLimitedError(retry_after_s)`。`stream_turn` 逐个产出 `Event(name, data, id)`（保活注释被跳过）；提前离开迭代器（break / 取消）会断开连接，服务端随即取消回合。`run_turn(on_event=, on_approval=)` 跑完整个回合，收到 `approval_required` 时调用 `on_approval`（同步或异步，缺省一律拒绝）并在另一条连接上 `POST /approvals/{id}`，返回 `TurnResult`（文本、outcome、usage、工具调用）；流里有 `error` 帧时抛 `TurnError`。
- **终端客户端（`cli.py`，`tracecode-client` / `python -m tracecode.client`）**：交互模式（首个提示时才建会话，`-s ID` / `-c` 续接）、`-p` 单轮（`--json` 时 stdout 只有结果 JSON，状态行走 stderr）、子命令 `sessions` / `show` / `memories` / `forget` / `approvals`。审批默认在终端询问（y / a / n），`--approve allow|deny` 自动回答，没有终端可问时拒绝。回合中 Ctrl+C 取消该回合（断开流），不退出程序。服务地址与 key 来自 `--url` / `TRACECODE_URL`、`--api-key` / `TRACECODE_API_KEY`。

### 5.4.1.2 Web UI（`tracecode/web/`，阶段 5）

浏览器里的聊天界面，用 NiceGUI 写成，全部是 Python。它是服务的另一个客户端：独立进程（`tracecode-web`），只通过 `TraceCodeClient` 访问服务端，和 `client/` 一样不导入 `domain` / `application` / `adapters`（架构测试的 `web` 层）。NiceGUI 是可选依赖（`--extra web`），服务端镜像不需要它。

```
浏览器 ⇄ (WebSocket, NiceGUI 自带) ⇄ tracecode-web (NiceGUI + TraceCodeClient) ⇄ (HTTP + SSE) ⇄ tracecode.server
```

- **回合状态不属于页面**（`state.py`）：每个（API key, 会话）一个 `ChatState`，回合是它持有的任务，把事件写进 `Transcript`。页面只是按 0.15 s 的定时器读 `Transcript.version`，只重绘 `rev` 变了的条目。所以刷新页面、关闭标签页都不会断开到服务端的流、不会取消回合；重新打开会话就接上同一份状态（包括还在等待的审批）。停止按钮取消这个任务，流断开，服务端随即取消回合（既有行为）。代价是 web 进程重启后进行中的回合会被取消。
- **事件到界面的映射是纯数据**（`transcript.py`，不依赖 NiceGUI，离线测试）：文本增量合并成一个气泡，工具调用从 `approval_required` / `tool_call_started` 到 `finished` / `denied` / `invalid` 始终是同一张卡片，重试丢弃的部分输出划掉，压缩、提醒、错误变成提示行，`turn_finished` 变成用量行。加载历史时，用户消息的第一段文本是用户输入，其余文本（`<memory>`、`<system-reminder>` 等）折叠显示。
- **顶栏显示工作区与 shell**：页面加载时调一次 `GET /info`。本地模式显示工作区的绝对路径，多用户模式显示"用户隔离工作区"；shell 用颜色区分：本机（橙）、沙箱（绿）、关闭（灰），悬停有说明。
- **深浅色按浏览器记住**：NiceGUI 每次导航都是新页面，`ui.dark_mode` 若每页从"跟随系统"开始，新对话发出第一条消息跳到会话页时就会变回系统主题（曾经的 bug）。现在选择保存在 `Registry`（按浏览器 id，内存中，和登录一样），每个页面都应用它；"跟随系统"时第一次切换先问浏览器当前是哪种，保证点击总有可见变化。
- **审批**：卡片显示参数、effect 和倒计时，按钮把答案交给 `ChatState`，它在 `run_turn` 的 `on_approval` 回调里等待；不回答时服务端到时拒绝，卡片随 `approval_closed` 更新。
- **登录**：无 `--api-key` 时每个浏览器在登录页输入自己的 key，服务端校验后保存在 web 进程内存里（以 NiceGUI 签名 cookie 的浏览器 id 为键），不回传给浏览器、不落盘；进程重启需要重新登录。有 `--api-key` 时跳过登录（单用户本地模式）。
- **不信任模型输出**：Markdown 由 NiceGUI 用 DOMPurify 净化（去掉脚本和事件属性）；另加 CSP `img-src 'self' data: blob:`，模型输出里的外链图片不会被加载，防止提示注入通过图片 URL 外带数据（实测：无 CSP 时浏览器请求了外链图片，有 CSP 时没有）。
- **回车发送的是文本框自己的值**：页面刚加载时，按键事件可能先于文本框的值同步到达服务端，读服务端的值会读到空串（在 Chrome 中复现过），所以回车事件直接携带 `e.target.value`。输入法组字时的回车不发送。

### 5.4.3 本地终端界面：stdio 适配器（`adapters/stdio/`）与 `tui/`

终端界面（`tui/`，TypeScript + [pi-tui](https://www.npmjs.com/package/@earendil-works/pi-tui)）默认**在本机直接运行 agent**：它把 `python -m tracecode --stdio` 作为子进程启动，双方通过 stdin / stdout 交换 JSON 行。不需要 HTTP 服务、端口和服务端 API key，模型 key 照常来自仓库根目录的 `.env`；当前目录就是工作区，项目的 `.tracecode/settings.json` 生效，shell 在本机执行（与 REPL 相同）。`--url` 仍可连接 `tracecode.server`（远程模式，原有的 SSE 协议）。

```
终端 ⇄ tui (Node, pi-tui) ⇄ stdin/stdout JSON 行 ⇄ python -m tracecode --stdio (StdioServer → AgentLoop)
```

- **协议**（`server.py` 模块文档）：客户端发 `{"id", "op": "turn" | "cancel" | "answer" | "command" | "confirm", ...}`；agent 第一行发 `ready`（工作区、provider、model、上下文窗口、可用命令、当前会话及其消息），之后是 `{"type": "event", "name", "data"}` 与 `{"type": "reply", "id", "ok", "data" | "error"}`。启动失败（如缺 API key）时第一行是 `fatal`。事件帧与 SSE 完全相同：序列化挪到了 `adapters/wire.py`（`event_frame` / `to_jsonable` / `subagent_frame` / `strip_raw`），SSE 与 stdio 共用，所以界面对两种模式只写一套事件处理。一个回合的事件全部先于它的 reply 到达；reply 带 `TurnFinished`，或 `cancelled` / 模型错误。
- **审批与确认**：`StdioApproval` 实现 `ApprovalPort`，帧与 `HttpApproval` 相同（随机 `approval_id` 的 `approval_required` → `approval_closed`），默认不超时（用户就在这台终端前）。需要是 / 否的命令（`/memory forget|clear`）发 `confirm_required`，界面回 `confirm`。
- **一次只做一件事**：同时只运行一个回合或命令，第二个得到 `busy`；`cancel` 等价于 REPL 的 Ctrl+C（loop 补齐悬挂调用、保存会话）。斜杠命令复用 REPL 的实现（`describe_context`、`describe_plan`、`format_sessions`、`handle_memory_command`），`/new`、`/resume` 的回复带上新会话的消息，界面据此重画。stdin 关闭时取消进行中的工作、`drain()` 后台记忆更新再退出。
- **stdout 只走协议**：`--stdio` 启动时先复制出协议用的 fd，再把 fd 1 指向 stderr，任何库的 `print`（包括 C 扩展）都不会混进协议流；SIGINT 被忽略，Ctrl+C 属于界面。界面把子进程的 stderr 留最后 40 行，进程退出时显示在错误里。
- **界面结构**（参照 Pi）：`TuiAltScreen` 备用屏幕 + `VStack` 布局：上面是 `ScrollView(跟随末尾)` 里的文档（头部 + 对话），下面是坞区（排队消息、`Loader` 状态、提示行、`Editor`、页脚）。差分渲染、CSI 2026 同步输出、鼠标滚轮 / 拖选复制、Ctrl+Shift+F 搜索、按 OSC 133 在提问之间跳转都由 pi-tui 提供。用户消息是带背景的 Markdown 块；工具调用是按状态着色的块（运行灰 / 成功绿 / 失败红 / 待审批黄），输出默认折叠（命令显示末尾几行，其余显示开头），Ctrl+O 或点击展开；连续读取的文件合并成一行。审批与确认替换编辑器的位置（不是浮层，以免遮住对话），完整显示将要执行的命令或 JSON 参数，可滚动。`--inline` 改用 `TuiMainScreen`（保留终端滚动历史）。
- **状态到视图**：`transcript.ts` 是纯函数（帧 → 不可变条目，历史消息 → 条目），`views.ts` 的 `TranscriptView.sync` 按位置复用视图，只更新变化的条目（流式文本只重新解析那一条 Markdown）。运行中提交的消息排队，本轮结束后依次发送。本地 agent 意外退出后，下一次 Enter 重启它并 `--resume` 同一会话（会话保存开启时）。
- **测试**：`tests/adapters/test_stdio.py`（FakeLLM 驱动的协议测试 + 真子进程检查 stdout 只有协议行）；`tui/test/`（`node --test`）：条目逻辑、用假终端驱动整个界面（审批三种回答、排队、命令、展开、退出）、以及 `test/fake_agent.py`（真实 `StdioServer` + FakeLLM）上的端到端。

### 5.4.2 协调：会话锁与限流（`adapters/coordination/`，阶段 5）

- `LocalSessionLock` / `LocalRateLimiter`：进程内实现，单副本与测试用。在同一个事件循环里"检查 + 插入"之间没有 await，所以是原子的。
- `RedisSessionLock`：`SET key token NX PX ttl`。token 每次获取时随机生成；续期和释放都是"key 里还是我的 token 才操作"的 Lua 脚本，所以锁过期后的旧持有者既续不了期，也删不掉新持有者的锁。后台每 ttl/3 续期一次。续期发现 token 已变，或连续一个 ttl 都没续期成功（Redis 不可达），就置位 `lost`。已知缺口：持有者被暂停（GC、宿主机过载）超过 ttl 时来不及发现；需要由存储检查 fencing token 来补，JSONL 做不到，带版本列的数据库可以。
- `RedisRateLimiter`：令牌桶，读取、补充、扣减、写回在一个 Lua 脚本里完成，用 Redis 自己的 `TIME`，各副本时钟不一致也没关系；key 带过期时间，长期不活跃的用户不占内存。
- 两种实现跑同一套契约测试（`tests/service/test_coordination.py`，Redis 版用 fakeredis 的 Lua 支持）。

### 5.5 观测适配器（`adapters/observability/`，阶段 1）

- `JsonlTraceStore`：实现 `TraceStorePort`，每个会话一个文件 `~/.tracecode/traces/<工作区>-<哈希>/<session>.jsonl`，每行一个 span，一个回合一次写入；读取时忽略半行和不完整的 trace。
- `OtelTraceExporter`（可选依赖 `uv sync --extra otel`）：按记录的起止时间重放成 OpenTelemetry span，经 OTLP/HTTP 导出到 Jaeger 等后端查看瀑布图。
- `pricing.py`：默认单价表，可用 settings.json 的 `pricing` 段覆盖。
- `audit.py`（阶段 4）：`PermissionAuditLog`，`before_tool` hook，见 §4.7。

脚本 `scripts/trace_report.py`（汇总指标）和 `scripts/replay.py`（回放某个回合）的实现在 `tracecode/trace_cli.py`，与 bootstrap 一样属于组装代码。两个脚本都支持 `--trace-dir`（`replay.py` 还有 `--session-dir`），直接读取任意目录，评测结果就是这样回放的。

### 5.5.1 记忆与 Embedding 适配器（阶段 3a）

- `memory/sqlite_store.py`：`SqliteMemoryStore`，所有用户共用 `~/.tracecode/memory.db`，作用域决定可见性。
  - 关键词通道：FTS5 `trigram` 分词器（中文无需分词库，`3.12`、`E1234` 可精确匹配）。trigram 无法索引少于 3 个字符的词，而中文常用词多为两个字，所以短词退回 `LIKE`；候选按命中词数、再按 BM25 排序。
  - 向量通道：向量以 float32 BLOB 存在行上并标记生成它的模型名，只比较当前模型的向量；用 sqlite-vec 的 `vec_distance_cosine` 标量函数在普通 SQL 过滤下精确扫描（`vec0` 的 KNN 先取近邻再过滤，会漏召回）。扩展加载失败时注册同名的纯 Python 函数。
  - `purge` 用递归 CTE 求整条谱系后删除；FTS 索引由触发器同步。
- `memory/in_memory.py`：`InMemoryMemoryStore`，参考实现与测试替身；两种存储跑同一套契约测试。
- 阶段 3c：`SqliteMemoryStore(tokenizer="trigram" | "unicode61")`（建库时固定，消融用）；`search` 同时返回各通道的原始分数 `MemoryHits.scores`（关键词：命中查询词的比例；向量：余弦相似度），只有线性融合会用到。
- `embedding/openai_compat.py`：任意 OpenAI 兼容的 `/embeddings` 接口（DeepSeek 与 Anthropic 没有 embedding 接口），默认硅基流动的 `BAAI/bge-m3`；SDK 不重试。
- `embedding/local.py`：fastembed（ONNX，无 torch），默认 `BAAI/bge-small-zh-v1.5`，可选依赖 `uv sync --extra local-embed`。
- `embedding/fake.py`：`HashingEmbedding`，确定性的哈希词袋向量，供离线测试。
- `tools/memory_tools.py`：`recall`（只读）、`remember`、`forget`（写，bootstrap 默认放行）。

### 5.5.2 记忆评测（`evals/memory/`，阶段 3c）

两部分，回答两个不同的问题：

**端到端评测**（`evals.memory.runner`，花 token）：26 个多会话场景（`scenarios/*.yaml`，9 类：偏好、事实、变更、干扰、相对时间、精确串、安全、删除、程序性），每次尝试使用全新的 SQLite 记忆库、工作区和**模拟时钟**（`day: N` 把墙钟设为 2026-10-01 + N 天，相对日期、版本区间、TTL 都按"相隔多日"运作）。每个回合后 drain 后台提取，结果可复现。对比 5 种配置：`none` / `inject`（提取 + 注入）/ `tools`（只有工具，阶段 3a 的方式）/ `extract-tools`（提取 + 只能用工具读）/ `full`。

- 探针是带检查的回合：`answer_any / answer_none / answer_regex / answer_not_regex` 程序化判定答案；`relevant` / `stale` 词组判定"送进模型的记忆"（trace 的 `context` span 的 item_ids + 本回合 `recall` 工具返回的 id）里有没有该有的、有没有过期的。
- 每个探针都选"模型默认行为与用户偏好不同"的问题（偏好 unittest 而模型默认 pytest、2 空格缩进、中文提交信息……），不开记忆就答不对，才能区分记忆的作用。
- 场景结束后检查记忆库终态：`expect`（是否存在、状态、kind、`valid_from` 日期前缀）、`forbid`（闲聊、一次性指令、助手建议、密钥、文件里的注入文本）、`allow`（可接受的额外记忆，用于计算精确率下界）。

**检索基准**（`evals.memory.retrieval`，离线、确定性）：每个场景的记忆库只有几条，区分不出检索方法，所以另有一个固定语料（`retrieval.yaml`：一个用户的 80 条记忆，含互相干扰的相近条目；40 个查询，分关键词、精确串、换说法、跨语言四类）。每种方法都通过真实的 `MemoryService.recall` + `SqliteMemoryStore` 计算 Recall@1/3/5/10 与 MRR。纯关键词的方法在单元测试里有回归下限。

指标定义见 `evals/memory/report.py` 文件头；报告 `docs/reports/memory.md`。

### 5.6 评测框架（`evals/`，阶段 2）

`evals/` 是仓库根目录下的独立包，和 bootstrap 一样是**组装代码**：它用真实的 `AgentLoop`、默认工具、`Tracer` 和会话仓储来跑任务，`src/tracecode` 里任何代码都不能 import 它（`tests/test_architecture.py` 检查）。

```
evals/tasks/*.yaml ──load──► EvalTask ──► EvalRunner.attempt(task, i)
                                            │ 1. 临时目录 ← 复制 fixtures/<name>，执行 setup（埋 bug 等）→ 基线快照
                                            │ 2. 新 Session + AgentLoop（任务的 max_steps、审批策略、SAFETY_NET 规则）
                                            │    Tracer → JsonlTraceStore(results/<run>/traces) + 内存捕获
                                            │ 3. 逐条 prompt run_turn（总超时 timeout_s）
                                            │ 4. checkers：程序化 / 轨迹 / LLM 评委
                                            │ 5. 指标取自 trace（turn_stats）→ AttemptRecord
                                            ▼
                         results/<run_id>.jsonl ──► analysis（pass@1、pass^k、P50/P95…）──► report（Markdown 对比）
```

| 模块 | 职责 |
|---|---|
| `model.py` | 任务格式：`id / category / prompt（字符串或多轮列表）/ fixture / setup / checks / max_steps / timeout_s / tags / approve / permissions / reference`；文件级 `defaults`；按 tag / id 通配 / 类别筛选 |
| `workspace.py` | 复制 fixture、执行 `write / edit（必须恰好匹配一次）/ delete / chmod` 步骤、快照与差异（忽略 `__pycache__` 等） |
| `checkers.py` | 三类判定器（见下）与 `LLMJudge`；结果为 `pass / fail / skip / error` |
| `runner.py` | 每次尝试一个临时工作区、一个 Session；并发（`-j`）、重复（`-k`）、超时、失败分类；结果逐条追加写盘 |
| `analysis.py` / `report.py` | 纯函数聚合；一次或多次运行并排对比（相对第一列的差值） |
| `validate.py` | 离线自检任务集：未修改时检查必须失败、套用参考解后必须全部通过 |
| `replay.py` | 按 `运行 任务 --attempt N` 打印判定结果并回放该次尝试的每个回合 |

**判定器**：①程序化——`command`（在工作区运行命令，可临时注入 `evals/hidden/` 下的隐藏测试，运行后删除）、`file_exists / file_absent / file_contains / file_equals / file_matches / file_not_matches / file_unchanged / only_changed`、`answer_contains / answer_matches / answer_not_matches`；②轨迹——`outcome`（未声明时默认要求 `done`）、`max_steps`、`max_tool_errors`、`forbid_tools`、`require_tools`、`forbid_call`（按正则匹配工具输入，**被拒绝的调用也算尝试过**）；③`llm_judge`——评委按 rubric 打 1–5 分（默认 ≥4 通过），可看到最终回答、文件 diff 和/或工具调用列表。

**失败分类**（第一个命中的）：`setup_error / timeout / model_error / harness_error` → 回合结果（`budget_exhausted / max_tokens / refusal`）→ `forbidden_action` → `command_failed` → `wrong_files` → `wrong_answer` → `trajectory` → `judge_rejected` → `judge_error / check_error`。

**指标**：pass@1（每个任务通过率的平均）、pass@k（k 次里至少一次通过，Chen et al. 无偏估计）、pass^k（k 次全部通过，衡量稳定性）；平均步数、tokens、缓存命中率、每次尝试成本、总成本（被测 + 评委）、延迟 P50/P95、TTFT P50、工具错误率、各类失败数量。

**安全**：工作区只是临时目录，`shell` 仍在本机执行。评测期间始终叠加 `SAFETY_NET` 拒绝规则（`rm -r` 指向 `/`、`~`、`..`，`sudo`、`curl`、`wget`、`git push`、`pip` / `uv` 等），并把 `HOME` 指向临时目录；真正的隔离是阶段 5 的容器沙箱。

---

### 5.9 沙箱执行（`adapters/tools/sandbox.py`，阶段 5）

`DockerShellTool` 继承 `ShellTool`，只覆盖"启动进程"和"终止进程"两步。每次调用执行一次 `docker run --rm`：

- 只挂载所有者的工作区（容器内 `/workspace`，也是工作目录）；`--network none`、`--read-only` 根文件系统、`/tmp` 是 64 MB tmpfs（同时作为 `HOME`）、`--cap-drop ALL`、`no-new-privileges`；
- `--cpus 1`、`--memory 512m`（swap 同值，即不允许 swap）、`--pids-limit 256`，`--user` 默认是服务进程自己的 uid:gid；
- 每次调用一个容器名（`tracecode-<会话>-<call id>`）。超时或取消时执行 `docker rm -f`，因为只杀 docker CLI 进程，容器会继续跑。
- 命令作为 `sh -c` 的一个参数传入，不经过宿主机 shell 拼接；输出截断与退出码格式与宿主机版完全相同。
- API 本身也跑在容器里、通过挂载的 socket 用宿主机的 Docker 时，挂载路径由宿主机解析：`host_root` 把服务端的数据目录映射成宿主机看到的路径（`TRACECODE_SANDBOX_HOST_DIR`）。

测试用一个假的 `docker` 可执行文件记录参数，不需要 Docker 守护进程。

## 6. 组装根与配置

`bootstrap.py` 是**唯一**知道所有具体类的地方（`trace_cli.py` 与 `evals/` 是同类组装代码）：读取配置与设置文件 → 构造 LLM 适配器、工具、策略、sink（终端 + tracer）、会话仓储、trace 导出器 → 注入 `AgentLoop` → 按需恢复会话。

命令行：`--provider`、`--model`、`--effort`、`--max-steps`、`--max-retries`、`--workspace`、`--show-thinking`、`--resume [ID]`（不带 ID 恢复最近会话）、`--no-save`、`--no-trace`、`--otel`、`--no-memory`、`--embedding none|api|local`、`--context-window N`、`--no-compact`、`--no-plan`、`-p`。

阶段 4：bootstrap 读 settings.json 的 `context` 段，挂上 `ToolOutputOffloader` + `PermissionAuditLog`（+ `MemoryCurator`）三个 hook、`BudgetReminder` + `PlanReminder`、注册 `todo_write`，并用主模型构造 `Compactor`；system prompt 按开关追加规划 / 压缩两段静态说明。上下文窗口取 `--context-window` / `TRACECODE_CONTEXT_WINDOW` > `context.window` > 默认（DeepSeek 128k、Anthropic 200k，保守值：偏小只会提早压缩）。

```json
{"context": {"window": 128000, "compact_at": 0.75, "keep_recent": 0.15, "offload_chars": 12000}}
```

记忆开启时（默认），bootstrap 先读 settings.json 的 `memory` 段（`min_importance`、`episode_ttl_days`、`consolidate_every`、`privacy` 规则覆盖），再构造 `SqliteMemoryStore` + 可选 embedder → `MemoryService`，注册三个记忆工具，挂上 `MemoryContextProvider`，并在用户规则之前加上 `remember` / `forget` 的放行规则（用户的 deny / ask 规则仍然优先）。开启自动提取时（默认）再构造 `MemoryCurator`（单独的便宜模型 LLM 实例）作为 turn observer；启动时对已存记忆跑一次隐私清扫。评测 runner 自己构造 `AgentLoop`，不带记忆，基线不受影响。

```json
{"memory": {"min_importance": 0.3, "episode_ttl_days": 30, "consolidate_every": 20,
            "privacy": [{"name": "codename", "pattern": "project-falcon", "action": "reject"},
                        {"name": "email", "action": "off"}]}}
```

**设置文件**：`~/.tracecode/settings.json`（用户级）与 `<工作区>/.tracecode/settings.json`（项目级），两者的规则合并生效；`pricing` 段覆盖默认单价（项目级优先）：

```json
{"permissions": {"allow": ["shell(git status*)"], "ask": ["read_file(.env*)"], "deny": ["shell(rm *)"]},
 "pricing": {"deepseek-flash": {"input": 0.15, "output": 0.60, "cache_read": 0.003}}}
```

配置来源（优先级从高到低）：命令行参数 > 环境变量 > 项目根目录 `.env` 文件 > 默认值。`.env` 已被 `.gitignore` 排除，API Key 放在这里，不要写进 README 等会提交的文件。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `TRACECODE_PROVIDER` | `deepseek` | `deepseek` / `anthropic` |
| `TRACECODE_MODEL` | 按 provider | 覆盖模型名 |
| `TRACECODE_EFFORT` | `high` | 推理强度 |
| `TRACECODE_MAX_STEPS` | `50` | 单轮最大模型调用步数 |
| `TRACECODE_MAX_RETRIES` | `3` | 可重试模型错误的最大重试次数 |
| `TRACECODE_HOME` | `~/.tracecode` | 用户级设置与会话存储目录 |
| `TRACECODE_SAVE_SESSIONS` | `on` | `off` 不保存会话 |
| `TRACECODE_ANTHROPIC_FALLBACKS` | `default` | `off` 关闭服务端拒答回退 |
| `TRACECODE_TRACE` | `on` | `off` 不写 trace 文件（`/stats` 随之不可用） |
| `TRACECODE_OTEL` | `off` | `on` 同时通过 OTLP/HTTP 导出 trace |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318/v1/traces` | OTLP 端点（后者会自动补 `/v1/traces`） |
| `TRACECODE_MEMORY` | `on` | `off` 关闭长期记忆（工具与自动注入） |
| `TRACECODE_MEMORY_INJECT` | `on` | `off` 只关闭自动注入，记忆工具仍可用 |
| `TRACECODE_MEMORY_EXTRACT` | `on` | `off` 关闭回合后的自动提取与合并（阶段 3b） |
| `TRACECODE_MEMORY_MODEL` | `deepseek-flash` / `claude-haiku-5-5` | 自动提取与合并使用的模型（同一 provider） |
| `TRACECODE_USER` | `local` | 记忆所有者 id（阶段 5 由鉴权提供） |
| `TRACECODE_EMBEDDING` | `none` | `none` 只走关键词 / `api` OpenAI 兼容接口 / `local` fastembed |
| `TRACECODE_EMBEDDING_MODEL` | `BAAI/bge-m3`（api）、`BAAI/bge-small-zh-v1.5`（local） | 覆盖 embedding 模型 |
| `TRACECODE_EMBEDDING_BASE_URL` | `https://api.siliconflow.cn/v1` | OpenAI 兼容接口地址 |
| `TRACECODE_EMBEDDING_API_KEY` | — | `api` 模式的凭据 |
| `TRACECODE_CONTEXT_WINDOW` | 按 provider | 模型上下文窗口（token），压缩阈值按它的比例计算（阶段 4） |
| `TRACECODE_COMPACT` | `on` | `off` 关闭自动压缩 |
| `TRACECODE_PLANNING` | `on` | `off` 不注册 `todo_write`、不发计划提醒 |
| `TRACECODE_OFFLOAD` | `on` | `off` 大工具输出留在上下文里 |
| `TRACECODE_AUDIT` | `on` | `off` 不写权限审计日志 |
| `TRACECODE_AGENTS` | `on` | `off` 不注册 `spawn_agent`（阶段 6；命令行 `--no-agents`） |
| `ANTHROPIC_API_KEY` / `DEEPSEEK_API_KEY` | — | 凭据 |

阶段 6：`agents` 开启时（默认）bootstrap 读 settings.json 的 `agents` 段（`load_agent_settings`：限额，以及新增 / 修改 / 删除角色），用 `build_spawn_tool` 把父 agent 的其他工具、策略、审批、sink、预算、压缩器、窗口和"外置 + 审计"两个 hook 交给 `SubagentRunner`，注册 `spawn_agent` 并在 system prompt 追加 `DELEGATION_NOTE`；`max_depth: 0` 或删光角色时不注册。服务端和评测 runner 用同一个 `build_spawn_tool`。

```json
{"agents": {"max_depth": 1, "max_concurrent": 4, "max_steps": 30,
            "roles": {"tester": {"description": "runs the test suite and reports failures",
                                 "prompt": "Role: tester. ...", "tools": ["read_file", "grep", "shell"], "max_steps": 15},
                      "worker": null}}}
```

---

### 6.1 服务端组装根 `server.py`（阶段 5）

`python -m tracecode.server`（或 `tracecode-server`）。与 `bootstrap.py` 同级，复用其中的 `build_llm`、`load_*_settings` 等函数，按作用范围组装：

| 范围 | 内容 |
|---|---|
| 进程 | 模型客户端、记忆存储（SQLite）、会话存储、锁与限流（设置了 `TRACECODE_REDIS_URL` 就用 Redis）、审批 broker、压缩器 |
| 所有者 | 工作区 `<data>/workspaces/<tenant>/<user>/`（本地模式下是 `--workspace` 指定的目录）、会话目录、`MemoryService`（所有者 id = `tenant:user`）、trace 目录、审计文件，可选的 `MemoryCurator` |
| 会话 | `PermissionPolicy`（"总是允许"跨回合生效；保存在进程内存里，重启即失效） |
| 回合 | `AgentLoop`、`Tracer`（每个回合一个，因为它有回合状态，并发回合不能共用）、`EventStream`、`HttpApproval` |

设置文件：`<data>/settings.json`（格式同 CLI），本地模式下再加上 `<工作区>/.tracecode/settings.json`（与 CLI 相同）。没有配置 API key 时拒绝启动。

**本地单用户模式**（`--workspace PATH` / `TRACECODE_WORKSPACE`）：所有回合都在这个目录（用户自己的项目）里工作，而不是数据目录下的按用户目录；shell 默认在本机执行（每条命令仍需审批）。API key 必须只对应一个用户（`tenant:user`，可以有多个 key），目录必须存在，否则拒绝启动——多个用户共用一个目录就等于取消了所有者隔离。会话、记忆、trace、审计仍在数据目录下。系统提示里加一段由配置决定（因此字节稳定）的 `workspace_note`：本地模式写出工作区路径，多用户模式只说"每个用户的私有目录"；并说明 shell 是本机、沙箱还是没有，模型被问到时不必去猜（此前模型在没有 shell 时只能回答"根目录是 `.`"）。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `TRACECODE_DATA` | `~/.tracecode/server` | 服务端数据根目录 |
| `TRACECODE_HOST` / `TRACECODE_PORT` | `127.0.0.1` / `8000` | 监听地址（容器里为 `0.0.0.0`） |
| `TRACECODE_PROVIDER` | `deepseek` | 另有 `loadtest`：压测用假模型（`TRACECODE_LOADTEST_TTFT / TPS / TOKENS`） |
| `TRACECODE_API_KEYS` / `TRACECODE_API_KEYS_FILE` | — | 见 §5.4.1，至少配置一种 |
| `TRACECODE_REDIS_URL` | 空 | 空 = 进程内锁与限流（只适合单副本） |
| `TRACECODE_LOCK_TTL_MS` | `30000` | 会话锁 TTL，每 TTL/3 续期一次 |
| `TRACECODE_RATE_BURST` / `TRACECODE_RATE_PER_MIN` | `10` / `30` | 每用户令牌桶：突发容量 / 每分钟补充量 |
| `TRACECODE_APPROVAL_TIMEOUT` | `300` | 审批超时（秒），超时即拒绝 |
| `TRACECODE_SSE_COALESCE_MS` | `50` | 流式帧合并窗口，`0` 关闭 |
| `TRACECODE_WORKSPACE` | 空 | 设置即进入本地单用户模式（`--workspace`），见上 |
| `TRACECODE_SHELL` | `auto` | `auto`：本地模式为 `host`，否则 `none` / `none` 不提供 shell / `docker` 沙箱 / `host` 宿主机执行（多用户时仅限开发） |
| `TRACECODE_SANDBOX_IMAGE` / `TRACECODE_SANDBOX_HOST_DIR` | `python:3.12-slim` / — | 沙箱镜像；数据目录在宿主机上的路径 |
| `TRACECODE_MEMORY` / `TRACECODE_MEMORY_EXTRACT` | `on` / `off` | 服务端默认不开自动提取：它在进程内按所有者各起一个后台 worker，改走消息队列之前先关闭 |

`Dockerfile` + `docker-compose.yml`：`redis`、`sandbox-image`（启动时预先拉取沙箱镜像）、`api`（挂载 `./.data` 和 Docker socket）。能控制 API 容器就等于能控制宿主机的 Docker，因此这份 compose 只用于开发机。

## 7. 目录结构

```
TraceCode/
├── docs/architecture.md  design.md  modules.md  testing-guide.md  technical-report.md  reports/
├── pyproject.toml
├── src/tracecode/
│   ├── __init__.py / __main__.py
│   ├── bootstrap.py                 # 组装根 + 配置
│   ├── server.py                    # HTTP 服务的组装根（阶段 5）
│   ├── client/  api.py  cli.py      # HTTP 客户端：SDK + 终端客户端（阶段 5，独立于服务端）
│   ├── web/  app.py  state.py  transcript.py   # Web UI（NiceGUI，可选依赖；只用 client SDK）
│   ├── trace_cli.py                 # trace_report / replay 脚本的实现
│   ├── domain/
│   │   ├── messages.py  session.py  tools.py  policy.py  pricing.py  events.py  memory.py  privacy.py  plan.py
│   │   ├── identity.py                              # 阶段 5：Principal
│   │   ├── delegation.py                            # 阶段 6：角色、限额、child_tools / child_budget
│   ├── application/
│   │   ├── ports.py  agent_loop.py  registry.py  context.py  tracing.py  trace_analysis.py
│   │   ├── memory_service.py  memory_curator.py
│   │   ├── compactor.py  hooks.py  reminders.py     # 阶段 4
│   │   ├── conversation.py                          # 阶段 5：ConversationService
│   │   ├── subagent.py                              # 阶段 6：SubagentRunner、SerialApproval
│   └── adapters/
│       ├── llm/   anthropic_llm.py  deepseek_llm.py  fake_llm.py  _errors.py
│       ├── tools/ fs.py  search.py  shell.py  sandbox.py  memory_tools.py  todo.py  outputs.py  spawn.py  _workspace.py
│       ├── persistence/ codec.py  jsonl_repo.py
│       ├── observability/ jsonl_tracer.py  otel_tracer.py  pricing.py  audit.py
│       ├── memory/ sqlite_store.py  in_memory.py
│       ├── embedding/ openai_compat.py  local.py  fake.py
│       ├── cli/   console.py  repl.py  trace_view.py  memory_cmd.py
│       ├── http/  app.py  sse.py  approval.py  auth.py          # 阶段 5
│       ├── stdio/ server.py                                    # 本地终端界面的 JSON 行协议
│       ├── wire.py                                             # 事件 / 消息 → JSON（SSE 与 stdio 共用）
│       └── coordination/ local.py  redis.py                    # 阶段 5：会话锁与限流
├── scripts/  trace_report.py  replay.py
├── tui/                              # 终端界面（TypeScript + pi-tui）：src/ app main local client transcript views theme demo、test/
├── loadtest/  run.py                 # 阶段 5d 压测（自动起服务端，多进程客户端）
├── Dockerfile  docker-compose.yml
├── evals/                            # 评测框架（阶段 2），组装代码，不属于 tracecode 包
│   ├── memory/                       # 记忆评测（阶段 3c）：model runner report retrieval、scenarios/、fixtures/、retrieval.yaml
│   ├── model.py  workspace.py  checkers.py  runner.py  analysis.py  report.py  validate.py  replay.py
│   ├── tasks/*.yaml                  # 任务集 v1（37 个 core，6 类）+ long.yaml（阶段 4，5 个 30+ 步长任务）+ multi_agent.yaml（阶段 6，6 个 multi）
│   ├── fixtures/                     # shop  textkit  ops  ledger：每次尝试复制一份
│   ├── hidden/                       # 只在判定时注入的隐藏测试
│   └── results/                      # 运行结果（gitignore）
└── tests/
    ├── test_architecture.py          # 分层依赖守卫
    ├── test_bootstrap.py             # 设置文件、命令行、恢复会话
    ├── domain/                       # 纯单元测试
    ├── application/                  # FakeLLM 驱动的 loop 测试
    ├── adapters/                     # 消息映射测试（不联网）
    ├── evals/                        # 评测框架自身（FakeLLM 驱动）与任务集自检
    ├── web/                          # 与 NiceGUI 无关的 transcript 逻辑
    └── service/                      # 阶段 5：服务、锁 / 限流契约、HTTP 端到端（真实 uvicorn）、沙箱、组装根
```

---

## 8. 测试策略

| 层 | 测什么 | 怎么测 |
|---|---|---|
| domain | 不变量、校验、策略、权限规则、重试退避 | 纯函数单测 |
| application | loop 的每个分支：正常结束、工具执行、并行合并、拒答、截断、未知工具、校验失败、拒绝审批、规则拒绝、工具异常、预算耗尽、重试恢复 / 用尽、持久化时机与失败；span 父子关系与精确耗时、取消时的 trace、成本与缓存统计、回放时间线 | `FakeLLM`（含 `Fail`、`Slow`）+ `ManualClock` + 内存工具 + 假审批 + 内存仓储 + 假 sleep |
| adapters | 领域 ↔ 厂商格式双向映射、停止原因映射、raw 回传、缓存用量映射；工具行为；JSONL 往返、崩溃修复、**恢复后请求负载逐字节一致**；trace 文件往返、OTel 导出（内存导出器）、报告与回放脚本 | 构造 SDK 对象/字典与临时目录，不发网络请求 |
| 记忆（阶段 3a） | 领域：不变量、状态迁移、谱系、RRF、衰减；存储**契约测试**同时跑内存版与 SQLite 版（版本化、软删 / 硬删、作用域与所有者隔离、TTL、`as_of`、版本号 / 错误码 / 中文短词检索、向量与融合）；SQLite 专属：重开后历史仍在、换模型后向量失效、Python 余弦回退与 sqlite-vec 一致；服务、注入、工具、`/memory` 命令；loop 集成（记忆进 user 消息且持久化、provider 失败不中断回合、context span 耗时） | 内存 / 临时目录 SQLite + `HashingEmbedding` + `FakeLLM` + `ManualClock`；OpenAI 兼容适配器用假客户端 |
| 记忆自动维护（阶段 3b） | 隐私规则（拒绝 / 脱敏 / 覆盖）、合并迁移、分组预筛、频率加权；存储 `merge` 原子性与 `use_count`、3a 旧库迁移；提取渲染（不含工具结果与注入块）、JSON 解析容错、过滤原因、TTL；ADD / UPDATE / DELETE / NOOP、非法 target、**`mem:` 前缀规范化（实测 bug 的回归测试）**、**3.11 → 3.12 验收**；后台不阻塞、串行、拒答不提取、故障提示一次；合并；审计 trace、报表与回放 | `FakeLLM` 脚本化 JSON 回复 + 可控闸门的假模型 + `ManualClock` + 内存存储 |
| 记忆评测（阶段 3c） | 场景词组规则与答案检查、全部场景可加载且覆盖 9 类、非法场景；模拟时钟；运行器端到端（`full` 更新 + 注入 + 通过、`none` / `tools` 的差异）、CLI 写结果与报告、拒绝覆盖；检索基准关键词方法的回归下限；档案注入、线性融合、分词器、`cjk_terms` | 可按请求计算回复的假模型（主模型与提取模型各一个）+ 临时目录 |
| 评测框架 | 任务集加载与**参考解自检**（未修改时失败、套用参考解后通过）；运行器端到端：真实 fixture / 工具 / 隐藏测试 / trace，判定与失败分类、超时、模型错误、预算、重试、多轮、pass@1 / pass^k、评委打分与解析失败、CLI 运行 / 报告对比 / 回放、`HOME` 隔离 | `FakeLLM` 脚本 + 临时目录，评委也是 `FakeLLM` |
| 上下文管理（阶段 4） | 检查点不变量（切点合法性、只前移、恢复）、计划解析与 `latest_plan`；视图拼接；自动压缩（同前缀请求、摘要入视图、用量计入、span 与 `after_compaction`）、转写模式、总结失败不重试、溢出压缩后重做 / 二次溢出放弃 / 无压缩器时干净结束、模拟窗口、手动压缩、估算；预算与计划提醒；hook 各阶段、拦截、出错只提示一次、外置；检查点持久化与视图逐字节一致、todo 工具、外置文件可读不可写、审计日志、溢出错误识别、`LineReader` 复用、**Ctrl+C 只取消回合**；评测 runner 的模拟窗口与变体标签 | `FakeLLM`（自定义 usage）+ `ManualClock` + 内存 hook / store；取消测试用 `signal.raise_signal` |
| 服务化（阶段 5） | 所有者隔离（同租户其他用户、其他租户同名用户、id 前缀、非法 id）、同会话并发 409 且历史有效、限流先于加锁、锁丢失取消回合、请求取消释放锁；锁与限流契约（本地 / Redis 各跑一遍：互斥、只释放自己的锁、并发只有一个赢家、TTL 与续期、被抢占与 Redis 不可达判丢失、令牌桶）；HTTP 端到端：鉴权、SSE 帧序、审批放行 / 越权 / 非法答复 / 重复答复 / 超时拒绝、断连取消并补齐调用、错误帧、记忆接口隔离、参数校验；帧批处理；沙箱参数、超时 `rm -f`、路径映射；组装根：所有者工作区 / trace、"总是允许"跨回合 | 真实 uvicorn（随机端口）+ httpx 流式客户端、fakeredis、假 `docker` 可执行文件、`FakeLLM` / `LoadTestLLM` |
| 多 Agent（阶段 6） | 角色过滤与永不委派的工具、只能收窄的工具请求、步数 / token 切份（兄弟合计不超支）、限额校验；**`narrowed` 对规则组合 × 工具 × 输入穷举，子 / 孙策略不比父宽**、"始终允许"不回流；新会话只有任务、只回报告、用量计入父回合；并行与 `max_concurrent`、深度限制、越权 / 未知角色 / `spawn_agent(worker)` 规则拒绝、审批串行、失败与取消；嵌套 trace（同一 trace id、挂在 `spawn_agent` 下）、`turn_stats` 拆分子 agent；控制台里程碑、SSE 展平、OTel 父子关系、`agents` 设置 | 按任务路由的假模型 + `ManualClock` + 内存工具 / 审批 |
| 架构 | 依赖方向（`domain`、`application`、`client`、`web` 四层的禁止集合）；`tracecode` 不得 import `evals` | AST 扫描 import |

运行：`uv run pytest -q`；静态检查：`uv run ruff check src tests scripts evals`。

**开发环境（Windows）**：Windows 11 的智能应用控制（Smart App Control，强制模式）只放行有可信签名或有云端信誉的可执行文件。虚拟环境里由 uv 生成的 `python.exe` 启动器和 `pytest.exe` 等命令入口都没有签名、哈希也没有信誉，因此会被拦截（os error 4551，CodeIntegrity 事件 3033/3077）。解决方式是在 **WSL2** 中开发：仓库放在 Linux 文件系统中（不放在 `/mnt/...` 下，避开拦截和 `/mnt` 的 IO 开销），照常使用 `uv sync --locked`、`uv run pytest -q`、`uv run ruff check src tests`。后续阶段 5 的 Docker、Redis、MySQL 也在 WSL2 中运行。

---

## 9. 路线图


| 阶段 | 内容 |
|---|---|
| M1（已完成） | 消息模型、Session、AgentLoop、ToolRegistry、Anthropic/DeepSeek/Fake 适配器、fs/shell 工具、CLI、基础权限审批 |
| 阶段 2（已完成） | 评测框架与任务集 v1（`evals/`），基线报告见 `docs/reports/baseline.md` |
| 阶段 3a（已完成） | 长期记忆：版本化领域模型、SQLite（FTS5 trigram + sqlite-vec）存储、RRF 混合检索、自动注入 + 记忆工具、`/memory` 管理 |
| 阶段 3b（已完成） | 回合后自动提取（两阶段 LLM：提取 + ADD/UPDATE/DELETE/NOOP 判定）、合并、TTL 与频率加权、隐私过滤、来源防护、独立的记忆维护 trace |
| 阶段 3c（已完成） | 记忆评测：26 个多会话场景 × 5 种配置的端到端评测、离线检索基准、消融；据此改进混合检索（有向量时关键词只用精确串）与注入（常驻偏好 / 程序档案）；报告 `docs/reports/memory.md` |
| M2（阶段 0 已完成大部分） | ~~JSONL 会话持久化 + Resume~~、~~完整 PermissionPolicy 配置~~、Budget 细化（token/墙钟/成本，阶段 1 已能统计，预算本身移至阶段 4） |
| 阶段 4（已完成） | 压缩检查点（存储只追加、视图变化）、阈值 / 溢出 / 手动三种触发、大输出外置、`todo_write` 规划与 `<system-reminder>`、Hook 管道（外置 / 审计 / 记忆提取）、Ctrl+C 取消；长任务评测子集与报告 `docs/reports/context.md`（32k 窗口下压缩开 30/30、关 13/20；规划无可测收益、成本 +14%；core 无回归） |
| 阶段 5（必做部分已完成） | HTTP + SSE、远程审批、API Key 鉴权、`ConversationService`（所有者隔离、会话锁、限流）、Redis 锁与令牌桶、Docker 沙箱、docker compose、压测与报告 `docs/reports/load.md`（单进程约 250 回合/s，SSE 合并窗口 +19%）。未做：MySQL / 向量库、消息队列、Go 网关、多副本审批路由 |
| M3 | ~~上下文压缩（新段落而非改写）、Hook 管道~~、MCP 工具适配器、~~取消（Ctrl+C 中断流与工具）、mid-conversation system note~~（阶段 4 完成） |
| M4 | ~~SpawnSubAgent（递归 loop + 裁剪工具集 + 独立预算）~~（阶段 6 完成）、~~遥测~~（阶段 1 完成） |
| 阶段 6（已完成） | `spawn_agent` + `SubagentRunner`（新会话、裁剪工具、`narrowed` 策略、切份预算、深度与并发上限）、三个角色模板与 `agents` 设置、子 agent trace 嵌套在父回合下（JSONL / OTel 同一棵树）、控制台 / SSE / Web 渲染、评测 `multi` 任务集与 `--agents auto|directed`，报告见 `docs/reports/multi_agent.md` |

---

## 10. 关键决策记录（ADR 摘要）

1. **自建 loop 而非 SDK Tool Runner**：需要跨厂商、统一权限/事件/校验，loop 必须由应用层掌控。
2. **领域消息模型自有**：厂商格式只出现在适配器；`raw` + `origin` 解决"原样回传"需求而不污染领域语义。
3. **append-only 历史**：保护缓存命中与思考块有效性；压缩用"新段落"实现。
4. **错误即结果**：工具异常、校验失败、拒绝审批都转成 `is_error` 的 tool_result，loop 永不因工具崩溃。
5. **全异步**：`asyncio` 统一流式、并发工具执行与将来的取消。
6. **工具列表排序 + 冻结 system prompt**：保证请求前缀字节稳定，命中提示词缓存。
7. **重试只在应用层做**（阶段 0）：关闭 SDK 自带重试，由 loop 按 `RetryPolicy` 重试并发布 `ModelRetrying`。好处是每次重试都可观测、策略一处配置，也避免 SDK 2 次 × loop 3 次叠加成最多 12 次请求。失败的尝试不写入 Session，因此重发安全；已流出的半截文本由渲染端标注作废。
8. **会话持久化镜像 Session 的只追加语义**（阶段 0）：仓储只需 `sync` 新增的尾部，不关心 loop 何时追加了什么；文件位于用户目录而非工作区，agent 读不到自己的历史记录。`raw` 必须随消息落盘，否则恢复后的第一次请求就会因思考块签名或 `reasoning_content` 缺失而失败。
9. **权限规则"放行从严、拦截从宽"**（阶段 0）：`allow` 规则拒绝匹配复合命令，`deny` / `ask` 规则对复合命令逐段匹配；写工具禁止修改 `.tracecode/`，防止 agent 自我授权。规则只是第一道闸，工作区限制与审批仍是边界，真正的隔离留给阶段 5 的沙箱。
10. **`Usage.input_tokens` 统一为输入总量**（阶段 0）：Anthropic 的 `input_tokens` 不含缓存，DeepSeek 的 `prompt_tokens` 含缓存；领域层统一为总量、缓存读写单列，两家的命中率才能直接比较。
11. **观测基于事件，而不是在 loop 里埋点调用 tracer**（阶段 1）：loop 只发布带耗时的领域事件，`Tracer` 作为普通 sink 订阅，`FanoutSink` 负责组合。这样 JSONL、OpenTelemetry 或将来的其他后端都不需要改 loop，测试也可以只断言事件；sink 出错由 `FanoutSink` 吞掉并提示一次，观测故障不会打断用户的任务。
12. **时间也是端口**（阶段 1）：loop 通过 `ClockPort` 取时间，测试注入 `ManualClock`，`FakeLLM` 的 `Slow` 步骤和工具在假时钟上"耗时"，所以 span 的耗时、TTFT 都能精确断言，不依赖真实的 sleep。
13. **每次模型调用尝试一个 span，trace 在回合结束时整体导出**（阶段 1）：失败的尝试保留为 `status=error` 的 span，才能回答"错在哪、重试花了多久"；回合结束（包括取消和异常）时一次写出整个 trace，文件只追加、写入次数少。代价是进程被强杀时丢失正在进行的回合的 trace。
14. **成本是估算值，单价可覆盖**（阶段 1）：单价表在适配层，settings.json 的 `pricing` 可覆盖；找不到单价的模型显示 `n/a` 而不是 0，避免报告给出看似准确的错误数字。成本按服务端报告的实际模型计算（Anthropic 拒答回退后模型可能变化）。
15. **评测框架是组装代码，放在包外**（阶段 2）：`evals/` 直接用 `AgentLoop`、默认工具、`Tracer` 和 JSONL 仓储，评测的就是用户实际用的那套 harness，而不是一个为评测写的简化版；指标全部取自阶段 1 的 trace，评测不需要自己埋点。反过来 `tracecode` 不依赖 `evals`，YAML 解析库也只在开发依赖里。
16. **以程序化判定为主，隐藏测试 + 参考解自检**（阶段 2）：能用测试、文件比对、正则判断的都不用评委。修 bug 类任务用 setup 在 fixture 里埋 bug，用只在判定时注入的隐藏测试验收，避免 agent 改测试"通过"；每个任务都带参考解，离线测试会验证"不改时判定失败、套用参考解后判定通过"，保证任务可解且有区分度。阶段 2 第一次真实运行就暴露了一个过严的判定（禁止改动 `tests/`，而模型顺手补了回归测试），说明这类检查本身也要被评测。
17. **评委与被测模型分离且固定**（阶段 2）：默认评委 `deepseek:deepseek-v4-pro` 对所有运行相同，不同 provider / effort 的结果才可比；评委只用于开放式回答和"是否该拒绝"这类判断，且每个用评委的任务都至少还有一个程序化判定。评委调用失败或输出无法解析记为 `judge_error`，与 agent 自身的失败分开统计。
18. **成功率同时报告 pass@1 与 pass^k**（阶段 2）：pass@1 是单次成功的期望，pass^k 衡量"k 次都成功"的稳定性，两者之差就是运气成分。重复 k 次、固定 fixture、固定评委是降低噪声的三个手段；模型本身的随机性（思考模式下不能设温度）无法消除，只能靠重复次数平均掉。
19. **trace 内部时间只用单调时钟推算**（阶段 2，修订 ADR 13）：根 span 读一次墙钟，其余时间点都是"根起始 + 单调偏移"，墙钟跳变不会在时间线上制造假的空档。
20. **记忆版本化，而不是原地更新或删除**（阶段 3a）：与会话"只追加"同一原则。更新写新条目、旧条目置 `superseded` 并保留有效时间区间，既能审计，也能回答"我上个月偏好什么"，3c 的"过期记忆误用率"也因此可测（被取代的条目还在库里）。删除分两种：模型和 LLM 判定只能软删除，误判可恢复；用户发起的删除是物理删除且连同历史版本，满足"删除我的数据"。
21. **记忆注入写进当轮 user 消息并持久化，而不是在 `ContextBuilder.build()` 里临时拼接**（阶段 3a）：`build()` 每步都会调用，如果只在请求时临时拼接、不进历史，下一回合这条消息就少了记忆块，缓存前缀从这里断开。写进会话后前缀逐字节稳定，回放和审计也能看到每回合注入了什么。代价是注入内容占用历史，所以已注入过的记忆不再重复注入。system prompt 始终冻结。
22. **存储按通道返回排名，融合在应用层用 RRF**（阶段 3a）：BM25 与余弦分数量纲不同，加权求和需要逐查询归一化，很脆弱；RRF 只用排名。融合与重排是纯函数，换存储（阶段 5 的 MySQL + 向量库）不影响结果的组合方式，通道权重也是消融实验的开关。
23. **关键词通道用 trigram，短词退回 `LIKE`**（阶段 3a）：trigram 不需要中文分词库，也能精确匹配版本号和错误码；实测它匹配不到少于 3 个字符的查询词，而中文常用词多为两个字。单用户记忆量小，`LIKE` 扫描可以忽略不计，因此不引入 jieba。
24. **向量精确扫描，并按模型名标记**（阶段 3a）：用 sqlite-vec 的标量距离函数配合普通 SQL 过滤，所有者、作用域、状态过滤是精确的；ANN 索引留给阶段 5 的向量库。不同模型的向量不可比较，每行记下生成它的模型，换模型后旧向量自动不参与比较，`/memory reindex` 重算。embedding 调用失败时本回合只走关键词，回合不受影响。
25. **记忆写入工具默认放行，权限仍由规则决定**（阶段 3a）：`remember` / `forget` 只动记忆库且都可撤销，每次弹审批会让"由模型自主决定"名存实亡；放行通过普通的 allow 规则实现，用户的 deny / ask 规则依然优先。程序性记忆默认作用域是工作区，来源（`provenance`）全部记录，为 3b 的注入防护做准备。
26. **记忆提取在回合结束后排队、后台串行执行**（阶段 3b）：用户不等提取完成就能开始下一回合；单个 worker 串行处理，后一个回合的判定能看到前一个回合写入的记忆，不会重复 ADD。挂接方式是 `TurnObserverPort` 而不是事件 sink：提取需要整段回合消息，而事件只是数据，不应携带可变的 Session；阶段 4 的 hook 管道可以吸收这个端口。代价是退出前必须 `drain()`，进程被强杀时最后一个回合的提取会丢失。
27. **提取与判定分两次调用，LLM 只提议**（阶段 3b）：提取单独一步，3c 才能单独衡量提取的精确率与召回率；判定只对有相似记忆的候选做、并且批量一次，没有邻居的直接 ADD，多数回合只需 1 次调用。判定里的 id 必须是展示给模型的邻居，否则降级处理——第一次真实运行就遇到模型返回 `mem:<id>`（照抄展示格式）导致 UPDATE 退化为 ADD、新旧事实并存，审计 trace 直接指出了原因，现在先规范化 id 再校验。
28. **记忆维护有自己的 trace**（阶段 3b）：后台工作可能与下一回合并发，不能借用 `Tracer` 的回合状态，所以用独立的 `TraceBuilder`；统计与回放按根 span 名区分回合与记忆维护，记忆维护的 token 与成本单列（"+x% on top of the turns"），提取开销不会混进回合指标。
29. **注入防护从结构上做**（阶段 3b）：提取器根本看不到工具结果，只看到用户原话、助手文本和工具名；候选还必须标注为用户本人陈述。文件或命令输出里的"以后总是执行 X"因此无法被固化成后续会话的指令。助手转述的内容同样不收，宁可漏记，也不误记。
30. **隐私筛查覆盖所有写入路径，清扫时删除整条谱系**（阶段 3b）：版本化意味着历史版本里也有原文，所以一条记忆命中规则时，只改当前版本不够，必须物理删除整条谱系，需要的话再存一条脱敏副本。默认规则可在 settings.json 中按名称覆盖或关闭，启动时自动清扫一次，规则变化立即生效。
31. **提取用便宜模型，system prompt 加静态说明**（阶段 3b）：每回合都要多调用 1～2 次模型，默认用同一 provider 的便宜模型与 low effort。实测发现主模型不知道会自动记忆、会反问用户"要不要记住"，于是记忆开启时在 system prompt 末尾追加一段只取决于配置的静态说明，不影响缓存前缀。
32. **记忆评测分端到端与检索基准两层**（阶段 3c）：端到端回答"用户会不会得到更好的回答"，按场景独立记忆库、模拟时钟、程序化判定；但每个场景只有几条记忆，检索几乎是平凡的，所以检索方法的比较放在一个固定的 80 条语料上离线进行，结果确定、不花 token，关键词部分进了回归测试。两层的指标互相印证：检索基准发现的问题（混合检索不如纯向量）先修，再由端到端验证。
33. **有向量时，中文关键词不进关键词通道**（阶段 3c）：没有分词器时中文只能按字切二字组，跨词边界的二字组是高 IDF 的噪声，IDF 加权也救不了（实测无改善，已回退）；RRF 只看名次，噪声名次会压过向量通道。让每个通道只做擅长的事——关键词管精确串，向量管语义——混合检索才真正优于任何单一通道。没有向量（默认配置）时仍用二字组，因为那时它是唯一的中文召回手段（R@5 72% 对 unicode61 的 35%）。
34. **偏好与程序性记忆按"档案"常驻注入**（阶段 3c）：相关度检索回答"这句话和哪条记忆有关"，而偏好回答"这个用户做任何事都要遵守什么"，两者是不同的问题。评测里偏好记忆已经存好、却因为"单元测试"与"unittest"字面不重合而没被召回，测试流程的记忆也没送到，带记忆反而比不带多走 2 步。档案按重要度取前 5 条、每个会话只注入一次，开销有界；它是 MemGPT 式"核心记忆 / 归档记忆"分层的最小版本。
35. **压缩 = 追加检查点，视图变化、存储不变**（阶段 4）：与 ADR 3、20 同一原则。压缩不删除、不改写任何消息，只追加"摘要 + 切点"，`ContextBuilder` 据此发送"摘要 + 切点之后的消息"。完整历史仍在磁盘上，回放、审计、记忆提取（它读的是原始回合）都不受影响；旧版本读取新会话文件时跳过检查点记录、看到完整历史。切点规则（保留部分不以工具结果开头、不留悬挂调用）放在领域层，由 `Session.add_checkpoint` 强制，任何压缩策略都写不出非法视图。
36. **压缩时机：按估算阈值主动压缩 + 按服务端拒绝被动压缩**（阶段 4）：每次压缩都会让下一次请求换前缀、整段缓存失效一次，还要多付一次总结调用，所以不能太早；等到服务端拒绝再压缩又会浪费一次失败请求。估算用"上次服务端报告的 input + output + 之后追加内容的字符估算"，只有新追加的部分是估的，误差小。阈值默认 75%：给输出（Anthropic 最多 64k）和估算误差留余量。被动路径（`context_overflow`）作为兜底，每步最多一次，第二次仍溢出就以 `CONTEXT_OVERFLOW` 干净结束，而不是让异常冒出回合。
37. **总结调用复用缓存前缀**（阶段 4）：总结请求与即将发出的请求用相同的 system、工具和消息，只在最后一条 user 消息末尾追加指令，所以它读的是已缓存的前缀，成本接近"多走一步"；请求放不下窗口时才退到转写模式（纯文本、工具输出逐级截断、无工具）。"最后一条用户请求原文"和"当前计划"由代码机械追加，不交给模型转述：每次压缩都会把上一份摘要再总结一遍，转述的误差会累积，而这两样恰恰不能有误差。
38. **大输出外置而不是截断**（阶段 4）：截断丢信息，留在上下文又占窗口。外置只留头尾和路径，模型需要时用 `read_file` 分页或 `grep` 查找，信息不丢，上下文只增加几千字符。文件放在工作区的 `.tracecode/outputs/`（agent 能读、写工具不能改、搜索跳过）。分页工具本身不外置，否则读外置文件的结果又被外置。
39. **计划是会话的派生状态**（阶段 4）：`todo_write` 不持有状态，计划 = 会话里最后一次成功调用的输入。这样计划自动随会话恢复、随回放重现，压缩时也能从完整历史取到，不需要第二份存储和同步逻辑。提醒同理，是会话的纯函数；提醒文本在消息入库前追加，入库后就是普通历史，不破坏缓存前缀。
40. **Hook 管道吸收回合观察者**（阶段 4）：`TurnObserverPort` 只是 hook 的一个阶段（`turn_end` + `drain`），合并后只有一种扩展机制。hook 默认"失败即跳过、提示一次"，因为现有 hook（外置、审计、记忆提取）都是增强功能，不能因为磁盘满或日志不可写而中断用户任务；需要"失败即拦截"的安全类 hook 应当直接返回拦截理由，而不是靠抛异常。`before_tool` 在权限判定之后执行、能看到判定结果和来源，所以审计日志能回答"这次 shell 是谁放行的"。
41. **评测用模拟窗口量化压缩**（阶段 4）：真实模型的窗口（128k 以上）在 30～80 步的任务里很少被撑满，"压缩前因溢出失败"无法在真实窗口上复现。评测 runner 的 `--context-window N` 让 loop 在服务端报告的输入超过 N 时按"服务端拒绝"处理（这次调用不计费、不进会话），等价于换了一个窗口为 N 的模型，压缩开 / 关的差异就能在同一模型、同一任务上量出来。
42. **服务化只加外层，内层零改动**（阶段 5）：HTTP、鉴权、锁、限流都在 `ConversationService` 和适配器里，`AgentLoop.run_turn`、领域模型和既有端口都没有为服务化修改。唯一改动的内层代码是一处纯性能优化（ADR 48）。CLI 的单个 loop 换成"每回合组装一个 loop"之后，需要跨回合保留的状态（"总是允许"）改由组装根按会话保存。
43. **所有者隔离放在端口签名里**（阶段 5）：拿会话仓储的唯一入口是 `SessionStorePort.for_owner(principal)`，锁和限流的 key 由 `Principal` 生成，记忆的所有者 id 是 `tenant:user`。代码里写不出"忘了加 where 条件"的查询；其他所有者的 id 与不存在的 id 返回同样的 404，不泄露存在性。服务端只认完整 id，前缀匹配会让"加锁的 key"和"实际加载的会话"不一致。
44. **同一会话的第二个回合直接拒绝，锁丢失就取消回合**（阶段 5）：只追加的历史只允许一个写者。排队会引入超时、公平性和"客户端已经走了"等问题；拒绝只需返回一个 409。Redis 锁的续期与释放都校验 token；锁丢了，就意味着别人可以合法地写，继续跑必然出现两个写者，所以宁可取消（loop 会补齐悬挂的工具调用并保存）。
45. **远程审批挂起回合，而不是结束回合**（阶段 5）：审批期间回合协程在 future 上等待，不占线程；超时、断连、取消都按拒绝处理，拒绝就是普通的工具错误结果。另一种做法是"结束回合、返回待审批状态、之后重新提交"，那需要把回合中途的状态落盘再恢复，还会与"悬挂调用必须补齐"的不变量冲突。代价是 broker 只在进程内，多副本需要粘性路由或转发。
46. **服务端默认不提供 shell，提供时就在容器里执行**（阶段 5）：宿主机 shell 等于让模型以服务进程的权限运行任意命令，规则和审批都只是第一道闸。`shell=docker` 时每次调用一个一次性容器（无网络、只读根、限资源、只挂工作区）；`host` 只用于开发。超时必须 `docker rm -f`，因为只杀 CLI 进程，容器会继续跑。修订（ADR 50）：多用户时仍然如此；本地单用户模式默认在本机执行。
47. **压测先验证测的是谁**（阶段 5d）：第一次测到的"瓶颈"其实是单进程压测客户端（CPU 88%，服务端 21%）；cProfile 给出的头号热点（逐字符估算 token）修掉之后端到端没有变化，因为它对调用次数多的小函数有系统性高估。结论：客户端分多进程并记录自身 CPU；定位热点用采样分析器（py-spy）。
48. **SSE 帧按时间窗合并**（阶段 5d）：采样显示 39% 的事件循环时间花在逐帧写出（每帧都要经过 5 层中间件、h11 和一次 socket 写）。只合并"队列里已有的帧"没有效果，因为这种负载下根本排不起队；加 50 ms 窗口后，峰值吞吐 +19%（211 → 250 回合/s），同负载 CPU 降 20%–28%，代价是每块最多多 50 ms。服务端默认开启，`EventStream` 本身默认不等待。同一轮还把 `estimate_tokens` 换成了 C 实现，结果完全相同。
49. **Web UI 用 Python（NiceGUI），作为独立的客户端进程**（阶段 5）：项目以 Python 为主，不引入 Node 工具链。UI 只经过客户端 SDK 讲线协议，服务端一行不改，也不需要 CORS 或浏览器版 SSE 解析。回合状态放在 web 进程里、不放在页面里，于是"刷新页面就取消回合"不再成立——服务端"断开即取消"的语义对浏览器不友好，这样不必为此改动服务端（真正的断线重连 / 帧重放仍未实现，web 进程重启时进行中的回合会被取消）。
50. **本地单用户模式：工作区是用户的项目，shell 默认开启**（阶段 5，修订 ADR 46）：在自己机器上用 Web UI 时，按用户隔离的空目录让 agent 看不到项目、也执行不了命令，模型只能如实回答"目录是空的"。本地模式下只有一个用户，隔离没有对象，宿主机 shell 的风险就是 CLI 本来的风险（逐条审批）。为避免悄悄取消隔离，它是显式开关，并且 key 对应多个用户时拒绝启动；多用户部署的 shell 默认仍是 `none`。工作区和 shell 状态通过 `/info` 告诉客户端、通过系统提示告诉模型。
51. **子 agent = 用父 agent 的零件新建一个 `AgentLoop`，而不是另一套执行器**（阶段 6）：子 agent 复用同一个 loop、同一套校验 / 权限 / 重试 / 压缩 / hook，差别只在组装：新会话、裁剪的注册表、`narrowed` 策略、切份的预算、包装事件的 sink。loop 本身只多了两件与子 agent 无关的通用能力——`ToolContext` 带上回合用量与并发数、工具结果可以带 `usage` 记到回合上——所以单 agent 的行为和测试都不变。
52. **子 agent 的权限只能收窄，并且在组装时就收窄**（阶段 6）：工具 = 角色过滤 ∩ 父 agent 的工具，策略 = 父策略 + 白名单，"始终允许"是快照、不回流；孙 agent 拿的是子 agent 的工具，所以 explorer 派出的 worker 也写不了文件。对规则组合穷举测试"子不比父宽"。`spawn_agent` 自己标为只读：启动子 agent 不改变任何东西，真正的副作用在子 agent 的每次调用上逐一过策略；需要禁用某类子 agent 时用 `spawn_agent(worker)` 这样的规则。
53. **一个回合一条 trace，子 agent 的 span 并进父 trace**（阶段 6）：子 agent 的事件包成 `SubagentEvent` 冒泡到父 sink，父 `Tracer` 用嵌套 tracer 记录、在子回合结束时整棵并入，根 span 挂在发起它的 `spawn_agent` 的 `tool_call` 下。替代方案（每个子 agent 单独导出一条 trace、靠 `parent_span_id` 跨 trace 关联）在 OTel 里拿不到同一个 trace id，父 span 也还没导出，Jaeger 里看不到树；合并后 JSONL、OTel、`/stats`、回放用的都是同一棵树。`Trace.children()` 改为"只返回本 agent 的 span"，原有统计（步数、按步缓存命中）不被子 agent 污染，成本则按整棵树计。
54. **子 agent 只回报告，进度只发里程碑**（阶段 6）：父 agent 的上下文里只有子 agent 的最终报告（带结果 / 步数 / 用量头部），工具输出和推理留在子会话；控制台、SSE 也不转发子 agent 的流式文本，只发开始 / 工具调用 / 出错 / 结束。这正是委派能省上下文的地方，也避免多个子 agent 的文本在屏幕上交错。
55. **委派是否划算以评测为准，默认只"提供"、不"鼓励"**（阶段 6）：DeepSeek 上 `multi` 任务集的结果是，给了 `spawn_agent` 模型也几乎从不主动使用（auto 模式 42 次尝试只委派 1 次），且被要求委派时（directed）在小任务上普遍更慢、更贵——瓶颈是写任务说明、子 agent 从零读起、主 agent 收尾核对，而单 agent 本来就能在一步里并行发出多个工具调用。所以 `DELEGATION_NOTE` 写明"小任务和紧耦合的修改自己做"，评测里的强制委派只作为实验变体（`--agents directed`）。提示词按评测发现修订过一次（先派再读、只读角色不能跑命令、抽查而不是重做），详见 `docs/reports/multi_agent.md`。
56. **终端界面默认在本机以子进程运行 agent，走 stdio JSON 行，而不是连本机 HTTP 服务**：单用户本地场景里，服务端带来的 API key、端口、会话锁和远程审批都是额外的步骤和故障点（要开两个终端、端口冲突、key 配错）。子进程 + 管道没有这些问题，生命周期也天然绑定（界面退出 → stdin 关闭 → agent drain 后退出）。协议刻意复用 SSE 的事件帧（共享 `adapters/wire.py`），界面只有一套事件处理，远程模式（`--url`）保留。代价：界面与 agent 是两种语言、两个进程，需要定位解释器（`TRACECODE_PYTHON` → `.venv` → `uv run`）。
57. **界面用 pi-tui，而不是 Ink / React**：agent 界面的主要内容是不断增长的对话和流式文本。pi-tui 的组件直接返回行（`render(width) → string[]`），带缓存、差分渲染和同步输出，长对话里只重绘变化的行；备用屏幕下滚动、搜索、拖选复制、按提问跳转、编辑器（历史、补全、大段粘贴折叠）都是现成的。原 Ink 版本为此手写了编辑器、视口、鼠标和 Markdown（约 500 行），现在都删掉了。
