// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkRoomPanel } from "@/components/work-room-panel";
import type { RoomView, TaskDetail } from "@/lib/api";
import { createRealtimeHub } from "@/lib/realtime-hub";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRoomView(messages: RoomView["messages"]): RoomView {
  return {
    enabled: true,
    counts: {
      messages: messages.length,
      by_kind: {},
      questions: messages.filter((m) => m.kind === "question").length,
      unanswered: messages.filter((m) => m.kind === "question" && !m.answered).length,
    },
    by_step: {},
    seats: [
      { seat: "frontend_dev@s1", role: "frontend_dev", kind: "work", step: "s1", step_status: "running", presence: "online" },
      { seat: "security_reviewer@s1", role: "security_reviewer", kind: "review", step: "s1", step_status: "pending", presence: "planned" },
    ],
    messages,
    more: false,
    consults: { total: 0, answered: 0, by_reason: {}, cost_usd: 0, list: [] },
  };
}

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function setFieldValue(el: HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLTextAreaElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("WorkRoomPanel", () => {
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    host.remove();
    vi.restoreAllMocks();
  });

  it("renders role topology pills, live room messages, and posts operator directives", async () => {
    const messages: RoomView["messages"] = [
      {
        id: 1,
        from: "frontend_dev@s1",
        to: "all",
        kind: "interface",
        body: "API 返回字段已统一为 profile_id",
        cc_planner: false,
        answered: false,
        files: ["web/src/lib/api.ts"],
        at: "2026-12-15T05:00:00Z",
      },
      {
        id: 2,
        from: "frontend_dev@s1",
        to: ["planner"],
        kind: "question",
        body: "是否需要保留旧字段别名？",
        cc_planner: true,
        answered: false,
        at: "2026-12-15T05:01:00Z",
      },
    ];
    const postCalls: Record<string, unknown>[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/tasks/room_view")) {
        const after = Number(body.after || 0);
        const newer = messages.filter((m) => m.id > after);
        return new Response(JSON.stringify({ status: "ok", result: makeRoomView(newer) }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/room_post")) {
        postCalls.push(body);
        const created: RoomView["messages"][number] = {
          id: messages.length + 1,
          from: "operator",
          to: body.to,
          kind: body.kind,
          body: body.body,
          via: "looper",
          cc_planner: true,
          answered: false,
          at: "2026-12-15T05:02:00Z",
        };
        messages.push(created);
        return new Response(JSON.stringify({
          status: "ok",
          result: { id: created.id, message: created, delivery: [] },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const task: Pick<TaskDetail, "status" | "roles"> = {
      status: "running",
      roles: [
        { id: "backend_dev", kind: "work", version: 1, role_prompt: "", harness: null, profile: null, reason: "", created_at: "", via: "planner", template: null, items: [], versions: [], steps: [], stats: {} as never },
      ],
    };

    await act(async () => {
      root.render(<WorkRoomPanel taskId="task-room-1" task={task} />);
    });
    await settle();

    // Topology pills include Planner, active seats, and custom planned roles
    const topology = host.querySelector('[aria-label="活跃角色拓扑"]')!;
    expect(topology.textContent).toContain("Planner");
    expect(topology.textContent).toContain("frontend_dev@s1");
    expect(topology.textContent).toContain("security_reviewer@s1");
    expect(topology.textContent).toContain("backend_dev");

    // Live room messages rendered
    expect(host.textContent).toContain("API 返回字段已统一为 profile_id");
    expect(host.textContent).toContain("是否需要保留旧字段别名？");

    // Clicking a seat pill sets the directive target
    const seatPill = [...topology.querySelectorAll("button")].find((b) => b.textContent?.includes("frontend_dev@s1"))!;
    await act(async () => {
      seatPill.click();
    });
    const targetSelect = host.querySelector<HTMLSelectElement>('select[aria-label="指令目标角色"]')!;
    expect(targetSelect.value).toBe("frontend_dev@s1");

    // Post operator directive
    await act(async () => {
      setFieldValue(host.querySelector<HTMLTextAreaElement>('textarea[aria-label="协作室指令内容"]')!, "不需要旧别名，保持简洁");
    });
    const sendBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("发送指令"))!;
    await act(async () => {
      sendBtn.click();
    });
    await settle();

    expect(postCalls).toEqual([{
      task_id: "task-room-1",
      to: ["frontend_dev@s1"],
      kind: "announce",
      body: "不需要旧别名，保持简洁",
    }]);
    expect(host.textContent).toContain("不需要旧别名，保持简洁");
  });

  it("disables directive composer when task has ended", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({ status: "ok", result: makeRoomView([]) }), { status: 200 }),
    ));

    await act(async () => {
      root.render(<WorkRoomPanel taskId="task-done" task={{ status: "completed" }} />);
    });
    await settle();

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="协作室指令内容"]')!;
    expect(textarea.disabled).toBe(true);
    expect(host.textContent).toContain("任务已结束，协作室只读");
  });

  it("appends room.message SSE events directly with zero periodic polling while SSE is open", async () => {
    vi.useFakeTimers();
    let roomViewFetches = 0;
    const listeners = new Map<string, Set<EventListener>>();
    const mockEs = {
      addEventListener(type: string, cb: EventListener) {
        let set = listeners.get(type);
        if (!set) {
          set = new Set();
          listeners.set(type, set);
        }
        set.add(cb);
      },
      removeEventListener(type: string, cb: EventListener) {
        listeners.get(type)?.delete(cb);
      },
      close() {},
    };
    const emit = (type: string, data?: unknown) => {
      const ev = data === undefined ? new Event(type) : new MessageEvent(type, { data: JSON.stringify(data) });
      for (const cb of [...(listeners.get(type) ?? [])]) cb(ev);
    };

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/tasks/room_view")) {
        roomViewFetches += 1;
        return new Response(JSON.stringify({ status: "ok", result: makeRoomView([]) }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const hub = createRealtimeHub({
      eventSourceFactory: () => mockEs as unknown as EventSource,
    });

    await act(async () => {
      root.render(<WorkRoomPanel taskId="task-sse-room" task={{ status: "running" }} hub={hub} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    act(() => emit("open"));
    expect(roomViewFetches).toBe(1);

    // 30s passes while SSE is open -> zero polling fetches
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(roomViewFetches).toBe(1);

    // Full room.message payload appends immediately without extra HTTP round-trip
    act(() => {
      emit("room.message", {
        type: "room.message",
        task_id: "task-sse-room",
        message_id: 42,
        sender: "backend_dev@s1",
        kind: "info",
        body: "SSE endpoint ready",
        message: {
          id: 42,
          from: "backend_dev@s1",
          to: "all",
          kind: "info",
          body: "SSE endpoint ready",
          at: "2026-12-18T09:10:00Z",
          cc_planner: false,
          answered: false,
        },
        ts: "2026-12-18T09:10:00Z",
      });
    });

    expect(roomViewFetches).toBe(1);
    expect(host.textContent).toContain("SSE endpoint ready");

    hub.destroy();
    vi.useRealTimers();
  });
});
