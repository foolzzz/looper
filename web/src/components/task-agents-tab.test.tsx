import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { StepRunsTable, TaskAgentsSummary, TaskAgentsTab, stepRuns } from "@/components/task-agents-tab";
import type { LlmRecord, SettingSource, TaskAdvisorView, TaskAgents, TaskDetail, TaskStep } from "@/lib/api";

const profile = (name: string, effort: string | null = null) => ({
  value: { profile_id: name, name, model: "m", effort, runtime: "r", provider: "p" },
  source: "role" as const,
});
const mode = (value: "append" | "replace", source: "task" | "role" | "builtin" = "builtin") => ({ value, source });
const limit = (value: number) => ({ value, source: "role" as const, task: null, default: { value, source: "role" as const } });

function agents(editable: boolean): TaskAgents {
  return {
    concurrency_max: 64,
    editable,
    roles: {
      planner: { profile: profile("claude-code/opus"), runtime_type: "claude-code", system_prompt_mode: mode("replace") },
      worker: { profile: profile("codex/gpt-5", "high"), runtime_type: "codex", system_prompt_mode: mode("append"),
                concurrency: limit(2) },
      reviewer: { profile: profile("claude-code/sonnet"), runtime_type: "claude-code",
                  system_prompt_mode: mode("append", "task"), concurrency: limit(1) },
    },
  };
}

const step = (id: string, step_index: number) => ({ id, step_index, step_key: id, instruction: `do ${id}` }) as TaskStep;
const STEPS = [step("s1", 0), step("s2", 1)];

function record(
  id: number,
  agent_id: string,
  step_id: string,
  source: SettingSource,
  extra: { created_at?: string; task_role?: { id: string; kind: "work" | "review"; version: number } } = {},
): LlmRecord {
  return {
    id,
    agent_id,
    status: "completed",
    created_at: extra.created_at ?? `2026-10-16T10:00:0${id}+00:00`,
    metadata: {
      step_id,
      presentation: { sources: { profile: { code: source, label: null } } },
      profile: {
        id: "codex/gpt-5",
        name: "codex/gpt-5",
        model: "gpt-5",
        runtime: { id: "codex", name: "codex", type: "codex" },
        provider: { id: "openai", name: "openai", auth: "oauth" },
        source,
      },
      ...(extra.task_role ? { prompt_layers: { task_role: extra.task_role } } : {}),
    },
  } as LlmRecord;
}

const text = (html: string) => html.replace(/<[^>]+>/g, "");

describe("TaskAgentsSummary", () => {
  it("names each role's Agent Profile on one line that opens the Agents tab", () => {
    const html = renderToStaticMarkup(<TaskAgentsSummary agents={agents(true)} onOpen={() => {}} />);
    expect(html.startsWith("<button")).toBe(true);
    for (const line of ["Planner: claude-code/opus", "Worker: codex/gpt-5 · high", "Reviewer: claude-code/sonnet", "Agents"]) {
      expect(text(html)).toContain(line);
    }
  });
});

// Each role's records, as the API answers for it; a run's role is the one it was read as, whatever its id says.
const runsOf = ({ worker = [], reviewer = [] }: { worker?: LlmRecord[]; reviewer?: LlmRecord[] }) => ({ worker, reviewer });

describe("stepRuns", () => {
  it.each([
    ["a Worker", "worker", record(1, "run-a", "s1", "role_project"), { role: "Worker", source: "role in project" }],
    ["a Reviewer", "reviewer", record(2, "run-b", "s1", "project"), { role: "Reviewer", source: "project" }],
    [
      "a run as a role the Planner defined",
      "worker",
      record(3, "run-c", "s2", "task_role", { task_role: { id: "tester", kind: "work", version: 2 } }),
      { role: "tester · work", definedRole: true, source: "role the Planner defined" },
    ],
    [
      "a run on the Planner's choice for its step",
      "reviewer",
      record(4, "run-d", "s2", "planner_step"),
      { role: "Reviewer", source: "Planner's choice for this step" },
    ],
  ] as const)("names %s's role, Agent Profile and source", (_, role, run, expected) => {
    const [row] = stepRuns(STEPS, runsOf({ [role]: [run] }));
    expect(row).toMatchObject({ id: run.id, agentId: run.agent_id, profile: "codex/gpt-5", definedRole: false, ...expected });
    expect(row.step?.id).toBe(run.metadata?.step_id);
  });

  it("lists the runs by step in plan order, then by start, and a step not in the plan now last", () => {
    const runs = stepRuns(STEPS, runsOf({
      worker: [
        record(1, "worker-gone", "s0-replaced", "role"),
        record(3, "worker-s2", "s2", "role", { created_at: "2026-10-16T10:01:00+00:00" }),
        record(4, "worker-s1", "s1", "role"),
      ],
      reviewer: [record(2, "reviewer-s2", "s2", "role", { created_at: "2026-10-16T10:05:00+00:00" })],
    }));
    expect(runs.map((run) => [run.agentId, run.step?.id ?? null])).toEqual([
      ["worker-s1", "s1"],
      ["worker-s2", "s2"],
      ["reviewer-s2", "s2"],
      ["worker-gone", null],
    ]);
  });

  it("links each row to that run's history", () => {
    const html = renderToStaticMarkup(<StepRunsTable runs={stepRuns(STEPS, runsOf({ worker: [record(1, "worker-a", "s1", "role")] }))} taskId="t1" />);
    expect(html).toContain('href="#history/worker-a?task=t1"');
  });
});

describe("TaskAgentsTab", () => {
  const task = (editable: boolean) =>
    ({ task_id: "t1", project_id: "p1", status: editable ? "running" : "completed", steps: STEPS, roles: [], agents: agents(editable) }) as unknown as TaskDetail;

  it("edits the roles' profiles and limits while the task can run", () => {
    const html = renderToStaticMarkup(<TaskAgentsTab task={task(true)} onAgents={() => {}} />);
    expect(html).toContain("<select");
    expect(html).toContain("<input");
  });

  it("shows a completed task's profiles and limits without a control to change them", () => {
    const html = renderToStaticMarkup(<TaskAgentsTab task={task(false)} onAgents={() => {}} />);
    expect(html).not.toContain("<select");
    expect(html).not.toContain("<input");
    expect(html).not.toContain("<button");
    for (const line of ["claude-code/opus", "codex/gpt-5 · high", "claude-code/sonnet", "The task has completed"]) {
      expect(text(html)).toContain(line);
    }
  });

  it("limits only the Worker and the Reviewer, each with where its limit comes from and the default as placeholder", () => {
    const base = agents(true);
    const withLimits: TaskAgents = {
      ...base,
      roles: {
        ...base.roles,
        worker: { ...base.roles.worker, concurrency: { value: 4, source: "task", task: 4, default: { value: 16, source: "role" } } },
        reviewer: { ...base.roles.reviewer, concurrency: { value: 8, source: "builtin", task: null, default: { value: 8, source: "builtin" } } },
      },
    };
    const html = renderToStaticMarkup(<TaskAgentsTab task={{ ...task(true), agents: withLimits }} onAgents={() => {}} />);
    const [, planner, worker, reviewer] = html.split("<h4");
    // The Planner's row shows its Agent Profile and nothing else: no limit, no field.
    expect(planner).toContain(">Planner</h4>");
    expect(text(planner).match(/Now:/g)).toHaveLength(1);
    expect(planner).not.toContain("<input");
    expect(text(worker)).toContain("Now: 4 · this task");
    expect(worker).toContain('placeholder="Default: 16"');
    expect(text(reviewer)).toContain("Now: 8 · built-in default");
    expect(reviewer).toContain('placeholder="Default: 8"');
  });

  it("names a limit from the role layer as the Settings → Roles default", () => {
    const html = renderToStaticMarkup(<TaskAgentsTab task={task(false)} onAgents={() => {}} />);
    expect(text(html)).toContain("Now: 2 · Settings → Roles default");
  });

  it("lists the Planner's roles with their profiles, marking one the project no longer allows", () => {
    const role = (id: string, allowed: boolean) => ({ id, kind: "work", profile: { profile_id: id, name: `${id}-profile`, allowed } });
    const html = renderToStaticMarkup(
      <TaskAgentsTab task={{ ...task(true), roles: [role("tester", true), role("fe_rd", false)] } as TaskDetail} onAgents={() => {}} />,
    );
    const rows = text(html).split("Roles the Planner defined")[1];
    expect(rows).toMatch(/tester.*Work.*Profile tester-profile(?!not allowed now).*fe_rd.*Work.*Profile fe_rd-profilenot allowed now/);
  });

  it("omits the advisor row when the project has advisor off, and renders all typed advisor states when on", () => {
    const offHtml = renderToStaticMarkup(<TaskAgentsTab task={task(true)} onAgents={() => {}} />);
    expect(offHtml).not.toContain("data-task-advisor-row");

    const baseProfile = { profile_id: "p-opus", name: "claude-code/opus", model: "opus", effort: null, runtime: "Claude Code", provider: "Anthropic" };
    const compat = [
      { profile_id: "p-opus", name: "claude-code/opus", compatible: true, reasons: [] },
      { profile_id: "p-bad", name: "unpriced/bad", compatible: false, reasons: ["price_blocks_cap"] },
    ];
    const baseAdvisor: TaskAdvisorView = {
      state: null,
      code: null,
      reason: null,
      legacy: false,
      profile: baseProfile,
      source: "planner",
      default_profile: baseProfile,
      default_source: "builtin",
      compatible_profiles: compat,
      advice_check: { override_profile_id: null, profile: baseProfile, source: "builtin", compatible_profiles: compat },
    };

    const cases: { label: string; patch: Partial<TaskAdvisorView>; expectText: string }[] = [
      { label: "pending", patch: { state: "pending", profile: null, source: "pending" }, expectText: "等待规划者初始化" },
      { label: "planner", patch: { state: "planner", source: "planner", reason: "fits cap" }, expectText: "规划者初始化" },
      { label: "user", patch: { state: "user", source: "user" }, expectText: "用户设置" },
      { label: "off", patch: { state: "off", profile: null, source: "off", code: "declined", reason: "none fits" }, expectText: "declined" },
      { label: "defaulted", patch: { state: "defaulted", source: "builtin", code: "not_chosen" }, expectText: "not_chosen" },
      { label: "defaulted-incompatible", patch: {
        state: "defaulted", source: "project", code: "not_chosen", default_source: "project",
        error: "project default advisor Agent Profile 'def/bad' cannot run advisor: provider_disabled",
        reasons: ["provider_disabled"],
        default_error: "project default advisor Agent Profile 'def/bad' cannot run advisor: provider_disabled",
        default_reasons: ["provider_disabled"],
      }, expectText: "Provider 已停用" },
      { label: "legacy", patch: { state: null, legacy: true, source: "builtin" }, expectText: "升级前任务" },
    ];
    for (const item of cases) {
      const withAdvisor: TaskAgents = { ...agents(true), advisor: { ...baseAdvisor, ...item.patch } };
      const html = renderToStaticMarkup(<TaskAgentsTab task={{ ...task(true), agents: withAdvisor }} onAgents={() => {}} />);
      expect(html).toContain("data-task-advisor-row");
      expect(html).not.toContain("chosen for this task");
      expect(text(html)).toContain(item.expectText);
      expect(html).toContain("disabled");
    }
  });
});


it("groups explorer runs under the run that spawned them and leaves the off path unchanged", () => {
  const task = { task_id: "tree-task", steps: STEPS } as TaskDetail;
  const parent = record(1, "worker-parent", "s1", "role");
  const base = { planner: [], worker: [parent], reviewer: [], consults: [] };
  const render = (runs: typeof base & { explorers?: { record: LlmRecord; parentId: number | null }[] }) =>
    renderToStaticMarkup(<TaskAgentsTab task={task} runs={runs} onAgents={() => {}} />);
  expect(render(base)).toBe(render({ ...base, explorers: [] }));
  const html = render({ ...base, explorers: [{ record: record(2, "explorer-child", "s1", "role"), parentId: 1 }] });
  expect(html).toContain("Sub-agent runs");
  expect(html).toContain('aria-label="Runs run 1 started"');
  expect(html).toContain("explorer-child");
});

it.each(["advisor", "advice_check"] as const)("labels an explorer's %s parent with its recorded kind", (kind) => {
  const task = { task_id: "tree-task", steps: STEPS } as TaskDetail;
  const parent = record(1, "consult-parent", "s1", "role");
  const runs = { planner: [], worker: [], reviewer: [], consults: [{ record: parent, kind, parentId: null }],
    explorers: [{ record: record(2, "explorer-child", "s1", "role"), parentId: 1 }] };
  const html = renderToStaticMarkup(<TaskAgentsTab task={task} runs={runs} onAgents={() => {}} />);
  const explorerSection = html.split('aria-labelledby="task-explorer-runs-title"')[1];
  const expected = { advisor: "Advisor", advice_check: "Advice check" }[kind];
  expect(explorerSection).toContain(`>${expected}</span>`);
  expect(explorerSection).not.toContain(">Reviewer</span>");
});

describe("TaskAgentsTab employee mode", () => {
  it("shows Employee Coordinator runs and Live Worker runs with direct Agent Trace links even when steps are empty", () => {
    const employeeTask = {
      task_id: "t-emp-1",
      project_id: "p1",
      status: "running",
      coordinator_mode: "employee",
      steps: [],
      roles: [],
      agents: null,
    } as unknown as TaskDetail;
    const coordRun = {
      ...record(10, "task-manager-t-emp-1", "", "role"),
      metadata: {
        ...record(10, "task-manager-t-emp-1", "", "role").metadata,
        step_id: undefined,
      },
    } as LlmRecord;
    const liveWorkerRun = {
      ...record(11, "live-dw-be-1", "", "role"),
      metadata: {
        ...record(11, "live-dw-be-1", "", "role").metadata,
        step_id: undefined,
        seat_key: "backend@w1",
      },
    } as LlmRecord;
    const liveWorkerNoSeat = {
      ...record(12, "live-dw-fe-2", "", "role"),
      metadata: {
        ...record(12, "live-dw-fe-2", "", "role").metadata,
        step_id: undefined,
      },
    } as LlmRecord;
    const reviewerRun = {
      ...record(13, "live-dw-rev-1", "", "role"),
      metadata: {
        ...record(13, "live-dw-rev-1", "", "role").metadata,
        step_id: undefined,
        seat_key: "reviewer@r1",
      },
    } as LlmRecord;

    const html = renderToStaticMarkup(
      <TaskAgentsTab
        task={employeeTask}
        runs={{
          planner: [coordRun],
          worker: [liveWorkerRun, liveWorkerNoSeat],
          reviewer: [reviewerRun],
          consults: [],
        }}
        onAgents={() => {}}
      />,
    );

    expect(html).toContain("data-employee-coordinator-runs");
    expect(text(html)).toContain("Employee Coordinator");
    expect(html).toContain('href="#history/task-manager-t-emp-1?task=t-emp-1"');
    expect(html).toContain('href="#history/live-dw-be-1?task=t-emp-1"');
    expect(html).toContain('href="#history/live-dw-fe-2?task=t-emp-1"');
    expect(html).toContain('href="#history/live-dw-rev-1?task=t-emp-1"');
    expect(text(html)).toContain("backend@w1");
    expect(text(html)).toContain("Live Worker");
    expect(text(html)).toContain("reviewer@r1");
    expect(text(html)).not.toContain("not in the plan now");
  });
});
