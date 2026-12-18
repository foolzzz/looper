import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import {
  buildCreateManagerSessionBody,
  closeSpecialistDirectChat,
  extractTaskIdFromSessionKey,
  fetchLiveWorkers,
  fetchResidentSpecialists,
  fetchTaskCollaboration,
  formatConsensusSummaryBadge,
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

  it("parses optional consensus payload from live_workers/list and formats zh/en consensus badges", async () => {
    const { url } = await startTestServer((req, res) => {
      if (req.url === "/api/v1/live_workers/list") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            status: "ok",
            result: {
              task_id: "t-cons",
              coordinator_mode: "employee",
              coordinator_session_key: "task:web:t-cons",
              review_enabled: true,
              global_review_enabled: false,
              task_review_override: true,
              consensus: {
                ready: false,
                agreed_seats: ["web"],
                working_seats: ["backend"],
                open_concerns: [
                  {
                    thread_id: 12,
                    message_id: 34,
                    from: "reviewer",
                    to: ["backend"],
                    body_preview: "Missing 409 dirty-worktree check",
                  },
                ],
              },
              workers: [],
            },
          }),
        );
        return;
      }
      res.writeHead(404);
      res.end();
    });

    const list = await fetchLiveWorkers({ baseUrl: url, taskId: "t-cons" });
    expect(list.consensus).toEqual({
      ready: false,
      agreedSeats: ["web"],
      workingSeats: ["backend"],
      openConcerns: [
        {
          threadId: 12,
          messageId: 34,
          from: "reviewer",
          to: ["backend"],
          bodyPreview: "Missing 409 dirty-worktree check",
        },
      ],
    });

    expect(formatConsensusSummaryBadge(list.consensus, "en")).toEqual({
      tone: "warn",
      label: "⚠ 1 peer concern",
      openConcernsCount: 1,
    });
    expect(formatConsensusSummaryBadge(list.consensus, "zh")).toEqual({
      tone: "warn",
      label: "⚠ 1 条同行质询",
      openConcernsCount: 1,
    });
    expect(
      formatConsensusSummaryBadge(
        { ready: true, agreedSeats: ["backend", "web"], workingSeats: [], openConcerns: [] },
        "zh",
      ),
    ).toEqual({
      tone: "ok",
      label: "✓ 全员共识",
      openConcernsCount: 0,
    });
  });

  it("lists resident specialists with closed schema, handles 404 fallback, closes direct chat with 409 dirty conflict, and fetches 4-dim scorecard", async () => {
    const received: Array<{ url: string; body: Record<string, unknown> }> = [];
    const { url } = await startTestServer((req, res) => {
      let raw = "";
      req.on("data", (chunk) => {
        raw += chunk;
      });
      req.on("end", () => {
        const body = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
        received.push({ url: req.url || "", body });

        if (req.url === "/api/v1/specialists/list") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                specialists: [
                  {
                    id: "spec-backend",
                    scope: "project",
                    project_id: "proj-1",
                    slug: "backend-go",
                    display_name: "Backend Specialist",
                    role_kind: "work",
                    role_key: "backend",
                    charter: "Own API routes and DB migrations",
                    owned_paths: ["looper/"],
                    status: "active",
                    direct_chat_enabled: true,
                    memory_version: 3,
                    memory_updated_at: "2026-12-18T12:00:00Z",
                    has_pending_draft: false,
                    active_dispatch_count: 1,
                    active_direct_chat_dispatch_id: "disp-dc-1",
                    active_direct_chat_session_id: "worker-chat:disp-dc-1",
                  },
                ],
              },
            }),
          );
          return;
        }

        if (req.url === "/api/v1/specialists/direct_chat/close") {
          if (body.force !== true) {
            res.writeHead(409, { "Content-Type": "application/json" });
            res.end(
              JSON.stringify({
                status: "error",
                error: {
                  code: "conflict",
                  message: "direct-chat worktree has uncommitted changes",
                  details: {
                    reason: "worktree_dirty",
                    branch: "looper/spec-backend-disp-dc-1",
                    dirty_files: ["M looper/api.py"],
                    unmerged_commits: ["abc1234 wip"],
                    worktree_path: "/tmp/wt-1",
                  },
                },
              }),
            );
            return;
          }
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                dispatch_id: body.dispatch_id,
                state: "released",
                worktree_removed: true,
              },
            }),
          );
          return;
        }

        if (req.url === "/api/v1/metrics/task_collaboration") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              status: "ok",
              result: {
                task_id: "t-collab",
                coordinator_mode: "employee",
                status: "completed",
                delivery_speed: {
                  end_to_end_wall_clock_ms: 120_000,
                  active_wall_clock_ms: 45_000,
                  first_worker_queue_ms: 1_500,
                  effective_concurrency_ratio: 2.4,
                },
                collaboration_autonomy: {
                  room_message_count: 8,
                  peer_message_count: 6,
                  peer_resolution_rate: 0.85,
                  circuit_break_count: 1,
                  ignored_mention_rate: 0.0,
                  consensus_status: {
                    ready: true,
                    agreed_seats: ["backend", "web"],
                    working_seats: [],
                    open_concerns_count: 0,
                  },
                  human_interventions: 1,
                },
                quality: {
                  first_pass_rate: 1.0,
                  total_fast_fix_rounds: 0,
                  review_rejections: 0,
                  has_alerts: true,
                },
                cost_efficiency: {
                  coordination_tax_pct: 12.5,
                  total_cost_usd: 0.42,
                  wasted_work_pct: 3.1,
                  prompt_cache_hit_rate: 0.88,
                },
              },
            }),
          );
          return;
        }

        res.writeHead(404);
        res.end();
      });
    });

    const specs = await fetchResidentSpecialists({ baseUrl: url, bearerToken: "tok" });
    expect(specs.supported).toBe(true);
    expect(specs.specialists).toHaveLength(1);
    expect(specs.specialists[0]).toMatchObject({
      id: "spec-backend",
      scope: "project",
      projectId: "proj-1",
      displayName: "Backend Specialist",
      memoryVersion: 3,
      activeDirectChatDispatchId: "disp-dc-1",
      activeDirectChatSessionId: "worker-chat:disp-dc-1",
    });
    // Verify closed schema: NEVER send include_global or include_archived
    expect(received[0].body).toEqual({ scope: "all", status: "active" });

    const dirtyRes = await closeSpecialistDirectChat({
      baseUrl: url,
      bearerToken: "tok",
      dispatchId: "disp-dc-1",
      force: false,
    });
    expect(dirtyRes).toEqual({
      ok: false,
      message: "direct-chat worktree has uncommitted changes",
      conflict: {
        reason: "worktree_dirty",
        branch: "looper/spec-backend-disp-dc-1",
        dirtyFiles: ["M looper/api.py"],
        unmergedCommits: ["abc1234 wip"],
        worktreePath: "/tmp/wt-1",
      },
    });

    const forcedRes = await closeSpecialistDirectChat({
      baseUrl: url,
      bearerToken: "tok",
      dispatchId: "disp-dc-1",
      force: true,
    });
    expect(forcedRes).toEqual({
      ok: true,
      dispatchId: "disp-dc-1",
      state: "released",
      worktreeRemoved: true,
    });

    const scorecard = await fetchTaskCollaboration({
      baseUrl: url,
      bearerToken: "tok",
      taskId: "t-collab",
    });
    expect(scorecard).toMatchObject({
      taskId: "t-collab",
      coordinatorMode: "employee",
      hasAlerts: true,
      deliverySpeed: { effectiveConcurrencyRatio: 2.4 },
      collaborationAutonomy: { circuitBreakCount: 1, peerResolutionRate: 0.85 },
      costEfficiency: { coordinationTaxPct: 12.5, promptCacheHitRate: 0.88 },
    });

    // Graceful 404 fallback on older servers
    const { url: oldUrl } = await startTestServer((_req, res) => {
      res.writeHead(404);
      res.end();
    });
    expect(await fetchResidentSpecialists({ baseUrl: oldUrl })).toEqual({
      supported: false,
      specialists: [],
    });
    expect(await fetchTaskCollaboration({ baseUrl: oldUrl, taskId: "t-old" })).toBeNull();
  });
});
