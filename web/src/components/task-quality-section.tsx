import { useEffect, useState } from "react";
import { MetricsAlertsControl } from "@/components/metrics-alerts-control";
import { fetchProjectsList, fetchRegistry } from "@/lib/api";
import { resolveLocale, txStatic, useLocale, type Locale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import {
  fetchTaskMetrics,
  type Compared,
  type FigureError,
  type MeanCost,
  type Ratio,
  type Spread,
  type TaskMetrics,
} from "@/lib/task-metrics";
import { formatUsd } from "@/lib/usage";

const WINDOW_DAYS = 7;
const COMPARISON_DAYS = 28;
const REFRESH_MS = 60_000;

const isError = (item: unknown): item is FigureError =>
  typeof item === "object" && item !== null && "error" in item;

const percent = (value: number) => `${Math.round(value * 100)}%`;
const insufficient = (n: number, locale: Locale) => txStatic(`样本不足 (n=${n})`, `Insufficient sample (n=${n})`, locale);

/** A ratio: its share, or that the sample is too small (fewer than 20 cases); never a percentage below that. */
export function ratioText(ratio: Ratio, locale: Locale = resolveLocale()): string {
  return ratio.insufficient ? insufficient(ratio.n, locale) : percent(ratio.value);
}

function interval(ratio: Ratio, locale: Locale): string | undefined {
  if (ratio.insufficient || !ratio.wilson) return undefined;
  return txStatic(
    `95% 区间 ${percent(ratio.wilson[0])}–${percent(ratio.wilson[1])} · n=${ratio.n}`,
    `95% CI ${percent(ratio.wilson[0])}–${percent(ratio.wilson[1])} · n=${ratio.n}`,
    locale,
  );
}

/** 2 min 5 s style; a dash for no sample. */
export function durationText(ms: number | null): string {
  if (ms === null) return "–";
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

/** What a case cost on average; the cases with an unknown cost are named, never counted as 0. */
export function meanCostText(cost: MeanCost, locale: Locale = resolveLocale()): string {
  if (cost.mean_usd === null) {
    return cost.unknown > 0 ? txStatic(`未知（${cost.unknown} 个）`, `unknown (${cost.unknown})`, locale) : "–";
  }
  return cost.unknown > 0
    ? txStatic(`${formatUsd(cost.mean_usd)}（另有 ${cost.unknown} 个未知）`, `${formatUsd(cost.mean_usd)} (${cost.unknown} unknown)`, locale)
    : formatUsd(cost.mean_usd);
}

function Tile({ label, value, detail, previous, alert }: {
  label: string;
  value: string;
  detail?: string;
  previous?: string;
  alert?: string;
}) {
  const { tx } = useLocale();
  return (
    <div className="rounded-lg border border-border px-4 py-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="mt-1 break-words text-xl font-bold tabular-nums">{value}</p>
      {detail && <p className="mt-0.5 text-xs text-muted-foreground">{detail}</p>}
      {previous && <p className="mt-0.5 text-xs text-muted-foreground">{tx(`前 ${COMPARISON_DAYS} 天：${previous}`, `Prev ${COMPARISON_DAYS}d: ${previous}`)}</p>}
      {alert && <p role="alert" className="mt-0.5 text-xs text-destructive">{tx(`读取失败：${alert}`, `Failed to load: ${alert}`)}</p>}
    </div>
  );
}

/** A tile for a figure of the answer: its error shows in the tile and the others stay. */
function Figure<T>({ label, item, value, previous, detail }: {
  label: string;
  item: Compared<T> | undefined;
  value: (v: T) => string;
  previous?: (v: T) => string;
  detail?: (v: T) => string | undefined;
}) {
  const { tx } = useLocale();
  if (item === undefined || isError(item)) return <Tile label={label} value="—" alert={item?.error ?? tx("没有返回", "missing")} />;
  const before = item.previous;
  return (
    <Tile
      label={label}
      value={value(item)}
      detail={detail?.(item)}
      previous={before && !isError(before) ? (previous ?? value)(before) : undefined}
    />
  );
}

const selectClass =
  "rounded-md border border-border bg-transparent px-2 py-1 text-xs pointer-coarse:min-h-11 pointer-coarse:text-base " +
  "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

type Option = { id: string; name: string };

function Switch({ label, value, options, onChange }: {
  label: string;
  value: string;
  options: Option[];
  onChange: (value: string) => void;
}) {
  const { tx } = useLocale();
  return (
    <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
      {label}
      <select aria-label={label} value={value} onChange={(e) => onChange(e.target.value)} className={selectClass}>
        <option value="">{tx("全部", "All")}</option>
        {options.map((o) => (
          <option key={o.id} value={o.id}>{o.name}</option>
        ))}
      </select>
    </label>
  );
}

function Figures({ metrics }: { metrics: TaskMetrics }) {
  const { locale, tx } = useLocale();
  const { tasks, steps, reviews } = metrics;
  const spread = (s: Spread) => `${durationText(s.p50_ms)} / ${durationText(s.p95_ms)}`;
  const ratio = (r: Ratio) => ratioText(r, locale);
  const ci = (r: Ratio) => interval(r, locale);
  const cost = (c: MeanCost) => meanCostText(c, locale);
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
      <Figure label={tx("任务成功率", "Task success rate")} item={tasks.success_rate} value={ratio} detail={ci} />
      <Figure label={tx("一次通过率", "First-pass rate")} item={steps.first_pass_rate} value={ratio} detail={ci} />
      <Figure
        label={tx("每个被接受步骤的尝试次数", "Attempts per accepted step")}
        item={steps.attempts_per_accepted_step}
        value={(s) => (s.mean === null ? "–" : s.mean.toFixed(2))}
        detail={(s) => tx(`${s.n} 个被接受的步骤`, `${s.n} accepted ${s.n === 1 ? "step" : "steps"}`)}
      />
      <Figure label={tx("评审捕获率", "Review catch rate")} item={reviews.catch_rate} value={ratio} detail={ci} />
      <Figure
        label={tx("每个被接受步骤的花费", "Cost per accepted step")}
        item={steps.cost_per_accepted_step}
        value={(c) => tx(`供应商 ${cost(c.provider_priced.total)}`, `Provider ${cost(c.provider_priced.total)}`)}
        detail={(c) => tx(
          `等价 ${cost(c.equivalent.total)} · 首次 ${cost(c.provider_priced.first)} / 重试 ${cost(c.provider_priced.retry)}`,
          `Equivalent ${cost(c.equivalent.total)} · first ${cost(c.provider_priced.first)} / retry ${cost(c.provider_priced.retry)}`,
        )}
        previous={(c) => tx(
          `供应商 ${cost(c.provider_priced.total)} · 等价 ${cost(c.equivalent.total)}`,
          `Provider ${cost(c.provider_priced.total)} · equivalent ${cost(c.equivalent.total)}`,
        )}
      />
      <Figure
        label={tx("每个完成任务的花费", "Cost per completed task")}
        item={tasks.cost_per_completed_task}
        value={(c) => tx(`供应商 ${cost(c.provider_priced)}`, `Provider ${cost(c.provider_priced)}`)}
        detail={(c) => tx(
          `等价 ${cost(c.equivalent)} · ${c.n} 个完成的任务`,
          `Equivalent ${cost(c.equivalent)} · ${c.n} completed ${c.n === 1 ? "task" : "tasks"}`,
        )}
        previous={(c) => tx(
          `供应商 ${cost(c.provider_priced)} · 等价 ${cost(c.equivalent)}`,
          `Provider ${cost(c.provider_priced)} · equivalent ${cost(c.equivalent)}`,
        )}
      />
      <Figure
        label={tx("agent 时长 P50 / P95", "Agent duration P50 / P95")}
        item={tasks.agent_duration}
        value={spread}
        detail={(s) => `n=${s.n}`}
      />
      <Figure label={tx("评审漏检数", "Review misses")} item={reviews.misses} value={(m) => String(m.count)} />
    </div>
  );
}

/** The 「任务质量」 group of the dashboard (`metrics.task_outcomes`): the last 7 days against the 28 before, read on its
 * own so that a failed read shows here and leaves the rest of the page alone. */
export function TaskQualitySection() {
  const { tx } = useLocale();
  const [project, setProject] = useState("");
  const [profile, setProfile] = useState("");
  const [projects, setProjects] = useState<Option[]>([]);
  const [profiles, setProfiles] = useState<Option[]>([]);
  const [metrics, setMetrics] = useState<TaskMetrics | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    // The switches' choices are a convenience: without them the group still reads everything.
    fetchProjectsList()
      .then((l) => alive && setProjects((l?.projects ?? []).map((p) => ({ id: p.project_id, name: p.name }))))
      .catch(() => {});
    fetchRegistry()
      .then((r) => alive && setProfiles((r?.profiles ?? []).map((p) => ({ id: p.profile_id, name: p.name }))))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    return startRealtimeTopic(["task.changed"], async (signal) => {
      await fetchTaskMetrics(WINDOW_DAYS, { project, profile }, signal)
        .then((m) => {
          if (signal.aborted) return;
          setMetrics(m);
          setError("");
        })
        .catch((e) => {
          if (!signal.aborted) setError(e instanceof Error ? e.message : String(e));
        });
    }, { fallbackPollMs: REFRESH_MS });
  }, [project, profile]);

  const choose = (set: (v: string) => void) => (value: string) => {
    set(value);
    setMetrics(null); // another selection's figures are not these
    setError("");
  };

  const heading = tx("任务质量", "Task quality");
  return (
    <section aria-label={heading} className="rounded-lg border border-border bg-card px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-2">
        <h2 className="text-sm font-semibold">{heading}</h2>
        <span className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          {tx(`最近 ${WINDOW_DAYS} 天，对照前 ${COMPARISON_DAYS} 天`, `Last ${WINDOW_DAYS} days vs. previous ${COMPARISON_DAYS} days`)}
          <Switch label={tx("项目", "Project")} value={project} options={projects} onChange={choose(setProject)} />
          <Switch label="Profile" value={profile} options={profiles} onChange={choose(setProfile)} />
        </span>
      </div>
      <div className="mt-3 space-y-3">
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {tx(
              `读取任务质量失败（${error}）${metrics ? "；显示的是上次读到的数字。" : "。"}`,
              `Cannot load task quality (${error})${metrics ? "; these are the last numbers read." : "."}`,
            )}
          </p>
        )}
        {!metrics ? (
          !error && <p className="text-sm text-muted-foreground">{tx("读取中…", "Loading…")}</p>
        ) : (
          <>
            <Figures metrics={metrics} />
            <p className="text-xs text-muted-foreground">
              {metrics.coverage_since
                ? tx(
                    `记录始于 ${new Date(metrics.coverage_since).toLocaleDateString()}，更早的任务没有回填。`,
                    `Recorded since ${new Date(metrics.coverage_since).toLocaleDateString()}; earlier tasks are not backfilled.`,
                  )
                : tx("还没有记录。", "No records yet.")}
              {" "}
              {tx("比率不足 20 个样本时不给百分比。", "Ratios with fewer than 20 cases omit percentages.")}
            </p>
            {!!metrics.missing_attempts && (
              <p role="alert" className="text-xs text-warning">
                {tx(
                  `有 ${metrics.missing_attempts} 个 Worker 运行没有记下尝试（写入失败），数字可能偏低。`,
                  `${metrics.missing_attempts} worker ${metrics.missing_attempts === 1 ? "run did" : "runs did"} not record an attempt (write failed); figures may be understated.`,
                )}
              </p>
            )}
          </>
        )}
      </div>
      <MetricsAlertsControl />
    </section>
  );
}
