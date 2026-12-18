import { useEffect, useRef, useState } from "react";
import {
  appendThinkingDelta,
  mergeLiveToolResult,
  settleLiveTools,
  upsertLiveToolStart,
  type LiveToolCall,
  type WorkConversationProps,
  type WorkPaneMessage,
} from "@/components/work-conversation";
import {
  fetchChatHistory, fetchChatMessages, fetchChatSettings, fetchChatTurn, ForeignConversationError,
  stopChatReply, watchChat, type ChatAttachmentInput, type ChatTurn, type DbChatMessage,
} from "@/lib/api";
import { historyFrom, joinStaged, pullBack, turnAnswers } from "@/lib/composer";
import { isExplicitEnglish } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import {
  isMidTurnInputOff,
  isSteerRefused,
  prioritizeFront,
  prioritizeSteerFallback,
  restoreSteerInput,
  startSteer,
  steerFallbackNotice,
  type SteerRollback,
} from "@/lib/steer";
import {
  createStreamRevealScheduler,
  createTextDelta,
  createThinkingDelta,
  mergeChatStreamDeltaBatch,
  type ChatStreamDeltaBatch,
} from "@/lib/stream-reveal-scheduler";
import { useWorkConversationState } from "@/lib/use-work-conversation-state";
import { useReplyStream } from "@/lib/use-reply-stream";
import { V1Error } from "@/lib/v1";

const DEFAULT_POINTER = "looper-chat-session-id";
const POLL_MS = 3000;
const PAGE_LIMIT = 200;
const STOP_DISABLED = "停止回复未开启（设置 → 对话）。";
const OTHER_MESSAGE = "管家正在回答另一条消息，本条尚未开始。";
const CANNOT_INTERRUPT = "此运行时无法中断回复。";
const FOREIGN = "保存的对话属于另一位管家，已新建对话。";
const ARCHIVED_NOTICE = "该会话已归档，请先恢复会话后再发送消息。";

export const newManagerSessionId = () => `session-${randomId().slice(0, 8)}`;

function pointerKey(managerId: string): string {
  return managerId === "manager" ? DEFAULT_POINTER : `${DEFAULT_POINTER}:${managerId}`;
}

function writePointer(managerId: string, sid: string): void {
  try {
    localStorage.setItem(pointerKey(managerId), sid);
  } catch {
    // Tolerate blocked storage.
  }
}

// Same default pointer and creation policy as Chat; Work also tolerates blocked storage.
function currentThread(managerId: string, fallback?: string): string {
  const key = pointerKey(managerId);
  try {
    const id = localStorage.getItem(key) || fallback || newManagerSessionId();
    localStorage.setItem(key, id);
    return id;
  } catch {
    return fallback || newManagerSessionId();
  }
}

function merge(rows: WorkPaneMessage[], saved: DbChatMessage[]): WorkPaneMessage[] {
  const next = new Map(rows.map(row => [row.id, row]));
  for (const row of saved) {
    const prev = next.get(row.message_id);
    next.set(row.message_id, {
      id: row.message_id, role: row.role, content: row.content, created_at: row.created_at, streaming: false,
      outcome: prev?.outcome,
      steerState: prev?.steerState,
    });
  }
  return [...next.values()];
}

function prepend(older: DbChatMessage[], rows: WorkPaneMessage[]): WorkPaneMessage[] {
  const seen = new Set(older.map(row => row.message_id));
  const prefix: WorkPaneMessage[] = older.map(row => ({
    id: row.message_id, role: row.role, content: row.content, created_at: row.created_at, streaming: false,
  }));
  return [...prefix, ...rows.filter(row => !seen.has(row.id))];
}

function isArchivedError(error: unknown): boolean {
  return error instanceof V1Error && error.details?.reason === "session_archived";
}

interface Thread {
  managerId: string;
  sid: string;
  owned: boolean;
  hasCached: boolean;
  history: WorkConversationProps["history"];
  error: string;
  messages: WorkPaneMessage[];
  saved: Set<string>;
  draft: string;
  staged: string[];
  sending: boolean;
  ownId: string | null;
  serverTurn: string[] | null;
  turnCap: { ids: string[]; canInterrupt: boolean; canSteer: boolean } | null;
  phase: string;
  thinking: string;
  liveTools: LiveToolCall[];
  notice: string;
  earlier: WorkConversationProps["earlier"];
  earlierError: string;
  earlierCursor: string | null;
}

function empty(managerId: string, sid: string): Thread {
  return {
    managerId, sid, owned: false, hasCached: false, history: "loading", error: "", messages: [], saved: new Set(),
    draft: "", staged: [], sending: false, ownId: null,
    serverTurn: null, turnCap: null, phase: "", thinking: "", liveTools: [], notice: "",
    earlier: undefined, earlierError: "", earlierCursor: null,
  };
}

function hydrateThread(
  managerId: string,
  sid: string,
  cachedEntry: { messages: WorkPaneMessage[]; messagesLoaded: boolean } | undefined,
  composer: { draft: string; staged: string[] },
  isConfirmed: boolean,
): Thread {
  const thread = empty(managerId, sid);
  thread.draft = composer.draft;
  thread.staged = [...composer.staged];
  if (cachedEntry?.messagesLoaded) {
    thread.hasCached = true;
    thread.messages = cachedEntry.messages;
    thread.history = cachedEntry.messages.length ? "ready" : "empty";
    if (isConfirmed) {
      thread.owned = true;
    }
  } else if (isConfirmed) {
    thread.owned = true;
    thread.history = "empty";
  }
  return thread;
}

export interface UseWorkManagerConversationOptions {
  managerId?: string;
  sessionId?: string;
  onSessionChange?: (sessionId: string) => void;
  onMessageActivity?: () => void;
}

/** Manager conversation hook supporting any fleet Manager and switching between its sessions. */
export function useWorkManagerConversation(options?: UseWorkManagerConversationOptions): WorkConversationProps {
  const managerId = options?.managerId || "manager";
  const requestedSid = options?.sessionId;
  const onSessionChangeRef = useRef(options?.onSessionChange);
  onSessionChangeRef.current = options?.onSessionChange;
  const onMessageActivityRef = useRef(options?.onMessageActivity);
  onMessageActivityRef.current = options?.onMessageActivity;

  const [state, setState] = useState<{ managerId: string; sid: string }>(() => {
    const sid = requestedSid || currentThread(managerId);
    if (requestedSid) writePointer(managerId, requestedSid);
    return { managerId, sid };
  });

  let sid = state.sid;
  if (state.managerId !== managerId || (requestedSid && state.sid !== requestedSid)) {
    const nextSid = requestedSid || currentThread(managerId);
    writePointer(managerId, nextSid);
    sid = nextSid;
    setState({ managerId, sid: nextSid });
  }

  const threadKey = `${managerId}\0${sid}`;
  const conversation = useWorkConversationState({ kind: "manager", managerId, sessionId: sid });
  const { store, key: cacheKey } = conversation;
  const confirmed = useRef("");
  const keyRef = useRef(threadKey);
  if (keyRef.current !== threadKey) confirmed.current = "";
  keyRef.current = threadKey;
  const sidRef = useRef(sid);
  sidRef.current = sid;
  const managerRef = useRef(managerId);
  managerRef.current = managerId;

  const [retry, setRetry] = useState(0);
  const [replaced, setReplaced] = useState("");
  const [stopEnabled, setStopEnabled] = useState(false);
  const [view, setView] = useState(() =>
    hydrateThread(managerId, sid, store.cached(cacheKey), store.read(cacheKey), false),
  );
  const active = useRef<{
    thread: Thread; publish: (options?: { persistCache?: boolean }) => void; send: (text: string, attachments?: ChatAttachmentInput[]) => void;
    steer: (text: string, rollback: SteerRollback) => void; steerUnavailable: () => void;
    stop: () => Promise<void>; loadEarlier: () => void;
  } | null>(null);
  const stopEnabledRef = useRef(stopEnabled);
  stopEnabledRef.current = stopEnabled;
  const reply = useReplyStream(() => ({ id: managerRef.current, threadId: sidRef.current }));
  const replyRef = useRef(reply);
  replyRef.current = reply;

  useEffect(() => {
    let alive = true;
    fetchChatSettings().then(settings => { if (alive) setStopEnabled(settings.stop_enabled); }).catch(() => {});
    const sync = () => {
      if (requestedSid) return;
      const mgr = managerRef.current;
      setState(previous => {
        if (previous.managerId !== mgr) return previous;
        const next = currentThread(mgr, previous.sid);
        return next === previous.sid ? previous : { managerId: mgr, sid: next };
      });
    };
    const storage = (event: StorageEvent) => {
      if (event.key === pointerKey(managerRef.current) || event.key === null) sync();
    };
    const visible = () => { if (document.visibilityState === "visible") sync(); };
    window.addEventListener("storage", storage);
    document.addEventListener("visibilitychange", visible);
    return () => {
      alive = false;
      window.removeEventListener("storage", storage);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [managerId, requestedSid]);

  useEffect(() => {
    const thread = hydrateThread(
      managerId,
      sid,
      store.cached(cacheKey),
      store.read(cacheKey),
      confirmed.current === threadKey,
    );
    const controller = new AbortController();
    let alive = true;
    let closeWatch: (() => void) | undefined;
    let poll: { ids: string[]; stopped: boolean; timer?: ReturnType<typeof setTimeout> } | null = null;
    let capabilityTimer: ReturnType<typeof setTimeout> | undefined;
    const steers = new Set<() => void>();
    const cancelSteers = () => {
      for (const cancel of [...steers]) cancel();
      steers.clear();
    };
    const fresh = () => alive && keyRef.current === threadKey;
    const persistCache = () => {
      if (!thread.owned) return;
      store.cache(cacheKey, { messages: thread.messages });
      const history = historyFrom(thread.messages);
      if (history.length) conversation.rememberHistory(history);
    };
    const publish = (options?: { persistCache?: boolean }) => {
      if (!fresh()) return;
      if (options?.persistCache !== false) persistCache();
      setView({ ...thread });
    };
    const steerUserByReplyId = new Map<string, string>();
    const reveal = createStreamRevealScheduler<ChatStreamDeltaBatch>(
      mergeChatStreamDeltaBatch,
      (batch) => {
        if (!fresh()) return;
        let changed = false;
        if (batch.thinking) {
          const nextThinking = appendThinkingDelta(thread.thinking, batch.thinking);
          if (nextThinking !== thread.thinking) {
            thread.thinking = nextThinking;
            changed = true;
          }
        }
        if (batch.textByMessageId.size > 0) {
          let nextMessages = thread.messages;
          let cloned = false;
          for (const [replyId, chunk] of batch.textByMessageId) {
            if (!chunk || thread.saved.has(replyId)) continue;
            const steerUserId = steerUserByReplyId.get(replyId);
            if (steerUserId) {
              const userIdx = nextMessages.findIndex(
                m => m.id === steerUserId && (m.steerState === "queued" || m.steerState === "merging"),
              );
              if (userIdx >= 0) {
                if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
                nextMessages[userIdx] = { ...nextMessages[userIdx], steerState: undefined };
                changed = true;
              }
            }
            const idx = nextMessages.findIndex(m => m.id === replyId);
            if (idx >= 0) {
              if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
              nextMessages[idx] = {
                ...nextMessages[idx],
                content: nextMessages[idx].content + chunk,
                ...(steerUserId ? { streaming: true } : {}),
              };
              changed = true;
            } else if (steerUserId) {
              if (!cloned) { nextMessages = nextMessages.slice(); cloned = true; }
              nextMessages.push({
                id: replyId,
                role: "assistant",
                content: chunk,
                created_at: new Date().toISOString(),
                streaming: true,
              });
              changed = true;
            }
          }
          if (cloned) thread.messages = nextMessages;
        }
        if (changed) publish({ persistCache: false });
      },
    );
    const setDraft = (draft: string) => { thread.draft = draft; store.patch(cacheKey, { draft }); };
    const setStaged = (staged: string[]) => {
      thread.staged = staged;
      store.patch(cacheKey, { staged: [...staged] });
    };
    const pullStaged = (extra: string[] = []) => {
      const items = [...extra, ...thread.staged];
      if (items.length) { setDraft(pullBack(items, thread.draft)); setStaged([]); }
    };
    const readTurnCap = (turn: ChatTurn) => {
      thread.turnCap = {
        ids: [turn.message_id, turn.client_message_id].filter((id): id is string => !!id),
        canInterrupt: turn.can_interrupt,
        canSteer: turn.can_steer === true,
      };
    };
    const stopPoll = () => {
      if (poll) { poll.stopped = true; clearTimeout(poll.timer); poll = null; }
    };
    const saved = (rows: DbChatMessage[]) => {
      thread.messages = merge(thread.messages, rows);
      for (const row of rows) thread.saved.add(row.message_id);
    };
    const loadEarlier = () => {
      if (!fresh() || !thread.owned || thread.earlier === "loading") return;
      thread.earlier = "loading";
      thread.earlierError = "";
      publish();
      const firstPage = thread.earlierCursor === null;
      fetchChatHistory(sid, {
        before: thread.earlierCursor,
        limit: PAGE_LIMIT,
        signal: controller.signal,
        managerId,
      }).then(page => {
        if (!fresh()) return;
        if (firstPage && page.next_before) {
          // The initial page overlaps the 200 newest messages; immediately fetch the page strictly older than it.
          return fetchChatHistory(sid, {
            before: page.next_before,
            limit: PAGE_LIMIT,
            signal: controller.signal,
            managerId,
          }).then(older => {
            if (!fresh()) return;
            thread.messages = prepend(older.messages, thread.messages);
            for (const row of older.messages) thread.saved.add(row.message_id);
            thread.earlierCursor = older.next_before;
            thread.earlier = older.has_more && older.next_before ? "ready" : "hidden";
            publish();
          });
        }
        thread.messages = prepend(page.messages, thread.messages);
        for (const row of page.messages) thread.saved.add(row.message_id);
        thread.earlierCursor = page.next_before;
        thread.earlier = page.has_more && page.next_before ? "ready" : "hidden";
        publish();
      }).catch(error => {
        if (!fresh()) return;
        thread.earlier = "error";
        thread.earlierError = error instanceof Error ? error.message : String(error);
        publish();
      });
    };
    // Chat's followTurn policy: keep the queue while the same turn runs. On
    // completion re-read history and return it to the draft, never auto-send it.
    const followTurn = (ids: string[]) => {
      if (poll && ids.some(id => poll!.ids.includes(id))) return;
      stopPoll();
      const running: NonNullable<typeof poll> = { ids, stopped: false };
      poll = running;
      thread.serverTurn = ids;
      const tick = async () => {
        const turn = await fetchChatTurn(sid).catch(() => undefined);
        if (!fresh() || running.stopped) return;
        if (turn && turnAnswers(turn, ids)) readTurnCap(turn);
        if (turn === undefined || turnAnswers(turn, ids)) {
          publish({ persistCache: false }); running.timer = setTimeout(tick, POLL_MS); return;
        }
        const rows = await fetchChatMessages(sid, controller.signal, managerId).catch(() => []);
        if (!fresh() || running.stopped) return;
        poll = null; thread.serverTurn = null; saved(rows); pullStaged(); publish();
        onMessageActivityRef.current?.();
      };
      running.timer = setTimeout(tick, POLL_MS);
    };
    const syncTurn = async () => {
      if (!thread.owned || thread.sending) return;
      const turn = await fetchChatTurn(sid).catch(() => undefined);
      if (!fresh() || thread.sending || turn === undefined) return;
      if (turn) {
        readTurnCap(turn);
        followTurn(turn.client_message_id ? [turn.message_id, turn.client_message_id] : [turn.message_id]);
      } else { stopPoll(); thread.serverTurn = null; pullStaged(); }
      publish();
    };
    const runningId = () => thread.sending ? thread.ownId : thread.serverTurn?.at(-1) ?? null;
    const interruptible = (id: string) => !thread.turnCap?.ids.includes(id) || thread.turnCap.canInterrupt;
    const stop = async () => {
      const id = runningId();
      if (!fresh() || !thread.owned || !id) return;
      if (!stopEnabledRef.current) { thread.notice = STOP_DISABLED; publish(); return; }
      if (!interruptible(id)) { thread.notice = CANNOT_INTERRUPT; publish(); return; }
      try {
        const result = await stopChatReply(id);
        if (!fresh()) return;
        if (result.state === "disabled") thread.notice = STOP_DISABLED;
        else if (result.state === "other_message") thread.notice = OTHER_MESSAGE;
        else if (result.state === "cannot_interrupt") {
          thread.turnCap = { ids: [id], canInterrupt: false, canSteer: thread.turnCap?.canSteer ?? false };
          thread.notice = CANNOT_INTERRUPT;
        }
      } catch (error) { if (fresh()) thread.notice = error instanceof Error ? error.message : String(error); }
      publish();
    };
    const steerUnavailable = () => {
      if (!fresh() || !thread.owned) return;
      if (thread.draft.trim()) {
        setStaged(prioritizeFront(thread.staged, thread.draft));
        setDraft("");
      }
      thread.notice = steerFallbackNotice(isExplicitEnglish() ? "en" : "zh");
      publish();
    };
    const steer = (text: string, rollback: SteerRollback) => {
      if (!fresh() || !thread.owned || !text.trim()) return;
      thread.notice = "";
      const steerId = randomId();
      const replyId = `${steerId}:reply`;
      steerUserByReplyId.set(replyId, steerId);
      const createdAt = new Date().toISOString();
      thread.messages = [...thread.messages, { id: steerId, role: "user", content: text, created_at: createdAt, steerState: "merging" }];
      const updateUser = (update: (message: WorkPaneMessage) => WorkPaneMessage) => {
        thread.messages = thread.messages.map(message => message.id === steerId ? update(message) : message);
      };
      const upsertReply = (update: (existing: WorkPaneMessage | undefined) => WorkPaneMessage) => {
        if (thread.saved.has(replyId)) return;
        const found = thread.messages.some(message => message.id === replyId);
        thread.messages = found
          ? thread.messages.map(message => message.id === replyId ? update(message) : message)
          : [...thread.messages, update(undefined)];
      };
      const target = managerId === "manager" ? { kind: "manager" as const } : { kind: "manager" as const, id: managerId };
      let cancel!: () => void;
      cancel = startSteer({
        target,
        threadId: sid,
        messageId: steerId,
        text,
        isCurrent: fresh,
        onState: state => {
          reveal.flush();
          updateUser(message => ({ ...message, steerState: state }));
          publish({ persistCache: false });
        },
        onDelta: chunk => {
          if (chunk) reveal.push(createTextDelta(replyId, chunk));
        },
        onFinal: (finalText, outcome, state) => {
          reveal.flush();
          if (state !== "merged") updateUser(message => ({ ...message, steerState: undefined }));
          upsertReply(existing => ({
            id: replyId,
            role: "assistant",
            content: finalText || existing?.content || (outcome === "stopped" ? "" : "已完成。"),
            created_at: existing?.created_at ?? new Date().toISOString(),
            streaming: false,
            outcome: outcome === "stopped" ? "stopped" : undefined,
          }));
          publish({ persistCache: true });
          onMessageActivityRef.current?.();
        },
        onStreamEnd: finalSeen => {
          reveal.flush();
          steerUserByReplyId.delete(replyId);
          steers.delete(cancel);
          if (thread.messages.some(message => message.id === replyId && message.streaming)) {
            thread.messages = thread.messages.map(message => message.id === replyId ? { ...message, streaming: false } : message);
          }
          if (!finalSeen && !thread.saved.has(replyId)) {
            updateUser(message => ({ ...message, steerState: "disconnected" }));
          }
          publish({ persistCache: true });
        },
        onError: error => {
          reveal.flush();
          steerUserByReplyId.delete(replyId);
          steers.delete(cancel);
          thread.messages = thread.messages.filter(message => message.id !== steerId && message.id !== replyId);
          const stillReplying = thread.sending || thread.serverTurn !== null;
          if (isSteerRefused(error)) {
            const prioritized = prioritizeSteerFallback(rollback, thread.staged, thread.draft, stillReplying);
            setStaged(prioritized.staged);
            setDraft(prioritized.draft);
            thread.notice = steerFallbackNotice(isExplicitEnglish() ? "en" : "zh");
            if (isMidTurnInputOff(error) && thread.turnCap) {
              thread.turnCap = { ...thread.turnCap, canSteer: false };
            }
          } else {
            const restored = restoreSteerInput(rollback, thread.staged, thread.draft, stillReplying);
            setStaged(restored.staged);
            setDraft(restored.draft);
            thread.notice = isArchivedError(error) ? ARCHIVED_NOTICE
              : error instanceof TypeError || !(error instanceof Error) ? "连接失败，请检查服务器是否运行。" : error.message;
          }
          publish({ persistCache: true });
        },
      });
      steers.add(cancel);
      publish({ persistCache: true });
    };
    const send = (text: string, attachments?: ChatAttachmentInput[]) => {
      if (!fresh() || !thread.owned || (!text.trim() && !attachments?.length)) return;
      replyRef.current.cancel(); stopPoll(); clearTimeout(capabilityTimer);
      thread.serverTurn = null; thread.notice = ""; thread.sending = true; thread.phase = "";
      thread.thinking = ""; thread.liveTools = [];
      const id = randomId(); thread.ownId = id;
      const assistantId = `${id}:reply`;
      const displayText = attachments?.length
        ? `${text}${text ? "\n" : ""}${attachments.map((a) => `[附件: ${a.filename}]`).join(" ")}`
        : text;
      thread.messages = [...thread.messages,
        { id, role: "user", content: displayText }, { id: assistantId, role: "assistant", content: "", streaming: true }];
      let finalSeen = false;
      const isCurrent = { current: () => false };
      const current = () => fresh() && isCurrent.current();
      const updateReply = (update: (message: WorkPaneMessage) => WorkPaneMessage) => {
        thread.messages = thread.messages.map(message => message.id === assistantId && !thread.saved.has(assistantId) ? update(message) : message);
      };
      const readCapability = async () => {
        if (!current() || !thread.sending) return;
        const turn = await fetchChatTurn(sid).catch(() => null);
        if (!current() || !thread.sending) return;
        if (turn && turnAnswers(turn, [id])) { readTurnCap(turn); publish({ persistCache: false }); }
        capabilityTimer = setTimeout(readCapability, POLL_MS);
      };
      const target = managerId === "manager" ? { kind: "manager" as const } : { kind: "manager" as const, id: managerId };
      replyRef.current.start({
        target, ownerId: managerId, threadId: sid, messageId: id, text,
        ...(attachments?.length ? { options: { attachments } } : {}),
        isCurrent,
        onEvent: event => {
          if (!current()) return;
          if (event.kind === "answer.delta") {
            const chunk = String(event.payload.text || "");
            if (chunk) reveal.push(createTextDelta(assistantId, chunk));
            return;
          }
          if (event.kind === "answer.thinking") {
            const delta = event.payload.delta ?? event.payload.text;
            if (typeof delta === "string" && delta.length > 0) {
              reveal.push(createThinkingDelta(delta));
            }
            return;
          }
          reveal.flush();
          let settled = false;
          if (event.kind === "agent.tool.start") {
            thread.liveTools = upsertLiveToolStart(thread.liveTools, event.payload);
          } else if (event.kind === "agent.tool") {
            thread.liveTools = mergeLiveToolResult(thread.liveTools, event.payload);
          }
          else if (event.kind === "turn.started") {
            thread.turnCap = {
              ids: [id],
              canInterrupt: event.payload.can_stop === true,
              canSteer: event.payload.can_steer === true,
            };
          }
          else if (event.kind === "agent.phase") thread.phase = String(event.payload.label || "");
          else if (event.kind === "answer.final") {
            finalSeen = true;
            settled = true;
            const outcome = String(event.payload.outcome || "answered");
            updateReply(message => ({ ...message, content: String(event.payload.text || message.content || "已完成。"),
              streaming: false, outcome: outcome === "stopped" ? "stopped" : undefined }));
            thread.sending = false; thread.phase = ""; thread.liveTools = settleLiveTools(thread.liveTools); clearTimeout(capabilityTimer);
            onMessageActivityRef.current?.();
            const staged = thread.staged;
            if (staged.length) {
              if (outcome === "answered") { setStaged([]); send(joinStaged(staged)); }
              else pullStaged();
            }
          } else if (event.kind === "turn.completed" || event.kind === "turn.failed") {
            settled = true;
            updateReply(message => ({ ...message, streaming: false })); thread.sending = false; thread.phase = "";
            thread.liveTools = settleLiveTools(thread.liveTools);
          }
          publish({ persistCache: settled });
        },
        onDone: () => {
          if (!current()) return;
          reveal.flush();
          thread.sending = false; thread.phase = ""; thread.liveTools = settleLiveTools(thread.liveTools); clearTimeout(capabilityTimer);
          updateReply(message => ({ ...message, streaming: false }));
          if (!finalSeen) followTurn([id]);
          publish({ persistCache: true });
        },
        onError: error => {
          if (!current()) return;
          reveal.cancel();
          const reason = isArchivedError(error) ? ARCHIVED_NOTICE
            : error instanceof TypeError || !(error instanceof Error) ? "连接失败，请检查服务器是否运行。" : error.message;
          thread.sending = false; clearTimeout(capabilityTimer);
          if (text.toLowerCase() === "/new") updateReply(message => ({ ...message, content: reason, streaming: false }));
          else {
            thread.messages = thread.messages.filter(message => message.id !== id && message.id !== assistantId);
            pullStaged([text]); thread.notice = reason;
          }
          publish({ persistCache: true });
        },
      });
      void readCapability(); publish();
    };
    active.current = { thread, publish, send, steer, steerUnavailable, stop, loadEarlier };
    publish({ persistCache: false });
    fetchChatMessages(sid, controller.signal, managerId).then(rows => {
      if (!fresh()) return;
      if (!Array.isArray(rows)) throw new Error("服务器返回了无效的对话消息。");
      if (!thread.owned && !thread.hasCached) thread.messages = store.cached(cacheKey)?.messages ?? [];
      saved(rows);
      thread.owned = true;
      thread.hasCached = true;
      confirmed.current = threadKey;
      thread.history = thread.messages.length ? "ready" : "empty";
      thread.earlier = rows.length >= PAGE_LIMIT ? "ready" : undefined;
      publish({ persistCache: true });
      closeWatch = watchChat(sid, message => {
        if (fresh()) {
          reveal.flush();
          saved([message]);
          publish({ persistCache: true });
          onMessageActivityRef.current?.();
        }
      }, managerId);
      void syncTurn();
    }).catch(error => {
      if (!fresh()) return;
      if (error instanceof ForeignConversationError) {
        confirmed.current = "";
        store.evict(cacheKey);
        thread.owned = false; thread.hasCached = false; thread.messages = []; publish({ persistCache: false });
        const next = newManagerSessionId();
        writePointer(managerId, next);
        setReplaced(next);
        setState({ managerId, sid: next });
        onSessionChangeRef.current?.(next);
      } else {
        const keepCached = thread.owned || thread.hasCached;
        if (!keepCached) thread.messages = [];
        thread.history = "error";
        thread.error = `${keepCached ? "刷新失败：" : ""}${error instanceof Error ? error.message : String(error)}`;
        publish({ persistCache: false });
      }
    });
    const visible = () => { if (document.visibilityState === "visible") void syncTurn(); };
    document.addEventListener("visibilitychange", visible);
    return () => {
      reveal.cancel();
      if (thread.owned) persistCache();
      alive = false; controller.abort(); closeWatch?.(); replyRef.current.cancel(); cancelSteers(); stopPoll(); clearTimeout(capabilityTimer);
      document.removeEventListener("visibilitychange", visible);
      if (active.current?.thread === thread) active.current = null;
    };
  }, [managerId, sid, retry]);

  const shown = view.managerId === managerId && view.sid === sid
    ? view
    : hydrateThread(managerId, sid, store.cached(cacheKey), store.read(cacheKey), confirmed.current === threadKey);
  const owner = active.current?.thread.managerId === managerId && active.current?.thread.sid === sid ? active.current : null;
  const visibleState = shown.owned || shown.hasCached;
  const runningId = shown.sending ? shown.ownId : shown.serverTurn?.at(-1) ?? null;
  const interruptible = !runningId || !shown.turnCap?.ids.includes(runningId) || shown.turnCap.canInterrupt;
  const canSteer = runningId !== null && !!shown.turnCap?.ids.includes(runningId) && shown.turnCap.canSteer;
  return {
    identity: managerId === "manager" ? { kind: "manager", sessionId: sid } : { kind: "manager", managerId, sessionId: sid },
    messages: visibleState ? shown.messages : [],
    canSend: shown.owned, history: shown.history, historyError: shown.error,
    loadingText: "正在确认会话归属…", onRetry: () => setRetry(value => value + 1),
    refusal: replaced === sid ? FOREIGN : undefined,
    draft: visibleState ? shown.draft : "", staged: visibleState ? shown.staged : [],
    inputHistory: visibleState ? conversation.value.history : [],
    phase: shown.phase, thinking: shown.thinking, liveTools: shown.liveTools, replying: shown.sending || shown.serverTurn !== null,
    canStop: stopEnabled && runningId !== null && interruptible,
    stopRefusal: stopEnabled && runningId !== null && !interruptible ? CANNOT_INTERRUPT : undefined,
    canSteer,
    notice: shown.notice,
    earlier: shown.earlier,
    earlierError: shown.earlierError || undefined,
    onLoadEarlier: shown.earlier ? () => owner?.loadEarlier() : undefined,
    onDraft: draft => { if (owner && active.current === owner) { owner.thread.draft = draft; store.patch(cacheKey, { draft }); owner.publish({ persistCache: false }); } },
    onStaged: staged => { if (owner && active.current === owner) { owner.thread.staged = staged; store.patch(cacheKey, { staged: [...staged] }); owner.publish({ persistCache: false }); } },
    onSend: (text, attachments) => {
      if (!owner?.thread.owned || active.current !== owner || keyRef.current !== threadKey) return;
      owner.thread.draft = ""; store.patch(cacheKey, { draft: "" }); owner.send(text, attachments);
    },
    onSteer: (text, rollback) => {
      if (!owner?.thread.owned || active.current !== owner || keyRef.current !== threadKey) return;
      owner.steer(text, rollback);
    },
    onSteerUnavailable: () => {
      if (!owner?.thread.owned || active.current !== owner || keyRef.current !== threadKey) return;
      owner.steerUnavailable();
    },
    onStop: () => owner?.stop(),
  };
}
