// Owner of one bash call's process group (forked by index.js). A detached group can outlive the dsh process
// before any tree snapshot, so this owner survives it and kills the group on IPC EOF.
import { spawn } from 'node:child_process'

const DRAIN_MS = 500
function signalGroup(pid, signal) {
  try { process.kill(-pid, signal) } catch (error) { if (error.code !== 'ESRCH') throw error }
}

if (process.argv[2] === '--looper-bash-executor' && process.send) {
  let pid
  const stop = () => { if (pid !== undefined) signalGroup(pid, 'SIGKILL'); process.exit(0) }
  process.on('disconnect', stop)
  process.on('SIGTERM', stop)
  process.on('SIGINT', stop)
  process.on('SIGHUP', stop)
  process.once('message', input => {
    if (!process.connected) return
    const child = spawn('/bin/bash', ['--noprofile', '--norc', '-c', input.command], {
      cwd: input.cwd, env: input.env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
    pid = child.pid
    if (pid !== undefined) process.send({ pid }, error => { if (error) stop() })
    // One ordered IPC stream keeps the final output ahead of the exit result.
    for (const stream of [child.stdout, child.stderr]) stream.on('data', data => {
      stream.pause()
      process.send({ output: data.toString('base64') }, error => { if (error) stop(); else stream.resume() })
    })
    let finished = false, drain
    const finish = result => {
      if (finished) return
      finished = true
      clearTimeout(drain)
      child.stdout.destroy()
      child.stderr.destroy()
      const reap = () => {
        try { if (pid !== undefined) process.kill(-pid, 0); else return stop() } catch (error) {
          if (error.code === 'ESRCH') { pid = undefined; return stop() }
        }
        setTimeout(reap, 100)
      }
      process.send(result, error => { if (error) stop(); else setTimeout(reap, 100) })
    }
    child.once('error', error => finish({ error: error.message }))
    child.once('exit', (code, signal) => {
      process.send({ phase: 'shell_exit', code, signal }, error => { if (error) stop() })
      drain = setTimeout(() => finish({ code, signal, background_output: true }), DRAIN_MS)
    })
    child.once('close', (code, signal) => finish({ code, signal }))
  })
}
