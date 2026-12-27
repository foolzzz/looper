import { describe, expect, it } from "vitest";
import {
  buildInlineVisualSrcDoc,
  clampInlineVisualHeight,
  extractInlineVisualsFromMarkdown,
  INLINE_VISUAL_IFRAME_CSP,
  INLINE_VISUAL_MAX_HEIGHT,
  INLINE_VISUAL_MIN_HEIGHT,
  parseInlineVisualDirective,
  parseInlineVisualFenceHeader,
  parseInlineVisualResizeMessage,
  sanitizeInlineVisualHtml,
} from "./inline-visuals";

describe("inline-visuals", () => {
  it("clamps heights strictly into [120, 720]", () => {
    expect(clampInlineVisualHeight(50)).toBe(INLINE_VISUAL_MIN_HEIGHT);
    expect(clampInlineVisualHeight(1400)).toBe(INLINE_VISUAL_MAX_HEIGHT);
    expect(clampInlineVisualHeight(320.4)).toBe(320);
    expect(clampInlineVisualHeight("400")).toBe(400);
    expect(clampInlineVisualHeight("invalid")).toBe(280);
  });

  it("parses JSON and key=value looper-visual fence headers", () => {
    const jsonHeader = parseInlineVisualFenceHeader(
      'looper-visual {"kind":"cost_review","title":"7天成本与一次通过率复盘","height":320}',
    );
    expect(jsonHeader).toMatchObject({
      kind: "cost_review",
      title: "7天成本与一次通过率复盘",
      height: 320,
    });

    const kvHeader = parseInlineVisualFenceHeader(
      'looper-visual kind="chart" title="Token 成本对比" height="900"',
    );
    expect(kvHeader).toMatchObject({
      kind: "chart",
      title: "Token 成本对比",
      height: 720,
    });

    expect(parseInlineVisualFenceHeader("typescript")).toBeNull();
  });

  it("parses single-line ::looper-visual directive with built-in template", () => {
    const spec = parseInlineVisualDirective(
      '::looper-visual{kind="chart" title="Token 成本对比" template="bar_comparison" height="280"}',
    );
    expect(spec).not.toBeNull();
    expect(spec?.kind).toBe("chart");
    expect(spec?.title).toBe("Token 成本对比");
    expect(spec?.initialHeight).toBe(280);
    expect(spec?.html).toContain("lv-bar-track");
  });

  it("extracts closed and streaming unclosed looper-visual blocks from markdown", () => {
    const md = [
      "Summary before.",
      '```looper-visual {"kind":"architecture","title":"Topology","height":300}',
      '<div class="lv-card">Hello</div>',
      "```",
      '::looper-visual{kind="chart" title="Cost" template="kpi_summary" height="200"}',
      '```looper-visual {"kind":"html","title":"Streaming Card"}',
      "<div>partial",
    ].join("\n");

    const specs = extractInlineVisualsFromMarkdown(md);
    expect(specs).toHaveLength(3);
    expect(specs[0]).toMatchObject({ kind: "architecture", title: "Topology", unclosed: false });
    expect(specs[1]).toMatchObject({ kind: "chart", title: "Cost", source: "directive" });
    expect(specs[2]).toMatchObject({ kind: "html", title: "Streaming Card", unclosed: true });
  });

  it("sanitizes XSS, external scripts/stylesheets, nested iframes, and external CSS URLs", () => {
    const dirty = [
      "<!-- <head> -->",
      '<meta http-equiv="Content-Security-Policy" content="default-src *">',
      '<meta http-equiv="refresh" content="0;url=https://evil.example">',
      '<base href="https://evil.example/">',
      '<link rel="stylesheet" href="https://evil.example/a.css">',
      '<script src="https://evil.example/x.js"></script>',
      '<iframe src="https://evil.example"></iframe>',
      '<a href="javascript:alert(1)">click</a>',
      '<style>@import url("https://evil.example/b.css"); .x{background:url(https://evil.example/p.png);}</style>',
      '<div class="lv-card">Safe Content</div>',
    ].join("\n");

    const clean = sanitizeInlineVisualHtml(dirty);
    expect(clean).not.toContain("evil.example");
    expect(clean).not.toContain("javascript:");
    expect(clean).not.toContain("<iframe");
    expect(clean).not.toContain("<base");
    expect(clean).not.toContain("<link");
    expect(clean).toContain("Safe Content");
  });

  it("builds strict CSP srcDoc with host theme tokens and nonce bridge", () => {
    const doc = buildInlineVisualSrcDoc(
      { title: "Cost Review", html: '<div class="lv-card">OK</div>' },
      { theme: "dark", token: "tok_123" },
    );
    expect(doc).toContain(`<meta http-equiv="Content-Security-Policy" content="${INLINE_VISUAL_IFRAME_CSP}">`);
    expect(doc).toContain("connect-src 'none'");
    expect(doc).toContain('data-theme="dark"');
    expect(doc).toContain("--lv-bg:");
    expect(doc).toContain("--lv-accent:");
    expect(doc).toContain('"tok_123"');
    expect(doc).toContain("looper-visual:resize");
    expect(doc).toContain("looper-visual:theme");
  });

  it("rejects unauthorized or malformed postMessage resize payloads", () => {
    expect(parseInlineVisualResizeMessage({ type: "looper-visual:resize", token: "tok_ok", height: 420 }, "tok_ok")).toBe(420);
    expect(parseInlineVisualResizeMessage({ type: "looper-visual:resize", token: "tok_ok", height: 9999 }, "tok_ok")).toBe(720);
    expect(parseInlineVisualResizeMessage({ type: "looper-visual:resize", token: "tok_ok", height: 40 }, "tok_ok")).toBe(120);
    expect(parseInlineVisualResizeMessage({ type: "looper-visual:resize", token: "wrong", height: 420 }, "tok_ok")).toBeNull();
    expect(parseInlineVisualResizeMessage({ type: "other", token: "tok_ok", height: 420 }, "tok_ok")).toBeNull();
    expect(parseInlineVisualResizeMessage({ type: "looper-visual:resize", token: "tok_ok", height: -5 }, "tok_ok")).toBeNull();
  });
});
