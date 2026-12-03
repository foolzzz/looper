// Test harness: loads one Looper-shipped DSH plugin with a stand-in plugin context and runs a scenario.
// usage: node dsh_plugin_harness.mjs <plugin index.js> <scenario.json>; prints one JSON object on stdout.
// scenario: { config, calls: [{ tool, args, callId, abortAfterMs? }], guard?: [{ name, arguments }],
//             also?: [{ plugin, config }] }  (also: other plugins applied first, in this same process, as DSH would)
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

const [, , pluginPath, scenarioPath] = process.argv
const scenario = JSON.parse(readFileSync(scenarioPath, 'utf8'))
const plugin = await import(pathToFileURL(pluginPath).href)
const tools = new Map()
const guards = []
const handlers = {}
const ctx = {
  tools: { register: tool => { tools.set(tool.name, tool) }, guard: fn => { guards.push(fn) }, restrict: () => {} },
  on: (event, fn) => { handlers[event] = fn },
  effect: () => {},
}
for (const extra of scenario.also ?? []) (await import(pathToFileURL(extra.plugin).href)).apply(ctx, extra.config)
plugin.apply(ctx, scenario.config)
const out = { registered: [...tools.keys()], schemas: Object.fromEntries([...tools].map(([k, v]) => [k, v.parameters])), calls: [], guard: [] }
for (const call of scenario.calls ?? []) {
  const controller = new AbortController()
  if (call.abortAfterMs !== undefined) setTimeout(() => controller.abort(), call.abortAfterMs)
  try {
    const value = await tools.get(call.tool).execute(call.args ?? {}, { signal: controller.signal, callId: call.callId })
    out.calls.push({ ok: true, value })
  } catch (error) { out.calls.push({ ok: false, error: error.message }) }
}
for (const probe of scenario.guard ?? []) out.guard.push(guards.length ? guards[0](probe) ?? null : null)
process.stdout.write(JSON.stringify(out))
