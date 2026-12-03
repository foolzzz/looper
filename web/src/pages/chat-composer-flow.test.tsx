// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPage } from "@/pages/chat";
import { V1Error } from "@/lib/v1";

let navigate: (query: string) => void;

/** Holds the address query the way the app does, so choosing an agent takes effect. */
function ChatWithQuery() {
  const [query, setQuery] = useState("");
  navigate = setQuery;
  return <ChatPage query={query} onQuery={setQuery} />;
}

type Handler = (e: { kind: string; payload: Record<string, unknown> }) => void;

const api = vi.hoisted(() => ({
  sendChat: vi.fn(),
  saveChatMessage: vi.fn(),
  streamChatReply: vi.fn(),
  fetchChatMessages: vi.fn(),
  fetchChatTurn: vi.fn(),
  fetchChatSettings: vi.fn(),
  stopChatReply: vi.fn(),
  fetchChatTargets: vi.fn(),
  fetchChatSessions: vi.fn(),
  fetchChatSession: vi.fn(),
  fetchManagerSession: vi.fn(),
  watchChat: vi.fn((_sid: string, _cb: (m: unknown) => void) => () => {}),
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...real,
    ...api,
    fetchRoleConfigs: async () => [],
    fetchTaskActivity: async () => ({ activity: [] }),
    fetchTaskDetail: async () => ({ group: "running", gates: [] }),
    fetchLlmRecords: async () => [],
    watchChat: (sid: string, cb: (m: unknown) => void) => api.watchChat(sid, cb),
  };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const MANAGER = { kind: "manager", id: "manager", can_send: true };
const PLANNER = { kind: "planner", id: "planner-t1", can_send: true, task_id: "t1", name: "Task one", status: "running" };
const SID = "session-test";

describe("chat composer flow", () => {
  let container: HTMLDivElement;
  let root: Root;
  let emit: Handler;
  let done: (() => void) | undefined;

  const flush = () =>
    act(async () => {
      if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(1);
      else await new Promise((r) => setTimeout(r, 0));
    });
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const input = () => container.querySelector("textarea") as HTMLTextAreaElement;
  const type = (text: string) =>
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(input(), text);
      input().dispatchEvent(new Event("input", { bubbles: true }));
    });
  const key = (k: string, extra: Record<string, unknown> = {}) =>
    act(() => {
      input().dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...extra }));
    });
  const say = async (text: string) => {
    type(text);
    key("Enter");
    await flush();
  };
  const fire = async (kind: string, payload: Record<string, unknown> = {}) => {
    act(() => emit({ kind, payload }));
    await flush();
  };
  const stopButton = () => container.querySelector('button[aria-label^="Stop the reply"]') as HTMLButtonElement | null;

  async function mount() {
    act(() => root.render(<ChatWithQuery />));
    await flush();
  }

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("looper-chat-session-id", SID);
    for (const fn of Object.values(api)) fn.mockReset();
    api.sendChat.mockResolvedValue({ correlation_id: "reply-correlation" });
    api.streamChatReply.mockImplementation((_url: string, onEvent: Handler, onDone?: () => void) => {
      emit = onEvent;
      done = onDone;
      return () => {};
    });
    api.fetchChatMessages.mockResolvedValue([]);
    api.fetchChatTurn.mockResolvedValue(null);
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: true });
    api.stopChatReply.mockResolvedValue({ state: "stopping", method: "interrupt" });
    api.fetchChatTargets.mockResolvedValue([MANAGER, PLANNER]);
    api.fetchChatSessions.mockResolvedValue([]);
    api.fetchChatSession.mockResolvedValue(null);
    api.fetchManagerSession.mockResolvedValue({
      session: null, selected: null, effective: { profile: null, source: "system" }, choices: [], problem: null,
    });
    api.watchChat.mockImplementation(() => () => {});
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
  });

  const go = async (query: string) => {
    act(() => navigate(query));
    await flush();
  };
  const otherManager = { ...MANAGER, id: "manager-other", name: "Other" };
  const destinations = ["conversation", "manager"] as const;
  const leave = async (destination: typeof destinations[number]) => {
    if (destination === "manager") {
      localStorage.setItem("looper-chat-session-id:manager-other", SID);
      await go(`target=manager-other&conversation=${SID}`);
    } else await go("conversation=session-b");
  };

  it.each(destinations)("drops a deferred send after navigation to another %s", async (destination) => {
    api.fetchChatTargets.mockResolvedValue([MANAGER, otherManager]);
    api.fetchChatSession.mockImplementation(async (id: string) => ({ session_id: id, channel: "web" }));
    let resolve!: (value: { correlation_id: string }) => void;
    api.sendChat.mockReturnValueOnce(new Promise((r) => { resolve = r; }));
    await mount();
    await say("from A");
    const signal = api.sendChat.mock.calls[0][4]?.signal;
    await leave(destination);
    expect(signal?.aborted).toBe(true);
    expect(input().value).toBe("");
    const closeB = vi.fn();
    api.streamChatReply.mockReturnValueOnce(closeB);
    await say("from B");
    await act(async () => resolve({ correlation_id: "late-A" }));
    await flush();
    expect(api.streamChatReply).toHaveBeenCalledTimes(1);
    expect(api.streamChatReply.mock.calls[0][0]).toBe("reply-correlation");
    expect(stopButton()).not.toBeNull();
    await go("conversation=session-c");
    expect(closeB).toHaveBeenCalledOnce();
  });

  it("drops a deferred error after switching Managers with the same session spelling", async () => {
    api.fetchChatTargets.mockResolvedValue([MANAGER, otherManager]);
    let reject!: (error: Error) => void;
    api.sendChat.mockReturnValueOnce(new Promise((_r, fail) => { reject = fail; }));
    await mount();
    await say("from A");
    await leave("manager");
    await act(async () => reject(new Error("old failure")));
    await flush();
    expect(input().value).toBe("");
    expect(container.textContent).not.toContain("old failure");
  });

  it.each(destinations)("ignores callbacks queued at close after switching %s and preserves the next cleanup", async (destination) => {
    api.fetchChatTargets.mockResolvedValue([MANAGER, otherManager]);
    api.fetchChatSession.mockImplementation(async (id: string) => ({ session_id: id, channel: "web" }));
    const close = vi.fn();
    api.streamChatReply.mockImplementation((_id: string, event: Handler, end: () => void) => {
      emit = event;
      done = end;
      return close;
    });
    await mount();
    await say("from A");
    const oldEvent = emit, oldDone = done!;
    api.fetchChatMessages.mockResolvedValue([
      { message_id: "b-history", role: "user", content: "B history", created_at: "2026-01-01T00:00:00Z" },
    ]);
    await leave(destination);
    expect(container.textContent).not.toContain("from A");
    expect(close).toHaveBeenCalledTimes(1);
    await say("from B");
    const newEvent = emit;
    api.fetchChatTurn.mockClear();
    await act(async () => {
      oldEvent({ kind: "agent.phase", payload: { label: "stale phase" } });
      oldEvent({ kind: "answer.delta", payload: { text: "stale text" } });
      oldEvent({ kind: "turn.completed", payload: {} });
      oldEvent({ kind: "turn.failed", payload: {} });
      oldDone();
      oldEvent({ kind: "answer.final", payload: { text: "stale final" } });
    });
    await flush();
    expect(container.textContent).not.toContain("stale");
    expect(stopButton()).not.toBeNull();
    expect(api.saveChatMessage).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    act(() => newEvent({ kind: "answer.final", payload: { text: "B answer" } }));
    await flush();
    expect(container.textContent).toContain("B answer");
    await go("conversation=missing");
    expect(close).toHaveBeenCalledTimes(2);
  });

  it("leaves reply persistence to the server when terminal events arrive", async () => {
    await mount();
    await say("first");
    await fire("answer.delta", { text: "Saved by the server" });
    await fire("turn.completed");
    expect(container.textContent).toContain("Saved by the server");
    expect(api.saveChatMessage).not.toHaveBeenCalled();
  });

  it("sends the messages typed during a reply once, joined, after an answered turn", async () => {
    await mount();
    await say("first");
    await say("a");
    await say("b");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    await fire("answer.final", { text: "ok", outcome: "answered" });
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    expect(api.sendChat.mock.calls[1][0]).toBe("a\n\nb");
    expect(sessionStorage.getItem(`looper-chat-staged-${SID}`)).toBeNull();
  });

  it.each(["/new", "/NEW"])("refreshes the displayed session profile after %s", async (command) => {
    await mount();
    expect(container.textContent).toContain("(Settings)");
    await say(command);
    api.fetchManagerSession.mockResolvedValue({
      session: null, selected: null, effective: { profile: null, source: "session" }, choices: [], problem: null,
    });
    await fire("answer.final", { text: "Session reset.", outcome: "answered" });
    expect(container.textContent).toContain("(this session)");
  });

  it.each(["/new", "/NEW"])("keeps a failed %s as a command reply instead of a retry draft", async (command) => {
    await mount();
    api.sendChat.mockRejectedValueOnce(new Error("session reset failed"));
    await say(command);
    expect(input().value).toBe("");
    expect(container.textContent).toContain("session reset failed");
    expect(container.textContent).toContain(command);
  });

  it.each(["failed", "stopped", "confirm"])("returns the queue to the draft after a %s turn", async (outcome) => {
    await mount();
    await say("first");
    await say("a");
    await say("b");
    await fire("answer.final", { text: "x", outcome });
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(input().value).toBe("a\n\nb");
    if (outcome === "stopped") expect(container.textContent).toContain("Stopped");
  });

  it("keeps the next turn running when the stream of the one before it closes", async () => {
    await mount();
    await say("first");
    await say("a");
    const closeFirst = done!;
    await fire("answer.final", { text: "ok", outcome: "answered" });
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    act(() => closeFirst());
    await flush();
    expect(stopButton()).not.toBeNull();
    await say("b");
    expect(api.sendChat).toHaveBeenCalledTimes(2);
  });

  it("stops the running message with Escape", async () => {
    await mount();
    await say("first");
    const userId = api.sendChat.mock.calls[0][2];
    key("Escape");
    await flush();
    expect(api.stopChatReply).toHaveBeenCalledWith(userId);
  });

  describe("with stopping off (the default)", () => {
    beforeEach(() => api.fetchChatSettings.mockResolvedValue({ stop_enabled: false }));

    it("shows no Stop button; Escape only restores the browsed draft and never stops", async () => {
      await mount();
      await say("first");
      expect(stopButton()).toBeNull();
      expect(input().placeholder).not.toContain("Esc stops");
      key("Escape");
      await flush();
      expect(api.stopChatReply).not.toHaveBeenCalled();
      await fire("answer.final", { text: "ok", outcome: "answered" });
      type("draft");
      key("ArrowUp");
      expect(input().value).toBe("first");
      key("Escape");
      expect(input().value).toBe("draft");
      expect(api.stopChatReply).not.toHaveBeenCalled();
    });

    it("sends nothing for a typed /stop while replying", async () => {
      await mount();
      await say("first");
      await say("/stop");
      expect(api.stopChatReply).not.toHaveBeenCalled();
      expect(container.textContent).toContain("Stopping a reply is off");
    });

    it("keeps the queue working", async () => {
      await mount();
      await say("first");
      await say("a");
      expect(container.querySelector('button[aria-label="Remove queued message"]')).not.toBeNull();
      await fire("answer.final", { text: "ok", outcome: "answered" });
      expect(api.sendChat.mock.calls[1][0]).toBe("a");
    });
  });

  it("disables Stop for a runtime that cannot interrupt: Escape and /stop send nothing", async () => {
    api.fetchChatTurn.mockResolvedValue({ message_id: "m1", client_message_id: null, channel: "web", started_at: "",
      stopping: false, can_interrupt: false });
    await mount();
    await say("first");
    const stop = container.querySelector('button[aria-label^="Stop the reply:"]') as HTMLButtonElement | null;
    expect(stop?.disabled).toBe(true);
    expect(stop?.parentElement?.getAttribute("title")).toBe("This runtime cannot interrupt a reply.");
    key("Escape");
    await say("/stop");
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(container.textContent).toContain("This runtime cannot interrupt a reply.");
  });

  it.each(["no turn yet", "the old runtime's turn"])(
    "enables Stop for a message whose turn first read %s, once its switch from Codex to Claude is done",
    async (first) => {
      vi.useFakeTimers();
      // The server's turn for the page's latest message, while it runs, on a runtime that can interrupt or not.
      let running = true;
      let capable = false;
      api.fetchChatTurn.mockImplementation(async () => {
        const sent = api.sendChat.mock.calls.at(-1);
        return sent && running
          ? { message_id: `env-${sent[2]}`, client_message_id: sent[2], channel: "web", started_at: "", stopping: false,
              can_interrupt: capable }
          : null;
      });
      await mount();
      await say("first");
      expect(container.querySelector('button[aria-label^="Stop the reply:"]')).not.toBeNull();
      await fire("answer.final", { text: "ok", outcome: "answered" });

      // The next message switches to Claude: its turn is not registered yet, or still prepares on Codex.
      running = first !== "no turn yet";
      await say("second");
      const secondId = api.sendChat.mock.calls[1][2];
      running = true;
      capable = true;
      await advance(3000);
      expect(container.querySelector('button[aria-label="Stop the reply (Esc)"]')).not.toBeNull();
      key("Escape");
      await flush();
      expect(api.stopChatReply).toHaveBeenCalledWith(secondId);
    },
  );

  it("disables Stop once the server refuses it for the runtime", async () => {
    api.stopChatReply.mockResolvedValue({ state: "cannot_interrupt", method: null });
    await mount();
    await say("first");
    key("Escape");
    await flush();
    expect(api.stopChatReply).toHaveBeenCalledTimes(1);
    expect(container.querySelector('button[aria-label^="Stop the reply:"]')).not.toBeNull();
    key("Escape");
    await flush();
    expect(api.stopChatReply).toHaveBeenCalledTimes(1);
  });

  it("explains an other_message stop", async () => {
    api.stopChatReply.mockResolvedValue({ state: "other_message", method: null });
    await mount();
    await say("first");
    key("Escape");
    await flush();
    expect(container.textContent).toContain("answering another message first");
  });

  it("restores the queue after a reload while the turn runs, then moves it to the draft", async () => {
    sessionStorage.setItem(`looper-chat-staged-${SID}`, JSON.stringify(["a"]));
    api.fetchChatTurn.mockResolvedValue({ message_id: "m1", channel: "web", started_at: "", stopping: false, can_interrupt: true });
    await mount();
    expect(container.textContent).toContain("a");
    expect(container.querySelector('button[aria-label="Remove queued message"]')).not.toBeNull();
    expect(stopButton()).not.toBeNull();
    expect(input().value).toBe("");

    api.fetchChatTurn.mockResolvedValue(null);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await flush();
    expect(input().value).toBe("a");
    expect(container.querySelector('button[aria-label="Remove queued message"]')).toBeNull();
  });

  it("puts a flushed batch back in the draft with the reason when its send fails", async () => {
    await mount();
    await say("first");
    await say("a");
    api.sendChat.mockRejectedValueOnce(new Error("manager is down"));
    await fire("answer.final", { text: "ok" });
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    expect(input().value).toBe("a");
    expect(container.textContent).toContain("manager is down");
  });

  it("stages for a Planner while it replies, with no Stop button", async () => {
    await mount();
    await act(async () => {
      (document.querySelector("button.flex.items-center.gap-2.rounded-lg") as HTMLButtonElement).click();
    });
    await flush();
    const row = [...container.querySelectorAll("button")].find((b) => b.textContent?.startsWith("Planner")) as HTMLButtonElement;
    await act(async () => row.click());
    await flush();
    await say("first");
    expect(api.sendChat.mock.calls[0][3]).toEqual({ kind: "planner", task_id: "t1" });
    await say("queued");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(container.querySelector('button[aria-label="Remove queued message"]')).not.toBeNull();
    expect(stopButton()).toBeNull();
  });

  const envelopeTurn = { message_id: "env-1", client_message_id: "", channel: "web", started_at: "", stopping: false, can_interrupt: true };

  it("keeps following a turn named by the envelope id after the page's own stream ends without a final", async () => {
    await mount();
    await say("first");
    const userId = api.sendChat.mock.calls[0][2];
    await say("queued");
    vi.useFakeTimers();
    api.fetchChatTurn.mockResolvedValue({ ...envelopeTurn, client_message_id: userId });
    act(() => done!());
    await advance(3000);
    expect(api.fetchChatTurn).toHaveBeenCalled();
    expect(stopButton()).not.toBeNull();
    expect(input().value).toBe("");
    const reads = api.fetchChatMessages.mock.calls.length;
    await advance(3000);
    expect(api.fetchChatTurn.mock.calls.length).toBeGreaterThan(1);
    expect(stopButton()).not.toBeNull();
    expect(api.fetchChatMessages.mock.calls.length).toBe(reads);

    api.fetchChatTurn.mockResolvedValue(null);
    await advance(3000);
    expect(stopButton()).toBeNull();
    expect(input().value).toBe("queued");
  });

  it("keeps following on reload when a later poll names the turn by either id", async () => {
    sessionStorage.setItem(`looper-chat-staged-${SID}`, JSON.stringify(["a"]));
    api.fetchChatTurn.mockResolvedValue({ ...envelopeTurn, client_message_id: "c1" });
    vi.useFakeTimers();
    act(() => root.render(<ChatPage />));
    await advance(0);
    expect(stopButton()).not.toBeNull();
    await advance(3000);
    expect(stopButton()).not.toBeNull();
    api.fetchChatTurn.mockResolvedValue({ ...envelopeTurn, message_id: "env-1", client_message_id: null });
    await advance(3000);
    expect(stopButton()).not.toBeNull();
    expect(input().value).toBe("");
    api.fetchChatTurn.mockResolvedValue(null);
    await advance(3000);
    expect(input().value).toBe("a");
  });

  it("replaces a partial reply with the saved one that arrives under the same id", async () => {
    let saved!: (m: unknown) => void;
    api.watchChat.mockImplementation((_sid: string, cb: (m: unknown) => void) => {
      saved = cb;
      return () => {};
    });
    await mount();
    await say("first");
    const userId = api.sendChat.mock.calls[0][2];
    await fire("answer.delta", { text: "partial words" });
    act(() => done!());
    await flush();
    expect(container.textContent).toContain("partial words");
    act(() => saved({ message_id: `${userId}:reply`, role: "assistant", content: "the full saved reply", created_at: "2026-01-01T00:00:00Z" }));
    await flush();
    expect(container.textContent).toContain("the full saved reply");
    expect(container.textContent).not.toContain("partial words");
  });

  it("keeps replying while the history is re-read after a followed turn, so a new message is staged", async () => {
    vi.useFakeTimers();
    api.fetchChatTurn.mockResolvedValue({ message_id: "m1", channel: "web", started_at: "", stopping: false, can_interrupt: true });
    await mount();
    expect(stopButton()).not.toBeNull();
    let release!: (rows: unknown[]) => void;
    api.fetchChatMessages.mockReturnValue(new Promise((r) => { release = r; }));
    api.fetchChatTurn.mockResolvedValue(null);
    await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
    expect(api.fetchChatMessages).toHaveBeenCalled();
    await say("next");
    expect(api.sendChat).not.toHaveBeenCalled();
    await act(async () => { release([]); });
    await flush();
    expect(api.sendChat).not.toHaveBeenCalled();
    expect(input().value).toBe("next");
  });

  it("drops a history read that a newer message has overtaken", async () => {
    vi.useFakeTimers();
    api.fetchChatTurn.mockResolvedValue({ message_id: "m1", channel: "web", started_at: "", stopping: false, can_interrupt: true });
    await mount();
    let release!: (rows: unknown[]) => void;
    api.fetchChatMessages.mockReturnValue(new Promise((r) => { release = r; }));
    api.fetchChatTurn.mockResolvedValue(null);
    await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
    api.fetchChatTurn.mockResolvedValue({ message_id: "m2", channel: "web", started_at: "", stopping: false, can_interrupt: true });
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    await act(async () => { release([{ message_id: "m0", role: "user", content: "old", created_at: "2026-01-01T00:00:00Z" }]); });
    await flush();
    expect(container.textContent).not.toContain("old");
  });

  it("starts a new thread with no history cursor and no draft of the old one", async () => {
    api.fetchChatMessages.mockResolvedValue([
      { message_id: "m0", role: "user", content: "old question", created_at: "2026-01-01T00:00:00Z" },
    ]);
    await mount();
    type("mine");
    key("ArrowUp");
    expect(input().value).toBe("old question");
    api.fetchChatMessages.mockResolvedValue([]);
    act(() => (container.querySelector('button[title^="New conversation"]') as HTMLButtonElement).click());
    await flush();
    key("Escape");
    expect(input().value).toBe("");
  });

  describe("per-message steer (default Manager only)", () => {
    const steerButton = () =>
      [...container.querySelectorAll("button")].find((b) => b.textContent === "Merge now") as HTMLButtonElement | undefined;

    it("steers staged + draft on a separate stream without cancelling A, keeps Stop targeting A, and updates bubble states", async () => {
      const closeA = vi.fn();
      const closeS = vi.fn();
      const handlers: { emit: Handler; done?: () => void }[] = [];
      api.streamChatReply.mockImplementation((_id: string, onEvent: Handler, onDone?: () => void) => {
        handlers.push({ emit: onEvent, done: onDone });
        return handlers.length === 1 ? closeA : closeS;
      });
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });
      api.sendChat
        .mockResolvedValueOnce({ correlation_id: "corr-A" })
        .mockResolvedValueOnce({ correlation_id: "corr-S" });

      await mount();
      await say("turn A");
      const idA = api.sendChat.mock.calls[0][2];
      expect(input().placeholder).toMatch(/Enter queues · (Ctrl|⌘)\+Enter merges now, Esc stops/);
      expect(steerButton()).toBeTruthy();

      await say("staged 1");
      type("draft 2");
      key("Enter", { ctrlKey: true });
      await flush();

      // A's stream stays open; S uses its own sendChat + streamChatReply with delivery="steer".
      expect(closeA).not.toHaveBeenCalled();
      expect(api.sendChat).toHaveBeenCalledTimes(2);
      expect(api.sendChat.mock.calls[1][0]).toBe("staged 1\n\ndraft 2");
      expect(api.sendChat.mock.calls[1][4]).toMatchObject({ delivery: "steer" });
      expect(input().value).toBe("");
      expect(sessionStorage.getItem(`looper-chat-staged-${SID}`)).toBeNull();

      const idS = api.sendChat.mock.calls[1][2];
      const bubbleS = () => container.querySelector(`[data-message-id="${idS}"]`);
      expect(bubbleS()?.getAttribute("data-steer-state")).toBe("merging");
      expect(bubbleS()?.textContent).toContain("Merging…");

      // Stop still targets A, not S.
      key("Escape");
      await flush();
      expect(api.stopChatReply).toHaveBeenCalledWith(idA);

      // Server confirms S merged into A.
      act(() => handlers[1].emit({ kind: "agent.phase", payload: { label: "已并入当前回复", steer: "merged" } }));
      await flush();
      expect(bubbleS()?.getAttribute("data-steer-state")).toBe("merged");
      expect(bubbleS()?.textContent).toContain("Merged into this turn");

      // A delivers the combined answer; S receives its final merged marker.
      act(() => {
        handlers[0].emit({ kind: "answer.final", payload: { text: "Combined answer for A and S", outcome: "answered" } });
        handlers[1].emit({ kind: "answer.final", payload: { text: "（已并入上一条的回复）", outcome: "answered" } });
        handlers[1].done?.();
      });
      await flush();
      expect(container.textContent).toContain("Combined answer for A and S");
      expect(bubbleS()?.getAttribute("data-steer-state")).toBe("merged");
    });

    it("shows queued state and renders S's own answer when steer falls back to the queue", async () => {
      const handlers: { emit: Handler; done?: () => void }[] = [];
      api.streamChatReply.mockImplementation((_id: string, onEvent: Handler, onDone?: () => void) => {
        handlers.push({ emit: onEvent, done: onDone });
        return () => {};
      });
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });

      await mount();
      await say("turn A");
      type("follow up");
      act(() => steerButton()!.click());
      await flush();

      const idS = api.sendChat.mock.calls[1][2];
      const bubbleS = () => container.querySelector(`[data-message-id="${idS}"]`);
      act(() => handlers[1].emit({ kind: "agent.phase", payload: { label: "已回到队列", steer: "queued" } }));
      await flush();
      expect(bubbleS()?.getAttribute("data-steer-state")).toBe("queued");
      expect(bubbleS()?.textContent).toContain("Queued");

      act(() => handlers[0].emit({ kind: "answer.final", payload: { text: "Answer A", outcome: "answered" } }));
      act(() => handlers[1].emit({ kind: "answer.delta", payload: { text: "Answer S" } }));
      act(() => handlers[1].emit({ kind: "answer.final", payload: { text: "Answer S", outcome: "answered" } }));
      act(() => handlers[1].done?.());
      await flush();
      expect(container.textContent).toContain("Answer S");
      expect(bubbleS()?.getAttribute("data-steer-state")).toBeNull();
    });

    it("shows the unconfirmed-disconnect state when S's stream ends without a final (restart case)", async () => {
      const handlers: { emit: Handler; done?: () => void }[] = [];
      api.streamChatReply.mockImplementation((_id: string, onEvent: Handler, onDone?: () => void) => {
        handlers.push({ emit: onEvent, done: onDone });
        return () => {};
      });
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });

      await mount();
      await say("turn A");
      type("steer before restart");
      key("Enter", { metaKey: true });
      await flush();

      const idS = api.sendChat.mock.calls[1][2];
      act(() => handlers[1].emit({ kind: "agent.phase", payload: { label: "已并入当前回复", steer: "merged" } }));
      act(() => handlers[1].done?.());
      await flush();
      const bubbleS = container.querySelector(`[data-message-id="${idS}"]`);
      expect(bubbleS?.getAttribute("data-steer-state")).toBe("disconnected");
      expect(bubbleS?.textContent).toContain("Connection lost");
    });

    it("hides hint and button when can_steer is false, and Ctrl+Enter keeps the draft with an OFF notice", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: false }
          : null;
      });
      await mount();
      await say("turn A");
      expect(input().placeholder).toBe("Replying… Enter queues, Esc stops");
      expect(steerButton()).toBeUndefined();

      type("keep this draft");
      key("Enter", { ctrlKey: true });
      await flush();
      expect(api.sendChat).toHaveBeenCalledTimes(1);
      expect(input().value).toBe("keep this draft");
      expect(container.textContent).toContain("Mid-turn merge is off.");
    });

    it("restores draft and staged and shows OFF notice on a 409 mid_turn_input_off refusal", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });
      api.sendChat
        .mockResolvedValueOnce({ correlation_id: "corr-A" })
        .mockRejectedValueOnce(new V1Error(409, "mid_turn_input_off", "Mid-turn input is off."));

      await mount();
      await say("turn A");
      await say("staged 1");
      type("draft 2");
      key("Enter", { ctrlKey: true });
      await flush();

      expect(input().value).toBe("draft 2");
      expect(container.textContent).toContain("staged 1");
      expect(container.textContent).toContain("Mid-turn merge is off.");
      expect(steerButton()).toBeUndefined();
    });

    it("refuses steer on a non-default Manager and leaves Planner Ctrl+Enter untouched", async () => {
      api.fetchChatTargets.mockResolvedValue([MANAGER, otherManager, PLANNER]);
      api.fetchChatTurn.mockImplementation(async () => {
        const last = api.sendChat.mock.calls.at(-1);
        return last
          ? { message_id: `env-${last[2]}`, client_message_id: last[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });
      await mount();

      // Non-default Manager: no hint, no button, Ctrl+Enter keeps draft + explains why.
      await go("target=manager-other");
      await say("turn on other");
      expect(steerButton()).toBeUndefined();
      expect(input().placeholder).not.toContain("merges now");
      type("keep on other");
      key("Enter", { ctrlKey: true });
      await flush();
      expect(api.sendChat).toHaveBeenCalledTimes(1);
      expect(input().value).toBe("keep on other");
      expect(container.textContent).toContain("default Manager");

      // Planner: no hint, no button, Ctrl+Enter is not prevented and shows no notice.
      await go("target=planner-t1");
      await say("turn on planner");
      expect(steerButton()).toBeUndefined();
      expect(input().placeholder).toBe("Replying… Enter queues");
      type("keep on planner");
      const ev = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true });
      act(() => { input().dispatchEvent(ev); });
      await flush();
      expect(ev.defaultPrevented).toBe(false);
      expect(api.sendChat).toHaveBeenCalledTimes(2);
      expect(input().value).toBe("keep on planner");
    });

    it("aborts an in-flight steer stream on thread switch without stopping the server", async () => {
      const closeS = vi.fn();
      let calls = 0;
      api.streamChatReply.mockImplementation(() => (++calls === 1 ? () => {} : closeS));
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });
      api.fetchChatSession.mockImplementation(async (id: string) => ({ session_id: id, channel: "web" }));

      await mount();
      await say("turn A");
      type("steer msg");
      key("Enter", { ctrlKey: true });
      await flush();
      await go("conversation=session-b");
      expect(closeS).toHaveBeenCalledOnce();
      expect(api.stopChatReply).not.toHaveBeenCalled();
    });

    it("clears the merging label if S answers as its own turn without a steer phase event", async () => {
      const handlers: { emit: Handler; done?: () => void }[] = [];
      api.streamChatReply.mockImplementation((_id: string, onEvent: Handler, onDone?: () => void) => {
        handlers.push({ emit: onEvent, done: onDone });
        return () => {};
      });
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first
          ? { message_id: `env-${first[2]}`, client_message_id: first[2], channel: "web", started_at: "",
              state: "running", method: null, stopping: false, can_interrupt: true, can_steer: true }
          : null;
      });
      await mount();
      await say("turn A");
      type("late steer");
      key("Enter", { ctrlKey: true });
      await flush();
      const idS = api.sendChat.mock.calls[1][2];
      expect(container.querySelector(`[data-message-id="${idS}"]`)?.getAttribute("data-steer-state")).toBe("merging");

      act(() => {
        handlers[1].emit({ kind: "answer.delta", payload: { text: "Direct answer" } });
        handlers[1].emit({ kind: "answer.final", payload: { text: "Direct answer", outcome: "answered" } });
        handlers[1].done?.();
      });
      await flush();
      expect(container.textContent).toContain("Direct answer");
      expect(container.querySelector(`[data-message-id="${idS}"]`)?.getAttribute("data-steer-state")).toBeNull();
    });
  });
});
