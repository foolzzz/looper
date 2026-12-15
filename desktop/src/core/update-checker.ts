export const DEFAULT_RELEASES_API_URL = "https://api.github.com/repos/foolzzz/looper/releases/latest";
export const DEFAULT_RELEASES_PAGE_URL = "https://github.com/foolzzz/looper/releases";
export const DEFAULT_UPDATE_TIMEOUT_MS = 8_000;

export interface UpdateCheckResult {
  updateAvailable: boolean;
  currentVersion: string;
  latestVersion: string;
  releaseUrl: string;
  notes: string;
}

export interface CheckForUpdatesOptions {
  apiUrl?: string;
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
}

interface ParsedSemver {
  core: number[];
  prerelease: Array<number | string>;
}

/**
 * Normalize a version string by trimming whitespace and stripping a leading "v".
 */
export function normalizeVersion(raw: string): string {
  return raw.trim().replace(/^v/i, "");
}

function parseSemver(raw: string): ParsedSemver | null {
  const normalized = normalizeVersion(raw).split("+")[0]?.trim() ?? "";
  if (!normalized) return null;

  const dashIdx = normalized.indexOf("-");
  const coreStr = dashIdx >= 0 ? normalized.slice(0, dashIdx) : normalized;
  const preStr = dashIdx >= 0 ? normalized.slice(dashIdx + 1) : "";

  const coreParts = coreStr.split(".");
  if (coreParts.length === 0) return null;

  const core: number[] = [];
  for (const part of coreParts) {
    if (!/^\d+$/.test(part)) return null;
    core.push(Number.parseInt(part, 10));
  }

  const prerelease: Array<number | string> = preStr
    ? preStr
        .split(".")
        .filter((s) => s.length > 0)
        .map((id) => (/^\d+$/.test(id) ? Number.parseInt(id, 10) : id))
    : [];

  return { core, prerelease };
}

/**
 * Safe SemVer comparison returning -1 if a < b, 0 if a == b, and 1 if a > b.
 * Never throws on malformed inputs; falls back to normalized lexicographical comparison.
 */
export function compareVersions(a: string, b: string): -1 | 0 | 1 {
  const pa = parseSemver(a);
  const pb = parseSemver(b);

  if (!pa || !pb) {
    const na = normalizeVersion(a);
    const nb = normalizeVersion(b);
    if (na === nb) return 0;
    return na < nb ? -1 : 1;
  }

  const maxCore = Math.max(pa.core.length, pb.core.length);
  for (let i = 0; i < maxCore; i += 1) {
    const va = pa.core[i] ?? 0;
    const vb = pb.core[i] ?? 0;
    if (va !== vb) {
      return va < vb ? -1 : 1;
    }
  }

  const aHasPre = pa.prerelease.length > 0;
  const bHasPre = pb.prerelease.length > 0;
  if (!aHasPre && !bHasPre) return 0;
  if (aHasPre && !bHasPre) return -1;
  if (!aHasPre && bHasPre) return 1;

  const maxPre = Math.max(pa.prerelease.length, pb.prerelease.length);
  for (let i = 0; i < maxPre; i += 1) {
    const ia = pa.prerelease[i];
    const ib = pb.prerelease[i];
    if (ia === undefined) return -1;
    if (ib === undefined) return 1;
    if (ia === ib) continue;

    if (typeof ia === "number" && typeof ib === "number") {
      return ia < ib ? -1 : 1;
    }
    if (typeof ia === "number") return -1;
    if (typeof ib === "number") return 1;
    return ia < ib ? -1 : 1;
  }

  return 0;
}

/**
 * Strictly validate that a release URL points to https://github.com/foolzzz/looper/...
 * before opening it with shell.openExternal.
 */
export function isTrustedReleaseUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "https:") return false;
    if (parsed.hostname.toLowerCase() !== "github.com") return false;
    if (parsed.port !== "") return false;
    if (parsed.username !== "" || parsed.password !== "") return false;
    return parsed.pathname.startsWith("/foolzzz/looper/");
  } catch {
    return false;
  }
}

interface GitHubReleasePayload {
  tag_name?: unknown;
  html_url?: unknown;
  body?: unknown;
}

/**
 * Check GitHub Releases for a newer version of Looper with a bounded timeout.
 */
export async function checkForUpdates(
  currentVersion: string,
  options: CheckForUpdatesOptions = {},
): Promise<UpdateCheckResult> {
  const apiUrl = options.apiUrl ?? DEFAULT_RELEASES_API_URL;
  const timeoutMs = options.timeoutMs ?? DEFAULT_UPDATE_TIMEOUT_MS;
  const fetchImpl = options.fetchImpl ?? globalThis.fetch;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  let response: Response;
  try {
    response = await fetchImpl(apiUrl, {
      method: "GET",
      headers: {
        Accept: "application/vnd.github+json",
        "User-Agent": `Looper-Desktop/${normalizeVersion(currentVersion) || "0.0.0"}`,
      },
      signal: controller.signal,
    });
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      throw new Error(`Update check timed out after ${timeoutMs}ms`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }

  if (!response.ok) {
    throw new Error(`GitHub Releases API returned HTTP ${response.status}`);
  }

  const payload = (await response.json()) as GitHubReleasePayload;
  const rawTag = typeof payload.tag_name === "string" ? payload.tag_name.trim() : "";
  if (!rawTag) {
    throw new Error("GitHub Releases API response missing tag_name");
  }

  const normalizedCurrent = normalizeVersion(currentVersion);
  const latestVersion = normalizeVersion(rawTag);
  const rawHtmlUrl = typeof payload.html_url === "string" ? payload.html_url.trim() : "";
  const releaseUrl = isTrustedReleaseUrl(rawHtmlUrl) ? rawHtmlUrl : DEFAULT_RELEASES_PAGE_URL;
  const notes = typeof payload.body === "string" ? payload.body.trim() : "";

  return {
    updateAvailable: compareVersions(normalizedCurrent, latestVersion) < 0,
    currentVersion: normalizedCurrent,
    latestVersion,
    releaseUrl,
    notes,
  };
}
