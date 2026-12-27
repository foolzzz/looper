import crypto from "node:crypto";

export interface EmbeddedBrowserBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface EmbeddedBrowserTabSummary {
  tabId: string;
  worktreeKey: string;
  sessionKey?: string;
  profileId: string;
  partitionName: string;
  url: string;
  title: string;
  state: "open" | "closed";
  humanControl: boolean;
  crashed: boolean;
}

export type EmbeddedBrowserTabEvent =
  | { type: "tab-opened"; tab: EmbeddedBrowserTabSummary }
  | { type: "tab-closed"; tabId: string; worktreeKey: string }
  | { type: "navigated"; tabId: string; url: string; title: string }
  | { type: "human-control-changed"; tabId: string; active: boolean }
  | { type: "crashed"; tabId: string; reason: string }
  | { type: "cookies-updated"; profileId: string; domains: string[] };

export interface EmbeddedBrowserOpenRequest {
  worktreeKey: string;
  sessionKey?: string;
  profileId?: string;
  url: string;
}

export interface EmbeddedBrowserSyncBoundsRequest {
  tabId: string;
  bounds: EmbeddedBrowserBounds;
  visible: boolean;
}

export interface EmbeddedBrowserCookieRecord {
  name: string;
  value: string;
  domain: string;
  path?: string;
  expires?: number;
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: "Strict" | "Lax" | "None";
}

export interface EmbeddedBrowserHardenedWebPreferences {
  partition: string;
  contextIsolation: true;
  nodeIntegration: false;
  sandbox: true;
  webSecurity: true;
  allowRunningInsecureContent: false;
}

export interface ManagedWebContents {
  isDestroyed(): boolean;
  close(): void;
  loadURL(url: string): Promise<void> | void;
  reload(): void;
  getURL(): string;
  getTitle(): string;
  setWindowOpenHandler(
    handler: (details: { url: string }) => { action: "allow" | "deny" },
  ): void;
  on(event: string, listener: (...args: unknown[]) => void): void;
}

export interface ManagedWebContentsView {
  webContents: ManagedWebContents;
  setBounds(bounds: EmbeddedBrowserBounds): void;
  setVisible?(visible: boolean): void;
}

export interface ManagedCookieStore {
  set(details: {
    url: string;
    name: string;
    value: string;
    domain?: string;
    path?: string;
    secure?: boolean;
    httpOnly?: boolean;
    expirationDate?: number;
    sameSite?: "unspecified" | "no_restriction" | "lax" | "strict";
  }): Promise<void>;
  get(filter: { domain?: string }): Promise<Array<{ name: string; domain?: string; path?: string }>>;
  remove(url: string, name: string): Promise<void>;
}

export interface ManagedPartitionSession {
  cookies: ManagedCookieStore;
  setPermissionRequestHandler(
    handler: (
      webContents: unknown,
      permission: string,
      callback: (permissionGranted: boolean) => void,
    ) => void,
  ): void;
}

export interface ManagedHostWindow {
  isDestroyed(): boolean;
  contentView: {
    addChildView(view: ManagedWebContentsView): void;
    removeChildView(view: ManagedWebContentsView): void;
  };
}

export interface EmbeddedBrowserManagerDeps {
  createView: (webPreferences: EmbeddedBrowserHardenedWebPreferences) => ManagedWebContentsView;
  getSessionForPartition: (partitionName: string) => ManagedPartitionSession;
  getHostWindow: () => ManagedHostWindow | null;
  chromeHeightOffset?: number;
  allowedHosts?: readonly string[];
  allowClipboardPermissions?: boolean;
  onTabEvent?: (ev: EmbeddedBrowserTabEvent) => void;
}

const PROFILE_ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const HOST_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const LOCAL_HTTP_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);
const DENIED_PERMISSIONS = new Set([
  "media",
  "camera",
  "microphone",
  "geolocation",
  "notifications",
  "midi",
  "midiSysex",
  "pointerLock",
  "openExternal",
  "hid",
  "serial",
  "usb",
]);

export function sanitizeProfileId(raw?: string): string {
  const cleaned = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (!cleaned) return "default";
  if (!PROFILE_ID_RE.test(cleaned)) {
    throw new Error("Invalid browser profileId: expected lowercase alphanumeric, '-' or '_' (max 64 chars)");
  }
  return cleaned;
}

export function partitionNameForProfile(profileId?: string): string {
  return `persist:looper-browser-${sanitizeProfileId(profileId)}`;
}

export function normalizeAllowedDomain(raw: string): string {
  const domain = raw.trim().toLowerCase();
  if (!domain || domain.includes("*")) {
    throw new Error(`Invalid or wildcard domain: ${raw}`);
  }
  if (
    domain.startsWith(".") ||
    domain.endsWith(".") ||
    domain.includes("..") ||
    /[\/\\:?#@\s\0]/.test(domain) ||
    domain.length > 253
  ) {
    throw new Error(`Invalid hostname: ${raw}`);
  }
  const labels = domain.split(".");
  if (labels.length === 1 && labels[0] !== "localhost") {
    throw new Error(`Domain must be a fully qualified hostname or localhost: ${raw}`);
  }
  for (const label of labels) {
    if (!HOST_LABEL_RE.test(label)) {
      throw new Error(`Invalid hostname label in domain: ${raw}`);
    }
  }
  return domain;
}

export function validateNavigationUrl(
  rawUrl: string,
  allowedHosts?: readonly string[],
): { ok: true; url: string; hostname: string } | { ok: false; error: string } {
  const trimmed = typeof rawUrl === "string" ? rawUrl.trim() : "";
  if (!trimmed) {
    return { ok: false, error: "URL must not be empty" };
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: "Invalid URL format" };
  }
  const protocol = parsed.protocol.toLowerCase();
  const hostname = parsed.hostname.toLowerCase();
  if (protocol === "https:") {
    // Allowed unless restricted by allowedHosts below.
  } else if (protocol === "http:") {
    const explicitlyAllowed = Boolean(
      allowedHosts && allowedHosts.some((h) => h.trim().toLowerCase() === hostname),
    );
    if (!LOCAL_HTTP_HOSTS.has(hostname) && !explicitlyAllowed) {
      return {
        ok: false,
        error: "Plain HTTP is only allowed for localhost/127.0.0.1 or explicitly allowlisted hosts",
      };
    }
  } else {
    return { ok: false, error: `Disallowed URL scheme: ${protocol}` };
  }

  if (allowedHosts && allowedHosts.length > 0) {
    const allowSet = new Set(allowedHosts.map((h) => h.trim().toLowerCase()).filter(Boolean));
    if (!allowSet.has(hostname)) {
      return { ok: false, error: `Host ${hostname} is not in allowedHosts` };
    }
  }
  return { ok: true, url: parsed.toString(), hostname };
}

function generateTabId(): string {
  return `ebt_${crypto.randomBytes(6).toString("hex")}`;
}

function mapSameSite(sameSite?: string): "lax" | "strict" | "no_restriction" {
  if (sameSite === "Strict") return "strict";
  if (sameSite === "None") return "no_restriction";
  return "lax";
}

interface TabEntry {
  summary: EmbeddedBrowserTabSummary;
  view: ManagedWebContentsView;
  attached: boolean;
  visible: boolean;
  lastBounds: EmbeddedBrowserBounds;
}

export class EmbeddedBrowserManager {
  private readonly deps: EmbeddedBrowserManagerDeps;
  private readonly chromeHeightOffset: number;
  private readonly tabs = new Map<string, TabEntry>();
  private readonly configuredPartitions = new Set<string>();
  private readonly listeners = new Set<(ev: EmbeddedBrowserTabEvent) => void>();

  constructor(deps: EmbeddedBrowserManagerDeps) {
    this.deps = deps;
    this.chromeHeightOffset = deps.chromeHeightOffset ?? 36;
    if (deps.onTabEvent) {
      this.listeners.add(deps.onTabEvent);
    }
  }

  onTabEvent(cb: (ev: EmbeddedBrowserTabEvent) => void): () => void {
    this.listeners.add(cb);
    return () => {
      this.listeners.delete(cb);
    };
  }

  private emit(ev: EmbeddedBrowserTabEvent): void {
    for (const listener of this.listeners) {
      try {
        listener(ev);
      } catch {
        // Isolate listener failures.
      }
    }
  }

  private ensurePartitionConfigured(partitionName: string): ManagedPartitionSession {
    const partSession = this.deps.getSessionForPartition(partitionName);
    if (!this.configuredPartitions.has(partitionName)) {
      partSession.setPermissionRequestHandler((_wc, permission, callback) => {
        if (DENIED_PERMISSIONS.has(permission)) {
          callback(false);
          return;
        }
        if (
          (permission === "clipboard-read" || permission === "clipboard-sanitized-write") &&
          this.deps.allowClipboardPermissions
        ) {
          callback(true);
          return;
        }
        callback(false);
      });
      this.configuredPartitions.add(partitionName);
    }
    return partSession;
  }

  listTabs(worktreeKey?: string): EmbeddedBrowserTabSummary[] {
    const filter = typeof worktreeKey === "string" && worktreeKey.trim() ? worktreeKey.trim() : null;
    const out: EmbeddedBrowserTabSummary[] = [];
    for (const entry of this.tabs.values()) {
      if (filter && entry.summary.worktreeKey !== filter) continue;
      out.push({ ...entry.summary });
    }
    return out;
  }

  async openTab(
    req: EmbeddedBrowserOpenRequest,
  ): Promise<{ ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string }> {
    const worktreeKey = typeof req.worktreeKey === "string" ? req.worktreeKey.trim() : "";
    if (!worktreeKey) {
      return { ok: false, error: "worktreeKey is required" };
    }
    let profileId: string;
    try {
      profileId = sanitizeProfileId(req.profileId);
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : String(err) };
    }
    const urlCheck = validateNavigationUrl(req.url, this.deps.allowedHosts);
    if (!urlCheck.ok) {
      return { ok: false, error: urlCheck.error };
    }

    const partitionName = partitionNameForProfile(profileId);
    this.ensurePartitionConfigured(partitionName);

    const webPreferences: EmbeddedBrowserHardenedWebPreferences = {
      partition: partitionName,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
    };
    const view = this.deps.createView(webPreferences);
    const tabId = generateTabId();

    const summary: EmbeddedBrowserTabSummary = {
      tabId,
      worktreeKey,
      sessionKey: req.sessionKey,
      profileId,
      partitionName,
      url: urlCheck.url,
      title: "",
      state: "open",
      humanControl: false,
      crashed: false,
    };

    const entry: TabEntry = {
      summary,
      view,
      attached: false,
      visible: false,
      lastBounds: { x: 0, y: 0, width: 0, height: 0 },
    };
    this.tabs.set(tabId, entry);

    view.webContents.setWindowOpenHandler(({ url }) => {
      const check = validateNavigationUrl(url, this.deps.allowedHosts);
      if (check.ok) {
        void this.openTab({
          worktreeKey: summary.worktreeKey,
          sessionKey: summary.sessionKey,
          profileId: summary.profileId,
          url: check.url,
        });
      }
      return { action: "deny" };
    });

    view.webContents.on("did-navigate", (_ev, navUrl) => {
      if (typeof navUrl === "string" && navUrl) {
        entry.summary.url = navUrl;
      }
      entry.summary.title = view.webContents.getTitle() || entry.summary.title;
      entry.summary.crashed = false;
      this.emit({
        type: "navigated",
        tabId,
        url: entry.summary.url,
        title: entry.summary.title,
      });
    });

    view.webContents.on("page-title-updated", (_ev, title) => {
      if (typeof title === "string") {
        entry.summary.title = title;
        this.emit({
          type: "navigated",
          tabId,
          url: entry.summary.url,
          title: entry.summary.title,
        });
      }
    });

    view.webContents.on("before-input-event", (_ev, input) => {
      const kind = typeof (input as { type?: unknown })?.type === "string"
        ? String((input as { type?: unknown }).type)
        : "";
      if (kind === "keyDown" || kind === "mouseDown" || kind === "mouseWheel" || kind === "rawKeyDown") {
        if (!entry.summary.humanControl) {
          entry.summary.humanControl = true;
          this.emit({ type: "human-control-changed", tabId, active: true });
        }
      }
    });

    view.webContents.on("render-process-gone", (_ev, details) => {
      const reason = typeof (details as { reason?: unknown })?.reason === "string"
        ? String((details as { reason?: unknown }).reason)
        : "crashed";
      entry.summary.crashed = true;
      this.emit({ type: "crashed", tabId, reason });
    });

    await view.webContents.loadURL(urlCheck.url);
    this.emit({ type: "tab-opened", tab: { ...entry.summary } });
    return { ok: true, tab: { ...entry.summary } };
  }

  async navigate(tabId: string, rawUrl: string): Promise<{ ok: boolean; url?: string; error?: string }> {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false, error: `Unknown tab: ${tabId}` };
    }
    const urlCheck = validateNavigationUrl(rawUrl, this.deps.allowedHosts);
    if (!urlCheck.ok) {
      return { ok: false, error: urlCheck.error };
    }
    entry.summary.url = urlCheck.url;
    entry.summary.crashed = false;
    await entry.view.webContents.loadURL(urlCheck.url);
    return { ok: true, url: urlCheck.url };
  }

  reloadTab(tabId: string): { ok: boolean; error?: string } {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false, error: `Unknown tab: ${tabId}` };
    }
    entry.summary.crashed = false;
    entry.view.webContents.reload();
    return { ok: true };
  }

  syncBounds(req: EmbeddedBrowserSyncBoundsRequest): { ok: boolean } {
    const entry = this.tabs.get(req.tabId);
    if (!entry) {
      return { ok: false };
    }
    const hostWindow = this.deps.getHostWindow();
    if (!hostWindow || hostWindow.isDestroyed()) {
      return { ok: false };
    }

    const width = Math.max(0, Math.round(req.bounds.width));
    const height = Math.max(0, Math.round(req.bounds.height));
    const x = Math.max(0, Math.round(req.bounds.x));
    const y = Math.max(0, Math.round(req.bounds.y) + this.chromeHeightOffset);
    const shouldShow = Boolean(req.visible) && width > 0 && height > 0;

    if (shouldShow) {
      // Hide any other visible embedded browser tab so only the active tab occupies the slot.
      for (const [otherId, other] of this.tabs.entries()) {
        if (otherId !== req.tabId && other.visible) {
          this.detachView(other, hostWindow);
        }
      }
      if (!entry.attached) {
        hostWindow.contentView.addChildView(entry.view);
        entry.attached = true;
      }
      entry.lastBounds = { x, y, width, height };
      entry.view.setBounds(entry.lastBounds);
      entry.view.setVisible?.(true);
      entry.visible = true;
    } else {
      this.detachView(entry, hostWindow);
    }
    return { ok: true };
  }

  setHumanControl(tabId: string, active: boolean): { ok: boolean } {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false };
    }
    const next = Boolean(active);
    if (entry.summary.humanControl !== next) {
      entry.summary.humanControl = next;
      this.emit({ type: "human-control-changed", tabId, active: next });
    }
    return { ok: true };
  }

  closeTab(tabId: string): { ok: boolean; error?: string } {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false, error: `Unknown tab: ${tabId}` };
    }
    const hostWindow = this.deps.getHostWindow();
    if (hostWindow && !hostWindow.isDestroyed()) {
      this.detachView(entry, hostWindow);
    }
    if (!entry.view.webContents.isDestroyed()) {
      entry.view.webContents.close();
    }
    entry.summary.state = "closed";
    this.tabs.delete(tabId);
    this.emit({ type: "tab-closed", tabId, worktreeKey: entry.summary.worktreeKey });
    return { ok: true };
  }

  hideAll(): void {
    const hostWindow = this.deps.getHostWindow();
    if (!hostWindow || hostWindow.isDestroyed()) return;
    for (const entry of this.tabs.values()) {
      this.detachView(entry, hostWindow);
    }
  }

  dispose(): void {
    for (const tabId of [...this.tabs.keys()]) {
      this.closeTab(tabId);
    }
  }

  async injectDomainCookies(
    profileId: string,
    allowedDomains: readonly string[],
    cookies: readonly EmbeddedBrowserCookieRecord[],
  ): Promise<{
    ok: boolean;
    profileId: string;
    domains: Array<{ domain: string; count: number; cookieNames: string[] }>;
    skippedCount: number;
  }> {
    const normProfile = sanitizeProfileId(profileId);
    if (!Array.isArray(allowedDomains) || allowedDomains.length === 0) {
      throw new Error("allowedDomains must be a non-empty list of explicit domains");
    }
    const allowSet = new Set(allowedDomains.map((d) => normalizeAllowedDomain(d)));
    const partitionName = partitionNameForProfile(normProfile);
    const partSession = this.ensurePartitionConfigured(partitionName);

    const byDomain = new Map<string, Set<string>>();
    const countByDomain = new Map<string, number>();
    let skippedCount = 0;

    for (const cookie of cookies) {
      const rawDomain = typeof cookie.domain === "string" ? cookie.domain.trim().toLowerCase() : "";
      const host = rawDomain.startsWith(".") ? rawDomain.slice(1) : rawDomain;
      if (!host || !allowSet.has(host)) {
        skippedCount += 1;
        continue;
      }
      const cookiePath = typeof cookie.path === "string" && cookie.path.startsWith("/") ? cookie.path : "/";
      const scheme = cookie.secure === false && LOCAL_HTTP_HOSTS.has(host) ? "http" : "https";
      const details: Parameters<ManagedCookieStore["set"]>[0] = {
        url: `${scheme}://${host}${cookiePath}`,
        name: cookie.name,
        value: cookie.value,
        domain: rawDomain.startsWith(".") ? rawDomain : undefined,
        path: cookiePath,
        secure: Boolean(cookie.secure),
        httpOnly: Boolean(cookie.httpOnly),
        sameSite: mapSameSite(cookie.sameSite),
      };
      if (typeof cookie.expires === "number" && Number.isFinite(cookie.expires) && cookie.expires > 0) {
        details.expirationDate = cookie.expires;
      }
      await partSession.cookies.set(details);
      countByDomain.set(host, (countByDomain.get(host) ?? 0) + 1);
      if (!byDomain.has(host)) byDomain.set(host, new Set());
      byDomain.get(host)!.add(cookie.name);
    }

    const domains = [...countByDomain.keys()].sort().map((domain) => ({
      domain,
      count: countByDomain.get(domain) ?? 0,
      cookieNames: [...(byDomain.get(domain) ?? new Set<string>())].sort(),
    }));

    if (domains.length > 0) {
      this.emit({
        type: "cookies-updated",
        profileId: normProfile,
        domains: domains.map((d) => d.domain),
      });
    }

    return {
      ok: true,
      profileId: normProfile,
      domains,
      skippedCount,
    };
  }

  async clearDomainCookies(profileId: string, domain: string): Promise<{ ok: boolean; removedCount: number }> {
    const normProfile = sanitizeProfileId(profileId);
    const normDomain = normalizeAllowedDomain(domain);
    const partitionName = partitionNameForProfile(normProfile);
    const partSession = this.ensurePartitionConfigured(partitionName);

    const existing = await partSession.cookies.get({ domain: normDomain });
    let removedCount = 0;
    for (const c of existing) {
      const host = (c.domain ?? normDomain).replace(/^\./, "").toLowerCase();
      if (host !== normDomain) continue;
      const p = c.path && c.path.startsWith("/") ? c.path : "/";
      await partSession.cookies.remove(`https://${host}${p}`, c.name);
      removedCount += 1;
    }
    return { ok: true, removedCount };
  }

  private detachView(entry: TabEntry, hostWindow: ManagedHostWindow): void {
    if (entry.attached) {
      hostWindow.contentView.removeChildView(entry.view);
      entry.attached = false;
    }
    entry.view.setVisible?.(false);
    entry.visible = false;
  }
}
