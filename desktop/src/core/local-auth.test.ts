import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_LOCAL_URL,
  LocalAutoAuthGuard,
  createDirectTask,
  decryptSecretSafe,
  decryptSecretSafeDetailed,
  discoverLocalServerUrl,
  encryptSecretSafe,
  exchangeLocalSessionCookie,
  fetchAttentionCountIfEnabled,
  fetchOperatorChatTargets,
  fetchServerSummary,
  fetchTargetRecentMessages,
  fetchWaitingUserGates,
  isLoginRedirectUrl,
  isLoopbackUrl,
  parseSetCookieHeader,
  readOperatorToken,
  replyToGate,
  requestLocalSignInUrl,
  sendQuickAskMessage,
  shouldAutoAuthLocalServer,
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
    expect(sent).toEqual({ messageId: "m-1", sessionId: "s-1", correlationId: undefined });
  });

  it("gates attention/summary behind attention/settings_get enabled=true", async () => {
    let summaryCalls = 0;
    let enabled = false;

    const { url } = await startTestServer((req, res) => {
      if (req.url === "/api/v1/attention/settings_get") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", result: { enabled } }));
        return;
      }
      if (req.url === "/api/v1/attention/summary") {
        summaryCalls += 1;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", result: { total: 5, sections: [] } }));
        return;
      }
      res.writeHead(404);
      res.end();
    });

    // Disabled -> must NOT call /api/v1/attention/summary
    const offCount = await fetchAttentionCountIfEnabled({ baseUrl: url, bearerToken: "tok" });
    expect(offCount).toBeNull();
    expect(summaryCalls).toBe(0);

    // Enabled -> calls /api/v1/attention/summary and returns total
    enabled = true;
    const onCount = await fetchAttentionCountIfEnabled({ baseUrl: url, bearerToken: "tok" });
    expect(onCount).toBe(5);
    expect(summaryCalls).toBe(1);
  });

  it("fetches waiting user gates, replies to gates, resolves chat targets/messages, and creates direct tasks", async () => {
    const receivedBodies: Record<string, unknown> = {};
    const { url } = await startTestServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        const parsed = body ? JSON.parse(body) : {};
        receivedBodies[req.url || ""] = parsed;
        if (req.url === "/api/v1/ops/gates/list") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                gates: [
                  {
                    task: { task_id: "t-1", name: "Ship desktop" },
                    gate: {
                      step: "approval",
                      topic: "Confirm release",
                      agenda: [{ id: "q1", question: "Ship now?", options: ["Approve", "Wait"], status: "open" }],
                    },
                  },
                ],
                total: 1,
                counts: { waiting_user: 2 },
              },
            }),
          );
          return;
        }
        if (req.url === "/api/v1/ops/gates/reply") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { delivered: "queued" } }));
          return;
        }
        if (req.url === "/api/v1/operator_chat/targets") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                targets: [
                  { kind: "manager", id: "manager", name: "Manager", can_send: true },
                  { kind: "manager", id: "mgr-ops", name: "Ops Manager", can_send: true },
                  { kind: "planner", id: "planner-t-1", task_id: "t-1", name: "Ship desktop", status: "running", can_send: true },
                  { kind: "worker", id: "w-1", task_id: "t-1", status: "running", can_send: false },
                ],
              },
            }),
          );
          return;
        }
        if (req.url === "/api/v1/operator_chat/sessions") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { sessions: [{ session_id: "web-1" }] } }));
          return;
        }
        if (req.url === "/api/v1/operator_chat/messages") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                messages: [
                  { message_id: "1", role: "user", content: "hello", created_at: "2026-12-01T00:00:00Z" },
                  { message_id: "2", role: "assistant", content: "hi there", created_at: "2026-12-01T00:00:01Z" },
                ],
              },
            }),
          );
          return;
        }
        if (req.url === "/api/v1/operator_chat/send") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { correlation_id: "corr-1" } }));
          return;
        }
        if (req.url === "/api/v1/project_admin/list") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { projects: [{ project_id: "proj-default", name: "Main" }] } }));
          return;
        }
        if (req.url === "/api/v1/tasks/create") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { task_id: "task-99", project_id: "proj-default", status: "ready" } }));
          return;
        }
        res.writeHead(404);
        res.end();
      });
    });

    const gatesRes = await fetchWaitingUserGates({ baseUrl: url, bearerToken: "tok" });
    expect(gatesRes.total).toBe(2);
    expect(gatesRes.gates).toHaveLength(1);
    expect(gatesRes.gates[0].quickApproveOption).toBe("Approve");

    const replyRes = await replyToGate({
      baseUrl: url,
      bearerToken: "tok",
      taskId: "t-1",
      step: "approval",
      text: "Approve",
      agendaItemId: "q1",
      option: "Approve",
    });
    expect(replyRes.delivered).toBe("queued");
    expect(receivedBodies["/api/v1/ops/gates/reply"]).toEqual({
      task_id: "t-1",
      gate: "approval",
      text: "Approve",
      agenda_item: "q1",
      option: "Approve",
    });

    const targets = await fetchOperatorChatTargets({ baseUrl: url, bearerToken: "tok" });
    expect(targets.map((t) => `${t.kind}:${t.id}`)).toEqual([
      "manager:manager",
      "manager:mgr-ops",
      "planner:planner-t-1",
    ]);

    const recent = await fetchTargetRecentMessages({
      baseUrl: url,
      bearerToken: "tok",
      target: { kind: "manager", id: "mgr-ops" },
    });
    expect(recent.sessionId).toBe("web-1");
    expect(recent.messages).toHaveLength(2);

    const sentWithAttach = await sendQuickAskMessage({
      baseUrl: url,
      bearerToken: "tok",
      text: "Inspect screenshot",
      target: { kind: "manager", id: "mgr-ops" },
      sessionId: "web-1",
      attachments: [{ filename: "clip.png", content_base64: "AAAA" }],
    });
    expect(sentWithAttach.correlationId).toBe("corr-1");
    expect(receivedBodies["/api/v1/operator_chat/send"]).toEqual({
      text: "Inspect screenshot",
      target: { kind: "manager", id: "mgr-ops" },
      session_id: "web-1",
      attachments: [{ filename: "clip.png", content_base64: "AAAA" }],
    });

    const created = await createDirectTask({
      baseUrl: url,
      bearerToken: "tok",
      requirement: "Fix login flaky test",
    });
    expect(created).toEqual({ taskId: "task-99", projectId: "proj-default", status: "ready" });
    expect(receivedBodies["/api/v1/tasks/create"]).toEqual({
      project_id: "proj-default",
      requirement: "Fix login flaky test",
    });
  });

  it("sends direct specialist and live_worker targets with steer/queue delivery without leaking attachments", async () => {
    const sentPayloads: Record<string, unknown>[] = [];
    const { url } = await startTestServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        if (req.url === "/api/v1/operator_chat/send") {
          sentPayloads.push(JSON.parse(body) as Record<string, unknown>);
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", result: { correlation_id: "corr-spec" } }));
          return;
        }
        res.writeHead(404);
        res.end();
      });
    });

    const specRes = await sendQuickAskMessage({
      baseUrl: url,
      bearerToken: "tok",
      text: "Check migration safety",
      target: { kind: "specialist", specialistId: "spec-db", projectId: "proj-1" },
      delivery: "steer",
      attachments: [{ filename: "ignored.png", content_base64: "AAAA" }],
    });
    expect(specRes.correlationId).toBe("corr-spec");

    await sendQuickAskMessage({
      baseUrl: url,
      bearerToken: "tok",
      text: "Run follow-up tests",
      target: { kind: "specialist", specialistId: "spec-global", projectId: null },
      delivery: "queue",
    });

    await sendQuickAskMessage({
      baseUrl: url,
      bearerToken: "tok",
      text: "Fix lint warning",
      target: { kind: "live_worker", dispatchId: "disp-42" },
      delivery: "steer",
    });

    expect(sentPayloads).toEqual([
      {
        text: "Check migration safety",
        target: { kind: "specialist", specialist_id: "spec-db", project_id: "proj-1" },
        delivery: "steer",
      },
      {
        text: "Run follow-up tests",
        target: { kind: "specialist", specialist_id: "spec-global" },
        delivery: "queue",
      },
      {
        text: "Fix lint warning",
        target: { kind: "live_worker", dispatch_id: "disp-42" },
        delivery: "steer",
      },
    ]);
  });

  it("strictly allows loopback hosts and refuses non-loopback hosts for local auto-auth", () => {
    expect(isLoopbackUrl("http://127.0.0.1:8767")).toBe(true);
    expect(isLoopbackUrl("http://localhost:8767")).toBe(true);
    expect(isLoopbackUrl("http://[::1]:8767")).toBe(true);
    expect(isLoopbackUrl("https://127.0.0.1:8767")).toBe(true);

    const rejected = [
      "https://looper.example.com",
      "http://192.168.1.10:8767",
      "http://100.64.0.1:8767",
      "http://localhost.evil.com:8767",
      "http://127.0.0.1.evil.com:8767",
      "http://0.0.0.0:8767",
      "http://localhost@evil.com:8767",
      "file:///etc/passwd",
      "not-a-url",
    ];
    for (const badUrl of rejected) {
      expect(isLoopbackUrl(badUrl)).toBe(false);
      expect(shouldAutoAuthLocalServer({ kind: "local", authMode: "local_operator" }, badUrl)).toBe(false);
      expect(shouldAutoAuthLocalServer({ kind: "remote", authMode: "cookie" }, badUrl)).toBe(false);
    }

    expect(shouldAutoAuthLocalServer({ kind: "local", authMode: "local_operator" }, "http://127.0.0.1:8767")).toBe(true);
    expect(shouldAutoAuthLocalServer({ kind: "remote", authMode: "cookie" }, "http://localhost:8767")).toBe(true);
    expect(shouldAutoAuthLocalServer({ kind: "remote", authMode: "device_token" }, "http://127.0.0.1:8767")).toBe(false);
  });

  it("refuses local sign-in and session cookie exchange for non-loopback hosts", async () => {
    const nonLoopbackHosts = [
      "https://looper.example.com",
      "http://192.168.1.10:8767",
      "http://100.64.0.1:8767",
      "http://localhost.evil.com:8767",
    ];
    for (const host of nonLoopbackHosts) {
      await expect(requestLocalSignInUrl(host, "op-token")).rejects.toThrow(/non-loopback/i);
      await expect(exchangeLocalSessionCookie({ baseUrl: host, token: "op-token" })).rejects.toThrow(/non-loopback/i);
    }
  });

  it("exchanges local operator-token for a fresh HttpOnly session cookie without sending stale cookies", async () => {
    let sawCookieHeaderOnLogin = false;
    const { url } = await startTestServer((req, res) => {
      if (req.url === "/api/sign_in_link" && req.method === "POST") {
        if (req.headers.authorization !== "Bearer local-op-secret") {
          res.writeHead(403, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "forbidden" }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ path: "/login?code=fresh-code-123", expires_in: 60 }));
        return;
      }
      if (req.url === "/login?code=fresh-code-123" && req.method === "GET") {
        sawCookieHeaderOnLogin = Boolean(req.headers.cookie);
        res.writeHead(200, {
          "Content-Type": "text/html; charset=utf-8",
          "Set-Cookie": [
            "looper_operator_8767=; Path=/; HttpOnly; Max-Age=0",
            "looper_session_8767=sess_abc123; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800",
          ],
        });
        res.end("<p>Signed in</p>");
        return;
      }
      res.writeHead(404);
      res.end();
    });

    const nowMs = 1_700_000_000_000;
    const cookie = await exchangeLocalSessionCookie({
      baseUrl: url,
      token: "local-op-secret",
      nowMs,
    });
    expect(sawCookieHeaderOnLogin).toBe(false);
    expect(cookie).toEqual({
      url,
      name: "looper_session_8767",
      value: "sess_abc123",
      path: "/",
      httpOnly: true,
      secure: false,
      sameSite: "strict",
      expirationDate: Math.floor(nowMs / 1000) + 604800,
    });

    // Also verify localhost alias against the same loopback listener.
    const localhostUrl = url.replace("127.0.0.1", "localhost");
    const cookieViaLocalhost = await exchangeLocalSessionCookie({
      baseUrl: localhostUrl,
      token: "local-op-secret",
      nowMs,
    });
    expect(cookieViaLocalhost.name).toBe("looper_session_8767");
    expect(cookieViaLocalhost.url).toBe(localhostUrl);
  });

  it("parses Set-Cookie headers and detects same-origin /login redirects", () => {
    expect(parseSetCookieHeader("looper_operator_8767=; Path=/; Max-Age=0", "http://127.0.0.1:8767")).toBeNull();
    expect(
      parseSetCookieHeader(
        "looper_session_8767=tok123; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=3600",
        "https://127.0.0.1:8767",
        1_700_000_000_000,
      ),
    ).toEqual({
      url: "https://127.0.0.1:8767",
      name: "looper_session_8767",
      value: "tok123",
      path: "/",
      httpOnly: true,
      secure: true,
      sameSite: "lax",
      expirationDate: 1_700_003_600,
    });

    expect(isLoginRedirectUrl("http://127.0.0.1:8767/login", "http://127.0.0.1:8767/#work")).toBe(true);
    expect(isLoginRedirectUrl("http://127.0.0.1:8767/login?code=abc", "http://127.0.0.1:8767")).toBe(false);
    expect(isLoginRedirectUrl("http://127.0.0.1:8767/#work", "http://127.0.0.1:8767")).toBe(false);
    expect(isLoginRedirectUrl("https://evil.example/login", "http://127.0.0.1:8767")).toBe(false);
  });

  it("prevents infinite reload loops with bounded retry and in-flight deduplication", async () => {
    let clock = 10_000;
    let calls = 0;
    const guard = new LocalAutoAuthGuard({
      maxAttempts: 2,
      windowMs: 30_000,
      cooldownMs: 1_500,
      now: () => clock,
    });

    // Concurrent calls while one is in flight are deduplicated.
    let releaseFirst!: () => void;
    const firstPromise = guard.run(
      () =>
        new Promise<boolean>((resolve) => {
          calls += 1;
          releaseFirst = () => resolve(false);
        }),
    );
    const concurrentResult = await guard.run(async () => {
      calls += 1;
      return false;
    });
    expect(concurrentResult).toEqual({ ok: false, skipped: "in_flight" });
    releaseFirst();
    expect(await firstPromise).toEqual({ ok: false });
    expect(calls).toBe(1);

    // Immediate retry within cooldown is skipped.
    clock += 500;
    expect(await guard.run(async () => { calls += 1; return false; })).toEqual({
      ok: false,
      skipped: "rate_limited",
    });
    expect(calls).toBe(1);

    // Second attempt after cooldown runs.
    clock += 2_000;
    expect(await guard.run(async () => { calls += 1; return false; })).toEqual({ ok: false });
    expect(calls).toBe(2);

    // Third attempt within the 30s window is blocked to prevent infinite loops.
    clock += 2_000;
    expect(await guard.run(async () => { calls += 1; return true; })).toEqual({
      ok: false,
      skipped: "rate_limited",
    });
    expect(calls).toBe(2);

    // After the window expires, recovery is allowed again.
    clock += 31_000;
    expect(await guard.run(async () => { calls += 1; return true; })).toEqual({ ok: true });
    expect(calls).toBe(3);

    // Explicit reset clears the rate limit immediately.
    guard.reset();
    expect(await guard.run(async () => { calls += 1; return true; })).toEqual({ ok: true });
    expect(calls).toBe(4);
  });

  it("handles safeStorage Keychain failures gracefully after ad-hoc rebuilds and preserves format tags", () => {
    const brokenStorage = {
      isEncryptionAvailable: () => true,
      encryptString: () => {
        throw new Error("Keychain access denied after cdhash change");
      },
      decryptString: () => {
        throw new Error("Keychain decryption failed after cdhash change");
      },
    };

    const encoded = encryptSecretSafe("remote-device-token", brokenStorage);
    expect(encoded.startsWith("v1:plain:")).toBe(true);
    expect(decryptSecretSafe(encoded, brokenStorage)).toBe("remote-device-token");
    expect(decryptSecretSafeDetailed(encoded, brokenStorage)).toEqual({
      status: "ok",
      value: "remote-device-token",
    });
    expect(decryptSecretSafe(null, brokenStorage)).toBeNull();

    const throwingAvailability = {
      isEncryptionAvailable: () => {
        throw new Error("safeStorage unavailable");
      },
      encryptString: () => Buffer.alloc(0),
      decryptString: () => "",
    };
    const fallback = encryptSecretSafe("secret", throwingAvailability);
    expect(fallback.startsWith("v1:plain:")).toBe(true);
    expect(decryptSecretSafe(fallback, throwingAvailability)).toBe("secret");

    // When encrypted while safeStorage is available, switching to unavailable must
    // report unavailable rather than returning garbled UTF-8 ciphertext, and must
    // decode cleanly once safeStorage becomes available again.
    let available = true;
    const toggleStorage = {
      isEncryptionAvailable: () => available,
      encryptString: (plain: string) => Buffer.from(`ENC:${plain}`, "utf8"),
      decryptString: (buf: Buffer) => {
        const s = buf.toString("utf8");
        if (!s.startsWith("ENC:")) throw new Error("invalid ciphertext");
        return s.slice(4);
      },
    };
    const encrypted = encryptSecretSafe("device-tok-99", toggleStorage);
    expect(encrypted.startsWith("v1:enc:")).toBe(true);
    expect(decryptSecretSafeDetailed(encrypted, toggleStorage)).toEqual({
      status: "ok",
      value: "device-tok-99",
    });

    available = false;
    expect(decryptSecretSafeDetailed(encrypted, toggleStorage)).toEqual({
      status: "unavailable",
      value: null,
    });
    expect(decryptSecretSafe(encrypted, toggleStorage)).toBeNull();

    available = true;
    expect(decryptSecretSafeDetailed(encrypted, toggleStorage)).toEqual({
      status: "ok",
      value: "device-tok-99",
    });
  });

  it("coalesces concurrent multi-window local session recoveries onto one exchange", async () => {
    let clock = 50_000;
    const guard = new LocalAutoAuthGuard({
      maxAttempts: 2,
      windowMs: 30_000,
      cooldownMs: 1_500,
      now: () => clock,
    });
    let exchangeCalls = 0;
    let resolveExchange!: (ok: boolean) => void;
    const exchangeAction = () => {
      exchangeCalls += 1;
      return new Promise<boolean>((resolve) => {
        resolveExchange = resolve;
      });
    };

    const win1 = guard.runCoalesced(exchangeAction);
    const win2 = guard.runCoalesced(exchangeAction);
    expect(exchangeCalls).toBe(1);

    resolveExchange(true);
    const [r1, r2] = await Promise.all([win1, win2]);
    expect(r1).toEqual({ ok: true });
    expect(r2).toEqual({ ok: true, shared: true });
  });
});
