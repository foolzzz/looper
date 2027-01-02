import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  ArrowLeft,
  Bot,
  Circle,
  CircleDot,
  Crown,
  Eye,
  Link2,
  Loader2,
  MessagesSquare,
  Plus,
  RefreshCw,
  Send,
  ShieldAlert,
  Sparkles,
  VolumeX,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  ComposerAutocomplete,
  computeComposerSuggestions,
  type ComposerMentionItem,
  type ComposerSuggestion,
} from "@/components/composer-autocomplete";
import {
  archiveBotRoom,
  BOT_ROOM_MESSAGE_TOPIC,
  createBotRoom,
  getBotRoom,
  isBotCollabUnavailableError,
  listBotRooms,
  listPeerBotDirectory,
  messageSuppressedBots,
  messageWokenBots,
  postBotRoomMessage,
  type BotGroupRoom,
  type BotGroupRoomMember,
  type BotGroupRoomMessage,
  type PeerBotDirectoryEntry,
} from "@/lib/bot-collab-api";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const BOT_ROOM_TOPICS = [BOT_ROOM_MESSAGE_TOPIC] as const;

export interface BotGroupRoomPanelProps {
  open: boolean;
  onClose: () => void;
  initialRoomId?: string | null;
  workItemId?: string | null;
  onOpenWorkItem?: (workItemId: string) => void;
}

function formatClock(iso: string | null | undefined): string {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return iso;
  return new Date(ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

function roomSuppressedLabel(reason: string | null | undefined, tx: (zh: string, en: string) => string): string | null {
  if (!reason) return null;
  switch (reason) {
    case "polite_ack_echo":
      return tx("已抑制回声", "Echo suppressed");
    case "no_explicit_mention":
      return tx("无显式 @ 提及", "No explicit @mention");
    case "fanout_capped":
      return tx("已达扇出上限", "Fanout capped");
    case "auto_round_limit":
      return tx("已达自动轮次上限", "Auto-round limit reached");
    case "observer_or_muted":
      return tx("观察者或已静音", "Observer or muted");
    default:
      return reason;
  }
}

function memberRoleLabel(role: string, tx: (zh: string, en: string) => string): string {
  switch (role) {
    case "coordinator":
      return tx("协调者", "Coordinator");
    case "observer":
      return tx("观察者", "Observer");
    default:
      return tx("成员", "Member");
  }
}

/**
 * Lazy-loaded Multi-Bot Group Rooms drawer & conversation panel.
 * Zero startup requests: fetches `/api/v1/bot_rooms/*` and subscribes to `bot_room.message`
 * ONLY while `open` is true. Gracefully degrades on 403/404 (`bot_collab.rooms.enabled=false`).
 */
export function BotGroupRoomPanel({
  open,
  onClose,
  initialRoomId = null,
  workItemId = null,
  onOpenWorkItem,
}: BotGroupRoomPanelProps) {
  const { locale, tx } = useWorkLocale();
  const [rooms, setRooms] = useState<BotGroupRoom[]>([]);
  const [directory, setDirectory] = useState<PeerBotDirectoryEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [selectedRoomId, setSelectedRoomId] = useState<string | null>(initialRoomId);
  const selectedRoomIdRef = useRef<string | null>(selectedRoomId);
  selectedRoomIdRef.current = selectedRoomId;
  const [roomDetail, setRoomDetail] = useState<{
    room: BotGroupRoom;
    members: BotGroupRoomMember[];
    messages: BotGroupRoomMessage[];
  } | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [draftsByRoom, setDraftsByRoom] = useState<Record<string, string>>({});
  const [sendingByRoom, setSendingByRoom] = useState<Record<string, boolean>>({});
  const draftVersionsRef = useRef<Record<string, number>>({});
  const [caret, setCaret] = useState(0);
  const [activeMentionIdx, setActiveMentionIdx] = useState(0);
  const [archiving, setArchiving] = useState(false);

  const activeRoomId = roomDetail?.room.room_id ?? selectedRoomId ?? "";
  const draft = activeRoomId ? (draftsByRoom[activeRoomId] ?? "") : "";
  const sending = activeRoomId ? Boolean(sendingByRoom[activeRoomId]) : false;

  const setActiveDraft = useCallback((roomId: string, value: string) => {
    if (!roomId) return;
    draftVersionsRef.current[roomId] = (draftVersionsRef.current[roomId] ?? 0) + 1;
    setDraftsByRoom((prev) => ({ ...prev, [roomId]: value }));
  }, []);

  const [createOpen, setCreateOpen] = useState(false);
  const [newName, setNewName] = useState("");
  const [newTopic, setNewTopic] = useState("");
  const [newSelectedBots, setNewSelectedBots] = useState<string[]>([]);
  const [newCoordinator, setNewCoordinator] = useState("");
  const [newWorkItemId, setNewWorkItemId] = useState(workItemId ?? "");
  const [creating, setCreating] = useState(false);

  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (open && initialRoomId) {
      setSelectedRoomId(initialRoomId);
    }
  }, [open, initialRoomId]);

  useEffect(() => {
    if (workItemId) setNewWorkItemId(workItemId);
  }, [workItemId]);

  const loadRooms = useCallback(
    async (signal?: AbortSignal) => {
      if (!open) return;
      setLoading(true);
      setError(null);
      try {
        const res = await listBotRooms(
          {
            limit: 50,
            ...(workItemId ? { work_item_id: workItemId } : {}),
          },
          signal,
        );
        if (signal?.aborted) return;
        setUnavailable(false);
        setRooms(res.rooms ?? []);
      } catch (err) {
        if (signal?.aborted) return;
        if (isBotCollabUnavailableError(err)) {
          setUnavailable(true);
          setRooms([]);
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

  const loadRoomDetail = useCallback(
    async (roomId: string, signal?: AbortSignal) => {
      if (!open || !roomId) return;
      setDetailLoading(true);
      setError(null);
      try {
        const res = await getBotRoom(roomId, { limit: 60, signal });
        if (signal?.aborted) return;
        setRoomDetail(res);
      } catch (err) {
        if (signal?.aborted) return;
        if (isBotCollabUnavailableError(err)) {
          setUnavailable(true);
          setRoomDetail(null);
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
      await loadRooms(signal);
      if (selectedRoomId) {
        await loadRoomDetail(selectedRoomId, signal);
      }
    },
    [loadRooms, loadRoomDetail, selectedRoomId],
  );

  useRealtimeTopic(BOT_ROOM_TOPICS, handleRealtimeReload, {
    enabled: open && !unavailable,
    fallbackPollMs: 30_000,
    deps: [open, unavailable, workItemId, selectedRoomId],
  });

  useEffect(() => {
    if (!open || unavailable || !createOpen) return;
    const ctrl = new AbortController();
    listPeerBotDirectory({}, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) setDirectory(res.bots ?? []);
      })
      .catch(() => {
        // Directory is optional when creating a room; manual bot IDs still work.
      });
    return () => ctrl.abort();
  }, [open, unavailable, createOpen]);

  useEffect(() => {
    if (!open || !selectedRoomId || unavailable) {
      if (!selectedRoomId) setRoomDetail(null);
      return;
    }
    const ctrl = new AbortController();
    void loadRoomDetail(selectedRoomId, ctrl.signal);
    return () => ctrl.abort();
  }, [open, selectedRoomId, unavailable, loadRoomDetail]);

  const mentionCandidates = useMemo<ComposerMentionItem[]>(() => {
    if (!roomDetail) return [];
    return roomDetail.members.map((m) => {
      const role = memberRoleLabel(m.role, tx);
      const flags = [role, m.muted ? tx("已静音", "Muted") : null].filter(Boolean).join(" · ");
      return {
        id: `role:${m.bot_id}`,
        category: "role",
        label: m.bot_id,
        insertText: `@${m.bot_id}`,
        description: m.name && m.name !== m.bot_id ? `${m.name} (${flags})` : flags,
        keywords: [m.bot_id, m.name ?? "", m.role].filter(Boolean),
      };
    });
  }, [roomDetail, tx]);

  const autocomplete = useMemo(() => {
    if (!roomDetail) return null;
    const result = computeComposerSuggestions(draft, caret, "manager", mentionCandidates, locale);
    if (!result) return null;
    // Only surface @mention suggestions inside Bot Group Rooms (not manager slash commands).
    const mentionItems = result.items.filter((item) => item.kind === "mention");
    if (mentionItems.length === 0) return null;
    return { ...result, items: mentionItems };
  }, [roomDetail, draft, caret, mentionCandidates, locale]);

  useEffect(() => {
    setActiveMentionIdx(0);
  }, [autocomplete?.items.length, autocomplete?.triggerStart]);

  const applyMentionSuggestion = useCallback(
    (item: ComposerSuggestion) => {
      if (!autocomplete || !activeRoomId) return;
      const before = draft.slice(0, autocomplete.triggerStart);
      const after = draft.slice(autocomplete.triggerEnd);
      const inserted = `${item.insertText} `;
      const nextDraft = `${before}${inserted}${after}`;
      const nextCaret = before.length + inserted.length;
      setActiveDraft(activeRoomId, nextDraft);
      setCaret(nextCaret);
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(nextCaret, nextCaret);
        }
      });
    },
    [autocomplete, activeRoomId, draft, setActiveDraft],
  );

  const insertMemberMention = useCallback(
    (botId: string) => {
      if (!activeRoomId) return;
      const prefix = draft && !/\s$/.test(draft) ? `${draft} ` : draft;
      const next = `${prefix}@${botId} `;
      setActiveDraft(activeRoomId, next);
      setCaret(next.length);
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(next.length, next.length);
        }
      });
    },
    [activeRoomId, draft, setActiveDraft],
  );

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        if (autocomplete) return; // Handled by textarea keydown.
        event.preventDefault();
        if (createOpen) {
          setCreateOpen(false);
        } else if (selectedRoomId) {
          setSelectedRoomId(null);
        } else {
          onClose();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, autocomplete, createOpen, selectedRoomId, onClose]);

  const handleSendMessage = async (event?: React.FormEvent) => {
    event?.preventDefault();
    if (!roomDetail) return;
    const targetRoomId = roomDetail.room.room_id;
    if (sendingByRoom[targetRoomId]) return;
    const body = (draftsByRoom[targetRoomId] ?? "").trim();
    if (!body) return;
    const submittedVersion = draftVersionsRef.current[targetRoomId] ?? 0;
    setSendingByRoom((prev) => ({ ...prev, [targetRoomId]: true }));
    setError(null);
    setNotice(null);
    try {
      const res = await postBotRoomMessage({ room_id: targetRoomId, body });
      if ((draftVersionsRef.current[targetRoomId] ?? 0) === submittedVersion) {
        setDraftsByRoom((prev) => ({ ...prev, [targetRoomId]: "" }));
        if (selectedRoomIdRef.current === targetRoomId) {
          setCaret(0);
        }
      }
      setRoomDetail((prev) =>
        prev && prev.room.room_id === targetRoomId
          ? {
              ...prev,
              messages: prev.messages.some((m) => m.message_id === res.message.message_id)
                ? prev.messages
                : [...prev.messages, res.message],
            }
          : prev,
      );
      if (selectedRoomIdRef.current === targetRoomId && res.suppressed_bots.length > 0) {
        setNotice(
          tx(
            `已发送；受扇出上限限制，以下 Bot 未唤醒：${res.suppressed_bots.join(", ")}`,
            `Sent; fanout cap suppressed wakeup for: ${res.suppressed_bots.join(", ")}`,
          ),
        );
      }
    } catch (err) {
      if (selectedRoomIdRef.current === targetRoomId) {
        setError(errorText(err));
      }
    } finally {
      setSendingByRoom((prev) => ({ ...prev, [targetRoomId]: false }));
    }
  };

  const handleArchiveRoom = async (roomId: string) => {
    if (archiving) return;
    setArchiving(true);
    setError(null);
    try {
      const res = await archiveBotRoom(roomId);
      setRooms((prev) => prev.map((r) => (r.room_id === res.room.room_id ? res.room : r)));
      setRoomDetail((prev) => (prev && prev.room.room_id === res.room.room_id ? { ...prev, room: res.room } : prev));
      setNotice(tx("协作群已归档。", "Group room archived."));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setArchiving(false);
    }
  };

  const handleCreateRoom = async (event: React.FormEvent) => {
    event.preventDefault();
    if (creating) return;
    const name = newName.trim();
    if (!name || newSelectedBots.length === 0) {
      setError(tx("请输入群名称并至少选择 1 个成员 Bot。", "Enter a room name and select at least one bot."));
      return;
    }
    setCreating(true);
    setError(null);
    try {
      const res = await createBotRoom({
        name,
        topic: newTopic.trim() || undefined,
        member_bot_ids: newSelectedBots,
        coordinator_bot_id: newCoordinator || newSelectedBots[0] || null,
        work_item_id: newWorkItemId.trim() || null,
      });
      setCreateOpen(false);
      setNewName("");
      setNewTopic("");
      setNewSelectedBots([]);
      setNewCoordinator("");
      setRooms((prev) => [res.room, ...prev.filter((r) => r.room_id !== res.room.room_id)]);
      setSelectedRoomId(res.room.room_id);
      setRoomDetail({ room: res.room, members: res.members, messages: [] });
      setNotice(tx("多 Bot 协作群已创建。", "Multi-bot group room created."));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCreating(false);
    }
  };

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-background/60 backdrop-blur-[1px]" onClick={onClose}>
      <aside
        role="dialog"
        aria-modal="true"
        aria-label={tx("多 Bot 协作群", "Multi-Bot Group Rooms")}
        data-bot-group-room-panel=""
        onClick={(event) => event.stopPropagation()}
        className="flex h-dvh w-[min(38rem,calc(100vw-1.5rem))] flex-col border-l border-border bg-background shadow-lg"
      >
        <header className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3">
          <div className="flex min-w-0 items-center gap-2">
            {selectedRoomId && !createOpen && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setSelectedRoomId(null)}
                aria-label={tx("返回群列表", "Back to rooms list")}
                className="h-7 w-7 p-0"
              >
                <ArrowLeft className="h-4 w-4" aria-hidden="true" />
              </Button>
            )}
            <MessagesSquare className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 className="truncate text-sm font-semibold text-foreground">
              {selectedRoomId && roomDetail ? roomDetail.room.name : tx("多 Bot 协作群", "Bot Group Rooms")}
            </h2>
            {selectedRoomId && roomDetail && (
              <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
                {tx(
                  `轮次 ${roomDetail.room.auto_round_count}/${roomDetail.room.max_auto_rounds}`,
                  `Rounds ${roomDetail.room.auto_round_count}/${roomDetail.room.max_auto_rounds}`,
                )}
              </Badge>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {!unavailable && (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant={createOpen ? "default" : "outline"}
                  onClick={() => setCreateOpen((prev) => !prev)}
                  data-bot-room-create-toggle=""
                  className="h-7 gap-1 px-2 text-xs"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  {tx("建群", "New Room")}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={loading || detailLoading}
                  onClick={() => {
                    void loadRooms();
                    if (selectedRoomId) void loadRoomDetail(selectedRoomId);
                  }}
                  aria-label={tx("刷新协作群", "Refresh Bot Rooms")}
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
              aria-label={tx("关闭协作群面板", "Close Bot Group Rooms panel")}
              className="h-7 w-7 p-0 pointer-coarse:h-11 pointer-coarse:w-11"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        </header>

        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          {(notice || error) && (
            <div className="shrink-0 space-y-2 border-b border-border/60 px-4 py-2.5">
              {notice && (
                <div
                  role="status"
                  className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-1.5 text-xs text-foreground"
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
                  className="flex items-start gap-2 rounded-md border border-destructive/35 bg-destructive/10 px-3 py-1.5 text-xs text-destructive"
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
            </div>
          )}

          {unavailable ? (
            <div className="p-4">
              <div
                data-bot-rooms-disabled=""
                className="rounded-lg border border-border bg-muted/25 p-5 text-center text-xs text-muted-foreground"
              >
                <p className="font-medium text-foreground">
                  {tx("多 Bot 协作群未启用", "Multi-Bot Group Rooms are disabled")}
                </p>
                <p className="mt-1">
                  {tx(
                    "当前服务端未开启 bot_collab.rooms.enabled 开关，现有工作台流程不受影响。",
                    "This server has bot_collab.rooms.enabled turned off or does not expose Group Rooms yet.",
                  )}
                </p>
              </div>
            </div>
          ) : createOpen ? (
            <div className="min-h-0 flex-1 overflow-y-auto p-4">
              <form
                onSubmit={(e) => void handleCreateRoom(e)}
                data-bot-room-create-form=""
                className="space-y-3 rounded-lg border border-border bg-card p-3.5"
              >
                <h3 className="text-xs font-semibold text-foreground">{tx("创建多 Bot 协作群", "Create Bot Group Room")}</h3>
                <label className="block space-y-1 text-[11px] text-muted-foreground">
                  <span>{tx("群名称", "Room Name")}</span>
                  <input
                    type="text"
                    required
                    maxLength={120}
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    placeholder={tx("例如：发布前联调讨论群", "e.g., Release triage room")}
                    className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                  />
                </label>

                <label className="block space-y-1 text-[11px] text-muted-foreground">
                  <span>{tx("主题（可选）", "Topic (optional)")}</span>
                  <input
                    type="text"
                    value={newTopic}
                    onChange={(e) => setNewTopic(e.target.value)}
                    placeholder={tx("聚焦讨论目标", "Focused discussion goal")}
                    className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
                  />
                </label>

                <div className="space-y-1.5">
                  <span className="text-[11px] text-muted-foreground">{tx("选择成员 Bot", "Select Member Bots")}</span>
                  {directory.length > 0 ? (
                    <div className="flex flex-wrap gap-1.5">
                      {directory.map((bot) => {
                        const selected = newSelectedBots.includes(bot.id);
                        return (
                          <button
                            key={bot.id}
                            type="button"
                            onClick={() => {
                              setNewSelectedBots((prev) =>
                                prev.includes(bot.id) ? prev.filter((id) => id !== bot.id) : [...prev, bot.id],
                              );
                            }}
                            aria-pressed={selected}
                            className={cn(
                              "inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs transition-colors",
                              selected
                                ? "border-primary/50 bg-primary/15 text-primary"
                                : "border-border bg-background text-muted-foreground hover:text-foreground",
                            )}
                          >
                            <Bot className="h-3 w-3" aria-hidden="true" />
                            <span>{bot.name || bot.id}</span>
                          </button>
                        );
                      })}
                    </div>
                  ) : (
                    <input
                      type="text"
                      value={newSelectedBots.join(",")}
                      onChange={(e) =>
                        setNewSelectedBots(
                          e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        )
                      }
                      placeholder="bot-architect, bot-reviewer"
                      aria-label={tx("成员 Bot IDs", "Member Bot IDs")}
                      className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                    />
                  )}
                </div>

                {newSelectedBots.length > 0 && (
                  <label className="block space-y-1 text-[11px] text-muted-foreground">
                    <span>{tx("协调者 Bot（可选）", "Coordinator Bot (optional)")}</span>
                    <select
                      value={newCoordinator || newSelectedBots[0]}
                      onChange={(e) => setNewCoordinator(e.target.value)}
                      className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-xs text-foreground"
                    >
                      {newSelectedBots.map((id) => (
                        <option key={id} value={id}>
                          {id}
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                <label className="block space-y-1 text-[11px] text-muted-foreground">
                  <span>{tx("关联 Work Item ID（可选）", "Linked Work Item ID (optional)")}</span>
                  <input
                    type="text"
                    value={newWorkItemId}
                    onChange={(e) => setNewWorkItemId(e.target.value)}
                    placeholder="wi_..."
                    className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
                  />
                </label>

                <div className="flex items-center justify-end gap-2">
                  <Button type="button" size="sm" variant="ghost" onClick={() => setCreateOpen(false)}>
                    {tx("取消", "Cancel")}
                  </Button>
                  <Button type="submit" size="sm" disabled={creating}>
                    {creating && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
                    {tx("创建协作群", "Create Room")}
                  </Button>
                </div>
              </form>
            </div>
          ) : selectedRoomId ? (
            detailLoading && !roomDetail ? (
              <div className="flex flex-1 items-center justify-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                {tx("正在加载协作群…", "Loading group room…")}
              </div>
            ) : roomDetail ? (
              <div data-bot-room-detail={roomDetail.room.room_id} className="flex min-h-0 flex-1 flex-col overflow-hidden">
                {/* Room metadata + compact member strip */}
                <div className="shrink-0 space-y-2 border-b border-border bg-muted/15 px-4 py-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                    <div className="flex flex-wrap items-center gap-1.5 text-muted-foreground">
                      {roomDetail.room.topic && <span className="truncate text-foreground">{roomDetail.room.topic}</span>}
                      <Badge variant="outline" className="text-[10px]">
                        {tx(`单条最多唤醒 ${roomDetail.room.max_wakes_per_message}`, `Max wakes ${roomDetail.room.max_wakes_per_message}`)}
                      </Badge>
                      {roomDetail.room.work_item_id && (
                        <button
                          type="button"
                          onClick={() => onOpenWorkItem?.(roomDetail.room.work_item_id!)}
                          data-room-work-item-chip={roomDetail.room.work_item_id}
                          className="inline-flex items-center gap-1 rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20"
                        >
                          <Link2 className="h-2.5 w-2.5" aria-hidden="true" />
                          {roomDetail.room.work_item_id}
                        </button>
                      )}
                    </div>
                    {roomDetail.room.status === "active" ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={archiving}
                        onClick={() => void handleArchiveRoom(roomDetail.room.room_id)}
                        data-bot-room-archive=""
                        className="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
                      >
                        <Archive className="h-3 w-3" aria-hidden="true" />
                        {tx("归档", "Archive")}
                      </Button>
                    ) : (
                      <Badge variant="outline" className="text-[10px] text-muted-foreground">
                        {tx("已归档", "Archived")}
                      </Badge>
                    )}
                  </div>

                  {/* Compact member strip */}
                  <div
                    data-bot-room-member-strip=""
                    aria-label={tx("群成员", "Room members")}
                    className="flex flex-wrap items-center gap-1.5"
                  >
                    {roomDetail.members.map((member) => {
                      const isOnline = member.online ?? member.enabled !== false;
                      return (
                        <button
                          key={member.bot_id}
                          type="button"
                          onClick={() => insertMemberMention(member.bot_id)}
                          data-bot-room-member={member.bot_id}
                          title={tx(`点击插入 @${member.bot_id}`, `Click to insert @${member.bot_id}`)}
                          className={cn(
                            "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                            member.muted
                              ? "border-border bg-muted/40 text-muted-foreground"
                              : "border-border bg-card text-foreground hover:border-primary/40",
                          )}
                        >
                          {isOnline ? (
                            <CircleDot className="h-2.5 w-2.5 text-success" aria-label={tx("在线", "Online")} />
                          ) : (
                            <Circle className="h-2.5 w-2.5 text-muted-foreground" aria-label={tx("空闲", "Idle")} />
                          )}
                          <span className="font-mono">{member.name || member.bot_id}</span>
                          {member.role === "coordinator" && (
                            <Crown className="h-2.5 w-2.5 text-warning" aria-label={tx("协调者", "Coordinator")} />
                          )}
                          {member.role === "observer" && (
                            <Eye className="h-2.5 w-2.5 text-muted-foreground" aria-label={tx("观察者", "Observer")} />
                          )}
                          {member.muted && (
                            <VolumeX className="h-2.5 w-2.5 text-muted-foreground" aria-label={tx("已静音", "Muted")} />
                          )}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Message stream */}
                <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-4" aria-label={tx("群消息流", "Room messages")}>
                  {roomDetail.messages.length === 0 ? (
                    <div className="rounded-lg border border-border bg-muted/20 p-6 text-center text-xs text-muted-foreground">
                      {tx("群内尚无消息。使用 @Bot 提及成员开始协作。", "No messages yet. Mention a member with @Bot to start.")}
                    </div>
                  ) : (
                    roomDetail.messages.map((msg) => {
                      const woken = messageWokenBots(msg);
                      const suppressed = messageSuppressedBots(msg);
                      const suppressReason = roomSuppressedLabel(msg.wake_suppressed_reason, tx);
                      const isSystem = msg.sender_kind === "system";
                      return (
                        <article
                          key={msg.message_id}
                          data-bot-room-message={msg.message_id}
                          className={cn(
                            "rounded-lg border px-3.5 py-2.5 text-xs",
                            isSystem
                              ? "border-warning/40 bg-warning/10"
                              : msg.sender_kind === "operator"
                                ? "border-primary/30 bg-primary/5"
                                : "border-border bg-card",
                          )}
                        >
                          <div className="flex items-center justify-between gap-2 text-[11px]">
                            <div className="flex items-center gap-1.5">
                              {isSystem && <ShieldAlert className="h-3.5 w-3.5 text-warning" aria-hidden="true" />}
                              <span className="font-mono font-semibold text-foreground">{msg.sender_id}</span>
                              <Badge variant="outline" className="text-[10px]">
                                {msg.sender_kind === "operator"
                                  ? tx("操作者", "Operator")
                                  : isSystem
                                    ? tx("系统", "System")
                                    : "Bot"}
                              </Badge>
                              <span className="font-mono text-[10px] text-muted-foreground">R{msg.round_no}</span>
                            </div>
                            <span className="text-[10px] text-muted-foreground tabular-nums">
                              {formatClock(msg.created_at)}
                            </span>
                          </div>
                          <p className="mt-1.5 whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground">
                            {msg.body}
                          </p>

                          {(woken.length > 0 || suppressed.length > 0 || suppressReason) && (
                            <div className="mt-2 flex flex-wrap items-center gap-1.5">
                              {woken.map((botId) => (
                                <Badge
                                  key={`woken-${botId}`}
                                  variant="outline"
                                  data-woken-bot={botId}
                                  className="border-success/40 bg-success/10 text-[10px] text-success"
                                >
                                  <Sparkles className="mr-1 h-2.5 w-2.5" aria-hidden="true" />
                                  {tx(`已唤醒 ${botId}`, `Woken ${botId}`)}
                                </Badge>
                              ))}
                              {suppressed.map((botId) => (
                                <Badge
                                  key={`sup-${botId}`}
                                  variant="outline"
                                  data-suppressed-bot={botId}
                                  className="border-warning/40 bg-warning/10 text-[10px] text-warning"
                                >
                                  {tx(`未唤醒 ${botId}`, `Suppressed ${botId}`)}
                                </Badge>
                              ))}
                              {suppressReason && (
                                <Badge
                                  variant="outline"
                                  data-room-wake-suppressed={msg.wake_suppressed_reason ?? ""}
                                  className="border-warning/40 bg-warning/10 text-[10px] text-warning"
                                >
                                  {suppressReason}
                                </Badge>
                              )}
                            </div>
                          )}
                        </article>
                      );
                    })
                  )}
                </div>

                {/* Composer with @Bot autocomplete */}
                {roomDetail.room.status === "active" && (
                  <form
                    onSubmit={(e) => void handleSendMessage(e)}
                    data-bot-room-composer=""
                    className="shrink-0 border-t border-border bg-background p-3"
                  >
                    {autocomplete && (
                      <ComposerAutocomplete
                        items={autocomplete.items}
                        activeIndex={activeMentionIdx}
                        onHover={setActiveMentionIdx}
                        onSelect={applyMentionSuggestion}
                      />
                    )}
                    <div className="flex items-end gap-2">
                      <textarea
                        ref={textareaRef}
                        rows={2}
                        value={draft}
                        onChange={(e) => {
                          setActiveDraft(activeRoomId, e.target.value);
                          setCaret(e.target.selectionStart ?? e.target.value.length);
                        }}
                        onSelect={(e) => {
                          setCaret(e.currentTarget.selectionStart ?? draft.length);
                        }}
                        onKeyDown={(e) => {
                          if (autocomplete) {
                            if (e.key === "ArrowDown") {
                              e.preventDefault();
                              setActiveMentionIdx((idx) => (idx + 1) % autocomplete.items.length);
                              return;
                            }
                            if (e.key === "ArrowUp") {
                              e.preventDefault();
                              setActiveMentionIdx((idx) => (idx - 1 + autocomplete.items.length) % autocomplete.items.length);
                              return;
                            }
                            if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
                              e.preventDefault();
                              const chosen = autocomplete.items[activeMentionIdx] ?? autocomplete.items[0];
                              if (chosen) applyMentionSuggestion(chosen);
                              return;
                            }
                            if (e.key === "Escape") {
                              e.preventDefault();
                              setCaret(0);
                              return;
                            }
                          }
                          if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                            e.preventDefault();
                            void handleSendMessage();
                          }
                        }}
                        placeholder={tx(
                          "输入消息，使用 @ 提及群内 Bot（Ctrl/Cmd+Enter 发送）…",
                          "Message the room; type @ to mention a Bot (Ctrl/Cmd+Enter to send)…",
                        )}
                        aria-label={tx("群消息输入框", "Group room message input")}
                        className="min-h-[2.75rem] flex-1 resize-none rounded-md border border-border bg-card px-2.5 py-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      />
                      <Button
                        type="submit"
                        size="sm"
                        disabled={sending || !draft.trim()}
                        aria-label={tx("发送群消息", "Send room message")}
                        className="h-9 shrink-0 gap-1.5"
                      >
                        {sending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
                        {tx("发送", "Send")}
                      </Button>
                    </div>
                  </form>
                )}
              </div>
            ) : null
          ) : (
            <div className="min-h-0 flex-1 overflow-y-auto p-4">
              {loading && rooms.length === 0 ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  {tx("正在加载多 Bot 协作群…", "Loading Bot Group Rooms…")}
                </div>
              ) : rooms.length === 0 ? (
                <div className="rounded-lg border border-border bg-muted/25 p-6 text-center text-xs text-muted-foreground">
                  {tx("当前没有多 Bot 协作群。点击右上角「建群」创建一个协作群。", "No Bot Group Rooms yet. Click New Room to create one.")}
                </div>
              ) : (
                <ul className="space-y-2" aria-label={tx("协作群列表", "Bot group rooms")}>
                  {rooms.map((room) => (
                    <li key={room.room_id} data-bot-room-row={room.room_id}>
                      <div className="rounded-lg border border-border bg-card p-3 transition-colors hover:border-primary/40">
                        <button
                          type="button"
                          onClick={() => setSelectedRoomId(room.room_id)}
                          className="w-full text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="truncate text-xs font-semibold text-foreground">{room.name}</span>
                            <Badge
                              variant="outline"
                              className={cn(
                                "shrink-0 text-[10px]",
                                room.status === "archived"
                                  ? "border-border bg-muted/40 text-muted-foreground"
                                  : "border-success/40 bg-success/10 text-success",
                              )}
                            >
                              {room.status === "archived" ? tx("已归档", "Archived") : tx("活跃", "Active")}
                            </Badge>
                          </div>
                          {room.topic && (
                            <p className="mt-1 line-clamp-2 text-[11px] text-muted-foreground">{room.topic}</p>
                          )}
                          <div className="mt-2 flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground tabular-nums">
                            <span>{tx(`扇出上限 ${room.max_wakes_per_message}`, `Max wakes ${room.max_wakes_per_message}`)}</span>
                            <span>
                              {tx(
                                `自动轮次 ${room.auto_round_count}/${room.max_auto_rounds}`,
                                `Rounds ${room.auto_round_count}/${room.max_auto_rounds}`,
                              )}
                            </span>
                          </div>
                        </button>
                        {room.work_item_id && (
                          <div className="mt-2 border-t border-border/50 pt-1.5">
                            <button
                              type="button"
                              onClick={() => onOpenWorkItem?.(room.work_item_id!)}
                              className="inline-flex items-center gap-1 rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-primary/20"
                            >
                              <Link2 className="h-2.5 w-2.5" aria-hidden="true" />
                              {room.work_item_id}
                            </button>
                          </div>
                        )}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
