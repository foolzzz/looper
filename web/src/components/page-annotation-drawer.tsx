import { useState } from "react";
import { CheckCircle2, MessageSquarePlus, Send, Trash2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { AnnotationStatus, PageAnnotation } from "@/lib/api-browser-annotations";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface PageAnnotationDrawerProps {
  open: boolean;
  annotations: PageAnnotation[];
  busyId?: string | null;
  bulkBusy?: boolean;
  onClose: () => void;
  onInjectOne: (annotationId: string) => Promise<void> | void;
  onInjectAllOpen: () => Promise<void> | void;
  onDismissOne: (annotationId: string) => Promise<void> | void;
}

const FILTER_TABS: readonly { value: AnnotationStatus; zh: string; en: string }[] = [
  { value: "open", zh: "未处理", en: "Open" },
  { value: "consumed", zh: "已送达", en: "Sent" },
  { value: "dismissed", zh: "已忽略", en: "Dismissed" },
];

const SEVERITY_LABELS: Record<PageAnnotation["severity"], [string, string]> = {
  bug: ["缺陷", "Bug"],
  ux: ["体验", "UX"],
  copy: ["文案", "Copy"],
  question: ["疑问", "Question"],
};

export function PageAnnotationDrawer({
  open,
  annotations,
  busyId = null,
  bulkBusy = false,
  onClose,
  onInjectOne,
  onInjectAllOpen,
  onDismissOne,
}: PageAnnotationDrawerProps) {
  const { tx } = useWorkLocale();
  const [filter, setFilter] = useState<AnnotationStatus>("open");

  if (!open) return null;

  const counts: Record<AnnotationStatus, number> = {
    open: annotations.filter((a) => a.status === "open").length,
    consumed: annotations.filter((a) => a.status === "consumed").length,
    dismissed: annotations.filter((a) => a.status === "dismissed").length,
  };
  const visible = annotations.filter((a) => a.status === filter);

  return (
    <div
      data-page-annotation-drawer=""
      className="flex h-52 shrink-0 flex-col border-t border-border bg-background text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-border/70 bg-muted/20 px-2.5 py-1.5">
        <div className="flex items-center gap-1">
          <MessageSquarePlus className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          <span className="font-medium text-foreground">{tx("页面批注", "Page Annotations")}</span>
          <div className="ml-1.5 flex items-center gap-1" role="tablist">
            {FILTER_TABS.map((tab) => {
              const selected = filter === tab.value;
              return (
                <button
                  key={tab.value}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  data-annotation-filter={tab.value}
                  onClick={() => setFilter(tab.value)}
                  className={cn(
                    "rounded px-1.5 py-0.5 text-[11px] font-medium transition-colors",
                    selected
                      ? "bg-primary/15 text-primary"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {tx(tab.zh, tab.en)} ({counts[tab.value]})
                </button>
              );
            })}
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          {counts.open > 0 && (
            <Button
              type="button"
              size="sm"
              variant="default"
              disabled={bulkBusy}
              data-annotation-inject-all=""
              className="h-6 gap-1 px-2 text-[11px]"
              onClick={() => void onInjectAllOpen()}
            >
              <Send className="h-3 w-3" aria-hidden="true" />
              <span>
                {bulkBusy
                  ? tx("注入中…", "Sending…")
                  : tx(`批量注入全部未处理 (${counts.open})`, `Send all open (${counts.open})`)}
              </span>
            </Button>
          )}
          <button
            type="button"
            aria-label={tx("关闭批注抽屉", "Close annotations drawer")}
            onClick={onClose}
            className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <div className="flex-1 space-y-1.5 overflow-y-auto p-2">
        {visible.length === 0 ? (
          <p className="py-4 text-center text-muted-foreground">
            {filter === "open"
              ? tx("暂无未处理批注，点击工具栏「标注元素」开始批注。", "No open annotations. Click Annotate in the toolbar to pick an element.")
              : filter === "consumed"
                ? tx("暂无已送达批注。", "No sent annotations yet.")
                : tx("暂无已忽略批注。", "No dismissed annotations.")}
          </p>
        ) : (
          visible.map((ann) => {
            const itemBusy = bulkBusy || busyId === ann.annotation_id;
            const channelLabel = ann.consumed_by_dispatch
              ? tx("活跃 Worker", "Live Worker")
              : tx("会话队列", "Session Queue");
            const severityPair = SEVERITY_LABELS[ann.severity] ?? [ann.severity, ann.severity];
            return (
              <div
                key={ann.annotation_id}
                data-annotation-item={ann.annotation_id}
                className="flex flex-col gap-1 rounded-md border border-border/80 bg-muted/20 p-2"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-1">
                    <Badge variant="outline" className="text-[10px]">
                      {tx(severityPair[0], severityPair[1])}
                    </Badge>
                    {ann.css_selector && (
                      <code
                        title={ann.css_selector}
                        className="max-w-[200px] truncate rounded bg-muted px-1 py-0.5 font-mono text-[10px] text-muted-foreground"
                      >
                        {ann.css_selector}
                      </code>
                    )}
                    {ann.ax_role && (
                      <span className="text-[10px] text-muted-foreground">
                        {ann.ax_role}
                        {ann.ax_name ? ` "${ann.ax_name.slice(0, 24)}"` : ""}
                      </span>
                    )}
                  </div>

                  {ann.status === "open" ? (
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={itemBusy}
                        data-annotation-send={ann.annotation_id}
                        className="h-6 gap-1 px-2 text-[11px]"
                        onClick={() => void onInjectOne(ann.annotation_id)}
                      >
                        <Send className="h-3 w-3" aria-hidden="true" />
                        <span>{tx("发送给 Worker", "Send to Worker")}</span>
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={itemBusy}
                        data-annotation-dismiss={ann.annotation_id}
                        aria-label={tx("忽略批注", "Dismiss annotation")}
                        className="h-6 w-6 p-0 text-muted-foreground hover:text-destructive"
                        onClick={() => void onDismissOne(ann.annotation_id)}
                      >
                        <Trash2 className="h-3 w-3" />
                      </Button>
                    </div>
                  ) : ann.status === "consumed" ? (
                    <div className="flex shrink-0 items-center gap-1.5 text-[10px] text-emerald-700 dark:text-emerald-300">
                      <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                      <Badge variant="secondary" className="text-[10px]">
                        {channelLabel}
                      </Badge>
                      {ann.consumed_at && (
                        <span className="text-muted-foreground">{ann.consumed_at}</span>
                      )}
                    </div>
                  ) : (
                    <Badge variant="outline" className="text-[10px] text-muted-foreground">
                      {tx("已忽略", "Dismissed")}
                    </Badge>
                  )}
                </div>

                <p className="whitespace-pre-wrap text-xs text-foreground">{ann.comment_text}</p>
              </div>
            );
          })
        )}
      </div>
    </div>
  );
}
