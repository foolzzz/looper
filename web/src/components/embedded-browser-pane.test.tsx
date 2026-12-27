// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EmbeddedBrowserPane,
  type EmbeddedBrowserBridge,
  type EmbeddedBrowserTabEvent,
  type EmbeddedBrowserTabSummary,
} from "@/components/embedded-browser-pane";
import { WorkSplitPane } from "@/components/work-split-pane";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => {
  window.localStorage.clear();
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("EmbeddedBrowserPane", () => {
  it("runs in Electron desktop host mode, syncs bounds, handles human takeover, and imports Chrome cookies", async () => {
    applyLocale("en");
    const tab: EmbeddedBrowserTabSummary = {
      tabId: "ebt_aabbccddeeff",
      worktreeKey: "task:t-1",
      profileId: "default",
      partitionName: "persist:looper-browser-default",
      url: "http://localhost:3000",
      title: "Local App",
      state: "open",
      humanControl: false,
      crashed: false,
    };
    const listeners: Array<(ev: EmbeddedBrowserTabEvent) => void> = [];
    const syncBoundsCalls: Array<{ tabId: string; visible: boolean }> = [];
    const importCalls: Array<{ profileId: string; allowedDomains: string[] }> = [];
    const handbackCalls: Array<{ tabId: string; active: boolean }> = [];

    const bridge: EmbeddedBrowserBridge = {
      listTabs: vi.fn(async () => [tab]),
      openTab: vi.fn(async () => ({ ok: true, tab })),
      closeTab: vi.fn(async () => ({ ok: true })),
      navigate: vi.fn(async (_id, url) => ({ ok: true, url })),
      syncBounds: vi.fn(async (req) => {
        syncBoundsCalls.push({ tabId: req.tabId, visible: req.visible });
        return { ok: true };
      }),
      setHumanControl: vi.fn(async (tabId, active) => {
        handbackCalls.push({ tabId, active });
        return { ok: true };
      }),
      importChromeCookies: vi.fn(async (req) => {
        importCalls.push({ profileId: req.profileId, allowedDomains: req.allowedDomains });
        return {
          ok: true,
          domains: [{ domain: "app.example.test", count: 2, cookieNames: ["sid", "csrf"] }],
        };
      }),
      onTabEvent: (cb) => {
        listeners.push(cb);
        return () => {};
      },
    };

    (window as unknown as { looperDesktop?: { embeddedBrowser: EmbeddedBrowserBridge } }).looperDesktop = {
      embeddedBrowser: bridge,
    };

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(<EmbeddedBrowserPane worktreeKey="task:t-1" />);
      });

      expect(host.querySelector("[data-embedded-browser-slot]")).not.toBeNull();
      expect(host.textContent).toContain("Desktop Native");
      expect(syncBoundsCalls.length).toBeGreaterThan(0);

      // Simulate human takeover event from Electron host.
      await act(async () => {
        for (const fn of listeners) {
          fn({ type: "human-control-changed", tabId: tab.tabId, active: true });
        }
      });
      expect(host.querySelector("[data-human-control-banner]")).not.toBeNull();

      // Click hand back to Agent.
      const handbackBtn = host.querySelector("[data-handback-control]") as HTMLButtonElement;
      await act(async () => {
        handbackBtn.click();
      });
      expect(handbackCalls).toEqual([{ tabId: tab.tabId, active: false }]);

      // Open cookie import panel and submit explicit domain.
      const cookieBtn = host.querySelector("[data-cookie-import-trigger]") as HTMLButtonElement;
      await act(async () => {
        cookieBtn.click();
      });
      const domainInput = host.querySelector('input[aria-label="Allowed domains"]') as HTMLInputElement;
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
        setter.call(domainInput, "app.example.test");
        domainInput.dispatchEvent(new Event("input", { bubbles: true }));
      });
      const submitImportBtn = Array.from(host.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Import / Refresh"),
      ) as HTMLButtonElement;
      await act(async () => {
        submitImportBtn.click();
      });
      expect(importCalls).toEqual([{ profileId: "default", allowedDomains: ["app.example.test"] }]);
      expect(host.textContent).toContain("Imported 2 domain-scoped cookie(s)");
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
    // Unmounting must hide the native Electron view.
    expect(syncBoundsCalls[syncBoundsCalls.length - 1]?.visible).toBe(false);
  });

  it("degrades to Web frame stream when desktop bridge is absent and stops polling when unmounted", async () => {
    applyLocale("en");
    vi.useFakeTimers();
    let frameRequests = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url) === "/api/v1/browser/embedded_tabs_list") {
          return Response.json({
            status: "ok",
            result: {
              tabs: [
                {
                  tab_id: "ebt_112233445566",
                  worktree_key: "task:t-2",
                  profile_id: "default",
                  current_url: "https://app.example.test",
                  page_title: "Example",
                  state: "open",
                },
              ],
            },
          });
        }
        if (String(url) === "/api/v1/browser/embedded_frame") {
          frameRequests += 1;
          return Response.json({
            status: "ok",
            result: {
              tab_id: "ebt_112233445566",
              image_data_url: "data:image/png;base64,iVBORw0KGgo=",
              captured_at: "2026-12-27T00:00:00Z",
            },
          });
        }
        return Response.json({ status: "ok", result: { entries: [] } });
      }),
    );

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<EmbeddedBrowserPane worktreeKey="task:t-2" framePollMs={1000} />);
    });

    expect(host.querySelector("[data-embedded-browser-web-fallback]")).not.toBeNull();
    expect(host.querySelector("img")?.getAttribute("src")).toContain("data:image/png;base64,");
    const countWhileMounted = frameRequests;
    expect(countWhileMounted).toBeGreaterThanOrEqual(1);

    await act(async () => root.unmount());
    host.remove();

    // Advance timers after unmount: 0 idle background frame requests!
    await act(async () => {
      vi.advanceTimersByTime(5000);
    });
    expect(frameRequests).toBe(countWhileMounted);
  });

  it("hides the Browser tab in WorkSplitPane by default (default-off guard) and shows it when enabled", async () => {
    applyLocale("en");
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(
          <WorkSplitPane
            taskId="t-default-off"
            left={<div>chat</div>}
            activeTab="files"
            onTabChange={() => {}}
            onClose={() => {}}
            renderRight={(tab) => <div>{tab}</div>}
          />,
        );
      });
      expect(host.querySelector('[data-split-tab="browser"]')).toBeNull();

      await act(async () => {
        root.render(
          <WorkSplitPane
            taskId="t-enabled"
            embeddedBrowserEnabled
            left={<div>chat</div>}
            activeTab="files"
            onTabChange={() => {}}
            onClose={() => {}}
            renderRight={(tab) => <div>{tab}</div>}
          />,
        );
      });
      expect(host.querySelector('[data-split-tab="browser"]')).not.toBeNull();
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});
