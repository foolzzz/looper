import assert from 'node:assert/strict';
import { test } from 'node:test';
import { addSecret } from '../common/rpc.ts';
import { projectTerminalError, settledError } from './src/failure.ts';

const key = 'DUMMY-DSH-KEY-a+b/c="';
addSecret(key);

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
