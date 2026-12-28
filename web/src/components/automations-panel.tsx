import { useCallback, useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  GitPullRequest,
  Layers,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Terminal,
  X,
  Zap,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  isFeatureUnavailableError,
  listAutomationRuns,
  listAutomations,
  triggerAutomation,
  updateAutomation,
  watchPrAutomation,
  type AutomationDefinition,
  type AutomationRun,
  type AutomationRunStatus,
} from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const AUTOMATION_TOPICS = ["automation.run_updated"] as const;

function runStatusBadge(status: AutomationRunStatus, tx: (zh: string, en: string) => string): { label: string; cls: string } {
  switch (status) {
    case "skipped_precheck":
      return {
        label: tx("前置门控跳过 (0 Token)", "Skipped precheck (0 tokens)"),
        cls: "border-border bg-muted/60 text-muted-foreground",
      };
    case "folded":
      return { label: tx("已折叠", "Folded"), cls: "border-primary/35 bg-primary/10 text-primary" };
    case "succeeded":
      return { label: tx("成功", "Succeeded"), cls: "border-emerald-500/35 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400" };
    case "circuit_broken":
      return { label: tx("已熔断", "Circuit broken"), cls: "border-warning/40 bg-warning/15 text-warning" };
    case "denied_sender":
      return { label: tx("非白名单拒绝", "Sender denied"), cls: "border-destructive/40 bg-destructive/15 text-destructive" };
    case "failed":
    case "timed_out":
      return {
        label: status === "timed_out" ? tx("超时", "Timed out") : tx("失败", "Failed"),
        cls: "border-destructive/40 bg-destructive/15 text-destructive",
      };
    case "running":
      return { label: tx("运行中", "Running"), cls: "border-primary/40 bg-primary/15 text-primary" };
    default:
      return { label: tx("排队中", "Pending"), cls: "border-border bg-muted/40 text-muted-foreground" };
  }
}

/**
 * Event-driven Automations panel: displays `--precheck` zero-token gate status,
 * `skipped_precheck` records, subject-key folding counts, and one-click `watch-pr` setup.
 * Gracefully hides on 403/404 with zero console errors.
 */
export function AutomationsPanel({ showUnavailableFallback = false }: { showUnavailableFallback?: boolean } = {}) {
  const { tx } = useWorkLocale();
  const [automations, setAutomations] = useState<AutomationDefinition[]>([]);
  const [runs, setRuns] = useState<AutomationRun[]>([]);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [runsOpen, setRunsOpen] = useState(true);

  // Watch-PR quick creation form (collapsed by default)
  const [watchFormOpen, setWatchFormOpen] = useState(false);
  const [entityRef, setEntityRef] = useState("");
  const [maxFixAttempts, setMaxFixAttempts] = useState("2");
  const [whoCanAsk, setWhoCanAsk] = useState("");
  const [ownerGate, setOwnerGate] = useState(true);
  const [precheckCmd, setPrecheckCmd] = useState("");
  const [creatingWatch, setCreatingWatch] = useState(false);

  const loadData = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    try {
      const [autRes, runsRes] = await Promise.all([
        listAutomations({ limit: 50 }, signal),
        listAutomationRuns({ limit: 20 }, signal),
      ]);
      if (signal?.aborted) return;
      setUnavailable(false);
      setAutomations(autRes.automations ?? []);
      setRuns(runsRes.runs ?? []);
      setError(null);
    } catch (err) {
      if (signal?.aborted) return;
      if (isFeatureUnavailableError(err)) {
        setUnavailable(true);
        setError(null);
      } else {
        setError(errorText(err));
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useRealtimeTopic(AUTOMATION_TOPICS, (signal) => loadData(signal), {
    enabled: !unavailable,
    fallbackPollMs: 30_000,
  });

  if (unavailable) {
    if (!showUnavailableFallback) return null;
    return (
      <Card data-automations-panel-unavailable="">
        <CardContent className="p-6 text-center text-xs text-muted-foreground space-y-2">
          <p>
            {tx(
              "当前服务端尚未启用事件自动化（Automations）接口。",
              "Event Automations are not enabled on this server.",
            )}
          </p>
          <p>
            <a href="#schedules" className="text-primary hover:underline">
              {tx("前往历史 Schedules 页面 →", "Open legacy Schedules →")}
            </a>
          </p>
        </CardContent>
      </Card>
    );
  }

  const skippedCount = runs.filter((r) => r.status === "skipped_precheck").length;
  const totalFolded = runs.reduce((acc, r) => acc + (r.folded_count || 0), 0);

  const handleToggleEnabled = async (aut: AutomationDefinition, nextEnabled: boolean) => {
    setBusyId(aut.automation_id);
    setError(null);
    try {
      const res = await updateAutomation(aut.automation_id, { enabled: nextEnabled });
      setAutomations((prev) => prev.map((a) => (a.automation_id === aut.automation_id ? res.automation : a)));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleTrigger = async (aut: AutomationDefinition) => {
    setBusyId(aut.automation_id);
    setError(null);
    try {
      const res = await triggerAutomation(aut.automation_id);
      setRuns((prev) => [res.run, ...prev.filter((r) => r.run_id !== res.run.run_id)].slice(0, 20));
      setNotice(
        res.skipped
          ? tx(`已跳过执行（--precheck 非 0 退出，消耗 0 Token）。`, `Skipped by --precheck (0 tokens used).`)
          : res.folded
            ? tx(`事件已折叠到当前运行中的主题。`, `Event folded into the active subject run.`)
            : tx(`已触发自动化「${aut.name}」。`, `Triggered automation "${aut.name}".`),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleCreateWatchPr = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = entityRef.trim();
    if (!trimmed || creatingWatch) return;
    setCreatingWatch(true);
    setError(null);
    try {
      const parsedAttempts = Math.min(10, Math.max(1, Number.parseInt(maxFixAttempts, 10) || 2));
      const allowList = whoCanAsk
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await watchPrAutomation({
        entity_ref: trimmed,
        max_fix_attempts: parsedAttempts,
        owner_gate: ownerGate,
        ...(allowList.length > 0 ? { who_can_ask: allowList } : {}),
        ...(precheckCmd.trim() ? { precheck_command: precheckCmd.trim() } : {}),
      });
      setAutomations((prev) => {
        const exists = prev.some((a) => a.automation_id === res.automation.automation_id);
        return exists
          ? prev.map((a) => (a.automation_id === res.automation.automation_id ? res.automation : a))
          : [res.automation, ...prev];
      });
      setEntityRef("");
      setWhoCanAsk("");
      setPrecheckCmd("");
      setWatchFormOpen(false);
      setNotice(
        tx(
          `已开启 PR 监控：${res.automation.entity_ref ?? trimmed}（熔断上限 ${parsedAttempts} 次）。`,
          `PR watch active for ${res.automation.entity_ref ?? trimmed} (max ${parsedAttempts} fix attempts).`,
        ),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCreatingWatch(false);
    }
  };

  return (
    <Card data-automations-panel="">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 space-y-1">
            <CardTitle className="flex items-center gap-2 text-base">
              <Zap className="h-4 w-4 text-primary" aria-hidden="true" />
              {tx("事件自动化与 Watch PR", "Event Automations & Watch PR")}
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              {tx(
                "支持 --precheck 零 Token 前置门控、同主题事件折叠与原 Worker 定向续轮的 PR 监控。",
                "Event-driven automations with zero-token --precheck gating, subject coalescing, and PR watch loops.",
              )}
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => setWatchFormOpen((prev) => !prev)}
              className="h-8 gap-1.5 text-xs pointer-coarse:min-h-11"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              {tx("新建 Watch PR", "Watch PR")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={loading}
              onClick={() => void loadData()}
              aria-label={tx("刷新自动化列表", "Refresh automations")}
              className="h-8 w-8 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            </Button>
          </div>
        </div>

        <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <Badge variant="outline" className="gap-1 font-normal">
            {tx(`共 ${automations.length} 条自动化`, `${automations.length} automations`)}
          </Badge>
          <Badge variant="outline" className="gap-1 font-normal">
            <Terminal className="h-3 w-3" aria-hidden="true" />
            {tx(`零 Token 拦截 ${skippedCount} 次`, `${skippedCount} precheck skips (0 tokens)`)}
          </Badge>
          <Badge variant="outline" className="gap-1 font-normal">
            <Layers className="h-3 w-3" aria-hidden="true" />
            {tx(`累计折叠事件 ${totalFolded} 条`, `${totalFolded} folded events`)}
          </Badge>
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {notice && (
          <div
            role="status"
            className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs text-foreground"
          >
            <span>{notice}</span>
            <button
              type="button"
              onClick={() => setNotice(null)}
              aria-label={tx("关闭通知", "Dismiss notice")}
              className="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-md border border-destructive/35 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="min-w-0 flex-1 break-words">{error}</span>
            <button
              type="button"
              onClick={() => setError(null)}
              aria-label={tx("关闭错误", "Dismiss error")}
              className="shrink-0 rounded p-0.5 hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}

        {watchFormOpen && (
          <form
            onSubmit={handleCreateWatchPr}
            data-watch-pr-form=""
            className="space-y-3 rounded-lg border border-border bg-muted/25 p-3"
          >
            <div className="flex items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground">
                <GitPullRequest className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                {tx("一键创建 Watch PR 监控", "Create Watch PR Automation")}
              </span>
              <button
                type="button"
                onClick={() => setWatchFormOpen(false)}
                aria-label={tx("收起表单", "Close form")}
                className="rounded p-0.5 text-muted-foreground hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <label className="space-y-1 text-xs">
                <span className="font-medium text-foreground">{tx("PR 引用 *", "PR Reference *")}</span>
                <Input
                  type="text"
                  required
                  value={entityRef}
                  onChange={(e) => setEntityRef(e.target.value)}
                  placeholder="owner/repo#123"
                  className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium text-foreground">{tx("自动修复熔断上限", "Max fix attempts")}</span>
                <Input
                  type="number"
                  min={1}
                  max={10}
                  value={maxFixAttempts}
                  onChange={(e) => setMaxFixAttempts(e.target.value)}
                  className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium text-foreground">
                  {tx("允许触发的评审人（逗号分隔）", "Allowed reviewers (comma-separated)")}
                </span>
                <Input
                  type="text"
                  value={whoCanAsk}
                  onChange={(e) => setWhoCanAsk(e.target.value)}
                  placeholder="alice, bob"
                  className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium text-foreground">{tx("可选 --precheck 命令", "Optional --precheck command")}</span>
                <Input
                  type="text"
                  value={precheckCmd}
                  onChange={(e) => setPrecheckCmd(e.target.value)}
                  placeholder="git status --porcelain"
                  className="h-8 font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </label>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <label className="inline-flex items-center gap-2 text-xs text-muted-foreground">
                <Switch
                  checked={ownerGate}
                  onChange={setOwnerGate}
                  label={tx("启用发送者白名单门控（owner_gate）", "Enforce sender allowlist (owner_gate)")}
                />
                <span>{tx("启用发送者白名单门控（owner_gate）", "Enforce sender allowlist (owner_gate)")}</span>
              </label>
              <Button
                type="submit"
                size="sm"
                disabled={creatingWatch || !entityRef.trim()}
                className="h-8 gap-1.5 text-xs pointer-coarse:min-h-11"
              >
                {creatingWatch && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                {tx("开启监控", "Start watching")}
              </Button>
            </div>
          </form>
        )}

        {/* Automations list */}
        {loading && automations.length === 0 ? (
          <div className="flex items-center gap-2 py-4 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            {tx("加载自动化配置…", "Loading automations…")}
          </div>
        ) : automations.length === 0 ? (
          <p className="rounded-md border border-border/70 bg-muted/20 px-3 py-4 text-center text-xs text-muted-foreground">
            {tx("暂无事件自动化规则，可点击右上角「新建 Watch PR」快速创建。", "No event automations yet. Click Watch PR above to create one.")}
          </p>
        ) : (
          <ul className="space-y-2">
            {automations.map((aut) => (
              <li
                key={aut.automation_id}
                data-automation-row={aut.automation_id}
                className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3 sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="break-words text-xs font-semibold text-foreground">{aut.name}</span>
                    <Badge variant="secondary" className="text-[10px]">
                      {aut.kind}
                    </Badge>
                    {aut.precheck_command && (
                      <Badge variant="outline" className="gap-1 font-mono text-[10px] text-primary">
                        <Terminal className="h-2.5 w-2.5" aria-hidden="true" />
                        --precheck
                      </Badge>
                    )}
                    {aut.owner_gate && aut.kind === "watch_pr" && (
                      <Badge variant="outline" className="gap-1 text-[10px]">
                        <ShieldCheck className="h-2.5 w-2.5" aria-hidden="true" />
                        {tx("白名单门控", "Owner gate")}
                      </Badge>
                    )}
                    {aut.once && (
                      <Badge variant="outline" className="text-[10px]">
                        {tx("一次性", "One-shot")}
                      </Badge>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-muted-foreground">
                    {aut.entity_ref && <span className="font-mono">{aut.entity_ref}</span>}
                    {aut.kind === "watch_pr" && (
                      <span>
                        {tx(
                          `修复次数 ${aut.fix_attempts_used}/${aut.max_fix_attempts}`,
                          `Fixes ${aut.fix_attempts_used}/${aut.max_fix_attempts}`,
                        )}
                      </span>
                    )}
                    {aut.subject_key_template && (
                      <span className="font-mono">
                        {tx("折叠键", "subject")}: {aut.subject_key_template}
                      </span>
                    )}
                    {aut.precheck_command && (
                      <span className="truncate font-mono" title={aut.precheck_command}>
                        $ {aut.precheck_command}
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busyId === aut.automation_id}
                    onClick={() => void handleTrigger(aut)}
                    className="h-7 gap-1 px-2 text-xs pointer-coarse:min-h-11"
                  >
                    <Play className="h-3 w-3" aria-hidden="true" />
                    {tx("立即运行", "Trigger")}
                  </Button>
                  <Switch
                    checked={aut.enabled}
                    disabled={busyId === aut.automation_id}
                    onChange={(checked) => void handleToggleEnabled(aut, checked)}
                    label={tx(`启用或停用 ${aut.name}`, `Toggle ${aut.name}`)}
                  />
                </div>
              </li>
            ))}
          </ul>
        )}

        {/* Recent runs including skipped_precheck & folded counts */}
        <div className="border-t border-border/70 pt-3">
          <button
            type="button"
            onClick={() => setRunsOpen((prev) => !prev)}
            aria-expanded={runsOpen}
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {runsOpen ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" /> : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
            {tx("最近运行记录", "Recent runs")} ({runs.length})
          </button>
          {runsOpen && (
            runs.length === 0 ? (
              <p className="mt-2 text-xs text-muted-foreground">
                {tx("尚无自动化运行记录。", "No automation runs recorded yet.")}
              </p>
            ) : (
              <ul className="mt-2 space-y-1.5">
                {runs.map((run) => {
                  const badge = runStatusBadge(run.status, tx);
                  return (
                    <li
                      key={run.run_id}
                      data-automation-run={run.run_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-muted/20 px-2.5 py-1.5 text-xs"
                    >
                      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                        <Badge variant="outline" className={cn("text-[10px] font-medium", badge.cls)}>
                          {badge.label}
                        </Badge>
                        {run.subject_key && (
                          <span className="truncate font-mono text-[11px] text-foreground">{run.subject_key}</span>
                        )}
                        {run.folded_count > 0 && (
                          <Badge variant="secondary" className="text-[10px] tabular-nums">
                            {tx(`同主题折叠 +${run.folded_count}`, `Folded +${run.folded_count}`)}
                          </Badge>
                        )}
                        {run.precheck_exit_code !== null && (
                          <span className="font-mono text-[10px] text-muted-foreground">
                            exit={run.precheck_exit_code}
                          </span>
                        )}
                      </div>
                      <span className="shrink-0 font-mono text-[10px] text-muted-foreground tabular-nums">
                        {run.llm_tokens_used === 0 ? "0 tok" : `${run.llm_tokens_used} tok`}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )
          )}
        </div>
      </CardContent>
    </Card>
  );
}
