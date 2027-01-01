import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, Columns2, FileCode2, Files, MessageSquarePlus, RefreshCw, Rows2, Search, Send, Trash2, X, Zap } from "lucide-react";
import { WorktreeLiveDiffViewer, type WorktreeLiveDiffSummary } from "@/components/worktree-live-diff-viewer";
import { Button } from "@/components/ui/button";
import { sendChat } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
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

interface ReviewDraftAnchor {
  path: string;
  line: number;
  side: "new" | "old";
  codeLine: string;
}

const DIFF_SWR_CACHE_MAX = 30;
const diffSwrCache = new Map<string, TaskDiffResponse>();

function readDiffSwrCache(taskId: string): TaskDiffResponse | null {
  const hit = diffSwrCache.get(taskId);
  if (!hit) return null;
  diffSwrCache.delete(taskId);
  diffSwrCache.set(taskId, hit);
  return hit;
}

function writeDiffSwrCache(taskId: string, response: TaskDiffResponse): void {
  diffSwrCache.delete(taskId);
  diffSwrCache.set(taskId, response);
  while (diffSwrCache.size > DIFF_SWR_CACHE_MAX) {
    const oldest = diffSwrCache.keys().next().value;
    if (oldest === undefined) break;
    diffSwrCache.delete(oldest);
  }
}

export function clearWorkDiffCache(): void {
  diffSwrCache.clear();
}

export function diffFileSignature(
  file: Pick<TaskDiffFile, "status" | "additions" | "deletions" | "patch">,
): string {
  return `${file.status}:${file.additions}:${file.deletions}:${file.patch.length}`;
}

export function diffViewedStorageKey(taskId: string): string {
  return `looper.diff.viewed:${taskId}`;
}

export function diffDraftStorageKey(
  taskId: string,
  filePath: string,
  side: "new" | "old",
  line: number,
): string {
  return `looper.diff.draft:${taskId}:${filePath}:${side}:${line}`;
}

export function diffCommentsStorageKey(taskId: string): string {
  return `looper.diff.comments:${taskId}`;
}

function diffActiveAnchorStorageKey(taskId: string): string {
  return `looper.diff.anchor:${taskId}`;
}

function readLineDraft(taskId: string, filePath: string, side: "new" | "old", line: number): string {
  if (typeof window === "undefined") return "";
  try {
    return window.sessionStorage.getItem(diffDraftStorageKey(taskId, filePath, side, line)) ?? "";
  } catch {
    return "";
  }
}

function writeLineDraft(
  taskId: string,
  filePath: string,
  side: "new" | "old",
  line: number,
  body: string,
): void {
  if (typeof window === "undefined") return;
  try {
    const key = diffDraftStorageKey(taskId, filePath, side, line);
    if (!body) {
      window.sessionStorage.removeItem(key);
    } else {
      window.sessionStorage.setItem(key, body);
    }
  } catch {
    // Storage unavailable: keep in-memory state only.
  }
}

function readPersistedAnchor(taskId: string): ReviewDraftAnchor | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(diffActiveAnchorStorageKey(taskId));
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const rec = parsed as Partial<ReviewDraftAnchor>;
    if (
      typeof rec.path !== "string"
      || !rec.path
      || typeof rec.line !== "number"
      || !Number.isFinite(rec.line)
      || (rec.side !== "new" && rec.side !== "old")
    ) {
      return null;
    }
    return {
      path: rec.path,
      line: rec.line,
      side: rec.side,
      codeLine: typeof rec.codeLine === "string" ? rec.codeLine : "",
    };
  } catch {
    return null;
  }
}

function writePersistedAnchor(taskId: string, anchor: ReviewDraftAnchor | null): void {
  if (typeof window === "undefined") return;
  try {
    const key = diffActiveAnchorStorageKey(taskId);
    if (!anchor) {
      window.sessionStorage.removeItem(key);
    } else {
      window.sessionStorage.setItem(key, JSON.stringify(anchor));
    }
  } catch {
    // Storage unavailable.
  }
}

function readPersistedComments(taskId: string): ReviewDraftComment[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.sessionStorage.getItem(diffCommentsStorageKey(taskId));
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const out: ReviewDraftComment[] = [];
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const rec = item as Partial<ReviewDraftComment>;
      if (
        typeof rec.id === "string"
        && typeof rec.path === "string"
        && typeof rec.line === "number"
        && (rec.side === "new" || rec.side === "old")
        && typeof rec.body === "string"
      ) {
        out.push({
          id: rec.id,
          path: rec.path,
          line: rec.line,
          side: rec.side,
          codeLine: typeof rec.codeLine === "string" ? rec.codeLine : "",
          body: rec.body,
        });
      }
    }
    return out;
  } catch {
    return [];
  }
}

function writePersistedComments(taskId: string, comments: ReviewDraftComment[]): void {
  if (typeof window === "undefined") return;
  try {
    const key = diffCommentsStorageKey(taskId);
    if (comments.length === 0) {
      window.sessionStorage.removeItem(key);
    } else {
      window.sessionStorage.setItem(key, JSON.stringify(comments));
    }
  } catch {
    // Storage unavailable.
  }
}

function readViewedMap(taskId: string): Record<string, string> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.sessionStorage.getItem(diffViewedStorageKey(taskId));
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, string> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === "string") out[key] = value;
    }
    return out;
  } catch {
    return {};
  }
}

function writeViewedMap(taskId: string, map: Record<string, string>): void {
  if (typeof window === "undefined") return;
  try {
    const key = diffViewedStorageKey(taskId);
    if (Object.keys(map).length === 0) {
      window.sessionStorage.removeItem(key);
    } else {
      window.sessionStorage.setItem(key, JSON.stringify(map));
    }
  } catch {
    // Storage unavailable (private mode / quota exceeded): keep in-memory state only.
  }
}

function findNextUnviewedPath(
  files: TaskDiffFile[],
  currentPath: string,
  viewedMap: Record<string, string>,
): string | null {
  if (files.length === 0) return null;
  const currentIdx = files.findIndex((f) => f.path === currentPath);
  const start = currentIdx >= 0 ? currentIdx + 1 : 0;
  for (let offset = 0; offset < files.length; offset += 1) {
    const candidate = files[(start + offset) % files.length];
    if (viewedMap[candidate.path] !== diffFileSignature(candidate)) {
      return candidate.path;
    }
  }
  return null;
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

export function formatReviewFeedback(
  comments: ReviewDraftComment[],
  locale: "zh" | "en" = "zh",
): string {
  const isZh = locale === "zh";
  const items = comments.map((c, idx) => {
    const loc = c.side === "old" ? (isZh ? `旧行 L${c.line}` : `old L${c.line}`) : `L${c.line}`;
    const snippet = c.codeLine.trim();
    return `${idx + 1}. \`${c.path}\` (${loc}):\n${snippet ? `   > \`${snippet}\`\n` : ""}   ${c.body.trim()}`;
  });
  return isZh
    ? `请根据以下行级代码评审意见修改并重新验证：\n\n${items.join("\n\n")}`
    : `Please address the following line-level code review comments and re-verify:\n\n${items.join("\n\n")}`;
}

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  added: { label: "A", cls: "text-success" },
  untracked: { label: "U", cls: "text-success" },
  modified: { label: "M", cls: "text-warning" },
  deleted: { label: "D", cls: "text-destructive" },
  renamed: { label: "R", cls: "text-primary" },
};

export { WorktreeLiveDiffViewer, type WorktreeLiveDiffSummary };

export function WorkDiffViewer({
  taskId,
  worktreeKey,
  sessionKey,
  dispatchId,
  initialPath,
  dispatchMode = "planner",
  onSentToAgent,
  onWorktreeSummaryChange,
}: {
  taskId: string;
  worktreeKey?: string | null;
  sessionKey?: string | null;
  dispatchId?: string | null;
  initialPath?: string | null;
  dispatchMode?: "task" | "planner";
  onSentToAgent?: () => void;
  onWorktreeSummaryChange?: (summary: WorktreeLiveDiffSummary) => void;
}) {
  const [worktreeDisabled, setWorktreeDisabled] = useState(false);

  useEffect(() => {
    setWorktreeDisabled(false);
  }, [worktreeKey]);

  if (worktreeKey && !worktreeDisabled) {
    return (
      <WorktreeLiveDiffViewer
        worktreeKey={worktreeKey}
        taskId={taskId}
        sessionKey={sessionKey}
        dispatchId={dispatchId}
        initialPath={initialPath}
        onSummaryChange={onWorktreeSummaryChange}
        onFeatureDisabled={taskId ? () => setWorktreeDisabled(true) : undefined}
      />
    );
  }

  return (
    <TaskDiffViewerInner
      taskId={taskId}
      initialPath={initialPath}
      dispatchMode={dispatchMode}
      onSentToAgent={onSentToAgent}
    />
  );
}

function TaskDiffViewerInner({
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
  const { isZh, tx } = useWorkLocale();
  const [data, setData] = useState<TaskDiffResponse | null>(() => readDiffSwrCache(taskId));
  const [loading, setLoading] = useState<boolean>(() => !readDiffSwrCache(taskId));
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [viewMode, setViewMode] = useState<"unified" | "split">("unified");
  const [fileScope, setFileScope] = useState<"all" | "single">(() => (initialPath ? "single" : "all"));
  const [fileFilter, setFileFilter] = useState("");
  const [selectedPath, setSelectedPath] = useState<string>(initialPath || "");
  const [activeAnchor, setActiveAnchor] = useState<ReviewDraftAnchor | null>(() => {
    const restored = readPersistedAnchor(taskId);
    if (!restored) return null;
    return readLineDraft(taskId, restored.path, restored.side, restored.line) ? restored : null;
  });
  const [draftBody, setDraftBody] = useState<string>(() => {
    const restored = readPersistedAnchor(taskId);
    return restored ? readLineDraft(taskId, restored.path, restored.side, restored.line) : "";
  });
  const [comments, setComments] = useState<ReviewDraftComment[]>(() => readPersistedComments(taskId));
  const [sendingMode, setSendingMode] = useState<"chat" | "steer" | null>(null);
  const [sendError, setSendError] = useState("");
  const [sendStatus, setSendStatus] = useState("");
  const [viewedMap, setViewedMap] = useState<Record<string, string>>(() => readViewedMap(taskId));
  const scrollerRef = useRef<HTMLDivElement>(null);
  const jumpBarRef = useRef<HTMLDivElement>(null);

  const sending = sendingMode !== null;

  const commitComments = useCallback(
    (updater: ReviewDraftComment[] | ((prev: ReviewDraftComment[]) => ReviewDraftComment[])) => {
      setComments((prev) => {
        const next = typeof updater === "function" ? updater(prev) : updater;
        writePersistedComments(taskId, next);
        return next;
      });
    },
    [taskId],
  );

  const updateDraftBody = useCallback(
    (nextBody: string) => {
      setDraftBody(nextBody);
      if (activeAnchor) {
        writeLineDraft(taskId, activeAnchor.path, activeAnchor.side, activeAnchor.line, nextBody);
        writePersistedAnchor(taskId, nextBody.trim() ? activeAnchor : null);
      }
    },
    [activeAnchor, taskId],
  );

  // Explicit Cancel discards the unsent line draft from sessionStorage.
  const cancelActiveAnchor = useCallback(() => {
    if (activeAnchor) {
      writeLineDraft(taskId, activeAnchor.path, activeAnchor.side, activeAnchor.line, "");
    }
    writePersistedAnchor(taskId, null);
    setDraftBody("");
    setActiveAnchor(null);
  }, [activeAnchor, taskId]);

  // Escape closes the inline editor safely without erasing the persisted line draft.
  const closeAnchorPreserveDraft = useCallback(() => {
    writePersistedAnchor(taskId, null);
    setActiveAnchor(null);
  }, [taskId]);

  // Restore per-task SWR cache, viewed map, staged comments, and in-progress line draft on taskId change.
  useEffect(() => {
    const cached = readDiffSwrCache(taskId);
    setData(cached);
    setLoading(!cached);
    setError("");
    setFileFilter("");
    setViewedMap(readViewedMap(taskId));
    setComments(readPersistedComments(taskId));
    const restoredAnchor = readPersistedAnchor(taskId);
    const restoredDraft = restoredAnchor
      ? readLineDraft(taskId, restoredAnchor.path, restoredAnchor.side, restoredAnchor.line)
      : "";
    if (restoredAnchor && restoredDraft) {
      setActiveAnchor(restoredAnchor);
      setDraftBody(restoredDraft);
    } else {
      setActiveAnchor(null);
      setDraftBody("");
    }
    if (scrollerRef.current) {
      scrollerRef.current.scrollTop = 0;
    }
    setSendError("");
    setSendStatus("");
  }, [taskId]);

  useEffect(() => {
    if (initialPath) {
      setSelectedPath(initialPath);
      setFileScope("single");
    }
  }, [initialPath]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    const hasCached = Boolean(readDiffSwrCache(taskId));
    setLoading(!hasCached);
    setError("");
    callV1<TaskDiffResponse>("/api/v1/tasks/diff", { task_id: taskId, context_lines: 3 }, { signal: ctrl.signal })
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if ("status" in res) throw new V1Error(202, "unavailable", res.impact);
        writeDiffSwrCache(taskId, res);
        setData(res);
        setLoading(false);
        if (res.kind === "ok") {
          setViewedMap((prev) => {
            let changed = false;
            const next: Record<string, string> = { ...prev };
            for (const file of res.files) {
              const storedSig = next[file.path];
              if (storedSig !== undefined && storedSig !== diffFileSignature(file)) {
                delete next[file.path];
                changed = true;
              }
            }
            if (changed) {
              writeViewedMap(taskId, next);
              return next;
            }
            return prev;
          });
          if (res.files.length > 0) {
            setSelectedPath((prev) => (prev && res.files.some((f) => f.path === prev) ? prev : res.files[0].path));
          }
        }
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setError(
          isMissingOperation(err)
            ? tx("当前服务器版本暂不支持内置 Diff 查看（tasks.diff）。", "This server does not support built-in diff viewing (tasks.diff).")
            : errorText(err),
        );
        setLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, revision, tx]);

  const files = data?.kind === "ok" ? data.files : [];
  const activeFile = files.find((f) => f.path === selectedPath) ?? files[0] ?? null;

  const filteredFiles = useMemo(() => {
    const q = fileFilter.trim().toLowerCase();
    if (!q) return files;
    return files.filter((f) => f.path.toLowerCase().includes(q) || (f.old_path?.toLowerCase().includes(q) ?? false));
  }, [files, fileFilter]);

  const visibleFiles = useMemo(() => {
    if (fileScope === "single") {
      return activeFile ? [activeFile] : [];
    }
    return filteredFiles;
  }, [fileScope, activeFile, filteredFiles]);

  const parsedByPath = useMemo(() => {
    const map = new Map<string, { lines: DiffLine[]; splitRows: SplitDiffRow[] }>();
    for (const file of visibleFiles) {
      const lines = parseUnifiedPatch(file.patch);
      map.set(file.path, {
        lines,
        splitRows: viewMode === "split" ? buildSplitRows(lines) : [],
      });
    }
    return map;
  }, [visibleFiles, viewMode]);

  const totalAdds = files.reduce((sum, f) => sum + f.additions, 0);
  const totalDels = files.reduce((sum, f) => sum + f.deletions, 0);

  const isFileViewed = useCallback(
    (file: TaskDiffFile) => viewedMap[file.path] === diffFileSignature(file),
    [viewedMap],
  );
  const viewedCount = useMemo(
    () => files.reduce((count, file) => count + (isFileViewed(file) ? 1 : 0), 0),
    [files, isFileViewed],
  );
  const unviewedCount = files.length - viewedCount;

  const scrollToFileSection = useCallback((filePath: string) => {
    const root = scrollerRef.current;
    if (!root) return;
    const sections = root.querySelectorAll<HTMLElement>("[data-diff-file-section]");
    for (const section of sections) {
      if (section.dataset.diffFileSection === filePath) {
        if (typeof section.scrollIntoView === "function") {
          section.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        break;
      }
    }
  }, []);

  const toggleFileViewed = useCallback(
    (file: TaskDiffFile, checked: boolean) => {
      const nextMap: Record<string, string> = { ...viewedMap };
      if (checked) {
        nextMap[file.path] = diffFileSignature(file);
      } else {
        delete nextMap[file.path];
      }
      setViewedMap(nextMap);
      writeViewedMap(taskId, nextMap);

      if (checked) {
        const nextPath = findNextUnviewedPath(files, file.path, nextMap);
        if (nextPath && nextPath !== file.path) {
          setSelectedPath(nextPath);
          if (fileScope === "all") {
            scrollToFileSection(nextPath);
          }
        }
      }
    },
    [fileScope, files, scrollToFileSection, taskId, viewedMap],
  );

  const jumpToNextUnviewed = useCallback(() => {
    const nextPath = findNextUnviewedPath(files, activeFile?.path ?? "", viewedMap);
    if (nextPath) {
      setSelectedPath(nextPath);
      if (fileScope === "all") {
        scrollToFileSection(nextPath);
      }
    }
  }, [activeFile?.path, fileScope, files, scrollToFileSection, viewedMap]);

  const showJumpBar = fileScope === "all" && files.length > 1;
  useEffect(() => {
    const scroller = scrollerRef.current;
    const bar = jumpBarRef.current;
    if (!scroller) return;
    if (!showJumpBar || !bar) {
      scroller.style.removeProperty("--diff-jump-bar-h");
      return;
    }
    const syncHeight = () => {
      const h = Math.ceil(bar.getBoundingClientRect().height);
      if (h > 0) {
        scroller.style.setProperty("--diff-jump-bar-h", `${h}px`);
      }
    };
    syncHeight();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(syncHeight);
    observer.observe(bar);
    return () => observer.disconnect();
  }, [showJumpBar, files.length]);

  const saveComment = useCallback(() => {
    if (!activeAnchor || !draftBody.trim()) return;
    commitComments((prev) => [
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
    writeLineDraft(taskId, activeAnchor.path, activeAnchor.side, activeAnchor.line, "");
    writePersistedAnchor(taskId, null);
    setDraftBody("");
    setActiveAnchor(null);
    setSendError("");
    setSendStatus("");
  }, [activeAnchor, commitComments, draftBody, taskId]);

  const dispatchComments = async (strategy: "chat" | "steer" = "chat") => {
    if (comments.length === 0 || sending) return;
    setSendingMode(strategy);
    setSendError("");
    setSendStatus("");
    try {
      const text = formatReviewFeedback(comments, isZh ? "zh" : "en");
      const target = dispatchMode === "task"
        ? { kind: "task" as const, task_id: taskId }
        : { kind: "planner" as const, task_id: taskId };
      const sessionId = dispatchMode === "task" ? `task-chat:${taskId}` : `planner-${taskId}`;

      if (strategy === "steer") {
        try {
          await sendChat(text, sessionId, randomId(), target, { delivery: "steer" });
          commitComments([]);
          setSendStatus(tx(
            "已通过中段纠偏发送评审意见，运行中智能体将立即处理。",
            "Review sent via mid-turn steer to the running agent.",
          ));
          onSentToAgent?.();
          return;
        } catch {
          // Task is idle or steer delivery is unavailable: gracefully fall back to standard chat send.
          await sendChat(text, sessionId, randomId(), target);
          commitComments([]);
          setSendStatus(tx(
            "当前任务空闲或纠偏通道不可用，已回退为常规对话发送。",
            "Task idle or steer unavailable; sent via regular chat instead.",
          ));
          onSentToAgent?.();
          return;
        }
      }

      await sendChat(text, sessionId, randomId(), target);
      commitComments([]);
      setSendStatus(tx("已发送评审意见给智能体。", "Review comments sent to agent."));
      onSentToAgent?.();
    } catch (err) {
      setSendError(errorText(err));
    } finally {
      setSendingMode(null);
    }
  };

  const openAnchorForLine = (file: TaskDiffFile, line: DiffLine) => {
    if (line.kind === "hunk") return;
    const side: "new" | "old" = line.newLine !== null ? "new" : "old";
    const lineNo = side === "new" ? (line.newLine ?? 1) : (line.oldLine ?? 1);
    const nextAnchor: ReviewDraftAnchor = { path: file.path, line: lineNo, side, codeLine: line.text };
    const restoredDraft = readLineDraft(taskId, file.path, side, lineNo);
    setActiveAnchor(nextAnchor);
    setDraftBody(restoredDraft);
    writePersistedAnchor(taskId, restoredDraft.trim() ? nextAnchor : null);
  };

  const handleDraftTextareaKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      saveComment();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closeAnchorPreserveDraft();
    }
  };

  const commentsForLine = (path: string, lineNo: number | null, side: "new" | "old") =>
    lineNo === null ? [] : comments.filter((c) => c.path === path && c.line === lineNo && c.side === side);

  return (
    <section
      aria-label={tx("代码改动查看器", "Code diff viewer")}
      data-diff-viewer=""
      data-diff-scope={fileScope}
      className="flex h-full min-h-0 flex-1 flex-col"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-4 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-2.5">
          <span className="font-medium text-foreground">
            {data?.scope === "task_branch"
              ? tx("任务分支改动", "Task branch diff")
              : tx("工作区改动", "Working tree diff")}
          </span>
          {files.length > 0 && (
            <span className="font-mono text-muted-foreground">
              {tx(`${files.length} 个文件`, `${files.length} files`)} · <span className="text-success">+{totalAdds}</span>{" "}
              <span className="text-destructive">-{totalDels}</span>
            </span>
          )}
          {files.length > 0 && (
            <span
              data-testid="diff-viewed-progress"
              className={cn(
                "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-[11px]",
                unviewedCount === 0
                  ? "border-success/35 bg-success/10 text-success"
                  : "border-border bg-background/70 text-muted-foreground",
              )}
            >
              <Check className="h-3 w-3" aria-hidden="true" />
              {tx(`已审阅 ${viewedCount} / ${files.length}`, `Viewed ${viewedCount} / ${files.length}`)}
            </span>
          )}
          {unviewedCount > 0 && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={jumpToNextUnviewed}
              className="h-6 px-2 text-[11px]"
            >
              {tx("下一未阅", "Next unviewed")}
            </Button>
          )}
          {data?.truncated && (
            <span className="rounded bg-warning/15 px-1.5 py-0.5 text-warning">
              {tx("内容已截断", "Truncated")}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {files.length > 1 && (
            <div role="group" aria-label={tx("文件展示方式", "File layout mode")} className="inline-flex rounded-md border border-border bg-background/70 p-0.5">
              <button
                type="button"
                aria-pressed={fileScope === "all"}
                onClick={() => setFileScope("all")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                  fileScope === "all" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
                )}
              >
                <Files className="h-3 w-3" aria-hidden="true" />
                {tx("连续全部", "All files")}
              </button>
              <button
                type="button"
                aria-pressed={fileScope === "single"}
                onClick={() => setFileScope("single")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                  fileScope === "single" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
                )}
              >
                <FileCode2 className="h-3 w-3" aria-hidden="true" />
                {tx("单文件", "Single")}
              </button>
            </div>
          )}
          <div role="group" aria-label={tx("Diff 视图模式", "Diff view mode")} className="inline-flex rounded-md border border-border bg-background/70 p-0.5">
            <button
              type="button"
              data-diff-view-mode="unified"
              aria-pressed={viewMode === "unified"}
              onClick={() => setViewMode("unified")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                viewMode === "unified" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Rows2 className="h-3 w-3" aria-hidden="true" />
              {tx("合并", "Unified")}
            </button>
            <button
              type="button"
              data-diff-view-mode="split"
              aria-pressed={viewMode === "split"}
              onClick={() => setViewMode("split")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs transition-colors",
                viewMode === "split" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Columns2 className="h-3 w-3" aria-hidden="true" />
              {tx("分栏", "Split")}
            </button>
          </div>
          <Button type="button" variant="ghost" size="sm" disabled={loading} onClick={() => setRevision((n) => n + 1)} className="h-7 px-2 text-xs">
            <RefreshCw className={cn("mr-1 h-3 w-3", loading && "animate-spin")} aria-hidden="true" />
            {tx("刷新", "Refresh")}
          </Button>
        </div>
      </div>

      {loading && !data ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">{tx("正在读取代码改动…", "Loading code diff…")}</p>
      ) : error && !data ? (
        <div role="alert" className="space-y-2 p-4 text-sm text-destructive">
          <p>{error}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => setRevision((n) => n + 1)}>
            {tx("重试", "Retry")}
          </Button>
        </div>
      ) : data?.kind === "unavailable" ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">
          {tx(`当前工作目录暂无法展示 Git Diff（${data.reason ?? "unavailable"}）。`, `Git diff is unavailable for this workspace (${data.reason ?? "unavailable"}).`)}
        </p>
      ) : files.length === 0 ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">{tx("当前没有检测到代码改动。", "No code changes detected.")}</p>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          <aside aria-label={tx("改动文件列表", "Changed files")} className="max-h-40 shrink-0 overflow-y-auto border-b border-border/80 bg-muted/15 p-2 md:max-h-none md:w-60 md:border-b-0 md:border-r">
            {files.length > 1 && (
              <button
                type="button"
                data-diff-scope-all=""
                aria-pressed={fileScope === "all"}
                onClick={() => {
                  setFileScope("all");
                  setFileFilter("");
                }}
                className={cn(
                  "mb-1 flex w-full items-center justify-between gap-1.5 rounded-md px-2 py-1.5 text-left text-xs transition-colors",
                  fileScope === "all"
                    ? "bg-primary/12 font-medium text-foreground"
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <span className="inline-flex items-center gap-1.5 truncate">
                  <Files className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
                  <span>{tx("全部改动文件", "All changed files")}</span>
                </span>
                <span className="shrink-0 font-mono text-[10px] text-muted-foreground">{files.length}</span>
              </button>
            )}
            <ul className="space-y-0.5">
              {files.map((file) => {
                const badge = STATUS_BADGE[file.status] ?? { label: "M", cls: "text-muted-foreground" };
                const fileCommentCount = comments.filter((c) => c.path === file.path).length;
                const active = fileScope === "single" && activeFile?.path === file.path;
                const viewed = isFileViewed(file);
                return (
                  <li key={file.path}>
                    <button
                      type="button"
                      data-viewed={viewed ? "true" : "false"}
                      onClick={() => {
                        setSelectedPath(file.path);
                        setFileScope("single");
                      }}
                      className={cn(
                        "flex w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-left text-xs transition-colors",
                        active ? "bg-primary/12 font-medium text-foreground" : "text-muted-foreground hover:bg-accent hover:text-foreground",
                        viewed && !active && "opacity-70",
                      )}
                    >
                      <span className={cn("w-3 shrink-0 font-mono font-semibold", badge.cls)}>{badge.label}</span>
                      <span className="min-w-0 flex-1 truncate font-mono" title={file.path}>{file.path}</span>
                      {viewed && (
                        <span className="inline-flex shrink-0 items-center text-success" title={tx("已阅", "Viewed")}>
                          <Check className="h-3 w-3" aria-hidden="true" />
                          <span className="sr-only">{tx("已阅", "Viewed")}</span>
                        </span>
                      )}
                      {fileCommentCount > 0 && (
                        <span className="shrink-0 rounded-full bg-primary/15 px-1.5 text-[10px] text-primary">
                          {fileCommentCount}
                        </span>
                      )}
                      <span className="shrink-0 font-mono text-[10px]">
                        {file.additions > 0 && <span className="text-success">+{file.additions}</span>}
                        {file.deletions > 0 && <span className="ml-0.5 text-destructive">-{file.deletions}</span>}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </aside>

          <div ref={scrollerRef} className="min-h-0 flex-1 overflow-auto">
            {error && data && (
              <div role="alert" className="flex items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-3 py-1.5 text-xs text-destructive">
                <span>{tx("后台刷新失败，当前展示缓存内容：", "Background refresh failed; showing cached diff: ")}{error}</span>
                <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => setRevision((n) => n + 1)}>
                  {tx("重试", "Retry")}
                </Button>
              </div>
            )}

            {showJumpBar && (
              <div
                ref={jumpBarRef}
                data-diff-jump-bar=""
                className="sticky top-0 z-20 flex flex-wrap items-center gap-2 border-b border-border/80 bg-background/95 px-3 py-1.5 text-xs backdrop-blur"
              >
                <div className="relative flex min-w-[10rem] max-w-xs flex-1 items-center">
                  <Search className="pointer-events-none absolute left-2 h-3 w-3 text-muted-foreground" aria-hidden="true" />
                  <input
                    type="text"
                    value={fileFilter}
                    onChange={(e) => setFileFilter(e.target.value)}
                    placeholder={tx("筛选或跳转文件…", "Filter or jump to file…")}
                    aria-label={tx("筛选改动文件", "Filter changed files")}
                    className="min-h-7 w-full rounded-md border border-input bg-card/70 py-1 pl-6 pr-6 text-[11px] text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring pointer-coarse:min-h-10"
                  />
                  {fileFilter && (
                    <button
                      type="button"
                      aria-label={tx("清除文件筛选", "Clear file filter")}
                      onClick={() => setFileFilter("")}
                      className="absolute right-1.5 text-muted-foreground hover:text-foreground"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  )}
                </div>
                <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto [scrollbar-width:none]">
                  {filteredFiles.map((file) => {
                    const shortName = file.path.split("/").pop() || file.path;
                    return (
                      <button
                        key={file.path}
                        type="button"
                        onClick={() => {
                          setSelectedPath(file.path);
                          scrollToFileSection(file.path);
                        }}
                        title={file.path}
                        className="shrink-0 rounded border border-border/70 bg-card/70 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground"
                      >
                        {shortName}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {visibleFiles.length === 0 ? (
              <p role="status" className="p-4 text-xs text-muted-foreground">
                {tx("没有匹配当前筛选条件的文件。", "No changed files match the current filter.")}
              </p>
            ) : (
              visibleFiles.map((file) => {
                const parsed = parsedByPath.get(file.path);
                const fileLines = parsed?.lines ?? [];
                const fileSplitRows = parsed?.splitRows ?? [];
                const fileViewed = isFileViewed(file);

                return (
                  <div
                    key={file.path}
                    data-diff-file-section={file.path}
                    style={showJumpBar ? { scrollMarginTop: "var(--diff-jump-bar-h, 36px)" } : undefined}
                    className="min-w-0 border-b border-border/70 last:border-b-0"
                  >
                    <div
                      style={showJumpBar ? { top: "var(--diff-jump-bar-h, 36px)" } : undefined}
                      className={cn(
                        "sticky z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/95 px-3 py-1.5 font-mono text-xs backdrop-blur",
                        !showJumpBar && "top-0",
                      )}
                    >
                      <div className="flex min-w-0 items-center gap-1.5">
                        <FileCode2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                        <span className="truncate">{file.old_path ? `${file.old_path} → ${file.path}` : file.path}</span>
                        <span className="shrink-0 text-[10px]">
                          {file.additions > 0 && <span className="text-success">+{file.additions}</span>}
                          {file.deletions > 0 && <span className="ml-1 text-destructive">-{file.deletions}</span>}
                        </span>
                      </div>
                      <div className="flex shrink-0 items-center gap-2.5">
                        <span className="hidden text-[11px] font-sans text-muted-foreground sm:inline">
                          {tx("点击行号旁「+」添加行级评审意见", "Click \"+\" next to a line to add a review comment")}
                        </span>
                        <label className="inline-flex cursor-pointer select-none items-center gap-1.5 rounded-md border border-border/70 bg-background/80 px-2 py-0.5 font-sans text-[11px] text-foreground transition-colors hover:bg-accent/60">
                          <input
                            type="checkbox"
                            data-diff-file-viewed={file.path}
                            checked={fileViewed}
                            onChange={(e) => toggleFileViewed(file, e.target.checked)}
                            className="h-3.5 w-3.5 accent-primary"
                          />
                          <span>{tx("已阅", "Viewed")}</span>
                        </label>
                      </div>
                    </div>

                    {file.binary ? (
                      <p className="p-4 text-xs text-muted-foreground">{tx("二进制文件，不展示文本 Diff。", "Binary file; text diff unavailable.")}</p>
                    ) : fileLines.length === 0 ? (
                      <p className="p-4 text-xs text-muted-foreground">{tx("该文件无文本行级变更。", "No line-level text changes in this file.")}</p>
                    ) : viewMode === "unified" ? (
                      <div className="font-mono text-xs leading-5">
                        {fileLines.map((line) => {
                          const side: "new" | "old" = line.newLine !== null ? "new" : "old";
                          const lineNo = side === "new" ? line.newLine : line.oldLine;
                          const isAnchored =
                            activeAnchor !== null
                            && activeAnchor.path === file.path
                            && activeAnchor.line === lineNo
                            && activeAnchor.side === side;
                          const lineComments = commentsForLine(file.path, lineNo, side);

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
                                  aria-label={tx(`在 ${file.path} 第 ${lineNo} 行添加评审意见`, `Add review comment on ${file.path} line ${lineNo}`)}
                                  title={tx("添加行级评审意见", "Add line review comment")}
                                  onClick={() => openAnchorForLine(file, line)}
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
                                    aria-label={tx("删除评审意见", "Delete review comment")}
                                    onClick={() => commitComments((prev) => prev.filter((c) => c.id !== comment.id))}
                                    className="shrink-0 text-muted-foreground hover:text-destructive"
                                  >
                                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                                  </button>
                                </div>
                              ))}

                              {isAnchored && (
                                <div className="mx-8 my-2 space-y-2 rounded-lg border border-border bg-card p-3 font-sans shadow-sm">
                                  <div className="text-[11px] text-muted-foreground">
                                    {tx("行级评审意见", "Line review comment")} · {file.path}:{activeAnchor.line}
                                  </div>
                                  <textarea
                                    rows={2}
                                    value={draftBody}
                                    onChange={(e) => updateDraftBody(e.target.value)}
                                    onKeyDown={handleDraftTextareaKeyDown}
                                    placeholder={tx("输入修改建议（⌘Enter 保存）…", "Enter review suggestion (⌘Enter to save)…")}
                                    aria-label={tx("输入行级评审意见", "Enter line review comment")}
                                    className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                                    autoFocus
                                  />
                                  <div className="flex justify-end gap-1.5">
                                    <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" onClick={cancelActiveAnchor}>
                                      {tx("取消", "Cancel")}
                                    </Button>
                                    <Button type="button" size="sm" className="h-7 text-xs" disabled={!draftBody.trim()} onClick={saveComment}>
                                      {tx("保存意见", "Save comment")}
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
                        {fileSplitRows.map((row) => {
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
                                    aria-label={tx(`在 ${file.path} 第 ${row.right.newLine} 行添加评审意见`, `Add review comment on ${file.path} line ${row.right.newLine}`)}
                                    onClick={() => row.right && openAnchorForLine(file, row.right)}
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
                        {activeAnchor && activeAnchor.path === file.path && (
                          <div className="m-3 space-y-2 rounded-lg border border-border bg-card p-3 font-sans shadow-sm">
                            <div className="text-[11px] text-muted-foreground">
                              {tx("行级评审意见", "Line review comment")} · {file.path}:{activeAnchor.line}
                            </div>
                            <textarea
                              rows={2}
                              value={draftBody}
                              onChange={(e) => updateDraftBody(e.target.value)}
                              onKeyDown={handleDraftTextareaKeyDown}
                              placeholder={tx("输入修改建议（⌘Enter 保存）…", "Enter review suggestion (⌘Enter to save)…")}
                              aria-label={tx("输入行级评审意见", "Enter line review comment")}
                              className="w-full resize-none rounded-md border border-input bg-background px-2.5 py-1.5 text-xs outline-none focus:ring-1 focus:ring-ring"
                              autoFocus
                            />
                            <div className="flex justify-end gap-1.5">
                              <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" onClick={cancelActiveAnchor}>
                                {tx("取消", "Cancel")}
                              </Button>
                              <Button type="button" size="sm" className="h-7 text-xs" disabled={!draftBody.trim()} onClick={saveComment}>
                                {tx("保存意见", "Save comment")}
                              </Button>
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {sendStatus && comments.length === 0 && (
        <div role="status" className="flex items-center justify-between gap-2 border-t border-border bg-muted/20 px-4 py-2 text-xs text-muted-foreground">
          <span>{sendStatus}</span>
          <button
            type="button"
            onClick={() => setSendStatus("")}
            className="shrink-0 text-xs text-muted-foreground hover:text-foreground"
          >
            {tx("关闭", "Dismiss")}
          </button>
        </div>
      )}

      {comments.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border bg-card px-4 py-2.5 text-xs">
          <div className="space-y-0.5">
            <span className="font-medium text-foreground">
              {tx(`已暂存 ${comments.length} 条行级评审意见`, `${comments.length} line review comment${comments.length > 1 ? "s" : ""} staged`)}
            </span>
            {sendError && <p role="alert" className="text-destructive">{sendError}</p>}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" variant="ghost" size="sm" disabled={sending} onClick={() => commitComments([])}>
              {tx("清空", "Clear")}
            </Button>
            <Button type="button" variant="outline" size="sm" disabled={sending} onClick={() => void dispatchComments("steer")}>
              <Zap className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              {sendingMode === "steer" ? tx("纠偏发送中…", "Steering…") : tx("发送并纠偏", "Send & Steer")}
            </Button>
            <Button type="button" size="sm" disabled={sending} onClick={() => void dispatchComments("chat")}>
              <Send className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              {sendingMode === "chat" ? tx("发送中…", "Sending…") : tx("发送给智能体修改", "Send to agent")}
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
