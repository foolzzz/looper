import assert from 'node:assert/strict';
import { test } from 'node:test';
import { addSecret, addSecretForms, scrub } from './rpc.ts';

const key = 'DUMMY-DSH-KEY-a+b/c="';
const encoded = Buffer.from(key, 'utf8').toString('base64');

test('registering the raw secret leaves an encoding unchanged', () => {
  addSecret(key);
  assert.equal(scrub(key), '[redacted]');
  assert.equal(scrub(encoded), encoded);
  assert.equal(scrub(`Bearer ${encoded}`), `Bearer ${encoded}`);
});

test('the DSH registration removes those encodings', () => {
  addSecretForms(key);
  assert.equal(scrub(encoded), '[redacted]');
  assert.equal(scrub(`Bearer ${encoded}`), '[redacted]');
});
