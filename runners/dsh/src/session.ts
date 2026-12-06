/** Agent-scoped sessions in one composition; credentials live only in route closures. */
import { randomUUID } from 'node:crypto';
import { lstat, stat, realpath, readdir, rm } from 'node:fs/promises';
import { isAbsolute, join, relative, sep } from 'node:path';
import { addSecret, diagnostic, onShutdown, RpcError, scrub } from '../../common/rpc.ts';
import { consultDefaults, ctx, dsh, environment } from './sdk.ts';
import { cancelTurn, onEvent, type Turn } from './turn.ts';
import { killProcesses, pathGuard, registerBash } from './exec.ts';
import type { Registration } from './tools.ts';

export type Session = {
  id: string; key: string; role: string; cwd: string; roots: string[]; env: Record<string, string>;
  home: string; limits: { tool_timeout_s: number; max_requests_per_turn: number };
  accountId: string; model: string; wireModel: string; route: string; routeOwner: any;
  handle: any; agent: any; agentCtx: any; builtin: string[]; readOnly: boolean;
  ephemeral: boolean; fork: boolean; processes: Set<number>; platformTools: Map<string, Registration>;
  allowed: Set<string>; turn: Turn | null; activeRequest: string | null; closing: boolean;
  confinement: ShellConfinement | null; denyPaths: string[];
};
export const SESSION_CAP = 32;
export type ShellConfinement =
  | { mode: 'off' }
  | { mode: 'exempt'; deny_paths: string[] }
  | { mode: 'enforced'; mechanism: 'macos-seatbelt' | 'linux-bwrap' | 'linux-bwrap-fs'; prefix: string[]; deny_paths: string[] };
export const sessions = new Map<string, Session>();
const opening = new Set<string>(), loading = new Set<string>();
const closing = new Map<string, Promise<void>>();
const builtins = new Set(['read', 'glob', 'grep', 'write', 'edit', 'bash']);
let stateRoot: string;
export function configureSessions(root: string): void { stateRoot = root; }
function nonempty(value: unknown): value is string { return typeof value === 'string' && value.trim().length > 0; }
async function savedRoute(id: string): Promise<string | undefined> {
  const source = await ctx!.sessionPersistence.open(id, 'read');
  try {
    const { events } = await source.read();
    const last = events.findLast((event: any) => event.type === 'model/selection' || event.type === 'request/header');
    const route = last?.type === 'model/selection' ? last.data?.provider : last?.data?.header?.config?.provider;
    return typeof route === 'string' && /^looper-[A-Za-z0-9_-]+$/.test(route) ? route : undefined;
  } finally { await source.close(); }
}
function forkSeed(events: readonly any[]): { seed: any[]; inheritedEventCount: number } {
  const ended = events.findLast(event => event.type === 'turn/end')?.seq;
  if (ended === undefined) throw new RpcError(-32001, 'source session has no completed turn');
  // Match DSH's completed-prefix boundary: standalone events still belong to
  // the ended history. In particular, keep dropSteers replacements even when
  // another standalone event separates them from turn/end.
  let boundary = ended;
  for (const event of events.slice(ended + 1)) {
    if (event.type === 'turn/start' || event.type === 'agent/inbox/spliced'
        || (event.type === 'user/message' && event.surfaceOp === 'append')) break;
    boundary = event.seq;
  }
  return { seed: dsh.session.buildForkSeed(events, boundary), inheritedEventCount: boundary + 1 };
}
async function directory(path: unknown, noLink = false): Promise<boolean> {
  if (typeof path !== 'string' || !isAbsolute(path)) return false;
  try { return (await (noLink ? lstat(path) : stat(path))).isDirectory(); } catch { return false; }
}
function absolutePaths(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(item => typeof item === 'string' && isAbsolute(item));
}
function shellConfinement(value: unknown): ShellConfinement | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const body = value as { mode?: unknown; mechanism?: unknown; prefix?: unknown; deny_paths?: unknown };
  const keys = Object.keys(value);
  if (body.mode === 'off') return keys.length === 1 ? { mode: 'off' } : undefined;
  if (body.mode === 'exempt') {
    if (!absolutePaths(body.deny_paths) || keys.some(key => key !== 'mode' && key !== 'deny_paths')) return;
    return { mode: 'exempt', deny_paths: body.deny_paths };
  }
  if (body.mode !== 'enforced' || (body.mechanism !== 'macos-seatbelt' && body.mechanism !== 'linux-bwrap'
      && body.mechanism !== 'linux-bwrap-fs')) return;
  if (!Array.isArray(body.prefix) || !body.prefix.length || !body.prefix.every(item => typeof item === 'string')
      || !isAbsolute(body.prefix[0]) || !absolutePaths(body.deny_paths)) return;
  if (keys.some(key => !['mode', 'mechanism', 'prefix', 'deny_paths'].includes(key))) return;
  return { mode: 'enforced', mechanism: body.mechanism, prefix: body.prefix, deny_paths: body.deny_paths };
}
// A bash session names its confinement. Null means this session has no shell.
function requireShellConfinement(params: Record<string, any>): ShellConfinement | null {
  const bash = Array.isArray(params.tools?.builtin) && params.tools.builtin.includes('bash');
  if (!bash) {
    if (params.shell_confinement !== undefined) throw new RpcError(-32602, 'invalid shell confinement');
    return null;
  }
  const parsed = shellConfinement(params.shell_confinement);
  if (!parsed) throw new RpcError(-32602, 'invalid shell confinement');
  return parsed;
}
function covers(parent: string, child: string): boolean {
  const root = parent.endsWith(sep) ? parent : parent + sep;
  return child === parent || child.startsWith(root);
}
async function validate(params: Record<string, any>): Promise<{ roots: string[]; ephemeral: boolean;
  confinement: ShellConfinement | null; denyPaths: string[] }> {
  const provider = params.provider, prompt = params.system_prompt, tools = params.tools, limits = params.limits;
  // Even a rejected credential must be scrubbed before any SDK work or diagnostic.
  if (typeof provider?.api_key === 'string') addSecret(provider.api_key);
  if (!nonempty(params.session_key) || !/^[A-Za-z0-9_-]+$/.test(params.session_key)
      || !['manager', 'planner', 'worker', 'reviewer', 'task_manager'].includes(params.role)
      // Looper's platform tools are the only tools beyond the built-ins: no session loads an MCP server.
      || 'mcp_servers' in params || 'mcp' in params
      || !await directory(params.cwd) || !await directory(params.home, true) || !await directory(params.state_dir, true)
      || !Array.isArray(params.add_dirs) || !(await Promise.all(params.add_dirs.map((path: unknown) => directory(path)))).every(Boolean)
      || !params.env || typeof params.env !== 'object' || Array.isArray(params.env)
      || !Object.entries(params.env).every(([key, value]) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(key) && typeof value === 'string')
      || !provider || provider.protocol !== 'anthropic-messages'
      || !['base_url', 'model', 'api_key', 'account_id'].every(key => nonempty(provider[key]))
      || ![null, 'off', 'low', 'high', 'max'].includes(provider.effort)
      || !(provider.context_window === null || (Number.isInteger(provider.context_window) && provider.context_window > 0))
      || !prompt || typeof prompt.text !== 'string'
      || !tools || typeof tools.read_only !== 'boolean' || !Array.isArray(tools.platform)
      || !Array.isArray(tools.builtin)
      // No built-in tool at all is a routed Manager session: Looper's platform tools only.
      || !(tools.builtin.includes('read') || (tools.builtin.length === 0 && params.role === 'manager'))
      || !tools.builtin.every((name: unknown) => typeof name === 'string' && builtins.has(name))
      || !limits || !Number.isInteger(limits.tool_timeout_s) || limits.tool_timeout_s <= 0
      || !Number.isInteger(limits.max_requests_per_turn) || limits.max_requests_per_turn < 0) {
    throw new RpcError(-32602, 'invalid session parameters');
  }
  if (prompt.mode !== 'append') throw new RpcError(-32008, 'DSH requires an appended system prompt');
  if (tools.read_only && tools.builtin.some((name: string) => ['write', 'edit', 'bash'].includes(name))) {
    throw new RpcError(-32008, 'read-only sessions cannot enable write, edit or bash');
  }
  let confinement: ShellConfinement | null = null;
  confinement = requireShellConfinement(params);
  if (tools.platform.length) throw new RpcError(-32007, 'platform tools arrive with each prompt');
  if ('fork_from' in params) {
    if (!['worker', 'reviewer'].includes(params.role) || !tools.read_only) {
      throw new RpcError(-32008, 'consult forks require a read-only worker or reviewer');
    }
    if (!params.fork_from || typeof params.fork_from !== 'object' || Array.isArray(params.fork_from)
        || !nonempty(params.fork_from.session_id)) throw new RpcError(-32602, 'invalid fork source');
  }
  const roots = await Promise.all([params.cwd, ...params.add_dirs].map(path => realpath(path)));
  const denyPaths: string[] = [];
  if (confinement && confinement.mode !== 'off') {
    for (const raw of confinement.deny_paths) {
      let resolved = raw;
      try { resolved = await realpath(raw); } catch { /* A missing path is still denied by its literal. */ }
      if (roots.some(root => covers(root, resolved) || covers(resolved, root))) {
        throw new RpcError(-32602, 'invalid shell confinement');
      }
      denyPaths.push(resolved);
    }
  }
  const state = await realpath(params.state_dir);
  const leasePath = relative(join(await realpath(process.cwd()), 'sessions'), state);
  return { roots, confinement, denyPaths,
    ephemeral: leasePath !== '' && leasePath !== '..' && !leasePath.startsWith('..' + sep) && !isAbsolute(leasePath) };
}
export function getSession(params: Record<string, unknown>): Session {
  const record = sessions.get(params.session_id as string);
  if (!record || record.closing) throw new RpcError(-32001, 'session not found');
  return record;
}
export function newSession(params: Record<string, any>): Promise<object> { return compose(params, false); }
export function loadSession(params: Record<string, any>): Promise<object> { return compose(params, true); }
async function compose(params: Record<string, any>, resumed: boolean): Promise<object> {
  const validated = await validate(params);
  if (resumed && 'fork_from' in params) throw new RpcError(-32602, 'cannot load a fork');
  if (resumed && !nonempty(params.session_id)) throw new RpcError(-32602, 'invalid session id');
  // Reserve after all filesystem awaits so concurrent keys and loads cannot race admission.
  if (resumed && (sessions.has(params.session_id) || loading.has(params.session_id))) {
    throw new RpcError(-32002, 'session is already owned');
  }
  if (opening.has(params.session_key) || [...sessions.values()].some(record => record.key === params.session_key)) {
    throw new RpcError(-32002, 'session key is already owned');
  }
  if (sessions.size + opening.size >= SESSION_CAP) throw new RpcError(-32006, 'session capacity reached');
  opening.add(params.session_key);
  if (resumed) loading.add(params.session_id);
  const provider = params.provider, wireModel = provider.model.replace(/\[1m\]$/, '');
  const record: Session = { id: resumed ? params.session_id : randomUUID(), key: params.session_key,
    role: params.role, cwd: params.cwd, ...validated, env: { ...params.env }, home: params.home,
    limits: { ...params.limits }, accountId: provider.account_id, model: provider.model, wireModel,
    route: 'looper-' + params.session_key, routeOwner: undefined, handle: undefined, agent: undefined,
    agentCtx: undefined, builtin: [...params.tools.builtin], readOnly: params.tools.read_only,
    fork: 'fork_from' in params, processes: new Set(), platformTools: new Map(),
    allowed: new Set(params.tools.builtin), turn: null, activeRequest: null, closing: false };
  let started = false;
  try {
    let connection: any;
    try {
      connection = dsh.deepseek.resolveAdapterOptions({ baseURL: provider.base_url,
        reasoningEffort: provider.effort ?? 'high', models: [{ id: wireModel,
          ...(provider.context_window ? { contextWindow: provider.context_window } : {}) }] }, environment);
    } catch { throw new RpcError(-32602, 'invalid provider endpoint'); }
    const key = provider.api_key;
    if (resumed || record.fork) {
      // The saved selection names the route of the lease that wrote it. Keep that name when it is free,
      // so a resume or a fork of a closed session is not a model switch (a switch prices a compaction
      // and refuses a window too small for it); otherwise the route is pinned below.
      const saved = await savedRoute(resumed ? record.id : params.fork_from.session_id);
      if (saved && ![...sessions.values()].some(other => other.route === saved)) record.route = saved;
    }
    const consult = record.fork ? await consultDefaults(wireModel, record.route) : undefined;
    const setup = (agentCtx: any, agent: any) => {
      record.agentCtx = agentCtx;
      record.agent = agent;
      agentCtx.on('session/event', (_session: any, event: any) => onEvent(record, event));
      dsh.deepseek.registerDeepSeekProvider(agentCtx, record.route, { providerName: 'DeepSeek',
        options: () => connection,
        discoverModels: async (p: string) => connection.models.map((m: any) => dsh.deepseek.catalogModelInfo(p, m)),
        resolveAuth: async () => {
          if (record.activeRequest === null) throw new dsh.llm.LlmError('Looper did not authorize this request', 'LOOPER_UNAUTHORIZED');
          return { headers: { 'x-api-key': key, 'x-looper-request-id': record.activeRequest } };
        } });
      // A fork has the CLI consult's default guidance and declarations. Keeping
      // a declaration does not grant execution: non-read tools are inert and
      // the same session admission guard still checks every call below.
      agentCtx.systemPrompt.section({ name: 'looper', order: 20000,
        text: consult ? consult.text + '\n\n' + params.system_prompt.text : params.system_prompt.text,
        ...(consult ? { complete: true } : {}), interpolate: false });
      for (const tool of consult?.tools ?? []) {
        if (record.builtin.includes(tool.name)) continue;
        agentCtx.tools.register({ ...tool,
          output: { schema: { type: 'string' }, render: (_args: any, value: string) => [{ type: 'text', text: value }] },
          isConcurrencySafe: () => true,
          execute: () => { throw new Error('LOOPER_READ_ONLY: tool is not allowed in a read-only run'); } });
      }
      agentCtx.tools.restrict({ allow: record.builtin.filter(name => name !== 'bash') });
      registerBash(record);
      agentCtx.tools.guard((e: { name: string; arguments: any }) => record.allowed.has(e.name) ? pathGuard(record, e)
        : record.readOnly ? 'LOOPER_READ_ONLY: tool is not allowed in a read-only run'
          : 'LOOPER_TOOL: ' + e.name + ' is not enabled for this session');
    };
    const agentOptions = { provider: record.route, model: wireModel, reasoningEffort: provider.effort ?? 'high' };
    let inherited: { seed: any[]; inheritedEventCount: number } | undefined;
    if (record.fork) {
      const source = await ctx!.sessionPersistence.open(params.fork_from.session_id, 'read');
      let events: any[];
      try { ({ events } = await source.read()); } finally { await source.close(); }
      // Like dsh-subagent's seeded child: a new id owns a copied, balanced prefix.
      inherited = forkSeed(events);
    }
    started = true;
    record.handle = resumed
      ? await ctx!.agents.resume({ resumeSessionId: record.id, agentOptions, setup })
      : await ctx!.agents.create({ sessionId: record.id, meta: { cwd: record.cwd,
        ...(record.fork ? { parentSession: params.fork_from.session_id, isSeeded: true } : {}) },
        ...inherited, agentOptions, setup });
    // A recorded selection outranks the live options, so a fork or a resume of a session saved
    // under another route, model or effort would keep calling the saved one while Looper prices
    // this one. Compare all three; an unchanged fresh session records nothing extra.
    const want = { provider: record.route, model: wireModel, reasoningEffort: provider.effort ?? 'high' };
    const have = record.handle.agent.model.current();
    if (have?.provider !== want.provider || have.model !== want.model || have.reasoningEffort !== want.reasoningEffort) {
      record.handle.agent.model.select(want);
    }
    if (resumed && record.handle.agent.session.header.cwd !== record.cwd) {
      throw new RpcError(-32001, 'saved session belongs to another directory');
    }
    if (!resumed) await ctx!.sessionPersistence.flush();
    sessions.set(record.id, record);
    // The launch check: what the guard admits and which roots it confines, as the runner holds them.
    const report: { tools: string[]; roots: string[]; confinement?: { mode: string; mechanism: string | null } } = {
      tools: [...record.allowed].sort(), roots: [...record.roots] };
    if (record.confinement) report.confinement = { mode: record.confinement.mode,
      mechanism: record.confinement.mode === 'enforced' ? record.confinement.mechanism : null };
    return { session_id: record.id, ...(resumed ? { resumed: true } : {}), report };
  } catch (error) {
    let disposed = false;
    try { await record.handle?.dispose(); disposed = true; }
    catch { diagnostic('failed to dispose rejected session'); }
    finally { await record.routeOwner?.dispose(); }
    // A failed new/setup may have materialized its header before throwing.
    if (started && disposed && !resumed) await removeStored(record.id);
    if (error instanceof RpcError) throw error;
    if (error instanceof dsh.persistence.SessionPersistenceNotFoundError) throw new RpcError(-32001, 'session not found');
    if (error instanceof dsh.persistence.SessionAlreadyOwnedError) throw new RpcError(-32002, 'session is already owned');
    const message = scrub(error instanceof Error ? error.message : 'session composition failed').replace(/[\r\n]+/g, ' ').slice(0, 512);
    if (resumed && error instanceof Error && ['SessionPersistenceCorruptionError', 'SessionFormatUnsupportedError',
      'SessionFormatError', 'SessionFormatUnsupportedMigrationError'].includes(error.name)) {
      throw new RpcError(-32001, message);
    }
    throw new RpcError(-32603, message);
  } finally { opening.delete(params.session_key); if (resumed) loading.delete(params.session_id); }
}
async function removeStored(id: string): Promise<void> {
  try {
    const matches: string[] = [];
    for (const project of await readdir(stateRoot)) {
      const parent = join(stateRoot, project);
      if (!(await lstat(parent)).isDirectory()) continue;
      const candidate = join(parent, id);
      try { await lstat(candidate); matches.push(candidate); }
      catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
    }
    if (matches.length === 1 && (await lstat(matches[0])).isDirectory()) {
      await rm(matches[0], { recursive: true });
    } else diagnostic('stored session cleanup refused: expected one real directory');
  } catch { diagnostic('stored session cleanup failed'); }
}
export async function closeSession(params: Record<string, unknown>): Promise<object> {
  const record = getSession(params);
  const turn = record.turn && !record.turn.settled ? record.turn : null;
  if (turn && params.trace_id !== turn.trace) throw new RpcError(-32005, 'trace mismatch');
  // Cancellation may settle between its acknowledgement and this close. The
  // host still decodes a Turn response when closing that same trace.
  const trace = turn?.trace ?? (params.trace_id === record.turn?.trace ? record.turn?.trace : undefined);
  record.closing = true;
  if (turn) { turn.cancel = 'close'; await cancelTurn(record, turn); }
  if (sessions.has(record.id)) await release(record);
  return trace ? { session_id: record.id, trace_id: trace } : {};
}
export function release(record: Session, bounded = false): Promise<void> {
  const existing = closing.get(record.id);
  if (existing) return existing;
  record.closing = true;
  if (bounded) sessions.delete(record.id);
  const operation = (async () => {
    killProcesses(record);
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      const disposing = record.handle.dispose();
      if (!bounded) await disposing;
      else await Promise.race([disposing, new Promise<void>(resolve => { timer = setTimeout(resolve, 1000); })]);
    } finally { clearTimeout(timer); }
    await record.routeOwner?.dispose();
    if (record.ephemeral || record.fork) await removeStored(record.id);
    sessions.delete(record.id);
  })();
  closing.set(record.id, operation);
  return operation.catch(error => { record.closing = false; throw error; })
    .finally(() => { closing.delete(record.id); });
}
onShutdown(async () => {
  await Promise.all([...sessions.values()].map(async record => {
    killProcesses(record);
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      if (record.turn && !record.turn.settled) {
        record.turn.cancel = 'close';
        await cancelTurn(record, record.turn, 3000);
      }
      // EOF can arrive while an explicit close is still draining persistence.
      await Promise.race([release(record, true), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('session close timed out')), 1000);
      })]);
    } catch { diagnostic('session shutdown failed'); }
    finally { clearTimeout(timer); }
  }));
  try { await ctx?.sessionPersistence.flush(); }
  finally { await ctx?.fiber.dispose(); }
});
