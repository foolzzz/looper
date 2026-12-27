// @vitest-environment happy-dom
import { act } from "react";
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InlineVisualCard } from "./inline-visual-card";
import { Markdown } from "./markdown";
import type { InlineVisualSpec } from "@/lib/inline-visuals";

describe("InlineVisualCard", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  const baseSpec: InlineVisualSpec = {
    visualId: "vis-cost-1",
    kind: "cost_review",
    title: "7天成本复盘",
    html: '<div class="lv-card">Cost $1.23</div>',
    initialHeight: 300,
    source: "fence",
  };

  it("renders a strict sandboxed iframe without allow-same-origin and toggles source/collapse", () => {
    const onOpenArtifact = vi.fn();
    act(() => {
      root.render(<InlineVisualCard spec={baseSpec} onOpenArtifact={onOpenArtifact} />);
    });

    const iframe = host.querySelector("iframe") as HTMLIFrameElement | null;
    expect(iframe).not.toBeNull();
    expect(iframe?.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe?.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(iframe?.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(iframe?.getAttribute("srcdoc")).toContain("connect-src 'none'");
    expect(iframe?.style.height).toBe("300px");

    // Source is collapsed by default (UX attention de-noising).
    expect(host.querySelector("[data-inline-visual-source]")).toBeNull();

    // Toggle source visibility.
    const sourceBtn = host.querySelector("[data-inline-visual-source-toggle]") as HTMLButtonElement;
    act(() => sourceBtn.click());
    expect(host.querySelector("[data-inline-visual-source]")?.textContent).toContain("Cost $1.23");

    // Expand to Artifacts Canvas button works.
    const canvasBtn = host.querySelector("[data-inline-visual-expand-canvas]") as HTMLButtonElement;
    act(() => canvasBtn.click());
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: "vis-cost-1",
      title: "7天成本复盘",
      kind: "html",
      version: 1,
    });

    // Collapse hides iframe.
    const collapseBtn = host.querySelector("[data-inline-visual-collapse]") as HTMLButtonElement;
    act(() => collapseBtn.click());
    expect(host.querySelector("iframe")).toBeNull();
  });

  it("renders a streaming skeleton placeholder for unclosed visual blocks", () => {
    act(() => {
      root.render(<InlineVisualCard spec={{ ...baseSpec, unclosed: true }} />);
    });

    expect(host.querySelector('[data-inline-visual-skeleton="vis-cost-1"]')).not.toBeNull();
    expect(host.querySelector("iframe")).toBeNull();
  });

  it("ignores postMessage resize events from wrong source or wrong token", () => {
    act(() => {
      root.render(<InlineVisualCard spec={baseSpec} />);
    });
    const iframe = host.querySelector("iframe") as HTMLIFrameElement;
    expect(iframe.style.height).toBe("300px");

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "looper-visual:resize", token: "forged", height: 600 },
          source: window,
        }),
      );
    });
    expect(iframe.style.height).toBe("300px");
  });

  it("gates looper-visual rendering in Markdown behind inlineVisualsEnabled (default-off)", () => {
    const md = [
      '```looper-visual {"kind":"cost_review","title":"Weekly Cost","height":240}',
      '<div class="lv-card">Total $4.20</div>',
      "```",
      "",
      '::looper-visual{kind="chart" title="Token Split" template="bar_comparison" height="220"}',
    ].join("\n");

    // Default-off: no iframe rendered.
    act(() => {
      root.render(<Markdown>{md}</Markdown>);
    });
    expect(host.querySelector("iframe")).toBeNull();

    // Enabled: both fence and directive render sandboxed InlineVisualCard iframes.
    act(() => {
      root.render(<Markdown inlineVisualsEnabled>{md}</Markdown>);
    });
    const iframes = host.querySelectorAll("iframe");
    expect(iframes).toHaveLength(2);
    expect(iframes[0].getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframes[1].getAttribute("sandbox")).toBe("allow-scripts");
  });
});
