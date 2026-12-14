import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { DEFAULT_LOCAL_URL, directHttpRequest } from "./local-auth";
import { normalizeCertFingerprint } from "./tls-pinning";

export type ServerAuthMode = "local_operator" | "device_token" | "cookie";

export interface LooperServerEntry {
  id: string;
  kind: "local" | "remote";
  name: string;
  url: string;
  altUrl?: string | null;
  certSha256?: string | null;
  authMode: ServerAuthMode;
  deviceId?: string | null;
  encryptedTokenB64?: string | null;
  addedAt: string;
}

export interface PersistedServersFile {
  version: 1;
  activeServerId: string;
  servers: LooperServerEntry[];
}

export interface ParsedPairingUri {
  url: string;
  code: string;
  altUrl: string | null;
  certSha256: string | null;
  name: string | null;
}

export interface SecretCodec {
  encrypt(plaintext: string): string;
  decrypt(encoded: string): string;
}

export const LOCAL_SERVER_ID = "local";

export function defaultLocalServer(url: string = DEFAULT_LOCAL_URL): LooperServerEntry {
  return {
    id: LOCAL_SERVER_ID,
    kind: "local",
    name: "Local Looper",
    url,
    altUrl: null,
    certSha256: null,
    authMode: "local_operator",
    addedAt: new Date(0).toISOString(),
  };
}

function validateHttpOrigin(rawUrl: string): string {
  const parsed = new URL(rawUrl.trim());
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Server URL must use http or https (got ${parsed.protocol})`);
  }
  return parsed.origin;
}

/**
 * Parse a `looper://pair?url=...&code=...&alt=...&fp=sha256:...&name=...` URI
 * (also accepts `https://.../pair?...` universal pairing links).
 */
export function parsePairingUri(uri: string): ParsedPairingUri {
  const trimmed = uri.trim();
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error("Invalid Looper pairing URI");
  }

  const isCustomScheme = parsed.protocol === "looper:" && (parsed.hostname === "pair" || parsed.pathname === "/pair");
  const isHttpsLink = parsed.protocol === "https:" && parsed.pathname.endsWith("/pair");
  if (!isCustomScheme && !isHttpsLink) {
    throw new Error(`Unsupported pairing URI: ${trimmed}`);
  }

  const rawUrl = parsed.searchParams.get("url")?.trim() ?? "";
  const code = parsed.searchParams.get("code")?.trim() ?? "";
  if (!rawUrl || !code) {
    throw new Error("Pairing URI must include both 'url' and 'code' parameters");
  }

  const url = validateHttpOrigin(rawUrl);
  const rawAlt = parsed.searchParams.get("alt")?.trim() ?? "";
  const altUrl = rawAlt ? validateHttpOrigin(rawAlt) : null;
  const rawFp = parsed.searchParams.get("fp")?.trim() ?? "";
  const certSha256 = rawFp ? normalizeCertFingerprint(rawFp) : null;
  const name = parsed.searchParams.get("name")?.trim() || null;

  return { url, code, altUrl, certSha256, name };
}

/**
 * Direct-First endpoint probe: try primary `url` within `timeoutMs` (default 800ms);
 * if unreachable and `altUrl` is present, probe `altUrl` and return whichever answered.
 */
export async function selectReachableEndpoint(params: {
  primaryUrl: string;
  altUrl?: string | null;
  pinnedSha256?: string | null;
  timeoutMs?: number;
}): Promise<{ url: string; via: "direct" | "relay" }> {
  const { primaryUrl, altUrl, pinnedSha256, timeoutMs = 800 } = params;
  const primaryOrigin = validateHttpOrigin(primaryUrl);

  const probe = async (origin: string, pin?: string | null): Promise<boolean> => {
    try {
      const res = await directHttpRequest({
        url: `${origin}/login`,
        method: "GET",
        timeoutMs,
        pinnedSha256: pin,
      });
      return res.statusCode > 0 && res.statusCode < 500;
    } catch {
      return false;
    }
  };

  if (await probe(primaryOrigin, pinnedSha256)) {
    return { url: primaryOrigin, via: "direct" };
  }
  if (altUrl) {
    const altOrigin = validateHttpOrigin(altUrl);
    if (await probe(altOrigin, null)) {
      return { url: altOrigin, via: "relay" };
    }
  }
  return { url: primaryOrigin, via: "direct" };
}

export function currentDesktopPlatform(): "macos" | "windows" | "linux" {
  if (process.platform === "darwin") return "macos";
  if (process.platform === "win32") return "windows";
  return "linux";
}

export async function exchangePairingCode(params: {
  endpointUrl: string;
  code: string;
  deviceName: string;
  appVersion: string;
  pinnedSha256?: string | null;
  platform?: "macos" | "windows" | "linux" | "ios";
}): Promise<{
  deviceId: string;
  deviceToken: string;
  scope: string;
  serverName: string;
  serverVersion: string;
}> {
  const { endpointUrl, code, deviceName, appVersion, pinnedSha256 } = params;
  const origin = validateHttpOrigin(endpointUrl);
  const initialPlatform = params.platform ?? currentDesktopPlatform();

  const attempt = async (platform: string) =>
    directHttpRequest({
      url: `${origin}/api/mobile/pair/exchange`,
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        code,
        name: deviceName,
        platform,
        os_version: os.release(),
        app_version: appVersion,
        push_provider: "none",
      }),
      timeoutMs: 6000,
      pinnedSha256,
    });

  let res = await attempt(initialPlatform);
  // Backward compatibility: Looper servers older than v2.15.82 only allow ios/android in platform.
  // Because _normalize_platform validates before touching the pairing code row, retrying once is safe.
  if (res.statusCode === 400 && initialPlatform !== "ios") {
    res = await attempt("ios");
  }

  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Pairing exchange failed (HTTP ${res.statusCode}): ${res.body.slice(0, 200)}`);
  }

  const data = JSON.parse(res.body) as {
    device_id?: string;
    device_token?: string;
    scope?: string;
    server_name?: string;
    server_version?: string;
  };
  if (!data.device_id || !data.device_token) {
    throw new Error("Pairing exchange response missing device_id or device_token");
  }
  return {
    deviceId: data.device_id,
    deviceToken: data.device_token,
    scope: data.scope || "full",
    serverName: data.server_name || new URL(origin).host,
    serverVersion: data.server_version || "",
  };
}

export class ServerStore {
  private readonly filePath: string;
  private state: PersistedServersFile;

  constructor(filePath: string, initialLocalUrl: string = DEFAULT_LOCAL_URL) {
    this.filePath = filePath;
    this.state = this.load(initialLocalUrl);
  }

  private load(initialLocalUrl: string): PersistedServersFile {
    try {
      const raw = fs.readFileSync(this.filePath, "utf8");
      const parsed = JSON.parse(raw) as Partial<PersistedServersFile>;
      const list = Array.isArray(parsed.servers) ? parsed.servers.filter((s) => s && typeof s.id === "string") : [];
      const hasLocal = list.some((s) => s.id === LOCAL_SERVER_ID);
      const servers = hasLocal
        ? list.map((s) => (s.id === LOCAL_SERVER_ID ? { ...s, url: initialLocalUrl, kind: "local" as const } : s))
        : [defaultLocalServer(initialLocalUrl), ...list];
      const activeServerId =
        typeof parsed.activeServerId === "string" && servers.some((s) => s.id === parsed.activeServerId)
          ? parsed.activeServerId
          : LOCAL_SERVER_ID;
      return { version: 1, activeServerId, servers };
    } catch {
      return {
        version: 1,
        activeServerId: LOCAL_SERVER_ID,
        servers: [defaultLocalServer(initialLocalUrl)],
      };
    }
  }

  private save(): void {
    const dir = path.dirname(this.filePath);
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    const tmpPath = `${this.filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
    fs.writeFileSync(tmpPath, JSON.stringify(this.state, null, 2) + "\n", { mode: 0o600 });
    fs.renameSync(tmpPath, this.filePath);
  }

  list(): LooperServerEntry[] {
    return this.state.servers.map((s) => ({ ...s }));
  }

  getActive(): LooperServerEntry {
    return this.state.servers.find((s) => s.id === this.state.activeServerId) ?? this.state.servers[0];
  }

  getById(id: string): LooperServerEntry | undefined {
    return this.state.servers.find((s) => s.id === id);
  }

  setLocalUrl(url: string): LooperServerEntry {
    const normalized = validateHttpOrigin(url);
    const local = this.state.servers.find((s) => s.id === LOCAL_SERVER_ID);
    if (local) {
      local.url = normalized;
    } else {
      this.state.servers.unshift(defaultLocalServer(normalized));
    }
    this.save();
    return this.getById(LOCAL_SERVER_ID)!;
  }

  setActive(serverId: string): LooperServerEntry {
    const target = this.state.servers.find((s) => s.id === serverId);
    if (!target) {
      throw new Error(`Unknown server id: ${serverId}`);
    }
    this.state.activeServerId = target.id;
    this.save();
    return { ...target };
  }

  addRemoteServer(input: {
    name: string;
    url: string;
    altUrl?: string | null;
    certSha256?: string | null;
    authMode: "cookie" | "device_token";
    deviceId?: string | null;
    encryptedTokenB64?: string | null;
  }): LooperServerEntry {
    const url = validateHttpOrigin(input.url);
    const altUrl = input.altUrl ? validateHttpOrigin(input.altUrl) : null;
    const certSha256 = input.certSha256 ? normalizeCertFingerprint(input.certSha256) : null;
    const id = `srv-${crypto.randomBytes(6).toString("hex")}`;
    const entry: LooperServerEntry = {
      id,
      kind: "remote",
      name: input.name.trim() || new URL(url).host,
      url,
      altUrl,
      certSha256,
      authMode: input.authMode,
      deviceId: input.deviceId ?? null,
      encryptedTokenB64: input.encryptedTokenB64 ?? null,
      addedAt: new Date().toISOString(),
    };
    this.state.servers.push(entry);
    this.state.activeServerId = entry.id;
    this.save();
    return { ...entry };
  }

  removeRemoteServer(serverId: string): boolean {
    if (serverId === LOCAL_SERVER_ID) {
      throw new Error("Cannot remove the built-in local Looper server");
    }
    const before = this.state.servers.length;
    this.state.servers = this.state.servers.filter((s) => s.id !== serverId);
    if (this.state.servers.length === before) {
      return false;
    }
    if (this.state.activeServerId === serverId) {
      this.state.activeServerId = LOCAL_SERVER_ID;
    }
    this.save();
    return true;
  }
}
