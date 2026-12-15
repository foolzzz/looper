// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkAgentSessions } from "@/components/work-agent-sessions";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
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
  it("lists fleet managers and their sessions, switches sessions, creates a new session and restores archived ones", async () => {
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
        if (body.manager === "manager-ops") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  session_id: "lark:oc_ops_1",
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
            ],
          },
        });
      }
      if (String(url).includes("/manager_sessions/list")) {
        if (body.manager_id === "manager-ops") {
          return Response.json({ status: "ok", result: { sessions: [] } });
        }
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

    // Default manager link preserves exact anchor contract for WorkList tests.
    const links = [...host.querySelectorAll("a")];
    expect(links).toHaveLength(1);
    expect(links[0].textContent?.trim()).toBe("管家");
    expect(links[0].getAttribute("href")).toBe("#work/manager");

    // Named operator session with archived badge appears.
    expect(host.textContent).toContain("发布排障");
    expect(host.textContent).toContain("已归档");

    // Restore archived session works.
    const restoreBtn = host.querySelector<HTMLButtonElement>('button[aria-label="恢复会话 发布排障"]')!;
    await act(async () => { restoreBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/manager_sessions/restore"))).toBe(true);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "op-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");

    // Create new session for default manager uses manager_sessions/create.
    const createBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建管家会话"]')!;
    await act(async () => { createBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/manager_sessions/create"))).toBe(true);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "op-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");

    // Switch to another fleet manager and select its Lark session.
    const opsBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("运维助手"))!;
    await act(async () => { opsBtn.click(); });
    await settle();
    expect(onOpenManager).toHaveBeenCalledWith("manager-ops");
    expect(host.textContent).toContain("告警已自动止损并生成复盘");
    expect(host.textContent).toContain("飞书");

    const larkSessionBtn = host.querySelector<HTMLButtonElement>('button[data-session-id="lark:oc_ops_1"]')!;
    await act(async () => { larkSessionBtn.click(); });
    await settle();
    expect(onSelectSession).toHaveBeenCalledWith("manager-ops", "lark:oc_ops_1");
  });
});
