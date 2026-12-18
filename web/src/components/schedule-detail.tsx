import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, Loader2, Play } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { DeleteSchedule, LastRun, NoticeText, RunHistory, ScheduleTime, usageWindowWait } from "@/components/project-schedules";
import { fetchSchedule, runSchedule, updateSchedule, type ScheduleInfo, type TaskRole } from "@/lib/api";
import { channelLabel } from "@/lib/chat-channels";
import { useLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { roleLabel } from "@/lib/runtime-catalog";
import { scheduleNotifyOptions, TASK_LIMIT_ROLES, runNotice, useNotices } from "@/lib/schedules";
import { errorText } from "@/lib/use-action";
import { runTimeoutText, seconds } from "@/lib/schedule-text";
import { profileLabel, useRegistry } from "@/lib/use-registry";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";

/** How often the schedule (next run, last result, alerts, today's spend) refreshes. */
const REFRESH_MS = 10_000;
const ROLES: TaskRole[] = ["planner", "worker", "reviewer"];
const linkClass =
  "inline-flex items-center gap-1 rounded-sm text-primary hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const CODE = "break-all rounded bg-muted/30 px-1.5 py-0.5 font-mono text-xs text-foreground/90";

/** A field of the schedule: its name, then what it is set to. */
function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0 space-y-0.5">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-words text-sm">{children}</dd>
    </div>
  );
}

/**
 * One schedule (`#schedules/<id>`): its settings, its alerts and today's spend, its switch, "Run now" and "Delete
 * schedule", and the runs it fired with their tasks. It is edited on its project's Schedules tab, which "Edit" opens.
 * `onDeleted` runs once it is deleted (back to the list).
 */
export function ScheduleDetail({ scheduleId, onDeleted }: { scheduleId: string; onDeleted: () => void }) {
  const { locale, tx, isZh } = useLocale();
  const [schedule, setSchedule] = useState<ScheduleInfo | null>(null);
  const [error, setError] = useState("");
  /** The enabled value being saved. */
  const [switching, setSwitching] = useState<boolean | null>(null);
  const [starting, setStarting] = useState(false);
  /** Bumped to reload the run history after "Run now". */
  const [runsVersion, setRunsVersion] = useState(0);
  const { notices, notify } = useNotices();
  const { registry } = useRegistry();
  const latest = useRef(0);

  const load = useCallback(() => {
    // A slow poll must not overwrite a newer answer, nor one this page just wrote.
    const mine = ++latest.current;
    fetchSchedule(scheduleId)
      .then((next) => {
        if (mine !== latest.current) return;
        setSchedule(next);
        setError("");
      })
      .catch((err) => mine === latest.current && setError(errorText(err)));
  }, [scheduleId]);

  useEffect(() => {
    return startRealtimeTopic(["schedule.changed", "task.changed"], () => {
      load();
    }, { fallbackPollMs: REFRESH_MS });
  }, [load]);

  const put = (next: ScheduleInfo) => {
    latest.current++;
    setSchedule(next);
  };

  const toggle = async (enabled: boolean) => {
    setSwitching(enabled);
    notify(scheduleId, null);
    try {
      put(await updateSchedule(scheduleId, { enabled }));
      notify(scheduleId, { text: enabled ? tx("已开启", "Turned on") : tx("已关闭", "Turned off"), tone: "ok" });
    } catch (err) {
      notify(scheduleId, {
        text: isZh
          ? `无法${enabled ? "开启" : "关闭"}：${errorText(err)}`
          : `Could not turn it ${enabled ? "on" : "off"}: ${errorText(err)}`,
        tone: "error",
      });
    } finally {
      setSwitching(null);
    }
  };

  const runNow = async () => {
    setStarting(true);
    notify(scheduleId, null);
    try {
      notify(scheduleId, runNotice(await runSchedule(scheduleId), locale));
      setRunsVersion((v) => v + 1);
      fetchSchedule(scheduleId).then(put, () => {});
    } catch (err) {
      notify(scheduleId, { text: errorText(err), tone: "error" });
    } finally {
      setStarting(false);
    }
  };

  const back = (
    <a href="#schedules" className={cn("text-sm", linkClass)}>
      <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
      {tx("全部定时任务", "All schedules")}
    </a>
  );

  if (!schedule)
    return (
      <div className="space-y-4 p-6">
        {back}
        {error ? (
          <div className="flex flex-wrap items-center gap-3">
            <p role="alert" className="text-sm text-destructive">
              {isZh ? `无法加载定时任务：${error}` : `Could not load the schedule: ${error}`}
            </p>
            <Button type="button" variant="outline" size="sm" onClick={load}>
              {tx("重试", "Retry")}
            </Button>
          </div>
        ) : (
          <div className="flex h-24 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
          </div>
        )}
      </div>
    );

  const enabled = switching ?? schedule.enabled;
  const editHref = `#projects/${encodeURIComponent(schedule.project_id)}/schedules/${encodeURIComponent(schedule.schedule_id)}`;
  const profiles = ROLES.filter((role) => schedule.profile_overrides[role]);
  const limited = TASK_LIMIT_ROLES.some((role) => schedule.task_limits[role] != null);
  const notifyOption = scheduleNotifyOptions(schedule.kind, schedule.alert_policy?.failures_after?.value ?? 3, locale).find((option) => option.value === schedule.notify);
  const profileText = (profileId: string) => {
    const profile = registry?.profiles.find((p) => p.profile_id === profileId);
    return profile ? profileLabel(profile) : profileId;
  };
  const roleText = (role: TaskRole) =>
    isZh ? (role === "planner" ? "规划者" : role === "worker" ? "执行者" : "评审者") : roleLabel(role);

  return (
    <div className="space-y-6 p-6">
      {back}
      <header className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="min-w-0 flex-1 basis-72 space-y-1">
          <h1 className="flex min-w-0 flex-wrap items-center gap-2 text-2xl font-bold">
            <span className="min-w-0 break-words">{schedule.name}</span>
            {schedule.kind === "command" && <Badge variant="outline">{tx("命令", "Command")}</Badge>}
            {!schedule.enabled && <Badge variant="outline">{tx("已关闭", "Off")}</Badge>}
          </h1>
          <p className="text-sm text-muted-foreground">
            {tx("所属项目 ", "In ")}
            <a href={`#projects/${encodeURIComponent(schedule.project_id)}`} className={linkClass}>
              {schedule.project_name}
            </a>
            {" · "}
            {schedule.description}
          </p>
          {schedule.manager_id !== "manager" && (
            <p className="text-sm text-muted-foreground">
              {tx("负责人：", "Owner: ")}{schedule.manager_name || schedule.manager_id}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex h-11 cursor-pointer items-center gap-2 text-xs text-muted-foreground sm:h-9">
            <Switch
              checked={enabled}
              onChange={toggle}
              disabled={switching !== null}
              label={isZh ? `启用 ${schedule.name}` : `Enable ${schedule.name}`}
            />
            <span className={cn(isZh ? "min-w-9" : "w-6")} aria-hidden="true">
              {enabled ? tx("已开启", "On") : tx("已关闭", "Off")}
            </span>
          </label>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={runNow}
            disabled={starting}
            aria-label={isZh ? `立即运行：${schedule.name}` : `Run now: ${schedule.name}`}
            className="h-11 sm:h-8"
          >
            {starting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            {tx("立即运行", "Run now")}
          </Button>
          <a href={editHref} className={cn("min-h-11 px-1 text-sm sm:min-h-0", linkClass)}>
            {tx("前往项目编辑", "Edit on the project")}
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </a>
          <DeleteSchedule schedule={schedule} onDeleted={onDeleted} />
        </div>
        {notices[scheduleId] && <NoticeText notice={notices[scheduleId]} />}
      </header>

      {error && (
        <p role="alert" className="text-xs text-destructive">
          {isZh ? `无法刷新定时任务：${error}` : `Could not refresh the schedule: ${error}`}
        </p>
      )}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
        <span className="text-muted-foreground">
          {schedule.usage_hold ? (
            <>
              {!schedule.enabled && tx("已关闭：不会按规则自动运行 · ", "Disabled: it does not run on its rule · ")}
              {usageWindowWait(schedule.usage_hold.until, schedule.timezone, locale)}
            </>
          ) : schedule.enabled ? (
            schedule.next_fire_at ? (
              <>
                {tx("下次执行", "Next")}{" "}
                <ScheduleTime iso={schedule.next_fire_at} timeZone={schedule.timezone} className="tabular-nums text-foreground" />
              </>
            ) : (
              tx("无下次执行", "No next run")
            )
          ) : (
            tx("已关闭：不会按规则自动运行", "Disabled: it does not run on its rule")
          )}
        </span>
        <LastRun schedule={schedule} />
        <span className="tabular-nums text-xs text-muted-foreground">
          {isZh
            ? `今日花费 ${formatUsd(schedule.spent_today_usd)}${schedule.daily_budget_usd != null ? ` / 每日上限 ${formatUsd(schedule.daily_budget_usd)}` : ""}`
            : `Today ${formatUsd(schedule.spent_today_usd)}${schedule.daily_budget_usd != null ? ` of ${formatUsd(schedule.daily_budget_usd)} a day` : ""}`}
        </span>
      </div>

      <section aria-labelledby="schedule-settings" className="rounded-lg border border-border bg-card px-5 py-4">
        <h2 id="schedule-settings" className="mb-3 text-sm font-semibold">{tx("配置详情", "Settings")}</h2>
        <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
          <Field label={tx("调度规则", "Rule")}>
            {schedule.description} <code className={CODE}>{schedule.cron}</code>
          </Field>
          <Field label={tx("时区", "Time zone")}>{schedule.timezone}</Field>
          {schedule.template_key && (
            <Field label={tx("任务模板", "Task template")}>
              {schedule.template_name || schedule.template_key}
              {Object.entries(schedule.template_inputs).map(([key, value]) => (
                <span key={key} className="block break-words text-xs text-muted-foreground">{key}: {value}</span>
              ))}
            </Field>
          )}
          <Field label={tx("工作目录", "Work directory")}>
            {schedule.work_dir ? (
              <code className={CODE}>{schedule.work_dir}</code>
            ) : schedule.template_key ? (
              tx("跟随模板与项目配置", "As the template and project set it")
            ) : (
              tx("使用项目默认目录", "The project's default")
            )}
          </Field>
          {(schedule.success_deadline || Object.values(schedule.alert_policy ?? {}).some((policy) => !policy.default)) && (
            <Field label={tx("告警规则", "Alerts")}>
              <span className="block">
                {tx("成功截止时间：", "Success deadline: ")}{schedule.success_deadline ?? tx("无", "None")}
              </span>
              <span className="block">
                {isZh
                  ? `连续失败 ${schedule.alert_policy.failures_after.value} 次触发`
                  : `${schedule.alert_policy.failures_after.value} failures in a row`}
              </span>
              <span className="block">
                {isZh
                  ? `持续无成功阈值：${schedule.alert_policy.stale_after_seconds.value == null ? "关闭" : seconds(schedule.alert_policy.stale_after_seconds.value, locale)}`
                  : `No success for ${schedule.alert_policy.stale_after_seconds.value == null ? "Off" : seconds(schedule.alert_policy.stale_after_seconds.value, locale)}`}
              </span>
              <span className="block">
                {isZh
                  ? `连续跳过 ${schedule.alert_policy.overlap_after.value} 次触发`
                  : `${schedule.alert_policy.overlap_after.value} skipped firings in a row`}
              </span>
            </Field>
          )}
          {schedule.kind !== "command" && <Field label={tx("前置检查命令", "Gate")}>
            {schedule.gate_command ? (
              <>
                <code className={CODE}>{schedule.gate_command}</code>
                {schedule.gate_timeout_seconds != null && (
                  <span className="text-muted-foreground">
                    {isZh
                      ? ` · 最长 ${seconds(schedule.gate_timeout_seconds, locale)}`
                      : ` · at most ${seconds(schedule.gate_timeout_seconds, locale)}`}
                  </span>
                )}
              </>
            ) : (
              tx("无：每次触发都启动任务", "None: every run starts a task")
            )}
          </Field>}
          <Field label={tx("通知策略", "Notify")}>
            {notifyOption?.label ?? schedule.notify}
            {schedule.notify !== "never" &&
              (schedule.notify_target
                ? ` → ${channelLabel(schedule.notify_target.channel)} · ${schedule.notify_target.chat}`
                : tx(" → 仅在控制台显示", " → the dashboard only"))}
            {schedule.notify_target && schedule.notify_target_available === false && (
              <span className="text-warning">{tx("（不可用）", " (unavailable)")}</span>
            )}
            {notifyOption && <p className="text-xs text-muted-foreground">{notifyOption.hint}</p>}
          </Field>
          {schedule.kind !== "command" && <>
          <Field label={tx("人工审批门禁", "User gates")}>
            {schedule.user_gates === "on" ? tx("已开启", "On") : tx("已关闭", "Off")}
            <p className="text-xs text-muted-foreground">
              {tx("需要项目本身已开启人工审批门禁。", "Requires user gates to be enabled for the project.")}
            </p>
            {schedule.user_gates === "on" && schedule.run_timeout_effective_seconds != null && (
              <p className="text-xs text-warning">
                {tx("等待审批的时间会计入运行超时。", "The gate's wait counts against the run timeout.")}
              </p>
            )}
          </Field>
          <Field label={tx("预算限制", "Budgets")}>
            <span className="block">
              {tx("单次运行：", "Per run: ")}
              {schedule.run_budget_usd != null ? formatUsd(schedule.run_budget_usd) : tx("跟随项目单任务上限", "the project's task cap")}
            </span>
            <span className="block">
              {tx("每日上限：", "Per day: ")}
              {schedule.daily_budget_usd != null ? formatUsd(schedule.daily_budget_usd) : tx("无上限", "no cap")}
            </span>
            {schedule.daily_budget_equivalent_usd != null && <span className="block">
              {isZh
                ? `每日等价花费上限：${formatUsd(schedule.daily_budget_equivalent_usd)}（花费守卫执行时生效）`
                : `Daily equivalent spend cap: ${formatUsd(schedule.daily_budget_equivalent_usd)} (when Cost Guard enforces)`}
            </span>}
          </Field>
          </>}
          <Field label={tx("运行超时", "Run timeout")}>
            {runTimeoutText(schedule, locale)}
          </Field>
          <Field label={tx("重叠与补跑策略", "When a run is still going")}>
            {schedule.overlap === "queue"
              ? tx("下一次排队等待（最多 1 个）", "The next one waits (at most one)")
              : schedule.overlap === "parallel"
                ? isZh
                  ? `并行启动，最多同时运行 ${schedule.max_parallel_runs} 次（可重入）`
                  : `The next one starts beside it, up to ${schedule.max_parallel_runs} at once (reentrant)`
                : tx("跳过下一次触发", "The next one is skipped")}
            {tx(" · 停机恢复后：", " · after downtime: ")}
            {schedule.catch_up === "once" ? tx("补跑一次", "run once") : tx("跳过已错过的触发", "skip what was missed")}
          </Field>
          {schedule.kind !== "command" && <>
          <Field label={tx("智能体配置", "Agent Profiles")}>
            {profiles.length === 0
              ? schedule.template_key
                ? tx("跟随模板与项目配置", "As the template and project set them")
                : tx("跟随项目配置", "As the project sets them")
              : profiles.map((role) => (
                  <span key={role} className="block">
                    {roleText(role)}: {profileText(schedule.profile_overrides[role] as string)}
                  </span>
                ))}
          </Field>
          {limited && (
            <Field label={tx("单次任务并发限制", "At once in each run's task")}>
              {TASK_LIMIT_ROLES.map((role) => (
                <span key={role} className="block">
                  {isZh ? `${roleText(role)}：` : `${roleLabel(role)}s: `}
                  {schedule.task_limits[role] ?? tx("默认（设置 → 角色）", "the default (Settings → Roles)")}
                </span>
              ))}
            </Field>
          )}
          </>}
        </dl>
        {schedule.kind === "command" ? (
          <dl className="mt-4 min-w-0 space-y-3">
            <Field label={tx("命令", "Command")}>
              <pre className="whitespace-pre-wrap break-all font-mono text-sm">{schedule.command}</pre>
            </Field>
            <Field label={tx("环境变量", "Environment")}>
              {Object.keys(schedule.env).length ? Object.entries(schedule.env).sort(([a], [b]) => a.localeCompare(b)).map(([key, value]) => (
                <code key={key} className="block whitespace-pre-wrap break-all font-mono text-xs">{key}={value}</code>
              )) : tx("无", "None")}
            </Field>
            <Field label={tx("环境变量文件", "Env file")}>
              {schedule.env_file ? <code className={CODE}>{schedule.env_file}</code> : tx("无", "None")}
            </Field>
          </dl>
        ) : <details className="mt-4 text-sm">
          <summary className="w-fit cursor-pointer rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring">
            {tx("任务需求", "Requirement")}
          </summary>
          <p className="mt-2 whitespace-pre-wrap break-words rounded-md border border-border bg-muted/20 px-3 py-2 text-sm text-foreground/90">
            {schedule.requirement}
          </p>
        </details>}
      </section>

      <RunHistory schedule={schedule} open version={runsVersion} />
    </div>
  );
}
