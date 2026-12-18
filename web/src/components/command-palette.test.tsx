// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as i18n from "@/lib/i18n";

const waitingGatesState: { value: number | null; shouldThrow: boolean } = {
  value: null,
  shouldThrow: false,
};

vi.mock("@/lib/use-waiting-gates", () => ({
  useWaitingGates: () => {
    if (waitingGatesState.shouldThrow) {
      throw new Error("WaitingGatesProvider missing");
    }
    return waitingGatesState.value;
  },
}));

import {
  clearCommandPaletteCache,
  COMMAND_PALETTE_CACHE_TTL_MS,
  CommandPalette,
} from "@/components/command-palette";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

async function typeQuery(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function defaultOkFetch(
  overrides?: (url: string, body: Record<string, unknown>) => Response | Promise<Response> | null,
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    if (overrides) {
      const custom = await overrides(url, body);
      if (custom) return custom;
    }
    if (url.includes("/managers/list")) {
      return Response.json({ status: "ok", result: { max_enabled: 4, managers: [] } });
    }
    if (url.includes("/operator_chat/targets")) {
      return Response.json({ status: "ok", result: { targets: [] } });
    }
    if (url.includes("/operator_chat/sessions") || url.includes("/manager_sessions/list")) {
      return Response.json({ status: "ok", result: { sessions: [] } });
    }
    if (url.includes("/provider_pool/list")) {
      return Response.json({ status: "ok", result: { accounts: [] } });
    }
    if (url.includes("/digital_employees/playbooks_list")) {
      return Response.json({ status: "ok", result: { playbooks: [] } });
    }
    return Response.json({ status: "ok", result: {} });
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  clearCommandPaletteCache();
  window.localStorage.clear();
  waitingGatesState.value = null;
  waitingGatesState.shouldThrow = false;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("CommandPalette", () => {
  it("lists agents and sessions, filters via input, and jumps to selected session or task", async () => {
    vi.stubGlobal(
      "fetch",
      defaultOkFetch((url, body) => {
        if (url.includes("/managers/list")) {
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
        if (url.includes("/operator_chat/sessions") && body.manager === "manager-qa") {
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
        if (url.includes("/tasks/select")) {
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
        return null;
      }),
    );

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
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.textContent).toContain("测试管家");
    expect(host.textContent).toContain("回归验证支付回调");

    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索命令、智能体、会话或任务"]')!;
    await typeQuery(input, "回归验证");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    await settle();

    const sessionOption = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("回归验证支付回调"),
    )!;
    await act(async () => {
      sessionOption.click();
    });
    expect(onClose).toHaveBeenCalled();
    expect(onNavigateWork).toHaveBeenCalledWith("manager/manager-qa/session/session-qa-42");
  });

  it("places waiting approval gates at the top when count > 0 and navigates to view/gates", async () => {
    waitingGatesState.value = 3;
    vi.stubGlobal("fetch", defaultOkFetch());

    const onClose = vi.fn();
    const onNavigateWork = vi.fn();

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={onClose}
          onNavigatePage={vi.fn()}
          onNavigateWork={onNavigateWork}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.textContent).toContain("待审批关卡");
    const options = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    expect(options[0]?.textContent).toContain("处理 3 个待审批关卡");

    await act(async () => {
      options[0]!.click();
    });
    expect(onClose).toHaveBeenCalled();
    expect(onNavigateWork).toHaveBeenCalledWith("view/gates");
  });

  it("defensively falls back when WaitingGatesProvider is absent or throws", async () => {
    waitingGatesState.shouldThrow = true;
    vi.stubGlobal("fetch", defaultOkFetch());

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.textContent).not.toContain("待审批关卡");
    expect(host.textContent).toContain("快捷动作");
  });

  it("toggles UI language between zh and en via Quick Actions and updates bilingual copy", async () => {
    waitingGatesState.value = 2;
    vi.stubGlobal("fetch", defaultOkFetch());
    const applyLocaleSpy = vi.spyOn(i18n, "applyLocale");

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    const zhToEn = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("切换语言：English"),
    )!;
    expect(zhToEn).toBeDefined();

    await act(async () => {
      zhToEn.click();
    });
    await settle();

    expect(applyLocaleSpy).toHaveBeenCalledWith("en");
    expect(window.localStorage.getItem("looper.locale")).toBe("en");
    expect(host.querySelector('[role="dialog"][aria-label="Command palette"]')).not.toBeNull();
    expect(host.querySelector('input[aria-label="Search commands, agents, sessions, or tasks"]')).not.toBeNull();
    expect(host.textContent).toContain("Waiting Gates");
    expect(host.textContent).toContain("Review 2 waiting approval gates");
    expect(host.textContent).toContain("Quick Actions");

    const enToZh = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("Switch language: 中文"),
    )!;
    expect(enToZh).toBeDefined();

    await act(async () => {
      enToZh.click();
    });
    await settle();

    expect(applyLocaleSpy).toHaveBeenCalledWith("zh");
    expect(window.localStorage.getItem("looper.locale")).toBe("zh");
    expect(host.querySelector('[role="dialog"][aria-label="全局命令面板"]')).not.toBeNull();
    expect(host.textContent).toContain("待审批关卡");
  });

  it("supports quick jumps to User Gates, Work Ledger, Schedules, and Provider Login Pool", async () => {
    vi.stubGlobal("fetch", defaultOkFetch());
    const onNavigateWork = vi.fn();
    const onOpenSettings = vi.fn();

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={onNavigateWork}
          onOpenSettings={onOpenSettings}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    const clickByText = async (needle: string) => {
      const btn = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
        b.textContent?.includes(needle),
      )!;
      expect(btn).toBeDefined();
      await act(async () => {
        btn.click();
      });
    };

    await clickByText("前往人工审批关卡");
    expect(onNavigateWork).toHaveBeenCalledWith("view/gates");

    await clickByText("前往工作账本");
    expect(onNavigateWork).toHaveBeenCalledWith("view/ledger");

    await clickByText("前往定时任务");
    expect(onNavigateWork).toHaveBeenCalledWith("view/schedules");

    await clickByText("打开多账号登录池");
    expect(onOpenSettings).toHaveBeenCalledWith("providers");
  });

  it("refreshes pooled quotas via poll_usage, clears cooldown on cooling-down accounts, and opens providers for active accounts", async () => {
    const calledEndpoints: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.stubGlobal(
      "fetch",
      defaultOkFetch((url, body) => {
        if (url.includes("/provider_pool/list")) {
          return Response.json({
            status: "ok",
            result: {
              accounts: [
                {
                  account_id: "acct-agy-cool",
                  provider_id: "prov-agy",
                  runtime_type: "agy",
                  label: "AGY Primary",
                  email_hint: "ops-primary@example.test",
                  auth_slot: "unified",
                  status: "active",
                  priority: 100,
                  last_used_at: "2026-12-15T10:00:00Z",
                  last_quota_polled_at: "2026-12-15T10:00:00Z",
                  last_error: "",
                  created_at: "2026-12-10T00:00:00Z",
                  cooldowns: [
                    {
                      quota_group: "gemini",
                      reason: "429 rate limited",
                      cooldown_until: "2026-12-15T12:00:00Z",
                      until_known: true,
                      backoff_step: 1,
                    },
                  ],
                  windows: [
                    {
                      window_name: "agy_gemini_5h",
                      quota_group: "gemini",
                      status: "warning",
                      utilization: 0.72,
                      resets_at: "2026-12-15T15:00:00Z",
                      window_minutes: 300,
                      source: "poller",
                      observed_at: "2026-12-15T10:00:00Z",
                    },
                  ],
                },
                {
                  account_id: "acct-claude-ok",
                  provider_id: "prov-claude",
                  runtime_type: "claude-code",
                  label: "Claude Team",
                  email_hint: "team@example.test",
                  auth_slot: "default",
                  status: "active",
                  priority: 90,
                  last_used_at: null,
                  last_quota_polled_at: "2026-12-15T10:00:00Z",
                  last_error: "",
                  created_at: "2026-12-10T00:00:00Z",
                  cooldowns: [],
                  windows: [
                    {
                      window_name: "claude_5h",
                      quota_group: "all",
                      status: "allowed",
                      utilization: 0.25,
                      resets_at: "2026-12-15T15:00:00Z",
                      window_minutes: 300,
                      source: "poller",
                      observed_at: "2026-12-15T10:00:00Z",
                    },
                  ],
                },
              ],
            },
          });
        }
        if (url.includes("/provider_pool/poll_usage")) {
          calledEndpoints.push({ url, body });
          return Response.json({ status: "ok", result: { accounts: [] } });
        }
        if (url.includes("/provider_pool/clear_cooldown")) {
          calledEndpoints.push({ url, body });
          return Response.json({ status: "ok", result: { account: { account_id: body.account_id } } });
        }
        return null;
      }),
    );

    const onNavigatePage = vi.fn();
    const onOpenSettings = vi.fn();
    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={onNavigatePage}
          onNavigateWork={vi.fn()}
          onOpenSettings={onOpenSettings}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.textContent).toContain("多账号配额池");
    expect(host.textContent).toContain("AGY Primary");
    expect(host.textContent).toContain("AGY · 冷却中");
    expect(host.textContent).toContain("Claude Team");
    expect(host.textContent).toContain("Claude · 5h 剩余 75%");

    // 1) Refresh all pooled quotas action
    const refreshBtn = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("刷新全部多账号配额池"),
    )!;
    await act(async () => {
      refreshBtn.click();
    });
    await settle();
    expect(calledEndpoints.some((c) => c.url.includes("/provider_pool/poll_usage"))).toBe(true);

    // 2) Cooling-down pooled account calls clear_cooldown
    const coolBtn = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("AGY Primary"),
    )!;
    await act(async () => {
      coolBtn.click();
    });
    await settle();
    expect(
      calledEndpoints.some(
        (c) => c.url.includes("/provider_pool/clear_cooldown") && c.body.account_id === "acct-agy-cool",
      ),
    ).toBe(true);

    // 3) Healthy pooled account opens providers settings
    const healthyBtn = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) =>
      b.textContent?.includes("Claude Team"),
    )!;
    await act(async () => {
      healthyBtn.click();
    });
    expect(onOpenSettings).toHaveBeenCalledWith("providers");
  });

  it("fuzzy-filters Digital Employee Playbooks by title, slug, and keywords and opens managers settings", async () => {
    vi.stubGlobal(
      "fetch",
      defaultOkFetch((url) => {
        if (url.includes("/digital_employees/playbooks_list")) {
          return Response.json({
            status: "ok",
            result: {
              playbooks: [
                {
                  playbook_id: "pb-1",
                  manager_id: "manager",
                  slug: "incident-triage",
                  title: "On-Call Incident Triage",
                  trigger_keywords: ["sev1", "pager", "outage"],
                  sop_markdown: "## Steps",
                  required_tools: ["logs"],
                  stakes_level: "high",
                  enabled: true,
                  version: 2,
                  updated_at: "2026-12-15T09:00:00Z",
                },
                {
                  playbook_id: "pb-2",
                  manager_id: "manager",
                  slug: "release-checklist",
                  title: "Release Readiness Checklist",
                  trigger_keywords: ["ship", "changelog"],
                  sop_markdown: "## Release",
                  required_tools: ["git"],
                  stakes_level: "medium",
                  enabled: true,
                  version: 1,
                  updated_at: "2026-12-14T09:00:00Z",
                },
              ],
            },
          });
        }
        return null;
      }),
    );

    const onNavigatePage = vi.fn();
    const onOpenSettings = vi.fn();
    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={onNavigatePage}
          onNavigateWork={vi.fn()}
          onOpenSettings={onOpenSettings}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.textContent).toContain("数字员工 Playbook");
    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索命令、智能体、会话或任务"]')!;

    // Filter by slug without hyphens
    await typeQuery(input, "incident triage");
    await settle();
    let options = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    expect(options.some((o) => o.textContent?.includes("On-Call Incident Triage"))).toBe(true);
    expect(options.some((o) => o.textContent?.includes("Release Readiness Checklist"))).toBe(false);

    // Filter by trigger keyword
    await typeQuery(input, "changelog");
    await settle();
    options = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    const releaseOpt = options.find((o) => o.textContent?.includes("Release Readiness Checklist"))!;
    expect(releaseOpt).toBeDefined();

    await act(async () => {
      releaseOpt.click();
    });
    expect(onNavigatePage).toHaveBeenCalledWith("employee");
    expect(onOpenSettings).not.toHaveBeenCalled();
  });

  it("degrades gracefully when pool and playbooks endpoints fail or return empty", async () => {
    vi.stubGlobal(
      "fetch",
      defaultOkFetch((url) => {
        if (url.includes("/provider_pool/list")) {
          return Promise.reject(new Error("pool service offline"));
        }
        if (url.includes("/digital_employees/playbooks_list")) {
          return Response.json({ status: "error", error: { code: "unavailable", message: "offline" } }, { status: 503 });
        }
        return null;
      }),
    );

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.querySelector('[role="dialog"]')).not.toBeNull();
    expect(host.querySelector('[data-palette-group="actions"]')?.textContent).toBe("快捷动作");
    expect(host.querySelector('[data-palette-group="pool"]')).toBeNull();
    expect(host.querySelector('[data-palette-group="playbooks"]')).toBeNull();
  });

  it("omits pool and playbooks groups cleanly when endpoints return empty arrays", async () => {
    vi.stubGlobal("fetch", defaultOkFetch());

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();

    expect(host.querySelector('[role="dialog"]')).not.toBeNull();
    expect(host.querySelector('[data-palette-group="actions"]')).not.toBeNull();
    expect(host.querySelector('[data-palette-group="pool"]')).toBeNull();
    expect(host.querySelector('[data-palette-group="playbooks"]')).toBeNull();
    expect(host.querySelector('[data-palette-group="gates"]')).toBeNull();
  });

  it("opens and focuses immediately on frame 1 with 0 blocking HTTP requests, serves warm SWR cache with 0 requests, and refreshes stale cache after first paint", async () => {
    let rosterCalls = 0;
    let poolCalls = 0;
    let playbookCalls = 0;
    let agentName = "初始测试管家";

    const fetchMock = defaultOkFetch((url) => {
      if (url.includes("/managers/list")) {
        rosterCalls += 1;
        return Response.json({
          status: "ok",
          result: {
            max_enabled: 4,
            managers: [
              { id: "manager", name: "管家", enabled: true },
              { id: "manager-fast", name: agentName, enabled: true },
            ],
          },
        });
      }
      if (url.includes("/provider_pool/list")) {
        poolCalls += 1;
        return Response.json({ status: "ok", result: { accounts: [] } });
      }
      if (url.includes("/digital_employees/playbooks_list")) {
        playbookCalls += 1;
        return Response.json({ status: "ok", result: { playbooks: [] } });
      }
      return null;
    });
    vi.stubGlobal("fetch", fetchMock);

    // 1. Cold open: Frame 1 focuses input immediately with ZERO blocking HTTP requests.
    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索命令、智能体、会话或任务"]')!;
    expect(document.activeElement).toBe(input);
    expect(fetchMock).not.toHaveBeenCalled();

    // After first paint (rAF -> setTimeout(0)), lazy refresh populates cache.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();
    expect(rosterCalls).toBeGreaterThanOrEqual(1);
    expect(poolCalls).toBe(1);
    expect(playbookCalls).toBe(1);
    expect(host.textContent).toContain("初始测试管家");

    // 2. Close and reopen while cache is fresh -> Frame 1 renders cached agent immediately with 0 HTTP requests.
    await act(async () => {
      root.render(
        <CommandPalette
          open={false}
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    fetchMock.mockClear();
    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    expect(host.textContent).toContain("初始测试管家");
    expect(document.activeElement).toBe(host.querySelector('input[aria-label="搜索命令、智能体、会话或任务"]'));
    expect(fetchMock).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();

    // 3. After TTL expires -> Frame 1 STILL renders stale cached data with 0 blocking requests, then refreshes post-paint.
    agentName = "刷新后的管家";
    await act(async () => {
      root.render(
        <CommandPalette
          open={false}
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    vi.advanceTimersByTime(COMMAND_PALETTE_CACHE_TTL_MS + 1000);
    fetchMock.mockClear();

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={vi.fn()}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    // Immediate stale render with 0 blocking requests on frame 1!
    expect(host.textContent).toContain("初始测试管家");
    expect(fetchMock).not.toHaveBeenCalled();

    // Post-paint refresh updates silently to fresh data.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
    });
    await settle();
    expect(host.textContent).toContain("刷新后的管家");
  });
});
