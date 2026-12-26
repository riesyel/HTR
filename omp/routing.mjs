const gateway = new Set(['htr_list', 'htr_inspect', 'htr_execute']);

export function catalog(tools, classify) {
  const entries = new Map();
  for (const tool of tools) {
    if (gateway.has(tool.name)) continue;
    const route = classify(tool);
    if (route) entries.set(tool.name, { tool, ...route });
  }
  return entries;
}

export function browse(entries, { query = '', offset = 0 }) {
  const term = query.trim().toLowerCase();
  if (!term) {
    const counts = {};
    for (const { group } of entries.values()) counts[group] = (counts[group] ?? 0) + 1;
    return { groups: counts };
  }
  const tools = [];
  let skipped = 0;
  for (const [name, { group, tool }] of entries) {
    if (!`${group} ${name} ${tool.description}`.toLowerCase().includes(term)) continue;
    if (skipped++ < offset) continue;
    if (tools.length === 12) return { tools, nextOffset: offset + tools.length };
    tools.push({ name, group, description: tool.description.slice(0, 100) });
  }
  return { tools };
}

// OMP binds the extension separately for each agent. Reuse only an unchanged
// tool list; a restricted request must never inherit a wider catalog.
export function catalogCache(classify) {
  const sessions = new Map();
  return {
    get(sessionId, tools) {
      const cached = sessions.get(sessionId);
      if (cached && tools.length === cached.tools.length && tools.every((t, i) => {
        const old = cached.tools[i];
        return t.name === old.name && t.parameters === old.parameters &&
          t.description === old.description && t.mcpServerName === old.mcpServerName &&
          t.sourceInfo?.source === old.sourceInfo?.source;
      })) return cached.entries;
      // Extensions may reuse and mutate the same tool and sourceInfo objects.
      const snapshot = tools.map(t => ({ ...t, sourceInfo: t.sourceInfo && { ...t.sourceInfo } }));
      const entries = catalog(snapshot, classify);
      sessions.set(sessionId, { tools: snapshot, entries });
      return entries;
    },
    clear() { sessions.clear(); },
  };
}

export function discoveryCalls() {
  const calls = new Map();
  function take(id) {
    const call = calls.get(id);
    if (!call) return;
    calls.delete(id);
    call.signal?.removeEventListener('abort', call.cancel);
    return call.entries;
  }
  return {
    bind(id, entries, signal) {
      // Keep the provider's replay ID unless another live request owns it.
      if (!id || calls.has(id)) id = crypto.randomUUID();
      if (!signal?.aborted) {
        const cancel = () => { take(id); };
        calls.set(id, { entries, signal, cancel });
        signal?.addEventListener('abort', cancel, { once: true });
      }
      return id;
    },
    take,
    clear() { for (const id of calls.keys()) take(id); },
  };
}

export function project(context, entries, execute) {
  const tools = context.tools.filter(t => !entries.has(t.name));
  tools.push(execute);
  const inventory = tools.map(t => t.name).join(', ');
  const systemPrompt = context.systemPrompt?.map(block => block.replace(/^# Tool Inventory\r?\n[^\r\n]+/m,
    () => `# Tool Inventory\n${inventory}`));
  return { ...context, tools, systemPrompt };
}

// Translate only calls to tools OMP offered on this request. OMP owns validation,
// approvals and execution. An invalid envelope is not a registered OMP tool.
export function nativeCall(call, entries) {
  if (call.name !== 'htr_execute') return call;
  const { name, arguments: args } = call.arguments ?? {};
  if (!entries.has(name) || !args || typeof args !== 'object' || Array.isArray(args)) return call;
  return { type: 'toolCall', id: call.id, name, arguments: args };
}

const legacyDiscovery = new Set(['htr_list', 'htr_inspect']);

export async function forward(source, output, entries, pending, signal, helpers = legacyDiscovery) {
  const translated = new Map();
  function translate(call, index) {
    if (translated.has(index)) return translated.get(index);
    let target = nativeCall(call, entries);
    if (helpers.has(target.name)) {
      const id = pending.bind(target.id, entries, signal);
      if (id !== target.id) target = { ...target, id };
    }
    translated.set(index, target);
    return target;
  }
  let completed = false;
  try {
    for await (const event of source) {
      // Wait for the complete target before exposing it to OMP's approval UI.
      if (event.type === 'toolcall_start' || event.type === 'toolcall_delta') continue;
      if (event.type === 'toolcall_end') {
        const { contentIndex, partial } = event;
        const toolCall = translate(event.toolCall, contentIndex);
        const content = partial.content.slice();
        content[contentIndex] = toolCall;
        const block = { contentIndex, partial: { ...partial, content } };
        output.push({ ...block, type: 'toolcall_start' });
        output.push({ ...block, type: 'toolcall_delta', delta: JSON.stringify(toolCall.arguments) });
        output.push({ ...block, type: 'toolcall_end', toolCall });
      } else if (event.type === 'done') {
        const content = event.message.content.map((c, i) => c.type === 'toolCall' ? translate(c, i) : c);
        output.push({ ...event, message: { ...event.message, content } });
        completed = true;
      } else output.push(event);
    }
    output.end();
  } finally {
    if (!completed) {
      for (const call of translated.values())
        if (helpers.has(call.name)) pending.take(call.id);
    }
  }
}
