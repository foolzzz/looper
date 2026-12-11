// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPage, mergeChatMessagesById } from "@/pages/chat";
import type { DbChatMessage } from "@/lib/api";

type StreamHandlers = {
  onEvent: (event: { kind: string; payload: Record<string, unknown> }) => void;
  onDone?: () => void;
};

const api = vi.hoisted(() => ({
  fetchChatMessages: vi.fn(),
  fetchChatSettings: vi.fn(),
  fetchChatTurn: vi.fn(),
  stopChatReply: vi.fn(),
  fetchChatSession: vi.fn(),
  fetchChatSessions: vi.fn(),
  fetchChatTargets: vi.fn(),
  fetchManagerSession: vi.fn(),
  fetchTaskActivity: vi.fn(),
  fetchTaskDetail: vi.fn(),
  fetchRoleConfigs: vi.fn(),
  fetchLlmRecords: vi.fn(),
  sendChat: vi.fn(),
  streamChatReply: vi.fn(),
  watchChat: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  ...api,
}));

vi.mock("@/components/manager-session-profile", () => ({
  ManagerSessionProfile: () => null,
}));

vi.mock("@/components/operator-session-switcher", () => ({
  OperatorSessionSwitcher: () => null,
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("ChatPage stability", () => {
  let host: HTMLDivElement;
  let root: Root;
  let replyStream: StreamHandlers | null;
  let watchStopSpies: ReturnType<typeof vi.fn>[];

  const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });
  const render = async (node: ReactNode) => {
    await act(async () => { root.render(node); });
    for (let i = 0; i < 6; i += 1) await flush();
  };
  const composer = () => host.querySelector("textarea") as HTMLTextAreaElement;
  const sendText = async (text: string) => {
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(composer(), text);
      composer().dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      composer().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    for (let i = 0; i < 6; i += 1) await flush();
  };

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("looper-chat-session-id", "sess-current");
    replyStream = null;
    watchStopSpies = [];
    for (const fn of Object.values(api)) fn.mockReset();
    api.fetchChatMessages.mockResolvedValue([]);
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: false });
    api.fetchChatTurn.mockResolvedValue(null);
    api.stopChatReply.mockResolvedValue({ state: "stopping" });
    api.fetchChatSession.mockResolvedValue(null);
    api.fetchChatSessions.mockResolvedValue([]);
    api.fetchChatTargets.mockResolvedValue([{ kind: "manager", id: "manager", can_send: true }]);
    api.fetchManagerSession.mockResolvedValue(null);
    api.fetchTaskActivity.mockResolvedValue({ activity: [] });
    api.fetchTaskDetail.mockResolvedValue({ task_id: "t1", group: "in_progress", gates: [] });
    api.fetchRoleConfigs.mockResolvedValue([]);
    api.fetchLlmRecords.mockResolvedValue([]);
    api.sendChat.mockResolvedValue({ correlation_id: "corr-1" });
    api.streamChatReply.mockImplementation((_cid: string, onEvent: StreamHandlers["onEvent"], onDone?: () => void) => {
      replyStream = { onEvent, onDone };
      return () => {};
    });
    api.watchChat.mockImplementation(() => {
      const stop = vi.fn();
      watchStopSpies.push(stop);
      return stop;
    });
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    vi.useRealTimers();
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("evicts older chat caches in a loop on QuotaExceededError, survives persistent quota errors, and skips writes while streaming", async () => {
    localStorage.setItem("looper-chat-messages-oldest", JSON.stringify([{ id: "o1", role: "user", content: "old", timestamp: 100 }]));
    localStorage.setItem("looper-chat-messages-middle", JSON.stringify([{ id: "m1", role: "user", content: "mid", timestamp: 150 }]));
    localStorage.setItem("looper-chat-messages-newer", JSON.stringify([{ id: "n1", role: "user", content: "new", timestamp: 200 }]));

    const origSetItem = localStorage.setItem.bind(localStorage);
    const quotaKeys: string[] = [];
    let failCount = 2;
    const setItemSpy = vi.spyOn(localStorage, "setItem").mockImplementation((key: string, value: string) => {
      if (key === "looper-chat-messages-sess-current") {
        quotaKeys.push(key);
        if (failCount > 0) {
          failCount -= 1;
          throw new DOMException("Quota exceeded", "QuotaExceededError");
        }
      }
      return origSetItem(key, value);
    });

    await render(<ChatPage active />);
    await sendText("hello");

    // During streaming, localStorage should not be written on every token.
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.delta", payload: { text: "part 1 " } });
      replyStream?.onEvent({ kind: "answer.delta", payload: { text: "part 2" } });
    });
    await flush();
    expect(quotaKeys).toHaveLength(0);

    // On answer.final, saveMessages runs, evicts oldest then middle on consecutive quota errors, and succeeds.
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.final", payload: { text: "part 1 part 2", outcome: "answered" } });
      replyStream?.onDone?.();
    });
    await flush();

    expect(quotaKeys).toHaveLength(3);
    expect(localStorage.getItem("looper-chat-messages-oldest")).toBeNull();
    expect(localStorage.getItem("looper-chat-messages-middle")).toBeNull();
    expect(localStorage.getItem("looper-chat-messages-newer")).not.toBeNull();
    expect(localStorage.getItem("looper-chat-messages-sess-current")).toContain("part 1 part 2");

    // Even if every subsequent write throws QuotaExceededError, the page must not crash.
    failCount = 100;
    await sendText("second");
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.final", payload: { text: "still alive", outcome: "answered" } });
      replyStream?.onDone?.();
    });
    await flush();
    expect(host.textContent).toContain("still alive");
    setItemSpy.mockRestore();
  });

  it("does not hijack scroll when the user scrolled up, jumps instantly during streaming at bottom, and scrolls on send", async () => {
    api.fetchChatMessages.mockResolvedValue([
      { message_id: "m1", role: "user", content: "hi", created_at: "2026-11-25T00:00:00Z" },
      { message_id: "m2", role: "assistant", content: "there", created_at: "2026-11-25T00:00:01Z" },
    ]);
    await render(<ChatPage active />);

    const scroller = host.querySelector(".overflow-y-auto.px-5") as HTMLElement;
    expect(scroller).not.toBeNull();
    let currentScrollHeight = 1000;
    vi.spyOn(scroller, "clientHeight", "get").mockReturnValue(400);
    vi.spyOn(scroller, "scrollHeight", "get").mockImplementation(() => currentScrollHeight);
    const scrollToSpy = vi.spyOn(scroller, "scrollTo").mockImplementation((options?: ScrollToOptions | number) => {
      if (typeof options === "object" && options && typeof options.top === "number") {
        scroller.scrollTop = options.top;
      }
    });

    // User is at bottom and sends a message: streaming deltas set scrollTop directly without smooth scrollTo.
    scroller.scrollTop = 600;
    scroller.dispatchEvent(new Event("scroll"));
    await sendText("stream me");
    scrollToSpy.mockClear();

    currentScrollHeight = 1200;
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.delta", payload: { text: "chunk-a" } });
    });
    await flush();
    expect(scroller.scrollTop).toBe(1200);
    expect(scrollToSpy).not.toHaveBeenCalled();

    // User scrolls up > 80px from bottom: subsequent streaming deltas must NOT force scrollTop back down.
    scroller.scrollTop = 200;
    scroller.dispatchEvent(new Event("scroll"));
    currentScrollHeight = 1500;
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.delta", payload: { text: " chunk-b" } });
    });
    await flush();
    expect(scroller.scrollTop).toBe(200);
    expect(scrollToSpy).not.toHaveBeenCalled();

    await act(async () => {
      replyStream?.onEvent({ kind: "answer.final", payload: { text: "chunk-a chunk-b", outcome: "answered" } });
      replyStream?.onDone?.();
    });
    await flush();
    expect(scroller.scrollTop).toBe(200);

    // Sending a fresh message while scrolled up scrolls back to bottom.
    currentScrollHeight = 1700;
    await sendText("jump down");
    expect(scroller.scrollTop).toBe(1700);
  });

  it("pauses polling and closes idle watchChat while inactive, and resumes when active again", async () => {
    vi.useFakeTimers();
    await render(<ChatPage active={false} />);

    expect(api.fetchChatTargets).not.toHaveBeenCalled();
    expect(api.fetchChatSessions).not.toHaveBeenCalled();
    expect(api.fetchChatMessages).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    expect(api.watchChat).not.toHaveBeenCalled();

    await act(async () => { await vi.advanceTimersByTimeAsync(25_000); });
    expect(api.fetchChatTargets).not.toHaveBeenCalled();
    expect(api.fetchChatSessions).not.toHaveBeenCalled();
    expect(api.fetchChatMessages).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    expect(api.watchChat).not.toHaveBeenCalled();

    // Activating resumes polling, fetches messages, syncs turn, and opens watchChat immediately.
    await render(<ChatPage active />);
    expect(api.fetchChatTargets).toHaveBeenCalledTimes(1);
    expect(api.fetchChatSessions).toHaveBeenCalledTimes(1);
    expect(api.fetchChatMessages).toHaveBeenCalledTimes(1);
    expect(api.fetchChatTurn).toHaveBeenCalledTimes(1);
    expect(api.watchChat).toHaveBeenCalledTimes(1);

    // Deactivating while idle stops watchChat and pauses timers.
    await render(<ChatPage active={false} />);
    expect(watchStopSpies[0]).toHaveBeenCalledTimes(1);
    api.fetchChatTargets.mockClear();
    api.fetchChatSessions.mockClear();
    await act(async () => { await vi.advanceTimersByTimeAsync(25_000); });
    expect(api.fetchChatTargets).not.toHaveBeenCalled();
    expect(api.fetchChatSessions).not.toHaveBeenCalled();
  });

  it("merges a slow initial fetchChatMessages by id instead of wiping a newly sent message", async () => {
    const slowHistory = deferred<DbChatMessage[]>();
    api.fetchChatMessages.mockReturnValue(slowHistory.promise);

    await render(<ChatPage active />);
    await sendText("brand new question");
    await act(async () => {
      replyStream?.onEvent({ kind: "answer.delta", payload: { text: "streaming reply" } });
    });
    await flush();

    // Now the stale initial history finally resolves.
    await act(async () => {
      slowHistory.resolve([
        { message_id: "older-1", role: "user", content: "earlier question", created_at: "2026-11-25T00:00:00Z" },
      ]);
    });
    await flush();

    expect(host.textContent).toContain("earlier question");
    expect(host.textContent).toContain("brand new question");
    expect(host.textContent).toContain("streaming reply");
  });

  it("catches up missed autonomous messages and syncs turn when returning from inactive to active", async () => {
    api.fetchChatMessages.mockResolvedValueOnce([
      { message_id: "m1", role: "user", content: "initial prompt", created_at: "2026-11-25T00:00:00Z" },
      { message_id: "m1:reply", role: "assistant", content: "initial reply", created_at: "2026-11-25T00:00:01Z" },
    ]);

    await render(<ChatPage active />);
    expect(host.textContent).toContain("initial reply");
    expect(api.watchChat).toHaveBeenCalledTimes(1);

    // Leave #chat: watchChat closes cleanly.
    await render(<ChatPage active={false} />);
    expect(watchStopSpies[0]).toHaveBeenCalledTimes(1);

    // An autonomous message arrives on the server while #chat was inactive.
    api.fetchChatMessages.mockResolvedValueOnce([
      { message_id: "m1", role: "user", content: "initial prompt", created_at: "2026-11-25T00:00:00Z" },
      { message_id: "m1:reply", role: "assistant", content: "initial reply", created_at: "2026-11-25T00:00:01Z" },
      { message_id: "auto-1", role: "assistant", content: "background task finished", created_at: "2026-11-25T00:05:00Z" },
    ]);
    api.fetchChatTurn.mockClear();

    // Returning to #chat catches up history, merges the missed autonomous message, and syncs turn state.
    await render(<ChatPage active />);
    expect(host.textContent).toContain("initial reply");
    expect(host.textContent).toContain("background task finished");
    expect(api.fetchChatTurn).toHaveBeenCalledTimes(1);
    expect(api.watchChat).toHaveBeenCalledTimes(2);
  });

  it("applies can_stop and can_steer immediately from turn.started without waiting for fetchChatTurn poll", async () => {
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: true });
    // Keep fetchChatTurn unresolved so capabilities can only come from turn.started.
    api.fetchChatTurn.mockReturnValue(new Promise(() => {}));

    await render(<ChatPage active />);
    await sendText("long running request");

    await act(async () => {
      replyStream?.onEvent({
        kind: "turn.started",
        payload: { can_stop: true, can_steer: true },
      });
    });
    await flush();

    // Stop button is immediately visible and steer button becomes available when typing.
    const stopBtn = host.querySelector('button[aria-label="Stop the reply (Esc)"]');
    expect(stopBtn).not.toBeNull();

    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(composer(), "steer follow-up");
      composer().dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
    const steerBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Merge now"));
    expect(steerBtn).toBeDefined();

    // If turn.started reports can_stop: false, Stop is hidden/disabled immediately without waiting for poll.
    await act(async () => {
      replyStream?.onEvent({
        kind: "turn.started",
        payload: { can_stop: false, can_steer: false },
      });
    });
    await flush();
    expect(host.querySelector('button[aria-label="Stop the reply (Esc)"]')).toBeNull();
    expect([...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Merge now"))).toBeUndefined();
  });
});

describe("mergeChatMessagesById", () => {
  it("keeps out-of-window older rows before the 200-row server window and anchors mid-thread ephemerals and optimistic messages", () => {
    const prev = [
      { id: "old-1", role: "user" as const, content: "oldest", timestamp: 100 },
      { id: "old-2", role: "assistant" as const, content: "older reply", timestamp: 110 },
      { id: "m-201", role: "user" as const, content: "in window 1", timestamp: 200 },
      { id: "eph-1", role: "assistant" as const, content: "/status card", timestamp: 205 },
      { id: "m-202", role: "assistant" as const, content: "partial", timestamp: 210, streaming: true },
      { id: "opt-user", role: "user" as const, content: "unsaved prompt", timestamp: 250 },
      { id: "opt-reply", role: "assistant" as const, content: "streaming...", timestamp: 251, streaming: true },
    ];
    const incoming = [
      { id: "m-201", role: "user" as const, content: "in window 1", timestamp: 200 },
      { id: "m-202", role: "assistant" as const, content: "completed from server", timestamp: 210 },
      { id: "m-203", role: "assistant" as const, content: "autonomous before opt", timestamp: 230 },
      { id: "m-204", role: "assistant" as const, content: "autonomous after opt", timestamp: 280 },
    ];

    const result = mergeChatMessagesById(prev, incoming);
    expect(result.map((m) => m.id)).toEqual([
      "old-1",
      "old-2",
      "m-201",
      "eph-1",
      "m-202",
      "m-203",
      "opt-user",
      "opt-reply",
      "m-204",
    ]);
    // Server row updates in place and clears streaming once server content arrives.
    const updated = result.find((m) => m.id === "m-202")!;
    expect(updated.content).toBe("completed from server");
    expect(updated.streaming).toBe(false);
  });

  it("places older cached messages before a completely disjoint newer server window", () => {
    const prev = [
      { id: "old-1", role: "user" as const, content: "first", timestamp: 10 },
      { id: "old-2", role: "assistant" as const, content: "second", timestamp: 20 },
    ];
    const incoming = [
      { id: "new-201", role: "user" as const, content: "much later", timestamp: 500 },
      { id: "new-202", role: "assistant" as const, content: "reply", timestamp: 510 },
    ];

    const result = mergeChatMessagesById(prev, incoming);
    expect(result.map((m) => m.id)).toEqual(["old-1", "old-2", "new-201", "new-202"]);
  });
});
