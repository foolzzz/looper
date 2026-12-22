// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  archiveUnifiedSession,
  digitalEmployeeDisplayName,
  fetchUnifiedManagerSessions,
  renameUnifiedSession,
  restoreUnifiedSession,
  WorkAgentSessions,
  type UnifiedManagerSession,
} from "@/components/work-agent-sessions";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 8; i += 1) await act(async () => { await Promise.resolve(); });
}

function setInputValue(input: HTMLInputElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
  descriptor?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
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
  it("normalizes generic default labels to 秘书 while preserving explicit custom names", () => {
    expect(digitalEmployeeDisplayName(undefined)).toBe("秘书");
    expect(digitalEmployeeDisplayName("")).toBe("秘书");
    expect(digitalEmployeeDisplayName("管家")).toBe("秘书");
    expect(digitalEmployeeDisplayName("Manager")).toBe("秘书");
    expect(digitalEmployeeDisplayName("Manager (管家)")).toBe("秘书");
    expect(digitalEmployeeDisplayName("Manager(管家)")).toBe("秘书");
    expect(digitalEmployeeDisplayName("数字员工")).toBe("秘书");
    expect(digitalEmployeeDisplayName("Digital Employee")).toBe("秘书");
    expect(digitalEmployeeDisplayName("前台秘书")).toBe("秘书");
    expect(digitalEmployeeDisplayName("研发搭档")).toBe("研发搭档");
    expect(digitalEmployeeDisplayName("小秘")).toBe("小秘");
  });

  it("separates active and archived sessions into a collapsible drawer, creates sessions via +, and restores archived operator sessions", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    let operatorState: "active" | "archived" = "archived";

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
        if (body.manager === "manager-ops") {
          return Response.json({ status: "ok", result: { sessions: [] } });
        }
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
                title: null,
                state: "active",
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
                title: null,
                state: "active",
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
                state: operatorState,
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
        operatorState = "active";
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

    // Unified 会话 section holds Front-Desk Secretary sessions; active back-office Digital Employees appear underneath.
    expect(host.querySelector('[aria-label="其他数字员工"]')).toBeNull();
    expect(host.textContent).not.toContain("管家");
    const section = host.querySelector('section[aria-label="会话"]')!;
    expect(section).not.toBeNull();
    expect(section.querySelector("button[aria-expanded]")?.textContent).toContain("1");
    expect(section.textContent).not.toContain("运维助手");

    const backOffice = host.querySelector("[data-work-backoffice-employees]")!;
    expect(backOffice).not.toBeNull();
    expect(backOffice.textContent).toContain("Bots");
    expect(backOffice.textContent).toContain("运维助手");

    // Active Lark session is visible in the main list; archived session is tucked into collapsed drawer.
    expect(host.textContent).toContain("告警已自动止损并生成复盘");
    expect(host.textContent).toContain("飞书");
    expect(host.querySelector('[data-archived-sessions-list]')).toBeNull();
    expect(host.textContent).not.toContain("发布排障");

    const drawerToggle = host.querySelector<HTMLButtonElement>('[data-archived-sessions-toggle]')!;
    expect(drawerToggle).not.toBeNull();
    expect(drawerToggle.getAttribute("aria-expanded")).toBe("false");
    expect(drawerToggle.textContent).toContain("已归档 (1)");

    // Expanding archived drawer reveals 发布排障 with rename and restore controls.
    await act(async () => { drawerToggle.click(); });
    await settle();
    expect(drawerToggle.getAttribute("aria-expanded")).toBe("true");
    expect(host.querySelector('[data-archived-sessions-list]')?.textContent).toContain("发布排障");
    expect(host.querySelector('button[aria-label="重命名会话 发布排障"]')).not.toBeNull();

    // Restore archived session works via manager_sessions/restore.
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

  it("shows 秘书 primary link when no sessions exist yet", async () => {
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
    expect(link.textContent?.trim()).toBe("秘书");
    expect(host.querySelector("[data-work-backoffice-employees]")).toBeNull();
  });

  it("renders active back-office Digital Employees, highlights selected employee exclusively, and opens chat on click", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            max_enabled: 6,
            managers: [
              { id: "manager", name: "前台秘书", enabled: true, state: { running: true, busy: false, healthy: true, sync: "ok" } },
              { id: "manager-ops", name: "运维助手", enabled: true, state: { running: true, busy: true, healthy: true, sync: "ok" } },
              { id: "manager-off", name: "已停用员工", enabled: false, state: { running: false, busy: false, healthy: true, sync: "ok" } },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onOpenManager = vi.fn();
    const onBeforeNavigate = vi.fn();

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager", managerId: "manager-ops" }}
          onOpenManager={onOpenManager}
          onBeforeNavigate={onBeforeNavigate}
        />,
      );
    });
    await settle();

    // Only enabled back-office employees render; disabled ones are omitted.
    const backOffice = host.querySelector("[data-work-backoffice-employees]")!;
    expect(backOffice).not.toBeNull();
    expect(backOffice.querySelector('[data-backoffice-employee-id="manager-off"]')).toBeNull();

    const opsBtn = backOffice.querySelector<HTMLButtonElement>('[data-backoffice-employee-id="manager-ops"]')!;
    expect(opsBtn).not.toBeNull();
    expect(opsBtn.textContent).toContain("运维助手");
    expect(opsBtn.getAttribute("aria-current")).toBe("page");
    expect(opsBtn.querySelector('[aria-label="处理中"]')).not.toBeNull();

    // Front-Desk Secretary fallback link is NOT marked active when a back-office employee is selected.
    const primaryLink = host.querySelector<HTMLAnchorElement>('a[href="#work/manager"]')!;
    expect(primaryLink.getAttribute("aria-current")).toBeNull();

    await act(async () => { opsBtn.click(); });
    expect(onBeforeNavigate).toHaveBeenCalledTimes(1);
    expect(onOpenManager).toHaveBeenCalledWith("manager-ops");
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
                  title: "自定义运维标题",
                  state: "active",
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

    // Non-empty legacy scenario session uses custom title & subtle scenario label badge; empty one is excluded.
    const legacyBtn = host.querySelector<HTMLButtonElement>('button[data-session-id="legacy-ops-1"]')!;
    expect(legacyBtn).not.toBeNull();
    expect(legacyBtn.textContent).toContain("自定义运维标题");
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

  it("routes rename/archive/restore helpers to manager_sessions/* for named op-* sessions and operator_chat/update_session for legacy & scenario sessions", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/manager_sessions/rename")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, name: body.name } });
      }
      if (String(url).includes("/manager_sessions/archive")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, state: "archived" } });
      }
      if (String(url).includes("/manager_sessions/restore")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, state: "active" } });
      }
      if (String(url).includes("/operator_chat/update_session")) {
        return Response.json({
          status: "ok",
          result: {
            session_id: body.session_id,
            title: body.title ?? null,
            state: body.state ?? "active",
            archived_at: body.state === "archived" ? "2026-12-15T00:00:00Z" : null,
            updated_at: "2026-12-15T00:00:00Z",
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const namedOp: UnifiedManagerSession = {
      sessionId: "op-11111111111111111111111111111111",
      originManagerId: "manager",
      title: "旧命名会话",
      channel: "web",
      messageCount: 2,
      lastActivityAt: "2026-12-15T08:00:00Z",
      preview: "hello",
      state: "active",
      isNamedOperator: true,
      resident: true,
    };
    const legacyWeb: UnifiedManagerSession = {
      sessionId: "session-legacy-abc",
      originManagerId: "manager",
      title: "传统网页会话",
      channel: "web",
      messageCount: 3,
      lastActivityAt: "2026-12-15T09:00:00Z",
      preview: "legacy",
      state: "active",
      isNamedOperator: false,
      resident: false,
    };
    const scenarioSession: UnifiedManagerSession = {
      sessionId: "session-ops-42",
      originManagerId: "manager-ops",
      originManagerLabel: "运维助手",
      title: "历史场景会话",
      channel: "web",
      messageCount: 4,
      lastActivityAt: "2026-12-15T10:00:00Z",
      preview: "ops",
      state: "active",
      isNamedOperator: false,
      resident: false,
    };

    // Named op-* uses manager_sessions/*
    expect(await renameUnifiedSession(namedOp, "新命名会话")).toEqual({ ok: true, title: "新命名会话" });
    expect(await archiveUnifiedSession(namedOp)).toBe(true);
    expect(await restoreUnifiedSession(namedOp)).toBe(true);
    expect(calls[0]).toEqual({ url: "/api/v1/manager_sessions/rename", body: { session_id: namedOp.sessionId, name: "新命名会话" } });
    expect(calls[1]).toEqual({ url: "/api/v1/manager_sessions/archive", body: { session_id: namedOp.sessionId } });
    expect(calls[2]).toEqual({ url: "/api/v1/manager_sessions/restore", body: { session_id: namedOp.sessionId } });

    // Legacy session-* uses operator_chat/update_session
    expect(await renameUnifiedSession(legacyWeb, "周报整理")).toEqual({ ok: true, title: "周报整理" });
    expect(await archiveUnifiedSession(legacyWeb)).toBe(true);
    expect(await restoreUnifiedSession(legacyWeb)).toBe(true);
    expect(calls[3]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: legacyWeb.sessionId, title: "周报整理" } });
    expect(calls[4]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: legacyWeb.sessionId, state: "archived" } });
    expect(calls[5]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: legacyWeb.sessionId, state: "active" } });

    // Historical scenario manager-* uses operator_chat/update_session
    expect(await renameUnifiedSession(scenarioSession, "历史事故复盘")).toEqual({ ok: true, title: "历史事故复盘" });
    expect(await archiveUnifiedSession(scenarioSession)).toBe(true);
    expect(await restoreUnifiedSession(scenarioSession)).toBe(true);
    expect(calls[6]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: scenarioSession.sessionId, title: "历史事故复盘" } });
    expect(calls[7]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: scenarioSession.sessionId, state: "archived" } });
    expect(calls[8]).toEqual({ url: "/api/v1/operator_chat/update_session", body: { session_id: scenarioSession.sessionId, state: "active" } });
  });

  it("merges chat session title and archived state in fetchUnifiedManagerSessions for both primary and legacy scenario sessions", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            managers: [
              { id: "manager", name: "管家", enabled: true },
              { id: "manager-ops", name: "运维助手", enabled: false },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        if (body.manager === "manager-ops") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  session_id: "legacy-archived",
                  client: null,
                  channel: "web",
                  message_count: 2,
                  first_message_at: "2026-12-14T08:00:00Z",
                  last_message_at: "2026-12-14T08:30:00Z",
                  last_role: "user",
                  last_content: "旧消息",
                  title: "已归档历史场景",
                  state: "archived",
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
                session_id: "session-main-1",
                client: null,
                channel: "web",
                message_count: 4,
                first_message_at: "2026-12-14T09:00:00Z",
                last_message_at: "2026-12-14T10:00:00Z",
                last_role: "user",
                last_content: "随便聊聊",
                title: "核心架构讨论",
                state: "archived",
              },
            ],
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const rows = await fetchUnifiedManagerSessions("manager");
    const byId = new Map(rows.map((r) => [r.sessionId, r]));
    expect(byId.get("session-main-1")?.title).toBe("核心架构讨论");
    expect(byId.get("session-main-1")?.state).toBe("archived");
    expect(byId.get("legacy-archived")?.title).toBe("已归档历史场景");
    expect(byId.get("legacy-archived")?.state).toBe("archived");
    expect(byId.get("legacy-archived")?.originManagerId).toBe("manager-ops");
  });

  it("supports inline rename, shows inline error on validation/conflict, cancels on Escape, and switches selection when archiving current session", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    const sessionState: Record<string, { title: string | null; state: "active" | "archived" }> = {
      "session-current": { title: "当前会话", state: "active" },
      "session-next": { title: "下一个会话", state: "active" },
    };

    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/managers/list")) {
        return Response.json({ status: "ok", result: { managers: [{ id: "manager", name: "管家", enabled: true }] } });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        return Response.json({
          status: "ok",
          result: {
            sessions: [
              {
                session_id: "session-current",
                client: null,
                channel: "web",
                message_count: 5,
                first_message_at: "2026-12-15T09:00:00Z",
                last_message_at: "2026-12-15T11:00:00Z",
                last_role: "user",
                last_content: "当前对话内容",
                title: sessionState["session-current"].title,
                state: sessionState["session-current"].state,
              },
              {
                session_id: "session-next",
                client: null,
                channel: "web",
                message_count: 3,
                first_message_at: "2026-12-15T08:00:00Z",
                last_message_at: "2026-12-15T10:00:00Z",
                last_role: "user",
                last_content: "备用对话内容",
                title: sessionState["session-next"].title,
                state: sessionState["session-next"].state,
              },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/update_session")) {
        if (body.title === "main") {
          return Response.json(
            {
              status: "error",
              error: {
                code: "invalid",
                message: "the session name is not allowed (name_reserved)",
                field: "title",
                details: { reason: "name_reserved" },
              },
            },
            { status: 400 },
          );
        }
        const entry = sessionState[String(body.session_id)];
        if (entry) {
          if ("title" in body) entry.title = (body.title as string | null) ?? null;
          if ("state" in body) entry.state = body.state as "active" | "archived";
        }
        return Response.json({
          status: "ok",
          result: {
            session_id: body.session_id,
            title: entry?.title ?? null,
            state: entry?.state ?? "active",
            archived_at: entry?.state === "archived" ? "2026-12-15T12:00:00Z" : null,
            updated_at: "2026-12-15T12:00:00Z",
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onOpenManager = vi.fn();
    const onSelectSession = vi.fn();

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager", managerId: "manager", sessionId: "session-current" }}
          onOpenManager={onOpenManager}
          onSelectSession={onSelectSession}
        />,
      );
    });
    await settle();

    // 1. Enter inline rename via pencil icon, test reserved-name backend error shown inline.
    const renameBtn = host.querySelector<HTMLButtonElement>('button[aria-label="重命名会话 当前会话"]')!;
    await act(async () => { renameBtn.click(); });
    await settle();

    const input = host.querySelector<HTMLInputElement>('input[aria-label="编辑会话名称 当前会话"]')!;
    expect(input).not.toBeNull();
    await act(async () => { setInputValue(input, "main"); });
    const saveBtn = host.querySelector<HTMLButtonElement>('button[aria-label="保存会话名称"]')!;
    await act(async () => { saveBtn.click(); });
    await settle();

    const alertEl = host.querySelector('[role="alert"]');
    expect(alertEl?.textContent).toContain("保留名称");

    // 2. Pressing Escape cancels edit mode without mutating title.
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    await settle();
    expect(host.querySelector('input[aria-label="编辑会话名称 当前会话"]')).toBeNull();
    expect(host.textContent).toContain("当前会话");

    // 3. Re-enter inline rename via double-clicking title and save a valid name.
    const titleSpan = host.querySelector<HTMLButtonElement>('button[data-session-id="session-current"] span.font-medium')!;
    await act(async () => {
      titleSpan.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    });
    await settle();
    const input2 = host.querySelector<HTMLInputElement>('input[aria-label="编辑会话名称 当前会话"]')!;
    await act(async () => { setInputValue(input2, "发布检查清单"); });
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[aria-label="保存会话名称"]')!.click();
    });
    await settle();
    expect(host.textContent).toContain("发布检查清单");
    expect(calls.some((c) => c.url.includes("/operator_chat/update_session") && c.body.title === "发布检查清单")).toBe(true);

    // 4. Archiving the currently selected session smoothly switches to remaining first active session.
    const archiveBtn = host.querySelector<HTMLButtonElement>('button[aria-label="归档会话 发布检查清单"]')!;
    await act(async () => { archiveBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/operator_chat/update_session") && c.body.session_id === "session-current" && c.body.state === "archived")).toBe(true);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "session-next");
    expect(host.querySelector('[data-archived-sessions-toggle]')?.textContent).toContain("已归档 (1)");

    // 5. Re-render with session-next selected and archive the last remaining active session -> calls onOpenManager("manager").
    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager", managerId: "manager", sessionId: "session-next" }}
          onOpenManager={onOpenManager}
          onSelectSession={onSelectSession}
        />,
      );
    });
    await settle();
    const archiveLastBtn = host.querySelector<HTMLButtonElement>('button[aria-label="归档会话 下一个会话"]')!;
    await act(async () => { archiveLastBtn.click(); });
    await settle();
    expect(onOpenManager).toHaveBeenCalledWith("manager");
    expect(host.querySelector('[data-archived-sessions-toggle]')?.textContent).toContain("已归档 (2)");
  });

  it("renders Task Sessions from manager_sessions/list and lazily loads live workers only when expanded", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            managers: [
              { id: "manager", name: "前台秘书", enabled: true },
              { id: "manager-core", name: "Core Lead", enabled: true },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        if (body.manager_id === "manager-core") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  key: "task:web:task-live-42",
                  kind: "task",
                  name: "重构登录网关",
                  task_id: "task-live-42",
                  task_status: "running",
                  coordinator_mode: "employee",
                  active_worker_count: 2,
                  total_worker_count: 2,
                  resident: true,
                  last_active_at: "2026-12-18T04:00:00Z",
                },
              ],
            },
          });
        }
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/live_workers/list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: body.task_id,
            coordinator_mode: "employee",
            coordinator_session_key: "task:web:task-live-42",
            workers: [
              {
                dispatch_id: "dsp-be-1",
                task_id: "task-live-42",
                manager_id: "manager-core",
                seat_key: "backend@w1",
                role_kind: "work",
                role_key: "backend",
                role_charter: "",
                title: "API",
                state: "working",
                transport_mode: "duplex_chat",
                worktree_mode: "worktree",
                work_dir: "/repo",
                owned_paths: [],
                turn_count: 1,
                cached_input_tokens: 0,
                total_input_tokens: 0,
                cache_hit_ratio: 0,
                review_mode: "on_demand",
                review_verdict: null,
                last_reviewed_sha: null,
                fast_fix_rounds: 0,
                last_outcome: null,
                last_summary: null,
                files_modified: [],
                keep_open: true,
                idle_expires_at: null,
                created_at: "2026-12-18T04:00:00Z",
                updated_at: "2026-12-18T04:01:00Z",
                ended_at: null,
              },
              {
                dispatch_id: "dsp-rev-1",
                task_id: "task-live-42",
                manager_id: "manager-core",
                seat_key: "reviewer@r1",
                role_kind: "review",
                role_key: "reviewer",
                role_charter: "",
                title: "Shadow review",
                state: "idle",
                transport_mode: "duplex_chat",
                worktree_mode: "shared",
                work_dir: "/repo",
                owned_paths: [],
                turn_count: 1,
                cached_input_tokens: 0,
                total_input_tokens: 0,
                cache_hit_ratio: 0,
                review_mode: "async",
                review_verdict: "pending",
                last_reviewed_sha: null,
                fast_fix_rounds: 0,
                last_outcome: null,
                last_summary: null,
                files_modified: [],
                keep_open: true,
                idle_expires_at: null,
                created_at: "2026-12-18T04:00:00Z",
                updated_at: "2026-12-18T04:01:00Z",
                ended_at: null,
              },
            ],
          },
        });
      }
      if (String(url).includes("/manager_sessions/create")) {
        return Response.json({
          status: "ok",
          result: { session_id: "op-core-new-1", name: body.name, state: "active" },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onOpenTask = vi.fn();
    const onSelectSession = vi.fn();
    const onSelectLiveWorker = vi.fn();

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager", managerId: "manager-core" }}
          onOpenManager={vi.fn()}
          onOpenTask={onOpenTask}
          onSelectSession={onSelectSession}
          onSelectLiveWorker={onSelectLiveWorker}
        />,
      );
    });
    await settle();

    // Task session appears under selected back-office Digital Employee, and live_workers/list is NOT called yet.
    expect(host.querySelector('[data-task-sessions-group="manager-core"]')).not.toBeNull();
    expect(host.querySelector('[data-task-session-id="task-live-42"]')?.textContent).toContain("重构登录网关");
    expect(host.querySelector('[data-task-session-worker-count="task-live-42"]')?.textContent).toContain("2 活");
    expect(calls.some((c) => c.url.includes("/live_workers/list"))).toBe(false);

    // Expanding task session lazily calls /api/v1/live_workers/list and renders indented seats.
    const expandBtn = host.querySelector<HTMLButtonElement>('[data-task-session-expand="task-live-42"]')!;
    await act(async () => { expandBtn.click(); });
    await settle();

    expect(calls.filter((c) => c.url.includes("/live_workers/list"))).toEqual([
      { url: "/api/v1/live_workers/list", body: { task_id: "task-live-42" } },
    ]);
    const seatBtn = host.querySelector<HTMLButtonElement>('[data-live-worker-seat="backend@w1"]')!;
    expect(seatBtn).not.toBeNull();
    expect(host.querySelector('[data-live-worker-seat="reviewer@r1"]')).not.toBeNull();

    // Clicking a Live Worker seat invokes onSelectLiveWorker(taskId, worker).
    await act(async () => { seatBtn.click(); });
    expect(onSelectLiveWorker).toHaveBeenCalledWith(
      "task-live-42",
      expect.objectContaining({ dispatch_id: "dsp-be-1", seat_key: "backend@w1" }),
    );

    // Navigation continuity: transitioning selection to { kind: "task", taskId: "task-live-42" }
    // keeps manager-core's Task Sessions and expanded Live Workers mounted with aria-current preserved!
    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "task", taskId: "task-live-42" }}
          selectedLiveWorkerDispatchId="dsp-be-1"
          selectedTaskManagerId="manager-core"
          onOpenManager={vi.fn()}
          onOpenTask={onOpenTask}
          onSelectSession={onSelectSession}
          onSelectLiveWorker={onSelectLiveWorker}
        />,
      );
    });
    await settle();

    expect(host.querySelector('[data-task-sessions-group="manager-core"]')).not.toBeNull();
    expect(host.querySelector('[data-live-worker-seat="backend@w1"]')?.getAttribute("aria-current")).toBe("true");
    expect(host.querySelector('[data-live-worker-seat="reviewer@r1"]')).not.toBeNull();

    // Clicking + for selected non-default manager passes manager_id: "manager-core".
    const createBtn = host.querySelector<HTMLButtonElement>('[data-backoffice-new-session="manager-core"]')!;
    await act(async () => { createBtn.click(); });
    await settle();

    const createCall = calls.find((c) => c.url.includes("/manager_sessions/create"));
    expect(createCall?.body.manager_id).toBe("manager-core");
    expect(onSelectSession).toHaveBeenCalledWith("manager-core", "op-core-new-1");
  });

  it("shows Reload action instead of empty state when dismissing a live-worker load error", async () => {
    let failFirst = true;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/managers/list")) {
        return Response.json({ status: "ok", result: { managers: [{ id: "manager", name: "前台秘书", enabled: true }] } });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({
          status: "ok",
          result: {
            sessions: [
              {
                key: "task:web:task-err-1",
                kind: "task",
                name: "故障排查",
                task_id: "task-err-1",
                task_status: "running",
                coordinator_mode: "employee",
                active_worker_count: 1,
                total_worker_count: 1,
                resident: true,
              },
            ],
          },
        });
      }
      if (String(url).includes("/live_workers/list")) {
        if (failFirst) {
          failFirst = false;
          return Response.json(
            { status: "error", error: { code: "unavailable", message: "Worker registry timeout" } },
            { status: 503 },
          );
        }
        return Response.json({
          status: "ok",
          result: { task_id: "task-err-1", coordinator_mode: "employee", coordinator_session_key: null, workers: [] },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(
        <WorkAgentSessions
          selection={{ kind: "manager" }}
          onOpenManager={vi.fn()}
        />,
      );
    });
    await settle();

    const expandBtn = host.querySelector<HTMLButtonElement>('[data-task-session-expand="task-err-1"]')!;
    await act(async () => { expandBtn.click(); });
    await settle();

    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Worker registry timeout");
    const dismissBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭错误"]')!;
    await act(async () => { dismissBtn.click(); });
    await settle();

    // After dismissing error on unloaded task, Reload action is shown rather than "暂无活 Worker 席位".
    const reloadBtn = host.querySelector<HTMLButtonElement>('[data-task-session-reload="task-err-1"]')!;
    expect(reloadBtn).not.toBeNull();
    expect(host.textContent).not.toContain("暂无活 Worker 席位");

    await act(async () => { reloadBtn.click(); });
    await settle();
    expect(host.textContent).toContain("暂无活 Worker 席位");
  });

  it("passes manager_id on rename/archive/restore for named operator sessions owned by non-default employees", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/manager_sessions/rename")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, name: body.name } });
      }
      if (String(url).includes("/manager_sessions/archive")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, state: "archived" } });
      }
      if (String(url).includes("/manager_sessions/restore")) {
        return Response.json({ status: "ok", result: { session_id: body.session_id, state: "active" } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const coreNamed: UnifiedManagerSession = {
      sessionId: "op-22222222222222222222222222222222",
      originManagerId: "manager-core",
      title: "核心需求讨论",
      channel: "web",
      messageCount: 3,
      lastActivityAt: "2026-12-18T04:00:00Z",
      preview: "plan",
      state: "active",
      isNamedOperator: true,
      resident: true,
    };

    expect(await renameUnifiedSession(coreNamed, "网关重构")).toEqual({ ok: true, title: "网关重构" });
    expect(await archiveUnifiedSession(coreNamed)).toBe(true);
    expect(await restoreUnifiedSession(coreNamed)).toBe(true);

    expect(calls[0]).toEqual({
      url: "/api/v1/manager_sessions/rename",
      body: { manager_id: "manager-core", session_id: coreNamed.sessionId, name: "网关重构" },
    });
    expect(calls[1]).toEqual({
      url: "/api/v1/manager_sessions/archive",
      body: { manager_id: "manager-core", session_id: coreNamed.sessionId },
    });
    expect(calls[2]).toEqual({
      url: "/api/v1/manager_sessions/restore",
      body: { manager_id: "manager-core", session_id: coreNamed.sessionId },
    });
  });
});
