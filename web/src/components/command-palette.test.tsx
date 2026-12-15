// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CommandPalette } from "@/components/command-palette";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("CommandPalette", () => {
  it("lists agents and sessions, filters via input, and jumps to selected session or task", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/managers/list")) {
        return Response.json({
          status: "ok",
          result: {
            max_enabled: 4,
            managers: [
              { id: "manager", name: "管家", enabled: true },
              { id: "manager-qa", name: "测试管家", enabled: true },
            ],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      if (String(url).includes("/operator_chat/sessions")) {
        if (body.manager === "manager-qa") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  session_id: "session-qa-42",
                  client: null,
                  channel: "web",
                  message_count: 5,
                  first_message_at: "2026-12-14T10:00:00Z",
                  last_message_at: "2026-12-14T11:00:00Z",
                  last_role: "user",
                  last_content: "回归验证支付回调",
                },
              ],
            },
          });
        }
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/manager_sessions/list")) {
        return Response.json({ status: "ok", result: { sessions: [] } });
      }
      if (String(url).includes("/tasks/select")) {
        return Response.json({
          status: "ok",
          result: {
            kind: "one",
            task: {
              task_id: "t-pay-1",
              title: "修复支付超时",
              project_name: "Core",
              status: "running",
              group: "in_progress",
              last_activity_at: null,
            },
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onClose = vi.fn();
    const onNavigatePage = vi.fn();
    const onNavigateWork = vi.fn();
    const onOpenSettings = vi.fn();

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={onClose}
          onNavigatePage={onNavigatePage}
          onNavigateWork={onNavigateWork}
          onOpenSettings={onOpenSettings}
        />,
      );
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    await settle();

    expect(host.textContent).toContain("测试管家");
    expect(host.textContent).toContain("回归验证支付回调");

    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索命令、智能体、会话或任务"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "回归验证");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    await settle();

    // Selecting the session navigates directly to #work/manager/manager-qa/session/session-qa-42.
    const sessionOption = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("回归验证支付回调"),
    )!;
    await act(async () => { sessionOption.click(); });
    expect(onClose).toHaveBeenCalled();
    expect(onNavigateWork).toHaveBeenCalledWith("manager/manager-qa/session/session-qa-42");
  });

  it("supports switching interface language via quick commands and renders English palette copy", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: { managers: [], sessions: [], targets: [] } })));

    const onClose = vi.fn();
    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={onClose}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    await settle();

    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索命令、智能体、会话或任务"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "English");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await settle();

    const enOpt = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("切换界面语言：English"),
    )!;
    expect(enOpt).not.toBeNull();
    await act(async () => { enOpt.click(); });
    expect(window.localStorage.getItem("looper.locale")).toBe("en");
    expect(host.querySelector('[role="dialog"][aria-label="Command palette"]')).not.toBeNull();
    expect(host.querySelector('input[aria-label="Search commands, agents, sessions, or tasks"]')).not.toBeNull();
  });
});
