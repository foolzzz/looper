/** The failure object a runner stores or emits. Extra fields are dropped; the first attempt is scrubbed too. */
import { scrub } from '../../common/rpc.ts';

const KEPT = ['message', 'code', 'status', 'kind', 'name', 'type', 'providerRetryAfterMs'] as const;

export function scrubFailure(value: unknown): unknown {
  if (typeof value === 'string') return scrub(value);
  if (Array.isArray(value)) return value.map(item => scrubFailure(item));
  if (value !== null && typeof value === 'object') {
    const source = value as Record<string, unknown>;
    const kept: Record<string, unknown> = {};
    for (const key of KEPT) {
      if (!Object.prototype.hasOwnProperty.call(source, key)) continue;
      const item = source[key];
      kept[key] = typeof item === 'string' ? scrub(item) : item;
    }
    return kept;
  }
  return value;
}

export function terminalFailure(failure: Record<string, unknown>, number: number): Record<string, unknown> {
  const cleaned = scrubFailure(failure) as Record<string, unknown>;
  const suffix = number > 1 ? ` (after ${number} attempts)` : '';
  const message = String(cleaned.message ?? '').replace(/[\r\n]+/g, ' ');
  cleaned.message = message.slice(0, Math.max(0, 512 - suffix.length)) + suffix;
  return cleaned;
}

/** The terminal chunk the provider yields. The returned object is what is emitted. */
export function projectTerminalError(chunk: { reason?: { failure?: Record<string, unknown> } }, number: number): object {
  const failure = chunk?.reason?.failure;
  if (!failure || typeof failure !== 'object') return chunk;
  return { ...chunk, reason: { ...chunk.reason, failure: terminalFailure(failure, number) } };
}

/** The error object passed to the host's settled update. */
export function settledError(error: { kind?: unknown; message?: unknown }): { kind: unknown; message: string } {
  const cleaned = scrubFailure(error) as { kind?: unknown; message?: unknown };
  return { kind: cleaned.kind, message: String(cleaned.message ?? '').replace(/[\r\n]+/g, ' ').slice(0, 512) };
}
