import assert from 'node:assert/strict';
import test from 'node:test';
import {applyFrame, closeTools, historyItems} from '../dist/transcript.js';
import {entries, toolTarget, clean} from '../dist/views.js';

test('approvals update one tool; denied and interrupted calls stay visible', () => {
  const call = {id: 'a', name: 'shell', input: {command: 'ls'}};
  let items = applyFrame([], {name: 'approval_required', data: {call, approval_id: 'p'}});
  assert.equal(items[0].status, 'waiting');
  assert.equal(closeTools(items)[0].approval, undefined);
  items = applyFrame(items, {name: 'approval_closed', data: {approval_id: 'p', answer: 'deny'}});
  items = applyFrame(items, {name: 'tool_call_denied', data: {call, reason: 'declined'}});
  assert.equal(items.length, 1);
  assert.deepEqual([items[0].status, items[0].approval, items[0].output], ['denied', undefined, 'declined']);
  items = applyFrame([...items, {kind: 'user', text: 'again'}], {name: 'tool_call_started', data: {call}});
  assert.equal(items.length, 3, 'a reused call id after a new prompt is a new tool');
  items = applyFrame(items, {name: 'turn_finished', data: {outcome: 'cancelled', steps: 1}});
  assert.equal(items[2].status, 'stopped');
  assert.equal(items.at(-1).kind, 'summary');
});

test('streamed text joins one message; a retried call drops its partial text', () => {
  let items = applyFrame([], {name: 'text_delta', data: {text: 'He'}});
  items = applyFrame(items, {name: 'text_delta', data: {text: 'llo'}});
  assert.deepEqual(items, [{kind: 'assistant', text: 'Hello'}]);
  items = applyFrame(items, {name: 'model_retrying', data: {partial_output: true, attempt: 1, max_retries: 3, error: 'x'}});
  assert.deepEqual(items.map(i => i.kind), ['note']);
});

test('sub-agent tools carry the agent; its start and end are notes', () => {
  const call = {id: 'c1', name: 'read_file', input: {path: 'a.py'}};
  let items = applyFrame([], {name: 'subagent_event', data: {agent: 'explorer-1', role: 'explorer', name: 'turn_started', event: {}}});
  items = applyFrame(items, {name: 'subagent_event', data: {agent: 'explorer-1', name: 'tool_call_started', event: {call}}});
  items = applyFrame(items, {name: 'subagent_event', data: {agent: 'explorer-1', name: 'tool_call_finished', event: {call, output: {content: 'x'}}}});
  assert.equal(items.length, 2);
  assert.deepEqual([items[1].agent, items[1].status], ['explorer-1', 'done']);
});

test('stored sessions become items; harness text and tool results are folded in', () => {
  const items = historyItems([
    {role: 'user', blocks: [{type: 'text', text: 'fix it'}, {type: 'text', text: '<memory>…</memory>'}]},
    {role: 'assistant', blocks: [{type: 'reasoning', text: 'hmm'}, {type: 'text', text: 'Looking.'},
      {type: 'tool_call', id: 't1', name: 'shell', input: {command: 'pytest'}}, {type: 'tool_call', id: 't2', name: 'read_file', input: {path: 'x'}}]},
    {role: 'user', blocks: [{type: 'tool_result', call_id: 't1', content: 'boom', is_error: true}]},
    {role: 'assistant', blocks: [{type: 'text', text: 'Done.'}]},
  ]);
  assert.deepEqual(items.map(i => i.kind), ['user', 'assistant', 'tool', 'tool', 'assistant']);
  assert.equal(items[0].text, 'fix it');
  assert.deepEqual([items[2].status, items[2].output, items[3].status], ['failed', 'boom', 'stopped']);
});

test('finished reads are grouped unless expanded; waiting tools are left to the dialog', () => {
  const read = (id, agent = '') => ({kind: 'tool', agent, status: 'done', output: '', call: {id, name: 'read_file', input: {path: id}}});
  const items = [read('a'), read('b'), read('c', 'x'), {kind: 'tool', agent: '', status: 'waiting', approval: 'p', output: '', call: {id: 's', name: 'shell', input: {}}}];
  const ctx = {expanded: false, isExpanded: () => false, toggle() {}};
  assert.deepEqual(entries(items, ctx).map(e => e.group ?? e.item.call.id), [2, 'c']);
  assert.equal(entries(items, {...ctx, expanded: true}).length, 3);
});

test('tool targets and model text are made safe to draw', () => {
  assert.equal(toolTarget({name: 'shell', input: {command: 'ls -la'}}), 'ls -la');
  assert.equal(toolTarget({name: 'todo_write', input: {items: [1, 2]}}), '2 项');
  assert.equal(clean('a\x1b[31mred\x1b[0m\r\nb\tc\x07'), 'ared\nb    c');
});
