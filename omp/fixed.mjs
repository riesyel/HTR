import { AssistantMessageEventStream, streamSimple, toolWireSchema } from '@oh-my-pi/pi-ai';
import { registerRouter } from './universal.mjs';
import { discoveryCalls, forward, project } from './routing.mjs';

const api = 'htr-fixed-api';

export default function fixed(pi) {
  if (process.env.HTR_ADAPTER === 'legacy' || process.env.HTR_ENABLED === '0') return;
  const pending = discoveryCalls();
  const prepare = registerRouter(pi, { pending, schema: toolWireSchema, api });
  pi.on('tool_execution_end', event => { pending.take(event.toolCallId); });
  pi.on('session_shutdown', () => pending.clear());
  const z = pi.zod;
  // This declaration exists only on the wire. OMP approves the actual native call.
  const execute = {
    name: 'htr_execute',
    description: 'Call a deferred tool by exact ID with its native arguments. Use htr_load if its parameters are unknown.',
    parameters: z.object({ name: z.string(), arguments: z.record(z.string(), z.unknown()) }),
  };
  // Register an API only, not a catalog or a second set of credentials.
  pi.registerProvider('htr', {
    api,
    streamSimple({ htrApi, ...model }, context, options) {
      const original = { ...model, api: htrApi };
      const catalog = prepare(context.tools);
      if (!catalog || (options?.toolChoice && options.toolChoice !== 'auto'))
        return streamSimple(original, context, options);
      if (catalog.bypass) {
        const tools = context.tools.filter(t => !catalog.helpers.has(t.name));
        const inventory = tools.map(t => t.name).join(', ');
        const systemPrompt = context.systemPrompt?.map(block =>
          block.replace(/^# Tool Inventory\r?\n[^\r\n]+/m, () => `# Tool Inventory\n${inventory}`));
        return streamSimple(original, { ...context, tools, systemPrompt }, options);
      }
      const { entries, helpers, description } = catalog;
      const wire = project(context, entries, execute);
      const index = wire.tools.findIndex(t => t.name === 'htr_list');
      wire.tools[index] = { ...wire.tools[index], description };
      const source = streamSimple(original, wire, options);
      const output = new AssistantMessageEventStream();
      forward(source, output, entries, pending, options?.signal, helpers).catch(error => output.fail(error));
      return output;
    },
  });

  // API-only selection is session-local. Pi-native bypasses custom APIs.
  async function wrap(_event, ctx) {
    const model = ctx.model;
    if (!model || model.api === api || model.transport === 'pi-native') return;
    await pi.setModel({ ...model, htrApi: model.api, api });
  }
  pi.on('session_start', wrap);
  pi.on('before_agent_start', wrap);
}
