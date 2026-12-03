// Looper-shipped platform tools: the role's looper_* tools registered in the sdk process, each forwarding to the
// serve's agent API (POST <url>/api/agent/v1/ops/<name>) with the run's own bearer token, exactly like the stdio
// MCP forwarder does for the other runtimes. Every validation, confirmation, level and audit decision stays in the
// serve; this plugin only forwards, bounds the answer and reports a failure in words.
// Config: { url, tools: [{ name, description, inputSchema }], turn? }. The token is read from
// DSH_LOOPER_PLATFORM_TOKEN in this process's environment (the model's shell never receives DSH_* names) and is
// never part of the patch file. Each call sends X-Looper-Call (DSH's own call id) and, when configured,
// X-Looper-Turn. The token is revoked when the run ends, so a call that arrives late is answered 401.
export const name = 'looper-dsh-platform'
export const inject = ['tools']

export const TOKEN_ENV = 'DSH_LOOPER_PLATFORM_TOKEN'
// The same bound as runtimes/api/tools.py tool_outcome: 100 KB, with the same note.
const OUTPUT_CAP = 102_400
const REQUEST_TIMEOUT_S = 120
const WAIT_MARGIN_S = 20
const WAITING_TOOLS = new Set(['looper_room_inbox', 'looper_agent_spawn', 'looper_agent_wait'])
const TOOL_NAME = /^looper_[A-Za-z0-9_]+$/
const BUILTIN = new Set(['bash', 'edit', 'glob', 'grep', 'read', 'write', 'run_code'])

// json.dumps(value, ensure_ascii=False): the text the stdio forwarder and the runner path hand the model.
export function dumps(value) {
  if (Array.isArray(value)) return '[' + value.map(dumps).join(', ') + ']'
  if (value !== null && typeof value === 'object') {
    return '{' + Object.entries(value).map(([key, item]) => JSON.stringify(key) + ': ' + dumps(item)).join(', ') + '}'
  }
  return JSON.stringify(value)
}

export function bounded(text) {
  const bytes = Buffer.from(text, 'utf8')
  if (bytes.length <= OUTPUT_CAP) return text
  const note = `\n[Looper] This result was cut from ${bytes.length} bytes to 100 KB. Ask for less (a filter, one task id).`
  let end = OUTPUT_CAP - Buffer.byteLength(note)
  while (end > 0 && (bytes[end] & 0xC0) === 0x80) end--
  return bytes.subarray(0, end).toString('utf8') + note
}

function problem(message) {
  process.stderr.write(`LOOPER_PLATFORM_DENY_ALL: ${message}\n`)
}

export function apply(ctx, config) {
  // Like the guard: a throw would leave the session without the entry's tools but still running, so a config this
  // plugin cannot use registers nothing and says so where the host's start-up check looks.
  const token = process.env[TOKEN_ENV]
  let base
  try {
    if (!token) throw new Error('no run token in the environment')
    base = new URL(config?.url)
    if (base.protocol !== 'http:' && base.protocol !== 'https:') throw new Error('url must be http or https')
    if (!Array.isArray(config.tools) || !config.tools.length) throw new Error('tools must be a non-empty list')
    const seen = new Set()
    for (const tool of config.tools) {
      if (typeof tool?.name !== 'string' || !TOOL_NAME.test(tool.name) || BUILTIN.has(tool.name) || seen.has(tool.name)
          || typeof tool.description !== 'string' || tool.inputSchema === null || typeof tool.inputSchema !== 'object'
          || Array.isArray(tool.inputSchema) || (tool.inputSchema.type !== undefined && tool.inputSchema.type !== 'object')) {
        throw new Error('a tool entry is not {name: looper_*, description, inputSchema}')
      }
      seen.add(tool.name)
    }
    if (config.turn !== undefined && (typeof config.turn !== 'string' || !config.turn || !/^[\x20-\x7e]+$/.test(config.turn))) {
      throw new Error('turn must be printable text')
    }
  } catch (error) { problem(error.message); return }
  for (const tool of config.tools) {
    ctx.tools.register({
      name: tool.name,
      description: tool.description,
      parameters: { ...tool.inputSchema, type: 'object', properties: tool.inputSchema.properties ?? {} },
      output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
      isConcurrencySafe: () => false,
      execute: (args, exec) => call(base, token, config.turn, tool.name, args, exec),
    })
  }
}

async function call(base, token, turn, toolName, args, exec) {
  if (exec.signal.aborted) throw new Error(`Stopped before Looper answered the call to ${toolName}; it may still have run.`)
  const wait = WAITING_TOOLS.has(toolName) ? args?.wait_seconds : undefined
  const seconds = Number.isFinite(wait) && wait > 0 ? Math.max(REQUEST_TIMEOUT_S, wait + WAIT_MARGIN_S) : REQUEST_TIMEOUT_S
  const timeout = AbortSignal.timeout(seconds * 1000)
  const headers = { Authorization: `Bearer ${token}`, Accept: 'application/json', 'Content-Type': 'application/json',
    'X-Looper-Call': exec.callId, ...(turn ? { 'X-Looper-Turn': turn } : {}) }
  let status, raw
  try {
    const response = await fetch(new URL(`/api/agent/v1/ops/${encodeURIComponent(toolName)}`, base), {
      method: 'POST', headers, body: JSON.stringify(args ?? {}), signal: AbortSignal.any([exec.signal, timeout]),
      redirect: 'error' })
    status = response.status
    raw = await response.text()
  } catch (error) {
    if (exec.signal.aborted) throw new Error(`Stopped before Looper answered the call to ${toolName}; it may still have run.`)
    if (timeout.aborted) {
      throw new Error(`Looper did not answer the call to ${toolName}: no answer within ${seconds} s. It may still have run, so check its effect before calling it again.`)
    }
    throw new Error(`Looper did not run the tool ${toolName}: no answer from Looper`)
  }
  let answer
  try { answer = JSON.parse(raw) } catch { answer = undefined }
  if (status !== 200) {
    const detail = answer !== null && typeof answer === 'object' && typeof answer.error === 'string' ? `: ${answer.error}` : ''
    throw new Error(`Looper did not run the tool ${toolName}: HTTP ${status}${detail}`)
  }
  if (answer === null || typeof answer !== 'object' || Array.isArray(answer)) {
    throw new Error(`Looper did not run the tool ${toolName}: its answer is not a JSON object`)
  }
  const text = bounded(dumps(answer))
  if (answer.status === 'error') throw new Error(text)
  return text
}
