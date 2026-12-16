export type ArtifactKind = "html" | "svg" | "mermaid" | "table" | "canvas";

export interface ArtifactSourceMessage {
  id: string;
  role: string;
  content: string;
  created_at?: string;
  streaming?: boolean;
}

export interface ArtifactVersion {
  id: string;
  key: string;
  kind: ArtifactKind;
  title: string;
  version: number;
  content: string;
  language: string;
  sourceKind: "fence" | "markdown-table";
  messageId: string;
  blockIndex: number;
  createdAt?: string;
  suggestedFilename: string;
}

export interface ArtifactGroup {
  id: string;
  kind: ArtifactKind;
  title: string;
  versions: ArtifactVersion[];
  latest: ArtifactVersion;
}

export interface ArtifactCollection {
  groups: ArtifactGroup[];
  byId: Map<string, ArtifactGroup>;
  byMessage: Map<string, ArtifactVersion[]>;
  totalCount: number;
  totalVersions: number;
  signature: string;
}

export interface DiffLine {
  type: "context" | "add" | "remove";
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

export interface UnifiedLineDiff {
  lines: DiffLine[];
  added: number;
  removed: number;
  unchanged: number;
  unifiedText: string;
}

export interface ParsedTable {
  headers: string[];
  rows: string[][];
}

export interface CanvasNode {
  id: string;
  type: "text" | "file" | "link" | "group";
  x: number;
  y: number;
  width: number;
  height: number;
  text?: string;
  file?: string;
  url?: string;
  label?: string;
  color?: string;
}

export interface CanvasEdge {
  id: string;
  fromNode: string;
  toNode: string;
  fromSide?: "top" | "right" | "bottom" | "left";
  toSide?: "top" | "right" | "bottom" | "left";
  label?: string;
  color?: string;
}

export interface ParsedCanvas {
  nodes: CanvasNode[];
  edges: CanvasEdge[];
  bounds: {
    minX: number;
    minY: number;
    maxX: number;
    maxY: number;
    width: number;
    height: number;
  };
}

export interface MermaidLayoutNode {
  id: string;
  label: string;
  shape: "rect" | "round" | "diamond" | "circle" | "stadium";
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface MermaidLayoutEdge {
  id: string;
  from: string;
  to: string;
  label?: string;
  dashed?: boolean;
  thick?: boolean;
}

export interface MermaidSequenceMessage {
  id: string;
  from: string;
  to: string;
  label: string;
  dashed?: boolean;
  y: number;
}

export type ParsedMermaidDiagram =
  | {
      diagramType: "flowchart" | "state";
      direction: "TD" | "LR" | "BT" | "RL";
      nodes: MermaidLayoutNode[];
      edges: MermaidLayoutEdge[];
      width: number;
      height: number;
    }
  | {
      diagramType: "sequence";
      participants: { id: string; label: string; x: number }[];
      messages: MermaidSequenceMessage[];
      width: number;
      height: number;
    };

export const ARTIFACT_IFRAME_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none';";

const DEFAULT_TITLES: Record<ArtifactKind, string> = {
  html: "HTML Preview",
  svg: "SVG Graphic",
  mermaid: "Mermaid Diagram",
  table: "Data Table",
  canvas: "JSON Canvas",
};

interface RawExtractedArtifact {
  id: string;
  kind: ArtifactKind;
  title: string;
  content: string;
  language: string;
  sourceKind: "fence" | "markdown-table";
  blockIndex: number;
  suggestedFilename: string;
}

export function normalizeArtifactSlug(raw: string): string {
  const cleaned = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fff]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
  return cleaned;
}

export function artifactFileExtension(kind: ArtifactKind, language?: string): string {
  if (kind === "html") return ".html";
  if (kind === "svg") return ".svg";
  if (kind === "mermaid") return ".mmd";
  if (kind === "canvas") return ".canvas";
  if (language === "markdown-table") return ".md";
  return ".csv";
}

function buildSuggestedFilename(id: string, kind: ArtifactKind, language?: string): string {
  const ext = artifactFileExtension(kind, language);
  const safeBase = normalizeArtifactSlug(id).replace(/[^a-z0-9_-]/g, "") || kind;
  return `${safeBase}${ext}`;
}

function parseFenceAttributes(meta: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  const regex = /([a-zA-Z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s]+))/g;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(meta)) !== null) {
    const key = match[1].toLowerCase();
    const val = (match[2] ?? match[3] ?? match[4] ?? "").trim();
    if (val) attrs[key] = val;
  }
  return attrs;
}

function inferKindFromExplicitType(rawType?: string): ArtifactKind | null {
  if (!rawType) return null;
  const norm = rawType.trim().toLowerCase();
  if (norm === "html" || norm === "htm") return "html";
  if (norm === "svg") return "svg";
  if (norm === "mermaid" || norm === "mmd") return "mermaid";
  if (norm === "table" || norm === "csv" || norm === "tsv") return "table";
  if (norm === "canvas" || norm === "json-canvas" || norm === "jsoncanvas") return "canvas";
  return null;
}

function looksLikeJsonCanvas(content: string): boolean {
  const trimmed = content.trim();
  if (!trimmed.startsWith("{")) return false;
  try {
    const parsed = JSON.parse(trimmed) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return false;
    const rec = parsed as Record<string, unknown>;
    return Array.isArray(rec.nodes) && (rec.edges === undefined || Array.isArray(rec.edges));
  } catch {
    return false;
  }
}

function inferArtifactKind(lang: string, attrs: Record<string, string>, content: string): ArtifactKind | null {
  const trimmed = content.trim();
  if (!trimmed) return null;

  const explicitType = inferKindFromExplicitType(attrs.type ?? attrs.kind);
  if (lang === "artifact") {
    if (explicitType) return explicitType;
    if (/<svg[\s>]/i.test(trimmed)) return "svg";
    if (/<!doctype\s+html|<html[\s>]|<[a-z][\w-]*[\s>][\s\S]*<\/[a-z][\w-]*>/i.test(trimmed)) return "html";
    if (/^\s*(?:flowchart|graph|sequenceDiagram|stateDiagram(?:-v2)?|classDiagram|erDiagram)\b/m.test(trimmed)) {
      return "mermaid";
    }
    if (looksLikeJsonCanvas(trimmed)) return "canvas";
    if (parseArtifactTable(trimmed)) return "table";
    return null;
  }

  if (explicitType) return explicitType;

  if (lang === "html" || lang === "htm") {
    return /<[a-zA-Z][\w-]*(?:\s[^>]*)?>/.test(trimmed) ? "html" : null;
  }
  if (lang === "svg") {
    return /<svg[\s>]/i.test(trimmed) ? "svg" : null;
  }
  if (lang === "mermaid" || lang === "mmd") {
    return "mermaid";
  }
  if (lang === "canvas" || lang === "json-canvas" || lang === "jsoncanvas") {
    return looksLikeJsonCanvas(trimmed) ? "canvas" : null;
  }
  if (lang === "json") {
    return looksLikeJsonCanvas(trimmed) ? "canvas" : null;
  }
  if (lang === "table" || lang === "csv" || lang === "tsv") {
    const table = parseArtifactTable(trimmed);
    return table && table.headers.length >= 2 && table.rows.length >= 1 ? "table" : null;
  }

  return null;
}

function inferTitleFromContent(kind: ArtifactKind, content: string, headingHint: string): string {
  if (kind === "html" || kind === "svg") {
    const titleMatch = content.match(/<title[^>]*>([^<]{1,120})<\/title>/i);
    if (titleMatch?.[1]?.trim()) return titleMatch[1].trim();
  }
  if (kind === "canvas") {
    const parsed = parseArtifactCanvas(content);
    const firstNamed = parsed?.nodes.find((n) => n.label?.trim() || n.text?.trim());
    const text = firstNamed?.label?.trim() || firstNamed?.text?.split("\n")[0]?.replace(/^#+\s*/, "").trim();
    if (text && text.length <= 60) return text;
  }
  if (headingHint) return headingHint;
  return DEFAULT_TITLES[kind];
}

function resolveArtifactIdentity(
  kind: ArtifactKind,
  attrs: Record<string, string>,
  inferredTitle: string,
  hasExplicitOrInferredTitle: boolean,
): { id: string; title: string } {
  const title = (attrs.title || attrs.name || inferredTitle || DEFAULT_TITLES[kind]).trim();
  if (attrs.id) {
    const explicitId = normalizeArtifactSlug(attrs.id);
    if (explicitId) return { id: explicitId, title };
  }
  if (hasExplicitOrInferredTitle) {
    const slug = normalizeArtifactSlug(title);
    if (slug) return { id: `${kind}-${slug}`, title };
  }
  return { id: kind, title };
}

function splitMarkdownTableRow(line: string): string[] | null {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return null;
  let body = trimmed;
  if (body.startsWith("|")) body = body.slice(1);
  if (body.endsWith("|")) body = body.slice(0, -1);
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < body.length; i += 1) {
    if (body[i] === "\\" && body[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (body[i] === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += body[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function isMarkdownTableSeparator(line: string, expectedCols: number): boolean {
  const cells = splitMarkdownTableRow(line);
  if (!cells || cells.length !== expectedCols) return false;
  return cells.every((cell) => /^:?-{3,}:?$/.test(cell.trim()));
}

function isMarkdownHeading(line: string): string | null {
  const match = line.trim().match(/^#{1,4}\s+(.+)$/);
  return match ? match[1].replace(/[*_`#]+/g, "").trim().slice(0, 80) : null;
}

/**
 * Extract structured artifacts from a single Markdown string.
 * Supports explicit `artifact` fences, recognized code fences (`html`, `svg`, `mermaid`, `canvas`, `table`/`csv`),
 * and standalone large Markdown tables (>= 2 columns and >= 3 data rows).
 */
export function extractArtifactsFromMarkdown(markdown: string): RawExtractedArtifact[] {
  if (!markdown || (!markdown.includes("```") && !markdown.includes("~~~") && !markdown.includes("|"))) {
    return [];
  }

  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const results: RawExtractedArtifact[] = [];
  let blockIndex = 0;
  let recentHeading = "";
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Check for fenced code block start.
    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})\s*(.*)$/);
    if (fenceMatch) {
      const fenceChars = fenceMatch[1];
      const fenceChar = fenceChars[0];
      const fenceLen = fenceChars.length;
      const infoStr = fenceMatch[2].trim();
      const firstSpace = infoStr.search(/\s/);
      const lang = (firstSpace === -1 ? infoStr : infoStr.slice(0, firstSpace)).toLowerCase();
      const meta = firstSpace === -1 ? "" : infoStr.slice(firstSpace + 1).trim();
      const attrs = parseFenceAttributes(meta);

      const contentLines: string[] = [];
      let j = i + 1;
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
      while (j < lines.length && !closeRe.test(lines[j])) {
        contentLines.push(lines[j]);
        j += 1;
      }

      const content = contentLines.join("\n").trim();
      const kind = inferArtifactKind(lang, attrs, content);
      if (kind) {
        const hasTitleSignal = Boolean(attrs.title || attrs.name || recentHeading || /<title[^>]*>/i.test(content));
        const inferredTitle = inferTitleFromContent(kind, content, recentHeading);
        const { id, title } = resolveArtifactIdentity(kind, attrs, inferredTitle, hasTitleSignal);
        results.push({
          id,
          kind,
          title,
          content,
          language: lang || kind,
          sourceKind: "fence",
          blockIndex,
          suggestedFilename: buildSuggestedFilename(id, kind, lang || kind),
        });
        blockIndex += 1;
      }

      recentHeading = "";
      i = j < lines.length ? j + 1 : lines.length;
      continue;
    }

    // Check for heading immediately preceding an artifact.
    const heading = isMarkdownHeading(line);
    if (heading) {
      recentHeading = heading;
      i += 1;
      continue;
    }

    // Check for standalone structured GFM table (>= 2 columns and >= 3 data rows).
    if (line.includes("|") && i + 2 < lines.length) {
      const headerCells = splitMarkdownTableRow(line);
      if (headerCells && headerCells.length >= 2 && isMarkdownTableSeparator(lines[i + 1], headerCells.length)) {
        const tableLines = [line, lines[i + 1]];
        let j = i + 2;
        while (j < lines.length) {
          const rowLine = lines[j];
          if (!rowLine.trim() || !rowLine.includes("|")) break;
          const rowCells = splitMarkdownTableRow(rowLine);
          if (!rowCells || rowCells.length < 2) break;
          tableLines.push(rowLine);
          j += 1;
        }
        const dataRowCount = tableLines.length - 2;
        if (dataRowCount >= 3) {
          const content = tableLines.join("\n").trim();
          const hasTitleSignal = Boolean(recentHeading);
          const title = recentHeading || `${headerCells[0]} / ${headerCells[1]}`;
          const { id } = resolveArtifactIdentity("table", {}, title, hasTitleSignal);
          results.push({
            id,
            kind: "table",
            title,
            content,
            language: "markdown-table",
            sourceKind: "markdown-table",
            blockIndex,
            suggestedFilename: buildSuggestedFilename(id, "table", "markdown-table"),
          });
          blockIndex += 1;
        }
        recentHeading = "";
        i = j;
        continue;
      }
    }

    if (line.trim() !== "") {
      // Non-empty paragraph text clears heading hint unless it is a short caption line.
      if (line.trim().length > 100) recentHeading = "";
    }
    i += 1;
  }

  return results;
}

/**
 * Extract and version-chain all structured artifacts across a conversation's assistant messages.
 */
export function extractArtifactsFromMessages(messages: ArtifactSourceMessage[]): ArtifactCollection {
  const byId = new Map<string, ArtifactGroup>();
  const byMessage = new Map<string, ArtifactVersion[]>();
  const groups: ArtifactGroup[] = [];
  let totalVersions = 0;

  for (const message of messages) {
    if (message.role !== "assistant" || !message.content) continue;
    const rawItems = extractArtifactsFromMarkdown(message.content);
    if (rawItems.length === 0) continue;

    const msgArtifacts: ArtifactVersion[] = [];
    for (const raw of rawItems) {
      let group = byId.get(raw.id);
      const nextVersionNum = group ? group.versions.length + 1 : 1;
      const version: ArtifactVersion = {
        id: raw.id,
        key: raw.id,
        kind: raw.kind,
        title: raw.title,
        version: nextVersionNum,
        content: raw.content,
        language: raw.language,
        sourceKind: raw.sourceKind,
        messageId: message.id,
        blockIndex: raw.blockIndex,
        createdAt: message.created_at,
        suggestedFilename: raw.suggestedFilename,
      };

      if (!group) {
        group = {
          id: raw.id,
          kind: raw.kind,
          title: raw.title,
          versions: [version],
          latest: version,
        };
        byId.set(raw.id, group);
        groups.push(group);
      } else {
        group.versions.push(version);
        group.latest = version;
        if (raw.title) group.title = raw.title;
      }

      msgArtifacts.push(version);
      totalVersions += 1;
    }

    if (msgArtifacts.length > 0) {
      byMessage.set(message.id, msgArtifacts);
    }
  }

  const signature = groups
    .map((g) => `${g.id}:${g.versions.length}:${g.latest.content.length}`)
    .join("|");

  return {
    groups,
    byId,
    byMessage,
    totalCount: groups.length,
    totalVersions,
    signature,
  };
}

/**
 * Compute a unified line diff between two versions of an artifact.
 */
export function computeUnifiedLineDiff(prevText: string, nextText: string): UnifiedLineDiff {
  const a = prevText === "" ? [] : prevText.replace(/\r\n?/g, "\n").split("\n");
  const b = nextText === "" ? [] : nextText.replace(/\r\n?/g, "\n").split("\n");

  const lines: DiffLine[] = [];
  let added = 0;
  let removed = 0;
  let unchanged = 0;

  // Trim common prefix and suffix to keep DP matrix tiny on typical edits.
  let prefix = 0;
  while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) {
    prefix += 1;
  }
  let suffix = 0;
  while (
    suffix < a.length - prefix &&
    suffix < b.length - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  for (let i = 0; i < prefix; i += 1) {
    lines.push({ type: "context", oldLine: i + 1, newLine: i + 1, text: a[i] });
    unchanged += 1;
  }

  const aMid = a.slice(prefix, a.length - suffix);
  const bMid = b.slice(prefix, b.length - suffix);

  if (aMid.length * bMid.length <= 250_000) {
    // Exact LCS diff for middle region.
    const m = aMid.length;
    const n = bMid.length;
    const dp = new Int32Array((m + 1) * (n + 1));
    const stride = n + 1;
    for (let i = m - 1; i >= 0; i -= 1) {
      for (let j = n - 1; j >= 0; j -= 1) {
        if (aMid[i] === bMid[j]) {
          dp[i * stride + j] = dp[(i + 1) * stride + (j + 1)] + 1;
        } else {
          const down = dp[(i + 1) * stride + j];
          const right = dp[i * stride + (j + 1)];
          dp[i * stride + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (aMid[i] === bMid[j]) {
        lines.push({
          type: "context",
          oldLine: prefix + i + 1,
          newLine: prefix + j + 1,
          text: aMid[i],
        });
        unchanged += 1;
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * stride + j] >= dp[i * stride + (j + 1)]) {
        lines.push({ type: "remove", oldLine: prefix + i + 1, newLine: null, text: aMid[i] });
        removed += 1;
        i += 1;
      } else {
        lines.push({ type: "add", oldLine: null, newLine: prefix + j + 1, text: bMid[j] });
        added += 1;
        j += 1;
      }
    }
    while (i < m) {
      lines.push({ type: "remove", oldLine: prefix + i + 1, newLine: null, text: aMid[i] });
      removed += 1;
      i += 1;
    }
    while (j < n) {
      lines.push({ type: "add", oldLine: null, newLine: prefix + j + 1, text: bMid[j] });
      added += 1;
      j += 1;
    }
  } else {
    // Bounded fallback for very large files.
    for (let i = 0; i < aMid.length; i += 1) {
      lines.push({ type: "remove", oldLine: prefix + i + 1, newLine: null, text: aMid[i] });
      removed += 1;
    }
    for (let j = 0; j < bMid.length; j += 1) {
      lines.push({ type: "add", oldLine: null, newLine: prefix + j + 1, text: bMid[j] });
      added += 1;
    }
  }

  for (let k = 0; k < suffix; k += 1) {
    const oldIdx = a.length - suffix + k;
    const newIdx = b.length - suffix + k;
    lines.push({ type: "context", oldLine: oldIdx + 1, newLine: newIdx + 1, text: a[oldIdx] });
    unchanged += 1;
  }

  const unifiedText = lines
    .map((line) => {
      const marker = line.type === "add" ? "+" : line.type === "remove" ? "-" : " ";
      return `${marker}${line.text}`;
    })
    .join("\n");

  return { lines, added, removed, unchanged, unifiedText };
}

/**
 * Sanitize untrusted HTML/SVG before placing it inside a strict CSP sandboxed srcDoc iframe.
 * Strips competing CSP/refresh meta tags, base tags, embedded frames/objects, and external script/stylesheet links.
 */
export function sanitizeArtifactHtml(raw: string): string {
  return raw
    // Strip HTML comments so commented-out <head>/<html> tags cannot bypass CSP injection.
    .replace(/<!--[\s\S]*?-->/g, "")
    // Remove any author-supplied CSP or refresh meta tags that could conflict with ours.
    .replace(/<meta\b[^>]*http-equiv\s*=\s*["']?\s*(?:content-security-policy|refresh)\b[^>]*>/gi, "")
    // Remove <base> tags that could rewrite relative URLs.
    .replace(/<base\b[^>]*>/gi, "")
    // Remove external <script src="..."> tags (inline scripts stay allowed under strict CSP).
    .replace(/<script\b[^>]*\bsrc\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)[^>]*>[\s\S]*?<\/script>/gi, "")
    .replace(/<script\b[^>]*\bsrc\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)[^>]*\/?>/gi, "")
    // Remove external <link href="..."> tags (prevent external stylesheet/prefetch probes).
    .replace(/<link\b[^>]*>/gi, "")
    // Remove nested iframes, objects, embeds, and applets.
    .replace(/<(?:iframe|object|embed|applet)\b[^>]*>[\s\S]*?<\/(?:iframe|object|embed|applet)>/gi, "")
    .replace(/<(?:iframe|object|embed|applet)\b[^>]*\/?>/gi, "");
}

function buildPickBridgeScript(token: string, initialEnabled: boolean): string {
  const safeToken = token.replace(/[^a-zA-Z0-9_-]/g, "");
  return `<script>
(function(){
  var TOKEN=${JSON.stringify(safeToken)};
  var enabled=${initialEnabled ? "true" : "false"};
  var lastEl=null;
  var prevOutline="";
  function clearHover(){
    if(lastEl){try{lastEl.style.outline=prevOutline;}catch(e){}lastEl=null;}
  }
  function describeEl(el){
    if(!el||!el.tagName)return "element";
    var tag=el.tagName.toLowerCase();
    if(el.id)return tag+"#"+el.id;
    var cls=(typeof el.className==="string"?el.className:(el.className&&el.className.baseVal)||"").trim().split(/\\s+/).filter(Boolean).slice(0,2);
    return cls.length?tag+"."+cls.join("."):tag;
  }
  window.addEventListener("message",function(ev){
    var d=ev&&ev.data;
    if(!d||d.type!=="looper-artifact-pick-mode"||d.token!==TOKEN)return;
    enabled=Boolean(d.enabled);
    if(!enabled)clearHover();
  });
  document.addEventListener("mouseover",function(ev){
    if(!enabled)return;
    var t=ev.target;
    if(!t||t===document.documentElement||t===document.body)return;
    clearHover();
    lastEl=t;
    prevOutline=t.style.outline||"";
    t.style.outline="2px solid #7c85e6";
  },true);
  document.addEventListener("mouseout",function(){
    if(!enabled)return;
    clearHover();
  },true);
  document.addEventListener("click",function(ev){
    if(!enabled)return;
    var t=ev.target;
    if(!t||t===document.documentElement||t===document.body)return;
    ev.preventDefault();
    ev.stopPropagation();
    var text=(t.textContent||"").replace(/\\s+/g," ").trim().slice(0,80);
    var selector=describeEl(t);
    var label=text?selector+" ("+text+")":selector;
    window.parent.postMessage({type:"looper-artifact-select",token:TOKEN,target:label,tagName:t.tagName.toLowerCase(),textSnippet:text},"*");
  },true);
})();
</script>`;
}

/**
 * Wrap HTML or SVG artifact content in a strict CSP-hardened HTML document for `<iframe sandbox="allow-scripts" srcDoc={...} />`.
 */
export function buildSandboxedSrcDoc(
  artifact: Pick<ArtifactVersion, "kind" | "content" | "title">,
  options?: { theme?: "dark" | "light"; pickToken?: string; pickEnabled?: boolean },
): string {
  const theme = options?.theme ?? "light";
  const sanitized = sanitizeArtifactHtml(artifact.content);
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${ARTIFACT_IFRAME_CSP}">`;
  const baseColors =
    theme === "dark"
      ? "background:#19191d;color:#e8e8ed;"
      : "background:#f9f8f5;color:#222226;";
  const baseStyle = `<style data-looper-base="1">html,body{margin:0;padding:12px;box-sizing:border-box;font-family:Inter,-apple-system,BlinkMacSystemFont,sans-serif;${baseColors}}*,*::before,*::after{box-sizing:border-box;}</style>`;
  const bridgeScript = options?.pickToken
    ? buildPickBridgeScript(options.pickToken, Boolean(options.pickEnabled))
    : "";

  if (artifact.kind === "svg") {
    const safeTitle = artifact.title.replace(/[<>&"]/g, "");
    return [
      "<!DOCTYPE html>",
      "<html>",
      "<head>",
      cspMeta,
      `<meta charset="utf-8"><title>${safeTitle}</title>`,
      `<style data-looper-base="1">html,body{margin:0;padding:16px;min-height:100vh;display:flex;align-items:center;justify-content:center;${baseColors}}svg{max-width:100%;height:auto;}</style>`,
      "</head>",
      "<body>",
      sanitized,
      bridgeScript,
      "</body>",
      "</html>",
    ].join("\n");
  }

  // Full HTML document: anchor to document start so CSP is always the first tag inside a real <head>.
  const headPrefixRe = /^\s*(?:<!doctype\b[^>]*>\s*)?<html\b[^>]*>\s*<head\b[^>]*>/i;
  if (headPrefixRe.test(sanitized)) {
    let doc = sanitized.replace(headPrefixRe, (match) => `${match}\n${cspMeta}`);
    if (bridgeScript) {
      doc = /<\/body>/i.test(doc)
        ? doc.replace(/<\/body>/i, `${bridgeScript}\n</body>`)
        : `${doc}\n${bridgeScript}`;
    }
    return doc;
  }

  const htmlPrefixRe = /^\s*(?:<!doctype\b[^>]*>\s*)?<html\b[^>]*>/i;
  if (htmlPrefixRe.test(sanitized)) {
    let doc = sanitized.replace(htmlPrefixRe, (match) => `${match}\n<head>${cspMeta}${baseStyle}</head>`);
    if (bridgeScript) {
      doc = /<\/body>/i.test(doc)
        ? doc.replace(/<\/body>/i, `${bridgeScript}\n</body>`)
        : `${doc}\n${bridgeScript}`;
    }
    return doc;
  }

  const safeTitle = artifact.title.replace(/[<>&"]/g, "");
  return [
    "<!DOCTYPE html>",
    "<html>",
    "<head>",
    cspMeta,
    `<meta charset="utf-8"><title>${safeTitle}</title>`,
    baseStyle,
    "</head>",
    "<body>",
    sanitized,
    bridgeScript,
    "</body>",
    "</html>",
  ].join("\n");
}

function parseDelimitedLine(line: string, delimiter: string): string[] {
  const cells: string[] = [];
  let current = "";
  let inQuotes = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (inQuotes) {
      if (ch === '"') {
        if (line[i + 1] === '"') {
          current += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        current += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === delimiter) {
      cells.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

/**
 * Parse Markdown pipe tables, CSV, or TSV text into structured headers & rows.
 */
export function parseArtifactTable(raw: string): ParsedTable | null {
  const lines = raw
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length < 2) return null;

  // Try Markdown pipe table first.
  const firstPipe = splitMarkdownTableRow(lines[0]);
  if (firstPipe && firstPipe.length >= 2 && isMarkdownTableSeparator(lines[1], firstPipe.length)) {
    const rows: string[][] = [];
    for (let i = 2; i < lines.length; i += 1) {
      const cells = splitMarkdownTableRow(lines[i]);
      if (!cells) continue;
      const normalized = Array.from({ length: firstPipe.length }, (_, idx) => cells[idx] ?? "");
      rows.push(normalized);
    }
    return { headers: firstPipe, rows };
  }

  // Otherwise detect TSV vs CSV.
  const delimiter = lines[0].includes("\t") && !lines[0].includes(",") ? "\t" : ",";
  const headers = parseDelimitedLine(lines[0], delimiter);
  if (headers.length < 2) return null;

  const rows: string[][] = [];
  for (let i = 1; i < lines.length; i += 1) {
    const cells = parseDelimitedLine(lines[i], delimiter);
    const normalized = Array.from({ length: headers.length }, (_, idx) => cells[idx] ?? "");
    rows.push(normalized);
  }
  return { headers, rows };
}

export function tableToCsv(table: ParsedTable): string {
  const escape = (cell: string) => {
    if (/[",\n\r]/.test(cell)) return `"${cell.replace(/"/g, '""')}"`;
    return cell;
  };
  return [
    table.headers.map(escape).join(","),
    ...table.rows.map((row) => row.map(escape).join(",")),
  ].join("\n");
}

/**
 * Parse a JSON Canvas (.canvas) payload into typed nodes, edges, and bounding box.
 */
export function parseArtifactCanvas(raw: string): ParsedCanvas | null {
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const rec = parsed as Record<string, unknown>;
    if (!Array.isArray(rec.nodes)) return null;

    const nodes: CanvasNode[] = [];
    for (let i = 0; i < rec.nodes.length; i += 1) {
      const item = rec.nodes[i];
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const n = item as Record<string, unknown>;
      const id = typeof n.id === "string" && n.id.trim() ? n.id.trim() : `node-${i + 1}`;
      const rawType = typeof n.type === "string" ? n.type : "text";
      const type: CanvasNode["type"] =
        rawType === "file" || rawType === "link" || rawType === "group" ? rawType : "text";
      const x = typeof n.x === "number" && Number.isFinite(n.x) ? n.x : (i % 3) * 280;
      const y = typeof n.y === "number" && Number.isFinite(n.y) ? n.y : Math.floor(i / 3) * 160;
      const width = typeof n.width === "number" && Number.isFinite(n.width) && n.width > 0 ? n.width : 220;
      const height = typeof n.height === "number" && Number.isFinite(n.height) && n.height > 0 ? n.height : 100;
      nodes.push({
        id,
        type,
        x,
        y,
        width,
        height,
        text: typeof n.text === "string" ? n.text : undefined,
        file: typeof n.file === "string" ? n.file : undefined,
        url: typeof n.url === "string" ? n.url : undefined,
        label: typeof n.label === "string" ? n.label : undefined,
        color: typeof n.color === "string" ? n.color : undefined,
      });
    }

    if (nodes.length === 0) return null;

    const nodeIds = new Set(nodes.map((n) => n.id));
    const edges: CanvasEdge[] = [];
    if (Array.isArray(rec.edges)) {
      for (let i = 0; i < rec.edges.length; i += 1) {
        const item = rec.edges[i];
        if (!item || typeof item !== "object" || Array.isArray(item)) continue;
        const e = item as Record<string, unknown>;
        if (typeof e.fromNode !== "string" || typeof e.toNode !== "string") continue;
        if (!nodeIds.has(e.fromNode) || !nodeIds.has(e.toNode)) continue;
        const side = (v: unknown): CanvasEdge["fromSide"] =>
          v === "top" || v === "right" || v === "bottom" || v === "left" ? v : undefined;
        edges.push({
          id: typeof e.id === "string" && e.id.trim() ? e.id.trim() : `edge-${i + 1}`,
          fromNode: e.fromNode,
          toNode: e.toNode,
          fromSide: side(e.fromSide),
          toSide: side(e.toSide),
          label: typeof e.label === "string" ? e.label : undefined,
          color: typeof e.color === "string" ? e.color : undefined,
        });
      }
    }

    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const node of nodes) {
      minX = Math.min(minX, node.x);
      minY = Math.min(minY, node.y);
      maxX = Math.max(maxX, node.x + node.width);
      maxY = Math.max(maxY, node.y + node.height);
    }

    const pad = 40;
    return {
      nodes,
      edges,
      bounds: {
        minX: minX - pad,
        minY: minY - pad,
        maxX: maxX + pad,
        maxY: maxY + pad,
        width: Math.max(320, maxX - minX + pad * 2),
        height: Math.max(200, maxY - minY + pad * 2),
      },
    };
  } catch {
    return null;
  }
}

function parseMermaidNodeToken(token: string): {
  id: string;
  label?: string;
  shape: MermaidLayoutNode["shape"];
} | null {
  const t = token.trim();
  if (!t) return null;
  if (t === "[*]") return { id: "__start_end__", label: "●", shape: "circle" };

  const patterns: [RegExp, MermaidLayoutNode["shape"]][] = [
    [/^([a-zA-Z0-9_.-]+)\(\[(.+)\]\)$/, "stadium"],
    [/^([a-zA-Z0-9_.-]+)\(\((.+)\)\)$/, "circle"],
    [/^([a-zA-Z0-9_.-]+)\[(.+)\]$/, "rect"],
    [/^([a-zA-Z0-9_.-]+)\((.+)\)$/, "round"],
    [/^([a-zA-Z0-9_.-]+)\{(.+)\}$/, "diamond"],
    [/^([a-zA-Z0-9_.-]+)$/, "rect"],
  ];

  for (const [re, shape] of patterns) {
    const m = t.match(re);
    if (m) {
      const id = m[1];
      const rawLabel = m[2]?.trim().replace(/^["']|["']$/g, "");
      return { id, label: rawLabel, shape };
    }
  }
  return null;
}

/**
 * Built-in zero-dependency Mermaid layout parser for flowchart/graph, sequenceDiagram, and stateDiagram.
 */
export function parseMermaidGraph(raw: string): ParsedMermaidDiagram | null {
  const lines = raw
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("%%"));

  if (lines.length === 0) return null;
  const header = lines[0];

  // Sequence diagram
  if (/^sequenceDiagram\b/i.test(header)) {
    const participants: { id: string; label: string; x: number }[] = [];
    const seen = new Map<string, number>();
    const ensureParticipant = (id: string, label?: string) => {
      const existingIdx = seen.get(id);
      if (existingIdx !== undefined) {
        if (label && participants[existingIdx].label === id) {
          participants[existingIdx].label = label;
        }
        return;
      }
      seen.set(id, participants.length);
      participants.push({ id, label: label || id, x: 0 });
    };

    const messages: MermaidSequenceMessage[] = [];
    for (let i = 1; i < lines.length; i += 1) {
      const line = lines[i];
      const pMatch = line.match(/^(?:participant|actor)\s+([a-zA-Z0-9_.]+(?:-[a-zA-Z0-9_.]+)*)(?:\s+as\s+(.+))?$/i);
      if (pMatch) {
        ensureParticipant(pMatch[1], pMatch[2]?.trim());
        continue;
      }
      const msgMatch = line.match(
        /^([a-zA-Z0-9_.]+(?:-[a-zA-Z0-9_.]+)*)\s*(-->>|->>|-->|->)\s*([a-zA-Z0-9_.]+(?:-[a-zA-Z0-9_.]+)*)\s*:\s*(.+)$/,
      );
      if (msgMatch) {
        const from = msgMatch[1];
        const arrow = msgMatch[2];
        const to = msgMatch[3];
        const label = msgMatch[4].trim();
        ensureParticipant(from);
        ensureParticipant(to);
        messages.push({
          id: `seq-${messages.length + 1}`,
          from,
          to,
          label,
          dashed: arrow.startsWith("--"),
          y: 88 + messages.length * 48,
        });
      }
    }
    if (participants.length === 0) return null;
    const spacing = 180;
    participants.forEach((p, idx) => {
      p.x = 100 + idx * spacing;
    });
    const width = Math.max(360, participants.length * spacing + 40);
    const height = Math.max(200, 120 + messages.length * 48);
    return { diagramType: "sequence", participants, messages, width, height };
  }

  // Flowchart / Graph / State diagram
  const flowMatch = header.match(/^(?:flowchart|graph)\s+(TD|TB|LR|RL|BT)\b/i);
  const stateMatch = /^stateDiagram(?:-v2)?\b/i.test(header);
  if (!flowMatch && !stateMatch) return null;

  const rawDir = flowMatch ? flowMatch[1].toUpperCase() : "TD";
  const direction: "TD" | "LR" | "BT" | "RL" =
    rawDir === "TB" ? "TD" : (rawDir as "TD" | "LR" | "BT" | "RL");
  const diagramType = stateMatch ? "state" : "flowchart";

  const nodeMap = new Map<string, { id: string; label: string; shape: MermaidLayoutNode["shape"] }>();
  const edges: MermaidLayoutEdge[] = [];

  const upsertNode = (token: string) => {
    const parsed = parseMermaidNodeToken(token);
    if (!parsed) return null;
    const prev = nodeMap.get(parsed.id);
    if (!prev) {
      nodeMap.set(parsed.id, {
        id: parsed.id,
        label: parsed.label || parsed.id,
        shape: parsed.shape,
      });
    } else if (parsed.label && prev.label === prev.id) {
      prev.label = parsed.label;
      prev.shape = parsed.shape;
    }
    return parsed.id;
  };

  for (let i = 1; i < lines.length; i += 1) {
    const line = lines[i].replace(/;$/, "").trim();
    if (!line || /^(?:subgraph|end|style|classDef|class|direction|note)\b/i.test(line)) continue;

    if (stateMatch) {
      const aliasMatch = line.match(/^state\s+"([^"]+)"\s+as\s+([a-zA-Z0-9_.-]+)$/i);
      if (aliasMatch) {
        nodeMap.set(aliasMatch[2], { id: aliasMatch[2], label: aliasMatch[1], shape: "round" });
        continue;
      }
      const trMatch = line.match(/^(\[\*\]|[a-zA-Z0-9_.-]+)\s*-->\s*(\[\*\]|[a-zA-Z0-9_.-]+)(?:\s*:\s*(.+))?$/);
      if (trMatch) {
        const from = upsertNode(trMatch[1]);
        const to = upsertNode(trMatch[2]);
        if (from && to) {
          edges.push({ id: `e-${edges.length + 1}`, from, to, label: trMatch[3]?.trim() });
        }
        continue;
      }
    }

    // Parse flowchart edges (including chained A --> B --> C and labeled edges).
    const arrowRe = /\s*(?:--([^->]+)-->|(-\.->|==>|-->)(?:\|([^|]+)\|)?)\s*/g;
    const parts: string[] = [];
    const connectors: { label?: string; dashed?: boolean; thick?: boolean }[] = [];
    let lastIdx = 0;
    let m: RegExpExecArray | null;
    while ((m = arrowRe.exec(line)) !== null) {
      parts.push(line.slice(lastIdx, m.index).trim());
      const arrowToken = m[2] ?? "-->";
      connectors.push({
        label: (m[1] ?? m[3])?.trim(),
        dashed: arrowToken === "-.->",
        thick: arrowToken === "==>",
      });
      lastIdx = m.index + m[0].length;
    }
    if (connectors.length > 0) {
      parts.push(line.slice(lastIdx).trim());
      for (let k = 0; k < connectors.length; k += 1) {
        const fromId = upsertNode(parts[k]);
        const toId = upsertNode(parts[k + 1]);
        if (fromId && toId) {
          edges.push({
            id: `e-${edges.length + 1}`,
            from: fromId,
            to: toId,
            label: connectors[k].label,
            dashed: connectors[k].dashed,
            thick: connectors[k].thick,
          });
        }
      }
      continue;
    }

    // Standalone node declaration.
    upsertNode(line);
  }

  if (nodeMap.size === 0) return null;

  // Topological rank assignment for clean layered layout.
  const ids = [...nodeMap.keys()];
  const rank = new Map<string, number>();
  ids.forEach((id) => rank.set(id, 0));
  for (let pass = 0; pass < ids.length; pass += 1) {
    let changed = false;
    for (const edge of edges) {
      if (edge.from === edge.to) continue;
      const fromR = rank.get(edge.from) ?? 0;
      const toR = rank.get(edge.to) ?? 0;
      if (toR <= fromR && fromR + 1 < ids.length) {
        rank.set(edge.to, fromR + 1);
        changed = true;
      }
    }
    if (!changed) break;
  }

  const layers = new Map<number, string[]>();
  for (const id of ids) {
    const r = rank.get(id) ?? 0;
    const list = layers.get(r) ?? [];
    list.push(id);
    layers.set(r, list);
  }

  const sortedRanks = [...layers.keys()].sort((a, b) => a - b);
  if (direction === "BT" || direction === "RL") sortedRanks.reverse();

  const horizontal = direction === "LR" || direction === "RL";
  const nodeW = 156;
  const nodeH = 46;
  const gapX = horizontal ? 86 : 44;
  const gapY = horizontal ? 36 : 66;
  const pad = 36;

  const maxLayerLen = Math.max(...sortedRanks.map((r) => layers.get(r)!.length));
  const layoutNodes: MermaidLayoutNode[] = [];

  sortedRanks.forEach((r, layerIdx) => {
    const group = layers.get(r)!;
    group.forEach((id, posIdx) => {
      const info = nodeMap.get(id)!;
      const offsetCenter = (maxLayerLen - group.length) / 2;
      const x = horizontal
        ? pad + layerIdx * (nodeW + gapX)
        : pad + (posIdx + offsetCenter) * (nodeW + gapX);
      const y = horizontal
        ? pad + (posIdx + offsetCenter) * (nodeH + gapY)
        : pad + layerIdx * (nodeH + gapY);
      layoutNodes.push({
        id: info.id,
        label: info.label,
        shape: info.shape,
        x,
        y,
        width: nodeW,
        height: nodeH,
      });
    });
  });

  const maxX = Math.max(...layoutNodes.map((n) => n.x + n.width));
  const maxY = Math.max(...layoutNodes.map((n) => n.y + n.height));

  return {
    diagramType,
    direction,
    nodes: layoutNodes,
    edges,
    width: Math.max(320, maxX + pad),
    height: Math.max(200, maxY + pad),
  };
}

/**
 * Format a structured Point-and-Revise message to send back into the active conversation.
 */
export function formatArtifactRevisionPrompt(
  artifact: Pick<ArtifactVersion, "id" | "version" | "title">,
  target: string,
  comment: string,
): string {
  const cleanTarget = target.trim() || "whole artifact";
  const cleanComment = comment.trim();
  return `[Artifact Revision: ${artifact.id} v${artifact.version} @ ${cleanTarget}] ${cleanComment}`;
}
