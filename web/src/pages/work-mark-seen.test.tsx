// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WorkPage } from "./work";

vi.mock("@/lib/use-projects", () => ({ useProjects: () => ({ projects: [{ project_id: "p", name: "Project" }] }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const calls: { path: string; body: Record<string, unknown> }[] = [];
let seq = 7;
let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 12; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  vi.useFakeTimers();
  seq = 7;
  calls.length = 0;
  localStorage.clear();
  sessionStorage.clear();
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    calls.push({ path: String(path), body });
    let result: unknown = {};
    if (String(path).includes("work_list")) result = { items: [], schedules: [], next_cursor: null };
    if (String(path).includes("tasks/detail")) {
      result = { task_id: body.task_id, title: "Open", project_id: "p", project_name: "Project", status: "running" };
    }
    if (String(path).includes("tasks/activity")) result = { activity: [{ seq }] };
    if (String(path).includes("task_conversations")) result = { enabled: false };
    const status = init?.method === "GET" ? 405 : 200;
    return new Response(JSON.stringify({ status: "ok", result }), { status });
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

function seenBodies() {
  return calls.filter((call) => call.path.includes("mark_seen")).map((call) => call.body);
}

it("marks a newer activity seen again, and not more than once every 5 seconds", async () => {
  await act(async () => { root.render(<WorkPage sub="task/open" onNavigate={() => {}} />); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  seq = 9;
  await act(async () => { await vi.advanceTimersByTimeAsync(4999); });
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 9 }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  await settle();
  expect(seenBodies()).toEqual([{ task_id: "open", seq: 7 }, { task_id: "open", seq: 9 }]);
  seq = 11;
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  await settle();
  expect(seenBodies()).toEqual([
    { task_id: "open", seq: 7 },
    { task_id: "open", seq: 9 },
    { task_id: "open", seq: 11 },
  ]);
});
