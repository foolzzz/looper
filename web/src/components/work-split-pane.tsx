import { useCallback, useRef, useState, type ReactNode } from "react";
import { Columns2, FileCode2, FolderTree, GitPullRequest, Globe, MessagesSquare, X } from "lucide-react";
import { cn } from "@/lib/utils";

export type WorkSplitInspectorTab = "diff" | "files" | "preview" | "git_pr" | "room";

const MIN_RATIO = 28;
const MAX_RATIO = 72;
const DEFAULT_RATIO = 50;

function clampRatio(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_RATIO;
  return Math.min(MAX_RATIO, Math.max(MIN_RATIO, Math.round(value * 10) / 10));
}

const TABS: { id: WorkSplitInspectorTab; label: string; icon: typeof FileCode2 }[] = [
  { id: "diff", label: "代码改动", icon: FileCode2 },
  { id: "files", label: "文件与产物", icon: FolderTree },
  { id: "preview", label: "实时预览", icon: Globe },
  { id: "git_pr", label: "Git & PR", icon: GitPullRequest },
  { id: "room", label: "协作室", icon: MessagesSquare },
];

/**
 * Dual-column resizable split-pane workbench:
 * left shows the live conversation, right shows an inspector panel
 * switching between diff, workspace file explorer, and live web preview.
 */
export function WorkSplitPane({
  left,
  activeTab,
  onTabChange,
  onClose,
  renderRight,
  initialRatio = DEFAULT_RATIO,
}: {
  left: ReactNode;
  activeTab: WorkSplitInspectorTab;
  onTabChange: (tab: WorkSplitInspectorTab) => void;
  onClose: () => void;
  renderRight: (tab: WorkSplitInspectorTab) => ReactNode;
  initialRatio?: number;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ startX: number; startRatio: number; width: number; pointerId: number } | null>(null);
  const [ratio, setRatio] = useState(() => clampRatio(initialRatio));

  const updateRatio = useCallback((next: number) => {
    setRatio(clampRatio(next));
  }, []);

  return (
    <div
      ref={containerRef}
      data-work-split-pane=""
      className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row"
    >
      <div
        data-work-split-left=""
        className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-none"
        style={{ flexBasis: `${ratio}%` }}
      >
        {left}
      </div>

      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="调整分屏比例"
        aria-valuemin={MIN_RATIO}
        aria-valuemax={MAX_RATIO}
        aria-valuenow={Math.round(ratio)}
        tabIndex={0}
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          event.preventDefault();
          const width = containerRef.current?.getBoundingClientRect().width || 1;
          dragRef.current = { startX: event.clientX, startRatio: ratio, width, pointerId: event.pointerId };
          try {
            event.currentTarget.setPointerCapture?.(event.pointerId);
          } catch {
            // Pointer move still updates when pointer capture is unavailable.
          }
        }}
        onPointerMove={(event) => {
          const start = dragRef.current;
          if (!start || event.pointerId !== start.pointerId) return;
          const deltaPct = ((event.clientX - start.startX) / Math.max(1, start.width)) * 100;
          updateRatio(start.startRatio + deltaPct);
        }}
        onPointerUp={(event) => {
          if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null;
        }}
        onKeyDown={(event) => {
          if (event.key === "ArrowLeft") {
            event.preventDefault();
            updateRatio(ratio - 3);
          } else if (event.key === "ArrowRight") {
            event.preventDefault();
            updateRatio(ratio + 3);
          } else if (event.key === "Home") {
            event.preventDefault();
            updateRatio(MIN_RATIO);
          } else if (event.key === "End") {
            event.preventDefault();
            updateRatio(MAX_RATIO);
          }
        }}
        className="hidden w-1.5 shrink-0 cursor-col-resize touch-none bg-border/80 transition-colors hover:bg-primary/40 focus-visible:bg-primary/50 focus-visible:outline-none md:block"
      />

      <section
        data-work-split-right=""
        aria-label="分屏检查器"
        className="flex min-h-0 min-w-0 flex-1 flex-col border-t border-border bg-background md:border-l md:border-t-0"
      >
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-3 py-1.5">
          <div className="flex min-w-0 items-center gap-1.5">
            <Columns2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <div role="tablist" aria-label="检查器视图" className="inline-flex rounded-md border border-border/80 bg-background/80 p-0.5">
              {TABS.map((tab) => {
                const Icon = tab.icon;
                const selected = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    onClick={() => onTabChange(tab.id)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors",
                      selected
                        ? "bg-primary/15 text-primary"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                    <span>{tab.label}</span>
                  </button>
                );
              })}
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭分屏"
            title="关闭分屏"
            onClick={onClose}
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>

        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {renderRight(activeTab)}
        </div>
      </section>
    </div>
  );
}
