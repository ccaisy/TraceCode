#!/usr/bin/env node
import {existsSync, realpathSync} from 'node:fs';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {App} from './app.js';
import {HttpClient, type Client} from './client.js';
import {DemoClient, sample} from './demo.js';
import {LocalClient, agentCommand} from './local.js';

const USAGE = `用法：npm start -- [选项] [agent 参数...]

  默认以当前目录为工作区、在本机运行 agent（python -m tracecode --stdio）：不需要服务器，
  模型 API key 照常从仓库根目录的 .env 读取。
  其余参数原样交给 agent，例如 --provider anthropic、--model M、--resume [ID]、--no-memory。

  --url URL       连接 HTTP 服务（tracecode.server），API key 取自 --api-key 或 TRACECODE_API_KEY
  --api-key KEY   与 --url 一起使用
  --inline        在主屏幕渲染（保留终端滚动历史），默认使用备用屏幕
  --demo          离线演示，不启动 agent
  -h, --help      显示本帮助

  环境变量：TRACECODE_PYTHON 指定解释器（默认 <仓库>/.venv/bin/python，否则 uv run）`;

/** tui/dist/main.js -> the repository root (holds pyproject.toml and .env). */
function repositoryRoot() {
  const root = process.env.TRACECODE_ROOT ?? resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
  return existsSync(join(root, 'pyproject.toml')) ? root : undefined;
}

interface Options { url?: string; key?: string; inline: boolean; demo: boolean; help: boolean; agent: string[] }

/** Where the user started us: npm runs scripts from the package directory but records the caller's in INIT_CWD. */
export function invocationDir(env = process.env) { return env.INIT_CWD ?? process.cwd(); }

export function parseArgs(argv: string[], cwd = invocationDir()): Options {
  const options: Options = {inline: false, demo: false, help: false, agent: []};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    const value = () => {
      const [, inline] = arg.split(/=(.*)/s);
      if (inline !== undefined) return inline;
      if (i + 1 >= argv.length) throw new Error(`${arg} 需要一个值`);
      return argv[++i];
    };
    if (arg === '--url' || arg.startsWith('--url=')) options.url = value();
    else if (arg === '--api-key' || arg.startsWith('--api-key=')) options.key = value();
    else if (arg === '--inline') options.inline = true;
    else if (arg === '--demo') options.demo = true;
    else if (arg === '-h' || arg === '--help') options.help = true;
    // The agent runs from the repository root: a relative workspace means the user's directory.
    else if (arg === '--workspace' || arg.startsWith('--workspace=')) options.agent.push('--workspace', resolve(cwd, value()));
    else options.agent.push(arg);
  }
  return options;
}

async function main() {
  let options: Options;
  try {
    options = parseArgs(process.argv.slice(2));
  } catch (error) {
    console.error(`${(error as Error).message}\n\n${USAGE}`);
    return 2;
  }
  if (options.help) { console.log(USAGE); return 0; }
  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    console.error('请在交互终端中启动 TraceCode TUI。');
    return 1;
  }
  let client: Client;
  if (options.demo) client = new DemoClient();
  else if (options.url) {
    const key = options.key ?? process.env.TRACECODE_API_KEY;
    if (!key) { console.error('连接服务需要 API key：--api-key 或 TRACECODE_API_KEY。'); return 2; }
    client = new HttpClient(options.url, key);
  } else {
    const root = repositoryRoot();
    if (!root) { console.error('找不到 TraceCode 仓库根目录（pyproject.toml），可用 TRACECODE_ROOT 指定。'); return 2; }
    client = new LocalClient(agentCommand(root, invocationDir(), options.agent));
  }
  const app = new App({client, inline: options.inline, draft: options.demo ? sample : undefined});
  await app.run();
  return 0;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === realpathSync(process.argv[1])) process.exit(await main());
