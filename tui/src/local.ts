import {spawn, type ChildProcessWithoutNullStreams} from 'node:child_process';
import {existsSync} from 'node:fs';
import {join} from 'node:path';
import {createInterface} from 'node:readline';
import {CommandError, type Answer, type Client, type CommandResult, type Frame, type Opened, type Payload} from './client.js';

/** How to start the agent: `python -m tracecode --stdio`, run from the repository root so its `.env` applies. */
export interface AgentCommand { command: string; args: string[]; cwd: string; env?: NodeJS.ProcessEnv }

/** The interpreter for `root`: $TRACECODE_PYTHON, else the project's virtualenv, else `uv run`. */
export function agentCommand(root: string, workspace: string, extra: string[] = [], env = process.env): AgentCommand {
  const agent = ['-m', 'tracecode', '--stdio', '--workspace', workspace, ...extra];
  if (env.TRACECODE_PYTHON) return {command: env.TRACECODE_PYTHON, args: agent, cwd: root};
  const venv = process.platform === 'win32' ? join(root, '.venv', 'Scripts', 'python.exe') : join(root, '.venv', 'bin', 'python');
  if (existsSync(venv)) return {command: venv, args: agent, cwd: root};
  return {command: 'uv', args: ['run', '--quiet', '--project', root, 'python', ...agent], cwd: root};
}

interface Reply { type: 'reply'; id: number; ok: boolean; data?: Record<string, unknown>; error?: {type: string; message: string} }
interface Waiter { resolve: (reply: Reply) => void; reject: (error: Error) => void }

/** Frames of one turn, pushed by the reader and pulled by the UI. */
class FrameQueue {
  private frames: Frame[] = [];
  private wake?: () => void;
  ended = false;

  push(frame: Frame) { this.frames.push(frame); this.wake?.(); }
  end() { this.ended = true; this.wake?.(); }

  async *drain(): AsyncGenerator<Frame> {
    while (true) {
      while (this.frames.length) yield this.frames.shift()!;
      if (this.ended) return;
      await new Promise<void>(resolve => { this.wake = resolve; });
      this.wake = undefined;
    }
  }
}

/**
 * The agent as a child process speaking JSON lines (src/tracecode/adapters/stdio): no server, no port,
 * no API key. Events of the running turn go to its iterator; everything else to `onEvent`.
 */
export class LocalClient implements Client {
  readonly mode = 'local';
  onEvent?: (frame: Frame) => void;
  private child?: ChildProcessWithoutNullStreams;
  private nextId = 0;
  private waiting = new Map<number, Waiter>();
  private turnQueue?: FrameQueue;
  private stderr: string[] = [];
  private exited?: Error;
  /** The current session, resumed when the agent is restarted after a crash (if sessions are saved). */
  private session?: {id: string; saved: boolean};

  constructor(private spec: AgentCommand) {}

  /** The last lines the agent wrote to stderr (startup errors, tracebacks). */
  get errorTail() { return this.stderr.join('\n'); }

  get alive() { return !!this.child && !this.exited; }

  async open(signal: AbortSignal): Promise<Opened> {
    await this.close();
    this.stderr = []; this.exited = undefined;
    const resume = this.session?.saved ? ['--resume', this.session.id] : [];
    const child = spawn(this.spec.command, [...this.spec.args, ...resume], {
      cwd: this.spec.cwd, env: {...process.env, ...this.spec.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8'},
      stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true,
    });
    this.child = child;
    const ready = Promise.withResolvers<Opened>();
    createInterface({input: child.stderr, crlfDelay: Infinity}).on('line', line => {
      this.stderr.push(line);
      if (this.stderr.length > 40) this.stderr.shift();
    });
    createInterface({input: child.stdout, crlfDelay: Infinity}).on('line', line => {
      let message: {type?: string; [key: string]: unknown};
      try { message = JSON.parse(line); } catch { this.stderr.push(line); return; }
      switch (message.type) {
        case 'ready': {
          const {session, commands, type: _type, protocol: _protocol, ...info} = message as Record<string, unknown>;
          const opened = {info, session, commands} as Opened;
          this.session = {id: opened.session.id, saved: opened.info.saving !== false};
          ready.resolve(opened);
          break;
        }
        case 'fatal': ready.reject(new Error(String((message.error as {message?: string})?.message ?? '启动失败'))); break;
        case 'event': this.route({name: String(message.name), data: (message.data ?? {}) as Payload}); break;
        case 'reply': {
          const reply = message as unknown as Reply;
          this.waiting.get(reply.id)?.resolve(reply);
          this.waiting.delete(reply.id);
          break;
        }
      }
    });
    const gone = (error: Error) => {
      if (this.child !== child) return;
      this.exited = error;
      ready.reject(error);
      for (const waiter of this.waiting.values()) waiter.reject(error);
      this.waiting.clear();
      this.turnQueue?.end();
    };
    child.on('error', error => gone(new Error(`无法启动本地 agent（${this.spec.command}）：${error.message}`)));
    child.on('exit', (code, sig) => {
      const tail = this.errorTail.trim().split('\n').slice(-6).join('\n');
      gone(new Error(`本地 agent 已退出（${sig ?? `code ${code}`}）${tail ? '\n' + tail : ''}`));
    });
    child.stdin.on('error', () => {});  // EPIPE after the child exited; `exit` reports it
    const abort = () => ready.reject(signal.reason ?? new Error('aborted'));
    signal.addEventListener('abort', abort, {once: true});
    try {
      return await ready.promise;
    } finally {
      signal.removeEventListener('abort', abort);
    }
  }

  private route(frame: Frame) {
    if (this.turnQueue && !this.turnQueue.ended) this.turnQueue.push(frame);
    else this.onEvent?.(frame);
  }

  private send(op: string, fields: Record<string, unknown> = {}): Promise<Reply> {
    if (this.exited || !this.child) return Promise.reject(this.exited ?? new Error('本地 agent 未启动'));
    const id = ++this.nextId;
    const reply = new Promise<Reply>((resolve, reject) => this.waiting.set(id, {resolve, reject}));
    this.child.stdin.write(JSON.stringify({id, op, ...fields}) + '\n');
    return reply;
  }

  private async call(op: string, fields: Record<string, unknown> = {}) {
    const reply = await this.send(op, fields);
    if (!reply.ok) throw new CommandError(reply.error?.message ?? reply.error?.type ?? '请求失败');
    return reply.data ?? {};
  }

  async *turn(prompt: string, signal: AbortSignal): AsyncGenerator<Frame> {
    const queue = new FrameQueue();
    this.turnQueue = queue;
    const done = this.send('turn', {prompt}).then(reply => {
      if (!reply.ok && reply.error?.type !== 'cancelled')
        queue.push({name: 'error', data: {type: reply.error?.type, message: reply.error?.message}});
      queue.end();
    }, error => { queue.push({name: 'error', data: {type: 'exit', message: String(error.message ?? error)}}); queue.end(); });
    // Cancelling keeps reading: the agent closes unfinished calls and reports the outcome before its reply.
    const cancel = () => { void this.send('cancel').catch(() => {}); };
    signal.addEventListener('abort', cancel, {once: true});
    try {
      yield* queue.drain();
      await done;
    } finally {
      signal.removeEventListener('abort', cancel);
      if (this.turnQueue === queue) this.turnQueue = undefined;
    }
  }

  async answer(approvalId: string, answer: Answer) { await this.call('answer', {approval_id: approvalId, answer}); }

  async confirm(confirmId: string, yes: boolean) { await this.call('confirm', {confirm_id: confirmId, yes}); }

  async command(text: string): Promise<CommandResult> {
    const result = await this.call('command', {text}) as CommandResult;
    if (result.session && this.session) this.session = {...this.session, id: result.session.id};
    return result;
  }

  async cancel() { await this.call('cancel'); }

  /** End stdin: the agent cancels what runs, finishes background upkeep and exits; killed if it takes too long. */
  async close() {
    const child = this.child;
    if (!child || child.exitCode !== null || child.signalCode !== null) return;
    const exited = new Promise<void>(resolve => child.once('exit', () => resolve()));
    child.stdin.end();
    const timer = setTimeout(() => child.kill(), 5000);
    await exited;
    clearTimeout(timer);
  }
}
