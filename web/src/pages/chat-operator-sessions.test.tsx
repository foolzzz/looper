// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPage } from "@/pages/chat";

let initialQuery = "";
function ChatWithQuery() {
  const [query, setQuery] = useState(initialQuery);
  return <ChatPage query={query} onQuery={setQuery} />;
}

const api = vi.hoisted(() => ({
  sendChat: vi.fn(),
  streamChatReply: vi.fn(),
  fetchChatMessages: vi.fn(),
  fetchChatTurn: vi.fn(),
  fetchChatSettings: vi.fn(),
  stopChatReply: vi.fn(),
  fetchChatTargets: vi.fn(),
  fetchChatSessions: vi.fn(),
  fetchChatSession: vi.fn(),
  fetchManagerSession: vi.fn(),
  watchChat: vi.fn((_sid: string, _cb: (m: unknown) => void, _managerId?: string) => () => {}),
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
    saveChatMessage: async () => {},
    watchChat: (sid: string, cb: (m: unknown) => void, managerId?: string) => api.watchChat(sid, cb, managerId),
  };
});

const sessions = vi.hoisted(() => ({ listManagerSessions: vi.fn() }));
vi.mock("@/lib/operator-sessions", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/operator-sessions")>();
  return { ...real, listManagerSessions: sessions.listManagerSessions };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const MANAGER = { kind: "manager", id: "manager", can_send: true };
const SID = "session-default";
const OP_A = "op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d";
const OP_B = "op-9a8b7c6d5e4f40312a1b2c3d4e5f6a7b";
const operatorRow = (id: string, name: string, state: "active" | "archived" = "active") => ({
  key: `operator:web:${id}`, kind: "operator", name, resident: false, last_active_at: null, context_tokens: null,
  cost_usd: null, scope: null, retired: false, session_id: id, state, profile_id: null,
  created_at: "2026-12-08T15:10:00+00:00", name_updated_at: null,
  archived_at: state === "archived" ? "2026-12-08T18:00:00+00:00" : null,
});
const LIST = {
  routing_enabled: false,
  sessions: [
    { key: "main", kind: "main", name: "主会话", resident: true, last_active_at: null, context_tokens: null,
      cost_usd: null, scope: null, retired: false },
    operatorRow(OP_A, "发布排查"),
    operatorRow(OP_B, "Weekly notes"),
  ],
};

describe("chat operator session switching", () => {
  let container: HTMLDivElement;
  let root: Root;

  const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  const input = () => container.querySelector("textarea") as HTMLTextAreaElement;
  const say = async (text: string) => {
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(input(), text);
      input().dispatchEvent(new Event("input", { bubbles: true }));
    });
    act(() => {
      input().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    await flush();
  };
  const buttons = () => Array.from(container.querySelectorAll("button"));
  const click = async (b: HTMLElement | undefined) => {
    expect(b).toBeTruthy();
    act(() => b!.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    await flush();
  };

  beforeEach(() => {
    initialQuery = "";
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("looper-chat-session-id", SID);
    for (const fn of Object.values(api)) fn.mockReset();
    sessions.listManagerSessions.mockReset().mockResolvedValue(LIST);
    api.sendChat.mockResolvedValue({ correlation_id: "reply-correlation" });
    api.streamChatReply.mockImplementation(() => () => {});
    api.fetchChatMessages.mockResolvedValue([]);
    api.fetchChatTurn.mockResolvedValue(null);
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: true });
    api.fetchChatTargets.mockResolvedValue([MANAGER]);
    api.fetchChatSessions.mockResolvedValue([]);
    api.fetchChatSession.mockResolvedValue(null);
    api.fetchManagerSession.mockResolvedValue({
      session: { active: false, runtime: null, profile_id: null }, selected: null,
      effective: { profile: null, source: "session" }, problem: null, choices: [],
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

  async function mount() {
    act(() => { root.render(<ChatWithQuery />); });
    await flush();
  }
  const openSwitcher = async () => {
    await click(buttons().find((b) => b.getAttribute("aria-haspopup") === "dialog"));
  };

  it("sends and reads history on the selected operator session's thread", async () => {
    await mount();
    await openSwitcher();
    await click(buttons().find((b) => b.textContent?.includes("Weekly notes")));
    // The history read follows the selected thread.
    expect(api.fetchChatMessages).toHaveBeenCalledWith(OP_B, expect.anything(), "manager");
    await say("hello in the named session");
    expect(api.sendChat).toHaveBeenLastCalledWith(
      "hello in the named session", OP_B, expect.any(String), { kind: "manager" }, expect.anything());
  });

  it("returns to the main session's thread when main is selected again", async () => {
    await mount();
    await openSwitcher();
    await click(buttons().find((b) => b.textContent?.includes("发布排查")));
    expect(api.fetchChatMessages).toHaveBeenCalledWith(OP_A, expect.anything(), "manager");
    await openSwitcher();
    await click(buttons().find((b) => b.textContent === "Main session"));
    expect(api.fetchChatMessages).toHaveBeenCalledWith(SID, expect.anything(), "manager");
    await say("back on main");
    expect(api.sendChat).toHaveBeenLastCalledWith(
      "back on main", SID, expect.any(String), { kind: "manager" }, expect.anything());
  });

  it("restores the open operator session after a reload", async () => {
    localStorage.setItem("looper-chat-operator-session", OP_A);
    await mount();
    expect(api.fetchChatMessages).toHaveBeenCalledWith(OP_A, expect.anything(), "manager");
    await say("still in the named session");
    expect(api.sendChat).toHaveBeenLastCalledWith(
      "still in the named session", OP_A, expect.any(String), { kind: "manager" }, expect.anything());
  });

  it("opens a linked session instead of the stored selection", async () => {
    initialQuery = `conversation=${OP_B}`;
    localStorage.setItem("looper-chat-operator-session", OP_A);
    api.fetchChatSession.mockResolvedValue({ session_id: OP_B, channel: "web", manager_id: "manager" });
    await mount();
    expect(api.fetchChatMessages).toHaveBeenLastCalledWith(OP_B, expect.anything(), "manager");
    expect(api.fetchManagerSession).toHaveBeenLastCalledWith("manager", undefined, OP_B);
    expect(localStorage.getItem("looper-chat-operator-session")).toBe(OP_B);
    expect(localStorage.getItem("looper-chat-session-id")).toBe(SID);
  });

  it("falls back to the main session, with a notice, when the restored session was archived", async () => {
    localStorage.setItem("looper-chat-operator-session", OP_A);
    sessions.listManagerSessions.mockResolvedValue({
      ...LIST, sessions: [LIST.sessions[0], operatorRow(OP_A, "发布排查", "archived"), LIST.sessions[2]],
    });
    await mount();
    expect(localStorage.getItem("looper-chat-operator-session")).toBeNull();
    expect(container.textContent).toContain("发布排查\" was archived");
    await say("on main again");
    expect(api.sendChat).toHaveBeenLastCalledWith(
      "on main again", SID, expect.any(String), { kind: "manager" }, expect.anything());
  });

  it("keeps the restored session when the list lookup fails", async () => {
    localStorage.setItem("looper-chat-operator-session", OP_A);
    sessions.listManagerSessions.mockRejectedValue(new Error("offline"));
    await mount();
    expect(localStorage.getItem("looper-chat-operator-session")).toBe(OP_A);
  });

  it("names the two actions apart: Reset session resets, New named session creates", async () => {
    await mount();
    expect(buttons().some((b) => b.textContent?.trim() === "Reset session")).toBe(true);
    expect(buttons().some((b) => b.textContent?.trim() === "New session")).toBe(false);
    await openSwitcher();
    expect(buttons().some((b) => b.textContent?.includes("New named session"))).toBe(true);
  });

  it("does not offer the switcher for a scenario Manager", async () => {
    api.fetchChatTargets.mockResolvedValue([
      MANAGER,
      { kind: "manager", id: "manager-review", name: "Code review", can_send: true },
    ]);
    await mount();
    // Open the agent picker and choose the scenario Manager.
    await click(buttons().find((b) => b.querySelector("p.text-sm.font-semibold")));
    await click(buttons().find((b) => b.textContent?.startsWith("Code review")));
    expect(container.querySelector("button[aria-haspopup='dialog']")).toBeNull();
  });
});
