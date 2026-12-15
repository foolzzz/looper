// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ARCHIVABLE_TASK_STATUSES, DEFAULT_STATUS_FILTERS, TasksPage } from "@/pages/tasks";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import { deleteTask, fetchChatTargets, fetchTasks, fetchTaskDetail, fetchWorkflows, previewWorkflow, fetchProjectsList, startTask, stopTask, type Workflow, type Project, type TaskDetail, type TaskInfo, type TasksPage as TaskPage } from "@/lib/api";
import { V1Error } from "@/lib/v1";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchChatTargets: vi.fn(async () => []), fetchWorkflows: vi.fn(async () => []), previewWorkflow: vi.fn(), fetchTasks: vi.fn(), fetchTaskDetail: vi.fn(), fetchProjectsList: vi.fn(), fetchManagers: vi.fn(async () => []),
  startTask: vi.fn(), stopTask: vi.fn(), deleteTask: vi.fn(),
}));
vi.mock("@/pages/task-detail", () => ({ TaskDetailRoute: () => <div>Task detail</div> }));
vi.mock("@/components/agent-profiles", () => ({ AgentProfileSelect: ({ id, value, disabled }: { id: string; value: string; disabled?: boolean }) => <select id={id} value={value} disabled={disabled} onChange={() => {}}><option value={value}>{value}</option></select> }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const task = (id: string, day: number): TaskInfo => ({
  task_id: id, name: id, requirement: "Synthetic task", goal_id: "", status: "completed", group: "completed",
  phase: "completed", planner_id: null, correlation_id: "", created_at: `2026-10-${day}T00:00:00Z`,
  completed_at: null, project_id: "demo", project_name: "Demo", work_dir: "",
  schedule_id: null, schedule_name: null, continues_schedule_session: false,
});
const page = (tasks: TaskInfo[], next_before: string | null = null): TaskPage => ({
  tasks, next_before, counts: { completed: 5 }, hidden_scheduled: 0,
});
const newest = task("newest", 25);
const first = task("first", 24);
const boundary = task("boundary", 23);
const oldest = task("oldest", 22);

describe("task list polling and pagination", () => {
  it("keeps a spend hold in the unfinished list and labels it in words", async () => {
    await showNavigating();
    const held = { ...task("held", 25), status: "awaiting_budget", group: "needs_you" as const };
    await finish(0, { ...page([held]), counts: { awaiting_budget: 1 } });
    expect(container.textContent).toContain("等你决定花费");
    expect(container.textContent).not.toContain("awaiting_budget");
  });

  let container: HTMLDivElement;
  let root: Root;
  let requests: {
    filters: Parameters<typeof fetchTasks>[0];
    resolve: (value: TaskPage) => void;
    reject: (error: Error) => void;
  }[];

  beforeEach(() => {
    vi.mocked(fetchChatTargets).mockResolvedValue([]);
    vi.mocked(fetchWorkflows).mockResolvedValue([]);
    vi.mocked(previewWorkflow).mockResolvedValue(["- dev：Development（codex/model）；回落至 Backup（claude-code/sonnet）",
      "- 评审面板：必需席位：review_a、review_b；建议席位：suggest；验收：全部通过",
      "- verify_staging：Verification（codex/model）；验证：只读，最多 2 轮"]);
    vi.useFakeTimers();
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    requests = [];
    vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [], projects_root: "" });
    vi.mocked(fetchTasks).mockImplementation((filters) => new Promise((resolve, reject) => {
      requests.push({ filters, resolve, reject });
    }));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    expect(vi.getTimerCount()).toBe(0);
    vi.useRealTimers();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  const show = async (query = "") => { await act(async () => root.render(<TasksPage query={query} />)); };
  const tick = async (ms: number) => { await act(async () => vi.advanceTimersByTimeAsync(ms)); };
  const finish = async (index: number, value: TaskPage) => {
    await act(async () => requests[index].resolve(value));
  };
  const button = (label: string) => [...container.querySelectorAll("button")]
    .find((el) => el.textContent?.trim() === label || el.getAttribute("title") === label);
  const click = async (label: string) => {
    const el = button(label);
    expect(el).toBeDefined();
    await act(async () => el!.click());
  };
  const rows = () => [...container.querySelectorAll(".divide-y p.truncate")].map((el) => el.textContent);
  const expectChatReason = (text: string) => {
    const entry = container.querySelector('[aria-disabled="true"]')!;
    const reason = document.getElementById(entry.getAttribute("aria-describedby")!)!;
    expect(reason.textContent).toBe(text);
    expect(reason.closest(".sr-only, .hidden, [hidden]")).toBeNull();
  };

  it("links each live Planner using its server target id without opening the task row", async () => {
    vi.mocked(fetchChatTargets).mockResolvedValue([
      { kind: "planner", id: "planner-live", task_id: "live", can_send: true, status: "running" },
      { kind: "planner", id: "planner-wait", task_id: "wait", can_send: true, status: "waiting_user" },
    ]);
    const navigate = vi.fn();
    await act(async () => root.render(<TasksPage onNavigate={navigate} />));
    await finish(0, page([{ ...task("live", 25), status: "running" }, { ...task("wait", 24), status: "waiting_user" }]));
    const links = [...container.querySelectorAll<HTMLAnchorElement>('a')].filter(a => a.textContent?.includes("Talk to this task"));
    expect(links.map(a => a.getAttribute("href"))).toEqual(["#work/task/live", "#work/task/wait"]);
    await act(async () => links[0].dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each(["completed", "failed", "stopped", "cancelled", "init", "pending", "assigned", "running"])(
    "disables chat for %s without a live Planner and explains why", async status => {
      vi.mocked(fetchChatTargets).mockResolvedValue([{ kind: "planner", id: "planner-idle", task_id: "idle", can_send: false }]);
      const navigate = vi.fn();
      await act(async () => root.render(<TasksPage onNavigate={navigate} />));
      await finish(0, page([{ ...task("idle", 25), status }]));
      const entry = container.querySelector<HTMLElement>('[aria-disabled="true"]')!;
      expect(entry.textContent).toContain("Talk to this task");
      expectChatReason("Only tasks with a running Planner can be chatted with");
      expect(entry.hasAttribute("href")).toBe(false);
      await act(async () => entry.click());
      expect(navigate).not.toHaveBeenCalled();
    },
  );

  it("shows a visible reason while chat availability is loading", async () => {
    vi.mocked(fetchChatTargets).mockImplementationOnce(() => new Promise(() => {}));
    await show();
    await finish(0, page([task("idle", 25)]));
    expectChatReason("Checking chat availability");
    expect(container.querySelector('a[href^="#work/task/"]')).toBeNull();
  });

  it("revokes the entry on a failed availability refresh and recovers on the next read", async () => {
    vi.mocked(fetchChatTargets).mockResolvedValue([{ kind: "planner", id: "planner-live", task_id: "live", can_send: true }]);
    await show();
    await finish(0, page([task("live", 25)]));
    expect(container.querySelector('a[href="#work/task/live"]')).not.toBeNull();
    vi.mocked(fetchChatTargets).mockRejectedValueOnce(new Error("unavailable"));
    await tick(10_000);
    expectChatReason("Chat availability could not be checked");
    expect(container.querySelector('a[href="#work/task/live"]')).toBeNull();
    await tick(10_000);
    expect(container.querySelector('a[href="#work/task/live"]')).not.toBeNull();
  });

  it("does not read the hidden list and refreshes once when visible", async () => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    await show();
    await tick(30_000);
    expect(requests).toHaveLength(0);
    await act(async () => {
      Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(requests).toHaveLength(1);
  });

  it("pauses the list in detail and reloads once on return", async () => {
    await show();
    await finish(0, page([first]));
    await act(async () => root.render(<TasksPage sub="first" />));
    vi.mocked(fetchTasks).mockClear();
    await tick(30_000);
    expect(fetchTasks).not.toHaveBeenCalled();
    await show();
    expect(fetchTasks).toHaveBeenCalledTimes(1);
  });

  it.each([
    { rows: [], defaultKey: null, expected: null },
    { rows: [{ key: "dev", name: "Development", profiles: {}, roles: [], review_panel: null, verification: null }], defaultKey: null, expected: "none" },
    { rows: [{ key: "dev", name: "Development", profiles: { worker: "fixed" }, roles: [], review_panel: { members: ["review_a", "review_b"], accept_when: { all_of: ["review_a", "review_b"] } }, verification: { role: "verify_staging", max_rounds: 2 } }], defaultKey: "dev", expected: "dev" },
  ])("selects a workflow in the create form ($expected)", async ({ rows, defaultKey, expected }) => {
    vi.mocked(fetchWorkflows).mockResolvedValue(rows as Workflow[]);
    vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [{ project_id: "demo", name: "Demo", work_dir: "", default_workflow: defaultKey } as Project], projects_root: "" });
    await show("project=demo");
    await finish(0, page([]));
    await click("New Task");
    const select = container.querySelector<HTMLSelectElement>("#workflow-choice");
    expect(select?.value ?? null).toBe(expected);
    if (expected === "dev") {
      expect(previewWorkflow).toHaveBeenCalledWith("dev", "demo", {});
      expect(container.textContent).toContain("Development（codex/model）；回落至 Backup（claude-code/sonnet）");
      expect(container.textContent).toContain("必需席位：review_a、review_b；建议席位：suggest；验收：全部通过");
      expect(container.textContent).toContain("验证：只读，最多 2 轮");
      const fixed = container.querySelector<HTMLSelectElement>("#new-task-profile-worker")!;
      expect(fixed.disabled).toBe(true);
      expect(fixed.value).toBe("fixed");
    }
    if (expected === "none") {
      await act(async () => { select!.value = "dev"; select!.dispatchEvent(new Event("change", { bubbles: true })); });
      expect(select!.value).toBe("dev");
    }
    const fetcher = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: { task_id: "created", project_id: "demo" } }));
    vi.stubGlobal("fetch", fetcher);
    await fill('textarea[placeholder="Describe what this task should accomplish..."]', "Implement a small change");
    await fill('input[placeholder="~/projects/my-app"]', "/workspace");
    await click("Create");
    const body = JSON.parse(fetcher.mock.calls[0][1]!.body as string);
    expect(body.workflow).toBe(expected === null ? undefined : "dev");
    expect(body.profile_overrides).toBeUndefined();
  });

  const showNavigating = async (query = "") => {
    const render = (q: string): void => {
      root.render(<TasksPage query={q} onNavigate={(_sub, next) => render(next || "")} />);
    };
    await act(async () => render(query));
  };
  const pressed = (label: string) => button(label)?.getAttribute("aria-pressed");

  it("shows the Running filter count and requests it without changing an executing badge", async () => {
    const executing: TaskInfo = { ...first, status: "executing", group: "in_progress" };
    const result = { ...page([executing]), counts: { running: 3, waiting: 1 } };
    await showNavigating("status=all");
    await finish(0, result);
    expect(button("Running3")).toBeDefined();
    expect(button("All4")).toBeDefined();
    expect(pressed("All4")).toBe("true");
    await click("Running3");
    expect(requests[1].filters?.status).toBe("running");
    expect(requests[1].filters?.statuses).toBeUndefined();
    await finish(1, result);
    expect(rows()).toEqual(["first"]);
    expect(container.textContent).toContain("Executing");
    expect(button("Running3")).toBeDefined();
    expect(pressed("Running3")).toBe("true");
  });

  describe("several status filters", () => {
    it("selects every unfinished status when the address has no status, group or schedule", async () => {
      expect([...DEFAULT_STATUS_FILTERS]).toEqual(["init", "running", "waiting", "waiting_user", "awaiting_budget", "pending"]);
      await showNavigating();
      expect(requests[0].filters?.statuses).toEqual([...DEFAULT_STATUS_FILTERS]);
      expect(requests[0].filters?.status).toBeUndefined();
      expect(pressed("All")).toBe("false");
      expect(pressed("Ready")).toBe("true");
      expect(pressed("Running")).toBe("true");
      expect(pressed("Waiting")).toBe("true");
      expect(pressed("Pending")).toBe("true");
      expect(pressed("Failed")).toBe("false");
      // Waiting for you is in the default, and stays hidden while its count is 0.
      expect(button("Waiting for you")).toBeUndefined();
      expect(button("Ready")?.className).toContain("bg-primary");
      expect(button("Failed")?.className).toContain("bg-muted");
    });

    it("toggles a chip on and off the current selection", async () => {
      await showNavigating();
      await click("Failed");
      expect(requests[1].filters?.statuses).toEqual(["init", "running", "waiting", "waiting_user", "awaiting_budget", "pending", "failed"]);
      await click("Ready");
      expect(requests[2].filters?.statuses).toEqual(["running", "waiting", "waiting_user", "awaiting_budget", "pending", "failed"]);
      expect(requests[2].filters?.status).toBeUndefined();
    });

    it("selects only the clicked chip from All, and returns to All when the last chip is cleared", async () => {
      await showNavigating("status=all");
      expect(requests[0].filters?.status).toBeUndefined();
      expect(requests[0].filters?.statuses).toBeUndefined();
      expect(pressed("All")).toBe("true");
      await click("Failed");
      expect(requests[1].filters?.status).toBe("failed");
      expect(requests[1].filters?.statuses).toBeUndefined();
      expect(pressed("Failed")).toBe("true");
      expect(pressed("All")).toBe("false");
      await click("Failed");
      expect(requests[2].filters?.status).toBeUndefined();
      expect(requests[2].filters?.statuses).toBeUndefined();
      expect(pressed("All")).toBe("true");
    });

    it("reads a comma-separated list and a single legacy status", async () => {
      await showNavigating("status=pending,init,running,waiting");
      expect(requests[0].filters?.statuses).toEqual(["init", "running", "waiting", "pending"]);
      await showNavigating("status=failed");
      expect(requests.at(-1)?.filters?.status).toBe("failed");
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
      await showNavigating("status=failed,bogus");
      expect(requests.at(-1)?.filters?.status).toBe("failed");
      await showNavigating("status=all");
      expect(requests.at(-1)?.filters?.status).toBeUndefined();
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
    });

    it("hides an empty Waiting for you chip unless that filter is the only selection", async () => {
      await showNavigating();
      expect(requests[0].filters?.statuses).toContain("waiting_user");
      expect(button("Waiting for you")).toBeUndefined();
      await click("Failed");
      expect(requests[1].filters?.statuses).toEqual(["init", "running", "waiting", "waiting_user", "awaiting_budget", "pending", "failed"]);
      expect(button("Waiting for you")).toBeUndefined();
      await finish(1, { ...page([]), counts: { waiting_user: 0, failed: 1, init: 1 } });
      expect(button("Waiting for you")).toBeUndefined();
      expect(pressed("Failed1")).toBe("true");
      await showNavigating("project=p1");
      await finish(requests.length - 1, { ...page([]), counts: { waiting_user: 2, init: 1 } });
      expect(button("Waiting for you2")).toBeDefined();
      expect(pressed("Waiting for you2")).toBe("true");
      await showNavigating("status=waiting_user");
      expect(requests.at(-1)?.filters?.status).toBe("waiting_user");
      expect(button("Waiting for you")).toBeDefined();
      expect(pressed("Waiting for you")).toBe("true");
    });

    it("lists every task for a group link or a schedule link, and keeps the default on a project link", async () => {
      await showNavigating("group=needs_you&scheduled=include");
      expect(requests[0].filters).toMatchObject({ group: "needs_you" });
      expect(requests[0].filters?.status).toBeUndefined();
      expect(requests[0].filters?.statuses).toBeUndefined();
      expect(requests[0].filters?.excludeScheduled).toBeUndefined();
      expect(pressed("All")).toBe("true");
      expect(pressed("Ready")).toBe("false");

      await showNavigating("group=needs_you");
      expect(requests.at(-1)?.filters?.group).toBe("needs_you");
      expect(requests.at(-1)?.filters?.status).toBeUndefined();
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
      expect(requests.at(-1)?.filters?.excludeScheduled).toBe(true);
      expect(pressed("All")).toBe("true");

      await showNavigating("schedule=sched-1");
      expect(requests.at(-1)?.filters?.scheduleId).toBe("sched-1");
      expect(requests.at(-1)?.filters?.status).toBeUndefined();
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
      expect(requests.at(-1)?.filters?.excludeScheduled).toBeUndefined();
      expect(pressed("All")).toBe("true");

      await showNavigating("scheduled=include");
      expect(requests.at(-1)?.filters?.statuses).toEqual([...DEFAULT_STATUS_FILTERS]);
      expect(requests.at(-1)?.filters?.excludeScheduled).toBeUndefined();

      await showNavigating("project=p1");
      expect(requests.at(-1)?.filters?.projectId).toBe("p1");
      expect(requests.at(-1)?.filters?.statuses).toEqual([...DEFAULT_STATUS_FILTERS]);

      await showNavigating("group=attention&status=failed");
      expect(requests.at(-1)?.filters?.group).toBe("attention");
      expect(requests.at(-1)?.filters?.status).toBe("failed");
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
    });

    it("drops status when All is chosen on a group or a schedule, and applies the default once that chip is cleared", async () => {
      const queries: string[] = [];
      const render = (q: string): void => {
        queries.push(q);
        root.render(<TasksPage query={q} onNavigate={(_sub, next) => render(next || "")} />);
      };
      await act(async () => render("group=needs_you&status=failed"));
      await click("All");
      expect(queries.at(-1)).toBe("group=needs_you");
      expect(requests.at(-1)?.filters?.status).toBeUndefined();
      expect(requests.at(-1)?.filters?.statuses).toBeUndefined();
      expect(pressed("All")).toBe("true");

      await act(async () => render("schedule=sched-1&status=failed"));
      await click("All");
      expect(queries.at(-1)).toBe("schedule=sched-1");

      await act(async () => render("group=needs_you"));
      const clear = container.querySelector<HTMLButtonElement>('button[aria-label="Show all tasks, not only needs you"]');
      expect(clear).toBeTruthy();
      await act(async () => clear!.click());
      expect(queries.at(-1)).not.toContain("group=");
      expect(queries.at(-1)).not.toContain("status=");
      expect(requests.at(-1)?.filters?.group).toBeUndefined();
      expect(requests.at(-1)?.filters?.statuses).toEqual([...DEFAULT_STATUS_FILTERS]);
    });
  });

  describe("hiding tasks created by schedules", () => {
    const scheduled: TaskInfo = { ...task("from-schedule", 21), schedule_id: "sched-1", schedule_name: "Report" };
    const showNavigating = async (query = "") => {
      const render = (q: string): void => {
        root.render(<TasksPage query={q} onNavigate={(_sub, next) => render(next || "")} />);
      };
      await act(async () => render(query));
    };
    const checkbox = () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!;

    it("hides them by default and says how many it hid", async () => {
      await showNavigating();
      expect(requests[0].filters?.excludeScheduled).toBe(true);
      await finish(0, { ...page([first]), hidden_scheduled: 3 });
      expect(checkbox().checked).toBe(true);
      expect(checkbox().disabled).toBe(false);
      expect(container.textContent).toContain("Hide tasks from schedules");
      expect(container.textContent).toContain("3 hidden");
    });

    it("shows them when unchecked, keeps that in the address and refetches without the flag", async () => {
      await showNavigating("project=demo");
      await finish(0, { ...page([first]), hidden_scheduled: 3 });
      await act(async () => checkbox().click());
      expect(requests[1].filters?.excludeScheduled).toBeUndefined();
      expect(requests[1].filters?.projectId).toBe("demo");
      await finish(1, page([first, scheduled]));
      expect(checkbox().checked).toBe(false);
      expect(rows()).toEqual(["first", "from-schedule"]);
      expect(container.textContent).not.toContain("hidden");
      // The address carries scheduled=include, so a reload keeps the choice.
      await act(async () => root.render(<TasksPage query="project=demo&scheduled=include" />));
      expect(checkbox().checked).toBe(false);
      expect(requests.at(-1)?.filters?.excludeScheduled).toBeUndefined();
    });

    it("lists a schedule's own tasks: the box is disabled and the flag is not sent", async () => {
      await showNavigating("schedule=sched-1");
      expect(requests[0].filters?.scheduleId).toBe("sched-1");
      expect(requests[0].filters?.excludeScheduled).toBeUndefined();
      await finish(0, page([scheduled]));
      expect(checkbox().disabled).toBe(true);
      expect(checkbox().checked).toBe(false);
      expect(rows()).toEqual(["from-schedule"]);
    });

    it("does not insert a scheduled task from a live update while hiding them", async () => {
      await showNavigating();
      await finish(0, page([first]));
      await tick(30_000);
      expect(requests).toHaveLength(2);
      await finish(1, page([scheduled, first]));
      expect(rows()).toEqual(["first"]);
    });
  });

  const fill = async (selector: string, value: string) => {
    const field = container.querySelector<HTMLInputElement | HTMLTextAreaElement>(selector)!;
    const prototype = field instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    await act(async () => {
      Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(field, value);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };

  it.each(["", "/tmp/looper-projects"])("creates a new project with blank directories only when projects_root is set (%s)", async (projectsRoot) => {
    vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [], projects_root: projectsRoot });
    const fetcher = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: {
      task_id: "new-task", status: "init", project_id: "new-project", created_at: "2026-10-25T00:00:00Z",
    } }));
    vi.stubGlobal("fetch", fetcher);
    await show();
    await finish(0, page([]));
    await click("New Task");
    expect(container.querySelector<HTMLSelectElement>("#new-task-project")!.selectedOptions[0].textContent)
      .toContain("New project");
    await fill("#new-task-project-name", "Example");
    await fill('textarea[placeholder="Describe what this task should accomplish..."]', "Build an example");
    const projectDir = container.querySelector<HTMLInputElement>("#new-task-project-dir")!;
    const taskDir = container.querySelector<HTMLInputElement>('input[placeholder="~/projects/my-app"], input[placeholder^="Default: a new directory"]')!;
    expect(projectDir.value).toBe("");
    expect(taskDir.value).toBe("");
    expect(button("Create")!.disabled).toBe(!projectsRoot);
    if (projectsRoot) {
      expect(taskDir.placeholder).toBe(`Default: a new directory under ${projectsRoot}`);
      expect(container.textContent).toContain(`Leave empty: Looper creates the new project's directory under ${projectsRoot}.`);
      await click("Create");
      expect(fetcher).toHaveBeenCalledOnce();
      expect(fetcher.mock.calls[0][0]).toBe("/api/v1/tasks/create");
      const body = JSON.parse((fetcher.mock.calls[0][1] as RequestInit).body as string);
      expect(body).toEqual({ requirement: "Build an example", project: { name: "Example" } });
      expect(body).not.toHaveProperty("work_dir");
      expect(body.project).not.toHaveProperty("work_dir");
    } else {
      expect(taskDir.placeholder).toBe("~/projects/my-app");
      expect(container.textContent).toContain("Required: the new project has no default directory.");
      await click("Create");
      expect(fetcher).not.toHaveBeenCalled();
    }
  });

  it.each(["initial", "refresh"])("applies a slow %s response and waits until it settles before polling again", async (pending) => {
    await show();
    if (pending === "refresh") {
      await finish(0, page([first]));
      await tick(3000);
    }
    const current = requests.length - 1;
    await tick(9000);
    await finish(current, page([newest]));
    expect(rows()).toEqual(["newest"]);
    expect(requests).toHaveLength(current + 1);
    await tick(2999);
    expect(requests).toHaveLength(current + 1);
    await tick(1);
    expect(requests).toHaveLength(current + 2);
    await finish(current + 1, page([newest, first]));
    expect(rows()).toEqual(["newest", "first"]);
  });

  it("retries three seconds after a slow failure", async () => {
    await show();
    await tick(7000);
    await act(async () => requests[0].reject(new Error("List unavailable")));
    expect(container.textContent).toContain("List unavailable");
    expect(requests).toHaveLength(1);
    await tick(3000);
    await finish(1, page([first]));
    expect(rows()).toEqual(["first"]);
    expect(container.textContent).not.toContain("List unavailable");
  });

  it.each(["older first", "newer first"])("orders overlapping manual refreshes by applied response: %s", async (order) => {
    await show();
    await click("Refresh");
    if (order === "older first") {
      await finish(0, page([first]));
      expect(rows()).toEqual(["first"]);
      await finish(1, page([newest]));
    } else {
      await finish(1, page([newest]));
      await finish(0, page([first]));
    }
    expect(rows()).toEqual(["newest"]);
  });

  it.each(["first", null])("drops a pending older page when polling changes its cursor to %s", async (cursor) => {
    await show();
    await finish(0, page([first, boundary], "boundary"));
    await click("Load more");
    expect(requests[1].filters?.before).toBe("boundary");
    await tick(3000);
    await finish(2, page([newest, first], cursor));
    await finish(1, page([oldest]));
    expect(rows()).toEqual(["newest", "first"]);
    if (cursor) {
      // Retry from the new boundary: the displaced row must still be reachable exactly once.
      await click("Load more");
      expect(requests[3].filters?.before).toBe("first");
      await finish(3, page([boundary, oldest]));
      expect(rows()).toEqual(["newest", "first", "boundary", "oldest"]);
    } else {
      expect(button("Load more")).toBeUndefined();
    }
  });

  it("accepts an older page if the poll keeps its cursor, deduplicates it and preserves it on later polls", async () => {
    await show();
    await finish(0, page([first, boundary], "boundary"));
    await click("Load more");
    await tick(3000);
    await finish(2, page([newest, first, boundary], "boundary"));
    await finish(1, page([boundary, oldest]));
    expect(rows()).toEqual(["newest", "first", "boundary", "oldest"]);
    await tick(3000);
    await finish(3, page([newest, first], "first"));
    expect(rows()).toEqual(["newest", "first", "boundary", "oldest"]);
    expect(button("Load more")).toBeUndefined();
  });

  it.each(["initial", "refresh", "more"])("rejects a late %s response after a filter change, even after returning to that filter", async (pending) => {
    await show("manager=alpha");
    if (pending !== "initial") {
      await finish(0, page([first], "first"));
      if (pending === "refresh") await tick(3000);
      else await click("Load more");
    }
    const old = requests.length - 1;
    await show("manager=beta");
    const current = requests.length - 1;
    expect(requests[current].filters?.managerId).toBe("beta");
    await finish(current, page([newest]));
    await show("manager=alpha");
    const returned = requests.length - 1;
    await finish(returned, page([boundary]));
    await finish(old, page([oldest], "oldest"));
    expect(rows()).toEqual(["boundary"]);
    expect(button("Load more")).toBeUndefined();
    await tick(3000);
    await finish(returned + 1, page([newest]));
    expect(rows()).toEqual(["newest"]);
  });

  it("locks row actions while pending and deletes an active task without a 500ms sleep, showing errors on failure", async () => {
    await show();
    const active = { ...first, task_id: "active-1", name: "Active task", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    let finishStop!: () => void;
    let rejectDelete!: (err: Error) => void;
    const stopSpy = vi.mocked(stopTask).mockImplementationOnce(
      () => new Promise((resolve) => { finishStop = () => resolve(undefined); }),
    );
    const deleteSpy = vi.mocked(deleteTask).mockImplementationOnce(
      () => new Promise((_resolve, reject) => { rejectDelete = reject; }),
    );

    const deleteIconBtn = container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!;
    await act(async () => { deleteIconBtn.click(); });
    const confirmBtn = button("Confirm")!;
    await act(async () => { confirmBtn.click(); });

    // While stop is in flight, Confirm and Stop buttons are disabled and a second click is ignored.
    expect(stopSpy).toHaveBeenCalledTimes(1);
    expect(confirmBtn.disabled).toBe(true);
    expect(button("Stop")!.disabled).toBe(true);
    await act(async () => { confirmBtn.click(); });
    expect(stopSpy).toHaveBeenCalledTimes(1);

    // Resolving stop immediately invokes deleteTask without waiting for setTimeout(500).
    await act(async () => { finishStop(); });
    expect(deleteSpy).toHaveBeenCalledWith("active-1");

    // Failing delete surfaces a visible alert instead of swallowing the error.
    await act(async () => { rejectDelete(new Error("Delete refused by server")); });
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Delete refused by server");
    expect(button("Confirm")!.disabled).toBe(false);
  });

  it("polls task status and retries delete when an active task is still stopping after stopTask", async () => {
    await show();
    const active = { ...first, task_id: "active-2", name: "Stopping task", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    vi.mocked(stopTask).mockResolvedValueOnce(undefined);
    vi.mocked(deleteTask)
      .mockRejectedValueOnce(new V1Error(400, "task_active", "task is still stopping"))
      .mockResolvedValueOnce(undefined);
    vi.mocked(fetchTaskDetail)
      .mockResolvedValueOnce({ ...active, status: "running", group: "in_progress" } as unknown as TaskDetail)
      .mockResolvedValueOnce({ ...active, status: "stopped", group: "attention" } as unknown as TaskDetail);

    const deleteIconBtn = container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!;
    await act(async () => { deleteIconBtn.click(); });
    await act(async () => { button("Confirm")!.click(); });

    expect(stopTask).toHaveBeenCalledWith("active-2");
    expect(deleteTask).toHaveBeenCalledTimes(1);
    expect(fetchTaskDetail).toHaveBeenCalledTimes(1);

    await tick(200);
    expect(fetchTaskDetail).toHaveBeenCalledTimes(2);
    expect(deleteTask).toHaveBeenCalledTimes(2);
    expect(rows()).toEqual([]);
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it("aborts active-task delete polling cleanly on unmount without calling load or a second delete", async () => {
    await show();
    const active = { ...first, task_id: "active-unmount", name: "Unmount task", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    let rejectDetail!: (err: Error) => void;
    let capturedSignal: AbortSignal | undefined;
    vi.mocked(stopTask).mockResolvedValueOnce(undefined);
    vi.mocked(deleteTask).mockRejectedValueOnce(new V1Error(400, "task_active", "stop the task before deleting"));
    vi.mocked(fetchTaskDetail).mockImplementationOnce((_taskId, signal) => {
      capturedSignal = signal;
      return new Promise((_resolve, reject) => { rejectDetail = reject; });
    });

    await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!.click(); });
    await act(async () => { button("Confirm")!.click(); });
    expect(fetchTaskDetail).toHaveBeenCalledTimes(1);
    expect(capturedSignal?.aborted).toBe(false);

    const loadsBeforeUnmount = requests.length;
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      act(() => { root.unmount(); });
      expect(capturedSignal?.aborted).toBe(true);
      // Late abort rejection after unmount must not trigger state updates or load().
      await act(async () => { rejectDetail(new DOMException("Aborted", "AbortError")); });
      await tick(1000);
      expect(deleteTask).toHaveBeenCalledTimes(1);
      expect(requests.length).toBe(loadsBeforeUnmount);
      expect(errorSpy).not.toHaveBeenCalled();
    } finally {
      errorSpy.mockRestore();
      root = createRoot(container);
    }
  });

  it("surfaces a timeout alert without retrying delete when an active task stays active", async () => {
    await show();
    const active = { ...first, task_id: "active-timeout", name: "Stuck task", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    vi.mocked(stopTask).mockResolvedValueOnce(undefined);
    vi.mocked(deleteTask).mockRejectedValueOnce(new V1Error(400, "task_active", "stop the task before deleting"));
    vi.mocked(fetchTaskDetail).mockResolvedValue({ ...active, status: "running", group: "in_progress" } as unknown as TaskDetail);

    await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!.click(); });
    await act(async () => { button("Confirm")!.click(); });

    await tick(6000);
    expect(deleteTask).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Task is still stopping");
    expect(button("Confirm")!.disabled).toBe(false);
  });

  it("does not retry delete when 400 error lacks typed task_active code", async () => {
    await show();
    const active = { ...first, task_id: "active-wrong-code", name: "Generic 400", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    vi.mocked(stopTask).mockResolvedValueOnce(undefined);
    vi.mocked(deleteTask).mockRejectedValueOnce(new V1Error(400, "invalid", "stop the task before deleting"));

    await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!.click(); });
    await act(async () => { button("Confirm")!.click(); });

    expect(deleteTask).toHaveBeenCalledTimes(1);
    expect(fetchTaskDetail).not.toHaveBeenCalled();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("stop the task before deleting");
  });

  it("surfaces stopTask errors during active-task delete and never calls deleteTask", async () => {
    await show();
    const active = { ...first, task_id: "active-stop-fail", name: "Unstoppable task", status: "running", group: "in_progress" as const };
    await finish(0, page([active]));

    vi.mocked(stopTask).mockRejectedValueOnce(new Error("Stop rejected by server"));

    await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Delete task"]')!.click(); });
    await act(async () => { button("Confirm")!.click(); });

    expect(stopTask).toHaveBeenCalledWith("active-stop-fail");
    expect(deleteTask).not.toHaveBeenCalled();
    expect(fetchTaskDetail).not.toHaveBeenCalled();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Stop rejected by server");
    expect(button("Confirm")!.disabled).toBe(false);
  });

  it("guards Start and Stop against duplicate clicks while pending and surfaces stop errors", async () => {
    await show("status=all");
    const stoppedTask = { ...first, task_id: "stopped-1", name: "Stopped task", status: "stopped", group: "attention" as const };
    const runningTask = { ...newest, task_id: "running-1", name: "Running task", status: "running", group: "in_progress" as const };
    await finish(0, page([stoppedTask, runningTask]));

    let finishStart!: () => void;
    let rejectStop!: (err: Error) => void;
    vi.mocked(startTask).mockImplementationOnce(() => new Promise((resolve) => { finishStart = () => resolve(undefined); }));
    vi.mocked(stopTask).mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectStop = reject; }));

    const startBtn = button("Start")!;
    await act(async () => { startBtn.click(); startBtn.click(); });
    expect(startTask).toHaveBeenCalledTimes(1);
    expect(startBtn.disabled).toBe(true);
    await act(async () => { finishStart(); });
    expect(startBtn.disabled).toBe(false);

    const stopBtn = button("Stop")!;
    await act(async () => { stopBtn.click(); stopBtn.click(); });
    expect(stopTask).toHaveBeenCalledTimes(1);
    expect(stopBtn.disabled).toBe(true);
    await act(async () => { rejectStop(new Error("Stop failed")); });
    expect(stopBtn.disabled).toBe(false);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Stop failed");
  });

  it("renders TasksPage in zh when looper.locale is zh and switches cleanly to en", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    await show("status=all");
    const stoppedTask = { ...first, task_id: "stopped-zh", name: "中文停止任务", status: "stopped", group: "attention" as const };
    await finish(0, { ...page([stoppedTask]), counts: { stopped: 1 } });

    const zhText = container.textContent ?? "";
    expect(zhText).toContain("任务");
    expect(zhText).toContain("新建任务");
    expect(zhText).toContain("刷新");
    expect(zhText).toContain("全部项目");
    expect(zhText).toContain("隐藏定时任务");
    expect(zhText).toContain("已停止");
    expect(zhText).toContain("开始");
    expect(zhText).toContain("从头开始");
    expect(zhText).toContain("归档");
    expect(zhText).toContain("已归档");

    await act(async () => {
      applyLocale("en");
    });
    const enText = container.textContent ?? "";
    expect(enText).toContain("Tasks");
    expect(enText).toContain("New Task");
    expect(enText).toContain("Refresh");
    expect(enText).toContain("All projects");
    expect(enText).toContain("Hide tasks from schedules");
    expect(enText).toContain("Stopped");
    expect(enText).toContain("Archive");
    expect(enText).toContain("Archived");
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("archives a stopped task, falls back to done on 404, and restores via Archived chip without extra fetchTasks calls", async () => {
    expect(ARCHIVABLE_TASK_STATUSES.has("stopped")).toBe(true);
    expect(ARCHIVABLE_TASK_STATUSES.has("draft")).toBe(true);
    expect(ARCHIVABLE_TASK_STATUSES.has("init")).toBe(true);
    expect(ARCHIVABLE_TASK_STATUSES.has("failed")).toBe(true);
    expect(ARCHIVABLE_TASK_STATUSES.has("cancelled")).toBe(true);
    expect(ARCHIVABLE_TASK_STATUSES.has("completed")).toBe(true);

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    await show("status=all");
    const stoppedTask = { ...first, task_id: "stopped-archive-1", name: "可归档停止任务", status: "stopped", group: "attention" as const };
    await finish(0, { ...page([stoppedTask]), counts: { stopped: 1 } });
    const fetchTasksCountBefore = vi.mocked(fetchTasks).mock.calls.length;

    const apiCalls: { url: string; body: unknown }[] = [];
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : null;
      apiCalls.push({ url, body });
      if (url === "/api/v1/tasks/archive") {
        return new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "Not found" } }), { status: 404 });
      }
      if (url === "/api/v1/tasks/done" || url === "/api/v1/tasks/unarchive") {
        return Response.json({ status: "ok", result: { ok: true } });
      }
      if (url === "/api/v1/tasks/archived_list") {
        return Response.json({ status: "ok", result: { tasks: [stoppedTask] } });
      }
      return Response.json({ status: "ok", result: {} });
    });
    vi.stubGlobal("fetch", fetcher);

    const archiveBtn = button("归档");
    expect(archiveBtn).toBeDefined();
    await act(async () => { archiveBtn!.click(); });

    expect(apiCalls.map((c) => c.url)).toEqual(["/api/v1/tasks/archive", "/api/v1/tasks/done"]);
    expect(apiCalls[0].body).toEqual({ task_id: "stopped-archive-1" });
    expect(container.textContent).not.toContain("可归档停止任务");
    expect(vi.mocked(fetchTasks).mock.calls.length).toBe(fetchTasksCountBefore);

    const archivedChip = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("已归档"));
    expect(archivedChip).toBeDefined();
    await act(async () => { archivedChip!.click(); });

    expect(apiCalls.some((c) => c.url === "/api/v1/tasks/archived_list")).toBe(true);
    expect(container.textContent).toContain("可归档停止任务");
    expect(vi.mocked(fetchTasks).mock.calls.length).toBe(fetchTasksCountBefore);

    const restoreBtn = button("恢复");
    expect(restoreBtn).toBeDefined();
    await act(async () => { restoreBtn!.click(); });

    expect(apiCalls.some((c) => c.url === "/api/v1/tasks/unarchive")).toBe(true);
    expect(container.textContent).toContain("暂无已归档任务");
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });
});
