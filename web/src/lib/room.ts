/** A task's agent room as the dashboard shows it: words for its kinds, presences and reasons, the timeline kept up to
 * date from `fetchTaskRoom`, its filters, a step's numbers, and the project's room limits. */
import type {
  ProjectExecution,
  RoomMessage,
  RoomMessageKind,
  RoomPresence,
  RoomSeat,
  RoomStepCounts,
  RoomView,
} from "@/lib/api";

export const ROOM_KIND_LABELS: Record<RoomMessageKind, string> = {
  info: "Info",
  question: "Question",
  answer: "Answer",
  interface: "Interface",
  announce: "Announcement",
  notice: "Notice",
  escalation: "Escalation",
};

export const PRESENCE_LABELS: Record<RoomPresence, string> = {
  online: "Online",
  waiting: "Waiting for room",
  offline: "Offline",
  planned: "Not started",
  dropped: "Dropped",
  consulting: "Being consulted",
};

const REASONS: Record<string, string> = {
  ping_pong: "Two seats went back and forth too long without an answer.",
  ping_pong_circuit_break: "3-round circuit-break triggered: peer exchanges paused until coordinator or operator resolves the thread.",
  consult_fallback: "The seat asked has no run to answer, and its last session could not answer it, so the question went to the Planner.",
  interface_changed: "An interface changed after a step that read the earlier one had ended.",
  room_full: "The task's room reached its message limit.",
  watch: "Something a run watched for happened.",
};

/** Why Looper wrote a notice or an escalation, in words; an unknown reason as it came. */
export const reasonText = (reason: string) => REASONS[reason] ?? reason;

/** Looper's own message: a notice or an escalation, not something an agent said. */
export const fromLooper = (message: RoomMessage) => message.from === "looper" || message.via === "looper";

export const isUnanswered = (message: RoomMessage) => message.kind === "question" && !message.answered;

/** A seat's role ("backend_rd@s1" → "backend_rd"); "planner", "looper" and a bare role stay as they are. */
export const roleOf = (seat: string) => seat.split("@", 1)[0];

/** Whom a message is for: "all", or its seats and roles. */
export const audienceText = (to: RoomMessage["to"]) => (to === "all" ? "all" : to.join(", "));

export const roomAnchor = (id: number) => `room-message-${id}`;

/** The room after a fetch: `next` itself when it is the whole room; with `after`, the earlier messages and the newer
 * ones once each, the questions those answer marked answered, and the roster and numbers from `next`. */
export function mergeRoom(prev: RoomView | null, next: RoomView, appended: boolean): RoomView {
  if (!appended || !prev) return next;
  const known = new Set(prev.messages.map((m) => m.id));
  const added = next.messages.filter((m) => !known.has(m.id));
  const answers = new Set(added.filter((m) => m.kind === "answer" && m.reply_to != null).map((m) => m.reply_to));
  const earlier = answers.size
    ? prev.messages.map((m) => (m.kind === "question" && answers.has(m.id) ? { ...m, answered: true } : m))
    : prev.messages;
  return { ...next, messages: [...earlier, ...added], more: prev.more };
}

/** Extract a complete RoomMessage from a `room.message` SSE payload if present. */
export function extractPushedRoomMessage(data: Record<string, unknown>): RoomMessage | null {
  const candidate = data.message;
  if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) return null;
  const raw = candidate as Record<string, unknown>;
  const id = typeof raw.id === "number" ? raw.id : Number(raw.id);
  if (!Number.isFinite(id) || id <= 0) return null;
  if (typeof raw.from !== "string" || typeof raw.body !== "string" || typeof raw.kind !== "string") return null;
  const to = raw.to === "all"
    ? "all"
    : Array.isArray(raw.to) && raw.to.every((item) => typeof item === "string")
      ? (raw.to as string[])
      : null;
  if (!to) return null;
  return {
    id,
    from: raw.from,
    to,
    kind: raw.kind as RoomMessageKind,
    body: raw.body,
    at: typeof raw.at === "string" ? raw.at : typeof data.ts === "string" ? data.ts : new Date().toISOString(),
    cc_planner: raw.cc_planner === true,
    answered: raw.answered === true,
    ...(typeof raw.reply_to === "number" ? { reply_to: raw.reply_to } : {}),
    ...(typeof raw.via === "string" ? { via: raw.via as RoomMessage["via"] } : {}),
    ...(typeof raw.reason === "string" ? { reason: raw.reason as RoomMessage["reason"] } : {}),
    ...(typeof raw.thread_id === "number" ? { thread_id: raw.thread_id } : {}),
    ...(typeof raw.round_no === "number" ? { round_no: raw.round_no } : {}),
    ...(typeof raw.delivery_state === "string" ? { delivery_state: raw.delivery_state as RoomMessage["delivery_state"] } : {}),
    ...(raw.resolved_by === null || typeof raw.resolved_by === "string" ? { resolved_by: raw.resolved_by as RoomMessage["resolved_by"] } : {}),
    ...(Array.isArray(raw.files) ? { files: raw.files.filter((f): f is string => typeof f === "string") } : {}),
    ...(Array.isArray(raw.commits) ? { commits: raw.commits.filter((c): c is string => typeof c === "string") } : {}),
  };
}

/** Directly append a pushed RoomMessage into the current RoomView without an extra HTTP fetch. */
export function appendPushedRoomMessage(prev: RoomView | null, msg: RoomMessage): RoomView | null {
  if (!prev) return prev;
  if (prev.messages.some((m) => m.id === msg.id)) return prev;
  let resolvedUnanswered = 0;
  const resolvedBy = msg.resolved_by ?? null;
  const targetThreadId = resolvedBy != null ? (msg.thread_id ?? msg.reply_to ?? null) : null;
  const needsUpdate = (msg.kind === "answer" && msg.reply_to != null) || targetThreadId != null;
  const earlier = needsUpdate
    ? prev.messages.map((m) => {
        let next = m;
        const inResolvedThread = targetThreadId != null && (m.thread_id ?? m.id) === targetThreadId;
        if (inResolvedThread && resolvedBy != null && m.resolved_by == null) {
          next = { ...next, resolved_by: resolvedBy };
        }
        const answeredByReply = msg.kind === "answer" && msg.reply_to != null && m.id === msg.reply_to;
        if (m.kind === "question" && !m.answered && (answeredByReply || inResolvedThread)) {
          resolvedUnanswered += 1;
          next = { ...next, answered: true };
        }
        return next;
      })
    : prev.messages;
  const nextByKind = { ...prev.counts.by_kind, [msg.kind]: (prev.counts.by_kind[msg.kind] ?? 0) + 1 };
  const addedQuestion = msg.kind === "question" ? 1 : 0;
  const addedUnanswered = msg.kind === "question" && !msg.answered && resolvedBy == null ? 1 : 0;
  return {
    ...prev,
    messages: [...earlier, msg],
    counts: {
      ...prev.counts,
      messages: prev.counts.messages + 1,
      by_kind: nextByKind,
      questions: prev.counts.questions + addedQuestion,
      unanswered: Math.max(0, prev.counts.unanswered + addedUnanswered - resolvedUnanswered),
    },
  };
}

export type RoomFilter = "all" | "interface" | "unanswered";

/** The filter an address names; anything else is all. */
export function parseRoomFilter(value: string | null | undefined): RoomFilter {
  return value === "interface" || value === "unanswered" ? value : "all";
}

/** The messages a filter keeps; with a role, those from it or addressed to it (or to one of its seats). */
export function filterMessages(messages: RoomMessage[], filter: RoomFilter, role: string): RoomMessage[] {
  return messages.filter(
    (m) =>
      (filter === "all" || (filter === "interface" ? m.kind === "interface" : isUnanswered(m))) &&
      (!role || roleOf(m.from) === role || (m.to !== "all" && m.to.some((to) => roleOf(to) === role))),
  );
}

/** The roles to filter by: the Planner, then each role of the roster once, in its order. */
export const roomRoles = (seats: RoomSeat[]) => [...new Set(["planner", ...seats.map((s) => s.role)])];

/** A step's room numbers on its Pipeline node: "✉ 3", and "1 unanswered" when it has such questions. */
export function roomNote(counts: RoomStepCounts | undefined): string {
  if (!counts) return "";
  const note = `✉ ${counts.sent + counts.received}`;
  return counts.unanswered > 0 ? `${note} · ${counts.unanswered} unanswered` : note;
}

export type RoomLimitField = Extract<
  keyof ProjectExecution,
  | "room_post_per_minute"
  | "room_broadcasts_per_run"
  | "room_message_max_chars"
  | "room_messages_per_task"
  | "room_ping_pong_rounds"
  | "room_wait_max_seconds"
  | "room_consult_budget_usd"
  | "room_consult_timeout_seconds"
  | "room_consults_per_task"
>;

/** The project's room limits, with their ranges and defaults as the server checks them. */
export const ROOM_LIMITS: { field: RoomLimitField; label: string; help: string; min: number; max: number; fallback: number }[] = [
  { field: "room_post_per_minute", label: "Posts per minute", help: "Messages one run may post in a minute.",
    min: 1, max: 60, fallback: 6 },
  { field: "room_broadcasts_per_run", label: "Broadcasts per run", help: "Messages to everyone one run may post.",
    min: 0, max: 50, fallback: 5 },
  { field: "room_message_max_chars", label: "Message length (characters)", help: "The most characters one message may have.",
    min: 500, max: 20000, fallback: 4000 },
  { field: "room_messages_per_task", label: "Messages per task", help: "The most messages a task's room may hold.",
    min: 20, max: 5000, fallback: 300 },
  { field: "room_ping_pong_rounds", label: "Back-and-forth rounds",
    help: "Messages two seats may trade before the Planner is told.", min: 2, max: 50, fallback: 6 },
  { field: "room_wait_max_seconds", label: "Inbox wait (s)", help: "How long one inbox call may wait for a message.",
    min: 0, max: 120, fallback: 60 },
  { field: "room_consult_budget_usd", label: "Consult budget (USD)",
    help: "What one consult of a seat whose run ended may spend.", min: 0.01, max: 5, fallback: 0.2 },
  { field: "room_consult_timeout_seconds", label: "Consult time (s)", help: "How long one consult may take.",
    min: 30, max: 1800, fallback: 300 },
  { field: "room_consults_per_task", label: "Consults per task",
    help: "How many consults a task may have; 0 sends every such question to the Planner.", min: 0, max: 100,
    fallback: 10 },
];

export type AdvisorLimitField = Extract<
  keyof ProjectExecution,
  "advisor_consult_budget_usd" | "advisor_budget_usd" | "advisor_consults_per_task" | "advisor_consults_per_step"
>;

/** The project's limits on consults of the advisor, with their ranges and defaults as the server checks them; a
 * null default is no limit (only the per-consult budget has one). */
export const ADVISOR_LIMITS: { field: AdvisorLimitField; label: string; help: string; min: number; max: number; fallback: number | null }[] = [
  { field: "advisor_consult_budget_usd", label: "Budget per consult (USD)",
    help: "What one consult may spend, its judge and its rounds included.", min: 0.01, max: 5, fallback: 1 },
  { field: "advisor_budget_usd", label: "Budget per task (USD)", help: "What a task's consults may spend in all.",
    min: 0.01, max: 50, fallback: null },
  { field: "advisor_consults_per_task", label: "Consults per task", help: "How many consults a task may have.",
    min: 0, max: 100, fallback: null },
  { field: "advisor_consults_per_step", label: "Consults per step", help: "How many consults one step may have.",
    min: 0, max: 10, fallback: null },
];
