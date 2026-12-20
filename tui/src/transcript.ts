import type {Call, Frame, StoredMessage, Usage} from './client.js';

export type ToolStatus = 'waiting' | 'running' | 'done' | 'failed' | 'denied' | 'stopped';
export interface ToolItem {
  kind: 'tool'; call: Call; status: ToolStatus; agent: string; output: string; approval?: string;
  latency_ms?: number;
}
export interface SummaryItem { kind: 'summary'; outcome: string; detail?: string; steps?: number; latency_ms?: number; usage?: Usage }
export type Item = ToolItem | SummaryItem
  | {kind: 'user'; text: string}
  | {kind: 'assistant' | 'note' | 'error'; text: string}
  | {kind: 'output'; command: string; text: string};

/** Items are immutable: a changed item is a new object, so views can cache by identity. */
export function closeTools(items: Item[]): Item[] {
  return items.map(item => item.kind === 'tool' && ['running', 'waiting'].includes(item.status)
    ? {...item, status: 'stopped', approval: undefined} : item);
}

export function applyFrame(items: Item[], frame: Frame, agent = ''): Item[] {
  const {name, data} = frame;
  const last = items.at(-1);
  switch (name) {
    case 'text_delta':
      if (!data.text) return items;
      return last?.kind === 'assistant'
        ? [...items.slice(0, -1), {kind: 'assistant', text: last.text + data.text}]
        : [...items, {kind: 'assistant', text: data.text}];
    case 'approval_closed':
      return items.map(item => item.kind === 'tool' && item.approval === data.approval_id
        ? {...item, approval: undefined, status: data.answer === 'deny' ? 'denied' : 'running',
          output: data.reason === 'timeout' ? '审批已超时' : item.output} : item);
    case 'approval_required':
    case 'tool_call_started':
    case 'tool_call_finished':
    case 'tool_call_invalid':
    case 'tool_call_denied': {
      const call = data.call ?? {id: data.call_id ?? '', name: data.name ?? '?', input: {}};
      if (!call.id) return items;
      const boundary = items.findLastIndex(item => item.kind === 'user');
      const index = items.findLastIndex((item, i) => i > boundary && item.kind === 'tool'
        && item.call.id === call.id && (item.agent === agent || (agent && !item.agent)));
      let status: ToolStatus = 'running';
      if (name === 'approval_required') status = 'waiting';
      if (name === 'tool_call_finished') status = data.output?.is_error ? 'failed' : 'done';
      if (name === 'tool_call_invalid') status = 'failed';
      if (name === 'tool_call_denied') status = 'denied';
      const previous = index < 0 ? undefined : items[index] as ToolItem;
      // A denied call keeps the answer's context; a started call keeps the approval's output (e.g. a timeout).
      const output = data.output?.content ?? data.reason ?? data.error ?? previous?.output ?? '';
      const next: ToolItem = {kind: 'tool', call: previous && name !== 'approval_required' ? previous.call : call,
        agent: previous?.agent || agent, status, approval: data.approval_id, output, latency_ms: data.latency_ms};
      return index < 0 ? [...items, next] : items.with(index, next);
    }
    case 'subagent_event':
      if (data.name?.startsWith('tool_call_') && data.event)
        return applyFrame(items, {name: data.name, data: data.event}, data.agent);
      if (data.name === 'turn_started')
        return [...items, {kind: 'note', text: `↳ 子代理 ${data.agent}（${data.role ?? '?'}）开始`}];
      if (data.name === 'turn_finished')
        return [...items, {kind: 'note', text: `↳ 子代理 ${data.agent} · ${outcomeLabel(data.event?.outcome)} · ${data.event?.steps ?? 0} 步`}];
      if (data.name === 'notice' && data.event?.message)
        return [...items, {kind: 'note', text: `[${data.agent}] ${data.event.message}`}];
      return items;
    case 'model_retrying': {
      const previous = data.partial_output && last?.kind === 'assistant' ? items.slice(0, -1) : items;
      return [...previous, {kind: 'note', text: `模型出错，正在重试（${data.attempt ?? '?'}/${data.max_retries ?? '?'}）：${data.error ?? ''}`}];
    }
    case 'compaction_started':
      return [...items, {kind: 'note', text: `正在压缩上下文（约 ${(data.tokens_before ?? 0).toLocaleString()} tokens）…`}];
    case 'context_compacted':
      return [...items, data.error ? {kind: 'error', text: `上下文压缩失败：${data.error}`}
        : {kind: 'note', text: `已压缩：${data.summarized ?? 0} 条消息并入摘要，保留 ${data.kept ?? 0} 条 · 约 ${(data.tokens_before ?? 0).toLocaleString()} → ${(data.tokens_after ?? 0).toLocaleString()} tokens`}];
    case 'context_injected':
      if (data.error) return [...items, {kind: 'note', text: `${data.source} 失败：${data.error}`}];
      if (data.item_ids?.length) return [...items, {kind: 'note', text: `召回 ${data.item_ids.length} 条记忆`}];
      return items;
    case 'notice': return [...items, {kind: 'note', text: data.message ?? ''}];
    case 'error': return [...closeTools(items), {kind: 'error', text: data.message ?? '服务异常'}];
    case 'turn_finished':
      return [...closeTools(items), {kind: 'summary', outcome: data.outcome ?? '', detail: data.detail || undefined,
        steps: data.steps, latency_ms: data.latency_ms, usage: data.usage}];
    default: return items;
  }
}

const outcomes: Record<string, string> = {done: '完成', cancelled: '已中止', error: '出错', budget_exhausted: '步数用尽',
  max_tokens: '输出超长', context_overflow: '上下文超限', refusal: '模型拒绝'};
export function outcomeLabel(outcome?: string) { return outcomes[outcome ?? ''] ?? outcome ?? '结束'; }

/** Items for a stored session (resume). The first text of a user message without tool results is the prompt;
 * other user text (memories, reminders) was added by the harness and is not shown. */
export function historyItems(messages: StoredMessage[]): Item[] {
  const results = new Map(messages.flatMap(m => m.blocks)
    .filter(b => b.type === 'tool_result').map(b => [b.call_id, b]));
  const items: Item[] = [];
  for (const message of messages) {
    if (message.role === 'user') {
      if (message.blocks.some(b => b.type === 'tool_result')) continue;
      const prompt = message.blocks.find(b => b.type === 'text');
      if (prompt?.text) items.push({kind: 'user', text: prompt.text});
      continue;
    }
    for (const block of message.blocks) {
      if (block.type === 'text' && block.text) {
        const last = items.at(-1);
        if (last?.kind === 'assistant') items[items.length - 1] = {kind: 'assistant', text: last.text + '\n\n' + block.text};
        else items.push({kind: 'assistant', text: block.text});
      } else if (block.type === 'tool_call') {
        const result = results.get(block.id);
        items.push({kind: 'tool', agent: '', call: {id: block.id ?? '', name: block.name ?? '?', input: block.input ?? {}},
          status: !result ? 'stopped' : result.is_error ? 'failed' : 'done', output: result?.content ?? ''});
      }
    }
  }
  return items;
}
