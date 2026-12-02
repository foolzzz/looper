// Looper-shipped guard: the model-visible tool set is an allowlist, never a denylist chasing the installed
// composition (the runner does the same with tools.restrict in runners/dsh/src/session.ts). Config:
// { allow: string[], roots: string[], cwd: string }.
// Fail closed: DSH keeps serving when an optional entry throws while it activates, and drops what the entry had
// registered, so a throw here would leave the session unrestricted. A config the guard cannot use therefore does
// not throw: it stays active in deny-all mode (no tool allowed, every call refused) and says so on stderr, where
// the host's start-up check finds it.
import { canonicalRoots, pathGuard } from '../common/paths.js'

export const name = 'looper-dsh-guard'
export const inject = ['tools', 'agents']

export function apply(ctx, config) {
  let allowed = new Set()
  let session
  // restrict() needs an agent-scoped context; a throw here fails the agent's creation, so a session never
  // starts with a wider tool set than the role's.
  ctx.on('agent/created', ({ agent }) => { agent.ctx.tools.restrict({ allow: [...allowed] }) })
  ctx.tools.guard(execution => allowed.has(execution.name) ? pathGuard(session, execution)
    : 'LOOPER_TOOL: ' + execution.name + ' is not enabled for this session')
  try {
    const allow = config?.allow
    if (!Array.isArray(allow) || !allow.every(item => typeof item === 'string')) {
      throw new Error('allow must be a list of tool names')
    }
    session = { cwd: config.cwd, roots: canonicalRoots(config.roots ?? [config.cwd]) }
    allowed = new Set(allow)
  } catch (error) {
    process.stderr.write(`LOOPER_GUARD_DENY_ALL: ${error.message}\n`)
  }
}
