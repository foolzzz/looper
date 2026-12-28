export const SHELL_VISUAL_IFRAME_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'none'; frame-src 'none'";

export const SHELL_VISUAL_MIN_HEIGHT = 120;
export const SHELL_VISUAL_MAX_HEIGHT = 560;
export const SHELL_VISUAL_DEFAULT_HEIGHT = 240;

export type ShellInlineVisualSource = "fence" | "tag" | "directive";

export interface ShellInlineVisualSpec {
  visualId: string;
  kind: string;
  title: string;
  html: string;
  initialHeight: number;
  source: ShellInlineVisualSource;
  unclosed?: boolean;
}

export interface ExtractedShellVisualsResult {
  cleanText: string;
  blocks: ShellInlineVisualSpec[];
}

export function clampShellVisualHeight(
  raw: unknown,
  fallback: number = SHELL_VISUAL_DEFAULT_HEIGHT,
): number {
  const num = typeof raw === "number" ? raw : typeof raw === "string" ? Number(raw) : NaN;
  if (!Number.isFinite(num)) {
    return Math.min(SHELL_VISUAL_MAX_HEIGHT, Math.max(SHELL_VISUAL_MIN_HEIGHT, Math.round(fallback)));
  }
  return Math.min(SHELL_VISUAL_MAX_HEIGHT, Math.max(SHELL_VISUAL_MIN_HEIGHT, Math.round(num)));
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
  const regex = /([a-zA-Z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>}]+))/g;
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

function parseFenceHeader(info: string): {
  visualId?: string;
  kind: string;
  title: string;
  height: number;
} | null {
  const trimmed = (info || "").trim();
  if (!trimmed) return null;
  const firstSpace = trimmed.search(/\s/);
  const lang = (firstSpace === -1 ? trimmed : trimmed.slice(0, firstSpace)).toLowerCase();
  if (lang !== "looper-visual") return null;

  const rest = firstSpace === -1 ? "" : trimmed.slice(firstSpace + 1).trim();
  if (!rest) {
    return { kind: "html", title: "Interactive Visual", height: SHELL_VISUAL_DEFAULT_HEIGHT };
  }
  if (rest.startsWith("{")) {
    try {
      const parsed = JSON.parse(rest) as Record<string, unknown>;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const kind = typeof parsed.kind === "string" && parsed.kind.trim() ? parsed.kind.trim() : "html";
        const title =
          typeof parsed.title === "string" && parsed.title.trim()
            ? parsed.title.trim()
            : "Interactive Visual";
        const height = clampShellVisualHeight(parsed.height ?? parsed.initial_height);
        const visualId =
          typeof parsed.visual_id === "string" && parsed.visual_id.trim()
            ? parsed.visual_id.trim()
            : typeof parsed.id === "string" && parsed.id.trim()
              ? parsed.id.trim()
              : undefined;
        return { visualId, kind, title, height };
      }
    } catch {
      // Fall through to key=value parsing.
    }
  }
  const attrs = parseKeyValueAttributes(rest);
  return {
    visualId: attrs.visual_id || attrs.id || undefined,
    kind: attrs.kind || "html",
    title: attrs.title || "Interactive Visual",
    height: clampShellVisualHeight(attrs.height ?? attrs.initial_height),
  };
}

/**
 * Extracts ```` ```looper-visual ```` fences, ``<looper-visual>...</looper-visual>`` blocks,
 * and ``::looper-visual{...}`` directives from Markdown replies.
 * Unclosed streaming blocks emit a skeleton placeholder spec with ``unclosed: true``.
 */
export function extractInlineVisualBlocks(markdown: string): ExtractedShellVisualsResult {
  if (!markdown || !markdown.includes("looper-visual")) {
    return { cleanText: markdown || "", blocks: [] };
  }

  const blocks: ShellInlineVisualSpec[] = [];
  const keptLines: string[] = [];
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})\s*(.*)$/);
    if (fenceMatch) {
      const fenceChars = fenceMatch[1];
      const fenceChar = fenceChars[0];
      const fenceLen = fenceChars.length;
      const header = parseFenceHeader(fenceMatch[2]);
      if (header) {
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
        blocks.push({
          visualId: header.visualId || stableVisualId("shell-vis", `${blocks.length}:${header.kind}:${header.title}`),
          kind: header.kind,
          title: header.title,
          html: bodyLines.join("\n").trim(),
          initialHeight: header.height,
          source: "fence",
          unclosed: !closed,
        });
        continue;
      }
    }

    const directiveMatch = line.match(/^\s*::looper-visual\{([^}]+)\}\s*$/);
    if (directiveMatch) {
      const attrs = parseKeyValueAttributes(directiveMatch[1]);
      const kind = attrs.kind || "chart";
      const title = attrs.title || "Interactive Visual";
      const template = attrs.template || "summary";
      blocks.push({
        visualId: attrs.visual_id || attrs.id || stableVisualId("shell-dir", `${blocks.length}:${kind}:${title}`),
        kind,
        title,
        html: `<div class="lv-card"><div class="lv-header"><h3>${escapeHtml(title)}</h3><span class="lv-pill">${escapeHtml(kind)}</span></div><p class="lv-muted">${escapeHtml(template)}</p></div>`,
        initialHeight: clampShellVisualHeight(attrs.height ?? attrs.initial_height),
        source: "directive",
      });
      i += 1;
      continue;
    }

    const tagStartIdx = line.search(/<looper-visual\b/i);
    if (tagStartIdx !== -1) {
      const prefix = line.slice(0, tagStartIdx);
      if (prefix.trim()) keptLines.push(prefix);
      let chunk = line.slice(tagStartIdx);
      let closed = /<\/looper-visual>/i.test(chunk);
      i += 1;
      while (!closed && i < lines.length) {
        chunk += "\n" + lines[i];
        closed = /<\/looper-visual>/i.test(chunk);
        i += 1;
      }
      const m = chunk.match(/<looper-visual\b([^>]*)>([\s\S]*?)(?:<\/looper-visual>|$)/i);
      if (m) {
        const attrs = parseKeyValueAttributes(m[1] || "");
        const kind = attrs.kind || "html";
        const title = attrs.title || "Interactive Visual";
        blocks.push({
          visualId: attrs.visual_id || attrs.id || stableVisualId("shell-tag", `${blocks.length}:${kind}:${title}`),
          kind,
          title,
          html: (m[2] || "").trim(),
          initialHeight: clampShellVisualHeight(attrs.height ?? attrs.initial_height),
          source: "tag",
          unclosed: !closed,
        });
        const afterClose = chunk.replace(/<looper-visual\b[^>]*>[\s\S]*?(?:<\/looper-visual>|$)/i, "");
        if (afterClose.trim()) keptLines.push(afterClose);
      }
      continue;
    }

    keptLines.push(line);
    i += 1;
  }

  return {
    cleanText: keptLines.join("\n").replace(/\n{3,}/g, "\n\n").trim(),
    blocks,
  };
}

/**
 * Defense-in-depth HTML sanitization for Quick Ask shell inline visuals.
 * Strips nested frames/embeds, CSP/refresh meta injections, external network URLs,
 * and dangerous URI schemes while keeping safe inline HTML/SVG/CSS/JS inside the sandbox.
 */
export function sanitizeShellVisualHtml(raw: string): string {
  return (raw || "")
    .replace(/<meta\b[^>]*http-equiv\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)[^>]*>/gi, "")
    .replace(/<base\b[^>]*>/gi, "")
    .replace(/<(iframe|object|embed|applet)\b[\s\S]*?(?:<\/\1>|\/?>)/gi, "")
    .replace(
      /\b(src|href|xlink:href|action|formaction)\s*=\s*(?:"\s*(?:https?:|\/\/|javascript:|vbscript:|data\s*:\s*text\/html)[^"]*"|'\s*(?:https?:|\/\/|javascript:|vbscript:|data\s*:\s*text\/html)[^']*'|[^\s>]*(?:https?:|\/\/|javascript:|vbscript:)[^\s>]*)/gi,
      '$1="#"',
    )
    .replace(/url\(\s*["']?\s*(?:https?:|\/\/)[^)]*\)/gi, "none")
    .replace(/@import\s+(?:url\([^)]*\)|"[^"]*"|'[^']*')[^;]*;?/gi, "");
}

const SHELL_VISUAL_TOKEN_STYLES = `<style data-looper-visual-tokens="1">
:root, html[data-theme="dark"] {
  --lv-bg: #17171b;
  --lv-surface: #202026;
  --lv-fg: #ececf1;
  --lv-muted: #9b9ba8;
  --lv-border: rgba(255, 255, 255, 0.11);
  --lv-accent: #7c85e6;
}
html[data-theme="light"] {
  --lv-bg: #faf9f6;
  --lv-surface: #ffffff;
  --lv-fg: #1d1d22;
  --lv-muted: #646472;
  --lv-border: rgba(24, 24, 30, 0.12);
  --lv-accent: #4f5bd5;
}
html, body {
  margin: 0;
  padding: 10px;
  box-sizing: border-box;
  background: var(--lv-bg);
  color: var(--lv-fg);
  font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
  font-size: 12.5px;
  line-height: 1.45;
}
*, *::before, *::after { box-sizing: border-box; }
.lv-card {
  background: var(--lv-surface);
  border: 1px solid var(--lv-border);
  border-radius: 9px;
  padding: 12px;
}
.lv-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.lv-header h3 { margin: 0; font-size: 13px; font-weight: 600; }
.lv-pill {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--lv-border);
  color: var(--lv-muted);
}
.lv-muted { color: var(--lv-muted); margin: 0; }
</style>`;

function buildResizeBridgeScript(token: string): string {
  const safeToken = token.replace(/[^a-zA-Z0-9_-]/g, "");
  return `<script data-looper-visual-bridge="1">
(function(){
  var TOKEN=${JSON.stringify(safeToken)};
  var lastHeight=0;
  function reportHeight(){
    try{
      var b=document.body;
      var d=document.documentElement;
      var h=Math.max(b?b.scrollHeight:0, d?d.scrollHeight:0);
      if(h>0 && h!==lastHeight){
        lastHeight=h;
        window.parent.postMessage({type:"looper-visual:resize",token:TOKEN,height:h},"*");
      }
    }catch(e){}
  }
  window.addEventListener("message",function(ev){
    var m=ev&&ev.data;
    if(!m||m.token!==TOKEN)return;
    if(m.type==="looper-visual:theme"&&(m.theme==="dark"||m.theme==="light")){
      document.documentElement.setAttribute("data-theme",m.theme);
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
 * Generates a strict CSP-hardened ``srcdoc`` HTML string for ``<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">``.
 */
export function buildSafeShellVisualSrcDoc(
  spec: Pick<ShellInlineVisualSpec, "title" | "html">,
  options: { theme: "dark" | "light"; token: string },
): string {
  const theme = options.theme === "light" ? "light" : "dark";
  const sanitized = sanitizeShellVisualHtml(spec.html);
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${SHELL_VISUAL_IFRAME_CSP}">`;
  const bridge = buildResizeBridgeScript(options.token);
  const safeTitle = escapeHtml(spec.title || "Interactive Visual");

  return [
    "<!DOCTYPE html>",
    `<html data-theme="${theme}">`,
    "<head>",
    cspMeta,
    `<meta charset="utf-8"><title>${safeTitle}</title>`,
    SHELL_VISUAL_TOKEN_STYLES,
    "</head>",
    "<body>",
    sanitized,
    bridge,
    "</body>",
    "</html>",
  ].join("\n");
}

/**
 * Validates a ``looper-visual:resize`` postMessage event against ``expectedToken``
 * and clamps the height strictly within ``[120, 560]``.
 */
export function parseSafeVisualResizeEvent(data: unknown, expectedToken: string): number | null {
  if (!expectedToken || !data || typeof data !== "object") return null;
  const rec = data as Record<string, unknown>;
  if (rec.type !== "looper-visual:resize") return null;
  if (rec.token !== expectedToken) return null;
  if (typeof rec.height !== "number" || !Number.isFinite(rec.height) || rec.height <= 0) return null;
  return clampShellVisualHeight(rec.height);
}
