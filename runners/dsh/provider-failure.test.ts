import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { addSecretForms, start } from '../common/rpc.ts';
import { settledError } from './src/failure.ts';
import * as provider from './src/provider.ts';
import { sessions } from './src/session.ts';
import { bindRuntime } from './src/sdk.ts';
import * as sdk from './src/sdk.ts';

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

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}

test('the first provider error is scrubbed in the yielded chunk and the host update', async () => {
  const updates: unknown[] = [];
  bindRuntime({ dsh: {
    llm: { isAgentLoopRequest: () => true },
    deepseek: { DEFAULT_MAX_TOKENS: 32000 },
  } as typeof sdk.dsh });
  const turn = {
    trace: 'trace-1', promptId: 'prompt-1', number: 1, started: true, settled: false,
    cancel: null, denial: null, overflow: false, ended: 0, complete: true,
    inflight: new Set<string>(), authorizations: new Map(), requestKinds: new Map(),
    lastRequestId: null, afterToolBatch: false, opened: deferred(), closed: deferred(),
    finished: deferred(), authorizationExpired: deferred(), steers: new Map(),
  };
  const record: any = {
    id: 'session-1', route: 'looper-probe', accountId: 'acct', model: 'deepseek-v4',
    activeRequest: null, turn,
  };
  sessions.set(record.id, record);
  let hook: (this: any, options: any, next: () => AsyncIterable<any>) => AsyncIterable<any>;
  if (typeof provider.openProviderStream === 'function' && provider.host) {
    provider.host.request = async () => ({ allow: true });
    provider.host.update = async (...args: unknown[]) => { updates.push(args); };
    provider.host.diagnostic = () => {};
    hook = provider.openProviderStream;
  } else {
    const captured: Array<(this: any, options: any, next: () => AsyncIterable<any>) => AsyncIterable<any>> = [];
    bindRuntime({ ctx: { on(name: string, fn: any) { if (name === 'llm/stream') captured.push(fn); } } as typeof sdk.ctx });
    const originalWrite = process.stdout.write.bind(process.stdout);
    process.stdout.write = ((chunk: any, enc?: any, cb?: any) => {
      const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
      let intercepted = false;
      for (const line of text.split('\n')) {
        if (!line.startsWith('{"jsonrpc"')) continue;
        let message: any;
        try { message = JSON.parse(line); } catch { continue; }
        intercepted = true;
        if (message.method === 'budget/authorize' && typeof message.id === 'string') {
          process.stdin.emit('data', Buffer.from(JSON.stringify({
            jsonrpc: '2.0', id: message.id, result: { allow: true },
          }) + '\n'));
        }
        if (message.method === 'session/update') updates.push([message.params]);
      }
      if (!intercepted) return originalWrite(chunk, enc, cb);
      if (typeof cb === 'function') cb();
      return true;
    }) as typeof process.stdout.write;
    start();
    process.stdin.unref();
    provider.installProvider();
    assert.equal(captured.length, 1);
    hook = captured[0];
  }
  const encoded = Buffer.from(key, 'utf8').toString('base64');
  async function* next() {
    yield {
      type: 'finish',
      echoed: key,
      reason: {
        kind: 'error',
        echoed: `Bearer ${key}`,
        failure: {
          message: `auth failed ${key}`,
          code: 'AUTH',
          status: key,
          providerRetryAfterMs: encoded,
          detail: encoded,
          authorization: `Bearer ${encoded}`,
        },
      },
    };
  }
  const yielded: any[] = [];
  for await (const chunk of hook.call({ stream() { throw new Error('no retry'); } }, {
    sessionId: record.id, provider: record.route, messages: [{ id: 'm1', role: 'user', content: 'hi' }], maxTokens: 16,
  }, next)) yielded.push(chunk);
  await new Promise(resolve => setImmediate(resolve));
  const settled = settledError({ kind: 'PROVIDER_AUTH', message: `auth failed ${key}` });
  const directory = mkdtempSync(join(tmpdir(), 'dsh-first-error-'));
  const persisted = join(directory, 'state.jsonl');
  try {
    writeFileSync(persisted, JSON.stringify({ yielded, updates, settled }) + '\n');
    const blob = readFileSync(persisted, 'utf8');
    assert.equal(yielded.length, 1);
    assert.ok(updates.length >= 1);
    for (const form of forms(key)) assert.equal(blob.includes(form), false, form);
    const chunk = yielded[0];
    assert.equal(chunk.type, 'finish');
    assert.equal(chunk.reason.kind, 'error');
    assert.equal(chunk.reason.failure.code, 'AUTH');
    assert.equal('echoed' in chunk, false);
    assert.equal('echoed' in chunk.reason, false);
    assert.equal('status' in chunk.reason.failure, false);
    assert.equal('providerRetryAfterMs' in chunk.reason.failure, false);
    assert.match(chunk.reason.failure.message, /\[redacted\]/);
    assert.equal(settled.kind, 'PROVIDER_AUTH');
    assert.match(settled.message, /\[redacted\]/);
  } finally {
    rmSync(directory, { recursive: true, force: true });
    sessions.delete(record.id);
  }
});
