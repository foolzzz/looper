/** A real HTTP 401 is scrubbed in the session record the runner flushes and in the settled frame it sends. */
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtempSync, readFileSync, existsSync, rmSync } from 'node:fs';
import { writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { addSecretForms, secretForms, start } from '../common/rpc.ts';
import * as provider from './src/provider.ts';
import { sessions } from './src/session.ts';
import { bindRuntime } from './src/sdk.ts';
import { onEvent, settle } from './src/turn.ts';

const key = 'DUMMY-DSH-KEY-' + 'Abcdefghij'.repeat(4) + 'a+b/c="';

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}

test('the first upstream 401 is scrubbed in the flushed record and the host settlement', async () => {
  const frames: any[] = [];
  const originalWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = ((chunk: any, enc?: any, cb?: any) => {
    const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
    if (!text.includes('{"jsonrpc"')) return originalWrite(chunk, enc, cb);
    const lines = text.split('\n');
    const passthrough: string[] = [];
    for (const line of lines) {
      if (!line.startsWith('{"jsonrpc"')) { passthrough.push(line); continue; }
      let message: any;
      try { message = JSON.parse(line); } catch { passthrough.push(line); continue; }
      frames.push(message);
      if (message.method === 'budget/authorize' && typeof message.id === 'string') {
        process.stdin.emit('data', Buffer.from(JSON.stringify({
          jsonrpc: '2.0', id: message.id, result: { allow: true },
        }) + '\n'));
      }
    }
    const kept = passthrough.join('\n');
    if (!passthrough.some(line => line.length > 0)) {
      if (typeof cb === 'function') cb();
      return true;
    }
    return originalWrite(kept, enc, cb);
  }) as typeof process.stdout.write;
  let hits = 0;
  const server = createServer((_req, res) => {
    hits += 1;
    const body = JSON.stringify({
      error: { message: `auth failed ${key}`, authorization: `Bearer ${key}` },
    });
    res.writeHead(401, { 'content-type': 'application/json' });
    res.end(body);
  });
  const directory = mkdtempSync(join(tmpdir(), 'dsh-first-error-http-'));
  const persisted = join(directory, 'session.jsonl');
  const events: unknown[] = [];
  const recordId = 'session-http-401';
  try {
    start({ ignoreUnknownResponses: true });
    process.stdin.unref();
    bindRuntime({
      dsh: {
        llm: {
          isAgentLoopRequest: () => true,
          CONTEXT_WINDOW_EXCEEDED_CODE: 'CONTEXT_WINDOW_EXCEEDED',
        },
        deepseek: { DEFAULT_MAX_TOKENS: 32000 },
      } as any,
      ctx: {
        sessionPersistence: {
          async flush() {
            await writeFile(persisted, events.map(event => JSON.stringify(event)).join('\n') + '\n');
          },
        },
        on() {},
      } as any,
    });
    addSecretForms(key);
    const turn = {
      trace: 'trace-http', promptId: 'prompt-http', number: null, started: false, settled: false,
      cancel: null, denial: null, overflow: false, ended: 0, complete: true,
      inflight: new Set<string>(), authorizations: new Map(), requestKinds: new Map(),
      lastRequestId: null, afterToolBatch: false, opened: deferred(), closed: deferred(),
      finished: deferred(), authorizationExpired: deferred(), steers: new Map(),
    };
    const record: any = {
      id: recordId, route: 'looper-probe', accountId: 'acct', model: 'deepseek-v4',
      activeRequest: null, turn,
    };
    sessions.set(record.id, record);
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', () => resolve()));
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('the stand-in did not bind');
    const yielded: any[] = [];
    async function* next() {
      const response = await fetch(`http://127.0.0.1:${address.port}/v1/messages`, {
        method: 'POST',
        headers: { authorization: `Bearer ${key}`, 'content-type': 'application/json' },
        body: '{}',
      });
      const text = await response.text();
      if (response.status !== 401) throw new Error('the stand-in did not reject the first request');
      yield {
        type: 'finish',
        reason: { kind: 'error', failure: { message: text, code: 'AUTH', status: response.status } },
      };
    }
    for await (const chunk of provider.openProviderStream.call(
      { stream() { throw new Error('no retry'); } },
      {
        sessionId: record.id, provider: record.route,
        messages: [{ id: 'm1', role: 'user', content: 'hi' }], maxTokens: 16,
      },
      next,
    )) {
      yielded.push(chunk);
      events.push({ type: 'stream', chunk });
    }
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(hits, 1);
    assert.equal(yielded.length, 1);
    const failure = yielded[0].reason.failure;
    events.push({ type: 'turn/end', reason: { kind: 'error', error: failure } });
    onEvent(record, { type: 'turn/start', data: { turn: 1 } });
    onEvent(record, { type: 'turn/end', data: { turn: 1, reason: { kind: 'error', error: failure } } });
    assert.equal(existsSync(persisted), false);
    await settle(record, turn as any);
    assert.equal(existsSync(persisted), true);
    const stored = readFileSync(persisted, 'utf8');
    const settled = frames.filter(frame => frame.method === 'session/update' && frame.params?.kind === 'settled');
    assert.equal(settled.length, 1);
    const returned = JSON.stringify(settled[0]);
    for (const blob of [stored, returned, JSON.stringify(frames)]) {
      for (const form of secretForms(key)) assert.equal(blob.includes(form), false, 'provider key was stored');
      assert.equal(blob.includes('[redacted]'), true);
    }
    assert.equal(settled[0].params.error.kind, 'PROVIDER_AUTH');
    assert.match(settled[0].params.error.message, /\[redacted\]/);
    assert.equal(yielded[0].reason.failure.code, 'AUTH');
    assert.equal(yielded[0].reason.failure.status, 401);
  } finally {
    sessions.delete(recordId);
    await new Promise(resolve => server.close(() => resolve(undefined)));
    rmSync(directory, { recursive: true, force: true });
    process.stdout.write = originalWrite;
  }
});
