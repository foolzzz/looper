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
  Wrench,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { CompanionRepoInspector, WorkMultiRepoBar } from "@/components/work-multirepo-bar";
import type { WorkspaceGroupRepoStatus } from "@/lib/api-multirepo";
import {
  commitAndPushTaskGit,
  createTaskPr,
  fetchTaskGitStatus,
  fetchTaskPrStatus,
  sendChat,
  type ChatDelivery,
  type TaskGitFile,
  type TaskGitStatusResponse,
  type TaskPrCheck,
  type TaskPrInfo,
  type TaskPrReviewComment,
  type TaskPrStatusResponse,
} from "@/lib/api";
import { isExplicitEnglish, useWorkLocale, type Locale } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import { isMidTurnInputOff } from "@/lib/steer";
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
const MAX_CHECK_LOG_CHARS = 1200;
const MAX_BATCH_PROMPT_CHARS = 24_000;

function resolvePromptLocale(locale?: Locale): Locale {
  return locale ?? (isExplicitEnglish() ? "en" : "zh");
}

function truncateLogTail(snippet: string, maxChars = MAX_CHECK_LOG_CHARS): string {
  const trimmed = snippet.trim();
  if (trimmed.length <= maxChars) return trimmed;
  return `... (truncated)\n${trimmed.slice(-maxChars).trimStart()}`;
}

export function isBlockedClientPath(path: string): boolean {
  const parts = path.split("/");
  if (parts.includes(".git")) return true;
  const name = (parts[parts.length - 1] ?? "").toLowerCase();
  if (name === ".env" || name.startsWith(".env.")) return true;
  if (BLOCKED_EXACT_NAMES.has(name)) return true;
  return BLOCKED_SUFFIXES.some((suffix) => name.endsWith(suffix));
}

export function formatDraftCommitPrPrompt(
  branch: string | null,
  files: TaskGitFile[],
  locale?: Locale,
): string {
  const lang = resolvePromptLocale(locale);
  if (lang === "en") {
    const branchLine = branch ? `Current branch: \`${branch}\`` : "Current HEAD is detached";
    const fileLines = files.length > 0
      ? files.slice(0, 30).map((f) => `- [${f.status}] \`${f.path}\``).join("\n")
      : "- (No uncommitted file changes; draft based on branch commit history relative to base branch)";
    return [
      "Please inspect the changes on this task branch and draft a clear commit message plus PR title and description (Goal, Changes, Validation). Do not force-push or merge into the base branch:",
      "",
      branchLine,
      "Changed files:",
      fileLines,
    ].join("\n");
  }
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

export function formatFailingCheckPrompt(
  check: TaskPrCheck,
  pr: TaskPrInfo | null,
  locale?: Locale,
): string {
  const lang = resolvePromptLocale(locale);
  if (lang === "en") {
    const lines = [
      "Please diagnose and fix the following failing PR CI check, then run local tests to verify:",
      "",
    ];
    if (pr) {
      lines.push(`- PR: #${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""}`);
    }
    lines.push(`- Failing check: \`${check.name}\` (${check.state})`);
    if (check.description) lines.push(`- Summary: ${check.description}`);
    if (check.link) lines.push(`- Details: ${check.link}`);
    if (check.log_snippet) {
      lines.push("", "Failure log tail:", "```text", truncateLogTail(check.log_snippet), "```");
    }
    return lines.join("\n");
  }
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
    lines.push("", "失败日志尾部片段：", "```text", truncateLogTail(check.log_snippet), "```");
  }
  return lines.join("\n");
}

export function formatReviewCommentPrompt(
  comment: TaskPrReviewComment,
  pr: TaskPrInfo | null,
  locale?: Locale,
): string {
  const lang = resolvePromptLocale(locale);
  if (lang === "en") {
    const loc = comment.path
      ? `\`${comment.path}\`${comment.line !== null ? ` (L${comment.line})` : ""}`
      : "PR-level review";
    const lines = [
      "Please evaluate the following PR review comment; if it is a valid issue, implement the fix and verify with tests:",
      "",
    ];
    if (pr) {
      lines.push(`- PR: #${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""}`);
    }
    lines.push(`- Reviewer: @${comment.author}`);
    lines.push(`- Location: ${loc}`);
    if (comment.url) lines.push(`- Comment URL: ${comment.url}`);
    lines.push("", "Comment:", `> ${comment.body.replace(/\n/g, "\n> ")}`);
    return lines.join("\n");
  }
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

/**
 * Consolidates all failing CI checks and unresolved PR review comments into a single,
 * deduplicated remediation brief suitable for 1-click autofix dispatch.
 */
export function formatBatchPrAutofixPrompt(
  failingChecks: TaskPrCheck[],
  reviewComments: TaskPrReviewComment[],
  pr: TaskPrInfo | null,
  locale?: Locale,
): string {
  const lang = resolvePromptLocale(locale);

  const uniqueChecks: TaskPrCheck[] = [];
  const seenChecks = new Set<string>();
  for (const check of failingChecks) {
    if (check.bucket === "pass") continue;
    const key = `${check.name.trim().toLowerCase()}|${(check.link ?? "").trim()}`;
    if (seenChecks.has(key)) continue;
    seenChecks.add(key);
    uniqueChecks.push(check);
  }

  const uniqueComments: TaskPrReviewComment[] = [];
  const seenCommentIds = new Set<string>();
  const seenCommentFingerprints = new Set<string>();
  for (const comment of reviewComments) {
    if (comment.resolved) continue;
    const idKey = comment.id.trim();
    const fp = `${comment.author.trim().toLowerCase()}|${comment.path ?? ""}|${comment.line ?? ""}|${comment.body.trim()}`;
    if ((idKey && seenCommentIds.has(idKey)) || seenCommentFingerprints.has(fp)) continue;
    if (idKey) seenCommentIds.add(idKey);
    seenCommentFingerprints.add(fp);
    uniqueComments.push(comment);
  }

  const isEn = lang === "en";
  const lines: string[] = [
    isEn
      ? "Please resolve all failing PR CI checks and unresolved review comments listed below in one pass, run local verification tests, and push updates cleanly (do not force-push or merge):"
      : "请一次性定位并修复以下全部失败的 PR CI 检查与未解决的评审意见，修复完成后运行本地测试验证并推送更新（不要执行 force push 或合入主分支）：",
    "",
  ];

  if (pr) {
    lines.push(
      isEn
        ? `- PR: #${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""} [${pr.head_ref} -> ${pr.base_ref}]`
        : `- 关联 PR：#${pr.number} ${pr.title}${pr.url ? ` (${pr.url})` : ""} [${pr.head_ref} → ${pr.base_ref}]`,
    );
  }

  if (uniqueChecks.length > 0) {
    lines.push(
      "",
      isEn ? `### Failing CI Checks (${uniqueChecks.length})` : `### 失败的 CI 检查（${uniqueChecks.length}）`,
    );
    uniqueChecks.forEach((check, index) => {
      lines.push(`${index + 1}. \`${check.name}\` (${check.state})`);
      if (check.description) {
        lines.push(isEn ? `   - Summary: ${check.description}` : `   - 摘要：${check.description}`);
      }
      if (check.link) {
        lines.push(isEn ? `   - Link: ${check.link}` : `   - 链接：${check.link}`);
      }
      if (check.log_snippet && check.log_snippet.trim()) {
        lines.push("   ```text", truncateLogTail(check.log_snippet), "   ```");
      }
    });
  }

  if (uniqueComments.length > 0) {
    lines.push(
      "",
      isEn ? `### Unresolved Review Comments (${uniqueComments.length})` : `### 未解决的评审意见（${uniqueComments.length}）`,
    );
    uniqueComments.forEach((comment, index) => {
      const location = comment.path
        ? `\`${comment.path}${comment.line !== null ? `:${comment.line}` : ""}\``
        : (isEn ? "PR-level review" : "PR 整体评审");
      const meta = [
        `@${comment.author}`,
        location,
        comment.state ? `[${comment.state}]` : "",
        comment.url ? `(${comment.url})` : "",
      ].filter(Boolean).join(" · ");
      lines.push(`${index + 1}. ${meta}`);
      lines.push(`   > ${comment.body.trim().replace(/\n/g, "\n   > ")}`);
    });
  }

  const joined = lines.join("\n");
  if (joined.length <= MAX_BATCH_PROMPT_CHARS) return joined;
  return `${joined.slice(0, MAX_BATCH_PROMPT_CHARS - 32)}\n\n... (brief truncated)`;
}

const FILE_STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  added: { label: "A", cls: "text-emerald-500" },
  untracked: { label: "U", cls: "text-emerald-500" },
  modified: { label: "M", cls: "text-amber-500" },
  deleted: { label: "D", cls: "text-rose-500" },
  renamed: { label: "R", cls: "text-sky-500" },
  conflicted: { label: "!", cls: "text-destructive" },
};

function CheckStatusDot({
  bucket,
  tx,
}: {
  bucket: TaskPrCheck["bucket"];
  tx: (zh: string, en: string) => string;
}) {
  if (bucket === "pass") {
    return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" aria-label={tx("通过", "Passed")} />;
  }
  if (bucket === "fail") {
    return <AlertCircle className="h-3.5 w-3.5 shrink-0 text-rose-500" aria-label={tx("失败", "Failed")} />;
  }
  if (bucket === "pending") {
    return <Clock className="h-3.5 w-3.5 shrink-0 text-amber-500" aria-label={tx("进行中", "Pending")} />;
  }
  return <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-full bg-muted-foreground/50" aria-label={tx("其他状态", "Other")} />;
}

export function WorkGitPrPanel({
  taskId,
  projectId,
  dispatchMode = "planner",
  replying = false,
  canSteer = false,
  onSendToAgent,
  onSentToAgent,
}: {
  taskId: string;
  projectId?: string;
  dispatchMode?: "task" | "planner";
  replying?: boolean;
  canSteer?: boolean;
  onSendToAgent?: (prompt: string, options?: { delivery?: ChatDelivery }) => Promise<void> | void;
  onSentToAgent?: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [selectedCompanion, setSelectedCompanion] = useState<WorkspaceGroupRepoStatus | null>(null);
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
  const [dispatchSuccess, setDispatchSuccess] = useState("");

  useEffect(() => {
    setSelectedCompanion(null);
  }, [taskId]);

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
        setGitError(
          isMissingOperation(err)
            ? tx(
                "当前服务器版本暂不支持 Git 状态接口（tasks.git_status）。",
                "This server version does not support Git status (tasks.git_status).",
              )
            : errorText(err),
        );
      });

    const prReq = fetchTaskPrStatus(taskId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setPrStatus(res);
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setPrError(
          isMissingOperation(err)
            ? tx(
                "当前服务器版本暂不支持 PR 状态接口（tasks.pr_status）。",
                "This server version does not support PR status (tasks.pr_status).",
              )
            : errorText(err),
        );
      });

    Promise.allSettled([gitReq, prReq]).finally(() => {
      if (live && !ctrl.signal.aborted) setLoading(false);
    });

    return () => {
      live = false;
      ctrl.abort();
    };
  }, [taskId, revision, tx]);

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

  const dispatchPrompt = useCallback(async (
    key: string,
    prompt: string,
    options?: { allowSteer?: boolean; successText?: string },
  ) => {
    if (dispatchingKey) return;
    setDispatchingKey(key);
    setDispatchError("");
    setDispatchSuccess("");
    const useSteer = Boolean(options?.allowSteer && replying && canSteer);
    try {
      if (onSendToAgent) {
        if (useSteer) {
          await onSendToAgent(prompt, { delivery: "steer" });
        } else {
          await onSendToAgent(prompt);
        }
      } else {
        const target = dispatchMode === "task"
          ? { kind: "task" as const, task_id: taskId }
          : { kind: "planner" as const, task_id: taskId };
        const sessionId = dispatchMode === "task" ? `task-chat:${taskId}` : `planner-${taskId}`;
        if (useSteer) {
          try {
            await sendChat(prompt, sessionId, randomId(), target, { delivery: "steer" });
          } catch (steerErr) {
            if (isMidTurnInputOff(steerErr)) {
              await sendChat(prompt, sessionId, randomId(), target);
            } else {
              throw steerErr;
            }
          }
        } else {
          await sendChat(prompt, sessionId, randomId(), target);
        }
      }
      if (options?.successText) {
        setDispatchSuccess(options.successText);
      }
      onSentToAgent?.();
    } catch (err) {
      setDispatchError(errorText(err));
    } finally {
      setDispatchingKey(null);
    }
  }, [canSteer, dispatchMode, dispatchingKey, onSendToAgent, onSentToAgent, replying, taskId]);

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
        setCommitFeedback({ kind: "error", text: res.error || tx("提交失败", "Commit failed") });
      } else {
        const shortSha = res.commit_sha ? res.commit_sha.slice(0, 7) : "";
        setCommitFeedback({
          kind: "ok",
          text: res.pushed
            ? tx(`已提交 ${shortSha} 并推送到 origin/${res.branch ?? ""}`, `Committed ${shortSha} and pushed to origin/${res.branch ?? ""}`)
            : tx(`已创建提交 ${shortSha}`, `Created commit ${shortSha}`),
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
        setPrCreateFeedback({ kind: "error", text: res.error || tx("创建 PR 失败", "Failed to create PR") });
      } else {
        setPrCreateFeedback({
          kind: "ok",
          text: res.number ? tx(`已创建 PR #${res.number}`, `Created PR #${res.number}`) : tx("已创建 PR", "Created PR"),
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
  const failingChecks = checks.filter((c) => c.bucket === "fail");
  const unresolvedComments = prStatus?.kind === "ok"
    ? prStatus.review_comments.filter((c) => !c.resolved)
    : [];
  const failingCount = failingChecks.length;
  const autofixCount = failingChecks.length + unresolvedComments.length;

  const handleBatchAutofix = () => {
    if (autofixCount === 0) return;
    const prompt = formatBatchPrAutofixPrompt(
      failingChecks,
      unresolvedComments,
      prStatus?.kind === "ok" ? prStatus.pr : null,
      locale,
    );
    const useSteer = replying && canSteer;
    void dispatchPrompt("batch-autofix", prompt, {
      allowSteer: true,
      successText: useSteer
        ? tx(`已中途并入 ${autofixCount} 项自愈修复任务`, `Steered ${autofixCount} autofix item(s) into the running turn`)
        : tx(`已向智能体派发 ${autofixCount} 项自愈修复任务`, `Dispatched ${autofixCount} autofix item(s) to the agent`),
    });
  };

  return (
    <section aria-label={tx("Git 与 PR 闭环面板", "Git & PR workflow panel")} className="flex h-full min-h-0 flex-1 flex-col overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-4 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium text-foreground">{tx("Git & PR 交付闭环", "Git & PR Loop")}</span>
          {gitStatus?.kind === "ok" && (
            <>
              <span className="inline-flex items-center gap-1 rounded-md border border-border/80 bg-background px-2 py-0.5 font-mono text-[11px] text-foreground">
                <GitBranch className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                {branch ?? "detached HEAD"}
              </span>
              {gitStatus.base_branch && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  {tx("基准", "Base")} {gitStatus.base_branch} · ↑{gitStatus.ahead} ↓{gitStatus.behind}
                </span>
              )}
            </>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          {autofixCount > 0 && (
            <Button
              type="button"
              size="sm"
              data-pr-autofix-all=""
              disabled={dispatchingKey !== null}
              onClick={handleBatchAutofix}
              className="h-7 gap-1.5 px-2.5 text-xs"
            >
              <Wrench className="h-3 w-3" aria-hidden="true" />
              {dispatchingKey === "batch-autofix"
                ? tx("派发修复中…", "Dispatching fixes…")
                : tx(`一键自愈修复 (${autofixCount})`, `Auto-Fix All (${autofixCount})`)}
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={loading}
            onClick={() => setRevision((n) => n + 1)}
            className="h-7 px-2 text-xs"
          >
            <RefreshCw className={cn("mr-1 h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            {tx("刷新", "Refresh")}
          </Button>
        </div>
      </div>

      <WorkMultiRepoBar
        key={taskId}
        taskId={taskId}
        projectId={projectId}
        selectedAlias={selectedCompanion?.alias ?? "primary"}
        onSelectRepo={setSelectedCompanion}
        onMutated={() => setRevision((n) => n + 1)}
        refreshToken={revision}
      />

      {dispatchError && (
        <div role="alert" className="border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive">
          {tx("发送给智能体失败：", "Failed to send to agent: ")}{dispatchError}
        </div>
      )}
      {dispatchSuccess && !dispatchError && (
        <div role="status" className="border-b border-emerald-500/30 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-700 dark:text-emerald-300">
          {dispatchSuccess}
        </div>
      )}

      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4">
        {selectedCompanion ? (
          <CompanionRepoInspector
            repo={selectedCompanion}
            onBackToPrimary={() => setSelectedCompanion(null)}
          />
        ) : (
          <>
        {/* Section 1: Git workspace & commit */}
        <div className="space-y-3 rounded-lg border border-border bg-card/60 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <GitCommitHorizontal className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              <h2 className="text-sm font-semibold text-foreground">{tx("Git 工作区与提交", "Git Workspace & Commit")}</h2>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={dispatchingKey !== null}
              onClick={() => void dispatchPrompt("draft-commit-pr", formatDraftCommitPrPrompt(branch, files, locale))}
              className="h-7 gap-1.5 text-xs"
            >
              <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
              {dispatchingKey === "draft-commit-pr"
                ? tx("发送中…", "Sending…")
                : tx("让智能体拟定提交与 PR", "Draft commit & PR with agent")}
            </Button>
          </div>

          {loading && !gitStatus ? (
            <p role="status" className="text-xs text-muted-foreground">{tx("正在读取 Git 工作区状态…", "Loading Git workspace status…")}</p>
          ) : gitError ? (
            <p role="alert" className="text-xs text-destructive">{gitError}</p>
          ) : gitStatus?.kind === "unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              {tx(
                `当前任务目录暂无法使用 Git 操作（${gitStatus.reason ?? "unavailable"}）。`,
                `Git operations are unavailable for this workspace (${gitStatus.reason ?? "unavailable"}).`,
              )}
            </p>
          ) : (
            <>
              {isDetached && (
                <p role="alert" className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  {tx(
                    "当前处于 detached HEAD，已禁用提交与推送，请先切换到特性分支。",
                    "HEAD is detached. Commits and pushes are disabled; switch to a feature branch first.",
                  )}
                </p>
              )}
              {isProtected && (
                <p role="status" className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
                  {tx("当前位于受保护分支 ", "On protected branch ")}
                  <code className="font-mono">{branch}</code>
                  {tx("，禁止直接推送或创建 PR。", ". Direct push and PR creation are disabled.")}
                </p>
              )}

              <div className="space-y-2">
                <div className="flex items-center justify-between text-xs text-muted-foreground">
                  <span>
                    {tx(
                      `变更文件（已选 ${selectedPaths.length} / ${files.length}）`,
                      `Changed files (${selectedPaths.length} / ${files.length} selected)`,
                    )}
                  </span>
                  {files.length > 0 && (
                    <div className="flex items-center gap-2">
                      <button type="button" onClick={selectAllSafe} className="hover:text-foreground">
                        {tx("全选安全文件", "Select safe files")}
                      </button>
                      <button type="button" onClick={clearSelection} className="hover:text-foreground">
                        {tx("清空选择", "Clear")}
                      </button>
                    </div>
                  )}
                </div>

                {files.length === 0 ? (
                  <p className="rounded-md border border-dashed border-border/80 px-3 py-2 text-xs text-muted-foreground">
                    {tx("工作区干净，暂无未提交改动。", "Working tree is clean with no uncommitted changes.")}
                  </p>
                ) : (
                  <ul aria-label={tx("可提交的变更文件", "Committable changed files")} className="max-h-48 space-y-1 overflow-y-auto rounded-md border border-border/80 bg-background/60 p-2">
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
                            aria-label={tx(`选择文件 ${file.path}`, `Select file ${file.path}`)}
                            className="h-3.5 w-3.5 rounded border-input accent-primary"
                          />
                          <span className={cn("w-3 shrink-0 font-mono font-semibold", badge.cls)}>{badge.label}</span>
                          <span className="min-w-0 flex-1 truncate font-mono" title={file.path}>{file.path}</span>
                          {file.staged && (
                            <span className="shrink-0 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-600 dark:text-emerald-400">
                              {tx("已暂存", "Staged")}
                            </span>
                          )}
                          {blocked && (
                            <span className="shrink-0 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-500">
                              {tx("敏感/锁文件", "Secret / lockfile")}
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
                  placeholder={tx("输入提交说明（例如 feat: 支持 Workbench Git & PR 闭环）", "Enter commit message (e.g. feat: add Git & PR loop)")}
                  aria-label={tx("提交说明", "Commit message")}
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
                    {commitBusy ? tx("处理中…", "Working…") : tx("提交", "Commit")}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={commitBusy || isDetached || isProtected || selectedPaths.length === 0 || !commitMessage.trim()}
                    onClick={() => void handleCommit(true)}
                    className="h-8 gap-1.5 text-xs"
                  >
                    <Upload className="h-3.5 w-3.5" aria-hidden="true" />
                    {commitBusy ? tx("处理中…", "Working…") : tx("提交并推送", "Commit & Push")}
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
                  <h3 className="text-[11px] font-medium text-muted-foreground">{tx("最近提交", "Recent Commits")}</h3>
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
              <h2 className="text-sm font-semibold text-foreground">{tx("关联 PR、CI 检查与评审意见", "Pull Request, CI Checks & Reviews")}</h2>
              {failingCount > 0 && (
                <span className="rounded-full bg-rose-500/15 px-2 py-0.5 text-[11px] font-medium text-rose-500">
                  {tx(`${failingCount} 项检查失败`, `${failingCount} failing`)}
                </span>
              )}
            </div>
          </div>

          {loading && !prStatus ? (
            <p role="status" className="text-xs text-muted-foreground">{tx("正在查询关联 PR 与 CI 状态…", "Loading PR & CI status…")}</p>
          ) : prError ? (
            <p role="alert" className="text-xs text-destructive">{prError}</p>
          ) : prStatus?.kind === "gh_unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              {tx(
                `当前环境无法调用 GitHub CLI（${prStatus.reason === "gh_auth_required" ? "请先执行 gh auth login 登录" : "未检测到 gh 命令"}）。`,
                `GitHub CLI is unavailable (${prStatus.reason === "gh_auth_required" ? "run gh auth login first" : "gh command not found"}).`,
              )}
            </p>
          ) : prStatus?.kind === "unavailable" ? (
            <p role="status" className="text-xs text-muted-foreground">
              {tx(
                `暂无法读取 PR 状态（${prStatus.reason ?? "unavailable"}）。`,
                `Unable to load PR status (${prStatus.reason ?? "unavailable"}).`,
              )}
            </p>
          ) : prStatus?.kind === "no_pr" ? (
            <form onSubmit={(e) => void handleCreatePr(e)} className="space-y-2.5">
              <p className="text-xs text-muted-foreground">
                {tx("当前分支尚未关联 Pull Request，可直接创建：", "No pull request exists for this branch yet. Create one below:")}
              </p>
              <input
                type="text"
                value={prTitle}
                onChange={(e) => setPrTitle(e.target.value)}
                disabled={prCreateBusy || isDetached || isProtected}
                placeholder={tx("PR 标题", "PR title")}
                aria-label={tx("PR 标题", "PR title")}
                className="w-full rounded-md border border-input bg-background px-3 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
              />
              <textarea
                rows={4}
                value={prBody}
                onChange={(e) => setPrBody(e.target.value)}
                disabled={prCreateBusy || isDetached || isProtected}
                placeholder={tx("PR 描述（建议包含 Goal / Changes / Validation）", "PR description (Goal / Changes / Validation)")}
                aria-label={tx("PR 描述", "PR description")}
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
                  {tx("草稿 PR（Draft）", "Draft PR")}
                </label>
                <label className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={prPushFirst}
                    onChange={(e) => setPrPushFirst(e.target.checked)}
                    disabled={prCreateBusy}
                    className="h-3.5 w-3.5 rounded border-input accent-primary"
                  />
                  {tx("创建前先推送当前分支", "Push branch before creating PR")}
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
                  {prCreateBusy ? tx("创建中…", "Creating…") : tx("创建 PR", "Create PR")}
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
                      {tx("打开 PR", "Open PR")}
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
                    {tx("打开 PR", "Open PR")}
                    <ExternalLink className="h-3 w-3" aria-hidden="true" />
                  </a>
                )}
              </div>

              {/* CI checks */}
              <div className="space-y-2">
                <h3 className="text-xs font-semibold text-foreground">{tx(`CI 检查（${checks.length}）`, `CI Checks (${checks.length})`)}</h3>
                {checks.length === 0 ? (
                  <p className="text-xs text-muted-foreground">{tx("暂无 CI 检查记录。", "No CI checks reported yet.")}</p>
                ) : (
                  <ul aria-label={tx("CI 检查列表", "CI checks list")} className="space-y-2">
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
                              <CheckStatusDot bucket={check.bucket} tx={tx} />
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
                                  {tx("详情", "Details")}
                                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                                </a>
                              )}
                              {isFail && (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  disabled={dispatchingKey !== null}
                                  onClick={() => void dispatchPrompt(key, formatFailingCheckPrompt(check, prStatus.pr, locale))}
                                  className="h-7 gap-1 px-2 text-xs"
                                >
                                  <Send className="h-3 w-3" aria-hidden="true" />
                                  {dispatchingKey === key ? tx("发送中…", "Sending…") : tx("交给智能体修复", "Fix with agent")}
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
                  <h3 className="text-xs font-semibold text-foreground">
                    {tx(`未解决的评审意见（${unresolvedComments.length}）`, `Unresolved Review Comments (${unresolvedComments.length})`)}
                  </h3>
                </div>
                {unresolvedComments.length === 0 ? (
                  <p className="text-xs text-muted-foreground">{tx("暂无未解决的 PR 评审意见。", "No unresolved review comments.")}</p>
                ) : (
                  <ul aria-label={tx("PR 评审意见列表", "PR review comments list")} className="space-y-2">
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
                                  {tx("原评论", "View comment")}
                                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                                </a>
                              )}
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={dispatchingKey !== null}
                                onClick={() => void dispatchPrompt(key, formatReviewCommentPrompt(comment, prStatus.pr, locale))}
                                className="h-7 gap-1 px-2 text-xs"
                              >
                                <Send className="h-3 w-3" aria-hidden="true" />
                                {dispatchingKey === key ? tx("发送中…", "Sending…") : tx("交给智能体修复", "Fix with agent")}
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
          </>
        )}
      </div>
    </section>
  );
}
