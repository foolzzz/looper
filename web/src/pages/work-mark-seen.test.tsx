// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WorkPage } from "./work";

vi.mock("@/lib/use-projects", () => ({ useProjects: () => ({ projects: [{ project_id: "p", name: "Project" }] }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const calls: { path: string; body: Record<string, unknown> }[] = [];
const encoder = new TextEncoder();
let controllers: ReadableStreamDefaultController<Uint8Array>[] = [];
let visibility = "visible";
let taskStatus = "running";
let taskGroup = "in_progress";
let host: HTMLDivElement;
let root: Root;

function sseResponse() {
  const body = new ReadableStream<Uint8Array>({
    start(controller) { controllers.push(controller); },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

async function settle() {
  for (let i = 0; i < 20; i += 1) await act(async () => { await Promise.resolve(); });
}

async function openTask() {
  await act(async () => { root.render(<WorkPage sub="task/open" onNavigate={() => {}} />); });
  await settle();
  for (let i = 0; i < 10 && controllers.length === 0 && taskStatus !== "completed"; i += 1) await settle();
}

async function emit(seq: number) {
  const chunk = encoder.encode(`event: activity\ndata: ${JSON.stringify({
    seq, task_id: "open", kind: "note", summary: "n", created_at: "2026-12-02T00:00:00Z", worker: null,
  })}\n\n`);
  await act(async () => {
    for (const controller of controllers) {
      try { controller.enqueue(chunk); } catch { /* The follow stream has already closed. */ }
    }
  });
  await settle();
}

function seenBodies() {
  return calls.filter((call) => call.path.includes("mark_seen")).map((call) => call.body);
}

function activityReads() {
  return calls.filter((call) => call.path.includes("/tasks/activity") && !call.path.includes("activity_stream"));
}

beforeEach(() => {
  vi.useFakeTimers();
  calls.length = 0;
  controllers = [];
  visibility = "visible";
  taskStatus = "running";
  taskGroup = "in_progress";
  localStorage.clear();
  sessionStorage.clear();
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => visibility });
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    calls.push({ path: String(path), body });
    if (String(path).includes("activity_stream")) return sseResponse();
    let result: unknown = {};
    if (String(path).includes("work_list")) result = { items: [], schedules: [], next_cursor: null };
    if (String(path).includes("tasks/detail")) {
      result = {
        task_id: body.task_id, title: "Open", project_id: "p", project_name: "Project",
        status: taskStatus, group: taskGroup,
      };
    }
    if (String(path).includes("tasks/activity")) {
      result = { activity: [{ seq: 7, task_id: "open", kind: "note", summary: "n", created_at: "2026-12-02T00:00:00Z", worker: null }] };
    }
    if (String(path).includes("task_conversations")) result = { enabled: false };
    if (String(path).includes("tasks/conversation") || String(path).includes("operator_chat")) result = { rows: [], has_more: false };
    const status = init?.method === "GET" ? 405 : 200;
    return new Response(JSON.stringify({ status: "ok", result }), { status, headers: { "Content-Type": "application/json" } });
  }));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("does not ask again when no newer activity arrives", async () => {
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  const reads = activityReads().length;
  const streams = calls.filter((call) => call.path.includes("activity_stream")).length;
  expect(streams).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  expect(activityReads().length).toBe(reads);
  expect(calls.filter((call) => call.path.includes("activity_stream")).length).toBe(streams);
});

it("marks one seq for a burst inside 5 seconds", async () => {
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await emit(8);
  await emit(9);
  await emit(10);
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(4500); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 10 }]);
});

it("does not mark activity that arrives while the page is hidden", async () => {
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await emit(8);
  visibility = "hidden";
  await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
  await emit(9);
  await emit(10);
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
});

it("does not mark activity after the task has ended", async () => {
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await emit(8);
  taskStatus = "completed";
  taskGroup = "completed";
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  await settle();
  const seen = seenBodies().length;
  const reads = activityReads().length;
  await emit(11);
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  await settle();
  expect(seenBodies()).toHaveLength(seen);
  expect(activityReads().length).toBe(reads);
});

it("does not follow an already ended task", async () => {
  taskStatus = "completed";
  taskGroup = "completed";
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  expect(calls.some((call) => call.path.includes("activity_stream"))).toBe(false);
  const reads = activityReads().length;
  await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  expect(activityReads().length).toBe(reads);
  expect(calls.some((call) => call.path.includes("activity_stream"))).toBe(false);
});

it("follows a waiting task from its own stream and still marks the burst once", async () => {
  taskStatus = "waiting";
  taskGroup = "ready";
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  expect(calls.filter((call) => call.path.includes("activity_stream"))).toHaveLength(1);
  await emit(8);
  await emit(12);
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(4500); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 12 }]);
});

it("blocks auto-ack when window lacks focus and flushes once focused and interacted", async () => {
  let focused = true;
  vi.spyOn(document, "hasFocus").mockImplementation(() => focused);

  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);

  // Window loses focus -> new activity must remain unread (no mark_seen call).
  focused = false;
  await emit(14);
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);

  // User refocuses window -> deferred seq=14 is acknowledged.
  focused = true;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 14 }]);
});

it("blocks auto-ack when browser user is idle beyond threshold until pointer/key interaction", async () => {
  await openTask();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);

  // Advance clock past the 180s browser idle threshold with zero user input.
  await act(async () => { await vi.advanceTimersByTimeAsync(185_000); });
  await emit(19);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);

  // User returns and presses a key -> deferred seq=19 is now marked seen.
  await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Shift" })); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 19 }]);
});

it("blocks auto-ack when Electron desktop bridge reports operator is away until return", async () => {
  let presenceCb: ((snap: { idleSeconds: number; away: boolean; active: boolean }) => void) | null = null;
  (window as unknown as { looperDesktop?: unknown }).looperDesktop = {
    isDesktop: true,
    getContext: vi.fn(),
    listApps: vi.fn(),
    openPath: vi.fn(),
    getPresence: vi.fn().mockResolvedValue({ idleSeconds: 240, away: true, active: false }),
    onPresenceChange: vi.fn((cb) => {
      presenceCb = cb;
      return () => { presenceCb = null; };
    }),
  };

  try {
    await openTask();
    // Initial desktop presence reported away:true -> initial seq=7 stays pending until user returns!
    await emit(25);
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    await settle();
    expect(seenBodies()).toEqual([]);

    // Desktop reports operator returned (away: false) -> flushes latest pending seq=25.
    await act(async () => {
      presenceCb?.({ idleSeconds: 0, away: false, active: true });
    });
    await settle();
    expect(seenBodies()).toEqual([{ task_id: "open", seq: 25 }]);
  } finally {
    delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  }
});
