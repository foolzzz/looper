import { startRealtimeTopic } from "@/lib/polling";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { DashboardGates } from "@/components/dashboard-gates";
import { StatusCard } from "@/components/status-card";
import { ManagerSessions } from "@/components/manager-sessions";
import { CollaborationMetricsSection } from "@/components/collaboration-metrics-section";
import { IntelligenceLoopDashboard } from "@/components/intelligence-loop-dashboard";
import { TaskQualitySection } from "@/components/task-quality-section";
import { ScheduleTime } from "@/components/project-schedules";
import {
  fetchOverview,
  TASK_GROUPS,
  type AgentProcess,
  type TokenRate,
  type ComponentHealth,
  type Overview,
  type OverviewSchedules,
  type ScheduleRunStatus,
  type TaskGroup,
} from "@/lib/api";
import { txStatic, useLocale, type Locale } from "@/lib/i18n";
import { fetchManagerMetrics, type ManagerMetrics as Metrics } from "@/lib/manager-metrics";
import { RUN_STATUS } from "@/lib/schedules";
import { historyHref } from "@/pages/agent-history";
import { TokenSpendAnalytics } from "@/components/token-spend-analytics";
import { formatTpm } from "@/lib/usage";
import { cn } from "@/lib/utils";

/** The groups always counted; "Needs you", "Cancelled" and "Other" show only when they hold a task. */
const ALWAYS_SHOWN: TaskGroup[] = ["in_progress", "ready", "attention", "completed"];

const linkClass =
  "rounded-sm hover:text-primary hover:underline underline-offset-2 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** 45 s, 12 min, 2 h 5 min. */
function elapsed(seconds: number, locale: Locale): string {
  if (seconds < 60) return txStatic(`${seconds} 秒`, `${seconds} s`, locale);
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return txStatic(`${minutes} 分钟`, `${minutes} min`, locale);
  const rest = minutes % 60;
  return txStatic(
    `${Math.floor(minutes / 60)} 小时${rest ? ` ${rest} 分钟` : ""}`,
    `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`,
    locale,
  );
}

function Section({ title, meta, children }: { title: string; meta?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section aria-label={title} className="rounded-lg border border-border bg-card px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="text-sm font-semibold">{title}</h2>
        {meta && <span className="text-xs text-muted-foreground">{meta}</span>}
      </div>
      <div className="mt-3">{children}</div>
    </section>
  );
}

const clockTime = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

/** What the supervisor is doing about a component that is not running. */
function healthText(c: ComponentHealth, locale: Locale): string {
  const inARow =
    c.restart_count === 0
      ? ""
      : c.restart_count === 1
        ? txStatic("已重启 1 次。", "Restarted once. ", locale)
        : txStatic(`已连续重启 ${c.restart_count} 次。`, `Restarted ${c.restart_count} times in a row. `, locale);
  if (c.state === "crash_looping" && c.up) {
    return `${inARow}${txStatic("目前已恢复运行，连续 5 分钟无崩溃后将视为稳定。", "It is up now and counts as stable after 5 minutes without a crash.", locale)}`;
  }
  const next = c.next_restart_at
    ? txStatic(`将于 ${clockTime(c.next_restart_at)} 重启`, `It restarts at ${clockTime(c.next_restart_at)}`, locale)
    : txStatic("将于下次健康检查时重启", "It restarts at the next health check", locale);
  return txStatic(
    `${inARow}${next}；每次等待间隔翻倍，最长 5 分钟，系统不会放弃重试。`,
    `${inARow}${next}; each wait doubles, up to 5 minutes, and it is never given up on.`,
    locale,
  );
}

function Health({ unhealthy }: { unhealthy: Overview["health"]["unhealthy"] }) {
  const { locale, tx } = useLocale();
  if (unhealthy.length === 0) {
    return (
      <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <CheckCircle2 className="h-3.5 w-3.5 text-success" aria-hidden="true" />
        {tx("所有组件运行正常", "All components healthy")}
      </p>
    );
  }
  return (
    <div role="alert" className="space-y-1 rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm">
      {unhealthy.map((c) => (
        <p key={c.name} className="flex gap-2">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
          <span>
            <span className="font-medium text-destructive">
              {c.state === "crash_looping"
                ? tx(`${c.name} 持续崩溃。`, `${c.name} keeps crashing.`)
                : tx(`${c.name} 已停止。`, `${c.name} is down.`)}
            </span>{" "}
            {healthText(c, locale)}
          </span>
        </p>
      ))}
    </div>
  );
}

const TASK_GROUP_ZH: Record<TaskGroup, string> = {
  needs_you: "待你处理",
  in_progress: "进行中",
  ready: "就绪",
  attention: "需关注",
  completed: "已完成",
  cancelled: "已取消",
  other: "其他",
};

function TaskCounts({ tasks }: { tasks: Overview["tasks"] }) {
  const { tx } = useLocale();
  const shown = TASK_GROUPS.filter((g) => ALWAYS_SHOWN.includes(g.id) || tasks[g.id] > 0);
  const others = Object.entries(tasks.other_statuses).map(([status, n]) => `${status} ${n}`).join(", ");
  return (
    <nav aria-label={tx("按分组统计任务", "Tasks by group")} className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
      {shown.map((g) => {
        const count = tasks[g.id];
        const tone =
          count === 0
            ? ""
            : g.id === "in_progress"
              ? "text-primary"
              : g.id === "attention" || g.id === "needs_you"
                ? "text-warning"
                : "";
        return (
          <a
            key={g.id}
            href={`#tasks?group=${g.id}&scheduled=include`}
            title={g.id === "other" && others ? tx(`未归类的状态：${others}`, `Statuses no group knows: ${others}`) : undefined}
            className="rounded-lg border border-border bg-card px-4 py-3 transition-colors hover:border-primary/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <p className="text-xs text-muted-foreground">{tx(TASK_GROUP_ZH[g.id], g.label)}</p>
            <p className={cn("mt-1 text-2xl font-bold tabular-nums", tone)}>{count}</p>
          </a>
        );
      })}
    </nav>
  );
}

function AgentTask({ taskId, name, project }: { taskId: string; name: string; project: string | null }) {
  const label = project ? `${project} · ${name}` : name;
  return (
    <a href={`#tasks/${encodeURIComponent(taskId)}`} title={label} className={cn("inline-block max-w-full text-sm", linkClass)}>
      <span className="flex min-w-0 items-baseline gap-1">
        {project && <><span title={project} className="max-w-[40%] shrink-0 truncate text-muted-foreground">{project}</span>{" · "}</>}
        <span title={name} className="min-w-0 truncate">{name}</span>
      </span>
    </a>
  );
}

const ROLE_LABEL: Record<AgentProcess["role"], [string, string]> = {
  manager: ["Bot", "Bot"],
  planner: ["规划器", "Planner"],
  worker: ["执行器", "Worker"],
  reviewer: ["评审器", "Reviewer"],
  consult: ["协作顾问", "Consult"],
  processor: ["处理器", "Processor"],
};

function isDefaultRoleName(role: AgentProcess["role"], name: string): boolean {
  const trimmed = name.trim();
  const [zh, en] = ROLE_LABEL[role];
  if (trimmed === zh || trimmed === en) return true;
  if (role === "manager") {
    const normalized = trimmed.toLowerCase();
    return trimmed === "管家" || normalized === "manager (管家)" || normalized === "manager(管家)";
  }
  return false;
}

/** A figure whose breakdown is its hover text, reachable by keyboard. */
const focusable = "rounded-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** The last minute's tokens by kind, as a hover text. */
function tpmBreakdown(t: TokenRate, windowSeconds = 60, locale: Locale = "en"): string {
  const n = (v: number) => v.toLocaleString("en-US");
  return txStatic(
    `输入 ${n(t.input)} · 输出 ${n(t.output)} · 缓存读取 ${n(t.cache_read)} · 缓存写入 ${n(t.cache_creation)} · 近 ${windowSeconds} 秒`,
    `Input ${n(t.input)} · Output ${n(t.output)} · Cache read ${n(t.cache_read)} · Cache write ${n(t.cache_creation)} · last ${windowSeconds} s`,
    locale,
  );
}

function Tpm({ rate, windowSeconds, running = true }: { rate: TokenRate | null; windowSeconds?: number; running?: boolean }) {
  const { locale, tx } = useLocale();
  if (!rate) {
    return (
      <span title={running ? tx("本轮结束后上报用量", "Usage is reported when a turn ends") : undefined} className="text-muted-foreground">
        —
      </span>
    );
  }
  const text = tpmBreakdown(rate, windowSeconds, locale);
  const aria = tx(`每分钟 ${formatTpm(rate.total)} tokens。${text}`, `${formatTpm(rate.total)} tokens per minute. ${text}`);
  return <span tabIndex={0} title={text} aria-label={aria} className={focusable}>{formatTpm(rate.total)}</span>;
}

function ProcessRow({ p, windowSeconds }: { p: AgentProcess; windowSeconds: number }) {
  const { locale, tx } = useLocale();
  const instruction = (p.instruction ?? "").split("\n")[0] || p.step || "";
  const runtime = [p.runtime, p.model].filter(Boolean).join(" · ");
  const roleLabel = tx(ROLE_LABEL[p.role][0], ROLE_LABEL[p.role][1]);
  const label = p.name && !isDefaultRoleName(p.role, p.name) ? `${roleLabel} · ${p.name}` : roleLabel;
  return (
    <div role="row" className="grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-0.5 py-2 text-sm lg:grid-cols-[9rem_minmax(0,1fr)_14rem_4.5rem_4.5rem_4.5rem]">
      <div role="cell" className="col-start-1 row-start-1 flex min-w-0 items-baseline gap-2 lg:order-1 lg:col-auto lg:row-auto">
        <a href={historyHref(p.agent_id, p.task_id ?? undefined)} title={label} className={cn("min-w-0 truncate font-medium", linkClass)}>{label}</a>
        {p.task_role && <span title={p.task_role.id} className="max-w-20 shrink-0 truncate font-mono text-xs">{p.task_role.id}</span>}
      </div>
      <div role="cell" className="col-span-2 row-start-2 min-w-0 lg:order-2 lg:col-auto lg:row-auto">
        {p.task_id && <AgentTask taskId={p.task_id} name={p.task_name || p.task_id} project={p.project_name} />}
        {instruction && (p.role === "worker" || p.role === "reviewer") && (
          <p title={instruction} className="truncate text-xs text-muted-foreground">{instruction}</p>
        )}
      </div>
      <div className="col-span-2 row-start-3 flex flex-wrap gap-x-3 text-xs text-muted-foreground lg:contents">
        <span role="cell" title={runtime || undefined} className="min-w-0 truncate lg:order-3 lg:text-sm">{runtime || "—"}</span>
        <span role="cell" className="font-mono tabular-nums lg:order-4 lg:text-sm">
          <span className="lg:hidden">PID </span>{p.pid ?? "—"}
        </span>
        <span role="cell" className="tabular-nums lg:order-6 lg:text-right lg:text-sm lg:text-foreground">
          <span className="lg:hidden">TPM </span><Tpm rate={p.tpm} windowSeconds={windowSeconds} running={p.state === "running"} />
        </span>
      </div>
      <div role="cell" className="col-start-2 row-start-1 justify-self-end tabular-nums text-muted-foreground lg:order-5 lg:col-auto lg:row-auto lg:justify-self-start">
        {p.state === "waiting" ? <Badge variant="warning">{tx("等待中", "waiting")}</Badge> : elapsed(p.elapsed_seconds, locale)}
      </div>
    </div>
  );
}

function Agents({ overview }: { overview: Overview }) {
  const { locale, tx } = useLocale();
  const { agents } = overview;
  const processes = overview.processes ?? [];
  const tpm = overview.tpm;
  const running = processes.filter((p) => p.state === "running").length;
  const waiting = processes.length - running;
  // A Manager without a row is named below: busy before its turn's run starts (its runtime starting, a session
  // switch) or idle between turns; a stopped one (or one suspended while idle) is left out, as before.
  const listed = new Set(processes.map((p) => p.agent_id));
  const defaultManagerName = tx("秘书", "Secretary");
  const resting = (agents.managers ?? (agents.manager ? [{ ...agents.manager, name: defaultManagerName }] : []))
    .filter((m) => !listed.has(m.agent_id));
  const restLine = (["busy", "idle"] as const).map((state) => {
    const names = resting.filter((m) => m.state === state).map((m) =>
      isDefaultRoleName("manager", m.name) ? defaultManagerName : m.name,
    );
    if (!names.length) return "";
    const label = state === "busy" ? tx("忙碌", "Busy") : tx("空闲", "Idle");
    return tx(`${label}：${names.join("、")}`, `${label}: ${names.join(", ")}`);
  }).filter(Boolean).join(" · ");
  const columns = [
    tx("智能体", "Agent"),
    tx("任务 / 步骤", "Task / step"),
    tx("运行时 · 模型", "Runtime · model"),
    "PID",
    tx("耗时", "Time"),
    "TPM",
  ];
  return (
    <Section
      title={tx("运行中的智能体", "Agents running now")}
      meta={<>
        {tx(`${running} 个运行中`, `${running} running`)}
        {waiting > 0 && tx(` · ${waiting} 个等待中`, ` · ${waiting} waiting`)}
        {tpm && <> · <span tabIndex={0} title={tpmBreakdown(tpm, tpm.window_seconds, locale)} className={cn("tabular-nums", focusable)}>{formatTpm(tpm.total)} TPM</span></>}
      </>}
    >
      {processes.length === 0 ? (
        <p className="text-sm text-muted-foreground">{tx("当前没有运行中的智能体", "No agent is running now")}</p>
      ) : (
        <div role="table" aria-label={tx("智能体进程", "Agent processes")}>
          <div role="row" className="hidden gap-x-3 border-b border-border pb-1.5 text-xs text-muted-foreground lg:grid lg:grid-cols-[9rem_minmax(0,1fr)_14rem_4.5rem_4.5rem_4.5rem]">
            {columns.map((c, i) => <span key={c} role="columnheader" className={i === 5 ? "text-right" : undefined}>{c}</span>)}
          </div>
          <div role="rowgroup" className="divide-y divide-border">
            {processes.map((p, i) => <ProcessRow key={`${p.agent_id}-${i}`} p={p} windowSeconds={tpm?.window_seconds ?? 60} />)}
          </div>
        </div>
      )}
      {restLine && <p className="mt-3 text-xs text-muted-foreground">{restLine}</p>}
    </Section>
  );
}

function Load({
  label,
  running,
  waiting = 0,
  extra,
}: {
  label: string;
  running: number;
  waiting?: number;
  extra?: string;
}) {
  const { tx } = useLocale();
  return (
    <span className="whitespace-nowrap tabular-nums">
      <span className="text-muted-foreground">{label} </span>
      {running}
      {waiting > 0 && <span className="text-muted-foreground">{tx(` · ${waiting} 个等待中`, ` · ${waiting} waiting`)}</span>}
      {extra && <span className="text-muted-foreground"> · {extra}</span>}
    </span>
  );
}

function Concurrency({ projects, idle }: { projects: Overview["projects"]; idle: number }) {
  const { tx } = useLocale();
  return (
    <Section title={tx("按项目运行负载", "Running by project")} meta={tx("当前运行中", "running now")}>
      {projects.length === 0 ? (
        <p className="text-sm text-muted-foreground">{tx("当前没有进行中或就绪任务的项目。", "No project has a task in progress or ready.")}</p>
      ) : (
        <ul className="divide-y divide-border">
          {projects.map((p) => (
            <li key={p.project_id} className="flex flex-wrap items-baseline gap-x-5 gap-y-1 py-2 text-sm first:pt-0 last:pb-0">
              <a href={`#projects/${encodeURIComponent(p.project_id)}`} className={cn("min-w-0 max-w-full truncate font-medium sm:w-40", linkClass)}>
                {p.name}
              </a>
              <Load
                label={tx("任务", "tasks")}
                running={p.tasks.running}
                extra={p.tasks.ready ? tx(`${p.tasks.ready} 个就绪`, `${p.tasks.ready} ready`) : undefined}
              />
              <Load label={tx("执行器", "workers")} running={p.workers.running} waiting={p.workers.waiting} />
              <Load label={tx("评审器", "reviewers")} running={p.reviewers.running} waiting={p.reviewers.waiting} />
            </li>
          ))}
        </ul>
      )}
      {idle > 0 && (
        <p className="mt-2 text-xs text-muted-foreground">
          {tx(`另有 ${idle} 个空闲项目`, `+${idle} idle ${idle === 1 ? "project" : "projects"}`)}
        </p>
      )}
    </Section>
  );
}

/** Today's skipped runs by reason, in words. */
const SKIPPED: { key: keyof OverviewSchedules["skipped_today"]; zh: string; en: string }[] = [
  { key: "skipped_gate", zh: "无新内容", en: "nothing new" },
  { key: "skipped_overlap", zh: "上一轮仍在运行", en: "previous run still going" },
  { key: "skipped_missed", zh: "已错过触发", en: "missed" },
  { key: "skipped_budget", zh: "达到每日预算", en: "daily budget" },
  { key: "skipped_busy", zh: "Bot 忙碌", en: "Bot busy" },
];

const RUN_STATUS_ZH: Record<ScheduleRunStatus, string> = {
  queued: "排队中",
  gating: "检查中",
  running: "运行中",
  succeeded: "已成功",
  interrupted: "已中断",
  completed: "已完成",
  failed: "已失败",
  stopped: "已停止",
  cancelled: "已取消",
  timed_out: "已超时",
  skipped_overlap: "已跳过：上一轮未结束",
  skipped_missed: "已跳过：已错过",
  skipped_gate: "已跳过：无新内容",
  gate_failed: "门禁失败",
  skipped_budget: "已跳过：每日预算",
  skipped_busy: "已跳过：Bot 忙碌",
};

function LocalizedRunStatusBadge({ status }: { status: ScheduleRunStatus }) {
  const { tx } = useLocale();
  const shown = RUN_STATUS[status] ?? { label: status, variant: "outline" as const };
  return (
    <Badge variant={shown.variant} className="shrink-0">
      {tx(RUN_STATUS_ZH[status] ?? status, shown.label)}
    </Badge>
  );
}

const subhead = "text-xs font-medium text-muted-foreground";

const scheduleHref = (s: { project_id: string; schedule_id: string }) =>
  `#projects/${encodeURIComponent(s.project_id)}/schedules/${encodeURIComponent(s.schedule_id)}`;

function Schedules({ schedules }: { schedules: OverviewSchedules }) {
  const { tx } = useLocale();
  const { total, enabled, next, failing, skipped_today } = schedules;
  const skipped = SKIPPED.filter((reason) => skipped_today[reason.key] > 0);
  return (
    <Section title={tx("定时任务", "Schedules")} meta={tx(`已启用 ${enabled} / ${total}`, `${enabled} of ${total} enabled`)}>
      <div className="grid gap-x-6 gap-y-4 lg:grid-cols-3">
        <div className="min-w-0">
          <h3 className={subhead}>{tx("即将执行", "Next")}</h3>
          {next.length === 0 ? (
            <p className="mt-1.5 text-sm text-muted-foreground">{tx("暂无启用的定时任务", "No schedule is enabled")}</p>
          ) : (
            <ul className="mt-1.5 space-y-2">
              {next.map((s) => (
                <li key={s.schedule_id} className="min-w-0 text-sm">
                  <a href={scheduleHref(s)} className={cn("block truncate font-medium", linkClass)}>
                    {s.name}
                  </a>
                  <p className="truncate text-xs text-muted-foreground">
                    <ScheduleTime iso={s.next_fire_at} timeZone={s.timezone} className="tabular-nums text-foreground/90" />
                    {" · "}
                    {s.project_name}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </div>
        <div className="min-w-0">
          <h3 className={subhead}>{tx("异常任务", "Failing")}</h3>
          {failing.length === 0 ? (
            <p className="mt-1.5 text-sm text-muted-foreground">{tx("暂无异常定时任务", "No failing schedules")}</p>
          ) : (
            <ul className="mt-1.5 space-y-2">
              {failing.map((s) => {
                const failures = s.consecutive_failures;
                return (
                  <li key={s.schedule_id} className="min-w-0 space-y-1 text-sm">
                    <a href={scheduleHref(s)} className={cn("block truncate font-medium", linkClass)}>
                      {s.name}
                    </a>
                    <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                      <span className="min-w-0 max-w-full truncate">{s.project_name}</span>
                      {/* An active alert is red; failures below its threshold are a warning. */}
                      {(failures > 0 || s.failures_since) && (
                        <Badge variant={s.failures_since ? "destructive" : "warning"} className="gap-1">
                          <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                          {failures === 0
                            ? tx("失败", "Failing")
                            : failures === 1
                              ? tx("失败 1 次", "1 failure")
                              : tx(`连续失败 ${failures} 次`, `${failures} failures in a row`)}
                        </Badge>
                      )}
                      {s.stale_since && (
                        <Badge variant="destructive" className="gap-1">
                          <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                          <span>
                            {s.last_success_at ? (
                              <>
                                {tx("自 ", "No success since ")}
                                <ScheduleTime iso={s.last_success_at} timeZone={s.timezone} />
                                {tx(" 起无成功记录", "")}
                              </>
                            ) : (
                              tx("尚无成功记录", "No success yet")
                            )}
                          </span>
                        </Badge>
                      )}
                      {s.deadline_since && (
                        <span className="text-destructive">
                          {tx("已错过成功截止时间：", "Missed its success deadline since ")}
                          <ScheduleTime iso={s.deadline_since} timeZone={s.timezone} />
                        </span>
                      )}
                      {s.overlap_since && (
                        <span className="text-warning">
                          {tx("已跳过：上一轮自 ", "Skipping: the previous run is still going since ")}
                          <ScheduleTime iso={s.overlap_since} timeZone={s.timezone} />
                          {tx(" 起仍在运行", "")}
                        </span>
                      )}
                      {s.last_status && (
                        <span className="flex items-center gap-1.5">
                          {tx("上次运行", "last run")}
                          <LocalizedRunStatusBadge status={s.last_status} />
                        </span>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
        <div className="min-w-0">
          <h3 className={subhead}>{tx("今日跳过", "Skipped today")}</h3>
          {skipped.length === 0 ? (
            <p className="mt-1.5 text-sm text-muted-foreground">{tx("今日无跳过记录", "No skipped runs today")}</p>
          ) : (
            <ul className="mt-1.5 space-y-1 text-sm">
              {skipped.map((reason) => (
                <li key={reason.key} className="flex items-baseline gap-2">
                  <span className="min-w-6 text-right font-semibold tabular-nums">{skipped_today[reason.key]}</span>
                  <span className="text-muted-foreground">{tx(reason.zh, reason.en)}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </Section>
  );
}

function Spend({
  spend,
  onNavigate,
}: {
  spend: Overview["spend_today"];
  onNavigate?: (target: string) => void;
}) {
  const { tx } = useLocale();
  const [period, setPeriod] = useState<string>("today");
  return (
    <Section
      title={period === "today" ? tx("今日花费", "Today's spend") : tx("Token 与花费", "Token & spend")}
      meta={<span title={spend.since}>{tx("Token 与预算花费 · 按项目 / 任务 / 时间段汇总", "Token & budget spend by project, task & period")}</span>}
    >
      <TokenSpendAnalytics
        defaultPeriod="today"
        fallbackTodaySpend={spend}
        showCostGuard
        onNavigate={onNavigate}
        onPeriodChange={setPeriod}
      />
    </Section>
  );
}

/** The Manager group's windows, in days; the choice is remembered per browser. */
const METRIC_WINDOWS = [
  { days: 1, zh: "24 小时", en: "24 h" },
  { days: 7, zh: "7 天", en: "7 d" },
] as const;
const METRIC_WINDOW_KEY = "looper.dashboard.managerMetricsDays";
const METRICS_REFRESH_MS = 60_000;

function savedWindow(): number {
  try {
    return window.localStorage.getItem(METRIC_WINDOW_KEY) === "1" ? 1 : 7;
  } catch {
    return 7;
  }
}

/** What each proactive source is, in words; an unknown one shows its key. */
const PROACTIVE_SOURCES: Record<string, [string, string]> = {
  task_notice: ["任务通知", "task notices"],
  completion: ["完成汇报", "completion turns"],
  progress: ["进度同步", "progress"],
  gate: ["门禁", "gates"],
  gate_reminder: ["门禁提醒", "gate reminders"],
  subscription: ["订阅推送", "subscriptions"],
  intent: ["意图触发", "intents"],
  schedule: ["定时任务", "schedules"],
  advisor_alert: ["顾问告警", "advisor alerts"],
  autonomous: ["自主回合", "autonomous turns"],
  user_reminder: ["用户提醒", "reminders"],
  idle_check: ["空闲巡检", "idle checks"],
  triage: ["事件分诊", "event triage"],
};
const sourceLabel = (source: string, locale: Locale) => {
  const pair = PROACTIVE_SOURCES[source];
  return pair ? txStatic(pair[0], pair[1], locale) : source;
};

/** Milliseconds as seconds with one decimal; a dash when unknown, never 0. */
const seconds = (ms: number | null, locale: Locale) =>
  ms === null ? "—" : txStatic(`${(ms / 1000).toFixed(1)} 秒`, `${(ms / 1000).toFixed(1)} s`, locale);
/** A ratio as a whole percent; a dash when unknown. */
const percent = (ratio: number | null | undefined) => (ratio == null ? "—" : `${Math.round(ratio * 100)}%`);

function Stat({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return (
    <div className="rounded-lg border border-border px-4 py-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1 text-xl font-bold tabular-nums">{value}</p>
      {detail && <p className="mt-0.5 text-xs text-muted-foreground">{detail}</p>}
    </div>
  );
}


/** A date as YYYY-MM-DD in the browser's zone (the server's, on the machine that serves the dashboard). */
function localDate(when: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())}`;
}

/** Every local day the window touches, newest first: a window of N days spans N + 1 dates (today and N back), and
 * a day the answer names that falls outside them is kept too, so nothing it counted is dropped. */
function windowDays(windowDays: number, named: string[], now = new Date()): string[] {
  const days = new Set(named);
  for (let back = 0; back <= windowDays; back++) {
    days.add(localDate(new Date(now.getFullYear(), now.getMonth(), now.getDate() - back)));
  }
  return [...days].sort().reverse();
}

function MetricFigures({ metrics }: { metrics: Metrics }) {
  const { locale, tx } = useLocale();
  const turns = Object.values(metrics.turns.by_delivery).reduce((sum, n) => sum + n, 0);
  const days = metrics.proactive.per_day;
  const sent = days.reduce((sum, day) => sum + Object.values(day.by_source).reduce((a, n) => a + n, 0), 0);
  const perDay = sent / metrics.window_days;
  const bySource = new Map(days.map((day) => [day.date, day.by_source]));
  const rows = windowDays(metrics.window_days, days.map((day) => day.date))
    .map((date) => ({ date, by_source: bySource.get(date) ?? {} }));
  const rates = Object.entries(metrics.proactive.reply_rate.by_source);
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label={tx("确认延迟 (P50)", "Ack (P50)")} value={seconds(metrics.ack.p50_ms, locale)} detail={`P95 ${seconds(metrics.ack.p95_ms, locale)}`} />
        <Stat label={tx("首响延迟 (P50)", "First reply (P50)")} value={seconds(metrics.first_reply.p50_ms, locale)}
          detail={`P95 ${seconds(metrics.first_reply.p95_ms, locale)}`} />
        <Stat label={tx("空回复率", "Empty deliveries")} value={metrics.empty.ratio === null ? "—" : `${metrics.empty.count} · ${percent(metrics.empty.ratio)}`}
          detail={turns > 0
            ? tx(`共 ${turns} 轮中未发出回复的轮次`, `turns that delivered no reply, of ${turns}`)
            : tx("暂无统计轮次", "no turn measured")} />
        <Stat label={tx("主动消息", "Proactive messages")} value={tx(`${perDay.toFixed(1)} 条/天`, `${perDay.toFixed(1)} / day`)}
          detail={tx(`回复率 ${percent(metrics.proactive.reply_rate.all)}`, `reply rate ${percent(metrics.proactive.reply_rate.all)}`)} />
      </div>
      <OutboundFigures metrics={metrics} />
      <ActionFigures metrics={metrics} />
      <table className="w-full text-sm">
        <caption className="sr-only">{tx("按日统计主动消息", "Proactive messages by day")}</caption>
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted-foreground">
            <th scope="col" className="py-1.5 pr-3 font-normal">{tx("日期", "Day")}</th>
            <th scope="col" className="py-1.5 pr-3 font-normal">{tx("按来源", "By source")}</th>
            <th scope="col" className="py-1.5 text-right font-normal">{tx("消息数", "Messages")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {rows.map((day) => (
            <tr key={day.date}>
              <td className="whitespace-nowrap py-1.5 pr-3 tabular-nums">{day.date}</td>
              <td className="py-1.5 pr-3 text-muted-foreground">
                {Object.entries(day.by_source).map(([source, n]) => `${sourceLabel(source, locale)} ${n}`).join(" · ") || "—"}
              </td>
              <td className="py-1.5 text-right tabular-nums">
                {Object.values(day.by_source).reduce((a, n) => a + n, 0)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rates.length > 0 && (
        <p className="text-xs text-muted-foreground">
          {tx("30 分钟内回复率：", "Replied within 30 minutes: ")}
          {rates.map(([source, rate]) => `${sourceLabel(source, locale)} ${percent(rate)}`).join(" · ")}
        </p>
      )}
    </div>
  );
}

const ACTION_CATEGORIES: Record<string, [string, string]> = {
  create: ["创建", "created"],
  update: ["更新", "updated"],
  control: ["控制", "controlled"],
  remove: ["移除", "removed"],
  relay: ["转发", "relayed"],
};

/** What the Manager and API clients wrote over the window, by category; failed writes in brackets. Absent while
 * action receipts are off (no row has a category then). */
function ActionFigures({ metrics }: { metrics: Metrics }) {
  const { locale, tx } = useLocale();
  const rows = Object.entries(metrics.actions?.by_category ?? {});
  if (rows.length === 0) return null;
  const phrase = ([category, byStatus]: [string, Record<string, number>]) => {
    const failed = byStatus.error ?? 0;
    const pair = ACTION_CATEGORIES[category];
    const name = pair ? txStatic(pair[0], pair[1], locale) : category;
    const failedText = failed > 0 ? tx(`（${failed} 次失败）`, ` (${failed} failed)`) : "";
    return `${name} ${byStatus.ok ?? 0}${failedText}`;
  };
  return (
    <p aria-label={tx("写操作", "Writes")} className="text-xs text-muted-foreground">
      {tx("写操作：", "Writes: ")}{rows.map(phrase).join(" · ")}
    </p>
  );
}

function OutboundFigures({ metrics }: { metrics: Metrics }) {
  const { locale, tx } = useLocale();
  const channels = metrics.outbound;
  if (!channels) return null;
  const heading = tx("出站", "Outbound");
  if (!Array.isArray(channels)) {
    return (
      <p aria-label={heading} className="text-sm text-muted-foreground">
        {locale === "zh" ? (
          <>
            出站网关未启用。在{" "}
            <a href="#settings/chat" className={cn("text-primary", linkClass)}>设置 → 对话</a> 中启用。
          </>
        ) : (
          <>
            Outbound gateway is off. Enable it in{" "}
            <a href="#settings/chat" className={cn("text-primary", linkClass)}>Settings → Chat</a>.
          </>
        )}
      </p>
    );
  }
  return (
    <div aria-label={heading} className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h3 className="text-xs font-medium text-muted-foreground">{heading}</h3>
        <p className="text-xs text-muted-foreground">{tx("近 24 小时 · 排队为当前值", "Last 24 h · queued is current")}</p>
      </div>
      {metrics.outbound_since_start && metrics.outbound_started_at && (
        <p className="text-xs text-muted-foreground">
          {locale === "zh" ? (
            <>
              退避、熔断：自 <time dateTime={metrics.outbound_started_at}>
                {new Date(metrics.outbound_started_at).toLocaleString("zh-CN", { hour12: false })}
              </time> 起（服务启动后）
            </>
          ) : (
            <>
              Backoffs &amp; breaker: since <time dateTime={metrics.outbound_started_at}>
                {new Date(metrics.outbound_started_at).toLocaleString("en-US", { hour12: false })}
              </time> (after server start)
            </>
          )}
        </p>
      )}
      {channels.length === 0 ? (
        <p className="text-sm text-muted-foreground">{tx("暂无出站渠道", "No outbound channels")}</p>
      ) : (
        <ul className="space-y-2">
          {channels.map((channel) => {
            const failed = Object.values(channel.failed_24h).reduce((sum, count) => sum + count, 0);
            const attention = channel.breaker_state === "open" || failed > 0;
            const state = channel.breaker_state === null
              ? tx("未运行", "Not running")
              : {
                  closed: tx("未熔断", "Closed"),
                  open: tx("已熔断", "Open"),
                  half_open: tx("探测中", "Half-open"),
                }[channel.breaker_state];
            return (
              <li key={channel.channel_id} className={cn(
                "flex flex-wrap items-center gap-x-4 gap-y-2 rounded-md border px-3 py-2 text-sm",
                attention ? "border-warning/50" : "border-border",
              )}>
                <span className={cn("min-w-0 break-words font-medium", attention && "text-warning")}>
                  {channel.name}
                </span>
                <span className="tabular-nums">{tx(`排队 ${channel.queued}`, `Queued ${channel.queued}`)}</span>
                <span className="tabular-nums">{tx(`退避 ${channel.backoffs_24h}`, `Backoffs ${channel.backoffs_24h}`)}</span>
                <span className="inline-flex items-center gap-1.5 tabular-nums">
                  {tx(`熔断 ${channel.breaker_opens_24h}`, `Breaker opens ${channel.breaker_opens_24h}`)}
                  <Badge variant={channel.breaker_state === "open" ? "warning" : "outline"}>{state}</Badge>
                </span>
                <span className={cn("tabular-nums", failed > 0 && "text-warning")}>{tx(`失败 ${failed}`, `Failed ${failed}`)}</span>
                <span className="tabular-nums">{tx(`不确定 ${channel.uncertain_24h}`, `Uncertain ${channel.uncertain_24h}`)}</span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

/** The Manager's turns and proactive messages (`manager_metrics.get`), read on its own: a failed read shows here
 * and leaves the rest of the page alone. */
function ManagerMetricsSection() {
  const { locale, tx } = useLocale();
  const [days, setDays] = useState(savedWindow);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    return startRealtimeTopic(["task.changed", "system.changed"], async (signal) => {
      await fetchManagerMetrics(days, signal)
        .then((m) => { if (!signal.aborted) { setMetrics(m); setError(""); } })
        .catch((e) => { if (!signal.aborted) setError(e instanceof Error ? e.message : String(e)); });
    }, { fallbackPollMs: METRICS_REFRESH_MS });
  }, [days]);

  const choose = (next: number) => {
    if (next === days) return;
    setDays(next);
    setMetrics(null);  // the other window's figures are not this one's
    setError("");
    try {
      window.localStorage.setItem(METRIC_WINDOW_KEY, String(next));
    } catch {
      // A browser that keeps nothing keeps the default.
    }
  };

  return (
    <Section
      title={tx("Bot", "Bot")}
      meta={metrics?.enabled === false ? undefined : (
        <span role="group" aria-label={tx("指标时间窗口", "Metrics window")} className="inline-flex gap-1">
          {METRIC_WINDOWS.map((w) => (
            <button key={w.days} type="button" aria-pressed={days === w.days} onClick={() => choose(w.days)}
              className={cn("rounded-md px-2 py-0.5 pointer-coarse:min-h-11 pointer-coarse:px-3", focusable,
                days === w.days ? "bg-primary/10 text-primary" : "hover:text-foreground")}>
              {tx(w.zh, w.en)}
            </button>
          ))}
        </span>
      )}
    >
      {error && (
        <p role="alert" className={cn("text-xs text-destructive", metrics && "mb-3")}>
          {tx(
            `无法加载 Bot 指标（${error}）${metrics ? "；以下为上次读取的数据。" : "。"}`,
            `Cannot load Bot metrics (${error})${metrics ? "; these are the last numbers read." : "."}`,
          )}
        </p>
      )}
      {error && !metrics ? null : !metrics ? (
        <p className="text-sm text-muted-foreground">{tx("加载中…", "Loading…")}</p>
      ) : !metrics.enabled ? (
        <div className="space-y-4">
          <p className="text-sm text-muted-foreground">
            {locale === "zh" ? (
              <>
                体验指标已关闭。在{" "}
                <a href="#settings/chat" className={cn("text-primary", linkClass)}>设置 → 对话</a> 中开启“记录 Bot 体验指标”即可开始统计。
              </>
            ) : (
              <>
                Metrics are off. Turn on “Record Bot experience metrics” in{" "}
                <a href="#settings/chat" className={cn("text-primary", linkClass)}>Settings → Chat</a> to start recording.
              </>
            )}
          </p>
          <OutboundFigures metrics={metrics} />
        </div>
      ) : (
        <MetricFigures metrics={metrics} />
      )}
      <ManagerSessions />
    </Section>
  );
}

export function DashboardPage({ onNavigate }: { onNavigate?: (target: string) => void } = {}) {
  const { locale, tx } = useLocale();
  const waitingGates = useWaitingGates();
  const [overview, setOverview] = useState<Overview | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    return startRealtimeTopic(
      ["system.changed", "task.changed", "gate.changed", "schedule.changed", "attention.changed"],
      async (signal) => {
        await fetchOverview()
          .then((o) => {
            if (signal.aborted) return;
            setOverview(o);
            setError("");
          })
          .catch((e) => { if (!signal.aborted) setError(e.message); });
      },
      { fallbackPollMs: 5000 },
    );
  }, []);

  return (
    <div className={overview ? "space-y-6" : "flex h-full flex-col gap-6"}>
      {overview && <div className="space-y-2">
        <div>
          <h1 className="text-2xl font-bold">{tx("概览", "Dashboard")}</h1>
          <p className="mt-1 text-sm text-muted-foreground">{tx("当前系统运行全景", "What is happening now")}</p>
        </div>
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {tx(`无法刷新（${error}）；当前显示的是上次读取的数据。`, `Cannot refresh (${error}); these are the last numbers read.`)}
          </p>
        )}
        <Health unhealthy={overview.health.unhealthy} />
      </div>}
      {/* The snapshot reads independently, including before the overview's first successful read. */}
      <StatusCard />
      {!overview ? (
        <div className="flex flex-1 items-center justify-center">
          {error ? (
            <div className="text-center">
              <p className="text-lg text-destructive">{tx("连接失败", "Connection failed")}</p>
              <p className="mt-1 text-sm text-muted-foreground">{error}</p>
              <p className="mt-3 text-xs text-muted-foreground">
                {locale === "zh" ? (
                  <>请确认 <code className="text-foreground">looper serve</code> 正在运行</>
                ) : (
                  <>Make sure <code className="text-foreground">looper serve</code> is running</>
                )}
              </p>
            </div>
          ) : <p className="text-muted-foreground">{tx("正在连接…", "Connecting...")}</p>}
        </div>
      ) : <>
        <TaskCounts tasks={overview.tasks} />
        {(overview.tasks.needs_you > 0 || (waitingGates ?? 0) > 0) && (
          <div className="flex items-center justify-end">
            <a
              href="#work-items"
              data-dashboard-work-items-link=""
              className={cn("inline-flex items-center gap-1 text-xs font-medium text-primary", linkClass)}
            >
              {tx("在统一 Work Items 视图中处理 →", "Review in unified Work Items →")}
            </a>
          </div>
        )}
        <DashboardGates needsYou={overview.tasks.needs_you} waitingGates={waitingGates} revision={overview} />
        <Agents overview={overview} />
        <ManagerMetricsSection />
        <CollaborationMetricsSection />
        <TaskQualitySection />
        <IntelligenceLoopDashboard />
        <Concurrency projects={overview.projects} idle={overview.idle_projects} />
        {overview.schedules.total > 0 && <Schedules schedules={overview.schedules} />}
        <Spend spend={overview.spend_today} onNavigate={onNavigate} />
      </>}
    </div>
  );
}
