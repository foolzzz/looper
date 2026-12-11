import assert from 'node:assert/strict';
import { test } from 'node:test';
import { addSecretForms } from '../common/rpc.ts';
import { projectTerminalError, settledError } from './src/failure.ts';

const key = 'DUMMY-DSH-KEY-a+b/c="';
addSecretForms(key);

function forms(secret: string): string[] {
  const raw = Buffer.from(secret, 'utf8');
  const standard = raw.toString('base64');
  const url = raw.toString('base64url');
  const encoded = [secret, standard, standard.replace(/=+$/, ''), url, url + '='.repeat((4 - (url.length % 4)) % 4),
    encodeURIComponent(secret), JSON.stringify(secret).slice(1, -1)];
  return encoded.flatMap(form => [form, `Bearer ${form}`, `x-api-key: ${form}`, `x-api-key:${form}`]);
}

test('the first runner failure drops the key, its encodings, and every other field', () => {
  const chunk = projectTerminalError({
    type: 'finish',
    reason: {
      kind: 'error',
      failure: {
        message: `auth failed ${key}`,
        code: 'AUTH',
        status: 401,
        providerRetryAfterMs: 25,
        detail: Buffer.from(key, 'utf8').toString('base64'),
        authorization: `Bearer ${key}`,
        url: encodeURIComponent(key),
        escaped: JSON.stringify(key).slice(1, -1),
      },
    },
  }, 1);
  const blob = JSON.stringify(chunk);
  assert.match(blob, /\[redacted\]/);
  for (const form of forms(key)) assert.equal(blob.includes(form), false, form);
  const failure = chunk.reason.failure;
  assert.equal(failure.code, 'AUTH');
  assert.equal(failure.status, 401);
  assert.equal(failure.providerRetryAfterMs, 25);
  assert.equal('detail' in failure, false);
  assert.equal('authorization' in failure, false);
  assert.equal(blob.includes('(after '), false);
  const stored = settledError({ kind: 'PROVIDER_AUTH', message: key, detail: encodeURIComponent(key) });
  const storedBlob = JSON.stringify(stored);
  for (const form of forms(key)) assert.equal(storedBlob.includes(form), false, form);
  assert.equal(stored.kind, 'PROVIDER_AUTH');
  assert.equal('detail' in stored, false);
});

test('a non-string field and an outer field are dropped, not copied through', () => {
  const chunk = projectTerminalError({
    type: 'finish',
    echoed: key,
    reason: {
      kind: 'error',
      echoed: `Bearer ${key}`,
      failure: {
        message: { leak: key },
        code: 'AUTH',
        status: key,
        providerRetryAfterMs: `x-api-key:${key}`,
        name: 401,
      },
    },
  }, 1);
  const blob = JSON.stringify(chunk);
  for (const form of forms(key)) assert.equal(blob.includes(form), false, form);
  assert.equal('echoed' in chunk, false);
  assert.equal('echoed' in chunk.reason, false);
  assert.equal(chunk.reason.failure.code, 'AUTH');
  assert.equal('status' in chunk.reason.failure, false);
  assert.equal('providerRetryAfterMs' in chunk.reason.failure, false);
  assert.equal('name' in chunk.reason.failure, false);
  assert.equal(chunk.reason.failure.message, '');
  const missing = projectTerminalError({ type: 'finish', echoed: key, reason: { kind: 'error', echoed: key } }, 1);
  assert.equal(JSON.stringify(missing).includes(key), false);
  assert.equal('echoed' in missing, false);
  const settled = settledError({ kind: { leak: key }, message: { leak: key } });
  assert.deepEqual(settled, { kind: '', message: '' });
});

test('sessionMaxTokens bounds output reservation so compaction always keeps a positive message budget', async () => {
  const { sessionMaxTokens, DEFAULT_SESSION_MAX_TOKENS } = await import('./src/session.ts');
  assert.equal(DEFAULT_SESSION_MAX_TOKENS, 32000);
  assert.equal(sessionMaxTokens(131072), 32000);
  assert.equal(sessionMaxTokens(655360), 32000);
  assert.equal(sessionMaxTokens(65536), 16384);
  assert.equal(sessionMaxTokens(null), 32000);
  assert.ok(131072 - sessionMaxTokens(131072) > 0);
});
