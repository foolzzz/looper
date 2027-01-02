import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Ban,
  CheckCircle2,
  Link2,
  Loader2,
  Mail,
  MessageCircleQuestion,
  Plus,
  RefreshCw,
  Repeat2,
  Send,
  ShieldAlert,
  Sparkles,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  BOT_MAIL_UPDATED_TOPIC,
  closeBotMailThread,
  getBotMailThread,
  isBotCollabUnavailableError,
  listBotMailThreads,
  listPeerBotDirectory,
  replyBotMail,
  sendBotMail,
  type BotMailKind,
  type BotMailMessage,
  type BotMailThread,
  type PeerBotDirectoryEntry,
} from "@/lib/bot-collab-api";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const BOT_MAIL_TOPICS = [BOT_MAIL_UPDATED_TOPIC] as const;

type KindFilter = "all" | BotMailKind;
type StatusFilter = "all" | "open" | "answered" | "accepted" | "circuit_broken" | "closed";

export interface BotMailDrawerProps {
  open: boolean;
  onClose: () => void;
  initialThreadId?: string | null;
  workItemId?: string | null;
  onOpenWorkItem?: (workItemId: string) => void;
}

function formatClock(iso: string | null | undefined): string {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return iso;
  return new Date(ts).toLocaleString([], {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function statusBadgeMeta(
  status: string,
  tx: (zh: string, en: string) => string,
): { label: string; className: string } {
  switch (status) {
    case "open":
    case "queued":
    case "delivered":
      return {
        label:
          status === "queued"
            ? tx("排队中", "Queued")
            : status === "delivered"
              ? tx("已送达", "Delivered")
              : tx("进行中", "Open"),
        className: "border-primary/40 bg-primary/10 text-primary",
      };
    case "answered":
      return {
        label: tx("已回复", "Answered"),
        className: "border-success/40 bg-success/10 text-success",
      };
    case "accepted":
      return {
        label: tx("已接盘", "Accepted"),
        className: "border-success/40 bg-success/15 text-success",
      };
    case "circuit_broken":
    case "blocked":
      return {
        label: status === "blocked" ? tx("已阻塞", "Blocked") : tx("已熔断", "Circuit broken"),
        className: "border-destructive/40 bg-destructive/15 text-destructive",
      };
    case "closed":
      return {
        label: tx("已关闭", "Closed"),
        className: "border-border bg-muted/40 text-muted-foreground",
      };
    default:
      return {
        label: status,
        className: "border-border bg-muted/30 text-muted-foreground",
      };
  }
}

function wakeSuppressedLabel(reason: string | null | undefined, tx: (zh: string, en: string) => string): string | null {
  if (!reason) return null;
  switch (reason) {
    case "polite_ack_echo":
      return tx("已抑制回声（纯致谢）", "Echo suppressed (polite ack)");
    case "hop_limit_reached":
      return tx("达到跳数上限", "Hop limit reached");
    case "thread_closed":
      return tx("线程已关闭", "Thread closed");
    case "handoff_terminal":
      return tx("交接终态不回唤", "Handoff terminal (no echo wake)");
    default:
      return reason;
  }
}

/**
 * Lazy-loaded Async Bot Mail drawer.
 * Zero startup requests: fetches `/api/v1/bot_mail/*` and subscribes to `bot_mail.updated`
 * ONLY while `open` is true. Gracefully renders a zero-error disabled state when the
 * feature flag `bot_collab.mail.enabled` is false or absent (403/404).
 */
export function BotMailDrawer({
  open,
  onClose,
  initialThreadId = null,
  workItemId = null,
  onOpenWorkItem,
}: BotMailDrawerProps) {
  const { tx } = useWorkLocale();
  const [threads, setThreads] = useState<BotMailThread[]>([]);
  const [directory, setDirectory] = useState<PeerBotDirectoryEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");

  const [selectedThreadId, setSelectedThreadId] = useState<string | null>(initialThreadId);
  const selectedThreadIdRef = useRef<string | null>(selectedThreadId);
  selectedThreadIdRef.current = selectedThreadId;
  const [threadDetail, setThreadDetail] = useState<{ thread: BotMailThread; messages: BotMailMessage[] } | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [replyFromBots, setReplyFromBots] = useState<Record<string, string>>({});
  const [replyBodies, setReplyBodies] = useState<Record<string, string>>({});
  const [replyBusyByThread, setReplyBusyByThread] = useState<Record<string, boolean>>({});
  const replyDraftVersionsRef = useRef<Record<string, number>>({});
  const [closeBusy, setCloseBusy] = useState(false);

  const activeThreadId = threadDetail?.thread.thread_id ?? selectedThreadId ?? "";
  const replyFromBot = activeThreadId ? (replyFromBots[activeThreadId] ?? "") : "";
  const replyBody = activeThreadId ? (replyBodies[activeThreadId] ?? "") : "";
  const replyBusy = activeThreadId ? Boolean(replyBusyByThread[activeThreadId]) : false;

  const [composeOpen, setComposeOpen] = useState(false);
  const [composeFrom, setComposeFrom] = useState("");
  const [composeTo, setComposeTo] = useState("");
  const [composeKind, setComposeKind] = useState<BotMailKind>("question");
  const [composeSubject, setComposeSubject] = useState("");
  const [composeBody, setComposeBody] = useState("");
  const [composeWorkItemId, setComposeWorkItemId] = useState(workItemId ?? "");
  const [composeBusy, setComposeBusy] = useState(false);

  const drawerRef = useRef<HTMLElement>(null);

  useEffect(() => {
    if (open && initialThreadId) {
      setSelectedThreadId(initialThreadId);
    }
  }, [open, initialThreadId]);

  useEffect(() => {
    if (workItemId) setComposeWorkItemId(workItemId);
  }, [workItemId]);

  const loadThreads = useCallback(
    async (signal?: AbortSignal) => {
      if (!open) return;
      setLoading(true);
      setError(null);
      try {
        const res = await listBotMailThreads(
          {
            limit: 80,
            ...(workItemId ? { work_item_id: workItemId } : {}),
          },
          signal,
        );
        if (signal?.aborted) return;
        setUnavailable(false);
        setThreads(res.threads ?? []);
      } catch (err) {
        if (signal?.aborted) return;
        if (isBotCollabUnavailableError(err)) {
          setUnavailable(true);
          setThreads([]);
          setError(null);
        } else {
          setError(errorText(err));
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [open, workItemId],
  );

  const loadDirectory = useCallback(
    async (signal?: AbortSignal) => {
      if (!open) return;
      try {
        const res = await listPeerBotDirectory({}, signal);
        if (signal?.aborted) return;
        setDirectory(res.bots ?? []);
      } catch (err) {
        if (signal?.aborted) return;
        if (isBotCollabUnavailableError(err)) {
          setUnavailable(true);
        }
      }
    },
    [open],
  );

  const loadThreadDetail = useCallback(
    async (threadId: string, signal?: AbortSignal) => {
      if (!open || !threadId) return;
      setDetailLoading(true);
      setError(null);
      try {
        const res = await getBotMailThread(threadId, signal);
        if (signal?.aborted) return;
        setThreadDetail(res);
        const lastMsg = res.messages.at(-1);
        const defaultSender = lastMsg?.to_bot_id || res.thread.current_owner_bot_id || res.thread.initiator_bot_id;
        setReplyFromBots((prev) =>
          prev[threadId] ? prev : { ...prev, [threadId]: defaultSender },
        );
      } catch (err) {
        if (signal?.aborted) return;
        if (isBotCollabUnavailableError(err)) {
          setUnavailable(true);
          setThreadDetail(null);
          setError(null);
        } else {
          setError(errorText(err));
        }
      } finally {
        if (!signal?.aborted) setDetailLoading(false);
      }
    },
    [open],
  );

  const handleRealtimeReload = useCallback(
    async (signal: AbortSignal) => {
      await loadThreads(signal);
      if (selectedThreadId) {
        await loadThreadDetail(selectedThreadId, signal);
      }
    },
    [loadThreads, loadThreadDetail, selectedThreadId],
  );

  useRealtimeTopic(BOT_MAIL_TOPICS, handleRealtimeReload, {
    enabled: open && !unavailable,
    fallbackPollMs: 30_000,
    deps: [open, unavailable, workItemId, selectedThreadId],
  });

  useEffect(() => {
    if (!open || unavailable) return;
    const ctrl = new AbortController();
    void loadDirectory(ctrl.signal);
    return () => ctrl.abort();
  }, [open, unavailable, loadDirectory]);

  useEffect(() => {
    if (!open || !selectedThreadId || unavailable) {
      if (!selectedThreadId) setThreadDetail(null);
      return;
    }
    const ctrl = new AbortController();
    void loadThreadDetail(selectedThreadId, ctrl.signal);
    return () => ctrl.abort();
  }, [open, selectedThreadId, unavailable, loadThreadDetail]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        if (composeOpen) {
          setComposeOpen(false);
        } else if (selectedThreadId) {
          setSelectedThreadId(null);
        } else {
          onClose();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, composeOpen, selectedThreadId, onClose]);

  const botNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const bot of directory) {
      map.set(bot.id, bot.name || bot.id);
    }
    return map;
  }, [directory]);

  const formatBot = useCallback((botId: string) => botNameById.get(botId) ?? botId, [botNameById]);

  const filteredThreads = useMemo(() => {
    return threads.filter((t) => {
      if (kindFilter !== "all" && t.kind !== kindFilter) return false;
      if (statusFilter !== "all") {
        if (statusFilter === "open") {
          if (t.status !== "open" && t.status !== "queued" && t.status !== "delivered") return false;
        } else if (statusFilter === "circuit_broken") {
          if (t.status !== "circuit_broken" && t.status !== "blocked") return false;
        } else if (t.status !== statusFilter) {
          return false;
        }
      }
      return true;
    });
  }, [threads, kindFilter, statusFilter]);

  const circuitBrokenCount = useMemo(
    () => threads.filter((t) => t.status === "circuit_broken" || t.status === "blocked").length,
    [threads],
  );

  const handleReplySubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!threadDetail) return;
    const targetThreadId = threadDetail.thread.thread_id;
    if (replyBusyByThread[targetThreadId]) return;
    const body = (replyBodies[targetThreadId] ?? "").trim();
    const lastMessage = threadDetail.messages.at(-1);
    const sender =
      (replyFromBots[targetThreadId] ?? "").trim()
      || lastMessage?.to_bot_id
      || threadDetail.thread.current_owner_bot_id;
    if (!body || !lastMessage || !sender) return;

    const submittedVersion = replyDraftVersionsRef.current[targetThreadId] ?? 0;
    setReplyBusyByThread((prev) => ({ ...prev, [targetThreadId]: true }));
    setError(null);
    setNotice(null);
    try {
      const res = await replyBotMail({
        message_id: lastMessage.message_id,
        from_bot_id: sender,
        body,
      });
      if ((replyDraftVersionsRef.current[targetThreadId] ?? 0) === submittedVersion) {
        setReplyBodies((prev) => ({ ...prev, [targetThreadId]: "" }));
      }
      setThreadDetail((prev) =>
        prev && prev.thread.thread_id === targetThreadId
          ? {
              thread: res.thread,
              messages: prev.messages.some((m) => m.message_id === res.message.message_id)
                ? prev.messages
                : [...prev.messages, res.message],
            }
          : prev,
      );
      setThreads((prev) => prev.map((t) => (t.thread_id === res.thread.thread_id ? res.thread : t)));
      if (selectedThreadIdRef.current === targetThreadId) {
        if (res.message.wake_suppressed_reason) {
          const reasonText = wakeSuppressedLabel(res.message.wake_suppressed_reason, tx);
          setNotice(tx(`回复已发送（未唤醒对方：${reasonText}）。`, `Reply sent (wake suppressed: ${reasonText}).`));
        } else if (res.deduplicated) {
          setNotice(tx("命中幂等去重，已返回原有回复。", "Deduplicated: returned existing reply."));
        } else {
          setNotice(tx("回复已发送。", "Reply sent."));
        }
      }
    } catch (err) {
      if (selectedThreadIdRef.current === targetThreadId) {
        setError(errorText(err));
      }
    } finally {
      setReplyBusyByThread((prev) => ({ ...prev, [targetThreadId]: false }));
    }
  };

  const handleCloseThread = async (threadId: string) => {
    if (closeBusy) return;
    setCloseBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await closeBotMailThread(threadId, { reason: "operator_closed" });
      setThreads((prev) => prev.map((t) => (t.thread_id === res.thread.thread_id ? res.thread : t)));
      setThreadDetail((prev) => (prev && prev.thread.thread_id === res.thread.thread_id ? { ...prev, thread: res.thread } : prev));
      setNotice(tx("邮件线程已关闭。", "Mail thread closed."));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCloseBusy(false);
    }
  };

  const handleComposeSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (composeBusy) return;
    const fromId = composeFrom.trim() || directory[0]?.id || "";
    const toId = composeTo.trim() || directory[1]?.id || "";
    const subject = composeSubject.trim();
    const body = composeBody.trim();
    if (!fromId || !toId || !subject || !body) {
      setError(tx("请完整填写发件 Bot、收件 Bot、主题与正文。", "Please fill in sender, recipient, subject, and body."));
      return;
    }
    if (fromId === toId) {
      setError(tx("发件 Bot 与收件 Bot 不能相同。", "Sender and recipient bots must differ."));
      return;
    }
    setComposeBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await sendBotMail({
        from_bot_id: fromId,
        to_bot_id: toId,
        kind: composeKind,
        subject,
        body,
        ...(composeWorkItemId.trim() ? { work_item_id: composeWorkItemId.trim() } : {}),
      });
      setComposeOpen(false);
      setComposeSubject("");
      setComposeBody("");
      setThreads((prev) => [res.thread, ...prev.filter((t) => t.thread_id !== res.thread.thread_id)]);
      setSelectedThreadId(res.thread.thread_id);
      setThreadDetail({ thread: res.thread, messages: [res.message] });
      setNotice(tx("异步邮件已投递。", "Async bot mail sent."));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setComposeBusy(false);
    }
  };

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-background/60 backdrop-blur-[1px]" onClick={onClose}>
      <aside
        ref={drawerRef}
        role="dialog"
        aria-modal="true"
        aria-label={tx("跨 Bot 异步邮件", "Async Bot Mail")}
        data-bot-mail-drawer=""
        onClick={(event) => event.stopPropagation()}
        className="flex h-dvh w-[min(36rem,calc(100vw-1.5rem))] flex-col border-l border-border bg-background shadow-lg"
      >
        <header className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3">
          <div className="flex min-w-0 items-center gap-2">
            {selectedThreadId && !composeOpen && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setSelectedThreadId(null)}
                aria-label={tx("返回邮件列表", "Back to mail threads")}
                className="h-7 w-7 p-0"
              >
                <ArrowLeft className="h-4 w-4" aria-hidden="true" />
              </Button>
            )}
            <Mail className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 className="truncate text-sm font-semibold text-foreground">{tx("Bot 异步邮件", "Bot Mail")}</h2>
            {circuitBrokenCount > 0 && (
              <Badge variant="outline" className="border-destructive/40 bg-destructive/15 text-[11px] text-destructive tabular-nums">
                {tx(`${circuitBrokenCount} 熔断`, `${circuitBrokenCount} circuit broken`)}
              </Badge>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {!unavailable && (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant={composeOpen ? "default" : "outline"}
                  onClick={() => setComposeOpen((prev) => !prev)}
                  data-bot-mail-compose-toggle=""
                  className="h-7 gap-1 px-2 text-xs"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  {tx("发信", "Compose")}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={loading || detailLoading}
                  onClick={() => {
                    void loadThreads();
                    if (selectedThreadId) void loadThreadDetail(selectedThreadId);
                  }}
                  aria-label={tx("刷新 Bot 邮件", "Refresh Bot Mail")}
                  className="h-7 w-7 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
                >
                  <RefreshCw className={cn("h-3.5 w-3.5", (loading || detailLoading) && "animate-spin")} aria-hidden="true" />
                </Button>
              </>
            )}
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={onClose}
              aria-label={tx("关闭 Bot 邮件抽屉", "Close Bot Mail drawer")}
              className="h-7 w-7 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        </header>

        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
          {notice && (
            <div
              role="status"
              className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs text-foreground"
            >
              <span>{notice}</span>
              <button
                type="button"
                onClick={() => setNotice(null)}
                aria-label={tx("关闭通知", "Dismiss notice")}
                className="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}

          {error && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-md border border-destructive/35 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span className="min-w-0 flex-1 break-words">{error}</span>
              <button
                type="button"
                onClick={() => setError(null)}
                aria-label={tx("关闭错误", "Dismiss error")}
                className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}

          {unavailable ? (
            <div
              data-bot-mail-disabled=""
              className="rounded-lg border border-border bg-muted/25 p-5 text-center text-xs text-muted-foreground"
            >
              <p className="font-medium text-foreground">
                {tx("跨 Bot 异步邮件未启用", "Async Bot Mail is disabled")}
              </p>
              <p className="mt-1">
                {tx(
                  "当前服务端未开启 bot_collab.mail.enabled 开关，现有工作台流程不受影响。",
                  "This server has bot_collab.mail.enabled turned off or does not expose Bot Mail yet.",
                )}
              </p>
            </div>
          ) : composeOpen ? (
            <form
              onSubmit={(e) => void handleComposeSubmit(e)}
              data-bot-mail-compose-form=""
              className="space-y-3 rounded-lg border border-border bg-card p-3.5"
            >
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-foreground">{tx("发起跨 Bot 异步邮件", "Compose Bot Mail")}</h3>
                <div className="flex items-center gap-1">
                  {(["question", "handoff"] as const).map((k) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setComposeKind(k)}
                      aria-pressed={composeKind === k}
                      className={cn(
                        "rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors",
                        composeKind === k
                          ? "border-primary/50 bg-primary/15 text-primary"
                          : "border-border bg-background text-muted-foreground hover:text-foreground",
                      )}
                    >
                      {k === "question" ? tx("提问 Question", "Question") : tx("交接 Handoff", "Handoff")}
                    </button>
                  ))}
                </div>
              </div>

              <div className="grid grid-cols-2 gap-2">
                <label className="space-y-1 text-[11px] text-muted-foreground">
                  <span>{tx("发件 Bot", "From Bot")}</span>
                  {directory.length > 0 ? (
                    <select
                      value={composeFrom || directory[0]?.id || ""}
                      onChange={(e) => setComposeFrom(e.target.value)}
                      aria-label={tx("发件 Bot", "From Bot")}
                      className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      {directory.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.name || b.id} ({b.id})
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={composeFrom}
                      onChange={(e) => setComposeFrom(e.target.value)}
                      placeholder="bot-architect"
                      aria-label={tx("发件 Bot", "From Bot")}
                      className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs text-foreground"
                    />
                  )}
                </label>

                <label className="space-y-1 text-[11px] text-muted-foreground">
                  <span>{tx("收件 Bot", "To Bot")}</span>
                  {directory.length > 0 ? (
                    <select
                      value={composeTo || directory[1]?.id || directory[0]?.id || ""}
                      onChange={(e) => setComposeTo(e.target.value)}
                      aria-label={tx("收件 Bot", "To Bot")}
                      className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      {directory.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.name || b.id} ({b.id})
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={composeTo}
                      onChange={(e) => setComposeTo(e.target.value)}
                      placeholder="bot-reviewer"
                      aria-label={tx("收件 Bot", "To Bot")}
                      className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs text-foreground"
                    />
                  )}
                </label>
              </div>

              <label className="block space-y-1 text-[11px] text-muted-foreground">
                <span>{tx("主题", "Subject")}</span>
                <input
                  type="text"
                  required
                  maxLength={200}
                  value={composeSubject}
                  onChange={(e) => setComposeSubject(e.target.value)}
                  placeholder={tx("简述需要协助的问题或交接事项", "Brief subject for question or handoff")}
                  className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                />
              </label>

              <label className="block space-y-1 text-[11px] text-muted-foreground">
                <span>{tx("关联 Work Item ID（可选）", "Linked Work Item ID (optional)")}</span>
                <input
                  type="text"
                  value={composeWorkItemId}
                  onChange={(e) => setComposeWorkItemId(e.target.value)}
                  placeholder="wi_..."
                  className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                />
              </label>

              <label className="block space-y-1 text-[11px] text-muted-foreground">
                <span>{tx("正文", "Body")}</span>
                <textarea
                  required
                  rows={4}
                  value={composeBody}
                  onChange={(e) => setComposeBody(e.target.value)}
                  placeholder={tx("输入具体上下文、问题或交接验收标准…", "Provide context, question, or handoff criteria…")}
                  className="w-full resize-y rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                />
              </label>

              <div className="flex items-center justify-end gap-2">
                <Button type="button" size="sm" variant="ghost" onClick={() => setComposeOpen(false)}>
                  {tx("取消", "Cancel")}
                </Button>
                <Button type="submit" size="sm" disabled={composeBusy} className="gap-1.5">
                  {composeBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
                  {tx("发送邮件", "Send Mail")}
                </Button>
              </div>
            </form>
          ) : selectedThreadId ? (
            detailLoading && !threadDetail ? (
              <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                {tx("正在加载邮件线程…", "Loading thread…")}
              </div>
            ) : threadDetail ? (
              <div data-bot-mail-thread-detail={threadDetail.thread.thread_id} className="space-y-3">
                <div className="rounded-lg border border-border bg-card p-3.5">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge
                          variant="outline"
                          className={cn(
                            "text-[10px]",
                            threadDetail.thread.kind === "handoff"
                              ? "border-warning/40 bg-warning/10 text-warning"
                              : "border-primary/40 bg-primary/10 text-primary",
                          )}
                        >
                          {threadDetail.thread.kind === "handoff" ? (
                            <Repeat2 className="mr-1 h-3 w-3" aria-hidden="true" />
                          ) : (
                            <MessageCircleQuestion className="mr-1 h-3 w-3" aria-hidden="true" />
                          )}
                          {threadDetail.thread.kind === "handoff" ? tx("交接", "Handoff") : tx("提问", "Question")}
                        </Badge>
                        {(() => {
                          const st = statusBadgeMeta(threadDetail.thread.status, tx);
                          return (
                            <Badge variant="outline" className={cn("text-[10px]", st.className)}>
                              {st.label}
                            </Badge>
                          );
                        })()}
                        <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
                          {tx(
                            `跳数 ${threadDetail.thread.hop_count}/${threadDetail.thread.max_hops}`,
                            `Hops ${threadDetail.thread.hop_count}/${threadDetail.thread.max_hops}`,
                          )}
                        </Badge>
                      </div>
                      <h3 className="break-words text-sm font-semibold text-foreground">{threadDetail.thread.subject}</h3>
                      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                        <span className="font-mono">{formatBot(threadDetail.thread.initiator_bot_id)}</span>
                        <ArrowRight className="h-3 w-3" aria-hidden="true" />
                        <span className="font-mono font-medium text-foreground">
                          {formatBot(threadDetail.thread.current_owner_bot_id)}
                        </span>
                        {threadDetail.thread.work_item_id && (
                          <button
                            type="button"
                            onClick={() => onOpenWorkItem?.(threadDetail.thread.work_item_id!)}
                            data-linked-work-item={threadDetail.thread.work_item_id}
                            className="inline-flex items-center gap-1 rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                          >
                            <Link2 className="h-2.5 w-2.5" aria-hidden="true" />
                            {threadDetail.thread.work_item_id}
                          </button>
                        )}
                      </div>
                    </div>
                    {threadDetail.thread.status !== "closed" && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={closeBusy}
                        onClick={() => void handleCloseThread(threadDetail.thread.thread_id)}
                        data-bot-mail-close-thread=""
                        className="h-7 shrink-0 gap-1 px-2 text-xs"
                      >
                        <Ban className="h-3 w-3" aria-hidden="true" />
                        {tx("关闭线程", "Close thread")}
                      </Button>
                    )}
                  </div>

                  {threadDetail.thread.status === "circuit_broken" && (
                    <div
                      role="alert"
                      data-circuit-broken-banner=""
                      className="mt-3 flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                    >
                      <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                      <div className="min-w-0 flex-1 space-y-1">
                        <p className="font-semibold">
                          {tx("该线程已触发跳数熔断，停止自动唤醒", "Thread circuit-broken; automatic wakeups stopped")}
                        </p>
                        <p className="text-[11px] opacity-90">
                          {threadDetail.thread.circuit_break_reason || tx("已达到最大允许跳数，请人工裁决或关闭线程。", "Maximum hop limit reached. Close the thread or intervene below.")}
                        </p>
                      </div>
                    </div>
                  )}
                </div>

                {/* Message stream */}
                <ul className="space-y-2" aria-label={tx("邮件消息记录", "Mail messages")}>
                  {threadDetail.messages.map((msg) => {
                    const suppressed = wakeSuppressedLabel(msg.wake_suppressed_reason, tx);
                    return (
                      <li
                        key={msg.message_id}
                        data-bot-mail-message={msg.message_id}
                        className="rounded-lg border border-border bg-card px-3.5 py-2.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px]">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge variant="secondary" className="font-mono text-[10px]">
                              {formatBot(msg.from_bot_id)}
                            </Badge>
                            <ArrowRight className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                            <Badge variant="outline" className="font-mono text-[10px]">
                              {formatBot(msg.to_bot_id)}
                            </Badge>
                            <span className="font-mono text-[10px] text-muted-foreground">#{msg.hop_no}</span>
                          </div>
                          <span className="text-[10px] text-muted-foreground tabular-nums">
                            {formatClock(msg.created_at)}
                          </span>
                        </div>
                        <p className="mt-2 whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground">
                          {msg.body}
                        </p>
                        <div className="mt-2 flex flex-wrap items-center gap-1.5">
                          {msg.wakes_target ? (
                            <Badge variant="outline" className="border-success/40 bg-success/10 text-[10px] text-success">
                              <Sparkles className="mr-1 h-2.5 w-2.5" aria-hidden="true" />
                              {tx("已唤醒对方", "Wakes recipient")}
                            </Badge>
                          ) : suppressed ? (
                            <Badge
                              variant="outline"
                              data-wake-suppressed={msg.wake_suppressed_reason ?? ""}
                              className="border-warning/40 bg-warning/10 text-[10px] text-warning"
                            >
                              {suppressed}
                            </Badge>
                          ) : null}
                        </div>
                      </li>
                    );
                  })}
                </ul>

                {/* Operator / Bot Reply composer */}
                {threadDetail.thread.status !== "closed" && (
                  <form
                    onSubmit={(e) => void handleReplySubmit(e)}
                    data-bot-mail-reply-form=""
                    className="space-y-2 rounded-lg border border-border bg-muted/20 p-3"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <label className="text-[11px] font-medium text-muted-foreground">
                        {tx("回复身份（Bot）", "Reply as Bot")}
                      </label>
                      <input
                        type="text"
                        value={replyFromBot}
                        onChange={(e) => {
                          const val = e.target.value;
                          if (activeThreadId) {
                            setReplyFromBots((prev) => ({ ...prev, [activeThreadId]: val }));
                          }
                        }}
                        aria-label={tx("回复身份（Bot）", "Reply as Bot")}
                        className="w-44 rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      />
                    </div>
                    <textarea
                      rows={3}
                      value={replyBody}
                      onChange={(e) => {
                        const val = e.target.value;
                        if (activeThreadId) {
                          replyDraftVersionsRef.current[activeThreadId] =
                            (replyDraftVersionsRef.current[activeThreadId] ?? 0) + 1;
                          setReplyBodies((prev) => ({ ...prev, [activeThreadId]: val }));
                        }
                      }}
                      onKeyDown={(e) => {
                        if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                          e.preventDefault();
                          void handleReplySubmit(e);
                        }
                      }}
                      placeholder={tx("输入回复内容（Ctrl/Cmd+Enter 发送）…", "Write a reply (Ctrl/Cmd+Enter to send)…")}
                      aria-label={tx("回复内容", "Reply body")}
                      className="w-full resize-y rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    />
                    <div className="flex items-center justify-end">
                      <Button
                        type="submit"
                        size="sm"
                        disabled={replyBusy || !replyBody.trim()}
                        className="gap-1.5"
                      >
                        {replyBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
                        {tx("发送回复", "Send Reply")}
                      </Button>
                    </div>
                  </form>
                )}
              </div>
            ) : null
          ) : (
            <>
              {/* Filters */}
              <div className="space-y-2">
                <div className="flex flex-wrap items-center gap-1" role="group" aria-label={tx("按类型筛选", "Filter by kind")}>
                  {(
                    [
                      ["all", tx("全部类型", "All kinds")],
                      ["question", tx("提问", "Question")],
                      ["handoff", tx("交接", "Handoff")],
                    ] as const
                  ).map(([val, label]) => (
                    <button
                      key={val}
                      type="button"
                      onClick={() => setKindFilter(val)}
                      aria-pressed={kindFilter === val}
                      data-mail-kind-filter={val}
                      className={cn(
                        "rounded-md border px-2 py-1 text-[11px] font-medium transition-colors",
                        kindFilter === val
                          ? "border-primary/50 bg-primary/15 text-primary"
                          : "border-border bg-card text-muted-foreground hover:text-foreground",
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <div className="flex flex-wrap items-center gap-1" role="group" aria-label={tx("按状态筛选", "Filter by status")}>
                  {(
                    [
                      ["all", tx("全部状态", "All")],
                      ["open", tx("进行中", "Open")],
                      ["answered", tx("已回复", "Answered")],
                      ["accepted", tx("已接盘", "Accepted")],
                      ["circuit_broken", tx("已熔断", "Circuit broken")],
                      ["closed", tx("已关闭", "Closed")],
                    ] as const
                  ).map(([val, label]) => (
                    <button
                      key={val}
                      type="button"
                      onClick={() => setStatusFilter(val)}
                      aria-pressed={statusFilter === val}
                      data-mail-status-filter={val}
                      className={cn(
                        "rounded-md border px-2 py-0.5 text-[11px] transition-colors",
                        statusFilter === val
                          ? "border-primary/50 bg-primary/15 font-medium text-primary"
                          : "border-border bg-background text-muted-foreground hover:text-foreground",
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              {loading && threads.length === 0 ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  {tx("正在加载跨 Bot 邮件…", "Loading Bot Mail threads…")}
                </div>
              ) : filteredThreads.length === 0 ? (
                <div className="rounded-lg border border-border bg-muted/25 p-6 text-center text-xs text-muted-foreground">
                  {tx("当前筛选条件下没有 Bot 邮件线程。", "No Bot Mail threads match the current filter.")}
                </div>
              ) : (
                <ul className="space-y-2" aria-label={tx("邮件线程列表", "Bot mail threads")}>
                  {filteredThreads.map((thread) => {
                    const st = statusBadgeMeta(thread.status, tx);
                    return (
                      <li key={thread.thread_id} data-bot-mail-thread-row={thread.thread_id}>
                        <div className="rounded-lg border border-border bg-card p-3 transition-colors hover:border-primary/40">
                          <div className="flex items-start justify-between gap-2">
                            <button
                              type="button"
                              onClick={() => setSelectedThreadId(thread.thread_id)}
                              className="min-w-0 flex-1 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                            >
                              <div className="flex flex-wrap items-center gap-1.5">
                                <Badge
                                  variant="outline"
                                  className={cn(
                                    "text-[10px]",
                                    thread.kind === "handoff"
                                      ? "border-warning/40 bg-warning/10 text-warning"
                                      : "border-primary/40 bg-primary/10 text-primary",
                                  )}
                                >
                                  {thread.kind === "handoff" ? tx("交接", "Handoff") : tx("提问", "Question")}
                                </Badge>
                                <Badge variant="outline" className={cn("text-[10px]", st.className)}>
                                  {st.label}
                                </Badge>
                                <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
                                  {thread.hop_count}/{thread.max_hops}
                                </Badge>
                              </div>
                              <p className="mt-1.5 break-words text-xs font-semibold text-foreground">{thread.subject}</p>
                              <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                                <span className="font-mono">{formatBot(thread.initiator_bot_id)}</span>
                                <ArrowRight className="h-3 w-3" aria-hidden="true" />
                                <span className="font-mono text-foreground">{formatBot(thread.current_owner_bot_id)}</span>
                                {thread.updated_at && (
                                  <span className="ml-auto text-[10px] tabular-nums">{formatClock(thread.updated_at)}</span>
                                )}
                              </div>
                            </button>
                          </div>
                          {thread.work_item_id && (
                            <div className="mt-2 flex items-center gap-1.5 border-t border-border/50 pt-1.5">
                              <button
                                type="button"
                                onClick={() => onOpenWorkItem?.(thread.work_item_id!)}
                                data-thread-work-item-chip={thread.work_item_id}
                                className="inline-flex items-center gap-1 rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                              >
                                <CheckCircle2 className="h-2.5 w-2.5" aria-hidden="true" />
                                {thread.work_item_id}
                              </button>
                            </div>
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </div>
      </aside>
    </div>
  );
}
