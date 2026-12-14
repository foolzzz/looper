import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_LOCAL_URL,
  discoverLocalServerUrl,
  fetchServerSummary,
  readOperatorToken,
  requestLocalSignInUrl,
  sendQuickAskMessage,
} from "./local-auth";

const tempDirs: string[] = [];
const servers: http.Server[] = [];

function makeTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-desktop-auth-"));
  tempDirs.push(dir);
  return dir;
}

async function startTestServer(
  handler: http.RequestListener,
): Promise<{ url: string; server: http.Server }> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen address");
  }
  return { url: `http://127.0.0.1:${addr.port}`, server };
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("local-auth", () => {
  it("discovers local server address and normalizes 0.0.0.0 to 127.0.0.1", () => {
    const dir = makeTempDir();
    expect(discoverLocalServerUrl(dir)).toBe(DEFAULT_LOCAL_URL);

    fs.writeFileSync(
      path.join(dir, "server-address.json"),
      JSON.stringify({ host: "0.0.0.0", port: 9912 }),
    );
    expect(discoverLocalServerUrl(dir)).toBe("http://127.0.0.1:9912");

    fs.writeFileSync(
      path.join(dir, "server-address.json"),
      JSON.stringify({ host: "::", port: 8768, tls: true }),
    );
    expect(discoverLocalServerUrl(dir)).toBe("https://[::1]:8768");
  });

  it("reads 0600 operator-token and rejects symlinks or group/world readable files", () => {
    const dir = makeTempDir();
    const tokenPath = path.join(dir, "operator-token");
    fs.writeFileSync(tokenPath, "op-secret-token\n", { mode: 0o600 });
    expect(readOperatorToken(dir)).toBe("op-secret-token");

    // Wrong owner uid rejected.
    expect(readOperatorToken(dir, (process.getuid?.() ?? 0) + 1)).toBeNull();

    // Loose permissions (0644) rejected.
    fs.chmodSync(tokenPath, 0o644);
    expect(readOperatorToken(dir)).toBeNull();

    // Symlink rejected.
    const realFile = path.join(dir, "real-token");
    fs.writeFileSync(realFile, "symlink-target", { mode: 0o600 });
    fs.unlinkSync(tokenPath);
    fs.symlinkSync(realFile, tokenPath);
    expect(readOperatorToken(dir)).toBeNull();
  });

  it("exchanges operator-token for one-time sign-in URL and fetches live overview + pool summary", async () => {
    const { url } = await startTestServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        if (req.headers.authorization !== "Bearer test-op-token") {
          res.writeHead(401, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "unauthorized" }));
          return;
        }
        if (req.url === "/api/sign_in_link") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ path: "/login?code=one-time-abc" }));
          return;
        }
        if (req.url === "/api/v1/system/overview") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                version: "2.15.82",
                tasks: { in_progress: 3, attention: 2, ready: 1 },
                agents: { manager: { agent_id: "manager", state: "busy" } },
              },
            }),
          );
          return;
        }
        if (req.url === "/api/v1/provider_pool/list") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                providers: [
                  {
                    provider_id: "agy-default",
                    accounts: [
                      {
                        status: "active",
                        cooldowns: [],
                        windows: [{ status: "allowed", utilization: 0.42 }],
                      },
                      {
                        status: "active",
                        cooldowns: [{ active: true }],
                        windows: [{ status: "rejected", utilization: 1.0 }],
                      },
                    ],
                  },
                ],
              },
            }),
          );
          return;
        }
        if (req.url === "/api/v1/operator_chat/send") {
          const payload = JSON.parse(body) as { text: string; target: { kind: string } };
          expect(payload.text).toBe("check status");
          expect(payload.target.kind).toBe("manager");
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { message_id: "m-1", session_id: "s-1" } }));
          return;
        }
        res.writeHead(404);
        res.end();
      });
    });

    const loginUrl = await requestLocalSignInUrl(url, "test-op-token");
    expect(loginUrl).toBe(`${url}/login?code=one-time-abc`);

    const summary = await fetchServerSummary({ baseUrl: url, bearerToken: "test-op-token" });
    expect(summary).toEqual({
      reachable: true,
      version: "2.15.82",
      runningTasks: 3,
      attentionTasks: 2,
      readyTasks: 1,
      managerBusy: true,
      poolProviders: [
        {
          providerId: "agy-default",
          activeCount: 2,
          exhaustedCount: 1,
          totalCount: 2,
          highestUtilizationPct: 100,
        },
      ],
    });

    const sent = await sendQuickAskMessage({
      baseUrl: url,
      text: "check status",
      bearerToken: "test-op-token",
    });
    expect(sent).toEqual({ messageId: "m-1", sessionId: "s-1" });
  });
});
