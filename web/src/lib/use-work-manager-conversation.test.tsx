// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkConversation } from "@/components/work-conversation";
import { useWorkManagerConversation } from "@/lib/use-work-manager-conversation";
import { ForeignConversationError, type DbChatMessage } from "@/lib/api";
import { V1Error } from "@/lib/v1";

import { clearWorkConversationMemory, createWorkConversationStore, workConversationKey } from "@/lib/use-work-conversation-state";

const api = vi.hoisted(() => ({
  fetchChatMessages: vi.fn(), fetchChatSettings: vi.fn(), fetchChatTurn: vi.fn(),
  sendChat: vi.fn(), streamChatReply: vi.fn(), watchChat: vi.fn(), stopChatReply: vi.fn(),
}));
vi.mock("@/lib/api", async original => ({ ...await original<typeof import("@/lib/api")>(), ...api }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const SID = "session-current";
const POINTER = "looper-chat-session-id";
const row = (id: string, content: string, role = "assistant"): DbChatMessage => ({
  message_id: id, role, content, created_at: "2026-01-01T00:00:00Z",
});
const turn = (id = "running", can = true, canSteer = false) => ({
  message_id: `envelope-${id}`, client_message_id: id, can_interrupt: can, can_steer: canSteer,
  channel: "web", state: "running", method: null, stopping: false, started_at: "2026-01-01T00:00:00Z",
});
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
let adapter: ReturnType<typeof useWorkManagerConversation>;
function Pane() { adapter = useWorkManagerConversation(); return <WorkConversation {...adapter} />; }
let host: HTMLDivElement;
let root: Root;
const flush = async () => { await act(async () => { await Promise.resolve(); }); };
const mount = async () => { await act(async () => root.render(<Pane />)); await flush(); };
const changeThread = async (sid: string) => {
  localStorage.setItem(POINTER, sid);
  await act(async () => window.dispatchEvent(new StorageEvent("storage", { key: POINTER, newValue: sid })));
  await flush();
};
const send = async (text: string) => { act(() => adapter.onSend(text)); await flush(); };
const event = async (kind: string, payload: Record<string, unknown>) => {
  act(() => api.streamChatReply.mock.calls.at(-1)![1]({ kind, payload })); await flush();
};
const watched = (index = 0) => api.watchChat.mock.calls[index][1] as (message: DbChatMessage) => void;
const stage = () => act(() => adapter.onStaged(["queued"]));
const input = () => host.querySelector("textarea")!;

beforeEach(() => {
  vi.useFakeTimers(); vi.resetAllMocks(); clearWorkConversationMemory(); localStorage.clear(); sessionStorage.clear(); localStorage.setItem(POINTER, SID);
  api.fetchChatMessages.mockResolvedValue([]); api.fetchChatSettings.mockResolvedValue({ stop_enabled: true });
  api.fetchChatTurn.mockResolvedValue(null); api.sendChat.mockResolvedValue({ correlation_id: "reply" });
  api.watchChat.mockReturnValue(vi.fn()); api.streamChatReply.mockReturnValue(vi.fn());
  api.stopChatReply.mockResolvedValue({ state: "stopping" });
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

describe("Work default Manager", () => {
  it("reads and writes the current thread with original ids and text", async () => {
    api.fetchChatMessages.mockResolvedValue([row("original", "原话", "user")]); await mount();
    expect(localStorage.getItem(POINTER)).toBe(SID);
    expect(api.fetchChatMessages).toHaveBeenCalledWith(SID, expect.any(AbortSignal), "manager");
    expect(host.querySelector('[data-message-id="original"]')?.textContent).toBe("原话");
    await send("keep  this\n原话");
    expect(api.sendChat).toHaveBeenCalledWith("keep  this\n原话", SID, expect.any(String), { kind: "manager" }, expect.anything());
    const id = api.sendChat.mock.calls[0][2];
    expect(host.querySelector(`[data-message-id="${id}"]`)?.textContent).toBe("keep  this\n原话");
    expect(host.querySelector(`[data-message-id="${id}:reply"]`)).toBeTruthy();
  });
  it("merges autonomous reports, history and saved finals without duplicates or partial overwrite", async () => {
    api.fetchChatMessages.mockResolvedValue([row("report", "历史汇报")]); await mount();
    expect(api.watchChat).toHaveBeenCalledWith(SID, expect.any(Function), "manager");
    act(() => { watched()(row("report", "历史汇报")); watched()(row("new", "自发汇报")); watched()(row("new", "自发汇报")); });
    expect(host.querySelectorAll('[data-message-id="report"]')).toHaveLength(1);
    expect(host.querySelectorAll('[data-message-id="new"]')).toHaveLength(1);
    await send("hello"); const id = `${api.sendChat.mock.calls[0][2]}:reply`;
    await event("answer.delta", { text: "partial" });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(host.textContent).toContain("partial");
    act(() => watched()(row(id, "saved final")));
    await event("answer.delta", { text: "late partial" });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    await event("answer.final", { text: "older final", outcome: "answered" });
    expect(host.querySelectorAll(`[data-message-id="${id}"]`)).toHaveLength(1);
    expect(host.querySelector(`[data-message-id="${id}"]`)?.textContent).toBe("saved final");
  });
  it("gates cached rows, watch, poll and send until the scoped ownership read", async () => {
    const pending = deferred<DbChatMessage[]>(); api.fetchChatMessages.mockReturnValue(pending.promise);
    localStorage.setItem(`looper-work-messages:manager:${SID}`, JSON.stringify([row("secret", "cached secret")]));
    localStorage.setItem(`looper-chat-messages-${SID}`, JSON.stringify([{ id: "secret", content: "legacy secret" }]));
    sessionStorage.setItem(`looper-work-draft:manager:${SID}`, "cached draft");
    sessionStorage.setItem(`looper-work-staged:manager:${SID}`, '["cached queue"]');
    await mount(); await send("blocked");
    expect(host.textContent).toContain("正在确认会话归属…"); expect(host.textContent).not.toContain("secret"); expect(input().disabled).toBe(true);
    expect(input().value).toBe(""); expect(adapter.staged).toEqual([]);
    expect(api.watchChat).not.toHaveBeenCalled(); expect(api.fetchChatTurn).not.toHaveBeenCalled(); expect(api.sendChat).not.toHaveBeenCalled();
    await act(async () => pending.resolve([])); expect(input().disabled).toBe(false); expect(api.watchChat).toHaveBeenCalledOnce();
  });
  it("replaces a foreign pointer and gates its replacement while preserving the original notice", async () => {
    const pending = deferred<DbChatMessage[]>();
    api.fetchChatMessages.mockRejectedValueOnce(new ForeignConversationError("foreign", "manager-other")).mockReturnValue(pending.promise);
    await mount(); await send("blocked"); const sid = localStorage.getItem(POINTER)!; expect(sid).not.toBe(SID);
    expect(host.textContent).toContain("保存的对话属于另一位管家，已新建对话。");
    expect(api.watchChat).not.toHaveBeenCalled(); expect(api.sendChat).not.toHaveBeenCalled();
    await act(async () => pending.resolve([])); await send("own");
    expect(api.sendChat.mock.calls[0][1]).toBe(sid); expect(api.watchChat.mock.calls.map(call => call[0])).toEqual([sid]);
  });
  it("keeps read errors gated and retries explicitly", async () => {
    api.fetchChatMessages.mockRejectedValueOnce(new Error("offline")); await mount(); await send("blocked");
    expect(host.textContent).toContain("对话读取失败"); expect(input().disabled).toBe(true);
    expect(api.watchChat).not.toHaveBeenCalled(); expect(api.sendChat).not.toHaveBeenCalled();
    await act(async () => [...host.querySelectorAll("button")].find(b => b.textContent === "重试")!.click()); await flush();
    expect(input().disabled).toBe(false); expect(host.textContent).toContain("还没有对话");
  });
  it("renders cached Manager thread immediately at 0ms with zero loading blank screen while silently revalidating ownership", async () => {
    api.fetchChatMessages.mockResolvedValueOnce([row("private", "earlier thread")]); await mount();
    await changeThread("session-b");
    const pending = deferred<DbChatMessage[]>(); api.fetchChatMessages.mockReturnValue(pending.promise);
    api.watchChat.mockClear(); await changeThread(SID); await send("blocked");
    // Stale-while-revalidate: cached messages stay visible immediately with zero loading spinner.
    expect(host.textContent).toContain("earlier thread");
    expect(host.textContent).not.toContain("正在确认会话归属");
    // Ownership is still verified silently in the background before enabling send/watch.
    expect(input().disabled).toBe(true);
    expect(api.watchChat).not.toHaveBeenCalled(); expect(api.sendChat).not.toHaveBeenCalled();
    await act(async () => pending.resolve([row("fresh", "newer message")]));
    expect(host.textContent).toContain("earlier thread");
    expect(host.textContent).toContain("newer message");
    expect(input().disabled).toBe(false);
    expect(api.watchChat).toHaveBeenCalledOnce();
  });

  it("evicts cached Manager thread immediately if background ownership verification rejects as foreign", async () => {
    api.fetchChatMessages.mockResolvedValueOnce([row("private", "cached secret")]); await mount();
    await changeThread("session-b");
    const pending = deferred<DbChatMessage[]>(); api.fetchChatMessages.mockReturnValueOnce(pending.promise).mockReturnValue(new Promise(() => {}));
    await changeThread(SID);
    expect(host.textContent).toContain("cached secret");
    await act(async () => pending.reject(new ForeignConversationError("foreign", "other-manager")));
    expect(host.textContent).not.toContain("cached secret");
    expect(host.textContent).toContain("保存的对话属于另一位管家，已新建对话。");
  });

  it("batches streaming answer.delta tokens per rAF without per-token store.cache sorting", async () => {
    await mount();
    await send("stream test");
    const replyId = `${api.sendChat.mock.calls[0][2]}:reply`;

    // Push 10 deltas in the same frame — none render before rAF fires.
    for (let i = 0; i < 10; i += 1) {
      act(() => api.streamChatReply.mock.calls.at(-1)![1]({ kind: "answer.delta", payload: { text: `t${i}-` } }));
    }
    expect(host.querySelector(`[data-message-id="${replyId}"]`)?.textContent).toBe("");

    // Single rAF reveals all 10 tokens together.
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(host.querySelector(`[data-message-id="${replyId}"]`)?.textContent).toBe("t0-t1-t2-t3-t4-t5-t6-t7-t8-t9-");

    // Barrier event (answer.final) flushes any unrevealed deltas immediately without waiting for rAF.
    act(() => {
      api.streamChatReply.mock.calls.at(-1)![1]({ kind: "answer.delta", payload: { text: "tail" } });
      api.streamChatReply.mock.calls.at(-1)![1]({ kind: "answer.final", payload: { text: "", outcome: "answered" } });
    });
    await flush();
    expect(host.querySelector(`[data-message-id="${replyId}"]`)?.textContent).toBe("t0-t1-t2-t3-t4-t5-t6-t7-t8-t9-tail");
  });
  it("fails closed for malformed history and unread Stop settings", async () => {
    api.fetchChatMessages.mockResolvedValue({}); api.fetchChatSettings.mockRejectedValue(new Error("offline"));
    await mount(); await send("blocked");
    expect(host.textContent).toContain("对话读取失败"); expect(input().disabled).toBe(true);
    expect(api.watchChat).not.toHaveBeenCalled(); expect(api.fetchChatTurn).not.toHaveBeenCalled(); expect(api.sendChat).not.toHaveBeenCalled();
    expect(adapter.canStop).toBe(false);
  });
  it.each(["answered", "failed", "stopped", "confirm"])("uses the Chat queue policy for %s", async outcome => {
    await mount(); await send("first"); stage(); act(() => adapter.onDraft("typing"));
    await event("answer.final", { text: "reply", outcome });
    if (outcome === "answered") { expect(api.sendChat).toHaveBeenCalledTimes(2); expect(api.sendChat.mock.calls[1][0]).toBe("queued"); expect(input().value).toBe("typing"); }
    else { expect(api.sendChat).toHaveBeenCalledOnce(); expect(input().value).toBe("queued\n\ntyping"); }
    expect(adapter.staged).toEqual([]);
  });
  it("follows a dropped stream until the turn ends, reads history and returns the queue", async () => {
    await mount(); await send("first"); stage(); const id = api.sendChat.mock.calls[0][2]; api.fetchChatTurn.mockResolvedValue(turn(id));
    act(() => api.streamChatReply.mock.calls[0][2]()); expect(adapter.replying).toBe(true);
    await act(async () => vi.advanceTimersByTimeAsync(3000)); expect(adapter.replying).toBe(true); expect(api.sendChat).toHaveBeenCalledOnce();
    api.fetchChatTurn.mockResolvedValue(null); api.fetchChatMessages.mockResolvedValue([row(`${id}:reply`, "recovered")]);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(adapter.replying).toBe(false); expect(input().value).toBe("queued"); expect(host.textContent).toContain("recovered");
  });
  it("shows a server turn on reload and never auto-sends its queue", async () => {
    createWorkConversationStore().patch(workConversationKey({ kind: "manager", sessionId: SID }), { staged: ["waiting"] }); api.fetchChatTurn.mockResolvedValue(turn()); await mount();
    expect(adapter.replying).toBe(true); expect(input().placeholder).toContain("正在回复"); api.fetchChatTurn.mockResolvedValue(null);
    await act(async () => vi.advanceTimersByTimeAsync(3000)); expect(input().value).toBe("waiting"); expect(api.sendChat).not.toHaveBeenCalled();
  });
  it.each([false, true])("keeps Stop gated by settings %s", async enabled => {
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: enabled }); await mount(); await send("first");
    expect(adapter.canStop).toBe(enabled); await act(async () => adapter.onStop?.());
    if (enabled) expect(api.stopChatReply).toHaveBeenCalledWith(api.sendChat.mock.calls[0][2]);
    else { expect(api.stopChatReply).not.toHaveBeenCalled(); expect(host.textContent).toContain("停止回复未开启（设置 → 对话）。"); }
  });
  it("disables Stop for an unsupported runtime with the original text", async () => {
    api.fetchChatTurn.mockResolvedValue(turn("running", false)); await mount(); expect(adapter.canStop).toBe(false);
    expect(host.querySelector('button[aria-label="停止回复: 此运行时无法中断回复。"]')?.hasAttribute("disabled")).toBe(true);
    await act(async () => adapter.onStop?.()); expect(api.stopChatReply).not.toHaveBeenCalled(); expect(host.textContent).toContain("此运行时无法中断回复。");
  });
  it.each(["disabled", "other_message", "cannot_interrupt"])("shows the original Stop refusal %s", async state => {
    api.stopChatReply.mockResolvedValue({ state }); await mount(); await send("first"); await act(async () => adapter.onStop?.());
    expect(host.textContent).toContain(state === "disabled" ? "停止回复未开启（设置 → 对话）。" : state === "other_message"
      ? "管家正在回答另一条消息，本条尚未开始。" : "此运行时无法中断回复。");
  });
  it("returns rejected submissions ahead of the queue and draft without retrying", async () => {
    const pending = deferred<{ correlation_id: string }>(); api.sendChat.mockReturnValue(pending.promise);
    await mount(); await send("first"); stage(); act(() => adapter.onDraft("draft")); await act(async () => pending.reject(new Error("rejected")));
    expect(input().value).toBe("first\n\nqueued\n\ndraft"); expect(host.textContent).toContain("rejected"); expect(api.sendChat).toHaveBeenCalledOnce();
  });
  it.each(["pending", "stream", "poll"])("cancels clients on a thread switch during %s and drops stale callbacks", async phase => {
    const pending = deferred<{ correlation_id: string }>(); if (phase === "pending") api.sendChat.mockReturnValue(pending.promise);
    await mount(); const lateWatch = watched(); const closeWatch = api.watchChat.mock.results[0].value;
    await send("old"); const signal = api.sendChat.mock.calls[0][4].signal;
    const stream = api.streamChatReply.mock.calls[0]; const closeReply = api.streamChatReply.mock.results[0]?.value;
    if (phase === "poll") act(() => stream[2]());
    const oldPolls = api.fetchChatTurn.mock.calls.filter(call => call[0] === SID).length;
    await changeThread("session-b"); expect(signal.aborted).toBe(true); expect(closeWatch).toHaveBeenCalledOnce();
    if (closeReply) expect(closeReply).toHaveBeenCalledOnce();
    await act(async () => {
      lateWatch(row("late", "late watcher"));
      if (stream) { stream[1]({ kind: "answer.final", payload: { text: "late final" } }); stream[2](); }
      pending.promise.catch(() => {}); pending.reject(new Error("late error"));
    });
    expect(host.textContent).not.toContain("late"); expect(host.textContent).not.toContain("old");
    await act(async () => vi.advanceTimersByTimeAsync(6000));
    expect(api.fetchChatTurn.mock.calls.filter(call => call[0] === SID)).toHaveLength(oldPolls); expect(api.stopChatReply).not.toHaveBeenCalled();
  });
  it("drops late history after unmount without server Stop", async () => {
    const history = deferred<DbChatMessage[]>(); api.fetchChatMessages.mockReturnValue(history.promise); await mount();
    const signal = api.fetchChatMessages.mock.calls[0][1]; act(() => root.render(null)); expect(signal.aborted).toBe(true);
    await act(async () => history.resolve([row("late", "late secret")])); expect(host.textContent).toBe(""); expect(api.watchChat).not.toHaveBeenCalled(); expect(api.stopChatReply).not.toHaveBeenCalled();
  });
  it("cancels live subscriptions and following on unmount, without stopping the server", async () => {
    await mount(); await send("first");
    const watch = watched(); const stream = api.streamChatReply.mock.calls[0];
    const closeWatch = api.watchChat.mock.results[0].value; const closeReply = api.streamChatReply.mock.results[0].value;
    act(() => stream[2]());
    const polls = api.fetchChatTurn.mock.calls.length;
    act(() => root.render(null));
    expect(closeWatch).toHaveBeenCalledOnce(); expect(closeReply).toHaveBeenCalledOnce();
    act(() => { watch(row("late", "late watch")); stream[1]({ kind: "answer.final", payload: { text: "late final" } }); stream[2](); });
    await act(async () => vi.advanceTimersByTimeAsync(9000));
    expect(api.fetchChatTurn).toHaveBeenCalledTimes(polls); expect(api.stopChatReply).not.toHaveBeenCalled(); expect(host.textContent).toBe("");
  });
  it("discards an old poll's pending history after switching owners", async () => {
    api.fetchChatTurn.mockResolvedValue(turn()); await mount();
    const pending = deferred<DbChatMessage[]>();
    api.fetchChatTurn.mockResolvedValue(null); api.fetchChatMessages.mockReturnValueOnce(pending.promise);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    await changeThread("session-b");
    await act(async () => pending.resolve([row("late", "old poll history")]));
    expect(host.textContent).not.toContain("old poll history"); expect(adapter.replying).toBe(false); expect(api.stopChatReply).not.toHaveBeenCalled();
  });
  it("keeps staging while followed history is pending, then returns the queue", async () => {
    api.fetchChatTurn.mockResolvedValue(turn()); await mount();
    const pending = deferred<DbChatMessage[]>(); api.fetchChatMessages.mockReturnValueOnce(pending.promise); api.fetchChatTurn.mockResolvedValue(null);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    expect(adapter.replying).toBe(true); stage();
    await act(async () => pending.resolve([row("reply", "finished")]));
    expect(input().value).toBe("queued"); expect(adapter.replying).toBe(false); expect(api.sendChat).not.toHaveBeenCalled();
  });
  it("re-reads the current turn capability until its runtime can interrupt", async () => {
    await mount();
    api.fetchChatTurn.mockImplementation(async () => turn(api.sendChat.mock.calls[0][2], false));
    await send("first"); expect(adapter.canStop).toBe(false);
    api.fetchChatTurn.mockImplementation(async () => turn(api.sendChat.mock.calls[0][2], true));
    await act(async () => vi.advanceTimersByTimeAsync(3000)); expect(adapter.canStop).toBe(true);
  });
  it("stages with the real composer and uses typed /stop without sending it", async () => {
    await mount();
    const type = (text: string) => act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input(), text);
      input().dispatchEvent(new Event("input", { bubbles: true }));
    });
    const enter = () => act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })));
    type("first"); enter(); await flush(); expect(input().value).toBe("");
    type("queued"); enter(); expect(adapter.staged).toEqual(["queued"]); expect(api.sendChat).toHaveBeenCalledOnce();
    type("/stop"); enter(); await flush();
    expect(api.stopChatReply).toHaveBeenCalledWith(api.sendChat.mock.calls[0][2]); expect(api.sendChat).toHaveBeenCalledOnce();
  });
  it("works with blocked local and session storage", async () => {
    for (const method of ["getItem", "setItem", "removeItem"] as const) vi.spyOn(Storage.prototype, method).mockImplementation(() => { throw new Error("blocked"); });
    await mount(); await send("first"); stage(); await event("answer.final", { text: "failed", outcome: "failed" });
    expect(input().value).toBe("queued"); expect(api.sendChat).toHaveBeenCalledOnce();
  });

  describe("per-message steer", () => {
    const type = (text: string) => act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input(), text);
      input().dispatchEvent(new Event("input", { bubbles: true }));
    });
    const steerBtn = () =>
      [...host.querySelectorAll("button")].find(b => b.textContent === "立即并入") as HTMLButtonElement | undefined;

    it("shows Chinese hints (and Mac ⌘+Enter), >=44px 立即并入 button, joins staged+draft, keeps A stream & Stop targeting A", async () => {
      const closeA = vi.fn();
      const closeS = vi.fn();
      let streamCount = 0;
      api.streamChatReply.mockImplementation(() => (++streamCount === 1 ? closeA : closeS));
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      await mount();
      await send("turn A");
      const idA = api.sendChat.mock.calls[0][2];
      expect(adapter.canSteer).toBe(true);
      expect(input().placeholder).toMatch(/^正在回复… Enter 排队，(Ctrl|⌘)\+Enter 立即并入，Esc 停止$/);
      const btn = steerBtn()!;
      expect(btn).toBeTruthy();
      expect(btn.className).toContain("h-11");
      expect(btn.className).toContain("min-w-11");
      expect(btn.getAttribute("aria-label")).toMatch(/^立即并入（(Ctrl|⌘)\+Enter）$/);

      stage();
      type("second part");
      act(() => btn.click());
      await flush();

      expect(closeA).not.toHaveBeenCalled();
      expect(api.sendChat).toHaveBeenCalledTimes(2);
      expect(api.sendChat.mock.calls[1][0]).toBe("queued\n\nsecond part");
      expect(api.sendChat.mock.calls[1][4]).toMatchObject({ delivery: "steer" });
      expect(adapter.staged).toEqual([]);
      expect(input().value).toBe("");

      const idS = api.sendChat.mock.calls[1][2];
      const rowS = () => host.querySelector(`[data-message-id="${idS}"]`);
      expect(rowS()?.getAttribute("data-steer-state")).toBe("merging");
      expect(rowS()?.textContent).toContain("并入中…");

      // Stop still targets A, never S.
      await act(async () => adapter.onStop?.());
      expect(api.stopChatReply).toHaveBeenCalledWith(idA);

      // Steer merged -> 已并入本轮; A gets merged answer; S gets its final.
      act(() => api.streamChatReply.mock.calls[1][1]({ kind: "agent.phase", payload: { label: "已并入当前回复", steer: "merged" } }));
      await flush();
      expect(rowS()?.getAttribute("data-steer-state")).toBe("merged");
      expect(rowS()?.textContent).toContain("已并入本轮");

      act(() => {
        api.streamChatReply.mock.calls[0][1]({ kind: "answer.final", payload: { text: "合并后的回答", outcome: "answered" } });
        api.streamChatReply.mock.calls[1][1]({ kind: "answer.final", payload: { text: "（已并入上一条的回复）", outcome: "answered" } });
        api.streamChatReply.mock.calls[1][2]();
      });
      await flush();
      expect(host.textContent).toContain("合并后的回答");
      expect(rowS()?.textContent).toContain("已并入本轮");
    });

    it("polls can_steer even when stop_enabled is false, and renders 排队中 / 重启断流 / 已停止 states", async () => {
      api.fetchChatSettings.mockResolvedValue({ stop_enabled: false });
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      await mount();
      await send("turn A");
      expect(adapter.canSteer).toBe(true);
      expect(input().placeholder).toMatch(/^正在回复… Enter 排队，(Ctrl|⌘)\+Enter 立即并入$/);

      // 1) Queued steer then answered on its own turn
      type("queued steer");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();
      const idQ = api.sendChat.mock.calls[1][2];
      act(() => api.streamChatReply.mock.calls[1][1]({ kind: "agent.phase", payload: { label: "排队", steer: "queued" } }));
      await flush();
      expect(host.querySelector(`[data-message-id="${idQ}"]`)?.textContent).toContain("排队中");
      act(() => {
        api.streamChatReply.mock.calls[1][1]({ kind: "answer.delta", payload: { text: "单独回答" } });
        api.streamChatReply.mock.calls[1][1]({ kind: "answer.final", payload: { text: "单独回答", outcome: "answered" } });
        api.streamChatReply.mock.calls[1][2]();
      });
      await flush();
      expect(host.textContent).toContain("单独回答");
      expect(host.querySelector(`[data-message-id="${idQ}"]`)?.getAttribute("data-steer-state")).toBeNull();

      // 2) Restart case: S stream disconnects without answer.final
      type("lost steer");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", metaKey: true, bubbles: true, cancelable: true })));
      await flush();
      const idD = api.sendChat.mock.calls[2][2];
      act(() => api.streamChatReply.mock.calls[2][1]({ kind: "agent.phase", payload: { label: "已并入当前回复", steer: "merged" } }));
      act(() => api.streamChatReply.mock.calls[2][2]());
      await flush();
      expect(host.querySelector(`[data-message-id="${idD}"]`)?.getAttribute("data-steer-state")).toBe("disconnected");
      expect(host.querySelector(`[data-message-id="${idD}"]`)?.textContent).toContain("连接中断，未确认是否回答；没看到回答请重发");

      // 3) Stopped case: A stopped -> merged steer receives stopped outcome
      type("stopped steer");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();
      const idSt = api.sendChat.mock.calls[3][2];
      act(() => {
        api.streamChatReply.mock.calls[3][1]({ kind: "agent.phase", payload: { label: "已并入当前回复", steer: "merged" } });
        api.streamChatReply.mock.calls[3][1]({ kind: "answer.final", payload: { text: "", outcome: "stopped" } });
        api.streamChatReply.mock.calls[3][2]();
      });
      await flush();
      expect(host.querySelector(`[data-message-id="${idSt}:reply"]`)?.textContent).toContain("已停止");
    });

    it("falls back to priority-front queue at index 0 with localized notice when can_steer is false", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, false) : null;
      });
      await mount();
      await send("turn A");
      expect(adapter.canSteer).toBe(false);
      expect(input().placeholder).toBe("正在回复… 按 Enter 加入队列，Esc 停止");
      expect(steerBtn()).toBeUndefined();

      stage();
      type("优先插队消息");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();
      expect(api.sendChat).toHaveBeenCalledOnce();
      expect(input().value).toBe("");
      expect(adapter.staged).toEqual(["优先插队消息", "queued"]);
      expect(host.textContent).toContain("当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送");
    });

    it("prioritizes draft to index 0 and shows fallback notice on 409 mid_turn_input_off", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      api.sendChat
        .mockResolvedValueOnce({ correlation_id: "corr-A" })
        .mockRejectedValueOnce(new V1Error(409, "mid_turn_input_off", "off"));
      await mount();
      await send("turn A");
      stage();
      type("未发草稿");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();

      expect(adapter.staged).toEqual(["未发草稿", "queued"]);
      expect(input().value).toBe("");
      expect(host.textContent).toContain("当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送");
      expect(steerBtn()).toBeUndefined();
    });

    it("enables live delivery=steer for custom specialist Manager sessions", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      function FleetHarness() {
        adapter = useWorkManagerConversation({ managerId: "manager-ops", sessionId: "session-custom-7" });
        return <WorkConversation {...adapter} />;
      }
      await act(async () => { root.render(<FleetHarness />); });
      await flush();
      await send("ops turn A");
      expect(adapter.canSteer).toBe(true);

      type("ops steer");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();

      expect(api.sendChat).toHaveBeenCalledTimes(2);
      expect(api.sendChat.mock.calls[1][1]).toBe("session-custom-7");
      expect(api.sendChat.mock.calls[1][3]).toEqual({ kind: "manager", id: "manager-ops" });
      expect(api.sendChat.mock.calls[1][4]).toMatchObject({ delivery: "steer" });
    });

    it("applies can_stop and can_steer immediately from turn.started SSE without waiting for poll", async () => {
      api.fetchChatTurn.mockReturnValue(new Promise(() => {}));
      await mount();
      await send("turn A");
      expect(adapter.canSteer).toBe(false);
      act(() => {
        api.streamChatReply.mock.calls[0][1]({
          kind: "turn.started",
          payload: { can_stop: true, can_steer: true },
        });
      });
      await flush();
      expect(adapter.canSteer).toBe(true);
      expect(adapter.canStop).toBe(true);
      act(() => {
        api.streamChatReply.mock.calls[0][1]({
          kind: "turn.started",
          payload: { can_stop: false, can_steer: false },
        });
      });
      await flush();
      expect(adapter.canSteer).toBe(false);
      expect(adapter.canStop).toBe(false);
    });

    it("shows ⌘+Enter on macOS and Ctrl+Enter elsewhere in Chinese Work placeholders and button aria-label", async () => {
      const spy = vi.spyOn(window.navigator, "platform", "get");
      try {
        spy.mockReturnValue("MacIntel");
        api.fetchChatTurn.mockImplementation(async () => {
          const first = api.sendChat.mock.calls[0];
          return first ? turn(first[2], true, true) : null;
        });
        await mount();
        await send("turn A");
        expect(input().placeholder).toBe("正在回复… Enter 排队，⌘+Enter 立即并入，Esc 停止");
        expect(steerBtn()?.getAttribute("aria-label")).toBe("立即并入（⌘+Enter）");

        spy.mockReturnValue("Win32");
        act(() => adapter.onDraft("x"));
        expect(input().placeholder).toBe("正在回复… Enter 排队，Ctrl+Enter 立即并入，Esc 停止");
        expect(steerBtn()?.getAttribute("aria-label")).toBe("立即并入（Ctrl+Enter）");
      } finally {
        spy.mockRestore();
      }
    });

    it("cancels in-flight steer stream on thread switch without stopping the server", async () => {
      const closeS = vi.fn();
      let calls = 0;
      api.streamChatReply.mockImplementation(() => (++calls === 1 ? vi.fn() : closeS));
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      await mount();
      await send("turn A");
      type("in flight");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();
      await changeThread("session-b");
      expect(closeS).toHaveBeenCalledOnce();
      expect(api.stopChatReply).not.toHaveBeenCalled();
    });

    it("clears 并入中… when steer runs directly as its own turn without a steer phase event", async () => {
      api.fetchChatTurn.mockImplementation(async () => {
        const first = api.sendChat.mock.calls[0];
        return first ? turn(first[2], true, true) : null;
      });
      await mount();
      await send("turn A");
      type("晚到的 steer");
      act(() => input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true })));
      await flush();
      const idS = api.sendChat.mock.calls[1][2];
      expect(host.querySelector(`[data-message-id="${idS}"]`)?.getAttribute("data-steer-state")).toBe("merging");
      act(() => {
        api.streamChatReply.mock.calls[1][1]({ kind: "answer.delta", payload: { text: "直接回答" } });
        api.streamChatReply.mock.calls[1][1]({ kind: "answer.final", payload: { text: "直接回答", outcome: "answered" } });
        api.streamChatReply.mock.calls[1][2]();
      });
      await flush();
      expect(host.textContent).toContain("直接回答");
      expect(host.querySelector(`[data-message-id="${idS}"]`)?.getAttribute("data-steer-state")).toBeNull();
    });
  });
});
