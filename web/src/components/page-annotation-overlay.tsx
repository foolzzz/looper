import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronUp, Crosshair, Send, SquareDashedMousePointer, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type {
  AnnotationSelectionMode,
  AnnotationSeverity,
  AnnotationViewportRect,
} from "@/lib/api-browser-annotations";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface PageAnnotationDraft {
  selectionMode: AnnotationSelectionMode;
  cssSelector: string;
  axRole: string;
  axName: string;
  elementTextExcerpt: string;
  viewportRect: AnnotationViewportRect;
  pageUrl: string;
  pageTitle: string;
  cropDataUrl?: string;
}

const SEVERITIES: readonly { value: AnnotationSeverity; zh: string; en: string }[] = [
  { value: "bug", zh: "缺陷", en: "Bug" },
  { value: "ux", zh: "体验", en: "UX" },
  { value: "copy", zh: "文案", en: "Copy" },
  { value: "question", zh: "疑问", en: "Question" },
];

export function cropImageElementToDataUrl(
  img: HTMLImageElement | null,
  displayRect: AnnotationViewportRect,
  padding = 24,
): string | undefined {
  if (!img) return undefined;
  const bounds = img.getBoundingClientRect();
  const displayW = bounds.width || img.clientWidth || img.naturalWidth;
  const displayH = bounds.height || img.clientHeight || img.naturalHeight;
  const naturalW = img.naturalWidth || displayW;
  const naturalH = img.naturalHeight || displayH;
  if (displayW <= 0 || displayH <= 0 || naturalW <= 0 || naturalH <= 0) {
    return undefined;
  }

  const scaleX = naturalW / displayW;
  const scaleY = naturalH / displayH;
  const sx = Math.max(0, Math.round(displayRect.x * scaleX - padding));
  const sy = Math.max(0, Math.round(displayRect.y * scaleY - padding));
  const sRight = Math.min(naturalW, Math.round((displayRect.x + displayRect.width) * scaleX + padding));
  const sBottom = Math.min(naturalH, Math.round((displayRect.y + displayRect.height) * scaleY + padding));
  const sw = Math.max(1, sRight - sx);
  const sh = Math.max(1, sBottom - sy);

  try {
    const canvas = document.createElement("canvas");
    canvas.width = sw;
    canvas.height = sh;
    const ctx = canvas.getContext("2d");
    if (!ctx) return undefined;
    ctx.drawImage(img, sx, sy, sw, sh, 0, 0, sw, sh);
    const dataUrl = canvas.toDataURL("image/png");
    return dataUrl.startsWith("data:image/") ? dataUrl : undefined;
  } catch {
    return undefined;
  }
}

export interface WebFrameAnnotationCanvasProps {
  active: boolean;
  mode: AnnotationSelectionMode;
  imgRef: React.RefObject<HTMLImageElement | null>;
  pageUrl: string;
  pageTitle: string;
  onPicked: (draft: PageAnnotationDraft) => void;
  onCancel: () => void;
}

/**
 * Interactive Web fallback overlay rendered directly over the shared browser frame image.
 * Supports point selection (`element` mode) and drag-rectangle selection (`region` mode),
 * producing a local Canvas cropped PNG preview without persisting unsaved drafts.
 */
export function WebFrameAnnotationCanvas({
  active,
  mode,
  imgRef,
  pageUrl,
  pageTitle,
  onPicked,
  onCancel,
}: WebFrameAnnotationCanvasProps) {
  const { tx } = useWorkLocale();
  const overlayRef = useRef<HTMLDivElement>(null);
  const [dragStart, setDragStart] = useState<{ x: number; y: number } | null>(null);
  const [dragCurrent, setDragCurrent] = useState<{ x: number; y: number } | null>(null);

  useEffect(() => {
    if (!active) {
      setDragStart(null);
      setDragCurrent(null);
      return;
    }
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        onCancel();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active, onCancel]);

  if (!active) return null;

  const toLocalPoint = (clientX: number, clientY: number) => {
    const el = overlayRef.current;
    if (!el) return { x: 0, y: 0 };
    const rect = el.getBoundingClientRect();
    return {
      x: Math.max(0, Math.min(rect.width, clientX - rect.left)),
      y: Math.max(0, Math.min(rect.height, clientY - rect.top)),
    };
  };

  const commitSelection = (rect: AnnotationViewportRect, selectionMode: AnnotationSelectionMode) => {
    const cropDataUrl = cropImageElementToDataUrl(imgRef.current, rect, 24);
    onPicked({
      selectionMode,
      cssSelector: selectionMode === "element" ? `viewport(${rect.x},${rect.y})` : "",
      axRole: selectionMode === "region" ? "region" : "element",
      axName: `${rect.width}×${rect.height} @ (${rect.x}, ${rect.y})`,
      elementTextExcerpt: "",
      viewportRect: rect,
      pageUrl,
      pageTitle,
      cropDataUrl,
    });
  };

  const handleMouseDown = (ev: React.MouseEvent<HTMLDivElement>) => {
    ev.preventDefault();
    const pt = toLocalPoint(ev.clientX, ev.clientY);
    if (mode === "element") {
      const boxW = 120;
      const boxH = 48;
      const rect: AnnotationViewportRect = {
        x: Math.max(0, Math.round(pt.x - boxW / 2)),
        y: Math.max(0, Math.round(pt.y - boxH / 2)),
        width: boxW,
        height: boxH,
      };
      commitSelection(rect, "element");
      return;
    }
    setDragStart(pt);
    setDragCurrent(pt);
  };

  const handleMouseMove = (ev: React.MouseEvent<HTMLDivElement>) => {
    if (!dragStart) return;
    setDragCurrent(toLocalPoint(ev.clientX, ev.clientY));
  };

  const handleMouseUp = (ev: React.MouseEvent<HTMLDivElement>) => {
    if (!dragStart) return;
    const end = toLocalPoint(ev.clientX, ev.clientY);
    const x = Math.round(Math.min(dragStart.x, end.x));
    const y = Math.round(Math.min(dragStart.y, end.y));
    const width = Math.max(16, Math.round(Math.abs(end.x - dragStart.x)));
    const height = Math.max(16, Math.round(Math.abs(end.y - dragStart.y)));
    setDragStart(null);
    setDragCurrent(null);
    commitSelection({ x, y, width, height }, "region");
  };

  const previewRect =
    dragStart && dragCurrent
      ? {
          left: Math.min(dragStart.x, dragCurrent.x),
          top: Math.min(dragStart.y, dragCurrent.y),
          width: Math.max(2, Math.abs(dragCurrent.x - dragStart.x)),
          height: Math.max(2, Math.abs(dragCurrent.y - dragStart.y)),
        }
      : null;

  return (
    <div
      ref={overlayRef}
      data-web-annotation-canvas=""
      role="presentation"
      onMouseDown={handleMouseDown}
      onMouseMove={handleMouseMove}
      onMouseUp={handleMouseUp}
      className="absolute inset-0 z-20 cursor-crosshair bg-primary/5"
    >
      <div className="pointer-events-none absolute left-2 top-2 inline-flex items-center gap-1.5 rounded-md border border-primary/40 bg-popover/95 px-2 py-1 text-[11px] font-medium text-popover-foreground shadow-sm">
        {mode === "element" ? (
          <Crosshair className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
        ) : (
          <SquareDashedMousePointer className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
        )}
        <span>
          {mode === "element"
            ? tx("点击页面位置以标注元素（Esc 取消）", "Click on the frame to annotate (Esc to cancel)")
            : tx("按住拖动框选页面区域（Esc 取消）", "Drag to select a page region (Esc to cancel)")}
        </span>
      </div>

      {previewRect && (
        <div
          data-web-annotation-drag-box=""
          className="pointer-events-none absolute rounded-sm border-2 border-primary bg-primary/15"
          style={{
            left: previewRect.left,
            top: previewRect.top,
            width: previewRect.width,
            height: previewRect.height,
          }}
        />
      )}
    </div>
  );
}

export interface PageAnnotationComposerProps {
  draft: PageAnnotationDraft;
  busy?: boolean;
  onSaveOnly: (payload: { commentText: string; severity: AnnotationSeverity }) => Promise<void> | void;
  onSaveAndSend: (payload: { commentText: string; severity: AnnotationSeverity }) => Promise<void> | void;
  onCancel: () => void;
}

/**
 * Floating / anchored annotation composer displaying real-time cropped preview,
 * CSS selector + AX role/name chips, severity selector, and Save / Save & Send actions.
 */
export function PageAnnotationComposer({
  draft,
  busy = false,
  onSaveOnly,
  onSaveAndSend,
  onCancel,
}: PageAnnotationComposerProps) {
  const { tx } = useWorkLocale();
  const [commentText, setCommentText] = useState("");
  const [severity, setSeverity] = useState<AnnotationSeverity>("ux");
  const [selectorExpanded, setSelectorExpanded] = useState(false);

  const canSubmit = commentText.trim().length > 0 && !busy;

  return (
    <div
      data-page-annotation-composer=""
      className="z-30 flex flex-col gap-2.5 rounded-lg border border-border bg-popover p-3 text-xs text-popover-foreground shadow-lg"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Badge variant="outline" className="text-[10px]">
            {draft.selectionMode === "region"
              ? tx("框选区域", "Region")
              : tx("点选元素", "Element")}
          </Badge>
          {draft.axRole && (
            <Badge variant="secondary" className="font-mono text-[10px]">
              {draft.axRole}
              {draft.axName ? `: ${draft.axName.slice(0, 32)}` : ""}
            </Badge>
          )}
        </div>
        <button
          type="button"
          aria-label={tx("取消批注", "Cancel annotation")}
          onClick={onCancel}
          className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* Cropped screenshot preview */}
      {draft.cropDataUrl && (
        <div className="overflow-hidden rounded border border-border bg-muted/30 p-1">
          <img
            src={draft.cropDataUrl}
            alt={tx("局部裁剪截图预览", "Cropped element preview")}
            data-annotation-crop-preview=""
            className="max-h-36 w-full object-contain"
          />
        </div>
      )}

      {/* CSS selector preview (single-line truncated by default, expandable) */}
      {draft.cssSelector && (
        <div className="flex items-start justify-between gap-1.5 rounded border border-border/70 bg-muted/30 px-2 py-1">
          <code
            data-annotation-css-selector=""
            className={cn(
              "min-w-0 flex-1 font-mono text-[11px] text-foreground",
              selectorExpanded ? "break-all whitespace-pre-wrap" : "truncate",
            )}
          >
            {draft.cssSelector}
          </code>
          {draft.cssSelector.length > 48 && (
            <button
              type="button"
              aria-label={selectorExpanded ? tx("收起选择器", "Collapse selector") : tx("展开选择器", "Expand selector")}
              onClick={() => setSelectorExpanded((v) => !v)}
              className="shrink-0 text-muted-foreground hover:text-foreground"
            >
              {selectorExpanded ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
            </button>
          )}
        </div>
      )}

      {/* Severity selector */}
      <div className="flex flex-wrap items-center gap-1" role="radiogroup" aria-label={tx("批注类型", "Annotation severity")}>
        {SEVERITIES.map((item) => {
          const selected = severity === item.value;
          return (
            <button
              key={item.value}
              type="button"
              role="radio"
              aria-checked={selected}
              data-severity-option={item.value}
              onClick={() => setSeverity(item.value)}
              className={cn(
                "rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors",
                selected
                  ? "border-primary bg-primary/15 text-primary"
                  : "border-border bg-background text-muted-foreground hover:text-foreground",
              )}
            >
              {tx(item.zh, item.en)}
            </button>
          );
        })}
      </div>

      {/* Operator comment input */}
      <textarea
        rows={2}
        autoFocus
        aria-label={tx("批注意见", "Annotation comment")}
        value={commentText}
        onChange={(e) => setCommentText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            onCancel();
          } else if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && canSubmit) {
            e.preventDefault();
            void onSaveAndSend({ commentText: commentText.trim(), severity });
          }
        }}
        placeholder={tx(
          "描述希望 Worker 修改的问题（⌘/Ctrl+Enter 直接发送）…",
          "Describe what the Worker should fix (⌘/Ctrl+Enter to send)…",
        )}
        className="w-full resize-none rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-1 focus:ring-ring"
      />

      {/* Action buttons */}
      <div className="flex items-center justify-end gap-1.5">
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!canSubmit}
          data-annotation-save-only=""
          className="h-7 px-2.5 text-xs"
          onClick={() => void onSaveOnly({ commentText: commentText.trim(), severity })}
        >
          {tx("保存批注", "Save")}
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={!canSubmit}
          data-annotation-save-and-send=""
          className="h-7 gap-1 px-2.5 text-xs"
          onClick={() => void onSaveAndSend({ commentText: commentText.trim(), severity })}
        >
          <Send className="h-3 w-3" aria-hidden="true" />
          <span>{busy ? tx("发送中…", "Sending…") : tx("保存并发送给 Worker", "Save & Send to Worker")}</span>
        </Button>
      </div>
    </div>
  );
}
