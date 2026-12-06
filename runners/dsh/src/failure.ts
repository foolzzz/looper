/** The failure object a runner stores or emits. Extra fields are dropped; the first attempt is scrubbed too. */
import { scrub } from '../../common/rpc.ts';

const STRING_FIELDS = ['message', 'code', 'kind', 'name', 'type'] as const;
const NUMBER_FIELDS = ['status', 'providerRetryAfterMs'] as const;

function plain(value: unknown): Record<string, unknown> | undefined {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return undefined;
  return value as Record<string, unknown>;
}

export function scrubFailure(value: unknown): unknown {
  if (typeof value === 'string') return scrub(value);
  if (Array.isArray(value)) return value.map(item => scrubFailure(item));
  const source = plain(value);
  if (!source) return value;
  const kept: Record<string, unknown> = {};
  for (const key of STRING_FIELDS) {
    if (typeof source[key] === 'string') kept[key] = scrub(source[key]);
  }
  for (const key of NUMBER_FIELDS) {
    const item = source[key];
    if (typeof item === 'number' && Number.isFinite(item)) kept[key] = item;
  }
  return kept;
}

export function terminalFailure(failure: Record<string, unknown>, number: number): Record<string, unknown> {
  const cleaned = scrubFailure(failure) as Record<string, unknown>;
  const suffix = number > 1 ? ` (after ${number} attempts)` : '';
  const message = typeof cleaned.message === 'string' ? cleaned.message.replace(/[\r\n]+/g, ' ') : '';
  cleaned.message = message.slice(0, Math.max(0, 512 - suffix.length)) + suffix;
  return cleaned;
}

/** The terminal chunk the provider yields. Nothing outside this shape is emitted. */
export function projectTerminalError(chunk: { type?: unknown; reason?: { kind?: unknown; failure?: unknown } } | null | undefined, number: number): object {
  const reason = plain(chunk?.reason);
  const failure = plain(reason?.failure) ?? {};
  const type = typeof chunk?.type === 'string' ? scrub(chunk.type) : 'finish';
  const kind = typeof reason?.kind === 'string' ? scrub(reason.kind) : 'error';
  return { type, reason: { kind, failure: terminalFailure(failure, number) } };
}

/** The error object passed to the host's settled update. */
export function settledError(error: { kind?: unknown; message?: unknown } | null | undefined): { kind: string; message: string } {
  const source = plain(error);
  const kind = typeof source?.kind === 'string' ? scrub(source.kind) : '';
  const message = typeof source?.message === 'string'
    ? scrub(source.message).replace(/[\r\n]+/g, ' ').slice(0, 512) : '';
  return { kind, message };
}
