import { useRef, useState } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, Download, RefreshCw, ShieldCheck, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  diagnoseUnpricedRuns,
  exportTaskEvalCase,
  fetchIntelligenceLoopMetrics,
  type ExportTaskCaseResult,
  type IntelligenceLoopMetrics,
  type UnpricedRunsDiagnosis,
} from "@/lib/api-intelligence-loop";
import { useLocale } from "@/lib/i18n";
import { formatUsd } from "@/lib/usage";

const DAY_OPTIONS = [7, 14, 30] as const;

function pct(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "–";
  return `${Math.round(value * 100)}%`;
}

export function IntelligenceLoopDashboard() {
  const { tx } = useLocale();
  const [expanded, setExpanded] = useState(false);
  const [days, setDays] = useState<number>(7);
  const [data, setData] = useState<IntelligenceLoopMetrics | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const [diagOpen, setDiagOpen] = useState(false);
  const [diagLoading, setDiagLoading] = useState(false);
  const [diagnosis, setDiagnosis] = useState<UnpricedRunsDiagnosis | null>(null);
  const [alertDismissed, setAlertDismissed] = useState(false);
  const [guardrailsOpen, setGuardrailsOpen] = useState(false);

  const [exportingId, setExportingId] = useState<string | null>(null);
  const [exportedByTask, setExportedByTask] = useState<Record<string, ExportTaskCaseResult>>({});
  const [exportError, setExportError] = useState("");
  const metricsSeqRef = useRef(0);
  const diagSeqRef = useRef(0);

  async function load(nextDays = days) {
    const seq = ++metricsSeqRef.current;
    setLoading(true);
    setError("");
    try {
      const res = await fetchIntelligenceLoopMetrics({ days: nextDays });
      if (seq !== metricsSeqRef.current) return;
      setData(res);
    } catch (err) {
      if (seq !== metricsSeqRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === metricsSeqRef.current) {
        setLoading(false);
      }
    }
  }

  async function loadDiagnosis(targetDays: number) {
    const seq = ++diagSeqRef.current;
    setDiagLoading(true);
    try {
      const res = await diagnoseUnpricedRuns({ days: targetDays });
      if (seq !== diagSeqRef.current) return;
      setDiagnosis(res);
    } catch (err) {
      if (seq !== diagSeqRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === diagSeqRef.current) {
        setDiagLoading(false);
      }
    }
  }

  async function handleToggle() {
    const next = !expanded;
    setExpanded(next);
    if (next && !data && !loading) {
      await load(days);
    }
  }

  async function handleDaysChange(nextDays: number) {
    setDays(nextDays);
    // Invalidate any in-flight diagnosis for the previous window.
    diagSeqRef.current += 1;
    setDiagnosis(null);
    setDiagLoading(false);
    const metricsPromise = load(nextDays);
    if (diagOpen) {
      void loadDiagnosis(nextDays);
    }
    await metricsPromise;
  }

  async function handleToggleDiagnosis() {
    const next = !diagOpen;
    setDiagOpen(next);
    if (next && !diagnosis && !diagLoading) {
      await loadDiagnosis(days);
    }
  }

  async function handleExportCandidate(taskId: string) {
    setExportingId(taskId);
    setExportError("");
    try {
      const res = await exportTaskEvalCase({ task_id: taskId, target_mode: "local_only" });
      setExportedByTask((prev) => ({ ...prev, [taskId]: res }));
    } catch (err) {
      setExportError(err instanceof Error ? err.message : String(err));
    } finally {
      setExportingId(null);
    }
  }

  const unpricedTotal = data?.task_quality.unpriced_runs.total ?? 0;

  return (
    <section
      aria-label={tx("智能闭环实盘观测", "Intelligence loop observability")}
      data-intelligence-loop-dashboard=""
      className="rounded-lg border border-border bg-card px-5 py-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={handleToggle}
          aria-expanded={expanded}
          className="flex items-center gap-2 text-left text-sm font-semibold text-foreground hover:text-primary"
        >
          {expanded ? <ChevronDown className="h-4 w-4" aria-hidden="true" /> : <ChevronRight className="h-4 w-4" aria-hidden="true" />}
          <span>{tx("智能闭环实盘观测", "Intelligence Loop Observability")}</span>
          {!expanded && (
            <span className="text-xs font-normal text-muted-foreground">
              {tx("按需展开：4 层记忆、护栏、Tidy-up、未计价诊断与 Eval 飞轮", "Expand on demand: 4-tier memory, guardrails, Tidy-up, unpriced diagnosis & eval flywheel")}
            </span>
          )}
        </button>

        {expanded && (
          <div className="flex items-center gap-1.5">
            {DAY_OPTIONS.map((opt) => (
              <Button
                key={opt}
                type="button"
                size="sm"
                variant={days === opt ? "default" : "outline"}
                onClick={() => handleDaysChange(opt)}
              >
                {opt}d
              </Button>
            ))}
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => load(days)}
              disabled={loading}
              aria-label={tx("刷新观测数据", "Refresh observability")}
            >
              <RefreshCw className={loading ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"} aria-hidden="true" />
            </Button>
          </div>
        )}
      </div>

      {expanded && (
        <div className="mt-4 space-y-4">
          {error && (
            <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              {error}
            </p>
          )}

          {loading && !data ? (
            <p className="text-xs text-muted-foreground">{tx("正在加载观测指标…", "Loading observability metrics…")}</p>
          ) : data ? (
            <>
              {unpricedTotal > 0 && !alertDismissed && (
                <div
                  role="status"
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-xs"
                >
                  <div className="flex items-center gap-2">
                    <AlertTriangle className="h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
                    <span>
                      {tx(
                        `发现 ${unpricedTotal} 条未计价运行（占比 ${pct(data.task_quality.unpriced_runs.rate)}）`,
                        `${unpricedTotal} unpriced runs detected (${pct(data.task_quality.unpriced_runs.rate)})`,
                      )}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Button type="button" size="sm" variant="outline" onClick={handleToggleDiagnosis}>
                      {diagOpen
                        ? tx("收起四类根因诊断", "Hide root-cause diagnosis")
                        : tx("展开四类根因诊断", "Diagnose 4 root causes")}
                    </Button>
                    <button
                      type="button"
                      onClick={() => setAlertDismissed(true)}
                      aria-label={tx("关闭未计价提示", "Dismiss unpriced alert")}
                      className="rounded p-1 text-muted-foreground hover:text-foreground"
                    >
                      <X className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  </div>
                </div>
              )}

              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("步骤一次通过率", "Step First-Pass Rate")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {data.task_quality.first_pass_rate.insufficient
                      ? tx(`样本不足 (n=${data.task_quality.first_pass_rate.n})`, `Insufficient (n=${data.task_quality.first_pass_rate.n})`)
                      : pct(data.task_quality.first_pass_rate.value)}
                  </div>
                  <div className="mt-1 text-[11px] text-muted-foreground">
                    {tx("平均尝试次数", "Mean attempts")}:{" "}
                    {data.task_quality.mean_attempts_per_accepted.mean != null
                      ? data.task_quality.mean_attempts_per_accepted.mean.toFixed(2)
                      : "–"}
                  </div>
                </div>

                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("单任务平均花费", "Cost / Completed Task")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {data.task_quality.cost_per_completed_task.provider_priced.mean_usd != null
                      ? formatUsd(data.task_quality.cost_per_completed_task.provider_priced.mean_usd)
                      : tx("未知", "Unknown")}
                  </div>
                  <div className="mt-1 text-[11px] text-muted-foreground">
                    {tx("未计价运行", "Unpriced runs")}: {unpricedTotal}
                  </div>
                </div>

                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("Bot 4 层记忆命中率", "4-Tier Memory Hit Rate")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {pct(data.bot_memory.hit_rate.ratio)}
                  </div>
                  <div className="mt-1 text-[11px] text-muted-foreground">
                    {data.bot_memory.hit_rate.injected_turns}/{data.bot_memory.hit_rate.eligible_turns}{" "}
                    {tx("轮 · 预算占比", "turns · budget")} {pct(data.bot_memory.hit_rate.budget_utilization_ratio)}
                  </div>
                </div>

                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("6 道护栏拦截 / 误杀率", "Guardrails / False-Positive")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {data.bot_memory.guardrails.total_events} / {pct(data.bot_memory.guardrails.false_positive_rate)}
                  </div>
                  <button
                    type="button"
                    onClick={() => setGuardrailsOpen((v) => !v)}
                    className="mt-1 text-[11px] text-primary hover:underline"
                  >
                    {guardrailsOpen ? tx("收起护栏分项", "Hide breakdown") : tx("查看护栏分项", "View breakdown")}
                  </button>
                </div>

                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("凌晨 3 点 Tidy-up 撤销率", "3am Tidy-up Undo Rate")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {pct(data.bot_memory.tidy_up.undo_rate)}
                  </div>
                  <div className="mt-1 text-[11px] text-muted-foreground">
                    {tx("已应用批次", "Applied")}: {data.bot_memory.tidy_up.batches_applied} ·{" "}
                    {tx("已撤销", "Undone")}: {data.bot_memory.tidy_up.batches_undone}
                  </div>
                </div>

                <div className="rounded-md border border-border bg-background p-3">
                  <div className="text-xs text-muted-foreground">{tx("Eval 飞轮与路由熔断", "Eval Flywheel & Circuits")}</div>
                  <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
                    {data.eval_flywheel.captured_cases_total} / {data.smart_routing_health.active_open_circuits}
                  </div>
                  <div className="mt-1 text-[11px] text-muted-foreground">
                    {tx("仓库用例", "Repo cases")}: {data.eval_flywheel.exported_repo_cases_total} ·{" "}
                    {tx("待转熔断线索", "Pending leads")}: {data.eval_flywheel.pending_circuit_break_leads}
                  </div>
                </div>
              </div>

              {guardrailsOpen && (
                <div className="rounded-md border border-border bg-muted/20 p-3 text-xs">
                  <div className="mb-2 flex items-center gap-1.5 font-medium">
                    <ShieldCheck className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                    <span>{tx("护栏事件分项统计", "Guardrail Breakdown")}</span>
                  </div>
                  <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-4">
                    {Object.entries(data.bot_memory.guardrails.by_guardrail).map(([code, count]) => (
                      <div key={code} className="flex items-center justify-between rounded border border-border/60 bg-background px-2 py-1">
                        <span className="font-mono text-[11px]">{code}</span>
                        <span className="font-mono font-semibold tabular-nums">{count}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {diagOpen && (
                <div data-unpriced-diagnosis-drawer="" className="rounded-md border border-border bg-muted/20 p-3 text-xs space-y-2">
                  <div className="font-medium">
                    {tx("unpriced_runs 四类根因诊断", "unpriced_runs 4-Cause Diagnosis")}
                  </div>
                  {diagLoading ? (
                    <p className="text-muted-foreground">{tx("正在诊断…", "Diagnosing…")}</p>
                  ) : diagnosis ? (
                    <div className="grid gap-2 md:grid-cols-2">
                      {diagnosis.causes.map((c) => (
                        <div key={c.cause} className="rounded border border-border bg-background p-2.5 space-y-1">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono font-semibold">{c.cause}</span>
                            <Badge variant={c.count > 0 ? "destructive" : "secondary"}>{c.count}</Badge>
                          </div>
                          <p className="text-[11px] text-muted-foreground">{c.remediation}</p>
                          <a href={c.target_hash} className="inline-block text-[11px] text-primary hover:underline">
                            {tx("前往修复入口", "Open remediation")} ({c.target_hash})
                          </a>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              )}

              {data.eval_flywheel.candidates.length > 0 && (
                <div className="space-y-2">
                  <div className="text-xs font-medium text-foreground">
                    {tx("失败 / 多次重试负样本（一键脱敏转 Eval 用例）", "Failed / Multi-Retry Samples (1-Click Redacted Eval Export)")}
                  </div>
                  {exportError && (
                    <p role="alert" className="text-xs text-destructive">{exportError}</p>
                  )}
                  <div className="space-y-1.5">
                    {data.eval_flywheel.candidates.slice(0, 6).map((cand) => {
                      const tid = cand.task_id || "";
                      const exported = tid ? exportedByTask[tid] : undefined;
                      return (
                        <div
                          key={tid || cand.title}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background px-3 py-2 text-xs"
                        >
                          <div className="min-w-0">
                            <div className="truncate font-medium">{cand.title}</div>
                            <div className="text-[11px] text-muted-foreground">
                              {tid} · {cand.status} · {tx("最高重试", "max attempt")} {cand.max_attempt}
                            </div>
                          </div>
                          {exported ? (
                            <span className="font-mono text-[11px] text-primary">
                              {tx("已脱敏导出", "Exported")}: {exported.export.case_id}
                            </span>
                          ) : (
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={!tid || exportingId === tid}
                              onClick={() => handleExportCandidate(tid)}
                            >
                              <Download className="mr-1 h-3 w-3" aria-hidden="true" />
                              {exportingId === tid
                                ? tx("脱敏导出中…", "Exporting…")
                                : tx("脱敏转 Eval 用例", "Export Eval Case")}
                            </Button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </>
          ) : null}
        </div>
      )}
    </section>
  );
}
