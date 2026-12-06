import assert from 'node:assert/strict';
import { test } from 'node:test';
import { stripKeyEnv } from './src/key-env.ts';

test('stripKeyEnv drops provider key names and keeps the session environment', () => {
  const cleaned = stripKeyEnv({
    DEEPSEEK_API_KEY: 'DUMMY-DSH-KEY-abc',
    LOOPER_PROVIDER_API_KEY: 'DUMMY-DSH-KEY-def',
    LOOPER_DSH_KEY_FILE: 'provider-key',
    ANTHROPIC_API_KEY: 'DUMMY-DSH-KEY-ghi',
    CODEX_API_KEY: 'DUMMY-DSH-KEY-jkl',
    XAI_API_KEY: 'DUMMY-DSH-KEY-mno',
    LOOPER_SESSION_VALUE: 'kept',
    PATH: '/usr/bin',
  });
  assert.deepEqual(cleaned, { LOOPER_SESSION_VALUE: 'kept', PATH: '/usr/bin' });
});
