// Looper-shipped deadline for the model-visible tools other than the shell (the shell has its own, see bash/).
// Config: { timeoutS: number, tools: string[], graceMs?: number }. A call to a listed tool runs under a signal that
// aborts after timeoutS seconds; a tool that honours the signal returns its abort and the call is answered with a
// LOOPER_TOOL_TIMEOUT error. A tool that ignores the signal is not waited for beyond graceMs more (the runner's
// executor does the same with TERM then KILL for the shell). The values come from the one tool-deadlines.json that
// the runner path reads too (the host passes them in); nothing is defaulted here.
export const name = 'looper-dsh-timeouts'
export const inject = ['tools']

const positive = value => Number.isInteger(value) && value > 0

function timedOut(seconds) {
  const message = `LOOPER_TOOL_TIMEOUT: the call exceeded ${seconds}s`
  return { content: [{ type: 'text', text: 'Error: ' + message }], isError: true,
    error: { message, info: { name: 'ToolTimeoutError', code: 'LOOPER_TOOL_TIMEOUT' } } }
}

export function apply(ctx, config) {
  const tools = config?.tools
  if (!positive(config?.timeoutS) || !Array.isArray(tools) || !tools.every(item => typeof item === 'string')
      || (config.graceMs !== undefined && !positive(config.graceMs))) {
    throw new Error('looper timeouts: timeoutS must be a positive integer and tools a list of names')
  }
  const covered = new Set(tools)
  const limitMs = config.timeoutS * 1000
  const graceMs = config.graceMs ?? 2000
  ctx.on('tools/execute', async (exec, next) => {
    if (!covered.has(exec.name)) return next()
    const upstream = exec.signal
    const own = new AbortController()
    let expired = false, hard, soft
    const backstop = new Promise(resolve => {
      soft = setTimeout(() => {
        expired = true
        own.abort(new Error('LOOPER_TOOL_TIMEOUT'))
        hard = setTimeout(() => resolve(timedOut(config.timeoutS)), graceMs)
      }, limitMs)
    })
    exec.signal = AbortSignal.any([upstream, own.signal])
    try {
      const call = next()
      call.catch(() => {})  // an abandoned call must not become an unhandled rejection
      const result = await Promise.race([call, backstop])
      return expired && !upstream.aborted ? timedOut(config.timeoutS) : result
    } finally {
      clearTimeout(soft); clearTimeout(hard)
      exec.signal = upstream
    }
  })
}
