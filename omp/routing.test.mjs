import test from 'node:test';
import assert from 'node:assert/strict';
import { getEventListeners } from 'node:events';
import { classification } from './classify.mjs';
import { browse, catalog, catalogCache, discoveryCalls, forward, isLocalModel, nativeCall, project } from './routing.mjs';

const classify = classification({});
const execute = { name: 'htr_execute' };
const tools = ['read', 'htr_list', 'htr_inspect', 'eval', 'web_search'].map(name => ({ name, description: name }));
const request = { tools, messages: [], systemPrompt: ['# Tool Inventory\nread, htr_list, htr_inspect, eval, web_search\n# Rules\nkeep'] };

test('classification is predictable for native, extension, MCP and unknown names', () => {
  assert.equal(classify({ name: 'read' }), undefined);
  assert.equal(classify({ name: 'web_search' }).group, 'research/web');
  assert.deepEqual(classify({ name: 'sculta_mesh' }), { group: 'design/3d', pattern: 'sculta_*' });
  assert.equal(classify({ name: 'mcp__sculta_mesh' }).group, 'design/3d');
  assert.equal(classify({ name: 'new', mcpServerName: 'atlas' }).group, 'workspace/mcp');
  assert.equal(classify({ name: 'mcp__atlas_svg_draw' }).group, 'design/2d');
  assert.equal(classify({ name: 'mcp__blender_render' }).group, 'design/3d');
  assert.equal(classify({ name: 'blender_render' }).group, 'design/3d');
  assert.equal(classify({ name: 'photoshop_resize' }).group, 'design/2d');
  assert.equal(classify({ name: 'mcp__local_resize', mcpServerName: 'photoshop' }).group, 'design/2d');
  assert.equal(classify({ name: 'unknown' }).group, 'workspace/other');
});

test('adding an extension updates discovery without rewriting the schema list or the compact inventory', () => {
  const late = { name: 'new_tool', description: 'index local stars' };
  const next = { ...request, tools: [...tools, late], systemPrompt: [request.systemPrompt[0].replace('web_search', 'web_search, new_tool')] };
  const entries = catalog(next.tools, classify);
  assert.deepEqual(project(next, entries, execute), project(request, catalog(tools, classify), execute));
  assert.deepEqual(browse(entries, { query: 'stars' }).tools, [{ ...late, group: 'workspace/other' }]);
  assert.equal(browse(entries, {}).groups['workspace/other'], 1);
});

test('a routed call preserves native arguments and ID; replay does not mutate OMP history', () => {
  const entries = catalog(tools, classify);
  const call = { type: 'toolCall', name: 'htr_execute', id: '123', arguments: { name: 'eval', arguments: { code: 'print(42)' } } };
  const native = nativeCall(call, entries);
  assert.equal(native.name, 'eval');
  assert.equal(native.id, '123');
  assert.deepEqual(native.arguments, { code: 'print(42)' });
  const messages = [{ role: 'assistant', content: [native] }, { role: 'toolResult', toolName: 'eval', toolCallId: '123' }];
  const wire = project({ ...request, messages }, entries, execute);
  assert.equal(wire.messages, messages);
  const removed = tools.filter(t => t.name !== 'eval');
  const replay = project({ ...request, tools: removed, messages: JSON.parse(JSON.stringify(messages)) }, catalog(removed, classify), execute);
  assert.deepEqual(replay.messages, wire.messages);
  assert.equal(messages[1].toolName, 'eval');
  assert.equal(messages[0].content[0].name, 'eval');
});

test('disabled, core, recursive and malformed requests never translate into native calls', () => {
  const entries = catalog(tools.filter(t => t.name !== 'eval'), classify);
  for (const name of ['eval', 'read', 'htr_execute', 'htr_inspect', 'unknown']) {
    assert.equal(nativeCall({ name: execute.name, arguments: { name, arguments: {} } }, entries).name, execute.name);
  }
  for (const args of [[], null, 'bad'])
    assert.equal(nativeCall({ name: execute.name, arguments: { name: 'web_search', arguments: args } }, entries).name, execute.name);
});

test('routing never reads historical messages, even after a tool disconnects', () => {
  const messages = new Proxy([{ role: 'toolResult', toolName: 'eval', isError: true }], {
    get() { throw new Error('history read'); },
  });
  const remaining = tools.filter(t => t.name !== 'eval');
  assert.equal(project({ ...request, tools: remaining, messages }, catalog(remaining, classify), execute).messages, messages);
});

test('session catalogs are reused until reset, independent of other agents and restrictions', () => {
  const cache = catalogCache(classify);
  const full = cache.get('a', tools);
  const restricted = tools.filter(t => t.name !== 'eval');
  assert.equal(cache.get('b', restricted).has('eval'), false);
  assert.equal(cache.get('a', tools.map(t => ({ ...t }))), full);
  assert.notEqual(cache.get('b', tools), full);
  assert.equal(cache.get('a', restricted).has('eval'), false);
  assert.equal(full.has('eval'), true);
  const changed = tools.map(t => t.name === 'eval' ? { ...t, description: 'new version' } : t);
  assert.equal(cache.get('b', changed).get('eval').tool.description, 'new version');
  cache.clear();
  assert.notEqual(cache.get('b', tools), cache.get('a', tools));
  const before = cache.get('a', tools);
  cache.clear();
  assert.notEqual(cache.get('a', tools), before);
});

test('cancellation drops only the interrupted request, including late streamed calls', () => {
  const pending = discoveryCalls();
  const a = new AbortController(), b = new AbortController();
  const entries = catalog(tools, classify);
  pending.bind('list', entries, a.signal);
  pending.bind('inspect', entries, a.signal);
  pending.bind('other', entries, b.signal);
  a.abort();
  pending.bind('late', entries, a.signal);
  for (const id of ['list', 'inspect', 'late']) assert.equal(pending.take(id), undefined);
  assert.equal(pending.take('other'), entries);
  assert.equal(pending.take('other'), undefined);
  pending.bind('reset', entries, b.signal);
  pending.clear();
  assert.equal(pending.take('reset'), undefined);
});

for (const outcome of ['error event', 'thrown error', 'early exit', 'abort after done', 'normal completion']) {
  test('discovery stream: ' + outcome, async () => {
    const pending = discoveryCalls();
    const entries = catalog(tools, classify);
    const controller = new AbortController();
    const call = { type: 'toolCall', name: 'htr_list', id: 'provider-id', arguments: {} };
    const message = { content: [call] };
    async function* source() {
      yield { type: 'toolcall_end', contentIndex: 0, partial: message, toolCall: call };
      if (outcome === 'thrown error') throw new Error('stream interrupted');
      if (outcome === 'early exit') return;
      if (outcome === 'error event') yield { type: 'error', error: { errorMessage: 'interrupted' } };
      else yield { type: 'done', message };
    }
    const events = [];
    const output = { push(event) { events.push(event); }, end() { events.push({ type: 'end' }); } };
    const stream = forward(source(), output, entries, pending, controller.signal);
    if (outcome === 'thrown error') await assert.rejects(stream, /stream interrupted/);
    else await stream;
    const id = events.find(e => e.type === 'toolcall_end').toolCall.id;
    assert.equal(id, call.id);
    if (outcome === 'abort after done' || outcome === 'normal completion') {
      assert.equal(events.find(e => e.type === 'done').message.content[0].id, id);
    }
    if (outcome === 'abort after done') controller.abort();
    assert.equal(pending.take(id), outcome === 'normal completion' ? entries : undefined);
    assert.equal(pending.take(id), undefined);
    assert.equal(getEventListeners(controller.signal, 'abort').length, 0);
  });
}

test('in-place extension updates reroute new calls without changing pending catalogs', () => {
  const cache = catalogCache(classify);
  const tool = { name: 'render', description: 'old', sourceInfo: { source: 'extension' } };
  const current = () => cache.get('a', [tool]).get('render');
  const original = current();
  tool.sourceInfo.source = 'mcp';
  assert.equal(current().group, 'workspace/mcp');
  tool.mcpServerName = 'blender';
  assert.equal(current().group, 'design/3d');
  tool.description = 'new';
  assert.equal(current().tool.description, 'new');
  assert.equal(original.group, 'workspace/other');
  assert.equal(original.tool.description, 'old');
  assert.equal(original.tool.sourceInfo.source, 'extension');
});

test('browse pages do not drop the thirteenth result', () => {
  const entries = catalog(Array.from({ length: 13 }, (_, i) => ({ name: `sculta_${i}`, description: 'mesh' })), classify);
  const first = browse(entries, { query: 'design/3d' });
  const last = browse(entries, { query: 'design/3d', offset: first.nextOffset });
  assert.deepEqual([...first.tools, ...last.tools].map(t => t.name), [...entries.keys()]);
  assert.equal(last.nextOffset, undefined);
});

test('isLocalModel detects loopback, LAN, Tailscale, Docker, http:, and opt-in/out env overrides', () => {
  const prevSkip = process.env.HTR_SKIP_FIXED_PROVIDERS;
  const prevOptIn = process.env.HTR_FIXED_LOCAL;
  try {
    delete process.env.HTR_SKIP_FIXED_PROVIDERS;
    delete process.env.HTR_FIXED_LOCAL;
    assert.equal(isLocalModel({ provider: 'llamacpp-lora', baseUrl: 'http://127.0.0.1:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'ollama', baseUrl: 'http://localhost:11434/v1' }), true);
    assert.equal(isLocalModel({ provider: 'basalt', url: 'https://[::1]:4344/v1' }), true);
    assert.equal(isLocalModel({ provider: 'lan', baseUrl: 'https://192.168.1.50:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'lan10', baseUrl: 'https://10.0.0.5:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'lan172', baseUrl: 'https://172.20.1.2:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'tailscale', baseUrl: 'https://100.64.1.2:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'docker', baseUrl: 'https://ollama:11434/v1' }), true);
    assert.equal(isLocalModel({ provider: 'mdns', baseUrl: 'https://gpu-box.local:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'plainhttp', baseUrl: 'http://my-server.example.com:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'anthropic', baseUrl: 'https://api.anthropic.com/v1' }), false);
    assert.equal(isLocalModel({ provider: 'openai', baseUrl: 'https://api.openai.com/v1' }), false);
    assert.equal(isLocalModel({ provider: 'fc-cloud', baseUrl: 'https://fc-api.example.com/v1' }), false);
    assert.equal(isLocalModel({ provider: 'fd-cloud', baseUrl: 'https://fd.example.com/v1' }), false);
    assert.equal(isLocalModel({ provider: 'ipv6-ula', baseUrl: 'https://[fd12:3456::1]:8090/v1' }), true);
    assert.equal(isLocalModel({ provider: 'custom' }), false);

    // Explicit opt-in: HTR_FIXED_LOCAL=1 allows local models to use -Fixed.
    process.env.HTR_FIXED_LOCAL = '1';
    assert.equal(isLocalModel({ provider: 'basalt', baseUrl: 'http://127.0.0.1:4344/v1' }), false);

    // Provider skip list still wins even if HTR_FIXED_LOCAL=1.
    process.env.HTR_SKIP_FIXED_PROVIDERS = 'llamacpp-lora, my-local';
    assert.equal(isLocalModel({ provider: 'llamacpp-lora', baseUrl: 'https://tunnel.example.com/v1' }), true);
    assert.equal(isLocalModel({ provider: 'anthropic', baseUrl: 'https://api.anthropic.com/v1' }), false);
  } finally {
    if (prevSkip === undefined) delete process.env.HTR_SKIP_FIXED_PROVIDERS;
    else process.env.HTR_SKIP_FIXED_PROVIDERS = prevSkip;
    if (prevOptIn === undefined) delete process.env.HTR_FIXED_LOCAL;
    else process.env.HTR_FIXED_LOCAL = prevOptIn;
  }
});
