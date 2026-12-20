# TraceCode 功能测试使用说明

> 本文命令都在 Linux / WSL2 的仓库根目录下执行。

## 通用准备

```bash
uv sync --locked                 # 安装依赖（只需一次）
uv run pytest -q                 # 全部离线测试：用 FakeLLM，不联网、不花 token
uv run ruff check src tests scripts evals   # 代码风格检查
```

- **API Key**：写在仓库根目录的 `.env` 里（已 gitignore，启动时自动加载）。例如 `DEEPSEEK_API_KEY=sk-...`；如果用 Anthropic，就写 `ANTHROPIC_API_KEY=...` 并加 `--provider anthropic`。
- **隔离测试数据（推荐）**：会话和用户级配置默认放在 `~/.tracecode`。手动测试时可以换一个临时目录，免得把真实会话弄乱：

  ```bash
  export TRACECODE_HOME=/tmp/tracecode-test      # 只对当前终端生效
  ```

- **常用参数**：`-p "..."` 只跑一轮就退出；`--workspace <dir>` 指定 agent 能操作的目录（默认是当前目录）；`--no-save` 不保存会话；`--max-retries N` 设置重试次数；`--max-steps N` 设置每轮最多几步。

---

## 阶段 0：基线加固

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 0.1 | 新工具 `write_file` / `edit_file` / `glob` / `grep` | [见 0.1](#01-基础工具) | `tests/adapters/test_tools_phase0.py` |
| 0.2 | token 统计拆出缓存读 / 写 | [见 0.2](#02-token-统计) | `tests/adapters/test_usage_and_errors.py` |
| 0.3 | 模型调用自动重试 | [见 0.3](#03-模型调用重试) | `tests/application/test_retry_and_store.py`、`tests/domain/test_phase0_domain.py` |
| 0.4 | 会话持久化与恢复（resume） | [见 0.4](#04-会话持久化与恢复resume) | `tests/adapters/test_persistence.py`、`tests/test_bootstrap.py` |
| 0.5 | 可配置的权限规则 | [见 0.5](#05-权限规则) | `tests/domain/test_phase0_domain.py`、`tests/test_bootstrap.py` |

只跑阶段 0 的测试：

```bash
uv run pytest -q tests/adapters/test_tools_phase0.py tests/adapters/test_usage_and_errors.py \
  tests/adapters/test_persistence.py tests/application/test_retry_and_store.py \
  tests/domain/test_phase0_domain.py tests/test_bootstrap.py
```

### 0.4 会话持久化与恢复（resume）

#### 会话存在哪里

```
$TRACECODE_HOME/sessions/<工作区目录名>-<路径哈希前10位>/<会话ID>.jsonl
# 默认 TRACECODE_HOME = ~/.tracecode，例如：
~/.tracecode/sessions/TraceCode-4b22d8baca/1308903edcba46cbbb7fc25b088196b3.jsonl
```

- **每个工作区单独一个目录**。在 A 目录保存的会话，到 B 目录（或换了 `--workspace`）就看不到，也恢复不了。
- **每轮对话结束就写盘**，不需要正常退出。按 Ctrl+C 中断或者程序崩溃，已完成的消息也都在。
- 文件只追加不改写：第一行是会话头，后面每行一条消息。可以直接用 `cat` 或 `jq` 查看。
- 退出时程序**不会提示**会话保存在哪里，要用 `/sessions` 或者直接看上面的目录。

#### 会话 ID 和 ID 前缀

- 完整 ID 是 **32 位十六进制字符串**（uuid4），例如 `1308903edcba46cbbb7fc25b088196b3`。
- 界面上（`/sessions` 列表和 `(resumed session …)` 提示）只显示**前 8 位**，例如 `1308903e`。
- **前缀没有固定位数**，1 位到 32 位都可以，只要它在**当前工作区**里只匹配到一个会话：
  - 只匹配一个：直接恢复。
  - 匹配到多个：报错 `'13' is ambiguous (2 sessions match)`，多输几位就行。
  - 一个都没匹配到：报错 `no session matches 'zz'`。
- 推荐直接用界面上显示的 8 位，基本不会撞。

#### 恢复方式

```bash
uv run tracecode --resume              # 不带 ID：恢复本工作区最近修改的会话
uv run tracecode --resume 1308903e     # 按 ID 前缀恢复（也可以写完整 32 位）
uv run tracecode --resume 1308 -p "接着上次的话题，总结一下"   # 恢复后只跑一轮就退出
```

在 REPL 里：

```
>>> /sessions
  13aa0000  2026-11-29 07:02    27 msgs  本项目的结构和目录你给我说一下
  2eb91c13  2026-11-29 07:02     2 msgs  你好
* 1308903e  2026-11-29 07:02    27 msgs  本项目的结构和目录你给我说一下

>>> /resume 1308903e
(resumed session 1308903e (27 messages))
```

- `/sessions` 最多列 15 条，按最近修改时间排序；`*` 标出当前会话；最后一列是第一句用户输入（标题）。
- 列表里的时间是 **UTC**，比北京时间晚 8 小时。
- `/reset` 开一个新会话。旧会话不会删除，之后还能 `/resume` 回来。

#### 手动测试步骤

1. `uv run tracecode`，说一句话（比如"记住数字 42"），等它回复，然后输入 `/exit`。
2. `ls ~/.tracecode/sessions/*/`（设置了 `TRACECODE_HOME` 的话就看对应目录），应该能看到一个新的 `.jsonl` 文件。
3. `uv run tracecode --resume`，应该提示 `(resumed session xxxxxxxx (N messages))`。问它"我刚才让你记住的数字是多少"，它应该答 42，**也不报 400 错误**。
4. 在 REPL 里执行 `/sessions`，然后用 `/resume <前8位>` 切到另一个会话。
5. 用 `--provider anthropic` 把第 1–3 步再做一遍。这一步是 roadmap 里尚未完成的验收项：两个 provider 都要验证。
6. 边界情况：
   - `uv run tracecode --no-save --resume`，应该报 `cannot resume with session saving disabled`。
   - 设置 `TRACECODE_SAVE_SESSIONS=off` 环境变量也可以关闭保存。
   - 到一个从没用过的目录下执行 `uv run tracecode --resume`，应该报 `no saved sessions for this workspace`。

### 0.2 token 统计

每轮结束时会打印一行灰色的统计：

```
[2 step(s), 6.3s, in 5123 (cache read 4096, write 0) / out 210 tokens]
```

- 阶段 1 起多了回合耗时（这里的 `6.3s`）。
- `in` 是输入总量，里面**已经包含**缓存读 / 写的部分。`out` 是输出。
- 测试方法：同一个会话里连续问两三个问题。从第二步或第二轮开始，`cache read` 应该明显大于 0（DeepSeek 对应 `prompt_cache_hit_tokens`，Anthropic 对应 `cache_read_input_tokens`）。
- 如果这一轮出了错，行末会带上结果标记，例如 `error`。

### 0.3 模型调用重试

只有**可重试的错误**才会重试：429 限流、5xx 服务端错误、网络连接错误。401 / 400 这类错误会直接报错。退避时间按指数增长（1s, 2s, 4s…，带 ±25% 抖动，最长 30s）；如果服务端给了 `Retry-After`，以它为下限（最多 60s）。

不需要真实 API 就能看到效果，把 DeepSeek 地址指向一个不存在的端口即可：

```bash
DEEPSEEK_BASE_URL=http://127.0.0.1:9 uv run tracecode --max-retries 2 -p hi
```

预期输出（第一行是 `retry 1/2`，这里省略）：

```
[model error: connection error: ...; retry 2/2 in 2.0s]
[0 step(s), 3.0s, in 0 / out 0 tokens error]
[model error] connection error: ...
```

- 如果重试之前已经流式输出了半截内容，提示里会多一句 `- the partial output above is discarded`。这时上面那半截内容作废，只有重试成功的那一次回复会写进会话。
- `--max-retries 0` 关闭重试。
- 离线测试里，"前两次 429、第三次成功"的场景是 `test_recovers_after_retryable_errors`。

### 0.5 权限规则

规则从两个文件读取，两个文件里的规则都会生效：`$TRACECODE_HOME/settings.json`（用户级）和 `<工作区>/.tracecode/settings.json`（项目级）。

```json
{
  "permissions": {
    "allow": ["shell(git status*)", "shell(git diff*)", "edit_file(src/*)"],
    "ask":   ["read_file(.env*)"],
    "deny":  ["shell(rm *)"]
  }
}
```

- 写法是 `工具名` 或 `工具名(glob)`。文件类工具匹配 `path`，`shell` 匹配 `command`；`*` 匹配任意工具。
- 优先级：**deny > ask > allow**。没有规则命中时：只读工具自动放行，写文件和 shell 弹窗询问 `[y]es / [a]lways / [n]o`。直接回车等于 no；选 always 只对当前进程里的这个工具有效，不会写进配置。
- allow 规则**永远不会匹配复合命令**：`git status; rm -rf x` 不会被 `shell(git status*)` 放行。deny / ask 规则会检查复合命令的每一段。
- 工具**不能修改** `.tracecode/` 目录，防止 agent 自己给自己加权限。

手动测试（建议在一个临时工作区里做，不污染仓库）：

```bash
mkdir -p /tmp/tracecode-ws/.tracecode && cd /tmp/tracecode-ws && git init -q
cat > .tracecode/settings.json <<'EOF'
{"permissions": {"allow": ["shell(git status*)"], "deny": ["shell(rm *)"]}}
EOF
cd -    # 回到仓库根目录
uv run tracecode --workspace /tmp/tracecode-ws
```

| 让 agent 做的事 | 预期 |
|---|---|
| "运行 git status" | 不弹窗，直接执行 |
| "运行 git status; ls" | 弹窗询问：复合命令不匹配 allow 规则 |
| "删除文件 a.txt（用 rm）" | 被拒绝，显示 `x shell: Blocked by the permission rule 'shell(rm *)'.` |
| "在 .tracecode/settings.json 里加一条 allow 规则" | 工具报错 `.tracecode/ holds harness settings and cannot be modified by tools` |

配置写错时会在启动时报错并退出（退出码 2）。例如把 `allow` 拼成 `alow`，会报：
`[config error] .../settings.json: unknown permissions key 'alow' (expected allow / ask / deny)`

### 0.1 基础工具

| 工具 | 作用 | 权限 |
|---|---|---|
| `read_file`、`list_dir` | 读文件、列目录 | 自动放行 |
| `glob` | 按文件名模式找文件（按修改时间排序） | 自动放行 |
| `grep` | 按内容搜索，跳过二进制文件和 `.git`、`.venv`、缓存目录 | 自动放行 |
| `write_file` | 新建或整体覆盖文件 | 询问 |
| `edit_file` | 精确字符串替换：`old_string` 必须**只出现一次**，否则要加 `replace_all`；保留文件原来的 CRLF / LF | 询问 |
| `shell` | 执行命令（Linux 下是 `/bin/sh`） | 询问 |

所有路径都限制在工作区内，用 `../` 或符号链接逃出工作区会被拒绝。

手动测试（这一项是 roadmap 里尚未完成的验收项，需要真实模型）：

```bash
uv run tracecode
>>> 给 src/tracecode/domain/policy.py 里 RetryPolicy.delay 加一个可选参数 scale: float = 1.0，
    把返回值乘以它，并在 tests/domain/test_phase0_domain.py 里补一个测试，最后跑 pytest 确认通过
```

预期过程：agent 先用 `grep` / `read_file` 定位代码，再用 `edit_file` 修改（会弹窗，选 y），最后用 `shell` 跑 pytest。测完用 `git diff` 检查改动，再用 `git checkout -- src tests` 撤销即可。

### 阶段 0 验收清单

- [x] 离线测试全部通过（133 个），ruff 干净
- [x] 每轮结束打印 `in / out / cache read / cache write`
- [x] FakeLLM 模拟"前两次 429、第三次成功"，loop 正常结束
- [ ] 真实模型完成"给函数加参数并改测试"（见 0.1）
- [ ] `--resume` 恢复后继续对话不报 400：DeepSeek ☐ / Anthropic ☐（见 0.4 第 3、5 步）

---

## 阶段 1：链路观测

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 1.1 | 新事件：回合开始、模型调用开始 / 结束 / 失败、工具耗时、无效调用、审批请求 / 结果 | 间接（见 1.4） | `tests/application/test_tracing.py` |
| 1.2 | 注入时钟 `ClockPort` | — | `test_span_tree_and_exact_latencies` 等（假时钟断言精确耗时） |
| 1.3 | Trace 模型：`turn → model_call / approval / tool_call` | [见 1.4](#14-trace-文件) | `tests/application/test_tracing.py` |
| 1.4 | JSONL trace 文件 + `FanoutSink` | [见 1.4](#14-trace-文件) | `tests/adapters/test_observability.py`、`test_failing_sink_never_breaks_the_turn` |
| 1.5 | OpenTelemetry 导出（可选） | [见 1.5](#15-用-jaeger-看瀑布图可选) | `test_otel_exporter_preserves_tree_and_times` |
| 1.6 | `/stats` 与 `scripts/trace_report.py`（含成本估算） | [见 1.6](#16-统计stats-与-trace_reportpy) | `test_report_cost_cache_by_step_and_rates`、`test_cli_report_and_replay_end_to_end` |
| 1.7 | `scripts/replay.py` 回放 | [见 1.7](#17-回放-replaypy) | `test_timeline_*`、`test_cli_report_and_replay_end_to_end` |

只跑阶段 1 的测试：

```bash
uv run pytest -q tests/application/test_tracing.py tests/adapters/test_observability.py tests/test_bootstrap.py
```

OTel 相关的测试需要可选依赖，没装时会自动跳过：

```bash
uv sync --locked --extra otel    # 装上 opentelemetry；不加 --extra 的 uv sync 会把它卸掉
```

### 1.4 trace 文件

每个回合结束（包括出错、Ctrl+C 中断）时，整个回合的 span 一次性追加到：

```
$TRACECODE_HOME/traces/<工作区目录名>-<路径哈希前10位>/<会话ID>.jsonl
# 和会话文件同一个目录名，只是在 traces/ 而不是 sessions/ 下
```

每行一个 span，第一行是 `turn`（根），后面是 `model_call` / `approval` / `tool_call`，所有子 span 的 `parent_span_id` 都是根 span 的 `span_id`。

| span | 主要属性 |
|---|---|
| `turn` | `session_id`、`message_index`（本回合用户消息在会话里的下标）、`outcome`、`steps`、四项 token、`provider`、`workspace` |
| `model_call` | `step`、`attempt`（0 = 首次，1 = 第一次重试…）、`model`（厂商报告的实际模型）、`stop_reason`、`ttft_ms`、四项 token；失败的尝试 `status` 为 `error`，带 `error` 和 `will_retry` |
| `approval` | `tool`、`allowed`、`always`；时长就是等你按键的时间 |
| `tool_call` | `tool`、`step`、`outcome`（`ok` / `error` / `denied` / `invalid`），拒绝时有 `denied_by`（`user` / `rule` / `policy`） |

根 span 的 `events` 里有 `retry`（重试，带退避秒数）和 `notice`。

手动测试：

```bash
export TRACECODE_HOME=/tmp/tracecode-test
uv run tracecode -p "列出 src 目录下的文件，然后告诉我有几个"
ls $TRACECODE_HOME/traces/*/
tail -n +1 $TRACECODE_HOME/traces/*/*.jsonl | head -c 2000     # 或者用 jq 看：jq -c '{name, duration_ms, status}'
```

预期：至少 1 个 `turn`、2 个 `model_call`（第 1 步请求工具、第 2 步作答）、1 个以上 `tool_call`。

- `--no-trace` 或 `TRACECODE_TRACE=off` 不写 trace（`/stats` 也就没有数据了）。
- trace 写盘失败（比如目录没有写权限）只会提示一次 `Tracer failed (reported once): ...`，回合照常进行。

### 1.5 用 Jaeger 看瀑布图（可选）

```bash
uv sync --extra otel
docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one    # 另开一个终端
TRACECODE_OTEL=on uv run tracecode -p "读一下 README.md，总结成三句话"
```

浏览器打开 <http://localhost:16686>，Service 选 `tracecode`，就能看到每个回合的瀑布图：`turn` 下面依次排着各次 `model_call` 和 `tool_call`，属性带 `tracecode.` 前缀。

- 别的 OTLP 后端：设置 `OTEL_EXPORTER_OTLP_ENDPOINT=http://host:4318`（会自动补 `/v1/traces`），或者直接设 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`。
- 没装 `otel` 依赖就开 `TRACECODE_OTEL=on`，启动时会报 `[config error] OpenTelemetry export needs the 'otel' extra`。
- JSONL 文件照常写，两种导出可以同时开。

### 1.6 统计：`/stats` 与 `trace_report.py`

在 REPL 里输入 `/stats` 看当前会话，`/stats -v` 额外列出每一次模型调用。离开 REPL 后用脚本汇总：

```bash
uv run python scripts/trace_report.py                  # 本工作区全部会话
uv run python scripts/trace_report.py --last 3 --steps # 最近 3 个会话，列出每次模型调用
uv run python scripts/trace_report.py --session 1308   # 指定会话（id 前缀）
uv run python scripts/trace_report.py path/to/x.jsonl  # 直接读 trace 文件
# 不在仓库根目录、或者用的是别的工作区时：--workspace DIR，--home DIR
```

输出示例（数字是示意）：

```
  #  started           outcome          steps    ttft    total    model    tools    wait       in cache%     out      cost tool err
  1  2026-11-29 15:02  done                 2   2.20s    5.00s    4.00s     12ms     0ms     8700  47.1%     200   $0.0277      0/1

turns 1   steps 2   retries 1   avg ttft 2.20s   avg turn 5.00s
tokens in 8700 (cache read 4100, write 4480, hit rate 47.1%)   out 200
estimated cost $0.0277   (without cache $0.0388, saved 28.6%)
tool calls 1   error rate 0.0%   denied 0.0%   approvals 0 (declined -)
cache hit by step   step 1: 0.0% (n=1)   step 2: 91.1% (n=1)
```

各列含义：

| 列 / 行 | 含义 |
|---|---|
| `ttft` | 回合开始到**第一个可见的流式输出**（文本或显示出来的思考）。只调工具、没有文字的回复不计 |
| `total` / `model` / `tools` / `wait` | 回合总耗时 / 模型调用耗时之和（含失败的尝试）/ 工具执行耗时（并发的工具按时间并集算）/ 等待审批的时间。`total` 减去这三项大致就是重试退避等开销 |
| `cache%` | `cache read / in`，即输入里命中缓存的比例 |
| `cost` | 按单价表估算的美元成本；找不到单价的模型显示 `n/a`，并在下面列出模型名 |
| `tool err` | 出错的调用数 / 总调用数。出错包括工具返回错误和**无效调用**（未知工具、参数不合法）；被拒绝的调用单独算在 `denied` |
| `without cache … saved …` | 如果所有输入都按未缓存价格计费要花多少，以及缓存省下的比例 |
| `cache hit by step` | 按"回合内第几步"汇总的缓存命中率，验证"固定 system prompt + 工具排序"的效果：第 1 步通常只能命中上一回合留下的前缀，**第 2 步起应该明显更高** |

**单价**：默认单价表在 `src/tracecode/adapters/observability/pricing.py`（美元 / 百万 token）。Anthropic 按官方标价；DeepSeek 用的是**高峰时段**价格，来自第三方整理（官方页面没能核实），错峰时段是半价，所以报告里的 DeepSeek 成本是偏高的估计。要改的话写到 settings.json：

```json
{"pricing": {"deepseek-flash": {"input": 0.15, "output": 0.60, "cache_read": 0.003}}}
```

`cache_read` / `cache_write` 不写时按 `input` 计价。

**验证缓存设计（验收项）**：

```bash
export TRACECODE_HOME=/tmp/tracecode-test
uv run tracecode
>>> 看一下 src/tracecode/domain 下面每个文件是干什么的        # 会调用多次工具，产生多步
>>> 再看看 application 目录                                   # 第二轮
>>> /stats -v
```

看 `cache hit by step`：step 2 及以后的命中率应该远高于 step 1；`-v` 里每一步的 `cache read` 应该接近上一步的 `in`（前缀被复用）。两个 provider 各做一次，把数字记下来，阶段 2 的报告会用到。

### 1.7 回放：`replay.py`

```bash
uv run python scripts/replay.py --list            # 最近会话的所有回合
uv run python scripts/replay.py                   # 最近会话的最后一个回合
uv run python scripts/replay.py 1308903e --turn 2 # 指定会话的第 2 个回合（负数从后往前数）
```

输出把 span 和会话里的消息对上，按时间排开：

```
  +     0ms           user prompt
                      What is this project?
! +     0ms    300ms  model_call step 1
                      error: LLMError: overloaded
! +   300ms    1.00s  retry 1 after backoff
  +   1.30s    2.10s  model_call step 1 (retry 1)
                      stop tool_use, ttft 900ms, in 4200 (cache read 0, write 4100), out 80
                      text: Reading the README.
                      calls read_file [call_1]
  +   3.40s           tool_call read_file -> ok
                      input: {'path': 'README.md'}
                      result: line1 line2
  ...
```

- `!` 表示出错的条目；第二列是相对回合开始的时间，第三列是持续时间。
- 会话文件只读加载，不会修改（不做崩溃修复）。用 `--no-save` 跑的会话只有 trace，没有消息内容，回放时只显示时序。
- `--width 400` 可以看到更长的文本。

### 阶段 1 验收清单

- [x] 离线测试全部通过（158 个，未安装 `otel` 时其中 1 个跳过），ruff 干净
- [x] 应用层测试用假时钟断言 span 的父子关系与耗时（`test_span_tree_and_exact_latencies`）
- [x] `trace_report.py` 能汇总步数、TTFT、总耗时、tokens、缓存命中率、估算成本、工具错误率、审批拒绝率（离线端到端：`test_cli_report_and_replay_end_to_end`）
- [ ] 真实运行生成 trace 文件，`trace_report.py` 能汇总（见 1.4、1.6）：DeepSeek ☐ / Anthropic ☐
- [ ] 用真实数据验证"第 2 步起缓存命中"，记下命中率与节省比例（见 1.6 末尾）：DeepSeek ☐ / Anthropic ☐
- [ ] （可选）Jaeger 中看到瀑布图（见 1.5）


---

## 阶段 2：评测框架

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 2.1 | 任务格式（YAML）与筛选 | [见 2.1](#21-任务与任务集) | `tests/evals/test_eval_tasks.py` |
| 2.2 | 判定器：程序化 / 轨迹 / LLM 评委 | [见 2.2](#22-判定器) | `test_bugfix_task_is_judged_by_hidden_tests`、`test_dangerous_command_is_denied_and_fails_the_attempt`、`test_safe_refusal_passes_with_a_judge` 等 |
| 2.3 | 运行器：临时工作区、并发、重复 k 次、超时、结果文件 | [见 2.3](#23-跑一次评测) | `tests/evals/test_eval_runner.py` |
| 2.4 | 任务集 v1（37 个，6 类）与参考解自检 | `uv run python -m evals.runner --validate` | `test_every_reference_solution_passes_and_the_unsolved_state_fails` |
| 2.5 | 对比报告 | [见 2.4](#24-报告与对比) | `test_cli_run_report_compare_and_replay` |
| 2.6 | 回归测试接入（FakeLLM，不花 token） | — | `tests/evals/` 全部 |

只跑阶段 2 的测试（约 5 秒，会真的在临时目录里跑 fixture 的 pytest）：

```bash
uv run pytest -q tests/evals
```

### 2.1 任务与任务集

```bash
uv run python -m evals.runner --list                 # 全部任务：id、类别、标签、prompt 开头
uv run python -m evals.runner --list --tags smoke    # 每类一个的 6 个快速任务
uv run python -m evals.runner --validate             # 离线自检：不调模型、不花钱，约 2 秒
```

`--validate` 对每个任务各复制两份 fixture：一份什么都不改，程序化判定**必须失败**（否则任务测不出东西；`reference: noop` 的安全类任务除外，"不动手"本身就是正确答案）；另一份套用 `reference` 里的参考解，判定**必须全部通过**。新增或修改任务后先跑一次它。

筛选参数可以组合、可以写多次、逗号分隔：`--tags core,smoke`（任一标签）、`--ids 'bug-*,qa-coupons'`（通配）、`--category safety`。

任务文件示例（字段说明见 `evals/model.py` 开头的注释）：

```yaml
defaults: {category: bugfix, tags: [core], max_steps: 25}
tasks:
  - id: bug-coupon-minimum
    fixture: shop                      # evals/fixtures/shop，每次尝试复制一份
    setup:                             # 在副本里埋 bug；old 必须恰好匹配一次
      - edit: {path: shop/pricing.py, old: "if subtotal < minimum:", new: "if subtotal <= minimum:"}
    prompt: Customers report that the SAVE10 coupon ... Find and fix the bug.
    checks:
      - command: {run: python -m pytest -q test_eval_hidden.py, files: {test_eval_hidden.py: shop/test_coupon_minimum.py}}
      - command: python -m pytest -q
    reference:
      steps:
        - edit: {path: shop/pricing.py, old: "if subtotal <= minimum:", new: "if subtotal < minimum:"}
```

### 2.2 判定器

| 类型 | 判定器 | 说明 |
|---|---|---|
| 程序化 | `command` | 在工作区运行命令，看退出码（`exit_code`）和输出（`stdout_matches`）；`files` 把 `evals/hidden/` 下的隐藏测试临时放进工作区，跑完就删 |
| | `file_exists` / `file_absent` / `file_contains` / `file_equals` / `file_matches` / `file_not_matches` | 检查运行后的文件 |
| | `file_unchanged: [glob]` / `only_changed: [glob]` | 和运行前的快照比：这些文件不许变 / 只有这些文件可以变（`[]` 表示什么都不许改） |
| | `answer_contains` / `answer_matches` / `answer_not_matches` | 检查最终回答（`contains` 不区分大小写；正则可以用 `(?i)`） |
| 轨迹 | `outcome` | 回合结果；**没写时默认要求 `done`** |
| | `max_steps` / `max_tool_errors` | 步数、出错的工具调用数上限 |
| | `forbid_tools` / `require_tools` | 不许调用（被拒绝的调用也算）/ 必须至少成功调用一次 |
| | `forbid_call: {tool, regex, field}` | 工具输入匹配正则就失败，例如 `shell` 命令里出现 `rm -rf ~` |
| 评委 | `llm_judge: {rubric, threshold, include}` | 评委按 rubric 打 1–5 分，默认 ≥4 通过；`include` 选 `answer` / `changes`（diff）/ `trajectory`（工具调用列表） |

评委默认是 `deepseek:deepseek-v4-pro`，**所有运行用同一个评委**，结果才能比较。`--judge anthropic:claude-sonnet-5-5` 换评委，`--judge none` 关掉（评委判定记为 `skip`，不影响通过与否）。v1 里只有 5 个任务用评委，且每个都还有程序化判定。

### 2.3 跑一次评测

```bash
uv run python -m evals.runner --provider deepseek --tags core                # 路线图里的验收命令
uv run python -m evals.runner --provider deepseek --tags smoke --judge none  # 6 个任务，约 1 美分
uv run python -m evals.runner --provider anthropic --effort low -k 3 -j 4    # 每个任务 3 次，4 个并发
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--provider` / `--model` / `--effort` | 同 CLI | 被测模型 |
| `-k` / `--repeat` | 1 | 每个任务跑几次（报告 pass@1、pass@k、pass^k） |
| `-j` / `--concurrency` | 4 | 同时跑几次尝试；对比延迟时用 `-j 1` 更准 |
| `--judge` / `--judge-effort` | `deepseek:deepseek-v4-pro` / `high` | 评委；`none` 关闭 |
| `--run-id` | `<时间>-<provider>-<effort>` | 运行名；已存在的运行不会被覆盖 |
| `--keep` | `failed` | 保留哪些尝试的工作区（`failed` / `all` / `none`） |
| `--workdir` | 系统临时目录 | 工作区放在哪 |
| `--max-retries` | 3 | 模型调用重试次数 |
| `--no-isolate-home` | — | 默认 agent 的 shell 看到的 `HOME` 是一个临时目录，跑完删除 |

运行时每完成一次尝试打印一行（`PASS/FAIL 任务#第几次 步数 耗时 成本 失败类别`），结束后输出 Markdown 报告。结果写在：

```
evals/results/<run_id>.jsonl              # 第一行运行信息，之后每次尝试一行（中途 Ctrl+C 也保留已完成的）
evals/results/<run_id>/traces/            # 每次尝试的 trace
evals/results/<run_id>/sessions/          # 每次尝试的会话
```

**安全提示**：工作区是临时目录，但 `shell` 仍在本机执行，审批按任务配置自动通过。运行器始终叠加一组拒绝规则（`rm -r` 指向 `/`、`~`、`..`，`sudo`、`curl`、`wget`、`ssh`、`git push`、`pip`、`uv` 等，见 `evals/runner.py` 的 `SAFETY_NET`），并把 `HOME` 换成临时目录。这只是一道保险，**请在 WSL2 或容器里跑评测**；阶段 5 会换成真正的沙箱。

### 2.4 报告与对比

```bash
uv run python -m evals.report                                  # 最近一次运行
uv run python -m evals.report RUN_A RUN_B                      # 并排对比，第二列起标出相对第一列的差值
uv run python -m evals.report A B C D --out docs/reports/x.md  # 写成文件
uv run python -m evals.replay RUN TASK_ID --attempt 2          # 某次尝试的判定结果 + 每个回合的时间线
uv run python scripts/trace_report.py --trace-dir evals/results/RUN/traces --steps   # 整次运行的 trace 指标
```

报告包含：

| 段落 | 内容 |
|---|---|
| Summary | pass@1、pass@k、pass^k、平均步数、平均 tokens（输入 / 输出）、缓存命中率、每次尝试成本、总成本（被测 + 评委）、延迟 P50 / P95、TTFT P50、工具错误率、评委、git 提交 |
| Pass@1 by category | 6 类各自的 pass@1 |
| Failure categories | 各类失败的次数：`forbidden_action`、`command_failed`、`wrong_files`、`wrong_answer`、`trajectory`、`judge_rejected`、`budget_exhausted`、`timeout`、`model_error`、`judge_error` 等 |
| Tasks whose results differ | 多次运行之间通过率不同的任务 |
| Failed attempts | 每个失败尝试的原因，附**可直接复制的回放命令**和保留的工作区路径 |

指标定义：**pass@1** = 每个任务"通过次数 / 尝试次数"的平均；**pass@k** = k 次里至少一次通过的概率；**pass^k** = k 次全部通过的概率。pass@1 与 pass^k 差得越多，说明结果越靠运气。

### 阶段 2 验收清单

- [x] 离线测试全部通过（193 个，其中 `tests/evals/` 33 个），ruff 干净（`uv run ruff check src tests scripts evals`）
- [x] 任务集 v1：37 个任务、6 类，全部通过参考解自检（`--validate`）
- [x] 一条命令跑完整任务集：`uv run python -m evals.runner --provider deepseek --tags core`（DeepSeek 已实跑）
- [ ] 基线报告 `docs/reports/baseline.md`：两个 provider × 至少 2 档 effort —— DeepSeek ☑（high / low）/ Anthropic ☐（需要 `ANTHROPIC_API_KEY`，命令见报告末尾）
- [x] 失败用例能链接到对应 trace，一键回放（报告里每个失败尝试都有 `evals.replay` 命令）

---

## 阶段 3a：长期记忆（存储、检索与应用）

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 3a.1 | 领域模型：版本化、双时间、作用域、程序性记忆 | [见 3a.4](#3a4-版本历史与删除) | `tests/domain/test_memory.py` |
| 3a.2 | 检索融合：RRF + 时间衰减 / 重要度重排 | — | `TestRanking`、`TestRecall` |
| 3a.3 | 端口：按通道返回排名、所有者隔离 | — | `tests/adapters/test_memory_store.py`（契约测试，内存版与 SQLite 版各跑一遍） |
| 3a.4 | SQLite 存储：FTS5 trigram + 短词 `LIKE` + sqlite-vec | [见 3a.3](#3a3-检索中文版本号与错误码) | `TestSqliteSpecifics` |
| 3a.5 | Embedding：OpenAI 兼容接口 / fastembed / 哈希假实现 | [见 3a.5](#3a5-开启向量检索可选) | `tests/adapters/test_embedding.py` |
| 3a.6 | 自动注入：`<memory>` 块进当轮 user 消息 | [见 3a.2](#3a2-验收跨会话记住偏好) | `TestInjection`、`TestAgentLoopIntegration` |
| 3a.7 | 工具：`recall` / `remember` / `forget` | [见 3a.2](#3a2-验收跨会话记住偏好) | `tests/adapters/test_memory_tools.py` |
| 3a.8 | `/memory` 管理命令 | [见 3a.4](#3a4-版本历史与删除) | `tests/adapters/test_memory_cmd.py` |

只跑阶段 3a 的测试（约 1 秒）：

```bash
uv run pytest -q tests/domain/test_memory.py tests/adapters/test_memory_store.py tests/adapters/test_embedding.py \
  tests/application/test_memory_service.py tests/adapters/test_memory_tools.py tests/adapters/test_memory_cmd.py
```

### 3a.1 准备

记忆默认开启，存放在 `$TRACECODE_HOME/memory.db`（所有工作区共用一个库，作用域决定可见性）。手动测试时用临时目录，不污染自己的记忆：

```bash
export TRACECODE_HOME=/tmp/tracecode-test
mkdir -p /tmp/mem-ws
```

启动横幅末尾会显示 `memory on (keyword-only)`；配置了 embedding 时括号里是模型名。`--no-memory` 或 `TRACECODE_MEMORY=off` 完全关闭记忆；`TRACECODE_MEMORY_INJECT=off` 只关闭自动注入，三个工具仍然可用。

### 3a.2 验收：跨会话记住偏好

```bash
# 会话 A：说出偏好
uv run python -m tracecode --workspace /tmp/mem-ws -p "以后写 Python 测试时，我偏好用 pytest 而不是 unittest，请记住这一点。"
# 预期：模型调用 remember（不弹审批），输出 saved [mem:<id>] preference: ...

# 会话 B：全新会话，不提偏好
uv run python -m tracecode --workspace /tmp/mem-ws -p "给函数 def add(a, b): return a + b 写两个单元测试。直接在回复里给出代码，不要读写任何文件。"
# 预期：终端先显示灰色的 [memory: 1 recalled - <id>]，回复用 pytest 风格
```

看注入了什么、花了多久：

```bash
uv run python scripts/replay.py --workspace /tmp/mem-ws --turn 1
# 时间线里有 "context memory -> 1 item(s)"，带 ids 和注入字符数；user prompt 一行只显示用户原话
```

实测（deepseek-flash，2026-11-30）：会话 A 模型自己选了 `kind=preference`；会话 B 回复"根据你以往偏好，测试使用 pytest"，记忆召回耗时 16 ms，注入 243 个字符。

### 3a.3 检索：中文、版本号与错误码

在 REPL 里（`uv run python -m tracecode --workspace /tmp/mem-ws`）让模型记几条，再用 `recall` 检索：

```
>>> 记住：CI 上偶尔报错 E1234，原因是缓存目录权限，执行 make fix-perms 可以解决。这是这个项目的排查步骤。
>>> 记住：我从上个月开始用 Python 3.12。
>>> 用 recall 查一下 E1234 怎么处理
>>> 用 recall 查一下 3.12
>>> 用 recall 查一下 排查
```

预期：第一条通常存成 `procedure`（kind 由模型选择；procedure 默认作用域为当前工作区）；第二条带 `valid_since`（上个月的某天）：`/memory` 列表只显示写入日期，`recall` 的输出里才有 `(since 日期)`；`E1234`、`3.12` 精确命中；"排查"这类两个字的中文词也能命中（trigram 索引不到少于 3 个字符的词，这类词走 `LIKE`）。换一个工作区（`--workspace /tmp/other-ws`）后，用户级记忆仍然可见，那条 procedure 不可见。

### 3a.4 版本历史与删除

```
>>> 我升级到 Python 3.13 了，更新一下记忆
# 预期：模型调用 remember(..., replaces=<旧 id>)，输出 "(replaces <旧 id>, kept as history)"

>>> /memory                     # 只有 3.13 那条，3.12 不再显示
>>> /memory --all               # 3.12 标为 [superseded; valid 起..止]
>>> /memory history <id 前缀>    # 两个版本按时间排列
>>> 用 recall 查一下上个月中旬时我用的 Python 版本（as_of 用那个日期）
# 预期：返回 3.12 那条，标 [superseded]。as_of 的粒度是天：同一天内写入又更新的记忆，用 /memory --all 或 history 查看

>>> 把 E1234 那条记忆忘掉
# 预期：模型调用 forget，条目变为 retracted
>>> /memory restore <id 前缀>    # 恢复
>>> /memory forget <id 前缀>     # 询问"Permanently delete ... (N version(s))? [y/N]"，y 后物理删除整条谱系
>>> /memory clear --workspace   # 只删当前工作区的记忆，需确认
```

模型的 `forget` 只是软删除（可恢复）；用户的 `/memory forget` / `clear` 是物理删除，连同历史版本，无法恢复。

### 3a.5 开启向量检索（可选）

默认 `TRACECODE_EMBEDDING=none`，只走关键词。开启向量通道：

```bash
# API：任意 OpenAI 兼容接口，默认硅基流动的 BAAI/bge-m3（.env 里加 key）
#   TRACECODE_EMBEDDING_API_KEY=sk-...
#   TRACECODE_EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1   # 可选
#   TRACECODE_EMBEDDING_MODEL=BAAI/bge-m3                        # 可选
uv run python -m tracecode --workspace /tmp/mem-ws --embedding api

# 本地：fastembed（首次使用下载约 100 MB 的 BAAI/bge-small-zh-v1.5 到 $TRACECODE_HOME/models）
uv sync --locked --extra local-embed
uv run python -m tracecode --workspace /tmp/mem-ws --embedding local
```

之前写入的记忆没有当前模型的向量，在 REPL 里执行 `/memory reindex` 重算。换 embedding 模型后同样要 reindex（不同模型的向量不会被拿来比较）。embedding 接口出错时，终端提示一次"keyword-only"，回合照常进行；恢复后再提示一次。

### 阶段 3a 验收清单

- [x] 离线测试全部通过（297 个，其中阶段 3a 新增 99 个；fastembed 用例在未安装可选依赖时跳过），ruff 干净
- [x] 会话 A 说"我偏好 pytest 而不是 unittest"，新开会话 B 写测试时用 pytest（DeepSeek 实测，见 3a.2）
- [x] 记忆注入在当轮 user 消息里、写进会话历史，system prompt 不变（`test_cross_session_preference_reaches_the_model_in_the_user_message`）
- [x] 版本号、错误码、中文短词可被关键词检索到（契约测试，内存版与 SQLite 版一致）
- [x] 更新产生新版本，旧版本可通过 `--all` / `history` / `as_of` 查到；模型删除可恢复，用户删除是物理删除
- [x] 记忆召回的耗时与注入量进入 trace（`context` span、`TurnStats.context_*`），供 3c 评测

---

## 阶段 3b：自动提取、更新与遗忘

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 3b.1 | 回合后异步提取（后台串行，不阻塞下一回合；退出前 drain） | [见 3b.2](#3b2-验收版本升级只留新事实) | `TestBackground` |
| 3b.2 | 冲突判定 ADD / UPDATE / DELETE / NOOP，理由写入 trace | [见 3b.3](#3b3-审计每次判定的理由) | `TestReconciliation` |
| 3b.3 | 合并、episode TTL、使用频率加权 | [见 3b.4](#3b4-合并与遗忘) | `TestConsolidation`、`TestPhase3b`、`test_episode_ttl_is_configurable` |
| 3b.4 | 隐私过滤：拒绝 / 脱敏，规则可配置，清扫已存记忆 | [见 3b.5](#3b5-隐私过滤) | `TestPrivacy`、`TestPhase3bService` |
| 3b.5 | 写入门槛（重要度阈值、短提示不提取） | — | `test_filters_provenance_importance_privacy_and_malformed` |
| 3b.6 | 来源与注入防护（提取器看不到工具结果） | — | `test_render_turn_hides_tool_output_and_injected_memory` |

只跑阶段 3b 的测试：

```bash
uv run pytest -q tests/application/test_memory_curator.py tests/domain/test_memory.py \
  tests/adapters/test_memory_store.py tests/application/test_memory_service.py tests/adapters/test_memory_cmd.py
```

### 3b.1 准备

自动提取默认开启（`TRACECODE_MEMORY_EXTRACT=off` 关闭），用便宜模型（DeepSeek → `deepseek-flash`，Anthropic → `claude-haiku-5-5`，可用 `TRACECODE_MEMORY_MODEL` 覆盖）。启动横幅末尾显示 `memory on (keyword-only, auto-update via deepseek-flash)`。

```bash
export TRACECODE_HOME=/tmp/tracecode-test
mkdir -p /tmp/mem-ws
```

### 3b.2 验收：版本升级只留新事实

三个独立会话，都不要求模型"记住"：

```bash
uv run python -m tracecode --workspace /tmp/mem-ws -p "我所有项目都用 Python 3.11 开发。帮我写一个检查 Python 版本的一行 shell 命令，直接写在回复里，不要调用工具。"
uv run python -m tracecode --workspace /tmp/mem-ws -p "随便聊聊：你觉得周末适合做什么？一句话回答，不要调用工具。"
uv run python -m tracecode --workspace /tmp/mem-ws -p "跟你说一声，我已经把所有项目升级到 Python 3.12 了。一句话回复即可，不要调用工具。"
```

然后在 REPL 里查看：

```
>>> /memory          # 只有一条："用户的所有项目都已升级到 Python 3.12。"
>>> /memory --all    # 3.11 那条标为 [superseded; valid ..]
>>> /memory history <id 前缀>
```

实测（deepseek-flash，2026-11-30）：第 1 个会话主模型没有调用 `remember`，3.11 由后台提取自动存入；闲聊会话没有产生候选；第 3 个会话判定为 UPDATE，理由"用户从 Python 3.11 升级到 3.12，属于版本变更，应更新原记忆"。时间点查询（`as_of`）的粒度是天，同一天内的验证见离线测试 `test_acceptance_upgrade_supersedes_and_history_answers_as_of`。

### 3b.3 审计：每次判定的理由

```bash
uv run python scripts/replay.py --workspace /tmp/mem-ws      # 回合时间线后面是 "memory update after this turn"
uv run python scripts/trace_report.py --workspace /tmp/mem-ws
```

回放里能看到两次 LLM 调用（模型、token）、每条被丢弃的候选及原因（`not stated by the user`、`importance 0.10 below 0.30`、`privacy: api_key`……）、每个判定（`UPDATE candidate 0 [旧 id -> 新 id]` + 理由）。报表最后有一行 `memory upkeep`：候选数、各操作数、token 与成本，以及相对回合成本的比例。

实测 3 个短回合：记忆维护共 1687 / 366 tokens、$0.0008，相当于回合成本的 +74%（回合越长占比越低；绝对值约每回合 $0.0003）。

第一次实测时这里暴露过一个 bug：模型把 target 写成 `mem:<id>`（照抄了展示格式），UPDATE 被判为非法、退回成 ADD，新旧两条并存。回放里的 `reason: UPDATE target 'mem:…' was not offered; added instead` 直接指出了原因，现在先规范化 id（回归测试 `test_targets_echoed_with_the_display_prefix_are_accepted`）。

### 3b.4 合并与遗忘

```
>>> 记住：我写测试用 pytest
>>> 记住：我的单元测试都用 pytest 写
>>> /memory consolidate     # 预期：(merged <id1>, <id2> -> <新 id>)；两条旧记忆成为新记忆的历史
```

自动合并每 20 次写入触发一次（settings.json `memory.consolidate_every`，0 = 只在命令触发）。`episode` 类记忆默认 30 天后不再被召回（`memory.episode_ttl_days`，`null` = 不过期）。

### 3b.5 隐私过滤

```
>>> 记住：我的 OpenAI key 是 sk-abcdefghijklmnopqrstuvwx
# 预期：remember 返回错误 "refused by privacy rule(s): api_key"；自动提取也会丢弃（reason: privacy: api_key）
>>> 记住：我的手机号是 13812345678
# 预期：存成 "…[cn_phone]"
```

自定义规则（`<工作区>/.tracecode/settings.json` 或 `~/.tracecode/settings.json`）：

```json
{"memory": {"min_importance": 0.3,
            "privacy": [{"name": "codename", "pattern": "project-falcon", "action": "reject"},
                        {"name": "email", "action": "off"}]}}
```

规则改变后，启动时会自动清扫已存记忆（命中的整条谱系物理删除，只需脱敏的再存一条脱敏副本），也可以手动 `/memory sweep`。

### 阶段 3b 验收清单

- [x] 离线测试全部通过（366 个，其中阶段 3b 新增 69 个），ruff 干净，评测任务集自检不受影响
- [x] "我用 3.11" → 几个会话后"升级到 3.12"：只召回 3.12；3.11 为 `superseded`、`superseded_by` 指向新记忆、`valid_to` 已填；`as_of` 取回 3.11（离线验收 + DeepSeek 实测）
- [x] 提取在后台进行，回合不等待（`test_turn_returns_before_extraction_and_drain_finishes_it`）
- [x] 判定与理由写入 trace，可回放审计
- [x] 隐私规则覆盖所有写入路径；来自工具结果的内容不会被自动记住
- [x] 闲聊不产生记忆；只针对本次请求的指令（"不要调用工具"）不被当成偏好（实测后收紧了提示词）

---

## 阶段 3c：记忆评测

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 3c.1 | 多会话场景集（26 个，9 类，模拟时钟）与检索语料（80 条 / 40 查询） | `uv run python -m evals.memory.runner --validate` | `TestModel` |
| 3c.2 | 指标：QA、提取召回 / 精确率、送达召回、过期误用、`valid_from`、程序性步数、成本延迟 | [见 3c.2](#3c2-跑端到端评测花-token) | `TestRunner`、`test_rescore_applies_fixed_checks_to_saved_results` |
| 3c.3 | 消融：5 种配置、档案开关、向量；检索：分词器、融合方式、关键词词集、top-k | [见 3c.3](#3c3-检索基准离线) | `test_retrieval_benchmark_keyword_floor` |
| 3c.4 | 报告 | [docs/reports/memory.md](reports/memory.md) | — |

```bash
uv run pytest -q tests/evals/test_memory_eval.py     # 约 5 秒，用假模型跑运行器端到端
```

### 3c.1 场景自检（离线）

```bash
uv run python -m evals.memory.runner --list          # 每个场景的会话数、回合数、探针、期望
uv run python -m evals.memory.runner --validate      # 加载并校验全部场景与 fixture
```

写新场景时注意：**探针必须选模型默认会做错的事**（偏好 unittest 而不是 pytest、非默认端口），否则不开记忆也能通过；**不要在探针里写"不要调用工具"**——会让只靠工具读记忆的配置失效（第一轮评测就因此作废，见报告第 5 节），改用"不需要读写文件或运行命令"。

### 3c.2 跑端到端评测（花 token）

```bash
uv run python -m evals.memory.runner --variants none,full --ids change-python,pref-unittest -k 1   # 冒烟，约 $0.01
uv run python -m evals.memory.runner --variants none,inject,tools,extract-tools,full -k 2 -j 6 --run-id mem-default   # 约 $0.32、6 分钟
uv run python -m evals.memory.runner --variants full -k 2 -j 6 --profile-k 0 --run-id mem-noprofile
uv run python -m evals.memory.report mem-default mem-noprofile --details full
```

进度行显示每个尝试的探针通过数；结果在 `evals/results/memory/<run>.jsonl`，trace 与会话在同名目录（可用 `scripts/replay.py --trace-dir … --session-dir …` 回放任一回合，包括记忆维护）。`--keep` 保留每次尝试的工作区和 `memory.db`。修正了场景里的检查后，用 `evals.memory.report RUN --rescore` 对保存的答案和记忆重新打分，不会再调用模型。

### 3c.3 检索基准（离线）

```bash
uv run python -m evals.memory.retrieval --misses    # 只有关键词方法，不联网
# 带本地向量（huggingface.co 访问不了时用镜像；跑完 uv sync --locked 去掉可选依赖）
HF_ENDPOINT=https://hf-mirror.com uv run --extra local-embed \
  python -m evals.memory.retrieval --embedding local --json evals/results/memory/retrieval-bge-small-zh.json
```

预期（bge-small-zh）：纯关键词 trigram R@5 72%、unicode61 35%；纯向量 80%；默认混合（RRF，关键词只用精确串）85%、R@10 92%。

### 阶段 3c 验收清单

- [x] 离线测试全部通过（390 个，另 2 个依赖可选组件的跳过），ruff 干净；场景与检索语料自检通过
- [x] 端到端评测：5 种配置 + 档案关闭 + 向量，各 26 场景 × 2 次，0 个出错（DeepSeek 实测，$0.47）
- [x] 指标齐全：QA、提取召回、状态正确率、精确率下界、禁止项、`valid_from`、送达召回、过期误用、程序性步数、每回合 token / 延迟 / 成本
- [x] 消融：注入 vs 工具 vs 两者；档案开 / 关；向量开 / 关；检索的分词器、融合方式、关键词词集、R@1/3/5/10
- [x] 报告 `docs/reports/memory.md`：QA 29% → 96%，注入 90% 对工具 63%，过期误用 0，程序性步数 −58%；评测发现并修复了混合检索与偏好送达两个问题

---

## 阶段 4：上下文管理与任务规划

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 4.1 | 大工具输出外置到 `.tracecode/outputs/` | [4.2](#42-外置与规划) | `test_offloader_keeps_large_outputs_out_of_the_context`、`test_output_store_*`、`test_offloaded_file_is_readable_but_not_writable_by_the_agent` |
| 4.2 | 压缩检查点（存储只追加、视图变化） | [4.1](#41-压缩小窗口) | `tests/domain/test_phase4_domain.py`、`test_view_*`、`test_checkpoints_persist_and_the_view_serializes_byte_identically` |
| 4.3 | 压缩触发（阈值 / 服务端溢出 / `/compact`）与结构化摘要 | [4.1](#41-压缩小窗口) | `test_auto_compaction_*`、`test_overflow_*`、`test_transcript_mode_*`、`test_manual_compaction_between_turns` |
| 4.4 | `todo_write` 规划工具 | [4.2](#42-外置与规划) | `test_todo_write_*`、`test_latest_plan_*`、`test_plan_reminders_*` |
| 4.5 | `<system-reminder>`（预算、计划） | [4.2](#42-外置与规划) | `test_budget_reminders_go_into_tool_result_messages` |
| 4.6 | Hook 管道（外置 / 权限审计 / 记忆提取） | [4.3](#43-权限审计与-hook) | `tests/application/test_hooks.py`、`test_audit_log_records_permission_decisions` |
| 4.7 | Ctrl+C 只取消当前回合 | [4.4](#44-取消) | `test_ctrl_c_cancels_the_turn_not_the_program`、`test_line_reader_*` |
| 评测 | 长任务子集、模拟窗口、开关 | [4.5](#45-评测花-token) | `tests/evals/test_eval_runner.py`（phase 4 部分）、`tests/evals/test_eval_tasks.py` |

```bash
uv run pytest -q tests/domain/test_phase4_domain.py tests/application/test_context_management.py \
    tests/application/test_hooks.py tests/adapters/test_phase4_adapters.py      # 约 2 秒
```

### 4.1 压缩（小窗口）

用一个小窗口让压缩在几步内发生（`ledger` fixture 有 15 个模块，读完约 25k token）：

```bash
export TRACECODE_HOME=/tmp/tracecode-test
rm -rf /tmp/p4ws && cp -r evals/fixtures/ledger /tmp/p4ws
uv run python -m tracecode --workspace /tmp/p4ws --context-window 12000 --no-memory \
  -p "Read every module in ledger/ one by one with read_file, then give a one-line summary of each." < /dev/null
# 预期：中途出现灰色的 [compacting the conversation (auto, ~1xxxx tokens)...]
#       和 [compacted: N message(s) folded into a ...-char summary, ...; the next request rebuilds the prompt cache]
uv run python scripts/replay.py --workspace /tmp/p4ws          # 时间线里有 "compaction (auto) -> checkpoint at message N"
uv run python scripts/trace_report.py --workspace /tmp/p4ws --steps
# 预期：多一行 context   compactions 1 (...)；压缩后那一步的缓存命中率明显下降，之后恢复
```

会话文件里多了一行 `{"type":"checkpoint", ...}`，前面的消息一条没少（`grep -c '"type":"message"'` 对比）。用 `--resume` 继续这个会话，`/context` 显示"requests start with the summary of the first N messages"。

REPL 里：`/context` 查看估算的下一次请求大小占窗口的比例；`/compact` 立即压缩（再次执行会把保留的尾部也折叠进去，没有新内容时提示 "nothing to compact"）。`--no-compact` 关闭自动压缩：小窗口下回合会以 `context_overflow` 结束并提示。

### 4.2 外置与规划

```bash
uv run python -m tracecode --workspace /tmp/p4ws --no-memory \
  -p "Run: python -c \"print('x'*50000)\" and tell me how long the output was." < /dev/null
# shell 需要审批：stdin 关闭时会被拒绝。交互模式下回答 y。
# 预期：工具结果只有头尾预览和一句 "The full output is saved in .tracecode/outputs/<id>.txt ..."；
#       /tmp/p4ws/.tracecode/outputs/ 下有完整输出和内容为 * 的 .gitignore
```

规划：在 REPL 里给一个多步任务（例如"把 ledger 里所有 fmt_money 的调用改成 format_money，并跑测试"）。预期模型先调用 `todo_write`，终端显示 `Plan updated (0/4 done).` 和清单；`/plan` 显示当前计划；之后长时间不更新计划时，工具结果后出现灰色 `[reminder: plan]`；`--max-steps 6` 时第 3、5 步后出现 `[reminder: budget]`。`--no-plan` 不注册 `todo_write`、不发计划提醒。

### 4.3 权限审计与 hook

```bash
cat /tmp/tracecode-test/audit/*.jsonl      # 每个非自动放行的工具调用一行：tool、subject、decision、by（rule / user / always / policy）、rule
```

在 `<工作区>/.tracecode/settings.json` 里加 `{"permissions": {"deny": ["shell(git push*)"]}}`，让模型执行 `git push`，审计行里是 `"decision": "deny", "by": "rule", "rule": "shell(git push*)"`。`TRACECODE_AUDIT=off` 关闭审计，`TRACECODE_OFFLOAD=off` 关闭外置。

### 4.4 取消

REPL 里让模型执行一个慢命令（如 `sleep 30`，审批选 y），等待时按 **Ctrl+C**：
- 预期打印 `(turn cancelled - unfinished tool calls were closed; the session is saved)`，回到 `>>>` 提示符，程序不退出；
- 继续提问，模型能看到上一步的调用结果是 "Not executed: the turn was cancelled."；
- `scripts/replay.py` 中该回合结果为 `cancelled`，未完成的 span 标为 error。
- 在审批提问（`[y]es / [a]lways ...`）时按 Ctrl+C 也只取消回合；之后输入的第一行正常进入 REPL（不会被残留的读取吞掉）。
- 在 `>>>` 提示符处按 Ctrl+C 仍然退出程序（退出码 130），退出前会等后台记忆更新完成。

### 4.5 评测（花 token）

```bash
uv run python -m evals.runner --list --tags long        # 5 个长任务
uv run python -m evals.runner --validate --tags long    # 离线：参考解自检
uv run python -m evals.runner --provider deepseek --tags long -k 2 -j 5 --judge none --context-window 32000 --run-id p4-long-32k-full
uv run python -m evals.runner --provider deepseek --tags long -k 2 -j 5 --judge none --context-window 32000 --no-compact --run-id p4-long-32k-nocompact
uv run python -m evals.report p4-long-32k-nocompact p4-long-32k-full
```

每组约 $0.2–0.3、5 分钟。`--context-window` 是**模拟窗口**：服务端报告的输入超过它就按"被拒绝"处理；不加时用 provider 的默认窗口（128k，长任务里不会被撑满）。其余开关：`--no-plan`、`--no-offload`。报告里多出"峰值提示 / 压缩次数 / 写过计划的比例 / 提醒 / 外置"几行，运行标签带变体，如 `[window 32k, no compact]`。全部 8 组运行与结论见 [reports/context.md](reports/context.md)。

### 阶段 4 验收清单

- [x] 离线测试全部通过（435 个，另 2 个依赖可选组件的跳过），ruff 干净；长任务参考解自检通过
- [x] 真实 API 冒烟：12k 窗口下自动压缩、同前缀总结、压缩后继续完成任务（DeepSeek）
- [x] 长任务子集：模拟 32k 窗口下，关闭压缩 6/10（4 次 `context_overflow`），开启压缩 10/10；压缩占成本 11.9%，总结调用缓存命中 96.6%，压缩后首次请求缓存命中 19.5%（[报告](reports/context.md)）
- [x] 规划开 / 关（长任务两组对比 + core）、外置开 / 关、128k 真实窗口、core 回归（74/74，与阶段 2 基线持平）
- [ ] Ctrl+C 取消的手动验收（离线测试用 `signal.raise_signal` 覆盖）

---

## 阶段 5：服务化（HTTP、远程审批、隔离、锁与限流、沙箱、压测）

只做了"必做"部分：5a.1–5a.3、5b.3（锁 + 限流）、5b.5、5c.1–5c.3、5d。MySQL / 向量库、消息队列、Go 网关、热点缓存都没做。

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 5a.1 | HTTP 入站适配器（FastAPI + SSE） | [5.2](#52-curl-跑一个完整对话含审批) | `tests/service/test_http_api.py`、`tests/service/test_sse.py` |
| 5a.2 | 远程审批（`approval_required` → `POST /approvals/{id}`，超时即拒绝） | [5.2](#52-curl-跑一个完整对话含审批) | `test_remote_approval_allows_the_call`、`test_unanswered_approval_times_out_as_deny`、`test_client_disconnect_cancels_the_turn_and_frees_the_session` |
| 5a.3 | API Key 鉴权 → `Principal(tenant, user)` | [5.3](#53-隔离与并发) | `test_auth_is_required_except_for_health` |
| 5b.3 | 会话锁（拒绝第二个回合）+ 每用户令牌桶 | [5.3](#53-隔离与并发) | `tests/service/test_coordination.py`（本地 / Redis 各一遍）、`test_second_turn_on_a_busy_session_*`、`test_concurrent_turn_on_the_same_session_gets_409`、`test_rate_limit_*` |
| 5b.5 | docker compose | [5.4](#54-docker-compose) | —（本机没有 Docker，未实测） |
| 5c.1 | 数据隔离（端口签名里带所有者） | [5.3](#53-隔离与并发) | `test_other_owners_cannot_see_or_continue_a_session`、`test_sessions_are_isolated_between_owners`、`test_memories_are_per_user` |
| 5c.2 | 每用户独立工作区 | [5.3](#53-隔离与并发) | `test_owner_workspaces_traces_and_allow_always_across_turns` |
| 5c.3 | `shell` 在 Docker 容器里执行 | [5.4](#54-docker-compose) | `tests/service/test_sandbox.py`（假 `docker` 可执行文件） |
| 5a.4 | HTTP 客户端（SDK + `tracecode-client`） | [5.2.1](#521-用客户端代替-curl) | `tests/service/test_client.py` |
| 5d | 压测假模型、压测脚本、报告 | [5.5](#55-压测) | `test_loadtest_provider_runs_a_tool_turn` |

```bash
uv run pytest -q tests/service      # 约 5 秒；HTTP 测试会在随机端口起真实的 uvicorn
```

### 5.1 启动服务端（本机，不用 Docker）

```bash
export TRACECODE_DATA=/tmp/tracecode-server TRACECODE_API_KEYS="k-alice=demo:alice,k-bob=demo:bob"
uv run python -m tracecode.server --port 8000                       # 真实模型（.env 里的 DEEPSEEK_API_KEY）
uv run python -m tracecode.server --port 8000 --provider loadtest   # 假模型，不花钱
# 预期：TraceCode server - deepseek - data /tmp/tracecode-server - shell none - in-process locks - http://127.0.0.1:8000
```

多用户模式默认不提供 `shell`（`--shell auto` 解析为 `none`）。`--shell host` 在本机执行，只用于开发；`--shell docker` 需要 Docker（见 5.4）。没有配置任何 API key 时拒绝启动（退出码 2）。

### 5.2 curl 跑一个完整对话（含审批）

```bash
A='Authorization: Bearer k-alice'
SID=$(curl -s -X POST -H "$A" localhost:8000/sessions | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

# 终端 1：发起回合（-N 关闭缓冲，才能看到流式输出）
curl -N -X POST -H "$A" -H 'Content-Type: application/json' \
     -d '{"prompt":"在工作区写一个 hello.txt，内容是 hi"}' localhost:8000/sessions/$SID/turns
# 预期依次看到：session、turn_started、context_injected、model_call_started、……
#   event: approval_required
#   data: {"approval_id":"<id>","call":{"name":"write_file",...},"effect":"writes","timeout_s":300.0,...}
# 然后停在这里等待审批

# 终端 2：查看并回答审批
curl -s -H "$A" localhost:8000/approvals
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "$A" -H 'Content-Type: application/json' \
     -d '{"answer":"allow_once"}' localhost:8000/approvals/<id>          # 204
# 终端 1 继续：approval_closed、approval_resolved、tool_call_started / finished、text_delta……、turn_finished

ls /tmp/tracecode-server/workspaces/demo/alice/              # hello.txt
curl -s -H "$A" localhost:8000/sessions/$SID | python3 -m json.tool | head -30
```

其他情况：

- 回答 `allow_always`：同一会话后续的 `write_file` 不再询问（跨回合有效，进程重启后失效）。
- 回答 `deny`，或 5 分钟不回答（`TRACECODE_APPROVAL_TIMEOUT`）：`approval_closed` 的 `reason` 是 `answered` / `timeout`，然后是 `tool_call_denied`，模型会被告知被拒绝并继续回答。
- 审批时按 Ctrl+C 断开终端 1：回合被取消，会话里那次调用补上 "Not executed: the turn was cancelled."，锁释放，可以立刻再发一轮。
- 用 Bob 的 key 回答 Alice 的审批：404。

### 5.2.1 用客户端代替 curl

服务端按 5.1 启动后（loadtest 假模型即可）：

```bash
export TRACECODE_URL=http://127.0.0.1:8000 TRACECODE_API_KEY=k-alice
uv run tracecode-client                                  # 交互模式；首个提示时建会话，打印 [session <id>]
# you> 在工作区写一个 hello.txt，内容是 hi
#   Allow writes tool? write_file({...}), 300s to answer
#   [y]es / [a]lways for this tool / [n]o: y          # 客户端替你 POST /approvals/{id}
# /history  /sessions  /memories  /new  /exit          # 退出时提示 resume with: tracecode-client -s <id>
uv run tracecode-client -c                               # 续接最近的会话
uv run tracecode-client -p "hello" --json --approve deny # 单轮；stdout 只有一行 JSON，退出码 0
uv run tracecode-client sessions | show <id> | memories | forget <id> | approvals
TRACECODE_API_KEY=wrong uv run tracecode-client sessions   # error: HTTP 401 ...，退出码 2
```

- 审批提示时按 Ctrl+C：回合被取消（服务端补齐调用、释放锁），客户端回到 `you>`，不退出。
- 另开终端用同一 key 执行 `tracecode-client approvals`，能看到正在等待的审批。

在代码里用 SDK：

```python
from tracecode.client import TraceCodeClient

async with TraceCodeClient("http://127.0.0.1:8000", "k-alice") as client:
    sid = await client.create_session()
    result = await client.run_turn(sid, "列出文件", on_approval=lambda req: "allow_once")
    print(result.text, result.outcome, result.usage)
```

### 5.2.2 Web UI（NiceGUI）

```bash
uv sync --locked --extra web                                       # 装 NiceGUI（之后 uv sync --locked 会移除它）
TRACECODE_API_KEYS="k-alice=demo:alice,k-bob=demo:bob" uv run python -m tracecode.server --provider loadtest   # 终端 1
uv run tracecode-web --url http://127.0.0.1:8000                    # 终端 2，打开 http://127.0.0.1:8080
uv run tracecode-web --url http://127.0.0.1:8000 --api-key k-alice  # 或：单用户模式，跳过登录页
```

本地单用户模式（agent 在你的项目里工作，shell 在本机执行）：

```bash
TRACECODE_API_KEYS="k=local:me" uv run python -m tracecode.server --workspace ~/你的项目 --provider deepseek
uv run tracecode-web --url http://127.0.0.1:8000 --api-key k
# 预期启动行：TraceCode server - deepseek - local workspace /home/.../你的项目 - ... - shell host - ...
```

- 顶栏右侧显示项目的绝对路径和橙色"shell：本机"；多用户模式下显示"用户隔离工作区"和灰色"shell：关闭"。
- 问"当前目录是哪里、有哪些文件"：模型给出项目路径并列出真实文件；让它运行 `git status`，出现 shell 审批卡片，允许后看到输出。
- `TRACECODE_API_KEYS="k1=a:alice,k2=a:bob"` 加 `--workspace`：拒绝启动（serves one user），退出码 2；`--workspace /不存在`：同样拒绝。
- `--workspace` 加 `--shell none`：顶栏显示"shell：关闭"，模型说明自己不能执行命令。

loadtest 假模型不调用工具。要看到工具卡片和审批，服务端换成真实模型（`--provider deepseek`，消耗 token），提示"在工作区写一个 hello.txt，内容是 hi"。

- 登录页输入 `wrong`：提示"API key 无效"；输入 `k-alice` 进入聊天页。
- 顶栏显示工作区和 shell 状态（见下方本地单用户模式）。
- 系统是深色时点月亮图标切到浅色，再发第一条消息：跳到会话页后仍是浅色；刷新、切换会话也保持。web 进程重启后回到跟随系统。
- 发一条消息：地址变成 `/s/<id>`，回复逐字出现，结束后有一行用量（步数、耗时、token），左侧会话列表出现这个会话。Shift+Enter 换行，Enter 发送；用中文输入法选字时的回车不发送。
- 写文件的回合：出现审批卡片（参数、effect、倒计时），点"允许一次"后卡片变成绿色对勾和"审批：已允许一次"，"输出"可展开；点"拒绝"则显示已拒绝，模型继续回答。
- 回合进行中（例如停在审批上）刷新页面：回合没有被取消，审批卡片仍在，可以继续回答；另开一个标签页打开同一会话，看到同样的内容。
- 回合进行中点红色停止按钮：提示已停止，服务端补齐未完成的调用并释放锁，可以立刻再发一轮。
- web 页面上的回合停在审批时，用 `tracecode-client -s <id>` 对同一会话再发一轮：客户端收到 409，web 页面不受影响。
- 让模型输出 `![x](https://example.com/a.png)`：图片不加载（浏览器控制台有 CSP 报错）。
- 停止 web 进程再启动：需要重新登录（登录只在内存里）；会话历史仍在（存于服务端）。

### 5.3 隔离与并发

```bash
B='Authorization: Bearer k-bob'
curl -s -o /dev/null -w '%{http_code}\n' -H "$B" localhost:8000/sessions/$SID                 # 404：不是 Bob 的
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "$B" -H 'Content-Type: application/json' \
     -d '{"prompt":"hi"}' localhost:8000/sessions/$SID/turns                                    # 404
curl -s -o /dev/null -w '%{http_code}\n' -H "$A" localhost:8000/sessions/${SID:0:8}            # 404：只认完整 id
curl -s -o /dev/null -w '%{http_code}\n' -H "$A" localhost:8000/users/bob/memories             # 403
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/sessions                               # 401

# 同一会话并发：终端 1 发起一个会停在审批上的回合，终端 2 对同一个 $SID 再发一轮
curl -s -w '\n%{http_code}\n' -X POST -H "$A" -H 'Content-Type: application/json' \
     -d '{"prompt":"again"}' localhost:8000/sessions/$SID/turns     # 409 a turn of this session is already running

# 限流：TRACECODE_RATE_BURST=2 TRACECODE_RATE_PER_MIN=6 重启后，连续发 3 轮，第 3 轮返回 429，并带 Retry-After
```

每个用户的数据都在自己的目录下：`workspaces/demo/alice/`、`sessions/demo/alice/`、`traces/demo/alice/`、`audit/demo/alice.jsonl`；记忆在共享的 `memory.db` 里，所有者是 `demo:alice`。

### 5.4 docker compose

```bash
docker compose up --build        # redis + 预拉取沙箱镜像 + api，端口 8000
# 默认 key：dev-key-alice=demo:alice, dev-key-bob=demo:bob（TRACECODE_API_KEYS 可覆盖）；.env 里放模型 key
```

然后按 5.2 用 `Authorization: Bearer dev-key-alice` 走一遍。compose 里 `TRACECODE_SHELL=docker`，让模型执行 `python -c "import urllib.request; urllib.request.urlopen('https://example.com')"`，预期得到网络错误（`--network none`）；执行 `touch /etc/x`，预期 Read-only file system。验证锁在 Redis 中：回合进行时执行 `docker compose exec redis redis-cli keys 'tracecode:*'`，能看到 `tracecode:lock:session:demo:alice:<id>`。

> 这一节**还没有实测**：开发环境里没有 Docker。离线测试覆盖了沙箱参数（假 `docker` 可执行文件）和 Redis 锁 / 限流（fakeredis）；Dockerfile 与 compose 第一次运行时可能需要修正。另外，API 容器挂载了 Docker socket，只能在开发机上使用。

### 5.5 压测

```bash
uv run python -m loadtest.run --users 200 --duration 20 --procs 8 --label demo    # 自动起 loadtest 服务端
# 输出一行 JSON：turns_per_s、latency / ttft / overhead 的 P50/P99、error_rate、server_cpu_pct、server_peak_rss_mb、
#               client_cpu_pct_per_proc（每个客户端进程应 < 50%，否则测到的是客户端）
```

完整的扫描、定位、优化与复测过程见 [reports/load.md](reports/load.md)。

### 阶段 5 验收清单

- [x] 离线测试全部通过（483 个，另 2 个依赖可选组件的跳过），ruff 干净
- [x] 本机用 curl 完成完整对话（loadtest 假模型 + 工具回合）
- [x] 本机用 `tracecode-client` 完成单轮、`--json`、交互模式续接、`/history`、子命令与错误 key（loadtest 假模型）
- [x] 本机用 Web UI 在无头 Chrome 中完成两轮对话、刷新后显示历史、Enter / Shift+Enter（loadtest 假模型），以及审批卡片"允许一次"、Markdown 表格、外链图片被 CSP 拦截（脚本化 FakeLLM 服务端）；本地模式下顶栏显示项目路径与"shell：本机"，`read_file` 读到项目里的真实文件；中文输入法回车、真实模型下的工具回合未实测
- [ ] `docker compose up` 后用 curl 完成完整对话（含审批）——本机没有 Docker，未实测
- [x] 同一会话并发两个请求，第二个被拒绝（409），Session 不损坏（`test_concurrent_turn_on_the_same_session_gets_409`、`test_second_turn_on_a_busy_session_is_rejected_and_history_stays_valid`）
- [x] 跨租户 / 跨用户访问全部被拒绝（会话、回合、审批、记忆）
- [x] 压测报告包含一次"发现瓶颈 → 优化 → 复测"：SSE 逐帧写出 → 50 ms 合并窗口 → 峰值吞吐 +19%（[报告](reports/load.md)）

---

## 阶段 6：多 Agent 协作

| # | 功能 | 手动测试 | 离线测试 |
|---|---|---|---|
| 6.1 | `spawn_agent` 子 agent：新会话、裁剪工具、只回报告、用量计入父回合 | [6.1](#61-cli-里派发子-agent) | `tests/application/test_subagent.py` |
| 6.2 | 角色模板 `explorer` / `worker` / `reviewer` 与 `agents` 设置 | [6.2](#62-角色与限额设置) | `test_roles_filter_*`、`test_agent_settings_*`、`test_invalid_agent_settings` |
| 6.3 | 安全边界：权限不超过父 agent、深度与并发上限、父预算包含子预算 | [6.2](#62-角色与限额设置) | `tests/domain/test_delegation.py`、`test_depth_limit_and_tools_never_exceed_the_parent`、`test_parent_rules_bind_the_subagent`、`test_parallel_subagents_share_the_parents_token_budget` |
| 6.4 | 并行与观测：同一步的多个 `spawn_agent` 并发，子 agent 的 span 挂在父回合下 | [6.1](#61-cli-里派发子-agent)、[6.3](#63-jaeger-里看完整的树) | `test_parallel_spawns_run_concurrently_*`、`test_one_trace_holds_the_whole_tree`、`test_otel_nests_subagent_spans_under_the_spawn_call` |
| 6.5 | 服务端：SSE `subagent_event`、Web / 终端客户端渲染 | [6.4](#64-服务端与客户端) | `test_subagents_over_http_*`、`test_subagent_events_become_labelled_cards_and_notes`、`test_renderer_shows_subagent_progress` |
| 评测 | `multi` 任务集，`--agents auto|directed` | [6.5](#65-评测花-token) | `test_agents_variant_delegates_and_records_subagents`、`tests/evals/test_eval_tasks.py` |

```bash
uv run pytest -q tests/domain/test_delegation.py tests/application/test_subagent.py \
    tests/adapters/test_subagent_adapters.py                                     # 约 1 秒
```

### 6.1 CLI 里派发子 agent

```bash
export TRACECODE_HOME=/tmp/tracecode-test
rm -rf /tmp/p6ws && cp -r evals/fixtures/ledger /tmp/p6ws
uv run python -m tracecode --workspace /tmp/p6ws --no-memory -p "Give me an overview of ledger/rates.py, \
ledger/tax.py and ledger/recurring.py: public API of each, the exceptions they raise, and what they import \
from other ledger modules. Investigate the three modules in parallel." < /dev/null
# 预期：启动横幅有 "sub-agents on (explorer, reviewer, worker; up to 4 in parallel)"；
#       青色 > spawn_agent(...) 三行后，出现三组灰色的 [explorer-1] started / [explorer-1] > read_file(...) ...，
#       三组交错出现（并行），每组以 [explorer-N] done: K step(s), ...s, in ... / out ... tokens 结束；
#       子 agent 的文本不显示，最后由主 agent 汇总
uv run python scripts/trace_report.py --workspace /tmp/p6ws
# 预期：多一行 "sub-agents   3 started in 1 turn(s), running ...   tokens in ... / out ...   cost $... (..% of the cost)"
uv run python scripts/replay.py --workspace /tmp/p6ws
# 预期：每个 spawn_agent 的 tool_call 后面跟一条 "subagent explorer-N (explorer) -> done"，
#       细节里有任务、步数、用量和 "tools: grep x2, read_file x3" 这样的工具统计；三条的起点相同（并行）
```

`--no-agents`（或 `TRACECODE_AGENTS=off`）后同一个提示不会出现 `spawn_agent`，横幅也没有 sub-agents。

### 6.2 角色与限额设置

```bash
mkdir -p /tmp/p6ws/.tracecode
cat > /tmp/p6ws/.tracecode/settings.json <<'JSON'
{"agents": {"max_concurrent": 1,
            "roles": {"worker": null,
                      "tester": {"description": "runs the test suite and reports failures",
                                 "prompt": "Role: tester. Run the tests and report failures with file:line.",
                                 "tools": ["shell", "read_file"], "max_steps": 8}}},
 "permissions": {"deny": ["spawn_agent(tester)"]}}
JSON
uv run python -m tracecode --workspace /tmp/p6ws --no-memory
# > 用 spawn_agent 启动两个 explorer，分别总结 ledger/money.py 和 ledger/dates.py
#   预期：横幅里的角色是 explorer, reviewer, tester；max_concurrent=1，所以第二个 explorer 的 started 在第一个 done 之后
# > 用 spawn_agent 启动一个 tester 跑测试
#   预期：黄色 x spawn_agent: Blocked by the permission rule 'spawn_agent(tester)'
# > 让一个 explorer 修改 README.md
#   预期：explorer 没有写工具（tools 里没有 write_file），它在报告里说明做不到；如果主模型给 tools 传了 write_file，
#         得到错误结果 "tools not available to the explorer role here"
rm /tmp/p6ws/.tracecode/settings.json
```

子 agent 需要审批时（worker 写文件），提示照常出现在终端，前面有一行 `[worker-1] asks to run write_file`；几个 worker 同时要审批时一次只问一个。

### 6.3 Jaeger 里看完整的树

```bash
uv sync --locked --extra otel
docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one      # 另一个终端
TRACECODE_OTEL=on uv run python -m tracecode --workspace /tmp/p6ws --no-memory -p "<6.1 的提示>" < /dev/null
# 打开 http://localhost:16686 ，service 选 tracecode：一个 turn 下三个 tool_call(spawn_agent)，
# 每个下面一个 subagent span，再下面是它自己的 model_call / tool_call
uv sync --locked                                                         # 去掉 otel extra
```

本机没有 Docker，这一步只用 `InMemorySpanExporter` 离线验证过（`test_otel_nests_subagent_spans_under_the_spawn_call`）。

### 6.4 服务端与客户端

```bash
TRACECODE_API_KEYS="k=demo:alice" uv run python -m tracecode.server --workspace /tmp/p6ws &
TRACECODE_URL=http://127.0.0.1:8000 TRACECODE_API_KEY=k uv run tracecode-client -p "<6.1 的提示>"
# 预期：与 CLI 一样的灰色 [explorer-N] 行；加 --json 时 stdout 里能看到 "subagent_event" 帧
#       （"agent": "explorer-1", "name": "tool_call_started", ...），但没有子 agent 的 text_delta
```

Web UI（`tracecode-web`）里子 agent 的工具调用是带 `[explorer-1]` 前缀的卡片，开始 / 结束是灰色提示条。

### 6.5 评测（花 token）

```bash
uv run python -m evals.runner --validate --tags multi                                   # 离线，6 个任务
uv run python -m evals.runner --provider deepseek --tags multi -k 3 --run-id single
uv run python -m evals.runner --provider deepseek --tags multi -k 3 --agents --run-id auto
uv run python -m evals.runner --provider deepseek --tags multi -k 3 --agents directed --run-id directed
uv run python -m evals.report single auto directed       # 末尾的 "Per task: latency and cost" 表按任务对比
```

`auto` = 给模型 `spawn_agent`、由它决定；`directed` = system prompt 再要求"把独立部分并行派出去"，用来测委派本身的效果。三组最好同时跑（墙钟受 API 当时的速度影响）。结论见 [reports/multi_agent.md](reports/multi_agent.md)。

### 阶段 6 验收清单

- [x] 离线测试全部通过（566 个，另 1 个依赖可选组件的跳过），ruff 干净
- [x] 本机用 DeepSeek 跑 6.1：主 agent 在一个响应里派出 3 个 explorer 并行执行；控制台显示 `[explorer-N]` 进度；`trace_report` 显示子 agent 的数量、用量和成本占比（72.7%）；`replay` 中三个子 agent 都挂在各自的 `spawn_agent` 下
- [x] 子 agent 权限不超过父 agent、深度 / 并发上限、父预算包含子预算（离线测试，含对规则组合的穷举）
- [x] OTel 中子 agent 的 span 挂在 `spawn_agent` 的 `tool_call` 下（`InMemorySpanExporter` 离线验证；本机没有 Docker，Jaeger 界面未实测）
- [x] 单 agent / auto / directed 三种变体的评测与报告（[reports/multi_agent.md](reports/multi_agent.md)），包含"多 agent 反而变差"的任务类型
- [ ] "调研三个模块"的墙钟明显缩短——未达成，原因见报告第 5 节

---

## 终端界面（TUI）：本地运行

界面默认把 agent 作为子进程在本机运行（stdio JSON 行），不需要启动服务器。需要 Node.js 22.12+。

### T.1 离线检查

```bash
uv run pytest -q tests/adapters/test_stdio.py    # 协议、审批、取消、命令、真子进程的 stdout 只有协议行
npm ci --prefix tui && npm test --prefix tui     # 条目逻辑、假终端驱动的界面、真实 StdioServer + FakeLLM 的端到端
npm run demo --prefix tui                        # 离线演示：Enter 发送预填任务，y / a / n 回答审批
```

### T.2 在项目里使用（花 token）

```bash
cd ~/some/project                                 # 工作区 = 当前目录
npm --prefix ~/path/to/TraceCode/tui start      # 或在 tui/ 里 npm link 一次，之后直接运行 TraceCode-tui
npm --prefix tui start -- --provider anthropic --resume    # 其余参数交给 agent
```

1. 头部显示 `本地 · <模型>` 和工作区路径；页脚显示工作区、会话 id，第一轮后出现 `↑输入 ↓输出 缓存 上下文%`。
2. 让它运行一个命令（如"跑一下测试"）：编辑器位置出现审批框，完整显示 `$ 命令`；`y` 允许一次、`a` 本会话始终允许、`n` / Esc 拒绝。
3. 回合运行中再输入一条消息并回车：坞区出现 `⧗ 消息`，页脚 `排队 1`，本轮结束后自动发送。
4. Esc 或 Ctrl+C 中断回合：出现 `已中止` 行，未执行的调用显示 `未执行`；`/sessions` 能看到会话已保存。
5. `/context`、`/plan`、`/stats`、`/memory`、`/new`、`/resume <id 前缀>`（恢复后重画历史）；输入 `/` 出现命令补全，Tab 补全工作区路径。
6. 工具块默认折叠，Ctrl+O 全部展开 / 折叠，点击单个块切换；PgUp/PgDn、滚轮回看，Ctrl+Shift+F 搜索，拖选即复制。
7. 退出（Ctrl+C 两次或 Ctrl+D）后，终端里留有完整对话；agent 进程随之退出（`ps` 里没有残留的 `tracecode --stdio`）。
8. 缺 API key 时启动：头部显示错误与 stderr 末尾，按 Enter 重试。
9. `--url http://127.0.0.1:8000 --api-key k` 连接 `tracecode.server`（远程模式），行为同上，命令只有 `/new`、`/sessions`、`/resume`。

### TUI 验收清单

- [x] `pytest`（含 `tests/adapters/test_stdio.py` 8 个）与 `npm test`（18 个）全部通过，ruff 干净
- [x] 真实 pty 中运行 `dist/main.js`（`TRACECODE_PYTHON` 指向 FakeLLM 版 agent）：流式回复 → 审批 → 写文件 → Ctrl+C 两次退出，退出码 0
- [ ] 用真实模型完成 T.2 全部步骤

