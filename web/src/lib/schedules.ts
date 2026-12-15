// What a schedule's row shows the same way wherever it is listed: its project's Schedules tab and the Schedules
// page; and how the schedule form sends the task limits.
import { useCallback, useEffect, useRef, useState } from "react";
import { resolveLocale, type Locale } from "@/lib/i18n";
import type {
  ScheduleFields,
  ScheduleKind,
  ScheduleNotify,
  ScheduleRunInfo,
  ScheduleRunStatus,
  ScheduleTaskLimits,
  ScheduleUpdate,
  TaskLimitRole,
} from "@/lib/api";

/** How long the answer to "Run now" or a note stays beside the row's controls; errors stay. */
const NOTICE_MS = 10_000;

type Variant = "default" | "success" | "warning" | "destructive" | "outline";

/** Each run status's label and badge (English default kept for static callers). */
export const RUN_STATUS: Record<ScheduleRunStatus, { label: string; variant: Variant }> = {
  queued: { label: "Queued", variant: "warning" },
  gating: { label: "Checking", variant: "default" },
  running: { label: "Running", variant: "default" },
  succeeded: { label: "Succeeded", variant: "success" },
  interrupted: { label: "Interrupted", variant: "destructive" },
  completed: { label: "Completed", variant: "success" },
  failed: { label: "Failed", variant: "destructive" },
  stopped: { label: "Stopped", variant: "warning" },
  cancelled: { label: "Cancelled", variant: "outline" },
  timed_out: { label: "Timed out", variant: "destructive" },
  skipped_overlap: { label: "Skipped: busy", variant: "outline" },
  skipped_missed: { label: "Skipped: missed", variant: "outline" },
  skipped_gate: { label: "Skipped: nothing new", variant: "outline" },
  gate_failed: { label: "Gate failed", variant: "destructive" },
  skipped_budget: { label: "Skipped: daily budget", variant: "warning" },
  skipped_busy: { label: "Skipped: Manager busy", variant: "outline" },
};

const RUN_STATUS_ZH: Record<ScheduleRunStatus, string> = {
  queued: "排队中",
  gating: "前置检查中",
  running: "运行中",
  succeeded: "成功",
  interrupted: "已中断",
  completed: "已完成",
  failed: "失败",
  stopped: "已停止",
  cancelled: "已取消",
  timed_out: "已超时",
  skipped_overlap: "已跳过：与上次重叠",
  skipped_missed: "已跳过：已错过",
  skipped_gate: "已跳过：无新内容",
  gate_failed: "前置检查失败",
  skipped_budget: "已跳过：超出每日预算",
  skipped_busy: "已跳过：系统繁忙",
};

/** Localized run status label and badge variant. */
export function runStatusInfo(
  status: ScheduleRunStatus,
  locale: Locale = resolveLocale(),
): { label: string; variant: Variant } {
  const base = RUN_STATUS[status];
  if (!base) return { label: status, variant: "outline" };
  return locale === "zh" ? { label: RUN_STATUS_ZH[status] ?? base.label, variant: base.variant } : base;
}

/** What each `notify` choice sends. */
export function scheduleNotifyOptions(
  kind: ScheduleKind = "agent",
  failures = 3,
  locale: Locale = resolveLocale(),
): { value: ScheduleNotify; label: string; hint: string }[] {
  if (locale === "zh") {
    return [
      {
        value: "failures",
        label: "仅失败时",
        hint: `运行失败时发送，以及告警通知（连续失败 ${failures} 次、长时间无成功）及其恢复通知。`,
      },
      {
        value: "alerts",
        label: "仅告警",
        hint: `仅发送告警通知（连续失败 ${failures} 次、长时间无成功）及其恢复通知；不逐次发送运行消息。`,
      },
      {
        value: "always",
        label: "每次运行",
        hint: `每次实际执行了${kind === "command" ? "命令" : "任务"}的运行都会通知，并包含告警通知。`,
      },
      { value: "never", label: "从不", hint: "不发送外部通知；控制台仍会展示失败的定时任务。" },
    ];
  }
  return [
    {
      value: "failures",
      label: "Failures",
      hint: `Failed runs, plus the alerts (${failures} failures in a row, no success for a while) and their recoveries.`,
    },
    {
      value: "alerts",
      label: "Alerts only",
      hint: `Only the alerts (${failures} failures in a row, no success for a while) and their recoveries; no message per run.`,
    },
    { value: "always", label: "Always", hint: `Every run that ran a ${kind === "command" ? "command" : "task"}, plus the alerts.` },
    { value: "never", label: "Never", hint: "Nothing is sent; the dashboard still shows failing schedules." },
  ];
}

/** The roles a schedule may limit in each task it creates. */
export const TASK_LIMIT_ROLES: TaskLimitRole[] = ["worker", "reviewer"];

/** A schedule's task limits as its form holds them: text as typed, "" = the default (Settings → Roles). */
export type TaskLimitsDraft = Record<TaskLimitRole, string>;

export const taskLimitsDraft = (limits: ScheduleTaskLimits): TaskLimitsDraft => ({
  worker: limits.worker == null ? "" : String(limits.worker),
  reviewer: limits.reviewer == null ? "" : String(limits.reviewer),
});

/** The draft as the API takes it: null when empty, NaN when it is not a number (`badTaskLimit` tells). */
export function taskLimitsOf(draft: TaskLimitsDraft): ScheduleTaskLimits {
  const of = (text: string) => (text.trim() === "" ? null : Number(text.trim()));
  return { worker: of(draft.worker), reviewer: of(draft.reviewer) };
}

/** A limit the server would refuse: set, and not a whole number from 1 to `max`. */
export const badTaskLimit = (value: number | null, max: number) =>
  value != null && !(Number.isInteger(value) && value >= 1 && value <= max);

/** Both roles' limits, a role left out as null. */
const both = (limits: Partial<ScheduleTaskLimits> | null): ScheduleTaskLimits => ({
  worker: limits?.worker ?? null,
  reviewer: limits?.reviewer ?? null,
});

/** What a new schedule sends: its limits only when one is set, so a schedule without them sends none. */
export function createTaskLimits(limits: Partial<ScheduleTaskLimits> | null): Pick<ScheduleFields, "task_limits"> {
  const all = both(limits);
  return TASK_LIMIT_ROLES.some((role) => all[role] != null) ? { task_limits: all } : {};
}

/** What an update sends when a limit changed: the whole object, a cleared role as null (the server replaces both). */
export function changedTaskLimits(
  limits: Partial<ScheduleTaskLimits> | null,
  saved: ScheduleTaskLimits,
): Pick<ScheduleUpdate, "task_limits"> {
  const all = both(limits);
  return TASK_LIMIT_ROLES.some((role) => all[role] !== saved[role]) ? { task_limits: all } : {};
}

/** `record` without `key`. */
export function omit<T>(record: Record<string, T>, key: string): Record<string, T> {
  const next = { ...record };
  delete next[key];
  return next;
}

/** When a run last fired: a run that counts repeated skips (`firings`) last fired when it was last counted. */
export function lastFiredAt(run: ScheduleRunInfo): string {
  return run.firings > 1 && run.finished_at ? run.finished_at : run.fired_at ?? run.scheduled_for;
}

/** A note beside a schedule's controls. */
export interface Notice {
  text: string;
  tone: "ok" | "warn" | "error";
}

/** What "Run now" answered, in words. */
export function runNotice(run: ScheduleRunInfo, locale: Locale = resolveLocale()): Notice {
  const isZh = locale === "zh";
  switch (run.status) {
    case "running":
      return { text: isZh ? "已启动" : "Started", tone: "ok" };
    case "queued":
      return { text: isZh ? "已加入队列，等待当前任务结束" : "Queued behind the running task", tone: "ok" };
    case "gating":
      return { text: isZh ? "检查中：前置命令正在运行" : "Checking: the gate is running", tone: "ok" };
    case "skipped_overlap":
      return { text: isZh ? "已跳过：上一次运行仍在进行中" : "Skipped: the previous run is still in progress", tone: "warn" };
    case "skipped_budget":
      return { text: isZh ? "已跳过：今日花费已达到每日预算上限" : "Skipped: today's spend reached the daily budget", tone: "warn" };
    case "skipped_busy":
      return {
        text: isZh
          ? "已跳过：所属管家正在回复消息（仅在空闲时运行）"
          : "Skipped: its Manager was answering a message (runs only when idle)",
        tone: "warn",
      };
    case "skipped_gate":
      return {
        text: isZh
          ? "已跳过：前置命令无输出，暂无新内容"
          : "Skipped: the gate printed nothing, so there is nothing new",
        tone: "warn",
      };
    case "gate_failed":
      return {
        text: run.error
          ? isZh ? `前置检查失败：${run.error}` : `Gate failed: ${run.error}`
          : isZh ? "前置检查失败" : "Gate failed",
        tone: "error",
      };
    default:
      return {
        text: run.error
          ? isZh ? `未启动：${run.error}` : `Not started: ${run.error}`
          : runStatusInfo(run.status, locale).label,
        tone: run.status === "failed" || run.status === "timed_out" ? "error" : "warn",
      };
  }
}

/** A message per schedule beside its controls; all but errors go after a while. */
export function useNotices() {
  const [notices, setNotices] = useState<Record<string, Notice>>({});
  const timers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  useEffect(() => {
    const pending = timers.current;
    return () => Object.values(pending).forEach(clearTimeout);
  }, []);
  const notify = useCallback((scheduleId: string, notice: Notice | null) => {
    clearTimeout(timers.current[scheduleId]);
    setNotices((current) => (notice ? { ...current, [scheduleId]: notice } : omit(current, scheduleId)));
    if (notice && notice.tone !== "error")
      timers.current[scheduleId] = setTimeout(
        () => setNotices((current) => (current[scheduleId] === notice ? omit(current, scheduleId) : current)),
        NOTICE_MS,
      );
  }, []);
  return { notices, notify };
}
