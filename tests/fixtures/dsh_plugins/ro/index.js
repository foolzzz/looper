export const name = 'synthetic-ro'
export const inject = ['tools']
export function apply(ctx) {
  ctx.tools.register({
    name: 'synthetic_ro', description: 'Synthetic read-only plugin: returns a fixed string.',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },
    async execute() { return 'FIXED-STRING-RO' },
  })
}
