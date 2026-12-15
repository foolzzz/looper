// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkConversation } from "@/components/work-conversation";
import { useWorkManagerConversation } from "@/lib/use-work-manager-conversation";
import { clearWorkConversationMemory } from "@/lib/use-work-conversation-state";
import type { DbChatMessage } from "@/lib/api";

const api = vi.hoisted(() => ({
  fetchChatMessages: vi.fn(),
  fetchChatHistory: vi.fn(),
  fetchChatSettings: vi.fn(),
  fetchChatTurn: vi.fn(),
  sendChat: vi.fn(),
  streamChatReply: vi.fn(),
  watchChat: vi.fn(),
  stopChatReply: vi.fn(),
}));

vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), ...api }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const row = (id: string, content: string, role = "assistant"): DbChatMessage => ({
  message_id: id,
  role,
  content,
  created_at: "2026-12-14T10:00:00Z",
});

let adapter: ReturnType<typeof useWorkManagerConversation>;
function Harness({ managerId, sessionId }: { managerId?: string; sessionId?: string }) {
  adapter = useWorkManagerConversation({ managerId, sessionId });
  return <WorkConversation {...adapter} />;
}

let host: HTMLDivElement;
let root: Root;

const flush = async () => {
  for (let i = 0; i < 4; i += 1) await act(async () => { await Promise.resolve(); });
};

beforeEach(() => {
  vi.resetAllMocks();
  clearWorkConversationMemory();
  localStorage.clear();
  sessionStorage.clear();
  api.fetchChatMessages.mockResolvedValue([]);
  api.fetchChatSettings.mockResolvedValue({ stop_enabled: true });
  api.fetchChatTurn.mockResolvedValue(null);
  api.sendChat.mockResolvedValue({ correlation_id: "corr-1" });
  api.watchChat.mockReturnValue(vi.fn());
  api.streamChatReply.mockReturnValue(vi.fn());
  api.stopChatReply.mockResolvedValue({ state: "stopping" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

describe("useWorkManagerConversation multi-manager & session switching", () => {
  it("loads and sends messages scoped to a non-default manager and explicit sessionId", async () => {
    api.fetchChatMessages.mockResolvedValueOnce([row("m1", "来自运维管家的历史记录")]);
    await act(async () => {
      root.render(<Harness managerId="manager-ops" sessionId="session-ops-1" />);
    });
    await flush();

    expect(api.fetchChatMessages).toHaveBeenCalledWith("session-ops-1", expect.any(AbortSignal), "manager-ops");
    expect(api.watchChat).toHaveBeenCalledWith("session-ops-1", expect.any(Function), "manager-ops");
    expect(host.textContent).toContain("来自运维管家的历史记录");
    expect(adapter.canSteer).toBe(false);

    act(() => adapter.onSend("检查线上告警"));
    await flush();

    expect(api.sendChat).toHaveBeenCalledWith(
      "检查线上告警",
      "session-ops-1",
      expect.any(String),
      { kind: "manager", id: "manager-ops" },
      expect.anything(),
    );

    // Switch to another session of the same manager and verify history reloads cleanly.
    api.fetchChatMessages.mockResolvedValueOnce([row("m2", "第二个会话内容")]);
    await act(async () => {
      root.render(<Harness managerId="manager-ops" sessionId="session-ops-2" />);
    });
    await flush();

    expect(api.fetchChatMessages).toHaveBeenLastCalledWith("session-ops-2", expect.any(AbortSignal), "manager-ops");
    expect(host.textContent).toContain("第二个会话内容");
    expect(host.textContent).not.toContain("来自运维管家的历史记录");
  });
});
