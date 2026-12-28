// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import App, { RouteErrorBoundary } from "./App";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn().mockResolvedValue({ counts: { waiting_user: 0 } }),
}));
const intentsMock = vi.hoisted(() => ({ enabled: false }));
vi.mock("@/lib/api-leads", () => ({
  intentsSettingsGet: vi.fn(async () => ({ enabled: intentsMock.enabled, subscriptions: [] })),
}));
const incidentsSummaryMock = vi.hoisted(() => ({
  open: 0,
  acknowledged: 0,
  resolved: 0,
  active: 0,
  latest_active: null as unknown,
}));
vi.mock("@/lib/api-incidents", () => ({
  INCIDENTS_CHANGED_EVENT: "looper:incidents-changed",
  fetchIncidentSummary: vi.fn(async () => ({ ...incidentsSummaryMock })),
}));
vi.mock("@/components/sidebar", () => ({ Sidebar: () => null, SIDEBAR_ID: "sidebar" }));
vi.mock("@/components/claude-check-banner", () => ({ ClaudeCheckBanner: () => null }));
vi.mock("@/components/drain-banner", () => ({ DrainBanner: () => null }));
vi.mock("@/lib/session", () => ({ useSessionEnded: () => false }));
const ledgerMock = vi.hoisted(() => ({
  enabled: false,
  count: null as number | null,
  stale: false,
  error: null as string | null,
  revision: 0,
  refresh: vi.fn(),
  changed: vi.fn(),
}));
vi.mock("@/lib/use-ledger", () => ({
  LedgerProvider: ({ children }: { children: ReactNode }) => children,
  useLedger: () => ledgerMock,
}));
vi.mock("@/pages/ledger", () => ({ LedgerPage: ({ query, onQuery }: {
  query: string; onQuery: (query: string, replace?: boolean) => void;
}) => <div>账本 {query}<button onClick={() => onQuery("status=done")}>关闭详情</button></div> }));
vi.mock("@/pages/dashboard", () => ({ DashboardPage: () => <div>Dashboard view</div> }));
vi.mock("@/pages/work-items", () => ({ WorkItemsPage: ({ query }: { query?: string }) => <div data-work-items-shell="">WorkItems {query ?? ""}</div> }));
vi.mock("@/pages/automations", () => ({ AutomationsPage: () => <div data-automations-shell="">Automations view</div> }));
vi.mock("@/pages/work", () => ({ WorkPage: ({ sub }: { sub: string }) => <div data-work-shell="">Work {sub}</div> }));
vi.mock("@/pages/agent-history", async (original) => ({
  ...await original<typeof import("@/pages/agent-history")>(),
  AgentHistoryPage: ({ sub, query }: { sub: string; query?: string }) => <div>History {sub}|{query ?? ""}</div>,
}));
vi.mock("@/pages/tasks", () => ({ TasksPage: ({ query }: { query: string }) => <div>Tasks {query}</div> }));
vi.mock("@/pages/settings", () => ({ SettingsPage: ({ sub }: { sub: string }) => <div>Settings {sub}</div> }));
vi.mock("@/pages/digital-employee-hub", () => ({
  DigitalEmployeeHubPage: ({ sub, query }: { sub?: string; query?: string }) => (
    <div data-employee-shell="">Employee {sub ?? ""}{query ? `?${query}` : ""}</div>
  ),
}));
vi.mock("@/pages/message-stream", () => ({ MessageStreamPage: ({ query }: { query?: string }) => <div>Messages {query ?? ""}</div> }));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it("opens explicit collection query without changing the default messages page", async () => {
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    window.history.replaceState(null, "", "#messages?collection=synthetic-source");
    await act(async () => root.render(<App />));
    expect(host.textContent).toContain("Messages collection=synthetic-source");
    await act(async () => { window.location.hash = "#messages"; window.dispatchEvent(new Event("hashchange")); });
    expect(host.textContent).toContain("Messages ");
    expect(host.textContent).not.toContain("collection=");
  } finally { act(() => root.unmount()); }
});

it("renders #work immediately without waiting for task_conversations.get", async () => {
  window.history.replaceState(null, "", "#work");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain("Work ");
    expect(window.location.hash).toBe("#work");
  } finally {
    act(() => root.unmount());
  }
});

it.each([
  ["tasks?project=p1&manager=m1", "Tasks project=p1&manager=m1", "tasks?project=p1&manager=m1"],
  ["work/manager", "Work manager", "work/manager"],
  ["work/task/t-1", "Work task/t-1", "work/task/t-1"],
  ["settings/chat", "Settings chat", "settings/chat"],
  ["settings/providers?focus=p1", "Settings providers?focus=p1", "settings/providers?focus=p1"],
  ["settings/unknown", "Settings roles", "settings/roles"],
  ["settings/provider/old", "Settings roles", "settings/roles"],
  ["settings/defaults", "Settings roles", "settings/roles"],
  ["settings/mcp/old", "Settings roles", "settings/roles"],
  ["settings/channel/old", "Settings roles", "settings/roles"],
  ["agents/manager/sessions", "Dashboard view", "agents/manager/sessions"],
])("routes #%s", async (hash, content, finalHash) => {
  window.history.replaceState(null, "", `#${hash}`);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain(content);
    expect(window.location.hash).toBe(`#${finalHash}`);
  } finally {
    act(() => root.unmount());
  }
});

it.each([
  ["chat", "Work manager", "work/manager"],
  ["chat/", "Work manager", "work/manager"],
  ["chat?conversation=web-1", "Work manager", "work/manager"],
  ["chat?target=manager-other", "Work manager", "work/manager"],
  ["chat?target=planner-", "Work manager", "work/manager"],
  ["chat?target=planner-task-a", "Work task/task-a", "work/task/task-a"],
  ["chat?target=planner-task-a&conversation=web-1", "Work task/task-a", "work/task/task-a"],
  ["todo", "Work manager", "work/manager"],
  ["todo/", "Work manager", "work/manager"],
  ["todo?section=gates", "Work manager", "work/manager"],
])("redirects retired #%s to Work", async (hash, content, finalHash) => {
  window.history.replaceState(null, "", `#${hash}`);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain(content);
    expect(window.location.hash).toBe(`#${finalHash}`);
  } finally {
    act(() => root.unmount());
  }
});

it("navigates ledger links and redirects #todo on hashchange", async () => {
  window.history.replaceState(null, "", "#ledger?status=done&item=L-0012");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<App />));
    expect(container.textContent).toContain("账本 status=done&item=L-0012");
    await act(async () => [...container.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "关闭详情")!.click());
    expect(window.location.hash).toBe("#ledger?status=done");
    await act(async () => {
      window.location.hash = "todo";
      window.dispatchEvent(new Event("hashchange"));
    });
    expect(container.textContent).toContain("Work manager");
    expect(window.location.hash).toBe("#work/manager");
    await act(async () => {
      window.location.hash = "ledger?status=done&item=L-0012";
      window.dispatchEvent(new Event("hashchange"));
    });
    expect(container.textContent).toContain("账本 status=done&item=L-0012");
  } finally { act(() => root.unmount()); }
});

  it.each([
    ["runs", "History |", "history"],
    ["runs/", "History |", "history"],
    ["runs?task=t1", "History |", "history"],
    ["runs/not-a-role", "History |", "history"],
    ["runs/manager", "History |role=manager", "history?role=manager"],
    ["runs/manager?task=t1", "History |role=manager", "history?role=manager"],
    ["runs/planner/extra", "History |role=planner", "history?role=planner"],
    ["runs/processor", "History |role=processor", "history?role=processor"],
  ])("redirects #%s to History", async (hash, content, finalHash) => {
    window.history.replaceState(null, "", `#${hash}`);
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<App />));
      expect(container.textContent).toContain(content);
      expect(window.location.hash).toBe(`#${finalHash}`);
    } finally {
      act(() => root.unmount());
    }
  });

  it("renders Work top tabs inside #work in-place without unmounting Work, prevents horizontal overflow, and keeps top-level deep links working", async () => {
    ledgerMock.enabled = true;
    ledgerMock.count = 4;
    intentsMock.enabled = true;
    incidentsSummaryMock.open = 2;
    incidentsSummaryMock.active = 2;
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      window.history.replaceState(null, "", "#work");
      await act(async () => root.render(<App />));
      const tablist = container.querySelector('[role="tablist"][aria-label="工作台视图"]')!;
      expect(tablist).not.toBeNull();
      // Mobile horizontal overflow guard on tablist container.
      expect(tablist.className).toContain("overflow-x-auto");
      expect(tablist.className).toContain("min-w-0");
      expect(tablist.className).toContain("max-w-full");
      const workShell = container.querySelector("[data-work-shell]")!;
      expect(workShell).not.toBeNull();

      const tabs = [...tablist.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
      expect(tabs.map((t) => t.textContent?.replace(/\d+$/, "").trim())).toEqual([
        "会话", "工作项", "自动化", "概览", "任务",
      ]);
      expect(tabs[0].getAttribute("aria-selected")).toBe("true");
      const moreTrigger = container.querySelector<HTMLButtonElement>("[data-work-more-trigger]")!;
      expect(moreTrigger).not.toBeNull();
      expect(moreTrigger.querySelector('[aria-label="2 项活跃故障"]')?.textContent).toBe("2");

      const clickTab = async (name: string, expectedHash: string) => {
        const btn = [...container.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="工作台视图"] [role="tab"]')].find(
          (t) => t.textContent?.replace(/\d+$/, "").trim() === name,
        )!;
        await act(async () => { btn.click(); });
        expect(window.location.hash).toBe(expectedHash);
        expect(container.querySelector("[data-work-shell]")).toBe(workShell);
        expect(container.querySelector('[role="tablist"][aria-label="工作台视图"] [role="tab"][aria-selected="true"]')?.textContent).toContain(name);
      };

      const clickMoreItem = async (pageId: string, expectedHash: string) => {
        const trigger = container.querySelector<HTMLButtonElement>("[data-work-more-trigger]")!;
        await act(async () => { trigger.click(); });
        const menu = container.querySelector("[data-work-more-menu]")!;
        expect(menu).not.toBeNull();
        if (pageId === "ledger") {
          expect(menu.querySelector('[aria-label="4 项待你处理"]')?.textContent).toBe("4");
        }
        const item = menu.querySelector<HTMLButtonElement>(`[data-work-more-item="${pageId}"]`)!;
        await act(async () => { item.click(); });
        expect(window.location.hash).toBe(expectedHash);
        expect(container.querySelector("[data-work-shell]")).toBe(workShell);
      };

      await clickTab("工作项", "#work/view/work-items");
      await clickTab("自动化", "#work/view/automations");
      await clickTab("概览", "#work/view/dashboard");
      await clickTab("任务", "#work/view/tasks");
      await clickMoreItem("ledger", "#work/view/ledger");
      await clickMoreItem("schedules", "#work/view/schedules");
      await clickMoreItem("messages", "#work/view/messages");
      await clickMoreItem("memory", "#work/view/memory");
      await clickMoreItem("intents", "#work/view/intents");
      await clickMoreItem("incidents", "#work/view/incidents");
      await clickMoreItem("gates", "#work/view/gates");
      await clickTab("会话", "#work/manager");

      // Top-level #work-items and #automations deep links render unified views directly.
      await act(async () => {
        window.location.hash = "#work-items?status=needs_you";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.textContent).toContain("WorkItems status=needs_you");
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"] [role="tab"][aria-selected="true"]')?.textContent).toContain("工作项");

      await act(async () => {
        window.location.hash = "#automations";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.textContent).toContain("Automations view");
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"] [role="tab"][aria-selected="true"]')?.textContent).toContain("自动化");

      // Direct top-level deep link #tasks still works independently, and top tabs switch cleanly from it.
      await act(async () => {
        window.location.hash = "#tasks?project=p1";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.textContent).toContain("Tasks project=p1");
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"] [role="tab"][aria-selected="true"]')?.textContent).toContain("任务");

      const topLevelTabs = [...container.querySelectorAll<HTMLButtonElement>('[role="tablist"][aria-label="工作台视图"] [role="tab"]')];
      await act(async () => { topLevelTabs[0].click(); });
      expect(window.location.hash).toBe("#work");

      // Direct #dashboard shows WorkTopTabs with 概览 selected; #settings hides WorkTopTabs.
      await act(async () => {
        window.location.hash = "#dashboard";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"] [role="tab"][aria-selected="true"]')?.textContent).toContain("概览");

      await act(async () => {
        window.location.hash = "#settings/chat";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
    } finally {
      ledgerMock.enabled = false;
      ledgerMock.count = null;
      intentsMock.enabled = false;
      incidentsSummaryMock.open = 0;
      incidentsSummaryMock.active = 0;
      act(() => root.unmount());
    }
  });

  it("routes CommandPalette page and settings selections inside #work when already on Work", async () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      window.history.replaceState(null, "", "#work/manager");
      await act(async () => root.render(<App />));
      const workShell = container.querySelector("[data-work-shell]")!;
      expect(workShell).not.toBeNull();

      // Open CommandPalette with Cmd+K and pick Tasks.
      await act(async () => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, bubbles: true, cancelable: true }));
      });
      const dialog = container.querySelector('[role="dialog"]')!;
      expect(dialog).not.toBeNull();
      const tasksOption = [...dialog.querySelectorAll("button")].find((b) => b.textContent?.includes("Tasks 任务列表"))!;
      await act(async () => { tasksOption.click(); });
      expect(window.location.hash).toBe("#work/view/tasks");
      expect(container.querySelector("[data-work-shell]")).toBe(workShell);

      // Open CommandPalette again and pick Dashboard -> stays inside #work/view/dashboard.
      await act(async () => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, bubbles: true, cancelable: true }));
      });
      const dashOption = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")].find((b) => b.textContent?.includes("Dashboard 概览"))!;
      await act(async () => { dashOption.click(); });
      expect(window.location.hash).toBe("#work/view/dashboard");
      expect(container.querySelector("[data-work-shell]")).toBe(workShell);

      // Open CommandPalette again and pick a Settings item -> navigates cleanly to top-level #settings/...
      await act(async () => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, bubbles: true, cancelable: true }));
      });
      const settingsOption = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")].find((b) => b.textContent?.includes("设置 · LLM Providers"))!;
      await act(async () => { settingsOption.click(); });
      expect(window.location.hash).toBe("#settings/providers");
      expect(container.querySelector("[data-work-shell]")).toBeNull();
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
      expect(container.textContent).toContain("Settings providers");
    } finally {
      act(() => root.unmount());
    }
  });

  it("renders #employee as a standalone L1 page without WorkTopTabs and redirects legacy #work/view/employee and #work/view/settings hashes", async () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      window.history.replaceState(null, "", "#work/view/employee/governance");
      await act(async () => root.render(<App />));
      expect(window.location.hash).toBe("#employee/governance");
      expect(container.querySelector("[data-employee-shell]")?.textContent).toContain("Employee governance");
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
      expect(container.querySelector("[data-work-shell]")).toBeNull();

      // Legacy #work/view/settings/providers redirects to top-level #settings/providers without WorkTopTabs
      await act(async () => {
        window.location.hash = "#work/view/settings/providers";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(window.location.hash).toBe("#settings/providers");
      expect(container.textContent).toContain("Settings providers");
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();

      // Cmd+, from Work jumps straight to top-level #settings/roles without embedding in Work
      await act(async () => {
        window.location.hash = "#work/manager";
        window.dispatchEvent(new Event("hashchange"));
      });
      expect(container.querySelector("[data-work-shell]")).not.toBeNull();
      await act(async () => {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: ",", metaKey: true, bubbles: true, cancelable: true }));
      });
      expect(window.location.hash).toBe("#settings/roles");
      expect(container.querySelector("[data-work-shell]")).toBeNull();
      expect(container.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
    } finally {
      act(() => root.unmount());
    }
  });

  it("RouteErrorBoundary catches chunk load failures, offers Reload, and clears when resetKey changes", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    const onReload = vi.fn();
    function Boom(): ReactNode {
      throw new Error("Failed to fetch dynamically imported module");
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => {
        root.render(
          <RouteErrorBoundary
            resetKey="tasks"
            title="页面加载失败"
            detail="可能是服务刚刚更新或网络波动，请重新加载页面。"
            reloadLabel="重新加载"
            onReload={onReload}
          >
            <Boom />
          </RouteErrorBoundary>,
        );
      });
      const alert = container.querySelector('[role="alert"]')!;
      expect(alert).not.toBeNull();
      expect(alert.textContent).toContain("页面加载失败");
      expect(alert.textContent).toContain("可能是服务刚刚更新或网络波动");
      const reloadBtn = alert.querySelector<HTMLButtonElement>("button")!;
      expect(reloadBtn.textContent).toBe("重新加载");
      await act(async () => { reloadBtn.click(); });
      expect(onReload).toHaveBeenCalledTimes(1);

      // Navigating to another route (resetKey changes) recovers cleanly without full reload.
      await act(async () => {
        root.render(
          <RouteErrorBoundary
            resetKey="dashboard"
            title="页面加载失败"
            detail="可能是服务刚刚更新或网络波动，请重新加载页面。"
            reloadLabel="重新加载"
            onReload={onReload}
          >
            <div>Recovered route view</div>
          </RouteErrorBoundary>,
        );
      });
      expect(container.querySelector('[role="alert"]')).toBeNull();
      expect(container.textContent).toContain("Recovered route view");
    } finally {
      consoleError.mockRestore();
      act(() => root.unmount());
    }
  });
