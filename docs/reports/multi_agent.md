# 多 Agent 协作评测报告（阶段 6）

> 日期：2026-12-01 · 代码：`d70f89a` + 阶段 6 的改动 · 原始数据：[multi_agent-data.md](multi_agent-data.md)（由 `evals.report` 生成）
> 设计说明：[design.md §3.6.1、§4.9](../design.md)、ADR 51–55 · 任务：`evals/tasks/multi_agent.yaml`（标签 `multi`）+ `long.yaml` 中 3 个长任务 · fixture：`evals/fixtures/ledger`

## 0. 结论

**机制可用，但在 DeepSeek 与这个规模的任务上，委派基本没有带来收益。**

正面：

1. **机制按设计工作**。同一步的多个 `spawn_agent` 并行执行（冒烟测试中 3 个 explorer 同时跑、共 33 s）；权限、深度、预算边界都有离线测试；一个回合的整棵 agent 树在同一条 trace 里，`/stats` 能把成本拆到子 agent（冒烟测试中子 agent 占 72.7%）。下面每一条反面结论都是靠这棵树定位出来的。
2. **默认配置没有回归**。只"提供" `spawn_agent`、不要求使用（auto）时，模型在 42 次尝试里只委派过 1 次，成功率与单 agent 相同（全部 100%）。代价是每次请求多一个工具定义和一段说明，成本 +9%（v2）～ +14%（v1），墙钟在噪声范围内（-7% ～ -5%）。
3. **按评测修订提示词有效**。v1 → v2（先派再读、只读角色写明"不能跑命令"、抽查而不是重做、worker 只在改代码时跑测试）让强制委派的 API 文档任务墙钟从平均 551 s 降到 272 s（-51%），成本从 $0.345 降到 $0.155（-55%）。
4. **委派能分摊步数预算**（弱证据）。在 API 文档任务上，不委派的尝试（single 与 auto，共 12 次）有 10 次用满或接近用满 40 步，其中 2 次因预算耗尽失败；directed 的主 agent 5 次里有 2 次只用了 20～29 步，5 次全部通过。

反面（路线图要求记录的"多 agent 反而变差"的任务类型）：

1. **小到中等的任务：更慢、更贵**。强制委派时，调研三个模块墙钟 +78%（v1）/ +93%（v2）、成本 +136% / +164%；修三个模块的 bug（v1）墙钟 +91%、成本 +129%。原因是固定开销：主 agent 先写完几份完整的任务说明（一次 6～45 s 的长生成），子 agent 从零读起，主 agent 收到报告后还要核对，而单 agent 本来就能在一步里并行发出多个 `read_file`。
2. **需要计算的核对交给只读角色：慢 10 倍**。长任务 `long-log-api-report` 里，主 agent 自己算完 16 个指标后派了一个 reviewer"独立核对"。reviewer 不能跑命令，只能用 39 次 grep、11 次 read_file 在 6500 行日志上"手算"，用了 405 s 和 6.8 万输出 token，占该次成本的 79%，整次耗时 498 s（单 agent 平均 47 s）。v2 已在角色描述里写明只读角色不能跑命令。
3. **大量输出的任务：子 agent 会做超出要求的事**。6 页 API 文档（v1）用强制委派需要 300～692 s、$0.18～0.52，单 agent 只要 98～170 s、$0.03～0.05：每个 worker 都去执行文档里的示例来"验证"，跑 14～25 步，子 agent 合计输出 8.5 万～28 万 token，是单 agent 的 3～9 倍。v2 改善了一半，但仍比单 agent 慢 27%、贵 151%。
4. **模型自己很少选择委派**。auto 模式下 42 次尝试只有 1 次委派。即使 system prompt 明确要求委派（directed），flash 也只在 10/41 次尝试里委派过（v1 + v2）；换成 deepseek-v4-pro 后 0/6——它判断这些任务太小、自己做更合适，这个判断在本评测里是对的。

**验收**："报告中有正反两面的结论"已达成。"调研三个模块并汇总能并行派发，墙钟时间明显缩短"**未达成**：并行派发能做到，但这里每个模块只有 60 行左右，单 agent 11 s 就能做完，委派的固定开销（写任务说明 + 子 agent 从零开始 + 收尾核对，合计 10～20 s）比能省下的时间还多。按第 4 节的分析，委派要划算，至少需要满足下面一条：

- 每个子任务本身要几十步串行工作；
- 全部材料一个上下文装不下；
- 模型每一步都很慢。

这三条在当前的 fixture 和模型上都不成立。

## 1. 配置

| 项 | 值 |
|---|---|
| 被测 | `deepseek:deepseek-flash`，effort `high`；另有一组 `deepseek-v4-pro` |
| 变体 | **single**：没有 `spawn_agent`；**auto**（`--agents`）：有 `spawn_agent` + `DELEGATION_NOTE`，由模型决定；**directed**（`--agents directed`）：再追加 `DIRECTED_NOTE`，要求把独立部分并行派给子 agent，用来测委派本身的效果 |
| 角色与限额 | 默认三个角色（explorer / worker / reviewer），`max_depth=1`、`max_concurrent=4`、子 agent 最多 30 步 |
| 提示词版本 | v1 = 第一版；v2 = 根据第 3 节的发现修订后的 `SUBAGENT_SYSTEM_PROMPT`、`DELEGATION_NOTE` 与三个角色的描述 / 提示（代码中为当前版本） |
| 任务 | `multi`：`ma-survey-modules`（调研三个模块）、`ma-log-file-stats`（三个日志文件各算四个数）、`ma-fix-three-modules`（三个模块各一个 bug）、`ma-api-docs`（6 个模块各写一页 API 文档，v1 之后加入）、`ma-quick-lookup`（一次 grep 就能回答）、`ma-single-bugfix`（一个模块一个 bug）；长任务 `long-ledger-fix-suite`（11 个 bug）、`long-log-api-report`（16 个指标）、`long-ledger-format-money-migration`（跨 12 个文件的 API 迁移） |
| 重复 | multi 每组 k=3、长任务 k=2；同一轮的几个变体**同时开跑**，墙钟才可比 |
| 判定 | 全部程序化（答案正则、文件内容、隐藏测试），没有评委 |
| 花费 | 全部评测合计 $3.16 |

墙钟指"智能体时间"（各回合耗时之和，`latency`），不含 setup 和判定。

## 2. 成功率与总体成本

所有变体的成功率都很高：除了 API 文档任务里因 40 步预算耗尽导致的 2 次失败（v1 的 single 与 auto 各 1 次），其余全部通过（见数据附件）。所以本报告主要比较墙钟和成本。

| 轮次 | 指标 | single | auto | directed |
|---|---|---:|---:|---:|
| v1 multi（5 任务 × 3） | 平均成本 / 墙钟 P50 | $0.0041 / 10.2 s | +14% / -5% | +56% / +35% |
| v1 长任务（3 × 2） | 平均成本 / 墙钟 P50 | $0.0143 / 40.3 s | +26% / +28% | +179% / +42% |
| v2 multi（6 任务 × 3） | 平均成本 / 墙钟 P50 | $0.0136 / 12.0 s | +9% / -7% | +72% / +16% |
| v2 pro（2 任务 × 3） | 平均成本 / 墙钟 P50 | $0.0170 / 30.8 s | — | +0% / -9%（0 次委派） |
| 委派次数 | 有子 agent 的尝试 / 总尝试 | 0 / 48 | **1 / 42** | 10 / 41（flash）、0 / 6（pro） |

auto 与 single 的差别只有工具定义和说明（模型几乎不委派），差值可以看作"提供这个能力"的固定成本；v1 长任务 auto 的 +26% / +28% 里没有任何委派，属于两次重复的抽样波动。

## 3. 反面案例拆解（trace 时间线）

以下都来自 `uv run python -m evals.replay <run> <task> --attempt N`，子 agent 在时间线里是一条 `subagent ... -> done` 记录，带步数、用量和用过的工具。

**3.1 调研三个模块（v1 directed，29.4 s，单 agent 平均 11.9 s）**

```
+0.0s   step 1-2   list_dir / glob / shell           主 agent 先看了一圈
+1.9s   step 3     5.9 s：写三份任务说明，同一响应里三个 spawn_agent
+7.8s   explorer-1/2/3 并行：3～4 步、7.3～9.3 s        ← 并行确实发生
+17.1s  step 4-5   主 agent 把三个文件又读了一遍"核对"
+20.6s  step 6     8.9 s：写最终答案
```

单 agent 的做法是第 2 步并行读三个文件，第 3 步写答案。委派多出来的是写任务说明的 5.9 s、子 agent 的 9 s，以及核对的两步。

**3.2 日志指标长任务里的 reviewer（v1 directed，497.8 s，单 agent 平均 46.7 s）**：主 agent 前 23 步已经算出了全部指标，第 24 步派出 reviewer 核对。reviewer 只有只读工具，20 步里调了 39 次 grep、11 次 read_file，输出 6.8 万 token，耗时 404.7 s。之后主 agent 自己说"reviewer 只有只读工具"，又用 shell 补做了两项检查。根因有两条：一是角色描述没写"不能跑命令"，二是 v1 的说明里"Check what sub-agents report"鼓励了额外的核对。

**3.3 API 文档（v1 directed，299.5～691.8 s，单 agent 98～170 s）**：主 agent 先用 6 步读完 10 个文件，再用 45 s 写 6 份任务说明；6 个 worker 并行，每个 14～25 步、约 10 次 shell（逐个运行文档示例），各自又重读一遍模块；关键路径是最慢的 worker（141 s）。三次尝试里子 agent 的输出合计 8.5 万～28 万 token，单 agent 全程只有 1.9 万～3.2 万。

**3.4 v2 之后仍然存在的问题**（v2 directed `ma-api-docs` #2，327.6 s）：主 agent 仍然先读了 9 步才派活，6 个 worker 分两次响应派出（没有一次并行），收到报告后又做了 18 步核对和修补（约 70 s）。worker 的步数从 14～25 降到 7～19，输出从每个 1～2 万 token 降到 0.5～1.4 万。

## 4. v1 → v2：按发现修订提示词

| 发现 | 修订 |
|---|---|
| 主 agent 先读完所有文件再派活，子 agent 又重读一遍 | `DELEGATION_NOTE`："Delegate them early, before reading their files yourself" |
| 收到报告后重做核对 | "Rely on the reports for routine facts and spot-check only what is critical; do not redo the sub-agents' work" |
| 只读 reviewer 被派去做需要计算的核对 | explorer / reviewer 的描述写明 "cannot run commands"，提示里写明不能在大数据上计算 |
| worker 逐个运行文档示例 | worker："When you change code, run the relevant tests; for other files (docs, data, config) check only what the task asks" |
| 子 agent 先全局搜索，不从任务给出的路径开始 | `SUBAGENT_SYSTEM_PROMPT`："start from the files and paths the task names, put independent tool calls in one response, and stop once the task is done" |

效果（同一任务、directed、各自与同时跑的 single 对比）：

| 任务 | v1：directed vs single | v2：directed vs single |
|---|---|---|
| `ma-api-docs` 墙钟 | 550.6 s vs 146.1 s（+277%） | 272.0 s vs 214.6 s（+27%） |
| `ma-api-docs` 成本 | $0.345 vs $0.044（+680%） | $0.155 vs $0.062（+151%） |
| `ma-survey-modules` 墙钟 | +78% | +93%（3 次里只有 1 次委派，该次 36.2 s） |

v2 的 single 文档任务比 v1 慢（215 s vs 146 s），这是两轮之间 API 速度不同，所以只比较同一轮内的相对值。修订把 directed 文档任务的额外开销削掉了大半，但没有翻转结论。

## 5. 什么时候委派可能划算

把一次委派的墙钟拆开：主 agent 写任务说明（`T_spec`）+ max(各子 agent 的耗时) + 主 agent 汇总核对（`T_merge`）。单 agent 的耗时则约等于各部分串行工作之和，但其中的工具调用本来就能在一步里并行。所以只有当某个子任务需要的**串行模型步数**（不是工具调用数）远多于 `T_spec + T_merge` 时，委派才会胜出。在本评测里：

- deepseek-flash 每步 1～2 s，`ledger` 的模块只有 30～110 行，单 agent 读完全部材料只要 1～2 步；`T_spec + T_merge` 却有 10～70 s；
- 子 agent 从零开始，需要重读主 agent 已经读过的东西；
- 主 agent 的"认真"（先读后派、事后核对）在单 agent 模式下是优点，在委派模式下是重复劳动。

可以预期委派会胜出、但本评测没有覆盖的场景：

- 每个部分本身就要几十步的调查，比如大型代码库里的独立子系统；
- 全部材料超过一个上下文窗口，子 agent 各自装下自己那一份；
- 模型单步很慢，需要长推理；
- 用户明确要求并行调研，且接受额外成本。

这些需要更大的 fixture 才能测，留给阶段 7 的搜索场景（多路检索天然可以并行）。

## 6. 建议

1. **保持"提供但不鼓励"**：`spawn_agent` 默认开启。模型在不适合的任务上几乎不会用它，固定成本约 +10%；对成本敏感的部署可以用 `TRACECODE_AGENTS=off` 关掉。
2. **不要在 system prompt 里强制委派**：directed 在所有任务类型上都没有带来墙钟收益。
3. **核对型的委派要给对角色**：需要计算的核对应该交给 worker（能跑命令），或者主 agent 自己做；只读角色适合"读代码回答问题"。
4. **后续可以尝试的 harness 改进**（均未实现）：
   - 让 `spawn_agent` 的结果附带子 agent 读过的文件列表，帮助主 agent 判断哪些不必重读；
   - 在主 agent 已经读过大量材料后，降低委派的倾向；
   - 用更大的 fixture 重新衡量第 5 节列出的场景。

## 7. 复现

```bash
uv run python -m evals.runner --validate --tags multi
for v in single auto directed; do
  flag=""; [ $v = auto ] && flag="--agents"; [ $v = directed ] && flag="--agents directed"
  uv run python -m evals.runner --provider deepseek --tags multi -k 3 -j 4 $flag --run-id p6v2-$v &
done; wait
uv run python -m evals.report p6v2-single p6v2-auto p6v2-directed
uv run python -m evals.replay p6v2-directed ma-api-docs --attempt 2      # 看子 agent 在时间线里的位置
```
