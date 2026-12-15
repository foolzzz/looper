import { useCallback, useEffect, useMemo, useState } from "react";
import { Columns2, FileCode2, MessageSquarePlus, RefreshCw, Rows2, Send, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { sendChat } from "@/lib/api";
import { randomId } from "@/lib/ids";
import { errorText } from "@/lib/use-action";
import { callV1, V1Error } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";
import { cn } from "@/lib/utils";

export interface TaskDiffFile {
  path: string;
  status: string;
  old_path: string | null;
  binary: boolean;
  truncated: boolean;
  additions: number;
  deletions: number;
  patch: string;
}

export interface TaskDiffResponse {
  task_id: string;
  kind: "ok" | "unavailable";
  scope: "task_branch" | "working_tree" | null;
  files: TaskDiffFile[];
  truncated: boolean;
  reason: string | null;
}

export interface DiffLine {
  id: string;
  kind: "hunk" | "context" | "add" | "del";
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

export interface SplitDiffRow {
  key: string;
  left: DiffLine | null;
  right: DiffLine | null;
  hunk?: string;
}

export interface ReviewDraftComment {
  id: string;
  path: string;
  line: number;
  side: "new" | "old";
  codeLine: string;
  body: string;
}

export function parseUnifiedPatch(patch: string): DiffLine[] {
  if (!patch) return [];
  const rawLines = patch.split(/\r?\n/);
  const out: DiffLine[] = [];
  let oldNum = 0;
  let newNum = 0;
  let inHunk = false;

  rawLines.forEach((line, idx) => {
    if (line.startsWith("@@")) {
      const m = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (m) {
        oldNum = Number(m[1]);
        newNum = Number(m[2]);
      }
      inHunk = true;
      out.push({ id: `h:${idx}`, kind: "hunk", oldLine: null, newLine: null, text: line });
      return;
    }
    if (!inHunk) return;
    if (line.startsWith("+") && !line.startsWith("+++")) {
      out.push({ id: `a:${idx}:${newNum}`, kind: "add", oldLine: null, newLine: newNum, text: line.slice(1) });
      newNum += 1;
    } else if (line.startsWith("-") && !line.startsWith("---")) {
      out.push({ id: `d:${idx}:${oldNum}`, kind: "del", oldLine: oldNum, newLine: null, text: line.slice(1) });
      oldNum += 1;
    } else if (line.startsWith(" ")) {
      out.push({ id: `c:${idx}:${newNum}`, kind: "context", oldLine: oldNum, newLine: newNum, text: line.slice(1) });
      oldNum += 1;
      newNum += 1;
    }
  });
  return out;
}

export function buildSplitRows(lines: DiffLine[]): SplitDiffRow[] {
  const rows: SplitDiffRow[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.kind === "hunk") {
      rows.push({ key: line.id, left: null, right: null, hunk: line.text });
      i += 1;
      continue;
    }
    if (line.kind === "context") {
      rows.push({ key: line.id, left: line, right: line });
      i += 1;
      continue;
    }
    const dels: DiffLine[] = [];
    const adds: DiffLine[] = [];
    while (i < lines.length && lines[i].kind === "del") {
      dels.push(lines[i]);
      i += 1;
    }
    while (i < lines.length && lines[i].kind === "add") {
      adds.push(lines[i]);
      i += 1;
    }
    const maxLen = Math.max(dels.length, adds.length);
    for (let k = 0; k < maxLen; k += 1) {
      rows.push({
        key: `s:${dels[k]?.id ?? "none"}:${adds[k]?.id ?? "none"}:${k}`,
        left: dels[k] ?? null,
        right: adds[k] ?? null,
      });
    }
  }
  return rows;
}

export function formatReviewFeedback(comments: ReviewDraftComment[]): string {
  const items = comments.map((c, idx) => {
    const loc = c.side === "old" ? `旧行 L${c.line}` : `L${c.line}`;
    const snippet = c.codeLine.trim();
    return `${idx + 1}. \`${c.path}\` (${loc}):\n${snippet ? `   > \`${snippet}\`\n` : ""}   ${c.body.trim()}`;
  });
  return `请根据以下行级代码评审意见修改并重新验证：\n\n${items.join("\n\n")}`;
}

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  added: { label: "A", cls: "text-emerald-500" },
  untracked: { label: "U", cls: "text-emerald-500" },
  modified: { label: "M", cls: "text-amber-500" },
  deleted: { label: "D", cls: "text-rose-500" },
  renamed: { label: "R", cls: "text-sky-500" },
};

export function WorkDiffViewer({
  taskId,
  initialPath,
  dispatchMode = "planner",
  onSentToAgent,
}: {
  taskId: string;
  initialPath?: string | null;
  dispatchMode?: "task" | "planner";
  onSentToAgent?: () => void;
}) {
  const [data, setData] = useState<TaskDiffResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [viewMode, setViewMode] = useState<"unified" | "split">("unified");
  const [selectedPath, setSelectedPath] = useState<string>(initialPath || "");
  const [activeAnchor, setActiveAnchor] = useState<{ path: string; line: number; side: "new" | "old"; codeLine: string } | null>(null);
  const [draftBody, setDraftBody] = useState("");
  const [comments, setComments] = useState<ReviewDraftComment[]>([]);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");

  useEffect(() => {
    if (initialPath) setSelectedPath(initialPath);
  }, [initialPath]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setError("");
    callV1<TaskDiffResponse>("/api/v1/tasks/diff", { task_id: taskId, context_lines: 3 }, { signal: ctrl.signal })
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if ("status" in res) throw new V1Error(202, "unavailable", res.impact);
        setData(res);
        setLoading(false);
        if (res.kind === "ok" && res.files.length > 0) {
          setSelectedPath((prev) => (prev && res.files.some((f) => f.path === prev) ? prev : res.files[0].path));
        }
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setError(isMissingOperation(err) ? "当前服务器版本暂不支持内置 Diff 查看（tasks.diff）。" : errorText(err));
        setLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, revision]);

  const files = data?.kind === "ok" ? data.files : [];
  const activeFile = files.find((f) => f.path === selectedPath) ?? files[0] ?? null;
  const parsedLines = useMemo(() => (activeFile ? parseUnifiedPatch(activeFile.patch) : []), [activeFile]);
  const splitRows = useMemo(() => (viewMode === "split" ? buildSplitRows(parsedLines) : []), [viewMode, parsedLines]);

  const totalAdds = files.reduce((sum, f) => sum + f.additions, 0);
  const totalDels = files.reduce((sum, f) => sum + f.deletions, 0);

  const saveComment = useCallback(() => {
    if (!activeAnchor || !draftBody.trim()) return;
    setComments((prev) => [
      ...prev,
      {
        id: randomId(),
        path: activeAnchor.path,
        line: activeAnchor.line,
        side: activeAnchor.side,
        codeLine: activeAnchor.codeLine,
        body: draftBody.trim(),
      },
    ]);
    setDraftBody("");
    setActiveAnchor(null);
  }, [activeAnchor, draftBody]);

  const dispatchComments = async () => {
    if (comments.length === 0 || sending) return;
    setSending(true);
    setSendError("");
    try {
      const text = formatReviewFeedback(comments);
      const target = dispatchMode === "task"
        ? { kind: "task" as const, task_id: taskId }
        : { kind: "planner" as const, task_id: taskId };
      const sessionId = dispatchMode === "task" ? `task-chat:${taskId}` : `planner-${taskId}`;
      await sendChat(text, sessionId, randomId(), target);
      setComments([]);
      onSentToAgent?.();
    } catch (err) {
      setSendError(errorText(err));
    } finally {
      setSending(false);
    }
  };

  const openAnchorForLine = (line: DiffLine) => {
    if (!activeFile || line.kind === "hunk") return;
    const side: "new" | "old" = line.newLine !== null ? "new" : "old";
    const lineNo = side === "new" ? (line.newLine ?? 1) : (line.oldLine ?? 1);
    setActiveAnchor({ path: activeFile.path, line: lineNo, side, codeLine: line.text });
    setDraftBody("");
  };

  const commentsForLine = (path: string, lineNo: number | null, side: "new" | "old") =>
    lineNo === null ? [] : comments.filter((c) => c.path === path && c.line === lineNo && c.side === side);

  return (
    <section aria-label="代码改动查看器" className="flex h-full min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-4 py-2 text-xs">
        <div className="flex items-center gap-2.5">
          <span className="font-medium text-foreground">
            {data?.scope === "task_branch" ? "任务分支改动" : "工作区改动"}
          </span>
          {files.length > 0 && (
            <span className="font-mono text-muted-foreground">
              {files.length} 个文件 · <span className="text-emerald-500">+{totalAdds}</span>{" "}
              <span className="text-rose-500">-{totalDels}</span>
            </span>
          )}
          {data?.truncated && <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-500">内容已截断</span>}
        </div>
        <div className="flex items-center gap-1.5">
          <div role="group" aria-label="Diff 视图模式" className="inline-flex rounded-md border border-border bg-background/70 p-0.5">
            <button
              type="button"
              aria-pressed={viewMode === "unified"}
              onClick={() => setViewMode("unified")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                viewMode === "unified" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Rows2 className="h-3 w-3" aria-hidden="true" />
              Unified
            </button>
            <button
              type="button"
              aria-pressed={viewMode === "split"}
              onClick={() => setViewMode("split")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                viewMode === "split" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Columns2 className="h-3 w-3" aria-hidden="true" />
              Split
            </button>
          </div>
          <Button type="button" variant="ghost" size="sm" disabled={loading} onClick={() => setRevision((n) => n + 1)} className="h-7 px-2 text-xs">
            <RefreshCw className={cn("mr-1 h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            刷新
          </Button>
        </div>
      </div>

      {loading && !data ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">正在读取代码改动…</p>
      ) : error ? (
        <div role="alert" className="space-y-2 p-4 text-sm text-destructive">
          <p>{error}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => setRevision((n) => n + 1)}>重试</Button>
        </div>
      ) : data?.kind === "unavailable" ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">当前工作目录暂无法展示 Git Diff（{data.reason ?? "unavailable"}）。</p>
      ) : files.length === 0 ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">当前没有检测到代码改动。</p>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          <aside aria-label="改动文件列表" className="max-h-40 shrink-0 overflow-y-auto border-b border-border/80 bg-muted/15 p-2 md:max-h-none md:w-60 md:border-b-0 md:border-r">
            <ul className="space-y-0.5">
              {files.map((file) => {
                const badge = STATUS_BADGE[file.status] ?? { label: "M", cls: "text-muted-foreground" };
                const fileCommentCount = comments.filter((c) => c.path === file.path).length;
                const active = activeFile?.path === file.path;
                return (
                  <li key={file.path}>
                    <button
                      type="button"
                      onClick={() => setSelectedPath(file.path)}
                      className={cn(
                        "flex w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-left text-xs transition-colors",
                        active ? "bg-primary/12 font-medium text-foreground" : "text-muted-foreground hover:bg-accent hover:text-foreground",
                      )}
                    >
                      <span className={cn("w-3 shrink-0 font-mono font-semibold", badge.cls)}>{badge.label}</span>
                      <span className="min-w-0 flex-1 truncate font-mono" title={file.path}>{file.path}</span>
                      {fileCommentCount > 0 && (
                        <span className="shrink-0 rounded-full bg-primary/15 px-1.5 text-[10px] text-primary">
                          {fileCommentCount}
                        </span>
                      )}
                      <span className="shrink-0 font-mono text-[10px] opacity-80">
                        {file.additions > 0 && <span className="text-emerald-500">+{file.additions}</span>}
                        {file.deletions > 0 && <span className="ml-0.5 text-rose-500">-{file.deletions}</span>}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </aside>

          <div className="min-h-0 flex-1 overflow-auto">
            {activeFile && (
              <div className="min-w-0">
                <div className="sticky top-0 z-10 flex items-center justify-between border-b border-border/80 bg-card/95 px-3 py-1.5 font-mono text-xs backdrop-blur">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <FileCode2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                    <span className="truncate">{activeFile.old_path ? `${activeFile.old_path} → ${activeFile.path}` : activeFile.path}</span>
                  </div>
                  <span className="shrink-0 text-[11px] text-muted-foreground">点击行号旁「+」添加行级评审意见</span>
                </div>

                {activeFile.binary ? (
                  <p className="p-4 text-xs text-muted-foreground">二进制文件，不展示文本 Diff。</p>
                ) : parsedLines.length === 0 ? (
                  <p className="p-4 text-xs text-muted-foreground">该文件无文本行级变更。</p>
                ) : viewMode === "unified" ? (
                  <div className="font-mono text-xs leading-5">
                    {parsedLines.map((line) => {
                      const side: "new" | "old" = line.newLine !== null ? "new" : "old";
                      const lineNo = side === "new" ? line.newLine : line.oldLine;
                      const isAnchored =
                        activeAnchor !== null
                        && activeAnchor.path === activeFile.path
                        && activeAnchor.line === lineNo
                        && activeAnchor.side === side;
                      const lineComments = commentsForLine(activeFile.path, lineNo, side);

                      if (line.kind === "hunk") {
                        return (
                          <div key={line.id} className="bg-muted/40 px-3 py-1 text-[11px] text-muted-foreground">
                            {line.text}
                          </div>
                        );
                      }

                      return (
                        <div key={line.id}>
                          <div
                            className={cn(
                              "group flex items-stretch border-b border-border/20",
                              line.kind === "add" && "bg-emerald-500/10",
                              line.kind === "del" && "bg-rose-500/10",
                            )}
                          >
                            <button
                              type="button"
                              aria-label={`在 ${activeFile.path} 第 ${lineNo} 行添加评审意见`}
                              title="添加行级评审意见"
                              onClick={() => openAnchorForLine(line)}
                              className="flex w-7 shrink-0 items-center justify-center text-muted-foreground/40 transition-colors hover:bg-primary/15 hover:text-primary group-hover:text-muted-foreground"
                            >
                              <MessageSquarePlus className="h-3 w-3" aria-hidden="true" />
                            </button>
                            <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] text-muted-foreground/65">
                              {line.oldLine ?? ""}
                            </span>
                            <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] text-muted-foreground/65">
                              {line.newLine ?? ""}
                            </span>
                            <span className="w-4 shrink-0 select-none text-center opacity-75">
                              {line.kind === "add" ? "+" : line.kind === "del" ? "-" : " "}
                            </span>
                            <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-3">{line.text}</pre>
                          </div>

                          {lineComments.map((comment) => (
                            <div key={comment.id} className="mx-8 my-1.5 flex items-start justify-between gap-2 rounded-lg border border-primary/30 bg-primary/8 px-3 py-2 font-sans text-xs">
                              <div className="min-w-0 flex-1 whitespace-pre-wrap text-foreground">{comment.body}</div>
                              <button
                                type="button"
                                aria-label="删除评审意见"
                                onClick={() => setComments((prev) => prev.filter((c) => c.id !== comment.id))}
                                className="shrink-0 text-muted-foreground hover:text-destructive"
                              >
                                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                              </button>
                            </div>
                          ))}

                          {isAnchored && (
                            <div className="mx-8 my-2 space-y-2 rounded-lg border border-border bg-card p-3 font-sans shadow-sm">
                              <div className="text-[11px] text-muted-foreground">
                                行级评审意见 · {activeFile.path}:{activeAnchor.line}
                              </div>
                              <textarea
                                rows={2}
                                value={draftBody}
                                onChange={(e) => setDraftBody(e.target.value)}
                                onKeyDown={(e) => {
                                  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                                    e.preventDefault();
                                    saveComment();
                                  } else if (e.key === "Escape") {
                                    e.preventDefault();
                                    setActiveAnchor(null);
                                  }
                                }}
                                placeholder="输入修改建议（⌘Enter 保存）…"
                                aria-label="输入行级评审意见"
                                className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                                autoFocus
                              />
                              <div className="flex justify-end gap-1.5">
                                <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" onClick={() => setActiveAnchor(null)}>
                                  取消
                                </Button>
                                <Button type="button" size="sm" className="h-7 text-xs" disabled={!draftBody.trim()} onClick={saveComment}>
                                  保存意见
                                </Button>
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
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
                            <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] text-muted-foreground/65">
                              {row.left?.oldLine ?? ""}
                            </span>
                            <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-2">{row.left?.text ?? ""}</pre>
                          </div>
                          <div className={cn("flex min-w-0", row.right?.kind === "add" && "bg-emerald-500/10")}>
                            {row.right ? (
                              <button
                                type="button"
                                aria-label={`在 ${activeFile.path} 第 ${row.right.newLine} 行添加评审意见`}
                                onClick={() => row.right && openAnchorForLine(row.right)}
                                className="flex w-6 shrink-0 items-center justify-center text-muted-foreground/45 hover:text-primary"
                              >
                                <MessageSquarePlus className="h-3 w-3" aria-hidden="true" />
                              </button>
                            ) : (
                              <span className="w-6 shrink-0" />
                            )}
                            <span className="w-10 shrink-0 select-none pr-2 text-right text-[11px] text-muted-foreground/65">
                              {row.right?.newLine ?? ""}
                            </span>
                            <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all pr-2">{row.right?.text ?? ""}</pre>
                          </div>
                        </div>
                      );
                    })}
                    {activeAnchor && activeAnchor.path === activeFile.path && (
                      <div className="m-3 space-y-2 rounded-lg border border-border bg-card p-3 font-sans shadow-sm">
                        <div className="text-[11px] text-muted-foreground">
                          行级评审意见 · {activeFile.path}:{activeAnchor.line}
                        </div>
                        <textarea
                          rows={2}
                          value={draftBody}
                          onChange={(e) => setDraftBody(e.target.value)}
                          placeholder="输入修改建议…"
                          aria-label="输入行级评审意见"
                          className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                          autoFocus
                        />
                        <div className="flex justify-end gap-1.5">
                          <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" onClick={() => setActiveAnchor(null)}>
                            取消
                          </Button>
                          <Button type="button" size="sm" className="h-7 text-xs" disabled={!draftBody.trim()} onClick={saveComment}>
                            保存意见
                          </Button>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {comments.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border bg-card px-4 py-2.5 text-xs">
          <div className="space-y-0.5">
            <span className="font-medium text-foreground">已暂存 {comments.length} 条行级评审意见</span>
            {sendError && <p role="alert" className="text-destructive">{sendError}</p>}
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" variant="ghost" size="sm" disabled={sending} onClick={() => setComments([])}>
              清空
            </Button>
            <Button type="button" size="sm" disabled={sending} onClick={() => void dispatchComments()}>
              <Send className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              {sending ? "发送中…" : "发送给智能体修改"}
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
