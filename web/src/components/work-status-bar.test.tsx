// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProviderPoolAccount } from "@/lib/api";

const apiMocks = vi.hoisted(() => ({
  fetchProviderPoolAccounts: vi.fn<() => Promise<ProviderPoolAccount[]>>(),
  pollPoolUsage: vi.fn<(params: { provider_id?: string; account_id?: string }) => Promise<ProviderPoolAccount[]>>(),
  clearPoolCooldown: vi.fn<(accountId: string) => Promise<ProviderPoolAccount>>(),
  fetchGates: vi.fn<() => Promise<{ counts: { waiting_user: number } }>>(),
}));

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchProviderPoolAccounts: apiMocks.fetchProviderPoolAccounts,
  pollPoolUsage: apiMocks.pollPoolUsage,
  clearPoolCooldown: apiMocks.clearPoolCooldown,
  fetchGates: apiMocks.fetchGates,
}));

vi.mock("@/lib/api-leads", () => ({
  intentsSettingsGet: vi.fn(async () => ({ enabled: false, subscriptions: [] })),
}));
vi.mock("@/components/sidebar", () => ({
  Sidebar: ({ hidden }: { hidden?: boolean }) => (
    <aside data-test-sidebar="" data-hidden={hidden ? "true" : "false"}>
      Sidebar
    </aside>
  ),
  SIDEBAR_ID: "sidebar",
}));
vi.mock("@/components/claude-check-banner", () => ({ ClaudeCheckBanner: () => null }));
vi.mock("@/components/drain-banner", () => ({ DrainBanner: () => null }));
vi.mock("@/components/degraded-banner", () => ({ DegradedBanner: () => null }));
vi.mock("@/lib/session", () => ({ useSessionEnded: () => false }));
vi.mock("@/lib/use-ledger", () => ({
  LedgerProvider: ({ children }: { children: ReactNode }) => children,
  useLedger: () => ({
    enabled: false,
    count: null,
    stale: false,
    error: null,
    revision: 0,
    refresh: vi.fn(),
    changed: vi.fn(),
  }),
}));
vi.mock("@/pages/dashboard", () => ({ DashboardPage: () => <div>Dashboard view</div> }));
vi.mock("@/pages/work", () => ({
  WorkPage: ({ sub }: { sub: string }) => <div data-test-work="">Work {sub}</div>,
}));
vi.mock("@/pages/tasks", () => ({ TasksPage: () => <div>Tasks view</div> }));
vi.mock("@/pages/gates", () => ({ GatesPage: () => <div>Gates view</div> }));
vi.mock("@/pages/settings", () => ({ SettingsPage: () => <div>Settings view</div> }));

import App from "@/App";
import { LOCALE_STORAGE_KEY } from "@/lib/i18n";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { summarizeRuntimePools, WorkStatusBar } from "./work-status-bar";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeAccount(overrides: Partial<ProviderPoolAccount> & { account_id: string; runtime_type: ProviderPoolAccount["runtime_type"] }): ProviderPoolAccount {
  return {
    provider_id: `prov-${overrides.runtime_type}`,
    label: overrides.account_id,
    email_hint: `${overrides.account_id}@example.com`,
    auth_slot: "default",
    status: "active",
    priority: 100,
    last_used_at: null,
    last_quota_polled_at: "2026-10-15T10:00:00Z",
    last_error: "",
    created_at: "2026-10-15T00:00:00Z",
    cooldowns: [],
    windows: [],
    ...overrides,
  };
}

async function flushMicrotasks() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("WorkStatusBar", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    document.documentElement.lang = "zh-CN";
    window.history.replaceState(null, "", "/#work/manager");
    apiMocks.fetchProviderPoolAccounts.mockResolvedValue([]);
    apiMocks.pollPoolUsage.mockResolvedValue([]);
    apiMocks.fetchGates.mockResolvedValue({ counts: { waiting_user: 0 } });
  });

  afterEach(() => {
    window.history.replaceState(null, "", "/#work/manager");
  });

  it("groups pooled accounts across AGY, Codex, and Grok and calculates remaining % and status tones", async () => {
    const accounts: ProviderPoolAccount[] = [
      // AGY: two active accounts — account 1 has bottleneck 20%, account 2 has bottleneck 80% -> best active headroom 80% (healthy)
      makeAccount({
        account_id: "agy-1",
        runtime_type: "agy",
        label: "AGY Primary",
        priority: 10,
        windows: [
          {
            window_name: "agy_5h",
            quota_group: "gemini",
            status: "warning",
            utilization: 0.8,
            resets_at: null,
            window_minutes: 300,
            source: "api",
            observed_at: null,
          },
        ],
      }),
      makeAccount({
        account_id: "agy-2",
        runtime_type: "agy",
        label: "AGY Backup",
        priority: 20,
        windows: [
          {
            window_name: "agy_5h",
            quota_group: "gemini",
            status: "allowed",
            utilization: 0.2,
            resets_at: null,
            window_minutes: 300,
            source: "api",
            observed_at: null,
          },
          {
            window_name: "agy_daily",
            quota_group: "3p",
            status: "allowed",
            utilization: 0.1,
            resets_at: null,
            window_minutes: 1440,
            source: "api",
            observed_at: null,
          },
        ],
      }),
      // Codex: active and 25% remaining (<=30% -> amber warning)
      makeAccount({
        account_id: "codex-1",
        runtime_type: "codex",
        label: "Codex Main",
        windows: [
          {
            window_name: "codex_5h",
            quota_group: "all",
            status: "warning",
            utilization: 0.75,
            resets_at: null,
            window_minutes: 300,
            source: "api",
            observed_at: null,
          },
        ],
      }),
      // Grok: active and 99% remaining (green healthy)
      makeAccount({
        account_id: "grok-1",
        runtime_type: "grok",
        label: "Grok Pool",
        windows: [
          {
            window_name: "grok_session",
            quota_group: "all",
            status: "allowed",
            utilization: 0.01,
            resets_at: null,
            window_minutes: 60,
            source: "api",
            observed_at: null,
          },
        ],
      }),
      // Claude: signed out (red critical, —)
      makeAccount({
        account_id: "claude-1",
        runtime_type: "claude-code",
        label: "Claude Expired",
        status: "signed_out",
        windows: [],
      }),
    ];
    apiMocks.fetchProviderPoolAccounts.mockResolvedValue(accounts);

    // Pure summary unit assertions as well.
    const summaries = summarizeRuntimePools(accounts);
    expect(summaries.map((s) => [s.label, s.remainingPct, s.tone])).toEqual([
      ["AGY", 80, "healthy"],
      ["Claude", null, "critical"],
      ["Codex", 25, "warning"],
      ["Grok", 99, "healthy"],
    ]);

    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const agyPill = host.querySelector<HTMLButtonElement>('[data-quota-pill="agy"]')!;
      const claudePill = host.querySelector<HTMLButtonElement>('[data-quota-pill="claude-code"]')!;
      const codexPill = host.querySelector<HTMLButtonElement>('[data-quota-pill="codex"]')!;
      const grokPill = host.querySelector<HTMLButtonElement>('[data-quota-pill="grok"]')!;

      expect(agyPill.textContent).toContain("AGY");
      expect(agyPill.textContent).toContain("80%");
      expect(agyPill.dataset.statusTone).toBe("healthy");

      expect(claudePill.textContent).toContain("Claude");
      expect(claudePill.textContent).toContain("—");
      expect(claudePill.dataset.statusTone).toBe("critical");

      expect(codexPill.textContent).toContain("Codex");
      expect(codexPill.textContent).toContain("25%");
      expect(codexPill.dataset.statusTone).toBe("warning");

      expect(grokPill.textContent).toContain("Grok");
      expect(grokPill.textContent).toContain("99%");
      expect(grokPill.dataset.statusTone).toBe("healthy");
    } finally {
      act(() => root.unmount());
    }
  });

  it("opens popover, supports 1-click refresh, 1-click clear cooldown, settings navigation, and closes on outside click or Escape", async () => {
    const cooledAccount = makeAccount({
      account_id: "agy-cool",
      runtime_type: "agy",
      label: "AGY Work",
      email_hint: "work***@example.com",
      cooldowns: [
        {
          quota_group: "gemini",
          reason: "rate_limited",
          cooldown_until: "2026-10-15T11:00:00Z",
          until_known: true,
          backoff_step: 1,
        },
      ],
      windows: [
        {
          window_name: "agy_5h",
          quota_group: "gemini",
          status: "warning",
          utilization: 0.4,
          resets_at: null,
          window_minutes: 300,
          source: "api",
          observed_at: null,
        },
      ],
    });
    const refreshedAccount: ProviderPoolAccount = {
      ...cooledAccount,
      windows: [
        {
          ...cooledAccount.windows[0],
          utilization: 0.1,
          status: "allowed",
        },
      ],
    };
    const clearedAccount: ProviderPoolAccount = {
      ...refreshedAccount,
      cooldowns: [],
    };

    apiMocks.fetchProviderPoolAccounts.mockResolvedValue([cooledAccount]);
    apiMocks.pollPoolUsage.mockResolvedValue([refreshedAccount]);
    apiMocks.clearPoolCooldown.mockResolvedValue(clearedAccount);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const pill = host.querySelector<HTMLButtonElement>('[data-quota-pill="agy"]')!;
      expect(pill.dataset.statusTone).toBe("warning");
      expect(pill.textContent).toContain("60%");

      // Open popover.
      await act(async () => pill.click());
      const dialog = host.querySelector<HTMLElement>('[role="dialog"][data-quota-popover="agy"]')!;
      expect(dialog).not.toBeNull();
      expect(dialog.textContent).toContain("AGY Work");
      expect(dialog.textContent).toContain("work***@example.com");
      expect(dialog.textContent).toContain("冷却中");
      expect(dialog.textContent).toContain("剩余 60% (40% used)");

      // 1-click Refresh on account.
      const refreshBtn = dialog.querySelector<HTMLButtonElement>('[data-refresh-account="agy-cool"]')!;
      await act(async () => refreshBtn.click());
      await flushMicrotasks();
      expect(apiMocks.pollPoolUsage).toHaveBeenCalledWith({ account_id: "agy-cool" });
      expect(dialog.textContent).toContain("剩余 90% (10% used)");
      expect(pill.textContent).toContain("90%");

      // 1-click Clear Cooldown.
      const clearBtn = dialog.querySelector<HTMLButtonElement>('[data-clear-cooldown="agy-cool"]')!;
      await act(async () => clearBtn.click());
      await flushMicrotasks();
      expect(apiMocks.clearPoolCooldown).toHaveBeenCalledWith("agy-cool");
      expect(dialog.querySelector('[data-clear-cooldown="agy-cool"]')).toBeNull();
      expect(pill.dataset.statusTone).toBe("healthy");

      // Close on Escape.
      await act(async () => {
        document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      });
      expect(host.querySelector('[role="dialog"]')).toBeNull();

      // Re-open and close on outside click.
      await act(async () => pill.click());
      expect(host.querySelector('[role="dialog"]')).not.toBeNull();
      await act(async () => {
        document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      });
      expect(host.querySelector('[role="dialog"]')).toBeNull();

      // Re-open and click Manage provider pool -> navigates to #settings/providers and closes popover.
      await act(async () => pill.click());
      const settingsBtn = host.querySelector<HTMLButtonElement>('[data-open-providers-settings]')!;
      await act(async () => settingsBtn.click());
      expect(window.location.hash).toBe("#settings/providers");
      expect(host.querySelector('[role="dialog"]')).toBeNull();

      // Global quota refresh button calls pollPoolUsage({}).
      apiMocks.pollPoolUsage.mockClear();
      apiMocks.pollPoolUsage.mockResolvedValue([clearedAccount]);
      const globalRefreshBtn = host.querySelector<HTMLButtonElement>('[data-global-quota-refresh]')!;
      await act(async () => globalRefreshBtn.click());
      await flushMicrotasks();
      expect(apiMocks.pollPoolUsage).toHaveBeenCalledWith({});
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });

  it("shows waiting gates pill when count > 0 and navigates to #work/view/gates", async () => {
    apiMocks.fetchGates.mockResolvedValue({ counts: { waiting_user: 3 } });

    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const gatesPill = host.querySelector<HTMLButtonElement>('[data-waiting-gates-pill]')!;
      expect(gatesPill).not.toBeNull();
      expect(gatesPill.textContent).toContain("待审批 3");

      await act(async () => gatesPill.click());
      expect(window.location.hash).toBe("#work/view/gates");
    } finally {
      act(() => root.unmount());
    }
  });

  it("toggles locale between zh and en and updates status bar labels immediately", async () => {
    apiMocks.fetchGates.mockResolvedValue({ counts: { waiting_user: 2 } });

    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const toggleBtn = host.querySelector<HTMLButtonElement>('[data-status-locale-toggle]')!;
      expect(toggleBtn.textContent).toContain("中文");
      expect(host.querySelector('[data-waiting-gates-pill]')?.textContent).toContain("待审批 2");

      await act(async () => toggleBtn.click());
      expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en");
      expect(toggleBtn.textContent).toContain("EN");
      expect(host.querySelector('[data-waiting-gates-pill]')?.textContent).toContain("Gates 2");

      await act(async () => toggleBtn.click());
      expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("zh");
      expect(toggleBtn.textContent).toContain("中文");
      expect(host.querySelector('[data-waiting-gates-pill]')?.textContent).toContain("待审批 2");
    } finally {
      act(() => root.unmount());
    }
  });

  it("degrades gracefully when provider pool is empty or API rejects", async () => {
    apiMocks.fetchProviderPoolAccounts.mockRejectedValue(new Error("404 Not Found"));
    apiMocks.fetchGates.mockResolvedValue({ counts: { waiting_user: 0 } });

    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const footer = host.querySelector('footer[role="contentinfo"]');
      expect(footer).not.toBeNull();
      expect(host.querySelectorAll('[data-quota-pill]').length).toBe(0);
      expect(host.querySelector('[data-global-quota-refresh]')).toBeNull();
      expect(host.querySelector('[data-waiting-gates-pill]')).toBeNull();
      expect(host.querySelector('[data-status-locale-toggle]')).not.toBeNull();
    } finally {
      act(() => root.unmount());
    }
  });

  it("handles edge cases in summarizeRuntimePools: 0% critical, no windows polled, paused accounts, and rejected windows", () => {
    const summaries = summarizeRuntimePools([
      makeAccount({
        account_id: "agy-zero",
        runtime_type: "agy",
        windows: [
          {
            window_name: "agy_5h",
            quota_group: "gemini",
            status: "rejected",
            utilization: null,
            resets_at: null,
            window_minutes: 300,
            source: "api",
            observed_at: null,
          },
        ],
      }),
      makeAccount({
        account_id: "codex-empty",
        runtime_type: "codex",
        status: "active",
        windows: [],
      }),
      makeAccount({
        account_id: "grok-paused",
        runtime_type: "grok",
        status: "paused",
        windows: [
          {
            window_name: "grok_session",
            quota_group: "all",
            status: "allowed",
            utilization: 0.1,
            resets_at: null,
            window_minutes: 60,
            source: "api",
            observed_at: null,
          },
        ],
      }),
    ]);

    expect(summaries.map((s) => [s.runtime, s.remainingPct, s.tone])).toEqual([
      ["agy", 0, "critical"],
      ["codex", null, "healthy"],
      ["grok", null, "warning"],
    ]);
  });

  it("hides Sidebar and WorkTopTabs chrome in App when ?popout=1 is present while keeping WorkStatusBar", async () => {
    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      // Normal mode: Sidebar, WorkTopTabs, and WorkStatusBar are all present.
      window.history.replaceState(null, "", "/#work/task/task-1");
      await act(async () => root.render(<App />));
      await flushMicrotasks();
      expect(host.querySelector('[data-test-sidebar]')).not.toBeNull();
      expect(host.querySelector('[role="tablist"][aria-label="工作台视图"]')).not.toBeNull();
      expect(host.querySelector('footer[data-work-status-bar]')).not.toBeNull();
    } finally {
      act(() => root.unmount());
    }

    const popoutHost = document.createElement("div");
    const popoutRoot = createRoot(popoutHost);
    try {
      // Pop-out mode: ?popout=1 hides Sidebar and WorkTopTabs while preserving main content & WorkStatusBar.
      window.history.replaceState(null, "", "/?popout=1#work/task/task-1");
      await act(async () => popoutRoot.render(<App />));
      await flushMicrotasks();
      expect(popoutHost.querySelector('[data-test-sidebar]')).toBeNull();
      expect(popoutHost.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
      expect(popoutHost.textContent).toContain("Work task/task-1");
      expect(popoutHost.querySelector('footer[data-work-status-bar]')).not.toBeNull();
    } finally {
      act(() => popoutRoot.unmount());
    }
  });

  it("renders a subtle account rotation pill in the status bar with hover detail and rotated badge in popover", async () => {
    const accounts: ProviderPoolAccount[] = [
      makeAccount({
        account_id: "agy-primary",
        runtime_type: "agy",
        label: "AGY Main",
        priority: 10,
        cooldowns: [
          {
            quota_group: "gemini",
            reason: "rate_limited",
            cooldown_until: "2026-10-16T02:00:00Z",
            until_known: true,
            backoff_step: 1,
          },
        ],
      }),
      makeAccount({
        account_id: "agy-backup",
        runtime_type: "agy",
        label: "AGY Backup",
        priority: 20,
        last_used_at: "2026-10-16T01:30:00Z",
        windows: [
          {
            window_name: "agy_5h",
            quota_group: "gemini",
            status: "allowed",
            utilization: 0.15,
            resets_at: null,
            window_minutes: 300,
            source: "api",
            observed_at: null,
          },
        ],
      }),
    ];
    apiMocks.fetchProviderPoolAccounts.mockResolvedValue(accounts);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WaitingGatesProvider>
            <WorkStatusBar />
          </WaitingGatesProvider>,
        );
      });
      await flushMicrotasks();

      const rotationPill = host.querySelector<HTMLButtonElement>('[data-account-rotation-pill="agy"]')!;
      expect(rotationPill).not.toBeNull();
      expect(rotationPill.dataset.rotationMode).toBe("rotated");
      expect(rotationPill.textContent).toContain("AGY Backup");
      expect(rotationPill.getAttribute("title")).toContain("AGY Main");
      expect(rotationPill.getAttribute("title")).toContain("AGY Backup");

      // Clicking the subtle rotation pill opens the existing quota popover showing rotated active badge.
      await act(async () => rotationPill.click());
      const dialog = host.querySelector<HTMLElement>('[data-quota-popover="agy"]')!;
      expect(dialog).not.toBeNull();
      expect(dialog.textContent).toContain("已轮转使用");

      // Switching to EN updates tooltip and popover badge.
      const toggleBtn = host.querySelector<HTMLButtonElement>('[data-status-locale-toggle]')!;
      await act(async () => toggleBtn.click());
      expect(rotationPill.getAttribute("title")).toContain("AGY Pool auto-rotated");
      expect(dialog.textContent).toContain("Rotated active");
    } finally {
      act(() => root.unmount());
      host.remove();
    }
  });
});
