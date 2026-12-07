// Looper-shipped guard: the model-visible tool set is an allowlist, never a denylist chasing the installed
// composition (the runner does the same with tools.restrict in runners/dsh/src/session.ts). Config:
// { allow: string[], roots: string[], cwd: string, maxRequests?: number, readOnly?: boolean }.
// readOnly: the session may only read. The allowlist must then be a subset of READ_TOOLS: a list that names the
// shell, a file writer or any other tool is a config the guard will not use (deny-all, as for any unusable config),
// and a call outside the list is refused with the read-only denial the runner path uses.
// maxRequests: model requests are counted here, in the process, before a request leaves it: request number
// maxRequests + 1 is refused (and says so on stderr), so the endpoint never receives it. Every model call counts,
// the conversation's and the session's own helper calls alike, so the limit can only be tighter than the host's count.
// Fail closed: DSH keeps serving when an optional entry throws while it activates, and drops what the entry had
// registered, so a throw here would leave the session unrestricted. A config the guard cannot use therefore does
// not throw: it stays active in deny-all mode (no tool allowed, every call refused) and says so on stderr, where
// the host's start-up check finds it.
import { canonicalRoots, pathGuard } from '../common/paths.js'

export const name = 'looper-dsh-guard'
export const inject = ['tools', 'agents']

const READ_TOOLS = new Set(['read', 'glob', 'grep'])
const READ_ONLY_DENIAL = 'LOOPER_READ_ONLY: tool is not allowed in a read-only run'

export function apply(ctx, config) {
  let allowed = new Set()
  let session
  let readOnly = false
  // restrict() needs an agent-scoped context; a throw here fails the agent's creation, so a session never
  // starts with a wider tool set than the role's.
  ctx.on('agent/created', ({ agent }) => { agent.ctx.tools.restrict({ allow: [...allowed] }) })
  ctx.tools.guard(execution => allowed.has(execution.name) ? pathGuard(session, execution)
    : readOnly ? READ_ONLY_DENIAL : 'LOOPER_TOOL: ' + execution.name + ' is not enabled for this session')
  let requests = 0
  let limit = 0
  ctx.on('llm/stream', (options, next) => {
    if (limit > 0 && ++requests > limit) {
      process.stderr.write(`LOOPER_REQUEST_LIMIT: ${limit}\n`)
      throw new Error('LOOPER_REQUEST_LIMIT: the run reached its limit of ' + limit + ' model requests')
    }
    return next()
  })
  try {
    const allow = config?.allow
    if (!Array.isArray(allow) || !allow.every(item => typeof item === 'string')) {
      throw new Error('allow must be a list of tool names')
    }
    if (config.readOnly !== undefined && typeof config.readOnly !== 'boolean') throw new Error('readOnly must be a boolean')
    if (config.readOnly === true) {
      readOnly = true  // set first: even a refused config must answer with the read-only denial
      if (!allow.every(item => READ_TOOLS.has(item))) throw new Error('a read-only session may allow only read, glob and grep')
    }
    session = { cwd: config.cwd, roots: canonicalRoots(config.roots ?? [config.cwd]) }
    const max = config.maxRequests
    if (max !== undefined && !(Number.isInteger(max) && max > 0)) throw new Error('maxRequests must be a positive integer')
    allowed = new Set(allow)
    limit = max ?? 0
  } catch (error) {
    process.stderr.write(`LOOPER_GUARD_DENY_ALL: ${error.message}\n`)
  }
}
