import { memo, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Code2, Layers, ShieldCheck } from "lucide-react";
import type { MarkdownArtifactRef } from "@/components/markdown";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useWorkLocale } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import {
  buildInlineVisualSrcDoc,
  clampInlineVisualHeight,
  parseInlineVisualResizeMessage,
  type InlineVisualSpec,
} from "@/lib/inline-visuals";
import { cn } from "@/lib/utils";

function readDocumentTheme(): "dark" | "light" {
  if (typeof document === "undefined") return "dark";
  return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
}

export interface InlineVisualCardProps {
  spec: InlineVisualSpec;
  onOpenArtifact?: (artifact: MarkdownArtifactRef) => void;
}

export const InlineVisualCard = memo(function InlineVisualCard({
  spec,
  onOpenArtifact,
}: InlineVisualCardProps) {
  const { tx } = useWorkLocale();
  const tokenRef = useRef<string>("");
  if (!tokenRef.current) {
    tokenRef.current = randomId();
  }
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const initialThemeRef = useRef<"dark" | "light">(readDocumentTheme());

  const [height, setHeight] = useState<number>(() => clampInlineVisualHeight(spec.initialHeight));
  const [collapsed, setCollapsed] = useState(false);
  const [showSource, setShowSource] = useState(false);

  // Sync height when spec.initialHeight changes.
  useEffect(() => {
    setHeight(clampInlineVisualHeight(spec.initialHeight));
  }, [spec.initialHeight]);

  // Listen for authenticated postMessage resize events from this iframe only.
  useEffect(() => {
    if (typeof window === "undefined") return;
    const expectedToken = tokenRef.current;
    const onMessage = (event: MessageEvent) => {
      const win = iframeRef.current?.contentWindow;
      if (!win || event.source !== win) return;
      const nextHeight = parseInlineVisualResizeMessage(event.data, expectedToken);
      if (nextHeight !== null) {
        setHeight(nextHeight);
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);

  // Watch host document data-theme changes and push theme updates into the sandboxed iframe without reloading.
  useEffect(() => {
    if (typeof document === "undefined" || typeof MutationObserver === "undefined") return;
    const token = tokenRef.current;
    const pushTheme = () => {
      const theme = readDocumentTheme();
      try {
        iframeRef.current?.contentWindow?.postMessage(
          { type: "looper-visual:theme", token, theme },
          "*",
        );
      } catch {
        // Ignore if iframe is not yet mounted.
      }
    };
    const observer = new MutationObserver(pushTheme);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
    return () => observer.disconnect();
  }, []);

  const srcDoc = useMemo(
    () =>
      spec.unclosed
        ? ""
        : buildInlineVisualSrcDoc(spec, {
            theme: initialThemeRef.current,
            token: tokenRef.current,
          }),
    [spec.html, spec.title, spec.unclosed],
  );

  if (spec.unclosed) {
    return (
      <div
        data-inline-visual-skeleton={spec.visualId}
        className="not-prose my-2.5 rounded-xl border border-border/80 bg-card/60 px-3.5 py-3 text-xs text-muted-foreground"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="truncate font-medium text-foreground">{spec.title}</span>
          <Badge variant="outline" className="text-[10px]">
            {tx("生成可视化中…", "Rendering visual…")}
          </Badge>
        </div>
        <div className="mt-2.5 h-16 animate-pulse rounded-lg bg-muted/50" />
      </div>
    );
  }

  return (
    <div
      data-inline-visual-card={spec.visualId}
      data-visual-kind={spec.kind}
      className="not-prose my-2.5 overflow-hidden rounded-xl border border-border/80 bg-card/70 shadow-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-muted/30 px-3 py-1.5 text-xs">
        <div className="flex min-w-0 items-center gap-2">
          <button
            type="button"
            data-inline-visual-collapse=""
            aria-expanded={!collapsed}
            aria-label={collapsed ? tx("展开可视化", "Expand visual") : tx("折叠可视化", "Collapse visual")}
            onClick={() => setCollapsed((prev) => !prev)}
            className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {collapsed ? (
              <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
            ) : (
              <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
            )}
          </button>
          <span className="truncate font-medium text-foreground" title={spec.title}>
            {spec.title}
          </span>
          <Badge variant="outline" className="shrink-0 text-[10px]">
            {spec.kind}
          </Badge>
          <span
            className="hidden items-center gap-1 text-[10px] text-muted-foreground sm:inline-flex"
            title={tx("零外网请求 CSP 沙箱隔离渲染", "Rendered in zero-network CSP sandbox")}
          >
            <ShieldCheck className="h-3 w-3 text-success" aria-hidden="true" />
            {tx("沙箱", "Sandboxed")}
          </span>
        </div>

        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-inline-visual-source-toggle=""
            aria-pressed={showSource}
            onClick={() => {
              setCollapsed(false);
              setShowSource((prev) => !prev);
            }}
            className="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
          >
            <Code2 className="h-3 w-3" aria-hidden="true" />
            <span>{showSource ? tx("隐藏源码", "Hide Source") : tx("查看源码", "Source")}</span>
          </Button>
          {onOpenArtifact && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              data-inline-visual-expand-canvas=""
              onClick={() =>
                onOpenArtifact({
                  id: spec.visualId,
                  title: spec.title,
                  kind: "html",
                  version: 1,
                })
              }
              className="h-6 gap-1 px-2 text-[11px] text-primary hover:bg-primary/10"
            >
              <Layers className="h-3 w-3" aria-hidden="true" />
              <span>{tx("展开到画布", "Open in Canvas")}</span>
            </Button>
          )}
        </div>
      </div>

      {!collapsed && (
        <div className="bg-background">
          <iframe
            ref={iframeRef}
            title={spec.title}
            srcDoc={srcDoc}
            sandbox="allow-scripts"
            referrerPolicy="no-referrer"
            style={{ height: `${height}px` }}
            className={cn(
              "block w-full border-0 transition-[height] duration-150",
              showSource && "border-b border-border/70",
            )}
          />
          {showSource && (
            <pre
              data-inline-visual-source=""
              className="max-h-60 overflow-auto bg-muted/35 p-3 font-mono text-[11px] leading-relaxed text-muted-foreground"
            >
              <code>{spec.html}</code>
            </pre>
          )}
        </div>
      )}
    </div>
  );
});
