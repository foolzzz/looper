// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SchedulesPage } from "@/pages/schedules";
import { RunStatusBadge } from "@/components/project-schedules";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import {
  fetchAllSchedules,
  fetchSchedule,
  fetchScheduleRuns,
  type ScheduleInfo,
  type ScheduleRunStatus,
} from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchAllSchedules: vi.fn(),
  fetchSchedule: vi.fn(),
  fetchScheduleRuns: vi.fn(async () => ({
    runs: [],
    next_before: null,
    routine_skips: { skipped_gate: 0, skipped_overlap: 0 },
    stats: {
      day: { runs: 0, succeeded: 0, failed: 0, success_rate: null, avg_seconds: null, max_seconds: null },
      week: { runs: 0, succeeded: 0, failed: 0, success_rate: null, avg_seconds: null, max_seconds: null },
    },
  })),
  runSchedule: vi.fn(),
  updateSchedule: vi.fn(),
  deleteSchedule: vi.fn(),
}));
vi.mock("@/lib/use-projects", () => ({
  useProjects: () => ({
    projects: [{ project_id: "proj-1", name: "CoreOps", work_dir: "/srv/core", task_count: 2, active_count: 0 }],
    projectsRoot: "",
    error: "",
    reload: async () => {},
  }),
}));
vi.mock("@/lib/use-registry", () => ({
  useRegistry: () => ({ registry: null }),
  profileLabel: (p: { name?: string; profile_id: string }) => p.name || p.profile_id,
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeSchedule(overrides: Partial<ScheduleInfo> = {}): ScheduleInfo {
  return {
    schedule_id: "sched-1",
    project_id: "proj-1",
    project_name: "CoreOps",
    kind: "agent",
    name: "Nightly Audit",
    description: "Every day at 09:00",
    cron: "0 9 * * *",
    timezone: "UTC",
    enabled: true,
    next_fire_at: "2026-10-16T09:00:00Z",
    usage_hold: null,
    requirement: "Run audit",
    command: "",
    env: {},
    env_file: null,
    work_dir: "",
    overlap: "skip",
    max_parallel_runs: 1,
    catch_up: "once",
    run_timeout_seconds: "default",
    run_timeout_effective_seconds: 3600,
    run_budget_usd: null,
    daily_budget_usd: 10,
    daily_budget_equivalent_usd: null,
    spent_today_usd: 2.5,
    profile_overrides: {},
    task_limits: { worker: null, reviewer: null },
    gate_command: null,
    gate_timeout_seconds: null,
    notify: "failures",
    notify_format: "report",
    notify_target: null,
    notify_target_available: true,
    user_gates: "off",
    manager_id: "mgr-ops",
    manager_name: "Ops Manager",
    template_key: null,
    template_name: null,
    template_inputs: {},
    success_deadline: null,
    alert_policy: {
      failures_after: { value: 3, default: true },
      stale_after_seconds: { value: null, default: true },
      overlap_after: { value: 3, default: true },
    },
    consecutive_failures: 0,
    last_success_at: "2026-10-15T09:00:00Z",
    alerts: { failures_since: null, stale_since: null, deadline_since: null, overlap_since: null },
    planner_session: { active: false, updated_at: null, last_task_id: null, last_task_title: null },
    last_run: {
      run_id: "run-1",
      schedule_id: "sched-1",
      scheduled_for: "2026-10-15T09:00:00Z",
      fired_at: "2026-10-15T09:00:01Z",
      started_at: "2026-10-15T09:00:01Z",
      finished_at: "2026-10-15T09:01:01Z",
      trigger: "scheduled",
      missed: 0,
      status: "completed",
      task_id: "task-101",
      task_title: "Audit run",
      task_status: "completed",
      firings: 1,
      cost_usd: 0.5,
      error: null,
      summary: null,
      gate_output: null,
      carried_from: null,
    },
    ...overrides,
  } as ScheduleInfo;
}

describe("SchedulesPage bilingual rendering", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    vi.clearAllMocks();
  });

  it("renders every schedule list label in Chinese when looper.locale is zh and switches cleanly to en", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    const cmdSchedule = makeSchedule({
      schedule_id: "sched-2",
      kind: "command",
      name: "Disk Cleanup",
      enabled: false,
      command: "df -h",
      manager_id: "manager",
      last_run: {
        ...makeSchedule().last_run!,
        run_id: "run-2",
        status: "skipped_gate",
        task_id: null,
      },
    });
    vi.mocked(fetchAllSchedules).mockResolvedValue([makeSchedule(), cmdSchedule]);

    await act(async () => root.render(<SchedulesPage sub="" query="" onNavigate={() => {}} />));

    const zhText = container.textContent ?? "";
    expect(zhText).toContain("定时调度");
    expect(zhText).toContain("共 2 个定时任务（已启用 1 个），分布于 1 个项目。可随时启停或立即触发，点开查看历次执行记录。");
    expect(zhText).toContain("项目");
    expect(zhText).toContain("全部项目");
    expect(zhText).toContain("状态");
    expect(zhText).toContain("全部状态");
    expect(zhText).toContain("前往项目配置");
    expect(zhText).toContain("已开启");
    expect(zhText).toContain("已关闭");
    expect(zhText).toContain("立即运行");
    expect(zhText).toContain("删除定时");
    expect(zhText).toContain("下次执行");
    expect(zhText).toContain("上次运行");
    expect(zhText).toContain("查看任务");
    expect(zhText).toContain("命令");
    expect(zhText).toContain("负责人：Ops Manager");
    expect(zhText).toContain("已完成");
    expect(zhText).toContain("已跳过：无新内容");

    // No residual English labels from the screenshot
    for (const forbidden of [
      "All projects",
      "Add or edit on the project",
      "Run now",
      "Delete schedule",
      "Last run",
      "its task",
      "Owner:",
      "Skipped: nothing new",
    ]) {
      expect(zhText).not.toContain(forbidden);
    }

    // Switch dynamically to English
    await act(async () => {
      applyLocale("en");
    });

    const enText = container.textContent ?? "";
    expect(enText).toContain("Schedules");
    expect(enText).toContain("1 of 2 on, across 1 project.");
    expect(enText).toContain("All projects");
    expect(enText).toContain("Add or edit on the project");
    expect(enText).toContain("Run now");
    expect(enText).toContain("Delete schedule");
    expect(enText).toContain("Last run");
    expect(enText).toContain("its task");
    expect(enText).toContain("Command");
    expect(enText).toContain("Owner: Ops Manager");
    expect(enText).toContain("Completed");
    expect(enText).toContain("Skipped: nothing new");
  });

  it("localizes every run status badge in zh and en", async () => {
    const cases: [ScheduleRunStatus, string, string][] = [
      ["completed", "已完成", "Completed"],
      ["succeeded", "成功", "Succeeded"],
      ["failed", "失败", "Failed"],
      ["running", "运行中", "Running"],
      ["skipped_gate", "已跳过：无新内容", "Skipped: nothing new"],
      ["skipped_overlap", "已跳过：与上次重叠", "Skipped: busy"],
      ["skipped_busy", "已跳过：系统繁忙", "Skipped: Manager busy"],
      ["skipped_budget", "已跳过：超出每日预算", "Skipped: daily budget"],
      ["timed_out", "已超时", "Timed out"],
      ["gate_failed", "前置检查失败", "Gate failed"],
    ];

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    await act(async () => {
      root.render(
        <div>
          {cases.map(([status]) => (
            <RunStatusBadge key={status} status={status} />
          ))}
        </div>,
      );
    });
    for (const [, zhLabel] of cases) {
      expect(container.textContent).toContain(zhLabel);
    }

    await act(async () => {
      applyLocale("en");
    });
    for (const [, , enLabel] of cases) {
      expect(container.textContent).toContain(enLabel);
    }
  });

  it("renders schedule detail page in zh and switches to en", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    vi.mocked(fetchSchedule).mockResolvedValue(makeSchedule());
    vi.mocked(fetchScheduleRuns).mockResolvedValue({
      runs: [],
      next_before: null,
      routine_skips: { skipped_gate: 0, skipped_overlap: 0 },
      stats: {
        day: { runs: 0, succeeded: 0, failed: 0, success_rate: null, avg_seconds: null, max_seconds: null },
        week: { runs: 0, succeeded: 0, failed: 0, success_rate: null, avg_seconds: null, max_seconds: null },
      },
    });

    await act(async () => root.render(<SchedulesPage sub="sched-1" query="" onNavigate={() => {}} />));
    const zhText = container.textContent ?? "";
    expect(zhText).toContain("全部定时任务");
    expect(zhText).toContain("前往项目编辑");
    expect(zhText).toContain("配置详情");
    expect(zhText).toContain("调度规则");
    expect(zhText).toContain("运行记录");

    await act(async () => {
      applyLocale("en");
    });
    const enText = container.textContent ?? "";
    expect(enText).toContain("All schedules");
    expect(enText).toContain("Edit on the project");
    expect(enText).toContain("Settings");
    expect(enText).toContain("Run history");
  });
});
