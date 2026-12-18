/**
 * Presence-aware auto-ack guard & recent Work navigation history helpers.
 */

export const BROWSER_IDLE_THRESHOLD_MS = 180_000;
export const WORK_HISTORY_MAX_ENTRIES = 50;

export interface PresenceAutoAckInput {
  visibilityState: DocumentVisibilityState | string;
  hasFocus: boolean;
  desktopAway: boolean;
  lastActivityAtMs: number;
  nowMs: number;
  idleThresholdMs?: number;
}

/**
 * Unread badges may ONLY be auto-cleared when:
 * - the document is visible,
 * - the window currently has focus,
 * - the desktop bridge (if present) does NOT report idle/away, AND
 * - browser pointer/key activity was observed within the idle threshold.
 */
export function isPresenceReadyForAutoAck(input: PresenceAutoAckInput): boolean {
  if (input.visibilityState !== "visible") return false;
  if (!input.hasFocus) return false;
  if (input.desktopAway) return false;
  const threshold =
    typeof input.idleThresholdMs === "number" && Number.isFinite(input.idleThresholdMs) && input.idleThresholdMs > 0
      ? input.idleThresholdMs
      : BROWSER_IDLE_THRESHOLD_MS;
  return input.nowMs - input.lastActivityAtMs < threshold;
}

/**
 * Bounded back/forward visit history for Work tasks & sessions (`Mod+[` / `Mod+]` / mouse side buttons).
 */
export class WorkNavigationHistory {
  private entries: string[] = [];
  private cursor = -1;
  private readonly maxEntries: number;

  constructor(maxEntries = WORK_HISTORY_MAX_ENTRIES) {
    this.maxEntries = Math.max(2, Math.floor(maxEntries));
  }

  push(sub: string): void {
    const normalized = sub.trim();
    if (!normalized) return;
    if (this.cursor >= 0 && this.entries[this.cursor] === normalized) return;
    const next = this.entries.slice(0, this.cursor + 1);
    next.push(normalized);
    if (next.length > this.maxEntries) {
      next.splice(0, next.length - this.maxEntries);
    }
    this.entries = next;
    this.cursor = this.entries.length - 1;
  }

  canBack(): boolean {
    return this.cursor > 0;
  }

  canForward(): boolean {
    return this.cursor >= 0 && this.cursor < this.entries.length - 1;
  }

  back(): string | null {
    if (!this.canBack()) return null;
    this.cursor -= 1;
    return this.entries[this.cursor] ?? null;
  }

  forward(): string | null {
    if (!this.canForward()) return null;
    this.cursor += 1;
    return this.entries[this.cursor] ?? null;
  }

  current(): string | null {
    return this.cursor >= 0 ? (this.entries[this.cursor] ?? null) : null;
  }

  size(): number {
    return this.entries.length;
  }
}
