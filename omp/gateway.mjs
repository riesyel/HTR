import { AssistantMessageEventStream, streamSimple, toolWireSchema } from '@oh-my-pi/pi-ai';
import { classification } from './classify.mjs';
import { browse, catalog, catalogCache, discoveryCalls, forward, project } from './routing.mjs';

export default function gateway(pi) {
  const classify = classification();
  const cache = catalogCache(classify);
  const pending = discoveryCalls();
  for (const event of ['session_clear', 'session_switch', 'session_compact', 'session_shutdown'])
    pi.on(event, () => { cache.clear(); pending.clear(); });
  pi.on('tool_execution_end', event => { pending.take(event.toolCallId); });
  const z = pi.zod;
  const execute = {
    name: 'htr_execute', description: 'Call a deferred tool by exact name and arguments object. Use this even for native names seen in prior results. Inspect only if unsure.',
    parameters: z.object({ name: z.string(), arguments: z.record(z.string(), z.unknown()) }),
  };
  function reply(data) {
    return { content: [{ type: 'text', text: JSON.stringify(data) }], details: {} };
  }
  pi.registerTool({
    name: 'htr_list', label: 'Browse tools', loadMode: 'essential', approval: 'read',
    description: 'List groups with no query, or find deferred tools by category or keyword. Use nextOffset for more.',
    parameters: z.object({ query: z.string().optional(), offset: z.number().int().min(0).optional() }),
    async execute(id, params) {
      const entries = pending.take(id);
      return reply(entries ? browse(entries, params) : { error: 'No HTR request catalog available.' });
    },
  });
  pi.registerTool({
    name: 'htr_inspect', label: 'Inspect tool', loadMode: 'essential', approval: 'read',
    description: 'Get the schema for one deferred tool by exact name. Reuse it until compaction.',
    parameters: z.object({ name: z.string() }),
    async execute(id, { name }) {
      const entry = pending.take(id)?.get(name);
      if (!entry) return reply({ error: 'Not deferred or unavailable. Use htr_list.' });
      return reply({ name, group: entry.group, description: entry.tool.description, parameters: toolWireSchema(entry.tool) });
    },
  });
  pi.registerCommand('htr', {
    description: 'Explain automatic tool classification: /htr explain <name>',
    handler(args, ctx) {
      const name = args.trim().match(/^explain\s+(\S+)$/)?.[1];
      if (!name) return ctx.ui.notify('Use /htr explain <name>', 'info');
      const tool = pi.getActiveTools().includes(name) && pi.getAllTools().find(t => t.name === name);
      const entry = catalog([tool || { name }], classify).get(name);
      const route = entry ? `${entry.group} (rule: ${entry.pattern})` : 'core';
      ctx.ui.notify(`${name} → ${route}${tool ? '' : ' [name preview; not enabled]'}`, 'info');
    },
  });
  pi.registerProvider('htr-muse', {
    api: 'htr-muse-api', baseUrl: 'http://127.0.0.1:8099/v1', apiKey: 'local',
    models: [{ id: 'muse-v32', name: 'Muse V3.2 HTR', reasoning: false, input: ['text'],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 262144, maxTokens: 16384 }],
    streamSimple(model, context, options) {
      const local = { ...model, api: 'openai-completions' };
      if (!context.tools?.some(t => t.name === 'htr_list') || !context.tools.some(t => t.name === 'htr_inspect'))
        return streamSimple(local, context, options);
      if (context.tools.some(t => t.name === execute.name)) throw new Error('HTR: htr_execute name already in use');
      const entries = cache.get(options?.sessionId, context.tools);
      const source = streamSimple(local, project(context, entries, execute), options);
      const output = new AssistantMessageEventStream();
      forward(source, output, entries, pending, options?.signal).catch(error => output.fail(error));
      return output;
    },
  });
}
