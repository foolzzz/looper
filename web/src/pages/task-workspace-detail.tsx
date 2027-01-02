import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  Archive,
  ArrowLeft,
  Bot,
  Clock,
  Cpu,
  DollarSign,
  FileCode2,
  GitBranch,
  GitPullRequest,
  Laptop,
  Loader2,
  MessageSquare,
  PanelRightClose,
  PanelRightOpen,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Send,
  Server,
  Terminal,
  Wrench,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  ChatCrossBotCollabCard,
  ChatInlineVisualTemplateCard,
  ChatNeedsYouDecisionCard,
  type CrossBotParticipant,
} from "@/components/chat-rich-cards";
import { EmbeddedBrowserPane } from "@/components/embedded-browser-pane";
import { LlmTraceInspector } from "@/components/llm-trace-inspector";
import { SessionPromptInspector } from "@/components/session-prompt-inspector";
import { RemotePortForwardPopover } from "@/components/remote-host-picker";
import {
  WORKBENCH_FOCUS_PANE_EVENT,
  WorkbenchFourPaneShell,
  type WorkbenchPrCiStatus,
} from "@/components/workbench-four-pane-shell";
import { WorktreeLiveDiffViewer } from "@/components/worktree-live-diff-viewer";
import {
  fetchTaskConversation,
  fetchTaskDetail,
  READY_STATUS,
  sendChat,
  startReadyTask,
  startTask,
  stopTask,
  type ChatTarget,
  type TaskDetail,
} from "@/lib/api";
import {
  fetchTaskWorkspace,
  isDashboardApiUnavailableError,
  isTaskActiveStatus,
  normalizeExecutionHost,
  normalizeNeedsYouPayload,
  type TaskWorkspaceResponse,
} from "@/lib/api-dashboard";
import {
  listLiveWorkers,
  sendToLiveWorker,
  type LiveWorkerSummary,
} from "@/lib/api-live-workers";
import { answerWorkItem } from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { OPEN_COMMAND_PALETTE_EVENT } from "@/components/command-palette";
import { startRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { formatUsd } from "@/lib/usage";
import { cn } from "@/lib/utils";
import { callV1 } from "@/lib/v1";
import type { WorkbenchPaneId } from "@/lib/workbench-pane-store";

export type TaskInspectorTabId = "workers" | "prompt" | "trace" | "collab";

export interface ParsedTaskWorkspaceRoute {
  taskId: string;
  initialPane: WorkbenchPaneId;
  initialInspector: TaskInspectorTabId;
  initialRequestId: number | null;
}

export function parsePositiveRequestId(raw: string | number | null | undefined): number | null {
  if (typeof raw === "number") {
    return Number.isSafeInteger(raw) && raw > 0 ? raw : null;
  }
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^[1-9]\d*$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

/**
 * Resolves `#tasks/:id`, `#tasks/:id/:legacyTab`, and query params (`?pane=`, `?inspector=`,
 * `?tab=`, `?request=`) into the single unified Task Workspace Detail page state.
 */
export function parseTaskWorkspaceRoute(sub: string, query = ""): ParsedTaskWorkspaceRoute {
  const [rawPath, embeddedQuery = ""] = sub.split("?");
  const segments = rawPath.split("/").filter(Boolean);
  const taskId = decodeURIComponent(segments[0] ?? "");
  const legacySubTab = (segments[1] ?? "").toLowerCase();

  const merged = new URLSearchParams(embeddedQuery || query);
  if (embeddedQuery && query) {
    const extra = new URLSearchParams(query);
    extra.forEach((v, k) => {
      if (!merged.has(k)) merged.set(k, v);
    });
  }

  const paneParam = (merged.get("pane") ?? "").toLowerCase();
  const inspectorParam = (merged.get("inspector") ?? "").toLowerCase();
  const legacyTab = (merged.get("tab") ?? legacySubTab).toLowerCase();
  const requestId = parsePositiveRequestId(merged.get("request"));

  let initialPane: WorkbenchPaneId = "chat";
  if (paneParam === "diff" || paneParam === "terminal" || paneParam === "browser" || paneParam === "chat") {
    initialPane = paneParam;
  } else if (legacyTab === "conversation") {
    initialPane = "chat";
  }

  let initialInspector: TaskInspectorTabId = "workers";
  if (inspectorParam === "trace" || inspectorParam === "collab" || inspectorParam === "workers" || inspectorParam === "prompt") {
    initialInspector = inspectorParam;
  } else if (requestId !== null || legacyTab === "sessions" || legacyTab === "trace") {
    initialInspector = "trace";
  } else if (legacyTab === "room" || legacyTab === "collab" || legacyTab === "activity") {
    initialInspector = "collab";
  }

  return {
    taskId,
    initialPane,
    initialInspector,
    initialRequestId: requestId,
  };
}

function formatElapsed(seconds: number | null | undefined, tx: (zh: string, en: string) => string): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  if (seconds < 60) return tx(`${Math.round(seconds)}秒`, `${Math.round(seconds)}s`);
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return tx(`${mins}分`, `${mins}m`);
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return tx(`${hours}时${remMins}分`, `${hours}h ${remMins}m`);
}

function isStatusRunning(status: string): boolean {
  return isTaskActiveStatus(status);
}

function statusBadgeVariant(status: string): "default" | "success" | "warning" | "destructive" | "outline" {
  switch (status) {
    case "running":
    case "executing":
    case "planning":
    case "verifying":
    case "in_progress":
    case "init":
      return "default";
    case "completed":
      return "success";
    case "failed":
      return "destructive";
    case "waiting_user":
    case "awaiting_budget":
    case "pending":
    case "stopping":
    case "stopped":
      return "warning";
    default:
      return "outline";
  }
}

export interface TaskWorkspaceDetailPageProps {
  taskId: string;
  initialPane?: WorkbenchPaneId;
  initialInspector?: TaskInspectorTabId;
  initialRequestId?: number | string | null;
  onBack: () => void;
}

function createClientMessageId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `msg-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export function TaskWorkspaceDetailPage({
  taskId,
  initialPane = "chat",
  initialInspector = "workers",
  initialRequestId = null,
  onBack,
}: TaskWorkspaceDetailPageProps) {
  const { tx } = useWorkLocale();
  const [workspace, setWorkspace] = useState<TaskWorkspaceResponse | null>(null);
  const [taskDetail, setTaskDetail] = useState<TaskDetail | null>(null);
  const [liveWorkers, setLiveWorkers] = useState<LiveWorkerSummary[]>([]);
  const [coordinatorMode, setCoordinatorMode] = useState<string | null>(null);
  const [conversation, setConversation] = useState<Array<{ id: string; role: string; text: string; ts?: string }>>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");

  const parsedInitialRequestId = useMemo(
    () => parsePositiveRequestId(initialRequestId),
    [initialRequestId],
  );

  // Collapsible right inspector state
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [inspectorTab, setInspectorTab] = useState<TaskInspectorTabId>(initialInspector);
  const [activeTraceRequestId, setActiveTraceRequestId] = useState<number | null>(parsedInitialRequestId);
  const [promptWorkerId, setPromptWorkerId] = useState<string>("");

  // Chat composer & per-worker Mid-Turn Steer state
  const [chatDraft, setChatDraft] = useState("");
  const [sendingChat, setSendingChat] = useState(false);
  const [steerTargetId, setSteerTargetId] = useState<string>("");
  const [steerDrafts, setSteerDrafts] = useState<Record<string, string>>({});
  const [steerModes, setSteerModes] = useState<Record<string, "steer" | "queue">>({});
  const [steerSendingMap, setSteerSendingMap] = useState<Record<string, boolean>>({});
  const [steerFeedbackMap, setSteerFeedbackMap] = useState<Record<string, string>>({});
  const steerDraftVersionsRef = useRef<Record<string, number>>({});

  // Needs You card state
  const [decisionBusy, setDecisionBusy] = useState(false);
  const [decisionResolved, setDecisionResolved] = useState<string | null>(null);
  const [decisionError, setDecisionError] = useState<string | null>(null);

  // Remote port-forward URL opened in Embedded Browser
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [diffChangedCount, setDiffChangedCount] = useState<number | null>(null);
  const [diffOpenComments, setDiffOpenComments] = useState<number | null>(null);

  const loadSeqRef = useRef(0);
  const activeTaskIdRef = useRef(taskId);
  activeTaskIdRef.current = taskId;

  // Reset per-task projection when taskId changes (defense-in-depth alongside key={taskId})
  useEffect(() => {
    loadSeqRef.current += 1;
    setWorkspace(null);
    setTaskDetail(null);
    setLiveWorkers([]);
    setCoordinatorMode(null);
    setConversation([]);
    setLoading(true);
    setError("");
    setActionError("");
    setDecisionBusy(false);
    setDecisionResolved(null);
    setDecisionError(null);
    setPreviewUrl(null);
    setDiffChangedCount(null);
    setDiffOpenComments(null);
    setSteerTargetId("");
    setSteerDrafts({});
    setSteerModes({});
    setSteerSendingMap({});
    setSteerFeedbackMap({});
    steerDraftVersionsRef.current = {};
    setPromptWorkerId("");
    setActiveTraceRequestId(parsedInitialRequestId);
  }, [taskId, parsedInitialRequestId]);

  useEffect(() => {
    setInspectorTab(initialInspector);
    if (parsedInitialRequestId !== null) {
      setActiveTraceRequestId(parsedInitialRequestId);
      setInspectorOpen(true);
      setInspectorTab("trace");
    }
  }, [initialInspector, parsedInitialRequestId]);

  const loadAll = useCallback(async (signal?: AbortSignal) => {
    const seq = ++loadSeqRef.current;
    const requestedTaskId = taskId;
    setError("");
    try {
      let ws: TaskWorkspaceResponse | null = null;
      try {
        ws = await fetchTaskWorkspace({ task_id: requestedTaskId }, signal);
      } catch (err) {
        if (!isDashboardApiUnavailableError(err)) {
          // Non-404 error: still attempt fallback to fetchTaskDetail.
        }
      }
      if (signal?.aborted || seq !== loadSeqRef.current || activeTaskIdRef.current !== requestedTaskId) return;

      const [detailRes, workersListRes, convRes] = await Promise.all([
        fetchTaskDetail(requestedTaskId, signal).catch(() => null),
        listLiveWorkers(requestedTaskId, signal).catch(() => null),
        fetchTaskConversation(requestedTaskId, undefined, signal).catch(() => null),
      ]);
      if (signal?.aborted || seq !== loadSeqRef.current || activeTaskIdRef.current !== requestedTaskId) return;

      if (!ws && !detailRes) {
        setError(tx("未找到该任务或服务暂不可用。", "Task not found or service unavailable."));
        return;
      }

      const workers = Array.isArray(workersListRes?.workers) ? workersListRes.workers : [];
      setTaskDetail(detailRes);
      setLiveWorkers(workers);
      setCoordinatorMode(workersListRes?.coordinator_mode ?? null);
      if (ws) {
        setWorkspace(ws);
      } else if (detailRes) {
        const createdMs = Date.parse(detailRes.created_at ?? "");
        const elapsed = Number.isFinite(createdMs) ? Math.max(0, Math.round((Date.now() - createdMs) / 1000)) : null;
        setWorkspace({
          task_id: detailRes.task_id,
          title: detailRes.name || detailRes.requirement || detailRes.task_id,
          requirement: detailRes.requirement,
          status: detailRes.status,
          board_column: isStatusRunning(detailRes.status) ? "in_progress" : "done",
          project_id: detailRes.project_id,
          project_name: detailRes.project_name,
          branch: detailRes.task_workspace?.worktree?.branch ?? null,
          work_dir: detailRes.work_dir ?? null,
          worktree_key: detailRes.work_dir || detailRes.task_id,
          execution_host: null,
          diff_changed_files: 0,
          open_comment_count: 0,
          elapsed_seconds: elapsed,
          cost_usd: detailRes.cost?.cost_usd ?? null,
          active_workers: workers.map((w) => ({
            dispatch_id: w.dispatch_id,
            seat_key: w.seat_key,
            state: w.state,
            tool_name: w.current_activity ?? null,
          })),
          created_at: detailRes.created_at,
          completed_at: detailRes.completed_at,
        });
      }

      if (convRes && Array.isArray(convRes.events)) {
        setConversation(
          convRes.events.slice(-30).map((entry, idx) => {
            const rec = entry as unknown as Record<string, unknown>;
            const seqVal = typeof entry.seq === "number" ? entry.seq : rec.id;
            const kind = typeof entry.kind === "string" ? entry.kind : "";
            const worker = typeof entry.worker === "string" ? entry.worker : "";
            const explicitRole = typeof rec.role === "string" ? rec.role : typeof rec.sender === "string" ? rec.sender : typeof rec.source === "string" ? rec.source : "";
            const role =
              kind === "user_message" || worker === "user" || explicitRole === "user"
                ? "user"
                : worker || explicitRole || kind || "system";
            const text =
              (typeof entry.summary === "string" && entry.summary)
              || (typeof rec.content === "string" && rec.content)
              || (typeof rec.text === "string" && rec.text)
              || (typeof rec.body === "string" && rec.body)
              || "";
            return {
              id: String(seqVal ?? idx),
              role,
              text,
              ts: typeof entry.created_at === "string" ? entry.created_at : typeof rec.timestamp === "string" ? rec.timestamp : undefined,
            };
          }),
        );
      }
    } catch (err) {
      if (!signal?.aborted && seq === loadSeqRef.current && activeTaskIdRef.current === requestedTaskId) {
        setError(errorText(err));
      }
    } finally {
      if (!signal?.aborted && seq === loadSeqRef.current && activeTaskIdRef.current === requestedTaskId) {
        setLoading(false);
      }
    }
  }, [taskId, tx]);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    void loadAll(ctrl.signal);
    const stop = startRealtimeTopic(
      ["task.changed", "live_worker.state", "work_item.updated", "work_item.needs_you", "dashboard.task_board.updated"],
      (sig) => loadAll(sig),
      { fallbackPollMs: 20_000, immediate: false },
    );
    return () => {
      ctrl.abort();
      stop();
    };
  }, [loadAll]);

  const effectiveStatus = workspace?.status ?? taskDetail?.status ?? "unknown";
  const effectiveTitle = workspace?.title || taskDetail?.name || taskDetail?.requirement || taskId;
  const effectiveBranch = workspace?.branch || taskDetail?.task_workspace?.worktree?.branch || null;
  const effectiveWorktreeKey = workspace?.worktree_key || workspace?.work_dir || taskDetail?.work_dir || taskId;
  const effectiveHost = useMemo(
    () => normalizeExecutionHost(workspace?.execution_host),
    [workspace?.execution_host],
  );
  const effectiveHostId = effectiveHost?.host_id ?? null;
  const effectiveHostLabel = effectiveHost?.name ?? null;
  const normalizedNeedsYou = useMemo(
    () => normalizeNeedsYouPayload(workspace?.needs_you),
    [workspace?.needs_you],
  );
  const effectiveCost = workspace?.cost_usd ?? taskDetail?.cost?.cost_usd ?? null;
  const activeWorkerCount = liveWorkers.filter((w) => w.state === "working" || w.state === "starting").length
    || workspace?.active_workers.length
    || 0;

  const prCiStatus: WorkbenchPrCiStatus | null = useMemo(() => {
    const pr = workspace?.pr_status;
    if (!pr) return null;
    const tone: WorkbenchPrCiStatus["tone"] =
      pr.ci_state === "success"
        ? "success"
        : pr.ci_state === "failure"
          ? "destructive"
          : pr.ci_state === "pending"
            ? "warning"
            : "default";
    return {
      label: pr.label || (pr.number ? `PR #${pr.number}` : "PR"),
      tone,
      url: pr.url ?? null,
    };
  }, [workspace?.pr_status]);

  const collabParticipants: CrossBotParticipant[] = useMemo(() => {
    return liveWorkers.map((w) => ({
      botId: w.dispatch_id,
      label: w.seat_key || w.dispatch_id,
      status:
        w.state === "working" || w.state === "starting"
          ? "working"
          : w.state === "released" && w.last_outcome === "succeeded"
            ? "completed"
            : w.state === "failed"
              ? "failed"
              : "waiting",
      summary: w.current_activity || w.last_summary || undefined,
    }));
  }, [liveWorkers]);

  const handleLifecycleAction = async (kind: "start" | "stop" | "restart" | "archive") => {
    if (actionBusy) return;
    const targetTaskId = taskId;
    const snapshotOwner = workspace?.task_id ?? taskDetail?.task_id ?? null;
    if (snapshotOwner !== targetTaskId) return;
    setActionBusy(true);
    setActionError("");
    try {
      if (kind === "start") {
        if (effectiveStatus === READY_STATUS) await startReadyTask(targetTaskId);
        else await startTask(targetTaskId);
      } else if (kind === "stop") {
        await stopTask(targetTaskId);
      } else if (kind === "restart") {
        await stopTask(targetTaskId).catch(() => {});
        await startTask(targetTaskId);
      } else if (kind === "archive") {
        await callV1("/api/v1/tasks/archive", { task_id: targetTaskId });
      }
      if (activeTaskIdRef.current === targetTaskId) {
        await loadAll();
      }
    } catch (err) {
      if (activeTaskIdRef.current === targetTaskId) {
        setActionError(errorText(err));
      }
    } finally {
      if (activeTaskIdRef.current === targetTaskId) {
        setActionBusy(false);
      }
    }
  };

  const handleSendChat = async () => {
    const text = chatDraft.trim();
    if (!text || sendingChat) return;
    const targetTaskId = taskId;
    setSendingChat(true);
    setActionError("");
    try {
      const useTaskTarget =
        !taskDetail?.planner_id && Boolean(coordinatorMode) && coordinatorMode !== "planner";
      const target: ChatTarget = useTaskTarget
        ? { kind: "task", task_id: targetTaskId }
        : { kind: "planner", task_id: targetTaskId };
      const sessionId = useTaskTarget ? `task-chat:${targetTaskId}` : undefined;
      const messageId = createClientMessageId();
      const res = await sendChat(text, sessionId, messageId, target);
      if (activeTaskIdRef.current !== targetTaskId) return;
      setChatDraft("");
      setConversation((prev) => [
        ...prev,
        { id: res?.correlation_id || messageId, role: "user", text, ts: new Date().toISOString() },
      ]);
    } catch (err) {
      if (activeTaskIdRef.current === targetTaskId) {
        setActionError(errorText(err));
      }
    } finally {
      if (activeTaskIdRef.current === targetTaskId) {
        setSendingChat(false);
      }
    }
  };

  const handleSendSteer = async (dispatchId: string) => {
    const currentDraft = steerDrafts[dispatchId] ?? "";
    const msg = currentDraft.trim();
    if (!msg || steerSendingMap[dispatchId]) return;
    const targetTaskId = taskId;
    const mode = steerModes[dispatchId] ?? "steer";
    const submittedVersion = steerDraftVersionsRef.current[dispatchId] ?? 0;
    setSteerSendingMap((prev) => ({ ...prev, [dispatchId]: true }));
    setSteerFeedbackMap((prev) => ({ ...prev, [dispatchId]: "" }));
    try {
      const res = await sendToLiveWorker({
        task_id: targetTaskId,
        to: dispatchId,
        body: msg,
        delivery: mode,
      });
      if (activeTaskIdRef.current !== targetTaskId) return;
      if ((steerDraftVersionsRef.current[dispatchId] ?? 0) === submittedVersion) {
        setSteerDrafts((prev) => ({ ...prev, [dispatchId]: "" }));
      }
      const dm = (res.delivery_mode || "").toLowerCase();
      const reasonSuffix = res.fallback_reason ? ` (${res.fallback_reason})` : "";
      let feedback: string;
      if (dm === "steer" || dm === "steered") {
        feedback = tx("已实时纠偏发送至 Worker。", "Delivered live mid-turn steer to worker.");
      } else if (dm === "woken") {
        feedback = tx("已唤醒空闲 Worker 并送达指令。", "Woke idle worker and delivered instruction.");
      } else if (dm === "interrupted") {
        feedback = tx("已中断当前回合並送达新指令。".replace("並", "并"), "Interrupted current turn and delivered instruction.");
      } else if (dm === "mixed") {
        feedback = tx("已按各 Worker 状态分别投递。", "Delivered with mixed modes across matched workers.");
      } else {
        feedback = tx(
          `已加入 Worker 下轮排队队列${reasonSuffix}。`,
          `Queued message for worker's next turn${reasonSuffix}.`,
        );
      }
      setSteerFeedbackMap((prev) => ({ ...prev, [dispatchId]: feedback }));
    } catch (err) {
      if (activeTaskIdRef.current === targetTaskId) {
        setSteerFeedbackMap((prev) => ({ ...prev, [dispatchId]: errorText(err) }));
      }
    } finally {
      if (activeTaskIdRef.current === targetTaskId) {
        setSteerSendingMap((prev) => ({ ...prev, [dispatchId]: false }));
      }
    }
  };

  const handleNeedsYouSubmit = async (selection: { selectedKeys: string[]; note?: string }) => {
    const ny = normalizedNeedsYou;
    const targetTaskId = taskId;
    const snapshotOwner = workspace?.task_id ?? taskDetail?.task_id ?? null;
    if (!ny || !ny.item_id || ny.source === "user_gate" || decisionBusy || snapshotOwner !== targetTaskId) return;
    setDecisionBusy(true);
    setDecisionError(null);
    try {
      await answerWorkItem(
        ny.item_id,
        [
          {
            ask_id: ny.ask_id || "default",
            selected: selection.selectedKeys,
            free_text: selection.note,
          },
        ],
        {
          ...(typeof ny.version === "number" ? { expected_version: ny.version } : {}),
          via: "dashboard",
        },
      );
      if (activeTaskIdRef.current !== targetTaskId) return;
      setDecisionResolved(tx("已提交决策", "Submitted"));
      await loadAll();
    } catch (err) {
      if (activeTaskIdRef.current === targetTaskId) {
        setDecisionError(errorText(err));
      }
    } finally {
      if (activeTaskIdRef.current === targetTaskId) {
        setDecisionBusy(false);
      }
    }
  };

  const renderChatPane = () => (
    <div data-unified-chat-pane="" className="flex h-full min-h-0 flex-col bg-background">
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3.5">
        {workspace?.requirement && (
          <div className="rounded-xl border border-border/75 bg-card/60 p-3 text-xs">
            <div className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
              {tx("任务目标", "Task Requirement")}
            </div>
            <p className="mt-1 whitespace-pre-wrap break-words leading-relaxed text-foreground">
              {workspace.requirement}
            </p>
          </div>
        )}

        {/* Rich Card 1: Needs You Decision */}
        {normalizedNeedsYou && (
          normalizedNeedsYou.source !== "user_gate" && normalizedNeedsYou.item_id ? (
            <ChatNeedsYouDecisionCard
              id={normalizedNeedsYou.item_id}
              title={normalizedNeedsYou.title}
              summary={normalizedNeedsYou.prompt ?? undefined}
              multiSelect={Boolean(normalizedNeedsYou.multi_select)}
              allowNote={normalizedNeedsYou.allow_free_text !== false}
              options={normalizedNeedsYou.options.map((opt) => ({
                key: opt.key,
                label: opt.label,
                description: opt.description ?? undefined,
                recommended: opt.recommended || opt.key === normalizedNeedsYou.recommended_key,
              }))}
              submitting={decisionBusy}
              resolvedLabel={decisionResolved}
              error={decisionError}
              onSubmit={handleNeedsYouSubmit}
            />
          ) : (
            <div
              data-user-gate-banner=""
              className="rounded-xl border border-warning/45 bg-warning/10 p-3 text-xs"
            >
              <div className="flex items-center gap-1.5 font-semibold text-warning">
                <AlertCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{tx("待你回复门禁", "Waiting for your reply")}</span>
              </div>
              <p className="mt-1 whitespace-pre-wrap break-words text-foreground">
                {normalizedNeedsYou.title}
              </p>
              {normalizedNeedsYou.prompt && normalizedNeedsYou.prompt !== normalizedNeedsYou.title && (
                <p className="mt-0.5 whitespace-pre-wrap break-words text-[11px] text-muted-foreground">
                  {normalizedNeedsYou.prompt}
                </p>
              )}
            </div>
          )
        )}

        {/* Rich Card 2: Cross-Bot Collaboration Progress */}
        {collabParticipants.length > 0 && (
          <ChatCrossBotCollabCard
            title={tx("多 Worker 协同进度", "Multi-Worker Collaboration")}
            currentOwner={workspace?.bot_name ?? undefined}
            progressPct={
              Math.round(
                (collabParticipants.filter((p) => p.status === "completed").length / collabParticipants.length) * 100,
              )
            }
            participants={collabParticipants}
          />
        )}

        {/* Rich Card 3: Inline Visual Diff Summary when files changed */}
        {(diffChangedCount ?? workspace?.diff_changed_files ?? 0) > 0 && (
          <ChatInlineVisualTemplateCard
            template={{
              kind: "diff_summary",
              title: tx("当前 Worktree 变更摘要", "Current Worktree Diff Summary"),
              branch: effectiveBranch ?? undefined,
              filesChanged: diffChangedCount ?? workspace?.diff_changed_files ?? 0,
              additions: 0,
              deletions: 0,
              onOpenDiff: () =>
                window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { pane: "diff" } })),
            }}
          />
        )}

        {/* Conversation timeline */}
        <div className="space-y-2">
          {conversation.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed border-border/70 py-8 text-xs text-muted-foreground">
              <MessageSquare className="h-4 w-4 opacity-70" aria-hidden="true" />
              <p>{tx("暂无对话消息，可在下方直接向任务 Planner 发送指令。", "No conversation messages yet. Send a message to the task Planner below.")}</p>
            </div>
          ) : (
            conversation.map((msg) => (
              <div
                key={msg.id}
                className={cn(
                  "rounded-lg border px-3 py-2 text-xs",
                  msg.role === "user"
                    ? "ml-6 border-primary/30 bg-primary/10 text-foreground"
                    : "mr-6 border-border/75 bg-card/60 text-foreground",
                )}
              >
                <div className="mb-0.5 flex items-center justify-between gap-2 text-[10px] text-muted-foreground">
                  <span className="font-mono font-medium uppercase">{msg.role}</span>
                  {msg.ts && <span className="font-mono">{new Date(msg.ts).toLocaleTimeString()}</span>}
                </div>
                <p className="whitespace-pre-wrap break-words leading-relaxed">{msg.text}</p>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Inline composer */}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void handleSendChat();
        }}
        className="flex shrink-0 items-center gap-2 border-t border-border/80 bg-card/60 p-2.5"
      >
        <Input
          value={chatDraft}
          onChange={(e) => setChatDraft(e.target.value)}
          placeholder={tx("向任务 Planner 发送指令或补充上下文…", "Send instruction or context to task Planner…")}
          aria-label={tx("发送任务消息", "Send task message")}
          disabled={sendingChat}
          className="h-8 text-xs"
        />
        <Button type="submit" size="sm" disabled={sendingChat || !chatDraft.trim()} className="h-8 gap-1 px-3 text-xs">
          {sendingChat ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
          <span>{tx("发送", "Send")}</span>
        </Button>
      </form>
    </div>
  );

  const renderDiffPane = () => (
    <WorktreeLiveDiffViewer
      worktreeKey={effectiveWorktreeKey}
      taskId={taskId}
      remoteHostId={effectiveHostId}
      remoteWorktreePath={effectiveHostId ? (workspace?.work_dir ?? effectiveWorktreeKey) : null}
      onSummaryChange={(summary) => {
        setDiffChangedCount(summary.fileCount);
        setDiffOpenComments(summary.openCommentCount);
      }}
    />
  );

  const renderTerminalPane = () => (
    <div data-unified-terminal-pane="" className="flex h-full min-h-0 flex-col bg-background p-3 text-xs">
      <div className="flex items-center justify-between gap-2 border-b border-border/70 pb-2">
        <div className="flex items-center gap-1.5 font-medium text-foreground">
          <Terminal className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>{tx("工作区终端", "Workspace Terminal")}</span>
        </div>
        <Badge variant={effectiveHostLabel ? "secondary" : "outline"} className="gap-1 font-mono text-[10px]">
          {effectiveHostLabel ? <Server className="h-3 w-3" /> : <Laptop className="h-3 w-3" />}
          <span>{effectiveHostLabel ? `SSH · ${effectiveHostLabel}` : tx("Local Mac", "Local Mac")}</span>
        </Badge>
      </div>
      <div className="flex flex-1 flex-col items-center justify-center gap-2 text-center text-muted-foreground">
        <Terminal className="h-6 w-6 opacity-50" aria-hidden="true" />
        <p className="max-w-sm">
          {effectiveHostLabel
            ? tx(
                `当前任务运行在远程主机 ${effectiveHostLabel}（工作目录：${workspace?.work_dir || effectiveWorktreeKey}）。`,
                `Task is running on remote host ${effectiveHostLabel} (workdir: ${workspace?.work_dir || effectiveWorktreeKey}).`,
              )
            : tx(
                `工作区路径：${workspace?.work_dir || effectiveWorktreeKey}。可在桌面端或本地 PTY 会话中直连交互。`,
                `Workspace path: ${workspace?.work_dir || effectiveWorktreeKey}. Connect interactively via Desktop PTY or local shell.`,
              )}
        </p>
      </div>
    </div>
  );

  const renderBrowserPane = () => (
    <div className="flex h-full min-h-0 flex-col">
      {effectiveHostId && effectiveHostLabel && (
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-card/60 px-2.5 py-1.5 text-xs">
          <span className="inline-flex items-center gap-1.5 font-mono text-[11px] text-muted-foreground">
            <Server className="h-3 w-3 text-primary" aria-hidden="true" />
            <span>{tx(`远程预览主机: ${effectiveHostLabel}`, `Remote preview host: ${effectiveHostLabel}`)}</span>
          </span>
          <RemotePortForwardPopover
            hostId={effectiveHostId}
            taskId={taskId}
            worktreeKey={effectiveWorktreeKey}
            onOpenLocalUrl={(url) => setPreviewUrl(url)}
          />
        </div>
      )}
      <div className="min-h-0 flex-1">
        <EmbeddedBrowserPane
          worktreeKey={effectiveWorktreeKey}
          taskId={taskId}
          initialUrl={previewUrl ?? undefined}
        />
      </div>
    </div>
  );

  if (loading && !workspace) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-xs text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
        <span>{tx("加载统一任务工作区…", "Loading unified task workspace…")}</span>
      </div>
    );
  }

  if (error && !workspace) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center">
        <AlertCircle className="h-6 w-6 text-destructive" aria-hidden="true" />
        <p className="text-sm text-destructive">{error}</p>
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label="Back to tasks"
          onClick={onBack}
        >
          <ArrowLeft className="mr-1.5 h-3.5 w-3.5" />
          {tx("返回看板", "Back to Dashboard")}
        </Button>
      </div>
    );
  }

  const isRunning = isStatusRunning(effectiveStatus);

  return (
    <div
      data-task-workspace-detail={taskId}
      className="flex h-full min-h-0 w-full flex-col overflow-hidden bg-background"
    >
      {/* Zone 1: Slim Top Status & Action Bar */}
      <header
        data-task-detail-topbar=""
        className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/80 px-3 py-1.5"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-back-to-dashboard=""
            aria-label="Back to tasks"
            onClick={onBack}
            className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{tx("返回看板", "Back to Dashboard")}</span>
          </Button>

          <span className="h-4 w-px bg-border/80" aria-hidden="true" />

          <h1
            className="max-w-[20rem] truncate text-sm font-semibold text-foreground sm:max-w-[28rem]"
            title={effectiveTitle}
          >
            {effectiveTitle}
          </h1>

          <Badge variant={statusBadgeVariant(effectiveStatus)} className="text-[10px]">
            {effectiveStatus}
          </Badge>

          {effectiveBranch && (
            <span className="hidden items-center gap-1 rounded border border-border/70 bg-background/70 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground md:inline-flex">
              <GitBranch className="h-2.5 w-2.5 text-primary" aria-hidden="true" />
              <span className="max-w-[10rem] truncate">{effectiveBranch}</span>
            </span>
          )}

          <Badge
            variant={effectiveHostLabel ? "secondary" : "outline"}
            data-execution-host-badge=""
            className="hidden gap-1 font-mono text-[10px] sm:inline-flex"
          >
            {effectiveHostLabel ? <Server className="h-2.5 w-2.5" /> : <Laptop className="h-2.5 w-2.5" />}
            <span>{effectiveHostLabel ? effectiveHostLabel : tx("Local Mac", "Local Mac")}</span>
          </Badge>

          {prCiStatus && (
            <Badge variant={prCiStatus.tone} className="gap-1 text-[10px]">
              <GitPullRequest className="h-2.5 w-2.5" aria-hidden="true" />
              <span>{prCiStatus.label}</span>
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {/* Cost & Elapsed pills */}
          <span className="hidden items-center gap-2 rounded-md border border-border/70 bg-background/70 px-2 py-0.5 font-mono text-[11px] text-muted-foreground tabular-nums xl:inline-flex">
            <span className="inline-flex items-center gap-1">
              <Clock className="h-3 w-3" aria-hidden="true" />
              {formatElapsed(workspace?.elapsed_seconds, tx)}
            </span>
            <span className="inline-flex items-center gap-0.5">
              <DollarSign className="h-3 w-3" aria-hidden="true" />
              {effectiveCost !== null ? formatUsd(effectiveCost) : "—"}
            </span>
          </span>

          {/* Lifecycle controls */}
          {isRunning ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={actionBusy}
              onClick={() => void handleLifecycleAction("stop")}
              className="h-7 gap-1 px-2 text-xs"
            >
              <Pause className="h-3 w-3" aria-hidden="true" />
              <span>{tx("停止", "Stop")}</span>
            </Button>
          ) : (
            <Button
              type="button"
              variant="default"
              size="sm"
              disabled={actionBusy}
              onClick={() => void handleLifecycleAction("start")}
              className="h-7 gap-1 px-2 text-xs"
            >
              <Play className="h-3 w-3" aria-hidden="true" />
              <span>{tx("启动", "Start")}</span>
            </Button>
          )}

          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={actionBusy}
            title={tx("重启任务", "Restart task")}
            aria-label={tx("重启任务", "Restart task")}
            onClick={() => void handleLifecycleAction("restart")}
            className="h-7 w-7 p-0"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={actionBusy}
            title={tx("归档任务", "Archive task")}
            aria-label={tx("归档任务", "Archive task")}
            onClick={() => void handleLifecycleAction("archive")}
            className="h-7 w-7 p-0"
          >
            <Archive className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={tx("刷新", "Refresh")}
            onClick={() => void loadAll()}
            className="h-7 w-7 p-0"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>

          <Button
            type="button"
            variant="outline"
            size="sm"
            data-toggle-right-inspector=""
            aria-pressed={inspectorOpen}
            onClick={() => setInspectorOpen((v) => !v)}
            className="h-7 gap-1 px-2 text-xs"
          >
            {inspectorOpen ? (
              <PanelRightClose className="h-3.5 w-3.5" aria-hidden="true" />
            ) : (
              <PanelRightOpen className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span className="hidden sm:inline">{tx("检查器", "Inspector")}</span>
          </Button>
        </div>
      </header>

      {actionError && (
        <div role="alert" className="shrink-0 border-b border-destructive/40 bg-destructive/10 px-3 py-1.5 text-xs text-destructive">
          {actionError}
        </div>
      )}

      {/* Zone 2 & Zone 3: Center 4-Pane Workbench + Collapsible Right Inspector */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
          <WorkbenchFourPaneShell
            worktreeKey={effectiveWorktreeKey}
            initialPane={initialPane}
            branch={effectiveBranch}
            changedFileCount={diffChangedCount ?? workspace?.diff_changed_files ?? null}
            openCommentCount={diffOpenComments ?? workspace?.open_comment_count ?? 0}
            activeWorkerCount={activeWorkerCount}
            prCiStatus={prCiStatus}
            onOpenCommandPalette={() => window.dispatchEvent(new CustomEvent(OPEN_COMMAND_PALETTE_EVENT))}
            renderChat={renderChatPane}
            renderDiff={renderDiffPane}
            renderTerminal={renderTerminalPane}
            renderBrowser={renderBrowserPane}
          />
        </div>

        {/* Zone 3: Collapsible Right Inspector */}
        {inspectorOpen && (
          <aside
            data-task-right-inspector=""
            aria-label={tx("任务右侧检查器", "Task right inspector")}
            className="flex w-full max-w-[400px] shrink-0 flex-col border-l border-border/80 bg-card/45 lg:w-[380px]"
          >
            {/* Clean 3-way segmented switch */}
            <div className="shrink-0 border-b border-border/75 p-2">
              <div
                role="tablist"
                aria-label={tx("检查器标签", "Inspector tabs")}
                className="grid grid-cols-4 gap-1 rounded-lg border border-border/70 bg-background/80 p-0.5"
              >
                {([
                  { id: "workers", zh: "Workers", en: "Workers" },
                  { id: "prompt", zh: "Prompt", en: "Prompt" },
                  { id: "trace", zh: "Trace", en: "Trace" },
                  { id: "collab", zh: "动态", en: "Log" },
                ] as const).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    data-inspector-tab={tab.id}
                    aria-selected={inspectorTab === tab.id}
                    onClick={() => setInspectorTab(tab.id)}
                    className={cn(
                      "rounded-md px-2 py-1 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                      inspectorTab === tab.id
                        ? "bg-primary/15 text-primary"
                        : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                    )}
                  >
                    {tx(tab.zh, tab.en)}
                  </button>
                ))}
              </div>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto p-3">
              {inspectorTab === "workers" && (
                <div data-inspector-panel="workers" className="space-y-3">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-semibold text-foreground">
                      {tx("实时 Worker 与工具微状态", "Live Workers & Tool Timeline")}
                    </span>
                    <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
                      {liveWorkers.length}
                    </Badge>
                  </div>

                  {liveWorkers.length === 0 ? (
                    <div className="rounded-lg border border-border/70 bg-background/60 p-4 text-center text-xs text-muted-foreground">
                      <Cpu className="mx-auto mb-1.5 h-4 w-4 opacity-70" aria-hidden="true" />
                      {tx("当前没有运行中的 Worker。", "No live workers recorded for this task.")}
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {liveWorkers.map((worker) => {
                        const selected = steerTargetId === worker.dispatch_id;
                        const activeTool = workspace?.active_workers.find((w) => w.dispatch_id === worker.dispatch_id);
                        return (
                          <div
                            key={worker.dispatch_id}
                            data-inspector-worker={worker.dispatch_id}
                            className="rounded-lg border border-border/75 bg-background/80 p-2.5 text-xs"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="truncate font-mono font-semibold text-foreground">
                                {worker.seat_key || worker.dispatch_id}
                              </span>
                              <Badge variant={statusBadgeVariant(worker.state)} className="text-[10px]">
                                {worker.state}
                              </Badge>
                            </div>
                            {(activeTool?.tool_name || worker.current_activity || worker.last_summary) && (
                              <p className="mt-1 flex items-center gap-1 truncate text-[11px] text-muted-foreground">
                                <Wrench className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
                                <span className="truncate">
                                  {activeTool?.tool_name
                                    ? `${activeTool.tool_name}${activeTool.args_summary ? ` · ${activeTool.args_summary}` : ""}`
                                    : worker.current_activity || worker.last_summary}
                                </span>
                              </p>
                            )}
                            <div className="mt-2 flex items-center justify-end gap-1.5">
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                data-inspect-worker-prompt={worker.dispatch_id}
                                onClick={() => {
                                  setPromptWorkerId(worker.dispatch_id);
                                  setInspectorOpen(true);
                                  setInspectorTab("prompt");
                                }}
                                className="h-6 gap-1 px-2 text-[10px]"
                              >
                                <FileCode2 className="h-3 w-3" aria-hidden="true" />
                                {tx("Prompt", "Prompt")}
                              </Button>
                              <Button
                                type="button"
                                variant={selected ? "default" : "outline"}
                                size="sm"
                                data-select-steer-worker={worker.dispatch_id}
                                onClick={() => setSteerTargetId(selected ? "" : worker.dispatch_id)}
                                className="h-6 px-2 text-[10px]"
                              >
                                {selected ? tx("收起纠偏", "Hide Steer") : tx("纠偏 / 排队", "Steer / Queue")}
                              </Button>
                            </div>

                            {selected && (() => {
                              const workerDraft = steerDrafts[worker.dispatch_id] ?? "";
                              const workerMode = steerModes[worker.dispatch_id] ?? "steer";
                              const workerSending = Boolean(steerSendingMap[worker.dispatch_id]);
                              const workerFeedback = steerFeedbackMap[worker.dispatch_id] ?? "";
                              return (
                                <form
                                  onSubmit={(e) => {
                                    e.preventDefault();
                                    void handleSendSteer(worker.dispatch_id);
                                  }}
                                  className="mt-2 space-y-1.5 border-t border-border/70 pt-2"
                                >
                                  <div className="flex items-center gap-1">
                                    <button
                                      type="button"
                                      onClick={() =>
                                        setSteerModes((prev) => ({ ...prev, [worker.dispatch_id]: "steer" }))
                                      }
                                      className={cn(
                                        "rounded px-1.5 py-0.5 text-[10px]",
                                        workerMode === "steer" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground",
                                      )}
                                    >
                                      {tx("实时纠偏 (Steer)", "Mid-Turn Steer")}
                                    </button>
                                    <button
                                      type="button"
                                      onClick={() =>
                                        setSteerModes((prev) => ({ ...prev, [worker.dispatch_id]: "queue" }))
                                      }
                                      className={cn(
                                        "rounded px-1.5 py-0.5 text-[10px]",
                                        workerMode === "queue" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground",
                                      )}
                                    >
                                      {tx("排队 (Queue)", "Queue")}
                                    </button>
                                  </div>
                                  <div className="flex items-center gap-1.5">
                                    <Input
                                      value={workerDraft}
                                      onChange={(e) => {
                                        const val = e.target.value;
                                        steerDraftVersionsRef.current[worker.dispatch_id] =
                                          (steerDraftVersionsRef.current[worker.dispatch_id] ?? 0) + 1;
                                        setSteerDrafts((prev) => ({ ...prev, [worker.dispatch_id]: val }));
                                      }}
                                      placeholder={tx("输入纠偏指令…", "Enter steer instruction…")}
                                      className="h-7 text-xs"
                                    />
                                    <Button
                                      type="submit"
                                      size="sm"
                                      disabled={workerSending || !workerDraft.trim()}
                                      className="h-7 px-2 text-[11px]"
                                    >
                                      {workerSending ? <Loader2 className="h-3 w-3 animate-spin" /> : tx("发送", "Send")}
                                    </Button>
                                  </div>
                                  {workerFeedback && (
                                    <p className="text-[10px] text-muted-foreground">{workerFeedback}</p>
                                  )}
                                </form>
                              );
                            })()}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {inspectorTab === "prompt" && (
                <div data-inspector-panel="prompt" className="h-full">
                  <SessionPromptInspector
                    taskId={taskId}
                    workerId={promptWorkerId || undefined}
                    onOpenTrace={(reqId) => {
                      const validId = parsePositiveRequestId(reqId);
                      if (validId !== null) setActiveTraceRequestId(validId);
                      setInspectorTab("trace");
                    }}
                  />
                </div>
              )}

              {inspectorTab === "trace" && (
                <div data-inspector-panel="trace" className="h-full">
                  <LlmTraceInspector taskId={taskId} initialRequestId={activeTraceRequestId} expandable />
                </div>
              )}

              {inspectorTab === "collab" && (
                <div data-inspector-panel="collab" className="space-y-3 text-xs">
                  <div className="rounded-lg border border-border/75 bg-background/70 p-2.5">
                    <div className="flex items-center gap-1.5 font-semibold text-foreground">
                      <Activity className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                      <span>{tx("关联元数据", "Linked Context")}</span>
                    </div>
                    <dl className="mt-2 space-y-1 text-[11px]">
                      <div className="flex justify-between gap-2">
                        <dt className="text-muted-foreground">{tx("任务 ID", "Task ID")}</dt>
                        <dd className="font-mono text-foreground">{taskId}</dd>
                      </div>
                      {workspace?.project_name && (
                        <div className="flex justify-between gap-2">
                          <dt className="text-muted-foreground">{tx("项目", "Project")}</dt>
                          <dd className="text-foreground">{workspace.project_name}</dd>
                        </div>
                      )}
                      {workspace?.work_item_id && (
                        <div className="flex justify-between gap-2">
                          <dt className="text-muted-foreground">{tx("Work Item", "Work Item")}</dt>
                          <dd className="font-mono text-foreground">{workspace.work_item_id}</dd>
                        </div>
                      )}
                      {workspace?.bot_name && (
                        <div className="flex justify-between gap-2">
                          <dt className="text-muted-foreground">{tx("负责 Bot", "Bot")}</dt>
                          <dd className="inline-flex items-center gap-1 text-foreground">
                            <Bot className="h-3 w-3 text-primary" />
                            {workspace.bot_name}
                          </dd>
                        </div>
                      )}
                    </dl>
                  </div>

                  {taskDetail?.result_summary && (
                    <div className="rounded-lg border border-border/75 bg-background/70 p-2.5">
                      <div className="text-[11px] font-semibold text-foreground">
                        {tx("交付摘要", "Result Summary")}
                      </div>
                      <p className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-muted-foreground">
                        {taskDetail.result_summary}
                      </p>
                    </div>
                  )}

                  {taskDetail?.error && (
                    <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-2.5 text-[11px] text-destructive">
                      {taskDetail.error}
                    </div>
                  )}
                </div>
              )}
            </div>
          </aside>
        )}
      </div>
    </div>
  );
}
