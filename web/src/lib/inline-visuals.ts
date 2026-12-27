import { ARTIFACT_IFRAME_CSP, sanitizeArtifactHtml } from "@/lib/artifacts";

export const INLINE_VISUAL_IFRAME_CSP = ARTIFACT_IFRAME_CSP;
export const INLINE_VISUAL_MIN_HEIGHT = 120;
export const INLINE_VISUAL_MAX_HEIGHT = 720;
export const INLINE_VISUAL_DEFAULT_HEIGHT = 280;

export type InlineVisualSource = "fence" | "directive" | "metadata";

export interface InlineVisualSpec {
  visualId: string;
  kind: string;
  title: string;
  html: string;
  template?: string;
  data?: Record<string, unknown>;
  initialHeight: number;
  source: InlineVisualSource;
  unclosed?: boolean;
}

export interface InlineVisualMetadataPayload {
  visual_id?: string;
  kind?: string;
  title?: string;
  html?: string;
  template?: string;
  data?: Record<string, unknown>;
  initial_height?: number;
}

export function clampInlineVisualHeight(
  raw: unknown,
  fallback: number = INLINE_VISUAL_DEFAULT_HEIGHT,
): number {
  const num = typeof raw === "number" ? raw : typeof raw === "string" ? Number(raw) : NaN;
  if (!Number.isFinite(num)) {
    return Math.min(INLINE_VISUAL_MAX_HEIGHT, Math.max(INLINE_VISUAL_MIN_HEIGHT, Math.round(fallback)));
  }
  return Math.min(INLINE_VISUAL_MAX_HEIGHT, Math.max(INLINE_VISUAL_MIN_HEIGHT, Math.round(num)));
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function parseKeyValueAttributes(meta: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  const regex = /([a-zA-Z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s}]+))/g;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(meta)) !== null) {
    const key = match[1].toLowerCase();
    const val = (match[2] ?? match[3] ?? match[4] ?? "").trim();
    if (val) attrs[key] = val;
  }
  return attrs;
}

function stableVisualId(prefix: string, seed: string): string {
  let hash = 2166136261;
  for (let i = 0; i < seed.length; i += 1) {
    hash ^= seed.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${prefix}-${(hash >>> 0).toString(16).padStart(8, "0")}`;
}

export interface ParsedVisualHeader {
  visualId?: string;
  kind: string;
  title: string;
  height: number;
  template?: string;
  data?: Record<string, unknown>;
}

/**
 * Parse the info string of a ```` ```looper-visual ... ```` code fence.
 * Accepts JSON metadata (`{"kind":"cost_review","title":"...","height":320}`)
 * or key=value pairs (`kind="chart" title="..." height="280"`).
 */
export function parseInlineVisualFenceHeader(info: string): ParsedVisualHeader | null {
  const trimmed = (info || "").trim();
  if (!trimmed) return null;
  const firstSpace = trimmed.search(/\s/);
  const lang = (firstSpace === -1 ? trimmed : trimmed.slice(0, firstSpace)).toLowerCase();
  if (lang !== "looper-visual") return null;

  const rest = firstSpace === -1 ? "" : trimmed.slice(firstSpace + 1).trim();
  if (!rest) {
    return { kind: "html", title: "Interactive Visual", height: INLINE_VISUAL_DEFAULT_HEIGHT };
  }

  if (rest.startsWith("{")) {
    try {
      const parsed = JSON.parse(rest) as Record<string, unknown>;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const kind = typeof parsed.kind === "string" && parsed.kind.trim() ? parsed.kind.trim() : "html";
        const title = typeof parsed.title === "string" && parsed.title.trim() ? parsed.title.trim() : "Interactive Visual";
        const height = clampInlineVisualHeight(parsed.height ?? parsed.initial_height);
        const visualId = typeof parsed.visual_id === "string" && parsed.visual_id.trim()
          ? parsed.visual_id.trim()
          : typeof parsed.id === "string" && parsed.id.trim()
            ? parsed.id.trim()
            : undefined;
        const template = typeof parsed.template === "string" && parsed.template.trim()
          ? parsed.template.trim()
          : undefined;
        const data = parsed.data && typeof parsed.data === "object" && !Array.isArray(parsed.data)
          ? (parsed.data as Record<string, unknown>)
          : undefined;
        return { visualId, kind, title, height, template, data };
      }
    } catch {
      // Fall through to key=value parsing for partially streamed headers.
    }
  }

  const attrs = parseKeyValueAttributes(rest);
  return {
    visualId: attrs.visual_id || attrs.id || undefined,
    kind: attrs.kind || "html",
    title: attrs.title || "Interactive Visual",
    height: clampInlineVisualHeight(attrs.height ?? attrs.initial_height),
    template: attrs.template || undefined,
  };
}

/**
 * Render a deterministic, zero-external-network HTML card for built-in directive templates.
 */
export function renderBuiltInVisualTemplate(
  template: string | undefined,
  title: string,
  kind: string,
  data?: Record<string, unknown>,
): string {
  const safeTitle = escapeHtml(title);
  const safeKind = escapeHtml(kind);
  const items = Array.isArray(data?.items)
    ? (data.items as Array<Record<string, unknown>>)
    : [];

  if (template === "bar_comparison") {
    const rows = items.length > 0
      ? items
      : [
          { label: "Baseline", value: 100, unit: "%" },
          { label: "Optimized", value: 68, unit: "%" },
        ];
    const maxVal = Math.max(1, ...rows.map((r) => Number(r.value) || 0));
    const barsHtml = rows
      .slice(0, 12)
      .map((row) => {
        const label = escapeHtml(String(row.label ?? "Item"));
        const val = Number(row.value) || 0;
        const unit = escapeHtml(String(row.unit ?? ""));
        const pct = Math.max(4, Math.min(100, Math.round((val / maxVal) * 100)));
        return `<div class="lv-bar-row"><div class="lv-bar-head"><span>${label}</span><strong>${escapeHtml(String(val))}${unit}</strong></div><div class="lv-bar-track"><div class="lv-bar-fill" style="width:${pct}%"></div></div></div>`;
      })
      .join("");
    return `<div class="lv-card"><div class="lv-header"><h3>${safeTitle}</h3><span class="lv-pill">${safeKind}</span></div><div class="lv-bars">${barsHtml}</div></div>`;
  }

  if (template === "kpi_summary" || template === "cost_review") {
    const metrics = items.length > 0
      ? items
      : [
          { label: "First-Pass Rate", value: "—", tone: "accent" },
          { label: "Avg Attempts", value: "—", tone: "muted" },
          { label: "Cost / Task", value: "—", tone: "success" },
        ];
    const gridHtml = metrics
      .slice(0, 6)
      .map((m) => {
        const label = escapeHtml(String(m.label ?? "Metric"));
        const value = escapeHtml(String(m.value ?? "—"));
        return `<div class="lv-kpi"><div class="lv-kpi-label">${label}</div><div class="lv-kpi-val">${value}</div></div>`;
      })
      .join("");
    return `<div class="lv-card"><div class="lv-header"><h3>${safeTitle}</h3><span class="lv-pill">${safeKind}</span></div><div class="lv-kpi-grid">${gridHtml}</div></div>`;
  }

  return `<div class="lv-card"><div class="lv-header"><h3>${safeTitle}</h3><span class="lv-pill">${safeKind}</span></div><p class="lv-muted">Template: ${escapeHtml(template || "custom")}</p></div>`;
}

const DIRECTIVE_LINE_RE = /^\s*::looper-visual\{([^}]+)\}\s*$/;

/**
 * Parse a single-line ``::looper-visual{kind="..." title="..." template="..." height="280"}`` directive.
 */
export function parseInlineVisualDirective(line: string): InlineVisualSpec | null {
  const match = (line || "").match(DIRECTIVE_LINE_RE);
  if (!match) return null;
  const attrs = parseKeyValueAttributes(match[1]);
  const kind = attrs.kind || "chart";
  const title = attrs.title || "Interactive Visual";
  const template = attrs.template || "bar_comparison";
  const initialHeight = clampInlineVisualHeight(attrs.height ?? attrs.initial_height);
  const visualId = attrs.visual_id || attrs.id || stableVisualId("vis-dir", `${kind}:${title}:${template}`);
  const html = renderBuiltInVisualTemplate(template, title, kind);
  return {
    visualId,
    kind,
    title,
    html,
    template,
    initialHeight,
    source: "directive",
  };
}

/**
 * Normalize a structured ``metadata.inline_visuals[]`` entry into an ``InlineVisualSpec``.
 */
export function normalizeInlineVisualMetadata(
  payload: InlineVisualMetadataPayload,
  index: number,
): InlineVisualSpec | null {
  if (!payload || typeof payload !== "object") return null;
  const kind = typeof payload.kind === "string" && payload.kind.trim() ? payload.kind.trim() : "html";
  const title = typeof payload.title === "string" && payload.title.trim() ? payload.title.trim() : "Interactive Visual";
  const html = typeof payload.html === "string" && payload.html.trim()
    ? payload.html
    : payload.template
      ? renderBuiltInVisualTemplate(payload.template, title, kind, payload.data)
      : "";
  if (!html.trim()) return null;
  const visualId = typeof payload.visual_id === "string" && payload.visual_id.trim()
    ? payload.visual_id.trim()
    : stableVisualId("vis-meta", `${index}:${kind}:${title}`);
  return {
    visualId,
    kind,
    title,
    html,
    template: payload.template,
    data: payload.data,
    initialHeight: clampInlineVisualHeight(payload.initial_height),
    source: "metadata",
  };
}

/**
 * Extract all ``looper-visual`` fenced blocks and ``::looper-visual{...}`` directives from Markdown.
 */
export function extractInlineVisualsFromMarkdown(markdown: string): InlineVisualSpec[] {
  if (!markdown || (!markdown.includes("looper-visual"))) return [];
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const out: InlineVisualSpec[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})\s*(.*)$/);
    if (fenceMatch) {
      const fenceChars = fenceMatch[1];
      const fenceChar = fenceChars[0];
      const fenceLen = fenceChars.length;
      const header = parseInlineVisualFenceHeader(fenceMatch[2]);
      const closeRe = new RegExp(`^\\s*${fenceChar}{${fenceLen},}\\s*$`);
      const bodyLines: string[] = [];
      let closed = false;
      i += 1;
      while (i < lines.length) {
        if (closeRe.test(lines[i])) {
          closed = true;
          i += 1;
          break;
        }
        bodyLines.push(lines[i]);
        i += 1;
      }
      if (header) {
        const body = bodyLines.join("\n").trim();
        const html = body || (header.template ? renderBuiltInVisualTemplate(header.template, header.title, header.kind, header.data) : "");
        out.push({
          visualId: header.visualId || stableVisualId("vis-fence", `${out.length}:${header.kind}:${header.title}`),
          kind: header.kind,
          title: header.title,
          html,
          template: header.template,
          data: header.data,
          initialHeight: header.height,
          source: "fence",
          unclosed: !closed,
        });
      }
      continue;
    }

    const directive = parseInlineVisualDirective(line);
    if (directive) {
      out.push(directive);
    }
    i += 1;
  }

  return out;
}

/**
 * Defense-in-depth HTML sanitization layered on top of W14-A ``sanitizeArtifactHtml``.
 * Eliminates external resource probes, dangerous URI schemes, and form actions while
 * preserving safe inline HTML/SVG/CSS/JS inside the opaque-origin CSP sandbox.
 */
export function sanitizeInlineVisualHtml(raw: string): string {
  return sanitizeArtifactHtml(raw)
    // Neutralize javascript: / vbscript: / data:text/html navigation URLs.
    .replace(/\b(href|xlink:href|action|formaction)\s*=\s*(?:"\s*(?:javascript|vbscript|data\s*:\s*text\/html)[^"]*"|'\s*(?:javascript|vbscript|data\s*:\s*text\/html)[^']*'|[^\s>]*javascript:[^\s>]*)/gi, '$1="#"')
    // Strip external http(s):// or // URLs in CSS url(...) expressions.
    .replace(/url\(\s*["']?\s*(?:https?:|\/\/)[^)]*\)/gi, "none")
    // Strip external @import rules inside inline <style> blocks.
    .replace(/@import\s+(?:url\([^)]*\)|"[^"]*"|'[^']*')[^;]*;?/gi, "");
}

const VISUAL_TOKEN_STYLES = `<style data-looper-visual-tokens="1">
:root, html[data-theme="dark"] {
  --lv-bg: #17171b;
  --lv-surface: #202026;
  --lv-fg: #ececf1;
  --lv-muted: #9b9ba8;
  --lv-border: rgba(255, 255, 255, 0.11);
  --lv-accent: #7c85e6;
  --lv-success: #4ade80;
  --lv-warning: #fbbf24;
  --lv-danger: #f87171;
}
html[data-theme="light"] {
  --lv-bg: #faf9f6;
  --lv-surface: #ffffff;
  --lv-fg: #1d1d22;
  --lv-muted: #646472;
  --lv-border: rgba(24, 24, 30, 0.12);
  --lv-accent: #4f5bd5;
  --lv-success: #15803d;
  --lv-warning: #b45309;
  --lv-danger: #dc2626;
}
html, body {
  margin: 0;
  padding: 12px;
  box-sizing: border-box;
  background: var(--lv-bg);
  color: var(--lv-fg);
  font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 13px;
  line-height: 1.5;
}
*, *::before, *::after { box-sizing: border-box; }
.lv-card {
  background: var(--lv-surface);
  border: 1px solid var(--lv-border);
  border-radius: 10px;
  padding: 14px;
}
.lv-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 12px;
}
.lv-header h3 { margin: 0; font-size: 14px; font-weight: 600; }
.lv-pill {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--lv-border);
  color: var(--lv-muted);
}
.lv-muted { color: var(--lv-muted); margin: 0; }
.lv-bars { display: flex; flex-direction: column; gap: 10px; }
.lv-bar-head { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 4px; }
.lv-bar-track {
  height: 8px;
  border-radius: 999px;
  background: var(--lv-border);
  overflow: hidden;
}
.lv-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--lv-accent);
}
.lv-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 10px;
}
.lv-kpi {
  padding: 10px;
  border-radius: 8px;
  border: 1px solid var(--lv-border);
  background: var(--lv-bg);
}
.lv-kpi-label { font-size: 11px; color: var(--lv-muted); }
.lv-kpi-val { font-size: 18px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }
</style>`;

function buildInlineVisualBridgeScript(token: string): string {
  const safeToken = token.replace(/[^a-zA-Z0-9_-]/g, "");
  return `<script data-looper-visual-bridge="1">
(function(){
  var TOKEN=${JSON.stringify(safeToken)};
  var lastHeight=0;
  function reportHeight(){
    try{
      var body=document.body;
      var doc=document.documentElement;
      var h=Math.max(body?body.scrollHeight:0, doc?doc.scrollHeight:0);
      if(h>0 && h!==lastHeight){
        lastHeight=h;
        window.parent.postMessage({type:"looper-visual:resize",token:TOKEN,height:h},"*");
      }
    }catch(e){}
  }
  window.addEventListener("message",function(ev){
    var d=ev&&ev.data;
    if(!d||d.token!==TOKEN)return;
    if(d.type==="looper-visual:theme"&&(d.theme==="dark"||d.theme==="light")){
      document.documentElement.setAttribute("data-theme",d.theme);
      reportHeight();
    }
  });
  if(typeof ResizeObserver!=="undefined"&&document.body){
    try{
      var ro=new ResizeObserver(function(){reportHeight();});
      ro.observe(document.body);
    }catch(e){}
  }
  window.addEventListener("load",reportHeight);
  setTimeout(reportHeight,0);
})();
</script>`;
}

/**
 * Build a strict CSP-hardened HTML srcDoc with synchronized host dark/light CSS tokens
 * and nonce-authenticated height reporting for ``<iframe sandbox="allow-scripts" srcDoc={...} />``.
 */
export function buildInlineVisualSrcDoc(
  spec: Pick<InlineVisualSpec, "title" | "html">,
  options: { theme: "dark" | "light"; token: string },
): string {
  const theme = options.theme === "light" ? "light" : "dark";
  const sanitized = sanitizeInlineVisualHtml(spec.html);
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${INLINE_VISUAL_IFRAME_CSP}">`;
  const bridge = buildInlineVisualBridgeScript(options.token);
  const safeTitle = escapeHtml(spec.title || "Interactive Visual");

  const headPrefixRe = /^\s*(?:<!doctype\b[^>]*>\s*)?<html\b[^>]*>\s*<head\b[^>]*>/i;
  if (headPrefixRe.test(sanitized)) {
    let doc = sanitized.replace(headPrefixRe, (match) => {
      const themedMatch = /data-theme\s*=/i.test(match)
        ? match
        : match.replace(/<html\b/i, `<html data-theme="${theme}"`);
      return `${themedMatch}\n${cspMeta}\n${VISUAL_TOKEN_STYLES}`;
    });
    return /<\/body>/i.test(doc)
      ? doc.replace(/<\/body>/i, `${bridge}\n</body>`)
      : `${doc}\n${bridge}`;
  }

  return [
    "<!DOCTYPE html>",
    `<html data-theme="${theme}">`,
    "<head>",
    cspMeta,
    `<meta charset="utf-8"><title>${safeTitle}</title>`,
    VISUAL_TOKEN_STYLES,
    "</head>",
    "<body>",
    sanitized,
    bridge,
    "</body>",
    "</html>",
  ].join("\n");
}

/**
 * Validate a ``postMessage`` resize payload from an Inline Visual iframe.
 * Returns the clamped pixel height, or ``null`` if the message is invalid or carries a wrong token.
 */
export function parseInlineVisualResizeMessage(data: unknown, expectedToken: string): number | null {
  if (!expectedToken || !data || typeof data !== "object") return null;
  const rec = data as Record<string, unknown>;
  if (rec.type !== "looper-visual:resize") return null;
  if (rec.token !== expectedToken) return null;
  if (typeof rec.height !== "number" || !Number.isFinite(rec.height) || rec.height <= 0) return null;
  return clampInlineVisualHeight(rec.height);
}
