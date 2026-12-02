// Looper-shipped bash tool: a port of the runner's executor (runners/dsh/src/exec.ts) so the sdk path keeps
// the same behaviour as today's default runner: its own process group per call, a deadline with TERM then KILL,
// an output cap, and group cleanup even when this process dies. DSH's own tool-bash stays disabled.
// This is not a sandbox: the command runs as the operator. Config: { cwd, roots, defaultTimeoutS, maxTimeoutS }.
import { fork } from 'node:child_process'
import { createHash } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { canonicalRoots, checkedPath } from '../common/paths.js'

export const name = 'looper-dsh-bash'
export const inject = ['tools']

const KILL_GRACE_MS = 2000
const OUTPUT_CAP = 100 * 1024
const EXECUTOR = fileURLToPath(new URL('./executor.js', import.meta.url))
// The model's shell never sees the provider key, DSH's own state variables or a module-loading hook.
const HIDDEN = /^(?:DSH_|DEEPSEEK_|ANTHROPIC_|OPENAI_|NODE_)/

function signalGroup(pid, signal) {
  try { process.kill(-pid, signal) } catch (error) { if (error.code !== 'ESRCH') throw error }
}

export function apply(ctx, config) {
  const session = { cwd: config.cwd, roots: canonicalRoots(config.roots ?? [config.cwd]) }
  const processes = new Set()
  const owned = new Set()
  const ceiling = Math.min(config.defaultTimeoutS, config.maxTimeoutS) * 1000
  const childEnv = () => Object.fromEntries(Object.entries(process.env).filter(([key]) => !HIDDEN.test(key)))
  ctx.effect(() => () => {
    for (const pid of processes) signalGroup(pid, 'SIGKILL')
    for (const child of owned) if (child.connected) child.disconnect()
  })
  ctx.tools.register({
    name: 'bash',
    description: 'Run a bash command in the task directory and return its combined output and exit code.',
    parameters: { type: 'object', properties: { description: { type: 'string' }, command: { type: 'string' },
      timeoutMs: { type: 'number' }, workdir: { type: 'string' } }, required: ['description', 'command'] },
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    isConcurrencySafe: () => false,
    execute: (args, exec) => {
      const cwd = checkedPath(session, args.workdir ?? '.')
      const timeoutMs = Math.min(Number.isFinite(args.timeoutMs) && args.timeoutMs > 0 ? args.timeoutMs : ceiling, ceiling)
      const startedAt = Date.now(), started = performance.now()
      const span = { call_id: exec.callId, tool: 'bash', started_at: new Date(startedAt).toISOString(),
        deadline_at: new Date(startedAt + timeoutMs).toISOString(), timeout_ms: timeoutMs,
        command_hash: createHash('sha256').update(args.command).digest('hex') }
      const log = phase => process.stderr.write('dsh.tool ' + JSON.stringify({ ...span,
        elapsed_ms: Math.round(performance.now() - started), phase }) + '\n')
      if (exec.signal.aborted) { log('result'); throw new DOMException('bash aborted', 'AbortError') }
      return new Promise((resolve, reject) => {
        const child = fork(EXECUTOR, ['--looper-bash-executor'], {
          env: {}, detached: true, stdio: ['ignore', 'ignore', 'ignore', 'ipc'] })
        owned.add(child)
        let pid, done = false
        let output = Buffer.alloc(0), truncated = false
        let stopping, killed = false, escalation, drain
        const collect = data => {
          output = Buffer.concat([output, data])
          if (output.length > OUTPUT_CAP) { output = output.subarray(output.length - OUTPUT_CAP); truncated = true }
        }
        const cleanup = () => {
          clearTimeout(timeout); clearTimeout(escalation); clearTimeout(drain)
          exec.signal.removeEventListener('abort', abort)
        }
        const finish = (message = {}, error) => {
          if (done) return
          done = true
          cleanup()
          if (stopping || error || message.error) {
            if (pid !== undefined) signalGroup(pid, 'SIGKILL')
            if (child.connected) child.disconnect()
            child.kill('SIGKILL')
          }
          if (pid !== undefined) processes.delete(pid)
          log('result')
          if (stopping === 'abort') { reject(new DOMException('bash aborted', 'AbortError')); return }
          if (error && !stopping) { reject(error); return }
          if (message.error && !stopping) { reject(new Error(message.error)); return }
          const status = stopping === 'timeout' ? `timed out after ${timeoutMs / 1000} s`
            : message.signal ? `killed by ${message.signal}` : `exit code ${message.code}`
          const note = message.background_output
            ? '\n[command exited while a background process still holds its output; output drain stopped]' : ''
          resolve(`${truncated ? '[earlier output truncated]\n' : ''}${output.toString('utf8')}\n${status}${note}`)
        }
        const stop = reason => {
          if (done || stopping) return
          stopping = reason
          log('term')
          if (pid !== undefined) signalGroup(pid, 'SIGTERM')
          escalation = setTimeout(() => {
            killed = true
            log('kill')
            if (pid !== undefined) signalGroup(pid, 'SIGKILL')
            if (pid === undefined) child.kill('SIGTERM')
            log('output_drain')
            drain = setTimeout(() => finish(), 500)
          }, KILL_GRACE_MS)
        }
        const abort = () => stop('abort')
        const timeout = setTimeout(() => stop('timeout'), timeoutMs)
        exec.signal.addEventListener('abort', abort, { once: true })
        log('executor_spawn')
        child.on('message', message => {
          if (done) return
          if (message.pid !== undefined) {
            pid = message.pid
            processes.add(pid)
            log('executor_ack')
            if (stopping) signalGroup(pid, killed ? 'SIGKILL' : 'SIGTERM')
          } else if (message.output !== undefined) collect(Buffer.from(message.output, 'base64'))
          else if (message.phase === 'shell_exit') log('shell_exit')
          else {
            log(message.background_output ? 'output_drain' : 'stdio_close')
            if (!stopping) finish(message)
          }
        })
        child.once('error', error => { if (!stopping) finish({}, error) })
        child.once('close', () => {
          owned.delete(child)
          if (done || stopping) return
          if (pid !== undefined) signalGroup(pid, 'SIGKILL')
          finish({}, new Error('bash executor stopped'))
        })
        child.send({ cwd, env: childEnv(), command: args.command }, error => {
          if (error && !stopping) finish({}, error)
        })
        if (exec.signal.aborted) abort()
      })
    },
  })
}
