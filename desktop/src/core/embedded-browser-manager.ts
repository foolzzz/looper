import crypto from "node:crypto";

export interface EmbeddedBrowserBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface EmbeddedBrowserRemotePreviewMeta {
  forwardId: string;
  hostId: string;
  remoteHostLabel?: string;
  remotePort: number;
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
  remotePreview?: EmbeddedBrowserRemotePreviewMeta;
}

export type EmbeddedBrowserTabEvent =
  | { type: "tab-opened"; tab: EmbeddedBrowserTabSummary }
  | {
      type: "tab-closed";
      tabId: string;
      worktreeKey: string;
      remotePreview?: EmbeddedBrowserRemotePreviewMeta;
    }
  | { type: "navigated"; tabId: string; url: string; title: string }
  | { type: "human-control-changed"; tabId: string; active: boolean }
  | { type: "crashed"; tabId: string; reason: string }
  | { type: "cookies-updated"; profileId: string; domains: string[] };

export interface EmbeddedBrowserOpenRequest {
  worktreeKey: string;
  sessionKey?: string;
  profileId?: string;
  url: string;
  remotePreview?: EmbeddedBrowserRemotePreviewMeta;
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

export type ElementPickerMode = "element" | "region";

export interface PickedPageElement {
  selectionMode: ElementPickerMode;
  cssSelector: string;
  axRole: string;
  axName: string;
  elementTextExcerpt: string;
  viewportRect: EmbeddedBrowserBounds;
  pageUrl: string;
  pageTitle: string;
  cropDataUrl?: string;
}

interface RawPickerResult {
  selectionMode: ElementPickerMode;
  cssSelector: string;
  axRole: string;
  axName: string;
  elementTextExcerpt: string;
  viewportRect: EmbeddedBrowserBounds;
  viewportWidth: number;
  viewportHeight: number;
  pageUrl: string;
  pageTitle: string;
  passwordRects?: EmbeddedBrowserBounds[];
}

export interface ManagedNativeImage {
  toDataURL(): string;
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
  executeJavaScript?<T = unknown>(code: string, userGesture?: boolean): Promise<T>;
  capturePage?(rect?: EmbeddedBrowserBounds): Promise<ManagedNativeImage>;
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
  onRemotePreviewTeardown?: (
    meta: EmbeddedBrowserRemotePreviewMeta,
    tabId: string,
  ) => void | Promise<void>;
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

export function validateLoopbackPreviewUrl(
  rawUrl: string,
): { ok: true; url: string; hostname: string; port: number } | { ok: false; error: string } {
  const trimmed = typeof rawUrl === "string" ? rawUrl.trim() : "";
  if (!trimmed) {
    return { ok: false, error: "Preview URL must not be empty" };
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: "Invalid preview URL format" };
  }
  if (parsed.protocol.toLowerCase() !== "http:") {
    return {
      ok: false,
      error: `Remote port-forward preview requires http:// loopback URL (got ${parsed.protocol})`,
    };
  }
  const hostname = parsed.hostname.toLowerCase();
  if (hostname !== "127.0.0.1" && hostname !== "localhost") {
    return {
      ok: false,
      error: `Remote port-forward preview must bind loopback 127.0.0.1 or localhost (got ${hostname})`,
    };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, error: "Preview URL must not embed credentials" };
  }
  const port = parsed.port ? Number(parsed.port) : 80;
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return { ok: false, error: "Invalid preview port" };
  }
  return { ok: true, url: parsed.toString(), hostname, port };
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

export function expandCropRect(
  rect: EmbeddedBrowserBounds,
  viewportWidth: number,
  viewportHeight: number,
  padding = 24,
): EmbeddedBrowserBounds {
  const pad = Math.max(0, Math.round(padding));
  const rawX = Math.max(0, Math.round(rect.x));
  const rawY = Math.max(0, Math.round(rect.y));
  const rawW = Math.max(1, Math.round(rect.width));
  const rawH = Math.max(1, Math.round(rect.height));

  const x = Math.max(0, rawX - pad);
  const y = Math.max(0, rawY - pad);
  const right = rawX + rawW + pad;
  const bottom = rawY + rawH + pad;

  const maxW = Number.isFinite(viewportWidth) && viewportWidth > 0 ? Math.round(viewportWidth) : right;
  const maxH = Number.isFinite(viewportHeight) && viewportHeight > 0 ? Math.round(viewportHeight) : bottom;

  const clampedRight = Math.min(maxW, right);
  const clampedBottom = Math.min(maxH, bottom);
  return {
    x,
    y,
    width: Math.max(1, clampedRight - x),
    height: Math.max(1, clampedBottom - y),
  };
}

function buildElementPickerScript(mode: ElementPickerMode): string {
  const safeMode = mode === "region" ? "region" : "element";
  return `(() => new Promise((resolve) => {
    const HOST_ID = "__looper_element_picker_host__";
    if (typeof window.__looperCancelElementPicker === "function") {
      try { window.__looperCancelElementPicker(); } catch {}
    }
    const existing = document.getElementById(HOST_ID);
    if (existing) existing.remove();

    const host = document.createElement("div");
    host.id = HOST_ID;
    host.style.cssText = "position:fixed;inset:0;z-index:2147483647;pointer-events:auto;cursor:crosshair;";
    const shadow = host.attachShadow({ mode: "closed" });

    const style = document.createElement("style");
    style.textContent =
      ".box{position:fixed;border:2px solid #2563eb;background:rgba(37,99,235,0.14);pointer-events:none;box-sizing:border-box;border-radius:3px;}" +
      ".tip{position:fixed;padding:2px 6px;font:11px/1.35 ui-monospace,SFMono-Regular,Menlo,monospace;color:#fff;background:#0f172a;border-radius:4px;pointer-events:none;max-width:340px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;box-shadow:0 2px 8px rgba(0,0,0,0.35);}";
    const box = document.createElement("div");
    box.className = "box";
    box.style.display = "none";
    const tip = document.createElement("div");
    tip.className = "tip";
    tip.style.display = "none";
    shadow.appendChild(style);
    shadow.appendChild(box);
    shadow.appendChild(tip);
    document.documentElement.appendChild(host);

    const cssEscape = (v) => (typeof CSS !== "undefined" && CSS.escape ? CSS.escape(v) : String(v).replace(/[^a-zA-Z0-9_-]/g, "\\\\$&"));

    const buildSelector = (el) => {
      if (!el || el.nodeType !== 1) return "";
      if (el.id) return "#" + cssEscape(el.id);
      const testId = el.getAttribute && (el.getAttribute("data-testid") || el.getAttribute("data-test-id"));
      if (testId) return '[data-testid="' + String(testId).replace(/"/g, '\\\\"') + '"]';
      const parts = [];
      let cur = el;
      let depth = 0;
      while (cur && cur.nodeType === 1 && depth < 4) {
        let seg = cur.tagName.toLowerCase();
        if (cur.id) {
          parts.unshift("#" + cssEscape(cur.id));
          break;
        }
        const parent = cur.parentElement;
        if (parent) {
          const sameTag = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
          if (sameTag.length > 1) {
            seg += ":nth-of-type(" + (sameTag.indexOf(cur) + 1) + ")";
          }
        }
        parts.unshift(seg);
        cur = parent;
        depth += 1;
      }
      return parts.join(" > ");
    };

    const inferRole = (el) => {
      if (!el || el.nodeType !== 1) return "";
      const explicit = el.getAttribute && el.getAttribute("role");
      if (explicit) return explicit.trim();
      const tag = el.tagName.toLowerCase();
      if (tag === "button") return "button";
      if (tag === "a" && el.hasAttribute("href")) return "link";
      if (tag === "input") {
        const t = (el.getAttribute("type") || "text").toLowerCase();
        if (t === "checkbox") return "checkbox";
        if (t === "radio") return "radio";
        if (t === "submit" || t === "button") return "button";
        return "textbox";
      }
      if (tag === "textarea") return "textbox";
      if (tag === "select") return "combobox";
      if (tag === "img") return "img";
      if (/^h[1-6]$/.test(tag)) return "heading";
      return tag;
    };

    const inferName = (el) => {
      if (!el || el.nodeType !== 1) return "";
      const aria = el.getAttribute && el.getAttribute("aria-label");
      if (aria && aria.trim()) return aria.trim().slice(0, 200);
      const alt = el.getAttribute && el.getAttribute("alt");
      if (alt && alt.trim()) return alt.trim().slice(0, 200);
      const title = el.getAttribute && el.getAttribute("title");
      if (title && title.trim()) return title.trim().slice(0, 200);
      const text = (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
      return text.slice(0, 120);
    };

    const collectPasswordRects = (rect) => {
      const pad = 24;
      const rx1 = Math.max(0, rect.x - pad);
      const ry1 = Math.max(0, rect.y - pad);
      const rx2 = rect.x + rect.width + pad;
      const ry2 = rect.y + rect.height + pad;
      const out = [];
      const inputs = document.querySelectorAll('input[type="password"]');
      for (const inp of inputs) {
        const b = inp.getBoundingClientRect();
        if (b.width <= 0 || b.height <= 0) continue;
        if (b.right >= rx1 && b.left <= rx2 && b.bottom >= ry1 && b.top <= ry2) {
          out.push({ x: Math.round(b.left), y: Math.round(b.top), width: Math.round(b.width), height: Math.round(b.height) });
        }
      }
      return out;
    };

    const elementAt = (x, y) => {
      host.style.pointerEvents = "none";
      const list = document.elementsFromPoint ? document.elementsFromPoint(x, y) : [];
      host.style.pointerEvents = "auto";
      for (const item of list) {
        if (item !== host && !host.contains(item)) return item;
      }
      return document.body;
    };

    let settled = false;
    let dragging = false;
    let startX = 0;
    let startY = 0;

    const cleanup = () => {
      window.removeEventListener("keydown", onKeyDown, true);
      host.removeEventListener("mousemove", onMouseMove, true);
      host.removeEventListener("mousedown", onMouseDown, true);
      host.removeEventListener("mouseup", onMouseUp, true);
      host.removeEventListener("click", onClick, true);
      if (host.parentNode) host.parentNode.removeChild(host);
      try { delete window.__looperCancelElementPicker; } catch {}
    };

    const finish = (val) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(val);
    };

    window.__looperCancelElementPicker = () => finish(null);

    const onKeyDown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        finish(null);
      }
    };

    const renderBox = (x, y, w, h, label) => {
      box.style.display = "block";
      box.style.left = x + "px";
      box.style.top = y + "px";
      box.style.width = Math.max(1, w) + "px";
      box.style.height = Math.max(1, h) + "px";
      if (label) {
        tip.style.display = "block";
        tip.textContent = label;
        tip.style.left = Math.min(window.innerWidth - 220, Math.max(4, x)) + "px";
        tip.style.top = Math.max(4, y > 26 ? y - 24 : y + h + 4) + "px";
      } else {
        tip.style.display = "none";
      }
    };

    const onMouseMove = (e) => {
      if ("${safeMode}" === "element") {
        const el = elementAt(e.clientX, e.clientY);
        if (!el) return;
        const r = el.getBoundingClientRect();
        renderBox(r.left, r.top, r.width, r.height, buildSelector(el));
      } else if (dragging) {
        const x = Math.min(startX, e.clientX);
        const y = Math.min(startY, e.clientY);
        const w = Math.abs(e.clientX - startX);
        const h = Math.abs(e.clientY - startY);
        renderBox(x, y, w, h, Math.round(w) + "×" + Math.round(h));
      }
    };

    const onMouseDown = (e) => {
      if ("${safeMode}" !== "region") return;
      e.preventDefault();
      e.stopPropagation();
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      renderBox(startX, startY, 1, 1, "1×1");
    };

    const onMouseUp = (e) => {
      if ("${safeMode}" !== "region" || !dragging) return;
      e.preventDefault();
      e.stopPropagation();
      dragging = false;
      const x = Math.round(Math.min(startX, e.clientX));
      const y = Math.round(Math.min(startY, e.clientY));
      const width = Math.max(4, Math.round(Math.abs(e.clientX - startX)));
      const height = Math.max(4, Math.round(Math.abs(e.clientY - startY)));
      const centerEl = elementAt(x + width / 2, y + height / 2);
      const viewportRect = { x, y, width, height };
      const excerpt = ((centerEl && (centerEl.innerText || centerEl.textContent)) || "").replace(/\\s+/g, " ").trim().slice(0, 300);
      finish({
        selectionMode: "region",
        cssSelector: buildSelector(centerEl),
        axRole: inferRole(centerEl),
        axName: inferName(centerEl),
        elementTextExcerpt: excerpt,
        viewportRect,
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        pageUrl: location.href,
        pageTitle: document.title || "",
        passwordRects: collectPasswordRects(viewportRect),
      });
    };

    const onClick = (e) => {
      if ("${safeMode}" !== "element") return;
      e.preventDefault();
      e.stopPropagation();
      const el = elementAt(e.clientX, e.clientY);
      if (!el) {
        finish(null);
        return;
      }
      const r = el.getBoundingClientRect();
      const viewportRect = {
        x: Math.max(0, Math.round(r.left)),
        y: Math.max(0, Math.round(r.top)),
        width: Math.max(1, Math.round(r.width)),
        height: Math.max(1, Math.round(r.height)),
      };
      const excerpt = (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 300);
      finish({
        selectionMode: "element",
        cssSelector: buildSelector(el),
        axRole: inferRole(el),
        axName: inferName(el),
        elementTextExcerpt: excerpt,
        viewportRect,
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        pageUrl: location.href,
        pageTitle: document.title || "",
        passwordRects: collectPasswordRects(viewportRect),
      });
    };

    window.addEventListener("keydown", onKeyDown, true);
    host.addEventListener("mousemove", onMouseMove, true);
    host.addEventListener("mousedown", onMouseDown, true);
    host.addEventListener("mouseup", onMouseUp, true);
    host.addEventListener("click", onClick, true);
  }))();`;
}

function buildPasswordMaskScript(rects: readonly EmbeddedBrowserBounds[]): string {
  const serialized = JSON.stringify(
    rects.map((r) => ({
      x: Math.max(0, Math.round(r.x)),
      y: Math.max(0, Math.round(r.y)),
      width: Math.max(1, Math.round(r.width)),
      height: Math.max(1, Math.round(r.height)),
    })),
  );
  return `(() => {
    const ID = "__looper_pwd_mask_host__";
    const old = document.getElementById(ID);
    if (old) old.remove();
    const host = document.createElement("div");
    host.id = ID;
    host.style.cssText = "position:fixed;inset:0;z-index:2147483647;pointer-events:none;";
    const shadow = host.attachShadow({ mode: "closed" });
    for (const r of ${serialized}) {
      const m = document.createElement("div");
      m.style.cssText = "position:fixed;background:#000;left:" + r.x + "px;top:" + r.y + "px;width:" + r.width + "px;height:" + r.height + "px;";
      shadow.appendChild(m);
    }
    document.documentElement.appendChild(host);
    return true;
  })();`;
}

const REMOVE_PASSWORD_MASK_SCRIPT = `(() => {
  const old = document.getElementById("__looper_pwd_mask_host__");
  if (old) old.remove();
  return true;
})();`;

const CANCEL_PICKER_SCRIPT = `(() => {
  if (typeof window.__looperCancelElementPicker === "function") {
    window.__looperCancelElementPicker();
  }
  const old = document.getElementById("__looper_element_picker_host__");
  if (old) old.remove();
  return true;
})();`;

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
      out.push({
        ...entry.summary,
        ...(entry.summary.remotePreview ? { remotePreview: { ...entry.summary.remotePreview } } : {}),
      });
    }
    return out;
  }

  findTabByForwardId(forwardId: string): EmbeddedBrowserTabSummary | null {
    const cleanId = typeof forwardId === "string" ? forwardId.trim() : "";
    if (!cleanId) return null;
    for (const entry of this.tabs.values()) {
      if (entry.summary.remotePreview?.forwardId === cleanId) {
        return {
          ...entry.summary,
          remotePreview: { ...entry.summary.remotePreview },
        };
      }
    }
    return null;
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

    let remotePreview: EmbeddedBrowserRemotePreviewMeta | undefined;
    let resolvedUrl: string;
    if (req.remotePreview) {
      const forwardId =
        typeof req.remotePreview.forwardId === "string" ? req.remotePreview.forwardId.trim() : "";
      const hostId =
        typeof req.remotePreview.hostId === "string" ? req.remotePreview.hostId.trim() : "";
      const remotePort = req.remotePreview.remotePort;
      if (
        !forwardId ||
        !hostId ||
        !Number.isInteger(remotePort) ||
        remotePort < 1024 ||
        remotePort > 65535
      ) {
        return { ok: false, error: "Invalid remotePreview metadata" };
      }
      const loopbackCheck = validateLoopbackPreviewUrl(req.url);
      if (!loopbackCheck.ok) {
        return { ok: false, error: loopbackCheck.error };
      }
      resolvedUrl = loopbackCheck.url;
      remotePreview = {
        forwardId,
        hostId,
        remotePort,
        ...(typeof req.remotePreview.remoteHostLabel === "string" &&
        req.remotePreview.remoteHostLabel.trim()
          ? { remoteHostLabel: req.remotePreview.remoteHostLabel.trim() }
          : {}),
      };
    } else {
      const urlCheck = validateNavigationUrl(req.url, this.deps.allowedHosts);
      if (!urlCheck.ok) {
        return { ok: false, error: urlCheck.error };
      }
      resolvedUrl = urlCheck.url;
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
      url: resolvedUrl,
      title: "",
      state: "open",
      humanControl: false,
      crashed: false,
      ...(remotePreview ? { remotePreview } : {}),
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

    try {
      await view.webContents.loadURL(resolvedUrl);
    } catch (err) {
      this.tabs.delete(tabId);
      const hostWindow = this.deps.getHostWindow();
      if (hostWindow && !hostWindow.isDestroyed()) {
        this.detachView(entry, hostWindow);
      }
      if (!view.webContents.isDestroyed()) {
        view.webContents.close();
      }
      entry.summary.state = "closed";
      return {
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      };
    }
    const emittedSummary: EmbeddedBrowserTabSummary = {
      ...entry.summary,
      ...(entry.summary.remotePreview
        ? { remotePreview: { ...entry.summary.remotePreview } }
        : {}),
    };
    this.emit({ type: "tab-opened", tab: emittedSummary });
    return { ok: true, tab: emittedSummary };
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

  async startElementPicker(
    tabId: string,
    mode: ElementPickerMode = "element",
  ): Promise<{ ok: boolean; picked?: PickedPageElement; error?: string }> {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false, error: `Unknown tab: ${tabId}` };
    }
    const wc = entry.view.webContents;
    if (wc.isDestroyed()) {
      return { ok: false, error: `Tab ${tabId} has been destroyed` };
    }
    if (typeof wc.executeJavaScript !== "function") {
      return { ok: false, error: "Element picker is unavailable for this view" };
    }

    const safeMode: ElementPickerMode = mode === "region" ? "region" : "element";
    let raw: RawPickerResult | null;
    try {
      raw = await wc.executeJavaScript<RawPickerResult | null>(
        buildElementPickerScript(safeMode),
        true,
      );
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : String(err) };
    }

    if (!raw || !raw.viewportRect) {
      return { ok: false, error: "cancelled" };
    }

    const normalizedRect: EmbeddedBrowserBounds = {
      x: Math.max(0, Math.round(raw.viewportRect.x)),
      y: Math.max(0, Math.round(raw.viewportRect.y)),
      width: Math.max(1, Math.round(raw.viewportRect.width)),
      height: Math.max(1, Math.round(raw.viewportRect.height)),
    };

    let cropDataUrl: string | undefined;
    if (typeof wc.capturePage === "function" && !wc.isDestroyed()) {
      const expanded = expandCropRect(
        normalizedRect,
        raw.viewportWidth,
        raw.viewportHeight,
        24,
      );
      const pwdRects = Array.isArray(raw.passwordRects) ? raw.passwordRects : [];
      if (pwdRects.length > 0) {
        try {
          await wc.executeJavaScript(buildPasswordMaskScript(pwdRects), false);
        } catch {
          // Best-effort mask before capture.
        }
      }
      try {
        const img = await wc.capturePage(expanded);
        const dataUrl = img?.toDataURL();
        if (typeof dataUrl === "string" && dataUrl.startsWith("data:image/")) {
          cropDataUrl = dataUrl;
        }
      } finally {
        if (pwdRects.length > 0 && !wc.isDestroyed()) {
          try {
            await wc.executeJavaScript(REMOVE_PASSWORD_MASK_SCRIPT, false);
          } catch {
            // Ignore cleanup failure.
          }
        }
      }
    }

    const picked: PickedPageElement = {
      selectionMode: raw.selectionMode === "region" ? "region" : "element",
      cssSelector: typeof raw.cssSelector === "string" ? raw.cssSelector.slice(0, 1024) : "",
      axRole: typeof raw.axRole === "string" ? raw.axRole.slice(0, 128) : "",
      axName: typeof raw.axName === "string" ? raw.axName.slice(0, 512) : "",
      elementTextExcerpt:
        typeof raw.elementTextExcerpt === "string" ? raw.elementTextExcerpt.slice(0, 300) : "",
      viewportRect: normalizedRect,
      pageUrl: typeof raw.pageUrl === "string" && raw.pageUrl ? raw.pageUrl : entry.summary.url,
      pageTitle:
        typeof raw.pageTitle === "string" ? raw.pageTitle : entry.summary.title,
      ...(cropDataUrl ? { cropDataUrl } : {}),
    };
    return { ok: true, picked };
  }

  async cancelElementPicker(tabId: string): Promise<{ ok: boolean }> {
    const entry = this.tabs.get(tabId);
    if (!entry) {
      return { ok: false };
    }
    const wc = entry.view.webContents;
    if (!wc.isDestroyed() && typeof wc.executeJavaScript === "function") {
      try {
        await wc.executeJavaScript(CANCEL_PICKER_SCRIPT, false);
      } catch {
        // Ignore if page navigated away.
      }
    }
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

  closeTab(
    tabId: string,
    options?: { skipRemotePreviewTeardown?: boolean },
  ): { ok: boolean; error?: string } {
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
    const closedRemotePreview = entry.summary.remotePreview
      ? { ...entry.summary.remotePreview }
      : undefined;
    if (
      closedRemotePreview &&
      this.deps.onRemotePreviewTeardown &&
      !options?.skipRemotePreviewTeardown
    ) {
      try {
        const res = this.deps.onRemotePreviewTeardown(closedRemotePreview, tabId);
        if (res && typeof (res as Promise<void>).catch === "function") {
          void (res as Promise<void>).catch(() => {});
        }
      } catch {
        // Isolate teardown errors so tab closure always completes.
      }
    }
    this.emit({
      type: "tab-closed",
      tabId,
      worktreeKey: entry.summary.worktreeKey,
      ...(closedRemotePreview ? { remotePreview: closedRemotePreview } : {}),
    });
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
