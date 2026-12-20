import assert from 'node:assert/strict';
import test from 'node:test';
import {App} from '../dist/app.js';
import {DemoClient} from '../dist/demo.js';
import {FakeTerminal, keys, screen, until} from './helpers.mjs';

function start(client, options = {}) {
  const terminal = new FakeTerminal();
  const app = new App({client, terminal, ...options});
  const done = app.run();
  return {app, terminal, done, tui: app.tui, stop: async () => { await app.exit(); await done; }};
}

/** A client whose turns ask for one approval, recording prompts and answers. */
function approvingClient() {
  const prompts = [];
  const answers = [];
  let decide;
  const client = {
    mode: 'remote',
    async open() { return {info: {model: 'test-model', workspace: '/w', context_window: 1000}, session: {id: 'sess1234', messages: []}, commands: ['new']}; },
    async *turn(prompt) {
      prompts.push(prompt);
      const decision = new Promise(resolve => { decide = resolve; });
      yield {name: 'approval_required', data: {approval_id: 'a1', call: {id: 'c', name: 'shell', input: {command: 'rm -rf build'}}}};
      const answer = await decision;
      yield {name: 'approval_closed', data: {approval_id: 'a1', answer}};
      if (answer === 'deny') yield {name: 'tool_call_denied', data: {call: {id: 'c', name: 'shell', input: {command: 'rm -rf build'}}, reason: 'user said no'}};
      else yield {name: 'tool_call_finished', data: {call: {id: 'c', name: 'shell', input: {command: 'rm -rf build'}}, output: {content: 'removed'}}};
      yield {name: 'model_call_finished', data: {usage: {input_tokens: 250, output_tokens: 10}}};
      yield {name: 'turn_finished', data: {outcome: 'done', steps: 2, usage: {input_tokens: 500, output_tokens: 20}}};
    },
    async answer(id, answer) { answers.push([id, answer]); decide(answer); },
    async command(text) { return {text: `ran ${text}`, session: {id: 'sess5678', messages: []}}; },
    async close() {},
  };
  return {client, prompts, answers};
}

for (const [label, input, expected] of [['y', 'y', 'allow_once'], ['Esc', keys.escape, 'deny'], ['→ Enter', keys.right + keys.enter, 'allow_always']]) {
  test(`approval dialog shows the full command and answers ${expected} with ${label}`, async () => {
    const {client, prompts, answers} = approvingClient();
    const {terminal, tui, stop} = start(client);
    try {
      await until(tui, 'test-model');
      terminal.text('clean up');
      terminal.type(keys.enter);
      await until(tui, '需要审批');
      const shown = await until(tui, '$ rm -rf build');
      assert.match(shown, /允许一次 \(y\)/);
      for (const key of input === keys.right + keys.enter ? [keys.right, keys.enter] : [input]) terminal.type(key);
      const after = await until(tui, '完成 · 2 步');
      assert.deepEqual(prompts, ['clean up']);
      assert.deepEqual(answers, [['a1', expected]]);
      assert.doesNotMatch(after, /需要审批/);
      assert.match(after, expected === 'deny' ? /⊘ 命令 rm -rf build/ : /✓ 命令 rm -rf build/);
      assert.match(after, /上下文 25%\/1\.0k/);
    } finally {
      await stop();
    }
  });
}

test('messages sent while a turn runs are queued, then sent in order', async () => {
  const prompts = [];
  const releases = [];
  const client = {
    mode: 'demo',
    async open() { return {info: {model: 'm'}, session: {id: 's', messages: []}, commands: []}; },
    async *turn(prompt) {
      prompts.push(prompt);
      yield {name: 'text_delta', data: {text: `answer to ${prompt}`}};
      await new Promise(resolve => releases.push(resolve));
      yield {name: 'turn_finished', data: {outcome: 'done', steps: 1}};
    },
    async answer() {}, async command() { return {}; }, async close() {},
  };
  const {terminal, tui, stop} = start(client);
  try {
    await until(tui, ' m');
    terminal.text('first'); terminal.type(keys.enter);
    await until(tui, 'answer to first');
    terminal.text('second'); terminal.type(keys.enter);
    const waiting = await until(tui, '⧗ second');
    assert.match(waiting, /排队 1/);
    assert.deepEqual(prompts, ['first']);
    releases.shift()();
    await until(tui, 'answer to second');
    assert.doesNotMatch(await until(tui, '思考中'), /⧗ second/);
    releases.shift()();
    await until(tui, text => (text.match(/完成 · 1 步/g) ?? []).length === 2, 'two summaries');
    assert.deepEqual(prompts, ['first', 'second']);
  } finally {
    await stop();
  }
});

test('slash commands: /help is local, others go to the agent and can switch sessions', async () => {
  const {client} = approvingClient();
  const {terminal, tui, stop} = start(client);
  try {
    await until(tui, 'sess1234');
    terminal.text('/help'); terminal.type(keys.enter);
    await until(tui, 'Ctrl+O 展开/折叠工具输出');
    terminal.text('/new'); terminal.type(keys.enter);
    const text = await until(tui, 'ran /new');
    assert.match(text, /sess5678/);
    terminal.text('/bogus'); terminal.type(keys.enter);
    await until(tui, '未知命令 /bogus');
  } finally {
    await stop();
  }
});

test('demo: Ctrl+O expands tool output, Ctrl+C twice quits', async () => {
  const {terminal, tui, done: running} = start(new DemoClient(), {draft: '看看'});
  let quit = false;
  const run = running.then(() => { quit = true; });
  const header = await until(tui, '离线演示');
  assert.match(header, /TC\s+TraceCode/);
  terminal.type(keys.enter);
  await until(tui, '需要审批');
  terminal.type('a');
  const done = await until(tui, '3 passed in 0.42s');
  assert.match(done, /已读取 2 个文件/);
  terminal.type(keys.ctrlO);
  await until(tui, 'src/tracecode/application/conversation.py"""');
  terminal.type(keys.ctrlC);
  await until(tui, '再按一次 Ctrl+C 退出');
  assert.equal(quit, false);
  terminal.type(keys.ctrlC);
  await run;
  assert.equal(quit, true);
});

test('a failed start is shown and Enter retries', async () => {
  let attempts = 0;
  const client = {
    mode: 'local',
    async open() {
      attempts++;
      if (attempts === 1) throw new Error('DEEPSEEK_API_KEY is not set');
      return {info: {model: 'ok-model'}, session: {id: 's', messages: [{role: 'user', blocks: [{type: 'text', text: 'earlier question'}]}]}, commands: []};
    },
    async *turn() {}, async answer() {}, async command() { return {}; }, async close() {},
  };
  const {terminal, tui, stop} = start(client);
  try {
    await until(tui, 'DEEPSEEK_API_KEY is not set');
    terminal.type(keys.enter);  // empty editor: nothing to send, so retry needs text
    terminal.text('hello'); terminal.type(keys.enter);
    const text = await until(tui, 'ok-model');
    assert.match(text, /earlier question/);
    assert.equal(attempts, 2);
  } finally {
    await stop();
  }
});
