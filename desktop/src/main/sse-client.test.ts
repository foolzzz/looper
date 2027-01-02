import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import {
  CoalescedRefreshScheduler,
  type DesktopRealtimeEvent,
  MainSseClient,
  SSE_BACKOFF_SCHEDULE_MS,
  SseFrameParser,
  buildSseStreamUrl,
  clampDrainRetryMs,
  computeSseBackoffMs,
  isBotMailOperatorEscalation,
  isBotRoomOperatorEscalation,
  isFleetPulseTopic,
  parseAutomationRunUpdatedEvent,
  parseBotMailUpdatedEvent,
  parseBotRoomMessageEvent,
  parseContractGateBlockedEvent,
  parseDashboardTaskBoardUpdatedEvent,
  parseServerDrainingEvent,
  parseWorkItemNeedsYouEvent,
  parseWorkItemUpdatedEvent,
  parseWorktreeDiffUpdatedEvent,
  shouldForwardEventToRenderers,
  shouldRefreshTrayForEvent,
  streamOperatorReplyEvents,
} from "./sse-client";

const servers: http.Server[] = [];
const openSockets = new Set<import("node:net").Socket>();

async function startTestServer(
  handler: http.RequestListener,
): Promise<{ url: string; server: http.Server }> {
  const server = http.createServer(handler);
  server.on("connection", (socket) => {
    openSockets.add(socket);
    socket.on("close", () => openSockets.delete(socket));
  });
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen address");
  }
  return { url: `http://127.0.0.1:${addr.port}`, server };
}

afterEach(async () => {
  for (const sock of openSockets) {
    sock.destroy();
  }
  openSockets.clear();
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("SseFrameParser and topic helpers", () => {
  it("parses split multi-byte UTF-8 chunks, comments, CRLF endings, and tracks Last-Event-ID", () => {
    const parser = new SseFrameParser();
    const raw = Buffer.from(
      ": ping\r\n" +
        "id: ep1:10\r\n" +
        "event: live_worker.delta\r\n" +
        'data: {"type":"live_worker.delta","text":"你好世界"}\r\n\r\n' +
        "event: room.message\n" +
        'data: {"type":"room.message",\n' +
        'data: "body":"hello"}\n\n',
      "utf8",
    );

    const emitted: ReturnType<SseFrameParser["feed"]> = [];
    // Feed 3 bytes at a time to slice right through 3-byte UTF-8 Chinese characters and \r\n pairs.
    for (let i = 0; i < raw.length; i += 3) {
      emitted.push(...parser.feed(raw.subarray(i, i + 3)));
    }
    emitted.push(...parser.finish());

    expect(emitted).toHaveLength(2);
    expect(emitted[0]).toEqual({
      id: "ep1:10",
      event: "live_worker.delta",
      data: '{"type":"live_worker.delta","text":"你好世界"}',
      retryMs: null,
    });
    expect(emitted[1]).toEqual({
      id: "ep1:10",
      event: "room.message",
      data: '{"type":"room.message",\n"body":"hello"}',
      retryMs: null,
    });
    expect(parser.lastEventId).toBe("ep1:10");
  });

  it("computes exponential backoff 1s -> 2s -> 4s -> 8s -> 15s cap", () => {
    expect(SSE_BACKOFF_SCHEDULE_MS).toEqual([1000, 2000, 4000, 8000, 15000]);
    expect(computeSseBackoffMs(1)).toBe(1000);
    expect(computeSseBackoffMs(2)).toBe(2000);
    expect(computeSseBackoffMs(3)).toBe(4000);
    expect(computeSseBackoffMs(4)).toBe(8000);
    expect(computeSseBackoffMs(5)).toBe(15000);
    expect(computeSseBackoffMs(9)).toBe(15000);
  });

  it("builds /api/v1/events/stream URL with optional topics and classifies tray/renderer topics", () => {
    expect(buildSseStreamUrl("http://127.0.0.1:8767/work")).toBe(
      "http://127.0.0.1:8767/api/v1/events/stream",
    );
    expect(
      buildSseStreamUrl("http://127.0.0.1:8767", ["live_worker.delta", "gate.changed"]),
    ).toBe("http://127.0.0.1:8767/api/v1/events/stream?topics=live_worker.delta%2Cgate.changed");

    expect(shouldRefreshTrayForEvent("attention.changed")).toBe(true);
    expect(shouldRefreshTrayForEvent("gate.changed")).toBe(true);
    expect(shouldRefreshTrayForEvent("task.changed")).toBe(true);
    expect(shouldRefreshTrayForEvent("desktop_approval.changed")).toBe(true);
    expect(shouldRefreshTrayForEvent("system.changed")).toBe(true);
    expect(shouldRefreshTrayForEvent("resync_required")).toBe(true);
    expect(shouldRefreshTrayForEvent("dashboard.task_board.updated")).toBe(true);
    expect(shouldForwardEventToRenderers("dashboard.task_board.updated")).toBe(true);
    expect(isFleetPulseTopic("dashboard.task_board.updated")).toBe(true);
    expect(shouldRefreshTrayForEvent("live_worker.delta")).toBe(false);

    expect(
      parseDashboardTaskBoardUpdatedEvent({
        type: "dashboard.task_board.updated",
        event: "dashboard.task_board.updated",
        id: "ep1:50",
        data: {
          task_id: "task-99",
          prev_column: "in_progress",
          next_column: "needs_you",
          needs_you_count: 2,
          active_worker_count: 1,
          ts: "2027-01-01T00:00:00Z",
        },
      }),
    ).toEqual({
      taskId: "task-99",
      prevColumn: "in_progress",
      nextColumn: "needs_you",
      needsYouCount: 2,
      activeWorkerCount: 1,
      ts: "2027-01-01T00:00:00Z",
    });

    expect(shouldForwardEventToRenderers("live_worker.delta")).toBe(true);
    expect(shouldForwardEventToRenderers("live_worker.state")).toBe(true);
    expect(shouldForwardEventToRenderers("room.message")).toBe(true);
    expect(shouldForwardEventToRenderers("resync_required")).toBe(true);
    expect(shouldForwardEventToRenderers("system.changed")).toBe(false);

    // M1 real-time topics
    for (const topic of [
      "work_item.updated",
      "work_item.needs_you",
      "automation.run_updated",
      "contract_gate.blocked",
      "bot_mail.updated",
      "bot_room.message",
    ]) {
      expect(shouldRefreshTrayForEvent(topic)).toBe(true);
      expect(shouldForwardEventToRenderers(topic)).toBe(true);
    }
    expect(isFleetPulseTopic("work_item.updated")).toBe(true);
    expect(isFleetPulseTopic("work_item.needs_you")).toBe(true);
    expect(isFleetPulseTopic("contract_gate.blocked")).toBe(true);
    expect(isFleetPulseTopic("worktree_diff.updated")).toBe(true);
    expect(shouldForwardEventToRenderers("worktree_diff.updated")).toBe(true);
    expect(shouldForwardEventToRenderers("server_draining")).toBe(true);

    expect(
      buildSseStreamUrl("http://127.0.0.1:8767", ["worktree_diff.updated"], "ep1:42"),
    ).toBe(
      "http://127.0.0.1:8767/api/v1/events/stream?topics=worktree_diff.updated&last_event_id=ep1%3A42",
    );

    expect(
      parseWorktreeDiffUpdatedEvent({
        type: "worktree_diff.updated",
        event: "worktree_diff.updated",
        id: "ep1:43",
        data: {
          worktree_key: "wt_1",
          action: "comments_injected",
          comment_ids: ["wdc_1", "wdc_2"],
          injected_run_id: "wdr_9",
          open_count: 0,
          ts: "2026-12-31T00:00:00Z",
        },
      }),
    ).toEqual({
      worktreeKey: "wt_1",
      action: "comments_injected",
      commentIds: ["wdc_1", "wdc_2"],
      injectedRunId: "wdr_9",
      openCount: 0,
      ts: "2026-12-31T00:00:00Z",
    });

    expect(clampDrainRetryMs(100)).toBe(500);
    expect(clampDrainRetryMs(1500)).toBe(1500);
    expect(clampDrainRetryMs(25000)).toBe(5000);
    expect(
      parseServerDrainingEvent({
        type: "server_draining",
        event: "server_draining",
        id: "ep1:44",
        data: { reason: "restart", retry_ms: 800 },
      }),
    ).toEqual({ reason: "restart", retryMs: 800 });
  });

  it("parses work_item, automation, and contract_gate SSE payloads", () => {
    expect(
      parseWorkItemUpdatedEvent({
        type: "work_item.updated",
        event: "work_item.updated",
        id: "ep1:1",
        data: {
          item_id: "wi_123",
          status: "in_progress",
          version: 4,
          manager_id: "manager",
          title: "Fix release",
          needs_you_count: 2,
        },
      }),
    ).toEqual({
      itemId: "wi_123",
      status: "in_progress",
      version: 4,
      managerId: "manager",
      title: "Fix release",
      needsYouCount: 2,
    });

    expect(
      parseWorkItemNeedsYouEvent({
        type: "work_item.needs_you",
        event: "work_item.needs_you",
        id: "ep1:2",
        data: {
          item_id: "wi_456",
          title: "Approve rollout",
          manager_id: "manager",
          asks_count: 1,
          needs_you_since: "2026-12-27T01:00:00Z",
        },
      }),
    ).toEqual({
      itemId: "wi_456",
      title: "Approve rollout",
      managerId: "manager",
      asksCount: 1,
      needsYouSince: "2026-12-27T01:00:00Z",
    });

    expect(
      parseAutomationRunUpdatedEvent({
        type: "automation.run_updated",
        event: "automation.run_updated",
        id: "ep1:3",
        data: {
          automation_id: "aut_1",
          run_id: "run_9",
          status: "skipped_precheck",
          subject_key: "pr:foolzzz/looper#2661",
          folded_count: 3,
        },
      }),
    ).toEqual({
      automationId: "aut_1",
      runId: "run_9",
      status: "skipped_precheck",
      subjectKey: "pr:foolzzz/looper#2661",
      foldedCount: 3,
    });

    expect(
      parseContractGateBlockedEvent({
        type: "contract_gate.blocked",
        event: "contract_gate.blocked",
        id: "ep1:4",
        data: {
          package_id: "pkg_1",
          repo: "foolzzz/looper",
          gate_decision: "blocked",
          gate_reasons: ["protected_path_touched"],
          work_item_id: "wi_456",
        },
      }),
    ).toEqual({
      packageId: "pkg_1",
      repo: "foolzzz/looper",
      gateDecision: "blocked",
      gateReasons: ["protected_path_touched"],
      workItemId: "wi_456",
    });

    const mailRoutine = parseBotMailUpdatedEvent({
      type: "bot_mail.updated",
      event: "bot_mail.updated",
      id: "ep1:5",
      data: {
        thread_id: "bmt_1",
        message_id: "bmm_1",
        kind: "question",
        status: "open",
        from_bot_id: "bot-architect",
        to_bot_id: "bot-reviewer",
        work_item_id: "wi_456",
        wakes_target: true,
        wake_suppressed_reason: null,
        updated_at: "2026-12-29T12:00:00Z",
      },
    });
    expect(mailRoutine).toEqual({
      threadId: "bmt_1",
      messageId: "bmm_1",
      kind: "question",
      status: "open",
      fromBotId: "bot-architect",
      toBotId: "bot-reviewer",
      workItemId: "wi_456",
      wakesTarget: true,
      wakeSuppressedReason: null,
      updatedAt: "2026-12-29T12:00:00Z",
    });
    expect(isBotMailOperatorEscalation(mailRoutine!)).toBe(false);

    const mailBroken = parseBotMailUpdatedEvent({
      type: "bot_mail.updated",
      event: "bot_mail.updated",
      id: "ep1:6",
      data: {
        thread_id: "bmt_2",
        message_id: "bmm_4",
        kind: "question",
        status: "circuit_broken",
        from_bot_id: "bot-architect",
        to_bot_id: "bot-reviewer",
        wakes_target: false,
        wake_suppressed_reason: "hop_limit_reached",
      },
    });
    expect(isBotMailOperatorEscalation(mailBroken!)).toBe(true);

    const roomMsg = parseBotRoomMessageEvent({
      type: "bot_room.message",
      event: "bot_room.message",
      id: "ep1:7",
      data: {
        room_id: "bgr_1",
        message_id: "bgrm_1",
        sender_kind: "bot",
        sender_id: "bot-architect",
        mentions: ["bot-reviewer"],
        woken_bots: ["bot-reviewer"],
        suppressed_bots: [],
        wake_suppressed_reason: null,
        auto_round_count: 1,
        created_at: "2026-12-29T12:01:00Z",
      },
    });
    expect(roomMsg).toEqual({
      roomId: "bgr_1",
      messageId: "bgrm_1",
      senderKind: "bot",
      senderId: "bot-architect",
      mentions: ["bot-reviewer"],
      wokenBots: ["bot-reviewer"],
      suppressedBots: [],
      wakeSuppressedReason: null,
      autoRoundCount: 1,
      createdAt: "2026-12-29T12:01:00Z",
    });
    expect(isBotRoomOperatorEscalation(roomMsg!)).toBe(false);

    const roomEscalated = parseBotRoomMessageEvent({
      type: "bot_room.message",
      event: "bot_room.message",
      id: "ep1:8",
      data: {
        room_id: "bgr_1",
        message_id: "bgrm_6",
        sender_kind: "system",
        sender_id: "system",
        wake_suppressed_reason: "auto_round_limit",
        auto_round_count: 6,
      },
    });
    expect(isBotRoomOperatorEscalation(roomEscalated!)).toBe(true);
  });
});

describe("MainSseClient", () => {
  it("streams events, reconnects with Last-Event-ID, and resets cursor on resync_required", async () => {
    const seenHeaders: Array<{ auth?: string; lastEventId?: string; url?: string }> = [];
    let connectionNum = 0;

    const { url } = await startTestServer((req, res) => {
      connectionNum += 1;
      seenHeaders.push({
        auth: req.headers.authorization,
        lastEventId: req.headers["last-event-id"] as string | undefined,
        url: req.url,
      });

      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });

      if (connectionNum === 1) {
        res.write(
          `event: connected\ndata: ${JSON.stringify({ server_epoch: "ep1", seq: 1, event_id: "ep1:1" })}\n\n`,
        );
        res.write(
          `id: ep1:2\nevent: live_worker.delta\ndata: ${JSON.stringify({
            type: "live_worker.delta",
            task_id: "t-1",
            dispatch_id: "d-1",
            seat_key: "coder@w1",
            kind: "assistant",
            text: "hello",
            meta: {},
            ts: "2026-12-18T00:00:00Z",
          })}\n\n`,
        );
        // Simulate abrupt server disconnect to test reconnect + Last-Event-ID
        setTimeout(() => res.end(), 25);
      } else if (connectionNum === 2) {
        res.write(
          `event: resync_required\ndata: ${JSON.stringify({ reason: "cursor_expired", server_epoch: "ep2", seq: 50 })}\n\n`,
        );
      } else {
        res.write(
          `event: connected\ndata: ${JSON.stringify({ server_epoch: "ep2", seq: 50, event_id: "ep2:50" })}\n\n`,
        );
        res.write(
          `id: ep2:51\nevent: gate.changed\ndata: ${JSON.stringify({ type: "gate.changed", task_id: "t-1" })}\n\n`,
        );
      }
    });

    const events: DesktopRealtimeEvent[] = [];
    const connectionStates: boolean[] = [];

    const client = new MainSseClient({
      getTarget: async () => ({
        baseUrl: url,
        bearerToken: "op-secret-123",
      }),
      backoffScheduleMs: [30, 60, 120],
      onConnectionChange: (connected) => connectionStates.push(connected),
      onEvent: (ev) => events.push(ev),
    });

    client.start();

    await new Promise<void>((resolve, reject) => {
      const deadline = setTimeout(() => reject(new Error("Timed out waiting for SSE sequence")), 4000);
      const check = setInterval(() => {
        if (events.some((e) => e.type === "gate.changed")) {
          clearTimeout(deadline);
          clearInterval(check);
          resolve();
        }
      }, 20);
    });

    client.stop();

    expect(seenHeaders.length).toBeGreaterThanOrEqual(3);
    expect(seenHeaders[0].url).toBe("/api/v1/events/stream");
    expect(seenHeaders[0].auth).toBe("Bearer op-secret-123");
    expect(seenHeaders[0].lastEventId).toBeUndefined();
    expect(seenHeaders[1].lastEventId).toBe("ep1:2");
    // After resync_required on connection #2, connection #3 must not send stale cursor.
    expect(seenHeaders[2].lastEventId).toBeUndefined();

    expect(events.map((e) => e.type)).toEqual([
      "connected",
      "live_worker.delta",
      "resync_required",
      "connected",
      "gate.changed",
    ]);
    expect(connectionStates[0]).toBe(true);
    expect(connectionStates).toContain(false);
    expect(client.isConnected()).toBe(false);
  });

  it("handles sleep/wake handleSystemResume preserving Last-Event-ID and triggers onResyncRequired on resync_required", async () => {
    const seenRequests: Array<{ lastEventId?: string; url?: string }> = [];
    let conn = 0;

    const { url } = await startTestServer((req, res) => {
      conn += 1;
      seenRequests.push({
        lastEventId: req.headers["last-event-id"] as string | undefined,
        url: req.url,
      });

      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });

      if (conn === 1) {
        res.write(`id: ep9:10\nevent: worktree_diff.updated\ndata: {"worktree_key":"wt_1","action":"comment_created","open_count":1}\n\n`);
      } else if (conn === 2) {
        // After sleep/wake resume, server sends resync_required to trigger snapshot refresh
        res.write(`event: resync_required\ndata: {"reason":"ttl_expired","server_epoch":"ep9","seq":99}\n\n`);
      } else {
        res.write(`id: ep9:100\nevent: work_item.updated\ndata: {"item_id":"wi_1","status":"in_progress"}\n\n`);
      }
    });

    const events: DesktopRealtimeEvent[] = [];
    const resyncEvents: DesktopRealtimeEvent[] = [];

    const client = new MainSseClient({
      getTarget: async () => ({ baseUrl: url, bearerToken: "tok" }),
      backoffScheduleMs: [25, 50],
      onResyncRequired: (ev) => resyncEvents.push(ev),
      onEvent: (ev) => {
        events.push(ev);
        if (ev.type === "worktree_diff.updated") {
          // Simulate macOS powerMonitor resume-from-sleep event
          client.handleSystemResume();
        }
      },
    });

    client.start();

    await new Promise<void>((resolve, reject) => {
      const deadline = setTimeout(() => reject(new Error("Timed out waiting for resume+resync")), 4000);
      const check = setInterval(() => {
        if (events.some((e) => e.type === "work_item.updated")) {
          clearTimeout(deadline);
          clearInterval(check);
          resolve();
        }
      }, 20);
    });

    client.stop();

    expect(seenRequests.length).toBeGreaterThanOrEqual(3);
    expect(seenRequests[0].lastEventId).toBeUndefined();
    // Connection #2 (triggered by handleSystemResume) must carry preserved Last-Event-ID in header + query
    expect(seenRequests[1].lastEventId).toBe("ep9:10");
    expect(seenRequests[1].url).toContain("last_event_id=ep9%3A10");
    // Connection #3 (after resync_required) must clear stale cursor
    expect(seenRequests[2].lastEventId).toBeUndefined();
    expect(resyncEvents).toHaveLength(1);
    expect(resyncEvents[0].data).toMatchObject({ reason: "ttl_expired" });
  });

  it("handles server_draining by reconnecting with preserved Last-Event-ID", async () => {
    const seenCursors: Array<string | undefined> = [];
    let conn = 0;

    const { url } = await startTestServer((req, res) => {
      conn += 1;
      seenCursors.push(req.headers["last-event-id"] as string | undefined);
      res.writeHead(200, { "Content-Type": "text/event-stream" });

      if (conn === 1) {
        res.write(`id: ep5:7\nevent: live_worker.delta\ndata: {"type":"live_worker.delta","text":"hi"}\n\n`);
        res.write(`event: server_draining\ndata: {"reason":"restart","retry_ms":500}\n\n`);
      } else {
        res.write(`id: ep5:8\nevent: worktree_diff.updated\ndata: {"worktree_key":"wt_2","action":"updated","open_count":0}\n\n`);
      }
    });

    const events: DesktopRealtimeEvent[] = [];
    const client = new MainSseClient({
      getTarget: async () => ({ baseUrl: url }),
      backoffScheduleMs: [5000],
      onEvent: (ev) => events.push(ev),
    });

    client.start();

    await new Promise<void>((resolve, reject) => {
      const deadline = setTimeout(() => reject(new Error("Timed out waiting for draining reconnect")), 4000);
      const check = setInterval(() => {
        if (events.some((e) => e.type === "worktree_diff.updated")) {
          clearTimeout(deadline);
          clearInterval(check);
          resolve();
        }
      }, 20);
    });

    client.stop();

    expect(seenCursors[0]).toBeUndefined();
    expect(seenCursors[1]).toBe("ep5:7");
    expect(events.map((e) => e.type)).toEqual([
      "live_worker.delta",
      "server_draining",
      "worktree_diff.updated",
    ]);
  });
});

describe("streamOperatorReplyEvents", () => {
  it("streams answer.thinking, agent.tool.start, agent.tool, answer.delta, and answer.final", async () => {
    let receivedBody = "";
    let receivedAuth: string | undefined;

    const { url } = await startTestServer((req, res) => {
      receivedAuth = req.headers.authorization;
      req.on("data", (chunk) => {
        receivedBody += chunk;
      });
      req.on("end", () => {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write(`event: turn.started\ndata: {"can_stop":true,"can_steer":true}\n\n`);
        res.write(`event: answer.thinking\ndata: {"delta":"Checking repo state..."}\n\n`);
        res.write(
          `event: agent.tool.start\ndata: {"tool_use_id":"tu-1","name":"Bash","label":"Running tests"}\n\n`,
        );
        res.write(`event: agent.tool\ndata: {"name":"Bash","is_error":false}\n\n`);
        res.write(`event: answer.delta\ndata: {"text":"All green!"}\n\n`);
        res.write(`event: answer.final\ndata: {"text":"All green!","outcome":"ok"}\n\n`);
        res.end();
      });
    });

    const events: DesktopRealtimeEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      streamOperatorReplyEvents({
        baseUrl: url,
        correlationId: "corr-xyz",
        bearerToken: "op-token",
        onEvent: (ev) => events.push(ev),
        onError: reject,
        onEnd: resolve,
      });
    });

    expect(receivedAuth).toBe("Bearer op-token");
    expect(JSON.parse(receivedBody)).toEqual({ correlation_id: "corr-xyz" });
    expect(events.map((e) => e.type)).toEqual([
      "turn.started",
      "answer.thinking",
      "agent.tool.start",
      "agent.tool",
      "answer.delta",
      "answer.final",
    ]);
    expect(events[1].data).toEqual({ delta: "Checking repo state..." });
    expect(events[2].data).toEqual({
      tool_use_id: "tu-1",
      name: "Bash",
      label: "Running tests",
    });
  });

  it("forwards Last-Event-ID header without unsupported last_event_id body key when resuming reply_events", async () => {
    let receivedBody = "";
    let receivedLastEventId: string | undefined;

    const { url } = await startTestServer((req, res) => {
      receivedLastEventId = req.headers["last-event-id"] as string | undefined;
      req.on("data", (chunk) => {
        receivedBody += chunk;
      });
      req.on("end", () => {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write(`id: corr-xyz:4\nevent: answer.final\ndata: {"text":"Resumed!"}\n\n`);
        res.end();
      });
    });

    const events: DesktopRealtimeEvent[] = [];
    await new Promise<void>((resolve, reject) => {
      streamOperatorReplyEvents({
        baseUrl: url,
        correlationId: "corr-xyz",
        lastEventId: "corr-xyz:3",
        onEvent: (ev) => events.push(ev),
        onError: reject,
        onEnd: resolve,
      });
    });

    expect(receivedLastEventId).toBe("corr-xyz:3");
    expect(JSON.parse(receivedBody)).toEqual({
      correlation_id: "corr-xyz",
    });
    expect(events).toHaveLength(1);
    expect(events[0].id).toBe("corr-xyz:4");
  });
});

describe("SSE cursor, truncation, idle timeout, and coalesced refresh resilience", () => {
  async function waitFor(predicate: () => boolean, timeoutMs = 2000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (!predicate()) {
      if (Date.now() >= deadline) {
        throw new Error(`waitFor timed out after ${timeoutMs}ms`);
      }
      await new Promise((r) => setTimeout(r, 10));
    }
  }

  it("discards truncated EOF frames at id, data, or missing blank line without advancing lastEventId", () => {
    const parser1 = new SseFrameParser("ep1:1");
    expect(parser1.feed("id: ep1:2\n")).toEqual([]);
    expect(parser1.finish()).toEqual([]);
    expect(parser1.lastEventId).toBe("ep1:1");

    const parser2 = new SseFrameParser("ep1:1");
    expect(parser2.feed("id: ep1:2\nevent: task.changed\ndata: {\"partial\":")).toEqual([]);
    expect(parser2.finish()).toEqual([]);
    expect(parser2.lastEventId).toBe("ep1:1");

    const parser3 = new SseFrameParser("ep1:1");
    expect(parser3.feed("id: ep1:2\nevent: task.changed\ndata: {\"ok\":true}\n")).toEqual([]);
    expect(parser3.finish()).toEqual([]);
    expect(parser3.lastEventId).toBe("ep1:1");
  });

  it("does not advance Last-Event-ID on connected handshake before business frames arrive", async () => {
    const seenLastIds: Array<string | undefined> = [];
    let attempt = 0;

    const { url } = await startTestServer((req, res) => {
      attempt += 1;
      seenLastIds.push(req.headers["last-event-id"] as string | undefined);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      if (attempt === 1) {
        res.write(`id: ep1:10\nevent: task.changed\ndata: {"task_id":"t1"}\n\n`);
        res.end();
      } else if (attempt === 2) {
        res.write(`id: ep1:15\nevent: connected\ndata: {"event_id":"ep1:15"}\n\n`);
        res.end();
      } else {
        res.write(`id: ep1:11\nevent: task.changed\ndata: {"task_id":"t2"}\n\n`);
      }
    });

    const events: DesktopRealtimeEvent[] = [];
    const client = new MainSseClient({
      getTarget: async () => ({ baseUrl: url }),
      onEvent: (ev) => events.push(ev),
      backoffScheduleMs: [20, 20],
    });
    client.start();

    await waitFor(() => events.some((e) => e.id === "ep1:11"));
    client.stop();

    expect(seenLastIds[0]).toBeUndefined();
    expect(seenLastIds[1]).toBe("ep1:10");
    expect(seenLastIds[2]).toBe("ep1:10");
    expect(client.getLastEventId()).toBe("ep1:11");
  });

  it("rejects non-SSE content-type and triggers idle timeout reconnect when heartbeats stop", async () => {
    const connectionStates: boolean[] = [];
    let attempt = 0;

    const { url } = await startTestServer((_req, res) => {
      attempt += 1;
      if (attempt === 1) {
        res.writeHead(200, { "Content-Type": "text/html" });
        res.end("<html>login</html>");
        return;
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      if (attempt === 2) {
        res.flushHeaders();
        return;
      }
      res.write(`: ping\n\n`);
      res.write(`id: ep2:1\nevent: task.changed\ndata: {"ok":true}\n\n`);
    });

    const events: DesktopRealtimeEvent[] = [];
    const client = new MainSseClient({
      getTarget: async () => ({ baseUrl: url }),
      onEvent: (ev) => events.push(ev),
      onConnectionChange: (c) => connectionStates.push(c),
      backoffScheduleMs: [20, 20],
      idleTimeoutMs: 60,
    });
    client.start();

    await waitFor(() => events.some((e) => e.id === "ep2:1"), 2000);
    client.stop();

    expect(attempt).toBeGreaterThanOrEqual(3);
    expect(connectionStates).toContain(true);
    expect(connectionStates).toContain(false);
  });

  it("flushes CoalescedRefreshScheduler within maxWaitMs under continuous triggers plus trailing sync", async () => {
    let runCount = 0;
    const scheduler = new CoalescedRefreshScheduler({
      debounceMs: 40,
      maxWaitMs: 90,
      task: async () => {
        runCount += 1;
        await new Promise((r) => setTimeout(r, 20));
      },
    });

    const interval = setInterval(() => {
      scheduler.trigger();
    }, 15);

    await new Promise((r) => setTimeout(r, 140));
    clearInterval(interval);
    const countDuringBurst = runCount;
    expect(countDuringBurst).toBeGreaterThanOrEqual(1);

    await new Promise((r) => setTimeout(r, 100));
    scheduler.cancel();
    expect(runCount).toBeGreaterThanOrEqual(countDuringBurst + 1);
  });
});
