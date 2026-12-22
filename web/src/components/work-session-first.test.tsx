// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectBotSessionsCard } from "@/components/project-bot-sessions-card";
import { SessionProjectPicker } from "@/components/session-project-picker";
import { WorkAgentTranscript } from "@/components/work-agent-transcript";
import { WorkList } from "@/components/work-list";
import { buildWorkerHierarchy, WorkSessionTree } from "@/components/work-session-tree";
import { botSessionHref } from "@/lib/api-sessions";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import { useProjects } from "@/lib/use-projects";
import { workSelection } from "@/lib/work";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import type { Project } from "@/lib/api";

vi.mock("@/lib/use-projects", () => ({ useProjects: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const PROJECTS = [
  {
    project_id: "proj-alpha",
    name: "Alpha Repo",
    description: "Primary backend",
    work_dir: "/tmp/alpha",
    task_count: 2,
    active_count: 1,
    created_at: "2026-12-01T00:00:00Z",
  },
  {
    project_id: "proj-beta",
    name: "Beta SDK",
    description: "Companion client",
    work_dir: "/tmp/beta",
    task_count: 1,
    active_count: 0,
    created_at: "2026-12-02T00:00:00Z",
  },
] as unknown as Project[];

let host: HTMLDivElement;
let root: Root;

async function settle(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function makeWorker(overrides: Partial<LiveWorkerSummary>): LiveWorkerSummary {
  return {
    dispatch_id: "lw-1",
    task_id: "task-1",
    manager_id: "manager",
    seat_key: "worker-1",
    role_kind: "work",
    role_key: "worker",
    role_charter: "",
    title: "Worker 1",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "shared",
    work_dir: "/tmp/alpha",
    owned_paths: [],
    turn_count: 1,
    cached_input_tokens: 0,
    total_input_tokens: 0,
    cache_hit_ratio: 0,
    review_mode: "on_demand",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: null,
    files_modified: [],
    keep_open: false,
    idle_expires_at: null,
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    ended_at: null,
    ...overrides,
  };
}

function mockJson(payload: unknown, status = 200) {
  const normalized =
    payload && typeof payload === "object" && "ok" in payload && !("status" in payload)
      ? { status: "ok", result: (payload as { result?: unknown }).result }
      : payload;
  return new Response(JSON.stringify(normalized), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Session-First Workbench Components", () => {
  beforeEach(() => {
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    vi.mocked(useProjects).mockReturnValue({
      projects: PROJECTS,
      projectsRoot: "/tmp",
      error: "",
      reload: vi.fn().mockResolvedValue(undefined),
    });
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    host.remove();
    vi.restoreAllMocks();
  });

  it("renders recursive Depth 1..4 WorkSessionTree with cross-project badge, toggle, and click at Depth 3", async () => {
    const selected: string[] = [];
    const flat: LiveWorkerSummary[] = [
      makeWorker({ dispatch_id: "lw-d1", seat_key: "lead-backend", parent_dispatch_id: null, tree_depth: 1, project_id: "proj-alpha" }),
      makeWorker({ dispatch_id: "lw-d2", seat_key: "sdk-worker", parent_dispatch_id: "lw-d1", tree_depth: 2, project_id: "proj-beta" }),
      makeWorker({ dispatch_id: "lw-d3", seat_key: "test-runner", parent_dispatch_id: "lw-d2", tree_depth: 3, project_id: "proj-beta" }),
      makeWorker({ dispatch_id: "lw-d4", seat_key: "lint-check", parent_dispatch_id: "lw-d3", tree_depth: 4, project_id: "proj-beta" }),
    ];
    const projectNames = new Map<string, string>([
      ["proj-alpha", "Alpha Repo"],
      ["proj-beta", "Beta SDK"],
    ]);
    const tree = buildWorkerHierarchy(flat, projectNames);

    await act(async () => {
      root.render(
        <WorkSessionTree
          nodes={tree}
          taskId="task-1"
          rootProjectId="proj-alpha"
          isCurrentTask={true}
          selectedDispatchId="lw-d3"
          onSelectWorker={(node) => selected.push(node.dispatch_id)}
        />,
      );
    });

    expect(host.querySelector('[data-session-worker-node="lw-d1"]')?.getAttribute("data-tree-depth")).toBe("1");
    expect(host.querySelector('[data-session-worker-node="lw-d3"]')?.getAttribute("data-tree-depth")).toBe("3");
    expect(host.querySelector('[data-session-worker-node="lw-d4"]')?.getAttribute("data-tree-depth")).toBe("4");

    const d1Node = host.querySelector('[data-session-worker-node="lw-d1"]')!;
    const d2Node = host.querySelector('[data-session-worker-node="lw-d2"]')!;
    expect(d1Node.querySelector('[data-worker-project-badge="proj-alpha"]')).toBeNull();
    expect(d2Node.querySelector('[data-worker-project-badge="proj-beta"]')?.textContent).toContain("Beta SDK");

    const d3Link = host.querySelector('a[data-live-worker-dispatch="lw-d3"]') as HTMLAnchorElement;
    await act(async () => {
      d3Link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    });
    expect(selected).toEqual(["lw-d3"]);

    const toggleD2 = host.querySelector('[data-worker-branch-toggle="lw-d2"]') as HTMLButtonElement;
    await act(async () => {
      toggleD2.click();
    });
    expect(host.querySelector('[data-session-worker-node="lw-d3"]')).toBeNull();
  });

  it("SessionProjectPicker binds, rebinds, and clears mutable session.project_id via sessions.update", async () => {
    const updatePayloads: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/sessions/get")) {
        return mockJson({
          ok: true,
          result: {
            session: {
              bot_id: "manager",
              session_key: "workspace:web:ws-123",
              project_id: null,
            },
          },
        });
      }
      if (url.endsWith("/api/v1/sessions/update")) {
        updatePayloads.push(body);
        return mockJson({
          ok: true,
          result: {
            session: {
              bot_id: "manager",
              session_key: "workspace:web:ws-123",
              project_id: body.project_id ?? null,
            },
          },
        });
      }
      return mockJson({ ok: true, result: {} });
    });

    await act(async () => {
      root.render(
        <SessionProjectPicker
          botId="manager"
          sessionKey="workspace:web:ws-123"
          projects={PROJECTS}
        />,
      );
    });
    await settle();

    const select = host.querySelector("[data-session-project-picker]") as HTMLSelectElement;
    expect(select).not.toBeNull();
    expect(select.value).toBe("");

    await act(async () => {
      select.value = "proj-alpha";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await settle();
    expect(updatePayloads).toHaveLength(1);
    expect(updatePayloads[0]).toMatchObject({
      bot_id: "manager",
      session_key: "workspace:web:ws-123",
      project_id: "proj-alpha",
    });

    await act(async () => {
      select.value = "";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await settle();
    expect(updatePayloads).toHaveLength(2);
    expect(updatePayloads[1]).toMatchObject({
      bot_id: "manager",
      session_key: "workspace:web:ws-123",
      project_id: null,
    });
  });

  it("WorkAgentTranscript keeps composer Always-Resumable and calls sessions.send when canSendToPlanner is false", async () => {
    const sentPayloads: Array<Record<string, unknown>> = [];
    const onSent = vi.fn();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/v1/runs/list") || url.includes("llm_records")) {
        return mockJson({ ok: true, result: { records: [] } });
      }
      if (url.endsWith("/api/v1/sessions/send")) {
        sentPayloads.push(JSON.parse(String(init?.body ?? "{}")));
        return mockJson({
          ok: true,
          result: {
            correlation_id: "corr-handoff",
            bot_id: "bot-alarm",
            session_key: "task:web:task-99",
            session_id: "task:web:task-99",
            auto_restored: false,
            handed_off: true,
          },
        });
      }
      return mockJson({ ok: true, result: {} });
    });

    await act(async () => {
      root.render(
        <WorkAgentTranscript
          taskId="task-99"
          botId="bot-alarm"
          agent={{ id: "worker-abc", kind: "worker", name: "worker-abc", can_send: false }}
          canSendToPlanner={false}
          onSentToPlanner={onSent}
        />,
      );
    });
    await settle();

    const input = host.querySelector('input[type="text"]') as HTMLInputElement;
    expect(input).not.toBeNull();
    expect(input.disabled).toBe(false);

    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    await act(async () => {
      setter?.call(input, "请补充监控指标检查");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const form = host.querySelector("form") as HTMLFormElement;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await settle();

    expect(sentPayloads).toHaveLength(1);
    expect(sentPayloads[0]).toMatchObject({
      bot_id: "bot-alarm",
      session_key: "task:web:task-99",
    });
    expect(String(sentPayloads[0].text)).toContain("请补充监控指标检查");
    expect(onSent).toHaveBeenCalledTimes(1);
  });

  it("ProjectBotSessionsCard renders cross-Bot breakdown and cross-repo worker match badge", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/v1/projects/work_summary")) {
        return mockJson({
          ok: true,
          result: {
            project: { project_id: "proj-alpha", name: "Alpha Repo", description: "", work_dir: "/tmp/alpha" },
            counts: { needs_you: 1, working: 2, idle: 0, active: 3, archived: 1 },
            bots_breakdown: [
              { bot_id: "manager", bot_name: "秘书", active_sessions: 2, archived_sessions: 0, active_workers: 1, cost_usd: 0.1 },
              { bot_id: "bot-qa", bot_name: "QA Bot", active_sessions: 1, archived_sessions: 1, active_workers: 1, cost_usd: 0.2 },
            ],
            active_worktrees: [
              { dispatch_id: "lw-wt1", bot_id: "bot-qa", session_key: "workspace:web:ws-1", seat_key: "qa-seat", state: "working", work_dir: "/tmp/wt1", updated_at: null },
            ],
            sessions: [
              {
                bot_id: "bot-qa",
                bot_name: "QA Bot",
                session_key: "workspace:web:ws-1",
                chat_session_id: "ws-1",
                kind: "workspace",
                channel: "web",
                title: "Fix flaky integration",
                project_id: "proj-beta",
                project_name: "Beta SDK",
                worker_project_ids: ["proj-alpha"],
                lifecycle_state: "active",
                runtime_state: "working",
                status: "working",
                match_kind: "worker",
                last_error: null,
                primary_work_dir: null,
                worktree_path: null,
                worktree_branch: null,
                auto_archive_idle_seconds: null,
                legacy_task_id: null,
                task_status: null,
                coordinator_mode: null,
                waiting_gates: 0,
                active_worker_count: 1,
                total_worker_count: 1,
                created_at: null,
                last_active_at: null,
                archived_at: null,
              },
            ],
            archived_sessions: [],
          },
        });
      }
      return mockJson({ ok: true, result: {} });
    });

    await act(async () => {
      root.render(<ProjectBotSessionsCard project={PROJECTS[0]} />);
    });
    await settle();

    expect(host.textContent).toContain("Fix flaky integration");
    const breakdown = host.querySelector("[data-project-bots-breakdown]") as HTMLElement;
    expect(breakdown.textContent).toContain("QA Bot");
    expect(host.textContent).toMatch(/跨仓子会话|Cross-repo/);
    const worktreesDetails = host.querySelector("details[data-project-active-worktrees]") as HTMLDetailsElement;
    expect(worktreesDetails).not.toBeNull();
    expect(worktreesDetails.open).toBe(false);
    expect(worktreesDetails.textContent).toContain("qa-seat");

    const sessionLink = host.querySelector('a[href^="#work/"]') as HTMLAnchorElement;
    expect(sessionLink.getAttribute("href")).toBe("#work/manager/bot-qa/session/ws-1");
  });

  it("botSessionHref matches workSelection for default manager, named bot, and legacy task", () => {
    const defaultHref = botSessionHref({ bot_id: "manager", chat_session_id: "ws-1", legacy_task_id: null });
    expect(defaultHref).toBe("#work/manager/session/ws-1");
    expect(workSelection(defaultHref.replace(/^#work\//, ""))).toEqual({
      kind: "manager",
      managerId: "manager",
      sessionId: "ws-1",
    });

    const botHref = botSessionHref({ bot_id: "bot-qa", chat_session_id: "ws-2", legacy_task_id: null });
    expect(botHref).toBe("#work/manager/bot-qa/session/ws-2");
    expect(workSelection(botHref.replace(/^#work\//, ""))).toEqual({
      kind: "manager",
      managerId: "bot-qa",
      sessionId: "ws-2",
    });

    const taskHref = botSessionHref({ bot_id: "manager", chat_session_id: "task-9", legacy_task_id: "task-9" });
    expect(taskHref).toBe("#work/task/task-9");
    expect(workSelection(taskHref.replace(/^#work\//, ""))).toEqual({
      kind: "task",
      taskId: "task-9",
    });
  });

  it("ProjectBotSessionsCard surfaces retryable + dismissible alert on 500 error instead of hiding", async () => {
    let attempt = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/v1/projects/work_summary")) {
        attempt += 1;
        if (attempt === 1) {
          return new Response(JSON.stringify({ status: "error", error: { code: "internal", message: "DB unavailable" } }), { status: 500 });
        }
        return mockJson({
          ok: true,
          result: {
            project: { project_id: "proj-alpha", name: "Alpha Repo", description: "", work_dir: "/tmp/alpha" },
            counts: { needs_you: 0, working: 0, idle: 0, active: 0, archived: 0 },
            bots_breakdown: [],
            active_worktrees: [],
            sessions: [],
            archived_sessions: [],
          },
        });
      }
      return mockJson({ ok: true, result: {} });
    });

    await act(async () => {
      root.render(<ProjectBotSessionsCard project={PROJECTS[0]} />);
    });
    await settle();

    const alert = host.querySelector('[data-project-bot-sessions-error]') as HTMLElement;
    expect(alert).not.toBeNull();
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain("DB unavailable");

    const retryBtn = [...alert.querySelectorAll("button")].find((b) => /重试|Retry/.test(b.textContent ?? ""))!;
    await act(async () => {
      retryBtn.click();
    });
    await settle();

    expect(host.querySelector("[data-project-bot-sessions-error]")).toBeNull();
    expect(attempt).toBe(2);
  });

  it("WorkAgentTranscript renders English UI cleanly without hardcoded Chinese strings", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    await act(async () => {
      applyLocale("en");
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/v1/runs/list") || url.includes("llm_records")) {
        return mockJson({ ok: true, result: { records: [] } });
      }
      return mockJson({ ok: true, result: {} });
    });

    await act(async () => {
      root.render(
        <WorkAgentTranscript
          taskId="task-en"
          botId="manager"
          agent={{ id: "worker-1", kind: "worker", name: "worker-1", can_send: true, instruction: "Check logs" }}
          canSendToPlanner={true}
          onSentToPlanner={() => {}}
        />,
      );
    });
    await settle();

    expect(host.textContent).toContain("Step instruction");
    expect(host.textContent).toContain("No transcript output yet");
    expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    await act(async () => {
      applyLocale("zh");
    });
  });

  it("WorkList Bots <-> Projects lens switcher renders mutually exclusive tabpanels with keyboard switching and worker navigation", async () => {
    const selectedSessions: Array<[string, string]> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/v1/sessions/list")) {
        return mockJson({
          ok: true,
          result: {
            items: [
              {
                bot_id: "bot-qa",
                bot_name: "QA Bot",
                session_key: "workspace:web:ws-qa",
                chat_session_id: "ws-qa",
                kind: "workspace",
                channel: "web",
                title: "QA Workspace",
                project_id: "proj-alpha",
                project_name: "Alpha Repo",
                worker_project_ids: [],
                lifecycle_state: "active",
                runtime_state: "working",
                status: "working",
                last_error: null,
                primary_work_dir: null,
                worktree_path: null,
                worktree_branch: null,
                auto_archive_idle_seconds: null,
                legacy_task_id: null,
                task_status: null,
                coordinator_mode: null,
                waiting_gates: 0,
                active_worker_count: 1,
                total_worker_count: 1,
                created_at: null,
                last_active_at: null,
                archived_at: null,
              },
            ],
            next_cursor: null,
          },
        });
      }
      if (url.endsWith("/api/v1/sessions/tree")) {
        return mockJson({
          ok: true,
          result: {
            root: {
              node_kind: "bot_session",
              bot_id: "bot-qa",
              bot_name: "QA Bot",
              session_key: "workspace:web:ws-qa",
              chat_session_id: "ws-qa",
              title: "QA Workspace",
              project_id: "proj-alpha",
              project_name: "Alpha Repo",
              lifecycle_state: "active",
              runtime_state: "working",
              legacy_task_id: null,
              tree_depth: 0,
              children: [
                {
                  node_kind: "worker_session",
                  dispatch_id: "lw-ws-1",
                  parent_dispatch_id: null,
                  seat_key: "qa-worker",
                  role_kind: "work",
                  role_key: "worker",
                  title: "QA Worker",
                  state: "working",
                  work_dir: "/tmp/alpha",
                  worktree_mode: "shared",
                  project_id: "proj-alpha",
                  project_name: "Alpha Repo",
                  tree_depth: 1,
                  turn_count: 1,
                  cost_usd: 0,
                  last_outcome: null,
                  last_summary: null,
                  updated_at: null,
                  children: [],
                },
              ],
            },
            total_workers: 1,
            active_workers: 1,
            max_depth_reached: 1,
          },
        });
      }
      return mockJson({ ok: true, result: { tasks: [], items: [], sessions: [], managers: [], targets: [], specialists: [] } });
    });

    await act(async () => {
      root.render(
        <WorkList
          selection={{ kind: "manager", managerId: "manager" }}
          preferredProjectId={null}
          onOpenTask={() => {}}
          onOpenManager={() => {}}
          onSelectSession={(bid, sid) => selectedSessions.push([bid, sid])}
          onFinder={() => {}}
          onFind={() => {}}
        />,
      );
    });
    await settle();

    const botsTab = host.querySelector('[data-work-lens="bots"]') as HTMLButtonElement;
    const projectsTab = host.querySelector('[data-work-lens="projects"]') as HTMLButtonElement;
    expect(botsTab).not.toBeNull();
    expect(botsTab.getAttribute("aria-selected")).toBe("true");
    expect(botsTab.getAttribute("aria-controls")).toBe("work-lens-panel-bots");
    expect(host.querySelector("#work-lens-panel-bots[role='tabpanel']")).not.toBeNull();
    expect(host.querySelector("[data-projects-lens-panel]")).toBeNull();

    await act(async () => {
      botsTab.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    });
    await settle();

    expect(projectsTab.getAttribute("aria-selected")).toBe("true");
    expect(projectsTab.getAttribute("aria-controls")).toBe("work-lens-panel-projects");
    expect(window.localStorage.getItem("looper.work.lens")).toBe("projects");
    expect(host.querySelector("#work-lens-panel-projects[role='tabpanel']")).not.toBeNull();
    expect(host.querySelector("[data-projects-lens-panel]")).not.toBeNull();
    expect(host.querySelector("#work-lens-panel-bots")).toBeNull();
    expect(host.querySelector('[data-project-tree-item="proj-alpha"]')).toBeNull();

    // Expand proj-alpha, expand worker tree, verify real navigable href and onSelectWorker callback.
    const expandProjectBtn = host.querySelector('[data-projects-lens-item="proj-alpha"] button') as HTMLButtonElement;
    await act(async () => {
      expandProjectBtn.click();
    });
    await settle();

    const expandWorkerBtn = host.querySelector('[data-project-cross-bot-sessions="proj-alpha"] button[aria-expanded="false"]') as HTMLButtonElement;
    expect(expandWorkerBtn).not.toBeNull();
    await act(async () => {
      expandWorkerBtn.click();
    });
    await settle();

    expect(expandWorkerBtn.getAttribute("aria-expanded")).toBe("true");
    const workerLink = host.querySelector('a[data-live-worker-dispatch="lw-ws-1"]') as HTMLAnchorElement;
    expect(workerLink).not.toBeNull();
    expect(workerLink.getAttribute("href")).toBe("#work/manager/bot-qa/session/ws-qa");
    await act(async () => {
      workerLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
    });
    expect(selectedSessions).toEqual([["bot-qa", "ws-qa"]]);
  });
});
