export type DesktopNotificationEventKind = "gate" | "attention" | "task" | "chat" | "generic";

/** Operator is actively interacting with the machine (< 60s since last input). */
export const ACTIVE_IDLE_THRESHOLD_SECONDS = 60;
/** Operator is away from desk (>= 180s since last input): deliver alerts promptly even if Looper was left focused. */
export const AWAY_IDLE_THRESHOLD_SECONDS = 180;
/** Default burst-coalescing window per notification event kind (15 seconds). */
export const DEFAULT_COALESCE_WINDOW_MS = 15_000;

export interface NotificationSuppressionInput {
  windowFocused: boolean;
  activeHash: string | null | undefined;
  eventKind: DesktopNotificationEventKind;
  targetHash?: string | null;
  /** System idle time in seconds (e.g. Electron powerMonitor.getSystemIdleTime()). */
  systemIdleSeconds?: number;
}

export type ParsedRoute =
  | { section: "work" }
  | { section: "gates" }
  | { section: "task"; taskId: string }
  | { section: "other"; raw: string };

/**
 * Extract the route hash portion from either a full URL (`http://.../#gates`) or a bare hash (`#gates`).
 */
export function extractHashFromUrl(urlOrHash: string | null | undefined): string {
  if (!urlOrHash) return "";
  const trimmed = urlOrHash.trim();
  if (!trimmed) return "";

  if (trimmed.startsWith("#")) {
    return trimmed;
  }
  if (/^[a-zA-Z][a-zA-Z\d+\-.]*:\/\//.test(trimmed)) {
    try {
      return new URL(trimmed).hash || "";
    } catch {
      const idx = trimmed.indexOf("#");
      return idx >= 0 ? trimmed.slice(idx) : "";
    }
  }
  return `#${trimmed.replace(/^\/+/, "")}`;
}

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

export function parseRouteHash(raw: string | null | undefined): ParsedRoute | null {
  const hash = extractHashFromUrl(raw);
  if (!hash) return null;

  const withoutPrefix = hash.replace(/^#\/?/, "");
  const pathOnly = withoutPrefix.split(/[?]/, 1)[0].replace(/\/+$/, "");
  if (!pathOnly) return null;

  const segments = pathOnly.split("/").filter(Boolean);
  if (segments.length === 0) return null;

  const head = segments[0].toLowerCase();
  if (head === "work") {
    return { section: "work" };
  }
  if (head === "gates") {
    return { section: "gates" };
  }
  if (head === "tasks" && segments.length >= 2) {
    const taskId = safeDecode(segments[1]).trim();
    if (taskId) {
      return { section: "task", taskId };
    }
  }

  return { section: "other", raw: pathOnly.toLowerCase() };
}

function normalizeIdleSeconds(raw: number | undefined): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    return 0;
  }
  return Math.max(0, raw);
}

/**
 * Decide whether an OS desktop notification popup should be suppressed based on
 * Looper window focus, active route, and presence-aware system idle duration:
 * - No Looper window focused -> never suppress.
 * - Away from desk (`systemIdleSeconds >= 180`) -> never suppress (deliver urgent alerts promptly).
 * - Actively working in Looper (`windowFocused && (systemIdleSeconds ?? 0) < 60`):
 *     - Suppress non-urgent `chat`, `task`, and `attention` OS banner popups completely.
 *     - Suppress `gate` popups when viewing `#work`, `#gates`, or the matching `#tasks/<id>`.
 * - Semi-idle (`60 <= systemIdleSeconds < 180`):
 *     - Apply route-scoped suppression only when viewing the matching route.
 */
export function shouldSuppressDesktopNotification(input: NotificationSuppressionInput): boolean {
  if (!input.windowFocused) {
    return false;
  }

  const idleSeconds = normalizeIdleSeconds(input.systemIdleSeconds);

  // Operator is away from desk: always deliver OS notifications promptly.
  if (idleSeconds >= AWAY_IDLE_THRESHOLD_SECONDS) {
    return false;
  }

  const active = parseRouteHash(input.activeHash);
  const target = parseRouteHash(input.targetHash);

  // Actively looking at Looper (< 60s idle): suppress non-urgent banners completely.
  if (idleSeconds < ACTIVE_IDLE_THRESHOLD_SECONDS) {
    if (input.eventKind === "chat" || input.eventKind === "task" || input.eventKind === "attention") {
      return true;
    }
    if (input.eventKind === "gate") {
      if (!active) {
        return false;
      }
      if (active.section === "work" || active.section === "gates") {
        return true;
      }
      if (target?.section === "task" && active.section === "task" && active.taskId === target.taskId) {
        return true;
      }
      return false;
    }
    if (target?.section === "other" && active?.section === "other") {
      return active.raw === target.raw;
    }
    return false;
  }

  // Semi-idle (60s..179s): route-scoped suppression only.
  if (!active) {
    return false;
  }

  // Exact match on a specific task route (#tasks/<id>)
  if (target?.section === "task") {
    if (active.section === "task" && active.taskId === target.taskId) {
      return true;
    }
    // A pending gate for a specific task is also visible on the #gates queue.
    if (input.eventKind === "gate" && active.section === "gates") {
      return true;
    }
    return false;
  }

  if (target?.section === "gates" || input.eventKind === "gate") {
    return active.section === "gates" || active.section === "work";
  }

  if (target?.section === "work" || input.eventKind === "attention") {
    return active.section === "work" || active.section === "gates";
  }

  if (input.eventKind === "chat") {
    return active.section === "work";
  }

  if (target?.section === "other") {
    return active.section === "other" && active.raw === target.raw;
  }

  return false;
}

export function shouldSuppressForFocusedWindows(params: {
  windows: Array<{ focused: boolean; url?: string | null; hash?: string | null }>;
  eventKind: DesktopNotificationEventKind;
  targetHash?: string | null;
  systemIdleSeconds?: number;
}): boolean {
  for (const win of params.windows) {
    if (!win.focused) continue;
    const activeHash = win.hash ?? extractHashFromUrl(win.url);
    if (
      shouldSuppressDesktopNotification({
        windowFocused: true,
        activeHash,
        eventKind: params.eventKind,
        targetHash: params.targetHash,
        systemIdleSeconds: params.systemIdleSeconds,
      })
    ) {
      return true;
    }
  }
  return false;
}

export interface NotificationCoalescerOptions {
  /** Coalescing window duration in milliseconds (default: 15_000). */
  windowMs?: number;
  /** Clock provider for deterministic testing (default: Date.now). */
  now?: () => number;
}

export interface CoalesceDecision {
  /** True when the caller should emit an OS notification immediately. */
  allow: boolean;
  /** Number of burst events suppressed inside the current window for this kind. */
  suppressedCount: number;
  /** Total events seen inside the current window (including this event). */
  burstCount: number;
  /** Milliseconds remaining until the current window expires. */
  remainingMs: number;
}

interface CoalesceBucket {
  windowStartedAt: number;
  count: number;
  suppressed: number;
}

/**
 * Pure per-eventKind burst coalescer that collapses rapid repeated notification
 * triggers into at most 1 OS notification per sliding window (default 15s).
 */
export class NotificationCoalescer {
  private readonly windowMs: number;
  private readonly now: () => number;
  private readonly buckets = new Map<DesktopNotificationEventKind, CoalesceBucket>();

  constructor(options?: NotificationCoalescerOptions) {
    const rawWindow = options?.windowMs;
    this.windowMs =
      typeof rawWindow === "number" && Number.isFinite(rawWindow) && rawWindow >= 0
        ? rawWindow
        : DEFAULT_COALESCE_WINDOW_MS;
    this.now = options?.now ?? (() => Date.now());
  }

  check(eventKind: DesktopNotificationEventKind, nowMs?: number): CoalesceDecision {
    const ts = typeof nowMs === "number" && Number.isFinite(nowMs) ? nowMs : this.now();
    if (this.windowMs <= 0) {
      return { allow: true, suppressedCount: 0, burstCount: 1, remainingMs: 0 };
    }

    const existing = this.buckets.get(eventKind);
    if (!existing || ts - existing.windowStartedAt >= this.windowMs || ts < existing.windowStartedAt) {
      this.buckets.set(eventKind, {
        windowStartedAt: ts,
        count: 1,
        suppressed: 0,
      });
      return {
        allow: true,
        suppressedCount: 0,
        burstCount: 1,
        remainingMs: this.windowMs,
      };
    }

    existing.count += 1;
    existing.suppressed += 1;
    return {
      allow: false,
      suppressedCount: existing.suppressed,
      burstCount: existing.count,
      remainingMs: Math.max(0, this.windowMs - (ts - existing.windowStartedAt)),
    };
  }

  getSuppressedCount(eventKind: DesktopNotificationEventKind, nowMs?: number): number {
    const existing = this.buckets.get(eventKind);
    if (!existing) return 0;
    const ts = typeof nowMs === "number" && Number.isFinite(nowMs) ? nowMs : this.now();
    if (ts - existing.windowStartedAt >= this.windowMs || ts < existing.windowStartedAt) {
      return 0;
    }
    return existing.suppressed;
  }

  reset(eventKind?: DesktopNotificationEventKind): void {
    if (eventKind) {
      this.buckets.delete(eventKind);
    } else {
      this.buckets.clear();
    }
  }
}
