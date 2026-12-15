import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_RELEASES_PAGE_URL,
  checkForUpdates,
  compareVersions,
  isTrustedReleaseUrl,
} from "./update-checker";

const servers: http.Server[] = [];

async function startMockServer(handler: http.RequestListener): Promise<string> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen port");
  }
  return `http://127.0.0.1:${addr.port}/releases/latest`;
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("compareVersions", () => {
  it("handles v prefixes, differing segment lengths, and numeric ordering", () => {
    expect(compareVersions("0.2.0", "v0.2.0")).toBe(0);
    expect(compareVersions("0.2", "0.2.0")).toBe(0);
    expect(compareVersions("0.2.0", "0.2.1")).toBe(-1);
    expect(compareVersions("0.2.10", "0.2.2")).toBe(1);
    expect(compareVersions("v1.0.0", "0.99.99")).toBe(1);
    expect(compareVersions("2.15.82+build.4", "2.15.82")).toBe(0);
  });

  it("orders prereleases below matching stable releases", () => {
    expect(compareVersions("0.2.0-beta.1", "0.2.0")).toBe(-1);
    expect(compareVersions("0.2.0", "0.2.0-beta.1")).toBe(1);
    expect(compareVersions("0.2.0-alpha.1", "0.2.0-beta.1")).toBe(-1);
    expect(compareVersions("0.2.0-rc.2", "0.2.0-rc.10")).toBe(-1);
  });
});

describe("isTrustedReleaseUrl", () => {
  it("accepts only https://github.com/foolzzz/looper/... URLs", () => {
    expect(isTrustedReleaseUrl("https://github.com/foolzzz/looper/releases/tag/v0.3.0")).toBe(true);
    expect(isTrustedReleaseUrl("https://github.com/foolzzz/looper/releases")).toBe(true);
    expect(isTrustedReleaseUrl("http://github.com/foolzzz/looper/releases")).toBe(false);
    expect(isTrustedReleaseUrl("https://github.com/other/looper/releases")).toBe(false);
    expect(isTrustedReleaseUrl("https://evil.example/foolzzz/looper/releases")).toBe(false);
    expect(isTrustedReleaseUrl("javascript:alert(1)")).toBe(false);
    expect(isTrustedReleaseUrl("https://user:pass@github.com/foolzzz/looper/releases")).toBe(false);
  });
});

describe("checkForUpdates", () => {
  it("detects when a newer release is available and preserves trusted releaseUrl", async () => {
    const apiUrl = await startMockServer((_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          tag_name: "v0.3.0",
          html_url: "https://github.com/foolzzz/looper/releases/tag/v0.3.0",
          body: "## Highlights\n- Signed macOS DMG\n- Brand icons",
        }),
      );
    });

    const result = await checkForUpdates("0.2.0", { apiUrl, timeoutMs: 2_000 });
    expect(result).toEqual({
      updateAvailable: true,
      currentVersion: "0.2.0",
      latestVersion: "0.3.0",
      releaseUrl: "https://github.com/foolzzz/looper/releases/tag/v0.3.0",
      notes: "## Highlights\n- Signed macOS DMG\n- Brand icons",
    });
  });

  it("reports up-to-date and falls back to default releases page if html_url is untrusted", async () => {
    const apiUrl = await startMockServer((_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          tag_name: "v0.2.0",
          html_url: "https://untrusted.example/phish",
          body: "",
        }),
      );
    });

    const result = await checkForUpdates("0.2.0", { apiUrl, timeoutMs: 2_000 });
    expect(result).toEqual({
      updateAvailable: false,
      currentVersion: "0.2.0",
      latestVersion: "0.2.0",
      releaseUrl: DEFAULT_RELEASES_PAGE_URL,
      notes: "",
    });
  });

  it("enforces bounded timeout when server hangs", async () => {
    const apiUrl = await startMockServer((_req, _res) => {
      // Intentionally hang without responding.
    });

    await expect(checkForUpdates("0.2.0", { apiUrl, timeoutMs: 80 })).rejects.toThrow(
      /timed out after 80ms/,
    );
  });

  it("surfaces HTTP error statuses cleanly", async () => {
    const apiUrl = await startMockServer((_req, res) => {
      res.writeHead(403, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ message: "API rate limit exceeded" }));
    });

    await expect(checkForUpdates("0.2.0", { apiUrl, timeoutMs: 2_000 })).rejects.toThrow(
      /HTTP 403/,
    );
  });
});
