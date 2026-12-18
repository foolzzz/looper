import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  BookOpen,
  Cpu,
  GitBranch,
  Globe,
  Loader2,
  Send,
  ShieldCheck,
  Trash2,
  X,
  Zap,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { streamChatReply, type ChatDelivery } from "@/lib/api";
import {
  closeDirectWorkerChat,
  getSpecialist,
  sendDirectWorkerChat,
  type DirectChatDirtyConflict,
  type DirectWorkerChatTarget,
  type WorkerSpecialist,
} from "@/lib/specialists-api";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

export interface DirectChatMessage {
  id: string;
  role: "operator" | "worker" | "system";
  text: string;
  delivery?: ChatDelivery;
  streaming?: boolean;
  createdAt: string;
}

export interface DirectWorkerChatViewProps {
  /** Specialist id when chatting with a resident specialist. */
  specialistId?: string;
  /** Optional project context for global/project specialist direct chat. */
  projectId?: string;
  /** Live worker dispatch id when chatting directly with an active worker seat. */
  dispatchId?: string;
  /** Optional preloaded specialist metadata. */
  initialSpecialist?: WorkerSpecialist | null;
  /** Optional display label when targeting a raw live_worker dispatch without specialist metadata. */
  workerLabel?: string;
  onBack?: () => void;
  onSessionClosed?: (dispatchId: string) => void;
  className?: string;
}

/**
 * Direct 1:1 streaming + steer conversation view for a Resident Specialist or active Task Live Worker.
 * Includes safe "Close Session / Clean Worktree" action with 409 Conflict dirty/unmerged file surfacing
 * and explicit "Force Close" confirmation (Decision 2-A).
 */
export function DirectWorkerChatView({
  specialistId,
  projectId,
  dispatchId: initialDispatchId,
  initialSpecialist,
  workerLabel,
  onBack,
  onSessionClosed,
  className,
}: DirectWorkerChatViewProps) {
  const { tx } = useWorkLocale();
  const [specialist, setSpecialist] = useState<WorkerSpecialist | null>(initialSpecialist ?? null);
  const [memoryVersionUsed, setMemoryVersionUsed] = useState<number | null>(
    initialSpecialist?.memory_version ?? null,
  );
  const [activeDispatchId, setActiveDispatchId] = useState<string | null>(
    initialDispatchId ?? initialSpecialist?.active_dispatch_id ?? null,
  );
  const [sessionId, setSessionId] = useState<string | undefined>(undefined);
  const [loadingSpec, setLoadingSpec] = useState(Boolean(specialistId && !initialSpecialist));
  const [unsupported, setUnsupported] = useState(false);

  const [messages, setMessages] = useState<DirectChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [sending, setSending] = useState(false);
  const [closing, setClosing] = useState(false);
  const [dirtyConflict, setDirtyConflict] = useState<DirectChatDirtyConflict | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const composingRef = useRef(false);
  const stopStreamRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    setSpecialist(initialSpecialist ?? null);
    setMemoryVersionUsed(initialSpecialist?.memory_version ?? null);
    setActiveDispatchId(initialDispatchId ?? initialSpecialist?.active_dispatch_id ?? null);
    setDirtyConflict(null);
    setError(null);
    setNotice(null);
    setMessages([]);
  }, [specialistId, initialDispatchId, initialSpecialist]);

  useEffect(() => {
    if (!specialistId) {
      setLoadingSpec(false);
      return;
    }
    const ctrl = new AbortController();
    let alive = true;
    setLoadingSpec(true);
    getSpecialist(specialistId, ctrl.signal)
      .then((res) => {
        if (!alive || ctrl.signal.aborted) return;
        if (res === null) {
          setUnsupported(true);
        } else {
          setUnsupported(false);
          setSpecialist(res.specialist);
          setMemoryVersionUsed(res.memory?.version ?? res.specialist.memory_version ?? null);
          if (res.specialist.active_dispatch_id) {
            setActiveDispatchId((prev) => prev ?? res.specialist.active_dispatch_id ?? null);
          }
        }
      })
      .catch((err) => {
        if (alive && !ctrl.signal.aborted) setError(errorText(err));
      })
      .finally(() => {
        if (alive && !ctrl.signal.aborted) setLoadingSpec(false);
      });
    return () => {
      alive = false;
      ctrl.abort();
    };
  }, [specialistId]);

  useEffect(() => () => {
    stopStreamRef.current?.();
    stopStreamRef.current = null;
  }, []);

  const target: DirectWorkerChatTarget | null = activeDispatchId && !specialistId
    ? { kind: "live_worker", dispatch_id: activeDispatchId }
    : specialistId
      ? {
          kind: "specialist",
          specialist_id: specialistId,
          ...(projectId || specialist?.project_id ? { project_id: projectId ?? specialist?.project_id ?? undefined } : {}),
        }
      : activeDispatchId
        ? { kind: "live_worker", dispatch_id: activeDispatchId }
        : null;

  const handleSend = useCallback(
    async (delivery: ChatDelivery) => {
      const text = draft.trim();
      if (!text || !target || sending) return;
      setSending(true);
      setError(null);
      setNotice(null);
      setDirtyConflict(null);

      const userMsgId = `op-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const workerMsgId = `wk-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const nowIso = new Date().toISOString();

      setDraft("");
      setMessages((prev) => [
        ...prev,
        { id: userMsgId, role: "operator", text, delivery, createdAt: nowIso },
        { id: workerMsgId, role: "worker", text: "", streaming: true, createdAt: nowIso },
      ]);

      try {
        const res = await sendDirectWorkerChat({
          text,
          target,
          sessionId,
          delivery,
        });
        if (res.session_id) setSessionId(res.session_id);
        if (res.dispatch_id) setActiveDispatchId(res.dispatch_id);
        if (typeof res.memory_version_used === "number") {
          setMemoryVersionUsed(res.memory_version_used);
        }
        setStreaming(true);
        stopStreamRef.current?.();
        stopStreamRef.current = streamChatReply(
          res.correlation_id,
          (ev) => {
            const payload = ev.payload ?? {};
            const delta =
              typeof payload.delta === "string"
                ? payload.delta
                : typeof payload.text === "string"
                  ? payload.text
                  : typeof payload.content === "string"
                    ? payload.content
                    : "";
            if (ev.kind === "answer.final" || ev.kind === "done" || ev.kind === "final") {
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === workerMsgId
                    ? { ...m, text: delta || m.text, streaming: false }
                    : m,
                ),
              );
              setStreaming(false);
              return;
            }
            if (ev.kind === "error") {
              const errMsg = typeof payload.message === "string" ? payload.message : delta || "Stream error";
              setError(errMsg);
              setMessages((prev) =>
                prev.map((m) => (m.id === workerMsgId ? { ...m, streaming: false } : m)),
              );
              setStreaming(false);
              return;
            }
            if (delta) {
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === workerMsgId
                    ? { ...m, text: m.text + delta, streaming: true }
                    : m,
                ),
              );
            }
          },
          () => {
            setStreaming(false);
            setMessages((prev) =>
              prev.map((m) => (m.id === workerMsgId ? { ...m, streaming: false } : m)),
            );
          },
        );
      } catch (err) {
        setError(errorText(err));
        setMessages((prev) => prev.filter((m) => m.id !== workerMsgId));
        setStreaming(false);
      } finally {
        setSending(false);
      }
    },
    [draft, target, sending, sessionId],
  );

  const handleCloseSession = async (force: boolean) => {
    if (!activeDispatchId || closing) return;
    setClosing(true);
    setError(null);
    setNotice(null);
    try {
      const outcome = await closeDirectWorkerChat({
        dispatch_id: activeDispatchId,
        force,
      });
      if ("conflict" in outcome) {
        setDirtyConflict(outcome);
        return;
      }
      setDirtyConflict(null);
      stopStreamRef.current?.();
      stopStreamRef.current = null;
      setStreaming(false);
      const closedId = outcome.dispatch_id;
      setActiveDispatchId(null);
      setSessionId(undefined);
      setNotice(
        tx(
          "直聊会话已关闭并清理工作区。",
          "Direct chat session closed and worktree cleaned.",
        ),
      );
      onSessionClosed?.(closedId);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setClosing(false);
    }
  };

  const title = specialist?.display_name || workerLabel || specialistId || activeDispatchId || tx("专岗直聊", "Direct Worker Chat");

  return (
    <section
      data-direct-worker-chat=""
      aria-label={tx(`直连对话 ${title}`, `Direct chat with ${title}`)}
      className={cn("flex h-full min-h-0 flex-1 flex-col bg-background text-foreground", className)}
    >
      {/* Header */}
      <header className="shrink-0 space-y-2 border-b border-border/70 bg-card/60 px-4 py-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            {onBack && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={onBack}
                className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground pointer-coarse:min-h-11"
              >
                <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("返回", "Back")}</span>
              </Button>
            )}
            <Badge variant="default" className="gap-1 font-mono text-xs">
              {specialist?.role_kind === "review" ? (
                <ShieldCheck className="h-3 w-3" aria-hidden="true" />
              ) : (
                <Cpu className="h-3 w-3" aria-hidden="true" />
              )}
              <span>{title}</span>
            </Badge>
            {specialist && (
              <Badge variant={specialist.scope === "global" ? "secondary" : "outline"} className="gap-1 text-[11px]">
                {specialist.scope === "global" ? (
                  <>
                    <Globe className="h-3 w-3" aria-hidden="true" />
                    {tx("全局专岗", "Global")}
                  </>
                ) : (
                  tx("项目专岗", "Project")
                )}
              </Badge>
            )}
            {memoryVersionUsed != null && (
              <Badge variant="outline" data-direct-chat-memory-version="" className="gap-1 font-mono text-[11px]">
                <BookOpen className="h-3 w-3" aria-hidden="true" />
                <span>v{memoryVersionUsed}</span>
              </Badge>
            )}
          </div>

          {activeDispatchId && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-close-direct-chat=""
              disabled={closing}
              onClick={() => void handleCloseSession(false)}
              className="h-7 gap-1.5 px-2.5 text-xs text-muted-foreground hover:text-destructive pointer-coarse:min-h-11"
            >
              {closing ? (
                <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
              ) : (
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>{tx("关闭会话 / 清理 Worktree", "Close Session / Clean Worktree")}</span>
            </Button>
          )}
        </div>
        {specialist?.charter && (
          <p className="truncate text-xs text-muted-foreground" title={specialist.charter}>
            {specialist.charter}
          </p>
        )}
      </header>

      {/* 409 Conflict Dirty / Unmerged Worktree Warning (Decision 2-A) */}
      {dirtyConflict && (
        <div
          role="alert"
          data-direct-chat-dirty-conflict=""
          className="shrink-0 space-y-2 border-b border-warning/45 bg-warning/10 px-4 py-3 text-xs"
        >
          <div className="flex items-start gap-2 text-warning">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <div className="min-w-0 flex-1 space-y-1">
              <p className="font-semibold">
                {tx(
                  "工作区存在未提交改动或未合入提交，已阻止自动清理",
                  "Worktree has uncommitted changes or unmerged commits; cleanup paused",
                )}
              </p>
              <p className="text-foreground/90 [overflow-wrap:anywhere]">{dirtyConflict.message}</p>
              {dirtyConflict.branch && (
                <p className="inline-flex items-center gap-1 font-mono text-[11px] text-muted-foreground">
                  <GitBranch className="h-3 w-3" aria-hidden="true" />
                  <span>{dirtyConflict.branch}</span>
                </p>
              )}
            </div>
          </div>

          {dirtyConflict.dirty_files.length > 0 && (
            <div className="space-y-1 pl-6">
              <div className="text-[11px] font-medium text-foreground">
                {tx(`未提交文件 (${dirtyConflict.dirty_files.length})`, `Dirty files (${dirtyConflict.dirty_files.length})`)}
              </div>
              <ul className="max-h-28 space-y-0.5 overflow-y-auto rounded border border-warning/30 bg-background/80 p-2 font-mono text-[11px] text-foreground">
                {dirtyConflict.dirty_files.map((file) => (
                  <li key={file} data-dirty-file={file} className="truncate">{file}</li>
                ))}
              </ul>
            </div>
          )}

          {dirtyConflict.unmerged_commits.length > 0 && (
            <div className="space-y-1 pl-6">
              <div className="text-[11px] font-medium text-foreground">
                {tx(`未合入提交 (${dirtyConflict.unmerged_commits.length})`, `Unmerged commits (${dirtyConflict.unmerged_commits.length})`)}
              </div>
              <ul className="max-h-24 space-y-0.5 overflow-y-auto rounded border border-warning/30 bg-background/80 p-2 font-mono text-[11px] text-foreground">
                {dirtyConflict.unmerged_commits.map((commit) => (
                  <li key={commit} className="truncate">{commit}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 pl-6 pt-1">
            <Button
              type="button"
              variant="destructive"
              size="sm"
              data-force-close-direct-chat=""
              disabled={closing}
              onClick={() => void handleCloseSession(true)}
              className="h-7 gap-1 px-2.5 text-xs pointer-coarse:min-h-11"
            >
              {closing && <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />}
              <span>{tx("强制关闭并丢弃改动", "Force Close")}</span>
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={closing}
              onClick={() => setDirtyConflict(null)}
              className="h-7 px-2.5 text-xs pointer-coarse:min-h-11"
            >
              {tx("取消并保留工作区", "Keep Worktree")}
            </Button>
          </div>
        </div>
      )}

      {error && (
        <div role="alert" className="flex shrink-0 items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive">
          <span>{error}</span>
          <button type="button" onClick={() => setError(null)} aria-label={tx("关闭错误", "Dismiss error")}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {notice && (
        <div role="status" className="flex shrink-0 items-center justify-between gap-2 border-b border-primary/25 bg-primary/10 px-4 py-1.5 text-xs text-foreground">
          <span>{notice}</span>
          <button type="button" onClick={() => setNotice(null)} aria-label={tx("关闭提示", "Dismiss notice")}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Messages */}
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3">
        {loadingSpec ? (
          <div className="flex items-center gap-2 py-6 text-xs text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            <span>{tx("正在加载专岗信息…", "Loading specialist…")}</span>
          </div>
        ) : unsupported ? (
          <div className="rounded-lg border border-dashed border-border px-4 py-6 text-center text-xs text-muted-foreground">
            {tx(
              "当前服务端尚未启用常驻专岗直聊端点。",
              "Resident Specialist direct chat is not available on this server yet.",
            )}
          </div>
        ) : messages.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border px-4 py-6 text-center text-xs text-muted-foreground">
            {tx(
              `与 ${title} 开始 1 对 1 直聊。支持实时流式输出与运行中即时 steer 追改。`,
              `Start a 1:1 direct conversation with ${title}. Supports live streaming and mid-turn steer.`,
            )}
          </div>
        ) : (
          messages.map((msg) => (
            <div
              key={msg.id}
              data-direct-chat-message={msg.role}
              className={cn(
                "rounded-lg border px-3.5 py-2.5 text-xs",
                msg.role === "operator"
                  ? "ml-6 border-primary/35 bg-primary/8"
                  : "mr-6 border-border bg-card",
              )}
            >
              <div className="mb-1 flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                <span className="font-medium text-foreground">
                  {msg.role === "operator" ? tx("你", "You") : title}
                </span>
                <div className="flex items-center gap-1.5">
                  {msg.delivery === "steer" && (
                    <Badge variant="outline" className="h-4 px-1 text-[10px]">
                      steer
                    </Badge>
                  )}
                  {msg.streaming && (
                    <Loader2 className="h-3 w-3 text-primary motion-safe:animate-spin" aria-hidden="true" />
                  )}
                </div>
              </div>
              <p className="whitespace-pre-wrap text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
                {msg.text || (msg.streaming ? tx("正在响应…", "Thinking…") : "")}
              </p>
            </div>
          ))
        )}
      </div>

      {/* Composer */}
      <footer className="shrink-0 border-t border-border/70 bg-card/55 px-4 py-2.5">
        <div className="space-y-2">
          <textarea
            aria-label={tx("直聊输入内容", "Direct chat message")}
            rows={2}
            disabled={!target || sending || unsupported}
            value={draft}
            placeholder={tx(
              `向 ${title} 发送消息… (⌘/Ctrl+Enter 即时 steer 发送)`,
              `Message ${title}… (⌘/Ctrl+Enter to steer/send)`,
            )}
            onCompositionStart={() => { composingRef.current = true; }}
            onCompositionEnd={() => { composingRef.current = false; }}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
              if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && draft.trim()) {
                e.preventDefault();
                void handleSend("steer");
              }
            }}
            className={cn(
              "w-full resize-none rounded-lg border border-input bg-background px-3 py-2 text-xs text-foreground placeholder:text-muted-foreground/75 pointer-coarse:text-base",
              FOCUS,
            )}
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[11px] text-muted-foreground">
              {streaming
                ? tx("专岗正在响应：可点击 Steer 立即并入本轮，或排队发送。", "Responding: use Steer to inject mid-turn or Queue for next turn.")
                : tx("直接对话复用独立工作区，空闲不会自动删除未提交代码。", "Direct chat uses an isolated worktree; uncommitted edits are never deleted automatically.")}
            </span>
            <div className="flex shrink-0 items-center gap-1.5">
              <Button
                type="button"
                variant="outline"
                size="sm"
                data-direct-chat-queue=""
                disabled={!target || !draft.trim() || sending || unsupported}
                onClick={() => void handleSend("queue")}
                className="h-8 gap-1 px-2.5 text-xs pointer-coarse:min-h-11"
              >
                <Send className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{tx("排队发送", "Queue")}</span>
              </Button>
              <Button
                type="button"
                size="sm"
                data-direct-chat-steer=""
                disabled={!target || !draft.trim() || sending || unsupported}
                onClick={() => void handleSend("steer")}
                className="h-8 gap-1 px-3 text-xs pointer-coarse:min-h-11"
              >
                {sending ? (
                  <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                ) : (
                  <Zap className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                <span>{tx("立即 Steer", "Steer / Send")}</span>
              </Button>
            </div>
          </div>
        </div>
      </footer>
    </section>
  );
}
