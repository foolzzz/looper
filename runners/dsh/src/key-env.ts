/** Provider-key variable names. A session and its bash executor never receive these. */

export const KEY_ENV_NAMES: ReadonlySet<string> = new Set([
  'DEEPSEEK_API_KEY',
  'LOOPER_PROVIDER_API_KEY',
  'LOOPER_DSH_KEY_FILE',
  'LOOPER_DSH_KEY_FD',
  'LOOPER_DSH_KEY_HANDOFF',
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_AUTH_TOKEN',
  'CLAUDE_CODE_OAUTH_TOKEN',
  'CODEX_API_KEY',
  'CODEX_ACCESS_TOKEN',
  'XAI_API_KEY',
  'GROK_CODE_XAI_API_KEY',
  'GROK_AUTH',
]);

export function stripKeyEnv(env: Record<string, string>): Record<string, string> {
  return Object.fromEntries(Object.entries(env).filter(([name]) => !KEY_ENV_NAMES.has(name)));
}
