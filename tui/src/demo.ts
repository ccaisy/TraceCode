import {setTimeout as pause} from 'node:timers/promises';
import {CommandError, type Answer, type Call, type Client, type Frame, type Opened} from './client.js';

export const sample = '帮我检查会话恢复的测试';

/** A scripted agent: reads two files, asks to run the tests, reports. No model, no network. */
export class DemoClient implements Client {
  readonly mode = 'demo';
  onEvent?: (frame: Frame) => void;
  private shellAllowed = false;
  private pending?: {id: string; resolve: (answer: Answer) => void};

  async open(): Promise<Opened> {
    return {info: {workspace: '~/projects/TraceCode', model: 'demo', provider: '离线演示', context_window: 128_000},
      session: {id: 'demo0000', messages: []}, commands: []};
  }

  async *turn(_prompt: string, signal: AbortSignal): AsyncGenerator<Frame> {
    const wait = (ms: number) => pause(ms, undefined, {signal});
    for (const text of ['我先找出会话恢复的入口，', '再跑对应的测试。']) {
      await wait(180);
      yield {name: 'text_delta', data: {text}};
    }
    for (const path of ['src/tracecode/application/conversation.py', 'tests/service/test_conversation.py']) {
      const call = {id: path, name: 'read_file', input: {path}};
      yield {name: 'tool_call_started', data: {call}};
      await wait(300);
      yield {name: 'tool_call_finished', data: {call, output: {content: `1\t"""${path}"""\n2\t...`}, latency_ms: 12}};
    }
    const call: Call = {id: 'shell', name: 'shell', input: {command: 'pytest -q tests/service/test_conversation.py'}};
    const id = 'preview-approval';
    let answer: Answer = 'allow_always';
    if (!this.shellAllowed) {
      const decision = new Promise<Answer>(resolve => { this.pending = {id, resolve}; });
      const cancel = () => this.pending?.resolve('deny');
      signal.addEventListener('abort', cancel, {once: true});
      try {
        signal.throwIfAborted();
        yield {name: 'approval_required', data: {call, approval_id: id}};
        answer = await decision;
        signal.throwIfAborted();
        this.shellAllowed = answer === 'allow_always';
        yield {name: 'approval_closed', data: {approval_id: id, answer}};
      } finally {
        signal.removeEventListener('abort', cancel);
        this.pending = undefined;
      }
    }
    if (answer !== 'deny') {
      yield {name: 'tool_call_started', data: {call}};
      await wait(550);
      const output = ['............                                   [100%]', '3 passed in 0.42s'].join('\n');
      yield {name: 'tool_call_finished', data: {call, output: {content: output}, latency_ms: 540}};
      yield {name: 'text_delta', data: {text: '\n\n## 测试结果\n演示中的 **3 项测试**均已通过。\n\n```text\n3 passed in 0.42s\n```'}};
    } else {
      yield {name: 'tool_call_denied', data: {call, reason: '你拒绝了这次执行'}};
      yield {name: 'text_delta', data: {text: '已跳过测试命令。'}};
    }
    yield {name: 'turn_finished', data: {outcome: 'done', steps: 3, latency_ms: 1840,
      usage: {input_tokens: 5120, output_tokens: 230, cache_read_tokens: 4096}}};
  }

  async answer(id: string, answer: Answer) {
    if (id !== this.pending?.id) throw new Error('审批已结束');
    this.pending.resolve(answer);
  }

  async command(text: string): Promise<never> { throw new CommandError(`演示模式不支持 ${text.split(' ')[0]}`); }

  async close() {}
}
