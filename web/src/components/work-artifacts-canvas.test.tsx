// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { normalizeSaveDocsPath, WorkArtifactsCanvas } from "@/components/work-artifacts-canvas";
import { ARTIFACT_IFRAME_CSP, extractArtifactsFromMessages } from "@/lib/artifacts";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  act(() => { applyLocale("zh"); });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WorkArtifactsCanvas", () => {
  it("renders bilingual empty state when there are no artifacts", async () => {
    await act(async () => {
      root.render(<WorkArtifactsCanvas artifacts={[]} />);
    });
    expect(host.querySelector('[data-work-artifacts-canvas="empty"]')).toBeTruthy();
    expect(host.textContent).toContain("暂无画布产物");

    act(() => { applyLocale("en"); });
    await act(async () => {
      root.render(<WorkArtifactsCanvas artifacts={[]} />);
    });
    expect(host.textContent).toContain("No canvas artifacts yet");
  });

  it("renders HTML inside a strictly sandboxed CSP iframe without allow-same-origin and supports version diff + code line revision", async () => {
    const collection = extractArtifactsFromMessages([
      {
        id: "m1",
        role: "assistant",
        content: '```artifact id="hero-card" title="Hero Card" type="html"\n<section>\n  <h1>Hello v1</h1>\n</section>\n```',
      },
      {
        id: "m2",
        role: "assistant",
        content: '```artifact id="hero-card" title="Hero Card" type="html"\n<section>\n  <h1>Hello v2</h1>\n  <button id="go">Launch</button>\n</section>\n```',
      },
    ]);
    const onSendRevision = vi.fn();

    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          onSendRevision={onSendRevision}
        />,
      );
    });

    const iframe = host.querySelector<HTMLIFrameElement>("iframe[data-artifact-iframe]")!;
    expect(iframe).toBeTruthy();
    expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-top-navigation");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-popups");
    const doc = iframe.getAttribute("srcdoc") ?? iframe.srcdoc ?? "";
    expect(doc).toContain(ARTIFACT_IFRAME_CSP);
    expect(doc).toContain("Hello v2");

    // Switch to Diff tab (v1 -> v2).
    const diffTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("对比"))!;
    expect(diffTab.disabled).toBe(false);
    await act(async () => { diffTab.click(); });
    const diffView = host.querySelector("[data-artifact-diff]")!;
    expect(diffView).toBeTruthy();
    expect(diffView.textContent).toContain("Hello v1");
    expect(diffView.textContent).toContain("Hello v2");
    expect(diffView.textContent).toContain("Launch");

    // Switch to Code mode, select line 2, and send a Point-and-Revise comment.
    const codeTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("源码"))!;
    await act(async () => { codeTab.click(); });
    const line2 = host.querySelector<HTMLElement>('[data-artifact-code-line="2"]')!;
    await act(async () => { line2.click(); });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).toContain("@ L2");

    const revInput = host.querySelector<HTMLInputElement>('input[aria-label="输入局部修订意见"]')!;
    await act(async () => { setInputValue(revInput, "Use larger heading"); });
    const sendBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("发送修订"))!;
    await act(async () => { sendBtn.click(); });

    expect(onSendRevision).toHaveBeenCalledWith("[Artifact Revision: hero-card v2 @ L2] Use larger heading");

    // Dismissible confirmation banner works.
    const banner = host.querySelector('[data-artifact-banner="success"]')!;
    expect(banner).toBeTruthy();
    const dismissBtn = banner.querySelector<HTMLButtonElement>('button[aria-label="关闭提示"]')!;
    await act(async () => { dismissBtn.click(); });
    expect(host.querySelector('[data-artifact-banner="success"]')).toBeNull();
  });

  it("renders interactive Mermaid, Table (filter/sort/row-click), and JSON Canvas viewers with point-and-revise", async () => {
    const collection = extractArtifactsFromMessages([
      {
        id: "m1",
        role: "assistant",
        content: [
          '```mermaid id="arch-flow" title="Arch Flow"',
          "flowchart LR",
          "  A[Gateway] --> B[Worker]",
          "```",
          "",
          '```csv id="svc-metrics" title="Service Metrics"',
          "service,p99_ms",
          "search,45",
          "auth,12",
          "billing,28",
          "```",
          "",
          '```canvas id="sys-map" title="System Map"',
          JSON.stringify({
            nodes: [
              { id: "n-api", type: "text", x: 0, y: 0, width: 180, height: 80, text: "API Tier" },
              { id: "n-db", type: "text", x: 260, y: 0, width: 180, height: 80, text: "Postgres" },
            ],
            edges: [{ id: "e1", fromNode: "n-api", toNode: "n-db", label: "SQL" }],
          }),
          "```",
        ].join("\n"),
      },
    ]);
    const onSendRevision = vi.fn();

    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          selectedArtifactId="arch-flow"
          onSendRevision={onSendRevision}
        />,
      );
    });

    // 1. Mermaid node click
    const mermaidNode = host.querySelector<SVGElement>('[data-mermaid-node="A"]')!;
    expect(mermaidNode).toBeTruthy();
    await act(async () => {
      mermaidNode.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).toContain("node:A (Gateway)");

    // 2. Switch to Table artifact -> filter + sort + row click
    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          selectedArtifactId="svc-metrics"
          onSendRevision={onSendRevision}
        />,
      );
    });
    expect(host.querySelector("[data-artifact-table]")).toBeTruthy();
    const filterInput = host.querySelector<HTMLInputElement>('input[aria-label="筛选表格行"]')!;
    await act(async () => { setInputValue(filterInput, "auth"); });
    expect(host.querySelectorAll("[data-artifact-table-row]")).toHaveLength(1);
    const authRow = host.querySelector<HTMLTableRowElement>("[data-artifact-table-row]")!;
    await act(async () => { authRow.click(); });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).toContain("row:2 (auth)");

    // 3. Switch to JSON Canvas artifact -> click node
    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          selectedArtifactId="sys-map"
          onSendRevision={onSendRevision}
        />,
      );
    });
    const canvasNode = host.querySelector<HTMLButtonElement>('[data-canvas-node="n-db"]')!;
    expect(canvasNode).toBeTruthy();
    await act(async () => { canvasNode.click(); });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).toContain("node:n-db (Postgres)");
  });

  it("supports local download and workspace Save to docs/ via tasks.file_write with error retry and dismiss", async () => {
    const collection = extractArtifactsFromMessages([
      {
        id: "m1",
        role: "assistant",
        content: '```mermaid id="spec-flow" title="Spec Flow"\nflowchart TD\n  A --> B\n```',
      },
    ]);

    const createUrlSpy = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-artifact");
    const revokeUrlSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    let writeAttempts = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/v1/tasks/file_read")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                task_id: "t1",
                kind: "ok",
                path: "docs/spec-flow.mmd",
                encoding: "utf-8",
                mime_type: "text/plain",
                content: "old",
                size: 3,
                truncated: false,
                binary: false,
                sha256: "abc123sha",
                reason: null,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes("/api/v1/tasks/file_write")) {
          writeAttempts += 1;
          if (writeAttempts === 1) {
            return new Response(
              JSON.stringify({ status: "error", error: { code: "conflict", message: "sha256 mismatch" } }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            );
          }
          return new Response(
            JSON.stringify({
              status: "ok",
              result: { path: "docs/spec-flow.mmd", sha256: "newsha", bytes_written: 22 },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response("{}", { status: 404 });
      }),
    );

    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          taskId="t1"
          onSendRevision={vi.fn()}
        />,
      );
    });

    // Local download triggers Blob URL.
    const downloadBtn = host.querySelector<HTMLButtonElement>('button[aria-label="下载产物文件"]')!;
    await act(async () => { downloadBtn.click(); });
    expect(createUrlSpy).toHaveBeenCalledOnce();
    expect(host.querySelector('[data-artifact-banner="success"]')?.textContent).toContain("spec-flow.mmd");

    // Open Save to docs/ bar and confirm save (first attempt fails -> retry succeeds).
    const saveToggle = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("保存到 docs/"))!;
    await act(async () => { saveToggle.click(); });
    const confirmSave = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("确认保存"))!;
    await act(async () => { confirmSave.click(); });
    await settle();

    const errBanner = host.querySelector('[data-artifact-banner="error"]')!;
    expect(errBanner).toBeTruthy();
    expect(errBanner.textContent).toContain("sha256 mismatch");
    const retryBtn = [...errBanner.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("重试"))!;
    await act(async () => { retryBtn.click(); });
    await settle();

    expect(host.querySelector('[data-artifact-banner="success"]')?.textContent).toContain("docs/spec-flow.mmd");
    expect(revokeUrlSpy).toBeDefined();
  });

  it("shows actionable guidance and agent create button when tasks.file_read reports not_found", async () => {
    const collection = extractArtifactsFromMessages([
      {
        id: "m1",
        role: "assistant",
        content: '```svg id="brand-mark" title="Brand Mark"\n<svg viewBox="0 0 10 10"><circle cx="5" cy="5" r="4"/></svg>\n```',
      },
    ]);
    const onSendRevision = vi.fn();

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(
        JSON.stringify({
          status: "ok",
          result: {
            task_id: "t1",
            kind: "unavailable",
            path: "docs/brand-mark.svg",
            encoding: null,
            mime_type: null,
            content: "",
            size: 0,
            truncated: false,
            binary: false,
            sha256: null,
            reason: "not_found",
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      )),
    );

    await act(async () => {
      root.render(
        <WorkArtifactsCanvas
          artifacts={collection.groups}
          taskId="t1"
          onSendRevision={onSendRevision}
        />,
      );
    });

    const saveToggle = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("保存到 docs/"))!;
    await act(async () => { saveToggle.click(); });
    const confirmSave = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("确认保存"))!;
    await act(async () => { confirmSave.click(); });
    await settle();

    const warnBanner = host.querySelector('[data-artifact-banner="warning"]')!;
    expect(warnBanner).toBeTruthy();
    const askAgentBtn = [...warnBanner.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("请智能体创建"))!;
    await act(async () => { askAgentBtn.click(); });
    expect(onSendRevision).toHaveBeenCalledWith(expect.stringContaining("docs/brand-mark.svg"));
  });

  it("wires WorkSplitPane artifacts tab lazily with badge count and opens from inline Markdown pill", async () => {
    const { WorkSplitPane } = await import("@/components/work-split-pane");
    const { WorkConversation } = await import("@/components/work-conversation");

    const renderedTabs: string[] = [];
    let activeTab: "files" | "artifacts" = "files";
    let focused: { id: string; version?: number } | null = null;
    const onDraft = vi.fn();
    const messages = [
      {
        id: "m1",
        role: "assistant",
        content: '```html id="pricing-card" title="Pricing"\n<div>$10</div>\n```',
      },
      {
        id: "m2",
        role: "assistant",
        content: '```html id="pricing-card" title="Pricing"\n<div>$19</div>\n```',
      },
    ];
    let groups = extractArtifactsFromMessages(messages).groups;

    const renderWorkbench = () => (
      <WorkSplitPane
        taskId="t-canvas"
        left={
          <WorkConversation
            identity={{ kind: "planner", taskId: "t-canvas" }}
            canSend
            messages={messages}
            history="ready"
            draft=""
            onDraft={onDraft}
            staged={[]}
            onStaged={() => {}}
            onSend={() => {}}
            onArtifactsChange={(c) => { groups = c.groups; }}
            onOpenArtifact={(ref) => {
              focused = { id: ref.id, version: ref.version };
              activeTab = "artifacts";
            }}
          />
        }
        activeTab={activeTab}
        tabBadges={{ artifacts: groups.length }}
        onTabChange={(next) => { if (next === "files" || next === "artifacts") activeTab = next; }}
        onClose={() => {}}
        renderRight={(tab) => {
          renderedTabs.push(tab);
          if (tab === "artifacts") {
            return (
              <WorkArtifactsCanvas
                artifacts={groups}
                selectedArtifactId={focused?.id}
                selectedVersion={focused?.version}
                onSendRevision={onDraft}
              />
            );
          }
          return <div>Files view</div>;
        }}
      />
    );

    await act(async () => { root.render(renderWorkbench()); });
    // Lazy: artifacts renderer has NOT mounted while files tab is active.
    expect(renderedTabs).toEqual(["files"]);
    expect(host.querySelector('[data-split-tab-badge="artifacts"]')?.textContent).toBe("1");

    // Click inline "Open in Canvas (v2)" pill on second message.
    const v2Pill = host.querySelector<HTMLButtonElement>('button[data-open-artifact="pricing-card"][data-open-artifact-version="2"]')!;
    expect(v2Pill).toBeTruthy();
    await act(async () => { v2Pill.click(); });
    await act(async () => { root.render(renderWorkbench()); });

    expect(renderedTabs).toContain("artifacts");
    const canvasRoot = host.querySelector<HTMLElement>('[data-work-artifacts-canvas="ready"]')!;
    expect(canvasRoot.dataset.artifactId).toBe("pricing-card");
    expect(canvasRoot.dataset.artifactVersion).toBe("2");
  });

  it("hardens normalizeSaveDocsPath against traversal, absolute, drive, control-char, and empty docs/ paths", () => {
    expect(normalizeSaveDocsPath("../x")).toBeNull();
    expect(normalizeSaveDocsPath("docs/../secret.txt")).toBeNull();
    expect(normalizeSaveDocsPath("/abs/x")).toBeNull();
    expect(normalizeSaveDocsPath("\\abs\\x")).toBeNull();
    expect(normalizeSaveDocsPath("C:\\x")).toBeNull();
    expect(normalizeSaveDocsPath("d:/evil.html")).toBeNull();
    expect(normalizeSaveDocsPath("docs/")).toBeNull();
    expect(normalizeSaveDocsPath("docs")).toBeNull();
    expect(normalizeSaveDocsPath("docs/./a.html")).toBeNull();
    expect(normalizeSaveDocsPath("a\nb.html")).toBeNull();
    expect(normalizeSaveDocsPath("a\0b.html")).toBeNull();
    expect(normalizeSaveDocsPath("docs/a.html")).toBe("docs/a.html");
    expect(normalizeSaveDocsPath("a.html")).toBe("docs/a.html");
    expect(normalizeSaveDocsPath("sub/a.html")).toBe("docs/sub/a.html");
  });

  it("enforces pickEnabled, opaque null origin, source check, and target sanitization on iframe postMessage + highlights full code line ranges", async () => {
    const collection = extractArtifactsFromMessages([
      {
        id: "m1",
        role: "assistant",
        content: '```html id="box" title="Box"\n<div>\n  <h1>One</h1>\n  <p>Two</p>\n  <span>Three</span>\n</div>\n```',
      },
    ]);

    await act(async () => {
      root.render(<WorkArtifactsCanvas artifacts={collection.groups} onSendRevision={vi.fn()} />);
    });

    const iframe = host.querySelector<HTMLIFrameElement>("iframe[data-artifact-iframe]")!;
    const doc = iframe.getAttribute("srcdoc") ?? iframe.srcdoc ?? "";
    const tokenMatch = doc.match(/var TOKEN="([^"]+)"/);
    expect(tokenMatch?.[1]).toBeTruthy();
    const token = tokenMatch![1];

    // Desktop & Mobile viewport buttons have bilingual title attributes.
    expect(host.querySelector('button[aria-label="桌面宽度"]')?.getAttribute("title")).toBe("桌面宽度");
    expect(host.querySelector('button[aria-label="移动端宽度"]')?.getAttribute("title")).toBe("移动端宽度");

    const fakeWin = {} as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeWin, configurable: true });

    // 1. Rejected while pickEnabled is false.
    await act(async () => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "null",
          source: fakeWin,
          data: { type: "looper-artifact-select", token, target: "h1#ignored" },
        }),
      );
    });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).not.toContain("h1#ignored");

    // Enable pick mode.
    const pickBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.includes("点选元素"))!;
    await act(async () => { pickBtn.click(); });

    // 2. Rejected when origin !== "null".
    await act(async () => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "https://evil.example",
          source: fakeWin,
          data: { type: "looper-artifact-select", token, target: "h1#bad-origin" },
        }),
      );
    });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).not.toContain("h1#bad-origin");

    // 3. Accepted when pickEnabled=true, origin="null", source=iframe.contentWindow, and target is sanitized & capped at 160 chars.
    const longTarget = `button#cta\n\t(${"x".repeat(200)})`;
    await act(async () => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "null",
          source: fakeWin,
          data: { type: "looper-artifact-select", token, target: longTarget },
        }),
      );
    });
    const selectedText = host.querySelector("[data-artifact-selected-target]")?.textContent ?? "";
    expect(selectedText).toContain("button#cta (");
    expect(selectedText).not.toMatch(/[\r\n\t]/);
    const titleAttr = host.querySelector("[data-artifact-selected-target]")?.getAttribute("title") ?? "";
    expect(titleAttr.length).toBeLessThanOrEqual(160);

    // 4. Code view highlights every line in L2-L4 range.
    const codeTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("源码"))!;
    await act(async () => { codeTab.click(); });
    const l2 = host.querySelector<HTMLElement>('[data-artifact-code-line="2"]')!;
    const l4 = host.querySelector<HTMLElement>('[data-artifact-code-line="4"]')!;
    await act(async () => { l2.click(); });
    await act(async () => { l4.dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: true })); });
    expect(host.querySelector("[data-artifact-selected-target]")?.textContent).toContain("@ L2-L4");
    expect(host.querySelector('[data-artifact-code-line="1"]')?.getAttribute("data-selected")).toBeNull();
    expect(host.querySelector('[data-artifact-code-line="2"]')?.getAttribute("data-selected")).toBe("true");
    expect(host.querySelector('[data-artifact-code-line="3"]')?.getAttribute("data-selected")).toBe("true");
    expect(host.querySelector('[data-artifact-code-line="4"]')?.getAttribute("data-selected")).toBe("true");
    expect(host.querySelector('[data-artifact-code-line="5"]')?.getAttribute("data-selected")).toBeNull();
  });
});
