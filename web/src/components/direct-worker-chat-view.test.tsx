// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DirectWorkerChatView } from "@/components/direct-worker-chat-view";
import { sendDirectWorkerChat } from "@/lib/specialists-api";
import { streamChatReply, type SSEEvent } from "@/lib/api";

vi.mock("@/lib/specialists-api", async (original) => ({
  ...(await original<typeof import("@/lib/specialists-api")>()),
  sendDirectWorkerChat: vi.fn(),
  getSpecialist: vi.fn(),
  closeDirectWorkerChat: vi.fn(),
}));

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  streamChatReply: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function setNativeTextareaValue(el: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("DirectWorkerChatView", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("reuses a stable message_id when retrying a failed send", async () => {
    vi.mocked(sendDirectWorkerChat)
      .mockRejectedValueOnce(new Error("network drop"))
      .mockResolvedValueOnce({ correlation_id: "corr-1" } as never);
    vi.mocked(streamChatReply).mockImplementation((_cid, onEvent, onDone) => {
      onEvent({ kind: "answer.final", payload: { text: "Recovered answer" } });
      onDone?.();
      return () => {};
    });

    await act(async () => {
      root.render(<DirectWorkerChatView dispatchId="disp-1" workerLabel="Worker 1" />);
    });

    const input = container.querySelector<HTMLTextAreaElement>("textarea")!;
    const sendBtn = container.querySelector<HTMLButtonElement>('[data-direct-chat-steer=""]')!;

    await act(async () => {
      setNativeTextareaValue(input, "Check the failing migration");
    });
    await act(async () => {
      sendBtn.click();
    });

    expect(sendDirectWorkerChat).toHaveBeenCalledTimes(1);
    const firstMsgId = vi.mocked(sendDirectWorkerChat).mock.calls[0][0].messageId;
    expect(typeof firstMsgId).toBe("string");
    expect(firstMsgId!.length).toBeGreaterThan(0);
    // Draft is restored on failure so operator can retry immediately
    expect(input.value).toBe("Check the failing migration");

    await act(async () => {
      sendBtn.click();
    });
    expect(sendDirectWorkerChat).toHaveBeenCalledTimes(2);
    expect(vi.mocked(sendDirectWorkerChat).mock.calls[1][0].messageId).toBe(firstMsgId);
  });

  it("surfaces an error alert when reply stream ends with EOF before a terminal event", async () => {
    vi.mocked(sendDirectWorkerChat).mockResolvedValueOnce({ correlation_id: "corr-eof" } as never);
    vi.mocked(streamChatReply).mockImplementation((_cid, onEvent, onDone) => {
      onEvent({ kind: "answer.delta", payload: { text: "Partial response..." } });
      // Natural EOF without answer.final
      onDone?.();
      return () => {};
    });

    await act(async () => {
      root.render(<DirectWorkerChatView dispatchId="disp-2" workerLabel="Worker 2" />);
    });

    const input = container.querySelector<HTMLTextAreaElement>("textarea")!;
    const sendBtn = container.querySelector<HTMLButtonElement>('[data-direct-chat-steer=""]')!;

    await act(async () => {
      setNativeTextareaValue(input, "Run full audit");
    });
    await act(async () => {
      sendBtn.click();
    });

    const alert = container.querySelector('[role="alert"]');
    expect(alert).not.toBeNull();
    expect(alert?.textContent).toMatch(/意外中断|before final confirmation/i);
  });

  it("surfaces a persistence warning when final reply reports persisted=false", async () => {
    vi.mocked(sendDirectWorkerChat).mockResolvedValueOnce({ correlation_id: "corr-unsaved" } as never);
    vi.mocked(streamChatReply).mockImplementation((_cid, onEvent: (ev: SSEEvent) => void, onDone) => {
      onEvent({
        kind: "answer.final",
        payload: { text: "Answer text", persisted: false },
      });
      onDone?.();
      return () => {};
    });

    await act(async () => {
      root.render(<DirectWorkerChatView dispatchId="disp-3" workerLabel="Worker 3" />);
    });

    const input = container.querySelector<HTMLTextAreaElement>("textarea")!;
    const sendBtn = container.querySelector<HTMLButtonElement>('[data-direct-chat-steer=""]')!;

    await act(async () => {
      setNativeTextareaValue(input, "Summarize findings");
    });
    await act(async () => {
      sendBtn.click();
    });

    const alert = container.querySelector('[role="alert"]');
    expect(alert).not.toBeNull();
    expect(alert?.textContent).toMatch(/持久化保存失败|failed to persist/i);
  });
});
