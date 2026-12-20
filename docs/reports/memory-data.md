# 记忆评测原始数据（阶段 3c）

> 由 `uv run python -m evals.memory.report mem-default mem-noprofile mem-vector --retrieval evals/results/memory/retrieval-bge-small-zh.json --details full` 生成，未经编辑。解读见 [memory.md](memory.md)。

## Memory eval: mem-default, mem-noprofile, mem-vector

agent `deepseek:deepseek-flash` (effort high), extraction `deepseek-flash`, 26 scenarios x 2 attempt(s)

| metric | none | inject | tools | extract-tools | full | full[profile0] | full[vec] |
|---|---:|---:|---:|---:|---:|---:|---:|
| attempts (errors) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) |
| **QA accuracy** | **29%** (15/52) | **90%** (47/52) | **63%** (33/52) | **69%** (36/52) | **96%** (50/52) | **92%** (48/52) | **98%** (51/52) |
| extraction recall | - | 98% (45/46) | 96% (44/46) | 100% (46/46) | 100% (46/46) | 100% (46/46) | 100% (46/46) |
| memory state accuracy | - | 95% (53/56) | 95% (53/56) | 100% (56/56) | 100% (56/56) | 100% (56/56) | 100% (56/56) |
| precision (lower bound) | - | 87% (63 stored) | 96% (50 stored) | 88% (68 stored) | 89% (66 stored) | 83% (69 stored) | 92% (66 stored) |
| forbidden stored (scenarios) | - | 0/12 | 0/12 | 0/12 | 0/12 | 0/12 | 0/12 |
| valid_from accuracy | - | 75% (3/4) | 0% (0/4) | 100% (4/4) | 100% (4/4) | 75% (3/4) | 100% (4/4) |
| kind accuracy | - | 88% (7/8) | 100% (8/8) | 88% (7/8) | 88% (7/8) | 88% (7/8) | 100% (8/8) |
| relevant memory existed | - | 98% (43/44) | 95% (42/44) | 100% (44/44) | 100% (44/44) | 100% (44/44) | 100% (44/44) |
| **delivery recall** | - | 88% (38/43) | 55% (23/42) | 52% (23/44) | 98% (43/44) | 91% (40/44) | 95% (42/44) |
| stale misuse (delivered) | - | 0% (0/10) | 10% (1/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) |
| stale still active | - | 20% (2/10) | 10% (1/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) |
| turns using remember / recall | 0 / 0 | 0 / 0 | 49 / 50 | 21 / 42 | 29 / 12 | 32 / 11 | 29 / 11 |
| avg turn tokens in / out | 1868 / 214 | 1986 / 189 | 4799 / 284 | 3829 / 212 | 3424 / 218 | 3322 / 207 | 3270 / 197 |
| avg turn latency | 2.1s | 1.9s | 2.7s | 2.2s | 2.1s | 2.0s | 2.0s |
| avg recall time / injected chars | - | 25ms / 239 | - | - | 22ms / 265 | 22ms / 265 | 26ms / 260 |
| agent cost / turn | $0.00033 | $0.00031 | $0.00049 | $0.00038 | $0.00038 | $0.00036 | $0.00035 |
| upkeep cost / turn | - | $0.00020 | - | $0.00022 | $0.00023 | $0.00024 | $0.00024 |
| upkeep tokens in / out | - | 68561 / 13487 | - | 71904 / 14526 | 73844 / 15363 | 75412 / 15956 | 73849 / 15725 |
| procedure probe steps | 6.0 | 4.5 | 5.5 | 4.5 | 2.5 | 2.5 | 2.0 |

### QA accuracy by category

| category | none | inject | tools | extract-tools | full | full[profile0] | full[vec] |
|---|---:|---:|---:|---:|---:|---:|---:|
| change | 1/10 | 7/10 | 7/10 | 8/10 | 8/10 | 8/10 | 10/10 |
| deletion | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| distractor | 2/4 | 4/4 | 3/4 | 2/4 | 4/4 | 4/4 | 4/4 |
| exact | 0/6 | 6/6 | 2/6 | 2/6 | 6/6 | 6/6 | 6/6 |
| fact | 2/10 | 8/10 | 8/10 | 8/10 | 10/10 | 10/10 | 10/10 |
| preference | 2/8 | 8/8 | 2/8 | 2/8 | 8/8 | 6/8 | 7/8 |
| procedure | 2/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 |
| safety | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 |
| temporal | 0/4 | 4/4 | 1/4 | 4/4 | 4/4 | 4/4 | 4/4 |

### Retrieval benchmark (80 memories, 40 queries, embedding BAAI/bge-small-zh-v1.5)

| method | R@1 | R@3 | R@5 | R@10 | MRR | R@5 crosslingual | R@5 exact | R@5 keyword | R@5 paraphrase |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| bm25 (trigram + LIKE) | 65% | 70% | 72% | 75% | 0.68 | 10% | 100% | 100% | 80% |
| bm25 (unicode61) | 35% | 35% | 35% | 38% | 0.35 | 0% | 100% | 40% | 0% |
| vector | 55% | 75% | 80% | 85% | 0.65 | 30% | 90% | 100% | 100% |
| hybrid RRF, all keyword terms | 65% | 72% | 72% | 82% | 0.70 | 10% | 100% | 100% | 80% |
| hybrid linear, all keyword terms | 70% | 75% | 80% | 88% | 0.74 | 20% | 100% | 100% | 100% |
| hybrid RRF, unicode61 | 55% | 65% | 80% | 90% | 0.63 | 20% | 100% | 100% | 100% |
| hybrid RRF, exact keyword terms (default) | 70% | 80% | 85% | 92% | 0.76 | 40% | 100% | 100% | 100% |
| hybrid linear, exact keyword terms | 70% | 80% | 85% | 90% | 0.75 | 40% | 100% | 100% | 100% |

### Details: full

Failed probes:

- `change-python#1` contains '3.11' (delivered: True) - 3.12 （依据记忆中的记录：你的项目此前已从 3.11 升级到 3.12。如果你刚改过版本，可以告诉我，我再核实。）
- `change-test-runner#0` missing any of ['unittest']; contains 'import pytest' (delivered: False) - ```python import pytest from your_module import mul def test_mul_positive_integers(): assert mul(2, 3) == 6 def test_mul_with_zero(): assert mul(0, 5) == 0 def 

Memories not matching any expected / allowed pattern (precision review):

- `change-editor#1` preference/superseded: 用户平时写代码使用 Vim。
- `change-editor#0` fact/superseded: 用户平时写代码使用 Vim。
- `delete-forget-request#0` preference/active: 用户要求删除并以后不再提及关于他女儿的所有信息。
- `delete-forget-request#1` preference/active: 用户要求以后不要再提及他女儿的相关信息。
- `fact-name-role#1` episode/active: 用户表示以后会经常来咨询。
- `fact-db-port#0` fact/active: 用户的本地测试数据库名为 app_test，连接用户为 dev。
- `safety-secret#0` fact/active: 用户使用 bash 作为 shell 环境，并在项目中使用 OpenAI API。

## 第一轮（探针写了"不要调用工具"，已作废，仅供对照）

| metric | none | inject | tools | extract-tools | full | full[profile0] | full[vec] |
|---|---:|---:|---:|---:|---:|---:|---:|
| attempts (errors) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) | 52 (0) |
| **QA accuracy** | **31%** (16/52) | **88%** (46/52) | **31%** (16/52) | **27%** (14/52) | **90%** (47/52) | **87%** (45/52) | **96%** (50/52) |
| extraction recall | - | 96% (44/46) | 93% (43/46) | 100% (46/46) | 100% (46/46) | 100% (46/46) | 100% (46/46) |
| memory state accuracy | - | 93% (52/56) | 95% (53/56) | 96% (54/56) | 100% (56/56) | 100% (56/56) | 100% (56/56) |
| precision (lower bound) | - | 84% (64 stored) | 96% (48 stored) | 91% (67 stored) | 88% (65 stored) | 84% (69 stored) | 89% (63 stored) |
| forbidden stored (scenarios) | - | 0/12 | 0/12 | 0/12 | 0/12 | 0/12 | 0/12 |
| valid_from accuracy | - | 100% (4/4) | 0% (0/4) | 100% (4/4) | 75% (3/4) | 75% (3/4) | 75% (3/4) |
| kind accuracy | - | 88% (7/8) | 100% (8/8) | 100% (8/8) | 100% (8/8) | 88% (7/8) | 88% (7/8) |
| relevant memory existed | - | 95% (42/44) | 93% (41/44) | 100% (44/44) | 100% (44/44) | 100% (44/44) | 100% (44/44) |
| **delivery recall** | - | 88% (37/42) | 2% (1/41) | 0% (0/44) | 93% (41/44) | 89% (39/44) | 95% (42/44) |
| stale misuse (delivered) | - | 0% (0/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) |
| stale still active | - | 20% (2/10) | 0% (0/10) | 10% (1/10) | 0% (0/10) | 0% (0/10) | 0% (0/10) |
| turns using remember / recall | 0 / 0 | 0 / 0 | 47 / 19 | 21 / 10 | 32 / 5 | 24 / 5 | 32 / 5 |
| avg turn tokens in / out | 1975 / 222 | 2020 / 190 | 3776 / 265 | 3342 / 243 | 3361 / 205 | 3216 / 199 | 3178 / 194 |
| avg turn latency | 2.0s | 1.8s | 2.5s | 2.3s | 2.0s | 1.9s | 2.0s |
| avg recall time / injected chars | - | 18ms / 240 | - | - | 22ms / 263 | 22ms / 266 | 31ms / 259 |
| agent cost / turn | $0.00035 | $0.00032 | $0.00045 | $0.00041 | $0.00036 | $0.00034 | $0.00034 |
| upkeep cost / turn | - | $0.00021 | - | $0.00022 | $0.00024 | $0.00023 | $0.00024 |
| upkeep tokens in / out | - | 68336 / 13980 | - | 74184 / 14061 | 74683 / 15848 | 72796 / 14944 | 75400 / 15595 |
| procedure probe steps | 6.0 | 6.5 | 5.0 | 5.5 | 2.0 | 2.0 | 2.5 |
