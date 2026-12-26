import { randomUUID } from 'node:crypto';
import { readdirSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs';

const learnedFile = new URL('./learned.json', import.meta.url);
const modeFile = new URL('./mode.json', import.meta.url);
const folder = new URL('.', learnedFile);
const VALID_MODES = new Set(['strict', 'hybrid', 'off']);

// Each writer publishes its own claim before checking for others. Only remove
// a dead process's unique file, never a shared lock a new writer could own.
function otherWriter(active) {
  for (const file of readdirSync(folder)) {
    const match = /^learned\.json\.([1-9]\d*)\.[a-f0-9-]{36}\.tmp$/.exec(file);
    if (!match || file === active) continue;
    try {
      process.kill(Number(match[1]), 0);
      return true;
    } catch (error) {
      if (error.code !== 'ESRCH') return true;
      try { unlinkSync(new URL(file, folder)); } catch (e) { if (e.code !== 'ENOENT') throw e; }
    }
  }
  return false;
}

function readJSON(file) {
  try {
    return JSON.parse(readFileSync(file, 'utf8'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return {};
  }
}

function library() {
  const { core, groups, namespaces } = readJSON(new URL('./classification.json', import.meta.url));
  const overrides = readJSON(new URL('./overrides.json', import.meta.url)).groups ?? {};
  const branches = new Set([...Object.keys(namespaces), ...Object.keys(groups), 'workspace/mcp']);
  const known = new Map();
  for (const source of [groups, overrides]) {
    for (const [group, names] of Object.entries(source)) {
      if (!/^[a-z0-9_-]+\/[a-z0-9_-]+$/.test(group) || group.startsWith('unverified/'))
        throw new Error(`Invalid HTR branch: ${group}`);
      branches.add(group);
      for (const name of names) if (!name.includes('*')) known.set(name, group);
    }
  }
  let learned = new Map(), stamp, invalid = false;
  const warning = 'Invalid learned.json. Using cached classifications. Repair the file before saving.';
  function refresh(force = false) {
    const stat = statSync(learnedFile, { throwIfNoEntry: false });
    const version = stat && `${stat.ino}:${stat.size}:${stat.mtimeMs}`;
    if (force || version !== stamp) {
      try {
        const data = readJSON(learnedFile);
        if (!data || typeof data !== 'object' || Array.isArray(data) ||
            !Object.values(data).every(group => branches.has(group))) throw new SyntaxError(warning);
        learned = new Map(Object.entries(data));
        invalid = false;
      } catch (error) {
        if (!(error instanceof SyntaxError)) throw error;
        if (!invalid) console.warn(`HTR: ${warning}`);
        invalid = true;
      }
      stamp = version;
    }
    return stamp;
  }
  const canvasCore = new Set(core.filter(n => n.startsWith('canvas_')));
  function lookup(name) {
    if (core.includes(name)) return;
    const mcpMatch = /^(?:mcp__canvas-reborn__|canvas-reborn\/)(canvas_[a-z0-9_]+)$/.exec(name);
    if (mcpMatch && canvasCore.has(mcpMatch[1])) return;
    return known.get(name) ?? learned.get(name) ?? 'unverified';
  }
  function save(assignments) {
    const claim = `learned.json.${process.pid}.${randomUUID()}.tmp`;
    const pendingFile = new URL(claim, folder);
    writeFileSync(pendingFile, '', { flag: 'wx' });
    let committed = false;
    try {
      if (otherWriter(claim)) return {
        error: 'library_busy',
        next: 'Nothing saved. Retry shortly for IDs still listed by htr_list with {"path":"unverified"}.',
      };
      // Revalidate the actual file before replacing it, even if metadata is unchanged.
      refresh(true);
      if (invalid) return { error: 'invalid_library', message: warning };
      for (const [id, group] of assignments) {
        if (lookup(id) !== 'unverified' || !branches.has(group)) return { error: 'invalid_classification', id };
      }
      const next = new Map([...learned, ...assignments]);
      writeFileSync(pendingFile, JSON.stringify(Object.fromEntries(next), null, 2) + '\n');
      renameSync(pendingFile, learnedFile);
      committed = true;
      return { classified: assignments.length };
    } finally {
      if (!committed) unlinkSync(pendingFile);
    }
  }
  return { lookup, refresh, save, branches: [...branches] };
}

const briefs = {
  'design/2d': 'Vector graphics and illustration', 'design/3d': 'Modeling, sculpting and rendering',
  'design/ui-ux': 'Interfaces and prototypes', 'design/cad': 'Technical drawings and models',
  'engineering/code': 'Write and analyze code', 'engineering/api': 'API clients and requests',
  'engineering/devops': 'CI and deployment', 'engineering/git': 'Repositories and version control',
  'agents/workers': 'Delegate work to agents', 'agents/inference': 'Run models',
  'research/web': 'Search and read web pages', 'research/academic': 'Papers and citations',
  'workspace/mcp': 'Other MCP integrations', 'workspace/other': 'Unclassified tools',
  'workspace/orca': 'Orca workspaces and terminals',
};

function editDistance(a, b) {
  if (a === b) return 0;
  const m = a.length, n = b.length;
  if (!m) return n;
  if (!n) return m;
  let prev = Array.from({ length: n + 1 }, (_, j) => j);
  for (let i = 1; i <= m; i++) {
    const curr = [i];
    for (let j = 1; j <= n; j++) {
      curr[j] = a[i - 1] === b[j - 1]
        ? prev[j - 1]
        : 1 + Math.min(prev[j - 1], prev[j], curr[j - 1]);
    }
    prev = curr;
  }
  return prev[n];
}

function suggestPaths(tree, rawPath) {
  const q = String(rawPath ?? '').trim().replace(/\/+$/, '').toLowerCase();
  if (!q) return [];
  const candidates = [
    ...tree.roots.keys(),
    ...[...tree.branches.keys()].filter(k => k !== 'unverified' || tree.branches.get(k).size > 0),
  ];
  const scored = [];
  const qRoot = q.split('/')[0];
  for (const cand of candidates) {
    const lc = cand.toLowerCase();
    let score = 99;
    if (lc === q) score = 0;
    else if (lc.startsWith(q) || q.startsWith(lc)) score = 1;
    else if (lc.includes(q) || q.includes(lc)) score = 2;
    else if (lc.split('/')[0] === qRoot) score = 3;
    else {
      const dist = editDistance(q, lc);
      if (dist <= 3) score = 3 + dist;
    }
    if (score < 99) scored.push([score, cand]);
  }
  scored.sort((a, b) => a[0] - b[0] || a[1].localeCompare(b[1]));
  return scored.slice(0, 5).map(([, cand]) => cand);
}

function resolveMode(overrideMode) {
  if (overrideMode && VALID_MODES.has(overrideMode)) return overrideMode;
  const envMode = String(process.env.HTR_MODE ?? '').trim().toLowerCase();
  if (VALID_MODES.has(envMode)) return envMode;
  try {
    const saved = String(readJSON(modeFile)?.mode ?? '').trim().toLowerCase();
    if (VALID_MODES.has(saved)) return saved;
  } catch {
    return 'strict';
  }
  return 'strict';
}

function saveMode(mode) {
  if (!VALID_MODES.has(mode)) throw new Error(`Invalid HTR mode: ${mode}`);
  const tmp = new URL(`./mode.json.${process.pid}.${randomUUID()}.tmp`, folder);
  try {
    writeFileSync(tmp, JSON.stringify({ mode }, null, 2) + '\n');
    renameSync(tmp, modeFile);
  } finally {
    try { unlinkSync(tmp); } catch (e) { if (e.code !== 'ENOENT') throw e; }
  }
  return mode;
}

function minDeferThreshold(mode = resolveMode()) {
  if (mode === 'off') return Infinity;
  if (mode === 'strict') return 0;
  const raw = process.env.HTR_MIN_DEFER;
  if (raw === undefined || raw === '') return 15;
  const parsed = Number(raw);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 15;
}

function directory(entries) {
  const roots = new Map(), branches = new Map();
  const unknown = new Map();
  for (const [name, { group, description }] of entries) {
    if (group === 'unverified') {
      unknown.set(name, description.slice(0, 100));
      continue;
    }
    if (!branches.has(group)) {
      const [root, topic] = group.split('/');
      if (!roots.has(root)) roots.set(root, new Map());
      roots.get(root).set(group, briefs[group] ?? topic.replaceAll(/[-_]/g, ' '));
      branches.set(group, new Map());
    }
    branches.get(group).set(name, description.slice(0, 100));
  }
  const summary = Object.fromEntries([...roots].map(([root, topics]) =>
    [root, [...topics.keys()].map(path => path.split('/')[1]).join(', ')]));
  if (unknown.size) summary.unverified = `${unknown.size} new tools; use htr_classify`;
  branches.set('unverified', unknown);
  return { roots, branches, summary };
}

function definition(tool) {
  if (tool.type === 'function') return tool.function ?? tool;
  if (tool.input_schema) return tool;
  return tool.toolSpec;
}

function children(tool) {
  if (Array.isArray(tool.functionDeclarations)) return 'functionDeclarations';
  if (Array.isArray(tool.function_declarations)) return 'function_declarations';
  if (tool.type === 'namespace' && Array.isArray(tool.tools)) return 'tools';
}

function toolId(fn, namespace) {
  return namespace && namespace !== 'functions' ? `${namespace}/${fn.name}` : fn.name;
}

// Transform only native declarations, keeping provider wrappers and names intact.
function mapTools(tools, visit) {
  const kept = [];
  function map(tool, namespace, plain = false) {
    const fn = plain ? tool : definition(tool);
    if (!fn?.name) return tool;
    const result = visit(toolId(fn, namespace), fn);
    if (result === fn) return tool;
    if (!result || fn === tool) return result;
    return tool.function ? { ...tool, function: result } : { ...tool, toolSpec: result };
  }
  for (const tool of tools) {
    const key = children(tool);
    if (key) {
      const visible = tool[key].map(t => map(t, key === 'tools' ? tool.name : undefined, key !== 'tools')).filter(Boolean);
      if (visible.length) kept.push({ ...tool, [key]: visible });
    } else {
      const result = map(tool);
      if (result) kept.push(result);
    }
  }
  const marker = tools.at(-1)?.cache_control;
  if (marker && kept.length && !kept.at(-1).cache_control)
    kept[kept.length - 1] = { ...kept.at(-1), cache_control: marker };
  return kept;
}

export default function universal(pi) {
  if (process.env.HTR_ADAPTER !== 'legacy' && process.env.HTR_ENABLED !== '0') registerRouter(pi);
}

export function registerRouter(pi, fixed) {
  const { lookup, refresh, save, branches } = library();
  const helpers = new Set(['htr_list', 'htr_load', 'htr_classify']);
  const sessions = new Map();
  let sessionMode = null;
  const keyOf = ctx => `${ctx.sessionManager.getSessionId()}:${ctx.agent.id}`;
  for (const event of ['session_clear', 'session_switch', 'session_compact']) {
    pi.on(event, (_event, ctx) => sessions.delete(keyOf(ctx)));
  }
  pi.on('session_shutdown', () => sessions.clear());

  const wrapped = ctx => fixed && ctx.model?.api === fixed.api;

  pi.on('before_provider_request', ({ payload }, ctx) => {
    const container = payload?.config?.tools ? 'config' : payload?.toolConfig?.tools ? 'toolConfig' : null;
    const body = container ? payload[container] : payload;
    if (wrapped(ctx)) return;
    const key = keyOf(ctx);
    const state = sessions.get(key) ?? { loaded: new Set() };
    state.available = false;
    if (!Array.isArray(body?.tools)) return;
    const choice = body.tool_choice ?? body.toolChoice;
    const config = body.toolConfig ?? body.tool_config;
    if ((choice && choice !== 'auto' && choice.type !== 'auto' && !choice.auto) ||
        config?.functionCallingConfig?.allowedFunctionNames || config?.function_calling_config?.allowed_function_names) return;
    const version = refresh();
    const offered = new Map();
    const present = new Set();
    let changed = false;
    function collect(fn, namespace) {
      if (!fn?.name) return;
      const id = toolId(fn, namespace);
      // The original transport calls onPayload with its own API, not the wrapper's.
      if (helpers.has(id) || (fixed && id === 'htr_execute')) { present.add(id); return; }
      const group = lookup(id);
      if (!group) return;
      const old = state.entries?.get(id);
      const description = fn.description ?? '';
      if (old?.group === group && old.description === description) offered.set(id, old);
      else {
        changed = true;
        offered.set(id, { group, description });
      }
    }
    for (const tool of body.tools) {
      const field = children(tool);
      if (field === 'tools') for (const child of tool.tools) collect(definition(child), tool.name);
      else if (field) for (const child of tool[field]) collect(child);
      else collect(definition(tool));
    }
    if (present.has('htr_execute') || present.size !== helpers.size) return;
    const mode = resolveMode(sessionMode);
    const minDefer = minDeferThreshold(mode);
    if (mode === 'off' || offered.size === 0 || (minDefer > 0 && offered.size <= minDefer)) {
      const clean = mapTools(body.tools, (name, fn) => helpers.has(name) ? undefined : fn);
      return container ? { ...payload, [container]: { ...body, tools: clean } } : { ...payload, tools: clean };
    }
    state.available = true;
    if (changed || state.entries?.size !== offered.size) {
      for (const name of state.loaded) if (!offered.has(name)) state.loaded.delete(name);
      state.entries = offered;
      rebuild(state, version);
      sessions.set(key, state);
    }
    const visible = mapTools(body.tools, (name, fn) => {
      if (name === 'htr_list') return { ...fn, description: state.description };
      return offered.has(name) && !state.loaded.has(name) ? undefined : fn;
    });
    return container ? { ...payload, [container]: { ...body, tools: visible } } : { ...payload, tools: visible };
  });

  function rebuild(state, version) {
    state.version = version;
    state.tree = directory(state.entries);
    state.description = `${listDescription} Roots: ${JSON.stringify(state.tree.summary)}`;
  }
  function current(ctx) {
    const state = sessions.get(keyOf(ctx));
    if (!state?.available) return;
    const version = refresh();
    if (state.version !== version) {
      for (const [name, item] of state.entries) item.group = lookup(name);
      rebuild(state, version);
    }
    return state;
  }
  function requestState(id, ctx) {
    const entries = fixed?.pending.take(id);
    if (entries) return { entries };
    if (!wrapped(ctx)) return current(ctx);
  }
  const reply = data => ({ content: [{ type: 'text', text: JSON.stringify(data) }], details: {} });
  const z = pi.zod;
  const listDescription = 'Browse exact paths: omit path for roots, root for branches, root/topic for tool IDs. Repeat path with offset=nextOffset for more IDs. On not_found browse from roots. Use htr_load for selected IDs.';
  pi.registerTool({
    name: 'htr_list', label: 'Browse tools', loadMode: 'essential', approval: 'read',
    description: listDescription,
    parameters: z.object({ path: z.string().optional(), offset: z.number().int().min(0).optional() }),
    async execute(_id, { path = '', offset = 0 }, _signal, _update, ctx) {
      const state = requestState(_id, ctx);
      const tree = state && (state.tree ?? directory(state.entries));
      if (!tree) return reply({ error: 'No routed catalog for this provider request.' });
      if (!path) return reply({ roots: tree.summary });
      if (tree.roots.has(path)) return reply({ branches: Object.fromEntries(tree.roots.get(path)) });
      const branch = tree.branches.get(path);
      if (!branch) {
        const suggestions = suggestPaths(tree, path);
        return reply(suggestions.length ? { error: 'not_found', path, suggestions } : { error: 'not_found', path });
      }
      const page = { tools: Object.fromEntries(branch.entries().drop(offset).take(25)) };
      if (offset + 25 < branch.size) page.nextOffset = offset + 25;
      if (path === 'unverified') page.destinations = branches;
      return reply(page);
    },
  });
  pi.registerTool({
    name: 'htr_load', label: 'Load native tools', loadMode: 'essential', approval: 'read',
    description: fixed
      ? 'Load exact tool IDs. If schemas are returned, reuse until compaction and call via htr_execute. Otherwise call the loaded native tool.'
      : 'Load one or more exact tool IDs until compaction. Call native tools next turn. Unknown IDs reject the entire batch; browse with htr_list.',
    parameters: z.object({ names: z.array(z.string()).min(1) }),
    async execute(_id, { names }, _signal, _update, ctx) {
      const state = requestState(_id, ctx);
      const ids = [...new Set(names)];
      const missing = ids.filter(name => !state?.entries.has(name));
      if (missing.length) return reply({ error: 'not_found', names: missing });
      if (!state.loaded) return reply({ schemas: Object.fromEntries(ids.map(name => {
        const { tool, description } = state.entries.get(name);
        return [name, { description, parameters: fixed.schema(tool) }];
      })) });
      for (const name of ids) state.loaded.add(name);
      return reply({ loaded: ids });
    },
  });
  pi.registerTool({
    name: 'htr_classify', label: 'Classify new tools', loadMode: 'essential', strict: false,
    description: 'Save unverified tool IDs to existing branches in local JSON. Accepts exact `classifications` map OR server/prefix batch (`prefix` + `branch`, optional `dryRun: true`). Does not load or execute tools.',
    parameters: z.object({
      classifications: z.record(z.string(), z.string()).optional(),
      prefix: z.string().optional(),
      branch: z.string().optional(),
      dryRun: z.boolean().optional(),
    }),
    async execute(_id, { classifications, prefix, branch, dryRun = false }, _signal, _update, ctx) {
      const state = requestState(_id, ctx);
      if (!state?.entries) return reply({ error: 'invalid_classification' });
      let batch = [];
      if (prefix && branch) {
        const cleanPrefix = prefix.endsWith('*') ? prefix.slice(0, -1) : prefix;
        if (!cleanPrefix || !branches.includes(branch)) return reply({ error: 'invalid_classification' });
        for (const [id, item] of state.entries) {
          if (item.group === 'unverified' && id.startsWith(cleanPrefix)) batch.push([id, branch]);
        }
        if (!batch.length) return reply({ error: 'not_found', prefix, message: 'No unverified tools matched prefix' });
        if (dryRun) return reply({ dryRun: true, count: batch.length, preview: Object.fromEntries(batch) });
      } else if (classifications && typeof classifications === 'object') {
        batch = Object.entries(classifications);
      }
      if (!batch.length || batch.some(([id]) => state.entries.get(id)?.group !== 'unverified'))
        return reply({ error: 'invalid_classification' });
      return reply(save(batch));
    },
  });
  pi.registerCommand('htr', {
    description: 'HTR status, mode <strict|hybrid|off>, or explain <name>',
    handler(args, ctx) {
      const trimmed = args.trim();
      const modeArg = trimmed.match(/^(?:mode\s+)?(strict|hybrid|off)$/i)?.[1]?.toLowerCase();
      if (modeArg) {
        sessionMode = saveMode(modeArg);
        sessions.clear();
        const detail = modeArg === 'strict' ? 'always route' : modeArg === 'off' ? 'load all tools directly' : 'hybrid (threshold 15)';
        return ctx.ui.notify(`HTR mode set to ${modeArg} (${detail}).`, 'info');
      }
      const state = current(ctx);
      const name = trimmed.match(/^explain\s+(\S+)$/)?.[1];
      if (name) {
        refresh();
        return ctx.ui.notify(`${name} → ${lookup(name) ?? 'core'}`, 'info');
      }
      const mode = resolveMode(sessionMode);
      if (wrapped(ctx)) return ctx.ui.notify(`HTR [${mode}]: fixed schemas on ${ctx.model.provider}/${ctx.model.id}.`, 'info');
      ctx.ui.notify(state ? `HTR [${mode}]: ${state.entries.size} routed, ${state.loaded.size} loaded.` : `HTR [${mode}]: no routed request yet.`, 'info');
    },
  });
  if (!fixed) return;
  return function prepare(tools) {
    if (!tools || ![...helpers].every(name => tools.some(t => t.name === name))) return;
    const mode = resolveMode(sessionMode);
    if (mode === 'off') return { bypass: true, helpers };
    refresh();
    const entries = new Map();
    for (const tool of tools) {
      if (helpers.has(tool.name)) continue;
      if (tool.name === 'htr_execute') throw new Error('HTR: htr_execute name already in use');
      const group = lookup(tool.name);
      if (group) entries.set(tool.name, { tool, group, description: tool.description ?? '' });
    }
    const minDefer = minDeferThreshold(mode);
    if (minDefer > 0 && entries.size <= minDefer) return { bypass: true, helpers };
    return { entries, helpers, description: `${listDescription} Roots: ${JSON.stringify(directory(entries).summary)}` };
  };
}
