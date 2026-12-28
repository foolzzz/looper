import { describe, expect, it } from "vitest";
import {
  buildSafeShellVisualSrcDoc,
  extractInlineVisualBlocks,
  parseSafeVisualResizeEvent,
  sanitizeShellVisualHtml,
  SHELL_VISUAL_IFRAME_CSP,
  SHELL_VISUAL_MAX_HEIGHT,
  SHELL_VISUAL_MIN_HEIGHT,
} from "./inline-visual-bridge";

describe("inline-visual-bridge", () => {
  it("extracts fenced looper-visual blocks and preserves surrounding text", () => {
    const md = [
      "Here is the cost breakdown:",
      '```looper-visual {"kind":"cost_review","title":"Weekly Cost","height":300}',
      "<div class=\"lv-card\">Total $1.20</div>",
      "```",
      "Done.",
    ].join("\n");

    const res = extractInlineVisualBlocks(md);
    expect(res.cleanText).toBe("Here is the cost breakdown:\nDone.");
    expect(res.blocks).toHaveLength(1);
    expect(res.blocks[0]).toMatchObject({
      kind: "cost_review",
      title: "Weekly Cost",
      initialHeight: 300,
      source: "fence",
      unclosed: false,
    });
    expect(res.blocks[0].html).toContain("Total $1.20");
  });

  it("marks unclosed streaming blocks with unclosed=true", () => {
    const md = 'Intro\n```looper-visual title="Streaming Chart"\n<div>partial';
    const res = extractInlineVisualBlocks(md);
    expect(res.blocks).toHaveLength(1);
    expect(res.blocks[0].unclosed).toBe(true);
    expect(res.blocks[0].title).toBe("Streaming Chart");
  });

  it("extracts <looper-visual> XML tags and ::looper-visual directives", () => {
    const md = [
      '<looper-visual kind="kpi" title="Loop Health" height="220"><p>OK</p></looper-visual>',
      '::looper-visual{kind="chart" title="Savings" template="bar_comparison" height="180"}',
    ].join("\n");

    const res = extractInlineVisualBlocks(md);
    expect(res.blocks).toHaveLength(2);
    expect(res.blocks[0]).toMatchObject({ kind: "kpi", title: "Loop Health", source: "tag", unclosed: false });
    expect(res.blocks[1]).toMatchObject({ kind: "chart", title: "Savings", source: "directive" });
  });

  it("strips CSP meta overrides, nested iframes, external URLs, and javascript: URIs", () => {
    const hostile = [
      '<meta http-equiv="Content-Security-Policy" content="default-src *">',
      '<base href="https://evil.example/">',
      '<iframe src="https://evil.example/frame"></iframe>',
      '<a href="javascript:alert(1)">click</a>',
      '<img src="https://evil.example/pixel.png">',
      '<style>@import url("https://evil.example/a.css"); body { background: url(https://evil.example/b.png); }</style>',
      "<p>Safe Content</p>",
    ].join("\n");

    const sanitized = sanitizeShellVisualHtml(hostile);
    expect(sanitized).not.toContain("evil.example");
    expect(sanitized).not.toContain("javascript:");
    expect(sanitized).not.toContain("<iframe");
    expect(sanitized).not.toContain("<base");
    expect(sanitized).not.toContain("http-equiv");
    expect(sanitized).toContain("<p>Safe Content</p>");
  });

  it("builds strict CSP srcdoc with theme attribute and resize token", () => {
    const srcdoc = buildSafeShellVisualSrcDoc(
      { title: "Metrics", html: "<div>42%</div>" },
      { theme: "light", token: "tok_abc123" },
    );

    expect(srcdoc).toContain(`<meta http-equiv="Content-Security-Policy" content="${SHELL_VISUAL_IFRAME_CSP}">`);
    expect(srcdoc).toContain('<html data-theme="light">');
    expect(srcdoc).toContain('"tok_abc123"');
    expect(srcdoc).toContain("<div>42%</div>");
  });

  it("validates resize postMessage token and clamps height to [120, 560]", () => {
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "tok1", height: 320 }, "tok1")).toBe(320);
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "tok1", height: 40 }, "tok1")).toBe(
      SHELL_VISUAL_MIN_HEIGHT,
    );
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "tok1", height: 9999 }, "tok1")).toBe(
      SHELL_VISUAL_MAX_HEIGHT,
    );

    // Reject wrong token, wrong type, invalid height
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "wrong", height: 300 }, "tok1")).toBeNull();
    expect(parseSafeVisualResizeEvent({ type: "other:event", token: "tok1", height: 300 }, "tok1")).toBeNull();
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "tok1", height: -10 }, "tok1")).toBeNull();
    expect(parseSafeVisualResizeEvent({ type: "looper-visual:resize", token: "tok1", height: Number.NaN }, "tok1")).toBeNull();
    expect(parseSafeVisualResizeEvent(null, "tok1")).toBeNull();
  });
});
