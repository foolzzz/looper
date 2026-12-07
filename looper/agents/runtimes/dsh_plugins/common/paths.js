// Path boundary shared by the guard and bash plugins: a port of the runner's checkedPath/pathGuard
// (runners/dsh/src/exec.ts). The session may touch only its working directory and added directories.
import { lstatSync, realpathSync } from 'node:fs'
import { basename, dirname, isAbsolute, join, resolve, sep } from 'node:path'

function canonical(path) {
  try { return realpathSync.native(path) } catch (error) {
    if (error.code !== 'ENOENT') throw error
    try { if (lstatSync(path).isSymbolicLink()) throw new Error('dangling symlink') } catch (e) {
      if (e.code !== 'ENOENT') throw e
    }
    const parent = dirname(path)
    if (parent === path || basename(path) === '..') throw error
    return join(canonical(parent), basename(path))
  }
}

export function canonicalRoots(roots) {
  return roots.map(root => realpathSync.native(root))
}

export function checkedPath(session, path) {
  const denied = () => new Error(`LOOPER_PATH: ${path} is outside the task directory and its added directories`)
  if (typeof path !== 'string' || path.startsWith('~') || !path.trim()) throw denied()
  const raw = isAbsolute(path) ? path : `${session.cwd}${sep}${path}`
  const display = /(?:^|[\\/])\.\.(?:[\\/]|$)/u.test(raw) ? raw : resolve(session.cwd, path)
  let target
  try { target = canonical(display) } catch { throw denied() }
  if (!session.roots.some(root => target === root || target.startsWith(root.endsWith(sep) ? root : root + sep))) throw denied()
  return target
}

export function pathGuard(session, exec) {
  if (!['read', 'write', 'edit', 'glob', 'grep'].includes(exec.name)) return undefined
  try {
    const args = exec.arguments
    checkedPath(session, ['glob', 'grep'].includes(exec.name) ? args.path ?? '.' : args.file_path)
    const pattern = exec.name === 'glob' ? args.pattern : exec.name === 'grep' ? args.include : undefined
    if (typeof pattern === 'string' && (isAbsolute(pattern) || pattern.split(/[\\/]/).includes('..'))) {
      return `LOOPER_PATH: ${pattern} is outside the task directory and its added directories`
    }
  } catch (error) { return error.message }
  return undefined
}
