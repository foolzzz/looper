import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import {
  buildBotMemoryRouteHash,
  buildBotMemoryStudioUrl,
  buildQuickAskBotLabel,
  createQuickAskManagerSession,
  fetchBotSessionsForQuickAsk,
  fetchSessionRoutingEvents,
  filterSessionsForBot,
  reassignSessionBot,
  rerouteSessionEvent,
  resolveQuickAskRouteCorrectionMode,
  type SessionRouteEventItem,
} from "./session-routing";

interface MockRequest {
  url: string;
  body: Record<string, unknown>;
}

const servers: http.Server[] = [];

async function startMockServer(
  handler: (req: MockRequest) => { status: number; body: Record<string, unknown> },
): Promise<{ baseUrl: string; requests: MockRequest[] }> {
  const requests: MockRequest[] = [];
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
      const entry: MockRequest = { url: req.url || "", body: parsed };
      requests.push(entry);
      const out = handler(entry);
      res.writeHead(out.status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(out.body));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  servers.push(server);
  const addr = server.address() as AddressInfo;
  return { baseUrl: `http://127.0.0.1:${addr.port}`, requests };
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("session-routing", () => {
  it("calls /api/v1/sessions/list and /api/v1/manager_sessions/create with exact closed schemas", async () => {
    const { baseUrl, requests } = await startMockServer((req) => {
      if (req.url === "/api/v1/sessions/list") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              items: [
                {
                  bot_id: "devbot",
                  bot_name: "DevBot",
                  session_key: "workspace:web:ws-10",
                  chat_session_id: "ws-10",
                  kind: "workspace",
                  channel: "web",
                  title: "Fix Desktop Tray",
                  project_id: "p-1",
                  project_name: "Looper",
                  runtime_state: "working",
                  status: "working",
                  legacy_task_id: null,
                  task_status: null,
                  primary_work_dir: "/tmp/repo",
                  worktree_path: "/tmp/repo-wt",
                  active_worker_count: 1,
                  total_worker_count: 2,
                  last_active_at: "2026-12-22T01:00:00Z",
                },
              ],
              next_cursor: null,
            },
          },
        };
      }
      if (req.url === "/api/v1/manager_sessions/create") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              key: "operator:web:op-1234567890abcdef1234567890abcdef",
              kind: "operator",
              name: String(req.body.name || ""),
              session_id: "op-1234567890abcdef1234567890abcdef",
              state: "active",
              created_at: "2026-12-22T01:01:00Z",
            },
          },
        };
      }
      return { status: 404, body: { status: "error", error: { message: "not found" } } };
    });

    const listRes = await fetchBotSessionsForQuickAsk({ baseUrl, botId: "devbot", limit: 20 });
    expect(listRes.supported).toBe(true);
    expect(listRes.items).toHaveLength(1);
    expect(listRes.items[0]).toMatchObject({
      botId: "devbot",
      sessionKey: "workspace:web:ws-10",
      projectName: "Looper",
      worktreePath: "/tmp/repo-wt",
    });
    expect(requests[0]).toEqual({
      url: "/api/v1/sessions/list",
      body: { lifecycle_state: "active", limit: 20, bot_id: "devbot" },
    });

    const createdDefault = await createQuickAskManagerSession({
      baseUrl,
      name: "Triage Build",
      managerId: "manager",
    });
    expect(createdDefault.sessionId).toBe("op-1234567890abcdef1234567890abcdef");
    expect(requests[1]).toEqual({
      url: "/api/v1/manager_sessions/create",
      body: { name: "Triage Build" },
    });

    const createdPeer = await createQuickAskManagerSession({
      baseUrl,
      name: "Peer Debug",
      managerId: "devbot",
    });
    expect(createdPeer.managerId).toBe("devbot");
    expect(requests[2]).toEqual({
      url: "/api/v1/manager_sessions/create",
      body: { name: "Peer Debug", manager_id: "devbot" },
    });
  });

  it("calls /api/v1/session_routing/events_list, reassign_bot, and reroute with exact schemas", async () => {
    const sampleEvent = {
      id: "rte-1",
      source_bot_id: "manager",
      source_session_key: "main",
      from_bot_id: "manager",
      to_bot_id: "opsbot",
      target_session_key: "workspace:web:ws-9",
      target_mode: "new_session",
      route_kind: "auto_route",
      confidence: 0.88,
      hop_depth: 1,
      project_id: "p-1",
      subject: "Investigate CPU spike",
      brief: "Check metrics",
      handoff_summary: null,
      state: "routed",
      rerouted_to_event_id: null,
      correlation_id: "corr-1",
      created_at: "2026-12-22T01:00:00Z",
      updated_at: "2026-12-22T01:00:05Z",
    };

    const { baseUrl, requests } = await startMockServer((req) => {
      if (req.url === "/api/v1/session_routing/events_list") {
        return { status: 200, body: { status: "ok", result: { events: [sampleEvent] } } };
      }
      if (req.url === "/api/v1/session_routing/reassign_bot") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              session: { bot_id: req.body.to_bot_id, session_key: req.body.session_key },
              route_event: { ...sampleEvent, id: "rte-2", route_kind: "reassigned", to_bot_id: req.body.to_bot_id },
              chat_session_id: "ws-9",
              handoff_brief: "Handed off",
              learning_tag: "routing_correction:opsbot->devbot",
            },
          },
        };
      }
      if (req.url === "/api/v1/session_routing/reroute") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              original_event: { ...sampleEvent, state: "rerouted" },
              new_event: {
                ...sampleEvent,
                id: "rte-3",
                route_kind: "manual_reroute",
                to_bot_id: req.body.to_bot_id,
                target_session_key: "workspace:web:ws-11",
              },
              target_session: { bot_id: req.body.to_bot_id, chat_session_id: "ws-11" },
              stopped_previous: true,
              learning_tag: "routing_correction:opsbot->devbot",
            },
          },
        };
      }
      return { status: 404, body: { status: "error" } };
    });

    const eventsRes = await fetchSessionRoutingEvents({
      baseUrl,
      botId: "opsbot",
      sessionKey: "workspace:web:ws-9",
      limit: 10,
    });
    expect(eventsRes.supported).toBe(true);
    expect(eventsRes.events).toHaveLength(1);
    expect(eventsRes.events[0].id).toBe("rte-1");
    expect(requests[0]).toEqual({
      url: "/api/v1/session_routing/events_list",
      body: { limit: 10, bot_id: "opsbot", session_key: "workspace:web:ws-9" },
    });

    const reassigned = await reassignSessionBot({
      baseUrl,
      fromBotId: "opsbot",
      sessionKey: "workspace:web:ws-9",
      toBotId: "devbot",
      handoffSummary: "Needs backend fix",
    });
    expect(reassigned.chatSessionId).toBe("ws-9");
    expect(reassigned.routeEvent.toBotId).toBe("devbot");
    expect(requests[1]).toEqual({
      url: "/api/v1/session_routing/reassign_bot",
      body: {
        from_bot_id: "opsbot",
        session_key: "workspace:web:ws-9",
        to_bot_id: "devbot",
        handoff_summary: "Needs backend fix",
      },
    });

    const rerouted = await rerouteSessionEvent({
      baseUrl,
      eventId: "rte-1",
      toBotId: "devbot",
      targetSessionKey: "new",
      handoffSummary: "Wrong specialist",
    });
    expect(rerouted.stoppedPrevious).toBe(true);
    expect(rerouted.newEvent.targetSessionKey).toBe("workspace:web:ws-11");
    expect(requests[2]).toEqual({
      url: "/api/v1/session_routing/reroute",
      body: {
        event_id: "rte-1",
        to_bot_id: "devbot",
        target_session_key: "new",
        handoff_summary: "Wrong specialist",
      },
    });

    await expect(
      reassignSessionBot({
        baseUrl,
        fromBotId: "devbot",
        sessionKey: "workspace:web:ws-9",
        toBotId: "devbot",
      }),
    ).rejects.toThrow(/differ/);
  });

  it("degrades gracefully on HTTP 404 for older servers", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 404,
      body: { status: "error", error: { message: "not found" } },
    }));

    expect(await fetchBotSessionsForQuickAsk({ baseUrl })).toEqual({ supported: false, items: [] });
    expect(await fetchSessionRoutingEvents({ baseUrl, botId: "manager" })).toEqual({
      supported: false,
      events: [],
    });
  });

  it("resolves Quick Ask Bot labels, session filters, and route-correction modes", () => {
    expect(buildQuickAskBotLabel("manager", "Manager", "zh")).toBe("秘书");
    expect(buildQuickAskBotLabel("manager", "管家", "en")).toBe("Secretary");
    expect(buildQuickAskBotLabel("devbot", "DevBot", "zh")).toBe("DevBot");

    const filtered = filterSessionsForBot(
      [
        { botId: "devbot", status: "archived", runtimeState: "idle", lastActiveAt: "2026-12-22T02:00:00Z" },
        { botId: "devbot", status: "idle", runtimeState: "idle", lastActiveAt: "2026-12-22T01:00:00Z" },
        { botId: "devbot", status: "working", runtimeState: "working", lastActiveAt: "2026-12-22T00:30:00Z" },
        { botId: "manager", status: "working", runtimeState: "needs_you", lastActiveAt: "2026-12-22T03:00:00Z" },
      ],
      "devbot",
    );
    expect(filtered.map((s) => s.runtimeState)).toEqual(["working", "idle"]);

    const bots = [
      { id: "manager", name: "Secretary" },
      { id: "devbot", name: "DevBot" },
      { id: "opsbot", name: "OpsBot" },
    ];
    const activeEv: SessionRouteEventItem = {
      id: "rte-1",
      sourceBotId: "manager",
      sourceSessionKey: "main",
      fromBotId: "manager",
      toBotId: "opsbot",
      targetSessionKey: "workspace:web:ws-9",
      targetMode: "new_session",
      routeKind: "auto_route",
      confidence: 0.8,
      hopDepth: 1,
      projectId: null,
      subject: "Fix build",
      brief: "Build red",
      handoffSummary: null,
      state: "routed",
      reroutedToEventId: null,
      correlationId: null,
      createdAt: null,
      updatedAt: null,
    };

    const rerouteMode = resolveQuickAskRouteCorrectionMode({
      botId: "opsbot",
      sessionKey: "workspace:web:ws-9",
      bots,
      events: [activeEv],
    });
    expect(rerouteMode.mode).toBe("reroute");
    expect(rerouteMode.canCorrect).toBe(true);
    expect(rerouteMode.candidateBots.map((b) => b.id)).toEqual(["manager", "devbot"]);

    const reassignMode = resolveQuickAskRouteCorrectionMode({
      botId: "devbot",
      sessionKey: "workspace:web:ws-2",
      bots,
      events: [],
    });
    expect(reassignMode.mode).toBe("reassign");
    expect(reassignMode.canCorrect).toBe(true);
    expect(reassignMode.candidateBots.map((b) => b.id)).toEqual(["manager", "opsbot"]);

    const mainOnly = resolveQuickAskRouteCorrectionMode({
      botId: "manager",
      sessionKey: "main",
      bots,
      events: [],
    });
    expect(mainOnly.mode).toBe("none");
    expect(mainOnly.canCorrect).toBe(false);
  });

  it("builds #employee Bot Memory Studio route hashes and validated full URLs", () => {
    expect(buildBotMemoryRouteHash()).toBe("#employee?tab=memory");
    expect(buildBotMemoryRouteHash({ botId: "manager" })).toBe("#employee?tab=memory");
    expect(buildBotMemoryRouteHash({ botId: "devbot" })).toBe("#employee?manager=devbot&tab=memory");
    expect(
      buildBotMemoryRouteHash({ botId: "devbot", docKey: "memory/release.md" }),
    ).toBe("#employee?manager=devbot&tab=memory&doc=memory%2Frelease.md");
    expect(buildBotMemoryRouteHash({ botId: "manager", tab: null })).toBe("#employee");
    expect(buildBotMemoryRouteHash({ botId: "opsbot", tab: null })).toBe("#employee?manager=opsbot");

    expect(buildBotMemoryStudioUrl("http://127.0.0.1:8767/#work", { botId: "devbot" })).toBe(
      "http://127.0.0.1:8767/#employee?manager=devbot&tab=memory",
    );
    expect(
      buildBotMemoryStudioUrl("https://looper.example.com/app/", {
        botId: "manager",
        docKey: "MEMORY.md",
      }),
    ).toBe("https://looper.example.com/app/#employee?tab=memory&doc=MEMORY.md");
    expect(buildBotMemoryStudioUrl("javascript:alert(1)", { botId: "devbot" })).toBeNull();
    expect(buildBotMemoryStudioUrl("not-a-url")).toBeNull();
  });
});
