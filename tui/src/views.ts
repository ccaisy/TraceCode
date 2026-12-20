import {
  Box, Container, Markdown, MouseRegion, Spacer, Text, matchesKey, stripTerminalSequences, truncateToWidth,
  visibleWidth, wrapTextWithAnsi, type Component, type TuiMouseEvent, type TuiMouseEventResult,
} from '@earendil-works/pi-tui';
import type {Answer, Call, ServerInfo, Usage} from './client.js';
import {bg, bold, fg, inverse, markdownTheme} from './theme.js';
import {outcomeLabel, type Item, type SummaryItem, type ToolItem} from './transcript.js';

/** Text from the model or a tool, safe to draw: terminal sequences and control characters removed. */
export function clean(text: string): string {
  return stripTerminalSequences(text).replace(/\r\n?/g, '\n').replace(/\t/g, '    ')
    .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, '');
}

export function compact(n = 0): string {
  return n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : n >= 10_000 ? `${Math.round(n / 1000)}k`
    : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

export function shortPath(path: string, home = process.env.HOME ?? process.env.USERPROFILE): string {
  return home && (path === home || path.startsWith(home + '/')) ? '~' + path.slice(home.length) : path;
}

/** Lay out `left` and `right` on one line, the right part dropped first when there is no room. */
function spread(left: string, right: string, width: number): string {
  const gap = width - visibleWidth(left) - visibleWidth(right);
  if (right && gap >= 2) return left + ' '.repeat(gap) + right;
  return truncateToWidth(left, width, '…');
}

export interface ViewContext {
  expanded: boolean;
  isExpanded(callId: string): boolean;
  toggle(callId: string): void;
}

export interface ItemView extends Component {
  /** Show `item` (same kind). False: the caller replaces this view. */
  update(item: Item, ctx: ViewContext): boolean;
}

// OSC 133 prompt zones: Ctrl+Up / Ctrl+Down in the viewport jump between user messages.
const ZONE_START = '\x1b]133;A\x07';
const ZONE_END = '\x1b]133;B\x07\x1b]133;C\x07';

class UserView extends Container implements ItemView {
  private text = '';
  private markdown = new Markdown('', 1, 1, markdownTheme, {color: fg('text'), bgColor: bg('userBg')},
    {preserveOrderedListMarkers: true, preserveBackslashEscapes: true});
  private zoned?: {source: readonly string[]; lines: string[]};

  constructor() { super(); this.addChild(new Spacer(1)); this.addChild(this.markdown); }

  update(item: Item) {
    if (item.kind !== 'user') return false;
    if (item.text !== this.text) { this.text = item.text; this.markdown.setText(clean(item.text)); }
    return true;
  }

  override render(width: number): readonly string[] {
    const lines = super.render(width);
    if (lines.length < 2) return lines;
    if (this.zoned?.source !== lines) {
      const out = [...lines];
      out[1] = ZONE_START + out[1];
      out[out.length - 1] = ZONE_END + out[out.length - 1];
      this.zoned = {source: lines, lines: out};
    }
    return this.zoned.lines;
  }
}

class AssistantView extends Container implements ItemView {
  private text = '';
  private markdown = new Markdown('', 1, 0, markdownTheme);

  constructor() { super(); this.addChild(new Spacer(1)); this.addChild(this.markdown); }

  update(item: Item) {
    if (item.kind !== 'assistant') return false;
    if (item.text !== this.text) { this.text = item.text; this.markdown.setText(clean(item.text)); }
    return true;
  }
}

const toolLabels: Record<string, string> = {
  read_file: '读取', list_dir: '列出', grep: '搜索', glob: '查找', shell: '命令', edit_file: '编辑',
  write_file: '写入', todo_write: '计划', spawn_agent: '子代理',
};
const quietTools = new Set(['read_file', 'list_dir', 'grep', 'glob']);
const statusIcon: Record<ToolItem['status'], string> = {
  waiting: fg('warning')('◇'), running: fg('accent')('●'), done: fg('success')('✓'), failed: fg('error')('✗'),
  denied: fg('error')('⊘'), stopped: fg('dim')('·'),
};
const statusText: Partial<Record<ToolItem['status'], string>> = {
  waiting: '等待审批', running: '执行中', denied: '已拒绝', stopped: '未执行',
};
const statusBg: Record<ToolItem['status'], (s: string) => string> = {
  waiting: bg('toolWaitingBg'), running: bg('toolPendingBg'), done: bg('toolSuccessBg'), failed: bg('toolErrorBg'),
  denied: bg('toolErrorBg'), stopped: bg('toolPendingBg'),
};
const PREVIEW = 6;
const MAX_EXPANDED = 400;

export function toolTarget(call: Call): string {
  const args = call.input ?? {};
  for (const key of ['command', 'path', 'pattern', 'role', 'query']) {
    if (typeof args[key] === 'string') return args[key] as string;
  }
  if (call.name === 'todo_write' && Array.isArray(args.items)) return `${args.items.length} 项`;
  const first = Object.values(args).find(v => typeof v === 'string');
  return typeof first === 'string' ? first : '';
}

class ToolView extends Container implements ItemView {
  private item?: ToolItem;
  private open = false;
  private box = new Box(1, 0);
  private title = new Text('', 0, 0);
  private body = new Text('', 0, 0);

  constructor(private ctx: ViewContext) {
    super();
    this.addChild(new Spacer(1));
    this.box.addChild(this.title);
    this.box.addChild(this.body);
    this.addChild(new MouseRegion(this.box, event => {
      if (event.type !== 'click' || event.button !== 'left' || !this.item) return undefined;
      this.ctx.toggle(this.item.call.id);
      return {handled: true};
    }));
  }

  update(item: Item, ctx: ViewContext) {
    if (item.kind !== 'tool') return false;
    const open = ctx.expanded || ctx.isExpanded(item.call.id);
    if (item === this.item && open === this.open) return true;
    this.item = item; this.open = open;
    const {call, status} = item;
    const label = toolLabels[call.name] ?? call.name;
    const target = clean(toolTarget(call)).split('\n')[0];
    const extra = [item.agent && fg('violet')(item.agent), statusText[status] && fg('muted')(statusText[status]!),
      item.latency_ms != null && status !== 'running' && fg('dim')(`${(item.latency_ms / 1000).toFixed(1)}s`)]
      .filter(Boolean).join(fg('dim')(' · '));
    const output = clean(item.output).replace(/\n+$/, '');
    const lines = output ? output.split('\n') : [];
    const quiet = quietTools.has(call.name) && status === 'done';
    const size = quiet && lines.length ? fg('dim')(` ${lines.length} 行`) : '';
    this.title.setText(`${statusIcon[status]} ${bold(label)} ${fg('muted')(target)}${size}${extra ? '  ' + extra : ''}`);
    let shown: string[] = [];
    let hidden = 0;
    if (open) {
      shown = lines.slice(0, MAX_EXPANDED);
      hidden = lines.length - shown.length;
    } else if (!quiet && status !== 'waiting' && lines.length) {
      // Command results end with what matters (test summaries); other outputs start with it.
      shown = call.name === 'shell' && status === 'done' ? lines.slice(-PREVIEW) : lines.slice(0, PREVIEW);
      hidden = lines.length - shown.length;
    }
    const more = hidden > 0 ? `\n${fg('dim')(`… 还有 ${hidden} 行${open ? '' : ' · Ctrl+O 或点击展开'}`)}` : '';
    this.body.setText(shown.length ? shown.map(line => fg('muted')(line)).join('\n') + more : '');
    this.box.setBgFn(statusBg[status]);
    this.box.invalidate();
    return true;
  }
}

/** Consecutive files read by one agent, folded into one line. */
class ReadGroupView extends Container implements ItemView {
  private line = new Text('', 1, 0);
  constructor() { super(); this.addChild(new Spacer(1)); this.addChild(this.line); }
  update(): boolean { return false; }
  set(count: number, agent: string) {
    this.line.setText(`${fg('success')('✓')} ${fg('muted')(`${agent ? agent + ' · ' : ''}已读取 ${count} 个文件 · Ctrl+O 展开`)}`);
  }
}

class NoteView extends Text implements ItemView {
  private shown?: string;
  constructor() { super('', 1, 0); }
  update(item: Item) {
    if (item.kind !== 'note' && item.kind !== 'error') return false;
    const text = item.kind === 'error' ? fg('error')(`✗ ${clean(item.text)}`) : fg('dim')(`· ${clean(item.text)}`);
    if (text !== this.shown) { this.shown = text; this.setText(text); }
    return true;
  }
}

class SummaryView extends Container implements ItemView {
  private item?: SummaryItem;
  private line = new Text('', 1, 0);
  constructor() { super(); this.addChild(new Spacer(1)); this.addChild(this.line); }
  update(item: Item) {
    if (item.kind !== 'summary') return false;
    if (item === this.item) return true;
    this.item = item;
    const ok = item.outcome === 'done';
    const parts = [outcomeLabel(item.outcome)];
    if (item.detail) parts.push(clean(item.detail));
    if (item.steps != null) parts.push(`${item.steps} 步`);
    if (item.latency_ms != null) parts.push(`${(item.latency_ms / 1000).toFixed(1)} s`);
    if (item.usage) parts.push(`↑${compact(item.usage.input_tokens)} ↓${compact(item.usage.output_tokens)}`);
    this.line.setText(`${ok ? fg('success')('✓') : fg('warning')('!')} ${fg('dim')(parts.join(' · '))}`);
    return true;
  }
}

class OutputView extends Container implements ItemView {
  private item?: Item;
  private text = new Text('', 1, 0, bg('outputBg'));
  constructor() { super(); this.addChild(new Spacer(1)); this.addChild(this.text); }
  update(item: Item) {
    if (item.kind !== 'output') return false;
    if (item !== this.item) {
      this.item = item;
      this.text.setText(`${fg('accent')(item.command)}\n${fg('muted')(clean(item.text))}`);
    }
    return true;
  }
}

function newView(item: Item, ctx: ViewContext): ItemView {
  switch (item.kind) {
    case 'user': return new UserView();
    case 'assistant': return new AssistantView();
    case 'tool': return new ToolView(ctx);
    case 'summary': return new SummaryView();
    case 'output': return new OutputView();
    default: return new NoteView();
  }
}

type Entry = {item: Item} | {group: number; agent: string; first: ToolItem};

/** Group runs of finished read_file calls unless expanded; hide tools waiting for approval (the panel shows them). */
export function entries(items: readonly Item[], ctx: ViewContext): Entry[] {
  const out: Entry[] = [];
  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    if (item.kind === 'tool' && item.approval) continue;
    if (item.kind === 'tool' && !ctx.expanded && item.status === 'done' && item.call.name === 'read_file') {
      let end = i + 1;
      while (end < items.length) {
        const next = items[end];
        if (next.kind !== 'tool' || next.call.name !== 'read_file' || next.agent !== item.agent || next.status !== 'done') break;
        end++;
      }
      if (end - i > 1) {
        out.push({group: end - i, agent: item.agent, first: item});
        i = end - 1;
        continue;
      }
    }
    out.push({item});
  }
  return out;
}

/** The conversation. Views are kept by position and updated in place, so streaming text re-renders one item. */
export class TranscriptView extends Container {
  private views: ItemView[] = [];

  sync(items: readonly Item[], ctx: ViewContext) {
    const next: ItemView[] = [];
    entries(items, ctx).forEach((entry, i) => {
      let view = this.views[i];
      if ('group' in entry) {
        const group = view instanceof ReadGroupView ? view : new ReadGroupView();
        group.set(entry.group, entry.agent);
        next.push(group);
        return;
      }
      if (!view || view instanceof ReadGroupView || !view.update(entry.item, ctx)) {
        view = newView(entry.item, ctx);
        view.update(entry.item, ctx);
      }
      next.push(view);
    });
    this.views = next;
    if (next.length !== this.children.length || next.some((view, i) => view !== this.children[i])) this.children = [...next];
  }
}

const LOGO = bg('accent')(fg('userBg')(bold(' TC ')));

/** Top of the transcript: name, model, workspace and the keys (scrolls away like any message). */
export class HeaderView implements Component {
  private cache?: {width: number; lines: string[]};
  constructor(private info: () => {model: string; workspace: string; mode: string; error?: string}) {}
  invalidate() { this.cache = undefined; }
  render(width: number): string[] {
    if (this.cache?.width === width) return this.cache.lines;
    const {model, workspace, mode, error} = this.info();
    const keys = ['Enter 发送 · Shift+Enter 换行 · / 命令 · Tab 补全路径 · Esc 中断',
      'Ctrl+O 展开输出 · PgUp/PgDn 回看 · Ctrl+Shift+F 搜索 · Ctrl+C 退出'];
    const lines = [
      '',
      ` ${LOGO} ${bold('TraceCode')} ${fg('dim')(mode)}${model ? fg('muted')(' · ' + model) : ''}`,
      ` ${fg('muted')(shortPath(workspace))}`,
      ...keys.flatMap(line => wrapTextWithAnsi(fg('dim')(line), Math.max(10, width - 2))).map(line => ' ' + line),
      ...(error ? ['', ...wrapTextWithAnsi(fg('error')(error), Math.max(10, width - 2)).map(line => ' ' + line)] : []),
    ].map(line => truncateToWidth(line, width, ''));
    this.cache = {width, lines};
    return lines;
  }
}

export interface FooterState {
  info: ServerInfo; session: string; mode: string; total: Usage; context: number; queued: number; scrolled: boolean;
}

/** Bottom bar: workspace and session; tokens and context use; provider and model. */
export class FooterView implements Component {
  constructor(private state: () => FooterState) {}
  invalidate() {}
  render(width: number): string[] {
    const {info, session, mode, total, context, queued} = this.state();
    const where = fg('dim')(` ${shortPath(info.workspace ?? '服务端工作区')}${session ? ' · ' + session.slice(0, 8) : ''}`);
    const model = fg('dim')(`${[info.provider, info.model].filter(Boolean).join(' · ') || mode} `);
    const window = info.context_window ?? 0;
    const usage = [
      total.input_tokens || total.output_tokens ? `↑${compact(total.input_tokens)} ↓${compact(total.output_tokens)}` : '',
      total.input_tokens && total.cache_read_tokens ? `缓存 ${Math.round(100 * total.cache_read_tokens / total.input_tokens)}%` : '',
      context && window ? `上下文 ${Math.round(100 * context / window)}%/${compact(window)}` : '',
      queued ? fg('warning')(`排队 ${queued}`) : '',
    ].filter(Boolean).join('  ');
    return [spread(where, model, width), truncateToWidth(fg('dim')(' ' + usage), width, '')];
  }
}

const approvalChoices: {answer: Answer; label: string; key: string}[] = [
  {answer: 'allow_once', label: '允许一次', key: 'y'},
  {answer: 'allow_always', label: '本会话始终允许', key: 'a'},
  {answer: 'deny', label: '拒绝', key: 'n'},
];

/** Base for the bottom dialogs: a top rule, a title, scrollable details, choices and a hint line. */
abstract class Dialog implements Component {
  protected selected = 0;
  protected offset = 0;
  protected busy = false;
  protected fault = '';
  private height = 0;
  constructor(protected maxRows: () => number) {}
  invalidate() {}
  protected abstract title(): string;
  protected abstract details(width: number): string[];
  protected abstract choices(): string[];
  protected abstract hint(): string;
  protected abstract choose(index: number): void;
  protected abstract cancel(): void;
  protected shortcut(_data: string): number { return -1; }

  setBusy(busy: boolean, fault = '') { this.busy = busy; this.fault = fault; }

  render(width: number): string[] {
    const inner = Math.max(10, width - 4);
    const details = this.details(inner);
    const room = Math.max(1, this.maxRows() - 5);
    this.height = Math.min(room, details.length);
    this.offset = Math.max(0, Math.min(this.offset, details.length - this.height));
    const visible = details.slice(this.offset, this.offset + this.height);
    const scroll = details.length > this.height
      ? fg('dim')(` ↑↓ ${this.offset + 1}–${this.offset + visible.length}/${details.length}`) : '';
    const choices = this.choices().map((label, i) => i === this.selected
      ? inverse(bold(fg('accent')(` ${label} `))) : fg('muted')(` ${label} `)).join(' ');
    const hint = this.fault ? fg('error')(this.fault) : fg('dim')(this.busy ? '正在提交…' : this.hint());
    return [
      fg('warning')('─'.repeat(width)),
      truncateToWidth(` ${this.title()}${scroll}`, width, '…'),
      ...visible.map(line => truncateToWidth('   ' + line, width, '')),
      '',
      truncateToWidth(` ${choices}`, width, ''),
      truncateToWidth(` ${hint}`, width, '…'),
    ];
  }

  handleInput(data: string) {
    if (this.busy) return;
    const count = this.choices().length;
    const key = this.shortcut(data);
    if (key >= 0) { this.selected = key; this.choose(key); return; }
    if (matchesKey(data, 'left') || matchesKey(data, 'shift+tab')) this.selected = (this.selected + count - 1) % count;
    else if (matchesKey(data, 'right') || matchesKey(data, 'tab')) this.selected = (this.selected + 1) % count;
    else if (matchesKey(data, 'up')) this.offset = Math.max(0, this.offset - 1);
    else if (matchesKey(data, 'down')) this.offset++;
    else if (matchesKey(data, 'pageUp')) this.offset = Math.max(0, this.offset - this.height);
    else if (matchesKey(data, 'pageDown')) this.offset += this.height;
    else if (matchesKey(data, 'enter')) this.choose(this.selected);
    else if (matchesKey(data, 'escape')) this.cancel();
  }

  handleMouse(event: TuiMouseEvent): TuiMouseEventResult | undefined {
    if (event.type === 'wheel' && event.wheelDelta) {
      this.offset = Math.max(0, this.offset + Math.sign(event.wheelDelta));
      return {handled: true};
    }
    return event.type === 'press' || event.type === 'click' ? {handled: true} : undefined;
  }
}

export class ApprovalPanel extends Dialog {
  constructor(private call: Call, private workspace: string, maxRows: () => number,
              private onAnswer: (answer: Answer) => void) { super(maxRows); }

  protected title() { return bold(fg('warning')(`需要审批 · ${toolLabels[this.call.name] ?? ''} ${this.call.name}`)); }

  /** The whole input, so the user sees exactly what runs: a plain shell command as is, anything else as JSON. */
  protected details(width: number) {
    const args = this.call.input ?? {};
    const simple = this.call.name === 'shell' && Object.keys(args).length === 1 && typeof args.command === 'string'
      && !/[\p{Cc}\p{Cf}]/u.test(args.command);
    const text = simple ? '$ ' + args.command : JSON.stringify(args, null, 2)
      .replace(/[\p{Cf}]/gu, ch => '\\u{' + ch.codePointAt(0)!.toString(16) + '}');
    const lines = [fg('dim')(`工作目录 ${shortPath(this.workspace)}`)];
    for (const line of clean(text).split('\n')) lines.push(...wrapTextWithAnsi(line, width).map(l => fg('text')(l)));
    return lines;
  }

  protected choices() { return approvalChoices.map(c => `${c.label} (${c.key})`); }
  protected hint() { return '← → 选择 · Enter 确认 · Esc 拒绝 · Ctrl+C 中断本轮'; }
  protected choose(index: number) { this.onAnswer(approvalChoices[index].answer); }
  protected cancel() { this.selected = 2; this.onAnswer('deny'); }
  protected override shortcut(data: string) { return approvalChoices.findIndex(c => data === c.key); }
}

export class ConfirmPanel extends Dialog {
  constructor(private question: string, maxRows: () => number, private onAnswer: (yes: boolean) => void) {
    super(maxRows);
    this.selected = 1;  // destructive questions default to "no"
  }
  protected title() { return bold(fg('warning')('请确认')); }
  protected details(width: number) { return wrapTextWithAnsi(clean(this.question), width); }
  protected choices() { return ['是 (y)', '否 (n)']; }
  protected hint() { return '← → 选择 · Enter 确认 · Esc 取消'; }
  protected choose(index: number) { this.onAnswer(index === 0); }
  protected cancel() { this.onAnswer(false); }
  protected override shortcut(data: string) { return data === 'y' ? 0 : data === 'n' ? 1 : -1; }
}
