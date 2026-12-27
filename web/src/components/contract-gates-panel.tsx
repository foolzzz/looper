import { useCallback, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileCheck2,
  Loader2,
  Plus,
  RefreshCw,
  Scale,
  ShieldAlert,
  ShieldCheck,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  confirmRepoMergePolicy,
  createMergePreapproval,
  evaluateMergeGate,
  getRepoMergePolicy,
  isFeatureUnavailableError,
  listDecisionLedger,
  listMergePreapprovals,
  revokeMergePreapproval,
  setRepoMergePolicy,
  type DecisionLedgerEntry,
  type EvaluateMergeResult,
  type MergePolicyMode,
  type MergePreapproval,
  type RepoMergePolicy,
} from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import type { V1PendingConfirmation } from "@/lib/v1";
import { cn } from "@/lib/utils";

const GATE_TOPICS = ["contract_gate.blocked"] as const;

interface BlockedEventBanner {
  package_id: string;
  repo: string;
  gate_decision: string;
  gate_reasons: string[];
}

function formatGateReason(reason: string, tx: (zh: string, en: string) => string): string {
  switch (reason) {
    case "no_ci_jobs_executed":
      return tx("未执行任何 CI 任务（executed_ci_jobs_count = 0）", "No CI jobs executed (executed_ci_jobs_count = 0)");
    case "ci_not_green":
      return tx("CI 检查未全绿", "CI checks are not green");
    case "unresolved_review_threads":
      return tx("存在未解决的评审线程", "Unresolved review threads remain");
    case "security_relevant_change":
      return tx("涉及安全敏感变更，强制人工拍板", "Security-relevant change requires human approval");
    case "behaviour_change_detected":
      return tx("检测到行为变更，强制人工拍板", "Behaviour change detected; requires human approval");
    case "protected_path_touched":
      return tx("命中受保护路径，强制降级确认", "Protected path touched; downgraded to confirm");
    case "repo_policy_confirm_each":
      return tx("仓库策略为逐次确认（confirm_each）", "Repo policy requires per-merge confirmation");
    case "no_active_preapproval":
      return tx("无有效方案预授权框", "No active merge preapproval envelope");
    case "preapproval_paths_exceeded":
      return tx("改动路径超出预授权范围（已标记 exceeded）", "Changed paths exceeded preapproval bounds");
    default:
      return reason;
  }
}

/**
 * Code-level Contract Gates & DecisionLedger panel:
 * - RepoMergePolicy viewer & editor (confirm_each / preapproved / direct)
 * - MergePreapproval envelope list, creation, and revocation
 * - ChangePackage gate evaluation & real-time `contract_gate.blocked` alerts
 * - DecisionLedger audit trail with demoted-only filter
 * Gracefully hides on 403/404 with zero console errors.
 */
export function ContractGatesPanel() {
  const { tx } = useWorkLocale();
  const [preapprovals, setPreapprovals] = useState<MergePreapproval[]>([]);
  const [decisions, setDecisions] = useState<DecisionLedgerEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [demotedOnly, setDemotedOnly] = useState(false);
  const [blockedAlert, setBlockedAlert] = useState<BlockedEventBanner | null>(null);

  // RepoMergePolicy state
  const [repoQuery, setRepoQuery] = useState("");
  const [loadedPolicy, setLoadedPolicy] = useState<RepoMergePolicy | null>(null);
  const [policyMode, setPolicyMode] = useState<MergePolicyMode>("confirm_each");
  const [requireCiGreen, setRequireCiGreen] = useState(true);
  const [requireReviewClean, setRequireReviewClean] = useState(true);
  const [protectedPaths, setProtectedPaths] = useState("");
  const [policyBusy, setPolicyBusy] = useState(false);
  const [pendingConfirm, setPendingConfirm] = useState<V1PendingConfirmation | null>(null);

  // Preapproval form state
  const [preFormOpen, setPreFormOpen] = useState(false);
  const [preRepo, setPreRepo] = useState("");
  const [prePaths, setPrePaths] = useState("");
  const [preBranch, setPreBranch] = useState("codex/*");
  const [preMaxFiles, setPreMaxFiles] = useState("50");
  const [preCriteria, setPreCriteria] = useState("");
  const [preBusy, setPreBusy] = useState(false);

  // ChangePackage evaluation state
  const [pkgIdInput, setPkgIdInput] = useState("");
  const [evalResult, setEvalResult] = useState<EvaluateMergeResult | null>(null);
  const [evalBusy, setEvalBusy] = useState(false);
  const [ledgerOpen, setLedgerOpen] = useState(true);

  const loadData = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      try {
        const [preRes, decRes] = await Promise.all([
          listMergePreapprovals({ limit: 30 }, signal),
          listDecisionLedger({ demoted_only: demotedOnly, limit: 30 }, signal),
        ]);
        if (signal?.aborted) return;
        setUnavailable(false);
        setPreapprovals(preRes.preapprovals ?? []);
        setDecisions(decRes.decisions ?? []);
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
    },
    [demotedOnly],
  );

  useRealtimeTopic(
    GATE_TOPICS,
    (signal) => loadData(signal),
    {
      enabled: !unavailable,
      fallbackPollMs: 45_000,
      deps: [demotedOnly],
      filter: (_topic, data) => {
        if (data && typeof data.package_id === "string") {
          setBlockedAlert({
            package_id: data.package_id,
            repo: typeof data.repo === "string" ? data.repo : "",
            gate_decision: typeof data.gate_decision === "string" ? data.gate_decision : "blocked",
            gate_reasons: Array.isArray(data.gate_reasons) ? data.gate_reasons.map(String) : [],
          });
        }
        return true;
      },
    },
  );

  if (unavailable) return null;

  const handleFetchPolicy = async (event: React.FormEvent) => {
    event.preventDefault();
    const clean = repoQuery.trim();
    if (!clean || policyBusy) return;
    setPolicyBusy(true);
    setError(null);
    setPendingConfirm(null);
    try {
      const res = await getRepoMergePolicy(clean);
      setLoadedPolicy(res.policy);
      setPolicyMode(res.policy.policy);
      setRequireCiGreen(res.policy.require_ci_green);
      setRequireReviewClean(res.policy.require_review_clean);
      setProtectedPaths(res.policy.protected_paths.join(", "));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPolicyBusy(false);
    }
  };

  const handleSavePolicy = async () => {
    if (!loadedPolicy || policyBusy) return;
    setPolicyBusy(true);
    setError(null);
    try {
      const paths = protectedPaths
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await setRepoMergePolicy({
        repo: loadedPolicy.repo,
        policy: policyMode,
        require_ci_green: requireCiGreen,
        require_review_clean: requireReviewClean,
        protected_paths: paths,
      });
      if ("status" in res && res.status === "needs_confirmation") {
        setPendingConfirm(res);
      } else {
        setLoadedPolicy((res as { policy: RepoMergePolicy }).policy);
        setNotice(tx("仓库合并策略已保存。", "Repository merge policy saved."));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPolicyBusy(false);
    }
  };

  const handleConfirmPolicy = async () => {
    if (!pendingConfirm || policyBusy) return;
    setPolicyBusy(true);
    setError(null);
    try {
      const res = await confirmRepoMergePolicy(pendingConfirm.confirmation_id, pendingConfirm.session);
      if ("policy" in res) {
        setLoadedPolicy(res.policy);
        setPendingConfirm(null);
        setNotice(tx("已确认并更新仓库合并策略。", "Repository merge policy confirmed and updated."));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPolicyBusy(false);
    }
  };

  const handleCreatePreapproval = async (event: React.FormEvent) => {
    event.preventDefault();
    const repo = preRepo.trim();
    const paths = prePaths
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!repo || paths.length === 0 || preBusy) return;
    setPreBusy(true);
    setError(null);
    try {
      const res = await createMergePreapproval({
        repo,
        allowed_paths: paths,
        branch_pattern: preBranch.trim() || "codex/*",
        max_files_changed: Math.min(500, Math.max(1, Number.parseInt(preMaxFiles, 10) || 50)),
        acceptance_criteria: preCriteria.trim(),
      });
      setPreapprovals((prev) => [res.preapproval, ...prev]);
      setPreFormOpen(false);
      setPreRepo("");
      setPrePaths("");
      setPreCriteria("");
      setNotice(tx(`已创建预授权框 ${res.preapproval.preapproval_id}。`, `Created preapproval ${res.preapproval.preapproval_id}.`));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPreBusy(false);
    }
  };

  const handleRevokePreapproval = async (id: string) => {
    setPreBusy(true);
    setError(null);
    try {
      const res = await revokeMergePreapproval(id);
      setPreapprovals((prev) => prev.map((p) => (p.preapproval_id === id ? res.preapproval : p)));
      setNotice(tx("已撤销该方案预授权框。", "Preapproval revoked."));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPreBusy(false);
    }
  };

  const handleEvaluatePackage = async (event: React.FormEvent) => {
    event.preventDefault();
    const pid = pkgIdInput.trim();
    if (!pid || evalBusy) return;
    setEvalBusy(true);
    setError(null);
    try {
      const res = await evaluateMergeGate(pid);
      setEvalResult(res);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setEvalBusy(false);
    }
  };

  return (
    <Card data-contract-gates-panel="">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 space-y-1">
            <CardTitle className="flex items-center gap-2 text-base">
              <Scale className="h-4 w-4 text-primary" aria-hidden="true" />
              {tx("代码级契约门禁与决策审计", "Contract Gates & Decision Ledger")}
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              {tx(
                "管理仓库合并策略（默认 confirm_each）、方案预授权框、交付包拦截明细与无依据自动降档审计。",
                "Manage repository merge policies (default confirm_each), merge preapprovals, change package evaluations, and decision ledger audits.",
              )}
            </p>
          </div>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={loading}
            onClick={() => void loadData()}
            aria-label={tx("刷新契约门禁数据", "Refresh contract gates")}
            className="h-8 w-8 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
          </Button>
        </div>
      </CardHeader>

      <CardContent className="space-y-5">
        {blockedAlert && (
          <div
            role="alert"
            data-contract-gate-blocked-alert=""
            className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/15 px-3 py-2 text-xs text-warning"
          >
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <div className="min-w-0 flex-1 space-y-1">
              <p className="font-semibold">
                {tx(
                  `合并门禁已拦截 ${blockedAlert.repo || blockedAlert.package_id}（${blockedAlert.gate_decision}）`,
                  `Merge gate blocked ${blockedAlert.repo || blockedAlert.package_id} (${blockedAlert.gate_decision})`,
                )}
              </p>
              {blockedAlert.gate_reasons.length > 0 && (
                <ul className="list-disc pl-4 text-[11px]">
                  {blockedAlert.gate_reasons.map((r) => (
                    <li key={r}>{formatGateReason(r, tx)}</li>
                  ))}
                </ul>
              )}
            </div>
            <button
              type="button"
              onClick={() => setBlockedAlert(null)}
              aria-label={tx("关闭拦截提醒", "Dismiss blocked alert")}
              className="shrink-0 rounded p-0.5 hover:bg-warning/20"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}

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
              className="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground"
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
              className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}

        {/* 1. RepoMergePolicy */}
        <section className="space-y-2.5">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
            <ShieldCheck className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            {tx("仓库合并策略（RepoMergePolicy）", "Repository Merge Policy")}
          </h3>
          <form onSubmit={handleFetchPolicy} className="flex flex-wrap items-center gap-2">
            <Input
              type="text"
              value={repoQuery}
              onChange={(e) => setRepoQuery(e.target.value)}
              placeholder="owner/repo"
              aria-label={tx("仓库名称", "Repository name")}
              className="h-8 max-w-xs font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
            />
            <Button
              type="submit"
              size="sm"
              variant="outline"
              disabled={policyBusy || !repoQuery.trim()}
              className="h-8 text-xs pointer-coarse:min-h-11"
            >
              {tx("查询策略", "Load policy")}
            </Button>
          </form>

          {loadedPolicy && (
            <div className="space-y-3 rounded-lg border border-border bg-muted/20 p-3 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-mono font-semibold text-foreground">{loadedPolicy.repo}</span>
                {loadedPolicy.is_default && (
                  <Badge variant="outline" className="text-[10px]">
                    {tx("默认安全回退", "Safe default")}
                  </Badge>
                )}
              </div>
              <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label={tx("合并策略模式", "Merge policy mode")}>
                {(["confirm_each", "preapproved", "direct"] as const).map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    role="radio"
                    aria-checked={policyMode === mode}
                    onClick={() => setPolicyMode(mode)}
                    className={cn(
                      "rounded-md border px-2.5 py-1 text-xs font-medium transition-colors pointer-coarse:min-h-11",
                      policyMode === mode
                        ? "border-primary bg-primary/15 text-foreground"
                        : "border-border bg-background text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {mode}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap gap-4">
                <label className="inline-flex items-center gap-2">
                  <Switch
                    checked={requireCiGreen}
                    onChange={setRequireCiGreen}
                    label={tx("要求 CI 全绿", "Require CI green")}
                  />
                  <span>{tx("要求 CI 全绿", "Require CI green")}</span>
                </label>
                <label className="inline-flex items-center gap-2">
                  <Switch
                    checked={requireReviewClean}
                    onChange={setRequireReviewClean}
                    label={tx("要求评审清零", "Require clean reviews")}
                  />
                  <span>{tx("要求评审清零", "Require clean reviews")}</span>
                </label>
              </div>
              <label className="block space-y-1">
                <span className="text-muted-foreground">
                  {tx("受保护路径（逗号分隔 glob）", "Protected paths (comma-separated globs)")}
                </span>
                <Input
                  type="text"
                  value={protectedPaths}
                  onChange={(e) => setProtectedPaths(e.target.value)}
                  placeholder="looper/db/migrations/**, .github/workflows/**"
                  className="h-8 font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </label>

              {pendingConfirm ? (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning/40 bg-warning/15 p-2.5 text-warning">
                  <span className="min-w-0 flex-1 break-words">{pendingConfirm.impact}</span>
                  <div className="flex shrink-0 items-center gap-1.5">
                    <Button type="button" size="sm" onClick={() => void handleConfirmPolicy()} disabled={policyBusy} className="h-7 text-xs">
                      {tx("确认保存", "Confirm save")}
                    </Button>
                    <Button type="button" size="sm" variant="ghost" onClick={() => setPendingConfirm(null)} className="h-7 text-xs">
                      {tx("取消", "Cancel")}
                    </Button>
                  </div>
                </div>
              ) : (
                <Button type="button" size="sm" onClick={() => void handleSavePolicy()} disabled={policyBusy} className="h-8 text-xs pointer-coarse:min-h-11">
                  {tx("保存策略", "Save policy")}
                </Button>
              )}
            </div>
          )}
        </section>

        {/* 2. MergePreapproval */}
        <section className="space-y-2.5 border-t border-border/70 pt-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold text-foreground">
              {tx("方案预授权框（MergePreapproval）", "Merge Preapproval Envelopes")} ({preapprovals.length})
            </h3>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => setPreFormOpen((prev) => !prev)}
              className="h-7 gap-1 px-2 text-xs pointer-coarse:min-h-11"
            >
              <Plus className="h-3 w-3" aria-hidden="true" />
              {tx("新增预授权", "New preapproval")}
            </Button>
          </div>

          {preFormOpen && (
            <form onSubmit={handleCreatePreapproval} className="space-y-2.5 rounded-lg border border-border bg-muted/25 p-3">
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <Input
                  type="text"
                  required
                  value={preRepo}
                  onChange={(e) => setPreRepo(e.target.value)}
                  placeholder="owner/repo"
                  aria-label={tx("预授权仓库", "Preapproval repo")}
                  className="h-8 font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
                <Input
                  type="text"
                  required
                  value={prePaths}
                  onChange={(e) => setPrePaths(e.target.value)}
                  placeholder={tx("允许路径 glob，如 web/src/**", "Allowed paths glob, e.g. web/src/**")}
                  aria-label={tx("允许路径", "Allowed paths")}
                  className="h-8 font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
                <Input
                  type="text"
                  value={preBranch}
                  onChange={(e) => setPreBranch(e.target.value)}
                  placeholder="codex/*"
                  aria-label={tx("分支模式", "Branch pattern")}
                  className="h-8 font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
                <Input
                  type="number"
                  min={1}
                  max={500}
                  value={preMaxFiles}
                  onChange={(e) => setPreMaxFiles(e.target.value)}
                  placeholder="50"
                  aria-label={tx("最大改动文件数", "Max files changed")}
                  className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              </div>
              <Input
                type="text"
                value={preCriteria}
                onChange={(e) => setPreCriteria(e.target.value)}
                placeholder={tx("验收标准（可选）", "Acceptance criteria (optional)")}
                className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
              />
              <div className="flex justify-end gap-2">
                <Button type="button" size="sm" variant="ghost" onClick={() => setPreFormOpen(false)} className="h-7 text-xs">
                  {tx("取消", "Cancel")}
                </Button>
                <Button type="submit" size="sm" disabled={preBusy} className="h-7 text-xs">
                  {tx("创建预授权框", "Create envelope")}
                </Button>
              </div>
            </form>
          )}

          {preapprovals.length === 0 ? (
            <p className="text-xs text-muted-foreground">{tx("暂无预授权框记录。", "No merge preapprovals found.")}</p>
          ) : (
            <ul className="space-y-1.5">
              {preapprovals.map((pre) => (
                <li
                  key={pre.preapproval_id}
                  data-preapproval-row={pre.preapproval_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-card px-3 py-2 text-xs"
                >
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-mono font-semibold text-foreground">{pre.repo}</span>
                      <Badge
                        variant="outline"
                        className={cn(
                          "text-[10px]",
                          pre.status === "active"
                            ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
                            : pre.status === "exceeded"
                              ? "border-destructive/40 bg-destructive/15 text-destructive"
                              : "border-border bg-muted/50 text-muted-foreground",
                        )}
                      >
                        {pre.status}
                      </Badge>
                      <span className="font-mono text-[11px] text-muted-foreground">{pre.branch_pattern}</span>
                    </div>
                    <p className="truncate font-mono text-[11px] text-muted-foreground">
                      {pre.allowed_paths.join(", ")} · max {pre.max_files_changed} files
                    </p>
                  </div>
                  {pre.status === "active" && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={preBusy}
                      onClick={() => void handleRevokePreapproval(pre.preapproval_id)}
                      className="h-7 px-2 text-xs text-destructive hover:bg-destructive/10 pointer-coarse:min-h-11"
                    >
                      {tx("撤销", "Revoke")}
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>

        {/* 3. ChangePackage gate inspection */}
        <section className="space-y-2.5 border-t border-border/70 pt-4">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
            <FileCheck2 className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            {tx("交付包门禁评估（ChangePackage）", "Change Package Gate Evaluation")}
          </h3>
          <form onSubmit={handleEvaluatePackage} className="flex flex-wrap items-center gap-2">
            <Input
              type="text"
              value={pkgIdInput}
              onChange={(e) => setPkgIdInput(e.target.value)}
              placeholder="cpkg_..."
              aria-label={tx("交付包 ID", "Change package ID")}
              className="h-8 max-w-xs font-mono text-xs pointer-coarse:h-11 pointer-coarse:text-base"
            />
            <Button type="submit" size="sm" variant="outline" disabled={evalBusy || !pkgIdInput.trim()} className="h-8 text-xs pointer-coarse:min-h-11">
              {evalBusy && <Loader2 className="mr-1 h-3 w-3 animate-spin" aria-hidden="true" />}
              {tx("评估门禁", "Evaluate gate")}
            </Button>
          </form>

          {evalResult && (
            <div data-change-package-result="" className="space-y-2 rounded-lg border border-border bg-muted/20 p-3 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                {evalResult.allowed ? (
                  <CheckCircle2 className="h-4 w-4 text-emerald-500" aria-hidden="true" />
                ) : (
                  <ShieldAlert className="h-4 w-4 text-warning" aria-hidden="true" />
                )}
                <span className="font-semibold text-foreground">
                  {evalResult.package.repo} ({evalResult.package.branch})
                </span>
                <Badge variant="outline" className="text-[10px]">
                  {evalResult.gate_decision}
                </Badge>
                <span className="font-mono text-[11px] text-muted-foreground">
                  CI jobs: {evalResult.package.executed_ci_jobs_count}
                </span>
              </div>
              {evalResult.gate_reasons.length > 0 && (
                <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-muted-foreground">
                  {evalResult.gate_reasons.map((r) => (
                    <li key={r}>{formatGateReason(r, tx)}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </section>

        {/* 4. DecisionLedger audit */}
        <section className="space-y-2.5 border-t border-border/70 pt-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => setLedgerOpen((prev) => !prev)}
              aria-expanded={ledgerOpen}
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground hover:text-primary"
            >
              {ledgerOpen ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" /> : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
              {tx("自主决策审计账本（DecisionLedger）", "Decision Ledger Audit")} ({decisions.length})
            </button>
            <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
              <Switch
                checked={demotedOnly}
                onChange={setDemotedOnly}
                label={tx("仅看自动降档", "Demoted only")}
              />
              <span>{tx("仅看自动降档", "Demoted only")}</span>
            </label>
          </div>

          {ledgerOpen && (
            decisions.length === 0 ? (
              <p className="text-xs text-muted-foreground">{tx("暂无决策审计记录。", "No decision ledger entries yet.")}</p>
            ) : (
              <ul className="space-y-1.5">
                {decisions.map((entry) => (
                  <li
                    key={entry.decision_id}
                    data-decision-row={entry.decision_id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-muted/20 px-2.5 py-1.5 text-xs"
                  >
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-mono font-medium text-foreground">{entry.action_class}</span>
                        <Badge variant="outline" className="font-mono text-[10px]">
                          {entry.requested_level} → {entry.level_applied}
                        </Badge>
                        <Badge variant="secondary" className="text-[10px]">
                          basis: {entry.basis_kind}
                        </Badge>
                        {entry.demoted && (
                          <Badge variant="outline" className="border-warning/40 bg-warning/15 text-[10px] text-warning">
                            {tx("无依据降档", "Demoted")}
                          </Badge>
                        )}
                      </div>
                      {entry.demote_reason && (
                        <p className="text-[11px] text-muted-foreground">{entry.demote_reason}</p>
                      )}
                    </div>
                    <Badge variant="outline" className="shrink-0 text-[10px]">
                      {entry.outcome}
                    </Badge>
                  </li>
                ))}
              </ul>
            )
          )}
        </section>
      </CardContent>
    </Card>
  );
}
