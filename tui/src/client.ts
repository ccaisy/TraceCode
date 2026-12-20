import {EventSourceParserStream} from 'eventsource-parser/stream';

export interface ServerInfo {
  workspace?: string | null; model?: string; provider?: string; shell?: string;
  context_window?: number | null; memory?: boolean; agents?: string[]; saving?: boolean;
}
export interface Call { id: string; name: string; input: Record<string, unknown> }
export interface Usage { input_tokens?: number; output_tokens?: number; cache_read_tokens?: number; cache_write_tokens?: number }
export interface Payload {
  text?: string; call?: Call; call_id?: string; name?: string; approval_id?: string;
  output?: {content: string; is_error?: boolean}; agent?: string; role?: string; event?: Payload;
  outcome?: string; detail?: string; reason?: string; message?: string; error?: string; type?: string;
  steps?: number; latency_ms?: number; partial_output?: boolean; answer?: string; by?: string;
  usage?: Usage; attempt?: number; max_retries?: number; delay_s?: number;
  tokens_before?: number; tokens_after?: number; summarized?: number; kept?: number;
  source?: string; item_ids?: string[]; confirm_id?: string; question?: string; effect?: string;
}
export interface Frame { name: string; data: Payload }
export type Answer = 'allow_once' | 'deny' | 'allow_always';

/** A stored message as the agent returns it (persistence codec format, vendor data stripped). */
export interface StoredBlock {
  type: string; text?: string; id?: string; name?: string; input?: Record<string, unknown> | null;
  call_id?: string; content?: string; is_error?: boolean;
}
export interface StoredMessage { role: 'user' | 'assistant'; blocks: StoredBlock[] }
export interface SessionState { id: string; messages: StoredMessage[] }
export interface Opened { info: ServerInfo; session: SessionState; commands: string[] }
export interface CommandResult { text?: string; session?: SessionState }

export interface Client {
  readonly mode: 'local' | 'remote' | 'demo';
  /** False once the agent is gone (the local process exited): the next `open` restarts it. */
  readonly alive?: boolean;
  /** Frames that arrive outside a turn: background notices, a command's events, confirm questions. */
  onEvent?: (frame: Frame) => void;
  open(signal: AbortSignal): Promise<Opened>;
  /** One turn's frames. Aborting `signal` cancels the turn; the iterator may still deliver its last frames. */
  turn(prompt: string, signal: AbortSignal): AsyncIterable<Frame>;
  answer(approvalId: string, answer: Answer, signal: AbortSignal): Promise<void>;
  command(text: string, signal: AbortSignal): Promise<CommandResult>;
  confirm?(confirmId: string, yes: boolean): Promise<void>;
  /** Stop the running command (turns are cancelled through their signal). */
  cancel?(): Promise<void>;
  close(): Promise<void>;
}

export class CommandError extends Error {}

/** The HTTP service (`tracecode.server`): SSE turns, remote approvals. */
export class HttpClient implements Client {
  readonly mode = 'remote';
  onEvent?: (frame: Frame) => void;
  private session = '';

  constructor(private url: string, private key: string) {}

  private async request(path: string, signal: AbortSignal, method = 'GET', body?: unknown) {
    const response = await fetch(this.url.replace(/\/$/, '') + path, {
      method, signal, redirect: 'error',
      headers: {Authorization: `Bearer ${this.key}`, 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      const fault = await response.json().catch(() => ({}));
      throw new Error(`HTTP ${response.status} · ${typeof fault.detail === 'string' ? fault.detail : response.statusText}`);
    }
    return response;
  }

  private async newSession(signal: AbortSignal): Promise<SessionState> {
    const {id} = await (await this.request('/sessions', signal, 'POST')).json();
    if (typeof id !== 'string' || !id) throw new Error('服务未返回会话 ID');
    this.session = id;
    return {id, messages: []};
  }

  async open(signal: AbortSignal): Promise<Opened> {
    const info: ServerInfo = await (await this.request('/info', signal)).json();
    return {info, session: await this.newSession(signal), commands: ['help', 'new', 'resume', 'sessions']};
  }

  async *turn(prompt: string, signal: AbortSignal): AsyncGenerator<Frame> {
    const response = await this.request(`/sessions/${encodeURIComponent(this.session)}/turns`, signal, 'POST', {prompt});
    if (!response.body || !response.headers.get('content-type')?.startsWith('text/event-stream'))
      throw new Error('服务未返回 SSE 事件流');
    const stream = response.body.pipeThrough(new TextDecoderStream()).pipeThrough(new EventSourceParserStream());
    const reader = stream.getReader();
    let finished = false;
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        const name = value.event ?? '';
        if (name === 'turn_finished' || name === 'error') finished = true;
        yield {name, data: JSON.parse(value.data)};
      }
      if (!finished) throw new Error('连接提前关闭，本轮结果尚未确认');
    } finally {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  async answer(id: string, answer: Answer, signal: AbortSignal) {
    await this.request(`/approvals/${encodeURIComponent(id)}`, signal, 'POST', {answer});
  }

  async command(text: string, signal: AbortSignal): Promise<CommandResult> {
    const [name, ...rest] = text.slice(1).split(/\s+/);
    const arg = rest.join(' ').trim();
    if (name === 'new') return {text: '（新会话）', session: await this.newSession(signal)};
    if (name === 'sessions') {
      const rows: {id: string; title?: string; message_count?: number; updated_at?: string}[] =
        await (await this.request('/sessions', signal)).json();
      return {text: rows.length ? rows.map(s => `${s.id === this.session ? '*' : ' '} ${s.id}  ${(s.updated_at ?? '').slice(0, 16).replace('T', ' ')}  ${s.message_count ?? 0} 条  ${s.title ?? ''}`).join('\n') : '（没有已保存的会话）'};
    }
    if (name === 'resume') {
      if (!arg) throw new CommandError('用法：/resume <完整会话 ID>（见 /sessions）');
      const state: SessionState = await (await this.request(`/sessions/${encodeURIComponent(arg)}`, signal)).json();
      this.session = state.id;
      return {text: `（已恢复会话 ${state.id.slice(0, 8)}）`, session: state};
    }
    throw new CommandError(`远程模式不支持 /${name}`);
  }

  async close() {}
}
