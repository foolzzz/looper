import type { TaskDeliveryStatus, TaskDetail } from "@/lib/api";

const MAX_SLUG_CHARS = 40;
const SHORT_ID_RE = /[^A-Za-z0-9_-]+/g;
const UNSAFE_FILENAME_RE = /(?:\.{2,}|[/\\\x00<>:"|?*]+)/g;
const SPACE_DASH_RE = /[\s_-]+/g;
const CTRL_RE = /[\u0000-\u001f\u007f-\u009f]/g;

/** Build a safe bare `.md` filename matching the backend's `result_filename`. */
export function resultFilename(taskId: string, title = ""): string {
  const raw = (taskId || "").trim().replace(/^task-/i, "");
  const shortId = raw.replace(SHORT_ID_RE, "").slice(0, 12) || "unknown";
  const slug = (title || "")
    .replace(CTRL_RE, "")
    .replace(UNSAFE_FILENAME_RE, " ")
    .replace(SPACE_DASH_RE, "-")
    .replace(/^[.\-_]+|[.\-_]+$/g, "")
    .slice(0, MAX_SLUG_CHARS)
    .replace(/[.\-_]+$/g, "");
  if (!slug || slug === "." || slug === "..") {
    return `task-${shortId}-result.md`;
  }
  return `task-${shortId}-${slug}.md`;
}

/** Return the complete, unmodified Markdown result for a completed task, or null when absent. */
export function fullResultMarkdown(task: Pick<TaskDetail, "status" | "result_summary" | "steps">): string | null {
  if (task.status !== "completed") return null;
  const summary = typeof task.result_summary === "string" ? task.result_summary : "";
  const verified = (task.steps ?? [])
    .filter((step) => step.status === "verified" && typeof step.result?.summary === "string" && step.result.summary.length > 0)
    .sort((a, b) => a.step_index - b.step_index);
  const rawLastSummary = verified.length > 0 ? verified[verified.length - 1].result?.summary : "";
  const lastStepSummary = typeof rawLastSummary === "string" ? rawLastSummary : "";
  if (lastStepSummary.length > summary.length && lastStepSummary.length > 0) {
    return lastStepSummary;
  }
  return summary.length > 0 ? summary : null;
}

/** Trigger a one-click UTF-8 `.md` download of the task's complete result. */
export function downloadResultMarkdown(task: Pick<TaskDetail, "task_id" | "title" | "name" | "status" | "result_summary" | "steps">): boolean {
  const content = fullResultMarkdown(task);
  if (!content) return false;
  const filename = resultFilename(task.task_id, task.title || task.name || "");
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  try {
    anchor.click();
  } finally {
    URL.revokeObjectURL(url);
  }
  return true;
}

/** Operator-visible notice when channel file delivery degraded; null when sent or absent. */
export function fileDeliveryDegradationText(delivery?: TaskDeliveryStatus | null): string | null {
  const status = delivery?.file_delivery_status;
  if (!status || status === "sent") return null;
  if (delivery?.file_delivery?.operator_note) {
    return delivery.file_delivery.operator_note;
  }
  if (status === "permission_missing") {
    return "聊天渠道未发送结果文件：机器人缺少文件上传权限（im:resource），可在此下载完整 Markdown。";
  }
  if (status === "skipped_too_large") {
    return "聊天渠道已跳过结果文件发送（超过大小上限），可在此下载完整 Markdown。";
  }
  return "聊天渠道结果文件发送失败，可在此下载完整 Markdown。";
}
