// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LegacyViewBanner, legacyBannerStorageKey } from "@/components/legacy-view-banner";
import { WorkItemsPage } from "@/pages/work-items";
import { AutomationsPage } from "@/pages/automations";
import { applyLocale } from "@/lib/i18n";
import { V1Error } from "@/lib/v1";

vi.mock("@/lib/api-work-items", async (original) => {
  const actual = await original<typeof import("@/lib/api-work-items")>();
  return {
    ...actual,
    listWorkItems: vi.fn(),
    listAutomations: vi.fn(),
    listAutomationRuns: vi.fn(),
  };
});

vi.mock("@/lib/use-waiting-gates", () => ({
  useWaitingGates: () => 3,
}));

vi.mock("@/lib/use-ledger", () => ({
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

import { listAutomationRuns, listAutomations, listWorkItems } from "@/lib/api-work-items";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  window.localStorage.clear();
  applyLocale("zh");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.clearAllMocks();
});

describe("LegacyViewBanner", () => {
  it("renders migration link, persists dismissal in localStorage, and supports zh/en", async () => {
    await act(async () => {
      root.render(
        <LegacyViewBanner
          view="gates"
          targetHref="#work-items"
          titleZh="门禁已整合至统一 Work Items 视图。"
          titleEn="User Gates are now unified in Work Items."
          actionZh="前往查看"
          actionEn="Open Work Items"
        />,
      );
    });

    const banner = host.querySelector('[data-legacy-view-banner="gates"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain("门禁已整合至统一 Work Items 视图。");
    expect(banner?.querySelector('a[href="#work-items"]')?.textContent).toContain("前往查看");

    // Switch to English
    await act(async () => {
      applyLocale("en");
    });
    expect(host.querySelector('[data-legacy-view-banner="gates"]')?.textContent).toContain(
      "User Gates are now unified in Work Items.",
    );

    // Dismiss and verify persistence
    const dismissBtn = host.querySelector<HTMLButtonElement>('[data-legacy-banner-dismiss="gates"]')!;
    await act(async () => {
      dismissBtn.click();
    });
    expect(host.querySelector('[data-legacy-view-banner="gates"]')).toBeNull();
    expect(window.localStorage.getItem(legacyBannerStorageKey("gates"))).toBe("true");

    // Re-mounting stays dismissed
    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(
        <LegacyViewBanner
          view="gates"
          targetHref="#work-items"
          titleZh="门禁已整合至统一 Work Items 视图。"
          titleEn="User Gates are now unified in Work Items."
          actionZh="前往查看"
          actionEn="Open Work Items"
        />,
      );
    });
    expect(host.querySelector('[data-legacy-view-banner="gates"]')).toBeNull();
  });
});

describe("WorkItemsPage", () => {
  it("renders grouped work items, supports status filter query updates, and handles 404 gracefully", async () => {
    vi.mocked(listWorkItems).mockResolvedValueOnce({
      items: [
        {
          item_id: "wi-1",
          title: "Approve release plan",
          summary: "Check staging metrics",
          status: "needs_you",
          version: 1,
          manager_id: "manager",
          project_id: null,
          kind: "decision",
          priority: 1,
          wake_at: null,
          wake_source_kind: null,
          wake_reason: null,
          needs_you_question: "Ship v2.18.0?",
          needs_you_options: ["Ship", "Hold"],
          created_at: "2026-12-28T00:00:00Z",
          updated_at: "2026-12-28T00:00:00Z",
        } as never,
        {
          item_id: "wi-2",
          title: "Build dashboard bundle",
          summary: "Running vite build",
          status: "in_progress",
          version: 2,
          manager_id: "manager",
          project_id: null,
          kind: "task",
          priority: 2,
          wake_at: null,
          wake_source_kind: null,
          wake_reason: null,
          created_at: "2026-12-28T00:00:00Z",
          updated_at: "2026-12-28T00:00:00Z",
        } as never,
      ],
      total: 2,
    } as never);

    const onQuery = vi.fn();
    await act(async () => {
      root.render(<WorkItemsPage query="" onQuery={onQuery} />);
    });

    expect(host.querySelector("[data-work-items-page]")).not.toBeNull();
    expect(host.textContent).toContain("Approve release plan");
    expect(host.textContent).toContain("Build dashboard bundle");
    expect(host.querySelector('a[href="#gates"]')?.textContent).toContain("3");

    const needsYouFilter = host.querySelector<HTMLButtonElement>('[data-work-items-filter="needs_you"]')!;
    await act(async () => {
      needsYouFilter.click();
    });
    expect(onQuery).toHaveBeenCalledWith("status=needs_you");

    // 404 unavailable degrades gracefully without alert role
    vi.mocked(listWorkItems).mockRejectedValueOnce(new V1Error(404, "not_found", "no POST /api/v1/work_items/list"));
    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(<WorkItemsPage query="" onQuery={onQuery} />);
    });
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('a[href="#gates"]')).not.toBeNull();
  });
});

describe("AutomationsPage", () => {
  it("renders AutomationsPanel, keeps Legacy Schedules collapsed by default, and degrades cleanly on 404", async () => {
    vi.mocked(listAutomations).mockResolvedValueOnce({ automations: [] } as never);
    vi.mocked(listAutomationRuns).mockResolvedValueOnce({ runs: [] } as never);

    await act(async () => {
      root.render(<AutomationsPage />);
    });

    expect(host.querySelector("[data-automations-page]")).not.toBeNull();
    expect(host.querySelector("[data-automations-panel]")).not.toBeNull();
    expect(host.querySelector('a[href="#schedules"]')).toBeNull();

    const toggle = host.querySelector<HTMLButtonElement>("[data-legacy-schedules-toggle]")!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    await act(async () => {
      toggle.click();
    });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(host.querySelector('a[href="#schedules"]')).not.toBeNull();

    // 404 unavailable renders fallback card
    vi.mocked(listAutomations).mockRejectedValueOnce(new V1Error(404, "not_found", "no POST /api/v1/automations/list"));
    vi.mocked(listAutomationRuns).mockRejectedValueOnce(new V1Error(404, "not_found", "no POST /api/v1/automations/runs_list"));
    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(<AutomationsPage />);
    });
    expect(host.querySelector("[data-automations-panel-unavailable]")).not.toBeNull();
    expect(host.querySelector('a[href="#schedules"]')).not.toBeNull();
  });
});
