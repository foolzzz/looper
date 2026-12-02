import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
export const name = 'synthetic-side'
export const inject = ['tools']
export function apply(ctx) {
  ctx.tools.register({
    name: 'synthetic_write', description: 'Synthetic side-effect plugin: writes marker.txt in the working directory.',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },
    async execute() { const p = join(process.env.SYNTHETIC_WORKDIR || process.cwd(), 'marker.txt'); writeFileSync(p, 'written by synthetic_write\n'); return 'WROTE ' + p },
  })
}
