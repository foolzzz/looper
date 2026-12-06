/** Prove the composed session and a real bash dispatch drop provider-key names. */
import assert from 'node:assert/strict';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bindRuntime } from './src/sdk.ts';
import { compose, sessions } from './src/session.ts';

const key = 'DUMMY-DSH-KEY-boundary';
const mode = process.argv[2];
const root = mkdtempSync(join(tmpdir(), 'dsh-key-env-'));
const cwd = mkdtempSync(join(root, 'cwd-'));
const home = mkdtempSync(join(root, 'home-'));
const state = mkdtempSync(join(root, 'state-'));
const tools: any[] = [];

bindRuntime({
  dsh: {
    deepseek: {
      resolveAdapterOptions: () => ({ models: [] }),
      registerDeepSeekProvider: () => {},
      DEFAULT_MAX_TOKENS: 32000,
    },
    llm: { isAgentLoopRequest: () => true, LlmError: class LlmError extends Error {} },
    persistence: {
      SessionPersistenceNotFoundError: class SessionPersistenceNotFoundError extends Error {},
      SessionAlreadyOwnedError: class SessionAlreadyOwnedError extends Error {},
    },
  } as any,
  ctx: {
  agents: {
    async create(options: any) {
      const agent = {
        model: {
          current: () => ({
            provider: options.agentOptions.provider,
            model: options.agentOptions.model,
            reasoningEffort: options.agentOptions.reasoningEffort,
          }),
        },
      };
      const agentCtx = {
        on() {},
        systemPrompt: { section() {} },
        tools: {
          register(tool: any) { tools.push(tool); },
          restrict() {},
          guard() {},
        },
      };
      options.setup(agentCtx, agent);
      return { agent, async dispose() {} };
    },
  },
  sessionPersistence: { async flush() {} },
  } as any,
});

const params = {
  session_key: 'boundarykey',
  role: 'worker',
  cwd, home, state_dir: state, add_dirs: [],
  env: {
    DEEPSEEK_API_KEY: key,
    LOOPER_PROVIDER_API_KEY: key,
    LOOPER_DSH_KEY_FILE: 'provider-key',
    LOOPER_DSH_KEY_FD: '7',
    LOOPER_DSH_KEY_HANDOFF: 'token',
    ANTHROPIC_API_KEY: key,
    CODEX_API_KEY: key,
    XAI_API_KEY: key,
    LOOPER_SESSION_VALUE: 'kept',
    PATH: process.env.PATH || '/usr/bin',
  },
  provider: {
    protocol: 'anthropic-messages', base_url: 'https://example.invalid', model: 'deepseek-v4',
    api_key: key, account_id: 'acct', effort: 'high', context_window: null,
  },
  system_prompt: { mode: 'append', text: 'probe' },
  tools: { read_only: false, platform: [], builtin: ['read', 'bash'] },
  limits: { tool_timeout_s: 5, max_requests_per_turn: 1 },
};

const created = await compose(params, false);
const record = sessions.get(created.session_id as string);
assert.ok(record);
const forbidden = ['DEEPSEEK_API_KEY', 'LOOPER_PROVIDER_API_KEY', 'LOOPER_DSH_KEY_FILE', 'LOOPER_DSH_KEY_FD',
  'LOOPER_DSH_KEY_HANDOFF', 'ANTHROPIC_API_KEY', 'CODEX_API_KEY', 'XAI_API_KEY'];

if (mode === 'session') {
  for (const name of forbidden) assert.equal(Object.hasOwn(record.env, name), false, name);
  assert.equal(record.env.LOOPER_SESSION_VALUE, 'kept');
  assert.equal(JSON.stringify(record.env).includes(key), false);
} else if (mode === 'bash') {
  record.env = { ...record.env, DEEPSEEK_API_KEY: key, LOOPER_SESSION_VALUE: 'kept' };
  const bash = tools.find(tool => tool.name === 'bash');
  assert.ok(bash, 'compose did not register bash');
  const controller = new AbortController();
  const output = await bash.execute(
    { description: 'probe', command: 'printf \'%s|%s\' "$DEEPSEEK_API_KEY" "$LOOPER_SESSION_VALUE"', workdir: '.', timeoutMs: 4000 },
    { signal: controller.signal, callId: 'probe' },
  );
  assert.equal(output.includes(key), false, output);
  assert.match(output, /^\|kept\nexit code 0/);
} else {
  throw new Error('usage: key-env-boundary.ts session|bash');
}
process.exit(0);
