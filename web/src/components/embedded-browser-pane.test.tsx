// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EmbeddedBrowserPane,
  type EmbeddedBrowserBridge,
  type EmbeddedBrowserTabEvent,
  type EmbeddedBrowserTabSummary,
  extractValidHostname,
  resolveFrameDataUrl,
} from "@/components/embedded-browser-pane";
import { WorkSplitPane } from "@/components/work-split-pane";
import { applyLocale } from "@/lib/i18n";
import { realtimeHub } from "@/lib/realtime-hub";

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
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ status: "ok", result: { annotations: [], domains: [] } })),
    );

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

  it("renders Web frame stream from backend image_base64 + media_type contract and updates tab title", async () => {
    applyLocale("en");
    expect(
      resolveFrameDataUrl({ image_base64: "iVBORw0KGgo=", media_type: "image/webp" }),
    ).toBe("data:image/webp;base64,iVBORw0KGgo=");
    expect(extractValidHostname("https://app.example.test:8443/settings")).toBe("app.example.test");
    expect(extractValidHostname("not-a-url")).toBe("");

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url) === "/api/v1/browser/embedded_tabs_list") {
          return Response.json({
            status: "ok",
            result: {
              tabs: [
                {
                  tab_id: "ebt_b64_01",
                  worktree_key: "task:t-b64",
                  profile_id: "default",
                  current_url: "http://localhost:3000/checkout",
                  page_title: "",
                  state: "open",
                },
              ],
            },
          });
        }
        if (String(url) === "/api/v1/browser/embedded_frame") {
          return Response.json({
            status: "ok",
            result: {
              tab_id: "ebt_b64_01",
              url: "http://localhost:3000/checkout",
              title: "Checkout Live",
              media_type: "image/png",
              image_base64: "iVBORw0KGgo=",
            },
          });
        }
        if (String(url) === "/api/v1/browser/annotation_list") {
          return Response.json({ status: "ok", result: { annotations: [] } });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(<EmbeddedBrowserPane worktreeKey="task:t-b64" framePollMs={60_000} />);
      });
      const img = host.querySelector("img");
      expect(img?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");
      expect(host.textContent).toContain("Checkout Live");
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it("runs Electron element picker -> Save & Send to Worker -> SSE sync and debounced auto-refresh suppressed in humanControl", async () => {
    applyLocale("en");
    vi.useFakeTimers();

    const sseHandlers = new Map<string, Array<(topic: string, data: Record<string, unknown>) => void>>();
    vi.spyOn(realtimeHub, "subscribe").mockImplementation((topics, handler) => {
      for (const topic of topics) {
        const list = sseHandlers.get(topic) ?? [];
        list.push(handler);
        sseHandlers.set(topic, list);
      }
      return () => {};
    });

    const emitSse = (topic: string, data: Record<string, unknown>) => {
      for (const fn of sseHandlers.get(topic) ?? []) {
        fn(topic, data);
      }
    };

    const tab: EmbeddedBrowserTabSummary = {
      tabId: "ebt_desk_01",
      worktreeKey: "task:t-desk",
      profileId: "default",
      partitionName: "persist:looper-browser-default",
      url: "https://app.example.test/dashboard",
      title: "Dashboard",
      state: "open",
      humanControl: false,
      crashed: false,
    };
    const listeners: Array<(ev: EmbeddedBrowserTabEvent) => void> = [];
    const reloadTab = vi.fn(async () => ({ ok: true }));
    const clearDomainCookies = vi.fn(async () => ({ ok: true, removedCount: 2 }));
    const startElementPicker = vi.fn(async () => ({
      ok: true,
      picked: {
        selectionMode: "element" as const,
        cssSelector: "#save-btn",
        axRole: "button",
        axName: "Save",
        elementTextExcerpt: "Save",
        viewportRect: { x: 20, y: 30, width: 100, height: 36 },
        pageUrl: "https://app.example.test/dashboard",
        pageTitle: "Dashboard",
        cropDataUrl: "data:image/png;base64,iVBORw0KGgo=",
      },
    }));

    const bridge: EmbeddedBrowserBridge = {
      listTabs: vi.fn(async () => [tab]),
      openTab: vi.fn(async () => ({ ok: true, tab })),
      closeTab: vi.fn(async () => ({ ok: true })),
      navigate: vi.fn(async (_id, url) => ({ ok: true, url })),
      reloadTab,
      syncBounds: vi.fn(async () => ({ ok: true })),
      setHumanControl: vi.fn(async () => ({ ok: true })),
      importChromeCookies: vi.fn(async () => ({ ok: true, domains: [] })),
      clearDomainCookies,
      startElementPicker,
      cancelElementPicker: vi.fn(async () => ({ ok: true })),
      onTabEvent: (cb) => {
        listeners.push(cb);
        return () => {};
      },
    };
    (window as unknown as { looperDesktop?: { embeddedBrowser: EmbeddedBrowserBridge } }).looperDesktop = {
      embeddedBrowser: bridge,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ status: "ok", result: { annotations: [], domains: [] } })),
    );

    let annotationListCalls = 0;
    const createdPayloads: Array<Record<string, unknown>> = [];
    const injectPayloads: Array<Record<string, unknown>> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        if (String(url) === "/api/v1/browser/annotation_list") {
          annotationListCalls += 1;
          return Response.json({ status: "ok", result: { annotations: [] } });
        }
        if (String(url) === "/api/v1/browser/annotation_create") {
          createdPayloads.push(body);
          return Response.json({
            status: "ok",
            result: {
              annotation: {
                annotation_id: "bta_live_1",
                tab_id: tab.tabId,
                worktree_key: tab.worktreeKey,
                session_key: null,
                selection_mode: "element",
                page_url: tab.url,
                page_title: tab.title,
                css_selector: "#save-btn",
                ax_role: "button",
                ax_name: "Save",
                snapshot_ref: null,
                element_text_excerpt: "Save",
                viewport_rect: { x: 20, y: 30, width: 100, height: 36 },
                crop_screenshot_path: "",
                severity: "ux",
                comment_text: body.comment_text,
                status: "open",
                created_by: "operator",
                consumed_by_session: null,
                consumed_by_dispatch: null,
                consumed_at: null,
                created_at: "2026-12-28T10:00:00Z",
                updated_at: "2026-12-28T10:00:00Z",
              },
            },
          });
        }
        if (String(url) === "/api/v1/browser/annotation_inject") {
          injectPayloads.push(body);
          return Response.json({
            status: "ok",
            result: {
              injected_count: 1,
              annotation_ids: ["bta_live_1"],
              delivery_channel: "live_worker",
              target_dispatch_id: "lw_1",
              target_task_id: "t-desk",
              target_session_key: "sess-1",
              consumed_at: "2026-12-28T10:00:01Z",
              message_preview: "[OPERATOR PAGE ANNOTATIONS]",
            },
          });
        }
        if (String(url) === "/api/v1/browser/cookie_import_list") {
          return Response.json({
            status: "ok",
            result: {
              domains: [{ domain: "app.example.test", count: 3, updated_at: "2026-12-28T09:00:00Z" }],
            },
          });
        }
        if (String(url) === "/api/v1/browser/cookie_import_clear") {
          return Response.json({ status: "ok", result: { cleared_domains: [body.domain] } });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(<EmbeddedBrowserPane worktreeKey="task:t-desk" taskId="t-desk" />);
      });

      // 1) Start element picker -> composer appears -> Save & Send to Worker.
      const annotateBtn = host.querySelector("[data-annotate-trigger]") as HTMLButtonElement;
      await act(async () => {
        annotateBtn.click();
      });
      expect(startElementPicker).toHaveBeenCalledWith("ebt_desk_01", "element");
      expect(host.querySelector("[data-page-annotation-composer]")).not.toBeNull();

      const textarea = host.querySelector("[data-page-annotation-composer] textarea") as HTMLTextAreaElement;
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
        setter.call(textarea, "Make button wider");
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
      });

      const sendBtn = host.querySelector("[data-annotation-save-and-send]") as HTMLButtonElement;
      await act(async () => {
        sendBtn.click();
      });
      expect(createdPayloads).toHaveLength(1);
      expect(injectPayloads).toHaveLength(1);
      expect(host.querySelector("[data-embedded-browser-notice]")?.textContent).toContain("Live Worker");

      // 2) SSE browser.annotation_updated triggers annotation refresh.
      const beforeSseCalls = annotationListCalls;
      await act(async () => {
        emitSse("browser.annotation_updated", { worktree_key: "task:t-desk", tab_id: "ebt_desk_01", action: "injected" });
      });
      expect(annotationListCalls).toBeGreaterThan(beforeSseCalls);

      // 3) Worker fix completion triggers debounced auto-refresh (800ms).
      await act(async () => {
        emitSse("task.activity", { task_id: "t-desk", kind: "worker_completed" });
        vi.advanceTimersByTime(850);
      });
      expect(reloadTab).toHaveBeenCalledTimes(1);

      // 4) Human takeover suppresses auto-refresh (0 spurious reloads).
      await act(async () => {
        for (const fn of listeners) {
          fn({ type: "human-control-changed", tabId: tab.tabId, active: true });
        }
      });
      await act(async () => {
        emitSse("task.activity", { task_id: "t-desk", kind: "worker_completed" });
        vi.advanceTimersByTime(1000);
      });
      expect(reloadTab).toHaveBeenCalledTimes(1);

      // 5) Cookie panel auto-prefills hostname and supports clearing domain cookies.
      await act(async () => {
        (host.querySelector("[data-cookie-import-trigger]") as HTMLButtonElement).click();
      });
      const domainInput = host.querySelector('input[aria-label="Allowed domains"]') as HTMLInputElement;
      expect(domainInput.value).toBe("app.example.test");
      const clearBtn = host.querySelector('[data-cookie-clear="app.example.test"]') as HTMLButtonElement;
      await act(async () => {
        clearBtn.click();
      });
      expect(clearDomainCookies).toHaveBeenCalledWith("default", "app.example.test");
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});
