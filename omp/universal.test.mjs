import test from 'node:test';
import assert from 'node:assert/strict';
import { copyFileSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

process.env.HTR_MIN_DEFER = '0';
const dir = mkdtempSync(join(tmpdir(), 'htr-test-'));
test.after(() => rmSync(dir, { recursive: true, force: true }));
for (const file of ['universal.mjs', 'classification.json']) copyFileSync(new URL(file, import.meta.url), join(dir, file));
writeFileSync(join(dir, 'overrides.json'), JSON.stringify({ groups: { 'design/3d': ['blender_render', 'blender/render', 'blender_*'] } }));
import { discoveryCalls, forward, project } from './routing.mjs';
const { default: universal, registerRouter } = await import(pathToFileURL(join(dir, 'universal.mjs')));

const names = ['read', 'htr_list', 'htr_load', 'htr_classify', 'blender_render', 'web_search'];
const ctx = { sessionManager: { getSessionId: () => 'session' }, agent: { id: 'main' } };
function setup(fixed) {
  const handlers = {}, tools = {}, commands = {};
  const str = { optional: () => String };
  const bool = { optional: () => Boolean };
  const rec = { optional: () => Object };
  const pi = {
    on: (event, fn) => { handlers[event] = fn; },
    registerTool: tool => { tools[tool.name] = tool; },
    registerCommand: (name, spec) => { commands[name] = spec; },
    zod: { object: fields => fields, string: () => str, boolean: () => bool,
      number: () => ({ int: () => ({ min: () => str }) }),
      record: () => rec, array: () => ({ min: () => Array }) },
  };
  const prepare = fixed ? registerRouter(pi, fixed) : universal(pi);
  return {
    prepare,
    command(name, args = '') {
      let msg = '';
      commands[name].handler(args, { ...ctx, ui: { notify(m) { msg = m; } } });
      return msg;
    },
    request: (payload, context = ctx) => handlers.before_provider_request({ payload }, context) ?? payload,
    async call(name, input, context = ctx, id = 'id') {
      const result = await tools[name].execute(id, input, undefined, undefined, context);
      return JSON.parse(result.content[0].text);
    },
    reset: event => handlers[event]({}, ctx),
  };
}

const flat = name => ({ type: 'function', name, parameters: { type: 'object' } });
const formats = {
  chat: list => ({ tools: list.map(name => ({ type: 'function', function: { name, parameters: {} } })) }),
  responses: list => ({ tools: [...list.map(flat), { type: 'web_search' }] }),
  namespace: list => ({ tools: [{ type: 'namespace', name: 'functions', tools: list.map(flat) }] }),
  anthropic: list => ({ tools: list.map((name, i) => ({ name, input_schema: {}, ...(i === list.length - 1 ? { cache_control: { type: 'ephemeral' } } : {}) })) }),
  gemini: list => ({ config: { temperature: 0.7, tools: [{ functionDeclarations: list.map(name => ({ name })) }] } }),
  bedrock: list => ({ toolConfig: { toolChoice: { auto: {} }, tools: list.map(name => ({ toolSpec: { name } })) } }),
};
for (const [api, format] of Object.entries(formats)) {
  test(`${api}: wrapped requests are not filtered twice; unwrapped requests use native routing`, () => {
    const { request } = setup({ pending: discoveryCalls(), api: 'htr-fixed-api' });
    const payload = format(names);
    const wrapped = { ...ctx, model: { provider: 'original', api: 'htr-fixed-api' } };
    assert.equal(request(payload, wrapped), payload);
    const original = { ...ctx, model: { provider: 'original', api } };
    const projected = format([...names.slice(0, 4), 'htr_execute']);
    assert.equal(request(projected, original), projected);
    const native = request(payload, { ...ctx, model: { provider: 'other', api } });
    assert.doesNotMatch(JSON.stringify(native), /blender_render/);
    assert.match(JSON.stringify(native), /htr_list/);
    assert.equal(request(payload, wrapped), payload);
  });

  test(`${api}: load only the selected native schema, retain it until compaction`, async () => {
    const { request, call, reset } = setup();
    const payload = format(names);
    const initial = request(payload);
    const declaration = (initial.config ?? initial.toolConfig ?? initial).tools;
    const wrapped = declaration[0].tools ?? declaration[0].functionDeclarations ?? declaration;
    const list = wrapped[1].function ?? wrapped[1].toolSpec ?? wrapped[1];
    assert.match(list.description, /"design":"3d"/);
    assert.doesNotMatch(list.description, /blender_render|workspace/);
    const expected = count => JSON.parse(JSON.stringify(format(names.slice(0, count)), (key, value) =>
      value?.name === 'htr_list' ? { ...value, description: list.description } : value));
    assert.deepEqual(initial, expected(4));
    assert.deepEqual((await call('htr_list', {})).roots, { design: '3d', research: 'web' });
    assert.ok((await call('htr_load', { names: ['inactive'] })).error);
    await call('htr_load', { names: ['blender_render'] });
    assert.deepEqual(request(payload), expected(5));
    const other = { ...ctx, agent: { id: 'other' } };
    assert.deepEqual(request(payload, other), initial);
    await call('htr_load', { names: ['blender_render'] }, other);
    assert.deepEqual(request(payload), expected(5));
    reset('session_compact');
    assert.deepEqual(request(payload, other), expected(5));
    assert.deepEqual(request(payload), initial);
    assert.deepEqual(payload, format(names));
  });
}

test('disconnection removes activation; forced, restricted and unknown formats pass through', async () => {
  const { request, call } = setup();
  const all = formats.chat(names);
  const initial = request(all);
  await call('htr_load', { names: ['web_search'] });
  request(formats.chat(names.slice(0, 5)));
  assert.ok((await call('htr_load', { names: ['web_search'] })).error);
  assert.deepEqual(await call('htr_list', {}), { roots: { design: '3d' } });
  assert.deepEqual(request(all), initial);
  for (const payload of [{ ...all, tool_choice: { type: 'function', function: { name: 'web_search' } } },
    formats.chat(['read', 'web_search']), { tools: [{ type: 'hosted' }] }]) assert.equal(request(payload), payload);
});

test('fixed mode returns only requested schemas, keeps prefix stable and checks this request’s catalog', async () => {
  const pending = discoveryCalls();
  const { prepare, call } = setup({ pending, schema: tool => tool.parameters });
  const tools = names.map(name => ({ name, description: name, parameters: { required: [name] } }));
  const execute = { name: 'htr_execute' };
  const wire = () => {
    const { entries, description } = prepare(tools);
    return { ...project({ tools, systemPrompt: ['# Tool Inventory\n' + names.join(', ')] }, entries, execute), description };
  };
  const before = wire();
  assert.deepEqual(before.tools.map(t => t.name), [...names.slice(0, 4), 'htr_execute']);
  async function route(name, args, offered = tools) {
    const { entries, helpers } = prepare(offered);
    const content = [{ type: 'toolCall', id: 'same', name, arguments: args }];
    let result;
    await forward([{ type: 'done', message: { content } }], {
      push(event) { result = event.message.content[0]; }, end() {},
    }, entries, pending, undefined, helpers);
    return result;
  }
  const args = { names: ['blender_render'] };
  const full = await route('htr_load', args);
  const restricted = await route('htr_load', args, tools.filter(t => t.name !== 'blender_render'));
  assert.equal(full.id, 'same');
  assert.notEqual(restricted.id, full.id);
  assert.equal((await call('htr_load', args, ctx, restricted.id)).error, 'not_found');
  assert.deepEqual(await call('htr_load', args, ctx, full.id), {
    schemas: { blender_render: { description: 'blender_render', parameters: { required: ['blender_render'] } } },
  });
  assert.equal((await call('htr_load', args, ctx, full.id)).error, 'not_found');
  assert.deepEqual(wire(), before);
  const envelope = { name: 'blender_render', arguments: { scene: 7 } };
  assert.deepEqual(await route('htr_execute', envelope), { type: 'toolCall', name: envelope.name, arguments: envelope.arguments, id: 'same' });
  assert.equal((await route('htr_execute', envelope, tools.slice(0, 4))).name, 'htr_execute');
  assert.equal(prepare(tools.filter(t => t.name !== 'htr_load')), undefined);
  assert.throws(() => prepare([...tools, execute]), /already in use/);
});


test('empty unverified is browsable without advertising pending tools', async () => {
  const { request, call } = setup();
  request(formats.chat(names));
  assert.equal((await call('htr_list', {})).roots.unverified, undefined);
  const page = await call('htr_list', { path: 'unverified' });
  assert.deepEqual(page.tools, {});
  assert.ok(page.destinations.includes('engineering/code'));
  assert.equal(page.nextOffset, undefined);
});

test('branch and unverified pages stop at 25, with no dropped or repeated IDs', async () => {
  const pending = discoveryCalls();
  const { call } = setup({ pending });
  for (const path of ['unverified', 'design/2d']) {
    for (const count of [24, 25, 26, 50, 494]) {
      const entries = new Map(Array.from({ length: count }, (_, i) => [`id_${i}`, { group: path, description: 'tool' }]));
      const ids = [];
      let offset;
      do {
        pending.bind('id', entries);
        const page = await call('htr_list', { path, offset });
        assert.equal(Object.keys(page.tools).length, Math.min(25, count - ids.length));
        assert.equal(!!page.destinations, path === 'unverified');
        ids.push(...Object.keys(page.tools));
        offset = page.nextOffset;
        assert.equal(offset, ids.length < count ? ids.length : undefined);
      } while (offset);
      assert.deepEqual(ids, [...entries.keys()]);
    }
  }
});

test('wrong direct paths do not guess, activate or change navigation, and return helpful suggestions', async () => {
  const { request, call } = setup();
  const payload = formats.chat(names);
  payload.tools[4].function.description = 'Render a scene';
  const initial = request(payload);
  for (const path of ['design/3', 'design/2d', 'Design', 'design/3d/', 'render', 'missing']) {
    const res = await call('htr_list', { path });
    assert.equal(res.error, 'not_found');
    assert.equal(res.path, path);
  }
  const typo = await call('htr_list', { path: 'design/3' });
  assert.ok(typo.suggestions?.includes('design/3d'));
  assert.deepEqual(await call('htr_list', { path: 'design/3d' }), { tools: { blender_render: 'Render a scene' } });
  assert.deepEqual(await call('htr_list', { path: 'design' }), { branches: { 'design/3d': 'Modeling, sculpting and rendering' } });
  assert.deepEqual(request(payload), initial);
});

test('v1.2: adaptive threshold skips deferral and hides htr_* helpers; MCP-prefixed canvas_* stay core; prefix classify dryRun works', async () => {
  const prev = process.env.HTR_MIN_DEFER;
  const prevMode = process.env.HTR_MODE;
  try {
    process.env.HTR_MODE = 'hybrid';
    process.env.HTR_MIN_DEFER = '15';
    const { request } = setup();
    const small = formats.chat([...names, 'canvas_create', 'mcp__canvas-reborn__canvas_run']);
    // Only 2 non-core tools (<=15) -> real tools stay visible, dead htr_* helpers are hidden!
    const smallOut = request(small);
    const smallNames = smallOut.tools.map(t => t.function.name);
    assert.ok(smallNames.includes('blender_render') && smallNames.includes('web_search'));
    assert.ok(smallNames.includes('canvas_create') && smallNames.includes('mcp__canvas-reborn__canvas_run'));
    assert.ok(!smallNames.includes('htr_list') && !smallNames.includes('htr_load') && !smallNames.includes('htr_classify'));

    // Large catalog (>15 deferred) -> defers normally while keeping bare & MCP-prefixed canvas_* core visible!
    const many = Array.from({ length: 18 }, (_, i) => `mytool_${i}`);
    const big = formats.chat([...names, 'canvas_create', 'mcp__canvas-reborn__canvas_run', 'canvas-reborn/canvas_verify', ...many]);
    const routed = request(big);
    const visNames = routed.tools.map(t => t.function.name);
    assert.ok(visNames.includes('canvas_create'));
    assert.ok(visNames.includes('mcp__canvas-reborn__canvas_run'));
    assert.ok(visNames.includes('canvas-reborn/canvas_verify'));
    assert.ok(!visNames.includes('mytool_0'));
  } finally {
    if (prev === undefined) delete process.env.HTR_MIN_DEFER;
    else process.env.HTR_MIN_DEFER = prev;
    if (prevMode === undefined) delete process.env.HTR_MODE;
    else process.env.HTR_MODE = prevMode;
  }

  // Prefix classification with dryRun preview + commit
  const { request, call } = setup();
  const payload = formats.chat([...names, 'acme_alpha', 'acme_beta']);
  request(payload);
  const dry = await call('htr_classify', { prefix: 'acme_*', branch: 'design/2d', dryRun: true });
  assert.deepEqual(dry, { dryRun: true, count: 2, preview: { acme_alpha: 'design/2d', acme_beta: 'design/2d' } });
  const saved = await call('htr_classify', { prefix: 'acme_*', branch: 'design/2d' });
  assert.deepEqual(saved, { classified: 2 });
  assert.deepEqual(Object.keys((await call('htr_list', { path: 'design/2d' })).tools), ['acme_alpha', 'acme_beta']);
});

test('all leaves are discoverable; load is exact, atomic and deduplicated', async () => {
  const { request, call } = setup();
  const leaves = Array.from({ length: 15 }, (_, i) => `blender_mesh_${i}`);
  const payload = formats.chat([...names, ...leaves]);
  const initial = request(payload);
  assert.deepEqual(Object.keys((await call('htr_list', { path: 'unverified' })).tools), leaves);
  assert.deepEqual(await call('htr_load', { names: ['web_search', 'wrong'] }), { error: 'not_found', names: ['wrong'] });
  assert.deepEqual(request(payload), initial);
  await call('htr_load', { names: ['blender_render', 'web_search', 'web_search'] });
  assert.deepEqual(request(payload).tools.map(t => t.function.name), names);
});

test('identical native names in different namespaces load independently', async () => {
  const { request, call } = setup();
  const payload = formats.namespace(names.slice(0, 4));
  for (const name of ['blender', 'premiere']) payload.tools.push({ type: 'namespace', name, tools: [flat('render')] });
  request(payload);
  assert.deepEqual((await call('htr_list', { path: 'design/3d' })).tools, { 'blender/render': '' });
  await call('htr_load', { names: ['blender/render'] });
  assert.deepEqual(request(payload).tools.slice(1), [payload.tools[1]]);
});

test('restricted requests cannot browse, activate or classify a previous catalog', async () => {
  const { request, call } = setup();
  const all = formats.chat([...names, 'hidden']);
  request(all);
  await call('htr_load', { names: ['web_search'] });
  for (const restricted of [formats.chat(['htr_list']), formats.chat(['htr_load', 'htr_classify']),
    { ...all, tool_choice: 'required' }, {}]) {
    assert.equal(request(restricted), restricted);
    assert.ok((await call('htr_list', {})).error);
    assert.ok((await call('htr_load', { names: ['hidden'] })).error);
    assert.ok((await call('htr_classify', { classifications: { hidden: 'design/3d' } })).error);
    assert.deepEqual(request(all).tools.map(t => t.function.name), [...names.slice(0, 4), 'web_search']);
  }
});

test('exact IDs only: save a valid batch, never overwrite known IDs, retain across compaction and restart', async () => {
  const { request, call, reset } = setup();
  const payload = formats.chat([...names, 'blender_new', 'Blender_render']);
  request(payload);
  const classify = classifications => call('htr_classify', { classifications });
  for (const invalid of [{ read: 'design/3d' }, { web_search: 'design/3d' }, { absent: 'design/3d' },
    { Blender_render: 'made/up' }, { Blender_render: 'unverified' }]) {
    assert.ok((await classify({ blender_new: 'design/3d', ...invalid })).error);
  }
  const pending = await call('htr_list', { path: 'unverified' });
  assert.deepEqual(Object.keys(pending.tools), ['blender_new', 'Blender_render']);
  assert.ok(pending.destinations.includes('media/video'));
  await call('htr_load', { names: ['blender_new'] });
  assert.equal(request(payload).tools.at(-1).function.name, 'blender_new');
  assert.deepEqual(await classify({ blender_new: 'media/video', Blender_render: 'design/2d' }), { classified: 2 });
  assert.equal((await call('htr_list', {})).roots.unverified, undefined);
  assert.ok((await classify({ blender_new: 'design/3d' })).error);
  reset('session_compact');
  assert.deepEqual(request(payload).tools.map(t => t.function.name), names.slice(0, 4));
  assert.deepEqual((await call('htr_list', { path: 'media/video' })).tools, { blender_new: '' });
  const fresh = setup();
  fresh.request(payload);
  assert.deepEqual((await fresh.call('htr_list', { path: 'design/2d' })).tools, { Blender_render: '' });
});

test('recover after writer exit, but leave an active writer and its data alone', async () => {
  const { request, call } = setup();
  request(formats.chat([...names, 'recover_mesh']));
  const save = () => call('htr_classify', { classifications: { recover_mesh: 'design/3d' } });
  const active = join(dir, `learned.json.${process.pid}.${randomUUID()}.tmp`);
  writeFileSync(active, 'in progress');
  try {
    const busy = await save();
    assert.equal(busy.error, 'library_busy');
    assert.match(busy.next, /retry.*unverified/i);
    assert.equal(readFileSync(active, 'utf8'), 'in progress');
  } finally {
    rmSync(active, { force: true });
  }
  const child = spawnSync(process.execPath, ['-e', `
    const file = 'learned.json.' + process.pid + '.${randomUUID()}.tmp';
    require('node:fs').writeFileSync(file, '{"partial":');
    console.log(file);
    process.exit(1);
  `], { cwd: dir, encoding: 'utf8' });
  assert.equal(child.status, 1);
  const abandoned = join(dir, child.stdout.trim());
  assert.ok(existsSync(abandoned));
  writeFileSync(join(dir, 'learned.json.tmp'), 'legacy partial');
  assert.deepEqual(await save(), { classified: 1 });
  assert.equal(existsSync(abandoned), false);
  assert.equal(JSON.parse(readFileSync(join(dir, 'learned.json'), 'utf8')).recover_mesh, 'design/3d');
});

test('already running agents see each other’s saves without losing active tools', async () => {
  const a = setup(), b = setup();
  const payload = formats.chat([...names, 'shared_mesh', 'shared_audio']);
  a.request(payload);
  b.request(payload);
  await b.call('htr_load', { names: ['shared_mesh'] });
  assert.deepEqual(await a.call('htr_classify', { classifications: { shared_mesh: 'design/3d' } }), { classified: 1 });
  assert.deepEqual((await b.call('htr_list', { path: 'unverified' })).tools, { shared_audio: '' });
  assert.equal(b.request(payload).tools.at(-1).function.name, 'shared_mesh');
  assert.deepEqual(await b.call('htr_classify', { classifications: { shared_audio: 'media/audio' } }), { classified: 1 });
  assert.match(a.request(payload).tools[1].function.description, /"media":"audio"/);
  assert.deepEqual((await a.call('htr_list', { path: 'design/3d' })).tools, { blender_render: '', shared_mesh: '' });
  assert.equal((await a.call('htr_list', {})).roots.unverified, undefined);
});

test('a malformed library keeps cached routes, blocks replacement and recovers after repair', async () => {
  const file = join(dir, 'learned.json');
  const before = existsSync(file) ? readFileSync(file, 'utf8') : undefined;
  try {
    const valid = JSON.stringify({ saved_tool: 'media/image' });
    writeFileSync(file, valid);
    const { request, call } = setup();
    const payload = formats.chat([...names, 'saved_tool', 'new_tool']);
    request(payload);
    const save = () => call('htr_classify', { classifications: { new_tool: 'design/3d' } });
    for (const broken of ['{"saved_tool":', 'null', '[]', '{"saved_tool":"unknown/branch"}']) {
      writeFileSync(file, broken);
      request(payload);
      assert.deepEqual((await call('htr_list', { path: 'media/image' })).tools, { saved_tool: '' });
      const failed = await save();
      assert.equal(failed.error, 'invalid_library');
      assert.match(failed.message, /learned\.json/);
      assert.equal(readFileSync(file, 'utf8'), broken);
    }
    const cold = setup();
    cold.request(payload);
    assert.deepEqual((await cold.call('htr_list', { path: 'unverified' })).tools, { saved_tool: '', new_tool: '' });
    writeFileSync(file, valid);
    assert.deepEqual(await save(), { classified: 1 });
    assert.deepEqual(JSON.parse(readFileSync(file, 'utf8')), { saved_tool: 'media/image', new_tool: 'design/3d' });
  } finally {
    if (before === undefined) rmSync(file, { force: true });
    else writeFileSync(file, before);
  }
});

test('modes: strict default, hybrid threshold 15, off loads all, /htr overrides HTR_MODE, corrupt mode.json falls back', () => {
  const mfile = join(dir, 'mode.json');
  const before = existsSync(mfile) ? readFileSync(mfile, 'utf8') : undefined;
  const prevMode = process.env.HTR_MODE;
  try {
    rmSync(mfile, { force: true });
    delete process.env.HTR_MODE;
    const { request, command } = setup();
    const small = formats.chat([...names, 'custom_a']);
    const coreOnly = formats.chat(['read', 'edit', 'htr_list', 'htr_load', 'htr_classify']);

    // Default strict: routes even small toolsets, but bypasses when 0 deferrable tools exist.
    assert.ok(!request(small).tools.map(t => t.function.name).includes('custom_a'));
    assert.ok(!request(coreOnly).tools.map(t => t.function.name).includes('htr_list'));

    // Explicit /htr off overrides HTR_MODE env and loads all tools directly.
    process.env.HTR_MODE = 'hybrid';
    const note = command('htr', 'off');
    assert.match(note, /off/);
    const offNames = request(small).tools.map(t => t.function.name);
    assert.ok(offNames.includes('custom_a') && !offNames.includes('htr_list'));

    // Corrupt mode.json safely falls back to strict instead of throwing.
    delete process.env.HTR_MODE;
    writeFileSync(mfile, '{broken json');
    const fresh = setup();
    assert.ok(!fresh.request(small).tools.map(t => t.function.name).includes('custom_a'));
  } finally {
    if (before === undefined) rmSync(mfile, { force: true });
    else writeFileSync(mfile, before);
    if (prevMode === undefined) delete process.env.HTR_MODE;
    else process.env.HTR_MODE = prevMode;
  }
});
