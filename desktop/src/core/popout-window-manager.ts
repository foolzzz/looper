import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {
  type DisplayWorkArea,
  type WindowBoundsDefaults,
  clampWindowBounds,
} from "./window-state";

export const DEFAULT_POPOUT_WIDTH = 1080;
export const DEFAULT_POPOUT_HEIGHT = 820;
export const MIN_POPOUT_WIDTH = 640;
export const MIN_POPOUT_HEIGHT = 480;
export const POPOUT_BOUNDS_MAX_ENTRIES = 32;
export const MAX_POPOUT_KEY_LENGTH = 80;

export interface PopoutBounds {
  x?: number;
  y?: number;
  width: number;
  height: number;
}

export interface PopoutEntry {
  windowId: number;
  key: string;
  routeHash: string;
  focused: boolean;
  visible: boolean;
}

interface StoredPopoutBoundsEntry extends PopoutBounds {
  updatedAt: number;
}

interface PersistedPopoutBoundsFile {
  version: 1;
  entries: Record<string, StoredPopoutBoundsEntry>;
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

/**
 * Normalize a pop-out window key (e.g. `gates`, `task:<id>`, `preview:<id>`):
 * preserves case-sensitive identifiers while restricting characters to `[A-Za-z0-9:._-]`
 * and clamping length to at most 80 characters.
 */
export function normalizePopoutKey(raw: string): string {
  if (typeof raw !== "string") {
    return "default";
  }
  const cleaned = raw
    .trim()
    .replace(/\.{2,}/g, "-")
    .replace(/[^A-Za-z0-9:._-]+/g, "-")
    .replace(/-{2,}/g, "-")
    .replace(/^[-.:]+|[-.:]+$/g, "")
    .slice(0, MAX_POPOUT_KEY_LENGTH)
    .replace(/[-.:]+$/g, "");
  return cleaned || "default";
}

function normalizeRouteHashSegment(raw: string | null | undefined): string {
  if (typeof raw !== "string") {
    return "#work";
  }
  const cleaned = raw.replace(/[\r\n]/g, "").trim().replace(/^\/+/, "");
  if (!cleaned || cleaned === "#" || cleaned === "#/") {
    return "#work";
  }
  return cleaned.startsWith("#") ? cleaned : `#${cleaned}`;
}

/**
 * Build a validated same-origin pop-out URL (`<origin><pathname>?popout=1#<hash>`).
 * Returns `null` for non-HTTP(S) base URLs, malformed inputs, or cross-origin route targets.
 */
export function buildPopoutUrl(baseUrl: string, routeHash: string): string | null {
  if (typeof baseUrl !== "string" || !baseUrl.trim()) {
    return null;
  }

  let base: URL;
  try {
    base = new URL(baseUrl);
  } catch {
    return null;
  }
  if (base.protocol !== "http:" && base.protocol !== "https:") {
    return null;
  }

  const trimmedRoute = typeof routeHash === "string" ? routeHash.replace(/[\r\n]/g, "").trim() : "";
  if (trimmedRoute.startsWith("//")) {
    return null;
  }

  let normalizedHash: string;
  if (/^[a-zA-Z][a-zA-Z\d+\-.]*:/.test(trimmedRoute)) {
    let parsedTarget: URL;
    try {
      parsedTarget = new URL(trimmedRoute);
    } catch {
      return null;
    }
    if (parsedTarget.protocol !== "http:" && parsedTarget.protocol !== "https:") {
      return null;
    }
    if (parsedTarget.origin !== base.origin) {
      return null;
    }
    normalizedHash = normalizeRouteHashSegment(parsedTarget.hash);
  } else {
    normalizedHash = normalizeRouteHashSegment(trimmedRoute);
  }

  const out = new URL(base.origin + (base.pathname || "/"));
  out.searchParams.set("popout", "1");
  out.hash = normalizedHash;
  return out.toString();
}

export function derivePopoutKeyFromHash(routeHash: string): string {
  const withoutPrefix = routeHash.replace(/^#\/?/, "");
  const queryIdx = withoutPrefix.indexOf("?");
  const pathOnly = (queryIdx >= 0 ? withoutPrefix.slice(0, queryIdx) : withoutPrefix).replace(
    /\/+$/,
    "",
  );
  const queryString = queryIdx >= 0 ? withoutPrefix.slice(queryIdx + 1) : "";
  const hashParams = queryString ? new URLSearchParams(queryString) : null;
  const segments = pathOnly.split("/").filter(Boolean);
  if (segments.length === 0) {
    return "work";
  }
  const head = segments[0].toLowerCase();
  if (head === "gates") {
    return "gates";
  }
  if (
    head === "work" &&
    segments.length >= 3 &&
    segments[1].toLowerCase() === "view" &&
    segments[2].toLowerCase() === "gates"
  ) {
    return "gates";
  }
  if (head === "tasks" && segments.length >= 2) {
    const taskId = safeDecode(segments[1]);
    const liveWorker = hashParams?.get("liveWorker")?.trim();
    if (liveWorker) {
      return normalizePopoutKey(`worker:${taskId}:${liveWorker}`);
    }
    return normalizePopoutKey(`task:${taskId}`);
  }
  if (head === "work" && segments.length >= 3 && segments[1].toLowerCase() === "task") {
    const taskId = safeDecode(segments[2]);
    const liveWorker = hashParams?.get("liveWorker")?.trim();
    if (liveWorker) {
      return normalizePopoutKey(`worker:${taskId}:${liveWorker}`);
    }
    return normalizePopoutKey(`task:${taskId}`);
  }
  if (head === "work" && segments.length === 1) {
    const specialistId = hashParams?.get("specialist")?.trim();
    if (specialistId) {
      return normalizePopoutKey(`specialist:${specialistId}`);
    }
  }
  if (head === "work" && segments.length >= 3 && segments[1].toLowerCase() === "manager") {
    const managerId = safeDecode(segments[2]);
    const sessionKey = hashParams?.get("session")?.trim();
    if (sessionKey) {
      return normalizePopoutKey(`manager:${managerId}:${sessionKey}`);
    }
  }
  return normalizePopoutKey(segments.map(safeDecode).join(":"));
}

/**
 * Build the canonical route hash for popping out a Resident Specialist direct-chat window
 * (`#work?specialist=<id>` or `#work?specialist=<id>&project=<project_id>`).
 */
export function buildSpecialistPopoutHash(
  specialistId: string,
  projectId?: string | null,
): string {
  const cleanId = specialistId.trim();
  if (!cleanId) return "#work";
  const params = new URLSearchParams();
  params.set("specialist", cleanId);
  if (typeof projectId === "string" && projectId.trim()) {
    params.set("project", projectId.trim());
  }
  return `#work?${params.toString()}`;
}

/**
 * Detect whether `targetUrl` is a same-origin pop-out request (`?popout=1#...`)
 * for the active Looper server so `setWindowOpenHandler` can route it to the native
 * pop-out manager while keeping external links opening in the OS browser.
 */
export function isSameOriginPopoutUrl(
  targetUrl: string,
  serverOrigin: string,
): { routeHash: string; key: string } | null {
  if (typeof targetUrl !== "string" || typeof serverOrigin !== "string") {
    return null;
  }

  let parsedTarget: URL;
  let parsedServer: URL;
  try {
    parsedTarget = new URL(targetUrl);
    parsedServer = new URL(serverOrigin);
  } catch {
    return null;
  }

  if (
    (parsedTarget.protocol !== "http:" && parsedTarget.protocol !== "https:") ||
    (parsedServer.protocol !== "http:" && parsedServer.protocol !== "https:")
  ) {
    return null;
  }
  if (parsedTarget.origin !== parsedServer.origin) {
    return null;
  }
  if (parsedTarget.searchParams.get("popout") !== "1") {
    return null;
  }

  const routeHash = normalizeRouteHashSegment(parsedTarget.hash);
  const explicitKey = parsedTarget.searchParams.get("popoutKey");
  const key =
    explicitKey && explicitKey.trim()
      ? normalizePopoutKey(explicitKey)
      : derivePopoutKeyFromHash(routeHash);

  return { routeHash, key };
}

export interface PopoutBoundsStoreOptions {
  maxEntries?: number;
  defaults?: WindowBoundsDefaults;
  now?: () => number;
}

/**
 * Per-key pop-out window bounds store backed by atomic JSON persistence with an LRU cap
 * (default 32 entries) and display `workArea` clamping via `clampWindowBounds`.
 */
export class PopoutBoundsStore {
  private readonly filePath: string;
  private readonly maxEntries: number;
  private readonly defaults: Required<WindowBoundsDefaults>;
  private readonly now: () => number;
  private readonly entries = new Map<string, StoredPopoutBoundsEntry>();

  constructor(filePath: string, options: PopoutBoundsStoreOptions = {}) {
    this.filePath = filePath;
    this.maxEntries =
      typeof options.maxEntries === "number" && Number.isFinite(options.maxEntries) && options.maxEntries >= 1
        ? Math.floor(options.maxEntries)
        : POPOUT_BOUNDS_MAX_ENTRIES;
    this.defaults = {
      width: options.defaults?.width ?? DEFAULT_POPOUT_WIDTH,
      height: options.defaults?.height ?? DEFAULT_POPOUT_HEIGHT,
      minWidth: options.defaults?.minWidth ?? MIN_POPOUT_WIDTH,
      minHeight: options.defaults?.minHeight ?? MIN_POPOUT_HEIGHT,
    };
    this.now = options.now ?? (() => Date.now());
    this.loadFromDisk();
  }

  private loadFromDisk(): void {
    try {
      const raw = fs.readFileSync(this.filePath, "utf8");
      const parsed = JSON.parse(raw) as Partial<PersistedPopoutBoundsFile> | null;
      if (!parsed || typeof parsed !== "object" || !parsed.entries || typeof parsed.entries !== "object") {
        return;
      }

      const validRows: Array<[string, StoredPopoutBoundsEntry]> = [];
      for (const [rawKey, value] of Object.entries(parsed.entries)) {
        if (!value || typeof value !== "object") continue;
        const width = isFiniteNumber(value.width) && value.width > 0 ? Math.round(value.width) : null;
        const height = isFiniteNumber(value.height) && value.height > 0 ? Math.round(value.height) : null;
        if (width === null || height === null) continue;

        const key = normalizePopoutKey(rawKey);
        const hasPos = isFiniteNumber(value.x) && isFiniteNumber(value.y);
        const updatedAt = isFiniteNumber(value.updatedAt) ? value.updatedAt : 0;
        validRows.push([
          key,
          {
            ...(hasPos ? { x: Math.round(value.x!), y: Math.round(value.y!) } : {}),
            width,
            height,
            updatedAt,
          },
        ]);
      }

      validRows.sort((a, b) => a[1].updatedAt - b[1].updatedAt);
      const kept = validRows.slice(-this.maxEntries);
      for (const [key, entry] of kept) {
        this.entries.delete(key);
        this.entries.set(key, entry);
      }
    } catch {
      // Missing or corrupt JSON degrades gracefully to empty store.
    }
  }

  private saveToDisk(): void {
    const record: Record<string, StoredPopoutBoundsEntry> = {};
    for (const [key, entry] of this.entries.entries()) {
      record[key] = entry;
    }
    const payload: PersistedPopoutBoundsFile = {
      version: 1,
      entries: record,
    };
    const dir = path.dirname(this.filePath);
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    const tmpPath = `${this.filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
    fs.writeFileSync(tmpPath, JSON.stringify(payload, null, 2) + "\n", { mode: 0o600 });
    fs.renameSync(tmpPath, this.filePath);
  }

  has(rawKey: string): boolean {
    return this.entries.has(normalizePopoutKey(rawKey));
  }

  size(): number {
    return this.entries.size;
  }

  listKeys(): string[] {
    return [...this.entries.keys()];
  }

  get(rawKey: string, displays: DisplayWorkArea[]): PopoutBounds {
    const key = normalizePopoutKey(rawKey);
    const saved = this.entries.get(key);
    if (saved) {
      // Promote accessed key to most-recently-used position.
      this.entries.delete(key);
      this.entries.set(key, { ...saved, updatedAt: this.now() });
    }
    const clamped = clampWindowBounds(
      saved ? { ...saved, isMaximized: false } : null,
      displays,
      this.defaults,
    );
    return {
      ...(isFiniteNumber(clamped.x) && isFiniteNumber(clamped.y)
        ? { x: clamped.x, y: clamped.y }
        : {}),
      width: clamped.width,
      height: clamped.height,
    };
  }

  set(rawKey: string, bounds: PopoutBounds): PopoutBounds {
    const key = normalizePopoutKey(rawKey);
    const width = Math.round(
      Math.max(
        this.defaults.minWidth,
        isFiniteNumber(bounds.width) && bounds.width > 0 ? bounds.width : this.defaults.width,
      ),
    );
    const height = Math.round(
      Math.max(
        this.defaults.minHeight,
        isFiniteNumber(bounds.height) && bounds.height > 0 ? bounds.height : this.defaults.height,
      ),
    );
    const hasPos = isFiniteNumber(bounds.x) && isFiniteNumber(bounds.y);
    const entry: StoredPopoutBoundsEntry = {
      ...(hasPos ? { x: Math.round(bounds.x!), y: Math.round(bounds.y!) } : {}),
      width,
      height,
      updatedAt: this.now(),
    };

    this.entries.delete(key);
    this.entries.set(key, entry);

    while (this.entries.size > this.maxEntries) {
      const oldestKey = this.entries.keys().next().value;
      if (oldestKey === undefined) break;
      this.entries.delete(oldestKey);
    }

    this.saveToDisk();
    return {
      ...(hasPos ? { x: entry.x, y: entry.y } : {}),
      width: entry.width,
      height: entry.height,
    };
  }

  delete(rawKey: string): boolean {
    const key = normalizePopoutKey(rawKey);
    if (!this.entries.delete(key)) {
      return false;
    }
    this.saveToDisk();
    return true;
  }
}

/**
 * In-memory registry of currently open pop-out windows, supporting deduplication by key
 * and reporting focused window hashes to notification focus suppression.
 */
export class PopoutRegistry {
  private readonly byKey = new Map<string, PopoutEntry>();
  private readonly keyByWindowId = new Map<number, string>();

  register(input: {
    windowId: number;
    key: string;
    routeHash: string;
    focused?: boolean;
    visible?: boolean;
  }): PopoutEntry {
    const key = normalizePopoutKey(input.key);
    const routeHash = normalizeRouteHashSegment(input.routeHash);

    const existingForKey = this.byKey.get(key);
    if (existingForKey) {
      this.keyByWindowId.delete(existingForKey.windowId);
    }
    const existingKeyForWin = this.keyByWindowId.get(input.windowId);
    if (existingKeyForWin && existingKeyForWin !== key) {
      this.byKey.delete(existingKeyForWin);
    }

    const entry: PopoutEntry = {
      windowId: input.windowId,
      key,
      routeHash,
      focused: input.focused ?? false,
      visible: input.visible ?? true,
    };
    this.byKey.set(key, entry);
    this.keyByWindowId.set(input.windowId, key);
    return { ...entry };
  }

  findByKey(rawKey: string): PopoutEntry | null {
    const entry = this.byKey.get(normalizePopoutKey(rawKey));
    return entry ? { ...entry } : null;
  }

  findByWindowId(windowId: number): PopoutEntry | null {
    const key = this.keyByWindowId.get(windowId);
    if (!key) return null;
    const entry = this.byKey.get(key);
    return entry ? { ...entry } : null;
  }

  unregisterByWindowId(windowId: number): PopoutEntry | null {
    const key = this.keyByWindowId.get(windowId);
    if (!key) return null;
    this.keyByWindowId.delete(windowId);
    const entry = this.byKey.get(key) ?? null;
    this.byKey.delete(key);
    return entry ? { ...entry } : null;
  }

  unregisterByKey(rawKey: string): PopoutEntry | null {
    const key = normalizePopoutKey(rawKey);
    const entry = this.byKey.get(key);
    if (!entry) return null;
    this.byKey.delete(key);
    this.keyByWindowId.delete(entry.windowId);
    return { ...entry };
  }

  updateFocus(windowId: number, focused: boolean): void {
    const key = this.keyByWindowId.get(windowId);
    if (!key) return;
    const entry = this.byKey.get(key);
    if (entry) {
      entry.focused = Boolean(focused);
    }
  }

  updateVisibility(windowId: number, visible: boolean): void {
    const key = this.keyByWindowId.get(windowId);
    if (!key) return;
    const entry = this.byKey.get(key);
    if (entry) {
      entry.visible = Boolean(visible);
    }
  }

  updateRouteHash(windowId: number, routeHash: string): void {
    const key = this.keyByWindowId.get(windowId);
    if (!key) return;
    const entry = this.byKey.get(key);
    if (entry) {
      entry.routeHash = normalizeRouteHashSegment(routeHash);
    }
  }

  getFocusedHashes(): string[] {
    const hashes: string[] = [];
    for (const entry of this.byKey.values()) {
      if (entry.focused && entry.visible && entry.routeHash) {
        hashes.push(entry.routeHash);
      }
    }
    return hashes;
  }

  getFocusedWindows(): Array<{ focused: boolean; hash: string }> {
    const windows: Array<{ focused: boolean; hash: string }> = [];
    for (const entry of this.byKey.values()) {
      if (entry.focused && entry.visible) {
        windows.push({ focused: true, hash: entry.routeHash });
      }
    }
    return windows;
  }

  list(): PopoutEntry[] {
    return [...this.byKey.values()].map((e) => ({ ...e }));
  }

  size(): number {
    return this.byKey.size;
  }

  clear(): void {
    this.byKey.clear();
    this.keyByWindowId.clear();
  }
}
