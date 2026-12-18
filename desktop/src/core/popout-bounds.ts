import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {
  DEFAULT_POPOUT_HEIGHT,
  DEFAULT_POPOUT_WIDTH,
  MIN_POPOUT_HEIGHT,
  MIN_POPOUT_WIDTH,
  POPOUT_BOUNDS_MAX_ENTRIES,
  type PopoutBounds,
  PopoutBoundsStore,
  normalizePopoutKey,
} from "./popout-window-manager";
import { type DisplayWorkArea, clampWindowBounds } from "./window-state";

export {
  DEFAULT_POPOUT_HEIGHT,
  DEFAULT_POPOUT_WIDTH,
  MIN_POPOUT_HEIGHT,
  MIN_POPOUT_WIDTH,
  POPOUT_BOUNDS_MAX_ENTRIES,
  type PopoutBounds,
  PopoutBoundsStore,
  normalizePopoutKey,
};

export const MAX_PERSISTED_OPEN_POPOUTS = 12;

export interface PersistedOpenPopoutWindow {
  key: string;
  routeHash: string;
  title?: string;
  bounds: PopoutBounds;
}

interface PersistedOpenPopoutsFile {
  version: 1;
  serverId?: string;
  updatedAt: number;
  windows: PersistedOpenPopoutWindow[];
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function normalizePersistedRouteHash(raw: unknown): string {
  if (typeof raw !== "string") return "#work";
  const cleaned = raw.replace(/[\r\n]/g, "").trim().replace(/^\/+/, "");
  if (!cleaned || cleaned === "#" || cleaned === "#/") return "#work";
  return cleaned.startsWith("#") ? cleaned : `#${cleaned}`;
}

function sanitizeRawBounds(raw: unknown): PopoutBounds {
  const rec = raw && typeof raw === "object" ? (raw as Partial<PopoutBounds>) : {};
  const width = Math.round(
    Math.max(
      MIN_POPOUT_WIDTH,
      isFiniteNumber(rec.width) && rec.width > 0 ? rec.width : DEFAULT_POPOUT_WIDTH,
    ),
  );
  const height = Math.round(
    Math.max(
      MIN_POPOUT_HEIGHT,
      isFiniteNumber(rec.height) && rec.height > 0 ? rec.height : DEFAULT_POPOUT_HEIGHT,
    ),
  );
  const hasPos = isFiniteNumber(rec.x) && isFiniteNumber(rec.y);
  return {
    ...(hasPos ? { x: Math.round(rec.x!), y: Math.round(rec.y!) } : {}),
    width,
    height,
  };
}

export interface PopoutOpenWindowsStoreOptions {
  maxWindows?: number;
  now?: () => number;
}

/**
 * Atomic JSON store for the currently open pop-out windows (`key`, `routeHash`, `title`, `bounds`)
 * so multi-window desktop sessions restore cleanly across relaunches with safe display clamping.
 */
export class PopoutOpenWindowsStore {
  private readonly filePath: string;
  private readonly maxWindows: number;
  private readonly now: () => number;

  constructor(filePath: string, options: PopoutOpenWindowsStoreOptions = {}) {
    this.filePath = filePath;
    this.maxWindows =
      typeof options.maxWindows === "number" &&
      Number.isFinite(options.maxWindows) &&
      options.maxWindows >= 1
        ? Math.floor(options.maxWindows)
        : MAX_PERSISTED_OPEN_POPOUTS;
    this.now = options.now ?? (() => Date.now());
  }

  save(
    windows: readonly PersistedOpenPopoutWindow[],
    serverId?: string,
  ): PersistedOpenPopoutWindow[] {
    const deduped: PersistedOpenPopoutWindow[] = [];
    const seen = new Set<string>();

    for (const item of windows) {
      if (!item || typeof item !== "object") continue;
      const key = normalizePopoutKey(item.key);
      if (seen.has(key)) continue;
      seen.add(key);
      const routeHash = normalizePersistedRouteHash(item.routeHash);
      const title = typeof item.title === "string" && item.title.trim() ? item.title.trim() : undefined;
      deduped.push({
        key,
        routeHash,
        ...(title ? { title } : {}),
        bounds: sanitizeRawBounds(item.bounds),
      });
      if (deduped.length >= this.maxWindows) break;
    }

    const payload: PersistedOpenPopoutsFile = {
      version: 1,
      ...(serverId?.trim() ? { serverId: serverId.trim() } : {}),
      updatedAt: this.now(),
      windows: deduped,
    };

    const dir = path.dirname(this.filePath);
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    const tmpPath = `${this.filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
    fs.writeFileSync(tmpPath, JSON.stringify(payload, null, 2) + "\n", { mode: 0o600 });
    fs.renameSync(tmpPath, this.filePath);
    return deduped;
  }

  load(displays: DisplayWorkArea[], expectedServerId?: string): PersistedOpenPopoutWindow[] {
    try {
      const raw = fs.readFileSync(this.filePath, "utf8");
      const parsed = JSON.parse(raw) as Partial<PersistedOpenPopoutsFile> | null;
      if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.windows)) {
        return [];
      }
      if (
        expectedServerId?.trim() &&
        typeof parsed.serverId === "string" &&
        parsed.serverId.trim() &&
        parsed.serverId.trim() !== expectedServerId.trim()
      ) {
        return [];
      }

      const restored: PersistedOpenPopoutWindow[] = [];
      const seen = new Set<string>();
      for (const item of parsed.windows) {
        if (!item || typeof item !== "object") continue;
        const key = normalizePopoutKey(String(item.key ?? ""));
        if (seen.has(key)) continue;
        seen.add(key);

        const routeHash = normalizePersistedRouteHash(item.routeHash);
        const title =
          typeof item.title === "string" && item.title.trim() ? item.title.trim() : undefined;
        const rawBounds = sanitizeRawBounds(item.bounds);
        const clamped = clampWindowBounds(
          { ...rawBounds, isMaximized: false },
          displays,
          {
            width: DEFAULT_POPOUT_WIDTH,
            height: DEFAULT_POPOUT_HEIGHT,
            minWidth: MIN_POPOUT_WIDTH,
            minHeight: MIN_POPOUT_HEIGHT,
          },
        );
        restored.push({
          key,
          routeHash,
          ...(title ? { title } : {}),
          bounds: {
            ...(isFiniteNumber(clamped.x) && isFiniteNumber(clamped.y)
              ? { x: clamped.x, y: clamped.y }
              : {}),
            width: clamped.width,
            height: clamped.height,
          },
        });
        if (restored.length >= this.maxWindows) break;
      }
      return restored;
    } catch {
      return [];
    }
  }

  clear(): void {
    try {
      fs.rmSync(this.filePath, { force: true });
    } catch {
      // Ignore missing file.
    }
  }
}
