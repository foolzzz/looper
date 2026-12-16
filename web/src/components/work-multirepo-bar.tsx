import { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  FolderGit2,
  GitBranch,
  Layers,
  Loader2,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  aggregateWorkspaceGroupStatus,
  cleanupTaskWorktrees,
  getWorkspaceGroup,
  provisionTaskWorktrees,
  type RepoFileStatus,
  type WorkspaceGroup,
  type WorkspaceGroupAggregateStatus,
  type WorkspaceGroupRepoStatus,
} from "@/lib/api-multirepo";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { isMissingOperation } from "@/lib/work";
import { cn } from "@/lib/utils";

const COMPANION_FILE_BADGE: Record<RepoFileStatus["status"], { label: string; cls: string }> = {
  added: { label: "A", cls: "text-success" },
  untracked: { label: "U", cls: "text-success" },
  modified: { label: "M", cls: "text-warning" },
  deleted: { label: "D", cls: "text-destructive" },
  renamed: { label: "R", cls: "text-primary" },
  copied: { label: "C", cls: "text-primary" },
  type_changed: { label: "T", cls: "text-warning" },
  conflicted: { label: "!", cls: "text-destructive" },
  unknown: { label: "?", cls: "text-muted-foreground" },
};

interface FeedbackBanner {
  kind: "success" | "warning" | "error";
  text: string;
  canForceCleanup?: boolean;
}

export interface WorkMultiRepoBarProps {
  taskId: string;
  projectId?: string;
  selectedAlias: string;
  onSelectRepo: (repo: WorkspaceGroupRepoStatus | null) => void;
  onMutated?: () => void;
  refreshToken?: number;
}

export function WorkMultiRepoBar({
  taskId,
  projectId,
  selectedAlias,
  onSelectRepo,
  onMutated,
  refreshToken = 0,
}: WorkMultiRepoBarProps) {
  const { tx } = useWorkLocale();
  const [group, setGroup] = useState<WorkspaceGroup | null>(null);
  const [status, setStatus] = useState<WorkspaceGroupAggregateStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [localRefresh, setLocalRefresh] = useState(0);

  const [confirmMode, setConfirmMode] = useState<"none" | "provision" | "cleanup">("none");
  const [branchInput, setBranchInput] = useState("");
  const [forceCleanup, setForceCleanup] = useState(false);
  const [busyAction, setBusyAction] = useState<"provision" | "cleanup" | null>(null);
  const [banner, setBanner] = useState<FeedbackBanner | null>(null);

  const queryParams = projectId ? { task_id: taskId, project_id: projectId } : { task_id: taskId };

  useEffect(() => {
    setGroup(null);
    setStatus(null);
    setLoadError("");
    setBanner(null);
    setConfirmMode("none");
    setBranchInput("");
    setForceCleanup(false);
  }, [taskId, projectId]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setLoadError("");

    getWorkspaceGroup(queryParams, ctrl.signal)
      .then(async (grp) => {
        if (!live || ctrl.signal.aborted) return;
        const companions = Array.isArray(grp?.companion_repos) ? grp.companion_repos : [];
        const normalized: WorkspaceGroup = {
          project_id: grp?.project_id ?? projectId ?? "",
          primary_work_dir: grp?.primary_work_dir ?? null,
          companion_repos: companions,
          worktree_base: grp?.worktree_base ?? null,
        };
        setGroup(normalized);
        if (companions.length === 0) {
          setStatus(null);
          return;
        }
        const agg = await aggregateWorkspaceGroupStatus(
          { task_id: taskId, project_id: normalized.project_id },
          ctrl.signal,
        );
        if (!live || ctrl.signal.aborted) return;
        setStatus(agg);
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        if (isMissingOperation(err)) {
          setGroup(null);
          setStatus(null);
          return;
        }
        setLoadError(errorText(err));
      })
      .finally(() => {
        if (live && !ctrl.signal.aborted) setLoading(false);
      });

    return () => {
      live = false;
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskId, projectId, refreshToken, localRefresh]);

  // Keep selected companion repo details synced after status refresh.
  useEffect(() => {
    if (!status || selectedAlias === "primary") return;
    const updated = status.repos.find((r) => r.alias === selectedAlias) ?? null;
    onSelectRepo(updated);
  }, [status, selectedAlias, onSelectRepo]);

  const handleProvision = useCallback(async () => {
    if (busyAction || !group) return;
    setBusyAction("provision");
    setBanner(null);
    try {
      const res = await provisionTaskWorktrees({
        project_id: group.project_id,
        task_id: taskId,
        branch: branchInput.trim() || null,
      });
      if (!res.ok) {
        const rolled = res.rolled_back.length > 0
          ? tx(`（已原子回滚：${res.rolled_back.join(", ")}）`, ` (atomically rolled back: ${res.rolled_back.join(", ")})`)
          : "";
        const rollbackErrs = res.rollback_errors.length > 0
          ? tx(`（回滚异常：${res.rollback_errors.join("; ")}）`, ` (rollback errors: ${res.rollback_errors.join("; ")})`)
          : "";
        setBanner({
          kind: "error",
          text: `${tx("创建对齐 Worktree 失败：", "Failed to provision aligned worktrees: ")}${res.error ?? tx("未知错误", "unknown")}${rolled}${rollbackErrs}`,
        });
      } else {
        setBanner({
          kind: "success",
          text: tx(
            `已为 ${res.worktrees.length} 个仓库创建对齐 Worktree（分支 ${res.branch}）。`,
            `Provisioned aligned worktrees for ${res.worktrees.length} repo(s) on branch ${res.branch}.`,
          ),
        });
        setConfirmMode("none");
        setBranchInput("");
        setLocalRefresh((n) => n + 1);
        onMutated?.();
      }
    } catch (err) {
      setBanner({
        kind: "error",
        text: `${tx("创建对齐 Worktree 失败：", "Failed to provision aligned worktrees: ")}${errorText(err)}`,
      });
    } finally {
      setBusyAction(null);
    }
  }, [busyAction, group, taskId, branchInput, tx, onMutated]);

  const handleCleanup = useCallback(async (forceOverride?: boolean) => {
    if (busyAction || !group) return;
    const useForce = forceOverride ?? forceCleanup;
    setBusyAction("cleanup");
    setBanner(null);
    try {
      const res = await cleanupTaskWorktrees({
        project_id: group.project_id,
        task_id: taskId,
        force: useForce,
      });
      if (!res.ok) {
        const dirtyItems = res.results.filter((r) => r.status === "refused_dirty");
        if (dirtyItems.length > 0 && !useForce) {
          const names = dirtyItems.map((d) => `${d.alias}(${d.dirty_count})`).join(", ");
          setBanner({
            kind: "warning",
            text: tx(
              `以下仓库存在未提交改动，已阻止清理：${names}。请先提交或选择强制清理。`,
              `Refused to clean dirty worktree(s): ${names}. Commit changes or force cleanup.`,
            ),
            canForceCleanup: true,
          });
        } else {
          const errs = res.results.filter((r) => r.error).map((r) => `${r.alias}: ${r.error}`).join("; ");
          setBanner({
            kind: "error",
            text: `${tx("清理 Worktree 失败：", "Cleanup failed: ")}${errs || tx("未知错误", "unknown")}`,
          });
        }
      } else {
        const removedCount = res.results.filter((r) => r.status === "removed").length;
        setBanner({
          kind: "success",
          text: tx(
            `已清理 ${removedCount} 个任务 Worktree。`,
            `Cleaned up ${removedCount} task worktree(s).`,
          ),
        });
        setConfirmMode("none");
        setForceCleanup(false);
      }
      setLocalRefresh((n) => n + 1);
      onMutated?.();
    } catch (err) {
      setBanner({
        kind: "error",
        text: `${tx("清理 Worktree 失败：", "Cleanup failed: ")}${errorText(err)}`,
      });
    } finally {
      setBusyAction(null);
    }
  }, [busyAction, group, taskId, forceCleanup, tx, onMutated]);

  // Render nothing intrusive if no companion repos are configured and no error.
  if (!loadError && (!group || group.companion_repos.length === 0)) {
    return null;
  }

  return (
    <div
      data-multirepo-bar=""
      className="space-y-2 border-b border-border bg-card px-4 py-2.5 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
            <Layers className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            {tx("多仓联动", "Multi-Repo")}
          </span>
          {status && (
            <>
              <span
                className={cn(
                  "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium",
                  status.branch_aligned
                    ? "border-success/30 bg-success/15 text-success"
                    : "border-warning/30 bg-warning/15 text-warning",
                )}
              >
                {status.branch_aligned ? (
                  <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                ) : (
                  <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                )}
                {status.branch_aligned ? tx("分支已对齐", "Aligned") : tx("分支未对齐", "Diverged")}
              </span>
              {status.provisioned_count > 0 && (
                <Badge variant="outline" className="text-[11px] tabular-nums">
                  {tx(
                    `Worktree ${status.provisioned_count}/${status.total_repos}`,
                    `Worktrees ${status.provisioned_count}/${status.total_repos}`,
                  )}
                </Badge>
              )}
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {group && group.companion_repos.length > 0 && (
            <>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busyAction !== null}
                onClick={() => setConfirmMode((m) => (m === "provision" ? "none" : "provision"))}
                className="h-7 gap-1 px-2 text-xs"
              >
                <FolderGit2 className="h-3 w-3" aria-hidden="true" />
                {tx("建齐 Worktree", "Provision Aligned Worktrees")}
              </Button>
              {status && status.provisioned_count > 0 && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busyAction !== null}
                  onClick={() => setConfirmMode((m) => (m === "cleanup" ? "none" : "cleanup"))}
                  className="h-7 gap-1 px-2 text-xs"
                >
                  <Trash2 className="h-3 w-3" aria-hidden="true" />
                  {tx("清理", "Clean Up")}
                </Button>
              )}
            </>
          )}
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={loading}
            aria-label={tx("刷新多仓状态", "Refresh multi-repo status")}
            title={tx("刷新多仓状态", "Refresh multi-repo status")}
            onClick={() => setLocalRefresh((n) => n + 1)}
            className="h-7 px-2 text-xs"
          >
            <RefreshCw className={cn("h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
          </Button>
        </div>
      </div>

      {loadError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/15 px-2.5 py-1.5 text-xs text-destructive"
        >
          <span className="min-w-0 flex-1 break-words">
            {tx("加载多仓状态失败：", "Failed to load workspace group: ")}
            {loadError}
          </span>
          <div className="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => setLocalRefresh((n) => n + 1)}
              className="h-6 px-2 text-[11px] text-destructive hover:bg-destructive/15"
            >
              {tx("重试", "Retry")}
            </Button>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss notice")}
              onClick={() => setLoadError("")}
              className="rounded p-0.5 text-destructive hover:bg-destructive/15"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {banner && (
        <div
          role={banner.kind === "error" ? "alert" : "status"}
          className={cn(
            "flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-xs",
            banner.kind === "success" && "border-success/30 bg-success/15 text-success",
            banner.kind === "warning" && "border-warning/30 bg-warning/15 text-warning",
            banner.kind === "error" && "border-destructive/30 bg-destructive/15 text-destructive",
          )}
        >
          <span className="min-w-0 flex-1 break-words">{banner.text}</span>
          <div className="flex shrink-0 items-center gap-1">
            {banner.canForceCleanup && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busyAction !== null}
                onClick={() => {
                  setConfirmMode("cleanup");
                  setForceCleanup(true);
                  setBanner(null);
                }}
                className="h-6 px-2 text-[11px]"
              >
                {tx("强制清理…", "Force Clean Up…")}
              </Button>
            )}
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss notice")}
              onClick={() => setBanner(null)}
              className="rounded p-0.5 hover:bg-muted/40"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {confirmMode === "provision" && (
        <div className="space-y-2 rounded-md border border-border bg-muted/40 p-2.5">
          <p className="text-xs text-foreground">
            {tx(
              `确认在组内全部仓库原子创建对齐 Worktree（留空默认使用 codex/${status?.task_slug ?? taskId}）？任一仓库失败会自动回滚。`,
              `Atomically provision aligned worktrees across all repos (default branch codex/${status?.task_slug ?? taskId})? Any partial failure rolls back automatically.`,
            )}
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              value={branchInput}
              onChange={(e) => setBranchInput(e.target.value)}
              disabled={busyAction !== null}
              placeholder={`codex/${status?.task_slug ?? taskId}`}
              aria-label={tx("目标分支名", "Target branch name")}
              className="h-7 max-w-xs font-mono text-xs"
            />
            <Button
              type="button"
              size="sm"
              disabled={busyAction !== null}
              onClick={() => void handleProvision()}
              className="h-7 gap-1 px-2.5 text-xs"
            >
              {busyAction === "provision" && <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />}
              {tx("确认创建", "Confirm Provision")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busyAction !== null}
              onClick={() => setConfirmMode("none")}
              className="h-7 px-2 text-xs"
            >
              {tx("取消", "Cancel")}
            </Button>
          </div>
        </div>
      )}

      {confirmMode === "cleanup" && (
        <div
          className={cn(
            "space-y-2 rounded-md border p-2.5",
            forceCleanup
              ? "border-destructive/30 bg-destructive/15"
              : "border-border bg-muted/40",
          )}
        >
          <p className={cn("text-xs", forceCleanup ? "font-medium text-destructive" : "text-foreground")}>
            {forceCleanup
              ? tx(
                  "警告：强制清理将永久丢弃任务 Worktree 中所有未提交与未跟踪改动且不可恢复。请再次确认。",
                  "Warning: Force clean up will permanently discard all uncommitted and untracked changes in these task worktrees and cannot be undone.",
                )
              : tx(
                  "确认清理本任务在组内各仓库创建的 Worktree？默认拒绝清理存在未提交改动的 Worktree。",
                  "Remove provisioned task worktrees across this group? Dirty worktrees are protected unless forced.",
                )}
          </p>
          <div className="flex flex-wrap items-center gap-3">
            <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
              <input
                type="checkbox"
                checked={forceCleanup}
                disabled={busyAction !== null}
                onChange={(e) => setForceCleanup(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-input accent-primary"
              />
              {tx("强制删除含未提交改动的 Worktree", "Force remove dirty worktrees")}
            </label>
            <Button
              type="button"
              size="sm"
              variant="destructive"
              disabled={busyAction !== null}
              onClick={() => void handleCleanup()}
              className="h-7 gap-1 px-2.5 text-xs"
            >
              {busyAction === "cleanup" && <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />}
              {forceCleanup
                ? tx("确认强制清理（将永久丢弃未提交改动）", "Confirm Force Clean Up (Discard Changes)")
                : tx("确认清理", "Confirm Clean Up")}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busyAction !== null}
              onClick={() => {
                setConfirmMode("none");
                setForceCleanup(false);
              }}
              className="h-7 px-2 text-xs"
            >
              {tx("取消", "Cancel")}
            </Button>
          </div>
        </div>
      )}

      {status && status.repos.length > 0 && (
        <div
          role="group"
          aria-label={tx("切换检视仓库", "Switch inspected repository")}
          className="flex flex-wrap items-center gap-1.5"
        >
          {status.repos.map((repo) => {
            const active = selectedAlias === repo.alias;
            const branchLabel = repo.branch ?? tx("游离 HEAD", "detached");
            return (
              <button
                key={repo.alias}
                type="button"
                aria-pressed={active}
                data-repo-pill={repo.alias}
                onClick={() => onSelectRepo(repo.is_primary ? null : repo)}
                className={cn(
                  "inline-flex max-w-full min-w-0 items-center gap-1.5 rounded-md border px-2 py-1 text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  active
                    ? "border-primary bg-primary/15 text-primary"
                    : "border-border bg-background text-foreground hover:bg-muted",
                )}
              >
                <span className="shrink-0 font-mono font-medium">
                  {repo.is_primary ? tx("主仓", "primary") : repo.alias}
                </span>
                <span className="inline-flex min-w-0 items-center gap-0.5 font-mono text-[11px] text-muted-foreground">
                  <GitBranch className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span className="max-w-[14rem] truncate" title={branchLabel}>
                    {branchLabel}
                  </span>
                </span>
                {!repo.ok ? (
                  <span className="shrink-0 rounded bg-destructive/15 px-1 py-0.5 text-[10px] font-medium text-destructive">
                    {tx("异常", "err")}
                  </span>
                ) : repo.dirty_count > 0 ? (
                  <span className="shrink-0 rounded bg-warning/15 px-1.5 py-0.5 font-mono text-[10px] font-medium text-warning">
                    {repo.dirty_count}
                  </span>
                ) : (
                  <span className="shrink-0 rounded bg-success/15 px-1 py-0.5 text-[10px] font-medium text-success">
                    {tx("干净", "clean")}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function CompanionRepoInspector({
  repo,
  onBackToPrimary,
}: {
  repo: WorkspaceGroupRepoStatus;
  onBackToPrimary: () => void;
}) {
  const { tx } = useWorkLocale();
  return (
    <div data-companion-inspector={repo.alias} className="space-y-3 rounded-lg border border-border bg-card p-4 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <FolderGit2 className="h-4 w-4 text-primary" aria-hidden="true" />
          <h2 className="font-mono text-sm font-semibold text-foreground">{repo.alias}</h2>
          <Badge variant="outline" className="text-[11px]">{repo.role}</Badge>
          {repo.worktree_active && (
            <span className="rounded-full border border-success/30 bg-success/15 px-2 py-0.5 text-[11px] font-medium text-success">
              {tx("任务 Worktree 已激活", "Task worktree active")}
            </span>
          )}
        </div>
        <Button type="button" size="sm" variant="ghost" onClick={onBackToPrimary} className="h-7 gap-1 px-2 text-xs">
          <ArrowLeft className="h-3 w-3" aria-hidden="true" />
          {tx("返回主仓", "Back to Primary")}
        </Button>
      </div>

      {!repo.ok ? (
        <div role="alert" className="flex items-center gap-2 rounded-md border border-destructive/30 bg-destructive/15 px-3 py-2 text-destructive">
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{repo.error ?? tx("仓库状态不可用", "Repository status unavailable")}</span>
        </div>
      ) : (
        <>
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 rounded-md border border-border bg-muted/30 p-3">
            <dt className="text-muted-foreground">{tx("当前分支", "Branch")}</dt>
            <dd className="min-w-0 break-all font-mono text-foreground">
              {repo.branch ?? tx("游离 HEAD", "detached HEAD")}
              <span className="ml-2 text-muted-foreground">
                ({tx("基准", "Base")} {repo.default_branch} · ↑{repo.ahead} ↓{repo.behind})
              </span>
            </dd>
            <dt className="text-muted-foreground">{tx("当前路径", "Active path")}</dt>
            <dd className="break-all font-mono text-foreground">{repo.active_path}</dd>
            <dt className="text-muted-foreground">{tx("改动统计", "Working tree")}</dt>
            <dd className="flex flex-wrap items-center gap-2">
              <span className="rounded bg-success/15 px-1.5 py-0.5 font-mono text-[11px] text-success">
                {tx(`暂存 ${repo.staged_count}`, `Staged ${repo.staged_count}`)}
              </span>
              <span className="rounded bg-warning/15 px-1.5 py-0.5 font-mono text-[11px] text-warning">
                {tx(`未暂存 ${repo.unstaged_count}`, `Unstaged ${repo.unstaged_count}`)}
              </span>
              <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                {tx(`未跟踪 ${repo.untracked_count}`, `Untracked ${repo.untracked_count}`)}
              </span>
            </dd>
            {repo.diff_summary && (
              <>
                <dt className="text-muted-foreground">{tx("Diff 摘要", "Diff summary")}</dt>
                <dd className="min-w-0 break-words font-mono text-foreground">{repo.diff_summary}</dd>
              </>
            )}
          </dl>

          {repo.files.length === 0 ? (
            <p className="rounded-md border border-dashed border-border px-3 py-2 text-muted-foreground">
              {tx("该伴随仓库工作区干净，暂无未提交改动。", "This companion repository is clean.")}
            </p>
          ) : (
            <div className="space-y-1.5">
              <h3 className="text-[11px] font-medium text-muted-foreground">
                {tx(`变更文件（${repo.files.length}）`, `Changed files (${repo.files.length})`)}
              </h3>
              <ul className="max-h-56 space-y-1 overflow-y-auto rounded-md border border-border bg-background p-2">
                {repo.files.map((file) => {
                  const badge = COMPANION_FILE_BADGE[file.status] ?? { label: "M", cls: "text-muted-foreground" };
                  return (
                    <li key={file.path} className="flex items-center gap-2 rounded px-1.5 py-1 hover:bg-muted/40">
                      <span className={cn("w-3 shrink-0 font-mono font-semibold", badge.cls)}>{badge.label}</span>
                      <span className="min-w-0 flex-1 truncate font-mono text-foreground" title={file.path}>
                        {file.path}
                      </span>
                      {file.staged && (
                        <span className="shrink-0 rounded bg-success/15 px-1.5 py-0.5 text-[10px] text-success">
                          {tx("已暂存", "Staged")}
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}
