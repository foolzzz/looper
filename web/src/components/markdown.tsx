import { Children, isValidElement, useMemo, type ReactNode } from "react";
import { Layers } from "lucide-react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { InsideLink, RemoteLink, useInsideLink } from "@/components/remote-link";
import {
  extractArtifactsFromMarkdown,
  type ArtifactKind,
  type ArtifactVersion,
} from "@/lib/artifacts";
import { useWorkLocale } from "@/lib/i18n";

export interface MarkdownArtifactRef {
  id: string;
  title: string;
  kind: ArtifactKind;
  version: number;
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

/**
 * An agent's Markdown reply: GitHub-flavored (tables, task lists, strikethrough) with the typography styles, its code
 * blocks wrapping their lines and inline code without the plugin's added backticks.
 */
export function Markdown({
  children,
  onOpenArtifact,
  messageArtifacts,
}: {
  children: string;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
  messageArtifacts?: ArtifactVersion[];
}) {
  const processed = useMemo(() => preprocessMarkdown(children), [children]);

  const resolvedArtifacts = useMemo(() => {
    if (!onOpenArtifact) return null;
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
  }, [children, onOpenArtifact, messageArtifacts]);

  const components: Components = !onOpenArtifact || !resolvedArtifacts || resolvedArtifacts.length === 0
    ? COMPONENTS
    : (() => {
        const matchedFenceIndexes = new Set<number>();
        const matchedTableIndexes = new Set<number>();

        const takeFenceArtifact = (codeText: string): MarkdownArtifactRef | null => {
          const normalized = codeText.trim();
          if (!normalized) return null;
          for (let i = 0; i < resolvedArtifacts.length; i += 1) {
            if (matchedFenceIndexes.has(i)) continue;
            const item = resolvedArtifacts[i];
            if (item.sourceKind !== "fence") continue;
            if (item.content === normalized) {
              matchedFenceIndexes.add(i);
              return { id: item.id, title: item.title, kind: item.kind, version: item.version };
            }
          }
          return null;
        };

        const takeTableArtifact = (): MarkdownArtifactRef | null => {
          for (let i = 0; i < resolvedArtifacts.length; i += 1) {
            if (matchedTableIndexes.has(i)) continue;
            const item = resolvedArtifacts[i];
            if (item.sourceKind !== "markdown-table") continue;
            matchedTableIndexes.add(i);
            return { id: item.id, title: item.title, kind: item.kind, version: item.version };
          }
          return null;
        };

        return {
          ...COMPONENTS,
          pre: ({ node: _node, children: preChildren, ...rest }) => {
            const text = Children.toArray(preChildren).map(collectNodeText).join("");
            const match = takeFenceArtifact(text);
            if (!match) {
              return <pre {...rest}>{preChildren}</pre>;
            }
            return (
              <div className="my-2">
                <ArtifactOpenPill artifact={match} onOpenArtifact={onOpenArtifact} />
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
            const match = rowCount >= 3 ? takeTableArtifact() : null;
            if (!match) {
              return (
                <div className="overflow-x-auto">
                  <table {...props} />
                </div>
              );
            }
            return (
              <div className="my-2">
                <ArtifactOpenPill artifact={match} onOpenArtifact={onOpenArtifact} />
                <div className="overflow-x-auto">
                  <table {...props} />
                </div>
              </div>
            );
          },
        };
      })();

  return (
    <div className="prose prose-invert prose-sm max-w-none [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 [&_pre]:whitespace-pre-wrap prose-code:before:content-none prose-code:after:content-none">
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[stripBidi]} components={components}>
        {processed}
      </ReactMarkdown>
    </div>
  );
}
