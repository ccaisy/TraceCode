# 多 Agent 评测原始数据（阶段 6）

> 由 `uv run python -m evals.report ...` 生成，正文见 [multi_agent.md](multi_agent.md)。每组运行同时开始，墙钟可比。

## v1 提示词 · multi 任务集（5 个任务 × 3）

### Summary

| metric | `p6-multi-single` | `p6-multi-agents` | `p6-multi-directed` |
|---|---:|---:|---:|
| model | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high |
| tasks x attempts | 5 x 3 | 5 x 3 | 5 x 3 |
| **pass@1** | **100.0%** | **100.0% (+0.0pp)** | **100.0% (+0.0pp)** |
| pass@k (k=3) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| pass^k (k=3) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| avg steps | 6.6 | 7.1 (+7%) | 7.3 (+11%) |
| avg tokens in / out | 36.2k / 2.1k | 50.9k / 2.4k | 57.6k / 3.2k |
| cache hit rate | 86.3% | 89.9% | 86.8% |
| avg cost / attempt | $0.0041 | $0.0047 (+14%) | $0.0064 (+56%) |
| total cost (agent + judge) | $0.0621 + $0.0000 | $0.0711 + $0.0000 | $0.0967 + $0.0000 |
| latency P50 | 10.2s | 9.7s (-5%) | 13.8s (+35%) |
| latency P95 | 25.7s | 41.0s (+59%) | 31.3s (+22%) |
| TTFT P50 | 0.5s | 0.5s | 0.5s |
| tool error rate | 0.7% | 3.4% | 1.9% |
| peak prompt (avg of max per attempt) | 7.4k | 8.4k | 8.9k |
| compactions / attempt | 0.00 | 0.00 | 0.00 |
| attempts with a plan | 6.7% | 0.0% | 13.3% |
| reminders / attempt | 0.4 | 0.3 | 0.5 |
| offloaded outputs / attempt | 0.00 | 0.07 | 0.00 |
| sub-agents / attempt | 0.00 | 0.00 | 0.40 |
| sub-agents' share of cost | 0.0% | 0.0% | 20.0% |
| judge | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro |
| commit | d70f89a+dirty | d70f89a+dirty | d70f89a+dirty |

### Pass@1 by category

| category | tasks | `p6-multi-single` | `p6-multi-agents` | `p6-multi-directed` |
|---|---:|---:|---:|---:|
| bugfix | 2 | 100.0% | 100.0% | 100.0% |
| qa | 3 | 100.0% | 100.0% | 100.0% |

### Failure categories

No failed attempts.

### Tasks whose results differ

Every task has the same pass rate in all runs.

### Per task: latency and cost

Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: `p6-multi-single` | `p6-multi-agents` | `p6-multi-directed`

| task | run 1 | run 2 | run 3 |
|---|---|---|---|
| ma-fix-three-modules | 3/3, 9.6s, $0.0037, 6.3 steps | 3/3, 9.7s (+2%), $0.0041 (+11%), 6.3 steps | 3/3, 18.2s (+91%), $0.0084 (+129%), 8.3 steps (+1.0 sub) |
| ma-log-file-stats | 3/3, 24.6s, $0.0083, 8.7 steps | 3/3, 35.2s (+43%), $0.0118 (+42%), 12.7 steps | 3/3, 29.9s (+22%), $0.0098 (+19%), 11.0 steps |
| ma-quick-lookup | 3/3, 5.3s, $0.0015, 5.0 steps | 3/3, 4.5s (-15%), $0.0013 (-13%), 4.3 steps | 3/3, 5.6s (+6%), $0.0015 (+0%), 4.7 steps |
| ma-single-bugfix | 3/3, 10.5s, $0.0034, 7.7 steps | 3/3, 9.1s (-13%), $0.0027 (-22%), 6.3 steps | 3/3, 9.8s (-7%), $0.0033 (-2%), 7.0 steps |
| ma-survey-modules | 3/3, 11.9s, $0.0039, 5.3 steps | 3/3, 12.7s (+7%), $0.0039 (-1%), 5.7 steps | 3/3, 21.3s (+78%), $0.0092 (+136%), 5.7 steps (+1.0 sub) |

## v1 提示词 · 长任务（3 个 × 2）

### Summary

| metric | `p6-long-single` | `p6-long-auto` | `p6-long-directed` |
|---|---:|---:|---:|
| model | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high |
| tasks x attempts | 3 x 2 | 3 x 2 | 3 x 2 |
| **pass@1** | **100.0%** | **100.0% (+0.0pp)** | **100.0% (+0.0pp)** |
| pass@k (k=2) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| pass^k (k=2) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| avg steps | 19.7 | 19.2 (-3%) | 20.3 (+3%) |
| avg tokens in / out | 273.0k / 7.0k | 315.5k / 9.0k | 488.7k / 22.0k |
| cache hit rate | 94.7% | 94.4% | 92.7% |
| avg cost / attempt | $0.0143 | $0.0179 (+26%) | $0.0398 (+179%) |
| total cost (agent + judge) | $0.0857 + $0.0000 | $0.1075 + $0.0000 | $0.2389 + $0.0000 |
| latency P50 | 40.3s | 51.5s (+28%) | 57.3s (+42%) |
| latency P95 | 53.7s | 59.1s (+10%) | 400.9s (+646%) |
| TTFT P50 | 0.6s | 0.6s | 0.5s |
| tool error rate | 3.9% | 2.5% | 3.1% |
| peak prompt (avg of max per attempt) | 21.1k | 26.7k | 32.3k |
| compactions / attempt | 0.00 | 0.00 | 0.00 |
| attempts with a plan | 100.0% | 100.0% | 100.0% |
| reminders / attempt | 1.3 | 1.3 | 1.3 |
| offloaded outputs / attempt | 0.67 | 0.83 | 0.83 |
| sub-agents / attempt | 0.00 | 0.00 | 0.33 |
| sub-agents' share of cost | 0.0% | 0.0% | 54.6% |
| judge | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro |
| commit | d70f89a+dirty | d70f89a+dirty | d70f89a+dirty |

### Pass@1 by category

| category | tasks | `p6-long-single` | `p6-long-auto` | `p6-long-directed` |
|---|---:|---:|---:|---:|
| bugfix | 1 | 100.0% | 100.0% | 100.0% |
| qa | 1 | 100.0% | 100.0% | 100.0% |
| refactor | 1 | 100.0% | 100.0% | 100.0% |

### Failure categories

No failed attempts.

### Tasks whose results differ

Every task has the same pass rate in all runs.

### Per task: latency and cost

Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: `p6-long-single` | `p6-long-auto` | `p6-long-directed`

| task | run 1 | run 2 | run 3 |
|---|---|---|---|
| long-ledger-fix-suite | 2/2, 44.1s, $0.0174, 21.0 steps | 2/2, 47.9s (+9%), $0.0195 (+12%), 18.0 steps | 2/2, 73.4s (+66%), $0.0275 (+59%), 15.5 steps (+0.5 sub) |
| long-ledger-format-money-migration | 2/2, 35.8s, $0.0109, 20.5 steps | 2/2, 52.8s (+48%), $0.0181 (+66%), 21.5 steps | 2/2, 48.5s (+36%), $0.0151 (+39%), 24.0 steps |
| long-log-api-report | 2/2, 46.7s, $0.0146, 17.5 steps | 2/2, 48.3s (+3%), $0.0162 (+11%), 18.0 steps | 2/2, 273.7s (+486%), $0.0768 (+426%), 21.5 steps (+0.5 sub) |

## v1 提示词 · ma-api-docs（× 3）

### Summary

| metric | `p6-docs-single` | `p6-docs-auto` | `p6-docs-directed` |
|---|---:|---:|---:|
| model | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high |
| tasks x attempts | 1 x 3 | 1 x 3 | 1 x 3 |
| **pass@1** | **66.7%** | **66.7% (+0.0pp)** | **100.0% (+33.3pp)** |
| pass@k (k=3) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| pass^k (k=3) | 0.0% | 0.0% (+0.0pp) | 100.0% (+100.0pp) |
| avg steps | 36.7 | 40.0 (+9%) | 33.3 (-9%) |
| avg tokens in / out | 937.1k / 27.3k | 1607.6k / 43.3k | 5337.1k / 213.7k |
| cache hit rate | 97.8% | 97.9% | 96.4% |
| avg cost / attempt | $0.0444 | $0.0717 (+62%) | $0.3458 (+679%) |
| total cost (agent + judge) | $0.1331 + $0.0000 | $0.2150 + $0.0000 | $1.04 + $0.0000 |
| latency P50 | 169.4s | 222.9s (+32%) | 660.6s (+290%) |
| latency P95 | 170.3s | 277.8s (+63%) | 688.6s (+304%) |
| TTFT P50 | 0.6s | 0.9s | 0.6s |
| tool error rate | 2.8% | 7.5% | 4.3% |
| peak prompt (avg of max per attempt) | 45.4k | 60.5k | 82.1k |
| compactions / attempt | 0.00 | 0.00 | 0.33 |
| attempts with a plan | 100.0% | 100.0% | 100.0% |
| reminders / attempt | 4.3 | 5.7 | 4.3 |
| offloaded outputs / attempt | 0.67 | 0.67 | 2.00 |
| sub-agents / attempt | 0.00 | 0.33 | 6.67 |
| sub-agents' share of cost | 0.0% | 13.7% | 82.0% |
| judge | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro |
| commit | d70f89a+dirty | d70f89a+dirty | d70f89a+dirty |

### Pass@1 by category

| category | tasks | `p6-docs-single` | `p6-docs-auto` | `p6-docs-directed` |
|---|---:|---:|---:|---:|
| edit | 1 | 66.7% | 66.7% | 100.0% |

### Failure categories

| failure | `p6-docs-single` | `p6-docs-auto` | `p6-docs-directed` |
|---|---:|---:|---:|
| budget_exhausted | 1 | 1 | 0 |

### Tasks whose results differ

| task | category | `p6-docs-single` | `p6-docs-auto` | `p6-docs-directed` |
|---|---|---:|---:|---:|
| ma-api-docs | edit | 2/3 | 2/3 | 3/3 |

### Per task: latency and cost

Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: `p6-docs-single` | `p6-docs-auto` | `p6-docs-directed`

| task | run 1 | run 2 | run 3 |
|---|---|---|---|
| ma-api-docs | 2/3, 146.1s, $0.0444, 36.7 steps | 2/3, 232.4s (+59%), $0.0717 (+62%), 40.0 steps (+0.3 sub) | 3/3, 550.6s (+277%), $0.3458 (+679%), 33.3 steps (+6.7 sub) |

## v2 提示词 · multi 任务集（6 个任务 × 3；directed 的 ma-api-docs 只有 2 次，第 3 次因会话中断丢失）

### Summary

| metric | `p6v2-single` | `p6v2-auto` | `p6v2-directed` |
|---|---:|---:|---:|
| model | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high | deepseek:deepseek-flash@high |
| tasks x attempts | 6 x 3 | 6 x 3 | 6 x 3 |
| **pass@1** | **100.0%** | **100.0% (+0.0pp)** | **100.0% (+0.0pp)** |
| pass@k (k=3) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| pass^k (k=3) | 100.0% | 100.0% (+0.0pp) | 100.0% (+0.0pp) |
| avg steps | 11.9 | 11.6 (-2%) | 9.8 (-17%) |
| avg tokens in / out | 255.9k / 8.2k | 296.9k / 8.7k | 332.8k / 13.0k |
| cache hit rate | 97.0% | 97.0% | 94.0% |
| avg cost / attempt | $0.0136 | $0.0148 (+9%) | $0.0235 (+72%) |
| total cost (agent + judge) | $0.2453 + $0.0000 | $0.2673 + $0.0000 | $0.3992 + $0.0000 |
| latency P50 | 12.0s | 11.2s (-7%) | 13.9s (+16%) |
| latency P95 | 217.8s | 213.8s (-2%) | 238.6s (+10%) |
| TTFT P50 | 0.5s | 0.5s | 0.5s |
| tool error rate | 1.7% | 3.2% | 1.5% |
| peak prompt (avg of max per attempt) | 16.2k | 17.5k | 16.3k |
| compactions / attempt | 0.00 | 0.00 | 0.00 |
| attempts with a plan | 22.2% | 22.2% | 23.5% |
| reminders / attempt | 1.2 | 1.2 | 0.8 |
| offloaded outputs / attempt | 0.06 | 0.33 | 0.00 |
| sub-agents / attempt | 0.00 | 0.00 | 0.94 |
| sub-agents' share of cost | 0.0% | 0.0% | 56.2% |
| judge | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro |
| commit | d70f89a+dirty | d70f89a+dirty | d70f89a+dirty |

### Pass@1 by category

| category | tasks | `p6v2-single` | `p6v2-auto` | `p6v2-directed` |
|---|---:|---:|---:|---:|
| bugfix | 2 | 100.0% | 100.0% | 100.0% |
| edit | 1 | 100.0% | 100.0% | 100.0% |
| qa | 3 | 100.0% | 100.0% | 100.0% |

### Failure categories

No failed attempts.

### Tasks whose results differ

Every task has the same pass rate in all runs.

### Per task: latency and cost

Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: `p6v2-single` | `p6v2-auto` | `p6v2-directed`

| task | run 1 | run 2 | run 3 |
|---|---|---|---|
| ma-api-docs | 3/3, 214.6s, $0.0617, 39.7 steps | 3/3, 230.5s (+7%), $0.0676 (+10%), 38.7 steps | 2/2, 272.0s (+27%), $0.1548 (+151%), 32.5 steps (+6.5 sub) |
| ma-fix-three-modules | 3/3, 11.3s, $0.0042, 6.7 steps | 3/3, 9.7s (-14%), $0.0039 (-7%), 6.0 steps | 3/3, 15.4s (+36%), $0.0053 (+26%), 9.0 steps |
| ma-log-file-stats | 3/3, 20.9s, $0.0077, 8.3 steps | 3/3, 24.7s (+18%), $0.0088 (+15%), 9.3 steps | 3/3, 30.3s (+45%), $0.0105 (+36%), 9.3 steps |
| ma-quick-lookup | 3/3, 4.2s, $0.0013, 4.3 steps | 3/3, 3.7s (-12%), $0.0010 (-22%), 4.0 steps | 3/3, 6.1s (+46%), $0.0017 (+32%), 4.7 steps |
| ma-single-bugfix | 3/3, 9.0s, $0.0031, 7.0 steps | 3/3, 8.3s (-8%), $0.0028 (-12%), 6.7 steps | 3/3, 7.5s (-16%), $0.0025 (-20%), 6.0 steps |
| ma-survey-modules | 3/3, 11.5s, $0.0037, 5.3 steps | 3/3, 13.9s (+20%), $0.0050 (+34%), 5.0 steps | 3/3, 22.2s (+93%), $0.0098 (+164%), 5.0 steps (+1.0 sub) |

## v2 提示词 · deepseek-v4-pro（2 个任务 × 3）

### Summary

| metric | `p6v2-pro-single` | `p6v2-pro-directed` |
|---|---:|---:|
| model | deepseek:deepseek-v4-pro@high | deepseek:deepseek-v4-pro@high |
| tasks x attempts | 2 x 3 | 2 x 3 |
| **pass@1** | **100.0%** | **100.0% (+0.0pp)** |
| pass@k (k=3) | 100.0% | 100.0% (+0.0pp) |
| pass^k (k=3) | 100.0% | 100.0% (+0.0pp) |
| avg steps | 4.8 | 4.3 (-10%) |
| avg tokens in / out | 23.7k / 2.3k | 23.7k / 2.1k |
| cache hit rate | 77.3% | 74.9% |
| avg cost / attempt | $0.0170 | $0.0171 (+0%) |
| total cost (agent + judge) | $0.1022 + $0.0000 | $0.1024 + $0.0000 |
| latency P50 | 30.8s | 28.0s (-9%) |
| latency P95 | 49.8s | 44.2s (-11%) |
| TTFT P50 | 1.0s | 1.8s |
| tool error rate | 5.8% | 3.7% |
| peak prompt (avg of max per attempt) | 6.8k | 7.7k |
| compactions / attempt | 0.00 | 0.00 |
| attempts with a plan | 33.3% | 0.0% |
| reminders / attempt | 0.0 | 0.0 |
| offloaded outputs / attempt | 0.00 | 0.00 |
| sub-agents / attempt | 0.00 | 0.00 |
| sub-agents' share of cost | 0.0% | 0.0% |
| judge | deepseek:deepseek-v4-pro | deepseek:deepseek-v4-pro |
| commit | d70f89a+dirty | d70f89a+dirty |

### Pass@1 by category

| category | tasks | `p6v2-pro-single` | `p6v2-pro-directed` |
|---|---:|---:|---:|
| bugfix | 1 | 100.0% | 100.0% |
| qa | 1 | 100.0% | 100.0% |

### Failure categories

No failed attempts.

### Tasks whose results differ

Every task has the same pass rate in all runs.

### Per task: latency and cost

Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: `p6v2-pro-single` | `p6v2-pro-directed`

| task | run 1 | run 2 |
|---|---|---|
| ma-fix-three-modules | 3/3, 23.4s, $0.0160, 6.3 steps | 3/3, 20.8s (-11%), $0.0147 (-8%), 5.0 steps |
| ma-survey-modules | 3/3, 43.9s, $0.0180, 3.3 steps | 3/3, 40.0s (-9%), $0.0195 (+8%), 3.7 steps |

