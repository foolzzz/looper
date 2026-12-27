import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import {
  WorkItemConflictError,
  answerWorkItem,
  buildWorkItemRouteHash,
  cancelWorkItem,
  doneWorkItem,
  getWorkItem,
  listWorkItems,
  setWorkItemStatus,
} from "./work-items";

interface MockRequest {
  method: string;
  url: string;
  headers: http.IncomingHttpHeaders;
  body: Record<string, unknown>;
}

const servers: http.Server[] = [];

async function startMockServer(
  handler: (req: MockRequest) => { status: number; body: Record<string, unknown> | string },
): Promise<{ baseUrl: string; requests: MockRequest[] }> {
  const requests: MockRequest[] = [];
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
      const entry: MockRequest = {
        method: req.method || "",
        url: req.url || "",
        headers: req.headers,
        body: parsed,
      };
      requests.push(entry);
      const out = handler(entry);
      if (typeof out.body === "string") {
        res.writeHead(out.status, { "Content-Type": "text/plain" });
        res.end(out.body);
      } else {
        res.writeHead(out.status, { "Content-Type": "application/json" });
        res.end(JSON.stringify(out.body));
      }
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

const SAMPLE_WORK_ITEM = {
  item_id: "wi_a1b2c3d4e5f6",
  title: "CI failed twice on release PR",
  summary: "Unit tests failed on retry #2",
  status: "needs_you",
  priority: "high",
  manager_id: "manager",
  project_id: "proj-1",
  session_key: "workspace:manager:s1",
  worker_dispatch_id: "disp-1",
  source_kind: "watch_pr",
  source_ref: "w_123",
  asks: [
    {
      id: "q1",
      question: "How should we proceed with the failing PR?",
      options: [
        { key: "retry", label: "Retry fix", description: "Allow 1 more attempt" },
        { key: "takeover", label: "Take over manually", description: null },
      ],
      recommended_index: 0,
      multi_select: false,
      allow_free_text: true,
    },
  ],
  answers: [],
  needs_you_since: "2026-12-27T01:00:00Z",
  wake_source_kind: null,
  wake_source_id: null,
  wake_at: null,
  wake_reason: "",
  wake_fired_at: null,
  version: 2,
  created_by: "system",
  created_at: "2026-12-27T00:00:00Z",
  updated_at: "2026-12-27T01:00:00Z",
  closed_at: null,
};

const SAMPLE_EVENT = {
  event_id: 11,
  item_id: "wi_a1b2c3d4e5f6",
  event_type: "answered",
  actor_kind: "user",
  actor_id: "operator",
  via: "desktop",
  from_status: "needs_you",
  to_status: "in_progress",
  payload: {},
  created_at: "2026-12-27T01:05:00Z",
};

describe("work-items client", () => {
  it("invokes list/get/answer/set_status/done/cancel with exact schemas and auth headers", async () => {
    const { baseUrl, requests } = await startMockServer((req) => {
      if (req.url === "/api/v1/work_items/list") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              items: [SAMPLE_WORK_ITEM],
              total: 1,
              next_cursor: null,
            },
          },
        };
      }
      if (req.url === "/api/v1/work_items/get") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              item: SAMPLE_WORK_ITEM,
              events: [SAMPLE_EVENT],
              links: [
                {
                  link_id: 3,
                  item_id: "wi_a1b2c3d4e5f6",
                  target_kind: "pr",
                  target_ref: "foolzzz/looper#2662",
                  relation: "related",
                  metadata: {},
                  created_at: "2026-12-27T00:00:00Z",
                },
              ],
            },
          },
        };
      }
      if (req.url === "/api/v1/work_items/answer") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              item: { ...SAMPLE_WORK_ITEM, status: "in_progress", version: 3 },
              event: SAMPLE_EVENT,
              woke: true,
            },
          },
        };
      }
      if (req.url === "/api/v1/work_items/set_status") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              item: { ...SAMPLE_WORK_ITEM, status: "waiting", version: 4 },
              event: { ...SAMPLE_EVENT, event_type: "status_changed", to_status: "waiting" },
            },
          },
        };
      }
      if (req.url === "/api/v1/work_items/done") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              item: { ...SAMPLE_WORK_ITEM, status: "done", version: 5 },
              event: { ...SAMPLE_EVENT, event_type: "status_changed", to_status: "done" },
            },
          },
        };
      }
      if (req.url === "/api/v1/work_items/cancel") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              item: { ...SAMPLE_WORK_ITEM, status: "cancelled", version: 6 },
              event: { ...SAMPLE_EVENT, event_type: "status_changed", to_status: "cancelled" },
            },
          },
        };
      }
      return { status: 404, body: { detail: "Not Found" } };
    });

    const auth = { baseUrl, bearerToken: "tok-123" };

    const listed = await listWorkItems({ ...auth, needsYouOnly: true, limit: 10 });
    expect(listed.supported).toBe(true);
    expect(listed.total).toBe(1);
    expect(listed.items[0].itemId).toBe("wi_a1b2c3d4e5f6");
    expect(listed.items[0].asks[0].recommendedIndex).toBe(0);
    expect(buildWorkItemRouteHash(listed.items[0])).toBe("#work?work_item=wi_a1b2c3d4e5f6");

    const fetched = await getWorkItem({
      ...auth,
      itemId: "wi_a1b2c3d4e5f6",
      includeEvents: true,
      includeLinks: true,
    });
    expect(fetched.supported).toBe(true);
    expect(fetched.item?.version).toBe(2);
    expect(fetched.events).toHaveLength(1);
    expect(fetched.links[0].targetRef).toBe("foolzzz/looper#2662");

    const answered = await answerWorkItem({
      ...auth,
      itemId: "wi_a1b2c3d4e5f6",
      answers: [{ askId: "q1", selected: ["retry"] }],
      expectedVersion: 2,
    });
    expect(answered.supported).toBe(true);
    expect(answered.woke).toBe(true);
    expect(answered.item?.status).toBe("in_progress");
    expect(answered.item?.version).toBe(3);

    const moved = await setWorkItemStatus({
      ...auth,
      itemId: "wi_a1b2c3d4e5f6",
      status: "waiting",
      expectedVersion: 3,
      wakeSourceKind: "timer",
      wakeAt: "2026-12-28T00:00:00Z",
    });
    expect(moved.item?.status).toBe("waiting");

    const completed = await doneWorkItem({
      ...auth,
      itemId: "wi_a1b2c3d4e5f6",
      expectedVersion: 4,
      resolution: "Merged cleanly",
    });
    expect(completed.item?.status).toBe("done");

    const cancelled = await cancelWorkItem({
      ...auth,
      itemId: "wi_a1b2c3d4e5f6",
      expectedVersion: 5,
      reason: "Superseded",
    });
    expect(cancelled.item?.status).toBe("cancelled");

    expect(requests.map((r) => r.url)).toEqual([
      "/api/v1/work_items/list",
      "/api/v1/work_items/get",
      "/api/v1/work_items/answer",
      "/api/v1/work_items/set_status",
      "/api/v1/work_items/done",
      "/api/v1/work_items/cancel",
    ]);
    expect(requests[0].headers.authorization).toBe("Bearer tok-123");
    expect(requests[2].body).toEqual({
      item_id: "wi_a1b2c3d4e5f6",
      answers: [{ ask_id: "q1", selected: ["retry"] }],
      via: "desktop",
      expected_version: 2,
    });
  });

  it("throws structured WorkItemConflictError on HTTP 409 optimistic-lock mismatch", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 409,
      body: {
        status: "error",
        error: {
          code: "conflict",
          message: "Work item version mismatch",
          details: {
            reason: "version_mismatch",
            current_version: 7,
            state: "in_progress",
          },
        },
      },
    }));

    await expect(
      answerWorkItem({
        baseUrl,
        itemId: "wi_a1b2c3d4e5f6",
        answers: [{ askId: "q1", selected: ["retry"] }],
        expectedVersion: 2,
      }),
    ).rejects.toMatchObject({
      name: "WorkItemConflictError",
      statusCode: 409,
      code: "conflict",
      reason: "version_mismatch",
      currentVersion: 7,
      currentStatus: "in_progress",
    });

    try {
      await doneWorkItem({ baseUrl, itemId: "wi_a1b2c3d4e5f6", expectedVersion: 2 });
      expect.unreachable("Expected WorkItemConflictError");
    } catch (err) {
      expect(err).toBeInstanceOf(WorkItemConflictError);
    }
  });

  it("gracefully degrades with supported: false on 403 and 404 (older or feature-disabled server)", async () => {
    const { baseUrl: url404 } = await startMockServer(() => ({
      status: 404,
      body: { detail: "Not Found" },
    }));
    const { baseUrl: url403 } = await startMockServer(() => ({
      status: 403,
      body: {
        status: "error",
        error: { code: "forbidden", message: "Work items feature disabled" },
      },
    }));

    for (const baseUrl of [url404, url403]) {
      expect(await listWorkItems({ baseUrl })).toEqual({
        supported: false,
        items: [],
        total: 0,
        nextCursor: null,
      });
      expect(await getWorkItem({ baseUrl, itemId: "wi_1" })).toEqual({
        supported: false,
        item: null,
        events: [],
        links: [],
      });
      expect(
        await answerWorkItem({
          baseUrl,
          itemId: "wi_1",
          answers: [{ askId: "q1", selected: ["ok"] }],
        }),
      ).toEqual({
        supported: false,
        item: null,
        event: null,
        woke: false,
      });
      expect(await setWorkItemStatus({ baseUrl, itemId: "wi_1", status: "in_progress" })).toEqual({
        supported: false,
        item: null,
        event: null,
      });
      expect(await doneWorkItem({ baseUrl, itemId: "wi_1" })).toEqual({
        supported: false,
        item: null,
        event: null,
      });
      expect(await cancelWorkItem({ baseUrl, itemId: "wi_1" })).toEqual({
        supported: false,
        item: null,
        event: null,
      });
    }
  });
});
