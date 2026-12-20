# TraceCode

TraceCode 是一个用 Python 编写的命令行编程助手。你可以让它解释项目、修复报错或补充测试。它会读取工作区里的文件、修改代码并运行命令，终端会显示每一步调用的工具和执行结果。

## 快速开始

需要 Python 3.12 或更高版本和 [uv](https://docs.astral.sh/uv/)。在仓库根目录安装依赖：

```bash
uv sync --locked
```

默认使用 DeepSeek。在当前目录新建 `.env`，写入 `DEEPSEEK_API_KEY=你的密钥`，然后试着让它读一遍这个项目：

```bash
uv run tracecode -p "只读代码，找出命令行入口，解释一次请求如何调用工具。"
```

去掉 `-p` 就能连续对话。默认工作区是当前目录，也可以指定另一个项目：

```bash
uv run tracecode --workspace ../my-project
uv run tracecode --workspace ../my-project --resume
```

第二条命令会恢复该工作区最近的会话。切换到 Claude 时，设置 `ANTHROPIC_API_KEY`，运行 `uv run tracecode --provider anthropic`。两种服务都可以通过 `--model` 指定模型名。

## 常用操作

| 交互命令 | 用途 |
| --- | --- |
| `/context` | 查看当前对话占用了多少上下文 |
| `/compact` | 将较早的对话和工具结果整理成摘要 |
| `/memory` | 查看跨会话保存的偏好和项目约定 |
| `/stats` | 查看耗时、Token 用量和缓存命中情况 |

在本地运行时，命令可能直接在主机上执行。建议先在测试项目里试用，并在批准操作前检查命令和文件路径。

## 代码结构

- [domain](src/tracecode/domain) 定义消息、会话和工具权限规则。
- [application](src/tracecode/application) 实现 Agent 主循环，处理工具调用和上下文压缩。会话以 JSONL 保存，长期记忆存入 SQLite。
- [adapters](src/tracecode/adapters) 对接 Claude、DeepSeek、文件系统和终端。HTTP 服务使用 FastAPI 和 SSE，支持 Redis 会话锁和 Docker 命令沙箱。

## 测试与评测

```bash
uv run pytest -q                              # 本地测试
uv run python -m evals.runner --validate      # 用参考解检查评测任务
```

使用真实模型执行核心任务集会产生 API 费用：

```bash
uv run python -m evals.runner --provider deepseek --tags core
```

[架构说明](docs/architecture.md) · [使用与测试指南](docs/testing-guide.md) · [评测报告](docs/reports/)
