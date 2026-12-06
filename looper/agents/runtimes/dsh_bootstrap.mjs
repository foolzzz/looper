import { readFileSync, realpathSync, unlinkSync } from 'node:fs';
import childProcess from 'node:child_process';
import dgram from 'node:dgram';
import net from 'node:net';
import { syncBuiltinESMExports } from 'node:module';
import workerThreads from 'node:worker_threads';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// A tool-less runner launch names this path and nothing else. Absent on the explicit CLI path, which still
// binds DEEPSEEK_API_KEY itself and must not have that variable removed.
export const PROVIDER_KEY_FILE_ENV = 'LOOPER_DSH_KEY_FILE';
const PROVIDER_KEY_ENV = 'DEEPSEEK_API_KEY';

export function takeProviderKeyFile(env = process.env, read = readFileSync, remove = unlinkSync) {
  const path = env[PROVIDER_KEY_FILE_ENV];
  if (path === undefined) return undefined;
  delete env[PROVIDER_KEY_FILE_ENV];
  delete env[PROVIDER_KEY_ENV];
  if (typeof path !== 'string' || path === '') throw new Error('the provider key file was not named');
  let value = '';
  try {
    value = read(path, 'utf8');
  } finally {
    try { remove(path); } catch { /* already removed */ }
  }
  if (typeof value !== 'string' || value.trim() === '') throw new Error('the provider key file was empty');
  return value.trim();
}

// The required runner is the single startup boundary for Looper's contributions.
export async function createBootstrap({ executable, text, mcp = [], readOnly = false, omissions = [], noTools = false, messagesUrl, model, requestKeys = [], connect = [], maxTokens = null }) {
  const require = createRequire(realpathSync(executable));
  const load = name => import(pathToFileURL(require.resolve(`@deepseek-ai/${name}`)).href);
  const runner = await load('dsh-headless');
  if (runner.name !== 'headless-runner' || !runner.Config ||
      !Array.isArray(runner.inject) || typeof runner.apply !== 'function') {
    throw new Error('Unsupported DSH headless exports: expected Config, inject and apply');
  }
  if (noTools) {
    // Read and delete the key file before any other work, including a launch that is about to be refused.
    // The credentials service below is what the model adapter asks; the key is never copied into the environment.
    const providerKey = takeProviderKeyFile();
    // A tool-less run: no MCP client, every execution refused, one model request, and Looper's text as the
    // only system section. A launch that still carries a server is a bug upstream: refuse it, never ignore it.
    if (mcp.length) throw new Error('A tool-less DSH run cannot have MCP servers');
    // The second, version-independent gate: whatever the installed plugins register, the one request that leaves is
    // checked here, where it is sent. Its destination is the configured Messages endpoint, its body has only the
    // fields of the audited set (so never `tools`), and it is the first and only one. Each request that passes is
    // reported as one record of the output stream; the Python side requires exactly that one.
    if (typeof messagesUrl !== 'string' || typeof model !== 'string' || !Array.isArray(requestKeys)) {
      throw new Error('A tool-less DSH run needs its request gate');
    }
    // The lowest gate: a connection goes only to the configured endpoint (or, when the service runs behind one, its
    // proxy), whatever asks for it. TCP and TLS connections end in Socket.prototype.connect.
    const places = new Set(connect);
    const connectTo = net.Socket.prototype.connect;
    net.Socket.prototype.connect = function gatedConnect(...args) {
      let value = Array.isArray(args[0]) ? args[0][0] : args[0];
      const options = value !== null && typeof value === 'object' ? value : { port: value, host: typeof args[1] === 'string' ? args[1] : undefined };
      const place = options.path !== undefined ? undefined : `${String(options.host ?? 'localhost').toLowerCase()}:${Number(options.port)}`;
      if (place === undefined || !places.has(place)) throw new Error('LOOPER_NO_TOOLS: a connection to anything but the configured endpoint');
      return connectTo.apply(this, args);
    };
    // A run starts no process, thread or datagram socket either. The gates replace the properties of the built-in
    // modules (and sync the named ESM exports); a reference taken before this module ran is not reached.
    const refuse = what => function refused() { throw new Error(`LOOPER_NO_TOOLS: ${what} is not available in a tool-less run`); };
    for (const name of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork']) {
      childProcess[name] = refuse(`child_process.${name}`);
    }
    dgram.createSocket = refuse('a datagram socket');
    workerThreads.Worker = refuse('a worker thread');
    syncBuiltinESMExports();
    const allowed = new Set(requestKeys);
    const send = globalThis.fetch;
    let sent = 0;
    globalThis.fetch = async function gatedFetch(input, init) {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : undefined;
      if (url !== messagesUrl) throw new Error('LOOPER_NO_TOOLS: a request to anything but the configured Messages endpoint');
      let body;
      try { body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined; } catch { body = undefined; }
      if (body === null || typeof body !== 'object' || Array.isArray(body)) {
        throw new Error('LOOPER_NO_TOOLS: a request body that is not one JSON object');
      }
      const keys = Object.keys(body).sort();
      const extra = keys.filter(key => !allowed.has(key));
      if (extra.length) throw new Error(`LOOPER_NO_TOOLS: a request with fields outside the allowed set: ${extra.join(', ')}`);
      // The prompt is text: one user turn of text blocks, and a system of text only. No image, document or URL source.
      const texts = blocks => Array.isArray(blocks) && blocks.length > 0 && blocks.every(block =>
        block !== null && typeof block === 'object' && block.type === 'text' && typeof block.text === 'string' &&
        Object.keys(block).every(key => ['type', 'text', 'cache_control'].includes(key)) &&
        // Only the default (five-minute) ephemeral mark, never a lifetime: DSH writes no cache priced by its duration.
        (block.cache_control === undefined || (block.cache_control !== null && typeof block.cache_control === 'object' &&
          Object.keys(block.cache_control).length === 1 && block.cache_control.type === 'ephemeral')));
      const turn = Array.isArray(body.messages) && body.messages.length === 1 ? body.messages[0] : undefined;
      if (turn === undefined || turn.role !== 'user' || Object.keys(turn).some(key => !['role', 'content'].includes(key)) ||
          !(typeof turn.content === 'string' || texts(turn.content)) ||
          !(typeof body.system === 'string' || texts(body.system))) {
        throw new Error('LOOPER_NO_TOOLS: a request that is not one user turn of text under a text system prompt');
      }
      if (maxTokens !== null && !(Number.isInteger(body.max_tokens) && body.max_tokens >= 1 && body.max_tokens <= maxTokens)) {
        throw new Error('LOOPER_NO_TOOLS: a request that asks for more output than the run may pay for');
      }
      if (body.model !== model) throw new Error('LOOPER_NO_TOOLS: a request for another model than the configured one');
      if (sent > 0) throw new Error('LOOPER_NO_TOOLS: a second request');
      sent += 1;
      process.stdout.write(`${JSON.stringify({ type: 'looper_request_audit', seq: sent,
        path: new URL(url).pathname, keys, model: body.model })}\n`);
      return send.call(globalThis, input, init);
    };
    return {
      name: runner.name,
      Config: runner.Config,
      inject: [...new Set([...runner.inject, 'systemPrompt', 'tools'])],
      platformTools: new Set(),
      diagnostics: [],
      apply(ctx, config) {
        if (providerKey !== undefined) {
          const key = providerKey;
          ctx.reflect.provide('credentials', {
            name: 'credentials',
            resolve: async name => (name === PROVIDER_KEY_ENV ? { value: key, source: 'looper' } : undefined),
            describe: async name => ({ configured: name === PROVIDER_KEY_ENV, writable: false }),
          });
        }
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
