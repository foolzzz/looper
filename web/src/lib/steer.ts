import { sendChat, streamChatReply, type ChatTarget } from "@/lib/api";
import { pullBack, STAGED_MAX, STAGED_SEPARATOR, type SteerState } from "@/lib/composer";
import type { Locale } from "@/lib/i18n";
import { V1Error } from "@/lib/v1";

export interface SteerRollback {
  staged: string[];
  draft: string;
}

export interface SteerStreamInput {
  target: ChatTarget;
  threadId: string;
  messageId: string;
  text: string;
  isCurrent: () => boolean;
  onAccepted?: () => void;
  onState: (state: SteerState) => void;
  onDelta: (chunk: string) => void;
  onFinal: (text: string, outcome: string, state: SteerState) => void;
  onStreamEnd: (finalSeen: boolean) => void;
  onError: (error: unknown) => void;
}

export function isMidTurnInputOff(error: unknown): boolean {
  return error instanceof V1Error && error.code === "mid_turn_input_off";
}

export function isSteerRefused(error: unknown): boolean {
  if (isMidTurnInputOff(error)) return true;
  if (!(error instanceof V1Error)) return false;
  return error.status === 400 && error.field === "delivery";
}

export function steerFallbackNotice(locale: Locale = "zh"): string {
  return locale === "en"
    ? "Runtime does not support live mid-turn steer; prioritized next in queue"
    : "当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送";
}

/** Inserts a trimmed message at index 0 (priority front) of the staged queue within STAGED_MAX. */
export function prioritizeFront(staged: string[], text: string): string[] {
  const trimmed = text.trim();
  if (!trimmed) return staged;
  return [trimmed, ...staged].slice(0, STAGED_MAX);
}

/**
 * Fallback when live mid-turn steer is refused while a turn is still replying:
 * places the attempted steer message at index 0 (priority front) of the staged queue so it sends next.
 */
export function prioritizeSteerFallback(
  rollback: SteerRollback,
  currentStaged: string[],
  currentDraft: string,
  stillReplying: boolean,
): { staged: string[]; draft: string } {
  if (!stillReplying) {
    return restoreSteerInput(rollback, currentStaged, currentDraft, false);
  }
  const trimmedDraft = rollback.draft.trim();
  const staged = [
    ...(trimmedDraft ? [trimmedDraft] : []),
    ...rollback.staged,
    ...currentStaged,
  ].slice(0, STAGED_MAX);
  return { staged, draft: currentDraft };
}

/** Restores the staged items and draft of a rejected steer ahead of any newer input. */
export function restoreSteerInput(
  rollback: SteerRollback,
  currentStaged: string[],
  currentDraft: string,
  stillReplying: boolean,
): { staged: string[]; draft: string } {
  if (stillReplying) {
    const staged = [...rollback.staged, ...currentStaged];
    const draft = rollback.draft === ""
      ? currentDraft
      : currentDraft.trim() === ""
        ? rollback.draft
        : `${rollback.draft}${STAGED_SEPARATOR}${currentDraft}`;
    return { staged, draft };
  }
  const items = [...rollback.staged, ...(rollback.draft.trim() ? [rollback.draft] : []), ...currentStaged];
  return {
    staged: [],
    draft: items.length ? pullBack(items, currentDraft) : currentDraft,
  };
}

/**
 * Sends one mid-turn steer message and follows its own reply stream without touching the running turn's stream.
 * Cancelling aborts the HTTP request and closes the SSE stream; it never stops the Manager's turn.
 */
export function startSteer(input: SteerStreamInput): () => void {
  const controller = new AbortController();
  let close: (() => void) | undefined;
  let stopped = false;
  let finalSeen = false;
  let state: SteerState = "merging";
  const alive = () => !stopped && !controller.signal.aborted && input.isCurrent();
  const cancel = () => {
    if (stopped) return;
    stopped = true;
    controller.abort();
    const unsubscribe = close;
    close = undefined;
    unsubscribe?.();
  };

  void (async () => {
    try {
      const { correlation_id } = await sendChat(input.text, input.threadId, input.messageId, input.target, {
        delivery: "steer",
        signal: controller.signal,
      });
      input.onAccepted?.();
      if (!alive()) return;
      close = streamChatReply(
        correlation_id,
        (event) => {
          if (!alive()) return;
          if (event.kind === "agent.phase") {
            const steer = event.payload.steer;
            if (steer === "merged" || steer === "queued") {
              state = steer;
              input.onState(steer);
            }
          } else if (event.kind === "answer.delta") {
            input.onDelta(String(event.payload.text ?? ""));
          } else if (event.kind === "answer.final") {
            finalSeen = true;
            input.onFinal(String(event.payload.text ?? ""), String(event.payload.outcome ?? "answered"), state);
          }
        },
        () => {
          if (!alive()) return;
          input.onStreamEnd(finalSeen);
        },
      );
      if (!alive()) cancel();
    } catch (error) {
      if (!alive()) return;
      input.onError(error);
    }
  })();

  return cancel;
}
