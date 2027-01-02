import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Columns2,
  FileCode2,
  GitBranch,
  Loader2,
  MessageSquarePlus,
  RefreshCw,
  Rows2,
  Search,
  Send,
  Sparkles,
  X,
  Zap,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { listPageAnnotations } from "@/lib/api-browser-annotations";
import {
  fetchRemoteWorktreeDiffFiles,
  fetchRemoteWorktreeFilePatch,
  isRemoteWorktreeUnavailableError,
} from "@/lib/api-remote-worktree";
import {
  createWorktreeDiffComment,
  fetchWorktreeDiffFilePatch,
  fetchWorktreeDiffFiles,
  injectWorktreeDiffComments,
  isWorktreeDiffDisabledError,
  listWorktreeDiffComments,
  updateWorktreeDiffComment,
  type WorktreeDiffComment,
  type WorktreeDiffCommentSide,
  type WorktreeDiffCommentStatus,
  type WorktreeDiffDeliveryMode,
  type WorktreeDiffFileEntry,
  type WorktreeDiffFilePatchResponse,
  type WorktreeDiffFilesResponse,
  type WorktreeDiffHunk,
} from "@/lib/api-worktree-diff";
import { useWorkLocale } from "@/lib/i18n";
import { realtimeHub, type RealtimeHub } from "@/lib/realtime-hub";
import { errorText } from "@/lib/use-action";
import { usePersistedDraft } from "@/lib/work-draft-store";
import { buildSplitRows, parseUnifiedPatch, type DiffLine } from "@/components/work-diff-viewer";
import { cn } from "@/lib/utils";

const STATUS_META: Record<string, { label: string; cls: string }> = {
  added: { label: "A", cls: "text-success" },
  untracked: { label: "?", cls: "text-success" },
  modified: { label: "M", cls: "text-warning" },
  deleted: { label: "D", cls: "text-destructive" },
  renamed: { label: "R", cls: "text-primary" },
};

function hunksToDiffLines(hunks: WorktreeDiffHunk[], fallbackPatch: string): DiffLine[] {
  if (!Array.isArray(hunks) || hunks.length === 0) {
    return parseUnifiedPatch(fallbackPatch);
  }
  const out: DiffLine[] = [];
  hunks.forEach((hunk, hIdx) => {
    out.push({
      id: `h:${hIdx}`,
      kind: "hunk",
      oldLine: null,
      newLine: null,
      text: hunk.header,
    });
    (hunk.lines ?? []).forEach((line, lIdx) => {
      out.push({
        id: `l:${hIdx}:${lIdx}:${line.old_line ?? ""}:${line.new_line ?? ""}`,
        kind: line.kind,
        oldLine: line.old_line,
        newLine: line.new_line,
        text: line.text,
      });
    });
  });
  return out;
}

function commentStatusMeta(
  status: WorktreeDiffCommentStatus,
  tx: (zh: string, en: string) => string,
): { label: string; variant: "default" | "secondary" | "success" | "warning" | "outline" } {
  switch (status) {
    case "open":
      return { label: tx("待发送", "Open"), variant: "warning" };
    case "injected":
      return { label: tx("已注入", "Injected"), variant: "default" };
    case "resolved":
      return { label: tx("已解决", "Resolved"), variant: "success" };
    case "dismissed":
    default:
      return { label: tx("已忽略", "Dismissed"), variant: "secondary" };
  }
}

export interface WorktreeLiveDiffSummary {
  worktreeKey: string;
  branch: string;
  fileCount: number;
  openCommentCount: number;
  files: string[];
}

export interface WorktreeLiveDiffViewerProps {
  worktreeKey: string;
  taskId?: string | null;
  sessionKey?: string | null;
  dispatchId?: string | null;
  initialPath?: string | null;
  baseRef?: string;
  remoteHostId?: string | null;
  remoteWorktreePath?: string | null;
  hub?: RealtimeHub;
  onSummaryChange?: (summary: WorktreeLiveDiffSummary) => void;
  onFeatureDisabled?: () => void;
  className?: string;
}

interface LineAnchor {
  filePath: string;
  lineStart: number;
  lineEnd: number;
  side: WorktreeDiffCommentSide;
  codeExcerpt: string;
}

export function WorktreeLiveDiffViewer({
  worktreeKey,
  taskId,
  sessionKey,
  dispatchId,
  initialPath,
  baseRef,
  remoteHostId = null,
  remoteWorktreePath = null,
  hub = realtimeHub,
  onSummaryChange,
  onFeatureDisabled,
  className,
}: WorktreeLiveDiffViewerProps) {
  const { tx } = useWorkLocale();
  const [filesData, setFilesData] = useState<WorktreeDiffFilesResponse | null>(null);
  const [loadingFiles, setLoadingFiles] = useState(true);
  const [disabled, setDisabled] = useState(false);
  const [error, setError] = useState("");
  const [selectedPath, setSelectedPath] = useState(initialPath || "");
  const [fileFilter, setFileFilter] = useState("");
  const [viewMode, setViewMode] = useState<"unified" | "split">("unified");
  const [patchData, setPatchData] = useState<WorktreeDiffFilePatchResponse | null>(null);
  const [loadingPatch, setLoadingPatch] = useState(false);
  const [patchError, setPatchError] = useState("");
  const [comments, setComments] = useState<WorktreeDiffComment[]>([]);
  const [pageAnnotationCount, setPageAnnotationCount] = useState(0);
  const [anchor, setAnchor] = useState<LineAnchor | null>(null);
  const [submittingComment, setSubmittingComment] = useState(false);
  const [deliveryMode, setDeliveryMode] = useState<WorktreeDiffDeliveryMode>("steer");
  const [injecting, setInjecting] = useState(false);
  const [injectNotice, setInjectNotice] = useState("");
  const [injectError, setInjectError] = useState("");
  const [revision, setRevision] = useState(0);
  const [patchRevision, setPatchRevision] = useState(0);

  const draftScope = anchor
    ? `diff-comment:${worktreeKey}:${anchor.filePath}:${anchor.side}:${anchor.lineStart}`
    : `diff-comment:${worktreeKey}:idle`;
  const [draftBody, setRawDraftBody, clearDraftBody] = usePersistedDraft(draftScope);
  const draftVersionRef = useRef(0);
  const currentDraftRef = useRef({ scope: draftScope, body: draftBody });
  currentDraftRef.current = { scope: draftScope, body: draftBody };
  const setDraftBody = useCallback(
    (next: string) => {
      draftVersionRef.current += 1;
      currentDraftRef.current = { scope: draftScope, body: next };
      setRawDraftBody(next);
    },
    [draftScope, setRawDraftBody],
  );

  const filesLoadSeqRef = useRef(0);
  const onSummaryChangeRef = useRef(onSummaryChange);
  onSummaryChangeRef.current = onSummaryChange;
  const onFeatureDisabledRef = useRef(onFeatureDisabled);
  onFeatureDisabledRef.current = onFeatureDisabled;

  const loadFilesAndComments = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++filesLoadSeqRef.current;
      setError("");
      try {
        const filesPromise = remoteHostId
          ? fetchRemoteWorktreeDiffFiles(
              {
                host_id: remoteHostId,
                worktree_path: remoteWorktreePath || worktreeKey,
                base_ref: baseRef,
              },
              signal,
            )
          : fetchWorktreeDiffFiles({ worktree_key: worktreeKey, base_ref: baseRef }, signal);
        const commentsPromise = remoteHostId
          ? Promise.resolve({ comments: [] as WorktreeDiffComment[], open_count: 0 })
          : listWorktreeDiffComments({ worktree_key: worktreeKey }, signal);
        const [filesRes, commentsRes] = await Promise.all([filesPromise, commentsPromise]);
        if (signal?.aborted || seq !== filesLoadSeqRef.current) return;
        setDisabled(false);
        setFilesData(filesRes);
        setComments(commentsRes.comments);
        setLoadingFiles(false);
        if (filesRes.files.length > 0) {
          setSelectedPath((prev) =>
            prev && filesRes.files.some((f) => f.path === prev) ? prev : filesRes.files[0].path,
          );
        }
        onSummaryChangeRef.current?.({
          worktreeKey,
          branch: filesRes.branch,
          fileCount: filesRes.files.length,
          openCommentCount: commentsRes.open_count,
          files: filesRes.files.map((f) => f.path),
        });
      } catch (err) {
        if (signal?.aborted || seq !== filesLoadSeqRef.current) return;
        setLoadingFiles(false);
        if (isWorktreeDiffDisabledError(err) || (remoteHostId && isRemoteWorktreeUnavailableError(err))) {
          setDisabled(true);
          onFeatureDisabledRef.current?.();
          return;
        }
        setError(errorText(err));
      }
    },
    [worktreeKey, baseRef, remoteHostId, remoteWorktreePath],
  );

  // Initial + manual refresh load
  useEffect(() => {
    const ctrl = new AbortController();
    setLoadingFiles(true);
    void loadFilesAndComments(ctrl.signal);
    return () => ctrl.abort();
  }, [loadFilesAndComments, revision]);

  // Optional synergy: count open page annotations for the same worktree (silently ignored on error)
  useEffect(() => {
    if (disabled) return;
    const ctrl = new AbortController();
    listPageAnnotations({ worktree_key: worktreeKey, status: "open", limit: 50 }, ctrl.signal)
      .then((list) => {
        if (!ctrl.signal.aborted) setPageAnnotationCount(list.length);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setPageAnnotationCount(0);
      });
    return () => ctrl.abort();
  }, [worktreeKey, disabled, revision]);

  // Subscribe to worktree_diff.updated SSE events & resync_required
  useEffect(() => {
    if (disabled) return;
    const unsubTopic = hub.subscribe(["worktree_diff.updated"], (topic, data) => {
      if (topic !== "worktree_diff.updated") return;
      if (typeof data.worktree_key === "string" && data.worktree_key !== worktreeKey) return;
      void loadFilesAndComments();
      const action = typeof data.action === "string" ? data.action : "";
      if (action !== "comment_created" && action !== "comment_updated" && action !== "comments_injected") {
        setPatchRevision((v) => v + 1);
      }
    });
    const unsubResync = hub.onResync(() => {
      void loadFilesAndComments();
      setPatchRevision((v) => v + 1);
    });
    return () => {
      unsubTopic();
      unsubResync();
    };
  }, [disabled, hub, loadFilesAndComments, worktreeKey]);

  useEffect(() => {
    if (initialPath) setSelectedPath(initialPath);
  }, [initialPath]);

  // Load patch for the currently selected file
  useEffect(() => {
    if (disabled || !selectedPath) {
      setPatchData(null);
      return;
    }
    const ctrl = new AbortController();
    setLoadingPatch(true);
    setPatchError("");
    const patchPromise = remoteHostId
      ? fetchRemoteWorktreeFilePatch(
          {
            host_id: remoteHostId,
            worktree_path: remoteWorktreePath || worktreeKey,
            file_path: selectedPath,
            base_ref: baseRef,
            mode: viewMode,
            context_lines: 3,
          },
          ctrl.signal,
        )
      : fetchWorktreeDiffFilePatch(
          {
            worktree_key: worktreeKey,
            file_path: selectedPath,
            base_ref: baseRef,
            mode: viewMode,
            context_lines: 3,
          },
          ctrl.signal,
        );
    patchPromise
      .then((res) => {
        if (ctrl.signal.aborted) return;
        setPatchData(res);
        setLoadingPatch(false);
      })
      .catch((err) => {
        if (ctrl.signal.aborted) return;
        setLoadingPatch(false);
        if (isWorktreeDiffDisabledError(err) || (remoteHostId && isRemoteWorktreeUnavailableError(err))) {
          setDisabled(true);
          onFeatureDisabledRef.current?.();
          return;
        }
        setPatchError(errorText(err));
      });
    return () => ctrl.abort();
  }, [worktreeKey, selectedPath, baseRef, viewMode, disabled, revision, patchRevision, remoteHostId, remoteWorktreePath]);

  const files: WorktreeDiffFileEntry[] = filesData?.files ?? [];
  const filteredFiles = useMemo(() => {
    const q = fileFilter.trim().toLowerCase();
    if (!q) return files;
    return files.filter(
      (f) => f.path.toLowerCase().includes(q) || (f.old_path?.toLowerCase().includes(q) ?? false),
    );
  }, [files, fileFilter]);

  const activeFile = files.find((f) => f.path === selectedPath) ?? null;
  const openComments = useMemo(() => comments.filter((c) => c.status === "open"), [comments]);
  const fileComments = useMemo(
    () => comments.filter((c) => c.file_path === selectedPath && c.status !== "dismissed"),
    [comments, selectedPath],
  );

  const openCommentCountByFile = useMemo(() => {
    const map = new Map<string, number>();
    for (const c of openComments) {
      map.set(c.file_path, (map.get(c.file_path) ?? 0) + 1);
    }
    return map;
  }, [openComments]);

  const diffLines = useMemo(() => {
    if (!patchData || patchData.binary) return [];
    return hunksToDiffLines(patchData.hunks, patchData.patch);
  }, [patchData]);

  const splitRows = useMemo(
    () => (viewMode === "split" ? buildSplitRows(diffLines) : []),
    [diffLines, viewMode],
  );

  const handleLineClick = (
    filePath: string,
    line: DiffLine,
    preferredSide?: WorktreeDiffCommentSide,
    shiftKey = false,
  ) => {
    const side: WorktreeDiffCommentSide =
      preferredSide ?? (line.newLine !== null ? "new" : "old");
    const lineNo = side === "new" ? line.newLine : line.oldLine;
    if (lineNo === null) return;

    if (
      shiftKey
      && anchor
      && anchor.filePath === filePath
      && anchor.side === side
    ) {
      const start = Math.min(anchor.lineStart, lineNo);
      const end = Math.max(anchor.lineEnd, lineNo);
      setAnchor({
        ...anchor,
        lineStart: start,
        lineEnd: end,
      });
      return;
    }

    setAnchor({
      filePath,
      lineStart: lineNo,
      lineEnd: lineNo,
      side,
      codeExcerpt: line.text.slice(0, 2000),
    });
  };

  const handleCreateComment = async () => {
    const trimmed = draftBody.trim();
    if (!anchor || !trimmed || submittingComment) return;
    const submittedScope = draftScope;
    const submittedVersion = draftVersionRef.current;
    setSubmittingComment(true);
    setInjectError("");
    try {
      const created = await createWorktreeDiffComment({
        worktree_key: worktreeKey,
        file_path: anchor.filePath,
        line_start: anchor.lineStart,
        line_end: anchor.lineEnd,
        side: anchor.side,
        body: trimmed,
        code_excerpt: anchor.codeExcerpt,
        session_key: sessionKey ?? undefined,
      });
      // Invalidate any older in-flight list read so a stale snapshot cannot hide the new comment.
      filesLoadSeqRef.current += 1;
      setComments((prev) =>
        prev.some((c) => c.comment_id === created.comment_id)
          ? prev.map((c) => (c.comment_id === created.comment_id ? created : c))
          : [...prev, created],
      );
      if (
        currentDraftRef.current.scope === submittedScope
        && draftVersionRef.current === submittedVersion
        && currentDraftRef.current.body.trim() === trimmed
      ) {
        clearDraftBody();
        setAnchor(null);
      }
    } catch (err) {
      setInjectError(errorText(err));
    } finally {
      setSubmittingComment(false);
    }
  };

  const handleUpdateStatus = async (
    commentId: string,
    status: "open" | "resolved" | "dismissed",
  ) => {
    try {
      const updated = await updateWorktreeDiffComment({ comment_id: commentId, status });
      filesLoadSeqRef.current += 1;
      setComments((prev) => prev.map((c) => (c.comment_id === commentId ? updated : c)));
    } catch (err) {
      setInjectError(errorText(err));
    }
  };

  const handleInjectComments = async () => {
    if (openComments.length === 0 || injecting) return;
    setInjecting(true);
    setInjectError("");
    setInjectNotice("");
    try {
      const res = await injectWorktreeDiffComments({
        worktree_key: worktreeKey,
        comment_ids: openComments.map((c) => c.comment_id),
        dispatch_id: dispatchId ?? undefined,
        session_key: sessionKey ?? undefined,
        task_id: taskId ?? undefined,
        delivery: deliveryMode,
      });
      filesLoadSeqRef.current += 1;
      const injectedSet = new Set(res.comment_ids);
      setComments((prev) =>
        prev.map((c) =>
          injectedSet.has(c.comment_id)
            ? { ...c, status: "injected", injected_run_id: res.injected_run_id }
            : c,
        ),
      );
      if (res.injected_count === 0) {
        setInjectNotice(tx("没有待注入的开放评论。", "No open comments to inject."));
      } else if (res.delivery_mode === "steer") {
        setInjectNotice(
          tx(
            `已实时纠偏注入 ${res.injected_count} 条评论给活跃 Worker。`,
            `Steered ${res.injected_count} comment${res.injected_count > 1 ? "s" : ""} mid-turn to active Worker.`,
          ),
        );
      } else {
        setInjectNotice(
          tx(
            `已排队投递 ${res.injected_count} 条评论（等待当前轮次结束）。`,
            `Queued ${res.injected_count} comment${res.injected_count > 1 ? "s" : ""} for next turn.`,
          ),
        );
      }
    } catch (err) {
      setInjectError(errorText(err));
    } finally {
      setInjecting(false);
    }
  };

  if (disabled) {
    return (
      <section
        data-worktree-diff-disabled=""
        aria-label={tx("Worktree 实时 Diff", "Worktree Live Diff")}
        className={cn(
          "flex h-full min-h-0 flex-1 flex-col items-center justify-center gap-2 p-6 text-center text-xs text-muted-foreground",
          className,
        )}
      >
        <FileCode2 className="h-6 w-6 opacity-60" aria-hidden="true" />
        <p className="font-medium text-foreground">
          {tx("Worktree 实时 Diff 暂未开启", "Worktree Live Diff is disabled")}
        </p>
        <p className="max-w-sm leading-relaxed">
          {tx(
            "当前服务端配置关闭了 workbench.worktree_diff.enabled，已安全降级为静默禁用状态。",
            "Server configuration has workbench.worktree_diff.enabled turned off; failing closed cleanly.",
          )}
        </p>
      </section>
    );
  }

  return (
    <section
      data-worktree-live-diff={worktreeKey}
      aria-label={tx("Worktree 实时代码改动", "Worktree live code diff")}
      className={cn("flex h-full min-h-0 flex-1 flex-col bg-background text-foreground", className)}
    >
      {/* Top toolbar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-3 py-1.5 text-xs">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {filesData?.branch && (
            <span className="inline-flex items-center gap-1 font-mono text-[11px] font-medium text-foreground">
              <GitBranch className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              <span className="truncate">{filesData.branch}</span>
            </span>
          )}
          <span className="font-mono text-muted-foreground tabular-nums">
            {tx(`${files.length} 文件`, `${files.length} files`)} ·{" "}
            <span className="text-success">+{filesData?.total_additions ?? 0}</span>{" "}
            <span className="text-destructive">-{filesData?.total_deletions ?? 0}</span>
          </span>
          {filesData?.truncated && (
            <Badge variant="warning" data-diff-files-truncated="" className="text-[10px]">
              {tx("文件列表已截断", "File list truncated")}
            </Badge>
          )}
          {pageAnnotationCount > 0 && (
            <Badge
              variant="outline"
              data-diff-page-annotations-badge=""
              className="gap-1 text-[10px]"
            >
              <Sparkles className="h-3 w-3 text-primary" aria-hidden="true" />
              <span>
                {tx(
                  `${pageAnnotationCount} 条页面标注待处理`,
                  `${pageAnnotationCount} page annotations open`,
                )}
              </span>
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          <div
            role="group"
            aria-label={tx("Diff 视图模式", "Diff view mode")}
            className="inline-flex rounded-md border border-border bg-background/80 p-0.5"
          >
            <button
              type="button"
              data-wt-diff-mode="unified"
              aria-pressed={viewMode === "unified"}
              onClick={() => setViewMode("unified")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                viewMode === "unified"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Rows2 className="h-3 w-3" aria-hidden="true" />
              <span>{tx("合并", "Unified")}</span>
            </button>
            <button
              type="button"
              data-wt-diff-mode="split"
              aria-pressed={viewMode === "split"}
              onClick={() => setViewMode("split")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                viewMode === "split"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Columns2 className="h-3 w-3" aria-hidden="true" />
              <span>{tx("分栏", "Split")}</span>
            </button>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={loadingFiles}
            onClick={() => setRevision((n) => n + 1)}
            className="h-6 px-2 text-[11px]"
          >
            <RefreshCw className={cn("mr-1 h-3 w-3", loadingFiles && "animate-spin")} aria-hidden="true" />
            {tx("刷新", "Refresh")}
          </Button>
        </div>
      </div>

      {/* Main content */}
      {loadingFiles && !filesData ? (
        <div role="status" className="flex flex-1 items-center justify-center gap-2 p-4 text-xs text-muted-foreground">
          <Loader2 className="h-4 w-4 motion-safe:animate-spin" aria-hidden="true" />
          <span>{tx("正在加载 Worktree 实时改动…", "Loading worktree diff…")}</span>
        </div>
      ) : error && !filesData ? (
        <div role="alert" className="space-y-2 p-4 text-xs text-destructive">
          <p>{error}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => setRevision((n) => n + 1)}>
            {tx("重试", "Retry")}
          </Button>
        </div>
      ) : files.length === 0 ? (
        <div role="status" className="flex flex-1 items-center justify-center p-4 text-xs text-muted-foreground">
          {tx("当前 Worktree 暂无代码改动。", "No changes in this worktree.")}
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          {/* File tree */}
          <aside
            aria-label={tx("变更文件树", "Changed file tree")}
            className="flex max-h-44 shrink-0 flex-col border-b border-border/80 bg-muted/15 md:max-h-none md:w-60 md:border-b-0 md:border-r"
          >
            <div className="border-b border-border/60 p-2">
              <div className="relative flex items-center">
                <Search className="pointer-events-none absolute left-2 h-3 w-3 text-muted-foreground" aria-hidden="true" />
                <input
                  type="text"
                  value={fileFilter}
                  onChange={(e) => setFileFilter(e.target.value)}
                  placeholder={tx("筛选文件…", "Filter files…")}
                  aria-label={tx("筛选变更文件", "Filter changed files")}
                  className="h-7 w-full rounded-md border border-input bg-background py-1 pl-6 pr-2 text-[11px] text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
                />
              </div>
            </div>
            <ul className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-1.5">
              {filteredFiles.map((file) => {
                const st = STATUS_META[file.status] ?? { label: "M", cls: "text-muted-foreground" };
                const active = file.path === selectedPath;
                const openCount = openCommentCountByFile.get(file.path) ?? file.open_comment_count ?? 0;
                return (
                  <li key={file.path}>
                    <button
                      type="button"
                      data-wt-diff-file={file.path}
                      aria-current={active ? "true" : undefined}
                      onClick={() => setSelectedPath(file.path)}
                      className={cn(
                        "flex w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-left text-xs transition-colors",
                        active
                          ? "bg-primary/12 font-medium text-foreground"
                          : "text-muted-foreground hover:bg-accent hover:text-foreground",
                      )}
                    >
                      <span className={cn("w-3 shrink-0 font-mono font-semibold", st.cls)}>
                        {st.label}
                      </span>
                      <span className="min-w-0 flex-1 truncate font-mono text-[11px]" title={file.path}>
                        {file.path}
                      </span>
                      {file.binary && (
                        <span
                          data-wt-diff-binary-badge=""
                          className="shrink-0 rounded bg-muted px-1 text-[9px] font-medium text-muted-foreground"
                        >
                          BIN
                        </span>
                      )}
                      {file.truncated && (
                        <span
                          data-wt-diff-truncated-badge=""
                          className="shrink-0 rounded bg-warning/15 px-1 text-[9px] font-medium text-warning"
                        >
                          TRUNC
                        </span>
                      )}
                      {openCount > 0 && (
                        <span
                          data-wt-diff-file-comments={String(openCount)}
                          className="shrink-0 rounded-full bg-primary/15 px-1.5 text-[10px] font-semibold tabular-nums text-primary"
                        >
                          {openCount}
                        </span>
                      )}
                      {!file.binary && (
                        <span className="shrink-0 font-mono text-[10px] tabular-nums">
                          {file.additions > 0 && <span className="text-success">+{file.additions}</span>}
                          {file.deletions > 0 && <span className="ml-0.5 text-destructive">-{file.deletions}</span>}
                        </span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </aside>

          {/* Patch viewer */}
          <div className="min-h-0 flex-1 overflow-auto">
            {activeFile && (
              <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/95 px-3 py-1.5 font-mono text-xs backdrop-blur">
                <div className="flex min-w-0 items-center gap-1.5">
                  <FileCode2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span className="truncate">
                    {activeFile.old_path ? `${activeFile.old_path} → ${activeFile.path}` : activeFile.path}
                  </span>
                  {patchData?.binary && (
                    <Badge variant="secondary" className="text-[10px]">
                      {tx("二进制文件", "Binary")}
                    </Badge>
                  )}
                  {patchData?.truncated && (
                    <Badge variant="warning" className="gap-1 text-[10px]">
                      <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                      <span>
                        {tx("超过 512KB 已截断", "Truncated (>512KB)")}
                      </span>
                    </Badge>
                  )}
                </div>
                <span className="hidden font-sans text-[11px] text-muted-foreground sm:inline">
                  {tx(
                    "点击行号添加评论（Shift+点击选多行）",
                    "Click a line to comment (Shift+click for range)",
                  )}
                </span>
              </div>
            )}

            {loadingPatch ? (
              <div className="flex items-center gap-2 p-4 text-xs text-muted-foreground">
                <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                <span>{tx("加载文件 Diff…", "Loading file diff…")}</span>
              </div>
            ) : patchError ? (
              <p role="alert" className="p-4 text-xs text-destructive">{patchError}</p>
            ) : patchData?.binary ? (
              <p className="p-4 text-xs text-muted-foreground">
                {tx("二进制文件，无法展示文本行级 Diff。", "Binary file; text diff is unavailable.")}
              </p>
            ) : diffLines.length === 0 ? (
              <p className="p-4 text-xs text-muted-foreground">
                {tx("该文件暂无文本行变更。", "No text line changes in this file.")}
              </p>
            ) : viewMode === "unified" ? (
              <div className="font-mono text-xs leading-5">
                {diffLines.map((line) => {
                  if (line.kind === "hunk") {
                    return (
                      <div key={line.id} className="bg-muted/40 px-3 py-1 text-[11px] text-muted-foreground">
                        {line.text}
                      </div>
                    );
                  }
                  const side: WorktreeDiffCommentSide = line.newLine !== null ? "new" : "old";
                  const lineNo = side === "new" ? line.newLine : line.oldLine;
                  const inSelectedRange =
                    anchor !== null
                    && anchor.filePath === selectedPath
                    && anchor.side === side
                    && lineNo !== null
                    && lineNo >= anchor.lineStart
                    && lineNo <= anchor.lineEnd;
                  const showComposerHere =
                    anchor !== null
                    && anchor.filePath === selectedPath
                    && anchor.side === side
                    && lineNo === anchor.lineEnd;
                  const lineComments = fileComments.filter(
                    (c) => c.side === side && c.line_end === lineNo,
                  );

                  return (
                    <div key={line.id}>
                      <div
                        className={cn(
                          "group flex items-stretch border-b border-border/20",
                          line.kind === "add" && "bg-emerald-500/10",
                          line.kind === "del" && "bg-rose-500/10",
                          inSelectedRange && "bg-primary/15",
                        )}
                      >
                        <button
                          type="button"
                          data-wt-diff-add-comment={`${side}:${lineNo}`}
                          aria-label={tx(
                            `在 ${selectedPath} 第 ${lineNo} 行添加评论`,
                            `Add comment on ${selectedPath} line ${lineNo}`,
                          )}
                          onClick={(e) => handleLineClick(selectedPath, line, side, e.shiftKey)}
                          className="flex w-7 shrink-0 items-center justify-center text-muted-foreground/40 transition-colors hover:bg-primary/15 hover:text-primary group-hover:text-muted-foreground"
                        >
                          <MessageSquarePlus className="h-3 w-3" aria-hidden="true" />
                        </button>
                        <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] tabular-nums text-muted-foreground/65">
                          {line.oldLine ?? ""}
                        </span>
                        <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] tabular-nums text-muted-foreground/65">
                          {line.newLine ?? ""}
                        </span>
                        <span className="w-4 shrink-0 select-none text-center opacity-75">
                          {line.kind === "add" ? "+" : line.kind === "del" ? "-" : " "}
                        </span>
                        <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-3">
                          {line.text}
                        </pre>
                      </div>

                      {lineComments.map((c) => {
                        const meta = commentStatusMeta(c.status, tx);
                        return (
                          <div
                            key={c.comment_id}
                            data-wt-diff-comment-id={c.comment_id}
                            data-wt-diff-comment-status={c.status}
                            className="mx-8 my-1.5 space-y-1 rounded-lg border border-border/80 bg-card px-3 py-2 font-sans text-xs shadow-xs"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-1.5">
                                <Badge variant={meta.variant} className="h-4 px-1.5 text-[10px]">
                                  {meta.label}
                                </Badge>
                                <span className="font-mono text-[10px] text-muted-foreground">
                                  L{c.line_start}
                                  {c.line_end > c.line_start ? `–L${c.line_end}` : ""}
                                </span>
                                {c.injected_run_id && (
                                  <span className="font-mono text-[10px] text-muted-foreground">
                                    {c.injected_run_id}
                                  </span>
                                )}
                              </div>
                              <div className="flex items-center gap-1">
                                {c.status !== "resolved" ? (
                                  <button
                                    type="button"
                                    onClick={() => void handleUpdateStatus(c.comment_id, "resolved")}
                                    className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground"
                                  >
                                    <CheckCircle2 className="h-3 w-3 text-success" aria-hidden="true" />
                                    <span>{tx("解决", "Resolve")}</span>
                                  </button>
                                ) : (
                                  <button
                                    type="button"
                                    onClick={() => void handleUpdateStatus(c.comment_id, "open")}
                                    className="rounded px-1.5 py-0.5 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground"
                                  >
                                    {tx("重新打开", "Reopen")}
                                  </button>
                                )}
                                <button
                                  type="button"
                                  aria-label={tx("忽略评论", "Dismiss comment")}
                                  onClick={() => void handleUpdateStatus(c.comment_id, "dismissed")}
                                  className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-destructive"
                                >
                                  <X className="h-3 w-3" aria-hidden="true" />
                                </button>
                              </div>
                            </div>
                            <p className="whitespace-pre-wrap text-foreground/90 [overflow-wrap:anywhere]">
                              {c.body}
                            </p>
                          </div>
                        );
                      })}

                      {showComposerHere && (
                        <div
                          data-wt-diff-inline-composer=""
                          className="mx-8 my-2 space-y-2 rounded-lg border border-primary/40 bg-card p-3 font-sans shadow-sm"
                        >
                          <div className="text-[11px] font-medium text-muted-foreground">
                            {tx("添加行内评论", "Add inline comment")} · {anchor.filePath}:L{anchor.lineStart}
                            {anchor.lineEnd > anchor.lineStart ? `–L${anchor.lineEnd}` : ""}
                          </div>
                          <textarea
                            rows={2}
                            value={draftBody}
                            onChange={(e) => setDraftBody(e.target.value)}
                            onKeyDown={(e) => {
                              if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                                e.preventDefault();
                                void handleCreateComment();
                              } else if (e.key === "Escape") {
                                e.preventDefault();
                                setAnchor(null);
                              }
                            }}
                            placeholder={tx("输入代码修改意见（⌘Enter 保存）…", "Enter review comment (⌘Enter to save)…")}
                            aria-label={tx("输入行内代码评论", "Enter inline code comment")}
                            className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                            autoFocus
                          />
                          <div className="flex justify-end gap-1.5">
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              className="h-7 text-xs"
                              onClick={() => {
                                clearDraftBody();
                                setAnchor(null);
                              }}
                            >
                              {tx("取消", "Cancel")}
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              className="h-7 text-xs"
                              disabled={!draftBody.trim() || submittingComment}
                              onClick={() => void handleCreateComment()}
                            >
                              {submittingComment ? (
                                <Loader2 className="mr-1 h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                              ) : (
                                <Check className="mr-1 h-3 w-3" aria-hidden="true" />
                              )}
                              {tx("保存评论", "Save comment")}
                            </Button>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              /* Side-by-side split view */
              <div className="font-mono text-xs leading-5">
                {splitRows.map((row) => {
                  if (row.hunk) {
                    return (
                      <div key={row.key} className="bg-muted/40 px-3 py-1 text-[11px] text-muted-foreground">
                        {row.hunk}
                      </div>
                    );
                  }
                  return (
                    <div key={row.key} className="grid grid-cols-2 border-b border-border/20">
                      <div className={cn("flex min-w-0 border-r border-border/40", row.left?.kind === "del" && "bg-rose-500/10")}>
                        {row.left ? (
                          <button
                            type="button"
                            aria-label={tx(`在旧行 ${row.left.oldLine} 添加评论`, `Comment on old line ${row.left.oldLine}`)}
                            onClick={(e) => row.left && handleLineClick(selectedPath, row.left, "old", e.shiftKey)}
                            className="flex w-6 shrink-0 items-center justify-center text-muted-foreground/40 hover:text-primary"
                          >
                            <MessageSquarePlus className="h-3 w-3" aria-hidden="true" />
                          </button>
                        ) : (
                          <span className="w-6 shrink-0" />
                        )}
                        <span className="w-9 shrink-0 select-none pr-2 text-right text-[11px] tabular-nums text-muted-foreground/65">
                          {row.left?.oldLine ?? ""}
                        </span>
                        <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-2">
                          {row.left?.text ?? ""}
                        </pre>
                      </div>
                      <div className={cn("flex min-w-0", row.right?.kind === "add" && "bg-emerald-500/10")}>
                        {row.right ? (
                          <button
                            type="button"
                            aria-label={tx(`在新行 ${row.right.newLine} 添加评论`, `Comment on new line ${row.right.newLine}`)}
                            onClick={(e) => row.right && handleLineClick(selectedPath, row.right, "new", e.shiftKey)}
                            className="flex w-6 shrink-0 items-center justify-center text-muted-foreground/40 hover:text-primary"
                          >
                            <MessageSquarePlus className="h-3 w-3" aria-hidden="true" />
                          </button>
                        ) : (
                          <span className="w-6 shrink-0" />
                        )}
                        <span className="w-9 shrink-0 select-none pr-2 text-right text-[11px] tabular-nums text-muted-foreground/65">
                          {row.right?.newLine ?? ""}
                        </span>
                        <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-2">
                          {row.right?.text ?? ""}
                        </pre>
                      </div>
                    </div>
                  );
                })}
                {anchor && anchor.filePath === selectedPath && (
                  <div
                    data-wt-diff-inline-composer=""
                    className="m-3 space-y-2 rounded-lg border border-primary/40 bg-card p-3 font-sans shadow-sm"
                  >
                    <div className="text-[11px] font-medium text-muted-foreground">
                      {tx("添加行内评论", "Add inline comment")} · {anchor.filePath}:L{anchor.lineStart}
                      {anchor.lineEnd > anchor.lineStart ? `–L${anchor.lineEnd}` : ""}
                    </div>
                    <textarea
                      rows={2}
                      value={draftBody}
                      onChange={(e) => setDraftBody(e.target.value)}
                      placeholder={tx("输入代码修改意见…", "Enter review comment…")}
                      className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                      autoFocus
                    />
                    <div className="flex justify-end gap-1.5">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 text-xs"
                        onClick={() => {
                          clearDraftBody();
                          setAnchor(null);
                        }}
                      >
                        {tx("取消", "Cancel")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        className="h-7 text-xs"
                        disabled={!draftBody.trim() || submittingComment}
                        onClick={() => void handleCreateComment()}
                      >
                        {tx("保存评论", "Save comment")}
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Status notice / Error */}
      {(injectNotice || injectError) && (
        <div
          role={injectError ? "alert" : "status"}
          data-wt-diff-inject-feedback=""
          className={cn(
            "flex shrink-0 items-center justify-between gap-2 border-t px-3 py-1.5 text-xs",
            injectError
              ? "border-destructive/30 bg-destructive/10 text-destructive"
              : "border-primary/25 bg-primary/10 text-foreground",
          )}
        >
          <span>{injectError || injectNotice}</span>
          <button
            type="button"
            onClick={() => {
              setInjectError("");
              setInjectNotice("");
            }}
            className="rounded p-0.5 text-muted-foreground hover:text-foreground"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Sticky "Send N comments to active Worker" bar */}
      {openComments.length > 0 && (
        <div
          data-wt-diff-inject-bar=""
          className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-border bg-card px-3 py-2 text-xs"
        >
          <span className="font-medium text-foreground tabular-nums">
            {tx(
              `${openComments.length} 条待发送行内评论`,
              `${openComments.length} open inline comment${openComments.length > 1 ? "s" : ""}`,
            )}
          </span>
          <div className="flex flex-wrap items-center gap-2">
            <div
              role="group"
              aria-label={tx("投递模式", "Delivery mode")}
              className="inline-flex rounded-md border border-border bg-background p-0.5"
            >
              <button
                type="button"
                data-wt-diff-delivery="steer"
                aria-pressed={deliveryMode === "steer"}
                onClick={() => setDeliveryMode("steer")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                  deliveryMode === "steer"
                    ? "bg-primary/15 font-medium text-primary"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                <Zap className="h-3 w-3" aria-hidden="true" />
                <span>{tx("实时纠偏", "Steer")}</span>
              </button>
              <button
                type="button"
                data-wt-diff-delivery="queue"
                aria-pressed={deliveryMode === "queue"}
                onClick={() => setDeliveryMode("queue")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                  deliveryMode === "queue"
                    ? "bg-primary/15 font-medium text-primary"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                <span>{tx("排队", "Queue")}</span>
              </button>
            </div>
            <Button
              type="button"
              size="sm"
              data-wt-diff-inject-btn=""
              disabled={injecting}
              onClick={() => void handleInjectComments()}
              className="h-7 gap-1.5 px-3 text-xs"
            >
              {injecting ? (
                <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
              ) : (
                <Send className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>
                {tx(
                  `发送 ${openComments.length} 条评论给活跃 Worker`,
                  `Send ${openComments.length} comment${openComments.length > 1 ? "s" : ""} to active Worker`,
                )}
              </span>
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
