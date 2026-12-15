import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  ExternalLink,
  GitBranch,
  GitCommitHorizontal,
  GitPullRequest,
  MessageSquareWarning,
  RefreshCw,
  Send,
  Sparkles,
  Upload,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  commitAndPushTaskGit,
  createTaskPr,
  fetchTaskGitStatus,
  fetchTaskPrStatus,
  sendChat,
  type TaskGitFile,
  type TaskGitStatusResponse,
  type TaskPrCheck,
  type TaskPrInfo,
  type TaskPrReviewComment,
  type TaskPrStatusResponse,
} from "@/lib/api";
import { randomId } from "@/lib/ids";
import { errorText } from "@/lib/use-action";
import { isMissingOperation } from "@/lib/work";
import { cn } from "@/lib/utils";

const PROTECTED_BRANCHES = new Set(["main", "master"]);
const BLOCKED_EXACT_NAMES = new Set([
  ".env",
  "uv.lock",
  "id_rsa",
  "id_ed25519",
  "credentials.json",
  ".npmrc",
  ".pypirc",
]);
const BLOCKED_SUFFIXES = [".pem", ".key", ".p12", ".pfx", ".jks"];

export function isBlockedClientPath(path: string): boolean {
  const parts = path.split("/");
  if (parts.includes(".git")) return true;
  const name = (parts[parts.length - 1] ?? "").toLowerCase();
  if (name === ".env" || name.startsWith(".env.")) return true;
  if (BLOCKED_EXACT_NAMES.has(name)) return true;
  return BLOCKED_SUFFIXES.some((suffix) => name.endsWith(suffix));
}

export function formatDraftCommitPrPrompt(branch: string | null, files: TaskGitFile[]): string {
  const branchLine = branch ? `当前分支：\`${branch}\`` : "当前处于 detached HEAD 状态";
  const fileLines = files.length > 0
    ? files.slice(0, 30).map((f) => `- [${f.status}] \`${f.path}\``).join("\n")
    : "- （暂无未提交文件改动，请基于当前分支相对主分支的提交历史拟定）";
  return [
    "请检查当前任务分支的改动，拟定一份清晰的提交说明（Commit Message）以及 PR 标题和描述（包含 Goal、Changes、Validation），不要直接执行 force push 或合入主分支：",
    "",
    branchLine,
    "变更文件：",
    fileLines,
  ].join("\n");
}

export function formatFailingCheckPrompt(check: TaskPrCheck, pr: TaskPrInfo | null): string {
  const lines = [
    "请定位并修复以下失败的 PR CI 检查，并在修复后运行本地测试验证：",
    "",
  ];
  if (pr) {
    lines.push(`- 关联 PR：#${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""}`);
  }
  lines.push(`- 失败检查：\`${check.name}\` (${check.state})`);
  if (check.description) {
    lines.push(`- 摘要：${check.description}`);
  }
  if (check.link) {
    lines.push(`- 详情链接：${check.link}`);
  }
  if (check.log_snippet) {
    lines.push("", "失败日志尾部片段：", "```text", check.log_snippet, "```");
  }
  return lines.join("\n");
}

export function formatReviewCommentPrompt(comment: TaskPrReviewComment, pr: TaskPrInfo | null): string {
  const loc = comment.path
    ? `\`${comment.path}\`${comment.line !== null ? ` (L${comment.line})` : ""}`
    : "PR 整体评审";
  const lines = [
    "请评估以下 PR 评审意见；若确属需要修改的问题，请完成代码修复并验证：",
    "",
  ];
  if (pr) {
    lines.push(`- 关联 PR：#${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""}`);
  }
  lines.push(`- 评审人：@${comment.author}`);
  lines.push(`- 位置：${loc}`);
  if (comment.url) {
    lines.push(`- 评论链接：${comment.url}`);
  }
  lines.push("", "评审意见内容：", `> ${comment.body.replace(/\n/g, "\n> ")}`);
  return lines.join("\n");
}

const FILE_STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  added: { label: "A", cls: "text-emerald-500" },
  untracked: { label: "U", cls: "text-emerald-500" },
  modified: { label: "M", cls: "text-amber-500" },
  deleted: { label: "D", cls: "text-rose-500" },
  renamed: { label: "R", cls: "text-sky-500" },
  conflicted: { label: "!", cls: "text-destructive" },
};

function CheckStatusDot({ bucket }: { bucket: TaskPrCheck["bucket"] }) {
  if (bucket === "pass") {
    return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" aria-label="通过" />;
  }
  if (bucket === "fail") {
    return <AlertCircle className="h-3.5 w-3.5 shrink-0 text-rose-500" aria-label="失败" />;
  }
  if (bucket === "pending") {
    return <Clock className="h-3.5 w-3.5 shrink-0 text-amber-500" aria-label="进行中" />;
  }
  return <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-full bg-muted-foreground/50" aria-label="其他状态" />;
}

export function WorkGitPrPanel({
  taskId,
  dispatchMode = "planner",
  onSendToAgent,
  onSentToAgent,
}: {
  taskId: string;
  dispatchMode?: "task" | "planner";
  onSendToAgent?: (prompt: string) => Promise<void> | void;
  onSentToAgent?: () => void;
}) {
  const [gitStatus, setGitStatus] = useState<TaskGitStatusResponse | null>(null);
  const [prStatus, setPrStatus] = useState<TaskPrStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [gitError, setGitError] = useState("");
  const [prError, setPrError] = useState("");
  const [revision, setRevision] = useState(0);

  const [selectedPaths, setSelectedPaths] = useState<string[]>([]);
  const [commitMessage, setCommitMessage] = useState("");
  const [commitBusy, setCommitBusy] = useState(false);
  const [commitFeedback, setCommitFeedback] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  const [prTitle, setPrTitle] = useState("");
  const [prBody, setPrBody] = useState("");
  const [prDraft, setPrDraft] = useState(false);
  const [prPushFirst, setPrPushFirst] = useState(true);
  const [prCreateBusy, setPrCreateBusy] = useState(false);
  const [prCreateFeedback, setPrCreateFeedback] = useState<{ kind: "ok" | "error"; text: string; url?: string | null } | null>(null);

  const [dispatchingKey, setDispatchingKey] = useState<string | null>(null);
  const [dispatchError, setDispatchError] = useState("");

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setGitError("");
    setPrError("");

    const gitReq = fetchTaskGitStatus(taskId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setGitStatus(res);
        if (res.kind === "ok") {
          setSelectedPaths(res.files.filter((f) => !isBlockedClientPath(f.path)).map((f) => f.path));
        } else {
          setSelectedPaths([]);
        }
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setGitError(isMissingOperation(err) ? "当前服务器版本暂不支持 Git 状态接口（tasks.git_status）。" : errorText(err));
      });

    const prReq = fetchTaskPrStatus(taskId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setPrStatus(res);
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setPrError(isMissingOperation(err) ? "当前服务器版本暂不支持 PR 状态接口（tasks.pr_status）。" : errorText(err));
      });

    Promise.allSettled([gitReq, prReq]).finally(() => {
      if (live && !ctrl.signal.aborted) setLoading(false);
    });

    return () => {
      live = false;
      ctrl.abort();
    };
  }, [taskId, revision]);

  const files = gitStatus?.kind === "ok" ? gitStatus.files : [];
  const commits = gitStatus?.kind === "ok" ? gitStatus.commits : [];
  const branch = gitStatus?.kind === "ok" ? gitStatus.branch : null;
  const isDetached = gitStatus?.kind === "ok" && !branch;
  const isProtected = Boolean(branch && PROTECTED_BRANCHES.has(branch));
  const selectedSet = useMemo(() => new Set(selectedPaths), [selectedPaths]);

  const toggleFile = useCallback((path: string) => {
    setSelectedPaths((prev) => (prev.includes(path) ? prev.filter((p) => p !== path) : [...prev, path]));
  }, []);

  const selectAllSafe = useCallback(() => {
    setSelectedPaths(files.filter((f) => !isBlockedClientPath(f.path)).map((f) => f.path));
  }, [files]);

  const clearSelection = useCallback(() => {
    setSelectedPaths([]);
  }, []);

  const dispatchPrompt = useCallback(async (key: string, prompt: string) => {
    if (dispatchingKey) return;
    setDispatchingKey(key);
    setDispatchError("");
    try {
      if (onSendToAgent) {
        await onSendToAgent(prompt);
      } else {
        const target = dispatchMode === "task"
          ? { kind: "task" as const, task_id: taskId }
          : { kind: "planner" as const, task_id: taskId };
        const sessionId = dispatchMode === "task" ? `task-chat:${taskId}` : `planner-${taskId}`;
        await sendChat(prompt, sessionId, randomId(), target);
      }
      onSentToAgent?.();
    } catch (err) {
      setDispatchError(errorText(err));
    } finally {
      setDispatchingKey(null);
    }
  }, [dispatchingKey, dispatchMode, onSendToAgent, onSentToAgent, taskId]);

  const handleCommit = async (push: boolean) => {
    if (commitBusy || selectedPaths.length === 0 || !commitMessage.trim()) return;
    setCommitBusy(true);
    setCommitFeedback(null);
    try {
      const res = await commitAndPushTaskGit({
        task_id: taskId,
        paths: selectedPaths,
        message: commitMessage.trim(),
        push,
      });
      if (!res.ok) {
        setCommitFeedback({ kind: "error", text: res.error || "提交失败" });
      } else {
        const shortSha = res.commit_sha ? res.commit_sha.slice(0, 7) : "";
        setCommitFeedback({
          kind: "ok",
          text: res.pushed
            ? `已提交 ${shortSha} 并推送到 origin/${res.branch ?? ""}`
            : `已创建提交 ${shortSha}`,
        });
        setCommitMessage("");
        setRevision((n) => n + 1);
      }
    } catch (err) {
      setCommitFeedback({ kind: "error", text: errorText(err) });
    } finally {
      setCommitBusy(false);
    }
  };

  const handleCreatePr = async (event: React.FormEvent) => {
    event.preventDefault();
    if (prCreateBusy || !prTitle.trim()) return;
    setPrCreateBusy(true);
    setPrCreateFeedback(null);
    try {
      const res = await createTaskPr({
        task_id: taskId,
        title: prTitle.trim(),
        body: prBody,
        draft: prDraft,
        push_first: prPushFirst,
      });
      if (!res.ok) {
        setPrCreateFeedback({ kind: "error", text: res.error || "创建 PR 失败" });
      } else {
        setPrCreateFeedback({
          kind: "ok",
          text: res.number ? `已创建 PR #${res.number}` : "已创建 PR",
          url: res.url,
        });
        setPrTitle("");
        setPrBody("");
        setRevision((n) => n + 1);
      }
    } catch (err) {
      setPrCreateFeedback({ kind: "error", text: errorText(err) });
    } finally {
      setPrCreateBusy(false);
    }
  };

  const checks = prStatus?.kind === "ok" ? prStatus.checks : [];
  const unresolvedComments = prStatus?.kind === "ok"
    ? prStatus.review_comments.filter((c) => !c.resolved)
    : [];
  const failingCount = checks.filter((c) => c.bucket === "fail").length;

  return (
    <section aria-label="Git 与 PR 闭环面板" className="flex h-full min-h-0 flex-1 flex-col overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-4 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium text-foreground">Git &amp; PR 交付闭环</span>
          {gitStatus?.kind === "ok" && (
            <>
              <span className="inline-flex items-center gap-1 rounded-md border border-border/80 bg-background px-2 py-0.5 font-mono text-[11px] text-foreground">
                <GitBranch className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                {branch ?? "detached HEAD"}
              </span>
              {gitStatus.base_branch && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  基准 {gitStatus.base_branch} · ↑{gitStatus.ahead} ↓{gitStatus.behind}
                </span>
              )}
            </>
          )}
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={loading}
          onClick={() => setRevision((n) => n + 1)}
          className="h-7 px-2 text-xs"
        >
          <RefreshCw className={cn("mr-1 h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
          刷新
        </Button>
      </div>

      {dispatchError && (
        <div role="alert" className="border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive">
          发送给智能体失败：{dispatchError}
        </div>
      )}

      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4">
        {/* Section 1: Git workspace & commit */}
        <div className="space-y-3 rounded-lg border border-border bg-card/60 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <GitCommitHorizontal className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <h2 className="text-sm font-semibold text-foreground">Git 工作区与提交</h2>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={dispatchingKey !== null}
              onClick={() => void dispatchPrompt("draft-commit-pr", formatDraftCommitPrPrompt(branch, files))}
              className="h-7 gap-1.5 text-xs"
            >
              <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
              {dispatchingKey === "draft-commit-pr" ? "发送中…" : "让智能体拟定提交与 PR"}
            </Button>
          </div>

          {loading && !gitStatus ? (
            <p role="status" className="text-xs text-muted-foreground">正在读取 Git 工作区状态…</p>
          ) : gitError ? (
            <p role="alert" className="text-xs text-destructive">{gitError}</p>
          ) : gitStatus?.kind === "unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              当前任务目录暂无法使用 Git 操作（{gitStatus.reason ?? "unavailable"}）。
            </p>
          ) : (
            <>
              {isDetached && (
                <p role="alert" className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  当前处于 detached HEAD，已禁用提交与推送，请先切换到特性分支。
                </p>
              )}
              {isProtected && (
                <p role="status" className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  当前位于受保护分支 <code className="font-mono">{branch}</code>，禁止直接推送或创建 PR。
                </p>
              )}

              <div className="space-y-2">
                <div className="flex items-center justify-between text-xs text-muted-foreground">
                  <span>变更文件（已选 {selectedPaths.length} / {files.length}）</span>
                  {files.length > 0 && (
                    <div className="flex items-center gap-2">
                      <button type="button" onClick={selectAllSafe} className="hover:text-foreground">全选安全文件</button>
                      <button type="button" onClick={clearSelection} className="hover:text-foreground">清空选择</button>
                    </div>
                  )}
                </div>

                {files.length === 0 ? (
                  <p className="rounded-md border border-dashed border-border/80 px-3 py-2 text-xs text-muted-foreground">
                    工作区干净，暂无未提交改动。
                  </p>
                ) : (
                  <ul aria-label="可提交的变更文件" className="max-h-48 space-y-1 overflow-y-auto rounded-md border border-border/80 bg-background/60 p-2">
                    {files.map((file) => {
                      const blocked = isBlockedClientPath(file.path);
                      const checked = selectedSet.has(file.path);
                      const badge = FILE_STATUS_BADGE[file.status] ?? { label: "M", cls: "text-muted-foreground" };
                      return (
                        <li key={file.path} className="flex items-center gap-2 rounded px-1.5 py-1 text-xs hover:bg-muted/40">
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={blocked || commitBusy}
                            onChange={() => toggleFile(file.path)}
                            aria-label={`选择文件 ${file.path}`}
                            className="h-3.5 w-3.5 rounded border-input accent-primary"
                          />
                          <span className={cn("w-3 shrink-0 font-mono font-semibold", badge.cls)}>{badge.label}</span>
                          <span className="min-w-0 flex-1 truncate font-mono" title={file.path}>{file.path}</span>
                          {file.staged && (
                            <span className="shrink-0 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-600 dark:text-emerald-400">
                              已暂存
                            </span>
                          )}
                          {blocked && (
                            <span className="shrink-0 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-500">
                              敏感/锁文件
                            </span>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>

              <div className="space-y-2">
                <input
                  type="text"
                  value={commitMessage}
                  onChange={(e) => setCommitMessage(e.target.value)}
                  disabled={commitBusy || isDetached}
                  placeholder="输入提交说明（例如 feat: 支持 Workbench Git & PR 闭环）"
                  aria-label="提交说明"
                  className="w-full rounded-md border border-input bg-background px-3 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                />
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={commitBusy || isDetached || selectedPaths.length === 0 || !commitMessage.trim()}
                    onClick={() => void handleCommit(false)}
                    className="h-8 gap-1.5 text-xs"
                  >
                    <GitCommitHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
                    {commitBusy ? "处理中…" : "提交"}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={commitBusy || isDetached || isProtected || selectedPaths.length === 0 || !commitMessage.trim()}
                    onClick={() => void handleCommit(true)}
                    className="h-8 gap-1.5 text-xs"
                  >
                    <Upload className="h-3.5 w-3.5" aria-hidden="true" />
                    {commitBusy ? "处理中…" : "提交并推送"}
                  </Button>
                </div>
                {commitFeedback && (
                  <p
                    role={commitFeedback.kind === "error" ? "alert" : "status"}
                    className={cn("text-xs", commitFeedback.kind === "error" ? "text-destructive" : "text-emerald-600 dark:text-emerald-400")}
                  >
                    {commitFeedback.text}
                  </p>
                )}
              </div>

              {commits.length > 0 && (
                <div className="space-y-1.5 border-t border-border/60 pt-2.5">
                  <h3 className="text-[11px] font-medium text-muted-foreground">最近提交</h3>
                  <ul className="space-y-1">
                    {commits.slice(0, 5).map((commit) => (
                      <li key={commit.sha} className="flex items-center gap-2 text-xs">
                        <code className="shrink-0 font-mono text-[11px] text-primary">{commit.sha.slice(0, 7)}</code>
                        <span className="min-w-0 flex-1 truncate text-foreground" title={commit.subject}>{commit.subject}</span>
                        <span className="shrink-0 text-[11px] text-muted-foreground">{commit.author}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          )}
        </div>

        {/* Section 2: PR, CI checks & review comments */}
        <div className="space-y-3 rounded-lg border border-border bg-card/60 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <GitPullRequest className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <h2 className="text-sm font-semibold text-foreground">关联 PR、CI 检查与评审意见</h2>
              {failingCount > 0 && (
                <span className="rounded-full bg-rose-500/15 px-2 py-0.5 text-[11px] font-medium text-rose-500">
                  {failingCount} 项检查失败
                </span>
              )}
            </div>
          </div>

          {loading && !prStatus ? (
            <p role="status" className="text-xs text-muted-foreground">正在查询关联 PR 与 CI 状态…</p>
          ) : prError ? (
            <p role="alert" className="text-xs text-destructive">{prError}</p>
          ) : prStatus?.kind === "gh_unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              当前环境无法调用 GitHub CLI（{prStatus.reason === "gh_auth_required" ? "请先执行 gh auth login 登录" : "未检测到 gh 命令"}）。
            </p>
          ) : prStatus?.kind === "unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              暂无法读取 PR 状态（{prStatus.reason ?? "unavailable"}）。
            </p>
          ) : prStatus?.kind === "no_pr" ? (
            <form onSubmit={(e) => void handleCreatePr(e)} className="space-y-2.5">
              <p className="text-xs text-muted-foreground">当前分支尚未关联 Pull Request，可直接创建：</p>
              <input
                type="text"
                value={prTitle}
                onChange={(e) => setPrTitle(e.target.value)}
                disabled={prCreateBusy || isDetached || isProtected}
                placeholder="PR 标题"
                aria-label="PR 标题"
                className="w-full rounded-md border border-input bg-background px-3 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
              />
              <textarea
                rows={4}
                value={prBody}
                onChange={(e) => setPrBody(e.target.value)}
                disabled={prCreateBusy || isDetached || isProtected}
                placeholder="PR 描述（建议包含 Goal / Changes / Validation）"
                aria-label="PR 描述"
                className="w-full resize-y rounded-md border border-input bg-background px-3 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
              />
              <div className="flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={prDraft}
                    onChange={(e) => setPrDraft(e.target.checked)}
                    disabled={prCreateBusy}
                    className="h-3.5 w-3.5 rounded border-input accent-primary"
                  />
                  草稿 PR（Draft）
                </label>
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={prPushFirst}
                    onChange={(e) => setPrPushFirst(e.target.checked)}
                    disabled={prCreateBusy}
                    className="h-3.5 w-3.5 rounded border-input accent-primary"
                  />
                  创建前先推送当前分支
                </label>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  type="submit"
                  size="sm"
                  disabled={prCreateBusy || isDetached || isProtected || !prTitle.trim()}
                  className="h-8 gap-1.5 text-xs"
                >
                  <GitPullRequest className="h-3.5 w-3.5" aria-hidden="true" />
                  {prCreateBusy ? "创建中…" : "创建 PR"}
                </Button>
              </div>
              {prCreateFeedback && (
                <p
                  role={prCreateFeedback.kind === "error" ? "alert" : "status"}
                  className={cn("text-xs", prCreateFeedback.kind === "error" ? "text-destructive" : "text-emerald-600 dark:text-emerald-400")}
                >
                  {prCreateFeedback.text}{" "}
                  {prCreateFeedback.url && (
                    <a href={prCreateFeedback.url} target="_blank" rel="noreferrer" className="underline">
                      打开 PR
                    </a>
                  )}
                </p>
              )}
            </form>
          ) : prStatus?.kind === "ok" && prStatus.pr ? (
            <div className="space-y-4">
              {/* PR summary */}
              <div className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-border/80 bg-background/70 p-3">
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs font-semibold text-primary">#{prStatus.pr.number}</span>
                    <span className="text-sm font-medium text-foreground">{prStatus.pr.title}</span>
                    <span className={cn(
                      "rounded-full px-2 py-0.5 text-[10px] font-medium",
                      prStatus.pr.state === "OPEN" ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                        : prStatus.pr.state === "MERGED" ? "bg-purple-500/15 text-purple-500"
                          : "bg-muted text-muted-foreground",
                    )}>
                      {prStatus.pr.state}
                    </span>
                    {prStatus.pr.merge_state_status && (
                      <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                        {prStatus.pr.merge_state_status}
                      </span>
                    )}
                  </div>
                  <div className="font-mono text-[11px] text-muted-foreground">
                    {prStatus.pr.head_ref} → {prStatus.pr.base_ref}
                  </div>
                </div>
                {prStatus.pr.url && (
                  <a
                    href={prStatus.pr.url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex shrink-0 items-center gap-1 text-xs text-primary hover:underline"
                  >
                    打开 PR
                    <ExternalLink className="h-3 w-3" aria-hidden="true" />
                  </a>
                )}
              </div>

              {/* CI checks */}
              <div className="space-y-2">
                <h3 className="text-xs font-semibold text-foreground">CI 检查（{checks.length}）</h3>
                {checks.length === 0 ? (
                  <p className="text-xs text-muted-foreground">暂无 CI 检查记录。</p>
                ) : (
                  <ul aria-label="CI 检查列表" className="space-y-2">
                    {checks.map((check) => {
                      const key = `check:${check.name}`;
                      const isFail = check.bucket === "fail";
                      return (
                        <li
                          key={`${check.name}:${check.link ?? ""}`}
                          className={cn(
                            "space-y-2 rounded-md border px-3 py-2 text-xs",
                            isFail ? "border-rose-500/40 bg-rose-500/5" : "border-border/80 bg-background/50",
                          )}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex min-w-0 items-center gap-2">
                              <CheckStatusDot bucket={check.bucket} />
                              <span className="font-mono font-medium text-foreground">{check.name}</span>
                              {check.description && (
                                <span className="truncate text-muted-foreground">{check.description}</span>
                              )}
                            </div>
                            <div className="flex shrink-0 items-center gap-2">
                              {check.link && (
                                <a
                                  href={check.link}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="inline-flex items-center gap-0.5 text-[11px] text-primary hover:underline"
                                >
                                  详情
                                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                                </a>
                              )}
                              {isFail && (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  disabled={dispatchingKey !== null}
                                  onClick={() => void dispatchPrompt(key, formatFailingCheckPrompt(check, prStatus.pr))}
                                  className="h-7 gap-1 px-2 text-xs"
                                >
                                  <Send className="h-3 w-3" aria-hidden="true" />
                                  {dispatchingKey === key ? "发送中…" : "交给智能体修复"}
                                </Button>
                              )}
                            </div>
                          </div>
                          {check.log_snippet && (
                            <pre className="max-h-40 overflow-auto rounded bg-muted/60 p-2 font-mono text-[11px] leading-relaxed text-foreground">
                              {check.log_snippet}
                            </pre>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>

              {/* Unresolved review comments */}
              <div className="space-y-2">
                <div className="flex items-center gap-1.5">
                  <MessageSquareWarning className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                  <h3 className="text-xs font-semibold text-foreground">未解决的评审意见（{unresolvedComments.length}）</h3>
                </div>
                {unresolvedComments.length === 0 ? (
                  <p className="text-xs text-muted-foreground">暂无未解决的 PR 评审意见。</p>
                ) : (
                  <ul aria-label="PR 评审意见列表" className="space-y-2">
                    {unresolvedComments.map((comment) => {
                      const key = `comment:${comment.id}`;
                      return (
                        <li key={comment.id} className="space-y-2 rounded-md border border-border/80 bg-background/60 p-3 text-xs">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-2 text-[11px]">
                              <span className="font-medium text-foreground">@{comment.author}</span>
                              {comment.path && (
                                <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-foreground">
                                  {comment.path}{comment.line !== null ? `:${comment.line}` : ""}
                                </code>
                              )}
                              {comment.state && (
                                <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-600 dark:text-amber-400">
                                  {comment.state}
                                </span>
                              )}
                            </div>
                            <div className="flex shrink-0 items-center gap-2">
                              {comment.url && (
                                <a
                                  href={comment.url}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="inline-flex items-center gap-0.5 text-[11px] text-primary hover:underline"
                                >
                                  原评论
                                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                                </a>
                              )}
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={dispatchingKey !== null}
                                onClick={() => void dispatchPrompt(key, formatReviewCommentPrompt(comment, prStatus.pr))}
                                className="h-7 gap-1 px-2 text-xs"
                              >
                                <Send className="h-3 w-3" aria-hidden="true" />
                                {dispatchingKey === key ? "发送中…" : "交给智能体修复"}
                              </Button>
                            </div>
                          </div>
                          <p className="whitespace-pre-wrap text-foreground/90">{comment.body}</p>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
