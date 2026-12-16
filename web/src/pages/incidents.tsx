import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Info,
  RefreshCw,
  ShieldAlert,
  Wrench,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  acknowledgeIncident,
  listIncidents,
  resolveIncident,
  type IncidentSeverity,
  type IncidentState,
  type IncidentSummary,
  type SystemIncident,
} from "@/lib/api-incidents";
import { useWorkLocale, type Locale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { formatWhen } from "@/lib/work";

type FilterValue = "all" | IncidentState;

const FILTERS: { value: FilterValue; zh: string; en: string }[] = [
  { value: "all", zh: "全部", en: "All" },
  { value: "open", zh: "进行中", en: "Open" },
  { value: "acknowledged", zh: "已确认", en: "Acknowledged" },
  { value: "resolved", zh: "已恢复", en: "Resolved" },
];

function severityMeta(severity: IncidentSeverity, locale: Locale): {
  label: string;
  variant: "destructive" | "warning" | "default";
} {
  if (severity === "critical") {
    return { label: locale === "en" ? "Critical" : "严重", variant: "destructive" };
  }
  if (severity === "error") {
    return { label: locale === "en" ? "Error" : "错误", variant: "destructive" };
  }
  if (severity === "warn") {
    return { label: locale === "en" ? "Warning" : "警告", variant: "warning" };
  }
  return { label: locale === "en" ? "Info" : "提示", variant: "default" };
}

function stateMeta(state: IncidentState, locale: Locale): {
  label: string;
  variant: "destructive" | "warning" | "success";
} {
  if (state === "open") {
    return { label: locale === "en" ? "Open" : "进行中", variant: "destructive" };
  }
  if (state === "acknowledged") {
    return { label: locale === "en" ? "Acknowledged" : "已确认", variant: "warning" };
  }
  return { label: locale === "en" ? "Resolved" : "已恢复", variant: "success" };
}

function formatDetailJson(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "{}";
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch {
    return trimmed;
  }
}

function filterCount(filter: FilterValue, summary: IncidentSummary | null): number | null {
  if (!summary) return null;
  if (filter === "all") return summary.open + summary.acknowledged + summary.resolved;
  return summary[filter];
}

export function IncidentsPage() {
  const { locale, tx } = useWorkLocale();
  const [filter, setFilter] = useState<FilterValue>("all");
  const [incidents, setIncidents] = useState<SystemIncident[]>([]);
  const [summary, setSummary] = useState<IncidentSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  const reload = useCallback(() => {
    setReloadToken((n) => n + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let live = true;
    setLoading(true);
    setError(null);
    listIncidents(
      filter === "all" ? { limit: 100 } : { state: filter, limit: 100 },
      controller.signal,
    )
      .then((res) => {
        if (!live || controller.signal.aborted) return;
        setIncidents(res.incidents);
        setSummary(res.summary);
      })
      .catch((err: unknown) => {
        if (!live || controller.signal.aborted) return;
        setError(errorText(err));
      })
      .finally(() => {
        if (!live || controller.signal.aborted) return;
        setLoading(false);
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [filter, reloadToken]);

  const toggleExpand = (incidentId: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(incidentId)) next.delete(incidentId);
      else next.add(incidentId);
      return next;
    });
  };

  const handleAcknowledge = async (incidentId: string) => {
    if (busyId) return;
    setBusyId(incidentId);
    setActionError(null);
    try {
      await acknowledgeIncident(incidentId);
      reload();
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleResolve = async (incidentId: string) => {
    if (busyId) return;
    setBusyId(incidentId);
    setActionError(null);
    try {
      await resolveIncident(incidentId, locale === "en" ? "Resolved by operator" : "操作者手动标记恢复");
      reload();
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="mx-auto max-w-5xl space-y-4 p-4 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex items-center gap-2">
            <ShieldAlert className="h-5 w-5 shrink-0 text-primary" aria-hidden="true" />
            <h1 className="text-lg font-semibold tracking-tight text-foreground">
              {tx("故障与告警台账", "Incidents Ledger")}
            </h1>
            {summary && summary.active > 0 && (
              <Badge variant={summary.open > 0 ? "destructive" : "warning"} className="tabular-nums">
                {tx(`${summary.active} 项活跃`, `${summary.active} active`)}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">
            {tx(
              "集中记录系统、渠道与运行时自检异常；重复故障按去重键累计，恢复健康后自动归档。",
              "Structured ledger for recurring system, channel, and runtime diagnostics. Duplicates increment in place and auto-resolve when healthy.",
            )}
          </p>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={loading}
          onClick={reload}
          className="h-8 gap-1.5 pointer-coarse:h-11"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin motion-reduce:animate-none")} aria-hidden="true" />
          <span>{tx("刷新", "Refresh")}</span>
        </Button>
      </div>

      <div
        role="tablist"
        aria-label={tx("故障状态筛选", "Filter incidents by state")}
        className="flex flex-wrap items-center gap-1.5 border-b border-border/70 pb-2.5"
      >
        {FILTERS.map((item) => {
          const active = filter === item.value;
          const count = filterCount(item.value, summary);
          return (
            <button
              key={item.value}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setFilter(item.value)}
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-lg px-3 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-11 motion-reduce:transition-none",
                active
                  ? "bg-primary/12 text-primary ring-1 ring-inset ring-primary/25"
                  : "text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
            >
              <span>{tx(item.zh, item.en)}</span>
              {count !== null && (
                <span className="rounded bg-muted/70 px-1.5 py-0.5 text-[11px] tabular-nums text-muted-foreground">
                  {count}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {actionError && (
        <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {actionError}
        </div>
      )}

      {error ? (
        <Card className="p-4">
          <div role="alert" className="flex flex-wrap items-center justify-between gap-3 text-sm">
            <div className="flex items-center gap-2 text-destructive">
              <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span className="[overflow-wrap:anywhere]">{error}</span>
            </div>
            <Button type="button" variant="outline" size="sm" onClick={reload}>
              {tx("重试", "Retry")}
            </Button>
          </div>
        </Card>
      ) : loading && incidents.length === 0 ? (
        <Card className="p-6 text-center text-sm text-muted-foreground" role="status">
          {tx("正在加载故障台账…", "Loading incidents…")}
        </Card>
      ) : incidents.length === 0 ? (
        <Card className="p-8 text-center">
          <CheckCircle2 className="mx-auto mb-2 h-8 w-8 text-success/80" aria-hidden="true" />
          <p className="text-sm font-medium text-foreground">
            {filter === "all"
              ? tx("暂无系统故障记录", "No system incidents recorded")
              : tx("当前筛选下暂无故障记录", "No incidents match this filter")}
          </p>
          <p className="mt-1 text-xs text-muted-foreground">
            {tx(
              "系统健康检查发现异常时会自动记录并去重汇总到这里。",
              "Health check failures and warnings will appear here automatically.",
            )}
          </p>
        </Card>
      ) : (
        <ul className="space-y-2.5" aria-label={tx("故障列表", "Incident list")}>
          {incidents.map((incident) => {
            const sev = severityMeta(incident.severity, locale);
            const st = stateMeta(incident.state, locale);
            const isExpanded = expanded.has(incident.incident_id);
            const isBusy = busyId === incident.incident_id;

            return (
              <li key={incident.incident_id}>
                <Card className="overflow-hidden border-border/80">
                  <div className="flex flex-col gap-2.5 p-3.5 sm:flex-row sm:items-start sm:justify-between">
                    <div className="min-w-0 flex-1 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge variant={sev.variant} className="gap-1">
                          {incident.severity === "info" ? (
                            <Info className="h-3 w-3" aria-hidden="true" />
                          ) : (
                            <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                          )}
                          <span>{sev.label}</span>
                        </Badge>
                        <Badge variant={st.variant}>{st.label}</Badge>
                        <span className="rounded bg-muted/70 px-1.5 py-0.5 font-mono text-[11px] text-foreground">
                          {incident.component}
                        </span>
                        <span className="text-[11px] text-muted-foreground">
                          {incident.source}
                        </span>
                        <Badge
                          variant="outline"
                          className="tabular-nums"
                          title={tx("累计触发次数", "Total occurrences")}
                        >
                          {tx(`×${incident.occurrences} 次`, `${incident.occurrences}×`)}
                        </Badge>
                      </div>

                      <p className="text-sm font-medium text-foreground [overflow-wrap:anywhere]">
                        {incident.summary}
                      </p>

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                        <span>
                          {tx("首次出现：", "First seen: ")}
                          <time dateTime={incident.first_seen_at}>{formatWhen(incident.first_seen_at, locale)}</time>
                        </span>
                        <span>
                          {tx("最近出现：", "Last seen: ")}
                          <time dateTime={incident.last_seen_at}>{formatWhen(incident.last_seen_at, locale)}</time>
                        </span>
                        {incident.acknowledged_by && (
                          <span>
                            {tx(`确认人：${incident.acknowledged_by}`, `Ack by: ${incident.acknowledged_by}`)}
                          </span>
                        )}
                      </div>
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                      {incident.state === "open" && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={isBusy}
                          onClick={() => void handleAcknowledge(incident.incident_id)}
                          className="h-7 gap-1 px-2.5 text-xs pointer-coarse:h-11"
                        >
                          <Check className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>{tx("确认", "Acknowledge")}</span>
                        </Button>
                      )}
                      {incident.state !== "resolved" && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={isBusy}
                          onClick={() => void handleResolve(incident.incident_id)}
                          className="h-7 gap-1 px-2.5 text-xs pointer-coarse:h-11"
                        >
                          <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                          <span>{tx("标记恢复", "Resolve")}</span>
                        </Button>
                      )}
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-expanded={isExpanded}
                        aria-controls={`incident-detail-${incident.incident_id}`}
                        onClick={() => toggleExpand(incident.incident_id)}
                        className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground pointer-coarse:h-11"
                      >
                        {isExpanded ? (
                          <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>{isExpanded ? tx("收起详情", "Hide details") : tx("详情", "Details")}</span>
                      </Button>
                    </div>
                  </div>

                  {isExpanded && (
                    <div
                      id={`incident-detail-${incident.incident_id}`}
                      className="space-y-3 border-t border-border/70 bg-muted/25 px-3.5 py-3 text-xs"
                    >
                      {incident.remediation && (
                        <div className="rounded-md border border-border/70 bg-background/80 p-2.5">
                          <div className="mb-1 flex items-center gap-1.5 font-medium text-foreground">
                            <Wrench className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                            <span>{tx("修复建议", "Remediation")}</span>
                          </div>
                          <p className="whitespace-pre-wrap text-muted-foreground [overflow-wrap:anywhere]">
                            {incident.remediation}
                          </p>
                        </div>
                      )}

                      {incident.resolution_note && (
                        <div className="text-muted-foreground">
                          <span className="font-medium text-foreground">{tx("恢复说明：", "Resolution note: ")}</span>
                          <span className="[overflow-wrap:anywhere]">{incident.resolution_note}</span>
                        </div>
                      )}

                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
                          <span className="font-medium text-foreground">{tx("原始详情", "Raw details")}</span>
                          <span className="font-mono">
                            {incident.incident_id} · {incident.dedup_key}
                          </span>
                        </div>
                        <pre className="max-h-64 overflow-x-auto rounded-md border border-border/70 bg-background p-2.5 font-mono text-[11px] leading-relaxed text-foreground">
                          {formatDetailJson(incident.detail_json)}
                        </pre>
                      </div>
                    </div>
                  )}
                </Card>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
