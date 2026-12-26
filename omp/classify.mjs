import { readFileSync } from 'node:fs';

const literal = name => typeof name === 'string' && /^[\w.:-]+$/.test(name);
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const separator = /[_.:-]+/;
const mcpPrefix = /^mcp(?:[_.:-]|$)/i;

function localOverrides() {
  try {
    return JSON.parse(readFileSync(new URL('./overrides.json', import.meta.url), 'utf8'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return {};
  }
}

function* rules(groups, allowGlob = false) {
  if (!record(groups)) throw new Error('HTR: expected an object of groups');
  for (const [group, names] of Object.entries(groups)) {
    if (!/^[a-z0-9_-]+\/[a-z0-9_-]+$/.test(group) || !Array.isArray(names))
      throw new Error(`HTR: invalid group ${group}`);
    for (const pattern of names) {
      if (!literal(pattern) && !(allowGlob && typeof pattern === 'string' && /^[\w.*:-]+$/.test(pattern)))
        throw new Error(`HTR: invalid pattern in ${group}`);
      yield { group, pattern };
    }
  }
}

// Walk only the dictionary branches that begin at a token boundary in this ID.
function namespaceIndex(namespaces) {
  const root = {};
  for (const rule of rules(namespaces)) {
    let node = root;
    for (const token of rule.pattern.toLowerCase().split(separator)) {
      if (!token) throw new Error(`HTR: invalid namespace ${rule.pattern}`);
      node.children ??= new Map();
      if (!node.children.has(token)) node.children.set(token, {});
      node = node.children.get(token);
    }
    node.rule = rule;
  }
  return name => {
    const tokens = name.split(separator);
    let best, length = 0;
    for (let start = 0; start < tokens.length; start++) {
      let node = root;
      for (let end = start; end < tokens.length; end++) {
        node = node.children?.get(tokens[end]);
        if (!node) break;
        if (!node.rule || node.rule.pattern.length <= length) continue;
        const { group, pattern } = node.rule;
        length = pattern.length;
        best = { group, pattern: (start ? '*_' : '') + pattern + (end + 1 < tokens.length ? '_*' : '') };
      }
    }
    return best;
  };
}

export function classification(overrides = localOverrides()) {
  const { core, hybrid, groups, namespaces } = JSON.parse(readFileSync(new URL('./classification.json', import.meta.url), 'utf8'));
  if (![core, hybrid].every(names => Array.isArray(names) && names.every(literal)))
    throw new Error('HTR: core and hybrid must be arrays of tool names');
  if (!record(overrides) || Object.keys(overrides).some(key => key !== 'groups'))
    throw new Error('HTR: expected overrides with groups only');

  const exact = new Map(), custom = new Map(), globs = [];
  for (const rule of rules(overrides.groups === undefined ? {} : overrides.groups, true)) {
    const key = rule.pattern.toLowerCase();
    if (key.includes('*')) {
      const match = new RegExp(`^${key.replaceAll('.', '\\.').replace(/\*+/g, '.*')}$`);
      globs.push({ match, rule });
    } else {
      if (custom.has(key)) throw new Error(`HTR: duplicate override ${key}`);
      custom.set(key, rule);
    }
  }
  for (const rule of rules(groups)) exact.set(rule.pattern.toLowerCase(), rule);
  const namespace = namespaceIndex(namespaces);
  const other = { group: 'workspace/other', pattern: 'no match' };
  const mcp = { group: 'workspace/mcp', pattern: 'MCP source' };
  const prefixed = { group: 'workspace/mcp', pattern: 'mcp_*' };
  return (tool, mode = 'gateway') => {
    if (core.includes(tool.name) || (mode === 'hybrid' && hybrid.includes(tool.name))) return;
    const name = tool.name.toLowerCase();
    if (custom.has(name)) return custom.get(name);
    for (const { match, rule } of globs) if (match.test(name)) return rule;
    const server = mode === 'gateway' && tool.mcpServerName;
    const rule = exact.get(name) ?? namespace(name);
    if (rule) return rule;
    if (server) return namespace(server.toLowerCase()) ?? mcp;
    if (mcpPrefix.test(name)) return prefixed;
    if (mcpPrefix.test(tool.sourceInfo?.source)) return mcp;
    if (mode !== 'hybrid') return other;
  };
}
