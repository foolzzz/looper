// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GatesPage } from "@/pages/gates";
import { fetchGates, fetchProjectsList, postGateMessage, type GateList, type GateListRow, type UserGate } from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn(), fetchProjectsList: vi.fn(), postGateMessage: vi.fn(),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const gate = (step: string, extra: Partial<UserGate> = {}): UserGate => ({
  step, step_id: step, state: "open", topic: `Topic ${step}`, findings: "", summary: null, resolution: "",
  agenda: [{ id: "q1", question: `Question ${step}`, options: [], status: "open", answer: "" }],
  ended_by_user: false, plan_change: null, depends_on: [], waiting_on: "user", not_delivered: 0,
  retry_at: null, turns: 0, reminders: 0, opened_at: "2026-10-20T10:00:00Z", first_reply_at: null,
  closed_at: null, channel_posts: null, ...extra,
});
const row = (id: string, g: UserGate, group: GateListRow["task"]["group"] = "needs_you"): GateListRow => ({
  task: { task_id: id, name: `Task ${id}`, status: "waiting_user", group, project_id: "p1", project_name: "P" },
  gate: g, agenda_open: 1, last_message: { role: "user", author: null, via: "", created_at: "2026-10-20T10:07:00Z" },
});
const list = (gates: GateListRow[], extra: Partial<GateList> = {}): GateList => ({
  gates, total: gates.length, limit: 50, offset: 0, next_cursor: null, has_more: false,
  counts: { open: 3, waiting_user: 2, waiting_planner: 1, closed: 4, all: 7 }, ...extra,
});

describe("GatesPage", () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.useFakeTimers();
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    vi.setSystemTime(new Date("2026-10-20T10:12:00Z"));
    vi.resetAllMocks();
    vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [], projects_root: "" });
    vi.mocked(fetchGates).mockResolvedValue(list([]));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.clear();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
  const show = async (query = "", onQuery = vi.fn()) => {
    await act(async () => root.render(<GatesPage query={query} onQuery={onQuery} />));
    return onQuery;
  };
  const button = (text: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.startsWith(text))!;
  const click = async (el: Element) => { await act(async () => { el.dispatchEvent(new MouseEvent("click", { bubbles: true })); }); };

  it("pauses gate and project reads while hidden and resumes once", async () => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    await show();
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(fetchGates).not.toHaveBeenCalled();
    expect(fetchProjectsList).not.toHaveBeenCalled();
    await act(async () => {
      Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(fetchGates).toHaveBeenCalledTimes(1);
    expect(fetchProjectsList).toHaveBeenCalledTimes(1);
  });

  it("gives the header and every row the same fixed columns, so they line up", async () => {
    vi.mocked(fetchGates).mockResolvedValue(list([
      row("t1", gate("g1")), row("t2", gate("g2", { state: "passed", waiting_on: null, closed_at: "2026-10-20T10:10:00Z" }), "completed"),
    ]));
    await show();
    const grids = [...container.querySelectorAll("[class*='xl:grid-cols-']")];
    expect(grids).toHaveLength(3);
    const columns = grids.map((g) => g.className.match(/xl:grid-cols-\[[^\]]+\]/)![0]);
    expect(new Set(columns).size).toBe(1);
    expect(columns[0]).not.toMatch(/auto|max-content|min-content/);
  });

  it("lists the open gates with the counts", async () => {
    vi.mocked(fetchGates).mockResolvedValue(list([row("t1", gate("g1"))]));
    await show();
    expect(fetchGates).toHaveBeenCalledWith(expect.objectContaining({ state: "open" }));
    expect(container.querySelector("a[href='#tasks/t1']")?.textContent).toBe("Task t1");
    const text = container.textContent!;
    expect(text).toContain("Topic g1");
    expect(text).toContain("Waiting for you");
    expect(text).toContain("1 open question");
    expect(text).toContain("You · 5 min");
    expect(container.querySelector("h1")?.textContent).toBe("User Gates");
    expect(text).toContain("3 open · 2 waiting for you");
  });

  it("filters through the query", async () => {
    const onQuery = await show();
    await click(button("Closed"));
    expect(onQuery).toHaveBeenCalledWith("state=closed");
    await show("state=closed");
    expect(fetchGates).toHaveBeenLastCalledWith(expect.objectContaining({ state: "closed" }));
    expect(container.querySelector("[role=switch]")).toBeNull();
    await show("waiting=user");
    expect(fetchGates).toHaveBeenLastCalledWith(expect.objectContaining({ state: "open", waitingOn: "user" }));
  });

  it("says what is empty, loading and failing", async () => {
    let resolve!: (l: GateList) => void;
    vi.mocked(fetchGates).mockReturnValueOnce(new Promise((r) => { resolve = r; }));
    await show();
    expect(container.textContent).toContain("Loading gates…");
    await act(async () => resolve(list([])));
    expect(container.textContent).toContain("No gate waits for an answer.");
    await show("waiting=user");
    expect(container.textContent).toContain("No gate waits for you.");
    await show("state=closed");
    expect(container.textContent).toContain("No gate has closed yet.");
    await show("state=all");
    expect(container.textContent).toContain("No task has opened a gate yet.");

    vi.mocked(fetchGates).mockResolvedValueOnce(list([row("t1", gate("g1"))]));
    await show("");
    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("boom"));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(container.querySelector("[role=alert]")?.textContent).toContain("Cannot load gates (boom)");
    expect(container.textContent).toContain("Topic g1");
    const calls = vi.mocked(fetchGates).mock.calls.length;
    await click(button("Retry"));
    expect(vi.mocked(fetchGates).mock.calls.length).toBe(calls + 1);
  });

  it("offers no Answer on an unclosed gate of a completed task", async () => {
    vi.mocked(fetchGates).mockResolvedValue(list([row("t1", gate("g1"), "completed")]));
    await show("state=all");
    expect([...container.querySelectorAll("button")].some((b) => b.textContent === "Answer")).toBe(false);
  });

  it.each([0, 1, 205])("refreshes after every old gate disappears, with %i replacements", async (count) => {
    const api = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    vi.mocked(fetchGates).mockImplementation(api.fetchGates);
    let current = [row("old", gate("old"))];
    vi.stubGlobal("fetch", vi.fn(async (_path: string, init?: RequestInit) => {
      const { limit, offset } = JSON.parse(String(init?.body));
      return Response.json({ status: "ok", result: list(current.slice(offset, offset + limit), {
        total: current.length, limit, offset, has_more: offset + limit < current.length,
        counts: { open: current.length, waiting_user: current.length, waiting_planner: 0, closed: 0, all: current.length },
      }) });
    }));
    await show();
    expect(container.querySelector("a[href='#tasks/old']")).not.toBeNull();

    current = Array.from({ length: count }, (_, i) => row(`new${i}`, gate(`new${i}`)));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(container.querySelector("[role=alert]")).toBeNull();
    expect(container.querySelector("a[href='#tasks/old']")).toBeNull();
    expect(container.querySelectorAll("li")).toHaveLength(count);
    for (const item of current) {
      expect(container.querySelector(`a[href='#tasks/${item.task.task_id}']`)).not.toBeNull();
    }
    expect(container.textContent).toContain(`${count} open · ${count} waiting for you`);
    if (!count) expect(container.textContent).toContain("No gate waits for an answer.");

    current.unshift(row("latest", gate("latest")));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(container.querySelector("[role=alert]")).toBeNull();
    expect(container.querySelector("a[href='#tasks/latest']")).not.toBeNull();
    expect(container.querySelectorAll("li")).toHaveLength(count + 1);
  });

  it.each(["close", "insert"] as const)("keeps a loaded gate and its draft during refresh after %s", async (change) => {
    const all = Array.from({ length: 250 }, (_, i) => row(`t${i}`, gate(`g${i}`)));
    let closeFirst = false;
    vi.mocked(fetchGates).mockImplementation(async (params) => {
      const { limit = 50, offset = 0 } = params ?? {};
      const start = params?.cursor ? all.findIndex((r) => r.gate.step === params.cursor) + 1 : offset;
      const end = params?.through ? all.findIndex((r) => r.gate.step === params.through) + 1 : all.length;
      const gates = all.slice(start, Math.min(end, start + limit));
      const result = list(gates, {
        total: all.length, offset, limit, next_cursor: gates.at(-1)?.gate.step ?? null,
        has_more: start + gates.length < end,
      });
      if (closeFirst) { all.shift(); closeFirst = false; }
      return result;
    });
    await show();
    for (let page = 1; page < 5; page++) {
      await click(button("Show more"));
    }
    const taskId = change === "close" ? "t200" : "t249";
    const target = container.querySelector(`a[href='#tasks/${taskId}']`)!.closest("li")!;
    await click([...target.querySelectorAll("button")].find((b) => b.textContent === "Answer")!);
    const input = target.querySelector("textarea")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, "Keep this draft");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    if (change === "close") closeFirst = true;
    else all.unshift(row("new", gate("new")));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(container.querySelectorAll("li")).toHaveLength(change === "close" ? 250 : 251);
    expect(container.querySelector(`a[href='#tasks/${taskId}']`)).not.toBeNull();
    expect(container.querySelector("textarea")?.value).toBe("Keep this draft");
  });

  it("offers Answer only on rows waiting for the user, and sends the reply", async () => {
    vi.mocked(fetchGates).mockResolvedValue(list([
      row("t1", gate("g1")),
      row("t2", gate("g2", { state: "discussing", waiting_on: "planner" })),
      row("t3", gate("g3", { state: "passed", waiting_on: null, closed_at: "2026-10-20T10:10:00Z" }), "completed"),
    ]));
    vi.mocked(postGateMessage).mockResolvedValue({ gate: gate("g1") } as never);
    const changed = vi.fn();
    window.addEventListener("looper:gates-changed", changed);
    await show();
    const answers = [...container.querySelectorAll("button")].filter((b) => b.textContent === "Answer");
    expect(answers).toHaveLength(1);
    await click(answers[0]);
    expect(answers[0].getAttribute("aria-expanded")).toBe("true");
    const input = container.querySelector("textarea")!;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      set.call(input, "Yes");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const calls = vi.mocked(fetchGates).mock.calls.length;
    await act(async () => { container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(postGateMessage).toHaveBeenCalledWith("t1", "g1", { text: "Yes" });
    expect(vi.mocked(fetchGates).mock.calls.length).toBe(calls + 1);
    expect(changed).toHaveBeenCalled();
    window.removeEventListener("looper:gates-changed", changed);
  });

  it("shows more and refreshes on a timer, never while one is pending", async () => {
    vi.mocked(fetchGates).mockResolvedValueOnce(list(
      Array.from({ length: 50 }, (_, i) => row("t1", gate(`g${i}`))), { total: 80, has_more: true }));
    vi.mocked(fetchGates).mockResolvedValueOnce(list(
      Array.from({ length: 30 }, (_, i) => row("t1", gate(`g${i + 50}`))), { total: 80 }));
    await show();
    await click(button("Show more"));
    expect(container.querySelectorAll("li")).toHaveLength(80);

    vi.mocked(fetchGates).mockReturnValue(new Promise(() => {}));
    const calls = vi.mocked(fetchGates).mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(vi.mocked(fetchGates).mock.calls.length).toBe(calls + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(vi.mocked(fetchGates).mock.calls.length).toBe(calls + 1);
  });

  it("keeps loaded rows and cursor after failed Retry, replacing both only on success", async () => {
    const first = row("first", gate("first"));
    const second = row("second", gate("second"));
    vi.mocked(fetchGates).mockResolvedValueOnce(list([first], { has_more: true, next_cursor: "page1" }));
    await show();
    vi.mocked(fetchGates).mockResolvedValueOnce(list([second], { has_more: true, next_cursor: "page2" }));
    await click(button("Show more"));
    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("Unavailable"));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    const feedback = container.querySelector("[role=alert]")!.textContent;
    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("Unavailable"));
    await click(button("Retry"));
    expect(fetchGates).toHaveBeenLastCalledWith({ state: "open", limit: 50 });
    expect(container.querySelector("[role=alert]")?.textContent).toBe(feedback);
    expect(container.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("a[href='#tasks/second']")).not.toBeNull();
    vi.mocked(fetchGates).mockResolvedValueOnce(list([row("third", gate("third"))], { next_cursor: "page3" }));
    await click(button("Show more"));
    expect(fetchGates).toHaveBeenLastCalledWith({ state: "open", limit: 50, cursor: "page2" });
    expect(container.querySelectorAll("li")).toHaveLength(3);

    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("Unavailable"));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    let finish!: (value: GateList) => void;
    vi.mocked(fetchGates).mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await click(button("Retry"));
    expect(fetchGates).toHaveBeenLastCalledWith({ state: "open", limit: 50 });
    expect(container.querySelectorAll("li")).toHaveLength(3);
    expect(container.querySelector("[role=alert]")).not.toBeNull();
    await act(async () => finish(list([row("new", gate("new"))], { has_more: true, next_cursor: "fresh" })));
    expect(container.querySelectorAll("li")).toHaveLength(1);
    expect(container.querySelector("a[href='#tasks/new']")).not.toBeNull();
    expect(container.querySelector("[role=alert]")).toBeNull();
    vi.mocked(fetchGates).mockResolvedValueOnce(list([row("tail", gate("tail"))]));
    await click(button("Show more"));
    expect(fetchGates).toHaveBeenLastCalledWith({ state: "open", limit: 50, cursor: "fresh" });
    expect(container.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("a[href='#tasks/tail']")).not.toBeNull();
  });

  it.each(["success", "failure"])("Retry resets pagination and ignores an older refresh %s", async (stale) => {
    const old = list([row("old", gate("old"))], { total: 80, has_more: true, next_cursor: "expired" });
    vi.mocked(fetchGates).mockResolvedValueOnce(old);
    await show("waiting=user&project=p1");
    const filters = { state: "open", waitingOn: "user", projectId: "p1" };
    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("Boundary expired"));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(fetchGates).toHaveBeenLastCalledWith({ ...filters, limit: 200, through: "expired" });

    // A failed fresh read retains both the previous rows and pagination feedback.
    vi.mocked(fetchGates).mockRejectedValueOnce(new Error("Temporarily unavailable"));
    await click(button("Retry"));
    expect(fetchGates).toHaveBeenLastCalledWith({ ...filters, limit: 50 });
    expect(container.querySelector("[role=alert]")?.textContent).toContain("Temporarily unavailable");
    expect(container.querySelector("a[href='#tasks/old']")).not.toBeNull();
    expect(button("Show more")).toBeDefined();

    let resolve!: (value: GateList) => void;
    let reject!: (reason: Error) => void;
    vi.mocked(fetchGates).mockReturnValueOnce(new Promise((yes, no) => { resolve = yes; reject = no; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    const fresh = list([row("new", gate("new"))], {
      total: 2, has_more: true, next_cursor: "fresh",
      counts: { open: 2, waiting_user: 2, waiting_planner: 0, closed: 0, all: 2 },
    });
    let finishRetry!: (value: GateList) => void;
    vi.mocked(fetchGates).mockReturnValueOnce(new Promise((done) => { finishRetry = done; }));
    await click(button("Retry"));
    // Exact arguments exclude both cursor and through while retaining the active filters.
    expect(fetchGates).toHaveBeenLastCalledWith({ ...filters, limit: 50 });
    expect(container.querySelector("a[href='#tasks/old']")).not.toBeNull();
    expect(container.textContent).toContain("3 open · 2 waiting for you");
    expect(container.querySelector("[role=alert]")).not.toBeNull();
    await act(async () => finishRetry(fresh));
    expect(container.querySelector("[role=alert]")).toBeNull();
    expect(container.querySelector("a[href='#tasks/old']")).toBeNull();
    expect(container.querySelector("a[href='#tasks/new']")).not.toBeNull();
    expect(container.textContent).toContain("2 open · 2 waiting for you");

    await act(async () => {
      if (stale === "success") resolve(old);
      else reject(new Error("Stale refresh failed"));
    });
    expect(container.querySelector("[role=alert]")).toBeNull();
    expect(container.querySelector("a[href='#tasks/old']")).toBeNull();
    expect(container.textContent).toContain("2 open · 2 waiting for you");
    vi.mocked(fetchGates).mockResolvedValueOnce(fresh);
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(fetchGates).toHaveBeenLastCalledWith({ ...filters, limit: 200, through: "fresh" });
    vi.mocked(fetchGates).mockResolvedValueOnce(list([row("tail", gate("tail"))], {
      total: 2, counts: fresh.counts, next_cursor: "tail",
    }));
    await click(button("Show more"));
    expect(fetchGates).toHaveBeenLastCalledWith({ ...filters, limit: 50, cursor: "fresh" });
    expect(container.querySelectorAll("li")).toHaveLength(2);
    expect(button("Show more")).toBeUndefined();
    expect(container.querySelector("a[href='#tasks/tail']")).not.toBeNull();
  });

  it.each(["duplicate", "total"])("refuses %s data across refresh windows without losing the draft", async (change) => {
    const first = row("first", gate("first"));
    vi.mocked(fetchGates).mockResolvedValue(list([first], { next_cursor: "boundary" }));
    await show();
    await click(button("Answer"));
    const input = container.querySelector("textarea")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, "Keep draft");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const window = [first, ...Array.from({ length: 199 }, (_, i) => row(`t${i}`, gate(`g${i}`)))];
    vi.mocked(fetchGates).mockResolvedValueOnce(list(window, { total: 201, has_more: true, next_cursor: "next" }));
    vi.mocked(fetchGates).mockResolvedValueOnce(list([change === "duplicate" ? first : row("other", gate("other"))], {
      total: change === "total" ? 202 : 201, next_cursor: null,
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(container.querySelector("[role=alert]")?.textContent).toContain("Retry");
    expect(container.querySelectorAll("li")).toHaveLength(1);
    expect(container.querySelector("textarea")?.value).toBe("Keep draft");
  });

  it("bounds offset reads and preserves filters, totals and project-wide counts", async () => {
    const api = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    const rows = Array.from({ length: 500 }, (_, i) => row(`t${i}`, gate(`g${i}`)));
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      const { limit, offset } = JSON.parse(String(init?.body));
      return Response.json({ status: "ok", result: list(rows.slice(offset, offset + limit), {
        limit, offset, total: 500, has_more: offset + limit < 500,
      }) });
    });
    vi.stubGlobal("fetch", fetcher);
    const result = await api.fetchGates({ state: "closed", waitingOn: "planner", projectId: "p1", offset: 199, limit: 3 });
    expect(result).toMatchObject({ gates: rows.slice(199, 202), total: 500, limit: 3, offset: 199, has_more: true, counts: list([]).counts });
    expect(fetcher.mock.calls.map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { state: "closed", waiting_on: "planner", project_id: "p1", limit: 200, offset: 0 },
      { state: "closed", waiting_on: "planner", project_id: "p1", limit: 3, offset: 200 },
    ]);
    expect(JSON.parse(result.next_cursor!)).toEqual({
      keys: rows.slice(0, 203).map(({ task, gate }) => JSON.stringify([task.task_id, gate.step])),
      end: 202,
    });
  });

  it("renders full Simplified Chinese GatesPage copy when looper.locale is zh", async () => {
    window.localStorage.setItem("looper.locale", "zh");
    vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [{ project_id: "p1", name: "核心服务" }], projects_root: "" } as never);
    vi.mocked(fetchGates).mockResolvedValue(list([
      row("t1", gate("g1")),
      row("t2", gate("g2", { state: "discussing", waiting_on: "planner" })),
      row("t3", gate("g3", { state: "passed", waiting_on: null, closed_at: "2026-10-20T10:10:00Z" }), "completed"),
    ], { has_more: true }));
    await show();

    const text = container.textContent ?? "";
    expect(container.querySelector("h1")?.textContent).toBe("待确认门禁");
    for (const zh of [
      "3 个进行中 · 2 个待你回复",
      "进行中 3", "已关闭 4", "全部 7",
      "仅看待你回复（2）",
      "项目", "全部项目",
      "任务", "议题", "状态", "开启时间", "最新消息", "待答问题", "操作",
      "等你回复", "规划助手回复中", "已通过",
      "1 个待回答问题",
      "你 · 5 分钟",
      "打开讨论", "回复", "加载更多",
    ]) {
      expect(text).toContain(zh);
    }
    expect(text).not.toContain("User Gates");
    expect(text).not.toContain("Waiting for you");
    expect(text).not.toContain("Open the discussion");
    expect(text).not.toContain("Show more");

    // Expand inline reply form and verify Chinese controls.
    await click(button("回复"));
    const formText = container.querySelector("form")?.textContent ?? "";
    expect(formText).toContain("发送");
    expect(formText).toContain("打开讨论");
    expect(container.querySelector("textarea")?.placeholder).toContain("规划器");

    // Verify Chinese empty states.
    vi.mocked(fetchGates).mockResolvedValue(list([]));
    await show("waiting=user");
    expect(container.textContent).toContain("暂无待你回复的门禁。");
    await show("state=closed");
    expect(container.textContent).toContain("暂无已关闭的门禁。");
    await show("state=all");
    expect(container.textContent).toContain("尚无任务开启过门禁。");
  });

  it("renders full English GatesPage copy when looper.locale is en", async () => {
    window.localStorage.setItem("looper.locale", "en");
    vi.mocked(fetchGates).mockResolvedValue(list([row("t1", gate("g1"))], { has_more: true }));
    await show();
    const text = container.textContent ?? "";
    expect(container.querySelector("h1")?.textContent).toBe("User Gates");
    for (const en of [
      "3 open · 2 waiting for you",
      "Open 3", "Closed 4", "All 7",
      "Waiting for you only (2)",
      "All projects",
      "Waiting for you",
      "Open the discussion",
      "Answer",
      "Show more",
    ]) {
      expect(text).toContain(en);
    }
    expect(text).not.toMatch(/[\u4e00-\u9fff]/);
  });
});
