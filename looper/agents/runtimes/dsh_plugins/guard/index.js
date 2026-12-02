// Looper-shipped guard: the model-visible tool set is an allowlist, never a denylist chasing the installed
// composition (the runner does the same with tools.restrict in runners/dsh/src/session.ts). Config:
// { allow: string[], roots: string[], cwd: string, readOnly: boolean }.
import { canonicalRoots, pathGuard } from '../common/paths.js'

export const name = 'looper-dsh-guard'
export const inject = ['tools', 'agents']

export function apply(ctx, config) {
  const allow = config?.allow
  if (!Array.isArray(allow) || !allow.every(item => typeof item === 'string')) {
    throw new Error('looper guard: allow must be a list of tool names')
  }
  const session = { cwd: config.cwd, roots: canonicalRoots(config.roots ?? [config.cwd]) }
  const allowed = new Set(allow)
  // restrict() needs an agent-scoped context; a throw here fails the agent's creation, so a session never
  // starts with a wider tool set than the role's.
  ctx.on('agent/created', ({ agent }) => { agent.ctx.tools.restrict({ allow }) })
  ctx.tools.guard(execution => allowed.has(execution.name) ? pathGuard(session, execution)
    : config.readOnly ? 'LOOPER_READ_ONLY: tool is not allowed in a read-only run'
      : 'LOOPER_TOOL: ' + execution.name + ' is not enabled for this session')
}
