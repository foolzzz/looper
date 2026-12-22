// @vitest-environment happy-dom
import fs from "node:fs";
import path from "node:path";
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "@/App";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const realSetTimeout = globalThis.setTimeout.bind(globalThis);

function mockFetchResponse(url: string): unknown {
  if (url === "/api/v1/tasks/page") return { status: "ok", result: { tasks: [], counts: {}, next_before: null } };
  if (url === "/api/v1/operator_chat/targets") return { status: "ok", result: { targets: [{ kind: "manager", id: "manager", can_send: true }] } };
  if (url === "/api/v1/operator_chat/sessions") return { status: "ok", result: { sessions: [] } };
  if (url === "/api/v1/operator_chat/messages") return { status: "ok", result: { messages: [] } };
  if (url === "/api/v1/project_admin/list") return { status: "ok", result: { projects: [] } };
  if (url.includes("/api/v1/ops/gates/list")) {
    return { status: "ok", result: { gates: [], total: 0, limit: 50, offset: 0, next_cursor: null, has_more: false, counts: { open: 0, waiting_user: 0, waiting_planner: 0, closed: 0, all: 0 } } };
  }
  return {};
}

describe("viewport scroll lock", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    window.location.hash = "#work";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => Response.json(mockFetchResponse(String(input)))));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  const settle = async () => {
    const deadline = Date.now() + 10_000;
    while (container.querySelector("[data-page-loading]") && Date.now() < deadline) {
      await act(async () => {
        await new Promise((resolve) => realSetTimeout(resolve, 10));
      });
    }
    for (let i = 0; i < 4; i++) {
      await act(async () => {
        await new Promise((resolve) => realSetTimeout(resolve, 0));
      });
    }
  };

  it("locks html, body, and #root in index.css without document-level scrolling or overscroll", () => {
    const indexCss = fs.readFileSync(path.join(__dirname, "index.css"), "utf8");
    const htmlBodyBlock = /html,\s*body\s*\{([^}]*)\}/m.exec(indexCss)?.[1] ?? "";
    expect(htmlBodyBlock).toContain("height: 100%");
    expect(htmlBodyBlock).toContain("overflow: hidden");
    expect(htmlBodyBlock).toContain("overscroll-behavior: none");

    const rootBlock = /#root\s*\{([^}]*)\}/m.exec(indexCss)?.[1] ?? "";
    expect(rootBlock).toContain("position: relative");
    expect(rootBlock).toContain("max-height: 100dvh");
    expect(rootBlock).toContain("overflow: hidden");
    expect(rootBlock).toContain("overscroll-behavior: none");
  });

  it("establishes relative containment and overflow boundaries across shell, sidebar, main, and route wrappers", async () => {
    window.location.hash = "#work";
    await act(async () => {
      root.render(<App />);
    });
    await settle();

    for (const hash of ["#work", "#tasks", "#settings/providers"]) {
      await act(async () => {
        window.location.hash = hash;
        window.dispatchEvent(new HashChangeEvent("hashchange"));
      });
      await settle();

      const shell = container.firstElementChild as HTMLElement | null;
      expect(shell?.className).toContain("relative");
      expect(shell?.className).toContain("overflow-hidden");
      expect(shell?.className).toContain("overscroll-none");

      const sidebar = container.querySelector<HTMLElement>("#app-sidebar");
      expect(sidebar?.className).toContain("lg:relative");
      expect(sidebar?.className).not.toContain("lg:static");

      const main = container.querySelector<HTMLElement>("main");
      expect(main?.className).toContain("relative");
      expect(main?.className).toContain("overflow-hidden");

      const routeContainer = main?.firstElementChild as HTMLElement | null;
      expect(routeContainer?.className).toContain("relative");
      if (hash === "#work") {
        expect(routeContainer?.className).toContain("overflow-hidden");
      } else {
        expect(routeContainer?.className).toContain("overscroll-contain");
      }
    }
  });

  it("clamps any accidental window scroll offset back to (0, 0)", async () => {
    const scrollToSpy = vi.spyOn(window, "scrollTo").mockImplementation(() => {});
    Object.defineProperty(window, "scrollY", { value: 240, configurable: true });
    Object.defineProperty(window, "scrollX", { value: 0, configurable: true });

    await act(async () => {
      root.render(<App />);
    });
    await settle();

    expect(scrollToSpy).toHaveBeenCalledWith(0, 0);
    scrollToSpy.mockClear();

    await act(async () => {
      window.dispatchEvent(new Event("scroll"));
    });
    expect(scrollToSpy).toHaveBeenCalledWith(0, 0);
  });
});
