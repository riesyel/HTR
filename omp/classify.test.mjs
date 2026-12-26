import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { classification } from './classify.mjs';

const classify = classification({});
const dictionary = JSON.parse(readFileSync(new URL('./classification.json', import.meta.url), 'utf8'));

test('all built-in namespaces resolve from common MCP tool IDs and server names', () => {
  const seen = new Set();
  const groups = Object.keys(dictionary.namespaces);
  assert.ok(groups.length >= 35 && groups.length <= 50);
  for (const [group, namespaces] of Object.entries(dictionary.namespaces)) {
    assert.ok(namespaces.length > 0);
    for (const ns of namespaces) {
      const key = ns.toLowerCase().replace(/[.:-]/g, '_');
      assert.ok(!seen.has(key), ns);
      seen.add(key);
      for (const name of [`${ns}_ping`, `${ns.toUpperCase()}-ping`, `${ns}.ping`, `mcp__${ns}__ping`])
        assert.equal(classify({ name })?.group, group, name);
      assert.equal(classify({ name: 'ping', mcpServerName: ns }).group, group, ns);
    }
  }
  assert.ok(seen.size >= 300);
});

test('prefer specific products, not substrings or generic MCP prefixes', () => {
  assert.equal(classify({ name: 'mcp__github-actions__run' }).group, 'engineering/devops');
  assert.equal(classify({ name: 'MeshForge.export' }).group, 'design/3d');
  assert.equal(classify({ name: 'mcp.unlisted.run' }).group, 'workspace/mcp');
  assert.equal(classify({ name: 'notblender_run' }).group, 'workspace/other');
  assert.equal(classify({ name: 'custom_generate_image' }).group, 'design/2d');
});

test('exact personal IDs beat globs, globs beat defaults, core stays visible', () => {
  const custom = classification({ groups: { 'team/art': ['blender_*', 'custom.*', 'read'], 'team/assets': ['blender_export'] } });
  assert.equal(custom({ name: 'BLENDER_export' }).group, 'team/assets');
  assert.equal(custom({ name: 'blender_render' }).group, 'team/art');
  assert.equal(custom({ name: 'custom.draw' }).group, 'team/art');
  assert.equal(custom({ name: 'custom_draw' }).group, 'workspace/other');
  assert.equal(custom({ name: 'read' }), undefined);
  assert.throws(() => classification({ groups: { invalid: ['foo'] } }), /invalid group/);
  assert.throws(() => classification({ groups: { 'team/art': ['foo', 'Foo'] } }), /duplicate/);
});
