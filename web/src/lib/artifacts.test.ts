import { describe, expect, it } from "vitest";
import {
  ARTIFACT_IFRAME_CSP,
  buildSandboxedSrcDoc,
  computeUnifiedLineDiff,
  extractArtifactsFromMarkdown,
  extractArtifactsFromMessages,
  formatArtifactRevisionPrompt,
  parseArtifactCanvas,
  parseArtifactTable,
  parseMermaidGraph,
  sanitizeArtifactHtml,
  tableToCsv,
} from "@/lib/artifacts";

describe("extractArtifactsFromMarkdown & extractArtifactsFromMessages", () => {
  it("extracts explicit artifact fences and recognized language fences with stable identity and version chains", () => {
    const messages = [
      {
        id: "m0",
        role: "user",
        content: "```html\n<div>user snippet should be ignored</div>\n```",
      },
      {
        id: "m1",
        role: "assistant",
        created_at: "2026-10-16T10:00:00Z",
        content: [
          "Here is the initial prototype:",
          '```artifact id="login-card" title="Login Card" type="html"',
          "<div class=\"card\"><h1>Sign in</h1></div>",
          "```",
          "And the architecture:",
          "```mermaid title=\"Request Flow\"",
          "flowchart LR",
          "  A[Client] --> B[API]",
          "```",
        ].join("\n"),
      },
      {
        id: "m2",
        role: "assistant",
        created_at: "2026-10-16T10:02:00Z",
        content: [
          "Updated login card:",
          '```artifact id="login-card" title="Login Card" type="html"',
          "<div class=\"card\"><h1>Welcome Back</h1><button>Continue</button></div>",
          "```",
        ].join("\n"),
      },
    ];

    const catalog = extractArtifactsFromMessages(messages);
    expect(catalog.totalCount).toBe(2);
    expect(catalog.totalVersions).toBe(3);

    const login = catalog.byId.get("login-card");
    expect(login).toBeDefined();
    expect(login!.kind).toBe("html");
    expect(login!.versions).toHaveLength(2);
    expect(login!.versions[0].version).toBe(1);
    expect(login!.versions[1].version).toBe(2);
    expect(login!.latest.content).toContain("Welcome Back");
    expect(login!.latest.suggestedFilename).toBe("login-card.html");

    const flow = catalog.byId.get("mermaid-request-flow");
    expect(flow).toBeDefined();
    expect(flow!.kind).toBe("mermaid");
    expect(flow!.versions).toHaveLength(1);
    expect(flow!.latest.suggestedFilename).toBe("mermaid-request-flow.mmd");

    // User messages are ignored.
    expect(catalog.byMessage.has("m0")).toBe(false);
    expect(catalog.byMessage.get("m1")).toHaveLength(2);
    expect(catalog.byMessage.get("m2")).toHaveLength(1);
  });

  it("extracts svg, csv/table, json-canvas, and large standalone markdown tables while ignoring trivial tables", () => {
    const md = [
      "### Small Summary",
      "| Key | Value |",
      "| --- | --- |",
      "| Status | OK |",
      "",
      "### Latency Benchmarks",
      "| Service | P50 | P99 |",
      "| --- | --- | --- |",
      "| auth | 4ms | 12ms |",
      "| billing | 8ms | 28ms |",
      "| search | 15ms | 49ms |",
      "",
      "```svg title=\"Status Icon\"",
      "<svg viewBox=\"0 0 24 24\"><circle cx=\"12\" cy=\"12\" r=\"10\"/></svg>",
      "```",
      "",
      "```canvas title=\"System Map\"",
      JSON.stringify({
        nodes: [{ id: "n1", type: "text", x: 0, y: 0, width: 200, height: 80, text: "Gateway" }],
        edges: [],
      }),
      "```",
      "",
      "```csv title=\"Quotas\"",
      "tier,rps",
      "free,10",
      "pro,100",
      "```",
    ].join("\n");

    const items = extractArtifactsFromMarkdown(md);
    expect(items.map((i) => i.kind)).toEqual(["table", "svg", "canvas", "table"]);
    expect(items[0].title).toBe("Latency Benchmarks");
    expect(items[0].sourceKind).toBe("markdown-table");
    expect(items[1].suggestedFilename).toBe("svg-status-icon.svg");
    expect(items[2].suggestedFilename).toBe("canvas-system-map.canvas");
    expect(items[3].suggestedFilename).toBe("table-quotas.csv");
  });

  it("chains untitled fences of the same kind as v1 -> v2", () => {
    const catalog = extractArtifactsFromMessages([
      { id: "m1", role: "assistant", content: "```html\n<p>v1</p>\n```" },
      { id: "m2", role: "assistant", content: "```html\n<p>v2</p>\n```" },
    ]);
    expect(catalog.totalCount).toBe(1);
    expect(catalog.groups[0].id).toBe("html");
    expect(catalog.groups[0].versions.map((v) => v.version)).toEqual([1, 2]);
  });
});

describe("computeUnifiedLineDiff", () => {
  it("computes added, removed, and context lines with line numbers", () => {
    const diff = computeUnifiedLineDiff(
      ["line 1", "line 2", "line 3"].join("\n"),
      ["line 1", "line 2 edited", "line 3", "line 4"].join("\n"),
    );
    expect(diff.added).toBe(2);
    expect(diff.removed).toBe(1);
    expect(diff.unchanged).toBe(2);
    expect(diff.unifiedText).toContain("-line 2");
    expect(diff.unifiedText).toContain("+line 2 edited");
    expect(diff.unifiedText).toContain("+line 4");
  });
});

describe("sanitizeArtifactHtml & buildSandboxedSrcDoc", () => {
  it("strips competing CSP, refresh meta, base, external scripts/links, and embedded frames", () => {
    const hostile = [
      '<meta http-equiv="Content-Security-Policy" content="default-src *">',
      '<meta http-equiv="refresh" content="0;url=https://evil.example">',
      '<base href="https://evil.example/">',
      '<link rel="stylesheet" href="https://evil.example/a.css">',
      '<script src="https://evil.example/steal.js"></script>',
      '<iframe src="https://evil.example"></iframe>',
      '<object data="x"></object><embed src="y">',
      "<div id=\"ok\">Safe Content</div>",
      "<script>document.getElementById('ok').dataset.ran = '1';</script>",
    ].join("\n");

    const sanitized = sanitizeArtifactHtml(hostile);
    expect(sanitized).not.toContain("evil.example");
    expect(sanitized).not.toMatch(/<base\b/i);
    expect(sanitized).not.toMatch(/<iframe\b/i);
    expect(sanitized).not.toMatch(/<object\b/i);
    expect(sanitized).not.toMatch(/<embed\b/i);
    expect(sanitized).not.toMatch(/<link\b/i);
    expect(sanitized).toContain("Safe Content");
    expect(sanitized).toContain("dataset.ran");
  });

  it("wraps HTML and SVG with the exact strict CSP meta tag and optional pick bridge", () => {
    const htmlDoc = buildSandboxedSrcDoc(
      { kind: "html", title: "Demo", content: "<main><button id='cta'>Go</button></main>" },
      { theme: "dark", pickToken: "tok123", pickEnabled: true },
    );
    expect(htmlDoc).toContain(`<meta http-equiv="Content-Security-Policy" content="${ARTIFACT_IFRAME_CSP}">`);
    expect(htmlDoc).toContain("looper-artifact-select");
    expect(htmlDoc).toContain("tok123");

    const svgDoc = buildSandboxedSrcDoc(
      { kind: "svg", title: "Icon", content: "<svg><rect width='10' height='10'/></svg>" },
      { theme: "light" },
    );
    expect(svgDoc).toContain(ARTIFACT_IFRAME_CSP);
    expect(svgDoc).toContain("<svg>");
  });

  it("strips HTML comments and never injects CSP inside commented <head> or <html> payloads", () => {
    const commentedHead = buildSandboxedSrcDoc({
      kind: "html",
      title: "Bypass Test 1",
      content: "<!-- <head> --><div>body</div>",
    });
    expect(commentedHead).not.toContain("<!--");
    expect(commentedHead).toMatch(
      /^<!DOCTYPE html>\n<html>\n<head>\n<meta http-equiv="Content-Security-Policy"/,
    );

    const commentedHtml = buildSandboxedSrcDoc({
      kind: "html",
      title: "Bypass Test 2",
      content: "<!-- <html> --><div>body</div>",
    });
    expect(commentedHtml).not.toContain("<!--");
    expect(commentedHtml).toMatch(
      /^<!DOCTYPE html>\n<html>\n<head>\n<meta http-equiv="Content-Security-Policy"/,
    );

    // Fragment mentioning <head> inside body falls through to the guaranteed wrapper shell.
    const bodyHeadFragment = buildSandboxedSrcDoc({
      kind: "html",
      title: "Fragment",
      content: "<div>literal <head> tag later</div>",
    });
    expect(bodyHeadFragment).toMatch(
      /^<!DOCTYPE html>\n<html>\n<head>\n<meta http-equiv="Content-Security-Policy"/,
    );

    // Genuine full HTML document gets CSP immediately after <head>.
    const fullDoc = buildSandboxedSrcDoc({
      kind: "html",
      title: "Full",
      content: "<!DOCTYPE html><html lang='en'><head><title>Real</title></head><body><p>Hi</p></body></html>",
    });
    expect(fullDoc).toMatch(
      /^<!DOCTYPE html><html lang='en'><head>\n<meta http-equiv="Content-Security-Policy"/,
    );
  });
});

describe("parseArtifactTable, parseArtifactCanvas, parseMermaidGraph & revision formatting", () => {
  it("parses pipe tables and quoted CSV and converts back to CSV", () => {
    const csvTable = parseArtifactTable('name,note,score\n"Alpha, Inc","quoted ""ok""",98\nBeta,plain,85');
    expect(csvTable).toEqual({
      headers: ["name", "note", "score"],
      rows: [
        ["Alpha, Inc", 'quoted "ok"', "98"],
        ["Beta", "plain", "85"],
      ],
    });
    expect(tableToCsv(csvTable!)).toContain('"Alpha, Inc"');

    const mdTable = parseArtifactTable("| Col A | Col B |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |");
    expect(mdTable?.headers).toEqual(["Col A", "Col B"]);
    expect(mdTable?.rows).toHaveLength(2);
  });

  it("parses JSON Canvas nodes, edges, and bounding box", () => {
    const parsed = parseArtifactCanvas(
      JSON.stringify({
        nodes: [
          { id: "a", type: "text", x: 100, y: 50, width: 200, height: 80, text: "Node A" },
          { id: "b", type: "file", x: 400, y: 50, width: 200, height: 80, file: "docs/spec.md" },
        ],
        edges: [{ id: "e1", fromNode: "a", toNode: "b", label: "refs" }],
      }),
    );
    expect(parsed).not.toBeNull();
    expect(parsed!.nodes).toHaveLength(2);
    expect(parsed!.edges).toHaveLength(1);
    expect(parsed!.bounds.width).toBeGreaterThanOrEqual(500);
    expect(parseArtifactCanvas("not json")).toBeNull();
  });

  it("parses Mermaid flowchart, sequence, and state diagrams and returns null for unsupported kinds", () => {
    const flow = parseMermaidGraph("flowchart LR\nA[Start] --> B{Check}\nB -->|yes| C((Done))");
    expect(flow?.diagramType).toBe("flowchart");
    if (flow?.diagramType === "flowchart") {
      expect(flow.nodes).toHaveLength(3);
      expect(flow.edges).toHaveLength(2);
      expect(flow.edges[1].label).toBe("yes");
    }

    const seq = parseMermaidGraph("sequenceDiagram\nparticipant U as User\nU->>API: Request\nAPI-->>U: 200 OK");
    expect(seq?.diagramType).toBe("sequence");
    if (seq?.diagramType === "sequence") {
      expect(seq.participants).toHaveLength(2);
      expect(seq.messages).toHaveLength(2);
    }

    const state = parseMermaidGraph("stateDiagram-v2\n[*] --> Idle\nIdle --> Running : start");
    expect(state?.diagramType).toBe("state");

    expect(parseMermaidGraph("gantt\ntitle Unsupported")).toBeNull();
  });

  it("formats structured Point-and-Revise prompt", () => {
    expect(
      formatArtifactRevisionPrompt(
        { id: "login-card", version: 2, title: "Login Card" },
        "button#cta",
        "Make the button full width",
      ),
    ).toBe("[Artifact Revision: login-card v2 @ button#cta] Make the button full width");
  });
});
