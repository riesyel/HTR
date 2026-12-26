import test from 'node:test';
import assert from 'node:assert/strict';
import htr from './index.mjs';

async function session(inventory = true) {
  const events = {};
  let command, tool;
  const active = new Set(['bash', 'read', 'eval', 'web_search', 'lsp', 'htr']);
  const registered = new Set([...active, 'disabled']);
  const mounted = new Set(['lsp']);
  const direct = () => [...active].filter(n => !mounted.has(n));
  const ctx = {
    getSystemPrompt: () => inventory ? [`# Tool Inventory\r\n${direct().join(', ')}\r\n# Tool Commands\r\nlsp`] : [],
    ui: { notify() {} },
  };
  const number = { int: () => ({ min: () => ({ optional: () => Number }) }) };
  htr({
    zod: { object: fields => fields, string: () => String, number: () => number },
    registerCommand: (_, c) => { command = c; }, registerTool: t => { tool = t; },
    on: (name, fn) => { events[name] = fn; },
    getActiveTools: () => [...active], getAllTools: () => [...registered].map(name => ({ name })),
    async setActiveTools(names) {
      await Promise.resolve();
      // OMP retains only existing mounts. Re-enabling a removed command pins it top-level.
      for (const name of mounted) if (!names.includes(name)) mounted.delete(name);
      active.clear();
      for (const name of names) if (registered.has(name)) active.add(name);
    },
  });
  const fire = name => events[name]({}, ctx);
  const mode = name => command.handler(name, ctx);
  const query = async query => (await tool.execute('test', { query }, undefined, undefined, ctx)).content[0].text;
  await fire('session_start');
  await mode('strict');
  return { active, registered, direct, fire, mode, query };
}

test('discovery, concurrent activation, warm reuse and exact off restoration', async () => {
  const { direct, query, mode, fire } = await session();
  assert.match(await query(''), /research\/web/);
  assert.match(await query('research/web'), /web_search/);
  assert.deepEqual(direct(), ['bash', 'read', 'htr']);
  await Promise.all([query('eval'), query('web_search')]);
  await fire('before_agent_start');
  assert.deepEqual(direct(), ['bash', 'read', 'eval', 'web_search', 'htr']);
  await mode('hybrid');
  assert.deepEqual(direct(), ['bash', 'read', 'eval', 'htr']);
  await mode('off');
  assert.deepEqual(direct(), ['bash', 'read', 'eval', 'web_search']);
});

for (const event of ['session_clear', 'session_compact', 'session_switch']) {
  test(`${event} drops activated schemas without losing discovery`, async () => {
    const { direct, query, fire } = await session();
    await query('eval');
    assert.ok(direct().includes('eval'));
    await fire(event);
    assert.deepEqual(direct(), ['bash', 'read', 'htr']);
    assert.match(await query('engineering/code'), /eval/);
  });
}

test('registry changes never enable inactive tools or resurrect removed ones', async () => {
  const { active, registered, fire, mode, query } = await session();
  registered.delete('web_search');
  registered.add('sculta_mesh');
  active.add('sculta_mesh');
  await fire('before_agent_start');
  assert.doesNotMatch(await query(''), /research\/web/);
  assert.match(await query('design/3d'), /sculta_mesh/);
  assert.match(await query('disabled'), /No match/);
  await mode('off');
  assert.deepEqual([...active], ['bash', 'read', 'eval', 'lsp', 'sculta_mesh']);
});

test('an unrecognized prompt never causes a command to become a schema', async () => {
  const { direct, mode } = await session(false);
  assert.ok(direct().includes('eval'));
  await mode('off');
  assert.deepEqual(direct(), ['bash', 'read', 'eval', 'web_search']);
});
