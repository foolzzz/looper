import http from "node:http";
import type { IpcMainInvokeEvent, WebContents } from "electron";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  closeBotMailThread,
  fetchBotCollabSummary,
  getBotGroupRoom,
  getBotMailThread,
  listBotGroupRooms,
  listBotMailDirectory,
  listBotMailThreads,
  postBotGroupRoomMessage,
  registerBotCollabIpc,
  replyBotMail,
  sendBotMail,
  summarizeBotMailThreads,
} from "./ipc-bot-collab";

const servers: http.Server[] = [];

async function startMockServer(
  handler: (req: { path: string; body: Record<string, unknown>; auth?: string }) => {
    status: number;
    payload: Record<string, unknown>;
  },
): Promise<{ baseUrl: string }> {
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => {
      raw += chunk;
    });
    req.on("end", () => {
      let parsedBody: Record<string, unknown> = {};
      try {
        parsedBody = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
      } catch {
        parsedBody = {};
      }
      const result = handler({
        path: req.url || "",
        body: parsedBody,
        auth: req.headers.authorization,
      });
      res.writeHead(result.status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(result.payload));
    });
  });
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen address");
  }
  return { baseUrl: `http://127.0.0.1:${addr.port}` };
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("ipc-bot-collab client helpers", () => {
  it("fetches summary, threads, rooms, and computes counts when enabled", async () => {
    const { baseUrl } = await startMockServer(({ path, auth }) => {
      expect(auth).toBe("Bearer tok-123");
      if (path === "/api/v1/bot_mail/settings/get") {
        return { status: 200, payload: { status: "ok", result: { enabled: true, max_hops: 3 } } };
      }
      if (path === "/api/v1/bot_rooms/settings/get") {
        return {
          status: 200,
          payload: {
            status: "ok",
            result: { enabled: true, default_max_wakes_per_message: 2, default_max_auto_rounds: 6 },
          },
        };
      }
      if (path === "/api/v1/bot_mail/threads/list") {
        return {
          status: 200,
          payload: {
            status: "ok",
            result: {
              threads: [
                {
                  thread_id: "bmt_q1",
                  subject: "Check schema",
                  kind: "question",
                  status: "open",
                  initiator_bot_id: "bot-a",
                  current_owner_bot_id: "bot-a",
                  hop_count: 1,
                  max_hops: 3,
                  updated_at: "2026-12-29T10:00:00Z",
                },
                {
                  thread_id: "bmt_h1",
                  subject: "Take over release",
                  kind: "handoff",
                  status: "open",
                  initiator_bot_id: "bot-a",
                  current_owner_bot_id: "bot-b",
                  work_item_id: "wi_1",
                  hop_count: 1,
                  max_hops: 3,
                  updated_at: "2026-12-29T10:05:00Z",
                },
                {
                  thread_id: "bmt_cb1",
                  subject: "Looping thread",
                  kind: "question",
                  status: "circuit_broken",
                  initiator_bot_id: "bot-a",
                  current_owner_bot_id: "bot-b",
                  hop_count: 3,
                  max_hops: 3,
                  circuit_break_reason: "hop_limit_reached",
                  updated_at: "2026-12-29T09:50:00Z",
                },
                {
                  thread_id: "bmt_closed",
                  subject: "Already closed",
                  kind: "question",
                  status: "closed",
                  initiator_bot_id: "bot-a",
                  current_owner_bot_id: "bot-a",
                  hop_count: 2,
                  max_hops: 3,
                  updated_at: "2026-12-29T09:00:00Z",
                },
              ],
              next_cursor: null,
            },
          },
        };
      }
      if (path === "/api/v1/bot_rooms/list") {
        return {
          status: 200,
          payload: {
            status: "ok",
            result: {
              rooms: [
                {
                  room_id: "bgr_1",
                  name: "release-war-room",
                  topic: "v2.19 release",
                  status: "active",
                  max_wakes_per_message: 2,
                  max_auto_rounds: 6,
                  auto_round_count: 1,
                },
              ],
            },
          },
        };
      }
      return { status: 404, payload: { status: "error", error: { code: "NOT_FOUND" } } };
    });

    const summary = await fetchBotCollabSummary({ baseUrl, bearerToken: "tok-123" });
    expect(summary.ok).toBe(true);
    expect(summary.mailSupported).toBe(true);
    expect(summary.mailEnabled).toBe(true);
    expect(summary.roomsSupported).toBe(true);
    expect(summary.roomsEnabled).toBe(true);
    expect(summary.openMailCount).toBe(3);
    expect(summary.pendingHandoffCount).toBe(1);
    expect(summary.circuitBrokenCount).toBe(1);
    // Circuit-broken threads sort first, then handoff, then question
    expect(summary.threads.map((t) => t.threadId)).toEqual(["bmt_cb1", "bmt_h1", "bmt_q1"]);
    expect(summary.rooms).toHaveLength(1);
    expect(summary.rooms[0].name).toBe("release-war-room");
  });

  it("gracefully degrades on 404 (older server) without throwing", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 404,
      payload: { status: "error", error: { code: "NOT_FOUND", message: "Unknown route" } },
    }));

    const summary = await fetchBotCollabSummary({ baseUrl });
    expect(summary.ok).toBe(true);
    expect(summary.mailSupported).toBe(false);
    expect(summary.mailEnabled).toBe(false);
    expect(summary.roomsSupported).toBe(false);
    expect(summary.roomsEnabled).toBe(false);
    expect(summary.openMailCount).toBe(0);
    expect(summary.threads).toEqual([]);
    expect(summary.rooms).toEqual([]);

    const threadsRes = await listBotMailThreads({ baseUrl });
    expect(threadsRes.ok).toBe(true);
    expect(threadsRes.supported).toBe(false);
    expect(threadsRes.threads).toEqual([]);

    const roomsRes = await listBotGroupRooms({ baseUrl });
    expect(roomsRes.ok).toBe(true);
    expect(roomsRes.supported).toBe(false);
    expect(roomsRes.rooms).toEqual([]);
  });

  it("gracefully degrades on 403 feature_disabled without throwing", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 403,
      payload: {
        status: "error",
        error: {
          code: "FORBIDDEN",
          reason: "feature_disabled",
          message: "Bot collaboration is disabled",
        },
      },
    }));

    const summary = await fetchBotCollabSummary({ baseUrl });
    expect(summary.ok).toBe(true);
    expect(summary.mailSupported).toBe(true);
    expect(summary.mailEnabled).toBe(false);
    expect(summary.roomsSupported).toBe(true);
    expect(summary.roomsEnabled).toBe(false);
    expect(summary.threads).toEqual([]);
    expect(summary.rooms).toEqual([]);

    const dirRes = await listBotMailDirectory({ baseUrl });
    expect(dirRes.ok).toBe(true);
    expect(dirRes.supported).toBe(true);
    expect(dirRes.enabled).toBe(false);
    expect(dirRes.bots).toEqual([]);
  });

  it("supports reading, sending, replying, closing Bot Mail and posting to Bot Group Rooms", async () => {
    const seenCalls: Array<{ path: string; body: Record<string, unknown> }> = [];
    const { baseUrl } = await startMockServer(({ path, body }) => {
      seenCalls.push({ path, body });
      switch (path) {
        case "/api/v1/bot_mail/directory":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                bots: [
                  {
                    id: "bot-architect",
                    name: "Architect",
                    description: "System design",
                    scope: "global",
                    aliases: ["arch"],
                  },
                ],
                total: 1,
              },
            },
          };
        case "/api/v1/bot_mail/threads/get":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                thread: {
                  thread_id: "bmt_1",
                  subject: "API review",
                  kind: "question",
                  status: "open",
                  initiator_bot_id: "manager",
                  current_owner_bot_id: "manager",
                  hop_count: 1,
                  max_hops: 3,
                },
                messages: [
                  {
                    message_id: "bmm_1",
                    thread_id: "bmt_1",
                    from_bot_id: "manager",
                    to_bot_id: "bot-architect",
                    message_kind: "question",
                    body: "Please check contract",
                    hop_no: 1,
                    wakes_target: true,
                  },
                ],
              },
            },
          };
        case "/api/v1/bot_mail/send":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                thread: {
                  thread_id: "bmt_2",
                  subject: "Need design input",
                  kind: "question",
                  status: "open",
                  initiator_bot_id: "manager",
                  current_owner_bot_id: "manager",
                  hop_count: 1,
                  max_hops: 3,
                },
                message: {
                  message_id: "bmm_2",
                  thread_id: "bmt_2",
                  from_bot_id: "manager",
                  to_bot_id: "bot-architect",
                  message_kind: "question",
                  body: "Thoughts on v2.19?",
                  hop_no: 1,
                  wakes_target: true,
                },
                deduplicated: false,
              },
            },
          };
        case "/api/v1/bot_mail/reply":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                thread: {
                  thread_id: "bmt_2",
                  subject: "Need design input",
                  kind: "question",
                  status: "answered",
                  initiator_bot_id: "manager",
                  current_owner_bot_id: "manager",
                  hop_count: 2,
                  max_hops: 3,
                },
                message: {
                  message_id: "bmm_3",
                  thread_id: "bmt_2",
                  from_bot_id: "bot-architect",
                  to_bot_id: "manager",
                  message_kind: "reply",
                  body: "Looks good",
                  hop_no: 2,
                  wakes_target: true,
                },
                deduplicated: false,
              },
            },
          };
        case "/api/v1/bot_mail/threads/close":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                thread: {
                  thread_id: "bmt_2",
                  subject: "Need design input",
                  kind: "question",
                  status: "closed",
                  initiator_bot_id: "manager",
                  current_owner_bot_id: "manager",
                  hop_count: 2,
                  max_hops: 3,
                },
              },
            },
          };
        case "/api/v1/bot_rooms/get":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                room: {
                  room_id: "bgr_1",
                  name: "arch-sync",
                  topic: "Design",
                  status: "active",
                  max_wakes_per_message: 2,
                  max_auto_rounds: 6,
                  auto_round_count: 0,
                },
                members: [
                  {
                    room_id: "bgr_1",
                    bot_id: "bot-architect",
                    name: "Architect",
                    role: "coordinator",
                    muted: false,
                    enabled: true,
                  },
                ],
                messages: [
                  {
                    message_id: "bgrm_1",
                    room_id: "bgr_1",
                    sender_kind: "operator",
                    sender_id: "operator",
                    body: "@bot-architect ready?",
                    mentions: ["bot-architect"],
                    woken_bots: ["bot-architect"],
                    suppressed_bots: [],
                    round_no: 1,
                  },
                ],
              },
            },
          };
        case "/api/v1/bot_rooms/post":
          return {
            status: 200,
            payload: {
              status: "ok",
              result: {
                message: {
                  message_id: "bgrm_2",
                  room_id: "bgr_1",
                  sender_kind: "operator",
                  sender_id: "operator",
                  body: "@bot-architect @bot-reviewer @bot-qa please check",
                  mentions: ["bot-architect", "bot-reviewer", "bot-qa"],
                  woken_bots: ["bot-architect", "bot-reviewer"],
                  suppressed_bots: ["bot-qa"],
                  wake_suppressed_reason: "fanout_capped",
                  round_no: 1,
                },
                woken_bots: ["bot-architect", "bot-reviewer"],
                suppressed_bots: ["bot-qa"],
              },
            },
          };
        default:
          return { status: 404, payload: { status: "error" } };
      }
    });

    const dir = await listBotMailDirectory({ baseUrl }, { query: "arch" });
    expect(dir.ok).toBe(true);
    expect(dir.bots[0].id).toBe("bot-architect");

    const thread = await getBotMailThread({ baseUrl }, { threadId: "bmt_1" });
    expect(thread.ok).toBe(true);
    expect(thread.messages).toHaveLength(1);

    const sent = await sendBotMail(
      { baseUrl },
      {
        fromBotId: "manager",
        toBotId: "bot-architect",
        kind: "question",
        subject: "Need design input",
        body: "Thoughts on v2.19?",
      },
    );
    expect(sent.ok).toBe(true);
    expect(sent.thread?.threadId).toBe("bmt_2");

    const replied = await replyBotMail(
      { baseUrl },
      { messageId: "bmm_2", fromBotId: "bot-architect", body: "Looks good" },
    );
    expect(replied.ok).toBe(true);
    expect(replied.thread?.status).toBe("answered");

    const closed = await closeBotMailThread({ baseUrl }, { threadId: "bmt_2", reason: "done" });
    expect(closed.ok).toBe(true);
    expect(closed.thread?.status).toBe("closed");

    const room = await getBotGroupRoom({ baseUrl }, { roomId: "bgr_1", limit: 10 });
    expect(room.ok).toBe(true);
    expect(room.members).toHaveLength(1);
    expect(room.messages).toHaveLength(1);

    const posted = await postBotGroupRoomMessage(
      { baseUrl },
      { roomId: "bgr_1", body: "@bot-architect @bot-reviewer @bot-qa please check" },
    );
    expect(posted.ok).toBe(true);
    expect(posted.wokenBots).toEqual(["bot-architect", "bot-reviewer"]);
    expect(posted.suppressedBots).toEqual(["bot-qa"]);
    expect(seenCalls.map((c) => c.path)).toEqual([
      "/api/v1/bot_mail/directory",
      "/api/v1/bot_mail/threads/get",
      "/api/v1/bot_mail/send",
      "/api/v1/bot_mail/reply",
      "/api/v1/bot_mail/threads/close",
      "/api/v1/bot_rooms/get",
      "/api/v1/bot_rooms/post",
    ]);
  });

  it("returns structured error payloads on 400/409 without throwing", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 400,
      payload: {
        status: "error",
        error: {
          code: "INVALID",
          reason: "status_never_mailed_use_work_item",
          message: "Status updates must be written to Work Items",
        },
      },
    }));

    const res = await sendBotMail(
      { baseUrl },
      {
        fromBotId: "manager",
        toBotId: "bot-a",
        kind: "question",
        subject: "Test",
        body: "Body",
      },
    );
    expect(res.ok).toBe(false);
    expect(res.errorCode).toBe("INVALID");
    expect(res.reason).toBe("status_never_mailed_use_work_item");
  });
});

describe("registerBotCollabIpc", () => {
  it("registers all channels, enforces trusted sender, and triggers onSummaryUpdated", async () => {
    const { baseUrl } = await startMockServer(({ path }) => {
      if (path === "/api/v1/bot_mail/settings/get") {
        return { status: 200, payload: { status: "ok", result: { enabled: true, max_hops: 3 } } };
      }
      if (path === "/api/v1/bot_rooms/settings/get") {
        return { status: 200, payload: { status: "ok", result: { enabled: false } } };
      }
      if (path === "/api/v1/bot_mail/threads/list") {
        return { status: 200, payload: { status: "ok", result: { threads: [], next_cursor: null } } };
      }
      return { status: 404, payload: { status: "error" } };
    });

    const handlers = new Map<
      string,
      (event: IpcMainInvokeEvent, ...args: unknown[]) => Promise<unknown>
    >();
    const onSummaryUpdated = vi.fn();
    const trustedSender = { id: 1 } as unknown as WebContents;
    const untrustedSender = { id: 2 } as unknown as WebContents;

    registerBotCollabIpc({
      ipcMain: {
        handle: (channel, listener) => {
          handlers.set(
            channel,
            listener as (event: IpcMainInvokeEvent, ...args: unknown[]) => Promise<unknown>,
          );
        },
      },
      isTrustedShellSender: (sender) => sender === trustedSender,
      getActiveServerAuthParams: async () => ({ baseUrl }),
      onSummaryUpdated,
    });

    expect([...handlers.keys()].sort()).toEqual([
      "botCollab:closeThread",
      "botCollab:directory",
      "botCollab:getRoom",
      "botCollab:getThread",
      "botCollab:listRooms",
      "botCollab:listThreads",
      "botCollab:postRoom",
      "botCollab:replyMail",
      "botCollab:sendMail",
      "botCollab:summary",
    ]);

    const summaryHandler = handlers.get("botCollab:summary")!;
    await expect(
      summaryHandler({ sender: untrustedSender } as unknown as IpcMainInvokeEvent, {}),
    ).rejects.toThrow("Unauthorized sender for botCollab:summary");

    const res = (await summaryHandler(
      { sender: trustedSender } as unknown as IpcMainInvokeEvent,
      {},
    )) as { ok: boolean; mailEnabled: boolean; roomsEnabled: boolean };
    expect(res.ok).toBe(true);
    expect(res.mailEnabled).toBe(true);
    expect(res.roomsEnabled).toBe(false);
    expect(onSummaryUpdated).toHaveBeenCalledTimes(1);
  });

  it("summarizes active threads cleanly with summarizeBotMailThreads", () => {
    const stats = summarizeBotMailThreads([
      {
        threadId: "bmt_1",
        subject: "Q",
        kind: "question",
        status: "answered",
        initiatorBotId: "a",
        currentOwnerBotId: "a",
        workItemId: null,
        targetHostId: null,
        hopCount: 2,
        maxHops: 3,
        circuitBreakReason: null,
        createdAt: null,
        updatedAt: "2026-12-29T10:00:00Z",
        closedAt: null,
      },
      {
        threadId: "bmt_2",
        subject: "H",
        kind: "handoff",
        status: "open",
        initiatorBotId: "a",
        currentOwnerBotId: "b",
        workItemId: "wi_1",
        targetHostId: null,
        hopCount: 1,
        maxHops: 3,
        circuitBreakReason: null,
        createdAt: null,
        updatedAt: "2026-12-29T10:01:00Z",
        closedAt: null,
      },
    ]);
    expect(stats.openMailCount).toBe(1);
    expect(stats.pendingHandoffCount).toBe(1);
    expect(stats.circuitBrokenCount).toBe(0);
    expect(stats.activeThreads.map((t) => t.threadId)).toEqual(["bmt_2"]);
  });
});
