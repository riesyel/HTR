import { classification } from './classify.mjs';

export default function htr(pi) {
  let mode = 'off', classify, order = new Set(), hidden = new Map(), allowed = false;
  // Concurrent tool calls must not overwrite each other's activations.
  let pending = Promise.resolve();
  function serial(action) {
    const result = pending.then(action);
    pending = result.catch(() => {});
    return result;
  }

  async function update(ctx, next, { reset = false, reload = false, activate } = {}) {
    const rules = reload || (!classify && next !== 'off') ? classification() : classify;
    const registered = new Map(pi.getAllTools().map(t => [t.name, t]));
    const active = new Set(pi.getActiveTools());
    // Never promote a merely registered tool. Restore only names deferred by this session.
    const available = new Set(active);
    for (const [name, info] of hidden) {
      if (registered.has(name) && registered.get(name).sourceInfo?.path === info.source) available.add(name);
    }
    available.delete('htr');
    const names = new Set([...order].filter(n => available.has(n)));
    for (const name of available) names.add(name);
    const deferred = new Map();
    if (next !== 'off') {
      // OMP re-enables removed shell commands as top-level schemas. Only defer
      // confirmed direct tools; leave an unfamiliar prompt format untouched.
      const direct = new Set();
      for (const block of ctx.getSystemPrompt()) {
        const inventory = /^# Tool Inventory\r?\n([^\r\n]+)/m.exec(block);
        if (inventory) {
          for (const name of inventory[1].split(', ')) direct.add(name);
          break;
        }
      }
      for (const name of names) {
        if (!hidden.has(name) && !direct.has(name)) continue;
        const tool = registered.get(name);
        if (!tool || name === activate) continue;
        if (!reset && !hidden.has(name) && order.has(name)) continue;
        const group = rules(tool, next)?.group;
        if (group) deferred.set(name, { group, source: tool.sourceInfo?.path });
      }
    }
    const visible = [...names].filter(n => !deferred.has(n));
    if (next !== 'off') visible.push('htr');
    if (visible.length !== active.size || visible.some(n => !active.has(n))) await pi.setActiveTools(visible);
    mode = next;
    classify = rules;
    order = names;
    hidden = deferred;
  }

  function status() {
    return `HTR ${mode}: ${pi.getActiveTools().length} active, ${hidden.size} deferred. ` +
      [...hidden].map(([name, { group }]) => `${group}/${name}`).join(', ');
  }

  pi.on('session_start', (_, ctx) => serial(async () => {
    const initial = process.env.HTR_MODE ?? 'hybrid';
    allowed = pi.getActiveTools().includes('htr') && ctx.agent?.kind !== 'sub';
    await update(ctx, allowed && ['hybrid', 'strict'].includes(initial) ? initial : 'off', { reset: true });
  }));
  pi.on('before_agent_start', (_, ctx) => serial(async () => {
    if (mode === 'off') return;
    await update(ctx, mode);
  }));
  for (const event of ['session_compact', 'session_switch', 'session_clear']) {
    pi.on(event, (_, ctx) => serial(async () => {
      if (mode !== 'off') await update(ctx, mode, { reset: true });
    }));
  }
  pi.registerCommand('htr', {
    description: 'HTR: on (hybrid), strict, off, status, reload',
    handler: (args, ctx) => serial(async () => {
      const action = args.trim() || 'status';
      if (!allowed) return ctx.ui.notify('HTR unavailable in this session.', 'warning');
      if (action === 'reload') await update(ctx, mode, { reset: true, reload: true });
      else if (['on', 'hybrid', 'strict', 'off'].includes(action))
        await update(ctx, action === 'on' ? 'hybrid' : action, { reset: true });
      else if (action !== 'status') return ctx.ui.notify('Use /htr on|hybrid|strict|off|reload|status', 'warning');
      ctx.ui.notify(status(), 'info');
    }),
  });
  pi.registerTool({
    name: 'htr', label: 'Discover tools', loadMode: 'essential',
    description: 'Find deferred tools by keyword or category (empty lists groups). Query an exact name to activate until compaction, then call the native tool or command.',
    parameters: pi.zod.object({ query: pi.zod.string(), offset: pi.zod.number().int().min(0).optional() }),
    async execute(_, { query, offset = 0 }, signal, onUpdate, ctx) {
      return serial(async () => {
        const key = query.trim();
        let text;
        if (mode === 'off') text = 'HTR is off.';
        else if (hidden.has(key)) {
          await update(ctx, mode, { activate: key });
          text = pi.getActiveTools().includes(key) ? `${key} active. Call it normally.` : `${key} unavailable.`;
        } else if (pi.getActiveTools().includes(key)) text = `${key} already active.`;
        else if (!key) text = [...new Set([...hidden.values()].map(t => t.group))].join(', ') || 'No deferred tools.';
        else {
          const tools = new Map(pi.getAllTools().map(t => [t.name, t]));
          const term = key.toLowerCase();
          const matches = [];
          for (const [name, { group }] of hidden) {
            const description = tools.get(name)?.description ?? '';
            if (`${group} ${name} ${description}`.toLowerCase().includes(term)) {
              matches.push(`${group}: ${name} — ${description.slice(0, 90)}`);
              if (matches.length > offset + 12) break;
            }
          }
          text = matches.slice(offset, offset + 12).join('\n') || 'No match. Use an empty query for groups.';
          if (matches.length > offset + 12) text += `\nMore: repeat with offset ${offset + 12}.`;
        }
        return { content: [{ type: 'text', text }], details: { mode } };
      });
    },
  });
}
