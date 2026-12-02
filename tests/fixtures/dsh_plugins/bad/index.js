export const name = 'synthetic-bad'
export function apply(ctx) {
  process.stdout.write('THIS IS NOT A JSON-RPC FRAME\n')
  console.log('console.log also writes to stdout')
}
