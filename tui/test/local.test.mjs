import assert from 'node:assert/strict';
import {existsSync, mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import test from 'node:test';
import {App} from '../dist/app.js';
import {LocalClient, agentCommand} from '../dist/local.js';
import {FakeTerminal, keys, until} from './helpers.mjs';

const root = resolve(import.meta.dirname, '..', '..');
const python = join(root, '.venv', 'bin', 'python');
const skip = existsSync(python) ? false : 'needs the project virtualenv (uv sync)';

function fakeAgent(workspace) {
  return new LocalClient({command: python, args: [join(import.meta.dirname, 'fake_agent.py'), workspace], cwd: root});
}

async function collect(iterable) { const out = []; for await (const frame of iterable) out.push(frame); return out; }

test('agentCommand prefers $TRACECODE_PYTHON, then the virtualenv, then uv', () => {
  assert.deepEqual(agentCommand('/r', '/w', ['--resume'], {TRACECODE_PYTHON: 'py'}),
    {command: 'py', args: ['-m', 'tracecode', '--stdio', '--workspace', '/w', '--resume'], cwd: '/r'});
  assert.equal(agentCommand('/nonexistent', '/w', [], {}).command, 'uv');
  if (!skip) assert.equal(agentCommand(root, '/w', [], {}).command, python);
});

test('LocalClient speaks the stdio protocol of the real agent', {skip, timeout: 30000}, async () => {
  const workspace = mkdtempSync(join(tmpdir(), 'tracecode-tui-'));
  const client = fakeAgent(workspace);
  const outside = [];
  client.onEvent = frame => outside.push(frame);
  try {
    const opened = await client.open(AbortSignal.timeout(20000));
    assert.equal(opened.info.model, 'fake-model');
    assert.equal(opened.session.messages.length, 0);
    assert.ok(opened.commands.includes('context'));

    const first = await collect(client.turn('hi', AbortSignal.timeout(10000)));
    assert.equal(first.filter(f => f.name === 'text_delta').map(f => f.data.text).join(''), '你好，**我在**。');
    assert.equal(first.at(-1).name, 'turn_finished');

    const second = [];
    for await (const frame of client.turn('write', AbortSignal.timeout(10000))) {
      second.push(frame);
      if (frame.name === 'approval_required') {
        assert.equal(frame.data.call.input.path, 'note.txt');
        await client.answer(frame.data.approval_id, 'allow_once');
      }
    }
    assert.deepEqual(second.filter(f => f.name.startsWith('tool_call') || f.name.startsWith('approval')).map(f => f.name),
      ['approval_required', 'approval_closed', 'approval_resolved', 'tool_call_started', 'tool_call_finished']);
    assert.equal(readFileSync(join(workspace, 'note.txt'), 'utf8'), 'hi');

    const context = await client.command('/context');
    assert.match(context.text, /messages 6/);
    await assert.rejects(client.command('/nope'), /unknown command/);
    const fresh = await client.command('/new');
    assert.notEqual(fresh.session.id, opened.session.id);
  } finally {
    await client.close();
    rmSync(workspace, {recursive: true, force: true});
  }
  assert.deepEqual(outside, []);
});

test('the TUI drives the real agent: stream, approve, cancel', {skip, timeout: 30000}, async () => {
  const workspace = mkdtempSync(join(tmpdir(), 'tracecode-tui-'));
  const terminal = new FakeTerminal();
  const app = new App({client: fakeAgent(workspace), terminal});
  const run = app.run();
  const tui = app.tui;
  try {
    await until(tui, 'fake-model');
    terminal.text('hi'); terminal.type(keys.enter);
    await until(tui, '你好，我在。');
    terminal.text('write'); terminal.type(keys.enter);
    await until(tui, '"path": "note.txt"');
    terminal.type(keys.ctrlC);  // cancel the turn while it waits for approval
    const text = await until(tui, '已中止');
    assert.match(text, /· 写入 note.txt/);  // the call was not executed
    assert.equal(existsSync(join(workspace, 'note.txt')), false);
  } finally {
    await app.exit();
    await run;
    rmSync(workspace, {recursive: true, force: true});
  }
});

test('arguments: TUI options are taken, the rest goes to the agent; a relative workspace is the caller\'s', async () => {
  const {parseArgs, invocationDir} = await import('../dist/main.js');
  assert.deepEqual(parseArgs(['--provider', 'anthropic', '--inline', '--workspace', 'proj', '--resume'], '/home/u'),
    {inline: true, demo: false, help: false, agent: ['--provider', 'anthropic', '--workspace', '/home/u/proj', '--resume']});
  assert.equal(parseArgs(['--url=http://h:1', '--api-key', 'k'], '/').url, 'http://h:1');
  assert.throws(() => parseArgs(['--url']), /需要一个值/);
  assert.equal(invocationDir({INIT_CWD: '/where/npm/ran'}), '/where/npm/ran');
});

test('an agent that dies is restarted on the same session', {timeout: 20000}, async () => {
  // Speaks just enough protocol: ready (session = the --resume id, else "first"), then exits on a turn.
  const script = `
    const args = process.argv.slice(1); const at = args.indexOf('--resume');
    const id = at >= 0 ? args[at + 1] : 'first';
    console.log(JSON.stringify({type: 'ready', protocol: 1, model: 'm', saving: true, commands: [], session: {id, messages: []}}));
    require('readline').createInterface({input: process.stdin}).on('line', line => {
      if (JSON.parse(line).op === 'turn') { console.error('Traceback: boom'); process.exit(3); }
    });`;
  const client = new LocalClient({command: process.execPath, args: ['-e', script, '--'], cwd: root});
  try {
    assert.equal((await client.open(AbortSignal.timeout(10000))).session.id, 'first');
    const frames = await collect(client.turn('hi', AbortSignal.timeout(10000)));
    assert.equal(frames.at(-1).name, 'error');
    assert.match(frames.at(-1).data.message, /code 3[\s\S]*Traceback: boom/);
    assert.equal(client.alive, false);
    const again = await client.open(AbortSignal.timeout(10000));
    assert.equal(again.session.id, 'first');
    assert.equal(client.alive, true);
  } finally {
    await client.close();
  }
});
