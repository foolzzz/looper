// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const markdownRenderCalls = vi.hoisted(() => ({ contents: [] as string[] }));

vi.mock("react-markdown", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-markdown")>();
  const RealMarkdown = actual.default;
  const SpyMarkdown: typeof RealMarkdown = (props) => {
    markdownRenderCalls.contents.push(String(props.children ?? ""));
    return RealMarkdown(props);
  };
  return { ...actual, default: SpyMarkdown };
});

import { Markdown, splitMarkdownTopLevelBlocks } from "@/components/markdown";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("splitMarkdownTopLevelBlocks", () => {
  it("splits headings, paragraphs, lists, blockquotes, tables, and fenced code blocks", () => {
    const doc = [
      "# Heading One",
      "",
      "Intro paragraph line 1",
      "Intro paragraph line 2",
      "",
      "- item 1",
      "- item 2",
      "",
      "> Quoted note",
      "",
      "| Col A | Col B |",
      "| --- | --- |",
      "| 1 | 2 |",
      "",
      "```ts",
      "const x = 1;",
      "```",
    ].join("\n");

    const blocks = splitMarkdownTopLevelBlocks(doc);
    expect(blocks.map((b) => b.kind)).toEqual([
      "heading",
      "paragraph",
      "list",
      "blockquote",
      "table",
      "fence",
    ]);
    expect(blocks[5].unclosedFence).toBe(false);
    expect(blocks[5].fenceBody).toBe("const x = 1;");
  });

  it("auto-closes an unclosed trailing code fence while streaming", () => {
    const streamingDoc = "Summary\n\n```python\ndef hello():\n    return 42";
    const blocks = splitMarkdownTopLevelBlocks(streamingDoc);
    expect(blocks).toHaveLength(2);
    expect(blocks[0].kind).toBe("paragraph");
    expect(blocks[1].kind).toBe("fence");
    expect(blocks[1].unclosedFence).toBe(true);
    expect(blocks[1].content).toBe("```python\ndef hello():\n    return 42\n```");
  });
});

describe("Markdown block-level memoization during streaming", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    markdownRenderCalls.contents = [];
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("memoizes settled blocks so appending streaming tokens only re-parses the active tail block (even with inline onOpenArtifact)", async () => {
    const settledPrefix = [
      "## Architecture",
      "",
      "First settled paragraph with **bold** text.",
      "",
      "```ts",
      "export const stable = true;",
      "```",
      "",
    ].join("\n");

    const renderDoc = async (tail: string) => {
      await act(async () => {
        root.render(
          <Markdown onOpenArtifact={() => {}}>
            {`${settledPrefix}${tail}`}
          </Markdown>,
        );
      });
    };

    // Initial render parses all 4 blocks once.
    await renderDoc("Streaming tail");
    expect(markdownRenderCalls.contents).toHaveLength(4);

    // Append 5 streaming token chunks to the tail block -> ONLY the 4th block should re-parse!
    markdownRenderCalls.contents = [];
    await renderDoc("Streaming tail + tok1");
    await renderDoc("Streaming tail + tok1 + tok2");
    await renderDoc("Streaming tail + tok1 + tok2 + tok3");
    await renderDoc("Streaming tail + tok1 + tok2 + tok3 + tok4");
    await renderDoc("Streaming tail + tok1 + tok2 + tok3 + tok4 + tok5");

    expect(markdownRenderCalls.contents).toHaveLength(5);
    expect(markdownRenderCalls.contents.every((c) => c.startsWith("Streaming tail"))).toBe(true);
    expect(host.textContent).toContain("First settled paragraph");
    expect(host.textContent).toContain("Streaming tail + tok1 + tok2 + tok3 + tok4 + tok5");
  });

  it("renders unclosed streaming code fence cleanly as <pre><code> without breaking settled blocks", async () => {
    const prefix = "Intro text\n\n";
    await act(async () => {
      root.render(<Markdown>{`${prefix}\`\`\`ts\nconst a = 1;`}</Markdown>);
    });
    expect(host.querySelector("pre code")?.textContent).toContain("const a = 1;");

    markdownRenderCalls.contents = [];
    await act(async () => {
      root.render(<Markdown>{`${prefix}\`\`\`ts\nconst a = 1;\nconst b = 2;`}</Markdown>);
    });
    // Intro paragraph did not re-parse; only the streaming code block updated.
    expect(markdownRenderCalls.contents).toHaveLength(1);
    expect(markdownRenderCalls.contents[0]).toContain("const b = 2;");
    expect(host.querySelector("pre code")?.textContent).toContain("const b = 2;");
  });
});
