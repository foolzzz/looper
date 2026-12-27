import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import {
  type DesktopRealtimeEvent,
  MainSseClient,
  SSE_BACKOFF_SCHEDULE_MS,
  SseFrameParser,
  buildSseStreamUrl,
  computeSseBackoffMs,
  isFleetPulseTopic,
  parseAutomationRunUpdatedEvent,
  parseContractGateBlockedEvent,
  parseWorkItemNeedsYouEvent,
  parseWorkItemUpdatedEvent,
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
    expect(shouldRefreshTrayForEvent("live_worker.delta")).toBe(false);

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
    ]) {
      expect(shouldRefreshTrayForEvent(topic)).toBe(true);
      expect(shouldForwardEventToRenderers(topic)).toBe(true);
    }
    expect(isFleetPulseTopic("work_item.updated")).toBe(true);
    expect(isFleetPulseTopic("work_item.needs_you")).toBe(true);
    expect(isFleetPulseTopic("contract_gate.blocked")).toBe(true);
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
});
