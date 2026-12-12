// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useReplyStream, type ReplyStreamOwner, type ReplyStreamStart } from "@/lib/use-reply-stream";

type Handler = (event: { kind: string; payload: Record<string, unknown> }) => void;

const api = vi.hoisted(() => ({
  sendChat: vi.fn(),
  streamChatReply: vi.fn(),
  stopChatReply: vi.fn(),
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...real,
    ...api,
  };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}

const flush = () => act(async () => {
  if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(1);
  else await new Promise((r) => setTimeout(r, 0));
});

describe("useReplyStream", () => {
  let container: HTMLDivElement;
  let root: Root;
  const owner: { current: ReplyStreamOwner } = { current: { id: "manager", threadId: "thread-a" } };
  const handle: { start: (input: ReplyStreamStart) => () => void; cancel: () => void } = {
    start: () => () => {},
    cancel: () => {},
  };
  let emit: Handler;
  let done: () => void;

  function Probe() {
    const stream = useReplyStream(() => owner.current);
    handle.start = stream.start;
    handle.cancel = stream.cancel;
    return null;
  }

  const base = (over: Partial<ReplyStreamStart> = {}): ReplyStreamStart => ({
    target: { kind: "manager" },
    threadId: "thread-a",
    messageId: "m1",
    text: "hello",
    ownerId: "manager",
    onEvent: () => {},
    onDone: () => {},
    onError: () => {},
    ...over,
  });

  beforeEach(() => {
    owner.current = { id: "manager", threadId: "thread-a" };
    api.sendChat.mockReset();
    api.streamChatReply.mockReset();
    api.stopChatReply.mockReset();
    api.sendChat.mockResolvedValue({ correlation_id: "corr" });
    api.streamChatReply.mockImplementation((_id: string, onEvent: Handler, onDone?: () => void) => {
      emit = onEvent;
      done = onDone ?? (() => {});
      return () => {};
    });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    act(() => root.render(<Probe />));
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
  });

  it("forwards delta, phase, final and terminal events in order; an empty final stays with the caller", async () => {
    const seen: string[] = [];
    let finalSeen = false;
    let content = "";
    handle.start(base({
      onEvent: (event) => {
        seen.push(event.kind);
        if (event.kind === "answer.delta") content += String(event.payload.text ?? "");
        if (event.kind === "agent.phase") seen.push(String(event.payload.label ?? ""));
        if (event.kind === "answer.final") {
          finalSeen = true;
          const finalText = String(event.payload.text ?? "");
          content = finalText || content || "Done.";
        }
      },
      onDone: () => { seen.push(finalSeen ? "done:final" : "done:open"); },
    }));
    await flush();
    act(() => {
      emit({ kind: "answer.delta", payload: { text: "Hi" } });
      emit({ kind: "agent.phase", payload: { label: "Thinking" } });
      emit({ kind: "answer.final", payload: { text: "", outcome: "answered" } });
      emit({ kind: "turn.completed", payload: {} });
      emit({ kind: "turn.failed", payload: {} });
      done();
    });
    expect(seen).toEqual([
      "answer.delta", "agent.phase", "Thinking", "answer.final", "turn.completed", "turn.failed", "done:final",
    ]);
    // The hook forwards the empty final. The caller keeps the streamed text, or "Done." when there is none.
    expect(content).toBe("Hi");

    content = "";
    finalSeen = false;
    handle.start(base({
      messageId: "m2",
      onEvent: (event) => {
        if (event.kind === "answer.final") {
          finalSeen = true;
          const finalText = String(event.payload.text ?? "");
          content = finalText || content || "Done.";
        }
      },
      onDone: () => { seen.push(finalSeen ? "second:final" : "second:open"); },
    }));
    await flush();
    act(() => {
      emit({ kind: "answer.final", payload: { text: "" } });
      done();
    });
    expect(content).toBe("Done.");
    expect(seen).toContain("second:final");
  });

  it("reports a rejected send and a done with no final, and does not stop the reply", async () => {
    const errors: unknown[] = [];
    const seen: string[] = [];
    api.sendChat.mockRejectedValueOnce(new TypeError("offline"));
    handle.start(base({
      onError: (error) => errors.push(error),
      onDone: () => seen.push("done"),
    }));
    await flush();
    expect(errors[0]).toBeInstanceOf(TypeError);
    expect(api.streamChatReply).not.toHaveBeenCalled();
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(seen).toEqual([]);

    api.sendChat.mockResolvedValueOnce({ correlation_id: "open" });
    let finalSeen = false;
    handle.start(base({
      messageId: "m-open",
      onEvent: (event) => { if (event.kind === "answer.final") finalSeen = true; },
      onDone: () => seen.push(finalSeen ? "final" : "open"),
    }));
    await flush();
    act(() => done());
    expect(seen).toEqual(["open"]);
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("drops a resolve or reject that arrives after cancel or unmount, and an abort is not a connection error", async () => {
    const pending = deferred<{ correlation_id: string }>();
    const rejected = deferred<{ correlation_id: string }>();
    api.sendChat.mockReturnValueOnce(pending.promise);
    const errors: unknown[] = [];
    const cancel = handle.start(base({ onError: (error) => errors.push(error) }));
    const signal = api.sendChat.mock.calls[0][4].signal as AbortSignal;
    cancel();
    expect(signal.aborted).toBe(true);
    await act(async () => pending.resolve({ correlation_id: "late" }));
    await flush();
    expect(api.streamChatReply).not.toHaveBeenCalled();
    expect(errors).toEqual([]);

    api.sendChat.mockReturnValueOnce(rejected.promise);
    handle.start(base({ messageId: "m-abort", onError: (error) => errors.push(error) }));
    handle.cancel();
    await act(async () => rejected.reject(new TypeError("Failed to fetch")));
    await flush();
    expect(errors).toEqual([]);
    expect(api.streamChatReply).not.toHaveBeenCalled();
    expect(api.stopChatReply).not.toHaveBeenCalled();

    const hanging = deferred<{ correlation_id: string }>();
    api.sendChat.mockReturnValueOnce(hanging.promise);
    handle.start(base({ messageId: "m-unmount" }));
    const unmountCall = api.sendChat.mock.calls.at(-1);
    act(() => root.unmount());
    expect(unmountCall?.[4].signal.aborted).toBe(true);
    await act(async () => hanging.resolve({ correlation_id: "after-unmount" }));
    await flush();
    expect(api.streamChatReply).not.toHaveBeenCalled();
  });

  it("ignores the previous owner's event, error and done after the next send", async () => {
    const first = deferred<{ correlation_id: string }>();
    const failed = deferred<{ correlation_id: string }>();
    const second = deferred<{ correlation_id: string }>();
    api.sendChat.mockReturnValueOnce(first.promise).mockReturnValueOnce(failed.promise).mockReturnValueOnce(second.promise);
    const seen: string[] = [];
    let eventA: Handler = () => {};
    let doneA = () => {};
    const closeA = vi.fn();
    api.streamChatReply.mockImplementation((id: string, onEvent: Handler, onDone?: () => void) => {
      if (id === "A") {
        eventA = onEvent;
        doneA = onDone ?? (() => {});
        return closeA.mockImplementation(() => onDone?.());
      }
      emit = onEvent;
      done = onDone ?? (() => {});
      return () => {};
    });
    handle.start(base({
      messageId: "a",
      onEvent: () => seen.push("a-event"),
      onDone: () => seen.push("a-done"),
      onError: () => seen.push("a-error"),
    }));
    await act(async () => first.resolve({ correlation_id: "A" }));
    await flush();
    handle.start(base({
      messageId: "b",
      text: "next",
      onEvent: (event) => seen.push(`b:${event.kind}`),
      onDone: () => seen.push("b-done"),
      onError: () => seen.push("b-error"),
    }));
    expect(closeA).toHaveBeenCalledOnce();
    act(() => {
      eventA({ kind: "answer.delta", payload: { text: "stale" } });
      eventA({ kind: "answer.final", payload: { text: "stale" } });
      eventA({ kind: "turn.failed", payload: {} });
      doneA();
    });
    expect(api.sendChat.mock.calls[1][4].signal.aborted).toBe(false);
    // The send that was cancelled before it resolved must not surface on the next one.
    handle.cancel();
    handle.start(base({
      messageId: "c",
      onEvent: () => seen.push("c-event"),
      onDone: () => seen.push("c-done"),
      onError: () => seen.push("c-error"),
    }));
    await act(async () => failed.reject(new Error("old failure")));
    await act(async () => second.resolve({ correlation_id: "C" }));
    await flush();
    act(() => emit({ kind: "answer.delta", payload: { text: "fresh" } }));
    expect(seen).toEqual(["c-event"]);
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("does not let a synchronous final's close cancel the send it just started", async () => {
    const closes: Record<string, ReturnType<typeof vi.fn>> = {};
    api.sendChat.mockImplementation((text: string) => Promise.resolve({ correlation_id: text }));
    api.streamChatReply.mockImplementation((id: string, onEvent: Handler, onDone?: () => void) => {
      const close = vi.fn(() => onDone?.());
      closes[id] = close;
      if (id === "first") onEvent({ kind: "answer.final", payload: { text: "ok", outcome: "answered" } });
      return close;
    });
    const seen: string[] = [];
    handle.start(base({
      text: "first",
      messageId: "m-first",
      onEvent: (event) => {
        seen.push(`first:${event.kind}`);
        if (event.kind !== "answer.final") return;
        handle.start(base({
          text: "second",
          messageId: "m-second",
          onEvent: (next) => seen.push(`second:${next.kind}`),
          onDone: () => seen.push("second-done"),
          onError: () => seen.push("second-error"),
        }));
      },
      onDone: () => seen.push("first-done"),
      onError: () => seen.push("first-error"),
    }));
    await flush();
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    expect(api.sendChat.mock.calls[1][4].signal.aborted).toBe(false);
    expect(closes.first).toHaveBeenCalledOnce();
    expect(closes.second).not.toHaveBeenCalled();
    expect(seen).toEqual(["first:answer.final"]);
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("keeps delivering while the owner is unchanged, and drops events once the live owner differs", async () => {
    const seen: string[] = [];
    handle.start(base({ onEvent: (event) => seen.push(event.kind) }));
    await flush();
    const signal = api.sendChat.mock.calls[0][4].signal as AbortSignal;
    act(() => emit({ kind: "answer.delta", payload: { text: "kept" } }));
    expect(seen).toEqual(["answer.delta"]);
    expect(signal.aborted).toBe(false);

    owner.current = { id: "manager-other", threadId: "thread-a" };
    act(() => {
      emit({ kind: "answer.final", payload: { text: "nope" } });
      done();
    });
    expect(seen).toEqual(["answer.delta"]);
    expect(signal.aborted).toBe(false);
    expect(api.stopChatReply).not.toHaveBeenCalled();

    handle.cancel();
    expect(signal.aborted).toBe(true);
  });
});

