import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, AtSign, Brain, CheckCircle2, ChevronDown, ChevronRight, Download, Eye, FileImage, FileText, Loader2, Paperclip, Trash2, X } from "lucide-react";
import { ChatComposer, type ComposerCopy } from "@/components/chat-composer";
import type { ComposerMentionItem } from "@/components/composer-autocomplete";
import { ComposerProfilePill } from "@/components/composer-profile-pill";
import type { MarkdownArtifactRef } from "@/components/markdown";
import { InlineSetupCardList, InlineSoulDraftCard } from "@/components/inline-onboarding-card";
import { CliSessionRelayBar } from "@/components/import-session-dialog";
import { SelectionQuoteButton } from "@/components/selection-quote-button";
import { VirtualizedFeedList } from "@/components/virtualized-feed";
import { WorkActivityFeed, WorkMessageRow, WorkSinceAway, type WorkFeedRecord } from "@/components/work-activity-feed";
import { Button } from "@/components/ui/button";
import { extractArtifactsFromMessages, type ArtifactCollection } from "@/lib/artifacts";
import { fetchBotOnboardingState, type BotOnboardingStateView } from "@/lib/api-chat-onboarding";
import type { InlineVisualSpec } from "@/lib/inline-visuals";
import {
  fetchChatMessages,
  fetchChatTargets,
  fetchTaskFileRead,
  type ChatAttachmentInput,
  type ChatTarget,
  type DbChatMessage,
  type SSEEvent,
  type TaskDetail,
  type UserGate,
} from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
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
import { historyFrom, joinStaged, pullBack, type SteerState } from "@/lib/composer";
import { isExplicitEnglish, useWorkLocale, type Locale } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import {
  isSteerRefused,
  prioritizeFront,
  prioritizeSteerFallback,
  restoreSteerInput,
  startSteer,
  steerFallbackNotice,
  type SteerRollback,
} from "@/lib/steer";
import { useReplyStream } from "@/lib/use-reply-stream";
import { useWorkManagerConversation, type UseWorkManagerConversationOptions } from "@/lib/use-work-manager-conversation";
import { useWorkTaskConversation, type TaskConversationInput } from "@/lib/work-task-conversation";
import { errorText } from "@/lib/use-action";
import { clearWorkConversationMemory, useWorkConversationState, useWorkConversationViewport, workConversationKey } from "@/lib/use-work-conversation-state";
import { formatBytes } from "@/lib/utils";
import { V1Error } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

/** The owner of the conversation shown in the pane. */
export type WorkIdentity =
  | { kind: "manager"; managerId?: string; sessionId?: string }
  | { kind: "planner"; taskId: string; sessionId?: string }
  | { kind: "task"; taskId: string; sessionId?: string };

export interface WorkPaneMessage {
  id: string;
  role: string;
  content: string;
  created_at?: string;
  streaming?: boolean;
  outcome?: string;
  steerState?: SteerState;
  inlineVisuals?: InlineVisualSpec[];
}

/** The task row the page already loaded. Availability does not read `group`. */
export interface WorkConversationDetail {
  title?: string;
  status?: string;
  project_name?: string;
  group?: string;
}

export interface LiveToolCall {
  tool_use_id: string;
  name: string;
  label: string;
  status: "running" | "completed" | "error";
  args?: unknown;
  result?: unknown;
}

export interface WorkConversationProps {
  identity: WorkIdentity;
  missing?: boolean;
  canSend: boolean;
  refusal?: string;
  detail?: WorkConversationDetail | null;
  messages: WorkPaneMessage[];
  task?: TaskDetail;
  liveWorkers?: LiveWorkerSummary[];
  onGateChanged?: (gate: UserGate) => void;
  records?: WorkFeedRecord[];
  events?: SSEEvent[];
  history: "loading" | "empty" | "ready" | "error";
  historyError?: string;
  loadingText?: string;
  onRetry?: () => void;
  phase?: string;
  thinking?: string;
  liveTools?: LiveToolCall[];
  replying?: boolean;
  draft: string;
  onDraft: (draft: string) => void;
  staged: string[];
  onStaged: (staged: string[]) => void;
  inputHistory?: string[];
  onSend: (text: string, attachments?: ChatAttachmentInput[]) => void;
  onStop?: () => void;
  mentions?: ComposerMentionItem[];
  notice?: string;
  canStop?: boolean;
  stopRefusal?: string;
  canSteer?: boolean;
  onSteer?: (text: string, rollback: SteerRollback) => void;
  onSteerUnavailable?: () => void;
  /** Task thread only. Omitted, the pane keeps the Planner "recent messages" line and no earlier page. */
  earlier?: "hidden" | "ready" | "loading" | "error";
  earlierError?: string;
  onLoadEarlier?: () => void;
  /** Server `turn_state`. Absent unless this pane is a task thread. */
  turnState?: "idle" | "running" | "interrupted";
  banner?: string;
  /** Manager view only: fork a new session up to this message. */
  onForkFromMessage?: (message: WorkPaneMessage) => void;
  /** Open a recognized artifact block in the interactive canvas split pane. */
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  /** Notifies the parent workspace whenever the conversation's extracted artifact catalog changes. */
  onArtifactsChange?: (collection: ArtifactCollection) => void;
  /** Optional override for ui.inline_visuals.enabled (defaults to lazy server read / false). */
  inlineVisualsEnabled?: boolean;
  /** Optional preloaded onboarding state (SOUL.md draft + inline Setup cards). */
  onboardingState?: BotOnboardingStateView | null;
}

export const WORK_COMPOSER_COPY: ComposerCopy = {
  idle: "输入消息…（Shift+Enter 换行）", replying: "正在回复… 按 Enter 加入队列",
  stoppable: "正在回复… 按 Enter 加入队列，Esc 停止", full: "队列已满",
  queued: "已排队 · 回复结束后发送", edit: "编辑", recallItem: "撤回此条到输入框编辑", remove: "移除排队消息", message: "消息",
  stop: "停止回复（Esc）", stopReason: "停止回复", queue: "加入队列", queueButton: "加入队列", send: "发送",
  replyingSteer: (shortcut) => `正在回复… Enter 排队，${shortcut} 立即并入`,
  stoppableSteer: (shortcut) => `正在回复… Enter 排队，${shortcut} 立即并入，Esc 停止`,
  steer: (shortcut) => `立即并入（${shortcut}）`,
  steerButton: "立即并入",
  prioritize: (shortcut) => `优先插队（${shortcut}）`,
  prioritizeButton: "优先插队",
};

const WORK_COMPOSER_COPY_EN: ComposerCopy = {
  idle: "Type a message… (Shift+Enter for a new line)",
  replying: "Replying… Enter queues",
  stoppable: "Replying… Enter queues, Esc stops",
  full: "Queue is full",
  queued: "Queued · sent when the reply ends",
  edit: "Edit",
  recallItem: "Recall queued message to edit",
  remove: "Remove queued message",
  message: "Message",
  stop: "Stop the reply (Esc)",
  stopReason: "Stop the reply",
  queue: "Queue message",
  queueButton: "Queue",
  send: "Send",
  replyingSteer: (shortcut) => `Replying… Enter queues · ${shortcut} merges now`,
  stoppableSteer: (shortcut) => `Replying… Enter queues · ${shortcut} merges now, Esc stops`,
  steer: (shortcut) => `Merge now (${shortcut})`,
  steerButton: "Merge now",
  prioritize: (shortcut) => `Prioritize next (${shortcut})`,
  prioritizeButton: "Prioritize next",
};

export function workComposerCopy(locale: Locale): ComposerCopy {
  return locale === "en" ? WORK_COMPOSER_COPY_EN : WORK_COMPOSER_COPY;
}

const RECENT = "仅显示最近的对话";
const EMPTY = "还没有对话";
const LOADING = "正在加载对话…";
const READ_FAILED = "对话读取失败";
const NOT_FOUND = "任务不存在";
const CHECKING = "正在检查对话可用性";
const CHECK_FAILED = "无法检查对话可用性";
const TERMINAL = new Set(["completed", "failed", "cancelled", "stopped"]);
const CONNECT_FAILED = "连接失败，请检查服务器是否运行。";
const STREAM_LOST = "回复流已断开，服务端可能仍在运行";

/**
 * Who a Work task conversation addresses. The send target and every task
 * hint, in both languages, read this one value, so a later switch to the
 * task Manager changes them together.
 */
const TASK_CONVERSATION_ANSWERER = {
  kind: "planner",
  zh: "规划者",
  en: "Planner",
} as const;

export type TaskConversationHintState =
  | "ready"
  | "unavailable"
  | "ended"
  | "handing_back"
  | "before_start";

/** Work renders Chinese. English is the same answerer's other language. */
const TASK_CONVERSATION_HINTS: Record<TaskConversationHintState, Record<"zh" | "en", (name: string) => string>> = {
  ready: {
    zh: (name) => `发给这个任务正在运行的${name}。它处理完手头这一轮才会看，没有固定回复时间。`,
    en: (name) => `This goes to the ${name} running this task. It looks at the message after it finishes its current turn, and there is no fixed reply time.`,
  },
  unavailable: {
    zh: (name) => `${name}现在没在运行。消息发不出去，也不会把它唤醒。`,
    en: (name) => `The ${name} is not running. The message cannot be sent, and it will not wake the ${name}.`,
  },
  ended: {
    zh: (name) => `任务已结束，这个任务的${name}不再接收消息。`,
    en: (name) => `This task has ended, so its ${name} no longer takes messages.`,
  },
  handing_back: {
    zh: (name) => `任务正在交还，这个任务的${name}暂时不接收消息。`,
    en: (name) => `This task is being handed back, so its ${name} is not taking messages for now.`,
  },
  before_start: {
    zh: (name) => `继续发送会追加到需求。点击「开始」后，这个任务的${name}才会启动。`,
    en: (name) => `Further messages append to the requirement. This task's ${name} starts only after you click Start.`,
  },
};

export function taskConversationAddress(taskId: string): { target: ChatTarget; threadId: string } {
  const kind = TASK_CONVERSATION_ANSWERER.kind;
  return { target: { kind, task_id: taskId }, threadId: `${kind}-${taskId}` };
}

export function taskConversationHint(
  language: "zh" | "en",
  state: TaskConversationHintState = "ready",
): string {
  return TASK_CONVERSATION_HINTS[state][language](TASK_CONVERSATION_ANSWERER[language]);
}

function taskConversationRefusal(status: string): string {
  const state: TaskConversationHintState = TERMINAL.has(status)
    ? "ended"
    : status === "handing_back" ? "handing_back" : "unavailable";
  return taskConversationHint("zh", state);
}

export const clearWorkComposerMemory = clearWorkConversationMemory;

function fromDb(rows: DbChatMessage[]): WorkPaneMessage[] {
  return rows.map((row) => ({
    id: row.message_id,
    role: row.role,
    content: row.content,
    created_at: row.created_at,
  }));
}

export const MAX_THINKING_CHARS = 32_000;

export function appendThinkingDelta(current: string, delta: unknown): string {
  const chunk = typeof delta === "string" ? delta : "";
  if (!chunk) return current;
  const combined = current + chunk;
  if (combined.length <= MAX_THINKING_CHARS) return combined;
  return `…\n${combined.slice(-(MAX_THINKING_CHARS - 2))}`;
}

export function settleLiveTools(tools: LiveToolCall[]): LiveToolCall[] {
  if (!tools.some((tool) => tool.status === "running")) return tools;
  return tools.map((tool) => (tool.status === "running" ? { ...tool, status: "completed" } : tool));
}

export function upsertLiveToolStart(tools: LiveToolCall[], payload: Record<string, unknown>): LiveToolCall[] {
  const id = typeof payload.tool_use_id === "string" ? payload.tool_use_id.trim() : "";
  if (!id) return tools;
  const name = typeof payload.name === "string" && payload.name.trim() ? payload.name.trim() : "tool";
  const label = typeof payload.label === "string" && payload.label.trim() ? payload.label.trim() : name;
  const idx = tools.findIndex((item) => item.tool_use_id === id);
  if (idx >= 0) {
    const existing = tools[idx];
    const next = tools.slice();
    next[idx] = {
      ...existing,
      name: existing.name || name,
      label: label || existing.label || name,
    };
    return next;
  }
  return [...tools, { tool_use_id: id, name, label, status: "running" }];
}

export function mergeLiveToolResult(tools: LiveToolCall[], payload: Record<string, unknown>): LiveToolCall[] {
  const id = typeof payload.tool_use_id === "string" ? payload.tool_use_id.trim() : "";
  if (!id) return tools;
  const name = typeof payload.name === "string" && payload.name.trim() ? payload.name.trim() : "";
  const label = typeof payload.label === "string" && payload.label.trim() ? payload.label.trim() : "";
  const isError = payload.is_error === true;
  const hasResult = payload.result !== undefined && payload.result !== "";
  const incomingStatus: LiveToolCall["status"] = isError ? "error" : hasResult ? "completed" : "running";
  const idx = tools.findIndex((item) => item.tool_use_id === id);
  if (idx >= 0) {
    const existing = tools[idx];
    const next = tools.slice();
    const status = existing.status !== "running" && incomingStatus === "running" ? existing.status : incomingStatus;
    next[idx] = {
      ...existing,
      name: name || existing.name,
      label: label || existing.label || name || existing.name,
      status,
      args: payload.args !== undefined ? payload.args : existing.args,
      result: hasResult || isError ? payload.result : existing.result,
    };
    return next;
  }
  const resolvedName = name || "tool";
  return [
    ...tools,
    {
      tool_use_id: id,
      name: resolvedName,
      label: label || resolvedName,
      status: incomingStatus,
      ...(payload.args !== undefined ? { args: payload.args } : {}),
      ...(hasResult || isError ? { result: payload.result } : {}),
    },
  ];
}

export function thinkingPreviewLine(text: string): string {
  const lines = text.split(/\r?\n/);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const trimmed = lines[i].trim();
    if (trimmed) return trimmed;
  }
  return "";
}

function formatToolDetailValue(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** Fold a turn's stream onto messages. Unknown kinds are not messages. */
function foldStream(messages: WorkPaneMessage[], events: SSEEvent[]): {
  messages: WorkPaneMessage[];
  phase: string;
  thinking: string;
  liveTools: LiveToolCall[];
} {
  const next = messages.map((message) => ({ ...message }));
  let phase = "";
  let thinking = "";
  let liveTools: LiveToolCall[] = [];
  const streaming = () => {
    let row = [...next].reverse().find((message) => message.role === "assistant" && message.streaming);
    if (!row) {
      row = { id: "stream", role: "assistant", content: "", streaming: true };
      next.push(row);
    }
    return row;
  };
  for (const event of events) {
    if (event.kind === "answer.delta") {
      const row = streaming();
      row.content += String(event.payload.text ?? "");
    } else if (event.kind === "answer.thinking") {
      thinking = appendThinkingDelta(thinking, event.payload.delta ?? event.payload.text);
    } else if (event.kind === "agent.tool.start") {
      liveTools = upsertLiveToolStart(liveTools, event.payload);
    } else if (event.kind === "agent.tool") {
      liveTools = mergeLiveToolResult(liveTools, event.payload);
    } else if (event.kind === "answer.final") {
      const row = streaming();
      const text = String(event.payload.text ?? "");
      row.content = text || row.content || "已完成。";
      row.streaming = false;
      row.outcome = event.payload.outcome === "stopped" ? "stopped" : undefined;
      phase = "";
      liveTools = settleLiveTools(liveTools);
    } else if (event.kind === "turn.completed" || event.kind === "turn.failed") {
      liveTools = settleLiveTools(liveTools);
    } else if (event.kind === "agent.phase") {
      phase = String(event.payload.label ?? "");
    }
  }
  return { messages: next, phase, thinking, liveTools };
}

function sendFailure(error: unknown): string {
  if (error instanceof TypeError || !(error instanceof Error)) return CONNECT_FAILED;
  return error.message;
}

const NEAR_BOTTOM = 48;

/** Shows "跳到最新" after new rows arrive while the reader is away from the bottom. */
function useJumpToLatest(
  viewport: { current: HTMLDivElement | null },
  contentSignature: string,
  ownerKey: string,
) {
  const [show, setShow] = useState(false);
  const away = useRef(false);
  const height = useRef<number | null>(null);
  const prevOwnerRef = useRef(ownerKey);
  if (prevOwnerRef.current !== ownerKey) {
    prevOwnerRef.current = ownerKey;
    away.current = false;
    height.current = null;
  }
  useEffect(() => {
    setShow(false);
  }, [ownerKey]);
  useLayoutEffect(() => {
    const element = viewport.current;
    if (!element || element.clientHeight <= 0) return;
    const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
    const atBottom = gap <= NEAR_BOTTOM;
    const previous = height.current;
    height.current = element.scrollHeight;
    if (previous === null) {
      away.current = !atBottom;
      return;
    }
    const grew = element.scrollHeight > previous + 1;
    if (atBottom) {
      away.current = false;
      setShow(false);
    } else if (grew && away.current) setShow(true);
  }, [viewport, contentSignature, ownerKey]);
  useEffect(() => {
    const element = viewport.current;
    if (!element) return;
    const onScroll = () => {
      if (element.clientHeight <= 0) return;
      const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
      away.current = gap > NEAR_BOTTOM;
      if (!away.current) setShow(false);
    };
    element.addEventListener("scroll", onScroll, { passive: true });
    return () => element.removeEventListener("scroll", onScroll);
  }, [viewport, ownerKey]);
  const jump = () => {
    const element = viewport.current;
    if (!element) return;
    element.scrollTop = element.scrollHeight;
    away.current = false;
    height.current = element.scrollHeight;
    setShow(false);
    element.dispatchEvent(new Event("scroll"));
  };
  return { show, jump };
}

/**
 * The Work centre pane. An adapter supplies identity, whether sending is allowed,
 * the shared task, stream events and the send/stop callbacks.
 */
export function WorkConversation(props: WorkConversationProps) {
  const {
    identity, missing, canSend, refusal, detail, messages, events, history, historyError, loadingText, onRetry,
    phase, thinking, liveTools, replying, draft, onDraft, staged, onStaged, inputHistory, onSend, onStop, notice, canStop, stopRefusal,
    canSteer, onSteer, onSteerUnavailable,
  } = props;
  const { locale, tx } = useWorkLocale();
  const ownerKey = identity.kind === "manager"
    ? `${identity.managerId && identity.managerId !== "manager" ? `manager:${identity.managerId}` : "manager"}:${identity.sessionId ?? ""}`
    : `${identity.kind}:${identity.taskId}`;
  const taskAttachmentId = identity.kind === "manager" || missing ? "" : identity.taskId;
  const [taskAttachments, setTaskAttachments] = useState<TaskAttachmentRecord[]>([]);
  const [taskAttachmentsSupported, setTaskAttachmentsSupported] = useState(false);
  const [taskAttachmentsUnavailable, setTaskAttachmentsUnavailable] = useState<string | null>(null);
  const [taskAttachmentsLoading, setTaskAttachmentsLoading] = useState(false);
  const [taskAttachmentsUploading, setTaskAttachmentsUploading] = useState(false);
  const [taskAttachmentsError, setTaskAttachmentsError] = useState("");
  const [taskAttachmentsNotice, setTaskAttachmentsNotice] = useState("");
  const [deletingTaskAttachmentId, setDeletingTaskAttachmentId] = useState<string | null>(null);
  const [downloadingTaskAttachmentId, setDownloadingTaskAttachmentId] = useState<string | null>(null);
  const [taskAttachmentsRevision, setTaskAttachmentsRevision] = useState(0);
  const [taskThumbnails, setTaskThumbnails] = useState<Record<string, string>>({});
  const [previewAttachment, setPreviewAttachment] = useState<{
    record: TaskAttachmentRecord;
    kind: "image" | "text" | "binary";
    content: string;
    loading: boolean;
    error: string;
  } | null>(null);

  useEffect(() => {
    setTaskAttachments([]);
    setTaskAttachmentsSupported(false);
    setTaskAttachmentsUnavailable(null);
    setTaskAttachmentsError("");
    setTaskAttachmentsNotice("");
    setTaskThumbnails({});
    setPreviewAttachment(null);
  }, [taskAttachmentId]);

  useEffect(() => {
    if (!taskAttachmentId) return;
    return subscribeTaskAttachmentsChanged(taskAttachmentId, () => {
      setTaskAttachmentsRevision((n) => n + 1);
    });
  }, [taskAttachmentId]);

  useEffect(() => {
    if (!taskAttachmentId) return;
    const ctrl = new AbortController();
    let live = true;
    setTaskAttachmentsLoading(true);
    fetchTaskAttachments(taskAttachmentId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if (!res || typeof res !== "object" || !Array.isArray(res.attachments)) {
          setTaskAttachmentsSupported(false);
          setTaskAttachments([]);
          setTaskAttachmentsLoading(false);
          return;
        }
        setTaskAttachmentsSupported(true);
        if (res.kind === "unavailable") {
          setTaskAttachments([]);
          setTaskAttachmentsUnavailable(res.reason ?? "workspace_missing");
        } else {
          setTaskAttachments(res.attachments);
          setTaskAttachmentsUnavailable(null);
        }
        setTaskAttachmentsLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        if (err instanceof V1Error && !isMissingOperation(err) && err.status >= 400) {
          setTaskAttachmentsSupported(true);
          setTaskAttachmentsError(errorText(err));
        } else {
          setTaskAttachmentsSupported(false);
          setTaskAttachments([]);
        }
        setTaskAttachmentsLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskAttachmentId, taskAttachmentsRevision]);

  useEffect(() => {
    if (!taskAttachmentId || taskAttachments.length === 0) return;
    const imageRecords = taskAttachments.filter((att) => isImageAttachment(att));
    if (imageRecords.length === 0) return;
    const ctrl = new AbortController();
    let live = true;
    const cachedUpdates: Record<string, string> = {};
    const toFetch: TaskAttachmentRecord[] = [];
    for (const att of imageRecords) {
      if (taskThumbnails[att.attachment_id]) continue;
      const cached = getCachedAttachmentPreview(taskAttachmentId, att.attachment_id);
      if (cached && cached.dataUrl.startsWith("data:image/")) {
        cachedUpdates[att.attachment_id] = cached.dataUrl;
      } else if (att.size_bytes <= TASK_ATTACHMENT_PREVIEW_MAX_BYTES) {
        toFetch.push(att);
      }
    }
    if (Object.keys(cachedUpdates).length > 0) {
      setTaskThumbnails((prev) => ({ ...prev, ...cachedUpdates }));
    }
    for (const att of toFetch.slice(0, 8)) {
      fetchTaskFileRead(taskAttachmentId, att.relative_path, TASK_ATTACHMENT_PREVIEW_MAX_BYTES, ctrl.signal)
        .then((res) => {
          if (!live || ctrl.signal.aborted) return;
          if (res.kind === "ok" && res.encoding === "base64" && res.content.startsWith("data:image/")) {
            rememberAttachmentPreview(taskAttachmentId, att.attachment_id, res.content, res.mime_type || att.mime_type);
            setTaskThumbnails((prev) => ({ ...prev, [att.attachment_id]: res.content }));
          }
        })
        .catch(() => {
          // Keep icon fallback when thumbnail read is unavailable.
        });
    }
    return () => { live = false; ctrl.abort(); };
  }, [taskAttachmentId, taskAttachments, taskThumbnails]);

  const handleUploadTaskFiles = useCallback(async (files: File[]) => {
    if (!taskAttachmentId || files.length === 0 || taskAttachmentsUploading) return;
    setTaskAttachmentsUploading(true);
    setTaskAttachmentsError("");
    setTaskAttachmentsNotice("");
    let uploaded = 0;
    const errors: string[] = [];
    for (const file of files) {
      const filename = file.name?.trim() || `attachment-${Date.now()}.png`;
      if (file.size <= 0) {
        errors.push(tx(`空文件无法上传：${filename}`, `Cannot upload empty file: ${filename}`));
        continue;
      }
      if (file.size > TASK_ATTACHMENT_MAX_BYTES) {
        errors.push(tx(`${filename} 超过 10 MiB 上限`, `${filename} exceeds the 10 MiB limit`));
        continue;
      }
      try {
        const contentBase64 = await readFileToBase64(file);
        const mimeType = file.type || null;
        const res = await uploadTaskAttachment(taskAttachmentId, {
          filename,
          content_base64: contentBase64,
          mime_type: mimeType,
        });
        const record = res.attachment;
        const resolvedMime = record.mime_type || mimeType || "application/octet-stream";
        const dataUrl = `data:${resolvedMime};base64,${contentBase64}`;
        rememberAttachmentPreview(taskAttachmentId, record.attachment_id, dataUrl, resolvedMime);
        if (isImageAttachment(record)) {
          setTaskThumbnails((prev) => ({ ...prev, [record.attachment_id]: dataUrl }));
        }
        setTaskAttachments((prev) => [...prev.filter((item) => item.attachment_id !== record.attachment_id), record]);
        setTaskAttachmentsSupported(true);
        setTaskAttachmentsUnavailable(null);
        uploaded += 1;
      } catch (err: unknown) {
        errors.push(errorText(err));
      }
    }
    if (uploaded > 0) {
      setTaskAttachmentsNotice(tx(`已上传 ${uploaded} 个任务附件`, `Uploaded ${uploaded} task attachment(s)`));
      notifyTaskAttachmentsChanged(taskAttachmentId);
    }
    if (errors.length > 0) {
      setTaskAttachmentsError(errors[0]);
    }
    setTaskAttachmentsUploading(false);
  }, [taskAttachmentId, taskAttachmentsUploading, tx]);

  const handleDeleteTaskAttachment = useCallback(async (att: TaskAttachmentRecord) => {
    if (!taskAttachmentId || deletingTaskAttachmentId) return;
    setDeletingTaskAttachmentId(att.attachment_id);
    setTaskAttachmentsError("");
    setTaskAttachmentsNotice("");
    try {
      await deleteTaskAttachment(taskAttachmentId, att.attachment_id);
      setTaskAttachments((prev) => prev.filter((item) => item.attachment_id !== att.attachment_id));
      setTaskThumbnails((prev) => {
        if (!(att.attachment_id in prev)) return prev;
        const next = { ...prev };
        delete next[att.attachment_id];
        return next;
      });
      setPreviewAttachment((prev) => (prev?.record.attachment_id === att.attachment_id ? null : prev));
      notifyTaskAttachmentsChanged(taskAttachmentId);
    } catch (err: unknown) {
      setTaskAttachmentsError(errorText(err));
    } finally {
      setDeletingTaskAttachmentId(null);
    }
  }, [deletingTaskAttachmentId, taskAttachmentId]);

  const handleDownloadTaskAttachment = useCallback(async (att: TaskAttachmentRecord) => {
    if (!taskAttachmentId || downloadingTaskAttachmentId) return;
    setDownloadingTaskAttachmentId(att.attachment_id);
    setTaskAttachmentsError("");
    setTaskAttachmentsNotice("");
    try {
      const outcome = await downloadTaskAttachment(taskAttachmentId, att);
      if (!outcome.ok) {
        setTaskAttachmentsNotice(
          tx(
            `该二进制附件暂不支持浏览器直下，请在工作区路径 ${att.relative_path} 打开。`,
            `Direct download is unavailable for this binary file; open ${att.relative_path} in the workspace.`,
          ),
        );
      }
    } catch (err: unknown) {
      setTaskAttachmentsError(errorText(err));
    } finally {
      setDownloadingTaskAttachmentId(null);
    }
  }, [downloadingTaskAttachmentId, taskAttachmentId, tx]);

  const handlePreviewTaskAttachment = useCallback(async (att: TaskAttachmentRecord) => {
    if (!taskAttachmentId) return;
    const cached = getCachedAttachmentPreview(taskAttachmentId, att.attachment_id);
    if (cached && isImageAttachment(att)) {
      setPreviewAttachment({ record: att, kind: "image", content: cached.dataUrl, loading: false, error: "" });
      return;
    }
    setPreviewAttachment({ record: att, kind: isImageAttachment(att) ? "image" : "text", content: "", loading: true, error: "" });
    try {
      const res = await fetchTaskFileRead(taskAttachmentId, att.relative_path, TASK_ATTACHMENT_PREVIEW_MAX_BYTES);
      if (res.kind !== "ok") {
        setPreviewAttachment({
          record: att,
          kind: "binary",
          content: "",
          loading: false,
          error: tx("暂时无法读取附件预览。", "Unable to read attachment preview."),
        });
        return;
      }
      if (res.encoding === "base64" && res.content.startsWith("data:image/")) {
        rememberAttachmentPreview(taskAttachmentId, att.attachment_id, res.content, res.mime_type || att.mime_type);
        setTaskThumbnails((prev) => ({ ...prev, [att.attachment_id]: res.content }));
        setPreviewAttachment({ record: att, kind: "image", content: res.content, loading: false, error: "" });
        return;
      }
      if (res.encoding === "utf-8" && !res.binary) {
        setPreviewAttachment({ record: att, kind: "text", content: res.content, loading: false, error: "" });
        return;
      }
      setPreviewAttachment({ record: att, kind: "binary", content: "", loading: false, error: "" });
    } catch (err: unknown) {
      setPreviewAttachment({ record: att, kind: "binary", content: "", loading: false, error: errorText(err) });
    }
  }, [taskAttachmentId, tx]);

  const referenceTaskAttachment = useCallback((att: TaskAttachmentRecord) => {
    const token = `@${att.relative_path}`;
    const next = draft.trim() ? `${draft.trimEnd()} ${token}` : token;
    onDraft(next);
  }, [draft, onDraft]);

  const showTaskAttachmentsStrip = Boolean(
    taskAttachmentId
    && taskAttachmentsSupported
    && (
      taskAttachments.length > 0
      || taskAttachmentsUploading
      || Boolean(taskAttachmentsError)
      || Boolean(taskAttachmentsNotice)
      || Boolean(previewAttachment)
    ),
  );
  const folded = useMemo(
    () => (missing ? { messages: [] as WorkPaneMessage[], phase: "", thinking: "", liveTools: [] as LiveToolCall[] } : foldStream(messages, events ?? [])),
    [missing, messages, events],
  );
  const shownPhase = phase || folded.phase;
  const shownThinking = thinking ?? folded.thinking;
  const shownLiveTools = liveTools ?? folded.liveTools;
  const shown = folded.messages;
  const threadStorageKey = useMemo(() => workConversationKey(identity), [
    identity.kind,
    identity.kind === "manager" ? identity.managerId : identity.taskId,
    identity.sessionId,
  ]);
  const contentSignature = useMemo(() => {
    const first = shown[0];
    const last = shown[shown.length - 1];
    const lastRecord = props.records?.[props.records.length - 1];
    return [
      history,
      shown.length,
      first?.id ?? "",
      last?.id ?? "",
      last?.content.length ?? 0,
      props.records?.length ?? 0,
      lastRecord ? `${lastRecord.source}:${lastRecord.id}:${"result" in lastRecord && lastRecord.result !== undefined ? 1 : 0}` : "",
    ].join("|");
  }, [history, shown, props.records]);
  const position = useWorkConversationViewport(
    identity,
    history === "ready" || history === "empty" || messages.length > 0,
    contentSignature,
  );
  const [viewportEl, setViewportEl] = useState<HTMLDivElement | null>(null);
  const setViewportRef = useCallback((node: HTMLDivElement | null) => {
    position.viewport.current = node;
    setViewportEl(node);
  }, [position.viewport]);
  const jump = useJumpToLatest(position.viewport, contentSignature, ownerKey);
  const getMessageKey = useCallback((message: WorkPaneMessage) => `message:${message.id}`, []);
  const [thinkingExpanded, setThinkingExpanded] = useState(false);
  const [expandedToolId, setExpandedToolId] = useState<string | null>(null);
  const prevReplyingRef = useRef(Boolean(replying));
  useEffect(() => {
    setThinkingExpanded(false);
    setExpandedToolId(null);
  }, [ownerKey]);
  useEffect(() => {
    if (prevReplyingRef.current && !replying) {
      setThinkingExpanded(false);
    }
    prevReplyingRef.current = Boolean(replying);
  }, [replying]);
  useEffect(() => {
    if (!shownThinking) setThinkingExpanded(false);
  }, [shownThinking]);
  useEffect(() => {
    if (expandedToolId && !shownLiveTools.some((tool) => tool.tool_use_id === expandedToolId)) {
      setExpandedToolId(null);
    }
  }, [expandedToolId, shownLiveTools]);
  const loaded = history === "ready" || history === "empty";
  const managerBotId = identity.kind === "manager" ? (identity.managerId?.trim() || "manager") : "";
  const [remoteOnboarding, setRemoteOnboarding] = useState<BotOnboardingStateView | null>(null);
  const shouldFetchOnboarding = Boolean(
    !missing
    && loaded
    && identity.kind === "manager"
    && managerBotId
    && props.onboardingState === undefined
    && props.inlineVisualsEnabled === undefined,
  );
  useEffect(() => {
    if (!shouldFetchOnboarding) return;
    const ctrl = new AbortController();
    let alive = true;
    void fetchBotOnboardingState(managerBotId, undefined, ctrl.signal)
      .then((res) => {
        if (alive) setRemoteOnboarding(res);
      })
      .catch(() => {
        // Default-off and silent on unavailable endpoints or unmocked test harnesses.
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [shouldFetchOnboarding, managerBotId]);

  const effectiveOnboarding = props.onboardingState !== undefined ? props.onboardingState : remoteOnboarding;
  const effectiveInlineVisuals = props.inlineVisualsEnabled ?? effectiveOnboarding?.inline_visuals_enabled ?? false;
  const showOnboardingCards = Boolean(
    identity.kind === "manager" && effectiveOnboarding?.chat_onboarding_enabled,
  );

  const trackArtifacts = Boolean(!missing && (props.onOpenArtifact || props.onArtifactsChange));
  const artifactCollection = useMemo(
    () => (trackArtifacts ? extractArtifactsFromMessages(shown) : null),
    [trackArtifacts, shown],
  );
  const lastArtifactSigRef = useRef<string | null>(null);
  useEffect(() => {
    if (!props.onArtifactsChange || !artifactCollection) return;
    const keySig = `${ownerKey}::${artifactCollection.signature}`;
    if (lastArtifactSigRef.current === keySig) return;
    lastArtifactSigRef.current = keySig;
    props.onArtifactsChange(artifactCollection);
  }, [artifactCollection, ownerKey, props.onArtifactsChange]);

  if (missing) return <p role="status" data-identity={ownerKey}>{tx(NOT_FOUND, "Task not found")}</p>;
  const managerSessionId = identity.kind === "manager" ? (identity.sessionId?.trim() ?? "") : "";
  const streamingAssistant = [...shown].reverse().find((m) => m.role === "assistant" && m.streaming);
  const awaitingFirstChunk = Boolean(
    replying && (!streamingAssistant || streamingAssistant.content.trim().length === 0),
  );
  const hasThinking = shownThinking.trim().length > 0;
  const hasLiveTools = shownLiveTools.length > 0;
  const isThinkingLive = Boolean(replying && hasThinking && awaitingFirstChunk);
  const thinkingPreview = hasThinking ? thinkingPreviewLine(shownThinking) : "";
  const expandedTool = expandedToolId ? shownLiveTools.find((tool) => tool.tool_use_id === expandedToolId) ?? null : null;
  const optimisticStageLabel = awaitingFirstChunk && !shownPhase && !hasThinking && !hasLiveTools
    ? (streamingAssistant ? tx("思考中…", "Thinking…") : tx("连接中…", "Connecting…"))
    : "";

  return (
    <section
      aria-label="对话"
      data-identity={ownerKey}
      data-task-status={detail?.status ?? ""}
      data-turn-state={props.turnState}
      className="flex h-full min-h-0 flex-1 flex-col"
    >
      {managerSessionId && (
        <div
          data-manager-conversation-header=""
          className="flex shrink-0 items-center justify-end border-b border-border/60 bg-background/80 px-5 py-1.5"
        >
          <div className="mx-auto flex w-full max-w-3xl items-center justify-end">
            <CliSessionRelayBar sessionId={managerSessionId} onSynced={onRetry} />
          </div>
        </div>
      )}
      <div className="relative flex min-h-0 flex-1 flex-col">
      <div ref={setViewportRef} aria-label="对话历史" className="min-h-0 flex-1 overflow-y-auto px-5 py-6 [overflow-anchor:none]">
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-4">
        {history === "loading" && shown.length === 0 && <p role="status" className="text-sm text-muted-foreground">{loadingText ?? LOADING}</p>}
        {history === "error" && (
          <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
            <span>{READ_FAILED} {historyError}</span>
            <Button type="button" variant="outline" size="sm" onClick={onRetry}>重试</Button>
          </p>
        )}
        {props.banner && <p role="status" className="text-sm text-muted-foreground">{props.banner}</p>}
        {(props.earlier === "ready" || props.earlier === "loading" || props.earlier === "error") && (
          <div className="flex flex-wrap items-center gap-2">
            {props.earlier === "error" && <p role="alert" className="text-sm text-destructive">更早的对话读取失败 {props.earlierError}</p>}
            <Button type="button" variant="outline" size="sm" disabled={props.earlier === "loading"} onClick={props.onLoadEarlier}>
              {props.earlier === "loading" ? "正在加载更早对话…" : "加载更早对话"}
            </Button>
          </div>
        )}
        {loaded && props.earlier === undefined && (
          <p className="text-center text-xs text-muted-foreground/75">{tx(RECENT, "Showing recent messages only")}</p>
        )}
        {loaded && shown.length === 0 && <p role="status" className="text-center text-sm text-muted-foreground">{EMPTY}</p>}
        {props.task ? (
          <WorkActivityFeed
            identity={identity}
            task={props.task}
            messages={shown}
            onGateChanged={props.onGateChanged}
            liveWorkers={props.liveWorkers}
            records={props.records}
            dividerBefore={position.divider}
            onOpenArtifact={props.onOpenArtifact}
            artifactsByMessage={artifactCollection?.byMessage}
            inlineVisualsEnabled={effectiveInlineVisuals}
            scrollElement={viewportEl}
          />
        ) : (history !== "error" || shown.length > 0) && (
          <VirtualizedFeedList
            items={shown}
            getKey={getMessageKey}
            scrollElement={viewportEl}
            threadKey={threadStorageKey}
            renderItem={(message) => (
              <div
                key={message.id}
                data-feed-key={`message:${message.id}`}
                data-row-time={Date.parse(message.created_at ?? "") || undefined}
                className="shrink-0"
              >
                {position.divider === `message:${message.id}` && <WorkSinceAway />}
                <WorkMessageRow
                  message={message}
                  onFork={identity.kind === "manager" ? props.onForkFromMessage : undefined}
                  onOpenArtifact={props.onOpenArtifact}
                  messageArtifacts={artifactCollection?.byMessage.get(message.id)}
                  inlineVisualsEnabled={effectiveInlineVisuals}
                />
              </div>
            )}
          />
        )}
        {showOnboardingCards && effectiveOnboarding?.soul_draft && (
          <InlineSoulDraftCard
            draft={effectiveOnboarding.soul_draft}
            readOnly={!canSend}
            onApplied={() =>
              setRemoteOnboarding((prev) =>
                prev ? { ...prev, onboarding_state: "completed", soul_draft: null } : prev,
              )
            }
            onDismissed={() =>
              setRemoteOnboarding((prev) =>
                prev ? { ...prev, onboarding_state: "dismissed", soul_draft: null } : prev,
              )
            }
          />
        )}
        {showOnboardingCards && effectiveOnboarding && effectiveOnboarding.setup_cards.length > 0 && (
          <InlineSetupCardList
            botId={effectiveOnboarding.bot_id}
            cards={effectiveOnboarding.setup_cards}
            readOnly={!canSend}
            onDismissed={(cardId) =>
              setRemoteOnboarding((prev) =>
                prev
                  ? { ...prev, setup_cards: prev.setup_cards.filter((c) => c.card_id !== cardId) }
                  : prev,
              )
            }
          />
        )}
        </div>
      </div>
      <SelectionQuoteButton
        containerRef={position.viewport}
        disabled={!canSend}
        onQuote={(quoted) => {
          const next = draft.trim() ? `${draft.trimEnd()}\n\n${quoted}` : quoted;
          onDraft(next);
        }}
      />
      {jump.show && <Button type="button" variant="outline" size="sm" className="absolute bottom-3 right-5 z-10 rounded-full shadow-sm" onClick={jump.jump}>跳到最新</Button>}
      </div>
      <div className="shrink-0 px-5 pb-4 pt-2">
        <div className="mx-auto w-full max-w-3xl space-y-2">
        {refusal && <p role="status" className="px-1 text-xs text-muted-foreground">{refusal}</p>}
        {shownPhase && <p role="status" data-phase={shownPhase} className="px-1 text-xs text-muted-foreground">{shownPhase}</p>}
        {hasThinking && (
          <div
            data-thinking-strip=""
            className="overflow-hidden rounded-lg border border-border/60 bg-muted/25 text-xs text-muted-foreground"
          >
            <button
              type="button"
              data-thinking-toggle=""
              aria-expanded={thinkingExpanded}
              onClick={() => setThinkingExpanded((prev) => !prev)}
              className="flex w-full min-w-0 items-center gap-1.5 px-2.5 py-1.5 text-left transition-colors hover:bg-muted/45 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
            >
              <Brain
                className={`h-3.5 w-3.5 shrink-0 ${isThinkingLive ? "text-primary/80 motion-safe:animate-pulse" : "text-muted-foreground"}`}
                aria-hidden="true"
              />
              <span className="shrink-0 font-medium text-foreground/80">
                {isThinkingLive ? tx("思考中", "Thinking") : tx("思考过程", "Thought")}
              </span>
              {!thinkingExpanded && thinkingPreview && (
                <span
                  data-thinking-preview=""
                  className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted-foreground/85"
                >
                  {thinkingPreview}
                </span>
              )}
              {thinkingExpanded ? (
                <ChevronDown className="ml-auto h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              ) : (
                <ChevronRight className="ml-auto h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              )}
            </button>
            {thinkingExpanded && (
              <div
                data-thinking-content=""
                className="max-h-48 overflow-y-auto border-t border-border/50 px-3 py-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-muted-foreground [overflow-wrap:anywhere]"
              >
                {shownThinking}
              </div>
            )}
          </div>
        )}
        {hasLiveTools && (
          <div data-live-tools="" className="space-y-1.5 px-0.5">
            <div className="flex flex-wrap items-center gap-1.5">
              {shownLiveTools.map((tool) => {
                const isRunning = tool.status === "running";
                const isError = tool.status === "error";
                const hasDetails = tool.args !== undefined || tool.result !== undefined;
                const isExpanded = expandedToolId === tool.tool_use_id;
                const statusText = isRunning
                  ? tx("运行中", "Running")
                  : isError
                    ? tx("失败", "Failed")
                    : tx("完成", "Done");
                return (
                  <button
                    key={tool.tool_use_id}
                    type="button"
                    data-live-tool={tool.tool_use_id}
                    data-live-tool-status={tool.status}
                    aria-expanded={hasDetails ? isExpanded : undefined}
                    disabled={!hasDetails}
                    onClick={() => {
                      if (!hasDetails) return;
                      setExpandedToolId((prev) => (prev === tool.tool_use_id ? null : tool.tool_use_id));
                    }}
                    className={`inline-flex max-w-full items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-default pointer-coarse:min-h-11 ${
                      isRunning
                        ? "border-primary/35 bg-primary/10 text-foreground"
                        : isError
                          ? "border-destructive/40 bg-destructive/10 text-destructive"
                          : "border-border/70 bg-muted/35 text-muted-foreground hover:bg-muted/60 hover:text-foreground"
                    }`}
                  >
                    {isRunning ? (
                      <Loader2 className="h-3 w-3 shrink-0 text-primary motion-safe:animate-spin" aria-hidden="true" />
                    ) : isError ? (
                      <AlertCircle className="h-3 w-3 shrink-0 text-destructive" aria-hidden="true" />
                    ) : (
                      <CheckCircle2 className="h-3 w-3 shrink-0 text-success" aria-hidden="true" />
                    )}
                    <span className="truncate">{tool.label || tool.name}</span>
                    <span className="sr-only">({statusText})</span>
                  </button>
                );
              })}
            </div>
            {expandedTool && (
              <div
                data-live-tool-detail={expandedTool.tool_use_id}
                className="max-h-40 space-y-1.5 overflow-y-auto rounded-lg border border-border/60 bg-card/70 p-2.5 font-mono text-[11px] text-muted-foreground"
              >
                <div className="flex items-center justify-between gap-2 text-foreground">
                  <span className="truncate font-medium">{expandedTool.label || expandedTool.name}</span>
                  <button
                    type="button"
                    aria-label={tx("关闭工具详情", "Close tool details")}
                    onClick={() => setExpandedToolId(null)}
                    className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                  >
                    <X className="h-3 w-3" aria-hidden="true" />
                  </button>
                </div>
                {expandedTool.args !== undefined && expandedTool.args !== "" && (
                  <pre className="whitespace-pre-wrap [overflow-wrap:anywhere]">{formatToolDetailValue(expandedTool.args)}</pre>
                )}
                {expandedTool.result !== undefined && expandedTool.result !== "" && (
                  <pre className="border-t border-border/50 pt-1.5 whitespace-pre-wrap text-foreground/85 [overflow-wrap:anywhere]">
                    {formatToolDetailValue(expandedTool.result)}
                  </pre>
                )}
              </div>
            )}
          </div>
        )}
        {optimisticStageLabel && (
          <div role="status" data-optimistic-stage="" className="px-1">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-border/70 bg-muted/40 px-2.5 py-0.5 text-[11px] font-medium text-muted-foreground">
              <Loader2 className="h-3 w-3 animate-spin text-primary" aria-hidden="true" />
              <span>{optimisticStageLabel}</span>
            </span>
          </div>
        )}
        {showTaskAttachmentsStrip && (
          <div
            data-work-task-attachments=""
            aria-label={tx("任务工作区附件", "Task workspace attachments")}
            className="space-y-1.5 rounded-xl border border-border/75 bg-muted/25 p-2 text-xs"
          >
            <div className="flex items-center justify-between gap-2 px-0.5 text-[11px] text-muted-foreground">
              <span className="inline-flex items-center gap-1 font-medium text-foreground/90">
                <Paperclip className="h-3 w-3 text-primary/80" aria-hidden="true" />
                <span>{tx("任务附件", "Task attachments")}</span>
                <span className="tabular-nums text-muted-foreground">({taskAttachments.length})</span>
              </span>
              {(taskAttachmentsLoading || taskAttachmentsUploading) && (
                <span role="status" className="inline-flex items-center gap-1 text-[11px] text-muted-foreground">
                  <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                  <span>{taskAttachmentsUploading ? tx("上传中…", "Uploading…") : tx("加载中…", "Loading…")}</span>
                </span>
              )}
            </div>

            {taskAttachmentsError && (
              <p role="alert" className="rounded bg-destructive/10 px-2 py-1 text-[11px] text-destructive">
                {taskAttachmentsError}
              </p>
            )}

            {taskAttachmentsNotice && !taskAttachmentsError && (
              <p role="status" className="rounded bg-muted/60 px-2 py-1 text-[11px] text-muted-foreground">
                {taskAttachmentsNotice}
              </p>
            )}

            {taskAttachments.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {taskAttachments.map((att) => {
                  const thumb = taskThumbnails[att.attachment_id];
                  const typeLabel = formatAttachmentTypeLabel(att.mime_type, att.filename);
                  const isDeleting = deletingTaskAttachmentId === att.attachment_id;
                  const isDownloading = downloadingTaskAttachmentId === att.attachment_id;
                  return (
                    <div
                      key={att.attachment_id}
                      data-work-task-attachment={att.attachment_id}
                      className="flex max-w-full items-center gap-1.5 rounded-lg border border-border/80 bg-card px-2 py-1"
                    >
                      {thumb ? (
                        <img
                          src={thumb}
                          alt={att.filename}
                          className="h-7 w-7 shrink-0 rounded border border-border/60 object-cover"
                        />
                      ) : isImageAttachment(att) ? (
                        <FileImage className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                      ) : (
                        <FileText className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                      )}
                      <div className="max-w-[11rem] min-w-0">
                        <div className="truncate font-mono text-[11px] font-medium text-foreground" title={att.relative_path}>
                          {att.filename}
                        </div>
                        <div className="flex items-center gap-1 text-[10px] text-muted-foreground">
                          <span className="rounded bg-muted px-1 py-0 text-[9px] font-medium uppercase">{typeLabel}</span>
                          <span className="tabular-nums">{formatBytes(att.size_bytes)}</span>
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-0.5">
                        <button
                          type="button"
                          data-preview-task-attachment={att.attachment_id}
                          aria-label={tx(`预览附件 ${att.filename}`, `Preview attachment ${att.filename}`)}
                          title={tx("预览附件", "Preview attachment")}
                          onClick={() => void handlePreviewTaskAttachment(att)}
                          className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <Eye className="h-3 w-3" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          data-reference-task-attachment={att.attachment_id}
                          disabled={!canSend}
                          aria-label={tx(`引用附件 @${att.relative_path}`, `Reference attachment @${att.relative_path}`)}
                          title={tx(`引用到输入框 (@${att.relative_path})`, `Insert @${att.relative_path} in draft`)}
                          onClick={() => referenceTaskAttachment(att)}
                          className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-primary disabled:opacity-40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <AtSign className="h-3 w-3" aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          data-download-task-attachment={att.attachment_id}
                          disabled={isDownloading}
                          aria-label={tx(`下载附件 ${att.filename}`, `Download attachment ${att.filename}`)}
                          title={tx("下载附件", "Download attachment")}
                          onClick={() => void handleDownloadTaskAttachment(att)}
                          className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          {isDownloading ? (
                            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                          ) : (
                            <Download className="h-3 w-3" aria-hidden="true" />
                          )}
                        </button>
                        <button
                          type="button"
                          data-delete-task-attachment={att.attachment_id}
                          disabled={isDeleting}
                          aria-label={tx(`删除附件 ${att.filename}`, `Delete attachment ${att.filename}`)}
                          title={tx("删除附件", "Delete attachment")}
                          onClick={() => void handleDeleteTaskAttachment(att)}
                          className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-destructive disabled:opacity-40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          {isDeleting ? (
                            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                          ) : (
                            <Trash2 className="h-3 w-3" aria-hidden="true" />
                          )}
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {previewAttachment && (
              <div
                data-task-attachment-preview=""
                className="rounded-lg border border-border/80 bg-background p-2"
              >
                <div className="mb-1.5 flex items-center justify-between gap-2">
                  <span className="truncate font-mono text-[11px] font-medium text-foreground">
                    {previewAttachment.record.filename}
                  </span>
                  <button
                    type="button"
                    aria-label={tx("关闭附件预览", "Close attachment preview")}
                    onClick={() => setPreviewAttachment(null)}
                    className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
                  >
                    <X className="h-3 w-3" aria-hidden="true" />
                  </button>
                </div>
                {previewAttachment.loading ? (
                  <p role="status" className="text-[11px] text-muted-foreground">{tx("正在加载预览…", "Loading preview…")}</p>
                ) : previewAttachment.error ? (
                  <p role="alert" className="text-[11px] text-destructive">{previewAttachment.error}</p>
                ) : previewAttachment.kind === "image" && previewAttachment.content ? (
                  <img
                    src={previewAttachment.content}
                    alt={previewAttachment.record.filename}
                    className="max-h-48 max-w-full rounded border border-border/70 object-contain"
                  />
                ) : previewAttachment.kind === "text" ? (
                  <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded bg-muted/40 p-2 font-mono text-[11px] text-foreground">
                    {previewAttachment.content}
                  </pre>
                ) : (
                  <p className="text-[11px] text-muted-foreground">
                    {tx(
                      `二进制文件（${formatBytes(previewAttachment.record.size_bytes)}），已保存在 ${previewAttachment.record.relative_path}。`,
                      `Binary file (${formatBytes(previewAttachment.record.size_bytes)}), stored at ${previewAttachment.record.relative_path}.`,
                    )}
                  </p>
                )}
              </div>
            )}
          </div>
        )}
        <ChatComposer
          key={ownerKey}
          draft={draft}
          onDraft={onDraft}
          staged={staged}
          onStaged={onStaged}
          history={inputHistory ?? historyFrom(shown)}
          replying={replying ?? false}
          canStop={canStop ?? false}
          stopRefusal={stopRefusal}
          canSteer={canSteer}
          onSteer={onSteer ? (text, rollback) => { onSteer(text, rollback); position.afterSend(); } : undefined}
          onSteerUnavailable={onSteerUnavailable}
          steerFallback={Boolean(onSteer)}
          {...(identity.kind === "manager" ? {
            attachmentsEnabled: true,
            autocompleteMode: "manager" as const,
            footerLeft: (
              <ComposerProfilePill
                managerId={identity.managerId ?? "manager"}
                sessionId={identity.sessionId}
                disabled={!canSend}
              />
            ),
          } : {
            autocompleteMode: "task" as const,
            ...(taskAttachmentId && taskAttachmentsSupported && !taskAttachmentsUnavailable
              ? {
                  onUploadFiles: handleUploadTaskFiles,
                  uploadBusy: taskAttachmentsUploading,
                }
              : {}),
          })}
          mentions={props.mentions}
          onSend={(text, attachments) => {
            if (attachments?.length) onSend(text, attachments);
            else onSend(text);
            position.afterSend();
          }}
          onStop={onStop ?? (() => {})}
          notice={notice}
          disabled={!canSend}
          controls="neutral"
          copy={workComposerCopy(locale)}
        />
        </div>
      </div>
    </section>
  );
}

/** Manager adapter mounts only while the Work page selects a Manager (default or fleet). */
export function ManagerWorkConversation(
  props: UseWorkManagerConversationOptions & {
    mentions?: ComposerMentionItem[];
    onForkFromMessage?: (message: WorkPaneMessage, sessionId: string) => void | Promise<void>;
    onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
    onArtifactsChange?: (collection: ArtifactCollection) => void;
  } = {},
) {
  const { mentions, onForkFromMessage, onOpenArtifact, onArtifactsChange, ...hookOptions } = props;
  const conversation = useWorkManagerConversation(hookOptions);
  const currentSessionId = conversation.identity.kind === "manager" ? (conversation.identity.sessionId ?? "") : "";
  return (
    <WorkConversation
      {...conversation}
      mentions={mentions}
      onOpenArtifact={onOpenArtifact}
      onArtifactsChange={onArtifactsChange}
      onForkFromMessage={
        onForkFromMessage && currentSessionId
          ? (message) => void onForkFromMessage(message, currentSessionId)
          : undefined
      }
    />
  );
}

/** Task-thread adapter. The Work page mounts it only while `tasks.conversations.enabled` is on. */
export function TaskWorkConversation(
  props: TaskConversationInput & {
    liveWorkers?: LiveWorkerSummary[];
    mentions?: ComposerMentionItem[];
    onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
    onArtifactsChange?: (collection: ArtifactCollection) => void;
  },
) {
  const { liveWorkers, mentions, onOpenArtifact, onArtifactsChange, ...hookOptions } = props;
  return (
    <WorkConversation
      {...useWorkTaskConversation(hookOptions)}
      liveWorkers={liveWorkers}
      mentions={mentions}
      onOpenArtifact={onOpenArtifact}
      onArtifactsChange={onArtifactsChange}
    />
  );
}

/**
 * Adapter for one selected task. The thread, send target and composer hints
 * come from the task answerer. There is no Stop and no turn poll.
 */
export function PlannerWorkConversation({
  taskId,
  detail = null,
  task,
  liveWorkers,
  onGateChanged,
  missing = false,
  onOpenArtifact,
  onArtifactsChange,
}: {
  taskId: string;
  detail?: WorkConversationDetail | null;
  task?: TaskDetail;
  liveWorkers?: LiveWorkerSummary[];
  onGateChanged?: (gate: UserGate) => void;
  missing?: boolean;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  onArtifactsChange?: (collection: ArtifactCollection) => void;
}) {
  const identity: WorkIdentity = { kind: "planner", taskId };
  const taskRef = useRef(taskId);
  taskRef.current = taskId;
  const gen = useRef(0);
  const genTask = useRef(taskId);
  if (genTask.current !== taskId) {
    genTask.current = taskId;
    gen.current += 1;
  }
  const reply = useReplyStream(() => ({ id: taskRef.current, threadId: taskConversationAddress(taskRef.current).threadId }));
  const replyRef = useRef(reply);
  replyRef.current = reply;

  const conversation = useWorkConversationState(identity);
  const { store, key: cacheKey } = conversation;
  const shownDraft = missing ? "" : conversation.value.draft;
  const shownStaged = missing ? [] : conversation.value.staged;
  const draftRef = useRef(shownDraft);
  const stagedRef = useRef(shownStaged);
  draftRef.current = shownDraft;
  stagedRef.current = shownStaged;
  const setDraft = (next: string | ((value: string) => string)) => {
    const value = typeof next === "function" ? next(draftRef.current) : next;
    draftRef.current = value;
    conversation.setDraft(value);
  };
  const setStaged = (next: string[]) => {
    stagedRef.current = next;
    conversation.setStaged(next);
  };
  const cached = missing ? undefined : store.cached(cacheKey);
  const [live, setLive] = useState({
    taskId,
    messages: cached?.messages ?? [] as WorkPaneMessage[],
    history: (missing ? "empty" : cached?.messagesLoaded ? (cached.messages.length ? "ready" : "empty") : "loading") as WorkConversationProps["history"],
    historyError: "",
    phase: "",
    thinking: "",
    liveTools: [] as LiveToolCall[],
    notice: "",
    replying: false,
    canSteer: false,
  });
  if (live.taskId !== taskId) {
    setLive({
      taskId,
      messages: cached?.messages ?? [],
      history: missing ? "empty" : cached?.messagesLoaded ? (cached.messages.length ? "ready" : "empty") : "loading",
      historyError: "",
      phase: "",
      thinking: "",
      liveTools: [],
      notice: "",
      replying: false,
      canSteer: false,
    });
  }
  const liveRef = useRef(live);
  liveRef.current = live.taskId === taskId ? live : {
    taskId, messages: cached?.messages ?? [], history: "loading" as const, historyError: "", phase: "", thinking: "", liveTools: [], notice: "", replying: false, canSteer: false,
  };

  const [availability, setAvailability] = useState({ canSend: false, reason: missing ? "" : CHECKING });
  const availTask = useRef(taskId);
  let availabilityView = availability;
  if (availTask.current !== taskId) {
    availTask.current = taskId;
    availabilityView = { canSend: false, reason: missing ? "" : CHECKING };
    setAvailability(availabilityView);
  }
  const canSendRef = useRef(false);
  canSendRef.current = availabilityView.canSend && !missing;
  const [retry, setRetry] = useState(0);
  const sendGen = useRef(0);
  const finalSeen = useRef(false);
  const sendRef = useRef<(text: string) => void>(() => {});
  const steersRef = useRef<Set<() => void>>(new Set());
  const backgroundActive = detail?.group === "in_progress" || detail?.group === "needs_you";
  const taskStatus = detail?.status;

  useEffect(() => () => {
    if (!missing && liveRef.current.taskId === taskId && liveRef.current.history !== "loading" && liveRef.current.messages.length > 0) {
      store.cache(cacheKey, { messages: liveRef.current.messages });
    }
    replyRef.current.cancel();
    for (const cancel of [...steersRef.current]) cancel();
    steersRef.current.clear();
  }, [taskId, missing, store, cacheKey]);

  useEffect(() => {
    if (missing) return;
    const ctrl = new AbortController();
    const turn = gen.current;
    setAvailability({ canSend: false, reason: CHECKING });
    fetchChatTargets(ctrl.signal).then((targets) => {
      if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId) return;
      const address = taskConversationAddress(taskId);
      const party = targets.find((target) => target.kind === address.target.kind && target.task_id === taskId);
      const status = taskStatus ?? party?.status ?? "";
      // can_send is whether this task's planner process is running, not the reported task status.
      // A waiting task still accepts a message when its planner is running; a stopped planner is not woken.
      setAvailability({
        canSend: party?.can_send ?? false,
        reason: party?.can_send ? taskConversationHint("zh", "ready") : taskConversationRefusal(status),
      });
    }).catch((error: unknown) => {
      if (ctrl.signal.aborted || turn !== gen.current || (error instanceof Error && error.name === "AbortError")) return;
      const reason = errorText(error).trim();
      setAvailability({ canSend: false, reason: reason || CHECK_FAILED });
    });
    return () => ctrl.abort();
  }, [taskId, missing, backgroundActive, taskStatus]);

  useEffect(() => {
    if (missing) return;
    const ctrl = new AbortController();
    const turn = gen.current;
    const sent = sendGen.current;
    setLive((current) => current.taskId !== taskId ? current : { ...current, history: store.cached(cacheKey)?.messagesLoaded ? current.history : "loading", historyError: "" });
    fetchChatMessages(taskConversationAddress(taskId).threadId, ctrl.signal).then((rows) => {
      if (ctrl.signal.aborted || turn !== gen.current || taskRef.current !== taskId) return;
      if (!Array.isArray(rows)) throw new Error("服务器返回了无效的对话消息。");
      if (sent !== sendGen.current) return;
      setLive((current) => current.taskId !== taskId ? current : {
        ...current,
        messages: fromDb(rows),
        history: rows.length === 0 ? "empty" : "ready",
        historyError: "",
      });
    }).catch((error: unknown) => {
      if (ctrl.signal.aborted || turn !== gen.current || (error instanceof Error && error.name === "AbortError")) return;
      setLive((current) => current.taskId !== taskId ? current : {
        ...current,
        history: "error",
        historyError: `${current.messages.length ? "刷新失败：" : ""}${errorText(error)}`,
      });
    });
    return () => ctrl.abort();
  }, [taskId, missing, retry]);

  useEffect(() => {
    if (live.taskId !== taskId || missing || live.history === "loading") return;
    if (live.messages.some((message) => message.streaming)) return;
    store.cache(cacheKey, { messages: live.messages });
    const history = historyFrom(live.messages);
    if (history.length) conversation.rememberHistory(history);
  }, [live.taskId, live.history, live.messages, taskId, missing, store, cacheKey]);

  const restoreDraft = (extra: string[] = []) => {
    const list = [...extra, ...stagedRef.current];
    if (list.length === 0) return;
    setDraft((value) => pullBack(list, value));
    setStaged([]);
  };

  const send = (text: string) => {
    if (!text.trim() || !canSendRef.current || missing || taskRef.current !== taskId) return;
    const turn = gen.current;
    const { threadId: sid, target } = taskConversationAddress(taskId);
    sendGen.current += 1;
    finalSeen.current = false;
    reply.cancel();
    const id = randomId();
    const assistantId = `${id}:reply`;
    const created_at = new Date().toISOString();
    setLive((current) => ({
      ...current,
      taskId,
      history: current.history === "loading" ? "ready" : current.history === "empty" ? "ready" : current.history,
      notice: "",
      phase: "",
      thinking: "",
      liveTools: [],
      replying: true,
      canSteer: false,
      messages: [
        ...current.messages,
        { id, role: "user", content: text, created_at },
        { id: assistantId, role: "assistant", content: "", streaming: true, created_at },
      ],
    }));
    const still = { current: () => false };
    reply.start({
      target,
      threadId: sid,
      messageId: id,
      text,
      ownerId: taskId,
      isCurrent: still,
      onEvent: (event) => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        if (event.kind === "turn.started") {
          setLive((current) => ({ ...current, canSteer: event.payload.can_steer === true }));
        } else if (event.kind === "answer.delta") {
          const chunk = String(event.payload.text ?? "");
          setLive((current) => ({
            ...current,
            messages: current.messages.map((message) => message.id === assistantId
              ? { ...message, content: message.content + chunk }
              : message),
          }));
        } else if (event.kind === "answer.thinking") {
          const delta = event.payload.delta ?? event.payload.text;
          if (typeof delta === "string" && delta.length > 0) {
            setLive((current) => ({ ...current, thinking: appendThinkingDelta(current.thinking, delta) }));
          }
        } else if (event.kind === "agent.tool.start") {
          setLive((current) => ({ ...current, liveTools: upsertLiveToolStart(current.liveTools, event.payload) }));
        } else if (event.kind === "agent.tool") {
          setLive((current) => ({ ...current, liveTools: mergeLiveToolResult(current.liveTools, event.payload) }));
        } else if (event.kind === "agent.phase") {
          setLive((current) => ({ ...current, phase: String(event.payload.label ?? "") }));
        } else if (event.kind === "turn.completed" || event.kind === "turn.failed") {
          setLive((current) => ({ ...current, liveTools: settleLiveTools(current.liveTools) }));
        } else if (event.kind === "answer.final") {
          finalSeen.current = true;
          const finalText = String(event.payload.text ?? "");
          const outcome = String(event.payload.outcome ?? "answered");
          setLive((current) => ({
            ...current,
            phase: "",
            replying: false,
            canSteer: false,
            liveTools: settleLiveTools(current.liveTools),
            messages: current.messages.map((message) => message.id === assistantId ? {
              ...message,
              content: finalText || message.content || "已完成。",
              streaming: false,
              outcome: outcome === "stopped" ? "stopped" : undefined,
            } : message),
          }));
          const queued = stagedRef.current;
          if (queued.length === 0) return;
          if (outcome === "answered" && canSendRef.current) {
            setStaged([]);
            sendRef.current(joinStaged(queued));
          } else restoreDraft();
        }
      },
      onDone: () => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        const disconnected = !finalSeen.current;
        setLive((current) => ({
          ...current,
          replying: false,
          canSteer: false,
          phase: "",
          liveTools: settleLiveTools(current.liveTools),
          notice: disconnected ? STREAM_LOST : current.notice,
          messages: current.messages.map((message) => message.id === assistantId ? { ...message, streaming: false } : message),
        }));
        if (!disconnected) return;
        restoreDraft();
      },
      onError: (error) => {
        if (turn !== gen.current || taskRef.current !== taskId || !still.current()) return;
        setLive((current) => ({
          ...current,
          replying: false,
          canSteer: false,
          phase: "",
          notice: sendFailure(error),
          messages: current.messages.filter((message) => message.id !== id && message.id !== assistantId),
        }));
        restoreDraft([text]);
      },
    });
  };
  sendRef.current = send;

  const steerUnavailable = () => {
    if (!canSendRef.current || missing || taskRef.current !== taskId) return;
    if (draftRef.current.trim()) {
      setStaged(prioritizeFront(stagedRef.current, draftRef.current));
      setDraft("");
    }
    const msg = steerFallbackNotice(isExplicitEnglish() ? "en" : "zh");
    setLive((current) => (current.taskId === taskId ? { ...current, notice: msg } : current));
  };

  const steer = (text: string, rollback: SteerRollback) => {
    if (!text.trim() || !canSendRef.current || missing || taskRef.current !== taskId) return;
    const turn = gen.current;
    const { threadId: sid, target } = taskConversationAddress(taskId);
    const steerId = randomId();
    const replyId = `${steerId}:reply`;
    const createdAt = new Date().toISOString();
    const isCurrent = () => turn === gen.current && taskRef.current === taskId;
    setLive((current) => (current.taskId !== taskId ? current : {
      ...current,
      notice: "",
      messages: [
        ...current.messages,
        { id: steerId, role: "user", content: text, created_at: createdAt, steerState: "merging" },
      ],
    }));
    let cancel!: () => void;
    cancel = startSteer({
      target,
      threadId: sid,
      messageId: steerId,
      text,
      isCurrent,
      onState: (state) => {
        setLive((current) => (current.taskId !== taskId ? current : {
          ...current,
          messages: current.messages.map((m) => (m.id === steerId ? { ...m, steerState: state } : m)),
        }));
      },
      onDelta: (chunk) => {
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          const updated = current.messages.map((m) => (
            m.id === steerId && (m.steerState === "queued" || m.steerState === "merging")
              ? { ...m, steerState: undefined }
              : m
          ));
          const hasReply = updated.some((m) => m.id === replyId);
          return {
            ...current,
            messages: hasReply
              ? updated.map((m) => (m.id === replyId ? { ...m, content: m.content + chunk, streaming: true } : m))
              : [...updated, { id: replyId, role: "assistant", content: chunk, created_at: new Date().toISOString(), streaming: true }],
          };
        });
      },
      onFinal: (finalText, outcome, state) => {
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          const updated = current.messages.map((m) => (
            m.id === steerId && state !== "merged" ? { ...m, steerState: undefined } : m
          ));
          const hasReply = updated.some((m) => m.id === replyId);
          const finalRow: WorkPaneMessage = {
            id: replyId,
            role: "assistant",
            content: finalText || (outcome === "stopped" ? "" : "已完成。"),
            created_at: new Date().toISOString(),
            streaming: false,
            outcome: outcome === "stopped" ? "stopped" : undefined,
          };
          return {
            ...current,
            messages: hasReply
              ? updated.map((m) => (m.id === replyId ? { ...finalRow, content: finalText || m.content || finalRow.content, created_at: m.created_at ?? finalRow.created_at } : m))
              : [...updated, finalRow],
          };
        });
      },
      onStreamEnd: (seenFinal) => {
        steersRef.current.delete(cancel);
        setLive((current) => {
          if (current.taskId !== taskId) return current;
          return {
            ...current,
            messages: current.messages.map((m) => {
              if (m.id === replyId && m.streaming) return { ...m, streaming: false };
              if (m.id === steerId && !seenFinal && !current.messages.some((r) => r.id === replyId)) {
                return { ...m, steerState: "disconnected" };
              }
              return m;
            }),
          };
        });
      },
      onError: (error) => {
        steersRef.current.delete(cancel);
        const stillReplying = liveRef.current.replying;
        const refused = isSteerRefused(error);
        const nextInput = refused
          ? prioritizeSteerFallback(rollback, stagedRef.current, draftRef.current, stillReplying)
          : restoreSteerInput(rollback, stagedRef.current, draftRef.current, stillReplying);
        setStaged(nextInput.staged);
        setDraft(nextInput.draft);
        setLive((current) => (current.taskId !== taskId ? current : {
          ...current,
          canSteer: refused ? false : current.canSteer,
          notice: refused ? steerFallbackNotice(isExplicitEnglish() ? "en" : "zh") : sendFailure(error),
          messages: current.messages.filter((m) => m.id !== steerId && m.id !== replyId),
        }));
      },
    });
    steersRef.current.add(cancel);
  };

  const view = live.taskId === taskId ? live : liveRef.current;
  return (
    <WorkConversation
      identity={identity}
      missing={missing}
      canSend={availabilityView.canSend && !missing}
      refusal={availabilityView.reason || undefined}
      detail={detail}
      task={task}
      liveWorkers={liveWorkers}
      onGateChanged={onGateChanged}
      messages={view.messages}
      history={view.history}
      historyError={view.historyError}
      onRetry={() => setRetry((n) => n + 1)}
      phase={view.phase}
      thinking={view.thinking}
      liveTools={view.liveTools}
      replying={view.replying}
      draft={shownDraft}
      onDraft={setDraft}
      staged={shownStaged}
      onStaged={setStaged}
      inputHistory={conversation.value.history}
      onSend={(text) => {
        setDraft("");
        send(text);
      }}
      onStop={() => {}}
      notice={view.notice || undefined}
      canStop={false}
      canSteer={view.replying && view.canSteer}
      onSteer={steer}
      onSteerUnavailable={steerUnavailable}
      onOpenArtifact={onOpenArtifact}
      onArtifactsChange={onArtifactsChange}
    />
  );
}
