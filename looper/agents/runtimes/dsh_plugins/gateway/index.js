// Looper-shipped gateway credential: the model adapter's API key is a per-session token that lives only in this
// process's memory. Looper writes it to a pipe it inherits (the descriptor number is in LOOPER_GATEWAY_FD, which
// is removed from the environment at once), this plugin reads it to the end of the pipe and closes the descriptor,
// and the adapter resolves its key through the `credentials` service registered here. The token is therefore in no
// environment block, no file and no descriptor that outlives start-up, and the real provider key never reaches
// this process: it stays with Looper's loopback gateway, which swaps it in for each admitted request.
// Config: { keyEnv: string } the credential reference the model adapter asks for.
// Fail closed: a missing or unreadable channel registers a service that resolves nothing, so the adapter has no key
// and every model request fails before it leaves the process; the problem is reported on stderr, where the host's
// start-up check finds it.
import { closeSync, readSync } from 'node:fs'

export const name = 'looper-dsh-gateway'
export const inject = []

const MAX_TOKEN_BYTES = 4096

function readToken() {
  const raw = process.env.LOOPER_GATEWAY_FD
  delete process.env.LOOPER_GATEWAY_FD
  const fd = Number(raw)
  if (!Number.isInteger(fd) || fd < 3) throw new Error('the gateway channel is not inherited')
  const chunks = []
  let total = 0
  try {
    const buffer = Buffer.alloc(512)
    for (;;) {
      const count = readSync(fd, buffer, 0, buffer.length, null)
      if (count === 0) break
      total += count
      if (total > MAX_TOKEN_BYTES) throw new Error('the gateway channel carried too much')
      chunks.push(Buffer.from(buffer.subarray(0, count)))
    }
  } finally {
    try { closeSync(fd) } catch { /* already closed */ }
  }
  const token = Buffer.concat(chunks).toString('utf8').trim()
  if (!/^[A-Za-z0-9_-]{16,}$/.test(token)) throw new Error('the gateway channel carried no token')
  return token
}

export function apply(ctx, config) {
  let token = ''
  try {
    if (typeof config?.keyEnv !== 'string' || !config.keyEnv) throw new Error('keyEnv must be a credential reference')
    token = readToken()
  } catch (error) {
    process.stderr.write(`LOOPER_GATEWAY_DENY_ALL: ${error.message}\n`)
  }
  const ref = config?.keyEnv
  ctx.reflect.provide('credentials', {
    name: 'credentials',
    resolve: async name => (token && name === ref ? { value: token, source: 'looper-gateway' } : undefined),
    describe: async name => ({ configured: Boolean(token) && name === ref, writable: false }),
  })
}
