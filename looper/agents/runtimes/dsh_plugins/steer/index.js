// Looper-shipped steer: delivers messages Looper queued for this session into the turn that is running.
// Config: { url: string (loopback), token: string, pollMs?: number }.
// Pull only. The token fetches this session's messages and hands ids back; there is nothing here that enqueues.
// agent.steer is called only while the agent is running a turn, in the same tick as the check: on an idle agent
// steer() would open a turn of its own, so a message that arrives idle is handed back to Looper instead.
// Each message is given the id Looper chose and the source kind 'looper-steer'; Looper counts it delivered only when
// it sees that user/message event itself, so an id this plugin applied twice is skipped (applied set).
export const name = 'looper-dsh-steer'
export const inject = ['agents']

const LOOPBACK = new Set(['127.0.0.1', 'localhost', '[::1]'])
const SOURCE = 'looper-steer'

export function apply(ctx, config) {
  let target
  try { target = new URL(config?.url) } catch { target = null }
  if (!target || target.protocol !== 'http:' || !LOOPBACK.has(target.hostname)
      || typeof config.token !== 'string' || !config.token) {
    // Not usable: stay inert (and say so where the host's start-up check reads) rather than throw and drop the entry.
    process.stderr.write('LOOPER_STEER_INERT: url must be a loopback http address and token a string\n')
    return
  }
  const pollMs = Number.isInteger(config.pollMs) && config.pollMs > 0 ? config.pollMs : 250
  const headers = { authorization: 'Bearer ' + config.token }
  const applied = new Set()
  let agent = null, running = false, timer = null, busy = false

  const call = (path, init) => fetch(new URL(path, target), { ...init, headers: { ...headers, ...init?.headers },
    signal: AbortSignal.timeout(2000) })
  async function handBack(ids) {
    if (!ids.length) return
    try {
      await call('/api/agent/v1/steer/return', { method: 'POST', body: JSON.stringify({ ids }),
        headers: { 'content-type': 'application/json' } })
    } catch { /* Looper offers them again after its resend delay */ }
  }
  async function poll() {
    if (busy || !running) return
    busy = true
    try {
      const response = await call('/api/agent/v1/steer', { method: 'GET' })
      if (!response.ok) return
      const { messages } = await response.json()
      if (!Array.isArray(messages)) return
      const back = []
      for (const message of messages) {
        if (typeof message?.id !== 'string' || typeof message.text !== 'string' || applied.has(message.id)) continue
        // Synchronous from this check to steer(): the status flag cannot change in between.
        if (running && agent) {
          applied.add(message.id)
          agent.steer({ id: message.id, role: 'user', content: [{ type: 'text', text: message.text }],
            source: { kind: SOURCE } })
        } else back.push(message.id)
      }
      await handBack(back)
    } catch { /* the next poll tries again */ } finally { busy = false }
  }
  ctx.on('agent/status', ({ agent: current, status }) => {
    running = status === 'running'
    if (running) {
      agent = current
      timer ??= setInterval(poll, pollMs)
      timer.unref?.()
    } else if (timer) { clearInterval(timer); timer = null }
  })
  ctx.effect(() => () => { if (timer) clearInterval(timer) })
}
