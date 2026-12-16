import { fetchTaskFileRead } from "@/lib/api";
import { callV1, V1Error } from "@/lib/v1";

export const TASK_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024;
export const TASK_ATTACHMENT_MAX_COUNT = 100;
export const TASK_ATTACHMENT_PREVIEW_MAX_BYTES = 1_048_576;
export const TASK_ATTACHMENTS_CHANGED_EVENT = "looper:task-attachments-changed";

export interface TaskAttachmentRecord {
  attachment_id: string;
  filename: string;
  stored_name: string;
  relative_path: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  created_at: string;
}

export interface TaskAttachmentsListResponse {
  task_id: string;
  kind: "ok" | "unavailable";
  directory: string;
  attachments: TaskAttachmentRecord[];
  reason: "workspace_missing" | null;
}

export interface TaskAttachmentUploadInput {
  filename: string;
  content_base64: string;
  mime_type?: string | null;
}

export interface TaskAttachmentUploadResponse {
  task_id: string;
  attachment: TaskAttachmentRecord;
}

export interface TaskAttachmentDeleteResponse {
  task_id: string;
  attachment_id: string;
  deleted: boolean;
}

interface CachedAttachmentPreview {
  dataUrl: string;
  mimeType: string;
}

const PREVIEW_CACHE_MAX = 48;
const previewCache = new Map<string, CachedAttachmentPreview>();

function cacheKey(taskId: string, attachmentId: string): string {
  return `${taskId}:${attachmentId}`;
}

export function rememberAttachmentPreview(
  taskId: string,
  attachmentId: string,
  dataUrl: string,
  mimeType: string,
): void {
  const key = cacheKey(taskId, attachmentId);
  if (previewCache.has(key)) previewCache.delete(key);
  previewCache.set(key, { dataUrl, mimeType });
  while (previewCache.size > PREVIEW_CACHE_MAX) {
    const oldest = previewCache.keys().next().value;
    if (oldest === undefined) break;
    previewCache.delete(oldest);
  }
}

export function getCachedAttachmentPreview(
  taskId: string,
  attachmentId: string,
): CachedAttachmentPreview | null {
  return previewCache.get(cacheKey(taskId, attachmentId)) ?? null;
}

export function forgetAttachmentPreview(taskId: string, attachmentId: string): void {
  previewCache.delete(cacheKey(taskId, attachmentId));
}

export function clearAttachmentPreviewCache(): void {
  previewCache.clear();
}

export async function fetchTaskAttachments(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskAttachmentsListResponse> {
  const result = await callV1<TaskAttachmentsListResponse>(
    "/api/v1/tasks/attachments_list",
    { task_id: taskId },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function uploadTaskAttachment(
  taskId: string,
  input: TaskAttachmentUploadInput,
  signal?: AbortSignal,
): Promise<TaskAttachmentUploadResponse> {
  const body: Record<string, unknown> = {
    task_id: taskId,
    filename: input.filename,
    content_base64: input.content_base64,
  };
  if (input.mime_type !== undefined) {
    body.mime_type = input.mime_type;
  }
  const result = await callV1<TaskAttachmentUploadResponse>(
    "/api/v1/tasks/attachment_upload",
    body,
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function deleteTaskAttachment(
  taskId: string,
  attachmentId: string,
  signal?: AbortSignal,
): Promise<TaskAttachmentDeleteResponse> {
  const result = await callV1<TaskAttachmentDeleteResponse>(
    "/api/v1/tasks/attachment_delete",
    { task_id: taskId, attachment_id: attachmentId },
    { signal },
  );
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  forgetAttachmentPreview(taskId, attachmentId);
  return result;
}

export function isImageAttachment(record: Pick<TaskAttachmentRecord, "mime_type" | "filename">): boolean {
  if (record.mime_type.toLowerCase().startsWith("image/")) return true;
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(record.filename);
}

export function formatAttachmentTypeLabel(mimeType: string, filename: string): string {
  const extMatch = /\.([A-Za-z0-9]{1,8})$/.exec(filename.trim());
  if (extMatch) {
    const ext = extMatch[1].toUpperCase();
    return ext === "JPEG" ? "JPG" : ext;
  }
  const normalized = mimeType.trim().toLowerCase();
  if (normalized === "application/pdf") return "PDF";
  if (normalized === "application/json") return "JSON";
  if (normalized === "text/markdown") return "MD";
  if (normalized === "text/plain") return "TXT";
  if (normalized.startsWith("image/")) {
    const subtype = normalized.slice("image/".length).split("+")[0].toUpperCase();
    return subtype === "JPEG" ? "JPG" : (subtype || "IMG");
  }
  return "FILE";
}

export function readFileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(reader.error ?? new Error("Failed to read file"));
    reader.readAsDataURL(file);
  });
}

export function notifyTaskAttachmentsChanged(taskId: string): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent(TASK_ATTACHMENTS_CHANGED_EVENT, { detail: { taskId } }));
}

export function subscribeTaskAttachmentsChanged(
  taskId: string,
  listener: () => void,
): () => void {
  if (typeof window === "undefined") return () => {};
  const handler = (event: Event) => {
    const detail = (event as CustomEvent<{ taskId?: string }>).detail;
    if (!detail?.taskId || detail.taskId === taskId) {
      listener();
    }
  };
  window.addEventListener(TASK_ATTACHMENTS_CHANGED_EVENT, handler);
  return () => window.removeEventListener(TASK_ATTACHMENTS_CHANGED_EVENT, handler);
}

function triggerBrowserDownload(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

export async function downloadTaskAttachment(
  taskId: string,
  record: TaskAttachmentRecord,
  signal?: AbortSignal,
): Promise<{ ok: true } | { ok: false; reason: "binary_too_large" | "unavailable" }> {
  const cached = getCachedAttachmentPreview(taskId, record.attachment_id);
  if (cached) {
    triggerBrowserDownload(cached.dataUrl, record.filename);
    return { ok: true };
  }
  const read = await fetchTaskFileRead(
    taskId,
    record.relative_path,
    TASK_ATTACHMENT_PREVIEW_MAX_BYTES,
    signal,
  );
  if (read.kind !== "ok") {
    return { ok: false, reason: "unavailable" };
  }
  if (read.encoding === "base64" && read.content.startsWith("data:")) {
    rememberAttachmentPreview(taskId, record.attachment_id, read.content, read.mime_type || record.mime_type);
    triggerBrowserDownload(read.content, record.filename);
    return { ok: true };
  }
  if (read.encoding === "utf-8" && !read.binary) {
    const blob = new Blob([read.content], { type: read.mime_type || record.mime_type || "text/plain;charset=utf-8" });
    const objectUrl = URL.createObjectURL(blob);
    try {
      triggerBrowserDownload(objectUrl, record.filename);
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    }
    return { ok: true };
  }
  return { ok: false, reason: "binary_too_large" };
}
