// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { digitalEmployeeDisplayName, WorkAgentSessions } from "@/components/work-agent-sessions";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  window.localStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("WorkAgentSessions", () => {
  it("retires default 管家 label to 数字员工 while preserving explicit custom names", () => {
    expect(digitalEmployeeDisplayName(undefined)).toBe("数字员工");
    expect(digitalEmployeeDisplayName("")).toBe("数字员工");
    expect(digitalEmployeeDisplayName("管家")).toBe("数字员工");
    expect(digitalEmployeeDisplayName("Manager")).toBe("数字员工");
    expect(digitalEmployeeDisplayName("Manager (管家)")).toBe("数字员工");
    expect(digitalEmployeeDisplayName("研发搭档")).toBe("研发搭档");
  });

  it("shows one unified 会话 list without 其他数字员工, creates sessions via icon-only +, and restores archived sessions", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            max_enabled: 4,
            managers: [
              { id: "manager", name: "管家", enabled: true, state: { running: true, busy: false, healthy: true, sync: "ok" } },
              { id: "manager-ops", name: "运维助手", enabled: true, state: { running: true, busy: true, healthy: true, sync: "ok" } },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        return Response.json({
          status: "ok",
          result: {
            sessions: [
              {
                session_id: "op-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                client: null,
                channel: "web",
                message_count: 6,
                first_message_at: "2026-12-14T08:00:00Z",
                last_message_at: "2026-12-14T09:00:00Z",
                last_role: "user",
                last_content: "帮我检查昨天的构建",
              },
              {
                session_id: "lark:oc_unified_1",
                client: null,
                channel: "lark",
                message_count: 14,
                first_message_at: "2026-12-14T10:00:00Z",
                last_message_at: "2026-12-14T12:00:00Z",
                last_role: "assistant",
                last_content: "告警已自动止损并生成复盘",
              },
            ],
          },
        });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({
          status: "ok",
          result: {
            sessions: [
              {
                key: "operator:web:op-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                kind: "operator",
                name: "发布排障",
                session_id: "op-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                state: "archived",
                resident: false,
                last_active_at: "2026-12-14T09:00:00Z",
              },
            ],
          },
        });
      }
      if (String(url).includes("/manager_sessions/create")) {
        return Response.json({
          status: "ok",
          result: { session_id: "op-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", name: body.name, state: "active" },
        });
      }
      if (String(url).includes("/manager_sessions/restore")) {
        return Response.json({
          status: "ok",
          result: { session_id: body.session_id, state: "active" },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onOpenManager = vi.fn();
    const onSelectSession = vi.fn();

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager" }}
          onOpenManager={onOpenManager}
          onSelectSession={onSelectSession}
        />,
      );
    });
    await settle();

    // Multi-manager roster is retired; unified 会话 section is rendered.
    expect(host.querySelector('[aria-label="其他数字员工"]')).toBeNull();
    expect(host.textContent).not.toContain("运维助手");
    expect(host.textContent).not.toContain("管家");
    expect(host.querySelector('section[aria-label="会话"]')).not.toBeNull();

    // Named operator session with archived badge and unified Lark session appear together.
    expect(host.textContent).toContain("发布排障");
    expect(host.textContent).toContain("已归档");
    expect(host.textContent).toContain("告警已自动止损并生成复盘");
    expect(host.textContent).toContain("飞书");

    // Restore archived session works.
    const restoreBtn = host.querySelector<HTMLButtonElement>('button[aria-label="恢复会话 发布排障"]')!;
    await act(async () => { restoreBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/manager_sessions/restore"))).toBe(true);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "op-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");

    // Icon-only `+` button creates a new session and selects it immediately.
    const createBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建会话"]')!;
    expect(createBtn.getAttribute("title")).toBe("新建会话 (N)");
    expect(createBtn.textContent?.trim()).toBe("");
    await act(async () => { createBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/manager_sessions/create"))).toBe(true);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "op-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");

    // Selecting a Lark session in the unified list selects it on manager.
    const larkSessionBtn = host.querySelector<HTMLButtonElement>('button[data-session-id="lark:oc_unified_1"]')!;
    await act(async () => { larkSessionBtn.click(); });
    await settle();
    expect(onSelectSession).toHaveBeenCalledWith("manager", "lark:oc_unified_1");
  });

  it("shows 数字员工 primary link when no sessions exist yet", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: {} })));
    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager" }}
          onOpenManager={vi.fn()}
          onSelectSession={vi.fn()}
        />,
      );
    });
    await settle();
    const link = host.querySelector<HTMLAnchorElement>('a[href="#work/manager"]')!;
    expect(link).not.toBeNull();
    expect(link.textContent?.trim()).toBe("数字员工");
  });

  it("aggregates non-empty legacy scenario sessions with subtle badge, routes clicks to originManagerId, and creates new sessions on unified manager", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            max_enabled: 8,
            managers: [
              { id: "manager", name: "Manager (管家)", enabled: true, state: { running: true, busy: false, healthy: true, sync: "ok" } },
              { id: "manager-ops", name: "运维助手", enabled: false, state: { running: false, busy: false, healthy: true, sync: "ok" } },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        if (body.manager === "manager-ops") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  session_id: "legacy-ops-1",
                  client: null,
                  channel: "web",
                  message_count: 5,
                  first_message_at: "2026-12-14T07:00:00Z",
                  last_message_at: "2026-12-14T11:30:00Z",
                  last_role: "assistant",
                  last_content: "历史告警复盘记录",
                },
                {
                  session_id: "legacy-ops-empty",
                  client: null,
                  channel: "web",
                  message_count: 0,
                  first_message_at: "2026-12-14T06:00:00Z",
                  last_message_at: "2026-12-14T06:00:00Z",
                  last_role: "user",
                  last_content: "应被过滤的空会话",
                },
              ],
            },
          });
        }
        return Response.json({
          status: "ok",
          result: {
            sessions: [
              {
                session_id: "unified-1",
                client: null,
                channel: "web",
                message_count: 3,
                first_message_at: "2026-12-14T12:00:00Z",
                last_message_at: "2026-12-14T12:00:00Z",
                last_role: "user",
                last_content: "主数字员工会话",
              },
            ],
          },
        });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/manager_sessions/create")) {
        return Response.json({
          status: "ok",
          result: { session_id: "op-new-unified", name: body.name, state: "active" },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onOpenManager = vi.fn();
    const onSelectSession = vi.fn();

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager", managerId: "manager-ops", sessionId: "legacy-ops-1" }}
          onOpenManager={onOpenManager}
          onSelectSession={onSelectSession}
        />,
      );
    });
    await settle();

    // Non-empty legacy scenario session is shown with subtle scenario label badge; empty one is excluded.
    const legacyBtn = host.querySelector<HTMLButtonElement>('button[data-session-id="legacy-ops-1"]')!;
    expect(legacyBtn).not.toBeNull();
    expect(legacyBtn.getAttribute("data-origin-manager-id")).toBe("manager-ops");
    expect(legacyBtn.getAttribute("aria-current")).toBe("true");
    expect(legacyBtn.querySelector("[data-legacy-scenario-badge]")?.textContent).toBe("运维助手");
    expect(host.querySelector('button[data-session-id="legacy-ops-empty"]')).toBeNull();

    // Clicking legacy session routes to onSelectSession(originManagerId, sessionId).
    await act(async () => { legacyBtn.click(); });
    await settle();
    expect(onSelectSession).toHaveBeenCalledWith("manager-ops", "legacy-ops-1");

    // Clicking + ALWAYS creates a fresh session on unified "manager", even when viewing a legacy scenario session.
    const createBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建会话"]')!;
    await act(async () => { createBtn.click(); });
    await settle();
    expect(onSelectSession).toHaveBeenLastCalledWith("manager", "op-new-unified");
    const createCall = calls.find((c) => c.url.includes("/manager_sessions/create"));
    expect(createCall).toBeDefined();
    expect(createCall?.body.manager_id).toBeUndefined();
  });
});
