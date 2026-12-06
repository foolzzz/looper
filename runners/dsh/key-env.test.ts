import assert from 'node:assert/strict';
import { test } from 'node:test';
import { stripKeyEnv } from './src/key-env.ts';
import { compose, sessionEnvironment } from './src/session.ts';
import { bashDispatchEnv, registerBash } from './src/exec.ts';

const KEYS = {
  DEEPSEEK_API_KEY: 'DUMMY-DSH-KEY-abc',
  LOOPER_PROVIDER_API_KEY: 'DUMMY-DSH-KEY-def',
  LOOPER_DSH_KEY_FILE: 'provider-key',
  LOOPER_DSH_KEY_FD: '7',
  LOOPER_DSH_KEY_HANDOFF: 'token',
  ANTHROPIC_API_KEY: 'DUMMY-DSH-KEY-ghi',
  CODEX_API_KEY: 'DUMMY-DSH-KEY-jkl',
  XAI_API_KEY: 'DUMMY-DSH-KEY-mno',
  LOOPER_SESSION_VALUE: 'kept',
  PATH: '/usr/bin',
  HOME: '/session-home',
};

test('stripKeyEnv drops provider key names and keeps the session environment', () => {
  const cleaned = stripKeyEnv(KEYS);
  assert.deepEqual(cleaned, { LOOPER_SESSION_VALUE: 'kept', PATH: '/usr/bin', HOME: '/session-home' });
});

test('session composition applies the name filter', () => {
  assert.deepEqual(sessionEnvironment(KEYS), { LOOPER_SESSION_VALUE: 'kept', PATH: '/usr/bin', HOME: '/session-home' });
  assert.match(compose.toString(), /sessionEnvironment\(/);
});

test('bash dispatch applies the name filter', () => {
  const dispatched = bashDispatchEnv({ env: KEYS, home: '/agent-home' });
  assert.equal(dispatched.DEEPSEEK_API_KEY, undefined);
  assert.equal(dispatched.LOOPER_DSH_KEY_FD, undefined);
  assert.equal(dispatched.LOOPER_DSH_KEY_HANDOFF, undefined);
  assert.equal(dispatched.HOME, '/agent-home');
  assert.equal(dispatched.LOOPER_SESSION_VALUE, 'kept');
  assert.match(registerBash.toString(), /bashDispatchEnv\(/);
});
