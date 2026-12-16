import { useCallback, useEffect, useRef, useState } from "react";
import {
  Crosshair,
  ExternalLink,
  Link2,
  Monitor,
  RefreshCw,
  Send,
  Smartphone,
  Tablet,
} from "lucide-react";
import { PopoutButton } from "@/components/popout-button";
import { Button } from "@/components/ui/button";
import { fetchTaskPortsList, type TaskLocalPort } from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { isMissingOperation } from "@/lib/work";

export type PreviewViewport = "desktop" | "tablet" | "mobile";

export interface CapturedDesignElement {
  tagName: string;
  selector: string;
  textSnippet: string;
  outerHTMLSnippet: string;
  computedStyles: {
    display: string;
    color: string;
    backgroundColor: string;
    fontSize: string;
    padding: string;
    margin: string;
    width: string;
    height: string;
  };
  rect: {
    width: number;
    height: number;
    x: number;
    y: number;
  };
}

const VIEWPORTS: { id: PreviewViewport; label: string; width: string; icon: typeof Monitor }[] = [
  { id: "desktop", label: "桌面", width: "100%", icon: Monitor },
  { id: "tablet", label: "平板", width: "768px", icon: Tablet },
  { id: "mobile", label: "手机", width: "390px", icon: Smartphone },
];

export function sanitizePreviewUrl(raw: string): { ok: true; url: string } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: false, error: "请输入预览地址" };
  const candidate = /^https?:\/\//i.test(trimmed)
    ? trimmed
    : (/^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(trimmed) ? `http://${trimmed}` : trimmed);
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return { ok: false, error: "仅支持 http:// 或 https:// 预览地址" };
    }
    return { ok: true, url: parsed.toString() };
  } catch {
    return { ok: false, error: "预览地址格式无效，请输入如 http://127.0.0.1:5173" };
  }
}

export function buildElementSelector(el: Element): string {
  if (el.id) return `#${el.id}`;
  const parts: string[] = [];
  let cur: Element | null = el;
  while (cur && parts.length < 4 && cur.tagName.toLowerCase() !== "html") {
    const tag = cur.tagName.toLowerCase();
    if (cur.id) {
      parts.unshift(`#${cur.id}`);
      break;
    }
    const classes = [...cur.classList]
      .filter((c) => c && !c.startsWith("looper-design-"))
      .slice(0, 2)
      .map((c) => `.${c}`)
      .join("");
    parts.unshift(`${tag}${classes}`);
    cur = cur.parentElement;
  }
  return parts.join(" > ") || el.tagName.toLowerCase();
}

export function captureElementMetadata(el: Element, win: Window): CapturedDesignElement {
  const style = win.getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  const textSnippet = (el.textContent ?? "").replace(/\s+/g, " ").trim().slice(0, 120);
  const outerHTMLSnippet = (el.outerHTML ?? "").replace(/\s+/g, " ").trim().slice(0, 240);
  return {
    tagName: el.tagName.toLowerCase(),
    selector: buildElementSelector(el),
    textSnippet,
    outerHTMLSnippet,
    computedStyles: {
      display: style.display || "",
      color: style.color || "",
      backgroundColor: style.backgroundColor || "",
      fontSize: style.fontSize || "",
      padding: style.padding || "",
      margin: style.margin || "",
      width: style.width || "",
      height: style.height || "",
    },
    rect: {
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      x: Math.round(rect.x),
      y: Math.round(rect.y),
    },
  };
}

export function formatDesignElementContext(info: CapturedDesignElement, previewUrl: string): string {
  const lines = [
    "### 页面元素上下文（Design Mode）",
    `- **预览地址**: \`${previewUrl}\``,
    `- **元素**: \`<${info.tagName}>\` · 选择器 \`${info.selector}\``,
    `- **尺寸/位置**: ${info.rect.width}×${info.rect.height}px @ (${info.rect.x}, ${info.rect.y})`,
    `- **计算样式**: display=${info.computedStyles.display || "-"}, font=${info.computedStyles.fontSize || "-"}, color=${info.computedStyles.color || "-"}, bg=${info.computedStyles.backgroundColor || "-"}, padding=${info.computedStyles.padding || "-"}, margin=${info.computedStyles.margin || "-"}`,
  ];
  if (info.textSnippet) {
    lines.push(`- **文本摘录**: ${info.textSnippet}`);
  }
  if (info.outerHTMLSnippet) {
    lines.push("```html", info.outerHTMLSnippet, "```");
  }
  return lines.join("\n");
}

export function WorkLivePreview({
  taskId,
  onInsertElementContext,
}: {
  taskId: string;
  onInsertElementContext?: (markdownBlock: string) => void;
}) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [ports, setPorts] = useState<TaskLocalPort[]>([]);
  const [portsLoading, setPortsLoading] = useState(true);
  const [portsError, setPortsError] = useState("");
  const [portsRevision, setPortsRevision] = useState(0);

  const [urlInput, setUrlInput] = useState("");
  const [activeUrl, setActiveUrl] = useState("");
  const [urlError, setUrlError] = useState("");
  const [reloadKey, setReloadKey] = useState(0);
  const [viewport, setViewport] = useState<PreviewViewport>("desktop");

  const [designMode, setDesignMode] = useState(false);
  const [crossOriginBlocked, setCrossOriginBlocked] = useState(false);
  const [captureNotice, setCaptureNotice] = useState("");
  const [manualNote, setManualNote] = useState("");
  const [iframeLoadTick, setIframeLoadTick] = useState(0);

  useEffect(() => {
    setPorts([]);
    setPortsError("");
    setUrlInput("");
    setActiveUrl("");
    setUrlError("");
    setDesignMode(false);
    setCrossOriginBlocked(false);
    setCaptureNotice("");
    setManualNote("");
  }, [taskId]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setPortsLoading(true);
    setPortsError("");
    fetchTaskPortsList(taskId, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setPorts(res.ports);
        setPortsLoading(false);
        if (res.ports.length > 0) {
          setActiveUrl((prev) => {
            if (prev) return prev;
            setUrlInput(res.ports[0].url);
            return res.ports[0].url;
          });
        }
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setPortsError(
          isMissingOperation(err)
            ? "当前服务器版本暂不支持本地端口探测（tasks.ports_list）。"
            : errorText(err),
        );
        setPortsLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, portsRevision]);

  const applyUrl = useCallback((raw: string) => {
    const parsed = sanitizePreviewUrl(raw);
    if (!parsed.ok) {
      setUrlError(parsed.error);
      return;
    }
    setUrlError("");
    setCrossOriginBlocked(false);
    setCaptureNotice("");
    setUrlInput(parsed.url);
    setActiveUrl(parsed.url);
    setReloadKey((n) => n + 1);
  }, []);

  // Attach same-origin Design Mode hover & click inspection inside the iframe document.
  useEffect(() => {
    if (!designMode || !activeUrl) {
      setCrossOriginBlocked(false);
      return;
    }
    const iframe = iframeRef.current;
    if (!iframe) return;

    let doc: Document | null = null;
    let win: Window | null = null;
    try {
      doc = iframe.contentDocument;
      win = iframe.contentWindow;
      // Touching location.href forces a SecurityError check on cross-origin iframes.
      if (!doc || !win || !doc.documentElement) {
        setCrossOriginBlocked(true);
        return;
      }
      void doc.location.href;
    } catch {
      setCrossOriginBlocked(true);
      return;
    }

    setCrossOriginBlocked(false);
    const highlight = doc.createElement("div");
    highlight.setAttribute("data-looper-design-overlay", "true");
    highlight.style.position = "fixed";
    highlight.style.pointerEvents = "none";
    highlight.style.zIndex = "2147483647";
    highlight.style.border = "2px solid #6366f1";
    highlight.style.backgroundColor = "rgba(99, 102, 241, 0.12)";
    highlight.style.boxSizing = "border-box";
    highlight.style.display = "none";
    doc.body?.appendChild(highlight);

    const onMouseMove = (event: MouseEvent) => {
      const target = event.target;
      if (!(target instanceof doc!.defaultView!.Element) && !(target instanceof Element)) return;
      const el = target as Element;
      if (el === highlight) return;
      const rect = el.getBoundingClientRect();
      highlight.style.display = "block";
      highlight.style.left = `${rect.left}px`;
      highlight.style.top = `${rect.top}px`;
      highlight.style.width = `${rect.width}px`;
      highlight.style.height = `${rect.height}px`;
    };

    const onMouseLeave = () => {
      highlight.style.display = "none";
    };

    const onClick = (event: MouseEvent) => {
      const target = event.target as Element | null;
      if (!target || target === highlight) return;
      event.preventDefault();
      event.stopPropagation();
      const info = captureElementMetadata(target, win!);
      const block = formatDesignElementContext(info, activeUrl);
      onInsertElementContext?.(block);
      setCaptureNotice(`已捕获元素 ${info.selector} 并插入对话`);
    };

    doc.addEventListener("mousemove", onMouseMove, true);
    doc.addEventListener("mouseleave", onMouseLeave, true);
    doc.addEventListener("click", onClick, true);

    return () => {
      try {
        doc?.removeEventListener("mousemove", onMouseMove, true);
        doc?.removeEventListener("mouseleave", onMouseLeave, true);
        doc?.removeEventListener("click", onClick, true);
        highlight.remove();
      } catch {
        // Ignore cleanup errors if the iframe navigated cross-origin.
      }
    };
  }, [designMode, activeUrl, iframeLoadTick, onInsertElementContext]);

  const insertManualContext = () => {
    const note = manualNote.trim();
    if (!note || !onInsertElementContext) return;
    const viewportLabel = VIEWPORTS.find((v) => v.id === viewport)?.label ?? viewport;
    const lines = [
      "### 页面预览备注（Design Mode）",
      ...(activeUrl ? [`- **预览地址**: \`${activeUrl}\`（视口：${viewportLabel}）`] : []),
      `- **选中区域/选择器备注**: ${note}`,
    ];
    onInsertElementContext(lines.join("\n"));
    setManualNote("");
    setCaptureNotice("已将预览选择器备注插入对话");
  };

  const insertPreviewUrl = () => {
    if (!activeUrl || !onInsertElementContext) return;
    onInsertElementContext(`预览地址：\`${activeUrl}\``);
    setCaptureNotice("已将当前预览 URL 插入对话");
  };

  const activeViewport = VIEWPORTS.find((v) => v.id === viewport) ?? VIEWPORTS[0];

  return (
    <section aria-label="实时 Web 预览" className="flex h-full min-h-0 flex-1 flex-col">
      <div className="shrink-0 space-y-2 border-b border-border/80 bg-muted/20 px-3 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] font-medium text-muted-foreground">本地端口：</span>
          {portsLoading && ports.length === 0 ? (
            <span className="text-[11px] text-muted-foreground">探测中…</span>
          ) : ports.length === 0 ? (
            <span className="text-[11px] text-muted-foreground">未检测到本地开发端口</span>
          ) : (
            ports.map((item) => {
              const selected = activeUrl.replace(/\/$/, "") === item.url.replace(/\/$/, "");
              const label = `${item.host === "127.0.0.1" ? "127.0.0.1" : "localhost"}:${item.port}`;
              return (
                <button
                  key={`${item.host}:${item.port}`}
                  type="button"
                  onClick={() => applyUrl(item.url)}
                  title={`${item.process} (PID ${item.pid}) · ${item.url}`}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-[11px] transition-colors",
                    selected
                      ? "border-primary/40 bg-primary/15 font-medium text-primary"
                      : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground",
                  )}
                >
                  <span>{label}</span>
                  <span className="font-sans text-[10px] opacity-75">{item.process}</span>
                </button>
              );
            })
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={portsLoading}
            onClick={() => setPortsRevision((n) => n + 1)}
            aria-label="重新探测端口"
            className="ml-auto h-6 px-2 text-[11px]"
          >
            <RefreshCw className={cn("mr-1 h-3 w-3", portsLoading && "animate-spin")} aria-hidden="true" />
            探测端口
          </Button>
        </div>
        {portsError && <p role="alert" className="text-[11px] text-destructive">{portsError}</p>}

        <form
          onSubmit={(e) => {
            e.preventDefault();
            applyUrl(urlInput);
          }}
          className="flex flex-wrap items-center gap-1.5"
        >
          <input
            type="text"
            value={urlInput}
            onChange={(e) => setUrlInput(e.target.value)}
            placeholder="http://127.0.0.1:5173"
            aria-label="预览地址"
            className="h-7 min-w-[12rem] flex-1 rounded-md border border-input bg-background px-2.5 font-mono text-xs text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
          />
          <Button type="submit" variant="outline" size="sm" className="h-7 px-2.5 text-xs">
            打开
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={!activeUrl}
            aria-label="刷新预览"
            title="刷新预览"
            onClick={() => setReloadKey((n) => n + 1)}
            className="h-7 px-2 text-xs"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
          <div role="group" aria-label="预览视口切换" className="inline-flex rounded-md border border-border bg-background/80 p-0.5">
            {VIEWPORTS.map((vp) => {
              const Icon = vp.icon;
              const active = viewport === vp.id;
              return (
                <button
                  key={vp.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setViewport(vp.id)}
                  className={cn(
                    "inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] transition-colors",
                    active ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  <Icon className="h-3 w-3" aria-hidden="true" />
                  <span>{vp.label}</span>
                </button>
              );
            })}
          </div>
          <Button
            type="button"
            variant={designMode ? "default" : "outline"}
            size="sm"
            aria-pressed={designMode}
            onClick={() => {
              setDesignMode((prev) => !prev);
              setCaptureNotice("");
            }}
            className="h-7 gap-1 px-2 text-xs"
          >
            <Crosshair className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Design Mode (点选元素)</span>
          </Button>
          {activeUrl && (
            <a
              href={activeUrl}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="外部浏览器打开"
              title="在新标签页打开预览"
              className="inline-flex h-7 items-center gap-1 rounded-md border border-border px-2 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            >
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
              <span className="hidden sm:inline">外部打开</span>
            </a>
          )}
          <PopoutButton
            popoutKey={`preview:${taskId}`}
            routeHash={`work/task/${encodeURIComponent(taskId)}`}
          />
        </form>
        {urlError && <p role="alert" className="text-[11px] text-destructive">{urlError}</p>}

        {designMode && (
          <div
            data-design-capture-bar=""
            className="space-y-1.5 rounded-md border border-primary/25 bg-primary/5 p-2 text-xs"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11px] text-foreground">
                {crossOriginBlocked
                  ? "当前预览与控制台不同源，浏览器已阻止直接读取 iframe DOM；可使用下方快捷备注捕获上下文。"
                  : "点选预览中的任意页面元素即可自动提取选择器与样式到对话，或使用下方快捷备注。"}
              </span>
              {activeUrl && onInsertElementContext && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={insertPreviewUrl}
                  className="h-6 gap-1 px-2 text-[11px]"
                >
                  <Link2 className="h-3 w-3" aria-hidden="true" />
                  <span>填入当前预览 URL 到对话</span>
                </Button>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              <input
                type="text"
                value={manualNote}
                onChange={(e) => setManualNote(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    insertManualContext();
                  }
                }}
                placeholder="选中区域/选择器备注（如 .hero-cta 按钮间距偏小）…"
                aria-label="选中区域/选择器备注"
                className="h-7 min-w-[12rem] flex-1 rounded-md border border-input bg-background px-2 text-xs text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
              />
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!manualNote.trim() || !onInsertElementContext}
                onClick={insertManualContext}
                className="h-7 gap-1 px-2.5 text-xs"
              >
                <Send className="h-3 w-3" aria-hidden="true" />
                <span>插入备注到对话</span>
              </Button>
            </div>
          </div>
        )}
        {captureNotice && <p role="status" className="text-[11px] text-primary">{captureNotice}</p>}
      </div>

      <div className="flex min-h-0 flex-1 items-stretch justify-center overflow-auto bg-muted/15 p-3">
        {!activeUrl ? (
          <div className="flex flex-col items-center justify-center gap-1.5 text-center text-xs text-muted-foreground">
            <p>选择上方探测到的本地端口，或输入本地开发服务器 URL 开始实时预览</p>
            <p>开启 Design Mode 后可点选元素并将结构化上下文一键插入对话</p>
          </div>
        ) : (
          <div
            data-preview-frame-shell=""
            className="flex h-full min-h-[240px] max-w-full flex-col overflow-hidden rounded-lg border border-border bg-background shadow-sm transition-[width] duration-200 motion-reduce:transition-none"
            style={{ width: activeViewport.width }}
          >
            <iframe
              key={`${activeUrl}::${reloadKey}`}
              ref={iframeRef}
              src={activeUrl}
              title={`实时预览 ${activeUrl}`}
              onLoad={() => setIframeLoadTick((n) => n + 1)}
              className="h-full min-h-[240px] w-full flex-1 border-0 bg-background"
            />
          </div>
        )}
      </div>
    </section>
  );
}
