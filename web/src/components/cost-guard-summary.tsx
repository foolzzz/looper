import { useEffect, useState } from "react";
import { fetchCostGuard, fetchCostHolds, type CostGuardCounter, type CostGuardView, type CostHold } from "@/lib/api-cost-guard";
import { txStatic, useLocale, type Locale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { SessionEndedError } from "@/lib/session";
import { V1Error } from "@/lib/v1";
import { cn } from "@/lib/utils";

const linkClass = "rounded-sm text-primary underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function stopped(signal: AbortSignal, error: unknown): boolean {
  return signal.aborted || error instanceof SessionEndedError || (error instanceof DOMException && error.name === "AbortError");
}

function money(value: number): string {
  return `$${Math.abs(value).toFixed(2)}`;
}

/** The typed coverage note appended to a headroom line; empty for a fully known scope. */
function coverageNote(counter: CostGuardCounter, locale: Locale): string {
  if (counter.cost_status === "estimated") {
    return txStatic(
      `估算 ${counter.estimated_runs} 次`,
      `estimated ${counter.estimated_runs} ${counter.estimated_runs === 1 ? "run" : "runs"}`,
      locale,
    );
  }
  if (counter.cost_status === "subscription_unpriced") {
    return txStatic(
      `订阅运行不计入 ${counter.subscription_unpriced_runs} 次`,
      `${counter.subscription_unpriced_runs} subscription ${counter.subscription_unpriced_runs === 1 ? "run" : "runs"} excluded`,
      locale,
    );
  }
  if (counter.cost_status === "unknown") {
    const models = Object.keys(counter.unpriced_models ?? {});
    return models.length
      ? txStatic(`缺少价格：${models.join("、")}`, `missing prices: ${models.join(", ")}`, locale)
      : txStatic("花费不完整/余量暂不可确定", "incomplete cost / headroom unavailable", locale);
  }
  return "";
}

/** Headroom for one global currency. Missing counters stay missing; other scopes are ignored. */
function currencyLine(
  view: CostGuardView,
  currency: "provider_priced_usd" | "equivalent_usd",
  label: string,
  locale: Locale,
): string {
  const cap = currency === "provider_priced_usd" ? view.daily_usd : view.daily_equivalent_usd;
  const counter = view.counters.find((row) => row.scope === "global_day" && row.scope_ref === "global" && row.currency === currency);
  if (!counter) return txStatic(`${label}：暂无守卫计数`, `${label}: no guard counter yet`, locale);
  // Only a genuine price gap hides headroom; estimated dollars already count toward the cap and subscription
  // runs never enter the dollar total.
  if (counter.cost_status === "unknown") {
    const note = coverageNote(counter, locale);
    return txStatic(`${label}：${note}`, `${label}: ${note}`, locale);
  }
  const note = coverageNote(counter, locale);
  const suffix = note ? txStatic(`（${note}）`, ` (${note})`, locale) : "";
  if (cap == null) return txStatic(`${label}：未设上限${suffix}`, `${label}: no limit set${suffix}`, locale);
  const remain = cap - counter.spent_usd - counter.reserved_usd;
  const kind = view.mode === "observe"
    ? txStatic("观察余量", "observe headroom", locale)
    : txStatic("准入余量", "enforce headroom", locale);
  if (remain < 0) return txStatic(`${label}${kind}：超出 ${money(remain)}${suffix}`, `${label} ${kind}: over by ${money(remain)}${suffix}`, locale);
  if (remain === 0) return txStatic(`${label}${kind}：剩余 $0.00${suffix}`, `${label} ${kind}: $0.00 remaining${suffix}`, locale);
  return txStatic(`${label}${kind}：剩余 ${money(remain)}${suffix}`, `${label} ${kind}: ${money(remain)} remaining${suffix}`, locale);
}

function guardLines(view: CostGuardView, stale: boolean, locale: Locale): string[] {
  const prefix = txStatic("已过期 · ", "Stale · ", locale);
  return [
    currencyLine(view, "provider_priced_usd", txStatic("真钱", "Provider-priced", locale), locale),
    currencyLine(view, "equivalent_usd", txStatic("等价花费", "Equivalent spend", locale), locale),
  ].map((line) => (stale ? `${prefix}${line}` : line));
}

/** Global admission headroom and the pending-decision count. A failed read stays inside this block. */
export function CostGuardSummary() {
  const { locale, tx } = useLocale();
  const [view, setView] = useState<CostGuardView | null>(null);
  const [guardError, setGuardError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [stale, setStale] = useState(false);
  const [guardSettled, setGuardSettled] = useState(false);
  const [holds, setHolds] = useState<CostHold[] | null>(null);
  const [holdsFailed, setHoldsFailed] = useState(false);
  const [holdsSettled, setHoldsSettled] = useState(false);

  useEffect(() => startRealtimeTopic(["system.changed", "task.changed", "attention.changed"], async (signal) => {
    await Promise.all([
      fetchCostGuard(signal).then(
        (next) => {
          if (signal.aborted) return;
          setView(next); setGuardError(""); setForbidden(false); setStale(false); setGuardSettled(true);
        },
        (error: unknown) => {
          if (stopped(signal, error)) return;
          setGuardSettled(true);
          if (error instanceof V1Error && error.status === 403) {
            setForbidden(true); setView(null); setStale(false); setGuardError(""); return;
          }
          setGuardError(error instanceof Error ? error.message : String(error));
          setStale(true);
        },
      ),
      fetchCostHolds(signal).then(
        (next) => { if (!signal.aborted) { setHolds(next.holds); setHoldsFailed(false); setHoldsSettled(true); } },
        (error: unknown) => { if (!stopped(signal, error)) { setHoldsSettled(true); setHoldsFailed(true); } },
      ),
    ]);
  }, { fallbackPollMs: 5000 }), []);

  const showHeadroom = Boolean(view && !view.problem && view.mode !== "off");
  const lines = showHeadroom && view ? guardLines(view, stale, locale) : [];
  const holdText = holds && holds.length === 0
    ? tx("没有等待决定的花费", "No pending cost decisions")
    : holds
      ? tx(`${holds.length} 条等待决定的花费`, `${holds.length} pending cost ${holds.length === 1 ? "decision" : "decisions"}`)
      : "";
  const stalePrefix = stale ? tx("已过期 · ", "Stale · ") : "";
  return <div className="mt-3 space-y-1 text-sm" aria-label={tx("花费守卫余量", "Cost guard headroom")}>
    {!guardSettled && !view && !guardError && !forbidden && <p role="status" className="text-muted-foreground">{tx("正在读取花费守卫…", "Loading cost guard…")}</p>}
    {forbidden && <p role="alert" className="text-destructive">{tx("仅操作者可查看花费余量", "Only operators can view cost headroom")}</p>}
    {guardError && !view && <p role="alert" className="text-destructive">{guardError}</p>}
    {view && stale && <p role="status" className="text-warning">{tx("余量已过期", "Headroom is stale")}</p>}
    {view?.mode === "off" && <p>{stalePrefix}{tx("守卫已关闭", "Cost guard is off")}</p>}
    {view?.problem && <p role="alert" className="text-destructive">{stalePrefix}{tx("花费不完整/余量暂不可确定", "Incomplete cost / headroom unavailable")} {view.problem}</p>}
    {lines.map((line) => <p key={line} className={cn(stale && "text-warning")}>{line}</p>)}
    {guardError && view && <p role="alert" className="text-destructive">{guardError}</p>}
    {!holdsSettled && !holdsFailed && <p role="status" className="text-muted-foreground">{tx("正在读取等待决定的花费…", "Loading pending cost decisions…")}</p>}
    {holdsFailed && <p role="alert" className="text-destructive">{tx("等待数量暂不可用", "Pending count unavailable")}</p>}
    {holds && !holdsFailed && <a href="#settings/cost" className={linkClass}>{holdText}</a>}
  </div>;
}
