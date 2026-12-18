import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_LOCAL_URL,
  createDirectTask,
  discoverLocalServerUrl,
  fetchAttentionCountIfEnabled,
  fetchOperatorChatTargets,
  fetchServerSummary,
  fetchTargetRecentMessages,
  fetchWaitingUserGates,
  readOperatorToken,
  replyToGate,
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
});
