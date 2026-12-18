import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import {
  buildCreateManagerSessionBody,
  extractTaskIdFromSessionKey,
  fetchLiveWorkers,
  parseManagerSessionRows,
  sendLiveWorkerMessage,
  setLiveWorkersReview,
} from "./live-workers";

const servers: http.Server[] = [];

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
});

describe("live-workers helpers", () => {
  it("builds manager_sessions/create body with manager_id only for peer employees", () => {
    expect(buildCreateManagerSessionBody("Fix auth")).toEqual({ name: "Fix auth" });
    expect(buildCreateManagerSessionBody("Fix auth", "manager")).toEqual({ name: "Fix auth" });
    expect(buildCreateManagerSessionBody("Fix auth", "  ")).toEqual({ name: "Fix auth" });
    expect(buildCreateManagerSessionBody("Fix auth", "mgr-ops")).toEqual({
      name: "Fix auth",
      manager_id: "mgr-ops",
    });
  });

  it("extracts task IDs from task:web:<task_id> session keys", () => {
    expect(extractTaskIdFromSessionKey("task:web:t-123")).toBe("t-123");
    expect(extractTaskIdFromSessionKey(" task:web:task_42 ")).toBe("task_42");
    expect(extractTaskIdFromSessionKey("task:web:")).toBeNull();
    expect(extractTaskIdFromSessionKey("op-abc")).toBeNull();
    expect(extractTaskIdFromSessionKey(null)).toBeNull();
  });

  it("parses both operator and kind=task rows from manager_sessions/list", () => {
    const body = JSON.stringify({
      status: "ok",
      result: {
        sessions: [
          {
            kind: "operator",
            key: "operator:op-1",
            session_id: "op-1",
            name: "Daily triage",
            state: "active",
            last_active_at: "2026-12-18T03:00:00Z",
          },
          {
            kind: "task",
            key: "task:web:t-88",
            name: "Refactor API layer",
            state: "active",
            task_id: "t-88",
            task_status: "running",
            coordinator_mode: "employee",
            active_worker_count: 2,
            total_worker_count: 3,
            last_active_at: "2026-12-18T04:00:00Z",
          },
          {
            kind: "task",
            key: "task:web:t-99",
            name: "Fallback task id",
            state: "archived",
            created_at: "2026-12-18T02:00:00Z",
          },
        ],
      },
    });

    const rows = parseManagerSessionRows(body, "mgr-ops");
    expect(rows).toEqual([
      {
        sessionKind: "operator",
        sessionId: "op-1",
        key: "operator:op-1",
        managerId: "mgr-ops",
        name: "Daily triage",
        state: "active",
        lastActiveAt: "2026-12-18T03:00:00Z",
      },
      {
        sessionKind: "task",
        sessionId: "task:web:t-88",
        key: "task:web:t-88",
        managerId: "mgr-ops",
        name: "Refactor API layer",
        state: "active",
        lastActiveAt: "2026-12-18T04:00:00Z",
        taskId: "t-88",
        taskStatus: "running",
        coordinatorMode: "employee",
        activeWorkerCount: 2,
        totalWorkerCount: 3,
      },
      {
        sessionKind: "task",
        sessionId: "task:web:t-99",
        key: "task:web:t-99",
        managerId: "mgr-ops",
        name: "Fallback task id",
        state: "archived",
        lastActiveAt: "2026-12-18T02:00:00Z",
        taskId: "t-99",
        taskStatus: null,
        coordinatorMode: null,
        activeWorkerCount: undefined,
        totalWorkerCount: undefined,
      },
    ]);
  });
});

describe("live-workers HTTP client", () => {
  it("lists live workers, sends steer and interrupt messages, and toggles review", async () => {
    const requests: Array<{ url: string; auth: string | undefined; body: Record<string, unknown> }> = [];
    const { url } = await startTestServer((req, res) => {
      let raw = "";
      req.on("data", (chunk) => {
        raw += chunk;
      });
      req.on("end", () => {
        const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
        requests.push({
          url: req.url || "",
          auth: req.headers.authorization,
          body: parsed,
        });

        if (req.url === "/api/v1/live_workers/list") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                task_id: "t-42",
                coordinator_mode: "employee",
                coordinator_session_key: "task:web:t-42",
                review_enabled: false,
                global_review_enabled: false,
                task_review_override: null,
                workers: [
                  {
                    dispatch_id: "disp-1",
                    task_id: "t-42",
                    manager_id: "manager",
                    seat_key: "backend@w1",
                    role_kind: "work",
                    role_key: "backend",
                    role_charter: "Own API handlers",
                    title: "Backend seat",
                    state: "working",
                    transport_mode: "duplex_chat",
                    turn_count: 4,
                    cache_hit_ratio: 0.87,
                    review_verdict: null,
                    last_summary: "Wiring live workers endpoints",
                  },
                  {
                    dispatch_id: "disp-2",
                    task_id: "t-42",
                    manager_id: "manager",
                    seat_key: "reviewer@r1",
                    role_kind: "review",
                    role_key: "reviewer",
                    role_charter: "Async review",
                    title: "Reviewer seat",
                    state: "idle",
                    transport_mode: "per_turn_fallback",
                    turn_count: 1,
                    cache_hit_ratio: 0.5,
                    review_verdict: "pending",
                    last_summary: null,
                  },
                ],
              },
            }),
          );
          return;
        }

        if (req.url === "/api/v1/live_workers/send") {
          const isInterrupt = parsed.interrupt === true || parsed.delivery === "interrupt";
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                task_id: parsed.task_id,
                to: parsed.to,
                matched_dispatches: ["disp-1"],
                delivery_mode: parsed.delivery,
                interrupt_status: isInterrupt ? "interrupted" : "steered",
                message_id: isInterrupt ? 102 : 101,
              },
            }),
          );
          return;
        }

        if (req.url === "/api/v1/live_workers/set_review") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                task_id: parsed.task_id ?? null,
                review_enabled: Boolean(parsed.enabled),
                global_review_enabled: Boolean(parsed.apply_globally ? parsed.enabled : false),
                task_review_override: parsed.task_id ? Boolean(parsed.enabled) : null,
                reviewer_dispatch_id: parsed.enabled ? "disp-rev-1" : null,
              },
            }),
          );
          return;
        }

        res.writeHead(404);
        res.end();
      });
    });

    const list = await fetchLiveWorkers({
      baseUrl: url,
      bearerToken: "tok-live",
      taskId: "t-42",
    });
    expect(list.supported).toBe(true);
    expect(list.taskId).toBe("t-42");
    expect(list.coordinatorMode).toBe("employee");
    expect(list.coordinatorSessionKey).toBe("task:web:t-42");
    expect(list.reviewEnabled).toBe(false);
    expect(list.workers).toHaveLength(2);
    expect(list.workers[0]).toMatchObject({
      dispatchId: "disp-1",
      seatKey: "backend@w1",
      roleKind: "work",
      state: "working",
      transportMode: "duplex_chat",
      turnCount: 4,
      cacheHitRatio: 0.87,
    });
    expect(list.workers[1]).toMatchObject({
      dispatchId: "disp-2",
      seatKey: "reviewer@r1",
      roleKind: "review",
      state: "idle",
      reviewVerdict: "pending",
    });

    const steered = await sendLiveWorkerMessage({
      baseUrl: url,
      bearerToken: "tok-live",
      taskId: "t-42",
      to: "backend@w1",
      body: "Use strict types for payload",
      interrupt: false,
    });
    expect(steered).toEqual({
      taskId: "t-42",
      to: "backend@w1",
      matchedDispatches: ["disp-1"],
      deliveryMode: "steer",
      interruptStatus: "steered",
      messageId: 101,
    });

    const interrupted = await sendLiveWorkerMessage({
      baseUrl: url,
      bearerToken: "tok-live",
      taskId: "t-42",
      to: "backend@w1",
      body: "Stop and switch to option B",
      interrupt: true,
    });
    expect(interrupted).toEqual({
      taskId: "t-42",
      to: "backend@w1",
      matchedDispatches: ["disp-1"],
      deliveryMode: "interrupt",
      interruptStatus: "interrupted",
      messageId: 102,
    });

    const reviewOn = await setLiveWorkersReview({
      baseUrl: url,
      bearerToken: "tok-live",
      taskId: "t-42",
      enabled: true,
    });
    expect(reviewOn).toEqual({
      taskId: "t-42",
      reviewEnabled: true,
      globalReviewEnabled: false,
      taskReviewOverride: true,
      reviewerDispatchId: "disp-rev-1",
    });

    expect(requests).toEqual([
      { url: "/api/v1/live_workers/list", auth: "Bearer tok-live", body: { task_id: "t-42" } },
      {
        url: "/api/v1/live_workers/send",
        auth: "Bearer tok-live",
        body: {
          task_id: "t-42",
          to: "backend@w1",
          body: "Use strict types for payload",
          delivery: "steer",
          interrupt: false,
        },
      },
      {
        url: "/api/v1/live_workers/send",
        auth: "Bearer tok-live",
        body: {
          task_id: "t-42",
          to: "backend@w1",
          body: "Stop and switch to option B",
          delivery: "interrupt",
          interrupt: true,
        },
      },
      {
        url: "/api/v1/live_workers/set_review",
        auth: "Bearer tok-live",
        body: { enabled: true, task_id: "t-42" },
      },
    ]);
  });

  it("gracefully degrades to empty unsupported result when older server returns 404", async () => {
    const { url } = await startTestServer((_req, res) => {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "not_found" }));
    });

    const result = await fetchLiveWorkers({ baseUrl: url, taskId: "t-old" });
    expect(result).toEqual({
      supported: false,
      taskId: "t-old",
      coordinatorMode: null,
      coordinatorSessionKey: null,
      reviewEnabled: false,
      globalReviewEnabled: false,
      taskReviewOverride: null,
      workers: [],
    });
  });

  it("rejects empty parameters before sending live worker messages", async () => {
    await expect(
      sendLiveWorkerMessage({
        baseUrl: "http://127.0.0.1:8767",
        taskId: "",
        to: "backend@w1",
        body: "hi",
      }),
    ).rejects.toThrow(/taskId/i);

    await expect(
      sendLiveWorkerMessage({
        baseUrl: "http://127.0.0.1:8767",
        taskId: "t-1",
        to: "  ",
        body: "hi",
      }),
    ).rejects.toThrow(/target seat/i);

    await expect(
      sendLiveWorkerMessage({
        baseUrl: "http://127.0.0.1:8767",
        taskId: "t-1",
        to: "backend@w1",
        body: "   ",
      }),
    ).rejects.toThrow(/body/i);
  });
});
