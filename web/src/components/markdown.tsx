import { Children, isValidElement, memo, useCallback, useMemo, useRef, type ReactNode } from "react";
import { Layers } from "lucide-react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { InsideLink, RemoteLink, useInsideLink } from "@/components/remote-link";
import { InlineVisualCard } from "@/components/inline-visual-card";
import {
  extractArtifactsFromMarkdown,
  type ArtifactKind,
  type ArtifactVersion,
} from "@/lib/artifacts";
import {
  parseInlineVisualDirective,
  parseInlineVisualFenceHeader,
  renderBuiltInVisualTemplate,
  type InlineVisualSpec,
} from "@/lib/inline-visuals";
import { useWorkLocale } from "@/lib/i18n";

export interface MarkdownArtifactRef {
  id: string;
  title: string;
  kind: ArtifactKind;
  version: number;
}

export type MarkdownBlockKind =
  | "fence"
  | "visual-directive"
  | "heading"
  | "table"
  | "blockquote"
  | "list"
  | "thematic-break"
  | "paragraph";

export interface MarkdownBlock {
  kind: MarkdownBlockKind;
  raw: string;
  content: string;
  unclosedFence?: boolean;
  fenceBody?: string;
  tableBodyRows?: number;
  visualSpec?: InlineVisualSpec;
}

function ImageLabel({ src, alt }: { src?: string | Blob; alt?: string }) {
  const inLink = useInsideLink();
  const label = `image: ${alt?.trim() || "image"}`;
  return inLink || typeof src !== "string" ? <span>{label}</span> : <RemoteLink href={src}>{label}</RemoteLink>;
}

// An agent's text must not make the browser fetch anything: images become links, and links name their host.
// A wide table scrolls inside its message instead of widening the page.
const COMPONENTS: Components = {
  a: ({ node: _node, href, children, ...rest }) => (
    <InsideLink><RemoteLink href={href ?? ""} {...rest}>{children}</RemoteLink></InsideLink>
  ),
  img: ImageLabel,
  table: (props) => (
    <div className="overflow-x-auto">
      <table {...props} />
    </div>
  ),
};

const ARTIFACT_FENCE_COMPONENTS: Components = {
  ...COMPONENTS,
  pre: ({ node: _node, children, ...rest }) => (
    <pre {...rest} className="mt-0 rounded-t-none">
      {children}
    </pre>
  ),
};

// Direction controls in agent text could visually reorder a link and the host label next to it.
const BIDI_CONTROLS = /[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]/g;

// The same controls written as character references are decoded by the parser, so they go from the parsed text too.
type HastNode = { type: string; value?: string; properties?: Record<string, unknown>; children?: HastNode[] };
function stripBidi() {
  const walk = (node: HastNode) => {
    if (node.type === "text" && node.value) node.value = node.value.replace(BIDI_CONTROLS, "");
    // An image's alt text is shown as link text, so it is cleaned like the text nodes.
    for (const name of ["alt", "title"]) {
      const value = node.properties?.[name];
      if (typeof value === "string") node.properties![name] = value.replace(BIDI_CONTROLS, "");
    }
    node.children?.forEach(walk);
  };
  return walk;
}

const REMARK_PLUGINS = [remarkGfm];
const REHYPE_PLUGINS = [stripBidi];

function collectNodeText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(collectNodeText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return collectNodeText(node.props.children);
  }
  return "";
}

function preprocessMarkdown(raw: string): string {
  return raw.replace(BIDI_CONTROLS, "").replace(
    /(^## Process record\n\n)((?:- (?:Roles|Reviews|Verification|Escalations): .*\n?)+)/gm,
    // These code-owned lists contain agent fragments, which are literal data.
    (_, heading: string, entries: string) => heading + entries.replace(/[\\`*_~\[\]<>]/g, "\\$&"),
  );
}

const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const ATX_HEADING_RE = /^ {0,3}#{1,6}(?:[ \t]|$)/;
const SETEXT_UNDERLINE_RE = /^ {0,3}(?:=+|-+)[ \t]*$/;
const THEMATIC_BREAK_RE = /^ {0,3}(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$/;
const BLOCKQUOTE_RE = /^ {0,3}>/;
const LIST_ITEM_RE = /^ {0,3}(?:[-*+]|\d{1,9}[.)])[ \t]+/;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const REF_DEF_RE = /^ {0,3}\[[^\]]+\]:(?:\s|$)/;

function matchFenceOpen(line: string): { char: string; len: number } | null {
  const match = line.match(FENCE_OPEN_RE);
  if (!match) return null;
  const marker = match[1];
  const info = match[2] ?? "";
  if (marker[0] === "`" && info.includes("`")) return null;
  return { char: marker[0], len: marker.length };
}

function isFenceClose(line: string, char: string, len: number): boolean {
  const trimmed = line.replace(/[ \t]+$/, "");
  const match = trimmed.match(/^ {0,3}(`{3,}|~{3,})$/);
  if (!match) return false;
  return match[1][0] === char && match[1].length >= len;
}

function isTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false;
  const header = lines[index];
  const separator = lines[index + 1];
  if (!header.includes("|") || !separator.includes("|")) return false;
  return TABLE_SEP_RE.test(separator);
}

function isBlank(line: string): boolean {
  return line.trim().length === 0;
}

function hasCrossBlockReferenceDefinition(lines: string[]): boolean {
  let activeFence: { char: string; len: number } | null = null;
  for (const line of lines) {
    if (activeFence) {
      if (isFenceClose(line, activeFence.char, activeFence.len)) activeFence = null;
      continue;
    }
    const opened = matchFenceOpen(line);
    if (opened) {
      activeFence = opened;
      continue;
    }
    if (REF_DEF_RE.test(line)) return true;
  }
  return false;
}

/**
 * Splits Markdown into independent top-level blocks so settled historical blocks can be memoized
 * while only the actively streaming tail block re-parses per frame. Unclosed trailing code fences
 * are auto-closed for stable live code-block rendering.
 */
export function splitMarkdownTopLevelBlocks(markdown: string): MarkdownBlock[] {
  const normalized = markdown.replace(/\r\n/g, "\n");
  if (normalized.trim().length === 0) return [];

  const lines = normalized.split("\n");
  // Footnotes and reference-style link definitions link across blocks; keep as one pass for full GFM fidelity.
  if (hasCrossBlockReferenceDefinition(lines)) {
    return [{ kind: "paragraph", raw: normalized, content: normalized }];
  }

  const blocks: MarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    while (i < lines.length && isBlank(lines[i])) i += 1;
    if (i >= lines.length) break;

    const line = lines[i];

    // 1. Fenced code block
    const fence = matchFenceOpen(line);
    if (fence) {
      const start = i;
      i += 1;
      let closed = false;
      while (i < lines.length) {
        if (isFenceClose(lines[i], fence.char, fence.len)) {
          closed = true;
          i += 1;
          break;
        }
        i += 1;
      }
      const slice = lines.slice(start, i);
      const raw = slice.join("\n");
      const bodyLines = closed ? slice.slice(1, -1) : slice.slice(1);
      const content = closed ? raw : `${raw}\n${fence.char.repeat(fence.len)}`;
      const fenceBody = bodyLines.join("\n").trim();
      const openMatch = line.match(FENCE_OPEN_RE);
      const visualHeader = openMatch ? parseInlineVisualFenceHeader(openMatch[2] ?? "") : null;
      const visualSpec: InlineVisualSpec | undefined = visualHeader
        ? {
            visualId: visualHeader.visualId || `vis-fence-${blocks.length}`,
            kind: visualHeader.kind,
            title: visualHeader.title,
            html:
              fenceBody ||
              (visualHeader.template
                ? renderBuiltInVisualTemplate(visualHeader.template, visualHeader.title, visualHeader.kind, visualHeader.data)
                : ""),
            template: visualHeader.template,
            data: visualHeader.data,
            initialHeight: visualHeader.height,
            source: "fence",
            unclosed: !closed,
          }
        : undefined;
      blocks.push({
        kind: "fence",
        raw,
        content,
        unclosedFence: !closed,
        fenceBody,
        visualSpec,
      });
      continue;
    }

    // 1b. Single-line ::looper-visual{...} directive
    const visualDirective = parseInlineVisualDirective(line);
    if (visualDirective) {
      blocks.push({
        kind: "visual-directive",
        raw: line,
        content: line,
        visualSpec: visualDirective,
      });
      i += 1;
      continue;
    }

    // 2. ATX Heading
    if (ATX_HEADING_RE.test(line)) {
      blocks.push({ kind: "heading", raw: line, content: line });
      i += 1;
      continue;
    }

    // 3. Thematic break (check before list so `---` / `* * *` isn't mistaken for list)
    if (THEMATIC_BREAK_RE.test(line)) {
      blocks.push({ kind: "thematic-break", raw: line, content: line });
      i += 1;
      continue;
    }

    // 4. GFM Table
    if (isTableStart(lines, i)) {
      const start = i;
      i += 2;
      while (i < lines.length && !isBlank(lines[i])) {
        const nextLine = lines[i];
        if (
          matchFenceOpen(nextLine)
          || ATX_HEADING_RE.test(nextLine)
          || BLOCKQUOTE_RE.test(nextLine)
          || THEMATIC_BREAK_RE.test(nextLine)
          || !nextLine.includes("|")
        ) {
          break;
        }
        i += 1;
      }
      const raw = lines.slice(start, i).join("\n");
      blocks.push({
        kind: "table",
        raw,
        content: raw,
        tableBodyRows: Math.max(0, i - start - 2),
      });
      continue;
    }

    // 5. Blockquote
    if (BLOCKQUOTE_RE.test(line)) {
      const start = i;
      i += 1;
      while (i < lines.length && !isBlank(lines[i])) {
        const nextLine = lines[i];
        if (!BLOCKQUOTE_RE.test(nextLine) && (matchFenceOpen(nextLine) || ATX_HEADING_RE.test(nextLine) || THEMATIC_BREAK_RE.test(nextLine))) {
          break;
        }
        i += 1;
      }
      const raw = lines.slice(start, i).join("\n");
      blocks.push({ kind: "blockquote", raw, content: raw });
      continue;
    }

    // 6. List (supports nested/indented lines, loose lists, and indented code fences)
    if (LIST_ITEM_RE.test(line)) {
      const start = i;
      i += 1;
      let nestedFence: { char: string; len: number } | null = null;
      while (i < lines.length) {
        const current = lines[i];
        if (nestedFence) {
          if (isFenceClose(current.trimStart(), nestedFence.char, nestedFence.len)) {
            nestedFence = null;
          }
          i += 1;
          continue;
        }
        if (isBlank(current)) {
          let lookahead = i + 1;
          while (lookahead < lines.length && isBlank(lines[lookahead])) lookahead += 1;
          if (lookahead < lines.length) {
            const afterBlank = lines[lookahead];
            if (LIST_ITEM_RE.test(afterBlank) || /^(?: {2,}|\t)/.test(afterBlank)) {
              i = lookahead;
              continue;
            }
          }
          break;
        }
        const trimmedStart = current.trimStart();
        const indent = current.length - trimmedStart.length;
        if (indent >= 2 || current.startsWith("\t")) {
          const openedNested = matchFenceOpen(trimmedStart);
          if (openedNested) nestedFence = openedNested;
          i += 1;
          continue;
        }
        if (LIST_ITEM_RE.test(current)) {
          i += 1;
          continue;
        }
        if (
          matchFenceOpen(current)
          || ATX_HEADING_RE.test(current)
          || THEMATIC_BREAK_RE.test(current)
          || BLOCKQUOTE_RE.test(current)
          || isTableStart(lines, i)
        ) {
          break;
        }
        // Lazy paragraph continuation inside list item
        i += 1;
      }
      const raw = lines.slice(start, i).join("\n");
      blocks.push({ kind: "list", raw, content: raw });
      continue;
    }

    // 7. Paragraph (including Setext headings)
    const start = i;
    i += 1;
    while (i < lines.length && !isBlank(lines[i])) {
      const nextLine = lines[i];
      if (SETEXT_UNDERLINE_RE.test(nextLine)) {
        i += 1;
        break;
      }
      if (
        matchFenceOpen(nextLine)
        || ATX_HEADING_RE.test(nextLine)
        || THEMATIC_BREAK_RE.test(nextLine)
        || BLOCKQUOTE_RE.test(nextLine)
        || LIST_ITEM_RE.test(nextLine)
        || isTableStart(lines, i)
      ) {
        break;
      }
      i += 1;
    }
    const raw = lines.slice(start, i).join("\n");
    blocks.push({ kind: "paragraph", raw, content: raw });
  }

  return blocks;
}

function ArtifactOpenPill({
  artifact,
  onOpenArtifact,
}: {
  artifact: MarkdownArtifactRef;
  onOpenArtifact: (artifact: MarkdownArtifactRef) => void;
}) {
  const { tx } = useWorkLocale();
  return (
    <div className="not-prose mb-1.5 flex items-center justify-between gap-2 rounded-t-md border border-border/80 bg-card/80 px-2.5 py-1 text-xs">
      <span className="truncate font-medium text-muted-foreground" title={artifact.title}>
        {artifact.title}
      </span>
      <button
        type="button"
        data-open-artifact={artifact.id}
        data-open-artifact-version={String(artifact.version)}
        onClick={() => onOpenArtifact(artifact)}
        className="inline-flex shrink-0 items-center gap-1 rounded-full border border-primary/30 bg-primary/15 px-2.5 py-0.5 text-[11px] font-medium text-primary transition-colors hover:bg-primary/25 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <Layers className="h-3 w-3 shrink-0" aria-hidden="true" />
        <span>{tx(`在画布中打开 (v${artifact.version})`, `Open in Canvas (v${artifact.version})`)}</span>
      </button>
    </div>
  );
}

interface ResolvedArtifactItem extends MarkdownArtifactRef {
  content: string;
  sourceKind: "fence" | "markdown-table";
}

interface BlockArtifactBinding {
  ref: MarkdownArtifactRef;
  sourceKind: "fence" | "markdown-table";
}

function matchBlockArtifacts(
  blocks: MarkdownBlock[],
  resolvedArtifacts: ResolvedArtifactItem[] | null,
): Array<BlockArtifactBinding | null> {
  if (!resolvedArtifacts || resolvedArtifacts.length === 0) {
    return blocks.map(() => null);
  }
  const matchedFence = new Set<number>();
  const matchedTable = new Set<number>();
  return blocks.map((block) => {
    if (block.kind === "fence") {
      const normalized = block.fenceBody ?? "";
      if (!normalized) return null;
      for (let i = 0; i < resolvedArtifacts.length; i += 1) {
        if (matchedFence.has(i)) continue;
        const item = resolvedArtifacts[i];
        if (item.sourceKind !== "fence") continue;
        if (item.content === normalized) {
          matchedFence.add(i);
          return {
            ref: { id: item.id, title: item.title, kind: item.kind, version: item.version },
            sourceKind: "fence",
          };
        }
      }
      return null;
    }
    if (block.kind === "table" && (block.tableBodyRows ?? 0) >= 3) {
      for (let i = 0; i < resolvedArtifacts.length; i += 1) {
        if (matchedTable.has(i)) continue;
        const item = resolvedArtifacts[i];
        if (item.sourceKind !== "markdown-table") continue;
        matchedTable.add(i);
        return {
          ref: { id: item.id, title: item.title, kind: item.kind, version: item.version },
          sourceKind: "markdown-table",
        };
      }
    }
    return null;
  });
}

interface MarkdownBlockViewProps {
  content: string;
  artifact: BlockArtifactBinding | null;
  visualSpec?: InlineVisualSpec;
  inlineVisualsEnabled?: boolean;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  fallbackComponents?: Components;
}

const MarkdownBlockView = memo(
  function MarkdownBlockView({
    content,
    artifact,
    visualSpec,
    inlineVisualsEnabled,
    onOpenArtifact,
    fallbackComponents,
  }: MarkdownBlockViewProps) {
    if (inlineVisualsEnabled && visualSpec) {
      return <InlineVisualCard spec={visualSpec} onOpenArtifact={onOpenArtifact} />;
    }
    if (fallbackComponents) {
      return (
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} rehypePlugins={REHYPE_PLUGINS} components={fallbackComponents}>
          {content}
        </ReactMarkdown>
      );
    }
    if (artifact && onOpenArtifact) {
      return (
        <div className="my-2">
          <ArtifactOpenPill artifact={artifact.ref} onOpenArtifact={onOpenArtifact} />
          <ReactMarkdown
            remarkPlugins={REMARK_PLUGINS}
            rehypePlugins={REHYPE_PLUGINS}
            components={artifact.sourceKind === "fence" ? ARTIFACT_FENCE_COMPONENTS : COMPONENTS}
          >
            {content}
          </ReactMarkdown>
        </div>
      );
    }
    return (
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} rehypePlugins={REHYPE_PLUGINS} components={COMPONENTS}>
        {content}
      </ReactMarkdown>
    );
  },
  (prev, next) =>
    prev.content === next.content
    && prev.inlineVisualsEnabled === next.inlineVisualsEnabled
    && prev.visualSpec?.visualId === next.visualSpec?.visualId
    && prev.visualSpec?.html === next.visualSpec?.html
    && prev.visualSpec?.unclosed === next.visualSpec?.unclosed
    && prev.fallbackComponents === next.fallbackComponents
    && prev.onOpenArtifact === next.onOpenArtifact
    && prev.artifact?.sourceKind === next.artifact?.sourceKind
    && prev.artifact?.ref.id === next.artifact?.ref.id
    && prev.artifact?.ref.version === next.artifact?.ref.version
    && prev.artifact?.ref.title === next.artifact?.ref.title
    && prev.artifact?.ref.kind === next.artifact?.ref.kind,
);

/**
 * An agent's Markdown reply: GitHub-flavored (tables, task lists, strikethrough) with the typography styles, its code
 * blocks wrapping their lines and inline code without the plugin's added backticks.
 *
 * Splits top-level blocks into memoized units so streaming appends only re-parse the final growing block.
 */
export const Markdown = memo(function Markdown({
  children,
  onOpenArtifact,
  messageArtifacts,
  inlineVisualsEnabled = false,
}: {
  children: string;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  messageArtifacts?: ArtifactVersion[];
  inlineVisualsEnabled?: boolean;
}) {
  const onOpenArtifactRef = useRef(onOpenArtifact);
  onOpenArtifactRef.current = onOpenArtifact;
  const hasArtifactHandler = Boolean(onOpenArtifact);
  const stableOpenArtifact = useCallback((ref: MarkdownArtifactRef) => {
    onOpenArtifactRef.current?.(ref);
  }, []);

  const processed = useMemo(() => preprocessMarkdown(children), [children]);
  const blocks = useMemo(() => splitMarkdownTopLevelBlocks(processed), [processed]);

  const resolvedArtifacts = useMemo<ResolvedArtifactItem[] | null>(() => {
    if (!hasArtifactHandler) return null;
    if (messageArtifacts && messageArtifacts.length > 0) {
      return messageArtifacts.map((a) => ({
        id: a.id,
        title: a.title,
        kind: a.kind,
        version: a.version,
        content: a.content.trim(),
        sourceKind: a.sourceKind,
      }));
    }
    const extracted = extractArtifactsFromMarkdown(children);
    if (extracted.length === 0) return null;
    return extracted.map((a) => ({
      id: a.id,
      title: a.title,
      kind: a.kind,
      version: 1,
      content: a.content.trim(),
      sourceKind: a.sourceKind,
    }));
  }, [children, hasArtifactHandler, messageArtifacts]);

  // Single-block fallback (documents containing footnotes / link reference definitions) with memoized components.
  const isSingleFallbackWithArtifacts = Boolean(
    hasArtifactHandler
    && resolvedArtifacts
    && resolvedArtifacts.length > 0
    && blocks.length === 1
    && blocks[0].kind === "paragraph"
    && (blocks[0].raw.includes("```") || blocks[0].raw.includes("~~~") || blocks[0].raw.includes("|")),
  );

  const fallbackComponents = useMemo<Components | undefined>(() => {
    if (!isSingleFallbackWithArtifacts || !resolvedArtifacts) return undefined;
    const takeFenceArtifact = (codeText: string): MarkdownArtifactRef | null => {
      const normalized = codeText.trim();
      if (!normalized) return null;
      const item = resolvedArtifacts.find((entry) => entry.sourceKind === "fence" && entry.content === normalized);
      return item ? { id: item.id, title: item.title, kind: item.kind, version: item.version } : null;
    };
    const tableArtifact = resolvedArtifacts.find((entry) => entry.sourceKind === "markdown-table") ?? null;

    return {
      ...COMPONENTS,
      pre: ({ node: _node, children: preChildren, ...rest }) => {
        const text = Children.toArray(preChildren).map(collectNodeText).join("");
        const match = takeFenceArtifact(text);
        if (!match) return <pre {...rest}>{preChildren}</pre>;
        return (
          <div className="my-2">
            <ArtifactOpenPill artifact={match} onOpenArtifact={stableOpenArtifact} />
            <pre {...rest} className="mt-0 rounded-t-none">
              {preChildren}
            </pre>
          </div>
        );
      },
      table: (props) => {
        const tbody = Children.toArray(props.children).find(
          (child) => isValidElement(child) && child.type === "tbody",
        );
        const rowCount = isValidElement<{ children?: ReactNode }>(tbody)
          ? Children.toArray(tbody.props.children).filter((c) => isValidElement(c) && c.type === "tr").length
          : 0;
        const match = rowCount >= 3 && tableArtifact
          ? { id: tableArtifact.id, title: tableArtifact.title, kind: tableArtifact.kind, version: tableArtifact.version }
          : null;
        if (!match) {
          return (
            <div className="overflow-x-auto">
              <table {...props} />
            </div>
          );
        }
        return (
          <div className="my-2">
            <ArtifactOpenPill artifact={match} onOpenArtifact={stableOpenArtifact} />
            <div className="overflow-x-auto">
              <table {...props} />
            </div>
          </div>
        );
      },
    };
  }, [isSingleFallbackWithArtifacts, resolvedArtifacts, stableOpenArtifact]);

  const blockArtifacts = useMemo(
    () => (isSingleFallbackWithArtifacts ? blocks.map(() => null) : matchBlockArtifacts(blocks, resolvedArtifacts)),
    [blocks, resolvedArtifacts, isSingleFallbackWithArtifacts],
  );

  return (
    <div className="prose prose-invert prose-sm max-w-none [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 [&_pre]:whitespace-pre-wrap prose-code:before:content-none prose-code:after:content-none">
      {blocks.map((block, index) => (
        <MarkdownBlockView
          key={index}
          content={block.content}
          artifact={blockArtifacts[index] ?? null}
          visualSpec={block.visualSpec}
          inlineVisualsEnabled={inlineVisualsEnabled}
          onOpenArtifact={hasArtifactHandler ? stableOpenArtifact : undefined}
          fallbackComponents={isSingleFallbackWithArtifacts ? fallbackComponents : undefined}
        />
      ))}
    </div>
  );
});
