import {
  CombinedAutocompleteProvider, Container, Editor, Loader, ProcessTerminal, ScrollView, Text, TuiAltScreen,
  TuiMainScreen, VStack, isViewportTUI, matchesKey, type AutocompleteProvider, type Component, type SlashCommand,
  type Terminal, type TUI,
} from '@earendil-works/pi-tui';
import type {Answer, Client, Frame, ServerInfo, Usage} from './client.js';
import {bg, editorTheme, fg} from './theme.js';
import {applyFrame, closeTools, historyItems, type Item, type ToolItem} from './transcript.js';
import {
  ApprovalPanel, ConfirmPanel, FooterView, HeaderView, TranscriptView, clean, toolTarget, type ViewContext,
} from './views.js';

const COMMANDS: SlashCommand[] = [
  {name: 'help', description: '命令与快捷键'},
  {name: 'new', description: '开始新会话'},
  {name: 'sessions', description: '列出已保存的会话'},
  {name: 'resume', description: '恢复已保存的会话', argumentHint: '<会话 ID>'},
  {name: 'context', description: '上下文窗口用量'},
  {name: 'compact', description: '立即压缩较早的消息'},
  {name: 'plan', description: '当前任务计划'},
  {name: 'stats', description: '本会话的延迟、token 与费用', argumentHint: '[-v]'},
  {name: 'memory', description: '管理长期记忆（/memory help）', argumentHint: '[list|forget|clear|help]'},
  {name: 'exit', description: '退出'},
];

const HELP = [
  '命令：' + COMMANDS.map(c => `/${c.name}${c.argumentHint ? ' ' + c.argumentHint : ''}  ${c.description}`).join('\n      '),
  '',
  '按键：Enter 发送 · Shift+Enter / Ctrl+J 换行 · ↑↓ 历史 · Tab 补全路径 · Esc 中断本轮',
  '      Ctrl+O 展开/折叠工具输出（或点击工具块） · PgUp/PgDn、滚轮 回看 · Ctrl+↑↓ 跳到上/下一条提问',
  '      Ctrl+Shift+F 搜索 · 拖选复制 · Ctrl+C 中断 / 清空输入 / 连按两次退出 · Ctrl+D 空输入时退出',
  '      运行中提交的消息会排队，本轮结束后依次发送。',
].join('\n');

export interface AppOptions {
  client: Client;
  terminal?: Terminal;
  /** Render in the main screen (terminal scrollback) instead of the alternate screen. */
  inline?: boolean;
  draft?: string;
}

type Dialog = {kind: 'approval'; id: string; panel: ApprovalPanel} | {kind: 'confirm'; id: string; panel: ConfirmPanel};

export class App {
  readonly tui: TUI;
  private client: Client;
  private items: Item[] = [];
  private expanded = false;
  private openCalls = new Set<string>();
  private info: ServerInfo = {};
  private session = '';
  private commands = new Set(['help', 'exit']);
  private opened = false;
  private connecting = false;
  private connectError = '';
  private busy: 'turn' | 'command' | null = null;
  private turn?: AbortController;
  private queue: string[] = [];
  private total: Usage = {};
  private context = 0;
  private dialog?: Dialog;
  private lastCtrlC = 0;
  private finished = Promise.withResolvers<void>();
  private ctx: ViewContext;

  private transcript = new TranscriptView();
  private header: HeaderView;
  private editor: Editor;
  private status = new Container();
  private loader?: Loader;
  private pending = new Text('', 1, 0);
  private dock = new Container();
  private footer: FooterView;
  private scroll?: ScrollView;
  private notice = new Text('', 1, 0);

  constructor(private options: AppOptions) {
    this.client = options.client;
    const terminal = options.terminal ?? new ProcessTerminal();
    this.tui = options.inline ? new TuiMainScreen(terminal) : new TuiAltScreen(terminal, false, undefined, {
      wheelScrollLines: 'auto',
      scrollToEndIndicator: () => bg('selectedBg')(fg('text')(' ↓ 回到最新 · Ctrl+End ')),
      searchMatchStyle: text => bg('searchBg')(text),
      searchCurrentMatchStyle: text => bg('selectedBg')(fg('text')(text)),
    });
    const expanded = () => this.expanded;
    this.ctx = {
      get expanded() { return expanded(); },
      isExpanded: id => this.openCalls.has(id),
      toggle: id => { if (!this.openCalls.delete(id)) this.openCalls.add(id); this.sync(); },
    };
    const mode = {local: '本地', remote: '远程', demo: '离线演示'}[this.client.mode];
    this.header = new HeaderView(() => ({
      model: this.info.model ?? '', workspace: this.info.workspace ?? (this.client.mode === 'remote' ? '服务端工作区' : ''),
      mode, error: this.connectError,
    }));
    this.footer = new FooterView(() => ({
      info: this.info, session: this.session, mode, total: this.total, context: this.context,
      queued: this.queue.length, scrolled: false,
    }));
    this.editor = new Editor(this.tui, editorTheme(true), {paddingX: 1, autocompleteMaxVisible: 8});
    this.editor.onSubmit = text => this.submit(text);
    if (options.draft) this.editor.setText(options.draft);
    this.dock.addChild(this.pending);
    this.dock.addChild(this.status);
    this.dock.addChild(this.notice);
    this.dock.addChild(this.editor);
    this.dock.addChild(this.footer);

    const document = new Container();
    document.addChild(this.header);
    document.addChild(this.transcript);
    if (isViewportTUI(this.tui)) {
      this.scroll = new ScrollView(document, {
        follow: 'end', primary: true, overscroll: 'chain', scrollbar: 'auto',
        scrollbarTrackStyle: fg('scrollTrack'), scrollbarThumbStyle: fg('scrollThumb'),
      });
      this.tui.setLayoutRoot(new VStack([
        {component: this.scroll, basis: 0, grow: 1, shrink: 1, minSize: 1},
        {component: this.dock, basis: 'auto', grow: 0, shrink: 1, minSize: 1},
      ]));
    } else {
      this.tui.addChild(document);
      this.tui.addChild(this.dock);
    }
    this.tui.setFocus(this.editor);
    this.tui.addInputListener(data => this.onKey(data));
    this.client.onEvent = frame => this.outOfTurn(frame);
  }

  /** Start the UI and the agent; resolves when the user quits. */
  async run(): Promise<void> {
    this.tui.start();
    this.tui.terminal.setTitle('TraceCode');
    void this.connect();
    await this.finished.promise;
  }

  async exit() {
    if (this.turn) this.turn.abort();
    this.loader?.stop();
    this.tui.stop();
    await this.client.close().catch(() => {});
    this.finished.resolve();
  }

  // --- state -> views ------------------------------------------------------------------------------------------------

  private sync() {
    this.transcript.sync(this.items, this.ctx);
    const approval = this.items.find((i): i is ToolItem => i.kind === 'tool' && !!i.approval);
    if (approval && this.dialog?.id !== approval.approval) this.showApproval(approval);
    if (!approval && this.dialog?.kind === 'approval') this.closeDialog();
    this.pending.setText(this.queue.map(q => fg('warning')('⧗ ') + fg('muted')(clean(q).split('\n')[0])).join('\n'));
    this.tui.requestRender();
  }

  private say(text: string) { this.notice.setText(text ? fg('warning')(text) : ''); this.tui.requestRender(); }

  private setBusy(kind: 'turn' | 'command' | null, message = '') {
    this.busy = kind;
    this.loader?.stop();
    this.status.clear();
    this.loader = undefined;
    if (kind || message) {
      this.loader = new Loader(this.tui, fg('accent'), fg('muted'), message || '思考中…');
      this.status.addChild(this.loader);
      this.loader.start();
    }
    this.editor.borderColor = editorTheme(!kind).borderColor;
    this.tui.requestRender();
  }

  private progress() {
    if (!this.loader || this.busy !== 'turn') return;
    const running = this.items.findLast((i): i is ToolItem => i.kind === 'tool' && i.status === 'running');
    const target = running ? clean(toolTarget(running.call)).split('\n')[0].slice(0, 60) : '';
    this.loader.setMessage(this.dialog ? '等待你的审批…' : running ? `执行 ${running.call.name} ${target}… · Esc 中断`
      : '思考中… · Esc 中断');
  }

  // --- connection ----------------------------------------------------------------------------------------------------

  private async connect() {
    if (this.connecting) return;
    this.connecting = true;
    this.connectError = '';
    this.header.invalidate();
    this.setBusy(null, this.client.mode === 'local' ? '启动本地 agent…' : this.client.mode === 'remote' ? '连接服务…' : '准备演示…');
    try {
      const opened = await this.client.open(AbortSignal.timeout(60_000));
      this.info = opened.info;
      this.commands = new Set(['help', 'exit', ...opened.commands]);
      this.useSession(opened.session.id, opened.session.messages.length ? historyItems(opened.session.messages) : []);
      this.opened = true;
      this.editor.setAutocompleteProvider(this.completions());
    } catch (error) {
      this.connectError = `${this.client.mode === 'remote' ? '连接失败' : '无法启动本地 agent'}：${message(error)}\n`
        + (this.client.mode === 'remote' ? '检查 TRACECODE_URL、TRACECODE_API_KEY 及服务状态，' : '检查 .env 中的 API key 与 uv 环境，')
        + '按 Enter 重试。';
    } finally {
      this.connecting = false;
      this.header.invalidate();
      this.setBusy(null);
      this.sync();
    }
    if (this.opened) void this.next();
  }

  private completions(): AutocompleteProvider {
    const commands = COMMANDS.filter(c => this.commands.has(c.name));
    // Tab completes paths of the workspace when it is on this machine.
    const root = this.client.mode === 'local' ? this.info.workspace ?? undefined : undefined;
    const base = new CombinedAutocompleteProvider(commands, root ?? process.cwd());
    if (root) return base;
    // The workspace is not on this machine: complete slash commands only.
    return {
      getSuggestions: (lines, line, col, opts) => base.getSuggestions(lines, line, col, opts),
      applyCompletion: (lines, line, col, item, prefix) => base.applyCompletion(lines, line, col, item, prefix),
      shouldTriggerFileCompletion: () => false,
    };
  }

  private useSession(id: string, items: Item[]) {
    this.session = id;
    this.items = items;
    this.openCalls.clear();
    this.total = {};
    this.context = 0;
    if (this.tui instanceof TuiAltScreen) this.tui.resetTextSelection();
    this.scroll?.scrollToEnd();
  }

  // --- input ---------------------------------------------------------------------------------------------------------

  private onKey(data: string) {
    if (matchesKey(data, 'ctrl+c')) {
      if (this.tui instanceof TuiAltScreen && this.tui.hasActiveSelection()) return undefined;  // copy
      if (this.busy) { this.cancel(); return {consume: true}; }
      if (this.dialog?.kind === 'confirm') { this.answerConfirm(this.dialog.id, false); return {consume: true}; }
      if (this.editor.getText()) { this.editor.setText(''); this.tui.requestRender(); return {consume: true}; }
      if (Date.now() - this.lastCtrlC < 1500) { void this.exit(); return {consume: true}; }
      this.lastCtrlC = Date.now();
      this.say('再按一次 Ctrl+C 退出');
      setTimeout(() => this.say(''), 1500).unref();
      return {consume: true};
    }
    if (matchesKey(data, 'ctrl+d') && !this.dialog && !this.editor.getText()) { void this.exit(); return {consume: true}; }
    if (matchesKey(data, 'ctrl+o')) { this.expanded = !this.expanded; this.sync(); return {consume: true}; }
    if (matchesKey(data, 'escape') && this.busy && !this.dialog && !this.editor.isShowingAutocomplete()) {
      this.cancel();
      return {consume: true};
    }
    return undefined;
  }

  private cancel() {
    if (this.busy === 'turn') {
      this.turn?.abort();
      this.loader?.setMessage('正在中断…');
    } else if (this.busy === 'command') {
      void this.client.cancel?.().catch(() => {});
    }
    this.queue = [];
    this.sync();
  }

  private submit(text: string) {
    if (!text) {
      if (!this.opened) void this.connect();  // "按 Enter 重试"
      return;
    }
    this.editor.addToHistory(text);
    this.say('');
    if (text === '/exit' || text === '/quit') { void this.exit(); return; }
    if (!this.opened) {
      this.queue.push(text);
      void this.connect();
      return;
    }
    if (this.busy || this.connecting) {
      if (text.startsWith('/')) { this.editor.setText(text); this.say('本轮运行中，命令请稍后再执行'); return; }
      this.queue.push(text);
      this.sync();
      return;
    }
    void (text.startsWith('/') ? this.command(text) : this.runTurn(text));
  }

  /** Send queued messages one by one once the agent is free. */
  private async next() {
    while (this.opened && !this.busy && this.queue.length) {
      const text = this.queue.shift()!;
      await (text.startsWith('/') ? this.command(text) : this.runTurn(text));
    }
  }

  // --- turns ---------------------------------------------------------------------------------------------------------

  private async runTurn(prompt: string) {
    const controller = new AbortController();
    this.turn = controller;
    this.items = [...this.items, {kind: 'user', text: prompt}];
    this.scroll?.scrollToEnd();
    this.setBusy('turn');
    this.sync();
    let finished = false;
    try {
      for await (const frame of this.client.turn(prompt, controller.signal)) {
        if (frame.name === 'turn_finished') {
          finished = true;
          this.count(frame.data.usage);
        }
        if (frame.name === 'model_call_finished' && frame.data.usage) this.context = contextSize(frame.data.usage);
        if (frame.name === 'confirm_required') { this.outOfTurn(frame); continue; }
        this.items = applyFrame(this.items, frame);
        this.progress();
        this.sync();
      }
    } catch (error) {
      if (!controller.signal.aborted) this.items = [...closeTools(this.items), {kind: 'error', text: message(error)}];
    } finally {
      if (!finished && controller.signal.aborted) this.items = [...closeTools(this.items), {kind: 'note', text: '本轮已中止'}];
      this.turn = undefined;
      this.setBusy(null);
      this.lost();
      this.sync();
    }
    void this.next();
  }

  /** The agent process died: say so; the next Enter restarts it (on the same session when it was saved). */
  private lost() {
    if (this.client.alive !== false || !this.opened) return;
    this.opened = false;
    this.connectError = '本地 agent 已退出，按 Enter 重启' + (this.info.saving === false ? '（会话未保存，将开始新会话）' : '并继续本会话');
    this.items = [...this.items, {kind: 'error', text: this.connectError}];
    this.header.invalidate();
  }

  private count(usage?: Usage) {
    if (!usage) return;
    const total = this.total;
    this.total = {
      input_tokens: (total.input_tokens ?? 0) + (usage.input_tokens ?? 0),
      output_tokens: (total.output_tokens ?? 0) + (usage.output_tokens ?? 0),
      cache_read_tokens: (total.cache_read_tokens ?? 0) + (usage.cache_read_tokens ?? 0),
    };
  }

  /** Frames outside a turn: a command's events, background notices, questions. */
  private outOfTurn(frame: Frame) {
    if (frame.name === 'confirm_required' && frame.data.confirm_id) {
      const id = frame.data.confirm_id;
      const panel = new ConfirmPanel(frame.data.question ?? '', () => this.dialogRows(), yes => this.answerConfirm(id, yes));
      this.openDialog({kind: 'confirm', id, panel});
      return;
    }
    this.items = applyFrame(this.items, frame);
    this.sync();
  }

  // --- dialogs -------------------------------------------------------------------------------------------------------

  private dialogRows() { return Math.max(6, Math.floor(this.tui.terminal.rows * 0.6)); }

  private showApproval(tool: ToolItem) {
    const id = tool.approval!;
    const panel = new ApprovalPanel(tool.call, this.info.workspace ?? '服务端工作区', () => this.dialogRows(),
      answer => void this.answerApproval(id, answer));
    this.openDialog({kind: 'approval', id, panel});
    this.progress();
  }

  private openDialog(dialog: Dialog) {
    this.closeDialog();
    this.dialog = dialog;
    this.dock.clear();
    for (const part of [this.pending, this.status, dialog.panel as Component, this.footer]) this.dock.addChild(part);
    this.tui.setFocus(dialog.panel);
    this.scroll?.scrollToEnd();
    this.tui.requestRender();
  }

  private closeDialog() {
    if (!this.dialog) return;
    this.dialog = undefined;
    this.dock.clear();
    for (const part of [this.pending, this.status, this.notice, this.editor, this.footer]) this.dock.addChild(part);
    this.tui.setFocus(this.editor);
    this.progress();
    this.tui.requestRender();
  }

  private async answerApproval(id: string, answer: Answer) {
    const dialog = this.dialog;
    if (dialog?.kind !== 'approval' || dialog.id !== id) return;
    dialog.panel.setBusy(true);
    this.tui.requestRender();
    try {
      await this.client.answer(id, answer, this.turn?.signal ?? AbortSignal.timeout(10_000));
    } catch (error) {
      if (this.dialog === dialog) dialog.panel.setBusy(false, message(error));
    }
    this.tui.requestRender();
  }

  private answerConfirm(id: string, yes: boolean) {
    if (this.dialog?.kind === 'confirm' && this.dialog.id === id) this.closeDialog();
    void this.client.confirm?.(id, yes).catch(() => {});
  }

  // --- commands ------------------------------------------------------------------------------------------------------

  private async command(text: string) {
    const name = text.slice(1).split(/\s+/)[0];
    if (name === 'help') {
      this.items = [...this.items, {kind: 'output', command: text, text: HELP}];
      this.sync();
      return;
    }
    if (!this.commands.has(name)) {
      this.items = [...this.items, {kind: 'error', text: `未知命令 /${name}，输入 /help 查看`}];
      this.sync();
      return;
    }
    this.setBusy('command', `${text} …`);
    try {
      const result = await this.client.command(text, AbortSignal.timeout(600_000));
      if (result.session) {
        this.useSession(result.session.id, historyItems(result.session.messages));
      }
      if (result.text) this.items = [...this.items, {kind: 'output', command: text, text: result.text}];
    } catch (error) {
      this.items = [...this.items, {kind: 'error', text: message(error)}];
    } finally {
      if (this.dialog?.kind === 'confirm') this.closeDialog();  // its question died with the command
      this.setBusy(null);
      this.lost();
      this.sync();
    }
  }
}

function message(error: unknown) { return clean(error instanceof Error ? error.message : String(error)); }

/** Size of the last request: what the context window holds. */
function contextSize(usage: Usage) { return usage.input_tokens ?? 0; }
