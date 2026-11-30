import { realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// The required runner is the single startup boundary for Looper's contributions.
export async function createBootstrap({ executable, text, mcp = [], readOnly = false, omissions = [], noTools = false }) {
  const require = createRequire(realpathSync(executable));
  const load = name => import(pathToFileURL(require.resolve(`@deepseek-ai/${name}`)).href);
  const runner = await load('dsh-headless');
  if (runner.name !== 'headless-runner' || !runner.Config ||
      !Array.isArray(runner.inject) || typeof runner.apply !== 'function') {
    throw new Error('Unsupported DSH headless exports: expected Config, inject and apply');
  }
  if (noTools) {
    // A tool-less run: no MCP client, every execution refused, one model request, and Looper's text as the
    // only system section. A launch that still carries a server is a bug upstream: refuse it, never ignore it.
    if (mcp.length) throw new Error('A tool-less DSH run cannot have MCP servers');
    return {
      name: runner.name,
      Config: runner.Config,
      inject: [...new Set([...runner.inject, 'systemPrompt', 'tools'])],
      platformTools: new Set(),
      diagnostics: [],
      apply(ctx, config) {
        ctx.tools.guard(execution => `LOOPER_NO_TOOLS: ${execution.name} is not available in a tool-less run`);
        // The configuration lists what to disable, so a plugin it does not know could still register a tool. Before
        // the one request, require both the global registry and the calling agent's own view (where an agent-scoped
        // registration lives) to be empty: anything registered stops the run unsent.
        const registered = agent => ctx.tools.view().visible.size + (agent ? ctx.tools.view(agent).visible.size : 0);
        ctx.on('agent/pre-step', async (payload, next) =>
          payload.step > 1 || registered(payload.agent) > 0 ? { kind: 'reject' } : next());
        ctx.systemPrompt.section({ name: 'looper', order: 20000, text, interpolate: false, complete: true });
        return runner.apply(ctx, config);
      },
    };
  }
  const client = mcp.length ? await load('dsh-mcp-client') : undefined;
  if (client && (!client.Config || !Array.isArray(client.inject) || typeof client.apply !== 'function')) {
    throw new Error('Unsupported DSH MCP exports: expected Config, inject and apply');
  }
  // Export the registration difference, never a prefix-based permission. The guard consumes this exact set.
  const platformTools = new Set();
  const diagnostics = [];
  const guard = ctx => {
    if (!readOnly) return;
    // Snapshot the validated registration difference; exported diagnostics cannot widen permissions.
    const allowed = new Set(['read', 'glob', 'grep', ...platformTools]);
    ctx.tools.guard(execution => allowed.has(execution.name) ? undefined :
      'LOOPER_READ_ONLY: tool is not allowed in a read-only run');
  };
  const registerPrompt = ctx => ctx.systemPrompt.section({ name: 'looper', order: 20000, text, interpolate: false });
  const resolveRefs = refs => Object.fromEntries(Object.entries(refs ?? {}).map(([key, reference]) => {
    if (!Object.hasOwn(process.env, reference)) throw new Error('Missing run MCP environment reference');
    return [key, process.env[reference]];
  }));
  return {
    name: runner.name,
    Config: runner.Config,
    inject: [...new Set([...runner.inject, ...(client?.inject ?? []), 'systemPrompt', ...(readOnly ? ['tools'] : [])])],
    platformTools,
    diagnostics,
    apply: client ? async function apply(ctx, config) {
      platformTools.clear();
      diagnostics.length = 0;
      diagnostics.push(...omissions.map(row => ({serverName: row.name, status: 'omitted', reason: row.reason})));
      const names = new Set();
      for (const server of mcp) {
        if (names.has(server.serverName)) throw new Error('Duplicate MCP serverName');
        names.add(server.serverName);
      }
      // Mount the platform first so its exact registration difference cannot include optional catalog tools.
      for (const server of [...mcp].sort((a, b) => Number(b.serverName === 'looper') - Number(a.serverName === 'looper'))) {
        const { envRefs, headerRefs, requiredTools, expectedTools, toolGroups, ...options } = server;
        const own = server.serverName === 'looper';
        if (readOnly && !own) {
          diagnostics.push({ serverName: server.serverName, status: 'omitted',
            reason: 'external MCP omitted in a read-only run' });
          continue;
        }
        try {
          const before = new Set(ctx.tools.view().visible.keys());
          const resolved = client.Config({ ...options, env: resolveRefs(envRefs), headers: resolveRefs(headerRefs),
            failOnStartupError: true });
          // Do not mount an optional Cordis entry: its rejected activation would not fail the required runner.
          await client.apply(ctx, resolved);
          if (own) {
            const added = [...ctx.tools.view().visible.keys()].filter(name => !before.has(name)).sort();
            // Shared resource tools arrive with the first server. They are outside the
            // bridge contract and must not widen the read-only guard.
            const resourceTools = new Set(['list_mcp_resources', 'list_mcp_resource_templates', 'read_mcp_resource']);
            const published = added.filter(name => !resourceTools.has(name));
            const expected = new Set(expectedTools.map(name => `mcp__looper__${name}`));
            const has = name => published.includes(`mcp__looper__${name}`);
            if (!published.length || published.some(name => !expected.has(name)) ||
                requiredTools.some(name => !has(name)) ||
                toolGroups.some(group => group.any.some(has) && !group.all.every(has))) {
              throw new Error('Looper MCP tool set does not match the platform contract');
            }
            for (const name of published) platformTools.add(name);
          }
        } catch {
          if (own) throw new Error('Required Looper MCP bridge failed to become ready');
          diagnostics.push({ serverName: server.serverName, status: 'failed' });
          ctx.logger.warn(`Optional MCP server ${server.serverName} failed to become ready`);
        }
      }
      guard(ctx);
      registerPrompt(ctx);
      return runner.apply(ctx, config);
    } : function apply(ctx, config) {
      guard(ctx);
      registerPrompt(ctx);
      return runner.apply(ctx, config);
    },
  };
}
