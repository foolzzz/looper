export interface DeferredStartupTask {
  label: string;
  run: () => void | Promise<void>;
}

export interface StartupDeferralQueueOptions {
  /** Scheduler used to chain tasks across event-loop ticks (default: `setImmediate`). */
  scheduleImmediate?: (cb: () => void) => unknown;
  onError?: (label: string, error: unknown) => void;
}

/**
 * Defers non-critical startup work (tray population, update checks, polling,
 * auxiliary pop-out restoration) until after the first main window becomes
 * ready-to-show, draining one task per `setImmediate` turn so first paint stays snappy.
 */
export class StartupDeferralQueue {
  private readonly queue: DeferredStartupTask[] = [];
  private readonly scheduleImmediate: (cb: () => void) => unknown;
  private readonly onError?: (label: string, error: unknown) => void;
  private ready = false;
  private draining = false;
  private disposed = false;
  private drainWaiters: Array<() => void> = [];

  constructor(options: StartupDeferralQueueOptions = {}) {
    this.scheduleImmediate = options.scheduleImmediate ?? ((cb) => setImmediate(cb));
    this.onError = options.onError;
  }

  enqueue(label: string, run: () => void | Promise<void>): void {
    if (this.disposed) return;
    this.queue.push({ label, run });
    if (this.ready && !this.draining) {
      this.scheduleNext();
    }
  }

  markReady(): void {
    if (this.disposed || this.ready) return;
    this.ready = true;
    if (this.queue.length === 0) {
      this.resolveWaiters();
      return;
    }
    this.scheduleNext();
  }

  isReady(): boolean {
    return this.ready;
  }

  pendingCount(): number {
    return this.queue.length;
  }

  whenDrained(): Promise<void> {
    if (this.disposed || (this.ready && !this.draining && this.queue.length === 0)) {
      return Promise.resolve();
    }
    return new Promise<void>((resolve) => {
      this.drainWaiters.push(resolve);
    });
  }

  dispose(): void {
    this.disposed = true;
    this.queue.length = 0;
    this.draining = false;
    this.resolveWaiters();
  }

  private resolveWaiters(): void {
    const waiters = this.drainWaiters;
    this.drainWaiters = [];
    for (const resolve of waiters) {
      resolve();
    }
  }

  private scheduleNext(): void {
    if (this.disposed) {
      this.draining = false;
      this.resolveWaiters();
      return;
    }
    const next = this.queue.shift();
    if (!next) {
      this.draining = false;
      this.resolveWaiters();
      return;
    }
    this.draining = true;
    this.scheduleImmediate(() => {
      if (this.disposed) {
        this.draining = false;
        this.resolveWaiters();
        return;
      }
      Promise.resolve()
        .then(() => next.run())
        .catch((err: unknown) => {
          this.onError?.(next.label, err);
        })
        .finally(() => {
          this.scheduleNext();
        });
    });
  }
}

export interface BackgroundThrottlingTarget {
  isDestroyed?: () => boolean;
  setBackgroundThrottling: (allowed: boolean) => void;
}

interface ManagedThrottlingEntry {
  target: BackgroundThrottlingTarget;
  visible: boolean;
  leases: Set<string>;
  lastApplied: boolean | null;
}

/**
 * Coordinates Electron `webContents.setBackgroundThrottling(allowed)` leases across
 * main and pop-out windows: hidden windows throttle background timers/renders unless
 * they hold an active foreground streaming lease.
 */
export class BackgroundThrottlingLeaseManager {
  private readonly entries = new Map<string, ManagedThrottlingEntry>();

  register(id: string, target: BackgroundThrottlingTarget, visible: boolean): void {
    const existing = this.entries.get(id);
    const leases = existing ? existing.leases : new Set<string>();
    const entry: ManagedThrottlingEntry = {
      target,
      visible: Boolean(visible),
      leases,
      lastApplied: null,
    };
    this.entries.set(id, entry);
    this.apply(entry);
  }

  unregister(id: string): void {
    this.entries.delete(id);
  }

  setVisible(id: string, visible: boolean): void {
    const entry = this.entries.get(id);
    if (!entry) return;
    entry.visible = Boolean(visible);
    this.apply(entry);
  }

  acquireLease(id: string, leaseKey: string): () => void {
    const entry = this.entries.get(id);
    if (!entry) return () => {};
    entry.leases.add(leaseKey);
    this.apply(entry);
    return () => {
      this.releaseLease(id, leaseKey);
    };
  }

  releaseLease(id: string, leaseKey: string): void {
    const entry = this.entries.get(id);
    if (!entry) return;
    if (entry.leases.delete(leaseKey)) {
      this.apply(entry);
    }
  }

  isThrottled(id: string): boolean {
    const entry = this.entries.get(id);
    if (!entry) return false;
    return !entry.visible && entry.leases.size === 0;
  }

  private apply(entry: ManagedThrottlingEntry): void {
    if (entry.target.isDestroyed?.()) return;
    const shouldThrottle = !entry.visible && entry.leases.size === 0;
    if (entry.lastApplied === shouldThrottle) return;
    entry.lastApplied = shouldThrottle;
    try {
      entry.target.setBackgroundThrottling(shouldThrottle);
    } catch {
      // Ignore disposed webContents errors cleanly.
    }
  }
}
