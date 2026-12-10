// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";
import { TasksPage } from "@/pages/tasks";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// Two failed tasks (a page that stops polling), each with a requirement the Overview alone shows.
const REQUIREMENTS: Record<string, string> = { "task-a": "Build the A parser.", "task-b": "Write the B docs." };

function detail(id: string) {
  return {
    task_id: id, name: id, requirement: REQUIREMENTS[id], goal_id: "", status: "failed", group: "attention",
    phase: "failed", planner_id: null, correlation_id: "", created_at: "2026-10-17T08:00:00Z",
    updated_at: "2026-10-17T08:01:00Z", completed_at: "2026-10-17T08:01:00Z", project_id: "p1", project_name: "P",
    attempt_ended_at: "2026-10-17T08:01:00Z",
    work_dir: "/w", cost: null, schedule_id: null, schedule_name: null, continues_schedule_session: false, config: {}, origin_channel_id: "",
    result_summary: null, error: "it failed", fail_kind: null, task_budget_usd: null, own_budget_usd: null,
    steps: [], journal: [], progress: [], gates: [], roles: [], builtin_role_stats: null, agents: null,
    requirement_versions: [], supplements: [], manager_actions: [], profile_overrides: {},
  };
}

function answer(url: string, init?: RequestInit): unknown {
  if (url === "/api/v1/tasks/detail") return { status: "ok", result: detail(JSON.parse(String(init?.body)).task_id) };
  if (url === "/api/v1/tasks/activity") return { status: "ok", result: { activity: [] } };
  if (url === "/api/v1/tasks/conversation") return { status: "ok", result: { rows: [], has_more: false } };
  if (url.endsWith("/projects")) return { projects: [] };
  return {};
}

describe("TaskDetailRoute", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      new Response(JSON.stringify(answer(String(input), init)), { status: 200, headers: { "Content-Type": "application/json" } })));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const settle = async () => {
    for (let i = 0; i < 5; i++) await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
  };
  const show = async (taskId: string) => {
    await act(async () => root.render(<TaskDetailRoute taskId={taskId} onBack={() => {}} />));
    await settle();
  };
  const openTab = async (label: string) => {
    const tab = [...container.querySelectorAll("button")].find((button) => button.textContent?.trim() === label);
    expect(tab, label).toBeTruthy();
    await act(async () => tab!.click());
    await settle();
  };
  const expectChatReason = (text: string) => {
    const entry = container.querySelector('[aria-disabled="true"]')!;
    const reason = document.getElementById(entry.getAttribute("aria-describedby")!)!;
    expect(reason.textContent).toBe(text);
    expect(reason.closest(".sr-only, .hidden, [hidden]")).toBeNull();
  };

  it.each([true, false])("shows task chat in the header with server availability %s", async canSend => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => Response.json(
      String(input) === "/api/v1/operator_chat/targets"
        ? { status: "ok", result: { targets: [{ kind: "planner", id: "planner-task-a", task_id: "task-a", can_send: canSend }] } }
        : answer(String(input), init),
    )));
    await show("task-a");
    const entry = [...container.querySelectorAll<HTMLElement>('[role="link"], a')].find(el => el.textContent?.includes("Talk to this task"));
    expect(entry).toBeDefined();
    if (canSend) expect(entry!.getAttribute("href")).toBe("#chat?target=planner-task-a");
    else {
      expect(entry!.getAttribute("aria-disabled")).toBe("true");
      expectChatReason("Only tasks with a running Planner can be chatted with");
      expect(entry!.hasAttribute("href")).toBe(false);
    }
  });

  it.each([
    ["loading", "Checking chat availability"],
    ["failed", "Chat availability could not be checked"],
  ])("shows a visible reason when chat availability is %s", async (state, reason) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/v1/operator_chat/targets") {
        if (state === "loading") return new Promise<Response>(() => {});
        throw new Error("unavailable");
      }
      return Response.json(answer(String(input), init));
    }));
    await show("task-a");
    expectChatReason(reason);
    expect(container.querySelector('a[href^="#chat?target="]')).toBeNull();
  });

  it.each([undefined, null, {}])("shows a read failure for invalid chat targets %j", async targets => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => Response.json(
      String(input) === "/api/v1/operator_chat/targets"
        ? { status: "ok", result: { targets } }
        : answer(String(input), init),
    )));
    await show("task-a");
    expect(container.querySelector("h1")?.textContent).toBe("task-a");
    expectChatReason("Chat availability could not be checked");
    expect(container.querySelector('a[href^="#chat?target="]')).toBeNull();
  });

  it.each(["stopped", "failed", "cancelled"])("resumes Sessions after stale %s reads, even if the new run ends immediately", async (initialStatus) => {
    let started = false;
    let polls = 0;
    let starts = 0;
    const resumed = () => started && polls > 1;
    let liveStream: ReadableStreamDefaultController<Uint8Array> | undefined;
    const activity = (seq: number) => ({
      seq, task_id: "task-a", worker: "worker-1", kind: "text", summary: `activity ${seq}`,
      metadata: null, input_tokens: null, output_tokens: null, created_at: "2026-10-24T00:00:00Z",
    });
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") {
        if (started) polls++;
        return Response.json({ status: "ok", result: { ...detail("task-a"), status: initialStatus,
          completed_at: initialStatus === "stopped" ? null : resumed() ? "2026-10-24T00:00:00Z" : detail("task-a").completed_at,
          attempt_ended_at: resumed() ? "2026-10-24T00:00:00Z" : detail("task-a").attempt_ended_at } });
      }
      if (url === "/api/v1/ops/task_control/restart") {
        starts++;
        started = true;
        return Response.json({ status: "ok", result: { task_id: "task-a", restarted: true, note: "Started." } });
      }
      if (url === "/api/v1/tasks/activity") return Response.json({
        status: "ok", result: { activity: [activity(7)], has_more: false },
      });
      if (url === "/api/v1/tasks/activity_stream") return new Response(
        resumed()
          ? new ReadableStream<Uint8Array>({ start(controller) {
              liveStream = controller;
              init?.signal?.addEventListener("abort", () => controller.close(), { once: true });
            } })
          : "event: done\ndata: {}\n\n",
        { headers: { "Content-Type": "text/event-stream" } },
      );
      return Response.json(answer(url, init));
    });
    vi.stubGlobal("fetch", fetcher);
    await act(async () => root.render(<TaskDetailRoute taskId="task-a" tab="sessions" onTab={() => {}} onBack={() => {}} />));
    await settle();
    expect(container.textContent).toContain("activity 7");
    expect(container.textContent).not.toContain("Live"); // The terminal stream has delivered done.

    vi.useFakeTimers();
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(fetcher.mock.calls.filter(([url]) => String(url) === "/api/v1/tasks/detail")).toHaveLength(1);
    const start = [...container.querySelectorAll("button")].find((button) => button.textContent?.trim() === "Start")!;
    await act(async () => { start.click(); start.click(); });
    expect(starts).toBe(1);
    expect(polls).toBe(1);
    expect(liveStream).toBeUndefined(); // An unchanged old terminal read does not acknowledge the restart.
    await act(async () => start.click());
    expect(starts).toBe(1); // The accepted Start still waits for its run.
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(container.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toContain("Sessions");
    expect(liveStream).toBeUndefined(); // A changed terminal snapshot still needs confirmation.
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(liveStream).toBeDefined();
    expect(container.textContent).toContain("Live");
    await act(async () => {
      liveStream!.enqueue(new TextEncoder().encode(`event: activity\ndata: ${JSON.stringify(activity(8))}\n\n`));
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(polls).toBe(3); // The confirmed terminal run stops polling again.
    expect(fetcher.mock.calls.filter(([url]) => String(url) === "/api/v1/tasks/activity_stream")).toHaveLength(2);
    expect(container.textContent).toContain("activity 7");
    expect(container.textContent).toContain("activity 8");
    expect(container.textContent).toContain("2 events");
    expect(fetcher.mock.calls.filter(([url]) => String(url) === "/api/v1/tasks/activity")).toHaveLength(1);
  });

  it.each(["mixed runs", "cleared completion", "before request", "fast completion", "unstable terminal", "terminal status", "terminal with live runs"])("confirms restart across reads: %s", async (scenario) => {
    let starts = 0;
    let reads = 0;
    let polls = 0;
    let streams = 0;
    const terminal = (runs: number, completed = "2026-10-24T00:00:00Z") => ({
      ...detail("task-a"), completed_at: completed, attempt_ended_at: completed, cost: { runs, running: 0, cost_usd: 0,
        unpriced_runs: 0, by_model: [], manager_by_model: [],
        by_role: { planner: { runs, cost_usd: 0 }, worker: { runs: 0, cost_usd: 0 }, reviewer: { runs: 0, cost_usd: 0 } } },
    });
    const old = terminal(1);
    const changed = terminal(2, "2026-10-24T00:01:00Z");
    const mixed = { ...old, cost: { ...old.cost, runs: 2, running: 1 } };
    const running = { ...changed, status: "running", group: "in_progress", completed_at: null, attempt_ended_at: null };
    const mixedSettled = { ...old, cost: { ...old.cost, runs: 2, cost_usd: 1 } };
    const cleared = { ...old, completed_at: null, attempt_ended_at: null };
    const sequence = scenario === "mixed runs" ? [mixedSettled, mixedSettled, running]
      : scenario === "cleared completion" ? [cleared, cleared, running]
      : scenario === "terminal with live runs" ? [mixed, mixed, running]
      : scenario === "before request" ? [changed, changed, running]
      : scenario === "unstable terminal" ? [changed, terminal(3, changed.completed_at), terminal(3, changed.completed_at)]
      : scenario === "terminal status" ? [{ ...changed, status: "completed" }, { ...changed, status: "completed" }] : [changed, changed];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/detail")) {
        reads++;
        const result = starts ? sequence[Math.min(polls++, sequence.length - 1)]
          : scenario === "before request" && reads > 1 ? changed : old;
        return Response.json({ status: "ok", result });
      }
      if (url.endsWith("/restart")) { starts++; return Response.json({ status: "ok", result: { restarted: true } }); }
      if (url.endsWith("/activity_stream")) {
        streams++;
        return new Response("event: done\ndata: {}\n\n", { headers: { "Content-Type": "text/event-stream" } });
      }
      return Response.json(answer(url, init));
    }));
    await show("task-a");
    await openTab("Sessions");
    const initialStreams = streams;
    expect(initialStreams).toBe(1);
    vi.useFakeTimers();
    const button = (name: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === name)!;
    await act(async () => button("Start").click());
    expect(polls).toBe(1);
    expect(streams).toBe(initialStreams);
    expect(button("Start").disabled).toBe(true);
    expect(button("Start over").disabled).toBe(true);
    await act(async () => button("Start over").click());
    expect(container.textContent).not.toContain("Delete its steps?");
    for (let i = 1; i < sequence.length; i++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      if (i < sequence.length - 1) expect(streams).toBe(initialStreams);
    }
    expect(streams).toBe(initialStreams + 1);
    expect(starts).toBe(1);
    if (sequence.at(-1)!.status !== "running") {
      if (sequence.at(-1)!.status === "failed") expect(button("Start").disabled).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
      expect(polls).toBe(sequence.length);
    }
  });

  it.each(["stopped", "failed"])("confirms a new %s completion despite a historical running audit row", async (status) => {
    let starts = 0;
    let polls = 0;
    let streams = 0;
    const before = { ...detail("task-a"), status: "stopped", completed_at: null, error: null,
      cost: { runs: 1, running: 1, cost_usd: 0, unpriced_runs: 0, by_model: [], manager_by_model: [],
        by_role: { planner: { runs: 1, cost_usd: 0 }, worker: { runs: 0, cost_usd: 0 }, reviewer: { runs: 0, cost_usd: 0 } } } };
    const completed = { ...before, status, completed_at: status === "stopped" ? null : "2026-10-24T00:01:00Z",
      attempt_ended_at: "2026-10-24T00:01:00Z",
      error: status === "failed" ? "Workspace could not start" : null };
    // Even without a new audit row, the task's new completion marker is authoritative.
    // An intervening old read invalidates the first terminal observation.
    const sequence = [completed, before, completed, completed];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/detail")) return Response.json({ status: "ok",
        result: starts ? sequence[Math.min(polls++, sequence.length - 1)] : before });
      if (url.endsWith("/restart")) {
        starts++;
        return Response.json({ status: "ok", result: { restarted: true } });
      }
      if (url.endsWith("/activity_stream")) {
        streams++;
        const event = { seq: 8, task_id: "task-a", worker: "planner", kind: "text",
          summary: "Recovered activity", created_at: "2026-10-24T00:01:00Z" };
        const body = starts ? `event: activity\ndata: ${JSON.stringify(event)}\n\n` : "";
        return new Response(body + "event: done\ndata: {}\n\n", { headers: { "Content-Type": "text/event-stream" } });
      }
      return Response.json(answer(url, init));
    }));
    await show("task-a");
    await openTab("Sessions");
    expect(streams).toBe(1);
    vi.useFakeTimers();
    const button = (name: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === name)!;
    await act(async () => { button("Start").click(); button("Start").click(); });
    expect(polls).toBe(1);
    for (let i = 1; i < sequence.length; i++) {
      expect(streams).toBe(1);
      expect(button("Start").disabled).toBe(true);
      expect(button("Start over").disabled).toBe(true);
      await act(async () => button("Start over").click());
      expect(container.textContent).not.toContain("Delete its steps?");
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    }
    expect(streams).toBe(2);
    expect(container.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toContain("Sessions");
    expect(container.textContent).toContain("Recovered activity");
    expect(button("Start").disabled).toBe(false);
    expect(button("Start over").disabled).toBe(false);
    expect(container.querySelector('[role="alert"]')?.textContent ?? "").toBe(completed.error ?? "");
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(polls).toBe(4);
    expect(streams).toBe(2); // One activity generation for this owned request.
    expect(starts).toBe(1);
    await act(async () => button("Start over").click());
    expect(container.textContent).toContain("Delete its steps?");
    await act(async () => button("No").click());
    // A subsequent Start must acquire ownership again, rather than finding the old request.
    await act(async () => button("Start").click());
    expect(starts).toBe(2);
    expect(button("Start").disabled).toBe(true);
    expect(button("Start over").disabled).toBe(true);
  });

  it.each(["request", "baseline"])("releases restart controls after a failed %s", async (failure) => {
    let release: (response: Response) => void = () => {};
    let reads = 0;
    let starts = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/detail")) {
        reads++;
        if (failure === "baseline" && reads > 1) return new Promise<Response>((resolve) => { release = resolve; });
      }
      if (url.endsWith("/start_over")) {
        starts++;
        return new Promise<Response>((resolve) => { release = resolve; });
      }
      return Response.json(answer(url, init));
    }));
    await show("task-a");
    await openTab("Start over");
    const confirm = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Start over")!;
    await act(async () => { confirm.click(); confirm.click(); });
    await settle();
    expect(confirm.disabled).toBe(true);
    expect(starts).toBe(failure === "request" ? 1 : 0);
    await act(async () => release(Response.json({ status: "error", error: { code: "conflict", message: "Start refused" } }, { status: 409 })));
    await settle();
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(failure === "baseline" ? "task detail 409" : "Start refused");
    expect(container.textContent).not.toContain("Delete its steps?");
    const controls = [...container.querySelectorAll("button")].filter((b) => ["Start", "Start over"].includes(b.textContent?.trim() || ""));
    expect(controls).toHaveLength(2);
    expect(controls.every((b) => !b.disabled)).toBe(true);
  });

  it.each(["baseline", "request", "rejected request", "poll"])("cleans up when the route changes during the restart %s", async (stage) => {
    let started = false;
    let reads = 0;
    let release = () => {};
    const signals: AbortSignal[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/restart")) {
        started = true;
        const response = stage === "rejected request"
          ? Response.json({ status: "error", error: { code: "conflict", message: "Old task refused" } }, { status: 409 })
          : Response.json({ status: "ok", result: { restarted: true } });
        if (stage === "request" || stage === "rejected request") return new Promise<Response>((resolve) => { release = () => resolve(response); });
        return response;
      }
      if (url.endsWith("/activity_stream")) {
        signals.push(init!.signal!);
        return new Response("event: done\ndata: {}\n\n");
      }
      if (url.endsWith("/detail") && JSON.parse(String(init?.body)).task_id === "task-a") {
        reads++;
        if (started || (stage === "baseline" && reads > 1)) {
          signals.push(init!.signal!);
          return new Promise<Response>((resolve) => { release = () => resolve(Response.json(answer(url, init))); });
        }
      }
      return Response.json(answer(url, init));
    }));
    await show("task-a");
    await openTab("Sessions");
    await openTab("Start");
    await show("task-b");
    expect(signals).toHaveLength(stage === "poll" || stage === "baseline" ? 2 : 1);
    expect(signals.every((signal) => signal.aborted)).toBe(true);
    await act(async () => release());
    await settle();
    expect(container.textContent).toContain("Write the B docs.");
    expect(container.textContent).not.toContain("Build the A parser.");
    expect(container.textContent).not.toContain("Old task refused");
    if (stage === "baseline") expect(started).toBe(false);
  });

  it.each([false, true])("shows the schedule session note only after a confirmed continuation (%s)", async (continues) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const data = url === "/api/v1/tasks/detail"
        ? { status: "ok", result: { ...detail("task-a"), schedule_id: "sched-a", schedule_name: "Daily check", continues_schedule_session: continues } }
        : answer(url, init);
      return Response.json(data);
    }));
    await show("task-a");
    expect(container.textContent?.includes("continues the schedule's Planner session")).toBe(continues);
  });

  it("opens another task on its Overview, with none of the previous task's page", async () => {
    await show("task-a");
    expect(container.textContent).toContain("Build the A parser.");
    await openTab("Conversation");
    expect(container.textContent).not.toContain("Build the A parser."); // the Overview is not shown

    await show("task-b"); // the hash moved to another task
    expect(container.textContent).toContain("Write the B docs."); // its Overview
    expect(container.textContent).not.toContain("Build the A parser.");
  });

  const phaseCard = () =>
    [...container.querySelectorAll("p")].find((p) => p.textContent === "Phase" || p.textContent === "Last phase")?.parentElement;

  const taskWith = (status: string, phase: string, topic?: string) => ({
    ...detail("task-a"), status, group: status === "failed" ? "attention" : "in_progress", phase,
    waits: topic ? [{
      step: "w1", step_id: "step-w1", state: "waiting", outcome: null, topic,
      check: null, every_seconds: null, opened_at: "2026-10-20T08:00:00Z", due_at: "2026-10-21T08:00:00Z",
      deadline_at: "2026-10-27T08:00:00Z", next_check_at: null, last_checked_at: null,
      checks: 0, last_result: null, last_output: "", last_error: "", resolution: "", notice: null,
      closed_at: null, depends_on: [],
    }] : [],
  });
  const stubTask = (body: ReturnType<typeof taskWith>) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: body });
      return Response.json(answer(url, init));
    }));
  };

  it("shows the waiting phase while the task is waiting", async () => {
    stubTask(taskWith("waiting", "executing", "CI finishes"));
    await show("task-a");
    expect(phaseCard()?.textContent).toContain("Waiting: CI finishes");
    expect(phaseCard()?.querySelector(".animate-spin")).toBeNull();
    // The header and the phase card both name the wait. The stored "executing" phase is not shown.
    expect(container.textContent?.split("Waiting: CI finishes").length).toBe(3);
    expect(container.textContent).not.toContain("Worker Executing");
  });

  it.each([
    ["running", "executing", "Worker Executing"],
    ["running", "planning", "Planning"],
    ["running", "verifying", "Verifying"],
    ["failed", "failed", "Failed"],
  ])("keeps a %s task's %s phase (%s)", async (status, phase, label) => {
    stubTask(taskWith(status, phase));
    await show("task-a");
    expect(phaseCard()?.textContent).toContain(label);
    expect(container.textContent).not.toContain("Waiting:");
  });

  it("renders a wait step with its own badge in the steps list", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: { ...detail("task-a"), steps: [{
        id: "step-w1", task_id: "task-a", step_key: "w1", step_index: 0, kind: "wait", status: "pending",
        instruction: "Wait for a revision", depends_on: [], acceptance_criteria: [], target_files: [], review_roles: [],
      }] } });
      return Response.json(answer(String(input), init));
    }));
    await show("task-a");
    const row = container.querySelector("#step-step-w1");
    expect(row?.textContent).toContain("wait w1");
    expect(row?.textContent).toContain("Not open yet");
    expect(row?.querySelector(".lucide-hourglass")).not.toBeNull();
  });

  it("does not show the previous task's data while the next one loads", async () => {
    await show("task-a");
    let release = () => {};
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((resolve) => {
      release = () => resolve(new Response(JSON.stringify(answer(String(input), init)), { status: 200 }));
    })));
    await act(async () => root.render(<TaskDetailRoute taskId="task-b" onBack={() => {}} />));
    expect(container.textContent).not.toContain("Build the A parser.");
    release();
  });

  it("opens a dashboard discussion link on its task and focuses the requested gate", async () => {
    const scroll = vi.spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
    const closed = (step: string) => ({
      step, step_id: step, state: "passed", waiting_on: null, topic: `Topic ${step}`,
      agenda: [], summary: { decisions: [], assumptions: [], open: [] }, plan_change: null,
      channel_posts: null, closed_at: null,
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: { ...detail("task-a"),
        gates: [closed("choice"), closed("later")],
        steps: [{ id: "choice", step_key: "choice", kind: "gate", step_index: 0, status: "verified", instruction: "Decide", depends_on: [] }],
      } });
      if (url === "/api/v1/tasks/page") return Response.json({ status: "ok", result: { tasks: [], counts: {}, next_before: null } });
      return Response.json(answer(url, init));
    }));
    try {
      await act(async () => root.render(<TasksPage sub="task-a?gate=choice" />));
      await settle();
      const target = container.querySelector<HTMLDetailsElement>("#gate-choice");
      expect(target?.open).toBe(true);
      expect(document.activeElement).toBe(target!.querySelector("summary"));
      expect(scroll).toHaveBeenCalled();
      expect(container.textContent).toContain("Build the A parser.");
    } finally {
      scroll.mockRestore();
    }
  });

  it("clears the mounted room and reads from zero after Start over", async () => {
    let restarted = false;
    let releaseRoom = () => {};
    const reads: { task_id: string; after?: number }[] = [];
    const room = (id: number, body: string) => ({
      enabled: true, seats: [], by_step: {}, more: false,
      counts: { messages: 1, by_kind: { info: 1 }, questions: 0, unanswered: 0 },
      messages: [{ id, from: "worker@s1", to: "all", kind: "info", body, at: "2026-10-17T08:00:00Z",
                   cc_planner: false, answered: false }],
    });
    const response = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/ops/task_control/start_over") {
        restarted = true;
        return response({ status: "ok", result: { task_id: "task-a", started_over: true, note: "Started." } });
      }
      if (url.includes("/room")) {
        reads.push(JSON.parse(String(init?.body)));
        if (!restarted) return response({ status: "ok", result: room(7, "Previous run's message") });
        return new Promise<Response>((resolve) => {
          releaseRoom = () => resolve(response({ status: "ok", result: room(1, "Restarted run's message") }));
        });
      }
      if (url === "/api/v1/tasks/detail" && restarted) {
        return response({ status: "ok", result: { ...detail("task-a"), status: "running", group: "in_progress" } });
      }
      return response(answer(url, init));
    }));
    await show("task-a");
    await openTab("Room");
    expect(container.textContent).toContain("Previous run's message");

    await openTab("Start over"); // open the confirmation
    await openTab("Start over"); // restart while Room stays selected
    expect(container.textContent).not.toContain("Previous run's message");
    expect(reads.length).toBeGreaterThan(1);
    for (const body of reads.slice(1)) {
      expect(body).toMatchObject({ task_id: "task-a" });
      expect(body.after ?? 0).toBe(0);
    }
    await act(async () => releaseRoom());
    await settle();
    expect(container.textContent).toContain("Restarted run's message");
    expect(container.textContent).not.toContain("Previous run's message");
  });

  it("disables the top-bar Stop button while pending and does not render the stale Agent Timeline", async () => {
    let finishStop!: () => void;
    let stopCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") {
        return Response.json({ status: "ok", result: { ...detail("task-a"), status: "running", group: "in_progress" } });
      }
      if (url === "/api/v1/ops/task_control/stop") {
        stopCalls += 1;
        return new Promise<Response>((resolve) => {
          finishStop = () => resolve(Response.json({ status: "ok", result: { task_id: "task-a", stopped: true } }));
        });
      }
      return Response.json(answer(url, init));
    }));
    await show("task-a");
    expect(container.textContent).not.toContain("Agent Timeline");

    const stopBtn = [...container.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === "Stop")!;
    expect(stopBtn.disabled).toBe(false);
    await act(async () => { stopBtn.click(); });
    expect(stopCalls).toBe(1);
    expect(stopBtn.disabled).toBe(true);
    await act(async () => { stopBtn.click(); });
    expect(stopCalls).toBe(1);
    await act(async () => { finishStop(); });
    await settle();
    expect(stopBtn.disabled).toBe(false);
  });
});
