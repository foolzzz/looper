// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { OperatorSessionSwitcher } from "@/components/operator-session-switcher";
import { callV1, V1Error } from "@/lib/v1";

vi.mock("@/lib/v1", async (original) => ({
  ...await original<typeof import("@/lib/v1")>(),
  callV1: vi.fn(),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// The two list responses the contract pins (section 6), with only the fields the switcher reads.
const LIST_EMPTY = {
  routing_enabled: false,
  group_turns_isolated: false,
  group_isolation_reason: null,
  sessions: [
    { key: "main", kind: "main", name: "主会话", resident: true, last_active_at: "2026-12-08T17:02:11+00:00",
      context_tokens: null, cost_usd: 1.42, scope: null, retired: false },
  ],
};
const ACTIVE_A = {
  key: "operator:web:op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d", kind: "operator", name: "发布排查", resident: true,
  last_active_at: "2026-12-08T16:55:40+00:00", context_tokens: null, cost_usd: 0.31, scope: null, retired: false,
  session_id: "op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d", state: "active", profile_id: "p-sonnet",
  created_at: "2026-12-08T15:10:00+00:00", name_updated_at: null, archived_at: null,
};
const ACTIVE_B = {
  key: "operator:web:op-9a8b7c6d5e4f40312a1b2c3d4e5f6a7b", kind: "operator", name: "Weekly notes", resident: false,
  last_active_at: null, context_tokens: null, cost_usd: null, scope: null, retired: false,
  session_id: "op-9a8b7c6d5e4f40312a1b2c3d4e5f6a7b", state: "active", profile_id: null,
  created_at: "2026-12-08T16:58:03+00:00", name_updated_at: "2026-12-08T17:00:12+00:00", archived_at: null,
};
const ARCHIVED = {
  key: "operator:web:op-0c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5", kind: "operator", name: "旧方案", resident: false,
  last_active_at: "2026-12-05T09:30:00+00:00", context_tokens: null, cost_usd: 0.08, scope: null, retired: false,
  session_id: "op-0c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5", state: "archived", profile_id: null,
  created_at: "2026-12-04T08:00:00+00:00", name_updated_at: null, archived_at: "2026-12-06T10:00:00+00:00",
};
const LIST_WITH_SESSIONS = {
  routing_enabled: false,
  group_turns_isolated: false,
  group_isolation_reason: null,
  sessions: [LIST_EMPTY.sessions[0], ACTIVE_A, ACTIVE_B, ARCHIVED,
    { key: "group:lark-bot-1:oc_example01", kind: "group", name: "示例群", resident: false,
      last_active_at: "2026-12-07T12:00:00+00:00", context_tokens: null, cost_usd: 0.02, scope: null, retired: false }],
};
const SESSION_VIEW = {
  session: { active: false, runtime: null, profile_id: null }, selected: null,
  effective: { profile: null, source: "session" }, problem: null, follow_settings: null,
  choices: [{ number: 1, profile_id: "p-sonnet", name: "Sonnet", runtime: "claude-code", provider: "Anthropic",
    model: "sonnet", effect: "new_session", problem: null }],
};

describe("Operator session switcher", () => {
  let container: HTMLDivElement;
  let root: Root;
  let onSelect: Mock<(sessionId: string | null) => void>;

  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(callV1).mockImplementation((path: string) => {
      if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
      if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
      return Promise.reject(new Error(`unexpected call ${path}`));
    });
    onSelect = vi.fn<(sessionId: string | null) => void>();
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  const mount = async (operatorThreadId: string | null = null) => {
    act(() => { root.render(<OperatorSessionSwitcher operatorThreadId={operatorThreadId} onSelect={onSelect} />); });
    await flush();
  };
  const open = async () => {
    const trigger = container.querySelector("button[aria-haspopup='dialog']") as HTMLButtonElement;
    await act(async () => trigger.click());
    await flush();
  };
  const buttons = () => Array.from(container.querySelectorAll("button"));
  const byLabel = (label: string) => buttons().find((b) => b.getAttribute("aria-label") === label);
  const byText = (text: string) => buttons().find((b) => b.textContent?.includes(text));
  const callsTo = (path: string) =>
    vi.mocked(callV1).mock.calls.filter((call) => call[0] === path).map((call) => call[1]);

  it("lists main and active sessions first, with archived rows behind the toggle", async () => {
    await mount();
    await open();
    const text = container.textContent!;
    expect(text).toContain("Main session");
    expect(text).toContain("发布排查");
    expect(text).toContain("Weekly notes");
    expect(text).not.toContain("旧方案");
    expect(text).not.toContain("示例群");
    await act(async () => (byText("Show archived (1)") as HTMLButtonElement).click());
    expect(container.textContent).toContain("旧方案");
    // Active sessions are rendered before the archived section.
    const all = container.textContent!;
    expect(all.indexOf("Weekly notes")).toBeLessThan(all.indexOf("旧方案"));
  });

  it("shows only main before any operator session exists", async () => {
    vi.mocked(callV1).mockResolvedValue(LIST_EMPTY);
    await mount();
    await open();
    expect(container.textContent).toContain("Main session");
    expect(container.textContent).toContain("No named sessions yet.");
  });

  it("marks the open operator session and switches back to main", async () => {
    await mount(ACTIVE_A.session_id);
    await open();
    const current = container.querySelector("[aria-current='true']")!;
    expect(current.textContent).toContain("发布排查");
    await act(async () => (buttons().find((b) => b.textContent === "Main session") as HTMLButtonElement).click());
    expect(onSelect).toHaveBeenLastCalledWith(null);
  });

  it("selects an active operator session", async () => {
    await mount();
    await open();
    await act(async () => (buttons().find((b) => b.textContent?.includes("Weekly notes")) as HTMLButtonElement).click());
    expect(onSelect).toHaveBeenLastCalledWith(ACTIVE_B.session_id);
  });

  it("creates a session with a name and the selected profile, then selects it", async () => {
    const created = { ...ACTIVE_A, session_id: "op-0123456789abcdef0123456789abcdef", name: "New one", state: "active" };
    vi.mocked(callV1)
      .mockImplementation((path: string) => {
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
        if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
        if (path === "/api/v1/manager_sessions/create") return Promise.resolve(created);
        return Promise.reject(new Error(`unexpected call ${path}`));
      });
    await mount();
    await open();
    await act(async () => (buttons().find((b) => b.textContent?.includes("New named session")) as HTMLButtonElement).click());
    const nameInput = container.querySelector("#operator-session-name") as HTMLInputElement;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(nameInput, "New one");
      nameInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      const select = container.querySelector("#operator-session-profile") as HTMLSelectElement;
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!;
      setter.call(select, "p-sonnet");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => (buttons().find((b) => b.textContent === "Create") as HTMLButtonElement).click());
    await flush();
    expect(callsTo("/api/v1/manager_sessions/create")).toEqual([{ name: "New one", profile_id: "p-sonnet" }]);
    expect(onSelect).toHaveBeenLastCalledWith("op-0123456789abcdef0123456789abcdef");
    expect(container.querySelector("[role=dialog]")).toBeNull();
  });

  it("creates with Follow Settings as a null profile id", async () => {
    const created = { ...ACTIVE_B, session_id: "op-abcdef0123456789abcdef0123456789", name: "No profile" };
    vi.mocked(callV1)
      .mockImplementation((path: string) => {
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
        if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
        if (path === "/api/v1/manager_sessions/create") return Promise.resolve(created);
        return Promise.reject(new Error(`unexpected call ${path}`));
      });
    await mount();
    await open();
    await act(async () => (buttons().find((b) => b.textContent?.includes("New named session")) as HTMLButtonElement).click());
    const nameInput = container.querySelector("#operator-session-name") as HTMLInputElement;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(nameInput, "No profile");
      nameInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => (buttons().find((b) => b.textContent === "Create") as HTMLButtonElement).click());
    await flush();
    expect(callsTo("/api/v1/manager_sessions/create")).toEqual([{ name: "No profile", profile_id: null }]);
  });

  it("renames a session inline", async () => {
    vi.mocked(callV1)
      .mockImplementation((path: string) => {
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
        if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
        if (path === "/api/v1/manager_sessions/rename") {
          return Promise.resolve({ ...ACTIVE_A, name: "发布排查 v2", previous_name: "发布排查" });
        }
        return Promise.reject(new Error(`unexpected call ${path}`));
      });
    await mount();
    await open();
    await act(async () => (byLabel("Rename 发布排查") as HTMLButtonElement).click());
    const input = container.querySelector("input[aria-label='New session name']") as HTMLInputElement;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "发布排查 v2");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
    await flush();
    expect(callsTo("/api/v1/manager_sessions/rename")).toEqual([
      { session_id: ACTIVE_A.session_id, name: "发布排查 v2" },
    ]);
  });

  it("archives an active session and restores an archived one", async () => {
    const archivedList = { ...LIST_WITH_SESSIONS, sessions: [LIST_EMPTY.sessions[0], ACTIVE_B, { ...ACTIVE_A, state: "archived", archived_at: "2026-12-08T18:00:00+00:00" }] };
    const restoredList = LIST_WITH_SESSIONS;
    vi.mocked(callV1)
      .mockImplementationOnce((path: string) => {
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
        if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
        return Promise.reject(new Error(`unexpected call ${path}`));
      })
      .mockImplementationOnce((path: string) => {
        if (path === "/api/v1/manager_sessions/archive") return Promise.resolve({ ...ACTIVE_A, state: "archived" });
        return Promise.reject(new Error(`unexpected call ${path}`));
      })
      .mockImplementationOnce((path: string) => {
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(archivedList);
        return Promise.reject(new Error(`unexpected call ${path}`));
      })
      .mockImplementation((path: string) => {
        if (path === "/api/v1/manager_sessions/restore") return Promise.resolve({ ...ACTIVE_A, state: "active" });
        if (path === "/api/v1/manager_sessions/list") return Promise.resolve(restoredList);
        if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
        return Promise.reject(new Error(`unexpected call ${path}`));
      });
    await mount();
    await open();
    await act(async () => (byLabel("Archive 发布排查") as HTMLButtonElement).click());
    await flush();
    expect(callsTo("/api/v1/manager_sessions/archive")).toEqual([{ session_id: ACTIVE_A.session_id }]);
    // The refreshed list puts it behind the archived toggle, where Restore is offered.
    await act(async () => (byText("Show archived (1)") as HTMLButtonElement).click());
    await act(async () => (byLabel("Restore 发布排查") as HTMLButtonElement).click());
    await flush();
    expect(callsTo("/api/v1/manager_sessions/restore")).toEqual([{ session_id: ACTIVE_A.session_id }]);
  });

  it.each([
    ["name rule", new V1Error(400, "invalid", "the session name is not allowed (name_empty)", { reason: "name_empty" }, "name")],
    ["409 conflict", new V1Error(409, "conflict", "an active session already has this name", { reason: "name_taken" }, "name")],
    ["403 forbidden", new V1Error(403, "forbidden", "this API answers the operator only: on the server's machine run looper dashboard to sign a browser in")],
  ])("shows the server's typed %s message", async (_label, error) => {
    vi.mocked(callV1).mockImplementation((path: string) => {
      if (path === "/api/v1/manager_sessions/list") return Promise.resolve(LIST_WITH_SESSIONS);
      if (path === "/api/v1/manager_session/get") return Promise.resolve(SESSION_VIEW);
      if (path === "/api/v1/manager_sessions/create") return Promise.reject(error);
      return Promise.reject(new Error(`unexpected call ${path}`));
    });
    await mount();
    await open();
    await act(async () => (buttons().find((b) => b.textContent?.includes("New named session")) as HTMLButtonElement).click());
    const nameInput = container.querySelector("#operator-session-name") as HTMLInputElement;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(nameInput, "x");
      nameInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => (buttons().find((b) => b.textContent === "Create") as HTMLButtonElement).click());
    await flush();
    expect(container.querySelector("[role=alert]")!.textContent).toContain(error.message);
  });

  it("moves focus into the popover on open and back to the trigger on Escape", async () => {
    await mount();
    const trigger = container.querySelector("button[aria-haspopup='dialog']") as HTMLButtonElement;
    trigger.focus();
    await open();
    const dialog = container.querySelector("[role=dialog]") as HTMLElement;
    expect(document.activeElement).toBe(dialog);
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(container.querySelector("[role=dialog]")).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("gives the trigger and row controls a 44 px target on touch devices", async () => {
    await mount();
    const trigger = container.querySelector("button[aria-haspopup='dialog']") as HTMLButtonElement;
    expect(trigger.className).toContain("h-11");
    await open();
    for (const label of ["Rename 发布排查", "Archive 发布排查"]) {
      expect(byLabel(label)!.className).toContain("pointer-coarse:h-11 pointer-coarse:w-11");
    }
  });

  it("shows a load failure without dropping the rest of the chat page", async () => {
    vi.mocked(callV1).mockRejectedValueOnce(new V1Error(503, "unavailable", "the default Manager is not running"));
    await mount();
    await open();
    await flush();
    expect(container.querySelector("[role=alert]")!.textContent).toContain("the default Manager is not running");
  });
});
