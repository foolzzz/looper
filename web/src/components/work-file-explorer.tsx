import { useCallback, useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from "react";
import {
  AlertTriangle,
  AtSign,
  Check,
  ChevronDown,
  ChevronRight,
  Code2,
  Download,
  Eye,
  FileCode2,
  FileDiff,
  FileImage,
  FileText,
  Folder,
  FolderOpen,
  Loader2,
  Paperclip,
  Pencil,
  RefreshCw,
  Save,
  Search,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Button } from "@/components/ui/button";
import {
  fetchTaskFileRead,
  fetchTaskFilesList,
  writeTaskFile,
  type TaskFileEntry,
  type TaskFileReadResponse,
  type TaskFileTreeResponse,
} from "@/lib/api";
import {
  fetchProjectFileRead,
  fetchProjectFilesList,
  writeProjectFile,
  type ProjectFileReadResponse,
  type ProjectFileTreeResponse,
} from "@/lib/api-session-relay";
import {
  deleteTaskAttachment,
  downloadTaskAttachment,
  fetchTaskAttachments,
  formatAttachmentTypeLabel,
  getCachedAttachmentPreview,
  isImageAttachment,
  notifyTaskAttachmentsChanged,
  readFileToBase64,
  rememberAttachmentPreview,
  subscribeTaskAttachmentsChanged,
  TASK_ATTACHMENT_MAX_BYTES,
  TASK_ATTACHMENT_PREVIEW_MAX_BYTES,
  uploadTaskAttachment,
  type TaskAttachmentRecord,
} from "@/lib/api-task-attachments";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn, formatBytes } from "@/lib/utils";
import { V1Error } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

export const FILE_PATH_DRAG_MIME = "application/x-looper-file-path";
export const WORK_FILE_TABS_LRU_KEY = "looper.work.file_tabs.lru.v1";
export const WORK_FILE_TABS_LRU_MAX = 30;
const MAX_OPEN_TABS_PER_CONTEXT = 24;

export interface PersistedFileTabsState {
  openTabs: string[];
  activePath: string | null;
}

interface FileTabsLruEntry {
  key: string;
  state: PersistedFileTabsState;
}

function normalizeFileTabsContextKey(contextKey: string): string {
  const trimmed = contextKey.trim();
  if (!trimmed) return "";
  if (/^(task|project|manager|workspace):/.test(trimmed)) return trimmed;
  return `task:${trimmed}`;
}

function sanitizeFileTabsState(raw: unknown): PersistedFileTabsState {
  if (!raw || typeof raw !== "object") return { openTabs: [], activePath: null };
  const parsed = raw as { openTabs?: unknown; activePath?: unknown };
  const openTabs: string[] = [];
  const seen = new Set<string>();
  if (Array.isArray(parsed.openTabs)) {
    for (const item of parsed.openTabs) {
      if (typeof item !== "string") continue;
      const cleaned = item.trim();
      if (!cleaned || seen.has(cleaned)) continue;
      seen.add(cleaned);
      openTabs.push(cleaned);
      if (openTabs.length >= MAX_OPEN_TABS_PER_CONTEXT) break;
    }
  }
  const activeCandidate = typeof parsed.activePath === "string" ? parsed.activePath.trim() : "";
  const activePath = activeCandidate && openTabs.includes(activeCandidate)
    ? activeCandidate
    : (openTabs[0] ?? null);
  return { openTabs, activePath };
}

function readFileTabsLru(): FileTabsLruEntry[] {
  try {
    const raw = window.localStorage.getItem(WORK_FILE_TABS_LRU_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    const out: FileTabsLruEntry[] = [];
    const seen = new Set<string>();
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const rec = item as { key?: unknown; state?: unknown };
      if (typeof rec.key !== "string" || !rec.key.trim() || seen.has(rec.key)) continue;
      seen.add(rec.key);
      out.push({ key: rec.key, state: sanitizeFileTabsState(rec.state) });
      if (out.length >= WORK_FILE_TABS_LRU_MAX) break;
    }
    return out;
  } catch {
    return [];
  }
}

function writeFileTabsLru(entries: FileTabsLruEntry[]): void {
  try {
    window.localStorage.setItem(
      WORK_FILE_TABS_LRU_KEY,
      JSON.stringify(entries.slice(0, WORK_FILE_TABS_LRU_MAX)),
    );
  } catch {
    // Ignore storage failures in private browsing or restricted environments.
  }
}

export function readOpenFileTabsState(contextKey: string): PersistedFileTabsState {
  const key = normalizeFileTabsContextKey(contextKey);
  if (!key) return { openTabs: [], activePath: null };
  const hit = readFileTabsLru().find((entry) => entry.key === key);
  return hit ? { openTabs: [...hit.state.openTabs], activePath: hit.state.activePath } : { openTabs: [], activePath: null };
}

export function writeOpenFileTabsState(
  contextKey: string,
  state: PersistedFileTabsState,
): PersistedFileTabsState {
  const key = normalizeFileTabsContextKey(contextKey);
  const next = sanitizeFileTabsState(state);
  if (!key) return next;
  const rest = readFileTabsLru().filter((entry) => entry.key !== key);
  writeFileTabsLru([{ key, state: next }, ...rest]);
  return next;
}

export function listPersistedFileTabContexts(): string[] {
  return readFileTabsLru().map((entry) => entry.key);
}

function basenameOf(filePath: string): string {
  const parts = filePath.split("/");
  return parts[parts.length - 1] || filePath;
}

export interface FileTreeNode {
  name: string;
  path: string;
  kind: "file" | "dir";
  size: number;
  children: FileTreeNode[];
}

export function buildFileTree(entries: TaskFileEntry[]): FileTreeNode[] {
  const roots: FileTreeNode[] = [];
  const byPath = new Map<string, FileTreeNode>();

  const ensureDir = (dirPath: string): FileTreeNode => {
    const existing = byPath.get(dirPath);
    if (existing) return existing;
    const parts = dirPath.split("/");
    const name = parts[parts.length - 1] || dirPath;
    const node: FileTreeNode = { name, path: dirPath, kind: "dir", size: 0, children: [] };
    byPath.set(dirPath, node);
    if (parts.length > 1) {
      const parent = ensureDir(parts.slice(0, -1).join("/"));
      parent.children.push(node);
    } else {
      roots.push(node);
    }
    return node;
  };

  for (const entry of entries) {
    if (entry.kind === "dir") {
      ensureDir(entry.path);
      continue;
    }
    if (byPath.has(entry.path)) continue;
    const parts = entry.path.split("/");
    const name = parts[parts.length - 1] || entry.path;
    const node: FileTreeNode = { name, path: entry.path, kind: "file", size: entry.size, children: [] };
    byPath.set(entry.path, node);
    if (parts.length > 1) {
      const parent = ensureDir(parts.slice(0, -1).join("/"));
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }

  const sortNodes = (nodes: FileTreeNode[]) => {
    nodes.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === "dir" ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    for (const node of nodes) {
      if (node.children.length > 0) sortNodes(node.children);
    }
  };
  sortNodes(roots);
  return roots;
}

export function filterFileTree(nodes: FileTreeNode[], rawQuery: string): FileTreeNode[] {
  const query = rawQuery.trim().toLowerCase();
  if (!query) return nodes;
  const walk = (list: FileTreeNode[]): FileTreeNode[] => {
    const out: FileTreeNode[] = [];
    for (const node of list) {
      const selfMatches = node.path.toLowerCase().includes(query);
      if (node.kind === "dir") {
        const filteredChildren = walk(node.children);
        if (selfMatches || filteredChildren.length > 0) {
          out.push({ ...node, children: selfMatches ? node.children : filteredChildren });
        }
      } else if (selfMatches) {
        out.push(node);
      }
    }
    return out;
  };
  return walk(nodes);
}

function isMarkdownPath(path: string, mimeType: string | null): boolean {
  if (mimeType === "text/markdown") return true;
  return /\.(md|markdown|mdx)$/i.test(path);
}

function isImagePath(path: string): boolean {
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(path);
}

function fileIcon(path: string) {
  if (isImagePath(path)) return FileImage;
  if (/\.(md|markdown|mdx|txt|rst)$/i.test(path)) return FileText;
  return FileCode2;
}

export interface EditorDiffLine {
  kind: "context" | "add" | "remove";
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

export function computeLineDiff(originalText: string, draftText: string): EditorDiffLine[] {
  const a = originalText.split(/\r?\n/);
  const b = draftText.split(/\r?\n/);
  const n = a.length;
  const m = b.length;

  // Bounded LCS for normal interactive edits; linear prefix/suffix diff fallback for huge files.
  if (n * m > 250_000) {
    let prefix = 0;
    while (prefix < n && prefix < m && a[prefix] === b[prefix]) prefix += 1;
    let suffix = 0;
    while (suffix < n - prefix && suffix < m - prefix && a[n - 1 - suffix] === b[m - 1 - suffix]) suffix += 1;
    const out: EditorDiffLine[] = [];
    for (let i = 0; i < prefix; i += 1) {
      out.push({ kind: "context", oldLine: i + 1, newLine: i + 1, text: a[i] });
    }
    for (let i = prefix; i < n - suffix; i += 1) {
      out.push({ kind: "remove", oldLine: i + 1, newLine: null, text: a[i] });
    }
    for (let j = prefix; j < m - suffix; j += 1) {
      out.push({ kind: "add", oldLine: null, newLine: j + 1, text: b[j] });
    }
    for (let k = 0; k < suffix; k += 1) {
      out.push({
        kind: "context",
        oldLine: n - suffix + k + 1,
        newLine: m - suffix + k + 1,
        text: a[n - suffix + k],
      });
    }
    return out;
  }

  const dp: Uint32Array[] = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      if (a[i] === b[j]) {
        dp[i][j] = dp[i + 1][j + 1] + 1;
      } else {
        dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
      }
    }
  }

  const out: EditorDiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      out.push({ kind: "context", oldLine: i + 1, newLine: j + 1, text: a[i] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ kind: "remove", oldLine: i + 1, newLine: null, text: a[i] });
      i += 1;
    } else {
      out.push({ kind: "add", oldLine: null, newLine: j + 1, text: b[j] });
      j += 1;
    }
  }
  while (i < n) {
    out.push({ kind: "remove", oldLine: i + 1, newLine: null, text: a[i] });
    i += 1;
  }
  while (j < m) {
    out.push({ kind: "add", oldLine: null, newLine: j + 1, text: b[j] });
    j += 1;
  }
  return out;
}

type ExplorerFileTreeResponse = TaskFileTreeResponse | ProjectFileTreeResponse;
type ExplorerFileReadResponse = TaskFileReadResponse | ProjectFileReadResponse;

export function WorkFileExplorer({
  taskId,
  projectId,
  contextKey,
  onReferencePath,
}: {
  taskId?: string;
  projectId?: string;
  contextKey?: string;
  onReferencePath?: (refText: string) => void;
}) {
  const { tx } = useWorkLocale();
  const isProjectMode = !taskId && Boolean(projectId);
  const resolvedContextKey = normalizeFileTabsContextKey(
    contextKey ?? (isProjectMode ? `project:${projectId ?? ""}` : `task:${taskId ?? ""}`),
  );
  const initialTabs = useMemo(() => readOpenFileTabsState(resolvedContextKey), [resolvedContextKey]);

  const [treeData, setTreeData] = useState<ExplorerFileTreeResponse | null>(null);
  const [treeLoading, setTreeLoading] = useState(true);
  const [treeError, setTreeError] = useState("");
  const [revision, setRevision] = useState(0);
  const [filter, setFilter] = useState("");
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [openTabs, setOpenTabs] = useState<string[]>(() => initialTabs.openTabs);
  const [selectedPath, setSelectedPath] = useState<string>(() => initialTabs.activePath ?? "");
  const [restoredPendingValidation, setRestoredPendingValidation] = useState<boolean>(() => initialTabs.openTabs.length > 0);
  const [fileData, setFileData] = useState<ExplorerFileReadResponse | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [fileError, setFileError] = useState("");
  const [rawMarkdown, setRawMarkdown] = useState(false);
  const [fileRevision, setFileRevision] = useState(0);
  const [editing, setEditing] = useState(false);
  const [previewDiff, setPreviewDiff] = useState(false);
  const [draftContent, setDraftContent] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [saveNotice, setSaveNotice] = useState("");
  const [conflictInfo, setConflictInfo] = useState<{ message: string; currentSha256?: string } | null>(null);
  const [attachments, setAttachments] = useState<TaskAttachmentRecord[]>([]);
  const [attachmentsSupported, setAttachmentsSupported] = useState(() => !isProjectMode);
  const [attachmentsUnavailableReason, setAttachmentsUnavailableReason] = useState<string | null>(null);
  const [attachmentsLoading, setAttachmentsLoading] = useState(false);
  const [attachmentsError, setAttachmentsError] = useState("");
  const [attachmentsNotice, setAttachmentsNotice] = useState("");
  const [attachmentsUploading, setAttachmentsUploading] = useState(false);
  const [deletingAttachmentId, setDeletingAttachmentId] = useState<string | null>(null);
  const [downloadingAttachmentId, setDownloadingAttachmentId] = useState<string | null>(null);
  const [attachmentsRevision, setAttachmentsRevision] = useState(0);
  const [attachmentsDragging, setAttachmentsDragging] = useState(false);
  const [thumbnails, setThumbnails] = useState<Record<string, string>>({});
  const attachmentInputRef = useRef<HTMLInputElement>(null);
  const editorRef = useRef<HTMLTextAreaElement>(null);
  const gutterRef = useRef<HTMLDivElement>(null);

  const isDirty = Boolean(editing && fileData?.kind === "ok" && draftContent !== fileData.content);
  const confirmDiscardIfDirty = useCallback(() => {
    if (!isDirty) return true;
    if (typeof window === "undefined" || typeof window.confirm !== "function") return true;
    return window.confirm(
      tx(
        "当前文件有未保存的改动，确定要放弃改动并切换或关闭标签吗？",
        "You have unsaved changes in this file. Discard them and continue?",
      ),
    );
  }, [isDirty, tx]);

  const prevContextRef = useRef(resolvedContextKey);
  useEffect(() => {
    if (prevContextRef.current === resolvedContextKey) return;
    prevContextRef.current = resolvedContextKey;
    const restored = readOpenFileTabsState(resolvedContextKey);
    setOpenTabs(restored.openTabs);
    setSelectedPath(restored.activePath ?? "");
    setRestoredPendingValidation(restored.openTabs.length > 0);
    setTreeData(null);
    setFileData(null);
    setFileError("");
    setFilter("");
    setExpanded({});
    setEditing(false);
    setPreviewDiff(false);
    setDraftContent("");
    setSaveError("");
    setSaveNotice("");
    setConflictInfo(null);
    setAttachments([]);
    setAttachmentsSupported(!isProjectMode);
    setAttachmentsUnavailableReason(null);
    setAttachmentsError("");
    setAttachmentsNotice("");
    setThumbnails({});
  }, [isProjectMode, resolvedContextKey]);

  const persistTabs = useCallback((nextTabs: string[], nextActive: string | null) => {
    setOpenTabs(nextTabs);
    setSelectedPath(nextActive ?? "");
    setRestoredPendingValidation(false);
    writeOpenFileTabsState(resolvedContextKey, { openTabs: nextTabs, activePath: nextActive });
  }, [resolvedContextKey]);

  const openFileTab = useCallback((filePath: string) => {
    if (filePath !== selectedPath && !confirmDiscardIfDirty()) return;
    setOpenTabs((prev) => {
      const nextTabs = prev.includes(filePath)
        ? prev
        : [...prev, filePath].slice(-MAX_OPEN_TABS_PER_CONTEXT);
      writeOpenFileTabsState(resolvedContextKey, { openTabs: nextTabs, activePath: filePath });
      return nextTabs;
    });
    setSelectedPath(filePath);
    setRestoredPendingValidation(false);
  }, [confirmDiscardIfDirty, resolvedContextKey, selectedPath]);

  const closeFileTab = useCallback((filePath: string) => {
    if (filePath === selectedPath && !confirmDiscardIfDirty()) return;
    setOpenTabs((prev) => {
      const index = prev.indexOf(filePath);
      if (index < 0) return prev;
      const nextTabs = prev.filter((item) => item !== filePath);
      let nextActive: string | null = selectedPath || null;
      if (selectedPath === filePath) {
        nextActive = nextTabs[index - 1] ?? nextTabs[index] ?? null;
      } else if (nextActive && !nextTabs.includes(nextActive)) {
        nextActive = nextTabs[0] ?? null;
      }
      setSelectedPath(nextActive ?? "");
      setRestoredPendingValidation(false);
      writeOpenFileTabsState(resolvedContextKey, { openTabs: nextTabs, activePath: nextActive });
      return nextTabs;
    });
  }, [confirmDiscardIfDirty, resolvedContextKey, selectedPath]);

  useEffect(() => {
    setEditing(false);
    setPreviewDiff(false);
    setSaveError("");
    setSaveNotice("");
    setConflictInfo(null);
  }, [selectedPath]);

  useEffect(() => {
    if (!taskId && !projectId) {
      setTreeData(null);
      setTreeLoading(false);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    setTreeLoading(true);
    setTreeError("");
    const loadTree: Promise<ExplorerFileTreeResponse> = taskId
      ? fetchTaskFilesList(taskId, 500, ctrl.signal)
      : fetchProjectFilesList(projectId!, 500, ctrl.signal);
    loadTree
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setTreeData(res);
        setTreeLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        const opName = taskId ? "tasks.files_list" : "projects.files_list";
        setTreeError(
          isMissingOperation(err)
            ? tx(
                `当前服务器版本暂不支持工作区文件浏览（${opName}）。`,
                `This server version does not support workspace file browsing (${opName}).`,
              )
            : errorText(err),
        );
        setTreeLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, projectId, revision, tx]);

  useEffect(() => {
    if (!taskId) return;
    return subscribeTaskAttachmentsChanged(taskId, () => {
      setAttachmentsRevision((n) => n + 1);
    });
  }, [taskId]);

  useEffect(() => {
    if (!taskId) {
      setAttachmentsSupported(false);
      setAttachments([]);
      setAttachmentsLoading(false);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    setAttachmentsLoading(true);
    setAttachmentsError("");
    fetchTaskAttachments(taskId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if (!res || typeof res !== "object" || !Array.isArray(res.attachments)) {
          setAttachmentsSupported(false);
          setAttachments([]);
          setAttachmentsLoading(false);
          return;
        }
        setAttachmentsSupported(true);
        if (res.kind === "unavailable") {
          setAttachments([]);
          setAttachmentsUnavailableReason(res.reason ?? "workspace_missing");
        } else {
          setAttachments(res.attachments);
          setAttachmentsUnavailableReason(null);
        }
        setAttachmentsLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        if (isMissingOperation(err) || err instanceof TypeError) {
          setAttachmentsSupported(false);
          setAttachments([]);
        } else {
          setAttachmentsError(errorText(err));
        }
        setAttachmentsLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, revision, attachmentsRevision]);

  useEffect(() => {
    if (!taskId) return;
    const imageRecords = attachments.filter((att) => isImageAttachment(att));
    if (imageRecords.length === 0) return;
    const ctrl = new AbortController();
    let live = true;
    const cachedUpdates: Record<string, string> = {};
    const toFetch: TaskAttachmentRecord[] = [];
    for (const att of imageRecords) {
      if (thumbnails[att.attachment_id]) continue;
      const cached = getCachedAttachmentPreview(taskId, att.attachment_id);
      if (cached && cached.dataUrl.startsWith("data:image/")) {
        cachedUpdates[att.attachment_id] = cached.dataUrl;
      } else if (att.size_bytes <= TASK_ATTACHMENT_PREVIEW_MAX_BYTES) {
        toFetch.push(att);
      }
    }
    if (Object.keys(cachedUpdates).length > 0) {
      setThumbnails((prev) => ({ ...prev, ...cachedUpdates }));
    }
    for (const att of toFetch.slice(0, 12)) {
      fetchTaskFileRead(taskId, att.relative_path, TASK_ATTACHMENT_PREVIEW_MAX_BYTES, ctrl.signal)
        .then((res) => {
          if (!live || ctrl.signal.aborted) return;
          if (res.kind === "ok" && res.encoding === "base64" && res.content.startsWith("data:image/")) {
            rememberAttachmentPreview(taskId, att.attachment_id, res.content, res.mime_type || att.mime_type);
            setThumbnails((prev) => ({ ...prev, [att.attachment_id]: res.content }));
          }
        })
        .catch(() => {
          // Thumbnail fallback uses the standard image icon.
        });
    }
    return () => { live = false; ctrl.abort(); };
  }, [attachments, taskId, thumbnails]);

  const handleUploadAttachments = useCallback(async (fileList: FileList | File[]) => {
    if (!taskId) return;
    const files = [...fileList];
    if (files.length === 0 || attachmentsUploading) return;
    setAttachmentsUploading(true);
    setAttachmentsError("");
    setAttachmentsNotice("");
    let uploadedCount = 0;
    const errors: string[] = [];
    for (const file of files) {
      const filename = file.name?.trim() || `attachment-${Date.now()}.png`;
      if (file.size <= 0) {
        errors.push(tx(`空文件无法上传：${filename}`, `Cannot upload empty file: ${filename}`));
        continue;
      }
      if (file.size > TASK_ATTACHMENT_MAX_BYTES) {
        errors.push(
          tx(
            `${filename} 超过 10 MiB 上限`,
            `${filename} exceeds the 10 MiB limit`,
          ),
        );
        continue;
      }
      try {
        const contentBase64 = await readFileToBase64(file);
        const mimeType = file.type || null;
        const res = await uploadTaskAttachment(taskId, {
          filename,
          content_base64: contentBase64,
          mime_type: mimeType,
        });
        const record = res.attachment;
        const resolvedMime = record.mime_type || mimeType || "application/octet-stream";
        const dataUrl = `data:${resolvedMime};base64,${contentBase64}`;
        rememberAttachmentPreview(taskId, record.attachment_id, dataUrl, resolvedMime);
        if (isImageAttachment(record)) {
          setThumbnails((prev) => ({ ...prev, [record.attachment_id]: dataUrl }));
        }
        setAttachments((prev) => [...prev.filter((item) => item.attachment_id !== record.attachment_id), record]);
        setAttachmentsSupported(true);
        setAttachmentsUnavailableReason(null);
        uploadedCount += 1;
      } catch (err: unknown) {
        errors.push(
          isMissingOperation(err)
            ? tx("当前服务器暂不支持任务附件上传（tasks.attachment_upload）。", "This server version does not support task attachment upload (tasks.attachment_upload).")
            : errorText(err),
        );
      }
    }
    if (uploadedCount > 0) {
      setAttachmentsNotice(
        tx(`已上传 ${uploadedCount} 个附件`, `Uploaded ${uploadedCount} attachment(s)`),
      );
      notifyTaskAttachmentsChanged(taskId);
      setRevision((n) => n + 1);
    }
    if (errors.length > 0) {
      setAttachmentsError(errors[0]);
    }
    setAttachmentsUploading(false);
  }, [attachmentsUploading, taskId, tx]);

  const handleDeleteAttachment = useCallback(async (att: TaskAttachmentRecord) => {
    if (!taskId || deletingAttachmentId) return;
    setDeletingAttachmentId(att.attachment_id);
    setAttachmentsError("");
    setAttachmentsNotice("");
    try {
      await deleteTaskAttachment(taskId, att.attachment_id);
      setAttachments((prev) => prev.filter((item) => item.attachment_id !== att.attachment_id));
      setThumbnails((prev) => {
        if (!(att.attachment_id in prev)) return prev;
        const next = { ...prev };
        delete next[att.attachment_id];
        return next;
      });
      closeFileTab(att.relative_path);
      notifyTaskAttachmentsChanged(taskId);
      setRevision((n) => n + 1);
    } catch (err: unknown) {
      setAttachmentsError(errorText(err));
    } finally {
      setDeletingAttachmentId(null);
    }
  }, [closeFileTab, deletingAttachmentId, taskId]);

  const handleDownloadAttachment = useCallback(async (att: TaskAttachmentRecord) => {
    if (!taskId || downloadingAttachmentId) return;
    setDownloadingAttachmentId(att.attachment_id);
    setAttachmentsError("");
    setAttachmentsNotice("");
    try {
      const outcome = await downloadTaskAttachment(taskId, att);
      if (!outcome.ok) {
        setAttachmentsNotice(
          outcome.reason === "binary_too_large"
            ? tx(
                `该二进制附件暂不支持浏览器直下，请在工作区路径 ${att.relative_path} 打开。`,
                `Direct browser download is unavailable for this binary file; inspect ${att.relative_path} in the workspace.`,
              )
            : tx("附件暂不可读取，请刷新后重试。", "Attachment could not be read; refresh and try again."),
        );
      }
    } catch (err: unknown) {
      setAttachmentsError(errorText(err));
    } finally {
      setDownloadingAttachmentId(null);
    }
  }, [downloadingAttachmentId, taskId, tx]);

  const handleExplorerPaste = useCallback((event: ClipboardEvent<HTMLElement>) => {
    if (!attachmentsSupported || attachmentsUnavailableReason) return;
    const target = event.target as HTMLElement | null;
    if (target && (target.tagName === "TEXTAREA" || target.tagName === "INPUT")) return;
    const items = [...(event.clipboardData?.items ?? [])];
    const files = items
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile())
      .filter((file): file is File => file !== null);
    if (files.length > 0) {
      event.preventDefault();
      void handleUploadAttachments(files);
    }
  }, [attachmentsSupported, attachmentsUnavailableReason, handleUploadAttachments]);

  const handleExplorerDrop = useCallback((event: DragEvent<HTMLElement>) => {
    setAttachmentsDragging(false);
    if (!attachmentsSupported || attachmentsUnavailableReason) return;
    if (event.dataTransfer?.types?.includes(FILE_PATH_DRAG_MIME)) return;
    const files = [...(event.dataTransfer?.files ?? [])];
    if (files.length > 0) {
      event.preventDefault();
      void handleUploadAttachments(files);
    }
  }, [attachmentsSupported, attachmentsUnavailableReason, handleUploadAttachments]);

  // Prune stale persisted tabs when a non-truncated tree loads so deleted files never trigger bogus reads.
  useEffect(() => {
    if (!restoredPendingValidation) return;
    if (!treeData) return;
    if (treeData.kind === "ok" && !treeData.truncated) {
      const validFiles = new Set(treeData.entries.filter((e) => e.kind === "file").map((e) => e.path));
      const filteredTabs = openTabs.filter((tab) => validFiles.has(tab));
      const nextActive = selectedPath && filteredTabs.includes(selectedPath)
        ? selectedPath
        : (filteredTabs[0] ?? null);
      if (filteredTabs.length !== openTabs.length || (nextActive ?? "") !== selectedPath) {
        persistTabs(filteredTabs, nextActive);
        return;
      }
    }
    setRestoredPendingValidation(false);
  }, [openTabs, persistTabs, restoredPendingValidation, selectedPath, treeData]);

  useEffect(() => {
    if (!selectedPath || restoredPendingValidation || (!taskId && !projectId)) {
      if (!selectedPath) {
        setFileData(null);
        setFileError("");
        setFileLoading(false);
      }
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    setFileLoading(true);
    setFileError("");
    setRawMarkdown(false);
    const loadFile: Promise<ExplorerFileReadResponse> = taskId
      ? fetchTaskFileRead(taskId, selectedPath, undefined, ctrl.signal)
      : fetchProjectFileRead(projectId!, selectedPath, undefined, ctrl.signal);
    loadFile
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setFileData(res);
        setDraftContent(res.kind === "ok" && res.encoding === "utf-8" ? res.content : "");
        setPreviewDiff(false);
        setConflictInfo(null);
        setSaveError("");
        setSaveNotice("");
        setFileLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        const opName = taskId ? "tasks.file_read" : "projects.file_read";
        setFileError(
          isMissingOperation(err)
            ? tx(
                `当前服务器版本暂不支持文件预览（${opName}）。`,
                `This server version does not support file preview (${opName}).`,
              )
            : errorText(err),
        );
        setFileLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, projectId, selectedPath, revision, fileRevision, restoredPendingValidation, tx]);

  const tree = useMemo(
    () => buildFileTree(treeData?.kind === "ok" ? treeData.entries : []),
    [treeData],
  );
  const visibleTree = useMemo(() => filterFileTree(tree, filter), [tree, filter]);
  const filtering = filter.trim().length > 0;

  const toggleDir = (dirPath: string) => {
    setExpanded((prev) => ({ ...prev, [dirPath]: !prev[dirPath] }));
  };

  const handleDragStart = (event: DragEvent<HTMLElement>, filePath: string) => {
    const token = `@${filePath}`;
    event.dataTransfer.setData(FILE_PATH_DRAG_MIME, token);
    event.dataTransfer.setData("text/plain", token);
    event.dataTransfer.effectAllowed = "copy";
  };

  const renderNodes = (nodes: FileTreeNode[], depth = 0) => (
    <ul className="space-y-0.5" role={depth === 0 ? "tree" : "group"}>
      {nodes.map((node) => {
        const isDir = node.kind === "dir";
        const isOpen = isDir && (filtering || Boolean(expanded[node.path]));
        const isSelected = !isDir && selectedPath === node.path;
        const Icon = isDir ? (isOpen ? FolderOpen : Folder) : fileIcon(node.path);

        return (
          <li key={node.path} role="treeitem" aria-expanded={isDir ? isOpen : undefined} aria-selected={isSelected || undefined}>
            <div
              className={cn(
                "group flex items-center gap-1 rounded-md pr-1 text-xs transition-colors",
                isSelected
                  ? "bg-primary/12 font-medium text-foreground"
                  : "text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
              style={{ paddingLeft: `${depth * 12 + 6}px` }}
            >
              <button
                type="button"
                draggable={!isDir}
                onDragStart={!isDir ? (e) => handleDragStart(e, node.path) : undefined}
                onClick={() => (isDir ? toggleDir(node.path) : openFileTab(node.path))}
                title={node.path}
                className="flex min-w-0 flex-1 items-center gap-1.5 py-1 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {isDir ? (
                  isOpen
                    ? <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
                    : <ChevronRight className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
                ) : (
                  <span className="w-3 shrink-0" aria-hidden="true" />
                )}
                <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate font-mono">{node.name}</span>
              </button>
              {!isDir && onReferencePath && (
                <button
                  type="button"
                  aria-label={tx(`引用 @${node.path}`, `Reference @${node.path}`)}
                  title={tx(`引用到对话 (@${node.path})`, `Reference in chat (@${node.path})`)}
                  onClick={() => onReferencePath(`@${node.path}`)}
                  className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-muted-foreground opacity-0 transition-opacity hover:bg-primary/15 hover:text-primary focus-visible:opacity-100 group-hover:opacity-100"
                >
                  <AtSign className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </div>
            {isDir && isOpen && node.children.length > 0 && renderNodes(node.children, depth + 1)}
          </li>
        );
      })}
    </ul>
  );

  const isMarkdown = Boolean(
    fileData?.kind === "ok"
      && fileData.encoding === "utf-8"
      && isMarkdownPath(fileData.path, fileData.mime_type),
  );
  const isImage = Boolean(
    fileData?.kind === "ok"
      && fileData.encoding === "base64"
      && fileData.mime_type?.startsWith("image/"),
  );
  const canEdit = Boolean(
    fileData?.kind === "ok"
      && fileData.encoding === "utf-8"
      && !fileData.binary
      && !fileData.truncated
      && fileData.sha256,
  );
  const codeLines = useMemo(() => {
    if (fileData?.kind !== "ok" || fileData.encoding !== "utf-8") return [];
    return fileData.content.split(/\r?\n/);
  }, [fileData]);
  const draftLineCount = useMemo(() => Math.max(1, draftContent.split(/\r?\n/).length), [draftContent]);
  const diffLines = useMemo(() => {
    if (!previewDiff || !editing || fileData?.kind !== "ok") return [];
    return computeLineDiff(fileData.content, draftContent);
  }, [previewDiff, editing, fileData, draftContent]);
  const diffStats = useMemo(() => {
    let added = 0;
    let removed = 0;
    for (const line of diffLines) {
      if (line.kind === "add") added += 1;
      else if (line.kind === "remove") removed += 1;
    }
    return { added, removed };
  }, [diffLines]);

  const handleToggleEdit = useCallback(() => {
    if (!canEdit || !fileData) return;
    if (editing && !confirmDiscardIfDirty()) return;
    setEditing(!editing);
    setDraftContent(fileData.content);
    setPreviewDiff(false);
    setSaveError("");
    setSaveNotice("");
    setConflictInfo(null);
  }, [canEdit, confirmDiscardIfDirty, editing, fileData]);

  const handleSave = useCallback(async () => {
    if (!canEdit || !fileData?.sha256 || saving || !isDirty || Boolean(conflictInfo) || (!taskId && !projectId)) return;
    setSaving(true);
    setSaveError("");
    setSaveNotice("");
    setConflictInfo(null);
    try {
      const res = taskId
        ? await writeTaskFile(taskId, fileData.path, draftContent, fileData.sha256)
        : await writeProjectFile(projectId!, fileData.path, draftContent, fileData.sha256);
      setFileData((prev) => (prev && prev.path === fileData.path
        ? { ...prev, content: draftContent, sha256: res.sha256, size: res.bytes_written }
        : prev));
      setPreviewDiff(false);
      setSaveNotice(tx("已保存", "Saved"));
    } catch (err: unknown) {
      if (err instanceof V1Error && (err.status === 409 || err.code === "conflict")) {
        setConflictInfo({
          message: err.message || tx("文件已被并发修改，请重新加载最新版本后再保存。", "File changed concurrently; reload the latest version before saving."),
          currentSha256: err.details?.state,
        });
      } else {
        const opName = taskId ? "tasks.file_write" : "projects.file_write";
        setSaveError(
          isMissingOperation(err)
            ? tx(`当前服务器版本暂不支持文件保存（${opName}）。`, `This server version does not support file saving (${opName}).`)
            : errorText(err),
        );
      }
    } finally {
      setSaving(false);
    }
  }, [canEdit, conflictInfo, fileData, saving, isDirty, taskId, projectId, draftContent, tx]);

  const handleReloadLatest = useCallback(() => {
    setConflictInfo(null);
    setSaveError("");
    setSaveNotice("");
    setPreviewDiff(false);
    setFileRevision((n) => n + 1);
  }, []);

  const handleEditorKeyDown = useCallback((event: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      void handleSave();
      return;
    }
    if (event.key === "Tab") {
      event.preventDefault();
      const target = event.currentTarget;
      const value = target.value;
      const start = target.selectionStart ?? 0;
      const end = target.selectionEnd ?? start;

      let nextValue = value;
      let nextStart = start;
      let nextEnd = end;

      if (!event.shiftKey) {
        if (start === end || !value.slice(start, end).includes("\n")) {
          nextValue = `${value.slice(0, start)}  ${value.slice(end)}`;
          nextStart = start + 2;
          nextEnd = nextStart;
        } else {
          const lineStart = value.lastIndexOf("\n", start - 1) + 1;
          const lineEndIdx = value.indexOf("\n", end);
          const blockEnd = lineEndIdx === -1 ? value.length : lineEndIdx;
          const block = value.slice(lineStart, blockEnd);
          const indented = block.split("\n").map((line) => `  ${line}`).join("\n");
          const lineCount = block.split("\n").length;
          nextValue = `${value.slice(0, lineStart)}${indented}${value.slice(blockEnd)}`;
          nextStart = start + 2;
          nextEnd = end + lineCount * 2;
        }
      } else {
        const lineStart = value.lastIndexOf("\n", start - 1) + 1;
        const lineEndIdx = value.indexOf("\n", end);
        const blockEnd = lineEndIdx === -1 ? value.length : lineEndIdx;
        const block = value.slice(lineStart, blockEnd);
        let firstRemoved = 0;
        let totalRemoved = 0;
        const outdented = block
          .split("\n")
          .map((line, idx) => {
            let removed = 0;
            if (line.startsWith("  ")) removed = 2;
            else if (line.startsWith(" ") || line.startsWith("\t")) removed = 1;
            if (idx === 0) firstRemoved = removed;
            totalRemoved += removed;
            return line.slice(removed);
          })
          .join("\n");
        nextValue = `${value.slice(0, lineStart)}${outdented}${value.slice(blockEnd)}`;
        nextStart = Math.max(lineStart, start - firstRemoved);
        nextEnd = Math.max(nextStart, end - totalRemoved);
      }

      setDraftContent(nextValue);
      if (saveNotice) setSaveNotice("");
      queueMicrotask(() => {
        if (editorRef.current) {
          editorRef.current.selectionStart = nextStart;
          editorRef.current.selectionEnd = nextEnd;
        }
      });
    }
  }, [handleSave, saveNotice]);

  const showAttachmentsSection = attachmentsSupported && (
    attachments.length > 0
    || attachmentsUploading
    || Boolean(attachmentsError)
    || Boolean(attachmentsNotice)
    || attachmentsDragging
  );

  return (
    <section
      aria-label={tx("工作区文件与产物", "Workspace files & artifacts")}
      onPaste={handleExplorerPaste}
      onDragOver={(event) => {
        if (!attachmentsSupported || attachmentsUnavailableReason) return;
        if (event.dataTransfer?.types?.includes(FILE_PATH_DRAG_MIME)) return;
        if (event.dataTransfer?.types?.includes("Files")) {
          event.preventDefault();
          if (!attachmentsDragging) setAttachmentsDragging(true);
        }
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          setAttachmentsDragging(false);
        }
      }}
      onDrop={handleExplorerDrop}
      className={cn(
        "flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden",
        attachmentsDragging && "ring-1 ring-inset ring-primary/50",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-3 py-2 text-xs">
        <div className="relative min-w-[10rem] flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
          <input
            type="search"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder={tx("过滤文件路径…", "Filter file paths…")}
            aria-label={tx("过滤文件", "Filter files")}
            className="h-7 w-full rounded-md border border-input bg-background pl-7 pr-2 text-xs text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
          />
        </div>
        <div className="flex items-center gap-1.5">
          {treeData?.truncated && (
            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-500">{tx("已达上限", "Truncated")}</span>
          )}
          {attachmentsSupported && (
            <>
              <input
                ref={attachmentInputRef}
                type="file"
                multiple
                hidden
                data-task-attachment-input=""
                onChange={(e) => {
                  if (e.target.files) void handleUploadAttachments(e.target.files);
                  e.target.value = "";
                }}
              />
              <Button
                type="button"
                variant="ghost"
                size="sm"
                data-upload-attachment-btn=""
                disabled={attachmentsUploading || Boolean(attachmentsUnavailableReason)}
                aria-label={tx("上传任务附件", "Upload task attachment")}
                title={
                  attachmentsUnavailableReason
                    ? tx("任务工作区不可用，暂无法上传附件", "Task workspace unavailable")
                    : tx("上传图片、PDF 或日志到 .looper-attachments/（支持拖放或粘贴）", "Upload images, PDFs, or logs to .looper-attachments/ (also drag-drop or paste)")
                }
                onClick={() => attachmentInputRef.current?.click()}
                className="h-7 px-2 text-xs"
              >
                {attachmentsUploading ? (
                  <Loader2 className="mr-1 h-3 w-3 animate-spin" aria-hidden="true" />
                ) : (
                  <Upload className="mr-1 h-3 w-3" aria-hidden="true" />
                )}
                {attachmentsUploading ? tx("上传中…", "Uploading…") : tx("上传附件", "Upload")}
              </Button>
            </>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={treeLoading}
            onClick={() => {
              if (!confirmDiscardIfDirty()) return;
              setRevision((n) => n + 1);
            }}
            className="h-7 px-2 text-xs"
          >
            <RefreshCw className={cn("mr-1 h-3 w-3", treeLoading && "animate-spin")} aria-hidden="true" />
            {tx("刷新", "Refresh")}
          </Button>
        </div>
      </div>

      {treeLoading && !treeData ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">{tx("正在加载工作区文件树…", "Loading workspace file tree…")}</p>
      ) : treeError ? (
        <div role="alert" className="space-y-2 p-4 text-sm text-destructive">
          <p>{treeError}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => setRevision((n) => n + 1)}>{tx("重试", "Retry")}</Button>
        </div>
      ) : treeData?.kind === "unavailable" ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">
          {tx(
            `工作区文件暂不可用（${treeData.reason ?? "unavailable"}）。`,
            `Workspace files are unavailable (${treeData.reason ?? "unavailable"}).`,
          )}
        </p>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          <aside
            aria-label={tx("文件目录树", "File directory tree")}
            className="max-h-48 shrink-0 overflow-y-auto border-b border-border/80 bg-muted/15 p-2 md:max-h-none md:w-56 md:border-b-0 md:border-r"
          >
            {showAttachmentsSection && (
              <div
                data-task-attachments-section=""
                className={cn(
                  "mb-2 rounded-md border border-border/70 bg-background/60 p-1.5",
                  attachmentsDragging && "border-primary/60 bg-primary/5",
                )}
              >
                <div className="mb-1 flex items-center justify-between gap-1 px-1 text-[11px] font-medium text-foreground">
                  <span className="inline-flex items-center gap-1">
                    <Paperclip className="h-3 w-3 text-primary/80" aria-hidden="true" />
                    <span>{tx("任务附件", "Task attachments")}</span>
                    <span className="tabular-nums text-muted-foreground">({attachments.length})</span>
                  </span>
                  {attachmentsLoading && (
                    <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" aria-hidden="true" />
                  )}
                </div>

                {attachmentsDragging && (
                  <p className="mb-1 rounded border border-dashed border-primary/50 bg-primary/5 px-2 py-1 text-center text-[11px] text-primary">
                    {tx("松开即可上传到任务附件目录", "Drop files to upload as task attachments")}
                  </p>
                )}

                {attachmentsError && (
                  <p role="alert" className="mb-1 rounded bg-destructive/10 px-1.5 py-1 text-[11px] text-destructive">
                    {attachmentsError}
                  </p>
                )}

                {attachmentsNotice && !attachmentsError && (
                  <p role="status" className="mb-1 rounded bg-muted/60 px-1.5 py-1 text-[11px] text-muted-foreground">
                    {attachmentsNotice}
                  </p>
                )}

                {attachments.length > 0 && (
                  <ul className="space-y-1" aria-label={tx("任务附件列表", "Task attachments list")}>
                    {attachments.map((att) => {
                      const thumb = thumbnails[att.attachment_id];
                      const typeLabel = formatAttachmentTypeLabel(att.mime_type, att.filename);
                      const isDeleting = deletingAttachmentId === att.attachment_id;
                      const isDownloading = downloadingAttachmentId === att.attachment_id;
                      return (
                        <li
                          key={att.attachment_id}
                          data-task-attachment={att.attachment_id}
                          className="group flex items-center gap-1.5 rounded border border-border/60 bg-card/70 p-1 text-xs transition-colors hover:border-border"
                        >
                          <button
                            type="button"
                            onClick={() => openFileTab(att.relative_path)}
                            title={tx(`预览 ${att.filename}`, `Preview ${att.filename}`)}
                            className="flex min-w-0 flex-1 items-center gap-1.5 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                          >
                            {thumb ? (
                              <img
                                src={thumb}
                                alt={att.filename}
                                className="h-7 w-7 shrink-0 rounded border border-border/60 object-cover"
                              />
                            ) : isImageAttachment(att) ? (
                              <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded border border-border/60 bg-muted/40 text-muted-foreground">
                                <FileImage className="h-3.5 w-3.5" aria-hidden="true" />
                              </span>
                            ) : (
                              <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded border border-border/60 bg-muted/40 text-muted-foreground">
                                <FileText className="h-3.5 w-3.5" aria-hidden="true" />
                              </span>
                            )}
                            <span className="min-w-0 flex-1">
                              <span className="block truncate font-mono text-[11px] text-foreground">{att.filename}</span>
                              <span className="flex items-center gap-1 text-[10px] text-muted-foreground">
                                <span className="rounded bg-muted px-1 py-0 text-[9px] font-medium uppercase">{typeLabel}</span>
                                <span className="tabular-nums">{formatBytes(att.size_bytes)}</span>
                              </span>
                            </span>
                          </button>
                          <div className="flex shrink-0 items-center gap-0.5">
                            {onReferencePath && (
                              <button
                                type="button"
                                aria-label={tx(`引用附件 @${att.relative_path}`, `Reference attachment @${att.relative_path}`)}
                                title={tx(`引用到对话 (@${att.relative_path})`, `Reference in chat (@${att.relative_path})`)}
                                onClick={() => onReferencePath(`@${att.relative_path}`)}
                                className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                              >
                                <AtSign className="h-3 w-3" aria-hidden="true" />
                              </button>
                            )}
                            <button
                              type="button"
                              disabled={isDownloading}
                              data-download-attachment={att.attachment_id}
                              aria-label={tx(`下载附件 ${att.filename}`, `Download attachment ${att.filename}`)}
                              title={tx("下载附件", "Download attachment")}
                              onClick={() => void handleDownloadAttachment(att)}
                              className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                            >
                              {isDownloading ? (
                                <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                              ) : (
                                <Download className="h-3 w-3" aria-hidden="true" />
                              )}
                            </button>
                            <button
                              type="button"
                              disabled={isDeleting}
                              data-delete-attachment={att.attachment_id}
                              aria-label={tx(`删除附件 ${att.filename}`, `Delete attachment ${att.filename}`)}
                              title={tx("删除附件", "Delete attachment")}
                              onClick={() => void handleDeleteAttachment(att)}
                              className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-destructive disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                            >
                              {isDeleting ? (
                                <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                              ) : (
                                <Trash2 className="h-3 w-3" aria-hidden="true" />
                              )}
                            </button>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            )}
            {visibleTree.length === 0 ? (
              <p role="status" className="p-2 text-xs text-muted-foreground">
                {filtering
                  ? tx("没有匹配的文件。", "No matching files.")
                  : tx("工作区暂无文件。", "No files in workspace.")}
              </p>
            ) : (
              renderNodes(visibleTree)
            )}
          </aside>

          <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
            {openTabs.length > 0 && (
              <div
                role="tablist"
                aria-label={tx("已打开的文件标签", "Open file tabs")}
                data-file-tab-strip=""
                className="flex shrink-0 items-center gap-0.5 overflow-x-auto border-b border-border/80 bg-muted/25 px-1.5 pt-1 text-xs"
              >
                {openTabs.map((tabPath) => {
                  const active = tabPath === selectedPath;
                  const TabIcon = fileIcon(tabPath);
                  const tabName = basenameOf(tabPath);
                  return (
                    <div
                      key={tabPath}
                      data-file-tab={tabPath}
                      data-active={active ? "true" : "false"}
                      onAuxClick={(event) => {
                        if (event.button === 1) {
                          event.preventDefault();
                          closeFileTab(tabPath);
                        }
                      }}
                      className={cn(
                        "group flex max-w-[13rem] shrink-0 items-center gap-1 rounded-t-md border border-b-0 px-2 py-1 transition-colors",
                        active
                          ? "border-border/80 bg-background font-medium text-foreground"
                          : "border-transparent bg-transparent text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                      )}
                    >
                      <button
                        type="button"
                        role="tab"
                        aria-selected={active}
                        title={tabPath}
                        onClick={() => openFileTab(tabPath)}
                        className="flex min-w-0 flex-1 items-center gap-1.5 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      >
                        <TabIcon className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
                        <span className="truncate font-mono text-[11px]">{tabName}</span>
                        {active && isDirty && (
                          <span
                            data-tab-dirty-dot=""
                            title={tx("有未保存的改动", "Unsaved changes")}
                            aria-label={tx("未保存", "Unsaved")}
                            className="shrink-0 text-[10px] leading-none text-warning"
                          >
                            ●
                          </span>
                        )}
                      </button>
                      <button
                        type="button"
                        aria-label={tx(`关闭标签 ${tabPath}`, `Close tab ${tabPath}`)}
                        title={tx("关闭标签", "Close tab")}
                        onClick={(event) => {
                          event.stopPropagation();
                          closeFileTab(tabPath);
                        }}
                        className="flex h-4 w-4 shrink-0 items-center justify-center rounded text-muted-foreground opacity-75 transition-colors hover:bg-accent hover:text-foreground hover:opacity-100 focus-visible:opacity-100"
                      >
                        <X className="h-2.5 w-2.5" aria-hidden="true" />
                      </button>
                    </div>
                  );
                })}
              </div>
            )}

            {!selectedPath ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-1 p-6 text-center text-xs text-muted-foreground">
                <p>{tx("从左侧选择一个文件进行预览", "Select a file from the left to preview")}</p>
                <p>{tx("支持 Markdown、图片与代码预览，也可直接拖放文件或点击按钮引用到对话", "Supports Markdown, image and code preview; drag files or click to reference in chat")}</p>
              </div>
            ) : (
              <>
                <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/90 px-3 py-1.5 text-xs">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate font-mono font-medium text-foreground" title={selectedPath}>
                      {selectedPath}
                    </span>
                    {fileData?.kind === "ok" && (
                      <span className="shrink-0 text-[11px] text-muted-foreground">
                        {formatBytes(fileData.size)}
                      </span>
                    )}
                    {fileData?.truncated && (
                      <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-500">
                        {tx("仅展示前 256 KiB", "Showing first 256 KiB")}
                      </span>
                    )}
                    {isDirty && (
                      <span
                        data-dirty-indicator=""
                        className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
                      >
                        {tx("未保存", "Unsaved")}
                      </span>
                    )}
                    {saveNotice && !isDirty && (
                      <span
                        role="status"
                        className="inline-flex shrink-0 items-center gap-0.5 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-600 dark:text-emerald-400"
                      >
                        <Check className="h-2.5 w-2.5" aria-hidden="true" />
                        {saveNotice}
                      </span>
                    )}
                    {saveNotice && !isDirty && onReferencePath && (
                      <button
                        type="button"
                        data-saved-reference-btn=""
                        onClick={() => onReferencePath(`@${selectedPath}`)}
                        className="inline-flex shrink-0 items-center gap-1 rounded border border-success/30 bg-success/10 px-1.5 py-0.5 text-[10px] font-medium text-success transition-colors hover:bg-success/20"
                      >
                        <AtSign className="h-2.5 w-2.5" aria-hidden="true" />
                        <span>{tx(`引用到对话 (@${selectedPath})`, `Reference (@${selectedPath})`)}</span>
                      </button>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    {canEdit && (
                      <Button
                        type="button"
                        variant={editing ? "outline" : "ghost"}
                        size="sm"
                        aria-pressed={editing}
                        onClick={handleToggleEdit}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        <Pencil className="h-3 w-3" aria-hidden="true" />
                        <span>{editing ? tx("退出编辑", "Exit edit") : tx("编辑", "Edit")}</span>
                      </Button>
                    )}
                    {canEdit && editing && (
                      <Button
                        type="button"
                        variant={previewDiff ? "outline" : "ghost"}
                        size="sm"
                        data-preview-diff-toggle=""
                        aria-pressed={previewDiff}
                        disabled={!isDirty && !previewDiff}
                        onClick={() => setPreviewDiff((prev) => !prev)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        <FileDiff className="h-3 w-3" aria-hidden="true" />
                        <span>{tx("对比改动", "Preview Diff")}</span>
                      </Button>
                    )}
                    {canEdit && editing && (
                      <Button
                        type="button"
                        variant="default"
                        size="sm"
                        disabled={saving || !isDirty || Boolean(conflictInfo)}
                        onClick={() => void handleSave()}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        <Save className="h-3 w-3" aria-hidden="true" />
                        <span>{saving ? tx("保存中…", "Saving…") : tx("保存 (⌘S)", "Save (⌘S)")}</span>
                      </Button>
                    )}
                    {isMarkdown && !editing && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setRawMarkdown((prev) => !prev)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        {rawMarkdown ? (
                          <>
                            <Eye className="h-3 w-3" aria-hidden="true" />
                            <span>{tx("预览", "Preview")}</span>
                          </>
                        ) : (
                          <>
                            <Code2 className="h-3 w-3" aria-hidden="true" />
                            <span>{tx("源码", "Source")}</span>
                          </>
                        )}
                      </Button>
                    )}
                    {onReferencePath && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => onReferencePath(`@${selectedPath}`)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        <AtSign className="h-3 w-3" aria-hidden="true" />
                        <span>{tx("引用到对话 (@path)", "Reference (@path)")}</span>
                      </Button>
                    )}
                  </div>
                </div>

                {conflictInfo && (
                  <div
                    role="alert"
                    data-file-conflict-banner=""
                    className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      <span>
                        {tx(
                          "保存冲突（409）：文件已被并发修改，未覆盖磁盘内容。",
                          "Save conflict (409): file changed concurrently; disk content was not overwritten.",
                        )}
                      </span>
                    </div>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={handleReloadLatest}
                      className="h-6 gap-1 border-amber-500/40 px-2 text-[11px]"
                    >
                      <RefreshCw className="h-3 w-3" aria-hidden="true" />
                      <span>{tx("重新加载最新内容", "Reload latest")}</span>
                    </Button>
                  </div>
                )}

                {saveError && (
                  <div
                    role="alert"
                    data-file-save-error=""
                    className="flex items-start justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-3 py-1.5 text-xs text-destructive"
                  >
                    <span className="min-w-0 flex-1">{saveError}</span>
                    <button
                      type="button"
                      aria-label={tx("关闭保存错误", "Dismiss save error")}
                      onClick={() => setSaveError("")}
                      className="flex h-4 w-4 shrink-0 items-center justify-center rounded opacity-75 hover:bg-destructive/15 hover:opacity-100"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </div>
                )}

                <div className="min-h-0 flex-1 overflow-auto p-3">
                  {fileLoading ? (
                    <p role="status" className="text-xs text-muted-foreground">{tx("正在读取文件内容…", "Reading file content…")}</p>
                  ) : fileError ? (
                    <p role="alert" className="text-xs text-destructive">{fileError}</p>
                  ) : fileData?.kind === "unavailable" ? (
                    <p role="status" className="text-xs text-muted-foreground">
                      {tx(
                        `无法读取该文件（${fileData.reason ?? "unavailable"}）。`,
                        `Unable to read this file (${fileData.reason ?? "unavailable"}).`,
                      )}
                    </p>
                  ) : fileData?.binary ? (
                    <p role="status" className="text-xs text-muted-foreground">
                      {tx(
                        `二进制文件（${formatBytes(fileData.size)}），不支持文本预览。`,
                        `Binary file (${formatBytes(fileData.size)}); text preview is unavailable.`,
                      )}
                    </p>
                  ) : isImage && fileData ? (
                    <div className="flex flex-col items-start gap-2">
                      {fileData.truncated && (
                        <p role="status" className="text-xs text-amber-500">
                          {tx("图片超过 256 KiB 上限，可能无法完整渲染。", "Image exceeds 256 KiB limit and may be truncated.")}
                        </p>
                      )}
                      <img
                        src={fileData.content}
                        alt={fileData.path}
                        className="max-h-[70vh] max-w-full rounded-md border border-border bg-muted/20 object-contain"
                      />
                    </div>
                  ) : editing && canEdit && previewDiff ? (
                    <div
                      data-editor-diff-preview=""
                      className="overflow-hidden rounded-md border border-border/80 bg-background font-mono text-xs leading-5"
                    >
                      <div className="flex items-center justify-between border-b border-border/70 bg-muted/30 px-3 py-1 text-[11px] text-muted-foreground">
                        <span>{tx("保存前改动预览", "Changes before saving")}</span>
                        <span className="tabular-nums">
                          <span className="text-success">+{diffStats.added}</span>
                          {" / "}
                          <span className="text-destructive">-{diffStats.removed}</span>
                        </span>
                      </div>
                      <div className="max-h-[60vh] overflow-auto">
                        {diffLines.map((line, index) => (
                          <div
                            key={index}
                            data-diff-kind={line.kind}
                            className={cn(
                              "flex items-start px-2",
                              line.kind === "add" && "bg-success/15 text-success",
                              line.kind === "remove" && "bg-destructive/15 text-destructive",
                            )}
                          >
                            <span className="w-8 shrink-0 select-none pr-2 text-right text-[10px] text-muted-foreground/65">
                              {line.oldLine ?? ""}
                            </span>
                            <span className="w-8 shrink-0 select-none pr-2 text-right text-[10px] text-muted-foreground/65">
                              {line.newLine ?? ""}
                            </span>
                            <span className="w-4 shrink-0 select-none text-center font-semibold">
                              {line.kind === "add" ? "+" : line.kind === "remove" ? "-" : " "}
                            </span>
                            <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all">{line.text}</pre>
                          </div>
                        ))}
                      </div>
                    </div>
                  ) : editing && canEdit ? (
                    <div
                      data-code-editor-shell=""
                      className="flex h-full min-h-[16rem] w-full overflow-hidden rounded-md border border-input bg-background focus-within:ring-1 focus-within:ring-ring"
                    >
                      <div
                        ref={gutterRef}
                        data-editor-gutter=""
                        aria-hidden="true"
                        className="w-11 shrink-0 select-none overflow-hidden border-r border-border/70 bg-muted/25 py-3 pr-2 text-right font-mono text-[11px] leading-5 text-muted-foreground/70"
                      >
                        {Array.from({ length: draftLineCount }, (_, idx) => (
                          <div key={idx}>{idx + 1}</div>
                        ))}
                      </div>
                      <textarea
                        ref={editorRef}
                        aria-label={tx("编辑文件内容", "Edit file content")}
                        value={draftContent}
                        wrap="off"
                        onChange={(e) => {
                          setDraftContent(e.target.value);
                          if (saveNotice) setSaveNotice("");
                          if (saveError) setSaveError("");
                        }}
                        onScroll={(e) => {
                          if (gutterRef.current) {
                            gutterRef.current.scrollTop = e.currentTarget.scrollTop;
                          }
                        }}
                        onKeyDown={handleEditorKeyDown}
                        spellCheck={false}
                        className="h-full min-h-[16rem] min-w-0 flex-1 resize-none overflow-x-auto whitespace-pre bg-transparent p-3 font-mono text-xs leading-5 text-foreground outline-none"
                      />
                    </div>
                  ) : isMarkdown && !rawMarkdown && fileData ? (
                    <Markdown>{fileData.content}</Markdown>
                  ) : fileData?.kind === "ok" ? (
                    <div className="font-mono text-xs leading-5">
                      {codeLines.map((line, index) => (
                        <div key={index} className="flex items-start hover:bg-muted/35">
                          <span className="w-10 shrink-0 select-none pr-3 text-right text-[11px] text-muted-foreground/65">
                            {index + 1}
                          </span>
                          <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all">{line}</pre>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
